"""
sim/hybrid_bots.py — simulated participants for hybrid weeks (M25 §25.7).

Re-exported by sim/bots.py (BOT_PRESETS, HYBRID_POPULATION):

* HybridDealer        ("hybrid_dealer", house) — the in-process twin of
  trader/flow_bots.HouseHybridDealer: quotes every convertible in price
  around the venue's model (instrument_mark clean) ∓ 0.25 points, skewed by
  its delta-adjusted inventory, and every preferred around its YTW mark.
* SimHouseConvertArb  ("house_convert_arb", house) — bids every convertible
  bookbuild and, once allocated, sells Δ × allocated shares of the
  underlying over `launch_hedge_ticks` (the launch pressure students can
  trade), then rebalances like ConvertArb.
* ConvertArb          ("convert_arb") — long convertibles, short Δ shares,
  rebalanced every 20 ticks: earns gamma, pays theta and credit carry.
* OutrightCBBuyer     ("cb_buyer") — buys convertibles and holds them
  unhedged (the PARTIAL readiness case).
* PreferredYieldBuyer ("pfd_buyer") — buys the preferred while its yield to
  worst beats a hurdle and holds it.

Network-free like every sim bot: they read the venue (books, marks) directly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sim.bots import SimBot, _snap

if TYPE_CHECKING:
    from sim.arena import HeadlessArena

FLAG = "hybrids_enabled"


def hybrid_symbols(arena: "HeadlessArena", cls: str | None = None) -> list[str]:
    """Convertibles / preferreds listed on the venue, book order."""
    srv = arena.server
    out = []
    for s in srv.books:
        ac = srv.specs[s].asset_class
        if ac in ("convertible", "preferred") and (cls is None or ac == cls):
            out.append(s)
    return out


def _mark(arena: "HeadlessArena", sym: str) -> dict:
    return (arena.server.market_state.marks or {}).get(sym) or {}


def _sweep(arena: "HeadlessArena", sym: str, side: str, frac: float) -> float | None:
    """An IOC limit `frac` through the touch (a hedge that must get done
    sweeps a few levels rather than wait at the best price)."""
    srv = arena.server
    tick = srv.specs[sym].tick_size
    if side == "sell":
        bid = arena.best_bid(sym)
        return _snap(bid * (1.0 - frac), tick, down=True) if bid else None
    ask = arena.best_ask(sym)
    return _snap(ask * (1.0 + frac), tick, down=False) if ask else None


def net_delta(bot: SimBot, arena: "HeadlessArena", und: str) -> float:
    """Shares-equivalent delta of the bot's convertibles on `und` plus its
    shares of `und`."""
    srv = arena.server
    total = float(bot.position(und))
    for sym in hybrid_symbols(arena, "convertible"):
        if srv.specs[sym].underlying == und:
            total += bot.position(sym) * float(_mark(arena, sym).get("delta_shares", 0.0))
    return total


class HybridDealer(SimBot):
    """House dealer in convertibles and preferreds (two-sided price quotes)."""

    preset = "hybrid_dealer"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 60_000_000.0, cb_size: int = 25,
                 pfd_size: int = 400, requote_every: int = 5, cb_half: float = 0.25,
                 pfd_half: float = 0.05, skew_pts_per_bond: float = 0.004,
                 max_bonds: int = 3000, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.cb_size, self.pfd_size = cb_size, pfd_size
        self.requote_every = requote_every
        self.cb_half, self.pfd_half = cb_half, pfd_half
        self.skew = skew_pts_per_bond
        self.max_bonds = max_bonds

    def ipo_indication(self, deal: dict, cash: float) -> None:
        return None

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        if srv.tick % self.requote_every:
            return
        otype = "post_only" if arena.allows("post_only_allowed") else "limit"
        for sym in hybrid_symbols(arena):
            arena.cancel_all(self, sym)
            m = _mark(arena, sym)
            if m.get("defaulted") or m.get("call_notice"):
                continue
            spec = srv.specs[sym]
            pos = self.position(sym)
            if spec.asset_class == "convertible":
                model, half, size = float(m.get("clean") or 0.0), self.cb_half, self.cb_size
                d = float(m.get("delta_shares", 0.0))
                inv = pos + (self.position(spec.underlying) / d if d > 1e-9 else 0.0)
                centre = model - self.skew * inv
                cap = self.max_bonds
            else:
                model, half, size = float(m.get("mark") or 0.0), self.pfd_half, self.pfd_size
                centre = model - 0.00005 * pos
                cap = self.max_bonds * 20
            if model <= 0:
                continue
            tick = spec.tick_size
            bid = _snap(max(tick, centre - half), tick, down=True)
            ask = _snap(centre + half, tick, down=False)
            if ask <= bid:
                ask = round(bid + tick, 6)
            if pos < cap:
                await arena.order(self, sym, "buy", size, bid, otype)
            if pos > -cap:
                await arena.order(self, sym, "sell", size, ask, otype)


class ConvertArb(SimBot):
    """Long convertibles, short Δ shares of each underlying, rebalanced
    every `rebalance_every` ticks. Samples its net delta every tick (the
    §25.13 band check) and logs every rebalance."""

    preset = "convert_arb"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 3_000_000.0, bonds: int = 300,
                 ipo_frac: float = 0.015, rebalance_every: int = 20, band: int = 200,
                 sweep: float = 0.004, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.sweep = sweep
        self.bonds = bonds
        self.ipo_frac = ipo_frac
        self.rebalance_every = rebalance_every
        self.band = band
        self.delta_log: list[tuple[int, str, float]] = []
        self.rebalances: list[dict] = []
        self.retry: set[str] = set()

    def ipo_indication(self, deal: dict, cash: float) -> tuple[int, float] | None:
        if deal.get("kind") != "convertible":
            return None
        _, hi = deal["offer_range"]
        qty = min(int(deal["shares"] * self.ipo_frac), int(cash * 0.6 / (hi * 10)))
        return (qty, hi) if qty > 0 else None

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        t = srv.tick - srv.session_open_tick
        for sym in hybrid_symbols(arena, "convertible"):
            m = _mark(arena, sym)
            if not m or m.get("call_notice"):
                continue
            pos = self.position(sym)
            if pos < self.bonds:
                ask = arena.best_ask(sym)
                if ask:
                    await arena.order(self, sym, "buy", min(50, self.bonds - pos), ask, "ioc")
        unds = {srv.specs[s].underlying for s in hybrid_symbols(arena, "convertible")}
        for und in sorted(unds):
            nd = net_delta(self, arena, und)
            self.delta_log.append((t, und, nd))
            due = t % self.rebalance_every == 0 or und in self.retry
            if not due or abs(nd) <= self.band / 4:
                self.retry.discard(und)
                continue
            side = "sell" if nd > 0 else "buy"
            px = _sweep(arena, und, side, self.sweep)
            qty = int(round(abs(nd)))
            if px:
                await arena.order(self, und, side, qty, px, "ioc")
                self.rebalances.append({"tick": t, "und": und, "side": side, "qty": qty,
                                        "before": nd})
            after = net_delta(self, arena, und)
            # Not (fully) done — the touch was empty or thin: try again next tick.
            if abs(after) > self.band / 4:
                self.retry.add(und)
            else:
                self.retry.discard(und)


class SimHouseConvertArb(ConvertArb):
    """House convert arb: a big bookbuild bid, then the launch hedge — Δ ×
    allocated shares sold in even clips over `launch_hedge_ticks` after
    pricing — then ConvertArb's rebalancing."""

    preset = "house_convert_arb"

    def __init__(self, team_id: str, cash: float = 30_000_000.0, ipo_frac: float = 0.30,
                 launch_hedge_ticks: int = 20, launch_sweep: float = 0.01,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, bonds=0, ipo_frac=ipo_frac, **kwargs)
        self.launch_sweep = launch_sweep
        self.launch_ticks = launch_hedge_ticks
        self.launches: dict[str, dict] = {}
        self.launch_sells: list[tuple[int, str, int]] = []

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        t = srv.tick - srv.session_open_tick
        st = srv.market_state.hybrids
        for sym, rec in (st.issuance if st is not None else {}).items():
            alloc = int((rec.get("allocations") or {}).get(self.team_id, 0))
            if not alloc or sym in self.launches:
                continue
            m = _mark(arena, sym)
            d = float(m.get("delta_shares", 0.0))
            if d <= 0:
                continue
            self.launches[sym] = {"start": t, "und": rec["underlying"],
                                  "pos0": self.position(rec["underlying"]),
                                  "target": int(round(d * alloc)), "sold": 0,
                                  "alloc": alloc, "delta_shares": d}
        busy = set()
        for sym, L in self.launches.items():
            und = L["und"]
            L["sold"] = max(0, L["pos0"] - self.position(und))
            left = L["target"] - L["sold"]
            done_ticks = t - L["start"]
            if done_ticks > self.launch_ticks:
                continue
            arena.cancel_all(self, und)
            if left <= 0 or done_ticks == self.launch_ticks:
                continue
            busy.add(und)
            clip = -(-left // max(1, self.launch_ticks - done_ticks))
            px = _sweep(arena, und, "sell", self.launch_sweep)
            if px:
                await arena.order(self, und, "sell", clip, px, "ioc")
            else:
                # No bid to hit: offer under the mark (resting) — the
                # launch pressure is the stock's offers stacking up.
                tick = srv.specs[und].tick_size
                await arena.order(self, und, "sell", clip,
                                  _snap(arena.ref(und) * (1.0 - self.launch_sweep / 3), tick,
                                        down=True), "limit")
            now = max(0, L["pos0"] - self.position(und))
            if now > L["sold"]:
                self.launch_sells.append((t, und, now - L["sold"]))
                L["sold"] = now
        if t % self.rebalance_every:
            return
        unds = {srv.specs[s].underlying for s in hybrid_symbols(arena, "convertible")}
        for und in sorted(unds - busy):
            nd = net_delta(self, arena, und)
            self.delta_log.append((t, und, nd))
            if abs(nd) <= self.band:
                continue
            side = "sell" if nd > 0 else "buy"
            px = _sweep(arena, und, side, self.sweep)
            if px:
                await arena.order(self, und, side, int(round(abs(nd))), px, "ioc")


class OutrightCBBuyer(SimBot):
    """Buys convertibles (the bookbuild and the book) and holds them unhedged."""

    preset = "cb_buyer"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 2_000_000.0, bonds: int = 100,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.bonds = bonds

    def ipo_indication(self, deal: dict, cash: float) -> tuple[int, float] | None:
        if deal.get("kind") != "convertible":
            return None
        lo, hi = deal["offer_range"]
        qty = min(self.bonds * 2, int(cash * 0.5 / (hi * 10)))
        return (qty, (lo + hi) / 2) if qty > 0 else None

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG) or arena.server.tick % 7:
            return
        for sym in hybrid_symbols(arena, "convertible"):
            if self.position(sym) < self.bonds and not _mark(arena, sym).get("call_notice"):
                ask = arena.best_ask(sym)
                if ask:
                    await arena.order(self, sym, "buy", min(20, self.bonds - self.position(sym)),
                                      ask, "ioc")


class PreferredYieldBuyer(SimBot):
    """Buys the preferred while its yield to worst beats `hurdle`."""

    preset = "pfd_buyer"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 1_000_000.0, shares: int = 3000,
                 hurdle: float = 0.06, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.shares = shares
        self.hurdle = hurdle

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG) or arena.server.tick % 11:
            return
        for sym in hybrid_symbols(arena, "preferred"):
            m = _mark(arena, sym)
            if m.get("defaulted") or float(m.get("yield", 0.0)) < self.hurdle:
                continue
            if self.position(sym) < self.shares:
                ask = arena.best_ask(sym)
                if ask:
                    await arena.order(self, sym, "buy", min(200, self.shares - self.position(sym)),
                                      ask, "ioc")


#: Added to the field automatically when the week has hybrids_enabled.
HYBRID_POPULATION: list[tuple[str, dict]] = [
    ("hybrid_dealer", {"team_id": "house_hybrid_dealer"}),
    ("house_convert_arb", {"team_id": "house_convert_arb"}),
    ("convert_arb", {"team_id": "convert_arb"}),
    ("cb_buyer", {"team_id": "cb_buyer"}),
    ("pfd_buyer", {"team_id": "pfd_buyer"}),
    # The cash-equity side of the convert desks: a deep market maker in the
    # convertibles' underlyings, so a launch hedge and the delta hedges have
    # bids to hit (the default makers stop at 300 shares of inventory).
    ("passive_mm", {"team_id": "house_stock_mm", "symbols": ["NVDA", "TSLA", "AMD"],
                    "cash": 30_000_000.0, "max_inventory": 15000, "quote_size": 150,
                    "skew": 0.5, "half_spread": 0.002}),
]
#: The dealer, the launch hedger and the stock maker are the venue's
#: furniture for the run.
HYBRID_HOUSE_IDS: tuple[str, ...] = ("house_hybrid_dealer", "house_convert_arb",
                                     "house_stock_mm")

HYBRID_PRESETS: dict[str, Any] = {
    "hybrid_dealer": HybridDealer, "house_convert_arb": SimHouseConvertArb,
    "convert_arb": ConvertArb, "cb_buyer": OutrightCBBuyer, "pfd_buyer": PreferredYieldBuyer,
}

import sys as _sys  # noqa: E402

_bots = _sys.modules.get("sim.bots")
if _bots is not None and hasattr(_bots, "BOT_PRESETS"):
    _bots.BOT_PRESETS.update(HYBRID_PRESETS)
