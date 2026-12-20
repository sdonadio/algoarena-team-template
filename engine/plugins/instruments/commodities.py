"""Commodity futures (M9): CL, GC, NG — a front and a second month each.

docs/MULTI_ASSET_IMPLEMENTATION.md §9.1–§9.2. Every commodity is three
registry entries:

* ``<root>_SPOT`` — an UNLISTED series (priced every tick, never booked),
  the venue-coherent fundamental the two contracts read. It is anchored on
  the yfinance continuous contract (``CL=F`` …, see broker/feeds.py) exactly
  like an equity: a deterministic shared walk from the base price.
* ``<root>1`` / ``<root>2`` — the front and second month, class ``future``,
  settled by variation margin under ``pct_of_notional`` margin, gated by the
  ``commodities_enabled`` week flag. Symbols are generic ("1" = front), so
  after a roll the names stay stable: at expiry ``CL2`` becomes ``CL1`` and a
  fresh ``CL2`` lists (exchange/settlement.py).

Pricing (§9.2) is cost of carry on a two-point curve::

    F = S × (1 + c × τ)        τ = years to expiry, c = annual carry

``c`` is ``spec.params["carry"]`` (negative = backwardation), read LIVE from
the registry so a ``carry_shift`` event re-prices both months on the next
tick.

The time to expiry, and the M10 bridge
--------------------------------------
The day clock arrives in M10; until then ``server.day_index()`` is 0. So that
an expiry inside a block is real NOW, a contract may carry
``params["expiry_tick"]`` — a SESSION-relative tick (ticks since the session
opened). τ is then ``(expiry_tick − session_tick) / TICKS_PER_DAY / 252``,
which at the open equals ``expiry_day / 252`` and reaches 0 at expiry, so
``F1 → S``. Scenario shorthands derive ``expiry_tick = expiry_day ×
TICKS_PER_DAY`` (day *d* starts at tick 240·*d*, the README convention), and
``roll_notice_ticks`` / ``cycle_ticks`` likewise; settlement checks either
clock. M10 should drop the derived ticks and let ``expiry_day`` alone drive
expiry. With neither set (open play) τ is fixed at month/12.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import weakref
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Callable

import exchange.config as config
from plugins.instruments.spec import InstrumentSpec, future_spec

if TYPE_CHECKING:
    from plugins import ArenaRegistry

logger = logging.getLogger(__name__)

GATE = "commodities_enabled"

# root, name, yfinance feed, multiplier, tick, margin pct, default carry,
# static base price (data/base_prices.json overrides it), spot vol, colour
TABLE: tuple[tuple[str, str, str, float, float, float, float, float, float, str], ...] = (
    ("CL", "WTI crude",   "CL=F", 1_000.0,  0.01,  0.08, -0.02, 70.00,   0.35, "#f97316"),
    ("GC", "Gold",        "GC=F", 100.0,    0.10,  0.05,  0.05, 2650.00, 0.15, "#eab308"),
    ("NG", "Natural gas", "NG=F", 10_000.0, 0.001, 0.12,  0.10, 3.00,    0.60, "#22d3ee"),
)
ROOTS: dict[str, tuple] = {row[0]: row for row in TABLE}
NAMES: dict[str, str] = {row[0]: row[1] for row in TABLE}
FEED: dict[str, str] = {row[0]: row[2] for row in TABLE}

# Contract-cycle defaults (§9.4).
ROLL_NOTICE_DAYS = 2
CYCLE_DAYS = 21

# Keys the scenario `instruments` shorthand accepts (§9.7). Anything else is
# a typo and is rejected by validate_shorthand with the key named.
SHORTHAND_KEYS: frozenset[str] = frozenset({
    "root", "front_expiry_day", "back_expiry_day", "carry",
    "front_expiry_tick", "back_expiry_tick",
    "roll_notice_days", "roll_notice_ticks", "cycle_days", "cycle_ticks",
    "base_price",
})

# The server whose clock τ is measured on (set by ensure_registered). A weak
# reference: the registry is a process-wide singleton and must not keep a
# finished test's server alive. Several venues in one process share the
# fundamental and the tick, so any one of them is the clock.
_clock_ref: "weakref.ref[Any] | None" = None


# ---------------------------------------------------------------------------
# Symbols
# ---------------------------------------------------------------------------

def spot_symbol(root: str) -> str:
    """The unlisted spot series a root's contracts read."""
    return f"{root}_SPOT"


def month_symbol(root: str, month: int) -> str:
    """Generic contract symbol: CL1 = front, CL2 = second month."""
    return f"{root}{int(month)}"


def all_symbols(root: str) -> tuple[str, str, str]:
    """(spot, front, back) for a root."""
    return spot_symbol(root), month_symbol(root, 1), month_symbol(root, 2)


def is_commodity(spec: InstrumentSpec | None) -> bool:
    """True for an M9 commodity contract spec."""
    return bool(spec is not None and spec.params.get("commodity"))


# ---------------------------------------------------------------------------
# Clock and pricing
# ---------------------------------------------------------------------------

def set_clock(server: Any) -> None:
    """Measure τ on `server`'s session clock from now on."""
    global _clock_ref
    _clock_ref = weakref.ref(server) if server is not None else None


def _clock() -> Any:
    return _clock_ref() if _clock_ref is not None else None


def session_tick(server: Any = None) -> int:
    """Ticks since the session opened on `server` (0 while it is closed)."""
    srv = server if server is not None else _clock()
    if srv is None or not getattr(srv, "session_open", False):
        return 0
    return max(0, int(srv.tick) - int(getattr(srv, "session_open_tick", 0)))


def _day_index(server: Any = None) -> int:
    srv = server if server is not None else _clock()
    try:
        return int(srv.day_index()) if srv is not None else 0
    except Exception:
        return 0


def tau(spec: InstrumentSpec, server: Any = None) -> float:
    """Years to expiry (>= 0). See the module docstring for the clocks."""
    p = spec.params
    if p.get("expiry_tick") is not None:
        left = max(0, int(p["expiry_tick"]) - session_tick(server))
        return left / max(1, config.TICKS_PER_DAY) / 252.0
    if spec.expiry_day is not None:
        return max(0, int(spec.expiry_day) - _day_index(server)) / 252.0
    return int(p.get("month", 1)) / 12.0


def days_to_expiry(spec: InstrumentSpec, server: Any = None) -> float:
    """τ in trading days (fractional on the tick bridge)."""
    return tau(spec, server) * 252.0


def model_price(spot: float, carry: float, years: float) -> float:
    """Cost-of-carry fair value F = S × (1 + c × τ)."""
    return spot * (1.0 + carry * years)


def make_price_fn(symbol: str, registry: "ArenaRegistry | None" = None) -> Callable:
    """Pricer for one contract symbol: F = S × (1 + c × τ).

    Reads the symbol's spec and its spot from the registry at call time, so a
    roll (new expiry under the same symbol) and a carry_shift (new carry) need
    no new function. Registered with a higher tick_order than the spot, so S
    is this tick's value.
    """
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        from plugins import arena
        reg = registry if registry is not None else arena
        spec = reg.spec_for(symbol)
        if spec is None or not spec.underlying:
            return prev_price
        spot = reg.prices.get(spec.underlying)
        if not spot or spot <= 0:
            return prev_price
        return model_price(spot, float(spec.params.get("carry", 0.0)), tau(spec))

    price_fn.__name__ = f"commodity_{symbol}"
    return price_fn


# ---------------------------------------------------------------------------
# Specs
# ---------------------------------------------------------------------------

def contract_spec(root: str, month: int, *, carry: float | None = None,
                  expiry_day: int | None = None, expiry_tick: int | None = None,
                  roll_notice_days: int = ROLL_NOTICE_DAYS,
                  roll_notice_ticks: int | None = None,
                  cycle_days: int = CYCLE_DAYS,
                  cycle_ticks: int | None = None) -> InstrumentSpec:
    """The spec of one month of a root (no registration)."""
    if root not in ROOTS:
        raise ValueError(f"unknown commodity root {root!r} — "
                         f"use one of {', '.join(sorted(ROOTS))}")
    _, name, _, mult, tick, mpct, default_carry, _, _, _ = ROOTS[root]
    params: dict[str, Any] = {
        "commodity": True, "gate": GATE, "root": root, "month": int(month),
        "carry": float(default_carry if carry is None else carry),
        "margin_pct": mpct,
        "settle_every_ticks": config.FUTURES_SETTLE_TICKS,
        "roll_notice_days": int(roll_notice_days),
        "cycle_days": int(cycle_days),
    }
    if expiry_tick is not None:
        params["expiry_tick"] = int(expiry_tick)
    if roll_notice_ticks is not None:
        params["roll_notice_ticks"] = int(roll_notice_ticks)
    if cycle_ticks is not None:
        params["cycle_ticks"] = int(cycle_ticks)
    label = "front" if int(month) == 1 else "second month"
    return future_spec(
        month_symbol(root, month), f"{name} {label}",
        underlying=spot_symbol(root), multiplier=mult, tick_size=tick,
        margin_model="pct_of_notional", expiry_day=expiry_day, **params)


def next_back_spec(front: InstrumentSpec) -> InstrumentSpec:
    """The fresh second month listed when `front` (the old back) rolls in.

    Same root and carry, expiry one cycle after the new front's.
    """
    p = dict(front.params)
    cycle_days = int(p.get("cycle_days", CYCLE_DAYS))
    p["month"] = 2
    if p.get("expiry_tick") is not None:
        cycle_ticks = int(p.get("cycle_ticks")
                          or cycle_days * max(1, config.TICKS_PER_DAY))
        p["expiry_tick"] = int(p["expiry_tick"]) + cycle_ticks
    expiry_day = (front.expiry_day + cycle_days
                  if front.expiry_day is not None else None)
    root = p["root"]
    return replace(front, symbol=month_symbol(root, 2),
                   name=f"{NAMES.get(root, root)} second month",
                   expiry_day=expiry_day, params=p)


def promote_to_front(back: InstrumentSpec) -> InstrumentSpec:
    """The old second month re-registered as the front (same expiry)."""
    p = dict(back.params)
    p["month"] = 1
    root = p["root"]
    return replace(back, symbol=month_symbol(root, 1),
                   name=f"{NAMES.get(root, root)} front", params=p)


# ---------------------------------------------------------------------------
# Scenario shorthand
# ---------------------------------------------------------------------------

def validate_shorthand(entry: dict[str, Any], where: str = "instruments") -> None:
    """Raise ValueError (naming the key) if a {root, …} entry is malformed."""
    unknown = sorted(set(entry) - SHORTHAND_KEYS)
    if unknown:
        raise ValueError(
            f"{where}: unknown commodity shorthand key(s) {unknown} — "
            f"allowed: {', '.join(sorted(SHORTHAND_KEYS))}")
    root = entry.get("root")
    if root not in ROOTS:
        raise ValueError(f"{where}: unknown commodity root {root!r} — "
                         f"use one of {', '.join(sorted(ROOTS))}")
    for key in SHORTHAND_KEYS - {"root", "carry", "base_price"}:
        if entry.get(key) is None:
            continue
        try:
            value = int(entry[key])
        except (TypeError, ValueError):
            raise ValueError(f"{where}: {key} must be an integer") from None
        if value < 0:
            raise ValueError(f"{where}: {key} must be >= 0")
    for key in ("carry", "base_price"):
        if entry.get(key) is not None:
            try:
                float(entry[key])
            except (TypeError, ValueError):
                raise ValueError(f"{where}: {key} must be a number") from None
    f, b = entry.get("front_expiry_day"), entry.get("back_expiry_day")
    if f is not None and b is not None and int(b) <= int(f):
        raise ValueError(f"{where}: back_expiry_day must be after front_expiry_day")


def expand_shorthand(entry: dict[str, Any]) -> tuple[InstrumentSpec, InstrumentSpec]:
    """(front, back) specs for a scenario {root, …} entry.

    The tick bridge (module docstring): with no explicit `*_expiry_tick`, an
    expiry day d becomes session tick d × TICKS_PER_DAY, and the roll notice
    and cycle are converted the same way.
    """
    validate_shorthand(entry)
    tpd = max(1, config.TICKS_PER_DAY)
    root = entry["root"]
    notice_days = int(entry.get("roll_notice_days", ROLL_NOTICE_DAYS))
    cycle_days = int(entry.get("cycle_days", CYCLE_DAYS))

    def ticks(key_tick: str, key_day: str) -> int | None:
        if entry.get(key_tick) is not None:
            return int(entry[key_tick])
        if entry.get(key_day) is not None:
            return int(entry[key_day]) * tpd
        return None

    front_tick = ticks("front_expiry_tick", "front_expiry_day")
    back_tick = ticks("back_expiry_tick", "back_expiry_day")
    on_ticks = front_tick is not None or back_tick is not None
    notice_ticks = (int(entry["roll_notice_ticks"])
                    if entry.get("roll_notice_ticks") is not None
                    else (notice_days * tpd if on_ticks else None))
    cycle_ticks = (int(entry["cycle_ticks"])
                   if entry.get("cycle_ticks") is not None
                   else (cycle_days * tpd if on_ticks else None))
    common = dict(carry=entry.get("carry"), roll_notice_days=notice_days,
                  roll_notice_ticks=notice_ticks, cycle_days=cycle_days,
                  cycle_ticks=cycle_ticks)
    front = contract_spec(root, 1, expiry_day=entry.get("front_expiry_day"),
                          expiry_tick=front_tick, **common)
    back = contract_spec(root, 2, expiry_day=entry.get("back_expiry_day"),
                         expiry_tick=back_tick, **common)
    return front, back


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def _base_price_override(symbol: str) -> float | None:
    """data/base_prices.json value for `symbol` (scripts/sync_base_prices.py)."""
    path = os.environ.get(
        "BASE_PRICES_PATH",
        str(pathlib.Path(__file__).resolve().parents[2] / "data" / "base_prices.json"))
    try:
        with open(path) as f:
            px = json.load(f).get(symbol)
    except (OSError, ValueError, AttributeError):
        return None
    return float(px) if isinstance(px, (int, float)) and px > 0 else None


def spot_base(root: str, override: float | None = None) -> float:
    """Opening spot level: explicit > data/base_prices.json > TABLE."""
    if override:
        return float(override)
    return _base_price_override(spot_symbol(root)) or ROOTS[root][7]


def register_spot(registry: "ArenaRegistry", root: str,
                  base_price: float | None = None) -> str:
    """Register `<root>_SPOT` as an unlisted series (idempotent)."""
    import plugins.securities.defaults as securities
    sym = spot_symbol(root)
    if sym in registry.securities:
        return sym
    _, name, _, _, _, _, _, _, sigma, color = ROOTS[root]
    registry.register_security(
        sym, f"{name} spot", "commodity", spot_base(root, base_price), color,
        securities.make_fundamental(sym, sigma=sigma), vol=sigma,
        listed=False)
    return sym


def register(registry: "ArenaRegistry", front: InstrumentSpec,
             back: InstrumentSpec, base_price: float | None = None
             ) -> list[tuple[InstrumentSpec, Callable, float, str, int]]:
    """Register a root's spot series and both months on `registry`.

    Returns (spec, price_fn, base_price, colour, tick_order) per month, for
    the caller to list on its venue (ExchangeServer._list_instrument).
    A month already registered with the same spec is left alone, so a second
    venue in the same process does not reset the shared price.
    """
    root = front.params["root"]
    spot = register_spot(registry, root, base_price)
    s0 = registry.prices.get(spot) or spot_base(root, base_price)
    color = ROOTS[root][9]
    out = []
    for order, spec in ((1, front), (2, back)):
        fn = make_price_fn(spec.symbol, registry)
        base = round(model_price(s0, float(spec.params["carry"]), tau(spec)), 6)
        if registry.spec_for(spec.symbol) != spec:
            registry.register_instrument(spec, fn, base_price=base, color=color,
                                         vol=None, tick_order=order)
        else:
            base = registry.prices.get(spec.symbol, base)
            fn = registry.securities[spec.symbol]["price_fn"]
        out.append((spec, fn, base, color, order))
    return out


def unregister_all(registry: "ArenaRegistry") -> None:
    """Remove every commodity series and contract from `registry` (tests)."""
    for root in ROOTS:
        for sym in all_symbols(root):
            if sym in registry.securities:
                registry.unregister_security(sym)


def scenario_entries(scenario: Any) -> list[dict[str, Any]]:
    """The scenario's commodity shorthand entries ({root, …})."""
    return [dict(e) for e in (getattr(scenario, "instruments", None) or [])
            if isinstance(e, dict) and "root" in e]


def default_entries() -> list[dict[str, Any]]:
    """Open-play listing (COMMODITIES_SECURITIES=true): perpetual months."""
    return [{"root": root} for root in ROOTS]


def ensure_registered(server: Any, scenario: Any = None) -> list[str]:
    """Register and list every commodity the scenario names on `server`.

    Called when a scenario with `commodities_enabled` is applied, and at boot
    when COMMODITIES_SECURITIES is set (perpetual months). Idempotent: a root
    already listed on the venue is skipped. Returns the newly listed symbols.
    """
    set_clock(server)
    entries = scenario_entries(scenario) if scenario is not None else default_entries()
    listed: list[str] = []
    for entry in entries:
        root = entry["root"]
        front, back = expand_shorthand(entry)
        spot = spot_symbol(root)
        if front.symbol in server.books and back.symbol in server.books:
            continue
        for spec, fn, base, color, order in register(
                server.registry, front, back, entry.get("base_price")):
            if spec.symbol in server.books:
                continue
            server._list_instrument(spec, fn, base, color, tick_order=order,
                                    register=False)
            listed.append(spec.symbol)
        server._ensure_series_engine(spot)
        logger.info("COMMODITY LISTED  %s: %s / %s  carry %+.3f  expiry %s / %s",
                    root, front.symbol, back.symbol, front.params["carry"],
                    front.params.get("expiry_tick", front.expiry_day),
                    back.params.get("expiry_tick", back.expiry_day))
    return listed


def with_carry(spec: InstrumentSpec, carry: float) -> InstrumentSpec:
    """`spec` with a new annual carry (frozen → dataclasses.replace)."""
    return replace(spec, params=dict(spec.params, carry=float(carry)))
