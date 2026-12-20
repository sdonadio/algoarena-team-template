"""
exchange/firm_types/house_pb.py — the house prime-broker line (M18 §18.5).

Until M19 a hedge fund borrows from the venue's own prime broker:

    limit   = pb_limit_mult × NAV                 (recomputed each revalue)
    drawn   = Σ_seat max(0, −cash_in_base(seat))  (negative cash is the loan)
    rate    = zero(0.25) + pb_spread_bp / 1e4     (flat 4.5% + spread without rates)
    interest per tick on a seat = max(0, −cash_base) × rate / (252 × TICKS_PER_DAY)

The interest is credited to `house:pb` (it leaves the system, a logged
leak). No haircut model: the house PB lends against NAV; M17's per-seat
maintenance loop stays the liquidation path. M19 replaces this line with a
student bank where the firm's `params["pb"]` names one (`lender()` is the
hook: anything other than "house" is resolved by the bank type).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

FLAT_FUNDING_RATE = 0.045       # the 3M zero when rates are not enabled
HOUSE_ACCOUNT = "house:pb"


@dataclass(frozen=True)
class PBLine:
    """One fund's line: who lends, how much, what is drawn, at what rate."""

    lender: str
    limit: float
    drawn: float
    rate: float                 # per year
    # True when the lender (an M19 bank) charges the interest itself; the
    # hedge fund's on_tick then posts none to the house PB.
    lender_charges: bool = False

    @property
    def headroom(self) -> float:
        return max(0.0, self.limit - self.drawn)

    @property
    def over(self) -> bool:
        return self.drawn > self.limit + 1e-6

    def to_dict(self) -> dict[str, Any]:
        return {"lender": self.lender, "limit": round(self.limit, 2),
                "drawn": round(self.drawn, 2), "rate": round(self.rate, 6),
                "headroom": round(self.headroom, 2)}


class HousePrimeBroker:
    """The venue's own PB: a line of `pb_limit_mult × NAV` at funding + spread."""

    name = "house"

    @staticmethod
    def funding_rate(curve: Any) -> float:
        """zero(0.25) off the live USD curve, else the flat 4.5%."""
        if curve is not None:
            try:
                return float(curve.zero(0.25))
            except Exception:
                pass
        return FLAT_FUNDING_RATE

    @staticmethod
    def drawn(cash_base_by_seat: Mapping[str, float]) -> float:
        """Σ max(0, −cash) over the fund's seats (base currency)."""
        return sum(max(0.0, -float(c)) for c in cash_base_by_seat.values())

    def line(self, nav: float, cash_base_by_seat: Mapping[str, float],
             params: Mapping[str, Any], curve: Any = None) -> PBLine:
        mult = float(params.get("pb_limit_mult", 2.0))
        spread = float(params.get("pb_spread_bp", 150.0)) / 1e4
        return PBLine(lender=str(params.get("pb") or "house"),
                      limit=max(0.0, mult * max(0.0, float(nav))),
                      drawn=self.drawn(cash_base_by_seat),
                      rate=self.funding_rate(curve) + spread)

    @staticmethod
    def interest_per_tick(cash_base: float, rate: float, ticks_per_day: int) -> float:
        """One tick of interest on a seat's loan (0 for a seat with cash)."""
        return max(0.0, -float(cash_base)) * float(rate) / (252.0 * max(1, int(ticks_per_day)))
