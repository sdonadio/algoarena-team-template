"""
sim/credit_report.py — the CREDIT block of a simulated credit week (M21
§21.16): the basis path, the BasisTrader's P&L, the roll, the default →
halt → auction → payments, every payment recomputed from the tape, the
pricing load, and the PASS/FAIL lines.

scripts/season_sim.py calls `tap(arena, log)` before the run, `evidence(...)`
after it and `print_summary(...)` with the other summaries. Network-free.
"""

from __future__ import annotations

import time
from typing import Any

from rich.console import Console

N = 100_000.0


def tap(arena: Any, log: dict) -> None:
    """Per session tick: every issuer's basis and the CDS marks; the time
    spent in the CDS pricers (load, §21.16)."""
    import plugins.instruments.credit_integration as ci
    srv = arena.server
    basis: dict[int, dict[str, float]] = {}
    log["credit_basis"] = basis
    price_ms: dict[int, float] = {}
    log["credit_price_ms"] = price_ms
    original_analytics = ci.analytics

    def timed(spec: Any, ms: Any) -> Any:
        t0 = time.perf_counter()
        try:
            return original_analytics(spec, ms)
        finally:
            t = srv.tick - srv.session_open_tick
            price_ms[t] = price_ms.get(t, 0.0) + (time.perf_counter() - t0) * 1e3

    ci.analytics = timed
    log["_credit_restore"] = lambda: setattr(ci, "analytics", original_analytics)
    original = srv.advance_tick

    async def tapped(_orig=original, _srv=srv):
        await _orig()
        if not _srv.session_open:
            return
        credit = getattr(_srv.market_state, "credit", None)
        if credit is None or not credit.issuers:
            return
        t = _srv.tick - _srv.session_open_tick
        basis[t] = {i: credit.basis_bp(i) for i in credit.issuers}

    srv.advance_tick = tapped


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * (len(s) - 1) + 0.5))]


def evidence(arena: Any, log: dict) -> dict:
    """The §21.16 checks as data (see print_summary)."""
    restore = log.pop("_credit_restore", None)
    if restore:
        restore()
    events = log.get("events", [])
    fills = log.get("fills", [])
    basis = log.get("credit_basis") or {}
    srv = arena.server
    open_t = srv.session_open_tick
    out: dict[str, Any] = {"checks": {}}
    # 1. the t300 bond-only widening opens a −40 bp basis on CORP_C
    path = sorted((t, b.get("CORP_C", 0.0)) for t, b in basis.items())
    widening = next((t for t, n, d in events if n == "CALENDAR_EVENT"
                     and d.get("kind") == "spread_widening"), None)
    after = [b for t, b in path if widening is not None and t >= widening]
    out["basis_min"] = min(after) if after else 0.0
    out["basis_at"] = {t: round(b, 2) for t, b in path if t in (299, 331, 600, 1099)}
    out["checks"]["basis_opens_minus_40"] = bool(after) and out["basis_min"] <= -35.0
    # 2. BasisTrader enters; P&L by t1100 positive (net worth: carry and
    #    financing included)
    bt = next((b for b in arena.bots if getattr(b, "preset", "") == "basis_trader"), None)
    entry = next((e for e in (bt.log if bt else []) if e["event"] == "enter"), None)
    eq = arena.equity.get(bt.team_id, []) if bt else []
    out["basis_trader"] = {"log": list(bt.log) if bt else []}
    if entry and eq:
        t0, t1 = entry["tick"], min(1099, len(eq) - 1)
        pnl = eq[t1] - eq[max(0, t0 - 1)]
        out["basis_trader"].update({"entry_tick": t0, "pnl_to_t1100": pnl})
        out["checks"]["basis_trader_pnl_positive_by_t1100"] = pnl > 0
    else:
        out["checks"]["basis_trader_pnl_positive_by_t1100"] = False
    # 3. the S2 roll lists three names
    roll = next((d for t, n, d in events if n == "ROLL" and d.get("kind") == "CDS"), None)
    out["roll"] = roll
    out["checks"]["s2_roll_three_names"] = bool(roll) and len(roll["constituents"]) == 3
    # 4. the CORP_D default halts its CDS; the auction prints within the cap
    ce = next(((t, d) for t, n, d in events if n == "CREDIT_EVENT"), None)
    st = next(((t, d) for t, n, d in events if n == "CDS_SETTLEMENT"), None)
    if st:
        # Every venue pays its own holders from the one final price: merge
        # the venues' CDS_SETTLEMENT payments (fills cover every venue too).
        merged = dict(st[1], paid={}, index_paid={})
        for t, n, d in events:
            if n != "CDS_SETTLEMENT" or d.get("issuer") != st[1].get("issuer"):
                continue
            for team, v in (d.get("paid") or {}).items():
                merged["paid"][team] = merged["paid"].get(team, 0.0) + float(v)
            for sym, rows in (d.get("index_paid") or {}).items():
                tgt = merged["index_paid"].setdefault(sym, {})
                for team, v in rows.items():
                    tgt[team] = tgt.get(team, 0.0) + float(v)
        st = (st[0], merged)
    out["credit_event"], out["settlement"] = ce, st
    halted = False
    if ce and st:
        t_ev, t_au = ce[0] + open_t, st[0] + open_t
        traded = [f for f in fills if f[2] in ce[1].get("symbols", [])
                  and t_ev < f[1] <= t_au]
        halted = not traded and "CDS_CORP_D_5Y" in ce[1].get("symbols", [])
    out["checks"]["default_halts_its_cds"] = halted
    import exchange.config as config
    fp = float(st[1]["final_price"]) if st else None
    rec = float(ce[1]["recovery_indicative"]) * 100 if ce else None
    out["checks"]["bond_vwap_within_cap"] = (
        fp is not None and rec is not None and abs(fp - rec) <= config.AUCTION_CAP_PTS + 1e-9
        and st[1].get("mode") == "bond_vwap")
    # 5. ProtectionSeller's loss = the formula recomputed from the tape
    if st:
        d = st[1]
        lgd = 1.0 - float(d["final_price"]) / 100.0
        ai = float((d.get("accrued") or {}).get("CDS_CORP_D_5Y", 0.0))
        pos: dict[str, int] = {}
        t_ev = ce[0] + open_t if ce else 0
        for v, tick, sym, px, qty, buyer, seller, _ in fills:
            if sym != "CDS_CORP_D_5Y" or tick > t_ev:
                continue
            pos[buyer] = pos.get(buyer, 0) + qty
            pos[seller] = pos.get(seller, 0) - qty
        ps = "protection_seller"
        want = pos.get(ps, 0) * N * (lgd - ai)
        got = float((d.get("paid") or {}).get(ps, 0.0))
        out["protection_seller"] = {"position": pos.get(ps, 0), "paid": got,
                                    "recomputed": want}
        out["checks"]["protection_seller_loss_matches_tape"] = (
            pos.get(ps, 0) < 0 and abs(got - want) < 0.01 and got < 0)
        # every single-name payment matches the tape
        out["checks"]["all_single_name_payments_match"] = all(
            abs(float(v) - pos.get(team, 0) * N * (lgd - ai)) < 0.01
            for team, v in (d.get("paid") or {}).items()
            if team not in _index_holders(d))
        # 6. S1 holders receive 0.25 × (1 − FP/100) per unit (less accrued);
        #    S2 holders nothing
        ip = d.get("index_paid") or {}
        s1 = ip.get("CDX_ARENA_S1_5Y") or {}
        s1_pos = _positions(fills, "CDX_ARENA_S1_5Y", st[0] + open_t)
        s1_ok = bool(s1)
        rec_s1 = srv.market_state.credit_derivs.index.get("CDX_ARENA_S1_5Y", {})
        ai_idx = float(((rec_s1.get("pending") or {}).get("CORP_D") or {}).get("ai", 0.0))
        for team, amt in s1.items():
            s1_ok = s1_ok and abs(float(amt) - s1_pos.get(team, 0) * 0.25 * (lgd - ai_idx) * N) < 0.01
        out["s1_paid"] = s1
        out["checks"]["s1_paid_quarter_lgd_s2_nothing"] = s1_ok and "CDX_ARENA_S2_5Y" not in ip
    else:
        for k in ("protection_seller_loss_matches_tape", "all_single_name_payments_match",
                  "s1_paid_quarter_lgd_s2_nothing"):
            out["checks"][k] = False
    # 7. load: CDS pricing per tick
    pm = list((log.get("credit_price_ms") or {}).values())
    out["price_ms_p50"], out["price_ms_p99"] = _pct(pm, 0.5), _pct(pm, 0.99)
    tick_ms = log.get("tick_ms") or []
    out["tick_ms_p50"], out["tick_ms_p99"] = _pct(tick_ms, 0.5), _pct(tick_ms, 0.99)
    out["checks"]["load_cds_pricing_p99_under_0_3_ms"] = out["price_ms_p99"] < 0.3
    errs = log.get("errors") or {}
    out["cs01_rejections"] = {b: e.get("CS01_LIMIT", 0) for b, e in errs.items()
                              if e.get("CS01_LIMIT")}
    return out


def _index_holders(d: dict) -> set[str]:
    out: set[str] = set()
    for rows in (d.get("index_paid") or {}).values():
        out |= set(rows)
    return out


def _positions(fills: list, symbol: str, upto: int) -> dict[str, int]:
    pos: dict[str, int] = {}
    for v, tick, sym, px, qty, buyer, seller, _ in fills:
        if sym != symbol or tick > upto:
            continue
        pos[buyer] = pos.get(buyer, 0) + qty
        pos[seller] = pos.get(seller, 0) - qty
    return pos


def print_summary(log: dict, console: Console) -> dict:
    ev = log.get("credit") or {}
    console.print()
    console.rule("[bold]CREDIT DERIVATIVES (M21)[/bold]")
    console.print(f"  CORP_C basis: min {ev.get('basis_min', 0):+.2f} bp  "
                  + "  ".join(f"t{t} {b:+.2f}" for t, b in sorted((ev.get("basis_at") or {}).items())))
    bt = ev.get("basis_trader") or {}
    for e in bt.get("log", []):
        console.print(f"  basis_trader {e['event']:<5} {e['issuer']} t{e['tick']} "
                      f"basis {e['basis_bp']:+.2f} bp")
    if "pnl_to_t1100" in bt:
        console.print(f"  basis_trader P&L entry→t1099 ${bt['pnl_to_t1100']:+,.2f} (net worth)")
    if ev.get("roll"):
        r = ev["roll"]
        console.print(f"  ROLL {r['old']} → {r['new']}: {', '.join(r['constituents'])}")
    if ev.get("credit_event"):
        t, d = ev["credit_event"]
        console.print(f"  t{t:>5} CREDIT_EVENT {d['issuer']} recovery {d['recovery_indicative']} "
                      f"auction t{d['auction_tick']} ({d['mode']})")
    if ev.get("settlement"):
        t, d = ev["settlement"]
        console.print(f"  t{t:>5} CDS_SETTLEMENT FP {d['final_price']:.4f} "
                      f"({d.get('window_trades', 0)} bond trades in the window)  paid {d['paid']}")
    if ev.get("protection_seller"):
        p = ev["protection_seller"]
        console.print(f"  protection_seller position {p['position']}  paid ${p['paid']:,.2f} "
                      f"(recomputed ${p['recomputed']:,.2f})")
    console.print(f"  CDS pricing per tick p50 {ev.get('price_ms_p50', 0):.3f} ms "
                  f"p99 {ev.get('price_ms_p99', 0):.3f} ms · tick loop p50 "
                  f"{ev.get('tick_ms_p50', 0):.3f} ms p99 {ev.get('tick_ms_p99', 0):.3f} ms")
    if ev.get("cs01_rejections"):
        console.print(f"  CS01_LIMIT rejections {ev['cs01_rejections']}")
    for k, ok in (ev.get("checks") or {}).items():
        console.print(f"  acceptance {k}: " + ("[green]PASS[/green]" if ok else "[red]FAIL[/red]"))
    return ev
