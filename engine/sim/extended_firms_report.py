"""
sim/extended_firms_report.py — the EXTENDED FIRMS block of a simulated
liability-driven week (M27 §27.14, teacher/season/global/week_a1.json):
the pensions' funded ratios through the rate rally (against the first-order
`(DV01_L − DV01_A) × bp / L`), the insurers' solvency through the claims
event and its forced slices, the fund of funds' flows struck at the targets'
closes inside the caps, the pods cut and stopped, the within-type
standings, and the FirmEngine's share of the tick loop.

scripts/season_sim.py calls `tap(arena, log)` before the run,
`evidence(arena, log)` after it and `print_summary(log, console)` with the
other summaries. Network-free.
"""

from __future__ import annotations

from typing import Any

from rich.console import Console

import exchange.config as config

RALLY_TOL = 0.30            # observed FR drop within ±30% of the first-order figure
EXT_TYPES = ("insurer", "pension", "fund_of_funds", "multi_strategy")


def _ev_tick(scen: Any, kind: str) -> int | None:
    for ev in getattr(scen, "events", None) or []:
        if ev.get("kind") == kind:
            return int(ev.get("tick", 0))
    return None


def tap(arena: Any, log: dict) -> None:
    """Per session tick: every pension's A / L / DV01s / flows, every
    insurer's solvency ratio, and every FoF's units in each target."""
    srv = arena.server
    rows: list[tuple] = []
    log["ext_ticks"] = rows
    units: dict[tuple[str, str], list[tuple[int, float]]] = {}
    log["ext_fof_units"] = units
    original = srv.advance_tick

    async def tapped(_orig=original, _srv=srv):
        await _orig()
        eng = _srv.firms
        ext = eng.ext.get("extended") if eng.active else None
        if not _srv.session_open or ext is None:
            return
        t = _srv.tick - _srv.session_open_tick
        pen: dict[str, dict] = {}
        ins: dict[str, float] = {}
        for f in eng.firms.values():
            if f.type not in EXT_TYPES or not f.live:
                continue
            if f.type == "pension" and (f.state.get("pen") or {}).get("setup"):
                ft = eng._type(f)
                m = ft.metrics(f, eng.context(f))
                st = f.state.get("pen") or {}
                pen[f.id] = {"A": m["assets"], "L": m["liabilities"],
                             "FR": m["funded_ratio"], "dv01_a": m["dv01_a"],
                             "dv01_l": m["dv01_l"], "HR": m["hedge_ratio"],
                             "C": float(st.get("contributions", 0.0)),
                             "P": float(st.get("benefits_paid", 0.0))}
            elif f.type == "insurer" and (f.state.get("ins") or {}).get("setup"):
                ins[f.id] = float(eng._type(f).solvency(f, eng.context(f))["ratio"])
            elif f.type == "fund_of_funds":
                for tgt in eng.firms.values():
                    if tgt.type in ("hedge_fund", "multi_strategy"):
                        u = ext.holding_units(f.id, tgt)
                        path = units.setdefault((f.id, tgt.id), [])
                        if (path[-1][1] if path else 0.0) != u:
                            path.append((int(_srv.tick), u))
        rows.append((t, int(_srv.tick), pen, ins))

    srv.advance_tick = tapped


def _rally(rows: list[tuple], scen: Any) -> dict[str, Any]:
    """FR before the rally and after its ramp, flow-adjusted."""
    t0 = _ev_tick(scen, "rate_rally")
    ev = next((e for e in (getattr(scen, "events", None) or [])
               if e.get("kind") == "rate_rally"), {})
    if t0 is None:
        return {}
    bp = abs(float(ev.get("bp", 0.0)))
    ramp = int(ev.get("ramp_ticks", config.CURVE_RAMP_TICKS))
    by_t = {r[0]: r for r in rows}
    pre = by_t.get(t0 - 1)
    post = by_t.get(t0 + ramp + 2)
    if pre is None or post is None:
        return {}
    out: dict[str, Any] = {"t": t0, "bp": bp, "ramp": ramp, "plans": {}}
    for fid, a in pre[2].items():
        b = post[2].get(fid)
        if b is None or a["L"] <= 0:
            continue
        a_adj = b["A"] - (b["C"] - a["C"]) + (b["P"] - a["P"])
        drop = a["FR"] - a_adj / b["L"]
        expect = (a["dv01_l"] - a["dv01_a"]) * bp / a["L"]
        out["plans"][fid] = {"fr_pre": round(a["FR"], 6), "fr_post": round(b["FR"], 6),
                             "drop": round(drop, 6), "expect": round(expect, 6),
                             "hr": round(a["HR"], 4)}
    return out


def evidence(arena: Any, log: dict) -> dict:
    """The §27.14 checks as data (see print_summary)."""
    srv = arena.server
    eng = srv.firms
    scen = srv.scenario
    ext = eng.ext.get("extended")
    rows = log.get("ext_ticks") or []
    out: dict[str, Any] = {"checks": {}, "facts": {}}
    checks, facts = out["checks"], out["facts"]
    firms = {fid: f for fid, f in eng.firms.items() if f.type in EXT_TYPES}
    facts["firms"] = {fid: f.type for fid, f in sorted(firms.items())}
    events = list(getattr(arena, "firm_events", []) or [])

    # 1. The rally: the unhedged plan loses ≈ (DV01_L − DV01_A) × bp / L,
    # the hedged one less.
    rally = _rally(rows, scen)
    facts["rally"] = rally
    plans = rally.get("plans") or {}
    if len(plans) >= 2:
        lo = min(plans.values(), key=lambda p: p["hr"])
        hi = max(plans.values(), key=lambda p: p["hr"])
        checks["rally_unhedged_fr_drop_first_order"] = bool(
            lo["expect"] > 0 and abs(lo["drop"] - lo["expect"]) <= RALLY_TOL * lo["expect"])
        checks["rally_hedged_plan_drops_less"] = bool(hi["drop"] < lo["drop"])
    else:
        checks["rally_unhedged_fr_drop_first_order"] = False
        checks["rally_hedged_plan_drops_less"] = False

    # 2. The claims event: an insurer into warning, forced sales as CLAIM slices.
    t_claim = _ev_tick(scen, "claims_event")
    open_tick = int(getattr(srv, "session_open_tick", 0) or 0)
    ins_ids = {fid for fid, f in firms.items() if f.type == "insurer"}
    warn = [e for e in events if e[1] in ins_ids
            and e[2] in ("SOLVENCY_WARNING", "SOLVENCY_BREACH")
            and not e[3].get("cleared")
            and (t_claim is None or e[0] - open_tick >= t_claim)]
    slices = [e for e in events if e[1] in ins_ids and e[2] == "CLAIM"
              and e[3].get("slice")]
    facts["claims"] = {
        "t": t_claim,
        "warnings": [(e[0] - open_tick, e[1], e[2], e[3].get("ratio")) for e in warn][:6],
        "slices": len(slices),
        "min_ratio": {fid: (firms[fid].state.get("ins") or {}).get("min_ratio")
                      for fid in sorted(ins_ids)},
        "paid": {fid: round(float((firms[fid].state.get("ins") or {}).get(
            "claims_paid", 0.0)), 2) for fid in sorted(ins_ids)}}
    checks["claims_puts_an_insurer_into_warning"] = bool(warn)
    checks["claims_forced_sales_as_claim_slices"] = bool(slices)

    # 3. The fund of funds: units move only at the targets' closes, inside
    # the 20% / 50% caps.
    closes: dict[str, set[int]] = {}
    for e in events:
        if e[2] == "PERIOD_CLOSE":
            closes.setdefault(e[1], set()).add(int(e[0]))
    units = log.get("ext_fof_units") or {}
    strikes, off_close, over = 0, [], []
    for (fof_id, tgt_id), path in sorted(units.items()):
        fof = eng.firms.get(fof_id)
        cap = float((fof.params if fof is not None else {}).get("max_holding_frac", 0.20))
        for tick, _u in path:
            strikes += 1
            if tick not in closes.get(tgt_id, set()):
                off_close.append((tick, fof_id, tgt_id))
        tgt = eng.firms.get(tgt_id)
        if tgt is not None and ext is not None and tgt.balance_sheet.equity > 0:
            share = ext.holding_value(fof_id, tgt) / tgt.balance_sheet.equity
            total = sum(ext.holding_value(f, tgt) / tgt.balance_sheet.equity
                        for f in firms if firms[f].type == "fund_of_funds")
            if share > cap + 0.02 or total > 0.50 + 0.02:
                over.append((fof_id, tgt_id, round(share, 4), round(total, 4)))
    facts["fof"] = {"strikes": strikes, "off_close": off_close[:5], "over_cap": over,
                    "requests": sum(1 for e in events if e[2] == "FUND_SUBSCRIPTION"),
                    "rejected": sum(1 for e in events if e[2] == "FUND_REJECTED")}
    checks["fof_flows_struck_at_target_closes_within_caps"] = bool(
        strikes and not off_close and not over)

    # 4. Pods: one cut at pod_cut_dd, another stopped at pod_stop_dd.
    cuts = [(e[3].get("pod"), float(e[3].get("dd", 0.0))) for e in events if e[2] == "POD_CUT"]
    stops = [(e[3].get("pod"), float(e[3].get("dd", 0.0))) for e in events if e[2] == "POD_STOP"]
    ms = next((f for f in firms.values() if f.type == "multi_strategy"), None)
    cut_dd = float(ms.params.get("pod_cut_dd", 0.05)) if ms is not None else 0.05
    stop_dd = float(ms.params.get("pod_stop_dd", 0.075)) if ms is not None else 0.075
    facts["pods"] = {"cuts": cuts, "stops": stops,
                     "payouts": sum(1 for e in events if e[2] == "POD_PAYOUT")}
    cut_pods = {p for p, dd in cuts if dd >= cut_dd}
    stop_pods = {p for p, dd in stops if dd >= stop_dd}
    checks["pod_cut_at_5pct_and_another_stopped_at_7_5pct"] = bool(
        cut_pods and stop_pods and (len(cut_pods | stop_pods) >= 2))

    # 5. Standings: insurers and pensions ranked within their types — the
    # insurer on own funds per unit, the pension on the funded-ratio return.
    block = eng.season_block()
    rows_by = {r["firm_id"]: r for r in block.get("standings") or []}
    ok_rank = True
    for typ in ("insurer", "pension"):
        group = sorted((r for r in rows_by.values() if r["type"] == typ),
                       key=lambda r: r["rank"])
        if len(group) < 2:
            ok_rank = False
            continue
        live = [r for r in group if r["status"] not in ("defaulted", "resolution")]
        if any(a["firm_score"] < b["firm_score"] for a, b in zip(live, live[1:])):
            ok_rank = False
        if [r["rank"] for r in group] != list(range(1, len(group) + 1)):
            ok_rank = False
    pen_score: dict[str, Any] = {}
    for fid, f in firms.items():
        if f.type != "pension":
            continue
        idx = float((f.state.get("pen") or {}).get("fr_index", 1.0))
        r = rows_by.get(fid) or {}
        pen_score[fid] = {"fr_index": round(idx, 6),
                          "cumulative_return": r.get("cumulative_return"),
                          "rank": r.get("rank")}
        if r and abs(float(r.get("cumulative_return", 0.0)) - (idx - 1.0)) > 1e-4:
            ok_rank = False
    facts["standings"] = {fid: {k: rows_by[fid].get(k) for k in
                                ("type", "rank", "firm_score", "cumulative_return",
                                 "status")}
                          for fid in sorted(firms) if fid in rows_by}
    facts["pension_score"] = pen_score
    checks["standings_rank_insurers_and_pensions_within_type"] = ok_rank

    # Load (§27.14): the FirmEngine's share of the tick loop (reported).
    perf = (log.get("firms") or {}).get("perf") or {}
    ticks = max(1, int(perf.get("ticks", 0)))
    loop = sorted(log.get("tick_ms") or [])
    facts["load"] = {
        "extended_firms": sum(1 for f in firms.values() if f.live),
        "firm_engine_ms_per_tick": round(float(perf.get("on_tick_s", 0.0)) * 1e3 / ticks, 4),
        "firm_engine_max_ms": round(float(perf.get("max_ms", 0.0)), 3),
        "tick_p50_ms": round(loop[len(loop) // 2], 3) if loop else 0.0,
        "tick_p99_ms": round(loop[int(0.99 * (len(loop) - 1))], 3) if loop else 0.0}
    return out


def print_summary(log: dict, console: Console) -> list[tuple[str, bool]]:
    """The EXTENDED FIRMS block and the PASS/FAIL lines."""
    ev = log.get("extended_firms") or {}
    console.rule("[bold]EXTENDED FIRMS (M27)")
    if not ev.get("checks"):
        console.print("  no extended firm incorporated")
        return []
    f = ev["facts"]
    r = f.get("rally") or {}
    for fid, p in sorted((r.get("plans") or {}).items()):
        console.print(f"  rally t{r['t']} −{r['bp']:.0f} bp: {fid} HR {p['hr']:.2f} · FR "
                      f"{p['fr_pre']:.4f} → {p['fr_post']:.4f} · flow-adjusted drop "
                      f"{p['drop']:.4f} vs (DV01_L − DV01_A)·bp/L {p['expect']:.4f}")
    c = f.get("claims") or {}
    console.print(f"  claims t{c.get('t')}: warnings {c.get('warnings')} · CLAIM slices "
                  f"{c.get('slices')} · min solvency {c.get('min_ratio')} · paid {c.get('paid')}")
    fo = f.get("fof") or {}
    console.print(f"  fund of funds: {fo.get('requests')} requests, {fo.get('strikes')} "
                  f"strikes (off-close {fo.get('off_close')}), over cap {fo.get('over_cap')}, "
                  f"rejected {fo.get('rejected')}")
    po = f.get("pods") or {}
    console.print(f"  pods: POD_CUT {po.get('cuts')} · POD_STOP {po.get('stops')} · "
                  f"payouts {po.get('payouts')}")
    for fid, s in sorted((f.get("standings") or {}).items()):
        console.print(f"  {fid:<22} {s['type']:<15} rank {s['rank']} score "
                      f"{s['firm_score']:+.3f} return {s['cumulative_return']:+.4f} {s['status']}")
    ld = f.get("load") or {}
    console.print(f"  load: {ld.get('extended_firms')} extended firms · FirmEngine.on_tick "
                  f"{ld.get('firm_engine_ms_per_tick')} ms/tick (max {ld.get('firm_engine_max_ms')}"
                  f" ms) · tick p50 {ld.get('tick_p50_ms')} / p99 {ld.get('tick_p99_ms')} ms")
    out = []
    for name, ok in ev["checks"].items():
        console.print(f"  acceptance {name}: {'PASS' if ok else 'FAIL'}")
        out.append((name, bool(ok)))
    return out
