"""
FIX 4.4 tag=value codec (docs/MULTI_ASSET_IMPLEMENTATION.md §15.3, §15.7).

Pure functions and one incremental stream decoder; no I/O, no asyncio, no
dependency beyond the standard library. The session layer
(exchange/gateway/fix_session.py) and the student client (arena/fix_client.py)
both build on it.

Framing: `8=FIX.4.4|9=<BodyLength>|35=...|...|10=<CheckSum>|` where `|` is
SOH (0x01). BodyLength counts the bytes from the one after the SOH that ends
`9=` up to and including the SOH before `10=`. CheckSum is the byte sum of
everything before `10=`, mod 256, written as exactly three digits.

Errors come in three kinds, because the session treats them differently:

* `Garbled` — the frame itself is broken (BodyLength or CheckSum wrong, `10`
  not where 9 says, oversize). The session drops it silently and does NOT
  consume a sequence number; the next good message shows the gap.
* a `FixMessage` whose `error` is set — the frame is sound but a field is not
  (bad tag, empty value, duplicate tag, a header tag out of order...). The
  session answers with a session-level Reject(3) and consumes the seq.
* `FramingLost` (raised) — no frame start can be found in a full buffer, or
  the BeginString is not FIX.4.4. The session logs out and closes.

Nothing here ever raises anything but `FixParseError` (a ValueError).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

SOH = b"\x01"
BEGIN_STRING = "FIX.4.4"
_BEGIN = b"8=" + BEGIN_STRING.encode() + SOH          # b"8=FIX.4.4\x01"

# SessionRejectReason (373) values used by the gateway (§15.3).
INVALID_TAG = 0
REQUIRED_TAG_MISSING = 1
TAG_NOT_DEFINED = 2
TAG_WITHOUT_VALUE = 4
VALUE_OUT_OF_RANGE = 5
INCORRECT_DATA_FORMAT = 6
COMP_ID_PROBLEM = 9
SENDING_TIME_ACCURACY = 10
INVALID_MSG_TYPE = 11
TAG_REPEATED = 13
TAG_OUT_OF_ORDER = 14

# Standard-header tags that must come before any body field.
HEADER_TAGS: frozenset[int] = frozenset({49, 56, 34, 52, 43, 97, 122})
# Tags that may only appear in their framing positions.
_FRAMING_TAGS: frozenset[int] = frozenset({8, 9, 10})
# Tags whose values are secrets: never logged, never taped.
SECRET_TAGS: frozenset[int] = frozenset({553, 554})

_DIGITS = re.compile(rb"[0-9]{1,5}")
# A byte a field value may not contain: control characters, DEL, non-ASCII.
_BAD_VALUE_BYTE = re.compile(rb"[\x00-\x1f\x7f-\xff]")
_TS = re.compile(r"^\d{8}-\d{2}:\d{2}:\d{2}(\.\d{3})?$")


class FixParseError(ValueError):
    """The only exception the codec raises.

    `reason` is a SessionRejectReason (373) or None for framing problems;
    `tag` is the offending tag (371) when known.
    """

    def __init__(self, reason: int | None, tag: int | None, text: str) -> None:
        super().__init__(text)
        self.reason = reason
        self.tag = tag
        self.text = text


class Garbled(FixParseError):
    """A broken frame: drop it silently, do not consume a seq (§15.3)."""

    def __init__(self, text: str, raw: bytes = b"") -> None:
        super().__init__(None, None, text)
        self.raw = raw


class FramingLost(FixParseError):
    """Unrecoverable framing: log out (if possible) and close (§15.3)."""

    def __init__(self, text: str, tag: int | None = None) -> None:
        super().__init__(None, tag, text)


@dataclass(slots=True)
class FixMessage:
    """One decoded message. `fields` keeps wire order (header and body,
    without 8/9/10). `error` is set when the frame was sound but a field was
    not; the fields that could be read are still there (34 and 35 above all,
    so the session can address its Reject)."""

    msg_type: str
    fields: list[tuple[int, bytes]]
    error: FixParseError | None = None
    raw: bytes = field(default=b"", repr=False)

    def get(self, tag: int, default: bytes | None = None) -> bytes | None:
        """The first value of `tag`, or `default`."""
        for t, v in self.fields:
            if t == tag:
                return v
        return default

    def get_str(self, tag: int, default: str | None = None) -> str | None:
        """The first value of `tag` as ASCII text, or `default`."""
        v = self.get(tag)
        return default if v is None else v.decode("ascii", "replace")

    def get_int(self, tag: int) -> int:
        """`tag` as a non-negative integer. Raises FixParseError: 1 when it is
        missing, 6 when it is not all digits."""
        v = self.get(tag)
        if v is None:
            raise FixParseError(REQUIRED_TAG_MISSING, tag,
                                f"Required tag {tag} missing")
        if not v.isdigit() or len(v) > 18:
            raise FixParseError(INCORRECT_DATA_FORMAT, tag,
                                f"Tag {tag} must be an unsigned integer")
        return int(v)

    def has(self, tag: int) -> bool:
        return any(t == tag for t, _ in self.fields)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def checksum(b: bytes) -> int:
    """FIX CheckSum: the byte sum mod 256."""
    return sum(b) % 256


def utc_ts(ns: int | None = None) -> str:
    """UTC timestamp in FIX's `YYYYMMDD-HH:MM:SS.sss` form."""
    if ns is None:
        ns = time.time_ns()
    sec, rem = divmod(ns, 1_000_000_000)
    dt = datetime.fromtimestamp(sec, tz=timezone.utc)
    return dt.strftime("%Y%m%d-%H:%M:%S") + f".{rem // 1_000_000:03d}"


def parse_utc_ts(value: str) -> float:
    """A FIX UTCTimestamp → epoch seconds. Raises FixParseError(6)."""
    if not _TS.match(value or ""):
        raise FixParseError(INCORRECT_DATA_FORMAT, None,
                            f"Bad UTCTimestamp {value!r}")
    try:
        main, _, ms = value.partition(".")
        dt = datetime.strptime(main, "%Y%m%d-%H:%M:%S").replace(
            tzinfo=timezone.utc)
    except ValueError:
        raise FixParseError(INCORRECT_DATA_FORMAT, None,
                            f"Bad UTCTimestamp {value!r}") from None
    return dt.timestamp() + (int(ms) / 1000.0 if ms else 0.0)


def format_value(v: str | int | float) -> str:
    """One field value as FIX text. Floats lose trailing zeros (185.25, 0)."""
    if isinstance(v, bool):
        return "Y" if v else "N"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v or v in (float("inf"), float("-inf")):
            return "0"
        text = f"{v:.8f}".rstrip("0").rstrip(".")
        return "0" if text in ("", "-0") else text
    return str(v)


def _clean(text: str) -> bytes:
    """A value as ASCII with no SOH: non-ASCII becomes '?'."""
    return text.replace("\x01", " ").encode("ascii", "replace")


def redact(b: bytes) -> bytes:
    """`b` with every 553/554 value replaced by *** (safe to log)."""
    out = []
    for part in b.split(SOH):
        tag, eq, _ = part.partition(b"=")
        if eq and tag in (b"553", b"554"):
            out.append(tag + b"=***")
        else:
            out.append(part)
    return SOH.join(out)


def pretty(b: bytes) -> str:
    """Redacted, `|`-separated rendering for logs and error text."""
    return redact(b).replace(SOH, b"|").decode("ascii", "replace")


# ---------------------------------------------------------------------------
# Encoder
# ---------------------------------------------------------------------------

def encode(msg_type: str, sender: str, target: str, seq: int,
           body: list[tuple[int, str | int | float]], *, sending_time: str,
           poss_dup: bool = False, orig_sending_time: str | None = None) -> bytes:
    """One complete message: header (35, 49, 56, 34, 52[, 43, 122]), the
    body fields in the order given, BodyLength and CheckSum computed."""
    parts = [b"35=" + _clean(msg_type), b"49=" + _clean(sender),
             b"56=" + _clean(target), b"34=" + str(int(seq)).encode(),
             b"52=" + _clean(sending_time)]
    if poss_dup:
        parts.append(b"43=Y")
        parts.append(b"122=" + _clean(orig_sending_time or sending_time))
    for tag, value in body:
        parts.append(str(int(tag)).encode() + b"=" + _clean(format_value(value)))
    payload = SOH.join(parts) + SOH
    head = _BEGIN + b"9=" + str(len(payload)).encode() + SOH
    msg = head + payload
    return msg + b"10=" + f"{checksum(msg):03d}".encode() + SOH


def frame(body_text: str, begin: str = BEGIN_STRING) -> bytes:
    """Wrap an already-ordered `35=...|...|` text (| = SOH) with 8/9/10.
    Test and teaching helper (the §15.3 golden vectors)."""
    payload = body_text.replace("|", "\x01").encode("ascii")
    msg = f"8={begin}\x019={len(payload)}\x01".encode() + payload
    return msg + b"10=" + f"{checksum(msg):03d}".encode() + SOH


# ---------------------------------------------------------------------------
# Decoder
# ---------------------------------------------------------------------------

def _parse_fields(body: bytes) -> FixMessage:
    """Split a frame's body (everything between `9=n|` and `10=`) into a
    FixMessage, recording the first field-level error."""
    fields: list[tuple[int, bytes]] = []
    error: FixParseError | None = None
    seen: set[int] = set()
    in_body = False

    def fail(reason: int, tag: int | None, text: str) -> None:
        nonlocal error
        if error is None:
            error = FixParseError(reason, tag, text)

    parts = body.split(SOH)
    if parts and parts[-1] == b"":
        parts.pop()
    for i, part in enumerate(parts):
        tag_b, eq, value = part.partition(b"=")
        if not eq or not tag_b.isdigit() or tag_b.startswith(b"0") \
                or len(tag_b) > 9:
            fail(INVALID_TAG, None, f"Invalid tag in field {part[:20]!r}")
            continue
        tag = int(tag_b)
        if value == b"":
            fail(TAG_WITHOUT_VALUE, tag, f"Tag {tag} specified without a value")
        elif _BAD_VALUE_BYTE.search(value):
            fail(INCORRECT_DATA_FORMAT, tag,
                 f"Tag {tag} has a non-printable or non-ASCII byte")
        if tag in seen:
            fail(TAG_REPEATED, tag, f"Tag {tag} appears more than once")
        seen.add(tag)
        if i == 0:
            if tag != 35:
                fail(TAG_OUT_OF_ORDER if 35 in {int(p.partition(b"=")[0])
                                                for p in parts
                                                if p.partition(b"=")[0].isdigit()}
                     else REQUIRED_TAG_MISSING,
                     35, "MsgType (35) must be the third field")
        elif tag in _FRAMING_TAGS or tag == 35:
            fail(TAG_OUT_OF_ORDER, tag, f"Tag {tag} out of required order")
        elif tag in HEADER_TAGS:
            if in_body:
                fail(TAG_OUT_OF_ORDER, tag,
                     f"Header tag {tag} after the body started")
        else:
            in_body = True
        fields.append((tag, value))
    msg_type = ""
    for t, v in fields:
        if t == 35:
            msg_type = v.decode("ascii", "replace")
            break
    if not msg_type:
        fail(REQUIRED_TAG_MISSING, 35, "MsgType (35) missing")
    return FixMessage(msg_type=msg_type,
                      fields=[f for f in fields if f[0] != 35],
                      error=error)


def decode(data: bytes, max_msg: int = 4096) -> FixMessage:
    """Decode exactly one complete message. Raises Garbled / FramingLost."""
    dec = FixStreamDecoder(max_msg=max_msg, max_buffer=max(max_msg * 2, 64))
    out = dec.feed(data)
    msgs = [m for m in out if isinstance(m, FixMessage)]
    bad = [m for m in out if isinstance(m, Garbled)]
    if bad:
        raise bad[0]
    if len(msgs) != 1 or dec.pending:
        raise Garbled("Not exactly one complete message", data[:64])
    return msgs[0]


class FixStreamDecoder:
    """Incremental framing over TCP: feed() arbitrary chunks, get whole
    messages (and Garbled markers for frames to drop) in arrival order."""

    def __init__(self, max_msg: int = 4096, max_buffer: int = 65536) -> None:
        self.max_msg = max_msg
        self.max_buffer = max_buffer
        self._buf = b""

    @property
    def pending(self) -> int:
        """Bytes buffered and not yet framed."""
        return len(self._buf)

    def feed(self, data: bytes) -> list[FixMessage | Garbled]:
        if len(self._buf) + len(data) > self.max_buffer:
            self._buf = b""
            raise FramingLost(f"Inbound buffer over {self.max_buffer} bytes")
        self._buf += data
        out: list[FixMessage | Garbled] = []
        while self._buf:
            item = self._next()
            if item is None:
                break
            out.append(item)
        return out

    def _frame_start(self, after: int) -> int:
        """Index of the next plausible frame start at or after `after`
        (a `8=` at a field boundary, or a literal `8=FIX`), or -1."""
        b = self._buf
        a = b.find(SOH + b"8=", max(after - 1, 0))
        a = a + 1 if a >= 0 else -1
        c = b.find(b"8=FIX", after)
        cands = [i for i in (a, c) if i >= after]
        return min(cands) if cands else -1

    def _resync(self, skip: int, why: str) -> Garbled:
        """Drop at least `skip` bytes and any junk up to the next frame."""
        start = self._frame_start(skip)
        cut = start if start >= 0 else len(self._buf)
        raw, self._buf = self._buf[:cut], self._buf[cut:]
        return Garbled(why, raw[:64])

    def _next(self) -> FixMessage | Garbled | None:
        b = self._buf
        if not b.startswith(b"8="):
            if b == b"8":
                return None
            start = self._frame_start(1)
            if start < 0:
                if len(b) > self.max_msg:
                    self._buf = b""
                    raise FramingLost(
                        f"No FIX frame start in {len(b)} buffered bytes")
                return None
            raw, self._buf = b[:start], b[start:]
            return Garbled("Junk before 8=", raw[:64])
        # BeginString.
        soh = b.find(SOH)
        if soh < 0:
            if len(b) > 16:
                return self._resync(2, "Unterminated BeginString")
            return None
        if b[:soh + 1] != _BEGIN:
            begin = b[2:soh].decode("ascii", "replace")
            self._buf = b""
            raise FramingLost(f"BeginString must be {BEGIN_STRING}, "
                              f"got {begin!r}", tag=8)
        # BodyLength.
        rest = b[soh + 1:]
        if len(rest) < 2:
            return None
        if not rest.startswith(b"9="):
            return self._resync(soh + 1, "BodyLength (9) must follow BeginString")
        end9 = rest.find(SOH)
        if end9 < 0:
            if len(rest) > 8:
                return self._resync(soh + 1, "Unterminated BodyLength")
            return None
        digits = rest[2:end9]
        if not _DIGITS.fullmatch(digits):
            return self._resync(soh + 1, f"Bad BodyLength {digits[:8]!r}")
        body_len = int(digits)
        hdr_end = soh + 1 + end9 + 1
        if body_len < 5 or hdr_end + body_len + 7 > self.max_msg:
            return self._resync(soh + 1,
                                f"BodyLength {body_len} out of range "
                                f"(max message {self.max_msg} bytes)")
        total = hdr_end + body_len + 7
        if len(b) < total:
            return None
        trailer = b[hdr_end + body_len:total]
        if (not trailer.startswith(b"10=") or trailer[-1:] != SOH
                or not trailer[3:6].isdigit()
                or b[hdr_end + body_len - 1:hdr_end + body_len] != SOH):
            return self._resync(soh + 1,
                                "CheckSum (10) not where BodyLength says")
        frame_bytes = b[:total]
        if int(trailer[3:6]) != checksum(b[:hdr_end + body_len]):
            self._buf = b[total:]
            return Garbled("CheckSum mismatch", frame_bytes[:64])
        self._buf = b[total:]
        msg = _parse_fields(b[hdr_end:hdr_end + body_len])
        msg.raw = frame_bytes
        return msg
