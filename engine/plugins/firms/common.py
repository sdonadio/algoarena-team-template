"""
plugins/firms/common.py — helpers the M27 firm types share.

Pure: every helper returns FirmActions (exchange/firms.py applies them) or a
number. The liquidity payer is §18.4's rule for any cash a firm owes on a
tick — redemptions there, catastrophe claims and pension benefits here: pay
from the treasury and the seats' settled cash above maintenance; a shortfall
closes `force_frac` of every position per tick until the cash is there.
"""

from __future__ import annotations

import math
from typing import Any

DAYS_PER_YEAR = 252.0         # day-clock days per year (the M10 clock)
FALLBACK_RATE = 0.045         # flat continuous rate when no curve is live
EPS = 1e-6


def event(kind: str, message: str, data: dict) -> Any:
    """A FirmAction that emits FirmEvent `kind`."""
    from exchange.firms import FirmAction
    return FirmAction("event", data={"event": kind, "data": data}, note=message)


def positive(value: Any, name: str) -> float:
    """A finite number > 0, else FirmError FIRM_BAD_INSTRUCTION."""
    from exchange.firms import FirmError
    try:
        x = float(value)
    except (TypeError, ValueError):
        raise FirmError("FIRM_BAD_INSTRUCTION", f"{name} must be a number")
    if not x > 0 or math.isinf(x) or math.isnan(x):
        raise FirmError("FIRM_BAD_INSTRUCTION", f"{name} must be > 0")
    return x


def num(params: dict, key: str, lo: float, hi: float) -> float:
    """params[key] as a float in [lo, hi] (ValueError naming the term)."""
    v = params[key]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or math.isnan(v):
        raise ValueError(f"{key} must be a number")
    if not lo <= float(v) <= hi:
        raise ValueError(f"{key}={v} outside [{lo:g}, {hi:g}]")
    return float(v)


def df(curve: Any, t: float, spread: float = 0.0) -> float:
    """Discount factor at t years on `curve` (+ a continuous spread);
    the flat FALLBACK_RATE when no curve is live."""
    t = max(0.0, float(t))
    if curve is not None:
        try:
            return float(curve.df(t)) * math.exp(-spread * t)
        except Exception:
            pass
    return math.exp(-(FALLBACK_RATE + spread) * t)


def zero(curve: Any, t: float) -> float:
    """The continuous zero rate at t (FALLBACK_RATE without a curve)."""
    if curve is not None:
        try:
            return float(curve.zero(max(0.0, float(t))))
        except Exception:
            pass
    return FALLBACK_RATE


class Bumped:
    """A curve shifted in parallel by `bp` (for DV01 / SCR_ir revaluation)
    without building a new ZeroCurve: df(t) × e^{−bp/1e4 · t}."""

    def __init__(self, curve: Any, bp: float) -> None:
        self.curve = curve
        self.shift = float(bp) / 1e4

    def df(self, t: float) -> float:
        return df(self.curve, t) * math.exp(-self.shift * t)

    def zero(self, t: float) -> float:
        return zero(self.curve, t) + self.shift


def cash_base(view: Any, rate_to_base: Any) -> float:
    """A seat's cash over every currency in base."""
    return sum(float(a) * rate_to_base(c) for c, a in view.cash_by_ccy.items())


def available(firm: Any, ctx: Any, floor: bool = True) -> tuple[float, dict[str, float]]:
    """(treasury USD + seats' settled USD above maintenance, excess per seat)."""
    excess: dict[str, float] = {}
    for b in firm.seats:
        v = ctx.seat_view(b)
        if not v.connected:
            continue
        x = float(v.cash_by_ccy.get("USD", 0.0)) - (v.maintenance if floor else 0.0)
        if x > EPS:
            excess[b] = x
    return float(firm.treasury_by_ccy.get("USD", 0.0)) + sum(excess.values()), excess


def sweep(firm: Any, excess: dict[str, float], need: float, note: str) -> list[Any]:
    """Seats → treasury, pro rata to their excess settled cash (a capital
    move inside the firm: flow-adjusted on each seat's own equity path)."""
    from exchange.firms import FirmAction
    if need <= EPS or not excess:
        return []
    total = sum(excess.values())
    take = min(need, total)
    out = []
    for b, x in sorted(excess.items()):
        amt = take * x / total
        if amt > EPS:
            out.append(FirmAction("transfer", amt, "USD", src=f"seat:{b}",
                                  dst=f"treasury:{firm.id}",
                                  data={"flow_adjust": True}, note=note))
    return out


def pay_or_deleverage(firm: Any, ctx: Any, owed: float, dst: str, *,
                      reason: str, event_kind: str, force_frac: float
                      ) -> tuple[list[Any], float, bool]:
    """Pay `owed` USD to `dst` now from the treasury and the seats' excess
    cash; a shortfall closes `force_frac` of every position this tick.

    Returns (actions, paid, sliced). A firm with no position left pays every
    positive cash balance and stops slicing (the rest stays owed)."""
    from exchange.firms import FirmAction
    if owed <= EPS:
        return [], 0.0, False
    seats = [b for b in firm.seats if ctx.seat_view(b).connected]
    flat = all(not any(ctx.seat_view(b).positions.values())
               or ctx.seat_view(b).liquidated for b in seats)
    avail, excess = available(firm, ctx, floor=not flat)
    pay = min(owed, max(0.0, avail))
    acts: list[Any] = []
    if pay > EPS:
        treas = float(firm.treasury_by_ccy.get("USD", 0.0))
        acts += sweep(firm, excess, pay - treas, f"{reason} sweep")
        acts.append(FirmAction("transfer", pay, "USD", src=f"treasury:{firm.id}",
                               dst=dst, note=f"{reason} paid"))
    short = owed - pay
    sliced = False
    if short > EPS and not flat:
        sliced = True
        acts.append(FirmAction("deleverage", data={
            "frac": float(force_frac), "reason": reason, "seats": seats,
            "shortfall": round(short, 2)}, note=f"forced deleveraging ({reason})"))
        acts.append(event(event_kind, f"{firm.id} is ${short:,.0f} short of its "
                          f"{reason}: the venue closes {force_frac:.0%} of every "
                          "position this tick",
                          {"shortfall": round(short, 2), "paid": round(pay, 2),
                           "slice": True, "reason": reason}))
    return acts, pay, sliced
