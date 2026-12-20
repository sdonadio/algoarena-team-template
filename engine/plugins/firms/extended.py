"""
plugins/firms/extended.py — the FirmEngine extension for M27's firm
mechanisms (`FirmEngine.ext["extended"]`).

The four M27 firm types are pure hooks (§17.1). What they cannot do alone
lives here, with server access:

    exposures(firm)     equity (G10 / EM, ETF look-through), bonds (MV,
                        spread duration, rating), asset DV01 and IE01 — the
                        SCR and hedge-ratio inputs, cached per tick
    set-up              scale_to_equity insurers / pensions, once the seats
                        have capital; the pension's CPI0
    resolution          insurer / pension status → `resolution` (RESOLUTION)
    fund investments    subscribe_fund / redeem_fund requests turned into the
                        target's own subscribe / redeem; escrow sweeps; marks
    pods                capital flows into / out of each pod (on_action),
                        POD_LIMIT / frozen-pod and insurer CAPITAL_BREACH
                        checks on the order path
    pension scoring     the funded-ratio return index → state["score_nav"]
    sub lines (§27.6)   offers, accept, draw, repay, interest, step-in
    deposit insurance (§27.7)   premiums at bank period closes, insured_frac
    mergers (§27.8)     the teacher verb, effective at the next close

Inert (every hook returns at once) unless the week turns
extended_firms_enabled on. Holds no state of its own: everything lives in
firm.state, so the season file gains no key.
"""

from __future__ import annotations

import logging
import math
from typing import Any

import exchange.config as config
import exchange.fx_ledger as fx_ledger
import exchange.instruments as instruments
from exchange.firms import Firm, FirmAction, FirmError
from shared.messages import ErrorMsg

from plugins.firms import FLAG
from plugins.firms import common as C
from plugins.firms import deposit_insurance as DI
from plugins.firms import sub_lines as SL
from plugins.firms.fund_of_funds import INVESTOR_TYPES, TARGET_TYPES, lp_id_of

logger = logging.getLogger("plugins.firms.extended")

EXT_ACTIONS = {"draw_line": "private_capital", "repay_line": "private_capital",
               "accept_sub_line": "bank"}
TEACHER_VERBS = frozenset({"offer_sub_line", "merge"})
SCORE_PATH_MAX = 2000


class ExtendedFirms:
    """M27's server-side firm machinery (see the module docstring)."""

    TEACHER_VERBS = TEACHER_VERBS

    def __init__(self, engine: Any) -> None:
        self.fe = engine
        self.s = engine.s
        self.active = False
        self.di: dict[str, Any] = {}             # firms.deposit_insurance (validated)
        self.sl: dict[str, Any] = {}             # firms.sub_lines (validated)
        self._exp_cache: dict[str, tuple[int, dict]] = {}
        self.perf = {"s": 0.0, "ticks": 0}

    # ── Lifecycle (the FirmEngine extension interface) ───────────────

    def reset(self) -> None:
        self._exp_cache.clear()

    def configure(self, scen: Any) -> None:
        self.active = bool(scen.flag(FLAG)) and bool(scen.flag("firms_enabled"))
        block = dict(getattr(scen, "firms", {}) or {}) if self.active else {}
        self.di = dict(block.get("deposit_insurance") or {})
        self.sl = dict(block.get("sub_lines") or {})
        bank = getattr(self.fe, "bank", None)
        if bank is not None:
            # §27.7 insured_frac: the bank engine asks before each depositor flow.
            bank.flow_damping = self._damp if self.active and self.di.get(
                "insured_frac") is not None else None

    def post_configure(self) -> None:
        if not self.active:
            return
        for offer in self.sl.get("offers") or []:
            ok, detail = self.offer_sub_line(str(offer.get("pc_firm", "")),
                                             str(offer.get("bank") or "house"))
            if not ok:
                logger.info("sub line offer skipped: %s", detail)

    def on_incorporated(self, firm: Firm) -> None:
        return None

    def drain(self) -> None:
        if not self.active:
            return
        for firm in list(self.fe.firms.values()):
            fof = firm.state.get("fof")
            if fof and fof.get("requests"):
                self._drain_fund_requests(firm)

    async def deliver(self) -> None:
        return None

    def on_fill(self, bot_id: str, spec: Any, qty: int, price: float) -> None:
        if self.active:
            self._exp_cache.pop(self.fe.seat_firm.get(bot_id, ""), None)

    def may_reduce(self, symbol: str, team_pos: int, worst_team: int) -> bool:
        return False

    def to_dict(self) -> dict[str, Any]:
        return {}

    def restore(self, raw: Any) -> None:
        return None

    # ── The clock ────────────────────────────────────────────────────

    def on_tick(self) -> None:
        if not self.active:
            return
        import time
        t0 = time.perf_counter()
        tick = int(self.s.tick)
        for firm in list(self.fe.firms.values()):
            if not firm.live:
                continue
            if firm.type in ("insurer", "pension"):
                self._setup(firm)
                self._resolution(firm)
            if firm.state.get("fof"):
                self._reconcile_escrow(firm)
            if firm.type == "private_capital" and firm.state.get("sub_line"):
                self._line_tick(firm, tick)
        self.perf["s"] += time.perf_counter() - t0
        self.perf["ticks"] += 1

    def on_day(self, day: int) -> None:
        if not self.active:
            return
        self._merges_due(day)
        if self.di and self.di.get("mode", "flat") != "flat":
            bank = getattr(self.fe, "bank", None)
            if bank is not None and bank.active:
                for b in bank.banks():
                    if b.live and b.status != "resolution" and bank._closes(b, day):
                        self._di_premium(b)

    def on_snapshot(self, firm: Firm) -> None:
        if not self.active:
            return
        if firm.type == "pension":
            self._pension_snapshot(firm)
        if firm.type == "bank" and self.di.get("mode") == "merton":
            path = firm.state.setdefault("di_assets", [])
            path.append(round(firm.balance_sheet.total_assets, 2))
            del path[:-200]

    # ── Exposures (SCR / HR inputs) ──────────────────────────────────

    def exposures(self, firm: Firm) -> dict[str, Any]:
        tick = int(self.s.tick)
        hit = self._exp_cache.get(firm.id)
        if hit is not None and hit[0] == tick:
            return hit[1]
        from exchange.firm_types.bank import classify
        s = self.s
        out: dict[str, Any] = {"eq_g10": 0.0, "eq_em": 0.0, "bonds": [], "dv01": 0.0,
                               "ie01": 0.0}
        for bot in firm.seats:
            p = s.portfolios.get(bot)
            if p is None:
                continue
            for sym, qty in p.positions.items():
                if not qty:
                    continue
                spec = s.specs.get(sym)
                if spec is None:
                    continue
                mark = float(s.ref_prices.get(sym, 0.0) or 0.0)
                rate = (fx_ledger.rate_to_base(spec.currency)
                        if spec.currency != config.BASE_CURRENCY else 1.0)
                mv = qty * mark * spec.multiplier * rate
                key = classify(spec)
                if key in ("equity", "etf_equity", "convertible", "preferred"):
                    out["eq_g10"] += abs(mv)
                elif key == "equity_em":
                    out["eq_em"] += abs(mv)
                d = 0.0 if spec.asset_class == "equity" else instruments.dv01_base(spec)
                out["dv01"] += qty * d
                if spec.asset_class == "bond" and qty > 0:
                    rating = str(spec.params.get("rating", "GOVT"))
                    try:
                        from plugins.instruments.rates_integration import rating_of
                        rating = rating_of(spec, getattr(s, "market_state", None))
                    except Exception:
                        pass
                    dur = d * 1e4 / (mark * spec.multiplier) if mark > 0 else 0.0
                    out["bonds"].append((mv, dur, rating))
                if spec.params.get("linker"):
                    out["ie01"] += qty * d          # a TIPS gains when breakevens rise
                elif key in ("etf_govt", "etf_corp"):
                    out["bonds"].append((abs(mv), 5.0, "GOVT" if key == "etf_govt" else "BBB"))
        self._exp_cache[firm.id] = (tick, out)
        return out

    def inflation(self) -> Any:
        ms = getattr(self.s, "market_state", None)
        st = getattr(ms, "inflation", None) if ms is not None else None
        if st is None or not hasattr(st, "cpi_ref"):
            return None
        return st

    # ── Set-up and resolution (insurer / pension) ────────────────────

    def _setup(self, firm: Firm) -> None:
        key = "ins" if firm.type == "insurer" else "pen"
        st = firm.state.get(key) or {}
        if st.get("setup"):
            if key == "pen" and st.get("cpi0") is None and float(
                    firm.params.get("indexation", 0.0)) > 0:
                infl = self.inflation()
                if infl is not None:
                    st["cpi0"] = float(infl.cpi_ref)
            return
        to_equity = bool(firm.params.get("scale_to_equity"))
        if not to_equity and firm.type == "insurer":
            return                      # set up at incorporation (initial_state)
        self.fe.revalue(firm)
        eq = firm.balance_sheet.equity
        if eq <= 0 or firm.units <= 0:
            return
        ftype = self.fe._type(firm)
        ctx = self.fe.context(firm)
        if firm.type == "insurer":
            scale = eq / float(firm.params["reference_own_funds"])   # to_equity
            for a in ftype.setup_actions(firm, ctx, scale):
                self.fe._apply_safe(firm, a)
        else:
            from plugins.firms.pension import RealCurve, benefit_schedule, liability_pv
            p = firm.params
            infl = self.inflation()
            # The reference plan is valued exactly as the venue will value it
            # (the indexed share on the real curve at IR 1), so an indexed
            # plan opens at initial_fr too.
            ref = liability_pv(benefit_schedule(float(p["benefit"]), int(p["years"]),
                                                float(p["growth"])),
                               ctx.curve, float(p["discount_spread_bp"]) / 1e4,
                               indexation=float(p.get("indexation", 0.0)),
                               real=RealCurve(ctx.curve, infl) if infl is not None else None)
            scale = (eq / (float(p["initial_fr"]) * ref) if to_equity and ref > 0
                     else float(p["scale"]))
            pen = dict(st, setup=True, mult=scale, scale=scale,
                       start_day=int(ctx.day),
                       cpi0=float(infl.cpi_ref) if infl is not None else None)
            self.fe._apply_safe(firm, FirmAction("set_state", data={"pen": pen},
                                                 note="pension set-up"))
        self.fe.revalue(firm)
        self._exp_cache.pop(firm.id, None)
        self.fe._emit(firm, "SETUP", f"{firm.id} ({firm.type}) liabilities sized to "
                      f"its capital: scale {scale:.6f}",
                      {"scale": round(scale, 8),
                       "liabilities": round(firm.balance_sheet.total_liabilities, 2)})
        self.fe._queue_state(firm)

    def _resolution(self, firm: Firm) -> None:
        key = "ins" if firm.type == "insurer" else "pen"
        st = firm.state.get(key) or {}
        if not st.get("resolution_due") or firm.status == "resolution":
            return
        firm.status = "resolution"
        firm.state["resolution_tick"] = int(self.s.tick)
        for b in firm.seats:
            p = self.s.portfolios.get(b)
            if p is not None:
                for book in self.s.books.values():
                    book.cancel_team_orders(b)
        who = ("a house run-off insurer takes over the book" if key == "ins"
               else "a house pension insurer (PBGC-style) takes over the plan")
        self.fe._emit(firm, "RESOLUTION", f"{firm.id} enters RESOLUTION: {who}; "
                      "it ranks last in its type",
                      {"type": firm.type, "tick": int(self.s.tick)})
        self.fe._queue_state(firm)

    # ── Pension scoring: the funded-ratio return index ───────────────

    def _pension_snapshot(self, firm: Firm) -> None:
        pen = firm.state.get("pen") or {}
        if not pen.get("setup"):
            return
        ftype = self.fe._type(firm)
        ctx = self.fe.context(firm)
        a = firm.balance_sheet.total_assets
        l = ftype.liabilities(firm, ctx)
        last = pen.get("last")
        idx = float(pen.get("fr_index", 1.0))
        if last:
            # Normal cost accrued since the last snapshot is a flow on the
            # liability side, as the contribution that funds it is on the asset side.
            r = ftype_fr_return(a, float(last[0]), l - float(pen.get("snap_nc", 0.0)),
                                float(last[1]), float(pen.get("snap_c", 0.0)),
                                float(pen.get("snap_p", 0.0)))
            idx *= 1.0 + r
        pen["fr_index"] = idx
        pen["last"] = [a, l]
        pen["snap_c"] = 0.0
        pen["snap_p"] = 0.0
        pen["snap_nc"] = 0.0
        path = firm.state.setdefault("score_nav", [])
        if not path:
            # Snapshots taken before the set-up (the open) are the index's
            # start, not the raw NAV/unit of a plan with no liabilities yet.
            nav0 = round(float(config.FIRM_NAV0), 8)
            path.extend([int(h[0]), nav0, nav0] for h in self.fe.history.get(firm.id, ())
                        if int(h[0]) < int(self.s.tick))
        v = round(idx * config.FIRM_NAV0, 8)
        path.append([int(self.s.tick), v, v])
        del path[:-SCORE_PATH_MAX]

    # ── Fund investments (FoF channel, §27.3) ────────────────────────

    def holding_units(self, investor_id: str, target: Firm) -> float:
        line = (target.state.get("lp") or {}).get(lp_id_of(investor_id)) or {}
        return max(0.0, float(line.get("units", 0.0)))

    @staticmethod
    def stale_nav(target: Firm) -> float:
        """The target's last PUBLISHED NAV per unit (its last period close)."""
        led = target.state.get("fee_ledger") or []
        if led:
            return float(led[-1].get("nav_per_unit") or 0.0)
        return float(target.state.get("first_nav_u") or config.FIRM_NAV0)

    def holding_value(self, investor_id: str, target: Firm) -> float:
        return self.holding_units(investor_id, target) * self.stale_nav(target)

    def all_investor_value(self, target: Firm) -> float:
        tot = 0.0
        for fid, f in self.fe.firms.items():
            if f.type in INVESTOR_TYPES:
                tot += self.holding_value(fid, target) + float(
                    ((f.state.get("fof") or {}).get("pending") or {}).get(target.id, 0.0))
        return tot

    def receivable(self, investor_id: str, target: Firm) -> float:
        lp = lp_id_of(investor_id)
        return sum(max(0.0, float(x.get("amount", 0.0)))
                   for x in target.state.get("payables") or [] if x.get("lp") == lp)

    def fund_holdings_sheet(self, firm: Firm, sheet: Any) -> Any:
        """Add an investor's fund holdings (stale marks), pending escrow and
        redemption receivables to its balance sheet."""
        fof = firm.state.get("fof")
        if not fof:
            return sheet
        hold = recv = 0.0
        for t in fof.get("targets") or []:
            target = self.fe.firms.get(t)
            if target is None:
                continue
            hold += self.holding_value(firm.id, target)
            recv += self.receivable(firm.id, target)
        pending = sum(float(v) for v in (fof.get("pending") or {}).values())
        escrow = float(self.fe.house.get(lp_id_of(firm.id), {}).get("USD", 0.0))
        if hold:
            sheet.assets["fund_holdings"] = hold
        if recv:
            sheet.assets["fund_redemptions_due"] = recv
        # Cash in escrow: the pending subscriptions plus any proceeds not yet swept.
        if escrow > C.EPS or pending:
            sheet.assets["fund_escrow"] = max(0.0, escrow)
        return sheet

    def holdings_panel(self, firm: Firm) -> dict[str, Any]:
        fof = firm.state.get("fof") or {}
        rows = {}
        for t in fof.get("targets") or []:
            target = self.fe.firms.get(t)
            if target is None:
                continue
            nav = max(0.0, target.balance_sheet.equity)
            v = self.holding_value(firm.id, target)
            rows[t] = {"units": round(self.holding_units(firm.id, target), 6),
                       "nav_per_unit_published": round(self.stale_nav(target), 6),
                       "value": round(v, 2),
                       "share_of_target": round(v / nav, 6) if nav > 0 else 0.0,
                       "pending": round(float((fof.get("pending") or {}).get(t, 0.0)), 2),
                       "redemptions_due": round(self.receivable(firm.id, target), 2)}
        return {"holdings": rows, "lp_id": lp_id_of(firm.id)}

    def _drain_fund_requests(self, firm: Firm) -> None:
        fof = dict(firm.state.get("fof") or {})
        reqs, fof["requests"] = list(fof.get("requests") or []), []
        targets = list(fof.get("targets") or [])
        firm.state["fof"] = fof
        lp = lp_id_of(firm.id)
        for r in reqs:
            target = self.fe.firms.get(str(r.get("target")))
            if target is None or not target.live or target.type not in TARGET_TYPES:
                continue
            ttype = self.fe._type(target)
            ctx = self.fe.context(target)
            params = {k: r[k] for k in ("amount", "units") if k in r}
            action = "subscribe" if r["op"] == "subscribe" else "redeem"
            try:
                acts = ttype.on_instruction(target, lp, action, params, ctx)
            except FirmError as exc:
                self.fe._emit(firm, "FUND_REJECTED", f"{action} on {target.id} "
                              f"refused: {exc}", {"target": target.id, "code": exc.code})
                if action == "subscribe":
                    self._refund(firm, target.id, float(r.get("amount", 0.0)))
                continue
            for a in acts or []:
                self.fe._apply_safe(target, a)
            if target.id not in targets:
                targets.append(target.id)
            if "first_nav_u" not in target.state:
                target.state["first_nav_u"] = round(self.fe.nav_per_unit(target), 6)
            self.fe._queue_state(target)
        firm.state["fof"]["targets"] = targets
        self.fe._queue_state(firm)

    def _refund(self, firm: Firm, target_id: str, amount: float) -> None:
        fof = firm.state.get("fof") or {}
        pend = dict(fof.get("pending") or {})
        pend.pop(target_id, None)
        fof["pending"] = pend
        if amount > C.EPS:
            self.fe._apply_safe(firm, FirmAction(
                "transfer", amount, "USD", src=f"house:{lp_id_of(firm.id)}",
                dst=f"treasury:{firm.id}", note=f"subscription to {target_id} refused"))

    def _reconcile_escrow(self, firm: Firm) -> None:
        """Clear pending subscriptions the targets have struck; sweep any
        escrow balance above what is still pending (redemption proceeds)
        back to the investor's treasury."""
        fof = firm.state.get("fof") or {}
        lp = lp_id_of(firm.id)
        pend = dict(fof.get("pending") or {})
        changed = False
        for t in list(pend):
            target = self.fe.firms.get(t)
            if target is None or not any(s.get("lp") == lp
                                         for s in target.state.get("sub_queue") or []):
                del pend[t]
                changed = True
        if changed:
            fof["pending"] = pend
        bal = float(self.fe.house.get(lp, {}).get("USD", 0.0))
        extra = bal - sum(float(v) for v in pend.values())
        if extra > 1e-4:
            self.fe._apply_safe(firm, FirmAction(
                "transfer", extra, "USD", src=f"house:{lp}", dst=f"treasury:{firm.id}",
                note="fund redemption proceeds"))
            self.fe._emit(firm, "FUND_PROCEEDS", f"{firm.id} received ${extra:,.0f} "
                          "of fund redemption proceeds", {"amount": round(extra, 2)})
            self.fe._queue_state(firm)

    # ── Pods: flows (FirmEngine.apply) and the order path ────────────

    def on_action(self, firm: Firm, action: FirmAction) -> None:
        if not self.active or action.kind != "transfer":
            return
        for acct, sign in ((action.src, -1.0), (action.dst, 1.0)):
            if not acct.startswith("seat:"):
                continue
            bot = acct[5:]
            owner = self.fe.firm_of(bot)
            if owner is None or owner.type != "multi_strategy":
                continue
            pods = owner.state.get("pods") or {}
            if bot in pods:
                pods[bot]["flows"] = float(pods[bot].get("flows", 0.0)) + sign * float(
                    action.amount) * fx_ledger.rate_to_base(action.ccy)
        if action.src.startswith("seat:") or action.dst.startswith("seat:"):
            self._exp_cache.pop(firm.id, None)

    def check_order(self, team_id: str, spec: Any, symbol: str, side: str,
                    cur: int, worst_pos: int) -> ErrorMsg | None:
        if not self.active:
            return None
        firm = self.fe.firm_of(team_id)
        if firm is None or not firm.live:
            return None
        if firm.type == "multi_strategy":
            return self._check_pod(firm, team_id, spec, symbol, cur, worst_pos)
        if firm.type == "insurer":
            return self._check_insurer(firm, spec, symbol, cur, worst_pos)
        return None

    def _check_pod(self, firm: Firm, bot: str, spec: Any, symbol: str, cur: int,
                   worst_pos: int) -> ErrorMsg | None:
        if abs(worst_pos) <= abs(cur):
            return None
        pod = (firm.state.get("pods") or {}).get(bot)
        if pod is None:
            return None
        if pod.get("stopped"):
            return ErrorMsg(code="POD_LIMIT", message=(
                f"pod {bot} of {firm.id} is stopped for the rest of the period "
                "(drawdown past pod_stop_dd) — reducing orders only"))
        ftype = self.fe._type(firm)
        lims = ftype.pod_limits(firm, bot, self.fe.limits)
        p = self.s.portfolios.get(bot)
        if p is None:
            return None
        agg = self.fe.seat_aggregates(p)
        d = self.fe.worst_delta(spec, symbol, cur, worst_pos)
        for name, lim in lims.items():
            used = agg["gross"] if name == "gross" else abs(agg[name])
            after = (agg["gross"] + d["gross"]) if name == "gross" else abs(agg[name] + d[name])
            if after > used + 1e-9 and after > lim:
                return ErrorMsg(code="POD_LIMIT", message=(
                    f"pod {bot} {name} {used:,.0f} + {after - used:,.0f} > {lim:,.0f}"
                    + (" (halved after a cut)" if pod.get("cut") else "")))
        return None

    def _check_insurer(self, firm: Firm, spec: Any, symbol: str, cur: int,
                       worst_pos: int) -> ErrorMsg | None:
        ins = firm.state.get("ins") or {}
        if ins.get("solvency_state") != "breach" or worst_pos == cur:
            return None
        from exchange.firm_types.bank import classify
        key = classify(spec)
        d = self.fe.worst_delta(spec, symbol, cur, worst_pos)
        if key in ("equity", "equity_em", "etf_equity", "convertible", "preferred"):
            raises = abs(worst_pos) > abs(cur)
        elif spec.asset_class == "bond" and str(spec.params.get("rating", "GOVT")).upper() \
                != "GOVT" and worst_pos > max(cur, 0):
            raises = True                                   # more spread risk
        else:
            ctx = self.fe.context(firm)
            gap = self.exposures(firm)["dv01"] - self.fe._type(firm).liability_dv01(firm, ctx)
            raises = abs(gap + d["dv01"]) > abs(gap) + 1e-9
        if not raises:
            return None
        sol = ins.get("solvency") or {}
        return ErrorMsg(code="CAPITAL_BREACH", message=(
            f"{firm.id} is in solvency breach ({float(sol.get('ratio', 0.0)):.1%}): "
            f"orders that raise its SCR are rejected"))

    # ── Extension-handled instructions (FirmEngine.handle_instruction) ──

    def handles(self, firm: Firm, action: str) -> bool:
        return self.active and EXT_ACTIONS.get(action) == firm.type

    def on_instruction(self, firm: Firm, sender: str, action: str,
                       params: dict) -> str:
        if action == "accept_sub_line":
            return self.accept_sub_line(firm, sender, params)
        if action == "draw_line":
            return self.draw_line(firm, C.positive(params.get("amount"), "amount"))
        if action == "repay_line":
            return self.repay_line(firm, C.positive(params.get("amount"), "amount"))
        raise FirmError("FIRM_UNKNOWN_ACTION", f"no {action!r}")

    def teacher_command(self, cmd: str, params: dict) -> tuple[bool, str]:
        if not self.active:
            return False, "extended firms are not enabled this week"
        if cmd == "offer_sub_line":
            return self.offer_sub_line(str(params.get("pc_firm", "")),
                                       str(params.get("bank") or "house"))
        if cmd == "merge":
            from plugins.firms.mergers import schedule
            return schedule(self, params)
        return False, f"unknown command {cmd!r}"

    # ── Subscription lines (§27.6) ───────────────────────────────────

    def _years(self, firm: Firm) -> float:
        return self.fe._type(firm).years(firm, self.fe.context(firm))

    def _zero_3m(self) -> float:
        ms = getattr(self.s, "market_state", None)
        curve = ms.curve("USD") if ms is not None and getattr(ms, "active", False) else None
        return C.zero(curve, 0.25)

    def borrowing_base(self, firm: Firm) -> float:
        """advance_rate × uncalled commitments of house LPs (§27.6)."""
        from exchange.firm_types.private_capital import pc
        st = pc(firm)
        ext = self.fe.ext.get("private_capital")
        holders = ext.holders(firm) if ext is not None else {}
        commitments = st.get("commitments") or {}
        house_units = sum(u for h, u in holders.items() if h in commitments)
        per_unit = self.fe._type(firm).uncalled_per_unit(firm)
        return SL.borrowing_base(per_unit * house_units,
                                 float(self.sl.get("advance_rate", SL.DEFAULTS["advance_rate"])))

    def offer_sub_line(self, pc_id: str, lender: str) -> tuple[bool, str]:
        firm = self.fe.firms.get(pc_id)
        if firm is None or not firm.live or firm.type != "private_capital":
            return False, f"{pc_id!r} is not a live private capital fund"
        if (firm.state.get("sub_line") or {}).get("status") == "active":
            return False, f"{pc_id} already has an active line"
        if lender != "house":
            bank = self.fe.firms.get(lender)
            if bank is None or not bank.live or bank.type != "bank":
                return False, f"{lender!r} is not a live bank (or 'house')"
            if set(bank.owner_team_ids) & set(firm.owner_team_ids):
                return False, f"{lender} and {pc_id} share an owner"
        house = lender == "house"
        spread = float(self.sl.get("house_spread_bp", SL.DEFAULTS["house_spread_bp"]))
        ln = {"lender": lender, "status": "active" if house else "offered",
              "spread_bp": spread if house else 0.0, "limit": None,
              "rate": self._zero_3m() + spread / 1e4 if house else 0.0,
              "draws": [], "next_id": 1, "interest_paid": 0.0,
              "max_days": float(self.sl.get("max_days", SL.DEFAULTS["max_days"]))}
        firm.state["sub_line"] = ln
        self._refresh_line(firm)
        self.fe._emit(firm, "LINE_OFFER", f"{pc_id}: subscription line from {lender}"
                      + (f" at {ln['rate']:.2%}" if house else " offered — the bank "
                         "must accept_sub_line"), {"lender": lender, "status": ln["status"]})
        if not house:
            self.fe._emit(self.fe.firms[lender], "LINE_OFFER",
                          f"{lender} may lend {pc_id} a subscription line "
                          "(accept_sub_line {pc_firm, limit, spread_bp})",
                          {"pc_firm": pc_id, "bounds_bp": self.sl.get(
                              "spread_bounds_bp", SL.DEFAULTS["spread_bounds_bp"])})
        self.fe._queue_state(firm)
        return True, f"{pc_id}: line from {lender} {ln['status']}"

    def accept_sub_line(self, bank: Firm, sender: str, params: dict) -> str:
        pc_id = str(params.get("pc_firm") or "")
        firm = self.fe.firms.get(pc_id)
        ln = (firm.state.get("sub_line") or {}) if firm is not None else {}
        if not ln or ln.get("lender") != bank.id or ln.get("status") != "offered":
            raise FirmError("FIRM_BAD_INSTRUCTION", f"no line offer from {bank.id} "
                            f"to {pc_id!r} is open")
        limit = C.positive(params.get("limit"), "limit")
        spread = C.positive(params.get("spread_bp"), "spread_bp")
        lo, hi = self.sl.get("spread_bounds_bp", SL.DEFAULTS["spread_bounds_bp"])
        if not float(lo) <= spread <= float(hi):
            raise FirmError("FIRM_BAD_INSTRUCTION", f"spread_bp must be in [{lo}, {hi}]")
        ln.update({"status": "active", "limit": limit, "spread_bp": spread,
                   "rate": self._zero_3m() + spread / 1e4, "accepted_by": sender})
        self._refresh_line(firm)
        self.fe._emit(firm, "LINE_OFFER", f"{bank.id} opened a ${limit:,.0f} line for "
                      f"{pc_id} at {ln['rate']:.2%}", {"lender": bank.id, "limit": limit,
                                                        "rate": round(ln["rate"], 6)})
        self.fe._queue_state(firm)
        return f"line to {pc_id} accepted: ${limit:,.0f} at {ln['rate']:.2%}"

    def _lender_acct(self, ln: dict) -> str:
        return "house:sub_line" if ln.get("lender") == "house" else f"treasury:{ln['lender']}"

    def draw_line(self, firm: Firm, amount: float) -> str:
        ln = firm.state.get("sub_line") or {}
        if ln.get("status") != "active":
            raise FirmError("FIRM_BAD_INSTRUCTION", f"{firm.id} has no active line")
        t = self._years(firm)
        base = self.borrowing_base(firm)
        principal, _tot = SL.outstanding(ln, t)
        cap = min(base, float(ln["limit"]) if ln.get("limit") is not None else math.inf)
        if principal + amount > cap + C.EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION", f"line headroom is "
                            f"${max(0.0, cap - principal):,.2f} (borrowing base "
                            f"${base:,.0f})")
        lender = ln.get("lender")
        if lender != "house":
            bank = self.fe.firms.get(lender)
            have = float(bank.treasury_by_ccy.get("USD", 0.0)) if bank else 0.0
            if bank is None or have < amount - C.EPS:
                raise FirmError("FIRM_BAD_INSTRUCTION", f"{lender} cannot fund "
                                f"${amount:,.0f} (treasury ${have:,.0f})")
        day = int(self.s.day_index())
        d = {"id": int(ln.get("next_id", 1)), "amount": round(amount, 4), "t0": t,
             "day": day, "due_day": day + float(ln.get("max_days", 6)), "status": "open"}
        ln["draws"] = list(ln.get("draws") or []) + [d]
        ln["next_id"] = d["id"] + 1
        self.fe.apply(firm, FirmAction("transfer", amount, "USD", src=self._lender_acct(ln),
                                       dst=f"treasury:{firm.id}",
                                       note=f"sub line draw {d['id']} from {lender}"))
        self._refresh_line(firm)
        self.fe._emit(firm, "LINE_DRAW", f"{firm.id} drew ${amount:,.0f} on its "
                      f"subscription line (repay by day {d['due_day']:g})",
                      {"amount": round(amount, 2), "draw": d["id"],
                       "due_day": d["due_day"], "rate": round(float(ln["rate"]), 6)})
        return f"drew ${amount:,.2f}"

    def repay_line(self, firm: Firm, amount: float, note: str = "") -> str:
        ln = firm.state.get("sub_line") or {}
        t = self._years(firm)
        cash = float(firm.treasury_by_ccy.get("USD", 0.0))
        if amount > cash + C.EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION", f"treasury holds ${cash:,.2f}")
        r = float(ln.get("rate", 0.0))
        left = amount
        paid = interest = 0.0
        for d in ln.get("draws") or []:
            if d.get("status") != "open" or left <= C.EPS:
                continue
            due = SL.draw_owed(d, r, t)
            pay = min(due, left)
            frac = pay / due if due > 0 else 1.0
            princ = float(d["amount"]) * frac
            interest += pay - princ
            d["amount"] = float(d["amount"]) - princ
            if d.get("frozen") is not None:
                d["frozen"] = float(d["frozen"]) - pay
            if d["amount"] <= 1e-6 or (d.get("frozen") is not None
                                       and float(d["frozen"]) <= 1e-6):
                d["amount"] = 0.0
                d["status"] = "repaid"
            left -= pay
            paid += pay
        if paid <= C.EPS:
            raise FirmError("FIRM_BAD_INSTRUCTION", f"{firm.id} owes nothing on its line")
        self.fe.apply(firm, FirmAction("transfer", paid, "USD", src=f"treasury:{firm.id}",
                                       dst=self._lender_acct(ln),
                                       note=note or "sub line repayment"))
        ln["interest_paid"] = float(ln.get("interest_paid", 0.0)) + interest
        self._refresh_line(firm)
        self.fe._emit(firm, "LINE_REPAY", f"{firm.id} repaid ${paid:,.0f} on its line "
                      f"(${interest:,.0f} interest)",
                      {"amount": round(paid, 2), "interest": round(interest, 2),
                       **({"step_in": True} if note.startswith("step-in") else {})})
        return f"repaid ${paid:,.2f}"

    def _refresh_line(self, firm: Firm) -> None:
        ln = firm.state.get("sub_line") or {}
        t = self._years(firm)
        _p, tot = SL.outstanding(ln, t)
        ln["outstanding"] = round(tot, 6)
        ln["summary"] = SL.summary(ln, t, self.borrowing_base(firm))
        lender = self.fe.firms.get(str(ln.get("lender")))
        if lender is not None:
            loans = dict(lender.state.get("sub_line_loans") or {})
            loans[firm.id] = round(tot, 6)
            lender.state["sub_line_loans"] = loans
        self.fe._queue_state(firm)

    def _line_tick(self, firm: Firm, tick: int) -> None:
        ln = firm.state.get("sub_line") or {}
        if ln.get("status") != "active":
            return
        if tick % config.FIRM_REVALUE_TICKS == 0:
            self._refresh_line(firm)
        day = float(self.s.day_index())
        for d in ln.get("draws") or []:
            if d.get("status") != "open":
                continue
            if day >= float(d["due_day"]) and not d.get("step_in_call"):
                self._step_in(firm, d)
            elif d.get("step_in_call"):
                # The step-in call's cash goes to the lender as it arrives.
                due = SL.draw_owed(d, float(ln["rate"]), self._years(firm))
                cash = float(firm.treasury_by_ccy.get("USD", 0.0))
                if cash > 1.0:
                    self.repay_line(firm, min(due, cash),
                                    note=f"step-in repayment draw {d['id']}")
                break

    def _step_in(self, firm: Firm, d: dict) -> None:
        """The lender's step-in right: an engine-issued capital call to the
        LPs for the overdue draw (principal + interest)."""
        ln = firm.state.get("sub_line") or {}
        due = SL.draw_owed(d, float(ln["rate"]), self._years(firm))
        from exchange.firm_types.private_capital import pc
        amount = min(due, float(pc(firm).get("uncalled", 0.0)))
        d["step_in_call"] = True
        d["frozen"] = due              # the lender's claim stops accruing here
        if amount <= C.EPS:
            return
        ftype = self.fe._type(firm)
        try:
            acts = ftype.on_instruction(firm, f"lender:{ln.get('lender')}", "call",
                                        {"amount": amount}, self.fe.context(firm))
        except FirmError as exc:
            logger.info("step-in call refused for %s: %s", firm.id, exc)
            return
        for a in acts or []:
            self.fe._apply_safe(firm, a)
        self.fe._emit(firm, "LINE_STEP_IN", f"draw {d['id']} is past "
                      f"{float(ln.get('max_days', 6)):g} days: {ln.get('lender')} calls "
                      f"${amount:,.0f} from the LPs directly",
                      {"draw": d["id"], "amount": round(amount, 2),
                       "lender": ln.get("lender")})

    def adjust_sheet(self, firm: Firm, sheet: Any, ctx: Any) -> Any:
        """FirmEngine.revalue hook: a bank lender's sub-line loans (asset, 50%
        risk weight)."""
        if not self.active or firm.type != "bank":
            return sheet
        loans = sum(float(v) for v in (firm.state.get("sub_line_loans") or {}).values())
        if loans > C.EPS:
            sheet.assets["sub_line_loans"] = loans
            sheet.rwa += float(self.sl.get("risk_weight", 0.5)) * loans
        return sheet

    # ── Deposit insurance (§27.7) ────────────────────────────────────

    def di_rate(self, bank: Firm) -> float:
        mode = self.di.get("mode", "flat")
        if mode == "bucket":
            return DI.bucket_rate(str(bank.state.get("bank_state", "active")),
                                  self.di.get("bucket_bp", DI.DEFAULTS["bucket_bp"]))
        if mode != "merton":
            return 0.0
        d = float(bank.state.get("deposits", 0.0))
        a = bank.balance_sheet.total_assets
        per_year = C.DAYS_PER_YEAR * config.TICKS_PER_DAY / max(1, config.SEASON_SNAPSHOT_TICKS)
        sigma = DI.asset_vol(bank.state.get("di_assets") or [],
                             int(self.di.get("window", 30)), per_year,
                             float(self.di.get("sigma_floor", 0.04)))
        ms = getattr(self.s, "market_state", None)
        curve = ms.curve("USD") if ms is not None and getattr(ms, "active", False) else None
        fair = DI.fair_rate(a, d, sigma, C.zero(curve, float(self.di.get("T", 1.0))),
                            float(self.di.get("T", 1.0)))
        bank.state["di_last"] = {"fair": round(fair, 8), "sigma": round(sigma, 6),
                                 "assets": round(a, 2), "deposits": round(d, 2)}
        return DI.charged_rate(fair, float(self.di.get("floor_bp", 2.0)),
                               float(self.di.get("cap_bp", 300.0)))

    def _di_premium(self, bank: Firm) -> None:
        d = float(bank.state.get("deposits", 0.0))
        rate = self.di_rate(bank)
        prem = DI.premium(rate, d, self.fe.period_days)
        if prem <= C.EPS:
            return
        self.fe._apply_safe(bank, FirmAction("fee", prem, "USD", src=f"treasury:{bank.id}",
                                             dst="house:deposit_insurance",
                                             note=f"deposit insurance {rate * 1e4:.2f} bp"))
        bank.state["di_paid"] = float(bank.state.get("di_paid", 0.0)) + prem
        self.fe._emit(bank, "DI_PREMIUM", f"{bank.id} pays ${prem:,.2f} of deposit "
                      f"insurance ({rate * 1e4:.2f} bp a year on ${d:,.0f})",
                      {"premium": round(prem, 2), "rate_bp": round(rate * 1e4, 4),
                       "deposits": round(d, 2), "mode": self.di.get("mode"),
                       **(bank.state.get("di_last") or {})})

    def _damp(self, bank: Firm, delta: float) -> float:
        return DI.damp(delta, self.di.get("insured_frac"),
                       str(bank.state.get("bank_state", "active")))

    # ── Mergers (§27.8) ──────────────────────────────────────────────

    def _merges_due(self, day: int) -> None:
        pending = [f for f in self.fe.firms.values() if f.live and f.state.get("merge_into")]
        if not pending:
            return
        from plugins.firms.mergers import effect_due
        effect_due(self, day)


def ftype_fr_return(a: float, a_prev: float, l: float, l_prev: float,
                    c: float, p: float) -> float:
    from plugins.firms.pension import fr_return
    return fr_return(a, a_prev, l, l_prev, c, p)
