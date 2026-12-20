"""
sim/vol_report.py — the VOLATILITY block of a simulated vol week (M23
§23.13): the VX curve before / at / after the spike, ShortVolCarry's roll and
its spike loss against its own vix_scan stress point, the relaxation, the VX1
special opening quotation recomputed from the tape, VarianceBuyer's variance
swap recomputed from the taped day-boundary marks, the engine's per-tick
load, and the PASS/FAIL lines.

scripts/season_sim.py calls `tap(arena, log)` before the run, `evidence(...)`
after it and `print_summary(...)` with the other summaries. Network-free.
"""

from __future__ import annotations

import math
import time
from typing import Any

from rich.console import Console

UND = "ARENA10"


def tap(arena: Any, log: dict) -> None:
    """Per session tick (end of tick): ARENA_VIX, VX fair + mark, the ARENA10
    mark; and the wall time the vol engine spends per tick (its on_tick and
    every recompute, wherever triggered)."""
    srv = arena.server
    vp = srv.vol_products
    path: dict[int, dict[str, Any]] = {}
    log["vol_path"] = path
    ms: dict[int, float] = {}
    log["vol_ms"] = ms

    def timed(fn: Any) -> Any:
        def wrapper(*a: Any, **kw: Any) -> Any:
            t0 = time.perf_counter()
            try:
                return fn(*a, **kw)
            finally:
                t = srv.tick - srv.session_open_tick
                ms[t] = ms.get(t, 0.0) + (time.perf_counter() - t0) * 1e3
        return wrapper

    def timed_async(fn: Any) -> Any:
        async def wrapper(*a: Any, **kw: Any) -> Any:
            t0 = time.perf_counter()
            try:
                return await fn(*a, **kw)
            finally:
                t = srv.tick - srv.session_open_tick
                ms[t] = ms.get(t, 0.0) + (time.perf_counter() - t0) * 1e3
        return wrapper

    originals = {"recompute": vp.recompute, "on_tick": vp.on_tick}
    vp.recompute = timed(vp.recompute)
    vp.on_tick = timed_async(vp.on_tick)
    log["_vol_restore"] = lambda: [setattr(vp, k, f) for k, f in originals.items()]
    original = srv.advance_tick

    async def tapped(_orig=original, _srv=srv):
        await _orig()
        if not _srv.session_open or not vp.active:
            return
        t = _srv.tick - _srv.session_open_tick
        row: dict[str, Any] = {"vix": vp.vix, "S": _srv.ref_prices.get(UND),
                               "day": _srv.day_index()}
        for sym in ("VX1", "VX2"):
            if sym in _srv.books:
                row[sym] = vp.vx_fair.get(sym)
                row[sym + "_mark"] = _srv.ref_prices.get(sym)
        path[t] = row

    srv.advance_tick = tapped


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * (len(s) - 1) + 0.5))]


def _bot(arena: Any, preset: str) -> Any:
    return next((b for b in arena.bots if b.preset == preset), None)


def evidence(arena: Any, log: dict) -> dict:
    """The §23.13 checks as data (see print_summary)."""
    import exchange.config as config
    import plugins.instruments.varswap as vs
    restore = log.pop("_vol_restore", None)
    if restore:
        restore()
    srv = arena.server
    vp = srv.vol_products
    events = log.get("events", [])
    path = log.get("vol_path") or {}
    out: dict[str, Any] = {"checks": {}}
    spike = next((t for t, n, d in events if n == "VOL_UPDATE"
                  and d.get("reason") == "vol_spike" and d.get("underlying") == UND), None)
    out["spike_tick"] = spike
    if spike is None or spike - 1 not in path or spike not in path:
        return out
    before, at = path[spike - 1], path[spike]

    def shape(row: dict) -> str:
        from plugins.instruments.vix import curve_shape
        if row.get("VX1") is None or row.get("VX2") is None or row.get("vix") is None:
            return "mixed"
        return curve_shape(row["vix"], row["VX1"], row["VX2"])

    # 1. contango before the spike; ShortVolCarry earns the roll
    pre = [path[t] for t in sorted(path) if 1 <= t < spike]
    contango = [shape(r) == "contango" for r in pre]
    out["contango_share_pre"] = sum(contango) / max(1, len(contango))
    svc = _bot(arena, "short_vol_carry")
    entry = next((e for e in (svc.log if svc else []) if e["pos"] < 0), None)
    pre_log = {e["tick"]: e for e in (svc.log if svc else [])}
    roll = None
    if entry is not None and spike - 1 in pre_log:
        e1 = pre_log[spike - 1]
        roll = (entry["mark"] - e1["mark"]) * (-e1["pos"]) * 100.0
        out["svc_entry"] = {"tick": entry["tick"], "mark": entry["mark"],
                            "vix": entry["vix"]}
    out["svc_roll_pnl"] = roll
    out["checks"]["contango before the spike, short VX1 earns the roll"] = bool(
        out["contango_share_pre"] >= 0.99 and roll is not None and roll > 0)
    # 2. the spike: VIX jumps ≈ ATM bump × 100, VX1 less, VX2 less again
    atm_before = next((d["atm"] for t, n, d in reversed(events) if n == "VOL_UPDATE"
                       and d.get("underlying") == UND and t < spike), None)
    atm_after = next((d["atm"] for t, n, d in events if n == "VOL_UPDATE"
                      and d.get("underlying") == UND and t == spike), None)
    dv = at["vix"] - before["vix"]
    d1, d2 = at["VX1"] - before["VX1"], at["VX2"] - before["VX2"]
    bump = ((atm_after or 0) - (atm_before or 0)) * 100.0
    out["spike"] = {"vix": [before["vix"], at["vix"]], "VX1": [before["VX1"], at["VX1"]],
                    "VX2": [before["VX2"], at["VX2"]], "d_vix": dv, "d_vx1": d1,
                    "d_vx2": d2, "atm_bump_pts": bump, "shape": shape(at)}
    out["checks"]["spike: VIX ≈ ATM bump × 100, VX1 less, VX2 less, backwardation"] = bool(
        bump > 0 and abs(dv / bump - 1.0) < 0.15 and dv > d1 > d2 > 0
        and shape(at) == "backwardation")
    # 3. ShortVolCarry's spike loss vs its vix_scan stress point (+1 × VOV)
    if svc is not None and spike - 1 in pre_log and spike in pre_log:
        e0, e1 = pre_log[spike - 1], pre_log[spike]
        loss = (e1["mark"] - e0["mark"]) * (-e0["pos"]) * 100.0
        stress = (e0["losses"] or [0.0] * 23)[21]
        out["svc_spike"] = {"pos": e0["pos"], "loss": loss, "stress_point": stress,
                            "ratio": loss / stress if stress else None}
        out["checks"]["short VX1 spike loss within 10% of its scan stress point"] = bool(
            stress and abs(loss / stress - 1.0) <= 0.10)
    # 4. relaxation toward contango over the next 3 days
    tpd = max(1, int(config.TICKS_PER_DAY))
    later = spike + 3 * tpd
    lt = max((t for t in path if t <= later and path[t].get("VX2") is not None
              and path[t].get("VX1") is not None), default=None)
    if lt is not None:
        s0 = at["VX2"] - at["VX1"]
        s3 = path[lt]["VX2"] - path[lt]["VX1"]
        out["relax"] = {"slope_at_spike": s0, "slope_3d": s3, "tick": lt,
                        "vix_3d": path[lt]["vix"]}
        out["checks"]["curve relaxes toward contango over 3 days"] = bool(
            s3 > s0 and path[lt]["vix"] < at["vix"])
    # 5. the SOQ = the mean of the published window VIX (from the tape)
    soq = next(((t, d) for t, n, d in events if n == "VIX_SETTLEMENT"), None)
    if soq is not None:
        pub = [d["soq_vix"] for t, n, d in events if n == "VOL_UPDATE"
               and d.get("reason") == "soq" and "soq_vix" in d
               and d.get("soq_symbol") == soq[1]["symbol"]]
        mean = sum(pub) / len(pub) if pub else None
        out["soq"] = {"tick": soq[0], "soq": soq[1]["soq"], "published_mean": mean,
                      "window": len(pub), "source": soq[1]["source"]}
        out["checks"]["VX1 SOQ = mean of the published window VIX"] = bool(
            mean is not None and len(pub) == soq[1]["window"]
            and abs(mean - soq[1]["soq"]) < 1e-5)
    # 6. VarianceBuyer: its variance swap against the formula on taped closes
    vb = _bot(arena, "variance_buyer")
    sym = getattr(vb, "symbol", "VARSWAP_A10_21D")
    st = vp.varswaps.get(sym)
    if vb is not None and st is not None and vb.fills:
        vp.settle_symbol(sym)                      # crystallise at the close
        st = vp.varswaps[sym]
        days = sorted({r["day"] for r in path.values()})
        first = min(path)
        taped = [path[first]["S"]]
        for d in days[1:]:
            t_d = min(t for t, r in path.items() if r["day"] == d)
            taped.append(path[t_d]["S"])
        n = len(taped) - 1
        rv = vs.realised_variance(taped)
        frac = n / st["tenor"]
        qty = sum(q for _, q, _ in vb.fills)
        k = sum(q * px for _, q, px in vb.fills) / qty          # vwap, display only
        # Σ over its fills of N_var,i × [(n/N) σ²_R + (1 − n/N) K_fair² − K_i²] × df
        formula = sum(vs.value(vs.n_var(q, px), px, frac, rv, st["k_fair"], st["df"])
                      for _, q, px in vb.fills)
        led = vp.ledger.get((vb.team_id, sym)) or {}
        out["variance_buyer"] = {"qty": qty, "strike": k, "observations": n,
                                 "realised_vol_taped": math.sqrt(rv),
                                 "realised_vol_engine": math.sqrt(max(0.0, st["realised"])),
                                 "formula": formula, "ledger_paid": led.get("paid"),
                                 "fees": vb.portfolio.total_fees_paid}
        out["checks"]["variance swap P&L = the formula on the taped closes"] = bool(
            formula is not None and led.get("paid") is not None
            and abs(led["paid"] - formula) <= 0.01 + 1e-6 * abs(formula)
            and abs(rv - st["realised"]) < 1e-6)
    # 7. load: the engine's per-tick cost
    vol_ms = list((log.get("vol_ms") or {}).values())
    out["load_ms_p50"], out["load_ms_p99"] = _pct(vol_ms, 0.5), _pct(vol_ms, 0.99)
    out["load_ms_max"] = max(vol_ms) if vol_ms else 0.0
    out["checks"]["load: VIX + VX + variance swap < 0.5 ms p99 per tick"] = bool(
        vol_ms and out["load_ms_p99"] < 0.5)
    rej = log.get("errors") or {}
    out["vega_rejections"] = sum(v.get("VEGA_LIMIT", 0) for v in rej.values())
    return out


def print_summary(log: dict, console: Console) -> dict:
    ev = log.get("vol") or {}
    console.print()
    console.rule("[bold]VOLATILITY PRODUCTS (M23)[/bold]")
    sp = ev.get("spike") or {}
    if sp:
        console.print(
            f"  spike t{ev.get('spike_tick')}: ARENA_VIX {sp['vix'][0]:.3f} → {sp['vix'][1]:.3f}"
            f" (Δ {sp['d_vix']:+.3f}; ATM bump {sp['atm_bump_pts']:+.2f} pts)  "
            f"VX1 {sp['VX1'][0]:.3f} → {sp['VX1'][1]:.3f} (Δ {sp['d_vx1']:+.3f})  "
            f"VX2 {sp['VX2'][0]:.3f} → {sp['VX2'][1]:.3f} (Δ {sp['d_vx2']:+.3f})  "
            f"curve {sp['shape']}")
    console.print(f"  contango before the spike: {ev.get('contango_share_pre', 0):.0%} of ticks"
                  + (f"  · short_vol_carry roll P&L to the spike "
                     f"${ev['svc_roll_pnl']:+,.2f}" if ev.get("svc_roll_pnl") is not None else ""))
    if ev.get("svc_spike"):
        s = ev["svc_spike"]
        console.print(f"  short_vol_carry {s['pos']} VX1: spike loss ${s['loss']:,.2f} vs "
                      f"vix_scan stress point ${s['stress_point']:,.2f} "
                      f"(ratio {s['ratio']:.3f})" if s.get("ratio") else "")
    if ev.get("relax"):
        r = ev["relax"]
        console.print(f"  relaxation: VX2−VX1 {r['slope_at_spike']:+.3f} at the spike → "
                      f"{r['slope_3d']:+.3f} at t{r['tick']} (ARENA_VIX {r['vix_3d']:.3f})")
    if ev.get("soq"):
        q = ev["soq"]
        console.print(f"  t{q['tick']:>5} VIX_SETTLEMENT SOQ {q['soq']:.4f} ({q['source']}, "
                      f"{q['window']} ticks; published mean {q['published_mean']:.4f})")
    if ev.get("variance_buyer"):
        v = ev["variance_buyer"]
        console.print(
            f"  variance_buyer {v['qty']} @ {v['strike']:.2f}: {v['observations']} closes, "
            f"realised {v['realised_vol_taped']:.3f} (engine {v['realised_vol_engine']:.3f})"
            f"  formula ${(v['formula'] or 0):+,.2f}  ledger ${(v['ledger_paid'] or 0):+,.2f}"
            f"  fees ${v['fees']:,.2f}")
    console.print(f"  vol engine per tick p50 {ev.get('load_ms_p50', 0):.3f} ms p99 "
                  f"{ev.get('load_ms_p99', 0):.3f} ms max {ev.get('load_ms_max', 0):.3f} ms"
                  f" · VEGA_LIMIT rejections {ev.get('vega_rejections', 0)}")
    for k, ok in (ev.get("checks") or {}).items():
        console.print(f"  acceptance {k}: " + ("[green]PASS[/green]" if ok else "[red]FAIL[/red]"))
    return ev
