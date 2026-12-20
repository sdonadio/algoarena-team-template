"""
sim/structured_bots.py — simulated participants for structured-note weeks
(M26 §26.7).

Re-exported by sim/bots.py (BOT_PRESETS):

* RetailNoteBuyer ("retail_note_buyer", house) — the in-process twin of
  trader/flow_bots.RetailNoteBuyer: subscribes to open note bookbuilds on
  HEADLINE terms only (autocall coupon, CPN participation, warrant
  leverage), scaled by structured.retail_capital and the retail_demand
  multiplier the venue publishes on the deal; never reads the estimated
  value. Four of them (one per template + a generic).
* NoteIssuerBank ("note_issuer_bank") — a seat of a bank firm: the venue
  issues the scenario's pre-issued notes for its bank; this bot delta-hedges
  the bank's structured book daily (shares / the ARENA10 future) to the
  engine's net delta.
* NaiveNoteBuyer ("naive_note_buyer") — a trader seat that buys every note
  on its headline, like retail.
* NoteValueBuyer ("note_value_buyer") — subscribes only when the issue price
  is within 1% of the published estimated value.
* BarrierHunter ("barrier_hunter") — a bank seat that sells the underlying
  in the ticks before an observation when spot sits just above the
  autocall level (keeping its bank from paying): the behaviour the
  barrier-defence audit line exists to show the teacher (§26.15).

Network-free like every sim bot: they read the venue directly and trade
through the real order path.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import exchange.config as config
import plugins.instruments.structured as sn
from sim.bots import BOT_PRESETS, FirmSeatBot, PassiveMarketMaker, SimBot

if TYPE_CHECKING:
    from sim.arena import HeadlessArena

FLAG = "structured_enabled"
RETAIL_TEMPLATES: tuple[str | None, ...] = ("autocall", "cpn", "barrier", None)
STRUCT_HOUSE_IDS: tuple[str, ...] = ("house_retail_autocall", "house_retail_cpn",
                                     "house_retail_barrier", "house_retail_notes",
                                     "house_street")
NOTE_UNDERLYINGS: tuple[str, ...] = ("NVDA", "TSLA", "ARENA10")


def _ext(arena: "HeadlessArena") -> Any:
    e = arena.server.firms.ext.get("structured")
    return e if e is not None and e.active else None


def _sheet(deal: dict[str, Any]) -> dict[str, Any]:
    sheet = dict(deal.get("term_sheet") or {})
    sheet.setdefault("issue_price", deal.get("issue_price") or deal["offer_range"][0])
    sheet.setdefault("unit_value", deal.get("unit_value", 1.0))
    return sheet


class RetailNoteBuyer(SimBot):
    """House retail flow into note bookbuilds, on headline terms only."""

    preset = "retail_note_buyer"
    role = "trader"
    house = True

    def __init__(self, team_id: str, cash: float = 5_000_000.0,
                 template: str | None = None, coefs: dict | None = None,
                 every: int = 5, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.template = template
        self.coefs = dict(coefs or {})
        self.every = int(every)
        self.subs: dict[str, tuple[int, float]] = {}

    def _wants(self, deal: dict[str, Any], cash: float) -> tuple[int, float] | None:
        if deal.get("kind") != "note":
            return None
        if self.template and deal.get("template") != self.template:
            return None
        sheet = _sheet(deal)
        share = self.cash if self.template else self.cash / 3.0
        units = sn.retail_units(sheet, min(share, cash), float(deal.get("retail_mult", 1.0)),
                                self.coefs)
        units = min(units, int(deal.get("shares", 0)))
        return (units, float(sheet["issue_price"])) if units > 0 else None

    def ipo_indication(self, deal: dict[str, Any],
                       cash: float) -> tuple[int, float] | None:
        want = self._wants(deal, cash)
        if want:
            self.subs[deal["symbol"]] = want
        return want

    async def act(self, arena: "HeadlessArena") -> None:
        if arena.server.tick % self.every:
            return
        for sym, deal in arena.server.ipos.items():
            if getattr(deal, "kind", "") != "note" or deal.state != "open":
                continue
            want = self._wants(deal.to_public(), self.portfolio.cash
                               if self.portfolio is not None else self.cash)
            if want and self.subs.get(sym) != want:
                deal.subscribe(self.team_id, want[0], want[1])
                self.subs[sym] = want


class StreetDealer(PassiveMarketMaker):
    """House street liquidity in the note underlyings only (the depth an
    issuer's delta hedge trades against; it quotes nothing on the notes)."""

    preset = "street_dealer"
    role = "broker"
    house = True

    def __init__(self, team_id: str = "house_street", cash: float = 50_000_000.0,
                 half_spread: float = 0.001, quote_size: int = 400,
                 requote_every: int = 1, skew: float = 0.5,
                 max_inventory: int = 15000, **kwargs: Any) -> None:
        kwargs.setdefault("symbols", list(NOTE_UNDERLYINGS))
        super().__init__(team_id, cash, half_spread=half_spread, quote_size=quote_size,
                         requote_every=requote_every, skew=skew,
                         max_inventory=max_inventory, **kwargs)

    def symbols(self, arena: "HeadlessArena") -> list[str]:
        return [s for s in (self._symbols or ()) if s in arena.server.books]


class NaiveNoteBuyer(RetailNoteBuyer):
    """A trader seat that buys every note on its headline (not house)."""

    preset = "naive_note_buyer"
    house = False

    def __init__(self, team_id: str, cash: float = 1_000_000.0, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)


class NoteValueBuyer(SimBot):
    """Subscribes only when the issue price ≤ estimated value × (1 + edge)."""

    preset = "note_value_buyer"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 1_000_000.0, edge: float = 0.01,
                 frac: float = 0.25, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.edge = float(edge)
        self.frac = float(frac)
        self.passed: list[str] = []

    def ipo_indication(self, deal: dict[str, Any],
                       cash: float) -> tuple[int, float] | None:
        if deal.get("kind") != "note":
            return None
        sheet = _sheet(deal)
        ev = float(sheet.get("estimated_value") or 0.0)
        px = float(sheet["issue_price"])
        if ev <= 0 or px > ev * (1.0 + self.edge):
            self.passed.append(deal["symbol"])
            return None
        units = int(self.frac * cash // (px * float(sheet["unit_value"])))
        return (min(units, int(deal.get("shares", 0))), px) if units > 0 else None

    async def act(self, arena: "HeadlessArena") -> None:
        return None


class NoteIssuerBank(FirmSeatBot, SimBot):
    """Delta-hedges its bank's structured book (shares / the index future):
    the hedge target is reset to the engine's net delta every `hedge_every`
    ticks (default a sixth of a day — an autocall's delta jumps near its
    observation dates, so once a day lags; and when a note first lists),
    then worked in IOC slices at the touch every tick until reached."""

    preset = "note_issuer_bank"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 1_000_000.0,
                 hedge_every: int | None = None, clip: int = 200,
                 band: float = 50.0, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.hedge_every = hedge_every
        self.clip = int(clip)
        self.band = float(band)
        self.hedges: list[tuple[int, str, int, float]] = []   # tick, und, qty, net before
        self.targets: dict[str, float] = {}                    # und → net delta to work off
        self._seen: set[str] = set()
        self._funded_at = -10**9
        self.funding: list[tuple[int, float, bool]] = []

    async def _fund(self, srv: Any, firm: Any, amount: float) -> None:
        """Draw hedge funding from the bank treasury (FirmInstruction
        allocate, the message a student bank seat would send)."""
        from shared.messages import FirmInstruction
        amount = round(min(amount, max(0.0, firm.treasury_by_ccy.get("USD", 0.0) - 1.0)), 2)
        self._funded_at = srv.tick - srv.session_open_tick
        if amount <= 0:
            return
        await srv.firms.handle_instruction(self.clients[0], FirmInstruction(
            firm_id=firm.id, action="allocate",
            params={"from": "treasury", "to": self.team_id, "amount": amount},
            request_id=f"hedge-fund-{srv.tick}"), self.team_id)
        self.funding.append((srv.tick, amount, True))

    async def act(self, arena: "HeadlessArena") -> None:
        e = _ext(arena)
        srv = arena.server
        if e is None or self.portfolio is None or self.portfolio.liquidated:
            return
        firm = srv.firms.firm_of(self.team_id)
        if firm is None or firm.type != "bank" or firm.status == "resolution":
            return
        view = firm.state.get("structured") or {}
        greeks = view.get("greeks") or {}
        every = int(self.hedge_every or max(1, int(config.TICKS_PER_DAY) // 6))
        rel = srv.tick - srv.session_open_tick
        live = {n["symbol"] for n in view.get("notes") or [] if n.get("status") == "live"}
        fresh = live - self._seen
        if rel % max(1, every) == 5 or fresh:
            self._seen |= fresh
            # Daily: the net delta to work off (notes + every hedge the bank
            # holds); an underlying whose notes are gone is flattened.
            self.targets = {u: float(g.get("net_delta", 0.0)) for u, g in greeks.items()}
            for u in {n["underlying"] for n in view.get("notes") or []} - set(self.targets):
                held = self.portfolio.positions.get(u, 0)
                if held:
                    self.targets[u] = float(held)
        need = sum(abs(left) * (srv.ref_prices.get(u) or 0.0)
                   for u, left in self.targets.items()
                   if left < 0 and not srv.specs[u].is_margin_settled) \
            if self.targets else 0.0
        if need > 0.9 * self.portfolio.cash and rel - self._funded_at >= every // 4:
            await self._fund(srv, firm, need * 1.2 - self.portfolio.cash)
        for und, left in sorted(self.targets.items()):
            if abs(left) <= self.band or und not in srv.books:
                continue
            side = "sell" if left > 0 else "buy"
            qty = min(self.clip, int(round(abs(left))))
            px = arena.best_bid(und) if side == "sell" else arena.best_ask(und)
            ref = srv.ref_prices.get(und) or 0.0
            px = (px or ref) * (0.995 if side == "sell" else 1.005)
            if qty <= 0 or px <= 0:
                continue
            before = self.portfolio.positions.get(und, 0)
            await arena.order(self, und, side, qty, px, "ioc")
            done = self.portfolio.positions.get(und, 0) - before
            if done:
                self.targets[und] = left + done
                self.hedges.append((srv.tick, und, done, left))


class BarrierHunter(FirmSeatBot, SimBot):
    """A bank seat selling the underlying just before an autocall
    observation when spot sits within `zone` above the call level."""

    preset = "barrier_hunter"
    role = "trader"

    def __init__(self, team_id: str, cash: float = 300_000.0, zone: float = 0.02,
                 clip: int = 200, **kwargs: Any) -> None:
        super().__init__(team_id, cash, **kwargs)
        self.zone = float(zone)
        self.clip = int(clip)
        self.trades: list[tuple[int, str, int]] = []

    async def act(self, arena: "HeadlessArena") -> None:
        e = _ext(arena)
        srv = arena.server
        if e is None or self.portfolio is None or self.portfolio.liquidated:
            return
        firm = srv.firms.firm_of(self.team_id)
        if firm is None or firm.type != "bank":
            return
        tpd = max(1, int(config.TICKS_PER_DAY))
        rel = srv.tick - srv.session_open_tick
        if tpd - rel % tpd > 8:
            return
        today = e._today()
        for rec in e.live_notes(firm.id):
            if rec["template"] != "autocall" or rec["underlying"] not in srv.books:
                continue
            if (today + 1) not in e._remaining_obs(rec):
                continue
            S = srv.ref_prices.get(rec["underlying"]) or 0.0
            level = float(rec["terms"]["autocall"]) * float(rec["s0"])
            if level <= S <= level * (1.0 + self.zone):
                px = arena.best_bid(rec["underlying"]) or S * 0.995
                await arena.order(self, rec["underlying"], "sell", self.clip, px * 0.998, "ioc")
                self.trades.append((srv.tick, rec["underlying"], -self.clip))


BOT_PRESETS.update({
    "retail_note_buyer": RetailNoteBuyer,
    "naive_note_buyer": NaiveNoteBuyer,
    "note_value_buyer": NoteValueBuyer,
    "note_issuer_bank": NoteIssuerBank,
    "barrier_hunter": BarrierHunter,
    "street_dealer": StreetDealer,
})


def population(scenario: Any) -> list[tuple[str, dict]]:
    """The structured week's added participants (§26.7)."""
    block = dict(getattr(scenario, "structured", None) or {})
    capital = float(block.get("retail_capital", 20_000_000) or 0.0)
    coefs = dict(block.get("retail_coefs") or {})
    out: list[tuple[str, dict]] = []
    for tid, tmpl in zip(STRUCT_HOUSE_IDS, RETAIL_TEMPLATES):
        out.append(("retail_note_buyer", {"team_id": tid, "template": tmpl,
                                          "cash": capital / len(RETAIL_TEMPLATES),
                                          "coefs": coefs}))
    out += [("street_dealer", {"team_id": "house_street"}),
            ("note_issuer_bank", {"team_id": "note_hedger_1", "desk": "desk01"}),
            ("note_issuer_bank", {"team_id": "note_hedger_2", "desk": "desk02"}),
            ("barrier_hunter", {"team_id": "barrier_hunter", "desk": "desk01"}),
            ("naive_note_buyer", {"team_id": "naive_note_buyer"}),
            ("note_value_buyer", {"team_id": "note_value_buyer"})]
    return out
