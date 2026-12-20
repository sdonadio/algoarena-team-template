"""
exchange/gateway/md_publisher.py — the binary market-data feed (M15 §15.8–§15.11).

``MdPublisher`` turns the engine's broadcasts (BookSnapshot, the public
TradeExecution, SessionEvent) into the binary messages of
exchange/gateway/md_binary.py and publishes them:

* **UDP multicast** (LAN): group ``MD_MULTICAST_GROUP``, TTL 1, loopback on;
  messages concatenated into ≤ ``MD_MAX_DATAGRAM`` datagrams. Under
  ``latency_enabled`` the multicast is delayed to ``LATENCY_MS_DEFAULT``,
  the slowest public tier (decision §15.18.5). A host with no multicast
  route logs one warning and keeps going on TCP only (the hosted fallback).
* **TCP stream** (hosted; ``MD_TCP_PORT``): the same bytes after a mandatory
  ``L`` Login, with the subscriber's own latency tier (colocation keeps its
  value) and a per-subscriber outbound cap: past ``MD_TCP_MAX_BUFFER`` the
  subscriber is cut as a slow consumer — the engine is never back-pressured.
* **Recovery** (``MD_RECOVERY_PORT``; on the TCP stream in-band): ``R``
  retransmits the original bytes from a ring of ``MD_RETRANS_BUFFER``
  messages per channel, ``Q`` sends a snapshot (``I`` + ``B`` + ``S`` per
  instrument, seq 0, then ``Z last_seq``), ``X`` rejects.

Channels: channel 0 is the venue (every message; the TCP stream, and the
multicast group when no M14 regions week is on). In a regions week the
multicast carries one channel per region instead — 1 US, 2 LONDON, 3 TOKYO,
4 FX, on ``MD_MULTICAST_GROUP`` + (id − 1) in the last octet — each with
its own seq space; REGION_STATUS becomes a venue-wide ``S`` on that
region's channel.

Principle 1: nothing here runs unless ``WIRE_GATEWAY`` is set (the server
never imports gateway/ otherwise). With it set but the week's
``wire_protocols_enabled`` off, every transport carries Heartbeats only.
``on_broadcast`` never raises into the engine and never blocks: sends are
non-blocking ``sendto`` / buffered ``write`` from per-transport drain tasks.
"""

from __future__ import annotations

import asyncio
import ipaddress
import itertools
import logging
import socket
import ssl
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import exchange.config as config
from exchange.gateway import md_binary as md
from shared.messages import BookSnapshot, SessionEvent, TradeExecution

logger = logging.getLogger("arena.md")

FLAG = "wire_protocols_enabled"
# M14 regional channels (§15.11): id → region; group = base + (id − 1).
REGION_CHANNELS: dict[str, int] = {"US": 1, "LONDON": 2, "TOKYO": 3, "FX": 4}
VENUE_CHANNEL = 0

_PHASE_STATUS = {"preopen": md.PREOPEN, "open": md.OPEN,
                 "preclose": md.PRECLOSE, "closed": md.CLOSED}


@dataclass(slots=True)
class Instrument:
    """One directory entry; ``instr_id`` and ``price_exp`` never change."""

    instr_id: int
    symbol: str
    price_exp: int
    asset_class: int
    tick_size: float
    lot_size: int

    def encode(self, *, seq: int = 0, tick: int = 0, ts_ns: int = 0) -> bytes:
        return md.encode_instrument(
            self.instr_id, self.symbol, price_exp=self.price_exp,
            asset_class=self.asset_class, tick_size=self.tick_size,
            lot_size=self.lot_size, seq=seq, tick=tick, ts_ns=ts_ns)


class Channel:
    """A sequence space plus its retransmit ring of original bytes."""

    def __init__(self, cid: int, name: str, group: str | None, ring: int) -> None:
        self.id = cid
        self.name = name
        self.group = group
        self.seq = 0
        # (public release time, bytes). Retransmit never serves a message
        # before its public release: no peeking past the latency tier.
        self.ring: deque[tuple[float, bytes]] = deque(maxlen=max(1, ring))
        self.last_enq = 0.0
        self.announced: set[int] = set()

    def first_seq(self) -> int:
        return self.seq - len(self.ring) + 1

    def sequence(self, msg: bytes, release: float) -> bytes:
        self.seq += 1
        out = md.restamp(msg, self.seq)
        self.ring.append((release, out))
        return out

    def released_seq(self, now: float) -> int:
        """Highest seq whose public release time has passed."""
        if not self.ring:
            return self.seq
        if self.ring[-1][0] <= now:
            return self.seq
        # Release times are non-decreasing (one delay per channel), so walk
        # back from the tail only past the in-flight window.
        seq = self.seq
        for due, _ in reversed(self.ring):
            if due <= now:
                return seq
            seq -= 1
        return seq

    def get(self, from_seq: int, count: int, upto: int) -> list[bytes] | None:
        """Original bytes of ``from_seq … from_seq+count−1`` (clipped at
        ``upto``), or None when ``from_seq`` is out of the window."""
        first = self.first_seq()
        if from_seq < max(1, first) or from_seq > upto:
            return None
        last = min(from_seq + count - 1, upto)
        start = from_seq - first
        return [m for _, m in itertools.islice(self.ring, start,
                                               start + last - from_seq + 1)]


class Outbox:
    """An ordered delayed sender: one deque, one drain task (FIFO under every
    latency tier). ``sink`` is called with every item that is due."""

    def __init__(self, sink: Callable[[list[Any]], None], name: str = "") -> None:
        self.sink = sink
        self.name = name
        self.q: deque[tuple[float, Any, int]] = deque()
        self.bytes = 0
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.closed = False

    def put(self, item: Any, nbytes: int, delay: float) -> None:
        if self.closed:
            return
        self.q.append((time.monotonic() + max(0.0, delay), item, nbytes))
        self.bytes += nbytes
        loop = asyncio.get_running_loop()
        if self._task is None or self._loop is not loop or self._task.done():
            self._loop = loop
            self._wake = asyncio.Event()
            self._task = loop.create_task(self._run())
        self._wake.set()

    async def _run(self) -> None:
        try:
            while not self.closed:
                if not self.q:
                    self._wake.clear()
                    await self._wake.wait()
                    continue
                now = time.monotonic()
                due = self.q[0][0]
                if due > now:
                    await asyncio.sleep(due - now)
                    continue
                batch = []
                while self.q and self.q[0][0] <= now:
                    _, item, n = self.q.popleft()
                    self.bytes -= n
                    batch.append(item)
                try:
                    self.sink(batch)
                except Exception:
                    logger.exception("MD %s sink failed", self.name)
                # Let the engine run between batches.
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            pass

    def close(self) -> None:
        self.closed = True
        self.q.clear()
        self.bytes = 0
        if self._task is not None:
            self._task.cancel()


class RateLimiter:
    """Token bucket: ``rate`` requests per second, burst ``rate``."""

    def __init__(self, rate: float) -> None:
        self.rate = max(0.0, float(rate))
        self.tokens = self.rate
        self.t = time.monotonic()

    def take(self) -> bool:
        if self.rate <= 0:
            return True
        now = time.monotonic()
        self.tokens = min(self.rate, self.tokens + (now - self.t) * self.rate)
        self.t = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


class TcpSubscriber:
    """One MD-TCP stream connection (channel 0)."""

    def __init__(self, pub: "MdPublisher", writer: asyncio.StreamWriter,
                 team_id: str, tiered: bool) -> None:
        self.pub = pub
        self.writer = writer
        self.team_id = team_id
        self.tiered = tiered          # verified team → its own latency tier
        self.sent_seq = 0             # highest channel-0 seq written
        self.delay = pub.subscriber_delay(self)
        self.outbox = Outbox(self._sink, f"tcp:{team_id}")
        self.closed = False

    def put(self, msg: bytes, seq: int = 0) -> None:
        if self.closed:
            return
        try:
            buffered = self.writer.transport.get_write_buffer_size()
        except Exception:
            buffered = 0
        if self.outbox.bytes + buffered + len(msg) > config.MD_TCP_MAX_BUFFER:
            self.pub.stats["slow_consumers"] += 1
            logger.warning("MD slow consumer %s cut (%d B queued)", self.team_id,
                           self.outbox.bytes + buffered)
            self.close()
            return
        self.outbox.put((msg, seq), len(msg), self.delay)

    def _sink(self, batch: list[tuple[bytes, int]]) -> None:
        if self.closed:
            return
        data = b"".join(m for m, _ in batch)
        for _, seq in batch:
            if seq > self.sent_seq:
                self.sent_seq = seq
        try:
            self.writer.write(data)
            self.pub.stats["tcp_bytes"] += len(data)
        except Exception:
            self.close()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.outbox.close()
        self.pub.subscribers.discard(self)
        try:
            self.writer.close()
        except Exception:
            pass


class MdPublisher:
    """Encodes engine broadcasts and publishes them (module docstring)."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self.instruments: dict[str, Instrument] = {}
        self.by_id: dict[int, Instrument] = {}
        self._next_id = 1
        self.channels: dict[int, Channel] = {}
        self._channel(VENUE_CHANNEL)
        # Last BookUpdate per instrument, seq 0 (the snapshot's B).
        self.book_cache: dict[int, bytes] = {}
        self.subscribers: set[TcpSubscriber] = set()
        self.stats: dict[str, int] = {k: 0 for k in (
            "messages", "bytes", "datagrams", "mc_bytes", "mc_errors", "mc_drops",
            "tcp_bytes", "slow_consumers", "retransmits", "retrans_msgs",
            "rejects", "snapshots", "heartbeats", "errors")}
        self.encode_ns = 0            # cumulative on_broadcast cost (§15.14)
        self.started = False
        self._last_dir = 0.0
        self._mc_sock: socket.socket | None = None
        self._mc_enabled = False
        self._mc_outbox: Outbox | None = None
        self._err_logged = 0

    # ── configuration ──────────────────────────────────────────────────

    def data_on(self) -> bool:
        """The week's flag (not the permissive Scenario.flag default)."""
        scen = getattr(self.s, "scenario", None)
        return bool(scen is not None and scen.flags.get(FLAG, False))

    def wire(self) -> dict[str, Any]:
        return getattr(getattr(self.s, "scenario", None), "wire", None) or {}

    def md_mode(self) -> str:
        mode = str(self.wire().get("md", "both")).lower()
        return mode if mode in ("multicast", "tcp", "both", "off") else "both"

    def mc_data(self) -> bool:
        return self.data_on() and self.md_mode() in ("multicast", "both")

    def tcp_data(self) -> bool:
        return self.data_on() and self.md_mode() in ("tcp", "both")

    def depth(self) -> int:
        try:
            d = int(self.wire().get("md_depth", config.MD_BOOK_DEPTH))
        except (TypeError, ValueError):
            d = config.MD_BOOK_DEPTH
        return max(1, min(md.MAX_DEPTH, d))

    def regional(self) -> bool:
        regions = getattr(self.s, "regions", None)
        return bool(regions is not None and regions.active)

    def public_delay(self) -> float:
        """The multicast's delay: the slowest public tier under latency_enabled."""
        scen = getattr(self.s, "scenario", None)
        if scen is None or not scen.flag("latency_enabled"):
            return 0.0
        return max(0.0, min(float(config.LATENCY_MS_DEFAULT), 5000.0)) / 1000.0

    def subscriber_delay(self, sub: TcpSubscriber) -> float:
        """A verified team's own tier on the TCP stream; everyone else the
        public delay (an unverified id must not borrow a colocated tier)."""
        pub = self.public_delay()
        if pub <= 0:
            return 0.0
        tid = sub.team_id
        if sub.tiered and (tid in getattr(self.s, "portfolios", {})
                           or tid in getattr(self.s, "teacher_clients", set())):
            try:
                return float(self.s.latency_for(tid))
            except Exception:
                return pub
        return pub

    # ── channels and instruments ───────────────────────────────────────

    def _channel(self, cid: int) -> Channel:
        ch = self.channels.get(cid)
        if ch is None:
            name = "VENUE" if cid == VENUE_CHANNEL else next(
                (r for r, i in REGION_CHANNELS.items() if i == cid), str(cid))
            ch = Channel(cid, name, self._group_for(cid), config.MD_RETRANS_BUFFER)
            self.channels[cid] = ch
        return ch

    @staticmethod
    def _group_for(cid: int) -> str:
        base = ipaddress.IPv4Address(config.MD_MULTICAST_GROUP)
        return str(base + max(0, cid - 1))

    def channels_for(self, symbol: str | None) -> list[int]:
        """Channel ids a message about ``symbol`` (None = venue-wide) goes to."""
        if not self.regional():
            return [VENUE_CHANNEL]
        if symbol is None:
            return [VENUE_CHANNEL, *REGION_CHANNELS.values()]
        try:
            region = self.s.regions.region_of(symbol)
        except Exception:
            region = "US"
        return [VENUE_CHANNEL, REGION_CHANNELS.get(region, 1)]

    def _on_multicast(self, cid: int) -> bool:
        if self.regional():
            return cid != VENUE_CHANNEL
        return cid == VENUE_CHANNEL

    def instrument(self, symbol: str) -> Instrument:
        """The directory entry for ``symbol``, assigned on first sight."""
        inst = self.instruments.get(symbol)
        if inst is not None:
            return inst
        spec = (getattr(self.s, "specs", {}) or {}).get(symbol)
        tick = float(getattr(spec, "tick_size", 0.01) or 0.01)
        lot = int(getattr(spec, "lot_size", 1) or 1)
        cls_name = str(getattr(spec, "asset_class", "equity") or "equity")
        entry = (getattr(getattr(self.s, "registry", None), "securities", {}) or {}).get(symbol) or {}
        if getattr(entry.get("defn"), "asset_type", "") == "crypto":
            cls_name = "crypto"
        inst = Instrument(self._next_id, symbol[:16], md.price_exp_for_tick(tick),
                          md.ASSET_CLASS.get(cls_name, md.ASSET_CLASS_OTHER), tick, lot)
        self._next_id += 1
        self.instruments[symbol] = inst
        self.by_id[inst.instr_id] = inst
        return inst

    # ── the engine hook ────────────────────────────────────────────────

    def on_broadcast(self, message: Any) -> set[str] | None:
        """Called by ExchangeServer._broadcast before the WS fan-out.

        Returns the team ids that must NOT get this message on WebSocket
        (a binary-only region's books, §15.11), or None. Never raises.
        """
        if not self.data_on():
            return None
        t0 = time.perf_counter_ns()
        try:
            if not self.started:
                self._start()
            if isinstance(message, BookSnapshot):
                self._on_book(message)
                return self._ws_suppressed(message.symbol)
            if isinstance(message, TradeExecution):
                self._on_trade(message)
            elif isinstance(message, SessionEvent):
                self._on_event(message)
        except Exception:
            self.stats["errors"] += 1
            if self._err_logged < 5:
                self._err_logged += 1
                logger.exception("MD publish failed (feed continues)")
        finally:
            self.encode_ns += time.perf_counter_ns() - t0
        return None

    def _ws_suppressed(self, symbol: str) -> set[str] | None:
        by_region = self.wire().get("by_region")
        if not by_region or not self.regional():
            return None
        try:
            rule = by_region.get(self.s.regions.region_of(symbol)) or {}
        except Exception:
            return None
        allowed = rule.get("md")
        if not allowed or "ws" in allowed:
            return None
        teachers = getattr(self.s, "teacher_clients", set())
        out = set()
        for tid in list(self.s.clients):
            p = self.s.portfolios.get(tid)
            if tid in teachers or (p is not None and p.role == "observer"):
                continue
            out.add(tid)
        return out or None

    def _flags_for(self, symbol: str) -> int:
        flags = 0
        cb = getattr(self.s, "circuit_breaker", None)
        try:
            if cb is not None and cb.is_halted(symbol):
                flags |= md.BOOK_HALTED
        except Exception:
            pass
        book = self.s.books.get(symbol)
        if getattr(self.s, "auction_phase", None) or getattr(book, "auction_mode", False):
            flags |= md.BOOK_AUCTION
        if symbol in getattr(self.s, "ssr_active", ()):
            flags |= md.BOOK_SSR
        return flags

    def _on_book(self, snap: BookSnapshot) -> None:
        inst = self.instrument(snap.symbol)
        e = inst.price_exp
        depth = self.depth()
        msg = md.encode_book(
            inst.instr_id,
            [(md.to_mantissa(p, e), q) for p, q, *_ in snap.bids[:depth]],
            [(md.to_mantissa(p, e), q) for p, q, *_ in snap.asks[:depth]],
            depth=depth, flags=self._flags_for(snap.symbol),
            ref_price=md.to_mantissa(snap.ref_price, e),
            microprice=md.to_mantissa(snap.microprice, e),
            tick=int(self.s.tick), ts_ns=time.time_ns())
        self.book_cache[inst.instr_id] = msg
        self._publish(msg, snap.symbol)

    def _on_trade(self, tr: TradeExecution) -> None:
        inst = self.instrument(tr.symbol)
        flags = md.TRADE_AUCTION_CROSS if getattr(self.s, "auction_phase", None) else 0
        msg = md.encode_trade(
            inst.instr_id, md.to_mantissa(tr.price, inst.price_exp), tr.quantity,
            tr.aggressor, flags=flags, match_no=int(getattr(self.s, "trade_count", 0)),
            tick=int(self.s.tick), ts_ns=time.time_ns())
        self._publish(msg, tr.symbol)

    def _on_event(self, ev: SessionEvent) -> None:
        name, data = ev.event, ev.data or {}
        tick, ts = int(self.s.tick), time.time_ns()
        venue = md.ALL_INSTRUMENTS

        def status(sym: str | None, st: int, reason: int = 0, value: int = 0) -> None:
            iid = venue if sym is None else self.instrument(sym).instr_id
            self._publish(md.encode_status(iid, st, reason=reason, value=value,
                                           tick=tick, ts_ns=ts), sym)

        ticks_left = int(getattr(self.s, "auction_ticks_left", 0) or 0)
        if name == "SESSION_PREOPEN":
            status(None, md.PREOPEN, value=int(data.get("ticks", ticks_left) or 0))
        elif name == "SESSION_OPEN":
            status(None, md.OPEN)
        elif name == "SESSION_PRECLOSE":
            status(None, md.PRECLOSE, value=int(data.get("ticks", ticks_left) or 0))
        elif name == "SESSION_CLOSED":
            status(None, md.CLOSED)
        elif name == "TRADING_HALT" and data.get("symbol") in self.s.books:
            status(data["symbol"], md.HALTED, _halt_reason(str(data.get("reason", ""))),
                   int(float(data.get("duration", 0) or 0)))
        elif name == "TRADING_RESUMED" and data.get("symbol") in self.s.books:
            status(data["symbol"], md.RESUMED)
        elif name == "MARKET_HALT":
            status(None, md.HALTED, md.REASON_MARKET_WIDE,
                   int(float(data.get("duration", 0) or 0)))
        elif name == "MARKET_RESUMED":
            status(None, md.RESUMED, md.REASON_MARKET_WIDE)
        elif name == "SSR_ON" and data.get("symbol") in self.s.books:
            status(data["symbol"], md.SSR_ON)
        elif name in ("LISTING", "IPO_LISTED"):
            syms = data.get("symbols") or [data.get("symbol")]
            for sym in syms:
                if sym in self.s.books:
                    self._announce(sym)
        elif name == "REGION_STATUS" and self.regional():
            self._on_region_status(data, tick, ts)

    def _on_region_status(self, data: dict, tick: int, ts: int) -> None:
        """M14: a region's phase change → venue-wide S on that region's
        multicast channel, and one S per instrument on the venue channel."""
        for region, info in (data.get("changed") or {}).items():
            st = _PHASE_STATUS.get(str((info or {}).get("to", "")))
            cid = REGION_CHANNELS.get(region)
            if st is None or cid is None:
                continue
            now = time.monotonic()
            self._emit(md.encode_status(md.ALL_INSTRUMENTS, st, tick=tick, ts_ns=ts),
                       [cid], now)
            for sym in list(self.s.books):
                if self.s.regions.region_of(sym) == region:
                    self._emit(md.encode_status(self.instrument(sym).instr_id, st,
                                                tick=tick, ts_ns=ts),
                               [VENUE_CHANNEL], now)

    # ── sequencing and fan-out ─────────────────────────────────────────

    def _announce(self, symbol: str) -> None:
        """Directory entry for ``symbol`` on its channels (once per channel)."""
        inst = self.instrument(symbol)
        now = time.monotonic()
        for cid in self.channels_for(symbol):
            ch = self._channel(cid)
            if inst.instr_id not in ch.announced:
                ch.announced.add(inst.instr_id)
                self._emit(inst.encode(tick=int(self.s.tick), ts_ns=time.time_ns()),
                           [cid], now)

    def _publish(self, msg: bytes, symbol: str | None) -> None:
        if symbol is not None:
            self._announce(symbol)
        self._emit(msg, self.channels_for(symbol), time.monotonic())

    def _emit(self, msg: bytes, cids: list[int], now: float) -> None:
        delay = self.public_delay()
        mc, tcp = self.mc_data(), self.tcp_data()
        for cid in cids:
            ch = self._channel(cid)
            out = ch.sequence(msg, now + delay)
            ch.last_enq = now
            self.stats["messages"] += 1
            self.stats["bytes"] += len(out)
            if mc and self._mc_enabled and self._on_multicast(cid):
                self._mc_put(ch.group, out, delay)
            if tcp and cid == VENUE_CHANNEL:
                for sub in list(self.subscribers):
                    sub.put(out, ch.seq)

    def _start(self) -> None:
        """Channel start (the flag turned on): the whole directory."""
        self.started = True
        self._directory()

    def _directory(self) -> None:
        """Re-send the InstrumentDirectory of every listed symbol."""
        self._last_dir = time.monotonic()
        tick, ts = int(self.s.tick), time.time_ns()
        now = time.monotonic()
        for sym in list(self.s.books):
            inst = self.instrument(sym)
            cids = self.channels_for(sym)
            for cid in cids:
                self._channel(cid).announced.add(inst.instr_id)
            self._emit(inst.encode(tick=tick, ts_ns=ts), cids, now)

    # ── snapshots and retransmits ──────────────────────────────────────

    def instrument_status(self, symbol: str) -> tuple[int, int]:
        """(status, reason) of one instrument right now."""
        cb = getattr(self.s, "circuit_breaker", None)
        try:
            if cb is not None and cb.is_halted(symbol):
                return md.HALTED, (md.REASON_MARKET_WIDE if cb.market_halted
                                   else md.REASON_VOLATILITY)
        except Exception:
            pass
        if self.regional() and getattr(self.s, "session_open", False):
            try:
                return _PHASE_STATUS.get(self.s.regions.symbol_phase(symbol), md.OPEN), 0
            except Exception:
                pass
        return self.venue_status()

    def venue_status(self) -> tuple[int, int]:
        cb = getattr(self.s, "circuit_breaker", None)
        if cb is not None and getattr(cb, "market_halted", False):
            return md.HALTED, md.REASON_MARKET_WIDE
        phase = getattr(self.s, "auction_phase", None)
        if phase == "preopen":
            return md.PREOPEN, 0
        if phase == "preclose":
            return md.PRECLOSE, 0
        return (md.OPEN if getattr(self.s, "session_open", False) else md.CLOSED), 0

    def snapshot(self, cid: int = VENUE_CHANNEL,
                 instr_id: int = md.ALL_INSTRUMENTS) -> list[bytes]:
        """I + B + S (seq 0) per instrument on the channel, then Z last_seq."""
        ch = self._channel(cid)
        tick, ts = int(self.s.tick), time.time_ns()
        out: list[bytes] = []
        n = 0
        for sym in list(self.s.books):
            inst = self.instruments.get(sym)
            if inst is None or inst.instr_id not in ch.announced:
                continue
            if instr_id != md.ALL_INSTRUMENTS and inst.instr_id != instr_id:
                continue
            n += 1
            out.append(inst.encode(tick=tick, ts_ns=ts))
            book = self.book_cache.get(inst.instr_id)
            if book is not None:
                out.append(book)                      # cached with seq 0
            st, reason = self.instrument_status(sym)
            out.append(md.encode_status(inst.instr_id, st, reason=reason,
                                        tick=tick, ts_ns=ts))
        if instr_id == md.ALL_INSTRUMENTS:
            st, reason = self.venue_status()
            out.append(md.encode_status(md.ALL_INSTRUMENTS, st, reason=reason,
                                        tick=tick, ts_ns=ts))
        out.append(md.encode_snapshot_complete(ch.seq, n, channel=cid,
                                               tick=tick, ts_ns=ts))
        self.stats["snapshots"] += 1
        return out

    def retransmit(self, cid: int, from_seq: int, count: int,
                   upto: int | None = None) -> list[bytes]:
        """Original bytes, or a single ``X``. ``upto`` bounds what the
        requester may see (its own sent watermark; default: public release)."""
        if count <= 0 or count > config.MD_RETRANS_MAX:
            self.stats["rejects"] += 1
            return [md.encode_retransmit_reject(from_seq, md.REJ_COUNT_TOO_LARGE)]
        ch = self.channels.get(cid)
        if ch is None:
            self.stats["rejects"] += 1
            return [md.encode_retransmit_reject(from_seq, md.REJ_OUT_OF_WINDOW)]
        limit = ch.released_seq(time.monotonic()) if upto is None else min(upto, ch.seq)
        msgs = ch.get(from_seq, count, limit)
        if msgs is None:
            self.stats["rejects"] += 1
            return [md.encode_retransmit_reject(from_seq, md.REJ_OUT_OF_WINDOW)]
        self.stats["retransmits"] += 1
        self.stats["retrans_msgs"] += len(msgs)
        return msgs

    # ── timers ─────────────────────────────────────────────────────────

    async def run(self) -> None:
        """Heartbeats, directory refresh, flag transitions. Never raises."""
        period = max(0.05, min(0.25, config.MD_HEARTBEAT_SEC / 4))
        try:
            while True:
                await asyncio.sleep(period)
                try:
                    self.on_timer()
                except Exception:
                    self.stats["errors"] += 1
                    logger.exception("MD timer failed (feed continues)")
        except asyncio.CancelledError:
            self.close()
            raise

    def on_timer(self) -> None:
        now = time.monotonic()
        data = self.data_on()
        if data and not self.started:
            self._start()
        elif not data and self.started:
            self.started = False
        if data and now - self._last_dir >= config.MD_DIRECTORY_SEC:
            self._directory()
        for sub in list(self.subscribers):
            sub.delay = self.subscriber_delay(sub)
        hb = config.MD_HEARTBEAT_SEC
        delay = self.public_delay()
        mc, tcp = self.mc_data(), self.tcp_data()
        tick = int(getattr(self.s, "tick", 0))
        for cid, ch in list(self.channels.items()):
            if now - ch.last_enq < hb:
                continue
            if cid != VENUE_CHANNEL and not (data and self.regional()):
                continue
            ch.last_enq = now
            self.stats["heartbeats"] += 1
            if self._mc_enabled and self._on_multicast(cid):
                self._mc_put(ch.group, md.encode_heartbeat(
                    ch.seq if mc else 0, tick=tick, ts_ns=time.time_ns()), delay)
            if cid == VENUE_CHANNEL:
                h = md.encode_heartbeat(ch.seq if tcp else 0, tick=tick,
                                        ts_ns=time.time_ns())
                for sub in list(self.subscribers):
                    sub.put(h, 0)

    # ── multicast ──────────────────────────────────────────────────────

    def open_multicast(self) -> bool:
        """Create the sending socket. False (TCP only) when the host has none."""
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL,
                            max(0, min(255, config.MD_MULTICAST_TTL)))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
            if config.MD_MULTICAST_IFACE and config.MD_MULTICAST_IFACE != "0.0.0.0":
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                                socket.inet_aton(config.MD_MULTICAST_IFACE))
            sock.setblocking(False)
        except OSError as exc:
            logger.warning("MD multicast unavailable (%s) — TCP stream only", exc)
            return False
        self._mc_sock = sock
        self._mc_enabled = True
        return True

    def _mc_put(self, group: str | None, msg: bytes, delay: float) -> None:
        if self._mc_outbox is None:
            self._mc_outbox = Outbox(self._mc_sink, "multicast")
        self._mc_outbox.put((group, msg), len(msg), delay)

    def _mc_sink(self, batch: list[tuple[str, bytes]]) -> None:
        if self._mc_sock is None:
            return
        by_group: dict[str, list[bytes]] = {}
        for group, msg in batch:
            by_group.setdefault(group, []).append(msg)
        for group, msgs in by_group.items():
            for dgram in md.pack_datagrams(msgs, config.MD_MAX_DATAGRAM):
                try:
                    self._mc_sock.sendto(dgram, (group, config.MD_MULTICAST_PORT))
                    self.stats["datagrams"] += 1
                    self.stats["mc_bytes"] += len(dgram)
                except BlockingIOError:
                    self.stats["mc_drops"] += 1
                except OSError as exc:
                    self.stats["mc_errors"] += 1
                    if self.stats["mc_errors"] == 1:
                        logger.warning("MD multicast send failed (%s) — no "
                                       "multicast route? Use the TCP stream.", exc)
                    if self.stats["mc_errors"] >= 50 and self.stats["datagrams"] == 0:
                        logger.warning("MD multicast disabled after %d failures",
                                       self.stats["mc_errors"])
                        self._mc_enabled = False
                        return

    def close(self) -> None:
        for sub in list(self.subscribers):
            sub.close()
        if self._mc_outbox is not None:
            self._mc_outbox.close()
        if self._mc_sock is not None:
            try:
                self._mc_sock.close()
            except OSError:
                pass
            self._mc_sock = None
        self._mc_enabled = False


def _halt_reason(text: str) -> int:
    t = text.lower()
    if "teacher" in t or "manual" in t:
        return md.REASON_TEACHER
    if "shock" in t:
        return md.REASON_SHOCK
    return md.REASON_VOLATILITY


# ── TCP listeners: the MD stream and the recovery port ──────────────────────

class _ConnGate:
    """Total and per-IP connection caps (§15.16)."""

    def __init__(self, total: int, per_ip: int) -> None:
        self.total, self.per_ip = total, per_ip
        self.n = 0
        self.by_ip: dict[str, int] = {}

    def enter(self, ip: str) -> bool:
        if self.n >= self.total or self.by_ip.get(ip, 0) >= self.per_ip:
            return False
        self.n += 1
        self.by_ip[ip] = self.by_ip.get(ip, 0) + 1
        return True

    def leave(self, ip: str) -> None:
        self.n -= 1
        left = self.by_ip.get(ip, 1) - 1
        if left <= 0:
            self.by_ip.pop(ip, None)
        else:
            self.by_ip[ip] = left


async def read_request(reader: asyncio.StreamReader, timeout: float) -> dict | None:
    """One client request with its exact size, or None (close the connection)."""
    try:
        head = await asyncio.wait_for(reader.readexactly(md.HDR.size), timeout)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
        return None
    msg_len, t = head[0] | head[1] << 8, head[2]
    if t not in md.REQUEST_TYPES or msg_len != md.SIZES[t]:
        return None
    try:
        body = await asyncio.wait_for(reader.readexactly(msg_len - md.HDR.size), timeout)
    except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError):
        return None
    return md.decode_one(head + body)


def _peer_ip(writer: asyncio.StreamWriter) -> str:
    peer = writer.get_extra_info("peername")
    return str(peer[0]) if peer else "?"


def _check_login(req: dict) -> tuple[bool, bool]:
    """(accepted, tiered). Hosted (AUTH_REQUIRED): the token must match the
    claimed bot's team (tiered) or any team (observer rule, public delay)."""
    if not config.AUTH_REQUIRED:
        return True, True
    from shared import auth
    token, team_id = req.get("token", ""), req.get("team_id", "")
    team = auth.team_for_bot(team_id, config.ROSTER_PATH)
    if team is not None and auth.verify(team, token):
        return True, True
    return bool(auth.verify_any(token)), False


def _write(writer: asyncio.StreamWriter, msgs: list[bytes]) -> bool:
    """Write without awaiting; False past the outbound cap (cut the client)."""
    try:
        if writer.transport.get_write_buffer_size() > config.MD_TCP_MAX_BUFFER:
            return False
        writer.write(b"".join(msgs))
        return True
    except Exception:
        return False


async def _handle_request(pub: MdPublisher, req: dict, writer: asyncio.StreamWriter,
                          limiter: RateLimiter, *, sub: TcpSubscriber | None = None
                          ) -> bool:
    """Serve one R/Q. Returns False when the connection must close."""
    t = ord(req["type"])
    from_seq = int(req.get("from_seq", 0))
    if not limiter.take():
        pub.stats["rejects"] += 1
        return _write(writer, [md.encode_retransmit_reject(from_seq, md.REJ_RATE_LIMITED)])
    cid = int(req.get("channel", 0))
    if t == md.RETRANS_REQ:
        upto = sub.sent_seq if sub is not None else None
        if sub is not None:
            cid = VENUE_CHANNEL
        return _write(writer, pub.retransmit(cid, from_seq, int(req["count"]), upto))
    if t == md.SNAP_REQ:
        if sub is not None:
            for m in pub.snapshot(VENUE_CHANNEL, int(req["instr_id"])):
                sub.put(m, 0)                      # in order with the live stream
            return not sub.closed
        if cid not in pub.channels:
            return _write(writer, [md.encode_retransmit_reject(0, md.REJ_OUT_OF_WINDOW)])
        msgs = pub.snapshot(cid, int(req["instr_id"]))
        delay = pub.public_delay()
        if delay > 0:
            await asyncio.sleep(delay)             # no faster than the multicast
        return _write(writer, msgs)
    return True                                    # a second L: ignored


async def serve_recovery_conn(pub: MdPublisher, reader: asyncio.StreamReader,
                              writer: asyncio.StreamWriter, gate: _ConnGate) -> None:
    ip = _peer_ip(writer)
    if not gate.enter(ip):
        writer.close()
        return
    limiter = RateLimiter(config.MD_RECOVERY_PER_SEC)
    logged_in = not config.AUTH_REQUIRED
    try:
        while True:
            req = await read_request(reader, config.MD_RECOVERY_IDLE_SEC)
            if req is None:
                break
            if req["type"] == "L":
                ok, _ = _check_login(req)
                if not ok:
                    break
                logged_in = True
                continue
            if not logged_in:
                pub.stats["rejects"] += 1
                if not _write(writer, [md.encode_retransmit_reject(
                        int(req.get("from_seq", 0)), md.REJ_NOT_LOGGED_IN)]):
                    break
                continue
            if not await _handle_request(pub, req, writer, limiter):
                break
    except Exception:
        logger.exception("MD recovery connection failed")
    finally:
        gate.leave(ip)
        try:
            writer.close()
        except Exception:
            pass


async def serve_stream_conn(pub: MdPublisher, reader: asyncio.StreamReader,
                            writer: asyncio.StreamWriter, gate: _ConnGate) -> None:
    ip = _peer_ip(writer)
    if not gate.enter(ip):
        writer.close()
        return
    sub: TcpSubscriber | None = None
    try:
        req = await read_request(reader, config.MD_LOGIN_TIMEOUT_SEC)
        if req is None or req["type"] != "L":
            return
        ok, tiered = _check_login(req)
        if not ok:
            return
        sub = TcpSubscriber(pub, writer, req.get("team_id", "") or "?", tiered)
        pub.subscribers.add(sub)
        logger.info("MD-TCP subscriber %s from %s", sub.team_id, ip)
        limiter = RateLimiter(config.MD_RECOVERY_PER_SEC)
        while not sub.closed:
            req = await read_request(reader, 3600.0)
            if req is None or sub.closed:
                break
            if not await _handle_request(pub, req, writer, limiter, sub=sub):
                break
    except Exception:
        logger.exception("MD stream connection failed")
    finally:
        gate.leave(ip)
        if sub is not None:
            sub.close()
        else:
            try:
                writer.close()
            except Exception:
                pass


def tls_context() -> ssl.SSLContext | None:
    """Server TLS from FIX_TLS_CERT/KEY, or None."""
    if not config.FIX_TLS_CERT:
        return None
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(config.FIX_TLS_CERT, config.FIX_TLS_KEY or None)
    return ctx


def plaintext_refused(ctx: ssl.SSLContext | None) -> bool:
    """§15.16: no plaintext listener carrying tokens when AUTH_REQUIRED."""
    return config.AUTH_REQUIRED and ctx is None and not config.FIX_ALLOW_PLAINTEXT


async def open_md_tcp(pub: MdPublisher, host: str, port: int,
                      ctx: ssl.SSLContext | None = None) -> asyncio.Server:
    """Bind the MD-TCP stream listener (port 0 = ephemeral, for tests)."""
    gate = _ConnGate(config.MD_MAX_SUBSCRIBERS, config.MD_MAX_CONN_PER_IP)
    srv = await asyncio.start_server(
        lambda r, w: serve_stream_conn(pub, r, w, gate), host, port, ssl=ctx,
        limit=4096)
    logger.info("MD-TCP stream on %s:%d%s", host, port, " (TLS)" if ctx else "")
    return srv


async def open_recovery(pub: MdPublisher, host: str, port: int,
                        ctx: ssl.SSLContext | None = None) -> asyncio.Server:
    """Bind the recovery-port listener (port 0 = ephemeral, for tests)."""
    gate = _ConnGate(config.MD_MAX_SUBSCRIBERS, config.MD_MAX_CONN_PER_IP)
    srv = await asyncio.start_server(
        lambda r, w: serve_recovery_conn(pub, r, w, gate), host, port, ssl=ctx,
        limit=4096)
    logger.info("MD recovery on %s:%d%s", host, port, " (TLS)" if ctx else "")
    return srv


async def serve_md_tcp(pub: MdPublisher, host: str, port: int,
                       ctx: ssl.SSLContext | None) -> None:
    srv = await open_md_tcp(pub, host, port, ctx)
    async with srv:
        await srv.serve_forever()


async def serve_recovery(pub: MdPublisher, host: str, port: int,
                         ctx: ssl.SSLContext | None) -> None:
    srv = await open_recovery(pub, host, port, ctx)
    async with srv:
        await srv.serve_forever()


_UNSET: Any = object()


def start_md(server: Any, ctx: Any = _UNSET) -> list[Awaitable]:
    """Attach the publisher to ``server`` and return its tasks for main()'s
    gather: the timer loop, the MD-TCP stream and the recovery port.

    ``exchange.gateway.start_gateway`` passes the TLS context it already
    built and vetted under §15.16 (``ctx``, possibly None for plaintext).
    Called on its own, the context is built here and the plaintext rule is
    applied here: TCP listeners are not started, the timer loop still is."""
    pub = MdPublisher(server)
    server.md = pub
    pub.open_multicast()
    tasks: list[Awaitable] = [pub.run()]
    if ctx is _UNSET:
        try:
            ctx = tls_context()
        except (OSError, ssl.SSLError) as exc:
            logger.error("MD TLS certificate unusable (%s) — TCP listeners not started", exc)
            return tasks
        if plaintext_refused(ctx):
            logger.error("AUTH_REQUIRED without FIX_TLS_CERT — MD-TCP and recovery "
                         "not started (set FIX_ALLOW_PLAINTEXT=true on a classroom LAN)")
            return tasks
    tasks += [serve_md_tcp(pub, config.MD_BIND, config.MD_TCP_PORT, ctx),
              serve_recovery(pub, config.MD_BIND, config.MD_RECOVERY_PORT, ctx)]
    return tasks


__all__ = ["MdPublisher", "Channel", "Outbox", "TcpSubscriber", "start_md",
           "open_md_tcp", "open_recovery", "serve_md_tcp", "serve_recovery",
           "REGION_CHANNELS", "FLAG"]
