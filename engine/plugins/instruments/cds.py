"""Credit default swap math (multi-asset M21, §21.2–§21.4).

Pure functions on plain numbers — no InstrumentSpec, no engine state — plus
the class validator the spec registry calls (``validate_params``). The engine
glue is plugins/instruments/credit_integration.py and exchange/credit_derivs.py.

Conventions
-----------
* Time is the venue day index; a year is :data:`DAYS_PER_YEAR` (252) days.
  ``t`` in years = days / 252.
* Premium dates fall every ``premium_period_days`` (63 = a quarter) from
  ``first_coupon_day``; the last date is the maturity (a short stub if the
  schedule does not divide). For a seasoned contract today is ``t_0 = 0``;
  the first accrual fraction is ``α_1 = days_to_next_coupon / 252`` and every
  other one ``(date_i − date_{i−1}) / 252`` (``63/252 = 0.25``).
* Discount factors come from any curve with ``df(t_years)`` (the M10 USD
  ``ZeroCurve``).
* Spreads and coupons are in basis points; upfronts and accrued are per unit
  of notional (multiply by the contract notional N, 100,000 by default).
  A positive upfront is paid by the protection BUYER.

::

    hazard     λ : solve s_par(λ) = s_target   (flat hazard per issuer)
    survival   Q(t) = e^{−λ t}
    RPV01      = Σ α_i · df(t_i) · (Q(t_{i−1}) + Q(t_i)) / 2     (accrual on default)
    PROT       = (1 − R) · Σ df((t_{i−1} + t_i)/2) · (Q(t_{i−1}) − Q(t_i))
    s_par      = PROT / RPV01 × 1e4
    upfront U  = (s − C) / 1e4 × RPV01(λ(s))
    accrued AI = C / 1e4 × (day − last_coupon_day) / 252
    CS01       = RPV01 × N / 1e4                ($ per bp per contract)

The spec (§21.2) solves λ by bisection on [1e-9, 5] with 100 iterations;
:func:`hazard_bisect` is that, verbatim. The engine reprices every tick, so
it uses :func:`calibrate_hazard` — Newton's method safeguarded by the same
bracket (and warm-started from the last tick's λ) — which converges to the
same root to machine precision in a handful of steps. The tests check the two
agree to 1e-12.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable, Protocol

DAYS_PER_YEAR: int = 252
PERIOD_DAYS: int = 63
NOTIONAL: float = 100_000.0
TENOR_DAYS: int = 1_260                  # 5Y = 20 quarters of 63 days
HAZARD_LO: float = 1e-9
HAZARD_HI: float = 5.0
BISECT_ITERS: int = 100

#: Standard coupons (§21.2): 100 bp for BBB and above, 500 bp below.
IG_RATINGS: frozenset[str] = frozenset({"GOVT", "AAA", "AA", "A", "BBB"})
IG_COUPON_BP: float = 100.0
HY_COUPON_BP: float = 500.0


class DiscountCurve(Protocol):
    """Anything with ``df(t_years) -> float``."""

    def df(self, t: float) -> float:  # pragma: no cover - protocol
        """Discount factor at ``t`` years."""
        ...


def standard_coupon_bp(rating: str) -> float:
    """100 bp for an investment-grade rating (BBB and above), else 500 bp."""
    return IG_COUPON_BP if rating in IG_RATINGS else HY_COUPON_BP


def credit_triangle(spread_bp: float, recovery: float) -> float:
    """λ ≈ s / (1 − R): the credit triangle (the calibration's start)."""
    if not 0.0 <= recovery < 1.0:
        raise ValueError(f"recovery must be in [0, 1), got {recovery!r}")
    return spread_bp / 1e4 / (1.0 - recovery)


# --------------------------------------------------------------------------
# Schedule
# --------------------------------------------------------------------------

def premium_dates(maturity_day: int, first_coupon_day: int,
                  period_days: int = PERIOD_DAYS) -> list[int]:
    """Every premium date of a contract: ``first_coupon_day + k·period``
    while before the maturity, then the maturity itself.

    Raises:
        ValueError: on a non-positive period or first date after maturity.
    """
    period = int(period_days)
    if period < 1:
        raise ValueError(f"premium_period_days must be >= 1, got {period_days!r}")
    first, mat = int(first_coupon_day), int(maturity_day)
    if first > mat:
        raise ValueError(f"first_coupon_day {first} is after maturity_day {mat}")
    return list(range(first, mat, period)) + [mat]


def remaining_dates(day: int, maturity_day: int, first_coupon_day: int,
                    period_days: int = PERIOD_DAYS) -> list[int]:
    """Premium dates strictly after ``day`` (empty once matured)."""
    return [d for d in premium_dates(maturity_day, first_coupon_day, period_days)
            if d > int(day)]


def last_coupon_day(day: int, start_day: int, maturity_day: int,
                    first_coupon_day: int, period_days: int = PERIOD_DAYS) -> int:
    """The accrual start for ``day``: the latest premium date ``<= day``, or
    the contract's ``start_day`` (its listing) before the first one."""
    last = int(start_day)
    for d in premium_dates(maturity_day, first_coupon_day, period_days):
        if d <= int(day):
            last = d
        else:
            break
    return last


def is_coupon_day(day: int, maturity_day: int, first_coupon_day: int,
                  period_days: int = PERIOD_DAYS) -> bool:
    """True when ``day`` is one of the contract's premium dates."""
    return int(day) in premium_dates(maturity_day, first_coupon_day, period_days)


def accrual_fraction(day: int, start_day: int, maturity_day: int,
                     first_coupon_day: int, period_days: int = PERIOD_DAYS) -> float:
    """α of the period that ENDS on ``day`` (a premium date):
    (day − previous date, or the start) / 252."""
    prev = last_coupon_day(int(day) - 1, start_day, maturity_day,
                           first_coupon_day, period_days)
    return (int(day) - prev) / DAYS_PER_YEAR


def accrued(coupon_bp: float, day: int, last_coupon: int) -> float:
    """AI per unit notional: C / 1e4 × (day − last_coupon_day) / 252."""
    return coupon_bp / 1e4 * max(0, int(day) - int(last_coupon)) / DAYS_PER_YEAR


# --------------------------------------------------------------------------
# The grid: everything in the legs that does not depend on λ
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Grid:
    """Times, accrual fractions and discount factors of one contract's
    remaining premium periods, priced today. ``t[0] = 0``."""

    t: tuple[float, ...]
    alpha: tuple[float, ...]
    df_end: tuple[float, ...]
    df_mid: tuple[float, ...]

    @property
    def n(self) -> int:
        """Number of remaining periods."""
        return len(self.alpha)


def grid_from_dates(curve: DiscountCurve, day: int, dates: Iterable[int]) -> Grid:
    """The :class:`Grid` for premium ``dates`` (all > ``day``) seen from ``day``.

    Raises:
        ValueError: if ``dates`` is empty or not strictly after ``day``.
    """
    ds = [int(d) for d in dates]
    if not ds:
        raise ValueError("no remaining premium dates (the contract has matured)")
    if ds[0] <= int(day) or any(b <= a for a, b in zip(ds, ds[1:])):
        raise ValueError("premium dates must be increasing and after today")
    t = [0.0] + [(d - int(day)) / DAYS_PER_YEAR for d in ds]
    alpha = tuple(t[i] - t[i - 1] for i in range(1, len(t)))
    df_end = tuple(curve.df(t[i]) for i in range(1, len(t)))
    df_mid = tuple(curve.df(0.5 * (t[i - 1] + t[i])) for i in range(1, len(t)))
    return Grid(tuple(t), alpha, df_end, df_mid)


def contract_grid(curve: DiscountCurve, day: int, maturity_day: int,
                  first_coupon_day: int, period_days: int = PERIOD_DAYS) -> Grid:
    """The grid of a listed contract today (see :func:`remaining_dates`)."""
    return grid_from_dates(curve, day, remaining_dates(
        day, maturity_day, first_coupon_day, period_days))


def quarterly_grid(curve: DiscountCurve, quarters: int = 20) -> Grid:
    """``quarters`` full 63-day periods from today (the §21.2 oracle grid)."""
    return grid_from_dates(curve, 0, [PERIOD_DAYS * (i + 1) for i in range(int(quarters))])


# --------------------------------------------------------------------------
# Legs
# --------------------------------------------------------------------------

def legs(lam: float, grid: Grid, recovery: float) -> tuple[float, float]:
    """(RPV01, PROT) per unit notional at flat hazard ``lam``."""
    t, a, de, dm = grid.t, grid.alpha, grid.df_end, grid.df_mid
    q_prev = 1.0
    rp = pr = 0.0
    for i in range(grid.n):
        q = math.exp(-lam * t[i + 1])
        rp += a[i] * de[i] * (q_prev + q)
        pr += dm[i] * (q_prev - q)
        q_prev = q
    return 0.5 * rp, (1.0 - recovery) * pr


def _legs_d(lam: float, grid: Grid, recovery: float) -> tuple[float, float, float, float]:
    """(RPV01, PROT, dRPV01/dλ, dPROT/dλ)."""
    t, a, de, dm = grid.t, grid.alpha, grid.df_end, grid.df_mid
    q_prev, tq_prev = 1.0, 0.0
    rp = pr = drp = dpr = 0.0
    for i in range(grid.n):
        ti = t[i + 1]
        q = math.exp(-lam * ti)
        tq = ti * q
        w = a[i] * de[i]
        rp += w * (q_prev + q)
        drp -= w * (tq_prev + tq)
        pr += dm[i] * (q_prev - q)
        dpr += dm[i] * (tq - tq_prev)
        q_prev, tq_prev = q, tq
    lgd = 1.0 - recovery
    return 0.5 * rp, lgd * pr, 0.5 * drp, lgd * dpr


def par_spread_bp(lam: float, grid: Grid, recovery: float) -> float:
    """s_par = PROT / RPV01 × 1e4 at hazard ``lam``."""
    rp, pr = legs(lam, grid, recovery)
    return pr / rp * 1e4


def hazard_bisect(spread_bp: float, grid: Grid, recovery: float,
                  lo: float = HAZARD_LO, hi: float = HAZARD_HI,
                  iters: int = BISECT_ITERS) -> float:
    """§21.2 verbatim: bisection on [lo, hi], ``iters`` iterations, for the
    flat hazard whose par spread is ``spread_bp``.

    Raises:
        ValueError: on a negative spread or a recovery outside [0, 1).
    """
    _check(spread_bp, recovery)
    s = spread_bp / 1e4
    for _ in range(int(iters)):
        mid = 0.5 * (lo + hi)
        rp, pr = legs(mid, grid, recovery)
        if pr - s * rp < 0.0:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def calibrate_hazard(spread_bp: float, grid: Grid, recovery: float,
                     guess: float | None = None, tol: float = 1e-15,
                     max_iter: int = 60) -> float:
    """The flat hazard repricing ``spread_bp`` — the same root as
    :func:`hazard_bisect`, by Newton's method kept inside the bisection
    bracket [1e-9, 5]. Starts from ``guess`` (the last tick's λ) or the
    credit triangle.

    Raises:
        ValueError: on a negative spread or a recovery outside [0, 1).
    """
    _check(spread_bp, recovery)
    s = spread_bp / 1e4
    lo, hi = HAZARD_LO, HAZARD_HI
    lam = guess if guess is not None and lo < guess < hi else credit_triangle(spread_bp, recovery)
    lam = min(max(lam, lo), hi)
    for _ in range(int(max_iter)):
        rp, pr, drp, dpr = _legs_d(lam, grid, recovery)
        f = pr - s * rp
        if f < 0.0:
            lo = max(lo, lam)
        else:
            hi = min(hi, lam)
        df_ = dpr - s * drp
        new = lam - f / df_ if df_ > 0 else 0.5 * (lo + hi)
        if not lo <= new <= hi:
            new = 0.5 * (lo + hi)
        if abs(new - lam) <= tol * max(1.0, lam):
            return new
        lam = new
    return lam


def _check(spread_bp: float, recovery: float) -> None:
    if not math.isfinite(spread_bp) or spread_bp < 0:
        raise ValueError(f"spread must be a finite non-negative bp figure, got {spread_bp!r}")
    if not 0.0 <= recovery < 1.0:
        raise ValueError(f"recovery must be in [0, 1), got {recovery!r}")


def upfront(spread_bp: float, coupon_bp: float, grid: Grid, recovery: float,
            guess: float | None = None) -> float:
    """U = (s − C)/1e4 × RPV01(λ(s)) per unit notional (buyer pays U > 0)."""
    lam = calibrate_hazard(spread_bp, grid, recovery, guess)
    rp, _ = legs(lam, grid, recovery)
    return (spread_bp - coupon_bp) / 1e4 * rp


def cs01(rpv01: float, notional: float = NOTIONAL) -> float:
    """$ per bp per contract: RPV01 × N / 1e4."""
    return rpv01 * notional / 1e4


def analytics(spread_bp: float, coupon_bp: float, grid: Grid, recovery: float,
              notional: float = NOTIONAL, guess: float | None = None) -> dict[str, float]:
    """One contract's numbers at ``spread_bp``: {hazard, rpv01, prot,
    par_spread_bp, upfront (per unit), upfront_pts (per 100), cs01,
    survival_5y}."""
    lam = calibrate_hazard(spread_bp, grid, recovery, guess)
    rp, pr = legs(lam, grid, recovery)
    u = (spread_bp - coupon_bp) / 1e4 * rp
    return {"hazard": lam, "rpv01": rp, "prot": pr,
            "par_spread_bp": pr / rp * 1e4 if rp else spread_bp,
            "upfront": u, "upfront_pts": 100.0 * u, "cs01": cs01(rp, notional),
            "survival_5y": math.exp(-lam * 5.0)}


# --------------------------------------------------------------------------
# The index (§21.4)
# --------------------------------------------------------------------------

def index_intrinsic(names: Iterable[tuple[float, float, float, float]]) -> tuple[float, float, float]:
    """Intrinsic (spread, upfront, mean RPV01) from constituents given as
    ``(weight, spread_bp, rpv01, upfront_at_index_coupon)``:

        s_int = Σ w s RPV01 / Σ w RPV01      U_int = Σ w U / Σ w

    Weights are normalised over the names passed (the non-defaulted ones).

    Raises:
        ValueError: if no name has positive weight.
    """
    rows = [(float(w), float(s), float(r), float(u)) for w, s, r, u in names if w > 0]
    wsum = sum(w for w, *_ in rows)
    if wsum <= 0:
        raise ValueError("an index needs at least one live constituent")
    num = sum(w * s * r for w, s, r, _ in rows)
    den = sum(w * r for w, _, r, _ in rows)
    u = sum(w * x for w, _, _, x in rows) / wsum
    return num / den, u, den / wsum


def default_payment(weight: float, final_price: float, notional: float = NOTIONAL,
                    qty: float = 1.0, factor_scale: float = 1.0) -> float:
    """Protection payment for a defaulted name: w × (1 − FP/100) × N × qty
    (× ``factor_scale`` for a single-name contract's own factor)."""
    return weight * (1.0 - final_price / 100.0) * notional * qty * factor_scale


# --------------------------------------------------------------------------
# Spec validation (plugins/instruments/spec.py CLASS_MODULES hook)
# --------------------------------------------------------------------------

def validate_params(spec: Any) -> None:
    """Raise ValueError if a CDS / CDS index InstrumentSpec cannot be listed.

    Params: issuer (single name), coupon_bp > 0, recovery in [0, 1),
    maturity_day > first_coupon_day - 1, premium_period_days >= 1,
    notional > 0; the index adds constituents (non-empty), weights,
    factor in [0, 1] and series >= 1. A CDS is cash_t0 (upfront at the fill)
    with the cds_lite margin model.
    """
    p = spec.params
    sym = spec.symbol
    if spec.settlement != "cash_t0":
        raise ValueError(f"{sym}: a CDS settles its upfront in cash (cash_t0)")
    try:
        coupon = float(p["coupon_bp"])
        recovery = float(p["recovery"])
        mat = int(p["maturity_day"])
        first = int(p["first_coupon_day"])
        period = int(p.get("premium_period_days", PERIOD_DAYS))
        notional = float(p.get("notional", NOTIONAL))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{sym}: a CDS needs numeric params coupon_bp, recovery, "
                         f"maturity_day, first_coupon_day ({exc})") from None
    if not coupon > 0:
        raise ValueError(f"{sym}: coupon_bp must be > 0")
    if not 0.0 <= recovery < 1.0:
        raise ValueError(f"{sym}: recovery must be in [0, 1)")
    if period < 1:
        raise ValueError(f"{sym}: premium_period_days must be >= 1")
    if first > mat:
        raise ValueError(f"{sym}: first_coupon_day must not be after maturity_day")
    if not notional > 0:
        raise ValueError(f"{sym}: notional must be > 0")
    if spec.asset_class == "cds":
        if not p.get("issuer"):
            raise ValueError(f"{sym}: a single-name CDS needs an issuer")
        return
    cons = p.get("constituents")
    if not isinstance(cons, (list, tuple)) or not cons:
        raise ValueError(f"{sym}: an index needs a non-empty constituents list")
    weights = p.get("weights") or {}
    if set(weights) - set(cons):
        raise ValueError(f"{sym}: weights name a non-constituent")
    factor = float(p.get("factor", 1.0))
    if not 0.0 <= factor <= 1.0:
        raise ValueError(f"{sym}: factor must be in [0, 1]")
    if int(p.get("series", 1)) < 1:
        raise ValueError(f"{sym}: series must be >= 1")
