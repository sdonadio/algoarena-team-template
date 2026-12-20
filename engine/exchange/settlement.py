"""
exchange/settlement.py — post-trade settlement: variation margin and expiry.

One SettlementEngine per ExchangeServer, run once per tick while the session
is open (ExchangeServer.advance_tick), before the carry/maintenance check so
a losing future can actually trigger it.

* Variation margin — every margin-settled spec (spec.is_margin_settled) is
  marked to its venue mark and settled in cash every
  `spec.params["settle_every_ticks"]` ticks; a spec that omits it uses
  config.FUTURES_SETTLE_TICKS, read live. This is the pre-M8
  ExchangeServer._settle_futures, iterating specs instead of config.FUTURES.
* Expiry — a spec with `expiry_day` is cash-settled and delisted once the day
  clock reaches it. The day clock arrives in M10; until then
  ExchangeServer.day_index() is 0, so a day-dated contract cannot expire by
  day inside a block.
* The M9 tick bridge — a spec may ALSO carry `params["expiry_tick"]`, a
  SESSION-relative tick (ticks since the session opened). It expires when
  either clock reaches it: `session_tick >= expiry_tick` or
  `day_index() >= expiry_day`. Commodity scenario shorthands derive
  expiry_tick = expiry_day × TICKS_PER_DAY
  (plugins/instruments/commodities.py), so an expiry inside a block settles
  every open position now; M10's day clock makes the tick redundant.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import exchange.config as config
import exchange.fx_settlement as fx_settlement
import exchange.instruments as instruments
from shared.messages import SessionEvent

if TYPE_CHECKING:
    from plugins.instruments.spec import InstrumentSpec

logger = logging.getLogger("exchange.server")


def _vol_products(server: Any) -> Any:
    """The venue's VolProductsEngine while vol_products_enabled is on (M23)."""
    vp = getattr(server, "vol_products", None)
    return vp if vp is not None and vp.active else None


def settle_every_ticks(spec: "InstrumentSpec") -> int:
    """The spec's variation-margin cadence in ticks (>= 1)."""
    return max(1, int(spec.params.get("settle_every_ticks",
                                       config.FUTURES_SETTLE_TICKS)))


class SettlementEngine:
    """Variation margin and expiry for one venue."""

    def __init__(self, server: Any) -> None:
        self.s = server
        # (symbol, expiry) pairs whose ROLL notice went out. Keyed on the
        # expiry too, so the contract that rolls INTO a symbol gets its own.
        self._noticed: set[tuple[str, Any]] = set()
        # Day-change listeners (M10 §10.1): async fn(server, day), called by
        # on_day in registration order — coupons and maturities (M10),
        # factor updates (M13), T+2 settlement. A listener that raises is
        # logged and skipped; it never stops the others or the tick.
        self.day_hooks: list[Any] = []

    async def on_day(self, day: int) -> None:
        """A new day on the venue's day clock (exchange/day_clock.py)."""
        for hook in list(self.day_hooks):
            try:
                await hook(self.s, day)
            except Exception:
                logger.exception("day hook %r raised on day %d — skipped",
                                 getattr(hook, "__name__", hook), day)

    async def on_tick(self) -> None:
        """Run every settlement that falls due on the server's current tick."""
        await self._variation_margin()
        await self._roll_notices()
        await self._expiries()
        # M11: FX spot legs falling due (T+2), exchange/fx_settlement.py.
        await fx_settlement.on_tick(self.s)

    # ------------------------------------------------------------------
    # Variation margin
    # ------------------------------------------------------------------

    def _margin_settled(self) -> list[tuple[str, "InstrumentSpec"]]:
        """Every listed symbol that settles by variation margin, book order."""
        specs = self.s.specs
        return [(sym, specs[sym]) for sym in self.s.books
                if specs[sym].is_margin_settled]

    async def _variation_margin(self, force: bool = False) -> None:
        """Mark every due futures position to the index and settle in cash.

        This is the variation-margin call: whatever the position has gained or
        lost since the last mark becomes real money, and the entry price resets
        to the mark. A team that is wrong on the index pays for it here rather
        than at some distant expiry. `force` settles every margin-settled
        symbol now, whatever its cadence.
        """
        s = self.s
        due = [(sym, spec) for sym, spec in self._margin_settled()
               if force or s.tick % settle_every_ticks(spec) == 0]
        if not due:
            return
        settled: dict[str, float] = {}
        vp = _vol_products(s)
        for sym, spec in due:
            mark = s.ref_prices.get(sym)
            if not mark:
                continue
            if vp is not None and spec.asset_class == "varswap":
                # M23: the exact ledger pays V − paid and resets avg to the
                # mark, so settle_variation below pays nothing more.
                for tid, amt in vp.settle_symbol(sym).items():
                    settled[tid] = settled.get(tid, 0.0) + amt
                mark = s.ref_prices.get(sym) or mark
            for p in list(s.portfolios.values()):
                if p.role == "observer" or not p.positions.get(sym):
                    continue
                variation = p.settle_variation(spec, mark)
                if variation:
                    settled[p.team_id] = settled.get(p.team_id, 0.0) + variation
                ws = s.clients.get(p.team_id)
                if ws:
                    await s._send(ws, p.to_message(s.ref_prices, s.specs))

        if settled:
            logger.info("FUTURES MARK  %s",
                        "  ".join(f"{t}={v:+.2f}" for t, v in settled.items()))
            await s._broadcast(SessionEvent(
                event="FUTURES_SETTLEMENT",
                message=("Index futures marked to market — variation margin "
                         "settled in cash"),
                data={"tick": s.tick,
                      "marks": {sym: round(s.ref_prices.get(sym, 0.0), 4)
                                for sym, _ in due},
                      "settled": {t: round(v, 2) for t, v in settled.items()}},
            ))

    # ------------------------------------------------------------------
    # Expiry
    # ------------------------------------------------------------------

    def session_tick(self) -> int:
        """Ticks since the current session opened (the tick-bridge clock)."""
        return max(0, int(self.s.tick) - int(self.s.session_open_tick))

    def is_due(self, spec: "InstrumentSpec", today: int | None = None) -> bool:
        """Whether `spec` has reached expiry on either clock (see module doc)."""
        tick = spec.params.get("expiry_tick")
        if tick is not None and self.session_tick() >= int(tick):
            return True
        if spec.expiry_day is not None:
            day = self.s.day_index() if today is None else today
            return day >= spec.expiry_day
        return False

    @staticmethod
    def _expiry_key(spec: "InstrumentSpec") -> Any:
        return (spec.params.get("expiry_tick"), spec.expiry_day)

    @staticmethod
    def next_symbol(spec: "InstrumentSpec") -> str | None:
        """The contract a front month rolls into (M9: `<root>2`), or None."""
        p = spec.params
        if p.get("root") and int(p.get("month", 0)) == 1:
            return f"{p['root']}2"
        return None

    def notice_due(self, spec: "InstrumentSpec", today: int | None = None) -> bool:
        """Whether the ROLL notice window has opened for `spec`.

        `roll_notice_ticks` before `expiry_tick` on the tick bridge, else
        `roll_notice_days` (default 2) before `expiry_day` on the day clock.
        """
        p = spec.params
        days = int(p.get("roll_notice_days", 2))
        tick = p.get("expiry_tick")
        if tick is not None:
            lead = p.get("roll_notice_ticks")
            lead = int(lead) if lead is not None else days * max(1, config.TICKS_PER_DAY)
            if self.session_tick() >= int(tick) - lead:
                return True
        if spec.expiry_day is not None:
            day = self.s.day_index() if today is None else today
            return day >= spec.expiry_day - days
        return False

    async def _roll_notices(self) -> None:
        """Announce, once, that a front month is about to expire.

        SessionEvent ROLL: "<sym> expires in <n> days — roll to <next>".
        """
        s = self.s
        for sym in list(s.books):
            spec = s.specs[sym]
            nxt = self.next_symbol(spec)
            if nxt is None or sym in s.expired:
                continue
            key = (sym, self._expiry_key(spec))
            if key in self._noticed or not self.notice_due(spec):
                continue
            self._noticed.add(key)
            import plugins.instruments.commodities as commodities
            days = commodities.days_to_expiry(spec, s)
            n = max(0, int(round(days)))
            logger.warning("ROLL NOTICE  %s expires in %d day(s) — roll to %s",
                           sym, n, nxt)
            await s._broadcast(SessionEvent(
                event="ROLL",
                message=f"{sym} expires in {n} days — roll to {nxt}",
                data={"symbol": sym, "expiry_day": spec.expiry_day,
                      "expiry_tick": spec.params.get("expiry_tick"),
                      "days_to_expiry": round(days, 4),
                      "next_symbol": nxt, "tick": s.tick},
            ))

    async def _expiries(self) -> None:
        """Expire every listed spec whose expiry day (or tick) has been reached."""
        s = self.s
        expiring = [(sym, s.specs[sym]) for sym in list(s.books)
                    if (s.specs[sym].expiry_day is not None
                        or s.specs[sym].params.get("expiry_tick") is not None)
                    and sym not in s.expired]
        if not expiring:
            return
        today = s.day_index()
        regions = getattr(s, "regions", None)
        vp = _vol_products(s)
        for sym, spec in expiring:
            if (vp is not None and spec.params.get("soq")
                    and vp.holds_expiry(sym)):
                continue    # M23: VX1 settles at its special opening quotation
            if self.is_due(spec, today):
                if (regions is not None and regions.active
                        and spec.expiry_day is not None
                        and regions.holiday_for(spec, today)):
                    continue    # M14: expires on its region's next business day
                await self.expire(sym, spec)

    async def expire(self, sym: str, spec: "InstrumentSpec",
                     reason: str = "expiry") -> None:
        """Cash-settle every position at the mark, cancel resting orders, close the book,
        broadcast SessionEvent(event="EXPIRY", data={symbol, settlement_price, positions_closed}).

        reason="delist" is the teacher's forced delisting (same settlement,
        event DELISTED instead of EXPIRY).

        An option at expiry is exercised/assigned instead (M12 §12.3,
        exchange/exercise.py); a delisted option is cash-settled at the mark
        like anything else.
        """
        if spec.asset_class == "option" and reason == "expiry":
            from exchange.exercise import exercise_and_expire
            await exercise_and_expire(self, sym, spec)
            return
        s = self.s
        vp = _vol_products(s)
        if vp is not None and spec.asset_class == "varswap" and reason == "expiry":
            await vp.before_expiry(sym, spec)     # M23: the exact payoff
        book = s.books.get(sym)
        mark = s.ref_prices.get(sym) or 0.0
        if not mark and book is not None:
            mark = book.mid_price() or 0.0
        # Resting orders first, through the venue's own sweep so the owners
        # left at each level get their queue updates (reason "expiry").
        if book is not None:
            for team_id in list(s.portfolios):
                await s._cancel_resting_orders(team_id, reason, symbol=sym)
        closed: dict[str, int] = {}
        for p in s.portfolios.values():
            qty = p.positions.get(sym, 0)
            if qty:
                px = mark or p.avg_cost.get(sym, 0.0)
                if fx_settlement.is_physical_fx(spec):
                    # M11: an FX forward delivers — the two currencies are
                    # exchanged at the contracted rate (avg_cost).
                    fx_settlement.deliver_forward(p, spec, qty, px)
                elif spec.is_margin_settled:
                    p.settle_variation(spec, px)
                else:
                    p._credit(spec.currency, instruments.close_value(   # M21: CDS
                        spec, qty, p.avg_cost.get(sym, px), px))
                    p.realized_pnl += ((px - p.avg_cost.get(sym, px))
                                       * qty * spec.multiplier)
                closed[p.team_id] = qty
            p.positions.pop(sym, None)
            p.avg_cost.pop(sym, None)
            if book is not None:
                book.cancel_team_orders(p.team_id)

        # Close the book: nothing more can trade, rest or trigger on it.
        s.books.pop(sym, None)
        s.price_engines.pop(sym, None)
        s.stop_orders.pop(sym, None)
        s.moc_orders.pop(sym, None)
        s.expired.add(sym)
        s.listed_instruments.pop(sym, None)

        logger.info("EXPIRY  %s  settled at %.4f  (%d positions)",
                    sym, mark, len(closed))
        for team_id in closed:
            ws = s.clients.get(team_id)
            if ws:
                p = s.portfolios[team_id]
                await s._send(ws, p.to_message(s.ref_prices, s.specs))
        delist = reason == "delist"
        await s._broadcast(SessionEvent(
            event="DELISTED" if delist else "EXPIRY",
            message=(f"{sym} delisted — open positions cash-settled at the mark"
                     if delist else
                     f"{sym} expired — open positions cash-settled at the mark"),
            data={"symbol": sym, "settlement_price": round(mark, 4),
                  "positions_closed": closed},
        ))
        if not delist and self.next_symbol(spec) in s.books:
            await self.roll_forward(spec)

    # ------------------------------------------------------------------
    # Roll-forward (M9 §9.4)
    # ------------------------------------------------------------------

    async def roll_forward(self, expired: "InstrumentSpec") -> None:
        """The second month becomes the front; a fresh second month lists.

        Same tick as the front's expiry. Every portfolio's `<root>2`
        position and avg_cost are RENAMED to `<root>1` — no P&L, no cash:
        the new front opens at the old second month's mark, so the position
        is worth exactly what it was. This is the one place a symbol changes
        meaning, so it is logged loudly and announced (LISTING with
        `renamed`). Resting orders on the old second month are cancelled
        (reason "roll"): they were priced for a contract whose name moves.

        The registry half is idempotent: several venues in one process
        share the registry, and only the first to roll re-registers.
        """
        import plugins.instruments.commodities as commodities
        s = self.s
        vp = _vol_products(s)
        if vp is not None and expired.params.get("vx"):
            await vp.roll_forward(expired)        # M23: VX's pricer and SOQ flag
            return
        root = expired.params["root"]
        front_sym, back_sym = f"{root}1", f"{root}2"
        back = s.specs[back_sym]
        mark = s.ref_prices.get(back_sym) or s.registry.prices.get(back_sym, 0.0)
        fundamental = s.registry.prices.get(back_sym) or mark
        for team_id in list(s.portfolios):
            await s._cancel_resting_orders(team_id, "roll", symbol=back_sym)
        if back_sym in s.books:
            for team_id in list(s.portfolios):
                s.books[back_sym].cancel_team_orders(team_id)
        s._unlist(back_sym)

        new_front = commodities.promote_to_front(back)
        new_back = commodities.next_back_spec(new_front)
        reg = s.registry
        entry = reg.securities.get(back_sym) or reg.securities.get(front_sym) or {}
        color = getattr(entry.get("defn"), "color", None) or commodities.ROOTS[root][9]
        spot = reg.prices.get(new_front.underlying) or fundamental
        back_base = commodities.model_price(
            spot, float(new_back.params.get("carry", 0.0)),
            commodities.tau(new_back, s))
        if reg.spec_for(front_sym) != new_front:
            reg.register_instrument(new_front, commodities.make_price_fn(front_sym),
                                    base_price=fundamental, color=color,
                                    tick_order=1)
            reg.register_instrument(new_back, commodities.make_price_fn(back_sym),
                                    base_price=back_base, color=color,
                                    tick_order=2)
        else:
            fundamental = reg.prices.get(front_sym, fundamental)
            back_base = reg.prices.get(back_sym, back_base)
        s._list_instrument(new_front, None, fundamental, color,
                           market_price=mark, tick_order=1, register=False)
        s._list_instrument(new_back, None, back_base, color, tick_order=2,
                           register=False)

        moved: dict[str, int] = {}
        for p in s.portfolios.values():
            if back_sym not in p.positions and back_sym not in p.avg_cost:
                continue
            qty = p.positions.pop(back_sym, 0)
            avg = p.avg_cost.pop(back_sym, mark)
            if qty:
                p.positions[front_sym] = qty
                p.avg_cost[front_sym] = avg
                moved[p.team_id] = qty
        for sym, spec, base in ((front_sym, new_front, fundamental),
                                (back_sym, new_back, back_base)):
            s._record_listing(spec, base, color, "roll")

        logger.warning(
            "━━━  ROLL  %s → %s  ━━━  %d position(s) renamed, no cash moved; "
            "new %s expires %s",
            back_sym, front_sym, len(moved), back_sym,
            new_back.params.get("expiry_tick", new_back.expiry_day))
        for team_id in moved:
            ws = s.clients.get(team_id)
            if ws:
                await s._send(ws, s.portfolios[team_id].to_message(
                    s.ref_prices, s.specs))
        await s._announce_listing(
            [front_sym, back_sym], "roll",
            message=(f"{back_sym} is now {front_sym} (positions carried over, "
                     f"no P&L); a new {back_sym} is listed"),
            extra={"root": root, "renamed": {back_sym: front_sym},
                   "positions_moved": moved,
                   "expiry_day": new_back.expiry_day,
                   "expiry_tick": new_back.params.get("expiry_tick")})
