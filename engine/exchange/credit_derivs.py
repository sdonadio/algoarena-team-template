"""
exchange/credit_derivs.py — the venue side of credit derivatives (M21).

One CreditDerivsEngine per ExchangeServer (``server.credit_derivs``). It owns:

* listing the week's single-name CDS, the CDX_ARENA index series and (in an
  ``emerging`` world week) the sovereign CDS, after registering the issuers
  on M10's CreditState and tagging each issuer's bonds with
  ``params["issuer"]`` (``configure``, called from exchange/rates.py's
  ``on_scenario`` once the curve and the bonds are in place);
* the premium on M10's day clock (``on_day``: COUPON kind "CDS" — the
  protection buyer pays the seller ``C/1e4 × α × N × factor`` per contract),
  the basis half-life decay and the index's ``roll_days`` auto-roll;
* the events: ``spread_widening`` ramps (§21.7), ``cds_roll`` (§21.4), the
  M10 ``default`` turned into an issuer credit event (§21.6: CREDIT_EVENT,
  single-name books halted, the index factor cut, the auction
  ``CDS_AUCTION_DELAY_TICKS`` later and CDS_SETTLEMENT), M16's devaluation
  widening the linked sovereign;
* the pre-trade checks (CDS_AUCTION, CS01_LIMIT, cds_lite margin).

State shared by every venue on one registry lives on the MarketState
(``market_state.credit_derivs``, plugins/instruments/credit_integration.py):
an auction's final price is struck ONCE and every venue pays its own holders
from it. What each venue has paid is local.

Inert unless a scenario enables ``credit_derivs_enabled`` (which requires
``rates_enabled``): with no credit week every hook returns at once, no symbol
is listed and no message is sent — the golden run is byte-identical.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import types
from typing import Any

import exchange.config as config
import plugins.instruments.cds as cds
import plugins.instruments.credit_integration as ci
from plugins.curves.credit import DEFAULT_ISSUERS, RATINGS, CreditState, Issuer
from shared.messages import ErrorMsg, SessionEvent

logger = logging.getLogger("exchange.server")

FLAG = ci.GATE


class CreditDerivsEngine:
    """CDS, the index and their events on one venue (see the module docstring)."""

    def __init__(self, server: Any) -> None:
        self.s = server
        # symbol → the last premium date THIS venue has paid.
        self.coupon_paid: dict[str, int] = {}
        # (issuer, symbol) settlements THIS venue has paid.
        self.settled: set[tuple[str, str]] = set()
        # The CDS_SETTLEMENT payments per issuer (readiness / dashboard).
        self.payments: dict[str, dict[str, float]] = {}

    # ------------------------------------------------------------------
    # Venue-local persistence (season file key "credit_derivs_venue")
    # ------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """What THIS venue has paid: the settlements (issuer, symbol) and the
        last premium date per contract. {} while nothing was paid, so a
        season without credit weeks writes no key. The shared state (final
        price, pending index legs) lives in market_state.credit_derivs; this
        is the per-venue half that makes a restart pay exactly once."""
        if not (self.settled or self.coupon_paid):
            return {}
        return {"settled": sorted([i, s] for i, s in self.settled),
                "coupon_paid": dict(self.coupon_paid),
                "payments": {k: dict(v) for k, v in self.payments.items()}}

    def restore(self, raw: Any, merge: bool = False) -> None:
        """Inverse of to_dict (a merge-load keeps the union / the later day)."""
        if not isinstance(raw, dict):
            return
        try:
            settled = {(str(i), str(s)) for i, s in raw.get("settled") or []}
            coupons = {str(k): int(v) for k, v in (raw.get("coupon_paid") or {}).items()}
            payments = {str(k): {str(t): float(a) for t, a in (v or {}).items()}
                        for k, v in (raw.get("payments") or {}).items()}
        except (TypeError, ValueError):
            logger.warning("Season file: unreadable credit_derivs_venue — ignored")
            return
        if not merge:
            self.settled, self.coupon_paid, self.payments = set(), {}, {}
        self.settled |= settled
        for sym, day in coupons.items():
            self.coupon_paid[sym] = max(day, self.coupon_paid.get(sym, -1))
        for iid, rows in payments.items():
            self.payments.setdefault(iid, rows)

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    @property
    def state(self) -> ci.CreditDerivsState:
        return ci.state_of(self.s.market_state)

    @property
    def active(self) -> bool:
        """True while the week has credit_derivs_enabled and state exists."""
        return (bool(self.s.scenario.flag(FLAG))
                and getattr(self.s.market_state, "credit_derivs", None) is not None)

    @property
    def credit(self) -> CreditState:
        ms = self.s.market_state
        if ms.credit is None:
            ms.credit = CreditState()
        return ms.credit

    def contracts(self) -> list[str]:
        """Listed CDS and index symbols on this venue, book order."""
        return [s for s in self.s.books if ci.handles(self.s.specs[s])]

    def single_names(self, issuer: str | None = None) -> list[str]:
        """Listed single-name CDS (of one issuer)."""
        out = []
        for sym in self.s.books:
            spec = self.s.specs[sym]
            if ci.is_cds(spec) and (issuer is None or spec.params.get("issuer") == issuer):
                out.append(sym)
        return out

    def indices(self) -> list[str]:
        """Listed index series on this venue."""
        return [s for s in self.s.books if ci.is_index(self.s.specs[s])]

    # ------------------------------------------------------------------
    # Listing (§21.1, §21.3, §21.4)
    # ------------------------------------------------------------------

    def configure(self, scen: Any) -> list[str]:
        """Register the issuers, tag their bonds and list the week's CDS.
        Idempotent per symbol. Returns the newly listed symbols (bonds the
        issuers needed included)."""
        if not scen.flag(FLAG) or not scen.flag("rates_enabled"):
            return []
        s = self.s
        ms = s.market_state
        if not ms.active:
            import exchange.rates as rates
            rates.activate(s, scen)
        cfg = ci.validate_block(getattr(scen, "credit_derivs", None) or None,
                                f"week {scen.week}")
        st = self.state
        st.cfg = cfg
        today = s.day_index()
        names = list(dict.fromkeys(list(cfg["names"]) + list(cfg["index"]["constituents"])))
        listed = self._ensure_bonds(names)
        credit = self.credit
        for iid in names:
            bond = DEFAULT_ISSUERS[iid]
            iss = credit.add_issuer(Issuer(iid, bond, recovery=float(cfg["recovery"])))
            self._tag_bond(iss, bond)
        period = int(cfg["premium_period_days"])
        first_rel = int(cfg["first_coupon_day"] or period)
        first, mat = today + first_rel, today + cds.TENOR_DAYS
        for iid in cfg["names"]:
            sym = self._list_single(iid, today, first, mat, period)
            if sym:
                listed.append(sym)
        root = ci.INDEX_ROOT
        series = int(st.series.get(root, 1))
        st.series[root] = series
        sym = self._list_index(series, cfg["index"]["constituents"], today, first, mat,
                               period, cfg)
        if sym:
            listed.append(sym)
        for old in list(st.index):                # earlier series still trading
            if old not in s.books and ci.index_symbol(series) != old:
                spec = s.registry.spec_for(old)
                if ci.is_index(spec) and old in s.registry.securities:
                    listed.append(self._list(spec, register=False))
        listed += self._list_sovereigns(scen, cfg, today, first, mat, period)
        out = [x for x in listed if x]
        if out:
            logger.info("CREDIT LISTED  %s (day %d)", ", ".join(out), today)
        return out

    def _ensure_bonds(self, names: list[str]) -> list[str]:
        """List the issuers' rating bonds a credit week needs and the
        scenario did not list itself (M10's standard corporates)."""
        missing = [DEFAULT_ISSUERS[i] for i in names if DEFAULT_ISSUERS[i] not in self.s.books]
        if not missing:
            return []
        import exchange.rates as rates
        return rates.list_instruments(self.s, types.SimpleNamespace(
            instruments=[{"bonds": "corporates", "symbols": missing}]))

    def _tag_bond(self, iss: Issuer, bond: str) -> None:
        """The bond spec gains params["issuer"] (§21.1), once per registry."""
        s, reg = self.s, self.s.registry
        if bond not in iss.symbols:
            iss.symbols.insert(0, bond)
        spec = reg.spec_for(bond)
        if spec is None or spec.params.get("issuer") == iss.id:
            return
        reg.replace_spec(dataclasses.replace(spec, params=dict(spec.params, issuer=iss.id)))
        s.specs.refresh(bond)
        rec = s.listed_instruments.get(bond)
        if rec is not None:
            rec["spec"] = s.specs[bond].to_dict()

    def _multiplier(self, spec: Any) -> float:
        """CS01 per contract at listing (the generic views' $/bp)."""
        try:
            mark = ci.analytics(spec, self.s.market_state)
        except ValueError:
            mark = None
        return round(float((mark or {}).get("cs01") or 42.0), 2)

    def _list(self, spec: Any, register: bool = True) -> str:
        s = self.s
        sym = spec.symbol
        base = None
        if register:
            base = ci.model_price(spec, s.market_state)
        else:
            base = s.registry.prices.get(sym)
        s._list_instrument(spec, ci.make_price_fn(sym), base or 100.0, ci.color(sym),
                           tick_order=ci.TICK_ORDER, register=register)
        s._record_listing(s.specs[sym], base or 100.0, ci.color(sym), "scenario")
        return sym

    def _list_single(self, iid: str, today: int, first: int, mat: int,
                     period: int) -> str | None:
        s, reg = self.s, self.s.registry
        sym = ci.single_name_symbol(iid)
        iss = self.credit.issuers[iid]
        if sym not in iss.symbols:
            iss.symbols.append(sym)
        if sym in s.books:
            return None
        if iss.defaulted:
            return None
        rating = self.credit.issuer_rating(iid) or "BBB"
        coupon = cds.standard_coupon_bp(rating)
        tick = ci.IG_TICK if coupon == cds.IG_COUPON_BP else ci.HY_TICK
        kw = dict(coupon_bp=coupon, recovery=iss.recovery, start_day=today,
                  maturity_day=mat, first_coupon_day=first, period_days=period,
                  tick_size=tick)
        spec = ci.cds_spec(sym, iid, **kw)
        existing = reg.spec_for(sym)
        if ci.same_terms(existing, spec) and sym in reg.securities:
            return self._list(existing, register=False)     # another venue's
        spec = ci.cds_spec(sym, iid, multiplier=self._multiplier(spec), **kw)
        return self._list(spec)

    def _list_index(self, series: int, constituents: list[str], today: int, first: int,
                    mat: int, period: int, cfg: dict) -> str | None:
        s, reg = self.s, self.s.registry
        sym = ci.index_symbol(series)
        if sym in s.books:
            return None
        live = [c for c in constituents if not self.credit.issuers[c].defaulted]
        if not live:
            return None
        kw = dict(coupon_bp=float(cfg["index"]["coupon_bp"]),
                  recovery=float(cfg["recovery"]), start_day=today, maturity_day=mat,
                  first_coupon_day=first, period_days=period)
        spec = ci.index_spec(series, live, **kw)
        existing = reg.spec_for(sym)
        if (ci.is_index(existing) and sym in reg.securities
                and (ci.same_terms(existing, spec) or sym in self.state.index)):
            ci.index_record(existing, s.market_state)
            return self._list(existing, register=False)     # another venue's
        self.state.index.pop(sym, None)
        spec = ci.index_spec(series, live, multiplier=self._multiplier(spec), **kw)
        self.state.index.pop(sym, None)
        ci.index_record(spec, s.market_state)
        return self._list(spec)

    def _list_sovereigns(self, scen: Any, cfg: dict, today: int, first: int,
                         mat: int, period: int) -> list[str]:
        """CDS_BRAZIL_5Y — only in a world week on the "emerging" preset."""
        preset = getattr(scen, "world_preset", None)
        if not (scen.flag("world_enabled") and preset is not None
                and getattr(preset, "name", "") == "emerging"):
            return []
        out = []
        sovs = cfg["sovereigns"] or {k: dict(v) for k, v in ci.SOVEREIGNS.items()}
        for name, body in sovs.items():
            iss = self.credit.add_issuer(Issuer(
                name, "", recovery=float(body["recovery"]), sovereign=True,
                spread_bp=float(body["spread_bp"])))
            sym = ci.single_name_symbol(name)
            if sym not in iss.symbols:
                iss.symbols.append(sym)
            if sym in self.s.books:
                continue
            kw = dict(coupon_bp=cds.IG_COUPON_BP, recovery=iss.recovery,
                      start_day=today, maturity_day=mat, first_coupon_day=first,
                      period_days=period, tick_size=ci.SOVEREIGN_TICK, sovereign=True)
            spec = ci.cds_spec(sym, name, **kw)
            existing = self.s.registry.spec_for(sym)
            if ci.same_terms(existing, spec) and sym in self.s.registry.securities:
                out.append(self._list(existing, register=False))
                continue
            spec = ci.cds_spec(sym, name, multiplier=self._multiplier(spec), **kw)
            out.append(self._list(spec))
        return out

    # ------------------------------------------------------------------
    # The tick
    # ------------------------------------------------------------------

    def before_prices(self) -> None:
        """Step every spread_widening ramp one tick (once per tick across
        the venues of a market), before the pricers run."""
        if not self.active:
            return
        st = self.state
        tick = int(self.s.tick)
        if st.last_ramp_tick == tick or not st.ramps:
            st.last_ramp_tick = tick
            return
        st.last_ramp_tick = tick
        for ramp in list(st.ramps):
            self._apply(ramp, float(ramp["bp_per_tick"]))
            ramp["ticks_left"] = int(ramp["ticks_left"]) - 1
            if ramp["ticks_left"] <= 0:
                st.ramps.remove(ramp)

    def _apply(self, ramp: dict, bp: float) -> None:
        credit = self.credit
        targets = (list(credit.issuers) if ramp["issuer"] == "ALL" else [ramp["issuer"]])
        for iid in targets:
            iss = credit.issuers.get(iid)
            if iss is None or iss.defaulted:
                continue
            if ramp["target"] == "both":
                iss.spread_addon_bp += bp
            elif ramp["target"] == "bond":
                if not iss.sovereign:
                    iss.bond_addon_bp += bp
            else:
                iss.cds_basis_bp += bp

    async def on_tick(self) -> None:
        """Run every settlement auction that falls due this tick."""
        if not self.active:
            return
        for iid, auc in list(self.state.auctions.items()):
            if int(self.s.tick) >= int(auc["auction_tick"]):
                await self._settle(iid, auc)

    async def on_day(self, day: int) -> None:
        """Coupons on premium dates; basis decay; the index auto-roll."""
        if not self.active:
            return
        st = self.state
        if st.decayed_day is None or day > int(st.decayed_day):
            if st.decayed_day is not None:
                hl = float(st.cfg.get("basis_halflife_days") or 3.0)
                n = day - int(st.decayed_day)
                self.credit.decay_basis(math.exp(-math.log(2.0) / hl * n))
            st.decayed_day = day
        for sym in self.contracts():
            await self._coupon(sym, day)
            spec = self.s.specs[sym]
            if day >= int(spec.params["maturity_day"]):
                await self.s.settlement.expire(sym, spec)
        roll_days = (st.cfg.get("index") or {}).get("roll_days")
        if roll_days:
            on_run = ci.index_symbol(int(st.series.get(ci.INDEX_ROOT, 1)))
            spec = self.s.registry.spec_for(on_run)
            if ci.is_index(spec) and day - int(spec.params["start_day"]) >= int(roll_days):
                await self.roll(ci.INDEX_ROOT, key=("cds_autoroll", on_run, day))

    async def _coupon(self, sym: str, day: int) -> None:
        """§21.5: on a premium date the buyer pays C/1e4 × α × N × factor
        per contract to the seller (a defaulted name pays no premium)."""
        s = self.s
        spec = s.specs[sym]
        start, mat, first, period, coupon, _, notional = ci._p(spec)
        if not cds.is_coupon_day(day, mat, first, period):
            return
        if self.coupon_paid.get(sym, -1) >= day:
            return
        self.coupon_paid[sym] = day
        factor = 1.0
        if ci.is_cds(spec):
            iss = self.credit.issuers.get(str(spec.params["issuer"]))
            if iss is not None and iss.defaulted:
                return
        else:
            factor = float(ci.index_record(spec, s.market_state)["factor"])
        alpha = cds.accrual_fraction(day, start, mat, first, period)
        per = coupon / 1e4 * alpha * notional * factor
        paid: dict[str, float] = {}
        for p in s.portfolios.values():
            qty = p.positions.get(sym, 0)
            if not qty or p.role == "observer":
                continue
            amount = -qty * per                   # the buyer (qty > 0) pays
            p._credit(spec.currency, amount)
            paid[p.team_id] = round(amount, 4)
        logger.info("CDS COUPON  %s day %d  $%.2f/contract  %d holder(s)", sym, day,
                    per, len(paid))
        await self._send_portfolios(paid)
        await s._broadcast(SessionEvent(
            event="COUPON",
            message=(f"{sym} premium: ${per:,.2f} per contract — protection "
                     f"buyers pay, sellers receive"),
            data={"symbol": sym, "kind": "CDS", "day": day,
                  "per_contract": round(per, 6), "alpha": round(alpha, 8),
                  "factor": factor, "paid": paid, "tick": s.tick}))

    async def _send_portfolios(self, team_ids: Any) -> None:
        s = self.s
        for team_id in team_ids:
            ws = s.clients.get(team_id)
            if ws:
                await s._send(ws, s.portfolios[team_id].to_message(s.ref_prices, s.specs))

    # ------------------------------------------------------------------
    # Events (§21.4, §21.7, §21.11)
    # ------------------------------------------------------------------

    async def fire_event(self, event: Any) -> None:
        """Fire one credit-derivatives calendar event; never raises."""
        from exchange import calendar as cal
        try:
            if event.kind == cal.SPREAD_WIDENING:
                await self._spread_widening(event)
            elif event.kind == cal.CDS_ROLL:
                root = str(event.extra.get("index") or ci.INDEX_ROOT)
                import exchange.rates as rates
                await self.roll(root, key=("cds_roll",) + rates.event_key(self.s, event))
        except Exception:
            logger.exception("CALENDAR %s failed — skipped", event.kind)

    def _issuer_of_event(self, event: Any) -> str | None:
        target = event.extra.get("issuer") or event.symbol
        if not target:
            return None
        target = str(target)
        if target.upper() == "ALL":
            return "ALL"
        if target in self.credit.issuers:
            return target
        iss = self.credit.issuer_for_symbol(target)
        return iss.id if iss is not None else None

    async def _spread_widening(self, event: Any) -> None:
        """§21.7: ramp `bp` onto the target — "both" the issuer's spread
        (bond and CDS, basis unchanged), "bond" the bond-only add-on
        (negative basis), "cds" the CDS basis (positive basis)."""
        import exchange.rates as rates
        if not self.active:
            return
        iid = self._issuer_of_event(event)
        if iid is None:
            logger.warning("CALENDAR spread_widening: no issuer for %r",
                           event.extra.get("issuer") or event.symbol)
            return
        bp = float(event.extra.get("bp", 0.0))
        target = str(event.extra.get("target") or "both")
        ramp_ticks = max(0, int(event.extra.get("ramp_ticks", 20)))
        if self.s.market_state.once(("spread_widening",) + rates.event_key(self.s, event)):
            ramp = {"issuer": iid, "target": target, "ticks_left": max(1, ramp_ticks),
                    "bp_per_tick": bp / max(1, ramp_ticks), "bp": bp,
                    "tick": int(self.s.tick)}
            if ramp_ticks <= 0:
                self._apply(ramp, bp)
            else:
                self.state.ramps.append(ramp)
        what = {"both": "bond and CDS together (basis unchanged)",
                "bond": "the bond only (the basis turns negative)",
                "cds": "the CDS only (the basis turns positive)"}.get(target, target)
        await self._announce(event, f"Spread widening: {iid} {bp:+.0f} bp on {what} "
                                    f"over {ramp_ticks} ticks",
                             issuer=iid, bp=bp, target=target, ramp_ticks=ramp_ticks)

    async def _announce(self, event: Any, message: str, **data: Any) -> None:
        await self.s._broadcast(SessionEvent(
            event="CALENDAR_EVENT", message=message,
            data={"kind": event.kind, "symbol": event.symbol, "tick": self.s.tick,
                  **data}))

    def eligible(self, constituents: list[str], min_rating: str) -> list[str]:
        """Non-defaulted names rated at or above `min_rating` (§21.4)."""
        floor = RATINGS.index(min_rating)
        out = []
        for c in constituents:
            iss = self.credit.issuers.get(c)
            if iss is None or iss.defaulted:
                continue
            r = self.credit.issuer_rating(c)
            if r in RATINGS and RATINGS.index(r) <= floor:
                out.append(c)
        return out

    async def roll(self, root: str = ci.INDEX_ROOT, key: Any = None) -> str | None:
        """§21.4: list series k+1 (maturity + roll_extend_days, constituents
        = the eligible names), keep series k listed off-the-run, rename
        nothing. ROLL SessionEvent {index, old, new, constituents}."""
        s, st = self.s, self.state
        if not self.active:
            return None
        cfg = st.cfg
        ms = s.market_state
        old_series = int(st.series.get(root, 1))
        old = ci.index_symbol(old_series, root)
        old_spec = s.registry.spec_for(old)
        if not ci.is_index(old_spec):
            logger.warning("CDS ROLL: no %s series to roll", root)
            return None
        if key is None or ms.once(key):
            idx = cfg["index"]
            cons = self.eligible(list(idx["constituents"]), str(idx["min_rating"]))
            if not cons:
                logger.warning("CDS ROLL: no eligible constituent — not rolled")
                return None
            today = s.day_index()
            start, mat, first, period, coupon, recovery, _ = ci._p(old_spec)
            nxt = cds.remaining_dates(today, mat, first, period)
            new_first = nxt[0] if nxt else today + period
            new_mat = mat + int(idx["roll_extend_days"])
            kw = dict(coupon_bp=coupon, recovery=recovery, start_day=today,
                      maturity_day=new_mat, first_coupon_day=new_first,
                      period_days=period, root=root)
            spec = ci.index_spec(old_series + 1, cons, **kw)
            st.index.pop(spec.symbol, None)
            spec = ci.index_spec(old_series + 1, cons, multiplier=self._multiplier(spec), **kw)
            st.index.pop(spec.symbol, None)
            ci.index_record(spec, ms)
            st.series[root] = old_series + 1
            ci.index_record(old_spec, ms)["on_the_run"] = False
            st.rolls.append({"tick": int(s.tick), "index": root, "old": old,
                             "new": spec.symbol, "constituents": cons})
            new = self._list(spec)
        else:
            new = ci.index_symbol(int(st.series.get(root, old_series)), root)
            if new not in s.books:
                spec = s.registry.spec_for(new)
                if ci.is_index(spec):
                    self._list(spec, register=False)
            old = next((r["old"] for r in st.rolls if r["new"] == new), old)
        rec = next((r for r in st.rolls if r["new"] == new), {})
        cons = rec.get("constituents", [])
        logger.info("CDS ROLL  %s → %s  (%s)", old, new, ", ".join(cons))
        await s._announce_listing([new], "cds_roll")
        await s._broadcast(SessionEvent(
            event="ROLL",
            message=(f"{root} rolled: {new} is on the run ({len(cons)} names: "
                     f"{', '.join(cons)}); {old} stays listed off-the-run — "
                     f"positions are NOT renamed, rolling is a trade"),
            data={"index": root, "old": old, "new": new, "constituents": cons,
                  "kind": "CDS", "tick": s.tick}))
        return new

    # -- credit events (§21.6) ------------------------------------------

    async def on_bond_default(self, symbol: str, recovery: float, event: Any = None) -> None:
        """An M10 `default {symbol}` hit a bond of an issuer: default the
        ISSUER — every bond and CDS naming it, the index legs — the same
        tick, halt its single-name books and schedule the auction."""
        if not self.active:
            return
        s, st, credit = self.s, self.state, self.credit
        iss = credit.issuer_for_symbol(symbol)
        if iss is None:
            return
        import exchange.rates as rates
        ms = s.market_state
        recovery = min(1.0, max(0.0, float(recovery)))
        first = iss.id not in st.auctions
        if first:
            syms = credit.default_issuer(iss.id, recovery)
            rec = float(iss.realised_recovery)
            day = s.day_index()
            delay = max(0, int(config.CDS_AUCTION_DELAY_TICKS))
            ai = {}
            for sym in syms:
                spec = s.registry.spec_for(sym)
                if ci.is_cds(spec):
                    ai[sym] = ci.contract_accrued(spec, day)
            st.auctions[iss.id] = {
                "issuer": iss.id, "event_tick": int(s.tick),
                "auction_tick": int(s.tick) + delay, "recovery": rec,
                "mode": str(st.cfg.get("auction", "fixed")), "bond": iss.rating_symbol,
                "window": [], "final_price": None, "ai": ai,
                "session_tick": int(s.tick) - int(s.session_open_tick)}
            for isym, irec in st.index.items():
                if iss.id not in irec["live"]:
                    continue
                spec = s.registry.spec_for(isym)
                w = float(irec["weights"].get(iss.id, 0.0))
                irec["live"].remove(iss.id)
                irec["pending"][iss.id] = {
                    "weight": w, "recovery": rec, "final_price": None,
                    "ai": ci.contract_accrued(spec, day) if spec is not None else 0.0,
                    "event_tick": int(s.tick)}
                irec["factor"] = max(0.0, float(irec["factor"]) - w)
            # Every other bond of the issuer defaults the same tick.
            for sym in syms:
                if sym == symbol or sym in ms.defaults:
                    continue
                spec = s.registry.spec_for(sym)
                if spec is not None and spec.asset_class == "bond":
                    await rates.default_issuer(s, sym, rec)
        auc = st.auctions[iss.id]
        # Jump-to-default is in the marks THIS tick (the pricers ran before
        # the calendar fired the event).
        for sym in self.single_names(iss.id) + self.indices():
            try:
                mark = ci.analytics(s.specs[sym], ms)
            except ValueError:
                mark = None
            if mark is not None:
                ms.marks[sym] = mark
                eng = s.price_engines.get(sym)
                if not mark.get("defaulted") and eng is not None:
                    eng.update_fair_value(mark["par_spread_bp"])
                    s.ref_prices[sym] = eng.market_price
        # This venue: halt the issuer's single-name books (resting cancelled).
        for sym in self.single_names(iss.id):
            for team_id in list(s.portfolios):
                await s._cancel_resting_orders(team_id, "credit_event", symbol=sym)
        open_t = int(s.session_open_tick)
        logger.warning("CREDIT EVENT  %s — recovery %.2f, auction t%d (%s)", iss.id,
                       auc["recovery"], int(auc["auction_tick"]) - open_t, auc["mode"])
        await s._broadcast(SessionEvent(
            event="CREDIT_EVENT",
            message=(f"CREDIT EVENT: {iss.id} — its CDS books halt; the settlement "
                     f"auction runs at t{int(auc['auction_tick']) - open_t} "
                     f"(indicative recovery {auc['recovery'] * 100:.0f})"),
            data={"issuer": iss.id, "recovery_indicative": auc["recovery"],
                  "auction_tick": int(auc["auction_tick"]) - open_t,
                  "mode": auc["mode"], "bond": auc["bond"],
                  "symbols": self.single_names(iss.id),
                  "indices": [k for k, r in st.index.items() if iss.id in r["pending"]],
                  "tick": s.tick}))
        for sym in self.single_names(iss.id):
            await s._broadcast(s._make_snapshot(sym, s.books[sym]))

    def final_price(self, auc: dict) -> float:
        """§21.6 step 3: `fixed` = recovery × 100; `bond_vwap` = the
        defaulted bond's VWAP over the window, clamped to recovery × 100 ±
        AUCTION_CAP_PTS (the recovery if nothing traded)."""
        base = 100.0 * float(auc["recovery"])
        if auc.get("mode") != "bond_vwap":
            return base
        window = auc.get("window") or []
        qty = sum(float(q) for _, q in window)
        if qty <= 0:
            return base
        vwap = sum(float(p) * float(q) for p, q in window) / qty
        cap = float(config.AUCTION_CAP_PTS)
        return min(base + cap, max(base - cap, vwap))

    async def _settle(self, iid: str, auc: dict) -> None:
        """Auction tick: strike FP once (shared), pay this venue's holders,
        close the single-name positions and remove their books."""
        s, st = self.s, self.state
        if auc.get("final_price") is None:
            auc["final_price"] = self.final_price(auc)
        fp = float(auc["final_price"])
        lgd = 1.0 - fp / 100.0
        paid: dict[str, float] = {}
        index_paid: dict[str, dict[str, float]] = {}
        for sym in self.single_names(iid):
            if (iid, sym) in self.settled:
                continue
            self.settled.add((iid, sym))
            spec = s.specs[sym]
            n = ci.notional_of(spec)
            ai = float((auc.get("ai") or {}).get(sym, 0.0))
            for p in s.portfolios.values():
                qty = p.positions.get(sym, 0)
                if not qty:
                    continue
                amount = qty * n * (lgd - ai)
                p._credit(spec.currency, amount)
                entry = ci.value_per_unit(spec, p.avg_cost.get(sym, 0.0)) * qty * n
                p.realized_pnl += amount - entry
                paid[p.team_id] = round(paid.get(p.team_id, 0.0) + amount, 4)
                p.positions[sym] = 0
                p.avg_cost.pop(sym, None)
            await s.settlement.expire(sym, spec)
        for isym, irec in st.index.items():
            pend = irec["pending"].get(iid)
            if pend is None or (iid, isym) in self.settled:
                continue
            self.settled.add((iid, isym))
            pend["final_price"] = fp
            if isym not in s.books:
                continue
            spec = s.specs[isym]
            n = ci.notional_of(spec)
            per = float(pend["weight"]) * (lgd - float(pend["ai"])) * n
            rows: dict[str, float] = {}
            for p in s.portfolios.values():
                qty = p.positions.get(isym, 0)
                if not qty:
                    continue
                amount = qty * per
                p._credit(spec.currency, amount)
                rows[p.team_id] = round(amount, 4)
                paid[p.team_id] = round(paid.get(p.team_id, 0.0) + amount, 4)
            irec.setdefault("settled", []).append(
                {"issuer": iid, "final_price": fp, "weight": pend["weight"],
                 "per_contract": round(per, 6), "tick": int(s.tick)})
            index_paid[isym] = rows
        if not paid and not index_paid and iid in self.payments:
            return
        self.payments[iid] = paid
        await self._send_portfolios(paid)
        logger.warning("CDS SETTLEMENT  %s  FP %.4f  %d payment(s)", iid, fp, len(paid))
        await s._broadcast(SessionEvent(
            event="CDS_SETTLEMENT",
            message=(f"{iid} auction: final price {fp:.2f} — protection buyers "
                     f"receive {lgd * 100:.2f}% of notional (less accrued)"),
            data={"issuer": iid, "final_price": round(fp, 6),
                  "recovery_indicative": auc["recovery"], "mode": auc.get("mode"),
                  "paid": paid, "index_paid": index_paid,
                  "accrued": {k: round(v, 10) for k, v in (auc.get("ai") or {}).items()},
                  "window_trades": len(auc.get("window") or []), "tick": s.tick}))

    def on_fill(self, trade: Any, spec: Any) -> None:
        """Record a defaulted bond's trades during its auction window (the
        `bond_vwap` price discovery)."""
        if not self.active or spec.asset_class != "bond":
            return
        for auc in self.state.auctions.values():
            if (auc.get("bond") == trade.symbol and auc.get("final_price") is None
                    and int(self.s.tick) <= int(auc["auction_tick"])):
                auc["window"].append([float(trade.price), int(trade.quantity)])

    async def on_devaluation(self, currency: str, pct: float, key: Any = None) -> None:
        """M16 devaluation: the linked sovereign CDS widens by
        sovereign_beta_bp_per_pct × 100 × pct bp (10 bp per 1%) — once per
        event across the venues of a market (`key`)."""
        if not self.active:
            return
        if key is not None and not self.s.market_state.once(key):
            return
        beta = float(self.state.cfg.get("sovereign_beta_bp_per_pct", 10.0))
        for name, body in ci.SOVEREIGNS.items():
            iss = self.credit.issuers.get(name)
            if iss is None or body.get("currency") != currency:
                continue
            widen = beta * 100.0 * float(pct)
            iss.cds_basis_bp += widen
            logger.info("SOVEREIGN CDS  %s +%.0f bp (%s devaluation %.0f%%)", name,
                        widen, currency, pct * 100)

    # ------------------------------------------------------------------
    # Pre-trade (§21.6 halt; §21.8 margin and CS01 in M21.8)
    # ------------------------------------------------------------------

    def pretrade_check(self, team_id: str, portfolio: Any, spec: Any, msg: Any) -> ErrorMsg | None:
        """CDS_AUCTION on a halted (defaulted) name, then the team CS01
        limit, then the cds_lite margin the order needs counting the bot's
        resting orders on the symbol (§21.8, §21.18)."""
        if ci.is_cds(spec):
            iss = self.credit.issuers.get(str(spec.params.get("issuer")))
            if iss is not None and iss.defaulted:
                auc = self.state.auctions.get(iss.id) or {}
                at = int(auc.get("auction_tick", self.s.tick)) - int(self.s.session_open_tick)
                return ErrorMsg(code="CDS_AUCTION", message=(
                    f"{msg.symbol} is halted: {iss.id} had a credit event — the "
                    f"settlement auction runs at t{at}"))
        err = self.cs01_limit_error(team_id, msg, spec)
        if err:
            return ErrorMsg(code="CS01_LIMIT", message=err)
        if spec.asset_class not in ci.CLASSES:
            return None          # an issuer bond (cs01_includes_bonds): limit only
        return self.margin_error(team_id, portfolio, spec, msg)

    def margin_error(self, team_id: str, portfolio: Any, spec: Any,
                     msg: Any) -> ErrorMsg | None:
        """INSUFFICIENT_MARGIN when the order (with the bot's resting orders
        on the same side) would need more cds_lite margin than its free cash."""
        import exchange.margin as margin
        s = self.s
        book = s.books.get(msg.symbol)
        side = "buy" if msg.side == "buy" else "sell"
        resting = book.open_quantity(team_id, side, lambda t: t) if book is not None else 0
        delta = (resting + msg.quantity) * (1 if side == "buy" else -1)
        now = margin.cds_requirement(portfolio.positions, s.specs)
        after = margin.cds_requirement(portfolio.positions, s.specs, {msg.symbol: delta})
        needed = after - now
        if needed <= 0:
            return None
        free = portfolio.free_cash(s.specs, s.ref_prices)
        if free >= needed:
            return None
        return ErrorMsg(code="INSUFFICIENT_MARGIN", message=(
            f"{msg.symbol} needs ${needed:,.2f} additional cds_lite margin "
            f"(CS01 scan + jump-to-default) counting your resting orders; you "
            f"have ${free:,.2f} free"))

    def _cs01_unit(self, spec: Any) -> float:
        """CS01 of one unit (+ bought protection); with cs01_includes_bonds an
        issuer bond counts with the sign of sold protection."""
        if spec.asset_class in ci.CLASSES:
            return ci.cs01_per_unit(spec, self.s.market_state)
        if spec.asset_class == "bond" and self.state.cfg.get("cs01_includes_bonds"):
            if self.credit.issuer_for_symbol(spec.symbol) is not None:
                import exchange.instruments as instruments
                return -instruments.dv01_per_unit(spec)
        return 0.0

    def team_cs01_range(self, team_key: str) -> tuple[float, float, float]:
        """(current, most-bought, most-sold) team CS01 in $/bp, counting
        resting orders (team scope, like the DV01 limit)."""
        s = self.s
        key_fn = lambda t: config.team_of(t) or t      # noqa: E731
        cur = up = down = 0.0
        for sym, book in s.books.items():
            d = self._cs01_unit(s.specs[sym])
            if not d:
                continue
            pos = sum(p.positions.get(sym, 0) for tid, p in s.portfolios.items()
                      if key_fn(tid) == team_key)
            buys = book.open_quantity(team_key, "buy", key_fn)
            sells = book.open_quantity(team_key, "sell", key_fn)
            adds, cuts = (buys, sells) if d > 0 else (sells, buys)
            cur += d * pos
            up += d * pos + abs(d) * adds
            down += d * pos - abs(d) * cuts
        return cur, up, down

    def cs01_limit_error(self, team_id: str, msg: Any, spec: Any) -> str | None:
        """The CS01_LIMIT reject text, or None: position_limits["cs01"] on the
        team's worst-case |CS01| counting resting orders. An order that
        reduces it always passes (a team must be able to get back inside)."""
        limit = self.s.scenario.position_limit_of("cs01")
        if not limit:
            return None
        d = self._cs01_unit(spec)
        if not d:
            return None
        team_key = config.team_of(team_id) or team_id
        _, up, down = self.team_cs01_range(team_key)
        signed = d * msg.quantity * (1 if msg.side == "buy" else -1)
        before, after = (up, up + signed) if signed > 0 else (down, down + signed)
        if abs(after) <= limit or abs(after) <= abs(before):
            return None
        return (f"Order would take your team's CS01 to ${after:+,.2f}/bp counting "
                f"resting orders (limit ±${limit:,.0f}/bp)")

    # ------------------------------------------------------------------
    # Snapshots / SDK
    # ------------------------------------------------------------------

    def instrument_mark(self, spec: Any, mid: float, mark: float) -> dict[str, float]:
        """BookSnapshot.instrument_mark for a CDS / index."""
        return ci.snapshot_mark(spec, self.s.market_state, mid, mark)


def on_scenario(server: Any, scen: Any) -> list[str]:
    """exchange/rates.py's on_scenario tail: list the credit week (no-op
    without credit_derivs_enabled)."""
    engine = getattr(server, "credit_derivs", None)
    if engine is None or not scen.flag(FLAG):
        return []
    try:
        return engine.configure(scen)
    except Exception:
        logger.exception("CREDIT  configure failed — no CDS listed")
        return []


async def on_day(server: Any, day: int) -> None:
    """SettlementEngine day hook (no-op without a credit week)."""
    engine = getattr(server, "credit_derivs", None)
    if engine is not None:
        await engine.on_day(day)
