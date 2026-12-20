"""
sim/etf_report.py — the ETF block of a simulated ETF week (M22 §22.6,
§22.14): the ETF table (TD, TE, price TE, premium statistics, units created
/ redeemed per AP), the AP-arbitrage and bond-ETF evidence, the ETF engine's
share of the tick loop, and the PASS/FAIL lines.

scripts/season_sim.py calls `tap(arena, log)` before the run,
`evidence(arena, log)` after it and `print_summary(log, console)` with the
other summaries. Network-free.
"""

from __future__ import annotations

from typing import Any

from rich.console import Console

LOAD_P99_MS = 0.2                 # §22.14: 3 ETFs add < 0.2 ms p99 per tick
WINDOW_TICKS = 60                 # three strike windows


def tap(arena: Any, log: dict) -> None:
    """Per session tick, for every bond ETF: the redemption arbitrage at the
    books (buy the ETF at its ask, redeem, sell the bonds at their bids)."""
    from sim.etf_bots import redeem_profit
    srv = arena.server
    redeem: dict[str, dict[int, float | None]] = {}
    log["etf_redeem"] = redeem
    original = srv.advance_tick

    async def tapped(_orig=original, _srv=srv):
        await _orig()
        eng = getattr(_srv, "etfs", None)
        if not _srv.session_open or eng is None or not eng.active:
            return
        t = _srv.tick - _srv.session_open_tick
        for sym, f in eng.funds.items():
            if f.kind == "bond" and sym in _srv.books:
                redeem.setdefault(sym, {})[t] = redeem_profit(_srv, sym, 1)

    srv.advance_tick = tapped


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * (len(s) - 1) + 0.5))]


def evidence(arena: Any, log: dict) -> dict:
    """The §22.14 checks as data (see print_summary)."""
    srv = arena.server
    eng = srv.etfs
    out: dict[str, Any] = {"checks": {}, "table": {}}
    if not eng.funds:
        return out
    for sym, f in eng.funds.items():
        tr = eng.tracking(sym)
        per_ap: dict[str, dict[str, int]] = {}
        for st in eng.strikes:
            if st["symbol"] == sym:
                row = per_ap.setdefault(st["bot"], {"created": 0, "redeemed": 0})
                row["created" if st["action"] == "create" else "redeemed"] += st["units"]
        out["table"][sym] = dict(tr, shares_out=f.shares_out, units=f.units,
                                 per_ap=per_ap, expense_ratio=f.expense_ratio)
    flows = [fl for fl in eng.flows if fl["source"] == "scenario"]
    inflow = next((fl for fl in flows if fl["side"] == "buy"), None)
    outflow = next((fl for fl in flows if fl["side"] == "sell"), None)
    checks = out["checks"]
    # 1–4: the inflow, the creation, the return inside the band.
    if inflow is not None and inflow["symbol"] in eng.samples:
        sym = inflow["symbol"]
        samples = [x for x in eng.samples[sym] if x[2]]        # two-sided book
        t0 = inflow["start"]
        opened = next((t for t, _i, _m, p, b in samples
                       if t >= t0 and p > b), None)
        back = None
        if opened is not None:
            run_in = 0
            for t, _i, _m, p, b in samples:
                if t <= opened:
                    continue
                run_in = run_in + 1 if abs(p) <= b else 0
                if run_in >= 20:
                    back = t - 19
                    break
        created = sum(st["units"] for st in eng.strikes if st["symbol"] == sym
                      and st["action"] == "create" and st["tick"] - srv.session_open_tick >= t0)
        sold = sum(q for fv, tk, s2, _px, q, _b, seller, *_ in (log.get("fills") or [])
                   if s2 == sym and seller == "house_ap"
                   and t0 <= tk - srv.session_open_tick < t0 + inflow["duration_ticks"])
        f = eng.funds[sym]
        start_units = int(eng.cfg.get("seed_units") or 200)
        out["inflow"] = {"symbol": sym, "opened_t": opened, "back_t": back,
                         "created_units": created, "ap_sold": sold,
                         "max_premium_bp": max((p for t, _i, _m, p, _b in samples
                                                if t >= t0), default=0.0),
                         "shares_out": f.shares_out,
                         "shares_out_start": start_units * f.cu_shares}
        checks["premium_opens"] = opened is not None
        checks["ap_creates_and_sells"] = created > 0 and sold > 0
        checks["back_inside_60"] = (opened is not None and back is not None
                                    and back - opened <= WINDOW_TICKS)
        checks["shares_out_rise"] = (f.shares_out - start_units * f.cu_shares
                                     == (f.created - f.redeemed) * f.cu_shares
                                     and f.created >= created > 0)
        tr = out["table"][sym]
        checks["td_within_5bp"] = abs(tr["td_bp"] - tr["expected_td_bp"]) <= 5.0
    # 5: the bond-ETF lesson.
    if outflow is not None and outflow["symbol"] in eng.samples:
        sym = outflow["symbol"]
        red = (log.get("etf_redeem") or {}).get(sym) or {}
        t0 = outflow["start"]
        ticks_out = [(t, p, b) for t, _i, m, p, b in eng.samples[sym]
                     if t >= t0 and m and p < -b]
        unprofitable = [t for t, _p, _b in ticks_out
                        if red.get(t) is not None and red[t] <= 0]
        redeemed = sum(st["units"] for st in eng.strikes if st["symbol"] == sym
                       and st["action"] == "redeem")
        out["outflow"] = {"symbol": sym, "ticks_beyond_band": len(ticks_out),
                          "ticks_unprofitable": len(unprofitable),
                          "max_discount_bp": -min((p for _t, p, _b in ticks_out), default=0.0),
                          "band_bp": (ticks_out[0][2] if ticks_out else 0.0),
                          "redeemed_units": redeemed,
                          "best_redeem_profit": max((v for t, v in red.items()
                                                     if t >= t0 and v is not None),
                                                    default=None)}
        checks["bond_etf_discount_persists"] = len(unprofitable) >= 100
    # 6: load.
    ms = eng.tick_ms
    tick_ms = list(log.get("tick_ms") or [])
    out["load"] = {"p50_ms": _pct(ms, 0.5), "p99_ms": _pct(ms, 0.99),
                   "max_ms": max(ms) if ms else 0.0, "ticks": len(ms),
                   "tick_p50_ms": _pct(tick_ms, 0.5), "tick_p99_ms": _pct(tick_ms, 0.99),
                   "share": (sum(ms) / sum(tick_ms)) if tick_ms and sum(tick_ms) else 0.0}
    checks["load_p99"] = bool(ms) and out["load"]["p99_ms"] < LOAD_P99_MS
    return out


def print_summary(log: dict, console: Console) -> None:
    ev = log.get("etfs") or {}
    console.rule("[bold]ETFS[/bold]")
    table = ev.get("table") or {}
    if not table:
        console.print("  no ETF listed")
        return
    console.print(f"  {'ETF':<12} {'TD bp':>7} {'exp bp':>7} {'TE':>8} {'priceTE':>8} "
                  f"{'mean bp':>8} {'max|p|':>7} {'out%':>6} {'cre':>4} {'red':>4} "
                  f"{'shares out':>11}")
    for sym, r in table.items():
        console.print(f"  {sym:<12} {r.get('td_bp', 0):>7.2f} {r.get('expected_td_bp', 0):>7.2f} "
                      f"{r.get('te', 0):>8.5f} {r.get('price_te', 0):>8.5f} "
                      f"{r.get('mean_bp', 0):>8.1f} {r.get('max_abs_bp', 0):>7.1f} "
                      f"{100 * r.get('outside_frac', 0):>5.1f}% {int(r.get('created', 0)):>4} "
                      f"{int(r.get('redeemed', 0)):>4} {r.get('shares_out', 0):>11,}")
        for ap, row in (r.get("per_ap") or {}).items():
            console.print(f"      AP {ap:<16} created {row['created']:>3}  "
                          f"redeemed {row['redeemed']:>3}")
    inf = ev.get("inflow")
    if inf:
        console.print(f"  inflow {inf['symbol']}: premium above the band at "
                      f"t{inf['opened_t']} (max {inf['max_premium_bp']:+.1f} bp), back "
                      f"inside from t{inf['back_t']}; AP sold {inf['ap_sold']:,} shares and "
                      f"created {inf['created_units']} CU; shares out "
                      f"{inf['shares_out_start']:,} → {inf['shares_out']:,}")
    out = ev.get("outflow")
    if out:
        console.print(f"  outflow {out['symbol']}: {out['ticks_beyond_band']} ticks at a "
                      f"discount beyond the {out['band_bp']:.1f} bp band (max "
                      f"{out['max_discount_bp']:.1f} bp), {out['ticks_unprofitable']} of "
                      f"them with the redemption unprofitable at the bond books' bids; "
                      f"redeemed {out['redeemed_units']} CU (best book profit "
                      f"{out['best_redeem_profit'] if out['best_redeem_profit'] is None else round(out['best_redeem_profit'], 2)})")
    load = ev.get("load") or {}
    console.print(f"  ETF engine per tick: p50 {load.get('p50_ms', 0):.3f} ms · p99 "
                  f"{load.get('p99_ms', 0):.3f} ms · max {load.get('max_ms', 0):.3f} ms "
                  f"over {load.get('ticks', 0)} ticks"
                  + (f" — whole tick p50 {load['tick_p50_ms']:.2f} / p99 "
                     f"{load['tick_p99_ms']:.2f} ms, ETF share "
                     f"{100 * load.get('share', 0):.1f}%" if load.get("tick_p99_ms") else ""))
    names = {"premium_opens": "the inflow opens a premium above the band",
             "ap_creates_and_sells": "the AP sells into it and creates",
             "back_inside_60": "premium back inside the band within 60 ticks",
             "shares_out_rise": "shares outstanding rise by the created units",
             "td_within_5bp": "ARENA10_ETF TD within ±5 bp of −ER × days/252",
             "bond_etf_discount_persists": "CORP_ETF discount > band ≥ 100 ticks, "
                                           "redemptions unprofitable at the bids (§22.7)",
             "load_p99": f"ETF engine p99 < {LOAD_P99_MS} ms per tick"}
    for key, label in names.items():
        if key in ev.get("checks", {}):
            ok = ev["checks"][key]
            console.print(f"  {'[green]PASS[/green]' if ok else '[red]FAIL[/red]'}  {label}")
