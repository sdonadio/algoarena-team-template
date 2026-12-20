"""
sim/vol_bots.py — simulated participants for volatility weeks (M23 §23.7).

Re-exported by sim/bots.py (BOT_PRESETS):

* VXMarketMaker      ("vx_mm", house) — the in-process twin of
  trader/flow_bots.HouseVolDealer: quotes VX1/VX2 around the model fair with
  a 0.10-point half-spread skewed by its net vega, and the variance swaps in
  vol points around the seasoned strike with a 0.25-point half-spread.
* ShortVolCarry      ("short_vol_carry") — sells VX1 while the curve is in
  contango (fair above ARENA_VIX) for the roll; the intended casualty of the
  spike. Logs its vix_scan stress-point loss just before each event.
* TermStructureTrader ("vx_calendar") — a VX1/VX2 calendar against the
  curve's slope: short the back / long the front in a steep contango, the
  reverse in backwardation, flat in between.
* VarianceBuyer      ("variance_buyer") — buys variance ahead of a scheduled
  `earnings` on an ARENA10 member and holds it.

Network-free like every sim bot: they read the venue (books, marks, the
VolProductsEngine) directly and trade through the real order path.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sim.bots import SimBot, _snap

if TYPE_CHECKING:
    from sim.arena import HeadlessArena

FLAG = "vol_products_enabled"


def _vp(arena: "HeadlessArena") -> Any:
    vp = getattr(arena.server, "vol_products", None)
    return vp if vp is not None and vp.active else None


def vol_symbols(arena: "HeadlessArena") -> list[str]:
    """VX and variance-swap symbols listed on the bot's venue, book order."""
    srv = arena.server
    return [s for s in srv.books
            if srv.specs[s].params.get("vx") or srv.specs[s].asset_class == "varswap"]


class VXMarketMaker(SimBot):
    """House vol dealer: two-sided VX and variance-swap quotes."""

    preset = "vx_mm"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 50_000_000.0,
                 vx_half: float = 0.10, var_half: float = 0.25, quote_size: int = 5,
                 requote_every: int = 3, max_inventory: int = 60,
                 skew_per_vega: float = 0.00005, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.vx_half = vx_half
        self.var_half = var_half
        self.quote_size = quote_size
        self.requote_every = requote_every
        self.max_inventory = max_inventory
        self.skew_per_vega = skew_per_vega

    def _signed_vega(self, arena: "HeadlessArena") -> float:
        per: dict[str, float] = {}
        vp = _vp(arena)
        if vp is None:
            return 0.0
        vp.add_vega(per, self.portfolio.positions, self.portfolio)
        return per.get("ARENA10", 0.0)

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG) or _vp(arena) is None:
            return
        srv = arena.server
        if srv.tick % self.requote_every:
            return
        vega = self._signed_vega(arena)
        otype = "post_only" if arena.allows("post_only_allowed") else "limit"
        for sym in vol_symbols(arena):
            arena.cancel_all(self, sym)
            spec = srv.specs[sym]
            fair = arena.ref(sym)
            if fair <= 0:
                continue
            half = self.var_half if spec.asset_class == "varswap" else self.vx_half
            # long vega → shade both quotes down (sell more, buy less)
            centre = fair - self.skew_per_vega * vega
            tick = spec.tick_size
            bid = _snap(max(tick, centre - half), tick, down=True)
            ask = _snap(centre + half, tick, down=False)
            if ask <= bid:
                ask = round(bid + tick, 6)
            pos = self.position(sym)
            if pos < self.max_inventory:
                await arena.order(self, sym, "buy", self.quote_size, bid, otype)
            if pos > -self.max_inventory:
                await arena.order(self, sym, "sell", self.quote_size, ask, otype)


class ShortVolCarry(SimBot):
    """Sells VX1 in contango and holds it — paid the roll, wiped out by a
    spike. Logs (tick, position, VX1 mark, its vix_scan stress losses) every
    tick so the report can compare the spike loss with the scan."""

    preset = "short_vol_carry"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 400_000.0, contracts: int = 10,
                 symbol: str = "VX1", **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.contracts = contracts
        self.symbol = symbol
        self.log: list[dict[str, Any]] = []

    async def act(self, arena: "HeadlessArena") -> None:
        vp = _vp(arena)
        if not arena.allows(FLAG) or vp is None:
            return
        srv = arena.server
        sym = self.symbol
        t = srv.tick - srv.session_open_tick
        pos = self.position(sym)
        if sym in srv.books:
            d: dict = {}
            try:
                vp.requirement(self.portfolio, srv.specs, srv.ref_prices, detail=d)
            except Exception:
                d = {}
            self.log.append({"tick": t, "pos": pos, "mark": arena.ref(sym),
                             "vix": vp.vix, "losses": d.get("losses")})
            del self.log[:-3000]
        if sym not in srv.books or vp.vix is None:
            return
        fair = vp.vx_fair.get(sym, 0.0)
        if -pos < self.contracts and fair > vp.vix:          # contango: sell the roll
            bid = arena.best_bid(sym)
            if bid:
                await arena.order(self, sym, "sell", self.contracts + pos, bid, "ioc")


class TermStructureTrader(SimBot):
    """VX1/VX2 calendar against the slope (VX2 − VX1)."""

    preset = "vx_calendar"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 300_000.0, contracts: int = 4,
                 band: float = 0.6, act_every: int = 5, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.contracts = contracts
        self.band = band
        self.act_every = act_every
        self.trades: list[tuple[int, str, float]] = []

    async def act(self, arena: "HeadlessArena") -> None:
        vp = _vp(arena)
        if not arena.allows(FLAG) or vp is None:
            return
        srv = arena.server
        if srv.tick % self.act_every or "VX1" not in srv.books or "VX2" not in srv.books:
            return
        slope = arena.ref("VX2") - arena.ref("VX1")
        want = (-1 if slope > self.band else 1 if slope < -self.band else 0)
        if abs(slope) > self.band / 2 and want == 0:
            return                                        # hysteresis
        target2 = want * self.contracts                   # VX2 position
        for sym, target in (("VX2", target2), ("VX1", -target2)):
            gap = target - self.position(sym)
            if not gap:
                continue
            px = arena.best_ask(sym) if gap > 0 else arena.best_bid(sym)
            if px:
                await arena.order(self, sym, "buy" if gap > 0 else "sell", abs(gap),
                                  px, "ioc")
                self.trades.append((srv.tick - srv.session_open_tick, sym, slope))


class VarianceBuyer(SimBot):
    """Buys `contracts` of variance `lead` ticks before the first scheduled
    earnings on an ARENA10 member, and holds them."""

    preset = "variance_buyer"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 500_000.0, contracts: int = 20,
                 symbol: str = "VARSWAP_A10_21D", lead: int = 60, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.contracts = contracts
        self.symbol = symbol
        self.lead = lead
        self.fills: list[tuple[int, int, float]] = []

    def _earnings_tick(self, arena: "HeadlessArena") -> int | None:
        from plugins.securities.futures import INDEX_MEMBERS
        ticks = [ev.tick for ev in arena.server.calendar.events
                 if ev.kind == "earnings" and ev.symbol in INDEX_MEMBERS]
        return min(ticks) if ticks else None

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG) or _vp(arena) is None:
            return
        srv = arena.server
        sym = self.symbol
        if sym not in srv.books:
            return
        t = srv.tick - srv.session_open_tick
        due = self._earnings_tick(arena)
        if due is None or t < due - self.lead:
            return
        gap = self.contracts - self.position(sym)
        if gap <= 0:
            return
        ask = arena.best_ask(sym)
        if ask:
            before = self.position(sym)
            await arena.order(self, sym, "buy", gap, ask, "ioc")
            got = self.position(sym) - before
            if got:
                self.fills.append((t, got, ask))


#: Added to the field automatically when the week has vol_products_enabled.
VOL_POPULATION: list[tuple[str, dict]] = [
    ("vx_mm", {"team_id": "vx_mm"}),
    ("short_vol_carry", {"team_id": "short_vol_carry"}),
    ("vx_calendar", {"team_id": "vx_calendar"}),
    ("variance_buyer", {"team_id": "variance_buyer"}),
]
#: The vol dealer is the venue's furniture for the run (house bot).
VOL_HOUSE_IDS: tuple[str, ...] = ("vx_mm",)

VOL_PRESETS: dict[str, Any] = {
    "vx_mm": VXMarketMaker, "short_vol_carry": ShortVolCarry,
    "vx_calendar": TermStructureTrader, "variance_buyer": VarianceBuyer,
}

import sys as _sys  # noqa: E402

_bots = _sys.modules.get("sim.bots")
if _bots is not None and hasattr(_bots, "BOT_PRESETS"):
    _bots.BOT_PRESETS.update(VOL_PRESETS)
