"""
exchange/securitized_engine.py — the venue side of securitized products (M13).

One SecuritizedEngine per ExchangeServer (``server.securitized``). It owns:

* listing the week's MBS pools (``configure``) and, through the generalised
  new-issue path of exchange/ipo.py, the tranches of an ABS deal
  (``announce_new_issues`` → bookbuild → ``list_tranche``);
* the period cash flows on M10's day clock (``on_day``, a
  SettlementEngine day hook): every ``period_days`` days an MBS pool pays
  holders its pass-through (coupon interest + scheduled principal +
  prepayment, COUPON kind "MBS"), its factor falls (FACTOR_UPDATE, spec
  re-registered with the new ``pool_factor``) and the period is recorded in
  ``market_state.mbs_history[sym]``; a deal runs one waterfall period
  (defaults drawn from a seeded binomial, losses E → B → A, OC trigger,
  rating migration), pays each tranche's holders (COUPON kind "ABS"),
  updates the tranche factors and broadcasts the full allocation table
  (WATERFALL);
* the §13.4 events: ``rate_rally`` (a fed_decision fixed DOWN — M10's curve
  bump), ``servicer_report`` (next period, one period early, ±noise) and
  ``factor_shock`` (a pool's CPR × cpr_mult). ``credit_cycle`` stays M10's
  (exchange/rates.py): it widens spreads and multiplies
  ``market_state.default_multiplier``, which the waterfall reads.

The pricing itself runs in the registry's tick (plugins/instruments/
securitized.py:make_price_fn), so this engine does no per-tick work at all.

State shared by every venue on one registry lives on the MarketState
(``market_state.securitized``): a period is computed ONCE (by whichever venue
reaches the day first) and every venue pays its own holders from the same
record, so N venues agree to the cent. What each venue has paid is local.

Inert unless a scenario enables ``securitized_enabled``: with no pools and no
deals every hook returns at once and no message is ever sent, so the equity
path is byte-identical (golden run).
"""

from __future__ import annotations

import dataclasses
import logging
import random
from typing import Any

import exchange.config as config
import exchange.instruments as instruments
import exchange.ipo as ipo_mod
import plugins.instruments.abs_deal as abs_deal
import plugins.instruments.mbs as mbs
import plugins.instruments.securitized as sec
from shared.messages import SessionEvent

logger = logging.getLogger("exchange.server")

FLAG = "securitized_enabled"
TICK_ORDER = 3            # after bonds (1) and ZN (2): reads the same curve


def _seed() -> str:
    import plugins.securities.defaults as securities
    return str(securities.FUNDAMENTAL_SEED)


class SecuritizedEngine:
    """MBS pools and ABS deals on one venue (see the module docstring)."""

    def __init__(self, server: Any) -> None:
        self.s = server
        # symbol / deal name → the last pay day THIS venue has paid.
        self.paid: dict[str, int] = {}

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    @property
    def state(self) -> sec.SecuritizedState:
        return sec.state_of(self.s.market_state)

    @property
    def active(self) -> bool:
        """True once this market has securitized state."""
        return getattr(self.s.market_state, "securitized", None) is not None

    def pools(self) -> list[str]:
        """Listed MBS pools on this venue."""
        return [s for s in self.s.books if sec.is_mbs(self.s.specs[s])]

    def tranches(self) -> list[str]:
        """Listed tranches on this venue."""
        return [s for s in self.s.books if sec.is_tranche(self.s.specs[s])]

    # ------------------------------------------------------------------
    # Listing
    # ------------------------------------------------------------------

    def configure(self, scen: Any) -> list[str]:
        """List the week's MBS pools; set up its deals (their tranches list
        through the bookbuild). Returns the newly listed symbols."""
        if not scen.flag(FLAG):
            return []
        entries = sec.scenario_entries(scen)
        if not entries:
            return []
        s = self.s
        ms = s.market_state
        if not ms.active:
            # MBS need a curve; a securitized week without rates_enabled
            # still gets M10's (static-anchor) curve machinery.
            import exchange.rates as rates
            rates.activate(s, scen)
        st = self.state
        reg = s.registry
        today = s.day_index()
        listed: list[str] = []
        for entry in entries:
            try:
                if sec.is_mbs_entry(entry):
                    sym = self._list_pool(entry, today)
                    if sym:
                        listed.append(sym)
                elif sec.is_deal_entry(entry):
                    name = str(entry["deal"])
                    if name not in st.deals:
                        st.deals[name] = sec.DealBook(
                            sec.make_deal(entry), dict(entry), seed=_seed())
                    book = st.deals[name]
                    if book.start_day is not None:
                        self.paid.setdefault(name, int(book.last_pay_day or book.start_day))
                        for spec in self._tranche_specs(book):
                            if spec.symbol not in s.books and spec.symbol in reg.securities:
                                listed.append(self._list_spec(spec, None))
                    elif not entry.get("bookbuild"):
                        listed += self.list_deal(name)
            except Exception:
                logger.exception("SECURITIZED  entry %r skipped",
                                 entry.get("symbol") or entry.get("deal"))
        if listed:
            logger.info("SECURITIZED LISTED  %s (day %d)", ", ".join(listed), today)
        return [x for x in listed if x]

    def _list_pool(self, entry: dict, today: int) -> str | None:
        s, reg, st = self.s, self.s.registry, self.state
        spec = sec.mbs_entry_spec(entry, listing_day=today)
        sym = spec.symbol
        if sym in s.books:
            self.adopt(sym)
            return None
        existing = reg.spec_for(sym)
        register = not sec.is_mbs(existing)
        if not register:
            spec = existing          # another venue listed it; state may have moved
        st.last_pay_day.setdefault(sym, int(spec.params.get("listing_day", today)))
        self.paid.setdefault(sym, st.last_pay_day[sym])
        base = None
        if register:
            mark = sec.analytics(spec, s.market_state)
            if mark:
                s.market_state.marks[sym] = mark
                base = mark["price"]
        else:
            base = reg.prices.get(sym)
        s._list_instrument(spec, sec.make_price_fn(sym), base or 100.0,
                           sec.color(sym), tick_order=TICK_ORDER,
                           register=register)
        self.adopt(sym)
        return sym

    def adopt(self, symbol: str) -> None:
        """Register a listed pool/tranche's live DV01 (one team DV01 limit,
        PortfolioUpdate.dv01) — instruments.DV01_SOURCES, like M12's swaps."""
        ms = self.s.market_state
        instruments.DV01_SOURCES[symbol] = (
            lambda sym=symbol, m=ms: sec.dv01_per_unit(sym, m))

    def _tranche_specs(self, book: sec.DealBook) -> list[Any]:
        """Tranche specs at the deal's CURRENT state (factor, rating)."""
        today = book.start_day if book.start_day is not None else self.s.day_index()
        specs = sec.deal_specs(book.entry, book.deal, listing_day=int(today))
        return specs

    def _list_spec(self, spec: Any, market_price: float | None) -> str:
        """List one tranche on this venue (registering it once per registry)."""
        s, reg = self.s, self.s.registry
        sym = spec.symbol
        existing = reg.spec_for(sym)
        register = not sec.is_tranche(existing)
        if not register:
            spec = existing
        mark = sec.analytics(spec, s.market_state) if register else None
        if mark:
            s.market_state.marks[sym] = mark
        base = (mark or {}).get("price") or reg.prices.get(sym) or market_price or 100.0
        s._list_instrument(spec, sec.make_price_fn(sym), base, sec.color(sym),
                           market_price=market_price, tick_order=TICK_ORDER,
                           register=register)
        s._record_listing(s.specs[sym], base, sec.color(sym), "new_issue")
        self.adopt(sym)
        return sym

    def _start_deal(self, book: sec.DealBook) -> None:
        if book.start_day is None:
            book.start_day = self.s.day_index()
            book.last_pay_day = book.start_day
        self.paid.setdefault(book.deal.name, int(book.last_pay_day))

    def list_deal(self, name: str) -> list[str]:
        """List every tranche of a deal straight away (no bookbuild)."""
        book = self.state.deals[name]
        self._start_deal(book)
        return [self._list_spec(spec, None) for spec in self._tranche_specs(book)
                if spec.symbol not in self.s.books]

    # ------------------------------------------------------------------
    # New-issue path (§13.3): the deal's tranches through exchange/ipo.py
    # ------------------------------------------------------------------

    def new_issue_offerings(self) -> list[ipo_mod.IPOOffering]:
        """One IPOOffering (kind "abs") per tranche of every deal with a
        bookbuild that has not been issued yet."""
        s = self.s
        if not s.scenario.flag(FLAG):
            return []
        out = []
        for name, book in self.state.deals.items():
            bb = book.entry.get("bookbuild")
            if not bb or book.issued or book.start_day is not None:
                continue
            win = bb.get("window") or [0, 1]
            list_tick = int(bb.get("list_tick", win[1]))
            raw = {str(t["symbol"]): t for t in book.entry.get("tranches") or []}
            for spec in self._tranche_specs(book):
                sym = spec.symbol
                if sym in s.books or sym in s.ipos:
                    continue
                tr = book.deal.tranche_map[sym]
                lo, hi = self._offer_range(spec, book, raw.get(sym, {}))
                deal = ipo_mod.IPOOffering(
                    symbol=sym, name=spec.name,
                    shares=int(round(tr.face / float(spec.params.get("face", sec.FACE)))),
                    range_lo=lo, range_hi=hi, open_tick=int(win[0]),
                    close_tick=int(win[1]), list_tick=list_tick,
                    kind="abs", unit_value=spec.multiplier,
                    meta={"deal": name, "rating": tr.rating,
                          "coupon": tr.coupon, "equity": tr.is_equity,
                          "auction": bool(raw.get(sym, {}).get("auction")),
                          "face_per_unit": float(spec.params.get("face", sec.FACE))})
                out.append(deal)
        return out

    def _offer_range(self, spec: Any, book: sec.DealBook,
                     raw: dict) -> tuple[float, float]:
        rng = raw.get("offer_range")
        if rng:
            return float(rng[0]), float(rng[1])
        # The auctioned equity tranche (or a tranche with no range): around
        # the model price, wide — the auction finds the level.
        mark = sec.analytics(spec, self.s.market_state) or {}
        mid = float(mark.get("price") or 100.0)
        tick = spec.tick_size
        lo = round(int(mid * 0.85 / tick) * tick, 6)
        hi = round(-int(-mid * 1.05 // tick) * tick, 6)
        return lo, hi

    async def announce_new_issues(self) -> None:
        """Session open: put the week's deal tranches on the bookbuild."""
        s = self.s
        for deal in self.new_issue_offerings():
            s.ipos[deal.symbol] = deal
            if not getattr(s, "ipo_issuance", True):
                continue
            logger.info("NEW ISSUE ANNOUNCED  %s (%s): %d units of $1,000, "
                        "%.2f–%.2f, book t%d–t%d, lists t%d", deal.symbol,
                        deal.meta.get("rating"), deal.shares, deal.range_lo,
                        deal.range_hi, deal.open_tick, deal.close_tick,
                        deal.list_tick)
            await s._broadcast(SessionEvent(
                event="IPO_ANNOUNCE",
                message=(f"New issue: {deal.name} ({deal.symbol}) — "
                         f"{deal.shares:,} × $1,000 face at "
                         f"{deal.range_lo:.2f}–{deal.range_hi:.2f}; book opens "
                         f"t{deal.open_tick}, lists t{deal.list_tick}"),
                data=deal.to_public()))

    def on_priced(self, deal: ipo_mod.IPOOffering) -> None:
        """A tranche's bookbuild priced: the deal is issued (never re-run)."""
        book = self.state.deals.get(str(deal.meta.get("deal")))
        if book is not None:
            book.issued = True

    def list_tranche(self, deal: ipo_mod.IPOOffering, offer: float) -> None:
        """Listing tick of a tranche: the book opens at the offer."""
        book = self.state.deals.get(str(deal.meta.get("deal")))
        if book is None:
            logger.warning("NEW ISSUE %s: no deal state — not listed", deal.symbol)
            return
        book.issued = True
        self._start_deal(book)
        spec = next(sp for sp in self._tranche_specs(book) if sp.symbol == deal.symbol)
        self._list_spec(spec, offer)

    # ------------------------------------------------------------------
    # Periods on the day clock (SettlementEngine.on_day)
    # ------------------------------------------------------------------

    async def on_day(self, day: int) -> None:
        """Pay every pool period and run every deal period now due."""
        if not self.active:
            return
        # M14: on a holiday of the pool's / deal's region (US for these USD
        # products) nothing pays; the catch-up loops pay it next business day.
        regions = getattr(self.s, "regions", None)
        for sym in self.pools():
            if regions is not None and regions.holiday_for(self.s.specs[sym], day):
                continue
            await self._pool_periods(sym, day)
        for name, book in list(self.state.deals.items()):
            if regions is not None and regions.active \
                    and not regions.business_day("US", day):
                continue
            if book.start_day is not None:
                await self._deal_periods(name, book, day)

    # -- MBS ------------------------------------------------------------

    def pool_record(self, sym: str, pay_day: int) -> dict[str, Any]:
        """The period paid on `pay_day` — computed once per market."""
        st = self.state
        hist = st.mbs_history.setdefault(sym, [])
        for rec in reversed(hist):
            if rec["pay_day"] == pay_day:
                return rec
        reg, ms = self.s.registry, self.s.market_state
        spec = reg.spec_for(sym)
        state = sec.pool_state(spec)
        curve = ms.curve(str(spec.params.get("curve", "USD")))
        z10 = curve.zero(10.0) if curve is not None else 0.0
        incentive = mbs.refinancing_incentive(state.wac, z10)
        mult = float(st.cpr_mult.get(sym, 1.0))
        # cpr = psa_ramp × incentive multiplier, linear in psa: scaling psa
        # by a factor_shock's cpr_mult scales the CPR (mbs.step_month).
        shocked = dataclasses.replace(state, psa=state.psa * mult)
        new, cf = mbs.step_month(shocked, incentive)
        new = dataclasses.replace(new, psa=state.psa)
        rec = {"pay_day": int(pay_day), "period": int(new.age_months),
               "factor_before": state.factor, "factor_after": new.factor,
               "cpr": cf.cpr, "smm": cf.smm, "incentive": incentive,
               "interest_to_pool": cf.interest_to_pool,
               "coupon_interest": cf.coupon_interest,
               "servicing": cf.servicing,
               "scheduled_principal": cf.scheduled_principal,
               "prepayment": cf.prepayment,
               "passthrough": cf.passthrough_to_holders,
               "wam_months": new.wam_months, "age_months": new.age_months}
        hist.append(rec)
        st.last_pay_day[sym] = int(pay_day)
        reg.replace_spec(sec.with_params(
            spec, pool_factor=new.factor, wam_months=new.wam_months,
            age_months=new.age_months))
        return rec

    async def _pool_periods(self, sym: str, day: int) -> None:
        s = self.s
        spec = s.specs[sym]
        period = max(1, int(spec.params.get("period_days", sec.PERIOD_DAYS)))
        last = self.paid.setdefault(
            sym, int(self.state.last_pay_day.get(sym, spec.params.get("listing_day", 0))))
        while day >= last + period:
            pay_day = last + period
            try:
                rec = self.pool_record(sym, pay_day)
            except Exception:
                logger.exception("MBS period %s day %d failed — skipped", sym, pay_day)
                self.paid[sym] = pay_day
                return
            self.paid[sym] = last = pay_day
            s.specs.refresh(sym)
            spec = s.specs[sym]
            if sym in s.listed_instruments:
                s.listed_instruments[sym]["spec"] = spec.to_dict()
            paid = self._pay(sym, spec, rec["passthrough"])
            await self._send_portfolios(paid)
            logger.info("MBS  %s day %d  CPR %.2f%%  pass-through $%.4f/unit  "
                        "factor %.6f → %.6f  %d holder(s)", sym, pay_day,
                        rec["cpr"] * 100, rec["passthrough"],
                        rec["factor_before"], rec["factor_after"], len(paid))
            await s._broadcast(SessionEvent(
                event="COUPON",
                message=(f"{sym} paid its pass-through: ${rec['passthrough']:,.4f} "
                         f"per unit (interest ${rec['coupon_interest']:,.4f}, "
                         f"principal ${rec['scheduled_principal'] + rec['prepayment']:,.4f})"),
                data={"symbol": sym, "kind": "MBS", "day": pay_day,
                      "per_bond": round(rec["passthrough"], 6),
                      "interest": round(rec["coupon_interest"], 6),
                      "scheduled_principal": round(rec["scheduled_principal"], 6),
                      "prepayment": round(rec["prepayment"], 6),
                      "servicing": round(rec["servicing"], 6),
                      "paid": paid, "tick": s.tick}))
            await s._broadcast(SessionEvent(
                event="FACTOR_UPDATE",
                message=(f"{sym} factor {rec['factor_before']:.6f} → "
                         f"{rec['factor_after']:.6f} (CPR {rec['cpr'] * 100:.2f}%)"),
                data={"symbol": sym, "kind": "MBS", "day": pay_day,
                      "factor_before": round(rec["factor_before"], 10),
                      "factor_after": round(rec["factor_after"], 10),
                      "cpr": round(rec["cpr"], 8), "period": rec["period"],
                      "wam_months": rec["wam_months"], "tick": s.tick}))

    def _pay(self, sym: str, spec: Any, per_unit: float) -> dict[str, float]:
        """Credit `per_unit` × position to every holder (shorts pay)."""
        paid: dict[str, float] = {}
        if not per_unit:
            return paid
        for p in self.s.portfolios.values():
            qty = p.positions.get(sym, 0)
            if not qty or p.role == "observer":
                continue
            amount = qty * per_unit
            p._credit(spec.currency, amount)
            paid[p.team_id] = round(amount, 4)
        return paid

    async def _send_portfolios(self, team_ids: Any) -> None:
        s = self.s
        for team_id in team_ids:
            ws = s.clients.get(team_id)
            if ws:
                await s._send(ws, s.portfolios[team_id].to_message(
                    s.ref_prices, s.specs))

    # -- ABS --------------------------------------------------------------

    def deal_record(self, book: sec.DealBook, pay_day: int) -> dict[str, Any]:
        """One waterfall period, computed once per market."""
        for rec in reversed(book.records):
            if rec["pay_day"] == pay_day:
                return rec
        ms = self.s.market_state
        mult = float(getattr(ms, "default_multiplier", 1.0)) * float(book.default_mult)
        period = book.deal.period + 1
        new, wf = abs_deal.run_period(book.deal, book.rng(period),
                                      default_multiplier=mult,
                                      prepay_smm=book.prepay_smm)
        rec = wf.to_dict()
        rec.update({"pay_day": int(pay_day), "deal": book.deal.name,
                    "default_multiplier": mult,
                    "face": {t.name: t.face for t in new.tranches},
                    "factors_before": {t.name: t.factor for t in book.deal.tranches}})
        book.deal = new
        book.records.append(rec)
        book.last_pay_day = int(pay_day)
        reg = self.s.registry
        for tr in new.tranches:
            spec = reg.spec_for(tr.name)
            if sec.is_tranche(spec):
                reg.replace_spec(sec.with_params(spec, pool_factor=tr.factor,
                                                 rating=tr.rating))
        return rec

    async def _deal_periods(self, name: str, book: sec.DealBook, day: int) -> None:
        s = self.s
        period = book.period_days
        last = self.paid.setdefault(name, int(book.last_pay_day or book.start_day or 0))
        while day >= last + period:
            pay_day = last + period
            if book.deal.is_finished and not any(r["pay_day"] == pay_day
                                                 for r in book.records):
                self.paid[name] = pay_day
                return
            try:
                rec = self.deal_record(book, pay_day)
            except Exception:
                logger.exception("WATERFALL %s day %d failed — skipped", name, pay_day)
                self.paid[name] = pay_day
                return
            self.paid[name] = last = pay_day
            per_unit_all: dict[str, float] = {}
            paid_all: dict[str, dict[str, float]] = {}
            teams: set[str] = set()
            for tname, cash in rec["cash_to_tranche"].items():
                face = float(rec["face"][tname])
                if tname not in s.books:
                    continue
                s.specs.refresh(tname)
                spec = s.specs[tname]
                if tname in s.listed_instruments:
                    s.listed_instruments[tname]["spec"] = spec.to_dict()
                per_unit = cash / face * float(spec.params.get("face", sec.FACE)) \
                    if face > 0 else 0.0
                per_unit_all[tname] = per_unit
                paid_all[tname] = self._pay(tname, spec, per_unit)
                teams.update(paid_all[tname])
            await self._send_portfolios(teams)
            losses = {k: round(v, 2) for k, v in rec["writeoffs"].items() if v}
            logger.info("WATERFALL  %s period %d day %d  defaults %.0f  loss $%.0f "
                        "(%s)  cum loss %.2f%%%s", name, rec["period"], pay_day,
                        rec["defaults_count"], rec["loss"],
                        ", ".join(f"{k} {v:,.0f}" for k, v in losses.items()) or "none",
                        rec["cumulative_loss_pct"] * 100,
                        "  OC TRIGGER" if rec["trigger_active"] else "")
            data = _jsonable(rec)
            data.update({"per_unit": {k: round(v, 6) for k, v in per_unit_all.items()},
                         "paid": paid_all, "tick": s.tick})
            await s._broadcast(SessionEvent(
                event="WATERFALL",
                message=(f"{name} period {rec['period']}: collections "
                         f"${rec['cash_in']:,.0f}, loss ${rec['loss']:,.0f}, cum "
                         f"loss {rec['cumulative_loss_pct'] * 100:.2f}%"
                         + (" — OC trigger: B interest diverted to A"
                            if rec["trigger_active"] else "")),
                data=data))
            for tname, per_unit in per_unit_all.items():
                await s._broadcast(SessionEvent(
                    event="COUPON",
                    message=f"{tname} paid ${per_unit:,.4f} per unit (waterfall)",
                    data={"symbol": tname, "kind": "ABS", "day": pay_day,
                          "per_bond": round(per_unit, 6),
                          "paid": paid_all.get(tname, {}), "tick": s.tick}))
                before = float(rec["factors_before"].get(tname, 0.0))
                after = float(rec["factors"].get(tname, 0.0))
                if abs(before - after) > 1e-12:
                    await s._broadcast(SessionEvent(
                        event="FACTOR_UPDATE",
                        message=f"{tname} factor {before:.6f} → {after:.6f}",
                        data={"symbol": tname, "kind": "ABS", "day": pay_day,
                              "factor_before": round(before, 10),
                              "factor_after": round(after, 10),
                              "writeoff": round(rec["writeoffs"].get(tname, 0.0), 2),
                              "rating": rec["ratings"].get(tname),
                              "period": rec["period"], "tick": s.tick}))

    # ------------------------------------------------------------------
    # Events (§13.4)
    # ------------------------------------------------------------------

    async def fire_event(self, event: Any) -> None:
        """Fire one securitized calendar event; never raises into the tick."""
        from exchange import calendar as cal
        try:
            if event.kind == cal.RATE_RALLY:
                await self._rate_rally(event)
            elif event.kind == cal.SERVICER_REPORT:
                await self._servicer_report(event)
            elif event.kind == cal.FACTOR_SHOCK:
                await self._factor_shock(event)
        except Exception:
            logger.exception("CALENDAR %s failed — skipped", event.kind)

    async def _announce(self, event: Any, message: str, **data: Any) -> None:
        await self.s._broadcast(SessionEvent(
            event="CALENDAR_EVENT", message=message,
            data={"kind": event.kind, "symbol": event.symbol,
                  "tick": self.s.tick, **data}))

    async def _rate_rally(self, event: Any) -> None:
        """A fed_decision with the direction fixed DOWN: the whole curve
        rallies `bp` (parallel, over ramp_ticks) — the prepayment wave."""
        import exchange.rates as rates
        s = self.s
        ccy = str(event.extra.get("currency", "USD"))
        if ccy not in s.market_state.anchors:
            logger.warning("CALENDAR rate_rally: no %s curve", ccy)
            return
        bp = -abs(float(event.extra["bp"]))
        ramp = max(0, int(event.extra.get("ramp_ticks", config.CURVE_RAMP_TICKS)))
        await rates.bump(s, ccy, "parallel", bp, ramp_ticks=ramp,
                         label=f"rate_rally@{event.tick}",
                         key=rates.event_key(s, event))
        await s._broadcast(SessionEvent(
            event="RATE_DECISION",
            message=(f"Rate rally: the {ccy} curve falls {abs(bp):.1f} bp in "
                     f"parallel over {ramp} ticks — refinancing wave ahead"),
            data={"kind": event.kind, "currency": ccy, "bp": round(bp, 4),
                  "direction": "cut", "ramp_ticks": ramp, "tick": s.tick}))

    def _noise(self, event: Any, key: tuple) -> float:
        """±noise multiplier, drawn once per event key (same on every venue)."""
        ms = self.s.market_state
        if key in ms.resolved:
            return ms.resolved[key]
        width = abs(float(event.extra.get("noise", 0.2)))
        u = random.Random(f"servicer:{key}:{_seed()}").random()
        ms.resolved[key] = 1.0 + width * (2.0 * u - 1.0)
        return ms.resolved[key]

    async def _servicer_report(self, event: Any) -> None:
        """Publish the NEXT period one period early, with ±noise on the CPR
        (a pool) or on the default count (a deal / tranche)."""
        import exchange.rates as rates
        s, ms, st = self.s, self.s.market_state, self.state
        sym = str(event.symbol)
        noise = self._noise(event, ("servicer",) + rates.event_key(s, event))
        spec = s.registry.spec_for(sym)
        if sec.is_mbs(spec):
            state = sec.pool_state(spec)
            curve = ms.curve(str(spec.params.get("curve", "USD")))
            inc = mbs.refinancing_incentive(state.wac, curve.zero(10.0))
            mult = float(st.cpr_mult.get(sym, 1.0)) * noise
            new, cf = mbs.step_month(dataclasses.replace(
                state, psa=state.psa * mult), inc)
            await self._announce(
                event, f"Servicer report {sym}: next period CPR ≈ "
                       f"{cf.cpr * 100:.2f}%, factor ≈ {new.factor:.6f}",
                projected_cpr=round(cf.cpr, 8),
                projected_factor=round(new.factor, 10),
                projected_prepayment=round(cf.prepayment, 6),
                projected_passthrough=round(cf.passthrough_to_holders, 6))
            return
        name = sym if sym in st.deals else str((spec.params if spec else {}).get("deal", ""))
        book = st.deals.get(name)
        if book is None:
            logger.warning("CALENDAR servicer_report: %s is not a pool or deal", sym)
            return
        mult = float(ms.default_multiplier) * book.default_mult * noise
        _, wf = abs_deal.run_period(book.deal, None, default_multiplier=mult,
                                    prepay_smm=book.prepay_smm)
        await self._announce(
            event, f"Servicer report {name}: next period ≈ {wf.defaults_count:.1f} "
                   f"defaults, loss ≈ ${wf.loss:,.0f}",
            deal=name, projected_defaults=round(wf.defaults_count, 4),
            projected_loss=round(wf.loss, 2),
            projected_writeoffs={k: round(v, 2) for k, v in wf.writeoffs.items()})

    async def _factor_shock(self, event: Any) -> None:
        """A pool's CPR × cpr_mult from now on (prices and the next period)."""
        import exchange.rates as rates
        s, st = self.s, self.state
        sym = str(event.symbol)
        mult = float(event.extra["cpr_mult"])
        if not sec.is_mbs(s.registry.spec_for(sym)):
            logger.warning("CALENDAR factor_shock: %s is not an MBS pool", sym)
            return
        if s.market_state.once(("factor_shock",) + rates.event_key(s, event)):
            st.cpr_mult[sym] = float(st.cpr_mult.get(sym, 1.0)) * mult
        await self._announce(event, f"Factor shock: {sym} prepayments × {mult:g}",
                             cpr_mult=mult, cpr_mult_total=st.cpr_mult.get(sym, 1.0))

    # ------------------------------------------------------------------
    # Snapshots / SDK
    # ------------------------------------------------------------------

    def instrument_mark(self, spec: Any, mid: float, mark: float) -> dict[str, float]:
        """BookSnapshot.instrument_mark for a pool or a tranche."""
        return sec.snapshot_mark(spec, self.s.market_state, mid, mark)


def _jsonable(rec: dict[str, Any]) -> dict[str, Any]:
    """Round a waterfall record's floats for the wire."""
    def r(v: Any) -> Any:
        if isinstance(v, float):
            return round(v, 6)
        if isinstance(v, dict):
            return {k: r(x) for k, x in v.items()}
        return v
    return {k: r(v) for k, v in rec.items()}


async def on_day(server: Any, day: int) -> None:
    """SettlementEngine day hook (no-op without a securitized week)."""
    engine = getattr(server, "securitized", None)
    if engine is not None:
        await engine.on_day(day)
