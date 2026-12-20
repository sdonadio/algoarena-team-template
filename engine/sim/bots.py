"""
sim/bots.py — bot presets for the season simulator.

These are NOT student code and are deliberately simple: each one is a clean
caricature of a real participant so the report can attribute P&L to a
behaviour ("passive MM", "momentum", "shock predictor") rather than to an
implementation detail.

Every bot implements:
    async def act(self, arena) -> None

and reads market data off the arena (books, reference prices, history).
Orders go through arena.order(), i.e. the real risk-checked entry path.
"""

from __future__ import annotations

import random
import statistics
from typing import TYPE_CHECKING, Any, Callable

import exchange.config as config

if TYPE_CHECKING:
    from exchange.server import Portfolio
    from sim.arena import HeadlessArena, ScheduledShock, SimClient


# ---------------------------------------------------------------------------
# Firm weeks (M17 §17.11)
# ---------------------------------------------------------------------------

class FirmSeatBot:
    """Mixin: a SimBot that receives its firm's FirmState / FirmEvent
    in-process (sim/arena.py:_attach_firms routes them by seat). Keeps the
    last state and the events; subclasses override the hooks to react."""

    firm_state: dict | None = None

    def on_firm_state(self, state: dict) -> None:
        self.firm_state = state

    def on_firm_event(self, event: str, message: str, data: dict) -> None:
        log = self.__dict__.setdefault("firm_event_log", [])
        log.append((event, message, data))
        del log[:-200]


# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------

class SimBot:
    """Base class for every simulated participant."""

    preset: str = "base"
    role: str = "trader"
    #: Attach this bot to EVERY venue in a multi-venue arena (brokers already
    #: are; set this on bots that need to see all venues at once).
    all_venues: bool = False

    def __init__(
        self,
        team_id: str,
        cash: float = 100_000.0,
        symbols: list[str] | None = None,
        level: int = 6,
        **kwargs: Any,
    ) -> None:
        self.team_id = team_id
        self.cash = cash
        self.level = level
        self._symbols = symbols
        self.errors: list[str] = []
        # Filled in by HeadlessArena._attach_bots()
        self.portfolio: "Portfolio" = None      # type: ignore[assignment]
        self.client: "SimClient" = None         # type: ignore[assignment]
        self.arena: "HeadlessArena" = None      # type: ignore[assignment]
        # Venue membership. Single-venue arenas leave this at [0]; the arena
        # re-points `portfolio`/`client` at the venue it is calling act() for.
        self.venues: list[int] = [0]
        self.portfolios: dict[int, "Portfolio"] = {}
        self.clients: dict[int, "SimClient"] = {}
        self.config = kwargs

    # -- helpers ------------------------------------------------------

    @property
    def act_venues(self) -> list[int]:
        """Venues this bot's act() is called for (see CrossVenueArbitrageur)."""
        return self.venues

    def symbols(self, arena: "HeadlessArena") -> list[str]:
        return self._symbols if self._symbols is not None else arena.symbols

    def position(self, symbol: str) -> int:
        return self.portfolio.positions.get(symbol, 0)

    def centre(self, arena: "HeadlessArena", symbol: str) -> float:
        """The price this bot quotes around.

        A market maker present on several venues has ONE pricing brain — its
        external feed — and N execution gateways, exactly as
        broker/broker.py's `_run_all_venues` shares its price dicts. So on
        multiple venues it quotes off the shared anchor rather than each
        venue's own endogenous reference, which is what stops the venues
        drifting apart in the first place.

        With `split_brain` the shared reference is taken away and each venue
        is quoted off its own endogenous price — what the live broker falls
        back to when it has no external feed (`state.exchange_prices`). That
        is the configuration in which venues were observed drifting tens of
        percent apart, and therefore the one where an arbitrageur earns its keep.
        """
        if len(self.venues) > 1 and not getattr(arena, "split_brain", False):
            return arena.anchor(symbol)
        return arena.ref(symbol)

    async def act(self, arena: "HeadlessArena") -> None:
        """Do this tick's work. Overridden by every preset."""
        raise NotImplementedError

    def ipo_indication(self, deal: dict[str, Any],
                       cash: float) -> tuple[int, float] | None:
        """Primary-market participation: (quantity, max_price) or None.

        Called once per open deal with the PUBLIC deal dict (symbol, shares,
        offer_range, window) and this bot's live cash on the issuing venue.
        The default participant passes — exactly like a student template
        whose on_ipo is still a TODO.
        """
        return None


# ---------------------------------------------------------------------------
# Market makers
# ---------------------------------------------------------------------------

class PassiveMarketMaker(SimBot):
    """Two-sided post-only quotes around the mid, with optional inventory skew.

    Post-only means it never pays the taker fee: its entire edge is the
    spread it captures plus the maker rebate. This is the bot that shows
    whether market making is survivable at the current fee schedule.
    """

    preset = "passive_mm"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 250_000.0,
                 half_spread: float = 0.0025, quote_size: int = 25,
                 requote_every: int = 5, skew: float = 0.0,
                 max_inventory: int = 300, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.half_spread = half_spread
        self.quote_size = quote_size
        self.requote_every = requote_every
        self.skew = skew
        self.max_inventory = max_inventory

    def ipo_indication(self, deal: dict[str, Any],
                       cash: float) -> tuple[int, float] | None:
        # A market maker wants opening inventory in the new name — nobody
        # else has any, and the first desk quoting it earns the wide spread.
        # Modest size at the midpoint: this is stock to quote, not a bet.
        if deal.get("kind", "equity") != "equity":
            return None       # M13: a deal tranche is not stock to quote
        lo, hi = deal["offer_range"]
        mid = (lo + hi) / 2
        qty = min(deal["shares"] // 20, int(cash * 0.10 / mid)) if mid > 0 else 0
        return (qty, mid) if qty > 0 else None

    async def act(self, arena: "HeadlessArena") -> None:
        if arena.server.tick % self.requote_every:
            return
        arena.cancel_all(self)
        for sym in self.symbols(arena):
            # Anchor on the reference price, not the book mid: a real broker
            # quotes off its external feed (see broker/broker.py). Anchoring
            # on the mid would be self-referential — the MM's own quotes ARE
            # the mid — and would leave it quoting stale prices through news.
            mid = self.centre(arena, sym)
            if mid <= 0:
                continue
            pos = self.position(sym)
            # Inventory skew, measured in half-spreads: at full inventory the
            # whole quote shifts by `skew` half-spreads against the position,
            # so the reducing side fills first. Scaling by the half-spread
            # (not by price) is what keeps the quote from crossing.
            shift = 0.0
            if self.skew and self.max_inventory:
                shift = (-self.skew * (pos / self.max_inventory)
                         * self.half_spread * mid)
            centre = mid + shift
            bid = centre * (1 - self.half_spread)
            ask = centre * (1 + self.half_spread)
            # Post-only is a later-week unlock; fall back to plain limits
            # while it is gated, exactly as a student bot would have to.
            otype = "post_only" if arena.allows("post_only_allowed") else "limit"
            if pos < self.max_inventory:
                await arena.order(self, sym, "buy", self.quote_size, bid, otype)
            if pos > -self.max_inventory:
                await arena.order(self, sym, "sell", self.quote_size, ask, otype)


class AggressiveMarketMaker(PassiveMarketMaker):
    """Tight two-sided quotes as plain limit orders.

    Because the orders are not post-only they sometimes cross and pay the
    taker fee — the classic "requoting into the spread" mistake the realism
    review observed in the default broker.
    """

    preset = "aggressive_mm"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 250_000.0,
                 half_spread: float = 0.0008, quote_size: int = 40,
                 requote_every: int = 2, **kwargs: Any) -> None:
        super().__init__(team_id, cash, half_spread=half_spread,
                         quote_size=quote_size, requote_every=requote_every,
                         **kwargs)

    async def act(self, arena: "HeadlessArena") -> None:
        if arena.server.tick % self.requote_every:
            return
        arena.cancel_all(self)
        for sym in self.symbols(arena):
            mid = self.centre(arena, sym)
            if mid <= 0:
                continue
            pos = self.position(sym)
            if pos < self.max_inventory:
                await arena.order(self, sym, "buy", self.quote_size,
                                  mid * (1 - self.half_spread))
            if pos > -self.max_inventory:
                await arena.order(self, sym, "sell", self.quote_size,
                                  mid * (1 + self.half_spread))


class HedgedMarketMaker(PassiveMarketMaker):
    """A passive market maker that hedges its inventory with the index future.

    The whole point of ARENA-10 (week 9): a market maker accumulates a basket
    of single names simply by doing its job, and until now the only way to cut
    that directional risk was to stop quoting. Selling the index against the
    book keeps the spread income and sheds most of the beta — leaving only the
    residual (idiosyncratic) risk, which is what a market maker should be paid
    for taking.

    Hedge sizing: target a futures position that offsets the dollar delta of
    the equity book. `hedge_ratio` scales it, so 0.0 reproduces the unhedged
    market maker exactly and 1.0 is a full delta hedge.
    """

    preset = "hedged_mm"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 250_000.0,
                 hedge_symbol: str = "ARENA10", hedge_ratio: float = 1.0,
                 hedge_every: int = 10, hedge_tolerance: int = 15,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.hedge_symbol = hedge_symbol
        self.hedge_ratio = hedge_ratio
        self.hedge_every = hedge_every
        self.hedge_tolerance = hedge_tolerance

    def quote_symbols(self, arena: "HeadlessArena") -> list[str]:
        """Names to make markets in — never the hedge instrument itself."""
        return [s for s in self.symbols(arena) if s != self.hedge_symbol]

    def equity_delta(self, arena: "HeadlessArena") -> float:
        """Dollar delta of the cash-equity book."""
        return sum(
            self.position(sym) * arena.ref(sym)
            for sym in self.quote_symbols(arena)
        )

    async def act(self, arena: "HeadlessArena") -> None:
        # Quote exactly like the passive market maker, minus the future.
        original = self._symbols
        self._symbols = self.quote_symbols(arena)
        try:
            await super().act(arena)
        finally:
            self._symbols = original

        if not self.hedge_ratio or self.hedge_symbol not in arena.symbols:
            return
        if arena.server.tick % self.hedge_every:
            return
        if not arena.allows("futures_enabled"):
            return

        index = arena.ref(self.hedge_symbol)
        if index <= 0:
            return
        # Short the index against a long book, and vice versa.
        want = int(round(-self.equity_delta(arena) * self.hedge_ratio / index))
        gap = want - self.position(self.hedge_symbol)
        if abs(gap) < self.hedge_tolerance:
            return
        side = "buy" if gap > 0 else "sell"
        ref = (arena.best_ask(self.hedge_symbol) if side == "buy"
               else arena.best_bid(self.hedge_symbol))
        if ref:
            await arena.order(self, self.hedge_symbol, side, abs(gap), ref, "ioc")


# ---------------------------------------------------------------------------
# Directional traders
# ---------------------------------------------------------------------------

class MomentumTrader(SimBot):
    """Moving-average crossover: buy when fast MA > slow MA, else sell."""

    preset = "momentum"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 100_000.0,
                 fast: int = 10, slow: int = 40, size: int = 20,
                 max_position: int = 200, every: int = 10,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.fast = fast
        self.slow = slow
        self.size = size
        self.max_position = max_position
        # A real (student) strategy evaluates on a cadence and trades the
        # CROSSING, not the state. The old preset re-bought every tick a
        # crossover persisted — ~3 fills/tick across 10 symbols, a fee
        # donation machine that distorted every balance reading.
        self.every = every
        self._last_sig: dict[str, int] = {}

    async def act(self, arena: "HeadlessArena") -> None:
        if arena.server.tick % self.every:
            return
        for sym in self.symbols(arena):
            h = arena.prices(sym)
            if len(h) < self.slow:
                continue
            fast = sum(h[-self.fast:]) / self.fast
            slow = sum(h[-self.slow:]) / self.slow
            sig = 1 if fast > slow * 1.0002 else (
                -1 if fast < slow * 0.9998 else 0)
            prev = self._last_sig.get(sym, 0)
            if sig == 0 or sig == prev:
                continue                      # no NEW information — hold
            self._last_sig[sym] = sig
            pos = self.position(sym)
            if sig > 0 and pos < self.max_position:
                ask = arena.best_ask(sym)
                if ask:
                    await arena.order(self, sym, "buy", self.size, ask, "ioc")
            elif sig < 0 and pos > -self.max_position:
                bid = arena.best_bid(sym)
                if bid:
                    await arena.order(self, sym, "sell", self.size, bid, "ioc")


class MeanReversionTrader(SimBot):
    """Z-score reversion: sell rich, buy cheap, relative to a rolling window."""

    preset = "mean_reversion"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 100_000.0,
                 window: int = 60, entry_z: float = 1.5, exit_z: float = 0.3,
                 size: int = 20, max_position: int = 200, every: int = 10,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.window = window
        self.entry_z = entry_z
        self.exit_z = exit_z
        self.size = size
        self.max_position = max_position
        # Same recalibration as MomentumTrader: evaluate on a cadence, enter
        # once per threshold crossing, exit when the z-score reverts — the
        # old preset re-entered every tick |z| stayed elevated.
        self.every = every
        self._in_pos: dict[str, int] = {}     # symbol → held direction

    async def act(self, arena: "HeadlessArena") -> None:
        if arena.server.tick % self.every:
            return
        for sym in self.symbols(arena):
            h = arena.prices(sym)
            if len(h) < self.window:
                continue
            w = h[-self.window:]
            mean = sum(w) / len(w)
            sd = statistics.pstdev(w)
            if sd <= 0:
                continue
            z = (w[-1] - mean) / sd
            pos = self.position(sym)
            held = self._in_pos.get(sym, 0)
            if held and abs(z) <= self.exit_z and pos:
                # Reverted — take the trade off.
                side = "sell" if pos > 0 else "buy"
                ref = arena.best_bid(sym) if side == "sell" else arena.best_ask(sym)
                if ref:
                    await arena.order(self, sym, side, abs(pos), ref, "ioc")
                self._in_pos[sym] = 0
            elif not held and z < -self.entry_z and pos < self.max_position:
                ask = arena.best_ask(sym)
                if ask:
                    await arena.order(self, sym, "buy", self.size, ask, "ioc")
                    self._in_pos[sym] = 1
            elif not held and z > self.entry_z and pos > -self.max_position:
                bid = arena.best_bid(sym)
                if bid:
                    await arena.order(self, sym, "sell", self.size, bid, "ioc")
                    self._in_pos[sym] = -1


class NoiseTrader(SimBot):
    """Uninformed flow: random small market orders. The MM's food supply."""

    preset = "noise"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 100_000.0,
                 trade_prob: float = 0.02, size: int = 10,
                 max_position: int = 150, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.trade_prob = trade_prob
        self.size = size
        self.max_position = max_position

    async def act(self, arena: "HeadlessArena") -> None:
        for sym in self.symbols(arena):
            if random.random() > self.trade_prob:
                continue
            pos = self.position(sym)
            side = random.choice(("buy", "sell"))
            if side == "buy" and pos >= self.max_position:
                side = "sell"
            elif side == "sell" and pos <= -self.max_position:
                side = "buy"
            ref = arena.best_ask(sym) if side == "buy" else arena.best_bid(sym)
            if ref:
                await arena.order(self, sym, side, self.size, ref, "ioc")


class LeveragedPunter(SimBot):
    """The margin call waiting to happen: levered inventory, no exits.

    Audit R5: preset fields were too disciplined to ever trigger the
    week-5 liquidation lesson. A cash-limited TRADER cannot lose 60% of
    net worth on classroom-sized moves — only a margin user can. So the
    punter is a BROKER: it borrows against inventory to hoard one symbol
    at maximum size and never sells. When the week's shock lands, its
    conservatively-marked equity breaches maintenance and the exchange
    carries it out. If it survives, THAT is the finding.
    """

    preset = "leveraged_punter"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 100_000.0,
                 symbol: str | None = None, every: int = 10,
                 clip: int = 150, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.symbol = symbol
        self.every = every
        self.clip = clip

    def _doom(self, arena: "HeadlessArena"):
        """(symbol, wrong_side) against the next scheduled shock, if any."""
        tick = arena.server.tick
        for sh in sorted(getattr(arena, "shocks_all", None)
                         or list(arena.shocks), key=lambda x: x.tick):
            if sh.tick <= tick:
                continue
            sym = sh.symbol or self.symbols(arena)[0]
            # Anti-insider: short an up-shock (unlimited loss), long a dump.
            return sym, ("sell" if sh.pct > 0 else "buy")
        return None, None

    def ipo_indication(self, deal: dict[str, Any],
                       cash: float) -> tuple[int, float] | None:
        # Full size at the top of the range, of course. The winner's curse
        # needs a winner.
        lo, hi = deal["offer_range"]
        qty = int(cash * 0.9 / hi) if hi > 0 else 0
        return (qty, hi) if qty > 0 else None

    async def act(self, arena: "HeadlessArena") -> None:
        if self.portfolio.liquidated:
            return
        if arena.server.tick % self.every:
            return
        sym, side = self._doom(arena)
        if sym is None:
            sym, side = (self.symbol or self.symbols(arena)[0]), "buy"
        # A market-wide event coming? Take the wrong side of the WHOLE
        # market — shorts have unlimited loss, which is the point.
        coming = [sh for sh in arena.shocks if sh.tick > arena.server.tick]
        market_wide = any(sh.symbol is None for sh in coming)
        targets = self.symbols(arena) if market_wide else [sym]
        for t in targets:
            if side == "buy":
                px = arena.best_ask(t)
                px = px * 1.01 if px else None
            else:
                px = arena.best_bid(t)
                px = px * 0.99 if px else None
            if px:
                # Another clip on margin, forever, on the WRONG side of
                # the scheduled move. Only the venue's checks say no.
                await arena.order(self, t, side, self.clip, px, "ioc")


class DoNothing(SimBot):
    """Control group: holds its starting grant and never trades.

    Its net worth is the benchmark every other preset must beat — the only
    honest way to read the standings.
    """

    preset = "control"
    role = "trader"

    async def act(self, arena: "HeadlessArena") -> None:
        return


# ---------------------------------------------------------------------------
# The shock predictor
# ---------------------------------------------------------------------------

class ShockPredictor(SimBot):
    """Positions ahead of scheduled shocks, exits after them.

    Two information levels, so the report can price the edge:

    * insider=True  — knows timing AND direction; buys before an up-shock,
      sells before a down-shock. The upper bound on what foreknowledge is
      worth.
    * insider=False — knows only the TIMING (this is what the public event
      calendar announces from Phase 3 on). It cannot pick a side, so it
      straddles: it goes flat before the event and then trades the ramp
      immediately after, capturing the tail of the move rather than the jump.

    Either way it must pay the same fees as everyone else, which is exactly
    the question: is the edge bigger than the round-trip cost?
    """

    preset = "shock_predictor"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 100_000.0,
                 schedule: list["ScheduledShock"] | None = None,
                 lead: int = 20, post: int = 30,
                 notional: float = 80_000.0, max_shares: int = 400,
                 insider: bool = True, exit_delay: int | None = None,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.schedule = sorted(schedule or [], key=lambda s: s.tick)
        self.lead = lead
        self.post = post
        # Events ramp in over SHOCK_RAMP_TICKS with an overshoot, so exiting
        # on the tick the news breaks captures almost none of the move. Hold
        # through the ramp, then unwind into the overshoot.
        if exit_delay is None:
            import exchange.config as _config
            exit_delay = _config.SHOCK_RAMP_TICKS
        self.exit_delay = max(0, exit_delay)
        # Size the bet in dollars, not shares: a 5% move on a $22 stock and
        # on a $720 stock must be worth the same to the report.
        self.notional = notional
        self.max_shares = max_shares
        self.insider = insider

    def _size(self, arena: "HeadlessArena", symbol: str, n_targets: int) -> int:
        """Shares to hold in `symbol` for a full-conviction bet."""
        px = arena.mid(symbol)
        if px <= 0:
            return 0
        per_symbol = self.notional / max(1, n_targets)
        return max(1, min(self.max_shares, int(per_symbol / px)))

    def _active(self, tick: int) -> "ScheduledShock | None":
        """The shock whose [-lead, +post] window contains this tick."""
        for sh in self.schedule:
            if sh.tick - self.lead <= tick <= sh.tick + self.post:
                return sh
        return None

    def ipo_indication(self, deal: dict[str, Any],
                       cash: float) -> tuple[int, float] | None:
        # The information archetype, in the primary market. The insider
        # variant reads the (deterministic) pop and bids the whole range on
        # deals that will trade up — the upper bound on what knowing the
        # truth is worth. The timing-only variant knows nothing about the
        # draw and subscribes a disciplined mid-range clip, like a fund
        # playing every deal small.
        from exchange.ipo import pop_factor
        lo, hi = deal["offer_range"]
        if hi <= 0:
            return None
        if self.insider:
            pop = pop_factor(deal["symbol"])
            if pop < 1.02:
                return None            # breaks issue — let others win it
            qty = int(cash * 0.5 / hi)
            return (qty, hi) if qty > 0 else None
        qty = int(min(self.notional, cash * 0.2) / hi)
        return (qty, (lo + hi) / 2) if qty > 0 else None

    async def act(self, arena: "HeadlessArena") -> None:
        tick = arena.server.tick
        shock = self._active(tick)
        targets = ([shock.symbol] if shock and shock.symbol
                   else self.symbols(arena))

        if shock is None:
            # Outside every window: stay flat.
            await self._flatten(arena, self.symbols(arena))
            return

        if tick <= shock.tick:
            # Pre-event.
            if not self.insider:
                # Timing only — no side to take. Go flat and wait.
                await self._flatten(arena, self.symbols(arena))
                return
            for sym in targets:
                size = self._size(arena, sym, len(targets))
                await self._target(arena, sym, size if shock.pct > 0 else -size)
            return

        # Post-event: the insider rides the ramp to its overshoot, then
        # unwinds; the timing-only bot trades the ramp it can now see.
        if self.insider:
            if tick <= shock.tick + self.exit_delay:
                return                      # hold through the ramp
            await self._flatten(arena, targets)
        else:
            for sym in targets:
                h = arena.prices(sym)
                if len(h) < 5:
                    continue
                size = self._size(arena, sym, len(targets))
                drift = h[-1] - h[-5]
                await self._target(arena, sym, size if drift > 0 else -size)

    async def _target(self, arena: "HeadlessArena", symbol: str,
                      want: int) -> None:
        """Move the position toward `want` with one aggressive clip."""
        gap = want - self.position(symbol)
        if abs(gap) < max(1, abs(want) // 4):
            return
        side = "buy" if gap > 0 else "sell"
        ref = arena.best_ask(symbol) if side == "buy" else arena.best_bid(symbol)
        if ref:
            await arena.order(self, symbol, side, abs(gap), ref, "ioc")

    async def _flatten(self, arena: "HeadlessArena",
                       symbols: list[str]) -> None:
        for sym in symbols:
            pos = self.position(sym)
            if not pos:
                continue
            side = "sell" if pos > 0 else "buy"
            ref = arena.best_bid(sym) if pos > 0 else arena.best_ask(sym)
            if ref:
                await arena.order(self, sym, side, abs(pos), ref, "ioc")


# ---------------------------------------------------------------------------
# Flash sniper (week 7 "fast market")
# ---------------------------------------------------------------------------

class FlashSniper(SimBot):
    """Trades against unannounced flashes and exits on the revert.

    Live, a flash is visible only through the FLASH session event broadcast
    as it fires (exchange/server.py `_fire_flash`). The headless arena
    delivers no session events, so this bot reads the same public facts —
    symbol, signed move, revert length — off the calendar's live flash ramp,
    which is equivalent to having received FLASH on the tick it fired.

    `lag` models a slow bot: an O(n)-per-message on_tick that is `lag`
    ticks behind the feed reacts `lag` ticks late, by which time part (or
    all) of the dislocation has reverted. lag=0 is the fast bot. Every
    flash's net cash result (fees included) is appended to `flash_pnl`.

    Exit: by default an aggressive (taker) clip once the flash has fully
    reverted. With `exit_frac` set, the bot instead rests a passive exit
    `exit_frac` of the way from its entry back to the pre-flash level the
    moment it is filled (the market maker's requote crosses it on the way
    back, so it pays no second taker fee), and only takes whatever is left
    once the revert is over.

    Entry: by default one IOC at the touch (whatever is there when the bot
    gets round to it). With `min_edge` set, an IOC sweeping the ladder down
    to the price that still leaves `min_edge` of the move to earn, retried
    each tick until the revert ends — the disciplined version.
    Not in the default population — opt in with ("flash_sniper", {...}).
    """

    preset = "flash_sniper"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 100_000.0,
                 lag: int = 0, notional: float = 40_000.0,
                 max_shares: int = 300, exit_frac: float | None = None,
                 min_edge: float | None = None, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.lag = max(0, int(lag))
        self.notional = notional
        self.max_shares = max_shares
        self.exit_frac = exit_frac
        self.min_edge = min_edge
        # flash label -> its state (see act)
        self._flashes: dict[str, dict[str, Any]] = {}
        self.flash_pnl: list[dict[str, Any]] = []

    @staticmethod
    def _server(arena: Any) -> Any:
        srv = getattr(arena, "server", None)
        if srv is None:                       # a VenueView
            srv = arena.arena.servers[arena.index]
        return srv

    async def act(self, arena: "HeadlessArena") -> None:
        srv = self._server(arena)
        tick = srv.tick
        for ramp in getattr(srv.calendar, "ramps", ()):
            if getattr(ramp, "kind", "") != "flash":
                continue
            if ramp.label not in self._flashes:
                self._flashes[ramp.label] = {
                    "symbol": ramp.symbol,
                    "fired": tick - (ramp.elapsed - 1),
                    "pct": ramp.pct, "revert": ramp.settle_ticks,
                    "start_px": ramp.start_price, "entry": None,
                    "done": False,
                }
        for st in self._flashes.values():
            if st["done"]:
                continue
            sym, fired, revert = st["symbol"], st["fired"], st["revert"]
            entry = st["entry"]
            if entry is None:
                if tick < fired + self.lag:
                    continue
                if tick > fired + revert:
                    st["done"] = True         # too slow: already reverted
                    continue
                side = "buy" if st["pct"] < 0 else "sell"
                px = (arena.best_ask(sym) if side == "buy"
                      else arena.best_bid(sym))
                if not px:
                    continue
                if self.min_edge is not None:
                    # Sweep the ladder, but only while at least `min_edge`
                    # of the dislocation is still there to be earned.
                    keep = self.min_edge * abs(st["pct"])
                    px = round(st["start_px"] * (1 - keep if side == "buy"
                                                 else 1 + keep), 2)
                qty = max(1, min(self.max_shares, int(self.notional / px)))
                # Positions are measured against the holding before entry
                # (some weeks grant starting inventory).
                base = self.position(sym)
                cash = self.portfolio.cash
                await arena.order(self, sym, side, qty, px, "ioc")
                filled = abs(self.position(sym) - base)
                if not filled and self.min_edge is not None:
                    continue                  # nothing cheap enough yet
                if filled:                    # average fill (fees included)
                    px = abs(self.portfolio.cash - cash) / filled
                st["entry"] = {"cash": cash, "tick": tick, "px": px,
                               "side": side, "base": base, "qty": filled}
                if filled and self.exit_frac is not None:
                    target = px + self.exit_frac * (st["start_px"] - px)
                    out = "sell" if side == "buy" else "buy"
                    await arena.order(self, sym, out, filled,
                                      round(target, 2), "limit")
                continue
            extra = self.position(sym) - entry["base"]
            if tick < fired + revert and extra:
                continue                      # hold through the revert
            if self.exit_frac is not None:
                arena.cancel_all(self, sym)   # unfilled passive exit
            if extra:
                side_out = "sell" if extra > 0 else "buy"
                px = (arena.best_bid(sym) if extra > 0
                      else arena.best_ask(sym))
                if px:
                    await arena.order(self, sym, side_out, abs(extra), px,
                                      "ioc")
                if self.position(sym) != entry["base"]:
                    continue                  # retry next tick
            self.flash_pnl.append({
                "symbol": sym, "fired": fired, "entry_tick": entry["tick"],
                "exit_tick": tick, "pct": st["pct"], "side": entry["side"],
                "entry_px": entry["px"], "start_px": round(st["start_px"], 4),
                "qty": entry["qty"],
                "pnl": round(self.portfolio.cash - entry["cash"], 2),
            })
            st["done"] = True


# ---------------------------------------------------------------------------
# The cross-venue arbitrageur
# ---------------------------------------------------------------------------

class CrossVenueArbitrageur(SimBot):
    """In-process version of trader/arb_trader.py.

    Attached to every venue, it looks for an ask on one exchange that is below
    a bid on another by more than both taker fees, and takes both sides with
    IOC orders. That is the only force in a fragmented market that keeps the
    venues' prices in line — without it a venue's endogenous price wanders off
    the shared anchor and nothing pulls it back.

    The decision itself is the SAME pure function the live bot uses
    (`trader.arb_trader.decide_arb`), so what the report measures here is
    what the class will see.
    """

    preset = "arb"
    role = "trader"
    all_venues = True

    def __init__(self, team_id: str, cash: float = 300_000.0,
                 max_clip: int = 20, min_edge_bps: float = 1.0,
                 position_limit: int | None = None, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.max_clip = max_clip
        self.min_edge_bps = min_edge_bps
        self.position_limit = position_limit
        self.arbs = 0

    @property
    def act_venues(self) -> list[int]:
        """Acts once per tick, not once per venue: it sees them all at once."""
        return self.venues[:1]

    async def act(self, arena: "HeadlessArena") -> None:
        from trader.arb_trader import ArbLimits, Quote, decide_arb

        views = getattr(arena, "views", None)
        root = getattr(arena, "arena", arena)   # VenueView → HeadlessArena
        if not views or len(views) < 2:
            return

        quotes: dict[str, dict[str, Quote]] = {}
        for view in views:
            for sym in self.symbols(root):
                quotes.setdefault(sym, {})[view.name] = Quote(
                    bid=view.best_bid(sym), bid_size=view.best_bid_size(sym),
                    ask=view.best_ask(sym), ask_size=view.best_ask_size(sym),
                )
        by_name = {view.name: view.index for view in views}
        # Every venue charges the same schedule in the simulator; the live bot
        # tracks per-venue fees from the FEE_SCHEDULE event instead.
        taker = config.config_for_team(self.team_id, "taker_fee")
        fees = {name: taker for name in by_name}
        limit = self.position_limit
        if limit is None:
            limit = int(config.config_for_team(self.team_id, "position_limit"))
        limits = ArbLimits(
            position_limit=limit or 10 ** 9,
            max_clip=self.max_clip,
            min_edge_bps=self.min_edge_bps,
            positions={name: dict(self.portfolios[idx].positions)
                       for name, idx in by_name.items()},
        )

        for plan in decide_arb(quotes, fees, limits):
            buy_v, sell_v = by_name[plan.buy_venue], by_name[plan.sell_venue]
            await root.order(self, plan.symbol, "buy", plan.quantity,
                             plan.buy_price, "ioc", venue=buy_v)
            await root.order(self, plan.symbol, "sell", plan.quantity,
                             plan.sell_price, "ioc", venue=sell_v)
            root.arb_edges_bps.append(plan.edge_bps)
            self.arbs += 1


# ---------------------------------------------------------------------------
# Commodity futures (M9 §9.8)
# ---------------------------------------------------------------------------

def commodity_months(arena: "HeadlessArena") -> dict[str, list[str | None]]:
    """root → [front, back] symbols listed on the bot's venue right now.

    Read from the venue's spec table every call: a roll re-lists both
    months under the same names, an expiry without a roll drops one.
    """
    from plugins.instruments.commodities import is_commodity
    srv = arena.server
    out: dict[str, list[str | None]] = {}
    for sym in srv.books:
        spec = srv.specs[sym]
        if not is_commodity(spec):
            continue
        months = out.setdefault(spec.params["root"], [None, None])
        months[int(spec.params.get("month", 1)) - 1] = sym
    return out


def _snap(price: float, tick: float, down: bool) -> float:
    import math
    steps = price / tick
    steps = math.floor(steps + 1e-9) if down else math.ceil(steps - 1e-9)
    return round(steps * tick, 6)


class CommodityMarketMaker(PassiveMarketMaker):
    """A calendar-spread quoter for the commodity months.

    Quotes `<root>1` and `<root>2` around the venue MARK (the carry model's
    value — the book is free to trade at a basis to it) with a spread of
    `spread_ticks` ticks, skews by its inventory in CONTRACTS, and hedges the
    front against the back: when the net contracts across the two months of
    a root exceed `hedge_tolerance`, it takes the other month to flatten the
    root, keeping only the calendar spread. It requotes every
    `requote_every` ticks, so between requotes its quotes lag the mark —
    exactly the basis a calendar trader hunts.
    """

    preset = "commodity_mm"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 500_000.0,
                 spread_ticks: int = 3, quote_size: int = 2,
                 requote_every: int = 5, max_inventory: int = 12,
                 skew_ticks: float = 2.0, hedge_tolerance: int = 4,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, quote_size=quote_size,
                         requote_every=requote_every,
                         max_inventory=max_inventory, **kwargs)
        self.spread_ticks = spread_ticks
        self.skew_ticks = skew_ticks
        self.hedge_tolerance = hedge_tolerance

    def ipo_indication(self, deal: dict[str, Any],
                       cash: float) -> tuple[int, float] | None:
        return None

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("commodities_enabled"):
            return
        srv = arena.server
        # The two months requote on different ticks of the cycle, so their
        # staleness (and so their basis) differs — the calendar spread.
        phase = srv.tick % self.requote_every
        otype = "post_only" if arena.allows("post_only_allowed") else "limit"
        for root, months in commodity_months(arena).items():
            for i, sym in enumerate(months):
                if sym is None or phase != (i * 2) % self.requote_every:
                    continue
                arena.cancel_all(self, sym)
                mark = arena.ref(sym)
                if mark <= 0:
                    continue
                tick = srv.specs[sym].tick_size
                pos = self.position(sym)
                shift = (-self.skew_ticks * tick * pos / self.max_inventory
                         if self.max_inventory else 0.0)
                half = self.spread_ticks * tick / 2.0
                bid = _snap(mark + shift - half, tick, down=True)
                ask = _snap(mark + shift + half, tick, down=False)
                if ask <= bid:
                    ask = round(bid + tick, 6)
                if pos < self.max_inventory:
                    await arena.order(self, sym, "buy", self.quote_size, bid, otype)
                if pos > -self.max_inventory:
                    await arena.order(self, sym, "sell", self.quote_size, ask, otype)
            if phase == 0:
                await self._hedge(arena, months)

    async def _hedge(self, arena: "HeadlessArena",
                     months: list[str | None]) -> None:
        """Flatten the root's net contracts in the month that reduces it."""
        front, back = months
        if front is None or back is None:
            return
        net = self.position(front) + self.position(back)
        if abs(net) <= self.hedge_tolerance:
            return
        # Hedge in the month we are LESS exposed to, so the other leg stays.
        leg = back if abs(self.position(front)) >= abs(self.position(back)) else front
        side = "sell" if net > 0 else "buy"
        px = arena.best_bid(leg) if side == "sell" else arena.best_ask(leg)
        if px:
            await arena.order(self, leg, side, abs(net) - self.hedge_tolerance,
                              px, "ioc")


class CalendarSpreadTrader(SimBot):
    """Trades the term structure and rolls before expiry.

    * Spread: with basis = book mid − mark per month, it buys the cheap
      month and sells the rich one when basis(back) − basis(front) is wider
      than `threshold_ticks` ticks either way (both legs IOC at the touch).
    * Roll: it holds a core long of `core` front-month contracts — a hedger
      who wants crude exposure — and, once the front is within `roll_days`
      days of expiry (the ROLL notice), sells `roll_fraction` of it and buys
      the back; the rest is left to cash-settle at the expiry mark, so a run
      shows both paths. After the venue rolls (`<root>2` becomes `<root>1`)
      the rolled contracts are already in the new front.
    """

    preset = "calendar_spread"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 300_000.0,
                 threshold_ticks: float = 1.0, clip: int = 1,
                 max_spread: int = 6, core: int = 2, roll_days: float = 2.0,
                 roll_fraction: float = 0.5, act_every: int = 3,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.threshold_ticks = threshold_ticks
        self.clip = clip
        self.max_spread = max_spread
        self.core = core
        self.roll_days = roll_days
        self.act_every = act_every
        self.roll_fraction = roll_fraction
        self._rolled: set[tuple[str, Any]] = set()
        self.rolls = 0
        self.spread_trades = 0

    def _basis(self, arena: "HeadlessArena", sym: str) -> float | None:
        bid, ask = arena.best_bid(sym), arena.best_ask(sym)
        mark = arena.ref(sym)
        if not bid or not ask or mark <= 0:
            return None
        return (bid + ask) / 2.0 - mark

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("commodities_enabled"):
            return
        if arena.server.tick % self.act_every:
            return
        import plugins.instruments.commodities as cm
        srv = arena.server
        for root, (front, back) in commodity_months(arena).items():
            if front is None or back is None:
                continue
            spec = srv.specs[front]
            tick = spec.tick_size
            # Inside the venue's ROLL-notice window (exchange/settlement.py),
            # or — on a venue without one — within roll_days of expiry.
            dated = (spec.params.get("expiry_tick") is not None
                     or spec.expiry_day is not None)
            settlement = getattr(srv, "settlement", None)
            near_expiry = dated and (
                settlement.notice_due(spec) if settlement is not None
                else cm.days_to_expiry(spec, srv) <= self.roll_days)
            pf, pb = self.position(front), self.position(back)
            key = (front, spec.params.get("expiry_tick", spec.expiry_day))
            if near_expiry and pf > 0 and key not in self._rolled:
                # Roll part of the core: out of the expiring month, into the
                # next. Once per contract; the remainder settles at expiry.
                bid, ask = arena.best_bid(front), arena.best_ask(back)
                qty = max(1, int(round(pf * self.roll_fraction)))
                if bid and ask:
                    await arena.order(self, front, "sell", qty, bid, "ioc")
                    await arena.order(self, back, "buy", qty, ask, "ioc")
                    self.rolls += 1
                    self._rolled.add(key)
                continue
            if near_expiry:
                continue
            if not near_expiry and pf + pb < self.core:
                ask = arena.best_ask(front)
                if ask:
                    await arena.order(self, front, "buy", self.clip, ask, "ioc")
                continue
            b1, b2 = self._basis(arena, front), self._basis(arena, back)
            if b1 is None or b2 is None or near_expiry:
                continue
            edge = (b2 - b1) / tick
            if edge > self.threshold_ticks and pb > -self.max_spread:
                # Back rich vs front: sell the back, buy the front.
                bid, ask = arena.best_bid(back), arena.best_ask(front)
                if bid and ask:
                    await arena.order(self, back, "sell", self.clip, bid, "ioc")
                    await arena.order(self, front, "buy", self.clip, ask, "ioc")
                    self.spread_trades += 1
            elif edge < -self.threshold_ticks and pb < self.max_spread:
                bid, ask = arena.best_bid(front), arena.best_ask(back)
                if bid and ask:
                    await arena.order(self, front, "sell", self.clip, bid, "ioc")
                    await arena.order(self, back, "buy", self.clip, ask, "ioc")
                    self.spread_trades += 1


#: Added to the field automatically when the week has commodities_enabled.
COMMODITY_POPULATION: list[tuple[str, dict]] = [
    ("commodity_mm", {"team_id": "commodity_mm"}),
    ("calendar_spread", {"team_id": "calendar_spread"}),
]


# ---------------------------------------------------------------------------
# Rates (M10 §10.12)
# ---------------------------------------------------------------------------

def rates_symbols(arena: "HeadlessArena") -> list[str]:
    """Bonds and treasury futures listed on the bot's venue right now."""
    from plugins.instruments.rates_integration import is_rates
    srv = arena.server
    return [s for s in srv.books if is_rates(srv.specs[s])]


def _rates_marks(arena: "HeadlessArena") -> dict:
    ms = getattr(arena.server, "market_state", None)
    return getattr(ms, "marks", None) or {}


def bot_dv01(bot: "SimBot", arena: "HeadlessArena") -> float:
    """The bot's DV01 on its venue, $/bp."""
    import exchange.instruments as instruments
    return instruments.portfolio_dv01(bot.portfolio, arena.server.specs)


class BondMarketMaker(PassiveMarketMaker):
    """A dealer that quotes every bond in YIELD and ZN in ticks.

    Bid at the mark's yield + `half_bp`, ask at − `half_bp` (price ≈ mark ∓
    DV01 × half_bp, snapped outward to the 1/32 grid), the whole quote
    leaned by its own DV01: `skew_bp_per_dv01` bp of yield per $/bp held, so
    a long-duration book cheapens its bonds to get flat. ZN is quoted
    `zn_ticks` ticks either side of its model mark. Requotes every
    `requote_every` ticks, so its quotes lag a curve move — the edge a
    curve trader hunts.
    """

    preset = "bond_mm"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 2_000_000.0,
                 half_bp: float = 1.5, quote_size: int = 10,
                 requote_every: int = 4, max_inventory: int = 300,
                 skew_bp_per_dv01: float = 0.005, zn_ticks: int = 2,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, quote_size=quote_size,
                         requote_every=requote_every,
                         max_inventory=max_inventory, **kwargs)
        self.half_bp = half_bp
        self.skew_bp_per_dv01 = skew_bp_per_dv01
        self.zn_ticks = zn_ticks

    def ipo_indication(self, deal: dict[str, Any],
                       cash: float) -> tuple[int, float] | None:
        return None

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("rates_enabled"):
            return
        srv = arena.server
        if srv.tick % self.requote_every:
            return
        otype = "post_only" if arena.allows("post_only_allowed") else "limit"
        marks = _rates_marks(arena)
        # M22 §22.7: an ETF week's credit cycle widens the bond books ×3
        # (1.0 in every other week — the multiplication is exact).
        etfs = getattr(srv, "etfs", None)
        stress = etfs.bond_stress_factor() if etfs is not None else 1.0
        my_dv01 = bot_dv01(self, arena)
        lean_bp = self.skew_bp_per_dv01 * my_dv01
        # Inside the week's DV01 limit: near it, stop quoting the side that
        # adds duration risk (the venue would reject it anyway).
        limit = float(arena.scenario.position_limit_of("dv01") or 0)
        near_long = bool(limit) and my_dv01 > 0.8 * limit
        near_short = bool(limit) and my_dv01 < -0.8 * limit
        for sym in rates_symbols(arena):
            arena.cancel_all(self, sym)
            mark = arena.ref(sym)
            spec = srv.specs[sym]
            m = marks.get(sym) or {}
            if mark <= 0 or m.get("defaulted"):
                continue
            tick = spec.tick_size
            if spec.asset_class == "bond":
                dv01 = float(m.get("dv01", 0.0))
                if dv01 <= 0:
                    continue
                half = max(tick, dv01 * self.half_bp * stress)
                centre = mark - dv01 * lean_bp
                if stress != 1.0:
                    # M22 §22.7: a stressed dealer quotes around the MODEL
                    # (its evaluated price), not the venue's blended mark.
                    model = srv.registry.prices.get(sym) or mark
                    centre = model - dv01 * lean_bp
            else:
                half = self.zn_ticks * tick
                centre = mark - float(m.get("dv01", 0.0)) * lean_bp
            bid = _snap(centre - half, tick, down=True)
            ask = _snap(centre + half, tick, down=False)
            if ask <= bid:
                ask = round(bid + tick, 6)
            pos = self.position(sym)
            if pos < self.max_inventory and not near_long:
                await arena.order(self, sym, "buy", self.quote_size, bid, otype)
            if pos > -self.max_inventory and not near_short:
                await arena.order(self, sym, "sell", self.quote_size, ask, otype)


class CurveTrader(SimBot):
    """Trades the 2s10s curve duration-neutral, and wants more duration than
    the week allows.

    * Curve: when the 10Y − 2Y zero spread is more than `threshold_bp` from
      its rolling mean, it bets on mean reversion — curve too steep: buy the
      10Y and sell DV01-matched 2Y (a flattener); too flat: the reverse.
      Positions are sized so the two legs' DV01 offset.
    * Duration appetite: a real-money account that keeps buying the long
      end (the 30Y, then the 10Y and 5Y as the dealer's inventory runs out)
      while its DV01 is below `target_dv01` — lifting offers when there are
      any, otherwise RESTING bids under the market (refreshed every
      `refresh_every` ticks). Resting bids count toward the DV01 limit, so
      with `target_dv01` above the week's position_limits["dv01"] this is
      the bot that meets DV01_LIMIT — `dv01_rejections` counts them.
    """

    DURATION_LADDER = ("UST30Y", "UST10Y", "UST5Y")

    preset = "curve_trader"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 1_500_000.0,
                 threshold_bp: float = 0.75, window: int = 60, clip: int = 5,
                 max_legs: int = 60, target_dv01: float = 800.0,
                 duration_clip: int = 20, act_every: int = 3,
                 refresh_every: int = 90, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.refresh_every = refresh_every
        self.threshold_bp = threshold_bp
        self.window = window
        self.clip = clip
        self.max_legs = max_legs
        self.target_dv01 = target_dv01
        self.duration_clip = duration_clip
        self.act_every = act_every
        self.spreads: list[float] = []
        self.curve_trades = 0
        self.duration_buys = 0

    @property
    def dv01_rejections(self) -> int:
        """DV01_LIMIT rejections across every venue this bot trades."""
        return sum(c.errors.get("DV01_LIMIT", 0) for c in self.clients.values())

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("rates_enabled"):
            return
        srv = arena.server
        if srv.tick % self.act_every:
            return
        ms = getattr(srv, "market_state", None)
        curve = ms.curve("USD") if ms is not None else None
        books = set(srv.books)
        if curve is None or not {"UST2Y", "UST10Y"} <= books:
            return
        marks = _rates_marks(arena)
        spread = (curve.zero(10.0) - curve.zero(2.0)) * 1e4
        self.spreads.append(spread)
        if len(self.spreads) > self.window:
            self.spreads.pop(0)
        # Duration appetite first: the long end, while under target.
        if srv.tick % self.refresh_every == 0:
            for sym in self.DURATION_LADDER:
                if sym in books:
                    arena.cancel_all(self, sym)
        if bot_dv01(self, arena) < self.target_dv01:
            for sym in self.DURATION_LADDER:
                ask = arena.best_ask(sym) if sym in books else None
                if ask:
                    await arena.order(self, sym, "buy", self.duration_clip,
                                      ask, "ioc")
                    self.duration_buys += 1
                    break
            else:
                if "UST30Y" in books:
                    tick = srv.specs["UST30Y"].tick_size
                    bid = arena.best_bid("UST30Y") or (arena.ref("UST30Y") - tick)
                    await arena.order(self, "UST30Y", "buy", self.duration_clip,
                                      _snap(bid, tick, down=True), "limit")
        if len(self.spreads) < self.window // 2:
            return
        dev = spread - sum(self.spreads) / len(self.spreads)
        if abs(dev) < self.threshold_bp:
            return
        d10 = float((marks.get("UST10Y") or {}).get("dv01", 0.0))
        d2 = float((marks.get("UST2Y") or {}).get("dv01", 0.0))
        if d10 <= 0 or d2 <= 0:
            return
        n10 = self.clip
        n2 = max(1, int(round(n10 * d10 / d2)))       # DV01-neutral legs
        pos10 = self.position("UST10Y")
        if dev > 0 and pos10 < self.max_legs:          # too steep → flattener
            ask10, bid2 = arena.best_ask("UST10Y"), arena.best_bid("UST2Y")
            if ask10 and bid2:
                await arena.order(self, "UST10Y", "buy", n10, ask10, "ioc")
                await arena.order(self, "UST2Y", "sell", n2, bid2, "ioc")
                self.curve_trades += 1
        elif dev < 0 and pos10 > -self.max_legs:       # too flat → steepener
            bid10, ask2 = arena.best_bid("UST10Y"), arena.best_ask("UST2Y")
            if bid10 and ask2:
                await arena.order(self, "UST10Y", "sell", n10, bid10, "ioc")
                await arena.order(self, "UST2Y", "buy", n2, ask2, "ioc")
                self.curve_trades += 1


#: Added to the field automatically when the week has rates_enabled.
RATES_POPULATION: list[tuple[str, dict]] = [
    ("bond_mm", {"team_id": "bond_mm"}),
    ("curve_trader", {"team_id": "curve_trader"}),
]


# ---------------------------------------------------------------------------
# FX (M11 §11.7)
# ---------------------------------------------------------------------------

def fx_week_symbols(arena: "HeadlessArena") -> list[str]:
    """Every FX-week instrument listed on the bot's venue right now (pairs,
    crosses, forwards, SX5E1, BUND10Y), book order."""
    import plugins.instruments.fx_integration as fx_integration
    srv = arena.server
    return [s for s in srv.books if fx_integration.handles(srv.specs[s])]


class FXMarketMaker(SimBot):
    """Quotes every FX-week instrument around its EXTERNAL reference.

    The reference is the shared fundamental (arena.anchor): for a pair the
    walk, for a cross EURUSD×USDJPY×(1+basis) — so when an fx_basis event
    dislocates a cross, this desk faithfully quotes the dislocated level and
    the triangle opens on the venue, exactly what an arbitrageur hunts. For
    the forward, SX5E1 and the Bund the reference is the model value.

    `spread_ticks` wide (one tick either side of the reference at 2), sized
    in lots / contracts / bonds per class, skewed by `skew_ticks` ticks at
    `max_inventory`, requoted on a phase per symbol every `requote_every`.
    """

    preset = "fx_mm"
    role = "broker"

    SIZES = {"fx": 10, "bond": 20, "future": 2}

    def __init__(self, team_id: str, cash: float = 2_000_000.0,
                 spread_ticks: int = 2, requote_every: int = 2,
                 max_inventory: int = 150, skew_ticks: float = 2.0,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.spread_ticks = spread_ticks
        self.requote_every = requote_every
        self.max_inventory = max_inventory
        self.skew_ticks = skew_ticks

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("fx_enabled"):
            return
        srv = arena.server
        otype = "post_only" if arena.allows("post_only_allowed") else "limit"
        for i, sym in enumerate(fx_week_symbols(arena)):
            if (srv.tick + i) % self.requote_every:
                continue
            arena.cancel_all(self, sym)
            centre = arena.anchor(sym) or arena.ref(sym)
            if centre <= 0:
                continue
            spec = srv.specs[sym]
            tick = spec.tick_size
            size = self.SIZES.get(spec.asset_class, 1)
            cap = self.max_inventory if spec.asset_class == "fx" else size * 5
            pos = self.position(sym)
            shift = -self.skew_ticks * tick * pos / cap if cap else 0.0
            half = self.spread_ticks * tick / 2.0
            bid = _snap(centre + shift - half, tick, down=True)
            ask = _snap(centre + shift + half, tick, down=False)
            if ask <= bid:
                ask = round(bid + tick, 8)
            if pos < cap:
                await arena.order(self, sym, "buy", size, bid, otype)
            if pos > -cap:
                await arena.order(self, sym, "sell", size, ask, otype)


class TriangleArbTrader(SimBot):
    """Trades the triangle when a cross drifts from its two legs.

    For EURJPY = EURUSD × USDJPY: when the cross bid beats the legs' asks
    (rich) it SELLS the cross and BUYS both legs; when the legs' bids beat
    the cross ask (cheap) it does the reverse — all three IOC at the touch,
    `clip` lots of the cross and the dollar leg sized to match. EURGBP =
    EURUSD / GBPUSD likewise. Trades only when the executable edge clears
    `threshold_bp`, so it is the force that closes an fx_basis dislocation
    (exchange/fx_engine.py absorbs the basis as it sells the rich cross).
    """

    preset = "triangle_arb"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 500_000.0,
                 threshold_bp: float = 1.0, clip: int = 5,
                 max_lots: int = 150, act_every: int = 1,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.threshold_bp = threshold_bp
        self.clip = clip
        self.max_lots = max_lots
        self.act_every = act_every
        self.trades = 0
        self.edges_bp: list[float] = []

    def _room(self, sym: str, side: str, qty: int) -> bool:
        pos = self.position(sym)
        new = pos + qty if side == "buy" else pos - qty
        return abs(new) <= self.max_lots

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("fx_enabled") or arena.server.tick % self.act_every:
            return
        from plugins.instruments.fx_math import CROSS_LEGS
        books = arena.server.books
        for cross, (l1, l2, op) in CROSS_LEGS.items():
            if not all(s in books for s in (cross, l1, l2)):
                continue
            bc, ac = arena.best_bid(cross), arena.best_ask(cross)
            b1, a1 = arena.best_bid(l1), arena.best_ask(l1)
            b2, a2 = arena.best_bid(l2), arena.best_ask(l2)
            if not all((bc, ac, b1, a1, b2, a2)):
                continue
            if op == "mul":          # EURJPY = EURUSD × USDJPY
                rich = bc / (a1 * a2) - 1.0
                cheap = (b1 * b2) / ac - 1.0
                legs_rich = ((l1, "buy", a1), (l2, "buy", a2))
                legs_cheap = ((l1, "sell", b1), (l2, "sell", b2))
            else:                    # EURGBP = EURUSD / GBPUSD
                rich = bc * b2 / a1 - 1.0
                cheap = (b1 / a2) / ac - 1.0
                legs_rich = ((l1, "buy", a1), (l2, "sell", b2))
                legs_cheap = ((l1, "sell", b1), (l2, "buy", a2))
            if rich * 1e4 > self.threshold_bp:
                side, px, legs, edge = "sell", bc, legs_rich, rich
            elif cheap * 1e4 > self.threshold_bp:
                side, px, legs, edge = "buy", ac, legs_cheap, cheap
            else:
                continue
            n = min(self.clip, arena.best_size(cross, "bid" if side == "sell" else "ask"))
            # The second leg in lots of ITS base currency: USDJPY trades the
            # n × EURUSD dollars, GBPUSD the n × EURGBP sterling.
            second = n * (a1 if op == "mul" else px)
            sizes = {l1: n, l2: max(1, int(round(second)))}
            if n < 1 or not self._room(cross, side, n) or not all(
                    self._room(s, sd, sizes[s]) for s, sd, _ in legs):
                continue
            await arena.order(self, cross, side, n, px, "ioc")
            for sym, sd, lpx in legs:
                await arena.order(self, sym, sd, sizes[sym], lpx, "ioc")
            self.trades += 1
            self.edges_bp.append(edge * 1e4)


class CarryTrader(SimBot):
    """Holds a carry book: long the higher-yielding currency of
    `carry_pair` (by the venue's curves), and optionally a FUNDED Bund
    position — `bund_eur` of EUR bought through EURUSD, then spent on
    BUND10Y, so the position is a genuine unhedged EUR asset whose USD value
    moves with EURUSD (the §11.8 acceptance check).

    Builds the book in IOC clips at the touch and then holds it.
    """

    preset = "carry"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 300_000.0,
                 carry_pair: str = "USDJPY", carry_lots: int = 20,
                 bund_eur: float = 0.0, clip: int = 5, act_every: int = 3,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.carry_pair = carry_pair
        self.carry_lots = carry_lots
        self.bund_eur = bund_eur
        self.clip = clip
        self.act_every = act_every
        self._eur_done = False

    def carry_side(self, arena: "HeadlessArena") -> str:
        """"buy" when the pair's base currency out-yields its quote."""
        import plugins.instruments.fx_integration as fx_integration
        from plugins.instruments.fx_math import PAIRS
        base, quote, _ = PAIRS[self.carry_pair]
        curves = fx_integration.curves_for(arena.server)
        return "buy" if curves[base].zero(0.25) >= curves[quote].zero(0.25) else "sell"

    async def _build(self, arena: "HeadlessArena", sym: str, side: str,
                     target: int) -> bool:
        """One IOC clip toward |position| == target. True once there."""
        have = abs(self.position(sym))
        if have >= target:
            return True
        px = arena.best_ask(sym) if side == "buy" else arena.best_bid(sym)
        if px:
            await arena.order(self, sym, side, min(self.clip, target - have),
                              px, "ioc")
        return False

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("fx_enabled") or arena.server.tick % self.act_every:
            return
        books = arena.server.books
        if self.carry_lots and self.carry_pair in books:
            await self._build(arena, self.carry_pair, self.carry_side(arena),
                              self.carry_lots)
        if self.bund_eur and "EURUSD" in books and "BUND10Y" in books:
            lots = int(self.bund_eur // 1_000)
            if not self._eur_done:
                self._eur_done = await self._build(arena, "EURUSD", "buy", lots)
                return
            mark = arena.ref("BUND10Y")
            if mark > 0:
                bonds = int(self.bund_eur // (mark * 10))
                await self._build(arena, "BUND10Y", "buy", bonds)


#: Added to the field automatically when the week has fx_enabled.
FX_POPULATION: list[tuple[str, dict]] = [
    ("fx_mm", {"team_id": "fx_mm"}),
    ("triangle_arb", {"team_id": "triangle_arb"}),
    ("carry", {"team_id": "carry"}),
    ("carry", {"team_id": "bund_holder", "carry_lots": 0, "bund_eur": 30_000.0}),
]


# ---------------------------------------------------------------------------
# Listed options (M12 §12.10)
# ---------------------------------------------------------------------------

def option_contracts(arena: "HeadlessArena") -> list[str]:
    """Listed option symbols on the bot's venue right now (listing order)."""
    srv = arena.server
    eng = getattr(srv, "options", None)
    return eng.live_contracts() if eng is not None else []


class OptionsMarketMaker(SimBot):
    """Quotes every listed option in VOL around the venue's model mark and
    (optionally) delta-hedges the book in the underlying.

    Half-spread = vega × `half_vol_pts` (a vol quote turned into price), at
    least one tick; inventory skew in contracts. With `hedge` it trades the
    underlying every `hedge_every` ticks whenever |net delta| on an
    underlying exceeds `delta_band` shares — the §12.11 delta-hedged broker;
    `hedge=False` is its unhedged twin.
    """

    preset = "options_mm"
    role = "broker"
    #: A dealer hedging delta needs to borrow stock past the market's locate
    #: pool (SHORT_LOCATE_CAP); the sim roster grants this unless the caller
    #: hands out upgrades itself.
    default_upgrades = ("locate_desk",)

    def __init__(self, team_id: str, cash: float = 1_000_000.0,
                 half_vol_pts: float = 1.5, quote_size: int = 1,
                 requote_every: int = 4, max_inventory: int = 20,
                 hedge: bool = True, delta_band: int | None = None,
                 hedge_every: int = 1, phase: float = 0.0, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.half_vol_pts = half_vol_pts
        self.quote_size = quote_size
        self.requote_every = requote_every
        self.max_inventory = max_inventory
        self.hedge = hedge
        self.delta_band = delta_band
        self.hedge_every = hedge_every
        # Fraction of the chain to offset the requote rotation by: twins on
        # opposite phases share time priority instead of one always leading.
        self.phase = phase
        self.hedges = 0
        self.max_abs_delta: dict[str, float] = {}
        self.delta_path: list[tuple[int, float]] = []
        self.margin_path: list[tuple[int, float]] = []
        self.end_delta: list[float] = []

    def band(self) -> int:
        return int(self.delta_band if self.delta_band is not None
                   else config.DELTA_BAND)

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("options_enabled"):
            return
        srv = arena.server
        eng = srv.options
        tick = srv.tick
        chain = option_contracts(arena)
        if chain:
            # Requote a rotating slice each tick, sized to the venue's
            # message quota (two orders per contract, a few kept back for
            # the hedge): 60 contracts cannot all be requoted in one tick.
            quota = srv.quota_for(self.team_id)
            per_tick = len(chain) if quota <= 0 else max(1, int(quota - 4) // 2)
            per_tick = min(len(chain), per_tick)
            start = (tick * per_tick + int(self.phase * len(chain))) % len(chain)
            batch = (chain[start:] + chain[:start])[:per_tick]
        else:
            batch = []
        if batch:
            otype = "post_only" if arena.allows("post_only_allowed") else "limit"
            for sym in batch:
                a = eng.analytics.get(sym)
                if a is None:
                    continue
                arena.cancel_all(self, sym)
                spec = srv.specs[sym]
                t = spec.tick_size
                half = max(t, abs(a["vega"]) * self.half_vol_pts)
                pos = self.position(sym)
                shift = -half * pos / self.max_inventory if self.max_inventory else 0.0
                mark = a["mark"]
                bid = _snap(mark + shift - half, t, down=True)
                ask = _snap(mark + shift + half, t, down=False)
                if ask <= bid:
                    ask = round(bid + t, 6)
                if bid >= t and pos < self.max_inventory:
                    await arena.order(self, sym, "buy", self.quote_size, bid, otype)
                if pos > -self.max_inventory:
                    await arena.order(self, sym, "sell", self.quote_size, ask, otype)
        greeks = eng.portfolio_greeks(self.portfolio)
        net = sum(abs(g["delta"]) for g in greeks.values())
        self.delta_path.append((tick, net))
        if self.hedge and tick % self.hedge_every == 0:
            await self._hedge(arena, greeks)
            greeks = eng.portfolio_greeks(self.portfolio)
        for und, g in greeks.items():
            self.max_abs_delta[und] = max(self.max_abs_delta.get(und, 0.0),
                                          abs(g["delta"]))
        # Worst |net delta| over underlyings at the END of this tick's work
        # (after any hedge): the §12.11 "inside its band" measure.
        self.end_delta.append(max((abs(g["delta"]) for g in greeks.values()),
                                  default=0.0))
        if tick % 10 == 0:
            # (tick, margin_used, contracts held, the span on the SAME option
            # book with the hedge stripped out) — the last is the clean
            # "unhedged twin" of this exact book.
            opts = {s: q for s, q in self.portfolio.positions.items()
                    if q and s in eng.analytics}
            self.margin_path.append(
                (tick, self.portfolio.margin_used(srv.specs, srv.ref_prices),
                 sum(abs(q) for q in opts.values()),
                 self._span_of(srv, opts)))

    @staticmethod
    def _span_of(srv: Any, positions: dict[str, int]) -> float:
        """span_lite requirement of `positions` alone (no cache, no hedge)."""
        import types
        import exchange.margin as margin
        fake = types.SimpleNamespace(positions=positions, avg_cost={})
        return sum(margin.span_lite_group(u, margin.span_group(fake, srv.specs, u),
                                          srv.options, srv.ref_prices)
                   for u in margin._span_underlyings(fake, srv.specs))

    async def _hedge(self, arena: "HeadlessArena",
                     greeks: dict[str, dict[str, float]]) -> None:
        # Trigger at half the band, so one option fill between hedges does
        # not carry the book outside it; hedge back to flat.
        trigger = self.band() / 2.0
        for und, g in greeks.items():
            d = g["delta"]
            if abs(d) <= trigger:
                continue
            qty = int(round(abs(d)))
            side = "sell" if d > 0 else "buy"
            ref = arena.ref(und)
            if ref <= 0:
                continue
            # Never ask for more than the position limit leaves room for
            # (the venue would refuse the whole order).
            srv = arena.server
            limit = srv.position_limit_for(self.team_id, srv.specs[und])
            if limit > 0:
                pos = self.position(und)
                room = int(limit - pos) if side == "buy" else int(limit + pos)
                qty = min(qty, max(0, room))
            if qty < 1:
                continue
            # IOC through the mark by 1%: takes what the equity market makers
            # show (a resting hedge would block their post-only requotes).
            px = ref * (0.99 if side == "sell" else 1.01)
            await arena.order(self, und, side, qty, px, "ioc")
            self.hedges += 1


class StraddleTrader(SimBot):
    """Buys an at-the-money straddle ahead of an announced earnings print and
    holds it through the vol crush (the §12.11 long-vol bot).

    Enters `lead` ticks before the event (nearest expiry, strike closest to
    spot), exits `hold_after` ticks after it. `entry_net_worth`, the value at
    the event and at the crush are logged for the acceptance check.
    """

    preset = "straddle"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 500_000.0, qty: int = 5,
                 lead: int = 40, hold_after: int = 120, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.qty = qty
        self.lead = lead
        self.hold_after = hold_after
        self.legs: dict[str, list[str]] = {}
        self.done: set[str] = set()
        self.log: list[dict[str, Any]] = []

    def _events(self, srv: Any) -> list[Any]:
        cal = getattr(srv, "calendar", None)
        return [e for e in getattr(cal, "events", ())
                if e.kind == "earnings" and e.symbol]

    def _straddle(self, arena: "HeadlessArena", und: str) -> list[str]:
        srv = arena.server
        spot = arena.ref(und)
        chain = [s for s in option_contracts(arena) if srv.specs[s].underlying == und]
        if not chain or spot <= 0:
            return []
        first = min(srv.options.analytics[s]["T"] for s in chain
                    if s in srv.options.analytics)
        near = [s for s in chain if s in srv.options.analytics
                and abs(srv.options.analytics[s]["T"] - first) < 1e-9]
        k = min({srv.specs[s].params["strike"] for s in near},
                key=lambda x: abs(x - spot))
        return sorted(s for s in near if srv.specs[s].params["strike"] == k)

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("options_enabled"):
            return
        srv = arena.server
        st = srv.tick - srv.session_open_tick
        for ev in self._events(srv):
            und = ev.symbol
            key = f"{und}@{ev.tick}"
            if key in self.done:
                continue
            if ev.tick - self.lead <= st < ev.tick:
                # Build the straddle over the window: the touch shows only a
                # contract or two, so top each leg up until it holds `qty`.
                if key not in self.legs:
                    legs = self._straddle(arena, und)
                    if len(legs) != 2:
                        continue
                    self.legs[key] = legs
                    self.log.append({"event": key, "phase": "entry", "tick": st,
                                     "legs": legs})
                for sym in self.legs[key]:
                    need = self.qty - self.position(sym)
                    ask = arena.best_ask(sym)
                    if need > 0 and ask:
                        await arena.order(self, sym, "buy", need, ask, "ioc")
            elif key in self.legs and st >= ev.tick + self.hold_after:
                left = 0
                for sym in self.legs[key]:
                    q = self.position(sym)
                    bid = arena.best_bid(sym)
                    if q > 0 and bid:
                        await arena.order(self, sym, "sell", q, bid, "ioc")
                    left += max(0, self.position(sym))
                if not left:
                    self.done.add(key)
                    self.log.append({"event": key, "phase": "exit", "tick": st})


class OptionFlowTrader(SimBot):
    """Uninformed option flow: small IOCs on random contracts, so the option
    market makers carry inventory (and so margin and delta) to manage."""

    preset = "option_flow"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 500_000.0, every: int = 4,
                 max_qty: int = 1, max_position: int = 10, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.every = every
        self.max_qty = max_qty
        self.max_position = max_position

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("options_enabled") or arena.server.tick % self.every:
            return
        chain = option_contracts(arena)
        if not chain:
            return
        sym = random.choice(chain)
        side = random.choice(("buy", "sell"))
        qty = random.randint(1, self.max_qty)
        pos = self.position(sym)
        if (side == "buy" and pos + qty > self.max_position) or (
                side == "sell" and pos - qty < -self.max_position):
            side = "sell" if side == "buy" else "buy"
        px = arena.best_ask(sym) if side == "buy" else arena.best_bid(sym)
        if px:
            await arena.order(self, sym, side, qty, px, "ioc")


#: Added to the field automatically when the week has options_enabled: a
#: delta-hedged options market maker and its unhedged twin, a straddle buyer
#: and uninformed option flow.
OPTIONS_POPULATION: list[tuple[str, dict]] = [
    ("options_mm", {"team_id": "options_mm", "hedge": True}),
    ("options_mm", {"team_id": "options_mm_unhedged", "hedge": False, "phase": 0.5}),
    ("straddle", {"team_id": "straddle"}),
    ("option_flow", {"team_id": "option_flow_1"}),
    ("option_flow", {"team_id": "option_flow_2"}),
]


# ---------------------------------------------------------------------------
# Securitized (M13 §13.6–§13.8)
# ---------------------------------------------------------------------------

def securitized_symbols(arena: "HeadlessArena") -> list[str]:
    """MBS pools and ABS tranches listed on the bot's venue right now."""
    from plugins.instruments.securitized import handles
    srv = arena.server
    return [s for s in srv.books if handles(srv.specs[s])]


class MBSDealer(PassiveMarketMaker):
    """Quotes every pool and tranche in PRICE, `half_ticks` ticks either
    side of the model mark (an 8-tick market by default, §13.5), the whole
    quote leaned by its own DV01 (a long-duration book cheapens its bids
    and offers to get flat). Requotes every `requote_every` ticks."""

    preset = "mbs_mm"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 3_000_000.0,
                 half_ticks: int = 4, quote_size: int = 10,
                 requote_every: int = 4, max_inventory: int = 250,
                 skew_ticks_per_dv01: float = 0.02, **kwargs: Any) -> None:
        super().__init__(team_id, cash, quote_size=quote_size,
                         requote_every=requote_every,
                         max_inventory=max_inventory, **kwargs)
        self.half_ticks = half_ticks
        self.skew_ticks_per_dv01 = skew_ticks_per_dv01

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("securitized_enabled"):
            return
        srv = arena.server
        if srv.tick % self.requote_every:
            return
        otype = "post_only" if arena.allows("post_only_allowed") else "limit"
        marks = _rates_marks(arena)
        lean = self.skew_ticks_per_dv01 * bot_dv01(self, arena)
        for sym in securitized_symbols(arena):
            arena.cancel_all(self, sym)
            spec = srv.specs[sym]
            m = marks.get(sym) or {}
            model = float(m.get("price", 0.0))
            if model <= 0:
                continue
            tick = spec.tick_size
            centre = model - lean * tick
            bid = _snap(centre - self.half_ticks * tick, tick, down=True)
            ask = _snap(centre + self.half_ticks * tick, tick, down=False)
            pos = self.position(sym)
            if pos < self.max_inventory:
                await arena.order(self, sym, "buy", self.quote_size, bid, otype)
            if pos > -self.max_inventory:
                await arena.order(self, sym, "sell", self.quote_size, ask, otype)


class MBSHolder(SimBot):
    """A real-money account long `target` units of one pool (§13.8).

    `hedge=True` keeps its DV01 inside ±`band` $/bp by selling (or buying
    back) `hedge_symbol` (UST10Y) against the pool's effective-duration DV01;
    the unhedged twin just holds. Bought by lifting offers in clips from
    `start` on; the comparison is the P&L across the curve moves.
    """

    preset = "mbs_holder"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 1_000_000.0,
                 symbol: str = "MBS_30Y_60", target: int = 200,
                 hedge: bool = False, hedge_symbol: str = "UST10Y",
                 band: float = 10.0, clip: int = 20, start: int = 30,
                 act_every: int = 5, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.symbol = symbol
        self.target = target
        self.hedge = hedge
        self.hedge_symbol = hedge_symbol
        self.band = band
        self.clip = clip
        self.start = start
        self.act_every = act_every
        self.hedge_trades = 0

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("securitized_enabled"):
            return
        srv = arena.server
        t = srv.tick - srv.session_open_tick
        if t < self.start or srv.tick % self.act_every:
            return
        books = srv.books
        if self.symbol not in books:
            return
        pos = self.position(self.symbol)
        if pos < self.target:
            ask = arena.best_ask(self.symbol)
            if ask:
                await arena.order(self, self.symbol, "buy",
                                  min(self.clip, self.target - pos), ask, "ioc")
        if not self.hedge or self.hedge_symbol not in books:
            return
        dv01 = bot_dv01(self, arena)
        if abs(dv01) <= self.band:
            return
        h = float((_rates_marks(arena).get(self.hedge_symbol) or {}).get("dv01", 0.0))
        unit = h * srv.specs[self.hedge_symbol].multiplier
        if unit <= 0:
            return
        n = max(1, min(self.clip, int(round(abs(dv01) / unit))))
        if dv01 > 0:
            px = arena.best_bid(self.hedge_symbol)
            side = "sell"
        else:
            px = arena.best_ask(self.hedge_symbol)
            side = "buy"
        if px:
            await arena.order(self, self.hedge_symbol, side, n, px, "ioc")
            self.hedge_trades += 1


class ABSInvestor(SimBot):
    """Buys a deal's tranches at issue (§13.3) and holds them.

    Indicates `weights[tranche] × cash` worth at the top of the offered
    range for A/B (the sure allocation) and mid-range for the auctioned
    equity tranche."""

    preset = "abs_investor"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 3_000_000.0,
                 weights: dict | None = None, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.weights = weights or {"A": 0.4, "B": 0.25, "E": 0.25}

    def ipo_indication(self, deal: dict[str, Any],
                       cash: float) -> tuple[int, float] | None:
        if deal.get("kind") != "abs":
            return None
        w = float(self.weights.get(str(deal["symbol"]).rsplit("_", 1)[-1], 0.0))
        lo, hi = deal["offer_range"]
        px = (lo + hi) / 2 if deal.get("auction") else hi
        unit = px * float(deal.get("unit_value", 10.0))
        qty = min(int(deal["shares"]), int(self.cash * w / unit)) if unit > 0 else 0
        return (qty, px) if qty > 0 else None

    async def act(self, arena: "HeadlessArena") -> None:
        return None              # buy at issue, hold to the end


#: Added to the field automatically when the week has securitized_enabled.
SECURITIZED_POPULATION: list[tuple[str, dict]] = [
    ("mbs_mm", {"team_id": "mbs_mm"}),
    ("mbs_holder", {"team_id": "mbs_hedged", "hedge": True}),
    ("mbs_holder", {"team_id": "mbs_unhedged", "hedge": False}),
    ("abs_investor", {"team_id": "abs_investor_1"}),
    ("abs_investor", {"team_id": "abs_investor_2", "cash": 2_000_000.0,
                      "weights": {"A": 0.3, "B": 0.3, "E": 0.4}}),
]


# ---------------------------------------------------------------------------
# World market (M14 §14.5–§14.6)
# ---------------------------------------------------------------------------

def regional_symbols(arena: "HeadlessArena") -> list[str]:
    """The Tokyo / London names and the ADR listed on the bot's venue."""
    from plugins.instruments.regional import handles
    srv = arena.server
    return [s for s in srv.books if handles(srv.specs[s])]


def adr_fair(arena: "HeadlessArena", sym: str) -> float:
    """An ADR's fair value off its EXTERNAL references: the home listing's
    shared fundamental (the desk's Tokyo feed) and the venue's FX mark —
    SONY × ratio ÷ USDJPY × (1 + basis)."""
    srv = arena.server
    spec = srv.specs[sym]
    p = spec.params
    home = arena.anchor(spec.underlying)
    pair = str(p.get("fx_pair", "USDJPY"))
    fx_px = arena.ref(pair) or arena.anchor(pair)
    if home <= 0 or fx_px <= 0:
        return 0.0
    return (home * float(p.get("adr_ratio", 1.0)) / fx_px
            * (1.0 + float(p.get("adr_basis", 0.0))))


class RegionalMarketMaker(SimBot):
    """A regional desk quoting SONY, SONY_US, N225_1 and FTSE100_1 around the
    VENUE MARK, in its region's pre-open (limit orders into the opening
    auction), open and pre-close; nothing while the region is shut.

    The desk has no overnight model: in the pre-open its quotes sit around
    the mark frozen at the last close. So when news moved a name while its
    region slept (a Tokyo-hours shock on the ADR), those stale quotes are
    what an informed trader crosses in the opening auction — and the gap is
    what the venue's mark then jumps to (§14.1).
    """

    preset = "region_mm"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 2_000_000.0,
                 half_spread_bps: float = 10.0, requote_every: int = 3,
                 skew_ticks: float = 2.0, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.half_spread_bps = half_spread_bps
        self.requote_every = requote_every
        self.skew_ticks = skew_ticks

    @staticmethod
    def size_of(spec: Any) -> tuple[int, int]:
        """(quote size, inventory cap) per class: shares / contracts."""
        if spec.asset_class == "future":
            return 2, 10
        if spec.lot_size > 1:
            return spec.lot_size, 5 * spec.lot_size
        return 50, 300

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("regions_enabled"):
            return
        srv = arena.server
        for i, sym in enumerate(regional_symbols(arena)):
            phase = srv.regions.symbol_phase(sym)
            if phase == "closed" or (srv.tick + i) % self.requote_every:
                continue
            arena.cancel_all(self, sym)
            mark = arena.ref(sym)
            if mark <= 0:
                continue
            spec = srv.specs[sym]
            tick = spec.tick_size
            size, cap = self.size_of(spec)
            pos = self.position(sym)
            half = max(tick, mark * self.half_spread_bps / 1e4)
            shift = -self.skew_ticks * tick * pos / cap if cap else 0.0
            bid = _snap(mark + shift - half, tick, down=True)
            ask = _snap(mark + shift + half, tick, down=False)
            if ask <= bid:
                ask = round(bid + tick, 6)
            otype = ("limit" if phase != "open"
                     else "post_only" if arena.allows("post_only_allowed")
                     else "limit")
            if pos < cap:
                await arena.order(self, sym, "buy", size, bid, otype)
            if pos > -cap:
                await arena.order(self, sym, "sell", size, ask, otype)


class AdrArbTrader(SimBot):
    """Trades an ADR against its home listing × FX.

    fair = SONY (the shared fundamental — the home market's feed) ÷ USDJPY
    (the venue's FX mark). While the US is OPEN it lifts / hits any quote
    `threshold_bp` through fair, IOC — at the open that is the regional
    desk's pre-open quotes, still sitting at the last close when news moved
    SONY overnight — and closes the position once the touch is back within
    `exit_bp` of fair. In the PRE-CLOSE it offers what is left into the
    closing cross. It sends nothing in the pre-open (an auction prints at
    the max-volume price, which with one stale quote and one informed order
    is the informed order's own limit: no edge) or while the US is shut.

    Its P&L should come from the first minutes of the US session — the
    London/US overlap, where the gap is (§14.6).
    """

    preset = "adr_arb"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 500_000.0,
                 threshold_bp: float = 30.0, entry_bp: float = 20.0,
                 exit_bp: float = 25.0, clip: int = 100,
                 max_shares: int = 400, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.threshold_bp = threshold_bp
        self.entry_bp = entry_bp
        self.exit_bp = exit_bp
        self.clip = clip
        self.max_shares = max_shares
        self.trades = 0
        self.edges_bp: list[float] = []

    def _room(self, side: str, sym: str) -> int:
        pos = self.position(sym)
        return max(0, self.max_shares - pos if side == "buy"
                   else self.max_shares + pos)

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("regions_enabled"):
            return
        from plugins.instruments.regional import is_adr
        srv = arena.server
        for sym in regional_symbols(arena):
            if not is_adr(srv.specs[sym]):
                continue
            phase = srv.regions.symbol_phase(sym)
            if phase in ("closed", "preopen"):
                continue
            fair = adr_fair(arena, sym)
            if fair <= 0:
                continue
            tick = srv.specs[sym].tick_size
            pos = self.position(sym)
            if phase == "preclose":
                arena.cancel_all(self, sym)
                if pos:                  # hand what is left to the closing cross
                    side = "sell" if pos > 0 else "buy"
                    px = fair * (1 - self.exit_bp / 1e4 if pos > 0
                                 else 1 + self.exit_bp / 1e4)
                    await arena.order(self, sym, side, abs(pos),
                                      _snap(px, tick, down=pos > 0), "limit")
                continue
            ask, bid = arena.best_ask(sym), arena.best_bid(sym)
            if ask and fair / ask - 1.0 > self.threshold_bp / 1e4:
                qty = min(self.clip, arena.best_size(sym, "ask"), self._room("buy", sym))
                if qty > 0:
                    await arena.order(self, sym, "buy", qty, ask, "ioc")
                    self.trades += 1
                    self.edges_bp.append((fair / ask - 1.0) * 1e4)
                continue
            if bid and bid / fair - 1.0 > self.threshold_bp / 1e4:
                qty = min(self.clip, arena.best_size(sym, "bid"), self._room("sell", sym))
                if qty > 0:
                    await arena.order(self, sym, "sell", qty, bid, "ioc")
                    self.trades += 1
                    self.edges_bp.append((bid / fair - 1.0) * 1e4)
                continue
            if pos > 0 and bid and bid >= fair * (1 - self.exit_bp / 1e4):
                await arena.order(self, sym, "sell",
                                  min(pos, arena.best_size(sym, "bid")), bid, "ioc")
            elif pos < 0 and ask and ask <= fair * (1 + self.exit_bp / 1e4):
                await arena.order(self, sym, "buy",
                                  min(-pos, arena.best_size(sym, "ask")), ask, "ioc")


class FXFlowTrader(SimBot):
    """FX house flow: small marketable orders in the USD pairs, `rate` per
    tick × regions.overlap_factor — so twice as busy in the London/US
    overlap (§14.1). Mean-reverting in inventory past `max_lots`."""

    preset = "fx_flow"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 500_000.0,
                 rate: float = 0.25, max_qty: int = 3, max_lots: int = 60,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.rate = rate
        self.max_qty = max_qty
        self.max_lots = max_lots
        self.orders_by_factor: dict[float, int] = {}

    async def act(self, arena: "HeadlessArena") -> None:
        if not (arena.allows("regions_enabled") and arena.allows("fx_enabled")):
            return
        from exchange.regions import overlap_factor, ticks_per_day
        from plugins.instruments.fx_math import BASE, PAIRS
        srv = arena.server
        factor = overlap_factor(srv.regions.session_tick() % ticks_per_day())
        if random.random() > self.rate * factor:
            return
        pairs = [p for p, (b, q, _) in PAIRS.items()
                 if BASE in (b, q) and p in srv.books]
        if not pairs:
            return
        sym = random.choice(pairs)
        pos = self.position(sym)
        side = random.choice(("buy", "sell"))
        if abs(pos) >= self.max_lots:
            side = "sell" if pos > 0 else "buy"
        px = arena.best_ask(sym) if side == "buy" else arena.best_bid(sym)
        if not px:
            return
        await arena.order(self, sym, side, random.randint(1, self.max_qty), px, "ioc")
        self.orders_by_factor[factor] = self.orders_by_factor.get(factor, 0) + 1


class RegionFlowTrader(SimBot):
    """Local flow in the Tokyo / London names (and the ADR): small
    marketable orders while the instrument's region is open — one lot of
    SONY, one index contract, a few ADRs — mean-reverting past `max_units`.
    Without it the regional desk would quote into an empty room."""

    preset = "region_flow"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 1_000_000.0,
                 rate: float = 0.3, max_lots: int = 4, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.rate = rate
        self.max_lots = max_lots

    async def _join_auctions(self, arena: "HeadlessArena") -> None:
        """M16: one marketable limit per name into an intraday call (the
        Xetra midday auction), so the call has something to cross."""
        srv = arena.server
        done = self.__dict__.setdefault("_auction_done", {})
        for sym in regional_symbols(arena):
            if srv.regions.symbol_phase(sym) != "auction":
                done.pop(sym, None)
                continue
            if done.get(sym):
                continue
            done[sym] = True
            mark = arena.ref(sym)
            if mark <= 0:
                continue
            spec = srv.specs[sym]
            side = random.choice(("buy", "sell"))
            px = _snap(mark * (1.0015 if side == "buy" else 0.9985),
                       spec.tick_size, down=side == "sell")
            unit = 1 if spec.asset_class == "future" else max(10, spec.lot_size)
            await arena.order(self, sym, side, unit, px, "limit")

    async def act(self, arena: "HeadlessArena") -> None:
        world = getattr(arena.server, "world", None)
        if world is not None and world.active and arena.allows("regions_enabled"):
            await self._join_auctions(arena)
        if not arena.allows("regions_enabled") or random.random() > self.rate:
            return
        srv = arena.server
        live = [s for s in regional_symbols(arena)
                if srv.regions.symbol_phase(s) == "open"
                and not srv.specs[s].params.get("connect")]   # M16: offshore flow
        if not live:
            return
        sym = random.choice(live)
        world = getattr(srv, "world", None)
        if world is not None and world.active:
            # M16: thin EM house flow / the overlap boost (WorldEngine.flow_factor).
            from exchange.regions import ticks_per_day
            f = world.flow_factor(srv.regions.region_of(sym),
                                  srv.regions.session_tick() % ticks_per_day())
            if f < 1.0 and random.random() > f:
                return
        spec = srv.specs[sym]
        unit = (1 if spec.asset_class == "future"
                else spec.lot_size if spec.lot_size > 1 else 10)
        pos = self.position(sym)
        side = random.choice(("buy", "sell"))
        if abs(pos) >= self.max_lots * unit:
            side = "sell" if pos > 0 else "buy"
        px = arena.best_ask(sym) if side == "buy" else arena.best_bid(sym)
        if px:
            await arena.order(self, sym, side, unit, px, "ioc")


#: Added to the field automatically when the week has regions_enabled. The
#: ADR arbitrageur acts before the regional desk, so at the US open it sees
#: the desk's pre-open quotes before they are refreshed.
REGIONS_POPULATION: list[tuple[str, dict]] = [
    ("adr_arb", {"team_id": "adr_arb"}),
    ("region_mm", {"team_id": "region_mm"}),
    ("region_flow", {"team_id": "region_flow"}),
    ("fx_flow", {"team_id": "fx_flow"}),
]


# ---------------------------------------------------------------------------
# World presets (M16 §16.10)
# ---------------------------------------------------------------------------

def world_symbols(arena: "HeadlessArena") -> list[str]:
    """The §16.4 names listed on the bot's venue."""
    from plugins.instruments.world import SYMBOLS
    return [s for s in arena.server.books if s in SYMBOLS]


class WorldMarketMaker(RegionalMarketMaker):
    """The regional desk in a world week: quotes every regional name while
    its region is open (pre-open / pre-close: limit orders into the cross),
    PULLS its quotes at a lunch break and requotes at the reopen, and joins
    an intraday call (the Xetra midday auction) once with limit orders
    around the mark, then waits for the cross. A house bot in the sim (an
    onshore dealer: exempt from convertibility, §16.5)."""

    preset = "world_mm"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 5_000_000.0, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self._phase: dict[str, str] = {}
        self.auction_quotes = 0
        self.break_pulls = 0

    @staticmethod
    def size_of(spec: Any) -> tuple[int, int]:
        """A deeper inventory than the M14 desk: the EM twins and the
        Connect arbitrageur all lean on it."""
        if spec.asset_class == "future":
            return 2, 10
        if spec.lot_size > 1:
            return spec.lot_size, 20 * spec.lot_size
        return 50, 1000

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows("regions_enabled"):
            return
        srv = arena.server
        for i, sym in enumerate(regional_symbols(arena)):
            phase = srv.regions.symbol_phase(sym)
            was = self._phase.get(sym)
            self._phase[sym] = phase
            if phase == "break":
                if was != "break":
                    arena.cancel_all(self, sym)
                    self.break_pulls += 1
                continue
            if phase == "closed":
                continue
            if phase == "auction":
                if was == "auction":
                    continue
                arena.cancel_all(self, sym)
                force = True
            else:
                force = was == "break"
                if not force and (srv.tick + i) % self.requote_every:
                    continue
                arena.cancel_all(self, sym)
            mark = arena.ref(sym)
            if mark <= 0:
                continue
            spec = srv.specs[sym]
            tick = spec.tick_size
            size, cap = self.size_of(spec)
            pos = self.position(sym)
            half = max(tick, mark * self.half_spread_bps / 1e4)
            shift = -self.skew_ticks * tick * pos / cap if cap else 0.0
            bid = _snap(mark + shift - half, tick, down=True)
            ask = _snap(mark + shift + half, tick, down=False)
            if ask <= bid:
                ask = round(bid + tick, 6)
            otype = ("limit" if phase != "open"
                     else "post_only" if arena.allows("post_only_allowed")
                     else "limit")
            if phase == "auction":
                self.auction_quotes += 1
            if pos < cap:
                await arena.order(self, sym, "buy", size, bid, otype)
            if pos > -cap:
                await arena.order(self, sym, "sell", size, ask, otype)
            del force


class ConnectArbTrader(SimBot):
    """Buys MOUTAI through Connect (§16.7) when the shadow market trades
    near its fundamental (the HKEX-side read of the onshore name), up to
    `max_shares`; it does not read the halt (it learns from the
    CONNECT_CLOSED rejections) and it keeps buying until the northbound
    daily quota answers CONNECT_QUOTA, after which it waits for the next
    SHANGHAI open."""

    preset = "connect_arb"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 3_000_000.0,
                 symbol: str = "MOUTAI", threshold_bp: float = 40.0,
                 max_shares: int = 1000, act_every: int = 2, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.symbol = symbol
        self.threshold_bp = threshold_bp
        self.max_shares = max_shares
        self.act_every = act_every
        self.attempts = 0
        self.fills_seen = 0

    async def act(self, arena: "HeadlessArena") -> None:
        srv = arena.server
        world = getattr(srv, "world", None)
        if (world is None or not world.active or self.symbol not in srv.books
                or srv.tick % self.act_every):
            return
        if srv.regions.symbol_phase(self.symbol) != "open" and srv.tick % 10:
            return               # a closed shadow market: probe now and then
        spec = srv.specs[self.symbol]
        lot = max(1, spec.lot_size)
        fair = arena.anchor(self.symbol) or arena.ref(self.symbol)
        ask = arena.best_ask(self.symbol) or arena.ref(self.symbol)
        if not ask or fair <= 0 or self.position(self.symbol) + lot > self.max_shares:
            return
        if ask <= fair * (1 + self.threshold_bp / 1e4):
            self.attempts += 1
            await arena.order(self, self.symbol, "buy", lot,
                              _snap(ask, spec.tick_size, down=False), "limit")


class _EMTrader(SimBot):
    """Shared plumbing of the emerging-market twins (§16.10)."""

    role = "trader"

    def _cash(self, ccy: str) -> float:
        return float(self.portfolio.cash_by_ccy.get(ccy, 0.0))

    def _pending(self, ccy: str) -> float:
        return sum(float(l["amount"]) for l in self.portfolio.pending_settlements
                   if l["ccy"] == ccy)

    def brl_exposure_usd(self, arena: "HeadlessArena", ccy: str = "BRL",
                         pair: str = "USDBRL") -> float:
        """USD value of everything held in `ccy`: cash + pending legs +
        the local equities at their marks."""
        rate = arena.ref(pair)
        if rate <= 0:
            return 0.0
        local = self._cash(ccy) + self._pending(ccy)
        srv = arena.server
        for sym, qty in self.portfolio.positions.items():
            if qty and srv.specs[sym].currency == ccy and srv.specs[sym].asset_class != "fx":
                local += qty * arena.ref(sym) * srv.specs[sym].multiplier
        return local / rate

    async def _clip(self, arena: "HeadlessArena", sym: str, side: str,
                    qty: int) -> None:
        px = arena.best_ask(sym) if side == "buy" else arena.best_bid(sym)
        if px and qty > 0:
            await arena.order(self, sym, side, qty, px, "ioc")


class EMCarryTrader(_EMTrader):
    """Converts `brl_usd` dollars into BRL (sells USDBRL: an inflow, allowed
    any time), buys up to `equity_shares` PETR4 while São Paulo is open and
    holds the rest as BRL cash for the carry. Unhedged (the acceptance twin
    of EMHedgedTrader, §16.14)."""

    preset = "em_carry"

    def __init__(self, team_id: str, cash: float = 500_000.0,
                 brl_usd: float = 60_000.0, equity: str = "PETR4",
                 equity_shares: int = 800, clip_lots: int = 10,
                 act_every: int = 2, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.brl_usd = brl_usd
        self.equity = equity
        self.equity_shares = equity_shares
        self.clip_lots = clip_lots
        self.act_every = act_every

    async def build(self, arena: "HeadlessArena") -> None:
        srv = arena.server
        if "USDBRL" not in srv.books:
            return
        target = int(self.brl_usd // 1_000)
        have = -self.position("USDBRL")
        if have < target:
            await self._clip(arena, "USDBRL", "sell", min(self.clip_lots, target - have))
            return
        if (self.equity in srv.books and srv.regions.symbol_phase(self.equity) == "open"
                and self.position(self.equity) < self.equity_shares):
            lot = max(1, srv.specs[self.equity].lot_size)
            await self._clip(arena, self.equity, "buy", lot)

    async def act(self, arena: "HeadlessArena") -> None:
        srv = arena.server
        world = getattr(srv, "world", None)
        if world is None or not world.active or srv.tick % self.act_every:
            return
        await self.build(arena)


class EMHedgedTrader(EMCarryTrader):
    """EMCarryTrader plus a long NDF_USDBRL_1M sized to its BRL exposure
    (USD 1,000 per lot): the NDF is USD-settled, so it hedges the BRL that
    capital controls can trap (§16.4)."""

    preset = "em_hedged"

    def __init__(self, team_id: str, ndf: str = "NDF_USDBRL_1M",
                 rebalance_lots: int = 3, **kwargs: Any) -> None:
        super().__init__(team_id, **kwargs)
        self.ndf = ndf
        self.rebalance_lots = rebalance_lots

    async def act(self, arena: "HeadlessArena") -> None:
        srv = arena.server
        world = getattr(srv, "world", None)
        if world is None or not world.active or srv.tick % self.act_every:
            return
        await self.build(arena)
        if self.ndf not in srv.books:
            return
        want = int(round(self.brl_exposure_usd(arena) / 1_000.0))
        have = self.position(self.ndf)
        gap = want - have
        if abs(gap) >= self.rebalance_lots:
            await self._clip(arena, self.ndf, "buy" if gap > 0 else "sell",
                             min(abs(gap), self.clip_lots))


class RepatriationTrader(_EMTrader):
    """Buys PETR4 with BRL, SELLS it at session tick `sell_at`, then tries
    to bring the BRL home EVERY tick: a USDBRL buy (pays BRL) sized to its
    convertible balance. Before the sale settles (T+2) that is
    UNSETTLED_CASH; while the currency is shut the order queues (one at a
    time); when a window reopens it converts — paying any capital-control
    levy (§16.14)."""

    preset = "repatriation"

    def __init__(self, team_id: str, cash: float = 300_000.0,
                 brl_usd: float = 25_000.0, equity: str = "PETR4",
                 equity_shares: int = 600, sell_at: int = 1000,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.brl_usd = brl_usd
        self.equity = equity
        self.equity_shares = equity_shares
        self.sell_at = sell_at
        self.sold_tick: int | None = None
        self.tries = 0
        self.conversions: list[dict[str, Any]] = []
        self._last_lots = 0

    async def act(self, arena: "HeadlessArena") -> None:
        srv = arena.server
        world = getattr(srv, "world", None)
        if world is None or not world.active or "USDBRL" not in srv.books:
            return
        st = srv.regions.session_tick()
        eq = self.equity
        if self.sold_tick is None and st < self.sell_at:
            target = int(self.brl_usd // 1_000)
            if -self.position("USDBRL") < target and srv.tick % 2 == 0:
                await self._clip(arena, "USDBRL", "sell", min(10, target - (-self.position("USDBRL"))))
            elif (eq in srv.books and srv.regions.symbol_phase(eq) == "open"
                  and self.position(eq) < self.equity_shares and srv.tick % 2 == 0):
                await self._clip(arena, eq, "buy", max(1, srv.specs[eq].lot_size))
            return
        if self.position(eq) > 0:
            if srv.regions.symbol_phase(eq) == "open":
                await self._clip(arena, eq, "sell", self.position(eq))
                if self.position(eq) <= 0:
                    self.sold_tick = st
            return
        if self.sold_tick is None:
            self.sold_tick = st
        # Bring the BRL home: one USDBRL buy at a time (a queued one counts).
        if world.conv.queued_for(self.team_id):
            return
        rate = arena.ref("USDBRL")
        if rate <= 0:
            return
        bal = world.conv.convertible_balance(self.portfolio, "BRL")
        lots = int(bal // (1_000 * rate * 1.002))
        lots = min(lots, 50) if lots > 0 else 1        # 1 lot: probes the rule
        self.tries += 1
        ask = arena.best_ask("USDBRL") or rate
        await arena.order(self, "USDBRL", "buy", lots, ask * 1.001, "limit")


#: Added to the field automatically when the week has world_enabled with a
#: non-identity preset (sim/arena.py). The world desk takes the regional
#: desk's seat. House bots of the run (onshore dealers): WORLD_HOUSE_IDS.
WORLD_POPULATION: list[tuple[str, dict]] = [
    ("world_mm", {"team_id": "region_mm"}),
    ("connect_arb", {"team_id": "connect_arb"}),
    ("em_carry", {"team_id": "em_carry"}),
    ("em_hedged", {"team_id": "em_hedged"}),
    ("repatriation", {"team_id": "repatriation"}),
]
WORLD_HOUSE_IDS: tuple[str, ...] = ("region_mm", "fx_mm")


# ---------------------------------------------------------------------------
# Registry + population builder
# ---------------------------------------------------------------------------

BOT_PRESETS: dict[str, Callable[..., SimBot]] = {
    "passive_mm": PassiveMarketMaker,
    "aggressive_mm": AggressiveMarketMaker,
    "hedged_mm": HedgedMarketMaker,
    "momentum": MomentumTrader,
    "mean_reversion": MeanReversionTrader,
    "noise": NoiseTrader,
    "control": DoNothing,
    "leveraged_punter": LeveragedPunter,
    "shock_predictor": ShockPredictor,
    "arb": CrossVenueArbitrageur,
    "commodity_mm": CommodityMarketMaker,
    "calendar_spread": CalendarSpreadTrader,
    "bond_mm": BondMarketMaker,
    "curve_trader": CurveTrader,
    "fx_mm": FXMarketMaker,
    "triangle_arb": TriangleArbTrader,
    "carry": CarryTrader,
    "options_mm": OptionsMarketMaker,
    "straddle": StraddleTrader,
    "option_flow": OptionFlowTrader,
    "mbs_mm": MBSDealer,
    "mbs_holder": MBSHolder,
    "abs_investor": ABSInvestor,
    "region_mm": RegionalMarketMaker,
    "adr_arb": AdrArbTrader,
    "region_flow": RegionFlowTrader,
    "fx_flow": FXFlowTrader,
    # M16 world presets
    "world_mm": WorldMarketMaker,
    "connect_arb": ConnectArbTrader,
    "em_carry": EMCarryTrader,
    "em_hedged": EMHedgedTrader,
    "repatriation": RepatriationTrader,
    "flash_sniper": FlashSniper,
}

# The default balance-testing field: two market makers of opposite style,
# one of each signal trader, uninformed flow, a control, and both flavours
# of shock predictor so the report can compare them directly.
DEFAULT_POPULATION: list[tuple[str, dict]] = [
    ("passive_mm", {"team_id": "mm_passive", "skew": 0.4}),
    ("aggressive_mm", {"team_id": "mm_aggressive"}),
    ("momentum", {"team_id": "momentum_1"}),
    ("mean_reversion", {"team_id": "reversion_1"}),
    ("noise", {"team_id": "noise_1"}),
    ("noise", {"team_id": "noise_2"}),
    ("control", {"team_id": "control"}),
    ("leveraged_punter", {"team_id": "punter"}),
    ("shock_predictor", {"team_id": "predictor_insider", "insider": True}),
    ("shock_predictor", {"team_id": "predictor_timing", "insider": False}),
]


def make_population(
    spec: list[tuple[str, dict]] | None = None,
    schedule: list["ScheduledShock"] | None = None,
    symbols: list[str] | None = None,
) -> list[SimBot]:
    """Instantiate a bot population.

    Shock predictors receive the shock schedule; everyone else is blind to it.
    """
    bots: list[SimBot] = []
    for preset, kwargs in (spec or DEFAULT_POPULATION):
        cls = BOT_PRESETS[preset]
        kwargs = dict(kwargs)
        if preset == "shock_predictor":
            kwargs.setdefault("schedule", schedule or [])
        if symbols is not None:
            kwargs.setdefault("symbols", symbols)
        bots.append(cls(**kwargs))
    return bots


# ---------------------------------------------------------------------------
# Hedge-fund weeks (M18 §18.2, §18.12): house LPs and the acceptance field
# ---------------------------------------------------------------------------

class LPAllocator:
    """A house LP, in-process (the simulator twin of trader/flow_bots.HouseLP).

    NOT a SimBot: it has no seat, no portfolio and no roster entry — it is a
    house account (`house:<lp_id>`) that reads every hedge fund's FirmState
    (sim/arena.py routes them to it) and, after each PERIOD_CLOSE, sends the
    flows of exchange/firm_types/lp_model.plan as `subscribe` / `redeem`
    FirmInstructions through the normal handler — spread over
    FIRM_INSTRUCTION_SPREAD_TICKS ticks, metered on the house quota.
    """

    def __init__(self, style: Any, lp_id: str | None = None) -> None:
        self.style = style
        self.lp_id = lp_id or f"house_lp_{style.name}"
        self.states: dict[str, dict] = {}
        self.client: Any = None               # a SimClient, set by the arena
        self._decide_at: int | None = None
        self._queue: list[tuple[str, str, float]] = []   # (firm, action, amount)
        self._per_tick = 1
        self.sent: list[tuple[int, str, str, float]] = []

    def on_firm_message(self, msg: Any) -> None:
        if msg.type == "firm_state":
            self.states[msg.firm_id] = msg.model_dump()
        elif msg.type == "firm_event" and msg.event == "PERIOD_CLOSE":
            # Every fund closes on the same day: decide once, on the
            # post-close states (they are flushed in the same tick).
            if self._decide_at is None:
                self._decide_at = -1

    async def step(self, arena: "HeadlessArena") -> None:
        from exchange.firm_types.lp_model import plan
        from shared.messages import FirmInstruction
        srv = arena.server
        tick = srv.tick
        if self._decide_at == -1:
            self._decide_at = None
            flows = plan(self.states, self.style, self.lp_id)
            self._queue = [(fid, "subscribe" if amt > 0 else "redeem", abs(amt))
                           for fid, amt in sorted(flows.items())]
            self._per_tick = max(1, -(-len(self._queue)
                                      // config.FIRM_INSTRUCTION_SPREAD_TICKS))
        if not self._queue:
            return
        batch, self._queue = (self._queue[:self._per_tick],
                              self._queue[self._per_tick:])
        for fid, action, amount in batch:
            await srv.firms.handle_instruction(self.client, FirmInstruction(
                firm_id=fid, action=action, params={"amount": round(amount, 2)},
                request_id=f"{self.lp_id}:{tick}:{fid}"), self.lp_id)
            self.sent.append((tick, fid, action, amount))


class FundTreasurer:
    """The student decision the sim's seat bots do not make (Level 9): after
    each PERIOD_CLOSE, put the fund's treasury cash to work — `allocate` it
    to the seats in equal parts, keeping `reserve_frac` of NAV in the
    treasury for redemptions. Sent from one of the fund's own seats (a
    student instruction, quota-metered like any other). The §18.12 steady
    fund keeps a reserve and spreads it evenly; the punter fund hands
    everything to its most-levered seat (paying down the prime broker) —
    which is why its redemptions end in forced deleveraging."""

    def __init__(self, firm_id: str, seat: str, reserve_frac: float,
                 mode: str = "equal") -> None:
        self.firm_id = firm_id
        self.seat = seat
        self.reserve_frac = float(reserve_frac)
        self.mode = mode                      # "equal" | "neediest"
        self.client: Any = None
        self._due = False

    def on_firm_message(self, msg: Any) -> None:
        if (msg.type == "firm_event" and msg.event == "PERIOD_CLOSE"
                and msg.firm_id == self.firm_id):
            self._due = True

    async def step(self, arena: "HeadlessArena") -> None:
        from shared.messages import FirmInstruction
        if not self._due:
            return
        self._due = False
        srv = arena.server
        firm = srv.firms.firms.get(self.firm_id)
        if firm is None or not firm.live:
            return
        payable = float(sum(float(x.get("amount", 0.0))
                            for x in firm.state.get("payables") or []))
        spare = (float(firm.treasury_by_ccy.get("USD", 0.0)) - payable
                 - self.reserve_frac * max(0.0, firm.balance_sheet.equity))
        seats = [b for b in firm.seats if b in srv.portfolios
                 and not srv.portfolios[b].liquidated]
        if spare < 1_000 or not seats:
            return
        if self.mode == "neediest":
            seats = [min(seats, key=lambda b: srv.portfolios[b].cash)]
        for b in seats:
            await srv.firms.handle_instruction(self.client, FirmInstruction(
                firm_id=self.firm_id, action="allocate",
                params={"from": "treasury", "to": b,
                        "amount": int(spare / len(seats) * 100) / 100},
                request_id=f"treasurer:{srv.tick}:{b}"), self.seat)


def lp_styles(scenario: Any) -> list[Any]:
    """The week's LP styles: firms.types.hedge_fund.lps, else the defaults."""
    from exchange.firm_types.lp_model import DEFAULT_STYLES, LPStyle
    raw = (((getattr(scenario, "firms", None) or {}).get("types") or {})
           .get("hedge_fund") or {}).get("lps")
    if not raw:
        return list(DEFAULT_STYLES)
    return [LPStyle.from_dict(r) for r in raw]


#: The §18.12 acceptance field for a hedge-fund week (`desk=` names the
#: roster team, sim/arena.py): a steady fund (two hedged market makers and a
#: passive one, low vol), a punter fund (two leveraged punters and uninformed
#: flow), and the rates week's dealer + curve trader as the venue's furniture
#: (desk "house": house bots for the run, never incorporated).
HEDGE_FUND_POPULATION: list[tuple[str, dict]] = [
    ("hedged_mm", {"team_id": "steady_mm_1", "desk": "steady", "treasury_reserve": 0.30}),
    ("hedged_mm", {"team_id": "steady_mm_2", "desk": "steady"}),
    ("passive_mm", {"team_id": "steady_mm_3", "skew": 0.4, "desk": "steady"}),
    ("leveraged_punter", {"team_id": "punter_1", "desk": "punter", "treasury_reserve": 0.0,
                          "treasury_mode": "neediest",
                          "clip": 400, "every": 5}),
    ("leveraged_punter", {"team_id": "punter_2", "desk": "punter", "clip": 400, "every": 5}),
    ("leveraged_punter", {"team_id": "punter_3", "desk": "punter", "clip": 400, "every": 5}),
    ("noise", {"team_id": "flow_1", "desk": "steady"}),
    ("bond_mm", {"team_id": "bond_mm", "desk": "house"}),
    ("curve_trader", {"team_id": "curve_trader", "desk": "house"}),
]


# M21 credit weeks (§21.10): CDSMarketMaker, BasisTrader, CreditHedger and
# ProtectionSeller live in sim/credit_bots.py, which adds its presets to
# BOT_PRESETS when it loads (a plain import: safe whichever loads first).
import sim.credit_bots  # noqa: E402,F401

# M22 ETF weeks (§22.4, §22.6): ETFArbBot (the house AP), ETFFlow and
# StudentAP live in sim/etf_bots.py, registered the same way.
import sim.etf_bots  # noqa: E402,F401

# M25 hybrid weeks (§25.7): HybridDealer, the house convert arb, ConvertArb,
# OutrightCBBuyer and PreferredYieldBuyer live in sim/hybrid_bots.py.
import sim.hybrid_bots  # noqa: E402,F401
# M23 vol weeks (§23.7): VXMarketMaker, ShortVolCarry, TermStructureTrader and
# VarianceBuyer live in sim/vol_bots.py (same registration pattern).
import sim.vol_bots  # noqa: E402,F401

# M24 funding weeks (§24.9): the house central bank, the MMF desk and its
# investors, and the funding cast live in sim/funding_bots.py, registered
# the same way.
import sim.funding_bots  # noqa: E402,F401
# M26 structured weeks (§26.7): RetailNoteBuyer (house), NoteIssuerBank,
# NaiveNoteBuyer, NoteValueBuyer and BarrierHunter live in
# sim/structured_bots.py (same registration pattern).
import sim.structured_bots  # noqa: E402,F401

# M27 extended-firm weeks (§27.14): FloatInvestor, LiabilityHedger,
# EquityAllocator, LeveredLong and the house FundAllocator live in
# sim/extended_firm_bots.py, registered the same way.
import sim.extended_firm_bots  # noqa: E402,F401

# M27 spread weeks (§27.14): the combo maker, the spread traders, the call
# writer and the early exerciser live in sim/combo_bots.py (same pattern).
import sim.combo_bots  # noqa: E402,F401
