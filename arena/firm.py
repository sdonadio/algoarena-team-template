"""
arena.firm — the firm that owns your bot (Part III, firm weeks).

In a firm week your team's seats are also owned by a FIRM: a treasury, a
balance sheet over all your seats, limits that apply to the seats TOGETHER
(gross, DV01, vega), a period clock and a score on NAV per unit. Your roles
do not change — you still run your trader / broker exactly as before.

Your bot gets `self.firm` (an arena.Firm) on the first FirmState the venue
sends, and two hooks:

    def on_firm_state(self, state: dict) -> None: ...      # every few ticks
    def on_firm_event(self, event, message, data) -> None:  # PERIOD_CLOSE, …

Overriding either hook makes your bot handshake with protocol 3 (the firm
messages are never sent to an older bot); ARENA_PROTOCOL=3 forces it.

    async def rebalance(self):
        if self.firm and self.firm.limits()["gross"]["used"] > 0.9 * ...:
            ...
        await self.firm.allocate("treasury", "my_trader_2", 25_000)

Allocation moves cash between the firm's treasury and its own seats; it is
NAV-neutral (it moves no value inside the firm). Ownership is set by the
teacher: nothing your bot sends can create, join or reshape a firm.

Hedge-fund weeks (M18) add, on the same object: hwm(), lp_table(),
redemptions_due(), pb() and `await set_target_leverage(gross_mult)`. House
LPs move capital at every period close on your NAV per unit, its Sharpe,
its drawdown and your track record; on_firm_event("REDEMPTION", …) tells you
how much must be paid, and by which tick.

    # TODO Level 9 — Run the fund (hedge-fund weeks): your seats now manage
    #   outside money. Investors read your NAV per unit, its Sharpe, its drawdown
    #   and how long your record is, and they move capital at every period close.
    #   Decide a target leverage and state it (set_target_leverage); keep the
    #   fund's gross under the prime broker's line; when on_firm_event brings a
    #   REDEMPTION, raise the cash before its due tick yourself rather than let
    #   the venue sell for you. Explain in your write-up how the fees and the
    #   high-water mark changed what your investors earned.

Bank weeks (TODO Level 10 — Run the balance sheet): rwa(), capital_ratio(),
thresholds(), deposits(), clients(), set_deposit_rate(), set_pb_terms(),
borrow_wholesale() / repay_wholesale(), accept_client() / drop_client(); a
prime-brokerage client reads pb() (drawn, margin excess, margin_call) and
gets on_firm_event("MARGIN_CALL", …).

Liability-driven weeks (M27, TODO Level 13 — Match the liabilities): an
insurer reads scr(), solvency_ratio(), reserves(), combined_ratio(); a
pension liabilities(), funded_ratio(), hedge_ratio(), liability_dv01(); both
may `await set_hedge_target(hr)`. A fund of funds reads holdings() and sends
`await subscribe_fund(target, amount)` / redeem_fund(...); a multi-strategy
fund reads pods(); a PC fund reads line() and sends draw_line() / repay_line().
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any, Awaitable, Callable

from shared.messages import FirmInstruction

#: seconds to wait for the venue's INSTRUCTION_RESULT before giving up
RESULT_TIMEOUT_SEC = 5.0
#: the most a bank desk's RWA-aware skew multiplies its skew by (M19 §19.8)
RWA_SKEW_CAP = 11.0


class Firm:
    """Client-side view of the firm that owns this bot (protocol 3).
    Read-only state + the instructions the firm type allows."""

    def __init__(self, send: Callable[[Any], Awaitable[None]],
                 state: dict | None = None) -> None:
        self._send = send
        self._state: dict = dict(state or {})
        self._pending: dict[str, asyncio.Future] = {}
        self.events: list[tuple[str, str, dict]] = []      # last 100 FirmEvents

    # ── State ────────────────────────────────────────────────────────

    @property
    def firm_id(self) -> str:
        return str(self._state.get("firm_id", ""))

    @property
    def firm_type(self) -> str:
        return str(self._state.get("firm_type", ""))

    @property
    def status(self) -> str:
        return str(self._state.get("status", "active"))

    def state(self) -> dict:
        """The last FirmState as a dict (see shared/messages.FirmState)."""
        return dict(self._state)

    def balance_sheet(self) -> dict:
        """{"assets": {line: $}, "liabilities": {line: $}, "equity": $}."""
        return {"assets": dict(self._state.get("assets") or {}),
                "liabilities": dict(self._state.get("liabilities") or {}),
                "equity": float(self._state.get("equity", 0.0) or 0.0)}

    def nav_per_unit(self) -> float:
        """Equity / units — the flow-adjusted figure the firm is scored on."""
        return float(self._state.get("nav_per_unit", 0.0) or 0.0)

    def limits(self) -> dict[str, dict[str, float]]:
        """name → {"used", "limit"} for the firm's aggregate limits."""
        return {k: dict(v) for k, v in (self._state.get("limits") or {}).items()}

    def seats(self) -> list[str]:
        return list(self._state.get("seats") or [])

    # ── Hedge funds (M18) ────────────────────────────────────────────

    def _extra(self) -> dict:
        return dict(self._state.get("extra") or {})

    def hwm(self) -> float:
        """The high-water mark (NAV per unit) the performance fee is charged
        above. 0.0 outside a hedge fund."""
        return float(self._extra().get("hwm", 0.0) or 0.0)

    def lp_table(self) -> dict[str, dict]:
        """Outside investors: lp_id → {units, value, paid_in, redeemed, fees,
        queued_sub, queued_red}."""
        return {k: dict(v) for k, v in (self._extra().get("lp_table") or {}).items()}

    def redemptions_due(self) -> list[dict]:
        """Struck, unpaid redemptions: [{amount, due_tick, lp, paid, gated}]."""
        return [dict(r) for r in self._extra().get("redemptions_due") or []]

    def pb(self) -> dict:
        """The prime-broker line: {lender, limit, drawn, rate, headroom}; a
        bank lender (M19) adds excess, haircut_mult and margin_call."""
        return dict(self._extra().get("pb") or {})

    async def set_target_leverage(self, gross_mult: float) -> dict:
        """State the gross leverage (gross / NAV) the fund runs at. Investors
        penalise a fund whose realised gross exceeds what it stated."""
        return await self.instruct("set_target_leverage", gross_mult=float(gross_mult))

    # ── Instructions ─────────────────────────────────────────────────

    async def allocate(self, src: str, dst: str, amount: float,
                       ccy: str = "USD") -> dict:
        """Move cash: `src` / `dst` are "treasury" or one of your firm's bot
        ids. Returns the INSTRUCTION_RESULT data ({"ok", "detail", …})."""
        return await self.instruct("allocate", **{"from": src, "to": dst,
                                                  "amount": float(amount),
                                                  "ccy": ccy})

    # ── Private capital funds (M20) ─────────────────────────────────

    def companies(self) -> dict[str, dict]:
        """Holdings: company → {stake, cost, mark (the appraisal), V_model,
        desmoothed, last_appraisal}."""
        return {k: dict(v) for k, v in (self._extra().get("companies") or {}).items()}

    def commitments(self) -> dict[str, float]:
        """LP id → committed capital."""
        return dict(self._extra().get("commitments") or {})

    def uncalled(self) -> float:
        """Commitments not yet called."""
        return float(self._extra().get("uncalled", 0.0) or 0.0)

    def irr(self) -> float | None:
        """The LPs' IRR (fund-years), at the last period close."""
        v = self._extra().get("irr")
        return None if v is None else float(v)

    def tvpi(self) -> float:
        """(distributions + NAV) / paid-in, at the last period close."""
        return float(self._extra().get("tvpi", 0.0) or 0.0)

    def j_curve(self) -> list[list[float]]:
        """[[period, cumulative net cash flow to LPs, NAV], …]."""
        return [list(r) for r in self._extra().get("j_curve") or []]

    async def invest(self, company: str, amount: float) -> dict:
        """Buy `amount` of a private company (investment period only; the
        treasury must hold the cash — call it first)."""
        return await self.instruct("invest", company=company, amount=float(amount))

    async def call(self, amount: float) -> dict:
        """A capital call on the LP unit holders, pro rata to units."""
        return await self.instruct("call", amount=float(amount))

    async def exit(self, company: str, route: str = "trade_sale", pct: float = 1.0,
                   anchors: dict[str, int] | None = None) -> dict:
        """Exit `pct` of a holding: route "trade_sale" (cash now, at the
        model value plus a control premium) or "ipo" (an anchored bookbuild;
        the rest of the stake lists on your fund seat, locked up)."""
        params: dict[str, Any] = {"company": company, "route": route, "pct": float(pct)}
        if anchors:
            params["anchors"] = {str(k): int(v) for k, v in anchors.items()}
        return await self.instruct("exit", **params)

    async def distribute(self, amount: float) -> dict:
        """Pay `amount` from the treasury through the carry waterfall."""
        return await self.instruct("distribute", amount=float(amount))

    def _extra(self) -> dict:
        return dict(self._state.get("extra") or {})

    async def instruct(self, action: str, **params: Any) -> dict:
        """Send any action the firm type allows; returns INSTRUCTION_RESULT data."""
        rid = uuid.uuid4().hex[:12]
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._send(FirmInstruction(firm_id=self.firm_id, action=action,
                                             params=params, request_id=rid))
            return await asyncio.wait_for(fut, RESULT_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            return {"ok": False, "detail": "no answer from the venue",
                    "request_id": rid}
        finally:
            self._pending.pop(rid, None)

    # ── Bank weeks (M19) ─────────────────────────────────────────────
    # A bank (firm_type "bank"): its broker seat is the market-making desk,
    # funded by deposits and wholesale money; it lends to its prime-brokerage
    # clients against haircut collateral. The VENUE computes RWA, margin and
    # breaches — these read its numbers and send terms inside its bounds.

    def _extra(self) -> dict:
        return dict(self._state.get("extra") or {})

    def rwa(self) -> float:
        """Risk-weighted assets (bank)."""
        return float(self._extra().get("rwa", 0.0) or 0.0)

    def capital_ratio(self) -> float:
        """Equity / RWA (bank); the buffer and minimum are in thresholds()."""
        r = self._extra().get("ratio")
        return float(r if r is not None else self._state.get("capital_ratio", 0.0) or 0.0)

    def thresholds(self) -> dict:
        """{"min_capital_ratio", "buffer_ratio", "min_leverage_ratio"} (bank)."""
        return dict(self._extra().get("thresholds") or {})

    def deposits(self) -> float:
        return float(self._extra().get("deposits", 0.0) or 0.0)

    def clients(self) -> dict:
        """client firm id → {drawn, excess, limit, nav, haircut_mult, margin_call}."""
        return {k: dict(v) for k, v in (self._extra().get("clients") or {}).items()}

    def rwa_skew_mult(self) -> float:
        """§19.8: a bank desk skews inventory out harder as its capital ratio
        nears the buffer — × (1 + max(0, buffer / ratio − 1)). 1.0 for any
        other firm type (and while no ratio is known)."""
        if self.firm_type != "bank":
            return 1.0
        ratio = self.capital_ratio()
        buffer = float(self.thresholds().get("buffer_ratio") or 0.0)
        if buffer <= 0:
            return 1.0
        if ratio <= 0:
            return RWA_SKEW_CAP              # no capital left: flatten hard
        return min(RWA_SKEW_CAP, 1.0 + max(0.0, buffer / ratio - 1.0))

    async def set_deposit_rate(self, rate: float) -> dict:
        """The rate the bank pays depositors (bounded by the venue)."""
        return await self.instruct("set_deposit_rate", rate=float(rate))

    async def set_pb_terms(self, spread_bp: float | None = None,
                           haircuts: dict | None = None, client: str | None = None,
                           credit_limit: float | None = None) -> dict:
        """PB spread (bp over the 3M zero), haircuts per class (never below
        their floors), and/or one client's credit limit."""
        params: dict[str, Any] = {}
        if spread_bp is not None:
            params["spread_bp"] = float(spread_bp)
        if haircuts:
            params["haircuts"] = {k: float(v) for k, v in haircuts.items()}
        if client is not None:
            params["client"] = client
            if credit_limit is not None:
                params["credit_limit"] = float(credit_limit)
        return await self.instruct("set_pb_terms", **params)

    async def borrow_wholesale(self, amount: float) -> dict:
        return await self.instruct("borrow_wholesale", amount=float(amount))

    async def repay_wholesale(self, amount: float) -> dict:
        return await self.instruct("repay_wholesale", amount=float(amount))

    async def accept_client(self, firm_id: str) -> dict:
        return await self.instruct("accept_client", firm_id=firm_id)

    async def drop_client(self, firm_id: str) -> dict:
        return await self.instruct("drop_client", firm_id=firm_id)

    # ── Structured notes (M26, a bank in a structured week) ──────────
    # The bank picks a template and its terms inside the teacher's bounds;
    # the venue prices it, publishes the estimated value and runs the
    # fixed-price bookbuild. Its own seats may not subscribe.

    async def issue_note(self, template: str, underlying: str, terms: dict,
                         units: int, window_ticks: int = 100,
                         issuer_margin: float = 0.02) -> dict:
        """Announce a note: "barrier" ({kind, strike, barrier, days, ratio}),
        "autocall" ({obs_days, autocall, coupon, coupon_barrier, ki}; the
        coupon you choose implies the margin) or "cpn" ({protection, days,
        cap?}; the participation is solved from issuer_margin). Refused with
        NOTE_BOUNDS and the reason when a term is out of bounds."""
        return await self.instruct("issue_note", template=str(template),
                                   underlying=str(underlying), terms=dict(terms),
                                   units=int(units), window_ticks=int(window_ticks),
                                   issuer_margin=float(issuer_margin))

    def notes(self) -> list[dict]:
        """The bank's notes (FirmState.extra.structured.notes): terms, status,
        outstanding, estimated value, fair (the liability), holder value,
        barrier distance, next observation."""
        return [dict(n) for n in (self._extra().get("structured") or {}).get("notes") or []]

    def note_greeks(self) -> dict[str, dict]:
        """underlying → {delta, gamma, vega, hedge_delta, net_delta} of the
        structured book from the bank's side (it is short what it sold)."""
        return {k: dict(v) for k, v in
                ((self._extra().get("structured") or {}).get("greeks") or {}).items()}

    # ── Liability-driven firms and multi-managers (M27) ──────────────
    # An insurer or a pension owes money in the future; the VENUE values
    # those promises on the curve every tick. These read its numbers.

    def _panel(self, key: str) -> dict:
        return dict(self._extra().get(key) or {})

    def scr(self) -> dict[str, float]:
        """Insurer: the SCR modules {scr_ir, scr_eq, scr_sp, scr_mkt, scr_uw, scr}."""
        return dict(self._panel("insurer").get("scr") or {})

    def solvency_ratio(self) -> float:
        """Insurer: own funds / SCR (buffer and minimum in the same panel)."""
        return float(self._panel("insurer").get("solvency_ratio", 0.0) or 0.0)

    def reserves(self) -> float:
        """Insurer: the claims reserves (PV on the curve × (1 + risk margin))."""
        return float(self._panel("insurer").get("reserves", 0.0) or 0.0)

    def combined_ratio(self) -> float:
        """Insurer: (claims incurred + expenses) / premiums, to date."""
        return float(self._panel("insurer").get("combined_ratio", 0.0) or 0.0)

    def liabilities(self) -> float:
        """Pension: L, the benefits on the curve + spread."""
        return float(self._panel("pension").get("liabilities", 0.0) or 0.0)

    def funded_ratio(self) -> float:
        """Pension: A / L."""
        return float(self._panel("pension").get("funded_ratio", 0.0) or 0.0)

    def hedge_ratio(self) -> float:
        """Pension (or insurer): DV01 of the assets / DV01 of the liabilities."""
        panel = self._panel("pension") or self._panel("insurer")
        return float(panel.get("hedge_ratio", 0.0) or 0.0)

    def liability_dv01(self) -> float:
        """$ per bp the liabilities gain when rates fall 1 bp."""
        p = self._panel("pension")
        if p:
            return float(p.get("dv01_l", 0.0) or 0.0)
        return float(self._panel("insurer").get("liability_dv01", 0.0) or 0.0)

    async def set_hedge_target(self, hr: float) -> dict:
        """State the interest-rate hedge ratio you aim for (informational)."""
        return await self.instruct("set_hedge_target", hr=float(hr))

    def holdings(self) -> dict[str, dict]:
        """Fund of funds (or an investing insurer / pension): target →
        {units, nav_per_unit_published, value, share_of_target, pending,
        redemptions_due} — marked at each target's LAST period close."""
        return {k: dict(v) for k, v in (self._panel("fof").get("holdings") or {}).items()}

    async def subscribe_fund(self, target: str, amount: float) -> dict:
        """Invest treasury cash in another team's fund, struck at its next close."""
        return await self.instruct("subscribe_fund", target=target, amount=float(amount))

    async def redeem_fund(self, target: str, amount: float | None = None,
                          units: float | None = None) -> dict:
        """Ask for money back from a fund, struck at its next close (gated)."""
        params: dict[str, Any] = {"target": target}
        if units is not None:
            params["units"] = float(units)
        else:
            params["amount"] = float(amount or 0.0)
        return await self.instruct("redeem_fund", **params)

    def pods(self) -> dict[str, dict]:
        """Multi-strategy: pod (seat) → {K, pnl, dd, gross, limits, cut,
        stopped, paid}."""
        return {k: dict(v) for k, v in (self._extra().get("pods") or {}).items()}

    async def set_pod_limits(self, pod: str, gross_mult: float) -> dict:
        """Tighten one pod's gross limit (never above pod_gross_mult)."""
        return await self.instruct("set_pod_limits", pod=pod, gross_mult=float(gross_mult))

    def line(self) -> dict:
        """PC fund: the subscription line {lender, status, rate, limit,
        borrowing_base, drawn, outstanding, interest, headroom, draws}."""
        return dict(self._extra().get("sub_line") or {})

    async def draw_line(self, amount: float) -> dict:
        """Borrow on the subscription line (repay within max_days from a call)."""
        return await self.instruct("draw_line", amount=float(amount))

    async def repay_line(self, amount: float) -> dict:
        return await self.instruct("repay_line", amount=float(amount))

    async def accept_sub_line(self, pc_firm: str, limit: float, spread_bp: float) -> dict:
        """Bank: open the line the teacher offered to `pc_firm`."""
        return await self.instruct("accept_sub_line", pc_firm=pc_firm,
                                   limit=float(limit), spread_bp=float(spread_bp))

    # ── Plumbing (called by the SDK adapters) ─────────────────────────

    def _on_state(self, state: dict) -> None:
        self._state = dict(state)

    def _on_event(self, event: str, message: str, data: dict) -> None:
        self.events.append((event, message, dict(data)))
        del self.events[:-100]
        if event == "INSTRUCTION_RESULT":
            fut = self._pending.get(str(data.get("request_id") or ""))
            if fut is not None and not fut.done():
                fut.set_result(dict(data))


def wants_protocol_3(owner: Any, base: type) -> bool:
    """True when `owner` overrides a firm hook of its SDK base class."""
    cls = type(owner)
    return any(getattr(cls, h, None) is not getattr(base, h, None)
               for h in ("on_firm_state", "on_firm_event"))


async def route_firm_message(bot: Any, owner: Any, msg: Any) -> bool:
    """Shared adapter: feed a FirmState / FirmEvent to `owner` (an
    arena.Trader or arena.Broker) and its `firm`. False for other messages."""
    import logging
    from shared.messages import FirmEvent, FirmState
    log = logging.getLogger("arena.firm")
    if isinstance(msg, FirmState):
        state = msg.model_dump()
        if getattr(owner, "firm", None) is None:
            owner.firm = Firm(bot._send, state)
        else:
            owner.firm._on_state(state)
        try:
            owner.on_firm_state(state)
        except Exception:
            log.exception("on_firm_state raised — ignored")
        return True
    if isinstance(msg, FirmEvent):
        if getattr(owner, "firm", None) is not None:
            owner.firm._on_event(msg.event, msg.message, dict(msg.data))
        try:
            owner.on_firm_event(msg.event, msg.message, dict(msg.data))
        except Exception:
            log.exception("on_firm_event raised — ignored")
        return True
    return False
