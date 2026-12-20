"""
exchange/firm_types/hedge_fund.py — the `hedge_fund` firm type (Part III, M18).

docs/MULTI_ASSET_IMPLEMENTATION.md §18. A hedge fund is a firm whose seats
manage OUTSIDE money: house LPs subscribe and redeem at NAV per unit at each
period close, the management company charges 2/20 over a high-water mark,
redemptions are gated and paid after a notice period — by forced
deleveraging if the fund has not raised the cash itself — and the seats trade
on a prime-broker line (the house PB until M19).

Flag `hedge_funds_enabled` (requires `firms_enabled`). Every hook is pure:
it returns FirmActions and exchange/firms.FirmEngine applies them.

State (firm.state, persisted):

    hwm            NAV/unit high-water mark (never falls)
    lp             {lp_id: {units, paid_in, redeemed, fees}}   the LP ledger
    sub_queue      [{lp, amount, tick}]            struck at the next close
    red_queue      [{lp, amount | units, tick}]    struck at the next close (gate)
    payables       [{lp, amount, paid, units, due_tick, struck_tick, gated}]
    struck_period  USD of redemptions struck since the last close (the gate)
    target_gross_mult, margin_call, deleveraging, lp_panic, fee_ledger, …
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import exchange.config as config
from exchange.firms import (BalanceSheet, Firm, FirmAction, FirmContext,
                            FirmError, FirmTypeBase, generic_sheet)
from exchange.firm_types.house_pb import HOUSE_ACCOUNT, HousePrimeBroker, PBLine
from exchange.firm_types.lp_model import WINDOW

FLAG = "hedge_funds_enabled"
TYPE_NAME = "hedge_fund"

#: §18.1 terms: default, (lo, hi) bounds. `pb` is a string, `seed_units_locked` a bool.
PARAM_DEFAULTS: dict[str, Any] = {
    "mgmt_fee": 0.02,          # per year, on NAV, accrued per period
    "perf_fee": 0.20,          # on gains above the HWM, crystallised each period
    "hurdle": 0.0,             # per year
    "gate_pct": 0.25,          # max fraction of NAV redeemable per period
    "notice_ticks": 60,        # struck → cash due
    "force_frac": 0.10,        # forced deleveraging: fraction of each position per tick
    "seed_units_locked": True,  # the GP's own units cannot be redeemed
    "pb": "house",             # "house" or a bank firm_id (M19)
    "pb_limit_mult": 2.0,      # credit line = mult × NAV
    "pb_spread_bp": 150.0,     # house line: zero(0.25) + spread
    "pb_interest_ticks": 30,   # interest is charged every N ticks (knob)
}
_BOUNDS: dict[str, tuple[float, float]] = {
    "mgmt_fee": (0.0, 0.10), "perf_fee": (0.0, 0.50), "hurdle": (0.0, 0.50),
    "gate_pct": (0.0, 1.0), "notice_ticks": (0, 100_000),
    "force_frac": (0.0, 1.0), "pb_limit_mult": (0.0, 10.0),
    "pb_spread_bp": (0.0, 5_000.0), "pb_interest_ticks": (1, 10_000),
}
_INT_PARAMS = frozenset({"notice_ticks", "pb_interest_ticks"})
#: keys of firms.types.hedge_fund that configure the LP bots, not the fund.
LP_KEYS = frozenset({"lps"})
HISTORY_KEEP = 60           # fee ledger / flow history rows kept in state


# ---------------------------------------------------------------------------
# Fees and the high-water mark (§18.3) — the worked example is the oracle
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FeeResult:
    """One period close's fees (all USD; per-unit figures per NAV unit)."""

    nav_before: float
    fee_m: float
    nav_u_after_mgmt: float
    hurdle_level: float
    pf_u: float
    fee_p: float
    nav_after: float
    nav_u: float
    hwm: float


def crystallise(nav: float, units: float, hwm: float, *, mgmt_fee: float,
                perf_fee: float, hurdle: float = 0.0,
                period_days: int = 2) -> FeeResult:
    """Management fee, then performance fee over the (hurdled) HWM.

        fee_m = mgmt_fee × NAV × period_days / 252          NAV −= fee_m
        u     = NAV / units;  h = HWM × (1 + hurdle × period_days / 252)
        pf_u  = perf_fee × max(0, u − h);  fee_p = pf_u × units;  NAV −= fee_p
        if fee_p > 0: HWM = NAV / units                     (never falls)
    """
    frac = float(period_days) / 252.0
    nav = float(nav)
    if units <= 0 or nav <= 0:
        return FeeResult(nav, 0.0, (nav / units) if units > 0 else 0.0,
                         hwm, 0.0, 0.0, nav, (nav / units) if units > 0 else 0.0,
                         hwm)
    fee_m = max(0.0, mgmt_fee * nav * frac)
    after_m = nav - fee_m
    u = after_m / units
    h = hwm * (1.0 + hurdle * frac)
    pf_u = perf_fee * max(0.0, u - h)
    fee_p = pf_u * units
    nav_after = after_m - fee_p
    new_hwm = max(hwm, nav_after / units) if fee_p > 0 else hwm
    return FeeResult(nav_before=nav, fee_m=fee_m, nav_u_after_mgmt=u,
                     hurdle_level=h, pf_u=pf_u, fee_p=fee_p, nav_after=nav_after,
                     nav_u=nav_after / units, hwm=new_hwm)


def gate(requests: list[tuple[str, float]], cap: float) -> tuple[dict[str, float], dict[str, float]]:
    """Pro-rata gate: (struck, excess) per LP for USD `requests` under `cap`."""
    total = sum(max(0.0, a) for _, a in requests)
    struck: dict[str, float] = {}
    excess: dict[str, float] = {}
    if total <= 0:
        return struck, excess
    k = 1.0 if total <= cap else max(0.0, cap) / total
    for lp, amt in requests:
        if amt <= 0:
            continue
        s = amt * k
        struck[lp] = struck.get(lp, 0.0) + s
        if amt - s > 1e-6:
            excess[lp] = excess.get(lp, 0.0) + (amt - s)
    return struck, excess


# ---------------------------------------------------------------------------
# The firm type
# ---------------------------------------------------------------------------

class HedgeFund(FirmTypeBase):
    """Outside capital, 2/20 + HWM, gated redemptions, a prime-broker line."""

    name = TYPE_NAME
    flag = FLAG
    instructions = frozenset({"allocate", "set_target_leverage"})
    house_instructions = frozenset({"subscribe", "redeem"})
    event_kinds = frozenset({"redemption", "lp_panic"})
    pb_financed = True
    rebase_units_at_open = True
    pb = HousePrimeBroker()

    # ── Terms ────────────────────────────────────────────────────────

    def validate_params(self, params: dict) -> dict:
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        raw = {k: v for k, v in params.items() if k not in LP_KEYS}
        unknown = set(raw) - set(PARAM_DEFAULTS)
        if unknown:
            raise ValueError(f"unknown hedge-fund term(s) {sorted(unknown)} "
                             f"(allowed: {sorted(PARAM_DEFAULTS)})")
        out = dict(PARAM_DEFAULTS)
        for k, v in raw.items():
            if k == "pb":
                if not isinstance(v, str) or not v:
                    raise ValueError("pb must be 'house' or a bank firm_id")
                out[k] = v
            elif k == "seed_units_locked":
                if not isinstance(v, bool):
                    raise ValueError("seed_units_locked must be true or false")
                out[k] = v
            else:
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ValueError(f"{k} must be a number")
                lo, hi = _BOUNDS[k]
                if not lo <= v <= hi or (k in ("gate_pct", "force_frac") and v <= 0):
                    raise ValueError(f"{k}={v} outside [{lo:g}, {hi:g}]")
                out[k] = int(v) if k in _INT_PARAMS else float(v)
        return out

    def fee_schedule(self, firm: Firm, ctx: FirmContext) -> dict[str, float]:
        p = firm.params
        return {"mgmt_fee": float(p.get("mgmt_fee", 0.02)),
                "perf_fee": float(p.get("perf_fee", 0.20)),
                "hurdle": float(p.get("hurdle", 0.0)),
                "gate_pct": float(p.get("gate_pct", 0.25))}

    # ── Views ────────────────────────────────────────────────────────

    @staticmethod
    def _period_days(ctx: FirmContext) -> int:
        return int((ctx.block or {}).get("period_days", config.FIRM_PERIOD_DAYS) or 1)

    @staticmethod
    def payable(firm: Firm) -> float:
        """Σ struck, unpaid redemptions (USD)."""
        return sum(max(0.0, float(x.get("amount", 0.0)))
                   for x in firm.state.get("payables") or [])

    @staticmethod
    def lp_units(firm: Firm) -> float:
        return sum(max(0.0, float(v.get("units", 0.0)))
                   for v in (firm.state.get("lp") or {}).values())

    @classmethod
    def gp_units(cls, firm: Firm) -> float:
        return max(0.0, float(firm.units) - cls.lp_units(firm))

    @staticmethod
    def _cash_base(ctx: FirmContext, bot: str) -> float:
        v = ctx.seat_view(bot)
        return sum(float(a) * ctx.rate_to_base(c) for c, a in v.cash_by_ccy.items())

    #: M19 hook: lender id ("house" | a bank firm_id) → a resolver
    #: fn(fund, ctx, house_line: PBLine) -> PBLine. The bank type registers
    #: itself here (e.g. PB_RESOLVERS["bank"] = …) and is consulted whenever
    #: firm.params["pb"] names something other than "house" (the teacher's
    #: `set_prime_broker` verb writes that param). Unresolved → house line.
    PB_RESOLVERS: dict[str, Any] = {}

    def pb_line(self, firm: Firm, ctx: FirmContext) -> PBLine:
        """The fund's prime-broker line (house until M19 resolves a bank)."""
        cash = {b: self._cash_base(ctx, b) for b in firm.seats
                if ctx.seat_view(b).connected}
        line = self.pb.line(firm.balance_sheet.equity, cash, firm.params, ctx.curve)
        lender = str(firm.params.get("pb") or "house")
        if lender != "house":
            for resolve in self.PB_RESOLVERS.values():
                try:
                    out = resolve(firm, ctx, line)
                except Exception:
                    out = None
                if isinstance(out, PBLine):
                    return out
        return line

    def credit_limit(self, firm: Firm) -> float:
        """The PB line's size from the cached sheet (the order path's figure).
        A bank lender (M19) publishes its own limit in state["pb_limit"]."""
        if "pb_limit" in firm.state and str(firm.params.get("pb") or "house") != "house":
            return max(0.0, float(firm.state["pb_limit"]))
        return max(0.0, float(firm.params.get("pb_limit_mult", 2.0))
                   * max(0.0, firm.balance_sheet.equity))

    def on_dissolve(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        """Dissolution pays every LP out at NAV/unit (§17.3): the seats'
        settled cash above maintenance is swept to the treasury and paid pro
        rata to the LP holdings; what cannot be paid is recorded unpaid."""
        lp = {k: dict(v) for k, v in (firm.state.get("lp") or {}).items()
              if float(v.get("units", 0.0)) > 0}
        units = float(firm.units)
        nav = firm.balance_sheet.equity
        if not lp or units <= 0 or nav <= 0:
            return []
        u = nav / units
        owed = {k: float(v["units"]) * u for k, v in lp.items()}
        owed_total = sum(owed.values())
        avail, excess = self._available(firm, ctx)
        pay = min(owed_total, max(0.0, avail))
        acts = self._sweep(firm, excess, pay - float(firm.treasury_by_ccy.get("USD", 0.0)))
        for k in sorted(owed):
            amt = pay * owed[k] / owed_total if owed_total > 0 else 0.0
            n = float(lp[k]["units"])
            if amt > 1e-6:
                acts.append(FirmAction("transfer", amt, "USD", src=f"treasury:{firm.id}",
                                       dst=f"house:{k}", note=f"dissolution payout {k}"))
            acts.append(FirmAction("redeem_units", 0.0, "USD", data={"units": n},
                                   note=f"dissolution {k} at {u:.4f}"))
            lp[k]["redeemed"] = float(lp[k].get("redeemed", 0.0)) + amt
            lp[k]["units"] = 0.0
        acts.append(FirmAction("set_state", data={
            "lp": {**(firm.state.get("lp") or {}), **lp}, "payables": [],
            "unpaid": float(firm.state.get("unpaid", 0.0)) + max(0.0, owed_total - pay)},
            note="dissolution"))
        return acts

    def reduce_only(self, firm: Firm) -> str | None:
        """A fund on margin call trades reducing orders only (§18.5)."""
        if firm.state.get("margin_call"):
            return "margin call — drawn above the prime-broker line"
        return None

    def revalue(self, firm: Firm, ctx: FirmContext) -> BalanceSheet:
        sheet = generic_sheet(firm, ctx)
        due = self.payable(firm)
        if due:
            sheet.liabilities["redemptions_payable"] = due
        return sheet

    def aum(self, firm: Firm, ctx: FirmContext) -> float:
        """Hedge fund AUM = NAV = equity (§17.6)."""
        return firm.balance_sheet.equity

    def extra(self, firm: Firm, ctx: FirmContext) -> dict[str, Any]:
        st = firm.state
        nav = firm.balance_sheet.equity
        units = firm.units
        u = nav / units if units > 0 else config.FIRM_NAV0
        hist = list(ctx.history or [])
        path = [float(h[3]) for h in hist]
        lp_table = {}
        queued: dict[str, float] = {}
        for r in st.get("red_queue") or []:
            amt = float(r.get("amount") or 0.0) or float(r.get("units") or 0.0) * u
            queued[r["lp"]] = queued.get(r["lp"], 0.0) + amt
        for lp, line in sorted((st.get("lp") or {}).items()):
            lp_table[lp] = {"units": round(float(line.get("units", 0.0)), 6),
                            "value": round(float(line.get("units", 0.0)) * u, 2),
                            "paid_in": round(float(line.get("paid_in", 0.0)), 2),
                            "redeemed": round(float(line.get("redeemed", 0.0)), 2),
                            "fees": round(float(line.get("fees", 0.0)), 2),
                            "queued_sub": round(sum(float(s["amount"]) for s in
                                                    st.get("sub_queue") or []
                                                    if s["lp"] == lp), 2),
                            "queued_red": round(queued.get(lp, 0.0), 2)}
        gp = self.gp_units(firm)
        line = self.pb_line(firm, ctx)
        panic = st.get("lp_panic") or {}
        panic_mult = (float(panic.get("mult", 1.0))
                      if firm.period <= int(panic.get("until_period", -1)) else 1.0)
        return {
            "hwm": round(float(st.get("hwm", config.FIRM_NAV0)), 6),
            "nav_per_unit": round(u, 6),
            "gp_units": round(gp, 6),
            "lp_table": lp_table,
            "gate_queue": [dict(r) for r in st.get("red_queue") or []],
            "sub_queue": [dict(s) for s in st.get("sub_queue") or []],
            "redemptions_due": [{"lp": x["lp"], "amount": round(float(x["amount"]), 2),
                                 "paid": round(float(x.get("paid", 0.0)), 2),
                                 "due_tick": int(x["due_tick"]),
                                 "gated": bool(x.get("gated"))}
                                for x in st.get("payables") or []
                                if float(x.get("amount", 0.0)) > 0],
            "pb": line.to_dict(),
            "margin_call": bool(st.get("margin_call")),
            "target_gross_mult": float(st.get("target_gross_mult", 0.0) or 0.0),
            "realised_gross_mult": round(firm.balance_sheet.gross / nav, 4)
            if nav > 0 else 0.0,
            "nav_path": [round(x, 6) for x in path[-(WINDOW + 1):]],
            "track_len": len(path),
            "nav_peak": round(max(path), 6) if path else round(u, 6),
            "fee_ledger": list(st.get("fee_ledger") or [])[-20:],
            "flows": list(st.get("flow_ledger") or [])[-20:],
            "mgmt_fees": round(sum((st.get("mgmt_by_ccy") or {}).values()), 2),
            "pb_interest_paid": round(float(st.get("pb_interest_paid", 0.0)), 2),
            "deleveraging": bool(st.get("deleveraging")),
            "deleverage": dict(st.get("delev") or {}),
            "unpaid": round(float(st.get("unpaid", 0.0)), 2),
            "lp_panic_mult": panic_mult,
        }

    # ── Instructions (§18.1) ─────────────────────────────────────────

    def on_instruction(self, firm: Firm, sender: str, action: str, params: dict,
                       ctx: FirmContext) -> list[FirmAction]:
        st = firm.state
        if action == "set_target_leverage":
            try:
                mult = float(params.get("gross_mult"))
            except (TypeError, ValueError):
                raise FirmError("FIRM_BAD_INSTRUCTION", "gross_mult must be a number")
            if not 0 < mult <= 20 or math.isnan(mult):
                raise FirmError("FIRM_BAD_INSTRUCTION", "gross_mult must be in (0, 20]")
            return [FirmAction("set_state", data={"target_gross_mult": mult},
                               note=f"target gross {mult:g}x by {sender}")]
        if action == "subscribe":
            amount = _positive(params.get("amount"), "amount")
            queue = list(st.get("sub_queue") or []) + [
                {"lp": sender, "amount": round(amount, 2), "tick": ctx.tick}]
            return [FirmAction("set_state", data={"sub_queue": queue},
                               note=f"subscription queued by {sender}"),
                    _event("SUBSCRIPTION", f"{sender} asks to subscribe "
                           f"${amount:,.0f} at the next period close",
                           {"lp": sender, "amount": round(amount, 2),
                            "queued": True})]
        if action == "redeem":
            held = float(((st.get("lp") or {}).get(sender) or {}).get("units", 0.0))
            if held <= 0:
                raise FirmError("FIRM_BAD_INSTRUCTION",
                                f"{sender} holds no units of {firm.id}")
            req: dict[str, Any] = {"lp": sender, "tick": ctx.tick}
            if params.get("units") is not None:
                req["units"] = min(held, _positive(params.get("units"), "units"))
            else:
                req["amount"] = round(_positive(params.get("amount"), "amount"), 2)
            queue = list(st.get("red_queue") or []) + [req]
            return [FirmAction("set_state", data={"red_queue": queue},
                               note=f"redemption queued by {sender}")]
        return []

    # ── Period close (§18.3) ─────────────────────────────────────────

    def on_period_close(self, firm: Firm, period: int,
                        ctx: FirmContext) -> list[FirmAction]:
        st = firm.state
        p = firm.params
        pdays = self._period_days(ctx)
        units = float(firm.units)
        nav0 = firm.balance_sheet.equity
        hwm0 = float(st.get("hwm", config.FIRM_NAV0))
        res = crystallise(nav0, units, hwm0, mgmt_fee=float(p.get("mgmt_fee", 0.02)),
                          perf_fee=float(p.get("perf_fee", 0.20)),
                          hurdle=float(p.get("hurdle", 0.0)), period_days=pdays)
        acts: list[FirmAction] = []
        lp = {k: dict(v) for k, v in (st.get("lp") or {}).items()}
        treasury = f"treasury:{firm.id}"
        mgmt = f"mgmt:{firm.id}"
        for kind, fee in (("management", res.fee_m), ("performance", res.fee_p)):
            if fee <= 0:
                continue
            shares = _pro_rata(lp, self.gp_units(firm), units, fee)
            for k, v in shares.items():
                if k != "gp":
                    lp[k]["fees"] = float(lp[k].get("fees", 0.0)) + v
            acts.append(FirmAction("fee", fee, "USD", src=treasury, dst=mgmt,
                                   data={"by_holder": {k: round(v, 4) for k, v
                                                       in shares.items()}},
                                   note=f"{kind} fee period {period}"))
        u = res.nav_u if units > 0 else config.FIRM_NAV0
        nav = res.nav_after
        # Subscriptions queued last period, struck at the post-fee NAV/unit.
        subs = 0.0
        for s in st.get("sub_queue") or []:
            amt = float(s["amount"])
            if amt <= 0 or u <= 0:
                continue
            n = amt / u
            line = lp.setdefault(s["lp"], {"units": 0.0, "paid_in": 0.0,
                                           "redeemed": 0.0, "fees": 0.0})
            line["units"] = float(line.get("units", 0.0)) + n
            line["paid_in"] = float(line.get("paid_in", 0.0)) + amt
            acts.append(FirmAction("issue_units", amt, "USD", src=f"house:{s['lp']}",
                                   dst=treasury, data={"units": n},
                                   note=f"subscription {s['lp']} at {u:.4f}"))
            subs += amt
            nav += amt
            units += n
        # Redemptions queued last period, gated, struck at the same NAV/unit.
        reqs = []
        for r in st.get("red_queue") or []:
            amt = float(r.get("amount") or 0.0) or float(r.get("units") or 0.0) * u
            reqs.append((r["lp"], amt))
        cap = max(0.0, float(p.get("gate_pct", 0.25)) * nav
                  - float(st.get("struck_period", 0.0)))
        strike_acts, payables, requeue, reds, gated = self._strike(
            firm, lp, reqs, cap, u, ctx.tick, "period close")
        acts += strike_acts
        fee_ledger = (list(st.get("fee_ledger") or []) + [{
            "period": period, "tick": ctx.tick, "nav_before": round(nav0, 2),
            "fee_m": round(res.fee_m, 2), "fee_p": round(res.fee_p, 2),
            "hwm": round(res.hwm, 6), "nav_per_unit": round(u, 6)}])[-HISTORY_KEEP:]
        flow_ledger = (list(st.get("flow_ledger") or []) + [{
            "period": period, "tick": ctx.tick, "subs": round(subs, 2),
            "reds": round(reds, 2), "gated": round(gated, 2)}])[-HISTORY_KEEP:]
        pflows = dict(st.get("period_flows") or {})
        pflows.update({"nav": round(res.nav_after, 2), "nav_per_unit": round(u, 6),
                       "hwm": round(res.hwm, 6), "fee_m": round(res.fee_m, 2),
                       "fee_p": round(res.fee_p, 2), "subs": round(subs, 2),
                       "reds": round(reds, 2), "gated": round(gated, 2)})
        acts.append(FirmAction("set_state", data={
            "hwm": res.hwm, "lp": lp, "sub_queue": [], "red_queue": requeue,
            "payables": list(st.get("payables") or []) + payables,
            "struck_period": 0.0, "fee_ledger": fee_ledger,
            "flow_ledger": flow_ledger, "period_flows": pflows},
            note=f"period {period} close"))
        if res.fee_m > 0 or res.fee_p > 0:
            acts.append(_event("FEE", f"{firm.id} period {period}: management "
                               f"${res.fee_m:,.2f}, performance ${res.fee_p:,.2f}"
                               f" (HWM {res.hwm:.4f})",
                               {"period": period, "fee_m": round(res.fee_m, 2),
                                "fee_p": round(res.fee_p, 2),
                                "nav_before": round(nav0, 6),
                                "units": round(float(firm.units), 8),
                                "hwm_before": round(hwm0, 8),
                                "period_days": pdays,
                                "hwm": round(res.hwm, 6),
                                "nav_per_unit": round(u, 6)}))
        return acts

    def _strike(self, firm: Firm, lp: dict, reqs: list[tuple[str, float]],
                cap: float, u: float, tick: int, why: str):
        """Strike USD redemption requests at NAV/unit `u` under the gate.

        Mutates the `lp` ledger copy; returns (actions, new payables,
        re-queued requests, struck USD, gated USD)."""
        acts: list[FirmAction] = []
        payables: list[dict] = []
        if u <= 0 or not reqs:
            return acts, payables, [], 0.0, 0.0
        # An LP can redeem at most its own units (the GP's seed units are
        # never on offer: seed_units_locked, §18.1).
        capped = []
        for name, amt in reqs:
            held = float((lp.get(name) or {}).get("units", 0.0)) * u
            already = sum(a for n, a in capped if n == name)
            capped.append((name, max(0.0, min(amt, held - already))))
        struck, excess = gate(capped, cap)
        notice = int(firm.params.get("notice_ticks", 60))
        total = 0.0
        units_total = 0.0
        for name, amt in sorted(struck.items()):
            if amt <= 0:
                continue
            n = min(amt / u, float(lp[name].get("units", 0.0)))
            lp[name]["units"] = float(lp[name]["units"]) - n
            lp[name]["redeemed"] = float(lp[name].get("redeemed", 0.0)) + amt
            acts.append(FirmAction("redeem_units", 0.0, "USD", data={"units": n},
                                   note=f"redemption {name} at {u:.4f} ({why})"))
            payables.append({"lp": name, "amount": round(amt, 4), "paid": 0.0,
                             "units": round(n, 6), "due_tick": tick + notice,
                             "struck_tick": tick, "gated": name in excess})
            total += amt
            units_total += n
        gated = sum(excess.values())
        requeue = [{"lp": name, "amount": round(a, 2), "tick": tick, "requeued": True}
                   for name, a in sorted(excess.items())]
        if total > 0 or gated > 0:
            acts.append(FirmAction("set_state", data={
                "struck_period": float(firm.state.get("struck_period", 0.0)) + total},
                note="gate accounting"))
            acts.append(_event("REDEMPTION",
                               f"{firm.id}: ${total:,.0f} of redemptions struck at "
                               f"{u:.4f} ({why}), due at tick {tick + notice}"
                               + (f"; ${gated:,.0f} gated to the next period"
                                  if gated > 0 else ""),
                               {"amount": round(total, 2), "due_tick": tick + notice,
                                "gated": round(gated, 2), "units": round(units_total, 6),
                                "nav_per_unit": round(u, 6), "reason": why}))
        return acts, payables, requeue, total, gated

    # ── Scenario events (§18.4) ──────────────────────────────────────

    def on_scenario_event(self, firm: Firm, event: dict,
                          ctx: FirmContext) -> list[FirmAction]:
        kind = event.get("kind")
        if kind == "lp_panic":
            mult = float(event.get("mult", 2.0) or 2.0)
            return [FirmAction("set_state", data={"lp_panic": {
                "mult": mult, "until_period": firm.period + 1, "tick": ctx.tick}},
                note=f"lp_panic x{mult:g}"),
                _event("LP_PANIC", f"investors panic (x{mult:g}) into the next "
                       "period close", {"mult": mult})]
        if kind != "redemption":
            return []
        pct = float(event.get("pct", 0.0) or 0.0)
        nav = firm.balance_sheet.equity
        units = float(firm.units)
        if pct <= 0 or nav <= 0 or units <= 0:
            return []
        u = nav / units
        lp = {k: dict(v) for k, v in (firm.state.get("lp") or {}).items()}
        lp_units = sum(float(v.get("units", 0.0)) for v in lp.values())
        if lp_units <= 0:
            return [_event("REDEMPTION", f"{firm.id}: out-of-cycle redemption of "
                           f"{pct:.0%} — no outside investor to redeem",
                           {"amount": 0.0, "due_tick": ctx.tick, "gated": 0.0,
                            "units": 0.0, "reason": "scenario"})]
        want = min(pct * nav, lp_units * u)
        reqs = [(k, want * float(v.get("units", 0.0)) / lp_units)
                for k, v in sorted(lp.items()) if float(v.get("units", 0.0)) > 0]
        cap = max(0.0, float(firm.params.get("gate_pct", 0.25)) * nav
                  - float(firm.state.get("struck_period", 0.0)))
        acts, payables, requeue, _total, _gated = self._strike(
            firm, lp, reqs, cap, u, ctx.tick, "scenario redemption")
        acts.insert(0, FirmAction("set_state", data={
            "lp": lp, "payables": list(firm.state.get("payables") or []) + payables,
            "red_queue": list(firm.state.get("red_queue") or []) + requeue},
            note=f"out-of-cycle redemption {pct:.0%}"))
        return acts

    # ── Every tick: PB interest, margin call, redemptions due (§18.4–18.5) ──

    def on_tick(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        acts: list[FirmAction] = []
        st = firm.state
        line = self.pb_line(firm, ctx)
        every = int(firm.params.get("pb_interest_ticks", 30))
        if ctx.tick % every == 0 and line.drawn > 0 and not line.lender_charges:
            paid = 0.0
            for b in firm.seats:
                if not ctx.seat_view(b).connected:
                    continue
                amt = self.pb.interest_per_tick(self._cash_base(ctx, b), line.rate,
                                                config.TICKS_PER_DAY) * every
                if amt > 0:
                    acts.append(FirmAction("interest", amt, "USD", src=f"seat:{b}",
                                           dst=HOUSE_ACCOUNT,
                                           note=f"PB interest {line.rate:.2%}"))
                    paid += amt
            if paid:
                acts.append(FirmAction("set_state", data={
                    "pb_interest_paid": float(st.get("pb_interest_paid", 0.0)) + paid},
                    note="PB interest"))
        if line.over and not st.get("margin_call"):
            acts.append(FirmAction("set_state", data={"margin_call": True}))
            acts.append(_event("MARGIN_CALL", f"{firm.id} has drawn "
                               f"${line.drawn:,.0f} on a ${line.limit:,.0f} prime-"
                               "broker line — reducing orders only", line.to_dict()))
        elif st.get("margin_call") and not line.over:
            acts.append(FirmAction("set_state", data={"margin_call": False}))
            acts.append(_event("MARGIN_CLEARED", f"{firm.id} is back inside its "
                               "prime-broker line", line.to_dict()))
        acts += self._pay_due(firm, ctx)
        return acts

    def _available(self, firm: Firm, ctx: FirmContext,
                   floor: bool = True) -> tuple[float, dict[str, float]]:
        """(treasury USD + seats' settled USD above maintenance, excess per seat)."""
        excess: dict[str, float] = {}
        for b in firm.seats:
            v = ctx.seat_view(b)
            if not v.connected:
                continue
            cash = float(v.cash_by_ccy.get("USD", 0.0))
            x = cash - (v.maintenance if floor else 0.0)
            if x > 0:
                excess[b] = x
        return float(firm.treasury_by_ccy.get("USD", 0.0)) + sum(excess.values()), excess

    def _pay_due(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        """Pay the redemptions due this tick, or deleverage until it can.

        At the due tick the fund pays what it has in settled USD (treasury +
        each seat's cash above maintenance); a shortfall starts FORCED
        deleveraging: every tick the venue closes `force_frac` of every seat
        position (a halted book is skipped) until the cash covers the rest,
        which is then paid. A fund with nothing left to sell pays out every
        positive cash balance and the remainder stays unpaid (§18.4).
        """
        st = firm.state
        eps = 1e-6
        pays = [dict(x) for x in st.get("payables") or []]
        due = [i for i, x in enumerate(pays) if float(x.get("amount", 0.0)) > eps
               and int(x["due_tick"]) <= ctx.tick]
        if not due:
            return []
        need = sum(float(pays[i]["amount"]) for i in due)
        delev = bool(st.get("deleveraging"))
        seats = [b for b in firm.seats if ctx.seat_view(b).connected]
        flat = all(not any(ctx.seat_view(b).positions.values())
                   or ctx.seat_view(b).liquidated for b in seats)
        avail, excess = self._available(firm, ctx, floor=not flat)
        acts: list[FirmAction] = []
        pay = 0.0
        if avail + eps >= need or not delev or flat:
            pay = min(need, max(0.0, avail))
            if pay > eps:
                treas = float(firm.treasury_by_ccy.get("USD", 0.0))
                acts += self._sweep(firm, excess, pay - treas)
                left = pay
                for i in sorted(due, key=lambda j: (int(pays[j]["due_tick"]),
                                                    str(pays[j]["lp"]))):
                    amt = min(float(pays[i]["amount"]), left)
                    if amt <= eps:
                        continue
                    acts.append(FirmAction("transfer", amt, "USD",
                                           src=f"treasury:{firm.id}",
                                           dst=f"house:{pays[i]['lp']}",
                                           note=f"redemption paid to {pays[i]['lp']}"))
                    pays[i]["amount"] = float(pays[i]["amount"]) - amt
                    pays[i]["paid"] = float(pays[i].get("paid", 0.0)) + amt
                    left -= amt
        shortfall = max(0.0, need - pay) if pay > 0 or not delev or flat \
            else max(0.0, need - max(0.0, avail))
        open_rows = [x for x in pays if float(x.get("amount", 0.0)) > eps]
        d = dict(st.get("delev") or {})
        if shortfall <= eps:
            data: dict[str, Any] = {"payables": open_rows}
            if delev:
                d.update({"end_tick": ctx.tick, "covered": True})
                data.update({"deleveraging": False, "delev": d})
                acts.append(_event("DELEVERAGE", f"{firm.id}: redemptions paid "
                                   "after forced deleveraging",
                                   {"shortfall": 0.0, "done": True,
                                    "ticks": ctx.tick - int(d.get("start_tick",
                                                                  ctx.tick))}))
            return [FirmAction("set_state", data=data, note="redemptions paid")] + acts
        if flat:
            unpaid_rows = [dict(pays[i], unpaid=round(float(pays[i]["amount"]), 2))
                           for i in due if float(pays[i]["amount"]) > eps]
            d.update({"end_tick": ctx.tick, "covered": False})
            data = {"payables": [x for x in open_rows if int(x["due_tick"]) > ctx.tick],
                    "deleveraging": False, "delev": d,
                    "unpaid": float(st.get("unpaid", 0.0)) + shortfall,
                    "unpaid_rows": (list(st.get("unpaid_rows") or [])
                                    + unpaid_rows)[-HISTORY_KEEP:]}
            acts.append(_event("DELEVERAGE", f"{firm.id}: nothing left to sell — "
                               f"${shortfall:,.0f} of redemptions unpaid",
                               {"shortfall": round(shortfall, 2), "exhausted": True}))
            return [FirmAction("set_state", data=data,
                               note="redemptions left unpaid")] + acts
        frac = float(firm.params.get("force_frac", 0.10))
        data = {"payables": open_rows}
        if not delev:
            d = {"start_tick": ctx.tick, "shortfall0": round(shortfall, 2),
                 "frac": frac, "slices": 0}
            data["deleveraging"] = True
            acts.append(_event("DELEVERAGE", f"{firm.id} is ${shortfall:,.0f} short "
                               f"of its redemptions: the venue closes {frac:.0%} of "
                               "every position per tick until it is covered",
                               {"shortfall": round(shortfall, 2),
                                "due": round(need, 2), "paid": round(pay, 2)}))
        d["slices"] = int(d.get("slices", 0)) + 1
        d["shortfall"] = round(shortfall, 2)
        data["delev"] = d
        acts.insert(0, FirmAction("set_state", data=data, note="deleveraging"))
        # Still short: close force_frac of every position this tick.
        acts.append(FirmAction("deleverage", data={
            "frac": frac, "reason": "redemption", "seats": seats,
            "shortfall": round(shortfall, 2)},
            note="forced deleveraging (redemption)"))
        return acts

    def _sweep(self, firm: Firm, excess: dict[str, float],
               need: float) -> list[FirmAction]:
        """Seats → treasury, pro rata to their excess settled cash."""
        if need <= 1e-6 or not excess:
            return []
        total = sum(excess.values())
        take = min(need, total)
        acts = []
        for b, x in sorted(excess.items()):
            amt = take * x / total
            if amt > 1e-6:
                acts.append(FirmAction("transfer", amt, "USD", src=f"seat:{b}",
                                       dst=f"treasury:{firm.id}",
                                       data={"flow_adjust": True},
                                       note="redemption sweep"))
        return acts


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _positive(value: Any, name: str) -> float:
    try:
        x = float(value)
    except (TypeError, ValueError):
        raise FirmError("FIRM_BAD_INSTRUCTION", f"{name} must be a number")
    if not x > 0 or math.isinf(x) or math.isnan(x):
        raise FirmError("FIRM_BAD_INSTRUCTION", f"{name} must be > 0")
    return x


def _event(kind: str, message: str, data: dict) -> FirmAction:
    return FirmAction("event", data={"event": kind, "data": data}, note=message)


def _pro_rata(lp: dict, gp_units: float, units: float, amount: float) -> dict[str, float]:
    """Split a fee over every unit holder (the GP's units are fee-bearing)."""
    if units <= 0:
        return {}
    out = {k: amount * float(v.get("units", 0.0)) / units for k, v in lp.items()
           if float(v.get("units", 0.0)) > 0}
    if gp_units > 0:
        out["gp"] = amount * gp_units / units
    return out


def register(registry: Any) -> None:
    """exchange.firm_types.register_all entry point."""
    if TYPE_NAME not in getattr(registry, "firm_types", {}):
        registry.register_firm_type(TYPE_NAME, HedgeFund())
