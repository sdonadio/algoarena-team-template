"""
plugins/firms/multi_strategy.py — the `multi_strategy` firm type (M27 §27.3):
a multi-manager hedge fund whose seats are PODS.

LPs, fees and redemptions are M18's (MultiStrategy(HedgeFund)). Each seat is
a pod with allocated capital K_p (its net worth at the period start plus the
capital moved to it since — `allocate`, sweeps, payouts), and:

    limits   gross ≤ pod_gross_mult × K_p (4.0; halved after a cut; a team
             may tighten it with set_pod_limits), and the firm's DV01 / vega
             limits split pro rata to K_p                     → POD_LIMIT
    DD_p ≥ pod_cut_dd  (5%)    half of the pod's free cash swept to the
                               treasury, its limits halved         POD_CUT
    DD_p ≥ pod_stop_dd (7.5%)  flattened in force_frac slices and frozen for
                               the rest of the period              POD_STOP
    period close   each pod is paid pod_payout (20%) of its OWN positive
                   P&L, whatever the other pods did               POD_PAYOUT

DD_p is the drawdown of the pod's flow-adjusted equity (net worth minus
capital moved in) from its peak this period. The netting lesson: pods +6M,
+4M, −8M ⇒ the fund made +2M, the pods are paid 2.0M ⇒ nothing is left for
the fund's LPs.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

import exchange.config as config
from exchange.firms import BalanceSheet, Firm, FirmAction, FirmContext, FirmError
from exchange.firm_types.hedge_fund import HedgeFund
from plugins.firms import common as C

TYPE_NAME = "multi_strategy"
FLAG = "extended_firms_enabled"
POD_DEFAULTS = {"pod_gross_mult": 4.0, "pod_cut_dd": 0.05, "pod_stop_dd": 0.075,
                "pod_payout": 0.20}
_POD_BOUNDS = {"pod_gross_mult": (0.1, 20.0), "pod_cut_dd": (0.001, 1.0),
               "pod_stop_dd": (0.001, 1.0), "pod_payout": (0.0, 1.0)}


def pod_payouts(pnls: Mapping[str, float], payout: float) -> dict[str, float]:
    """Each pod's payout: payout × its own positive P&L."""
    return {k: payout * max(0.0, float(v)) for k, v in pnls.items()}


def netting(pnls: Mapping[str, float], payout: float) -> tuple[float, float, float]:
    """(fund P&L, total pod payouts, left for the LPs before fees)."""
    fund = sum(float(v) for v in pnls.values())
    paid = sum(pod_payouts(pnls, payout).values())
    return fund, paid, fund - paid


def drawdown(peak: float, equity: float) -> float:
    """1 − equity / peak (0 at or above the peak, or with no peak)."""
    return max(0.0, 1.0 - equity / peak) if peak > 0 else 0.0


class MultiStrategy(HedgeFund):
    """M18 hedge fund + pods with their own capital, limits and stops."""

    name = TYPE_NAME
    flag = FLAG
    instructions = HedgeFund.instructions | {"set_pod_limits"}

    def validate_params(self, params: dict) -> dict:
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        own = {k: params[k] for k in POD_DEFAULTS if k in params}
        out = super().validate_params({k: v for k, v in params.items()
                                       if k not in POD_DEFAULTS})
        for k, d in POD_DEFAULTS.items():
            v = own.get(k, d)
            lo, hi = _POD_BOUNDS[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise ValueError(f"{k} must be in [{lo:g}, {hi:g}]")
            out[k] = float(v)
        if out["pod_stop_dd"] < out["pod_cut_dd"]:
            raise ValueError("pod_stop_dd must be >= pod_cut_dd")
        return out

    # ── Pod book-keeping ─────────────────────────────────────────────

    @staticmethod
    def pods(firm: Firm) -> dict[str, dict[str, Any]]:
        return firm.state.get("pods") or {}

    @staticmethod
    def pod_view(pod: Mapping[str, Any], nw: float) -> dict[str, float]:
        """K, flow-adjusted equity, P&L and drawdown of one pod at net worth nw."""
        flows = float(pod.get("flows", 0.0))
        k = float(pod.get("start", 0.0)) + flows
        eq = nw - flows
        peak = max(float(pod.get("peak", 0.0)), eq)
        return {"K": k, "equity": eq, "pnl": eq - float(pod.get("start", 0.0)),
                "peak": peak, "dd": drawdown(peak, eq)}

    def pod_limits(self, firm: Firm, bot: str, firm_limits: Mapping[str, float]
                   ) -> dict[str, float]:
        """gross / dv01 / vega limits of one pod (K_p ≤ 0 ⇒ all 0)."""
        pods = self.pods(firm)
        pod = pods.get(bot) or {}
        k = float(pod.get("start", 0.0)) + float(pod.get("flows", 0.0))
        if k <= 0:
            return {"gross": 0.0, "dv01": 0.0, "vega": 0.0}
        mult = min(float(firm.params["pod_gross_mult"]),
                   float(pod.get("gross_mult") or firm.params["pod_gross_mult"]))
        if pod.get("cut"):
            mult *= 0.5
        total_k = sum(max(0.0, float(p.get("start", 0.0)) + float(p.get("flows", 0.0)))
                      for p in pods.values()) or k
        share = k / total_k
        out = {"gross": mult * k}
        for name in ("dv01", "vega"):
            if name in firm_limits:
                out[name] = float(firm_limits[name]) * share * (0.5 if pod.get("cut") else 1.0)
        return out

    def _ensure(self, firm: Firm, ctx: FirmContext) -> dict[str, dict[str, Any]]:
        pods = {k: dict(v) for k, v in self.pods(firm).items()}
        for b in firm.seats:
            v = ctx.seat_view(b)
            if v.connected and b not in pods:
                pods[b] = {"start": v.net_worth, "flows": 0.0, "peak": v.net_worth,
                           "cut": False, "stopped": False, "gross_mult": None,
                           "paid": 0.0}
        return pods

    # ── Hooks ────────────────────────────────────────────────────────

    def on_instruction(self, firm: Firm, sender: str, action: str, params: dict,
                       ctx: FirmContext) -> list[FirmAction]:
        if action != "set_pod_limits":
            return super().on_instruction(firm, sender, action, params, ctx)
        pod = str(params.get("pod") or params.get("seat") or "")
        if pod not in firm.seats:
            raise FirmError("FIRM_BAD_INSTRUCTION", f"{pod!r} is not a pod of {firm.id}")
        try:
            mult = float(params.get("gross_mult"))
        except (TypeError, ValueError):
            raise FirmError("FIRM_BAD_INSTRUCTION", "gross_mult must be a number")
        top = float(firm.params["pod_gross_mult"])
        if not 0 < mult <= top or math.isnan(mult):
            raise FirmError("FIRM_BAD_INSTRUCTION", f"gross_mult must be in (0, {top:g}] "
                            "— a team may tighten a pod's limit, never widen it")
        pods = self._ensure(firm, ctx)
        pods.setdefault(pod, {"start": 0.0, "flows": 0.0, "peak": 0.0})["gross_mult"] = mult
        return [FirmAction("set_state", data={"pods": pods},
                           note=f"pod {pod} gross limit {mult:g}x by {sender}")]

    def on_tick(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        acts = super().on_tick(firm, ctx)
        if ctx.tick % config.FIRM_REVALUE_TICKS != 0:
            stopped = [b for b, p in self.pods(firm).items() if p.get("stopped")
                       and any(ctx.seat_view(b).positions.values())]
            return acts + self._flatten(firm, stopped)
        pods = self._ensure(firm, ctx)
        p = firm.params
        out: list[FirmAction] = []
        changed = False
        for b, pod in sorted(pods.items()):
            v = ctx.seat_view(b)
            if not v.connected:
                continue
            pv = self.pod_view(pod, v.net_worth)
            if pv["peak"] > float(pod.get("peak", 0.0)) + 1e-9:
                pod["peak"] = pv["peak"]
                changed = True
            if pod.get("stopped"):
                continue
            if pv["dd"] >= float(p["pod_stop_dd"]):
                pod["stopped"] = True
                pod["cut"] = True
                changed = True
                out.append(C.event("POD_STOP", f"{firm.id} pod {b} is down "
                                   f"{pv['dd']:.1%} from its peak: flattened and frozen "
                                   "for the rest of the period",
                                   {"pod": b, "dd": round(pv["dd"], 6),
                                    "K": round(pv["K"], 2), "pnl": round(pv["pnl"], 2)}))
            elif pv["dd"] >= float(p["pod_cut_dd"]) and not pod.get("cut"):
                pod["cut"] = True
                changed = True
                free = max(0.0, float(v.cash_by_ccy.get("USD", 0.0)) - v.maintenance)
                take = 0.5 * free
                if take > C.EPS:
                    out.append(FirmAction("transfer", take, "USD", src=f"seat:{b}",
                                          dst=f"treasury:{firm.id}",
                                          data={"flow_adjust": True},
                                          note=f"pod cut {b}"))
                out.append(C.event("POD_CUT", f"{firm.id} pod {b} is down "
                                   f"{pv['dd']:.1%}: half its free cash "
                                   f"(${take:,.0f}) back to the treasury, limits halved",
                                   {"pod": b, "dd": round(pv["dd"], 6),
                                    "swept": round(take, 2), "K": round(pv["K"], 2)}))
        if changed or pods != self.pods(firm):
            out.insert(0, FirmAction("set_state", data={"pods": pods}))
        stopped = [b for b, q in pods.items() if q.get("stopped")
                   and any(ctx.seat_view(b).positions.values())]
        return acts + out + self._flatten(firm, stopped)

    def _flatten(self, firm: Firm, seats: list[str]) -> list[FirmAction]:
        if not seats:
            return []
        return [FirmAction("deleverage", data={
            "frac": float(firm.params.get("force_frac", 0.10)), "reason": "pod_stop",
            "seats": sorted(seats)}, note="pod stop: flatten")]

    def on_period_close(self, firm: Firm, period: int,
                        ctx: FirmContext) -> list[FirmAction]:
        pods = self._ensure(firm, ctx)
        pnls = {}
        for b, pod in pods.items():
            v = ctx.seat_view(b)
            if v.connected:
                pnls[b] = self.pod_view(pod, v.net_worth)["pnl"]
        pay = pod_payouts(pnls, float(firm.params["pod_payout"]))
        total = sum(pay.values())
        acts: list[FirmAction] = []
        if total > C.EPS:
            acts += self._pay(firm, ctx, pay)
            acts.append(C.event("POD_PAYOUT", f"{firm.id} period {period}: pods paid "
                                f"${total:,.0f} on their own P&L (fund "
                                f"${sum(pnls.values()):,.0f})",
                                {"period": period, "payouts": {k: round(v, 2) for k, v
                                                               in pay.items() if v > 0},
                                 "pnl": {k: round(v, 2) for k, v in pnls.items()},
                                 "fund_pnl": round(sum(pnls.values()), 2),
                                 "total": round(total, 2)}))
        # Fees on the NAV after the payouts leave the fund.
        saved = firm.balance_sheet
        firm.balance_sheet = BalanceSheet(
            assets=dict(saved.assets),
            liabilities={**saved.liabilities, "pod_payouts": total},
            rwa=saved.rwa, gross=saved.gross)
        try:
            acts += super().on_period_close(firm, period, ctx)
        finally:
            firm.balance_sheet = saved
        # New period: K_p = net worth now (after payouts — counted as flows).
        fresh = {}
        for b, pod in pods.items():
            v = ctx.seat_view(b)
            nw = v.net_worth if v.connected else float(pod.get("start", 0.0))
            seat_paid = sum(a.amount for a in acts if a.kind == "fee"
                            and a.src == f"seat:{b}" and a.note.startswith("pod payout"))
            nw -= seat_paid
            fresh[b] = {"start": nw, "flows": 0.0, "peak": nw, "cut": False,
                        "stopped": False, "gross_mult": pod.get("gross_mult"),
                        "paid": float(pod.get("paid", 0.0)) + pay.get(b, 0.0),
                        "last_pnl": round(pnls.get(b, 0.0), 2)}
        acts.append(FirmAction("set_state", data={"pods": fresh, "pods_reset_tick": ctx.tick},
                               note=f"pods reset period {period}"))
        return acts

    def _pay(self, firm: Firm, ctx: FirmContext, pay: Mapping[str, float]) -> list[FirmAction]:
        """Pod payouts leave the fund (→ house:pod_payouts): from the
        treasury first, then from each pod's own cash."""
        treas = float(firm.treasury_by_ccy.get("USD", 0.0))
        acts = []
        for b, amt in sorted(pay.items()):
            if amt <= C.EPS:
                continue
            from_t = min(treas, amt)
            if from_t > C.EPS:
                acts.append(FirmAction("fee", from_t, "USD", src=f"treasury:{firm.id}",
                                       dst="house:pod_payouts",
                                       note=f"pod payout {b} (treasury)"))
                treas -= from_t
            rest = amt - from_t
            if rest > C.EPS and ctx.seat_view(b).connected:
                acts.append(FirmAction("fee", rest, "USD", src=f"seat:{b}",
                                       dst="house:pod_payouts", note=f"pod payout {b}"))
        return acts

    def extra(self, firm: Firm, ctx: FirmContext) -> dict[str, Any]:
        out = super().extra(firm, ctx)
        rows = {}
        lims = dict((ctx.block or {}).get("limits") or {})
        for b, pod in sorted(self.pods(firm).items()):
            v = ctx.seat_view(b)
            pv = self.pod_view(pod, v.net_worth if v.connected else 0.0)
            rows[b] = {"K": round(pv["K"], 2), "pnl": round(pv["pnl"], 2),
                       "dd": round(pv["dd"], 6), "gross": round(v.gross, 2),
                       "limits": {k: round(x, 2) for k, x in
                                  self.pod_limits(firm, b, lims).items()},
                       "cut": bool(pod.get("cut")), "stopped": bool(pod.get("stopped")),
                       "paid": round(float(pod.get("paid", 0.0)), 2)}
        out["pods"] = rows
        return out


def register(registry: Any) -> None:
    if TYPE_NAME not in getattr(registry, "firm_types", {}):
        registry.register_firm_type(TYPE_NAME, MultiStrategy())
