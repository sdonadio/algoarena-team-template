"""
sim/pc_bots.py — private-capital participants for the simulator (M20 §20.10).

House bots (in-process SimBots, metered on the house quota like their
trader/flow_bots.py twins on a live venue):

    PCLimitedPartner  commits at fundraising (the scenario's `commitments`),
                      funds its calls early with `fund_call`, and under
                      `lp_panic` sells mult × 5% of its LP units at a discount
                      d = 0.10 + 0.4 × panic (the denominator effect)
    SecondaryBuyer    a house secondaries fund: bids NAV × (1 − d_min) for LP
                      units whose uncalled commitment it can fund, and takes
                      the anchor allocations it is offered in an IPO exit

And the simulator's stand-in for a student GP, PCGeneralPartner — not a
seat: it drives a PC firm's instructions through the real handler from the
firm's fund seat (the policy a Level 11 team would write): call before
investing, invest in each private_deal, accept the private_exit by IPO with
the secondaries fund as anchor, sell the listed stake once the lockup
expires, and distribute every exit's proceeds by the next period close.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

import exchange.config as config
from shared.messages import FirmInstruction, IPOSubscribe
from sim.bots import SimBot

if TYPE_CHECKING:
    from sim.arena import HeadlessArena

LP_IDS = ("house_pc_lp1", "house_pc_lp2")
SECONDARY_ID = "house_pc_secondary"
HOUSE_IDS = LP_IDS + (SECONDARY_ID,)


def _ext(arena: "HeadlessArena") -> Any:
    return arena.server.firms.ext.get("private_capital")


async def _instruct(arena: "HeadlessArena", bot_id: str, client: Any, firm_id: str,
                    action: str, **params: Any) -> None:
    await arena.server.firms.handle_instruction(
        client, FirmInstruction(firm_id=firm_id, action=action, params=params),
        bot_id)


class PCLimitedPartner(SimBot):
    """A house LP of the private capital funds."""

    preset = "pc_lp"
    role = "trader"
    house = True

    def __init__(self, team_id: str, cash: float = 100_000.0,
                 sell_every: int = 20, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.sell_every = sell_every
        self.sold: dict[str, int] = {}        # LP symbol → units offered so far

    async def act(self, arena: "HeadlessArena") -> None:
        ext = _ext(arena)
        if ext is None or not ext.active:
            return
        tick = arena.server.tick
        from exchange.firm_types.private_capital import pc
        for firm in ext.pc_firms():
            if ext.open_calls(firm, self.team_id) and self.team_id not in ext.defaults:
                await _instruct(arena, self.team_id, self.client, firm.id, "fund_call")
            frac = ext.panic_sell_fraction()
            sym = pc(firm).get("lp_symbol")
            if not frac or sym not in arena.server.books or tick % self.sell_every:
                continue
            held = self.portfolio.positions.get(sym, 0)
            target = int(math.floor(frac * float(pc(firm).get("lp_units0") or 0) / 2))
            offer = min(held, target - self.sold.get(sym, 0))
            if offer <= 0:
                continue
            nav = ext.lp_nav_per_unit(firm)
            if nav <= 0.01:
                continue
            px = round(nav * (1.0 - ext.panic_discount()), 2)
            await arena.order(self, sym, "sell", min(offer, config.MAX_ORDER_SIZE), px)
            self.sold[sym] = self.sold.get(sym, 0) + min(offer, config.MAX_ORDER_SIZE)


class SecondaryBuyer(SimBot):
    """A house secondaries fund (and the IPO anchor investor)."""

    preset = "pc_secondary"
    role = "trader"
    house = True

    def __init__(self, team_id: str, cash: float = 6_000_000.0,
                 d_min: float = 0.15, max_units: int = 300, requote_every: int = 10,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.d_min = d_min
        self.max_units = max_units
        self.requote_every = requote_every
        self.anchored: set[str] = set()

    async def act(self, arena: "HeadlessArena") -> None:
        ext = _ext(arena)
        if ext is None or not ext.active:
            return
        srv = arena.server
        for deal in list(srv.ipos.values()):           # anchor offers (§20.6)
            if deal.state == "open" and self.team_id in deal.anchors \
                    and deal.symbol not in self.anchored:
                self.anchored.add(deal.symbol)
                await srv._handle_ipo_subscribe(self.client, IPOSubscribe(
                    team_id=self.team_id, symbol=deal.symbol,
                    quantity=int(deal.anchors[self.team_id][0]), anchor=True),
                    self.team_id)
        if srv.tick % self.requote_every:
            return
        from exchange.firm_types.private_capital import pc
        for firm in ext.pc_firms():
            sym = pc(firm).get("lp_symbol")
            if sym not in srv.books:
                continue
            arena.cancel_all(self, sym)
            nav = ext.lp_nav_per_unit(firm)
            if nav <= 1.0:
                continue
            bid = round(nav * (1.0 - self.d_min), 2)
            upu = ext.type.uncalled_per_unit(firm)
            held = self.portfolio.positions.get(sym, 0)
            room = self.max_units - held
            # Only units whose remaining calls it can fund out of free cash.
            afford = int(max(0.0, self.portfolio.cash * 0.5) // (bid + upu))
            qty = min(room, afford, config.MAX_ORDER_SIZE)
            if qty > 0:
                await arena.order(self, sym, "buy", qty, bid)


class PCGeneralPartner:
    """The simulator's GP policy for one PC firm (not a seat, no portfolio).

    Acts through the firm's fund seat: every instruction goes through the
    real FirmEngine handler, every order through the real order path.
    """

    def __init__(self, firm_id: str, *, deal_share: float = 0.25,
                 anchor_share: float = 0.30, fee_buffer: float = 0.03,
                 exit_pct: float = 0.5) -> None:
        self.firm_id = firm_id
        self.deal_share = deal_share          # of committed capital per deal
        self.anchor_share = anchor_share      # of the IPO's shares for the anchor
        self.fee_buffer = fee_buffer          # of committed capital kept for fees
        self.exit_pct = exit_pct
        self.planned: dict[str, float] = {}   # company → amount to invest
        self.done: set[str] = set()
        self.exited: set[str] = set()
        self.log: list[tuple[int, str, str]] = []

    def _seat(self, arena: "HeadlessArena") -> Any:
        from exchange.firm_types.private_capital import pc
        firm = arena.server.firms.firms.get(self.firm_id)
        sid = pc(firm).get("fund_seat") if firm else None
        return next((b for b in arena.bots if b.team_id == sid), None)

    async def _do(self, arena: "HeadlessArena", seat: Any, action: str,
                  **params: Any) -> None:
        await _instruct(arena, seat.team_id, seat.client, self.firm_id, action, **params)
        self.log.append((arena.server.tick, action, repr(params)))

    async def act(self, arena: "HeadlessArena") -> None:
        ext = _ext(arena)
        if ext is None or not ext.active:
            return
        srv = arena.server
        firm = srv.firms.firms.get(self.firm_id)
        seat = self._seat(arena)
        if firm is None or not firm.live or seat is None:
            return
        from exchange.firm_types.private_capital import pc
        st = pc(firm)
        tick = srv.tick
        committed = float(st.get("committed") or 0.0)
        treasury = float(firm.treasury_by_ccy.get("USD", 0.0))
        free = treasury - float(st.get("accrued_fees") or 0.0)
        open_calls = any(c.get("status") == "open" for c in st.get("calls") or [])
        # 1. Deals: call first, invest once the cash is in (no overdraft).
        for company, deal in ext.deals.items():
            if company in self.done or not ext.type.in_investment_period(firm):
                continue
            room = ext.deal_room(company)
            if room is None:
                continue
            want = self.planned.setdefault(
                company, min(room, self.deal_share * committed))
            need = want + self.fee_buffer * committed - free
            if need > 1.0 and not open_calls:
                await self._do(arena, seat, "call",
                               amount=min(need, float(st.get("uncalled") or 0.0)))
                return
            if free >= want and want > 0:
                await self._do(arena, seat, "invest", company=company,
                               amount=min(want, room))
                self.done.add(company)
                return
        # 2. Exit offers: an IPO with the secondaries fund as anchor.
        for company, offer in list(ext.exit_offers.items()):
            if company in self.exited or company not in (st.get("holdings") or {}):
                continue
            if offer.get("route") == "ipo" and ext.can_ipo(company):
                plan = ext.ipo_plan(firm, company, self.exit_pct)
                anchors = {SECONDARY_ID: int(plan["deal_shares"] * self.anchor_share)}
                await self._do(arena, seat, "exit", company=company, route="ipo",
                               pct=self.exit_pct, anchors=anchors)
            elif offer.get("route") == "ipo":
                # Another fund filed the IPO: sell half to a strategic buyer
                # now (control premium) and float the rest with the listing.
                await self._do(arena, seat, "exit", company=company,
                               route="trade_sale", pct=self.exit_pct)
            elif offer.get("route") == "trade_sale":
                await self._do(arena, seat, "exit", company=company,
                               route="trade_sale", pct=float(offer.get("pct", 1.0)))
            self.exited.add(company)
        # 3. After the lockup: sell the listed stake into the book.
        for sym, rec in (st.get("listed") or {}).items():
            if int(rec.get("qty", 0)) <= 0 or tick < int(rec.get("until_tick", 0)):
                continue
            if tick % 5:
                continue
            locked, _until = ext.locked_qty(seat.team_id, sym)
            if locked:
                continue
            bid = arena.best_bid(sym)
            ref = arena.ref(sym)
            px = round(max(0.01, (bid or ref * 0.99)), 2)
            qty = min(int(rec["qty"]), 200)
            await arena.order(seat, sym, "sell", qty, px)
        # 4. Distribute exit proceeds (keep a fee buffer).
        undistributed = sum(max(0.0, float(e.get("proceeds", 0)) - float(
            e.get("distributed", 0))) for e in st.get("exits") or [])
        keep = self.fee_buffer * committed * 0.5
        amount = min(undistributed, free - keep)
        if undistributed > 1000 and amount > 1000 and tick % 10 == 0:
            await self._do(arena, seat, "distribute", amount=round(amount, 2))


def house_bots(scenario: Any) -> list[SimBot]:
    """The house PC bots a private-capital week adds to the population."""
    terms = (((getattr(scenario, "firms", None) or {}).get("types") or {})
             .get("private_capital") or {})
    lps = [lp for lp in (terms.get("commitments") or {}) if lp] or list(LP_IDS)
    bots: list[SimBot] = [PCLimitedPartner(lp, cash=100_000.0) for lp in lps]
    bots.append(SecondaryBuyer(SECONDARY_ID))
    return bots
