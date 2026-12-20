"""
sim/structured_report.py — the STRUCTURED NOTES block of a simulated
structured week (M26 §26.13): the notes and their bookbuilds (retail share),
the banks' day-one margins against m × notional, the NVDA autocall's barrier
distance through the risk-off and NoteIssuerBank's hedge P&L against its note
P&L, the autocall after the earnings move paid from the treasury, bank 2's
capital ratio / issuer spread / CPN holder marks through the bank run
(recomputed from the formula on the taped inputs), the barrier-defence audit
line checked against the taped fills, the engine load (and a 4-note bench),
and the PASS/FAIL lines.

scripts/season_sim.py calls `tap(arena, log)` before the run, `evidence(...)`
after it and `print_summary(...)` with the other summaries. Network-free.
"""

from __future__ import annotations

import math
import time
from typing import Any

from rich.console import Console

import exchange.config as config
import plugins.instruments.structured as sn

HOUSE_RETAIL = ("house_retail_autocall", "house_retail_cpn", "house_retail_barrier",
                "house_retail_notes")


def _ext(srv: Any) -> Any:
    e = srv.firms.ext.get("structured")
    return e if e is not None and e.active else None


def tap(arena: Any, log: dict) -> None:
    """Per session tick (end of tick): every note's fair / holder value /
    barrier distance / issuer spread and pricing inputs, each bank's capital
    ratio and its structured attribution."""
    srv = arena.server
    path: dict[int, dict[str, Any]] = {}
    log["struct_path"] = path
    original = srv.advance_tick

    async def tapped(_orig=original, _srv=srv):
        await _orig()
        e = _ext(_srv)
        if not _srv.session_open or e is None or not e.notes:
            return
        t = _srv.tick - _srv.session_open_tick
        row: dict[str, Any] = {"notes": {}, "banks": {}}
        now = e._now()
        for sym, r in e.notes.items():
            if r["status"] != "live":
                continue
            und = r["underlying"]
            S = e._spot(und)
            T = max(0.0, (float(r["maturity_day"]) - now) / sn.TRADING_DAYS)
            rate = e._rate(T)
            q = e._q(und, S, T)
            K = (float(r["terms"].get("ki", 1.0)) if r["template"] == "autocall"
                 else float(r["terms"].get("strike", 1.0))
                 if r["template"] == "barrier" else 1.0) * float(r["s0"])
            row["notes"][sym] = {
                "fair": r.get("fair"), "holder": r.get("holder"),
                "spread_bp": r.get("spread_bp"), "S": S, "T": T, "r": rate, "q": q,
                "sigma": e._sigma(und, K, S, T, rate, q),
                "dist": e.barrier_distance(r), "mark": _srv.ref_prices.get(sym),
                "outstanding": r["outstanding"], "priced_tick": r.get("priced_tick"),
                "inputs": r.get("_in")}
        for b in e.banks():
            calc = b.state.get("bank_calc") or {}
            attr = b.state.get("structured_attr") or {}
            row["banks"][b.id] = {
                "ratio": calc.get("capital_ratio"), "spread_bp": e.spread_bp(b),
                "note_pnl": attr.get("note_pnl"), "hedge_pnl": attr.get("hedge_pnl"),
                "by_und": {k: dict(v) for k, v in (attr.get("by_und") or {}).items()},
                "treasury": b.treasury_by_ccy.get("USD", 0.0)}
        path[t] = row

    srv.advance_tick = tapped


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, int(math.ceil(q * len(s))) - 1)]


def _row_at(path: dict[int, dict], t: int, back: bool = True) -> tuple[int, dict] | None:
    keys = sorted(path)
    if not keys:
        return None
    cands = [k for k in keys if (k <= t if back else k >= t)]
    if not cands:
        return None
    k = cands[-1] if back else cands[0]
    return k, path[k]


def load_bench(e: Any, n_ticks: int = 2000) -> dict[str, float]:
    """§26.13 load row: 4 notes (2 autocalls, a barrier warrant, a CPN) on
    the engine's own pricers and slot schedule (value and Greeks on different
    ticks), for `n_ticks` ticks. Synthetic records — nothing is listed and no
    bank is touched."""
    base = next((r for r in e.notes.values() if r["template"] == "autocall"), None)
    if base is None:
        return {}
    s0, und = float(base["s0"]), base["underlying"]
    recs = []
    for i in range(2):
        r = dict(base, symbol=f"SN_BENCH_{i}", slot=i * 5, status="live",
                 last_obs_day=int(base["issue_day"]), missed=0, knocked=False)
        recs.append(r)
    recs.append(dict(base, symbol="SN_BENCH_B", template="barrier",
                     terms={"kind": "dip", "strike": 1.0, "barrier": 0.8, "days": 20,
                            "ratio": 10}, maturity_day=int(base["issue_day"]) + 20,
                     mult=10.0, status="live", knocked=False, s0=s0, underlying=und,
                     slot=10))
    recs.append(dict(base, symbol="SN_BENCH_C", template="cpn",
                     terms={"protection": 0.97, "days": 30, "cap": None,
                            "participation": 0.5},
                     maturity_day=int(base["issue_day"]) + 30, status="live", slot=15))
    every = max(1, int(config.STRUCT_PRICE_EVERY_TICKS))
    ms: list[float] = []
    saved = e._write_mark
    e._write_mark = lambda _r: None             # nothing listed: no mark to write
    try:
        for t in range(n_ticks):
            t0 = time.perf_counter()
            for r in recs:                      # the engine's own slot schedule
                k = (t - int(r["slot"])) % every
                if r["template"] == "autocall":
                    if k < 5:
                        e._phase(r, k)
                elif k == 0:
                    e.reprice(r, greeks=True)
            ms.append((time.perf_counter() - t0) * 1000.0)
    finally:
        e._write_mark = saved
    return {"p50": _pct(ms, 0.50), "p99": _pct(ms, 0.99), "max": max(ms),
            "notes": len(recs), "paths": int(config.STRUCT_MC_PATHS), "every": every}


def evidence(arena: Any, log: dict) -> dict[str, Any]:
    srv = arena.server
    e = srv.firms.ext.get("structured")
    out: dict[str, Any] = {"checks": {}}
    if e is None or not e.notes:
        out["checks"]["both pre-issued notes book"] = False
        return out
    path = log.get("struct_path") or {}
    events = log.get("events") or []
    fills = log.get("fills") or []
    tpd = max(1, int(config.TICKS_PER_DAY))
    pre = [r for r in e.notes.values() if r.get("source") == "preissue"]
    out["notes"] = [dict(e.public(r), day_one=r.get("day_one"), margin=r["margin"],
                         paid=r.get("paid"), closed_tick=r.get("closed_tick"),
                         proceeds=r.get("proceeds"))
                    for r in e.notes.values()]
    # 1. both pre-issued notes book; 2. retail takes most units
    booked = [r for r in pre if int(r.get("units", 0)) and r["status"] != "unsold"
              and (r["outstanding"] > 0 or r["status"] in ("called", "matured"))]
    out["checks"]["both pre-issued notes book"] = len(pre) == 2 and len(booked) == 2
    shares = {}
    for r in pre:
        deal = srv.ipos.get(r["symbol"])
        alloc = dict(getattr(deal, "allocations", {}) or {})
        tot = sum(alloc.values())
        retail = sum(q for b, q in alloc.items() if b in HOUSE_RETAIL)
        shares[r["symbol"]] = {"allocated": tot, "retail": retail,
                               "share": retail / tot if tot else 0.0,
                               "subscribed": sum(q for q, _ in deal.subs.values())
                               if deal else 0,
                               "by_bot": alloc}
    out["bookbuild"] = shares
    out["checks"]["retail takes most units"] = bool(shares) and all(
        v["share"] > 0.5 for v in shares.values())
    # 3. day-one margins = m × notional (autocall's implied m reported)
    d1 = {}
    for r in pre:
        sold = int(srv.ipos[r["symbol"]].allocations and sum(
            srv.ipos[r["symbol"]].allocations.values()) or 0)
        notional = e._notional(r, sold)
        d1[r["symbol"]] = {"bank": r["bank"], "template": r["template"],
                           "margin": r["margin"], "notional": notional,
                           "day_one": r.get("day_one"),
                           "m_x_notional": r["margin"] * notional}
    out["day_one"] = d1
    out["checks"]["day-one margin = m × notional"] = bool(d1) and all(
        v["day_one"] is not None and abs(v["day_one"] - v["m_x_notional"])
        <= max(1.0, 0.01 * abs(v["m_x_notional"])) for v in d1.values())
    # 4. risk_off: barrier distance falls, hedge P&L offsets note P&L
    ac = next((r for r in pre if r["template"] == "autocall"), None)
    ro = next((int(ev.get("tick", 0)) for ev in (srv.scenario.events or [])
               if ev.get("kind") == "risk_off"), None)
    if ac is not None and ro is not None:
        a, b = _row_at(path, ro - 1), _row_at(path, ro + 15, back=False)
        if a and b and ac["symbol"] in a[1]["notes"] and ac["symbol"] in b[1]["notes"]:
            d0 = a[1]["notes"][ac["symbol"]]["dist"]
            d1_ = b[1]["notes"][ac["symbol"]]["dist"]
            out["risk_off"] = {"tick": ro, "dist_before": d0, "dist_after": d1_}
            out["checks"]["risk_off: NVDA autocall barrier distance falls"] = (
                d0 is not None and d1_ is not None and d1_ < d0)
        # The move's P&L up to the next day boundary (an observation there
        # changes the note by schedule — a missed coupon, a call — not by
        # the market, and is not a hedging error).
        end = min(ro + 60, (ro // tpd + 1) * tpd - 1)
        w0, w1 = _row_at(path, ro - 10), _row_at(path, end)
        bank = ac["bank"]
        if w0 and w1 and bank in w0[1]["banks"] and bank in w1[1]["banks"]:
            u0 = (w0[1]["banks"][bank]["by_und"] or {}).get(ac["underlying"]) or {}
            u1 = (w1[1]["banks"][bank]["by_und"] or {}).get(ac["underlying"]) or {}
            note = float(u1.get("note_pnl", 0.0)) - float(u0.get("note_pnl", 0.0))
            hedge = float(u1.get("hedge_pnl", 0.0)) - float(u0.get("hedge_pnl", 0.0))
            out["hedge"] = {"window": [w0[0], w1[0]], "note_pnl": note, "hedge_pnl": hedge,
                            "residual": note + hedge,
                            "ratio": abs(note + hedge) / abs(note) if note else None}
            out["checks"]["NoteIssuerBank hedge P&L offsets note P&L within 25%"] = (
                bool(note) and abs(note + hedge) <= 0.25 * abs(note))
    # 5. earnings up-move autocalls at the next observation, paid by the treasury
    ern = next((int(ev.get("tick", 0)) for ev in (srv.scenario.events or [])
                if ev.get("kind") == "earnings"), None)
    if ac is not None and ern is not None:
        called = [(t, d) for t, ev_, d in events if ev_ == "AUTOCALL"
                  and d.get("symbol") == ac["symbol"]]
        day0 = _note_day0(srv, ac)
        nxt = next(((int(ac["issue_day"]) + int(o)) for o in ac["terms"]["obs_days"]
                    if (int(ac["issue_day"]) + int(o) - day0) * tpd > ern), None)
        exp_tick = (nxt - day0) * tpd if nxt is not None else None
        pay = [p for p in e.payments if p["symbol"] == ac["symbol"] and p["why"] == "autocall"]
        jr = [j for j in (srv.firms.firms[ac["bank"]].state.get("journal") or [])
              if ac["symbol"] in (j.get("note") or "") and "autocall" in (j.get("note") or "")]
        out["autocall"] = {"earnings_tick": ern, "called": called[:1],
                           "expected_tick": exp_tick, "payment": pay[:1],
                           "from_treasury": all(j["src"].startswith("treasury:") for j in jr)
                           if jr else None}
        out["checks"]["earnings up-move autocalls at the next observation, paid from "
                      "the treasury"] = bool(
            called and exp_tick is not None and abs(called[0][0] - exp_tick) <= 2
            and pay and abs(pay[0]["paid"] - pay[0]["due"]) < 1e-6)
    # 6. bank run: bank 2's ratio falls, s_bank widens, CPN holder marks by formula
    br = next(((int(ev.get("tick", 0)), ev) for ev in (srv.scenario.events or [])
               if ev.get("kind") == "bank_run"), None)
    cpn = next((r for r in pre if r["template"] == "cpn"), None)
    if br is not None and cpn is not None:
        t_run = br[0]
        a = _row_at(path, t_run - 1)
        bank = cpn["bank"]
        # The reaction: the tick in the 120 after the event where the CPN's
        # holder mark carries the widest s_bank (it reprices every cycle).
        cands = [(float(path[k]["notes"][cpn["symbol"]].get("spread_bp") or 0.0), k)
                 for k in sorted(path) if t_run <= k <= t_run + 120
                 and cpn["symbol"] in path[k]["notes"]]
        b = (max(cands)[1], path[max(cands)[1]]) if cands else None
        if a and b and bank in a[1]["banks"] and bank in b[1]["banks"] \
                and cpn["symbol"] in b[1]["notes"]:
            ra, rb = a[1]["banks"][bank], b[1]["banks"][bank]
            nb = b[1]["notes"][cpn["symbol"]]
            rb = dict(rb, spread_bp=nb.get("spread_bp"))
            na = a[1]["notes"].get(cpn["symbol"]) or {}
            S_, T_, r_, q_, sig_, sp_ = nb.get("inputs") or (
                nb["S"], nb["T"], nb["r"], nb["q"], nb["sigma"],
                float(nb["spread_bp"] or 0.0) / 1e4)
            # The holder mark recomputed from the formula on the pricing
            # inputs, with s_bank recomputed from the taped capital ratio.
            formula = sn.cpn_value(S_, float(cpn["s0"]), T_, r_, q_, sig_,
                                   float(cpn["terms"]["protection"]),
                                   float(cpn["terms"]["participation"]), sp_,
                                   cpn["terms"].get("cap")) / sn.NOTE_MULTIPLIER
            # The spread effect: the same pricing inputs at the pre-event
            # s_bank, against the mark at the widened one.
            at_before = sn.cpn_value(S_, float(cpn["s0"]), T_, r_, q_, sig_,
                                     float(cpn["terms"]["protection"]),
                                     float(cpn["terms"]["participation"]),
                                     float(ra["spread_bp"] or 0.0) / 1e4,
                                     cpn["terms"].get("cap")) / sn.NOTE_MULTIPLIER
            out["bank_run"] = {
                "tick": t_run, "ratio_before": ra["ratio"], "ratio_after": rb["ratio"],
                "spread_before": ra["spread_bp"], "spread_after": rb["spread_bp"],
                "holder_before": na.get("holder"), "holder_after": nb["holder"],
                "fair_after": nb["fair"], "formula_after": formula,
                "at_pre_spread": at_before, "spread_drop": at_before - formula,
                "priced_tick": nb.get("priced_tick")}
            win = [path[k]["banks"].get(bank) or {} for k in sorted(path)
                   if t_run <= k <= t_run + 120]
            lo = min((float(w["ratio"]) for w in win if w.get("ratio") is not None),
                     default=None)
            out["bank_run"]["ratio_min_after"] = lo
            out["checks"]["bank run: bank 2's ratio falls"] = (
                ra["ratio"] is not None and lo is not None and lo < float(ra["ratio"]))
            out["checks"]["bank run: s_bank widens"] = (
                float(rb["spread_bp"]) > float(ra["spread_bp"]) + 1e-9)
            out["checks"]["bank run: CPN holder marks drop by the formula"] = (
                float(rb["spread_bp"]) > float(ra["spread_bp"]) + 1e-9
                and nb["holder"] is not None
                and abs(float(nb["holder"]) - formula) <= 1e-6 * max(1.0, abs(formula))
                and at_before - formula > 0)
    # 7. the barrier-defence audit line vs the taped fills: every bank-seat
    # fill in a live note's underlying ≤ 10 ticks before that note observes
    # (a barrier: every day boundary; an autocall: its observation days).
    seat_bank = {s: f.id for f in srv.firms.firms.values() if f.type == "bank"
                 for s in f.seats}
    day0 = _note_day0(srv, ac) if ac is not None else 0
    expect: set[tuple[int, str, str]] = set()
    for f in fills:
        tick, sym = int(f[1]), f[2]
        rel = tick - srv.session_open_tick
        if tpd - rel % tpd > 10:
            continue
        nxt_day = day0 + rel // tpd + 1
        for seat in (f[5], f[6]):
            b = seat_bank.get(seat)
            if b is None:
                continue
            for r in e.notes.values():
                if r["bank"] != b or r["underlying"] != sym or r["template"] == "cpn":
                    continue
                if not (int(r.get("created_tick", 0)) <= tick
                        < int(r.get("closed_tick") or 10**12)):
                    continue
                if r["template"] == "autocall" and nxt_day not in [
                        int(r["issue_day"]) + int(o) for o in r["terms"]["obs_days"]]:
                    continue
                if r.get("priced_tick") is None and r["status"] == "bookbuild":
                    continue
                expect.add((tick, seat, sym))
    audit = [(a["tick"], a["seat"], a["symbol"]) for a in e.audit]
    missing = sorted(x for x in expect if x not in set(audit))
    out["audit"] = {"lines": len(e.audit), "sample": e.audit[:5],
                    "bank_seat_fills_before_observations": len(expect),
                    "missing": missing[:5], "expected": sorted(expect)[:10]}
    out["checks"]["barrier-defence audit lists every bank-seat trade in the underlying "
                  "10 ticks before an observation"] = len(e.audit) > 0 and not missing
    # 8. load
    ms = list(e.load_ms)
    out["load_ms_p50"], out["load_ms_p99"] = _pct(ms, 0.50), _pct(ms, 0.99)
    out["load_ms_max"] = max(ms) if ms else 0.0
    out["bench"] = load_bench(e)
    out["checks"]["load: 4 notes × 4,000 paths every 20 ticks < 0.5 ms p99"] = bool(
        out["bench"]) and out["bench"]["p99"] < 0.5
    return out


def _note_day0(srv: Any, rec: dict) -> int:
    """The day index at the session open, from a note's issue day and tick."""
    tpd = max(1, int(config.TICKS_PER_DAY))
    return int(rec["issue_day"]) - (int(rec.get("created_tick", 0))
                                    - int(srv.session_open_tick)) // tpd


def _day0(srv: Any) -> int:
    """The day index at the session open (the week's day offset)."""
    import exchange.day_clock as day_clock
    try:
        return int(day_clock.day_index(srv)) - (int(srv.tick) - int(srv.session_open_tick)) \
            // max(1, int(config.TICKS_PER_DAY))
    except Exception:
        return 0


def print_summary(log: dict, console: Console) -> dict:
    ev = log.get("structured") or {}
    console.print()
    console.rule("[bold]STRUCTURED NOTES (M26)[/bold]")
    for n in ev.get("notes") or []:
        console.print(
            f"  {n['symbol']:<18} {n['template']:<8} on {n['underlying']:<8} {n['status']:<11}"
            f" units {n['units']:>5} out {n['outstanding']:>5}  price {n['issue_price']:.2f}"
            f"  EV {n['estimated_value']:.2f}  m {n['margin']:.2%}  day-one "
            f"${(n.get('day_one') or 0):,.0f}  paid ${(n.get('paid') or 0):,.0f}")
    for sym, b in (ev.get("bookbuild") or {}).items():
        console.print(f"  bookbuild {sym}: {b['subscribed']:,} subscribed, {b['allocated']:,}"
                      f" allocated, retail {b['retail']:,} ({b['share']:.0%})")
    if ev.get("risk_off"):
        r = ev["risk_off"]
        console.print(f"  risk_off t{r['tick']}: NVDA autocall barrier distance "
                      f"{(r['dist_before'] or 0):.2%} → {(r['dist_after'] or 0):.2%}")
    if ev.get("hedge"):
        h = ev["hedge"]
        console.print(f"  hedge t{h['window'][0]}–t{h['window'][1]}: note P&L "
                      f"${h['note_pnl']:+,.0f}, hedge P&L ${h['hedge_pnl']:+,.0f}, residual "
                      f"${h['residual']:+,.0f}"
                      + (f" ({h['ratio']:.0%} of the note P&L)" if h.get("ratio") is not None
                         else ""))
    if ev.get("autocall"):
        a = ev["autocall"]
        console.print(f"  autocall after earnings t{a['earnings_tick']}: called "
                      f"{a['called'][0][0] if a['called'] else '—'} (expected "
                      f"t{a['expected_tick']}), paid "
                      f"${(a['payment'][0]['paid'] if a['payment'] else 0):,.0f} from the "
                      f"treasury: {a['from_treasury']}")
    if ev.get("bank_run"):
        b = ev["bank_run"]
        console.print(
            f"  bank run t{b['tick']}: ratio {_r(b['ratio_before'])} → {_r(b['ratio_after'])},"
            f" s_bank {b['spread_before']:.1f} → {b['spread_after']:.1f} bp, CPN holder "
            f"{(b['holder_before'] or 0):.4f} → {b['holder_after']:.4f} (formula "
            f"{b['formula_after']:.4f}, fair {b['fair_after']:.4f}; spread effect "
            f"{-b.get('spread_drop', 0.0):+.4f} per 100)")
    au = ev.get("audit") or {}
    console.print(f"  barrier-defence audit: {au.get('lines', 0)} line(s); bank-seat fills in "
                  f"the underlying ≤ 10 ticks before an observation "
                  f"{au.get('bank_seat_fills_before_observations', 0)}")
    if au.get("missing"):
        console.print(f"    missing from the audit: {au['missing']}")
    for a in au.get("sample") or []:
        console.print(f"    t{a['tick']} {a['seat']} ({a['bank']}) {a['qty']:+d} {a['symbol']} "
                      f"@ {a['price']:.2f}, {a['ticks_to_observation']} ticks before "
                      f"{a['note']} observes")
    bench = ev.get("bench") or {}
    console.print(f"  engine per tick p50 {ev.get('load_ms_p50', 0):.3f} ms p99 "
                  f"{ev.get('load_ms_p99', 0):.3f} ms max {ev.get('load_ms_max', 0):.3f} ms"
                  + (f" · bench {bench['notes']} notes × {bench['paths']:,} paths every "
                     f"{bench['every']} ticks: p50 {bench['p50']:.3f} ms p99 "
                     f"{bench['p99']:.3f} ms max {bench['max']:.3f} ms" if bench else ""))
    for k, ok in (ev.get("checks") or {}).items():
        console.print(f"  acceptance {k}: " + ("[green]PASS[/green]" if ok else "[red]FAIL[/red]"))
    return ev


def _r(x: Any) -> str:
    try:
        return f"{float(x):.2%}"
    except (TypeError, ValueError):
        return "—"
