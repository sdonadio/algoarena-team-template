"""
plugins/firms/insurer.py — the `insurer` firm type (M27 §27.1): a P&C
insurer whose liabilities are claims reserves valued on the curve.

Liabilities are cash flows in day-clock years (252 days) discounted on the
M10 curve:

    reserves = Σ_k CF_k × df(t_k) × (1 + risk_margin)        t_k = (due_day − today) / 252

so they have a duration (≈ 2.2 years by default) and a DV01 the insurer can
hedge with bonds and swaps. Nothing is paid from reserves inside a block
(the first year is 252 days away): the block P&L is assets marked against
liabilities — liability-driven investing. A `claims_event` is the
exception: severity × 4 × premium_per_period, of which cat_immediate_frac
is due in cash within cat_pay_ticks (paid like an M18 redemption: forced
slices when the cash is not there) and the rest joins year-1 reserves.

Solvency (a sketch of the Solvency II standard formula):

    SCR_ir  = max over ±100 bp parallel shifts of the fall in own funds
              (reserves revalued exactly on the bumped curve, assets by DV01)
    SCR_eq  = 0.39 × G10 equity + 0.49 × EM equity (ETF look-through)
    SCR_sp  = Σ_bonds MV × spread_duration × f(rating)
    SCR_mkt = sqrt(Σ_ij ρ_ij SCR_i SCR_j)   ρ(ir,eq)=0.5, ρ(ir,sp)=0.5, ρ(eq,sp)=0.75
    SCR     = sqrt(SCR_mkt² + SCR_uw² + 2 × 0.25 × SCR_mkt × SCR_uw)   SCR_uw = cat_scr
    solvency ratio = own funds / SCR       combined ratio = (claims + expenses) / premiums

Scale: the §27.1 defaults are in dollars (premiums 2M a period, reserves
10.5M). A venue whose seats start with 100k sets `scale_to_equity: true`:
once the firm's seats have capital E, every money term is multiplied by
E / reference_own_funds (12M, the worked example's own funds), so the firm
opens with the worked example's shape at the venue's size. The reserves are
backed at set-up by cash from `house:policyholders` (the premiums collected
for those claims), so set-up never changes own funds.
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Sequence

from exchange.firms import (BalanceSheet, Firm, FirmAction, FirmContext,
                            FirmError, FirmTypeBase, generic_sheet)
from plugins.firms import common as C

TYPE_NAME = "insurer"
FLAG = "extended_firms_enabled"

#: §27.1 spread charge per year of spread duration, by rating (GOVT: 0).
SPREAD_F = {"GOVT": 0.0, "AAA": 0.009, "AA": 0.011, "A": 0.014, "BBB": 0.025,
            "BB": 0.045}
SPREAD_F_LOW = 0.075              # B and below
EQ_G10, EQ_EM = 0.39, 0.49
RHO = {("ir", "eq"): 0.5, ("ir", "sp"): 0.5, ("eq", "sp"): 0.75}
RHO_MKT_UW = 0.25
SHOCK_BP = 100.0

DEFAULTS: dict[str, Any] = {
    "premium_per_period": 2_000_000.0,
    "loss_ratio": 0.65,
    "expense_ratio": 0.25,
    "payout_years": [0.40, 0.30, 0.20, 0.10],
    "initial_reserves": {"1": 4_000_000.0, "2": 3_000_000.0, "3": 2_000_000.0,
                         "4": 1_000_000.0, "5": 500_000.0},
    "risk_margin": 0.05,
    "cat_scr": 4_000_000.0,
    "min_solvency": 1.00,
    "buffer": 1.30,
    "cat_immediate_frac": 0.5,
    "cat_pay_ticks": 60,
    "force_frac": 0.10,
    "resolution_solvency": 0.50,
    "resolution_closes": 2,
    "scale": 1.0,
    "scale_to_equity": False,
    "reference_own_funds": 12_000_000.0,
    "may_invest_in_funds": False,
}
_BOUNDS = {"premium_per_period": (0.0, 1e12), "loss_ratio": (0.0, 5.0),
           "expense_ratio": (0.0, 1.0), "risk_margin": (0.0, 1.0),
           "cat_scr": (0.0, 1e12), "min_solvency": (0.0, 10.0),
           "buffer": (0.0, 10.0), "cat_immediate_frac": (0.0, 1.0),
           "cat_pay_ticks": (0, 100_000), "force_frac": (0.01, 1.0),
           "resolution_solvency": (0.0, 10.0), "resolution_closes": (1, 100),
           "scale": (1e-9, 1e6), "reference_own_funds": (1.0, 1e12)}
_INT = frozenset({"cat_pay_ticks", "resolution_closes"})


# ---------------------------------------------------------------------------
# The formulas (§27.1) — the worked example is the oracle
# ---------------------------------------------------------------------------

def spread_factor(rating: str) -> float:
    """f(rating) per year of spread duration."""
    r = str(rating or "GOVT").upper()
    return SPREAD_F.get(r, SPREAD_F_LOW)


def scr_equity(g10: float, em: float = 0.0) -> float:
    """0.39 × G10 equity holdings + 0.49 × EM equity holdings."""
    return EQ_G10 * max(0.0, g10) + EQ_EM * max(0.0, em)


def scr_spread(bonds: Iterable[tuple[float, float, str]]) -> float:
    """Σ MV × spread duration × f(rating) over (mv, duration, rating)."""
    return sum(max(0.0, mv) * max(0.0, dur) * spread_factor(r) for mv, dur, r in bonds)


def scr_market(ir: float, eq: float, sp: float) -> float:
    """sqrt(Σ_ij ρ_ij SCR_i SCR_j) over the three market modules."""
    v = {"ir": ir, "eq": eq, "sp": sp}
    tot = ir * ir + eq * eq + sp * sp
    for (a, b), rho in RHO.items():
        tot += 2.0 * rho * v[a] * v[b]
    return math.sqrt(max(0.0, tot))


def scr_total(mkt: float, uw: float) -> float:
    """sqrt(SCR_mkt² + SCR_uw² + 2 × 0.25 × SCR_mkt × SCR_uw)."""
    return math.sqrt(max(0.0, mkt * mkt + uw * uw + 2.0 * RHO_MKT_UW * mkt * uw))


def solvency_ratio(own_funds: float, scr: float) -> float:
    """own funds / SCR (inf when SCR is 0)."""
    return own_funds / scr if scr > 0 else math.inf


def combined_ratio(claims: float, expenses: float, premiums: float) -> float:
    """(claims incurred + expenses) / premiums (0 with no premium)."""
    return (claims + expenses) / premiums if premiums > 0 else 0.0


def reserves_pv(flows: Sequence[tuple[float, float]], curve: Any,
                risk_margin: float) -> float:
    """Σ CF × df(t) × (1 + risk_margin) over (t years, CF)."""
    return sum(cf * C.df(curve, t) for t, cf in flows) * (1.0 + risk_margin)


def reserves_dv01(flows: Sequence[tuple[float, float]], curve: Any,
                  risk_margin: float) -> float:
    """(PV(−1bp) − PV(+1bp)) / 2, $ per bp."""
    return (reserves_pv(flows, C.Bumped(curve, -1.0), risk_margin)
            - reserves_pv(flows, C.Bumped(curve, 1.0), risk_margin)) / 2.0


def reserves_duration(flows: Sequence[tuple[float, float]], curve: Any,
                      risk_margin: float) -> float:
    """Modified duration of the reserves in years (DV01 × 1e4 / PV)."""
    pv = reserves_pv(flows, curve, risk_margin)
    return reserves_dv01(flows, curve, risk_margin) * 1e4 / pv if pv > 0 else 0.0


def scr_interest(dv01_assets: float, flows: Sequence[tuple[float, float]],
                 curve: Any, risk_margin: float, bp: float = SHOCK_BP) -> float:
    """The larger fall in own funds over a ±bp parallel shift: reserves
    revalued on the bumped curve, assets by their DV01 (first order)."""
    pv0 = reserves_pv(flows, curve, risk_margin)
    worst = 0.0
    for sign in (1.0, -1.0):
        d_l = reserves_pv(flows, C.Bumped(curve, sign * bp), risk_margin) - pv0
        d_a = -sign * bp * dv01_assets
        worst = max(worst, -(d_a - d_l))
    return worst


def flows_from(reserves: Sequence[Sequence[float]], day: int) -> list[tuple[float, float]]:
    """[(t years, CF)] from the stored [[due_day, amount], …] at `day`."""
    out = []
    for due, amt in reserves:
        t = (float(due) - float(day)) / C.DAYS_PER_YEAR
        if t > 0 and amt:
            out.append((t, float(amt)))
    return out


# ---------------------------------------------------------------------------
# The firm type
# ---------------------------------------------------------------------------

class Insurer(FirmTypeBase):
    """A P&C insurer: premiums in, claims reserves on the curve, solvency."""

    name = TYPE_NAME
    flag = FLAG
    instructions = frozenset({"allocate", "set_hedge_target", "subscribe_fund",
                              "redeem_fund"})
    house_instructions = frozenset()
    event_kinds = frozenset({"claims_event"})
    own_capital_events = True          # SOLVENCY_* instead of CAPITAL_*

    # ── Terms ────────────────────────────────────────────────────────

    def validate_params(self, params: dict) -> dict:
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"unknown insurer term(s) {sorted(unknown)} "
                             f"(allowed: {sorted(DEFAULTS)})")
        out = {**DEFAULTS, **params}
        for k, (lo, hi) in _BOUNDS.items():
            out[k] = C.num(out, k, lo, hi)
            if k in _INT:
                out[k] = int(out[k])
        py = out["payout_years"]
        if (not isinstance(py, list) or not py or any(
                isinstance(x, bool) or not isinstance(x, (int, float)) or x < 0
                for x in py) or abs(sum(py) - 1.0) > 1e-6):
            raise ValueError("payout_years must be shares >= 0 summing to 1")
        res = out["initial_reserves"]
        if not isinstance(res, dict) or any(
                int(k) < 1 or isinstance(v, bool) or not isinstance(v, (int, float))
                or v < 0 for k, v in res.items()):
            raise ValueError("initial_reserves must map a year >= 1 to an amount >= 0")
        out["initial_reserves"] = {str(int(k)): float(v) for k, v in res.items()}
        out["payout_years"] = [float(x) for x in py]
        for b in ("scale_to_equity", "may_invest_in_funds"):
            if not isinstance(out[b], bool):
                raise ValueError(f"{b} must be true or false")
        return out

    # ── Set-up (§27.1 scale) ─────────────────────────────────────────

    def initial_state(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        base = [FirmAction("set_state", data={
            "ins": {"reserves": [], "payables": [], "setup": False, "scale": 0.0,
                    "premiums": 0.0, "claims": 0.0, "expenses": 0.0,
                    "period": {"premiums": 0.0, "claims": 0.0, "expenses": 0.0},
                    "solvency_state": "active", "low_closes": 0,
                    "hedge_target": None, "history": []}})]
        if firm.params.get("scale_to_equity"):
            return base                     # the extension sets up once E > 0
        firm.state.setdefault("ins", {})    # setup_actions reads it
        return base + self.setup_actions(firm, ctx, float(firm.params["scale"]),
                                         fresh=True)

    def setup_actions(self, firm: Firm, ctx: FirmContext, scale: float,
                      fresh: bool = False) -> list[FirmAction]:
        """Book the initial reserves × scale and back them with cash from
        house:policyholders (own funds unchanged)."""
        p = firm.params
        reserves = [[int(ctx.day) + int(C.DAYS_PER_YEAR) * int(k), float(v) * scale]
                    for k, v in sorted(p["initial_reserves"].items(), key=lambda kv: int(kv[0]))
                    if float(v) > 0]
        pv = reserves_pv(flows_from(reserves, ctx.day), ctx.curve, float(p["risk_margin"]))
        ins = dict(firm.state.get("ins") or {}) if not fresh else {
            "reserves": [], "payables": [], "premiums": 0.0, "claims": 0.0,
            "expenses": 0.0, "period": {"premiums": 0.0, "claims": 0.0,
                                        "expenses": 0.0},
            "solvency_state": "active", "low_closes": 0, "hedge_target": None,
            "history": []}
        ins.update({"reserves": reserves, "setup": True, "scale": scale,
                    "backing": round(pv, 2)})
        acts = [FirmAction("set_state", data={"ins": ins}, note="insurer set-up")]
        if pv > C.EPS:
            acts.append(FirmAction("transfer", pv, "USD", src="house:policyholders",
                                   dst=f"treasury:{firm.id}",
                                   note="reserve backing (premiums held for claims)"))
        return acts

    @staticmethod
    def ins(firm: Firm) -> dict[str, Any]:
        return firm.state.get("ins") or {}

    def scale(self, firm: Firm) -> float:
        return float(self.ins(firm).get("scale") or 0.0)

    # ── Valuation ────────────────────────────────────────────────────

    def flows(self, firm: Firm, ctx: FirmContext) -> list[tuple[float, float]]:
        return flows_from(self.ins(firm).get("reserves") or [], ctx.day)

    def reserves(self, firm: Firm, ctx: FirmContext) -> float:
        return reserves_pv(self.flows(firm, ctx), ctx.curve,
                           float(firm.params["risk_margin"]))

    def payable(self, firm: Firm) -> float:
        return sum(max(0.0, float(x.get("amount", 0.0)))
                   for x in self.ins(firm).get("payables") or [])

    def revalue(self, firm: Firm, ctx: FirmContext) -> BalanceSheet:
        sheet = generic_sheet(firm, ctx)
        sheet.liabilities["claims_reserves"] = self.reserves(firm, ctx)
        due = self.payable(firm)
        if due:
            sheet.liabilities["claims_payable"] = due
        ext = (ctx.ext or {}).get("extended")
        if ext is not None:
            sheet = ext.fund_holdings_sheet(firm, sheet)
        return sheet

    def exposures(self, firm: Firm, ctx: FirmContext) -> dict[str, Any]:
        ext = (ctx.ext or {}).get("extended")
        if ext is None:
            return {"eq_g10": 0.0, "eq_em": 0.0, "bonds": [], "dv01": 0.0}
        return ext.exposures(firm)

    def solvency(self, firm: Firm, ctx: FirmContext,
                 own_funds: float | None = None) -> dict[str, float]:
        """The §27.1 SCR modules, SCR, own funds and the ratio."""
        p = firm.params
        x = self.exposures(firm, ctx)
        rm = float(p["risk_margin"])
        ir = scr_interest(float(x["dv01"]), self.flows(firm, ctx), ctx.curve, rm)
        eq = scr_equity(float(x["eq_g10"]), float(x["eq_em"]))
        sp = scr_spread(x["bonds"])
        mkt = scr_market(ir, eq, sp)
        uw = float(p["cat_scr"]) * (self.scale(firm) or float(p["scale"]))
        scr = scr_total(mkt, uw)
        of = firm.balance_sheet.equity if own_funds is None else own_funds
        ratio = solvency_ratio(of, scr)
        return {"scr_ir": ir, "scr_eq": eq, "scr_sp": sp, "scr_mkt": mkt,
                "scr_uw": uw, "scr": scr, "own_funds": of,
                "ratio": ratio if math.isfinite(ratio) else 999.0}

    def capital_requirement(self, firm: Firm, ctx: FirmContext) -> float:
        """min_solvency × SCR: own funds below it is a solvency breach."""
        return float(firm.params["min_solvency"]) * self.solvency(firm, ctx)["scr"]

    def aum(self, firm: Firm, ctx: FirmContext) -> float:
        """Own funds + reserves (§27.1)."""
        return firm.balance_sheet.equity + self.reserves(firm, ctx)

    def liability_dv01(self, firm: Firm, ctx: FirmContext) -> float:
        return reserves_dv01(self.flows(firm, ctx), ctx.curve,
                             float(firm.params["risk_margin"]))

    def extra(self, firm: Firm, ctx: FirmContext) -> dict[str, Any]:
        ins = self.ins(firm)
        sol = self.solvency(firm, ctx)
        per = ins.get("period") or {}
        ladder: dict[str, float] = {}
        for t, cf in self.flows(firm, ctx):
            y = str(max(1, math.ceil(t - 1e-9)))
            ladder[y] = round(ladder.get(y, 0.0) + cf, 2)
        dv01_l = self.liability_dv01(firm, ctx)
        dv01_a = float(self.exposures(firm, ctx)["dv01"])
        return {"insurer": {
            "scr": {k: round(v, 2) for k, v in sol.items() if k.startswith("scr")},
            "solvency_ratio": round(sol["ratio"], 6),
            "own_funds": round(sol["own_funds"], 2),
            "reserves": round(self.reserves(firm, ctx), 2),
            "reserve_ladder": ladder,
            "reserve_duration": round(reserves_duration(
                self.flows(firm, ctx), ctx.curve, float(firm.params["risk_margin"])), 4),
            "liability_dv01": round(dv01_l, 2), "asset_dv01": round(dv01_a, 2),
            "hedge_ratio": round(dv01_a / dv01_l, 4) if dv01_l > 0 else 0.0,
            "combined_ratio": round(combined_ratio(
                float(ins.get("claims", 0.0)), float(ins.get("expenses", 0.0)),
                float(ins.get("premiums", 0.0))), 6),
            "period_combined_ratio": round(combined_ratio(
                float(per.get("claims", 0.0)), float(per.get("expenses", 0.0)),
                float(per.get("premiums", 0.0))), 6),
            "claims_payable": round(self.payable(firm), 2),
            "solvency_state": ins.get("solvency_state", "active"),
            "buffer": float(firm.params["buffer"]),
            "min_solvency": float(firm.params["min_solvency"]),
            "hedge_target": ins.get("hedge_target"),
            "scale": self.scale(firm),
            "history": list(ins.get("history") or [])[-30:]}}

    # ── Instructions ─────────────────────────────────────────────────

    def on_instruction(self, firm: Firm, sender: str, action: str, params: dict,
                       ctx: FirmContext) -> list[FirmAction]:
        if action == "set_hedge_target":
            return [set_hedge_target(firm, "ins", params, sender)]
        if action in ("subscribe_fund", "redeem_fund"):
            from plugins.firms.fund_of_funds import fund_instruction
            return fund_instruction(firm, sender, action, params, ctx)
        raise FirmError("FIRM_UNKNOWN_ACTION", f"insurers take no {action!r}")

    # ── Period close: premiums, expenses, claims incurred ────────────

    def on_period_close(self, firm: Firm, period: int,
                        ctx: FirmContext) -> list[FirmAction]:
        ins = dict(self.ins(firm))
        if not ins.get("setup"):
            return []
        p = firm.params
        k = self.scale(firm)
        prem = float(p["premium_per_period"]) * k
        exp_ = float(p["expense_ratio"]) * prem
        claims = float(p["loss_ratio"]) * prem
        acts: list[FirmAction] = []
        treas = f"treasury:{firm.id}"
        if prem > C.EPS:
            acts.append(FirmAction("transfer", prem, "USD", src="house:policyholders",
                                   dst=treas, note=f"premiums period {period}"))
        if exp_ > C.EPS:
            acts.append(FirmAction("transfer", exp_, "USD", src=treas,
                                   dst="house:expenses", note=f"expenses period {period}"))
        reserves = [list(r) for r in ins.get("reserves") or []]
        for i, share in enumerate(p["payout_years"]):
            if share > 0 and claims > 0:
                reserves.append([int(ctx.day) + int(C.DAYS_PER_YEAR) * (i + 1),
                                 claims * float(share)])
        per = dict(ins.get("period") or {})
        per_claims = float(per.get("claims", 0.0)) + claims
        per_exp = float(per.get("expenses", 0.0)) + exp_
        per_prem = float(per.get("premiums", 0.0)) + prem
        sol = self.solvency(firm, ctx)
        low = int(ins.get("low_closes", 0))
        low = low + 1 if sol["ratio"] < float(p["resolution_solvency"]) else 0
        hist = (list(ins.get("history") or []) + [{
            "period": period, "tick": ctx.tick, "premiums": round(per_prem, 2),
            "claims": round(per_claims, 2), "expenses": round(per_exp, 2),
            "combined_ratio": round(combined_ratio(per_claims, per_exp, per_prem), 6),
            "solvency_ratio": round(sol["ratio"], 6)}])[-60:]
        ins.update({"reserves": reserves,
                    "premiums": float(ins.get("premiums", 0.0)) + prem,
                    "claims": float(ins.get("claims", 0.0)) + claims,
                    "expenses": float(ins.get("expenses", 0.0)) + exp_,
                    "period": {"premiums": 0.0, "claims": 0.0, "expenses": 0.0},
                    "low_closes": low, "history": hist,
                    "resolution_due": bool(ins.get("resolution_due"))
                    or low >= int(p["resolution_closes"])})
        acts.append(FirmAction("set_state", data={"ins": ins},
                               note=f"insurer period {period} close"))
        flows = dict(firm.state.get("period_flows") or {})
        flows.update({"premiums": round(per_prem, 2), "claims": round(per_claims, 2),
                      "expenses": round(per_exp, 2),
                      "combined_ratio": round(combined_ratio(per_claims, per_exp,
                                                             per_prem), 6),
                      "solvency_ratio": round(sol["ratio"], 6)})
        acts.append(FirmAction("set_state", data={"period_flows": flows}))
        return acts

    # ── Catastrophe claims (§27.1 claims_event) ──────────────────────

    def on_scenario_event(self, firm: Firm, event: dict,
                          ctx: FirmContext) -> list[FirmAction]:
        if event.get("kind") != "claims_event":
            return []
        ins = dict(self.ins(firm))
        if not ins.get("setup"):
            return []
        p = firm.params
        sev = max(0.0, float(event.get("severity", 0.0) or 0.0))
        amount = sev * 4.0 * float(p["premium_per_period"]) * self.scale(firm)
        if amount <= C.EPS:
            return []
        now = float(p["cat_immediate_frac"]) * amount
        rest = amount - now
        due = int(ctx.tick) + int(p["cat_pay_ticks"])
        pays = list(ins.get("payables") or [])
        if now > C.EPS:
            pays.append({"amount": round(now, 4), "paid": 0.0, "due_tick": due,
                         "tick": int(ctx.tick)})
        reserves = [list(r) for r in ins.get("reserves") or []]
        if rest > C.EPS:
            reserves.append([int(ctx.day) + int(C.DAYS_PER_YEAR), rest])
        per = dict(ins.get("period") or {})
        per["claims"] = float(per.get("claims", 0.0)) + amount
        ins.update({"payables": pays, "reserves": reserves, "period": per,
                    "claims": float(ins.get("claims", 0.0)) + amount,
                    "cat_claims": float(ins.get("cat_claims", 0.0)) + amount})
        return [FirmAction("set_state", data={"ins": ins}, note="catastrophe claim"),
                C.event("CLAIM", f"{firm.id}: catastrophe claim ${amount:,.0f} "
                        f"(severity {sev:g}): ${now:,.0f} due in cash by tick {due}, "
                        f"${rest:,.0f} to year-1 reserves",
                        {"amount": round(amount, 2), "immediate": round(now, 2),
                         "reserved": round(rest, 2), "due_tick": due,
                         "severity": sev})]

    # ── Every tick: claims due, solvency state ───────────────────────

    def on_tick(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        ins = self.ins(firm)
        if not ins.get("setup"):
            return []
        acts: list[FirmAction] = []
        acts += self._pay_claims(firm, ctx)
        import exchange.config as config
        if ctx.tick % config.FIRM_REVALUE_TICKS == 0:
            acts += self._solvency_events(firm, ctx)
        return acts

    def _pay_claims(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        ins = self.ins(firm)
        pays = [dict(x) for x in ins.get("payables") or []]
        # Reserve cash flows that fall due inside a long block become claims payable.
        reserves = [list(r) for r in ins.get("reserves") or []]
        matured = [r for r in reserves if int(r[0]) <= int(ctx.day)]
        changed = bool(matured)
        if matured:
            reserves = [r for r in reserves if int(r[0]) > int(ctx.day)]
            pays += [{"amount": float(r[1]), "paid": 0.0, "due_tick": int(ctx.tick),
                      "tick": int(ctx.tick), "matured": True} for r in matured]
        due = [x for x in pays if float(x["amount"]) > C.EPS
               and int(x["due_tick"]) <= int(ctx.tick)]
        if not due and not changed:
            return []
        owed = sum(float(x["amount"]) for x in due)
        acts, paid, _sliced = C.pay_or_deleverage(
            firm, ctx, owed, "house:claimants", reason="claim", event_kind="CLAIM",
            force_frac=float(firm.params["force_frac"]))
        left = paid
        for x in sorted(due, key=lambda r: int(r["due_tick"])):
            a = min(float(x["amount"]), left)
            x["amount"] = float(x["amount"]) - a
            x["paid"] = float(x.get("paid", 0.0)) + a
            left -= a
        if paid > C.EPS:
            acts.append(C.event("CLAIM", f"{firm.id} paid ${paid:,.0f} of claims",
                                {"paid": round(paid, 2), "owed": round(owed, 2)}))
        new = dict(ins)
        new["payables"] = [x for x in pays if float(x["amount"]) > C.EPS]
        new["reserves"] = reserves
        new["claims_paid"] = float(ins.get("claims_paid", 0.0)) + paid
        return [FirmAction("set_state", data={"ins": new}, note="claims")] + acts

    def _solvency_events(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        ins = self.ins(firm)
        p = firm.params
        sol = self.solvency(firm, ctx)
        r = sol["ratio"]
        state = ("breach" if r < float(p["min_solvency"]) else
                 "warning" if r < float(p["buffer"]) else "active")
        prev = ins.get("solvency_state", "active")
        new = dict(ins)
        new["solvency"] = {k: round(v, 4) for k, v in sol.items()}
        new["solvency_state"] = state
        new["min_ratio"] = round(min(float(ins.get("min_ratio", 999.0)), r), 6)
        acts = [FirmAction("set_state", data={"ins": new})]
        if state != prev:
            data = {"ratio": round(r, 6), "scr": round(sol["scr"], 2),
                    "own_funds": round(sol["own_funds"], 2), "state": state,
                    "from": prev}
            if state == "breach":
                acts.append(C.event("SOLVENCY_BREACH",
                                    f"{firm.id} solvency {r:.1%} is below "
                                    f"{float(p['min_solvency']):.0%}: orders that "
                                    "raise the SCR are rejected", data))
            elif state == "warning":
                acts.append(C.event("SOLVENCY_WARNING",
                                    f"{firm.id} solvency {r:.1%} is below its "
                                    f"{float(p['buffer']):.0%} buffer", data))
            else:
                acts.append(C.event("SOLVENCY_WARNING",
                                    f"{firm.id} solvency {r:.1%} is back above its "
                                    "buffer", {**data, "cleared": True}))
        return acts


def set_hedge_target(firm: Firm, block: str, params: dict, sender: str) -> FirmAction:
    """`set_hedge_target {hr}` (insurer / pension): informational — the
    target interest-rate hedge ratio the firm states (FIRMS panel, grading)."""
    try:
        hr = float(params.get("hr", params.get("hedge_ratio")))
    except (TypeError, ValueError):
        raise FirmError("FIRM_BAD_INSTRUCTION", "hr must be a number")
    if not 0.0 <= hr <= 2.0 or math.isnan(hr):
        raise FirmError("FIRM_BAD_INSTRUCTION", "hr must be in [0, 2]")
    st = dict(firm.state.get(block) or {})
    st["hedge_target"] = hr
    return FirmAction("set_state", data={block: st},
                      note=f"hedge target {hr:.0%} by {sender}")


def register(registry: Any) -> None:
    if TYPE_NAME not in getattr(registry, "firm_types", {}):
        registry.register_firm_type(TYPE_NAME, Insurer())
