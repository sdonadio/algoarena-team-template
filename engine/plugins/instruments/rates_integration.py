"""Rates instruments (M10): bond and treasury-future specs, the scenario
shorthand, and the model pricers that read the live MarketState.

docs/MULTI_ASSET_IMPLEMENTATION.md §10.3–§10.4. The pure math is in
plugins/instruments/bonds.py (prices, yields, DV01, the ZN mark) and
plugins/curves/ (the zero curve, credit spreads); this module turns it into
listable instruments. Engine glue (listing on a venue, coupons, events, the
DV01 limit) is exchange/rates.py.

Conventions (INSTRUMENTS.md UST / CORP / ZN)
--------------------------------------------
* Quote: CLEAN price per 100 face; tick 1/32 = 0.03125 (ZN: 1/64).
  multiplier 10 → one bond is $1,000 face (price per 100 × 10).
* Day clock: a year is 252 day indices; accrued is ACT/252 (§10.3 as
  amended 2026-10-09), so it reaches exactly one coupon on the coupon date.
* Scenario day fields are RELATIVE to the day the week lists the bond (the
  block's first day); specs store absolute day indices (issue_day = the
  listing day). A season can therefore run several rates weeks.
* The mark is the curve model (discount the cash flows on the live zero
  curve + the issuer's credit spread), blended with the venue's own book at
  config.BOND_MID_BLEND_WEIGHT.
* Cash on a fill is DIRTY: (clean + accrued) / 100 × face × qty — the buyer
  pays the seller the accrued (exchange/instruments.py:fill_cash). A held
  bond is valued dirty too (mark + accrued), so buying at fair value and
  the coupon date are both net-worth neutral.

The live MarketState is `params["market"]` inside a pricer
(ArenaRegistry.set_params). Outside one (fills, valuation) it is the global
registry's (`plugins.arena.market_state`).
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any, Callable

import exchange.config as config
import plugins.instruments.bonds as bonds
from plugins.curves.credit import RATINGS
from plugins.instruments.spec import InstrumentSpec, future_spec

if TYPE_CHECKING:
    from plugins import ArenaRegistry

logger = logging.getLogger(__name__)

GATE = "rates_enabled"
FACE = 1_000.0
BOND_TICK = 0.03125          # 1/32 of a point
ZN_TICK = 0.015625           # 1/64
DAY_COUNT = "ACT/252"

#: The standard listing: symbol → (name, coupon, years, rating, first coupon
#: day relative to the listing day). Seasoned issues: the first coupon falls
#: inside a ~12-day block so coupons are a live event, not a footnote.
TREASURIES: dict[str, tuple[str, float, int, str, int]] = {
    "UST2Y": ("US Treasury 2Y", 0.045, 2, "GOVT", 2),
    "UST5Y": ("US Treasury 5Y", 0.0425, 5, "GOVT", 4),
    "UST10Y": ("US Treasury 10Y", 0.0425, 10, "GOVT", 6),
    "UST30Y": ("US Treasury 30Y", 0.045, 30, "GOVT", 8),
}
CORPORATES: dict[str, tuple[str, float, int, str, int]] = {
    "CORP_A_AAA": ("Corp A (AAA) 5Y", 0.05, 5, "AAA", 3),
    "CORP_B_A": ("Corp B (A) 5Y", 0.056, 5, "A", 5),
    "CORP_C_BBB": ("Corp C (BBB) 7Y", 0.063, 7, "BBB", 7),
    "CORP_D_BB": ("Corp D (BB) 5Y", 0.08, 5, "BB", 9),
}
BOND_TABLE: dict[str, tuple[str, float, int, str, int]] = {**TREASURIES, **CORPORATES}
TREASURY_FUTURES: tuple[str, ...] = ("ZN",)
COLORS: dict[str, str] = {
    "UST2Y": "#93c5fd", "UST5Y": "#60a5fa", "UST10Y": "#3b82f6", "UST30Y": "#1d4ed8",
    "CORP_A_AAA": "#86efac", "CORP_B_A": "#4ade80", "CORP_C_BBB": "#facc15",
    "CORP_D_BB": "#fb923c", "ZN": "#a78bfa",
}

#: {"bonds": <group>} shorthand groups.
BOND_GROUPS: dict[str, tuple[str, ...]] = {
    "treasuries": tuple(TREASURIES), "corporates": tuple(CORPORATES),
    "all": tuple(BOND_TABLE),
}
#: Keys an explicit bond entry may carry (beyond symbol / class).
BOND_ENTRY_KEYS: frozenset[str] = frozenset({
    "symbol", "class", "asset_class", "name", "coupon", "maturity_day",
    "frequency", "face", "rating", "curve", "tick_size", "day_count",
})
FUTURE_ENTRY_KEYS: frozenset[str] = frozenset({
    "symbol", "class", "asset_class", "name", "underlying", "multiplier",
    "tick_size", "margin_model", "margin_pct", "expiry_day",
})


def all_symbols() -> list[str]:
    """Every symbol this module can list by default."""
    return list(BOND_TABLE) + list(TREASURY_FUTURES)


# ---------------------------------------------------------------------------
# The live market state outside a pricer
# ---------------------------------------------------------------------------

def _market() -> Any:
    from plugins import arena
    return getattr(arena, "market_state", None)


def _registry() -> "ArenaRegistry":
    from plugins import arena
    return arena


def is_bond(spec: InstrumentSpec | None) -> bool:
    """True for an M10 bond spec."""
    return spec is not None and spec.asset_class == "bond"


def is_treasury_future(spec: InstrumentSpec | None) -> bool:
    """True for a treasury future (ZN) spec."""
    return bool(spec is not None and spec.params.get("treasury_future"))


def is_rates(spec: InstrumentSpec | None) -> bool:
    """True for anything this module prices (bond or treasury future)."""
    return is_bond(spec) or is_treasury_future(spec)


# ---------------------------------------------------------------------------
# Specs
# ---------------------------------------------------------------------------

def bond_spec(symbol: str, name: str, *, coupon: float, maturity_day: int,
              issue_day: int, rating: str = "GOVT", frequency: int = 2,
              face: float = FACE, curve: str = "USD",
              tick_size: float = BOND_TICK,
              day_count: str = DAY_COUNT) -> InstrumentSpec:
    """A fixed-coupon bond (absolute day indices). Validated on registration."""
    return InstrumentSpec(
        symbol, name, "bond", currency=curve, multiplier=face / 100.0,
        tick_size=tick_size, lot_size=1, settlement="cash_t0",
        margin_model="none",
        params={"coupon": float(coupon), "frequency": int(frequency),
                "maturity_day": int(maturity_day), "issue_day": int(issue_day),
                "face": float(face), "day_count": day_count,
                "rating": rating, "curve": curve, "gate": GATE})


def treasury_future_spec(symbol: str = "ZN", name: str = "10Y T-Note future", *,
                         underlying: str = "UST10Y", multiplier: float = 10.0,
                         tick_size: float = ZN_TICK,
                         expiry_day: int | None = None,
                         margin_model: str = "dv01_based",
                         **params: Any) -> InstrumentSpec:
    """The one-deliverable treasury future (§10.4), cash-settled on its
    underlying's mark, dv01_based margin (§10.8)."""
    extra = {"settle_every_ticks": config.FUTURES_SETTLE_TICKS, **params}
    return future_spec(symbol, name, underlying=underlying,
                       multiplier=multiplier, tick_size=tick_size,
                       margin_model=margin_model, expiry_day=expiry_day,
                       gate=GATE, treasury_future=True, **extra)


def standard_bond(symbol: str, listing_day: int) -> InstrumentSpec:
    """One of BOND_TABLE's issues, listed on `listing_day`.

    Seasoned: its first remaining coupon is the table's first-coupon day
    after the listing, and it matures `years × 252` days after that.
    """
    name, coupon, years, rating, first = BOND_TABLE[symbol]
    maturity = listing_day + first + years * bonds.DAYS_PER_YEAR
    return bond_spec(symbol, name, coupon=coupon, maturity_day=maturity,
                     issue_day=listing_day, rating=rating)


# ---------------------------------------------------------------------------
# Scenario shorthand
# ---------------------------------------------------------------------------

def is_rates_entry(entry: Any) -> bool:
    """True for an `instruments` entry this module lists."""
    if not isinstance(entry, dict):
        return False
    if "bonds" in entry and not entry.get("symbol"):
        return True
    cls = entry.get("class") or entry.get("asset_class")
    if cls == "bond":
        return True
    return cls == "future" and (entry.get("symbol") in TREASURY_FUTURES
                                or entry.get("underlying") in BOND_TABLE)


def validate_entry(entry: dict[str, Any], where: str = "instruments") -> None:
    """Raise ValueError (naming the key) on a malformed rates entry.

    Shorthand: {"bonds": "treasuries" | "corporates" | "all"} (optionally
    "symbols": [subset]). Explicit bond: {"symbol", "class": "bond",
    "coupon", "maturity_day", "rating"?, "frequency"?, "face"?, …} with
    maturity_day relative to the listing day. Treasury future: {"symbol",
    "class": "future", "underlying": <bond>, "expiry_day"?, …}.
    """
    if "bonds" in entry and not entry.get("symbol"):
        unknown = sorted(set(entry) - {"bonds", "symbols"})
        if unknown:
            raise ValueError(f"{where}: unknown bonds shorthand key(s) {unknown}")
        group = entry["bonds"]
        if group not in BOND_GROUPS:
            raise ValueError(f"{where}: bonds must be one of {sorted(BOND_GROUPS)}")
        for sym in entry.get("symbols") or []:
            if sym not in BOND_GROUPS[group]:
                raise ValueError(f"{where}: {sym!r} is not in the {group} group")
        return
    cls = entry.get("class") or entry.get("asset_class")
    keys = BOND_ENTRY_KEYS if cls == "bond" else FUTURE_ENTRY_KEYS
    unknown = sorted(set(entry) - keys)
    if unknown:
        raise ValueError(f"{where}: unknown {cls} key(s) {unknown} — "
                         f"allowed: {', '.join(sorted(keys))}")
    try:
        spec = entry_spec(entry, listing_day=0)
    except (KeyError, TypeError) as exc:
        raise ValueError(f"{where}: {entry.get('symbol')} needs {exc}") from None
    from plugins.instruments.spec import validate
    validate(spec)


def entry_spec(entry: dict[str, Any], listing_day: int) -> InstrumentSpec:
    """The spec for one explicit entry (bond or treasury future)."""
    cls = entry.get("class") or entry.get("asset_class")
    sym = str(entry["symbol"])
    if cls == "bond":
        std = BOND_TABLE.get(sym)
        return bond_spec(
            sym, str(entry.get("name") or (std[0] if std else sym)),
            coupon=float(entry["coupon"]),
            maturity_day=listing_day + int(entry["maturity_day"]),
            issue_day=listing_day, rating=str(entry.get("rating", "GOVT")),
            frequency=int(entry.get("frequency", 2)),
            face=float(entry.get("face", FACE)),
            curve=str(entry.get("curve", "USD")),
            tick_size=float(entry.get("tick_size", BOND_TICK)),
            day_count=str(entry.get("day_count", DAY_COUNT)))
    expiry = entry.get("expiry_day")
    extra = {}
    if entry.get("margin_pct") is not None:
        extra["margin_pct"] = float(entry["margin_pct"])
    return treasury_future_spec(
        sym, str(entry.get("name") or "10Y T-Note future"),
        underlying=str(entry.get("underlying", "UST10Y")),
        multiplier=float(entry.get("multiplier", 10.0)),
        tick_size=float(entry.get("tick_size", ZN_TICK)),
        expiry_day=None if expiry is None else listing_day + int(expiry),
        margin_model=str(entry.get("margin_model", "dv01_based")), **extra)


def expand(entries: list[dict[str, Any]], listing_day: int) -> list[InstrumentSpec]:
    """Specs for every rates entry, bonds first (futures read them)."""
    bonds_out: list[InstrumentSpec] = []
    futures_out: list[InstrumentSpec] = []
    seen: set[str] = set()
    for entry in entries:
        if not is_rates_entry(entry):
            continue
        if "bonds" in entry and not entry.get("symbol"):
            syms = entry.get("symbols") or BOND_GROUPS[entry["bonds"]]
            specs = [standard_bond(s, listing_day) for s in syms]
        else:
            specs = [entry_spec(entry, listing_day)]
        for spec in specs:
            if spec.symbol in seen:
                continue
            seen.add(spec.symbol)
            (bonds_out if is_bond(spec) else futures_out).append(spec)
    return bonds_out + futures_out


def scenario_entries(scenario: Any) -> list[dict[str, Any]]:
    """The scenario's rates entries."""
    return [dict(e) for e in (getattr(scenario, "instruments", None) or [])
            if is_rates_entry(e)]


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------

def coupon_cash(spec: InstrumentSpec) -> float:
    """Cash one bond pays on a coupon date: face × coupon / frequency (M24:
    a linker's real coupon × its index ratio)."""
    p = spec.params
    if p.get("linker"):
        import plugins.instruments.linkers as linkers
        return linkers.coupon_cash(spec)
    return float(p.get("face", FACE)) * float(p["coupon"]) / int(p.get("frequency", 2))


def is_coupon_day(spec: InstrumentSpec, day: int) -> bool:
    """True when `day` is on the bond's coupon schedule (maturity included),
    after its issue day."""
    p = spec.params
    period = bonds.coupon_period_days(int(p.get("frequency", 2)))
    mat = int(p["maturity_day"])
    return int(p.get("issue_day", 0)) < day <= mat and (mat - day) % period == 0


def rating_of(spec: InstrumentSpec, ms: Any = None) -> str:
    """The issuer's live rating (CreditState), else the spec's."""
    credit = getattr(ms, "credit", None) if ms is not None else None
    if credit is not None and spec.symbol in credit.ratings:
        return credit.ratings[spec.symbol]
    return str(spec.params.get("rating", "GOVT"))


def bond_analytics(spec: InstrumentSpec, ms: Any, day: int | None = None
                   ) -> dict[str, float] | None:
    """The §10.3 instrument_mark for a bond on the live curve:
    {yield, dv01, mod_duration, accrued, clean, dirty, spread_bp} plus
    rating_idx, day, next_coupon_day, days_to_maturity (and defaulted /
    recovery after a default). None when there is no curve to price on.
    """
    p = spec.params
    if p.get("linker"):                       # M24 §24.7: TIPS on the real curve
        import plugins.instruments.linkers as linkers
        return linkers.analytics(spec, ms, day)
    day = int(ms.day if day is None else day)
    mat = int(p["maturity_day"])
    rating = rating_of(spec, ms)
    base = {"rating_idx": float(RATINGS.index(rating)), "day": float(day),
            "days_to_maturity": float(max(0, mat - day))}
    recovery = (getattr(ms, "defaults", None) or {}).get(spec.symbol)
    if recovery is not None:
        px = 100.0 * float(recovery)
        return {"yield": 0.0, "dv01": 0.0, "mod_duration": 0.0, "accrued": 0.0,
                "clean": px, "dirty": px, "spread_bp": 0.0, **base,
                "defaulted": 1.0, "recovery": float(recovery)}
    if day >= mat:
        return {"yield": 0.0, "dv01": 0.0, "mod_duration": 0.0, "accrued": 0.0,
                "clean": 100.0, "dirty": 100.0, "spread_bp": 0.0, **base,
                "matured": 1.0}
    curves = getattr(ms, "curves", None) or {}
    curve = curves.get(str(p.get("curve", "USD")))
    if curve is None:
        return None
    credit = getattr(ms, "credit", None)
    # M21 §21.1: with issuers registered (credit_derivs_enabled) a bond adds
    # its issuer's add-ons; with none it is exactly credit.spread(rating).
    spread = credit.bond_spread_bp(spec.symbol, rating) if credit is not None else 0.0
    freq = int(p.get("frequency", 2))
    ncd = bonds.next_coupon_after(day, mat, freq)
    mark = bonds.bond_mark(curve, spread, float(p["coupon"]), freq, day, mat,
                           ncd, str(p.get("day_count", DAY_COUNT)))
    mark.update(base)
    mark["next_coupon_day"] = float(ncd)
    return mark


def accrued(spec: InstrumentSpec, ms: Any = None) -> float:
    """Accrued interest per 100 face today (0 after a default or maturity)."""
    ms = ms if ms is not None else _market()
    if ms is None or not is_bond(spec):
        return 0.0
    cached = (ms.marks or {}).get(spec.symbol)
    if cached is not None and int(cached.get("day", -1)) == int(ms.day):
        return float(cached.get("accrued", 0.0))
    if spec.symbol in (ms.defaults or {}):
        return 0.0
    p = spec.params
    mat = int(p["maturity_day"])
    if ms.day >= mat:
        return 0.0
    freq = int(p.get("frequency", 2))
    try:
        ncd = bonds.next_coupon_after(int(ms.day), mat, freq)
        return bonds.accrued_interest(float(p["coupon"]), freq, int(ms.day), ncd,
                                      str(p.get("day_count", DAY_COUNT)))
    except ValueError:
        return 0.0


def fill_cash(spec: InstrumentSpec, price: float, qty: int, market: Any = None) -> float:
    """Dirty cash for `qty` bonds at clean `price`: (P + AI) / 100 × face × qty."""
    face = float(spec.params.get("face", FACE))
    cash = bonds.dirty_cash(float(price), accrued(spec, market), face, qty)
    if spec.params.get("linker"):             # M24: invoice = (P + AI) × IR
        import plugins.instruments.linkers as linkers
        cash *= linkers.ir_of(spec, market)
    return cash


def position_value(spec: InstrumentSpec, qty: int, avg_cost: float, mark: float) -> float:
    """A held bond is worth its dirty value: qty × (mark + AI) × multiplier
    (M24: a linker × its index ratio)."""
    if spec.params.get("linker"):
        import plugins.instruments.linkers as linkers
        return qty * (mark + accrued(spec)) * spec.multiplier * linkers.ir_of(spec)
    return qty * (mark + accrued(spec)) * spec.multiplier


def dv01_per_unit(spec: InstrumentSpec, ms: Any = None) -> float:
    """$ change per +1bp DV01 of ONE unit (bond or contract), sign: long
    duration > 0. dv01 per 100 face × multiplier (= face / 100 for a bond;
    a ZN contract carries its deliverable's DV01 on the same $1,000 face).
    """
    ms = ms if ms is not None else _market()
    if ms is None:
        return 0.0
    sym = spec.underlying if is_treasury_future(spec) else spec.symbol
    mark = (ms.marks or {}).get(sym or "")
    if not mark:
        return 0.0
    return float(mark.get("dv01", 0.0)) * spec.multiplier


# ---------------------------------------------------------------------------
# Pricers
# ---------------------------------------------------------------------------

def make_bond_price_fn(symbol: str, registry: "ArenaRegistry | None" = None) -> Callable:
    """Pricer for one bond: the clean model price on the live curve + spread.

    Also refreshes the MarketState's instrument_mark cache for the symbol,
    so snapshots, the DV01 limit and the broker read one consistent set of
    analytics per tick.
    """
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        reg = registry if registry is not None else _registry()
        ms = params.get("market") or _market()
        spec = reg.spec_for(symbol)
        if ms is None or not is_bond(spec):
            return prev_price
        mark = bond_analytics(spec, ms)
        if mark is None:
            return prev_price
        ms.marks[symbol] = mark
        return mark["clean"]

    price_fn.__name__ = f"bond_{symbol}"
    return price_fn


def future_analytics(spec: InstrumentSpec, ms: Any, und_clean: float,
                     und_spec: InstrumentSpec | None) -> dict[str, float] | None:
    """ZN's mark and inputs: UST_clean × (1 + r3M·τ) − 100·coupon·τ."""
    curve = (getattr(ms, "curves", None) or {}).get(spec.currency)
    if curve is None or not und_clean or und_spec is None:
        return None
    r3m = curve.zero(0.25)
    if spec.expiry_day is not None:
        tau = max(0, int(spec.expiry_day) - int(ms.day)) / bonds.DAYS_PER_YEAR
    else:
        tau = 0.25
    coupon = float(und_spec.params["coupon"])
    mark = bonds.treasury_future_mark(float(und_clean), r3m, coupon, tau)
    und = (ms.marks or {}).get(und_spec.symbol) or {}
    return {"mark": mark, "underlying_clean": float(und_clean), "r_3m": r3m,
            "tau": tau, "days_to_expiry": tau * bonds.DAYS_PER_YEAR,
            "dv01": float(und.get("dv01", 0.0)), "day": float(ms.day)}


def make_future_price_fn(symbol: str, registry: "ArenaRegistry | None" = None) -> Callable:
    """Pricer for a treasury future, from its underlying's model price this
    tick (registered with a higher tick_order than the bond)."""
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        reg = registry if registry is not None else _registry()
        ms = params.get("market") or _market()
        spec = reg.spec_for(symbol)
        if ms is None or not is_treasury_future(spec) or not spec.underlying:
            return prev_price
        und_spec = reg.spec_for(spec.underlying)
        out = future_analytics(spec, ms, reg.prices.get(spec.underlying, 0.0),
                               und_spec)
        if out is None:
            return prev_price
        ms.marks[symbol] = out
        return out["mark"]

    price_fn.__name__ = f"tfuture_{symbol}"
    return price_fn


def make_price_fn(spec: InstrumentSpec, registry: "ArenaRegistry | None" = None) -> Callable:
    """The pricer for any rates spec."""
    if is_treasury_future(spec):
        return make_future_price_fn(spec.symbol, registry)
    return make_bond_price_fn(spec.symbol, registry)


def tick_order(spec: InstrumentSpec) -> int:
    """Bonds price before the futures that read them."""
    return 2 if is_treasury_future(spec) else 1


def color(symbol: str) -> str:
    """Dashboard colour."""
    return COLORS.get(symbol, "#a78bfa")


def model_price(spec: InstrumentSpec, ms: Any,
                registry: "ArenaRegistry | None" = None) -> float | None:
    """Today's model price for a spec (the listing's base price)."""
    if is_bond(spec):
        mark = bond_analytics(spec, ms)
        if mark is None:
            return None
        ms.marks[spec.symbol] = mark
        return mark["clean"]
    reg = registry if registry is not None else _registry()
    und_spec = reg.spec_for(spec.underlying or "")
    und = (ms.marks or {}).get(spec.underlying or "") or {}
    out = future_analytics(spec, ms, und.get("clean") or reg.prices.get(
        spec.underlying or "", 0.0), und_spec)
    if out is None:
        return None
    ms.marks[spec.symbol] = out
    return out["mark"]


def snapshot_mark(spec: InstrumentSpec, ms: Any, mid: float, mark: float
                  ) -> dict[str, float]:
    """BookSnapshot.instrument_mark for a rates symbol (rounded), with the
    venue book's basis to the model (mid − model price)."""
    cached = (getattr(ms, "marks", None) or {}).get(spec.symbol)
    if not cached:
        return {}
    out = {k: round(float(v), 8) for k, v in cached.items()}
    model = cached.get("clean", cached.get("mark", 0.0))
    out["basis"] = round(float(mid) - float(model), 6)
    out["venue_mark"] = round(float(mark), 6)
    return out


def unregister_all(registry: Any) -> None:
    """Remove every rates instrument from `registry` (tests)."""
    for sym in list(registry.securities):
        spec = registry.spec_for(sym)
        if sym in all_symbols() or is_rates(spec):
            registry.unregister_security(sym)


def finite(x: float) -> bool:
    """math.isfinite, tolerant of non-numbers."""
    try:
        return math.isfinite(float(x))
    except (TypeError, ValueError):
        return False
