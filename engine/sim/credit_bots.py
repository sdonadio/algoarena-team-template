"""
sim/credit_bots.py — simulated participants for credit weeks (M21 §21.10).

Re-exported by sim/bots.py (BOT_PRESETS, CREDIT_POPULATION):

* CDSMarketMaker  ("cds_mm", house) — the in-process twin of
  trader/flow_bots.HouseCreditDealer: quotes every CDS and index series in
  SPREAD around the model mark, half-spread max(1 bp, 5% of the spread),
  skewed by its CS01 in the name, the off-the-run index twice as wide.
* BasisTrader     ("basis_trader") — buys the bond and protection on the same
  notional when an issuer's CDS–bond basis is below −15 bp; unwinds at −3.
* CreditHedger    ("credit_hedger") — long the corporates, buys on-the-run
  index protection CS01-matched to the bonds' spread DV01.
* ProtectionSeller ("protection_seller") — sells high-yield protection for
  the carry; the intended loser at a default.

Network-free like every sim bot: they read the venue (books, marks, the
credit state) directly.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sim.bots import SimBot, _snap

if TYPE_CHECKING:
    from sim.arena import HeadlessArena

FLAG = "credit_derivs_enabled"


def credit_symbols(arena: "HeadlessArena") -> list[str]:
    """CDS and index series listed on the bot's venue, book order."""
    from plugins.instruments.credit_integration import handles
    srv = arena.server
    return [s for s in srv.books if handles(srv.specs[s])]


def _marks(arena: "HeadlessArena") -> dict:
    return getattr(arena.server.market_state, "marks", None) or {}


def _credit(arena: "HeadlessArena") -> Any:
    return getattr(arena.server.market_state, "credit", None)


class CDSMarketMaker(SimBot):
    """House credit dealer: two-sided spread quotes on every CDS."""

    preset = "cds_mm"
    role = "broker"

    def __init__(self, team_id: str, cash: float = 50_000_000.0,
                 quote_size: int = 3, requote_every: int = 5,
                 max_inventory: int = 40, skew_bp_per_cs01: float = 0.005,
                 min_half_bp: float = 1.0, half_frac: float = 0.05,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.quote_size = quote_size
        self.requote_every = requote_every
        self.max_inventory = max_inventory
        self.skew_bp_per_cs01 = skew_bp_per_cs01
        self.min_half_bp = min_half_bp
        self.half_frac = half_frac

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        if srv.tick % self.requote_every:
            return
        marks = _marks(arena)
        st = srv.market_state.credit_derivs
        otype = "post_only" if arena.allows("post_only_allowed") else "limit"
        for sym in credit_symbols(arena):
            arena.cancel_all(self, sym)
            m = marks.get(sym) or {}
            if m.get("defaulted"):
                continue
            mark = arena.ref(sym)
            if mark <= 0:
                continue
            spec = srv.specs[sym]
            half = max(self.min_half_bp, self.half_frac * mark)
            if spec.asset_class == "cds_index" and st is not None:
                rec = st.index.get(sym) or {}
                if not rec.get("on_the_run", True):
                    half *= 2.0                      # off-the-run: twice as wide
            pos = self.position(sym)
            centre = mark - self.skew_bp_per_cs01 * pos * float(m.get("cs01", 40.0))
            tick = spec.tick_size
            bid = _snap(max(tick, centre - half), tick, down=True)
            ask = _snap(centre + half, tick, down=False)
            if ask <= bid:
                ask = round(bid + tick, 6)
            if pos < self.max_inventory:
                await arena.order(self, sym, "buy", self.quote_size, bid, otype)
            if pos > -self.max_inventory:
                await arena.order(self, sym, "sell", self.quote_size, ask, otype)


class BasisTrader(SimBot):
    """Negative-basis package: long bond + long protection, same notional.

    Enters when an issuer's basis (CDS par spread − bond Z-spread, from the
    credit state) is below `enter_bp`; unwinds at `exit_bp`. `contracts`
    contracts of protection (N = 100,000 each) against `contracts × 100`
    bonds of $1,000 face. Records each entry/exit (tick, basis) and the net
    worth at entry for the acceptance report.
    """

    preset = "basis_trader"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 1_500_000.0,
                 enter_bp: float = -15.0, exit_bp: float = -3.0,
                 contracts: int = 3, act_every: int = 2, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.enter_bp = enter_bp
        self.exit_bp = exit_bp
        self.contracts = contracts
        self.act_every = act_every
        self.open: dict[str, dict[str, Any]] = {}
        self.log: list[dict[str, Any]] = []

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        if srv.tick % self.act_every:
            return
        credit = _credit(arena)
        if credit is None or not credit.issuers:
            return
        t = srv.tick - srv.session_open_tick
        for iid, iss in credit.issuers.items():
            cds_sym, bond = f"CDS_{iid}_5Y", iss.rating_symbol
            if iss.defaulted or iss.sovereign or cds_sym not in srv.books \
                    or bond not in srv.books:
                continue
            basis = credit.basis_bp(iid)
            pkg = self.open.get(iid)
            if pkg is None and basis < self.enter_bp:
                done = await self._trade(arena, bond, cds_sym, "buy")
                if done:
                    self.open[iid] = {"tick": t, "basis": basis,
                                      "bonds": self.contracts * 100,
                                      "contracts": self.contracts}
                    self.log.append({"event": "enter", "issuer": iid, "tick": t,
                                     "basis_bp": round(basis, 4)})
            elif pkg is not None and basis > self.exit_bp:
                await self._trade(arena, bond, cds_sym, "sell")
                self.open.pop(iid, None)
                self.log.append({"event": "exit", "issuer": iid, "tick": t,
                                 "basis_bp": round(basis, 4)})

    async def _trade(self, arena: "HeadlessArena", bond: str, cds_sym: str,
                     side: str) -> bool:
        bonds_qty, cds_qty = self.contracts * 100, self.contracts
        if side == "buy":
            bpx, cpx = arena.best_ask(bond), arena.best_ask(cds_sym)
        else:
            bpx, cpx = arena.best_bid(bond), arena.best_bid(cds_sym)
            bonds_qty = max(0, self.position(bond))
            cds_qty = max(0, self.position(cds_sym))
        if not bpx or not cpx:
            return False
        await arena.order(self, bond, side, bonds_qty, bpx, "ioc")
        await arena.order(self, cds_sym, side, cds_qty, cpx, "ioc")
        return self.position(bond) > 0 if side == "buy" else True


class CreditHedger(SimBot):
    """Long the corporates, hedged with on-the-run index protection whose
    CS01 matches the bonds' spread DV01."""

    preset = "credit_hedger"
    role = "trader"

    BONDS = ("CORP_A_AAA", "CORP_B_A", "CORP_C_BBB", "CORP_D_BB")

    def __init__(self, team_id: str, cash: float = 2_000_000.0,
                 bonds_each: int = 100, rebalance_every: int = 120,
                 band: float = 0.25, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.bonds_each = bonds_each
        self.rebalance_every = rebalance_every
        self.band = band

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        t = srv.tick - srv.session_open_tick
        for b in self.BONDS:
            if b in srv.books and self.position(b) < self.bonds_each and \
                    b not in srv.market_state.defaults:
                ask = arena.best_ask(b)
                if ask:
                    await arena.order(self, b, "buy",
                                      self.bonds_each - self.position(b), ask, "ioc")
        if t % self.rebalance_every:
            return
        import exchange.instruments as instruments
        st = srv.market_state.credit_derivs
        if st is None:
            return
        on_run = f"CDX_ARENA_S{st.series.get('CDX_ARENA', 1)}_5Y"
        if on_run not in srv.books:
            return
        bond_cs01 = sum(self.position(b) * instruments.dv01_per_unit(srv.specs[b])
                        for b in self.BONDS if b in srv.books)
        per = float((_marks(arena).get(on_run) or {}).get("cs01", 0.0))
        if per <= 0:
            return
        target = int(round(bond_cs01 / per))
        have = sum(q for s, q in self.portfolio.positions.items()
                   if s.startswith("CDX_ARENA") and q > 0 and s == on_run)
        gap = target - have
        if abs(gap) <= max(1, self.band * target):
            return
        if gap > 0:
            ask = arena.best_ask(on_run)
            if ask:
                await arena.order(self, on_run, "buy", gap, ask, "ioc")
        else:
            bid = arena.best_bid(on_run)
            if bid:
                await arena.order(self, on_run, "sell", -gap, bid, "ioc")


class ProtectionSeller(SimBot):
    """Sells high-yield protection for the carry and holds it."""

    preset = "protection_seller"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 1_000_000.0,
                 symbol: str = "CDS_CORP_D_5Y", contracts: int = 5,
                 **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.symbol = symbol
        self.contracts = contracts

    async def act(self, arena: "HeadlessArena") -> None:
        if not arena.allows(FLAG):
            return
        srv = arena.server
        if self.symbol not in srv.books:
            return
        short = -self.position(self.symbol)
        if short >= self.contracts:
            return
        bid = arena.best_bid(self.symbol)
        if bid:
            await arena.order(self, self.symbol, "sell", self.contracts - short, bid, "ioc")


#: Added to the field automatically when the week has credit_derivs_enabled.
CREDIT_POPULATION: list[tuple[str, dict]] = [
    ("cds_mm", {"team_id": "cds_mm"}),
    ("basis_trader", {"team_id": "basis_trader"}),
    ("credit_hedger", {"team_id": "credit_hedger"}),
    ("protection_seller", {"team_id": "protection_seller"}),
]
#: The credit dealer is the venue's furniture for the run (house bot).
CREDIT_HOUSE_IDS: tuple[str, ...] = ("cds_mm",)

CREDIT_PRESETS: dict[str, Any] = {
    "cds_mm": CDSMarketMaker, "basis_trader": BasisTrader,
    "credit_hedger": CreditHedger, "protection_seller": ProtectionSeller,
}

# Register on sim.bots' registry (it imports this module at its end; looked up
# in sys.modules so either module may be imported first).
import sys as _sys  # noqa: E402

_bots = _sys.modules.get("sim.bots")
if _bots is not None and hasattr(_bots, "BOT_PRESETS"):
    _bots.BOT_PRESETS.update(CREDIT_PRESETS)
