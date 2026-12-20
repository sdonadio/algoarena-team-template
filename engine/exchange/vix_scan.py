"""
exchange/vix_scan.py — the ARENA10-complex margin scan with vol-of-vol
stress (multi-asset plan M23 §23.6). Pure function, no engine state.

One scan per ARENA10 complex — the ARENA10 future and its options, the VX
futures, the variance swaps (and M26's notes on ARENA10 when they list) —
replacing the span_lite scan for that underlying while
``vol_products_enabled`` is on::

    scenarios = M12's 21 points (ΔS ∈ {−3..3} × step, Δσ ∈ {−Δv, 0, +Δv})
              + 2 vol-of-vol stress points (ΔS = −3 step, Δσ = +VOV_SCAN_PTS)
                and (ΔS = −3 step, Δσ = +2 × VOV_SCAN_PTS)       VOV default 0.10
    options:   repriced at (S + ΔS, σ + Δσ) (§12.4)
    ΔVIX       = 100 × Δσ (VIX moves one-for-one with the ATM shift)
    VX:        ΔF = β(T_e) × ΔVIX, β(T) = e^{−κT}, κ = VIX_MEAN_REVERSION (6/yr)
               loss = −ΔF × qty × 100
    var swaps: K_fair(T−t) → K_fair + β(T−t) × ΔVIX; loss = −ΔV_t
    req        = max(0, worst loss − Σ long option value)
                 + SPAN_MIN_PER_CONTRACT × Σ|qty|      (options, VX, var swaps)

The two stress points are the lesson: a short-variance or short-VX book that
looks hedged in the 21-point grid shows its true loss only when spot falls
and vol rises together.

M26 reuses :func:`vix_scan_requirement` (notes on ARENA10 add their own
per-scenario loss column through ``extra_losses``).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Sequence

import numpy as np

from exchange import margin_scan as ms

#: Defaults (§D.4); the venue reads exchange.config for the live values.
VOV_SCAN_PTS = 0.10
VIX_MEAN_REVERSION = 6.0
#: Index of the first stress point in the 23-point list.
N_GRID = 21


@dataclass(frozen=True)
class VXPosition:
    """A VX future: signed contracts, $ per index point, days to expiry."""

    qty: float
    days: float
    multiplier: float = 100.0


@dataclass(frozen=True)
class VarSwapPosition:
    """A variance-swap book on one symbol, as the venue's exact ledger.

    a = Σ N_var, frac = t/T elapsed, k_fair = K_fair(T − t) (vol points),
    days = T − t remaining (days), df = df(T − t), qty = Σ contracts (the
    per-contract minimum only).
    """

    a: float
    frac: float
    k_fair: float
    days: float
    df: float = 1.0
    qty: float = 0.0


def scenarios(S: float, price_scan_pct: float, vol_scan_pts: float,
              vov_pts: float = VOV_SCAN_PTS) -> list[tuple[float, float]]:
    """The 23 ``(ΔS, Δσ)`` points: M12's grid, then the two stress points."""
    grid = ms.scan_scenarios(S, price_scan_pct, vol_scan_pts)
    step = price_scan_pct * S
    return grid + [(-3 * step, float(vov_pts)), (-3 * step, 2.0 * float(vov_pts))]


def beta(days: float, kappa: float = VIX_MEAN_REVERSION) -> float:
    """β(T) = e^{−κT}, T in years of 252 days."""
    return math.exp(-float(kappa) * max(0.0, float(days)) / 252.0)


def vx_losses(vx: Sequence[VXPosition], dvix: np.ndarray,
              kappa: float = VIX_MEAN_REVERSION) -> np.ndarray:
    out = np.zeros(len(dvix))
    for p in vx:
        out += -beta(p.days, kappa) * dvix * float(p.qty) * float(p.multiplier)
    return out


def varswap_losses(books: Sequence[VarSwapPosition], dvix: np.ndarray,
                   kappa: float = VIX_MEAN_REVERSION) -> np.ndarray:
    """−ΔV_t per scenario: ΔV = df × a × (1 − frac) × ((K + βΔ)² − K²)."""
    out = np.zeros(len(dvix))
    for b in books:
        k = float(b.k_fair)
        k_new = np.maximum(0.0, k + beta(b.days, kappa) * dvix)
        dv = float(b.df) * float(b.a) * (1.0 - float(b.frac)) * (k_new ** 2 - k * k)
        out += -dv
    return out


def scenario_losses(options: Sequence[ms.Position], S: float, sigma: float,
                    price_fn: ms.PriceFn, vx: Sequence[VXPosition] = (),
                    varswaps: Sequence[VarSwapPosition] = (), *,
                    price_scan_pct: float = 0.05, vol_scan_pts: float = 0.05,
                    vov_pts: float = VOV_SCAN_PTS, kappa: float = VIX_MEAN_REVERSION,
                    equity_offset_only: bool = True,
                    extra_losses: Sequence[Sequence[float]] = ()
                    ) -> tuple[list[float], list[float], list[tuple[float, float]]]:
    """(losses per scenario, base option values, the scenarios).

    ``options`` holds the complex's options, futures and shares as M12
    :class:`margin_scan.Position` rows (futures/shares move with ΔS only).
    """
    scen = scenarios(S, price_scan_pct, vol_scan_pts, vov_pts)
    losses = np.zeros(len(scen))
    base: list[float] = []
    if options:
        l, base = ms._scan(list(options), S, sigma, price_fn, price_scan_pct,
                           vol_scan_pts, equity_offset_only, scenarios=scen)
        losses += np.asarray(l)
    dvix = np.array([100.0 * dv for _, dv in scen])
    if vx:
        losses += vx_losses(vx, dvix, kappa)
    if varswaps:
        losses += varswap_losses(varswaps, dvix, kappa)
    for col in extra_losses:
        losses += np.asarray(col, dtype=float)
    return losses.tolist(), base, scen


def vix_scan_requirement(options: Sequence[ms.Position], S: float, sigma: float,
                         price_fn: ms.PriceFn, vx: Sequence[VXPosition] = (),
                         varswaps: Sequence[VarSwapPosition] = (), *,
                         price_scan_pct: float = 0.05, vol_scan_pts: float = 0.05,
                         vov_pts: float = VOV_SCAN_PTS,
                         kappa: float = VIX_MEAN_REVERSION,
                         min_per_contract: float = 5.0,
                         long_option_credit: bool = True,
                         equity_offset_only: bool = True,
                         extra_losses: Sequence[Sequence[float]] = (),
                         detail: dict | None = None) -> float:
    """The §23.6 requirement for one ARENA10 complex (currency units).

    ``detail`` (optional dict) receives ``losses``, ``worst_index`` (≥ 21 =
    a stress point), ``worst`` and ``credit`` for the dashboard and tests.
    """
    losses, base, scen = scenario_losses(
        options, S, sigma, price_fn, vx, varswaps, price_scan_pct=price_scan_pct,
        vol_scan_pts=vol_scan_pts, vov_pts=vov_pts, kappa=kappa,
        equity_offset_only=equity_offset_only, extra_losses=extra_losses)
    worst = max(losses) if losses else 0.0
    credit = 0.0
    opts = [p for p in options if p.kind == "option"]
    if long_option_credit:
        credit = sum(v * float(p.qty) * float(p.multiplier)
                     for p, v in zip(opts, base) if p.qty > 0)
    n = (sum(abs(float(p.qty)) for p in opts) + sum(abs(float(p.qty)) for p in vx)
         + sum(abs(float(b.qty)) for b in varswaps))
    if detail is not None:
        detail.update({"losses": losses, "worst": worst, "credit": credit,
                       "worst_index": int(np.argmax(losses)) if losses else 0,
                       "scenarios": scen})
    return max(0.0, worst - credit) + float(min_per_contract) * n


#: The callable M26 imports (keep the name stable).
REQUIREMENT: Callable[..., float] = vix_scan_requirement
