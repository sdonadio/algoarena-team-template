"""
exchange/calendar.py — the market event calendar and shock ramps.

Three event kinds, all declared in the week scenario file:

  earnings    {symbol, tick, magnitude_range}   single name, direction random
  econ_print  {tick, magnitude_range}           market-wide
  dividend    {symbol, tick, amount_per_share}  cash settlement
  flash       {symbol?, tick, magnitude_range, revert_ticks}
              UNANNOUNCED short-lived dislocation (see "Flashes" below)

Commodity kinds (M9, docs/MULTI_ASSET_IMPLEMENTATION.md §9.6) — ramps on an
unlisted `<root>_SPOT` series, which both contract months then follow:

  opec            {symbol, tick, magnitude_range}   direction random
  inventory_print {symbol, tick, magnitude_range}   direction random
  cold_snap       {symbol, tick, magnitude_range, direction}  default "up"
  carry_shift     {symbol: root, tick, new_carry}   re-prices both months

Rates kinds (M10, §10.5 / §10.7) — curve moves and credit events, fired by
exchange/rates.py:fire_event, never symbol ramps:

  fed_decision     {tick, bp_range, direction?, ramp_ticks?}   parallel bump
  cpi_print        {tick, bp_range, direction?, ramp_ticks?}   twist
  treasury_auction {tick, tenor, bp, duration_ticks}           one tenor, reverts
  downgrade        {symbol, tick, to}                          issuer re-rated
  upgrade          {symbol, tick, to}
  default          {symbol, tick, recovery: 0.4}               mark → recovery
  credit_cycle     {tick, widen_bp?, default_multiplier?}      spreads widen (A and below)

Curve events are announced like econ_print — timing and range, never the
direction or the size actually drawn.

Vol kinds (M12 §12.6) — shift an option underlying's implied-vol surface
(exchange/vol_state.py); the underlying's price is untouched:

  vol_crush       {underlying, tick, atm_mult: 0.7}            after earnings
  vol_spike       {underlying | "ALL", tick, atm_mult: 1.5, skew_pts: -0.05}

The design decision that makes this teachable: events are **announced in
advance without direction**. Students know an earnings print lands at tick 350
and that it will move NVDA by 3–8%; they do not know which way. Predicting an
event is therefore a strategy (straddle it, size down into it, trade the ramp
after it) rather than a coin flip, and the simulator can price the difference
between knowing the timing and knowing the outcome.

Shock ramps
-----------
Real news does not move a price in one tick. Every price event — calendar or
teacher-injected — is applied as a ramp: the fair value walks to
`overshoot × move` over `ramp_ticks`, then settles back to `move` over half as
many again. Momentum strategies then have something real to catch, and
mean-reversion strategies have the overshoot to fade.

Flashes
-------
A flash is the one event kind that is NOT announced: it never appears in the
CALENDAR feed, the upcoming list or the public scenario. At its tick the
symbol's fair value jumps by ±m% in one tick and walks back to where it was
over `revert_ticks` ticks; a FLASH session event goes out as it happens
(data: symbol, pct, revert_ticks, tick). The house market maker quotes
around the venue mark, so for a few seconds its quotes sit at the dislocated
level: a bot that trades against the flash on the next message and exits on
the revert profits; a bot still chewing through its backlog does not.
Week files may list flashes one by one, or use the expansion form

    {"kind": "flash", "every": 170, "start": 60, "end": 2900,
     "jitter": 40, "avoid": 40, "magnitude_range": [0.006, 0.012],
     "revert_ticks": 3, "symbols": [...optional...], "seed": optional}

which places one flash per `every` ticks (± `jitter`), skipping anything
within `avoid` ticks of the week's other events, with the symbol, side and
size drawn from a dedicated RNG. That RNG is seeded from "seed", else the
FLASH_SEED env var, else the global RNG at load time — reproducible in the
simulator (which seeds the global RNG) and unknowable to students live.

Headlines (the week-10 news tape)
---------------------------------
The other unannounced kind. A week file may carry a top-level

    "headlines": {"every": 150, "jitter": 60, "start": 300, "end": 10200,
                  "universe": [...], "delay": [20, 40],
                  "magnitude_range": [0.008, 0.025], "fidelity": 0.85,
                  "tone_weights": {"positive": 0.4, "negative": 0.4,
                                   "neutral": 0.2},
                  "ramp_ticks": 15, "settle_ticks": 30, "overshoot": 1.15,
                  "neutral_noise_prob": 0.3, "neutral_noise_pct": 0.003,
                  "avoid": 60, "seed": optional}

(or the same dict as an event, {"kind": "headline", "every": ...}). It
expands into one headline per `every` ticks (± `jitter`): a symbol from the
universe, a hidden TONE drawn from tone_weights and a text from the template
bank in exchange/headlines.py consistent with that tone. The server prints it
at once as a NEWS session event (never in the CALENDAR / "Upcoming" stream)
and, `delay` ticks later (drawn per headline), moves the symbol's fair value
through a news Ramp with the spec's own ramp/settle/overshoot: in the tone's
direction with probability `fidelity`, else the other way (a noisy tape), by
a magnitude in magnitude_range. A neutral headline moves nothing — except,
with probability neutral_noise_prob, a coin-flip ±neutral_noise_pct "noise"
move that punishes a bot trading every headline. A headline is dropped when a
scheduled event lands within `avoid` ticks of it or of its move window, so
news never fights an earnings ramp.

Everything is pre-drawn from a dedicated RNG — seeded from the spec's
"seed", else HEADLINE_SEED (salted by the venue's PORT, so each venue prints
its own tape), else the global RNG at load time — so the tape is a pure
function of (spec, busy ticks, seed) and firing never touches the global RNG.
No "headlines" key: nothing here runs.
"""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field
from typing import Any, Iterable

import exchange.config as config
import exchange.headlines as headlines_bank

logger = logging.getLogger(__name__)

EARNINGS = "earnings"
ECON_PRINT = "econ_print"
DIVIDEND = "dividend"
FLASH = "flash"
HEADLINE = "headline"
# Kinds that are never published ahead of time.
UNANNOUNCED_KINDS = (FLASH, HEADLINE)

OPEC = "opec"
INVENTORY_PRINT = "inventory_print"
COLD_SNAP = "cold_snap"
CARRY_SHIFT = "carry_shift"
VOL_CRUSH = "vol_crush"
VOL_SPIKE = "vol_spike"
VOL_KINDS = (VOL_CRUSH, VOL_SPIKE)
COMMODITY_PRICE_KINDS = (OPEC, INVENTORY_PRINT, COLD_SNAP)
PRICE_KINDS = (EARNINGS, ECON_PRINT) + COMMODITY_PRICE_KINDS
# M10 rates kinds (exchange/rates.py:fire_event).
FED_DECISION = "fed_decision"
CPI_PRINT = "cpi_print"
TREASURY_AUCTION = "treasury_auction"
DOWNGRADE = "downgrade"
UPGRADE = "upgrade"
DEFAULT = "default"
CREDIT_CYCLE = "credit_cycle"
CURVE_KINDS = (FED_DECISION, CPI_PRINT, TREASURY_AUCTION)
CREDIT_KINDS = (DOWNGRADE, UPGRADE, DEFAULT, CREDIT_CYCLE)
RATES_KINDS = CURVE_KINDS + CREDIT_KINDS
KNOWN_KINDS = PRICE_KINDS + (DIVIDEND, CARRY_SHIFT) + RATES_KINDS
# Fields a rates event carries in CalendarEvent.extra, with their caster.
_RATES_FIELDS: dict[str, Any] = {
    "bp": float, "tenor": str, "duration_ticks": int, "ramp_ticks": int,
    "to": str, "recovery": float, "widen_bp": float,
    "default_multiplier": float, "currency": str, "floor_rating": str,
    # M24 §24.7: cpi_print's optional inflation fields (absent: M10 only).
    "cpi_mom": float, "surprise_bp": float,
}

# FX kinds (M11, docs/MULTI_ASSET_IMPLEMENTATION.md §11.3). Fired by
# exchange/fx_engine.py:FXEngine.fire_event, through the same ramp machinery:
#
#   central_bank    {tick, currency, bp_range, direction?}  bumps that
#                   currency's curve (forwards, BUND) and shifts the spot
#                   drift UIP-style (k x dz, k = FX_UIP_K); direction random
#   fx_intervention {tick, symbol, magnitude_range, direction}  ramp on a pair
#   risk_off        {tick, magnitude}  USDJPY -m, USDCHF -m, AUDUSD -m,
#                   equities -m/2: one correlated ramp set
#   payrolls        {tick, magnitude_range}  every USD pair, USD direction
#                   unknown until it prints
#   fx_basis        {tick, symbol (a cross), basis}  sets the cross's basis,
#                   the triangle opens; arbitrage absorbs it
CENTRAL_BANK = "central_bank"
FX_INTERVENTION = "fx_intervention"
RISK_OFF = "risk_off"
PAYROLLS = "payrolls"
FX_BASIS = "fx_basis"
FX_KINDS = (CENTRAL_BANK, FX_INTERVENTION, RISK_OFF, PAYROLLS, FX_BASIS)
KNOWN_KINDS = KNOWN_KINDS + FX_KINDS
KNOWN_KINDS = KNOWN_KINDS + VOL_KINDS            # M12

# Securitized kinds (M13 §13.4), fired by exchange/securitized_engine.py —
# never symbol ramps:
#
#   rate_rally      {tick, bp, ramp_ticks?}      fed_decision fixed DOWN by bp
#                                                (the prepayment wave)
#   servicer_report {tick, symbol}               next period published one
#                                                period early, ±noise
#   factor_shock    {tick, symbol, cpr_mult}     the pool's CPR × cpr_mult
RATE_RALLY = "rate_rally"
SERVICER_REPORT = "servicer_report"
FACTOR_SHOCK = "factor_shock"
SECURITIZED_KINDS = (RATE_RALLY, SERVICER_REPORT, FACTOR_SHOCK)
KNOWN_KINDS = KNOWN_KINDS + SECURITIZED_KINDS
_SECURITIZED_FIELDS: dict[str, Any] = {
    "bp": float, "ramp_ticks": int, "cpr_mult": float, "currency": str,
    "noise": float,
}

# Region kind (M14 §14.3), fired by ExchangeServer._fire_region_shock through
# the ramp machinery:
#
#   region_shock    {tick, region, magnitude_range, direction?}  every
#                   instrument of that region (its index series for a
#                   futures contract) ramps by one drawn move; a region
#                   that is closed shows the move as a gap at its open
#
# Announced like earnings — the region and the range, never the direction.
# Holidays are a scenario block (`holidays`), not an event.
REGION_SHOCK = "region_shock"
REGION_KINDS = (REGION_SHOCK,)
KNOWN_KINDS = KNOWN_KINDS + REGION_KINDS

# World kinds (M16 §16.8), fired by exchange/world.py:WorldEngine.fire_event:
#
#   devaluation     {tick, currency, pct (0-0.9), ramp_ticks?, equity_pct?,
#                   announce? (default false)}  the currency's USD value falls
#                   by pct the same tick (USDxxx × 1/(1−pct)); NOT on the
#                   calendar unless announce is true
#   capital_control {tick, currency, window_frac: [a, b] | null, tax_bps?,
#                   capacity_usd?, queue?}  replaces the convertibility rule
#   connect_halt    {tick, duration_ticks}  Connect closed for the duration
DEVALUATION = "devaluation"
CAPITAL_CONTROL = "capital_control"
CONNECT_HALT = "connect_halt"
WORLD_KINDS = (DEVALUATION, CAPITAL_CONTROL, CONNECT_HALT)
KNOWN_KINDS = KNOWN_KINDS + WORLD_KINDS

# Credit-derivatives kinds (M21 §21.11), fired by exchange/credit_derivs.py —
# never symbol ramps:
#
#   spread_widening {tick, symbol | issuer | "ALL", bp, target: both | bond |
#                   cds (default both), ramp_ticks (20)}  ramps a spread add-on
#   cds_roll        {tick, index}  lists the index's next series
CDS_ROLL = "cds_roll"
SPREAD_WIDENING = "spread_widening"
CREDIT_DERIV_KINDS = (SPREAD_WIDENING, CDS_ROLL)
KNOWN_KINDS = KNOWN_KINDS + CREDIT_DERIV_KINDS
_CREDIT_DERIV_TARGETS = ("both", "bond", "cds")

# Volatility-product kinds (M23 §23.8), fired by exchange/vol_products.py:
#
#   vix_settlement  {tick, symbol}  the VX special opening quotation (mean
#                   ARENA_VIX over SOQ_WINDOW_TICKS), then the M9 expiry path
VIX_SETTLEMENT = "vix_settlement"
VOL_PRODUCT_KINDS = (VIX_SETTLEMENT,)
KNOWN_KINDS = KNOWN_KINDS + VOL_PRODUCT_KINDS
# Funding kinds (M24 §24.10), fired by exchange/repo.py from the scenario's
# events (session-relative ticks) — not calendar events, never ramps:
#
#   repo_squeeze {tick, symbol, specialness_bp, duration_ticks}
#   fails        {tick, symbol, pct}
#   mmf_run      {tick, pct}
# The M10 cpi_print gains two optional fields, cpi_mom and surprise_bp
# (absent: M10's twist only, byte-identical).
REPO_SQUEEZE = "repo_squeeze"
FAILS = "fails"
MMF_RUN = "mmf_run"
FUNDING_KINDS = (REPO_SQUEEZE, FAILS, MMF_RUN)
# Hybrid kinds (M25 §25.8), fired by exchange/hybrids.py — never symbol ramps:
#
#   cb_call                 {tick, symbol}            a forced issuer call notice
#   pfd_dividend_suspension {tick, symbol, quarters}  the next N preferred
#                           dividends are cancelled (non-cumulative: lost)
CB_CALL = "cb_call"
PFD_DIVIDEND_SUSPENSION = "pfd_dividend_suspension"
HYBRID_KINDS = (CB_CALL, PFD_DIVIDEND_SUSPENSION)
KNOWN_KINDS = KNOWN_KINDS + HYBRID_KINDS
# Flash (unannounced, week 7) is a known single-event kind; a headline only
# arrives through its series form (see expand_headline_series).
KNOWN_KINDS = KNOWN_KINDS + (FLASH,)

# Headline (news tape) defaults — see the module docstring.
HEADLINE_DEFAULTS: dict[str, Any] = {
    "every": 150, "jitter": 60, "start": 300, "end": 10200,
    "delay": [20, 40], "magnitude_range": [0.008, 0.025], "fidelity": 0.85,
    "tone_weights": {"positive": 0.4, "negative": 0.4, "neutral": 0.2},
    "ramp_ticks": 15, "settle_ticks": 30, "overshoot": 1.15,
    "neutral_noise_prob": 0.3, "neutral_noise_pct": 0.003, "avoid": 60,
}

# Flash defaults. 0.6–1.2% in one tick stays far inside every collar week 7
# runs: LULD_BAND_PCT 0.08 (orders > 8% from the mark), the 5%/60 s velocity
# halt and the 25% session band. The server also skips a flash on a symbol
# that is halted, mid-ramp, or already close to the velocity threshold.
FLASH_MAGNITUDE_RANGE = (0.006, 0.012)
FLASH_REVERT_TICKS = 3
FLASH_AVOID_TICKS = 40

# How much earlier the priority calendar feed (the `calendar_feed` upgrade)
# hears that an event is imminent, as a multiple of the normal announcement
# lead. 2 = twice as early.
EARLY_LEAD_MULTIPLE = 2


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

@dataclass
class CalendarEvent:
    """One scheduled market event."""

    kind: str
    tick: int
    symbol: str | None = None
    magnitude_range: tuple[float, float] = (0.03, 0.06)
    amount_per_share: float = 0.0
    market_wide: bool = False
    # Direction fixed in the scenario file ("up"/"down"); None = random at
    # fire time, which is the normal case.
    forced_direction: str | None = None
    # carry_shift: the annual carry both months of `symbol` (a root) move to.
    new_carry: float | None = None
    # Rates kinds (M10): bp_range (as magnitude_range, in bp), plus the
    # kind's own fields (_RATES_FIELDS) — tenor, bp, to, recovery, …
    extra: dict[str, Any] = field(default_factory=dict)
    # M11 FX kinds: central_bank's currency and bp range, fx_basis's basis,
    # risk_off's fixed magnitude.
    currency: str | None = None
    bp_range: tuple[float, float] | None = None
    basis: float | None = None
    magnitude: float | None = None
    # vol_crush / vol_spike (M12): the surface to shift ("ALL" = every one),
    # the ATM multiplier and the additive skew shift.
    underlying: str | None = None
    atm_mult: float | None = None
    skew_pts: float = 0.0

    announced: bool = False
    # M16: an unannounced devaluation is never on the calendar's
    # ahead-of-time lists (upcoming / all_public / announcements).
    hidden: bool = False
    # The early wave, sent only to teams that bought the priority calendar
    # feed. Tracked separately so the normal announcement still fires later
    # for everyone, including them.
    early_announced: bool = False
    fired: bool = False
    # Resolved when the event fires — never announced in advance.
    resolved_pct: float | None = None
    # Flash only: ticks to walk back to the pre-flash level.
    revert_ticks: int = FLASH_REVERT_TICKS
    # Flash only, set by the expansion form: the move pre-drawn from the
    # flash RNG (so firing never touches the global RNG) and a uniform
    # [0, 1) used to pick the symbol among those eligible at fire time.
    preset_pct: float | None = None
    pick: float | None = None
    symbols: tuple[str, ...] | None = None
    # Headline only (expand_headline_series): the public wire item and the
    # hidden part — tone, the delay before the move and the move's ramp
    # shape. preset_pct carries the signed move (0.0 = no move).
    news_id: str = ""
    headline: str = ""
    source: str = ""
    tone: str = ""
    delay: int = 0
    news_ramp: tuple[int, int, float] | None = None

    @property
    def unannounced(self) -> bool:
        """True for kinds never published ahead of time (flash, headline)."""
        return self.kind in UNANNOUNCED_KINDS

    def public(self) -> dict[str, Any]:
        """The version students are allowed to see. No direction, ever."""
        out: dict[str, Any] = {"kind": self.kind, "tick": self.tick}
        if self.symbol:
            out["symbol"] = self.symbol
        if self.market_wide:
            out["market_wide"] = True
        if self.kind == DIVIDEND:
            out["amount_per_share"] = self.amount_per_share
        elif self.kind == CARRY_SHIFT:
            pass                  # the new carry is the news: not pre-announced
        elif self.kind in (FED_DECISION, CPI_PRINT):
            out["bp_range"] = list(self.magnitude_range)    # size, never direction
        elif self.kind == TREASURY_AUCTION:
            out["tenor"] = self.extra.get("tenor")
        elif self.kind in RATES_KINDS:
            pass                  # credit events: what happens is the news
        elif self.kind == CENTRAL_BANK:
            out["currency"] = self.currency
            out["bp_range"] = list(self.bp_range or (0.0, 0.0))
        elif self.kind == FX_BASIS:
            pass                  # the basis is the news: not pre-announced
        elif self.kind == RISK_OFF:
            out["magnitude"] = self.magnitude
        elif self.kind in VOL_KINDS:
            out["underlying"] = self.underlying   # the size is the news
        elif self.kind in SECURITIZED_KINDS:
            pass                  # M13: what the pool does is the news
        elif self.kind in REGION_KINDS:                    # M14
            out["region"] = self.extra.get("region")
            out["magnitude_range"] = list(self.magnitude_range)
        elif self.kind in WORLD_KINDS:                     # M16
            if self.currency:
                out["currency"] = self.currency          # what happens is the news
        elif self.kind in VOL_PRODUCT_KINDS:               # M23: the SOQ tick
            pass
        elif self.kind in CREDIT_DERIV_KINDS:              # M21
            if self.extra.get("issuer"):
                out["issuer"] = self.extra["issuer"]
            if self.kind == CDS_ROLL:
                out["index"] = self.extra.get("index")
        elif self.kind in HYBRID_KINDS:                    # M25
            pass                  # what the issuer does is the news
        else:
            out["magnitude_range"] = list(self.magnitude_range)
        return out

    def resolve(self) -> float:
        """Draw the actual signed move. Called once, at fire time."""
        if self.preset_pct is not None:
            self.resolved_pct = self.preset_pct
            return self.resolved_pct
        lo, hi = self.magnitude_range
        pct = random.uniform(float(lo), float(hi))
        if self.forced_direction:
            sign = -1.0 if str(self.forced_direction).lower().startswith(
                ("d", "-", "n")) else 1.0
        else:
            sign = random.choice((-1.0, 1.0))
        self.resolved_pct = pct * sign
        return self.resolved_pct


def event_from_dict(raw: dict[str, Any]) -> CalendarEvent | None:
    """Parse one scenario event entry. Returns None if it is unusable."""
    kind = str(raw.get("kind", ""))
    if kind == "ipo":
        return None        # not the calendar's business — server._advance_ipos
    from exchange.firms import FIRM_EVENT_KINDS                  # Part III
    if kind in FIRM_EVENT_KINDS:
        return None        # the firm engine's (exchange/firms.py) — no market move
    if kind == "etf_flow":
        return None        # M22: house ETF flow, run by exchange/etf.py — no ramp
    if kind in FUNDING_KINDS:
        return None        # M24: repo squeeze / fails / MMF run (exchange/repo.py)
    if kind not in KNOWN_KINDS:
        logger.warning("Calendar: ignoring unknown event kind %r", kind)
        return None
    new_carry = None
    if kind == CARRY_SHIFT:
        try:
            new_carry = float(raw["new_carry"])
        except (KeyError, TypeError, ValueError):
            logger.warning("Calendar: carry_shift without a numeric new_carry")
            return None
        if not raw.get("symbol"):
            logger.warning("Calendar: carry_shift needs a symbol (the root)")
            return None
    underlying = atm_mult = None
    skew_pts = 0.0
    if kind in VOL_KINDS:
        underlying = raw.get("underlying") or raw.get("symbol")
        if not underlying:
            logger.warning("Calendar: %s needs an underlying (or \"ALL\")", kind)
            return None
        try:
            atm_mult = float(raw.get("atm_mult", 0.7 if kind == VOL_CRUSH else 1.5))
            skew_pts = float(raw.get("skew_pts", 0.0) or 0.0)
        except (TypeError, ValueError):
            logger.warning("Calendar: %s with a non-numeric atm_mult/skew_pts", kind)
            return None
        if atm_mult <= 0:
            logger.warning("Calendar: %s atm_mult must be > 0", kind)
            return None
    try:
        tick = int(raw.get("tick", 0))
    except (TypeError, ValueError):
        return None
    if tick <= 0:
        return None
    if kind in RATES_KINDS:
        return _rates_event(kind, tick, raw)
    if kind in SECURITIZED_KINDS:
        return _securitized_event(kind, tick, raw)
    if kind in REGION_KINDS:
        return _region_event(kind, tick, raw)
    if kind in WORLD_KINDS:
        return _world_event(kind, tick, raw)
    if kind in CREDIT_DERIV_KINDS:                               # M21
        return _credit_deriv_event(kind, tick, raw)
    if kind in HYBRID_KINDS:                                     # M25
        return _hybrid_event(kind, tick, raw)
    default_mag = FLASH_MAGNITUDE_RANGE if kind == FLASH else (0.03, 0.06)
    mag = raw.get("magnitude_range") or list(default_mag)
    try:
        lo, hi = float(mag[0]), float(mag[1])
    except (TypeError, ValueError, IndexError):
        lo, hi = default_mag
    if lo > hi:
        lo, hi = hi, lo
    if kind == FLASH:
        symbols = raw.get("symbols")
        return CalendarEvent(
            kind=FLASH, tick=tick, symbol=raw.get("symbol"),
            magnitude_range=(lo, hi),
            forced_direction=raw.get("direction"),
            revert_ticks=_revert_ticks(raw),
            symbols=tuple(str(x) for x in symbols) if symbols else None,
        )
    fx_fields = _fx_fields(kind, raw)
    if fx_fields is None:
        return None
    return CalendarEvent(
        kind=kind,
        tick=tick,
        symbol=raw.get("symbol") or (
            underlying if underlying and str(underlying).upper() != "ALL" else None),
        magnitude_range=(lo, hi),
        amount_per_share=float(raw.get("amount_per_share", 0.0) or 0.0),
        market_wide=bool(raw.get("market_wide")) or kind == ECON_PRINT,
        forced_direction=raw.get("direction") or (
            "up" if kind == COLD_SNAP else None),
        new_carry=new_carry,
        **fx_fields,
        underlying=underlying,
        atm_mult=atm_mult,
        skew_pts=skew_pts,
    )


def _rates_event(kind: str, tick: int, raw: dict[str, Any]) -> CalendarEvent | None:
    """Parse an M10 rates event (see the module docstring). None if unusable."""
    extra: dict[str, Any] = {}
    for key, cast in _RATES_FIELDS.items():
        if raw.get(key) is None:
            continue
        try:
            extra[key] = cast(raw[key])
        except (TypeError, ValueError):
            logger.warning("Calendar: %s has a non-%s %s", kind, cast.__name__, key)
            return None
    lo = hi = 0.0
    if kind in (FED_DECISION, CPI_PRINT):
        rng = raw.get("bp_range") or [0.0, 25.0]
        try:
            lo, hi = sorted((float(rng[0]), float(rng[1])))
        except (TypeError, ValueError, IndexError):
            logger.warning("Calendar: %s needs bp_range [lo, hi]", kind)
            return None
    if kind == TREASURY_AUCTION and ("tenor" not in extra or "bp" not in extra):
        logger.warning("Calendar: treasury_auction needs a tenor and bp")
        return None
    if kind in (DOWNGRADE, UPGRADE) and (not raw.get("symbol") or "to" not in extra):
        logger.warning("Calendar: %s needs a symbol and a rating to move to", kind)
        return None
    if kind == DEFAULT and not raw.get("symbol"):
        logger.warning("Calendar: default needs a symbol")
        return None
    return CalendarEvent(kind=kind, tick=tick, symbol=raw.get("symbol"),
                         magnitude_range=(lo, hi),
                         forced_direction=raw.get("direction"), extra=extra)
def _securitized_event(kind: str, tick: int,
                       raw: dict[str, Any]) -> CalendarEvent | None:
    """Parse an M13 securitized event. None if unusable (logged)."""
    extra: dict[str, Any] = {}
    for key, cast in _SECURITIZED_FIELDS.items():
        if raw.get(key) is None:
            continue
        try:
            extra[key] = cast(raw[key])
        except (TypeError, ValueError):
            logger.warning("Calendar: %s has a non-%s %s", kind, cast.__name__, key)
            return None
    if kind == RATE_RALLY and "bp" not in extra:
        logger.warning("Calendar: rate_rally needs bp")
        return None
    if kind in (SERVICER_REPORT, FACTOR_SHOCK) and not raw.get("symbol"):
        logger.warning("Calendar: %s needs a symbol", kind)
        return None
    if kind == FACTOR_SHOCK and not extra.get("cpr_mult", 0) > 0:
        logger.warning("Calendar: factor_shock needs cpr_mult > 0")
        return None
    return CalendarEvent(kind=kind, tick=tick, symbol=raw.get("symbol"),
                         magnitude_range=(0.0, 0.0), extra=extra)


def _region_event(kind: str, tick: int,
                  raw: dict[str, Any]) -> CalendarEvent | None:
    """Parse an M14 region_shock. None if unusable (logged). Any registered
    region but the 24h FX book (M16: the world regions too)."""
    from exchange.regions import EQUITY_REGIONS, REGIONS
    region = str(raw.get("region") or "").upper()
    if region not in EQUITY_REGIONS and (
            region not in REGIONS or REGIONS[region].always_open):
        logger.warning("Calendar: region_shock needs a region (%s)",
                       ", ".join(r for r, s in REGIONS.items() if not s.always_open))
        return None
    mag = raw.get("magnitude_range") or [0.03, 0.06]
    try:
        lo, hi = sorted((float(mag[0]), float(mag[1])))
    except (TypeError, ValueError, IndexError):
        logger.warning("Calendar: region_shock needs magnitude_range [lo, hi]")
        return None
    return CalendarEvent(kind=kind, tick=tick, magnitude_range=(lo, hi),
                         forced_direction=raw.get("direction"),
                         extra={"region": region})


def _world_event(kind: str, tick: int,
                 raw: dict[str, Any]) -> CalendarEvent | None:
    """Parse an M16 devaluation / capital_control / connect_halt (logged
    and None if unusable)."""
    extra: dict[str, Any] = {}
    ccy = raw.get("currency")
    try:
        if kind == DEVALUATION:
            pct = float(raw.get("pct"))
            if not 0 < pct <= 0.9 or not ccy:
                raise ValueError("devaluation needs a currency and 0 < pct <= 0.9")
            extra = {"pct": pct, "equity_pct": float(raw.get("equity_pct", 0.0) or 0.0),
                     "ramp_ticks": int(raw.get("ramp_ticks", 1) or 1),
                     "announce": bool(raw.get("announce", False))}
        elif kind == CAPITAL_CONTROL:
            if not ccy:
                raise ValueError("capital_control needs a currency")
            window = raw.get("window_frac")
            if window is not None:
                a, b = float(window[0]), float(window[1])
                if not 0 <= a < b <= 1:
                    raise ValueError("window_frac must be [a, b] inside [0, 1]")
                window = [a, b]
            extra = {"window_frac": window}
            for key, cast in (("tax_bps", float), ("capacity_usd", float),
                              ("queue", bool)):
                if raw.get(key) is not None:
                    extra[key] = cast(raw[key])
        else:
            extra = {"duration_ticks": int(raw.get("duration_ticks", 60))}
            if extra["duration_ticks"] <= 0:
                raise ValueError("duration_ticks must be > 0")
    except (TypeError, ValueError, IndexError) as exc:
        logger.warning("Calendar: malformed %s event %r (%s)", kind, raw, exc)
        return None
    ev = CalendarEvent(kind=kind, tick=tick, magnitude_range=(0.0, 0.0),
                       currency=str(ccy) if ccy else None, extra=extra)
    if kind == DEVALUATION and not extra["announce"]:
        ev.hidden = True
    return ev


def _credit_deriv_event(kind: str, tick: int,
                        raw: dict[str, Any]) -> CalendarEvent | None:
    """Parse an M21 spread_widening / cds_roll (logged and None if unusable)."""
    try:
        if kind == CDS_ROLL:
            extra: dict[str, Any] = {"index": str(raw.get("index") or "CDX_ARENA")}
        else:
            target = str(raw.get("target") or "both")
            if target not in _CREDIT_DERIV_TARGETS:
                raise ValueError(f"target must be one of {_CREDIT_DERIV_TARGETS}")
            if not (raw.get("symbol") or raw.get("issuer")):
                raise ValueError("spread_widening needs a symbol, an issuer or \"ALL\"")
            extra = {"bp": float(raw["bp"]), "target": target,
                     "ramp_ticks": int(raw.get("ramp_ticks", 20))}
            if raw.get("issuer"):
                extra["issuer"] = str(raw["issuer"])
            if extra["ramp_ticks"] < 0:
                raise ValueError("ramp_ticks must be >= 0")
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("Calendar: malformed %s event %r (%s)", kind, raw, exc)
        return None
    return CalendarEvent(kind=kind, tick=tick, symbol=raw.get("symbol"),
                         magnitude_range=(0.0, 0.0), extra=extra)


def _hybrid_event(kind: str, tick: int,
                  raw: dict[str, Any]) -> CalendarEvent | None:
    """Parse an M25 cb_call / pfd_dividend_suspension (logged and None if
    unusable)."""
    if not raw.get("symbol"):
        logger.warning("Calendar: %s needs a symbol", kind)
        return None
    extra: dict[str, Any] = {}
    if kind == PFD_DIVIDEND_SUSPENSION:
        try:
            extra["quarters"] = int(raw.get("quarters", 1))
            if extra["quarters"] < 1:
                raise ValueError("quarters must be >= 1")
        except (TypeError, ValueError) as exc:
            logger.warning("Calendar: malformed %s event %r (%s)", kind, raw, exc)
            return None
    return CalendarEvent(kind=kind, tick=tick, symbol=str(raw["symbol"]),
                         magnitude_range=(0.0, 0.0), extra=extra)


def _fx_fields(kind: str, raw: dict[str, Any]) -> dict[str, Any] | None:
    """The M11 fields of an FX event ({} for any other kind), or None if the
    entry is unusable (logged)."""
    if kind not in FX_KINDS:
        return {}
    try:
        if kind == CENTRAL_BANK:
            if not raw.get("currency"):
                logger.warning("Calendar: central_bank needs a currency")
                return None
            lo, hi = (float(x) for x in (raw.get("bp_range") or [0, 25])[:2])
            return {"currency": str(raw["currency"]),
                    "bp_range": (min(lo, hi), max(lo, hi))}
        if kind == FX_BASIS:
            if not raw.get("symbol"):
                logger.warning("Calendar: fx_basis needs a symbol (a cross)")
                return None
            return {"basis": float(raw["basis"])}
        if kind == RISK_OFF:
            return {"magnitude": abs(float(raw.get("magnitude", 0.01)))}
        if kind == FX_INTERVENTION and not raw.get("symbol"):
            logger.warning("Calendar: fx_intervention needs a symbol (a pair)")
            return None
    except (KeyError, TypeError, ValueError):
        logger.warning("Calendar: malformed %s event %r", kind, raw)
        return None
    return {}
def _revert_ticks(raw: dict[str, Any]) -> int:
    try:
        return max(1, int(raw.get("revert_ticks", FLASH_REVERT_TICKS)))
    except (TypeError, ValueError):
        return FLASH_REVERT_TICKS


def is_flash_series(raw: Any) -> bool:
    """True for the expansion form: {"kind": "flash", "every": N, ...}."""
    return (isinstance(raw, dict) and str(raw.get("kind", "")) == FLASH
            and raw.get("every") is not None and raw.get("tick") is None)


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return sum(ord(c) * 31 ** i for i, c in enumerate(str(value))) % (2 ** 32)


def flash_seed(raw: dict[str, Any]) -> int:
    """Seed of a flash series' RNG.

    "seed" in the week file pins it exactly (tests, rehearsals). Otherwise
    FLASH_SEED (env) combined with this venue's port, so venues sharing one
    .env still flash INDEPENDENTLY — a flash on one venue only is also a
    cross-venue mispricing. With neither, the global RNG at load time:
    seeded (reproducible) in the simulator, OS-random live, so nobody can
    replay the week file to learn when the flashes come.
    """
    if raw.get("seed") not in (None, ""):
        return _as_int(raw["seed"])
    env = getattr(config, "FLASH_SEED", "")
    if env not in (None, ""):
        return (_as_int(env) * 1_000_003 + int(getattr(config, "PORT", 0))) % (2 ** 32)
    return random.getrandbits(32)


def expand_flash_series(raw: dict[str, Any], busy_ticks: Iterable[int],
                        seed: int | None = None) -> list[CalendarEvent]:
    """Expand {"kind": "flash", "every": N, ...} into individual flashes.

    One flash per `every` ticks from `start` up to `end`, each jittered by
    up to ±`jitter`, and dropped when it lands within `avoid` ticks of a
    tick in `busy_ticks` (the week's scheduled events) or overlaps the
    previous flash. Side, size and the symbol pick are drawn here from a
    dedicated RNG, so the series is a pure function of (raw, busy, seed).
    """
    try:
        every = max(1, int(raw.get("every")))
        start = max(1, int(raw.get("start", every)))
        end = int(raw.get("end", 3000))
        jitter = max(0, int(raw.get("jitter", every // 4)))
        avoid = max(0, int(raw.get("avoid", FLASH_AVOID_TICKS)))
    except (TypeError, ValueError):
        logger.warning("Calendar: unusable flash series %r", raw)
        return []
    mag = raw.get("magnitude_range") or list(FLASH_MAGNITUDE_RANGE)
    try:
        lo, hi = sorted((float(mag[0]), float(mag[1])))
    except (TypeError, ValueError, IndexError):
        lo, hi = FLASH_MAGNITUDE_RANGE
    symbols = raw.get("symbols")
    symbols = tuple(str(x) for x in symbols) if symbols else None
    revert = _revert_ticks(raw)
    rng = random.Random(flash_seed(raw) if seed is None else seed)
    busy = sorted(int(t) for t in busy_ticks)
    out: list[CalendarEvent] = []
    last: int | None = None
    base = start
    while base <= end:
        tick = base + (rng.randint(-jitter, jitter) if jitter else 0)
        # Draw everything for this slot even if it is dropped, so moving
        # one scheduled event does not reshuffle every later flash.
        pct = rng.uniform(lo, hi) * rng.choice((-1.0, 1.0))
        pick = rng.random()
        base += every
        if tick < 1 or tick > end:
            continue
        if any(abs(tick - b) <= avoid for b in busy):
            continue
        if last is not None and tick - last <= revert + 1:
            continue
        out.append(CalendarEvent(
            kind=FLASH, tick=tick, magnitude_range=(lo, hi),
            revert_ticks=revert, preset_pct=pct, pick=pick, symbols=symbols,
        ))
        last = tick
    return out


def is_headline_series(raw: Any) -> bool:
    """True for {"kind": "headline", "every": N, ...} in an event list."""
    return (isinstance(raw, dict) and str(raw.get("kind", "")) == HEADLINE
            and raw.get("every") is not None)


def headline_seed(spec: dict[str, Any]) -> int:
    """Seed of a news tape's RNG: the spec's "seed", else HEADLINE_SEED
    salted with this venue's PORT (each venue prints its own tape — a
    cross-venue reader can trade the difference), else the global RNG at
    load time (reproducible in the seeded simulator, unknowable live)."""
    if spec.get("seed") not in (None, ""):
        return _as_int(spec["seed"])
    env = getattr(config, "HEADLINE_SEED", "")
    if env not in (None, ""):
        return (_as_int(env) * 1_000_003 + int(getattr(config, "PORT", 0))) % (2 ** 32)
    return random.getrandbits(32)


def _hl_opt(spec: dict[str, Any], key: str) -> Any:
    v = spec.get(key)
    return HEADLINE_DEFAULTS[key] if v is None else v


def _pair(raw: Any, default: Any, cast: Any) -> tuple[Any, Any]:
    try:
        lo, hi = cast(raw[0]), cast(raw[1])
    except (TypeError, ValueError, IndexError, KeyError):
        lo, hi = cast(default[0]), cast(default[1])
    return (lo, hi) if lo <= hi else (hi, lo)


def expand_headline_series(spec: dict[str, Any], busy_ticks: Iterable[int],
                           seed: int | None = None) -> list[CalendarEvent]:
    """Expand a "headlines" spec into individual HEADLINE events.

    Every draw — tone, symbol, text, wire, delay and the signed move — is
    taken from one dedicated RNG, slot by slot, even for a slot that is then
    dropped, so moving a scheduled event never reshuffles the later tape.
    """
    try:
        every = max(1, int(_hl_opt(spec, "every")))
        start = max(1, int(_hl_opt(spec, "start")))
        end = int(_hl_opt(spec, "end"))
        jitter = max(0, int(_hl_opt(spec, "jitter")))
        avoid = max(0, int(_hl_opt(spec, "avoid")))
        ramp_ticks = max(1, int(_hl_opt(spec, "ramp_ticks")))
        settle_ticks = max(0, int(_hl_opt(spec, "settle_ticks")))
        overshoot = float(_hl_opt(spec, "overshoot"))
        fidelity = min(1.0, max(0.0, float(_hl_opt(spec, "fidelity"))))
        noise_p = min(1.0, max(0.0, float(_hl_opt(spec, "neutral_noise_prob"))))
        noise_pct = abs(float(_hl_opt(spec, "neutral_noise_pct")))
    except (TypeError, ValueError):
        logger.warning("Calendar: unusable headlines spec %r", spec)
        return []
    d_lo, d_hi = _pair(_hl_opt(spec, "delay"), HEADLINE_DEFAULTS["delay"], int)
    d_lo = max(1, d_lo)
    d_hi = max(d_lo, d_hi)
    m_lo, m_hi = _pair(_hl_opt(spec, "magnitude_range"),
                       HEADLINE_DEFAULTS["magnitude_range"], float)
    universe = [str(s) for s in (spec.get("universe")
                                 or headlines_bank.DEFAULT_UNIVERSE)]
    weights = spec.get("tone_weights") or HEADLINE_DEFAULTS["tone_weights"]
    rng = random.Random(headline_seed(spec) if seed is None else seed)
    busy = sorted(int(t) for t in busy_ticks)
    out: list[CalendarEvent] = []
    last_tick: int | None = None
    last_sym: str | None = None
    base = start
    while base <= end:
        tick = base + (rng.randint(-jitter, jitter) if jitter else 0)
        tone = headlines_bank.draw_tone(rng, weights)
        pool = [s for s in universe if s != last_sym] or universe
        sym = rng.choice(pool)
        last_sym = sym          # by slot, so a dropped slot reshuffles nothing
        text = headlines_bank.headline(rng, tone, sym, universe)
        source = rng.choice(headlines_bank.SOURCES)
        delay = rng.randint(d_lo, d_hi)
        mag = rng.uniform(m_lo, m_hi)
        u = rng.random()
        coin = rng.choice((-1.0, 1.0))
        base += every
        if tone == headlines_bank.NEUTRAL:
            pct = coin * noise_pct if u < noise_p else 0.0
        else:
            sign = float(headlines_bank.TONE_SIGN[tone])
            pct = sign * mag * (1.0 if u < fidelity else -1.0)
        if tick < 1 or tick > end:
            continue
        if last_tick is not None and tick <= last_tick:
            continue
        if any(tick - avoid <= b <= tick + delay + avoid for b in busy):
            continue
        out.append(CalendarEvent(
            kind=HEADLINE, tick=tick, symbol=sym,
            magnitude_range=(m_lo, m_hi), preset_pct=pct,
            news_id=f"N{tick:05d}", headline=text, source=source, tone=tone,
            delay=delay, news_ramp=(ramp_ticks, settle_ticks, overshoot),
        ))
        last_tick = tick
    return out


# ---------------------------------------------------------------------------
# Ramps
# ---------------------------------------------------------------------------

@dataclass
class Ramp:
    """A price move being applied gradually to one symbol.

    `start_price` is the fair value when the news broke; `pct` is the total
    move. The path overshoots to `overshoot × pct` and then settles back.
    """

    symbol: str
    start_price: float
    pct: float
    ramp_ticks: int
    settle_ticks: int
    overshoot: float
    elapsed: int = 0
    label: str = ""
    # Where the path ends, as a fraction of `pct`: 1.0 for news (the move
    # sticks), 0.0 for a flash (the price walks back to start_price).
    end_fraction: float = 1.0
    kind: str = "news"

    @property
    def total_ticks(self) -> int:
        return self.ramp_ticks + self.settle_ticks

    def fraction(self, elapsed: int) -> float:
        """How much of `pct` has been applied after `elapsed` ticks."""
        if elapsed <= 0:
            return 0.0
        if elapsed >= self.total_ticks:
            return self.end_fraction
        if elapsed <= self.ramp_ticks:
            # Rising leg: 0 → overshoot.
            return self.overshoot * (elapsed / self.ramp_ticks)
        if self.settle_ticks <= 0:
            return self.end_fraction
        # Settling leg: overshoot → end_fraction (1.0 unless a flash).
        done = (elapsed - self.ramp_ticks) / self.settle_ticks
        return self.overshoot + (self.end_fraction - self.overshoot) * done

    def level(self, elapsed: int) -> float:
        """Absolute fair value after `elapsed` ticks."""
        return max(0.01, self.start_price * (1.0 + self.pct * self.fraction(elapsed)))

    def step(self) -> float:
        """Advance one tick and return the new fair value."""
        self.elapsed += 1
        return self.level(self.elapsed)

    @property
    def done(self) -> bool:
        return self.elapsed >= self.total_ticks


# ---------------------------------------------------------------------------
# The calendar engine
# ---------------------------------------------------------------------------

class MarketCalendar:
    """Holds the week's events, announces them, fires them, and runs ramps."""

    def __init__(
        self,
        events: Iterable[dict[str, Any]] | None = None,
        announce_lead: int | None = None,
        ramp_ticks: int | None = None,
        overshoot: float | None = None,
        settle_ticks: int | None = None,
        headlines: dict[str, Any] | None = None,
    ) -> None:
        self.events: list[CalendarEvent] = []
        self.ramps: list[Ramp] = []
        # Headline moves waiting for their delay: (due session tick, event).
        self._news_moves: list[tuple[int, CalendarEvent]] = []
        self.announce_lead = (config.CALENDAR_ANNOUNCE_LEAD
                              if announce_lead is None else announce_lead)
        self.ramp_ticks = (config.SHOCK_RAMP_TICKS
                           if ramp_ticks is None else ramp_ticks)
        self.overshoot = (config.SHOCK_OVERSHOOT
                          if overshoot is None else overshoot)
        self._settle_override = settle_ticks
        self.load(events or [], headlines=headlines)

    # -- setup --------------------------------------------------------

    def load(self, events: Iterable[dict[str, Any]],
             headlines: dict[str, Any] | None = None) -> None:
        """Replace the event list (called on startup and on set_week).

        `headlines` is the week file's top-level news-tape spec (None = no
        news tape, the case for every week but the finale)."""
        self.events = []
        self._news_moves = []
        series = []
        news_specs = [dict(headlines)] if isinstance(headlines, dict) else []
        for raw in events:
            if is_headline_series(raw):
                news_specs.append(raw)
                continue
            if is_flash_series(raw):
                series.append(raw)
                continue
            ev = event_from_dict(raw) if isinstance(raw, dict) else None
            if ev is not None:
                self.events.append(ev)
        if series:
            busy = [e.tick for e in self.events]
            for raw in series:
                self.events.extend(expand_flash_series(raw, busy))
        if news_specs:
            # Scheduled events only: a flash is a 3-tick blip that skips any
            # symbol a news ramp is driving (server._flash_eligible).
            busy = [e.tick for e in self.events if e.kind != FLASH]
            for spec in news_specs:
                self.events.extend(expand_headline_series(spec, busy))
        self.events.sort(key=lambda e: e.tick)

    def reset(self) -> None:
        """Forget every announcement, firing, and ramp (new session/season)."""
        for ev in self.events:
            ev.announced = False
            ev.early_announced = False
            ev.fired = False
            ev.resolved_pct = None
        self.ramps = []
        self._news_moves = []

    @property
    def settle_ticks(self) -> int:
        if self._settle_override is not None:
            return self._settle_override
        return max(1, self.ramp_ticks // 2)

    # -- queries ------------------------------------------------------

    def upcoming(self, tick: int, limit: int = 20) -> list[dict[str, Any]]:
        """Public description of events still to come."""
        return [e.public() for e in self.events
                if not e.fired and e.tick >= tick
                and not e.hidden
                and not e.unannounced][:limit]

    def all_public(self) -> list[dict[str, Any]]:
        """Public description of every announced event this week, fired or
        not. Flashes are never listed — they are visible only as they fire."""
        return [e.public() for e in self.events if not e.hidden and not e.unannounced]

    def flashes(self) -> list[CalendarEvent]:
        """This week's flash events (teacher / simulator use only)."""
        return [e for e in self.events if e.kind == FLASH]

    def headlines(self) -> list[CalendarEvent]:
        """This week's news tape, tones included (teacher / simulator only)."""
        return [e for e in self.events if e.kind == HEADLINE]

    # -- news moves ---------------------------------------------------

    def schedule_news_move(self, event: CalendarEvent, tick: int) -> None:
        """A headline just printed at session tick `tick`: its move is due
        `event.delay` ticks later. No move (pct 0) is never queued."""
        if event.preset_pct:
            self._news_moves.append((int(tick) + max(1, int(event.delay)), event))

    def due_news_moves(self, tick: int) -> list[CalendarEvent]:
        """Headline moves whose delay has run out by session tick `tick`."""
        due = [ev for t, ev in self._news_moves if t <= tick]
        if due:
            self._news_moves = [(t, ev) for t, ev in self._news_moves if t > tick]
        return due

    # -- the tick -----------------------------------------------------

    def due_announcements(self, tick: int) -> list[CalendarEvent]:
        """Events entering their announcement window this tick."""
        out = []
        for ev in self.events:
            if ev.announced or ev.fired or ev.unannounced:
                continue
            if ev.tick - self.announce_lead <= tick:
                ev.announced = True
                if not ev.hidden:
                    out.append(ev)
        return out

    def due_early_announcements(self, tick: int) -> list[CalendarEvent]:
        """Events entering the PRIORITY window — the calendar_feed upgrade.

        The priority window opens at `EARLY_LEAD_MULTIPLE ×` the normal lead,
        so a team that bought the feed is told an event is imminent while the
        rest of the class is still waiting. It is delivery speed, not private
        information: the week's schedule is public either way, and the
        direction is never announced to anybody.

        Marks `early_announced` only, so the normal wave still reaches
        everyone — including the buyers — at the usual time.
        """
        window = int(self.announce_lead * EARLY_LEAD_MULTIPLE)
        out = []
        for ev in self.events:
            if (ev.early_announced or ev.announced or ev.fired
                    or ev.unannounced):
                continue
            if ev.tick - window <= tick:
                ev.early_announced = True
                if not ev.hidden:
                    out.append(ev)
        return out

    def due_events(self, tick: int) -> list[CalendarEvent]:
        """Events whose tick has arrived."""
        out = []
        for ev in self.events:
            if not ev.fired and ev.tick <= tick:
                ev.fired = True
                ev.announced = True
                out.append(ev)
        return out

    def start_ramp(self, symbol: str, start_price: float, pct: float,
                   label: str = "", ramp_ticks: int | None = None,
                   settle_ticks: int | None = None,
                   overshoot: float | None = None) -> Ramp:
        """Begin applying a price move to one symbol over the ramp period.

        A second ramp on the same symbol replaces the first: the newest news
        supersedes it, measured from wherever the price is now. The shape
        defaults to the calendar's own; a headline passes its spec's.
        """
        self.ramps = [r for r in self.ramps if r.symbol != symbol]
        ramp = Ramp(
            symbol=symbol, start_price=max(0.01, start_price), pct=pct,
            ramp_ticks=max(1, self.ramp_ticks if ramp_ticks is None else ramp_ticks),
            settle_ticks=(self.settle_ticks if settle_ticks is None
                          else max(0, int(settle_ticks))),
            overshoot=self.overshoot if overshoot is None else overshoot,
            label=label,
        )
        self.ramps.append(ramp)
        return ramp

    def start_flash(self, symbol: str, start_price: float, pct: float,
                    revert_ticks: int, label: str = "") -> Ramp:
        """Begin a flash: the full move on the next step, then a straight
        walk back to `start_price` over `revert_ticks` ticks."""
        self.ramps = [r for r in self.ramps if r.symbol != symbol]
        ramp = Ramp(
            symbol=symbol, start_price=max(0.01, start_price), pct=pct,
            ramp_ticks=1, settle_ticks=max(1, int(revert_ticks)),
            overshoot=1.0, label=label, end_fraction=0.0, kind=FLASH,
        )
        self.ramps.append(ramp)
        return ramp

    def has_ramp(self, symbol: str) -> bool:
        """True while a news ramp or a flash is driving `symbol`."""
        return any(r.symbol == symbol for r in self.ramps)

    def step_ramps(self) -> dict[str, float]:
        """Advance every active ramp. Returns symbol → new fair value."""
        out: dict[str, float] = {}
        for ramp in list(self.ramps):
            out[ramp.symbol] = ramp.step()
            if ramp.done:
                self.ramps.remove(ramp)
        return out
