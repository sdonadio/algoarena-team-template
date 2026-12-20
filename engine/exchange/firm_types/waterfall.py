"""
exchange/firm_types/waterfall.py — the European (whole-fund) carry waterfall
for a private capital fund (docs/MULTI_ASSET_IMPLEMENTATION.md §20.8).

Pure functions, no I/O. On every distribution of amount X, with running
totals since inception (PC = paid-in capital, D_LP, D_GP):

    1. Return of capital:  to LPs until D_LP = PC
    2. Preferred return:   to LPs until D_LP = PC + pref
                           pref = Σ_calls c_i × ((1 + pref_rate)^τ_i − 1)
                           τ_i  = fund-years from call i to now
    3. GP catch-up:        catch_up share to the GP until
                           D_GP = carry × (D_LP − PC + D_GP)
    4. Split:              (1 − carry) to LPs, carry to the GP

Applied tier by tier, so one distribution can straddle tiers. No clawback in
v1 (a GP that took catch-up keeps it even if a later pref accrual means the
LPs are owed more — the European whole-fund structure makes that rare).

Worked example (§20.8, the oracle of tests/test_waterfall_pc.py): 100
called at t = 0, 4 fund-years, pref 8% compounded, carry 20%, full catch-up,
180 distributed → LPs 164.000, GP 16.000.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

EPS = 1e-9


@dataclass
class WaterfallTerms:
    """The fund's distribution terms."""

    pref_rate: float = 0.08     # per fund-year, compounded
    carry: float = 0.20         # GP share of profits
    catch_up: float = 1.00      # GP share of each dollar in the catch-up tier


@dataclass
class WaterfallState:
    """Running totals since inception (persisted in the firm state)."""

    calls: list[tuple[float, float]] = field(default_factory=list)  # (amount, t_call fund-years)
    d_lp: float = 0.0           # Σ distributions to LPs
    d_gp: float = 0.0           # Σ carry paid to the GP

    @property
    def paid_in(self) -> float:
        return sum(a for a, _ in self.calls)

    def to_dict(self) -> dict[str, Any]:
        return {"calls": [[round(a, 6), round(t, 8)] for a, t in self.calls],
                "d_lp": round(self.d_lp, 6), "d_gp": round(self.d_gp, 6)}

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "WaterfallState":
        raw = raw or {}
        return cls(calls=[(float(a), float(t)) for a, t in raw.get("calls") or []],
                   d_lp=float(raw.get("d_lp", 0.0) or 0.0),
                   d_gp=float(raw.get("d_gp", 0.0) or 0.0))


def preferred_return(calls: list[tuple[float, float]], now: float,
                     pref_rate: float) -> float:
    """pref = Σ c_i × ((1 + pref_rate)^τ_i − 1), τ_i = max(0, now − t_i)."""
    return sum(a * ((1.0 + pref_rate) ** max(0.0, now - t) - 1.0)
               for a, t in calls)


def catch_up_amount(d_lp: float, d_gp: float, paid_in: float,
                    terms: WaterfallTerms) -> float:
    """Dollars of tier 3 needed for the GP to reach `carry` of all profits.

    In the tier the GP takes c of each dollar and the LPs 1 − c, so after y
    dollars D_GP + c·y = carry × (D_LP + (1−c)·y − PC + D_GP + c·y), i.e.
    y = (carry·(D_LP − PC + D_GP) − D_GP) / (c − carry). A catch-up share
    that is not above the carry can never catch up: the tier is skipped.
    """
    c, k = terms.catch_up, terms.carry
    if c <= k + EPS:
        return 0.0
    return max(0.0, (k * (d_lp - paid_in + d_gp) - d_gp) / (c - k))


def waterfall(amount: float, state: WaterfallState, terms: WaterfallTerms,
              now: float) -> tuple[float, float, WaterfallState, list[dict[str, Any]]]:
    """Run one distribution of `amount` through the four tiers.

    Returns (to_lp, to_gp, new_state, tiers) where `tiers` is the ledger
    [{tier, lp, gp}] of what each tier paid. `state` is not modified.
    """
    if amount < 0:
        raise ValueError("a distribution cannot be negative")
    pc = state.paid_in
    d_lp, d_gp = state.d_lp, state.d_gp
    left = float(amount)
    tiers: list[dict[str, Any]] = []

    def pay(tier: str, lp: float, gp: float) -> None:
        nonlocal d_lp, d_gp, left
        if lp <= EPS and gp <= EPS:
            return
        d_lp += lp
        d_gp += gp
        left -= lp + gp
        tiers.append({"tier": tier, "lp": round(lp, 6), "gp": round(gp, 6)})

    # 1. Return of capital.
    pay("return_of_capital", min(left, max(0.0, pc - d_lp)), 0.0)
    # 2. Preferred return.
    if left > EPS:
        pref = preferred_return(state.calls, now, terms.pref_rate)
        pay("preferred_return", min(left, max(0.0, pc + pref - d_lp)), 0.0)
    # 3. GP catch-up (only once the pref is fully paid).
    if left > EPS:
        y = min(left, catch_up_amount(d_lp, d_gp, pc, terms))
        if y > EPS:
            pay("catch_up", (1.0 - terms.catch_up) * y, terms.catch_up * y)
    # 4. Split.
    if left > EPS:
        pay("split", (1.0 - terms.carry) * left, terms.carry * left)
    to_lp = d_lp - state.d_lp
    to_gp = d_gp - state.d_gp
    new = WaterfallState(calls=list(state.calls), d_lp=d_lp, d_gp=d_gp)
    return to_lp, to_gp, new, tiers
