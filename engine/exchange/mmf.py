"""
exchange/mmf.py — the house money-market fund (M24, docs/MULTI_ASSET_
IMPLEMENTATION.md §24.6, §24.8, §24.10).

One MMFEngine per ExchangeServer (``server.mmf``), active on ONE venue of a
process (the first funding venue to configure it: a fund share is valued
from one NAV table, plugins/instruments/mmf.NAV). It owns:

* the FUND: its holdings live in the house seat ``config.MMF_HOUSE_ID``
  (``house_mmf``, a house bot) — overnight GC repo it lends on REPO_GC_ON,
  T-bills and commercial paper — seeded at the first tick the seat exists
  with ``mmf.house_aum`` of sponsor cash (target weights 50 / 40 / 10; the
  bills and the CP bought from their issuers at the model price), the
  shares placed with the house investors (``house_mmf_inv_1..8``) when
  their seats appear;
* subscriptions and redemptions through M22's primary-market endpoint
  (exchange/primary.py): product "MMF", actions ``subscribe {amount}`` /
  ``redeem_cash {amount}``, open to every seat, struck at the NEXT
  MMF_STRIKE_TICKS boundary at the engine's NAV (1.00 while the buck
  holds; the shadow NAV to 4 dp once broken);
* the daily dividend as new shares (amortised-cost income less the 0.20%
  expense), the shadow NAV, WLA, BREAK_THE_BUCK, the 2014 / 2023 fee and
  gate rules (MMF_GATE), the redemption funding order (cash, then T-bills,
  then CP sold to the house bond dealer at its stressed bid);
* ``mmf_run {pct}``: every house investor redeems ``pct`` of its holding
  at once (queued by the engine at the next boundary).

Inert unless a week has ``funding_enabled``: no spec is registered, no
seat is touched, no message is sent.
"""

from __future__ import annotations

import logging
import math
import weakref
from dataclasses import dataclass, field
from typing import Any

import exchange.config as config
import plugins.instruments.mmf as mm
from shared.messages import PrimaryOrder, PrimaryResult, SessionEvent

logger = logging.getLogger("exchange.server")

SPONSOR = "house:mmf_sponsor"
DEALER = "house:bond_dealer"
ISSUERS = {"TBILL_1M": "house:treasury", "TBILL_3M": "house:treasury",
           "CP_CORP_D_1M": "house:cp_issuer"}
BILLS = ("TBILL_1M", "TBILL_3M")
CP = ("CP_CORP_D_1M",)
DEALER_HALF_BP = {"bill": 2.0, "cp": 25.0}      # the house dealer's bid below the mark
CP_STRESS_MULT = 3.0                            # §24.9: CP bid ×3 in a credit_cycle
REFUSALS = ("PRIMARY_BAD_ACTION", "MMF_AMOUNT", "INSUFFICIENT_CASH",
            "INSUFFICIENT_SHARES", "MMF_GATED", "ENCUMBERED")

_OWNER: list[Any] = []          # [weakref to the server whose MMF owns the NAV]


def _owner() -> Any:
    if not _OWNER:
        return None
    srv = _OWNER[0]()
    return srv


@dataclass
class Fund:
    """The fund's bookkeeping (its assets are the house seat's)."""

    shares_out: float = 0.0
    unplaced: dict[str, int] = field(default_factory=dict)   # investor → shares
    base_offset: float = 0.0           # the house seat's net worth before the seed
    base_cash: float = 0.0             # … and its cash
    seeded: bool = False
    amort: dict[str, float] = field(default_factory=dict)    # symbol → amortised price /100
    amortised_last: float = 0.0
    broken: bool = False
    nav: float = mm.STABLE_NAV
    shadow: float = mm.STABLE_NAV
    gate_until_day: int = -1
    fee_on: bool = False
    day_start_aum: float = 0.0
    day_redemptions: float = 0.0
    day_subscriptions: float = 0.0
    dividends: float = 0.0
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"shares_out": round(self.shares_out, 4), "unplaced": dict(self.unplaced),
                "base_offset": round(self.base_offset, 6),
                "base_cash": round(self.base_cash, 6), "seeded": self.seeded,
                "amort": {k: round(v, 10) for k, v in self.amort.items()},
                "amortised_last": round(self.amortised_last, 6), "broken": self.broken,
                "nav": self.nav, "shadow": round(self.shadow, 8),
                "gate_until_day": self.gate_until_day, "dividends": round(self.dividends, 4),
                "history": [dict(h) for h in self.history[-200:]]}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Fund":
        return cls(shares_out=float(raw.get("shares_out", 0.0)),
                   unplaced={str(k): int(v) for k, v in (raw.get("unplaced") or {}).items()},
                   base_offset=float(raw.get("base_offset", 0.0)),
                   base_cash=float(raw.get("base_cash", 0.0)),
                   seeded=bool(raw.get("seeded", False)),
                   amort={str(k): float(v) for k, v in (raw.get("amort") or {}).items()},
                   amortised_last=float(raw.get("amortised_last", 0.0)),
                   broken=bool(raw.get("broken", False)),
                   nav=float(raw.get("nav", mm.STABLE_NAV)),
                   shadow=float(raw.get("shadow", mm.STABLE_NAV)),
                   gate_until_day=int(raw.get("gate_until_day", -1)),
                   dividends=float(raw.get("dividends", 0.0)),
                   history=[dict(h) for h in raw.get("history") or []])


class MMFProduct:
    """Subscriptions / redemptions of the MMF through the primary endpoint."""

    name = mm.PRODUCT

    def __init__(self, engine: "MMFEngine") -> None:
        self.e = engine

    def boundary(self, tick: int) -> bool:
        n = self.e.strike_ticks
        return n > 0 and int(tick) % n == 0

    def admit(self, bot: str, msg: PrimaryOrder, queued: list) -> tuple[str, str] | None:
        e = self.e
        if msg.action not in mm.ACTIONS:
            return ("PRIMARY_BAD_ACTION",
                    f"MMF takes subscribe / redeem_cash, not {msg.action!r}")
        amount = float(msg.amount)
        if not amount > 0 or not math.isfinite(amount):
            return ("MMF_AMOUNT", "amount must be a positive cash amount")
        p = e.s.portfolios.get(bot)
        if p is None or bot == e.house_id:
            return ("PRIMARY_FORBIDDEN", f"{bot} cannot hold the house MMF")
        mine = [r for r in queued if r.bot == bot and r.msg.action == msg.action]
        pending = sum(float(r.msg.amount) for r in mine)
        if msg.action == "subscribe":
            if p.cash < amount + pending - 1e-6:
                return ("INSUFFICIENT_CASH",
                        f"subscribing ${amount + pending:,.2f} (queued counted) needs "
                        f"the cash; you have ${p.cash:,.2f}")
            return None
        if e.gated():
            return ("MMF_GATED", f"redemptions are gated until day {e.fund.gate_until_day}")
        held = int(p.positions.get(mm.SYMBOL, 0))
        need = e.shares_for(amount + pending)
        if held < need:
            return ("INSUFFICIENT_SHARES",
                    f"redeeming ${amount + pending:,.2f} needs {need:,} shares at NAV "
                    f"{e.fund.nav:.4f}; you hold {held:,}")
        return None

    def encumber(self, req: Any) -> None:
        if req.msg.action == "redeem_cash":
            from exchange.encumbrance import Encumbrance
            q = self.e.shares_for(float(req.msg.amount))
            self.e.s.encumbrances.add(req.bot, mm.SYMBOL, Encumbrance(
                qty=int(q), reason="primary", ref=req.ref))

    def release(self, req: Any) -> None:
        self.e.s.encumbrances.release(req.bot, req.ref)

    async def strike(self, req: Any, tick: int) -> PrimaryResult:
        self.release(req)
        return await self.e.strike(req, tick)


class MMFEngine:
    """The house money-market fund on one venue (see the module docstring)."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self.enabled = False
        self.cfg: dict[str, Any] = {}
        self.fund = Fund()
        self.accounts: dict[str, float] = {}           # sponsor, issuers, dealer cash
        self.dealer_holdings: dict[str, int] = {}
        self.strikes: list[dict[str, Any]] = []
        self.samples: list[tuple[int, float, float, float]] = []   # (tick, nav, shadow, wla)
        self.runs: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []         # BREAK / GATE records
        self._announced_break = False

    # ── Configuration ────────────────────────────────────────────────

    @property
    def active(self) -> bool:
        return self.enabled and _owner() is self.s

    @property
    def house_id(self) -> str:
        return str(config.MMF_HOUSE_ID)

    @property
    def strike_ticks(self) -> int:
        return max(1, int(self.cfg.get("strike_ticks") or config.MMF_STRIKE_TICKS))

    @property
    def regime(self) -> str:
        return str(self.cfg.get("regime") or "2014")

    @property
    def expense_ratio(self) -> float:
        v = self.cfg.get("expense_ratio")
        return float(mm.EXPENSE_RATIO if v is None else v)

    def investor_ids(self) -> list[str]:
        n = int(self.cfg.get("investors", mm.INVESTORS))
        return [f"{config.MMF_INVESTOR_PREFIX}{i + 1}" for i in range(n)]

    def triggers(self) -> dict[str, float]:
        lo, hi = self.cfg.get("trigger_range") or mm.TRIGGER_RANGE
        ids = self.investor_ids()
        return dict(zip(ids, mm.investor_triggers(len(ids), float(lo), float(hi))))

    def configure(self, scen: Any, cfg: dict[str, Any] | None) -> list[str]:
        """Called by RepoEngine.configure: cfg None turns the fund off."""
        s = self.s
        primary = getattr(s, "primary", None)
        if cfg is None:
            self.enabled = False
            if primary is not None:
                primary.unregister(mm.PRODUCT)
            if _owner() is s:
                _OWNER.clear()
                mm.NAV.pop(mm.SYMBOL, None)
            return []
        owner = _owner()
        if owner is not None and owner is not s:
            logger.info("MMF: another venue in this process runs the house fund")
            self.enabled = False
            return []
        _OWNER[:] = [weakref.ref(s)]
        self.cfg = dict(cfg)
        self.enabled = True
        spec = mm.mmf_spec()
        reg = s.registry
        if reg.spec_for(mm.SYMBOL) is None:
            reg.register_instrument(spec, lambda prev, tick, params: prev, base_price=1.0,
                                    color="#a7f3d0", listed=False)
        s.specs.refresh(mm.SYMBOL)
        mm.NAV[mm.SYMBOL] = self.fund.nav
        if primary is not None:
            primary.register(MMFProduct(self))
        return []

    # ── The house seat ───────────────────────────────────────────────

    def house(self) -> Any:
        return self.s.portfolios.get(self.house_id)

    def _nw(self, p: Any) -> float:
        return float(p.net_worth(self.s.ref_prices, specs=self.s.specs))

    def _seed(self) -> None:
        """The sponsor's seed: house_aum of cash into the fund's seat, bills
        and CP bought from their issuers at the model price (40% / 10%),
        the rest kept for repo; shares to the house investors."""
        p = self.house()
        f = self.fund
        if p is None or f.seeded:
            return
        f.base_offset = self._nw(p)
        f.base_cash = float(p.cash)
        aum = float(self.cfg.get("house_aum", mm.HOUSE_AUM))
        w = dict(mm.TARGET_WEIGHTS)
        w.update({k: float(v) for k, v in (self.cfg.get("weights") or {}).items()})
        p.cash += aum
        self.accounts[SPONSOR] = self.accounts.get(SPONSOR, 0.0) - aum
        bills = [b for b in BILLS if b in self.s.books]
        cps = [c for c in CP if c in self.s.books]
        for syms, frac in ((bills, w["bills"]), (cps, w["cp"])):
            if not syms:
                continue
            for sym in syms:
                self._buy_primary(p, sym, aum * frac / len(syms))
        ids = self.investor_ids()
        shares = int(round(aum))
        f.shares_out = float(shares)
        if ids:
            per = shares // len(ids)
            f.unplaced = {i: per for i in ids}
            f.unplaced[ids[0]] += shares - per * len(ids)
        else:
            f.unplaced = {SPONSOR: shares}
        f.seeded = True
        f.amortised_last = self.amortised_value()
        f.day_start_aum = f.shares_out * f.nav
        logger.info("MMF SEEDED  $%.0f (repo %.0f%% / bills %.0f%% / CP %.0f%%)",
                    aum, w["repo"] * 100, w["bills"] * 100, w["cp"] * 100)

    def _buy_primary(self, p: Any, sym: str, value: float) -> None:
        spec = self.s.specs[sym]
        unit = self._dirty(sym)
        if unit <= 0:
            return
        q = int(value // unit)
        if q <= 0:
            return
        clean = self._clean(sym)
        p._book_signed_fill(sym, clean, +q, spec.multiplier)
        p.cash -= q * unit
        acct = ISSUERS.get(sym, "house:issuer")
        self.accounts[acct] = self.accounts.get(acct, 0.0) + q * unit
        f = self.fund
        old = int(p.positions.get(sym, 0)) - q
        f.amort[sym] = ((f.amort.get(sym, clean) * old + clean * q) / (old + q)
                        if old + q else clean)

    def _place(self) -> None:
        """Hand unplaced investor shares to their seats once they exist."""
        f = self.fund
        for bot, q in list(f.unplaced.items()):
            p = self.s.portfolios.get(bot)
            if p is None or q <= 0:
                continue
            p._book_signed_fill(mm.SYMBOL, f.nav, +int(q), 1.0)
            del f.unplaced[bot]

    # ── Valuation ────────────────────────────────────────────────────

    def _clean(self, sym: str) -> float:
        return float(self.s.ref_prices.get(sym) or self.s.registry.prices.get(sym) or 0.0)

    def _dirty(self, sym: str) -> float:
        repo = getattr(self.s, "repo", None)
        if repo is not None:
            return repo.bond_dirty(sym)
        spec = self.s.specs[sym]
        return self._clean(sym) * spec.multiplier

    def assets_value(self) -> float:
        """Market value of the fund's holdings (the house seat's net worth
        above its pre-seed base)."""
        p = self.house()
        if p is None:
            return 0.0
        return self._nw(p) - self.fund.base_offset

    def amortised_value(self) -> float:
        """The holdings at amortised cost: bills and CP at their amortised
        price (to par at maturity), everything else as in assets_value."""
        p = self.house()
        if p is None:
            return 0.0
        v = self.assets_value()
        for sym, a in self.fund.amort.items():
            q = int(p.positions.get(sym, 0))
            if q and sym in self.s.books:
                spec = self.s.specs[sym]
                v += q * (a - self._clean(sym)) * spec.multiplier
        return v

    def shadow_nav(self) -> float:
        return mm.shadow_nav(self.assets_value(), self.fund.shares_out)

    def shares_for(self, amount: float) -> int:
        nav = self.fund.nav or mm.STABLE_NAV
        return int(math.ceil(float(amount) / nav - 1e-9))

    def aum(self) -> float:
        return self.fund.shares_out * self.fund.nav

    def wla(self) -> float:
        p = self.house()
        if p is None:
            return 1.0
        today = self.s.day_index()
        repo = getattr(self.s, "repo", None)
        rs = 0.0
        if repo is not None:
            rs = sum(t.notional for t in repo.open_tickets(self.house_id, "lender")
                     if t.maturity_day - today <= mm.WLA_DAYS)
        bills = 0.0
        for sym in BILLS:
            q = int(p.positions.get(sym, 0))
            if q > 0 and sym in self.s.books:
                spec = self.s.specs[sym]
                if int(spec.params["maturity_day"]) - today <= mm.WLA_DAYS:
                    bills += q * self._dirty(sym)
        return mm.wla(rs, bills, self.fund_cash(), self.aum())

    def fund_cash(self) -> float:
        """The fund's cash (the house seat's above its pre-seed cash)."""
        p = self.house()
        return float(p.cash) - self.fund.base_cash if p is not None else 0.0

    def gated(self) -> bool:
        return self.fund.gate_until_day >= self.s.day_index()

    def fee_now(self) -> float:
        f = self.fund
        return mm.liquidity_fee(self.regime, self.wla(), f.day_redemptions - f.day_subscriptions,
                                f.day_start_aum)

    # ── Strikes ──────────────────────────────────────────────────────

    async def strike(self, req: Any, tick: int) -> PrimaryResult:
        f, s = self.fund, self.s
        msg = req.msg
        p = s.portfolios.get(req.bot)
        nav = f.nav
        amount = float(msg.amount)
        if p is None:
            return PrimaryResult(request_id=msg.request_id, ok=False, product=mm.PRODUCT,
                                 action=msg.action, strike_tick=int(tick), nav=nav,
                                 detail="NO_PORTFOLIO")
        if msg.action == "subscribe":
            shares = int(math.floor(amount / nav + 1e-9))
            cash = shares * nav
            if shares <= 0 or p.cash < cash - 1e-6:
                return PrimaryResult(request_id=msg.request_id, ok=False, product=mm.PRODUCT,
                                     action=msg.action, strike_tick=int(tick), nav=nav,
                                     detail="INSUFFICIENT_CASH")
            p.cash -= cash
            house = self.house()
            if house is not None:
                house.cash += cash
            p._book_signed_fill(mm.SYMBOL, nav, +shares, 1.0)
            f.shares_out += shares
            f.amortised_last += cash
            f.day_subscriptions += cash
            delivered = {mm.SYMBOL: shares}
            cash_to = -cash
            fee = 0.0
        else:
            if self.gated():
                return PrimaryResult(request_id=msg.request_id, ok=False, product=mm.PRODUCT,
                                     action=msg.action, strike_tick=int(tick), nav=nav,
                                     detail="MMF_GATED")
            held = int(p.positions.get(mm.SYMBOL, 0))
            shares = min(held, self.shares_for(amount))
            if shares <= 0:
                return PrimaryResult(request_id=msg.request_id, ok=False, product=mm.PRODUCT,
                                     action=msg.action, strike_tick=int(tick), nav=nav,
                                     detail="INSUFFICIENT_SHARES")
            fee_frac = self.fee_now()
            gross = shares * nav
            fee = gross * fee_frac
            pay = gross - fee
            raised = self._raise_cash(pay)
            if raised < pay - 1e-6:        # the fund ran out of assets: pro rata
                pay = raised
            house = self.house()
            if house is not None:
                house.cash -= pay
            p.cash += pay
            p._book_signed_fill(mm.SYMBOL, nav, -shares, 1.0)
            f.shares_out -= shares
            f.amortised_last -= pay
            f.day_redemptions += gross
            delivered = {mm.SYMBOL: -shares}
            cash_to = pay
            if fee_frac > 0:
                await self._announce_gate(fee_frac, False)
        self.strikes.append({"tick": int(tick), "bot": req.bot, "action": msg.action,
                             "shares": shares, "nav": nav, "cash": round(cash_to, 4),
                             "fee": round(fee, 4), "shadow": round(f.shadow, 6),
                             "session_tick": int(tick) - int(s.session_open_tick)})
        ws = s.clients.get(req.bot)
        if ws is not None:
            await s._send(ws, p.to_message(s.ref_prices, s.specs))
        return PrimaryResult(request_id=msg.request_id, ok=True, product=mm.PRODUCT,
                             action=msg.action, units=int(shares), strike_tick=int(tick),
                             nav=round(nav, 6), cash=round(cash_to, 6), delivered=delivered,
                             detail=f"fee {fee:.2f}" if fee else "")

    def _raise_cash(self, need: float) -> float:
        """Meet a redemption: the seat's cash, then T-bills, then CP sold to
        the house bond dealer at its bid. Returns the cash available."""
        p = self.house()
        if p is None:
            return 0.0
        have = max(0.0, self.fund_cash())
        if have >= need:
            return need
        for sym in BILLS + CP:
            if have >= need - 1e-6:
                break
            q = int(p.positions.get(sym, 0))
            if q <= 0 or sym not in self.s.books:
                continue
            bid = self._dealer_bid(sym)
            if bid <= 0:
                continue
            n = min(q, int(math.ceil((need - have) / bid)))
            spec = self.s.specs[sym]
            # A sale to the dealer: realised at the bid (the dealer holds it).
            clean_bid = bid / spec.multiplier - (self._dirty(sym) / spec.multiplier
                                                 - self._clean(sym))
            p._book_signed_fill(sym, clean_bid, -n, spec.multiplier)
            p.cash += n * bid
            self.accounts[DEALER] = self.accounts.get(DEALER, 0.0) - n * bid
            self.dealer_holdings[sym] = self.dealer_holdings.get(sym, 0) + n
            have += n * bid
            if not p.positions.get(sym):
                self.fund.amort.pop(sym, None)
        return min(have, need)

    def _dealer_bid(self, sym: str) -> float:
        """The house dealer's bid for one bond (dirty, $): the mark less its
        half-spread — CP's ×3 once a credit_cycle fired or the issuer defaulted."""
        dirty = self._dirty(sym)
        if sym in CP:
            half = DEALER_HALF_BP["cp"]
            cal = getattr(self.s, "calendar", None)
            stressed = any(getattr(e, "kind", "") == "credit_cycle" and getattr(e, "fired", False)
                           for e in (getattr(cal, "events", None) or ())) or \
                sym in self.s.market_state.defaults
            if stressed:
                half *= CP_STRESS_MULT
        else:
            half = DEALER_HALF_BP["bill"]
        return dirty * (1.0 - half / 1e4)

    # ── The tick, the day ────────────────────────────────────────────

    async def on_tick(self) -> None:
        """Seed / place shares, the shadow NAV and the break, strikes at
        boundaries (when no ETF engine drives the endpoint), MMF_NAV."""
        if not self.active:
            return
        s, f = self.s, self.fund
        if not f.seeded:
            self._seed()
            if not f.seeded:
                return
        if f.unplaced:
            self._place()
        f.shadow = self.shadow_nav()
        if not f.broken and mm.breaks(f.shadow):
            f.broken = True
            await self._announce_break()
        if f.broken:
            f.nav = mm.published_nav(f.shadow, True)
        mm.NAV[mm.SYMBOL] = f.nav
        st = int(s.tick) - int(s.session_open_tick)
        primary = getattr(s, "primary", None)
        etfs = getattr(s, "etfs", None)
        if primary is not None and primary.queue and not (etfs is not None and etfs.active):
            await primary.on_tick(int(s.tick))
        if st % (3 * self.strike_ticks) == self.strike_ticks // 4:
            # MMF_NAV every three strike windows, off the strike tick.
            w = self.wla()
            self.samples.append((st, f.nav, round(f.shadow, 8), round(w, 6)))
            await s._broadcast(self._nav_event(w))

    def _nav_event(self, w: float | None = None) -> SessionEvent:
        f = self.fund
        w = self.wla() if w is None else w
        return SessionEvent(
            event="MMF_NAV",
            message=(f"MMF NAV {f.nav:.4f} (shadow {f.shadow:.4f}, WLA {w:.0%})"
                     + (" — BROKEN" if f.broken else "")),
            data=self.public(w))

    def public(self, w: float | None = None) -> dict[str, Any]:
        """MarketData.mmf() shape: {nav, shadow_nav, wla, regime, gated, ...}."""
        f = self.fund
        return {"nav": round(f.nav, 6), "shadow_nav": round(f.shadow, 6),
                "wla": round(self.wla() if w is None else w, 6), "regime": self.regime,
                "gated": self.gated(), "fee": self.fee_now(), "broken": f.broken,
                "shares_out": round(f.shares_out, 2), "aum": round(self.aum(), 2)}

    async def _announce_break(self) -> None:
        f = self.fund
        self.events.append({"event": "BREAK_THE_BUCK", "tick": int(self.s.tick),
                            "session_tick": int(self.s.tick) - int(self.s.session_open_tick),
                            "shadow": round(f.shadow, 6)})
        logger.warning("MMF BREAKS THE BUCK  shadow NAV %.4f", f.shadow)
        await self.s._broadcast(SessionEvent(
            event="BREAK_THE_BUCK",
            message=(f"The house money fund BROKE THE BUCK: shadow NAV {f.shadow:.4f} "
                     f"< {mm.BREAK_LEVEL:.4f} — its NAV now floats"),
            data={"shadow_nav": round(f.shadow, 6), "nav": round(mm.published_nav(f.shadow, True), 4),
                  "tick": int(self.s.tick)}))

    async def _announce_gate(self, fee: float, gate: bool) -> None:
        f = self.fund
        key = (fee, gate, self.s.day_index())
        if self.events and self.events[-1].get("key") == list(key):
            return
        self.events.append({"event": "MMF_GATE", "tick": int(self.s.tick), "fee": fee,
                            "gated": gate, "key": list(key),
                            "session_tick": int(self.s.tick) - int(self.s.session_open_tick)})
        await self.s._broadcast(SessionEvent(
            event="MMF_GATE",
            message=(f"MMF: {'redemptions GATED until day ' + str(f.gate_until_day) if gate else ''}"
                     f"{'; ' if gate and fee else ''}"
                     f"{f'a {fee:.0%} liquidity fee on redemptions' if fee else ''}"),
            data={"fee": fee, "gated": gate, "regime": self.regime,
                  "gate_until_day": f.gate_until_day, "wla": round(self.wla(), 6),
                  "tick": int(self.s.tick)}))

    async def on_day(self, day: int) -> None:
        """Day boundary: amortisation, the dividend as new shares, the
        expense, the 2014 gate check, the day's flow counters."""
        if not self.active or not self.fund.seeded:
            return
        f = self.fund
        p = self.house()
        if p is None:
            return
        for sym, a in list(f.amort.items()):
            if sym not in self.s.books:
                f.amort.pop(sym, None)
                continue
            spec = self.s.specs[sym]
            left = int(spec.params["maturity_day"]) - int(day)
            f.amort[sym] = 100.0 if left <= 0 else a + (100.0 - a) / (left + 1)
        aum = self.aum()
        exp = mm.expense(aum, self.expense_ratio)
        p.cash -= exp
        self.accounts[SPONSOR] = self.accounts.get(SPONSOR, 0.0) + exp
        now = self.amortised_value()
        income = now - f.amortised_last + exp           # gross of the expense
        if not f.broken and f.shares_out > 0:
            new = mm.dividend_shares(income, aum, f.nav, self.expense_ratio)
            per = new / f.shares_out if f.shares_out else 0.0
            paid = 0
            for bot, hp in self.s.portfolios.items():
                q = int(hp.positions.get(mm.SYMBOL, 0))
                if q > 0:
                    d = int(q * per)
                    if d > 0:
                        hp._book_signed_fill(mm.SYMBOL, f.nav, +d, 1.0)
                        paid += d
            for bot, q in list(f.unplaced.items()):
                d = int(q * per)
                f.unplaced[bot] = q + d
                paid += d
            f.shares_out += paid
            f.dividends += paid
        f.amortised_last = self.amortised_value()
        w = self.wla()
        if self.regime == "2014" and w < mm.WLA_MIN:
            gate_on = mm.gate_allowed(self.regime, bool(self.cfg.get("gate", False)))
            if gate_on and not self.gated():
                f.gate_until_day = int(day) + int(self.cfg.get("gate_days", mm.GATE_DAYS)) - 1
            await self._announce_gate(mm.LIQUIDITY_FEE, gate_on and self.gated())
        f.history.append({"day": int(day), "nav": f.nav, "shadow": round(f.shadow, 6),
                          "wla": round(w, 6), "shares_out": round(f.shares_out, 2),
                          "redemptions": round(f.day_redemptions, 2),
                          "subscriptions": round(f.day_subscriptions, 2)})
        f.day_start_aum = self.aum()
        f.day_redemptions = f.day_subscriptions = 0.0

    def run(self, pct: float) -> int:
        """mmf_run: every house investor redeems `pct` of its holding at
        the next boundary. Returns the requests queued."""
        if not self.active:
            return 0
        primary = getattr(self.s, "primary", None)
        if primary is None:
            return 0
        from exchange.primary import PrimaryRequest
        n = 0
        for bot in self.investor_ids():
            p = self.s.portfolios.get(bot)
            if p is None:
                continue
            q = int(p.positions.get(mm.SYMBOL, 0))
            amount = math.floor(q * float(pct) * self.fund.nav)
            if amount <= 0:
                continue
            msg = PrimaryOrder(product=mm.PRODUCT, action="redeem_cash",
                               amount=float(amount), request_id=f"mmf_run:{bot}")
            primary._seq += 1
            req = PrimaryRequest(seq=primary._seq, bot=bot, msg=msg,
                                 arrival_tick=int(self.s.tick),
                                 ref=f"primary:{mm.PRODUCT}:{primary._seq}")
            prod = primary.products().get(mm.PRODUCT)
            if prod is None or prod.admit(bot, msg, primary.pending(product=mm.PRODUCT)):
                continue
            prod.encumber(req)
            primary.queue.append(req)
            n += 1
        self.runs.append({"tick": int(self.s.tick), "pct": float(pct), "requests": n})
        return n

    async def on_close(self) -> None:
        primary = getattr(self.s, "primary", None)
        if primary is not None and primary.queue and self.active:
            await primary.cancel_all("SESSION_CLOSED")

    # ── Persistence (season-file key "mmf") ──────────────────────────

    def to_dict(self) -> dict[str, Any]:
        if not self.fund.seeded:
            return {}
        return {"fund": self.fund.to_dict(),
                "accounts": {k: round(v, 6) for k, v in self.accounts.items()},
                "dealer": dict(self.dealer_holdings)}

    def restore(self, raw: Any, merge: bool = False) -> None:
        if not isinstance(raw, dict) or not raw.get("fund"):
            return
        if merge and self.fund.seeded:
            return
        try:
            self.fund = Fund.from_dict(raw["fund"])
            self.accounts = {str(k): float(v) for k, v in (raw.get("accounts") or {}).items()}
            self.dealer_holdings = {str(k): int(v) for k, v in (raw.get("dealer") or {}).items()}
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            logger.warning("Season file: unreadable mmf block (%s) — ignored", exc)
            self.fund = Fund()
            return
        mm.NAV[mm.SYMBOL] = self.fund.nav
