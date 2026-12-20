"""
arena.run — run a Trader over the wire protocols (M15 §15.12, docs/WIRE.md).

    from arena import Trader, run

    class MyTrader(Trader):
        def on_tick(self, market, portfolio): ...

    run(MyTrader())                                         # = MyTrader().run(): WebSocket
    run(MyTrader(), transport="fix")                        # orders over FIX 4.4
    run(MyTrader(), transport="fix", transport_md="binary") # + books from the binary feed
    run(MyTrader(), transport_md="binary", md_transport="tcp")

`on_tick` and every other hook are unchanged. What changes underneath:

* transport="fix" — orders go out as NewOrderSingle through arena.FixClient;
  fills come back as ExecutionReports, which call on_fill and build the
  portfolio (FIX is order entry only: no PortfolioUpdate). The portfolio
  starts at STARTING_CASH and flat — it is this session's fills, not the
  season's carried book. Market data comes from a WebSocket OBSERVER (books,
  session events): a trader WebSocket under your bot id would take the FIX
  session's slot.
* transport_md="binary" — books come from arena.MdClient (multicast on a LAN,
  md_transport="tcp" on the hosted venue); WebSocket BookSnapshots are then
  ignored. With transport="fix" too there is no WebSocket at all, and the
  session gate follows the feed's venue Status (OPEN / CLOSED).

transport="ws", transport_md="ws" (the defaults) is exactly Trader.run().
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from types import SimpleNamespace
from typing import Any

import websockets

import trader.config as _config
from shared.messages import Handshake, SessionEvent, Signal
from trader.trader import MarketData, Portfolio

logger = logging.getLogger(__name__)

TRANSPORTS = ("ws", "fix")
MD_TRANSPORTS = ("ws", "binary")


def run(trader: Any, transport: str = "ws", transport_md: str = "ws", *,
        md_transport: str | None = None, fix_options: dict | None = None,
        md_options: dict | None = None) -> None:
    """Connect `trader` (an arena.Trader) and trade until interrupted.

    transport     "ws" (JSON over WebSocket, the default) | "fix" (FIX 4.4)
    transport_md  "ws" (BookSnapshots, the default) | "binary" (the MD feed)
    md_transport  for "binary": "multicast" (LAN, default; env MD_TRANSPORT)
                  or "tcp" (the hosted venue's MD-TCP stream)
    fix_options   extra arena.FixClient keyword arguments (port, tls, heartbeat …)
    md_options    extra arena.MdClient keyword arguments (port, group, iface, tls …)
    """
    if transport not in TRANSPORTS:
        raise ValueError(f"transport must be one of {TRANSPORTS}, not {transport!r}")
    if transport_md not in MD_TRANSPORTS:
        raise ValueError(f"transport_md must be one of {MD_TRANSPORTS}, not {transport_md!r}")
    if transport == "ws" and transport_md == "ws":
        trader.run()                          # today's path, untouched
        return
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    bot = WireTraderBot(trader, transport, transport_md, md_transport=md_transport,
                        fix_options=fix_options, md_options=md_options)
    asyncio.run(bot.run())


class _WireMarket(MarketData):
    """MarketData whose books come from the binary feed when `binary`."""

    def __init__(self, binary: bool) -> None:
        super().__init__()
        self._binary = binary

    def update_book(self, snapshot) -> None:          # the WebSocket path
        if not self._binary:
            super().update_book(snapshot)

    def update_book_binary(self, snapshot) -> None:
        super().update_book(snapshot)


class _ErPortfolio(Portfolio):
    """A portfolio built from this session's ExecutionReports (FIX)."""

    def __init__(self) -> None:
        super().__init__()
        self._avg: dict[str, float] = {}

    def apply_fill(self, side: str, symbol: str, qty: int, price: float,
                   fee: float, rebate: float) -> None:
        signed = qty if side == "buy" else -qty
        pos = self.positions.get(symbol, 0)
        avg = self._avg.get(symbol, 0.0)
        if pos == 0 or (pos > 0) == (signed > 0):          # open / add
            new = pos + signed
            self._avg[symbol] = (avg * abs(pos) + price * qty) / abs(new)
        else:                                               # reduce / flip
            closed = min(abs(pos), qty)
            self.realized_pnl += closed * (price - avg) * (1 if pos > 0 else -1)
            new = pos + signed
            if new != 0 and (new > 0) != (pos > 0):
                self._avg[symbol] = price
            elif new == 0:
                self._avg.pop(symbol, None)
        self.positions[symbol] = new
        if new == 0:
            self.positions.pop(symbol, None)
        self.cash -= signed * price
        self.cash += rebate - fee
        self.total_fees_paid += fee

    def _mark(self, market: MarketData) -> float:
        val = 0.0
        for sym, qty in self.positions.items():
            mid = market.mid_price(sym) or self._avg.get(sym, 0.0)
            val += qty * mid
        return val

    def net_worth(self, market: MarketData) -> float:
        return self.cash + self._mark(market)

    def unrealized_pnl(self, market: MarketData) -> float:
        return sum(qty * ((market.mid_price(s) or self._avg.get(s, 0.0)) - self._avg.get(s, 0.0))
                   for s, qty in self.positions.items())


from arena.trader import _AdaptedTraderBot  # noqa: E402  (after the helpers above)


class WireTraderBot(_AdaptedTraderBot):
    """_AdaptedTraderBot with FIX order entry and/or binary market data."""

    def __init__(self, owner: Any, transport: str = "fix", transport_md: str = "ws", *,
                 md_transport: str | None = None, fix_options: dict | None = None,
                 md_options: dict | None = None) -> None:
        super().__init__(owner)
        self.transport = transport
        self.transport_md = transport_md
        self.md_transport = md_transport or os.environ.get("MD_TRANSPORT", "multicast")
        self.fix_options = dict(fix_options or {})
        self.md_options = dict(md_options or {})
        self.uses_ws = not (transport == "fix" and transport_md == "binary")
        self.fix = None
        self.md = None
        self.market = _WireMarket(transport_md == "binary")
        if transport == "fix":
            self.portfolio = _ErPortfolio()
        self._venue_status: str | None = None
        self.retry_delay = 3.0

    # ── connections ──────────────────────────────────────────────────────

    async def connect(self) -> None:
        """WebSocket: as an observer when orders go over FIX."""
        self._ws = await websockets.connect(_config.EXCHANGE_URL)
        role = "observer" if self.transport == "fix" else "trader"
        await self._ws.send(Handshake(team_id=_config.TEAM_ID, role=role, level=1,
                                      token=_config.ARENA_TOKEN,
                                      protocol=_config.PROTOCOL).model_dump_json())
        logger.info("Connected to %s as %s (%s)", _config.EXCHANGE_URL, _config.TEAM_ID, role)

    def _make_fix(self):
        from arena.fix_client import FixClient
        opts = {"host": os.environ.get("FIX_HOST") or None,
                "port": int(os.environ.get("FIX_PORT", "9878"))}
        opts.update(self.fix_options)
        return FixClient(_config.TEAM_ID, _config.ARENA_TOKEN, **opts)

    def _make_md(self):
        from arena.md_client import MdClient
        opts: dict = {"host": os.environ.get("MD_HOST") or None}
        opts.update(self.md_options)
        md = MdClient(_config.TEAM_ID, _config.ARENA_TOKEN, transport=self.md_transport, **opts)
        md.on_book = self._on_md_book
        md.on_status = self._on_md_status
        return md

    # ── binary feed → MarketData / session gate ──────────────────────────

    def _on_md_book(self, symbol: str, book) -> None:
        bids = [[p, q] for p, q in book.bids if p is not None]
        asks = [[p, q] for p, q in book.asks if p is not None]
        ref = book.ref_price or 0.0
        if bids and asks:
            mid, spread = (bids[0][0] + asks[0][0]) / 2, asks[0][0] - bids[0][0]
        else:
            mid, spread = ref, 0.0
        self.market.update_book_binary(SimpleNamespace(
            symbol=symbol, bids=bids, asks=asks, mid_price=mid, spread=spread,
            instrument_mark=None, region="", region_phase=""))

    def _on_md_status(self, symbol: str | None, status: str, reason: int, value: int) -> None:
        if self.uses_ws:
            return                            # the WebSocket's SessionEvents rule
        if symbol is None:
            if status == self._venue_status:
                return                        # a snapshot repeats the state
            self._venue_status = status
            event = {"PREOPEN": "SESSION_PREOPEN", "OPEN": "SESSION_OPEN",
                     "RESUMED": "SESSION_OPEN", "CLOSED": "SESSION_CLOSED"}.get(status)
            if event:
                asyncio.ensure_future(self._on_session_event(SessionEvent(
                    event=event, message="binary feed venue status")))
                return
            name = f"VENUE_{status}"
        else:
            name = f"SYMBOL_{status}"
        try:
            self._owner.on_event(name, symbol or "", {"reason": reason, "value": value})
        except Exception:
            logger.exception("on_event raised — ignored")

    # ── orders over FIX ──────────────────────────────────────────────────

    def _on_trade(self, msg) -> None:
        if self.transport == "fix":
            return                            # our fills arrive as ExecutionReports
        super()._on_trade(msg)

    async def _place_order(self, signal: Signal) -> None:
        if self.fix is None:
            await super()._place_order(signal)
            return
        if self.fix.closed:
            logger.debug("FIX session closed — order dropped")
            return
        await self.fix.new_order(signal.symbol, signal.side, signal.quantity, signal.price)

    async def flatten_all_positions(self) -> None:
        if self.fix is None:
            await super().flatten_all_positions()
            return
        for symbol, qty in list(self.portfolio.positions.items()):
            if qty and not self.fix.closed:
                logger.info("Flattening over FIX: %s %d %s at market",
                            "sell" if qty > 0 else "buy", abs(qty), symbol)
                await self.fix.new_order(symbol, "sell" if qty > 0 else "buy", abs(qty),
                                         ord_type="market")

    async def _fix_reader(self) -> None:
        async for er in self.fix.exec_reports():
            if er.exec_type == "F" and er.last_qty:
                rebate = 0.0
                with contextlib.suppress(ValueError):
                    rebate = float(er.fields.get(20013, "0") or 0)
                self.portfolio.apply_fill(er.side, er.symbol, er.last_qty, er.last_px,
                                          er.commission, rebate)
                logger.info("Fill (FIX): %s %d %s @ %.4f", er.side, er.last_qty,
                            er.symbol, er.last_px)
                try:
                    self._owner.on_fill(er.side, er.symbol, er.last_qty, er.last_px)
                except Exception:
                    logger.exception("on_fill raised — ignored")
            elif er.exec_type == "8" or er.msg_type == "9":
                logger.warning("FIX reject [%s]: %s", er.arena_code, er.text)

    # ── run loop ─────────────────────────────────────────────────────────

    async def _session(self) -> None:
        """One connection round: every selected transport, until one drops."""
        self._session_open = False
        self.market = _WireMarket(self.transport_md == "binary")
        watch: list[asyncio.Task] = []
        tasks: list[asyncio.Task] = []
        try:
            if self.transport == "fix":
                self.fix = self._make_fix()
                await self.fix.connect()
                logger.info("FIX logon accepted (%s:%s as %s)", self.fix.host,
                            self.fix.port, _config.TEAM_ID)
                watch.append(asyncio.ensure_future(self._fix_reader()))
            if self.transport_md == "binary":
                self.md = self._make_md()
                watch.append(asyncio.ensure_future(self.md.run()))
            if self.uses_ws:
                await self.connect()
                watch.append(asyncio.ensure_future(self.listen()))
            tasks.append(asyncio.ensure_future(self.trading_loop()))
            await asyncio.wait(watch, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in watch + tasks:
                t.cancel()
            for t in watch + tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            if self.fix is not None:
                with contextlib.suppress(Exception):
                    await self.fix.close()
            if self.md is not None:
                with contextlib.suppress(Exception):
                    await self.md.close()
            if self._ws is not None:
                with contextlib.suppress(Exception):
                    await self._ws.close()
                self._ws = None

    async def run(self) -> None:
        """Connect every selected transport; reconnect all of them on a drop."""
        while True:
            try:
                await self._session()
                logger.warning("A connection closed — reconnecting in %.0fs", self.retry_delay)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Wire session failed: %s — retrying in %.0fs", exc,
                               self.retry_delay)
            await asyncio.sleep(self.retry_delay)


__all__ = ["run", "WireTraderBot", "TRANSPORTS", "MD_TRANSPORTS"]
