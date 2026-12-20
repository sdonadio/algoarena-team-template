"""Securitized instruments (M13): MBS pass-throughs and ABS/CLO tranches.

docs/MULTI_ASSET_IMPLEMENTATION.md §13.1–§13.3. The pure math lives in
plugins/instruments/mbs.py (pool cash-flow engine, PSA/incentive CPR, static
price, WAL, effective duration) and plugins/instruments/abs_deal.py (the
collateral pool and its sequential waterfall). This module turns it into
listable instruments:

* specs + ``validate_params`` for both classes (``spec.CLASS_MODULES`` maps
  ``"mbs"`` and ``"abs"`` here);
* the scenario entries (``{"symbol", "class": "mbs", ...}`` and the
  ``{"deal": "DEAL1", "collateral", "bookbuild", "tranches"}`` block);
* the per-tick marks: :func:`mbs_analytics` (a numpy evaluation of the very
  same schedule ``mbs.project`` walks month by month — tested equal to
  ``mbs.mark`` to 1e-9 — because the pure loop costs ~8 ms per pool and the
  tick budget is 2 ms for the whole instrument set) and
  :func:`tranche_analytics` (``abs_deal.project_deal`` cached per deal period,
  discounted with ``abs_deal.tranche_price`` at the live credit spread);
* the accounting hooks: dirty cash ``(P + AI)/100 × face × factor × qty``
  and a held position worth ``qty × (mark + AI) × multiplier × factor``.

Conventions (INSTRUMENTS.md MBS / ABS)
--------------------------------------
* Quote: clean price per 100 of CURRENT face, tick 1/32. One unit is $1,000
  of ORIGINAL face (multiplier 10): a paydown lowers ``pool_factor``, not the
  position, so the same 10 units are worth less face after every period.
* One mortgage month = one *period* = ``period_days`` day-clock days (21 by
  default; a scenario may compress it, week_s1 uses 1 so a 2,000-tick block
  shows several periods).
* The servicing strip is ``WAC − coupon`` by construction (§13.1 as amended):
  the pool earns ``B·wac/12``, holders get ``B·coupon/12``.
* The pool's state (factor, remaining term, age) lives in the spec params and
  is re-registered after every period, so a restart re-lists the pool where
  it was. The deal's state lives in ``MarketState.deals``.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import zlib
from typing import Any, Callable, Mapping

import numpy as np

import plugins.instruments.abs_deal as abs_deal
import plugins.instruments.mbs as mbs
from plugins.curves.credit import RATINGS, SPREADS_BP
from plugins.instruments.spec import InstrumentSpec

logger = logging.getLogger(__name__)

GATE = "securitized_enabled"
FACE = 1_000.0
TICK = 0.03125                  # 1/32 of a point
PERIOD_DAYS = 21                # one mortgage month on the day clock (§13.1)
ORIGINAL_TERM = 360             # a 30Y pool; age = 360 − wam when not given
EQUITY_YIELD = abs_deal.EQUITY_YIELD
BUMP_BP = 25.0

#: The standard pools (§13.1): symbol → (name, wac, coupon).
MBS_TABLE: dict[str, tuple[str, float, float]] = {
    "MBS_30Y_55": ("30Y pass-through 5.0 (WAC 5.5)", 0.055, 0.05),
    "MBS_30Y_60": ("30Y pass-through 5.5 (WAC 6.0)", 0.06, 0.055),
}
COLORS: dict[str, str] = {"MBS_30Y_55": "#f472b6", "MBS_30Y_60": "#db2777",
                          "A": "#5eead4", "B": "#fbbf24", "E": "#f87171"}

MBS_ENTRY_KEYS: frozenset[str] = frozenset({
    "symbol", "class", "asset_class", "name", "wac", "coupon", "wam_months",
    "age_months", "psa", "face", "pool_factor", "curve", "oas_bp",
    "period_days", "tick_size",
})
DEAL_ENTRY_KEYS: frozenset[str] = frozenset({
    "deal", "name", "collateral", "bookbuild", "tranches", "period_days",
    "curve", "fees_rate", "oc_trigger",
})
COLLATERAL_KEYS: frozenset[str] = frozenset({
    "balance", "coupon", "term_months", "loan_count", "base_default_rate",
    "recovery", "recovery_lag", "cpr",
})
TRANCHE_KEYS: frozenset[str] = frozenset({
    "symbol", "rating", "share", "coupon", "offer_range", "residual",
    "auction", "target_yield", "name",
})
BOOKBUILD_KEYS: frozenset[str] = frozenset({"window", "list_tick"})


# ---------------------------------------------------------------------------
# Predicates
# ---------------------------------------------------------------------------

def is_mbs(spec: InstrumentSpec | None) -> bool:
    """True for an MBS pass-through spec."""
    return spec is not None and spec.asset_class == "mbs"


def is_tranche(spec: InstrumentSpec | None) -> bool:
    """True for an ABS/CLO tranche spec."""
    return spec is not None and spec.asset_class == "abs"


def handles(spec: InstrumentSpec | None) -> bool:
    """True for anything this module prices."""
    return is_mbs(spec) or is_tranche(spec)


# ---------------------------------------------------------------------------
# Specs
# ---------------------------------------------------------------------------

def mbs_spec(symbol: str, name: str | None = None, *, wac: float, coupon: float,
             wam_months: int = 357, age_months: int | None = None,
             psa: float = 100.0, face: float = FACE, pool_factor: float = 1.0,
             curve: str = "USD", oas_bp: float = 60.0,
             period_days: int = PERIOD_DAYS, tick_size: float = TICK,
             listing_day: int = 0) -> InstrumentSpec:
    """A pass-through pool (§13.1). One unit = `face` of original face."""
    age = ORIGINAL_TERM - int(wam_months) if age_months is None else int(age_months)
    return InstrumentSpec(
        symbol, name or MBS_TABLE.get(symbol, (symbol,))[0], "mbs",
        currency=curve, multiplier=float(face) / 100.0, tick_size=float(tick_size),
        lot_size=1, settlement="cash_t0", margin_model="none",
        params={"wac": float(wac), "coupon": float(coupon),
                "wam_months": int(wam_months), "age_months": max(0, age),
                "psa": float(psa), "face": float(face),
                "pool_factor": float(pool_factor), "curve": curve,
                "oas_bp": float(oas_bp), "period_days": int(period_days),
                "listing_day": int(listing_day), "gate": GATE})


def tranche_spec(symbol: str, name: str | None = None, *, deal: str,
                 rating: str, coupon: float, share: float,
                 equity: bool = False, pool_factor: float = 1.0,
                 face: float = FACE, curve: str = "USD",
                 period_days: int = PERIOD_DAYS, tick_size: float = TICK,
                 listing_day: int = 0,
                 target_yield: float = EQUITY_YIELD) -> InstrumentSpec:
    """One tranche of a deal (§13.2): bond-like, one unit = `face` of the
    tranche's original face."""
    params: dict[str, Any] = {
        "deal": deal, "rating": rating, "coupon": float(coupon),
        "share": float(share), "equity": bool(equity),
        "pool_factor": float(pool_factor), "face": float(face),
        "curve": curve, "period_days": int(period_days),
        "listing_day": int(listing_day), "gate": GATE}
    if equity:
        params["target_yield"] = float(target_yield)
    return InstrumentSpec(
        symbol, name or f"{deal} {symbol.rsplit('_', 1)[-1]} ({rating})", "abs",
        currency=curve, multiplier=float(face) / 100.0,
        tick_size=float(tick_size), lot_size=1, settlement="cash_t0",
        margin_model="none", params=params)


def _need(spec: InstrumentSpec, key: str) -> Any:
    if key not in spec.params:
        raise ValueError(f"{spec.symbol}: {spec.asset_class} needs params[{key!r}]")
    return spec.params[key]


def validate_params(spec: InstrumentSpec) -> None:
    """Raise ValueError on params an MBS pool or a tranche cannot list with."""
    p = spec.params
    face = float(p.get("face", FACE))
    if not face > 0:
        raise ValueError(f"{spec.symbol}: face must be > 0")
    if abs(spec.multiplier - face / 100.0) > 1e-9:
        raise ValueError(f"{spec.symbol}: multiplier must be face/100 "
                         f"({face / 100.0}), got {spec.multiplier}")
    factor = float(p.get("pool_factor", 1.0))
    if not 0.0 <= factor <= 1.0:
        raise ValueError(f"{spec.symbol}: pool_factor must be in [0, 1]")
    if int(p.get("period_days", PERIOD_DAYS)) < 1:
        raise ValueError(f"{spec.symbol}: period_days must be >= 1")
    if spec.settlement != "cash_t0":
        raise ValueError(f"{spec.symbol}: {spec.asset_class} settles cash_t0")
    if spec.asset_class == "mbs":
        wac, coupon = float(_need(spec, "wac")), float(_need(spec, "coupon"))
        if not 0.0 <= coupon <= wac < 0.5:
            raise ValueError(f"{spec.symbol}: need 0 <= coupon <= wac < 0.5 "
                             f"(servicing = wac − coupon)")
        wam = int(_need(spec, "wam_months"))
        if not 0 <= wam <= ORIGINAL_TERM:
            raise ValueError(f"{spec.symbol}: wam_months must be in [0, 360]")
        if int(p.get("age_months", 0)) < 0 or float(p.get("psa", 100.0)) < 0:
            raise ValueError(f"{spec.symbol}: age_months and psa must be >= 0")
        if not math.isfinite(float(p.get("oas_bp", 0.0))):
            raise ValueError(f"{spec.symbol}: oas_bp must be finite")
        return
    if spec.asset_class == "abs":
        if not str(_need(spec, "deal")):
            raise ValueError(f"{spec.symbol}: tranche needs its deal")
        rating = str(_need(spec, "rating"))
        if rating not in RATINGS and rating != "NR":
            raise ValueError(f"{spec.symbol}: unknown rating {rating!r}")
        if float(_need(spec, "coupon")) < 0:
            raise ValueError(f"{spec.symbol}: coupon must be >= 0")
        if not 0.0 < float(_need(spec, "share")) <= 1.0:
            raise ValueError(f"{spec.symbol}: share must be in (0, 1]")
        return
    raise ValueError(f"{spec.symbol}: not a securitized class ({spec.asset_class})")


def with_params(spec: InstrumentSpec, **changes: Any) -> InstrumentSpec:
    """A copy of `spec` with some params replaced (specs are frozen)."""
    return dataclasses.replace(spec, params={**spec.params, **changes})


# ---------------------------------------------------------------------------
# Scenario entries
# ---------------------------------------------------------------------------

def is_mbs_entry(entry: Any) -> bool:
    """True for an `instruments` entry listing an MBS pool."""
    return isinstance(entry, dict) and (entry.get("class") or entry.get("asset_class")) == "mbs"


def is_deal_entry(entry: Any) -> bool:
    """True for an `instruments` entry describing an ABS deal."""
    return isinstance(entry, dict) and bool(entry.get("deal")) and "tranches" in entry


def is_securitized_entry(entry: Any) -> bool:
    """True for any entry this module owns."""
    return is_mbs_entry(entry) or is_deal_entry(entry)


def mbs_entry_spec(entry: dict[str, Any], listing_day: int = 0) -> InstrumentSpec:
    """The spec for one `{"class": "mbs", ...}` entry."""
    sym = str(entry["symbol"])
    std = MBS_TABLE.get(sym)
    kw: dict[str, Any] = {}
    for key in ("wam_months", "age_months", "psa", "face", "pool_factor",
                "curve", "oas_bp", "period_days", "tick_size"):
        if entry.get(key) is not None:
            kw[key] = entry[key]
    return mbs_spec(sym, entry.get("name"),
                    wac=float(entry.get("wac", std[1] if std else 0.0)),
                    coupon=float(entry.get("coupon", std[2] if std else 0.0)),
                    listing_day=listing_day, **kw)


def _check_keys(where: str, raw: dict, allowed: frozenset[str]) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(f"{where}: unknown key(s) {unknown} — allowed: "
                         f"{', '.join(sorted(allowed))}")


def validate_entry(entry: dict[str, Any], where: str = "instruments") -> None:
    """Raise ValueError (naming the key) on a malformed securitized entry."""
    from plugins.instruments.spec import validate
    if is_mbs_entry(entry):
        _check_keys(where, entry, MBS_ENTRY_KEYS)
        if not entry.get("symbol"):
            raise ValueError(f"{where}: an mbs entry needs a symbol")
        sym = str(entry["symbol"])
        if sym not in MBS_TABLE and ("wac" not in entry or "coupon" not in entry):
            raise ValueError(f"{where}: {sym} needs wac and coupon")
        validate(mbs_entry_spec(entry))
        return
    _check_keys(where, entry, DEAL_ENTRY_KEYS)
    _check_keys(f"{where}.collateral", dict(entry.get("collateral") or {}),
                COLLATERAL_KEYS)
    if entry.get("bookbuild") is not None:
        bb = dict(entry["bookbuild"])
        _check_keys(f"{where}.bookbuild", bb, BOOKBUILD_KEYS)
        win = bb.get("window") or [0, 0]
        if (len(win) != 2 or not 0 <= int(win[0]) < int(win[1])
                or int(bb.get("list_tick", win[1])) < int(win[1])):
            raise ValueError(f"{where}.bookbuild: need window [open, close] "
                             f"and list_tick >= close")
    tranches = entry.get("tranches") or []
    if not tranches:
        raise ValueError(f"{where}: deal {entry.get('deal')} has no tranches")
    total = 0.0
    for i, t in enumerate(tranches):
        _check_keys(f"{where}.tranches[{i}]", dict(t), TRANCHE_KEYS)
        if not t.get("symbol") or not t.get("share"):
            raise ValueError(f"{where}.tranches[{i}]: needs symbol and share")
        total += float(t["share"])
        if i < len(tranches) - 1 and t.get("residual"):
            raise ValueError(f"{where}: only the last tranche can be residual")
    if abs(total - 1.0) > 1e-9:
        raise ValueError(f"{where}: tranche shares sum to {total}, not 1")
    deal = make_deal(entry)
    for spec in deal_specs(entry, deal):
        validate(spec)


def make_deal(entry: dict[str, Any]) -> abs_deal.Deal:
    """The abs_deal.Deal for a deal entry (§13.2 defaults)."""
    name = str(entry["deal"])
    c = dict(entry.get("collateral") or {})
    bal = float(c.get("balance", 30_000_000.0))
    tranches = []
    specs = list(entry.get("tranches") or [])
    for i, t in enumerate(specs):
        equity = bool(t.get("residual")) and i == len(specs) - 1
        face = float(t["share"]) * bal
        tranches.append(abs_deal.Tranche(
            str(t["symbol"]), "NR" if equity else str(t.get("rating", "BBB")),
            face, face, 0.0 if equity else float(t.get("coupon", 0.0)),
            is_equity=equity))
    return abs_deal.Deal(
        name=name, pool_balance=bal, original_balance=bal,
        tranches=tuple(tranches),
        pool_coupon=float(c.get("coupon", 0.075)),
        remaining_months=int(c.get("term_months", 60)),
        loan_count=float(c.get("loan_count", 300)),
        fees_rate=float(entry.get("fees_rate", 0.005)),
        oc_trigger=float(entry.get("oc_trigger", 0.05)),
        recovery_rate=float(c.get("recovery", abs_deal.RECOVERY_RATE)),
        recovery_lag=int(c.get("recovery_lag", abs_deal.RECOVERY_LAG)),
        base_annual_default=float(c.get("base_default_rate",
                                        abs_deal.BASE_ANNUAL_DEFAULT)))


def deal_specs(entry: dict[str, Any], deal: abs_deal.Deal | None = None,
               listing_day: int = 0) -> list[InstrumentSpec]:
    """One tranche spec per tranche of a deal entry (senior first)."""
    deal = deal or make_deal(entry)
    by_name = {str(t["symbol"]): t for t in entry.get("tranches") or []}
    out = []
    for tr in deal.tranches:
        raw = by_name.get(tr.name, {})
        out.append(tranche_spec(
            tr.name, raw.get("name"), deal=deal.name, rating=tr.rating,
            coupon=tr.coupon, share=float(raw.get("share", 0.0)) or 1.0,
            equity=tr.is_equity, pool_factor=tr.factor,
            curve=str(entry.get("curve", "USD")),
            period_days=int(entry.get("period_days", PERIOD_DAYS)),
            listing_day=listing_day,
            target_yield=float(raw.get("target_yield", EQUITY_YIELD))))
    return out


def collateral_smm(entry_or_cpr: Any) -> float:
    """The collateral pool's monthly prepayment rate from its annual `cpr`."""
    cpr = entry_or_cpr
    if isinstance(entry_or_cpr, dict):
        cpr = (entry_or_cpr.get("collateral") or {}).get("cpr", 0.0)
    return mbs.smm_from_cpr(min(1.0, max(0.0, float(cpr or 0.0))))


def scenario_entries(scenario: Any) -> list[dict[str, Any]]:
    """The scenario's securitized entries."""
    return [dict(e) for e in (getattr(scenario, "instruments", None) or [])
            if is_securitized_entry(e)]


# ---------------------------------------------------------------------------
# Deal state (MarketState.deals[name])
# ---------------------------------------------------------------------------

def deal_to_dict(deal: abs_deal.Deal) -> dict[str, Any]:
    """Plain-JSON form of a Deal (season file)."""
    raw = dataclasses.asdict(deal)
    raw["pending_recoveries"] = [list(x) for x in deal.pending_recoveries]
    return raw


def deal_from_dict(raw: dict[str, Any]) -> abs_deal.Deal:
    """Inverse of :func:`deal_to_dict`."""
    raw = dict(raw)
    raw["tranches"] = tuple(abs_deal.Tranche(**t) for t in raw["tranches"])
    raw["pending_recoveries"] = tuple(
        (int(a), float(b)) for a, b in raw.get("pending_recoveries") or [])
    return abs_deal.Deal(**raw)


# ---------------------------------------------------------------------------
# Curve helpers
# ---------------------------------------------------------------------------

def _curve_arrays(curve: Any) -> tuple[np.ndarray, np.ndarray]:
    pillars = getattr(curve, "_pillars", None)
    if not pillars:
        from plugins.curves.rates import tenor_years
        pillars = sorted((tenor_years(k), float(v)) for k, v in curve.zeros.items())
    xs = np.array([p[0] for p in pillars], dtype=float)
    ys = np.array([p[1] for p in pillars], dtype=float)
    return xs, ys


def df_vector(curve: Any, t: np.ndarray, bump_bp: float = 0.0) -> np.ndarray:
    """``curve.df(t) · exp(−bump·t)`` for an array of times — ZeroCurve's
    linear-in-zero interpolation, flat outside the pillars (np.interp)."""
    xs, ys = _curve_arrays(curve)
    z = np.interp(t, xs, ys)
    return np.exp(-(z + bump_bp / 1e4) * t)


# ---------------------------------------------------------------------------
# MBS analytics
# ---------------------------------------------------------------------------

def pool_state(spec: InstrumentSpec) -> mbs.PoolState:
    """The per-unit pool (face = one unit's original face) a spec describes."""
    p = spec.params
    return mbs.PoolState.new(
        float(p.get("face", FACE)), float(p["wac"]), float(p["coupon"]),
        int(p["wam_months"]), int(p.get("age_months", 0)),
        float(p.get("psa", 100.0)), float(p.get("pool_factor", 1.0)))


def schedule(state: mbs.PoolState, cpr: float) -> dict[str, np.ndarray]:
    """Vectorised static projection at a constant `cpr` (§13.1).

    With a level-pay loan re-amortised every month, the balance after k
    months is ``B0 · S_k/S_0 · (1 − SMM)^k`` where ``S_k`` is the scheduled
    (CPR 0) balance fraction — exactly the recursion mbs._step_with_cpr walks
    (``tests/test_securitized.py`` checks it against ``mbs.project``).
    """
    n = int(state.wam_months)
    b0 = float(state.balance)
    if n <= 0 or b0 <= 0:
        z = np.zeros(0)
        return {"t": z, "sp": z, "pp": z, "coupon": z, "pt": z, "bal": z}
    r = state.wac / 12.0
    k = np.arange(n + 1, dtype=float)
    if r > 0:
        s = -np.expm1(-(n - k) * math.log1p(r)) / -math.expm1(-n * math.log1p(r))
    else:
        s = (n - k) / n
    smm = mbs.smm_from_cpr(cpr)
    surv = (1.0 - smm) ** k[:-1]
    bal = b0 * s[:-1] * surv                       # balance at the start of month k+1
    ratio = np.divide(s[1:], s[:-1], out=np.zeros(n), where=s[:-1] > 0)
    sp = bal * (1.0 - ratio)
    pp = (bal - sp) * smm
    coupon = bal * state.coupon / 12.0
    return {"t": (k[1:]) / 12.0, "sp": sp, "pp": pp, "coupon": coupon,
            "pt": coupon + sp + pp, "bal": bal}


def _price(sched: dict[str, np.ndarray], b0: float, curve: Any, oas_bp: float,
           bump_bp: float = 0.0) -> float:
    if b0 <= 0 or not len(sched["t"]):
        return 0.0
    t = sched["t"]
    disc = df_vector(curve, t, bump_bp) * np.exp(-oas_bp / 1e4 * t)
    return float(100.0 * np.dot(sched["pt"], disc) / b0)


def pool_cpr(state: mbs.PoolState, incentive: float, cpr_mult: float = 1.0) -> float:
    """Next month's CPR (mbs.current_cpr), scaled by a factor_shock."""
    return min(1.0, mbs.current_cpr(state, incentive) * max(0.0, float(cpr_mult)))


def mbs_analytics(spec: InstrumentSpec, curve: Any, *, cpr_mult: float = 1.0,
                  day: int | None = None, last_pay_day: int | None = None,
                  bump_bp: float = BUMP_BP) -> dict[str, float]:
    """The §13.1 instrument_mark for a pool on `curve`:
    {price, factor, wal, eff_duration, cpr, oas_bp, incentive} (same values
    as ``mbs.mark``) plus accrued, dv01 (per unit, $/bp), age, wam."""
    st = pool_state(spec)
    p = spec.params
    oas = float(p.get("oas_bp", 0.0))
    z10 = float(curve.zero(10.0))

    def inc(bp: float) -> float:
        return mbs.refinancing_incentive(st.wac, z10 + bp / 1e4)

    incentive = inc(0.0)
    c0 = pool_cpr(st, incentive, cpr_mult)
    base = schedule(st, c0)
    price = _price(base, st.balance, curve, oas)
    principal = base["sp"] + base["pp"]
    tot = float(principal.sum())
    wal = float(np.dot(base["t"], principal) / tot) if tot > 0 else 0.0
    p_dn = _price(schedule(st, pool_cpr(st, inc(-bump_bp), cpr_mult)),
                  st.balance, curve, oas, -bump_bp)
    p_up = _price(schedule(st, pool_cpr(st, inc(bump_bp), cpr_mult)),
                  st.balance, curve, oas, bump_bp)
    eff = (p_dn - p_up) / (2.0 * price * bump_bp / 1e4) if price > 0 else 0.0
    ai = accrued_fraction(spec, day, last_pay_day) * 100.0 * st.coupon / 12.0
    face = float(p.get("face", FACE))
    dv01 = eff * (price + ai) / 100.0 * face * st.factor * 1e-4
    return {"price": price, "factor": st.factor, "wal": wal,
            "eff_duration": eff, "cpr": c0, "oas_bp": oas,
            "incentive": incentive, "accrued": ai, "dv01": dv01,
            "age_months": float(st.age_months), "wam_months": float(st.wam_months),
            "cpr_mult": float(cpr_mult)}


def accrued_fraction(spec: InstrumentSpec, day: int | None,
                     last_pay_day: int | None) -> float:
    """Fraction of the current period elapsed on the day clock, in [0, 1)."""
    if day is None:
        return 0.0
    period = max(1, int(spec.params.get("period_days", PERIOD_DAYS)))
    start = int(spec.params.get("listing_day", 0)) if last_pay_day is None else int(last_pay_day)
    return min(max(0, int(day) - start), period - 1) / period if period > 1 else 0.0


# ---------------------------------------------------------------------------
# Tranche analytics
# ---------------------------------------------------------------------------

_PROJ_CACHE: dict[tuple, dict[str, list[float]]] = {}


def projected_cashflows(deal: abs_deal.Deal, default_multiplier: float,
                        prepay_smm: float) -> dict[str, list[float]]:
    """``abs_deal.project_deal`` (expected defaults), cached per deal state:
    the projection only changes when a period runs or the credit cycle moves."""
    key = (deal.name, deal.period, round(deal.pool_balance, 6),
           round(deal.cumulative_loss, 6), round(float(default_multiplier), 9),
           round(float(prepay_smm), 12))
    out = _PROJ_CACHE.get(key)
    if out is None:
        if len(_PROJ_CACHE) > 256:
            _PROJ_CACHE.clear()
        out = abs_deal.project_deal(deal, default_multiplier=default_multiplier,
                                    prepay_smm=prepay_smm)
        _PROJ_CACHE[key] = out
    return out


def spread_for(rating: str, credit: Any = None) -> float:
    """Live spread (bp) for a tranche rating: M10's CreditState (widened by
    credit_cycle), else credit.SPREADS_BP (§13.2: not abs_deal's placeholders)."""
    if credit is not None:
        try:
            return float(credit.spread(rating))
        except ValueError:
            pass
    return float(SPREADS_BP.get(rating, abs_deal.RATING_SPREAD_BP.get(rating, 0.0)))


def tranche_analytics(spec: InstrumentSpec, deal: abs_deal.Deal, curve: Any,
                      credit: Any = None, default_multiplier: float = 1.0,
                      prepay_smm: float = 0.0, day: int | None = None,
                      last_pay_day: int | None = None) -> dict[str, float]:
    """instrument_mark for a tranche: {price, factor, spread_bp, yield (equity
    target), rating_idx, wal, dv01, accrued, cum_loss_pct, written_off}."""
    tr = deal.tranche_map[spec.symbol]
    cfs = projected_cashflows(deal, default_multiplier, prepay_smm)[tr.name]
    df = (lambda t: float(curve.df(t))) if curve is not None else (
        lambda t: math.exp(-0.045 * t))
    base = {"factor": tr.factor, "cum_loss_pct": deal.cumulative_loss_pct,
            "written_off": tr.written_off / tr.face,
            "rating_idx": float(RATINGS.index(tr.rating)) if tr.rating in RATINGS else -1.0,
            "period": float(deal.period)}
    if tr.balance <= 0:
        return {"price": 0.0, "spread_bp": 0.0, "wal": 0.0, "dv01": 0.0,
                "accrued": 0.0, **base}
    tot = sum(cfs)
    wal = sum((i + 1) / 12.0 * c for i, c in enumerate(cfs)) / tot if tot > 0 else 0.0
    face = float(spec.params.get("face", FACE))
    if tr.is_equity:
        y = float(spec.params.get("target_yield", EQUITY_YIELD))
        price = abs_deal.tranche_price(tr, cfs, None, equity_yield=y)
        return {"price": price, "spread_bp": 0.0, "yield": y, "wal": wal,
                "dv01": 0.0, "accrued": 0.0, **base}
    s = spread_for(tr.rating, credit)
    price = abs_deal.tranche_price(tr, cfs, df, s)
    p_dn = abs_deal.tranche_price(tr, cfs, mbs.bumped_df(df, -1.0), s)
    p_up = abs_deal.tranche_price(tr, cfs, mbs.bumped_df(df, 1.0), s)
    ai = accrued_fraction(spec, day, last_pay_day) * 100.0 * tr.coupon / 12.0
    dv01 = (p_dn - p_up) / 2.0 / 100.0 * face * tr.factor
    return {"price": price, "spread_bp": s, "wal": wal, "dv01": dv01,
            "accrued": ai, **base}


# ---------------------------------------------------------------------------
# Accounting hooks (exchange/instruments.py FILL_CASH / POSITION_VALUE)
# ---------------------------------------------------------------------------

def _market() -> Any:
    from plugins import arena
    return getattr(arena, "market_state", None)


def accrued(spec: InstrumentSpec, ms: Any = None) -> float:
    """Accrued interest per 100 of current face (from the cached mark)."""
    ms = ms if ms is not None else _market()
    mark = (getattr(ms, "marks", None) or {}).get(spec.symbol) if ms is not None else None
    return float((mark or {}).get("accrued", 0.0))


def factor(spec: InstrumentSpec) -> float:
    """Current factor (current face / original face) of one unit."""
    return float(spec.params.get("pool_factor", 1.0))


def fill_cash(spec: InstrumentSpec, price: float, qty: int, market: Any = None) -> float:
    """Dirty cash for `qty` units: ``(P + AI)/100 × face × factor × qty``."""
    face = float(spec.params.get("face", FACE))
    return (float(price) + accrued(spec, market)) / 100.0 * face * factor(spec) * qty


def position_value(spec: InstrumentSpec, qty: int, avg_cost: float, mark: float) -> float:
    """A held pool/tranche is worth ``qty × (mark + AI) × multiplier × factor``."""
    return qty * (float(mark) + accrued(spec)) * spec.multiplier * factor(spec)


def dv01_per_unit(symbol: str, ms: Any = None) -> float:
    """$ per bp of one unit (long duration > 0), from the cached mark."""
    ms = ms if ms is not None else _market()
    mark = (getattr(ms, "marks", None) or {}).get(symbol) if ms is not None else None
    return float((mark or {}).get("dv01", 0.0))


# ---------------------------------------------------------------------------
# Pricers
# ---------------------------------------------------------------------------

def _registry() -> Any:
    from plugins import arena
    return arena


def _state(ms: Any) -> Any:
    return getattr(ms, "securitized", None)


def make_price_fn(symbol: str, registry: Any = None) -> Callable:
    """Pricer for an MBS pool or a tranche: the model clean price on the live
    curve; refreshes MarketState.marks[symbol] (snapshots, DV01, broker)."""
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        reg = registry if registry is not None else _registry()
        ms = params.get("market") or _market()
        spec = reg.spec_for(symbol)
        if ms is None or not handles(spec):
            return prev_price
        mark = analytics(spec, ms)
        if mark is None:
            return prev_price
        ms.marks[symbol] = mark
        px = mark["price"]
        return px if px > 0 and math.isfinite(px) else prev_price

    price_fn.__name__ = f"securitized_{symbol}"
    return price_fn


def analytics(spec: InstrumentSpec, ms: Any) -> dict[str, float] | None:
    """The live instrument_mark for any securitized spec, or None when the
    market state has no curve (or no deal) to price it on."""
    curve = (getattr(ms, "curves", None) or {}).get(str(spec.params.get("curve", "USD")))
    st = _state(ms)
    day = int(getattr(ms, "day", 0))
    if is_mbs(spec):
        if curve is None:
            return None
        mult = float((st.cpr_mult if st is not None else {}).get(spec.symbol, 1.0))
        last = (st.last_pay_day.get(spec.symbol) if st is not None else None)
        out = mbs_analytics(spec, curve, cpr_mult=mult, day=day, last_pay_day=last)
        out["day"] = float(day)
        return out
    if st is None:
        return None
    book = st.deals.get(str(spec.params.get("deal")))
    if book is None or spec.symbol not in book.deal.tranche_map:
        return None
    out = tranche_analytics(spec, book.deal, curve, getattr(ms, "credit", None),
                            float(getattr(ms, "default_multiplier", 1.0))
                            * float(book.default_mult),
                            book.prepay_smm, day, book.last_pay_day)
    out["day"] = float(day)
    return out


def snapshot_mark(spec: InstrumentSpec, ms: Any, mid: float, mark: float
                  ) -> dict[str, float]:
    """BookSnapshot.instrument_mark (rounded), with the book's basis to the
    model (mid − model price)."""
    cached = (getattr(ms, "marks", None) or {}).get(spec.symbol)
    if not cached:
        return {}
    out = {k: round(float(v), 8) for k, v in cached.items()}
    out["basis"] = round(float(mid) - float(cached.get("price", 0.0)), 6) if mid else 0.0
    out["venue_mark"] = round(float(mark), 6)
    return out


def color(symbol: str) -> str:
    """Dashboard colour."""
    if symbol in COLORS:
        return COLORS[symbol]
    return COLORS.get(symbol.rsplit("_", 1)[-1], "#f472b6")


# ---------------------------------------------------------------------------
# Shared state: one per MarketState (every venue on a registry)
# ---------------------------------------------------------------------------

@dataclasses.dataclass
class DealBook:
    """A deal's live state, shared by every venue."""

    deal: abs_deal.Deal
    entry: dict[str, Any]
    start_day: int | None = None          # day the tranches listed
    last_pay_day: int | None = None
    records: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    issued: bool = False                  # bookbuild priced (cash moved)
    default_mult: float = 1.0             # servicer / factor_shock on defaults
    seed: str = ""

    @property
    def prepay_smm(self) -> float:
        """Collateral monthly prepayment rate."""
        return collateral_smm(self.entry)

    @property
    def period_days(self) -> int:
        """Days per waterfall period."""
        return max(1, int(self.entry.get("period_days", PERIOD_DAYS)))

    def rng(self, period: int) -> np.random.Generator:
        """The seeded default draw for one period (same on every venue/run)."""
        return np.random.default_rng(
            zlib.crc32(f"abs:{self.deal.name}:{period}:{self.seed}".encode()))

    def to_dict(self) -> dict[str, Any]:
        """Season-file form."""
        return {"deal": deal_to_dict(self.deal), "entry": self.entry,
                "start_day": self.start_day, "last_pay_day": self.last_pay_day,
                "records": self.records[-60:], "issued": self.issued,
                "default_mult": self.default_mult, "seed": self.seed}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "DealBook":
        """Inverse of to_dict."""
        return cls(deal_from_dict(raw["deal"]), dict(raw.get("entry") or {}),
                   raw.get("start_day"), raw.get("last_pay_day"),
                   list(raw.get("records") or []), bool(raw.get("issued")),
                   float(raw.get("default_mult", 1.0)), str(raw.get("seed", "")))


@dataclasses.dataclass
class SecuritizedState:
    """Pools' period history and the deals, hung on MarketState.securitized."""

    mbs_history: dict[str, list[dict[str, Any]]] = dataclasses.field(default_factory=dict)
    last_pay_day: dict[str, int] = dataclasses.field(default_factory=dict)
    cpr_mult: dict[str, float] = dataclasses.field(default_factory=dict)
    deals: dict[str, DealBook] = dataclasses.field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Season-file form."""
        return {"mbs_history": {k: v[-60:] for k, v in self.mbs_history.items()},
                "last_pay_day": dict(self.last_pay_day),
                "cpr_mult": dict(self.cpr_mult),
                "deals": {k: d.to_dict() for k, d in self.deals.items()}}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "SecuritizedState":
        """Inverse of to_dict."""
        return cls({str(k): list(v) for k, v in (raw.get("mbs_history") or {}).items()},
                   {str(k): int(v) for k, v in (raw.get("last_pay_day") or {}).items()},
                   {str(k): float(v) for k, v in (raw.get("cpr_mult") or {}).items()},
                   {str(k): DealBook.from_dict(v)
                    for k, v in (raw.get("deals") or {}).items()})


def state_of(ms: Any) -> SecuritizedState:
    """The MarketState's SecuritizedState (created on first use)."""
    st = getattr(ms, "securitized", None)
    if not isinstance(st, SecuritizedState):
        st = SecuritizedState()
        ms.securitized = st
    return st


def unregister_all(registry: Any) -> None:
    """Remove every securitized instrument from `registry` (tests)."""
    for sym in list(registry.securities):
        if handles(registry.spec_for(sym)):
            registry.unregister_security(sym)
