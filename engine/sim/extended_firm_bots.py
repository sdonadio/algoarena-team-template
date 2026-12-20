"""
sim/extended_firm_bots.py — the simulated cast of an extended-firms week
(M27 §27.14, teacher/season/global/week_a1.json).

    FloatInvestor     an insurer seat that invests the firm's float: it takes
                      the reserve backing from the treasury (`allocate`) and
                      buys a 5-year Treasury with it, and puts its own cash in
                      equities — so a catastrophe claim must be paid by
                      forced sales (CLAIM slices)
    LiabilityHedger   a seat that holds its firm's interest-rate hedge ratio
                      at `target_hr` with one bond (the matched insurer:
                      UST2Y; the hedged pension: UST30Y), funded from the
                      treasury when the firm's float sits there
    EquityAllocator   buys an equal-weight equity basket with `frac` of its
                      cash, then holds (the unhedged pension)
    LeveredLong       a multi-strategy pod that goes `lev` × its capital
                      long equities at `entry_tick` and holds — the risk_off
                      cuts or stops it
    FundAllocator     (a house agent, not a seat) the fund of funds' manager:
                      after the first period close it moves seat cash to the
                      treasury and subscribes to other teams' funds within the
                      20% cap

The firm-type decisions are the students' (TODO Level 13); these bots make
them crudely so the acceptance run exercises every mechanism.
"""

from __future__ import annotations

from typing import Any

import exchange.config as config
from shared.messages import FirmInstruction

from sim.bots import BOT_PRESETS, FirmSeatBot, SimBot

EQUITIES = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META")


def _firm(arena: Any, bot: SimBot) -> Any:
    return arena.server.firms.firm_of(bot.team_id)


async def _instruct(arena: Any, bot: SimBot, firm_id: str, action: str,
                    **params: Any) -> None:
    srv = arena.server
    await srv.firms.handle_instruction(bot.clients.get(0) or bot.client, FirmInstruction(
        firm_id=firm_id, action=action, params=params,
        request_id=f"{bot.team_id}:{srv.tick}:{action}"), bot.team_id)


async def _take_treasury(arena: Any, bot: SimBot, keep: float = 0.0) -> float:
    """allocate the firm's treasury cash (above `keep`) to this seat."""
    f = _firm(arena, bot)
    if f is None:
        return 0.0
    cash = float(f.treasury_by_ccy.get("USD", 0.0)) - keep
    if cash < 1_000:
        return 0.0
    amt = int(cash * 100) / 100
    await _instruct(arena, bot, f.id, "allocate", **{"from": "treasury",
                                                     "to": bot.team_id, "amount": amt})
    return amt


async def _buy(arena: Any, bot: SimBot, sym: str, qty: int) -> None:
    ask = arena.best_ask(sym)
    if ask and qty > 0:
        await arena.order(bot, sym, "buy", qty, ask * 1.002, "ioc")


async def _sell(arena: Any, bot: SimBot, sym: str, qty: int) -> None:
    bid = arena.best_bid(sym)
    if bid and qty > 0:
        await arena.order(bot, sym, "sell", qty, bid * 0.998, "ioc")


class FloatInvestor(FirmSeatBot, SimBot):
    """Insurer seat: the float into a 5-year bond, its own cash into equities."""

    preset = "float_investor"

    def __init__(self, team_id: str, cash: float = 100_000.0, bond: str = "UST5Y",
                 bond_frac: float = 0.95, eq_frac: float = 0.85, start: int = 30,
                 clip_bonds: int = 40, every: int = 3, sweep: int = 0,
                 **kw: Any) -> None:
        super().__init__(team_id, cash, **kw)
        self.bond, self.bond_frac, self.eq_frac = bond, bond_frac, eq_frac
        self.sweep = int(sweep)
        self.start, self.clip_bonds, self.every = start, clip_bonds, every
        self.bond_budget = 0.0
        self.eq_budget: float | None = None
        self.took = False

    async def act(self, arena: Any) -> None:
        srv = arena.server
        if srv.tick < self.start or srv.tick % self.every or self.portfolio.liquidated:
            return
        if not self.took:
            f = _firm(arena, self)
            if f is None or not (f.state.get("ins") or {}).get("setup"):
                return
            self.took = True
            self.bond_budget = await _take_treasury(arena, self) * self.bond_frac
            self.eq_budget = (self.portfolio.cash - self.bond_budget) * self.eq_frac
            return
        if self.sweep and not srv.tick % self.sweep:
            # The float keeps coming (premiums): invest it too.
            self.bond_budget += await _take_treasury(arena, self) * self.bond_frac
        spec = srv.specs.get(self.bond)
        if self.bond_budget > 0 and spec is not None:
            px = arena.best_ask(self.bond)
            if px:
                unit = px * spec.multiplier
                q = min(self.clip_bonds, int(self.bond_budget // unit))
                if q > 0:
                    # The budget falls by what was actually spent (an IOC
                    # clip may fill only partly against the dealer's depth).
                    before = self.portfolio.cash
                    await _buy(arena, self, self.bond, q)
                    self.bond_budget -= max(0.0, before - self.portfolio.cash)
                else:
                    self.bond_budget = 0.0
        elif self.eq_budget and self.eq_budget > 500:
            per = self.eq_budget / len(EQUITIES)
            for sym in EQUITIES:
                px = arena.best_ask(sym)
                if px:
                    await _buy(arena, self, sym, int(per // px))
            self.eq_budget = 0.0


class LiabilityHedger(FirmSeatBot, SimBot):
    """Holds the firm's rate hedge ratio at target_hr with one bond."""

    preset = "liability_hedger"

    def __init__(self, team_id: str, cash: float = 100_000.0, bond: str = "UST30Y",
                 target_hr: float = 0.8, band: float = 0.1, clip: int = 20,
                 every: int = 10, start: int = 30, take_float: bool = False,
                 **kw: Any) -> None:
        super().__init__(team_id, cash, **kw)
        self.bond, self.target_hr, self.band = bond, target_hr, band
        self.clip, self.every, self.start = clip, every, start
        self.take_float = take_float
        self.took = False
        self.hr_path: list[tuple[int, float]] = []

    async def act(self, arena: Any) -> None:
        srv = arena.server
        if srv.tick < self.start or srv.tick % self.every or self.portfolio.liquidated:
            return
        f = _firm(arena, self)
        if f is None:
            return
        ftype = srv.firms._type(f)
        key = "ins" if f.type == "insurer" else "pen"
        if not (f.state.get(key) or {}).get("setup"):
            return
        if self.take_float and not self.took:
            self.took = True
            await _take_treasury(arena, self)
            return
        ctx = srv.firms.context(f)
        ext = srv.firms.ext.get("extended")
        if ext is None:
            return
        d_a = float(ext.exposures(f)["dv01"])
        d_l = float(ftype.liability_dv01(f, ctx))
        if d_l <= 0:
            return
        hr = d_a / d_l
        self.hr_path.append((srv.tick, round(hr, 4)))
        spec = srv.specs.get(self.bond)
        from exchange.instruments import dv01_base
        unit = dv01_base(spec) if spec is not None else 0.0
        if unit <= 0:
            return
        need = int((self.target_hr * d_l - d_a) / unit)
        if hr < self.target_hr - self.band and need > 0:
            px = arena.best_ask(self.bond)
            cash = self.portfolio.cash - self.portfolio.starting_cash * config.MAINTENANCE_FRACTION
            if px:
                q = min(self.clip, need, int(max(0.0, cash) // (px * spec.multiplier)))
                await _buy(arena, self, self.bond, q)
        elif hr > self.target_hr + self.band and need < 0:
            q = min(self.clip, -need, max(0, self.position(self.bond)))
            await _sell(arena, self, self.bond, q)


class EquityAllocator(FirmSeatBot, SimBot):
    """An equal-weight equity basket with `frac` of its cash, then holds."""

    preset = "equity_allocator"

    def __init__(self, team_id: str, cash: float = 100_000.0, frac: float = 0.6,
                 start: int = 40, **kw: Any) -> None:
        super().__init__(team_id, cash, **kw)
        self.frac, self.start = frac, start
        self.done = False

    async def act(self, arena: Any) -> None:
        if self.done or arena.server.tick < self.start or self.portfolio.liquidated:
            return
        self.done = True
        per = self.portfolio.cash * self.frac / len(EQUITIES)
        for sym in EQUITIES:
            px = arena.best_ask(sym)
            if px:
                await _buy(arena, self, sym, int(per // px))


class LeveredLong(FirmSeatBot, SimBot):
    """A pod that goes `lev` × its net worth long equities at `entry_tick`."""

    preset = "levered_long"

    def __init__(self, team_id: str, cash: float = 100_000.0, lev: float = 3.0,
                 entry_tick: int = 1000, clips: int = 10, **kw: Any) -> None:
        super().__init__(team_id, cash, **kw)
        self.lev, self.entry_tick, self.clips = lev, entry_tick, clips
        self.left: dict[str, int] | None = None

    async def act(self, arena: Any) -> None:
        srv = arena.server
        if srv.tick < self.entry_tick or self.portfolio.liquidated:
            return
        if self.left is None:
            nw = self.portfolio.net_worth(srv.ref_prices, specs=srv.specs)
            per = self.lev * nw / len(EQUITIES)
            self.left = {s: int(per // arena.ref(s)) for s in EQUITIES if arena.ref(s) > 0}
        for sym, q in list(self.left.items()):
            if q <= 0:
                continue
            n = max(1, q // self.clips) if q > self.clips else q
            await _buy(arena, self, sym, n)
            self.left[sym] = q - n


class FundAllocator:
    """The fund of funds' manager (a house agent stepped after the bots):
    after the first period close, move one seat's spare cash to the treasury
    and subscribe to the other teams' funds — 15% of each target's NAV,
    under the 20% cap — once per period."""

    def __init__(self, firm_id: str, seat: str, targets_types=("hedge_fund",
                                                               "multi_strategy"),
                 share: float = 0.15) -> None:
        self.firm_id, self.seat = firm_id, seat
        self.types, self.share = tuple(targets_types), share
        self.client: Any = None
        self._due = False
        self.sent: list[tuple[int, str, float]] = []

    def on_firm_message(self, msg: Any) -> None:
        if (msg.type == "firm_event" and msg.event == "PERIOD_CLOSE"
                and msg.firm_id == self.firm_id):
            self._due = True

    async def step(self, arena: Any) -> None:
        if not self._due:
            return
        self._due = False
        srv = arena.server
        fof = srv.firms.firms.get(self.firm_id)
        p = srv.portfolios.get(self.seat)
        if fof is None or not fof.live or p is None:
            return
        spare = p.cash - p.starting_cash * config.MAINTENANCE_FRACTION * 2
        if spare > 5_000:
            await srv.firms.handle_instruction(self.client, FirmInstruction(
                firm_id=self.firm_id, action="allocate",
                params={"from": self.seat, "to": "treasury",
                        "amount": int(spare * 100) / 100},
                request_id=f"fofmgr:{srv.tick}:alloc"), self.seat)
        targets = sorted((f for f in srv.firms.firms.values()
                          if f.live and f.type in self.types
                          and not set(f.owner_team_ids) & set(fof.owner_team_ids)),
                         key=lambda f: f.id)
        ext = srv.firms.ext.get("extended")
        for t in targets:
            nav = max(0.0, t.balance_sheet.equity)
            have = ext.holding_value(fof.id, t) if ext is not None else 0.0
            want = self.share * nav - have
            cash = float(fof.treasury_by_ccy.get("USD", 0.0))
            amt = min(want, cash / max(1, len(targets)))
            if amt < 1_000:
                continue
            await srv.firms.handle_instruction(self.client, FirmInstruction(
                firm_id=self.firm_id, action="subscribe_fund",
                params={"target": t.id, "amount": int(amt * 100) / 100},
                request_id=f"fofmgr:{srv.tick}:{t.id}"), self.seat)
            self.sent.append((srv.tick, t.id, amt))


EXTENDED_PRESETS = {"float_investor": FloatInvestor, "liability_hedger": LiabilityHedger,
                    "equity_allocator": EquityAllocator, "levered_long": LeveredLong}
BOT_PRESETS.update(EXTENDED_PRESETS)


#: The §27.14 acceptance field (`desk=` names the roster team = the firm
#: incorporated by week_a1's `firms.incorporate`; desk "house" = the venue's
#: furniture). Two seats per firm.
EXTENDED_FIRMS_POPULATION: list[tuple[str, dict]] = [
    ("float_investor", {"team_id": "insf_1", "desk": "ins_float", "sweep": 60}),
    ("float_investor", {"team_id": "insf_2", "desk": "ins_float", "eq_frac": 0.9,
                        "start": 40}),
    ("liability_hedger", {"team_id": "insm_1", "desk": "ins_matched", "bond": "UST2Y",
                          "target_hr": 1.0, "take_float": True, "clip": 60}),
    ("noise", {"team_id": "insm_2", "desk": "ins_matched"}),
    ("liability_hedger", {"team_id": "penh_1", "desk": "pen_hedged", "bond": "UST30Y",
                          "target_hr": 0.8, "take_float": True, "clip": 30}),
    ("liability_hedger", {"team_id": "penh_2", "desk": "pen_hedged", "bond": "UST30Y",
                          "target_hr": 0.8, "clip": 30, "start": 35}),
    ("equity_allocator", {"team_id": "peni_1", "desk": "pen_indexed", "frac": 0.6}),
    ("noise", {"team_id": "peni_2", "desk": "pen_indexed"}),
    ("noise", {"team_id": "fof_1", "desk": "fof"}),
    ("noise", {"team_id": "fof_2", "desk": "fof"}),
    ("levered_long", {"team_id": "pod_stop", "desk": "pods", "lev": 3.6,
                      "entry_tick": 1100}),
    ("levered_long", {"team_id": "pod_cut", "desk": "pods", "lev": 1.7,
                      "entry_tick": 1100}),
    ("hedged_mm", {"team_id": "pod_mm", "desk": "pods"}),
    ("hedged_mm", {"team_id": "steady_mm_1", "desk": "steady"}),
    ("passive_mm", {"team_id": "steady_mm_2", "skew": 0.4, "desk": "steady"}),
    ("passive_mm", {"team_id": "mm_1", "skew": 0.4, "desk": "house"}),
    ("aggressive_mm", {"team_id": "mm_2", "desk": "house"}),
    ("bond_mm", {"team_id": "bond_mm", "desk": "house"}),
    ("curve_trader", {"team_id": "curve_trader", "desk": "house"}),
]


def attach(arena: Any, scenario: Any) -> None:
    """sim/arena.py, extended-firms weeks: the fund of funds' manager as a
    house agent (fed every FirmEvent, stepped after the bots)."""
    srv = arena.server
    from sim.arena import SimClient
    for f in list(srv.firms.firms.values()):
        if f.type != "fund_of_funds" or not f.live:
            continue
        seat = next((b for b in f.seats if b in srv.portfolios), f.seats[0])
        mgr = FundAllocator(f.id, seat)
        bot = next((b for b in arena.bots if b.team_id == seat), None)
        mgr.client = (bot.clients.get(0) if bot is not None else None) or SimClient()
        srv.firms.listeners.append(lambda _s, msg, _m=mgr: _m.on_firm_message(msg))
        arena.house_agents.append(mgr)
