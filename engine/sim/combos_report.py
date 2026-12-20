"""
sim/combos_report.py — the SPREADS & EXERCISE block of a simulated spread
week (M27 §27.14): combos fill atomically (every leg, at its |ratio| ×
quantity, on every fill), implied-out sweeps only for IOC / market combos,
combo-vs-combo leg prints never move an outright mark and never reach the
venue's trade log, the EarlyExerciser exercises its deep ITM AAPL calls
before the ex-dividend tick, every assigned short receives its notice, and
the combo engine's share of the tick loop.

scripts/season_sim.py calls `evidence(arena, log)` after the run and
`print_summary(log, console)` with the other summaries. Network-free.
"""

from __future__ import annotations

from typing import Any

from rich.console import Console

LOAD_P99_MS = 0.5                 # §27.14: 3 combo books + implied-out checks


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * (len(s) - 1) + 0.5))]


def evidence(arena: Any, log: dict) -> dict:
    """The §27.14 checks as data (see print_summary)."""
    srv = arena.server
    out: dict[str, Any] = {"checks": {}}
    checks = out["checks"]
    eng = srv.combos
    open_t = srv.session_open_tick
    if eng.specs or eng.fills:
        legs_of = {s: list(v) for s, v in eng.legs.items()}
        fills = list(eng.fills)
        out["combos"] = {
            "listed": {s: [[a, r] for a, r in v] for s, v in legs_of.items()},
            "fills": len(fills),
            "implied": sum(1 for f in fills if f["implied"]),
            "by_combo": {s: sum(1 for f in fills if f["combo"] == s) for s in legs_of},
            "implied_misses": eng.implied_misses,
            "rejects": dict(eng.rejects)}

        def atomic(f: dict) -> bool:
            legs = legs_of.get(f["combo"])
            if legs is None:
                return True                       # delisted since (leg expiry)
            if len(f["legs"]) != len(legs):
                return False
            for (sym, ratio), row in zip(legs, f["legs"]):
                side = 1 if f["buyer"] != "IMPLIED" else -1
                want = ratio * f["qty"] * side if f["implied"] else ratio * f["qty"]
                if row[0] != sym or int(row[2]) != int(want):
                    return False
            return True

        checks["combos_fill"] = bool(fills)
        checks["combos_atomic"] = bool(fills) and all(atomic(f) for f in fills)
        checks["implied_out_only_ioc_or_market"] = all(
            f.get("order_type") in ("ioc", "market") for f in fills if f["implied"])
        checks["implied_out_happens"] = any(f["implied"] for f in fills)
        crossed = [f for f in fills if not f["implied"]]
        checks["leg_prints_never_move_marks"] = bool(crossed) and all(
            f["marks_before"] == f["marks_after"] for f in crossed)
        checks["leg_prints_off_the_tape"] = not any(
            t.symbol.startswith("CMB_") for t in srv.trade_log)
        ms = list(eng.tick_ms)
        tick_ms = log.get("tick_ms") or []
        out["load"] = {"p50_ms": _pct(ms, 0.5), "p99_ms": _pct(ms, 0.99),
                       "max_ms": max(ms, default=0.0), "ticks": len(ms),
                       "tick_p50_ms": _pct(tick_ms, 0.5),
                       "tick_p99_ms": _pct(tick_ms, 0.99)}
        checks["combo_load_p99"] = bool(ms) and out["load"]["p99_ms"] < LOAD_P99_MS
    ee = srv.early_exercise
    if srv.scenario.flag("early_exercise_enabled"):
        divs = {ev.symbol: int(ev.tick) for ev in srv.calendar.events
                if ev.kind == "dividend"}
        rows = []
        for e in ee.log:
            t = int(e["tick"]) - open_t
            d = divs.get(e["underlying"])
            rows.append({"t": t, "team": e["team"], "symbol": e["symbol"],
                         "quantity": e["quantity"], "right": e["right"],
                         "spot": e["spot"], "strike": e["strike"], "itm": e["itm"],
                         "assigned": e["assigned"], "dividend_t": d,
                         "before_dividend": (e["right"] == "call" and d is not None
                                             and t < d)})
        out["early_exercise"] = {"exercises": rows,
                                 "delivered": {f"{a}:{k}": n for (a, k), n
                                               in sorted(ee.delivered.items())}}
        bot = next((b for b in arena.bots if b.preset == "early_exerciser"), None)
        if bot is not None:
            out["early_exercise"]["decisions"] = list(bot.decisions)
        mine = [r for r in rows if r["team"] == "early_exerciser"]
        checks["early_exerciser_before_dividend"] = bool(mine) and all(
            r["before_dividend"] for r in mine)
        assigned = {t for r in rows for t in r["assigned"]}
        checks["assigned_shorts_notified"] = bool(assigned) and all(
            ee.delivered.get((t, "assigned"), 0) > 0 for t in assigned
            if t in srv.clients)
    errs = log.get("errors") or {}
    out["errors"] = {b.team_id: dict(errs.get(b.team_id) or {}) for b in arena.bots
                     if b.preset in ("combo_mm", "combo_trader", "call_writer",
                                     "early_exerciser") and errs.get(b.team_id)}
    return out


LABELS = {
    "combos_fill": "combos fill (at least one combo trade)",
    "combos_atomic": "every combo fill books every leg at |ratio| × quantity (no leg alone)",
    "implied_out_only_ioc_or_market": "implied-out sweeps only for IOC / market combos",
    "implied_out_happens": "an IOC combo implied out against the outright books",
    "leg_prints_never_move_marks": "combo-vs-combo leg prints never move an outright mark",
    "leg_prints_off_the_tape": "no combo print in the venue trade log",
    "combo_load_p99": f"combo engine p99 < {LOAD_P99_MS} ms per tick",
    "early_exerciser_before_dividend": "the EarlyExerciser exercises its AAPL calls before the ex-dividend tick",
    "assigned_shorts_notified": "every assigned short receives its ExerciseNotice",
}


def print_summary(log: dict, console: Console) -> None:
    """The SPREADS & EXERCISE block and its PASS/FAIL lines."""
    ev = log.get("combos") or {}
    console.rule("[bold]SPREADS & EXERCISE (M27)")
    c = ev.get("combos")
    if c:
        console.print(f"  combos {', '.join(f'{s} {c['listed'][s]}' for s in c['listed'])}")
        console.print(f"  fills {c['fills']} ({c['implied']} implied out; misses "
                      f"{c['implied_misses']}) · by combo {c['by_combo']} · venue rejects "
                      f"{c['rejects']}")
    ld = ev.get("load")
    if ld:
        console.print(f"  combo engine per tick: p50 {ld['p50_ms']:.3f} ms · p99 "
                      f"{ld['p99_ms']:.3f} ms · max {ld['max_ms']:.3f} ms over {ld['ticks']} "
                      f"ticks — whole tick p50 {ld['tick_p50_ms']:.2f} / p99 "
                      f"{ld['tick_p99_ms']:.2f} ms")
    ex = ev.get("early_exercise")
    if ex:
        for r in ex["exercises"]:
            console.print(f"  early exercise t{r['t']}: {r['team']} {r['quantity']} "
                          f"{r['symbol']} (S {r['spot']:.2f} K {r['strike']:g}; dividend "
                          f"t{r['dividend_t']}) → assigned {r['assigned']}")
        for d in ex.get("decisions") or []:
            console.print(f"  decision t{d['tick']}: D {d['D']:.2f} vs interest on K "
                          f"{d['interest']:.4f} + put {d['put']:.4f} → "
                          f"{'exercise' if d['exercise'] else 'hold'}")
        if ex.get("delivered"):
            console.print(f"  notices delivered {ex['delivered']}")
    for bot, e in (ev.get("errors") or {}).items():
        console.print(f"  rejections {bot}: " + ", ".join(f"{k} {v}" for k, v in sorted(e.items())))
    for key, ok in (ev.get("checks") or {}).items():
        console.print(f"  {'[green]PASS' if ok else '[red]FAIL'}[/]  {LABELS.get(key, key)}")
