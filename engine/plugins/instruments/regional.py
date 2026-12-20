"""World-market listings (M14 §14.2): the Tokyo and London names.

docs/MULTI_ASSET_IMPLEMENTATION.md §14.2. The seam between a regions week's
`instruments` block and the venue, in the style of fx_integration.py:

| symbol      | region | ccy | what | tick / lot / multiplier | feed |
|-------------|--------|-----|------|------------------------|------|
| `SONY`      | TOKYO  | JPY | cash equity (home listing) | 1 JPY / lot 100 | `6758.T` |
| `SONY_US`   | US     | USD | ADR, 1 share per ADR | 0.01 | `SONY` (fair = SONY / USDJPY) |
| `N225_1`    | TOKYO  | JPY | Nikkei 225 future on `N225_SPOT` | 5 JPY, ×100 | `^N225` |
| `FTSE100_1` | LONDON | GBP | FTSE 100 future on `FTSE100_SPOT` | 0.5 GBP, ×10 | `^FTSE` |

Pricing:

* SONY walks its own shared fundamental (like every equity).
* SONY_US is DERIVED: fundamental = SONY × adr_ratio ÷ USDJPY × (1 +
  adr_basis), off the shared SONY fundamental and the USDJPY pair (its
  fundamental if listed, else the scenario `fx` anchor) — `tick_order` 3, so
  it is priced after both. When Tokyo is shut the SONY venue mark freezes,
  but this fair keeps moving with USDJPY and any news on SONY's
  fundamental, which is exactly the gap SONY_US shows at the US open.
* The index futures are cost of carry on their currency's curve,
  F = S · e^{z(τ) τ} (M11's SX5E1 model), on unlisted `<INDEX>_SPOT` series
  that calendar ramps (region_shock) drive.

`lot_size` 100 on SONY is carried in the spec for the student but, like
every lot_size in M8–M13, not enforced at order entry (quantity is shares).
"""

from __future__ import annotations

import logging
import math
from typing import TYPE_CHECKING, Any, Callable

import exchange.config as config
from plugins.instruments.spec import InstrumentSpec, future_spec

if TYPE_CHECKING:
    from plugins import ArenaRegistry

logger = logging.getLogger(__name__)

# symbol → static terms (name, region, currency, base, sigma, colour)
EQUITIES: dict[str, dict[str, Any]] = {
    "SONY": {"name": "Sony Group (Tokyo)", "region": "TOKYO", "currency": "JPY",
             "tick_size": 1.0, "lot_size": 100, "base": 3_500.0, "sigma": 0.30,
             "color": "#fb7185"},
}
ADRS: dict[str, dict[str, Any]] = {
    "SONY_US": {"name": "Sony Group ADR (NYSE)", "underlying": "SONY",
                "fx_pair": "USDJPY", "adr_ratio": 1.0, "adr_basis": 0.0,
                "tick_size": 0.01, "color": "#fda4af"},
}
INDEX_FUTURES: dict[str, dict[str, Any]] = {
    "N225_1": {"name": "Nikkei 225 future", "region": "TOKYO", "currency": "JPY",
               "underlying": "N225_SPOT", "multiplier": 100.0, "tick_size": 5.0,
               "margin_pct": 0.08, "expiry_day": 63, "color": "#f43f5e"},
    "FTSE100_1": {"name": "FTSE 100 future", "region": "LONDON", "currency": "GBP",
                  "underlying": "FTSE100_SPOT", "multiplier": 10.0,
                  "tick_size": 0.5, "margin_pct": 0.08, "expiry_day": 63,
                  "color": "#818cf8"},
}
# Unlisted index series the futures are priced from.
SPOTS: dict[str, dict[str, Any]] = {
    "N225_SPOT": {"name": "Nikkei 225 index", "base": 39_000.0, "sigma": 0.20,
                  "region": "TOKYO", "color": "#f43f5e"},
    "FTSE100_SPOT": {"name": "FTSE 100 index", "base": 8_300.0, "sigma": 0.15,
                     "region": "LONDON", "color": "#818cf8"},
}
SYMBOLS: tuple[str, ...] = tuple(EQUITIES) + tuple(ADRS) + tuple(INDEX_FUTURES)
FEED_TICKERS: dict[str, str] = {"SONY": "6758.T", "SONY_US": "SONY",
                                "N225_SPOT": "^N225", "FTSE100_SPOT": "^FTSE"}

# M14's own tables, restored by restore_tables() when a world week ends.
_M14_TABLES: dict[str, dict[str, Any]] = {
    "EQUITIES": dict(EQUITIES), "INDEX_FUTURES": dict(INDEX_FUTURES),
    "SPOTS": dict(SPOTS), "FEED_TICKERS": dict(FEED_TICKERS)}


def extend(*, equities: dict[str, dict[str, Any]] | None = None,
           index_futures: dict[str, dict[str, Any]] | None = None,
           spots: dict[str, dict[str, Any]] | None = None,
           feeds: dict[str, str] | None = None) -> None:
    """Merge world-market tables into this module's (M16 §16.4).

    Called by exchange/world.py at WORLD-WEEK CONFIGURE time, never at import,
    so M14's tables are unchanged with the flag off. Idempotent."""
    global SYMBOLS
    EQUITIES.update({k: dict(v) for k, v in (equities or {}).items()})
    INDEX_FUTURES.update({k: dict(v) for k, v in (index_futures or {}).items()})
    SPOTS.update({k: dict(v) for k, v in (spots or {}).items()})
    FEED_TICKERS.update(feeds or {})
    SYMBOLS = tuple(EQUITIES) + tuple(ADRS) + tuple(INDEX_FUTURES)


def restore_tables() -> None:
    """Back to M14's tables (a world week ended; tests)."""
    global SYMBOLS
    for name, table in (("EQUITIES", EQUITIES), ("INDEX_FUTURES", INDEX_FUTURES),
                        ("SPOTS", SPOTS), ("FEED_TICKERS", FEED_TICKERS)):
        table.clear()
        table.update(_M14_TABLES[name])
    SYMBOLS = tuple(EQUITIES) + tuple(ADRS) + tuple(INDEX_FUTURES)


# Keys a regional entry may carry (week_w1 schema).
ENTRY_KEYS: frozenset[str] = frozenset({
    "symbol", "class", "asset_class", "name", "region", "currency",
    "tick_size", "lot_size", "underlying", "adr_ratio", "adr_basis",
    "multiplier", "margin_model", "margin_pct", "expiry_day", "expiry_tick",
    "base_price"})


# ---------------------------------------------------------------------------
# Which entries / specs are ours
# ---------------------------------------------------------------------------

def is_entry(entry: dict[str, Any]) -> bool:
    """True for a scenario entry this module lists."""
    return isinstance(entry, dict) and entry.get("symbol") in SYMBOLS


def handles(spec: InstrumentSpec | None) -> bool:
    return spec is not None and bool(spec.params.get("regional"))


def is_adr(spec: InstrumentSpec | None) -> bool:
    return spec is not None and spec.asset_class == "equity" \
        and "adr_ratio" in spec.params


def scenario_entries(scenario: Any) -> list[dict[str, Any]]:
    return [dict(e) for e in (getattr(scenario, "instruments", None) or [])
            if is_entry(e)]


def validate_entry(entry: dict[str, Any], where: str = "instruments") -> None:
    """Raise ValueError for a malformed regional entry (naming the key)."""
    from exchange.regions import validate_region
    sym = entry.get("symbol")
    unknown = sorted(set(entry) - ENTRY_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown key(s) {unknown} for {sym}")
    cls = entry.get("class") or entry.get("asset_class")
    want = "future" if sym in INDEX_FUTURES else "equity"
    if cls != want:
        raise ValueError(f"{where}: {sym} is class {want!r}, not {cls!r}")
    if "region" in entry:
        validate_region(entry["region"], where)
    terms = {**EQUITIES, **ADRS, **INDEX_FUTURES}[sym]
    ccy = entry.get("currency", terms.get("currency", "USD"))
    if ccy != terms.get("currency", "USD"):
        raise ValueError(f"{where}: {sym} is a {terms.get('currency', 'USD')} "
                         f"instrument, not {ccy}")
    for key in ("tick_size", "multiplier", "margin_pct", "adr_ratio"):
        if key in entry and not float(entry[key]) > 0:
            raise ValueError(f"{where}: {sym} {key} must be > 0")
    if "adr_basis" in entry and not -0.5 < float(entry["adr_basis"]) < 0.5:
        raise ValueError(f"{where}: {sym} adr_basis must be in (-0.5, 0.5)")


def validate_region_key(entry: dict[str, Any], where: str) -> None:
    """Any instrument entry may name a `region`; it must be a known one."""
    if isinstance(entry, dict) and "region" in entry:
        from exchange.regions import validate_region
        validate_region(entry["region"], where)


# ---------------------------------------------------------------------------
# Specs
# ---------------------------------------------------------------------------

def spec_for(entry: dict[str, Any], listing_day: int = 0) -> InstrumentSpec:
    """The InstrumentSpec of one regional entry."""
    e = dict(entry)
    sym = str(e["symbol"])
    if sym in EQUITIES:
        t = EQUITIES[sym]
        params: dict[str, Any] = {"regional": True, "no_grant": True}
        settlement = "cash_t0"
        if t.get("world"):                       # M16 world listing (§16.4)
            params["world"] = True
            for key in ("connect", "limit_mode"):
                if t.get(key):
                    params[key] = t[key]
            n = int(t.get("settle_days") or 0)
            if n > 0:                            # §16.6 T+N cash
                settlement = "cash_tn"
                params["settle_days"] = n
        return InstrumentSpec(
            sym, str(e.get("name") or t["name"]), "equity",
            currency=t["currency"], tick_size=float(e.get("tick_size", t["tick_size"])),
            lot_size=int(e.get("lot_size", t["lot_size"])),
            region=str(e.get("region", t["region"])).upper(),
            settlement=settlement, params=params)
    if sym in ADRS:
        t = ADRS[sym]
        return InstrumentSpec(
            sym, str(e.get("name") or t["name"]), "equity", currency="USD",
            tick_size=float(e.get("tick_size", t["tick_size"])),
            underlying=str(e.get("underlying") or t["underlying"]),
            region=str(e.get("region", "US")).upper(),
            params={"regional": True, "no_grant": True,
                    "adr_ratio": float(e.get("adr_ratio", t["adr_ratio"])),
                    "adr_basis": float(e.get("adr_basis", t["adr_basis"])),
                    "fx_pair": t["fx_pair"]})
    t = INDEX_FUTURES[sym]
    day = e.get("expiry_day", t["expiry_day"])
    params: dict[str, Any] = {
        "regional": True, "margin_pct": float(e.get("margin_pct", t["margin_pct"])),
        "settle_every_ticks": config.FUTURES_SETTLE_TICKS,
        "carry_curve": t["currency"]}
    if e.get("expiry_tick") is not None:
        params["expiry_tick"] = int(e["expiry_tick"])
    spec = future_spec(
        sym, str(e.get("name") or t["name"]),
        underlying=str(e.get("underlying") or t["underlying"]),
        multiplier=float(e.get("multiplier", t["multiplier"])),
        tick_size=float(e.get("tick_size", t["tick_size"])),
        margin_model=str(e.get("margin_model") or "pct_of_notional"),
        expiry_day=int(listing_day) + int(day) if day is not None else None,
        currency=t["currency"], **params)
    import dataclasses
    return dataclasses.replace(spec, region=str(e.get("region", t["region"])).upper())


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------

def _base_override(symbol: str) -> float | None:
    from plugins.instruments.fx_integration import _base_price_override
    return _base_price_override(symbol)


def fx_mid(pair: str, prices: dict[str, float], scenario: Any = None) -> float:
    """A USD pair's level from `prices`, else its scenario / table anchor."""
    px = prices.get(pair)
    if px and px > 0:
        return float(px)
    from plugins.instruments.fx_integration import anchor_base
    return float(anchor_base(pair, scenario))


def adr_fair(spec: InstrumentSpec, *price_maps: dict[str, float],
             scenario: Any = None) -> float | None:
    """ADR fair value: home × ratio ÷ USDJPY × (1 + basis), reading the
    first map that prices each leg."""
    p = spec.params
    home = next((m.get(spec.underlying) for m in price_maps
                 if m.get(spec.underlying)), None)
    pair = str(p.get("fx_pair", "USDJPY"))
    fx_px = next((m.get(pair) for m in price_maps if m.get(pair)), None)
    if not home:
        return None
    rate = float(fx_px) if fx_px else fx_mid(pair, {}, scenario)
    return float(home) * float(p.get("adr_ratio", 1.0)) / rate \
        * (1.0 + float(p.get("adr_basis", 0.0)))


def _make_adr_fn(symbol: str, registry: "ArenaRegistry | None" = None) -> Callable:
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        from plugins import arena
        reg = registry if registry is not None else arena
        spec = reg.spec_for(symbol)
        if spec is None:
            return prev_price
        fair = adr_fair(spec, reg.prices)
        return fair if fair and fair > 0 else prev_price
    price_fn.__name__ = f"adr_{symbol}"
    return price_fn


def future_price(spec: InstrumentSpec, spot: float, server: Any = None,
                 params: dict | None = None) -> float:
    """Cost of carry on the contract currency's curve: F = S · e^{zτ}."""
    from plugins.instruments import fx
    from plugins.instruments.fx_integration import curves_for
    t = fx.tau(spec, server)
    curves = curves_for(server if server is not None else fx.clock(), params)
    curve = curves.get(str(spec.params.get("carry_curve", spec.currency)))
    z = curve.zero(t) if curve is not None and t > 0 else 0.0
    return spot * math.exp(z * t)


def _make_future_fn(symbol: str, registry: "ArenaRegistry | None" = None) -> Callable:
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        from plugins import arena
        reg = registry if registry is not None else arena
        spec = reg.spec_for(symbol)
        spot = reg.prices.get(spec.underlying) if spec is not None else None
        if not spot or spot <= 0:
            return prev_price
        return future_price(spec, spot, None, params)
    price_fn.__name__ = f"regional_{symbol}"
    return price_fn


def pricer_for(spec: InstrumentSpec,
               registry: "ArenaRegistry | None" = None) -> Callable:
    if spec.symbol in ADRS or is_adr(spec):
        return _make_adr_fn(spec.symbol, registry)
    if spec.asset_class == "future":
        return _make_future_fn(spec.symbol, registry)
    import plugins.securities.defaults as securities
    sigma = EQUITIES.get(spec.symbol, {}).get("sigma", 0.3)
    return securities.make_fundamental(spec.symbol, sigma=sigma)


def tick_order(spec: InstrumentSpec) -> int:
    """ADRs after their home listing and the FX crosses; futures after spot."""
    if is_adr(spec):
        return 3
    return 2 if spec.asset_class == "future" else 0


def color(spec: InstrumentSpec) -> str:
    for table in (EQUITIES, ADRS, INDEX_FUTURES):
        if spec.symbol in table:
            return table[spec.symbol]["color"]
    return "#a78bfa"


def register_spot(registry: "ArenaRegistry", symbol: str) -> str:
    """Register an index series (N225_SPOT …) as unlisted (idempotent)."""
    import plugins.securities.defaults as securities
    if symbol not in registry.securities and symbol in SPOTS:
        t = SPOTS[symbol]
        base = _base_override(symbol) or t["base"]
        registry.register_security(
            symbol, t["name"], "index", base, t["color"],
            securities.make_fundamental(symbol, sigma=t["sigma"]),
            vol=t["sigma"], listed=False)
    return symbol


def base_price(spec: InstrumentSpec, registry: "ArenaRegistry",
               scenario: Any = None, server: Any = None,
               entry: dict[str, Any] | None = None) -> float:
    if entry and entry.get("base_price"):
        return float(entry["base_price"])
    if spec.symbol in EQUITIES:
        return _base_override(spec.symbol) or EQUITIES[spec.symbol]["base"]
    if is_adr(spec):
        home = registry.prices.get(spec.underlying) or EQUITIES.get(
            spec.underlying, {}).get("base", 0.0)
        return adr_fair(spec, {spec.underlying: home}, registry.prices,
                        scenario=scenario) or 1.0
    spot = registry.prices.get(spec.underlying) or SPOTS.get(
        spec.underlying, {}).get("base", 1.0)
    return future_price(spec, spot, server)


def register(registry: "ArenaRegistry", spec: InstrumentSpec, scenario: Any = None,
             server: Any = None, entry: dict[str, Any] | None = None
             ) -> tuple[InstrumentSpec, Callable, float, str, int]:
    """Register one spec on `registry` (idempotent for an identical spec)."""
    if spec.underlying in SPOTS:
        register_spot(registry, spec.underlying)
    order, col = tick_order(spec), color(spec)
    if registry.spec_for(spec.symbol) == spec:
        fn = registry.securities[spec.symbol]["price_fn"]
        base = registry.prices.get(spec.symbol) or base_price(
            spec, registry, scenario, server, entry)
        return spec, fn, base, col, order
    base = round(base_price(spec, registry, scenario, server, entry), 6)
    fn = pricer_for(spec, registry)
    registry.register_instrument(spec, fn, base_price=base, color=col,
                                 tick_order=order)
    return spec, fn, base, col, order


def ensure_registered(server: Any, scenario: Any) -> list[str]:
    """List every regional instrument the scenario names (home listings
    before their ADRs). Idempotent per symbol. Returns the new symbols."""
    from plugins.instruments import fx
    entries = scenario_entries(scenario)
    if not entries:
        return []
    fx.set_clock(server)
    day = fx._day_index(server)
    by_sym = {e["symbol"]: e for e in entries}
    ordered = sorted(by_sym.values(), key=lambda e: (e["symbol"] in ADRS, e["symbol"]))
    listed: list[str] = []
    for e in ordered:
        sym = e["symbol"]
        if sym in server.books:
            continue
        spec, fn, base, col, order = register(server.registry, spec_for(e, day),
                                              scenario, server, e)
        server._list_instrument(spec, fn, base, col, tick_order=order,
                                register=False)
        if spec.underlying in SPOTS:
            server._ensure_series_engine(spec.underlying)
        listed.append(sym)
    seed_ledger(server, scenario)
    if listed:
        logger.info("REGIONAL LISTED  %s", ", ".join(listed))
    return listed


def prepare_restore(server: Any, spec: InstrumentSpec) -> int:
    """Season restore of one regional listing; returns its tick_order."""
    from plugins.instruments import fx
    fx.set_clock(server)
    if spec.underlying in SPOTS:
        register_spot(server.registry, spec.underlying)
        server._ensure_series_engine(spec.underlying)
    return tick_order(spec)


def seed_ledger(server: Any, scenario: Any = None) -> None:
    """Give the venue's FX ledger a JPY / GBP rate even when the week does
    not list the pair (a JPY balance must convert from the first fill)."""
    for pair, ccy in (("USDJPY", "JPY"), ("GBPUSD", "GBP")):
        try:
            server.fx.rate_to_base(ccy)
            continue
        except Exception:
            pass
        px = (server.ref_prices.get(pair) or server.registry.prices.get(pair)
              or fx_mid(pair, {}, scenario))
        try:
            server.fx.set_from_pair(pair, float(px))
        except Exception:
            logger.exception("Regions: cannot seed %s from %s", ccy, pair)


def instrument_mark(server: Any, spec: InstrumentSpec, mid: float,
                    mark: float) -> dict[str, float]:
    """BookSnapshot.instrument_mark for a regional instrument:
    ADR {home, fx, fair, basis_bp}; index future {spot, days_to_expiry, basis}."""
    if not handles(spec):
        return {}
    try:
        if is_adr(spec):
            fair = adr_fair(spec, server.ref_prices, server.registry.prices)
            pair = str(spec.params.get("fx_pair", "USDJPY"))
            if not fair:
                return {}
            return {"home": round(float(server.ref_prices.get(spec.underlying) or 0.0), 4),
                    "fx": round(fx_mid(pair, server.ref_prices), 6),
                    "fair": round(fair, 6),
                    "basis_bp": round((float(mark) / fair - 1.0) * 1e4, 3)}
        if spec.asset_class == "future":
            from plugins.instruments import fx
            spot = float(server.registry.prices.get(spec.underlying) or 0.0)
            return {"spot": round(spot, 4),
                    "days_to_expiry": round(fx.days_to_expiry(spec, server), 4),
                    "basis": round(float(mid) - float(mark), 6)}
    except Exception:                      # analytics never break a snapshot
        logger.exception("instrument_mark for %s failed", spec.symbol)
    return {}


def unregister_all(registry: "ArenaRegistry") -> None:
    """Remove every regional series and instrument (tests)."""
    for sym in list(registry.securities):
        if sym in SYMBOLS or sym in SPOTS:
            registry.unregister_security(sym)
