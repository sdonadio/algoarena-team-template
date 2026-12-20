"""
exchange/hybrids.py — the venue side of hybrids (M25, docs/MULTI_ASSET_
IMPLEMENTATION.md §25.1–§25.9).

One HybridsEngine per ExchangeServer (``server.hybrids``). It owns:

* listing the week's convertibles and preferreds (``configure``, after the
  curve and the options surfaces are in place), with the equity issuers
  (NVDA A, TSLA BB, AMD BBB) registered on M10's CreditState so a
  ``downgrade {symbol: "CB_TSLA_3Y", to}`` resolves to the issuer (§21.1);
* the per-tick Tsiveriotis–Fernandes lattice (plugins/instruments/
  hybrids.py): ONE induction over every listed bond with its vega and CS01
  bump columns, its CB_TREE_STEPS backward steps spread evenly over
  CB_PRICE_EVERY_TICKS ticks (the §IV.7 budget) and shared by every venue
  of a market; between completions the mark moves with the published delta,
  gamma, vega and CS01;
* the lifecycle on the day clock and the tick (§25.4): coupons, the
  issuer's call at the lattice's own boundary (holding value > call price,
  from ``call_start_day``) or a scenario ``cb_call``, the CB_CALL notice,
  the forced conversion or redemption at its end, the engine auto-put,
  maturity, preferred dividends through the existing ``dividend`` path and
  their suspension, voluntary conversion (opt-in, ExerciseRequest);
* the convertible bookbuild through exchange/ipo.py (§25.5): kind
  "convertible", the issue price per 100, the conversion price fixed at the
  underlying's window VWAP × (1 + premium), proceeds to
  ``house:issuer:<UND>``.

State shared by every venue on one registry lives on the MarketState
(``market_state.hybrids``, HybridsState); what each venue has paid and
executed is local (season-file key ``hybrids_venue``, written only once
something was paid).

Inert unless a scenario enables ``hybrids_enabled`` (which requires
``rates_enabled`` and ``options_enabled``): with no hybrid week every hook
returns at once, no symbol is listed, no issuer is added and no message is
sent — the golden run is byte-identical.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any

import exchange.config as config
import plugins.instruments.hybrids as hy
from shared.messages import ErrorMsg, ExerciseNotice, SessionEvent

logger = logging.getLogger("exchange.server")

FLAG = hy.GATE
ISSUER_ACCOUNT = "house:issuer:{und}"
#: What building one lattice costs, in backward steps (the tick budget).
INIT_STEPS = 12


def issuer_key(issuer: str) -> str:
    """The CreditState.ratings key an equity issuer's rating lives under
    (an equity issuer has no rating bond)."""
    return f"{issuer}_ISSUER"


# ---------------------------------------------------------------------------
# Shared state (one per MarketState)
# ---------------------------------------------------------------------------

@dataclass
class HybridsState:
    """What every venue on one registry shares.

    Attributes:
        cfg: the week's normalised ``hybrids`` block.
        notices: symbol → the live (or executed) call notice {tick, due,
            call_price, forced, session_tick}.
        suspended: preferred → dividends still to be cancelled.
        defaulted: preferred issuers that defaulted (mark 0).
        issuance: convertible → its bookbuild record {reference,
            conversion_price, conversion_ratio, offer, premium_pct, …}.
        log: the lifecycle record (calls, puts, conversions) for the report.
    """

    cfg: dict[str, Any] = field(default_factory=hy.default_block)
    notices: dict[str, dict[str, Any]] = field(default_factory=dict)
    suspended: dict[str, int] = field(default_factory=dict)
    defaulted: list[str] = field(default_factory=list)
    issuance: dict[str, dict[str, Any]] = field(default_factory=dict)
    log: list[dict[str, Any]] = field(default_factory=list)
    # Not persisted: the lattice in flight and the last published results.
    results: dict[str, dict[str, float]] = field(default_factory=dict, repr=False)
    live: dict[str, dict[str, float]] = field(default_factory=dict, repr=False)
    job: Any = field(default=None, repr=False, compare=False)
    job_rows: list = field(default_factory=list, repr=False, compare=False)
    job_tick: int | None = field(default=None, repr=False, compare=False)
    jobs_done: int = field(default=0, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        """Season-file form."""
        return {"cfg": self.cfg, "notices": self.notices, "suspended": self.suspended,
                "defaulted": list(self.defaulted), "issuance": self.issuance,
                "log": self.log[-200:]}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "HybridsState":
        """Inverse of :meth:`to_dict`."""
        import copy
        raw = copy.deepcopy(dict(raw))
        cfg = hy.default_block()
        cfg.update(raw.get("cfg") or {})
        return cls(cfg=cfg, notices=dict(raw.get("notices") or {}),
                   suspended={str(k): int(v) for k, v in
                              (raw.get("suspended") or {}).items()},
                   defaulted=[str(x) for x in raw.get("defaulted") or []],
                   issuance=dict(raw.get("issuance") or {}),
                   log=list(raw.get("log") or []))


def state_of(ms: Any) -> HybridsState:
    """The MarketState's HybridsState (created on first use)."""
    st = getattr(ms, "hybrids", None)
    if not isinstance(st, HybridsState):
        st = HybridsState()
        ms.hybrids = st
    return st


def _registry() -> Any:
    from plugins import arena
    return arena


def _market() -> Any:
    return getattr(_registry(), "market_state", None)


# ---------------------------------------------------------------------------
# Marks (shared pricers; the lattice results come from the engine)
# ---------------------------------------------------------------------------

def _rating_of_issuer(credit: Any, issuer: str) -> str:
    """An issuer's live rating: an equity issuer's key, else an M10
    corporate's rating bond, else its default."""
    if credit is not None:
        if issuer in getattr(credit, "issuers", {}):
            r = credit.issuer_rating(issuer)
            if r:
                return r
        key = issuer_key(issuer)
        if key in credit.ratings:
            return credit.ratings[key]
        bond = hy.CORPORATE_RATING_BONDS.get(issuer)
        if bond and bond in credit.ratings:
            return credit.ratings[bond]
    return hy.CORPORATE_DEFAULT_RATINGS.get(issuer) or hy.DEFAULT_EQUITY_ISSUERS.get(
        issuer, "BBB")


def issuer_spread_bp(ms: Any, issuer: str) -> float:
    """The issuer's credit spread in bp (its rating's spread plus any M21
    issuer-wide add-on)."""
    credit = getattr(ms, "credit", None)
    if credit is None:
        from plugins.curves.credit import SPREADS_BP
        return float(SPREADS_BP.get(_rating_of_issuer(None, issuer), 150.0))
    iss = credit.issuers.get(issuer)
    if iss is not None:
        try:
            return float(credit.base_spread_bp(issuer))
        except (KeyError, ValueError):
            pass
    return float(credit.spread(_rating_of_issuer(credit, issuer)))


def cb_mark(spec: Any, ms: Any, S: float, day: int) -> dict[str, float] | None:
    """The convertible's instrument_mark today at spot `S` from the last
    published lattice (Taylor in S, σ and s between completions), the call
    notice override, accrued and the per-bond greeks. None before the
    first pricing."""
    st = getattr(ms, "hybrids", None)
    if st is None:
        return None
    res = st.results.get(spec.symbol)
    if res is None:
        return None
    cr = hy.conversion_ratio_per_100(spec)
    ai = hy.accrued_at(spec, day)
    dS = float(S) - res["S"]
    live = st.live.get(spec.symbol) or {}
    dsig = float(live.get("sigma", res["sigma"])) - res["sigma"]
    dspr = float(live.get("s", res["s"])) - res["s"]
    dirty = (res["value"] + res["delta"] * dS + 0.5 * res["gamma"] * dS * dS
             + res["vega"] * dsig / hy.VOL_POINT + res["cs01"] * dspr / hy.ONE_BP)
    par = cr * float(S)
    dirty = max(dirty, par, 0.0)
    notice = st.notices.get(spec.symbol)
    called = bool(notice and not notice.get("executed"))
    if called:
        dirty = max(par, float(notice["call_price"]) + ai)
    clean = max(0.0, dirty - ai)
    mult = spec.multiplier
    floor = res.get("floor", 0.0)
    out = {"clean": clean, "dirty": dirty, "accrued": ai, "parity": par,
           "conversion_price": hy.conversion_price(spec),
           "conversion_ratio": float(spec.params["conversion_ratio"]),
           "premium_pct": hy.premium(clean, par) * 100.0, "bond_floor": floor,
           "delta_shares": res["delta"] * mult, "gamma": res["gamma"] * mult,
           "vega": res["vega"] * mult, "cs01": res["cs01"] * mult,
           "delta_per_100": res["delta"], "hold": res["hold"],
           "sigma": float(live.get("sigma", res["sigma"])),
           "spread_bp": float(live.get("s", res["s"])) * 1e4,
           "rating_idx": res.get("rating_idx", -1.0), "T": res["T"],
           "day": float(day), "model": res["value"], "model_S": res["S"],
           "call_notice": 1.0 if called else 0.0}
    if called:
        out["notice_due"] = float(notice.get("session_due", 0))
    return out


def make_cb_price_fn(symbol: str, registry: Any = None):
    """Registry pricer for one convertible: the clean model price at the
    underlying's fundamental this tick (refreshes market_state.marks)."""
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        reg = registry if registry is not None else _registry()
        ms = params.get("market") or _market()
        spec = reg.spec_for(symbol)
        if ms is None or not hy.is_convertible(spec):
            return prev_price
        S = float(reg.prices.get(spec.underlying) or 0.0)
        if S <= 0:
            return prev_price
        try:
            mark = cb_mark(spec, ms, S, int(ms.day))
        except (KeyError, ValueError, ZeroDivisionError):
            return prev_price
        if mark is None:
            return prev_price
        ms.marks[symbol] = mark
        return mark["clean"]

    price_fn.__name__ = f"cb_{symbol}"
    return price_fn


def _last_div_day(spec: Any, day: int) -> int:
    p = spec.params
    first = int(p.get("first_div_day", p.get("listing_day", 0)))
    if day < first:
        return first - hy.DIV_PERIOD_DAYS
    return first + ((day - first) // hy.DIV_PERIOD_DAYS) * hy.DIV_PERIOD_DAYS


def next_div_day(spec: Any, day: int) -> int:
    """The next dividend day strictly after `day`."""
    return _last_div_day(spec, day) + hy.DIV_PERIOD_DAYS


def is_div_day(spec: Any, day: int) -> bool:
    """True on a preferred's dividend day."""
    first = int(spec.params.get("first_div_day", spec.params.get("listing_day", 0)))
    return day >= first and (day - first) % hy.DIV_PERIOD_DAYS == 0


def pfd_mark(spec: Any, ms: Any, day: int) -> dict[str, float] | None:
    """The preferred's instrument_mark: YTW on the live curve and issuer
    spread, less suspended dividends, plus the dividend accrued since the
    last payment; 0 after an issuer default."""
    curve = (getattr(ms, "curves", None) or {}).get("USD")
    if curve is None:
        return None
    p = spec.params
    issuer = str(p["issuer"])
    st = getattr(ms, "hybrids", None)
    d_q = hy.pfd_dividend(float(p["par"]), float(p["dividend_rate"]), int(p.get("frequency", 4)))
    bond = hy.CORPORATE_RATING_BONDS.get(issuer)
    credit = getattr(ms, "credit", None)
    iss = credit.issuers.get(issuer) if credit is not None else None
    defaulted = (spec.symbol in (st.defaulted if st else ())
                 or (bond is not None and bond in (getattr(ms, "defaults", None) or {}))
                 or bool(iss is not None and iss.defaulted))
    spread = issuer_spread_bp(ms, issuer)
    y = hy.pfd_yield(curve.zero(30.0), spread, float(p.get("subordination_bp", 200.0)))
    if defaulted:
        return {"ytw": 0.0, "perp_value": 0.0, "call_value": 0.0, "yield": y,
                "mark": 0.0, "accrued_div": 0.0, "dividend": d_q, "defaulted": 1.0,
                "next_dividend": float(next_div_day(spec, day)), "suspended": 0.0,
                "spread_bp": spread, "day": float(day)}
    susp = int((st.suspended if st else {}).get(spec.symbol, 0))
    q = hy.quarters_to(day, p.get("call_day"))
    px = hy.pfd_price(d_q, y, q, float(p.get("call_price", 25.0)), suspended=susp)
    last = _last_div_day(spec, day)
    acc = 0.0 if susp else d_q * max(0, day - last) / hy.DIV_PERIOD_DAYS
    return {"ytw": px["ytw"], "perp_value": px["perp"],
            "call_value": px["to_call"] if math.isfinite(px["to_call"]) else 0.0,
            "yield": y, "mark": px["ytw"] + acc, "accrued_div": acc, "dividend": d_q,
            "next_dividend": float(next_div_day(spec, day)), "suspended": float(susp),
            "lost_pv": px["lost_pv"], "spread_bp": spread,
            "quarters_to_call": float(q) if q is not None else -1.0, "day": float(day)}


def make_pfd_price_fn(symbol: str, registry: Any = None):
    """Registry pricer for one preferred (YTW + accrued dividend)."""
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        reg = registry if registry is not None else _registry()
        ms = params.get("market") or _market()
        spec = reg.spec_for(symbol)
        if ms is None or not hy.is_preferred(spec):
            return prev_price
        try:
            mark = pfd_mark(spec, ms, int(ms.day))
        except (KeyError, ValueError, ZeroDivisionError):
            return prev_price
        if mark is None:
            return prev_price
        ms.marks[symbol] = mark
        return max(0.0, mark["mark"])

    price_fn.__name__ = f"pfd_{symbol}"
    return price_fn


def price_fn_for(spec: Any, registry: Any = None):
    """The registry pricer for any hybrid spec (season restore)."""
    if hy.is_convertible(spec):
        return make_cb_price_fn(spec.symbol, registry)
    return make_pfd_price_fn(spec.symbol, registry)


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

class HybridsEngine:
    """Convertibles, preferreds and their lifecycle on one venue."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self.coupon_paid: dict[str, int] = {}
        self.div_paid: dict[str, int] = {}
        # (symbol, what, key) lifecycle steps THIS venue has executed.
        self.executed: set[tuple[str, str, int]] = set()
        # house:issuer:<UND> → net cash (proceeds in, coupons / redemptions /
        # cash in lieu out) and shares issued on conversion.
        self.issuer_cash: dict[str, float] = {}
        self.shares_issued: dict[str, int] = {}
        self.requests: list[tuple[Any, str, Any]] = []
        # Underlying prints in a convertible bookbuild window: deal → [Σpq, Σq, Σmark, n].
        self.windows: dict[str, list[float]] = {}
        self.tick_ms: list[float] = []
        self._announced: set[str] = set()
        # Listed issues whose float the house dealer has not bought yet.
        self.unplaced: dict[str, int] = {}

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    @property
    def active(self) -> bool:
        """True while the week has hybrids_enabled and state exists."""
        return (bool(self.s.scenario.flag(FLAG))
                and getattr(self.s.market_state, "hybrids", None) is not None)

    @property
    def state(self) -> HybridsState:
        return state_of(self.s.market_state)

    def convertibles(self) -> list[str]:
        """Listed convertibles on this venue, book order."""
        return [s for s in self.s.books if hy.is_convertible(self.s.specs[s])]

    def preferreds(self) -> list[str]:
        """Listed preferreds on this venue, book order."""
        return [s for s in self.s.books if hy.is_preferred(self.s.specs[s])]

    def symbols(self) -> list[str]:
        return [s for s in self.s.books if hy.handles(self.s.specs[s])]

    # ------------------------------------------------------------------
    # Venue-local persistence (season-file key "hybrids_venue")
    # ------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """What THIS venue has paid / executed. {} while nothing happened, so
        a season without hybrid weeks writes no key."""
        if not (self.coupon_paid or self.div_paid or self.executed or self.issuer_cash):
            return {}
        return {"coupon_paid": dict(self.coupon_paid), "div_paid": dict(self.div_paid),
                "executed": sorted([a, b, int(c)] for a, b, c in self.executed),
                "issuer_cash": dict(self.issuer_cash),
                "shares_issued": dict(self.shares_issued)}

    def restore(self, raw: Any, merge: bool = False) -> None:
        """Inverse of to_dict (a merge keeps the union / the later day)."""
        if not isinstance(raw, dict):
            return
        try:
            cp = {str(k): int(v) for k, v in (raw.get("coupon_paid") or {}).items()}
            dp = {str(k): int(v) for k, v in (raw.get("div_paid") or {}).items()}
            ex = {(str(a), str(b), int(c)) for a, b, c in raw.get("executed") or []}
            ic = {str(k): float(v) for k, v in (raw.get("issuer_cash") or {}).items()}
            si = {str(k): int(v) for k, v in (raw.get("shares_issued") or {}).items()}
        except (TypeError, ValueError):
            logger.warning("Season file: unreadable hybrids_venue — ignored")
            return
        if not merge:
            self.coupon_paid, self.div_paid, self.executed = {}, {}, set()
            self.issuer_cash, self.shares_issued = {}, {}
        for d, src in ((self.coupon_paid, cp), (self.div_paid, dp)):
            for k, v in src.items():
                d[k] = max(v, d.get(k, -10**9))
        self.executed |= ex
        for k, v in ic.items():
            self.issuer_cash.setdefault(k, v)
        for k, v in si.items():
            self.shares_issued.setdefault(k, v)

    # ------------------------------------------------------------------
    # Listing (§25.1)
    # ------------------------------------------------------------------

    def ipo_symbols(self, scen: Any) -> set[str]:
        """Convertibles the week issues through a bookbuild."""
        return {str(ev.get("symbol")) for ev in getattr(scen, "events", []) or []
                if isinstance(ev, dict) and ev.get("kind") == "ipo"
                and ev.get("deal_kind") == "convertible"}

    def configure(self, scen: Any) -> list[str]:
        """Register the issuers and list the week's hybrids. Idempotent per
        symbol. Returns the newly listed symbols."""
        if not scen.flag(FLAG) or not scen.flag("rates_enabled"):
            return []
        try:
            return self._configure(scen)
        except Exception:
            logger.exception("HYBRIDS  configure failed — nothing listed")
            return []

    def _configure(self, scen: Any) -> list[str]:
        s = self.s
        ms = s.market_state
        if not ms.active:
            import exchange.rates as rates
            rates.activate(s, scen)
        cfg = hy.validate_block(getattr(scen, "hybrids", None) or None, f"week {scen.week}")
        st = self.state
        st.cfg = cfg
        self._register_issuers(cfg)
        today = s.day_index()
        skip = self.ipo_symbols(scen)
        listed: list[str] = []
        for sym in cfg["list"]:
            if sym in skip or sym in s.books or sym in s.expired:
                continue
            if sym in hy.CONVERTIBLES:
                spec = hy.standard_convertible(
                    sym, today, cfg["seasoned_days"].get(sym))
                listed.append(self._list_cb(spec))
            else:
                spec = hy.standard_preferred(sym, today, cfg["call_day"].get(sym))
                spec = dataclasses.replace(spec, params=dict(
                    spec.params, first_div_day=today + int(cfg["first_div_day"])))
                listed.append(self._list_pfd(spec))
        # Convertibles issued in an earlier block (or by another venue) that
        # are still registered: list them here too.
        for sym, rec in st.issuance.items():
            if sym in s.books or sym in s.expired:
                continue
            spec = s.registry.spec_for(sym)
            if hy.is_convertible(spec) and rec.get("listed"):
                listed.append(self._list_cb(spec))
        out = [x for x in listed if x]
        for sym in out:
            ac = s.specs[sym].asset_class
            n = int(cfg["dealer_float"].get(ac, 0))
            if n > 0 and sym not in st.issuance:
                self.unplaced[sym] = n
        if out:
            logger.info("HYBRIDS LISTED  %s (day %d)", ", ".join(out), today)
        return out

    def is_house(self, team_id: str) -> bool:
        """A house hybrid desk: in HYBRID_HOUSE_IDS AND a house bot (both env only)."""
        return team_id in config.HYBRID_HOUSE_IDS and config.is_house_bot(team_id)

    def house_exempt(self, team_id: str, symbol: str) -> bool:
        """The house hybrid desks are the market's furniture: the per-symbol
        position limit and the borrow pool do not apply to the hybrids or to
        the convertibles' underlyings (a launch hedge is thousands of shares)."""
        if not self.active or not self.is_house(team_id):
            return False
        spec = self.s.specs[symbol]
        if hy.handles(spec):
            return True
        if any(self.s.specs[c].underlying == symbol for c in self.convertibles()):
            return True
        return any(rec.get("underlying") == symbol for rec in self.state.issuance.values())

    def _place_float(self) -> None:
        """Sell each listed issue's float to the first house hybrid desk on
        the venue, at the model price (cash to the house issuer)."""
        s = self.s
        for sym, n in list(self.unplaced.items()):
            if sym not in s.books:
                self.unplaced.pop(sym, None)
                continue
            for bot in config.HYBRID_HOUSE_IDS:
                p = s.portfolios.get(bot)
                if p is None or not self.is_house(bot):
                    continue
                spec = s.specs[sym]
                px = float(s.ref_prices.get(sym) or 0.0)
                if px <= 0:
                    break
                cash = hy.fill_cash(spec, px, n)
                p._book_signed_fill(sym, px, +n, spec.multiplier)
                p._credit(spec.currency, -cash)
                und = spec.underlying or str(spec.params.get("issuer"))
                acct = ISSUER_ACCOUNT.format(und=und)
                self.issuer_cash[acct] = self.issuer_cash.get(acct, 0.0) + cash
                logger.info("HYBRIDS FLOAT  %s: %d to %s at %.3f", sym, n, bot, px)
                self.unplaced.pop(sym, None)
                break

    def _register_issuers(self, cfg: dict) -> None:
        from plugins.curves.credit import CreditState, Issuer
        ms = self.s.market_state
        if ms.credit is None:
            ms.credit = CreditState()
        credit = ms.credit
        for und, rating in cfg["issuers"].items():
            key = issuer_key(und)
            if key not in credit.ratings:
                credit.set_rating(key, rating)
            credit.add_issuer(Issuer(und, key))

    def _tag_issuer(self, spec: Any) -> None:
        credit = self.s.market_state.credit
        iss = credit.issuers.get(str(spec.params.get("issuer"))) if credit else None
        if iss is not None and spec.symbol not in iss.symbols:
            iss.symbols.append(spec.symbol)

    def _same(self, spec: Any) -> Any:
        """The registry's spec when another venue already registered the
        same terms (re-listing), else None."""
        reg = self.s.registry
        existing = reg.spec_for(spec.symbol)
        if existing is not None and existing == spec and spec.symbol in reg.securities:
            return existing
        return None

    def _list_cb(self, spec: Any, market_price: float | None = None,
                 register: bool | None = None) -> str:
        s = self.s
        sym = spec.symbol
        existing = self._same(spec)
        if register is None:
            register = existing is None
        if existing is not None:
            spec = existing
        self._tag_issuer(spec)
        try:
            s.options.surface(spec.underlying)          # track the vol surface
        except Exception:
            logger.exception("HYBRIDS  no vol surface for %s", spec.underlying)
        if register:
            s.registry.register_instrument(
                spec, make_cb_price_fn(sym), base_price=100.0, color=hy.color(sym),
                tick_order=hy.TICK_ORDER)
            s.specs.refresh(sym)
        self.price_now([sym])
        base = market_price or ((s.market_state.marks.get(sym) or {}).get("clean")
                                or s.registry.prices.get(sym) or 100.0)
        if register:
            s.registry.prices[sym] = base
        s._list_instrument(spec, make_cb_price_fn(sym), base, hy.color(sym),
                           market_price=market_price, tick_order=hy.TICK_ORDER,
                           register=False)
        s._record_listing(s.specs[sym], base, hy.color(sym), "hybrids")
        return sym

    def _list_pfd(self, spec: Any) -> str:
        s = self.s
        sym = spec.symbol
        existing = self._same(spec)
        register = existing is None
        if existing is not None:
            spec = existing
        mark = pfd_mark(spec, s.market_state, s.day_index())
        if mark:
            s.market_state.marks[sym] = mark
        base = (mark or {}).get("mark") or s.registry.prices.get(sym) or 25.0
        s._list_instrument(spec, make_pfd_price_fn(sym), base, hy.color(sym),
                           tick_order=hy.TICK_ORDER, register=register)
        s._record_listing(s.specs[sym], base, hy.color(sym), "hybrids")
        return sym

    def adopt(self, spec: Any) -> None:
        """A hybrid re-listed from the season file joins the engine."""
        if hy.is_convertible(spec):
            self._tag_issuer(spec)
            try:
                self.s.options.surface(spec.underlying)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # The lattice (§25.2)
    # ------------------------------------------------------------------

    def _spot(self, und: str) -> float:
        reg = self.s.registry
        return float(reg.prices.get(und) or self.s.ref_prices.get(und) or 0.0)

    def inputs(self, spec: Any, S: float | None = None, day: int | None = None
               ) -> tuple[hy.CBTerms, dict[str, float]] | None:
        """The lattice terms for one convertible today (None once matured or
        without a spot / curve)."""
        s = self.s
        ms = s.market_state
        day = s.day_index() if day is None else int(day)
        p = spec.params
        mat = int(p["maturity_day"])
        if day >= mat:
            return None
        S = self._spot(spec.underlying) if S is None else float(S)
        curve = (getattr(ms, "curves", None) or {}).get("USD")
        if S <= 0 or curve is None:
            return None
        T = (mat - day) / 252.0
        r = float(curve.zero(max(T, 1e-6)))
        spread = issuer_spread_bp(ms, str(p["issuer"])) / 1e4
        try:
            q = float(s.options.dividend_yield(spec.underlying, S, T))
        except Exception:
            q = 0.0
        K = hy.conversion_price(spec)
        sigma = 0.30
        try:
            surf = s.options.surface(spec.underlying)
            if surf is not None:
                sigma = float(surf.sigma(K, S * math.exp((r - q) * T), T))
        except Exception:
            pass
        cpn = hy.coupon_amount(spec)
        coupons = tuple(((cd - day) / 252.0, cpn) for cd in hy.coupon_days(spec, day))
        cs = p.get("call_start_day")
        call_start = None if cs is None else max(0.0, (int(cs) - day) / 252.0)
        pd = p.get("put_day")
        put_t = None if pd is None or int(pd) <= day else (int(pd) - day) / 252.0
        terms = hy.CBTerms(S=S, CR=hy.conversion_ratio_per_100(spec), T=T, sigma=sigma,
                           r=r, s=spread, q=q, face=100.0, coupons=coupons,
                           call_start=call_start,
                           call_price=float(p.get("call_price") or 0.0),
                           put_t=put_t, put_price=float(p.get("put_price") or 0.0))
        from plugins.curves.credit import RATINGS
        rating = _rating_of_issuer(ms.credit, str(p["issuer"]))
        meta = {"S": S, "sigma": sigma, "r": r, "s": spread, "q": q, "T": T,
                "day": float(day), "floor": hy.bond_floor(terms),
                "rating_idx": float(RATINGS.index(rating)) if rating in RATINGS else -1.0}
        return terms, meta

    def _start_job(self, symbols: list[str]) -> bool:
        st = self.state
        rows, cols = [], []
        for sym in symbols:
            spec = self.s.specs[sym]
            got = self.inputs(spec)
            if got is None:
                continue
            terms, meta = got
            rows.append((sym, meta))
            cols += hy.bump_columns(terms)
        if not cols:
            st.job, st.job_rows = None, []
            return False
        n = max(2, int(config.CB_TREE_STEPS))
        st.job = hy.Lattice(cols, n, clamp_p=True)
        st.job_rows = rows
        return True

    def _publish(self) -> None:
        st = self.state
        job = st.job
        out = hy.greeks_from(job.terms, job.result())
        for (sym, meta), g in zip(st.job_rows, out):
            st.results[sym] = {**meta, **g}
        st.job, st.job_rows = None, []
        st.jobs_done += 1

    def price_now(self, symbols: list[str] | None = None) -> None:
        """Run a full lattice for `symbols` (default: every listed
        convertible) synchronously and publish it — listing, events, tests.
        A pricing in flight is left alone."""
        syms = symbols if symbols is not None else self.convertibles()
        st = self.state
        saved = (st.job, st.job_rows)
        try:
            if self._start_job([x for x in syms if x in self.s.specs or
                                self.s.registry.spec_for(x) is not None]):
                st.job.run()
                self._publish()
        except Exception:
            logger.exception("HYBRIDS  lattice pricing failed — marks kept")
        finally:
            st.job, st.job_rows = saved
        self._refresh_marks(syms)

    def _refresh_marks(self, symbols: list[str]) -> None:
        s = self.s
        ms = s.market_state
        for sym in symbols:
            spec = s.registry.spec_for(sym)
            if not hy.is_convertible(spec):
                continue
            mark = cb_mark(spec, ms, self._spot(spec.underlying), s.day_index())
            if mark is not None:
                ms.marks[sym] = mark

    def step_lattice(self) -> None:
        """One tick of the shared lattice: CB_TREE_STEPS / CB_PRICE_EVERY_TICKS
        backward steps (once per tick across the venues of a market); a
        finished pricing publishes and the next one starts."""
        st = self.state
        tick = int(self.s.tick)
        if st.job_tick == tick:
            return
        st.job_tick = tick
        live = self.convertibles()
        if not live:
            st.job = None
            return
        every = max(1, int(config.CB_PRICE_EVERY_TICKS))
        # Even ticks: building a lattice costs about INIT_STEPS backward
        # steps, so the tick that builds one runs that many fewer.
        k = int(math.ceil((max(2, int(config.CB_TREE_STEPS)) + INIT_STEPS) / every))
        if st.job is None:
            self._start_job(live)
            if st.job is None:
                return
            k = max(1, k - INIT_STEPS)
        try:
            if st.job.advance(k):
                self._publish()
        except Exception:
            logger.exception("HYBRIDS  lattice step failed — restarted")
            st.job, st.job_rows = None, []

    def _update_live(self) -> None:
        """σ and s per convertible now (the pricers' Taylor terms)."""
        st = self.state
        ms = self.s.market_state
        for sym in self.convertibles():
            res = st.results.get(sym)
            if res is None:
                continue
            spec = self.s.specs[sym]
            sig = res["sigma"]
            try:
                surf = self.s.options.surface(spec.underlying)
                if surf is not None and res["T"] > 0:
                    S = self._spot(spec.underlying) or res["S"]
                    sig = float(surf.sigma(hy.conversion_price(spec),
                                           S * math.exp((res["r"] - res["q"]) * res["T"]),
                                           res["T"]))
            except Exception:
                pass
            st.live[sym] = {"sigma": sig,
                            "s": issuer_spread_bp(ms, str(spec.params["issuer"])) / 1e4}

    # ------------------------------------------------------------------
    # The tick
    # ------------------------------------------------------------------

    async def on_tick(self) -> None:
        """The lattice step, call notices that end now, conversion requests
        (end of the tick, at this tick's mark) and the bookbuild windows."""
        if not self.active:
            return
        if self.unplaced:
            self._place_float()
        t0 = time.perf_counter()
        self.step_lattice()
        self._update_live()
        self.tick_ms.append((time.perf_counter() - t0) * 1e3)
        if len(self.tick_ms) > 20000:
            del self.tick_ms[:5000]
        st = self.state
        for sym, notice in list(st.notices.items()):
            if notice.get("executed") or sym not in self.s.books:
                continue
            if int(self.s.tick) >= int(notice["due"]):
                await self._call_end(sym, notice)
        await self._window_marks()
        if self.requests:
            pending, self.requests = self.requests, []
            for ws, team_id, msg in pending:
                await self._convert_request(ws, team_id, msg)

    # ------------------------------------------------------------------
    # Lifecycle on the day clock (§25.4, §25.3)
    # ------------------------------------------------------------------

    async def on_day(self, day: int) -> None:
        """Coupons, puts, maturities, the issuer's call test (convertibles);
        dividends (preferreds)."""
        if not self.active:
            return
        for sym in list(self.convertibles()):
            try:
                await self._cb_day(sym, day)
            except Exception:
                logger.exception("HYBRIDS  %s day %d failed", sym, day)
        for sym in list(self.preferreds()):
            try:
                await self._pfd_day(sym, day)
            except Exception:
                logger.exception("HYBRIDS  %s day %d failed", sym, day)

    async def _cb_day(self, sym: str, day: int) -> None:
        s = self.s
        spec = s.specs[sym]
        p = spec.params
        mat = int(p["maturity_day"])
        if day >= mat:
            await self._mature(sym, spec, day)
            return
        if hy.is_coupon_day(spec, day) and self.coupon_paid.get(sym, -1) < day:
            self.coupon_paid[sym] = day
            await self._pay_coupon(sym, spec, day)
        pd = p.get("put_day")
        if pd is not None and int(pd) == day and (sym, "put", day) not in self.executed:
            await self._put(sym, spec, day)
            if sym not in s.books:
                return
        cs = p.get("call_start_day")
        st = self.state
        if cs is not None and day >= int(cs) and sym not in st.notices:
            res = st.results.get(sym)
            if res is not None and res["hold"] > float(p["call_price"]):
                await self.call(sym, forced=False,
                                reason=(f"holding value {res['hold']:.2f} > call "
                                        f"price {float(p['call_price']):.2f}"))

    async def _pay_coupon(self, sym: str, spec: Any, day: int) -> None:
        import exchange.rates as rates
        paid = await rates.pay_coupon(self.s, sym, spec, day)
        acct = ISSUER_ACCOUNT.format(und=spec.underlying)
        self.issuer_cash[acct] = self.issuer_cash.get(acct, 0.0) - sum(paid.values())

    async def _pfd_day(self, sym: str, day: int) -> None:
        s = self.s
        spec = s.specs[sym]
        if not is_div_day(spec, day) or self.div_paid.get(sym, -10**9) >= day:
            return
        self.div_paid[sym] = day
        st = self.state
        mark = pfd_mark(spec, s.market_state, day) or {}
        if mark.get("defaulted"):
            return
        if int(st.suspended.get(sym, 0)) > 0:
            key = ("pfd_skip", sym, day)
            if s.market_state.once(key):
                st.suspended[sym] = int(st.suspended[sym]) - 1
                if st.suspended[sym] <= 0:
                    st.suspended.pop(sym, None)
            await s._broadcast(SessionEvent(
                event="PFD_SUSPENSION",
                message=(f"{sym}: the day-{day} dividend is NOT paid (suspended; "
                         f"non-cumulative — lost)"),
                data={"symbol": sym, "day": day, "skipped": True,
                      "remaining": int(st.suspended.get(sym, 0)), "tick": s.tick}))
            return
        from exchange.calendar import DIVIDEND, CalendarEvent
        d_q = hy.pfd_dividend(float(spec.params["par"]), float(spec.params["dividend_rate"]))
        ev = CalendarEvent(kind=DIVIDEND, tick=int(s.tick - s.session_open_tick),
                           symbol=sym, amount_per_share=round(d_q, 6))
        await s._pay_dividend(ev)

    # ------------------------------------------------------------------
    # Calls, puts, maturity, conversion (§25.4)
    # ------------------------------------------------------------------

    async def call(self, sym: str, forced: bool, reason: str = "") -> bool:
        """Issue a CB_CALL notice (once per symbol across venues; each venue
        announces it)."""
        s = self.s
        st = self.state
        spec = s.specs[sym] if sym in s.books else s.registry.spec_for(sym)
        if not hy.is_convertible(spec):
            return False
        notice = st.notices.get(sym)
        if notice is None:
            ticks = max(0, int(config.CB_CALL_NOTICE_TICKS))
            notice = {"tick": int(s.tick), "due": int(s.tick) + ticks,
                      "session_due": int(s.tick) + ticks - int(s.session_open_tick),
                      "call_price": float(spec.params.get("call_price") or 100.0),
                      "forced": bool(forced), "notice_ticks": ticks,
                      "session_tick": int(s.tick) - int(s.session_open_tick),
                      "reason": reason}
            st.notices[sym] = notice
            st.log.append({"event": "call", "symbol": sym, **notice})
        self._refresh_marks([sym])
        logger.warning("CB CALL  %s at %.2f — notice %d ticks (%s)", sym,
                       notice["call_price"], notice["notice_ticks"],
                       "forced" if notice["forced"] else "engine")
        await s._broadcast(SessionEvent(
            event="CB_CALL",
            message=(f"{sym} CALLED at {notice['call_price']:.2f} — in "
                     f"{notice['notice_ticks']} ticks every bond converts if "
                     f"parity beats the call price plus accrued, else is redeemed"),
            data={"symbol": sym, "call_price": notice["call_price"],
                  "notice_ticks": notice["notice_ticks"],
                  "due_tick": notice["session_due"], "forced": notice["forced"],
                  "conversion_price": round(hy.conversion_price(spec), 6),
                  "tick": s.tick}))
        return True

    async def _call_end(self, sym: str, notice: dict) -> None:
        key = (sym, "call", int(notice["tick"]))
        if key in self.executed:
            return
        self.executed.add(key)
        notice["executed"] = True
        spec = self.s.specs[sym]
        await self._convert_or_redeem(sym, spec, float(notice["call_price"]), "call")

    async def _put(self, sym: str, spec: Any, day: int) -> None:
        """Engine auto-put: on put_day every position is put at put_price
        when it beats the clean mark — the bond's value WITHOUT the put
        (repriced on the lattice for today, the put date itself; the live
        mark still carries the put's own value)."""
        s = self.s
        self.executed.add((sym, "put", day))
        put = float(spec.params["put_price"])
        clean = float(s.ref_prices.get(sym) or 0.0)
        got = self.inputs(spec, day=day)
        if got is not None:
            try:
                n = max(2, int(config.CB_TREE_STEPS))
                lat = hy.Lattice([got[0]], n, clamp_p=True).run()
                clean = float(lat.result()["value"][0]) - hy.accrued_at(spec, day)
            except ValueError:
                pass
        if not put > clean:
            logger.info("CB PUT  %s not exercised (mark %.2f >= put %.2f)", sym, clean, put)
            return
        ai = hy.accrued_at(spec, day)
        redeemed = self._redeem_all(sym, spec, put, ai)
        self.state.log.append({"event": "put", "symbol": sym, "put_price": put,
                               "mark": clean, "redeemed": redeemed, "tick": s.tick})
        await self._send_portfolios(redeemed)
        await s._broadcast(SessionEvent(
            event="CB_PUT",
            message=(f"{sym} PUT at {put:.2f} (mark {clean:.2f}) — every position "
                     f"redeemed at the put price plus accrued"),
            data={"symbol": sym, "put_price": put, "mark": round(clean, 6),
                  "redeemed": redeemed, "tick": s.tick}))
        s.ref_prices[sym] = put
        await s.settlement.expire(sym, spec)

    async def _mature(self, sym: str, spec: Any, day: int) -> None:
        """Maturity: convert if parity beats face, else redeem at face plus
        the last coupon."""
        s = self.s
        if (sym, "maturity", day) in self.executed:
            return
        self.executed.add((sym, "maturity", day))
        S = float(s.ref_prices.get(spec.underlying) or self._spot(spec.underlying))
        if hy.conversion_ratio_per_100(spec) * S > 100.0:
            await self._convert_or_redeem(sym, spec, 100.0, "maturity")
            return
        if hy.is_coupon_day(spec, day) and self.coupon_paid.get(sym, -1) < day:
            self.coupon_paid[sym] = day
            await self._pay_coupon(sym, spec, day)
        redeemed = self._redeem_all(sym, spec, 100.0, 0.0)
        await self._send_portfolios(redeemed)
        await s._broadcast(SessionEvent(
            event="CB_CONVERSION",
            message=f"{sym} matured — redeemed at par (parity below face)",
            data={"symbol": sym, "reason": "maturity", "converted": {},
                  "redeemed": redeemed, "tick": s.tick}))
        s.ref_prices[sym] = 100.0
        await s.settlement.expire(sym, spec)

    async def _convert_or_redeem(self, sym: str, spec: Any, price: float,
                                 reason: str) -> None:
        """Every position converts if CR × S beats price + accrued (at this
        tick's mark), else is redeemed at price + accrued; then the bond is
        delisted. CB_CONVERSION {symbol, converted, redeemed}."""
        s = self.s
        day = s.day_index()
        ai = hy.accrued_at(spec, day) if reason != "maturity" else 0.0
        S = float(s.ref_prices.get(spec.underlying) or self._spot(spec.underlying))
        cr = hy.conversion_ratio_per_100(spec)
        convert = cr * S > price + ai
        converted: dict[str, int] = {}
        redeemed: dict[str, float] = {}
        if convert:
            clean = float(s.ref_prices.get(sym) or max(cr * S - ai, 0.0))
            for p in list(s.portfolios.values()):
                q = int(p.positions.get(sym, 0))
                if q:
                    shares, _ = self._convert_position(p, spec, q, clean, S)
                    converted[p.team_id] = shares
        else:
            redeemed = self._redeem_all(sym, spec, price, ai)
        rec = {"event": "conversion" if convert else "redemption", "symbol": sym,
               "reason": reason, "S": S, "parity": cr * S, "price": price,
               "accrued": ai, "converted": converted, "redeemed": redeemed,
               "tick": int(s.tick), "session_tick": int(s.tick - s.session_open_tick)}
        self.state.log.append(rec)
        touched = list(converted) + list(redeemed)
        await self._send_portfolios(touched)
        for tid, shares in converted.items():
            ws = s.clients.get(tid)
            if ws is not None:
                await s._send(ws, ExerciseNotice(
                    symbol=sym, kind="converted", quantity=abs(int(
                        round(shares / float(spec.params["conversion_ratio"])))),
                    strike=round(hy.conversion_price(spec), 6),
                    deliveries={spec.underlying: int(shares)}, detail=reason))
        await self._over_limit(spec.underlying, list(converted))
        what = (f"converted into {spec.underlying} (parity {cr * S:.2f} > "
                f"{price:.2f} + accrued {ai:.2f})" if convert else
                f"redeemed at {price:.2f} + accrued {ai:.2f} (parity {cr * S:.2f})")
        logger.warning("CB %s  %s %s", reason.upper(), sym, what)
        await s._broadcast(SessionEvent(
            event="CB_CONVERSION",
            message=f"{sym} {what}",
            data={"symbol": sym, "reason": reason, "converted": converted,
                  "redeemed": redeemed, "parity": round(cr * S, 6),
                  "call_price": price, "accrued": round(ai, 6),
                  "underlying_mark": round(S, 6), "tick": s.tick}))
        if convert:
            s.ref_prices[sym] = max(0.0, cr * S - ai)
        else:
            s.ref_prices[sym] = price
        await s.settlement.expire(sym, spec)

    def _convert_position(self, p: Any, spec: Any, q: int, clean: float,
                          S: float) -> tuple[int, float]:
        """Convert `q` bonds (signed) of one portfolio: the bond closes at the
        clean mark (accrued forfeited), CR × q shares are booked at
        clean / CR per share (no P&L at the conversion itself), a fractional
        share is paid in cash at that price. Returns (shares, cash in lieu)."""
        s = self.s
        und_spec = s.specs[spec.underlying]
        ratio = float(spec.params["conversion_ratio"])            # per bond
        per_share = clean * spec.multiplier / ratio
        exact = ratio * abs(q)
        whole = int(math.floor(exact + 1e-9))
        lieu = (exact - whole) * per_share
        if q > 0:
            p.apply_sell(spec, clean, q, 0.0)
            if whole:
                p.apply_buy(und_spec, per_share, whole, 0.0)
            shares = whole
        else:
            p.apply_buy(spec, clean, -q, 0.0)
            if whole:
                p.apply_sell(und_spec, per_share, whole, 0.0)
            shares, lieu = -whole, -lieu
        acct = ISSUER_ACCOUNT.format(und=spec.underlying)
        self.issuer_cash[acct] = self.issuer_cash.get(acct, 0.0) - lieu
        self.shares_issued[acct] = self.shares_issued.get(acct, 0) + shares
        p.positions.pop(spec.symbol, None) if not p.positions.get(spec.symbol) else None
        return shares, lieu

    def _redeem_all(self, sym: str, spec: Any, price: float, ai: float) -> dict[str, float]:
        """Every position is redeemed at price + accrued (per 100); the bond
        position closes (realised against its cost). {team: cash}."""
        s = self.s
        out: dict[str, float] = {}
        acct = ISSUER_ACCOUNT.format(und=spec.underlying)
        for p in list(s.portfolios.values()):
            q = int(p.positions.get(sym, 0))
            if not q:
                continue
            if q > 0:
                p.apply_sell(spec, price, q, 0.0)
            else:
                p.apply_buy(spec, price, -q, 0.0)
            extra = q * ai * spec.multiplier
            p._credit(spec.currency, extra)
            cash = q * (price + ai) * spec.multiplier
            out[p.team_id] = round(cash, 4)
            self.issuer_cash[acct] = self.issuer_cash.get(acct, 0.0) - cash
        return out

    async def _over_limit(self, und: str, team_ids: list[str]) -> None:
        """A conversion is not position-limited; an over-limit holder is told
        and may only reduce (M12's POSITION_OVER_LIMIT)."""
        s = self.s
        if und not in s.specs:
            return
        eq = s.specs[und]
        for tid in team_ids:
            p = s.portfolios.get(tid)
            if p is None:
                continue
            limit = s.position_limit_for(tid, eq)
            q = p.positions.get(und, 0)
            if limit > 0 and abs(q) > limit:
                s.options.mark_over_limit(tid, und)
                ws = s.clients.get(tid)
                if ws:
                    await s._send(ws, SessionEvent(
                        event="POSITION_OVER_LIMIT",
                        message=(f"Conversion left you {q:+d} {und} (limit "
                                 f"±{limit:g}) — you may only reduce it"),
                        data={"symbol": und, "position": q, "limit": limit,
                              "source": "conversion"}))

    async def _send_portfolios(self, team_ids: Any) -> None:
        s = self.s
        for tid in team_ids:
            ws = s.clients.get(tid)
            if ws and tid in s.portfolios:
                await s._send(ws, s.portfolios[tid].to_message(s.ref_prices, s.specs))

    # ------------------------------------------------------------------
    # Voluntary conversion (§25.4, protocol 4)
    # ------------------------------------------------------------------

    async def handle_exercise(self, ws: Any, msg: Any, team_id: str) -> None:
        """An ExerciseRequest: queued for the end of the tick when voluntary
        conversion is on, else rejected (ErrorMsg + ExerciseNotice)."""
        s = self.s
        spec = s.specs[msg.symbol] if msg.symbol in s.books else None
        if not self.active or not hy.is_convertible(spec):
            await self._reject(ws, team_id, msg, "EXERCISE_UNSUPPORTED",
                               f"{msg.symbol} cannot be exercised or converted here "
                               f"(early exercise of options is not enabled)")
            return
        if not self.state.cfg.get("voluntary_conversion"):
            await self._reject(ws, team_id, msg, "CONVERSION_DISABLED",
                               "Voluntary conversion is off this week — "
                               "convertibles convert at a call or at maturity")
            return
        if not s.session_open:
            await self._reject(ws, team_id, msg, "SESSION_CLOSED",
                               "Session not open — conversions run at the end "
                               "of an open tick")
            return
        if not s._take_quota(team_id):
            await self._reject(ws, team_id, msg, "RATE_LIMITED",
                               "Message quota exceeded (a conversion counts as one)")
            return
        self.requests.append((ws, team_id, msg))

    async def _reject(self, ws: Any, team_id: str, msg: Any, code: str,
                      detail: str) -> None:
        note = ExerciseNotice(symbol=msg.symbol, kind="rejected",
                              quantity=int(msg.quantity), request_id=msg.request_id,
                              detail=code)
        self.s._record_aux(type="exercise_notice", team_id=team_id,
                           **note.model_dump(exclude={"type"}))
        if ws is not None:
            await self.s._send(ws, ErrorMsg(code=code, message=detail))
            await self.s._send(ws, note)

    async def _convert_request(self, ws: Any, team_id: str, msg: Any) -> None:
        s = self.s
        p = s.portfolios.get(team_id)
        if msg.symbol not in s.books or p is None:
            await self._reject(ws, team_id, msg, "EXERCISE_UNSUPPORTED",
                               f"{msg.symbol} is no longer listed")
            return
        spec = s.specs[msg.symbol]
        have = int(p.positions.get(msg.symbol, 0))
        q = int(msg.quantity)
        if q <= 0 or q > have:
            await self._reject(ws, team_id, msg, "INSUFFICIENT_POSITION",
                               f"Convert {q} {msg.symbol}: you are long {have}")
            return
        enc = getattr(s, "encumbrances", None)
        if enc is not None and getattr(enc, "entries", None):
            try:
                if q > have - int(enc.encumbered(team_id, msg.symbol)):
                    await self._reject(ws, team_id, msg, "ENCUMBERED",
                                       f"{msg.symbol}: bonds pledged elsewhere")
                    return
            except Exception:
                pass
        S = float(s.ref_prices.get(spec.underlying) or 0.0)
        clean = float(s.ref_prices.get(msg.symbol) or 0.0)
        shares, lieu = self._convert_position(p, spec, q, clean, S)
        self.state.log.append({"event": "voluntary", "symbol": msg.symbol,
                               "team": team_id, "bonds": q, "shares": shares,
                               "tick": int(s.tick)})
        note = ExerciseNotice(symbol=msg.symbol, kind="converted", quantity=q,
                              strike=round(hy.conversion_price(spec), 6),
                              deliveries={msg.symbol: -q, spec.underlying: shares},
                              cash=round(lieu, 4), request_id=msg.request_id,
                              detail="voluntary")
        s._record_aux(type="exercise_notice", team_id=team_id,
                      **note.model_dump(exclude={"type"}))
        if ws is not None:
            await s._send(ws, note)
            await s._send(ws, p.to_message(s.ref_prices, s.specs))
        await self._over_limit(spec.underlying, [team_id])

    # ------------------------------------------------------------------
    # Events (§25.8)
    # ------------------------------------------------------------------

    async def fire_event(self, event: Any) -> None:
        """cb_call / pfd_dividend_suspension; never raises."""
        from exchange import calendar as cal
        try:
            if not self.active:
                return
            sym = str(event.symbol)
            if event.kind == cal.CB_CALL:
                if sym not in self.s.books:
                    logger.warning("CALENDAR cb_call: %s is not a listed convertible", sym)
                    return
                await self.call(sym, forced=True, reason="scenario cb_call (issuer refinancing)")
            elif event.kind == cal.PFD_DIVIDEND_SUSPENSION:
                await self._suspend(sym, int(event.extra.get("quarters", 1)), event)
        except Exception:
            logger.exception("CALENDAR %s failed — skipped", event.kind)

    async def _suspend(self, sym: str, quarters: int, event: Any) -> None:
        import exchange.rates as rates
        s = self.s
        spec = s.specs[sym] if sym in s.books else None
        if not hy.is_preferred(spec):
            logger.warning("CALENDAR pfd_dividend_suspension: %s is not a listed preferred", sym)
            return
        st = self.state
        before = (s.market_state.marks.get(sym) or {}).get("mark")
        if s.market_state.once(("pfd_suspension",) + rates.event_key(s, event)):
            st.suspended[sym] = int(st.suspended.get(sym, 0)) + max(1, quarters)
        mark = pfd_mark(spec, s.market_state, s.day_index()) or {}
        s.market_state.marks[sym] = mark
        st.log.append({"event": "suspension", "symbol": sym, "quarters": quarters,
                       "before": before, "after": mark.get("mark"), "tick": int(s.tick)})
        await s._broadcast(SessionEvent(
            event="PFD_SUSPENSION",
            message=(f"{sym}: the issuer suspends the next {quarters} dividend(s) — "
                     f"non-cumulative, so they are lost; the mark drops by their PV "
                     f"({mark.get('lost_pv', 0.0):.2f})"),
            data={"symbol": sym, "quarters": quarters,
                  "lost_pv": round(float(mark.get("lost_pv", 0.0)), 6),
                  "mark_before": before, "mark_after": mark.get("mark"),
                  "tick": s.tick}))

    def handles_symbol(self, sym: str) -> bool:
        """True when `sym` is a hybrid this engine owns (rates' downgrade /
        default routing)."""
        if not self.active:
            return False
        spec = self.s.specs[sym] if sym in self.s.books else self.s.registry.spec_for(sym)
        return hy.handles(spec)

    async def rerate(self, event: Any) -> None:
        """downgrade / upgrade on a hybrid symbol: the ISSUER's rating moves —
        the convertible's cash part reprices at the new spread (the lattice
        reprices now), the preferred's yield too."""
        import exchange.rates as rates
        s = self.s
        sym, to = str(event.symbol), str(event.extra["to"])
        spec = s.specs[sym] if sym in s.books else s.registry.spec_for(sym)
        ms = s.market_state
        issuer = str(spec.params["issuer"])
        key = issuer_key(issuer) if hy.is_convertible(spec) else (
            hy.CORPORATE_RATING_BONDS.get(issuer) or issuer_key(issuer))
        credit = ms.credit
        before = _rating_of_issuer(credit, issuer)
        old_bp = issuer_spread_bp(ms, issuer)
        mark_before = float(s.ref_prices.get(sym) or 0.0)
        try:
            if ms.once(rates.event_key(s, event)):
                credit.set_rating(key, to)
        except ValueError as exc:
            logger.warning("CALENDAR %s %s: %s", event.kind, sym, exc)
            return
        new_bp = issuer_spread_bp(ms, issuer)
        if hy.is_convertible(spec):
            self._update_live()
            self.price_now([sym])
        else:
            mk = pfd_mark(spec, ms, s.day_index())
            if mk:
                ms.marks[sym] = mk
        mark = ms.marks.get(sym) or {}
        new_model = mark.get("clean", mark.get("mark"))
        eng = s.price_engines.get(sym)
        if new_model is not None and eng is not None:
            eng.update_fair_value(float(new_model))
            s.ref_prices[sym] = eng.market_price
        st = self.state
        st.log.append({"event": event.kind, "symbol": sym, "issuer": issuer,
                       "rating_before": before, "rating_after": to,
                       "spread_bp_before": old_bp, "spread_bp_after": new_bp,
                       "mark_before": mark_before, "model_after": new_model,
                       "cs01": mark.get("cs01"), "tick": int(s.tick)})
        logger.info("CALENDAR %s %s (issuer %s) %s → %s (%+.0f bp)", event.kind, sym,
                    issuer, before, to, new_bp - old_bp)
        await rates._announce(s, event,
                              f"{event.kind.title()}: {issuer} (via {sym}) {before} → "
                              f"{to} (spread {old_bp:.0f} → {new_bp:.0f} bp)",
                              issuer=issuer, rating_before=before, rating_after=to,
                              spread_bp_before=old_bp, spread_bp_after=new_bp)

    async def default_preferred(self, sym: str, event: Any) -> bool:
        """`default` on a preferred of an M10 corporate: its mark goes to 0
        (junior to the bonds)."""
        s = self.s
        spec = s.specs[sym] if sym in s.books else s.registry.spec_for(sym)
        if not hy.is_preferred(spec):
            return False
        st = self.state
        if sym not in st.defaulted:
            st.defaulted.append(sym)
        s.market_state.marks[sym] = pfd_mark(spec, s.market_state, s.day_index()) or {}
        eng = s.price_engines.get(sym)
        if eng is not None:
            eng.impact_buffer = 0.0
            eng.update_fair_value(0.01)
            s.ref_prices[sym] = 0.0
        s.registry.prices[sym] = 0.0
        import exchange.rates as rates
        await rates._announce(s, event, f"DEFAULT: {spec.params['issuer']} — {sym} "
                                        f"(junior) is worth 0", recovery=0.0)
        return True

    # ------------------------------------------------------------------
    # Issuance (§25.5)
    # ------------------------------------------------------------------

    def new_issue_offerings(self) -> list[Any]:
        """One IPOOffering(kind "convertible") per convertible ipo event of
        the week not issued yet."""
        import exchange.ipo as ipo_mod
        s = self.s
        out = []
        for ev in s.scenario.events:
            if not (isinstance(ev, dict) and ev.get("kind") == "ipo"
                    and ev.get("deal_kind") == "convertible"):
                continue
            sym = str(ev["symbol"])
            if sym in s.books or sym in s.ipos or sym in self.state.issuance:
                continue
            meta = dict(ev.get("meta") or {})
            und = str(meta["underlying"])
            rng = ev.get("offer_range") or [98.0, 100.5]
            win = ev.get("window") or [0, int(ev["tick"])]
            deal = ipo_mod.IPOOffering(
                symbol=sym, name=str(ev.get("name") or
                                     f"{und} {float(meta['coupon']) * 100:g}% convertible"),
                shares=int(ev["shares"]), range_lo=float(rng[0]), range_hi=float(rng[1]),
                open_tick=int(win[0]), close_tick=int(win[1]), list_tick=int(ev["tick"]),
                kind="convertible", unit_value=hy.CB_MULTIPLIER,
                meta={"underlying": und, "coupon": float(meta["coupon"]),
                      "premium_pct": float(meta["premium_pct"]),
                      "maturity_days": int(meta["maturity_days"]),
                      "call": meta.get("call"), "put": meta.get("put"),
                      "issuer": str(meta.get("issuer") or und),
                      "frequency": int(meta.get("frequency", 2)),
                      "quote": "price per 100 of face"})
            out.append(deal)
        return out

    async def announce_new_issues(self) -> None:
        """Session open: put the week's convertibles on the bookbuild."""
        if not self.active:
            return
        s = self.s
        for deal in self.new_issue_offerings():
            s.ipos[deal.symbol] = deal
            self.windows[deal.symbol] = [0.0, 0.0, 0.0, 0.0]
            if not getattr(s, "ipo_issuance", True):
                continue
            logger.info("CB BOOKBUILD ANNOUNCED  %s: %d × $1,000 at %.2f–%.2f, "
                        "book t%d–t%d, lists t%d", deal.symbol, deal.shares,
                        deal.range_lo, deal.range_hi, deal.open_tick,
                        deal.close_tick, deal.list_tick)
            await s._broadcast(SessionEvent(
                event="IPO_ANNOUNCE",
                message=(f"Convertible bookbuild: {deal.name} ({deal.symbol}) — "
                         f"{deal.shares:,} × $1,000 at {deal.range_lo:.2f}–"
                         f"{deal.range_hi:.2f} per 100, coupon "
                         f"{deal.meta['coupon'] * 100:g}%, conversion premium "
                         f"{deal.meta['premium_pct'] * 100:g}% over the window VWAP; "
                         f"book t{deal.open_tick}–t{deal.close_tick}, lists "
                         f"t{deal.list_tick}"),
                data=deal.to_public()))

    def on_fill(self, trade: Any, spec: Any) -> None:
        """Underlying prints inside an open convertible bookbuild window."""
        if not self.windows or spec.asset_class != "equity":
            return
        s = self.s
        rel = int(s.tick - s.session_open_tick)
        for sym, acc in self.windows.items():
            deal = s.ipos.get(sym)
            if (deal is None or deal.meta.get("underlying") != trade.symbol
                    or deal.state != "open"
                    or not deal.open_tick <= rel <= deal.close_tick):
                continue
            acc[0] += float(trade.price) * int(trade.quantity)
            acc[1] += int(trade.quantity)

    async def _window_marks(self) -> None:
        """Sample the underlying's mark each window tick (the fallback when it
        does not trade)."""
        if not self.windows:
            return
        s = self.s
        rel = int(s.tick - s.session_open_tick)
        for sym, acc in self.windows.items():
            deal = s.ipos.get(sym)
            if (deal is None or deal.state != "open"
                    or not deal.open_tick <= rel <= deal.close_tick):
                continue
            px = float(s.ref_prices.get(deal.meta.get("underlying"), 0.0) or 0.0)
            if px > 0:
                acc[2] += px
                acc[3] += 1

    def window_reference(self, sym: str) -> tuple[float, str]:
        """The underlying's VWAP over the bookbuild window (TWAP of its marks
        if it never traded; its mark if neither exists)."""
        acc = self.windows.get(sym) or [0.0, 0.0, 0.0, 0.0]
        if acc[1] > 0:
            return acc[0] / acc[1], "vwap"
        if acc[3] > 0:
            return acc[2] / acc[3], "twap"
        deal = self.s.ipos.get(sym)
        und = deal.meta.get("underlying") if deal else None
        return float(self.s.ref_prices.get(und, 0.0) or 0.0), "mark"

    def on_priced(self, deal: Any) -> None:
        """The bookbuild priced: fix the conversion price, register the spec
        (unlisted until list_tick, so allocations are valued as bonds) and
        pay the proceeds to the house issuer."""
        s = self.s
        st = self.state
        meta = deal.meta
        und = meta["underlying"]
        ref, how = self.window_reference(deal.symbol)
        if ref <= 0:
            ref = self._spot(und) or 100.0
            how = "fundamental"
        conv = ref * (1.0 + float(meta["premium_pct"]))
        ratio = hy.FACE / conv
        today = s.day_index()
        call = meta.get("call") or None
        put = meta.get("put") or None
        spec = hy.convertible_spec(
            deal.symbol, underlying=und, issuer=meta.get("issuer") or und,
            coupon=float(meta["coupon"]), conversion_ratio=round(ratio, 8),
            maturity_day=today + int(meta["maturity_days"]), issue_day=today,
            call_start_day=None if not call else today + int(call["start_day"]),
            call_price=None if not call else float(call["price"]),
            put_day=None if not put else today + int(put["day"]),
            put_price=None if not put else float(put["price"]),
            frequency=int(meta.get("frequency", 2)), name=deal.name)
        reg = s.registry
        if spec.symbol not in reg.securities:
            reg.register_instrument(spec, make_cb_price_fn(spec.symbol),
                                    base_price=float(deal.offer_price or deal.range_lo),
                                    color=hy.color(spec.symbol),
                                    tick_order=hy.TICK_ORDER, listed=False)
        s.specs.refresh(spec.symbol)
        self._tag_issuer(spec)
        s.ref_prices[spec.symbol] = float(deal.offer_price or deal.range_lo)
        placed = sum(deal.allocations.values())
        proceeds = placed * float(deal.offer_price or 0.0) * deal.unit_value
        acct = ISSUER_ACCOUNT.format(und=und)
        self.issuer_cash[acct] = self.issuer_cash.get(acct, 0.0) + proceeds
        deal.meta.update({"conversion_price": round(conv, 6),
                          "conversion_ratio": round(ratio, 8),
                          "reference": round(ref, 6), "reference_kind": how})
        st.issuance[deal.symbol] = {
            "underlying": und, "reference": ref, "reference_kind": how,
            "conversion_price": conv, "conversion_ratio": ratio,
            "premium_pct": float(meta["premium_pct"]), "offer": deal.offer_price,
            "range": [deal.range_lo, deal.range_hi], "placed": placed,
            "proceeds": proceeds, "allocations": dict(deal.allocations),
            "priced_tick": int(s.tick - s.session_open_tick),
            "window": [deal.open_tick, deal.close_tick], "listed": False,
            "spec": spec.to_dict()}
        try:
            self.price_now([spec.symbol])
        except Exception:
            logger.exception("HYBRIDS  first pricing of %s failed", spec.symbol)
        logger.info("CB PRICED  %s at %.3f — conversion price %.2f (%s %.2f × %.2f)",
                    deal.symbol, deal.offer_price or 0.0, conv, how, ref,
                    1 + float(meta["premium_pct"]))

    def list_convertible(self, deal: Any, offer: float) -> None:
        """List tick: the book opens at the offer."""
        s = self.s
        reg = s.registry
        spec = reg.spec_for(deal.symbol)
        if not hy.is_convertible(spec):
            rec = self.state.issuance.get(deal.symbol) or {}
            if not rec.get("spec"):
                logger.warning("CB LIST %s: never priced — not listed", deal.symbol)
                return
            from plugins.instruments.spec import InstrumentSpec
            spec = InstrumentSpec.from_dict(dict(rec["spec"]))
            reg.register_instrument(spec, make_cb_price_fn(spec.symbol),
                                    base_price=offer, color=hy.color(spec.symbol),
                                    tick_order=hy.TICK_ORDER)
        else:
            reg.securities[deal.symbol]["listed"] = True
        self._list_cb(spec, market_price=offer, register=False)
        rec = self.state.issuance.setdefault(deal.symbol, {})
        rec["listed"] = True

    # ------------------------------------------------------------------
    # Greeks, CS01, snapshots
    # ------------------------------------------------------------------

    def greeks_rows(self, portfolio: Any, specs: Any = None) -> dict[str, dict[str, float]]:
        """Per underlying: the convertibles' delta (shares), gamma and vega
        ($/vol pt) in `portfolio` (PortfolioUpdate.greeks, §25.6)."""
        out: dict[str, dict[str, float]] = {}
        marks = self.s.market_state.marks
        for sym, qty in portfolio.positions.items():
            if not qty:
                continue
            spec = (specs or self.s.specs)[sym]
            if not hy.is_convertible(spec):
                continue
            m = marks.get(sym) or {}
            g = out.setdefault(spec.underlying, {"delta": 0.0, "gamma": 0.0,
                                                 "vega": 0.0, "theta": 0.0})
            g["delta"] += qty * float(m.get("delta_shares", 0.0))
            g["gamma"] += qty * float(m.get("gamma", 0.0))
            g["vega"] += qty * float(m.get("vega", 0.0))
        return out

    def instrument_mark(self, spec: Any, mid: float, mark: float) -> dict[str, float]:
        """BookSnapshot.instrument_mark for a hybrid (rounded) with the book's
        basis to the model."""
        cached = self.s.market_state.marks.get(spec.symbol)
        if not cached:
            return {}
        out = {k: round(float(v), 8) for k, v in cached.items()
               if isinstance(v, (int, float))}
        model = cached.get("clean", cached.get("mark", mid))
        out["basis"] = round(float(mid) - float(model), 6)
        out["venue_mark"] = round(float(mark), 6)
        return out

    def scan_values(self, sym: str, S: float, sigma: float,
                    points: list[tuple[float, float]]) -> list[float] | None:
        """Per-bond dirty value at S and at each (ΔS, Δσ) scan point, repriced
        on the lattice (span_lite offset, §25.6). Cached per margin bucket."""
        s = self.s
        spec = s.specs[sym]
        bucket = int(s.tick) // max(1, int(config.MARGIN_RECOMPUTE_TICKS))
        key = (sym, bucket, round(S, 6), round(sigma, 6), tuple(points))
        cache = getattr(self, "_scan_cache", None)
        if cache is None:
            cache = self._scan_cache = {}
        if key in cache:
            return cache[key]
        got = self.inputs(spec, S=S)
        if got is None:
            return None
        terms, _ = got
        cols = [terms] + [terms.bumped(S=max(1e-6, S + ds), sigma=max(0.01, terms.sigma + dv))
                          for ds, dv in points]
        try:
            vals = hy.Lattice(cols, max(2, int(config.CB_TREE_STEPS)), clamp_p=True).run()
            out = [float(v) * spec.multiplier for v in vals.result()["value"]]
        except ValueError:
            return None
        if len(cache) > 64:
            cache.clear()
        cache[key] = out
        return out

    def summary(self) -> dict[str, Any]:
        """SDK / dashboard: every hybrid's mark and the lifecycle log."""
        marks = self.s.market_state.marks
        return {"convertibles": {s: dict(marks.get(s) or {}) for s in self.convertibles()},
                "preferreds": {s: dict(marks.get(s) or {}) for s in self.preferreds()},
                "notices": dict(self.state.notices), "issuance": dict(self.state.issuance),
                "issuer_cash": dict(self.issuer_cash)}


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------

async def on_day(server: Any, day: int) -> None:
    """SettlementEngine day hook (no-op without a hybrid week)."""
    engine = getattr(server, "hybrids", None)
    if engine is not None:
        await engine.on_day(day)
