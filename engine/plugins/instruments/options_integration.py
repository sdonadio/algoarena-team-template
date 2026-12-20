"""
Listed options — scenario shorthand and venue listing (M12 §12.2, §12.8).

The pure pricers live in plugins/instruments/options.py; the per-tick
repricing in exchange/options_engine.py. This module turns a scenario
``instruments`` entry::

    {"chain": "NVDA", "expiries": [7, 28], "n_strikes": 5}

into listed contracts on a venue:

* strikes from the §12.2 grid rule around the underlying's mark at listing,
  calls and puts, one set per expiry day;
* M10's day clock first: ``expiry_day`` = the listing day + the entry's
  day (absolute, like M11's forwards), so a day-7 expiry listed on day 0
  lands 7 × TICKS_PER_DAY ticks into a scored block; the M9 tick bridge
  (session-relative ``expiry_tick``) only when the entry gives
  ``expiry_ticks`` explicitly;
* style: European (BSM, cash-settled) when the underlying is an index or a
  future (``ARENA10``), American (CRR, physical delivery) for single names;
* multiplier: 100 shares for single names, 10 for index options
  (``INDEX_MULTIPLIER``) so they can be hedged within the futures limit;
* the contract tick: 0.05, or 0.01 if the model price at listing is under $3
  (fixed for the contract's life — see docs/INSTRUMENTS.md);
* a registry entry with an IDENTITY price function: options are priced by the
  venue's vectorised chain pricer (one call per tick), never per symbol.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any, Callable

import exchange.config as config
import plugins.instruments.options as opt

logger = logging.getLogger(__name__)

GATE = "options_enabled"
#: Options are priced after their underlyings (equities 0, ARENA10 1).
TICK_ORDER = 3

SHORTHAND_KEYS: frozenset[str] = frozenset({
    "chain", "expiries", "n_strikes", "step", "style", "expiry_ticks", "rights"})


def validate_shorthand(entry: dict[str, Any], where: str = "instruments") -> None:
    """Raise ValueError (naming the key) if a {chain, …} entry is malformed."""
    unknown = sorted(set(entry) - SHORTHAND_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown option-chain shorthand key(s) {unknown}"
                         f" — allowed: {', '.join(sorted(SHORTHAND_KEYS))}")
    und = entry.get("chain")
    if not isinstance(und, str) or not und or "_" in und:
        raise ValueError(f"{where}: chain must be an underlying symbol, got {und!r}")
    exps = entry.get("expiries")
    if not isinstance(exps, list) or not exps:
        raise ValueError(f"{where}: expiries must be a non-empty list of days")
    for d in exps:
        if isinstance(d, bool) or not isinstance(d, int) or d < 1:
            raise ValueError(f"{where}: expiries must be integer days >= 1, got {d!r}")
    if len(set(exps)) != len(exps):
        raise ValueError(f"{where}: expiries must be distinct")
    n = entry.get("n_strikes", 5)
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 21:
        raise ValueError(f"{where}: n_strikes must be an integer in [1, 21]")
    if entry.get("step") is not None:
        try:
            if not float(entry["step"]) > 0:
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError(f"{where}: step must be a number > 0") from None
    if entry.get("style") not in (None, "american", "european"):
        raise ValueError(f"{where}: style must be 'american' or 'european'")
    ticks = entry.get("expiry_ticks")
    if ticks is not None:
        if not isinstance(ticks, list) or len(ticks) != len(exps) or any(
                isinstance(t, bool) or not isinstance(t, int) or t < 1 for t in ticks):
            raise ValueError(f"{where}: expiry_ticks must be one integer >= 1 per expiry")
    rights = entry.get("rights")
    if rights is not None:
        if not isinstance(rights, list) or not rights:
            raise ValueError(f"{where}: rights must be a non-empty list")
        for r in rights:
            opt.parse_right(r)


def scenario_entries(scenario: Any) -> list[dict[str, Any]]:
    """The scenario's option-chain shorthand entries."""
    return [dict(e) for e in (getattr(scenario, "instruments", None) or [])
            if isinstance(e, dict) and "chain" in e and not e.get("symbol")]


def chain_underlyings(scenario: Any) -> list[str]:
    out: list[str] = []
    for e in scenario_entries(scenario):
        if e["chain"] not in out:
            out.append(e["chain"])
    return out


def is_index_underlying(server: Any, underlying: str) -> bool:
    """True for an index / future underlying (ARENA10), False for a single name."""
    spec = server.specs[underlying]
    return spec.asset_class == "future" or spec.is_margin_settled


def default_style(server: Any, underlying: str) -> str:
    """European for an index / future underlying, American for a single name."""
    return "european" if is_index_underlying(server, underlying) else "american"


def multiplier_for(server: Any, underlying: str) -> float:
    """INDEX_MULTIPLIER (10) on an index / future underlying, else 100."""
    return (opt.INDEX_MULTIPLIER if is_index_underlying(server, underlying)
            else opt.MULTIPLIER)


def identity_price_fn(symbol: str) -> Callable:
    """Registry pricer for an option: keep the venue's last model mark."""
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        return prev_price
    price_fn.__name__ = f"option_{symbol}"
    return price_fn


def listing_day_of(server: Any) -> int:
    """The venue's day index at listing (0 without M10's day clock)."""
    try:
        return int(server.day_index())
    except Exception:
        return 0


def expand_entry(server: Any, entry: dict[str, Any]) -> list[Any]:
    """Specs (tick size not yet narrowed) for one chain entry on `server`."""
    validate_shorthand(entry)
    und = entry["chain"]
    spot = (server.ref_prices.get(und) or server.registry.prices.get(und) or 0.0)
    if not spot or spot <= 0:
        raise ValueError(f"chain {und}: no mark for the underlying")
    style = entry.get("style") or default_style(server, und)
    rights = tuple(entry.get("rights") or ("call", "put"))
    # M10's day clock first: an entry's expiry d is counted from the LISTING
    # day, so the spec's expiry_day is absolute (listing_day + d) — exactly
    # like M11's FX forwards. The M9 tick bridge only when the entry asks for
    # it explicitly (`expiry_ticks`, session-relative).
    listing_day = listing_day_of(server)
    days = [listing_day + int(d) for d in entry["expiries"]]
    specs = opt.list_chain(und, days, int(entry.get("n_strikes", 5)),
                           entry.get("step"), spot=float(spot), style=style,
                           rights=rights, multiplier=multiplier_for(server, und))
    ticks = entry.get("expiry_ticks")
    if ticks:
        by_day = dict(zip(days, ticks))
        specs = [replace(s, params=dict(s.params, expiry_tick=int(by_day[s.expiry_day])))
                 for s in specs]
    cash = style == "european"
    return [replace(s, params=dict(s.params, cash_settled=cash)) for s in specs]


def ensure_registered(server: Any, scenario: Any) -> list[str]:
    """Register and list every chain the scenario names on `server`.

    Idempotent per symbol (a contract already on the venue's books is
    skipped). Returns the newly listed symbols. The venue's OptionsEngine
    must already track the underlyings (it prices the listing).
    """
    engine = server.options
    reg = server.registry
    listed: list[str] = []
    for entry in scenario_entries(scenario):
        und = entry["chain"]
        if und not in server.books:
            logger.warning("OPTIONS  chain %s skipped — the underlying is not "
                           "listed on this venue", und)
            continue
        engine.vol.track(und)
        try:
            specs = expand_entry(server, entry)
        except ValueError as exc:
            logger.warning("OPTIONS  chain %s skipped: %s", und, exc)
            continue
        color = getattr((reg.securities.get(und) or {}).get("defn"), "color",
                        None) or "#a78bfa"
        for spec in specs:
            if spec.symbol in server.books:
                engine.add_contract(spec.symbol)    # booked from the shared registry
                continue
            model = engine.model_price(spec)
            spec = replace(spec, tick_size=opt.tick_for_price(model))
            base = round(max(model, 0.01), 6)
            if reg.spec_for(spec.symbol) != spec:
                reg.register_instrument(spec, identity_price_fn(spec.symbol),
                                        base_price=base, color=color,
                                        tick_order=TICK_ORDER)
            else:
                base = reg.prices.get(spec.symbol, base)
            server._list_instrument(spec, None, base, color,
                                    tick_order=TICK_ORDER, register=False)
            engine.add_contract(spec.symbol)
            listed.append(spec.symbol)
        logger.info("OPTIONS LISTED  %s: %d contracts", und,
                    sum(1 for s in listed if s.startswith(und + "_")))
    return listed


def unregister_all(registry: Any) -> None:
    """Remove every option contract from `registry` (tests)."""
    for sym in [s for s, e in registry.securities.items()
                if opt.is_option(e.get("spec"))]:
        registry.unregister_security(sym)
