"""
sim/hedge_fund_report.py — the HEDGE FUNDS block of a simulated hedge-fund
week (M18 §18.12): LP holdings per close, redemptions, forced deleveraging,
fees recomputed from the taped FEE events, and the §18.12 PASS/FAIL lines.

scripts/season_sim.py calls `tap(arena, log)` before the run, `evidence(...)`
after it and `print_summary(...)` with the other summaries. Network-free.
"""

from __future__ import annotations

from typing import Any

from rich.console import Console
from rich.table import Table

STEADY_HINT = "steady"         # the acceptance field's steady fund's seat ids
PUNTER_HINT = "punter"


def tap(arena: Any, log: dict) -> None:
    """Snapshot every hedge fund's LP holdings at each PERIOD_CLOSE."""
    srv = arena.server
    closes: list[dict] = []
    log["hf_closes"] = closes

    def on_msg(_seats: list[str], msg: Any) -> None:
        if getattr(msg, "type", "") != "firm_event" or msg.event != "PERIOD_CLOSE":
            return
        f = srv.firms.firms.get(msg.firm_id)
        if f is None or f.type != "hedge_fund":
            return
        nav_u = srv.firms.nav_per_unit(f)
        closes.append({"tick": int(srv.tick), "firm_id": f.id,
                       "period": int(msg.data.get("period", 0)),
                       "nav_per_unit": nav_u,
                       "holdings": {lp: float(v.get("units", 0.0)) * nav_u
                                    for lp, v in (f.state.get("lp") or {}).items()}})

    srv.firms.listeners.append(on_msg)


def _role(fid: str, firms: dict) -> str:
    seats = " ".join((firms.get(fid) or {}).get("seats") or [])
    if STEADY_HINT in seats:
        return "steady"
    if PUNTER_HINT in seats:
        return "punter"
    return ""


def evidence(arena: Any, log: dict) -> dict:
    srv = arena.server
    eng = srv.firms
    hf = {fid: f for fid, f in eng.firms.items() if f.type == "hedge_fund"}
    events = [e for e in arena.firm_events if e[1] in hf]
    fees = [e for e in events if e[2] == "FEE"]
    bad_fees = []
    for tick, fid, _, d in fees:
        p = hf[fid].params
        pdays = int(d.get("period_days", 2))
        nav, units, hwm0 = float(d["nav_before"]), float(d["units"]), float(d["hwm_before"])
        fee_m = float(p["mgmt_fee"]) * nav * pdays / 252
        u = (nav - fee_m) / units if units > 0 else 0.0
        fee_p = float(p["perf_fee"]) * max(0.0, u - hwm0 * (
            1 + float(p["hurdle"]) * pdays / 252)) * units
        if abs(fee_m - d["fee_m"]) > 0.011 or abs(fee_p - d["fee_p"]) > 0.011:
            bad_fees.append((tick, fid, d, round(fee_m, 2), round(fee_p, 2)))
    lp_ids = sorted({lp for f in hf.values() for lp in (f.state.get("lp") or {})})
    lps = getattr(arena, "house_agents", [])
    return {
        "funds": {fid: {
            "seats": list(f.seats), "status": f.status,
            "role": _role(fid, {fid: {"seats": f.seats}}),
            "nav_per_unit": round(eng.nav_per_unit(f), 6),
            "hwm": round(float(f.state.get("hwm", 0.0)), 6),
            "aum": round(f.balance_sheet.equity, 2),
            "lp": {lp: round(float(v.get("units", 0.0)) * eng.nav_per_unit(f), 2)
                   for lp, v in (f.state.get("lp") or {}).items()},
            "mgmt_fees": round(sum((f.state.get("mgmt_by_ccy") or {}).values()), 2),
            "pb_interest": round(float(f.state.get("pb_interest_paid", 0.0)), 2),
            "unpaid": round(float(f.state.get("unpaid", 0.0)), 2),
            "slices": len(f.state.get("deleverage") or []),
            "delev": dict(f.state.get("delev") or {}),
        } for fid, f in hf.items()},
        "closes": log.get("hf_closes") or [],
        "events": [(t, fid, ev, d) for t, fid, ev, d in events
                   if ev in ("REDEMPTION", "DELEVERAGE", "MARGIN_CALL", "LP_PANIC",
                             "SUBSCRIPTION")],
        "fees": len(fees), "bad_fees": bad_fees, "lp_ids": lp_ids,
        "lp_sent": sum(len(getattr(a, "sent", [])) for a in lps),
        "max_instr_per_tick": int(eng.max_instructions_per_tick),
        "house_errors": list(getattr(arena, "house_errors", []))[:5],
    }


def checks(ev: dict, block: dict) -> list[tuple[str, bool]]:
    funds = ev.get("funds") or {}
    steady = next((fid for fid, f in funds.items() if f["role"] == "steady"), None)
    punter = next((fid for fid, f in funds.items() if f["role"] == "punter"), None)
    # 1. by period 3 the pension and fof LPs hold more of the steady fund
    by3 = {}
    for c in ev.get("closes") or []:
        if c["period"] >= 2 and c["firm_id"] not in by3:
            by3[c["firm_id"]] = c["holdings"]
    def held(fid, lp):
        return float((by3.get(fid) or {}).get(lp, 0.0))
    quality = bool(steady and punter) and all(
        held(steady, f"house_lp_{lp}") > held(punter, f"house_lp_{lp}")
        for lp in ("pension", "fof"))
    # 2. lp_panic → punter redemptions over its cash, gated at 25%, then
    #    forced deleveraging in force_frac slices until the payable is met
    evs = [e for e in ev.get("events") or [] if e[1] == punter]
    panic_t = min([t for t, _, k, _ in ev.get("events") or [] if k == "LP_PANIC"] or [0])
    gated = any(k == "REDEMPTION" and d.get("gated", 0) > 0 and t >= panic_t
                for t, _, k, d in evs)
    started = any(k == "DELEVERAGE" and d.get("shortfall", 0) > 0 and not d.get("done")
                  and t >= panic_t for t, _, k, d in evs)
    done = any(k == "DELEVERAGE" and d.get("done") for t, _, k, d in evs)
    slices = (funds.get(punter) or {}).get("slices", 0) if punter else 0
    rows = {r["firm_id"]: r for r in (block.get("standings") or [])
            if r.get("type") == "hedge_fund"}
    first = bool(steady) and (rows.get(steady) or {}).get("rank") == 1
    return [
        ("by period 3 pension and fof hold more of the steady fund than the punter",
         quality),
        ("lp_panic: punter redemptions gated at gate_pct", gated),
        ("forced deleveraging in force_frac slices until the payable is met",
         started and done and slices > 1),
        (f"every fee ({ev.get('fees', 0)}) = the §18.3 formulas from the tape",
         ev.get("fees", 0) > 0 and not ev.get("bad_fees")),
        ("FIRMS standings rank the steady fund first", first),
    ]


def print_summary(log: dict, console: Console) -> list[tuple[str, bool]]:
    ev = log.get("hedge_funds") or {}
    block = (log.get("firms") or {}).get("block") or {}
    console.print()
    console.rule("[bold cyan]HEDGE FUNDS[/bold cyan]")
    t = Table(title_justify="left", show_lines=False)
    lp_ids = ev.get("lp_ids") or []
    cols = ["fund", "role", "status", "NAV/unit", "HWM", "AUM", "mgmt+perf fees",
            "PB interest", "slices", "unpaid"] + [lp.replace("house_lp_", "")
                                                  for lp in lp_ids]
    for c in cols:
        t.add_column(c, justify="left" if c in ("fund", "role", "status") else "right")
    for fid, f in sorted((ev.get("funds") or {}).items()):
        t.add_row(fid, f["role"], f["status"], f"{f['nav_per_unit']:.4f}",
                  f"{f['hwm']:.4f}", f"{f['aum']:,.0f}", f"{f['mgmt_fees']:,.0f}",
                  f"{f['pb_interest']:,.0f}", str(f["slices"]), f"{f['unpaid']:,.0f}",
                  *[f"{f['lp'].get(lp, 0.0):,.0f}" for lp in lp_ids])
    console.print(t)
    for tick, fid, kind, d in ev.get("events") or []:
        if kind in ("SUBSCRIPTION",):
            continue
        what = ", ".join(f"{k} {v}" for k, v in d.items()
                         if k in ("amount", "gated", "due_tick", "shortfall", "done",
                                  "mult", "reason", "drawn", "limit"))
        console.print(f"  t{tick:>5}  {fid:<22} {kind:<12} {what}")
    console.print(f"  LP instructions sent {ev.get('lp_sent', 0)} · largest "
                  f"instruction burst {ev.get('max_instr_per_tick', 0)}/tick "
                  f"(HOUSE_ORDER_QUOTA_PER_TICK 200)")
    if ev.get("house_errors"):
        console.print(f"  [red]house agent errors: {ev['house_errors']}[/red]")
    out = checks(ev, block)
    for name, ok in out:
        console.print(f"  [{'green' if ok else 'red'}]{'PASS' if ok else 'FAIL'}[/] {name}")
    return out
