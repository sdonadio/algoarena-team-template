"""
plugins/firms/sub_lines.py — subscription credit lines for private capital
funds (M27 §27.6).

Lender: a bank firm (teacher `offer_sub_line {pc_firm, bank}`, then the
bank's `accept_sub_line {pc_firm, limit, spread_bp}` within bounds) or the
house (`bank: "house"`, rate zero(0.25) + 200 bp, active at once).

    borrowing base = advance_rate (0.65) × uncalled commitments of HOUSE LPs
                     (holders of LP_ units bought on the CLOB are not eligible)
    draw_line {amount} / repay_line {amount}     (PC fund seats)
    interest       per fund-year at the line rate:  owed = amount × (1 + r)^(t − t0)
    max_days       every draw is repaid within 6 day-clock days (0.6 fund-year
                   at fund_year_days 10) from a capital call — else the lender
                   calls capital from the LPs directly (the step-in right)
    bank risk weight 50% on the outstanding

The worked example (tests/test_sub_line.py): invest 10.0M at t = 0, exit for
16.0M at t = 4 fund-years. Called at t = 0: IRR 12.47%, TVPI 1.600. Financed
by the line at 6.5% and called at t = 0.6 (10.39M with 0.39M interest): IRR
13.54%, TVPI 1.540 — reported IRR up, the multiple down. Scoring is
untouched (the desmoothed NAV path on the firm's equity, which carries the
line as a liability, §20.4).
"""

from __future__ import annotations

import json
import math
from typing import Any, Sequence

from exchange.firm_types import pc_math

DEFAULTS: dict[str, Any] = {"advance_rate": 0.65, "max_days": 6,
                            "house_spread_bp": 200.0, "spread_bounds_bp": [50.0, 1000.0],
                            "risk_weight": 0.5, "offers": []}


# ---------------------------------------------------------------------------
# Formulas
# ---------------------------------------------------------------------------

def borrowing_base(uncalled_house: float, advance_rate: float = 0.65) -> float:
    return max(0.0, advance_rate * uncalled_house)


def owed(amount: float, rate: float, t0: float, t: float) -> float:
    """Principal plus interest compounded per fund-year."""
    return float(amount) * (1.0 + float(rate)) ** max(0.0, float(t) - float(t0))


def lp_metrics(flows: Sequence[tuple[float, float]]) -> tuple[float | None, float]:
    """(IRR, TVPI) of an LP's (t fund-years, CF) flows (paid in < 0)."""
    paid = -sum(cf for _, cf in flows if cf < 0)
    dist = sum(cf for _, cf in flows if cf > 0)
    return pc_math.irr(list(flows)), (dist / paid if paid > 0 else 0.0)


def financed_flows(invest: float, exit_value: float, t_exit: float,
                   rate: float | None = None, t_call: float = 0.0
                   ) -> list[tuple[float, float]]:
    """The LP's flows when the fund invests at t = 0 and exits at t_exit:
    called at t = 0, or (rate given) bridged by the line and called at t_call
    for the principal plus interest."""
    if rate is None:
        return [(0.0, -invest), (t_exit, exit_value)]
    return [(t_call, -owed(invest, rate, 0.0, t_call)), (t_exit, exit_value)]


def validate(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object")
    unknown = set(raw) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"{where} has unknown key(s) {sorted(unknown)}")
    out = {**DEFAULTS, **raw}
    for k, lo, hi in (("advance_rate", 0.0, 1.0), ("house_spread_bp", 0.0, 5000.0),
                      ("risk_weight", 0.0, 2.0)):
        v = out[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
            raise ValueError(f"{where}.{k} must be in [{lo:g}, {hi:g}]")
    md = out["max_days"]
    if isinstance(md, bool) or not isinstance(md, (int, float)) or md <= 0:
        raise ValueError(f"{where}.max_days must be > 0")
    sb = out["spread_bounds_bp"]
    if (not isinstance(sb, list) or len(sb) != 2 or any(
            isinstance(x, bool) or not isinstance(x, (int, float)) for x in sb)
            or not 0 <= sb[0] <= sb[1]):
        raise ValueError(f"{where}.spread_bounds_bp must be [lo, hi], 0 <= lo <= hi")
    offers = out["offers"]
    if not isinstance(offers, list) or any(
            not isinstance(o, dict) or not isinstance(o.get("pc_firm"), str)
            or not isinstance(o.get("bank", "house"), str) for o in offers):
        raise ValueError(f"{where}.offers must be a list of {{pc_firm, bank}}")
    return json.loads(json.dumps(out))


# ---------------------------------------------------------------------------
# Engine operations (called by plugins/firms/extended.py)
# ---------------------------------------------------------------------------

def line(firm: Any) -> dict[str, Any]:
    return firm.state.get("sub_line") or {}


def rate_of(ln: dict, zero_3m: float) -> float:
    return float(zero_3m) + float(ln.get("spread_bp", 0.0)) / 1e4


def outstanding(ln: dict, t: float) -> tuple[float, float]:
    """(principal, principal + interest) over the open draws at fund-year t."""
    principal = total = 0.0
    r = float(ln.get("rate", 0.0))
    for d in ln.get("draws") or []:
        if d.get("status") != "open":
            continue
        principal += float(d["amount"])
        total += draw_owed(d, r, t)
    return principal, total


def draw_owed(d: dict, rate: float, t: float) -> float:
    """One draw's principal + interest at t — fixed at the step-in call
    amount once the lender has called the LPs (interest stops there)."""
    if d.get("frozen") is not None:
        return float(d["frozen"])
    return owed(float(d["amount"]), rate, float(d["t0"]), t)


def summary(ln: dict, t: float, base: float) -> dict[str, Any]:
    principal, total = outstanding(ln, t)
    limit = ln.get("limit")
    head = min(base, float(limit) if limit is not None else math.inf) - principal
    return {"lender": ln.get("lender"), "status": ln.get("status"),
            "rate": round(float(ln.get("rate", 0.0)), 6),
            "spread_bp": float(ln.get("spread_bp", 0.0)),
            "limit": limit, "borrowing_base": round(base, 2),
            "drawn": round(principal, 2), "outstanding": round(total, 2),
            "interest": round(total - principal, 2),
            "headroom": round(max(0.0, head), 2),
            "draws": [{k: d[k] for k in ("id", "amount", "due_day", "status")
                       if k in d} for d in (ln.get("draws") or [])][-10:]}
