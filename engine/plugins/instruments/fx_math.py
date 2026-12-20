"""
FX arithmetic for the multi-asset arena (M11) — pure functions, no I/O.

This module is the oracle the FX ledger (`exchange/fx_ledger.py`) and the FX
instrument module (`plugins/instruments/fx.py`) are built and tested against.
It holds no engine state and imports nothing from the exchange, so it can be
used from the simulator, the broker, the SDK and tests alike.

Quoting convention (used everywhere below)
------------------------------------------
A pair "BBBQQQ" is quoted as the number of units of the QUOTE currency QQQ
paid for ONE unit of the BASE currency BBB:

    EURUSD = 1.08   → 1 EUR costs 1.08 USD      (direct for a USD-based book)
    USDJPY = 150.0  → 1 USD costs 150 JPY       (inverted: USD is the base)

The arena's scoring ("base") currency is USD (handbook §D.1). `FXRates`
stores, for every currency, how many USD one unit of it is worth
("base per unit"): USD = 1, EUR = EURUSD, JPY = 1 / USDJPY.

Crosses (EURJPY, EURGBP) are never anchors: they are derived from the two
USD legs with `cross_mid`, up to an optional `basis` that a scenario can
shock (`fx_basis` event) to open a triangular arbitrage.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field

BASE: str = "USD"

# pair → (base_ccy, quote_ccy, pip). The pip is the pair's tick size.
PAIRS: dict[str, tuple[str, str, float]] = {
    "EURUSD": ("EUR", "USD", 0.0001),
    "GBPUSD": ("GBP", "USD", 0.0001),
    "AUDUSD": ("AUD", "USD", 0.0001),
    "USDJPY": ("USD", "JPY", 0.01),
    "USDCHF": ("USD", "CHF", 0.0001),
    "EURJPY": ("EUR", "JPY", 0.01),
    "EURGBP": ("EUR", "GBP", 0.0001),
}

# cross → (leg1, leg2, op): mid = leg1 × leg2 ("mul") or leg1 / leg2 ("div").
CROSS_LEGS: dict[str, tuple[str, str, str]] = {
    "EURJPY": ("EURUSD", "USDJPY", "mul"),   # (USD/EUR) × (JPY/USD) = JPY/EUR
    "EURGBP": ("EURUSD", "GBPUSD", "div"),   # (USD/EUR) / (USD/GBP) = GBP/EUR
}


def _pair(pair: str) -> tuple[str, str, float]:
    """Look up a pair in PAIRS; raise ValueError naming it if unknown."""
    try:
        return PAIRS[pair]
    except KeyError:
        raise ValueError(f"unknown FX pair {pair!r}; known: {sorted(PAIRS)}") from None


def _check_positive(name: str, value: float) -> float:
    """Return float(value) if it is finite and > 0, else raise ValueError."""
    v = float(value)
    if not math.isfinite(v) or v <= 0.0:
        raise ValueError(f"{name} must be a finite positive number, got {value!r}")
    return v


@dataclass
class FXRates:
    """Base-currency (USD) value of one unit of every known currency.

    Only USD-legged pairs (direct like EURUSD or inverted like USDJPY) set a
    rate; crosses are derived (see `cross_mid`). A currency that has never
    been set is unknown: `rate_to_base` raises `KeyError` rather than
    silently returning 1.0 (1 JPY is not 1 USD).
    """

    rates: dict[str, float] = field(default_factory=lambda: {BASE: 1.0})

    def set_from_pair(self, pair: str, mid: float) -> None:
        """Update the non-USD currency of a USD pair from its mid.

        "EURUSD" 1.08 → EUR = 1.08 USD; "USDJPY" 150 → JPY = 1/150 USD.
        Raises ValueError for an unknown pair, a cross (no USD leg), or a
        non-positive / non-finite mid.
        """
        base_ccy, quote_ccy, _ = _pair(pair)
        m = _check_positive(f"{pair} mid", mid)
        if quote_ccy == BASE:
            self.rates[base_ccy] = m
        elif base_ccy == BASE:
            self.rates[quote_ccy] = 1.0 / m
        else:
            raise ValueError(
                f"{pair} is a cross (no {BASE} leg): derive it with cross_mid, "
                "do not use it as a rate anchor")

    def rate_to_base(self, ccy: str) -> float:
        """USD per one unit of `ccy`. Raises KeyError if never set."""
        try:
            return self.rates[ccy]
        except KeyError:
            raise KeyError(f"no FX rate for {ccy!r}; set it from a {BASE} pair first") from None

    def to_base(self, amount: float, ccy: str) -> float:
        """Value of `amount` units of `ccy` in USD."""
        return amount * self.rate_to_base(ccy)

    def convert(self, amount: float, from_ccy: str, to_ccy: str) -> float:
        """Convert `amount` of `from_ccy` into `to_ccy` at the current rates
        (through USD; no spread, no basis)."""
        if from_ccy == to_ccy:
            return amount
        return amount * self.rate_to_base(from_ccy) / self.rate_to_base(to_ccy)

    def pair_mid(self, pair: str) -> float:
        """Implied mid of any known pair (quote per base) from the rates.

        For a cross this is the zero-basis triangle value."""
        base_ccy, quote_ccy, _ = _pair(pair)
        return self.rate_to_base(base_ccy) / self.rate_to_base(quote_ccy)


def cross_mid(pair: str, rates: Mapping[str, float] | FXRates, basis: float = 0.0) -> float:
    """Mid of a cross from its two USD legs, times (1 + basis).

        EURJPY = EURUSD × USDJPY × (1 + basis)
        EURGBP = EURUSD / GBPUSD × (1 + basis)

    `rates` is either a mapping pair → mid (e.g. {"EURUSD": 1.08,
    "USDJPY": 150.0}) or an `FXRates`, from which the legs are implied.
    `basis` is a fraction (0.002 = 20 bp rich). Raises ValueError for a pair
    that is not a cross, KeyError for a missing leg.
    """
    try:
        leg1, leg2, op = CROSS_LEGS[pair]
    except KeyError:
        raise ValueError(f"{pair!r} is not a derived cross; crosses: {sorted(CROSS_LEGS)}") from None
    if isinstance(rates, FXRates):
        a, b = rates.pair_mid(leg1), rates.pair_mid(leg2)
    else:
        a = _check_positive(f"{leg1} mid", rates[leg1])
        b = _check_positive(f"{leg2} mid", rates[leg2])
    raw = a * b if op == "mul" else a / b
    return raw * (1.0 + basis)


def cip_forward(spot: float, z_dom: float, z_for: float, tau: float) -> float:
    """Covered-interest-parity forward: F = S · e^{(z_dom − z_for) τ}.

    Convention, precisely:
      * `spot` S is quoted as units of the DOMESTIC currency per ONE unit of
        the FOREIGN currency — i.e. the pair's quote currency is domestic and
        its base currency is foreign (EURUSD: domestic USD, foreign EUR;
        USDJPY: domestic JPY, foreign USD).
      * `z_dom` and `z_for` are continuously-compounded zero rates (decimal,
        0.05 = 5%) of the domestic and foreign currency for maturity τ.
      * `tau` is the time to delivery in years (day clock: days / 252), ≥ 0.
      * The returned forward F uses the same quote convention as S.

    Equivalently F = S · df_for(τ) / df_dom(τ): the higher-yielding currency
    trades at a forward discount. Raises ValueError on S ≤ 0 or τ < 0.
    """
    s = _check_positive("spot", spot)
    t = float(tau)
    if not math.isfinite(t) or t < 0.0:
        raise ValueError(f"tau must be a finite non-negative year fraction, got {tau!r}")
    return s * math.exp((z_dom - z_for) * t)


def pips(pair: str, price_diff: float) -> float:
    """Express a price difference of `pair` in pips (price_diff / pip)."""
    return price_diff / _pair(pair)[2]
