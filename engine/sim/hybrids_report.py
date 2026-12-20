"""
sim/hybrids_report.py — the HYBRIDS block of a simulated hybrid week (M25
§25.13): the convertible bookbuild (offer in range, conversion price = 1.40
× the window VWAP recomputed from the tape), the launch hedge (the house
convert arb selling the underlying in the 20 ticks after pricing), the
convert-arb desk's P&L through the earnings jump and its delta band, the
forced call (convert or redeem, per the rule recomputed from the tape), the
downgrade's cut against the CS01 estimate, the rally capped by the
preferred's call, and the lattice's share of the tick loop.

scripts/season_sim.py calls `tap(arena, log)` before the run,
`evidence(arena, log)` after it and `print_summary(log, console)` with the
other summaries. Network-free.
"""

from __future__ import annotations

from typing import Any

from rich.console import Console

LOAD_P99_MS = 0.5                 # §25.13: 3 lattices (n = 200) every 5 ticks
ARB = "convert_arb"
HOUSE_ARB = "house_convert_arb"


def tap(arena: Any, log: dict) -> None:
    """Per session tick: every hybrid's mark, the underlyings' marks and the
    convert-arb desk's net delta per underlying."""
    from sim.hybrid_bots import hybrid_symbols, net_delta
    srv = arena.server
    rows: list[dict] = []
    log["hybrid_ticks"] = rows
    original = srv.advance_tick

    async def tapped(_orig=original, _srv=srv):
        await _orig()
        if not _srv.session_open or not _srv.hybrids.active:
            return
        t = _srv.tick - _srv.session_open_tick
        marks = _srv.market_state.marks
        row: dict[str, Any] = {"t": t, "marks": {}, "ref": {}, "delta": {}}
        for sym in hybrid_symbols(arena):
            m = marks.get(sym) or {}
            row["marks"][sym] = {k: m.get(k) for k in (
                "clean", "model", "cs01", "spread_bp", "ytw", "perp_value",
                "call_value", "mark", "delta_shares", "parity", "call_notice")}
            row["ref"][sym] = _srv.ref_prices.get(sym)
            und = _srv.specs[sym].underlying
            if und:
                row["ref"][und] = _srv.ref_prices.get(und)
        for rec in (_srv.market_state.hybrids.issuance or {}).values():
            und = rec.get("underlying")
            if und:
                row["ref"][und] = _srv.ref_prices.get(und)
        bot = next((b for b in arena.bots if b.team_id == ARB), None)
        if bot is not None:
            for und in {_srv.specs[s].underlying for s in hybrid_symbols(arena, "convertible")}:
                row["delta"][und] = net_delta(bot, arena, und)
        rows.append(row)

    srv.advance_tick = tapped


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * (len(s) - 1) + 0.5))]


def _events(log: dict, name: str) -> list[tuple[int, dict]]:
    return [(t, d) for t, e, d in (log.get("events") or []) if e == name]


def evidence(arena: Any, log: dict) -> dict:
    """The §25.13 checks as data (see print_summary)."""
    import exchange.config as config
    srv = arena.server
    eng = srv.hybrids
    st = srv.market_state.hybrids
    out: dict[str, Any] = {"checks": {}}
    checks = out["checks"]
    if st is None:
        return out
    open_t = srv.session_open_tick
    fills = log.get("fills") or []
    rows = log.get("hybrid_ticks") or []
    by_t = {r["t"]: r for r in rows}
    # 1. The bookbuild.
    for sym, rec in st.issuance.items():
        lo, hi = rec["range"]
        w0, w1 = rec["window"]
        und = rec["underlying"]
        pq = q = 0.0
        for _v, tk, s2, px, qty, *_ in fills:
            # The book is open from its open tick until it prices at the
            # close tick (pricing runs before that tick's trades).
            if s2 == und and w0 <= tk - open_t < w1:
                pq += px * qty
                q += qty
        vwap = pq / q if q else None
        out["bookbuild"] = {"symbol": sym, "offer": rec["offer"], "range": [lo, hi],
                            "placed": rec["placed"], "reference": rec["reference"],
                            "reference_kind": rec["reference_kind"], "tape_vwap": vwap,
                            "conversion_price": rec["conversion_price"],
                            "premium_pct": rec["premium_pct"],
                            "priced_t": rec["priced_tick"],
                            "allocations": rec.get("allocations") or {}}
        checks["bookbuild_in_range"] = rec["offer"] is not None and lo <= rec["offer"] <= hi
        checks["conversion_price_1_40_vwap"] = (
            vwap is not None and abs(rec["conversion_price"]
                                     - (1 + rec["premium_pct"]) * vwap) < 1e-6 * vwap)
        # 2. The launch hedge.
        p0 = int(rec["priced_tick"])
        hedge_ticks = int(st.cfg.get("launch_hedge_ticks", 20))
        sold = sum(qty for _v, tk, s2, _px, qty, _b, seller, *_ in fills
                   if s2 == und and seller == HOUSE_ARB and p0 <= tk - open_t <= p0 + hedge_ticks)
        bought = sum(qty for _v, tk, s2, _px, qty, buyer, _s, *_ in fills
                     if s2 == und and buyer == HOUSE_ARB and p0 <= tk - open_t <= p0 + hedge_ticks)
        alloc = int((rec.get("allocations") or {}).get(HOUSE_ARB, 0))
        def _und_px(t: int) -> float | None:
            for r in rows:
                if r["t"] >= t and und in r["ref"]:
                    return r["ref"][und]
            return None
        before = next((r["ref"].get(und) for r in reversed(rows)
                       if r["t"] <= p0 and und in r["ref"]), None) or out.get("bookbuild", {}).get("reference")
        after = _und_px(p0 + hedge_ticks)
        out["launch"] = {"underlying": und, "allocated": alloc, "sold": sold,
                         "bought": bought, "px_before": before, "px_after": after}
        checks["launch_hedge_sells"] = alloc > 0 and sold > 0 and sold > bought
    # 3. Convert arb through the earnings jump.
    earn = next(((t, d) for t, e, d in (log.get("events") or [])
                 if e == "CALENDAR_EVENT" and d.get("kind") == "earnings"), None)
    if earn is None:
        earn = next(((ev.get("tick"), ev) for ev in srv.scenario.events
                     if ev.get("kind") == "earnings"), (None, None))
    et = earn[0]
    if et is not None and any(b.team_id == ARB for b in arena.bots):
        start, end = max(0, int(et) - 10), int(et) + 60
        pnl = arena.window_pnl(ARB, start, end)
        band = int(config.DELTA_BAND)
        samples = [abs(v) for r in rows for v in r["delta"].values()]
        inside = sum(1 for v in samples if v <= band)
        frac = inside / len(samples) if samples else 0.0
        out["convert_arb"] = {"earnings_t": int(et), "window": [start, end], "pnl": pnl,
                              "band": band, "inside_frac": frac,
                              "max_abs_delta": max(samples, default=0.0)}
        checks["convert_arb_gamma_positive"] = pnl > 0
        checks["convert_arb_delta_in_band"] = frac >= 0.95
    # 4. The forced call.
    calls = [r for r in st.log if r.get("event") in ("conversion", "redemption")
             and r.get("reason") == "call"]
    if calls:
        c = calls[0]
        sym = c["symbol"]
        held = {}
        t_end = int(c["session_tick"])
        row = by_t.get(t_end - 1) or {}
        rule_convert = c["parity"] > c["price"] + c["accrued"]
        expired = [d for _t, d in _events(log, "EXPIRY") if d.get("symbol") == sym]
        left = sum(abs(p.positions.get(sym, 0)) for p in srv.portfolios.values())
        out["call"] = {"symbol": sym, "notice_t": next((r["session_tick"] for r in st.log
                                                        if r.get("event") == "call"
                                                        and r["symbol"] == sym), None),
                       "end_t": t_end, "parity": c["parity"], "call_price": c["price"],
                       "accrued": c["accrued"], "converted": c["converted"],
                       "redeemed": c["redeemed"], "rule_convert": rule_convert,
                       "positions_left": left, "held_before": held,
                       "mark_before": (row.get("marks") or {}).get(sym)}
        checks["call_converts_or_redeems_all"] = (
            left == 0 and bool(expired)
            and (bool(c["converted"]) == rule_convert or not (c["converted"] or c["redeemed"]))
            and not (c["converted"] and c["redeemed"]))
    # 5. The downgrade.
    dg = next((r for r in st.log if r.get("event") == "downgrade"), None)
    if dg is not None:
        t_dg = next((t for t, d in _events(log, "CALENDAR_EVENT")
                     if d.get("kind") == "downgrade"), None)
        before = (by_t.get((t_dg or 0) - 1, {}).get("marks") or {}).get(dg["symbol"]) or {}
        after = (by_t.get(t_dg or 0, {}).get("marks") or {}).get(dg["symbol"]) or {}
        dspread = dg["spread_bp_after"] - dg["spread_bp_before"]
        est = float(before.get("cs01") or 0.0) / 10.0 * dspread       # per 100
        cut = (after.get("model") or 0.0) - (before.get("model") or 0.0)
        out["downgrade"] = {"symbol": dg["symbol"], "t": t_dg, "spread_move_bp": dspread,
                            "model_before": before.get("model"),
                            "model_after": after.get("model"),
                            "cut": cut, "cs01_estimate": est,
                            "ratio": cut / est if est else None}
        checks["downgrade_cut_by_credit_sensitivity"] = (
            est < 0 and cut < 0 and 0.5 <= cut / est <= 1.5)
    # 6. The rally and the preferred's call cap.
    fed = next((t for t, d in _events(log, "RATE_DECISION")), None)
    pf_sym = next((s for s in st.cfg.get("list", []) if s.endswith("_PFD")), None)
    if fed is not None and pf_sym:
        pre = [r for r in rows if fed - 5 <= r["t"] < fed]
        post = [r for r in rows if fed + 60 <= r["t"] <= fed + 120]
        m0 = (pre[-1]["marks"].get(pf_sym) or {}) if pre else {}
        m1 = (post[-1]["marks"].get(pf_sym) or {}) if post else {}
        y0, y1 = m0.get("ytw"), m1.get("ytw")
        cap = m1.get("call_value")
        out["rally"] = {"symbol": pf_sym, "t": fed, "ytw_before": y0, "ytw_after": y1,
                        "perp_after": m1.get("perp_value"), "call_value_after": cap}
        checks["rally_capped_by_call"] = (
            y0 is not None and y1 is not None and cap is not None and y1 > y0
            and y1 <= cap + 1e-9 and (m1.get("perp_value") or 0) >= y1 - 1e-9)
    errs = log.get("errors") or {}
    out["errors"] = {b: dict(errs.get(b) or {}) for b in
                     ("house_hybrid_dealer", HOUSE_ARB, ARB, "cb_buyer", "pfd_buyer")
                     if errs.get(b)}
    # 7. Load.
    ms = list(eng.tick_ms)
    tick_ms = log.get("tick_ms") or []
    out["load"] = {"p50_ms": _pct(ms, 0.5), "p99_ms": _pct(ms, 0.99),
                   "max_ms": max(ms, default=0.0), "ticks": len(ms),
                   "lattices": st.jobs_done,
                   "tick_p50_ms": _pct(tick_ms, 0.5), "tick_p99_ms": _pct(tick_ms, 0.99)}
    checks["load_p99"] = bool(ms) and out["load"]["p99_ms"] < LOAD_P99_MS
    return out


LABELS = {
    "bookbuild_in_range": "CB bookbuild prices inside its range",
    "conversion_price_1_40_vwap": "conversion price = (1 + premium) × the window VWAP (tape)",
    "launch_hedge_sells": "house convert arb sells the underlying in the 20 ticks after pricing",
    "convert_arb_gamma_positive": "ConvertArb P&L through the earnings jump > 0 (gamma)",
    "convert_arb_delta_in_band": "ConvertArb |net delta| inside DELTA_BAND (≥ 95% of ticks)",
    "call_converts_or_redeems_all": "the call converts / redeems every position per the rule",
    "downgrade_cut_by_credit_sensitivity": "the downgrade cuts the CB by its credit sensitivity",
    "rally_capped_by_call": "the rally lifts the preferred only to the call cap",
    "load_p99": f"hybrids engine p99 < {LOAD_P99_MS} ms per tick",
}


def print_summary(log: dict, console: Console) -> None:
    """The HYBRIDS block and the PASS/FAIL lines."""
    ev = log.get("hybrids") or {}
    console.rule("[bold]HYBRIDS (M25)")
    if not ev.get("checks"):
        console.print("  no hybrid listed")
        return
    bb = ev.get("bookbuild")
    if bb:
        console.print(f"  bookbuild {bb['symbol']}: offer {bb['offer']} in {bb['range']} · "
                      f"{bb['placed']} bonds · reference {bb['reference']:.4f} "
                      f"({bb['reference_kind']}; tape VWAP {bb['tape_vwap']}) → conversion "
                      f"price {bb['conversion_price']:.4f} at t{bb['priced_t']}")
    la = ev.get("launch")
    if la:
        console.print(f"  launch hedge: house arb allocated {la['allocated']} bonds, sold "
                      f"{la['sold']} {la['underlying']} on the tape (bought {la['bought']}); "
                      f"{la['underlying']} {la['px_before']} → {la['px_after']}")
    ca = ev.get("convert_arb")
    if ca:
        console.print(f"  convert arb: P&L t{ca['window'][0]}–t{ca['window'][1]} "
                      f"${ca['pnl']:,.2f}; |delta| ≤ {ca['band']} on "
                      f"{100 * ca['inside_frac']:.1f}% of ticks (max {ca['max_abs_delta']:.0f})")
    c = ev.get("call")
    if c:
        what = "converted" if c["converted"] else "redeemed"
        console.print(f"  call {c['symbol']}: notice t{c['notice_t']} → t{c['end_t']}, parity "
                      f"{c['parity']:.3f} vs call {c['call_price']:.2f} + accrued "
                      f"{c['accrued']:.3f} → {what} {c['converted'] or c['redeemed']}; "
                      f"positions left {c['positions_left']}")
    d = ev.get("downgrade")
    if d:
        console.print(f"  downgrade {d['symbol']} t{d['t']}: spread {d['spread_move_bp']:+.0f} bp, "
                      f"model {d['model_before']} → {d['model_after']} (cut {d['cut']:.3f} vs "
                      f"CS01 estimate {d['cs01_estimate']:.3f})")
    r = ev.get("rally")
    if r:
        console.print(f"  rally t{r['t']}: {r['symbol']} YTW {r['ytw_before']} → "
                      f"{r['ytw_after']} (perpetual {r['perp_after']}, call cap "
                      f"{r['call_value_after']})")
    ld = ev.get("load") or {}
    console.print(f"  hybrids engine per tick: p50 {ld.get('p50_ms', 0):.3f} ms · p99 "
                  f"{ld.get('p99_ms', 0):.3f} ms · max {ld.get('max_ms', 0):.3f} ms over "
                  f"{ld.get('ticks', 0)} ticks ({ld.get('lattices', 0)} lattices) — whole tick "
                  f"p50 {ld.get('tick_p50_ms', 0):.2f} / p99 {ld.get('tick_p99_ms', 0):.2f} ms")
    for bot, e in (ev.get("errors") or {}).items():
        console.print(f"  rejections {bot}: " + ", ".join(f"{k} {v}" for k, v in sorted(e.items())))
    for key, ok in ev["checks"].items():
        console.print(f"  {'[green]PASS' if ok else '[red]FAIL'}[/]  {LABELS.get(key, key)}")
