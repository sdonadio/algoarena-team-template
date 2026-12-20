"""
exchange/fx_ledger.py — currency conversion to the base currency (M11 §11.1).

Every score, net worth and leaderboard figure is in the base currency (USD).
A position or cash balance in another currency is converted here.

FXLedger
--------
One `FXLedger` holds, for every known currency, how many USD one unit of it
is worth ("base per unit"): USD = 1, EUR = EURUSD, JPY = 1 / USDJPY. It is
built on the pure oracle `plugins/instruments/fx_math.FXRates`, so the
direct/inverted quote logic lives in exactly one place.

    set_from_pair("EURUSD", 1.08)   → EUR = 1.08
    set_from_pair("USDJPY", 150.0)  → JPY = 1/150
    rate_to_base("JPY")             → 0.006667
    rate_to_base("SEK")             → KeyError — never 1.0 (§8.9 as amended:
                                      1 JPY is not 1 USD)

The exchange creates one (`ExchangeServer.fx`) and installs it, after which
the module-level functions below (`rate_to_base`, `to_base`, `set_rate`, …)
delegate to it. Portfolio's base-currency figures (`cash`, `net_worth`,
`unrealized_pnl`, `gross_exposure`) already convert through `rate_to_base`,
so scoring stays base-currency without any change to scoring itself.

The rates refresh every tick from the venue's FX pair marks
(exchange/fx_engine.py, called from `advance_tick` after pricing). Several
venues in one process (the multi-venue simulator) share the process-wide
active ledger: the last venue to install one owns it; they all price off the
same shared fundamental, so the rates agree to within the venues' basis.

Until the FX market lists, nothing sets a rate and a USD-only book never
calls `rate_to_base` at all (Portfolio short-circuits a single-currency
balance), so the equity path is byte-identical.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import exchange.config as config
from plugins.instruments.fx_math import FXRates

BASE = config.BASE_CURRENCY


class FXLedger(FXRates):
    """Base-currency rates for one venue (see the module docstring).

    Inherits from fx_math.FXRates: `set_from_pair` (direct and inverted USD
    pairs; crosses raise ValueError), `rate_to_base` (KeyError on an unknown
    currency), `to_base`, `convert` and `pair_mid`.
    """

    def __init__(self) -> None:
        super().__init__(rates={BASE: 1.0})

    # -- writers -------------------------------------------------------

    def set_rate(self, ccy: str, rate: float) -> None:
        """Set one currency's rate directly (base per unit).

        Raises ValueError for the base currency (always 1.0), an empty code
        or a rate that is not a positive number.
        """
        if not ccy:
            raise ValueError("currency code required")
        if ccy == BASE:
            raise ValueError(f"{BASE} is the base currency; its rate is always 1.0")
        rate = float(rate)
        if not rate > 0:
            raise ValueError(f"{ccy}: rate must be > 0 (got {rate})")
        self.rates[ccy] = rate

    def reset(self) -> None:
        """Forget every rate but the base (a new season / tests)."""
        self.rates.clear()
        self.rates[BASE] = 1.0

    # -- readers -------------------------------------------------------

    def has_rate(self, ccy: str) -> bool:
        """True once `ccy` has a rate (the base always has)."""
        return ccy in self.rates

    def snapshot(self) -> dict[str, float]:
        """A copy of every rate currently set."""
        return dict(self.rates)

    def exposure(self, portfolio: Any, specs: Mapping[str, Any] | None,
                 marks: Mapping[str, float]) -> dict[str, float]:
        """Currency → base-currency value of everything held in it.

        Sums, per currency: the cash balance, every pending (unsettled T+2)
        leg in that currency, and every position's value in its spec's
        currency (instruments.position_value — an FX spot pair contributes
        nothing here because its value IS its pending legs; a forward
        contributes its unsettled MTM). Each figure is converted with
        `rate_to_base`, so an unknown currency raises KeyError.

        Returns only the currencies the portfolio actually touches; a plain
        USD book is {"USD": net worth}.
        """
        import exchange.instruments as instruments
        out: dict[str, float] = {}

        def add(ccy: str, amount: float) -> None:
            if amount:
                out[ccy] = out.get(ccy, 0.0) + amount * self.rate_to_base(ccy)

        for ccy, amt in portfolio.cash_by_ccy.items():
            add(ccy, amt)
        for leg in getattr(portfolio, "pending_settlements", None) or ():
            add(str(leg["ccy"]), float(leg["amount"]))
        for sym, qty in portfolio.positions.items():
            if not qty:
                continue
            spec = instruments.lookup(specs, sym)
            ref = marks.get(sym, portfolio.avg_cost.get(sym, 0.0))
            add(spec.currency, instruments.position_value(
                spec, qty, portfolio.avg_cost.get(sym, ref), ref))
        return out


# ---------------------------------------------------------------------------
# The process-wide active ledger and the §8.9 module-level API
# ---------------------------------------------------------------------------

_active: FXLedger = FXLedger()


def install(ledger: FXLedger) -> FXLedger:
    """Make `ledger` the one the module-level functions delegate to."""
    global _active
    _active = ledger
    return ledger


def active() -> FXLedger:
    """The ledger the module-level functions use right now."""
    return _active


def rate_to_base(ccy: str) -> float:
    """Base-currency value of one unit of `ccy`.

    Raises KeyError for a currency with no rate — never 1.0 (§8.9 as amended).
    """
    if ccy == BASE:
        return 1.0
    return _active.rate_to_base(ccy)


def to_base(amount: float, ccy: str) -> float:
    """`amount` of `ccy`, in the base currency."""
    return amount * rate_to_base(ccy)


def convert(amount: float, from_ccy: str, to_ccy: str) -> float:
    """Convert between any two known currencies at the current rates."""
    return _active.convert(amount, from_ccy, to_ccy)


def set_rate(ccy: str, rate: float) -> None:
    """Set the conversion rate for one currency (base per unit).

    Raises ValueError for the base currency (always 1.0) or a rate that is
    not a positive number.
    """
    _active.set_rate(ccy, rate)


def set_from_pair(pair: str, mid: float) -> None:
    """Set a currency from a USD pair's mid (EURUSD direct, USDJPY inverted)."""
    _active.set_from_pair(pair, mid)


def has_rate(ccy: str) -> bool:
    """True once `ccy` has a rate."""
    return _active.has_rate(ccy)


def rates() -> dict[str, float]:
    """A copy of every rate currently set."""
    return _active.snapshot()


def reset() -> None:
    """Forget every rate but the base (a new season / tests)."""
    _active.reset()
