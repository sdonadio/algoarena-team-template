"""
sim/funding_report.py — the funding block of a simulated funding week (M24
§24.15): the corridor and GC prints, specialness through the squeeze, who
paid the special charge, the fails, the CPI print and the breakeven trade,
the MMF's break and run, the basis trade's margin calls, the engines' share
of the tick loop, and the PASS/FAIL lines.

scripts/season_sim.py calls `tap(arena, log)` before the run,
`evidence(arena, log)` after it and `print_summary(log, console)` with the
other summaries. Network-free.
"""

from __future__ import annotations

from typing import Any

from rich.console import Console

LOAD_P99_MS = 0.3                 # §24.15: repo + MMF + bills < 0.3 ms p99


def tap(arena: Any, log: dict) -> None:
    """Per session tick: the corridor, GC fair, specialness, SI, the index
    ratio, the MMF NAVs; the breakeven trader's legs around the CPI print."""
    srv = arena.server
    rows: list[tuple] = []
    log["funding_ticks"] = rows
    original = srv.advance_tick

    async def tapped(_orig=original, _srv=srv):
        await _orig()
        eng = getattr(_srv, "repo", None)
        if not _srv.session_open or eng is None or not eng.active:
            return
        import plugins.instruments.linkers as linkers
        t = _srv.tick - _srv.session_open_tick
        pub = eng.public()
        ir = 0.0
        if "TIPS10Y" in _srv.books:
            ir = linkers.ir_of(_srv.specs["TIPS10Y"], _srv.market_state)
        mmf = getattr(_srv, "mmf", None)
        nav = shadow = 1.0
        if mmf is not None and mmf.active:
            nav, shadow = mmf.fund.nav, mmf.fund.shadow
        prices = {s: _srv.registry.prices.get(s, 0.0) for s in ("TIPS10Y", "UST10Y")}
        rows.append((t, pub["rrp"], pub["srf"], pub["gc"], pub["specialness_bp"],
                     pub["short_interest"], ir, nav, shadow, prices))

    srv.advance_tick = tapped


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * (len(s) - 1) + 0.5))]


def _ev_tick(scen: Any, kind: str) -> int | None:
    for ev in getattr(scen, "events", None) or []:
        if ev.get("kind") == kind:
            return int(ev.get("tick", 0))
    return None


def evidence(arena: Any, log: dict) -> dict:
    """The §24.15 checks as data (see print_summary)."""
    srv = arena.server
    eng = srv.repo
    mmf = srv.mmf
    scen = srv.scenario
    rows = log.get("funding_ticks") or []
    by_t = {r[0]: r for r in rows}
    out: dict[str, Any] = {"checks": {}, "facts": {}}
    checks, facts = out["checks"], out["facts"]
    bots = {b.team_id: b for b in arena.bots}

    # 1. GC prints stay in the corridor all block.
    gc = [(t, px) for t, sym, px in eng.prints if sym == "REPO_GC_ON"]
    outside = [(t, px) for t, px in gc
               if t in by_t and not (by_t[t][1] - 1e-6 <= px <= by_t[t][2] + 1e-6)]
    facts["gc_prints"] = len(gc)
    facts["gc_outside"] = outside[:5]
    checks["gc_prints_in_corridor"] = bool(gc) and not outside

    # 2. The squeeze raises specialness; the uncovered short pays, the covered does not.
    tq = _ev_tick(scen, "repo_squeeze")
    if tq is not None and rows:
        before = by_t.get(tq - 1, rows[0])[4]
        peak = max((r[4] for r in rows if tq <= r[0] < tq + 200), default=0.0)
        facts["specialness_before_bp"], facts["specialness_peak_bp"] = round(before, 2), round(peak, 2)
        checks["squeeze_raises_specialness"] = peak >= before + 100.0
    sq, cv = bots.get("squeezed_short"), bots.get("covered_short")
    if sq is not None and cv is not None:
        facts["squeezed_charge"] = round(eng.special_charges.get(sq.team_id, 0.0), 2)
        facts["covered_charge"] = round(eng.special_charges.get(cv.team_id, 0.0), 2)
        facts["covered_short_bonds"] = int(getattr(cv, "max_short", 0))
        checks["squeezed_short_pays_covered_does_not"] = (
            facts["squeezed_charge"] > 0 and facts["covered_charge"] == 0.0
            and facts["covered_short_bonds"] > 0)

    # 3. The fails extend ~30% of the maturing special tickets, charge zero.
    tf = _ev_tick(scen, "fails")
    tpd = 240
    try:
        import exchange.config as config
        tpd = max(1, int(config.TICKS_PER_DAY))
    except Exception:
        pass
    if tf is not None:
        boundary = (tf // tpd + 1) * tpd
        mat = [h for h in eng.history if h["special"]
               and boundary <= (h["closed_tick"] or 0) - srv.session_open_tick
               and h["maturity_day"] == boundary // tpd]
        failed = [h for h in eng.history + [t.to_dict() for t in eng.tickets.values()]
                  if h["special"] and h["fail_days"] > 0]
        maturing = len({h["id"] for h in mat} | {h["id"] for h in failed})
        facts["special_maturing_at_fail_boundary"] = maturing
        facts["special_failed"] = len({h["id"] for h in failed})
        facts["fails_charge_paid"] = round(sum(h["fails_paid"] for h in failed), 4)
        checks["fails_extend_special_tickets_at_zero_charge"] = (
            len(failed) > 0 and facts["fails_charge_paid"] == 0.0)

    # 4. The CPI surprise steps the index ratio; the breakeven trade gains
    #    ≈ real DV01 × Δb(10Y) (the index-ratio step itself taken out).
    tc = _ev_tick(scen, "cpi_print")
    inf = srv.market_state.inflation
    if tc is not None and tc - 1 in by_t and tc in by_t and inf is not None and inf.prints:
        ir0, ir1 = by_t[tc - 1][6], by_t[tc][6]
        pr = inf.prints[0]
        facts["ir_before"], facts["ir_after"] = round(ir0, 6), round(ir1, 6)
        facts["cpi_print"] = pr
        checks["cpi_steps_index_ratio"] = (
            ir0 > 0 and abs(ir1 / ir0 - pr["ref_move"]) < 1e-6
            and abs(pr["cpi"] / pr["cpi_before"] - 1.005) < 1e-9)
        bt = bots.get("breakeven")
        if bt is not None:
            p0, p1 = by_t[tc - 1][9], by_t[tc + 1][9] if tc + 1 in by_t else by_t[tc][9]
            spec_t, spec_u = srv.specs["TIPS10Y"], srv.specs["UST10Y"]
            q_t = bt.portfolios[0].positions.get("TIPS10Y", 0)
            q_u = bt.portfolios[0].positions.get("UST10Y", 0)
            mark = srv.market_state.marks.get("TIPS10Y") or {}
            real_dv01 = float(mark.get("real_dv01", 0.0)) * spec_t.multiplier * ir1
            dbe = pr["surprise_bp"] * 2.718281828 ** (-10 / 5)
            predicted = q_t * real_dv01 * dbe
            # Price legs at the post-print IR (the IR step is not the breakeven).
            leg_t = q_t * (p1["TIPS10Y"] - p0["TIPS10Y"]) * spec_t.multiplier * ir1
            leg_u = q_u * (p1["UST10Y"] - p0["UST10Y"]) * spec_u.multiplier
            gain = leg_t + leg_u
            facts["breakeven_positions"] = {"TIPS10Y": q_t, "UST10Y": q_u}
            facts["breakeven_gain"] = round(gain, 2)
            facts["breakeven_predicted"] = round(predicted, 2)
            checks["breakeven_trader_gains_real_dv01_x_db"] = (
                q_t > 0 and predicted > 0 and abs(gain - predicted) <= 0.35 * abs(predicted))

    # 5. The default breaks the buck; investors run in trigger order; the
    #    stayers end below the first movers.
    td = _ev_tick(scen, "default")
    brk = [e for e in mmf.events if e["event"] == "BREAK_THE_BUCK"]
    facts["break_the_buck"] = brk[:1]
    checks["default_breaks_the_buck"] = bool(brk) and td is not None and brk[0]["session_tick"] >= td
    inv = sorted((b for b in arena.bots if b.preset == "mmf_investor" and b.redeem_tick is not None),
                 key=lambda b: -(b.trigger or 0))
    facts["investor_runs"] = [(b.team_id, b.trigger, b.redeem_tick) for b in inv]
    strikes = [s for s in mmf.strikes if s["action"] == "redeem_cash"
               and s["bot"].startswith("house_mmf_inv_")]
    first_nav = strikes[0]["nav"] if strikes else None
    end_nav = mmf.fund.nav
    facts["first_mover_nav"], facts["stayer_nav"] = first_nav, round(end_nav, 6)
    ordered = all(a.redeem_tick <= b.redeem_tick for a, b in zip(inv, inv[1:]))
    checks["investors_redeem_in_trigger_order"] = len(inv) >= 2 and ordered
    checks["stayers_nav_below_first_movers"] = first_nav is not None and end_nav < first_nav

    # 6. The liquidity crisis: margin calls on the basis trade (top up or default).
    tl = _ev_tick(scen, "liquidity_crisis")
    hf = bots.get("basis_hf")
    after = [m for m in eng.margin_log
             if hf is not None and m[2] == hf.team_id and tl is not None and m[0] >= tl]
    calls = sum(1 for m in after if m[3] != "default")
    defaults = sum(1 for m in after if m[3] == "default")
    facts["basis_hf_margin_calls_after_crisis"] = calls
    facts["basis_hf_cash_topups_after_crisis"] = sum(1 for m in after if m[3] == "cash")
    facts["basis_hf_defaults_after_crisis"] = defaults
    facts["basis_hf_margin_calls_before_crisis"] = sum(
        1 for m in eng.margin_log if hf is not None and m[2] == hf.team_id
        and tl is not None and m[0] < tl)
    checks["basis_hf_margin_called_or_defaulted"] = tl is not None and (calls + defaults) > 0

    # Load.
    ms = list(eng.tick_ms)
    facts["repo_tick_ms_p50"], facts["repo_tick_ms_p99"] = round(_pct(ms, 0.5), 4), round(_pct(ms, 0.99), 4)
    days = max(1, (rows[-1][0] // tpd + 1) if rows else 1)
    facts["tickets"] = eng.opened
    facts["tickets_per_day"] = round(eng.opened / days, 1)
    checks["load_repo_p99_under_0_3_ms"] = _pct(ms, 0.99) < LOAD_P99_MS
    return out


def print_summary(log: dict, console: Console) -> None:
    ev = log.get("funding") or {}
    if not ev:
        return
    console.rule("FUNDING (M24)")
    for k, v in (ev.get("facts") or {}).items():
        console.print(f"  {k}: {v}")
    for k, v in (ev.get("checks") or {}).items():
        console.print(f"  acceptance {k}: {'PASS' if v else 'FAIL'}")
