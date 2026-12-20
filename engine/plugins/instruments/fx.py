"""FX class module (M11): spot pairs, derived crosses and outright forwards.

docs/MULTI_ASSET_IMPLEMENTATION.md §11.2. Every FX instrument is class
``fx``, quoted the market way — units of the QUOTE currency per ONE unit of
the BASE currency (plugins/instruments/fx_math.py) — and trades in lots of
1,000 units of the base currency (``multiplier`` = 1,000). The spec's
``currency`` is the quote currency: that is the currency a price, a P&L and
the cash leg are in.

| Symbol | Quote | Pip (tick) | Lot | Feed |
|---|---|---|---|---|
| EURUSD | USD per EUR | 0.0001 | 1,000 EUR | EURUSD=X |
| GBPUSD | USD per GBP | 0.0001 | 1,000 GBP | GBPUSD=X |
| AUDUSD | USD per AUD | 0.0001 | 1,000 AUD | AUDUSD=X |
| USDJPY | JPY per USD | 0.01   | 1,000 USD | JPY=X    |
| USDCHF | CHF per USD | 0.0001 | 1,000 USD | CHF=X    |
| EURJPY, EURGBP | derived | 0.01 / 0.0001 | 1,000 EUR | — (tick_order 1) |
| FXFWD_<pair>_3M | CIP forward | the pair's pip | 1,000 base | — (tick_order 2) |

Spot settles ``cash_t2``: a fill books two currency legs that settle two
days later (exchange/fx_settlement.py). A forward settles ``physical``: at
expiry the two currencies are exchanged at each position's contracted rate
(avg_cost).

Pricing
-------
* USD-legged spot pairs walk the shared deterministic fundamental
  (plugins/securities/defaults.fundamental_step) from their base price —
  scenario ``fx`` anchor > data/base_prices.json (synced from the FEEDS
  ticker) > the table below — with a LIVE annual drift
  ``params["drift"]`` that a ``central_bank`` event shifts (UIP-style).
* Crosses are never anchors: ``EURJPY = EURUSD × USDJPY × (1 + basis)``,
  ``EURGBP = EURUSD / GBPUSD × (1 + basis)`` (fx_math.cross_mid) from this
  tick's leg prices, with ``params["basis"]`` read live (the ``fx_basis``
  event sets it; exchange/fx_engine.py decays it as arbitrage absorbs it).
* Forwards: covered interest parity, ``F = S · e^{(z_quote − z_base) τ}``
  (fx_math.cip_forward) on the two currencies' zero curves
  (fx_integration.curves_for — M10's MarketState when present).

The time to expiry
------------------
M10's day clock: a forward's ``expiry_day`` is an absolute day index
(listing day + the entry's days), τ = (expiry_day − day_index) / 252 and
SettlementEngine expires it when the day clock reaches it. A spec may still
carry an EXPLICIT ``params["expiry_tick"]`` (a session-relative tick, the M9
convention) — used by tests that need an expiry inside a few ticks; the
scenario expansion no longer derives one.
"""

from __future__ import annotations

import weakref
from typing import TYPE_CHECKING, Any, Callable

import exchange.config as config
from plugins.instruments.fx_math import BASE, CROSS_LEGS, PAIRS, cip_forward, cross_mid
from plugins.instruments.spec import InstrumentSpec

if TYPE_CHECKING:
    from plugins import ArenaRegistry

GATE = "fx_enabled"
LOT = 1_000.0
FORWARD_PREFIX = "FXFWD_"
PAIR_KINDS = ("spot", "forward", "ndf")
# M16 §16.4: a non-deliverable forward on a USD-legged EM pair, USD-settled
# by variation margin (P&L_USD = qty × 1000 × ΔF / F) — it never touches the
# local-currency ledger, so it is not subject to convertibility.
NDF_PREFIX = "NDF_"
NDF_MARGIN_PCT = 0.10

# pair → (name, yfinance ticker, default base price, annual vol, colour).
# JPY=X and CHF=X are Yahoo's USD/JPY and USD/CHF quotes (JPY / CHF per USD),
# i.e. already in this table's convention: no inversion.
SPOT_TABLE: dict[str, tuple[str, str, float, float, str]] = {
    "EURUSD": ("Euro / US dollar",          "EURUSD=X", 1.0800, 0.07, "#60a5fa"),
    "GBPUSD": ("Sterling / US dollar",      "GBPUSD=X", 1.2700, 0.08, "#a78bfa"),
    "AUDUSD": ("Aussie / US dollar",        "AUDUSD=X", 0.6600, 0.10, "#f59e0b"),
    "USDJPY": ("US dollar / yen",           "JPY=X",    150.00, 0.10, "#f87171"),
    "USDCHF": ("US dollar / Swiss franc",   "CHF=X",    0.8800, 0.08, "#34d399"),
}
CROSS_TABLE: dict[str, tuple[str, str]] = {
    "EURJPY": ("Euro / yen (cross)", "#fb7185"),
    "EURGBP": ("Euro / sterling (cross)", "#c084fc"),
}
ALL_PAIRS: tuple[str, ...] = tuple(SPOT_TABLE) + tuple(CROSS_TABLE)
# Extra spot params per pair (M16 world week: USDHKD's peg_band). Empty
# unless plugins/instruments/world.py installed the world tables.
SPOT_PARAMS: dict[str, dict[str, Any]] = {}
FEED: dict[str, str] = {pair: row[1] for pair, row in SPOT_TABLE.items()}

# Keys an explicit fx `instruments` entry may carry besides symbol/class.
ENTRY_KEYS: frozenset[str] = frozenset({
    "symbol", "class", "asset_class", "pair_kind", "pair", "expiry_day",
    "expiry_tick", "basis", "base_price", "tenor_days", "name"})

_clock_ref: "weakref.ref[Any] | None" = None


# ---------------------------------------------------------------------------
# Class validation (plugins/instruments/spec.py:validate calls this)
# ---------------------------------------------------------------------------

def validate_params(spec: InstrumentSpec) -> None:
    """Raise ValueError if an FX spec is inconsistent."""
    p = spec.params
    kind = p.get("pair_kind", "spot")
    if kind not in PAIR_KINDS:
        raise ValueError(f"{spec.symbol}: pair_kind must be one of {PAIR_KINDS}")
    pair = p.get("pair") or spec.symbol
    if pair not in PAIRS:
        raise ValueError(f"{spec.symbol}: unknown FX pair {pair!r}; "
                         f"known: {sorted(PAIRS)}")
    base_ccy, quote_ccy, _ = PAIRS[pair]
    if (p.get("base_ccy"), p.get("quote_ccy")) != (base_ccy, quote_ccy):
        raise ValueError(f"{spec.symbol}: base_ccy/quote_ccy must be "
                         f"{base_ccy}/{quote_ccy} for {pair}")
    if kind == "ndf":                                         # M16 §16.4
        if base_ccy != BASE or pair in CROSS_LEGS:
            raise ValueError(f"{spec.symbol}: an NDF is on a USD-based pair")
        if spec.currency != BASE or spec.settlement != "variation_margin":
            raise ValueError(f"{spec.symbol}: an NDF settles variation_margin in USD")
        if spec.expiry_day is None and p.get("expiry_tick") is None:
            raise ValueError(f"{spec.symbol}: an NDF needs an expiry")
        return
    if spec.currency != quote_ccy:
        raise ValueError(f"{spec.symbol}: an FX instrument's currency is its "
                         f"quote currency ({quote_ccy})")
    if kind == "spot":
        if spec.settlement != "cash_t2":
            raise ValueError(f"{spec.symbol}: FX spot settles cash_t2")
        if spec.symbol != pair:
            raise ValueError(f"{spec.symbol}: an FX spot symbol is its pair")
    else:
        if spec.settlement != "physical":
            raise ValueError(f"{spec.symbol}: an FX forward settles physical")
        if spec.expiry_day is None and p.get("expiry_tick") is None:
            raise ValueError(f"{spec.symbol}: a forward needs an expiry")
    for key in ("basis", "drift"):
        if key in p:
            float(p[key])
    if "basis" in p and pair not in CROSS_LEGS:
        raise ValueError(f"{spec.symbol}: only a derived cross carries a basis")
    if p.get("expiry_tick") is not None and int(p["expiry_tick"]) < 0:
        raise ValueError(f"{spec.symbol}: expiry_tick must be >= 0")


# ---------------------------------------------------------------------------
# Specs
# ---------------------------------------------------------------------------

def is_cross(pair: str) -> bool:
    """True for a derived cross (EURJPY, EURGBP)."""
    return pair in CROSS_LEGS


def is_spot(spec: InstrumentSpec | None) -> bool:
    return (spec is not None and spec.asset_class == "fx"
            and spec.params.get("pair_kind", "spot") == "spot")


def is_forward(spec: InstrumentSpec | None) -> bool:
    return (spec is not None and spec.asset_class == "fx"
            and spec.params.get("pair_kind") == "forward")


def is_ndf(spec: InstrumentSpec | None) -> bool:
    """True for an M16 non-deliverable forward (USD-settled)."""
    return (spec is not None and spec.asset_class == "fx"
            and spec.params.get("pair_kind") == "ndf")


def ndf_spec(pair: str, *, expiry_day: int | None = 21,
             expiry_tick: int | None = None,
             symbol: str | None = None) -> InstrumentSpec:
    """An NDF on a USD-legged pair (§16.4): USD 1,000 notional per lot,
    variation margin in USD, 10% of the USD notional as margin."""
    if pair not in PAIRS or is_cross(pair):
        raise ValueError(f"an NDF needs a USD-legged pair, got {pair!r}")
    base_ccy, quote_ccy, pip = PAIRS[pair]
    params: dict[str, Any] = {"base_ccy": base_ccy, "quote_ccy": quote_ccy,
                              "pair_kind": "ndf", "pair": pair,
                              "margin_pct": NDF_MARGIN_PCT,
                              "settle_every_ticks": config.FUTURES_SETTLE_TICKS}
    if expiry_tick is not None:
        params["expiry_tick"] = int(expiry_tick)
    sym = symbol or f"{NDF_PREFIX}{pair}_1M"
    return InstrumentSpec(sym, f"{pair} non-deliverable forward (USD-settled)",
                          "fx", currency=BASE, multiplier=LOT, tick_size=pip,
                          settlement="variation_margin",
                          margin_model="pct_of_notional",
                          underlying=pair, expiry_day=expiry_day, params=params)


def ndf_variation(qty: int, multiplier: float, old: float, new: float) -> float:
    """USD P&L of `qty` NDF lots when the forward moves old → new:
    qty × multiplier × (new − old) / new (§16.4)."""
    if not new:
        return 0.0
    return qty * multiplier * (new - old) / new


def spot_spec(pair: str, *, basis: float | None = None) -> InstrumentSpec:
    """The spec of a spot pair or a derived cross (no registration)."""
    if pair not in PAIRS:
        raise ValueError(f"unknown FX pair {pair!r}; known: {sorted(PAIRS)}")
    base_ccy, quote_ccy, pip = PAIRS[pair]
    params: dict[str, Any] = {"base_ccy": base_ccy, "quote_ccy": quote_ccy,
                              "pair_kind": "spot", "pair": pair}
    if is_cross(pair):
        params["basis"] = float(basis or 0.0)
        name = CROSS_TABLE[pair][0]
    else:
        params["drift"] = 0.0
        name = SPOT_TABLE[pair][0]
        params.update(SPOT_PARAMS.get(pair, {}))      # M16: USDHKD peg band
    return InstrumentSpec(pair, name, "fx", currency=quote_ccy,
                          multiplier=LOT, tick_size=pip, settlement="cash_t2",
                          margin_model="none", params=params)


def forward_symbol(pair: str, tenor: str = "3M") -> str:
    return f"{FORWARD_PREFIX}{pair}_{tenor}"


def forward_spec(pair: str, *, expiry_day: int | None = 63,
                 expiry_tick: int | None = None,
                 symbol: str | None = None) -> InstrumentSpec:
    """An outright forward on a USD-legged pair, physically settled."""
    if pair not in PAIRS or is_cross(pair):
        raise ValueError(f"a forward needs a USD-legged pair, got {pair!r}")
    base_ccy, quote_ccy, pip = PAIRS[pair]
    params: dict[str, Any] = {"base_ccy": base_ccy, "quote_ccy": quote_ccy,
                              "pair_kind": "forward", "pair": pair}
    if expiry_tick is not None:
        params["expiry_tick"] = int(expiry_tick)
    sym = symbol or forward_symbol(pair)
    return InstrumentSpec(sym, f"{pair} outright forward", "fx",
                          currency=quote_ccy, multiplier=LOT, tick_size=pip,
                          settlement="physical", margin_model="none",
                          underlying=pair, expiry_day=expiry_day, params=params)


def validate_entry(entry: dict[str, Any], where: str = "instruments") -> None:
    """Raise ValueError (naming the key) if an fx entry is malformed."""
    unknown = sorted(set(entry) - ENTRY_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown fx key(s) {unknown} — allowed: "
                         f"{', '.join(sorted(ENTRY_KEYS))}")
    kind = entry.get("pair_kind", "spot")
    if kind not in PAIR_KINDS:
        raise ValueError(f"{where}: pair_kind must be one of {PAIR_KINDS}")
    pair = entry.get("pair") or entry.get("symbol")
    if pair not in PAIRS:
        raise ValueError(f"{where}: unknown FX pair {pair!r}; "
                         f"known: {sorted(PAIRS)}")
    if kind in ("forward", "ndf") and is_cross(pair):
        raise ValueError(f"{where}: forwards are on USD-legged pairs only")


def validate_shorthand(entry: dict[str, Any], where: str = "instruments") -> None:
    """The {"fx": ["EURUSD", ...]} shorthand: a list of known pairs."""
    pairs = entry.get("fx")
    extra = sorted(set(entry) - {"fx"})
    if extra:
        raise ValueError(f"{where}: the fx shorthand takes only 'fx' (got {extra})")
    if not isinstance(pairs, list) or not pairs:
        raise ValueError(f"{where}: fx must be a non-empty list of pairs")
    for pair in pairs:
        if pair not in PAIRS:
            raise ValueError(f"{where}: unknown FX pair {pair!r}; "
                             f"known: {sorted(PAIRS)}")


def expand_entry(entry: dict[str, Any], listing_day: int = 0) -> InstrumentSpec:
    """The spec of one explicit fx entry ({symbol, class: fx, …}).

    A forward's `expiry_day` d is counted from the LISTING day (§11.2:
    "expiry_day = listing + 63"), so the spec's absolute expiry_day is
    listing_day + d, on M10's day clock. An explicit `expiry_tick` is kept
    (session-relative; tests).
    """
    validate_entry(entry)
    if entry.get("pair_kind") == "ndf":                       # M16 §16.4
        tick = entry.get("expiry_tick")
        day = entry.get("expiry_day", 21)
        absolute = int(listing_day) + int(day) if day is not None else None
        return ndf_spec(str(entry["pair"]), expiry_day=absolute,
                        expiry_tick=tick, symbol=entry.get("symbol"))
    if entry.get("pair_kind", "spot") == "forward":
        tick = entry.get("expiry_tick")
        day = entry.get("expiry_day", 63)
        absolute = int(listing_day) + int(day) if day is not None else None
        return forward_spec(str(entry["pair"]), expiry_day=absolute,
                            expiry_tick=tick, symbol=entry.get("symbol"))
    return spot_spec(str(entry.get("pair") or entry["symbol"]),
                     basis=entry.get("basis"))


# ---------------------------------------------------------------------------
# Clock (τ for forwards) — same bridge as plugins/instruments/commodities.py
# ---------------------------------------------------------------------------

def set_clock(server: Any) -> None:
    """Measure τ (and read curves) on `server` from now on."""
    global _clock_ref
    _clock_ref = weakref.ref(server) if server is not None else None


def clock() -> Any:
    return _clock_ref() if _clock_ref is not None else None


def session_tick(server: Any = None) -> int:
    srv = server if server is not None else clock()
    if srv is None or not getattr(srv, "session_open", False):
        return 0
    return max(0, int(srv.tick) - int(getattr(srv, "session_open_tick", 0)))


def _day_index(server: Any = None) -> int:
    srv = server if server is not None else clock()
    try:
        return int(srv.day_index()) if srv is not None else 0
    except Exception:
        return 0


def tau(spec: InstrumentSpec, server: Any = None) -> float:
    """Years to expiry (>= 0) on the day clock (or an explicit expiry_tick)."""
    p = spec.params
    if p.get("expiry_tick") is not None:
        left = max(0, int(p["expiry_tick"]) - session_tick(server))
        return left / max(1, config.TICKS_PER_DAY) / 252.0
    if spec.expiry_day is not None:
        return max(0, int(spec.expiry_day) - _day_index(server)) / 252.0
    return 0.25


def days_to_expiry(spec: InstrumentSpec, server: Any = None) -> float:
    return tau(spec, server) * 252.0


# ---------------------------------------------------------------------------
# Pricers  (prev_price, tick, params) -> float
# ---------------------------------------------------------------------------

def make_spot_price_fn(pair: str, sigma: float,
                       registry: "ArenaRegistry | None" = None) -> Callable:
    """Shared deterministic fundamental walk with the spec's LIVE drift."""
    from plugins.securities.defaults import fundamental_step

    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        from plugins import arena
        reg = registry if registry is not None else arena
        spec = reg.spec_for(pair)
        mu = float(spec.params.get("drift", 0.0)) if spec is not None else 0.0
        px = fundamental_step(pair, prev_price, tick, sigma, mu)
        band = spec.params.get("peg_band") if spec is not None else None
        if band:                     # M16: USDHKD's convertibility undertaking
            px = min(float(band[1]), max(float(band[0]), px))
        return px

    price_fn.__name__ = f"fx_spot_{pair}"
    return price_fn


def make_cross_price_fn(pair: str,
                        registry: "ArenaRegistry | None" = None) -> Callable:
    """EURJPY / EURGBP from this tick's legs, times (1 + live basis)."""
    leg1, leg2, _ = CROSS_LEGS[pair]

    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        from plugins import arena
        reg = registry if registry is not None else arena
        a, b = reg.prices.get(leg1), reg.prices.get(leg2)
        if not a or not b:
            return prev_price
        spec = reg.spec_for(pair)
        basis = float(spec.params.get("basis", 0.0)) if spec is not None else 0.0
        return cross_mid(pair, {leg1: a, leg2: b}, basis)

    price_fn.__name__ = f"fx_cross_{pair}"
    return price_fn


def forward_price(spec: InstrumentSpec, spot: float,
                  curves: dict[str, Any], server: Any = None) -> float:
    """CIP outright: F = S · e^{(z_quote − z_base) τ}."""
    base_ccy, quote_ccy = spec.params["base_ccy"], spec.params["quote_ccy"]
    t = tau(spec, server)
    if is_ndf(spec):
        # M16: an EM curve may be missing offline — a flat 0 rather than a
        # KeyError (the forward then equals spot).
        z_dom = curves[quote_ccy].zero(t) if quote_ccy in curves else 0.0
        z_for = curves[base_ccy].zero(t) if base_ccy in curves else 0.0
        return cip_forward(spot, z_dom, z_for, t)
    z_dom = curves[quote_ccy].zero(t)
    z_for = curves[base_ccy].zero(t)
    return cip_forward(spot, z_dom, z_for, t)


def make_forward_price_fn(symbol: str,
                          registry: "ArenaRegistry | None" = None) -> Callable:
    """The CIP forward of `symbol`'s underlying pair, read at call time."""

    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        from plugins import arena
        import plugins.instruments.fx_integration as fx_integration
        reg = registry if registry is not None else arena
        spec = reg.spec_for(symbol)
        if spec is None or not spec.underlying:
            return prev_price
        spot = reg.prices.get(spec.underlying)
        if not spot or spot <= 0:
            return prev_price
        curves = fx_integration.curves_for(clock(), params)
        return forward_price(spec, spot, curves)

    price_fn.__name__ = f"fx_forward_{symbol}"
    return price_fn


def pricer_for(spec: InstrumentSpec,
               registry: "ArenaRegistry | None" = None) -> Callable:
    """The price function of any FX spec."""
    if is_forward(spec) or is_ndf(spec):
        return make_forward_price_fn(spec.symbol, registry)
    pair = spec.params.get("pair", spec.symbol)
    if is_cross(pair):
        return make_cross_price_fn(pair, registry)
    return make_spot_price_fn(pair, SPOT_TABLE[pair][3], registry)


def tick_order(spec: InstrumentSpec) -> int:
    """Anchors 0, crosses 1 (read the anchors), forwards / NDFs 2 (read spot)."""
    if is_forward(spec) or is_ndf(spec):
        return 2
    return 1 if is_cross(spec.params.get("pair", spec.symbol)) else 0


def color(spec: InstrumentSpec) -> str:
    pair = spec.params.get("pair", spec.symbol)
    if pair in SPOT_TABLE:
        if is_ndf(spec):
            return "#4ade80"
        return SPOT_TABLE[pair][4] if not is_forward(spec) else "#93c5fd"
    return CROSS_TABLE.get(pair, ("", "#a78bfa"))[1]


def with_basis(spec: InstrumentSpec, basis: float) -> InstrumentSpec:
    """`spec` (a cross) with a new basis (frozen → dataclasses.replace)."""
    from dataclasses import replace
    return replace(spec, params=dict(spec.params, basis=float(basis)))


def with_drift(spec: InstrumentSpec, drift: float) -> InstrumentSpec:
    """`spec` (an anchor pair) with a new annual drift."""
    from dataclasses import replace
    return replace(spec, params=dict(spec.params, drift=float(drift)))


__all__ = [
    "BASE", "GATE", "LOT", "SPOT_TABLE", "CROSS_TABLE", "ALL_PAIRS", "FEED",
    "validate_params", "spot_spec", "forward_spec", "expand_entry",
    "pricer_for", "tau", "forward_price",
]
