"""Credit default swaps on the venue (M21): specs, the scenario block, the
shared state, the model pricers and the class cash hooks.

docs/MULTI_ASSET_IMPLEMENTATION.md §21.2–§21.7. The pure math is
plugins/instruments/cds.py; the issuer map is plugins/curves/credit.py
(``CreditState.issuers``); the engine glue (listing, coupons, events, the
auction, margin and the CS01 limit) is exchange/credit_derivs.py.

Conventions (INSTRUMENTS.md CDS / CDX_ARENA)
--------------------------------------------
* Quote: the par SPREAD in bp (single names tick 0.5, a 500 bp-coupon name
  1.0, the index 0.25). A BUY is buying protection: the buyer pays the
  spread, as M12's swap buyer pays fixed.
* Lot 1 contract = notional N (``params["notional"]``, 100,000). The spec's
  ``multiplier`` is the contract's CS01 at listing (N × RPV01 / 1e4, ~$42 per
  bp), so the venue's generic notional-based views (realized / unrealized
  P&L, firm gross) read a first-order dollar figure; cash and net worth go
  through the exact hooks below.
* Cash on a fill: the buyer pays ``qty × N × factor × (U(s) − AI)`` — the
  clean upfront, net of the accrued premium the seller hands over
  (:func:`fill_cash`, sign as M10's bond hook: positive = the buyer pays).
  A held contract is worth the same at its mark (:func:`position_value`),
  so buying at the mark is net-worth neutral and a coupon date is too.
* The mark is the model spread (blend weight 0): single names at
  ``CreditState.cds_spread_bp(issuer)``; the index at its intrinsic spread.
* Day fields in the scenario block are RELATIVE to the listing day (as M10's
  bond fields): ``first_coupon_day: 6`` = six days after the block starts.

The live MarketState is ``params["market"]`` inside a pricer; outside one
(fills, valuation) it is the global registry's (``plugins.arena.market_state``).
With ``credit_derivs_enabled`` off nothing here is ever called.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any, Callable

import plugins.instruments.cds as cds
from plugins.curves.credit import DEFAULT_ISSUERS, RATINGS
from plugins.instruments.spec import InstrumentSpec

logger = logging.getLogger(__name__)

GATE = "credit_derivs_enabled"
NOTIONAL = cds.NOTIONAL
INDEX_ROOT = "CDX_ARENA"
TICK_ORDER = 4            # after bonds (1), ZN (2), securitized (3)
IG_TICK = 0.5
HY_TICK = 1.0
INDEX_TICK = 0.25
SOVEREIGN_TICK = 1.0
CLASSES = ("cds", "cds_index")

#: Sovereign names (only with world_enabled and the "emerging" preset).
SOVEREIGNS: dict[str, dict[str, Any]] = {
    "BRAZIL": {"currency": "BRL", "spread_bp": 180.0, "recovery": 0.25},
}
COLORS: dict[str, str] = {
    "CDS_CORP_A_5Y": "#bbf7d0", "CDS_CORP_B_5Y": "#86efac",
    "CDS_CORP_C_5Y": "#fde68a", "CDS_CORP_D_5Y": "#fdba74",
    "CDS_BRAZIL_5Y": "#fca5a5",
}

# ---------------------------------------------------------------------------
# The scenario block (§21.13, §S)
# ---------------------------------------------------------------------------

BLOCK_KEYS: frozenset[str] = frozenset({
    "first_coupon_day", "premium_period_days", "auction", "basis_halflife_days",
    "index", "sovereigns", "cs01_includes_bonds", "sovereign_beta_bp_per_pct",
    "recovery", "names"})
INDEX_KEYS: frozenset[str] = frozenset({
    "constituents", "min_rating", "roll_extend_days", "roll_days", "coupon_bp"})
SOVEREIGN_KEYS: frozenset[str] = frozenset({"spread_bp", "recovery", "currency"})
AUCTION_MODES: frozenset[str] = frozenset({"fixed", "bond_vwap"})


def default_block() -> dict[str, Any]:
    """The block with every default filled in."""
    return {"first_coupon_day": None, "premium_period_days": cds.PERIOD_DAYS,
            "auction": "fixed", "basis_halflife_days": 3.0, "recovery": 0.40,
            "cs01_includes_bonds": False, "sovereign_beta_bp_per_pct": 10.0,
            "names": list(DEFAULT_ISSUERS),
            "index": {"constituents": list(DEFAULT_ISSUERS), "min_rating": "BB",
                      "roll_extend_days": cds.PERIOD_DAYS, "roll_days": None,
                      "coupon_bp": cds.IG_COUPON_BP},
            "sovereigns": {}}


def _num(raw: Any, here: str, lo: float | None = None, integer: bool = False) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{here} must be a number")
    if lo is not None and raw < lo:
        raise ValueError(f"{here} must be >= {lo:g}")
    if integer and int(raw) != raw:
        raise ValueError(f"{here} must be a whole number")
    return float(raw)


def validate_block(raw: Any, where: str = "credit_derivs") -> dict[str, Any]:
    """Validate a scenario ``credit_derivs`` block; return it normalised
    (defaults filled). Raises ValueError naming the offending key."""
    out = default_block()
    if raw is None:
        return out
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: credit_derivs must be an object")
    unknown = sorted(set(raw) - BLOCK_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown credit_derivs key(s) {unknown} — "
                         f"allowed: {', '.join(sorted(BLOCK_KEYS))}")
    here = f"{where}: credit_derivs"
    if raw.get("first_coupon_day") is not None:
        out["first_coupon_day"] = int(_num(raw["first_coupon_day"],
                                           f"{here}.first_coupon_day", 1, True))
    if "premium_period_days" in raw:
        out["premium_period_days"] = int(_num(raw["premium_period_days"],
                                              f"{here}.premium_period_days", 1, True))
    if "auction" in raw:
        if raw["auction"] not in AUCTION_MODES:
            raise ValueError(f"{here}.auction must be one of {sorted(AUCTION_MODES)}")
        out["auction"] = raw["auction"]
    if "basis_halflife_days" in raw:
        hl = _num(raw["basis_halflife_days"], f"{here}.basis_halflife_days", 0)
        if hl <= 0:
            raise ValueError(f"{here}.basis_halflife_days must be > 0")
        out["basis_halflife_days"] = hl
    if "recovery" in raw:
        r = _num(raw["recovery"], f"{here}.recovery", 0)
        if not r < 1:
            raise ValueError(f"{here}.recovery must be in [0, 1)")
        out["recovery"] = r
    if "cs01_includes_bonds" in raw:
        if not isinstance(raw["cs01_includes_bonds"], bool):
            raise ValueError(f"{here}.cs01_includes_bonds must be true/false")
        out["cs01_includes_bonds"] = raw["cs01_includes_bonds"]
    if "sovereign_beta_bp_per_pct" in raw:
        out["sovereign_beta_bp_per_pct"] = _num(raw["sovereign_beta_bp_per_pct"],
                                                f"{here}.sovereign_beta_bp_per_pct", 0)
    if "names" in raw:
        names = raw["names"]
        if not isinstance(names, list) or any(n not in DEFAULT_ISSUERS for n in names):
            raise ValueError(f"{here}.names must list issuers from {sorted(DEFAULT_ISSUERS)}")
        out["names"] = list(names)
    if "index" in raw:
        idx = raw["index"]
        if not isinstance(idx, dict):
            raise ValueError(f"{here}.index must be an object")
        bad = sorted(set(idx) - INDEX_KEYS)
        if bad:
            raise ValueError(f"{here}.index: unknown key(s) {bad} — allowed: "
                             f"{', '.join(sorted(INDEX_KEYS))}")
        oi = out["index"]
        if "constituents" in idx:
            cons = idx["constituents"]
            if (not isinstance(cons, list) or not cons
                    or any(c not in DEFAULT_ISSUERS for c in cons)
                    or len(set(cons)) != len(cons)):
                raise ValueError(f"{here}.index.constituents must be distinct issuers "
                                 f"from {sorted(DEFAULT_ISSUERS)}")
            oi["constituents"] = list(cons)
        if "min_rating" in idx:
            if idx["min_rating"] not in RATINGS:
                raise ValueError(f"{here}.index.min_rating must be one of {RATINGS}")
            oi["min_rating"] = idx["min_rating"]
        if "roll_extend_days" in idx:
            oi["roll_extend_days"] = int(_num(idx["roll_extend_days"],
                                              f"{here}.index.roll_extend_days", 1, True))
        if idx.get("roll_days") is not None:
            oi["roll_days"] = int(_num(idx["roll_days"], f"{here}.index.roll_days", 1, True))
        if "coupon_bp" in idx:
            c = _num(idx["coupon_bp"], f"{here}.index.coupon_bp", 0)
            if c <= 0:
                raise ValueError(f"{here}.index.coupon_bp must be > 0")
            oi["coupon_bp"] = c
    if "sovereigns" in raw:
        sov = raw["sovereigns"]
        if not isinstance(sov, dict):
            raise ValueError(f"{here}.sovereigns must be an object")
        for name, body in sov.items():
            if name not in SOVEREIGNS:
                raise ValueError(f"{here}.sovereigns: unknown sovereign {name!r} "
                                 f"(known: {sorted(SOVEREIGNS)})")
            body = body or {}
            if not isinstance(body, dict) or set(body) - SOVEREIGN_KEYS:
                raise ValueError(f"{here}.sovereigns.{name}: allowed keys "
                                 f"{sorted(SOVEREIGN_KEYS)}")
            entry = dict(SOVEREIGNS[name])
            if "spread_bp" in body:
                entry["spread_bp"] = _num(body["spread_bp"],
                                          f"{here}.sovereigns.{name}.spread_bp", 0)
            if "recovery" in body:
                r = _num(body["recovery"], f"{here}.sovereigns.{name}.recovery", 0)
                if not r < 1:
                    raise ValueError(f"{here}.sovereigns.{name}.recovery must be in [0, 1)")
                entry["recovery"] = r
            out["sovereigns"][name] = entry
    return out


# ---------------------------------------------------------------------------
# Symbols and specs
# ---------------------------------------------------------------------------

def single_name_symbol(issuer: str) -> str:
    """``CDS_<issuer>_5Y``."""
    return f"CDS_{issuer}_5Y"


def index_symbol(series: int, root: str = INDEX_ROOT) -> str:
    """``CDX_ARENA_S<series>_5Y``."""
    return f"{root}_S{int(series)}_5Y"


def is_cds(spec: InstrumentSpec | None) -> bool:
    """True for a single-name CDS spec."""
    return spec is not None and spec.asset_class == "cds"


def is_index(spec: InstrumentSpec | None) -> bool:
    """True for a CDS index spec."""
    return spec is not None and spec.asset_class == "cds_index"


def handles(spec: InstrumentSpec | None) -> bool:
    """True for anything this module prices."""
    return spec is not None and spec.asset_class in CLASSES


def cds_spec(symbol: str, issuer: str, *, coupon_bp: float, recovery: float,
             start_day: int, maturity_day: int, first_coupon_day: int,
             period_days: int = cds.PERIOD_DAYS, notional: float = NOTIONAL,
             tick_size: float = IG_TICK, multiplier: float = 42.0,
             currency: str = "USD", sovereign: bool = False,
             name: str | None = None) -> InstrumentSpec:
    """A single-name CDS (absolute day indices). Validated on registration."""
    params: dict[str, Any] = {
        "issuer": issuer, "coupon_bp": float(coupon_bp), "recovery": float(recovery),
        "maturity_day": int(maturity_day), "first_coupon_day": int(first_coupon_day),
        "premium_period_days": int(period_days), "start_day": int(start_day),
        "notional": float(notional), "no_grant": True}
    if sovereign:
        params["sovereign"] = True
    return InstrumentSpec(
        symbol, name or f"{issuer} 5Y CDS ({coupon_bp:g} bp coupon)", "cds",
        currency=currency, multiplier=round(float(multiplier), 6),
        tick_size=tick_size, lot_size=1, settlement="cash_t0",
        margin_model="cds_lite", params=params)


def index_spec(series: int, constituents: list[str], *, coupon_bp: float,
               recovery: float, start_day: int, maturity_day: int,
               first_coupon_day: int, period_days: int = cds.PERIOD_DAYS,
               notional: float = NOTIONAL, multiplier: float = 42.0,
               root: str = INDEX_ROOT) -> InstrumentSpec:
    """A CDS index series (equal weights over ``constituents``)."""
    w = 1.0 / len(constituents)
    params: dict[str, Any] = {
        "coupon_bp": float(coupon_bp), "recovery": float(recovery),
        "maturity_day": int(maturity_day), "first_coupon_day": int(first_coupon_day),
        "premium_period_days": int(period_days), "start_day": int(start_day),
        "notional": float(notional), "no_grant": True,
        "constituents": list(constituents),
        "weights": {c: w for c in constituents}, "factor": 1.0,
        "series": int(series), "root": root}
    return InstrumentSpec(
        index_symbol(series, root), f"{root} series {series} 5Y index", "cds_index",
        currency="USD", multiplier=round(float(multiplier), 6), tick_size=INDEX_TICK,
        lot_size=1, settlement="cash_t0", margin_model="cds_lite", params=params)


def color(symbol: str) -> str:
    """Dashboard colour."""
    if symbol.startswith(INDEX_ROOT):
        return "#c4b5fd"
    return COLORS.get(symbol, "#fde68a")


# ---------------------------------------------------------------------------
# Shared state (one per MarketState)
# ---------------------------------------------------------------------------

@dataclass
class CreditDerivsState:
    """Everything the CDS engine shares across venues on one registry.

    Attributes:
        cfg: the week's normalised ``credit_derivs`` block.
        index: index symbol → {series, root, factor, weights, live, pending,
            settled, on_the_run}. ``pending`` holds a constituent between its
            credit event and its auction (weight, event recovery, accrued).
        series: index root → the on-the-run series number.
        rolls: the roll history ({tick, index, old, new, constituents}).
        auctions: issuer → {event_tick, auction_tick, recovery, mode, bond,
            symbols, window [[px, qty]…], final_price, ai {sym: AI}}.
        ramps: active spread_widening ramps.
    """

    cfg: dict[str, Any] = field(default_factory=default_block)
    index: dict[str, dict[str, Any]] = field(default_factory=dict)
    series: dict[str, int] = field(default_factory=dict)
    rolls: list[dict[str, Any]] = field(default_factory=list)
    auctions: dict[str, dict[str, Any]] = field(default_factory=dict)
    ramps: list[dict[str, Any]] = field(default_factory=list)
    last_ramp_tick: int | None = None
    decayed_day: int | None = None
    # Not persisted: warm starts and the per-tick pricing cache.
    _guess: dict = field(default_factory=dict, repr=False, compare=False)
    _cache: dict = field(default_factory=dict, repr=False, compare=False)
    _cache_key: Any = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        """Season-file form."""
        return {"cfg": self.cfg, "index": self.index, "series": self.series,
                "rolls": self.rolls, "auctions": self.auctions, "ramps": self.ramps,
                "last_ramp_tick": self.last_ramp_tick, "decayed_day": self.decayed_day}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CreditDerivsState":
        """Inverse of :meth:`to_dict`."""
        import copy
        raw = copy.deepcopy(dict(raw))
        cfg = default_block()
        cfg.update(raw.get("cfg") or {})
        return cls(cfg=cfg, index=dict(raw.get("index") or {}),
                   series={str(k): int(v) for k, v in (raw.get("series") or {}).items()},
                   rolls=list(raw.get("rolls") or []),
                   auctions=dict(raw.get("auctions") or {}),
                   ramps=list(raw.get("ramps") or []),
                   last_ramp_tick=raw.get("last_ramp_tick"),
                   decayed_day=raw.get("decayed_day"))


def state_of(ms: Any) -> CreditDerivsState:
    """The MarketState's CreditDerivsState (created on first use)."""
    st = getattr(ms, "credit_derivs", None)
    if not isinstance(st, CreditDerivsState):
        st = CreditDerivsState()
        ms.credit_derivs = st
    return st


def _market() -> Any:
    from plugins import arena
    return getattr(arena, "market_state", None)


def _registry() -> Any:
    from plugins import arena
    return arena


# ---------------------------------------------------------------------------
# Pricing on the live market state
# ---------------------------------------------------------------------------

def _p(spec: InstrumentSpec) -> tuple[int, int, int, int, float, float, float]:
    p = spec.params
    return (int(p["start_day"]), int(p["maturity_day"]), int(p["first_coupon_day"]),
            int(p.get("premium_period_days", cds.PERIOD_DAYS)),
            float(p["coupon_bp"]), float(p["recovery"]),
            float(p.get("notional", NOTIONAL)))


def _cached(ms: Any) -> dict:
    """The per-tick cache (cleared whenever the curve or the day moves)."""
    st = state_of(ms)
    curve = (getattr(ms, "curves", None) or {}).get("USD")
    key = (id(curve), getattr(ms, "tick", None), int(getattr(ms, "day", 0)))
    if st._cache_key != key:
        st._cache = {}
        st._cache_key = key
    return st._cache


def grid_of(spec: InstrumentSpec, ms: Any, day: int | None = None) -> cds.Grid | None:
    """The contract's remaining-period grid today (None without a curve or
    once matured)."""
    start, mat, first, period, *_ = _p(spec)
    day = int(ms.day if day is None else day)
    curve = (getattr(ms, "curves", None) or {}).get(spec.currency) or \
        (getattr(ms, "curves", None) or {}).get("USD")
    if curve is None or day >= mat:
        return None
    cache = _cached(ms)
    key = ("grid", spec.currency, day, mat, first, period)
    g = cache.get(key)
    if g is None:
        g = cds.contract_grid(curve, day, mat, first, period)
        cache[key] = g
    return g


def contract_accrued(spec: InstrumentSpec, day: int) -> float:
    """AI per unit notional on ``day``: C / 1e4 × days since the last premium
    date (or the listing) / 252."""
    start, mat, first, period, coupon, *_ = _p(spec)
    if day >= mat:
        return 0.0
    return cds.accrued(coupon, day, cds.last_coupon_day(day, start, mat, first, period))


def _calibrated(ms: Any, grid: cds.Grid, spread_bp: float, recovery: float,
                tag: Any) -> tuple[float, float, float]:
    """(λ, RPV01, PROT) for ``spread_bp`` on ``grid`` — cached per tick,
    warm-started from the last λ under the same ``tag``."""
    cache = _cached(ms)
    key = ("cal", id(grid), round(float(spread_bp), 10), recovery)
    hit = cache.get(key)
    if hit is not None:
        return hit
    st = state_of(ms)
    lam = cds.calibrate_hazard(max(float(spread_bp), 1e-9), grid, recovery,
                               st._guess.get(tag))
    st._guess[tag] = lam
    rp, pr = cds.legs(lam, grid, recovery)
    cache[key] = (lam, rp, pr)
    return lam, rp, pr


def index_record(spec: InstrumentSpec, ms: Any) -> dict[str, Any]:
    """The live index record (factor, live names, pending defaults), created
    from the spec on first use."""
    st = state_of(ms)
    rec = st.index.get(spec.symbol)
    if rec is None:
        p = spec.params
        rec = {"series": int(p.get("series", 1)), "root": p.get("root", INDEX_ROOT),
               "factor": float(p.get("factor", 1.0)),
               "weights": dict(p.get("weights") or {}),
               "live": list(p.get("constituents") or []),
               "pending": {}, "settled": [], "on_the_run": True}
        st.index[spec.symbol] = rec
    return rec


def single_analytics(spec: InstrumentSpec, ms: Any) -> dict[str, float] | None:
    """The §21.3 instrument_mark of a single-name CDS on the live state:
    {par_spread_bp, upfront_pts, upfront, rpv01, cs01, hazard, survival_5y,
    recovery, accrued, basis_bp, rating, factor, coupon_bp, day}, or None
    without a curve. A defaulted issuer marks at jump-to-default."""
    credit = getattr(ms, "credit", None)
    if credit is None:
        return None
    issuer = str(spec.params["issuer"])
    iss = credit.issuers.get(issuer)
    if iss is None:
        return None
    start, mat, first, period, coupon, recovery, notional = _p(spec)
    day = int(ms.day)
    rating = credit.issuer_rating(issuer)
    rating_idx = float(RATINGS.index(rating)) if rating in RATINGS else -1.0
    if iss.defaulted:
        auc = state_of(ms).auctions.get(issuer) or {}
        rr = float(iss.realised_recovery if iss.realised_recovery is not None else recovery)
        ai = float((auc.get("ai") or {}).get(spec.symbol, contract_accrued(spec, day)))
        prev = (getattr(ms, "marks", {}) or {}).get(spec.symbol) or {}
        return {"par_spread_bp": float(prev.get("par_spread_bp", 0.0)),
                "upfront": 1.0 - rr, "upfront_pts": 100.0 * (1.0 - rr),
                "rpv01": 0.0, "cs01": 0.0, "hazard": 0.0, "survival_5y": 0.0,
                "recovery": rr, "accrued": 100.0 * ai, "accrued_unit": ai,
                "basis_bp": 0.0, "rating": rating_idx, "factor": 1.0,
                "coupon_bp": coupon, "day": float(day), "defaulted": 1.0}
    grid = grid_of(spec, ms, day)
    if grid is None:
        return None
    s = credit.cds_spread_bp(issuer)
    lam, rp, pr = _calibrated(ms, grid, s, iss.recovery, ("name", issuer, mat))
    u = (s - coupon) / 1e4 * rp
    ai = contract_accrued(spec, day)
    return {"par_spread_bp": s, "upfront": u, "upfront_pts": 100.0 * u,
            "rpv01": rp, "cs01": cds.cs01(rp, notional), "hazard": lam,
            "survival_5y": math.exp(-lam * 5.0), "recovery": iss.recovery,
            "accrued": 100.0 * ai, "accrued_unit": ai,
            "basis_bp": credit.basis_bp(issuer), "rating": rating_idx,
            "factor": 1.0, "coupon_bp": coupon, "day": float(day)}


def index_analytics(spec: InstrumentSpec, ms: Any) -> dict[str, float] | None:
    """The index mark: intrinsic spread and upfront over the live
    constituents (each at its own flat hazard on the index's schedule), the
    flat-curve conversion at that spread, factor and CS01."""
    credit = getattr(ms, "credit", None)
    if credit is None:
        return None
    start, mat, first, period, coupon, recovery, notional = _p(spec)
    day = int(ms.day)
    grid = grid_of(spec, ms, day)
    if grid is None:
        return None
    rec = index_record(spec, ms)
    rows = []
    for name in rec["live"]:
        iss = credit.issuers.get(name)
        if iss is None or iss.defaulted:
            continue
        s = credit.cds_spread_bp(name)
        lam, rp, _ = _calibrated(ms, grid, s, iss.recovery, ("name", name, mat))
        rows.append((float(rec["weights"].get(name, 0.0)), s, rp,
                     (s - coupon) / 1e4 * rp))
    if not rows:
        return None
    s_int, u_int, rp_mean = cds.index_intrinsic(rows)
    lam, rp, _ = _calibrated(ms, grid, s_int, recovery, ("index", spec.symbol))
    u_flat = (s_int - coupon) / 1e4 * rp
    factor = float(rec["factor"])
    ai = contract_accrued(spec, day)
    return {"par_spread_bp": s_int, "intrinsic_bp": s_int,
            "intrinsic_upfront": u_int, "upfront": u_flat,
            "upfront_pts": 100.0 * u_flat, "rpv01": rp,
            "cs01": cds.cs01(rp, notional) * factor, "hazard": lam,
            "survival_5y": math.exp(-lam * 5.0), "recovery": recovery,
            "accrued": 100.0 * ai, "accrued_unit": ai, "basis_bp": 0.0,
            "rating": -1.0, "factor": factor, "coupon_bp": coupon,
            "day": float(day), "n_live": float(len(rows)),
            "series": float(rec["series"]),
            "pending": float(sum(v["weight"] for v in rec["pending"].values()))}


def analytics(spec: InstrumentSpec, ms: Any) -> dict[str, float] | None:
    """instrument_mark analytics for any CDS spec."""
    return index_analytics(spec, ms) if is_index(spec) else single_analytics(spec, ms)


def upfront_at(spec: InstrumentSpec, spread_bp: float, ms: Any = None) -> float:
    """Clean upfront per unit notional at a quoted ``spread_bp`` today — the
    contract's own schedule; the index by its flat-curve conversion."""
    ms = ms if ms is not None else _market()
    if ms is None:
        return 0.0
    grid = grid_of(spec, ms)
    if grid is None:
        return 0.0
    start, mat, first, period, coupon, recovery, notional = _p(spec)
    if is_cds(spec):
        credit = getattr(ms, "credit", None)
        iss = credit.issuers.get(str(spec.params["issuer"])) if credit else None
        recovery = iss.recovery if iss is not None else recovery
    _, rp, _ = _calibrated(ms, grid, max(0.0, float(spread_bp)), recovery,
                           ("quote", spec.symbol))
    return (float(spread_bp) - coupon) / 1e4 * rp


def value_per_unit(spec: InstrumentSpec, spread_bp: float, ms: Any = None) -> float:
    """Value of ONE contract per unit notional to the protection buyer at a
    quoted spread: factor × (U(s) − AI) plus any pending default claim
    (w × ((1 − R_event) − AI_event)); a defaulted single name is worth its
    jump-to-default ((1 − R) − AI at the event) until the auction."""
    ms = ms if ms is not None else _market()
    if ms is None:
        return 0.0
    day = int(getattr(ms, "day", 0))
    credit = getattr(ms, "credit", None)
    if is_cds(spec):
        iss = credit.issuers.get(str(spec.params["issuer"])) if credit else None
        if iss is not None and iss.defaulted:
            auc = state_of(ms).auctions.get(iss.id) or {}
            rr = iss.realised_recovery if iss.realised_recovery is not None else iss.recovery
            ai = float((auc.get("ai") or {}).get(spec.symbol, contract_accrued(spec, day)))
            return (1.0 - float(rr)) - ai
        return upfront_at(spec, spread_bp, ms) - contract_accrued(spec, day)
    rec = index_record(spec, ms)
    pending = sum(float(v["weight"]) * ((1.0 - float(v["recovery"])) - float(v["ai"]))
                  for v in rec["pending"].values())
    if rec["factor"] <= 0:
        return pending
    return float(rec["factor"]) * (upfront_at(spec, spread_bp, ms)
                                   - contract_accrued(spec, day)) + pending


def issuer_unit(ms: Any, issuer: str) -> dict[str, float] | None:
    """Per-unit risk numbers of one issuer for margin and capital:
    {spread_bp, recovery, upfront (at its standard coupon), rpv01} — from its
    listed single-name mark, else priced on a standard 5Y quarterly grid
    from today. None for an unknown or defaulted issuer, or without a curve."""
    credit = getattr(ms, "credit", None)
    iss = credit.issuers.get(issuer) if credit is not None else None
    if iss is None or iss.defaulted:
        return None
    mark = (getattr(ms, "marks", None) or {}).get(single_name_symbol(issuer))
    if mark and not mark.get("defaulted") and mark.get("rpv01"):
        return {"spread_bp": float(mark["par_spread_bp"]), "recovery": float(mark["recovery"]),
                "upfront": float(mark["upfront"]), "rpv01": float(mark["rpv01"])}
    curve = (getattr(ms, "curves", None) or {}).get("USD")
    if curve is None:
        return None
    cache = _cached(ms)
    key = ("unit", issuer)
    if key in cache:
        return cache[key]
    day = int(getattr(ms, "day", 0))
    grid = cds.grid_from_dates(curve, day, [day + cds.PERIOD_DAYS * (i + 1) for i in range(20)])
    s = credit.cds_spread_bp(issuer)
    coupon = cds.standard_coupon_bp(credit.issuer_rating(issuer) or "BBB")
    lam, rp, _ = _calibrated(ms, grid, s, iss.recovery, ("unit", issuer))
    out = {"spread_bp": s, "recovery": iss.recovery,
           "upfront": (s - coupon) / 1e4 * rp, "rpv01": rp}
    cache[key] = out
    return out


def portfolio_cs01(portfolio: Any, specs: Any = None,
                   include_bonds: bool | None = None) -> float:
    """A portfolio's CS01 in $ per bp (+ = bought protection): Σ qty × the
    contract's CS01; with ``include_bonds`` (default: the week's
    credit_derivs.cs01_includes_bonds) long issuer bonds count with the sign
    of sold protection. 0.0 outside a credit week (PortfolioUpdate.cs01 is
    then left out of the JSON)."""
    import exchange.instruments as instruments
    total = 0.0
    ms = None
    if include_bonds is None:
        st = getattr(_market(), "credit_derivs", None)
        include_bonds = bool(st is not None and st.cfg.get("cs01_includes_bonds"))
    for sym, qty in portfolio.positions.items():
        if not qty:
            continue
        spec = instruments.lookup(specs, sym)
        if spec.asset_class in CLASSES:
            ms = ms or _market()
            total += qty * cs01_per_unit(spec, ms)
        elif spec.asset_class == "convertible":
            # M25 §25.6: the convertible's credit sensitivity ($/bp per bond,
            # negative for a long — like sold protection).
            ms = ms or _market()
            mark = ((getattr(ms, "marks", None) or {}).get(sym) or {}) if ms else {}
            total += qty * float(mark.get("cs01", 0.0))
        elif include_bonds and spec.asset_class == "bond":
            ms = ms or _market()
            credit = getattr(ms, "credit", None)
            if credit is not None and credit.issuers and credit.issuer_for_symbol(sym):
                total -= qty * instruments.dv01_per_unit(spec)
    return total


def notional_of(spec: InstrumentSpec) -> float:
    """Contract notional N."""
    return float(spec.params.get("notional", NOTIONAL))


def fill_cash(spec: InstrumentSpec, price: float, qty: int, market: Any = None) -> float:
    """Cash the BUYER pays for ``qty`` contracts at spread ``price``:
    ``qty × N × (factor × (U(s) − AI) + pending)`` (negative: it receives)."""
    return qty * notional_of(spec) * value_per_unit(spec, float(price), market)


def position_value(spec: InstrumentSpec, qty: int, avg_cost: float, mark: float) -> float:
    """A held CDS is worth its upfront net of accrued at the mark:
    ``qty × N × (factor × (U(mark) − AI) + pending)`` — continuous across a
    coupon date (the coupon paid equals the accrued that resets)."""
    if not qty:
        return 0.0
    return qty * notional_of(spec) * value_per_unit(spec, float(mark))


def cs01_per_unit(spec: InstrumentSpec, ms: Any = None) -> float:
    """$ per bp of ONE contract (signed + for bought protection): the cached
    mark's CS01 (factor included for the index)."""
    ms = ms if ms is not None else _market()
    mark = ((getattr(ms, "marks", None) or {}).get(spec.symbol) or {}) if ms is not None else {}
    return float(mark.get("cs01", 0.0))


# ---------------------------------------------------------------------------
# Pricers
# ---------------------------------------------------------------------------

def make_price_fn(symbol: str, registry: Any = None) -> Callable:
    """Pricer for one CDS / index: the model par spread, refreshing the
    MarketState's instrument_mark cache for the symbol."""
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        reg = registry if registry is not None else _registry()
        ms = params.get("market") or _market()
        spec = reg.spec_for(symbol)
        if ms is None or not handles(spec):
            return prev_price
        try:
            mark = analytics(spec, ms)
        except ValueError:
            return prev_price
        if mark is None:
            return prev_price
        ms.marks[symbol] = mark
        if mark.get("defaulted"):
            return prev_price
        return mark["par_spread_bp"]

    price_fn.__name__ = f"cds_{symbol}"
    return price_fn


def model_price(spec: InstrumentSpec, ms: Any) -> float | None:
    """Today's model spread (the listing's base price)."""
    mark = analytics(spec, ms)
    if mark is None:
        return None
    ms.marks[spec.symbol] = mark
    return mark["par_spread_bp"]


def unregister_all(registry: Any) -> None:
    """Remove every CDS / index from `registry` (tests)."""
    for sym in list(registry.securities):
        if handles(registry.spec_for(sym)):
            registry.unregister_security(sym)


def same_terms(a: InstrumentSpec | None, b: InstrumentSpec) -> bool:
    """True when `a` is `b` up to the listing-time multiplier (a second venue
    re-listing the same contract reuses the registered spec)."""
    import dataclasses
    return (a is not None and a.asset_class == b.asset_class
            and dataclasses.replace(a, multiplier=b.multiplier) == b)


def snapshot_mark(spec: InstrumentSpec, ms: Any, mid: float, mark: float) -> dict[str, float]:
    """BookSnapshot.instrument_mark for a CDS (rounded): the §21.3 keys plus
    the venue book's basis to the model (``book_basis_bp`` = mid − model)."""
    cached = (getattr(ms, "marks", None) or {}).get(spec.symbol)
    if not cached:
        return {}
    keys = ("par_spread_bp", "upfront_pts", "rpv01", "cs01", "hazard",
            "survival_5y", "recovery", "accrued", "basis_bp", "rating", "factor",
            "coupon_bp", "intrinsic_bp", "intrinsic_upfront", "defaulted", "series",
            "n_live", "pending")
    out = {k: round(float(cached[k]), 8) for k in keys if k in cached}
    out["book_basis_bp"] = round(float(mid) - float(cached.get("par_spread_bp", mid)), 6)
    out["venue_mark"] = round(float(mark), 6)
    return out
