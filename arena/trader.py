"""
arena.trader — derive Trader, implement on_tick(). That's the whole job.

The plumbing underneath (trader/trader.py) connects, authenticates,
tracks your portfolio, and calls your hooks at the right moments. Its
first log line names the venue it dialled and where that address came
from (shell, `.env`, or the built-in default) — read it before debugging
a connection: `make register` leaves EXCHANGE_HOST=<hosted arena> in
`.env`, so `EXCHANGE_HOST=localhost` is needed for local play.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod

import trader.config as _config
from shared.messages import (ExerciseNotice, ExerciseRequest, IPOSubscribe,
                             PrimaryOrder, PrimaryResult, Signal, TradeExecution)
from trader.trader import MarketData, Portfolio, Strategy, TraderBot

logger = logging.getLogger(__name__)


class Trader(ABC):
    """Your algorithmic trader. Subclass and implement on_tick().

    Example — buy anything falling 1% below its 20-tick average:

        class MyTrader(Trader):
            def on_tick(self, market, portfolio):
                for sym in market.symbols():
                    hist = market.prices(sym)
                    if len(hist) < 20:
                        continue
                    avg = sum(hist[-20:]) / 20
                    mid = market.mid_price(sym)
                    if mid < avg * 0.99 and portfolio.can_buy(sym, 5, mid):
                        return Signal(symbol=sym, side="buy",
                                      quantity=5, price=market.best_ask(sym))
                return None

        if __name__ == "__main__":
            MyTrader().run()

    Run with:  TEAM_ID=<your_trader_id> python -m team.trader
    """

    # ── The hooks (override these) ──────────────────────────────────────

    @abstractmethod
    def on_tick(self, market: MarketData, portfolio: Portfolio) -> Signal | None:
        """Called every tick. Return a Signal to trade, or None to sit out.

        market     .symbols() .mid_price(s) .best_bid(s) .best_ask(s)
                   .spread(s) .prices(s) → recent mids, oldest first
        portfolio  .cash .positions .can_buy(s, qty, px) .can_sell(s, qty)
        """

    def on_fill(self, side: str, symbol: str, quantity: int,
                price: float) -> None:
        """Called when one of YOUR orders executes. Default: nothing."""

    def on_event(self, event: str, message: str, data: dict) -> None:
        """Market news: SHOCK, CALENDAR, CALENDAR_EVENT, DIVIDEND, IPO_*, …

        `data` carries the specifics (e.g. CALENDAR → data["events"] lists
        upcoming events with tick and magnitude but never direction).
        Under the earned-leverage regime you also receive "MARGIN_CALL" (your
        equity has fallen below the call ratio — de-risk) and "LIQUIDATION"
        (you were force-flattened). "FEE_SCHEDULE" arrives immediately at
        connect, and again whenever the venue reprices: data["taker"] and
        data["rebate"] are what this venue charges you, as fractions of
        notional. Futures weeks add "ROLL" (a front month expires soon —
        data["next_symbol"] is where to roll), "EXPIRY" (it was cash-settled;
        see on_expiry) and "LISTING" (new contracts; after a roll
        data["renamed"] maps the old second month to the new front).
        Default: nothing — but the best Level 5+ traders live here.
        """

    def on_fx(self, rates: dict[str, float]) -> None:
        """FX rates from the venue (FX weeks, every few ticks).

        rates  currency → USD per one unit (USD 1.0, EUR ≈ 1.08,
               JPY ≈ 0.0067). Pair marks: market.fx("EURUSD"); one
               currency: market.fx_rate("JPY"). Default: nothing.
        """

    def on_vol(self, surface) -> None:
        """The venue republished an implied-vol surface (options weeks, Level 8).

        surface  a plugins.curves.vol.VolSurface (.underlying, .atm, .skew,
                 .sigma(K, F, T)) — every VOL_PUBLISH_TICKS, and immediately
                 on a vol_crush / vol_spike / teacher bump.
        Default: nothing.
        """

    def on_greeks(self, greeks: dict) -> None:
        """Your book's net greeks changed (options weeks, Level 8).

        greeks  underlying → {"delta" (shares), "gamma", "vega" ($ per vol
                point), "theta" ($ per day)}, from PortfolioUpdate.greeks.
        Default: nothing.
        """

    def on_expiry(self, symbol: str, settlement_price: float,
                  qty_closed: int) -> None:
        """A futures contract you may hold just expired (Level 7).

        symbol            the contract that expired (e.g. "CL1")
        settlement_price  the mark every open position was settled at
        qty_closed        YOUR position it closed (0 if you had rolled out)

        Called on every EXPIRY event, after on_event — options too (Level 8:
        an in-the-money option is exercised first, see the EXERCISE event;
        settlement_price is then its intrinsic value). Default: nothing.
        """

    def on_curve(self, curve) -> None:
        """A rates week's curve moved (M10): called on every CURVE_UPDATE
        with the venue's zero curve (.zero(t), .df(t), .forward(t1, t2));
        also available any time as market.curve("USD"). Default: nothing.
        """

    def on_coupon(self, symbol: str, amount: float) -> None:
        """A bond you hold (or are short) paid its coupon (M10): `amount` is
        the cash you received — negative if you were short. Also called for
        an MBS pool's monthly pass-through and an ABS tranche's waterfall
        payment (M13) — interest AND returned principal. The pool's new
        factor arrives as on_event("FACTOR_UPDATE", ...), the deal's table
        as on_event("WATERFALL", ...) (also market.waterfall(deal) and
        market.mbs(symbol)). Default: nothing.
        """

    # ── Firm weeks (Part III, arena/firm.py) ───────────────────────────

    #: The firm that owns this bot (an arena.Firm), set on the first
    #: FirmState the venue sends in a firm week; None otherwise.
    firm = None

    def on_firm_state(self, state: dict) -> None:
        """Your firm's balance sheet, limits and NAV per unit (firm weeks,
        every few ticks; also self.firm.state()). Overriding this or
        on_firm_event switches your bot to protocol 3. Default: nothing."""

    def on_firm_event(self, event: str, message: str, data: dict) -> None:
        """Something happened to your firm: INCORPORATED, PERIOD_CLOSE,
        ALLOCATION, LIMIT_BREACH / LIMIT_CLEARED, CAPITAL_WARNING,
        INSTRUCTION_RESULT, … (firm weeks). Default: nothing."""

    # ── World weeks (M16) ──────────────────────────────────────────────

    def on_session(self, region: str, phase: str) -> None:
        """A region changed phase (M14/M16 world weeks): "closed",
        "preopen", "open", "preclose", "break" (a lunch break: orders are
        rejected, resting ones stay) or "auction" (an intraday call: limit
        orders only). From REGION_STATUS. Default: nothing."""

    def on_devaluation(self, currency: str, pct: float) -> None:
        """A currency was devalued by `pct` against the dollar (M16): every
        USD<ccy> pair jumped by 1/(1-pct) this tick. Default: nothing."""

    def on_capital_control(self, currency: str, rule: dict) -> None:
        """Capital controls changed for `currency` (M16): rule {window (day
        fractions, None = shut), tax_bps, capacity_usd, queue}. Default:
        nothing."""

    def on_credit_event(self, issuer: str, final_price: float | None,
                        data: dict) -> None:
        """Credit weeks (M21): an issuer had a credit event. Called at the
        event (CREDIT_EVENT: `final_price` None, the CDS books halt, data
        has recovery_indicative and auction_tick) and at the auction
        (CDS_SETTLEMENT: the final price per 100, data["paid"] = every
        team's payment). Default: nothing."""

    def on_ipo(self, symbol: str, lo: float, hi: float, shares: int,
               data: dict) -> int | tuple[int, float] | None:
        """An IPO book just opened. Return your indication, or None to pass.

        Return a quantity (bids the TOP of the range — the sure allocation)
        or (quantity, max_price) to bid tighter and risk missing the deal.
        Cash is only debited if you are allocated at pricing. The listing
        may pop above the offer — or break below it. Choose.

        Private-capital weeks: a fund may offer you an ANCHOR allocation —
        on_ipo is then called with data["anchor"] True and `shares` = the
        anchor size; a positive answer accepts it (filled first and in full
        at the offer price, then locked for data["lockup_days"]).
        """
        return None

    def on_primary_result(self, result: dict) -> None:
        """A creation / redemption you sent was struck or refused (ETF weeks,
        Level 12; authorized participants only). `result` is the
        PrimaryResult as a dict: {request_id, ok, product, action, units,
        strike_tick, nav, cash (signed, to you), delivered {symbol: +received
        / −delivered}, detail}. Overriding this switches your bot to
        protocol 4. Default: nothing."""

    def on_exercise_notice(self, notice: dict) -> None:
        """A conversion of your convertible (hybrid weeks, M25): forced at a
        call notice's end or at maturity, or the answer to convert(). The
        ExerciseNotice as a dict: {symbol, kind ("converted" / "rejected"),
        quantity, strike (the conversion price), deliveries {symbol: ±qty},
        cash, request_id, detail}. Overriding this switches your bot to
        protocol 4. Default: nothing.

        Spread weeks (M27, early_exercise_enabled): kind "exercised" answers
        your exercise(); kind "assigned" means a holder exercised an American
        option you are SHORT — you now hold (call) short / (put) long shares
        at the strike. Re-hedge."""

    async def exercise(self, symbol: str, qty: int, timeout: float = 30.0) -> dict:
        """Exercise `qty` of your American `symbol` options early (weeks with
        early_exercise_enabled; else rejected EXERCISE_DISABLED). Processed at
        the end of the tick: a call buys 100 × qty shares at the strike, a put
        sells them; the same quantity is assigned to the shorts. Exercising an
        option worth more than its intrinsic value throws the difference away
        — compare it with what you gain (a dividend, interest). Returns the
        ExerciseNotice as a dict. Sets protocol 4 on the next handshake."""
        return await self.convert(symbol, qty, timeout)

    async def convert(self, symbol: str, qty: int, timeout: float = 30.0) -> dict:
        """Voluntarily convert `qty` of your `symbol` convertibles into its
        shares (only in a week with hybrids.voluntary_conversion on; else
        rejected with CONVERSION_DISABLED). Processed at the end of the tick
        at that tick's mark; accrued interest is forfeited. Returns the
        ExerciseNotice as a dict. Sets protocol 4 on the next handshake."""
        import uuid
        bot = getattr(self, "_bot", None)
        base = {"symbol": symbol, "kind": "rejected", "quantity": int(qty),
                "strike": 0.0, "deliveries": {}, "cash": 0.0, "request_id": ""}
        if bot is None:
            return dict(base, detail="NOT_CONNECTED")
        rid = uuid.uuid4().hex[:12]
        was = int(getattr(bot, "protocol", 1))
        bot.protocol = max(was, 4)
        fut = asyncio.get_running_loop().create_future()
        bot._exercise_waiters[rid] = fut
        try:
            await bot._send(ExerciseRequest(symbol=symbol, quantity=int(qty),
                                            request_id=rid))
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            return dict(base, request_id=rid, detail=(
                "TIMEOUT" if was >= 4 else
                "PROTOCOL_4_REQUIRED — reconnect (or ARENA_PROTOCOL=4)"))
        finally:
            bot._exercise_waiters.pop(rid, None)

    # ── The primary market (ETF weeks, authorized participants) ─────────

    async def create(self, etf: str, units: int, timeout: float = 30.0) -> dict:
        """Create `units` creation units of `etf` in kind: you deliver the
        basket (market.etf(etf)["basket"] × units) and receive units ×
        cu_shares ETF shares, struck at the NEXT strike boundary's iNAV.
        Returns the PrimaryResult as a dict (ok False with `detail` when
        refused — PRIMARY_FORBIDDEN unless you are an authorized
        participant). Await it from on_event or a task you start; it waits
        for the boundary. Sending one sets protocol 4 on the next handshake
        (or set ARENA_PROTOCOL=4) — without it the result never reaches you."""
        return await self._primary(etf, "create", units, timeout)

    async def redeem(self, etf: str, units: int, timeout: float = 30.0) -> dict:
        """Redeem `units` creation units of `etf`: you deliver units ×
        cu_shares shares and receive the basket (see create)."""
        return await self._primary(etf, "redeem", units, timeout)

    # ── The house money-market fund (funding weeks, any seat) ───────────

    async def subscribe_mmf(self, amount: float, timeout: float = 30.0) -> dict:
        """Put `amount` of cash into the house MMF, struck at the NEXT strike
        boundary at the fund's NAV (1.00 while the buck holds). Returns the
        PrimaryResult as a dict (units = shares received). Protocol 4, like
        create()."""
        return await self._mmf("subscribe", amount, timeout)

    async def redeem_mmf(self, amount: float, timeout: float = 30.0) -> dict:
        """Take `amount` of cash out of the house MMF at the next boundary's
        NAV (less a liquidity fee when one applies; refused MMF_GATED while
        the fund is gated). Returns the PrimaryResult as a dict."""
        return await self._mmf("redeem_cash", amount, timeout)

    async def _mmf(self, action: str, amount: float, timeout: float) -> dict:
        import uuid
        bot = getattr(self, "_bot", None)
        base = {"request_id": "", "ok": False, "product": "MMF", "action": action,
                "units": 0, "strike_tick": 0, "nav": 0.0, "cash": 0.0, "delivered": {}}
        if bot is None:
            return dict(base, detail="NOT_CONNECTED")
        rid = uuid.uuid4().hex[:12]
        was = int(getattr(bot, "protocol", 1))
        bot.protocol = max(was, 4)
        fut = asyncio.get_running_loop().create_future()
        bot._primary_waiters[rid] = fut
        try:
            await bot._send(PrimaryOrder(product="MMF", action=action,
                                         amount=float(amount), request_id=rid))
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            return dict(base, request_id=rid, detail=(
                "TIMEOUT" if was >= 4 else
                "PROTOCOL_4_REQUIRED — reconnect (or ARENA_PROTOCOL=4) to "
                "receive primary results"))
        finally:
            bot._primary_waiters.pop(rid, None)

    async def _primary(self, etf: str, action: str, units: int,
                       timeout: float) -> dict:
        import uuid
        bot = getattr(self, "_bot", None)
        base = {"request_id": "", "ok": False, "product": etf, "action": action,
                "units": int(units), "strike_tick": 0, "nav": 0.0, "cash": 0.0,
                "delivered": {}}
        if bot is None:
            return dict(base, detail="NOT_CONNECTED")
        rid = uuid.uuid4().hex[:12]
        was = int(getattr(bot, "protocol", 1))
        bot.protocol = max(was, 4)                  # takes effect next handshake
        info = bot.market.etf(etf)
        pledge = ({s: int(q) * int(units) for s, q in (info.get("basket") or {}).items()}
                  if action == "create"
                  else {etf: int(units) * int(info.get("cu_shares") or 0)})
        bot.portfolio.encumbered[rid] = pledge
        fut = asyncio.get_running_loop().create_future()
        bot._primary_waiters[rid] = fut
        try:
            await bot._send(PrimaryOrder(product=etf, action=action,
                                         units=int(units), request_id=rid))
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            return dict(base, request_id=rid, detail=(
                "TIMEOUT" if was >= 4 else
                "PROTOCOL_4_REQUIRED — reconnect (or ARENA_PROTOCOL=4) to "
                "receive primary results"))
        finally:
            bot._primary_waiters.pop(rid, None)
            bot.portfolio.encumbered.pop(rid, None)

    # ── Entry point (don't override) ────────────────────────────────────

    def run(self) -> None:
        """Connect to the exchange and trade until interrupted."""
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s %(levelname)-7s %(message)s",
                            datefmt="%H:%M:%S")
        asyncio.run(_AdaptedTraderBot(self).run())


# ── Adapters: bolt the hooks onto the standard plumbing ─────────────────

class _AdapterStrategy(Strategy):
    def __init__(self, owner: Trader) -> None:
        self._owner = owner

    def generate_signal(self, market, portfolio):
        return self._owner.on_tick(market, portfolio)


class _AdaptedTraderBot(TraderBot):
    def __init__(self, owner: Trader) -> None:
        super().__init__()
        self._owner = owner
        self.strategy = _AdapterStrategy(owner)
        # Part III: a bot with firm hooks asks for the firm messages.
        from arena.firm import wants_protocol_3
        if wants_protocol_3(owner, Trader):
            self.protocol = max(self.protocol, 3)
        # Part IV (M22): an AP bot that handles primary results asks for them.
        if type(owner).on_primary_result is not Trader.on_primary_result:
            self.protocol = max(self.protocol, 4)
        if type(owner).on_exercise_notice is not Trader.on_exercise_notice:
            self.protocol = max(self.protocol, 4)       # M25 conversions
        owner._bot = self
        self._primary_waiters: dict[str, asyncio.Future] = {}
        self._exercise_waiters: dict[str, asyncio.Future] = {}

    async def _on_other_message(self, msg) -> None:
        if isinstance(msg, PrimaryResult):                  # M22 (protocol 4)
            data = msg.model_dump()
            fut = self._primary_waiters.pop(msg.request_id, None)
            self.portfolio.encumbered.pop(msg.request_id, None)
            if fut is not None and not fut.done():
                fut.set_result(data)
            try:
                self._owner.on_primary_result(data)
            except Exception:
                logger.exception("on_primary_result raised — ignored")
            return
        if isinstance(msg, ExerciseNotice):                 # M25 (protocol 4)
            data = msg.model_dump()
            fut = self._exercise_waiters.pop(msg.request_id, None)
            if fut is not None and not fut.done():
                fut.set_result(data)
            try:
                self._owner.on_exercise_notice(data)
            except Exception:
                logger.exception("on_exercise_notice raised — ignored")
            return
        from arena.firm import route_firm_message
        await route_firm_message(self, self._owner, msg)

    def _on_trade(self, msg: TradeExecution) -> None:
        super()._on_trade(msg)
        if msg.buyer_id == _config.TEAM_ID:
            self._owner.on_fill("buy", msg.symbol, msg.quantity, msg.price)
        elif msg.seller_id == _config.TEAM_ID:
            self._owner.on_fill("sell", msg.symbol, msg.quantity, msg.price)

    def _on_portfolio_update(self, msg) -> None:
        greeks = dict(getattr(msg, "greeks", None) or {})
        if greeks:
            try:
                self._owner.on_greeks(greeks)
            except Exception:
                logger.exception("on_greeks raised — ignored")

    async def _on_session_event(self, msg) -> None:
        await super()._on_session_event(msg)
        if msg.event == "IPO_ANCHOR_OFFER":
            # M20 §20.6: a fund offers this bot an anchor allocation
            # (data["anchor"] is True). Any positive answer accepts the
            # commitment: filled first and in full at the offer, then locked.
            d = msg.data or {}
            lo, hi = (d.get("offer_range") or [0, 0])[:2]
            try:
                wish = self._owner.on_ipo(d.get("symbol", ""), float(lo),
                                          float(hi), int(d.get("anchor_shares", 0)),
                                          d)
            except Exception:
                logger.exception("on_ipo raised — declining the anchor")
                wish = None
            qty = (wish[0] if isinstance(wish, tuple) else wish) if wish else 0
            if int(qty or 0) > 0:
                await self._send(IPOSubscribe(
                    team_id=_config.TEAM_ID, symbol=d.get("symbol", ""),
                    quantity=int(qty), anchor=True))
        if msg.event == "IPO_OPEN":
            d = msg.data or {}
            lo, hi = (d.get("offer_range") or [0, 0])[:2]
            try:
                wish = self._owner.on_ipo(d.get("symbol", ""), float(lo),
                                          float(hi), int(d.get("shares", 0)),
                                          d)
            except Exception:
                logger.exception("on_ipo raised — passing on the deal")
                wish = None
            if wish:
                qty, px = (wish if isinstance(wish, tuple) else (wish, hi))
                if int(qty) > 0:
                    await self._send(IPOSubscribe(
                        team_id=_config.TEAM_ID, symbol=d.get("symbol", ""),
                        quantity=int(qty), max_price=float(px)))
        if msg.event not in ("SESSION_OPEN", "SESSION_CLOSED"):
            self._owner.on_event(msg.event, msg.message, msg.data or {})
        _route_world_hooks(self._owner, msg)                  # M16
        _route_credit_hooks(self._owner, msg)                 # M21
        if msg.event == "FX_UPDATE":
            try:
                self._owner.on_fx(dict((msg.data or {}).get("rates") or {}))
            except Exception:
                logger.exception("on_fx raised — ignored")
        if msg.event == "VOL_UPDATE":
            try:
                self._owner.on_vol(self.market.vol(str((msg.data or {}).get(
                    "underlying", ""))))
            except Exception:
                logger.exception("on_vol raised — ignored")
        if msg.event == "EXPIRY":
            d = msg.data or {}
            try:
                self._owner.on_expiry(
                    str(d.get("symbol", "")),
                    float(d.get("settlement_price", 0.0) or 0.0),
                    int((d.get("positions_closed") or {}).get(_config.TEAM_ID, 0)))
            except Exception:
                logger.exception("on_expiry raised — ignored")
        elif msg.event == "CURVE_UPDATE":
            curve = self.market.curve(str((msg.data or {}).get("currency", "USD")))
            if curve is not None:
                try:
                    self._owner.on_curve(curve)
                except Exception:
                    logger.exception("on_curve raised — ignored")
        elif msg.event == "COUPON":
            d = msg.data or {}
            amount = (d.get("paid") or {}).get(_config.TEAM_ID)
            if amount:
                try:
                    self._owner.on_coupon(str(d.get("symbol", "")), float(amount))
                except Exception:
                    logger.exception("on_coupon raised — ignored")


def _route_credit_hooks(owner, msg) -> None:
    """M21: CREDIT_EVENT / CDS_SETTLEMENT → on_credit_event(issuer,
    final_price, data) (shared with arena.Broker). A hook that raises is
    logged and ignored."""
    if msg.event not in ("CREDIT_EVENT", "CDS_SETTLEMENT"):
        return
    d = msg.data or {}
    fp = d.get("final_price") if msg.event == "CDS_SETTLEMENT" else None
    try:
        owner.on_credit_event(str(d.get("issuer", "")),
                              None if fp is None else float(fp), dict(d))
    except Exception:
        logger.exception("on_credit_event raised — ignored")


def _route_world_hooks(owner, msg) -> None:
    """M16: REGION_STATUS changes → on_session, DEVALUATION →
    on_devaluation, CAPITAL_CONTROL → on_capital_control (shared with
    arena.Broker). A hook that raises is logged and ignored."""
    d = msg.data or {}
    try:
        if msg.event == "REGION_STATUS":
            for region, ch in (d.get("changed") or {}).items():
                owner.on_session(str(region), str((ch or {}).get("to", "")))
        elif msg.event == "DEVALUATION":
            owner.on_devaluation(str(d.get("currency", "")), float(d.get("pct", 0.0)))
        elif msg.event == "CAPITAL_CONTROL":
            owner.on_capital_control(str(d.get("currency", "")), dict(d))
    except Exception:
        logger.exception("%s hook raised — ignored", msg.event)


# ─────────────────────────────────────────────────────────────────────────────
# Offline bridge: run an arena Trader inside the simulator
# ─────────────────────────────────────────────────────────────────────────────

class _SimMarketView:
    """Duck-typed MarketData over one signal_fn call's arguments.

    Exposes the same read surface on_tick() is documented against —
    symbols() / mid_price() / best_bid() / best_ask() / spread() /
    prices() — built from the sim's (prices, history, book) for the symbol
    currently being asked about. History is only known for that symbol;
    prices(other) returns just the current level.
    """

    def __init__(self, symbol: str, ref_prices: dict, history: list, book) -> None:
        self._symbol = symbol
        self._ref = ref_prices
        self._history = history
        self._book = book

    def symbols(self) -> list[str]:
        return list(self._ref)

    def instrument(self, symbol: str) -> dict | None:  # noqa: ARG002
        """No instrument specs offline (the sim lists equities)."""
        return None

    def mark(self, symbol: str) -> dict:  # noqa: ARG002
        return {}

    def curve(self, currency: str = "USD"):  # noqa: ARG002
        """No curve offline (the sim's signal_fn bridge lists equities)."""
        return None

    def fx(self, pair: str) -> float | None:
        """Offline: the pair's current level if the sim prices it."""
        return self._ref.get(pair)

    def fx_rate(self, ccy: str) -> float | None:  # noqa: ARG002
        """Offline: USD only."""
        return 1.0 if ccy == "USD" else None
    def vol(self, underlying: str):  # noqa: ARG002
        return None

    def waterfall(self, deal: str) -> dict:  # noqa: ARG002
        """No deals offline (the sim's signal_fn bridge lists equities)."""
        return {}

    def mbs(self, symbol: str) -> dict:  # noqa: ARG002
        return {}

    def cds(self, symbol: str) -> dict:  # noqa: ARG002  (M21)
        return {}

    def etf(self, symbol: str) -> dict:  # noqa: ARG002  (M22)
        """No ETF analytics offline."""
        return {}

    def repo(self) -> dict:  # (M24) no funding market offline
        return {}

    def mmf(self) -> dict:  # (M24)
        return {}

    def inflation(self) -> dict:  # (M24)
        return {}

    def convertible(self, symbol: str) -> dict:  # noqa: ARG002  (M25)
        return {}

    def preferred(self, symbol: str) -> dict:  # noqa: ARG002  (M25)
        return {}

    def combo(self, symbol: str) -> dict:  # noqa: ARG002  (M27)
        return {}

    def vix(self) -> float | None:  # (M23) no surface offline
        return None

    def vx_curve(self) -> list:  # (M23)
        return []

    def varswap(self, symbol: str) -> dict:  # noqa: ARG002  (M23)
        return {}

    def note(self, symbol: str) -> dict:  # noqa: ARG002  (M26)
        return {}

    def credit(self, issuer: str) -> dict:  # noqa: ARG002  (M21)
        return {}

    def private(self, company: str) -> dict:  # noqa: ARG002  (M20)
        """No private companies offline."""
        return {}

    def greeks(self, symbol: str) -> dict:  # noqa: ARG002
        return {}

    def chain(self, underlying: str) -> list[str]:
        return sorted(s for s in self._ref if s.startswith(underlying + "_"))

    def region(self, symbol: str) -> str | None:  # noqa: ARG002  (M14)
        return None

    def region_phase(self, region_or_symbol: str) -> str | None:  # noqa: ARG002
        return None

    def is_open(self, symbol: str) -> bool:  # noqa: ARG002
        return True

    def region_status(self) -> dict:
        return {}

    def mid_price(self, symbol: str) -> float | None:
        return self._ref.get(symbol)

    def prices(self, symbol: str) -> list[float]:
        if symbol == self._symbol:
            return list(self._history)
        px = self._ref.get(symbol)
        return [px] if px is not None else []

    def _touch(self, side: str) -> float | None:
        book = self._book
        if book is None:
            return None
        fn = getattr(book, f"best_{side}", None)
        if callable(fn):
            try:
                out = fn()
                return getattr(out, "price", out)
            except Exception:
                return None
        return None

    def best_bid(self, symbol: str) -> float | None:
        return self._touch("bid") if symbol == self._symbol else None

    def best_ask(self, symbol: str) -> float | None:
        return self._touch("ask") if symbol == self._symbol else None

    def spread(self, symbol: str) -> float | None:
        bid, ask = self.best_bid(symbol), self.best_ask(symbol)
        return (ask - bid) if bid is not None and ask is not None else None


class _SimPortfolioView:
    """Duck-typed Portfolio over the sim's portfolio dict."""

    def __init__(self, portfolio: dict) -> None:
        self.cash = portfolio.get("cash", 0.0)
        self.positions = dict(portfolio.get("positions") or {})
        self.realized_pnl = portfolio.get("realized_pnl", 0.0)
        self.total_fees_paid = portfolio.get("total_fees_paid", 0.0)
        self._net_worth = portfolio.get("net_worth", self.cash)

    def net_worth(self, _prices: dict | None = None) -> float:
        return self._net_worth

    # The same two pre-checks the live Portfolio exposes (trader/trader.py),
    # so a bot written against on_tick()'s documented contract —
    # .cash .positions .can_buy(s, qty, px) .can_sell(s, qty) — runs
    # unchanged offline through as_signal_fn().
    def can_buy(self, symbol: str, qty: int, price: float) -> bool:  # noqa: ARG002
        """True if there is enough cash for qty at price (fee buffer included)."""
        return self.cash >= price * qty * 1.001

    def can_sell(self, symbol: str, qty: int) -> bool:
        """True if at least qty shares of symbol are held (no short selling)."""
        return self.positions.get(symbol, 0) >= qty

    def available(self, symbol: str) -> int:
        """M22: nothing is encumbered offline — the position (≥ 0)."""
        return max(0, int(self.positions.get(symbol, 0)))

    def repo_tickets(self) -> list:
        """M24: no repo offline."""
        return []


def as_signal_fn(trader: "Trader"):
    """Wrap an arena Trader so the simulator can run it.

    The simulator (make sim / tests/sim_session.py, plugin registry) speaks
        signal_fn(symbol, prices, history, book, portfolio) -> Signal | None
    while a Trader speaks on_tick(market, portfolio). This returns the former
    from the latter, so one strategy runs live AND offline:

        from arena import as_signal_fn
        from team.trader import MyTrader
        SimulatedTrader(exchange, "me", as_signal_fn(MyTrader()))

    Caveat: the sim calls signal_fn once per symbol per tick; a Trader that
    counts on_tick() invocations to measure time should count distinct
    ticks (e.g. by len(market.prices(symbol))) instead.
    """

    def signal_fn(symbol, prices, history, book, portfolio):
        market = _SimMarketView(symbol, prices, history, book)
        return trader.on_tick(market, _SimPortfolioView(portfolio))

    return signal_fn
