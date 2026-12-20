"""
exchange/firm_types/private_capital.py — the `private_capital` firm type
(M20, docs/MULTI_ASSET_IMPLEMENTATION.md §20.2–§20.8).

A closed-end fund. House LPs commit capital at incorporation; the fund calls
it pro rata to LP units, invests it in private companies that do not trade
(exchange/firm_types/private_cos.py), marks them by appraisal once a period
(smoothed, §20.4), exits by trade sale or IPO (anchored, locked up, §20.6)
and distributes the proceeds through the European carry waterfall (§20.8).
The LP interests trade on the CLOB as `LP_<FIRM>` (§20.7) and the unfunded
commitment travels with the unit.

Hooks are pure (§17.1): they return FirmActions — every money movement a
double entry — plus `set_state`. What they cannot express (listing the LP
symbol, crediting / cancelling LP units in portfolios, building an IPO,
charging a call to a student holder's seat) is queued as a REQUEST in
`firm.state["pc"]["requests"]`, which the server-side extension
(exchange/firm_types/pc_engine.py) drains on the engine's next flush.

Instructions (seats): allocate, invest {company, amount}, call {amount},
exit {company, route: "trade_sale" | "ipo", pct, anchors?, premium?},
distribute {amount}. House only: fund_call {call_id?} (an LP paying a call
early — at the due tick the house pays anyway unless an `lp_default` event
says it will not), commit {amount, lp?} (fundraising).

Accounting (decided here, §20 leaves it open): the whole fund is the firm.
Called capital issues firm NAV units at NAV and distributions to LPs redeem
them, so flows are not returns; fees and carry move cash from the treasury
to `mgmt:<firm>` (the GP), which stays inside firm equity. The firm is
therefore scored on the fund's GROSS investment performance — on the
DESMOOTHED path ending at the model value (§20.4), so smoothing buys no
Sharpe.
"""

from __future__ import annotations

import math
from typing import Any

from exchange.firms import (BalanceSheet, Firm, FirmAction, FirmContext,
                            FirmError, FirmTypeBase, generic_sheet)
from exchange.firm_types import pc_math
from exchange.firm_types.waterfall import (WaterfallState, WaterfallTerms,
                                           waterfall)

NAME = "private_capital"
FLAG = "private_capital_enabled"
EXT = "private_capital"          # FirmContext.ext key of the server extension

#: §20.2 terms (plus the knobs this implementation adds, marked *).
DEFAULT_TERMS: dict[str, Any] = {
    "commitments": {},                 # {house LP bot id: amount}
    "mgmt_fee": 0.02,                  # per fund-year: committed, then invested cost
    "investment_period_periods": 4,
    "fund_year_days": 10,              # day-clock days per fund "year"
    "pref_rate": 0.08,
    "carry": 0.20,
    "catch_up": 1.00,
    "appraisal_alpha": 0.30,
    "lockup": True,                    # LPs cannot redeem (no `redeem` action)
    "call_notice_ticks": 40,
    "lp_unit_size": 10_000.0,          # * LP_UNITS = commitments / this
    "cash_rate": 0.04,                 # * annual rate on uninvested called cash
    "float_pct": 0.25,                 # * IPO: deal shares = shares × float_pct
    "ipo_range": [0.85, 1.05],         # * IPO range × model value per share
    "bookbuild_ticks": 200,            # * IPO book open this long
    "listing_lag_ticks": 20,           # * pricing → listing
    "ipo_lockup_days": 2.0,            # * lockup on retained shares and anchors
    "control_premium": 0.10,           # * trade-sale premium default
    "fund_seat": "",                   # * seat that holds listed shares ("" = first trader)
}
_NUM_TERMS = ("mgmt_fee", "investment_period_periods", "fund_year_days",
              "pref_rate", "carry", "catch_up", "appraisal_alpha",
              "call_notice_ticks", "lp_unit_size", "cash_rate", "float_pct",
              "bookbuild_ticks", "listing_lag_ticks", "ipo_lockup_days",
              "control_premium")
EPS = 1e-6


def lp_symbol(firm_id: str) -> str:
    """The CLOB symbol of a fund's LP units: LP_<FIRM> (upper case)."""
    return "LP_" + firm_id.upper()


def pc(firm: Firm) -> dict[str, Any]:
    """The fund's private-capital state block (created on first use)."""
    return firm.state.setdefault("pc", {})


def _f(x: Any, default: float = 0.0) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(v) or math.isinf(v) else v


def _amount(params: dict, key: str = "amount") -> float:
    try:
        amount = float(params.get(key))
    except (TypeError, ValueError):
        raise FirmError("FIRM_BAD_INSTRUCTION", f"{key} must be a number")
    if not (amount > 0) or math.isinf(amount):
        raise FirmError("FIRM_BAD_INSTRUCTION", f"{key} must be > 0")
    return amount


def _patch(firm: Firm, changes: dict[str, Any] | None = None,
           reqs: list[dict] | None = None) -> FirmAction:
    """THE one set_state action of a hook: the pc block with `changes`
    applied and `reqs` appended to its server-side request queue (drained by
    pc_engine). One per hook, because each snapshots the block it replaces."""
    st = pc(firm)
    return FirmAction("set_state", data={"pc": {
        **st, **(changes or {}),
        "requests": list(st.get("requests") or []) + list(reqs or [])}})


def paid_in_changes(firm: Firm, amount: float, t: float,
                    changes: dict[str, Any]) -> dict[str, Any]:
    """Record `amount` of called capital received at fund-year `t` into
    `changes` (called total, LP cash flows, the waterfall's call list)."""
    st = pc(firm)
    wf = WaterfallState.from_dict(changes.get("waterfall", st.get("waterfall")))
    wf.calls.append((float(amount), float(t)))
    changes["waterfall"] = wf.to_dict()
    changes["called"] = _f(changes.get("called", st.get("called"))) + amount
    changes["cash_flows"] = list(changes.get("cash_flows", st.get("cash_flows")) or []) \
        + [[round(t, 8), -round(amount, 6)]]
    return changes


class PrivateCapitalFirm(FirmTypeBase):
    """M20's firm type: a closed-end private capital fund."""

    name = NAME
    flag = FLAG                        # incorporation needs this scenario flag
    instructions = frozenset({"allocate", "invest", "call", "exit", "distribute"})
    house_instructions = frozenset({"fund_call", "commit"})

    # ── Terms ──────────────────────────────────────────────────────

    def validate_params(self, params: dict) -> dict:
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        # `companies` in firms.types.private_capital is the venue's company
        # table (pc_engine), not a fund term.
        params = {k: v for k, v in params.items() if k != "companies"}
        out = {**DEFAULT_TERMS, **params}
        unknown = set(params) - set(DEFAULT_TERMS)
        if unknown:
            raise ValueError(f"unknown private_capital terms {sorted(unknown)}")
        for key in _NUM_TERMS:
            v = out[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                raise ValueError(f"{key} must be a number >= 0")
        if not 0 < out["appraisal_alpha"] <= 1:
            raise ValueError("appraisal_alpha must be in (0, 1]")
        if not 0 <= out["carry"] < 1:
            raise ValueError("carry must be in [0, 1)")
        if not 0 <= out["catch_up"] <= 1:
            raise ValueError("catch_up must be in [0, 1]")
        if out["fund_year_days"] <= 0 or out["lp_unit_size"] <= 0:
            raise ValueError("fund_year_days and lp_unit_size must be > 0")
        if not 0 < out["float_pct"] <= 1:
            raise ValueError("float_pct must be in (0, 1]")
        rng = out["ipo_range"]
        if (not isinstance(rng, (list, tuple)) or len(rng) != 2
                or not 0 < float(rng[0]) <= float(rng[1])):
            raise ValueError("ipo_range must be [lo, hi] with 0 < lo <= hi")
        com = out["commitments"]
        if not isinstance(com, dict) or any(
                not isinstance(k, str) or isinstance(v, bool)
                or not isinstance(v, (int, float)) or v < 0 for k, v in com.items()):
            raise ValueError("commitments must map an LP id to an amount >= 0")
        out["commitments"] = {str(k): float(v) for k, v in com.items()}
        out["investment_period_periods"] = int(out["investment_period_periods"])
        out["call_notice_ticks"] = int(out["call_notice_ticks"])
        out["lockup"] = bool(out["lockup"])
        return out

    def fee_schedule(self, firm: Firm, ctx: FirmContext) -> dict[str, float]:
        p = firm.params
        return {"mgmt_fee": float(p["mgmt_fee"]), "carry": float(p["carry"]),
                "pref_rate": float(p["pref_rate"]),
                "catch_up": float(p["catch_up"])}

    def terms(self, firm: Firm) -> WaterfallTerms:
        p = firm.params
        return WaterfallTerms(pref_rate=float(p["pref_rate"]),
                              carry=float(p["carry"]),
                              catch_up=float(p["catch_up"]))

    # ── Incorporation ──────────────────────────────────────────────

    def initial_state(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        p = firm.params
        commitments = dict(p.get("commitments") or {})
        committed = sum(commitments.values())
        size = float(p["lp_unit_size"])
        per_lp = {lp: int(round(amt / size)) for lp, amt in commitments.items()}
        units = float(sum(per_lp.values()))
        seat = p.get("fund_seat") or next(
            (b for b in firm.seats if ctx.seat_view(b).role == "trader"),
            firm.seats[0] if firm.seats else "")
        block = {
            "lp_symbol": lp_symbol(firm.id), "lp_units": units,
            "lp_units0": units, "commitments": commitments,
            "committed": committed, "uncalled": committed, "called": 0.0,
            "distributed_lp": 0.0, "carry_paid": 0.0, "fees_paid": 0.0,
            "accrued_fees": 0.0, "interest": 0.0, "holdings": {},
            "calls": [], "excused": [], "defaults": {},
            "waterfall": WaterfallState().to_dict(), "ledger": [],
            "cash_flows": [], "j_curve": [], "listed": {}, "exits": [],
            "fund_seat": seat, "start_day": int(ctx.day), "next_call": 1,
            "metrics": {}, "nav_path": [], "score_nav": [],
            "requests": [{"op": "list_lp"}] + [
                {"op": "credit_units", "holder": lp, "units": n}
                for lp, n in per_lp.items() if n > 0],
        }
        return [FirmAction("set_state", data={"pc": block})]

    # ── Time ───────────────────────────────────────────────────────

    def years(self, firm: Firm, ctx: FirmContext) -> float:
        """Fund-years since incorporation on the day clock (§20.2)."""
        ext = ctx.ext.get(EXT) if ctx.ext else None
        now = ext.fund_days() if ext is not None else float(ctx.day)
        start = float(pc(firm).get("start_day", 0))
        return max(0.0, (now - start) / float(firm.params["fund_year_days"]))

    def in_investment_period(self, firm: Firm) -> bool:
        return firm.period < int(firm.params["investment_period_periods"])

    # ── NAV figures ────────────────────────────────────────────────

    @staticmethod
    def company_value(ctx: FirmContext, company: str) -> float:
        """V_t, the whole company's model value (registry price × shares)."""
        ext = ctx.ext.get(EXT) if ctx.ext else None
        if ext is not None:
            return ext.company_value(company)
        return 0.0

    def nav_parts(self, firm: Firm, ctx: FirmContext) -> dict[str, float]:
        """LP-facing NAV pieces: reported (appraisal), model, desmoothed."""
        st = pc(firm)
        rep = model = dsm = 0.0
        for name, h in (st.get("holdings") or {}).items():
            rep += _f(h.get("mark"))
            dsm += _f(h.get("dsm"))
            model += _f(h.get("stake")) * self.company_value(ctx, name)
        listed = 0.0
        for sym, rec in (st.get("listed") or {}).items():
            listed += _f(rec.get("qty")) * _f(ctx.marks.get(sym))
        treasury = sum(_f(a) * ctx.rate_to_base(c)
                       for c, a in firm.treasury_by_ccy.items())
        accrued = _f(st.get("accrued_fees"))
        # M27 §27.6: a subscription line drawn (principal + interest) is debt.
        line = _f((firm.state.get("sub_line") or {}).get("outstanding"))
        base = treasury + listed - accrued - line
        return {"stakes_reported": rep, "stakes_model": model,
                "stakes_desmoothed": dsm, "listed": listed,
                "treasury": treasury, "accrued_fees": accrued,
                "nav": rep + base, "nav_model": model + base,
                "nav_desmoothed": dsm + base}

    def lp_nav_per_unit(self, firm: Firm, ctx: FirmContext) -> float:
        units = _f(pc(firm).get("lp_units"))
        return self.nav_parts(firm, ctx)["nav"] / units if units > 0 else 0.0

    def revalue(self, firm: Firm, ctx: FirmContext) -> BalanceSheet:
        sheet = generic_sheet(firm, ctx)
        parts = self.nav_parts(firm, ctx)
        listed = parts["listed"]
        if listed:
            sheet.assets["seats"] = max(0.0, sheet.assets.get("seats", 0.0) - listed)
            sheet.assets["listed"] = listed
        sheet.assets["stakes"] = parts["stakes_reported"]
        mgmt = sum(_f(v) for v in (firm.state.get("mgmt_by_ccy") or {}).values())
        if mgmt:
            sheet.assets["gp_income"] = mgmt
        sheet.liabilities["accrued_fees"] = parts["accrued_fees"]
        line = _f((firm.state.get("sub_line") or {}).get("outstanding"))
        if line:
            sheet.liabilities["sub_line"] = line           # M27 §27.6
        return sheet

    def aum(self, firm: Firm, ctx: FirmContext) -> float:
        """NAV + uncalled commitments (§17.6)."""
        return self.nav_parts(firm, ctx)["nav"] + _f(pc(firm).get("uncalled"))

    def extra(self, firm: Firm, ctx: FirmContext) -> dict[str, Any]:
        st = pc(firm)
        parts = self.nav_parts(firm, ctx)
        units = _f(st.get("lp_units"))
        companies = {}
        for name, h in (st.get("holdings") or {}).items():
            v = self.company_value(ctx, name)
            companies[name] = {
                "stake": round(_f(h.get("stake")), 8), "cost": round(_f(h.get("cost")), 2),
                "mark": round(_f(h.get("mark")), 2),
                "V_model": round(_f(h.get("stake")) * v, 2),
                "desmoothed": round(_f(h.get("dsm")), 2),
                "last_appraisal": h.get("last_appraisal")}
        m = st.get("metrics") or {}
        return {
            "companies": companies, "commitments": dict(st.get("commitments") or {}),
            "committed": round(_f(st.get("committed")), 2),
            "called": round(_f(st.get("called")), 2),
            "uncalled": round(_f(st.get("uncalled")), 2),
            "distributed": round(_f(st.get("distributed_lp")), 2),
            "carry_paid": round(_f(st.get("carry_paid")), 2),
            "fees_paid": round(_f(st.get("fees_paid")), 2),
            "dpi": m.get("dpi", 0.0), "rvpi": m.get("rvpi", 0.0),
            "tvpi": m.get("tvpi", 0.0), "irr": m.get("irr"),
            "j_curve": list(st.get("j_curve") or []),
            "lp_symbol": st.get("lp_symbol"), "lp_units": round(units, 6),
            "nav_reported": round(parts["nav"], 2),
            "nav_model": round(parts["nav_model"], 2),
            "nav_desmoothed": round(parts["nav_desmoothed"], 2),
            "nav_per_lp_unit": round(parts["nav"] / units, 6) if units > 0 else 0.0,
            "uncalled_per_unit": round(self.uncalled_per_unit(firm), 6),
            "nav_path": list(st.get("nav_path") or [])[-60:],
            "open_calls": [{k: c[k] for k in ("id", "amount", "due_tick", "status")}
                           for c in st.get("calls") or [] if c.get("status") == "open"],
            "waterfall_ledger": list(st.get("ledger") or [])[-12:],
            "listed": dict(st.get("listed") or {}),
            "investment_period": self.in_investment_period(firm),
            "fund_seat": st.get("fund_seat"),
            "fund_years": round(self.years(firm, ctx), 6),
            # M27 §27.6: the subscription line (only once one is offered).
            **({"sub_line": dict((firm.state.get("sub_line") or {}).get("summary") or {})}
               if firm.state.get("sub_line") else {}),
        }

    def uncalled_per_unit(self, firm: Firm) -> float:
        st = pc(firm)
        live = _f(st.get("lp_units")) - _f(st.get("excused_units"))
        return _f(st.get("uncalled")) / live if live > EPS else 0.0

    # ── Instructions ────────────────────────────────────────────────

    def on_instruction(self, firm: Firm, sender: str, action: str, params: dict,
                       ctx: FirmContext) -> list[FirmAction]:
        fn = {"invest": self._invest, "call": self._call, "exit": self._exit,
              "distribute": self._distribute, "fund_call": self._fund_call,
              "commit": self._commit}.get(action)
        if fn is None:
            raise FirmError("FIRM_UNKNOWN_ACTION", f"no {action!r} for a PC fund")
        return fn(firm, sender, dict(params or {}), ctx)

    def _treasury(self, firm: Firm) -> float:
        return _f(firm.treasury_by_ccy.get("USD"))

    def _invest(self, firm: Firm, sender: str, params: dict,
                ctx: FirmContext) -> list[FirmAction]:
        company = str(params.get("company") or "")
        amount = _amount(params)
        ext = ctx.ext.get(EXT)
        if ext is None or not ext.is_private(company):
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"{company!r} is not a private company open to investment")
        if not self.in_investment_period(firm):
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"{firm.id}'s investment period ended after period "
                            f"{int(firm.params['investment_period_periods'])} — "
                            "no new deals")
        cash = self._treasury(firm)
        if amount > cash + EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"treasury holds ${cash:,.2f} — call capital before "
                            f"investing ${amount:,.2f} (no overdraft)")
        price = ext.entry_value(company)          # V at entry (deal multiple or model)
        if price <= 0:
            raise FirmError("FIRM_BAD_INSTRUCTION", f"{company} has no value yet")
        deal_room = ext.deal_room(company)
        if deal_room is not None and amount > deal_room + EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"the {company} deal has ${deal_room:,.2f} left")
        frac = amount / price
        if frac > ext.available_fraction(company) + 1e-12:
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"only {ext.available_fraction(company):.4%} of "
                            f"{company} is left to buy")
        st = pc(firm)
        holdings = {k: dict(v) for k, v in (st.get("holdings") or {}).items()}
        h = holdings.setdefault(company, {"stake": 0.0, "cost": 0.0, "mark": 0.0,
                                          "dsm": 0.0, "rstar_prev": 0.0,
                                          "last_appraisal": None})
        h["stake"] = _f(h["stake"]) + frac
        h["cost"] = _f(h["cost"]) + amount
        h["mark"] = _f(h["mark"]) + amount          # mark_0 = cost
        h["dsm"] = _f(h["dsm"]) + amount
        h["entry_tick"] = h.get("entry_tick", ctx.tick)
        invested = sum(_f(v["cost"]) for v in holdings.values())
        return [
            FirmAction("transfer", amount, "USD", src=f"treasury:{firm.id}",
                       dst="house:private_market",
                       note=f"invest {company} {frac:.6%} at V ${price:,.0f}"),
            _patch(firm, {"holdings": holdings, "invested_cost": invested},
                   [{"op": "invested", "company": company, "amount": amount,
                     "fraction": frac}]),
            FirmAction("event", data={"event": "INVESTMENT", "data": {
                "company": company, "amount": round(amount, 2),
                "fraction": round(frac, 8), "entry_value": round(price, 2),
                "by": sender}},
                note=f"{firm.id} invested ${amount:,.0f} in {company} "
                     f"({frac:.4%} at V ${price:,.0f})"),
        ]

    def _call(self, firm: Firm, sender: str, params: dict,
              ctx: FirmContext) -> list[FirmAction]:
        amount = _amount(params)
        st = pc(firm)
        uncalled = _f(st.get("uncalled"))
        if amount > uncalled + EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"only ${uncalled:,.2f} of commitments is uncalled")
        ext = ctx.ext.get(EXT)
        holders = ext.holders(firm) if ext is not None else {}
        excused = set(st.get("excused") or [])
        live = {h: u for h, u in holders.items() if u > EPS and h not in excused}
        total = sum(live.values())
        if total <= EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION", "no LP unit carries a commitment")
        shares = {h: amount * u / total for h, u in live.items()}
        cid = int(st.get("next_call", 1))
        due = ctx.tick + int(firm.params["call_notice_ticks"])
        call = {"id": cid, "amount": amount, "tick": ctx.tick, "due_tick": due,
                "shares": shares, "paid": {}, "status": "open",
                "t": round(self.years(firm, ctx), 8)}
        per_lp = {h: round(v, 2) for h, v in shares.items()}
        return [
            _patch(firm, {"calls": list(st.get("calls") or []) + [call],
                          "uncalled": uncalled - amount, "next_call": cid + 1},
                   [{"op": "notify_call", "call_id": cid}]),
            FirmAction("event", data={"event": "CAPITAL_CALL", "data": {
                "call_id": cid, "amount": round(amount, 2), "per_lp": per_lp,
                "due_tick": due, "by": sender}},
                note=f"{firm.id} calls ${amount:,.0f} from {len(shares)} LP "
                     f"holder(s), due t{due}"),
        ]

    def _fund_call(self, firm: Firm, sender: str, params: dict,
                   ctx: FirmContext) -> list[FirmAction]:
        """A house LP pays its share of the open call(s)."""
        st = pc(firm)
        want = params.get("call_id")
        acts: list[FirmAction] = []
        calls = [dict(c) for c in st.get("calls") or []]
        changes: dict[str, Any] = {}
        t = self.years(firm, ctx)
        paid_any = 0.0
        for c in calls:
            if c.get("status") != "open" or (want is not None and int(want) != c["id"]):
                continue
            owed = _f(c["shares"].get(sender)) - _f(c["paid"].get(sender))
            if owed <= EPS:
                continue
            c["paid"] = {**c["paid"], sender: _f(c["paid"].get(sender)) + owed}
            paid_any += owed
            acts.append(self.receive_call(firm, ctx, f"house:{sender}", owed, c["id"]))
            paid_in_changes(firm, owed, t, changes)
        if paid_any <= 0:
            raise FirmError("FIRM_BAD_INSTRUCTION", f"{sender} owes nothing on "
                            f"{firm.id}'s open calls")
        changes["calls"] = calls
        return [_patch(firm, changes)] + acts

    @staticmethod
    def nav_per_unit(firm: Firm, ctx: FirmContext) -> float:
        """The firm's NAV per unit now (fresh from the extension when it is
        there), the price at which a flow issues or redeems units."""
        ext = ctx.ext.get(EXT) if ctx.ext else None
        if ext is not None:
            return ext.firm_nav_per_unit(firm)
        return firm.balance_sheet.equity / firm.units if firm.units > 0 else 100.0

    def receive_call(self, firm: Firm, ctx: FirmContext, src: str, amount: float,
                     call_id: int) -> FirmAction:
        """Cash in for a call: issue firm NAV units at NAV (flow-neutral)."""
        nav = self.nav_per_unit(firm, ctx)
        units = amount / nav if nav > 0 else 0.0
        return FirmAction("issue_units", amount, "USD", src=src,
                          dst=f"treasury:{firm.id}", data={"units": units},
                          note=f"capital call {call_id} paid by {src}")

    def _commit(self, firm: Firm, sender: str, params: dict,
                ctx: FirmContext) -> list[FirmAction]:
        """Fundraising: a house LP raises (or adds) its commitment."""
        amount = _amount(params)
        lp = str(params.get("lp") or sender)
        st = pc(firm)
        com = dict(st.get("commitments") or {})
        com[lp] = _f(com.get(lp)) + amount
        units = int(round(amount / float(firm.params["lp_unit_size"])))
        return [_patch(firm, {"commitments": com,
                              "committed": _f(st.get("committed")) + amount,
                              "uncalled": _f(st.get("uncalled")) + amount,
                              "lp_units": _f(st.get("lp_units")) + units},
                       [{"op": "credit_units", "holder": lp, "units": units}])]

    def _exit(self, firm: Firm, sender: str, params: dict,
              ctx: FirmContext) -> list[FirmAction]:
        company = str(params.get("company") or "")
        st = pc(firm)
        h = (st.get("holdings") or {}).get(company)
        if not h or _f(h.get("stake")) <= 0:
            raise FirmError("FIRM_BAD_INSTRUCTION", f"{firm.id} holds no {company}")
        ext = ctx.ext.get(EXT)
        offer = ext.exit_offer(company) if ext is not None else {}
        route = str(params.get("route") or offer.get("route") or "trade_sale")
        pct = _f(params.get("pct", offer.get("pct", 1.0)), 1.0)
        if not 0 < pct <= 1:
            raise FirmError("FIRM_BAD_INSTRUCTION", "pct must be in (0, 1]")
        if route == "trade_sale":
            premium = _f(params.get("premium", offer.get(
                "premium", firm.params["control_premium"])))
            v = self.company_value(ctx, company)
            frac = _f(h["stake"]) * pct
            cash = frac * v * (1.0 + premium)
            holdings = {k: dict(x) for k, x in (st.get("holdings") or {}).items()}
            hh = holdings[company]
            realized_cost = _f(hh["cost"]) * pct
            for key in ("stake", "cost", "mark", "dsm"):
                hh[key] = _f(hh[key]) * (1.0 - pct)
            if hh["stake"] <= 1e-12:
                holdings.pop(company)
            exits = list(st.get("exits") or []) + [{
                "tick": ctx.tick, "company": company, "route": route,
                "proceeds": round(cash, 2), "cost": round(realized_cost, 2),
                "pct": pct, "distributed": 0.0}]
            return [
                FirmAction("transfer", cash, "USD", src="house:private_market",
                           dst=f"treasury:{firm.id}",
                           note=f"trade sale {pct:.0%} of {company} "
                                f"(+{premium:.0%} control premium)"),
                _patch(firm, {"holdings": holdings, "exits": exits,
                              "invested_cost": sum(_f(v["cost"])
                                                   for v in holdings.values())},
                       [{"op": "sold", "company": company, "fraction": frac}]),
                FirmAction("event", data={"event": "EXIT", "data": {
                    "company": company, "route": route, "pct": pct,
                    "proceeds": round(cash, 2), "premium": premium, "by": sender}},
                    note=f"{firm.id} sold {pct:.0%} of its {company} stake for "
                         f"${cash:,.0f}"),
            ]
        if route != "ipo":
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            "route must be 'trade_sale' or 'ipo'")
        if ext is None or not ext.can_ipo(company):
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"{company} cannot go public now (already in a deal "
                            "or listed)")
        anchors = params.get("anchors") or {}
        if not isinstance(anchors, dict) or any(
                isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0
                for v in anchors.values()):
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            "anchors must map a bot id to a share count > 0")
        for bot in anchors:
            if bot in firm.seats:
                raise FirmError("FIRM_BAD_INSTRUCTION",
                                f"{bot} is your own seat — an anchor is an outside "
                                "investor")
        from exchange.ipo import MAX_ANCHOR_FRACTION
        plan = ext.ipo_plan(firm, company, pct)
        if sum(anchors.values()) > MAX_ANCHOR_FRACTION * plan["deal_shares"]:
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"anchors take {sum(anchors.values()):,} shares — at most "
                            f"{MAX_ANCHOR_FRACTION:.0%} of the {plan['deal_shares']:,}"
                            "-share deal")
        if plan["secondary"] <= 0:
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"{firm.id}'s {company} stake is too small to sell in an IPO")
        return [_patch(firm, None, [{
            "op": "ipo", "company": company, "pct": pct,
            "anchors": {str(k): int(v) for k, v in anchors.items()},
            "by": sender}])]

    def _distribute(self, firm: Firm, sender: str, params: dict,
                    ctx: FirmContext) -> list[FirmAction]:
        amount = _amount(params)
        st = pc(firm)
        free = self._treasury(firm) - _f(st.get("accrued_fees"))
        if amount > free + EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"treasury has ${max(0.0, free):,.2f} free to distribute")
        ext = ctx.ext.get(EXT)
        holders = ext.holders(firm) if ext is not None else {}
        total_units = sum(u for u in holders.values() if u > EPS)
        if total_units <= EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION", "no LP unit holder to pay")
        now = self.years(firm, ctx)
        wf = WaterfallState.from_dict(st.get("waterfall"))
        to_lp, to_gp, wf2, tiers = waterfall(amount, wf, self.terms(firm), now)
        acts: list[FirmAction] = []
        nav = self.nav_per_unit(firm, ctx)
        paid: dict[str, float] = {}
        for holder, units in sorted(holders.items()):
            if units <= EPS:
                continue
            share = to_lp * units / total_units
            if share <= EPS:
                continue
            paid[holder] = round(share, 2)
            dst = (f"house:{holder}" if ext is not None and ext.is_house(holder)
                   else f"seat:{holder}")
            acts.append(FirmAction(
                "redeem_units", share, "USD", src=f"treasury:{firm.id}", dst=dst,
                data={"units": share / nav if nav > 0 else 0.0},
                note=f"distribution to LP holder {holder}"))
        if to_gp > EPS:
            acts.append(FirmAction("transfer", to_gp, "USD",
                                   src=f"treasury:{firm.id}", dst=f"mgmt:{firm.id}",
                                   note="carried interest"))
        flows = list(st.get("cash_flows") or []) + [[round(now, 8), round(to_lp, 6)]]
        ledger = list(st.get("ledger") or []) + [{
            "tick": ctx.tick, "t": round(now, 6), "amount": round(amount, 2),
            "to_lp": round(to_lp, 2), "to_gp": round(to_gp, 2), "tiers": tiers}]
        exits = [dict(e) for e in st.get("exits") or []]
        left = to_lp + to_gp
        for e in exits:                     # oldest exit proceeds first
            room = _f(e.get("proceeds")) - _f(e.get("distributed"))
            take = min(room, left)
            if take > 0:
                e["distributed"] = round(_f(e.get("distributed")) + take, 2)
                left -= take
        acts.insert(0, _patch(firm, {
            "waterfall": wf2.to_dict(), "ledger": ledger[-200:],
            "cash_flows": flows,
            "distributed_lp": _f(st.get("distributed_lp")) + to_lp,
            "carry_paid": _f(st.get("carry_paid")) + to_gp, "exits": exits}))
        acts.append(FirmAction("event", data={"event": "DISTRIBUTION", "data": {
            "amount": round(amount, 2), "to_lp": round(to_lp, 2),
            "to_gp": round(to_gp, 2), "tiers": tiers, "paid": paid,
            "t": round(now, 6), "by": sender}},
            note=f"{firm.id} distributed ${amount:,.0f}: LPs ${to_lp:,.0f}, "
                 f"GP carry ${to_gp:,.0f}"))
        if to_gp > EPS:
            acts.append(FirmAction("event", data={"event": "CARRY", "data": {
                "amount": round(to_gp, 2), "tiers": tiers}},
                note=f"{firm.id} GP carried interest ${to_gp:,.0f}"))
        return acts

    # ── The period close: appraisal, fees, interest, metrics ────────

    def on_period_close(self, firm: Firm, period: int,
                        ctx: FirmContext) -> list[FirmAction]:
        st = pc(firm)
        p = firm.params
        alpha = float(p["appraisal_alpha"])
        acts: list[FirmAction] = []
        holdings = {k: dict(v) for k, v in (st.get("holdings") or {}).items()}
        marks = {}
        for name, h in holdings.items():
            stake = _f(h.get("stake"))
            if stake <= 0:
                continue
            v_t = stake * self.company_value(ctx, name)
            old = _f(h.get("mark"))
            new = pc_math.appraise(old, v_t, alpha)
            r_star = new / old - 1.0 if old > 0 else 0.0
            r = (r_star - (1.0 - alpha) * _f(h.get("rstar_prev"))) / alpha
            h["dsm"] = _f(h.get("dsm")) * (1.0 + r)
            h["mark"] = new
            h["rstar_prev"] = r_star
            h["last_appraisal"] = ctx.tick
            marks[name] = {"model": round(v_t, 2), "mark": round(new, 2),
                           "previous": round(old, 2),
                           "desmoothed": round(h["dsm"], 2),
                           "r_reported": round(r_star, 8),
                           "r_desmoothed": round(r, 8)}
        # Management fee on committed capital in the investment period, then
        # on invested cost; paid from the treasury, the rest accrued.
        period_days = float((ctx.block or {}).get("period_days", 2) or 2)
        frac_year = period_days / float(p["fund_year_days"])
        in_ip = firm.period < int(p["investment_period_periods"])
        invested = sum(_f(v.get("cost")) for v in holdings.values())
        base = _f(st.get("committed")) if in_ip else invested
        fee = float(p["mgmt_fee"]) * base * frac_year
        due = fee + _f(st.get("accrued_fees"))
        cash = self._treasury(firm)
        pay = min(due, max(0.0, cash))
        if pay > EPS:
            acts.append(FirmAction("fee", pay, "USD", src=f"treasury:{firm.id}",
                                   dst=f"mgmt:{firm.id}",
                                   note=f"management fee period {period} "
                                        f"({p['mgmt_fee']:.1%} on "
                                        f"{'committed' if in_ip else 'invested'})"))
        accrued = max(0.0, due - pay)
        # Uninvested called cash earns the cash rate.
        interest = max(0.0, cash - pay) * float(p["cash_rate"]) * period_days / 252.0
        if interest > EPS:
            acts.append(FirmAction("interest", interest, "USD",
                                   src="house:money_market",
                                   dst=f"treasury:{firm.id}",
                                   note="cash rate on uninvested called capital"))
        acts.append(_patch(firm, {
            "holdings": holdings, "accrued_fees": accrued,
            "fees_paid": _f(st.get("fees_paid")) + pay,
            "interest": _f(st.get("interest")) + interest,
            "invested_cost": invested,
            "last_fee": {"period": period, "fee": round(fee, 2),
                         "paid": round(pay, 2), "base": round(base, 2)}},
            [{"op": "period_metrics", "period": period}]))
        if marks:
            acts.append(FirmAction("event", data={"event": "NAV_MARK", "data": {
                "period": period, "alpha": alpha, "companies": marks}},
                note=f"{firm.id} appraisal, period {period}: "
                     + ", ".join(f"{k} {v['previous']:,.0f} → {v['mark']:,.0f} "
                                 f"(model {v['model']:,.0f})"
                                 for k, v in marks.items())))
        if pay > EPS:
            acts.append(FirmAction("event", data={"event": "FEE", "data": {
                "period": period, "fee": round(fee, 2), "paid": round(pay, 2),
                "accrued": round(accrued, 2), "base": round(base, 2)}},
                note=f"{firm.id} management fee ${pay:,.0f}"))
        return acts

    def metrics(self, firm: Firm, ctx: FirmContext) -> dict[str, Any]:
        """DPI / RVPI / TVPI / IRR on LP cash flows (fund-years)."""
        st = pc(firm)
        flows = [(float(t), float(cf)) for t, cf in st.get("cash_flows") or []]
        paid_in = -sum(cf for _, cf in flows if cf < 0)
        dist = sum(cf for _, cf in flows if cf > 0)
        nav = self.nav_parts(firm, ctx)["nav"]
        m = pc_math.multiples(paid_in, dist, nav)
        r = pc_math.irr(flows, nav=nav, t_now=self.years(firm, ctx))
        return {**{k: round(v, 6) for k, v in m.items()},
                "irr": round(r, 6) if r is not None else None,
                "paid_in": round(paid_in, 2), "distributions": round(dist, 2),
                "nav": round(nav, 2)}


def register(registry: Any) -> None:
    """Register `private_capital` on `registry` (idempotent)."""
    types = getattr(registry, "firm_types", None)
    if types is not None and NAME not in types:
        registry.register_firm_type(NAME, PrivateCapitalFirm())
