"""
exchange/scoring.py — season scoring from equity snapshots.

Season rank is risk-adjusted, not raw final net worth, and it is announced
up front (docs/SEASON_GUIDE.md). Ranking on net worth alone rewards one
lucky levered bet; this formula rewards a steady book.

Given a team's equity snapshots e[0..n] (oldest first, taken only in weeks
where scoring_counts is true):

    r[i]              = e[i] / e[i-1] - 1                  for i = 1..n
    cumulative_return = e[n] / e[0] - 1
    mean_return       = mean(r)
    vol               = population standard deviation of r
    peak[i]           = max(e[0..i])
    max_drawdown      = max over i of (peak[i] - e[i]) / peak[i]

    excess[i]         = r[i] - RISK_FREE_PER_SNAPSHOT      # return above idle cash
    risk_adjusted     = (mean(excess) / max(vol, VOL_FLOOR))
                        * max(0, 1 - PENALTY * max_drawdown)
                        clamped to +/- RISK_ADJUSTED_CAP

with PENALTY = SEASON_DRAWDOWN_PENALTY (default 2.0).

Why excess return and a vol floor (audit C1): idle cash earns
CASH_INTEREST_PER_TICK every tick, so a do-nothing all-cash book has a
tiny-but-nonzero return and a volatility of pure floating-point noise
(~1e-16). The old formula divided the drift by that noise and scored idle
cash ~1e9x a real trader — "standing still" was the dominant strategy, the
exact opposite of the intent. Scoring the return ABOVE the risk-free drift
makes idle cash score ~0; flooring the denominator stops a near-constant
book from exploding; the cap bounds any residual. A catastrophic drawdown
still cannot flip a negative score positive (the multiplier floors at 0).
"""

from __future__ import annotations

import math
import os
import statistics
from typing import Any, Iterable, Sequence

# Weight on max drawdown. 2.0 means a 25% drawdown halves your score.
SEASON_DRAWDOWN_PENALTY = float(os.environ.get("SEASON_DRAWDOWN_PENALTY", "2.0"))

# Minimum snapshots before a score is meaningful.
MIN_SNAPSHOTS = 3

# Risk-free drift per equity snapshot: idle cash compounds at
# CASH_INTEREST_PER_TICK for SEASON_SNAPSHOT_TICKS ticks between snapshots.
# Returns are scored net of this, so parking cash is worth ~0, not a fortune.
_CASH_INTEREST_PER_TICK = float(os.environ.get("CASH_INTEREST_PER_TICK", "0.000002"))
_SNAPSHOT_TICKS = int(os.environ.get("SEASON_SNAPSHOT_TICKS", "60"))
RISK_FREE_PER_SNAPSHOT = (1.0 + _CASH_INTEREST_PER_TICK) ** _SNAPSHOT_TICKS - 1.0

# Denominator floor: one snapshot of the risk-free rate. Prevents a
# near-constant equity curve (vol ~ float noise) from producing an
# astronomical ratio.
VOL_FLOOR = float(os.environ.get("SCORE_VOL_FLOOR", str(max(RISK_FREE_PER_SNAPSHOT, 1e-4))))

# Hard bound on the risk-adjusted score, so no residual edge case explodes.
RISK_ADJUSTED_CAP = float(os.environ.get("SCORE_RISK_ADJUSTED_CAP", "10.0"))


def returns(equity: Sequence[float]) -> list[float]:
    """Simple period returns between consecutive snapshots."""
    out = []
    for prev, cur in zip(equity, equity[1:]):
        if prev:
            out.append(cur / prev - 1.0)
    return out


def max_drawdown(equity: Sequence[float]) -> float:
    """Largest peak-to-trough fraction over the equity path (0.0 – 1.0)."""
    peak = None
    worst = 0.0
    for value in equity:
        if peak is None or value > peak:
            peak = value
        if peak and peak > 0:
            worst = max(worst, (peak - value) / peak)
    return worst


def score_equity(equity: Sequence[float],
                 penalty: float | None = None) -> dict[str, float]:
    """Season metrics for one equity path. See the module docstring."""
    pen = SEASON_DRAWDOWN_PENALTY if penalty is None else penalty
    eq = [float(v) for v in equity]
    n = len(eq)
    if n < 2 or not eq[0]:
        return {
            "snapshots": n, "cumulative_return": 0.0, "mean_return": 0.0,
            "vol": 0.0, "max_drawdown": 0.0, "risk_adjusted": 0.0,
        }

    r = returns(eq)
    vol = statistics.pstdev(r) if len(r) > 1 else 0.0
    mean_r = (sum(r) / len(r)) if r else 0.0
    mdd = max_drawdown(eq)

    # Score the return ABOVE the risk-free drift, over a floored denominator,
    # then clamp. This is what stops "park cash and do nothing" from winning
    # the season (audit C1).
    if n >= MIN_SNAPSHOTS and r:
        excess = [x - RISK_FREE_PER_SNAPSHOT for x in r]
        mean_excess = sum(excess) / len(excess)
        ratio = mean_excess / max(vol, VOL_FLOOR)
        ratio = max(-RISK_ADJUSTED_CAP, min(RISK_ADJUSTED_CAP, ratio))
        # Drawdown must ALWAYS hurt (balance fix): a POSITIVE ratio shrinks
        # toward 0 (a good return earned through a big drawdown counts for
        # less), a NEGATIVE ratio deepens (a loss with a big drawdown counts
        # for worse). Multiplying a negative ratio by (1 - pen*mdd) < 1 would
        # pull it toward zero — which let the most-levered, biggest-drawdown
        # loser rank HIGHEST. So penalize by sign.
        if ratio >= 0:
            risk_adjusted = ratio * max(0.0, 1.0 - pen * mdd)
        else:
            risk_adjusted = ratio * (1.0 + pen * mdd)
    else:
        risk_adjusted = 0.0

    return {
        "snapshots": n,
        "cumulative_return": eq[-1] / eq[0] - 1.0,
        "mean_return": mean_r,
        "vol": vol,
        "max_drawdown": mdd,
        "risk_adjusted": risk_adjusted,
    }


def downsample(points: Sequence[Any], limit: int = 120) -> list[Any]:
    """Evenly thin a series to at most `limit` points, keeping the last one.

    The dashboard draws curves a few hundred pixels wide; sending a
    multi-thousand-point path per team per leaderboard is pure waste.
    """
    n = len(points)
    if n <= limit or limit < 2:
        return list(points)
    step = n / float(limit)
    out = [points[min(n - 1, int(i * step))] for i in range(limit)]
    if out[-1] != points[-1]:
        out[-1] = points[-1]
    return out


# A graded block is one contiguous run of snapshots; blocks are days apart.
# Any gap wider than this many snapshots starts a new block.
BLOCK_GAP_SNAPSHOTS = 20


def pad_to_block_open(
    equity_history: dict[str, list[Any]],
) -> dict[str, list[tuple[int, float]]]:
    """Left-pad every bot's equity path to the open of the block it joined.

    A bot that connects twenty minutes into a block (or whose portfolio is
    created mid-block) has fewer snapshots than its peers, and its path has
    skipped whatever shocks fired before it arrived: lower volatility, no
    drawdown, a better ratio for doing nothing. Session 2 (2026-10-09) was
    won that way. So a late bot is scored as a FLAT bot: its path starts at
    the block's first snapshot tick, at its own first net worth, and stays
    flat until it actually appeared. Flat returns sit below the risk-free
    drift, so arriving late is now a small penalty rather than an edge.

    Padding stays inside the block the bot first appears in: a bot created in
    week 3 is not extended back into week 2 (that would charge it for a block
    it was not part of). Blocks are detected from the union of snapshot ticks:
    a gap wider than BLOCK_GAP_SNAPSHOTS × SEASON_SNAPSHOT_TICKS starts a new
    block. Input may hold tuples or lists; output holds (tick, value) tuples.
    """
    ticks = sorted({int(t) for hist in equity_history.values() for t, _ in (hist or [])})
    if not ticks:
        return {k: [(int(t), float(v)) for t, v in (h or [])] for k, h in equity_history.items()}
    blocks: list[list[int]] = [[ticks[0]]]
    gap = BLOCK_GAP_SNAPSHOTS * _SNAPSHOT_TICKS
    for t in ticks[1:]:
        if t - blocks[-1][-1] > gap:
            blocks.append([t])
        else:
            blocks[-1].append(t)
    out: dict[str, list[tuple[int, float]]] = {}
    for team_id, hist in equity_history.items():
        path = [(int(t), float(v)) for t, v in (hist or [])]
        if not path:
            out[team_id] = path
            continue
        first_tick, first_val = path[0]
        block = next(b for b in blocks if b[0] <= first_tick <= b[-1])
        pad = [(t, first_val) for t in block if t < first_tick]
        out[team_id] = pad + path
    return out


def exclude_purchases_enabled(env: "dict[str, str] | None" = None) -> bool:
    """SEASON_EXCLUDE_PURCHASES (default ON since Dec 2026).

    Shop purchases are capital allocation, not trading: with the flag on, the
    standings (live SEASON tab and scripts/season_leaderboard.py) add every
    purchase back to the buyer's equity path from the purchase tick to the
    end of that graded block (neutralize_purchases). false = the pre-Dec
    standings, where a purchase scored as a trading loss.
    """
    src = os.environ if env is None else env
    raw = (src.get("SEASON_EXCLUDE_PURCHASES", "true") or "true").lower()
    return raw in ("1", "true", "yes", "on")


def _block_bounds(ticks: Iterable[int], gap: int) -> list[tuple[int, int]]:
    """(first, last) tick of each run of ticks no more than `gap` apart."""
    out: list[tuple[int, int]] = []
    for t in sorted(set(ticks)):
        if out and t - out[-1][1] <= gap:
            out[-1] = (out[-1][0], t)
        else:
            out.append((t, t))
    return out


def neutralize_purchases(
    equity_history: dict[str, list[Any]],
    purchases: Sequence[dict] | None,
    gap_ticks: int | None = None,
) -> dict[str, list[Any]]:
    """`equity_history` with every shop purchase added back to the buyer.

    A purchase record (server `purchase_ledger`, season file "purchases") is
    {"tick": T, "split": {bot: amount, ...}, ...}. For each bot in the split,
    `amount` is added to every snapshot strictly after T up to the end of the
    graded block T falls in (blocks = runs of snapshot ticks no more than
    `gap_ticks` apart, from the union of every bot's ticks). The bot must
    have a snapshot at or before T in that block; a purchase made before a
    block's first snapshot (pre-open) or between blocks (open play) changes
    nothing, because the block already opens at the post-purchase balance.
    Later blocks are untouched: each block is scored from its own first
    snapshot, and the money really is spent. This is the same treatment
    scripts/season_leaderboard.py `neutralize_rebases` gives a mid-block share
    grant. Returns the SAME object when no purchase applies.
    """
    if not purchases:
        return equity_history
    if gap_ticks is None:
        gap_ticks = BLOCK_GAP_SNAPSHOTS * _SNAPSHOT_TICKS
    bounds = _block_bounds(
        (int(t) for h in equity_history.values() for t, _ in (h or [])),
        int(gap_ticks))
    shifts: dict[str, list[tuple[int, int, float]]] = {}
    for rec in purchases:
        try:
            tick = int(rec.get("tick"))
            split = {str(b): float(a)
                     for b, a in dict(rec.get("split") or {}).items()}
        except (TypeError, ValueError, AttributeError):
            continue
        blk = next(((lo, hi) for lo, hi in bounds if lo <= tick <= hi), None)
        if blk is None:
            continue
        for bot, amount in split.items():
            hist = equity_history.get(bot) or []
            if not any(blk[0] <= int(t) <= tick for t, _ in hist):
                continue
            shifts.setdefault(bot, []).append((tick, blk[1], amount))
    if not shifts:
        return equity_history
    out = dict(equity_history)
    for bot, moves in shifts.items():
        path = []
        for t, v in equity_history.get(bot) or []:
            add = sum(a for tick, hi, a in moves if tick < int(t) <= hi)
            path.append([int(t), float(v) + add] if add else [t, v])
        out[bot] = path
    return out


def build_season_block(
    equity_history: dict[str, list[Any]],
    portfolios: dict[str, Any],
    scenario: Any,
    curve_points: int = 120,
    purchases: Sequence[dict] | None = None,
) -> dict[str, Any]:
    """Assemble the optional `season` section of a Leaderboard message.

    equity_history: team_id → [(tick, net_worth), ...]
    purchases: the venue's shop ledger; when given (the server passes it
    under SEASON_EXCLUDE_PURCHASES) each purchase is added back to the
    buyer's path (neutralize_purchases). None = the path as recorded.
    """
    standings = []
    curves: dict[str, list[list[float]]] = {}
    equity_history = neutralize_purchases(equity_history, purchases)

    # Late joiners are scored as flat from the block open (see pad_to_block_open).
    padded = pad_to_block_open(equity_history)
    for team_id, hist in padded.items():
        if not hist:
            continue
        equity = [float(v) for _, v in hist]
        metrics = score_equity(equity)
        p = portfolios.get(team_id)
        standings.append({
            "team_id": team_id,
            "role": getattr(p, "role", "unknown"),
            "net_worth": round(equity[-1], 2),
            "cumulative_return": round(metrics["cumulative_return"], 6),
            "vol": round(metrics["vol"], 8),
            "max_drawdown": round(metrics["max_drawdown"], 6),
            "risk_adjusted": round(metrics["risk_adjusted"], 6),
            "snapshots": metrics["snapshots"],
            "liquidated": bool(getattr(p, "liquidated", False)),
        })
        curves[team_id] = [
            [int(t), round(float(v), 2)]
            for t, v in downsample(hist, curve_points)
        ]

    # The season is ranked PER ROLE: traders against traders, brokers against
    # brokers. Market making and directional trading have structurally
    # different return profiles (a liquidity provider earns the spread on
    # every fill; a trader earns only when a view is right), so a mixed table
    # is decided at seat-selection time, not at the keyboard — 30 simulated
    # seasons had a market maker winning every single one. Real markets never
    # benchmark a desk against a prop trader on raw return either.
    # `rank` is the within-role rank; `overall_rank` keeps the mixed view.
    standings.sort(key=lambda r: r["risk_adjusted"], reverse=True)
    for i, row in enumerate(standings, 1):
        row["overall_rank"] = i
    by_role: dict[str, int] = {}
    for row in standings:
        by_role[row["role"]] = by_role.get(row["role"], 0) + 1
        row["rank"] = by_role[row["role"]]

    return {
        "week": getattr(scenario, "week", 0),
        "label": getattr(scenario, "label", ""),
        "scoring_counts": bool(getattr(scenario, "scoring_counts", True)),
        "drawdown_penalty": SEASON_DRAWDOWN_PENALTY,
        "standings": standings,
        "curves": curves,
    }


# ---------------------------------------------------------------------------
# Firm score (Part III, M17 §17.6) — only in weeks where firms_enabled is on
# ---------------------------------------------------------------------------

def score_firm(history: Sequence[Sequence[float]],
               requirement_breaches: int,
               penalty: float | None = None) -> dict[str, float]:
    """Metrics for one firm from its (tick, equity, aum, nav_per_unit) path.

    The risk-adjusted figure is score_equity() on the NAV PER UNIT path, which
    is flow-adjusted (units are issued / redeemed at NAV), so subscriptions,
    teacher capital and allocations never show up as returns.

        aum_growth  = clamp(log(aum_last / aum_first), -1, 1)   (-1 if either <= 0)
        breach_frac = requirement_breaches / max(1, len(history))
    """
    nav = [float(h[3]) for h in history]
    m = score_equity(nav, penalty)
    if history:
        aum0, aum1 = float(history[0][2]), float(history[-1][2])
    else:
        aum0 = aum1 = 0.0
    aum_growth = (max(-1.0, min(1.0, math.log(aum1 / aum0)))
                  if aum0 > 0 and aum1 > 0 else -1.0)
    breach_frac = requirement_breaches / max(1, len(history))
    return {**m, "aum_growth": aum_growth, "breach_frac": breach_frac}


def scoring_history(history: Sequence[Sequence[float]],
                    state: dict[str, Any]) -> list[tuple]:
    """The NAV/unit path a firm is scored on.

    A firm type may publish its own scoring path in `state["pc"]["score_nav"]`
    (M20 private capital, §20.4): [tick, desmoothed NAV/unit, model NAV/unit]
    per snapshot. The firm is then scored on the DESMOOTHED path and its final
    point is the MODEL value (as if exited at fair value at the close), so
    appraisal smoothing changes what the LPs see, not the score. Without it
    the history is returned unchanged.
    """
    # M27 §27.2: a pension publishes its funded-ratio return index the same
    # way, at the top level of its state (no other firm type has the key).
    path = (((state or {}).get("pc") or {}).get("score_nav")
            or (state or {}).get("score_nav") or [])
    if not path or not history:
        return list(history)
    by_tick = {int(p[0]): (float(p[1]), float(p[2])) for p in path}
    out = [(h[0], h[1], h[2], by_tick[int(h[0])][0] if int(h[0]) in by_tick else h[3])
           for h in history]
    last = out[-1]
    if int(last[0]) in by_tick:
        out[-1] = (last[0], last[1], last[2], by_tick[int(last[0])][1])
    return out


def _zscores(values: list[float]) -> list[float]:
    """(x - mean) / pstdev within one group; 0 when < 2 values or std = 0."""
    if len(values) < 2:
        return [0.0] * len(values)
    mu = sum(values) / len(values)
    sd = statistics.pstdev(values)
    if sd <= 0:
        return [0.0] * len(values)
    return [(v - mu) / sd for v in values]


def build_firm_block(firm_history: dict[str, Sequence[Sequence[float]]],
                     firms: dict[str, Any], score_cfg: dict[str, float],
                     weeks: Sequence[int] = ()) -> dict[str, Any]:
    """`season.firms`: standings per firm TYPE (a bank is ranked against banks).

        z_x        = (x - mean_type(x)) / std_type(x)   (0 if < 2 firms or std = 0)
        firm_score = ra_weight · z(risk_adjusted) + aum_weight · z(aum_growth)
                     - breach_penalty · breach_frac

    defaults ra_weight 0.7, aum_weight 0.3, breach_penalty 1.0. A defaulted
    or resolved firm ranks last in its type (and earns 0 pts). `firms` maps
    firm_id → Firm (or its to_dict()); `weeks` lists the scored firm weeks
    (for the φ blend). `pts` is the firm's percentile within its type, 0–100.
    """
    ra_w = float(score_cfg.get("ra_weight", 0.7))
    aum_w = float(score_cfg.get("aum_weight", 0.3))
    pen = float(score_cfg.get("breach_penalty", 1.0))
    rows: list[dict[str, Any]] = []
    for fid, hist in firm_history.items():
        if not hist:
            continue
        f = firms.get(fid)
        if isinstance(f, dict):
            get = f.get
        else:
            def get(k: str, d: Any = None, _f: Any = f) -> Any:
                return getattr(_f, k, d)
        state = get("state", {}) or {}
        hist = scoring_history(hist, state)
        m = score_firm(hist, int(state.get("breach_snapshots", 0) or 0))
        rows.append({
            "firm_id": fid,
            "type": get("type", "prop") or "prop",
            "owners": list(get("owner_team_ids", []) or []),
            "status": get("status", "active") or "active",
            "equity": round(float(hist[-1][1]), 2),
            "aum": round(float(hist[-1][2]), 2),
            "nav_per_unit": round(float(hist[-1][3]), 6),
            "cumulative_return": round(m["cumulative_return"], 6),
            "risk_adjusted": round(m["risk_adjusted"], 6),
            "max_drawdown": round(m["max_drawdown"], 6),
            "aum_growth": round(m["aum_growth"], 6),
            "breach_frac": round(m["breach_frac"], 6),
            "snapshots": m["snapshots"],
        })
    by_type: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_type.setdefault(row["type"], []).append(row)
    for group in by_type.values():
        z_ra = _zscores([r["risk_adjusted"] for r in group])
        z_aum = _zscores([r["aum_growth"] for r in group])
        for r, a, b in zip(group, z_ra, z_aum):
            r["firm_score"] = round(ra_w * a + aum_w * b - pen * r["breach_frac"], 6)
        group.sort(key=lambda r: (r["status"] in ("defaulted", "resolution"),
                                  -r["firm_score"]))
        n = len(group)
        for i, r in enumerate(group, 1):
            r["rank"] = i
            r["pts"] = round(percentile_pts(i, n), 4)
            if r["status"] in ("defaulted", "resolution"):
                r["pts"] = 0.0
    standings = sorted(rows, key=lambda r: (r["type"], r["rank"]))
    return {"standings": standings,
            "weights": {"ra_weight": ra_w, "aum_weight": aum_w,
                        "breach_penalty": pen},
            "share": float(score_cfg.get("share", 0.30)),
            "weeks": sorted(int(w) for w in weeks)}


def count_blocks(equity_history: dict[str, list[Any]]) -> int:
    """Number of graded blocks in a season's equity history (the block
    detection pad_to_block_open uses) — the φ blend's scored-week count."""
    ticks = sorted({int(t) for hist in equity_history.values()
                    for t, _ in (hist or [])})
    if not ticks:
        return 0
    gap = BLOCK_GAP_SNAPSHOTS * _SNAPSHOT_TICKS
    return 1 + sum(1 for a, b in zip(ticks, ticks[1:]) if b - a > gap)


def firm_share(share: float, firm_weeks: int, scored_weeks: int) -> float:
    """φ = share × firm_weeks / scored_weeks (0 with no firm weeks), in [0, 1]."""
    if firm_weeks <= 0 or scored_weeks <= 0:
        return 0.0
    return max(0.0, min(1.0, float(share) * min(firm_weeks, scored_weeks)
                        / scored_weeks))


def percentile_pts(rank: int, n: int) -> float:
    """A rank's percentile in a table of n (0–100; a table of one = 100)."""
    if n <= 1:
        return 100.0
    return 100.0 * (n - rank) / (n - 1)


def blend_season(role_pts: float, firm_pts: float, phi: float) -> float:
    """season = (1 − φ) · role_pts + φ · firm_pts (§17.6)."""
    return (1.0 - phi) * role_pts + phi * firm_pts
