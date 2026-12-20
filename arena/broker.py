"""
arena.broker — derive Broker, override the three pricing decisions.

A market maker's whole job is three questions, and each is one method:
how wide do I quote (spread), where do I centre it (skew), and who do I
refuse to trade with (toxic). The plumbing underneath (broker/broker.py)
handles the reference price feed, quote placement, cancel/replace, and
multi-venue fan-out. It logs one line per venue naming the URL it dialled
and where that address came from (shell, `.env`, or the built-in default)
— `make register` leaves EXCHANGE_HOST=<hosted arena> in `.env`, so
`EXCHANGE_HOST=localhost` is needed for local play.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque

import broker.config as _config
from broker.broker import BrokerBot, BrokerState
from shared.messages import TradeExecution


class Broker:
    """Your market maker. Subclass and override any of the hooks —
    an empty subclass already quotes a fixed, symmetric market.

    Example — widen in volatile markets, skew against inventory:

        class MyBroker(Broker):
            def spread(self, symbol, price, history):
                if len(history) < 20:
                    return None                  # None → sensible default
                moves = [abs(b - a) for a, b in zip(history, history[1:])]
                vol = sum(moves[-20:]) / 20
                return max(0.05, vol * 4)

            def skew(self, symbol, inventory):
                return -inventory * 0.002        # long → quote lower

        if __name__ == "__main__":
            MyBroker().run()

    Run with:  TEAM_ID=<your_broker_id> python -m team.broker
    Multi-venue:  EXCHANGE_URLS=ws://host:8765,ws://host:8766 (one pricing
    brain, one execution gateway per venue — handled for you).
    """

    # ── The hooks (override these) ──────────────────────────────────────

    def spread(self, symbol: str, price: float | None,
               history: list[float]) -> float | None:
        """Dollar width of your quote for this symbol.

        price    the current reference price (None before the first tick)
        history  recent reference prices, oldest first (up to 100)

        Return None to use the default (a fixed width, capped in bps).
        Wider = safer but less flow; tighter = more fills, more risk.
        """
        return None

    def skew(self, symbol: str, inventory: int) -> float | None:
        """Dollar shift applied to BOTH your bid and ask.

        inventory  your net position in this symbol (negative = short)

        Negative skew lowers your quotes (attracts sellers → flattens a
        long); positive raises them. Return None (or 0) for symmetric
        quotes. This is the Level 4 survival skill.
        """
        return None

    def toxic(self, trader_id: str) -> bool:
        """Return True to stop quoting to a counterparty that keeps
        picking you off the moment the price moves. Default: trust all."""
        return False

    def on_fill(self, side: str, symbol: str, quantity: int,
                price: float) -> None:
        """Called when one of your quotes is hit or lifted. Default: nothing."""

    def on_curve(self, curve) -> None:
        """A rates week's curve moved (M10): called on every CURVE_UPDATE
        with the venue's ZeroCurve (.zero(t), .df(t), .forward(t1, t2)).
        Bonds are quoted in yield for you (broker/rates_quoting.py); this is
        where you would lean them on the curve. Default: nothing.
        """

    def on_fx(self, rates: dict[str, float]) -> None:
        """FX rates from the venue (FX weeks): currency → USD per unit.
        The reference desk already skews FX quotes against its base-currency
        exposure (broker/broker.py:fx_skew). Default: nothing."""
    # ── Options weeks (Level 8, M12) ────────────────────────────────────
    # The plumbing quotes listed options IN VOL (iv_mark ∓
    # OPTION_HALF_SPREAD_VOL_PTS), skews them against your net delta, and —
    # with BROKER_DELTA_HEDGE=true — hedges |net delta| back inside
    # DELTA_BAND shares by trading the underlying (BrokerBot.hedge_delta).

    def on_vol(self, surface) -> None:
        """A VOL_UPDATE arrived: surface is a plugins.curves.vol.VolSurface
        (or its dict). Default: nothing."""

    def on_greeks(self, greeks: dict) -> None:
        """Your net greeks per underlying ({delta (shares), gamma, vega,
        theta}) after a PortfolioUpdate. Default: nothing."""

    def on_expiry(self, symbol: str, settlement_price: float,
                  qty_closed: int) -> None:
        """A contract you may hold expired (EXPIRY; options are exercised
        first — see EXERCISE). Default: nothing."""

    def on_exercise_notice(self, notice: dict) -> None:
        """An exercise or assignment on your book (protocol 4; spread weeks
        with early_exercise_enabled, M27): the ExerciseNotice as a dict —
        {symbol, kind ("exercised" / "assigned" / "converted"), quantity,
        strike, deliveries {symbol: ±qty}, cash, detail}. An assignment can
        arrive on ANY tick: a short call just became short stock. With
        BROKER_DELTA_HEDGE on, the plumbing re-hedges as soon as the
        PortfolioUpdate that follows arrives. Overriding this switches your
        desk to protocol 4. Default: nothing."""

    # ── World weeks (M16) ────────────────────────────────────────────────
    # The plumbing pulls quotes at a lunch break and requotes at the reopen,
    # never quotes a controlled pair outside its window, and widens EM
    # spreads by EM_SPREAD_MULT (broker/config.py).

    def on_session(self, region: str, phase: str) -> None:
        """A region changed phase (REGION_STATUS). Default: nothing."""

    def on_devaluation(self, currency: str, pct: float) -> None:
        """A currency was devalued by `pct` (DEVALUATION). Default: nothing."""

    def on_capital_control(self, currency: str, rule: dict) -> None:
        """Capital controls changed (CAPITAL_CONTROL). Default: nothing."""

    def on_credit_event(self, issuer: str, final_price: float | None,
                        data: dict) -> None:
        """Credit weeks (M21): CREDIT_EVENT (final_price None — pull your
        quotes on the name, its book halts) and CDS_SETTLEMENT (the auction's
        final price). Default: nothing."""

    # ── Entry point (don't override) ────────────────────────────────────

    # ── Firm weeks (Part III, arena/firm.py) ───────────────────────────

    #: The firm that owns this desk (an arena.Firm), set on the first
    #: FirmState in a firm week; None otherwise.
    firm = None

    def on_firm_state(self, state: dict) -> None:
        """Your firm's balance sheet, limits and NAV (firm weeks). Overriding
        this or on_firm_event switches the desk to protocol 3."""

    def on_firm_event(self, event: str, message: str, data: dict) -> None:
        """PERIOD_CLOSE, ALLOCATION, LIMIT_BREACH, INSTRUCTION_RESULT, …"""

    def run(self) -> None:
        """Quote every configured venue until interrupted."""
        logging.basicConfig(level=logging.INFO,
                            format="%(asctime)s %(levelname)-7s %(message)s",
                            datefmt="%H:%M:%S")
        asyncio.run(self._run_venues())

    async def _run_venues(self) -> None:
        urls = [u.strip() for u in _config.EXCHANGE_URLS if u.strip()]
        if len(urls) <= 1:
            await _AdaptedBrokerBot(self, urls[0] if urls else None).run()
            return
        bots = [_AdaptedBrokerBot(self, url) for url in urls]
        # One shared external reference (there is only one Apple); per-venue
        # execution state stays local. Only the first instance polls Yahoo.
        for b in bots[1:]:
            b.state.yahoo_prices = bots[0].state.yahoo_prices
            b._own_yahoo_feed = False
        await asyncio.gather(*(b.run() for b in bots))


# ── Adapters: bolt the hooks onto the standard plumbing ─────────────────

class _AdaptedState(BrokerState):
    def __init__(self, owner: Broker) -> None:
        super().__init__()
        self._owner = owner

    def _price_and_history(self, symbol: str):
        price = self.exchange_prices.get(symbol) or self.yahoo_prices.get(symbol)
        return price, list(self.price_history.get(symbol, deque()))

    def compute_spread(self, symbol: str) -> float:
        price, hist = self._price_and_history(symbol)
        value = self._owner.spread(symbol, price, hist)
        return super().compute_spread(symbol) if value is None else float(value)

    def compute_skew(self, symbol: str) -> float:
        value = self._owner.skew(symbol, self.positions.get(symbol, 0))
        if value is None:
            return 0.0
        firm = getattr(self._owner, "firm", None)
        if firm is not None and firm.firm_type == "bank":     # M19 §19.8
            return float(value) * firm.rwa_skew_mult()
        return float(value)

    def is_toxic(self, trader_id: str) -> bool:
        return bool(self._owner.toxic(trader_id))


class _AdaptedBrokerBot(BrokerBot):
    def __init__(self, owner: Broker, exchange_url: str | None = None) -> None:
        super().__init__(exchange_url)
        self._owner = owner
        self.state = _AdaptedState(owner)
        from arena.firm import wants_protocol_3
        if wants_protocol_3(owner, Broker):           # Part III firm hooks
            self.protocol = max(self.protocol, 3)
        if type(owner).on_exercise_notice is not Broker.on_exercise_notice:
            self.protocol = max(self.protocol, 4)     # M27 assignment notices
        # M21: a credit-only dealer (trader/flow_bots.HouseCreditDealer)
        # quotes CDS alone and needs their terms (SecurityDef, protocol 2).
        self.credit_only = bool(getattr(owner, "credit_only", False))
        if self.credit_only:
            self.protocol = max(self.protocol, 2)
        # M23: a vol-only dealer (trader/flow_bots.HouseVolDealer) quotes VX
        # and variance swaps alone (their terms need protocol 2 too).
        self.vol_only = bool(getattr(owner, "vol_only", False))
        if self.vol_only:
            self.protocol = max(self.protocol, 2)

    async def _on_other_message(self, msg) -> None:
        from arena.firm import route_firm_message
        await route_firm_message(self, self._owner, msg)

    async def _on_exercise_notice(self, msg) -> None:
        await super()._on_exercise_notice(msg)
        try:
            self._owner.on_exercise_notice(msg.model_dump())
        except Exception:
            logging.getLogger(__name__).exception("on_exercise_notice raised — ignored")

    def _on_trade(self, msg: TradeExecution) -> None:
        super()._on_trade(msg)
        if msg.buyer_id == _config.TEAM_ID:
            self._owner.on_fill("buy", msg.symbol, msg.quantity, msg.price)
        elif msg.seller_id == _config.TEAM_ID:
            self._owner.on_fill("sell", msg.symbol, msg.quantity, msg.price)

    def _on_portfolio(self, msg) -> None:
        super()._on_portfolio(msg)
        if self.state.greeks:
            try:
                self._owner.on_greeks(dict(self.state.greeks))
            except Exception:
                logging.getLogger(__name__).exception("on_greeks raised — ignored")

    async def _on_session_event(self, msg) -> None:
        await super()._on_session_event(msg)
        if msg.event == "CURVE_UPDATE":
            curve = self.state.curve(str((msg.data or {}).get("currency", "USD")))
            if curve is not None:
                try:
                    self._owner.on_curve(curve)
                except Exception:
                    logging.getLogger(__name__).exception("on_curve raised — ignored")
        if msg.event == "FX_UPDATE":
            try:
                self._owner.on_fx(dict(self.state.fx_rates))
            except Exception:
                logging.getLogger(__name__).exception("on_fx raised — ignored")
        from arena.trader import _route_credit_hooks, _route_world_hooks
        _route_world_hooks(self._owner, msg)                  # M16
        _route_credit_hooks(self._owner, msg)                 # M21
        d = msg.data or {}
        try:
            if msg.event == "VOL_UPDATE":
                try:
                    from plugins.curves.vol import VolSurface
                    surface = VolSurface.from_dict(d)
                except Exception:
                    surface = dict(d)
                self._owner.on_vol(surface)
            elif msg.event == "EXPIRY":
                self._owner.on_expiry(
                    str(d.get("symbol", "")),
                    float(d.get("settlement_price", 0.0) or 0.0),
                    int((d.get("positions_closed") or {}).get(_config.TEAM_ID, 0)))
        except Exception:
            logging.getLogger(__name__).exception("%s hook raised — ignored",
                                                  msg.event)
