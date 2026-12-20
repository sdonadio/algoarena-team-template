#!/usr/bin/env python
"""
scripts/season_sim.py — AlgoArena season simulator / balance harness.

Runs a population of bots against the REAL exchange mechanics with no
network and no sleeps, then prints a season report. This is the regression
harness for the whole roadmap: after every phase, re-run it and check that
market making is still survivable, that the control benchmark is still
beatable, and that shock foreknowledge is worth a sensible amount.

Examples
--------
    # default field, 3 random shocks, reproducible
    python scripts/season_sim.py --seed 7

    # a longer season with more events
    python scripts/season_sim.py --ticks 4000 --shocks 6 --seed 1

    # run the real week scenario files (Phase 1) in sequence
    python scripts/season_sim.py --weeks 1-10 --seed 1

    # only the timing-only predictor (no direction foreknowledge)
    python scripts/season_sim.py --no-insider --seed 3

    # golden regression dump (docs/MULTI_ASSET_IMPLEMENTATION.md §8.12):
    # tick-clocked halts make the run byte-reproducible; --out writes the
    # portfolios, every fill and every equity curve as JSON
    python scripts/season_sim.py --seed 20261009 --weeks 1-10 \
        --tick-halts --out grading/golden/sim_before.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rich.console import Console
from rich.table import Table

from sim.arena import HeadlessArena, ScheduledShock
from sim.bots import BOT_PRESETS, DEFAULT_POPULATION, make_population
import exchange.scoring as scoring
from sim.report import render


# ---------------------------------------------------------------------------
# Lineups — "who wins with THIS field?"
# ---------------------------------------------------------------------------

def parse_lineup(spec: str) -> list[tuple[str, dict]]:
    """'momentum:2,passive_mm:1' → a population spec with generated bot ids.

    Bot ids are `<preset>_<n>` so the report reads the way the teacher typed
    the lineup. A bare preset name means one of them.

    Raises ValueError (with the valid presets listed) on anything unknown —
    a typo in a lineup should never silently run a different experiment.
    """
    out: list[tuple[str, dict]] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        preset, _, count_raw = part.partition(":")
        preset = preset.strip()
        if preset not in BOT_PRESETS:
            raise ValueError(
                f"Unknown bot preset {preset!r}. Valid presets: "
                f"{', '.join(sorted(BOT_PRESETS))}")
        try:
            count = int(count_raw) if count_raw.strip() else 1
        except ValueError:
            raise ValueError(
                f"Bad count in {part!r} — use preset:count, e.g. "
                f"'{preset}:2'") from None
        if count < 1:
            raise ValueError(f"Count in {part!r} must be at least 1")
        for i in range(count):
            out.append((preset, {"team_id": f"{preset}_{i + 1}"}))
    if not out:
        raise ValueError("Empty lineup — give at least one preset:count")
    return out


def shock_ids() -> list[str]:
    """Every registered shock plugin id (plugins/shocks/defaults.py)."""
    import plugins.shocks.defaults  # noqa: F401  (registers on import)
    from plugins import arena as registry
    return [s["id"] for s in registry.list_shocks()]


# ---------------------------------------------------------------------------
# Shock schedules
# ---------------------------------------------------------------------------

def typed_schedule(shock_id: str, n: int, ticks: int,
                   warmup: int = 200) -> list[ScheduledShock]:
    """`n` firings of ONE registered shock, spread over the season."""
    out: list[ScheduledShock] = []
    if n <= 0 or ticks <= warmup:
        return out
    span = ticks - warmup
    for i in range(n):
        tick = warmup + int(span * (i + 0.5) / n)
        out.append(ScheduledShock(tick=tick, shock_id=shock_id,
                                  label=f"{shock_id} t{tick}"))
    return out

def random_schedule(
    n: int, ticks: int, symbols: list[str], warmup: int = 200,
) -> list[ScheduledShock]:
    """Spread `n` shocks over the season, alternating symbol-specific and
    market-wide, with magnitudes in the range real news actually produces."""
    out: list[ScheduledShock] = []
    if n <= 0 or ticks <= warmup:
        return out
    span = ticks - warmup
    for i in range(n):
        tick = warmup + int(span * (i + 0.5) / n)
        market_wide = (i % 3 == 2)
        pct = random.choice([-0.10, -0.07, -0.05, 0.05, 0.07, 0.10])
        if market_wide:
            pct *= 0.5
            out.append(ScheduledShock(tick=tick, pct=pct, symbol=None,
                                      label=f"MKT {pct:+.0%} t{tick}"))
        else:
            sym = random.choice(symbols)
            out.append(ScheduledShock(tick=tick, pct=pct, symbol=sym,
                                      label=f"{sym} {pct:+.0%} t{tick}"))
    return out


# ---------------------------------------------------------------------------
# Runners
# ---------------------------------------------------------------------------

async def run_once(
    ticks: int,
    shocks: list[ScheduledShock],
    symbols: list[str] | None,
    seed: int | None,
    insider: bool,
    lead: int,
    post: int,
    console: Console,
    title: str = "SEASON REPORT",
    scenario=None,
    upgrades: dict | None = None,
    quiet: bool = False,
    fire_shocks: bool = True,
    lineup: list[tuple[str, dict]] | None = None,
    venues: int = 1,
    split_brain: bool = False,
    tick_halts: bool = False,
    capture: list | None = None,
    event_log: dict | None = None,
) -> dict:
    """Build a population, run a season, print the report.

    With `capture` (a list), one golden record per run is appended to it —
    see golden_record(). With `event_log` (a dict), every broadcast
    SessionEvent is appended to event_log["events"] as (tick, event, data)
    and every fill to event_log["fills"] — the --scenario summary.
    """
    spec = []
    for preset, kwargs in (lineup or DEFAULT_POPULATION):
        kwargs = dict(kwargs)
        if preset == "shock_predictor":
            kwargs["lead"] = lead
            kwargs["post"] = post
            if not insider:
                kwargs["insider"] = False
        spec.append((preset, kwargs))
    if scenario is not None and scenario.flag("banks_enabled") and not lineup:
        from sim.bank_bots import BANK_WEEK_EXTRA        # M19: PB clients to lose
        spec += [(p, dict(k)) for p, k in BANK_WEEK_EXTRA]

    bots = make_population(spec, schedule=shocks, symbols=symbols)
    arena = HeadlessArena(bots, shocks=shocks, symbols=symbols, seed=seed,
                          scenario=scenario, upgrades=upgrades,
                          fire_shocks=fire_shocks, venues=venues,
                          split_brain=split_brain, tick_halts=tick_halts)
    fills: list[list] = []
    if capture is not None or event_log is not None:
        _tap_fills(arena, fills)
    if event_log is not None:
        event_log["fills"] = fills
        event_log["events"] = []
        _tap_events(arena, event_log["events"])
        if scenario is not None and scenario.flag("rates_enabled"):
            _tap_rates(arena, event_log)                    # M10
        if scenario is not None and scenario.flag("fx_enabled"):
            event_log["fx"] = []
            _tap_fx(arena, event_log["fx"])          # M11 evidence tape
        if scenario is not None and scenario.flag("securitized_enabled"):
            _tap_securitized(arena, event_log)        # M13 evidence tape
        if scenario is not None and scenario.flag("regions_enabled"):
            _tap_regions(arena, event_log)            # M14 evidence tape
        if scenario is not None and scenario.flag("firms_enabled"):
            _tap_firms(arena, event_log)              # M17 evidence
        if scenario is not None and scenario.flag("world_enabled"):
            _tap_world(arena, event_log)              # M16 evidence tape
            event_log["world_ms"] = []
            _tap_world_time(arena, event_log["world_ms"])
        if scenario is not None and scenario.flag("hedge_funds_enabled"):
            from sim import hedge_fund_report         # M18 evidence
            hedge_fund_report.tap(arena, event_log)
        if scenario is not None and scenario.flag("extended_firms_enabled") \
                and scenario.flag("firms_enabled"):
            from sim import extended_firms_report     # M27 evidence
            extended_firms_report.tap(arena, event_log)
        if scenario is not None and scenario.flag("credit_derivs_enabled"):
            from sim import credit_report             # M21 evidence
            credit_report.tap(arena, event_log)
        if scenario is not None and scenario.flag("etfs_enabled"):
            from sim import etf_report                # M22 evidence
            etf_report.tap(arena, event_log)
        if scenario is not None and scenario.flag("hybrids_enabled"):
            from sim import hybrids_report            # M25 evidence
            hybrids_report.tap(arena, event_log)
        if scenario is not None and scenario.flag("vol_products_enabled"):
            from sim import vol_report                # M23 evidence
            vol_report.tap(arena, event_log)
        if scenario is not None and scenario.flag("funding_enabled"):
            from sim import funding_report            # M24 evidence
            funding_report.tap(arena, event_log)
        if scenario is not None and scenario.flag("structured_enabled"):
            from sim import structured_report         # M26 evidence
            structured_report.tap(arena, event_log)
        if scenario is not None and scenario.flag("private_capital_enabled"):
            _tap_pc(arena, event_log)                 # M20 evidence
        if scenario is not None and scenario.flag("banks_enabled") \
                and arena.server.firms.bank is not None:
            from sim.bank_bots import tap as _tap_banks
            _tap_banks(arena, event_log)              # M19 evidence
        event_log["tick_ms"] = []
        _tap_tick_times(arena, event_log["tick_ms"])
    try:
        await arena.open_session()
        await arena.run(ticks)
        if event_log is not None:
            event_log["options"] = options_summary(arena)
            if scenario is not None and scenario.flag("regions_enabled"):
                event_log["regions"] = regions_evidence(          # M14
                    arena, fills, event_log.get("adr_path") or [])
            if (scenario is not None and scenario.flag("world_enabled")
                    and arena.server.world.active):
                event_log["world"] = world_evidence(arena, event_log)   # M16
                event_log["listed"] = list(arena.server.books)
            if scenario is not None and scenario.flag("securitized_enabled"):
                event_log["new_issues"] = {
                    sym: {"state": d.state, "offer": d.offer_price,
                          "range": [d.range_lo, d.range_hi],
                          "shares": d.shares, "allocations": dict(d.allocations),
                          "subscribed": {b: q for b, (q, _) in d.subs.items()}}
                    for sym, d in arena.server.ipos.items()
                    if getattr(d, "kind", "equity") != "equity"}
        await arena.close_session()
        if event_log is not None and scenario is not None \
                and scenario.flag("firms_enabled"):
            event_log["firms"] = firms_evidence(arena, event_log)   # M17
            if scenario.flag("hedge_funds_enabled"):
                from sim import hedge_fund_report     # M18
                event_log["hedge_funds"] = hedge_fund_report.evidence(arena, event_log)
            if scenario.flag("private_capital_enabled"):
                event_log["pc"] = pc_evidence(arena, event_log)     # M20
            if scenario.flag("banks_enabled"):
                from sim.bank_bots import bank_evidence
                event_log["banks"] = bank_evidence(arena, event_log)  # M19
            if scenario.flag("extended_firms_enabled"):
                from sim import extended_firms_report     # M27 §27.14
                event_log["extended_firms"] = extended_firms_report.evidence(
                    arena, event_log)
        if event_log is not None:
            event_log["errors"] = {
                b.team_id: {code: sum(c.errors.get(code, 0)
                                      for c in b.clients.values())
                            for cl in b.clients.values() for code in cl.errors}
                for b in arena.bots}
            if scenario is not None and scenario.flag("credit_derivs_enabled"):
                from sim import credit_report         # M21 §21.16
                event_log["credit"] = credit_report.evidence(arena, event_log)
            if scenario is not None and scenario.flag("etfs_enabled"):
                from sim import etf_report            # M22 §22.14
                event_log["etfs"] = etf_report.evidence(arena, event_log)
            if scenario is not None and scenario.flag("hybrids_enabled"):
                from sim import hybrids_report        # M25 §25.13
                event_log["hybrids"] = hybrids_report.evidence(arena, event_log)
            if scenario is not None and scenario.flag("vol_products_enabled"):
                from sim import vol_report            # M23 §23.13
                event_log["vol"] = vol_report.evidence(arena, event_log)
            if scenario is not None and scenario.flag("funding_enabled"):
                from sim import funding_report        # M24 §24.15
                event_log["funding"] = funding_report.evidence(arena, event_log)
            if scenario is not None and scenario.flag("structured_enabled"):
                from sim import structured_report     # M26 §26.13
                event_log["structured"] = structured_report.evidence(arena, event_log)
            if scenario is not None and (scenario.flag("combos_enabled")
                                         or scenario.flag("early_exercise_enabled")):
                from sim import combos_report         # M27 §27.14
                event_log["combos"] = combos_report.evidence(arena, event_log)
        if capture is not None:
            capture.append(golden_record(arena, fills, title))
        if quiet:
            return arena.summary()
        return render(arena, console=console, lead=lead, post=post, title=title)
    finally:
        arena.close()


# ---------------------------------------------------------------------------
# Golden regression dump (--out)
# ---------------------------------------------------------------------------

def _tap_fills(arena: HeadlessArena, fills: list[list]) -> None:
    """Record every fill each venue settles, in order, without changing it.

    Trade ids are uuid4 and so are left out; everything else that decides
    the accounting (tick, symbol, price, size, parties, aggressor) is kept.
    """
    for v, srv in enumerate(arena.servers):
        original = srv._process_trade

        async def tapped(trade, _orig=original, _srv=srv, _v=v):
            fills.append([_v, _srv.tick, trade.symbol, trade.price,
                          trade.quantity, trade.buyer_id, trade.seller_id,
                          trade.aggressor])
            await _orig(trade)

        srv._process_trade = tapped


def _tap_events(arena: HeadlessArena, out: list) -> None:
    """Record every SessionEvent each venue broadcasts (unchanged)."""
    from shared.messages import SessionEvent
    for srv in arena.servers:
        original = srv._broadcast

        async def tapped(message, *a, _orig=original, _srv=srv, **kw):
            if isinstance(message, SessionEvent):
                out.append((_srv.tick - _srv.session_open_tick, message.event,
                            dict(message.data)))
            await _orig(message, *a, **kw)

        srv._broadcast = tapped


def _tap_tick_times(arena: HeadlessArena, out: list) -> None:
    """Wall-clock milliseconds of every advance_tick on venue 1 (load check)."""
    import time
    srv = arena.server
    original = srv.advance_tick

    async def timed(_orig=original):
        t0 = time.perf_counter()
        await _orig()
        out.append((time.perf_counter() - t0) * 1e3)

    srv.advance_tick = timed


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    return v[min(len(v) - 1, int(q * len(v)))]


def options_summary(arena: HeadlessArena) -> dict:
    """M12 acceptance evidence from a finished options/swaps run (§12.11)."""
    srv = arena.server
    eng = getattr(srv, "options", None)
    if eng is None or not (eng.contracts or eng.analytics or eng.swaps):
        return {}
    # Session tick of equity sample i (arena.equity is one entry per step).
    offset = (srv.tick - srv.session_open_tick) - arena.ticks_run

    def eq(team: str, st: int) -> float | None:
        path = arena.equity.get(team) or []
        i = st - offset - 1
        return round(path[i], 2) if 0 <= i < len(path) else None

    out: dict = {"reprice_ms_p50": round(_pct(eng.reprice_ms, 0.5), 3),
                 "reprice_ms_p99": round(_pct(eng.reprice_ms, 0.99), 3),
                 "reprices": len(eng.reprice_ms), "ticks": arena.ticks_run,
                 "contracts_listed": len(eng.analytics) + 0}
    cal = getattr(srv, "calendar", None)
    events = list(getattr(cal, "events", ()))
    crush = [e for e in events if e.kind == "vol_crush"]
    for bot in arena.bots:
        if bot.preset == "straddle":
            rows = []
            for e in events:
                if e.kind != "earnings" or not e.symbol:
                    continue
                c = next((x.tick for x in crush if x.underlying == e.symbol
                          and x.tick > e.tick), None)
                row = {"underlying": e.symbol, "earnings_tick": e.tick,
                       "crush_tick": c, "move": e.resolved_pct,
                       "nw_before_event": eq(bot.team_id, e.tick - 1)}
                if c is not None:
                    row["nw_before_crush"] = eq(bot.team_id, c - 1)
                    # +10: sim net worth marks longs at the book bid, and the
                    # option books requote over a few ticks after a bump.
                    row["nw_after_crush"] = eq(bot.team_id, c + 10)
                    if None not in (row["nw_before_event"], row["nw_before_crush"]):
                        row["earnings_pnl"] = round(
                            row["nw_before_crush"] - row["nw_before_event"], 2)
                    if None not in (row["nw_before_crush"], row["nw_after_crush"]):
                        row["crush_pnl"] = round(
                            row["nw_after_crush"] - row["nw_before_crush"], 2)
                rows.append(row)
            out["straddle"] = {"log": bot.log, "events": rows}
        if bot.preset == "options_mm":
            m = [row[1] for row in bot.margin_path]
            n = [row[2] for row in bot.margin_path]
            cf = [row[3] for row in bot.margin_path]
            out.setdefault("option_mms", {})[bot.team_id] = {
                "hedge": bot.hedge, "hedges": bot.hedges,
                "max_abs_delta": {u: round(v, 1) for u, v in bot.max_abs_delta.items()},
                "p95_net_abs_delta": round(_pct([d for _, d in bot.delta_path], 0.95), 1),
                "p95_end_delta": round(_pct(bot.end_delta, 0.95), 1),
                "in_band_pct": round(100.0 * sum(1 for d in bot.end_delta
                                                 if d <= bot.band())
                                     / max(1, len(bot.end_delta)), 1),
                "rejects": dict(bot.clients[bot.venues[0]].errors),
                "margin_mean": round(sum(m) / len(m), 2) if m else 0.0,
                "margin_max": round(max(m), 2) if m else 0.0,
                "contracts_mean": round(sum(n) / len(n), 1) if n else 0.0,
                "margin_per_contract": round(sum(m) / max(1, sum(n)), 2),
                "same_book_unhedged_mean": round(sum(cf) / len(cf), 2) if cf else 0.0,
                # §12.11 judged on the same book: hedged < hedge-stripped.
                "same_book_ok": (sum(m) / len(m) < sum(cf) / len(cf))
                                if (m and cf and bot.hedge) else None,
                "band": bot.band()}
    return out


def print_options_summary(log: dict, console: Console) -> None:
    """The §12.11 lines: vol events, exercises, straddle P&L, MM delta/margin,
    tick-loop timing."""
    opt = log.get("options") or {}
    events = log.get("events", [])
    if not opt and not any(e[1] in ("VOL_UPDATE", "EXERCISE") for e in events):
        return
    console.print()
    console.rule("[bold]DERIVATIVES (M12)[/bold]")
    vol_updates = sum(1 for e in events if e[1] == "VOL_UPDATE")
    bumps = [e for e in events if e[1] == "VOL_UPDATE"
             and e[2].get("reason") not in (None, "periodic")]
    console.print(f"  VOL_UPDATE {vol_updates} (bumps: "
                  + (", ".join(f"t{t} {d['underlying']} {d['reason']} atm "
                               f"{d['atm']:.3f}" for t, _, d in bumps) or "none")
                  + ")")
    ex = [e for e in events if e[1] == "EXERCISE"]
    itm = [e for e in ex if e[2].get("itm")]
    console.print(f"  EXERCISE {len(ex)} contracts expired, {len(itm)} in the money")
    for t, _, d in itm[:12]:
        console.print(f"    t{t:>5} {d['symbol']:<18} S*={d['settlement_spot']} "
                      f"exercised {d['exercised']} assigned {d['assigned']}"
                      f"{' (cash)' if d.get('cash_settled') else ''}")
    coupons = sum(1 for e in events if e[1] == "COUPON")
    if coupons:
        console.print(f"  COUPON {coupons}")
    st = opt.get("straddle") or {}
    for row in st.get("events", []):
        console.print(f"  straddle {row['underlying']}: earnings t{row['earnings_tick']} "
                      f"move {row.get('move')}  P&L into the print "
                      f"{row.get('earnings_pnl')}  crush t{row.get('crush_tick')} "
                      f"P&L {row.get('crush_pnl')}")
    for team, m in (opt.get("option_mms") or {}).items():
        console.print(f"  {team:<20} hedge={m['hedge']!s:<5} hedges {m['hedges']:>4}  "
                      f"end-of-tick max_U|Δ| p95 {m['p95_end_delta']} "
                      f"inside band {m['in_band_pct']}% of ticks "
                      f"(band {m['band']})  max|Δ| {m['max_abs_delta']}  "
                      f"margin mean ${m['margin_mean']:,.0f} "
                      f"max ${m['margin_max']:,.0f}  contracts held mean {m['contracts_mean']} "
                      f"(margin/contract ${m['margin_per_contract']:,.2f})  same book with the "
                      f"hedge stripped: margin mean ${m['same_book_unhedged_mean']:,.0f}  "
                      f"rejects {m.get('rejects')}")
    # §12.11 acceptance, judged on the SAME book (decided 2026-10-10): the
    # hedged MM's margin against its own option book with the hedge stripped.
    # The side-by-side against the twin above is information only — the
    # twin holds a different book.
    for team, m in (opt.get("option_mms") or {}).items():
        if m["hedge"] and m.get("same_book_ok") is not None:
            console.print(f"  acceptance (same book) {team}: hedged margin mean "
                          f"${m['margin_mean']:,.0f} vs hedge stripped "
                          f"${m['same_book_unhedged_mean']:,.0f} → "
                          + ("[green]PASS[/green]" if m["same_book_ok"]
                             else "[red]FAIL[/red]"))
    tick_ms = log.get("tick_ms") or []
    console.print(f"  chain repricing: {opt.get('reprices')} reprices over "
                  f"{opt.get('ticks')} ticks, p50 {opt.get('reprice_ms_p50')} ms "
                  f"p99 {opt.get('reprice_ms_p99')} ms")
    console.print(f"  tick loop (venue 1): p50 {_pct(tick_ms, 0.5):.3f} ms  "
                  f"p99 {_pct(tick_ms, 0.99):.3f} ms  max "
                  f"{max(tick_ms) if tick_ms else 0:.3f} ms over {len(tick_ms)} ticks")


def golden_record(arena: HeadlessArena, fills: list[list],
                  title: str) -> dict:
    """The comparable outcome of one run: portfolios, fills, equity curves.

    Floats are written as-is (json round-trips a float exactly), so two runs
    compare equal only if every number is bit-identical.
    """
    portfolios = {}
    for v, srv in enumerate(arena.servers):
        for team_id in sorted(srv.portfolios):
            p = srv.portfolios[team_id]
            portfolios[f"{v}:{team_id}"] = {
                "cash": p.cash,
                "positions": {s: q for s, q in sorted(p.positions.items())},
                "avg_cost": {s: c for s, c in sorted(p.avg_cost.items())},
                "realized_pnl": p.realized_pnl,
                "total_fees_paid": p.total_fees_paid,
                "total_rebates_earned": p.total_rebates_earned,
                "total_carry_paid": p.total_carry_paid,
                "starting_cash": p.starting_cash,
                "liquidated": p.liquidated,
                "net_worth": p.net_worth(srv.ref_prices,
                                         srv._bidask_marks(),
                                         specs=srv.specs),
            }
    return {
        "title": title,
        "ticks": arena.ticks_run,
        "portfolios": portfolios,
        "trades": fills,
        "equity_history": {t: list(c) for t, c in sorted(arena.equity.items())},
        "ref_prices": {s: arena.server.ref_prices[s]
                       for s in sorted(arena.server.ref_prices)},
        "exchange_revenue": sum(srv.exchange_revenue for srv in arena.servers),
    }


def write_golden(path: str, runs: list[dict], args: argparse.Namespace) -> None:
    """Write the captured runs to `path` (parent directories created)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        json.dump({"seed": args.seed, "weeks": args.weeks, "ticks": args.ticks,
                   "tick_halts": args.tick_halts, "runs": runs}, f,
                  sort_keys=True)
        f.write("\n")


async def compare_upgrade(
    key: str, target: str, args: argparse.Namespace, console: Console,
) -> None:
    """Run the same seeded season with and without one upgrade.

    Answers the question a team actually asks in a purchase window: is this
    worth the price? Both runs use the same seed, so the difference in the
    target bot's final net worth is the upgrade's contribution — compare it
    against the catalog price.
    """
    import exchange.upgrades as upgrade_mod

    if key not in upgrade_mod.CATALOG:
        console.print(f"[red]Unknown upgrade {key!r}. Choose from: "
                      f"{', '.join(upgrade_mod.CATALOG)}[/red]")
        return
    item = upgrade_mod.CATALOG[key]
    price = float(item["price"])

    symbols = args.symbols
    resolved = symbols or _all_symbols()
    shocks = random_schedule(args.shocks, args.ticks, resolved)

    def run_arm(granted):
        return run_once(
            ticks=args.ticks, shocks=list(shocks), symbols=symbols,
            seed=args.seed, insider=not args.no_insider, lead=args.lead,
            post=args.post, console=console, upgrades=granted, quiet=True,
        )

    base = await run_arm(None)
    with_up = await run_arm({target: [key]})

    def row_of(summary, team_id):
        return next((r for r in summary["bots"] if r["team_id"] == team_id), None)

    a, b = row_of(base, target), row_of(with_up, target)
    if a is None or b is None:
        console.print(f"[red]No bot named {target!r} in the population. "
                      f"Choose from: "
                      f"{', '.join(r['team_id'] for r in base['bots'])}[/red]")
        return

    delta = b["net_worth"] - a["net_worth"]
    console.print()
    console.rule(f"[bold]UPGRADE ROI — {item['label']}[/bold]")
    console.print(f"  target [bold]{target}[/bold] ({a['preset']})   "
                  f"seed {args.seed}   ticks {args.ticks:,}")
    console.print(f"  effect: [dim]{item['effect']}[/dim]")
    console.print()
    table = Table(header_style="bold")
    table.add_column("arm")
    table.add_column("net worth", justify="right")
    table.add_column("fees", justify="right")
    table.add_column("rebates", justify="right")
    table.add_column("carry", justify="right")
    table.add_column("fills", justify="right")
    for name, r in (("baseline", a), (f"with {key}", b)):
        table.add_row(name, f"${r['net_worth']:,.0f}", f"${r['fees']:,.0f}",
                      f"${r['rebates']:,.0f}", f"${r['carry']:,.0f}",
                      f"{r['trades']:,}")
    console.print(table)

    # An upgrade is permanent, so the decision horizon is every remaining
    # session — not the one week it was bought in.
    horizon = max(1, args.sessions_remaining)
    season_delta = delta * horizon
    verdict = "WORTH IT" if season_delta > price else "NOT WORTH IT"
    colour = "green" if season_delta > price else "red"
    console.print()
    console.print(f"  gain this session      [bold]${delta:,.0f}[/bold]  "
                  f"({delta / price:.2f}x price)")
    console.print(f"  gain over {horizon} sessions   "
                  f"[bold]${season_delta:,.0f}[/bold]")
    console.print(f"  upgrade price          ${price:,.0f}")
    console.print(f"  verdict                [{colour}]{verdict}[/{colour}]  "
                  f"(season payback {season_delta / price:.2f}x)")
    console.print("  [dim]One seed is one sample — re-run with several seeds "
                  "before changing a price. Note the simulated bots also cap "
                  "their own size, so a position-limit upgrade may not bind."
                  "[/dim]")


async def compare_hedge(args: argparse.Namespace, console: Console) -> None:
    """Compare a market maker that hedges with ARENA-10 against one that does not.

    Same seed, same flow, same quotes; the only difference is whether the
    market maker sells the index against its inventory. What we want to see is
    the hedged book carrying materially less equity volatility and drawdown for
    a similar level of spread income — the case for listing the contract.
    """
    import exchange.scenario as scenario_mod
    from sim.bots import BOT_PRESETS

    week = args.hedge_week
    try:
        scen = scenario_mod.load_week(week)
    except (OSError, ValueError):
        console.print(f"[red]No scenario file for week {week}[/red]")
        return
    if not scen.flag("futures_enabled"):
        console.print(f"[red]Week {week} does not list the index future[/red]")
        return

    async def run_arm(hedge_ratio: float) -> dict:
        scen_arm = scenario_mod.load_week(week)
        scen_arm.apply()
        try:
            shocks = scenario_mod.scenario_shocks(scen_arm, args.ticks)
            spec = [
                ("hedged_mm", {"team_id": "mm_under_test",
                               "hedge_ratio": hedge_ratio, "skew": 0.4}),
                ("aggressive_mm", {"team_id": "mm_rival"}),
                ("noise", {"team_id": "noise_1"}),
                ("noise", {"team_id": "noise_2"}),
                ("momentum", {"team_id": "momentum_1"}),
                ("control", {"team_id": "control"}),
            ]
            bots = make_population(spec, schedule=shocks, symbols=args.symbols)
            arena = HeadlessArena(bots, shocks=shocks, symbols=args.symbols,
                                  seed=args.seed, scenario=scen_arm,
                                  fire_shocks=False)
            try:
                await arena.open_session()
                await arena.run(args.ticks)
                await arena.close_session()
                summary = arena.summary()
                row = next(r for r in summary["bots"]
                           if r["team_id"] == "mm_under_test")
                curve = arena.equity["mm_under_test"]
                row["equity_vol"] = scoring.score_equity(curve)["vol"]
                row["max_drawdown"] = scoring.max_drawdown(curve)
                row["hedge_position"] = arena.server.portfolios[
                    "mm_under_test"].positions.get("ARENA10", 0)
                return row
            finally:
                arena.close()
        finally:
            scen_arm.restore()

    unhedged = await run_arm(0.0)
    hedged = await run_arm(args.hedge_ratio)

    console.print()
    console.rule("[bold]BROKER HEDGING — ARENA-10 index future[/bold]")
    console.print(f"  week {week}   seed {args.seed}   ticks {args.ticks:,}   "
                  f"hedge ratio {args.hedge_ratio}")
    table = Table(header_style="bold")
    table.add_column("arm")
    table.add_column("net worth", justify="right")
    table.add_column("spread capture", justify="right")
    table.add_column("rebates", justify="right")
    table.add_column("equity vol", justify="right")
    table.add_column("max drawdown", justify="right")
    table.add_column("fills", justify="right")
    table.add_column("index pos", justify="right")
    for name, r in (("unhedged", unhedged), ("hedged", hedged)):
        table.add_row(
            name, f"${r['net_worth']:,.0f}", f"${r['realized_pnl']:,.0f}",
            f"${r['rebates']:,.0f}", f"{r['equity_vol'] * 100:.4f}%",
            f"{r['max_drawdown'] * 100:.2f}%", f"{r['trades']:,}",
            f"{r['hedge_position']:+d}",
        )
    console.print(table)

    vol_cut = (1 - hedged["equity_vol"] / unhedged["equity_vol"]) \
        if unhedged["equity_vol"] else 0.0
    dd_cut = (1 - hedged["max_drawdown"] / unhedged["max_drawdown"]) \
        if unhedged["max_drawdown"] else 0.0
    console.print()
    console.print(f"  volatility reduction   [bold]{vol_cut:+.1%}[/bold]")
    console.print(f"  drawdown reduction     [bold]{dd_cut:+.1%}[/bold]")
    console.print(f"  net worth difference   "
                  f"[bold]${hedged['net_worth'] - unhedged['net_worth']:,.0f}"
                  f"[/bold]")
    console.print("  [dim]Season rank is risk-adjusted, so a hedge that cuts "
                  "vol without giving up much P&L is a scoring win even when "
                  "net worth is flat.[/dim]")


def _all_symbols() -> list[str]:
    import plugins.securities.defaults  # noqa: F401
    from plugins import arena as registry
    return [s.id for s in registry.list_securities()]


def parse_weeks(spec: str) -> list[int]:
    """'1-10' or '2,5,9' → [1..10] / [2,5,9]."""
    weeks: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            weeks.extend(range(int(a), int(b) + 1))
        elif part:
            weeks.append(int(part))
    return weeks


async def run_weeks(args: argparse.Namespace, console: Console) -> None:
    """Run the Phase 1 scenario files in sequence (one season per week)."""
    from exchange.scenario import load_week, scenario_shocks

    for week in parse_weeks(args.weeks):
        try:
            scen = load_week(week)
        except FileNotFoundError:
            console.print(f"[yellow]week {week}: no scenario file — skipped[/yellow]")
            continue
        # Each week runs under its own gate flags (config overrides via
        # apply(), order-entry gates via the arena's scenario).
        scen.apply()
        # Normally the week's own calendar supplies (and fires) the events.
        # With --shock-type the teacher is asking a different question — "what
        # does THIS shock do in week N?" — so the named shock is scheduled and
        # fired on top of whatever the week's calendar does.
        if args.shock_type:
            shocks = typed_schedule(args.shock_type, args.shocks, args.ticks)
            fire = True
        else:
            shocks = scenario_shocks(scen, args.ticks)
            fire = False
        console.print()
        console.rule(f"[bold cyan]WEEK {week:02d} — {scen.label}[/bold cyan]")
        console.print(f"  [dim]{scen.flag_summary()}[/dim]")
        await run_once(
            ticks=args.ticks, shocks=shocks, symbols=args.symbols,
            seed=(args.seed + week if args.seed is not None else None),
            insider=not args.no_insider, lead=args.lead, post=args.post,
            console=console, title=f"WEEK {week:02d} REPORT", scenario=scen,
            # The exchange's calendar engine fires the week's own events, with
            # ramps and dividends — exactly as it will in class.
            fire_shocks=fire,
            lineup=getattr(args, "lineup_spec", None),
            venues=args.venues, split_brain=args.split_brain,
            tick_halts=args.tick_halts, capture=args.capture,
        )
        scen.restore()


async def run_scenario(args: argparse.Namespace, console: Console) -> None:
    """Run ONE scenario file (e.g. teacher/season/global/week_c1.json).

    `make sim SCENARIO=...`. The exchange's own calendar fires the events;
    afterwards a multi-asset summary lists every ROLL / EXPIRY / LISTING
    and the fills per commodity contract. Network-free like every sim run.
    """
    from exchange.scenario import load_scenario, scenario_shocks

    scen = load_scenario(args.scenario)
    scen.apply()
    shocks = scenario_shocks(scen, args.ticks)
    # M20: a private-capital week that also runs hedge funds (week_p1) keeps
    # the default lineup — the steady/punter field and its acceptance checks
    # are week_h1's (§18.12); here the non-PC desks are hedge funds.
    # M19: likewise a bank week (week_b1): its hedge funds are PB clients.
    pc_week = scen.flag("private_capital_enabled") or scen.flag("banks_enabled")
    # M27: a liability-driven week (week_a1) has its own field; its hedge
    # funds and its funding block are furniture, not week_h1 / week_f1.
    ext_week = scen.flag("extended_firms_enabled") and scen.flag("firms_enabled")
    if scen.flag("extended_firms_enabled") and not pc_week \
            and getattr(args, "lineup_spec", None) is None:
        # M27 §27.14: insurers, pensions, a fund of funds and pods.
        from sim.extended_firm_bots import EXTENDED_FIRMS_POPULATION
        args.lineup_spec = list(EXTENDED_FIRMS_POPULATION)
    if scen.flag("hedge_funds_enabled") and not pc_week \
            and getattr(args, "lineup_spec", None) is None:
        # M18 §18.12: a steady fund and a punter fund (sim/bots.py).
        from sim.bots import HEDGE_FUND_POPULATION
        args.lineup_spec = list(HEDGE_FUND_POPULATION)
    console.print()
    console.rule(f"[bold cyan]SCENARIO week {scen.week} — {scen.label}[/bold cyan]")
    console.print(f"  [dim]{scen.flag_summary()}[/dim]")
    log: dict = {}
    try:
        await run_once(
            ticks=args.ticks, shocks=shocks, symbols=args.symbols,
            seed=args.seed, insider=not args.no_insider, lead=args.lead,
            post=args.post, console=console,
            title=f"SCENARIO {os.path.basename(args.scenario)}",
            scenario=scen, fire_shocks=False,
            lineup=getattr(args, "lineup_spec", None), venues=args.venues,
            split_brain=args.split_brain, tick_halts=args.tick_halts,
            capture=args.capture, event_log=log,
        )
    finally:
        scen.restore()
    print_multi_asset_summary(log, console)
    if scen.flags.get("story_narration") is True:
        # World stories (teacher/season/world/): the per-milestone acceptance
        # blocks belong to their own week files' timelines, so a story run
        # prints its narration instead; scripts/story_debrief.py checks it.
        print_story_summary(log, scen, console)
        return
    if scen.flag("rates_enabled"):
        print_rates_summary(log, console)                   # M10
    print_fx_summary(log, console)
    print_options_summary(log, console)
    if scen.flag("securitized_enabled"):
        print_securitized_summary(log, console)            # M13
    if scen.flag("regions_enabled"):
        print_regions_summary(log, console,                # M14
                              checks=not log.get("world"))
    if log.get("world"):
        print_world_summary(log, console)                  # M16
    if scen.flag("firms_enabled"):
        print_firms_summary(log, console)                  # M17
    if scen.flag("hedge_funds_enabled") and not pc_week and not ext_week:
        from sim import hedge_fund_report                  # M18
        hedge_fund_report.print_summary(log, console)
    if ext_week:
        from sim import extended_firms_report              # M27
        extended_firms_report.print_summary(log, console)
    if scen.flag("private_capital_enabled"):
        print_pc_summary(log, console)                     # M20
    if scen.flag("credit_derivs_enabled"):
        from sim import credit_report                      # M21
        credit_report.print_summary(log, console)
    if scen.flag("etfs_enabled"):
        from sim import etf_report                         # M22
        etf_report.print_summary(log, console)
    if scen.flag("hybrids_enabled"):
        from sim import hybrids_report                     # M25
        hybrids_report.print_summary(log, console)
    if scen.flag("vol_products_enabled"):
        from sim import vol_report                         # M23
        vol_report.print_summary(log, console)
    if scen.flag("funding_enabled") and not ext_week:
        from sim import funding_report                     # M24
        funding_report.print_summary(log, console)
    if scen.flag("structured_enabled"):
        from sim import structured_report                  # M26
        structured_report.print_summary(log, console)
    if scen.flag("combos_enabled") or scen.flag("early_exercise_enabled"):
        from sim import combos_report                      # M27
        combos_report.print_summary(log, console)
    if scen.flag("banks_enabled"):
        from sim.bank_bots import print_bank_summary
        print_bank_summary(log.get("banks") or {}, console)   # M19


def print_story_summary(log: dict, scen, console: Console) -> None:
    """A world story's acts as narrated during the run (STORY events), and
    the command that checks each act's predicted moves (docs/world/STORIES.md)."""
    console.print()
    console.rule("[bold cyan]STORY[/bold cyan]")
    told = [(t, d) for t, e, d in log.get("events", []) if e == "STORY"]
    for t, d in told:
        console.print(f"  t{t:>5}  Act {d.get('act')} — {d.get('title')}")
    console.print(f"  {len(told)} act(s) narrated · predicted vs actual, over seeds: "
                  f"PYTHONPATH=. python scripts/story_debrief.py --scenario "
                  f"{scen.source} --seeds 1,2,3")


# ---------------------------------------------------------------------------
# M17 firms (docs/MULTI_ASSET_IMPLEMENTATION.md §17.11, §17.14)
# ---------------------------------------------------------------------------

def _tap_firms(arena: HeadlessArena, out: dict) -> None:
    """Sample every firm's aggregates each tick (peak usage vs the limits)
    and time FirmEngine.on_tick's share of the tick loop."""
    srv = arena.server
    peaks: dict[str, dict[str, float]] = {}
    out["firm_peaks"] = peaks
    original = srv.firms.on_tick

    async def tapped(_orig=original, _srv=srv):
        await _orig()
        for fid, agg in _srv.firms._agg.items():
            pk = peaks.setdefault(fid, {"gross": 0.0, "dv01": 0.0, "vega": 0.0})
            for k in pk:
                pk[k] = max(pk[k], abs(agg.get(k, 0.0)))

    srv.firms.on_tick = tapped


def firms_evidence(arena: HeadlessArena, log: dict) -> dict:
    """The FIRMS block and the §17.14 acceptance inputs."""
    from exchange.scoring import score_firm
    srv = arena.server
    eng = srv.firms
    block = eng.season_block()
    rejects: dict[str, int] = {}
    seat_rejects: dict[str, dict[str, int]] = {}
    for b in arena.bots:
        n = sum(c.errors.get("FIRM_LIMIT", 0) for c in b.clients.values())
        if n:
            rejects[b.team_id] = n
            seat_rejects[b.team_id] = {
                code: sum(c.errors.get(code, 0) for c in b.clients.values())
                for c0 in b.clients.values() for code in c0.errors
                if code in ("POSITION_LIMIT", "DV01_LIMIT", "LEVERAGE_LIMIT")}
    recomputed = {}
    from exchange.scoring import scoring_history
    for fid, hist in eng.history.items():
        f = eng.firms.get(fid)
        m = score_firm(scoring_history(hist, f.state if f else {}),
                       int((f.state if f else {}).get("breach_snapshots", 0)))
        recomputed[fid] = round(m["risk_adjusted"], 6)
    closes = [e for e in arena.firm_events if e[2] == "PERIOD_CLOSE"]
    breaches = [e for e in arena.firm_events if e[2] == "LIMIT_BREACH"]
    return {"block": block, "firm_limit_rejects": rejects,
            "seat_rejects": seat_rejects, "recomputed_ra": recomputed,
            "period_closes": len(closes), "limit_breaches": len(breaches),
            "limits": dict(eng.limits), "peaks": log.get("firm_peaks") or {},
            "firms": {fid: {"seats": list(f.seats), "status": f.status}
                      for fid, f in eng.firms.items()},
            "expect_types": sorted({str(e.get("type")) for e in
                                    (eng.cfg.get("incorporate") or [])}) or ["prop"],
            "perf": dict(eng.perf)}


def print_firms_summary(log: dict, console: Console) -> dict:
    """The FIRMS table plus the §17.14 PASS/FAIL lines."""
    from sim.report import render_firms
    ev = log.get("firms") or {}
    block = ev.get("block") or {}
    console.print()
    console.rule("[bold cyan]FIRMS[/bold cyan]")
    render_firms(block, console, peaks=ev.get("peaks") or {},
                 limits=ev.get("limits") or {},
                 rejects=ev.get("firm_limit_rejects") or {},
                 firms=ev.get("firms") or {})
    rows = {r["firm_id"]: r for r in block.get("standings") or []}
    every = bool(rows) and all(len(f["seats"]) >= 1 for f in (ev.get("firms") or {}).values())
    match = bool(rows) and all(abs(rows[fid]["risk_adjusted"] - ra) < 1e-6
                               for fid, ra in (ev.get("recomputed_ra") or {}).items())
    n_rej = sum((ev.get("firm_limit_rejects") or {}).values())
    perf = ev.get("perf") or {}
    ms = (perf.get("on_tick_s", 0.0) * 1000.0 / max(1, perf.get("ticks", 0)))
    console.print(f"  period closes {ev.get('period_closes', 0)} · LIMIT_BREACH "
                  f"{ev.get('limit_breaches', 0)} · FIRM_LIMIT rejections {n_rej} "
                  f"· FirmEngine.on_tick {ms:.3f} ms/tick (max "
                  f"{perf.get('max_ms', 0.0):.2f} ms)")
    want = ev.get("expect_types") or ["prop"]
    checks = [
        (f"every sim team incorporated as {'/'.join(want)}", every and all(
            r["type"] in want for r in rows.values())),
        ("≥ 1 FIRM_LIMIT on a seat whose own limits passed", n_rej >= 1),
        ("FIRMS table = score_firm recomputed from the history", match),
    ]
    if want != ["prop"]:
        checks.pop(1)          # the aggregate-limit lesson is week_i1's (M17)
    if "banks" in log:
        # M19 week: firm types and limits are the bank week's (its own lines
        # follow in the BANKS section); keep only the scoring identity here.
        checks = [("every sim team incorporated", every),
                  ("FIRMS table = score_firm recomputed from the history", match)]
    for name, ok in checks:
        console.print(f"  [{'green' if ok else 'red'}]{'PASS' if ok else 'FAIL'}"
                      f"[/] {name}")
    return {"checks": checks, **ev}


# ---------------------------------------------------------------------------
# M20 private capital (docs/MULTI_ASSET_IMPLEMENTATION.md §20.14)
# ---------------------------------------------------------------------------

def _tap_pc(arena: HeadlessArena, out: dict) -> None:
    """Per tick: each PC fund's reported / model stakes, the LP_ mark and the
    PRIV_ACME multiple (the appraisal-lag evidence)."""
    srv = arena.server
    path: dict[str, list] = {}
    out["pc_path"] = path
    original = srv.firms.on_tick

    async def tapped(_orig=original, _srv=srv):
        await _orig()
        ext = _srv.firms.ext.get("private_capital")
        if ext is None or not ext.active or not _srv.session_open:
            return
        rel = _srv.tick - _srv.session_open_tick
        acme = ext.companies.get("PRIV_ACME")
        mult = acme.multiple(_srv.registry.prices) if acme is not None else 0.0
        for f in ext.pc_firms():
            parts = ext.type.nav_parts(f, _srv.firms.context(f))
            st = f.state.get("pc") or {}
            path.setdefault(f.id, []).append(
                (rel, parts["stakes_reported"], parts["stakes_model"],
                 float(_srv.ref_prices.get(st.get("lp_symbol"), 0.0)), mult))

    srv.firms.on_tick = tapped


def pc_evidence(arena: HeadlessArena, log: dict) -> dict:
    """The §20.14 acceptance inputs, read off the venue and the tapes."""
    from exchange.firm_types.waterfall import WaterfallState, waterfall
    from exchange.scoring import score_firm, scoring_history
    srv = arena.server
    ext = srv.firms.ext["private_capital"]
    open_t = srv.session_open_tick
    out: dict = {"funds": {}, "lp_fills": [], "lockups": list(ext.lockups)}
    lp_syms = {}
    for f in srv.firms.firms.values():
        if f.type != "private_capital":
            continue
        st = f.state.get("pc") or {}
        lp_syms[st.get("lp_symbol")] = f.id
        evs = [e for e in arena.firm_events if e[1] == f.id]
        # Replay every distribution through the waterfall from the calls.
        calls = [tuple(c) for c in (st.get("waterfall") or {}).get("calls") or []]
        replay_ok = True
        wf = WaterfallState()
        for row in st.get("ledger") or []:
            wf.calls = [c for c in calls if c[1] <= row["t"] + 1e-9]
            a, b, wf, _t = waterfall(row["amount"], wf, ext.type.terms(f), row["t"])
            replay_ok &= abs(a - row["to_lp"]) < 0.02 and abs(b - row["to_gp"]) < 0.02
        hist = srv.firms.history.get(f.id) or []
        out["funds"][f.id] = {
            "lp_symbol": st.get("lp_symbol"),
            "j_curve": list(st.get("j_curve") or []),
            "metrics": dict(st.get("metrics") or {}),
            "exits": list(st.get("exits") or []),
            "ledger": list(st.get("ledger") or []),
            "waterfall_replay_ok": bool(replay_ok),
            "nav_marks": [(t, d) for t, _f, e, d in evs if e == "NAV_MARK"
                          and "companies" in d],
            "sold_after": [(t - open_t, d) for t, _f, e, d in evs
                           if e == "EXIT" and d.get("stage") == "sold"],
            "score_desmoothed": round(score_firm(scoring_history(
                hist, f.state), 0)["risk_adjusted"], 6) if hist else None,
            "score_reported": round(score_firm(hist, 0)["risk_adjusted"], 6)
            if hist else None,
            "path": (log.get("pc_path") or {}).get(f.id) or [],
            "listed": dict(st.get("listed") or {}),
        }
    for _v, tick, sym, price, qty, buyer, seller, _agg in log.get("fills") or []:
        if sym in lp_syms:
            out["lp_fills"].append((tick - open_t, sym, price, qty, buyer, seller))
    out["ipo"] = {sym: {"state": d.state, "offer": d.offer_price,
                        "allocations": dict(d.allocations),
                        "anchors": {b: list(a) for b, a in d.anchors.items()},
                        "anchor_subs": dict(d.anchor_subs),
                        "selling_holder": d.selling_holder,
                        "secondary": d.secondary_shares}
                  for sym, d in srv.ipos.items() if d.selling_holder}
    out["session_events"] = [(t, e, d) for t, e, d in log.get("events") or []
                             if e in ("PRIVATE_DEAL", "LP_PANIC", "LOCKUP_EXPIRY",
                                      "IPO_PRICED", "IPO_LISTED", "IPO_ANNOUNCE")]
    out["standings"] = [r for r in ((log.get("firms") or {}).get("block") or {})
                        .get("standings") or [] if r.get("type") == "private_capital"]
    out["driver_errors"] = [e for e in arena.firm_events if e[2] == "DRIVER_ERROR"]
    out["open_tick"] = open_t
    return out


def pc_checks(ev: dict) -> list[tuple[str, bool]]:
    """§20.14 acceptance, from pc_evidence()."""
    funds = ev.get("funds") or {}
    open_t = int(ev.get("open_tick") or 0)
    checks: list[tuple[str, bool]] = []
    # 1. J-curve: negative through the first three closes, turning after the exit.
    jok = len(funds) >= 2
    for f in funds.values():
        cum = [cf for _p, cf, _n in f["j_curve"]]
        jok &= len(cum) >= 4 and all(c < 0 for c in cum[:3]) and cum[-1] > min(cum[:3])
    checks.append(("both PC funds show a J-curve (negative through 3 closes, "
                   "turning after the exit)", jok))
    # 2. risk_off: the model moves at t900; the reported mark only at the
    #    next close, by α of the gap.
    lag_ok = bool(funds)
    for f in funds.values():
        path = f["path"]
        pre = [p for p in path if 880 <= p[0] < 900]
        post = [p for p in path if 900 <= p[0] < 958]
        if not pre or not post:
            lag_ok = False
            continue
        lag_ok &= min(p[4] for p in post) < pre[-1][4] * 0.99      # multiple fell
        lag_ok &= max(abs(p[1] - pre[-1][1]) for p in post) < 1e-6  # mark stale
        marks = [d for tk, d in f["nav_marks"] if tk - open_t >= 958]
        if not marks:
            lag_ok = False
            continue
        for _name, row in marks[0]["companies"].items():
            gap = row["previous"] - row["model"]
            moved = row["previous"] - row["mark"]
            lag_ok &= abs(gap) < 1e-6 or abs(moved / gap - 0.30) < 1e-3
    checks.append(("risk_off reaches the model value at t900, the reported NAV only "
                   "at the next close and by 30% of the gap", lag_ok))
    # 3. The IPO: anchors first and locked, retained stake locked, expiry → selling.
    ipo = next(iter((ev.get("ipo") or {}).values()), None)
    ipo_ok = (ipo is not None and ipo["state"] == "listed" and bool(ipo["anchor_subs"])
              and all(ipo["allocations"].get(b, 0) == q
                      for b, q in ipo["anchor_subs"].items()))
    locks = ev.get("lockups") or []
    ipo_ok &= any(lk.get("anchor") for lk in locks) and any(lk.get("firm") for lk in locks)
    expiry = [tk for tk, e, _d in ev.get("session_events") or [] if e == "LOCKUP_EXPIRY"]
    sold = [tk for f in funds.values() for tk, _d in f["sold_after"]]
    ipo_ok &= bool(expiry) and any(tk >= expiry[0] for tk in sold)
    checks.append(("PRIV_ACME IPO: anchors first and locked, retained stake locked, "
                   "LOCKUP_EXPIRY followed by fund selling", ipo_ok))
    # 4. Distributions = the waterfall replayed from the calls.
    checks.append(("every distribution matches the waterfall recomputed from the tape",
                   bool(funds) and all(f["waterfall_replay_ok"] and f["ledger"]
                                       for f in funds.values())))
    # 5. LP units at a discount to NAV under lp_panic.
    navs = {f["lp_symbol"]: {p[0]: p[3] for p in f["path"]} for f in funds.values()}
    disc = []
    for tick, sym, price, _q, _b, _s in ev.get("lp_fills") or []:
        if tick < 1200:
            continue
        nav = navs.get(sym, {}).get(tick) or navs.get(sym, {}).get(tick - 1)
        if nav:
            disc.append(price / nav - 1.0)
    mean = sum(disc) / len(disc) if disc else 0.0
    checks.append((f"LP_ units trade at a discount to NAV under lp_panic "
                   f"({len(disc)} fill(s), mean {mean:+.1%})",
                   bool(disc) and all(d < 0 for d in disc)))
    # 6. Standings on the desmoothed path.
    rows = [r for r in ev.get("standings") or [] if r["firm_id"] in funds]
    checks.append(("FIRMS standings rank PC funds on the desmoothed path",
                   bool(rows) and all(abs(r["risk_adjusted"]
                                          - funds[r["firm_id"]]["score_desmoothed"]) < 1e-6
                                      for r in rows)))
    return checks


def print_pc_summary(log: dict, console: Console) -> list[tuple[str, bool]]:
    """The PRIVATE CAPITAL block and the §20.14 PASS/FAIL lines."""
    ev = log.get("pc") or {}
    funds = ev.get("funds") or {}
    console.print()
    console.rule("[bold cyan]PRIVATE CAPITAL[/bold cyan]")
    t = Table(header_style="bold")
    for c in ("fund", "J-curve (period: cum net CF)", "DPI", "TVPI", "IRR",
              "exits", "distributed LP / GP", "risk-adj desmoothed / reported"):
        t.add_column(c)
    for fid, f in funds.items():
        jc = " ".join(f"{p}:{cf / 1e6:+.2f}M" for p, cf, _n in f["j_curve"])
        m = f["metrics"]
        t.add_row(fid, jc, f"{m.get('dpi', 0):.2f}", f"{m.get('tvpi', 0):.2f}",
                  f"{m['irr']:.1%}" if m.get("irr") is not None else "—",
                  str(len(f["exits"])),
                  f"${sum(r['to_lp'] for r in f['ledger']):,.0f} / "
                  f"${sum(r['to_gp'] for r in f['ledger']):,.0f}",
                  f"{f['score_desmoothed']} / {f['score_reported']}")
    console.print(t)
    for tick, e, d in ev.get("session_events") or []:
        console.print(f"  t{tick:>5}  {e:<14} "
                      f"{d.get('symbol') or d.get('company') or ''} {d.get('mult', '')}")
    if ev.get("driver_errors"):
        console.print(f"  [red]GP driver errors: {ev['driver_errors'][:3]}[/red]")
    checks = pc_checks(ev)
    for name, ok in checks:
        console.print(f"  [{'green' if ok else 'red'}]{'PASS' if ok else 'FAIL'}[/] {name}")
    return checks


MULTI_ASSET_EVENTS = ("ROLL", "EXPIRY", "LISTING", "DELISTED")


def print_multi_asset_summary(log: dict, console: Console) -> dict:
    """Print (and return) the ROLL / EXPIRY / LISTING log and commodity fills."""
    events = [e for e in log.get("events", []) if e[1] in MULTI_ASSET_EVENTS
              or (e[1] == "CALENDAR_EVENT"
                  and e[2].get("kind") in ("opec", "inventory_print",
                                           "cold_snap", "carry_shift"))]
    counts = {name: sum(1 for e in events if e[1] == name)
              for name in MULTI_ASSET_EVENTS}
    relistings = sum(1 for e in events if e[1] == "LISTING"
                     and e[2].get("source") == "roll")
    fills: dict[str, int] = {}
    for f in log.get("fills", []):
        sym = f[2]
        if sym[:2] in ("CL", "GC", "NG") and sym[-1] in "12":
            fills[sym] = fills.get(sym, 0) + 1
    console.print()
    console.rule("[bold]MULTI-ASSET EVENTS[/bold]")
    for tick, name, data in events:
        what = data.get("symbol") or ", ".join(data.get("symbols") or []) \
            or data.get("kind", "")
        extra = ""
        if name == "LISTING" and data.get("renamed"):
            extra = f"  renamed {data['renamed']}  moved {data.get('positions_moved')}"
        elif name == "EXPIRY":
            extra = (f"  settled at {data.get('settlement_price')}  "
                     f"closed {data.get('positions_closed')}")
        elif name == "CALENDAR_EVENT":
            name = data.get("kind", name)
            extra = (f"  {data.get('pct', data.get('carry_after'))}")
        console.print(f"  t{tick:>5}  {name:<16} {what}{extra}")
    console.print(f"  ROLL {counts['ROLL']} · EXPIRY {counts['EXPIRY']} · "
                  f"LISTING {counts['LISTING']} (re-listings by roll: {relistings})")
    console.print(f"  commodity fills: "
                  f"{', '.join(f'{s} {n}' for s, n in sorted(fills.items())) or 'none'}")
    return {"counts": counts, "relistings": relistings, "fills": fills}




# ---------------------------------------------------------------------------
# Rates summary (M10 §10.13): curve events, yields around them, coupons, DV01
# ---------------------------------------------------------------------------

RATES_EVENT_KINDS = ("fed_decision", "cpi_print", "treasury_auction",
                     "downgrade", "upgrade", "default", "credit_cycle")


def _tap_rates(arena: HeadlessArena, out: dict) -> None:
    """Sample venue 1's rates analytics after every tick (unchanged run):
    out["yields"][session_tick] = {symbol: yield (bonds) / mark (ZN)} and
    out["z10"][session_tick] = the 10Y zero."""
    srv = arena.server
    original = srv.advance_tick
    yields: dict[int, dict] = out.setdefault("yields", {})
    z10: dict[int, float] = out.setdefault("z10", {})

    async def tapped(_orig=original, _srv=srv):
        await _orig()
        ms = getattr(_srv, "market_state", None)
        if ms is None or not ms.active or not _srv.session_open:
            return
        t = _srv.tick - _srv.session_open_tick
        row = {}
        for sym, m in ms.marks.items():
            if sym not in _srv.books or _srv.specs[sym].asset_class in (
                    "cds", "cds_index", "convertible", "preferred"):
                continue                     # (M21 CDS / M25 hybrids: own blocks)
            row[sym] = m.get("yield") if "yield" in m else _srv.ref_prices.get(sym)
        yields[t] = row
        z10[t] = ms.curve("USD").zero(10.0)

    srv.advance_tick = tapped


def print_rates_summary(log: dict, console: Console) -> dict:
    """Print (and return) the rates evidence: every curve/credit event, the
    move of every bond's yield (and ZN's price) across it, coupons, the
    maturities, and the DV01_LIMIT rejections per bot."""
    events = log.get("events", [])
    yields = log.get("yields", {})
    z10 = log.get("z10", {})
    console.print()
    console.rule("[bold]RATES[/bold]")
    fired = [(t, d) for t, name, d in events
             if (name == "CALENDAR_EVENT" and d.get("kind") in RATES_EVENT_KINDS)
             or name == "RATE_DECISION"]
    ticks = sorted(yields)

    def at(t):
        cands = [x for x in ticks if x <= t]
        return yields.get(cands[-1]) if cands else None

    moves = []
    for t, d in fired:
        kind = d.get("kind")
        span = int(d.get("ramp_ticks") or 20)
        before, after = at(t - 1), at(t + span + 2)
        line = f"  t{t:>5}  {kind:<17}"
        if kind in ("fed_decision", "cpi_print"):
            line += f" bp {d.get('bp'):+.2f}"
        elif kind == "treasury_auction":
            line += f" {d.get('tenor')} {d.get('bp'):+.1f}bp for {d.get('duration_ticks')} ticks"
        elif kind in ("downgrade", "upgrade"):
            line += f" {d.get('symbol')} {d.get('rating_before')}→{d.get('rating_after')}"
        console.print(line)
        if before and after:
            dy = {s: (after[s] - before[s]) * (1e4 if s != "ZN" else 1.0)
                  for s in before if s in after and before[s] is not None
                  and after[s] is not None}
            z0, z1 = z10.get(max(x for x in ticks if x <= t - 1), 0.0), \
                z10.get(max(x for x in ticks if x <= t + span + 2), 0.0)
            moves.append({"tick": t, "kind": kind, "d_yield_bp": dy,
                          "d_z10_bp": (z1 - z0) * 1e4, "event": d})
            console.print("           Δ " + "  ".join(
                f"{s} {v:+.1f}{'' if s != 'ZN' else 'pt'}"
                for s, v in sorted(dy.items())) + f"   (10Y zero {(z1 - z0) * 1e4:+.1f}bp)")
    auction = next((t for t, d in fired if d.get("kind") == "treasury_auction"), None)
    if auction is not None:
        d = next(d for t, d in fired if t == auction)
        end = auction + int(d.get("duration_ticks", 120)) + 5
        peak = max((z10[x] for x in ticks if auction <= x <= end), default=0.0)
        z_before = z10.get(max(x for x in ticks if x <= auction - 1), 0.0)
        z_after = z10.get(max((x for x in ticks if x <= end), default=auction), 0.0)
        console.print(f"  auction: 10Y zero {z_before * 100:.3f}% → peak "
                      f"{peak * 100:.3f}% → {z_after * 100:.3f}% after "
                      f"{d.get('duration_ticks')} ticks (noise included)")
    coupons = [(t, d) for t, name, d in events if name == "COUPON"]
    for t, d in coupons:
        console.print(f"  t{t:>5}  COUPON            {d.get('symbol')} day "
                      f"{d.get('day')} ${d.get('per_bond')}/bond → "
                      f"{len(d.get('paid') or {})} holder(s)")
    expiries = [(t, d) for t, name, d in events if name == "EXPIRY"]
    for t, d in expiries:
        console.print(f"  t{t:>5}  EXPIRY            {d.get('symbol')} at "
                      f"{d.get('settlement_price')}")
    rejects = {b: e.get("DV01_LIMIT", 0) for b, e in
               (log.get("errors") or {}).items() if e.get("DV01_LIMIT")}
    curve_updates = sum(1 for _, name, _ in events if name == "CURVE_UPDATE")
    fills: dict[str, int] = {}
    for f in log.get("fills", []):
        if (f[2].startswith(("UST", "CORP_")) or f[2] == "ZN") \
                and not f[2].endswith("_ETF"):                   # M22 ETFs
            fills[f[2]] = fills.get(f[2], 0) + 1
    console.print(f"  CURVE_UPDATE {curve_updates} · COUPON {len(coupons)} · "
                  f"DV01_LIMIT rejections {rejects or 'none'}")
    console.print(f"  rates fills: "
                  f"{', '.join(f'{s} {n}' for s, n in sorted(fills.items())) or 'none'}")
    return {"moves": moves, "coupons": coupons, "rejects": rejects,
            "curve_updates": curve_updates, "fills": fills}


# ---------------------------------------------------------------------------
# Securitized (M13 §13.8): CPR/WAL across the rally, losses in order, the
# new issue, the hedged vs unhedged MBS holder
# ---------------------------------------------------------------------------

def _tap_securitized(arena: HeadlessArena, out: dict) -> None:
    """Per session tick on venue 1 (unchanged run): every pool's
    {cpr, wal, eff_duration, price, factor}, every tranche's {price, factor},
    and the net worth / DV01 of the MBS holders."""
    import exchange.instruments as instruments
    from plugins.instruments.securitized import handles
    srv = arena.server
    original = srv.advance_tick
    marks: dict[int, dict] = out.setdefault("sec_marks", {})
    holders: dict[int, dict] = out.setdefault("sec_holders", {})

    async def tapped(_orig=original, _srv=srv):
        await _orig()
        if not _srv.session_open:
            return
        t = _srv.tick - _srv.session_open_tick
        ms = _srv.market_state
        row = {}
        for sym in _srv.books:
            if handles(_srv.specs[sym]):
                m = ms.marks.get(sym) or {}
                row[sym] = {k: m.get(k) for k in ("cpr", "wal", "eff_duration",
                                                  "price", "factor")}
        marks[t] = row
        h = {}
        for team in ("mbs_hedged", "mbs_unhedged"):
            p = _srv.portfolios.get(team)
            if p is not None:
                h[team] = (p.net_worth(_srv.ref_prices, specs=_srv.specs),
                           instruments.portfolio_dv01(p, _srv.specs))
        holders[t] = h

    srv.advance_tick = tapped


def securitized_evidence(log: dict) -> dict:
    """The §13.8 checks as data (see print_securitized_summary)."""
    events = log.get("events", [])
    marks = log.get("sec_marks") or {}
    ticks = sorted(marks)
    out: dict = {"rally": [], "waterfalls": [], "checks": {}}

    def at(t):
        cands = [x for x in ticks if x <= t]
        return marks.get(cands[-1]) if cands else None

    rally = next(((t, d) for t, name, d in events if name == "RATE_DECISION"
                  and d.get("kind") == "rate_rally"), None)
    if rally:
        t0, d = rally
        before, after = at(t0 - 1) or {}, at(t0 + int(d.get("ramp_ticks", 20)) + 2) or {}
        ok = True
        pools = [s for s in before if s.startswith("MBS")]
        for sym in pools:
            b, a = before[sym], after.get(sym) or {}
            row = {"symbol": sym, "cpr": (b["cpr"], a.get("cpr")),
                   "wal": (b["wal"], a.get("wal")),
                   "price": (b["price"], a.get("price"))}
            out["rally"].append(row)
            ok = ok and a.get("cpr", 0) > b["cpr"] and a.get("wal", 1e9) < b["wal"]
        out["checks"]["rally_cpr_up_wal_down"] = bool(pools) and ok
    cycle = next((t for t, name, d in events if name == "CALENDAR_EVENT"
                  and d.get("kind") == "credit_cycle"), None)
    cum: dict[str, float] = {}
    order_ok = True
    cum_at_cycle: dict[str, float] = {}
    for t, name, d in events:
        if name != "WATERFALL":
            continue
        tr = list(d.get("writeoffs") or {})
        for k, v in (d.get("writeoffs") or {}).items():
            cum[k] = cum.get(k, 0.0) + float(v)
        bal = d.get("balances") or {}
        # losses in order: a senior tranche is written off only once every
        # tranche junior to it is gone.
        for i, k in enumerate(tr):
            if (d["writeoffs"].get(k) or 0) > 0:
                order_ok = order_ok and all(bal.get(j, 0.0) <= 1e-6 for j in tr[i + 1:])
        if cycle is not None and t <= cycle:
            cum_at_cycle = dict(cum)
        out["waterfalls"].append({"tick": t, "period": d.get("period"),
                                  "defaults": d.get("defaults_count"),
                                  "loss": d.get("loss"),
                                  "mult": d.get("default_multiplier"),
                                  "cum": dict(cum),
                                  "factors": d.get("factors"),
                                  "trigger": d.get("trigger_active")})
    if out["waterfalls"]:
        names = list((out["waterfalls"][-1]["factors"] or {}))
        a, e = (names[0], names[-1]) if names else ("", "")
        after_cycle = {k: cum.get(k, 0.0) - cum_at_cycle.get(k, 0.0) for k in cum}
        out["checks"]["losses_in_order"] = order_ok
        out["checks"]["cycle_erodes_E_first_A_untouched"] = (
            after_cycle.get(e, 0.0) > 0 and cum.get(a, 0.0) == 0.0)
        out["after_cycle"] = after_cycle
        out["cum_writeoffs"] = cum
    issues = log.get("new_issues") or {}
    out["new_issue"] = issues
    out["checks"]["new_issue_allocated"] = bool(issues) and all(
        d["state"] == "listed" and d["allocations"] for d in issues.values())
    # Hedged vs unhedged MBS holder, from the moment both are fully built.
    hold = log.get("sec_holders") or {}
    ht = sorted(t for t in hold if len(hold[t]) == 2)
    if ht:
        start = next((t for t in ht if t >= 200), ht[0])
        series = {k: [hold[t][k][0] for t in ht if t >= start]
                  for k in ("mbs_hedged", "mbs_unhedged")}
        stats = {}
        for k, xs in series.items():
            peak, dd = xs[0], 0.0
            for x in xs:
                peak = max(peak, x)
                dd = max(dd, peak - x)
            steps = [b - a for a, b in zip(xs, xs[1:])]
            mean = sum(steps) / len(steps) if steps else 0.0
            sd = (sum((x - mean) ** 2 for x in steps) / max(1, len(steps))) ** 0.5
            dv = [abs(hold[t][k][1]) for t in ht if t >= start]
            stats[k] = {"pnl": xs[-1] - xs[0], "max_drawdown": dd, "tick_sd": sd,
                        "mean_abs_dv01": sum(dv) / len(dv)}
        ev_pnl = {}
        for t, name, d in events:
            if name == "RATE_DECISION" or (name == "CALENDAR_EVENT"
                                           and d.get("kind") == "credit_cycle"):
                span = int(d.get("ramp_ticks") or 20) + 5
                b = max((x for x in ht if x <= t - 1), default=None)
                a = max((x for x in ht if x <= t + span), default=None)
                if b is not None and a is not None:
                    ev_pnl[f"{d.get('kind')}@t{t}"] = {
                        k: hold[a][k][0] - hold[b][k][0] for k in hold[a]}
        out["holders"] = stats
        out["holders_events"] = ev_pnl
        h, u = stats["mbs_hedged"], stats["mbs_unhedged"]
        out["checks"]["hedged_loses_less"] = (h["max_drawdown"] < u["max_drawdown"]
                                              and h["tick_sd"] < u["tick_sd"])
    tick_ms = log.get("tick_ms") or []
    out["tick_ms_p99"] = _pct(tick_ms, 0.99)
    out["tick_ms_p50"] = _pct(tick_ms, 0.5)
    return out


def print_securitized_summary(log: dict, console: Console) -> dict:
    """Print (and return) the §13.8 evidence with a PASS/FAIL per check."""
    ev = securitized_evidence(log)
    events = log.get("events", [])
    console.print()
    console.rule("[bold]SECURITIZED (M13)[/bold]")
    for row in ev["rally"]:
        c, w, p = row["cpr"], row["wal"], row["price"]
        console.print(f"  rate_rally {row['symbol']:<11} CPR {c[0] * 100:.3f}% → "
                      f"{(c[1] or 0) * 100:.3f}%   WAL {w[0]:.2f}y → {(w[1] or 0):.2f}y"
                      f"   price {p[0]:.3f} → {(p[1] or 0):.3f}")
    for t, name, d in events:
        if name == "CALENDAR_EVENT" and d.get("kind") in ("servicer_report", "factor_shock"):
            console.print(f"  t{t:>5}  {d['kind']:<16} {d.get('symbol')}  "
                          + "  ".join(f"{k}={v}" for k, v in d.items()
                                      if k.startswith("projected_") or k == "cpr_mult"))
    for w in ev["waterfalls"]:
        console.print(f"  t{w['tick']:>5}  WATERFALL p{w['period']}  defaults "
                      f"{w['defaults']:.0f} (×{w['mult']:.1f})  loss ${w['loss']:,.0f}  "
                      "cum writeoffs " + "  ".join(f"{k} ${v:,.0f}" for k, v in w["cum"].items())
                      + ("  OC TRIGGER" if w["trigger"] else ""))
    if "after_cycle" in ev:
        console.print("  writeoffs after credit_cycle: " + "  ".join(
            f"{k} ${v:,.0f}" for k, v in ev["after_cycle"].items()))
    for sym, d in (ev.get("new_issue") or {}).items():
        alloc = d["allocations"]
        console.print(f"  new issue {sym:<8} {d['state']:<7} offer {d['offer']} in "
                      f"{d['range']}  {sum(alloc.values()):,}/{d['shares']:,} units placed  "
                      f"subscribed {sum(d['subscribed'].values()):,}  alloc {alloc}")
    for k, st in (ev.get("holders") or {}).items():
        console.print(f"  {k:<13} P&L ${st['pnl']:+,.0f}  max drawdown "
                      f"${st['max_drawdown']:,.0f}  tick P&L sd ${st['tick_sd']:,.1f}  "
                      f"mean |DV01| ${st['mean_abs_dv01']:,.1f}/bp")
    for k, d in (ev.get("holders_events") or {}).items():
        console.print(f"    {k:<22} " + "  ".join(f"{t} ${v:+,.0f}" for t, v in d.items()))
    counts = {n: sum(1 for e in events if e[1] == n)
              for n in ("WATERFALL", "FACTOR_UPDATE", "COUPON")}
    console.print(f"  WATERFALL {counts['WATERFALL']} · FACTOR_UPDATE "
                  f"{counts['FACTOR_UPDATE']} · COUPON {counts['COUPON']} · tick loop "
                  f"p50 {ev['tick_ms_p50']:.3f} ms p99 {ev['tick_ms_p99']:.3f} ms")
    for k, ok in ev["checks"].items():
        console.print(f"  acceptance {k}: " + ("[green]PASS[/green]" if ok
                                               else "[red]FAIL[/red]"))
    return ev


# ---------------------------------------------------------------------------
# World market (M14 §14.6): the gap at the US open, the ADR arb's P&L by
# window, per-region volume, FX flow in the overlap
# ---------------------------------------------------------------------------

def _tap_regions(arena: HeadlessArena, out: dict) -> None:
    """Per step of a regions week: (session tick, the ADR arbitrageur's
    SONY_US position, the SONY_US venue mark) — the ADR book's P&L path."""
    original = arena.step
    path: list = out.setdefault("adr_path", [])

    async def tapped(_orig=original):
        await _orig()
        srv = arena.server
        arb = next((b for b in arena.bots if b.preset == "adr_arb"), None)
        if arb is None or "SONY_US" not in srv.books:
            return
        path.append((srv.tick - srv.session_open_tick,
                     arb.portfolios[arb.venues[0]].positions.get("SONY_US", 0),
                     srv.ref_prices.get("SONY_US", 0.0)))

    arena.step = tapped


def adr_book_pnl(fills: list, path: list, open_tick: int,
                 team: str = "adr_arb", sym: str = "SONY_US") -> list:
    """[(session tick, Δ value of the ADR book)] — value = position × mark
    + the cash its SONY_US fills moved (fees at the maker/taker schedule:
    the aggressor pays, the resting side earns the rebate)."""
    import exchange.config as config
    cash_at: dict[int, float] = {}
    for f in fills:
        _v, tick, s, px, qty, buyer, seller, aggressor = f
        if s != sym or team not in (buyer, seller):
            continue
        side = "buy" if buyer == team else "sell"
        notional = float(px) * int(qty)
        taker = aggressor == side
        fee = notional * (config.TAKER_FEE_RATE if taker else -config.MAKER_REBATE_RATE)
        st = int(tick) - open_tick
        cash_at[st] = cash_at.get(st, 0.0) + (-notional if side == "buy" else notional) - fee
    out, cash, prev = [], 0.0, None
    for st, pos, mark in path:
        cash += cash_at.pop(st, 0.0)
        value = pos * mark + cash
        if prev is not None:
            out.append((st, value - prev))
        prev = value
    return out


def regions_evidence(arena: HeadlessArena, fills: list | None = None,
                     adr_path: list | None = None) -> dict:
    """§14.6 acceptance evidence from a finished regions run (venue 1)."""
    from exchange.regions import overlap_factor, phase_at, ticks_per_day
    srv = arena.server
    reg = srv.regions
    tpd = ticks_per_day()
    offset = (srv.tick - srv.session_open_tick) - arena.ticks_run
    shocks = [ev for ev in srv.calendar.events if ev.kind == "region_shock"]
    out: dict = {"gaps": [], "shocks": [], "by_region": arena.by_region(),
                 "held": dict(arena.region_held)}
    for g in reg.gaps:
        if g["before"] > 0:
            out["gaps"].append({**g, "pct": g["after"] / g["before"] - 1.0})
    for ev in shocks:
        region = ev.extra.get("region")
        st = int(ev.tick)
        row = {"tick": st, "region": region, "pct": ev.resolved_pct,
               "phase_at_fire": phase_at(region, st, holidays=reg.holidays_of(region)),
               "us_phase_at_fire": phase_at("US", st, holidays=reg.holidays_of("US"))}
        # The first US open after the shock and SONY_US's gap there.
        nxt = [g for g in out["gaps"] if g["region"] == "US"
               and g["symbol"] == "SONY_US" and g["session_tick"] > st]
        if nxt:
            row["us_open_tick"] = nxt[0]["session_tick"]
            row["sony_us_gap"] = nxt[0]["pct"]
            others = [g["pct"] for g in out["gaps"] if g["region"] == "US"
                      and g["symbol"] == "SONY_US" and g["session_tick"] != nxt[0]["session_tick"]]
            row["other_sony_us_gaps_abs_mean"] = (
                sum(abs(x) for x in others) / len(others) if others else 0.0)
        out["shocks"].append(row)
    # The ADR book's P&L per tick (its own fills and the SONY_US mark — the
    # bot's granted US shares are not the arb), by window of the day.
    windows = {"overlap": 0.0, "us_after_overlap": 0.0, "us_closed": 0.0}
    deltas = adr_book_pnl(fills or [], adr_path or [], srv.session_open_tick)
    for st, d in deltas:
        ph = phase_at("US", st, holidays=reg.holidays_of("US"))
        if overlap_factor(st % tpd, tpd) > 1.0:
            w = "overlap"
        elif ph in ("open", "preclose"):
            w = "us_after_overlap"
        else:
            w = "us_closed"
        windows[w] += d
    out["arb_pnl"] = windows
    out["arb_total"] = sum(d for _, d in deltas)
    arb = next((b for b in arena.bots if b.preset == "adr_arb"), None)
    out["arb_trades"] = getattr(arb, "trades", 0)
    out["arb_edges_bp"] = list(getattr(arb, "edges_bp", []))
    flow = next((b for b in arena.bots if b.preset == "fx_flow"), None)
    if flow is not None:
        n_overlap = sum(1 for st in range(offset + 1, offset + arena.ticks_run + 1)
                        if overlap_factor(st % tpd, tpd) > 1.0)
        n_other = max(1, arena.ticks_run - n_overlap)
        byf = flow.orders_by_factor
        out["fx_flow"] = {"overlap_per_tick": byf.get(2.0, 0) / max(1, n_overlap),
                          "other_per_tick": byf.get(1.0, 0) / n_other}
    return out


def print_regions_summary(log: dict, console: Console, checks: bool = True) -> dict:
    """Print (and return) the §14.6 evidence with a PASS/FAIL per check
    (`checks` False: a world week — M16 prints its own acceptance)."""
    want_checks = checks
    ev = log.get("regions") or {}
    events = log.get("events", [])
    console.print()
    console.rule("[bold]WORLD MARKET (M14)[/bold]")
    changes = [(t, d) for t, name, d in events
               if name == "REGION_STATUS" and d.get("changed")]
    opens = sum(1 for _, d in changes for v in d["changed"].values()
                if v.get("to") == "open")
    closes = sum(1 for _, d in changes for v in d["changed"].values()
                 if v.get("to") == "closed")
    console.print(f"  regional opens {opens} · closes {closes} · REGION_STATUS "
                  f"{sum(1 for e in events if e[1] == 'REGION_STATUS')}")
    for t, name, d in events:
        if name == "CALENDAR_EVENT" and d.get("kind") == "region_shock":
            console.print(f"  t{t:>5}  region_shock {d.get('region')} ({d.get('phase')}) "
                          f"{d.get('pct', 0) * 100:+.2f}%  ramps {', '.join(d.get('affected') or [])}")
    sony = [g for g in ev.get("gaps", []) if g["symbol"] == "SONY_US"]
    for g in sony:
        console.print(f"  t{g['session_tick']:>5}  US open  SONY_US {g['before']:.4f} → "
                      f"{g['after']:.4f}  gap {g['pct'] * 100:+.2f}%")
    for s in ev.get("shocks", []):
        if "sony_us_gap" in s:
            console.print(f"  region_shock {s['region']} t{s['tick']} {(s['pct'] or 0) * 100:+.2f}% "
                          f"(US {s['us_phase_at_fire']}) → SONY_US gap at the US open "
                          f"t{s['us_open_tick']}: {s['sony_us_gap'] * 100:+.2f}%  "
                          f"(other US opens: mean |gap| {s['other_sony_us_gaps_abs_mean'] * 100:.2f}%)")
    pnl = ev.get("arb_pnl", {})
    console.print("  adr_arb P&L by window: " + "  ".join(
        f"{k} ${v:+,.0f}" for k, v in pnl.items())
        + f"  (total ${ev.get('arb_total', 0):+,.0f}, {ev.get('arb_trades', 0)} IOC trades)")
    flow = ev.get("fx_flow")
    if flow:
        console.print(f"  fx_flow orders per tick: overlap {flow['overlap_per_tick']:.3f}  "
                      f"elsewhere {flow['other_per_tick']:.3f}")
    for region, row in (ev.get("by_region") or {}).items():
        console.print(f"  by_region {region:<7} fills {row['fills']:>6,}  units "
                      f"{row['units']:>9,}  notional ${row['notional_usd']:>14,.0f}")
    ms = log.get("tick_ms") or []
    p50, p99 = _pct(ms, 0.50), _pct(ms, 0.99)
    console.print(f"  tick loop (venue 1): p50 {p50:.3f} ms  p99 {p99:.3f} ms  "
                  f"over {len(ms)} ticks")
    gap_rows = [s for s in ev.get("shocks", []) if "sony_us_gap" in s]
    checks = {
        "us_open_gaps_sony_us": bool(gap_rows) and all(
            s["us_phase_at_fire"] in ("closed", "preopen")
            and abs(s["sony_us_gap"]) >= 0.5 * abs(s["pct"] or 0)
            and (s["sony_us_gap"] > 0) == ((s["pct"] or 0) > 0)
            for s in gap_rows),
        "arb_pnl_from_overlap": pnl.get("overlap", 0.0) > 0
            and pnl.get("overlap", 0.0) >= abs(pnl.get("us_after_overlap", 0.0))
            + abs(pnl.get("us_closed", 0.0)),
        "by_region_reported": all(
            (ev.get("by_region") or {}).get(r, {}).get("fills", 0) > 0
            for r in ("TOKYO", "LONDON", "US", "FX")),
    }
    if flow:
        checks["fx_flow_doubles_in_overlap"] = (
            flow["overlap_per_tick"] > 1.5 * flow["other_per_tick"])
    for k, ok in (checks.items() if want_checks else ()):
        console.print(f"  acceptance {k}: " + ("[green]PASS[/green]" if ok
                                               else "[red]FAIL[/red]"))
    ev["checks"] = checks
    ev["tick_ms_p50"], ev["tick_ms_p99"] = p50, p99
    return ev


# ---------------------------------------------------------------------------
# World presets (M16 §16.14): follow the sun, the lunch break, the Xetra
# midday auction, Connect, and the emerging-market twins
# ---------------------------------------------------------------------------

WORLD_TRACKED = ("em_carry", "em_hedged", "repatriation", "connect_arb")
WORLD_MARKS = ("TENCENT", "MOUTAI", "PETR4", "USDBRL", "NDF_USDBRL_1M")


def _tap_world(arena: HeadlessArena, out: dict) -> None:
    """Per step of a world week: the tracked bots' USD net worth, BRL
    exposure and balances, a few marks, the repatriation queue."""
    original = arena.step
    rows: list = out.setdefault("world_path", [])

    async def tapped(_orig=original):
        await _orig()
        srv = arena.server
        if not srv.world.active:
            return
        st = srv.tick - srv.session_open_tick
        row: dict = {"st": st, "marks": {s: srv.ref_prices.get(s) for s in WORLD_MARKS
                                         if s in srv.books},
                     "queue": len(srv.world.conv.queue)}
        for b in arena.bots:
            if b.preset not in WORLD_TRACKED:
                continue
            p = b.portfolios[b.venues[0]]
            b.portfolio = p
            row[b.team_id] = {
                "nw": p.net_worth(srv.ref_prices, specs=srv.specs),
                "brl_usd": (b.brl_exposure_usd(arena) if hasattr(b, "brl_exposure_usd")
                            else 0.0),
                "brl_cash": float(p.cash_by_ccy.get("BRL", 0.0)),
                "brl_pending": sum(float(l["amount"]) for l in p.pending_settlements
                                   if l["ccy"] == "BRL"),
                "eq_pending": sum(float(l["amount"]) for l in p.pending_settlements
                                  if srv.specs[l["symbol"]].asset_class != "fx"),
                "pos": {s: q for s, q in p.positions.items() if q},
                "queued": len(srv.world.conv.queued_for(b.team_id)),
                "levy": float(getattr(p, "capital_levy", 0.0)),
            }
        rows.append(row)

    arena.step = tapped


def _tap_world_time(arena: HeadlessArena, out: list) -> None:
    """Wall-clock ms of WorldEngine.on_tick on venue 1 (its tick-loop share)."""
    import time
    world = arena.server.world
    original = world.on_tick

    async def timed(_orig=original):
        t0 = time.perf_counter()
        await _orig()
        out.append((time.perf_counter() - t0) * 1e3)

    world.on_tick = timed


def world_evidence(arena: HeadlessArena, log: dict) -> dict:
    """§16.14 evidence from a finished world run (venue 1)."""
    from exchange.regions import ticks_per_day
    srv = arena.server
    w = srv.world
    out: dict = {"preset": w.preset.name if w.preset else None,
                 "regions": list(w.regions_in_play()),
                 "gaps": [dict(g, pct=(g["after"] / g["before"] - 1.0))
                          for g in srv.regions.gaps if g["before"] > 0],
                 "connect_rejects": dict(w.connect_rejects),
                 "connect_used": dict(w.connect_used),
                 "devaluations": [{k: v for k, v in d.items() if k != "moved"}
                                  for d in w.devaluations],
                 "controls": list(w.controls),
                 "conv_stats": dict(w.conv.stats),
                 "levies": dict(w.conv.levies),
                 "levy_log": list(w.conv.levy_log),
                 "by_region": arena.by_region(),
                 "tpd": ticks_per_day(),
                 "open_tick": int(srv.session_open_tick),
                 "holidays": {r: sorted(d) for r, d in srv.regions.holidays.items()}}
    # Region shocks (with the spillover the engine applied) and the gaps at
    # the next opens of the regions that were asleep when they fired.
    shocks = []
    for t, name, d in log.get("events", []):
        if name == "CALENDAR_EVENT" and d.get("kind") == "region_shock":
            shocks.append({"st": t, "region": d.get("region"), "pct": d.get("pct"),
                           "spilled": list(d.get("spilled") or [])})
    out["shocks"] = shocks
    # Xetra midday auction crosses (REGION_STATUS changed: auction → open).
    crosses = []
    for t, name, d in log.get("events", []):
        if name != "REGION_STATUS":
            continue
        for r, ch in (d.get("changed") or {}).items():
            if ch.get("from") == "auction" and ch.get("to") == "open":
                crosses.append({"st": t, "region": r,
                                "volume": sum(v.get("volume", 0)
                                              for v in (ch.get("cross") or {}).values())})
    out["auction_crosses"] = crosses
    out["path"] = log.get("world_path") or []
    errors = {}
    for b in arena.bots:
        if b.preset in WORLD_TRACKED:
            errors[b.team_id] = {code: n for cl in b.clients.values()
                                 for code, n in cl.errors.items()}
    out["errors"] = errors
    rep = next((b for b in arena.bots if b.preset == "repatriation"), None)
    out["repatriation_sold_tick"] = getattr(rep, "sold_tick", None)
    return out


def _row_at(path: list, st: int) -> dict | None:
    best = None
    for row in path:
        if row["st"] <= st:
            best = row
        else:
            break
    return best


def print_world_summary(log: dict, console: Console) -> dict:
    """Print (and return) the §16.14 evidence with a PASS/FAIL per item."""
    from exchange.regions import phase_at
    ev = log.get("world") or {}
    fills = log.get("fills") or []
    console.print()
    console.rule(f"[bold]WORLD (M16) — preset {ev.get('preset')}[/bold]")
    console.print(f"  regions in play: {', '.join(ev.get('regions') or [])}")
    path = ev.get("path") or []
    checks: dict[str, bool] = {}
    open_tick = int(ev.get("open_tick", 0))
    # -- follow the sun ------------------------------------------------------
    gaps = ev.get("gaps") or []
    for s in ev.get("shocks", []):
        rows = []
        spilled = set(s["spilled"])
        for region in sorted({g["region"] for g in gaps}):
            if region == s["region"]:
                continue
            nxt = [g for g in gaps if g["region"] == region and g["session_tick"] > s["st"]
                   and g["symbol"] in spilled]
            if not nxt:
                continue
            first = min(g["session_tick"] for g in nxt)
            at = [g["pct"] for g in nxt if g["session_tick"] == first]
            mean = sum(at) / len(at)
            rows.append((region, first, mean))
        s["gap_rows"] = rows
        console.print(f"  region_shock {s['region']} t{s['st']} {(s['pct'] or 0) * 100:+.2f}%  "
                      f"spilled to {len(spilled)} name(s) asleep")
        for region, first, mean in rows:
            console.print(f"     gap at the {region:<12} open t{first:>5}: mean {mean * 100:+.2f}%")
    for s in ev.get("shocks", []):
        rows = s.get("gap_rows") or []
        if s["region"] in ("TOKYO", "HONGKONG") and s["spilled"]:
            want = {"TOKYO": ("MUMBAI", "JOHANNESBURG", "FRANKFURT", "LONDON"),
                    "HONGKONG": ("FRANKFURT", "LONDON")}[s["region"]]
            got = [r for r in rows if r[0] in want]
            checks[f"follow_the_sun_{s['region'].lower()}"] = bool(got) and all(
                (m > 0) == ((s["pct"] or 0) > 0) and abs(m) >= 0.2 * abs(s["pct"] or 0)
                for _, _, m in got)
    # -- the lunch break -----------------------------------------------------
    marks = [(r["st"], r["marks"].get("TENCENT")) for r in path if "TENCENT" in r["marks"]]
    earn = next((d for t, name, d in log.get("events", [])
                 if name == "CALENDAR_EVENT" and d.get("kind") == "earnings"
                 and d.get("symbol") == "TENCENT"), None)
    if earn is not None and marks:
        t0 = next((t for t, name, d in log.get("events", [])
                   if name == "CALENDAR_EVENT" and d is earn), None)
        before = next((m for t, m in reversed(marks) if t < t0), None)
        during = [m for t, m in marks if t0 <= t < t0 + 4]
        after = next((m for t, m in marks if t >= t0 + 15), None)
        frozen = bool(during) and before and all(abs(m / before - 1) < 1e-9 for m in during)
        moved = after is not None and before and abs(after / before - 1) >= 0.2 * abs(earn["pct"])
        console.print(f"  TENCENT earnings t{t0} {earn['pct'] * 100:+.2f}%: mark {before:.2f} → "
                      f"{', '.join(f'{m:.2f}' for m in during)} (lunch) → {after:.2f} after the reopen")
        checks["lunch_break_holds_tencent"] = bool(frozen and moved)
    # -- the Xetra midday auction ---------------------------------------------
    crosses = [c for c in ev.get("auction_crosses", []) if c["region"] == "FRANKFURT"]
    tpd = ev.get("tpd", 240)
    days = {}
    for c in crosses:
        days.setdefault(c["st"] // tpd, []).append(c)
    if crosses or "FRANKFURT" in (ev.get("regions") or []):
        console.print(f"  Xetra midday auction: {len(crosses)} call(s) over {len(days)} day(s), "
                      f"volumes {[c['volume'] for c in crosses]}")
        checks["xetra_auction_once_per_day"] = bool(days) and all(
            len(v) == 1 for v in days.values()) and sum(
            1 for v in days.values() if v[0]["volume"] > 0) >= max(1, len(days) - 1)
    # -- Connect ----------------------------------------------------------------
    rej = ev.get("connect_rejects") or {}
    if rej or "SHANGHAI" in (ev.get("regions") or []):
        console.print(f"  Connect rejections: {rej}  northbound used {ev.get('connect_used')}")
        checks["connect_closed_during_halt"] = rej.get("CONNECT_CLOSED_HALT", 0) > 0
        checks["connect_quota_exhausted"] = rej.get("CONNECT_QUOTA", 0) > 0
    # -- the emerging-market twins -------------------------------------------------
    dev = (ev.get("devaluations") or [None])[0]
    if dev is not None and path:
        t = dev["session_tick"]
        pre, post = _row_at(path, t - 1), _row_at(path, t)
        for team in ("em_carry", "em_hedged"):
            if pre and post and team in pre:
                e = pre[team]["brl_usd"]
                d = post[team]["nw"] - pre[team]["nw"]
                console.print(f"  {team:<12} BRL exposure ${e:,.0f}  ΔNW at the devaluation "
                              f"${d:+,.0f} ({d / e * 100 if e else 0:+.2f}% of exposure; "
                              f"{dev['pct']:.0%} devaluation)")
                if team == "em_carry":
                    checks["carry_loses_pct_of_brl"] = e > 0 and abs(-d - dev["pct"] * e) <= 0.01 * e
                else:
                    checks["hedged_loss_under_2pct"] = e > 0 and abs(d) < 0.02 * e
    ctrls = ev.get("controls") or []
    shut = next((c["session_tick"] for c in ctrls if c["window"] is None), None)
    reopen = next((c["session_tick"] for c in ctrls if c["window"] is not None
                   and shut is not None and c["session_tick"] > shut), None)
    if shut is not None and path:
        rep_fills = [f for f in fills if f[2] == "USDBRL" and f[5] == "repatriation"]
        st = lambda f: f[1] - open_tick         # noqa: E731  fills carry absolute ticks
        during = [f for f in rep_fills if shut <= st(f) < (reopen or 10**9)]
        queued = any(r.get("repatriation", {}).get("queued") for r in path
                     if shut <= r["st"] < (reopen or 10**9))
        mid = _row_at(path, dev["session_tick"]) if dev else None
        trapped = bool(mid) and (mid["repatriation"]["brl_cash"]
                                 + mid["repatriation"]["brl_pending"]) > 0
        after = [f for f in rep_fills if reopen is not None and st(f) >= reopen]
        lev = (ev.get("levies") or {}).get("repatriation", 0.0)
        # The levy is charged on the USD value of the BRL paid out, at the
        # ledger rate of the fill (the engine's levy log).
        notional_usd = sum(r["usd_notional"] for r in ev.get("levy_log") or []
                           if r["team_id"] == "repatriation")
        console.print(f"  repatriation: USDBRL fills while shut {len(during)}, queued while shut "
                      f"{queued}, BRL on its books at t{dev['session_tick'] if dev else '?'} "
                      f"{trapped}, fills after the reopen {len(after)}, levy ${lev:,.2f} "
                      f"on ${notional_usd:,.0f} ({lev / notional_usd * 1e4 if notional_usd else 0:.0f} bp)")
        checks["repatriation_queued_not_filled"] = queued and not during
        checks["repatriation_brl_trapped"] = trapped
        checks["repatriation_pays_levy"] = bool(after) and notional_usd > 0 and abs(
            lev / notional_usd * 1e4 - 150.0) < 5.0
        errs = (ev.get("errors") or {}).get("repatriation", {})
        sold = ev.get("repatriation_sold_tick")
        console.print(f"  repatriation errors {errs}; PETR4 sold at session tick {sold}")
        checks["em_sale_not_convertible_before_t2"] = errs.get("UNSETTLED_CASH", 0) > 0
        if sold is not None:
            # The sale's BRL leg: pending from the sale, cash from T+2.
            pend = [r for r in path if r["st"] >= sold
                    and r["repatriation"]["eq_pending"] > 0]
            settled_at = next((r["st"] for r in path if pend and r["st"] > pend[0]["st"]
                               and r["repatriation"]["eq_pending"] <= 0), None)
            due = (sold // tpd + 2) * tpd
            console.print(f"  PETR4 sale at t{sold}: proceeds pending until t{settled_at} "
                          f"(T+2 day start t{due})")
            checks["em_sale_settles_t2"] = bool(pend) and settled_at is not None \
                and settled_at >= due
    for k, ok in checks.items():
        console.print(f"  acceptance {k}: " + ("[green]PASS[/green]" if ok
                                               else "[red]FAIL[/red]"))
    for region, row in (ev.get("by_region") or {}).items():
        console.print(f"  by_region {region:<12} fills {row['fills']:>6,}  units "
                      f"{row['units']:>9,}  notional ${row['notional_usd']:>14,.0f}")
    ms = log.get("tick_ms") or []
    wms = log.get("world_ms") or []
    share = (sum(wms) / sum(ms) * 100) if ms and sum(ms) else 0.0
    console.print(f"  tick loop (venue 1): p50 {_pct(ms, 0.5):.3f} ms  p99 "
                  f"{_pct(ms, 0.99):.3f} ms  over {len(ms)} ticks · listed "
                  f"{len(log.get('listed') or [])} · WorldEngine p99 "
                  f"{_pct(wms, 0.99):.3f} ms, {share:.1f}% of the loop")
    ev["tick_ms_p99"], ev["world_share_pct"] = _pct(ms, 0.99), share
    ev["checks"] = checks
    del phase_at
    return ev


# ---------------------------------------------------------------------------
# FX (M11): triangle gauge and the funded Bund holder
# ---------------------------------------------------------------------------

def _tap_fx(arena: HeadlessArena, out: list) -> None:
    """Per tick of an FX week: (session tick, triangle gauge, EURUSD rate,
    BUND10Y mark, bund_holder net worth, bund_holder EUR exposure in USD,
    bund_holder's Bund value in EUR — M10's dirty valuation)."""
    original = arena.step

    async def tapped(_orig=original):
        await _orig()
        srv = arena.server
        engine = getattr(srv, "fx_engine", None)
        if engine is None or "EURUSD" not in srv.books:
            return
        holder = next((b for b in arena.bots if b.team_id == "bund_holder"), None)
        nw = eur = bond_eur = None
        if holder is not None:
            import exchange.instruments as instruments
            p = holder.portfolios[holder.venues[0]]
            nw = p.net_worth(srv.ref_prices, specs=srv.specs)
            eur = p.fx_exposure(srv.ref_prices, srv.specs).get("EUR", 0.0)
            qty = p.positions.get("BUND10Y", 0)
            mark = srv.ref_prices.get("BUND10Y", 0.0)
            bond_eur = (instruments.position_value(
                srv.specs["BUND10Y"], qty, p.avg_cost.get("BUND10Y", mark), mark)
                if qty and "BUND10Y" in srv.books else 0.0)
        # EURUSD as the LEDGER converts it this tick (the mark after this
        # tick's pricing — what every net worth is computed with).
        out.append((srv.tick - srv.session_open_tick, engine.triangle_bp(),
                    srv.fx.rate_to_base("EUR"), srv.ref_prices.get("BUND10Y"),
                    nw, eur, bond_eur))

    arena.step = tapped


def fx_evidence(rows: list, shock_tick: int = 1300, band_bp: float = 4.0,
                hold: int = 20, window: tuple[int, int] = (150, 690),
                next_event: int = 1600) -> dict:
    """§11.8 numbers from a _tap_fx tape.

    triangle: EURJPY gauge before the fx_basis tick, its peak after, the
    tick it opened (|gauge| > 2×band) and the first tick it was back inside
    ±band for `hold` ticks — all before `next_event` (week_f1's risk_off
    ramps a leg at t1600). The band is the no-arbitrage band: three
    half-spreads of the FX market maker plus its inventory skew. bund: over `window` (before the EUR central bank
    moves the Bund), the regression of the holder's tick-to-tick net-worth
    change on (EUR held × ΔEURUSD) — slope ≈ 1 and a high correlation mean
    USD net worth moves with EURUSD — and the Bund mark's range there.
    Since M10 the Bund is a curve-model bond on a WALKING EUR curve, so its
    price is not literally unchanged: the "bond held fixed" fit removes the
    bond's own EUR value change (Δ dirty value × EURUSD) from ΔNW first.
    """
    out: dict = {}
    g = [(t, (gauge or {}).get("EURJPY")) for t, gauge, *_ in rows]
    g = [(t, v) for t, v in g if v is not None]
    before = [v for t, v in g if shock_tick - 50 <= t < shock_tick]
    after = [(t, v) for t, v in g if shock_tick <= t < next_event]
    if after:
        peak_t, peak = max(after, key=lambda r: abs(r[1]))
        opened = next((t for t, v in after if abs(v) > 2 * band_bp), None)
        closed = None
        if opened is not None:
            for i, (t, v) in enumerate(after):
                if t <= peak_t:
                    continue
                run = after[i:i + hold]
                if len(run) == hold and all(abs(x) <= band_bp for _, x in run):
                    closed = t
                    break
        out["triangle"] = {
            "before_max_abs_bp": round(max((abs(v) for v in before), default=0.0), 3),
            "peak_bp": round(peak, 3), "peak_tick": peak_t,
            "opened_tick": opened, "closed_tick": closed,
            "ticks_to_close": (closed - shock_tick) if closed is not None else None,
            "band_bp": band_bp}
    lo, hi = window
    pts = [(t, eu, bund, nw, eur, beur) for t, _, eu, bund, nw, eur, beur in rows
           if lo <= t <= hi and None not in (eu, bund, nw, eur, beur)]

    def fit(xs: list, ys: list) -> tuple:
        n = len(xs)
        mx, my = sum(xs) / n, sum(ys) / n
        sxx = sum((x - mx) ** 2 for x in xs)
        syy = sum((y - my) ** 2 for y in ys)
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        return (round(sxy / sxx, 4) if sxx else None,
                round(sxy / (sxx * syy) ** 0.5, 4) if sxx and syy else None)

    if len(pts) > 10:
        xs, ys, ys_fixed = [], [], []
        for (t0, eu0, _, nw0, eur0, b0), (t1, eu1, _, nw1, _, b1) in zip(pts, pts[1:]):
            xs.append(eur0 / eu0 * (eu1 - eu0))      # EUR held × ΔEURUSD
            ys.append(nw1 - nw0)
            ys_fixed.append(nw1 - nw0 - (b1 - b0) * eu1)
        slope, corr = fit(xs, ys)
        slope_f, corr_f = fit(xs, ys_fixed)
        marks = [p[2] for p in pts]
        out["bund"] = {
            "window": [lo, hi], "eur_held": round(pts[-1][4] / pts[-1][1], 2),
            "slope": slope, "corr": corr,
            "slope_bond_fixed": slope_f, "corr_bond_fixed": corr_f,
            "eurusd_range": [round(min(p[1] for p in pts), 5),
                             round(max(p[1] for p in pts), 5)],
            "bund_mark_range": [round(min(marks), 4), round(max(marks), 4)],
            "nw_change": round(pts[-1][3] - pts[0][3], 2),
            "fx_explained": round(sum(xs), 2)}
    return out


def print_fx_summary(log: dict, console: Console) -> dict:
    """Print the §11.8 FX evidence (triangle gauge, funded Bund holder)."""
    rows = log.get("fx") or []
    if not rows:
        return {}
    ev = fx_evidence(rows)
    console.print()
    console.rule("[bold]FX — TRIANGLE GAUGE AND MULTI-CURRENCY BOOKS[/bold]")
    tri = ev.get("triangle")
    if tri:
        console.print(
            f"  EURJPY gauge: before t1300 |max| {tri['before_max_abs_bp']} bp · "
            f"opened t{tri['opened_tick']} · peak {tri['peak_bp']:+} bp at "
            f"t{tri['peak_tick']} · back inside ±{tri['band_bp']} bp at "
            f"t{tri['closed_tick']} ({tri['ticks_to_close']} ticks after the shock)")
    bund = ev.get("bund")
    if bund:
        console.print(
            f"  bund_holder t{bund['window'][0]}–t{bund['window'][1]}: EUR held "
            f"{bund['eur_held']:,.0f} · EURUSD {bund['eurusd_range'][0]}–"
            f"{bund['eurusd_range'][1]} · BUND mark {bund['bund_mark_range'][0]}–"
            f"{bund['bund_mark_range'][1]} · ΔNW ${bund['nw_change']:,.2f} vs "
            f"EUR×ΔEURUSD ${bund['fx_explained']:,.2f} · slope {bund['slope']} "
            f"corr {bund['corr']} · with the bond price held: slope "
            f"{bund['slope_bond_fixed']} corr {bund['corr_bond_fixed']}")
    return ev


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="AlgoArena season simulator / balance harness")
    ap.add_argument("--ticks", type=int, default=None,
                    help="ticks per season (default: the --scenario file's "
                         "\"sim_ticks\" if it sets one, else --default-ticks)")
    ap.add_argument("--default-ticks", type=int, default=1500,
                    help="tick count when neither --ticks nor the scenario's "
                         "\"sim_ticks\" sets one (default 1500; make sim "
                         "passes 2000)")
    ap.add_argument("--shocks", type=int, default=3,
                    help="number of random shocks (ignored with --weeks)")
    ap.add_argument("--seed", type=int, default=None,
                    help="RNG seed for reproducible runs")
    ap.add_argument("--symbols", default=None,
                    help="comma-separated subset of symbols to trade")
    ap.add_argument("--weeks", default=None,
                    help="run scenario files, e.g. '1-10' or '4,7,9'")
    ap.add_argument("--week", default=None,
                    help="friendlier alias for --weeks (e.g. --week 3)")
    ap.add_argument("--scenario", default=None, metavar="PATH",
                    help="run one scenario file, e.g. "
                         "teacher/season/global/week_c1.json (M9 commodities), "
                         "and print its ROLL / EXPIRY / LISTING log")
    ap.add_argument("--lineup", default=None, metavar="SPEC",
                    help="exact bot population, 'preset:count' comma-separated, "
                         "e.g. \"momentum:2,mean_reversion:1,passive_mm:1\". "
                         f"Presets: {', '.join(sorted(BOT_PRESETS))}. "
                         "Default: the standard balance-testing field.")
    ap.add_argument("--shock-type", default=None, metavar="ID",
                    help="fire this registered shock instead of random price "
                         "moves (combine with --shocks N). Ids: "
                         "earnings_beat, earnings_miss, flash_crash, "
                         "risk_on_rally, fed_rate_hike, fed_rate_cut, "
                         "sector_rotate, geo_crisis, vol_spike, "
                         "liquidity_crunch")
    ap.add_argument("--lead", type=int, default=20,
                    help="predictor entry lead / attribution window before (default 20)")
    ap.add_argument("--post", type=int, default=30,
                    help="attribution window after the shock (default 30)")
    ap.add_argument("--no-insider", action="store_true",
                    help="predictors know timing only, not direction")
    ap.add_argument("--compare-upgrade", default=None, metavar="KEY",
                    help="A/B one shop upgrade against its price "
                         "(position_limit, margin_plus, fee_tier, "
                         "order_quota, colocation)")
    ap.add_argument("--upgrade-target", default="mm_aggressive",
                    help="which bot receives the upgrade (default mm_aggressive)")
    ap.add_argument("--compare-hedge", action="store_true",
                    help="A/B a market maker that hedges with ARENA-10 "
                         "against one that does not")
    ap.add_argument("--hedge-ratio", type=float, default=1.0,
                    help="delta hedge ratio for --compare-hedge (default 1.0)")
    ap.add_argument("--hedge-week", type=int, default=9,
                    help="week scenario to run --compare-hedge under")
    ap.add_argument("--sessions-remaining", type=int, default=7,
                    help="sessions left after the purchase window, for the "
                         "ROI horizon (default 7 = weeks 4-10)")
    ap.add_argument("--venues", type=int, default=1, metavar="N",
                    help="run N exchanges side by side (default 1). Traders "
                         "split round-robin, brokers quote every venue from "
                         "one pricing brain; the report gains a venue "
                         "coherence line. Add 'arb:1' to --lineup to see an "
                         "arbitrageur close the gaps.")
    ap.add_argument("--split-brain", action="store_true",
                    help="market makers quote each venue off ITS OWN price "
                         "instead of one shared feed — the configuration in "
                         "which venues drift apart, and therefore the one "
                         "where an arbitrageur earns its keep")
    ap.add_argument("--tick-halts", action="store_true",
                    help="resume halts after a fixed number of ticks instead "
                         "of wall-clock time, so a seeded run is "
                         "byte-reproducible (the golden regression run)")
    ap.add_argument("--out", default=None, metavar="PATH",
                    help="also write portfolios, every fill and every equity "
                         "curve as JSON (golden regression, with --tick-halts)")
    ap.add_argument("--quiet-log", action="store_true", default=True,
                    help="suppress exchange INFO logging (default on)")
    args = ap.parse_args()
    if args.ticks is None:
        # A scenario whose timeline needs a longer run (week_p1: the lockup
        # expires at ~t2201) carries its own "sim_ticks"; --ticks overrides.
        sim_ticks = None
        if args.scenario:
            try:
                with open(args.scenario) as fh:
                    sim_ticks = json.load(fh).get("sim_ticks")
            except (OSError, ValueError, AttributeError):
                sim_ticks = None
        args.ticks = int(sim_ticks or args.default_ticks)

    if args.quiet_log:
        import logging
        logging.getLogger("exchange.server").setLevel(logging.ERROR)
        logging.getLogger("plugins").setLevel(logging.ERROR)

    args.symbols = args.symbols.split(",") if args.symbols else None
    console = Console(width=max(160, Console().width))

    # --week is the friendly alias; --weeks wins if both are given.
    if args.week and not args.weeks:
        args.weeks = args.week

    # Lineup: validated up front so a typo fails before a season runs.
    args.lineup_spec = None
    if args.lineup:
        try:
            args.lineup_spec = parse_lineup(args.lineup)
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            sys.exit(2)
        # A field with no market maker has no resting liquidity, so aggressive
        # bots trade nothing at all. Worth saying out loud rather than letting
        # the teacher read a report of zeroes.
        if not any(BOT_PRESETS[p].role == "broker"
                   for p, _ in args.lineup_spec):
            console.print("[yellow]Note: this lineup has no market maker "
                          "(passive_mm / aggressive_mm / hedged_mm), so the "
                          "book will be empty and almost nothing will trade. "
                          "Add e.g. 'passive_mm:1' for a realistic "
                          "matchup.[/yellow]")
        if not any(p == "control" for p, _ in args.lineup_spec):
            console.print("[dim]Tip: add 'control:1' for a do-nothing "
                          "benchmark to measure everyone against.[/dim]")

    if args.shock_type:
        valid = shock_ids()
        if args.shock_type not in valid:
            console.print(f"[red]Unknown shock {args.shock_type!r}. "
                          f"Choose from: {', '.join(valid)}[/red]")
            sys.exit(2)

    if args.seed is not None:
        random.seed(args.seed)

    args.capture = [] if args.out else None

    if args.scenario:
        asyncio.run(run_scenario(args, console))
        if args.out:
            write_golden(args.out, args.capture, args)
        return

    if args.weeks:
        asyncio.run(run_weeks(args, console))
        if args.out:
            write_golden(args.out, args.capture, args)
        return

    if args.compare_hedge:
        asyncio.run(compare_hedge(args, console))
        return

    if args.compare_upgrade:
        asyncio.run(compare_upgrade(
            args.compare_upgrade, args.upgrade_target, args, console))
        return

    # Symbols must be resolved before the schedule can pick targets, and the
    # arena is what knows the listing — build a throwaway to read it.
    symbols = args.symbols or _all_symbols()

    if args.shock_type:
        shocks = typed_schedule(args.shock_type, args.shocks, args.ticks)
    else:
        shocks = random_schedule(args.shocks, args.ticks, symbols)
    asyncio.run(run_once(
        ticks=args.ticks, shocks=shocks, symbols=args.symbols,
        seed=args.seed, insider=not args.no_insider,
        lead=args.lead, post=args.post, console=console,
        venues=args.venues, split_brain=args.split_brain,
        lineup=args.lineup_spec, tick_halts=args.tick_halts,
        capture=args.capture,
    ))
    if args.out:
        write_golden(args.out, args.capture, args)


if __name__ == "__main__":
    main()
