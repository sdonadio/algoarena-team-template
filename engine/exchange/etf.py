"""
exchange/etf.py — the venue side of ETFs (M22, docs/MULTI_ASSET_
IMPLEMENTATION.md §22.1–§22.10).

One ETFEngine per ExchangeServer (``server.etfs``). It owns:

* the HOUSE FUNDS: one per listed ETF, its holdings (the basket per CU ×
  units outstanding) and its cash, in the house account
  ``house:etf:<symbol>`` — never in a seat, never on the leaderboard. The
  issuer ``house:etf_issuer`` receives creation fees and expenses and seeds
  each fund at configure (``seed_units`` CUs created in BOTH legs — basket
  and shares booked at the same value, no cash — with the shares handed to
  the house AP as its market-making stock);
* iNAV every tick, the official NAV at each day boundary (ETF_NAV), daily
  expenses, dividends and coupons on the holdings, distributions every
  ``distribution_days`` through the existing `dividend` path (shorts pay);
* creation / redemption through the primary-market endpoint
  (exchange/primary.py): ETFProduct admits, encumbers and strikes AP
  requests at the NEXT boundary's iNAV (PRIMARY_STRIKE);
* authorized participants: house APs from the environment
  (config.ETF_HOUSE_AP_IDS, which must also be house bots) and student APs
  the teacher grants in firm weeks (``grant_ap`` / ``revoke_ap``, persisted
  in Firm.params["ap_seats"]);
* house flow: scenario ``etf_flow`` events and the teacher's ``etf_flow``
  verb (``active_flows`` — run by the house flow bots);
* tracking (``tracking``): TD, TE, price TE and premium statistics.

Inert unless a scenario enables ``etfs_enabled``: with no ETF week every
hook returns at once, no symbol is registered, the ledger stays empty and no
message is sent — the golden run is byte-identical.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

import exchange.config as config
import plugins.instruments.etf as etf_math
from exchange.encumbrance import Encumbrance
from shared.messages import PrimaryOrder, PrimaryResult, SessionEvent

logger = logging.getLogger("exchange.server")

FLAG = etf_math.GATE
FUND_ACCOUNT = "house:etf:{symbol}"
ISSUER_ACCOUNT = "house:etf_issuer"
AP_MIN_EQUITY = 1_000_000.0
#: The ETF symbols' class gate and the reasons a primary order is refused.
REFUSALS = ("PRIMARY_FORBIDDEN", "PRIMARY_BAD_ACTION", "PRIMARY_UNITS",
            "INSUFFICIENT_SHARES", "INSUFFICIENT_CASH", "ENCUMBERED")


# ---------------------------------------------------------------------------
# The fund
# ---------------------------------------------------------------------------

@dataclass
class Fund:
    """One house fund (``house:etf:<symbol>``)."""

    symbol: str
    basket: dict[str, int]
    cu_shares: int
    expense_ratio: float
    creation_fee: float
    kind: str = "equity"
    units: int = 0                                  # CUs outstanding
    holdings: dict[str, int] = field(default_factory=dict)
    cash: float = 0.0
    nav: float = 0.0                                # official, last day boundary
    inav: float = 0.0                               # this tick
    start_day: int = 0
    unplaced: int = 0          # seed shares not yet handed to a house AP
    created: int = 0           # CUs created / redeemed (all time)
    redeemed: int = 0
    # Income (coupons, dividends) the holdings earned, per share, cumulated:
    # the tracked index is the basket's TOTAL return (price + this), §22.6.
    income_ps: float = 0.0
    history: list[dict[str, Any]] = field(default_factory=list)   # per day

    @property
    def shares_out(self) -> int:
        return int(self.units) * int(self.cu_shares)

    @classmethod
    def from_spec(cls, spec: Any) -> "Fund":
        p = spec.params
        return cls(symbol=spec.symbol, basket=dict(p["basket"]),
                   cu_shares=int(p["cu_shares"]),
                   expense_ratio=float(p["expense_ratio"]),
                   creation_fee=float(p["creation_fee"]),
                   kind=str(p.get("kind", "equity")))

    def to_dict(self) -> dict[str, Any]:
        return {"symbol": self.symbol, "basket": dict(self.basket),
                "cu_shares": self.cu_shares, "expense_ratio": self.expense_ratio,
                "creation_fee": self.creation_fee, "kind": self.kind,
                "units": int(self.units),
                "holdings": {k: int(v) for k, v in self.holdings.items()},
                "cash": round(float(self.cash), 6), "nav": round(self.nav, 6),
                "start_day": int(self.start_day), "unplaced": int(self.unplaced),
                "created": int(self.created), "redeemed": int(self.redeemed),
                "income_ps": round(self.income_ps, 8),
                "history": [dict(h) for h in self.history[-400:]]}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Fund":
        return cls(symbol=str(raw["symbol"]),
                   basket={str(k): int(v) for k, v in raw["basket"].items()},
                   cu_shares=int(raw["cu_shares"]),
                   expense_ratio=float(raw["expense_ratio"]),
                   creation_fee=float(raw["creation_fee"]),
                   kind=str(raw.get("kind", "equity")),
                   units=int(raw.get("units", 0)),
                   holdings={str(k): int(v) for k, v in (raw.get("holdings") or {}).items()},
                   cash=float(raw.get("cash", 0.0)), nav=float(raw.get("nav", 0.0)),
                   start_day=int(raw.get("start_day", 0)),
                   unplaced=int(raw.get("unplaced", 0)),
                   created=int(raw.get("created", 0)),
                   redeemed=int(raw.get("redeemed", 0)),
                   income_ps=float(raw.get("income_ps", 0.0)),
                   history=[dict(h) for h in raw.get("history") or []])


# ---------------------------------------------------------------------------
# The primary product (exchange/primary.py:PrimaryProduct)
# ---------------------------------------------------------------------------

class ETFProduct:
    """Creation / redemption of one ETF through the primary endpoint."""

    def __init__(self, engine: "ETFEngine", symbol: str) -> None:
        self.e = engine
        self.name = symbol

    @property
    def fund(self) -> Fund:
        return self.e.funds[self.name]

    def boundary(self, tick: int) -> bool:
        n = self.e.strike_ticks
        return n > 0 and int(tick) % n == 0

    def _needs(self, action: str, units: int) -> dict[str, int]:
        """symbol → units the AP must DELIVER for this request."""
        f = self.fund
        if action == "create":
            return {sym: int(q) * units for sym, q in f.basket.items()}
        return {f.symbol: units * f.cu_shares}

    def admit(self, bot: str, msg: PrimaryOrder, queued: list) -> tuple[str, str] | None:
        e, f = self.e, self.fund
        if msg.action not in ("create", "redeem"):
            return ("PRIMARY_BAD_ACTION",
                    f"{f.symbol} takes create / redeem, not {msg.action!r}")
        if not e.is_ap(bot):                                         # rule 1
            logger.warning("ETF AUDIT: %s (not an AP) sent a primary %s on %s",
                           bot, msg.action, f.symbol)
            return ("PRIMARY_FORBIDDEN",
                    f"Only an authorized participant may {msg.action} "
                    f"{f.symbol} — {bot} is not one")
        units = int(msg.units)
        cap = e.max_units
        mine = sum(int(r.msg.units) for r in queued if r.bot == bot)
        if units < 1 or units + mine > cap:                          # rule 2
            return ("PRIMARY_UNITS",
                    f"units must be 1–{cap} per AP per strike (you have {mine} "
                    f"queued for this boundary, asked {units})")
        p = e.s.portfolios.get(bot)
        if p is None:
            return ("PRIMARY_FORBIDDEN", f"{bot} has no account on this venue")
        led = e.s.encumbrances
        for sym, need in self._needs(msg.action, units).items():
            have = int(p.positions.get(sym, 0))
            free = led.available(p, sym, e.s.tick)
            if free < need:
                code = "ENCUMBERED" if have >= need else "INSUFFICIENT_SHARES"
                return (code, f"{msg.action} {units} CU of {f.symbol} needs "
                              f"{need:,} {sym}; you hold {have:,} "
                              f"({free:,} unencumbered)")
        inav = e.inav(f.symbol)
        bps = e.basket_ps(f)
        cash_need = units * float(f.creation_fee)
        if msg.action == "create":
            cash_need += units * etf_math.cash_component(f.cu_shares, inav, bps)
        else:
            cash_need -= units * etf_math.cash_component(f.cu_shares, inav, bps)
        if cash_need > 0 and p.cash < cash_need:
            return ("INSUFFICIENT_CASH",
                    f"{msg.action} {units} CU of {f.symbol} needs ${cash_need:,.2f} "
                    f"(cash component and fee at the current iNAV); you have "
                    f"${p.cash:,.2f}")
        return None

    def encumber(self, req: Any) -> None:
        for sym, need in self._needs(req.msg.action, int(req.msg.units)).items():
            self.e.s.encumbrances.add(req.bot, sym, Encumbrance(
                qty=int(need), reason="primary", ref=req.ref))

    def release(self, req: Any) -> None:
        self.e.s.encumbrances.release(req.bot, req.ref)

    async def strike(self, req: Any, tick: int) -> PrimaryResult:
        """The double entry at this boundary's iNAV (§22.3 rule 4)."""
        e, f, s = self.e, self.fund, self.e.s
        self.release(req)
        msg = req.msg
        units = int(msg.units)
        p = s.portfolios.get(req.bot)
        fail = None
        if p is None:
            fail = "NO_PORTFOLIO"
        else:
            for sym, need in self._needs(msg.action, units).items():
                if int(p.positions.get(sym, 0)) < need:
                    fail = "INSUFFICIENT_SHARES"
        inav = e.inav(f.symbol, refresh=True)
        bps = e.basket_ps(f)
        if fail is None and inav <= 0:
            fail = "NO_NAV"
        cash_comp = units * etf_math.cash_component(f.cu_shares, inav, bps)
        fee = units * float(f.creation_fee)
        cash_to_ap = (-cash_comp - fee) if msg.action == "create" else (cash_comp - fee)
        if fail is None and cash_to_ap < 0 and p.cash < -cash_to_ap:
            fail = "INSUFFICIENT_CASH"
        if fail is not None:
            return PrimaryResult(request_id=msg.request_id, ok=False,
                                 product=f.symbol, action=msg.action, units=units,
                                 strike_tick=int(tick), nav=round(inav, 6),
                                 detail=fail)
        n = units * f.cu_shares
        delivered: dict[str, int] = {}
        specs = s.specs
        if msg.action == "create":
            for sym, q in f.basket.items():
                qty = int(q) * units
                spec = specs[sym]
                # A disposal at the strike mark: realised like a sale, no fee.
                p._book_signed_fill(sym, e.member_mark(sym), -qty, spec.multiplier)
                f.holdings[sym] = f.holdings.get(sym, 0) + qty
                delivered[sym] = -qty
            p._book_signed_fill(f.symbol, inav, +n, 1.0)
            delivered[f.symbol] = n
            f.units += units
            f.created += units
        else:
            p._book_signed_fill(f.symbol, inav, -n, 1.0)
            delivered[f.symbol] = -n
            for sym, q in f.basket.items():
                qty = int(q) * units
                spec = specs[sym]
                p._book_signed_fill(sym, e.member_mark(sym), +qty, spec.multiplier)
                f.holdings[sym] = f.holdings.get(sym, 0) - qty
                delivered[sym] = qty
            f.units -= units
            f.redeemed += units
        p.cash += cash_to_ap
        p.total_fees_paid += fee
        f.cash += cash_comp if msg.action == "create" else -cash_comp
        e.issuer["cash"] = e.issuer.get("cash", 0.0) + fee
        e.issuer["fees"] = e.issuer.get("fees", 0.0) + fee
        e.strikes.append({"tick": int(tick), "symbol": f.symbol, "bot": req.bot,
                          "action": msg.action, "units": units,
                          "inav": round(inav, 6), "cash": round(cash_to_ap, 4),
                          "request_id": msg.request_id,
                          "shares_out": f.shares_out})
        logger.info("PRIMARY STRIKE t%d %s %s %d CU of %s at iNAV %.4f (cash %+.2f)",
                    tick, req.bot, msg.action, units, f.symbol, inav, cash_to_ap)
        ws = s.clients.get(req.bot)
        if ws is not None:
            await s._send(ws, p.to_message(s.ref_prices, s.specs))
        return PrimaryResult(request_id=msg.request_id, ok=True, product=f.symbol,
                             action=msg.action, units=units, strike_tick=int(tick),
                             nav=round(inav, 6), cash=round(cash_to_ap, 6),
                             delivered=delivered)


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

class ETFEngine:
    """ETFs on one venue (see the module docstring)."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self.funds: dict[str, Fund] = {}
        self.cfg: dict[str, Any] = {}
        self.enabled = False
        # house:etf_issuer — creation fees and expenses in, seed value booked.
        self.issuer: dict[str, float] = {}
        # Student APs, rebuilt from Firm.params["ap_seats"] (firm weeks).
        self.ap_seats: set[str] = set()
        # Flows: {symbol, side, notional, start, duration_ticks, source}.
        self.flows: list[dict[str, Any]] = []
        self.strikes: list[dict[str, Any]] = []
        # Per session tick: symbol → (iNAV, mid, premium_bp, band_bp).
        self.samples: dict[str, list[tuple[int, float, float, float, float]]] = {}
        self.tick_ms: list[float] = []          # this engine's share of the tick
        self._premium_seen: dict[str, float] = {}

    # ── Configuration ────────────────────────────────────────────────

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.funds)

    @property
    def strike_ticks(self) -> int:
        return int(self.cfg.get("strike_ticks") or config.ETF_STRIKE_TICKS)

    @property
    def max_units(self) -> int:
        return int(self.cfg.get("max_units_per_strike") or config.ETF_MAX_UNITS_PER_STRIKE)

    @property
    def arb_edge_bp(self) -> float:
        v = self.cfg.get("arb_edge_bp")
        return float(config.ETF_ARB_EDGE_BP if v is None else v)

    @property
    def distribution_days(self) -> int:
        return int(self.cfg.get("distribution_days") or etf_math.DISTRIBUTION_DAYS)

    @property
    def ap_min_equity(self) -> float:
        v = self.cfg.get("ap_min_equity")
        return float(AP_MIN_EQUITY if v is None else v)

    @property
    def bond_stress_mult(self) -> float:
        v = self.cfg.get("bond_stress_spread_mult")
        return float(3.0 if v is None else v)

    def bond_stress_factor(self) -> float:
        """§22.7: ×bond_stress_spread_mult (3) on the house bond dealer's
        quotes once a credit_cycle has fired in an ETF week, else 1.0."""
        if not self.active:
            return 1.0
        cal = getattr(self.s, "calendar", None)
        fired = any(getattr(e, "kind", "") == "credit_cycle" and getattr(e, "fired", False)
                    for e in (getattr(cal, "events", None) or ()))
        return self.bond_stress_mult if fired else 1.0

    def configure(self, scen: Any) -> list[str]:
        """set_scenario hook. A week with etfs_enabled lists its ETFs (their
        basket bonds first), seeds new funds and registers the primary
        products; any other week turns the engine off. Returns the symbols
        newly listed (announced by set_week)."""
        s = self.s
        primary = getattr(s, "primary", None)
        if primary is not None:
            primary.clear()
        if not scen.flag(FLAG):
            self.enabled = False
            self.cfg = {}
            return []
        self.enabled = True
        self.cfg = dict(getattr(scen, "etfs", None) or {})
        flags = getattr(scen, "flags", {}) or {}
        names = list(self.cfg.get("list") or etf_math.default_list(flags))
        listed: list[str] = []
        for sym in names:
            d = etf_math.ETFS[sym]
            if d["requires"] and not scen.flag(d["requires"]):
                logger.warning("ETF %s needs %s — not listed this week", sym, d["requires"])
                continue
            listed += self._ensure_members(sym, d)
            if all(m in s.books for m in d["basket"]):
                listed += self._list(sym, d, int(self.cfg.get("seed_units")
                                                 or etf_math.SEED_UNITS))
            else:
                logger.warning("ETF %s: basket members missing — not listed", sym)
        for sym in self.funds:
            if sym in s.books and primary is not None:
                primary.register(ETFProduct(self, sym))
        self.flows = [self._flow_from(ev, "scenario")
                      for ev in (getattr(scen, "events", None) or [])
                      if ev.get("kind") == "etf_flow"]
        self.flows = [f for f in self.flows if f is not None]
        self.rebuild_ap_seats()
        if listed:
            logger.info("ETFS LISTED  %s", ", ".join(listed))
        return listed

    def _ensure_members(self, sym: str, d: dict) -> list[str]:
        """List the bonds a bond ETF holds (M10's standard set) if the week
        did not list them itself. Equity members are default listings."""
        if d["kind"] != "bond":
            return []
        missing = [m for m in d["basket"] if m not in self.s.books]
        if not missing:
            return []
        import types
        import exchange.rates as rates
        import plugins.instruments.rates_integration as ri
        if not self.s.market_state.active:
            rates.activate(self.s, self.s.scenario)
        group = "treasuries" if all(m in ri.TREASURIES for m in missing) else "all"
        return rates.list_instruments(self.s, types.SimpleNamespace(
            instruments=[{"bonds": group, "symbols": missing}]))

    def _list(self, sym: str, d: dict, seed_units: int) -> list[str]:
        s = self.s
        out: list[str] = []
        fund = self.funds.get(sym)
        spec = etf_math.etf_spec(sym, d, seed_units=seed_units)
        if fund is None:
            fund = Fund.from_spec(spec)
            fund.units = int(seed_units)
            fund.holdings = {m: int(q) * fund.units for m, q in fund.basket.items()}
            fund.unplaced = fund.shares_out
            fund.start_day = int(s.day_index())
            self.funds[sym] = fund
            seeded = etf_math.basket_value(fund.basket, self.member_value, fund.units)
            self.issuer[f"seed:{sym}"] = round(seeded, 4)
        if sym not in s.books:
            existing = s.registry.spec_for(sym)
            register = existing != spec
            base = self.inav(sym, refresh=True) or 100.0
            s._list_instrument(spec, etf_math.price_fn_for(spec, s.registry), base,
                               d.get("color", "#fde047"), tick_order=etf_math.TICK_ORDER,
                               register=register)
            s._record_listing(s.specs[sym], base, d.get("color", "#fde047"), "scenario")
            out.append(sym)
        fund.inav = self.inav(sym, refresh=True)
        if not fund.nav:
            fund.nav = fund.inav
        if not fund.history:
            fund.history.append(self._close_row(fund, s.day_index(), 0.0))
        etf_math.CASH_PER_SHARE[sym] = fund.cash / fund.shares_out if fund.shares_out else 0.0
        self._place_seed(fund)
        return out

    # ── Valuation ────────────────────────────────────────────────────

    def member_mark(self, sym: str) -> float:
        """The strike / iNAV price of one member unit, in its QUOTE terms:
        an equity's venue mark; a bond's MODEL clean price (§22.7: the iNAV
        does not see the bond books)."""
        spec = self.s.specs[sym]
        if spec.asset_class == "bond":
            px = self.s.registry.prices.get(sym)
            if px:
                return float(px)
        return float(self.s.ref_prices.get(sym) or self.s.registry.prices.get(sym) or 0.0)

    def member_value(self, sym: str) -> float:
        """Value of ONE unit of a member: equities at the mark, bonds dirty
        (clean model + accrued) × multiplier."""
        spec = self.s.specs[sym]
        px = self.member_mark(sym)
        if spec.asset_class == "bond":
            import plugins.instruments.rates_integration as ri
            return (px + ri.accrued(spec, self.s.market_state)) * spec.multiplier
        return px * spec.multiplier

    def basket_ps(self, fund: Fund) -> float:
        return etf_math.basket_per_share(fund.basket, fund.cu_shares, self.member_value)

    def inav(self, sym: str, refresh: bool = False) -> float:
        f = self.funds.get(sym)
        if f is None:
            return 0.0
        if refresh or not f.inav:
            f.inav = etf_math.nav(f.holdings, f.cash, f.shares_out, self.member_value)
        return f.inav

    def book_mid(self, sym: str) -> float | None:
        book = self.s.books.get(sym)
        if book is None:
            return None
        bid, ask = book.best_bid(), book.best_ask()
        if bid is not None and ask is not None and ask > bid:
            return (bid + ask) / 2.0
        return None

    def band(self, sym: str) -> float:
        f = self.funds[sym]
        return etf_math.band_bp(self.inav(sym), f.cu_shares, f.creation_fee,
                                config.TAKER_FEE_RATE)

    def premium(self, sym: str) -> float:
        mid = self.book_mid(sym) or self.s.ref_prices.get(sym)
        return etf_math.premium_bp(mid, self.inav(sym))

    # ── APs (§22.4) ──────────────────────────────────────────────────

    def is_house_ap(self, bot: str) -> bool:
        return bot in config.ETF_HOUSE_AP_IDS and config.is_house_bot(bot)

    def is_ap(self, bot: str) -> bool:
        return self.is_house_ap(bot) or bot in self.ap_seats

    def rebuild_ap_seats(self) -> None:
        """server.ap_seats from the firms (never the roster)."""
        firms = getattr(self.s, "firms", None)
        seats: set[str] = set()
        if firms is not None and getattr(firms, "active", False):
            for firm in firms.firms.values():
                if firm.live:
                    seats |= {str(b) for b in (firm.params.get("ap_seats") or [])
                              if b in firm.seats}
        self.ap_seats = seats

    def house_exempt(self, team_id: str, symbol: str) -> bool:
        """A house bot (env only) is the ETF desk's furniture: its per-symbol
        position limit and the borrow pool do not apply to ETF shares or
        their basket members in an ETF week (the AP's seed stock alone is
        200 CUs)."""
        if not self.active or not config.is_house_bot(team_id):
            return False
        if symbol in self.funds:
            return True
        return any(symbol in f.basket for f in self.funds.values())

    def _place_seed(self, fund: Fund) -> None:
        """Hand the unplaced seed shares to the first house AP on the venue."""
        if fund.unplaced <= 0:
            return
        for bot in config.ETF_HOUSE_AP_IDS:
            p = self.s.portfolios.get(bot)
            if p is None or not self.is_house_ap(bot):
                continue
            p._book_signed_fill(fund.symbol, self.inav(fund.symbol, refresh=True),
                                +fund.unplaced, 1.0)
            logger.info("ETF SEED  %s: %d shares to %s", fund.symbol, fund.unplaced, bot)
            fund.unplaced = 0
            return

    def teacher_command(self, cmd: str, params: dict) -> tuple[bool, str]:
        """grant_ap / revoke_ap {bot_id}; etf_flow {symbol, side, notional,
        duration_ticks}."""
        if cmd == "etf_flow":
            if not self.active:
                return False, "no ETF is listed this week (etfs_enabled is off)"
            ev = dict(params, kind="etf_flow")
            ev["tick"] = int(self.s.tick - self.s.session_open_tick) + 1
            flow = self._flow_from(ev, "teacher")
            if flow is None:
                return False, ("etf_flow needs symbol (a listed ETF), side buy|sell, "
                               "notional > 0, duration_ticks >= 1")
            self.flows.append(flow)
            return True, (f"etf_flow {flow['side']} ${flow['notional']:,.0f} of "
                          f"{flow['symbol']} over {flow['duration_ticks']} ticks")
        bot = str(params.get("bot_id") or "")
        firms = getattr(self.s, "firms", None)
        if not bot:
            return False, "bot_id required"
        if cmd == "revoke_ap":
            changed = False
            if firms is not None:
                for firm in firms.firms.values():
                    seats = firm.params.get("ap_seats") or []
                    if bot in seats:
                        firm.params["ap_seats"] = [b for b in seats if b != bot]
                        changed = True
            self.rebuild_ap_seats()
            self.ap_seats.discard(bot)
            return changed, (f"{bot} is no longer an authorized participant "
                             f"(its queued requests still strike)" if changed
                             else f"{bot} was not an authorized participant")
        # grant_ap
        if not self.s.scenario.flag("firms_enabled") or firms is None \
                or not getattr(firms, "active", False):
            return False, ("AP status is granted in firm weeks only (the AP "
                           "agreement is a contract with a firm)")
        fid = firms.seat_firm.get(bot)
        firm = firms.firms.get(fid) if fid else None
        if firm is None or not firm.live:
            return False, f"{bot} is not a seat of a live firm"
        if firm.status == "breach" or (firm.state or {}).get("in_breach"):
            return False, f"{firm.id} is in breach — no AP agreement"
        try:
            equity = float(firms.revalue(firm).equity)
        except Exception:
            equity = float(firm.balance_sheet.equity)
        if equity < self.ap_min_equity:
            return False, (f"{firm.id} equity ${equity:,.0f} is below the "
                           f"${self.ap_min_equity:,.0f} AP minimum")
        seats = list(firm.params.get("ap_seats") or [])
        if bot not in seats:
            seats.append(bot)
        firm.params["ap_seats"] = seats
        self.rebuild_ap_seats()
        self.ap_seats.add(bot)
        logger.info("AP GRANTED  %s (%s, equity $%.0f)", bot, firm.id, equity)
        return True, f"{bot} ({firm.id}) is an authorized participant"

    # ── Flows (§22.6) ────────────────────────────────────────────────

    def _flow_from(self, ev: dict, source: str) -> dict[str, Any] | None:
        try:
            sym = str(ev["symbol"])
            side = str(ev["side"])
            notional = float(ev["notional"])
            dur = int(ev.get("duration_ticks", 1))
            start = int(ev.get("tick", 0))
        except (KeyError, TypeError, ValueError):
            logger.warning("ETF: malformed etf_flow %r — ignored", ev)
            return None
        if side not in ("buy", "sell") or notional <= 0 or dur < 1 \
                or sym not in etf_math.ETFS:
            logger.warning("ETF: malformed etf_flow %r — ignored", ev)
            return None
        return {"symbol": sym, "side": side, "notional": notional, "start": start,
                "duration_ticks": dur, "source": source}

    def active_flows(self, session_tick: int | None = None) -> list[dict[str, Any]]:
        """Flows running at `session_tick`, each with its per-tick notional."""
        t = (int(self.s.tick - self.s.session_open_tick) if session_tick is None
             else int(session_tick))
        out = []
        for f in self.flows:
            if f["symbol"] in self.funds and f["start"] <= t < f["start"] + f["duration_ticks"]:
                out.append(dict(f, per_tick=f["notional"] / f["duration_ticks"]))
        return out

    async def _announce_flows(self, t: int) -> None:
        """Owner-only ETF_FLOW to the house flow bots at a flow's start (the
        live ETFFlowBot runs it; the simulator reads active_flows)."""
        for f in self.flows:
            if f["start"] != t:
                continue
            ev = SessionEvent(event="ETF_FLOW",
                              message=(f"rebalance: {f['side']} ${f['notional']:,.0f} "
                                       f"of {f['symbol']} over {f['duration_ticks']} ticks"),
                              data={k: f[k] for k in ("symbol", "side", "notional",
                                                      "duration_ticks")})
            for bot in config.ETF_FLOW_BOT_IDS:
                ws = self.s.clients.get(bot)
                if ws is not None and config.is_house_bot(bot):
                    await self.s._send(ws, ev)

    # ── The tick, the day ────────────────────────────────────────────

    async def on_tick(self) -> None:
        """Every session tick: seeds, iNAV, strikes at boundaries, flows."""
        if not self.active:
            return
        t0 = time.perf_counter()
        s = self.s
        st = int(s.tick - s.session_open_tick)
        for f in self.funds.values():
            if f.symbol not in s.books:
                continue
            if f.unplaced:
                self._place_seed(f)
            inav = self.inav(f.symbol, refresh=True)
            etf_math.CASH_PER_SHARE[f.symbol] = (f.cash / f.shares_out
                                                 if f.shares_out else 0.0)
            mid = self.book_mid(f.symbol)
            prem = etf_math.premium_bp(mid, inav) if mid else 0.0
            self.samples.setdefault(f.symbol, []).append(
                (st, round(inav, 6), round(mid or 0.0, 6), round(prem, 3),
                 round(self.band(f.symbol), 3)))
        if self.flows:
            await self._announce_flows(st)
        primary = getattr(s, "primary", None)
        if primary is not None and primary.queue:
            results = await primary.on_tick(int(s.tick))
            if results:
                await self._announce_strike(results)
        self.tick_ms.append((time.perf_counter() - t0) * 1e3)

    async def _announce_strike(self, results: list[PrimaryResult]) -> None:
        by: dict[str, dict[str, int]] = {}
        for r in results:
            if not r.ok:
                continue
            row = by.setdefault(r.product, {"created": 0, "redeemed": 0})
            row["created" if r.action == "create" else "redeemed"] += int(r.units)
        for sym, row in by.items():
            f = self.funds[sym]
            await self.s._broadcast(SessionEvent(
                event="PRIMARY_STRIKE",
                message=(f"{sym}: {row['created']} CU created, {row['redeemed']} "
                         f"redeemed at iNAV {f.inav:.4f} — {f.shares_out:,} shares out"),
                data={"product": sym, "created": row["created"],
                      "redeemed": row["redeemed"], "shares_out": f.shares_out,
                      "inav": round(f.inav, 6), "tick": int(self.s.tick)}))

    def _close_row(self, f: Fund, day: int, dist_ps: float) -> dict[str, Any]:
        return {"day": int(day), "tick": int(self.s.tick),
                "nav": round(f.nav or f.inav, 6),
                "index": round(self.basket_ps(f) + f.income_ps, 6),   # total return
                "mid": round(self.book_mid(f.symbol) or self.s.ref_prices.get(
                    f.symbol, 0.0) or 0.0, 6),
                "dist": round(dist_ps, 6), "shares_out": f.shares_out,
                "cash": round(f.cash, 4)}

    async def on_day(self, day: int) -> None:
        """Day boundary: coupons on the holdings, the day's expense, the
        official NAV (ETF_NAV), and every distribution_days a distribution."""
        if not self.active:
            return
        s = self.s
        import plugins.instruments.rates_integration as ri
        for f in self.funds.values():
            if f.symbol not in s.books or f.shares_out <= 0:
                continue
            for sym, qty in f.holdings.items():
                spec = s.specs[sym]
                if spec.asset_class == "bond" and qty and ri.is_coupon_day(spec, day):
                    f.cash += ri.coupon_cash(spec) * qty
                    f.income_ps += ri.coupon_cash(spec) * qty / f.shares_out
            nav0 = etf_math.nav(f.holdings, f.cash, f.shares_out, self.member_value)
            expense = etf_math.daily_expense(nav0, f.shares_out, f.expense_ratio)
            f.cash -= expense
            self.issuer["cash"] = self.issuer.get("cash", 0.0) + expense
            self.issuer["expenses"] = self.issuer.get("expenses", 0.0) + expense
            f.nav = etf_math.nav(f.holdings, f.cash, f.shares_out, self.member_value)
            f.inav = f.nav
            dist_ps = 0.0
            dd = self.distribution_days
            if dd > 0 and day > f.start_day and (day - f.start_day) % dd == 0:
                dist_ps = round(etf_math.distributable(
                    f.cash, f.shares_out,
                    float(self.cfg.get("cash_buffer", etf_math.CASH_BUFFER))), 4)
                if dist_ps >= 0.0001:
                    await self._distribute(f, dist_ps)
                else:
                    dist_ps = 0.0
            f.history.append(self._close_row(f, day, dist_ps))
            await s._broadcast(SessionEvent(
                event="ETF_NAV",
                message=f"{f.symbol} official NAV {f.nav:.4f} (day {day})",
                data={"symbol": f.symbol, "nav": round(f.nav, 6), "day": int(day),
                      "shares_out": f.shares_out,
                      "cash_per_share": round(f.cash / f.shares_out, 6),
                      "expense": round(expense, 4), "distribution": dist_ps}))

    async def _distribute(self, f: Fund, dist_ps: float) -> None:
        """An ETF dividend through the existing `dividend` path (longs paid,
        shorts pay, the price marked down ex-dividend); the fund's cash pays
        it and the issuer is paid on unplaced seed shares."""
        from exchange.calendar import CalendarEvent
        f.cash -= dist_ps * f.shares_out
        if f.unplaced:
            self.issuer["cash"] = self.issuer.get("cash", 0.0) + dist_ps * f.unplaced
        await self.s._pay_dividend(CalendarEvent(kind="dividend", tick=int(self.s.tick),
                                                 symbol=f.symbol,
                                                 amount_per_share=dist_ps))
        f.inav = etf_math.nav(f.holdings, f.cash, f.shares_out, self.member_value)

    def on_dividend(self, symbol: str, amount: float) -> float:
        """A calendar dividend on a member: the funds holding it receive it
        in cash. Returns what the funds received."""
        if not self.active or amount <= 0:
            return 0.0
        got = 0.0
        for f in self.funds.values():
            q = f.holdings.get(symbol, 0)
            if q:
                f.cash += q * float(amount)
                got += q * float(amount)
                if f.shares_out:
                    f.income_ps += q * float(amount) / f.shares_out
        return got

    async def on_close(self) -> None:
        """Session close: requests that never reached a boundary are
        cancelled and released (no strike at a closed market)."""
        primary = getattr(self.s, "primary", None)
        if primary is not None and primary.queue:
            await primary.cancel_all("SESSION_CLOSED")

    # ── Market data, tracking, persistence ───────────────────────────

    def instrument_mark(self, spec: Any, mid: float, mark: float) -> dict[str, float]:
        f = self.funds.get(spec.symbol)
        if f is None:
            return {}
        inav = self.inav(spec.symbol)
        so = f.shares_out
        td = self._td_bp(f)
        return {"nav": round(f.nav, 6), "inav": round(inav, 6),
                "premium_bp": round(etf_math.premium_bp(mid, inav), 3),
                "shares_out": float(so), "cu_shares": float(f.cu_shares),
                "cash_per_share": round(f.cash / so, 6) if so else 0.0,
                "basket_value": round(self.basket_ps(f), 6),
                "tracking_diff_bp": round(td, 3),
                "band_bp": round(self.band(spec.symbol), 3)}

    def public(self, symbol: str) -> dict[str, Any]:
        """MarketData.etf() shape (also the dashboard card)."""
        f = self.funds[symbol]
        out = dict(self.instrument_mark(self.s.specs[symbol],
                                        self.book_mid(symbol) or 0.0, 0.0))
        out["basket"] = dict(f.basket)
        return out

    def _td_bp(self, f: Fund) -> float:
        """TD so far in bp — the day rows plus this tick (cheap: no
        per-tick samples), for instrument_mark."""
        if not f.history:
            return 0.0
        navs = [float(r["nav"]) for r in f.history] + [self.inav(f.symbol)]
        idx = [float(r["index"]) for r in f.history] + [self.basket_ps(f) + f.income_ps]
        dist = [float(r.get("dist", 0.0)) for r in f.history] + [0.0]
        return etf_math.tracking_difference(navs, idx, dist) * 1e4

    def tracking(self, symbol: str) -> dict[str, float]:
        """TD (block), TE and price TE (annualised), expected TD (§22.6)."""
        f = self.funds.get(symbol)
        if f is None or not f.history:
            return {}
        rows = list(f.history)
        last = self._close_row(f, self.s.day_index(), 0.0)
        last["nav"] = round(self.inav(symbol), 6)
        if rows[-1]["tick"] != last["tick"]:
            rows.append(last)
        navs = [float(r["nav"]) for r in rows]
        idx = [float(r["index"]) for r in rows]
        mids = [float(r["mid"]) or float(r["nav"]) for r in rows]
        dist = [float(r.get("dist", 0.0)) for r in rows]
        days = max(0, int(rows[-1]["day"]) - int(rows[0]["day"]))
        td = etf_math.tracking_difference(navs, idx, dist)
        samples = self.samples.get(symbol) or []
        prem = etf_math.premium_stats([x[3] for x in samples if x[2]],
                                      [x[4] for x in samples if x[2]])
        return {"td_bp": td * 1e4,
                "expected_td_bp": etf_math.expected_td(f.expense_ratio, days) * 1e4,
                "te": etf_math.tracking_error(navs, idx),
                "price_te": etf_math.tracking_error(mids, idx),
                "days": float(days), **prem,
                "created": float(f.created), "redeemed": float(f.redeemed)}

    def to_dict(self) -> dict[str, Any]:
        """Season-file key "etfs": {} while no fund exists, so a season with
        no ETF week writes no key."""
        if not self.funds:
            return {}
        return {"funds": {k: f.to_dict() for k, f in self.funds.items()},
                "issuer": {k: round(float(v), 6) for k, v in self.issuer.items()}}

    def restore(self, raw: Any, merge: bool = False) -> None:
        if not isinstance(raw, dict):
            return
        try:
            funds = {str(k): Fund.from_dict(v) for k, v in (raw.get("funds") or {}).items()}
            issuer = {str(k): float(v) for k, v in (raw.get("issuer") or {}).items()}
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("Season file: unreadable etfs block (%s) — ignored", exc)
            return
        for k, f in funds.items():
            if merge and k in self.funds:
                continue
            self.funds[k] = f
            if f.shares_out:
                etf_math.CASH_PER_SHARE[k] = f.cash / f.shares_out
        for k, v in issuer.items():
            if not (merge and k in self.issuer):
                self.issuer[k] = v
        self.rebuild_ap_seats()


async def on_day(server: Any, day: int) -> None:
    """SettlementEngine.day_hooks entry (inert without an ETF week)."""
    eng = getattr(server, "etfs", None)
    if eng is not None and eng.active:
        await eng.on_day(day)
