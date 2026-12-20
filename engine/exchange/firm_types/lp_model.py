"""
exchange/firm_types/lp_model.py — how house LPs allocate to hedge funds (M18 §18.2).

A pure function module shared by the in-process simulator LP
(`sim/bots.py:LPAllocator`) and the hosted venue's WebSocket LP
(`trader/flow_bots.py:HouseLP`). No I/O, no RNG, no clock: the same public
NAV paths always produce the same flows, so a team can only buy capital by
performing (§18.14).

The rule, evaluated by each LP at every PERIOD_CLOSE for every hedge fund f:

    r_i  = NAV_u[i] / NAV_u[i−1] − 1                over the last W snapshots (W = 30)
    L_f  = NAV/unit snapshots since incorporation    (track-record length)
    S_f  = mean(r_i − RISK_FREE_PER_SNAPSHOT) / max(std(r_i), VOL_FLOOR)
    D_f  = 1 − NAV_u[now] / max(NAV_u[0..now])       (current drawdown)
    G_f  = max(0, realised_gross_mult / target_gross_mult − 1)

    a_f  = max(0, S_f − s_min) · min(1, L_f / L_full) · max(0, 1 − D_f / d_max)
           · max(0, 1 − lev_penalty · G_f);   a_f = 0 if L_f < L_min
    w_f  = a_f / Σ a_g        (all 0 when Σ a = 0: the LP holds cash)
    T_f  = w_f · invest_frac · capital
    Δ_f  = λ · (T_f − cur_f) clipped to [−max_red_frac · cur_f, +max_sub_frac · capital]
    kill: Δ_f = −cur_f  if D_f > d_kill or the fund's status is breach/defaulted

A positive Δ is a `subscribe`, a negative one a `redeem`; both are struck at
the fund's NEXT period close.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from exchange.scoring import RISK_FREE_PER_SNAPSHOT, VOL_FLOOR

WINDOW = 30                 # W: snapshots of NAV/unit the Sharpe looks back over
MIN_FLOW = 100.0            # USD; smaller |Δ| are not worth an instruction
KILL_STATUSES = frozenset({"breach", "defaulted"})
# Firm types the house LPs allocate to: M18's hedge funds and M27's
# hedge-fund variants (a multi-strategy fund, a fund of funds). Only
# hedge_fund firms exist unless a week turns extended_firms_enabled on.
LP_FUND_TYPES = frozenset({"hedge_fund", "multi_strategy", "fund_of_funds"})


# M27 §27.2: the LP styles live in plugins/firms/lp_styles.py (a registry,
# plugins.register_lp_style) with §18.2's numbers unchanged; re-exported
# here so every existing import keeps working.
from plugins.firms.lp_styles import (DEFAULT_STYLE_BY_NAME, DEFAULT_STYLES,  # noqa: E402,F401
                                     LPStyle)


@dataclass(frozen=True)
class FundStats:
    """What an LP reads off a fund's public NAV path and FirmState."""

    L: int                              # NAV/unit snapshots since incorporation
    sharpe: float                       # per-snapshot excess Sharpe over the window
    drawdown: float                     # current drawdown from the peak NAV/unit
    realised_gross_mult: float = 0.0    # gross / NAV now
    target_gross_mult: float = 0.0      # the fund's stated target (0 = none stated)
    status: str = "active"


def fund_signal(nav_path: Sequence[float], window: int = WINDOW,
                rf_per_snapshot: float = RISK_FREE_PER_SNAPSHOT, *,
                track_len: int | None = None, peak: float | None = None,
                realised_gross_mult: float = 0.0, target_gross_mult: float = 0.0,
                status: str = "active") -> FundStats:
    """FundStats from a NAV-per-unit path (oldest first).

    `track_len` is L when the path given is only the tail of the record;
    `peak` the all-time NAV/unit high when the tail does not contain it."""
    path = [float(x) for x in nav_path if x is not None]
    L = int(track_len) if track_len is not None else len(path)
    tail = path[-(int(window) + 1):]
    r = [b / a - 1.0 for a, b in zip(tail, tail[1:]) if a > 0]
    if r:
        sd = statistics.pstdev(r) if len(r) > 1 else 0.0
        mean_ex = sum(x - rf_per_snapshot for x in r) / len(r)
        sharpe = mean_ex / max(sd, VOL_FLOOR)
    else:
        sharpe = 0.0
    hi = max(path) if path else 0.0
    if peak is not None:
        hi = max(hi, float(peak))
    dd = 1.0 - path[-1] / hi if path and hi > 0 else 0.0
    return FundStats(L=L, sharpe=sharpe, drawdown=max(0.0, dd),
                     realised_gross_mult=float(realised_gross_mult or 0.0),
                     target_gross_mult=float(target_gross_mult or 0.0),
                     status=str(status or "active"))


def leverage_excess(st: FundStats) -> float:
    """G_f = max(0, realised / target − 1); 0 when no target is stated."""
    if st.target_gross_mult <= 0:
        return 0.0
    return max(0.0, st.realised_gross_mult / st.target_gross_mult - 1.0)


def attractiveness(st: FundStats, style: LPStyle) -> float:
    """a_f for one fund under one style (§18.2)."""
    if st.L < style.L_min:
        return 0.0                                  # no track record, no money
    if style.equal_weight:
        return 1.0 if st.drawdown < style.d_max else 0.0
    a = (max(0.0, st.sharpe - style.s_min)
         * min(1.0, st.L / max(1, style.L_full))
         * max(0.0, 1.0 - st.drawdown / style.d_max)
         * max(0.0, 1.0 - style.lev_penalty * leverage_excess(st)))
    return a if math.isfinite(a) else 0.0


def target_weights(stats: Mapping[str, FundStats], style: LPStyle) -> dict[str, float]:
    """w_f: the share of the LP's invested capital each fund should hold
    (sums to 1, or every weight is 0 and the LP holds cash)."""
    a = {fid: attractiveness(st, style) for fid, st in sorted(stats.items())}
    total = sum(a.values())
    if total <= 0:
        return {fid: 0.0 for fid in a}
    return {fid: v / total for fid, v in a.items()}


def killed(st: FundStats, style: LPStyle) -> bool:
    """The kill rule: past d_kill, or the fund is in breach / defaulted."""
    return st.drawdown > style.d_kill or st.status in KILL_STATUSES


def flows(current: Mapping[str, float], stats: Mapping[str, FundStats],
          style: LPStyle) -> dict[str, float]:
    """fund_id → +subscription / −redemption in USD (|Δ| < MIN_FLOW dropped).

    `current` is the LP's holding in each fund at today's NAV/unit (net of
    redemptions it has already asked for). Subscriptions are scaled down
    together when they would spend more than the LP's uninvested capital."""
    w = target_weights(stats, style)
    out: dict[str, float] = {}
    for fid in sorted(set(stats) | set(current)):
        cur = max(0.0, float(current.get(fid, 0.0)))
        st = stats.get(fid)
        if st is None:
            continue                     # not a live fund any more: paid at dissolve
        if killed(st, style):
            d = -cur
        else:
            target = w.get(fid, 0.0) * style.invest_frac * style.capital
            d = style.lam * (target - cur)
            d = max(-style.max_red_frac * cur, min(style.max_sub_frac * style.capital, d))
        if abs(d) >= MIN_FLOW:
            out[fid] = d
    free = max(0.0, style.capital - sum(max(0.0, float(v)) for v in current.values()))
    subs = sum(v for v in out.values() if v > 0)
    if subs > free:
        k = free / subs if subs > 0 else 0.0
        for fid in list(out):
            if out[fid] > 0:
                out[fid] *= k
                if out[fid] < MIN_FLOW:
                    del out[fid]
    return {fid: round(v, 2) for fid, v in out.items()}


# ---------------------------------------------------------------------------
# From FirmState dicts (what both LP bots actually see)
# ---------------------------------------------------------------------------

def stats_from_state(state: Mapping[str, Any]) -> FundStats:
    """FundStats from one hedge fund's FirmState (as a dict)."""
    ex = state.get("extra") or {}
    nav = list(ex.get("nav_path") or [])
    if not nav and state.get("nav_per_unit"):
        nav = [float(state["nav_per_unit"])]
    return fund_signal(nav, track_len=int(ex.get("track_len", len(nav)) or 0),
                       peak=ex.get("nav_peak"),
                       realised_gross_mult=float(ex.get("realised_gross_mult", 0.0) or 0.0),
                       target_gross_mult=float(ex.get("target_gross_mult", 0.0) or 0.0),
                       status=str(state.get("status", "active")))


def holding(state: Mapping[str, Any], lp_id: str) -> float:
    """The LP's holding in a fund at NAV/unit, net of queued redemptions."""
    ex = state.get("extra") or {}
    line = (ex.get("lp_table") or {}).get(lp_id) or {}
    nav = float(state.get("nav_per_unit", 0.0) or 0.0)
    return max(0.0, float(line.get("units", 0.0) or 0.0) * nav
               - float(line.get("queued_red", 0.0) or 0.0))


def plan(states: Mapping[str, Mapping[str, Any]], style: LPStyle,
         lp_id: str) -> dict[str, float]:
    """The LP's flows for every live hedge fund in `states` (FirmState dicts
    keyed by firm id). An `lp_panic` in force on a fund (extra.lp_panic_mult)
    panics the LP's style for that fund's flow."""
    funds = {fid: s for fid, s in states.items()
             if s.get("firm_type") in LP_FUND_TYPES
             and s.get("status") not in ("dissolved",)}
    stats = {fid: stats_from_state(s) for fid, s in funds.items()}
    current = {fid: holding(s, lp_id) for fid, s in funds.items()}
    mult = max([float((s.get("extra") or {}).get("lp_panic_mult", 1.0) or 1.0)
                for s in funds.values()] or [1.0])
    return flows(current, stats, style.panicked(mult))
