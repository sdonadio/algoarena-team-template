"""
exchange/regions.py — the world market: regions and their sessions (M14).

docs/MULTI_ASSET_IMPLEMENTATION.md §14. Flag `regions_enabled` (default OFF).

Three regional sessions and a 24h FX book share the venue's day clock
(exchange/day_clock.py, `TICKS_PER_DAY` ticks a day):

    TOKYO   0.00 – 0.25 of the day     JPY
    LONDON  0.30 – 0.65                GBP (and EUR)
    US      0.55 – 0.85                USD
    FX      0.00 – 1.00 (never closes)

    tick_in_day = session_tick % TICKS_PER_DAY

Each region walks closed → preopen → open → preclose → closed every day:

* `preopen` — the OPENING_AUCTION_TICKS before `open_frac`: limit orders
  rest without matching; the region's opening cross runs at `open_frac`.
* `open` — continuous trading.
* `preclose` — the CLOSING_AUCTION_TICKS before `close_frac` (when
  CLOSING_AUCTION is on): limit orders only, matching frozen; the closing
  cross runs at `close_frac`. Orders still resting after it expire (day
  orders).
* `closed` — orders are rejected `MARKET_CLOSED` with the next open tick.

A day listed in the scenario `holidays` block (region → block-relative day
indices) has no session for that region at all; coupons, settlements and
expiries due that day move to the region's next business day.

Marks of a region that is not trading (closed / preopen) are frozen at the
last close while the shared fundamentals keep moving, so news that lands
while it sleeps shows up as a GAP at its open: the open snaps the mark to
the fundamental.

This module holds the pure session arithmetic (module-level functions, no
server) and `RegionEngine`, the one object the server talks to
(`server.regions`). With the flag off `RegionEngine.active` is False and
every hook is a no-op: the equity path never reaches a region.

M15 seam (§15.11): the per-region order-entry/market-data choice hangs off
`RegionEngine.region_of(symbol)` and the gate in `_handle_place_order`
runs `RegionEngine.gate()` BEFORE any transport check M15 adds after it.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from dataclasses import dataclass
from typing import Any, Iterable, Literal

import exchange.config as config
from shared.messages import ErrorMsg, SessionEvent

logger = logging.getLogger("exchange.server")

FLAG = "regions_enabled"

Phase = Literal["closed", "preopen", "open", "preclose", "break", "auction"]
# "break" (a lunch break inside the session) and "auction" (an intraday call
# auction, Xetra's midday) are M16 phases (§16.2), reachable only from a
# session that declares breaks or auctions: M14's four regions never see them.
PHASES: tuple[str, ...] = ("closed", "preopen", "open", "preclose", "break",
                           "auction")
# Phases in which a region's marks hold (fundamentals keep moving).
ASLEEP_PHASES: frozenset[str] = frozenset({"closed", "preopen", "break"})


@dataclass(frozen=True)
class Session:
    """One region's trading window as fractions of the day."""

    open_frac: float
    close_frac: float
    tz: str = ""
    currency: str = "USD"
    # M16 §16.2: no-trading windows inside the session (lunch), and intraday
    # call auctions (day fractions). Empty for every M14 session.
    breaks: tuple[tuple[float, float], ...] = ()
    auctions: tuple[float, ...] = ()

    @property
    def always_open(self) -> bool:
        """True for the 24h book (no auctions, no holidays)."""
        return self.close_frac - self.open_frac >= 1.0


REGIONS: dict[str, Session] = {
    "TOKYO":  Session(0.00, 0.25, tz="Asia/Tokyo", currency="JPY"),
    "LONDON": Session(0.30, 0.65, tz="Europe/London", currency="GBP"),
    "US":     Session(0.55, 0.85, tz="America/New_York", currency="USD"),
    "FX":     Session(0.00, 1.00),
}
# The three equity sessions, in the order the day visits them.
EQUITY_REGIONS: tuple[str, ...] = ("TOKYO", "LONDON", "US")
# Where an instrument with no explicit region trades, by its currency.
# EUR and CHF trade in the European session; AUD in the Asian one.
CURRENCY_REGION: dict[str, str] = {
    "USD": "US", "JPY": "TOKYO", "AUD": "TOKYO",
    "GBP": "LONDON", "EUR": "LONDON", "CHF": "LONDON",
}
# Accepted while a region is in an auction window (preopen / preclose).
AUCTION_ORDER_TYPES: frozenset[str] = frozenset({"limit", "post_only"})

# M14's own regions and currency map: what `unregister_all_dynamic` restores
# when a world week ends (M16 §16.2).
M14_REGIONS: dict[str, Session] = dict(REGIONS)
M14_CURRENCY_REGION: dict[str, str] = dict(CURRENCY_REGION)
_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,15}$")


def validate_session(name: str, session: Session,
                     currency: str | None = None) -> None:
    """Raise ValueError if `session` is not a valid region session (§16.2):
    0 <= open < close <= 1; breaks sorted, non-overlapping, strictly inside;
    auctions inside the session and outside every break; 3-letter currency."""
    if not _NAME_RE.match(str(name or "")):
        raise ValueError(f"region name {name!r} must match [A-Z][A-Z0-9_]{{1,15}}")
    o, c = float(session.open_frac), float(session.close_frac)
    if not (0.0 <= o < c <= 1.0):
        raise ValueError(f"{name}: need 0 <= open_frac < close_frac <= 1 "
                         f"(got {o}, {c})")
    prev_end = o
    for i, br in enumerate(session.breaks):
        try:
            b0, b1 = float(br[0]), float(br[1])
        except (TypeError, ValueError, IndexError):
            raise ValueError(f"{name}: breaks[{i}] must be [start, end]") from None
        if not (o < b0 < b1 < c):
            raise ValueError(f"{name}: breaks[{i}] {b0}-{b1} must lie strictly "
                             f"inside the session {o}-{c}")
        if b0 < prev_end:
            raise ValueError(f"{name}: breaks must be sorted and non-overlapping")
        prev_end = b1
    for i, a in enumerate(session.auctions):
        a = float(a)
        if not (o < a < c):
            raise ValueError(f"{name}: auctions[{i}] {a} must lie inside the "
                             f"session {o}-{c}")
        if any(float(b0) <= a < float(b1) for b0, b1 in session.breaks):
            raise ValueError(f"{name}: auctions[{i}] {a} falls inside a break")
    ccy = currency if currency is not None else session.currency
    if not (isinstance(ccy, str) and len(ccy) == 3 and ccy.isalpha()
            and ccy.isupper()):
        raise ValueError(f"{name}: currency must be a 3-letter code (got {ccy!r})")


def register(name: str, session: Session, *, currency: str | None = None,
             replace: bool = False) -> bool:
    """The engine-side writer behind plugins.register_region (M16 §16.2).

    Adds `name` to REGIONS (validated). An identical re-registration is a
    no-op (returns False); a different session raises ValueError unless
    `replace`. The region's currency joins CURRENCY_REGION only if that
    currency has no region yet (EUR keeps LONDON). True when REGIONS changed.
    """
    name = str(name)
    ccy = currency or session.currency
    if session.currency != ccy:
        session = dataclasses.replace(session, currency=ccy)
    validate_session(name, session, ccy)
    old = REGIONS.get(name)
    if old is not None:
        if old == session:
            return False
        if not replace:
            raise ValueError(f"region {name} is already registered with a "
                             f"different session (pass replace=True)")
    REGIONS[name] = session
    CURRENCY_REGION.setdefault(ccy, name)
    return True


def unregister_all_dynamic() -> list[str]:
    """Restore M14's four regions and its currency map (a world week ended).
    Returns the names removed."""
    gone = [r for r in REGIONS if r not in M14_REGIONS]
    REGIONS.clear()
    REGIONS.update(M14_REGIONS)
    CURRENCY_REGION.clear()
    CURRENCY_REGION.update(M14_CURRENCY_REGION)
    return gone


def is_dynamic(region: str) -> bool:
    """True for a region registered on top of M14's four (M16)."""
    return region in REGIONS and region not in M14_REGIONS


def midday_auction_ticks() -> int:
    """MIDDAY_AUCTION_TICKS (config, live; default 2, at least 1)."""
    return max(1, int(getattr(config, "MIDDAY_AUCTION_TICKS", 2)))


def break_windows(region: str, tpd: int | None = None) -> list[tuple[int, int]]:
    """[b0, b1) of every break of `region`, in ticks of the day."""
    tpd = tpd or ticks_per_day()
    return [(int(round(float(b0) * tpd)), int(round(float(b1) * tpd)))
            for b0, b1 in REGIONS[region].breaks]


def auction_windows(region: str, tpd: int | None = None) -> list[tuple[int, int]]:
    """[a, a + MIDDAY_AUCTION_TICKS) of every intraday auction, in ticks."""
    tpd = tpd or ticks_per_day()
    n = midday_auction_ticks()
    out = []
    for a in REGIONS[region].auctions:
        a0 = int(round(float(a) * tpd))
        out.append((a0, a0 + n))
    return out


def _inner_phase(region: str, t: int, tpd: int) -> str | None:
    """"break" / "auction" for tick-of-day `t` inside an open session."""
    for b0, b1 in break_windows(region, tpd):
        if b0 <= t < b1:
            return "break"
    for a0, a1 in auction_windows(region, tpd):
        if a0 <= t < a1:
            return "auction"
    return None


# ---------------------------------------------------------------------------
# Pure session arithmetic
# ---------------------------------------------------------------------------

def ticks_per_day() -> int:
    """config.TICKS_PER_DAY, read live (a scenario may override it), >= 1."""
    return max(1, int(config.TICKS_PER_DAY))


def _window(region: str, tpd: int) -> tuple[int, int]:
    """(open tick, close tick) of `region` inside a day of `tpd` ticks."""
    s = REGIONS[region]
    return int(round(s.open_frac * tpd)), int(round(s.close_frac * tpd))


def _auction_ticks(preopen: int | None, preclose: int | None) -> tuple[int, int]:
    """The auction window lengths (config defaults, live)."""
    pre = config.OPENING_AUCTION_TICKS if preopen is None else preopen
    if preclose is None:
        preclose = config.CLOSING_AUCTION_TICKS if config.CLOSING_AUCTION else 0
    return max(0, int(pre)), max(0, int(preclose))


def _session_day(region: str, session_tick: int, tpd: int,
                 preopen: int) -> tuple[int, str]:
    """(the day whose session `session_tick` belongs to, raw phase) —
    ignoring holidays. A preopen that wraps past midnight (TOKYO opens at
    0) belongs to the NEXT day's session."""
    o, c = _window(region, tpd)
    day, t = divmod(max(0, int(session_tick)), tpd)
    if o <= t < c:
        return day, "open"
    start = o - preopen
    if preopen > 0:
        if start >= 0 and start <= t < o:
            return day, "preopen"
        if start < 0 and t >= tpd + start:
            return day + 1, "preopen"
    return day, "closed"


def phase_at(region: str, session_tick: int, *,
             holidays: Iterable[int] = (), tpd: int | None = None,
             preopen: int | None = None, preclose: int | None = None) -> str:
    """The phase of `region` at a session tick: closed / preopen / open /
    preclose. `holidays` are block-relative day indices with no session."""
    if REGIONS[region].always_open:
        return "open"
    tpd = tpd or ticks_per_day()
    pre, pc = _auction_ticks(preopen, preclose)
    day, raw = _session_day(region, session_tick, tpd, pre)
    if raw == "closed" or day in set(holidays):
        return "closed"
    if raw == "open":
        _, c = _window(region, tpd)
        t = int(session_tick) % tpd
        if pc > 0 and t >= c - pc:
            return "preclose"
        sess = REGIONS[region]
        if sess.breaks or sess.auctions:                      # M16 §16.2
            inner = _inner_phase(region, t, tpd)
            if inner:
                return inner
    return raw


def phase(region: str, tick_in_day: int, **kw: Any) -> str:
    """§14.1 `phase(region, tick_in_day)` — the phase on a day with no
    holiday (see phase_at for the full form)."""
    tpd = kw.pop("tpd", None) or ticks_per_day()
    return phase_at(region, int(tick_in_day) % tpd + tpd, tpd=tpd, **kw)


def is_open(region: str, tick_in_day: int, **kw: Any) -> bool:
    """§14.1: True while `region` is in its session (open or pre-close)."""
    return phase(region, tick_in_day, **kw) in ("open", "preclose")


def overlap_factor(tick_in_day: int, tpd: int | None = None) -> float:
    """×2 in the London/US overlap (both sessions open), else ×1. The FX
    house flow (sim/bots.py, trader/flow_bots.py) scales by it."""
    tpd = tpd or ticks_per_day()
    t = int(tick_in_day) % tpd
    both = all(_window(r, tpd)[0] <= t < _window(r, tpd)[1]
               for r in ("LONDON", "US"))
    return 2.0 if both else 1.0


def next_open(region: str, session_tick: int, *, holidays: Iterable[int] = (),
              tpd: int | None = None) -> int | None:
    """The next session tick (> session_tick) at which `region` opens for
    continuous trading, skipping holidays; None for the 24h book."""
    if REGIONS[region].always_open:
        return None
    tpd = tpd or ticks_per_day()
    hol = set(holidays)
    o, _ = _window(region, tpd)
    # M16: a break's end and an intraday auction's end reopen continuous
    # trading too (both empty for M14's sessions).
    edges = sorted({o} | {b1 for _, b1 in break_windows(region, tpd)}
                   | {a1 for _, a1 in auction_windows(region, tpd)})
    day = max(0, int(session_tick)) // tpd
    for d in range(day, day + 400):
        if d in hol:
            continue
        for e in edges:
            start = d * tpd + e
            if start > session_tick:
                return start
    return None


def next_close(region: str, session_tick: int, *, holidays: Iterable[int] = (),
               tpd: int | None = None) -> int | None:
    """The next session tick (> session_tick) at which `region` closes."""
    if REGIONS[region].always_open:
        return None
    tpd = tpd or ticks_per_day()
    hol = set(holidays)
    _, c = _window(region, tpd)
    # M16: a lunch break stops continuous trading too (empty for M14).
    edges = sorted({c} | {b0 for b0, _ in break_windows(region, tpd)})
    day = max(0, int(session_tick)) // tpd
    for d in range(day, day + 400):
        if d in hol:
            continue
        for e in edges:
            end = d * tpd + e
            if end > session_tick:
                return end
    return None


def region_of_spec(spec: Any) -> str:
    """The region an instrument trades in.

    An explicit non-default `spec.region` wins (SONY → TOKYO, FTSE100_1 →
    LONDON); FX pairs and forwards are the 24h FX book; anything else trades
    in its currency's session (bonds: UST → US, BUND10Y → LONDON; options,
    swaps, MBS and tranches are USD → US; existing equities → US).
    """
    if spec is None:
        return "US"
    if getattr(spec, "asset_class", "") == "fx":
        return "FX"
    explicit = str(getattr(spec, "region", "") or "US").upper()
    if explicit != "US" and explicit in REGIONS:
        return explicit
    return CURRENCY_REGION.get(str(getattr(spec, "currency", "USD")), "US")


def parse_holidays(raw: Any, where: str = "scenario",
                   extra: Iterable[str] = ()) -> dict[str, list[int]]:
    """Validate a scenario `holidays` block: region → list of day indices
    (block-relative, >= 0). Raises ValueError naming the key. `extra` names
    regions a world week registers (M16), which may carry holidays too."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: holidays must be an object of region → [days]")
    known = {str(r).upper() for r in extra} - {"FX"}
    out: dict[str, list[int]] = {}
    for region, days in raw.items():
        key = str(region).upper()
        if key in known:
            pass
        elif key not in REGIONS or REGIONS[key].always_open:
            raise ValueError(
                f"{where}: holidays[{region!r}] — unknown region (use "
                f"{', '.join(EQUITY_REGIONS)})")
        if not isinstance(days, list):
            raise ValueError(f"{where}: holidays[{region!r}] must be a list of days")
        try:
            vals = sorted({int(d) for d in days})
        except (TypeError, ValueError):
            raise ValueError(
                f"{where}: holidays[{region!r}] must hold integer day indices") from None
        if any(d < 0 for d in vals):
            raise ValueError(f"{where}: holidays[{region!r}] days must be >= 0")
        out[key] = vals
    return out


def validate_region(value: Any, where: str, extra: Iterable[str] = ()) -> str:
    """An instrument entry's `region`: a known region name, upper-cased.
    `extra`: names a world week registers (M16) and so also accepted."""
    key = str(value or "").upper()
    if key not in REGIONS and key not in {str(r).upper() for r in extra}:
        raise ValueError(f"{where}: unknown region {value!r} — use "
                         f"{', '.join(REGIONS)}")
    return key


# ---------------------------------------------------------------------------
# The venue's region engine
# ---------------------------------------------------------------------------

class RegionEngine:
    """Regional sessions for one venue (module docstring). Inert unless the
    week has `regions_enabled`."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self.active: bool = False
        # Block-relative holidays per region (the scenario block).
        self.holidays: dict[str, set[int]] = {}
        # Last phase seen per region (transition detection).
        self.phases: dict[str, str] = {}
        # symbol → region (cleared on every listing change).
        self._region: dict[str, str] = {}
        # This venue's region (arena.Exchange.region / VENUE_REGION).
        self.venue_region: str = (config.VENUE_REGION or "").upper()
        # Per-region traded volume: cumulative, and at the start of the
        # region's current trading day (dashboard "volume today").
        self.volume: dict[str, int] = {}
        self._volume_sod: dict[str, int] = {}
        # region → {fills, units, notional_usd} for the block (report).
        self.by_region: dict[str, dict[str, Any]] = {}
        # Symbols snapped at an open, and the tick it happened on.
        self._snapped: set[str] = set()
        self._snapped_tick: int = -1
        # (region, session tick, ref before, ref after) of every open — the
        # gap tape (sim evidence, WORLD tab).
        self.gaps: list[dict[str, Any]] = []
        # Books this engine put into auction mode (so deactivation can
        # hand them back).
        self._held: set[str] = set()
        self._last_publish: int = -1

    # -- configuration ---------------------------------------------------

    def configure(self, scen: Any) -> None:
        """set_scenario / boot: switch on or off for the week."""
        was = self.active
        self.active = bool(scen.flag(FLAG))
        self._region.clear()
        if not self.active:
            if was:
                self._release_all()
            self.holidays = {}
            self.phases = {}
            return
        try:
            raw = parse_holidays(getattr(scen, "holidays", None) or {})
        except ValueError as exc:
            logger.error("Regions: %s — no holidays", exc)
            raw = {}
        self.holidays = {r: set(d) for r, d in raw.items()}
        self.phases = {}
        if not was:
            self.volume, self._volume_sod, self.by_region = {}, {}, {}
        self.apply_venue_filter()
        logger.info("REGIONS ON  %s%s", "  ".join(
            f"{r} {s.open_frac:.2f}-{s.close_frac:.2f}" for r, s in REGIONS.items()),
            f"  venue={self.venue_region}" if self.venue_region else "")

    def set_venue_region(self, region: str | None) -> None:
        """arena.Exchange.region: the region this venue serves."""
        self.venue_region = validate_region(region, "venue") if region else ""

    def apply_venue_filter(self) -> list[str]:
        """A regional venue lists only its region's instruments and the 24h
        FX book (§14.2). Returns the symbols taken off this venue."""
        if not (self.active and self.venue_region):
            return []
        allowed = {self.venue_region, "FX"}
        gone = [sym for sym in list(self.s.books)
                if self.region_of(sym) not in allowed]
        for sym in gone:
            self.s._unlist(sym)
        if gone:
            logger.info("REGIONAL VENUE %s — not listing %s",
                        self.venue_region, ", ".join(gone))
        return gone

    # -- queries ---------------------------------------------------------

    def region_of(self, symbol: str) -> str:
        """The region `symbol` trades in (cached per listing)."""
        r = self._region.get(symbol)
        if r is None:
            r = region_of_spec(self.s.specs[symbol])
            self._region[symbol] = r
        return r

    def forget(self, symbol: str | None = None) -> None:
        """Drop the region cache (a listing changed)."""
        if symbol is None:
            self._region.clear()
        else:
            self._region.pop(symbol, None)

    def session_tick(self) -> int:
        s = self.s
        if not getattr(s, "session_open", False):
            return 0
        return max(0, int(s.tick) - int(s.session_open_tick))

    def holidays_of(self, region: str) -> set[int]:
        return self.holidays.get(region, set())

    def phase_of(self, region: str, session_tick: int | None = None) -> str:
        st = self.session_tick() if session_tick is None else session_tick
        return phase_at(region, st, holidays=self.holidays_of(region))

    def symbol_phase(self, symbol: str) -> str:
        return self.phase_of(self.region_of(symbol))

    def frozen_symbols(self) -> set[str]:
        """Listed symbols whose region is not trading (closed / preopen):
        their marks hold at the last close. Empty when inactive."""
        if not (self.active and self.s.session_open):
            return set()
        # The phases as of the last transition run (on_tick happens after
        # the price loop): on a region's opening tick its marks stay frozen
        # through the blend and jump once, at the open, to the fundamental.
        asleep = {r for r in REGIONS
                  if self.phases.get(r, self.phase_of(r)) in ASLEEP_PHASES}
        if not asleep:
            return set()
        return {sym for sym in self.s.books if self.region_of(sym) in asleep}

    def is_frozen(self, symbol: str) -> bool:
        return (self.active and self.s.session_open and symbol in self.s.books
                and self.symbol_phase(symbol) in ASLEEP_PHASES)

    def business_day(self, region: str, day: int) -> bool:
        """True unless absolute day-clock `day` is a holiday of `region`."""
        if not self.active or not self.holidays.get(region):
            return True
        rel = int(day) - int(getattr(self.s, "day_offset", 0))
        return rel not in self.holidays[region]

    def holiday_for(self, spec: Any, day: int) -> bool:
        """True when absolute `day` is a holiday in `spec`'s region: its
        coupons / settlements / expiry wait for the next business day."""
        return self.active and not self.business_day(region_of_spec(spec), day)

    def holiday_for_ccy(self, ccy: str, day: int) -> bool:
        """True when `day` is a holiday of `ccy`'s home region (FX legs)."""
        if not self.active:
            return False
        return not self.business_day(CURRENCY_REGION.get(str(ccy), "US"), day)

    def due_days(self, spec: Any, day: int) -> list[int]:
        """The scheduled days whose payment falls due on business day `day`:
        [day] normally; on the first business day after a run of holidays
        also those holidays; [] on a holiday. Always [day] when inactive."""
        if not self.active:
            return [int(day)]
        region = region_of_spec(spec)
        if not self.business_day(region, day):
            return []
        out = [int(day)]
        d = int(day) - 1
        while d >= 0 and not self.business_day(region, d):
            out.insert(0, d)
            d -= 1
        return out

    # -- order entry -----------------------------------------------------

    def gate(self, spec: Any, symbol: str, order_type: str) -> ErrorMsg | None:
        """Reject an order on a region that is not taking it (§14.1):
        closed → MARKET_CLOSED with the next open tick; preopen / preclose →
        limit orders only (they join that region's auction)."""
        if not (self.active and self.s.session_open):
            return None
        region = self.region_of(symbol)
        st = self.session_tick()
        ph = self.phase_of(region, st)
        if ph == "open":
            return None
        if ph == "break":                                    # M16 §16.2
            nxt = next_open(region, st, holidays=self.holidays_of(region))
            return ErrorMsg(code="MARKET_CLOSED", message=(
                f"{region} lunch break — reopens at session tick {nxt}"
                + (f" (in {nxt - st} ticks)" if nxt is not None else "")))
        if ph in ("preopen", "preclose", "auction"):
            if order_type in AUCTION_ORDER_TYPES:
                return None
            if ph == "auction":                              # M16 §16.2
                return ErrorMsg(code="AUCTION_ONLY_LIMIT", message=(
                    f"{region} intraday auction: only limit orders may be "
                    f"entered into the call for {symbol}"))
            what = "opening" if ph == "preopen" else "closing"
            return ErrorMsg(code="AUCTION_ONLY_LIMIT", message=(
                f"{region} {ph}: only limit orders may be entered into the "
                f"{what} auction for {symbol}"))
        nxt = next_open(region, st, holidays=self.holidays_of(region))
        pre, _ = _auction_ticks(None, None)
        if nxt is None:
            when = "no session scheduled"
        else:
            when = (f"pre-open from session tick {max(0, nxt - pre)}, opens at "
                    f"session tick {nxt} (tick {self.s.session_open_tick + nxt}, "
                    f"in {nxt - st} ticks)")
        return ErrorMsg(code="MARKET_CLOSED", message=(
            f"{symbol} trades in {region}, which is closed — {when}"))

    # -- the tick ----------------------------------------------------------

    def _region_books(self, region: str) -> list[str]:
        return [sym for sym in self.s.books if self.region_of(sym) == region]

    def _hold(self, symbols: Iterable[str], on: bool) -> None:
        for sym in symbols:
            book = self.s.books.get(sym)
            if book is None:
                continue
            book.auction_mode = on
            (self._held.add if on else self._held.discard)(sym)

    def _release_all(self) -> None:
        for sym in list(self._held):
            book = self.s.books.get(sym)
            if book is not None and not getattr(self.s, "auction_phase", None):
                book.auction_mode = False
        self._held.clear()

    def on_open(self) -> None:
        """The block opened (_complete_open): put every region that is not
        trading at session tick 0 on hold, without crossing (the venue-wide
        opening auction has just run)."""
        if not self.active:
            return
        self.phases = {}
        self.gaps = []
        self._volume_sod = dict(self.volume)
        for region in REGIONS:
            ph = self.phase_of(region, 0)
            self.phases[region] = ph
            self._hold(self._region_books(region), ph != "open")
        self._last_publish = -1

    async def on_tick(self) -> None:
        """Each open tick: run the phase transitions (auctions, gap at the
        open, expiry of day orders at the close) and publish REGION_STATUS."""
        if not (self.active and self.s.session_open):
            return
        if getattr(self.s, "auction_phase", None):
            return      # the venue-wide closing auction owns every book now
        st = self.session_tick()
        changed: dict[str, dict[str, Any]] = {}
        for region in REGIONS:
            new = self.phase_of(region, st)
            old = self.phases.get(region)
            if new == old:
                continue
            self.phases[region] = new
            try:
                changed[region] = await self._transition(region, old, new, st)
            except Exception:                       # never break the tick
                logger.exception("Region %s %s→%s failed", region, old, new)
                changed[region] = {}
        every = max(1, int(config.REGION_PUBLISH_TICKS))
        if changed or self._last_publish < 0 or st - self._last_publish >= every:
            self._last_publish = st
            await self.publish(changed)

    async def _transition(self, region: str, old: str | None, new: str,
                          st: int) -> dict[str, Any]:
        books = self._region_books(region)
        info: dict[str, Any] = {"from": old, "to": new}
        if new == "preopen":
            self._hold(books, True)
        elif new in ("break", "auction"):
            # M16 §16.2: matching frozen; resting orders STAY (no expiry).
            self._hold(books, True)
        elif new == "open" and old == "auction":
            # M16: the intraday call crosses once at the window's end.
            info["cross"] = await self._cross(books)
            self._hold(books, False)
        elif new == "open" and old == "break":
            # M16: a plain reopen (HKEX has no post-lunch auction) unless the
            # region's profile asks for a cross + snap at the end of the break.
            world = getattr(self.s, "world", None)
            if world is not None and getattr(world, "break_auction", None) \
                    and world.break_auction(region):
                info["cross"] = await self._cross(books)
                info["gaps"] = self._snap_to_fundamental(region, books, st)
            self._hold(books, False)
        elif new == "open":
            if old in ("preopen", "closed", None):
                info["cross"] = await self._cross(books)
                info["gaps"] = self._snap_to_fundamental(region, books, st)
                self._volume_sod[region] = self.volume.get(region, 0)
            self._hold(books, False)
        elif new == "preclose":
            self._hold(books, True)
        elif new == "closed":
            if old in ("open", "preclose", "break", "auction"):
                info["cross"] = await self._cross(books)
                info["expired_orders"] = await self._expire_day_orders(books)
            self._hold(books, True)
        logger.info("REGION %-6s %s → %s  (session tick %d)", region, old, new, st)
        return info

    async def _cross(self, books: list[str]) -> dict[str, dict]:
        """One single-price cross per book (shared/orderbook.auction_execute)."""
        out: dict[str, dict] = {}
        for sym in books:
            book = self.s.books.get(sym)
            if book is None:
                continue
            book.auction_mode = False
            trades = book.auction_execute()
            if trades:
                out[sym] = {"price": trades[-1].price,
                            "volume": sum(t.quantity for t in trades)}
            for trade in trades:
                await self.s._process_trade(trade)
        return out

    async def _expire_day_orders(self, books: list[str]) -> int:
        """Day orders expire at the regional close: cancel what is resting."""
        n = 0
        for sym in books:
            book = self.s.books.get(sym)
            if book is None:
                continue
            owners = {o.team_id for o in book._orders.values()}
            for tid in owners:
                n += await self.s._cancel_resting_orders(
                    tid, reason=f"{self.region_of(sym)} close — day order expired",
                    symbol=sym) or 0
            self.s.stop_orders.pop(sym, None)
        return n

    def _snap_to_fundamental(self, region: str, books: list[str],
                             st: int) -> dict[str, list[float]]:
        """At the open the mark jumps to where the fundamental went while the
        region slept — the gap (§14.1). Returns {sym: [before, after]}."""
        s = self.s
        out: dict[str, list[float]] = {}
        if self._snapped_tick != s.tick:
            self._snapped, self._snapped_tick = set(), int(s.tick)
        self._snapped.update(books)
        for sym in books:
            engine = s.price_engines.get(sym)
            fund = s.registry.prices.get(sym)
            if engine is None or not fund or fund <= 0:
                continue
            before = float(s.ref_prices.get(sym, engine.market_price))
            engine.impact_buffer = 0.0
            engine.update_fair_value(float(fund))
            after = engine.tick()
            s.ref_prices[sym] = after
            engine.session_open = after         # a new day for SSR
            s.ssr_active.discard(sym)
            s._internal_ref.pop(sym, None)
            out[sym] = [round(before, 6), round(after, 6)]
            self.gaps.append({"region": region, "symbol": sym, "session_tick": st,
                              "before": before, "after": after})
        if len(self.gaps) > 5000:
            del self.gaps[:1000]
        return out

    def record_trade(self, symbol: str, quantity: int, price: float = 0.0) -> None:
        """Per-region volume (called for every fill while active): units,
        fills and USD notional (the season report's by_region table)."""
        r = self.region_of(symbol)
        self.volume[r] = self.volume.get(r, 0) + int(quantity)
        row = self.by_region.setdefault(r, {"fills": 0, "units": 0,
                                            "notional_usd": 0.0})
        row["fills"] += 1
        row["units"] += int(quantity)
        try:
            import exchange.fx_ledger as fx_ledger
            spec = self.s.specs[symbol]
            usd = spec.notional(float(price), int(quantity))
            if spec.currency != "USD":
                usd *= fx_ledger.rate_to_base(spec.currency)
            row["notional_usd"] += usd
        except Exception:
            pass

    def just_opened(self) -> set[str]:
        """Symbols whose mark gapped to the fundamental THIS tick."""
        return set(self._snapped) if self._snapped_tick == self.s.tick else set()

    def added_latency_ms(self, team_id: str) -> float:
        """REGION_LATENCY_MS[(venue region, team region)] — 0 for the same
        region, a global venue counting as "US" (§14.2). Only reached when
        the week has latency_enabled (ExchangeServer.latency_for)."""
        if not self.active:
            return 0.0
        venue = self.venue_region or "US"
        team = config.region_of_team(team_id)
        if venue == team:
            return 0.0
        if venue not in REGIONS or team not in REGIONS:
            return 0.0      # M16 pairs apply only while a world week registers them
        world = getattr(self.s, "world", None)
        if world is not None and getattr(world, "active", False):
            override = world.latency_override(venue, team)
            if override is not None:
                return float(override)
        return float(config.REGION_LATENCY_MS.get((venue, team), 0.0))

    def fee_notional(self, symbol: str, notional: float) -> float:
        """The notional a fee is charged on, in USD: a JPY / GBP world-market
        listing's quoted notional converted through the FX ledger (fees
        settle in USD, §D.1). Every other instrument: unchanged."""
        from plugins.instruments import regional
        spec = self.s.specs[symbol]
        if spec.currency == "USD" or not regional.handles(spec):
            return notional
        try:
            import exchange.fx_ledger as fx_ledger
            return notional * fx_ledger.rate_to_base(spec.currency)
        except Exception:
            return notional

    # -- publication -------------------------------------------------------

    def status(self, changed: dict[str, dict] | None = None) -> dict[str, Any]:
        """REGION_STATUS payload: the day clock, every region's phase and
        next open/close, per-region volume, the symbol → region map."""
        st = self.session_tick()
        tpd = ticks_per_day()
        regions: dict[str, Any] = {}
        for r, sess in REGIONS.items():
            o, c = _window(r, tpd)
            hol = self.holidays_of(r)
            regions[r] = {
                "phase": self.phase_of(r, st),
                "open_tick": o, "close_tick": c,
                "next_open": next_open(r, st, holidays=hol, tpd=tpd),
                "next_close": next_close(r, st, holidays=hol, tpd=tpd),
                "holidays": sorted(hol), "currency": sess.currency,
                "volume": int(self.volume.get(r, 0)),
                "volume_today": int(self.volume.get(r, 0)
                                    - self._volume_sod.get(r, 0)),
            }
            # M16: keys only for regions that have breaks / intraday auctions.
            if sess.breaks:
                regions[r]["breaks"] = [list(w) for w in break_windows(r, tpd)]
            if sess.auctions:
                regions[r]["auctions"] = [list(w) for w in auction_windows(r, tpd)]
        out = {
            "session_tick": st, "tick_in_day": st % tpd, "ticks_per_day": tpd,
            "preopen_ticks": _auction_ticks(None, None)[0],
            "preclose_ticks": _auction_ticks(None, None)[1],
            "day": st // tpd, "tick": int(self.s.tick),
            "overlap_factor": overlap_factor(st % tpd, tpd),
            "regions": regions,
            "symbols": {sym: self.region_of(sym) for sym in self.s.books},
        }
        if self.venue_region:
            out["venue_region"] = self.venue_region
        basis = self.adr_basis()
        if basis:
            out["adr"] = basis
        if changed:
            out["changed"] = changed
        return out

    def adr_basis(self) -> dict[str, dict[str, float]]:
        """Cross-listing basis of every listed ADR: venue mark vs the fair
        value from its home listing and the FX rate (WORLD tab)."""
        from plugins.instruments import regional
        out: dict[str, dict[str, float]] = {}
        for sym in self.s.books:
            spec = self.s.specs[sym]
            if not regional.is_adr(spec):
                continue
            fair = regional.adr_fair(spec, self.s.ref_prices, self.s.registry.prices)
            mark = float(self.s.ref_prices.get(sym) or 0.0)
            if fair and mark:
                out[sym] = {"mark": round(mark, 6), "fair": round(fair, 6),
                            "basis_bp": round((mark / fair - 1.0) * 1e4, 3)}
        return out

    async def publish(self, changed: dict[str, dict] | None = None) -> None:
        data = self.status(changed)
        moved = ", ".join(f"{r} {v.get('to')}" for r, v in (changed or {}).items())
        await self.s._broadcast(SessionEvent(
            event="REGION_STATUS",
            message=(f"Regions: {moved}" if moved else "Regions"),
            data=data))


__all__ = ["REGIONS", "Session", "RegionEngine", "phase", "phase_at", "is_open",
           "overlap_factor", "next_open", "next_close", "region_of_spec",
           "parse_holidays", "CURRENCY_REGION", "register",
           "unregister_all_dynamic", "validate_session", "break_windows",
           "auction_windows"]
