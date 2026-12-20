"""
exchange/fx_engine.py — the venue's FX market machinery (M11).

One FXEngine per ExchangeServer (`server.fx_engine`). Everything FX-specific
the exchange does each tick lives here, so exchange/server.py only carries
one-line hooks:

* `on_prices()` — after the tick's pricing: refresh the venue's FXLedger
  (`server.fx`) from the marks of the listed USD-legged spot pairs
  (EURUSD direct, USDJPY inverted …, via fx_math.PAIRS). §11.1.
* `check_gross_ccy()` — the pre-trade `position_limits["gross_ccy"]` cap:
  per non-base currency, |cash + pending legs| + Σ|position notional| in
  that currency, worst case counting the team's same-side RESTING orders on
  the symbol (the same rule as the per-symbol share limit). §11.1.
* `fire_event()` — the §11.3 calendar kinds (central_bank, fx_intervention,
  risk_off, payrolls, fx_basis), through the calendar's ramp machinery.
* `on_tick()` — while the session is open: the basis of a shocked cross is
  absorbed by the arbitrage that trades against it, the triangle gauge is
  sampled, and every FX_PUBLISH_TICKS an FX_UPDATE SessionEvent goes out
  (rates, pair marks, triangle gauge, bases). §11.4.

The basis model
---------------
A cross's `basis` (fx_basis event) is a dislocation in ITS fundamental
(EURJPY = EURUSD × USDJPY × (1 + basis)). It is treated as a finite pool of
mispriced flow: every lot an aggressor trades on the cross AGAINST the
dislocation (selling a rich cross, buying a cheap one) absorbs
1/FX_BASIS_CAPACITY_LOTS of what is left. So the triangle stays open until
somebody arbitrages it, and closes as fast as they do.

A venue with no FX listing pays one dict lookup per tick and per order: the
equity path is byte-identical (golden run).
"""

from __future__ import annotations

import logging
import random
from collections import deque
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import exchange.config as config
import exchange.fx_ledger as fx_ledger
from plugins.instruments.fx_math import BASE, CROSS_LEGS, PAIRS
from shared.messages import ErrorMsg, SessionEvent

if TYPE_CHECKING:
    from plugins.instruments.spec import InstrumentSpec

logger = logging.getLogger("exchange.server")

# USD-legged pairs: the only ones that ANCHOR a rate (crosses are derived).
ANCHOR_PAIRS: tuple[str, ...] = tuple(
    p for p, (b, q, _) in PAIRS.items() if BASE in (b, q))


def is_fx(spec: "InstrumentSpec | None") -> bool:
    """True for any FX instrument (spot, cross or forward)."""
    return spec is not None and spec.asset_class == "fx"


def pair_legs(spec: "InstrumentSpec") -> tuple[str, str]:
    """(base_ccy, quote_ccy) of an FX spec."""
    p = spec.params
    return str(p["base_ccy"]), str(p["quote_ccy"])


class FXEngine:
    """FX rates, risk and publication for one venue (module docstring)."""

    def __init__(self, server: Any) -> None:
        self.s = server
        # Trades already scanned for basis absorption (server.trade_count).
        self._trades_seen = 0
        # (session tick, {cross: bp}) per tick — the triangle gauge's tape.
        self.gauge_history: deque[tuple[int, dict[str, float]]] = deque(
            maxlen=20_000)

    def restore_rates(self, rates: Mapping[str, float] | None) -> None:
        """Season restore: set every saved rate the ledger does not have yet."""
        for ccy, rate in (rates or {}).items():
            if ccy != BASE and not self.s.fx.has_rate(ccy):
                try:
                    self.s.fx.set_rate(str(ccy), float(rate))
                except (TypeError, ValueError):
                    logger.warning("Season restore: bad FX rate %s=%r", ccy, rate)

    # ------------------------------------------------------------------
    # Rates (§11.1)
    # ------------------------------------------------------------------

    def anchor_symbols(self) -> list[str]:
        """Listed USD-legged FX spot pairs on this venue."""
        books = self.s.books
        return [p for p in ANCHOR_PAIRS if p in books
                and self.s.specs[p].params.get("pair_kind", "spot") == "spot"]

    def on_prices(self) -> None:
        """Refresh the ledger from this tick's FX pair marks.

        Called by advance_tick after the price blend, so every figure
        computed later in the tick (settlement, carry, maintenance, the
        equity snapshot) converts at this tick's rates. A bad mark is
        skipped with a warning — the previous rate stands.
        """
        anchors = self.anchor_symbols()
        for pair in anchors:
            mark = self.s.ref_prices.get(pair)
            if not mark:
                continue
            try:
                self.s.fx.set_from_pair(pair, mark)
            except ValueError as exc:
                logger.warning("FX rate %s not updated: %s", pair, exc)
        # M10's MarketState carries `fx` for the pricers (pair → mark).
        ms = getattr(self.s, "market_state", None)
        if anchors and ms is not None:
            ms.fx.update({sym: self.s.ref_prices[sym] for sym in self.s.books
                          if is_fx(self.s.specs[sym]) and self.s.ref_prices.get(sym)})

    # ------------------------------------------------------------------
    # gross_ccy (§11.1)
    # ------------------------------------------------------------------

    @staticmethod
    def _local_books(portfolio: Any, specs: Mapping[str, "InstrumentSpec"],
                     marks: Mapping[str, float],
                     positions: Mapping[str, int] | None = None
                     ) -> tuple[dict[str, float], dict[str, float]]:
        """(net, notional) per currency in LOCAL units.

        net[ccy]      = cash + pending T+2 legs in ccy (signed)
        notional[ccy] = Σ |position notional| of instruments in ccy; an FX
                        spot pair has none (its value IS its legs), an FX
                        forward counts both delivery legs.
        """
        import exchange.instruments as instruments
        net: dict[str, float] = dict(portfolio.cash_by_ccy)
        for leg in getattr(portfolio, "pending_settlements", None) or ():
            ccy = str(leg["ccy"])
            net[ccy] = net.get(ccy, 0.0) + float(leg["amount"])
        notional: dict[str, float] = {}
        for sym, qty in (positions if positions is not None
                         else portfolio.positions).items():
            if not qty:
                continue
            spec = instruments.lookup(specs, sym)
            mark = marks.get(sym) or portfolio.avg_cost.get(sym, 0.0)
            if is_fx(spec):
                if spec.settlement == "cash_t2":
                    continue
                if spec.params.get("pair_kind") == "ndf":
                    # M16: USD-settled — no local-currency notional.
                    notional[BASE] = (notional.get(BASE, 0.0)
                                      + abs(qty) * spec.multiplier)
                    continue
                b, q = pair_legs(spec)
                notional[b] = notional.get(b, 0.0) + abs(qty) * spec.multiplier
                notional[q] = (notional.get(q, 0.0)
                               + abs(qty) * spec.multiplier * mark)
                continue
            notional[spec.currency] = (notional.get(spec.currency, 0.0)
                                       + abs(qty) * mark * spec.multiplier)
        return net, notional

    def gross_by_ccy(self, portfolio: Any,
                     net: dict[str, float] | None = None,
                     notional: dict[str, float] | None = None
                     ) -> dict[str, float]:
        """Non-base currency → base-currency gross (|net| + notional)."""
        if net is None or notional is None:
            net, notional = self._local_books(portfolio, self.s.specs,
                                              self.s.ref_prices)
        out: dict[str, float] = {}
        for ccy in set(net) | set(notional):
            if ccy == BASE:
                continue
            local = abs(net.get(ccy, 0.0)) + notional.get(ccy, 0.0)
            if local:
                out[ccy] = local * fx_ledger.rate_to_base(ccy)
        return out

    def check_gross_ccy(self, team_id: str, portfolio: Any,
                        spec: "InstrumentSpec", msg: Any) -> ErrorMsg | None:
        """Reject an order that would take a currency over the week's
        `position_limits["gross_ccy"]` (base-currency value).

        Worst case: every same-side resting order of the team on this symbol
        fills, plus this one. Only currencies the order touches are checked,
        and an order that LOWERS a currency's gross is always allowed (a desk
        over its cap must be able to cut). The base currency (USD) is the
        scoring currency and is not capped. Returns the ErrorMsg, or None.
        """
        limit = self.s.scenario.position_limits.get("gross_ccy")
        if not limit:
            return None
        touched = self._currencies(spec)
        if touched == {BASE}:
            return None
        s = self.s
        tkey = config.team_of(team_id) or team_id
        key_fn = lambda t: config.team_of(t) or t   # noqa: E731
        book = s.books.get(msg.symbol)
        resting = book.open_quantity(tkey, msg.side, key_fn) if book else 0
        lots = int(msg.quantity) + int(resting)
        sign = 1 if msg.side == "buy" else -1
        mark = s.ref_prices.get(msg.symbol) or 0.0
        price = (msg.price if msg.order_type not in ("market", "moc")
                 and msg.price else mark) or mark
        net, notional = self._local_books(portfolio, s.specs, s.ref_prices)
        before = self.gross_by_ccy(portfolio, dict(net), dict(notional))
        positions = dict(portfolio.positions)
        positions[msg.symbol] = positions.get(msg.symbol, 0) + sign * lots
        if is_fx(spec) and spec.settlement == "cash_t2":
            b, q = pair_legs(spec)
            net[b] = net.get(b, 0.0) + sign * lots * spec.multiplier
            net[q] = net.get(q, 0.0) - sign * lots * spec.multiplier * price
        else:
            _, notional = self._local_books(portfolio, s.specs, s.ref_prices,
                                            positions=positions)
            if not spec.is_margin_settled and not is_fx(spec):
                net[spec.currency] = (net.get(spec.currency, 0.0)
                                      - sign * lots * price * spec.multiplier)
        after = self.gross_by_ccy(portfolio, net, notional)
        for ccy in sorted(touched - {BASE}):
            new = after.get(ccy, 0.0)
            if new > limit and new > before.get(ccy, 0.0) + 1e-9:
                return ErrorMsg(
                    code="GROSS_CCY_LIMIT",
                    message=(f"Order would take your {ccy} gross exposure to "
                             f"${new:,.0f} counting resting orders (limit "
                             f"${float(limit):,.0f} per currency)"),
                )
        return None

    @staticmethod
    def _currencies(spec: "InstrumentSpec") -> set[str]:
        """Currencies an order on `spec` moves."""
        if is_fx(spec) and spec.params.get("pair_kind") == "ndf":
            return {BASE}                     # M16: an NDF settles in USD only
        if is_fx(spec):
            return set(pair_legs(spec))
        return {spec.currency}

    # ------------------------------------------------------------------
    # Triangle gauge, basis absorption, FX_UPDATE (§11.4, §11.6)
    # ------------------------------------------------------------------

    def listed_crosses(self) -> list[str]:
        """Listed crosses whose two legs are listed too."""
        books = self.s.books
        return [c for c, (l1, l2, _) in CROSS_LEGS.items()
                if c in books and l1 in books and l2 in books]

    def triangle_bp(self) -> dict[str, float]:
        """Cross → triangle inconsistency in bp on the venue MARKS.

        EURJPY: EURUSD × USDJPY / EURJPY − 1; EURGBP: EURUSD / GBPUSD / EURGBP − 1.
        0 when the triangle closes; −20 bp when the cross is 20 bp rich.
        """
        marks = self.s.ref_prices
        out: dict[str, float] = {}
        for cross in self.listed_crosses():
            l1, l2, op = CROSS_LEGS[cross]
            a, b, c = marks.get(l1), marks.get(l2), marks.get(cross)
            if not (a and b and c):
                continue
            implied = a * b if op == "mul" else a / b
            out[cross] = round((implied / c - 1.0) * 1e4, 4)
        return out

    def _session_tick(self) -> int:
        return max(0, int(self.s.tick) - int(getattr(self.s, "session_open_tick", 0)))

    @property
    def active(self) -> bool:
        """True once any FX pair is listed on the venue."""
        return any(is_fx(self.s.specs[sym]) for sym in self.s.books
                   if sym in ANCHOR_PAIRS or sym in CROSS_LEGS)

    async def on_tick(self) -> None:
        """Basis absorption, gauge sampling and FX_UPDATE (session open)."""
        if not self.anchor_symbols():
            self._trades_seen = int(getattr(self.s, "trade_count", 0))
            return
        self.sync_crosses()
        self._absorb_basis()
        gauge = self.triangle_bp()
        st = self._session_tick()
        if gauge:
            self.gauge_history.append((st, gauge))
        every = max(1, int(config.FX_PUBLISH_TICKS))
        if st % every == 0:
            await self.publish(gauge)

    async def publish(self, gauge: dict[str, float] | None = None) -> None:
        """Broadcast FX_UPDATE: rates, pair marks, triangle gauge, bases."""
        s = self.s
        pairs = {sym: round(float(s.ref_prices.get(sym, 0.0)), 6)
                 for sym in s.books if is_fx(s.specs[sym])}
        bases = {c: float(s.specs[c].params.get("basis", 0.0))
                 for c in self.listed_crosses()}
        await s._broadcast(SessionEvent(
            event="FX_UPDATE",
            message="FX rates",
            data={"tick": s.tick,
                  "rates": {c: round(r, 8) for c, r in s.fx.snapshot().items()},
                  "pairs": pairs,
                  "triangle_bp": gauge if gauge is not None else self.triangle_bp(),
                  "basis": bases},
        ))

    def sync_crosses(self) -> None:
        """Re-derive each cross's fundamental from its legs AFTER the calendar.

        Crosses are priced in tick_prices from this tick's legs, but a
        calendar ramp on a leg (payrolls, intervention, risk-off) lands after
        pricing — without this the cross's reference would trail its legs by
        one ramp step every tick of the ramp, a spurious triangle gap that is
        not the lesson. Only the shared fundamental (registry) moves; the
        venue mark follows through the book as usual.
        """
        from plugins.instruments.fx_math import cross_mid
        reg = self.s.registry
        for cross in self.listed_crosses():
            l1, l2, _ = CROSS_LEGS[cross]
            a, b = reg.prices.get(l1), reg.prices.get(l2)
            spec = reg.spec_for(cross)
            if not a or not b or spec is None:
                continue
            fair = cross_mid(cross, {l1: a, l2: b},
                             float(spec.params.get("basis", 0.0)))
            if fair != reg.prices.get(cross):
                reg.prices[cross] = fair
                entry = reg.securities.get(cross)
                if entry is not None:
                    entry["current_price"] = fair

    def _absorb_basis(self) -> None:
        """Every closing-direction lot on a shocked cross absorbs its basis."""
        s = self.s
        count = int(getattr(s, "trade_count", 0))
        new = count - self._trades_seen
        self._trades_seen = count
        cap = float(config.FX_BASIS_CAPACITY_LOTS)
        if new <= 0 or cap <= 0:
            return
        recent = list(s.trade_log)[-new:]
        absorbed: dict[str, float] = {}
        for trade in recent:
            sym = trade.symbol
            if sym not in CROSS_LEGS or sym not in s.books:
                continue
            spec = s.registry.spec_for(sym)
            if spec is None:
                continue
            basis = absorbed.get(sym, float(spec.params.get("basis", 0.0)))
            if not basis:
                continue
            closing = "sell" if basis > 0 else "buy"
            if trade.aggressor != closing:
                continue
            basis *= max(0.0, 1.0 - float(trade.quantity) / cap)
            absorbed[sym] = 0.0 if abs(basis) < 1e-7 else basis
        for sym, basis in absorbed.items():
            self.set_basis(sym, basis)

    def set_basis(self, cross: str, basis: float) -> None:
        """Re-register a cross with a new basis (its pricer reads it live)."""
        import plugins.instruments.fx as fx
        s = self.s
        spec = s.registry.spec_for(cross)
        if spec is None or not fx.is_cross(cross):
            return
        s.registry.replace_spec(fx.with_basis(spec, basis))
        s.specs.refresh(cross)
        rec = s.listed_instruments.get(cross)
        if rec is not None:
            rec["spec"] = s.specs[cross].to_dict()

    # ------------------------------------------------------------------
    # Calendar events (§11.3)
    # ------------------------------------------------------------------

    async def fire_event(self, event: Any) -> None:
        """Fire one FX calendar event (exchange/calendar.py:FX_KINDS)."""
        from exchange import calendar as cal
        handler = {
            cal.CENTRAL_BANK: self._central_bank,
            cal.FX_INTERVENTION: self._intervention,
            cal.RISK_OFF: self._risk_off,
            cal.PAYROLLS: self._payrolls,
            cal.FX_BASIS: self._fx_basis,
        }.get(event.kind)
        if handler is None:
            return
        try:
            await handler(event)
        except Exception:                 # an event must never stop the tick
            logger.exception("FX event %s failed", event.kind)

    def _ramp(self, moves: dict[str, float], label: str) -> list[str]:
        """Start a calendar ramp per symbol; returns the symbols ramped."""
        done = []
        for sym, pct in moves.items():
            engine = self.s._ramp_engine(sym)
            if engine is None or not pct:
                continue
            self.s.calendar.start_ramp(sym, engine.fair_value, pct, label=label)
            done.append(sym)
        return done

    async def _announce(self, event: Any, message: str, **data: Any) -> None:
        await self.s._broadcast(SessionEvent(
            event="CALENDAR_EVENT", message=message,
            data={"kind": event.kind, "symbol": event.symbol,
                  "tick": self.s.tick,
                  "ramp_ticks": self.s.calendar.ramp_ticks, **data}))

    @staticmethod
    def _sign(event: Any) -> float:
        d = getattr(event, "forced_direction", None)
        if d:
            return -1.0 if str(d).lower().startswith(("d", "-", "n")) else 1.0
        return random.choice((-1.0, 1.0))

    async def _intervention(self, event: Any) -> None:
        """A central bank leans on one pair: a ramp with a set direction."""
        sym = str(event.symbol or "")
        pct = event.resolve()
        affected = self._ramp({sym: pct}, f"{event.kind}@{event.tick}")
        logger.info("FX intervention %s %+.2f%%", sym, pct * 100)
        await self._announce(event, f"FX intervention: {sym} moving "
                             f"{pct * 100:+.2f}%", pct=round(pct, 6),
                             affected=affected)

    async def _payrolls(self, event: Any) -> None:
        """US payrolls: every USD pair moves; the dollar's direction is the news.

        A strong print (sign +1) lifts USD: USDxxx up, xxxUSD down.
        """
        lo, hi = event.magnitude_range
        size = random.uniform(float(lo), float(hi))
        usd = self._sign(event)
        moves = {}
        for pair in self.anchor_symbols():
            base_ccy = PAIRS[pair][0]
            moves[pair] = usd * size * (1.0 if base_ccy == BASE else -1.0)
        affected = self._ramp(moves, f"{event.kind}@{event.tick}")
        event.resolved_pct = usd * size
        logger.info("FX payrolls: USD %+.2f%%", usd * size * 100)
        await self._announce(event, f"Payrolls: the dollar moves "
                             f"{usd * size * 100:+.2f}%",
                             pct=round(usd * size, 6), affected=affected,
                             moves={k: round(v, 6) for k, v in moves.items()})

    async def _risk_off(self, event: Any) -> None:
        """Risk-off: funding currencies bid (USDJPY −m, USDCHF −m), AUD sold
        (AUDUSD −m), equities −m/2 — one correlated ramp set."""
        m = float(event.magnitude or 0.0)
        moves = {sym: -m for sym in ("USDJPY", "USDCHF", "AUDUSD")
                 if sym in self.s.books}
        for sym in self.s.books:
            if self.s.specs[sym].asset_class == "equity":
                moves[sym] = -m / 2.0
        affected = self._ramp(moves, f"{event.kind}@{event.tick}")
        event.resolved_pct = -m
        logger.info("FX risk-off: %d symbols ramped (m=%.3f)", len(affected), m)
        await self._announce(event, f"Risk-off: yen and franc bid, Aussie and "
                             f"equities sold ({m * 100:.1f}%)",
                             magnitude=m, affected=affected)

    async def _fx_basis(self, event: Any) -> None:
        """A cross dislocates from its legs: the triangle opens."""
        cross = str(event.symbol or "")
        if cross not in self.s.books:
            logger.warning("FX fx_basis: %s is not listed", cross)
            return
        self.set_basis(cross, float(event.basis or 0.0))
        logger.info("FX basis %s = %+.4f", cross, float(event.basis or 0.0))
        await self._announce(event, f"FX basis: {cross} dislocates "
                             f"{float(event.basis or 0.0) * 1e4:+.1f} bp from "
                             f"its legs", basis=float(event.basis or 0.0),
                             affected=[cross])

    async def _central_bank(self, event: Any) -> None:
        """A rate decision: bump the currency's curve, shift the spot drift.

        The curve is M10's (the shared MarketState): a parallel bump through
        exchange/rates.py:bump, announced as CURVE_UPDATE "bump", re-pricing
        the forwards and the EUR bond at once. The UIP-style drift
        (±FX_UIP_K × Δz, annualised, on every listed anchor pair with the
        currency as a leg) is the slow part. Once per event across the
        venues sharing the registry (the first venue draws the bp).
        """
        import exchange.rates as rates
        import plugins.instruments.fx as fx
        ccy = str(event.currency or "")
        lo, hi = event.bp_range or (0.0, 0.0)
        ms = self.s.market_state
        key = ("central_bank", int(event.tick), ccy)
        if key not in ms.resolved:
            ms.resolved[key] = self._sign(event) * random.uniform(float(lo), float(hi))
        bp = float(ms.resolved[key])
        event.resolved_pct = bp / 1e4
        if ccy in ms.anchors:
            applied = await rates.bump(self.s, ccy, "parallel", bp,
                                       label=f"central_bank@{event.tick}",
                                       key=key)
        else:
            logger.warning("FX central bank %s: no %s curve (rates_enabled "
                           "off) — drift only", ccy, ccy)
            applied = ms.once(key)
        dz = bp / 1e4
        drifts: dict[str, float] = {}
        for pair in (self.anchor_symbols() if applied else ()):
            b, q, _ = PAIRS[pair]
            if ccy not in (b, q):
                continue
            spec = self.s.registry.spec_for(pair)
            if spec is None:
                continue
            k = float(config.FX_UIP_K) * dz * (1.0 if ccy == b else -1.0)
            new = float(spec.params.get("drift", 0.0)) + k
            self.s.registry.replace_spec(fx.with_drift(spec, new))
            self.s.specs.refresh(pair)
            drifts[pair] = round(new, 6)
        logger.info("FX central bank %s %+.1f bp (drifts %s)", ccy, bp, drifts)
        await self._announce(event, f"Central bank: {ccy} rates "
                             f"{bp:+.1f} bp", currency=ccy, bp=round(bp, 4),
                             drifts=drifts)
