"""
exchange/repo.py — the venue side of funding weeks (M24, docs/MULTI_ASSET_
IMPLEMENTATION.md §24.0–§24.5, §24.8–§24.10).

One RepoEngine per ExchangeServer (``server.repo``). It owns:

* the week's listings (``configure``): the M10 Treasuries the collateral
  rules name, the T-bills ``TBILL_1M`` / ``TBILL_3M`` and the commercial
  paper ``CP_CORP_D_1M`` (zero-coupon M10 bonds), ``TIPS10Y`` (an M10 bond
  with ``params["linker"]``) and the three repo books; the shared
  FundingState and InflationState on the MarketState; the house MMF
  (``server.mmf``, exchange/mmf.py);
* the TICKET LEDGER (§24.2): one RepoTicket per repo fill — the lender's
  cash moves to the borrower at the fill, the borrower's bonds are
  ENCUMBERED IN PLACE on M22's ledger (``server.encumbrances``, reason
  ``repo_collateral``) in the fixed GC order, interest accrues per day
  boundary, margining runs every REPO_MARGIN_TICKS and at each boundary
  (more bonds, then cash collateral, then REPO_DEFAULT with the lender
  seizing the collateral at the mark), maturity repays N + interest and
  releases the bonds;
* the corridor and GC (§24.3): the house central bank's standing orders
  are a house bot's (sim/funding_bots.py, trader/flow_bots.py); the engine
  marks the books (GC fair = p + gc_spread clamped to [RRP, SRF]) and lets
  the central bank borrow against its off-venue Treasuries;
* specials, squeezes and fails (§24.4): short interest, specialness, the
  uncovered-short charge to ``house:securities_lender`` (replacing M10's
  borrow fee on the special bond), ``repo_squeeze`` and ``fails``;
* the funding events read from the scenario at their session tick
  (``repo_squeeze``, ``fails``, ``mmf_run``, and ``liquidity_crisis``'s GC
  widening and haircut multiplier), the CPI print's inflation leg (§24.7)
  and commercial paper defaulting with its issuer.

Collateral never leaves the borrower's book (§24.0): the borrower keeps
the price risk of its bonds and cannot sell them while they secure a loan.

Inert unless a scenario enables ``funding_enabled`` (which requires
``rates_enabled``): with no funding week every hook returns at once, no
symbol is listed, ``tickets`` is empty, M10's borrow fee and financing are
unchanged and no message is sent — the golden run is byte-identical.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import time
import types
from dataclasses import dataclass, field
from typing import Any

import exchange.config as config
import plugins.instruments.linkers as linkers
import plugins.instruments.repo as rp
from exchange.encumbrance import Encumbrance, ledger_of
from shared.messages import ErrorMsg, SessionEvent

logger = logging.getLogger("exchange.server")

FLAG = rp.GATE
SEC_LENDER = "house:securities_lender"
SOMA = "SOMA"                       # the central bank's off-venue portfolio

#: T-bills and commercial paper (§24.6): symbol → (name, days, rating,
#: issuer). Zero-coupon M10 bonds, listed with the flag, tradeable by all.
BILLS: dict[str, tuple[str, int, str, str | None]] = {
    "TBILL_1M": ("US T-bill 1M", 21, "GOVT", None),
    "TBILL_3M": ("US T-bill 3M", 63, "GOVT", None),
    "CP_CORP_D_1M": ("Corp D commercial paper 1M", 21, "BB", "CORP_D"),
}
BILL_COLORS: dict[str, str] = {"TBILL_1M": "#bae6fd", "TBILL_3M": "#7dd3fc",
                               "CP_CORP_D_1M": "#fdba74"}
TREASURIES: tuple[str, ...] = ("UST2Y", "UST5Y", "UST10Y", "UST30Y")


# ---------------------------------------------------------------------------
# The shared funding state (market_state.funding)
# ---------------------------------------------------------------------------

@dataclass
class FundingState:
    """What every venue on one registry prices the repo books from."""

    gc_spread_bp: float = 0.0
    haircuts: dict[str, float] = field(default_factory=lambda: dict(rp.DEFAULT_HAIRCUTS))
    special: dict[str, float] = field(default_factory=lambda: dict(rp.SPECIAL_DEFAULTS))
    max_repo_leverage: float = rp.MAX_REPO_LEVERAGE
    # liquidity_crisis: {widen_bp, haircut_mult, start, until} (session ticks)
    crisis: dict[str, float] | None = None
    # repo_squeeze: [{symbol, peak_bp, start, duration}] (session ticks)
    squeezes: list[dict[str, Any]] = field(default_factory=list)
    # venue key → bonds of the special symbol held short on that venue
    shorts: dict[str, float] = field(default_factory=dict)
    si: float = 0.0
    specialness_bp: float = 0.0
    session_tick: int = 0

    @classmethod
    def from_cfg(cls, cfg: dict[str, Any]) -> "FundingState":
        hc = dict(rp.DEFAULT_HAIRCUTS)
        hc.update({k: float(v) for k, v in (cfg.get("haircuts") or {}).items()})
        sp = dict(rp.SPECIAL_DEFAULTS)
        sp.update({k: float(v) for k, v in (cfg.get("special") or {}).items()
                   if k != "symbol"})
        return cls(gc_spread_bp=float(cfg.get("gc_spread_bp", 0.0) or 0.0),
                   haircuts=hc, special=sp,
                   max_repo_leverage=float(cfg.get("max_repo_leverage",
                                                   rp.MAX_REPO_LEVERAGE)))

    # -- the live adjustments ------------------------------------------

    def widen_bp(self, session_tick: int | None = None) -> float:
        t = self.session_tick if session_tick is None else int(session_tick)
        c = self.crisis
        if c and int(c["start"]) <= t < int(c["until"]):
            return float(c["widen_bp"])
        return 0.0

    def haircut_mult(self, session_tick: int | None = None) -> float:
        t = self.session_tick if session_tick is None else int(session_tick)
        c = self.crisis
        if c and int(c["start"]) <= t < int(c["until"]):
            return float(c["haircut_mult"])
        return 1.0

    def squeeze_bp(self, symbol: str = rp.SPECIAL_BOND,
                   session_tick: int | None = None) -> float:
        t = self.session_tick if session_tick is None else int(session_tick)
        return sum(rp.squeeze_bp(float(q["peak_bp"]), t - int(q["start"]),
                                 int(q["duration"]))
                   for q in self.squeezes if q.get("symbol", rp.SPECIAL_BOND) == symbol)

    def haircut(self, symbol: str) -> float:
        return rp.haircut_for(symbol, self.haircuts, self.haircut_mult())

    def to_dict(self) -> dict[str, Any]:
        return {"gc_spread_bp": self.gc_spread_bp, "haircuts": dict(self.haircuts),
                "special": dict(self.special),
                "max_repo_leverage": self.max_repo_leverage,
                "crisis": dict(self.crisis) if self.crisis else None,
                "squeezes": [dict(q) for q in self.squeezes],
                "si": round(self.si, 8), "specialness_bp": round(self.specialness_bp, 6)}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FundingState":
        st = cls(gc_spread_bp=float(raw.get("gc_spread_bp", 0.0)),
                 haircuts={str(k): float(v) for k, v in (raw.get("haircuts") or {}).items()}
                 or dict(rp.DEFAULT_HAIRCUTS),
                 special={str(k): float(v) for k, v in (raw.get("special") or {}).items()}
                 or dict(rp.SPECIAL_DEFAULTS),
                 max_repo_leverage=float(raw.get("max_repo_leverage", rp.MAX_REPO_LEVERAGE)))
        st.crisis = dict(raw["crisis"]) if raw.get("crisis") else None
        st.squeezes = [dict(q) for q in raw.get("squeezes") or []]
        st.si = float(raw.get("si", 0.0))
        st.specialness_bp = float(raw.get("specialness_bp", 0.0))
        return st


def state_of(ms: Any) -> FundingState | None:
    st = getattr(ms, "funding", None) if ms is not None else None
    return st if isinstance(st, FundingState) else None


def policy_rate(ms: Any) -> float | None:
    """p: the USD curve's overnight point (None without a curve)."""
    curve = (getattr(ms, "curves", None) or {}).get("USD")
    return rp.policy_rate(curve) if curve is not None else None


def fair_rate(symbol: str, ms: Any) -> float | None:
    """A repo book's model rate (a fraction), from the curve and the state."""
    st = state_of(ms)
    curve = (getattr(ms, "curves", None) or {}).get("USD")
    if st is None or curve is None:
        return None
    p = rp.policy_rate(curve)
    d = rp.REPOS.get(symbol)
    if d is None:
        return None
    widen = st.widen_bp()
    gc = rp.gc_rate(p, st.gc_spread_bp, widen)
    if d["collateral"] != "GC":
        return rp.special_rate(gc, st.specialness_bp)
    if int(d["term_days"]) > 0:
        return rp.term_rate(curve, int(d["term_days"]), st.gc_spread_bp, widen)
    return gc


def make_price_fn(symbol: str):
    """Pricer for one repo book: the model rate in PERCENT."""
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        ms = params.get("market")
        if ms is None:
            from plugins import arena
            ms = getattr(arena, "market_state", None)
        r = fair_rate(symbol, ms)
        return prev_price if r is None else round(r * 100.0, 8)

    price_fn.__name__ = f"repo_{symbol}"
    return price_fn


# ---------------------------------------------------------------------------
# Tickets
# ---------------------------------------------------------------------------

@dataclass
class RepoTicket:
    """One repo fill (§24.2)."""

    id: str
    symbol: str
    borrower: str                          # bot ids (house_cb / house_mmf allowed)
    lender: str
    contracts: int
    notional: float
    rate: float                            # a fraction
    start_tick: int
    maturity_tick: int                     # informational (the boundary's tick)
    start_day: int
    maturity_day: int                      # ON: the next day; term: start + term_days
    collateral: dict[str, int] = field(default_factory=dict)
    haircut: float = rp.DEFAULT_HAIRCUTS["GOVT"]
    status: str = "open"                   # open | failed | closed | defaulted
    accrued: float = 0.0
    accrued_to_day: int = 0
    cash_collateral: float = 0.0
    special: bool = False
    term_days: int = 0
    fail_days: int = 0
    fails_paid: float = 0.0
    margin_calls: int = 0
    closed_tick: int | None = None

    @property
    def live(self) -> bool:
        return self.status in ("open", "failed")

    def to_dict(self) -> dict[str, Any]:
        d = dataclasses.asdict(self)
        d["notional"] = round(self.notional, 6)
        d["accrued"] = round(self.accrued, 8)
        d["cash_collateral"] = round(self.cash_collateral, 8)
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "RepoTicket":
        names = {f.name for f in dataclasses.fields(cls)}
        kw = {k: v for k, v in raw.items() if k in names}
        kw["collateral"] = {str(k): int(v) for k, v in (raw.get("collateral") or {}).items()}
        return cls(**kw)


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

class RepoEngine:
    """Repo, the corridor, specials and the funding events on one venue."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self.enabled = False
        self.cfg: dict[str, Any] = {}
        self.tickets: dict[str, RepoTicket] = {}
        self._by_bot: dict[str, list[str]] = {}
        self.opened = 0                                  # tickets ever opened
        self.last: RepoTicket | None = None
        self._seq = 0
        # Venue accounts that are not seats: the securities lender (the
        # uncovered-short charge), fails charges are seat-to-seat.
        self.accounts: dict[str, float] = {}
        # The scenario's funding events: [(session tick, index, event)].
        self.events: list[tuple[int, int, dict[str, Any]]] = []
        self._fired: set[int] = set()
        self.fails_armed: dict[str, float] = {}         # symbol → pct
        self.history: list[dict[str, Any]] = []         # closed / defaulted tickets
        self.prints: list[tuple[int, str, float]] = []  # (session tick, sym, rate)
        self.special_charges: dict[str, float] = {}     # bot → paid
        # (session tick, ticket, borrower, kind) per margin call / default.
        self.margin_log: list[tuple[int, str, str, str]] = []
        self.tick_ms: list[float] = []
        self._extra = None
        self._box: list[tuple[str, SessionEvent]] = []      # owner-only events

    # ── State ────────────────────────────────────────────────────────

    @property
    def active(self) -> bool:
        return self.enabled and state_of(self.s.market_state) is not None

    @property
    def state(self) -> FundingState:
        st = state_of(self.s.market_state)
        if st is None:
            st = FundingState()
            self.s.market_state.funding = st
        return st

    @property
    def margin_ticks(self) -> int:
        return max(1, int(self.cfg.get("margin_ticks") or config.REPO_MARGIN_TICKS))

    def session_tick(self) -> int:
        return int(self.s.tick) - int(getattr(self.s, "session_open_tick", 0) or 0)

    def venue_key(self) -> str:
        return f"venue:{id(self.s)}"

    def is_cb(self, bot: str) -> bool:
        """The house central bank: an env-listed id that is also a house bot."""
        return bot in config.REPO_HOUSE_CB_IDS and config.is_house_bot(bot)

    def house_exempt(self, team_id: str, symbol: str) -> bool:
        """The corridor's backstop, the house MMF and the house bond dealer
        are the market's furniture: no per-symbol position limit on a repo
        book or a bond for them in a funding week (env-only house bots)."""
        if not self.active or not config.is_house_bot(team_id):
            return False
        spec = self.s.specs[symbol]
        return rp.handles(spec) or spec.asset_class == "bond"

    def issue(self, bot: str, symbol: str, qty: int) -> float:
        """Primary issuance to a HOUSE seat (the dealer's / the fund's stock):
        `qty` bonds at the model price, paid to house:treasury. Returns the
        cash paid (0 if refused)."""
        p = self.s.portfolios.get(bot)
        if not self.active or p is None or not config.is_house_bot(bot) or qty <= 0 \
                or symbol not in self.s.books:
            return 0.0
        spec = self.s.specs[symbol]
        clean = float(self.s.registry.prices.get(symbol) or self.s.ref_prices.get(symbol) or 0.0)
        if clean <= 0:
            return 0.0
        unit = self.bond_dirty(symbol)
        p._book_signed_fill(symbol, clean, int(qty), spec.multiplier)
        p.cash -= unit * qty
        self.accounts["house:treasury"] = self.accounts.get("house:treasury", 0.0) + unit * qty
        return unit * qty

    def symbols(self) -> list[str]:
        return [s for s in self.s.books if rp.handles(self.s.specs[s])]

    # ── Configuration ────────────────────────────────────────────────

    def configure(self, scen: Any) -> list[str]:
        """set_scenario hook: a funding week lists its instruments and seeds
        the shared state; any other week turns the engine off. Returns the
        newly listed symbols (announced by set_week)."""
        s = self.s
        if not (scen.flag(FLAG) and scen.flag("rates_enabled")):
            self.enabled = False
            self.cfg = {}
            self.events = []
            self._unhook()
            mmf = getattr(s, "mmf", None)
            if mmf is not None:
                mmf.configure(scen, None)
            return []
        import exchange.rates as rates
        self.cfg = dict(getattr(scen, "funding", None) or {})
        ms = s.market_state
        if not ms.active:
            rates.activate(s, scen)
        if state_of(ms) is None:
            ms.funding = FundingState.from_cfg(self.cfg)
        if linkers.state_of(ms) is None:
            ms.inflation = linkers.InflationState.from_block(self.cfg.get("inflation"),
                                                             s.day_index())
        listed = self._ensure_treasuries()
        if scen.flag("futures_enabled") and "ZN" not in s.books:
            # The Treasury basis trade's other leg (§24.5): M10's ZN.
            listed += rates.list_instruments(s, types.SimpleNamespace(instruments=[
                {"symbol": "ZN", "class": "future", "underlying": "UST10Y"}]))
        listed += self._list_bills()
        listed += self._list_linkers()
        for sym in self.cfg.get("list") or list(rp.REPOS):
            out = self._list_repo(sym)
            if out:
                listed.append(out)
        self.events = sorted(
            [(int(ev.get("tick", 0)), i, dict(ev))
             for i, ev in enumerate(getattr(scen, "events", None) or [])
             if isinstance(ev, dict) and ev.get("kind") in (
                 "repo_squeeze", "fails", "mmf_run", "liquidity_crisis")],
            key=lambda x: (x[0], x[1]))
        self._fired = set()
        self.enabled = True
        self._hook()
        mmf = getattr(s, "mmf", None)
        if mmf is not None:
            listed += mmf.configure(scen, self.cfg.get("mmf") or {})
        if listed:
            logger.info("FUNDING LISTED  %s (day %d)", ", ".join(listed), s.day_index())
        return listed

    def _hook(self) -> None:
        import exchange.instruments as instruments
        if self._extra is None:
            self._extra = self.extra_value
        if self._extra not in instruments.PORTFOLIO_EXTRAS:
            instruments.PORTFOLIO_EXTRAS.append(self._extra)

    def _unhook(self) -> None:
        import exchange.instruments as instruments
        if self._extra is not None and self._extra in instruments.PORTFOLIO_EXTRAS:
            instruments.PORTFOLIO_EXTRAS.remove(self._extra)

    def _ensure_treasuries(self) -> list[str]:
        import exchange.rates as rates
        missing = [m for m in TREASURIES if m not in self.s.books]
        if not missing:
            return []
        return rates.list_instruments(self.s, types.SimpleNamespace(
            instruments=[{"bonds": "treasuries", "symbols": missing}]))

    def _list_bond(self, spec: Any, color: str) -> str | None:
        """List one bond-class spec the way exchange/rates.list_instruments
        does (rating on the credit state, registered once per registry)."""
        import plugins.instruments.rates_integration as ri
        s, ms, reg = self.s, self.s.market_state, self.s.registry
        sym = spec.symbol
        if sym in s.books:
            return None
        if ms.credit is not None:
            ms.credit.set_rating(sym, str(spec.params.get("rating", "GOVT")))
            ms.defaults.pop(sym, None)
        existing = reg.spec_for(sym)
        register = existing is None or existing.asset_class != "bond"
        if not register:
            spec = existing
        base = (ri.model_price(spec, ms, reg) if register else reg.prices.get(sym)) or 100.0
        s._list_instrument(spec, ri.make_price_fn(spec), base, color,
                           tick_order=ri.tick_order(spec), register=register)
        s._record_listing(s.specs[sym], base, color, "scenario")
        return sym

    def _list_bills(self) -> list[str]:
        import plugins.instruments.rates_integration as ri
        today = self.s.day_index()
        out = []
        for sym, (name, days, rating, issuer) in BILLS.items():
            spec = ri.bond_spec(sym, name, coupon=0.0, maturity_day=today + days,
                                issue_day=today, rating=rating)
            params = dict(spec.params, gate=FLAG, bill=True)
            if issuer:
                params.update(issuer=issuer, cp=True)
            spec = dataclasses.replace(spec, params=params)
            got = self._list_bond(spec, BILL_COLORS.get(sym, "#bae6fd"))
            if got:
                out.append(got)
            if issuer:
                self._tag_cp(issuer, sym)
        return out

    def _tag_cp(self, issuer: str, sym: str) -> None:
        """M21's issuer map (soft): CP defaults with its issuer."""
        credit = getattr(self.s.market_state, "credit", None)
        iss = (getattr(credit, "issuers", None) or {}).get(issuer)
        if iss is not None and sym not in iss.symbols:
            iss.symbols.append(sym)

    def _list_linkers(self) -> list[str]:
        st = linkers.state_of(self.s.market_state)
        today = self.s.day_index()
        out = []
        for sym in linkers.LINKERS:
            existing = self.s.registry.spec_for(sym)
            cpi0 = (float(existing.params["cpi0"]) if linkers.is_linker(existing)
                    else (st.cpi_ref if st is not None else linkers.DEFAULT_CPI))
            got = self._list_bond(linkers.tips_spec(sym, today, cpi0),
                                  linkers.COLORS.get(sym, "#fda4af"))
            if got:
                out.append(got)
        return out

    def _list_repo(self, sym: str) -> str | None:
        s = self.s
        if sym in s.books:
            return None
        h = self.state.haircuts.get("GOVT", rp.DEFAULT_HAIRCUTS["GOVT"])
        spec = rp.repo_spec(sym, haircut=h)
        existing = s.registry.spec_for(sym)
        register = existing is None or not rp.handles(existing)
        if not register:
            spec = existing
        r = fair_rate(sym, s.market_state)
        base = round((r if r is not None else 0.05) * 100.0, 8)
        color = rp.REPOS[sym]["color"]
        s._list_instrument(spec, make_price_fn(sym), base, color,
                           tick_order=rp.TICK_ORDER, register=register)
        s._record_listing(s.specs[sym], base, color, "scenario")
        return sym

    # ── Valuation ────────────────────────────────────────────────────

    def bond_dirty(self, sym: str) -> float:
        """Dirty value of ONE bond at the venue mark (clean + accrued) ×
        multiplier — linkers × their index ratio."""
        import plugins.instruments.rates_integration as ri
        spec = self.s.specs[sym]
        px = float(self.s.ref_prices.get(sym) or self.s.registry.prices.get(sym) or 0.0)
        val = (px + ri.accrued(spec, self.s.market_state)) * spec.multiplier
        if linkers.is_linker(spec):
            val *= linkers.ir_of(spec, self.s.market_state)
        return val

    def collateral_value(self, t: RepoTicket, haircut: bool = True) -> float:
        st = self.state
        v = 0.0
        for sym, q in t.collateral.items():
            if sym == SOMA or sym not in self.s.books:
                continue
            h = st.haircut(sym) if haircut else 0.0
            v += q * self.bond_dirty(sym) * (1.0 - h)
        return v + t.cash_collateral

    def owed(self, t: RepoTicket) -> float:
        return t.notional + t.accrued

    def mtm_borrower(self, t: RepoTicket) -> float:
        """A term ticket's MTM to the borrower (0 overnight / once matured)."""
        if t.term_days <= 0 or not t.live:
            return 0.0
        ms = self.s.market_state
        curve = (getattr(ms, "curves", None) or {}).get("USD")
        if curve is None:
            return 0.0
        days_rem = max(0, t.maturity_day - self.s.day_index())
        if days_rem <= 0:
            return 0.0
        st = self.state
        r_mark = rp.term_rate(curve, days_rem, st.gc_spread_bp, st.widen_bp())
        tau = days_rem / rp.DAYS_PER_YEAR
        return rp.term_mtm(t.notional, t.rate, r_mark, tau, curve.df(tau))

    def extra_value(self, portfolio: Any) -> float:
        """PORTFOLIO_EXTRAS hook: the seat's tickets' accrued interest, term
        MTM and cash collateral (0 for a portfolio of another venue)."""
        bot = getattr(portfolio, "team_id", "")
        ids = self._by_bot.get(bot)
        if not ids or self.s.portfolios.get(bot) is not portfolio:
            return 0.0
        total = 0.0
        for tid in ids:
            t = self.tickets.get(tid)
            if t is None or not t.live:
                continue
            mtm = self.mtm_borrower(t)
            if t.borrower == bot:
                total += -t.accrued + mtm + t.cash_collateral
            if t.lender == bot:
                total += t.accrued - mtm
        return total

    def open_tickets(self, bot: str | None = None, role: str | None = None) -> list[RepoTicket]:
        ids = self._by_bot.get(bot, []) if bot is not None else list(self.tickets)
        out = []
        for tid in ids:
            t = self.tickets.get(tid)
            if t is None or not t.live:
                continue
            if role == "borrower" and t.borrower != bot:
                continue
            if role == "lender" and t.lender != bot:
                continue
            out.append(t)
        return out

    def position(self, bot: str, symbol: str) -> int:
        """Net open contracts (+ borrowed) — what the CLOB position shows."""
        n = 0
        for t in self.open_tickets(bot):
            if t.symbol != symbol:
                continue
            if t.borrower == bot:
                n += t.contracts
            if t.lender == bot:
                n -= t.contracts
        return n

    def open_borrowing(self, bot: str) -> float:
        return sum(t.notional for t in self.open_tickets(bot, "borrower"))

    def firm_repo(self, seats: Any) -> dict[str, float]:
        """A firm's repo book across its seats (§24.5): borrowed, of which
        overnight, and lent."""
        out = {"borrowed": 0.0, "on_borrowed": 0.0, "lent": 0.0}
        for bot in seats:
            for t in self.open_tickets(bot):
                if t.borrower == bot:
                    out["borrowed"] += t.notional
                    if t.term_days <= 0:
                        out["on_borrowed"] += t.notional
                if t.lender == bot:
                    out["lent"] += t.notional
        return out

    def pb_value(self, bot: str, symbol: str) -> float:
        """A repo position as the prime broker sees it (§24.5): lent cash
        is owed back in full; a borrowing only for its haircut shortfall
        (owed − the haircut value of the encumbered collateral)."""
        v = 0.0
        for t in self.open_tickets(bot):
            if t.symbol != symbol:
                continue
            if t.lender == bot:
                v += t.notional + t.accrued
            if t.borrower == bot:
                v -= max(0.0, self.owed(t) - self.collateral_value(t))
        return v

    # ── Collateral ───────────────────────────────────────────────────

    def available_value(self, bot: str, symbol: str) -> float:
        """Haircut value of the seat's unencumbered collateral eligible for
        `symbol`'s book."""
        p = self.s.portfolios.get(bot)
        if p is None:
            return 0.0
        led = ledger_of(self.s)
        st = self.state
        total = 0.0
        for sym in rp.eligible(self.s.specs[symbol]):
            if sym not in self.s.books or sym in self.s.market_state.defaults:
                continue
            free = led.available(p, sym, self.s.tick)
            if free > 0:
                total += free * self.bond_dirty(sym) * (1.0 - st.haircut(sym))
        return total

    def allocate_collateral(self, borrower: str, symbol: str, notional: float
                            ) -> dict[str, int] | None:
        """Bonds (symbol → qty) of `borrower`'s unencumbered eligible holdings
        whose haircut value covers `notional`, in the fixed GC order (for a
        special, UST10Y only). None if they do not; nothing is encumbered."""
        p = self.s.portfolios.get(borrower)
        if p is None:
            return None
        led = ledger_of(self.s)
        st = self.state
        left = float(notional)
        out: dict[str, int] = {}
        for sym in rp.eligible(self.s.specs[symbol]):
            if left <= 1e-6:
                break
            if sym not in self.s.books or sym in self.s.market_state.defaults:
                continue
            free = led.available(p, sym, self.s.tick)
            unit = self.bond_dirty(sym) * (1.0 - st.haircut(sym))
            if free <= 0 or unit <= 0:
                continue
            take = min(free, rp.bonds_for(left, unit))
            out[sym] = take
            left -= take * unit
        return out if left <= 1e-6 else None

    def _encumber(self, t: RepoTicket, coll: dict[str, int]) -> None:
        led = ledger_of(self.s)
        for sym, q in coll.items():
            if q <= 0 or sym == SOMA:
                continue
            led.add(t.borrower, sym, Encumbrance(qty=int(q), reason="repo_collateral",
                                                 ref=t.id))
            t.collateral[sym] = t.collateral.get(sym, 0) + int(q)

    def _release(self, t: RepoTicket) -> None:
        ledger_of(self.s).release(t.borrower, t.id)

    # ── Pre-trade (§24.2 rule 1, §24.8) ──────────────────────────────

    def pretrade_check(self, team_id: str, portfolio: Any, spec: Any, msg: Any
                       ) -> ErrorMsg | None:
        """REPO_NO_COLLATERAL (a borrow beyond the seat's collateral, resting
        borrows counted), REPO_LIMIT (open borrowing > max_repo_leverage ×
        net worth) and INSUFFICIENT_CASH for a lend. House bots are exempt."""
        if not self.active or config.is_house_bot(team_id):
            return None
        n = rp.notional_of(spec)
        book = self.s.books.get(msg.symbol)
        mine = lambda t: t                                    # noqa: E731
        if msg.side == "buy":
            resting = 0
            for sym in self.symbols():
                b = self.s.books.get(sym)
                if b is not None and set(rp.eligible(self.s.specs[sym])) & set(
                        rp.eligible(spec)):
                    resting += b.open_quantity(team_id, "buy", mine)
            need = (resting + int(msg.quantity)) * n
            have = self.available_value(team_id, msg.symbol)
            if need > have + 1e-6:
                return ErrorMsg(code="REPO_NO_COLLATERAL", message=(
                    f"Borrowing ${need:,.0f} on {msg.symbol} (resting borrows "
                    f"counted) needs collateral worth that after haircuts; your "
                    f"unencumbered {'/'.join(rp.eligible(spec)) if rp.is_special(spec) else 'GC'}"
                    f" bonds are worth ${have:,.0f}"))
            nw = portfolio.net_worth(self.s.ref_prices, specs=self.s.specs)
            lev = float(self.state.max_repo_leverage)
            all_resting = sum(self.s.books[sym].open_quantity(team_id, "buy", mine)
                              for sym in self.symbols())
            borrowing = self.open_borrowing(team_id) + (all_resting + int(msg.quantity)) * n
            if lev > 0 and borrowing > lev * max(nw, 0.0) + 1e-6:
                return ErrorMsg(code="REPO_LIMIT", message=(
                    f"Open repo borrowing would reach ${borrowing:,.0f}, over "
                    f"{lev:g}× your net worth ${nw:,.0f}"))
            return self._firm_leverage_error(team_id, int(msg.quantity) * n)
        resting = book.open_quantity(team_id, "sell", mine) if book is not None else 0
        need = (resting + int(msg.quantity)) * n
        if portfolio.cash < need - 1e-6:
            return ErrorMsg(code="INSUFFICIENT_CASH", message=(
                f"Lending ${need:,.0f} on {msg.symbol} (resting lends counted) "
                f"needs the cash; you have ${portfolio.cash:,.2f}"))
        return None

    def _firm_leverage_error(self, team_id: str, extra: float) -> ErrorMsg | None:
        """firms.limits["repo_leverage"] (§24.5): a firm's open repo
        borrowing (all seats, + this order) / its equity."""
        firms = getattr(self.s, "firms", None)
        if firms is None or not getattr(firms, "active", False):
            return None
        lim = float((getattr(firms, "limits", None) or {}).get("repo_leverage") or 0.0)
        fid = firms.seat_firm.get(team_id)
        firm = firms.firms.get(fid) if fid else None
        if lim <= 0 or firm is None:
            return None
        equity = float(firm.balance_sheet.equity)
        borrowed = self.firm_repo(firm.seats)["borrowed"] + float(extra)
        if borrowed > lim * max(equity, 0.0) + 1e-6:
            return ErrorMsg(code="REPO_LIMIT", message=(
                f"{firm.id}'s open repo borrowing would reach ${borrowed:,.0f}, over "
                f"its repo_leverage limit {lim:g}× equity ${equity:,.0f}"))
        return None

    # ── Fills (§24.2 rule 1) ─────────────────────────────────────────

    def on_fill(self, trade: Any, spec: Any) -> RepoTicket | None:
        """One ticket per fill: the cash moved in apply_fill (lender →
        borrower); the borrower's collateral is encumbered here."""
        if not self.active or not rp.handles(spec):
            return None
        s = self.s
        self._seq += 1
        day = s.day_index()
        term = int(spec.params.get("term_days", 0))
        mat_day = day + (term if term > 0 else 1)
        tpd = max(1, int(config.TICKS_PER_DAY))
        open_t = int(getattr(s, "session_open_tick", 0) or 0)
        t = RepoTicket(
            id=f"R{self._seq:05d}", symbol=trade.symbol, borrower=trade.buyer_id,
            lender=trade.seller_id, contracts=int(trade.quantity),
            notional=int(trade.quantity) * rp.notional_of(spec),
            rate=float(trade.price) / 100.0, start_tick=int(s.tick),
            maturity_tick=open_t + (mat_day - int(getattr(s, "day_offset", 0))) * tpd,
            start_day=day, maturity_day=mat_day,
            haircut=float(spec.params.get("haircut", rp.DEFAULT_HAIRCUTS["GOVT"])),
            accrued_to_day=day, special=rp.is_special(spec), term_days=term)
        self.tickets[t.id] = t
        self.last = t
        self.opened += 1
        for bot in {t.borrower, t.lender}:
            self._by_bot.setdefault(bot, []).append(t.id)
        if self.is_cb(t.borrower):
            t.collateral = {SOMA: 0}           # off-venue Treasuries
        else:
            coll = self.allocate_collateral(t.borrower, t.symbol, t.notional)
            if coll is None:
                # The bonds were sold since the borrow rested: pledge what
                # there is; the margin check right below tops it up or defaults.
                coll = self._allocate_partial(t.borrower, t.symbol)
            self._encumber(t, coll)
        self.prints.append((self.session_tick(), t.symbol, float(trade.price)))
        self._tape("open", t)
        if not self.is_cb(t.borrower) and self.collateral_value(t) < self.owed(t) - 1e-6:
            self._margin(t)
        return t

    def _allocate_partial(self, bot: str, symbol: str) -> dict[str, int]:
        p = self.s.portfolios.get(bot)
        led = ledger_of(self.s)
        out = {}
        for sym in rp.eligible(self.s.specs[symbol]):
            if p is None or sym not in self.s.books:
                continue
            free = led.available(p, sym, self.s.tick)
            if free > 0:
                out[sym] = free
        return out

    # ── Margining and default (§24.2 rule 4) ─────────────────────────

    def _margin(self, t: RepoTicket) -> str:
        """Top the ticket's collateral back to N + accrued: more bonds, then
        the borrower's settled cash, else default. Returns what happened:
        "ok" | "bonds" | "cash" | "default"."""
        if not t.live or self.is_cb(t.borrower):
            return "ok"
        short = self.owed(t) - self.collateral_value(t)
        if short <= 1e-6:
            return "ok"
        kind = "ok"
        extra = self.allocate_collateral(t.borrower, t.symbol, short)
        if extra is None:
            part = self._allocate_partial(t.borrower, t.symbol)
            if part:
                self._encumber(t, part)
                kind = "bonds"
        else:
            self._encumber(t, extra)
            kind = "bonds"
        short = self.owed(t) - self.collateral_value(t)
        if short > 1e-6:
            p = self.s.portfolios.get(t.borrower)
            cash = max(0.0, float(p.cash)) if p is not None else 0.0
            take = min(cash, short)
            if take > 0:
                p.cash -= take
                t.cash_collateral += take
                kind = "cash"
                short -= take
        if short > 1e-6:
            self.margin_log.append((self.session_tick(), t.id, t.borrower, "default"))
            self._default(t, "margin")
            return "default"
        t.margin_calls += 1
        self.margin_log.append((self.session_tick(), t.id, t.borrower, kind))
        self._tape("margin", t, kind=kind)
        self._notify(t.borrower, SessionEvent(
            event="REPO_MARGIN_CALL",
            message=(f"Repo margin call on {t.id} ({t.symbol}): collateral topped "
                     f"up with {'more bonds' if kind == 'bonds' else 'cash'}"),
            data={"ticket": t.id, "symbol": t.symbol, "kind": kind,
                  "collateral": dict(t.collateral),
                  "cash_collateral": round(t.cash_collateral, 2),
                  "owed": round(self.owed(t), 2), "tick": int(self.s.tick)}))
        return kind

    def _default(self, t: RepoTicket, reason: str) -> None:
        """Repo default: the lender seizes the encumbered bonds at the mark
        (and any cash collateral), the ticket closes at N + accrued, any
        shortfall is the borrower's negative cash (normal maintenance path)."""
        s = self.s
        b = s.portfolios.get(t.borrower)
        lnd = s.portfolios.get(t.lender)
        self._release(t)
        seized: dict[str, int] = {}
        value = t.cash_collateral
        for sym, q in t.collateral.items():
            if sym == SOMA or q <= 0 or b is None or lnd is None:
                continue
            q = min(int(q), max(0, int(b.positions.get(sym, 0))))
            if q <= 0:
                continue
            spec = s.specs[sym]
            mark = float(s.ref_prices.get(sym) or s.registry.prices.get(sym) or 0.0)
            # The M19 seizure primitive's bookkeeping (bank_engine._seize):
            # the holding moves at the mark — seized, not sold.
            b._book_signed_fill(sym, mark, -q, spec.multiplier)
            lnd._book_signed_fill(sym, mark, +q, spec.multiplier)
            value += q * self.bond_dirty(sym)
            seized[sym] = q
            s._record_aux(type="forced_close", team_id=t.borrower, symbol=sym,
                          qty=q, price=round(mark, 6), reason="repo_default",
                          tick=int(s.tick), to=t.lender)
        owed = self.owed(t)
        diff = owed - value          # > 0: the borrower still owes the lender
        if b is not None:
            b.cash -= diff
        if lnd is not None:
            lnd.cash += diff
        self._close_positions(t)
        t.status = "defaulted"
        t.closed_tick = int(s.tick)
        t.cash_collateral = 0.0
        self._retire(t)
        self._tape("default", t, reason=reason, seized=seized,
                   value=round(value, 2), shortfall=round(max(0.0, diff), 2))
        ev = SessionEvent(
            event="REPO_DEFAULT",
            message=(f"REPO DEFAULT on {t.id} ({t.symbol}): {t.lender} seizes "
                     f"{', '.join(f'{q:,} {k}' for k, q in seized.items()) or 'the collateral'}"
                     f" against ${owed:,.0f} owed"),
            data={"ticket": t.id, "symbol": t.symbol, "borrower": t.borrower,
                  "lender": t.lender, "seized": seized, "owed": round(owed, 2),
                  "collateral_value": round(value, 2),
                  "shortfall": round(max(0.0, diff), 2), "reason": reason,
                  "tick": int(s.tick)})
        self._notify(t.borrower, ev)
        self._notify(t.lender, ev)
        logger.warning("REPO DEFAULT  %s %s borrower=%s lender=%s owed %.2f collateral %.2f",
                       t.id, t.symbol, t.borrower, t.lender, owed, value)

    def _retire(self, t: RepoTicket) -> None:
        """A closed / defaulted ticket leaves the live ledger (kept in
        `history`), so per-seat valuation never walks dead tickets."""
        self.history.append(t.to_dict())
        self.tickets.pop(t.id, None)
        for bot in {t.borrower, t.lender}:
            ids = self._by_bot.get(bot)
            if ids and t.id in ids:
                ids.remove(t.id)

    def _close_positions(self, t: RepoTicket) -> None:
        """Take the ticket's contracts off both books' positions (no cash)."""
        for bot, sign in ((t.borrower, -1), (t.lender, +1)):
            p = self.s.portfolios.get(bot)
            if p is None:
                continue
            q = int(p.positions.get(t.symbol, 0)) + sign * t.contracts
            p.positions[t.symbol] = q
            if q == 0:
                p.avg_cost.pop(t.symbol, None)

    def _settle(self, t: RepoTicket) -> None:
        """Maturity (§24.2 rule 3): the borrower repays N + interest; the
        collateral (and cash collateral) is released."""
        s = self.s
        b = s.portfolios.get(t.borrower)
        lnd = s.portfolios.get(t.lender)
        owed = self.owed(t)
        if b is not None:
            b.cash += t.cash_collateral - owed
        if lnd is not None:
            lnd.cash += owed
        self._release(t)
        self._close_positions(t)
        t.status = "closed"
        t.closed_tick = int(s.tick)
        t.cash_collateral = 0.0
        self._retire(t)
        self._tape("close", t, repaid=round(owed, 2))

    def on_liquidation(self, team_id: str) -> None:
        """A forced liquidation sells nothing encumbered: every ticket the
        seat borrowed on defaults first (the lender takes the bonds)."""
        if not self.active:
            return
        for t in self.open_tickets(team_id, "borrower"):
            self._default(t, "liquidation")

    def before_forced_sale(self, team_id: str, symbol: str) -> None:
        """A forced slice of `symbol` (M18/M19 deleveraging): tickets it
        secures default first."""
        if not self.active:
            return
        for t in self.open_tickets(team_id, "borrower"):
            if symbol in t.collateral:
                self._default(t, "forced_sale")

    # ── The tick, the day ────────────────────────────────────────────

    async def on_tick(self) -> None:
        """Every session tick: the funding events, short interest and
        specialness, the uncovered-short charge, margining on cadence."""
        if not self.active:
            return
        t0 = time.perf_counter()
        st = self.state
        tick = self.session_tick()
        st.session_tick = tick
        await self._fire_events(tick)
        self._update_specials()
        accrue = self.s.scenario.week > 0 and self.s.scenario.scoring_counts
        if accrue:
            self._charge_uncovered_shorts()
        # Margining every REPO_MARGIN_TICKS per ticket, the tickets spread
        # over the window by their sequence number (one pass would put the
        # whole book's checks on one tick); every ticket at each boundary.
        if tick > 0:
            n = self.margin_ticks
            for t in list(self.open_tickets()):
                if (tick + int(t.id[1:] or 0)) % n == 0:
                    self._margin(t)
        await self._flush()
        mmf = getattr(self.s, "mmf", None)
        if mmf is not None and mmf.active:
            await mmf.on_tick()
        self.tick_ms.append((time.perf_counter() - t0) * 1e3)

    async def on_day(self, day: int) -> None:
        """Day boundary: interest accrues, fails pay their charge or cure,
        maturities settle (some special tickets fail), then margining."""
        if not self.active:
            return
        s = self.s
        p = policy_rate(s.market_state) or 0.0
        inf = linkers.state_of(s.market_state)
        if inf is not None:
            inf.accrete(day)
        for t in list(self.open_tickets()):
            if t.status == "failed":
                self._fail_day(t, p, day)
                continue
            end = min(int(day), int(t.maturity_day))
            n = end - int(t.accrued_to_day)
            if n > 0:
                t.accrued += rp.interest(t.notional, t.rate, n)
                t.accrued_to_day = end
            if day >= t.maturity_day:
                pct = self.fails_armed.get(t.symbol, 0.0)
                if t.special and pct > 0 and rp.fails_draw(t.id, pct, self.s.session_open_tick):
                    t.status = "failed"
                    t.fail_days = 0
                    self._tape("fail", t)
                    ev = SessionEvent(
                        event="REPO_FAIL",
                        message=(f"{t.id} ({t.symbol}) FAILED at maturity: the "
                                 f"bonds were not returned — the ticket rolls day "
                                 f"by day, no interest for the extension, fails "
                                 f"charge {max(0.0, rp.FAILS_CHARGE_REF - p) * 100:.2f}%"),
                        data={"ticket": t.id, "symbol": t.symbol, "borrower": t.borrower,
                              "lender": t.lender,
                              "fails_charge_rate": round(max(0.0, rp.FAILS_CHARGE_REF - p), 6),
                              "tick": int(s.tick)})
                    self._notify(t.borrower, ev)
                    self._notify(t.lender, ev)
                    continue
                self._settle(t)
        self.fails_armed.clear()
        for t in list(self.open_tickets()):
            self._margin(t)
        await self._flush()
        mmf = getattr(s, "mmf", None)
        if mmf is not None and mmf.active:
            await mmf.on_day(day)

    def _fail_day(self, t: RepoTicket, p: float, day: int) -> None:
        """One more day of a fail: the failing cash lender pays the fails
        charge to the bond owner; it cures at a boundary where it is no
        longer short the bond (it holds what it must return)."""
        s = self.s
        t.fail_days += 1
        value = sum(q * self.bond_dirty(sym) for sym, q in t.collateral.items()
                    if sym in s.books)
        charge = rp.fails_charge(p, value)
        if charge > 0:
            lnd = s.portfolios.get(t.lender)
            b = s.portfolios.get(t.borrower)
            if lnd is not None:
                lnd.cash -= charge
            if b is not None:
                b.cash += charge
            t.fails_paid += charge
        lnd = s.portfolios.get(t.lender)
        held = sum(int(lnd.positions.get(sym, 0)) for sym in t.collateral) if lnd else 0
        self._tape("fail_day", t, charge=round(charge, 4))
        if held >= 0:
            t.status = "open"
            self._settle(t)

    async def on_close(self) -> None:
        """Session close: the repo market closes with the block — every open
        ticket settles with the interest due to today (at least one day for
        an overnight ticket), so nothing carries into a week without repo."""
        if not self.active:
            return
        day = self.s.day_index()
        for t in list(self.open_tickets()):
            if t.status == "open":           # a fail earns nothing more
                end = min(max(int(day), int(t.start_day) + 1), int(t.maturity_day))
                n = end - int(t.accrued_to_day)
                if n > 0:
                    t.accrued += rp.interest(t.notional, t.rate, n)
                    t.accrued_to_day = end
            t.status = "open"
            self._settle(t)
        await self._flush()

    # ── Specials (§24.4) ─────────────────────────────────────────────

    def covered_bonds(self, bot: str) -> int:
        """Bonds of the special a seat has borrowed: what its LENT special
        tickets secure (lending cash against UST10Y = borrowing the bond)."""
        return sum(sum(t.collateral.values()) for t in self.open_tickets(bot, "lender")
                   if t.special)

    def _update_specials(self) -> None:
        st = self.state
        sym = rp.SPECIAL_BOND
        short = 0.0
        for p in self.s.portfolios.values():
            if p.role == "observer":
                continue
            q = int(p.positions.get(sym, 0))
            if q < 0:
                short += -q
        st.shorts[self.venue_key()] = short
        st.si = rp.short_interest(sum(st.shorts.values()),
                                  float(st.special.get("outstanding", 50_000.0)))
        p = policy_rate(self.s.market_state) or 0.0
        gc = rp.gc_rate(p, st.gc_spread_bp, st.widen_bp())
        st.specialness_bp = rp.specialness_bp(
            st.si, gc, p, st.squeeze_bp(sym),
            base_bp=float(st.special.get("base_bp", 0.0)),
            k_bp=float(st.special.get("k_bp", 500.0)),
            si_threshold=float(st.special.get("si_threshold", 0.20)))

    def borrow_fee_exempt(self, symbol: str) -> bool:
        """M10's BORROW_FEE_FRACTION fee is replaced on the special bond."""
        return self.active and symbol == rp.SPECIAL_BOND and rp.SPEC_ON in self.s.books

    def _charge_uncovered_shorts(self) -> None:
        """§24.4: a short UST10Y pays (specialness + 25 bp) × short value /
        (252 × TPD) per tick to house:securities_lender on what its sold
        special-repo tickets do not cover."""
        if rp.SPEC_ON not in self.s.books:
            return
        sym = rp.SPECIAL_BOND
        spec = self.s.specs[sym]
        px = float(self.s.ref_prices.get(sym) or 0.0)
        sb = self.state.specialness_bp
        for p in self.s.portfolios.values():
            q = int(p.positions.get(sym, 0))
            if q >= 0 or p.role == "observer" or p.liquidated or config.is_house_bot(p.team_id):
                continue
            uncovered = max(0, -q - self.covered_bonds(p.team_id))
            if uncovered <= 0:
                continue
            charge = rp.special_short_charge(sb, uncovered * px * spec.multiplier,
                                             int(config.TICKS_PER_DAY))
            if charge <= 0:
                continue
            p.cash -= charge
            p.total_carry_paid += charge
            self.accounts[SEC_LENDER] = self.accounts.get(SEC_LENDER, 0.0) + charge
            self.special_charges[p.team_id] = self.special_charges.get(p.team_id, 0.0) + charge

    # ── Events (§24.10) ──────────────────────────────────────────────

    async def _fire_events(self, tick: int) -> None:
        s, ms, st = self.s, self.s.market_state, self.state
        for et, idx, ev in self.events:
            if et > tick:
                break
            if idx in self._fired:
                continue
            self._fired.add(idx)
            kind = ev.get("kind")
            key = ("funding", kind, et, idx, int(getattr(s, "session_open_tick", 0) or 0))
            try:
                if kind == "repo_squeeze":
                    if ms.once(key):
                        st.squeezes.append({"symbol": str(ev.get("symbol", rp.SPECIAL_BOND)),
                                            "peak_bp": float(ev.get("specialness_bp", 100.0)),
                                            "start": int(et),
                                            "duration": int(ev.get("duration_ticks", 200))})
                    await s._broadcast(SessionEvent(
                        event="CALENDAR_EVENT",
                        message=(f"Repo squeeze in {ev.get('symbol', rp.SPECIAL_BOND)}: "
                                 f"the special trades {float(ev.get('specialness_bp', 100.0)):.0f} bp "
                                 f"further below GC for ~{int(ev.get('duration_ticks', 200))} ticks"),
                        data={"kind": kind, "symbol": ev.get("symbol", rp.SPECIAL_BOND),
                              "specialness_bp": float(ev.get("specialness_bp", 100.0)),
                              "duration_ticks": int(ev.get("duration_ticks", 200)),
                              "tick": int(s.tick)}))
                elif kind == "fails":
                    sym = str(ev.get("symbol", rp.SPECIAL_BOND))
                    pct = max(0.0, min(1.0, float(ev.get("pct", 0.0))))
                    books = [b for b in self.symbols()
                             if self.s.specs[b].params.get("collateral") == sym] or [rp.SPEC_ON]
                    for b in books:
                        self.fails_armed[b] = pct
                    await s._broadcast(SessionEvent(
                        event="CALENDAR_EVENT",
                        message=(f"Settlement fails in {sym}: {pct:.0%} of the special "
                                 f"repo tickets maturing at the next boundary will fail"),
                        data={"kind": kind, "symbol": sym, "pct": pct, "tick": int(s.tick)}))
                elif kind == "mmf_run":
                    mmf = getattr(s, "mmf", None)
                    if mmf is not None and mmf.active:
                        mmf.run(float(ev.get("pct", 0.5)))
                elif kind == "liquidity_crisis":
                    if ms.once(key):
                        st.crisis = {"widen_bp": float(ev.get("widen_bp", 100.0)),
                                     "haircut_mult": float(ev.get("haircut_mult", 1.25)),
                                     "start": int(et),
                                     "until": int(et) + int(ev.get("duration_ticks", 300))}
                    firms = getattr(s, "firms", None)
                    bank_owned = bool(getattr(firms, "active", False)
                                      and s.scenario.flag("banks_enabled"))
                    if not bank_owned:        # the bank engine announces its own
                        c = st.crisis or {}
                        await s._broadcast(SessionEvent(
                            event="LIQUIDITY_CRISIS",
                            message=(f"Liquidity crisis: GC +{c.get('widen_bp', 0):g}bp (to the "
                                     f"standing facility at most) and repo haircuts "
                                     f"×{c.get('haircut_mult', 1):g} until tick "
                                     f"{c.get('until', 0)}"),
                            data=dict(c)))
            except Exception:
                logger.exception("FUNDING event %s failed — skipped", kind)

    # ── The CPI print (§24.7) and CP defaults (§24.10) ───────────────

    async def on_cpi_print(self, event: Any, key: Any) -> None:
        """M10's cpi_print with cpi_mom / surprise_bp: the CPI, the index
        ratio and the breakevens move (once per key), CPI_PRINT announced."""
        if not self.active:
            return
        extra = getattr(event, "extra", None) or {}
        if "cpi_mom" not in extra and "surprise_bp" not in extra:
            return
        ms = self.s.market_state
        st = linkers.state_of(ms)
        if st is None:
            return
        if ms.once(("cpi_inflation",) + tuple(key)):
            rec = linkers.apply_print(st, surprise_bp=extra.get("surprise_bp"),
                                      cpi_mom=extra.get("cpi_mom"),
                                      day=self.s.day_index(), tick=int(self.s.tick))
        else:
            rec = st.prints[-1] if st.prints else {}
        ir = {sym: round(linkers.ir_of(self.s.specs[sym], ms), 8)
              for sym in self.s.books if linkers.is_linker(self.s.specs[sym])}
        await self.s._broadcast(SessionEvent(
            event="CPI_PRINT",
            message=(f"CPI {rec.get('cpi', st.cpi):.2f} (surprise "
                     f"{rec.get('surprise_bp', 0.0):+.0f} bp): the index ratio steps, "
                     f"breakevens move most at the short end"),
            data={"cpi": round(st.cpi, 6), "index_ratio": ir,
                  "surprise_bp": rec.get("surprise_bp", 0.0),
                  "breakeven": {k: round(v, 8) for k, v in st.breakeven.items()},
                  "tick": int(self.s.tick)}))

    async def on_bond_default(self, symbol: str, recovery: float) -> list[str]:
        """An M10 `default` on an issuer's bond: its commercial paper
        defaults too (M21's issuer map when it exists, else the bond's
        issuer from plugins/curves/credit.DEFAULT_ISSUERS). Returns the CP
        symbols defaulted here."""
        if not self.active:
            return []
        from plugins.curves.credit import DEFAULT_ISSUERS
        import exchange.rates as rates
        spec = self.s.registry.spec_for(symbol)
        issuer = (spec.params.get("issuer") if spec is not None else None) or next(
            (i for i, b in DEFAULT_ISSUERS.items() if b == symbol), None)
        if not issuer:
            return []
        out = []
        for sym in list(self.s.books):
            sp = self.s.specs[sym]
            if sp.asset_class == "bond" and sp.params.get("cp") and \
                    sp.params.get("issuer") == issuer and sym not in self.s.market_state.defaults:
                if await rates.default_issuer(self.s, sym, recovery):
                    out.append(sym)
        return out

    # ── Messages, tape ───────────────────────────────────────────────

    def _tape(self, what: str, t: RepoTicket, **extra: Any) -> None:
        self.s._record_aux(type="repo", event=what, ticket=t.id, symbol=t.symbol,
                           borrower=t.borrower, lender=t.lender, contracts=t.contracts,
                           rate=round(t.rate, 8), status=t.status,
                           collateral=dict(t.collateral),
                           tick=int(self.s.tick), **extra)
        if what in ("open", "close", "default", "fail"):
            # Owner-only REPO_TICKET to both sides (Portfolio.repo_tickets()).
            for bot, side in ((t.borrower, "borrow"), (t.lender, "lend")):
                if config.is_house_bot(bot) and bot not in self.s.clients:
                    continue
                self._notify(bot, SessionEvent(
                    event="REPO_TICKET",
                    message=f"{t.id} {t.symbol} {side} {t.contracts} @ {t.rate * 100:.2f}% — {t.status}",
                    data={"ticket": t.id, "symbol": t.symbol, "side": side,
                          "contracts": t.contracts, "notional": t.notional,
                          "rate": round(t.rate, 8), "status": t.status,
                          "start_day": t.start_day, "maturity_day": t.maturity_day,
                          "collateral": dict(t.collateral) if side == "borrow" else {},
                          "accrued": round(t.accrued, 4), "tick": int(self.s.tick)}))

    def _notify(self, bot: str, ev: SessionEvent) -> None:
        self._box.append((bot, ev))

    async def _flush(self) -> None:
        """Send the queued owner-only events and the touched portfolios."""
        box = self._box
        if not box:
            return
        self._box = []
        touched = set()
        for bot, ev in box:
            touched.add(bot)
            ws = self.s.clients.get(bot)
            if ws is not None:
                await self.s._send(ws, ev)
        for bot in sorted(touched):
            ws = self.s.clients.get(bot)
            p = self.s.portfolios.get(bot)
            if ws is not None and p is not None:
                await self.s._send(ws, p.to_message(self.s.ref_prices, self.s.specs))

    # ── Market data ──────────────────────────────────────────────────

    def public(self) -> dict[str, Any]:
        """MarketData.repo() shape: {policy, srf, rrp, gc, specials,
        specialness_bp, short_interest} (rates in percent)."""
        ms = self.s.market_state
        st = self.state
        p = policy_rate(ms) or 0.0
        rrp, srf = rp.corridor(p)
        gc = rp.gc_rate(p, st.gc_spread_bp, st.widen_bp())
        specials = {sym: round(rp.special_rate(gc, st.specialness_bp) * 100, 6)
                    for sym in self.symbols() if rp.is_special(self.s.specs[sym])}
        return {"policy": round(p * 100, 6), "srf": round(srf * 100, 6),
                "rrp": round(rrp * 100, 6), "gc": round(gc * 100, 6),
                "specials": specials, "specialness_bp": round(st.specialness_bp, 4),
                "short_interest": round(st.si, 6),
                "haircut_mult": st.haircut_mult(), "gc_widen_bp": st.widen_bp()}

    def instrument_mark(self, spec: Any, mid: float, mark: float) -> dict[str, float]:
        """BookSnapshot.instrument_mark for a repo book (rates in percent)."""
        pub = self.public()
        out = {k: float(v) for k, v in pub.items() if k != "specials"}
        r = fair_rate(spec.symbol, self.s.market_state)
        out["fair"] = round((r or 0.0) * 100, 6)
        out["term_days"] = float(spec.params.get("term_days", 0))
        out["haircut"] = float(self.state.haircut("UST10Y"))
        out["open_contracts"] = float(sum(t.contracts for t in self.open_tickets()
                                          if t.symbol == spec.symbol))
        return out

    def tickets_of(self, bot: str) -> list[dict[str, Any]]:
        """Portfolio.repo_tickets() rows for one seat (owner view)."""
        out = []
        for t in self.open_tickets(bot):
            d = t.to_dict()
            d["side"] = "borrow" if t.borrower == bot else "lend"
            d["collateral_value"] = round(self.collateral_value(t), 2)
            d["owed"] = round(self.owed(t), 2)
            out.append(d)
        return out

    # ── Persistence (season-file key "funding") ──────────────────────

    def to_dict(self) -> dict[str, Any]:
        """{} while no ticket ever existed, so a season with no funding week
        writes no key."""
        if not (self.tickets or self.accounts or self.history):
            return {}
        return {"seq": self._seq,
                "tickets": {k: t.to_dict() for k, t in self.tickets.items() if t.live},
                "accounts": {k: round(v, 6) for k, v in self.accounts.items()}}

    def restore(self, raw: Any, merge: bool = False) -> None:
        if not isinstance(raw, dict):
            return
        try:
            tickets = {str(k): RepoTicket.from_dict(v)
                       for k, v in (raw.get("tickets") or {}).items()}
            accounts = {str(k): float(v) for k, v in (raw.get("accounts") or {}).items()}
            seq = int(raw.get("seq", 0))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            logger.warning("Season file: unreadable funding block (%s) — ignored", exc)
            return
        led = ledger_of(self.s)
        for k, t in tickets.items():
            if merge and k in self.tickets:
                continue
            self.tickets[k] = t
            for bot in {t.borrower, t.lender}:
                ids = self._by_bot.setdefault(bot, [])
                if k not in ids:
                    ids.append(k)
            led.release(t.borrower, t.id)
            for sym, q in t.collateral.items():
                if sym != SOMA and q > 0:
                    led.add(t.borrower, sym, Encumbrance(qty=int(q),
                                                         reason="repo_collateral", ref=t.id))
        for k, v in accounts.items():
            if not (merge and k in self.accounts):
                self.accounts[k] = v
        self._seq = max(self._seq, seq)


async def on_day(server: Any, day: int) -> None:
    """SettlementEngine day hook (no-op without a funding week)."""
    eng = getattr(server, "repo", None)
    if eng is not None and eng.active:
        await eng.on_day(day)
