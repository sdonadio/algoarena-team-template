"""FX-week listings (M11): the FX market plus the EUR index future.

docs/MULTI_ASSET_IMPLEMENTATION.md §11.2. This module is the seam between the
pure FX class module (plugins/instruments/fx.py) and the exchange: it turns a
scenario's `instruments` block (or the FX_SECURITIES env toggle) into
registry entries and venue listings, owns the curve interface forwards and
the Bund price off, and publishes each FX-week instrument's
BookSnapshot.instrument_mark.

What it lists
-------------
* FX spot pairs and crosses, and FX outright forwards (class fx), from
  explicit entries ``{"symbol": "EURUSD", "class": "fx"}``, forward entries
  ``{"symbol": "FXFWD_EURUSD_3M", "class": "fx", "pair_kind": "forward",
  "pair": "EURUSD", "expiry_day": 63}``, or the shorthand
  ``{"fx": ["EURUSD", "USDJPY", ...]}``.
* ``SX5E1`` — a EUR index future (multiplier 10 EUR, pct_of_notional 0.08)
  on the unlisted spot series ``SX5E_SPOT`` (anchored to ``^STOXX50E``),
  priced by cost of carry on the EUR curve: F = S · e^{z_EUR(τ) τ}. Its
  ``expiry_day`` is relative to the listing day, on M10's day clock.

The week's EUR bond (``BUND10Y``, an explicit ``{"class": "bond", "curve":
"EUR"}`` entry) is NOT listed here: M10's bond machinery lists and values it
(plugins/instruments/rates_integration.py — dirty cash, coupons, DV01) with
``currency = curve = "EUR"``, on the EUR curve the scenario ``curves`` block
installs on the shared MarketState. Everything EUR reaches the USD score
through the FX ledger.

Curves
------
``curves_for(server, params)`` → ``{ccy: ZeroCurve}``: M10's live
MarketState curves (``params["market"]`` inside a pricer, else
``server.market_state``), over flat curves from ``config.FX_FLAT_RATES`` for
any currency the MarketState does not carry (an FX week without
``rates_enabled`` has no curves at all).
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
from typing import TYPE_CHECKING, Any, Callable

import exchange.config as config
import plugins.instruments.fx as fx
from plugins.instruments.fx_math import BASE, PAIRS
from plugins.instruments.spec import InstrumentSpec, future_spec

if TYPE_CHECKING:
    from plugins import ArenaRegistry

logger = logging.getLogger(__name__)

SX5E_SPOT = "SX5E_SPOT"
SX5E_FEED = "^STOXX50E"
SX5E_BASE = 5_000.0
SX5E_SIGMA = 0.18
FOREIGN_SYMBOLS: tuple[str, ...] = ("SX5E1",)
FOREIGN_COLOR = {"SX5E1": "#38bdf8", SX5E_SPOT: "#38bdf8"}

# Keys the foreign entries may override (the week_f1 schema).
FOREIGN_KEYS: frozenset[str] = frozenset({
    "symbol", "class", "asset_class", "currency", "underlying", "multiplier",
    "tick_size", "margin_model", "margin_pct", "expiry_day", "expiry_tick",
    "base_price", "name"})

_flat_cache: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# Which entries are ours
# ---------------------------------------------------------------------------

def is_fx_entry(entry: dict[str, Any]) -> bool:
    cls = entry.get("class") or entry.get("asset_class")
    return cls == "fx" or ("fx" in entry and not entry.get("symbol"))


def is_foreign_entry(entry: dict[str, Any]) -> bool:
    return entry.get("symbol") in FOREIGN_SYMBOLS


def scenario_entries(scenario: Any) -> list[dict[str, Any]]:
    """The scenario's FX-week entries (fx class, fx shorthand, SX5E1).
    Bond entries (BUND10Y) are M10's (rates_integration.scenario_entries)."""
    return [dict(e) for e in (getattr(scenario, "instruments", None) or [])
            if isinstance(e, dict) and (is_fx_entry(e) or is_foreign_entry(e))]


def default_entries() -> list[dict[str, Any]]:
    """FX_SECURITIES=true at boot: every pair, the EURUSD 3M forward and
    SX5E1 (a EUR bond needs a rates week: M10 lists it)."""
    out: list[dict[str, Any]] = [{"fx": list(fx.ALL_PAIRS)}]
    out.append({"symbol": fx.forward_symbol("EURUSD"), "class": "fx",
                "pair_kind": "forward", "pair": "EURUSD", "expiry_day": 63})
    out.append({"symbol": "SX5E1", "class": "future"})
    return out


def validate_entry(entry: dict[str, Any], where: str = "instruments") -> None:
    """Raise ValueError for a malformed FX-week entry (naming the key)."""
    if "fx" in entry and not entry.get("symbol"):
        fx.validate_shorthand(entry, where)
    elif is_foreign_entry(entry):
        unknown = sorted(set(entry) - FOREIGN_KEYS)
        if unknown:
            raise ValueError(f"{where}: unknown key(s) {unknown} for "
                             f"{entry['symbol']}")
        if entry.get("currency", "EUR") != "EUR":
            raise ValueError(f"{where}: {entry['symbol']} is a EUR instrument")
    else:
        fx.validate_entry(entry, where)


# ---------------------------------------------------------------------------
# Curves
# ---------------------------------------------------------------------------

def flat_curves() -> dict[str, Any]:
    """{ccy: flat ZeroCurve} from config.FX_FLAT_RATES (cached)."""
    from plugins.curves.rates import ZeroCurve
    key = json.dumps(config.FX_FLAT_RATES, sort_keys=True)
    if _flat_cache.get("key") != key:
        _flat_cache["key"] = key
        _flat_cache["curves"] = {
            ccy: ZeroCurve(ccy, {"3M": float(r), "30Y": float(r)})
            for ccy, r in config.FX_FLAT_RATES.items()}
    return _flat_cache["curves"]


def curves_for(server: Any = None, params: dict | None = None) -> dict[str, Any]:
    """{ccy: ZeroCurve}: M10's live MarketState curves over flat fallbacks."""
    market = (params or {}).get("market")
    if market is None and server is not None:
        market = getattr(server, "market_state", None)
    if market is None:
        from plugins import arena
        market = getattr(arena, "market_state", None)
    live = getattr(market, "curves", None) if market is not None else None
    if not live:
        return flat_curves()
    out = dict(flat_curves())
    out.update(live)
    return out


# ---------------------------------------------------------------------------
# Base prices
# ---------------------------------------------------------------------------

def _base_price_override(symbol: str) -> float | None:
    """data/base_prices.json value (scripts/sync_base_prices.py), if any."""
    path = os.environ.get(
        "BASE_PRICES_PATH",
        str(pathlib.Path(__file__).resolve().parents[2] / "data" / "base_prices.json"))
    try:
        with open(path) as f:
            px = json.load(f).get(symbol)
    except (OSError, ValueError, AttributeError):
        return None
    return float(px) if isinstance(px, (int, float)) and px > 0 else None


def anchor_base(pair: str, scenario: Any = None) -> float:
    """Opening level of a USD pair: scenario `fx` > base_prices.json > table."""
    anchors = getattr(scenario, "fx", None) or {}
    if anchors.get(pair):
        return float(anchors[pair])
    return _base_price_override(pair) or fx.SPOT_TABLE[pair][2]


# ---------------------------------------------------------------------------
# Foreign instruments: SX5E1 (the EUR bond is M10's)
# ---------------------------------------------------------------------------

def sx5e_spec(entry: dict[str, Any] | None = None,
              listing_day: int = 0) -> InstrumentSpec:
    """SX5E1: EUR index future on SX5E_SPOT (multiplier 10 EUR, 8% margin),
    expiring `expiry_day` days after `listing_day` on the day clock."""
    e = dict(entry or {})
    day = e.get("expiry_day", 63)
    tick = e.get("expiry_tick")          # explicit only (tests); else the day clock
    params: dict[str, Any] = {
        "margin_pct": float(e.get("margin_pct", 0.08)),
        "settle_every_ticks": config.FUTURES_SETTLE_TICKS,
        "carry_curve": "EUR", "fx_week": True}
    if tick is not None:
        params["expiry_tick"] = int(tick)
    return future_spec(
        "SX5E1", str(e.get("name") or "Euro Stoxx 50 future"),
        underlying=str(e.get("underlying") or SX5E_SPOT),
        multiplier=float(e.get("multiplier", 10.0)),
        tick_size=float(e.get("tick_size", 1.0)),
        margin_model=str(e.get("margin_model") or "pct_of_notional"),
        expiry_day=int(listing_day) + int(day) if day is not None else None,
        currency="EUR", **params)


def sx5e_price(spec: InstrumentSpec, spot: float, curves: dict[str, Any],
               server: Any = None) -> float:
    """Cost of carry on the EUR curve: F = S · e^{z_EUR(τ) τ}."""
    import math
    t = fx.tau(spec, server)
    z = curves[spec.params.get("carry_curve", "EUR")].zero(t)
    return spot * math.exp(z * t)


def _make_sx5e_fn(symbol: str, registry: "ArenaRegistry | None" = None) -> Callable:
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        from plugins import arena
        reg = registry if registry is not None else arena
        spec = reg.spec_for(symbol)
        spot = reg.prices.get(spec.underlying) if spec is not None else None
        if not spot or spot <= 0:
            return prev_price
        return sx5e_price(spec, spot, curves_for(fx.clock(), params))
    price_fn.__name__ = f"fx_week_{symbol}"
    return price_fn


def register_sx5e_spot(registry: "ArenaRegistry") -> str:
    """Register SX5E_SPOT as an unlisted series (idempotent)."""
    import plugins.securities.defaults as securities
    if SX5E_SPOT not in registry.securities:
        base = _base_price_override(SX5E_SPOT) or SX5E_BASE
        registry.register_security(
            SX5E_SPOT, "Euro Stoxx 50 index", "index", base,
            FOREIGN_COLOR[SX5E_SPOT],
            securities.make_fundamental(SX5E_SPOT, sigma=SX5E_SIGMA),
            vol=SX5E_SIGMA, listed=False)
    return SX5E_SPOT


# ---------------------------------------------------------------------------
# Expansion, pricers, registration
# ---------------------------------------------------------------------------

def expand(entries: list[dict[str, Any]],
           listing_day: int = 0) -> list[InstrumentSpec]:
    """Specs for a list of FX-week entries, de-duplicated, anchors first.

    `listing_day` (the venue's day_index at listing) dates the forwards."""
    specs: dict[str, InstrumentSpec] = {}
    for e in entries:
        validate_entry(e)
        if "fx" in e and not e.get("symbol"):
            for pair in e["fx"]:
                specs.setdefault(pair, fx.spot_spec(pair))
        elif e.get("symbol") == "SX5E1":
            specs["SX5E1"] = sx5e_spec(e, listing_day)
        else:
            spec = fx.expand_entry(e, listing_day)
            specs[spec.symbol] = spec
    # A cross or a forward needs its legs priced: list the anchors it reads.
    for spec in list(specs.values()):
        pair = spec.params.get("pair", spec.symbol)
        needs = ()
        if fx.is_forward(spec) or fx.is_ndf(spec):           # M16: NDFs
            needs = (pair,)
        elif spec.asset_class == "fx" and fx.is_cross(pair):
            from plugins.instruments.fx_math import CROSS_LEGS
            needs = CROSS_LEGS[pair][:2]
        for leg in needs:
            specs.setdefault(leg, fx.spot_spec(leg))
    return sorted(specs.values(), key=lambda s: (tick_order(s), s.symbol))


def tick_order(spec: InstrumentSpec) -> int:
    if spec.asset_class == "fx":
        return fx.tick_order(spec)
    return 2


def handles(spec: InstrumentSpec | None) -> bool:
    """True for every instrument this module lists and prices."""
    return spec is not None and (spec.asset_class == "fx"
                                 or spec.symbol in FOREIGN_SYMBOLS)


def pricer_for(spec: InstrumentSpec,
               registry: "ArenaRegistry | None" = None) -> Callable:
    if spec.asset_class == "fx":
        return fx.pricer_for(spec, registry)
    return _make_sx5e_fn(spec.symbol, registry)


def color(spec: InstrumentSpec) -> str:
    if spec.asset_class == "fx":
        return fx.color(spec)
    return FOREIGN_COLOR.get(spec.symbol, "#a78bfa")


def base_price(spec: InstrumentSpec, registry: "ArenaRegistry",
               scenario: Any = None, server: Any = None) -> float:
    """The opening level of `spec` from what is already registered."""
    curves = curves_for(server)
    if spec.asset_class == "fx":
        pair = spec.params.get("pair", spec.symbol)
        if fx.is_forward(spec) or fx.is_ndf(spec):
            spot = registry.prices.get(pair) or anchor_base(pair, scenario)
            return fx.forward_price(spec, spot, curves, server)
        if fx.is_cross(pair):
            from plugins.instruments.fx_math import cross_mid, CROSS_LEGS
            l1, l2, _ = CROSS_LEGS[pair]
            legs = {leg: registry.prices.get(leg) or anchor_base(leg, scenario)
                    for leg in (l1, l2)}
            return cross_mid(pair, legs, float(spec.params.get("basis", 0.0)))
        return anchor_base(pair, scenario)
    spot = registry.prices.get(spec.underlying) or SX5E_BASE
    return sx5e_price(spec, spot, curves, server)


def register(registry: "ArenaRegistry", spec: InstrumentSpec,
             scenario: Any = None, server: Any = None
             ) -> tuple[InstrumentSpec, Callable, float, str, int]:
    """Register one spec on `registry` (idempotent for an identical spec).

    Returns (spec, price_fn, base_price, colour, tick_order) for the caller
    to list on its venue.
    """
    if spec.symbol == "SX5E1":
        register_sx5e_spot(registry)
    order = tick_order(spec)
    col = color(spec)
    if registry.spec_for(spec.symbol) == spec:
        fn = registry.securities[spec.symbol]["price_fn"]
        base = registry.prices.get(spec.symbol) or base_price(
            spec, registry, scenario, server)
        return spec, fn, base, col, order
    base = round(base_price(spec, registry, scenario, server), 8)
    fn = pricer_for(spec, registry)
    registry.register_instrument(spec, fn, base_price=base, color=col,
                                 tick_order=order)
    return spec, fn, base, col, order


def all_symbols() -> tuple[str, ...]:
    return (fx.ALL_PAIRS + (fx.forward_symbol("EURUSD"),)
            + FOREIGN_SYMBOLS + (SX5E_SPOT,))


def unregister_all(registry: "ArenaRegistry") -> None:
    """Remove every FX-week series and instrument from `registry` (tests)."""
    for sym in list(registry.securities):
        spec = registry.spec_for(sym)
        if sym in all_symbols() or (spec is not None and handles(spec)):
            registry.unregister_security(sym)
    fx.set_clock(None)


def ensure_registered(server: Any, scenario: Any = None) -> list[str]:
    """Register and list every FX-week instrument the scenario names.

    Called when a scenario with `fx_enabled` is applied, and at boot when
    FX_SECURITIES is set. Idempotent per symbol. Also seeds the venue's FX
    ledger from the anchors (so a EUR balance converts from the first fill).
    Curves come from M10's MarketState (rates_enabled). Returns the newly
    listed symbols.
    """
    fx.set_clock(server)
    entries = (scenario_entries(scenario) if scenario is not None
               else default_entries())
    if not entries:
        return []
    listed: list[str] = []
    for spec in expand(entries, fx._day_index(server)):
        if spec.symbol in server.books:
            continue
        spec, fn, base, col, order = register(server.registry, spec,
                                              scenario, server)
        server._list_instrument(spec, fn, base, col, tick_order=order,
                                register=False)
        if spec.symbol == "SX5E1":
            server._ensure_series_engine(SX5E_SPOT)
        listed.append(spec.symbol)
    seed_ledger(server)
    if listed:
        logger.info("FX LISTED  %s", ", ".join(listed))
    return listed


def prepare_restore(server: Any, spec: InstrumentSpec) -> int:
    """Season restore of one FX-week listing: what it needs before
    ExchangeServer._list_instrument re-registers it. Returns its tick_order."""
    fx.set_clock(server)
    if spec.symbol == "SX5E1":
        register_sx5e_spot(server.registry)
        server._ensure_series_engine(SX5E_SPOT)
    return tick_order(spec)


def seed_ledger(server: Any) -> None:
    """Set every listed anchor's rate now (before the first tick)."""
    for pair in fx.SPOT_TABLE:
        if pair in server.books:
            px = server.ref_prices.get(pair) or server.registry.prices.get(pair)
            if px:
                server.fx.set_from_pair(pair, px)


# ---------------------------------------------------------------------------
# BookSnapshot.instrument_mark
# ---------------------------------------------------------------------------

def instrument_mark(server: Any, spec: InstrumentSpec, mid: float,
                    mark: float) -> dict[str, float]:
    """Class analytics for an FX-week instrument; {} for anything else.

    instrument_mark is dict[str, float] on the wire, so the currency codes
    (base_ccy / quote_ccy) are not repeated here: they are in the spec's
    params (SecurityDef.instrument).

    * FX spot / cross: {pip, lot, basis, book_basis_pips}
    * FX forward:      {spot, forward_points, days_to_expiry, z_dom, z_for}
    * SX5E1:           {spot, days_to_expiry, basis}
    (BUND10Y's is M10's bond mark: rates_integration.snapshot_mark.)
    """
    if not handles(spec):
        return {}
    try:
        if spec.asset_class == "fx":
            pip = float(spec.tick_size)
            if fx.is_ndf(spec):                                 # M16
                spot = float(server.ref_prices.get(spec.underlying) or 0.0)
                return {"spot": round(spot, 6),
                        "forward_points": round((float(mark) - spot) / pip, 4),
                        "days_to_expiry": round(fx.tau(spec, server) * 252.0, 4),
                        "usd_per_lot": float(spec.multiplier)}
            if fx.is_forward(spec):
                spot = float(server.ref_prices.get(spec.underlying) or 0.0)
                curves = curves_for(server)
                t = fx.tau(spec, server)
                return {
                    "spot": round(spot, 6),
                    "forward_points": round((float(mark) - spot) / pip, 4),
                    "days_to_expiry": round(t * 252.0, 4),
                    "z_dom": round(curves[spec.params["quote_ccy"]].zero(t), 6),
                    "z_for": round(curves[spec.params["base_ccy"]].zero(t), 6),
                }
            return {"pip": pip, "lot": float(spec.multiplier),
                    "basis": float(spec.params.get("basis", 0.0)),
                    "book_basis_pips": round((float(mid) - float(mark)) / pip, 4)}
        spot = float(server.registry.prices.get(spec.underlying) or 0.0)
        return {"spot": round(spot, 4),
                "days_to_expiry": round(fx.days_to_expiry(spec, server), 4),
                "basis": round(float(mid) - float(mark), 6)}
    except Exception:                 # analytics must never break a snapshot
        logger.exception("instrument_mark for %s failed", spec.symbol)
        return {}


__all__ = ["ensure_registered", "curves_for", "instrument_mark", "handles",
           "pricer_for", "unregister_all",
           "BASE", "PAIRS"]
