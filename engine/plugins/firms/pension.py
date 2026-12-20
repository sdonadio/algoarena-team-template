"""
plugins/firms/pension.py — the `pension` firm type (M27 §27.2): a defined-
benefit plan whose liabilities are benefit promises valued on the curve.

    L   = Σ_t B_t × df(t) × e^{−spread·t}     (+ the indexed share on the real curve × IR)
    FR  = A / L        S = A − L        DV01_L = (L(−1bp) − L(+1bp)) / 2
    HR  = DV01_A / DV01_L                (and an inflation hedge ratio when indexed)
    r_FR,t = (A_t − C_t + P_t) / A_{t−1} − L_t / L_{t−1}     (C contributions, P benefits)

A is the firm's assets (seats + treasury at venue marks), L sits on the
balance sheet as `pension_liabilities`, so equity is the surplus and may be
negative. The pension is SCORED on the funded-ratio return path
Π(1 + r_FR) (published as state["score_nav"], read by
exchange/scoring.scoring_history), which is flow-neutral: a sponsor's
contribution is not performance.

Benefits are due year by year from incorporation; inside a block they are
paid pro rata per period (B_1 × period_days / 252) from the treasury — a
pension needs liquidity too. The sponsor (`house:sponsor`) pays the normal
cost each period (benefits accrue by the same amount) and, while FR < 1,
deficit contributions (L − A) / recovery_periods — doubled below
warning_fr. Below resolution_fr the plan is taken over by a house PBGC-style
insurer (status `resolution`; it ranks last).

Scale: like the insurer, `scale_to_equity: true` sizes the benefits so the
plan opens at `initial_fr` on the venue's capital (the §27.2 defaults are a
100M plan).
"""

from __future__ import annotations

import math
from typing import Any, Sequence

from exchange.firms import (BalanceSheet, Firm, FirmAction, FirmContext,
                            FirmError, FirmTypeBase, generic_sheet)
from plugins.firms import common as C
from plugins.firms.insurer import set_hedge_target

TYPE_NAME = "pension"
FLAG = "extended_firms_enabled"

DEFAULTS: dict[str, Any] = {
    "benefit": 5_000_000.0,          # level benefit per year
    "years": 40,                     # paid in years 1..years
    "growth": 0.0,                   # benefit growth per year
    "discount_spread_bp": 60.0,
    "indexation": 0.0,               # share indexed to CPI (needs funding_enabled)
    "normal_cost_per_period": 200_000.0,
    "recovery_periods": 10,
    "warning_fr": 0.80,
    "resolution_fr": 0.60,
    "target_hr": 0.5,                # readiness PASS bar (§27.15)
    "force_frac": 0.10,
    "scale": 1.0,
    "scale_to_equity": False,
    "initial_fr": 0.95,
    "may_invest_in_funds": False,
}
_BOUNDS = {"benefit": (0.0, 1e12), "years": (1, 100), "growth": (-0.5, 0.5),
           "discount_spread_bp": (-500.0, 2000.0), "indexation": (0.0, 1.0),
           "normal_cost_per_period": (0.0, 1e12), "recovery_periods": (1, 1000),
           "warning_fr": (0.0, 5.0), "resolution_fr": (0.0, 5.0),
           "target_hr": (0.0, 2.0), "force_frac": (0.01, 1.0),
           "scale": (1e-9, 1e6), "initial_fr": (0.05, 5.0)}
_INT = frozenset({"years", "recovery_periods"})


# ---------------------------------------------------------------------------
# The formulas (§27.2)
# ---------------------------------------------------------------------------

def benefit_schedule(benefit: float, years: int, growth: float = 0.0,
                     mult: float = 1.0) -> list[tuple[float, float]]:
    """[(k, B_k)] for k = 1..years: B_k = benefit × (1 + growth)^(k−1) × mult."""
    return [(float(k), float(benefit) * (1.0 + growth) ** (k - 1) * mult)
            for k in range(1, int(years) + 1)]


def liability_pv(flows: Sequence[tuple[float, float]], curve: Any, spread: float,
                 indexation: float = 0.0, real: Any = None,
                 index_ratio: float = 1.0) -> float:
    """L = Σ B_t df(t) e^{−spread t} × (1 − ι) + Σ B_t × IR × df_real(t) e^{−spread t} × ι.

    `real` is a curve-like object with df(t) (the M24 real curve); without
    it the indexed share is discounted on the nominal curve."""
    nominal = sum(b * C.df(curve, t, spread) for t, b in flows if t > 0)
    if indexation <= 0:
        return nominal
    rc = real if real is not None else curve
    idx = sum(b * C.df(rc, t, spread) for t, b in flows if t > 0) * index_ratio
    return nominal * (1.0 - indexation) + idx * indexation


def liability_dv01(flows: Sequence[tuple[float, float]], curve: Any, spread: float,
                   **kw: Any) -> float:
    """(L(−1bp) − L(+1bp)) / 2 on a parallel shift of the nominal curve (the
    real curve moves with it — a nominal rate shock at fixed breakevens)."""
    real = kw.pop("real", None)
    lo = liability_pv(flows, C.Bumped(curve, -1.0), spread,
                      real=C.Bumped(real, -1.0) if real is not None else None, **kw)
    hi = liability_pv(flows, C.Bumped(curve, 1.0), spread,
                      real=C.Bumped(real, 1.0) if real is not None else None, **kw)
    return (lo - hi) / 2.0


def duration(pv: float, dv01: float) -> float:
    """Modified duration in years: DV01 × 1e4 / PV."""
    return dv01 * 1e4 / pv if pv > 0 else 0.0


def funded_ratio(assets: float, liabilities: float) -> float:
    return assets / liabilities if liabilities > 0 else math.inf


def hedge_ratio(dv01_assets: float, dv01_liab: float) -> float:
    return dv01_assets / dv01_liab if dv01_liab > 0 else 0.0


def fr_after_shift(assets: float, dv01_a: float, liab: float, dv01_l: float,
                   bp: float) -> float:
    """First-order FR after a parallel move of `bp` (−50 = a 50 bp rally):
    A − bp × DV01_A over L − bp × DV01_L."""
    return (assets - bp * dv01_a) / (liab - bp * dv01_l)


def fr_return(a_now: float, a_prev: float, l_now: float, l_prev: float,
              contributions: float = 0.0, benefits: float = 0.0) -> float:
    """r_FR = (A_t − C_t + P_t) / A_{t−1} − L_t / L_{t−1} (flow-neutral)."""
    if a_prev <= 0 or l_prev <= 0:
        return 0.0
    return (a_now - contributions + benefits) / a_prev - l_now / l_prev


class RealCurve:
    """Fisher: the real zero = nominal zero − breakeven b(t)."""

    def __init__(self, curve: Any, infl: Any) -> None:
        self.curve, self.infl = curve, infl

    def df(self, t: float) -> float:
        b = float(self.infl.b(t)) if self.infl is not None else 0.0
        return C.df(self.curve, t) * math.exp(b * t)


# ---------------------------------------------------------------------------
# The firm type
# ---------------------------------------------------------------------------

class Pension(FirmTypeBase):
    """A defined-benefit pension plan: benefits on the curve, the sponsor,
    the funded ratio and its hedge ratio."""

    name = TYPE_NAME
    flag = FLAG
    instructions = frozenset({"allocate", "set_hedge_target", "subscribe_fund",
                              "redeem_fund"})
    house_instructions = frozenset()
    event_kinds = frozenset({"longevity_shock"})
    own_capital_events = True

    def validate_params(self, params: dict) -> dict:
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        unknown = set(params) - set(DEFAULTS)
        if unknown:
            raise ValueError(f"unknown pension term(s) {sorted(unknown)} "
                             f"(allowed: {sorted(DEFAULTS)})")
        out = {**DEFAULTS, **params}
        for k, (lo, hi) in _BOUNDS.items():
            out[k] = C.num(out, k, lo, hi)
            if k in _INT:
                out[k] = int(out[k])
        for b in ("scale_to_equity", "may_invest_in_funds"):
            if not isinstance(out[b], bool):
                raise ValueError(f"{b} must be true or false")
        if out["resolution_fr"] > out["warning_fr"]:
            raise ValueError("resolution_fr must be <= warning_fr")
        return out

    @staticmethod
    def pen(firm: Firm) -> dict[str, Any]:
        return firm.state.get("pen") or {}

    def initial_state(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        pen = {"setup": False, "mult": 1.0, "start_day": int(ctx.day),
               "contributions": 0.0, "benefits_paid": 0.0, "period_c": 0.0,
               "period_p": 0.0, "snap_c": 0.0, "snap_p": 0.0, "cpi0": None,
               "funding_state": "active", "hedge_target": None, "history": [],
               "fr_index": 1.0, "last": None}
        firm.state.setdefault("pen", pen)
        # Set-up (the benefit scale, CPI0) is the extension's, once the
        # seats have capital: units are struck on the assets first, so a plan
        # that opens in deficit still has a NAV-unit count to score.
        return [FirmAction("set_state", data={"pen": pen, "score_nav": []})]

    # ── Liabilities ──────────────────────────────────────────────────

    def flows(self, firm: Firm, ctx: FirmContext) -> list[tuple[float, float]]:
        p = firm.params
        pen = self.pen(firm)
        el = (int(ctx.day) - int(pen.get("start_day", ctx.day))) / C.DAYS_PER_YEAR
        sched = benefit_schedule(float(p["benefit"]), int(p["years"]),
                                 float(p["growth"]), float(pen.get("mult", 1.0)))
        return [(t - el, b) for t, b in sched if t - el > 0]

    def _infl(self, ctx: FirmContext) -> tuple[Any, float, Any]:
        """(real curve, index ratio, inflation state) — None / 1.0 without M24."""
        ext = (ctx.ext or {}).get("extended")
        infl = ext.inflation() if ext is not None else None
        return (RealCurve(ctx.curve, infl) if infl is not None else None,
                1.0, infl)

    def _ir(self, firm: Firm, infl: Any) -> float:
        cpi0 = self.pen(firm).get("cpi0")
        if infl is None or not cpi0:
            return 1.0
        return float(infl.cpi_ref) / float(cpi0)

    def liabilities(self, firm: Firm, ctx: FirmContext, curve: Any = None) -> float:
        p = firm.params
        real, _ir, infl = self._infl(ctx)
        return liability_pv(self.flows(firm, ctx), curve if curve is not None else ctx.curve,
                            float(p["discount_spread_bp"]) / 1e4,
                            indexation=float(p["indexation"]), real=real,
                            index_ratio=self._ir(firm, infl))

    def liability_dv01(self, firm: Firm, ctx: FirmContext) -> float:
        p = firm.params
        real, _ir, infl = self._infl(ctx)
        return liability_dv01(self.flows(firm, ctx), ctx.curve,
                              float(p["discount_spread_bp"]) / 1e4,
                              indexation=float(p["indexation"]), real=real,
                              index_ratio=self._ir(firm, infl))

    def liability_ie01(self, firm: Firm, ctx: FirmContext) -> float:
        """The indexed share's gain in value for +1 bp of breakeven ($/bp)."""
        p = firm.params
        iota = float(p["indexation"])
        real, _ir, infl = self._infl(ctx)
        if iota <= 0 or real is None:
            return 0.0
        spread = float(p["discount_spread_bp"]) / 1e4
        ir = self._ir(firm, infl)
        up = sum(b * real.df(t) * math.exp(1e-4 * t) * math.exp(-spread * t)
                 for t, b in self.flows(firm, ctx))
        base = sum(b * real.df(t) * math.exp(-spread * t) for t, b in self.flows(firm, ctx))
        return (up - base) * ir * iota

    def assets(self, firm: Firm) -> float:
        return firm.balance_sheet.total_assets

    def asset_dv01(self, firm: Firm, ctx: FirmContext) -> float:
        ext = (ctx.ext or {}).get("extended")
        return float(ext.exposures(firm)["dv01"]) if ext is not None else 0.0

    def asset_ie01(self, firm: Firm, ctx: FirmContext) -> float:
        ext = (ctx.ext or {}).get("extended")
        return float(ext.exposures(firm).get("ie01", 0.0)) if ext is not None else 0.0

    def revalue(self, firm: Firm, ctx: FirmContext) -> BalanceSheet:
        sheet = generic_sheet(firm, ctx)
        ext = (ctx.ext or {}).get("extended")
        if ext is not None:
            sheet = ext.fund_holdings_sheet(firm, sheet)
        if self.pen(firm).get("setup"):
            sheet.liabilities["pension_liabilities"] = self.liabilities(firm, ctx)
        return sheet

    def metrics(self, firm: Firm, ctx: FirmContext) -> dict[str, float]:
        a = self.assets(firm)
        l = self.liabilities(firm, ctx) if self.pen(firm).get("setup") else 0.0
        d_l = self.liability_dv01(firm, ctx) if l > 0 else 0.0
        d_a = self.asset_dv01(firm, ctx)
        fr = funded_ratio(a, l)
        ie_l = self.liability_ie01(firm, ctx)
        ie_a = self.asset_ie01(firm, ctx)
        return {"assets": a, "liabilities": l, "surplus": a - l,
                "funded_ratio": fr if math.isfinite(fr) else 999.0,
                "dv01_l": d_l, "dv01_a": d_a, "hedge_ratio": hedge_ratio(d_a, d_l),
                "duration": duration(l, d_l), "ie01_l": ie_l, "ie01_a": ie_a,
                "inflation_hedge_ratio": (ie_a / ie_l) if ie_l > 0 else 0.0}

    def capital_requirement(self, firm: Firm, ctx: FirmContext) -> float:
        """The surplus floor (resolution_fr − 1) × L: equity below it means
        FR < resolution_fr (a scored breach)."""
        if not self.pen(firm).get("setup"):
            return 0.0
        return (float(firm.params["resolution_fr"]) - 1.0) * self.liabilities(firm, ctx)

    def aum(self, firm: Firm, ctx: FirmContext) -> float:
        """A pension's AUM is its assets."""
        return self.assets(firm)

    def gross_limit_base(self, firm: Firm) -> float:
        """The relative gross limit is on the assets: the equity is the
        surplus, negative below full funding."""
        return self.assets(firm)

    def extra(self, firm: Firm, ctx: FirmContext) -> dict[str, Any]:
        pen = self.pen(firm)
        m = self.metrics(firm, ctx)
        return {"pension": {
            **{k: round(v, 6 if k in ("funded_ratio", "hedge_ratio",
                                      "inflation_hedge_ratio") else 2)
               for k, v in m.items()},
            "warning_fr": float(firm.params["warning_fr"]),
            "resolution_fr": float(firm.params["resolution_fr"]),
            "target_hr": float(firm.params["target_hr"]),
            "indexation": float(firm.params["indexation"]),
            "funding_state": pen.get("funding_state", "active"),
            "contributions": round(float(pen.get("contributions", 0.0)), 2),
            "benefits_paid": round(float(pen.get("benefits_paid", 0.0)), 2),
            "fr_index": round(float(pen.get("fr_index", 1.0)), 8),
            "benefit_mult": round(float(pen.get("mult", 1.0)), 8),
            "hedge_target": pen.get("hedge_target"),
            "history": list(pen.get("history") or [])[-30:]}}

    # ── Instructions ─────────────────────────────────────────────────

    def on_instruction(self, firm: Firm, sender: str, action: str, params: dict,
                       ctx: FirmContext) -> list[FirmAction]:
        if action == "set_hedge_target":
            return [set_hedge_target(firm, "pen", params, sender)]
        if action in ("subscribe_fund", "redeem_fund"):
            from plugins.firms.fund_of_funds import fund_instruction
            return fund_instruction(firm, sender, action, params, ctx)
        raise FirmError("FIRM_UNKNOWN_ACTION", f"pensions take no {action!r}")

    # ── Period close: contributions, normal cost, funding state ──────

    def on_period_close(self, firm: Firm, period: int,
                        ctx: FirmContext) -> list[FirmAction]:
        pen = dict(self.pen(firm))
        if not pen.get("setup"):
            return []
        p = firm.params
        m = self.metrics(firm, ctx)
        a, l = m["assets"], m["liabilities"]
        fr = m["funded_ratio"]
        mult = float(pen.get("mult", 1.0))
        unit = float(p["benefit"]) * mult
        nc = float(p["normal_cost_per_period"]) * self._money_scale(firm)
        deficit = (l - a) / float(p["recovery_periods"]) if l > a else 0.0
        warn = fr < float(p["warning_fr"])
        if warn:
            deficit *= 2.0                       # FUNDING_WARNING: contributions double
        contrib = nc + deficit
        acts: list[FirmAction] = []
        if contrib > C.EPS:
            acts.append(FirmAction("transfer", contrib, "USD", src="house:sponsor",
                                   dst=f"treasury:{firm.id}",
                                   note=f"sponsor contribution period {period}"))
            acts.append(C.event("CONTRIBUTION", f"{firm.id}: sponsor pays "
                                f"${contrib:,.0f} (normal cost ${nc:,.0f}, deficit "
                                f"${deficit:,.0f})",
                                {"amount": round(contrib, 2), "normal_cost": round(nc, 2),
                                 "deficit": round(deficit, 2), "funded_ratio": round(fr, 6),
                                 "doubled": warn}))
        # Normal cost: new benefits accrue by the same amount (L up by nc).
        if nc > 0 and l > 0:
            mult *= 1.0 + nc / l
        # Benefits due this period, pro rata (B_1 × period_days / 252).
        pdays = int((ctx.block or {}).get("period_days", 2) or 1)
        b1 = self.flows(firm, ctx)[0][1] if self.flows(firm, ctx) else unit
        benefit = b1 * pdays / C.DAYS_PER_YEAR
        state = ("resolution" if fr < float(p["resolution_fr"]) else
                 "warning" if warn else "active")
        prev = pen.get("funding_state", "active")
        hist = (list(pen.get("history") or []) + [{
            "period": period, "tick": ctx.tick, "assets": round(a, 2),
            "liabilities": round(l, 2), "funded_ratio": round(fr, 6),
            "hedge_ratio": round(m["hedge_ratio"], 6),
            "contribution": round(contrib, 2), "benefit": round(benefit, 2)}])[-60:]
        pen.update({"mult": mult, "funding_state": state, "history": hist,
                    "contributions": float(pen.get("contributions", 0.0)) + contrib,
                    "snap_c": float(pen.get("snap_c", 0.0)) + contrib,
                    "snap_nc": float(pen.get("snap_nc", 0.0)) + (nc if l > 0 else 0.0),
                    "benefit_due": float(pen.get("benefit_due", 0.0)) + benefit,
                    "min_fr": round(min(float(pen.get("min_fr", 999.0)), fr), 6),
                    "close_hr": round(m["hedge_ratio"], 6),
                    "resolution_due": bool(pen.get("resolution_due"))
                    or state == "resolution"})
        acts.insert(0, FirmAction("set_state", data={"pen": pen},
                                  note=f"pension period {period} close"))
        if warn and prev != "warning" and state != "resolution":
            acts.append(C.event("FUNDING_WARNING", f"{firm.id} funded ratio "
                                f"{fr:.1%} is below {float(p['warning_fr']):.0%}: "
                                "sponsor contributions double",
                                {"funded_ratio": round(fr, 6),
                                 "warning_fr": float(p["warning_fr"])}))
        flows = dict(firm.state.get("period_flows") or {})
        flows.update({"funded_ratio": round(fr, 6), "hedge_ratio": round(m["hedge_ratio"], 6),
                      "contribution": round(contrib, 2), "benefit": round(benefit, 2)})
        acts.append(FirmAction("set_state", data={"period_flows": flows}))
        return acts

    def _money_scale(self, firm: Firm) -> float:
        """The factor the money terms carry (the set-up scale)."""
        return float(self.pen(firm).get("scale", firm.params.get("scale", 1.0)) or 1.0)

    # ── Benefits paid, longevity ─────────────────────────────────────

    def on_tick(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        pen = self.pen(firm)
        owed = float(pen.get("benefit_due", 0.0) or 0.0)
        if not pen.get("setup") or owed <= C.EPS:
            return []
        acts, paid, _sl = C.pay_or_deleverage(
            firm, ctx, owed, "house:retirees", reason="benefits",
            event_kind="BENEFIT_PAYMENT", force_frac=float(firm.params["force_frac"]))
        if paid <= C.EPS and not acts:
            return []
        new = dict(pen)
        new["benefit_due"] = owed - paid
        new["benefits_paid"] = float(pen.get("benefits_paid", 0.0)) + paid
        new["snap_p"] = float(pen.get("snap_p", 0.0)) + paid
        out = [FirmAction("set_state", data={"pen": new}, note="benefits")] + acts
        if paid > C.EPS:
            out.append(C.event("BENEFIT_PAYMENT", f"{firm.id} paid ${paid:,.0f} of "
                               "pension benefits", {"paid": round(paid, 2),
                                                    "owed": round(owed, 2)}))
        return out

    def on_scenario_event(self, firm: Firm, event: dict,
                          ctx: FirmContext) -> list[FirmAction]:
        if event.get("kind") != "longevity_shock":
            return []
        pen = dict(self.pen(firm))
        pct = float(event.get("pct", 0.0) or 0.0)
        if not pen.get("setup") or not pct:
            return []
        l0 = self.liabilities(firm, ctx)
        pen["mult"] = float(pen.get("mult", 1.0)) * (1.0 + pct)
        return [FirmAction("set_state", data={"pen": pen}, note=f"longevity {pct:+.1%}"),
                C.event("LONGEVITY", f"{firm.id}: retirees live longer — every future "
                        f"benefit × {1 + pct:.3f} (L ${l0:,.0f} → ${l0 * (1 + pct):,.0f})",
                        {"pct": pct, "liabilities_before": round(l0, 2),
                         "liabilities_after": round(l0 * (1 + pct), 2)})]


def register(registry: Any) -> None:
    if TYPE_NAME not in getattr(registry, "firm_types", {}):
        registry.register_firm_type(TYPE_NAME, Pension())
