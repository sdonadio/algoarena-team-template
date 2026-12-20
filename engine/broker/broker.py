"""
broker/broker.py — AlgoArena market maker (Yahoo Finance price feed only).

What a market maker is for
-------------------------
It supplies the liquidity everyone else trades against, and it earns the
spread for doing so. It does NOT invent prices: it quotes around the market's
own reference and lets order flow move that reference. So this bot's centre is
the venue's mark (BookSnapshot.ref_price), pulled slowly toward the external
Yahoo reference, and there is no randomness in its quoting at all.

Level 1 (implemented):
  - Connects to the exchange, sends a Handshake, and waits for SESSION_OPEN.
  - Pulls reference prices from Yahoo Finance (polled every YAHOO_POLL_INTERVAL s).
  - Quotes around the venue's mark, anchored on Yahoo with a slow half-life.
  - Posts a bid and ask around that centre with a fixed dollar spread.
  - Requotes only when the centre moves past REQUOTE_THRESHOLD_BPS, when a
    side is gone, or when the quote is older than QUOTE_MAX_AGE_SEC.
  - Cancels all quotes and flattens positions on SESSION_CLOSED.
  - Auto-reconnects to the exchange if the connection drops.

Level 2 TODO: Smart Requoting  — requote only when price moves enough.
Level 3 TODO: Volatility-Adjusted Spread — widen in choppy markets.
Level 4 TODO: Inventory Management — skew quotes to shed unwanted exposure.
Level 5 TODO: Toxic Flow Detection — widen against adverse-selection traders.

Run:
    python -m broker.broker
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import websockets
import websockets.exceptions

import broker.config as config
import broker.feeds as feeds
import broker.rates_quoting as rates_quoting
from shared.exchange_url import connect_line_once
from shared.messages import (
    BookSnapshot,
    CancelOrder,
    ErrorMsg,
    ExerciseNotice,
    Handshake,
    Leaderboard,
    OrderAck,
    PlaceOrder,
    PortfolioUpdate,
    SecurityDef,
    SessionEvent,
    TradeExecution,
    parse_message,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# BrokerState — all mutable runtime data in one place
# ---------------------------------------------------------------------------

@dataclass
class BrokerState:
    """Runtime state for the broker.

    Updated from two threads:
      * Main asyncio thread — processes exchange messages and places orders.
      * yahoo-feed thread  — updates yahoo_prices via yfinance poll.

    Python's GIL makes simple dict gets/sets safe across threads.
    """

    # External reference (Yahoo poll) and the venue's own mark, per symbol.
    yahoo_prices:    dict[str, float] = field(default_factory=dict)
    exchange_prices: dict[str, float] = field(default_factory=dict)
    price_history:   dict[str, deque] = field(default_factory=dict)
    resting_orders:  dict[str, dict]  = field(default_factory=dict)
    positions:       dict[str, int]   = field(default_factory=dict)
    cash:            float            = 0.0
    spread_income:   float            = 0.0
    fills:           int              = 0
    # Centre and wall-clock time of the quote currently resting, per symbol —
    # what the requote decision is made against.
    last_quote_prices: dict[str, float] = field(default_factory=dict)
    last_quote_time:   dict[str, float] = field(default_factory=dict)
    # Multi-asset (protocol 2): spec dicts from SecurityDef and the last
    # BookSnapshot.instrument_mark per symbol. Empty for an equity desk.
    instruments:       dict[str, dict]  = field(default_factory=dict)
    instrument_marks:  dict[str, dict]  = field(default_factory=dict)
    # FX (M11): the venue's rates (FX_UPDATE) and our exposure per currency
    # in USD (PortfolioUpdate.fx_exposure, protocol 2).
    fx_rates:          dict[str, float] = field(default_factory=dict)
    fx_exposure:       dict[str, float] = field(default_factory=dict)

    # Rates (M10, protocol 2): the desk's DV01 from PortfolioUpdate ($/bp)
    # and the last CURVE_UPDATE payload per currency.
    dv01:              float            = 0.0
    cs01:              float            = 0.0    # M21 (PortfolioUpdate.cs01)
    curves:            dict[str, dict]  = field(default_factory=dict)

    # M12: PortfolioUpdate.greeks — underlying → {delta, gamma, vega, theta}
    # (delta in shares, including the shares we hold).
    greeks:            dict[str, dict]  = field(default_factory=dict)

    # M14 world market: symbol → region and region → session phase, from
    # BookSnapshot.region / region_phase (protocol 2) and REGION_STATUS.
    # Empty outside a regions week, where every symbol is always quotable.
    symbol_region:     dict[str, str]   = field(default_factory=dict)
    region_phase:      dict[str, str]   = field(default_factory=dict)
    # M16 world weeks: the last WORLD_STATUS payload (convertibility windows,
    # the EM regions with a settlement lag). Empty otherwise.
    world:             dict[str, Any]   = field(default_factory=dict)

    def region_closed(self, symbol: str) -> bool:
        """True while `symbol`'s region is shut (the venue would reject
        MARKET_CLOSED). Pre-open / pre-close still take our limit quotes.
        M16: a lunch break counts as shut (the venue rejects new orders)."""
        region = self.symbol_region.get(symbol)
        return bool(region) and self.region_phase.get(region) in ("closed", "break")

    def controlled_ccy_shut(self, symbol: str) -> bool:
        """M16: True for a spot pair that sells a controlled currency on one
        side while that currency's window is shut — we do not quote it."""
        conv = (self.world.get("convertibility") or {})
        if not conv or not self.is_fx(symbol):
            return False
        spec = self.instruments.get(symbol) or {}
        params = spec.get("params") or {}
        if params.get("pair_kind", "spot") != "spot":
            return False
        legs = (params.get("base_ccy") or symbol[:3], params.get("quote_ccy") or symbol[3:6])
        return any(c in conv and not conv[c].get("open") for c in legs)

    def is_em(self, symbol: str) -> bool:
        """M16: an instrument of an emerging-market region (settlement lag or
        a controlled currency)."""
        if not self.world:
            return False
        if symbol in (self.world.get("lagged") or {}):
            return True
        spec = self.instruments.get(symbol) or {}
        ccys = {spec.get("currency")} | set(
            ((spec.get("params") or {}).get(k) for k in ("base_ccy", "quote_ccy")))
        return bool(ccys & set(self.world.get("convertibility") or {}))

    def curve(self, currency: str = "USD") -> Any:
        """The venue's last published curve as a ZeroCurve, or None."""
        raw = self.curves.get(currency)
        if not raw:
            return None
        try:
            from plugins.curves.rates import ZeroCurve
            return ZeroCurve.from_dict(raw)
        except Exception:
            return None

    def __post_init__(self) -> None:
        for sym in config.EQUITY_SYMBOLS:
            self.price_history.setdefault(sym, deque(maxlen=100))
            # buy_id / sell_id: exchange order_id; qty: shares still resting
            self.resting_orders.setdefault(sym, {
                "buy_id": None, "buy_qty": 0,
                "sell_id": None, "sell_qty": 0,
                # Every resting level's id (QUOTE_LEVELS per side). buy_id /
                # sell_id remain the touch level for older readers.
                "buy_ids": [], "sell_ids": [],
            })

    # ------------------------------------------------------------------
    # Level 1 (implemented): fixed dollar spread
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Contract terms (M9): equities are 1-for-1 on the penny grid
    # ------------------------------------------------------------------

    def contract_terms(self, symbol: str) -> tuple[float, float] | None:
        """(multiplier, tick) for a non-equity symbol, None for an equity.

        From the venue's SecurityDef when we have one (protocol 2), else the
        commodity fallback table in broker/feeds.py.
        """
        spec = self.instruments.get(symbol)
        if spec and spec.get("asset_class") not in (None, "equity"):
            return (float(spec.get("multiplier") or 1.0),
                    float(spec.get("tick_size") or 0.01))
        if feeds.is_fx_pair(symbol):                 # M11 fallback terms
            return (feeds.FX_LOT, feeds.FX_PIPS[symbol])
        return feeds.contract_terms(symbol)

    # ------------------------------------------------------------------
    # FX (M11): pips and base-currency exposure
    # ------------------------------------------------------------------

    def is_fx(self, symbol: str) -> bool:
        """True for an FX pair or forward (SecurityDef, else the pip table)."""
        spec = self.instruments.get(symbol)
        if spec:
            return spec.get("asset_class") == "fx"
        return feeds.is_fx_pair(symbol)

    def fx_skew(self, symbol: str, tick: float) -> float:
        """Price shift against our exposure in the pair's BASE currency.

        Long EUR (through any pair or EUR asset) → quote EURUSD lower so the
        reducing side fills first. Exposure is PortfolioUpdate.fx_exposure
        (USD value per currency); without it (protocol 1) the pair's own
        position is used. ±FX_MAX_SKEW_PIPS pips at ±FX_SKEW_FULL_USD.
        """
        spec = self.instruments.get(symbol) or {}
        base_ccy = (spec.get("params") or {}).get("base_ccy") or symbol[:3]
        if self.fx_exposure:
            exposure = float(self.fx_exposure.get(base_ccy, 0.0))
        else:
            terms = self.contract_terms(symbol) or (feeds.FX_LOT, tick)
            quote_ccy = (spec.get("params") or {}).get("quote_ccy") or symbol[3:6]
            rate = 1.0 if quote_ccy == "USD" else float(
                self.fx_rates.get(quote_ccy) or 0.0)
            mark = self.exchange_prices.get(symbol) or 0.0
            exposure = self.positions.get(symbol, 0) * terms[0] * mark * rate
        full = max(1.0, config.FX_SKEW_FULL_USD)
        frac = max(-1.0, min(1.0, exposure / full))
        return -frac * config.FX_MAX_SKEW_PIPS * tick
    # Listed options (M12 §12.7): quoted in vol
    # ------------------------------------------------------------------

    def is_option(self, symbol: str) -> bool:
        spec = self.instruments.get(symbol)
        return bool(spec and spec.get("asset_class") == "option")

    def option_quote(self, symbol: str) -> tuple[float, float] | None:
        """(bid, ask) per share from vol: iv_mark ∓ OPTION_HALF_SPREAD_VOL_PTS.

        The venue publishes the contract's T and iv_mark (instrument_mark);
        S is the underlying's venue mark. Priced with
        plugins.instruments.options.price (CRR American / BSM European); a
        desk without the pricer falls back to mark ∓ vega × half-spread.
        """
        spec = self.instruments.get(symbol) or {}
        mark = self.instrument_marks.get(symbol) or {}
        venue = self.exchange_prices.get(symbol) or mark.get("mark")
        if not spec or not mark or not venue:
            return None
        half_pts = config.OPTION_HALF_SPREAD_VOL_PTS
        sigma = float(mark.get("iv_mark") or 0.0)
        S = self.exchange_prices.get(spec.get("underlying") or "")
        T = float(mark.get("T") or 0.0)
        try:
            from plugins.instruments import options as opt
            from plugins.instruments.spec import InstrumentSpec
            if not (S and sigma > 0 and T > 0):
                raise ValueError("inputs missing")
            ispec = InstrumentSpec.from_dict(dict(spec))
            lo = max(0.01, sigma - half_pts / 100.0)
            bid = opt.price(ispec, S, lo, T, config.OPTION_RATE)
            ask = opt.price(ispec, S, sigma + half_pts / 100.0, T, config.OPTION_RATE)
        except Exception:
            vega = abs(float(mark.get("vega") or 0.0))
            bid, ask = venue - vega * half_pts, venue + vega * half_pts
        tick = float(spec.get("tick_size") or 0.01)
        bid = max(tick, bid)
        if ask - bid < 2 * tick:
            mid = (ask + bid) / 2
            bid, ask = max(tick, mid - tick), mid + tick
        return bid, ask

    def option_skew(self, symbol: str, half: float) -> float:
        """Shift against the book's net delta on the underlying (§12.7).

        Long delta → cheapen calls and richen puts (both sell delta), scaled
        by |net Δ| / DELTA_BAND and capped at one half-spread.
        """
        spec = self.instruments.get(symbol) or {}
        g = self.greeks.get(spec.get("underlying") or "") or {}
        net = float(g.get("delta") or 0.0)
        cdelta = float((self.instrument_marks.get(symbol) or {}).get("delta") or 0.0)
        band = max(1, config.DELTA_BAND)
        frac = max(-1.0, min(1.0, net / band))
        sign = 1.0 if cdelta >= 0 else -1.0
        return -sign * frac * half

    def tick_spread(self, symbol: str, tick: float) -> float:
        """Spread in whole ticks for a non-equity spec (§9.3):
        max(2, round(spread_bps × mark / 1e4 / tick)) × tick."""
        mark = self.exchange_prices.get(symbol) or 0.0
        ticks = (round(config.FUTURES_SPREAD_BPS * mark / 10_000.0 / tick)
                 if mark > 0 else 0)
        return max(2, ticks) * tick

    def inventory_notional(self, symbol: str) -> float:
        """Signed $ exposure of our position: position × multiplier × mark.

        The inventory measure a Level-4 skew should use: a contract is not a
        share (one CL contract is 1,000 barrels). Equities: multiplier 1.
        """
        terms = self.contract_terms(symbol)
        mult = terms[0] if terms else 1.0
        mark = (self.exchange_prices.get(symbol)
                or self.yahoo_prices.get(symbol) or 0.0)
        return self.positions.get(symbol, 0) * mult * mark

    def compute_spread(self, symbol: str) -> float:
        """Return the dollar spread to post around the mid price.

        Level 1: BASE_SPREAD, capped at MAX_SPREAD_BPS of the price.

        The cap is there because a spread only means something relative to the
        price: $0.30 is 14 bps of a $220 share but 136 bps of a $22 one, and no
        desk quotes a 1.4%-wide market in a large cap. Left uncapped it also
        made the cheap names the noisiest instruments in the game — the touch
        jumped by most of a spread whenever the best quote was taken.

        Non-equity specs (M9 futures) quote in whole TICKS instead — see
        tick_spread. FX pairs (M11) quote FX_SPREAD_PIPS pips.
        """
        terms = self.contract_terms(symbol)
        em = config.EM_SPREAD_MULT if self.is_em(symbol) else 1.0   # M16
        if terms is not None and self.is_fx(symbol):
            return max(1.0, config.FX_SPREAD_PIPS) * terms[1] * em
        if em != 1.0:
            if terms is not None:
                return self.tick_spread(symbol, terms[1]) * em
            spread = config.BASE_SPREAD
            price = self.exchange_prices.get(symbol) or self.yahoo_prices.get(symbol)
            if price and price > 0:
                spread = min(spread, price * config.MAX_SPREAD_BPS / 10_000.0)
            return max(spread, config.MIN_SPREAD_ABS) * em
        if terms is not None:
            return self.tick_spread(symbol, terms[1])
        spread = config.BASE_SPREAD
        price = self.exchange_prices.get(symbol) or self.yahoo_prices.get(symbol)
        if price and price > 0:
            spread = min(spread, price * config.MAX_SPREAD_BPS / 10_000.0)
        return max(spread, config.MIN_SPREAD_ABS)

        # ═══════════════════════════════════════════
        # LEVEL 3 TODO: Volatility-Adjusted Spread
        #
        # Currently spread is fixed at BASE_SPREAD.
        # Upgrade: use the rolling price history to estimate realised
        # volatility, then widen the spread in choppy markets.
        #
        # Pseudocode:
        #   import numpy as np
        #   hist = list(self.price_history.get(symbol, []))
        #   if len(hist) < config.VOL_WINDOW:
        #       return config.BASE_SPREAD
        #   returns = np.diff(hist[-config.VOL_WINDOW:]) / hist[-config.VOL_WINDOW:-1]
        #   vol = float(np.std(returns))
        #   spread = config.BASE_SPREAD * (1 + config.VOL_MULTIPLIER * vol)
        #   return max(config.MIN_SPREAD, min(config.MAX_SPREAD, spread))
        # ═══════════════════════════════════════════

    def compute_skew(self, symbol: str) -> float:
        """Return a price skew (in $) to apply to both the bid and ask.

        Level 1: always 0 — symmetric quotes.
        """
        return 0.0

        # ═══════════════════════════════════════════
        # LEVEL 4 TODO: Inventory Management
        #
        # Skew quotes in the direction that flattens the net inventory.
        # If long AAPL (pos > 0) → lower prices to attract sellers.
        # If short AAPL (pos < 0) → raise prices to attract buyers.
        #
        # Pseudocode:
        #   net = self.positions.get(symbol, 0)
        #   skew = -net * config.SKEW_FACTOR
        #   max_skew = config.BASE_SPREAD * 2
        #   return max(-max_skew, min(max_skew, skew))
        # ═══════════════════════════════════════════

    def is_toxic(self, trader_id: str) -> bool:
        """True if this counterparty consistently picks off our quotes.

        Level 1: never consider anyone toxic.
        """
        return False

        # ═══════════════════════════════════════════
        # LEVEL 5 TODO: Toxic Flow Detection
        # ═══════════════════════════════════════════


# ---------------------------------------------------------------------------
# BrokerBot — the market maker process
# ---------------------------------------------------------------------------

class BrokerBot:
    """WebSocket market maker that quotes on one AlgoArena exchange.

    Multi-venue (Level 6): set EXCHANGE_URLS=ws://host:8765,ws://host:8766
    and the __main__ entrypoint runs one BrokerBot per venue concurrently —
    the same quoting logic keeps prices in line across exchanges.
    """

    def __init__(self, exchange_url: str | None = None) -> None:
        self.state = BrokerState()
        # The quoting universe: seeded from config, grown by new listings.
        self._quote_symbols: list[str] = list(config.EQUITY_SYMBOLS)
        # What the Yahoo thread polls (arena symbols; broker/feeds.py maps
        # each to its yfinance ticker). Grows when a commodity month lists.
        self._poll_symbols: list[str] = list(config.EQUITY_SYMBOLS)
        self.exchange_url = exchange_url or config.EXCHANGE_URL
        self._ws: Any = None
        self._session_open = False
        self._loop: asyncio.AbstractEventLoop | None = None
        # Multi-venue: only one instance polls Yahoo; the rest read its dict.
        self._own_yahoo_feed = True
        # Message budget (see requote_loop): a rolling one-second window, and
        # the rotation offset that stops the same symbols always going first.
        self._msg_window_start = 0.0
        self._msgs_this_second = 0.0
        self._rotate = 0
        # Wire protocol for the Handshake (BROKER_PROTOCOL; the arena SDK
        # raises it to 3 for a desk with firm hooks).
        self.protocol: int = config.PROTOCOL
        # M16: symbols whose region entered a lunch break — quotes to pull.
        self._pull: set[str] = set()

    # ------------------------------------------------------------------
    # Exchange connection
    # ------------------------------------------------------------------

    async def connect_to_exchange(self) -> None:
        """Open a WebSocket to the exchange and send the Handshake."""
        # Say which venue we are dialling and WHERE that address came from,
        # once per venue — a stale EXCHANGE_HOST in `.env` (written by
        # `make register`) otherwise sends a "local" broker to the hosted
        # arena and the only symptom is a handshake timeout. Logged before
        # connect() so the line is there even when the connect never returns.
        line = connect_line_once(self.exchange_url)
        if line:
            logger.info("%s", line)
        self._ws = await websockets.connect(self.exchange_url)
        hs = Handshake(team_id=config.TEAM_ID, role="broker", level=1,
                       token=config.ARENA_TOKEN, protocol=self.protocol)
        await self._ws.send(hs.model_dump_json())
        logger.info("Connected to %s as %s (broker)", self.exchange_url, config.TEAM_ID)

    async def _send(self, msg: Any) -> None:
        """Send a Pydantic message to the exchange, ignoring a closed connection."""
        try:
            await self._ws.send(msg.model_dump_json())
        except websockets.exceptions.ConnectionClosed:
            logger.debug("Could not send %s — connection closed", type(msg).__name__)

    # ------------------------------------------------------------------
    # Incoming message handlers
    # ------------------------------------------------------------------

    async def listen_to_exchange(self) -> None:
        """Receive and dispatch messages from the exchange until disconnect."""
        async for raw in self._ws:
            try:
                msg = parse_message(json.loads(raw))
            except (KeyError, ValueError) as exc:
                logger.warning("Unrecognised message: %s", exc)
                continue

            if isinstance(msg, BookSnapshot):
                # The venue's own mark is what we quote around. Prefer
                # ref_price: it carries the shared fundamental and survives a
                # one-sided book, whereas mid_price is (mostly) an echo of our
                # own quotes. Older venues send no ref_price — fall back.
                ref = msg.ref_price or msg.mid_price
                if ref and ref > 0:
                    self.state.exchange_prices[msg.symbol] = ref
                    self.state.price_history.setdefault(
                        msg.symbol, deque(maxlen=100)).append(ref)
                if msg.instrument_mark:
                    self.state.instrument_marks[msg.symbol] = dict(
                        msg.instrument_mark)
                if getattr(msg, "region", ""):                 # M14
                    self.state.symbol_region[msg.symbol] = msg.region
                    if msg.region_phase:
                        self.state.region_phase[msg.region] = msg.region_phase
                # Commodity months (M9) are quoted too — but not ARENA10,
                # which stays the brokers' own hedge, exactly as before.
                if (getattr(msg, "asset_type", "") == "future"
                        and feeds.is_commodity_future(msg.symbol)
                        and msg.symbol not in self._quote_symbols):
                    self._add_quote_symbol(msg.symbol)
                # Bonds and ZN (M10): quoted in yield (broker/rates_quoting.py).
                if (feeds.is_rates(msg.symbol)
                        or getattr(msg, "asset_type", "") == "bond") \
                        and msg.symbol not in self._quote_symbols:
                    self._add_quote_symbol(msg.symbol)
                # MBS pools and ABS tranches (M13) are quoted in price.
                if (getattr(msg, "asset_type", "") in ("mbs", "abs")
                        and msg.symbol not in self._quote_symbols):
                    self._add_quote_symbol(msg.symbol)
                # Convertibles and preferreds (M25) are quoted in price.
                if (getattr(msg, "asset_type", "") in ("convertible", "preferred")
                        and msg.symbol not in self._quote_symbols):
                    self._add_quote_symbol(msg.symbol)
                # CDS and the index (M21) are quoted in spread.
                if (getattr(msg, "asset_type", "") in ("cds", "cds_index")
                        and msg.symbol not in self._quote_symbols):
                    self._add_quote_symbol(msg.symbol)
                # FX pairs and forwards (M11) are quoted in pips.
                if (getattr(msg, "asset_type", "") == "fx"
                        and msg.symbol not in self._quote_symbols):
                    self._add_quote_symbol(msg.symbol)
                # New listings (IPOs) join the quoting universe the moment
                # the venue snapshots them — a market maker's job is to make
                # the first market in a new name. Futures are not equities.
                # Listed options (M12) are quoted in vol once their terms
                # (SecurityDef, protocol 2) are known.
                if (getattr(msg, "asset_type", "") == "option"
                        and msg.symbol not in self._quote_symbols
                        and msg.symbol in self.state.instruments):
                    self._add_option_symbol(msg.symbol)
                if (getattr(msg, "asset_type", "equity") == "equity"
                        and msg.symbol not in self._quote_symbols):
                    self._quote_symbols.append(msg.symbol)
                    self.state.resting_orders.setdefault(msg.symbol, {
                        "buy_id": None, "buy_qty": 0,
                        "sell_id": None, "sell_qty": 0,
                        "buy_ids": [], "sell_ids": [],
                    })
            elif isinstance(msg, SecurityDef):
                if msg.instrument:
                    self.state.instruments[msg.id] = dict(msg.instrument)
            elif isinstance(msg, OrderAck):
                self._on_order_ack(msg)
            elif isinstance(msg, TradeExecution):
                self._on_trade(msg)
            elif isinstance(msg, PortfolioUpdate):
                self._on_portfolio(msg)
                if getattr(self, "_rehedge_pending", False):    # M27 §27.5
                    self._rehedge_pending = False
                    await self._rehedge_after_exercise()
            elif isinstance(msg, ExerciseNotice):               # M25 / M27 (protocol 4)
                await self._on_exercise_notice(msg)
            elif isinstance(msg, SessionEvent):
                await self._on_session_event(msg)
            elif isinstance(msg, Leaderboard):
                self._on_leaderboard(msg)
            elif isinstance(msg, ErrorMsg):
                logger.warning("Exchange error [%s]: %s", msg.code, msg.message)
            else:
                await self._on_other_message(msg)

    async def _on_other_message(self, msg: Any) -> None:
        """Hook for message types this desk does not handle (the arena SDK
        routes the Part III firm messages here). Default: ignore."""

    async def _on_exercise_notice(self, msg: ExerciseNotice) -> None:
        """An exercise or assignment changed the desk's stock (M27 §27.5:
        an assignment can land on any tick in an early-exercise week, not only
        at expiry). The PortfolioUpdate that follows carries the new position
        and greeks; re-hedge on it (§27.5 consequence 6)."""
        if msg.kind in ("exercised", "assigned", "converted"):
            logger.info("Exercise notice: %s %d %s (deliveries %s)", msg.kind,
                        msg.quantity, msg.symbol, msg.deliveries)
            self._rehedge_pending = True

    async def _rehedge_after_exercise(self) -> list[tuple[str, str, int]]:
        """Bring net delta back inside DELTA_BAND right after an exercise or
        assignment (when BROKER_DELTA_HEDGE is on). Returns the orders sent."""
        if not config.BROKER_DELTA_HEDGE or not self.state.greeks:
            return []
        try:
            return await self.hedge_delta()
        except Exception:
            logger.exception("re-hedge after exercise failed")
            return []

    def _add_quote_symbol(self, symbol: str) -> None:
        """Join a newly listed commodity month to the quoting universe and
        start polling the spot feed it is derived from."""
        self._quote_symbols.append(symbol)
        self.state.resting_orders.setdefault(symbol, {
            "buy_id": None, "buy_qty": 0, "sell_id": None, "sell_qty": 0,
            "buy_ids": [], "sell_ids": []})
        spot = feeds.poll_symbol(symbol)
        if spot and spot not in self._poll_symbols:
            self._poll_symbols.append(spot)
        if feeds.is_rates(symbol) or self.state.instruments.get(
                symbol, {}).get("asset_class") == "bond":
            # The curve's anchors (M10): the CBOE yield indices.
            for key in feeds.CURVE_FEEDS:
                if key not in self._poll_symbols:
                    self._poll_symbols.append(key)
            spot = "curve"
        logger.info("Quoting new listing %s (feed %s)", symbol, spot)

    def _add_option_symbol(self, symbol: str) -> None:
        """A listed option joins the quoting universe (no feed to poll)."""
        self._quote_symbols.append(symbol)
        self.state.resting_orders.setdefault(symbol, {
            "buy_id": None, "buy_qty": 0, "sell_id": None, "sell_qty": 0,
            "buy_ids": [], "sell_ids": []})
        logger.info("Quoting option %s", symbol)

    def on_region_status(self, data: dict) -> None:
        """REGION_STATUS (M14): learn the region map and phases. A region
        that just closed expired our day orders there — forget them, so the
        next open re-quotes instead of believing they still rest."""
        self.state.symbol_region.update(
            {str(k): str(v) for k, v in (data.get("symbols") or {}).items()})
        for region, row in (data.get("regions") or {}).items():
            self.state.region_phase[str(region)] = str(row.get("phase", ""))
        for region, move in (data.get("changed") or {}).items():
            if (move or {}).get("to") == "closed":
                for sym, r in self.state.symbol_region.items():
                    if r == region:
                        self._forget_quotes(sym)
            elif (move or {}).get("to") == "break":
                # M16: a lunch break keeps resting orders — pull ours (the
                # requote loop cancels them), requote at the reopen.
                for sym, r in self.state.symbol_region.items():
                    if r == region:
                        self._pull.add(sym)

    def _forget_quotes(self, symbol: str) -> None:
        """The venue pulled our orders on `symbol` (expiry / roll)."""
        resting = self.state.resting_orders.get(symbol)
        if resting is not None:
            resting.update({"buy_id": None, "buy_qty": 0, "sell_id": None,
                            "sell_qty": 0, "buy_ids": [], "sell_ids": []})
        self.state.last_quote_prices.pop(symbol, None)

    def _on_order_ack(self, msg: OrderAck) -> None:
        """Record the server-assigned order_id for our resting quote."""
        if msg.team_id != config.TEAM_ID:
            return
        resting = self.state.resting_orders.setdefault(
            msg.symbol, {"buy_id": None, "buy_qty": 0,
                         "sell_id": None, "sell_qty": 0,
                         "buy_ids": [], "sell_ids": []}
        )
        if msg.side == "buy":
            resting.setdefault("buy_ids", []).append(msg.order_id)
            if resting["buy_id"] is None:
                resting["buy_id"] = msg.order_id     # touch level
        else:
            resting.setdefault("sell_ids", []).append(msg.order_id)
            if resting["sell_id"] is None:
                resting["sell_id"] = msg.order_id

    def _on_trade(self, msg: TradeExecution) -> None:
        """Update position and track partial fills."""
        if msg.buyer_id == config.TEAM_ID:
            our_side = "buy"
        elif msg.seller_id == config.TEAM_ID:
            our_side = "sell"
        else:
            return

        resting = self.state.resting_orders.get(msg.symbol, {})
        our_fee = round(msg.fee / 2, 8)

        if our_side == "buy":
            remaining = resting.get("buy_qty", 0) - msg.quantity
            if remaining <= 0:
                resting["buy_id"]  = None
                resting["buy_qty"] = 0
            else:
                resting["buy_qty"] = remaining
            self.state.positions[msg.symbol] = (
                self.state.positions.get(msg.symbol, 0) + msg.quantity
            )
            logger.info("Fill: bought  %d %s @ %.4f (fee=%.4f, remaining=%d)",
                        msg.quantity, msg.symbol, msg.price, our_fee, max(0, remaining))
        else:
            remaining = resting.get("sell_qty", 0) - msg.quantity
            if remaining <= 0:
                resting["sell_id"]  = None
                resting["sell_qty"] = 0
            else:
                resting["sell_qty"] = remaining
            self.state.positions[msg.symbol] = (
                self.state.positions.get(msg.symbol, 0) - msg.quantity
            )
            logger.info("Fill: sold    %d %s @ %.4f (fee=%.4f, remaining=%d)",
                        msg.quantity, msg.symbol, msg.price, our_fee, max(0, remaining))

        self.state.fills += 1

    def _on_portfolio(self, msg: PortfolioUpdate) -> None:
        """Sync cash and positions from the authoritative server copy."""
        self.state.cash          = msg.cash
        self.state.positions     = dict(msg.positions)
        self.state.spread_income = msg.realized_pnl
        self.state.dv01          = getattr(msg, "dv01", 0.0)   # M10 (protocol 2)
        self.state.cs01          = getattr(msg, "cs01", 0.0)   # M21 (protocol 2)
        self.state.fx_exposure   = dict(msg.fx_exposure or {})
        self.state.greeks        = dict(getattr(msg, "greeks", None) or {})

    async def _on_session_event(self, msg: SessionEvent) -> None:
        if msg.event == "FX_UPDATE":
            # M11: the venue's FX rates, every FX_PUBLISH_TICKS (quiet).
            self.state.fx_rates = dict((msg.data or {}).get("rates") or {})
            return
        if msg.event == "REGION_STATUS":
            # M14: every REGION_PUBLISH_TICKS and on each open/close (quiet).
            self.on_region_status(msg.data or {})
            return
        if msg.event == "WORLD_STATUS":
            # M16: convertibility windows and the EM names (quiet).
            self.state.world = dict(msg.data or {})
            return
        if msg.event == "CONVERTIBILITY":
            d = msg.data or {}
            if d.get("currency"):
                conv = dict(self.state.world.get("convertibility") or {})
                conv[str(d["currency"])] = dict(d)
                self.state.world = {**self.state.world, "convertibility": conv}
            return
        if msg.event == "SESSION_PREOPEN":
            # Quote into the opening auction: orders rest without matching,
            # and the cross needs a book to clear against.
            self._session_open = True
            logger.info("Pre-open — quoting into the opening auction")
        elif msg.event == "SESSION_OPEN":
            self._session_open = True
            logger.info("Session open — quoting begins")
        elif msg.event == "SESSION_CLOSED":
            self._session_open = False
            logger.info("Session closed — flattening all positions")
            await self.flatten_all()
        elif msg.event in ("TRADING_HALT", "MARKET_HALT"):
            logger.warning("Market halt: %s", msg.message)
        elif msg.event in ("TRADING_RESUMED", "MARKET_RESUMED"):
            logger.info("Trading resumed: %s", msg.message)
        elif msg.event in ("EXPIRY", "DELISTED"):
            self._forget_quotes(str(msg.data.get("symbol", "")))
            if self.state.is_option(str(msg.data.get("symbol", ""))):
                # An expired option never relists under the same name.
                sym = str(msg.data.get("symbol", ""))
                if sym in self._quote_symbols:
                    self._quote_symbols.remove(sym)
            logger.info("Session event: %s — %s", msg.event, msg.message)
        elif msg.event == "CURVE_UPDATE":
            # M10: the venue's curve (every CURVE_PUBLISH_TICKS and on moves).
            ccy = str((msg.data or {}).get("currency", "USD"))
            self.state.curves[ccy] = dict(msg.data or {})
            logger.debug("Curve %s: %s", ccy, (msg.data or {}).get("zeros"))
        elif msg.event == "LISTING":
            # A roll renames <root>2 → <root>1: the venue cancelled our
            # quotes on both, and the instrument terms changed.
            for sym in msg.data.get("symbols") or []:
                self._forget_quotes(sym)
                spec = (msg.data.get("instruments") or {}).get(sym)
                if spec:
                    self.state.instruments[sym] = dict(spec)
            logger.info("Session event: %s — %s", msg.event, msg.message)
        else:
            logger.info("Session event: %s — %s", msg.event, msg.message)

    def _on_leaderboard(self, msg: Leaderboard) -> None:
        for entry in msg.brokers:
            if entry.get("team_id") == config.TEAM_ID:
                logger.info(
                    "Leaderboard tick=%d | realized=%.2f fills=%d net_worth=%.2f",
                    msg.tick,
                    entry.get("realized_pnl", 0),
                    self.state.fills,
                    entry.get("net_worth", 0),
                )
                break

    # ------------------------------------------------------------------
    # Quoting
    # ------------------------------------------------------------------

    def quote_centre(self, symbol: str) -> float | None:
        """The price to quote around: the venue's mark, anchored on Yahoo.

        A market maker does not invent prices — it quotes around the market's
        own reference and lets order flow move it. So the centre is the venue's
        latest mark (BookSnapshot.ref_price: microprice blended with the shared
        fundamental, plus live trade impact), pulled slowly toward the external
        Yahoo reference when one is available.

        The pull is slow on purpose — REFERENCE_HALFLIFE seconds to close half
        the gap — because Yahoo is a 5-second poll of a different market. Fast
        anchoring would import that feed's staleness as noise; no anchoring at
        all would let the venue drift away from the real security forever.

        There is no randomness anywhere in here. Quotes move when the market
        moves or when the anchor moves, and that is the whole list. (Until
        Aug 2026 this ran a private Ornstein-Uhlenbeck walk with a 200%
        annualized vol, which added a ~0.06% random jump every 0.5s to every
        symbol on every venue independently — pure injected noise that no
        strategy could read and that pulled venues apart.)
        """
        if feeds.is_commodity_future(symbol):
            return self.future_centre(symbol)
        venue = self.state.exchange_prices.get(symbol)
        yahoo = self.state.yahoo_prices.get(symbol)
        if not venue:
            return yahoo or None
        if not yahoo:
            return venue
        # Exponential pull toward the external reference.
        halflife = max(config.REFERENCE_HALFLIFE, config.REQUOTE_INTERVAL_SEC)
        alpha = 1.0 - 0.5 ** (config.REQUOTE_INTERVAL_SEC / halflife)
        return venue + alpha * (yahoo - venue)

    def future_centre(self, symbol: str) -> float | None:
        """Centre for a commodity month (§9.3): the venue mark, or — when
        the venue has not marked it — S × (1 + c × τ) from our spot feed,
        with carry and days-to-expiry from the last instrument_mark."""
        venue = self.state.exchange_prices.get(symbol)
        if venue:
            return venue
        spot = self.state.yahoo_prices.get(feeds.poll_symbol(symbol) or "")
        if not spot:
            return None
        mark = self.state.instrument_marks.get(symbol) or {}
        carry = float(mark.get("carry", 0.0))
        days = float(mark.get("days_to_expiry", 0.0))
        return spot * (1.0 + carry * days / 252.0)

    @staticmethod
    def requote_threshold(centre: float) -> float:
        """How far the centre may drift, in dollars, before we requote.

        Scaled with price (REQUOTE_THRESHOLD_BPS) because staleness only means
        anything in relative terms, with REQUOTE_THRESHOLD as an absolute floor
        so we never chase sub-penny noise.
        """
        return max(config.REQUOTE_THRESHOLD,
                   abs(centre) * config.REQUOTE_THRESHOLD_BPS / 10_000.0)

    def needs_requote(self, symbol: str, centre: float) -> bool:
        """True if this symbol's quote is missing, stale, or off the market.

        Requoting on a timer alone means cancelling and replacing a perfectly
        good quote 120 times a minute: it burns the message quota, pays a
        cancel fee every week that charges one, loses queue priority, and
        leaves the book one-sided for a moment on every single cycle. Quote
        only when the market has actually moved past `requote_threshold`, or
        when there is nothing resting to defend.

        Too LOOSE a threshold is its own bug: a resting quote that is allowed
        to drift far from the mark sits behind another desk's, and the touch
        (and every student's chart) jumps between the two whenever one side is
        taken. That is why the threshold is measured in basis points.
        """
        last = self.state.last_quote_prices.get(symbol)
        if last is None:
            return True                        # never quoted this symbol
        resting = self.state.resting_orders.get(symbol, {})
        if not resting.get("buy_qty") or not resting.get("sell_qty"):
            return True                        # a side was filled or pulled
        threshold = self.requote_threshold(centre)
        terms = self.state.contract_terms(symbol)
        if terms is not None and self.state.is_fx(symbol):
            # M11: an FX pair moves in pips — a one-cent floor is 100 pips,
            # and 5 bp is wider than the quote: requote on a half-spread.
            threshold = max(terms[1], config.FX_SPREAD_PIPS * terms[1] / 2.0)
        if abs(centre - last) >= threshold:
            return True                        # the market moved
        age = time.time() - self.state.last_quote_time.get(symbol, 0.0)
        return age >= config.QUOTE_MAX_AGE_SEC  # backstop: never rest forever

    @staticmethod
    def quote_cost() -> float:
        """Messages one full requote of one symbol costs the venue quota.

        Cancel both sides of a QUOTE_LEVELS ladder, then repost both sides.
        """
        return 4.0 * config.QUOTE_LEVELS

    def spend_msg_budget(self, cost: float, now: float) -> bool:
        """Consume `cost` messages from this second's budget. False if short.

        A plain rolling one-second window rather than a token bucket: the
        venue meters per tick, so the desk's own limit is per second too.
        REQUOTE_MSG_BUDGET_PER_SEC = 0 disables it.
        """
        budget = config.REQUOTE_MSG_BUDGET_PER_SEC
        if budget <= 0:
            return True
        if now - self._msg_window_start >= 1.0:
            self._msg_window_start = now
            self._msgs_this_second = 0.0
        if self._msgs_this_second + cost > budget:
            return False
        self._msgs_this_second += cost
        return True

    def rotated_symbols(self) -> list[str]:
        """The quoting universe, starting where the last pass left off."""
        syms = list(self._quote_symbols)
        if not syms:
            return []
        return syms[self._rotate % len(syms):] + syms[:self._rotate % len(syms)]

    async def quote_symbol(self, symbol: str) -> None:
        """Post a fresh bid + ask around the centre, if the market moved.

        Level 1 quoting: symmetric, fixed width, fixed size. The interesting
        parts — widening on volatility (Level 3), skewing on inventory
        (Level 4) — are the student's job; see compute_spread / compute_skew.
        """
        if symbol in self._pull:                  # M16: a lunch break began
            self._pull.discard(symbol)
            await self.cancel_quotes(symbol)
            return
        if getattr(self, "credit_only", False) and not rates_quoting.is_cds(
                self.state, symbol):              # M21: a credit-only dealer
            return
        if getattr(self, "vol_only", False) and not rates_quoting.is_vol_product(
                self.state, symbol):              # M23: a vol-only dealer
            return
        if getattr(self, "hybrid_only", False) and not rates_quoting.is_hybrid(
                self.state, symbol):              # M25: a hybrids-only dealer
            return
        if self.state.region_closed(symbol):      # M14: its region is shut
            return
        if self.state.controlled_ccy_shut(symbol):   # M16: outside the window
            return
        centre = self.quote_centre(symbol)
        if not centre:
            return
        if not self.needs_requote(symbol, centre):
            return
        if self.state.is_option(symbol):          # M12: quoted in vol
            await self._quote_option(symbol)
            return

        spread = self.state.compute_spread(symbol)
        skew   = self.state.compute_skew(symbol)
        half   = spread / 2
        terms = self.state.contract_terms(symbol)
        if terms is not None:
            if rates_quoting.is_securitized(self.state, symbol):
                # M13: price quote, 8 ticks wide, leaned by eff. duration.
                quote = rates_quoting.mbs_prices(self.state, symbol, centre)
                if quote is not None:
                    bid, ask = quote
                    await self._quote_contract(
                        symbol, (bid + ask) / 2, (ask - bid) / 2, 0.0,
                        terms[1], size=config.MBS_QUOTE_SIZE, track=centre)
                return
            if rates_quoting.is_vol_product(self.state, symbol):
                # M23: VX in index points, variance swaps in vol points,
                # skewed by the desk's net vega.
                quote = rates_quoting.vol_product_prices(self.state, symbol, centre)
                if quote is not None:
                    bid, ask = quote
                    await self._quote_contract(
                        symbol, (bid + ask) / 2, (ask - bid) / 2, 0.0,
                        terms[1], size=config.VOL_QUOTE_SIZE, track=centre)
                return
            if rates_quoting.is_hybrid(self.state, symbol):
                # M25: price around the model, skewed by delta-adjusted inventory.
                quote = rates_quoting.hybrid_prices(self.state, symbol, centre)
                if quote is not None:
                    bid, ask = quote
                    await self._quote_contract(
                        symbol, (bid + ask) / 2, (ask - bid) / 2, 0.0,
                        terms[1], size=config.HYBRID_QUOTE_SIZE, track=centre)
                return
            if rates_quoting.is_cds(self.state, symbol):
                # M21: quote in spread, skewed by the desk's CS01.
                quote = rates_quoting.cds_prices(self.state, symbol, centre)
                if quote is not None:
                    bid, ask = quote
                    await self._quote_contract(
                        symbol, (bid + ask) / 2, (ask - bid) / 2, 0.0,
                        terms[1], size=config.CDS_QUOTE_SIZE, track=centre)
                return
            if rates_quoting.is_bond(self.state, symbol):
                # M10: quote in yield, skewed by the desk's DV01.
                quote = rates_quoting.bond_prices(self.state, symbol, centre)
                if quote is not None:
                    bid, ask = quote
                    await self._quote_contract(
                        symbol, (bid + ask) / 2, (ask - bid) / 2, 0.0,
                        terms[1], size=config.BOND_QUOTE_SIZE, track=centre)
                    return
            if self.state.is_fx(symbol):       # M11: skew against base-ccy exposure
                skew += self.state.fx_skew(symbol, terms[1])
            await self._quote_contract(symbol, centre, half, skew, terms[1])
            return
        # Quote on the penny grid: the venue snaps anyway (buys down, sells
        # up), so snapping here keeps our tracked quote equal to the resting
        # one — otherwise every requote decision compares different prices.
        bid_price = math.floor((centre - half + skew) * 100) / 100
        ask_price = math.ceil((centre + half + skew) * 100) / 100

        if bid_price <= 0 or ask_price <= bid_price:
            logger.debug("Degenerate quote for %s — skipping (centre=%.4f)",
                         symbol, centre)
            return

        await self.cancel_quotes(symbol)

        if not self._session_open:
            return

        # A real book is a LADDER, not a single quote pair: post QUOTE_LEVELS
        # levels per side, each one half-spread further out and bigger than
        # the last (the touch is small and tight; depth is cheap and wide).
        half_step = max(half, 0.01)
        total_bid = total_ask = 0
        for lvl in range(config.QUOTE_LEVELS):
            bid_size, ask_size = self.level_sizes(symbol, lvl)
            lvl_bid = math.floor((bid_price - lvl * half_step) * 100) / 100
            lvl_ask = math.ceil((ask_price + lvl * half_step) * 100) / 100
            if lvl_bid <= 0:
                continue
            if bid_size > 0:
                await self._send(PlaceOrder(
                    team_id=config.TEAM_ID, symbol=symbol, side="buy",
                    order_type="limit", price=lvl_bid, quantity=bid_size,
                ))
            if ask_size > 0:
                await self._send(PlaceOrder(
                    team_id=config.TEAM_ID, symbol=symbol, side="sell",
                    order_type="limit", price=lvl_ask, quantity=ask_size,
                ))
            total_bid += max(bid_size, 0)
            total_ask += max(ask_size, 0)

        # Track the quote optimistically: the OrderAck fills in the ids we need
        # for cancelling, but the requote decision must not wait for a round
        # trip — otherwise a slow ack means cancel/replacing every cycle again.
        resting = self.state.resting_orders.setdefault(
            symbol, {"buy_id": None, "buy_qty": 0, "sell_id": None,
                     "sell_qty": 0, "buy_ids": [], "sell_ids": []})
        resting["buy_qty"] = total_bid
        resting["sell_qty"] = total_ask
        self.state.last_quote_prices[symbol] = centre
        self.state.last_quote_time[symbol] = time.time()
        src = "venue+yahoo" if self.state.yahoo_prices.get(symbol) else "venue"
        logger.info("Quoted %s bid=%.4f ask=%.4f centre=%.4f [%s]",
                    symbol, bid_price, ask_price, centre, src)

    async def _quote_contract(self, symbol: str, centre: float, half: float,
                              skew: float, tick: float, size: int | None = None,
                              track: float | None = None,
                              size_step: int | None = None) -> None:
        """quote_symbol for a non-equity spec: the ladder on ITS tick grid,
        sized in contracts (FUTURES_QUOTE_SIZE per level step, or `size`).
        `track` is the centre the requote decision compares against (the
        venue mark), when the quote itself is centred elsewhere (a skew)."""
        # Decimals the grid needs: 0.01 → 2, 0.001 → 3, and a 1/32 (0.03125)
        # bond tick → 5 (log10 alone would round 32nds to cents).
        digits = len(f"{tick:.10f}".rstrip("0").split(".")[1])

        def down(px: float) -> float:
            return round(math.floor(px / tick + 1e-9) * tick, digits)

        def up(px: float) -> float:
            return round(math.ceil(px / tick - 1e-9) * tick, digits)

        bid_price, ask_price = down(centre - half + skew), up(centre + half + skew)
        if bid_price <= 0 or ask_price <= bid_price:
            return
        await self.cancel_quotes(symbol)
        if not self._session_open:
            return
        step = max(half, tick)
        total = 0
        unit = size if size else config.FUTURES_QUOTE_SIZE
        for lvl in range(config.QUOTE_LEVELS):
            size = (size_step or unit) * (lvl + 1)
            lvl_bid, lvl_ask = down(bid_price - lvl * step), up(ask_price + lvl * step)
            if lvl_bid <= 0:
                continue
            await self._send(PlaceOrder(
                team_id=config.TEAM_ID, symbol=symbol, side="buy",
                order_type="limit", price=lvl_bid, quantity=size))
            await self._send(PlaceOrder(
                team_id=config.TEAM_ID, symbol=symbol, side="sell",
                order_type="limit", price=lvl_ask, quantity=size))
            total += size
        resting = self.state.resting_orders.setdefault(
            symbol, {"buy_id": None, "buy_qty": 0, "sell_id": None,
                     "sell_qty": 0, "buy_ids": [], "sell_ids": []})
        resting["buy_qty"] = total
        resting["sell_qty"] = total
        self.state.last_quote_prices[symbol] = centre if track is None else track
        self.state.last_quote_time[symbol] = time.time()
        logger.info("Quoted %s bid=%.4f ask=%.4f centre=%.4f [contract]",
                    symbol, bid_price, ask_price, centre)

    async def _quote_option(self, symbol: str) -> None:
        """Ladder an option around its vol quote, skewed by net delta."""
        quote = self.state.option_quote(symbol)
        if quote is None:
            return
        bid, ask = quote
        half = (ask - bid) / 2.0
        centre = (ask + bid) / 2.0
        skew = self.state.option_skew(symbol, half)
        tick = float((self.state.instruments.get(symbol) or {}).get("tick_size") or 0.01)
        await self._quote_contract(symbol, centre, half, skew, tick,
                                   size_step=config.OPTION_QUOTE_SIZE)
        # Requote decisions compare against the venue mark (quote_centre).
        venue = self.quote_centre(symbol)
        if venue and symbol in self.state.last_quote_prices:
            self.state.last_quote_prices[symbol] = venue

    async def hedge_delta(self) -> list[tuple[str, str, int]]:
        """Bring |net delta| per underlying inside DELTA_BAND (§12.7).

        Reads PortfolioUpdate.greeks (delta in shares, shares included) and
        sends one IOC in the underlying at the touch-side venue mark ± 1%
        for the excess back to zero. Returns the orders sent (tests).
        """
        sent: list[tuple[str, str, int]] = []
        band = max(0, config.DELTA_BAND)
        for und, g in list(self.state.greeks.items()):
            net = float(g.get("delta") or 0.0)
            if abs(net) <= band:
                continue
            qty = int(round(abs(net)))
            if qty < 1:
                continue
            ref = self.state.exchange_prices.get(und)
            if not ref:
                continue
            side = "sell" if net > 0 else "buy"
            px = ref * (0.99 if side == "sell" else 1.01)
            px = math.floor(px * 100) / 100 if side == "sell" else math.ceil(px * 100) / 100
            await self._send(PlaceOrder(
                team_id=config.TEAM_ID, symbol=und, side=side, order_type="ioc",
                price=px, quantity=qty))
            sent.append((und, side, qty))
            logger.info("Delta hedge %s %s %d (net delta %+.0f, band %d)",
                        side, und, qty, net, band)
        return sent

    def level_sizes(self, symbol: str, lvl: int) -> tuple[int, int]:
        """(bid size, ask size) for ladder level `lvl` (0 = the touch).

        Level 1: QUOTE_SIZE x (lvl + 1) on both sides.
        """
        size = config.QUOTE_SIZE * (lvl + 1)
        return size, size

    async def cancel_quotes(self, symbol: str) -> None:
        """Cancel the resting bid and ask for one symbol."""
        resting = self.state.resting_orders.get(symbol, {})
        for id_key, ids_key, qty_key in (("buy_id", "buy_ids", "buy_qty"),
                                         ("sell_id", "sell_ids", "sell_qty")):
            ids = set(resting.get(ids_key) or [])
            if resting.get(id_key):
                ids.add(resting[id_key])
            for order_id in ids:
                await self._send(CancelOrder(
                    team_id=config.TEAM_ID, order_id=order_id, symbol=symbol,
                ))
            resting[id_key] = None
            resting[ids_key] = []
            resting[qty_key] = 0
        # Nothing is resting, so the next look must quote regardless of moves.
        self.state.last_quote_prices.pop(symbol, None)

    async def cancel_all_quotes(self) -> None:
        """Cancel all resting orders across all symbols."""
        for sym in list(self._quote_symbols):
            try:
                await self.cancel_quotes(sym)
            except Exception:
                logger.exception("Error cancelling quotes for %s", sym)

    async def requote_loop(self) -> None:
        """Wake every REQUOTE_INTERVAL_SEC and requote what has moved.

        The timer is only how often we LOOK; `needs_requote` decides whether
        anything is actually sent, so a quiet market costs no messages.
        """
        # ═══════════════════════════════════════════
        # LEVEL 2 TODO: Smart Requoting
        #
        # The polling loop below reacts at best REQUOTE_INTERVAL_SEC late, and
        # every requote cancels BOTH sides even when only one is wrong.
        # Upgrade it:
        #   * drive requotes from the BookSnapshot handler (event-driven), so
        #     you react on the tick the market moves instead of on a timer
        #   * amend one side at a time — the untouched side keeps its place in
        #     the queue, and the book is never left one-sided
        #   * back off when your own quote is already at the top of the book
        #
        # Measure it: fills per message sent, and how often you are the top of
        # book when a taker arrives.
        # ═══════════════════════════════════════════
        while True:
            await asyncio.sleep(config.REQUOTE_INTERVAL_SEC)
            if not self._session_open:
                continue
            if config.BROKER_DELTA_HEDGE and self.state.greeks:
                try:
                    await self.hedge_delta()          # M12 §12.7
                except Exception:
                    logger.exception("hedge_delta failed")
            # Stagger the INITIAL book: open at most QUOTE_BURST_SYMBOLS
            # not-yet-quoted symbols per pass, or a fresh connect fires the
            # full ladder for every symbol in one tick and eats the venue's
            # message quota (RATE_LIMITED on the very first look).
            fresh_budget = config.QUOTE_BURST_SYMBOLS
            # Rotate the order every pass: with a message budget, a fixed
            # order would refresh AAPL forever and leave INTC unquoted.
            order = self.rotated_symbols()
            served = 0
            for sym in order:
                fresh = sym not in self.state.last_quote_prices
                if fresh:
                    if fresh_budget <= 0:
                        served += 1
                        continue            # next pass, 0.5s away
                    fresh_budget -= 1
                # Decide BEFORE spending budget whether this symbol would
                # send anything at all — an unchanged quote is free, and
                # must not consume the allowance a moved symbol needs.
                centre = self.quote_centre(sym)
                if not centre or not self.needs_requote(sym, centre):
                    served += 1
                    continue
                if not self.spend_msg_budget(self.quote_cost(), time.time()):
                    break        # out of messages this second — resume here
                served += 1
                try:
                    await self.quote_symbol(sym)
                except Exception:
                    logger.exception("requote_loop error for %s", sym)
            if order:
                self._rotate = (self._rotate + served) % len(order)

    # ------------------------------------------------------------------
    # Yahoo Finance price feed
    # ------------------------------------------------------------------

    def start_yahoo_feeds(self) -> None:
        """Poll Yahoo Finance in a background daemon thread.

        yfinance has no WebSocket API, so we poll every YAHOO_POLL_INTERVAL
        seconds.  Returns the last traded price even when markets are closed,
        so this works on weekends and outside trading hours.

        A no-op on the secondary instances of a multi-venue desk: they read the
        primary's dict (see `_run_all_venues`) instead of polling N times.
        """
        if not self._own_yahoo_feed:
            return
        self._loop = asyncio.get_event_loop()
        t = threading.Thread(
            target=self._yahoo_poll_loop,
            args=(self._poll_symbols,),
            daemon=True,
            name="yahoo-feed",
        )
        t.start()
        logger.info(
            "Yahoo Finance feed started for %s (every %.0f s)",
            config.EQUITY_SYMBOLS, config.YAHOO_POLL_INTERVAL,
        )

    def _yahoo_poll_loop(self, symbols: list[str]) -> None:
        """Runs in the yahoo-feed thread. Never raises — errors are logged."""
        try:
            import yfinance as yf
        except ImportError:
            logger.error("yfinance not installed. Run:  pip install yfinance")
            return

        while True:
            # A live list: a commodity listing appends its spot series.
            for sym in list(symbols):
                feed = feeds.feed_for(sym) or feeds.Feed(sym)
                try:
                    price = feed.transform(
                        float(yf.Ticker(feed.yf_ticker).fast_info.last_price))
                    if price > 0:
                        # Reference only. price_history holds the VENUE mark at
                        # requote cadence, which is the series a volatility
                        # estimate wants (see compute_spread, Level 3); a 5s
                        # poll of another market is not.
                        self.state.yahoo_prices[sym] = price
                        logger.debug("Yahoo %s = %.4f", sym, price)
                except Exception as exc:
                    logger.debug("Yahoo fetch failed for %s: %s", sym, exc)
            time.sleep(config.YAHOO_POLL_INTERVAL)

    # ------------------------------------------------------------------
    # Session end
    # ------------------------------------------------------------------

    async def flatten_all(self) -> None:
        """Cancel all open quotes and liquidate all positions at market."""
        await self.cancel_all_quotes()
        for symbol, qty in list(self.state.positions.items()):
            if qty == 0:
                continue
            side = "sell" if qty > 0 else "buy"
            size = abs(qty)
            logger.info("Flattening: %s %d %s at market", side, size, symbol)
            await self._send(PlaceOrder(
                team_id=config.TEAM_ID, symbol=symbol,
                side=side, order_type="market", price=0.0, quantity=size,
            ))

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Connect, start Yahoo feed, and run quote loops; reconnect on drop."""
        _print_startup()
        self.start_yahoo_feeds()
        retry_delay = 3.0
        while True:
            try:
                await self.connect_to_exchange()
                self._session_open = False
                # Same shape as the trader: the listen loop RETURNS on a
                # clean close (a restarting venue sends a close frame), so
                # gather()-ing it with the infinite requote loop hung forever
                # and the broker never reconnected.
                listener = asyncio.create_task(self.listen_to_exchange())
                requoter = asyncio.create_task(self.requote_loop())
                try:
                    await listener
                finally:
                    requoter.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await requoter
                logger.warning(
                    "Exchange closed the connection — reconnecting in %.0fs",
                    retry_delay)
            except websockets.exceptions.ConnectionClosed as exc:
                logger.warning("Exchange connection closed: %s — reconnecting in %.0fs",
                               exc, retry_delay)
            except OSError as exc:
                logger.warning("Could not reach exchange: %s — retrying in %.0fs",
                               exc, retry_delay)
            except Exception:
                logger.exception("Unexpected error — reconnecting in %.0fs", retry_delay)
            finally:
                try:
                    await self.cancel_all_quotes()
                except Exception:
                    pass
                if self._ws:
                    # close() is idempotent; the legacy `.closed` attribute
                    # is gone in websockets >= 12 (this line only runs on the
                    # reconnect path, which the hang bug kept unreachable).
                    with contextlib.suppress(Exception):
                        await self._ws.close()
            await asyncio.sleep(retry_delay)


# ---------------------------------------------------------------------------
# Startup banner
# ---------------------------------------------------------------------------

def _print_startup() -> None:
    for name in config.DEPRECATED_ENV:
        logger.warning(
            "%s is set but ignored: the broker no longer runs its own random "
            "walk — quotes follow the venue mark and the Yahoo anchor. See "
            "docs/SEASON_GUIDE.md 'How a price is formed'.", name)
    symbols = ", ".join(config.EQUITY_SYMBOLS)
    lines = [
        "",
        "╔══════════════════════════════════════════════╗",
        "║         AlgoArena — Broker Bot               ║",
        "╠══════════════════════════════════════════════╣",
        f"║  Team:     {config.TEAM_ID:<34}║",
        f"║  Exchange: {config.EXCHANGE_URL:<34}║",
        f"║  Symbols:  {symbols:<34}║",
        f"║  Spread:   ${config.BASE_SPREAD:.2f}  Qty: {config.QUOTE_SIZE:<25}║",
        f"║  Feed:     Yahoo Finance (every {config.YAHOO_POLL_INTERVAL:.0f}s){'':<13}║",
        "╚══════════════════════════════════════════════╝",
        "",
    ]
    print("\n".join(lines))


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

async def _run_all_venues(bot_cls: type | None = None) -> None:
    """Run one BrokerBot per exchange in EXCHANGE_URLS (or the single default).

    Quoting the same symbols on every venue is what keeps fragmented markets
    in line — but ONLY if every venue is quoted from the same reference.
    A real multi-venue market maker has one pricing brain and N execution
    gateways, so the instances share their price state (external anchor and
    intraday walk) while keeping per-venue execution state (resting orders,
    positions) separate.
    """
    bot_cls = bot_cls or BrokerBot
    urls = [u.strip() for u in config.EXCHANGE_URLS if u.strip()]
    if len(urls) <= 1:
        await bot_cls(urls[0] if urls else None).run()
        return
    logging.getLogger(__name__).info("Multi-venue mode: quoting on %d exchanges", len(urls))
    bots = [bot_cls(url) for url in urls]
    # One shared pricing brain, N execution gateways: the EXTERNAL reference is
    # shared (there is only one Apple), while each venue's own mark and quote
    # state stay local — a venue's price is its own, and the desk quotes each
    # one around it. Only one instance needs to poll Yahoo.
    for b in bots[1:]:
        b.state.yahoo_prices = bots[0].state.yahoo_prices
        b._own_yahoo_feed = False
    await asyncio.gather(*(b.run() for b in bots))


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    asyncio.run(_run_all_venues())
