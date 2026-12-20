"""
exchange/swap_engine.py — listed interest-rate swaps on a venue (M12 §12.5).

``IRS_5Y`` / ``IRS_10Y`` (or any scenario ``{"symbol", "class": "swap", …}``
entry): class ``swap``, positions = signed notional in units of 100,000, the
buyer PAYS fixed. The CLOB trades a price = fixed rate × 100 (tick 0.0025 =
¼ bp). The venue mark is the PAR rate of the curve × 100, recomputed every
tick from ``_df_source(server)`` — M10's ``market_state.curves["USD"]`` when
it exists, else the flat ``OPTIONS_FLAT_RATE`` curve — so swaps come alive
with the real curve the moment M10 merges.

Valuation: a pay-fixed swap at R is worth ``(par − R) × annuity`` per unit
notional, so with the spec multiplier = ``notional × annuity / 100`` the
futures machinery is exact: unsettled P&L = ``(mark − avg) × qty ×
multiplier``, daily variation margin (``settle_every_ticks`` =
TICKS_PER_DAY), expiry at ``maturity_day``. The annuity (hence the
multiplier) is refreshed just before each variation settlement; between
settlements it is the last settlement's.

DV01 (§12.4 convention): ``dv01 = (mark(curve −1bp) − mark(curve +1bp)) / 2``
per unit — NEGATIVE for a pay-fixed position. ``dv01_based`` margin is
``|dv01 × qty| × DV01_MARGIN_BP`` (M10's one ``dv01_based`` model); the team
limit ``position_limits["dv01"]`` is M10's single DV01_LIMIT check
(rates.dv01_limit_error) over bonds, ZN and swaps, in base-currency $/bp.

COUPON netting on each 3M reset (every ``float_tenor × 252`` days on the
tick bridge): ``notional × (L − R) × 0.25`` to the fixed payer, with ``L``
the curve's simple 3M rate and ``R`` the position's own fixed rate (the
volume-weighted rate of its fills, tracked here because variation margin
resets ``avg_cost`` to the mark).
"""

from __future__ import annotations

import logging
from typing import Any

import exchange.config as config
import exchange.instruments as instruments
import plugins.instruments.swaps as sw
from shared.messages import SessionEvent

logger = logging.getLogger("exchange.server")

TICK_ORDER = 4


class SwapEngine:
    """Marks, dv01, coupons and fixed-rate tracking for one venue's swaps."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self.contracts: list[str] = []
        self.analytics: dict[str, dict[str, float]] = {}
        # (team_id, symbol) → [signed units, fixed rate] (the position's own R).
        self.fixed: dict[tuple[str, str], list[float]] = {}
        self.coupons_paid: list[dict[str, Any]] = []

    @property
    def active(self) -> bool:
        return bool(self.contracts)

    # ------------------------------------------------------------------
    # Listing
    # ------------------------------------------------------------------

    def configure(self, scenario: Any) -> list[str]:
        """List the scenario's swap entries (or IRS_5Y/IRS_10Y if none)."""
        from plugins.instruments.options_integration import identity_price_fn
        entries = [dict(e) for e in (getattr(scenario, "instruments", None) or [])
                   if isinstance(e, dict) and (e.get("class") or e.get("asset_class")) == "swap"]
        if not entries:
            entries = [{"symbol": sym, "class": "swap", "maturity_years": yrs}
                       for sym, yrs in sw.DEFAULT_SWAPS.items()]
        s, reg = self.s, self.s.registry
        listed: list[str] = []
        for entry in entries:
            try:
                spec = sw.spec_from_entry(entry, max(1, config.TICKS_PER_DAY))
                spec = self._dated_from_listing(spec)
            except (ValueError, TypeError, KeyError) as exc:
                logger.warning("SWAPS  entry %s skipped: %s", entry.get("symbol"), exc)
                continue
            if spec.symbol in s.books:
                self.add_contract(spec.symbol)
                continue
            par, ann, _ = self.curve_values(spec)
            spec = self._with_annuity(spec, ann)
            base = round(par * 100.0, 6)
            if reg.spec_for(spec.symbol) != spec:
                reg.register_instrument(spec, identity_price_fn(spec.symbol),
                                        base_price=base, color="#38bdf8",
                                        tick_order=TICK_ORDER)
            s._list_instrument(spec, None, base, "#38bdf8",
                               tick_order=TICK_ORDER, register=False)
            self.add_contract(spec.symbol)
            listed.append(spec.symbol)
        if listed:
            logger.info("SWAPS LISTED  %s", ", ".join(listed))
        return listed

    def _dated_from_listing(self, spec: Any) -> Any:
        """M10's day clock: maturity counted from the LISTING day, so
        maturity_day / expiry_day are absolute (like M11's forwards)."""
        from dataclasses import replace
        from plugins.instruments.options_integration import listing_day_of
        day = listing_day_of(self.s)
        if not day:
            return spec
        md = int(spec.params.get("maturity_day", spec.expiry_day)) + day
        return replace(spec, expiry_day=md,
                       params=dict(spec.params, maturity_day=md))

    def add_contract(self, symbol: str) -> None:
        if symbol not in self.contracts:
            self.contracts.append(symbol)
        instruments.DV01_SOURCES[symbol] = lambda sym=symbol: self.dv01_unit(sym)
        try:
            self.reprice([symbol])
        except Exception:
            logger.exception("SWAPS  first pricing of %s failed", symbol)

    def live(self) -> list[str]:
        books = self.s.books
        alive = [c for c in self.contracts if c in books]
        if len(alive) != len(self.contracts):
            for c in [c for c in self.contracts if c not in books]:
                self.contracts.remove(c)
                self.analytics.pop(c, None)
        return alive

    # ------------------------------------------------------------------
    # Curve values
    # ------------------------------------------------------------------

    def years_left(self, spec: Any) -> float:
        """Remaining life in years on the day clock (floored at one day)."""
        from exchange.options_engine import day_clock_now
        md = spec.params.get("maturity_day", spec.expiry_day)
        return max(1.0 / 252.0, (int(md) - day_clock_now(self.s)) / 252.0)

    def curve_values(self, spec: Any) -> tuple[float, float, float]:
        """(par rate, annuity, dv01 per unit notional) for `spec` now."""
        from exchange.options_engine import _df_source
        df = _df_source(self.s)
        T = self.years_left(spec)
        freq = int(spec.params.get("pay_freq", 2))
        par = sw.par_rate(df, T, freq)
        ann = sw.annuity(df, T, freq)
        dv01 = sw.swap_dv01(sw.shift_curve(df, -1.0), sw.shift_curve(df, 1.0),
                            par, T, freq, float(spec.params.get("float_tenor", 0.25)))
        return par, ann, dv01

    @staticmethod
    def _with_annuity(spec: Any, ann: float) -> Any:
        from dataclasses import replace
        unit = float(spec.params.get("notional_unit", sw.NOTIONAL_UNIT))
        mult = unit * ann / 100.0
        return spec if abs(mult - spec.multiplier) < 1e-9 else replace(spec, multiplier=mult)

    def dv01_unit(self, symbol: str) -> float:
        """dv01 of ONE unit (100,000 notional) of `symbol`, in dollars."""
        a = self.analytics.get(symbol)
        return a["dv01"] if a else 0.0

    # ------------------------------------------------------------------
    # The tick
    # ------------------------------------------------------------------

    def reprice(self, symbols: list[str] | None = None) -> None:
        s, reg = self.s, self.s.registry
        for sym in (symbols if symbols is not None else self.live()):
            spec = s.specs[sym]
            par, ann, dv01 = self.curve_values(spec)
            unit = float(spec.params.get("notional_unit", sw.NOTIONAL_UNIT))
            mark = par * 100.0
            self.analytics[sym] = {"mark": mark, "par_rate": par, "annuity": ann,
                                   "dv01": dv01 * unit, "T": self.years_left(spec)}
            s.ref_prices[sym] = mark
            eng = s.price_engines.get(sym)
            if eng is not None:
                eng.impact_buffer = 0.0
                eng.fair_value = mark
                eng.market_price = mark
            if sym in reg.securities:
                reg.prices[sym] = mark
                reg.securities[sym]["current_price"] = mark

    def _refresh_multipliers(self) -> None:
        """New annuity → new multiplier, just before a variation settlement."""
        from exchange.settlement import settle_every_ticks
        s, reg = self.s, self.s.registry
        for sym in self.live():
            spec = s.specs[sym]
            if s.tick % settle_every_ticks(spec):
                continue
            new = self._with_annuity(spec, self.analytics[sym]["annuity"])
            if new is spec:
                continue
            if sym in reg.securities:
                reg.replace_spec(new)
            s.specs[sym] = new
            rec = s.listed_instruments.get(sym)
            if rec is not None:
                rec["spec"] = new.to_dict()

    async def on_tick(self) -> None:
        if not self.live():
            return
        try:
            self.reprice()
            self._refresh_multipliers()
        except Exception:
            logger.exception("SWAPS  repricing failed — marks kept")
        await self._coupons_due()

    # ------------------------------------------------------------------
    # Fixed-rate tracking and coupons
    # ------------------------------------------------------------------

    def on_trade(self, trade: Any) -> None:
        """Track each side's own fixed rate (volume-weighted over its fills)."""
        rate = float(trade.price) / 100.0
        for tid, signed in ((trade.buyer_id, trade.quantity),
                            (trade.seller_id, -trade.quantity)):
            key = (tid, trade.symbol)
            q, r = self.fixed.get(key, [0.0, rate])
            new = q + signed
            if q == 0 or (q > 0) == (signed > 0):
                r = (abs(q) * r + abs(signed) * rate) / (abs(q) + abs(signed))
            elif abs(signed) > abs(q):
                r = rate                       # flipped through zero
            if new == 0:
                self.fixed.pop(key, None)
            else:
                self.fixed[key] = [new, r]
        self.s.ref_prices[trade.symbol] = self.analytics.get(
            trade.symbol, {}).get("mark", self.s.ref_prices.get(trade.symbol))

    def fixed_rate(self, team_id: str, symbol: str, avg_cost: float) -> float:
        rec = self.fixed.get((team_id, symbol))
        return rec[1] if rec else avg_cost / 100.0

    def reset_every_ticks(self, spec: Any) -> int:
        tenor = float(spec.params.get("float_tenor", 0.25))
        return max(1, int(round(tenor * 252 * max(1, config.TICKS_PER_DAY))))

    def libor(self, tenor: float = 0.25) -> float:
        """The curve's simple rate for `tenor` (the float fixing)."""
        from exchange.options_engine import _df_source
        df = _df_source(self.s)(tenor)
        return (1.0 / df - 1.0) / tenor

    async def _coupons_due(self) -> None:
        from exchange.options_engine import session_tick
        st = session_tick(self.s)
        if st <= 0:
            return
        for sym in self.live():
            spec = self.s.specs[sym]
            if st % self.reset_every_ticks(spec) == 0:
                await self.pay_coupons(sym)

    async def pay_coupons(self, symbol: str) -> dict[str, float]:
        """3M netting: notional × (L − R) × α to the fixed payer (§12.5)."""
        s = self.s
        spec = s.specs[symbol]
        tenor = float(spec.params.get("float_tenor", 0.25))
        L = self.libor(tenor)
        unit = float(spec.params.get("notional_unit", sw.NOTIONAL_UNIT))
        paid: dict[str, float] = {}
        for p in s.portfolios.values():
            qty = p.positions.get(symbol, 0)
            if not qty or p.role == "observer":
                continue
            R = self.fixed_rate(p.team_id, symbol, p.avg_cost.get(symbol, L * 100))
            amt = sw.float_reset_payment(qty * unit, L, R, tenor)
            p._credit(spec.currency, amt)
            p.realized_pnl += amt
            paid[p.team_id] = round(amt, 2)
            ws = s.clients.get(p.team_id)
            if ws:
                await s._send(ws, p.to_message(s.ref_prices, s.specs))
        self.coupons_paid.append({"symbol": symbol, "tick": s.tick, "libor": L,
                                  "paid": paid})
        await s._broadcast(SessionEvent(
            event="COUPON",
            message=f"{symbol} 3M reset at {L * 100:.3f}% — float vs fixed netted",
            data={"symbol": symbol, "libor": round(L, 6), "alpha": tenor,
                  "paid": paid, "tick": s.tick}))
        return paid

    # ------------------------------------------------------------------
    # Risk
    # ------------------------------------------------------------------

    # The team DV01 limit is NOT checked here: one DV01_LIMIT check covers
    # bonds, ZN and swaps in base-currency $/bp (exchange/rates.py:
    # dv01_limit_error), reading each swap's dv01 through
    # instruments.DV01_SOURCES (registered in add_contract).

    def instrument_mark(self, symbol: str) -> dict[str, float]:
        a = self.analytics.get(symbol)
        if not a:
            return {}
        return {"mark": round(a["mark"], 6), "par_rate": round(a["par_rate"], 8),
                "annuity": round(a["annuity"], 6), "dv01": round(a["dv01"], 4),
                "T": round(a["T"], 6)}
