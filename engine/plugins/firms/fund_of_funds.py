"""
plugins/firms/fund_of_funds.py — the `fund_of_funds` firm type (M27 §27.3)
and the fund-investment channel insurers and pensions may share.

A fund of funds is a hedge fund (M18: house LPs, 2/20 → here 1/10, gates,
redemptions) whose assets are allocations to OTHER student funds:

    subscribe_fund {target, amount}      redeem_fund {target, amount | units}

The engine converts them into M18's house-only `subscribe` / `redeem` on
the target ON THE INVESTOR'S BEHALF (plugins/firms/extended.py): the cash
leaves the investor's treasury into an escrow house account
`house:fof_<investor>` at once, and the target strikes it at its NEXT period
close with its own notice and gate — the escrow account is the LP line
`fof_<investor>` in the target's ledger. Redemption proceeds land in the
same account and are swept back to the investor's treasury. No student
message ever reaches a target's LP ledger directly (`subscribe` / `redeem`
stay house-only, FIRM_FORBIDDEN).

Constraints (engine-checked): the target is a `hedge_fund` or
`multi_strategy` firm with no owner in common with the investor; one
investor holds ≤ max_holding_frac (20%) of a target's NAV, all investors
together ≤ max_total_frac (50%); targets cannot invest in funds, so cycles
are impossible by construction.

Marks: holdings at each target's last published NAV per unit (its last
period close — stale between closes, visibly). Fees: the investor charges
its own on top of the targets' — the double layer:

    net = (gross − mgmt) × (1 − perf)        10% → 6.40% after 2/20 → 4.86% after 1/10
"""

from __future__ import annotations

from typing import Any

from exchange.firms import Firm, FirmAction, FirmContext, FirmError
from exchange.firm_types.hedge_fund import HedgeFund, PARAM_DEFAULTS
from plugins.firms import common as C

TYPE_NAME = "fund_of_funds"
FLAG = "extended_firms_enabled"
TARGET_TYPES = frozenset({"hedge_fund", "multi_strategy"})
INVESTOR_TYPES = frozenset({"fund_of_funds", "insurer", "pension"})
FUND_ACTIONS = frozenset({"subscribe_fund", "redeem_fund"})
FOF_DEFAULTS = {"max_holding_frac": 0.20, "max_total_frac": 0.50}


def net_of_fees(gross: float, mgmt: float, perf: float) -> float:
    """One year's return to the LP after a mgmt fee on the starting NAV and
    a performance fee on what is left above zero (no hurdle, HWM at start)."""
    after = gross - mgmt
    return after * (1.0 - perf) if after > 0 else after


def double_layer(gross: float, target_fees: tuple[float, float] = (0.02, 0.20),
                 fof_fees: tuple[float, float] = (0.01, 0.10)) -> tuple[float, float]:
    """(return to the FoF, return to the FoF's LPs) for a gross target return."""
    to_fof = net_of_fees(gross, *target_fees)
    return to_fof, net_of_fees(to_fof, *fof_fees)


def lp_id_of(investor_id: str) -> str:
    """The investor's line in a target's LP ledger (and its escrow account)."""
    return f"fof_{investor_id}"


def fund_instruction(firm: Firm, sender: str, action: str, params: dict,
                     ctx: FirmContext) -> list[FirmAction]:
    """subscribe_fund / redeem_fund for any investor type. Validates with the
    extension's read-only views, moves the escrow cash and queues the
    request the extension turns into the target's own subscribe / redeem."""
    ext = (ctx.ext or {}).get("extended")
    if ext is None or not ext.active:
        raise FirmError("FIRM_FORBIDDEN", "fund investments need extended_firms_enabled")
    if firm.type != TYPE_NAME and not firm.params.get("may_invest_in_funds"):
        raise FirmError("FIRM_FORBIDDEN", f"{firm.id} may not invest in funds "
                        "(its type block does not set may_invest_in_funds)")
    target_id = str(params.get("target") or "")
    target = ext.fe.firms.get(target_id)
    if target is None or not target.live:
        raise FirmError("FIRM_BAD_INSTRUCTION", f"no live fund {target_id!r}")
    if target.type not in TARGET_TYPES:
        raise FirmError("FIRM_FORBIDDEN", f"{target_id} is a {target.type}: only "
                        "hedge_fund and multi_strategy firms take fund investments")
    if target.id == firm.id or set(target.owner_team_ids) & set(firm.owner_team_ids):
        raise FirmError("FIRM_FORBIDDEN", f"{target_id} has an owner in common with "
                        f"{firm.id} — a team cannot invest in its own fund")
    lp = lp_id_of(firm.id)
    st = dict(firm.state.get("fof") or {})
    pending = dict(st.get("pending") or {})
    if action == "subscribe_fund":
        amount = C.positive(params.get("amount"), "amount")
        cash = float(firm.treasury_by_ccy.get("USD", 0.0))
        if amount > cash + C.EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION", f"{firm.id} treasury holds "
                            f"${cash:,.2f} — cannot subscribe ${amount:,.2f}")
        nav = max(0.0, target.balance_sheet.equity)
        held = ext.holding_value(firm.id, target) + float(pending.get(target.id, 0.0))
        cap = float(firm.params.get("max_holding_frac", FOF_DEFAULTS["max_holding_frac"]))
        if held + amount > cap * nav + C.EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION", f"{firm.id} would hold "
                            f"${held + amount:,.0f} of {target.id} — over "
                            f"{cap:.0%} of its NAV ${nav:,.0f}")
        all_in = ext.all_investor_value(target) + amount
        tot = float(firm.params.get("max_total_frac", FOF_DEFAULTS["max_total_frac"]))
        if all_in > tot * nav + C.EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION", f"fund investors would hold "
                            f"${all_in:,.0f} of {target.id} — over {tot:.0%} of its "
                            f"NAV ${nav:,.0f}")
        pending[target.id] = round(float(pending.get(target.id, 0.0)) + amount, 4)
        st["pending"] = pending
        st["requests"] = list(st.get("requests") or []) + [
            {"op": "subscribe", "target": target.id, "amount": round(amount, 4),
             "tick": ctx.tick}]
        return [FirmAction("transfer", amount, "USD", src=f"treasury:{firm.id}",
                           dst=f"house:{lp}", note=f"subscribe_fund {target.id} (escrow)"),
                FirmAction("set_state", data={"fof": st}),
                C.event("FUND_SUBSCRIPTION", f"{firm.id} subscribes ${amount:,.0f} to "
                        f"{target.id}, struck at its next period close",
                        {"target": target.id, "amount": round(amount, 2), "by": sender})]
    if action == "redeem_fund":
        units = ext.holding_units(firm.id, target)
        if units <= 0:
            raise FirmError("FIRM_BAD_INSTRUCTION", f"{firm.id} holds no units of {target.id}")
        req: dict[str, Any] = {"op": "redeem", "target": target.id, "tick": ctx.tick}
        if params.get("units") is not None:
            req["units"] = min(units, C.positive(params.get("units"), "units"))
        else:
            req["amount"] = round(C.positive(params.get("amount"), "amount"), 4)
        st["requests"] = list(st.get("requests") or []) + [req]
        return [FirmAction("set_state", data={"fof": st}),
                C.event("FUND_REDEMPTION", f"{firm.id} asks to redeem from {target.id} "
                        "at its next period close",
                        {"target": target.id, **{k: req[k] for k in ("units", "amount")
                                                 if k in req}, "by": sender})]
    raise FirmError("FIRM_UNKNOWN_ACTION", f"no {action!r}")


class FundOfFunds(HedgeFund):
    """A hedge fund whose assets are allocations to other students' funds."""

    name = TYPE_NAME
    flag = FLAG
    instructions = HedgeFund.instructions | FUND_ACTIONS

    def validate_params(self, params: dict) -> dict:
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        own = {k: params[k] for k in FOF_DEFAULTS if k in params}
        rest = {"mgmt_fee": 0.01, "perf_fee": 0.10,
                **{k: v for k, v in params.items() if k not in FOF_DEFAULTS}}
        out = super().validate_params(rest)
        for k, d in FOF_DEFAULTS.items():
            v = own.get(k, d)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 1:
                raise ValueError(f"{k} must be in (0, 1]")
            out[k] = float(v)
        return out

    def revalue(self, firm: Firm, ctx: FirmContext):
        sheet = super().revalue(firm, ctx)
        ext = (ctx.ext or {}).get("extended")
        return ext.fund_holdings_sheet(firm, sheet) if ext is not None else sheet

    def on_instruction(self, firm: Firm, sender: str, action: str, params: dict,
                       ctx: FirmContext) -> list[FirmAction]:
        if action in FUND_ACTIONS:
            return fund_instruction(firm, sender, action, params, ctx)
        return super().on_instruction(firm, sender, action, params, ctx)

    def extra(self, firm: Firm, ctx: FirmContext) -> dict[str, Any]:
        out = super().extra(firm, ctx)
        ext = (ctx.ext or {}).get("extended")
        if ext is not None:
            out["fof"] = ext.holdings_panel(firm)
        return out


assert set(FOF_DEFAULTS).isdisjoint(PARAM_DEFAULTS)


def register(registry: Any) -> None:
    if TYPE_NAME not in getattr(registry, "firm_types", {}):
        registry.register_firm_type(TYPE_NAME, FundOfFunds())
