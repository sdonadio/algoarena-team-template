"""
exchange/financing.py — curve-driven financing rates (multi-asset M10 §10.6).

In a rates week the per-tick carry the exchange charges and pays is no
longer a constant: it is the live USD curve's 3-month zero rate plus or
minus a spread, accrued on the day clock's year (252 × TICKS_PER_DAY ticks):

    borrowed cash   pays  zero(3M) + config.MARGIN_SPREAD          (0.015)
    short notional  pays  zero(3M) × config.BORROW_FEE_FRACTION    (0.2)
    idle cash       earns zero(3M) − config.CASH_RATE_SPREAD       (0.005, floored at 0)

    per_tick(rate) = rate / (252 × TICKS_PER_DAY)

So a Fed decision moves every team's financing, and carry is a real input
to a rates strategy.

`curve_rates(server)` returns None whenever rates_enabled is off (or no
curve exists yet), and the exchange then uses the legacy constants
MARGIN_RATE_PER_TICK / BORROW_FEE_PER_TICK / CASH_INTEREST_PER_TICK exactly
as before — the golden run (§8.12) proves the equity path is unchanged.
Financing still accrues only in a scored week (the caller's gate).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import exchange.config as config

# A day-clock year, in days.
DAYS_PER_YEAR = 252


def per_tick(rate: float) -> float:
    """An annual rate as a per-tick rate on the day clock."""
    return float(rate) / (DAYS_PER_YEAR * max(1, int(config.TICKS_PER_DAY)))


@dataclass(frozen=True)
class FinancingRates:
    """One tick's curve-driven rates (all per tick)."""

    r_3m: float          # the annual 3M zero they were derived from
    margin: float        # on borrowed cash (before any team discount)
    borrow: float        # on short notional
    cash: float          # earned on idle cash

    def margin_for(self, team_id: str) -> float:
        """The margin rate for one team: the margin_plus upgrade's discount
        is kept as the same RATIO to the venue rate it gives today."""
        base = float(config.MARGIN_RATE_PER_TICK)
        if base <= 0:
            return self.margin
        return self.margin * float(config.config_for_team(team_id, "margin_rate")) / base


def curve_rates(server: Any) -> FinancingRates | None:
    """This tick's curve-driven rates, or None (use the legacy constants)."""
    if not server.scenario.flag("rates_enabled"):
        return None
    ms = getattr(server, "market_state", None)
    curve = ms.curve("USD") if ms is not None else None
    if curve is None:
        return None
    r = curve.zero(0.25)
    return FinancingRates(
        r_3m=r,
        margin=per_tick(max(0.0, r + config.MARGIN_SPREAD)),
        borrow=per_tick(max(0.0, r * config.BORROW_FEE_FRACTION)),
        cash=per_tick(max(0.0, r - config.CASH_RATE_SPREAD)),
    )
