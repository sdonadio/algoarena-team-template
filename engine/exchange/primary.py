"""
exchange/primary.py — the primary-market endpoint (docs/MULTI_ASSET_
IMPLEMENTATION.md §22.3, §IV.7): requests struck at an ENGINE NAV at the
NEXT strike boundary.

A dedicated endpoint, not the generalised exchange/ipo.py: an IPO `Deal` is a
one-shot bookbuild (a window, price discovery, pro-rata allocation, one
listing); creation/redemption is continuous, struck at an engine NAV with no
discovery, unlimited in size, in kind both ways and symmetric. M24 reuses
this endpoint for money-market subscriptions at NAV 1.00 — "a primary order
struck at an engine NAV at the next boundary" is the shared semantic.

    PrimaryOrder (client → exchange)  → PrimaryMarket.handle()
        quota (one unit, like an order) → product lookup → product.admit()
        (who may, how much, is the deliverable there) → product.encumber()
        → queued; a refusal answers at once: PrimaryResult(ok=False) +
        ErrorMsg with the same code.
    PrimaryMarket.on_tick(tick)
        for every product whose boundary is `tick`, strike the requests that
        arrived BEFORE this tick, in arrival order: a request made at tick 19
        strikes at 20, one made at 20 strikes at 40 — never at the NAV that
        was current when it was sent (the stale-NAV pick-off is closed by
        construction). product.strike() books the double entry and returns
        the PrimaryResult (protocol 4 only, §IV.5).

The products (ETFs: exchange/etf.py:ETFProduct; M24: the MMF) implement the
PrimaryProduct protocol below. With no product registered — every week
without ETFs — handle() answers PRIMARY_UNKNOWN_PRODUCT and on_tick returns
at once.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

from shared.messages import ErrorMsg, PrimaryOrder, PrimaryResult

logger = logging.getLogger("exchange.server")


@dataclass
class PrimaryRequest:
    """One accepted request waiting for its boundary."""

    seq: int
    bot: str
    msg: PrimaryOrder
    arrival_tick: int
    ref: str                                   # encumbrance ref
    state: dict[str, Any] = field(default_factory=dict)   # product scratch


class PrimaryProduct(Protocol):
    """What the endpoint needs from a product (an ETF, M24's MMF)."""

    name: str

    def boundary(self, tick: int) -> bool:
        """True when `tick` is a strike boundary for this product."""

    def admit(self, bot: str, msg: PrimaryOrder, queued: list[PrimaryRequest]
              ) -> tuple[str, str] | None:
        """(code, detail) to refuse at request time, None to accept.
        `queued` is this product's pending requests (for per-strike caps)."""

    def encumber(self, req: PrimaryRequest) -> None:
        """Encumber the request's deliverable (released at strike/cancel)."""

    def release(self, req: PrimaryRequest) -> None:
        """Undo encumber() (strike done, or cancelled)."""

    async def strike(self, req: PrimaryRequest, tick: int) -> PrimaryResult:
        """Book the request at this boundary's NAV. Returns the result."""


class PrimaryMarket:
    """The venue's primary-market endpoint (see the module docstring)."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self._products: dict[str, PrimaryProduct] = {}
        self.queue: list[PrimaryRequest] = []
        self._seq = 0
        # Every result struck this session, oldest first (tape check, report).
        self.results: list[tuple[int, str, PrimaryResult]] = []

    # ── Products ──────────────────────────────────────────────────────

    def products(self) -> dict[str, PrimaryProduct]:
        """name → product (ETFs from M22, the MMF from M24)."""
        return dict(self._products)

    def register(self, product: PrimaryProduct) -> None:
        self._products[product.name] = product

    def unregister(self, name: str) -> None:
        self._products.pop(name, None)

    def clear(self) -> None:
        """Forget every product and cancel what is queued (week change)."""
        for req in list(self.queue):
            prod = self._products.get(req.msg.product)
            if prod is not None:
                prod.release(req)
        self.queue.clear()
        self._products.clear()

    def pending(self, bot: str | None = None, product: str | None = None
                ) -> list[PrimaryRequest]:
        return [r for r in self.queue
                if (bot is None or r.bot == bot)
                and (product is None or r.msg.product == product)]

    # ── Requests ──────────────────────────────────────────────────────

    async def _refuse(self, ws: Any, bot: str, msg: PrimaryOrder, code: str,
                      detail: str) -> None:
        res = PrimaryResult(request_id=msg.request_id, ok=False,
                            product=msg.product, action=msg.action,
                            units=int(msg.units), detail=code)
        self.s._record_aux(type="primary_result", team_id=bot,
                           **res.model_dump(exclude={"type"}))
        if ws is not None:
            await self.s._send(ws, ErrorMsg(code=code, message=detail))
            await self.s._send(ws, res)

    async def handle(self, ws: Any, msg: PrimaryOrder, bot_id: str) -> None:
        """Validate, encumber and queue one PrimaryOrder (§22.3 rules 1–5)."""
        s = self.s
        if not s.session_open:
            await self._refuse(ws, bot_id, msg, "SESSION_CLOSED",
                               "Session not open — primary orders strike only "
                               "while the market is open")
            return
        if not s._take_quota(bot_id):                       # rule 5
            await self._refuse(ws, bot_id, msg, "RATE_LIMITED",
                               f"Message quota exceeded — you may send "
                               f"{s.quota_for(bot_id):.0f} order/cancel messages "
                               f"per tick (a primary order counts as one)")
            return
        prod = self._products.get(msg.product)
        if prod is None:
            await self._refuse(ws, bot_id, msg, "PRIMARY_UNKNOWN_PRODUCT",
                               f"{msg.product!r} has no primary market on this "
                               f"venue this week")
            return
        queued = self.pending(product=msg.product)
        refusal = prod.admit(bot_id, msg, queued)
        if refusal is not None:
            await self._refuse(ws, bot_id, msg, refusal[0], refusal[1])
            return
        self._seq += 1
        req = PrimaryRequest(seq=self._seq, bot=bot_id, msg=msg,
                             arrival_tick=int(s.tick),
                             ref=f"primary:{msg.product}:{self._seq}")
        prod.encumber(req)
        self.queue.append(req)
        logger.info("PRIMARY %s %s %d %s (t%d, queued #%d)", bot_id, msg.action,
                    msg.units, msg.product, s.tick, req.seq)

    def cancel_for(self, bot: str, detail: str = "CANCELLED") -> list[PrimaryResult]:
        """Cancel `bot`'s queued requests and release their encumbrances
        (a forced liquidation sells nothing encumbered, §22.5). Returns the
        refusals (sent by the caller if it has a socket)."""
        out = []
        for req in [r for r in self.queue if r.bot == bot]:
            self.queue.remove(req)
            prod = self._products.get(req.msg.product)
            if prod is not None:
                prod.release(req)
            res = PrimaryResult(request_id=req.msg.request_id, ok=False,
                                product=req.msg.product, action=req.msg.action,
                                units=int(req.msg.units), detail=detail)
            self.s._record_aux(type="primary_result", team_id=bot,
                               **res.model_dump(exclude={"type"}))
            out.append(res)
        return out

    async def cancel_all(self, detail: str = "SESSION_CLOSED") -> None:
        """Cancel everything queued (the session closed before the boundary)."""
        for bot in sorted({r.bot for r in self.queue}):
            ws = self.s.clients.get(bot)
            for res in self.cancel_for(bot, detail):
                if ws is not None:
                    await self.s._send(ws, res)

    # ── Strikes ───────────────────────────────────────────────────────

    async def on_tick(self, tick: int) -> list[PrimaryResult]:
        """Strike every due request (arrived before `tick`) of every product
        whose boundary `tick` is, in arrival order."""
        if not self.queue:
            return []
        out = []
        due_products = {name for name, p in self._products.items() if p.boundary(tick)}
        if not due_products:
            return []
        for req in [r for r in self.queue
                    if r.msg.product in due_products and r.arrival_tick < tick]:
            self.queue.remove(req)
            prod = self._products[req.msg.product]
            try:
                res = await prod.strike(req, tick)
            except Exception:                      # a product must not stop the tick
                logger.exception("primary strike failed: %s", req)
                prod.release(req)
                res = PrimaryResult(request_id=req.msg.request_id, ok=False,
                                    product=req.msg.product, action=req.msg.action,
                                    units=int(req.msg.units), strike_tick=int(tick),
                                    detail="STRIKE_FAILED")
            self.results.append((int(tick), req.bot, res))
            self.s._record_aux(type="primary_result", team_id=req.bot,
                               **res.model_dump(exclude={"type"}))
            ws = self.s.clients.get(req.bot)
            if ws is not None:
                await self.s._send(ws, res)
            out.append(res)
        return out
