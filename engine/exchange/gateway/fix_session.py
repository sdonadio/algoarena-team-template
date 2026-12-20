"""
FIX 4.4 order-entry sessions (docs/MULTI_ASSET_IMPLEMENTATION.md §15.1–§15.6).

A transport, not a second engine. Each TCP connection becomes a `FixSession`
whose `FixConnection` is handed to `ExchangeServer.handle_client` exactly like
a WebSocket: it yields the Handshake built from the Logon and the
PlaceOrder / CancelOrder built from NewOrderSingle (D) / OrderCancelRequest
(F), and it receives the owner's OrderAck / TradeExecution / ErrorMsg /
SessionEvent, which the session turns into ExecutionReports (8) and
OrderCancelRejects (9). Auth, roster role, quota, STP, latency tiers,
cancel-on-disconnect and the tape all stay in exchange/server.py.

What lives here:

* the session layer of §15.3/§15.4 — Logon, Heartbeat, TestRequest,
  ResendRequest, SequenceReset (gap fill and reset), Reject, Logout — with
  inbound gap detection and an outbound store for resend;
* the §15.5 mapping both ways, and a per-session order table (ClOrdID ↔
  OrderID, CumQty / LeavesQty / AvgPx) that fills in what the JSON protocol
  leaves to the client;
* one ordered outbound queue per session (`send_after`), so under a latency
  tier an ExecutionReport Fill never overtakes its New;
* the caps of §15.16: message and buffer size (codec), logon timeout,
  admin-message and resend rates, sessions and unauthenticated sockets per IP.

Nothing here logs or tapes tag 554 (the team token) or raw FIX bytes.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal

import exchange.config as config
from exchange.gateway import fix_codec as fc
from shared.messages import (
    CancelOrder,
    ErrorMsg,
    Handshake,
    OrderAck,
    PlaceOrder,
    SessionEvent,
    TradeExecution,
    parse_message,
)

logger = logging.getLogger(__name__)

# A body: (tag, value) pairs in wire order. An outbound message before it gets
# its sequence number: (MsgType, body).
Body = list[tuple[int, Any]]
OutMsg = tuple[str, Body]

ADMIN_TYPES: frozenset[str] = frozenset({"A", "5", "0", "1", "2", "4", "3"})
APP_TYPES: frozenset[str] = frozenset({"D", "F"})
ACCEPTED_TYPES: frozenset[str] = ADMIN_TYPES | APP_TYPES
# Outbound application messages: the only ones kept for resend.
STORED_TYPES: frozenset[str] = frozenset({"8", "9"})

# Slow-consumer cut-off for the outbound socket buffer.
_OUT_BUFFER_MAX = 16 * 65536

# Engine messages with a FIX form (§15.5); everything else is dropped unparsed.
_MAPPED: dict[str, Any] = {
    '{"type":"order_ack"': OrderAck,
    '{"type":"trade_execution"': TradeExecution,
    '{"type":"error"': ErrorMsg,
    '{"type":"session_event"': SessionEvent,
}
_MAPPED_PREFIXES: tuple[str, ...] = tuple(_MAPPED)

_PRICE = re.compile(rb"^[0-9]{1,12}(\.[0-9]{1,10})?$")
_QTY = re.compile(rb"^[0-9]{1,12}$")

# ErrorMsg.code → OrdRejReason (103), §15.5.
_REJ_REASON: dict[str, int] = {
    "UNKNOWN_SYMBOL": 1,
    **{c: 2 for c in ("SESSION_CLOSED", "AUCTION_ONLY_LIMIT", "SYMBOL_HALTED",
                      "MOC_UNAVAILABLE", "MARKET_CLOSED",
                      "TRANSPORT_NOT_ALLOWED")},
    **{c: 3 for c in ("INVALID_QUANTITY", "POSITION_LIMIT", "LEVERAGE_LIMIT",
                      "INSUFFICIENT_CASH", "INSUFFICIENT_MARGIN",
                      "RATE_LIMITED", "PRICE_BAND",
                      "FIRM_LIMIT",                         # M17 §17.5
                      "PB_MARGIN", "CAPITAL_BREACH")},      # M19 §19.4 / §19.6
    "DUPLICATE_ORDER": 6,
    **{c: 0 for c in ("SHORTS_LOCKED", "SSR_RESTRICTED", "BORROW_UNAVAILABLE",
                      "FUTURES_LOCKED", "ORDER_TYPE_LOCKED", "POST_ONLY_CROSS",
                      "STOP_PRICE_REQUIRED", "LIQUIDATED")},
    # M16 world weeks (§16.8).
    "CONNECT_CLOSED": 2,
    "CONNECT_QUOTA": 3,
    "FX_NOT_CONVERTIBLE": 0,
    "UNSETTLED_CASH": 0,
    # M21 credit weeks (§21.11): all three → 103=3.
    **{c: 3 for c in ("CDS_LOCKED", "CDS_AUCTION", "CS01_LIMIT")},
    # M22 ETF weeks (§22.9): all three → 103=3.
    **{c: 3 for c in ("ETF_LOCKED", "PRIMARY_FORBIDDEN", "ENCUMBERED")},
    # M24 funding weeks (§24.10): REPO_LOCKED / FUND_LOCKED are week gates
    # (0, the generic _LOCKED rule); REPO_LIMIT (the generic _LIMIT rule)
    # and REPO_NO_COLLATERAL are risk refusals → 103=3.
    "REPO_NO_COLLATERAL": 3,
}
# ErrorMsg.code → CxlRejReason (102) for a refused cancel, §15.5.
_CXL_REASON: dict[str, int] = {
    "ORDER_NOT_FOUND": 1,
    "RATE_LIMITED": 2,
    "TEAM_MISMATCH": 2,
    "UNKNOWN_SYMBOL": 2,
}


def ord_rej_reason(code: str) -> int:
    """OrdRejReason (103) for a server ErrorMsg code."""
    if code in _REJ_REASON:
        return _REJ_REASON[code]
    if code.endswith("_LIMIT") or code.startswith("INSUFFICIENT_"):
        return 3                     # later milestones' risk limits (DV01, vega …)
    if code.endswith("_LOCKED"):
        return 0                     # a week gate (class not tradeable yet)
    return 99


def cxl_rej_reason(code: str) -> int:
    """CxlRejReason (102) for a server ErrorMsg code (the "too late" case is
    decided by the caller, which knows whether the order filled)."""
    return _CXL_REASON.get(code, 2)


# (OrdType 40, TimeInForce 59, ExecInst 18) → PlaceOrder.order_type, §15.5.
_ORDER_TYPES: dict[tuple[str, str, str], str] = {
    ("2", "0", ""): "limit",
    ("2", "3", ""): "ioc",
    ("2", "0", "6"): "post_only",
    ("1", "0", ""): "market",
    ("1", "3", ""): "market",
    ("1", "7", ""): "moc",
    ("3", "0", ""): "stop",
    ("4", "0", ""): "stop_limit",
}
_IOC_LIKE = frozenset({"ioc", "market"})


def map_order_type(ord_type: str, tif: str, exec_inst: str) -> str | None:
    """The engine order type for a FIX 40/59/18 combination, or None."""
    return _ORDER_TYPES.get((ord_type, tif or "0", exec_inst or ""))


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

@dataclass
class OrderState:
    """One order as the FIX session sees it (§15.5 order table)."""

    cl_ord_id: str
    symbol: str
    side: str                 # FIX side code as received: "1" / "2" / "5"
    qty: int
    ord_type: str             # FIX 40
    price: float = 0.0
    stop_px: float = 0.0
    kind: str = "limit"       # engine order type
    order_id: str = ""
    status: str = "A"         # A pending new · 0 · 1 · 2 · 4 · 8 (FIX 39)
    cum: int = 0
    notional: float = 0.0
    last_px: float = 0.0
    settle_at: float = 0.0    # a triggered stop's market child: settle IOC rest

    @property
    def leaves(self) -> int:
        if self.status in ("2", "4", "8"):
            return 0
        return max(self.qty - self.cum, 0)

    @property
    def avg_px(self) -> float:
        return self.notional / self.cum if self.cum else 0.0

    @property
    def is_open(self) -> bool:
        return self.status in ("0", "1") and self.leaves > 0

    @property
    def is_buy(self) -> bool:
        return self.side == "1"


@dataclass
class SessionState:
    """Per-SenderCompID state that outlives a connection (§15.4): sequence
    numbers, the outbound resend store, and the order table."""

    next_in: int = 1
    next_out: int = 1
    store: collections.OrderedDict = field(default_factory=collections.OrderedDict)
    orders: dict[str, OrderState] = field(default_factory=dict)
    by_oid: dict[str, OrderState] = field(default_factory=dict)
    seen_clids: set[str] = field(default_factory=set)
    exec_seq: int = 0

    def reset_sequences(self) -> None:
        """141=Y: both sides restart at 1; the resend store goes."""
        self.next_in = 1
        self.next_out = 1
        self.store.clear()

    def remember(self, seq: int, msg_type: str, body: Body,
                 sending_time: str) -> None:
        self.store[seq] = (msg_type, body, sending_time)
        while len(self.store) > max(config.FIX_STORE_MAX, 1):
            self.store.popitem(last=False)


# ---------------------------------------------------------------------------
# The duck-typed connection handle_client sees
# ---------------------------------------------------------------------------

class FixConnection:
    """What handle_client sees: recv / __aiter__ / send / send_after /
    admitted (§15.1). `transport` and `order_entry_only` are attributes, not
    wire fields."""

    transport = "fix"
    order_entry_only = True

    def __init__(self, session: "FixSession") -> None:
        self._s = session
        # Requests decoded from the last chunk read, not yet handed over.
        # Bounded by one read (FIX_MAX_BUFFER_BYTES): nothing more is read
        # until the engine has taken these, so TCP pushes back on a flood.
        self._ready: collections.deque = collections.deque()
        self._closed = False

    async def recv(self) -> str:
        """The Handshake JSON, once."""
        return self._s.handshake_json

    def __aiter__(self) -> "FixConnection":
        return self

    async def __anext__(self) -> Any:
        """The next PlaceOrder / CancelOrder model (handle_client takes a
        model as is, §15.1). Every reply to the previous
        request has been passed to send/send_after by now (handle_client is
        sequential), so this is where that request is settled (§15.5
        request barrier)."""
        self._s.settle_last_request()
        # The socket is read HERE, in handle_client's own task: no extra
        # event-loop hop between a NewOrderSingle arriving and the engine
        # seeing it (the WebSocket path has none either).
        while not self._ready:
            if self._closed or self._s.closed:
                raise StopAsyncIteration
            await self._s.pump()
        kind, clid, build = self._ready.popleft()
        self._s.last_request = (kind, clid)
        # Built now, not on receipt: a cancel pipelined right behind its
        # order resolves the order id the engine has assigned by this point.
        return build()

    async def send(self, payload: str) -> None:
        self._s.on_payload(payload, 0.0)

    def send_after(self, payload: str, delay: float) -> None:
        self._s.on_payload(payload, delay)

    def admitted(self, team_id: str, role: str) -> None:
        self._s.on_admitted(team_id, role)

    def push(self, kind: str, clid: str, build: Any) -> None:
        """Queue a request; `build()` returns its model when the engine is
        ready for it."""
        if not self._closed:
            self._ready.append((kind, clid, build))

    def close(self) -> None:
        """End the message loop: queued requests are dropped."""
        self._closed = True
        self._ready.clear()


# ---------------------------------------------------------------------------
# The session
# ---------------------------------------------------------------------------

class FixSession:
    """One FIX acceptor session over one TCP connection."""

    def __init__(self, registry: "FixRegistry", reader: Any, writer: Any) -> None:
        self.reg = registry
        self.server = registry.server
        self.reader = reader
        self.writer = writer
        self.decoder = fc.FixStreamDecoder(config.FIX_MAX_MSG_BYTES,
                                           config.FIX_MAX_BUFFER_BYTES)
        self.state: Literal["AWAIT_LOGON", "ACTIVE", "LOGOUT_SENT",
                            "DISCONNECTED"] = "AWAIT_LOGON"
        self.awaiting_resend = False
        self.resending = False
        self.resend_target = 0
        self.sender = ""
        self.target = config.FIX_TARGET_COMP_ID
        self.st = SessionState()
        self.hb = 30
        self.reset_on_logon = False
        self.conn = FixConnection(self)
        self.handshake_json = ""
        self.is_admitted = False
        self.pre_admit_error = ""
        self.last_request: tuple[str, str] | None = None
        self.requests: dict[str, str] = {}               # ClOrdID → "D" | "F"
        self.cancels: dict[str, dict[str, Any]] = {}     # cancel ClOrdID → info
        now = time.monotonic()
        self.last_recv = now
        self.last_sent = now
        self.test_req_id: str | None = None
        self.test_req_at = 0.0
        self._admin_times: collections.deque = collections.deque()
        self._resend_times: collections.deque = collections.deque()
        self.stats = {"in": 0, "out": 0, "exec_reports": 0, "rejects": 0,
                      "resend_requests": 0, "gap_fills": 0}
        self.closed = False
        self.close_reason = ""
        self.client_task: asyncio.Task | None = None
        self._admitted_fut: asyncio.Future | None = None
        self._out_q: collections.deque = collections.deque()
        self._out_wake: asyncio.Event | None = None
        self._drain_task: asyncio.Task | None = None
        self._timer_task: asyncio.Task | None = None
        self._close_handle: asyncio.TimerHandle | None = None
        self._backlog: list[fc.FixMessage | fc.Garbled] = []

    # -- properties ----------------------------------------------------------

    @property
    def next_in(self) -> int:
        return self.st.next_in

    @property
    def next_out(self) -> int:
        return self.st.next_out

    @property
    def orders(self) -> dict[str, OrderState]:
        return self.st.orders

    # -- lifecycle -----------------------------------------------------------

    async def run(self) -> None:
        """Serve the connection until it closes. Never raises."""
        try:
            await self._run()
        except Exception:
            logger.exception("FIX session %s crashed", self.sender or "?")
        finally:
            self._close("connection ended")
            if self.client_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(self.client_task), 5.0)
                except (asyncio.TimeoutError, Exception):
                    pass
            for task in (self._timer_task, self._drain_task):
                if task is not None:
                    task.cancel()

    async def _run(self) -> None:
        try:
            first = await asyncio.wait_for(self._read_first(),
                                           timeout=config.FIX_LOGON_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            logger.info("FIX: no Logon within %.0fs — closing",
                        config.FIX_LOGON_TIMEOUT_SEC)
            return
        except fc.FramingLost as exc:
            logger.warning("FIX: unrecoverable framing before Logon: %s", exc)
            self._reject_logon(None, str(exc))
            return
        if first is None:
            return
        self.reg.logon_started(self)
        if not await self._logon(first):
            return
        self._timer_task = asyncio.ensure_future(self._timer_loop())
        # From here handle_client drives the reading (FixConnection.__anext__
        # → pump); this task just waits for it to finish.
        assert self.client_task is not None
        await self.client_task

    async def _read_chunk(self) -> bytes:
        try:
            # Never more than the decoder can still take (FIX_MAX_BUFFER_BYTES):
            # the cap bounds memory per session without tripping on a burst.
            room = self.decoder.max_buffer - self.decoder.pending
            return await self.reader.read(max(room, 1))
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            return b""

    async def _read_first(self) -> fc.FixMessage | None:
        while True:
            data = await self._read_chunk()
            if not data:
                return None
            self.last_recv = time.monotonic()
            items = self.decoder.feed(data)
            for i, item in enumerate(items):
                if isinstance(item, fc.FixMessage):
                    self._backlog = items[i + 1:]
                    return item
                logger.warning("FIX: dropped garbled frame before Logon (%s)",
                               item.text)

    async def pump(self) -> None:
        """Read one chunk and handle every message in it (admin messages
        answered here; D/F pushed to the connection for the engine)."""
        if self._backlog:
            items, self._backlog = self._backlog, []
        else:
            data = await self._read_chunk()
            if not data:
                self._close("peer closed the connection")
                return
            self.last_recv = time.monotonic()
            try:
                items = self.decoder.feed(data)
            except fc.FramingLost as exc:
                self._send_logout(str(exc))
                self._close(f"framing lost: {exc}")
                return
        for item in items:
            if self.closed:
                return
            await self._on_item(item)

    async def _on_item(self, item: fc.FixMessage | fc.Garbled) -> None:
        if isinstance(item, fc.Garbled):
            logger.warning("FIX %s: dropped garbled frame (%s): %s",
                           self.sender, item.text, fc.pretty(item.raw))
            return
        try:
            await self.on_fix(item)
        except Exception:
            logger.exception("FIX %s: error handling %s", self.sender,
                             fc.pretty(item.raw))

    # -- logon -----------------------------------------------------------------

    def _reject_logon(self, m: fc.FixMessage | None, text: str) -> None:
        """Logout (when the peer is known enough to address) and close."""
        sender = (m.get_str(49) if m is not None else None) or "UNKNOWN"
        try:
            self.writer.write(fc.encode("5", self.target, sender, 1,
                                        [(58, text)],
                                        sending_time=fc.utc_ts()))
        except Exception:
            pass
        logger.info("FIX logon refused for %s: %s", sender, text)
        self._close(f"logon refused: {text}")

    async def _logon(self, m: fc.FixMessage) -> bool:
        if m.error is not None:
            self._reject_logon(m, f"Malformed Logon: {m.error.text}")
            return False
        if m.msg_type != "A":
            self._reject_logon(m, "First message must be Logon (35=A)")
            return False
        sender = m.get_str(49) or ""
        if not sender or m.get_str(56) != self.target:
            self._reject_logon(m, f"CompID problem: 49 must be your bot id "
                                  f"and 56 must be {self.target}")
            return False
        if m.get(98) != b"0":
            self._reject_logon(m, "EncryptMethod must be 0")
            return False
        try:
            hb = m.get_int(108)
            seq = m.get_int(34)
        except fc.FixParseError as exc:
            self._reject_logon(m, exc.text)
            return False
        if not config.FIX_HEARTBEAT_MIN <= hb <= config.FIX_HEARTBEAT_MAX:
            self._reject_logon(m, f"HeartBtInt must be {config.FIX_HEARTBEAT_MIN}"
                                  f"-{config.FIX_HEARTBEAT_MAX}")
            return False
        err = self._check_sending_time(m)
        if err is not None:
            self._reject_logon(m, err.text)
            return False
        reset = m.get(141) == b"Y"
        if reset and seq != 1:
            self._reject_logon(m, "ResetSeqNumFlag=Y requires MsgSeqNum=1")
            return False
        if not self._fix_admitted():
            self._reject_logon(m, "FIX order entry is not enabled this week")
            return False
        role = (m.get_str(20002) or "trader").lower()
        if role not in ("trader", "broker"):
            self._reject_logon(m, "FIX is order entry only")
            return False
        live = self.reg.live.get(sender)
        if live is not None and live is not self and not live.closed:
            self._reject_logon(m, "session already active")
            return False
        level_b = m.get(20001)
        level = int(level_b) if level_b and level_b.isdigit() and len(level_b) < 4 else 1

        self.sender = sender
        self.hb = hb
        self.reset_on_logon = reset
        self.st = self.reg.state_for(sender)
        if reset:
            self.st.reset_sequences()
        elif seq < self.st.next_in:
            self._reject_logon(m, f"MsgSeqNum too low, expecting "
                                  f"{self.st.next_in} but received {seq}")
            return False
        gap = seq > self.st.next_in
        if not gap:
            self.st.next_in = seq + 1
        self.reg.live[sender] = self
        self.handshake_json = Handshake(
            team_id=sender, role=role, level=level,
            token=m.get_str(554) or "", protocol=2).model_dump_json()
        loop = asyncio.get_running_loop()
        self._admitted_fut = loop.create_future()
        self.client_task = asyncio.ensure_future(
            self.server.handle_client(self.conn))
        await asyncio.wait({self._admitted_fut, self.client_task},
                           return_when=asyncio.FIRST_COMPLETED)
        if not self._admitted_fut.done():
            text = self.pre_admit_error or "Logon refused by the venue"
            self._reject_logon(m, text)
            if self.reg.live.get(sender) is self:
                self.reg.live.pop(sender, None)
            return False
        if gap:
            self._send_resend_request(seq)
        return True

    def _fix_admitted(self) -> bool:
        scen = self.server.scenario
        fn = getattr(scen, "fix_admitted", None)
        return bool(fn()) if fn is not None else False

    def on_admitted(self, team_id: str, role: str) -> None:
        """handle_client accepted the seat: Logon reply, then the
        cancel-on-disconnect replay (§15.5)."""
        if self.closed or self.is_admitted:
            return
        self.is_admitted = True
        self.state = "ACTIVE"
        body: Body = [(98, 0), (108, self.hb)]
        if self.reset_on_logon:
            body.append((141, "Y"))
        self._write("A", body)
        self.server._record_aux(type="fix_session", team_id=self.sender,
                                event="logon", heartbeat=self.hb,
                                reset=self.reset_on_logon)
        self._replay_cancel_on_disconnect()
        logger.info("FIX logon: %s (role=%s, hb=%ds%s)", team_id, role,
                    self.hb, ", reset" if self.reset_on_logon else "")
        if self._admitted_fut is not None and not self._admitted_fut.done():
            self._admitted_fut.set_result(True)

    def _replay_cancel_on_disconnect(self) -> None:
        open_orders = [o for o in self.st.orders.values() if o.is_open]
        if config.CANCEL_ON_DISCONNECT:
            for o in open_orders:
                o.status = "4"
                self._enqueue(self._er(o, "4", "4",
                                       text="CANCEL_ON_DISCONNECT: open when "
                                            "the session last disconnected"),
                              0.0)
            # A fresh session: forget closed orders and their ClOrdIDs.
            self.st.orders.clear()
            self.st.by_oid.clear()
            self.st.seen_clids.clear()
        elif self.reset_on_logon:
            self.st.seen_clids = {o.cl_ord_id for o in self.st.orders.values()
                                  if o.is_open}

    # -- inbound ---------------------------------------------------------------

    async def on_fix(self, m: fc.FixMessage) -> None:
        """One inbound message on an established session (§15.3/§15.4)."""
        self.stats["in"] += 1
        if self.state == "LOGOUT_SENT":
            if m.msg_type == "5":
                self._close("logout handshake complete")
            return
        if self.state != "ACTIVE":
            return
        mt = m.msg_type
        if mt in ADMIN_TYPES and not self._admin_rate_ok():
            self._send_logout("Admin message rate exceeded")
            self._close("admin flood")
            return
        seq_b = m.get(34)
        if seq_b is None or not seq_b.isdigit() or len(seq_b) > 18:
            self._send_logout("MsgSeqNum (34) missing or invalid")
            self._close("bad MsgSeqNum")
            return
        seq = int(seq_b)
        poss_dup = m.get(43) == b"Y"

        if mt == "4" and m.get(123) != b"Y" and m.error is None:
            self._on_sequence_reset(m, seq, gap_fill=False)
            return
        if seq < self.st.next_in:
            if poss_dup:
                return                       # a duplicate: ignore
            text = (f"MsgSeqNum too low, expecting {self.st.next_in} "
                    f"but received {seq}")
            self._send_logout(text)
            self._close(text)
            return
        if seq > self.st.next_in:
            if mt == "5":
                self._on_logout(m)
                return
            self.resend_target = max(self.resend_target, seq)
            if not self.awaiting_resend:
                self._send_resend_request(seq)
            return
        # seq == next_in
        await self._on_in_sequence(m, seq, poss_dup)
        if self.awaiting_resend and self.st.next_in > self.resend_target:
            self.awaiting_resend = False

    async def _on_in_sequence(self, m: fc.FixMessage, seq: int,
                              poss_dup: bool) -> None:
        mt = m.msg_type
        if m.error is not None:
            self._send_reject(seq, mt, m.error.reason, m.error.tag, m.error.text)
            self.st.next_in += 1
            return
        if m.get_str(49) != self.sender or m.get_str(56) != self.target:
            self._send_reject(seq, mt, fc.COMP_ID_PROBLEM, 49,
                              "CompID problem")
            self.st.next_in += 1
            self._send_logout("CompID problem")
            self._close("CompID problem")
            return
        err = self._check_sending_time(m)
        if err is None and poss_dup and not m.has(122):
            err = fc.FixParseError(fc.REQUIRED_TAG_MISSING, 122,
                                   "OrigSendingTime (122) required with 43=Y")
        if err is None and mt not in ACCEPTED_TYPES:
            err = fc.FixParseError(fc.INVALID_MSG_TYPE, 35,
                                   f"MsgType {mt!r} not supported")
        if err is not None:
            self._send_reject(seq, mt, err.reason, err.tag, err.text)
            self.st.next_in += 1
            return
        self.st.next_in += 1
        try:
            if mt == "0":
                if self.test_req_id is not None \
                        and m.get_str(112) == self.test_req_id:
                    self.test_req_id = None
            elif mt == "1":
                tid = m.get_str(112)
                if tid is None:
                    raise fc.FixParseError(fc.REQUIRED_TAG_MISSING, 112,
                                           "TestReqID (112) required")
                self._write("0", [(112, tid)])
            elif mt == "2":
                self._on_resend_request(m, seq)
            elif mt == "4":
                self._on_sequence_reset(m, seq, gap_fill=True)
            elif mt == "5":
                self._on_logout(m)
            elif mt == "3":
                logger.info("FIX %s sent a session Reject: %s", self.sender,
                            m.get_str(58, ""))
            elif mt == "A":
                self._send_logout("Logon received on an active session")
                self._close("second Logon on an active session")
            elif mt == "D":
                await self._on_new_order(m, seq, poss_dup)
            elif mt == "F":
                await self._on_cancel(m, seq, poss_dup)
        except fc.FixParseError as exc:
            self._send_reject(seq, mt, exc.reason, exc.tag, exc.text)

    def _check_sending_time(self, m: fc.FixMessage) -> fc.FixParseError | None:
        raw = m.get_str(52)
        if raw is None:
            return fc.FixParseError(fc.REQUIRED_TAG_MISSING, 52,
                                    "SendingTime (52) required")
        try:
            ts = fc.parse_utc_ts(raw)
        except fc.FixParseError:
            return fc.FixParseError(fc.INCORRECT_DATA_FORMAT, 52,
                                    "SendingTime must be YYYYMMDD-HH:MM:SS.sss")
        tol = config.FIX_SENDING_TIME_TOLERANCE_SEC
        if tol > 0 and abs(time.time() - ts) > tol:
            return fc.FixParseError(fc.SENDING_TIME_ACCURACY, 52,
                                    f"SendingTime more than {tol:.0f}s off "
                                    f"the venue clock")
        return None

    def _admin_rate_ok(self) -> bool:
        now = time.monotonic()
        q = self._admin_times
        q.append(now)
        while q and now - q[0] > 1.0:
            q.popleft()
        return len(q) <= max(config.FIX_ADMIN_MSGS_PER_SEC, 1)

    def _on_sequence_reset(self, m: fc.FixMessage, seq: int, gap_fill: bool) -> None:
        try:
            new = m.get_int(36)
        except fc.FixParseError as exc:
            self._send_reject(seq, "4", exc.reason, exc.tag, exc.text)
            if gap_fill:
                pass                      # seq already consumed
            return
        floor = self.st.next_in           # gap fill: already advanced past 34
        if new < floor:
            self._send_reject(seq, "4", fc.VALUE_OUT_OF_RANGE, 36,
                              f"NewSeqNo {new} would move the sequence down "
                              f"(expecting {floor})")
            return
        self.st.next_in = new
        if self.awaiting_resend and self.st.next_in > self.resend_target:
            self.awaiting_resend = False

    def _on_logout(self, m: fc.FixMessage) -> None:
        if self.state == "ACTIVE":
            self._write("5", [(58, "Logout acknowledged")])
        self._close("client logout: " + (m.get_str(58) or ""))

    def _on_resend_request(self, m: fc.FixMessage, seq: int) -> None:
        now = time.monotonic()
        q = self._resend_times
        q.append(now)
        while q and now - q[0] > 60.0:
            q.popleft()
        if len(q) > max(config.FIX_RESEND_PER_MIN, 1):
            self._send_logout("ResendRequest rate exceeded")
            self._close("resend flood")
            return
        begin = m.get_int(7)
        end = m.get_int(16)
        last = self.st.next_out - 1
        if begin < 1 or (end != 0 and end < begin):
            raise fc.FixParseError(fc.VALUE_OUT_OF_RANGE, 7,
                                   "BeginSeqNo/EndSeqNo out of range")
        if end == 0 or end > last:
            end = last
        if begin > end:
            return                         # nothing sent in that range yet
        self.resending = True
        try:
            run_start: int | None = None
            for s in range(begin, end + 1):
                item = self.st.store.get(s)
                if item is None:
                    if run_start is None:
                        run_start = s
                    continue
                if run_start is not None:
                    self._write_gap_fill(run_start, s)
                    run_start = None
                msg_type, body, orig_time = item
                self._write_raw(fc.encode(msg_type, self.target, self.sender, s,
                                          body, sending_time=fc.utc_ts(),
                                          poss_dup=True,
                                          orig_sending_time=orig_time))
            if run_start is not None:
                self._write_gap_fill(run_start, end + 1)
        finally:
            self.resending = False

    def _write_gap_fill(self, seq: int, new: int) -> None:
        now = fc.utc_ts()
        self._write_raw(fc.encode("4", self.target, self.sender, seq,
                                  [(123, "Y"), (36, new)], sending_time=now,
                                  poss_dup=True, orig_sending_time=now))
        self.stats["gap_fills"] += 1

    # -- application messages in (§15.5) ---------------------------------------

    def _required(self, m: fc.FixMessage, *tags: int) -> None:
        for tag in tags:
            if m.get(tag) is None:
                raise fc.FixParseError(fc.REQUIRED_TAG_MISSING, tag,
                                       f"Required tag {tag} missing")

    @staticmethod
    def _decimal(m: fc.FixMessage, tag: int) -> float | None:
        raw = m.get(tag)
        if raw is None:
            return None
        if not _PRICE.match(raw):
            raise fc.FixParseError(fc.INCORRECT_DATA_FORMAT, tag,
                                   f"Tag {tag} must be a decimal price")
        return float(raw)

    def _clid_ok(self, clid: str) -> None:
        if not 1 <= len(clid) <= 64 or any(not 0x21 <= ord(c) <= 0x7E
                                           for c in clid):
            raise fc.FixParseError(fc.VALUE_OUT_OF_RANGE, 11,
                                   "ClOrdID must be 1-64 printable ASCII")

    async def _on_new_order(self, m: fc.FixMessage, seq: int,
                            poss_dup: bool) -> None:
        self._required(m, 11)
        clid = m.get_str(11) or ""
        self._clid_ok(clid)
        if clid in self.st.seen_clids:
            if poss_dup:
                return                    # a resent D: never re-execute
            o = self.st.orders.get(clid)
            dup = OrderState(cl_ord_id=clid, symbol=m.get_str(55, "") or "",
                             side=m.get_str(54, "1") or "1",
                             qty=_int_or_zero(m.get(38)),
                             ord_type=m.get_str(40, "2") or "2",
                             order_id=o.order_id if o else "")
            dup.status = "8"
            self._enqueue(self._er(dup, "8", "8", rej_reason=6,
                                   code="DUPLICATE_ORDER",
                                   text="DUPLICATE_ORDER: ClOrdID already "
                                        "used in this session",
                                   order_id="NONE"), self._delay())
            return
        self._required(m, 55, 54, 60, 38, 40)
        try:
            fc.parse_utc_ts(m.get_str(60) or "")
        except fc.FixParseError:
            raise fc.FixParseError(fc.INCORRECT_DATA_FORMAT, 60,
                                   "TransactTime must be YYYYMMDD-HH:MM:SS.sss")
        qty_b = m.get(38) or b""
        if not _QTY.match(qty_b):
            raise fc.FixParseError(fc.INCORRECT_DATA_FORMAT, 38,
                                   "OrderQty must be a whole number (10, not 10.0)")
        price = self._decimal(m, 44)
        stop_px = self._decimal(m, 99)
        side = m.get_str(54) or ""
        ord_type = m.get_str(40) or ""
        tif = m.get_str(59) or "0"
        exec_inst = m.get_str(18) or ""
        state = OrderState(cl_ord_id=clid, symbol=m.get_str(55) or "",
                           side=side, qty=int(qty_b), ord_type=ord_type,
                           price=price or 0.0, stop_px=stop_px or 0.0)
        self.st.seen_clids.add(clid)
        self.st.orders[clid] = state

        reject: str | None = None
        kind: str | None = None
        if side not in ("1", "2", "5"):
            reject = f"Side {side!r} not supported (1 buy, 2 sell, 5 sell short)"
        elif ord_type == "5":
            reject = "OrdType 5 is deprecated in FIX 4.4: use 40=1 59=7"
        elif tif not in ("0", "3", "7"):
            reject = "TimeInForce not supported"
        elif exec_inst not in ("", "6"):
            reject = "ExecInst not supported (only 6, participate don't initiate)"
        else:
            kind = map_order_type(ord_type, tif, exec_inst)
            if kind is None:
                reject = (f"OrdType {ord_type} with TimeInForce {tif}"
                          f"{' and ExecInst ' + exec_inst if exec_inst else ''}"
                          f" is not supported")
        if reject is not None:
            state.status = "8"
            self._enqueue(self._er(state, "8", "8", rej_reason=99,
                                   code="UNSUPPORTED", order_id="NONE",
                                   text=f"UNSUPPORTED: {reject}"), self._delay())
            return
        if ord_type in ("2", "4") and price is None:
            raise fc.FixParseError(fc.REQUIRED_TAG_MISSING, 44,
                                   "Price (44) required for this OrdType")
        if ord_type in ("3", "4") and stop_px is None:
            raise fc.FixParseError(fc.REQUIRED_TAG_MISSING, 99,
                                   "StopPx (99) required for this OrdType")
        state.kind = kind
        if ord_type in ("1", "3"):
            state.price = 0.0
        self.requests[clid] = "D"
        model = PlaceOrder(
            team_id=self.sender, symbol=state.symbol,
            side="buy" if side == "1" else "sell",
            order_type=kind, price=state.price, quantity=state.qty,
            stop_price=state.stop_px if ord_type in ("3", "4") else None,
            cl_ord_id=clid)
        self.conn.push("D", clid, lambda: model)

    async def _on_cancel(self, m: fc.FixMessage, seq: int, poss_dup: bool) -> None:
        self._required(m, 11, 41, 55, 54, 60)
        clid = m.get_str(11) or ""
        self._clid_ok(clid)
        orig = m.get_str(41) or ""
        try:
            fc.parse_utc_ts(m.get_str(60) or "")
        except fc.FixParseError:
            raise fc.FixParseError(fc.INCORRECT_DATA_FORMAT, 60,
                                   "TransactTime must be YYYYMMDD-HH:MM:SS.sss")
        target = self.st.orders.get(orig)
        oid37 = m.get_str(37) or ""
        if target is None and oid37:
            target = self.st.by_oid.get(oid37)
        info = {"orig": orig, "order_id": oid37, "symbol": m.get_str(55) or "",
                "side": m.get_str(54) or "", "rejected": False}
        if clid in self.st.seen_clids:
            if poss_dup:
                return
            self._enqueue(self._cxl_reject(clid, info, target, 2,
                                           "DUPLICATE_ORDER",
                                           "ClOrdID already used in this session"),
                          self._delay())
            return
        self.st.seen_clids.add(clid)
        if target is not None and (target.side == "1") != (info["side"] == "1"):
            self._enqueue(self._cxl_reject(clid, info, target, 1,
                                           "SIDE_MISMATCH",
                                           "Side does not match the order"),
                          self._delay())
            return
        self.cancels[clid] = info
        self.requests[clid] = "F"
        # An unknown 41 with no 37 is STILL forwarded (order_id ""): the server
        # charges quota on receipt, and the gateway must not open a free path
        # around that (§15.5). 37, when sent, wins over 41.

        def build() -> CancelOrder:
            if not info["order_id"]:
                o = self.st.orders.get(orig)
                info["order_id"] = o.order_id if o is not None else ""
            return CancelOrder(team_id=self.sender, order_id=info["order_id"],
                               symbol=info["symbol"], cl_ord_id=clid)
        self.conn.push("F", clid, build)

    # -- the request barrier ---------------------------------------------------

    def settle_last_request(self) -> None:
        """Settle what the JSON protocol acknowledges by silence (§15.5): a
        cancel that drew no reject is Canceled; an IOC/market order with
        leaves is Canceled for the remainder."""
        last, self.last_request = self.last_request, None
        if last is None or self.closed:
            return
        kind, clid = last
        delay = self._delay()
        if kind == "D":
            o = self.st.orders.get(clid)
            if o is None:
                return
            if o.status == "A":
                o.status = "8"
                self._enqueue(self._er(o, "8", "8", rej_reason=99,
                                       code="NO_RESPONSE", order_id="NONE",
                                       text="NO_RESPONSE: the venue sent no "
                                            "reply to this order"), delay)
            elif o.kind in _IOC_LIKE and o.is_open:
                o.status = "4"
                self._enqueue(self._er(o, "4", "4",
                                       text="IOC remainder cancelled"), delay)
        elif kind == "F":
            info = self.cancels.pop(clid, None)
            if info is None or info["rejected"]:
                return
            target = self.st.orders.get(info["orig"]) \
                or self.st.by_oid.get(info["order_id"])
            if target is None:
                target = OrderState(cl_ord_id=info["orig"] or info["order_id"],
                                    symbol=info["symbol"], side=info["side"] or "1",
                                    qty=0, ord_type="2",
                                    order_id=info["order_id"])
            target.status = "4"
            self._enqueue(self._er(target, "4", "4", cl_ord_id=clid,
                                   orig=info["orig"] or target.cl_ord_id), delay)

    def _settle_triggered(self) -> None:
        now = time.monotonic()
        for o in list(self.st.orders.values()):
            if o.settle_at and now >= o.settle_at:
                o.settle_at = 0.0
                if o.kind in _IOC_LIKE and o.is_open:
                    o.status = "4"
                    self._enqueue(self._er(o, "4", "4",
                                           text="IOC remainder cancelled"),
                                  self._delay())

    # -- outbound: models → FIX (§15.5) ----------------------------------------

    def on_payload(self, payload: str, delay: float) -> None:
        """A message handle_client addressed to this connection."""
        if self.closed:
            return
        if self.is_admitted and not payload.startswith(_MAPPED_PREFIXES):
            return            # snapshots, portfolio, leaderboard: no FIX form
        try:
            cls = _MAPPED.get(payload[:payload.find('"', 9) + 1])
            model = (cls.model_validate_json(payload) if cls is not None
                     else parse_message(json.loads(payload)))
        except Exception:
            logger.warning("FIX %s: unparseable payload from the engine",
                           self.sender)
            return
        if not self.is_admitted:
            if isinstance(model, ErrorMsg):
                self.pre_admit_error = f"{model.code}: {model.message}"
            return
        for out in self.on_model(model):
            self._enqueue(out, delay)

    def on_model(self, model: Any) -> list[OutMsg]:
        """The §15.5 "model → FIX" table. Updates the order table; returns
        the FIX messages (not yet sequenced) to send, in order."""
        if isinstance(model, OrderAck):
            return self._on_ack(model)
        if isinstance(model, TradeExecution):
            return self._on_fill(model)
        if isinstance(model, ErrorMsg):
            return self._on_error(model)
        if isinstance(model, SessionEvent) and model.event == "STOP_TRIGGERED":
            o = self.st.by_oid.get(str(model.data.get("order_id", "")))
            if o is not None:
                return [self._er(o, "L", "0", text=model.message)]
        return []

    def _on_ack(self, ack: OrderAck) -> list[OutMsg]:
        o = self.st.orders.get(ack.cl_ord_id) if ack.cl_ord_id else None
        if o is not None and o.order_id and o.order_id != ack.order_id:
            # A triggered stop's child order: re-key, no new ER (§15.5).
            o.order_id = ack.order_id
            self.st.by_oid[ack.order_id] = o
            if o.kind == "stop":
                o.kind = "market"
                o.settle_at = time.monotonic() + 1.0
            elif o.kind == "stop_limit":
                o.kind = "limit"
            return []
        if o is None:
            # Not one of this session's D's (a portal manual order for this
            # bot): track it under its order id so its fills report.
            clid = ack.cl_ord_id or ack.order_id
            o = OrderState(cl_ord_id=clid, symbol=ack.symbol,
                           side="1" if ack.side == "buy" else "2",
                           qty=ack.quantity, ord_type="2", price=ack.price)
            self.st.orders[clid] = o
        o.order_id = ack.order_id
        o.status = "0"
        self.st.by_oid[ack.order_id] = o
        extra: Body = []
        if ack.queue_ahead or ack.level_qty:
            extra = [(20011, ack.queue_ahead), (20012, ack.level_qty)]
        return [self._er(o, "0", "0", extra=extra)]

    def _on_fill(self, te: TradeExecution) -> list[OutMsg]:
        if not te.order_id:
            return []                      # a public copy: not ours to report
        mine_buy = te.buyer_id == self.sender
        o = self.st.by_oid.get(te.order_id)
        if o is None:
            o = OrderState(cl_ord_id=te.order_id, symbol=te.symbol,
                           side="1" if mine_buy else "2", qty=te.quantity,
                           ord_type="2", price=te.price, order_id=te.order_id,
                           status="0")
            self.st.orders[o.cl_ord_id] = o
            self.st.by_oid[te.order_id] = o
        o.cum += te.quantity
        o.notional += te.price * te.quantity
        o.last_px = te.price
        if o.cum >= o.qty:
            o.status = "2"
        elif o.status in ("A", "0", "1"):
            o.status = "1"
        maker = (te.maker_id == self.sender) if te.maker_id else (
            (te.aggressor == "buy") != mine_buy)
        extra: Body = []
        if not maker:
            extra += [(12, te.fee), (13, 3)]
        extra.append((851, 1 if maker else 2))
        if maker and te.maker_rebate:
            extra.append((20013, te.maker_rebate))
        return [self._er(o, "F", o.status, last_px=te.price,
                         last_qty=te.quantity, extra=extra,
                         exec_id=f"{te.trade_id}-{'B' if mine_buy else 'S'}")]

    def _on_error(self, err: ErrorMsg) -> list[OutMsg]:
        if err.code == "STP_CANCEL" and err.order_id:
            o = self.st.by_oid.get(err.order_id)
            if o is None:
                return []
            o.status = "4"
            return [self._er(o, "4", "4", text=f"STP_CANCEL: {err.message}",
                             code="STP_CANCEL")]
        kind = self.requests.get(err.cl_ord_id) if err.cl_ord_id else None
        if kind == "D":
            o = self.st.orders.get(err.cl_ord_id)
            if o is None:
                return []
            o.status = "8"
            return [self._er(o, "8", "8", rej_reason=ord_rej_reason(err.code),
                             code=err.code, text=f"{err.code}: {err.message}",
                             order_id=o.order_id or "NONE")]
        if kind == "F":
            info = self.cancels.get(err.cl_ord_id)
            if info is None:
                return []
            info["rejected"] = True
            target = self.st.orders.get(info["orig"]) \
                or self.st.by_oid.get(info["order_id"])
            reason = cxl_rej_reason(err.code)
            if err.code == "ORDER_NOT_FOUND" and target is not None \
                    and target.status in ("2", "4"):
                reason = 0                 # too late: it filled / is gone
            return [self._cxl_reject(err.cl_ord_id, info, target, reason,
                                     err.code, err.message)]
        logger.info("FIX %s: venue error with no request: %s %s",
                    self.sender, err.code, err.message)
        return []

    def _exec_id(self, o: OrderState) -> str:
        self.st.exec_seq += 1
        return f"{o.order_id or 'NONE'}-{self.st.exec_seq}"

    def _er(self, o: OrderState, exec_type: str, ord_status: str, *,
            last_px: float | None = None, last_qty: int | None = None,
            text: str | None = None, rej_reason: int | None = None,
            code: str | None = None, extra: Body | None = None,
            cl_ord_id: str | None = None, orig: str | None = None,
            exec_id: str | None = None, order_id: str | None = None) -> OutMsg:
        """One ExecutionReport. 11/55/54/38/44 are always present, so the
        course HW parsers accept every ER (§15.5)."""
        px44 = o.price if o.price else (last_px or o.last_px or 0.0)
        body: Body = [(37, order_id or o.order_id or "NONE"),
                      (11, cl_ord_id or o.cl_ord_id)]
        if orig:
            body.append((41, orig))
        body += [(17, exec_id or self._exec_id(o)), (150, exec_type),
                 (39, ord_status), (55, o.symbol or "NONE"), (54, o.side or "1"),
                 (38, o.qty), (40, o.ord_type or "2"), (44, px44)]
        if o.stop_px:
            body.append((99, o.stop_px))
        if last_qty:
            body += [(31, last_px or 0.0), (32, last_qty)]
        body += [(151, o.leaves), (14, o.cum), (6, o.avg_px)]
        if extra:
            body += extra
        if rej_reason is not None:
            body.append((103, rej_reason))
        if text:
            body.append((58, text))
        if code:
            body.append((20014, code))
        body.append((60, fc.utc_ts()))
        return ("8", body)

    def _cxl_reject(self, clid: str, info: dict[str, Any],
                    target: OrderState | None, reason: int, code: str,
                    message: str) -> OutMsg:
        status = target.status if target is not None else "8"
        if status == "A":
            status = "0"
        body: Body = [(37, (target.order_id if target else "") or "NONE"),
                      (11, clid), (41, info.get("orig") or "NONE"),
                      (39, status), (434, 1), (102, reason),
                      (58, f"{code}: {message}"), (20014, code)]
        return ("9", body)

    # -- writing ---------------------------------------------------------------

    def _delay(self) -> float:
        try:
            return float(self.server.latency_for(self.sender))
        except Exception:
            return 0.0

    def _enqueue(self, out: OutMsg, delay: float) -> None:
        """Queue an application message behind everything already queued
        (one FIFO under every latency tier, §15.1)."""
        if self.closed:
            return
        if delay <= 0 and not self._out_q:
            self._write(*out)
            return
        self._out_q.append((time.monotonic() + max(delay, 0.0), out))
        if self._drain_task is None or self._drain_task.done():
            self._out_wake = asyncio.Event()
            self._drain_task = asyncio.ensure_future(self._drain())
        elif self._out_wake is not None:
            self._out_wake.set()

    async def _drain(self) -> None:
        try:
            while not self.closed:
                if not self._out_q:
                    assert self._out_wake is not None
                    self._out_wake.clear()
                    await self._out_wake.wait()
                    continue
                deadline, out = self._out_q[0]
                wait = deadline - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                    continue
                self._out_q.popleft()
                self._write(*out)
        except asyncio.CancelledError:
            pass

    def _write(self, msg_type: str, body: Body) -> None:
        """Sequence, store (8/9) and send one message now."""
        if self.closed:
            return
        seq = self.st.next_out
        self.st.next_out += 1
        now = fc.utc_ts()
        if msg_type in STORED_TYPES:
            self.st.remember(seq, msg_type, body, now)
            if msg_type == "8":
                self.stats["exec_reports"] += 1
        elif msg_type == "3":
            self.stats["rejects"] += 1
        self._write_raw(fc.encode(msg_type, self.target, self.sender, seq,
                                  body, sending_time=now))

    def _write_raw(self, data: bytes) -> None:
        if self.closed:
            return
        try:
            self.writer.write(data)
        except Exception:
            self._close("write failed")
            return
        self.stats["out"] += 1
        self.last_sent = time.monotonic()
        transport = getattr(self.writer, "transport", None)
        try:
            size = transport.get_write_buffer_size() if transport else 0
        except Exception:
            size = 0
        if size > _OUT_BUFFER_MAX:
            logger.warning("FIX %s: slow consumer (%d bytes queued) — "
                           "disconnecting", self.sender, size)
            self._close("slow consumer")

    def _send_reject(self, ref_seq: int, ref_type: str, reason: int | None,
                     tag: int | None, text: str) -> None:
        body: Body = [(45, ref_seq)]
        if tag is not None:
            body.append((371, tag))
        if ref_type:
            body.append((372, ref_type))
        if reason is not None:
            body.append((373, reason))
        body.append((58, text))
        self._write("3", body)

    def _send_resend_request(self, seen_seq: int) -> None:
        self.awaiting_resend = True
        self.resend_target = max(self.resend_target, seen_seq)
        self.stats["resend_requests"] += 1
        self._write("2", [(7, self.st.next_in), (16, 0)])

    def _send_logout(self, text: str) -> None:
        if self.closed or self.state == "LOGOUT_SENT":
            return
        self._write("5", [(58, text)])
        self.state = "LOGOUT_SENT"
        self.close_reason = text
        loop = asyncio.get_running_loop()
        self._close_handle = loop.call_later(config.FIX_LOGOUT_GRACE_SEC,
                                             self._close, text)

    # -- timers ----------------------------------------------------------------

    async def _timer_loop(self) -> None:
        step = min(1.0, self.hb / 4.0)
        try:
            while not self.closed:
                await asyncio.sleep(step)
                self.tick()
        except asyncio.CancelledError:
            pass

    def tick(self) -> None:
        """Heartbeat / TestRequest / supersession / week checks (§15.3)."""
        if self.closed or self.state != "ACTIVE":
            return
        now = time.monotonic()
        if self.is_admitted and self.server.clients.get(self.sender) is not self.conn:
            self._send_logout("Session superseded by another connection "
                              "under this id")
            return
        if not self._fix_admitted():
            self._send_logout("FIX order entry is not enabled this week")
            return
        if self.test_req_id is not None:
            if now - self.test_req_at >= self.hb:
                logger.info("FIX %s: TestRequest unanswered — disconnecting",
                            self.sender)
                self._close("TestRequest unanswered")
                return
        elif now - self.last_recv >= self.hb * 1.2:
            self.test_req_id = f"TR{int(time.time() * 1000)}"
            self.test_req_at = now
            self._write("1", [(112, self.test_req_id)])
        if now - self.last_sent >= self.hb:
            self._write("0", [])
        self._settle_triggered()

    # -- close -----------------------------------------------------------------

    def _close(self, reason: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        self.state = "DISCONNECTED"
        self.close_reason = self.close_reason or reason
        if self._close_handle is not None:
            self._close_handle.cancel()
        try:
            self.writer.close()
        except Exception:
            pass
        self.conn.close()
        feed_eof = getattr(self.reader, "feed_eof", None)
        if feed_eof is not None:
            feed_eof()                # wake a read pending in __anext__
        if self._drain_task is not None:
            self._drain_task.cancel()
        if self.sender and self.reg.live.get(self.sender) is self:
            self.reg.live.pop(self.sender, None)
        self.reg.logon_finished(self)
        if self.is_admitted:
            self.record("logout")
            logger.info("FIX logout: %s (%s)", self.sender, self.close_reason)

    def record(self, event: str) -> None:
        """The `fix_session` aux record of §15.6 (never tokens, never bytes)."""
        try:
            self.server._record_aux(
                type="fix_session", team_id=self.sender, event=event,
                heartbeat=self.hb, **self.stats,
                reason=self.close_reason if event == "logout" else "")
        except Exception:
            logger.exception("FIX %s: could not record %s", self.sender, event)


def _int_or_zero(raw: bytes | None) -> int:
    return int(raw) if raw and raw.isdigit() and len(raw) < 13 else 0


# ---------------------------------------------------------------------------
# Registry + acceptor
# ---------------------------------------------------------------------------

class FixRegistry:
    """Every FIX session of one exchange process: per-SenderCompID state
    (outlives connections), live sessions, and the connection caps."""

    def __init__(self, server: Any) -> None:
        self.server = server
        self.states: dict[str, SessionState] = {}
        self.live: dict[str, FixSession] = {}
        self.sessions: set[FixSession] = set()
        self._pending: collections.Counter = collections.Counter()
        self._pending_of: dict[FixSession, str] = {}
        self.port: int | None = None

    def state_for(self, sender: str) -> SessionState:
        st = self.states.get(sender)
        if st is None:
            st = self.states[sender] = SessionState()
        return st

    def logon_started(self, session: FixSession) -> None:
        """First message decoded: still unauthenticated until logon ends."""

    def logon_finished(self, session: FixSession) -> None:
        ip = self._pending_of.pop(session, None)
        if ip is not None:
            self._pending[ip] -= 1
            if self._pending[ip] <= 0:
                del self._pending[ip]

    def on_broadcast(self, message: Any) -> None:
        """ExchangeServer._broadcast hook: a `close_snapshot` aux record for
        every live session at SESSION_CLOSED (§15.6)."""
        if type(message) is SessionEvent and message.event == "SESSION_CLOSED":
            for s in list(self.live.values()):
                if s.is_admitted and not s.closed:
                    s.record("close_snapshot")

    async def handle(self, reader: Any, writer: Any) -> None:
        """asyncio.start_server callback: caps, then one session."""
        peer = writer.get_extra_info("peername")
        ip = peer[0] if isinstance(peer, (tuple, list)) and peer else "?"
        if len(self.sessions) >= config.FIX_MAX_SESSIONS \
                or self._pending[ip] >= config.FIX_MAX_PENDING_PER_IP:
            logger.warning("FIX: refusing a connection from %s (caps)", ip)
            try:
                writer.close()
            except Exception:
                pass
            return
        session = FixSession(self, reader, writer)
        self.sessions.add(session)
        self._pending[ip] += 1
        self._pending_of[session] = ip
        orig = session.on_admitted

        def admitted(team_id: str, role: str) -> None:
            self.logon_finished(session)
            orig(team_id, role)
        session.on_admitted = admitted          # type: ignore[method-assign]
        try:
            await session.run()
        finally:
            self.logon_finished(session)
            self.sessions.discard(session)


async def serve_fix(server: Any, host: str, port: int, ssl_ctx: Any = None,
                    started: asyncio.Future | None = None) -> None:
    """asyncio.start_server; one FixSession task per accept. Runs until
    cancelled. `started` (tests) receives the bound port."""
    registry = server.fix
    if registry is None:
        registry = server.fix = FixRegistry(server)
    srv = await asyncio.start_server(registry.handle, host, port, ssl=ssl_ctx,
                                     limit=config.FIX_MAX_BUFFER_BYTES)
    sockets = srv.sockets or []
    registry.port = sockets[0].getsockname()[1] if sockets else port
    logger.info("FIX gateway listening on %s:%s (%s, TargetCompID=%s)",
                host, registry.port, "TLS" if ssl_ctx else "plaintext",
                config.FIX_TARGET_COMP_ID)
    if started is not None and not started.done():
        started.set_result(registry.port)
    try:
        async with srv:
            await srv.serve_forever()
    except asyncio.CancelledError:
        pass
    finally:
        for s in list(registry.sessions):
            s._close("gateway stopped")
