"""
exchange/market_state.py — the live market state the pricers read (M10 §10.2).

One `MarketState` holds every non-price input a model pricer needs:

    curves   currency → live ZeroCurve (plugins/curves/rates.py)     M10
    credit   CreditState: rating per issuer, spread per rating        M10
    vol      underlying → vol surface                                 M12 (empty here)
    fx       pair → rate                                              M11 (empty here)
    day      the venue day index the pricers price on (day clock)

The object is SHARED by every venue on one registry, exactly like the
registry's fundamental prices: the simulator runs N ExchangeServers on the
module-level registry, and a curve that each venue walked on its own would
price the same bond differently on every venue. `shared(registry)` returns
the registry's one MarketState (created on first use). Everything that
mutates it is idempotent per tick (`step`) or per event key (`once`), so N
venues calling the same hook take ONE step. Pricers receive it as
`params["market"]` (ArenaRegistry.set_params).

The live curve, per currency, is

    zeros = anchor + shifts + Σ ramps(t) + walk(t)        (all in bp over the anchor)

* anchor — the scenario's `curves` block (numbers taken as continuously
  compounded ZERO rates — the M10 decision, documented in INSTRUMENTS.md),
  else par yields bootstrapped from the yfinance anchors written to
  data/base_prices.json by scripts/sync_base_prices.py (USD_3M … USD_30Y,
  percent), else DEFAULT_ZEROS.
* shifts — permanent moves from finished bumps (a Fed decision stays).
* ramps — curve events in flight: linear in over `ramp_ticks`, and for a
  temporary move (treasury auction) held then reverted.
* walk — a deterministic, mean-reverting two-factor random walk (level +
  slope), the innovation drawn from random.Random("curve:<ccy>:<tick>:<seed>")
  so every process agrees, and clamped so the 10Y zero moves at most
  config.CURVE_MAX_BP_PER_TICK (2 bp) per tick from noise alone. News
  (ramps) is never clamped.

`publish()` builds the SessionEvents that announce the state (CURVE_UPDATE
here; M11/M12 publish FX_UPDATE / VOL_UPDATE through the same helper). The
caller (each venue) broadcasts them to its own clients.
"""

from __future__ import annotations

import json
import logging
import math
import os
import pathlib
import random
from dataclasses import dataclass, field
from typing import Any

import exchange.config as config
from plugins.curves.credit import CreditState
from plugins.curves.rates import TENORS, ZeroCurve, bootstrap_from_par, tenor_years
from shared.messages import SessionEvent

logger = logging.getLogger("exchange.server")

BASE = "USD"

#: The fallback USD anchor (continuously-compounded zeros, decimal) when no
#: scenario curve and no synced yfinance yields exist.
DEFAULT_ZEROS: dict[str, float] = {"3M": 0.0525, "2Y": 0.047, "5Y": 0.0445,
                                   "10Y": 0.044, "30Y": 0.046}

#: data/base_prices.json keys (percent par yields, scripts/sync_base_prices.py
#: from broker/feeds.py:CURVE_FEEDS) → curve pillar.
FEED_PILLARS: dict[str, str] = {"USD_3M": "3M", "USD_5Y": "5Y",
                                "USD_10Y": "10Y", "USD_30Y": "30Y"}


def _steepener_weight(t: float) -> float:
    """Per-bp weight of the slope factor at `t` years: −½ at 2Y → +½ at 30Y."""
    if t <= 2.0:
        return -0.5
    if t >= 30.0:
        return 0.5
    return -0.5 + (t - 2.0) / 28.0


def shift_profile(kind: str, bp: float, pillars: list[str],
                  tenor: str | None = None) -> dict[str, float]:
    """Pillar → bp shift for one curve move.

    kind: "parallel" | "steepener" | "twist" (ZeroCurve.bump's shapes) or
    "tenor" (only `tenor`'s pillar moves — a treasury auction's supply
    pressure; interpolation spreads it to its neighbours).
    """
    if kind == "tenor":
        if tenor not in pillars:
            raise ValueError(f"tenor {tenor!r} is not a curve pillar {pillars}")
        return {p: (float(bp) if p == tenor else 0.0) for p in pillars}
    flat = ZeroCurve("X", {p: 0.0 for p in pillars})
    bumped = flat.bump(kind, float(bp))           # validates kind
    return {p: bumped.zeros[p] * 1e4 for p in pillars}


@dataclass
class CurveRamp:
    """One curve move being applied gradually.

    Rises linearly to `shift_bp` over `ramp_ticks`. Permanent
    (`hold_ticks is None`): on completion it folds into MarketState.shifts.
    Temporary: held for `hold_ticks`, then falls back to zero over
    `ramp_ticks` (a treasury auction's concession that reverts).
    """

    currency: str
    shift_bp: dict[str, float]
    ramp_ticks: int = 0
    hold_ticks: int | None = None
    elapsed: int = 0
    label: str = ""

    @property
    def total_ticks(self) -> int:
        """Ticks until the ramp is finished."""
        up = max(0, int(self.ramp_ticks))
        if self.hold_ticks is None:
            return up
        return up + max(0, int(self.hold_ticks)) + up

    def fraction(self, elapsed: int | None = None) -> float:
        """How much of `shift_bp` is applied after `elapsed` ticks."""
        e = self.elapsed if elapsed is None else elapsed
        up = max(0, int(self.ramp_ticks))
        if e <= 0 and up > 0:
            return 0.0
        if up == 0 or e >= up:
            if self.hold_ticks is None:
                return 1.0
            down_start = up + max(0, int(self.hold_ticks))
            if e < down_start:
                return 1.0
            if up == 0 or e >= down_start + up:
                return 0.0
            return 1.0 - (e - down_start) / up
        return e / up

    @property
    def done(self) -> bool:
        """True once the ramp has run its course."""
        return self.elapsed >= self.total_ticks

    def to_dict(self) -> dict[str, Any]:
        """Plain-JSON form (season file)."""
        return {"currency": self.currency, "shift_bp": dict(self.shift_bp),
                "ramp_ticks": self.ramp_ticks, "hold_ticks": self.hold_ticks,
                "elapsed": self.elapsed, "label": self.label}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CurveRamp":
        """Inverse of to_dict."""
        hold = raw.get("hold_ticks")
        return cls(str(raw["currency"]),
                   {str(k): float(v) for k, v in dict(raw["shift_bp"]).items()},
                   int(raw.get("ramp_ticks", 0)),
                   None if hold is None else int(hold),
                   int(raw.get("elapsed", 0)), str(raw.get("label", "")))


@dataclass
class MarketState:
    """Curves, credit, vol and FX that the model pricers read. See the module
    docstring; M11 fills `fx`, M12 fills `vol`."""

    curves: dict[str, ZeroCurve] = field(default_factory=dict)
    credit: CreditState | None = None
    vol: dict = field(default_factory=dict)
    fx: dict = field(default_factory=dict)
    day: int = 0
    # ── curve machinery (see the module docstring) ────────────────────
    anchors: dict[str, ZeroCurve] = field(default_factory=dict)
    start_curves: dict[str, ZeroCurve] = field(default_factory=dict)
    shifts: dict[str, dict[str, float]] = field(default_factory=dict)
    walk: dict[str, dict[str, float]] = field(default_factory=dict)
    ramps: list[CurveRamp] = field(default_factory=list)
    # ── credit events ─────────────────────────────────────────────────
    defaults: dict[str, float] = field(default_factory=dict)   # symbol → recovery
    default_multiplier: float = 1.0                            # credit_cycle (M13)
    # ── securitized (M13): pool period history, deals — a
    # plugins.instruments.securitized.SecuritizedState, None until a
    # securitized week lists something.
    securitized: Any = None
    # ── credit derivatives (M21): index series, auctions, ramps — a
    # plugins.instruments.credit_integration.CreditDerivsState, None until a
    # week with credit_derivs_enabled lists a CDS.
    credit_derivs: Any = None
    # ── funding (M24): the corridor, GC, specials, squeezes, a crisis — an
    # exchange.repo.FundingState — and the CPI / breakevens — a
    # plugins.instruments.linkers.InflationState. None until a week with
    # funding_enabled configures them.
    funding: Any = None
    inflation: Any = None
    # ── hybrids (M25): call notices, suspended dividends, issuance, the
    # shared lattice — an exchange.hybrids.HybridsState, None until a week
    # with hybrids_enabled lists a convertible or a preferred.
    hybrids: Any = None
    # ── pricer cache: symbol → last instrument_mark (bond_mark output) ─
    marks: dict[str, dict[str, float]] = field(default_factory=dict)
    # Last tick step() advanced (idempotency across venues).
    tick: int | None = None
    _applied: set = field(default_factory=set, repr=False)
    # Event key → what the first venue drew (a Fed decision's bp), so every
    # venue announces the same number.
    resolved: dict = field(default_factory=dict, repr=False)

    # -- queries ----------------------------------------------------------

    @property
    def mbs_history(self) -> dict:
        """symbol → period records of each MBS pool (M13 §13.1)."""
        st = self.securitized
        return st.mbs_history if st is not None else {}

    def curve(self, currency: str = BASE) -> ZeroCurve | None:
        """The live curve for `currency`, or None."""
        return self.curves.get(currency)

    @property
    def active(self) -> bool:
        """True once any curve exists (rates have been switched on)."""
        return bool(self.curves)

    # -- set-up -----------------------------------------------------------

    def set_anchor(self, currency: str, anchor: ZeroCurve) -> None:
        """Install a currency's anchor and restart its curve from it: no
        shift, no walk, no ramps. The start-of-week curve is this anchor."""
        self.anchors[currency] = anchor
        self.shifts[currency] = {p: 0.0 for p in anchor.zeros}
        self.walk[currency] = {"level": 0.0, "slope": 0.0}
        self.ramps = [r for r in self.ramps if r.currency != currency]
        live = ZeroCurve(currency, dict(anchor.zeros), self.day)
        self.curves[currency] = live
        self.start_curves[currency] = ZeroCurve(currency, dict(anchor.zeros), self.day)

    def reset(self) -> None:
        """Forget everything (tests, a new season)."""
        self.curves.clear()
        self.credit = None
        self.vol.clear()
        self.fx.clear()
        self.day = 0
        self.anchors.clear()
        self.start_curves.clear()
        self.shifts.clear()
        self.walk.clear()
        self.ramps.clear()
        self.defaults.clear()
        self.default_multiplier = 1.0
        self.securitized = None
        self.credit_derivs = None
        self.funding = None
        self.inflation = None
        self.hybrids = None
        self.marks.clear()
        self.tick = None
        self._applied.clear()
        self.resolved.clear()

    def once(self, key: Any) -> bool:
        """True the first time `key` is seen — event idempotency across venues."""
        if key in self._applied:
            return False
        self._applied.add(key)
        return True

    # -- the tick ---------------------------------------------------------

    def step(self, tick: int) -> bool:
        """Advance every curve one tick: walk, ramps, rebuild. Idempotent per
        tick (N venues, one step). Returns True when it stepped."""
        if tick == self.tick:
            return False
        self.tick = tick
        for ccy in list(self.anchors):
            self._walk_step(ccy, tick)
        for ramp in list(self.ramps):
            ramp.elapsed += 1
            if ramp.done:
                self.ramps.remove(ramp)
                if ramp.hold_ticks is None:
                    self._fold(ramp)
        for ccy in list(self.anchors):
            self._rebuild(ccy)
        return True

    def _walk_step(self, ccy: str, tick: int) -> None:
        sigma_l = max(0.0, float(config.CURVE_WALK_BP_PER_TICK))
        sigma_s = max(0.0, float(config.CURVE_SLOPE_BP_PER_TICK))
        if sigma_l <= 0 and sigma_s <= 0:
            return
        import plugins.securities.defaults as securities
        rng = random.Random(f"curve:{ccy}:{tick}:{securities.FUNDAMENTAL_SEED}")
        zl, zs = rng.gauss(0.0, 1.0), rng.gauss(0.0, 1.0)
        w = self.walk.setdefault(ccy, {"level": 0.0, "slope": 0.0})
        kappa = min(1.0, max(0.0, float(config.CURVE_WALK_REVERSION)))
        dl = -kappa * w["level"] + sigma_l * zl
        ds = -kappa * w["slope"] + sigma_s * zs
        # Clamp the noise-driven move of the 10Y zero (bp per tick).
        cap = float(config.CURVE_MAX_BP_PER_TICK)
        d10 = dl + ds * _steepener_weight(10.0)
        if cap > 0 and abs(d10) > cap:
            scale = cap / abs(d10)
            dl, ds = dl * scale, ds * scale
        w["level"] += dl
        w["slope"] += ds

    def _fold(self, ramp: CurveRamp) -> None:
        shifts = self.shifts.setdefault(ramp.currency, {})
        for p, bp in ramp.shift_bp.items():
            shifts[p] = shifts.get(p, 0.0) + bp

    def _offsets_bp(self, ccy: str) -> dict[str, float]:
        """Pillar → total bp over the anchor right now."""
        anchor = self.anchors[ccy]
        w = self.walk.get(ccy) or {"level": 0.0, "slope": 0.0}
        shifts = self.shifts.get(ccy) or {}
        out: dict[str, float] = {}
        for p in anchor.zeros:
            t = tenor_years(p)
            out[p] = (shifts.get(p, 0.0) + w["level"]
                      + w["slope"] * _steepener_weight(t))
        for r in self.ramps:
            if r.currency != ccy:
                continue
            f = r.fraction()
            if f:
                for p, bp in r.shift_bp.items():
                    if p in out:
                        out[p] += bp * f
        return out

    def _rebuild(self, ccy: str) -> None:
        anchor = self.anchors[ccy]
        off = self._offsets_bp(ccy)
        self.curves[ccy] = ZeroCurve(
            ccy, {p: anchor.zeros[p] + off[p] / 1e4 for p in anchor.zeros},
            self.day)

    # -- news -------------------------------------------------------------

    def bump(self, currency: str, kind: str, bp: float, *, ramp_ticks: int = 0,
             hold_ticks: int | None = None, tenor: str | None = None,
             label: str = "") -> CurveRamp:
        """Start a curve move (see CurveRamp). ramp_ticks=0 with no hold
        applies it at once. Returns the ramp. Raises ValueError on an unknown
        currency, kind or tenor."""
        anchor = self.anchors.get(currency)
        if anchor is None:
            raise ValueError(f"no {currency} curve to bump")
        profile = shift_profile(kind, bp, list(anchor.zeros), tenor)
        ramp = CurveRamp(currency, profile, max(0, int(ramp_ticks)),
                         None if hold_ticks is None else max(0, int(hold_ticks)),
                         label=label)
        if ramp.done:
            if ramp.hold_ticks is None:
                self._fold(ramp)
        else:
            self.ramps.append(ramp)
        self._rebuild(currency)
        return ramp

    # -- publication ------------------------------------------------------

    def curve_payload(self, currency: str) -> dict[str, Any]:
        """CURVE_UPDATE data: {currency, day, zeros} plus the start-of-week
        curve (the dashboard draws both)."""
        c = self.curves[currency]
        start = self.start_curves.get(currency)
        return {"currency": currency, "day": int(self.day),
                "zeros": {p: round(z, 8) for p, z in c.zeros.items()},
                "start": ({p: round(z, 8) for p, z in start.zeros.items()}
                          if start else {})}

    def publish(self, event: str = "CURVE_UPDATE", currency: str | None = None,
                data: dict[str, Any] | None = None, message: str | None = None,
                reason: str = "tick", tick: int | None = None
                ) -> list[SessionEvent]:
        """SessionEvents announcing the state, for the caller to broadcast.

        event="CURVE_UPDATE": one per currency (or just `currency`), data =
        curve_payload + reason/tick. Any other event (M11 FX_UPDATE, M12
        VOL_UPDATE, …) wraps `data` as-is with `message`.
        """
        if event != "CURVE_UPDATE":
            return [SessionEvent(event=event, message=message or event,
                                 data=dict(data or {}))]
        out = []
        for ccy in ([currency] if currency else list(self.curves)):
            if ccy not in self.curves:
                continue
            payload = self.curve_payload(ccy)
            payload["reason"] = reason
            if tick is not None:
                payload["tick"] = int(tick)
            if data:
                payload.update(data)
            z = payload["zeros"]
            text = message or (f"{ccy} curve: " + "  ".join(
                f"{p} {z[p] * 100:.2f}%" for p in z))
            out.append(SessionEvent(event="CURVE_UPDATE", message=text,
                                    data=payload))
        return out

    # -- persistence ------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Season-file form (curves are rebuilt from anchor + offsets)."""
        out = {
            "anchors": {c: a.to_dict() for c, a in self.anchors.items()},
            "start": {c: a.to_dict() for c, a in self.start_curves.items()},
            "shifts": {c: dict(s) for c, s in self.shifts.items()},
            "walk": {c: dict(w) for c, w in self.walk.items()},
            "ramps": [r.to_dict() for r in self.ramps],
            "credit": self.credit.to_dict() if self.credit else None,
            "defaults": dict(self.defaults),
            "default_multiplier": self.default_multiplier,
            "day": int(self.day),
        }
        if self.securitized is not None:                     # M13 only
            out["securitized"] = self.securitized.to_dict()
        if self.credit_derivs is not None:                   # M21 only
            out["credit_derivs"] = self.credit_derivs.to_dict()
        if self.funding is not None:                         # M24 only
            out["funding"] = self.funding.to_dict()
        if self.inflation is not None:                       # M24 only
            out["inflation"] = self.inflation.to_dict()
        if self.hybrids is not None:                         # M25 only
            out["hybrids"] = self.hybrids.to_dict()
        return out

    def restore(self, raw: Any) -> bool:
        """Load a to_dict() block in place. False (and unchanged) if unusable."""
        if not isinstance(raw, dict) or not raw.get("anchors"):
            return False
        try:
            anchors = {c: ZeroCurve.from_dict(a) for c, a in raw["anchors"].items()}
            start = {c: ZeroCurve.from_dict(a)
                     for c, a in (raw.get("start") or {}).items()}
            ramps = [CurveRamp.from_dict(r) for r in raw.get("ramps") or []]
            credit = (CreditState.from_dict(raw["credit"])
                      if raw.get("credit") else None)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("Season file: market state unreadable (%s)", exc)
            return False
        self.anchors = anchors
        self.start_curves = start or {c: ZeroCurve(c, dict(a.zeros))
                                      for c, a in anchors.items()}
        self.shifts = {c: {str(p): float(v) for p, v in s.items()}
                       for c, s in (raw.get("shifts") or {}).items()}
        self.walk = {c: {"level": float(w.get("level", 0.0)),
                         "slope": float(w.get("slope", 0.0))}
                     for c, w in (raw.get("walk") or {}).items()}
        self.ramps = ramps
        self.credit = credit
        self.defaults = {str(k): float(v)
                         for k, v in (raw.get("defaults") or {}).items()}
        self.default_multiplier = float(raw.get("default_multiplier", 1.0))
        self.day = int(raw.get("day", 0))
        if raw.get("securitized"):                           # M13
            try:
                from plugins.instruments.securitized import SecuritizedState
                self.securitized = SecuritizedState.from_dict(raw["securitized"])
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Season file: securitized state unreadable (%s)", exc)
        if raw.get("credit_derivs"):                         # M21
            try:
                from plugins.instruments.credit_integration import CreditDerivsState
                self.credit_derivs = CreditDerivsState.from_dict(raw["credit_derivs"])
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Season file: credit derivatives state unreadable (%s)", exc)
        if raw.get("funding"):                               # M24
            try:
                from exchange.repo import FundingState
                self.funding = FundingState.from_dict(raw["funding"])
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Season file: funding state unreadable (%s)", exc)
        if raw.get("inflation"):                             # M24
            try:
                from plugins.instruments.linkers import InflationState
                self.inflation = InflationState.from_dict(raw["inflation"])
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Season file: inflation state unreadable (%s)", exc)
        if raw.get("hybrids"):                               # M25
            try:
                from exchange.hybrids import HybridsState
                self.hybrids = HybridsState.from_dict(raw["hybrids"])
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Season file: hybrids state unreadable (%s)", exc)
        for ccy in self.anchors:
            self._rebuild(ccy)
        return True


# ---------------------------------------------------------------------------
# One per registry
# ---------------------------------------------------------------------------

def shared(registry: Any) -> MarketState:
    """The registry's MarketState (created on first use)."""
    ms = getattr(registry, "market_state", None)
    if not isinstance(ms, MarketState):
        ms = MarketState()
        registry.market_state = ms
    return ms


# ---------------------------------------------------------------------------
# Anchors
# ---------------------------------------------------------------------------

def _base_prices() -> dict[str, Any]:
    path = os.environ.get(
        "BASE_PRICES_PATH",
        str(pathlib.Path(__file__).resolve().parent.parent / "data" / "base_prices.json"))
    try:
        with open(path) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def feed_anchor(currency: str = BASE) -> ZeroCurve | None:
    """USD curve bootstrapped from synced yfinance par yields, or None.

    scripts/sync_base_prices.py writes the broker's curve feeds (^IRX, ^FVX,
    ^TNX, ^TYX — broker/feeds.py:CURVE_FEEDS) to data/base_prices.json as
    USD_3M … USD_30Y in percent. The 2Y pillar is synthetic (§10.2).
    """
    if currency != BASE:
        return None
    raw = _base_prices()
    par = {}
    for key, pillar in FEED_PILLARS.items():
        v = raw.get(key)
        if isinstance(v, (int, float)) and math.isfinite(v) and 0 < v < 50:
            par[pillar] = float(v)
    if not {"3M", "5Y"} <= set(par):
        return None
    try:
        return bootstrap_from_par(par, currency=currency, percent=True)
    except ValueError as exc:
        logger.warning("Curve feeds unusable (%s) — default curve", exc)
        return None


def scenario_anchor(scenario: Any, currency: str = BASE) -> ZeroCurve | None:
    """The scenario's `curves[currency]` block as a zero curve, or None.

    The numbers are taken as continuously compounded ZERO rates (decimal) —
    the M10 decision; the handbook's §10.2 bootstrap applies only to market
    par yields. Raises ValueError on an unusable block.
    """
    block = (getattr(scenario, "curves", None) or {}).get(currency)
    if not block:
        return None
    if not isinstance(block, dict):
        raise ValueError(f"curves[{currency!r}] must be an object of tenor → rate")
    zeros = {str(k): float(v) for k, v in block.items()}
    for k, v in zeros.items():
        if not -0.05 < v < 0.5:
            raise ValueError(f"curves[{currency!r}][{k!r}] = {v} is not a decimal rate")
    return ZeroCurve(currency, zeros)


def anchor_for(scenario: Any, currency: str = BASE) -> ZeroCurve:
    """Scenario curve > synced feed yields > DEFAULT_ZEROS (USD only)."""
    curve = scenario_anchor(scenario, currency)
    if curve is None:
        curve = feed_anchor(currency)
    if curve is None:
        curve = ZeroCurve(currency, dict(DEFAULT_ZEROS))
    missing = [p for p in TENORS if p not in curve.zeros]
    if missing:
        logger.info("%s curve has no %s pillar(s) — flat extrapolation",
                    currency, ", ".join(missing))
    return curve
