"""
ArenaRegistry — central plugin registry for AlgoArena.

All securities, shocks, and strategies are stored here. The global `arena`
instance is shared by all other modules; import it to register plugins.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from plugins.instruments.spec import (
    CLASS_ALIASES,
    InstrumentSpec,
    equity_spec,
    validate,
)
from shared.messages import SecurityDef, ShockResult, Signal

logger = logging.getLogger(__name__)


class ArenaRegistry:
    """Holds all registered plugins. One global instance: arena = ArenaRegistry()."""

    def __init__(self) -> None:
        # Internal storage: id → metadata + callable
        self.securities: dict[str, dict] = {}
        self.shocks: dict[str, dict] = {}
        self.strategies: dict[str, dict] = {}
        # Firm types (Part III, M17): name → FirmType instance.
        self.firm_types: dict[str, Any] = {}
        # Current prices for every registered security (updated by tick_prices / apply_shock)
        self.prices: dict[str, float] = {}
        # Last tick advanced, so a repeated call for the same tick is a no-op
        # (see tick_prices) rather than a second step of the walk.
        self._last_tick: int | None = None
        # The `params` every price_fn receives (M10 §10.2): {"market":
        # MarketState} once a rates week is on, else empty — so every
        # pre-M10 pricer keeps getting exactly {}.
        self._params: dict = {}
        # M16 market presets: name → PresetFn ((overrides) -> MarketPreset,
        # exchange/world.py). The built-ins (plugins/markets/presets.py)
        # register on first use by exchange/world.py, never at import here,
        # so the flag-off import graph is unchanged.
        self.market_presets: dict[str, Callable] = {}

    def set_params(self, params: dict | None) -> None:
        """Set the third argument tick_prices passes to every price_fn."""
        self._params = dict(params or {})

    # ------------------------------------------------------------------
    # Security plugins
    # ------------------------------------------------------------------

    def register_security(
        self,
        id: str,
        name: str,
        asset_type: str,
        base_price: float,
        color: str,
        price_fn: Callable,
        vol: float | None = None,
        tick_order: int = 0,
        listed: bool = True,
    ) -> None:
        """Register a tradeable security with its price function.

        price_fn signature: (prev_price: float, tick: int, params: dict) -> float

        tick_order: securities are priced in ascending order of this value
        each tick. Derived instruments (an index, a basket) must use a higher
        value than the things they read, or they would be computed from last
        tick's constituents. Relying on registration order would silently
        break the moment an import order changed.

        Every equity (and every alias of one, see CLASS_ALIASES) gets a plain
        equity InstrumentSpec automatically, so existing plugins need no
        change. Other asset types get no spec here — register them with
        register_instrument() — and the exchange's dispatch treats a symbol
        with no spec as a plain USD equity (exchange/instruments.py:spec_of).

        listed: False registers a priced-but-untraded SERIES (M9: a
        commodity's `<root>_SPOT`, which the front and back futures read).
        It is advanced every tick like anything else but never gets a book:
        list_securities() leaves it out, so no venue lists it.
        """
        cls = CLASS_ALIASES.get(asset_type, asset_type)
        spec = equity_spec(id, name) if cls == "equity" else None
        self.securities[id] = {
            "defn": SecurityDef(
                id=id, name=name, asset_type=asset_type,
                base_price=base_price, color=color,
                instrument=spec.to_dict() if spec else None,
            ),
            "price_fn": price_fn,
            "vol": vol,
            "current_price": base_price,
            "tick_order": int(tick_order),
            "spec": spec,
            "listed": bool(listed),
        }
        self.prices[id] = base_price

    def register_instrument(
        self,
        spec: InstrumentSpec,
        price_fn: Callable,
        *,
        base_price: float,
        color: str,
        vol: float | None = None,
        tick_order: int = 0,
        asset_type: str | None = None,
        listed: bool = True,
    ) -> None:
        """Register a spec + pricer. `register_security` is kept and builds an
        equity spec, so every existing plugin and test is untouched.

        The spec is validated first (plugins/instruments/spec.py:validate), so
        a bad spec fails at import time, not on the first fill.

        asset_type: the label the dashboard and BookSnapshot.asset_type show.
        Defaults to the spec's class; crypto passes "crypto" so the wire label
        is unchanged while the spec settles it as an equity.
        """
        validate(spec)
        self.register_security(spec.symbol, spec.name,
                               asset_type or spec.asset_class, base_price,
                               color, price_fn, vol=vol, tick_order=tick_order,
                               listed=listed)
        entry = self.securities[spec.symbol]
        entry["spec"] = spec
        entry["defn"] = entry["defn"].model_copy(
            update={"instrument": spec.to_dict()})

    def replace_spec(self, spec: InstrumentSpec) -> None:
        """Swap a registered symbol's spec in place, keeping its price.

        For parameter changes on a live instrument (M9 carry_shift). Specs
        are frozen, so the caller builds the new one with
        dataclasses.replace; it is validated like a fresh registration.
        Raises KeyError if the symbol is not registered.
        """
        validate(spec)
        entry = self.securities[spec.symbol]
        entry["spec"] = spec
        entry["defn"] = entry["defn"].model_copy(
            update={"instrument": spec.to_dict()})

    def is_listed(self, symbol: str) -> bool:
        """False for an unlisted series (priced, never booked)."""
        entry = self.securities.get(symbol)
        return bool(entry) and entry.get("listed", True)

    def spec_for(self, symbol: str) -> InstrumentSpec | None:
        """The registered spec for `symbol`, or None (unknown / no spec)."""
        entry = self.securities.get(symbol)
        return entry.get("spec") if entry else None

    def reset_tick(self) -> None:
        """Forget the last advanced tick — a new session/season restarts at 1."""
        self._last_tick = None

    def unregister_security(self, id: str) -> None:
        """Remove a security. Raises KeyError if not registered."""
        del self.securities[id]
        self.prices.pop(id, None)

    def list_securities(self) -> list[SecurityDef]:
        """Return SecurityDef metadata for every LISTED security.

        Unlisted series (register_security(listed=False)) are priced but
        not tradeable, so they are not part of the listing.
        """
        return [entry["defn"] for entry in self.securities.values()
                if entry.get("listed", True)]

    # ------------------------------------------------------------------
    # Shock plugins
    # ------------------------------------------------------------------

    def register_shock(
        self,
        id: str,
        label: str,
        description: str,
        category: str,
        apply_fn: Callable,
    ) -> None:
        """Register a market shock event.

        apply_fn signature: (prices: dict, securities: list, params: dict) -> ShockResult
        """
        self.shocks[id] = {
            "label": label,
            "description": description,
            "category": category,
            "apply_fn": apply_fn,
        }

    def unregister_shock(self, id: str) -> None:
        """Remove a shock. Raises KeyError if not registered."""
        del self.shocks[id]

    def list_shocks(self) -> list[dict]:
        """Return metadata (without apply_fn) for all registered shocks."""
        return [
            {
                "id": id_,
                "label": e["label"],
                "description": e["description"],
                "category": e["category"],
            }
            for id_, e in self.shocks.items()
        ]

    def apply_shock(self, shock_id: str, params: dict | None = None) -> ShockResult:
        """Apply a registered shock to current prices. Raises KeyError if not found.

        Updates self.prices and each security's current_price with the result.
        """
        if params is None:
            params = {}
        if shock_id not in self.shocks:
            raise KeyError(f"Unknown shock: {shock_id!r}")
        result: ShockResult = self.shocks[shock_id]["apply_fn"](
            self.prices, self.list_securities(), params
        )
        for sec_id, new_price in result.prices.items():
            if sec_id in self.securities:
                self.prices[sec_id] = new_price
                self.securities[sec_id]["current_price"] = new_price
        return result

    # ------------------------------------------------------------------
    # Strategy plugins
    # ------------------------------------------------------------------

    def register_strategy(
        self,
        id: str,
        name: str,
        description: str,
        color: str,
        signal_fn: Callable,
    ) -> None:
        """Register an algorithmic trading strategy.

        signal_fn signature: (symbol, prices, history, book, portfolio) -> Signal | None
        """
        self.strategies[id] = {
            "name": name,
            "description": description,
            "color": color,
            "signal_fn": signal_fn,
        }

    def unregister_strategy(self, id: str) -> None:
        """Remove a strategy. Raises KeyError if not registered."""
        del self.strategies[id]

    def list_strategies(self) -> list[dict]:
        """Return metadata (without signal_fn) for all registered strategies."""
        return [
            {
                "id": id_,
                "name": e["name"],
                "description": e["description"],
                "color": e["color"],
            }
            for id_, e in self.strategies.items()
        ]

    def get_signal(
        self,
        strategy_id: str,
        symbol: str,
        prices: dict,
        history: list,
        book,
        portfolio: dict,
    ) -> Signal | None:
        """Call a strategy's signal function, returning None on any exception.

        A broken strategy MUST NOT crash the engine — all exceptions are caught
        and logged; the caller receives None as if no signal was generated.

        Raises KeyError if strategy_id is not registered.
        """
        if strategy_id not in self.strategies:
            raise KeyError(f"Unknown strategy: {strategy_id!r}")
        try:
            return self.strategies[strategy_id]["signal_fn"](
                symbol, prices, history, book, portfolio
            )
        except Exception:
            logger.exception("Strategy %r raised — returning None", strategy_id)
            return None

    # ------------------------------------------------------------------
    # Firm types (Part III, docs/MULTI_ASSET_IMPLEMENTATION.md §17.1)
    # ------------------------------------------------------------------

    def register_firm_type(self, name: str, firm_type: Any) -> None:
        """Register a firm type (a FirmType: exchange/firms.py FirmTypeBase).

        A firm type is a class instance whose hooks are PURE: they return
        FirmActions and the engine applies them (and catches anything they
        raise). `prop` is built in; M18–M20 register hedge_fund, bank and
        private_capital the same way.
        """
        if not name or not isinstance(name, str):
            raise ValueError("firm type name must be a non-empty string")
        self.firm_types[name] = firm_type

    def firm_type(self, name: str) -> Any:
        """The registered firm type `name`. KeyError for an unknown type."""
        if name not in self.firm_types:
            raise KeyError(f"Unknown firm type: {name!r}")
        return self.firm_types[name]

    def list_firm_types(self) -> list[str]:
        """Registered firm type names, sorted."""
        return sorted(self.firm_types)
    # World plugins (M16): market presets and regions
    # ------------------------------------------------------------------

    def register_market_preset(self, name: str, fn: Callable) -> None:
        """Register a market preset function (M16 §16.3).

        fn signature: (overrides: dict) -> exchange.world.MarketPreset. Pure
        data: the engine calls it inside try/except at scenario load, and a
        failing preset makes the week fail to load (the previous week stays
        in force)."""
        if not callable(fn):
            raise TypeError(f"market preset {name!r}: fn must be callable")
        key = str(name or "").strip().lower()
        if not key:
            raise ValueError("market preset name required")
        self.market_presets[key] = fn

    def list_market_presets(self) -> list[dict]:
        """[{name, label, regions}] for every registered preset (dashboard).
        A preset whose function raises is listed with an `error`."""
        import exchange.world as world      # loads the built-ins (lazy)
        world.ensure_builtins()
        out = []
        for name, fn in sorted(self.market_presets.items()):
            try:
                preset = fn({})
                out.append({"name": name, "label": preset.label,
                            "regions": list(preset.regions)})
            except Exception as exc:        # never break the listing
                out.append({"name": name, "label": name, "regions": [],
                            "error": str(exc)})
        return out

    def register_region(self, name: str, session, *, currency: str,
                        profile: dict | None = None,
                        replace: bool = False) -> None:
        """Add a region to exchange.regions.REGIONS (M16 §16.2).

        Validates: name matches [A-Z][A-Z0-9_]{1,15}; 0 <= open_frac <
        close_frac <= 1; breaks sorted, non-overlapping, strictly inside the
        session; auctions inside the session and outside every break;
        currency is a 3-letter code. Re-registering a name with an identical
        Session is a no-op; a different Session raises ValueError unless
        replace=True (only the world engine passes replace, for a
        scenario-level session override). `profile` (RegionProfile keys:
        settle_days, luld_band_pct, house_flow, break_auction) is kept for
        the world engine."""
        import exchange.regions as regions
        regions.register(name, session, currency=currency, replace=replace)
        if profile:
            self.region_profiles = getattr(self, "region_profiles", {})
            self.region_profiles[str(name)] = dict(profile)

    # ------------------------------------------------------------------
    # Engine tick
    # ------------------------------------------------------------------

    def tick_prices(self, tick: int, params: dict | None = None) -> dict[str, float]:
        """Advance every security's price by one tick.

        Calls each price_fn with the security's current price. Exceptions
        inside a price_fn are caught and logged; the previous price is kept
        so one bad plugin cannot halt the simulation.

        Derived securities (higher tick_order) are priced after the ones they
        read, so an index never lags its constituents.

        IDEMPOTENT per tick: calling this twice with the same `tick` advances
        the walk once and returns the same prices. Several ExchangeServers can
        share one registry (the simulator runs N venues in one process), and
        each of them calls this once per tick — without this, N venues would
        take N steps of the shared fundamental every tick.

        `params` (default: whatever set_params installed, usually {}) is the
        third price_fn argument — M10 passes {"market": MarketState}. Each
        call gets its own copy, so a pricer cannot leak into the next.

        Returns a fresh copy of the updated prices dict.
        """
        base = self._params if params is None else params
        if tick == self._last_tick:
            return dict(self.prices)
        if base:
            return self._tick_prices_with(tick, base)
        self._last_tick = tick
        ordered = sorted(self.securities.items(),
                         key=lambda kv: kv[1].get("tick_order", 0))
        for sec_id, entry in ordered:
            try:
                new_price = float(entry["price_fn"](entry["current_price"], tick, {}))
                new_price = max(new_price, 0.01)  # floor at 1 cent
            except Exception:
                logger.exception("price_fn for %r raised — keeping previous price", sec_id)
                new_price = entry["current_price"]
            entry["current_price"] = new_price
            self.prices[sec_id] = new_price
        return dict(self.prices)

    def _tick_prices_with(self, tick: int, params: dict) -> dict[str, float]:
        """tick_prices with non-empty `params` (M10: {"market": ...}).

        The same loop, kept separate so the plain path above stays exactly
        as it was (it is quoted verbatim in the week-1 slides).
        """
        self._last_tick = tick
        ordered = sorted(self.securities.items(),
                         key=lambda kv: kv[1].get("tick_order", 0))
        for sec_id, entry in ordered:
            try:
                new_price = float(entry["price_fn"](
                    entry["current_price"], tick, dict(params)))
                new_price = max(new_price, 0.01)  # floor at 1 cent
            except Exception:
                logger.exception("price_fn for %r raised — keeping previous price", sec_id)
                new_price = entry["current_price"]
            entry["current_price"] = new_price
            self.prices[sec_id] = new_price
        return dict(self.prices)


# Global instance shared by all modules.
arena = ArenaRegistry()


def register_market_preset(name: str, fn: Callable) -> None:
    """Module-level alias: arena.register_market_preset (M16)."""
    arena.register_market_preset(name, fn)


def register_region(name: str, session, *, currency: str,
                    profile: dict | None = None, replace: bool = False) -> None:
    """Module-level alias: arena.register_region (M16)."""
    arena.register_region(name, session, currency=currency, profile=profile,
                          replace=replace)


def list_market_presets() -> list[dict]:
    """Module-level alias: arena.list_market_presets (M16)."""
    return arena.list_market_presets()


def register_lp_style(name: str, style: Any) -> None:
    """Register a house LP style (M27 §27.2): plugins/firms/lp_styles.py.

    `style` is an LPStyle (plugins.firms.lp_styles.LPStyle). The §18.2
    built-ins (pension, endowment, fof, seed) cannot be replaced — register
    a new name and list it in `firms.types.hedge_fund.lps`."""
    from plugins.firms.lp_styles import register
    register(name, style)
