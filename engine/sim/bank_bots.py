"""
sim/bank_bots.py — simulated participants and evidence for bank weeks (M19).

docs/MULTI_ASSET_IMPLEMENTATION.md §19.7 / §19.12. Imported only when a
scenario turns `banks_enabled` on (scripts/season_sim.py), so every other
week's population and output are unchanged.

    LeveredFund    a prime-brokerage client that borrows from its bank to
                   hold a long equity basket at a target margin excess
                   (a fraction of its firm's NAV). With a thin cushion the
                   §19.5 stress haircuts of a weakened lender put it on a
                   margin call it did not cause — the contagion lesson. The
                   scenario's `house_hf` is one of these with a wider cushion.
    bank_evidence  the §19.12 acceptance inputs read off the venue
    print_bank_summary  the BANKS table and the PASS/FAIL lines

The house depositors and the money market are engine accounts
(exchange/firm_types/bank_engine.py), so no bot is needed for them.
"""

from __future__ import annotations

import math
from typing import Any

from sim.bots import BOT_PRESETS, FirmSeatBot, SimBot


class LeveredFund(FirmSeatBot, SimBot):
    """Buys on its PB line while the firm's margin excess is above
    `target_excess × NAV`, sells a clip when it falls below `floor_excess ×
    NAV` or a margin call is open. Holds otherwise (no exits on news)."""

    preset = "levered_fund"
    role = "trader"
    solo_team = True          # its own roster team (a one-seat fund), not a desk

    def __init__(self, team_id: str, cash: float = 100_000.0,
                 target_excess: float = 0.10, floor_excess: float = 0.04,
                 clip_value: float = 15_000.0, every: int = 5, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.target_excess = float(target_excess)
        self.floor_excess = float(floor_excess)
        self.clip_value = float(clip_value)
        self.every = int(every)
        self._i = 0

    def _pb(self) -> tuple[dict, float]:
        st = self.firm_state or {}
        return dict((st.get("extra") or {}).get("pb") or {}), float(st.get("equity", 0.0) or 0.0)

    async def act(self, arena: Any) -> None:
        if self.portfolio is None or self.portfolio.liquidated:
            return
        if arena.server.tick % self.every:
            return
        pb, nav = self._pb()
        if not pb or nav <= 0:
            return
        syms = [s for s in self.symbols(arena) if arena.server.specs[s].asset_class == "equity"]
        if not syms:
            return
        excess = float(pb.get("excess", 0.0))
        if pb.get("margin_call") or excess < self.floor_excess * nav:
            held = [s for s in syms if self.position(s) > 0]
            if held:
                sym = held[self._i % len(held)]
                self._i += 1
                px = arena.best_bid(sym)
                if px:
                    qty = max(1, min(self.position(sym), int(self.clip_value / px)))
                    await arena.order(self, sym, "sell", qty, px * 0.995, "ioc")
            return
        # A bought dollar costs ~25% of margin excess (the equity haircut,
        # plus fees): spend what keeps the excess above target × NAV, a clip
        # per symbol that has an offer this tick.
        # Unfilled bids from the last act are pulled first (the resting worst
        # case counts against the margin excess at the venue).
        arena.cancel_all(self)
        budget = (excess - self.target_excess * nav) / 0.3
        line = float(pb.get("limit", 0.0)) - float(pb.get("drawn", 0.0))
        budget = min(budget, max(0.0, self.portfolio.cash) + max(0.0, line) * 0.95)
        n = len(syms)
        for k in range(n):
            if budget < 0.5 * self.clip_value:
                break
            sym = syms[(self._i + k) % n]
            ask = arena.best_ask(sym)
            px = ask * 1.002 if ask else arena.ref(sym) * 1.001   # take, or bid at the mark
            if not px or px <= 0:
                continue
            qty = max(1, int(min(self.clip_value, budget) / px))
            await arena.order(self, sym, "buy", qty, px, "limit")
            budget -= qty * px
        self._i += 1


BOT_PRESETS.setdefault("levered_fund", LeveredFund)

# Added to a bank week's population by scripts/season_sim.py (when no
# --lineup is given): one student-desk levered fund and the house hedge fund
# that the scenario's `house_hf` block incorporates as bank 1's client.
BANK_WEEK_EXTRA = [
    ("levered_fund", {"team_id": "levered_fund", "target_excess": 0.08,
                      "floor_excess": 0.03}),
    ("levered_fund", {"team_id": "house_hf", "cash": 320_000.0,
                      "target_excess": 0.12, "floor_excess": 0.05,
                      "clip_value": 30_000.0}),
]


# ---------------------------------------------------------------------------
# Evidence (§19.12)
# ---------------------------------------------------------------------------

def tap(arena: Any, out: dict) -> None:
    """Record each bank's ratio / state / haircut multiplier per tick and the
    house_hf drawn just before the counterparty default."""
    srv = arena.server
    eng = srv.firms.bank
    series: dict[str, list] = {}
    out["bank_series"] = series
    out["pre_default_drawn"] = {}
    orig = eng.maintenance_pass
    cp_ticks = {int(e.get("tick", 0)): str(e.get("firm") or "")
                for e in eng.events if e.get("kind") == "counterparty_default"}

    async def tapped(accrue, fin=None, _orig=orig):
        t = int(srv.tick)
        if t in cp_ticks:
            ident = cp_ticks[t]
            client = eng._resolve_client(ident)
            bank = eng.lender_of(client)
            if client is not None and bank is not None:
                calc = eng.client_numbers(bank, client)
                out["pre_default_drawn"][client.id] = (bank.id, calc["drawn"])
        await _orig(accrue, fin)
        for b in eng.banks():
            calc = b.state.get("bank_calc") or {}
            series.setdefault(b.id, []).append(
                (t, calc.get("capital_ratio"), b.state.get("bank_state"),
                 round(eng.haircut_mult(b), 4), float(b.state.get("wholesale", 0.0))))

    eng.maintenance_pass = tapped


def bank_evidence(arena: Any, log: dict) -> dict:
    srv = arena.server
    eng = srv.firms.bank
    if eng is None:
        return {}
    firms = srv.firms.firms
    banks = sorted((f for f in firms.values() if f.type == "bank"), key=lambda f: f.id)
    events = list(arena.firm_events)
    out: dict[str, Any] = {"banks": {}, "events": {}}
    for kind in ("MARGIN_CALL", "DEFAULT", "BANK_RUN", "WHOLESALE_DRAW",
                 "CAPITAL_WARNING", "CAPITAL_BREACH", "RESOLUTION", "LIQUIDATION",
                 "DEPOSIT_FLOW"):
        out["events"][kind] = sum(1 for e in events if e[2] == kind)
    for b in banks:
        calc = b.state.get("bank_calc") or {}
        out["banks"][b.id] = {
            "owner": b.owner_team_ids[0] if b.owner_team_ids else "",
            "status": b.status, "state": b.state.get("bank_state"),
            "equity": round(b.balance_sheet.equity, 2),
            "ratio": calc.get("capital_ratio"),
            "min_ratio": b.state.get("min_ratio_seen"),
            "deposits": round(float(b.state.get("deposits", 0.0)), 2),
            "wholesale": round(float(b.state.get("wholesale", 0.0)), 2),
            "forced_draws": int(b.state.get("forced_draws", 0)),
            "pb_losses": float(b.state.get("pb_losses", 0.0)),
            "clients": list(b.state.get("clients") or []),
            "defaults": list(b.state.get("defaults") or []),
            "counterparty_defaults": list(b.state.get("counterparty_defaults") or []),
            "stress_ticks": list(b.state.get("stress_ticks") or []),
        }
    out["contagion"] = list(eng.contagion)
    out["pre_default_drawn"] = dict(log.get("pre_default_drawn") or {})
    out["series"] = log.get("bank_series") or {}
    # Every negative cash balance at the close must be a live PB loan the
    # lender has funded (its clearing account), or a broker's legacy margin.
    unaccounted = []
    for bot, p in srv.portfolios.items():
        if p.cash_by_ccy.get("USD", 0.0) >= -0.01:
            continue
        firm = srv.firms.firm_of(bot)
        lender = eng.lender_of(firm)
        if lender is not None:
            continue
        if firm is not None and firm.params.get("pb") == "house":
            continue                # moved to the house PB line (M18 §18.5)
        if firm is not None and firm.type == "bank":
            continue                # the bank's own seat deficit (a liability line)
        if p.role == "broker":
            continue
        unaccounted.append((bot, round(p.cash, 2)))
    lent_ok = True
    for b in banks:
        drawn = sum(float((eng.client_calc.get(c) or {}).get("drawn", 0.0))
                    for c in b.state.get("clients") or [])
        if abs(eng.lent(b) - drawn) > max(1.0, 0.02 * drawn) and b.status != "resolution":
            lent_ok = False
    out["unaccounted_negative_cash"] = unaccounted
    out["lending_funded"] = lent_ok
    out["perf"] = dict(eng.perf)
    out["levered"] = {
        b.team_id: {"errors": {c: n for cl in b.clients.values()
                               for c, n in cl.errors.items()},
                    "cash": round(b.portfolio.cash, 2) if b.portfolio else None,
                    "gross": round(sum(abs(q) * srv.ref_prices.get(s, 0.0)
                                       for s, q in b.portfolio.positions.items()), 2)
                    if b.portfolio else None}
        for b in arena.bots if getattr(b, "preset", "") == "levered_fund"}
    out["standings"] = [r for r in ((srv.firms.season_block() or {}).get("standings") or [])]
    return out


def print_bank_summary(ev: dict, console: Any) -> list[tuple[str, bool]]:
    from rich.table import Table
    console.print()
    console.rule("[bold cyan]BANKS[/bold cyan]")
    t = Table(title="Banks", title_justify="left")
    for c in ("bank", "owner", "state", "equity", "ratio", "min ratio", "deposits",
              "wholesale", "forced draws", "PB losses", "clients"):
        t.add_column(c, justify="left" if c in ("bank", "owner", "state", "clients")
                     else "right")
    for bid, b in (ev.get("banks") or {}).items():
        fmt = (lambda x: "∞" if x is None or x >= 999 else f"{x:.2%}")
        t.add_row(bid, b["owner"], f"{b['status']}/{b['state']}", f"{b['equity']:,.0f}",
                  fmt(b["ratio"]), fmt(b["min_ratio"]), f"{b['deposits']:,.0f}",
                  f"{b['wholesale']:,.0f}", str(b["forced_draws"]),
                  f"{b['pb_losses']:,.0f}", ", ".join(b["clients"]))
    console.print(t)
    evs = ev.get("events") or {}
    console.print("  " + " · ".join(f"{k} {v}" for k, v in evs.items()))
    perf = ev.get("perf") or {}
    ms = perf.get("pass_s", 0.0) * 1000.0 / max(1, perf.get("passes", 0))
    console.print(f"  BankEngine pass {ms:.3f} ms/tick (max {perf.get('max_ms', 0.0):.2f} ms)")
    for bot, info in (ev.get("levered") or {}).items():
        console.print(f"  {bot}: cash {info['cash']:,.0f} gross {info['gross']:,.0f} "
                      f"rejects {info['errors']}")
    for c in ev.get("contagion") or []:
        console.print(f"  contagion call t{c['tick']} {c['client']} ← {c['lender']} "
                      f"${c['amount']:,.0f} (unstressed excess "
                      f"${c.get('excess_unstressed', 0):,.0f})")
    banks = ev.get("banks") or {}
    b1 = banks.get("bank_1") or {}
    b2 = banks.get("bank_2") or {}
    checks: list[tuple[str, bool]] = []
    # 1. counterparty_default loss = (1 − recovery) × drawn
    cds = b1.get("counterparty_defaults") or []
    pre = ev.get("pre_default_drawn") or {}
    ok1 = bool(cds) and all(
        math.isclose(c["loss"], (1 - c["recovery"]) * pre.get(c["client"], ("", c["drawn"]))[1],
                     rel_tol=1e-6, abs_tol=0.5) for c in cds)
    checks.append(("counterparty_default: bank-1 loss = (1 − recovery) × house_hf drawn",
                   ok1))
    # 2. bank 1 below the buffer afterwards
    series = (ev.get("series") or {}).get("bank_1") or []
    t_def = min((c.get("tick", 10**9) for c in b1.get("defaults") or []
                 if c.get("reason") == "counterparty_default"), default=None)
    after = [s for s in series if t_def is not None and s[0] >= t_def]
    buf = 0.105
    below = [s for s in after if s[1] is not None and s[1] < buf]
    checks.append(("bank 1's capital ratio drops below the buffer", bool(below)))
    # 3. within one tick every bank-1 client's haircuts ×1.5; a student HF
    #    gets a margin call it did not cause
    t_stress = below[0][0] if below else None
    mult_ok = False
    if t_stress is not None:
        nxt = [s for s in series if s[0] == t_stress + 1] or [s for s in series if s[0] > t_stress][:1]
        mult_ok = bool(nxt) and nxt[0][3] >= 1.5 - 1e-9
    contagion = [c for c in ev.get("contagion") or []
                 if c["lender"] == "bank_1" and not c["client"].startswith("house")
                 and c.get("excess_unstressed", 0.0) >= 0]
    checks.append(("within one tick bank-1 haircuts ×1.5 and a student HF gets a margin "
                   "call it did not cause (contagion)", mult_ok and bool(contagion)))
    # 4. bank 2's clients see only the liquidity_crisis effect
    s2 = (ev.get("series") or {}).get("bank_2") or []
    ok4 = bool(s2) and max(s[3] for s in s2) <= 1.25 + 1e-9
    checks.append(("bank 2's clients see only the liquidity_crisis multiplier", ok4))
    # 5. the bank_run forces at least one wholesale draw
    checks.append(("the bank_run forces ≥ 1 wholesale draw",
                   sum(b.get("forced_draws", 0) for b in banks.values()) >= 1))
    # 6. standings rank banks against banks
    st = ev.get("standings") or []
    types = {r["firm_id"]: r["type"] for r in st}
    checks.append(("FIRMS standings rank banks against banks",
                   bool(st) and all(types.get(b) == "bank" for b in banks)
                   and len({r["type"] for r in st}) >= 2))
    # 7. no negative cash unaccounted for at the close
    checks.append(("no negative cash balance unaccounted for at the close",
                   not ev.get("unaccounted_negative_cash") and ev.get("lending_funded", False)))
    if ev.get("unaccounted_negative_cash"):
        console.print(f"  negative cash not on a PB line: {ev['unaccounted_negative_cash']}")
    if not ev.get("lending_funded", True):
        console.print("  a bank's clearing account does not match its clients' drawn")
    for name, ok in checks:
        console.print(f"  [{'green' if ok else 'red'}]{'PASS' if ok else 'FAIL'}[/] {name}")
    return checks
