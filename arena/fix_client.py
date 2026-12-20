"""
arena.FixClient — a reference FIX 4.4 order-entry client (M15, §15.12).

asyncio and the standard library only, built on the venue's own codec
(exchange/gateway/fix_codec.py). It does the session layer for you — Logon,
heartbeats, TestRequest replies, sequence numbers, gap detection and
ResendRequest, servicing the venue's ResendRequests — and gives you typed
ExecutionReports.

    import asyncio
    from arena import FixClient

    async def main():
        fix = FixClient()                        # TEAM_ID / ARENA_TOKEN / EXCHANGE_HOST
        await fix.connect()
        cl = await fix.new_order("AAPL", "buy", 10, 185.25)
        async for er in fix.exec_reports():
            print(er.exec_type, er.ord_status, er.cum, er.leaves, er.avg_px)
            if er.cl_ord_id == cl and er.ord_status in ("2", "4", "8"):
                break
        await fix.close()

    asyncio.run(main())

Market data does not come over this connection (FIX order entry is order
entry only): read books from the binary feed or a WebSocket observer.
The protocol itself is documented in docs/WIRE.md.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import os
import ssl as ssl_mod
import time
from dataclasses import dataclass, field
from typing import AsyncIterator

from exchange.gateway import fix_codec as fc

logger = logging.getLogger(__name__)

_ORD_TYPES = {"limit": "2", "market": "1", "stop": "3", "stop_limit": "4",
              "moc": "1"}
_TIFS = {"day": "0", "ioc": "3", "at_close": "7"}


class FixLogonError(ConnectionError):
    """The venue refused the Logon; `text` is its Logout reason (58)."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


@dataclass
class ExecReport:
    """A typed view of one ExecutionReport (35=8) or OrderCancelReject (35=9).

    A client-side view of FIX fields, not a wire model. `msg_type` is "8" or
    "9"; `exec_type` (150) and `ord_status` (39) keep the FIX codes:
    0 New, F Trade, 4 Canceled, 8 Rejected, L Triggered (exec_type) and
    0 New, 1 Partially filled, 2 Filled, 4 Canceled, 8 Rejected (status)."""

    msg_type: str
    exec_type: str
    ord_status: str
    cl_ord_id: str
    order_id: str
    symbol: str = ""
    side: str = ""
    last_px: float = 0.0
    last_qty: int = 0
    leaves: int = 0
    cum: int = 0
    avg_px: float = 0.0
    commission: float = 0.0
    liquidity: str = ""              # "1" added (maker) · "2" removed (taker)
    text: str = ""
    arena_code: str = ""
    orig_cl_ord_id: str = ""
    # time.perf_counter() when its bytes came off the socket: measure your
    # own order-to-ack latency against this, not against when you got round
    # to reading the report.
    recv_time: float = 0.0
    fields: dict[int, str] = field(default_factory=dict, repr=False)

    @property
    def is_final(self) -> bool:
        return self.ord_status in ("2", "4", "8")


def _f(m: fc.FixMessage, tag: int, cast=str, default=None):
    v = m.get_str(tag)
    if v is None:
        return cast() if default is None else default
    try:
        return cast(v)
    except ValueError:
        return cast() if default is None else default


class FixClient:
    """One FIX 4.4 initiator session against an AlgoArena gateway."""

    def __init__(self, team_id: str | None = None, token: str | None = None, *,
                 host: str | None = None, port: int = 9878, heartbeat: int = 30,
                 tls: bool | ssl_mod.SSLContext | None = None,
                 reset_on_logon: bool = True, level: int = 1,
                 role: str = "trader", target: str = "ARENA") -> None:
        self.team_id = team_id or os.environ.get("TEAM_ID", "")
        self.token = token if token is not None else os.environ.get("ARENA_TOKEN", "")
        self.host = host or os.environ.get("EXCHANGE_HOST", "localhost")
        self.port = port
        self.heartbeat = heartbeat
        self.tls = tls
        self.reset_on_logon = reset_on_logon
        self.level = level
        self.role = role
        self.target = target
        self.next_out = 1
        self.next_in = 1
        self.orders: dict[str, dict] = {}         # ClOrdID → symbol/side/order id
        self.session_rejects: list[str] = []
        self._ids = itertools.count(1)
        self._prefix = f"{int(time.time() * 1000) % 10**8:x}"
        self._store: dict[int, tuple[str, list, str]] = {}
        self._reports: asyncio.Queue = asyncio.Queue()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._tasks: list[asyncio.Task] = []
        self._logon: asyncio.Future | None = None
        self._logout: asyncio.Future | None = None
        self._last_sent = 0.0
        self._awaiting_resend = False
        self._recv_time = 0.0
        self.closed = True

    # -- connection ------------------------------------------------------------

    async def connect(self, timeout: float = 10.0) -> None:
        """Open the socket and log on. Raises FixLogonError on refusal."""
        ctx = self.tls
        if ctx is True:
            ctx = ssl_mod.create_default_context()
        self._reader, self._writer = await asyncio.open_connection(
            self.host, self.port, ssl=ctx or None)
        self.closed = False
        loop = asyncio.get_running_loop()
        self._logon = loop.create_future()
        self._logout = loop.create_future()
        self._tasks = [asyncio.ensure_future(self._read_loop())]
        if self.reset_on_logon:
            self.next_out = self.next_in = 1
            self._store.clear()
        body: list = [(98, 0), (108, self.heartbeat)]
        if self.reset_on_logon:
            body.append((141, "Y"))
        if self.token:
            body.append((554, self.token))
        body += [(20001, self.level), (20002, self.role)]
        self._send("A", body)
        try:
            await asyncio.wait_for(asyncio.shield(self._logon), timeout)
        except asyncio.TimeoutError:
            await self._shutdown()
            raise FixLogonError("no Logon reply") from None
        except FixLogonError:
            await self._shutdown()
            raise
        self._tasks.append(asyncio.ensure_future(self._heartbeat_loop()))

    async def close(self, text: str = "") -> None:
        """Logout handshake (wait up to 2 s for the venue's reply), then close."""
        if self.closed:
            return
        self._send("5", [(58, text)] if text else [])
        try:
            await asyncio.wait_for(asyncio.shield(self._logout), 2.0)
        except (asyncio.TimeoutError, Exception):
            pass
        await self._shutdown()

    async def _shutdown(self) -> None:
        self.closed = True
        for t in self._tasks:
            t.cancel()
        if self._writer is not None:
            self._writer.close()
        self._reports.put_nowait(None)

    # -- orders ----------------------------------------------------------------

    def next_cl_ord_id(self) -> str:
        return f"{self._prefix}-{next(self._ids)}"

    async def new_order(self, symbol: str, side: str, qty: int,
                        price: float | None = None, *, ord_type: str = "limit",
                        tif: str = "day", post_only: bool = False,
                        stop_px: float | None = None) -> str:
        """Send a NewOrderSingle; returns its ClOrdID. side: "buy"/"sell";
        ord_type: limit / market / stop / stop_limit / moc; tif: day / ioc /
        at_close."""
        clid = self.next_cl_ord_id()
        if ord_type == "moc":
            tif = "at_close"
        body: list = [(11, clid), (55, symbol), (54, "1" if side == "buy" else "2"),
                      (60, fc.utc_ts()), (38, int(qty)), (40, _ORD_TYPES[ord_type])]
        if price is not None and ord_type in ("limit", "stop_limit"):
            body.append((44, price))
        if stop_px is not None:
            body.append((99, stop_px))
        if _TIFS[tif] != "0":
            body.append((59, _TIFS[tif]))
        if post_only:
            body.append((18, "6"))
        self.orders[clid] = {"symbol": symbol, "side": side, "order_id": ""}
        self._send("D", body)
        return clid

    async def cancel(self, cl_ord_id: str) -> str:
        """Send an OrderCancelRequest for one of this session's orders;
        returns the cancel's own ClOrdID."""
        o = self.orders.get(cl_ord_id, {"symbol": "", "side": "buy", "order_id": ""})
        clid = self.next_cl_ord_id()
        body: list = [(11, clid), (41, cl_ord_id), (55, o["symbol"]),
                      (54, "1" if o["side"] == "buy" else "2"), (60, fc.utc_ts())]
        if o["order_id"]:
            body.append((37, o["order_id"]))
        self._send("F", body)
        return clid

    async def exec_reports(self) -> AsyncIterator[ExecReport]:
        """ExecutionReports and OrderCancelRejects, in arrival order."""
        while True:
            er = await self._reports.get()
            if er is None:
                return
            yield er

    async def next_report(self, timeout: float = 5.0) -> ExecReport | None:
        """The next report, or None on timeout / close."""
        try:
            return await asyncio.wait_for(self._reports.get(), timeout)
        except asyncio.TimeoutError:
            return None

    # -- wire ------------------------------------------------------------------

    def _send(self, msg_type: str, body: list, *, seq: int | None = None,
              poss_dup: bool = False, orig_time: str | None = None) -> None:
        if self._writer is None:
            return
        if seq is None:
            seq = self.next_out
            self.next_out += 1
        now = fc.utc_ts()
        if msg_type in ("D", "F") and not poss_dup:
            self._store[seq] = (msg_type, body, now)
        self._writer.write(fc.encode(msg_type, self.team_id, self.target, seq,
                                     body, sending_time=now, poss_dup=poss_dup,
                                     orig_sending_time=orig_time))
        self._last_sent = time.monotonic()

    async def _heartbeat_loop(self) -> None:
        try:
            while not self.closed:
                await asyncio.sleep(max(self.heartbeat / 4, 0.25))
                if time.monotonic() - self._last_sent >= self.heartbeat:
                    self._send("0", [])
        except asyncio.CancelledError:
            pass

    async def _read_loop(self) -> None:
        dec = fc.FixStreamDecoder(max_buffer=1 << 22)
        try:
            while True:
                data = await self._reader.read(65536)
                if not data:
                    break
                self._recv_time = time.perf_counter()
                for m in dec.feed(data):
                    if isinstance(m, fc.FixMessage):
                        self._on_message(m)
        except (fc.FixParseError, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            return
        finally:
            for fut, exc in ((self._logon, FixLogonError("connection closed")),
                             (self._logout, None)):
                if fut is not None and not fut.done():
                    if exc is None:
                        fut.set_result(True)
                    else:
                        fut.set_exception(exc)
            if not self.closed:
                self.closed = True
                self._reports.put_nowait(None)

    def _on_message(self, m: fc.FixMessage) -> None:
        mt = m.msg_type
        try:
            seq = m.get_int(34)
        except fc.FixParseError:
            return
        if mt == "5" and self._logon is not None and not self._logon.done():
            self._logon.set_exception(FixLogonError(m.get_str(58) or "Logout"))
            return
        if mt == "4" and m.get(123) != b"Y":
            self.next_in = max(self.next_in, _f(m, 36, int, self.next_in))
            return
        if seq < self.next_in:
            return                                     # duplicate / resent
        if seq > self.next_in and mt not in ("A", "5"):
            if not self._awaiting_resend:
                self._awaiting_resend = True
                self._send("2", [(7, self.next_in), (16, 0)])
            return
        self.next_in = seq + 1
        if self._awaiting_resend and m.get(43) != b"Y":
            self._awaiting_resend = False
        if mt == "A":
            if self._logon is not None and not self._logon.done():
                self._logon.set_result(True)
        elif mt == "1":
            self._send("0", [(112, m.get_str(112) or "")])
        elif mt == "2":
            self._service_resend(_f(m, 7, int, 1), _f(m, 16, int, 0))
        elif mt == "4":
            self.next_in = max(self.next_in, _f(m, 36, int, self.next_in))
        elif mt == "5":
            if self._logout is not None and not self._logout.done():
                self._logout.set_result(True)
            if not self.closed:
                self._send("5", [])
        elif mt == "3":
            self.session_rejects.append(m.get_str(58) or "")
            logger.warning("FIX session reject: %s", m.get_str(58))
        elif mt in ("8", "9"):
            self._reports.put_nowait(self._report(m))

    def _service_resend(self, begin: int, end: int) -> None:
        last = self.next_out - 1
        end = last if end == 0 or end > last else end
        gap_start = None
        for s in range(max(begin, 1), end + 1):
            item = self._store.get(s)
            if item is None:
                gap_start = s if gap_start is None else gap_start
                continue
            if gap_start is not None:
                self._send("4", [(123, "Y"), (36, s)], seq=gap_start,
                           poss_dup=True, orig_time=fc.utc_ts())
                gap_start = None
            self._send(item[0], item[1], seq=s, poss_dup=True, orig_time=item[2])
        if gap_start is not None:
            self._send("4", [(123, "Y"), (36, end + 1)], seq=gap_start,
                       poss_dup=True, orig_time=fc.utc_ts())

    def _report(self, m: fc.FixMessage) -> ExecReport:
        er = ExecReport(
            msg_type=m.msg_type, exec_type=m.get_str(150, "") or "",
            ord_status=m.get_str(39, "") or "", cl_ord_id=m.get_str(11, "") or "",
            order_id=m.get_str(37, "") or "", symbol=m.get_str(55, "") or "",
            side={"1": "buy", "2": "sell", "5": "sell"}.get(m.get_str(54, ""), ""),
            last_px=_f(m, 31, float), last_qty=_f(m, 32, int),
            leaves=_f(m, 151, int), cum=_f(m, 14, int), avg_px=_f(m, 6, float),
            commission=_f(m, 12, float), liquidity=m.get_str(851, "") or "",
            text=m.get_str(58, "") or "", arena_code=m.get_str(20014, "") or "",
            orig_cl_ord_id=m.get_str(41, "") or "",
            recv_time=self._recv_time,
            fields={t: v.decode("ascii", "replace") for t, v in m.fields})
        o = self.orders.get(er.cl_ord_id)
        if o is not None and er.order_id not in ("", "NONE"):
            o["order_id"] = er.order_id
        return er
