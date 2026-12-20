"""
exchange/combos.py — multi-leg orders (M27 §27.4), flag ``combos_enabled``.

A combo symbol (``CMB_CL1_CL2``, ``CMB_UST2Y_UST10Y``, ``CMB_NVDA_V130_140``)
trades the net price of its legs as ONE order. Inert unless the week turns
``combos_enabled`` on: no combo spec, no combo book, no message, no season
key and no tape record exist otherwise, so every other week is byte-identical.

* **Books.** One ordinary ``shared.orderbook.OrderBook`` per combo on the
  SHIFTED price ``p' = net + price_offset`` (orderbook.py has no zero or
  negative level and is not changed). Clients send and receive net prices;
  the offset never leaves this module (the SecurityDef drops it).
* **Matching** (§27.4):
  1. combo against combo in the combo book, price-time priority, at the
     resting combo's net price;
  2. implied out — IOC and market combos only, ``combos_config.implied_out``
     (default true): the remainder the combo book could not fill walks each
     leg's opposite outright book for |ratio| × qty (the sender's own orders
     excluded, as STP would cancel them); if every leg fills in full and the
     achievable net is within the limit, every leg executes as an engine IOC
     at its resting prices. All the leg orders are matched before any await,
     so nothing interleaves: all or none;
  3. no implied in — a resting combo never legs into the outright books;
  4. a combo-vs-combo fill's leg prices: legs 1..n−1 at their venue marks
     rounded to their ticks, the last leg at the price that makes
     ``Σ ratio × price = net`` exactly (it may be off its tick grid). Those
     leg fills update positions and avg_cost like any fill and carry
     ``TradeExecution.combo_id`` on the owner copies, but are EXCLUDED from
     marks, VWAP, the LULD reference and the public tape: only the combo print
     is public (to protocol ≥ 4), so a combo can never move an outright mark.
     Implied-out legs are real outright trades against resting outright
     orders and go through the venue's ordinary trade path (public prints);
     the combo owner's copies carry the combo_id.
* **Risk.** The pre-trade check takes every leg to its worst case at once
  (shorts gate, team position limits counting resting outright AND combo
  orders, the combined DV01 and vega, the combined margin and cash, borrow,
  encumbrances, firm limits) and rejects ``COMBO_RISK`` naming the leg. Fees
  are charged per leg on notional × ``combos_config.fee_mult`` (maker/taker
  as an outright fill); STP applies in the combo book and to implied legs.
* **Margin credit.** While the flag is on, opposite pct_of_notional futures
  positions in two months of one root get ``SPREAD_CREDIT`` (0.75) of the
  smaller leg's requirement back (exchange/margin.py:portfolio_requirement
  reads ``specs.combos``).

Wire (§IV.5): combo SecurityDef and BookSnapshot, the combo print and the
owner leg copies' combo_id reach ``Handshake.protocol ≥ 4`` only, and a combo
order from a connection below 4 is rejected ``COMBO_LOCKED``.
"""

from __future__ import annotations

import logging
import time
import uuid
from types import SimpleNamespace
from typing import Any

import exchange.config as config
import exchange.instruments as instruments
import plugins.instruments.combo as cmb
import plugins.instruments.options as opt
from plugins.instruments.spec import InstrumentSpec
from plugins.instruments.spec import validate as validate_spec
from shared.messages import (BookSnapshot, ErrorMsg, OrderAck, SecurityDef,
                             SessionEvent, TradeExecution)
from shared.orderbook import OrderBook

logger = logging.getLogger("exchange.server")

FLAG = "combos_enabled"
#: The counterparty id on an implied-out combo print (the outright books).
IMPLIED = "IMPLIED"
_ORDER_TYPES = ("limit", "market", "ioc", "post_only")
_COLOR = "#a78bfa"


class ComboEngine:
    """Combo specs, combo books and the multi-leg order path of one venue."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self._on = False
        self.cfg: dict[str, Any] = dict(cmb.CONFIG_DEFAULTS)
        self.specs: dict[str, InstrumentSpec] = {}
        self.books: dict[str, OrderBook] = {}
        self.legs: dict[str, list[tuple[str, int]]] = {}
        self.offset: dict[str, float] = {}
        # Every combo fill (combo-vs-combo and implied), for the sim report,
        # the dashboard and the tests: {tick, combo, combo_id, net, qty,
        # buyer, seller, aggressor, implied, legs [[sym, price, qty]],
        # marks_before {leg: mark}, marks_after {leg: mark}}.
        self.fills: list[dict[str, Any]] = []
        # Implied-out attempts that found no (or not enough) outright liquidity.
        self.implied_misses = 0
        self.rejects: dict[str, int] = {}
        self.tick_ms: list[float] = []
        self._pending_announce: list[str] = []

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    @property
    def active(self) -> bool:
        """True while the week has combos_enabled and has configured it."""
        return self._on and bool(self.s.scenario.flag(FLAG))

    @property
    def credit_on(self) -> bool:
        """The futures spread margin credit applies (§27.4)."""
        return self.active

    def configure(self, scen: Any) -> list[str]:
        """Apply a week: list its combos (flag on) or drop every combo.
        Returns [] — combos are announced to protocol-4 connections by this
        engine, never through the venue's LISTING path."""
        if not scen.flag(FLAG):
            if self._on or self.books:
                self.clear()
            return []
        self.clear()
        self._on = True
        self.cfg = cmb.config_of(getattr(scen, "combos_config", None) or None)
        try:
            self.s.specs.combos = self
        except AttributeError:
            pass
        for entry in getattr(scen, "combos", None) or []:
            ok, detail = self.list_combo(entry, announce=False)
            if not ok:
                logger.warning("COMBO NOT LISTED  %s", detail)
        return []

    def clear(self) -> None:
        """A week without combos: books dropped, credit off."""
        self._on = False
        self.specs.clear()
        self.books.clear()
        self.legs.clear()
        self.offset.clear()
        self._pending_announce = []
        try:
            if getattr(self.s.specs, "combos", None) is self:
                self.s.specs.combos = None
        except AttributeError:
            pass

    # ------------------------------------------------------------------
    # Listing
    # ------------------------------------------------------------------

    def _resolve(self, d: dict[str, Any]) -> tuple[list[tuple[str, int]], str]:
        """Concrete legs [(symbol, ratio)] and a display name for a
        normalised definition. Raises ValueError naming the problem."""
        s = self.s
        sym = d["symbol"]
        if d.get("kind") == "vertical":
            und = d["underlying"]
            k1, k2 = d["strikes"]
            days = sorted({int(s.specs[x].expiry_day) for x in s.books
                           if s.specs[x].asset_class == "option"
                           and s.specs[x].underlying == und
                           and s.specs[x].expiry_day is not None})
            if d.get("expiry_day") is not None:
                days = [int(d["expiry_day"])]
            for day in days:
                a = opt.option_symbol(und, day, "call", k1)
                b = opt.option_symbol(und, day, "call", k2)
                if a in s.books and b in s.books:
                    return ([(a, 1), (b, -1)],
                            f"{und} {cmb.snap(k1, 1e-6):g}/{cmb.snap(k2, 1e-6):g} "
                            f"call vertical (day {day})")
            raise ValueError(f"{sym}: no listed {und} expiry has both the "
                             f"{k1:g} and {k2:g} calls")
        legs = [(str(a), r) for a, r in d["legs"]]
        for leg, _ in legs:
            if leg not in s.books:
                raise ValueError(f"{sym}: leg {leg} is not listed")
        if legs[0][1] == cmb.DV01_RATIO:
            d0 = instruments.dv01_per_unit(s.specs[legs[0][0]])
            d1 = instruments.dv01_per_unit(s.specs[legs[1][0]])
            if not d0 or not d1:
                raise ValueError(f"{sym}: a DV01-neutral combo needs legs with DV01")
            k = max(1, int(round(abs(d1 / d0))))
            legs[0] = (legs[0][0], k)
            name = f"{legs[0][0]} / {legs[1][0]} curve ({k}:1, DV01-neutral)"
        else:
            legs = [(a, int(r)) for a, r in legs]
            name = " / ".join(f"{r:+d} {a}" for a, r in legs)
        return legs, name

    def list_combo(self, entry: Any, announce: bool = True) -> tuple[bool, str]:
        """List one combo (a scenario entry or the teacher's list_combo
        params). Returns (ok, detail)."""
        if not self.active and not self._on:
            return False, "combos are not enabled this week (combos_enabled)"
        try:
            d = cmb.normalise_entry(entry, "list_combo")
            sym = d["symbol"]
            if sym in self.specs:
                return False, f"{sym} is already listed"
            legs, name = self._resolve(d)
            leg_specs = [self.s.specs[a] for a, _ in legs]
            cls = {instruments.CLASS_ALIASES.get(x.asset_class, x.asset_class)
                   for x in leg_specs}
            mults = {float(x.multiplier) for x in leg_specs}
            ccys = {x.currency for x in leg_specs}
            if len(cls) != 1 or len(mults) != 1 or len(ccys) != 1:
                raise ValueError(f"{sym}: all legs must share class, multiplier "
                                 f"and currency (got {sorted(cls)}, {sorted(mults)})")
            leg_cls = next(iter(cls))
            off_d, tick_d = cmb.CLASS_DEFAULTS.get(leg_cls, (100.0, 0.01))
            offset = float(d.get("price_offset") or off_d)
            tick = float(d.get("tick") or tick_d)
            spec = InstrumentSpec(
                symbol=sym, name=str(d.get("name") or name), asset_class="combo",
                currency=next(iter(ccys)), multiplier=next(iter(mults)),
                tick_size=tick, settlement="cash_t0", margin_model="none",
                params={"legs": [{"symbol": a, "ratio": int(r)} for a, r in legs],
                        "price_offset": offset, "tick": tick, "leg_class": leg_cls,
                        "gate": FLAG})
            validate_spec(spec)
        except ValueError as exc:
            return False, str(exc)
        self.specs[sym] = spec
        self.legs[sym] = legs
        self.offset[sym] = offset
        self.books[sym] = OrderBook(sym, fee_rate=config.FEE_RATE, tick_size=tick,
                                    stp_key=self.s._stp_key)
        self._pending_announce.append(sym)
        logger.info("COMBO LISTED  %s  %s  (offset %.2f, tick %g)", sym,
                    spec.name, offset, tick)
        if announce:
            self.s._spawn(self.announce())
        return True, f"{sym} listed: {spec.name}"

    def net_mark(self, sym: str) -> float:
        """Σ ratio × leg venue mark."""
        return cmb.net_price(self.legs[sym], self.s.ref_prices)

    def security_def(self, sym: str) -> SecurityDef:
        """The combo's SecurityDef — its terms WITHOUT the price offset."""
        spec = self.specs[sym]
        d = spec.to_dict()
        d["params"] = {k: v for k, v in d["params"].items()
                       if k not in ("price_offset", "gate")}
        return SecurityDef(id=sym, name=spec.name, asset_type="combo",
                           base_price=round(self.net_mark(sym), 6), color=_COLOR,
                           instrument=d)

    def _targets(self) -> list[tuple[str, Any]]:
        s = self.s
        return [(tid, ws) for tid, ws in list(s.clients.items())
                if s.protocol.get(tid, 1) >= 4 and tid not in s._order_entry_only]

    async def _send4(self, message: Any, skip: set[str] | None = None) -> None:
        for tid, ws in self._targets():
            if skip and tid in skip:
                continue
            await self.s._send(ws, message)

    async def announce(self) -> None:
        """SecurityDef + a LISTING event + the first snapshot of each newly
        listed combo, to protocol-4 connections only."""
        pending, self._pending_announce = self._pending_announce, []
        pending = [x for x in pending if x in self.specs]
        if not pending:
            return
        self.s._record_aux(type="combo_listing", symbols=pending,
                           legs={x: [[a, r] for a, r in self.legs[x]] for x in pending})
        for sym in pending:
            await self._send4(self.security_def(sym))
        await self._send4(SessionEvent(
            event="LISTING", message=f"Combos listed: {', '.join(pending)}",
            data={"symbols": pending, "source": "combos", "tick": self.s.tick,
                  "instruments": {x: self.security_def(x).instrument for x in pending}}))
        for sym in pending:
            await self._send4(self.snapshot(sym))

    async def on_connect(self, ws: Any) -> None:
        """A protocol-4 connection joined: every combo's terms and book."""
        for sym in self.specs:
            await self.s._send(ws, self.security_def(sym))
            await self.s._send(ws, self.snapshot(sym))

    # ------------------------------------------------------------------
    # Market data
    # ------------------------------------------------------------------

    def _touch(self, sym: str, side: str) -> float | None:
        book = self.s.books.get(sym)
        if book is None:
            return None
        return book.best_ask() if side == "buy" else book.best_bid()

    def implied_touch(self, sym: str) -> tuple[float | None, float | None]:
        """(implied bid, implied ask) of one combo from the outright touches."""
        out = []
        for combo_side in ("sell", "buy"):
            total = 0.0
            for leg, r in self.legs[sym]:
                px = self._touch(leg, cmb.leg_side(combo_side, r))
                if px is None:
                    total = None
                    break
                total += r * px
            out.append(None if total is None else round(total, 8))
        return out[0], out[1]

    def snapshot(self, sym: str) -> BookSnapshot:
        """The combo book in NET prices (protocol 4 only)."""
        off = self.offset[sym]
        snap = self.books[sym].get_snapshot()
        bids = [[cmb.from_book(p, off), q] for p, q in snap["bids"]]
        asks = [[cmb.from_book(p, off), q] for p, q in snap["asks"]]
        mark = round(self.net_mark(sym), 8)
        mid = (bids[0][0] + asks[0][0]) / 2 if bids and asks else mark
        spread = (asks[0][0] - bids[0][0]) if bids and asks else 0.0
        im: dict[str, float] = {"net_mark": mark}
        ib, ia = self.implied_touch(sym)
        if ib is not None:
            im["implied_bid"] = ib
        if ia is not None:
            im["implied_ask"] = ia
        return BookSnapshot(symbol=sym, bids=bids, asks=asks,
                            mid_price=round(mid, 8), spread=round(spread, 8),
                            ref_price=mark, asset_type="combo",
                            microprice=round(mid, 8), instrument_mark=im)

    async def publish(self, sym: str | None = None) -> None:
        """Combo snapshots to protocol-4 connections."""
        if not self._targets():
            return
        for x in ([sym] if sym else list(self.books)):
            if x in self.books:
                await self._send4(self.snapshot(x))

    def view(self, sym: str) -> dict[str, Any]:
        """{legs, net_mark, implied_out} — what MarketData.combo() returns."""
        ib, ia = self.implied_touch(sym)
        return {"legs": [[a, r] for a, r in self.legs[sym]],
                "net_mark": round(self.net_mark(sym), 8),
                "implied_out": {"bid": ib, "ask": ia}}

    # ------------------------------------------------------------------
    # The tick
    # ------------------------------------------------------------------

    async def on_tick(self) -> None:
        """Announce new listings, drop combos whose leg has gone (expiry,
        delisting), publish the books. Never raises."""
        t0 = time.perf_counter()
        try:
            if self._pending_announce:
                await self.announce()
            gone = [x for x, legs in self.legs.items()
                    if any(a not in self.s.books for a, _ in legs)]
            for sym in gone:
                await self._delist(sym, "a leg is no longer listed")
            await self.publish()
        except Exception:
            logger.exception("combo tick failed — combos continue")
        self.tick_ms.append((time.perf_counter() - t0) * 1000.0)

    async def _delist(self, sym: str, why: str) -> None:
        book = self.books.pop(sym, None)
        owners = {o.team_id for o in getattr(book, "_orders", {}).values()} if book else set()
        self.specs.pop(sym, None)
        self.legs.pop(sym, None)
        self.offset.pop(sym, None)
        logger.info("COMBO DELISTED  %s (%s)", sym, why)
        await self._send4(SessionEvent(
            event="COMBO_DELISTED", message=f"{sym} delisted — {why}",
            data={"symbol": sym, "reason": why, "cancelled_owners": sorted(owners)}))

    def cancel_team(self, team_id: str) -> int:
        """Pull a team's resting combo orders (disconnect, liquidation)."""
        return sum(b.cancel_team_orders(team_id) for b in self.books.values())

    def on_close(self) -> None:
        """Combo orders are day orders: the books empty at the close."""
        for sym, book in list(self.books.items()):
            self.books[sym] = OrderBook(sym, fee_rate=config.FEE_RATE,
                                        tick_size=book.tick_size,
                                        stp_key=self.s._stp_key)

    # ------------------------------------------------------------------
    # The order path
    # ------------------------------------------------------------------

    async def _rej(self, ws: Any, team_id: str, code: str, text: str) -> None:
        self.rejects[code] = self.rejects.get(code, 0) + 1
        await self.s._reject(ws, team_id, ErrorMsg(code=code, message=text))

    async def handle_cancel(self, ws: Any, msg: Any, team_id: str) -> None:
        """CancelOrder on a combo symbol (one quota unit, like any cancel)."""
        s = self.s
        if msg.team_id != team_id:
            await s._send(ws, ErrorMsg(code="TEAM_MISMATCH", message=(
                "team_id does not match your authenticated identity")))
            return
        if not s._take_quota(team_id):
            await s._send(ws, ErrorMsg(code="RATE_LIMITED", message=(
                f"Message quota exceeded — you may send "
                f"{s.quota_for(team_id):.0f} order/cancel messages per tick")))
            return
        cancelled = self.books[msg.symbol].cancel_order(msg.order_id, team_id)
        if cancelled is None:
            await s._send(ws, ErrorMsg(code="ORDER_NOT_FOUND", message=(
                f"Order {msg.order_id!r} not found or not owned by {team_id}")))
            return
        s._record_aux(type="order_cancel", team_id=team_id,
                      order_id=cancelled.order_id, symbol=cancelled.symbol, fee=0.0)
        await self.publish(msg.symbol)

    async def handle_place(self, ws: Any, msg: Any, team_id: str) -> None:
        """A PlaceOrder on a combo symbol (prices are NET prices)."""
        s = self.s
        sym = msg.symbol
        if not s.session_open or s.auction_phase is not None:
            await self._rej(ws, team_id, "SESSION_CLOSED",
                            "Combos trade in the continuous session only")
            return
        if msg.team_id != team_id:
            await self._rej(ws, team_id, "TEAM_MISMATCH",
                            "team_id in message does not match your authenticated identity")
            return
        if not self.active:
            await self._rej(ws, team_id, "COMBO_LOCKED",
                            f"{sym}: combos are not enabled this week")
            return
        if int(s.protocol.get(team_id, 1)) < 4:
            await self._rej(ws, team_id, "COMBO_LOCKED", (
                f"{sym}: combo orders need wire protocol 4 (Handshake.protocol=4) "
                f"— a combo's net price can be negative"))
            return
        if msg.order_type not in _ORDER_TYPES:
            await self._rej(ws, team_id, "COMBO_LOCKED", (
                f"{sym}: combos take limit, market, ioc and post_only orders "
                f"(not {msg.order_type})"))
            return
        if not (1 <= msg.quantity <= config.MAX_ORDER_SIZE):
            await self._rej(ws, team_id, "INVALID_QUANTITY",
                            f"Quantity must be 1 – {config.MAX_ORDER_SIZE}")
            return
        p = s.portfolios.get(team_id)
        if p is None:
            await self._rej(ws, team_id, "NO_PORTFOLIO", "Portfolio not found")
            return
        if p.role == "observer":
            await self._rej(ws, team_id, "FORBIDDEN", "Observers cannot place orders")
            return
        if p.liquidated:
            await self._rej(ws, team_id, "LIQUIDATED",
                            "Your account was liquidated — no further trading this session")
            return
        for leg, _ in self.legs[sym]:
            why = self._leg_closed(leg)
            if why:
                await self._rej(ws, team_id, "COMBO_LOCKED", f"{sym}: leg {leg} {why}")
                return
        off = self.offset[sym]
        limit = None if msg.order_type == "market" else float(msg.price)
        if limit is not None and (cmb.to_book(limit, off)
                                  < self.specs[sym].tick_size - 1e-12):
            # (The offset itself never leaves the venue — §27.4.)
            await self._rej(ws, team_id, "PRICE_BAND", (
                f"{sym} net price {limit:g} is outside the combo's price range"))
            return
        if not s._take_quota(team_id):
            await self._rej(ws, team_id, "RATE_LIMITED", (
                f"Message quota exceeded — you may send {s.quota_for(team_id):.0f} "
                f"order/cancel messages per tick (a combo order counts as one)"))
            return
        err = self.risk_error(team_id, p, sym, msg.side, int(msg.quantity))
        if err is not None:
            await self._rej(ws, team_id, "COMBO_RISK", err)
            return

        book = self.books[sym]
        s.part_stats[team_id]["msgs"] += 1
        order, trades = book.place_order(
            team_id=team_id, side=msg.side,
            price=cmb.to_book(limit, off) if limit is not None else 0.0,
            quantity=int(msg.quantity), order_type=msg.order_type)
        if order.rejected:
            await s._send(ws, ErrorMsg(code="POST_ONLY_CROSS", message=(
                f"Post-only {msg.side} {sym} at {limit:g} would cross the combo "
                f"book — rejected")))
            return
        for c in book.stp_cancels:
            owner_ws = s.clients.get(c.team_id)
            if owner_ws:
                await s._send(owner_ws, ErrorMsg(
                    code="STP_CANCEL", order_id=c.order_id, message=(
                        f"Your resting {c.side} {c.remaining} {sym} @ "
                        f"{cmb.from_book(c.price, off):g} was cancelled by self-trade "
                        f"prevention (your own order crossed it)")))
        await s._send(ws, OrderAck(
            order_id=order.order_id, team_id=team_id, symbol=sym, side=msg.side,
            price=cmb.from_book(order.price, off) if limit is not None else 0.0,
            quantity=order.quantity))
        for trade in trades:
            await self._settle(sym, trade)
        if (order.remaining > 0 and msg.order_type in ("ioc", "market")
                and self.cfg.get("implied_out", True)):
            await self._implied_out(team_id, sym, msg.side, order.remaining,
                                    limit, order.order_id, msg.order_type)
        await self.publish(sym)

    def _leg_closed(self, leg: str) -> str:
        """Why a leg cannot trade now ('' when it can)."""
        s = self.s
        if leg not in s.books:
            return "is not listed"
        if s.circuit_breaker.is_halted(leg):
            return "is halted"
        ok, code = instruments.tradeable_now(s.specs[leg], s.scenario)
        if not ok:
            return f"is not tradeable this week ({code})"
        if s.regions.active:
            if s.regions.gate(s.specs[leg], leg, "limit") is not None:
                return "is in a closed region"
        return ""

    # ------------------------------------------------------------------
    # Risk (§27.4 rule 5)
    # ------------------------------------------------------------------

    def _combo_exposure(self, tkey: str, leg: str, key_fn: Any) -> tuple[int, int]:
        """(leg units bought, leg units sold) if every resting combo order of
        the team filled."""
        buys = sells = 0
        for sym, legs in self.legs.items():
            for a, r in legs:
                if a != leg:
                    continue
                book = self.books[sym]
                ob = book.open_quantity(tkey, "buy", key_fn)
                os_ = book.open_quantity(tkey, "sell", key_fn)
                for q, side in ((ob, "buy"), (os_, "sell")):
                    if not q:
                        continue
                    if cmb.leg_side(side, r) == "buy":
                        buys += abs(r) * q
                    else:
                        sells += abs(r) * q
        return buys, sells

    def risk_error(self, team_id: str, p: Any, sym: str, side: str,
                   qty: int) -> str | None:
        """The COMBO_RISK text for this combo order, or None. Every leg at
        its worst case, together."""
        from exchange import margin, rates
        s = self.s
        orders = cmb.leg_orders(self.legs[sym], side, qty)
        marks = s.ref_prices
        tkey = config.team_of(team_id) or team_id
        key_fn = lambda t: config.team_of(t) or t          # noqa: E731
        for leg, lside, lq in orders:
            spec = s.specs[leg]
            cur = p.positions.get(leg, 0)
            worst = cur + lq if lside == "buy" else cur - lq
            if lside == "sell" and worst < 0 and not s.scenario.flag("shorts_allowed"):
                return f"leg {leg}: short selling is not unlocked this week"
            limit = s.position_limit_for(team_id, spec)
            if limit > 0:
                team_pos = sum(q.positions.get(leg, 0) for tid, q in s.portfolios.items()
                               if (config.team_of(tid) or tid) == tkey)
                book = s.books.get(leg)
                ob = book.open_quantity(tkey, "buy", key_fn) if book else 0
                os_ = book.open_quantity(tkey, "sell", key_fn) if book else 0
                cb, cs = self._combo_exposure(tkey, leg, key_fn)
                worst_team = (team_pos + ob + cb + lq if lside == "buy"
                              else team_pos - os_ - cs - lq)
                if abs(worst_team) > limit and abs(worst_team) > abs(team_pos):
                    return (f"leg {leg}: your team's exposure would reach "
                            f"{worst_team:+d} counting resting outright and combo "
                            f"orders (limit ±{limit:g})")
            if lside == "sell" and s.encumbrances:
                enc = s.encumbrances.sell_error(team_id, leg, worst, s.tick)
                if enc is not None:
                    return f"leg {leg}: {enc[1]}"
            if lside == "sell" and instruments.is_inventory(spec):
                new_short = max(0, lq - max(cur, 0))
                cap = config.SHORT_LOCATE_CAP
                if new_short and cap > 0:
                    cap += config.config_for_team(team_id, "locate_extra")
                    out = sum(max(0, -q.positions.get(leg, 0)) for q in s.portfolios.values())
                    if out + new_short > cap:
                        return (f"leg {leg}: no borrow ({out} of {cap} already short "
                                f"across the market)")
            if s.firms.active:
                ferr = s.firms.check_order(team_id, spec,
                                           s.firms.worst_delta(spec, leg, cur, worst))
                if ferr is not None:
                    return f"leg {leg}: {ferr.message}"
        # DV01, combined (a DV01-neutral spread is checked on its net).
        dlimit = s.scenario.position_limit_of("dv01")
        if dlimit and (rates.enabled(s) or s.scenario.flag("swaps_enabled")):
            per = [(leg, instruments.dv01_base(s.specs[leg]) * lq
                    * (1 if lside == "buy" else -1)) for leg, lside, lq in orders]
            signed = sum(d for _, d in per)
            if signed:
                _, up, down = rates.team_dv01_range(s, tkey)
                before, after = (up, up + signed) if signed > 0 else (down, down + signed)
                if abs(after) > dlimit and abs(after) > abs(before):
                    leg = max(per, key=lambda x: x[1] * (1 if signed > 0 else -1))[0]
                    return (f"leg {leg}: your team's DV01 would reach ${after:+,.2f}/bp "
                            f"(limit ±${float(dlimit):,.0f}/bp)")
        # Vega, combined over the option legs.
        extra = {leg: (lq if lside == "buy" else -lq) for leg, lside, lq in orders
                 if s.specs[leg].asset_class == "option"}
        vlimit = s.scenario.position_limit_of("vega")
        if extra and vlimit and s.options.active:
            after = s.options.team_vega(p, extra)
            if after > float(vlimit) and after > s.options.team_vega(p):
                leg = max(extra, key=lambda x: abs(extra[x]))
                return (f"leg {leg}: your net vega would reach ${after:,.0f} per vol "
                        f"point (limit ${float(vlimit):,.0f})")
        # Margin and cash, combined.
        fake = SimpleNamespace(**{k: v for k, v in vars(p).items()
                                  if k not in ("positions", "margin_cache")})
        fake.positions = dict(p.positions)
        fake.margin_cache = {}
        outlay = 0.0
        fees = 0.0
        cost_by_leg: dict[str, float] = {}
        taker = (config.config_for_team(team_id, "taker_fee")
                 if config.MAKER_TAKER_ENABLED else config.FEE_RATE / 2)
        for leg, lside, lq in orders:
            spec = s.specs[leg]
            px = float(marks.get(leg) or 0.0)
            fake.positions[leg] = fake.positions.get(leg, 0) + (lq if lside == "buy" else -lq)
            fees += px * lq * taker * float(self.cfg.get("fee_mult", 1.0))
            if not spec.is_margin_settled and spec.asset_class not in ("fx", "repo"):
                cash = instruments.fill_cash(spec, px, lq)
                outlay += cash if lside == "buy" else -cash
                if lside == "buy":
                    cost_by_leg[leg] = cash
            else:
                cost_by_leg[leg] = margin.additional_requirement(
                    spec, p.positions.get(leg, 0), fake.positions[leg], px)
        try:
            before = p.margin_used(s.specs, marks)
            after = margin.portfolio_requirement(fake, s.specs, marks)
        except Exception:
            logger.exception("combo margin check failed for %s", sym)
            before = after = 0.0
        need = max(0.0, after - before) + outlay + fees
        if need > 0:
            free = p.free_cash(s.specs, marks)
            if free < need:
                leg = max(cost_by_leg, key=cost_by_leg.get) if cost_by_leg else orders[0][0]
                return (f"leg {leg}: the combo needs ${need:,.2f} (margin "
                        f"${max(0.0, after - before):,.2f}, net cash ${outlay:,.2f}, "
                        f"fees ${fees:,.2f}); you have ${free:,.2f} free")
        return None

    # ------------------------------------------------------------------
    # Fills
    # ------------------------------------------------------------------

    @staticmethod
    def _fees(buyer: str, seller: str, aggressor: str,
              fee_notional: float) -> tuple[float, float, float, float, float, float]:
        """(buyer fee, buyer rebate, seller fee, seller rebate, taker fee,
        rebate) for one leg — exchange/server.py:_process_trade's schedule
        (maker/taker with the rebate cap and no same-team rebate, or the
        legacy flat split)."""
        if config.MAKER_TAKER_ENABLED:
            taker_id = buyer if aggressor == "buy" else seller
            maker_id = seller if aggressor == "buy" else buyer
            taker_fee = round(fee_notional * config.config_for_team(taker_id, "taker_fee"), 8)
            rebate = round(fee_notional * config.config_for_team(maker_id, "maker_rebate"), 8)
            max_rebate = max(0.0, taker_fee - fee_notional * config.VENUE_NET_MIN_BPS / 10_000.0)
            rebate = min(rebate, max_rebate)
            if config.team_of(maker_id) is not None \
                    and config.team_of(maker_id) == config.team_of(taker_id):
                rebate = 0.0
            if aggressor == "buy":
                return taker_fee, 0.0, 0.0, rebate, taker_fee, rebate
            return 0.0, rebate, taker_fee, 0.0, taker_fee, rebate
        fee = round(config.FEE_RATE * fee_notional, 8)
        return fee / 2, 0.0, fee / 2, 0.0, fee, 0.0

    async def _settle(self, sym: str, trade: Any) -> None:
        """A combo-vs-combo fill: leg prices by §27.4 rule 4, leg fills booked
        privately, the combo print public to protocol 4."""
        s = self.s
        legs = self.legs[sym]
        net = cmb.from_book(trade.price, self.offset[sym])
        marks_before = {a: s.ref_prices.get(a) for a, _ in legs}
        prices = cmb.leg_prices(legs, net, s.ref_prices,
                                {a: s.specs[a].tick_size for a, _ in legs})
        combo_id = trade.trade_id
        mult = float(self.cfg.get("fee_mult", 1.0))
        total_fee = total_rebate = 0.0
        copies: list[tuple[str, TradeExecution]] = []
        rows = []
        for i, (leg, r) in enumerate(legs):
            spec = s.specs[leg]
            q = abs(r) * int(trade.quantity)
            px = prices[leg]
            if r > 0:
                lb, ls = trade.buyer_id, trade.seller_id
            else:
                lb, ls = trade.seller_id, trade.buyer_id
            aggr = cmb.leg_side(trade.aggressor, r)
            bf, br, sf, sr, tf, rb = self._fees(lb, ls, aggr, px * q * mult)
            buyer, seller = s.portfolios.get(lb), s.portfolios.get(ls)
            if buyer:
                instruments.apply_fill(buyer, spec, "buy", px, q, bf, br)
            if seller:
                instruments.apply_fill(seller, spec, "sell", px, q, sf, sr)
            if s.firms.active:
                if buyer:
                    s.firms.on_fill(lb, spec, q, px)
                if seller:
                    s.firms.on_fill(ls, spec, -q, px)
            s.exchange_revenue += tf - rb
            total_fee += tf
            total_rebate += rb
            m_id = ls if aggr == "buy" else lb
            t_id = lb if aggr == "buy" else ls
            msg = TradeExecution(trade_id=f"{combo_id}:{i}", symbol=leg, price=px,
                                 quantity=q, buyer_id=lb, seller_id=ls, aggressor=aggr,
                                 fee=tf, maker_rebate=rb, maker_id=m_id, taker_id=t_id,
                                 combo_id=combo_id)
            oid_b = trade.buy_order_id if lb == trade.buyer_id else trade.sell_order_id
            oid_s = trade.sell_order_id if ls == trade.seller_id else trade.buy_order_id
            copies.append((lb, msg.model_copy(update={"order_id": oid_b})))
            copies.append((ls, msg.model_copy(update={"order_id": oid_s})))
            rows.append([leg, px, q if r > 0 else -q])
        m_id = trade.seller_id if trade.aggressor == "buy" else trade.buyer_id
        t_id = trade.buyer_id if trade.aggressor == "buy" else trade.seller_id
        await self._finish(sym, combo_id, net, int(trade.quantity), trade.buyer_id,
                           trade.seller_id, trade.aggressor, total_fee, total_rebate,
                           m_id, t_id, rows, marks_before, copies, implied=False)

    async def _finish(self, sym: str, combo_id: str, net: float, qty: int,
                      buyer_id: str, seller_id: str, aggressor: str, fee: float,
                      rebate: float, maker_id: str, taker_id: str, rows: list,
                      marks_before: dict, copies: list, implied: bool,
                      otype: str = "") -> None:
        s = self.s
        for tid, msg in copies:
            ws = s.clients.get(tid)
            if ws:
                await s._send(ws, msg)
        print_msg = TradeExecution(trade_id=combo_id, symbol=sym, price=round(net, 8),
                                   quantity=qty, buyer_id=buyer_id, seller_id=seller_id,
                                   aggressor=aggressor, fee=round(fee, 8),
                                   maker_rebate=round(rebate, 8), maker_id=maker_id,
                                   taker_id=taker_id)
        await self._send4(print_msg, skip={buyer_id, seller_id})
        for tid in {buyer_id, seller_id}:
            ws = s.clients.get(tid)
            if ws and tid in s.portfolios:
                await s._send(ws, s.portfolios[tid].to_message(s.ref_prices, s.specs))
        entry = {"tick": int(s.tick), "combo": sym, "combo_id": combo_id,
                 "net": round(net, 8), "qty": qty, "buyer": buyer_id,
                 "seller": seller_id, "aggressor": aggressor, "implied": implied,
                 "order_type": otype,
                 "legs": rows, "marks_before": marks_before,
                 "marks_after": {a: s.ref_prices.get(a) for a in marks_before}}
        self.fills.append(entry)
        s._record_aux(type="combo_trade", combo=sym, combo_id=combo_id,
                      net=round(net, 8), quantity=qty, buyer_id=buyer_id,
                      seller_id=seller_id, aggressor=aggressor, implied=implied,
                      legs=rows)
        logger.info("COMBO %-18s %4d @ %+9.4f  buyer=%-16s seller=%-16s%s",
                    sym, qty, net, buyer_id, seller_id, "  (implied)" if implied else "")

    def _levels(self, leg: str, side: str, team_id: str) -> list[list[float]]:
        """The opposite-side levels a `side` order on `leg` would sweep,
        best first, the sender's own orders (STP scope) left out."""
        book = self.s.books[leg]
        key = self.s._stp_key(team_id)
        want = "sell" if side == "buy" else "buy"
        agg: dict[float, int] = {}
        for o in book._orders.values():
            if o.side == want and self.s._stp_key(o.team_id) != key and o.remaining > 0:
                agg[o.price] = agg.get(o.price, 0) + o.remaining
        return [[p, q] for p, q in sorted(agg.items(), reverse=(want == "buy"))]

    async def _implied_out(self, team_id: str, sym: str, side: str, qty: int,
                           limit: float | None, order_id: str,
                           otype: str = "ioc") -> bool:
        """§27.4 rule 2: execute every leg against the outright books, all or
        none, if the achievable net is within the limit."""
        s = self.s
        legs = self.legs[sym]
        books = {}
        for leg, r in legs:
            lside = cmb.leg_side(side, r)
            lv = self._levels(leg, lside, team_id)
            books[leg] = {"asks": lv} if lside == "buy" else {"bids": lv}
        res = cmb.implied_net(legs, side, qty, books)
        if res is None or not cmb.within_limit(side, res["net"], limit):
            self.implied_misses += 1
            return False
        combo_id = f"cmb-{uuid.uuid4()}"
        marks_before = {a: s.ref_prices.get(a) for a, _ in legs}
        # Phase 1 — match every leg before any await: nothing interleaves.
        executed = []
        for leg, lside, lq, _vwap, worst in res["legs"]:
            book = s.books[leg]
            o, trades = book.place_order(team_id=team_id, side=lside, price=worst,
                                         quantity=lq, order_type="ioc")
            executed.append((leg, lside, lq, list(book.stp_cancels), trades))
        # Phase 2 — the ordinary trade path (public outright prints).
        s._combo_ctx = (team_id, combo_id, order_id)
        rows = []
        try:
            for leg, lside, lq, stp, trades in executed:
                for c in stp:
                    owner_ws = s.clients.get(c.team_id)
                    if owner_ws:
                        await s._send(owner_ws, ErrorMsg(
                            code="STP_CANCEL", order_id=c.order_id, message=(
                                f"Your resting {c.side} {c.remaining} {c.symbol} @ "
                                f"{c.price} was cancelled by self-trade prevention "
                                f"(your own combo order crossed it)")))
                filled = sum(t.quantity for t in trades)
                cost = sum(t.price * t.quantity for t in trades)
                for t in trades:
                    await s._process_trade(t)
                rows.append([leg, round(cost / filled, 8) if filled else 0.0,
                             filled if lside == "buy" else -filled])
        finally:
            s._combo_ctx = None
        for leg, _ls, _lq, _stp, trades in executed:
            if trades:
                await s._check_stop_triggers(leg, trades[-1].price)
        net = res["net"]          # Σ ratio × leg VWAP (the executed prices)
        buyer, seller = (team_id, IMPLIED) if side == "buy" else (IMPLIED, team_id)
        await self._finish(sym, combo_id, net, int(qty), buyer, seller, side, 0.0,
                           0.0, IMPLIED, team_id, rows, marks_before, [],
                           implied=True, otype=otype)
        return True

    def owner_updates(self, trade: Any, upd_b: dict, upd_s: dict) -> tuple[dict, dict]:
        """_process_trade's owner-copy updates for an implied-out leg fill:
        the combo owner's copy carries the combo_id and its combo order id."""
        ctx = self.s._combo_ctx
        if ctx is None:
            return upd_b, upd_s
        team, combo_id, order_id = ctx
        if trade.buyer_id == team:
            upd_b = dict(upd_b, combo_id=combo_id, order_id=order_id)
        if trade.seller_id == team:
            upd_s = dict(upd_s, combo_id=combo_id, order_id=order_id)
        return upd_b, upd_s

    # ------------------------------------------------------------------
    # Teacher verb, readiness inputs
    # ------------------------------------------------------------------

    async def teacher_list(self, params: dict[str, Any]) -> tuple[bool, str]:
        """TeacherCommand list_combo {symbol[, legs, price_offset, tick,
        expiry_day]}: list one combo now (combos_enabled weeks only)."""
        if not self.active:
            return False, "combos are not enabled this week (combos_enabled)"
        entry: Any = dict(params or {})
        if set(entry) == {"symbol"}:
            entry = entry["symbol"]
        ok, detail = self.list_combo(entry, announce=False)
        if ok:
            await self.announce()
        return ok, detail

    def stats(self) -> dict[str, Any]:
        """Counts for the dashboard and the sim report."""
        return {"combos": sorted(self.specs), "fills": len(self.fills),
                "implied_fills": sum(1 for f in self.fills if f["implied"]),
                "implied_misses": self.implied_misses,
                "rejects": dict(self.rejects)}
