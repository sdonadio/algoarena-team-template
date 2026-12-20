"""
sim/funding_bots.py — simulated participants for funding weeks (M24 §24.9).

Re-exported by sim/bots.py (BOT_PRESETS, FUNDING_POPULATION):

House (the venue's furniture, ids appended to HOUSE_TEAM_IDS for the run):

* CentralBank   ("central_bank", ``house_cb``) — the corridor (§24.3): two
  standing orders on REPO_GC_ON refreshed every tick, LEND (sell) at the
  standing repo facility SRF = p + 25 bp and BORROW (buy) at the reverse
  repo rate RRP = p − 5 bp, each `size` contracts (it borrows against its
  off-venue Treasuries). The twin of trader/flow_bots.HouseCentralBank.
* HouseMMFDesk  ("mmf_desk", ``house_mmf``) — the fund's repo desk: offers
  the fund's spare cash on REPO_GC_ON at GC (p + gc_spread), and in the last
  ticks of each day places what nobody took at the RRP (the central bank's
  bid) — the fund's cash is always lent overnight.
* MMFInvestor   ("mmf_investor", ``house_mmf_inv_1..8``) — institutional
  holders seeded with the fund's shares; each redeems `redeem_frac` of its
  holding through the primary endpoint once the shadow NAV falls below its
  trigger (spread evenly over [0.9960, 0.9990]): the run.

Students' strategies (the acceptance cast):

* RepoFunder     ("repo_funder") — a levered Treasury long financed
  overnight: buys bonds, repos them (GC, or the special when it is cheaper
  for UST10Y), buys more with the cash, and re-borrows after each maturity.
* BasisTradeHF   ("basis_trade_hf") — long UST10Y / short ZN, financed ON
  at GC; leverage near the repo limit, so a liquidity_crisis (haircuts and
  GC up at once) brings margin calls — topped up with cash or defaulted.
* SqueezedShort  ("squeezed_short") — short UST10Y with no special cover:
  it pays the specialness charge.
* CoveredShort   ("covered_short") — short UST10Y covered by lending cash
  in special repo against it (borrowing the bond): pays no charge.
* BreakevenTrader ("breakeven_trader") — long TIPS10Y / short UST10Y
  DV01-matched (≈ 1.1746 UST per TIPS): a pure breakeven position.
* MMFHolder      ("mmf_holder") — parks its cash in the MMF and stays.

Network-free like every sim bot: they read the venue (books, the engines)
directly and send orders / PrimaryOrders through the real entry points.
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

import exchange.config as config
import plugins.instruments.repo as rp
from shared.messages import PrimaryOrder
from sim.bots import SimBot

if TYPE_CHECKING:
    from sim.arena import HeadlessArena

FLAG = "funding_enabled"


def _repo(arena: "HeadlessArena") -> Any:
    return getattr(arena.server, "repo", None)


def _corridor(arena: "HeadlessArena") -> tuple[float, float, float] | None:
    """(RRP, GC, SRF) in percent, snapped INSIDE the corridor to the 1 bp grid."""
    eng = _repo(arena)
    if eng is None or not eng.active:
        return None
    pub = eng.public()
    rrp = math.ceil(pub["rrp"] * 100 - 1e-6) / 100
    srf = math.floor(pub["srf"] * 100 + 1e-6) / 100
    gc = round(pub["gc"], 2)
    return rrp, min(max(gc, rrp), srf), srf


class CentralBank(SimBot):
    """House central bank: the corridor's two standing orders."""

    preset = "central_bank"
    role = "broker"

    def __init__(self, team_id: str = "house_cb", cash: float = 0.0,
                 size: int = 400, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.size = size
        self._last: tuple[float, float] | None = None

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        c = _corridor(arena)
        if c is None or rp.GC_ON not in arena.server.books:
            return
        rrp, _gc, srf = c
        book = arena.server.books[rp.GC_ON]
        mine_bid = book.open_quantity(self.team_id, "buy", lambda t: t)
        mine_ask = book.open_quantity(self.team_id, "sell", lambda t: t)
        if self._last == (rrp, srf) and mine_bid >= self.size // 2 and mine_ask >= self.size // 2:
            return
        arena.cancel_all(self, rp.GC_ON)
        self._last = (rrp, srf)
        await arena.order(self, rp.GC_ON, "buy", self.size, rrp)     # RRP: it borrows
        await arena.order(self, rp.GC_ON, "sell", self.size, srf)    # SRF: it lends


class HouseMMFDesk(SimBot):
    """The house MMF's repo desk (its seat IS the fund's book)."""

    preset = "mmf_desk"
    role = "broker"

    def __init__(self, team_id: str = "house_mmf", cash: float = 0.0,
                 every: int = 10, buffer: float = 2_000_000.0, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.every = every
        self.buffer = buffer

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        mmf = getattr(srv, "mmf", None)
        if mmf is None or not mmf.active or not mmf.fund.seeded:
            return
        c = _corridor(arena)
        if c is None or rp.GC_ON not in srv.books:
            return
        rrp, gc, _srf = c
        tpd = max(1, int(config.TICKS_PER_DAY))
        st = int(srv.tick) - int(srv.session_open_tick)
        late = st % tpd >= tpd - 3
        if st % self.every and not late:
            return
        arena.cancel_all(self, rp.GC_ON)
        spare = int((mmf.fund_cash() - self.buffer) // rp.CONTRACT)
        if spare <= 0:
            return
        if late:
            await arena.order(self, rp.GC_ON, "sell", min(spare, config.MAX_ORDER_SIZE),
                              rrp, "ioc")
        else:
            await arena.order(self, rp.GC_ON, "sell", min(spare, config.MAX_ORDER_SIZE), gc)


class MMFInvestor(SimBot):
    """A house institutional MMF holder with a run trigger."""

    preset = "mmf_investor"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 0.0, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.redeemed_at: float | None = None
        self.redeem_tick: int | None = None
        self.trigger: float | None = None

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG) or self.redeemed_at is not None:
            return
        srv = arena.server
        mmf = getattr(srv, "mmf", None)
        if mmf is None or not mmf.active or not mmf.fund.seeded:
            return
        if self.trigger is None:
            self.trigger = mmf.triggers().get(self.team_id)
        held = self.position("MMF")
        if self.trigger is None or held <= 0 or mmf.fund.shadow >= self.trigger:
            return
        frac = float(mmf.cfg.get("redeem_frac", 0.5))
        amount = math.floor(held * frac * mmf.fund.nav)
        if amount <= 0:
            return
        self.redeemed_at = mmf.fund.shadow
        self.redeem_tick = int(srv.tick) - int(srv.session_open_tick)
        await srv.primary.handle(self.client, PrimaryOrder(
            product="MMF", action="redeem_cash", amount=float(amount),
            request_id=f"{self.team_id}-run"), self.team_id)


class MMFHolder(SimBot):
    """Parks cash in the MMF at the first boundary and stays (the stayer)."""

    preset = "mmf_holder"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 5_000_000.0,
                 frac: float = 0.8, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.frac = frac
        self.sent = False

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG) or self.sent:
            return
        srv = arena.server
        mmf = getattr(srv, "mmf", None)
        if mmf is None or not mmf.active or not mmf.fund.seeded:
            return
        self.sent = True
        await srv.primary.handle(self.client, PrimaryOrder(
            product="MMF", action="subscribe",
            amount=float(math.floor(self.portfolio.cash * self.frac)),
            request_id=f"{self.team_id}-sub"), self.team_id)


class FundingDealer(SimBot):
    """House bond dealer of a funding week (§24.9 HouseBondDealer): a
    primary dealer's stock of the Treasuries and TIPS (issued by the engine
    at the model price on its first tick), quoted two-sided in size around
    the MODEL; bills and CP too, the CP bid ×3 wider once a credit_cycle
    fired or its issuer defaulted."""

    preset = "funding_dealer"
    role = "broker"

    STOCK = {"UST2Y": 15000, "UST5Y": 15000, "UST10Y": 20000, "UST30Y": 10000,
             "TIPS10Y": 8000}

    def __init__(self, team_id: str = "house_bond_dealer", cash: float = 120_000_000.0,
                 half_bp: float = 1.0, size: int = 150, every: int = 3,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.half_bp = half_bp
        self.size = size
        self.every = every
        self.stocked = False

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        eng = _repo(arena)
        if eng is None or not eng.active:
            return
        if not self.stocked:
            self.stocked = True
            for sym, q in self.STOCK.items():
                eng.issue(self.team_id, sym, q)
        if srv.tick % self.every:
            return
        from sim.bots import _snap
        marks = srv.market_state.marks
        otype = "post_only" if arena.allows("post_only_allowed") else "limit"
        cal = getattr(srv, "calendar", None)
        cycle = any(getattr(e, "kind", "") == "credit_cycle" and getattr(e, "fired", False)
                    for e in (getattr(cal, "events", None) or ()))
        for sym in list(self.STOCK) + ["TBILL_1M", "TBILL_3M", "CP_CORP_D_1M"]:
            if sym not in srv.books:
                continue
            m = marks.get(sym) or {}
            model = float(srv.registry.prices.get(sym) or 0.0)
            if model <= 0 or m.get("defaulted"):
                arena.cancel_all(self, sym)
                continue
            arena.cancel_all(self, sym)
            spec = srv.specs[sym]
            dv01 = max(float(m.get("dv01", 0.0)), 0.002)
            half = max(spec.tick_size, dv01 * self.half_bp)
            bid_half = half * (3.0 if sym.startswith("CP_") and (cycle or sym in srv.market_state.defaults) else 1.0)
            bid = _snap(model - bid_half, spec.tick_size, down=True)
            ask = _snap(model + half, spec.tick_size, down=False)
            if ask <= bid:
                ask = round(bid + spec.tick_size, 6)
            await arena.order(self, sym, "buy", self.size, bid, otype)
            if self.position(sym) > 0:
                await arena.order(self, sym, "sell", min(self.size, self.position(sym)), ask, otype)


class _RepoUser(SimBot):
    """Shared helpers: lift a repo offer / hit a bid as IOC."""

    async def borrow(self, arena: "HeadlessArena", symbol: str, qty: int) -> None:
        book = arena.server.books.get(symbol)
        ask = book.best_ask() if book is not None else None
        if ask is None or qty <= 0:
            return
        await arena.order(self, symbol, "buy", min(qty, config.MAX_ORDER_SIZE), ask, "ioc")

    def free_collateral(self, arena: "HeadlessArena", symbol: str) -> int:
        eng = _repo(arena)
        if eng is None:
            return 0
        return int(eng.available_value(self.team_id, symbol) // rp.CONTRACT)

    async def buy_bonds(self, arena: "HeadlessArena", sym: str, budget: float,
                        cap: int) -> None:
        srv = arena.server
        book = srv.books.get(sym)
        ask = book.best_ask() if book is not None else None
        if ask is None:
            return
        import exchange.instruments as instruments
        unit = instruments.fill_cash(srv.specs[sym], ask, 1) * (1.0 + config.TAKER_FEE_RATE)
        q = min(cap - self.position(sym), int(budget // unit) if unit > 0 else 0)
        if q > 0:
            await arena.order(self, sym, "buy", q, ask, "ioc")


class RepoFunder(_RepoUser):
    """A levered Treasury long financed overnight in repo."""

    preset = "repo_funder"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 3_000_000.0,
                 bonds: tuple[str, ...] = ("UST5Y", "UST10Y"), cap: int = 1800,
                 every: int = 6, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.bonds = bonds
        self.cap = cap
        self.every = every
        self.special_used = 0

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        if srv.tick % self.every:
            return
        p = self.portfolio
        for sym in self.bonds:
            if p.cash > 400_000:
                await self.buy_bonds(arena, sym, p.cash - 300_000, self.cap)
        # The special is cheaper than GC for UST10Y holders.
        pub = _repo(arena).public()
        spec_px = (pub["specials"] or {}).get(rp.SPEC_ON)
        if spec_px is not None and spec_px < pub["gc"] - 0.05:
            n = self.free_collateral(arena, rp.SPEC_ON)
            if n > 0:
                before = self.position(rp.SPEC_ON)
                await self.borrow(arena, rp.SPEC_ON, n)
                self.special_used += max(0, self.position(rp.SPEC_ON) - before)
        n = self.free_collateral(arena, rp.GC_ON)
        if n > 0:
            await self.borrow(arena, rp.GC_ON, n)


class BasisTradeHF(_RepoUser):
    """Long UST10Y / short ZN, financed overnight in repo (March 2020)."""

    preset = "basis_trade_hf"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 1_200_000.0, bonds: int = 1950,
                 every: int = 4, extra: tuple[str, ...] = ("UST5Y", "UST30Y"),
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.target = bonds
        self.every = every
        self.extra = extra

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        if srv.tick % self.every:
            return
        p = self.portfolio
        for sym in ("UST10Y",) + tuple(self.extra):
            if self.position(sym) < self.target and p.cash > 30_000:
                await self.buy_bonds(arena, sym, p.cash - 10_000, self.target)
        zn = "ZN"
        if zn in srv.books and arena.allows("futures_enabled"):
            want = -int(self.position("UST10Y") // 100)       # 1 ZN per 100 bonds
            have = self.position(zn)
            book = srv.books[zn]
            bid = book.best_bid()
            if have > want and bid is not None:
                await arena.order(self, zn, "sell", have - want, bid, "ioc")
        n = self.free_collateral(arena, rp.GC_ON)
        if n > 0:
            await self.borrow(arena, rp.GC_ON, n)


class SqueezedShort(SimBot):
    """Short UST10Y and never covers in special repo."""

    preset = "squeezed_short"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 2_000_000.0, short: int = 800,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.short = short

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG) or arena.server.tick % 5:
            return
        book = arena.server.books.get("UST10Y")
        bid = book.best_bid() if book is not None else None
        need = self.short + self.position("UST10Y")
        if bid is not None and need > 0:
            await arena.order(self, "UST10Y", "sell", need, bid, "ioc")

    def charge(self, arena: "HeadlessArena") -> float:
        return _repo(arena).special_charges.get(self.team_id, 0.0)


class CoveredShort(_RepoUser):
    """Short UST10Y, covered by lending cash in special repo against it."""

    preset = "covered_short"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 5_000_000.0, short: int = 1000,
                 contracts: int = 4, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.short = short
        self.contracts = contracts
        self.max_short = 0

    async def act(self, arena: "HeadlessArena") -> None:
        """Lend cash in special repo first (borrowing the bond), then sell
        short only what those tickets cover — never an uncovered bond. Near
        the day's end, buy back what tomorrow's maturities will uncover."""
        if not arena.allows(FLAG) or arena.server.tick % 3:
            return
        srv = arena.server
        eng = _repo(arena)
        sbook = srv.books.get(rp.SPEC_ON)
        if sbook is None:
            return
        tpd = max(1, int(config.TICKS_PER_DAY))
        st = int(srv.tick) - int(srv.session_open_tick)
        covered = eng.covered_bonds(self.team_id)
        short = max(0, -self.position("UST10Y"))
        book = srv.books.get("UST10Y")
        if st % tpd >= tpd - 12:
            # The tickets mature at the boundary: flatten the short first.
            ask = book.best_ask() if book is not None else None
            if short and ask is not None:
                await arena.order(self, "UST10Y", "buy", short, ask, "ioc")
            arena.cancel_all(self, rp.SPEC_ON)
            return
        resting = sbook.open_quantity(self.team_id, "sell", lambda t: t)
        if not resting and covered < self.short:
            pub = eng.public()
            rate = round((pub["specials"] or {}).get(rp.SPEC_ON, pub["gc"]), 2)
            for _ in range(self.contracts):
                await arena.order(self, rp.SPEC_ON, "sell", 1, max(0.01, rate))
        bid = book.best_bid() if book is not None else None
        room = min(self.short, covered) - short
        if bid is not None and room > 0:
            await arena.order(self, "UST10Y", "sell", room, bid, "ioc")
        self.max_short = max(self.max_short, -self.position("UST10Y"))

    def charge(self, arena: "HeadlessArena") -> float:
        return _repo(arena).special_charges.get(self.team_id, 0.0)


class SpecialBorrower(_RepoUser):
    """Holds UST10Y and borrows cash in special repo against it when the
    special trades below GC (the bond holder earns the specialness)."""

    preset = "special_borrower"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 1_500_000.0, bonds: int = 1500,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.bonds = bonds

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG) or arena.server.tick % 3:
            return
        p = self.portfolio
        if self.position("UST10Y") < self.bonds and p.cash > 100_000:
            await self.buy_bonds(arena, "UST10Y", p.cash - 50_000, self.bonds)
        n = self.free_collateral(arena, rp.SPEC_ON)
        if n > 0:
            await self.borrow(arena, rp.SPEC_ON, n)


class BreakevenTrader(SimBot):
    """Long TIPS10Y / short UST10Y DV01-matched."""

    preset = "breakeven_trader"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 3_000_000.0, tips: int = 1000,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.tips = tips
        self.ratio: float | None = None

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG) or arena.server.tick % 4:
            return
        srv = arena.server
        if "TIPS10Y" not in srv.books or "UST10Y" not in srv.books:
            return
        marks = srv.market_state.marks
        t, u = marks.get("TIPS10Y") or {}, marks.get("UST10Y") or {}
        if not t.get("dv01") or not u.get("dv01"):
            return
        if self.ratio is None:
            self.ratio = float(t["dv01"]) / float(u["dv01"])
        tb = srv.books["TIPS10Y"].best_ask()
        need = self.tips - self.position("TIPS10Y")
        if tb is not None and need > 0:
            await arena.order(self, "TIPS10Y", "buy", min(need, 200), tb, "ioc")
        want = -int(round(self.position("TIPS10Y") * self.ratio))
        have = self.position("UST10Y")
        bid = srv.books["UST10Y"].best_bid()
        if have > want and bid is not None:
            await arena.order(self, "UST10Y", "sell", min(have - want, 200), bid, "ioc")


#: Added to the field automatically when the week has funding_enabled.
FUNDING_POPULATION: list[tuple[str, dict]] = [
    ("central_bank", {"team_id": "house_cb"}),
    ("funding_dealer", {"team_id": "house_bond_dealer"}),
    ("mmf_desk", {"team_id": "house_mmf"}),
    *[("mmf_investor", {"team_id": f"{config.MMF_INVESTOR_PREFIX}{i}"}) for i in range(1, 9)],
    ("repo_funder", {"team_id": "repo_funder"}),
    ("basis_trade_hf", {"team_id": "basis_hf"}),
    ("squeezed_short", {"team_id": "squeezed_short"}),
    ("covered_short", {"team_id": "covered_short"}),
    ("special_borrower", {"team_id": "special_borrower"}),
    ("breakeven_trader", {"team_id": "breakeven"}),
    ("mmf_holder", {"team_id": "mmf_holder"}),
]
#: The venue's furniture for the run (house bots).
FUNDING_HOUSE_IDS: tuple[str, ...] = (
    "house_cb", "house_mmf", "house_bond_dealer",
    *[f"{config.MMF_INVESTOR_PREFIX}{i}" for i in range(1, 9)])
#: Bots that speak protocol 4 (PrimaryResult).
FUNDING_PROTOCOL4 = ("mmf_investor", "mmf_holder")

FUNDING_PRESETS: dict[str, Any] = {
    "central_bank": CentralBank, "funding_dealer": FundingDealer, "mmf_desk": HouseMMFDesk, "mmf_investor": MMFInvestor,
    "mmf_holder": MMFHolder, "repo_funder": RepoFunder, "basis_trade_hf": BasisTradeHF,
    "squeezed_short": SqueezedShort, "covered_short": CoveredShort,
    "special_borrower": SpecialBorrower, "breakeven_trader": BreakevenTrader}

import sys as _sys  # noqa: E402

_bots = _sys.modules.get("sim.bots")
if _bots is not None and hasattr(_bots, "BOT_PRESETS"):
    _bots.BOT_PRESETS.update(FUNDING_PRESETS)
