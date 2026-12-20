"""
exchange/convertibility.py — emerging-market capital controls (M16 §16.5).

docs/MULTI_ASSET_IMPLEMENTATION.md §16.5 (decision §D.3.3). Inert unless a
world week installs a ConvertibilityRule for a currency; `gate` returns None
before reading any state when no rule is installed (flag off: no rule ever
is), so the equity path never reaches this module.

A controlled currency (BRL, INR in the emerging / world presets) can be
SOLD for dollars only:

1. out of SETTLED cash — `convertible_balance = cash_by_ccy[ccy] + Σ pending
   legs in ccy with amount < 0` (owed outflows reduce it; pending inflows,
   e.g. sale proceeds not yet at T+2, do not count). An order whose
   worst-case outflow (resting and queued orders on the same pair
   included) exceeds it is rejected UNSETTLED_CASH. With overdraft off this
   is also the no-short-the-currency rule;
2. inside the currency's daily convertibility WINDOW (day fractions). Outside
   it an order is rejected FX_NOT_CONVERTIBLE (rule.queue False) or held in a
   FIFO repatriation queue (rule.queue True), acked "rpq-<n>", cancellable;
3. within the window's CAPACITY (USD, all teams together; 0 = unlimited).
   At the window's first tick the queue is released FIFO through the full
   order path (re-checked: the balance may have changed) until the capacity
   is used; the rest wait for the next window;
4. paying the `tax_bps` levy on the USD notional at fill (a capital_control
   event sets it), booked to total_fees_paid and to a per-team
   `capital_levy` counter — not to exchange revenue.

Market orders on a controlled pair are allowed only inside the window (a
queued market order would execute at an unknown price later). Buying a
local-currency instrument (spec.currency == ccy) with overdraft off needs
convertible + pending inflows >= the cost: INSUFFICIENT_CASH "buy BRL first".

An NDF is USD-settled by construction (`outbound_ccy` is None): the hedge for
a trapped position, as offshore.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Mapping

import exchange.config as config
from shared.messages import ErrorMsg, SessionEvent

if TYPE_CHECKING:
    from exchange.world import ConvertibilityRule

logger = logging.getLogger("exchange.server")

FLAG = "world_enabled"
CODES = ("FX_NOT_CONVERTIBLE", "UNSETTLED_CASH")


@dataclass
class QueuedConversion:
    """One held repatriation order."""

    order_id: str
    team_id: str
    msg: Any                    # the PlaceOrder
    ccy: str
    notional_usd: float
    enqueued_tick: int = 0
    meta: dict[str, Any] = field(default_factory=dict)


class ConvertibilityEngine:
    """Convertibility windows, the repatriation queue and the levy."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self.rules: dict[str, "ConvertibilityRule"] = {}
        self.queue: deque[QueuedConversion] = deque()
        self.used_usd: dict[str, float] = {}
        self._state: dict[str, bool] = {}
        self._n = 0
        # team_id → USD levied (capital_control tax), the season report;
        # and one row per levied fill (usd_notional, levy, bps).
        self.levies: dict[str, float] = {}
        self.levy_log: list[dict[str, Any]] = []
        # Counters for the sim evidence / dashboard.
        self.stats: dict[str, int] = {"queued": 0, "released": 0,
                                      "rejected_on_release": 0}

    # -- configuration -----------------------------------------------------

    def configure(self, rules: Mapping[str, "ConvertibilityRule"] | None) -> None:
        self.rules = dict(rules or {})
        self.queue.clear()
        self.used_usd = {}
        self._state = {}
        self.levies = {}
        self.levy_log = []
        self.stats = {"queued": 0, "released": 0, "rejected_on_release": 0}

    def set_rule(self, ccy: str, rule: "ConvertibilityRule") -> None:
        """capital_control: replace a currency's rule from now (queued
        orders stay queued)."""
        self.rules[ccy] = rule

    @property
    def active(self) -> bool:
        return bool(self.rules)

    # -- clock -------------------------------------------------------------

    def session_tick(self) -> int:
        regions = getattr(self.s, "regions", None)
        if regions is not None:
            return regions.session_tick()
        return 0

    @staticmethod
    def _tpd() -> int:
        return max(1, int(config.TICKS_PER_DAY))

    def _bounds(self, rule: "ConvertibilityRule") -> tuple[int, int] | None:
        if rule.window is None:
            return None
        tpd = self._tpd()
        return int(round(rule.window[0] * tpd)), int(round(rule.window[1] * tpd))

    def window_open(self, ccy: str, session_tick: int | None = None) -> bool:
        """True while `ccy` may be converted (always for a free currency)."""
        rule = self.rules.get(ccy)
        if rule is None:
            return True
        b = self._bounds(rule)
        if b is None:
            return False
        st = self.session_tick() if session_tick is None else int(session_tick)
        t = st % self._tpd()
        return b[0] <= t < b[1]

    def next_window(self, ccy: str, session_tick: int) -> int | None:
        """The session tick the next window opens (> session_tick), None if
        the currency is shut or free."""
        rule = self.rules.get(ccy)
        if rule is None:
            return None
        b = self._bounds(rule)
        if b is None:
            return None
        tpd = self._tpd()
        day = max(0, int(session_tick)) // tpd
        for d in (day, day + 1, day + 2):
            start = d * tpd + b[0]
            if start > session_tick:
                return start
        return None

    # -- order entry -------------------------------------------------------

    def outbound_ccy(self, spec: Any, side: str) -> str | None:
        """The controlled currency an order SELLS, if any (§16.5):
        USDBRL buy (receive USD, pay BRL) → "BRL"; USDBRL sell → None
        (an inflow); crosses the same way; an NDF → None (USD-settled)."""
        if spec is None or spec.asset_class != "fx" or not self.rules:
            return None
        p = spec.params
        if p.get("pair_kind") == "ndf":
            return None
        base, quote = p.get("base_ccy"), p.get("quote_ccy")
        paid = quote if side == "buy" else base
        return paid if paid in self.rules else None

    def convertible_balance(self, portfolio: Any, ccy: str) -> float:
        """Settled cash in `ccy` less what is already owed (§16.5 rule 2)."""
        import exchange.local_settlement as local_settlement
        return (float(portfolio.cash_by_ccy.get(ccy, 0.0))
                + local_settlement.pending_outflow(portfolio, ccy))

    def _price(self, msg: Any) -> float:
        px = float(msg.price or 0.0)
        if msg.order_type in ("market", "moc") or px <= 0:
            px = float(self.s.ref_prices.get(msg.symbol) or px or 0.0)
        return px

    def _outflow(self, spec: Any, side: str, qty: int, price: float, ccy: str) -> float:
        """Local-currency amount `qty` lots of `spec` pay out in `ccy`."""
        units = qty * spec.multiplier
        return units * price if spec.params.get("quote_ccy") == ccy else units

    def _usd(self, amount: float, ccy: str) -> float:
        try:
            import exchange.fx_ledger as fx_ledger
            return amount * fx_ledger.rate_to_base(ccy)
        except Exception:
            return 0.0

    def _team_worst(self, team_id: str, msg: Any) -> int:
        """Resting same-side quantity on the pair + queued quantity (team)."""
        tkey = config.team_of(team_id) or team_id
        key_fn = lambda t: config.team_of(t) or t       # noqa: E731
        book = self.s.books.get(msg.symbol)
        resting = book.open_quantity(tkey, msg.side, key_fn) if book else 0
        queued = sum(int(q.msg.quantity) for q in self.queue
                     if (config.team_of(q.team_id) or q.team_id) == tkey
                     and q.msg.symbol == msg.symbol and q.msg.side == msg.side)
        return int(resting) + int(queued)

    def gate(self, team_id: str, spec: Any, msg: Any,
             portfolio: Any) -> ErrorMsg | Literal["queue"] | None:
        """The order-entry check (module docstring). None = pass.

        House bots (config.is_house_bot — env HOUSE_TEAM_IDS only, never the
        roster) are the ONSHORE dealers: they hold the local currency and
        are exempt, or nobody could ever take the other side of a team's
        conversion (decided by the agent, §16.5)."""
        if not self.rules:
            return None
        if config.is_house_bot(team_id):
            return None
        if spec.asset_class != "fx":
            rule = self.rules.get(spec.currency)
            if rule is None or rule.overdraft or msg.side != "buy":
                return None
            import exchange.local_settlement as local_settlement
            cost = int(msg.quantity) * self._price(msg) * spec.multiplier
            have = (self.convertible_balance(portfolio, spec.currency)
                    + local_settlement.pending_inflow(portfolio, spec.currency))
            if have + 1e-9 < cost:
                return ErrorMsg(code="INSUFFICIENT_CASH", message=(
                    f"buy {spec.currency} first ({self._pair_for(spec.currency)} "
                    f"sell) — {spec.currency} overdraft not allowed "
                    f"(cost {cost:,.0f} {spec.currency}, you have {have:,.0f})"))
            return None
        ccy = self.outbound_ccy(spec, msg.side)
        if ccy is None:
            return None
        rule = self.rules[ccy]
        st = self.session_tick()
        price = self._price(msg)
        worst = int(msg.quantity) + self._team_worst(team_id, msg)
        outflow = self._outflow(spec, msg.side, worst, price, ccy)
        bal = self.convertible_balance(portfolio, ccy)
        if not rule.overdraft and outflow > bal + 1e-6:
            return ErrorMsg(code="UNSETTLED_CASH",
                            message=self._unsettled_text(portfolio, ccy, bal))
        is_open = self.window_open(ccy, st)
        if msg.order_type in ("market", "moc") and not is_open:
            return ErrorMsg(code="FX_NOT_CONVERTIBLE", message=(
                f"{ccy} is not convertible now and market orders are never "
                f"queued — {self._next_text(ccy, st)}"))
        n_usd = self._usd(self._outflow(spec, msg.side, int(msg.quantity),
                                        price, ccy), ccy)
        if is_open:
            cap = float(rule.capacity_usd or 0.0)
            used = self.used_usd.get(ccy, 0.0)
            if not cap or used + n_usd <= cap + 1e-6:
                self.used_usd[ccy] = used + n_usd
                return None
            if not rule.queue:
                return ErrorMsg(code="FX_NOT_CONVERTIBLE", message=(
                    f"{ccy} window capacity used (${used:,.0f} of ${cap:,.0f}) "
                    f"— {self._next_text(ccy, st)}"))
            return "queue"
        if not rule.queue:
            return ErrorMsg(code="FX_NOT_CONVERTIBLE", message=(
                f"{ccy} is not convertible now — {self._next_text(ccy, st)}"))
        return "queue"

    def _pair_for(self, ccy: str) -> str:
        return f"USD{ccy}"

    def _next_text(self, ccy: str, st: int) -> str:
        nxt = self.next_window(ccy, st)
        if nxt is None:
            return "no window scheduled (capital controls)"
        return (f"next window opens at session tick {nxt} "
                f"(tick {int(getattr(self.s, 'session_open_tick', 0)) + nxt}, "
                f"in {nxt - st} ticks)")

    def _unsettled_text(self, portfolio: Any, ccy: str, bal: float) -> str:
        import exchange.local_settlement as local_settlement
        inflow = local_settlement.pending_inflow(portfolio, ccy)
        when = local_settlement.next_inflow_day(portfolio, ccy)
        if inflow > 0 and when is not None:
            unit, n = when
            return (f"{ccy} {inflow:,.0f} settles on {unit} {n}; "
                    f"convertible now: {max(bal, 0.0):,.0f}")
        return f"{ccy} convertible now: {max(bal, 0.0):,.0f} — not enough settled {ccy}"

    def enqueue(self, team_id: str, msg: Any) -> str:
        """Hold `msg` (an rpq order); the caller sends the OrderAck."""
        spec = self.s.specs[msg.symbol]
        ccy = self.outbound_ccy(spec, msg.side) or ""
        self._n += 1
        oid = f"rpq-{self._n}"
        n_usd = self._usd(self._outflow(spec, msg.side, int(msg.quantity),
                                        self._price(msg), ccy), ccy)
        self.queue.append(QueuedConversion(oid, team_id, msg, ccy, n_usd,
                                           int(getattr(self.s, "tick", 0))))
        self.stats["queued"] += 1
        return oid

    def cancel(self, team_id: str, order_id: str) -> bool:
        tkey = config.team_of(team_id) or team_id
        for q in list(self.queue):
            if q.order_id == order_id and (
                    q.team_id == team_id or (config.team_of(q.team_id) or q.team_id) == tkey):
                self.queue.remove(q)
                return True
        return False

    def queued_for(self, team_id: str) -> list[QueuedConversion]:
        return [q for q in self.queue if q.team_id == team_id]

    def queue_depth(self, ccy: str) -> int:
        return sum(1 for q in self.queue if q.ccy == ccy)

    # -- the tick ------------------------------------------------------------

    async def on_tick(self) -> None:
        """Window edges: CONVERTIBILITY on open/close; release on open."""
        if not self.rules:
            return
        st = self.session_tick()
        for ccy in list(self.rules):
            now = self.window_open(ccy, st)
            was = self._state.get(ccy)
            if was is None:
                self._state[ccy] = now
                if now:
                    self.used_usd[ccy] = 0.0
                    await self._release(ccy)
                continue
            if now == was:
                continue
            self._state[ccy] = now
            if now:
                self.used_usd[ccy] = 0.0
                released = await self._release(ccy)
            else:
                released = 0
                await self._expire_outbound(ccy)
            await self.s._broadcast(SessionEvent(
                event="CONVERTIBILITY",
                message=(f"{ccy} convertibility window "
                         f"{'OPEN' if now else 'CLOSED'}"
                         + (f" — {released} queued order(s) released" if released else "")),
                data=self.status_of(ccy, st)))

    async def _expire_outbound(self, ccy: str) -> int:
        """The window closed: a team's RESTING orders that would sell `ccy`
        (accepted inside the window) expire, so nothing converts while the
        currency is shut. House bots (onshore dealers) keep theirs."""
        s = self.s
        n = 0
        for sym in list(s.books):
            spec = s.specs[sym]
            if spec.asset_class != "fx" or spec.params.get("pair_kind", "spot") != "spot":
                continue
            side = ("buy" if spec.params.get("quote_ccy") == ccy
                    else "sell" if spec.params.get("base_ccy") == ccy else None)
            if side is None:
                continue
            book = s.books[sym]
            owners = {o.team_id for o in book._orders.values()
                      if o.side == side and not config.is_house_bot(o.team_id)}
            for tid in owners:
                n += await s._cancel_resting_orders(
                    tid, reason=f"{ccy} convertibility window closed",
                    symbol=sym) or 0
        return n

    async def _release(self, ccy: str) -> int:
        """FIFO release into the order path until the capacity is used."""
        rule = self.rules.get(ccy)
        if rule is None:
            return 0
        cap = float(rule.capacity_usd or 0.0)
        n = 0
        for q in [q for q in self.queue if q.ccy == ccy]:
            if cap and self.used_usd.get(ccy, 0.0) + q.notional_usd > cap + 1e-6:
                break
            self.queue.remove(q)
            n += 1
            self.stats["released"] += 1
            await self.s._release_queued_order(q)
        return n

    # -- fills ----------------------------------------------------------------

    def apply_tax(self, portfolio: Any, spec: Any, side: str, price: float,
                  qty: int) -> float:
        """The capital_control levy on an outbound conversion's USD notional,
        charged at fill. Returns the USD amount (0 when no tax)."""
        if portfolio is None:
            return 0.0
        ccy = self.outbound_ccy(spec, side)
        if ccy is None:
            return 0.0
        bps = float(self.rules[ccy].tax_bps or 0.0)
        if bps <= 0:
            return 0.0
        usd = self._usd(self._outflow(spec, side, int(qty), float(price), ccy), ccy)
        levy = round(usd * bps / 10_000.0, 6)
        if levy <= 0:
            return 0.0
        portfolio._credit(config.BASE_CURRENCY, -levy)
        portfolio.total_fees_paid += levy
        portfolio.capital_levy = getattr(portfolio, "capital_levy", 0.0) + levy
        self.levies[portfolio.team_id] = self.levies.get(portfolio.team_id, 0.0) + levy
        self.levy_log.append({"team_id": portfolio.team_id, "ccy": ccy,
                              "usd_notional": round(usd, 6), "levy": levy,
                              "bps": bps})
        del self.levy_log[:-1000]
        return levy

    # -- publication ------------------------------------------------------------

    def status_of(self, ccy: str, st: int | None = None) -> dict[str, Any]:
        rule = self.rules.get(ccy)
        st = self.session_tick() if st is None else st
        cap = float(getattr(rule, "capacity_usd", 0.0) or 0.0)
        return {
            "currency": ccy, "open": self.window_open(ccy, st),
            "window": list(rule.window) if rule is not None and rule.window else None,
            "next_window": self.next_window(ccy, st),
            "queue_depth": self.queue_depth(ccy),
            "capacity_usd": cap,
            "capacity_left_usd": (round(max(0.0, cap - self.used_usd.get(ccy, 0.0)), 2)
                                  if cap else None),
            "tax_bps": float(getattr(rule, "tax_bps", 0.0) or 0.0),
            "queue": bool(getattr(rule, "queue", True)),
            "overdraft": bool(getattr(rule, "overdraft", False)),
        }

    def status(self) -> dict[str, Any]:
        st = self.session_tick()
        return {ccy: self.status_of(ccy, st) for ccy in sorted(self.rules)}


__all__ = ["ConvertibilityEngine", "QueuedConversion", "CODES"]
