"""Fixed-coupon bond math (multi-asset M10, §10.3) and the ZN future mark (§10.4).

Pure functions on plain numbers - no InstrumentSpec, no engine state - so the
exchange integration step can wrap them however the spec model ends up.

Conventions
-----------
* Time is the venue day index. A year is :data:`DAYS_PER_YEAR` (252) day
  indices; a coupon period is ``252 / frequency`` day indices. Remaining
  coupons fall on ``next_coupon_day + i * period`` and the last one must land
  exactly on ``maturity_day``.
* ``t_i = (next_coupon_day + i*period - day) / 252`` years.
* Prices are **per 100 face** unless a function says otherwise; yields and
  coupons are decimals (0.0425 = 4.25%); spreads are basis points.
* ``day`` must satisfy ``day < next_coupon_day <= maturity_day``. On a coupon
  date the coupon is treated as already paid (settlement's ``on_day`` pays
  it), so the caller passes the *following* coupon date - use
  :func:`next_coupon_after` to derive it from the maturity.
* Accrued interest: ``day_count="30/360"`` (the spec default) is
  ``c * d / (360/frequency)`` with ``d = day - last_coupon_day`` counted in day
  indices (1 day index = 1 calendar day). ``day_count="ACT/252"`` uses the
  coupon period in day indices (``252/frequency``) as the denominator instead,
  so accrued reaches exactly one coupon on the coupon date and the clean price
  is continuous across it. See the M10 report for why both exist.

All validation failures raise :class:`ValueError`; the engine calls these via
its plugin ``try/except``.
"""
from __future__ import annotations

import math
from typing import Literal, Protocol

DAYS_PER_YEAR: int = 252
DayCount = Literal["30/360", "ACT/252"]

_NEWTON_ITERS = 20
_NEWTON_TOL = 1e-10


class DiscountCurve(Protocol):
    """Anything with ``df(t_years) -> float`` (e.g. plugins.curves.rates.ZeroCurve)."""

    def df(self, t: float) -> float:  # pragma: no cover - protocol
        """Discount factor at ``t`` years."""
        ...


# --------------------------------------------------------------------------
# Schedule
# --------------------------------------------------------------------------

def coupon_period_days(frequency: int) -> int:
    """Coupon period in day indices, ``252 / frequency``.

    Raises:
        ValueError: if ``frequency`` is not a positive integer dividing 252.
    """
    if int(frequency) != frequency or frequency < 1 or DAYS_PER_YEAR % int(frequency):
        raise ValueError(f"frequency must be a positive divisor of {DAYS_PER_YEAR}, got {frequency!r}")
    return DAYS_PER_YEAR // int(frequency)


def next_coupon_after(day: int, maturity_day: int, frequency: int) -> int:
    """Smallest coupon date strictly after ``day`` on the schedule that ends at
    ``maturity_day`` (``maturity_day - k * period``, k >= 0).

    Raises:
        ValueError: if ``day >= maturity_day`` (bond matured) or bad frequency.
    """
    period = coupon_period_days(frequency)
    if day >= maturity_day:
        raise ValueError(f"bond has matured (day {day} >= maturity_day {maturity_day})")
    k = (maturity_day - day - 1) // period
    return maturity_day - k * period


def coupon_days(day: int, maturity_day: int, next_coupon_day: int, frequency: int) -> list[int]:
    """Remaining coupon day indices ``[next_coupon_day, ..., maturity_day]``.

    Raises:
        ValueError: unless ``day < next_coupon_day <= maturity_day`` and
            ``maturity_day - next_coupon_day`` is a whole number of periods.
    """
    period = coupon_period_days(frequency)
    if not day < next_coupon_day <= maturity_day:
        raise ValueError(
            f"need day < next_coupon_day <= maturity_day, got {day}, {next_coupon_day}, {maturity_day}")
    gap = maturity_day - next_coupon_day
    if gap % period:
        raise ValueError(f"maturity_day - next_coupon_day = {gap} is not a multiple of the period {period}")
    return list(range(next_coupon_day, maturity_day + 1, period))


def cash_flows(coupon: float, frequency: int, face: float, day: int,
               maturity_day: int, next_coupon_day: int) -> list[tuple[float, float]]:
    """Remaining cash flows as ``(t_years, amount)`` for ``face`` of principal.

    Each coupon pays ``face * coupon / frequency``; the maturity flow also
    returns ``face``. ``coupon = 0`` gives a single zero-coupon flow.

    Raises:
        ValueError: on a negative coupon, non-positive face or a bad schedule.
    """
    if coupon < 0 or not math.isfinite(coupon):
        raise ValueError(f"coupon must be a finite non-negative rate, got {coupon!r}")
    if face <= 0 or not math.isfinite(face):
        raise ValueError(f"face must be positive, got {face!r}")
    days = coupon_days(day, maturity_day, next_coupon_day, frequency)
    cpn = face * coupon / frequency
    flows: list[tuple[float, float]] = []
    for d in days:
        if cpn == 0 and d != maturity_day:
            continue
        flows.append(((d - day) / DAYS_PER_YEAR, cpn + (face if d == maturity_day else 0.0)))
    return flows


# --------------------------------------------------------------------------
# Accrued, curve price, yield price
# --------------------------------------------------------------------------

def accrued_interest(coupon: float, frequency: int, day: int, next_coupon_day: int,
                     day_count: DayCount = "30/360") -> float:
    """Accrued interest per 100 face since the last coupon date
    (``next_coupon_day - period``); 0 on a coupon date.

    ``30/360``: ``c * d / (360/frequency)``; ``ACT/252``: ``c * d / (252/frequency)``,
    with ``c = 100 * coupon / frequency`` and ``d = day - last_coupon_day``.

    Raises:
        ValueError: on a bad frequency/day_count, or if ``day`` is not inside
            ``[next_coupon_day - period, next_coupon_day)``.
    """
    period = coupon_period_days(frequency)
    last = next_coupon_day - period
    if not last <= day < next_coupon_day:
        raise ValueError(f"day {day} is outside the coupon period [{last}, {next_coupon_day})")
    c = 100.0 * coupon / frequency
    d = day - last
    if day_count == "30/360":
        return c * d / (360.0 / frequency)
    if day_count == "ACT/252":
        return c * d / period
    raise ValueError(f"unknown day_count {day_count!r}")


def dirty_price_curve(curve: DiscountCurve, spread_bp: float, coupon: float, frequency: int,
                      day: int, maturity_day: int, next_coupon_day: int) -> float:
    """Dirty price per 100: ``sum(cf_i * df(t_i) * exp(-s t_i))``, ``s = spread_bp/1e4``.

    Raises:
        ValueError: as :func:`cash_flows`, or on a non-finite spread.
    """
    if not math.isfinite(spread_bp):
        raise ValueError(f"spread_bp must be finite, got {spread_bp!r}")
    s = spread_bp / 1e4
    return sum(a * curve.df(t) * math.exp(-s * t)
               for t, a in cash_flows(coupon, frequency, 100.0, day, maturity_day, next_coupon_day))


def clean_price(curve: DiscountCurve, spread_bp: float, coupon: float, frequency: int,
                day: int, maturity_day: int, next_coupon_day: int,
                day_count: DayCount = "30/360") -> float:
    """Clean price per 100 off a curve plus credit spread: dirty − accrued.

    Raises:
        ValueError: as :func:`dirty_price_curve` / :func:`accrued_interest`.
    """
    return (dirty_price_curve(curve, spread_bp, coupon, frequency, day, maturity_day, next_coupon_day)
            - accrued_interest(coupon, frequency, day, next_coupon_day, day_count))


def _dirty_from_yield(y: float, flows: list[tuple[float, float]], frequency: int) -> tuple[float, float]:
    """(dirty price, d price / d y) at yield ``y`` compounded ``frequency`` times a year."""
    base = 1.0 + y / frequency
    if base <= 0:
        raise ValueError(f"yield {y} <= -frequency: price undefined")
    pv = 0.0
    dpv = 0.0
    for t, a in flows:
        n = frequency * t
        disc = base ** (-n)
        pv += a * disc
        dpv += -a * n * disc / (base * frequency)
    return pv, dpv


def price_from_yield(y: float, coupon: float, frequency: int, day: int, maturity_day: int,
                     next_coupon_day: int, day_count: DayCount = "30/360") -> float:
    """Clean price per 100 at yield ``y``:
    ``sum(cf_i / (1 + y/f)^(f t_i)) − accrued``.

    Raises:
        ValueError: on ``y <= -frequency`` or a bad schedule.
    """
    flows = cash_flows(coupon, frequency, 100.0, day, maturity_day, next_coupon_day)
    pv, _ = _dirty_from_yield(y, flows, frequency)
    return pv - accrued_interest(coupon, frequency, day, next_coupon_day, day_count)


def yield_to_maturity(dirty_price: float, coupon: float, frequency: int, day: int,
                      maturity_day: int, next_coupon_day: int) -> float:
    """Yield (compounded ``frequency`` times a year) that reprices ``dirty_price``
    (per 100). Newton from ``y0 = coupon``, at most 20 iterations, stops when
    ``|Δy| < 1e-10``.

    Raises:
        ValueError: on a non-positive price, a bad schedule, or no convergence.
    """
    if not math.isfinite(dirty_price) or dirty_price <= 0:
        raise ValueError(f"dirty_price must be positive, got {dirty_price!r}")
    flows = cash_flows(coupon, frequency, 100.0, day, maturity_day, next_coupon_day)
    y = float(coupon)
    floor = -frequency * 0.999
    for _ in range(_NEWTON_ITERS):
        pv, dpv = _dirty_from_yield(y, flows, frequency)
        if dpv == 0:
            break
        step = (pv - dirty_price) / dpv
        y_new = y - step
        if y_new <= floor:  # keep 1 + y/f positive
            y_new = 0.5 * (y + floor)
        if abs(y_new - y) < _NEWTON_TOL:
            return y_new
        y = y_new
    pv, _ = _dirty_from_yield(y, flows, frequency)
    if abs(pv - dirty_price) < 1e-8:
        return y
    raise ValueError(f"yield_to_maturity did not converge for dirty_price={dirty_price}")


def dv01(y: float, coupon: float, frequency: int, day: int, maturity_day: int,
         next_coupon_day: int) -> float:
    """Price value of a basis point per 100 face:
    ``(P(y − 1bp) − P(y + 1bp)) / 2`` (positive for a long bond).

    Raises:
        ValueError: as :func:`price_from_yield`.
    """
    flows = cash_flows(coupon, frequency, 100.0, day, maturity_day, next_coupon_day)
    up, _ = _dirty_from_yield(y + 1e-4, flows, frequency)
    dn, _ = _dirty_from_yield(y - 1e-4, flows, frequency)
    return (dn - up) / 2.0


def modified_duration(y: float, coupon: float, frequency: int, day: int, maturity_day: int,
                      next_coupon_day: int) -> float:
    """Modified duration in years: ``DV01 / dirty × 1e4``.

    Raises:
        ValueError: as :func:`price_from_yield`.
    """
    flows = cash_flows(coupon, frequency, 100.0, day, maturity_day, next_coupon_day)
    dirty, _ = _dirty_from_yield(y, flows, frequency)
    return dv01(y, coupon, frequency, day, maturity_day, next_coupon_day) / dirty * 1e4


def dirty_cash(clean_price: float, accrued: float, face: float, qty: float) -> float:
    """Cash for a fill: ``(clean + accrued) / 100 × face × qty`` (buyer pays accrued).

    ``qty`` is signed by the caller's convention; the result carries its sign.

    Raises:
        ValueError: on a non-positive face or non-finite input.
    """
    if face <= 0 or not all(math.isfinite(v) for v in (clean_price, accrued, face, qty)):
        raise ValueError("dirty_cash needs finite inputs and a positive face")
    return (clean_price + accrued) / 100.0 * face * qty


def bond_mark(curve: DiscountCurve, spread_bp: float, coupon: float, frequency: int, day: int,
              maturity_day: int, next_coupon_day: int,
              day_count: DayCount = "30/360") -> dict[str, float]:
    """The §10.3 ``instrument_mark`` in one call:
    ``{yield, dv01, mod_duration, accrued, clean, dirty, spread_bp}`` (per 100).

    Raises:
        ValueError: as the underlying functions.
    """
    dirty = dirty_price_curve(curve, spread_bp, coupon, frequency, day, maturity_day, next_coupon_day)
    ai = accrued_interest(coupon, frequency, day, next_coupon_day, day_count)
    y = yield_to_maturity(dirty, coupon, frequency, day, maturity_day, next_coupon_day)
    d = dv01(y, coupon, frequency, day, maturity_day, next_coupon_day)
    return {"yield": y, "dv01": d, "mod_duration": d / dirty * 1e4, "accrued": ai,
            "clean": dirty - ai, "dirty": dirty, "spread_bp": float(spread_bp)}


# --------------------------------------------------------------------------
# Treasury future (§10.4)
# --------------------------------------------------------------------------

def treasury_future_mark(ust_clean: float, r_3m: float, coupon: float, tau: float) -> float:
    """One-deliverable ZN mark per 100: ``ust_clean × (1 + r_3m·τ) − 100·coupon·τ``.

    Cost of carry: finance the bond at the 3M rate, minus the coupon income
    earned over ``τ`` years to expiry. At ``τ = 0`` the mark equals the bond.

    Args:
        ust_clean: deliverable (UST10Y) clean price per 100.
        r_3m: 3M rate, decimal (e.g. ``curve.zero(0.25)``).
        coupon: deliverable's annual coupon, decimal.
        tau: years to the future's expiry (``(expiry_day - day) / 252``).

    Raises:
        ValueError: on ``tau < 0`` or non-finite input.
    """
    if not all(math.isfinite(v) for v in (ust_clean, r_3m, coupon, tau)):
        raise ValueError("treasury_future_mark needs finite inputs")
    if tau < 0:
        raise ValueError(f"tau must be >= 0, got {tau!r}")
    return ust_clean * (1.0 + r_3m * tau) - 100.0 * coupon * tau


# --------------------------------------------------------------------------
# Spec validation (the class module hook, plugins/instruments/spec.py)
# --------------------------------------------------------------------------

#: Ratings a bond spec may carry (plugins/curves/credit.py:RATINGS).
_RATINGS = ("GOVT", "AAA", "AA", "A", "BBB", "BB", "B", "CCC")


def validate_params(spec) -> None:
    """Raise ValueError if a bond InstrumentSpec cannot be listed (M10 §10.3).

    Params: coupon (annual, decimal), frequency (divides 252), maturity_day
    and issue_day (day-clock indices, issue < maturity), face (> 0),
    day_count ("30/360" | "ACT/252"), rating (GOVT…CCC), curve (currency).
    A bond is a cash instrument: settlement cash_t0 / cash_t2, no margin.
    """
    p = spec.params
    sym = spec.symbol
    if spec.settlement not in ("cash_t0", "cash_t2"):
        raise ValueError(f"{sym}: a bond settles in cash (cash_t0 / cash_t2)")
    try:
        coupon = float(p["coupon"])
        maturity = int(p["maturity_day"])
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"{sym}: a bond needs numeric params coupon and maturity_day") from None
    if not math.isfinite(coupon) or not 0 <= coupon < 1:
        raise ValueError(f"{sym}: coupon must be an annual decimal rate in [0, 1)")
    coupon_period_days(int(p.get("frequency", 2)))
    if int(p.get("issue_day", 0)) >= maturity:
        raise ValueError(f"{sym}: issue_day must be before maturity_day")
    if not float(p.get("face", 1000.0)) > 0:
        raise ValueError(f"{sym}: face must be > 0")
    if p.get("day_count", "30/360") not in ("30/360", "ACT/252"):
        raise ValueError(f"{sym}: day_count must be '30/360' or 'ACT/252'")
    if p.get("rating", "GOVT") not in _RATINGS:
        raise ValueError(f"{sym}: unknown rating {p.get('rating')!r}")
    if not isinstance(p.get("curve", "USD"), str):
        raise ValueError(f"{sym}: curve must be a currency code")
