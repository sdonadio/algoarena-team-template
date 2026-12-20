"""
exchange/firm_types/depositors.py — the house depositors' rule (M19 §19.2).

A pure function module (no RNG, no I/O). At every period close the house
depositors move money between banks:

    q_b   = 1.0 if ratio_b ≥ buffer, 0.5 if min ≤ ratio_b < buffer, 0.1 if ratio_b < min
    w_b   = q_b × exp(β × (deposit_rate_b − mean_rate))       β = 200 per unit of rate
    s_b   = w_b / Σ w                                          target share
    ΔD_b  = κ × (s_b × D_total − D_b)                          κ = 0.2 per period

A positive ΔD_b is a deposit, a negative one a withdrawal (due after
DEPOSIT_NOTICE_TICKS). The quality factor follows the bank's STATE when one
is given (warning → 0.5, breach / resolution → 0.1, §19.6's consequences
table), so a liquidity or leverage breach also costs deposits.
"""

from __future__ import annotations

import math
from typing import Mapping

Q_ACTIVE, Q_WARNING, Q_BREACH = 1.0, 0.5, 0.1


def quality(ratio: float, buffer: float, minimum: float,
            state: str | None = None) -> float:
    """q_b from the capital ratio (or the bank state when given)."""
    if state is not None:
        if state in ("breach", "resolution"):
            return Q_BREACH
        if state == "warning":
            return Q_WARNING
        if state == "active":
            return Q_ACTIVE
    if ratio >= buffer:
        return Q_ACTIVE
    if ratio >= minimum:
        return Q_WARNING
    return Q_BREACH


def weights(rates: Mapping[str, float], q: Mapping[str, float],
            beta: float) -> dict[str, float]:
    """w_b = q_b × exp(β (rate_b − mean rate))."""
    if not rates:
        return {}
    mean = sum(rates.values()) / len(rates)
    return {b: float(q.get(b, 1.0)) * math.exp(beta * (float(r) - mean))
            for b, r in rates.items()}


def shares(w: Mapping[str, float]) -> dict[str, float]:
    total = sum(w.values())
    if total <= 0:
        n = len(w)
        return {b: 1.0 / n for b in w} if n else {}
    return {b: v / total for b, v in w.items()}


def flows(deposits: Mapping[str, float], rates: Mapping[str, float],
          q: Mapping[str, float], beta: float, kappa: float) -> dict[str, float]:
    """bank → ΔD_b (USD): the period's deposit (+) or withdrawal (−)."""
    banks = [b for b in rates if b in deposits]
    if not banks:
        return {}
    d_total = sum(float(deposits[b]) for b in banks)
    s = shares(weights({b: rates[b] for b in banks}, q, beta))
    return {b: kappa * (s[b] * d_total - float(deposits[b])) for b in banks}
