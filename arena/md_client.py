"""
arena/md_client.py — a binary market-data client (M15 §15.9, §15.12).

    from arena.md_client import MdClient

    async def main():
        md = MdClient("alpha_trader_1", token, transport="tcp", host="arena.example.org")
        md.on_trade = lambda sym, px, qty, side, match_no: print(sym, px, qty)
        await md.run()                       # until md.close()

``transport="multicast"`` joins the venue's UDP group (a classroom LAN or a
local venue) and asks the recovery port for anything it misses;
``transport="tcp"`` logs in to the MD-TCP stream (the hosted venue: no
multicast in a cloud VPC) and recovers in-band on the same connection.

``books[symbol]`` holds float prices (the instrument directory's exponent
is applied for you); ``on_book`` / ``on_trade`` / ``on_status`` fire as
messages are applied, always in sequence order.

The gap / recovery algorithm (FeedState, pure and unit-tested):

1. ``seq == expected`` → apply. ``seq < expected`` → duplicate, drop.
   ``seq > expected`` → a gap: buffer, and request ``R expected … seq−1``.
2. Retransmitted messages are the original bytes, so they slot in as if
   they had arrived on time; buffered messages drain behind them.
3. ``X`` (out of window / rate limited) or a stalled request → ``Q``:
   apply the snapshot (``I``/``B``/``S``, seq 0), drop buffered messages
   with ``seq ≤ last_seq``, apply the rest, ``expected = last_seq + 1``.
4. A Heartbeat carries the last seq sent, so an idle tail gap is noticed.
5. ``seq == 1`` again, or far below ``expected``: the venue restarted —
   reset and start over.

BookUpdates are full top-N state, so a client that only needs books could
ignore gaps altogether; Trades and Status are what recovery protects.
"""

from __future__ import annotations

import asyncio
import os
import socket
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from exchange.gateway import md_binary as md

RECOVERY_TIMEOUT_SEC = 2.0
MAX_BUFFERED = 100_000


@dataclass
class Instrument:
    instr_id: int
    symbol: str
    price_exp: int
    asset_class: int
    tick_size: float
    lot: int


@dataclass
class Book:
    """One instrument's top-N book with float prices."""

    symbol: str
    bids: list[tuple[float, int]] = field(default_factory=list)
    asks: list[tuple[float, int]] = field(default_factory=list)
    ref_price: float | None = None
    microprice: float | None = None
    flags: int = 0
    tick: int = 0
    ts_ns: int = 0
    seq: int = 0

    @property
    def halted(self) -> bool:
        return bool(self.flags & md.BOOK_HALTED)

    @property
    def best_bid(self) -> float | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0][0] if self.asks else None


class FeedState:
    """Sequencing and recovery for one channel (no I/O).

    ``feed(msg)`` takes a decoded message (md.decode_one) and returns the
    requests to send (encoded R/Q bytes). Messages are handed, in order and
    exactly once, to ``apply(msg)``; a snapshot's seq-0 messages too.
    """

    def __init__(self, apply: Callable[[dict], None], *, channel: int = 0,
                 retrans_max: int = 1000, window: int = 65536,
                 max_buffered: int = MAX_BUFFERED) -> None:
        self.apply = apply
        self.channel = channel
        self.retrans_max = retrans_max
        self.window = window
        self.max_buffered = max_buffered
        self.expected: int | None = None
        self.mode = "live"                    # live | retrans | snapshot
        self.buffer: dict[int, dict] = {}
        self.snap: list[dict] = []
        self.pending_until = 0                # last seq of the outstanding R
        self.since = 0.0                      # when the current recovery began
        self.stats = {"applied": 0, "duplicates": 0, "gaps": 0, "retransmit_requests": 0,
                      "snapshot_requests": 0, "snapshots": 0, "rejects": 0, "restarts": 0}

    # ── requests ─────────────────────────────────────────────────────────

    def _R(self, from_seq: int, count: int) -> list[bytes]:
        count = max(1, min(count, self.retrans_max))
        self.mode = "retrans"
        self.pending_until = from_seq + count - 1
        self.since = time.monotonic()
        self.stats["retransmit_requests"] += 1
        return [md.encode_retransmit_request(from_seq, count, channel=self.channel)]

    def _Q(self) -> list[bytes]:
        self.mode = "snapshot"
        self.snap = []
        self.since = time.monotonic()
        self.stats["snapshot_requests"] += 1
        return [md.encode_snapshot_request(md.ALL_INSTRUMENTS, channel=self.channel)]

    # ── input ────────────────────────────────────────────────────────────

    def feed(self, m: dict) -> list[bytes]:
        t, seq = m["type"], m["seq"]
        if t == "Z":
            return self._on_snapshot_complete(m)
        if t == "X":
            self.stats["rejects"] += 1
            return [] if self.mode == "snapshot" else self._Q()
        if t == "H":
            return self._on_heartbeat(seq)
        if seq == 0:                          # a snapshot's I / B / S
            if self.mode == "snapshot":
                self.snap.append(m)
            return []
        if self.expected is not None and (
                (seq == 1 and self.expected > 2) or seq + self.window < self.expected):
            self._restart()
        if self.expected is None:
            if seq == 1:
                self.expected = 1
            else:
                self.buffer[seq] = m
                return [] if self.mode == "snapshot" else self._Q()
        if seq < self.expected:
            self.stats["duplicates"] += 1
            return []
        if self.mode == "snapshot" or seq > self.expected:
            if seq not in self.buffer:
                self.buffer[seq] = m
            if len(self.buffer) > self.max_buffered:
                self.buffer.clear()
                return [] if self.mode == "snapshot" else self._Q()
            if self.mode == "live":
                self.stats["gaps"] += 1
                return self._R(self.expected, seq - self.expected)
            return []
        self._apply(m)
        return self._drain()

    def _on_heartbeat(self, seq: int) -> list[bytes]:
        if seq == 0 or self.mode == "snapshot":
            return []
        if self.expected is None:
            return self._Q()
        if seq + 1 < self.expected - self.window:
            self._restart()
            return self._Q()
        if seq >= self.expected and self.mode == "live":
            self.stats["gaps"] += 1
            return self._R(self.expected, seq - self.expected + 1)
        return []

    def _on_snapshot_complete(self, z: dict) -> list[bytes]:
        if self.mode != "snapshot":
            return []
        last = z["last_seq"]
        self.stats["snapshots"] += 1
        if self.expected is None or last + 1 >= self.expected:
            for m in self.snap:
                self.apply(m)
            self.expected = last + 1
        self.snap = []
        for s in [s for s in self.buffer if s < self.expected]:
            del self.buffer[s]
        self.mode = "live"
        return self._drain()

    def _apply(self, m: dict) -> None:
        self.apply(m)
        self.stats["applied"] += 1
        self.expected = m["seq"] + 1

    def _drain(self) -> list[bytes]:
        while self.expected in self.buffer:
            self._apply(self.buffer.pop(self.expected))
        if not self.buffer:
            if self.mode == "retrans":
                self.mode = "live"
            return []
        if self.mode == "retrans" and self.expected <= self.pending_until:
            return []                         # the outstanding R covers it
        nxt = min(self.buffer)
        self.stats["gaps"] += 1
        return self._R(self.expected, nxt - self.expected)

    def poll(self, now: float | None = None,
             timeout: float = RECOVERY_TIMEOUT_SEC) -> list[bytes]:
        """Call periodically: a stalled retransmit becomes a snapshot, a
        stalled snapshot is asked again."""
        now = time.monotonic() if now is None else now
        if self.mode in ("retrans", "snapshot") and now - self.since > timeout:
            return self._Q()
        return []

    def _restart(self) -> None:
        self.stats["restarts"] += 1
        self.expected = None
        self.buffer.clear()
        self.snap = []
        self.mode = "live"


class MdClient:
    """Binary market-data subscriber with gap recovery (module docstring)."""

    def __init__(self, team_id: str | None = None, token: str | None = None, *,
                 transport: str = "tcp", host: str | None = None,
                 port: int | None = None, recovery_port: int | None = None,
                 group: str | None = None, mc_port: int | None = None,
                 iface: str = "0.0.0.0", channel: int = 0,
                 tls: bool | ssl.SSLContext | None = None) -> None:
        if transport not in ("tcp", "multicast"):
            raise ValueError("transport must be 'tcp' or 'multicast'")
        self.team_id = team_id or os.environ.get("TEAM_ID", "md_client")
        self.token = token if token is not None else os.environ.get("ARENA_TOKEN", "")
        self.transport = transport
        self.host = host or os.environ.get("EXCHANGE_HOST", "localhost")
        self.port = port or int(os.environ.get("MD_TCP_PORT", "31002"))
        self.recovery_port = recovery_port or int(os.environ.get("MD_RECOVERY_PORT", "31003"))
        self.group = group or os.environ.get("MD_MULTICAST_GROUP", "239.192.15.1")
        self.mc_port = mc_port or int(os.environ.get("MD_MULTICAST_PORT", "31001"))
        self.iface = iface
        self.channel = channel
        self.tls = tls
        self.instruments: dict[int, Instrument] = {}
        self.books: dict[str, Book] = {}
        self.status: dict[str | None, int] = {}
        self.trades: int = 0
        self.last_recv_ns = 0
        self.feed_latency_ns: list[int] = []
        self.on_book: Callable[[str, Book], None] | None = None
        self.on_trade: Callable[[str, float, int, str, int], None] | None = None
        self.on_status: Callable[[str | None, str, int, int], None] | None = None
        # Teaching / test hook: return True to DROP a live message, as if
        # its datagram had been lost on the wire.
        self.loss_filter: Callable[[dict], bool] | None = None
        self.state = FeedState(self._apply, channel=channel)
        self._writer: asyncio.StreamWriter | None = None       # TCP: stream; mc: recovery
        self._reader_task: asyncio.Task | None = None
        self._transport: asyncio.DatagramTransport | None = None
        self._closed = asyncio.Event()

    # ── applying messages ─────────────────────────────────────────────────

    def _apply(self, m: dict) -> None:
        t = m["type"]
        if t == "I":
            inst = Instrument(m["instr_id"], m["symbol"], m["price_exp"], m["asset_class"],
                              md.price_or_none(m["tick_size"], m["price_exp"]) or 0.0,
                              m["lot"])
            self.instruments[inst.instr_id] = inst
            self.books.setdefault(inst.symbol, Book(inst.symbol))
            return
        if t == "B":
            inst = self.instruments.get(m["instr_id"])
            if inst is None:
                return
            e = inst.price_exp
            book = self.books.setdefault(inst.symbol, Book(inst.symbol))
            book.bids = [(md.price_or_none(p, e), q) for p, q in m["bids"]]
            book.asks = [(md.price_or_none(p, e), q) for p, q in m["asks"]]
            book.ref_price = md.price_or_none(m["ref"], e)
            book.microprice = md.price_or_none(m["micro"], e)
            book.flags, book.tick, book.ts_ns, book.seq = (
                m["flags"], m["tick"], m["ts_ns"], m["seq"])
            if self.on_book:
                self.on_book(inst.symbol, book)
        elif t == "T":
            inst = self.instruments.get(m["instr_id"])
            if inst is None:
                return
            self.trades += 1
            if self.on_trade:
                self.on_trade(inst.symbol, md.price_or_none(m["price"], inst.price_exp),
                              m["qty"], m["aggressor"], m["match_no"])
        elif t == "S":
            iid = m["instr_id"]
            sym = None if iid == md.ALL_INSTRUMENTS else getattr(
                self.instruments.get(iid), "symbol", str(iid))
            self.status[sym] = m["status"]
            if self.on_status:
                self.on_status(sym, md.STATUS_NAMES.get(m["status"], str(m["status"])),
                               m["reason"], m["value"])

    def handle_bytes(self, data: bytes, decoder: md.StreamDecoder | None = None) -> list[bytes]:
        """Decode a datagram (or a stream chunk with ``decoder``) and feed it;
        returns the recovery requests to send."""
        now = time.time_ns()
        msgs = decoder.feed(data) if decoder else [md.decode_one(b)
                                                   for b in md.iter_messages(data)]
        out: list[bytes] = []
        for m in msgs:
            if m["type"] in "BT" and m["ts_ns"]:
                self.feed_latency_ns.append(now - m["ts_ns"])
                if len(self.feed_latency_ns) > 10_000:
                    del self.feed_latency_ns[:5_000]
            if m["seq"] and self.loss_filter is not None and self.loss_filter(m):
                continue
            out += self.state.feed(m)
        self.last_recv_ns = now
        return out

    # ── transports ───────────────────────────────────────────────────────

    def _ssl(self) -> ssl.SSLContext | None:
        if isinstance(self.tls, ssl.SSLContext):
            return self.tls
        return ssl.create_default_context() if self.tls else None

    async def _send(self, reqs: list[bytes]) -> None:
        if not reqs:
            return
        if self._writer is None or self._writer.is_closing():
            if self.transport == "multicast":
                await self._open_recovery()
            if self._writer is None:
                return
        self._writer.write(b"".join(reqs))

    async def _open_recovery(self) -> None:
        r, w = await asyncio.open_connection(self.host, self.recovery_port, ssl=self._ssl())
        if self.token:
            w.write(md.encode_login(self.team_id, self.token))
        self._writer = w
        self._reader_task = asyncio.ensure_future(self._read_stream(r))

    async def _read_stream(self, reader: asyncio.StreamReader) -> None:
        dec = md.StreamDecoder()
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                await self._send(self.handle_bytes(data, dec))
        except (ConnectionError, ValueError, asyncio.CancelledError):
            pass
        finally:
            if self.transport == "tcp":
                self._closed.set()
            else:
                self._writer = None

    async def start(self) -> None:
        """Connect / join; returns once data can flow."""
        loop = asyncio.get_running_loop()
        if self.transport == "tcp":
            r, w = await asyncio.open_connection(self.host, self.port, ssl=self._ssl())
            w.write(md.encode_login(self.team_id, self.token or ""))
            self._writer = w
            self._reader_task = asyncio.ensure_future(self._read_stream(r))
            return
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("", self.mc_port))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                        socket.inet_aton(self.group) + socket.inet_aton(self.iface))
        sock.setblocking(False)
        client = self

        class _Proto(asyncio.DatagramProtocol):
            def datagram_received(self, data: bytes, addr: Any) -> None:
                try:
                    reqs = client.handle_bytes(data)
                except ValueError:
                    return                       # a corrupt datagram: drop it
                if reqs:
                    asyncio.ensure_future(client._send(reqs))

        self._transport, _ = await loop.create_datagram_endpoint(_Proto, sock=sock)

    async def run(self) -> None:
        """start(), then service recovery timeouts until close()."""
        await self.start()
        while not self._closed.is_set():
            try:
                await asyncio.wait_for(self._closed.wait(), 0.25)
            except asyncio.TimeoutError:
                await self._send(self.state.poll())

    async def close(self) -> None:
        self._closed.set()
        if self._transport is not None:
            self._transport.close()
        if self._writer is not None:
            self._writer.close()
        if self._reader_task is not None:
            self._reader_task.cancel()


__all__ = ["MdClient", "FeedState", "Book", "Instrument"]
