"""
exchange/firm_types/pc_math.py — the private-capital formulas that are not
the waterfall (docs/MULTI_ASSET_IMPLEMENTATION.md §20.3–§20.4).

Pure functions, no I/O, no numpy.

Appraisal smoothing (§20.4). Holdings are re-appraised once per period close:

    mark_t = α · V_t + (1 − α) · mark_{t−1}          mark_0 = cost

so the reported return is approximately r*_t = α r_t + (1 − α) r*_{t−1}:
Var(r*) = α / (2 − α) · Var(r), first-order autocorrelation ρ₁ = 1 − α.
Geltner desmoothing inverts it:  r_t ≈ (r*_t − (1 − α) r*_{t−1}) / α.

Performance (§20.3), t in fund-years:

    DPI  = Σ distributions / Σ paid-in
    RVPI = NAV / Σ paid-in
    TVPI = DPI + RVPI
    IRR  : Σ_t CF_t / (1 + IRR)^t + NAV / (1 + IRR)^t_now = 0
           Newton from 0.1 (50 iterations), bisection fallback on [−0.99, 10]
"""

from __future__ import annotations

import math
from typing import Iterable, Sequence


# ---------------------------------------------------------------------------
# Smoothing
# ---------------------------------------------------------------------------

def appraise(mark_prev: float, model: float, alpha: float) -> float:
    """One appraisal: α · model + (1 − α) · previous mark."""
    return alpha * model + (1.0 - alpha) * mark_prev


def smooth_returns(returns: Sequence[float], alpha: float,
                   r0: float = 0.0) -> list[float]:
    """r*_t = α r_t + (1 − α) r*_{t−1}, starting from r*_0 = r0."""
    out, prev = [], r0
    for r in returns:
        prev = alpha * r + (1.0 - alpha) * prev
        out.append(prev)
    return out


def desmooth_returns(reported: Sequence[float], alpha: float,
                     r0: float = 0.0) -> list[float]:
    """Geltner: r_t = (r*_t − (1 − α) r*_{t−1}) / α  (r*_0 = r0)."""
    if alpha <= 0:
        raise ValueError("alpha must be > 0")
    out, prev = [], r0
    for rs in reported:
        out.append((rs - (1.0 - alpha) * prev) / alpha)
        prev = rs
    return out


def variance_ratio(alpha: float) -> float:
    """Var(r*) / Var(r) for i.i.d. r under the smoothing: α / (2 − α)."""
    return alpha / (2.0 - alpha)


def returns_of(levels: Sequence[float]) -> list[float]:
    """Simple returns of a level series (a non-positive level gives 0)."""
    return [(b / a - 1.0) if a > 0 else 0.0 for a, b in zip(levels, levels[1:])]


def levels_from(start: float, returns: Iterable[float]) -> list[float]:
    """Chain-link returns into a level path starting at `start`."""
    out = [start]
    for r in returns:
        out.append(out[-1] * (1.0 + r))
    return out


def autocorr1(xs: Sequence[float]) -> float:
    """First-order autocorrelation (0 for a series too short or flat)."""
    n = len(xs)
    if n < 3:
        return 0.0
    mu = sum(xs) / n
    var = sum((x - mu) ** 2 for x in xs)
    if var <= 0:
        return 0.0
    return sum((xs[i] - mu) * (xs[i - 1] - mu) for i in range(1, n)) / var


# ---------------------------------------------------------------------------
# Performance
# ---------------------------------------------------------------------------

def multiples(paid_in: float, distributions: float, nav: float) -> dict[str, float]:
    """DPI, RVPI, TVPI (all 0 before any capital is paid in)."""
    if paid_in <= 0:
        return {"dpi": 0.0, "rvpi": 0.0, "tvpi": 0.0}
    dpi = distributions / paid_in
    rvpi = nav / paid_in
    return {"dpi": dpi, "rvpi": rvpi, "tvpi": dpi + rvpi}


def npv(rate: float, flows: Sequence[tuple[float, float]]) -> float:
    """Σ CF / (1 + rate)^t over (t, CF) pairs."""
    base = 1.0 + rate
    return sum(cf / base ** t for t, cf in flows)


def _dnpv(rate: float, flows: Sequence[tuple[float, float]]) -> float:
    base = 1.0 + rate
    return sum(-t * cf / base ** (t + 1.0) for t, cf in flows)


def irr(flows: Sequence[tuple[float, float]], nav: float = 0.0,
        t_now: float | None = None) -> float | None:
    """IRR of dated cash flows plus a terminal NAV at t_now.

    `flows` are (t fund-years, CF) with CF < 0 paid in and > 0 distributed.
    Newton from 0.1 for 50 iterations; when that fails to converge inside
    (−0.99, 10), bracketed bisection on [−0.99, 10]. None when there is no
    sign change (no root: e.g. nothing paid in yet).
    """
    pts = [(float(t), float(cf)) for t, cf in flows if cf]
    if nav:
        last = max([t for t, _ in pts], default=0.0)
        pts.append((float(t_now if t_now is not None else last), float(nav)))
    if not pts or not any(cf < 0 for _, cf in pts) or not any(cf > 0 for _, cf in pts):
        return None
    r = 0.1
    for _ in range(50):
        f = npv(r, pts)
        d = _dnpv(r, pts)
        if d == 0 or math.isnan(d):
            break
        step = f / d
        r_new = r - step
        if not (-0.99 < r_new < 10.0) or math.isnan(r_new):
            break
        if abs(r_new - r) < 1e-12:
            return r_new
        r = r_new
    else:
        if abs(npv(r, pts)) < 1e-7 * max(1.0, max(abs(c) for _, c in pts)):
            return r
    return irr_bisect(pts)


def irr_bisect(pts: Sequence[tuple[float, float]], lo: float = -0.99,
               hi: float = 10.0, iters: int = 200) -> float | None:
    """Bisection for the IRR on [lo, hi]; None without a sign change."""
    f_lo, f_hi = npv(lo, pts), npv(hi, pts)
    if f_lo == 0:
        return lo
    if f_hi == 0:
        return hi
    if (f_lo > 0) == (f_hi > 0):
        return None
    for _ in range(iters):
        mid = (lo + hi) / 2.0
        f_mid = npv(mid, pts)
        if (f_mid > 0) == (f_lo > 0):
            lo, f_lo = mid, f_mid
        else:
            hi = mid
        if hi - lo < 1e-12:
            break
    return (lo + hi) / 2.0
