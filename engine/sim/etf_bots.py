"""
sim/etf_bots.py — simulated participants for ETF weeks (M22 §22.4, §22.6).

Re-exported by sim/bots.py (BOT_PRESETS, ETF_POPULATION):

* ETFArbBot  ("etf_arb", house AP ``house_ap``) — the in-process twin of
  trader/flow_bots.HouseAP. Quotes every ETF two-sided around its iNAV,
  skewed by its inventory against its seed stock (that skew IS the premium
  a one-sided flow opens), and when |premium| > band + ETF_ARB_EDGE_BP
  trades the cheap side and creates / redeems at the next strike: rich →
  buy the basket, create, the new shares restock the ask; cheap → redeem
  its excess shares and sell the basket — but only if the redemption pays
  at the members' BOOK bids (§22.7: in a stressed bond market it does not,
  and the discount persists).
* ETFFlow    ("etf_flow", house ``house_etf_flow``) — small random market
  orders on every ETF (the baseline) and the scenario / teacher ``etf_flow``
  bursts (a model-portfolio rebalance) as marketable IOC orders.
* StudentAP  ("student_ap") — a plain (non-house) participant that, once
  granted AP status, creates through the endpoint when the premium is wide
  (the firm-week variant of the acceptance run).

Network-free like every sim bot: they read the venue (books, the ETF
engine) directly and send PrimaryOrder through the real endpoint.
"""

from __future__ import annotations

import math
import random
from typing import TYPE_CHECKING, Any

import exchange.config as config
from shared.messages import PrimaryOrder
from sim.bots import SimBot, _snap

if TYPE_CHECKING:
    from sim.arena import HeadlessArena

FLAG = "etfs_enabled"


def etf_symbols(arena: "HeadlessArena") -> list[str]:
    srv = arena.server
    return [s for s in srv.books if srv.specs[s].asset_class == "etf"]


def basket_bid_value(srv: Any, sym: str, units: int = 1) -> float | None:
    """What `units` CUs' basket fetches at the members' best BIDS, after the
    taker fee (bonds dirty: the buyer pays accrued). None without a bid."""
    import exchange.instruments as instruments
    f = srv.etfs.funds[sym]
    total = 0.0
    for m, q in f.basket.items():
        bid = srv.books[m].best_bid() if m in srv.books else None
        if bid is None:
            return None
        total += instruments.fill_cash(srv.specs[m], bid, int(q) * units)
    return total * (1.0 - config.TAKER_FEE_RATE)


def basket_ask_cost(srv: Any, sym: str, units: int = 1) -> float | None:
    """What `units` CUs' basket costs at the members' best ASKS, with fee."""
    import exchange.instruments as instruments
    f = srv.etfs.funds[sym]
    total = 0.0
    for m, q in f.basket.items():
        ask = srv.books[m].best_ask() if m in srv.books else None
        if ask is None:
            return None
        total += instruments.fill_cash(srv.specs[m], ask, int(q) * units)
    return total * (1.0 + config.TAKER_FEE_RATE)


def redemption_value(srv: Any, sym: str) -> float | None:
    """Per ETF share, what redeeming one CU and selling its basket at the
    members' bids fetches (taker fee, cash component and creation fee in).
    None without bids."""
    f = srv.etfs.funds[sym]
    bids = basket_bid_value(srv, sym, 1)
    if bids is None:
        return None
    cash_comp = f.cu_shares * (srv.etfs.inav(sym) - srv.etfs.basket_ps(f))
    return (bids + cash_comp - f.creation_fee) / f.cu_shares


def creation_cost(srv: Any, sym: str) -> float | None:
    """Per ETF share, what buying one CU's basket at the asks and creating
    costs (taker fee, cash component and creation fee in)."""
    f = srv.etfs.funds[sym]
    cost = basket_ask_cost(srv, sym, 1)
    if cost is None:
        return None
    cash_comp = f.cu_shares * (srv.etfs.inav(sym) - srv.etfs.basket_ps(f))
    return (cost + cash_comp + f.creation_fee) / f.cu_shares


def redeem_profit(srv: Any, sym: str, units: int = 1) -> float | None:
    """The redemption arbitrage per `units` CUs at the books: buy the shares
    at the ETF ask, redeem, sell the basket at the members' bids (fees and
    the creation fee in). None without a two-sided market."""
    f = srv.etfs.funds[sym]
    ask = srv.books[sym].best_ask()
    bids = basket_bid_value(srv, sym, units)
    if ask is None or bids is None:
        return None
    inav = srv.etfs.inav(sym)
    cash_comp = units * f.cu_shares * (inav - srv.etfs.basket_ps(f))
    cost = units * f.cu_shares * ask * (1.0 + config.TAKER_FEE_RATE)
    return bids + cash_comp - cost - units * f.creation_fee


def create_profit(srv: Any, sym: str, units: int = 1) -> float | None:
    """The creation arbitrage per `units` CUs: buy the basket at asks,
    create, sell the shares at the ETF bid."""
    f = srv.etfs.funds[sym]
    bid = srv.books[sym].best_bid()
    cost = basket_ask_cost(srv, sym, units)
    if bid is None or cost is None:
        return None
    inav = srv.etfs.inav(sym)
    cash_comp = units * f.cu_shares * (inav - srv.etfs.basket_ps(f))
    sale = units * f.cu_shares * bid * (1.0 - config.TAKER_FEE_RATE)
    return sale - cost - cash_comp - units * f.creation_fee


class ETFArbBot(SimBot):
    """The house authorized participant (see the module docstring).

    Rich (premium > band + edge, the AP short its seed stock): it buys the
    basket at the asks a slice per tick (`buy_per_tick` shares of each
    member) and, on the last tick before a strike boundary, creates every
    full CU it holds (≤ max_units). Cheap (discount beyond band + edge, the
    AP long): it redeems its excess shares when buying the ETF at the ask,
    redeeming and selling the basket at the members' bids pays
    (redeem_profit > 0), then sells the basket it receives.
    """

    preset = "etf_arb"
    role = "broker"

    def __init__(self, team_id: str = "house_ap", cash: float = 50_000_000.0,
                 half_bp: float = 5.0, quote_cu: dict[str, float] | None = None,
                 skew_bp_per_cu: dict[str, float] | None = None,
                 max_skew_bp: float = 900.0, requote_every: int = 1,
                 buy_per_tick: int = 20, margin_bp: float = 3.0,
                 basket_stock_cu: dict[str, int] | None = None,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.half_bp = half_bp
        self.quote_cu = {"ARENA10_ETF": 1.0, "SEMI_ETF": 1.0, "UST_ETF": 10.0,
                         "CORP_ETF": 10.0, **(quote_cu or {})}
        self.skew_bp_per_cu = {"ARENA10_ETF": 12.0, "SEMI_ETF": 12.0,
                               "UST_ETF": 1.0, "CORP_ETF": 1.0,
                               **(skew_bp_per_cu or {})}
        self.max_skew_bp = max_skew_bp
        self.requote_every = requote_every
        self.buy_per_tick = buy_per_tick
        self.margin_bp = margin_bp
        # The AP's own basket inventory (its hedge book), in CUs: bought at
        # the marks at its first tick, so it can create at once and restock
        # slowly — the sim's equity books are far too thin for a 1,000-share
        # basket per CU in one go.
        self.basket_stock_cu = {"ARENA10_ETF": 30, "SEMI_ETF": 30,
                                **(basket_stock_cu or {})}
        self.stock: dict[str, int] = {}            # member → target stock
        self.target: dict[str, int] = {}
        self.log: list[dict[str, Any]] = []        # every arb decision
        self._pending: dict[str, int] = {}         # sym → strike tick awaited
        self._building: dict[str, int] = {}        # sym → CUs of basket wanted
        self._seq = 0

    def _endow(self, arena: "HeadlessArena") -> None:
        """Buy the starting basket stock at the marks (cash for shares, no
        venue trade — the house AP arrives with its hedge book)."""
        srv = arena.server
        p = self.portfolio
        for sym, cus in self.basket_stock_cu.items():
            f = srv.etfs.funds.get(sym)
            if f is None:
                continue
            for m, q in f.basket.items():
                n = int(q) * int(cus)
                px = float(srv.ref_prices.get(m) or 0.0)
                if n <= 0 or px <= 0:
                    continue
                p._book_signed_fill(m, px, +n, srv.specs[m].multiplier)
                p.cash -= n * px * srv.specs[m].multiplier
                self.stock[m] = self.stock.get(m, 0) + n
        self.stock.setdefault("_", 0)

    async def _restock(self, arena: "HeadlessArena") -> None:
        """Rebuild the basket stock a slice per tick, only at asks within
        `restock_bp` of the mark (never chasing a thin book)."""
        srv = arena.server
        for m, want in self.stock.items():
            if m == "_" or m not in srv.books:
                continue
            need = want - self.position(m) + srv.encumbrances.encumbered(self.team_id, m)
            ask = srv.books[m].best_ask()
            mark = srv.ref_prices.get(m) or 0.0
            if need > 0 and ask is not None and mark and ask <= mark * 1.0010:
                await arena.order(self, m, "buy", min(need, self.buy_per_tick), ask, "ioc")

    def _skew_bp(self, sym: str, cu: int) -> float:
        dev = (self.position(sym) - self.target.get(sym, 0)) / float(cu)
        k = float(self.skew_bp_per_cu.get(sym, 1.0))
        return max(-self.max_skew_bp, min(self.max_skew_bp, -k * dev))

    async def _primary(self, arena: "HeadlessArena", sym: str, action: str,
                       units: int) -> None:
        srv = arena.server
        self._seq += 1
        await srv.primary.handle(self.client, PrimaryOrder(
            product=sym, action=action, units=int(units),
            request_id=f"{self.team_id}-{self._seq}"), self.team_id)
        n = srv.etfs.strike_ticks
        self._pending[sym] = (srv.tick // n + 1) * n

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        eng = srv.etfs
        if not eng.active:
            return
        if not self.stock:
            self._endow(arena)
        for sym in etf_symbols(arena):
            f = eng.funds.get(sym)
            if f is None or f.unplaced:
                continue
            self.target.setdefault(sym, self.position(sym))
            inav = eng.inav(sym)
            if inav <= 0:
                continue
            if sym in self._pending and srv.tick >= self._pending[sym]:
                self._pending.pop(sym, None)
                await self._unload_members(arena, sym)
            await self._arb(arena, sym, f)
            if srv.tick % self.requote_every == 0:
                await self._quote(arena, sym, f, inav)
        if srv.tick % 5 == 0:
            await self._restock(arena)

    async def _quote(self, arena: "HeadlessArena", sym: str, f: Any,
                     inav: float) -> None:
        srv = arena.server
        arena.cancel_all(self, sym)
        tick = srv.specs[sym].tick_size
        centre = inav * (1.0 + self._skew_bp(sym, f.cu_shares) * 1e-4)
        half = max(tick, inav * self.half_bp * 1e-4)
        lo, hi = centre - half, centre + half
        dev_cu = (self.position(sym) - self.target.get(sym, 0)) / f.cu_shares
        m = inav * self.margin_bp * 1e-4
        if dev_cu > 0.5:
            # Long: never offer the shares below what redeeming them and
            # selling the basket at the members' bids fetches (§22.7 — in a
            # stressed bond market that value sits well under the model
            # iNAV, so the discount stays where no redemption pays).
            r = redemption_value(srv, sym)
            if r is not None:
                hi = max(hi, r + m)
        bid = _snap(lo, tick, down=True)
        ask = _snap(hi, tick, down=False)
        if ask <= bid:
            ask = round(bid + tick, 6)
        size = max(1, int(self.quote_cu.get(sym, 1.0) * f.cu_shares))
        otype = "post_only" if arena.allows("post_only_allowed") else "limit"
        while size > 0:
            q = min(size, config.MAX_ORDER_SIZE)
            await arena.order(self, sym, "buy", q, bid, otype)
            await arena.order(self, sym, "sell", q, ask, otype)
            size -= q

    async def _arb(self, arena: "HeadlessArena", sym: str, f: Any) -> None:
        srv, eng = arena.server, arena.server.etfs
        if sym in self._pending:
            return
        n = eng.strike_ticks
        prem = eng.premium(sym)
        band = eng.band(sym)
        edge = eng.arb_edge_bp
        dev_cu = (self.position(sym) - self.target.get(sym, 0)) / f.cu_shares
        t = srv.tick - srv.session_open_tick
        if prem > band + edge and dev_cu < -0.5:
            want = int(min(eng.max_units, max(1, round(-dev_cu))))
            if self._building.get(sym, 0) < want:
                self.log.append({"t": t, "symbol": sym, "side": "create",
                                 "premium_bp": round(prem, 2),
                                 "band_bp": round(band, 2), "units": want,
                                 "book_profit": create_profit(srv, sym, 1)})
            self._building[sym] = max(self._building.get(sym, 0), want)
        if self._building.get(sym):
            await self._buy_basket(arena, sym, f, self._building[sym])
            have = min(self.position(m) // q for m, q in f.basket.items())
            if have >= self._building[sym] or (srv.tick % n == n - 1 and have >= 1):
                units = int(min(have, self._building[sym], eng.max_units))
                self._building.pop(sym, None)
                await self._primary(arena, sym, "create", units)
            return
        if prem < -(band + edge) and dev_cu > 0.5:
            units = int(min(eng.max_units, max(1, round(dev_cu))))
            profit = redeem_profit(srv, sym, units)
            self.log.append({"t": t, "symbol": sym, "side": "redeem",
                             "premium_bp": round(prem, 2), "band_bp": round(band, 2),
                             "units": units, "book_profit": profit})
            if profit is None or profit <= 0:
                return                    # §22.7: it does not pay at the bids
            await self._primary(arena, sym, "redeem", units)

    async def _buy_basket(self, arena: "HeadlessArena", sym: str, f: Any,
                          units: int) -> None:
        """One tick's slice of the basket (at most buy_per_tick per member)."""
        srv = arena.server
        for m, q in f.basket.items():
            need = int(q) * units - self.position(m)
            n = min(need, self.buy_per_tick, config.MAX_ORDER_SIZE)
            ask = srv.books[m].best_ask()
            if n > 0 and ask is not None:
                await arena.order(self, m, "buy", n, ask * 1.002, "ioc")

    async def _unload_members(self, arena: "HeadlessArena", sym: str) -> None:
        """After a strike: sell any basket left over (IOC at the bids)."""
        srv = arena.server
        f = srv.etfs.funds[sym]
        for m in f.basket:
            pos = self.position(m) - srv.encumbrances.encumbered(self.team_id, m)
            while pos > 0:
                bid = srv.books[m].best_bid()
                if bid is None:
                    break
                n = min(pos, config.MAX_ORDER_SIZE)
                before = self.position(m)
                await arena.order(self, m, "sell", n, bid * 0.99, "ioc")
                sold = before - self.position(m)
                if sold <= 0:
                    break
                pos -= sold


class ETFFlow(SimBot):
    """House ETF flow: a random baseline plus etf_flow bursts."""

    preset = "etf_flow"
    role = "trader"

    def __init__(self, team_id: str = "house_etf_flow", cash: float = 20_000_000.0,
                 baseline_prob: float = 0.15, baseline_max: int = 40,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.baseline_prob = baseline_prob
        self.baseline_max = baseline_max
        self.rng = random.Random(2622)
        self.done: dict[str, float] = {}          # burst notional executed

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        eng = srv.etfs
        if not eng.active:
            return
        for sym in etf_symbols(arena):
            if self.rng.random() < self.baseline_prob:
                side = "buy" if self.rng.random() < 0.5 else "sell"
                await self._take(arena, sym, side, self.rng.randint(1, self.baseline_max))
        for fl in eng.active_flows():
            sym = fl["symbol"]
            px = arena.mid(sym) or eng.inav(sym)
            if px <= 0:
                continue
            qty = int(round(fl["per_tick"] / px))
            key = f"{sym}:{fl['start']}"
            before = self.position(sym)
            await self._take(arena, sym, fl["side"], qty)
            self.done[key] = self.done.get(key, 0.0) + abs(self.position(sym) - before) * px

    async def _take(self, arena: "HeadlessArena", sym: str, side: str, qty: int) -> None:
        srv = arena.server
        book = srv.books[sym]
        while qty > 0:
            px = book.best_ask() if side == "buy" else book.best_bid()
            if px is None:
                return
            n = min(qty, config.MAX_ORDER_SIZE)
            lim = px * (1.05 if side == "buy" else 0.95)
            await arena.order(self, sym, side, n, lim, "ioc")
            qty -= n


class StudentAP(SimBot):
    """A student seat the teacher grants AP status (firm-week variant):
    when ARENA10_ETF trades more than `edge_bp` over its band it buys one
    CU's basket and creates; it records every PrimaryResult it receives."""

    preset = "student_ap"
    role = "trader"

    def __init__(self, team_id: str = "student_ap", cash: float = 2_000_000.0,
                 symbol: str = "ARENA10_ETF", every: int = 20, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.symbol = symbol
        self.every = every
        self._seq = 0
        self.sent: list[str] = []

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        eng = srv.etfs
        if not eng.active or not eng.is_ap(self.team_id) or srv.tick % self.every != 7:
            return
        f = eng.funds.get(self.symbol)
        if f is None:
            return
        if not all(self.position(m) >= q for m, q in f.basket.items()):
            for m, q in f.basket.items():
                need = q - self.position(m)
                ask = srv.books[m].best_ask()
                if need > 0 and ask is not None:
                    await arena.order(self, m, "buy", need, ask * 1.01, "ioc")
        if all(self.position(m) - srv.encumbrances.encumbered(self.team_id, m) >= q
               for m, q in f.basket.items()):
            self._seq += 1
            rid = f"{self.team_id}-{self._seq}"
            self.sent.append(rid)
            await srv.primary.handle(self.client, PrimaryOrder(
                product=self.symbol, action="create", units=1, request_id=rid),
                self.team_id)


#: Added to the field automatically when the week has etfs_enabled.
ETF_POPULATION: list[tuple[str, dict]] = [
    ("etf_arb", {"team_id": "house_ap"}),
    ("etf_flow", {"team_id": "house_etf_flow"}),
]
#: Both are the venue's furniture for the run (house bots).
ETF_HOUSE_IDS: tuple[str, ...] = ("house_ap", "house_etf_flow")

ETF_PRESETS: dict[str, Any] = {"etf_arb": ETFArbBot, "etf_flow": ETFFlow,
                               "student_ap": StudentAP}

import sys as _sys  # noqa: E402

_bots = _sys.modules.get("sim.bots")
if _bots is not None and hasattr(_bots, "BOT_PRESETS"):
    _bots.BOT_PRESETS.update(ETF_PRESETS)
