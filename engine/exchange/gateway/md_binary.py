"""
exchange/gateway/md_binary.py — the binary market-data feed's byte layouts (M15 §15.8).

Pure codec: no I/O, no engine imports, stdlib only (``struct``). The
publisher (exchange/gateway/md_publisher.py) encodes with it; students decode with it
(re-exported as ``arena.md``); the C++ header
hft/cpp_client/include/md_binary.hpp pins the same layouts, and the
conformance test (tests/test_md_binary.py) checks the two agree on the
fixtures in tests/fixtures/wire/.

Conventions (docs/MULTI_ASSET_IMPLEMENTATION.md §15.8, docs/WIRE.md):

* little-endian, packed, fixed sizes; every message starts with the 20-byte
  common header ``msg_len u16 · msg_type u8 · version u8 · seq u32 ·
  tick u32 · ts_ns u64``;
* prices are an ``int64`` mantissa at the instrument's ``price_exp``
  (InstrumentDirectory), default −4; the null price is ``INT64_MIN``;
* quantities are ``int32``; characters ASCII, NUL-padded.

Additive use of reserved fields (a deviation from the spec's "reserved"):
the ``u16`` at @26 of RetransmitRequest, @22 of SnapshotRequest and @26 of
SnapshotComplete carries the **channel id** (0 = the venue channel, 1–4 =
the M14 regional multicast channels), so one recovery port can serve every
channel. A client that knows one channel leaves it 0, the reserved value.
"""

from __future__ import annotations

import struct
from decimal import Decimal
from typing import Any, Iterable, Iterator, Sequence

# ── layouts (§15.10) ────────────────────────────────────────────────────────
HDR    = struct.Struct("<HBBIIQ")      # 20: msg_len, msg_type, version, seq, tick, ts_ns
DIR    = struct.Struct("<HbB16sqII")   # 36 @20: instr_id, price_exp, asset_class, symbol, tick_size, lot, rsv
BOOK   = struct.Struct("<HBBqq")       # 20 @20: instr_id, depth, flags, ref_price, microprice
LEVEL  = struct.Struct("<qi")          # 12: price, qty
TRADE  = struct.Struct("<HBBqiI")      # 20 @20: instr_id, aggressor, flags, price, qty, match_no
STATUS = struct.Struct("<HBBiI")       # 12 @20: instr_id, status, reason, value, rsv
SNAPZ  = struct.Struct("<IHH")         #  8 @20: last_seq, n_instruments, channel (rsv)
LOGIN  = struct.Struct("<32s64s")      # 96 @20: team_id, token
RETREQ = struct.Struct("<IHH")         #  8 @20: from_seq, count, channel (rsv)
SNAPRQ = struct.Struct("<HH")          #  4 @20: instr_id, channel (rsv)
RETREJ = struct.Struct("<IBBH")        #  8 @20: from_seq, reason, pad, rsv

VERSION = 1
NULL_PRICE = -(1 << 63)
INT64_MAX = (1 << 63) - 1
INT32_MAX = (1 << 31) - 1
MAX_DEPTH = 32
MAX_MSG = 20 + 24 * MAX_DEPTH          # deepest BookUpdate we accept
ALL_INSTRUMENTS = 0xFFFF               # Status / SnapshotRequest: venue-wide
DEFAULT_PRICE_EXP = -4

# msg_type letters
INSTRUMENT = 0x49     # I
BOOK_UPDATE = 0x42    # B
TRADE_MSG = 0x54      # T
STATUS_MSG = 0x53     # S
HEARTBEAT = 0x48      # H
SNAP_COMPLETE = 0x5A  # Z
LOGIN_REQ = 0x4C      # L
RETRANS_REQ = 0x52    # R
SNAP_REQ = 0x51       # Q
RETRANS_REJ = 0x58    # X

# Fixed sizes (B varies with depth). A request whose msg_len differs from
# its type's size closes the connection.
SIZES: dict[int, int] = {
    INSTRUMENT: 56, TRADE_MSG: 40, STATUS_MSG: 32, HEARTBEAT: 20,
    SNAP_COMPLETE: 28, LOGIN_REQ: 116, RETRANS_REQ: 28, SNAP_REQ: 24,
    RETRANS_REJ: 28,
}
REQUEST_TYPES = frozenset({LOGIN_REQ, RETRANS_REQ, SNAP_REQ})

# asset_class codes (InstrumentDirectory @23)
ASSET_CLASS: dict[str, int] = {
    "equity": 0, "future": 1, "option": 2, "bond": 3, "fx": 4, "swap": 5,
    "mbs": 6, "abs": 7, "crypto": 8,
}
ASSET_CLASS_OTHER = 255

# Status codes and reasons (Status @22, @23)
PREOPEN, OPEN, HALTED, RESUMED, PRECLOSE, CLOSED, SSR_ON = 1, 2, 3, 4, 5, 6, 7
STATUS_NAMES = {1: "PREOPEN", 2: "OPEN", 3: "HALTED", 4: "RESUMED",
                5: "PRECLOSE", 6: "CLOSED", 7: "SSR_ON"}
REASON_NONE, REASON_VOLATILITY, REASON_MARKET_WIDE, REASON_TEACHER, REASON_SHOCK = (
    0, 1, 2, 3, 4)

# BookUpdate flags (@23) and Trade flags (@23)
BOOK_HALTED, BOOK_AUCTION, BOOK_SSR = 0x01, 0x02, 0x04
TRADE_AUCTION_CROSS = 0x01

# RetransmitReject reasons (@24)
REJ_OUT_OF_WINDOW, REJ_RATE_LIMITED, REJ_COUNT_TOO_LARGE, REJ_NOT_LOGGED_IN = 1, 2, 3, 4


# ── prices ──────────────────────────────────────────────────────────────────

def price_exp_for_tick(tick_size: float, default: int = DEFAULT_PRICE_EXP) -> int:
    """The instrument's price exponent: −4 unless its tick needs more decimals.

    0.01 → −4; ZN's 1/64 = 0.015625 → −6; a 5-dp FX pip 0.00001 → −5; a
    bond's 1/32 = 0.03125 → −5. Clamped at −9, so a tick carrying
    binary-float noise still encodes (to nine decimals).
    """
    try:
        exp = Decimal(repr(float(tick_size))).normalize().as_tuple().exponent
    except Exception:
        return default
    if not isinstance(exp, int):
        return default
    return max(-9, min(default, exp))


def to_mantissa(price: float | None, price_exp: int) -> int:
    """``price`` as an int64 mantissa at ``price_exp``; None/NaN/overflow → null."""
    if price is None:
        return NULL_PRICE
    try:
        m = round(float(price) * (10 ** -price_exp))
    except (ValueError, OverflowError, TypeError):
        return NULL_PRICE
    if not -INT64_MAX <= m <= INT64_MAX:
        return NULL_PRICE
    return int(m)


def to_float(mantissa: int, price_exp: int) -> float:
    """mantissa × 10^price_exp (the spec's helper; does not special-case null)."""
    return mantissa * 10.0 ** price_exp


def price_or_none(mantissa: int, price_exp: int) -> float | None:
    """Like to_float, but the null price decodes to None."""
    if mantissa == NULL_PRICE:
        return None
    return round(mantissa * 10.0 ** price_exp, max(0, -price_exp))


def _qty(q: Any) -> int:
    return max(0, min(INT32_MAX, int(q)))


def _chars(s: str, n: int) -> bytes:
    return str(s).encode("ascii", "replace")[:n]


# ── encoders (seq is usually 0 here; the publisher restamps per channel) ────

def header(msg_len: int, msg_type: int, seq: int = 0, tick: int = 0,
           ts_ns: int = 0, version: int = VERSION) -> bytes:
    """The 20-byte common header."""
    return HDR.pack(msg_len, msg_type, version, seq & 0xFFFFFFFF,
                    tick & 0xFFFFFFFF, ts_ns & 0xFFFFFFFFFFFFFFFF)


def encode_instrument(instr_id: int, symbol: str, *, price_exp: int = DEFAULT_PRICE_EXP,
                      asset_class: int = 0, tick_size: float = 0.01,
                      lot_size: int = 1, seq: int = 0, tick: int = 0,
                      ts_ns: int = 0) -> bytes:
    """``I`` InstrumentDirectory (56 B)."""
    return header(56, INSTRUMENT, seq, tick, ts_ns) + DIR.pack(
        instr_id, price_exp, asset_class, _chars(symbol, 16),
        to_mantissa(tick_size, price_exp), max(0, int(lot_size)) & 0xFFFFFFFF, 0)


def encode_book(instr_id: int, bids: Sequence[tuple[int, int]],
                asks: Sequence[tuple[int, int]], *, depth: int = 5, flags: int = 0,
                ref_price: int = NULL_PRICE, microprice: int = NULL_PRICE,
                seq: int = 0, tick: int = 0, ts_ns: int = 0) -> bytes:
    """``B`` BookUpdate (40 + 24·depth B), full top-N state.

    Levels are (mantissa, qty) pairs, best first; levels past the book's
    depth are written as (INT64_MIN, 0).
    """
    depth = max(0, min(MAX_DEPTH, int(depth)))
    parts = [header(40 + 24 * depth, BOOK_UPDATE, seq, tick, ts_ns),
             BOOK.pack(instr_id, depth, flags, ref_price, microprice)]
    for side in (bids, asks):
        n = 0
        for px, q in side:
            if n == depth:
                break
            parts.append(LEVEL.pack(px, _qty(q)))
            n += 1
        parts.extend([LEVEL.pack(NULL_PRICE, 0)] * (depth - n))
    return b"".join(parts)


def encode_trade(instr_id: int, price: int, qty: int, aggressor: str | int, *,
                 flags: int = 0, match_no: int = 0, seq: int = 0, tick: int = 0,
                 ts_ns: int = 0) -> bytes:
    """``T`` Trade (40 B). ``aggressor`` "buy"/1 or "sell"/2."""
    aggr = aggressor if isinstance(aggressor, int) else (1 if aggressor == "buy" else 2)
    return header(40, TRADE_MSG, seq, tick, ts_ns) + TRADE.pack(
        instr_id, aggr, flags, price, _qty(qty), match_no & 0xFFFFFFFF)


def encode_status(instr_id: int, status: int, *, reason: int = 0, value: int = 0,
                  seq: int = 0, tick: int = 0, ts_ns: int = 0) -> bytes:
    """``S`` Status (32 B). ``instr_id`` 0xFFFF = venue-wide."""
    value = max(-INT32_MAX - 1, min(INT32_MAX, int(value)))
    return header(32, STATUS_MSG, seq, tick, ts_ns) + STATUS.pack(
        instr_id, status, reason, value, 0)


def encode_heartbeat(seq: int, *, tick: int = 0, ts_ns: int = 0) -> bytes:
    """``H`` Heartbeat (20 B); ``seq`` = the last seq sent (not consumed)."""
    return header(20, HEARTBEAT, seq, tick, ts_ns)


def encode_snapshot_complete(last_seq: int, n_instruments: int, *, channel: int = 0,
                             tick: int = 0, ts_ns: int = 0) -> bytes:
    """``Z`` SnapshotComplete (28 B), seq 0."""
    return header(28, SNAP_COMPLETE, 0, tick, ts_ns) + SNAPZ.pack(
        last_seq & 0xFFFFFFFF, n_instruments & 0xFFFF, channel & 0xFFFF)


def encode_login(team_id: str, token: str = "") -> bytes:
    """``L`` Login (116 B), client → server."""
    return header(116, LOGIN_REQ) + LOGIN.pack(_chars(team_id, 32), _chars(token, 64))


def encode_retransmit_request(from_seq: int, count: int, *, channel: int = 0) -> bytes:
    """``R`` RetransmitRequest (28 B), client → server."""
    return header(28, RETRANS_REQ) + RETREQ.pack(
        from_seq & 0xFFFFFFFF, max(0, min(0xFFFF, int(count))), channel & 0xFFFF)


def encode_snapshot_request(instr_id: int = ALL_INSTRUMENTS, *, channel: int = 0) -> bytes:
    """``Q`` SnapshotRequest (24 B), client → server."""
    return header(24, SNAP_REQ) + SNAPRQ.pack(instr_id & 0xFFFF, channel & 0xFFFF)


def encode_retransmit_reject(from_seq: int, reason: int) -> bytes:
    """``X`` RetransmitReject (28 B), server → client."""
    return header(28, RETRANS_REJ) + RETREJ.pack(from_seq & 0xFFFFFFFF, reason, 0, 0)


def restamp(msg: bytes, seq: int) -> bytes:
    """A copy of ``msg`` with its header ``seq`` (bytes 4..8) replaced."""
    return msg[:4] + (seq & 0xFFFFFFFF).to_bytes(4, "little") + msg[8:]


def msg_seq(msg: bytes) -> int:
    """The header ``seq`` of an encoded message."""
    return int.from_bytes(msg[4:8], "little")


# ── reference decoder (§15.10) ──────────────────────────────────────────────

def decode_one(m: bytes) -> dict:
    """One whole message → a plain dict (prices stay mantissas).

    An unknown ``msg_type`` or ``version`` decodes to the header fields only
    (the caller skips it by ``msg_len``). A known type that is too short
    raises ValueError.
    """
    msg_len, t, ver, seq, tick, ts_ns = HDR.unpack_from(m, 0)
    out: dict[str, Any] = {"type": chr(t), "version": ver, "seq": seq,
                           "tick": tick, "ts_ns": ts_ns}
    if ver != VERSION:
        return out
    fixed = SIZES.get(t)
    if fixed is not None and len(m) < fixed:
        raise ValueError(f"short {chr(t)} message: {len(m)} < {fixed}")
    if t == BOOK_UPDATE:
        if len(m) < 40:
            raise ValueError(f"short B message: {len(m)}")
        iid, n, flags, ref, micro = BOOK.unpack_from(m, 20)
        if n > MAX_DEPTH or len(m) < 40 + 24 * n:
            raise ValueError(f"bad BookUpdate depth {n} for {len(m)} bytes")
        lv = [LEVEL.unpack_from(m, 40 + 12 * i) for i in range(2 * n)]
        out.update(instr_id=iid, depth=n, flags=flags, ref=ref, micro=micro,
                   bids=[lvl for lvl in lv[:n] if lvl[1] > 0],
                   asks=[lvl for lvl in lv[n:] if lvl[1] > 0])
    elif t == TRADE_MSG:
        iid, aggr, flags, px, qty, match_no = TRADE.unpack_from(m, 20)
        out.update(instr_id=iid, aggressor="buy" if aggr == 1 else "sell",
                   flags=flags, price=px, qty=qty, match_no=match_no)
    elif t == INSTRUMENT:
        iid, exp, cls, sym, tick_sz, lot, _ = DIR.unpack_from(m, 20)
        out.update(instr_id=iid, price_exp=exp, asset_class=cls,
                   symbol=sym.rstrip(b"\0").decode("ascii", "replace"),
                   tick_size=tick_sz, lot=lot)
    elif t == STATUS_MSG:
        iid, st, reason, value, _ = STATUS.unpack_from(m, 20)
        out.update(instr_id=iid, status=st, reason=reason, value=value)
    elif t == SNAP_COMPLETE:
        last_seq, n_instr, channel = SNAPZ.unpack_from(m, 20)
        out.update(last_seq=last_seq, n_instruments=n_instr, channel=channel)
    elif t == RETRANS_REJ:
        from_seq, reason, _, _ = RETREJ.unpack_from(m, 20)
        out.update(from_seq=from_seq, reason=reason)
    elif t == RETRANS_REQ:
        from_seq, count, channel = RETREQ.unpack_from(m, 20)
        out.update(from_seq=from_seq, count=count, channel=channel)
    elif t == SNAP_REQ:
        iid, channel = SNAPRQ.unpack_from(m, 20)
        out.update(instr_id=iid, channel=channel)
    elif t == LOGIN_REQ:
        team, token = LOGIN.unpack_from(m, 20)
        out.update(team_id=team.rstrip(b"\0").decode("ascii", "replace"),
                   token=token.rstrip(b"\0").decode("ascii", "replace"))
    return out                                    # 'H' and unknown: header only


def iter_messages(buf: bytes) -> Iterator[bytes]:
    """Walk one datagram, yielding each whole message.

    A ``msg_len`` below the header size or past the end raises ValueError
    (the rest of the datagram cannot be trusted).
    """
    off, n = 0, len(buf)
    while off < n:
        if n - off < HDR.size:
            raise ValueError(f"trailing {n - off} bytes at {off}")
        msg_len = int.from_bytes(buf[off:off + 2], "little")
        if msg_len < HDR.size or msg_len > n - off:
            raise ValueError(f"bad msg_len {msg_len} at {off}")
        yield bytes(buf[off:off + msg_len])
        off += msg_len


class StreamDecoder:
    """TCP stream or a datagram: feed bytes, get whole messages; keeps a partial tail.

    Bounded: a frame claiming more than MAX_MSG bytes raises ValueError
    (close the connection), so the tail never outgrows one maximal frame.
    ``raw=True`` returns the frames' bytes instead of decoded dicts.
    """

    def __init__(self, raw: bool = False) -> None:
        self._buf = bytearray()
        self.raw = raw

    def feed(self, data: bytes) -> list:
        self._buf += data
        out, off = [], 0
        while len(self._buf) - off >= HDR.size:
            msg_len = int.from_bytes(self._buf[off:off + 2], "little")
            if not HDR.size <= msg_len <= MAX_MSG:
                raise ValueError(f"bad msg_len {msg_len} at {off}")
            if len(self._buf) - off < msg_len:
                break                                        # partial frame
            frame = bytes(self._buf[off:off + msg_len])
            out.append(frame if self.raw else decode_one(frame))
            off += msg_len
        del self._buf[:off]
        return out


def pack_datagrams(msgs: Iterable[bytes], max_size: int = 1400) -> list[bytes]:
    """Concatenate messages into datagrams of ≤ ``max_size``; never split one.

    A single message larger than ``max_size`` (a depth-32 BookUpdate at a
    small MTU) goes out alone rather than being dropped.
    """
    out: list[bytes] = []
    cur: list[bytes] = []
    size = 0
    for m in msgs:
        if cur and size + len(m) > max_size:
            out.append(b"".join(cur))
            cur, size = [], 0
        cur.append(m)
        size += len(m)
    if cur:
        out.append(b"".join(cur))
    return out


__all__ = [
    "HDR", "DIR", "BOOK", "LEVEL", "TRADE", "STATUS", "SNAPZ", "NULL_PRICE",
    "MAX_MSG", "MAX_DEPTH", "SIZES", "ASSET_CLASS", "price_exp_for_tick",
    "to_mantissa", "to_float", "price_or_none", "encode_instrument",
    "encode_book", "encode_trade", "encode_status", "encode_heartbeat",
    "encode_snapshot_complete", "encode_login", "encode_retransmit_request",
    "encode_snapshot_request", "encode_retransmit_reject", "restamp",
    "msg_seq", "decode_one", "iter_messages", "StreamDecoder", "pack_datagrams",
]
