"""
sim/combo_bots.py — simulated participants for spread weeks (M27 §27.4,
§27.5, §27.14).

Re-exported by sim/bots.py (BOT_PRESETS, COMBO_POPULATION):

* ComboMarketMaker  ("combo_mm", house) — rests a two-sided quote in every
  combo book around its net mark (Σ ratio × leg mark) ∓ a half-spread per
  leg class, so a spread trader has combo liquidity to cross.
* ComboSpreadTrader ("combo_trader") — trades the spreads as one order:
  crosses the combo book when it has the size (combo vs combo) and otherwise
  sends an IOC at the implied touch plus a little slack, which the venue
  fills against the outright books (implied out) or not at all.
* CallWriter        ("call_writer") — sells deep in-the-money AAPL calls early
  in the block and holds them: the short who gets assigned.
* EarlyExerciser    ("early_exerciser") — buys those calls and, two ticks
  before the announced AAPL dividend, exercises them when the dividend beats
  the interest on the strike plus the put (time) value it gives up — the
  §27.5 rule (exchange/early_exercise.py:exercise_before_dividend).

All four speak protocol 4 (the arena sets it). Combo orders bypass
HeadlessArena.order (which floors prices at a cent — a combo's net can be
negative) and go straight to the venue's order path. Network-free.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any

import plugins.instruments.combo as cmb
import plugins.instruments.options as opt
from shared.messages import ExerciseRequest, PlaceOrder
from sim.bots import SimBot

if TYPE_CHECKING:
    from sim.arena import HeadlessArena

FLAG = "combos_enabled"
EE_FLAG = "early_exercise_enabled"
#: Half-spread (net price units) per leg class for the combo maker.
HALF: dict[str, float] = {"future": 0.03, "bond": 0.25, "option": 0.15}


def combos(arena: "HeadlessArena") -> list[str]:
    """Listed combo symbols (listing order)."""
    eng = getattr(arena.server, "combos", None)
    return list(eng.specs) if eng is not None and eng.active else []


async def combo_order(arena: "HeadlessArena", bot: SimBot, sym: str, side: str,
                      qty: int, price: float, otype: str = "limit") -> None:
    """A combo order through the venue's real order path (net price)."""
    srv = arena.server
    tick = srv.combos.specs[sym].tick_size
    px = cmb.snap(price, tick)
    await srv._handle_place_order(bot.client, PlaceOrder(
        team_id=bot.team_id, symbol=sym, side=side, order_type=otype,
        price=round(px, 6), quantity=int(qty)), bot.team_id)


def cancel_combos(arena: "HeadlessArena", bot: SimBot, sym: str) -> int:
    book = arena.server.combos.books.get(sym)
    return book.cancel_team_orders(bot.team_id) if book is not None else 0


def deep_itm_call(arena: "HeadlessArena", und: str = "AAPL") -> str | None:
    """The lowest-strike call of the longest listed expiry on `und`."""
    srv = arena.server
    calls = [s for s in srv.books
             if srv.specs[s].asset_class == "option" and srv.specs[s].underlying == und
             and opt.parse_right(srv.specs[s].params["right"])]
    if not calls:
        return None
    last = max(int(srv.specs[s].expiry_day or 0) for s in calls)
    calls = [s for s in calls if int(srv.specs[s].expiry_day or 0) == last]
    return min(calls, key=lambda s: float(srv.specs[s].params["strike"]))


def session_tick(arena: "HeadlessArena") -> int:
    srv = arena.server
    return int(srv.tick - srv.session_open_tick)


class ComboMarketMaker(SimBot):
    """House maker in every combo book (rests both sides, inventory-capped)."""

    preset = "combo_mm"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 20_000_000.0, size: int = 5,
                 requote_every: int = 10, max_spreads: int = 40, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.size = size
        self.requote_every = requote_every
        self.max_spreads = max_spreads

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG) or arena.server.tick % self.requote_every:
            return
        eng = arena.server.combos
        for sym in combos(arena):
            cancel_combos(arena, self, sym)
            legs = eng.legs[sym]
            mark = eng.net_mark(sym)
            half = HALF.get(eng.specs[sym].params.get("leg_class", ""), 0.05)
            first, r = legs[0]
            inv = self.position(first) // max(1, abs(r)) * (1 if r > 0 else -1)
            if inv < self.max_spreads:
                await combo_order(arena, self, sym, "buy", self.size, mark - half)
            if inv > -self.max_spreads:
                await combo_order(arena, self, sym, "sell", self.size, mark + half)


class ComboSpreadTrader(SimBot):
    """Trades spreads as one order — crosses the combo book or implies out."""

    preset = "combo_trader"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 5_000_000.0, every: int = 7,
                 slack: float = 0.02, max_spreads: int = 30, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.every = every
        self.slack = slack
        self.max_spreads = max_spreads
        self.rng = random.Random(f"combo:{team_id}")
        self.sent = {"cross": 0, "implied": 0}

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG) or arena.server.tick % self.every:
            return
        syms = combos(arena)
        if not syms:
            return
        eng = arena.server.combos
        sym = syms[(arena.server.tick // self.every) % len(syms)]
        side = "buy" if self.rng.random() < 0.5 else "sell"
        first, r = eng.legs[sym][0]
        inv = self.position(first) // max(1, abs(r)) * (1 if r > 0 else -1)
        if (side == "buy" and inv >= self.max_spreads) or (
                side == "sell" and inv <= -self.max_spreads):
            side = "sell" if side == "buy" else "buy"
        qty = 1 + self.rng.randrange(3)
        book = eng.books[sym]
        off = eng.offset[sym]
        touch = book.best_ask() if side == "buy" else book.best_bid()
        mode = self.rng.random()
        if touch is not None and mode < 0.6:
            # Combo vs combo: cross the maker's resting quote.
            self.sent["cross"] += 1
            await combo_order(arena, self, sym, side, qty, cmb.from_book(touch, off), "ioc")
            return
        ib, ia = eng.implied_touch(sym)
        ref = ia if side == "buy" else ib
        if ref is None:
            return
        slack = self.slack * (8 if eng.specs[sym].params.get("leg_class") == "bond" else 1)
        px = ref + slack if side == "buy" else ref - slack
        self.sent["implied"] += 1
        # An IOC the combo book cannot fill legs into the outright books
        # (all or none); a market order sometimes, to exercise that path.
        otype = "market" if mode > 0.95 else "ioc"
        await combo_order(arena, self, sym, side, qty, px, otype)


class CallWriter(SimBot):
    """Sells deep ITM AAPL calls early and holds them (the assigned short)."""

    preset = "call_writer"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 3_000_000.0, contracts: int = 12,
                 at_tick: int = 10, underlying: str = "AAPL", **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.contracts = contracts
        self.at_tick = at_tick
        self.underlying = underlying
        self.symbol: str | None = None

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("options_enabled"):
            return
        t = session_tick(arena)
        if t != self.at_tick:
            return
        self.symbol = deep_itm_call(arena, self.underlying)
        if self.symbol is None:
            return
        srv = arena.server
        mark = float(srv.ref_prices.get(self.symbol) or 0.0)
        if mark <= 0:
            return
        await arena.order(self, self.symbol, "sell", self.contracts, mark + 0.10, "limit")


class EarlyExerciser(SimBot):
    """Buys deep ITM calls; exercises them just before the ex-dividend tick
    when the §27.5 rule says so."""

    preset = "early_exerciser"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 3_000_000.0, contracts: int = 10,
                 buy_tick: int = 15, lead: int = 2, underlying: str = "AAPL",
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.contracts = contracts
        self.buy_tick = buy_tick
        self.lead = lead
        self.underlying = underlying
        self.symbol: str | None = None
        self.decisions: list[dict[str, Any]] = []

    def _dividend(self, arena: "HeadlessArena") -> tuple[int, float] | None:
        for ev in arena.server.calendar.events:
            if ev.kind == "dividend" and ev.symbol == self.underlying and not ev.fired:
                return int(ev.tick), float(ev.amount_per_share)
        return None

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("options_enabled"):
            return
        srv = arena.server
        t = session_tick(arena)
        if t == self.buy_tick:
            self.symbol = deep_itm_call(arena, self.underlying)
            if self.symbol is None:
                return
            book = srv.books.get(self.symbol)
            ask = book.best_ask() if book is not None else None
            if ask:
                await arena.order(self, self.symbol, "buy", self.contracts, ask, "ioc")
            return
        div = self._dividend(arena)
        if self.symbol is None or div is None or t != div[0] - self.lead:
            return
        held = self.position(self.symbol)
        if held <= 0:
            return
        from exchange.early_exercise import exercise_before_dividend, interest_on_strike
        x = srv.options.inputs(self.symbol)
        S, K, T, r, sigma = x["S"], x["K"], x["T"], x["r"], x["sigma"]
        tau_days = T * 252.0
        put = opt.bsm_price(S, K, max(T, 1e-6), r, 0.0, sigma, "put") if S > 0 else 0.0
        go = exercise_before_dividend(S, K, div[1], r, tau_days, time_value=put)
        self.decisions.append({"tick": t, "symbol": self.symbol, "S": round(S, 4),
                               "K": K, "D": div[1], "interest": round(
                                   interest_on_strike(K, r, tau_days), 4),
                               "put": round(put, 4), "exercise": go,
                               "dividend_tick": div[0]})
        if not go or not arena.allows(EE_FLAG):
            return
        await srv._handle_exercise_request(bot_ws(self), ExerciseRequest(
            symbol=self.symbol, quantity=held, request_id=f"ee-{t}"), self.team_id)


def bot_ws(bot: SimBot) -> Any:
    return bot.client


#: Added to the field automatically when the week has combos_enabled /
#: early_exercise_enabled (§27.11).
COMBO_POPULATION: list[tuple[str, dict]] = [
    ("combo_mm", {"team_id": "house_combo_mm"}),
    ("combo_trader", {"team_id": "combo_trader_1"}),
    ("combo_trader", {"team_id": "combo_trader_2", "every": 11}),
]
EXERCISE_POPULATION: list[tuple[str, dict]] = [
    ("call_writer", {"team_id": "call_writer"}),
    ("early_exerciser", {"team_id": "early_exerciser"}),
]
#: The combo maker is the venue's furniture for the run.
COMBO_HOUSE_IDS: tuple[str, ...] = ("house_combo_mm",)
#: Presets that speak protocol 4 (combo prints, ExerciseNotice).
COMBO_PROTOCOL4: frozenset[str] = frozenset({"combo_mm", "combo_trader",
                                             "call_writer", "early_exerciser"})

COMBO_PRESETS: dict[str, Any] = {
    "combo_mm": ComboMarketMaker, "combo_trader": ComboSpreadTrader,
    "call_writer": CallWriter, "early_exerciser": EarlyExerciser,
}

import sys as _sys  # noqa: E402

_bots = _sys.modules.get("sim.bots")
if _bots is not None and hasattr(_bots, "BOT_PRESETS"):
    _bots.BOT_PRESETS.update(COMBO_PRESETS)
