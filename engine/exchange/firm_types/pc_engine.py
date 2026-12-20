"""
exchange/firm_types/pc_engine.py — the server side of private capital (M20).

A FirmEngine extension (exchange/firms.py `FirmEngine.ext["private_capital"]`)
for everything the pure firm-type hooks cannot do themselves:

* the private companies (§20.1): registered as unlisted `private` series on
  the shared registry, EBITDA stepped once per day-clock day, published at
  each period close as SessionEvent PRIVATE_MARKS (MarketData.private());
* the LP units (§20.7): `LP_<FIRM>` listed as a normal CLOB instrument at
  incorporation, the units credited to the committing house LPs, marked at
  the reported NAV per unit (BookSnapshot.instrument_mark adds the model
  NAV, the uncalled commitment per unit, DPI and TVPI); calls charged to
  whoever holds the units at the due tick, forfeiture on non-payment;
* the scenario events (§20.9): private_deal, private_exit, appraisal_shock,
  lp_default and lp_panic, on the session-relative clock like IPOs;
* IPO exits (§20.6): the anchored IPOOffering built from an `exit` request,
  secondary proceeds to the fund, the retained stake converted to listed
  shares on the fund seat, lockups on it and on every anchor allocation,
  LOCKUP_EXPIRY, and the order-path checks (LOCKUP, no self-tender, no
  short LP units);
* the scoring path (§20.4): at every equity snapshot the firm's NAV per unit
  with the stakes at their DESMOOTHED value, and at their model value, so
  exchange/scoring.build_firm_block scores the desmoothed path ending at
  the model value.

Inert unless the week turns on `private_capital_enabled` (with
`firms_enabled`): `configure` leaves `active` False and every hook returns
at once, so a week without the flag registers no company and lists nothing.
"""

from __future__ import annotations

import logging
import math
from typing import Any

import exchange.config as config
from exchange.firm_types import private_cos
from exchange.firm_types.private_capital import (FLAG, NAME, EXT, PrivateCapitalFirm,
                                                 _f, lp_symbol, paid_in_changes, pc)
from exchange.encumbrance import Encumbrance, ledger_of        # M22 §22.5
from exchange.firms import Firm, FirmAction
from shared.messages import ErrorMsg, SessionEvent

logger = logging.getLogger("exchange.private_capital")

#: Scenario event kinds this extension fires (§20.9); the calendar ignores them.
PC_EVENT_KINDS = frozenset({"private_deal", "private_exit", "appraisal_shock",
                            "lp_default", "lp_panic"})
from exchange.ipo import MAX_ANCHOR_FRACTION  # noqa: E402  (anchors ≤ 50% of a deal)
#: Snapshots of the scoring path / NAV path kept per firm.
PATH_MAX = 2000
NAV_PATH_MAX = 240


def install(engine: Any) -> None:
    """Attach the extension to a FirmEngine (once)."""
    if EXT not in engine.ext:
        engine.ext[EXT] = PrivateCapitalExtension(engine)


class PrivateCapitalExtension:
    """Private companies, LP units, PC events, IPO exits, lockups."""

    def __init__(self, engine: Any) -> None:
        self.fe = engine
        self.s = engine.s
        self.active = False
        self.companies: dict[str, private_cos.Company] = {}
        self.sold: dict[str, float] = {}             # company → fraction owned by funds
        self.deals: dict[str, dict[str, Any]] = {}   # private_deal windows
        self.exit_offers: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []       # this week's PC events
        self.fired: set[int] = set()
        self.panic: float = 0.0                      # lp_panic mult (0 = calm)
        # Lockups live on the server's encumbrance ledger (M22 §22.5,
        # reason "lockup"); `lockups` below is the M20 dict view of them.
        self.defaults: dict[str, float] = {}         # lp → forfeit pct (lp_default)
        self.ipo_deals: dict[str, dict[str, Any]] = {}   # symbol → exit context
        self.type = PrivateCapitalFirm()
        self._outbox: list[tuple[Any, Any]] = []     # (ws | None = broadcast, msg)
        # In-process listeners (the simulator): fn(message) per delivered msg.
        self.listeners: list[Any] = []

    # ── Lifecycle ────────────────────────────────────────────────────

    def reset(self) -> None:
        self.companies.clear()
        self.sold.clear()
        self.deals.clear()
        self.exit_offers.clear()
        ledger_of(self.s).clear("lockup")
        self.defaults.clear()
        self.ipo_deals.clear()
        self.fired.clear()
        self.panic = 0.0
        self._outbox.clear()

    def configure(self, scen: Any) -> None:
        """set_week: on only with firms_enabled AND private_capital_enabled."""
        self.active = bool(self.fe.active and scen.flag(FLAG))
        if not self.active:
            return
        terms = ((self.fe.cfg.get("types") or {}).get(NAME) or {})
        overrides = terms.get("companies") or {}
        seed = self._seed()
        names = list(dict.fromkeys(list(private_cos.DEFAULT_COMPANIES)
                                   + list(overrides)))
        for name in names:
            if name in self.companies:
                continue
            try:
                self.companies[name] = private_cos.Company.from_terms(
                    name, overrides.get(name) or {}, seed)
            except ValueError as exc:
                logger.warning("PRIVATE company %s skipped: %s", name, exc)
        for c in self.companies.values():
            self._register_company(c)
        self.events = [dict(e) for e in (getattr(scen, "events", None) or [])
                       if str(e.get("kind", "")) in PC_EVENT_KINDS]
        self.fired = set()
        self.panic = 0.0
        for firm in self.pc_firms():
            self._ensure_lp_listing(firm)

    @staticmethod
    def _seed() -> str:
        try:
            import plugins.securities.defaults as securities
            return str(securities.FUNDAMENTAL_SEED)
        except Exception:
            return "arena"

    def _register_company(self, c: private_cos.Company) -> None:
        reg = self.s.registry
        if c.status == "listed":
            return
        entry = reg.securities.get(c.symbol)
        if entry is not None and getattr(entry.get("spec"), "asset_class", "") != "private":
            return                        # listed already (an earlier IPO)
        try:
            c.step_to(int(self.s.day_index()))
        except Exception:
            c.step_to(0)
        px = c.per_share(reg.prices)
        # (Re-)register so the shared registry prices THIS venue's company
        # (the paths are deterministic, so venues sharing a registry agree).
        reg.register_instrument(private_cos.private_spec(c),
                                private_cos.make_price_fn(c, reg),
                                base_price=px, color="#a3a3a3", tick_order=5,
                                listed=False)
        self.s.ref_prices[c.symbol] = px
        self.s.specs.refresh(c.symbol)
        if not c.last_close:
            c.close(reg.prices)

    def pc_firms(self) -> list[Firm]:
        return [f for f in self.fe.firms.values() if f.type == NAME and f.live]

    def firm_by_lp_symbol(self, symbol: str) -> Firm | None:
        for f in self.pc_firms():
            if pc(f).get("lp_symbol") == symbol:
                return f
        return None

    # ── Views the firm type reads (FirmContext.ext) ─────────────────

    def fund_days(self) -> float:
        """The day clock with the intra-day fraction (fund time)."""
        try:
            day = float(self.s.day_index())
        except Exception:
            return 0.0
        if getattr(self.s, "session_open", False) and self.s.scenario.week > 0:
            tpd = max(1, int(config.TICKS_PER_DAY))
            rel = max(0, int(self.s.tick) - int(self.s.session_open_tick))
            day += (rel % tpd) / tpd
        return day

    def is_private(self, company: str) -> bool:
        c = self.companies.get(company)
        return c is not None and c.status == "private"

    def company_value(self, company: str) -> float:
        c = self.companies.get(company)
        return c.value(self.s.registry.prices) if c is not None else 0.0

    def entry_value(self, company: str) -> float:
        """V at entry: E × the deal's entry multiple, else the model V."""
        c = self.companies.get(company)
        if c is None:
            return 0.0
        deal = self._open_deal(company)
        if deal and deal.get("entry_multiple"):
            return c.ebitda * float(deal["entry_multiple"])
        return c.value(self.s.registry.prices)

    def _rel(self) -> int:
        return int(self.s.tick) - int(getattr(self.s, "session_open_tick", 0))

    def _open_deal(self, company: str) -> dict | None:
        d = self.deals.get(company)
        if d and d["open"] <= self._rel() <= d["close"]:
            return d
        return None

    def deal_room(self, company: str) -> float | None:
        d = self._open_deal(company)
        return None if d is None else max(0.0, float(d["remaining"]))

    def available_fraction(self, company: str) -> float:
        return max(0.0, 1.0 - self.sold.get(company, 0.0))

    def exit_offer(self, company: str) -> dict:
        o = self.exit_offers.get(company)
        if o and self._rel() <= o["until"]:
            return dict(o)
        return {}

    def can_ipo(self, company: str) -> bool:
        return (self.is_private(company) and company not in self.s.ipos
                and company not in self.s.books
                and bool(getattr(self.s, "session_open", False))
                and config.is_primary_venue())

    def is_house(self, bot: str) -> bool:
        return config.is_house_bot(bot)

    def holders(self, firm: Firm) -> dict[str, float]:
        """LP unit holders now: portfolio positions + units not yet placed."""
        sym = pc(firm).get("lp_symbol")
        out: dict[str, float] = {}
        for bot, p in self.s.portfolios.items():
            q = p.positions.get(sym, 0)
            if q > 0:
                out[bot] = float(q)
        for bot, q in (pc(firm).get("pending_units") or {}).items():
            if q > 0:
                out[bot] = out.get(bot, 0.0) + float(q)
        return out

    def firm_nav_per_unit(self, firm: Firm) -> float:
        self.fe.revalue(firm)
        return self.fe.nav_per_unit(firm)

    def lp_nav_per_unit(self, firm: Firm) -> float:
        return self.type.lp_nav_per_unit(firm, self.fe.context(firm))

    # ── LP units ─────────────────────────────────────────────────────

    def _ensure_lp_listing(self, firm: Firm) -> str | None:
        """List LP_<FIRM> as a CLOB instrument (idempotent)."""
        from plugins.instruments.spec import InstrumentSpec
        st = pc(firm)
        sym = st.get("lp_symbol") or lp_symbol(firm.id)
        if sym in self.s.books:
            return None
        units = max(1.0, float(st.get("lp_units0") or st.get("lp_units") or 1.0))
        spec = InstrumentSpec(sym, f"{firm.id} LP interests", "lp_stake",
                              tick_size=0.01, lot_size=1,
                              params={"firm_id": firm.id, "lp_units": units})
        ext = self
        fid = firm.id

        def price_fn(prev_price: float, tick: int, params: dict) -> float:
            f = ext.fe.firms.get(fid)
            if f is None or not ext.active:
                return prev_price
            try:
                return max(0.01, round(ext.lp_nav_per_unit(f), 2))
            except Exception:
                return prev_price
        price_fn.__name__ = f"lp_{fid}"
        px = max(0.01, round(self.type.lp_nav_per_unit(firm, self.fe.context(firm)), 2))
        self.s._list_instrument(spec, price_fn, px, "#fbbf24", tick_order=6)
        self.s._pending_listings.append(sym)
        logger.info("PRIVATE CAPITAL  %s listed for %s (%g LP units)", sym,
                    firm.id, units)
        return sym

    def _credit_units(self, firm: Firm, holder: str, units: int) -> None:
        sym = pc(firm)["lp_symbol"]
        p = self.s.portfolios.get(holder)
        if p is None:
            pend = pc(firm).setdefault("pending_units", {})
            pend[holder] = int(pend.get(holder, 0)) + int(units)
            return
        p.positions[sym] = p.positions.get(sym, 0) + int(units)
        p.avg_cost.setdefault(sym, 0.0)
        self.s.ipo_issued[sym] = self.s.ipo_issued.get(sym, 0) + int(units)

    def _place_pending(self, firm: Firm) -> None:
        pend = pc(firm).get("pending_units") or {}
        for holder in [h for h in pend if h in self.s.portfolios]:
            units = int(pend.pop(holder))
            if units:
                self._credit_units(firm, holder, units)

    def _cancel_units(self, firm: Firm, holder: str, units: int) -> int:
        """Remove up to `units` LP units from `holder` (forfeiture)."""
        st = pc(firm)
        sym = st["lp_symbol"]
        done = 0
        pend = st.get("pending_units") or {}
        if pend.get(holder):
            take = min(int(pend[holder]), units)
            pend[holder] = int(pend[holder]) - take
            done += take
        p = self.s.portfolios.get(holder)
        if p is not None and done < units:
            take = min(max(0, p.positions.get(sym, 0)), units - done)
            if take:
                p.positions[sym] = p.positions.get(sym, 0) - take
                self.s.ipo_issued[sym] = self.s.ipo_issued.get(sym, 0) - take
                done += take
        st["lp_units"] = max(0.0, _f(st.get("lp_units")) - done)
        return done

    def lp_mark(self, symbol: str) -> dict[str, float]:
        """BookSnapshot.instrument_mark for LP_<FIRM> (§20.7)."""
        firm = self.firm_by_lp_symbol(symbol)
        if firm is None:
            return {}
        ctx = self.fe.context(firm)
        parts = self.type.nav_parts(firm, ctx)
        units = _f(pc(firm).get("lp_units"))
        m = pc(firm).get("metrics") or {}
        return {"nav": round(parts["nav"] / units, 4) if units else 0.0,
                "model_nav": round(parts["nav_model"] / units, 4) if units else 0.0,
                "uncalled_per_unit": round(self.type.uncalled_per_unit(firm), 4),
                "dpi": float(m.get("dpi", 0.0) or 0.0),
                "tvpi": float(m.get("tvpi", 0.0) or 0.0)}

    # ── Requests queued by the firm type ────────────────────────────

    def on_incorporated(self, firm: Firm) -> None:
        if firm.type != NAME:
            return
        self.drain_firm(firm)

    def drain(self) -> None:
        if not self.active:
            return
        for firm in self.pc_firms():
            self.drain_firm(firm)

    def drain_firm(self, firm: Firm) -> None:
        st = pc(firm)
        reqs = list(st.get("requests") or [])
        if not reqs:
            return
        st["requests"] = []
        for r in reqs:
            try:
                self._request(firm, r)
            except Exception:
                logger.exception("private capital request %r failed for %s",
                                 r.get("op"), firm.id)

    def _request(self, firm: Firm, r: dict) -> None:
        op = r.get("op")
        if op == "list_lp":
            if self.active:
                self._ensure_lp_listing(firm)
        elif op == "credit_units":
            self._credit_units(firm, str(r["holder"]), int(round(_f(r["units"]))))
        elif op == "invested":
            c = str(r["company"])
            self.sold[c] = self.sold.get(c, 0.0) + _f(r.get("fraction"))
            d = self._open_deal(c)
            if d is not None:
                d["remaining"] = max(0.0, float(d["remaining"]) - _f(r.get("amount")))
        elif op == "sold":
            c = str(r["company"])
            self.sold[c] = max(0.0, self.sold.get(c, 0.0) - _f(r.get("fraction")))
        elif op == "notify_call":
            self._notify_call(firm, int(r["call_id"]))
        elif op == "period_metrics":
            self._period_metrics(firm, int(r.get("period", firm.period)))
        elif op == "ipo":
            self._start_ipo(firm, r)

    # ── Calls ────────────────────────────────────────────────────────

    def _notify_call(self, firm: Firm, call_id: int) -> None:
        """A copy of CAPITAL_CALL to every holder's protocol-3 connection."""
        call = next((c for c in pc(firm).get("calls") or [] if c["id"] == call_id), None)
        if call is None:
            return
        from shared.messages import FirmEvent
        for holder, owed in call["shares"].items():
            ws = self.s.clients.get(holder)
            if ws is None or self.s.protocol.get(holder, 1) < 3 \
                    or holder in firm.seats:
                continue
            evt = FirmEvent(firm_id=firm.id, event="CAPITAL_CALL",
                            message=(f"{firm.id} calls ${owed:,.2f} from you "
                                     f"(units of {pc(firm)['lp_symbol']}), due "
                                     f"t{call['due_tick']}"),
                            data={"call_id": call_id, "amount": round(owed, 2),
                                  "due_tick": call["due_tick"], "holder": holder})
            self._outbox.append((ws, evt))

    def open_calls(self, firm: Firm, holder: str) -> list[dict]:
        """Open calls on `holder` (the house LP bots poll this in-process)."""
        out = []
        for c in pc(firm).get("calls") or []:
            if c.get("status") != "open":
                continue
            owed = _f(c["shares"].get(holder)) - _f(c["paid"].get(holder))
            if owed > 1e-6:
                out.append({"call_id": c["id"], "owed": owed, "due_tick": c["due_tick"]})
        return out

    def _settle_calls(self, firm: Firm) -> None:
        """At each call's due tick: collect from whoever holds the units."""
        st = pc(firm)
        tick = int(self.s.tick)
        due = [c for c in st.get("calls") or [] if c.get("status") == "open"
               and tick >= int(c["due_tick"])]
        if not due:
            return
        ctx = self.fe.context(firm)
        t = self.type.years(firm, ctx)
        for call in due:
            excused = set(st.get("excused") or [])
            holders = {h: u for h, u in self.holders(firm).items() if h not in excused}
            total = sum(holders.values())
            collected = 0.0
            defaults: list[dict] = []
            for holder, units in sorted(holders.items()):
                owed = call["amount"] * units / total if total > 0 else 0.0
                owed -= _f(call["paid"].get(holder))
                if owed <= 1e-6:
                    continue
                house = config.is_house_bot(holder)
                p = self.s.portfolios.get(holder)
                if house and holder not in self.defaults:
                    src = f"house:{holder}"
                elif not house and p is not None and not p.liquidated \
                        and p.cash_by_ccy.get("USD", p.cash) >= owed:
                    src = f"seat:{holder}"
                else:
                    defaults.append({"holder": holder, "owed": owed, "units": units})
                    continue
                self.fe.apply(firm, self.type.receive_call(firm, ctx, src, owed,
                                                           call["id"]))
                changes = paid_in_changes(firm, owed, t, {})
                st.update(changes)
                call["paid"][holder] = _f(call["paid"].get(holder)) + owed
                collected += owed
            for d in defaults:
                self._default(firm, call, d)
            call["status"] = "closed"
            call["collected"] = round(collected + sum(
                _f(v) for k, v in call["paid"].items()), 2)
            self.fe._queue_state(firm)

    def _default(self, firm: Firm, call: dict, d: dict) -> None:
        """A holder did not fund a call: forfeiture (§20.3, §20.7)."""
        st = pc(firm)
        holder, units = d["holder"], int(d["units"])
        house = config.is_house_bot(holder)
        pct = self.defaults.pop(holder, 1.0) if house else 1.0
        upu = self.type.uncalled_per_unit(firm)
        st["uncalled"] = max(0.0, _f(st.get("uncalled")) - upu * units)
        forfeit = self._cancel_units(firm, holder, int(math.floor(units * pct + 1e-9)))
        remaining = units - forfeit
        if remaining > 0:
            st["excused"] = sorted(set(st.get("excused") or []) | {holder})
            st["excused_units"] = _f(st.get("excused_units")) + remaining
        st.setdefault("defaults", {})[holder] = {
            "call_id": call["id"], "owed": round(d["owed"], 2),
            "forfeited_units": forfeit, "tick": int(self.s.tick)}
        self.fe._emit(firm, "CAPITAL_CALL_DEFAULT",
                      f"{holder} did not fund ${d['owed']:,.2f} of {firm.id}'s "
                      f"call {call['id']}: {forfeit} LP unit(s) forfeited"
                      + (", the rest of its commitment cancelled" if remaining else ""),
                      {"holder": holder, "call_id": call["id"],
                       "owed": round(d["owed"], 2), "forfeited_units": forfeit,
                       "excused_units": remaining})

    # ── The clock ────────────────────────────────────────────────────

    def on_tick(self) -> None:
        if not self.active:
            return
        firms = self.pc_firms()
        for firm in firms:
            if pc(firm).get("pending_units"):
                self._place_pending(firm)
        if getattr(self.s, "session_open", False):
            self._fire_events()
        for firm in firms:
            self._settle_calls(firm)
            self._mark_lp(firm)
        self._expire_lockups()

    def _mark_lp(self, firm: Firm) -> None:
        """The venue mark of LP_<FIRM> IS the reported NAV per unit (§20.7):
        set it outright, so a call or a distribution is not walked in."""
        sym = pc(firm).get("lp_symbol")
        engine = self.s.price_engines.get(sym)
        if engine is None:
            return
        nav = max(0.01, round(self.lp_nav_per_unit(firm), 2))
        engine.fair_value = nav
        engine.market_price = nav
        engine.impact_buffer = 0.0
        self.s.ref_prices[sym] = nav
        self.s.registry.prices[sym] = nav

    def on_day(self, day: int) -> None:
        if not self.active:
            return
        for c in self.companies.values():
            if c.status == "private":
                c.step_to(int(day))

    def _fire_events(self) -> None:
        rel = self._rel()
        for i, ev in enumerate(self.events):
            if i in self.fired:
                continue
            try:
                tick = int(ev.get("tick", 0))
            except (TypeError, ValueError):
                self.fired.add(i)
                continue
            if rel < tick:
                continue
            self.fired.add(i)
            try:
                self._fire(ev, rel)
            except Exception:
                logger.exception("private capital event %r failed", ev.get("kind"))

    def _fire(self, ev: dict, rel: int) -> None:
        kind = ev["kind"]
        if kind == "private_deal":
            name = str(ev.get("company") or "")
            c = self.companies.get(name)
            if c is None or c.status != "private":
                return
            window = int(ev.get("window_ticks", 200) or 200)
            mult = _f(ev.get("entry_multiple")) or c.multiple(self.s.registry.prices)
            self.deals[name] = {"open": rel, "close": rel + window,
                                "entry_multiple": mult,
                                "max_amount": _f(ev.get("max_amount"), 5_000_000.0),
                                "remaining": _f(ev.get("max_amount"), 5_000_000.0)}
            c.close(self.s.registry.prices)
            self._broadcast(SessionEvent(
                event="PRIVATE_DEAL",
                message=(f"Private deal: {c.name} ({name}) — up to "
                         f"${self.deals[name]['max_amount']:,.0f} at "
                         f"{mult:.1f}x EBITDA (${c.ebitda:,.0f}), until "
                         f"t{rel + window}"),
                data={"company": name, "entry_multiple": round(mult, 4),
                      "ebitda": round(c.ebitda, 2),
                      "entry_value": round(c.ebitda * mult, 2),
                      "max_amount": self.deals[name]["max_amount"],
                      "window": [rel, rel + window], **c.public()}))
        elif kind == "private_exit":
            name = str(ev.get("company") or "")
            window = int(ev.get("window_ticks", 200) or 200)
            offer = {"company": name, "route": str(ev.get("route") or "trade_sale"),
                     "until": rel + window}
            if ev.get("premium") is not None:
                offer["premium"] = _f(ev.get("premium"))
            if ev.get("pct") is not None:
                offer["pct"] = _f(ev.get("pct"), 1.0)
            self.exit_offers[name] = offer
            for firm in self.pc_firms():
                if name in (pc(firm).get("holdings") or {}):
                    self.fe._emit(firm, "EXIT_OFFER",
                                  f"Exit offer for {firm.id}'s {name} stake "
                                  f"({offer['route']}) until t{offer['until']} — "
                                  "accept with `exit` or it lapses", dict(offer))
        elif kind == "appraisal_shock":
            name = str(ev.get("company") or "")
            pct = _f(ev.get("pct"))
            for firm in self.pc_firms():
                h = (pc(firm).get("holdings") or {}).get(name)
                if not h:
                    continue
                before = _f(h.get("mark"))
                h["mark"] = before * (1.0 + pct)
                h["last_appraisal"] = int(self.s.tick)
                self.fe._emit(firm, "NAV_MARK",
                              f"{firm.id}: off-cycle appraisal of {name} "
                              f"{pct:+.1%} ({before:,.0f} → {h['mark']:,.0f})",
                              {"company": name, "pct": pct, "reason": "appraisal_shock",
                               "previous": round(before, 2), "mark": round(h["mark"], 2)})
                self.fe._queue_state(firm)
        elif kind == "lp_default":
            lp = str(ev.get("lp") or "")
            if lp:
                self.defaults[lp] = max(0.0, min(1.0, _f(ev.get("pct"), 1.0)))
        elif kind == "lp_panic":
            self.panic = max(0.0, _f(ev.get("mult"), 1.0))
            d = self.panic_discount()
            self._broadcast(SessionEvent(
                event="LP_PANIC",
                message=(f"LP panic (×{self.panic:g}): house LPs cut private "
                         f"allocations — LP units offered at about {d:.0%} "
                         "below NAV"),
                data={"mult": self.panic, "discount": round(d, 4),
                      "symbols": [pc(f).get("lp_symbol") for f in self.pc_firms()]}))

    def panic_level(self) -> float:
        """lp_panic mult mapped to [0, 1] (mult 1 = calm, 5+ = full panic)."""
        return max(0.0, min(1.0, (self.panic - 1.0) / 4.0)) if self.panic else 0.0

    def panic_discount(self) -> float:
        """The house LP's asking discount to NAV: d = 0.10 + 0.4 × panic."""
        return 0.10 + 0.4 * self.panic_level()

    def panic_sell_fraction(self) -> float:
        """The denominator effect: house LPs sell mult × 5% of their units."""
        return min(1.0, 0.05 * self.panic) if self.panic else 0.0

    def _broadcast(self, msg: Any) -> None:
        """Queue a public SessionEvent; FirmEngine.flush delivers it."""
        self._outbox.append((None, msg))

    async def deliver(self) -> None:
        """Send everything queued (called from FirmEngine.flush)."""
        if not self._outbox:
            return
        out, self._outbox = self._outbox, []
        for ws, msg in out:
            if ws is None:
                await self.s._broadcast(msg)
            else:
                await self.s._send(ws, msg)
            for fn in list(self.listeners):
                try:
                    fn(msg)
                except Exception:
                    logger.exception("private capital listener raised — ignored")

    # ── IPO exits (§20.6) ────────────────────────────────────────────

    def ipo_plan(self, firm: Firm, company: str, pct: float) -> dict[str, Any]:
        c = self.companies[company]
        h = (pc(firm).get("holdings") or {}).get(company) or {}
        p = firm.params
        per_share = c.per_share(self.s.registry.prices)
        deal_shares = max(1, int(c.shares * float(p["float_pct"])))
        fund_shares = int(_f(h.get("stake")) * c.shares)
        secondary = min(int(pct * fund_shares), deal_shares)
        lo, hi = (float(x) for x in p["ipo_range"])
        return {"per_share": per_share, "deal_shares": deal_shares,
                "fund_shares": fund_shares, "secondary": secondary,
                "range": [round(per_share * lo, 2), round(per_share * hi, 2)]}

    def _start_ipo(self, firm: Firm, r: dict) -> None:
        import exchange.ipo as ipo_mod
        company = str(r["company"])
        if not self.can_ipo(company):
            self.fe._emit(firm, "ERROR", f"{company} IPO refused: not private, "
                          "already dealing, session closed or not the primary venue",
                          {"company": company}, scope="firm")
            return
        c = self.companies[company]
        plan = self.ipo_plan(firm, company, _f(r.get("pct"), 1.0))
        p = firm.params
        anchors = {b: int(q) for b, q in (r.get("anchors") or {}).items()}
        if sum(anchors.values()) > MAX_ANCHOR_FRACTION * plan["deal_shares"]:
            self.fe._emit(firm, "ERROR",
                          f"{company} IPO refused: anchors {sum(anchors.values()):,} "
                          f"shares exceed {MAX_ANCHOR_FRACTION:.0%} of the "
                          f"{plan['deal_shares']:,}-share deal", {"company": company},
                          scope="firm")
            return
        rel = self._rel()
        open_t = rel + 1
        close_t = open_t + int(p["bookbuild_ticks"])
        list_t = close_t + int(p["listing_lag_ticks"])
        lock_days = float(p["ipo_lockup_days"])
        deal = ipo_mod.IPOOffering(
            symbol=company, name=c.name, shares=plan["deal_shares"],
            range_lo=plan["range"][0], range_hi=plan["range"][1],
            open_tick=open_t, close_tick=close_t, list_tick=list_t,
            anchors={b: (q, lock_days) for b, q in anchors.items()},
            selling_holder=firm.id, secondary_shares=plan["secondary"],
            lockup_days=lock_days, true_value=round(plan["per_share"], 2))
        self.s.ipos[company] = deal
        c.status = "ipo"
        self.ipo_deals[company] = {"firm": firm.id, "plan": plan, "pct": _f(r.get("pct"), 1.0)}
        logger.info("PRIVATE EXIT  %s IPO for %s: %d shares (%d secondary), "
                    "$%.2f–%.2f, lists t%d", company, firm.id, deal.shares,
                    deal.secondary_shares, deal.range_lo, deal.range_hi, list_t)
        self._broadcast(SessionEvent(
            event="IPO_ANNOUNCE",
            message=(f"IPO: {deal.name} ({company}) — {deal.shares:,} shares at "
                     f"${deal.range_lo:.2f}–{deal.range_hi:.2f} ({deal.secondary_shares:,} "
                     f"sold by {firm.id}); book opens t{open_t}, lists t{list_t}"),
            data={**deal.to_public(), "selling_holder": firm.id,
                  "secondary_shares": deal.secondary_shares,
                  "anchors": sorted(anchors), "lockup_days": lock_days}))
        self.fe._emit(firm, "EXIT",
                      f"{firm.id} files to take {company} public: "
                      f"{deal.secondary_shares:,} secondary shares in a "
                      f"{deal.shares:,}-share deal",
                      {"company": company, "route": "ipo", "stage": "filed",
                       "deal_shares": deal.shares,
                       "secondary_shares": deal.secondary_shares,
                       "anchors": anchors, "range": plan["range"],
                       "list_tick": list_t})

    def on_ipo_priced(self, deal: Any, sold_secondary: int, cash: float) -> None:
        """Secondary proceeds to the selling fund; its stake shrinks."""
        firm = self.fe.firms.get(deal.selling_holder)
        if firm is None:
            return
        st = pc(firm)
        holdings = st.get("holdings") or {}
        h = holdings.get(deal.symbol)
        c = self.companies.get(deal.symbol)
        fund_shares = int(_f((h or {}).get("stake")) * (c.shares if c else 1))
        frac = sold_secondary / fund_shares if fund_shares else 0.0
        realized_cost = 0.0
        if h and frac > 0:
            realized_cost = _f(h["cost"]) * frac
            for key in ("stake", "cost", "mark", "dsm"):
                h[key] = _f(h[key]) * (1.0 - frac)
            if c is not None:
                self.sold[deal.symbol] = max(0.0, self.sold.get(deal.symbol, 0.0)
                                             - sold_secondary / c.shares)
        if cash > 0:
            self.fe._move("house:ipo_buyers", "USD", cash)    # the buyers' payments
            self.fe.apply(firm, FirmAction("transfer", cash, "USD",
                                           src="house:ipo_buyers",
                                           dst=f"treasury:{firm.id}",
                                           note=f"IPO secondary proceeds {deal.symbol}"))
        st["exits"] = list(st.get("exits") or []) + [{
            "tick": int(self.s.tick), "company": deal.symbol, "route": "ipo",
            "proceeds": round(cash, 2), "cost": round(realized_cost, 2),
            "pct": round(frac, 6), "distributed": 0.0}]
        st["invested_cost"] = sum(_f(v.get("cost")) for v in holdings.values())
        self.fe._emit(firm, "EXIT",
                      f"{firm.id} sold {sold_secondary:,} {deal.symbol} in the IPO "
                      f"at ${deal.offer_price:.2f}: ${cash:,.0f} to the treasury",
                      {"company": deal.symbol, "route": "ipo", "stage": "priced",
                       "shares": sold_secondary, "offer": deal.offer_price,
                       "proceeds": round(cash, 2),
                       "anchors": {b: deal.allocations.get(b, 0)
                                   for b in deal.anchors}})
        self.fe._queue_state(firm)

    def on_ipo_listed(self, deal: Any) -> None:
        """Retained stakes → listed shares on the fund seats, locked; anchors locked."""
        c = self.companies.get(deal.symbol)
        if c is not None:
            c.status = "listed"
        tpd = max(1, int(config.TICKS_PER_DAY))
        until = int(self.s.tick) + int(round(float(deal.lockup_days) * tpd))
        sym = deal.symbol
        for firm in self.pc_firms():
            st = pc(firm)
            holdings = st.get("holdings") or {}
            h = holdings.pop(sym, None)
            if not h or c is None:
                continue
            qty = int(round(_f(h.get("stake")) * c.shares))
            seat = st.get("fund_seat") or (firm.seats[0] if firm.seats else "")
            p = self.s.portfolios.get(seat)
            if qty <= 0 or p is None:
                continue
            p.positions[sym] = p.positions.get(sym, 0) + qty
            p.avg_cost[sym] = float(deal.offer_price or 0.0)
            self.s.ipo_issued[sym] = self.s.ipo_issued.get(sym, 0) + qty
            st.setdefault("listed", {})[sym] = {"qty": qty, "until_tick": until,
                                                "seat": seat}
            st["invested_cost"] = sum(_f(v.get("cost")) for v in holdings.values())
            self.sold[sym] = 0.0
            if float(deal.lockup_days) > 0:
                self._add_lockup(seat, sym, qty, until, firm=firm.id)
            self.fe._emit(firm, "EXIT",
                          f"{firm.id}'s remaining {sym} stake is now {qty:,} listed "
                          f"shares on {seat}, locked until t{until}",
                          {"company": sym, "route": "ipo", "stage": "listed",
                           "retained_shares": qty, "seat": seat,
                           "until_tick": until})
            self.fe._queue_state(firm)
        for bot in deal.anchors:
            q = int(deal.allocations.get(bot, 0))
            if q > 0:
                days = float(deal.anchors[bot][1])
                self._add_lockup(bot, sym, q, int(self.s.tick)
                                 + int(round(days * tpd)), anchor=True)
        self.ipo_deals.pop(sym, None)

    # ── Lockups: entries on the encumbrance ledger (M22 §22.5) ───────

    @property
    def lockups(self) -> list[dict[str, Any]]:
        """M20's lockup list — {bot, symbol, qty, until_tick, expired, firm |
        anchor} — as a read-only view of the ledger's "lockup" entries."""
        return [_lockup_dict(b, sym, e)
                for b, sym, e in ledger_of(self.s).entries("lockup")]

    def _add_lockup(self, bot: str, symbol: str, qty: int, until_tick: int,
                    expired: bool = False, **meta: Any) -> None:
        ledger_of(self.s).add(bot, symbol, Encumbrance(
            qty=int(qty), reason="lockup", ref=f"lockup:{symbol}",
            until_tick=int(until_tick), expired=bool(expired), meta=dict(meta)))

    def _expire_lockups(self) -> None:
        tick = int(self.s.tick)
        due: dict[str, list[dict]] = {}
        for bot, sym, e in ledger_of(self.s).expire(tick):
            due.setdefault(sym, []).append(_lockup_dict(bot, sym, e))
        for sym, locks in due.items():
            qty = sum(int(lk["qty"]) for lk in locks)
            logger.info("LOCKUP EXPIRY  %s: %d shares free to sell", sym, qty)
            self._broadcast(SessionEvent(
                event="LOCKUP_EXPIRY",
                message=(f"{sym} lockup expired — {qty:,} shares held by "
                         f"{len(locks)} holder(s) may now be sold"),
                data={"symbol": sym, "shares": qty,
                      "holders": {lk["bot"]: int(lk["qty"]) for lk in locks},
                      "tick": tick}))

    def locked_qty(self, bot: str, symbol: str) -> tuple[int, int]:
        """(locked quantity, until tick) of `bot` in `symbol` right now."""
        tick = int(self.s.tick)
        qty, until = 0, 0
        for lk in self.lockups:
            if lk["bot"] == bot and lk["symbol"] == symbol and not lk["expired"] \
                    and tick < int(lk["until_tick"]):
                qty += int(lk["qty"])
                until = max(until, int(lk["until_tick"]))
        return qty, until

    # ── The order path (§20.6, §20.7, §20.16) ───────────────────────

    def check_order(self, team_id: str, spec: Any, symbol: str, side: str,
                    cur: int, worst_pos: int) -> ErrorMsg | None:
        if not self.active:
            return None
        if spec.asset_class == "lp_stake":
            fid = spec.params.get("firm_id")
            if fid and self.fe.seat_firm.get(team_id) == fid:
                logger.warning("FIRM AUDIT: %s tried to trade its own fund's %s",
                               team_id, symbol)
                return ErrorMsg(code="FIRM_FORBIDDEN", message=(
                    f"{team_id} is a seat of {fid}: a fund may not trade its own "
                    f"LP units ({symbol}) — no self-tender"))
            if side == "sell" and worst_pos < 0:
                return ErrorMsg(code="SHORTS_LOCKED", message=(
                    f"LP units cannot be sold short — you hold {cur} {symbol}"))
        if side != "sell" or not self.lockups:
            return None
        locked, until = self.locked_qty(team_id, symbol)
        if locked and worst_pos < locked:
            return ErrorMsg(code="LOCKUP", message=(
                f"{locked:,} {symbol} locked until tick {until:,}"))
        if worst_pos < 0:
            team = config.team_of(team_id) or team_id
            tick = int(self.s.tick)
            for lk in self.lockups:
                if lk["symbol"] == symbol and not lk["expired"] \
                        and tick < int(lk["until_tick"]) \
                        and (config.team_of(lk["bot"]) or lk["bot"]) == team:
                    return ErrorMsg(code="LOCKUP", message=(
                        f"{int(lk['qty']):,} {symbol} locked until tick "
                        f"{int(lk['until_tick']):,} — your team may not short a "
                        "locked symbol"))
        return None

    def may_reduce(self, symbol: str, team_pos: int, worst_team: int) -> bool:
        """IPO-exit shares arrive far over the equity position limit: an order
        that strictly reduces the team's exposure in one may always go."""
        if not self.active:
            return False
        c = self.companies.get(symbol)
        return (c is not None and c.status == "listed"
                and abs(worst_team) < abs(team_pos)
                and (worst_team >= 0) == (team_pos >= 0))

    def on_fill(self, bot_id: str, spec: Any, qty: int, price: float) -> None:
        """The fund seat selling its listed (post-lockup) shares: the proceeds
        go to the fund treasury (exit proceeds), the listed count falls."""
        if not self.active or qty >= 0:
            return
        firm = self.fe.firm_of(bot_id)
        if firm is None or firm.type != NAME:
            return
        rec = (pc(firm).get("listed") or {}).get(spec.symbol)
        if not rec or rec.get("seat") != bot_id or int(rec.get("qty", 0)) <= 0:
            return
        n = min(-qty, int(rec["qty"]))
        rec["qty"] = int(rec["qty"]) - n
        cash = n * price
        if cash > 0:
            self.fe.apply(firm, FirmAction("transfer", cash, "USD",
                                           src=f"seat:{bot_id}",
                                           dst=f"treasury:{firm.id}",
                                           note=f"sale of {n} listed {spec.symbol}"))
            st = pc(firm)
            st["exits"] = list(st.get("exits") or []) + [{
                "tick": int(self.s.tick), "company": spec.symbol,
                "route": "listed_sale", "proceeds": round(cash, 2), "cost": 0.0,
                "shares": n, "distributed": 0.0}]
            self.fe._emit(firm, "EXIT",
                          f"{firm.id} sold {n:,} listed {spec.symbol} at "
                          f"${price:.2f}: ${cash:,.0f} to the treasury",
                          {"company": spec.symbol, "route": "listed_sale",
                           "stage": "sold", "shares": n, "price": price,
                           "proceeds": round(cash, 2)})
            self.fe._queue_state(firm)

    # ── Period close extras and the scoring path ────────────────────

    def _period_metrics(self, firm: Firm, period: int) -> None:
        self.fe.revalue(firm)
        ctx = self.fe.context(firm)
        st = pc(firm)
        m = self.type.metrics(firm, ctx)
        st["metrics"] = m
        cum = sum(_f(cf) for _t, cf in st.get("cash_flows") or [])
        st["j_curve"] = list(st.get("j_curve") or []) + [
            [int(period), round(cum, 2), round(m["nav"], 2)]]
        prices = self.s.registry.prices
        marks = {name: c.close(prices) for name, c in self.companies.items()
                 if c.status == "private"}
        self._broadcast(SessionEvent(
            event="PRIVATE_MARKS",
            message=f"Private company marks at the period close ({len(marks)})",
            data={"companies": {n: self.companies[n].public() for n in marks},
                  "tick": int(self.s.tick)}))
        self.fe._queue_state(firm)

    def on_snapshot(self, firm: Firm) -> None:
        if not self.active or firm.type != NAME or firm.units <= 0:
            return
        ctx = self.fe.context(firm)
        parts = self.type.nav_parts(firm, ctx)
        eq = firm.balance_sheet.equity
        rep = parts["stakes_reported"]
        dsm = (eq - rep + parts["stakes_desmoothed"]) / firm.units
        model = (eq - rep + parts["stakes_model"]) / firm.units
        st = pc(firm)
        path = st.setdefault("score_nav", [])
        path.append([int(self.s.tick), round(dsm, 8), round(model, 8)])
        del path[:-PATH_MAX]
        units = _f(st.get("lp_units"))
        if units > 0:
            nav_path = st.setdefault("nav_path", [])
            nav_path.append([int(self.s.tick), round(parts["nav"] / units, 4),
                             round(parts["nav_model"] / units, 4),
                             round(parts["nav_desmoothed"] / units, 4)])
            del nav_path[:-NAV_PATH_MAX]

    # ── MarketData.private and persistence ──────────────────────────

    def public_companies(self) -> dict[str, dict]:
        return {n: c.public() for n, c in self.companies.items()}

    def to_dict(self) -> dict[str, Any]:
        if not self.companies and not self.lockups:
            return {}
        return {"companies": {n: c.to_dict() for n, c in self.companies.items()},
                "sold": {k: round(v, 10) for k, v in self.sold.items()},
                "lockups": [dict(lk) for lk in self.lockups],
                "defaults": dict(self.defaults)}

    def restore(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        for n, cr in (raw.get("companies") or {}).items():
            try:
                self.companies[str(n)] = private_cos.Company.from_dict(cr)
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Season restore: dropping private company %s (%s)", n, exc)
        self.sold.update({str(k): float(v) for k, v in (raw.get("sold") or {}).items()})
        ledger_of(self.s).clear("lockup")
        for lk in raw.get("lockups") or []:
            if not isinstance(lk, dict):
                continue
            meta = {k: v for k, v in lk.items()
                    if k not in ("bot", "symbol", "qty", "until_tick", "expired")}
            self._add_lockup(str(lk.get("bot", "")), str(lk.get("symbol", "")),
                             int(lk.get("qty", 0) or 0), int(lk.get("until_tick", 0) or 0),
                             expired=bool(lk.get("expired", False)), **meta)
        self.defaults.update({str(k): float(v)
                              for k, v in (raw.get("defaults") or {}).items()})


def _lockup_dict(bot: str, symbol: str, e: Encumbrance) -> dict[str, Any]:
    """One ledger lockup in M20's dict form (season file, LOCKUP_EXPIRY)."""
    return {"bot": bot, "symbol": symbol, "qty": int(e.qty),
            "until_tick": int(e.until_tick or 0), "expired": bool(e.expired),
            **e.meta}
