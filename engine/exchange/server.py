"""
exchange/server.py — AlgoArena WebSocket exchange server.

Run with:  python -m exchange.server
           (or)  python exchange/server.py

Architecture
------------
* One OrderBook per registered security.
* One Portfolio per connected team; portfolios survive reconnects.
* Three background loops: book snapshots, leaderboard, price ticks.
* Teacher controls the session from an interactive CLI on stdin.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import pathlib
import random
import signal
import socket
import sys
import time
import uuid
from collections import defaultdict, deque
from dataclasses import InitVar, dataclass, field
from datetime import datetime
from typing import Any, Mapping

import websockets
import websockets.exceptions
from pydantic import BaseModel, ValidationError

import exchange.config as config
import exchange.day_clock as day_clock
import exchange.financing as financing
import exchange.fx_ledger as fx_ledger
import exchange.fx_settlement as fx_settlement
import exchange.instruments as instruments
from exchange.compat import LegacyPortfolioAPI, LegacyServerAPI
import exchange.ipo as ipo_mod
import exchange.margin as margin
import exchange.market_state as market_state
import exchange.persistence as persistence
import exchange.rates as rates
import exchange.scenario as scenario_mod
import exchange.leadlag as leadlag
import exchange.mlalpha as mlalpha
import exchange.scoring as scoring
import exchange.seats as seats
from exchange.settlement import SettlementEngine
from exchange.fx_engine import FXEngine
import exchange.upgrades as upgrades
import shared.auth as auth
from exchange.calendar import CARRY_SHIFT, DIVIDEND, RATES_KINDS, MarketCalendar
from exchange.calendar import FX_KINDS, VOL_KINDS
from exchange.calendar import SECURITIZED_KINDS                 # M13
import exchange.securitized_engine as securitized_engine     # M13
from exchange.calendar import REGION_KINDS                      # M14
import exchange.regions as regions_mod                          # M14
import exchange.firms as firms_mod                              # M17
from exchange.calendar import WORLD_KINDS                       # M16
import exchange.world as world_mod                              # M16
import exchange.local_settlement as local_settlement            # M16
from exchange.calendar import CREDIT_DERIV_KINDS                # M21
import exchange.credit_derivs as credit_derivs_mod              # M21
import exchange.encumbrance as encumbrance_mod                  # M22
import exchange.etf as etf_mod                                  # M22
import exchange.primary as primary_mod                          # M22
import plugins.instruments.etf as etf_instruments               # M22
from exchange.calendar import VOL_PRODUCT_KINDS                 # M23
import exchange.vol_products as vol_products_mod                # M23
import exchange.repo as repo_mod                                # M24
import exchange.mmf as mmf_mod                                  # M24
import plugins.instruments.repo as repo_instruments             # M24
from exchange.calendar import HYBRID_KINDS                      # M25
import exchange.hybrids as hybrids_mod                          # M25
import plugins.instruments.hybrids as hybrid_instruments        # M25
import exchange.combos as combos_mod                            # M27 §27.4
import exchange.early_exercise as early_exercise_mod            # M27 §27.5
from exchange.calendar import FLASH, HEADLINE              # weeks 7 / 10
import exchange.limits as limits
from exchange.circuit_breaker import CircuitBreaker
import exchange.price_engine as price_engine
from exchange.price_engine import PriceEngine
from shared.messages import (
    BookSnapshot,
    CancelOrder,
    CommandAck,
    ErrorMsg,
    Handshake,
    Leaderboard,
    OrderAck,
    QueueUpdate,
    SecurityDef,
    LadderSnapshot,
    LadderLevel,
    LadderBlock,
    PlaceOrder,
    PortfolioUpdate,
    IPOSubscribe,
    ManualOrder,
    SeatRequest,
    SessionEvent,
    TeacherCommand,
    TradeExecution,
    UpgradeRequest,
    Incorporate,                                                # M17
    FirmInstruction,                                            # M17
    PrimaryOrder,                                               # M22
    ExerciseRequest,                                            # M25
    parse_message,
)
import shared.messages as messages
import plugins.instruments.commodities as commodities
import plugins.instruments.rates_integration as rates_integration
import plugins.instruments.fx_integration as fx_integration
import plugins.instruments.securitized as securitized      # M13
import plugins.instruments.credit_integration as credit_integration  # M21
import plugins.instruments.regional as regional            # M14
from exchange.options_engine import OptionsEngine  # M12 options/swaps
from plugins.instruments.spec import InstrumentSpec
from shared.exchange_url import bind_line_once
from shared.orderbook import OrderBook, Trade

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# The venue's own currency: fees, rebates and legacy `cash` writes settle in
# it whatever the instrument's currency (docs/MULTI_ASSET_IMPLEMENTATION.md
# §8.4). It is also the base currency every score is in.
_VENUE_CCY = fx_ledger.BASE

# How many price levels per side the disconnect sweep inspects when working
# out which levels need a QueueUpdate. High enough to cover any real book;
# the cancel itself is depth-independent (OrderBook.cancel_team_orders).
_SWEEP_SCAN_LEVELS = 10_000

# Owner-only SessionEvents that are also written to the session tape. These
# are the risk/primary-market moments the graded live-readiness bars turn on
# (scripts/live_readiness.py) and they never reach the broadcast bus, so
# without this the tape cannot show them. ORDER_REJECT is deliberately absent:
# it is the teacher relay copy of a rejection already recorded from the
# ErrorMsg sent to the bot, and recording both would double-count rejects.
# The request being handled (M15 §15.2): (connection, the request's
# cl_ord_id) for the duration of _handle_place_order / _handle_cancel_order.
# _send stamps that cl_ord_id on the OrderAck, or the ErrorMsg, it addresses
# to that connection, so the ~30 reject sites need no edit. Each handle_client
# runs in its own task with its own context; a nested handler (a stop fired
# inside another team's order) rebinds it and restores it on the way out.
_REQ: contextvars.ContextVar[tuple[Any, str] | None] = contextvars.ContextVar(
    "algoarena_request", default=None)

_OWNER_AUDIT_EVENTS = frozenset({
    "STOP_TRIGGERED",       # week 5: the stop actually fired
    "MARGIN_CALL",          # weeks 5/9: leverage warning, per team
    "IPO_SUB_RESULT",       # weeks 4/6/8: bookbuild participation
})


def _new_part_stats() -> dict:
    """Empty cumulative activity record for one participant."""
    return {"trade_count": 0, "volume": 0.0, "buy_count": 0,
            "sell_count": 0, "maker_count": 0,
            "shares_bought": 0, "shares_sold": 0,
            # Adverse-selection markout sums ($) on our PASSIVE fills, by
            # horizon; negative = picked off. markout_fills = passive fills
            # that have reached the 1s horizon (the denominator for avg).
            "markout_100ms": 0.0, "markout_1s": 0.0, "markout_5s": 0.0,
            "markout_fills": 0,
            # Accepted order + cancel messages, for the order-to-trade ratio
            # (OTR = msgs / trades). Real venues police it; a high OTR is
            # cancel/replace spam that loads the book without providing fills.
            "msgs": 0}


def _percentile(sorted_values: list[float], p: float) -> float:
    """The p-th percentile (0..100) of an already-sorted list.

    Hand-rolled linear interpolation between closest ranks — the same method
    numpy.percentile uses by default, mirrored from scripts/latency_replay.py
    so the live server-side numbers line up with the offline latency tools.
    Returns 0.0 for an empty input.
    """
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_values[0])
    if p <= 0:
        return float(sorted_values[0])
    if p >= 100:
        return float(sorted_values[-1])
    rank = (p / 100.0) * (n - 1)
    lo = int(rank)
    hi = min(lo + 1, n - 1)
    frac = rank - lo
    return float(sorted_values[lo]
                 + (sorted_values[hi] - sorted_values[lo]) * frac)


# ---------------------------------------------------------------------------
# Per-team portfolio state
# ---------------------------------------------------------------------------

def _close_cash_elsewhere(spec: InstrumentSpec) -> bool:
    """Margin-settled classes whose closing P&L does NOT go to cash in
    Portfolio.apply_margin_fill() because another path already moves it:

    * varswap — the exact variance ledger (exchange/vol_products.py:
      book_side) undoes the generic realised P&L on the closed part and pays
      V − paid itself, at every fill and every forced close.
    * NDF — USD-settled with P&L qty × mult × (F − entry) / F (ndf_pnl), not
      (F − entry) × mult. Lead's decision: keep today's behaviour, where cash
      moves only through ndf_pnl (settle_variation at fixing/marks, and
      exchange/fx_settlement.apply_ndf_fill on a close). NDF fills never route
      here (instruments.apply_fill sends them to apply_ndf_fill); this guard
      keeps a direct/legacy call from paying the wrong formula.

    Every other margin-settled class (futures of every kind — index, VX,
    treasury, commodity, regional — and listed swaps) is settled only by
    settle_variation(), which resets the entry to the mark, so the close pays.
    """
    return (spec.asset_class == "varswap"
            or spec.params.get("pair_kind") == "ndf")


@dataclass
class Portfolio(LegacyPortfolioAPI):
    """Tracks cash, positions, P&L, and fees for a single team.

    Cash is held per currency in `cash_by_ccy` (the "USD" key is always
    present); `cash` is the base-currency total and stays a plain float for
    every existing reader and writer. Fills, marks and exposures dispatch on
    the symbol's InstrumentSpec (exchange/instruments.py): pass the server's
    spec table as `specs`, or leave it out to resolve each symbol from the
    global registry (offline tools, tests).
    """

    team_id: str
    role: str   # "broker" | "trader" | "observer"
    level: int
    # Opening balance in USD. An init-only argument: after construction
    # `cash` is the property below, backed by cash_by_ccy. None → the
    # config default, read at construction time.
    cash: InitVar[float | None] = None
    positions: dict[str, int] = field(default_factory=dict)   # symbol → qty
    avg_cost: dict[str, float] = field(default_factory=dict)  # symbol → avg entry price
    realized_pnl: float = 0.0
    total_fees_paid: float = 0.0
    total_rebates_earned: float = 0.0
    total_carry_paid: float = 0.0    # margin interest + short borrow fees
    starting_cash: float = 0.0       # set on creation; maintenance baseline
    liquidated: bool = False
    # Set when the risk_shield upgrade waives a margin call: the tick until
    # which this book is exempt from the maintenance check. Not persisted —
    # a grace period is a within-session courtesy, not a season-long one.
    shield_until_tick: int = 0
    # One-shot latch for the house-bot maintenance exemption: the warning is
    # logged the first time an exempt book crosses the threshold, not every
    # tick for the rest of the week.
    house_warned: bool = False
    # One-shot latch for the earned-leverage margin call (config.LEVERAGE_ENABLED):
    # set when margin_ratio first falls below MARGIN_CALL_RATIO so the warning
    # fires once, cleared when the team recovers back above the ratio.
    margin_called: bool = False
    # Currency → cash balance in that currency. "USD" always present.
    cash_by_ccy: dict[str, float] = field(default_factory=dict)
    # M11: unsettled FX spot legs, {symbol, ccy, amount, due_tick, due_day}
    # (exchange/fx_settlement.py). Counted in net worth at the current rate.
    pending_settlements: list[dict] = field(default_factory=list)

    def __post_init__(self, cash: float | None) -> None:
        if not self.cash_by_ccy:
            self.cash_by_ccy = {
                _VENUE_CCY: config.INITIAL_CASH if cash is None else cash}
        else:
            self.cash_by_ccy.setdefault(_VENUE_CCY, 0.0)
        if not self.starting_cash:
            self.starting_cash = self.cash

    # -- Cash ----------------------------------------------------------

    def _get_cash(self) -> float:
        """Base-currency total of every currency balance (exchange/fx_ledger.py)."""
        balances = self.cash_by_ccy
        if len(balances) == 1:
            return balances[_VENUE_CCY]
        return sum(amt * fx_ledger.rate_to_base(ccy)
                   for ccy, amt in balances.items())

    def _set_cash(self, value: float) -> None:
        """Legacy writers set the base-currency total: the USD balance moves
        so that the total equals `value` (other currencies are untouched)."""
        balances = self.cash_by_ccy
        if len(balances) == 1:
            balances[_VENUE_CCY] = value
            return
        others = sum(amt * fx_ledger.rate_to_base(ccy)
                     for ccy, amt in balances.items() if ccy != _VENUE_CCY)
        balances[_VENUE_CCY] = value - others

    def _credit(self, ccy: str, amount: float) -> None:
        """Add `amount` (signed) to one currency balance."""
        self.cash_by_ccy[ccy] = self.cash_by_ccy.get(ccy, 0.0) + amount

    @staticmethod
    def _spec_of(spec: InstrumentSpec | str) -> InstrumentSpec:
        """Accept a spec, or a bare symbol (pre-M8 callers) and resolve it."""
        if isinstance(spec, str):
            return instruments.spec_for_symbol(spec)
        return spec

    # -- Fills -----------------------------------------------------------

    def apply_buy(self, spec: InstrumentSpec | str, price: float, qty: int,
                  fee: float, rebate: float = 0.0) -> None:
        """Record a buy fill: debit cash, update position and average cost.

        Signed average-cost accounting: buying while SHORT is a cover and
        realises (avg_short − price) on the covered part — the old code
        skipped that, so a short round trip gained cash but booked zero
        realized P&L (attribution bug; net worth was always right).

        The notional is paid in the instrument's currency; fees and rebates
        always settle in USD, the venue's currency.
        """
        spec = self._spec_of(spec)
        notional = spec.notional(price, qty)
        if spec.currency == _VENUE_CCY:
            self.cash_by_ccy[_VENUE_CCY] -= notional + fee - rebate
        else:
            self._credit(spec.currency, -notional)
            self._credit(_VENUE_CCY, rebate - fee)
        self.total_fees_paid += fee
        self.total_rebates_earned += rebate
        self._book_signed_fill(spec.symbol, price, +qty, spec.multiplier)

    def apply_sell(self, spec: InstrumentSpec | str, price: float, qty: int,
                   fee: float, rebate: float = 0.0) -> None:
        """Record a sell fill: credit cash, realise P&L, update position.

        Selling while long realises (price − avg) on the closed part;
        selling flat/short OPENS a short at a tracked entry price, so an
        open short marks to market like any position.
        """
        spec = self._spec_of(spec)
        notional = spec.notional(price, qty)
        if spec.currency == _VENUE_CCY:
            self.cash_by_ccy[_VENUE_CCY] += notional - fee + rebate
        else:
            self._credit(spec.currency, notional)
            self._credit(_VENUE_CCY, rebate - fee)
        self.total_fees_paid += fee
        self.total_rebates_earned += rebate
        self._book_signed_fill(spec.symbol, price, -qty, spec.multiplier)

    def _book_signed_fill(self, symbol: str, price: float, signed: int,
                          multiplier: float = 1.0) -> float:
        """Position/avg-cost/realized bookkeeping for a fill of `signed` units.

        One rule for longs and shorts alike: same direction extends the
        position at a volume-weighted entry; opposite direction realises
        (price − avg) × closed × sign(old) × multiplier on the part that
        closes, and a flip re-opens the remainder at the fill price.
        Prices and avg_cost are per unit; only realised money scales.

        Returns the amount realised by this fill (0.0 when it only opens or
        extends). Moves no cash: notional-paying callers already got their
        P&L through the notional; apply_margin_fill() pays it explicitly.
        """
        old = self.positions.get(symbol, 0)
        entry = self.avg_cost.get(symbol, price)
        realised = 0.0

        if old == 0 or (old > 0) == (signed > 0):
            total = abs(old) + abs(signed)
            self.avg_cost[symbol] = (
                (abs(old) * entry + abs(signed) * price) / total
                if total else price)
        else:
            closed = min(abs(old), abs(signed))
            direction = 1 if old > 0 else -1
            realised = (price - entry) * closed * direction * multiplier
            self.realized_pnl += realised
            if abs(signed) > abs(old):
                self.avg_cost[symbol] = price      # flipped through zero

        self.positions[symbol] = old + signed
        if self.positions[symbol] == 0:
            self.avg_cost.pop(symbol, None)
        return realised

    # -- Margin-settled instruments (futures) ----------------------------

    def apply_margin_fill(self, spec: InstrumentSpec, price: float, qty: int,
                          side: str, fee: float, rebate: float = 0.0) -> None:
        """Record a fill on a variation-margin instrument (a future).

        No notional changes hands — a future is a promise, not a purchase.
        Opening or adding moves only fees. Closing (all or part, or the closed
        leg of a flip) pays (price − entry) × closed × sign × multiplier into
        the spec's currency — the money settle_variation() would have paid had
        the position been marked there. settle_variation() resets the entry to
        each mark, so a close only realises the move since the last
        settlement: nothing is counted twice.

        Classes whose closing cash already moves elsewhere are left alone
        (_close_cash_elsewhere): a variance swap's exact ledger
        (exchange/vol_products.py:book_side) reverses this realised P&L and
        pays V − paid itself. NDFs never reach this method — they book through
        exchange/fx_settlement.apply_ndf_fill (USD, ndf_pnl).
        """
        self._credit(_VENUE_CCY, rebate - fee)
        self.total_fees_paid += fee
        self.total_rebates_earned += rebate
        signed = qty if side == "buy" else -qty
        realised = self._book_signed_fill(spec.symbol, price, signed,
                                          spec.multiplier)
        if realised and not _close_cash_elsewhere(spec):
            self._credit(spec.currency, realised)

    def settle_variation(self, spec: InstrumentSpec, mark: float) -> float:
        """Pay or collect variation margin against `mark`. Returns the amount.

        This is the mechanic that makes a future cash-settled: the open gain or
        loss becomes real money and the entry price is reset to the mark, so
        nothing is left unsettled.
        """
        sym = spec.symbol
        qty = self.positions.get(sym, 0)
        if not qty:
            return 0.0
        entry = self.avg_cost.get(sym, mark)
        variation = (mark - entry) * qty * spec.multiplier
        if spec.params.get("pair_kind") == "ndf":     # M16: USD, ΔF / F
            variation = instruments.ndf_pnl(spec, qty, entry, mark)
        self._credit(spec.currency, variation)
        self.realized_pnl += variation
        self.avg_cost[sym] = mark
        return variation

    def margin_used(self, specs: Mapping[str, InstrumentSpec] | None = None,
                    marks: Mapping[str, float] | None = None) -> float:
        """Initial margin tied up by open margin-settled positions
        (exchange/margin.py:portfolio_requirement)."""
        return margin.portfolio_requirement(self, specs, marks)

    def free_cash(self, specs: Mapping[str, InstrumentSpec] | None = None,
                  marks: Mapping[str, float] | None = None) -> float:
        """Cash not tied up as margin — what a new margin call can draw on."""
        return self.cash - self.margin_used(specs, marks)

    # -- Marks -----------------------------------------------------------

    def unrealized_pnl(self, ref_prices: dict[str, float],
                       specs: Mapping[str, InstrumentSpec] | None = None) -> float:
        total = 0.0
        for sym, qty in self.positions.items():
            if qty:
                ref = ref_prices.get(sym, self.avg_cost.get(sym, 0.0))
                spec = instruments.lookup(specs, sym)
                pnl = (ref - self.avg_cost.get(sym, ref)) * qty * spec.multiplier
                if spec.params.get("pair_kind") == "ndf":     # M16: USD
                    pnl = instruments.ndf_pnl(spec, qty, self.avg_cost.get(sym, ref), ref)
                if spec.currency != _VENUE_CCY:
                    pnl *= fx_ledger.rate_to_base(spec.currency)
                total += pnl
        return total

    def net_worth(self, ref_prices: dict[str, float],
                  bidask: dict[str, tuple] | None = None,
                  specs: Mapping[str, InstrumentSpec] | None = None) -> float:
        """Mark-to-market net worth.

        With `bidask` (symbol → (best_bid, best_ask)), marks conservatively:
        longs at the bid, shorts at the ask — the way real risk systems mark.

        Each position contributes instruments.position_value(): a future is
        not owned inventory, so only its unsettled variation since the last
        mark counts — qty × price would credit a notional nobody paid for.
        """
        mv = 0.0
        for sym, qty in self.positions.items():
            ref = ref_prices.get(sym, self.avg_cost.get(sym, 0.0))
            if bidask and sym in bidask:
                bid, ask = bidask[sym]
                if qty > 0 and bid:
                    ref = bid
                elif qty < 0 and ask:
                    ref = ask
            spec = instruments.lookup(specs, sym)
            value = instruments.position_value(
                spec, qty, self.avg_cost.get(sym, ref), ref)
            if spec.currency != _VENUE_CCY:
                value *= fx_ledger.rate_to_base(spec.currency)
            mv += value
        if instruments.PORTFOLIO_EXTRAS:      # M24: repo interest / term MTM
            mv += instruments.portfolio_extra(self)
        if self.pending_settlements:          # M11: unsettled FX legs
            return self.cash + mv + fx_settlement.pending_value(self)
        return self.cash + mv

    # -- Leverage / margin views (read-only; see config.LEVERAGE_ENABLED) ----

    def gross_exposure(self, ref_prices: dict[str, float],
                       specs: Mapping[str, InstrumentSpec] | None = None) -> float:
        """Absolute market value of all non-margin-settled (equity) positions.

        Futures post margin rather than notional, so they are excluded — the
        leverage regime governs equity gross exposure.
        """
        total = 0.0
        for sym, qty in self.positions.items():
            if not qty:
                continue
            spec = instruments.lookup(specs, sym)
            if instruments.counts_in_gross_exposure(spec):
                value = (abs(qty) * ref_prices.get(sym, self.avg_cost.get(sym, 0.0))
                         * spec.multiplier)
                if spec.currency != _VENUE_CCY:
                    value *= fx_ledger.rate_to_base(spec.currency)
                total += value
        return total

    def equity(self, ref_prices: dict[str, float],
               specs: Mapping[str, InstrumentSpec] | None = None) -> float:
        """Mark-to-market equity — the same figure as net_worth()."""
        return self.net_worth(ref_prices, specs=specs)

    def leverage(self, ref_prices: dict[str, float],
                 specs: Mapping[str, InstrumentSpec] | None = None) -> float:
        """Gross exposure / equity. Returns a large sentinel when equity<=0."""
        eq = self.equity(ref_prices, specs)
        if eq <= 0:
            return 1e9
        return self.gross_exposure(ref_prices, specs) / eq

    def margin_ratio(self, ref_prices: dict[str, float],
                     specs: Mapping[str, InstrumentSpec] | None = None) -> float:
        """Equity / gross exposure — the coverage the margin call watches.

        Returns a large sentinel (999) when there is no gross exposure at all.
        """
        gross = self.gross_exposure(ref_prices, specs)
        if gross <= 0:
            return 999.0
        return self.equity(ref_prices, specs) / gross

    def borrowed(self, ref_prices: dict[str, float],
                 specs: Mapping[str, InstrumentSpec] | None = None) -> float:
        """Financed portion of the book: max(0, gross - equity)."""
        return max(0.0, self.gross_exposure(ref_prices, specs)
                   - self.equity(ref_prices, specs))

    def to_message(self, ref_prices: dict[str, float],
                   specs: Mapping[str, InstrumentSpec] | None = None) -> PortfolioUpdate:
        live = {sym: qty for sym, qty in self.positions.items() if qty}
        return PortfolioUpdate(
            team_id=self.team_id,
            cash=round(self.cash, 4),
            positions=live,
            realized_pnl=round(self.realized_pnl, 4),
            unrealized_pnl=round(self.unrealized_pnl(ref_prices, specs), 4),
            total_fees_paid=round(self.total_fees_paid, 4),
            total_rebates_earned=round(self.total_rebates_earned, 4),
            total_carry_paid=round(self.total_carry_paid, 4),
            liquidated=self.liquidated,
            net_worth=round(self.net_worth(ref_prices, specs=specs), 4),
            gross_exposure=round(self.gross_exposure(ref_prices, specs), 4),
            leverage=round(self.leverage(ref_prices, specs), 4),
            margin_ratio=round(self.margin_ratio(ref_prices, specs), 4),
            borrowed=round(self.borrowed(ref_prices, specs), 4),
            max_leverage=config.leverage_for(self.level),
            # Protocol 2 only (stripped for protocol-1 clients).
            cash_by_ccy={c: round(v, 4) for c, v in self.cash_by_ccy.items()},
            margin_used=round(self.margin_used(specs, ref_prices), 4),
            dv01=round(instruments.portfolio_dv01(self, specs), 4),   # M10
            fx_exposure=self.fx_exposure(ref_prices, specs),
            greeks=margin.portfolio_greeks(self, specs),     # M12; {} without options
            # M16 §16.10: net pending settlement per currency, world weeks only.
            pending_by_ccy=(local_settlement.pending_by_ccy(self)
                            if local_settlement.PUBLISH and self.pending_settlements
                            else {}),
            # M21: CDS CS01 ($/bp, + bought protection); 0.0 (omitted) without one.
            cs01=round(credit_integration.portfolio_cs01(self, specs), 4),
        )

    def fx_exposure(self, ref_prices: dict[str, float],
                    specs: Mapping[str, InstrumentSpec] | None = None
                    ) -> dict[str, float]:
        """M11: currency → base value held in it ({} for a USD-only book,
        so a non-FX PortfolioUpdate is unchanged)."""
        if len(self.cash_by_ccy) == 1 and not self.pending_settlements and all(
                instruments.lookup(specs, s).currency == _VENUE_CCY
                for s, q in self.positions.items() if q):
            return {}
        return {c: round(v, 4) for c, v in
                fx_ledger.active().exposure(self, specs, ref_prices).items()}


# `cash` is an init-only argument of the dataclass; after construction it is
# this property (attached after @dataclass so the decorator does not mistake
# it for the argument's default).
Portfolio.cash = property(  # type: ignore[assignment]
    Portfolio._get_cash, Portfolio._set_cash,
    doc="Base-currency cash total; setting it moves the USD balance.")


# ---------------------------------------------------------------------------
# Exchange server
# ---------------------------------------------------------------------------

class ExchangeServer(LegacyServerAPI):
    """Central WebSocket exchange: matches orders, tracks portfolios, runs the game."""

    def __init__(self) -> None:
        # Eagerly load default securities and shocks onto the global arena.
        import plugins.securities.defaults  # noqa: F401  (registers on import)
        import plugins.securities.futures   # noqa: F401  (ARENA-10, week 9)
        if config.CRYPTO_ENABLED:
            import plugins.securities.crypto  # noqa: F401  (BTC-USD/ETH-USD, opt-in)
        import plugins.shocks.defaults      # noqa: F401
        from plugins import arena
        self.registry = arena
        # symbol → InstrumentSpec, resolved once per symbol (lazily) and
        # refreshed on every listing/delisting. Every "what kind of
        # instrument is this?" question goes through it — see
        # exchange/instruments.py.
        self.specs = instruments.SpecTable(self.registry)
        # Variation margin and expiry (exchange/settlement.py), run once per
        # tick while the session is open. `expired` holds every symbol whose
        # contract has been cash-settled and delisted.
        self.settlement = SettlementEngine(self)
        self.expired: set[str] = set()
        # M10: coupons and maturities run on the day clock (a no-op until a
        # bond is listed).
        self.settlement.day_hooks.append(rates.on_day)
        # M11: this venue's FX ledger (installed as the process-wide one the
        # Portfolio conversions read) and its FX machinery — rates from the
        # pair marks, gross_ccy, T+2, FX_UPDATE (exchange/fx_engine.py).
        self.fx = fx_ledger.install(fx_ledger.FXLedger())
        self.fx_engine = FXEngine(self)
        fx_settlement.set_clock(self)
        # M11: FX spot legs settle T+2 on the day clock (open play: ticks).
        self.settlement.day_hooks.append(fx_settlement.on_day)
        # M12: vol surfaces (self.vol_state), option repricing, swaps —
        # inert until a scenario enables options_enabled / swaps_enabled.
        self.options = OptionsEngine(self)
        # M13: MBS pools and ABS deals — inert until securitized_enabled.
        self.securitized = securitized_engine.SecuritizedEngine(self)
        self.settlement.day_hooks.append(securitized_engine.on_day)
        # M21: CDS, the index, auctions — inert until credit_derivs_enabled.
        self.credit_derivs = credit_derivs_mod.CreditDerivsEngine(self)
        self.settlement.day_hooks.append(credit_derivs_mod.on_day)
        # M22 §22.5: the one encumbrance ledger (M20 lockups, primary-market
        # deliverables, M24 repo collateral). Empty ⇒ the order path skips it.
        self.encumbrances = encumbrance_mod.Encumbrances()
        # M22: the primary-market endpoint (exchange/primary.py) and the ETF
        # house funds (exchange/etf.py) — inert until etfs_enabled.
        self.primary = primary_mod.PrimaryMarket(self)
        self.etfs = etf_mod.ETFEngine(self)
        self.settlement.day_hooks.append(etf_mod.on_day)
        # M23: ARENA_VIX, VX, variance swaps — inert until vol_products_enabled.
        self.vol_products = vol_products_mod.VolProductsEngine(self)
        self.settlement.day_hooks.append(vol_products_mod.on_day)
        # M24: repo tickets, the corridor, specials, the house MMF, TIPS —
        # inert until funding_enabled.
        self.repo = repo_mod.RepoEngine(self)
        self.mmf = mmf_mod.MMFEngine(self)
        self.settlement.day_hooks.append(repo_mod.on_day)
        # M25: convertibles and preferreds — inert until hybrids_enabled.
        self.hybrids = hybrids_mod.HybridsEngine(self)
        self.settlement.day_hooks.append(hybrids_mod.on_day)
        # M27 §27.4: multi-leg orders — no combo spec or book exists until
        # combos_enabled. _combo_ctx is set only while an implied-out
        # combo's legs go through _process_trade.
        self.combos = combos_mod.ComboEngine(self)
        self._combo_ctx: tuple[str, str, str] | None = None
        # M27 §27.5: student early exercise of American options — every
        # request is rejected EXERCISE_DISABLED until early_exercise_enabled.
        self.early_exercise = early_exercise_mod.EarlyExerciseEngine(self)
        # M14: regional sessions, holidays, auctions per region — inert
        # until a scenario enables regions_enabled.
        self.regions = regions_mod.RegionEngine(self)
        # M17: firms (an overlay that owns seats' capital) — holds no firm
        # and every hook returns at once until a scenario enables
        # firms_enabled. firm_history is the scoring input (§17.6):
        # firm_id → [(tick, equity, aum, nav_per_unit), …].
        self.firms = firms_mod.FirmEngine(self)
        self.firm_history = self.firms.history
        # M16: world presets (regions, EM convertibility, Connect) — inert
        # until a scenario enables world_enabled with a non-"us" preset.
        self.world = world_mod.WorldEngine(self)
        # Unlisted priced series (M9: commodity `<root>_SPOT`): a PriceEngine
        # so calendar ramps can drive them, but no book — they are never in
        # self.books / self.price_engines, so nothing that iterates those
        # (SSR, breakers, grants, snapshots) ever sees them.
        self.series_engines: dict[str, PriceEngine] = {}
        # Runtime listings that are not IPOs (scenario `instruments`, teacher
        # `list_instrument`, roll-forward): symbol → {spec, base_price,
        # color, ...}. Persisted in season.json so a restart re-lists them.
        self.listed_instruments: dict[str, dict] = {}
        # Symbols listed by set_scenario, announced by the async caller.
        self._pending_listings: list[str] = []
        # Curves, credit, vol, FX for the model pricers (M10 §10.2,
        # exchange/market_state.py) — one per registry, shared by every
        # venue on it. Empty (inactive) until a rates week installs a curve.
        self.market_state = market_state.shared(self.registry)

        # This venue's own fee schedule: env var → roster ("fees" on the team
        # whose exchange_port is ours) → default. Re-resolved on demand
        # afterwards, so a live edit needs no restart (config.refresh_venue_fees).
        config.refresh_venue_fees(force=True)

        # One matching engine per listed security.
        self.books: dict[str, OrderBook] = {
            s.id: OrderBook(s.id, fee_rate=config.FEE_RATE,
                            tick_size=config.TICK_SIZE,
                            stp_key=self._stp_key)
            for s in self.registry.list_securities()
        }

        # team_id → Portfolio (survives reconnects within a session)
        self.portfolios: dict[str, Portfolio] = {}

        # Active WebSocket connections (team_id ↔ websocket)
        self.clients: dict[str, Any] = {}
        self.ws_to_team: dict[Any, str] = {}
        # team_id → Handshake.protocol. 1 (every pre-M8 bot, and anyone not
        # in here) receives exactly the pre-M8 messages; 2 also receives the
        # multi-asset fields (shared/messages.py:PART2_FIELDS).
        self.protocol: dict[str, int] = {}
        # Wire gateway (M15, exchange/gateway/): the FIX session registry when
        # WIRE_GATEWAY=true started it, else None. Ids whose live connection
        # is order-entry only (a FIX session) get no broadcasts: their market
        # data is the binary feed.
        self.fix: Any = None
        self._order_entry_only: set[str] = set()

        # Reference prices used for P&L marking — kept in sync by PriceEngine.
        self.ref_prices: dict[str, float] = dict(self.registry.prices)

        # One PriceEngine per symbol — drives market price discovery.
        self.price_engines: dict[str, PriceEngine] = {
            sym: PriceEngine(
                sym,
                self.registry.securities[sym]["defn"].base_price,
            )
            for sym in self.books
        }
        # One CircuitBreaker watching all symbols.
        self.circuit_breaker = CircuitBreaker(list(self.books.keys()))

        self.session_open: bool = False
        # The tick at which the current session opened. Scenario event ticks
        # (calendar, IPOs) are RELATIVE to this: a persisted season restores
        # tick 6000+, and absolute comparisons made every scheduled event
        # fire instantly at the open.
        self.session_open_tick: int = 0
        # Venue-held stop orders: symbol → order_id → entry. Armed, not in
        # the book; they fire on trade prints or the venue mark crossing
        # stop_price, then re-enter as market/limit orders. Day orders —
        # cleared at session close.
        self.stop_orders: dict[str, dict[str, dict]] = {}
        # Symbols under the short-sale rule (Rule 201): tripped at
        # SSR_TRIGGER_PCT below the session open, sticky until the next open.
        self.ssr_active: set[str] = set()
        # Auction lifecycle: "preopen" while the opening book builds, else
        # None. _session_granted keeps the share grant once-per-session
        # across the two open paths (pre-open grants early).
        self.auction_phase: str | None = None
        self.auction_ticks_left: int = 0
        self._session_granted: bool = False
        self._pending_close_persist: bool = True
        self._last_reject_relay: dict[str, float] = {}
        # Start-of-day snapshot (taken at open, after the grant) and the
        # ledger of shares granted MID-session (late joiners, ticket bots).
        # Together they close the reconciliation identities at EOD.
        self.sod: dict[str, dict] = {}
        self.sod_market_shares: int = 0
        self.midsession_grants: dict[str, int] = {}
        # Money-flow counters for the cash-conservation identity (audit R3):
        # every dollar entering or leaving the participants' pool, by source.
        # Market-on-close orders: held like stops, injected into the
        # closing auction book when the pre-close window opens.
        self.moc_orders: dict[str, dict[str, dict]] = {}
        # Live IPO offerings this session: symbol → IPOOffering.
        self.ipos: dict[str, ipo_mod.IPOOffering] = {}
        self.ipo_issued: dict[str, int] = {}   # shares created by listings
        self.ipo_proceeds: float = 0.0         # cash paid to the issuer
        # Season-persistent primary-market state. `listed_ipos` carries every
        # security this venue ever listed (symbol → name/offer/last price) so
        # a restart re-registers it and positions stay tradeable; it doubles
        # as the durable done-once guard — the in-memory `symbol in books`
        # check dies with the process, and re-running a week must never
        # re-mint a deal on top of live holdings.
        self.listed_ipos: dict[str, dict] = {}
        # Cumulative per-bot primary-market allocations (shares), for the
        # gradebook: who played the IPO weeks and how hard.
        self.ipo_allocations: dict[str, int] = {}
        self.dividends_net: float = 0.0      # signed: shorts PAY dividends
        self.interest_credited: float = 0.0  # idle-cash interest minted
        self.seat_debits: float = 0.0        # hire capital in flight
        # Shop purchases, one record per purchase (tick, week, team, upgrade,
        # cost, per-bot split). Persisted in the season file ("purchases") so
        # the standings can take the debit out of the equity path
        # (SEASON_EXCLUDE_PURCHASES: buying an upgrade is capital
        # allocation, not a trading loss).
        self.purchase_ledger: list[dict] = []
        self.tick: int = 0
        # Recent fills, bounded so a multi-hour session cannot exhaust memory.
        # Cumulative counts live in trade_count / part_stats (never trimmed).
        self.trade_log: deque[Trade] = deque(maxlen=config.TRADE_LOG_MAXLEN)
        self.trade_count: int = 0
        # Cumulative per-participant activity, updated incrementally on every
        # fill so _build_leaderboard() stays O(teams) instead of O(trades).
        self.part_stats: dict[str, dict] = defaultdict(_new_part_stats)
        # M15 binary market-data publisher (exchange/gateway/md_publisher.py).
        # Set by gateway.start_gateway() only when WIRE_GATEWAY is on; None = inert.
        self.md: Any = None
        # ── Reaction-latency measurement (HFT course variant) ──────────
        # Wall-clock (perf_counter) stamp of the most recent BookSnapshot
        # BROADCAST per symbol, and a rolling per-bot buffer of the elapsed
        # microseconds from that market update to the bot's next accepted
        # order on the symbol. Authoritative: the bot cannot fabricate it.
        self._last_snapshot_ts: dict[str, float] = {}
        self._latency_samples: dict[str, deque] = defaultdict(
            lambda: deque(maxlen=config.LATENCY_SAMPLE_MAXLEN))
        # order_id → last (queue_ahead, level_qty) pushed, so QueueUpdate fires
        # only when a bot's standing actually changes (not on every trade).
        self._queue_cache: dict[str, tuple[int, int]] = {}
        # Pending markout evaluations for PASSIVE fills. Each record:
        # {t: fill wall-time, symbol, maker_id, signed_qty (+long/-short),
        #  mid: mark at fill, done: set of horizons already scored}.
        self._pending_markouts: list[dict] = []
        # symbol → last good internal reference (microprice). Held across a
        # one-sided book so the fair value never teleports; see
        # _internal_reference.
        self._internal_ref: dict[str, float] = {}
        # Exchange revenue: taker fees collected minus maker rebates paid out.
        self.exchange_revenue: float = 0.0
        # config.VENUE_REVENUE_TO_OWNER (default off): the owning team's
        # `exchange` node on a STUDENT venue, credited each trade's venue net
        # fee. Deliberately NOT in self.portfolios — the node never connects,
        # so it must never be matched, margined, liquidated, flattened or
        # shown as a trading participant. It only feeds snapshot_equity and
        # the season file. Empty (and absent from disk) when the flag is off.
        self.venue_owner_portfolios: dict[str, Portfolio] = {}
        # Session recorder (JSONL file handle, active between open/close).
        self._recorder: Any = None
        # Recording size guard (config.RECORD_MAX_MB): bytes written to the
        # current file, its path for the one warning we emit, and whether the
        # cap already fired (so the warning is logged once, not per frame).
        self._record_bytes: int = 0
        self._record_path: str | None = None
        self._record_capped: bool = False
        # Week of the graded live block this recording belongs to (None for an
        # open-play, session-tied recording). set_week rolls a fresh file per
        # week so Friday's block is one self-contained tape.
        self._record_week: int | None = None

        # team_ids that authenticated as role="teacher"; allowed to send TeacherCommand.
        self.teacher_clients: set[str] = set()
        # Teacher privilege is keyed on the SOCKET, not the claimed team_id
        # string (audit C7): an observer could otherwise claim the dashboard's
        # id and inherit its powers. teacher_clients stays for broadcast
        # targeting; teacher_ws is the authorization gate.
        self.teacher_ws: set[Any] = set()
        self._observer_seq: int = 0

        # Per-team message quota buckets (order + cancel traffic).
        self.quotas: dict[str, limits.TokenBucket] = {}

        # Strong references to fire-and-forget tasks (delayed sends, halt
        # timers). asyncio keeps only weak references, so without this a
        # pending task can be garbage-collected before it runs.
        self._bg_tasks: set[asyncio.Task] = set()

        # ── Season state ──────────────────────────────────────────────
        # The active week's rule set. With no SCENARIO_PATH / GAME_WEEK this
        # is OPEN_PLAY: every gate permissive, no config override, so local
        # play behaves exactly as it did before the season system existed.
        self.scenario = scenario_mod.active_scenario()
        self.scenario.apply()
        self.lead_lag = leadlag.from_scenario(self.scenario)
        self.ml_alpha = mlalpha.from_scenario(self.scenario)
        # The week's event calendar, plus the ramp scheduler that both
        # calendar events and teacher shocks apply their moves through.
        self.calendar = MarketCalendar(
            self.scenario.events,
            headlines=getattr(self.scenario, "headlines", None))
        # team_id → [(tick, net_worth), ...] — the season scoring input.
        self.equity_history: dict[str, list[tuple[int, float]]] = {}
        self.sessions_played: int = 0
        self._last_season_save: float = 0.0
        self._last_equity_snapshot_tick: int = 0
        # Cached season standings — see _season_block().
        self._season_cache: dict | None = None
        self._season_dirty: bool = True
        # True once this process has reconciled with the on-disk season —
        # either by reading it or by writing it. The READ side is on even in
        # open play (see season_loads), so the first checkpoint of a graded
        # week extends the season instead of replacing it with whatever this
        # process happens to hold.
        self._season_loaded: bool = False
        # The day clock (exchange/day_clock.py, M10 §10.1): the day the
        # current block started on, and the last day handed to
        # SettlementEngine.on_day. Both persisted in season.json.
        self.day_offset: int = 0
        self.day_fired: int = -1
        # Tick at which the venue entered open play (week 0), or None while a
        # scored week is live. Anything snapshotted after it is free play and
        # is dropped when the teacher switches into a scored week.
        self._open_play_since_tick: int | None = None
        self.load_season()
        if self.scenario.week <= 0:
            self._open_play_since_tick = self.tick
        # M9: commodity listings — at boot when COMMODITIES_SECURITIES is set
        # (perpetual months), and for a boot scenario that enables them.
        if config.COMMODITIES_ENABLED:
            for sym in commodities.ensure_registered(self, None):
                self._record_listing(
                    self.specs[sym], self.registry.prices.get(sym, 0.0),
                    self.registry.securities[sym]["defn"].color, "env")
        # M11: the FX market (+ SX5E1, BUND10Y) at boot when FX_SECURITIES is set.
        if config.FX_ENABLED:
            for sym in fx_integration.ensure_registered(self, None):
                self._record_listing(
                    self.specs[sym], self.registry.prices.get(sym, 0.0),
                    self.registry.securities[sym]["defn"].color, "env")
        try:                                            # M16 (no-op when off)
            self.world.configure(self.scenario)
        except world_mod.WorldError as exc:
            logger.error("World preset not installed at boot: %s", exc)
        self._list_scenario_instruments(self.scenario)
        rates.on_scenario(self, self.scenario)          # M10: curve + bonds
        self.regions.configure(self.scenario)           # M14 (no-op when off)
        self.firms.configure(self.scenario)             # M17 (no-op when off)
        self.etfs.configure(self.scenario)              # M22 (no-op when off)
        self.repo.configure(self.scenario)              # M24 (no-op when off)
        self.hybrids.configure(self.scenario)           # M25 (no-op when off)
        self.combos.configure(self.scenario)            # M27 (no-op when off)
        self.world.after_listing()                      # M16 (no-op when off)

    # ------------------------------------------------------------------
    # Connection handler (one coroutine per connected client)
    # ------------------------------------------------------------------

    def _authenticate(self, msg: Handshake) -> bool:
        """Verify a handshake token against the token store.

        Teachers need the teacher token. Brokers/traders need their team's
        token (bot id is mapped to its team via the roster). Observers are
        admitted with any valid token (member market-data access).
        """
        if msg.role == "teacher":
            return auth.verify_teacher(msg.token)
        if msg.role == "observer":
            return auth.verify_any(msg.token)
        team = auth.team_for_bot(msg.team_id, config.ROSTER_PATH)
        if team is None:
            return False        # unregistered bot id
        return auth.verify(team, msg.token)

    async def handle_client(self, websocket: Any) -> None:
        """Manage a single client from handshake through disconnect."""
        team_id: str | None = None
        # The role this socket connected as. Kept in a local so the `finally`
        # can tell a trading seat (whose resting orders must be swept on a
        # disconnect) from an observer or the teacher (who own no orders).
        conn_role: str = ""
        try:
            # ── Handshake (15 s timeout) ──────────────────────────────
            try:
                raw = await asyncio.wait_for(websocket.recv(), timeout=15.0)
            except asyncio.TimeoutError:
                await self._send(websocket, ErrorMsg(
                    code="TIMEOUT",
                    message="No Handshake received within 15 seconds — disconnecting",
                ))
                return

            try:
                msg = parse_message(json.loads(raw))
            except Exception as exc:
                await self._send(websocket, ErrorMsg(code="PARSE_ERROR", message=str(exc)))
                return

            if not isinstance(msg, Handshake):
                await self._send(websocket, ErrorMsg(
                    code="EXPECTED_HANDSHAKE",
                    message="First message must be a Handshake",
                ))
                return

            # ── Authentication (hosted deployments: AUTH_REQUIRED=true) ──
            if config.AUTH_REQUIRED and not self._authenticate(msg):
                await self._send(websocket, ErrorMsg(
                    code="AUTH_FAILED",
                    message=("Invalid or missing token for "
                             f"{msg.team_id!r} — register your team first "
                             "(make register) and set ARENA_TOKEN"),
                ))
                logger.warning("Auth failed: %s (role=%s)", msg.team_id, msg.role)
                return

            conn_role = msg.role

            # Observers are admitted with any valid token (market-data access),
            # so their claimed team_id is untrusted — give them a unique,
            # non-colliding id so one can never occupy a real bot's or the
            # teacher's routing slot (audit C7: account takeover / escalation).
            if msg.role == "observer":
                self._observer_seq += 1
                team_id = f"observer:{self._observer_seq}"
            else:
                team_id = msg.team_id
            reconnect = team_id in self.clients and self.clients[team_id] is not websocket
            self.clients[team_id] = websocket
            transport = _transport_of(websocket)
            if transport != "ws" or self._order_entry_only:
                # M15: a FIX session gets no broadcasts; a WS socket that
                # takes the id back gets them again.
                if getattr(websocket, "order_entry_only", False):
                    self._order_entry_only.add(team_id)
                else:
                    self._order_entry_only.discard(team_id)
            if msg.role != "observer":
                # PARTICIPANT records make "was this team connected for the
                # block?" answerable from the tape alone. Observers are noise
                # (namespaced ids, no seat) and are left out. The transport
                # key appears only for a non-WS connection (M15 §15.6), so
                # WS tapes are unchanged.
                self._record_aux(type="participant", team_id=team_id,
                                 event="connected", role=msg.role,
                                 reconnect=reconnect,
                                 **({"transport": transport}
                                    if transport != "ws" else {}))
            if reconnect:
                logger.info("Reconnect: %s", team_id)
                # A reconnect must start clean. The dead socket's `finally`
                # may not have run yet (TCP can take tens of seconds to
                # notice), so sweep here too — the orders resting under this
                # id predate this socket and nobody is minding them.
                if self._sweeps_orders(conn_role, team_id):
                    await self._cancel_resting_orders(team_id, reason="reconnect")
            self.ws_to_team[websocket] = team_id
            self.protocol[team_id] = msg.protocol

            new_portfolio = False
            if msg.role == "teacher":
                self.teacher_clients.add(team_id)
                self.teacher_ws.add(websocket)
                logger.info("Teacher connected: %s", team_id)
                # Tell the teacher tooling (season clock) where the venue
                # stands, open or closed: a closed venue otherwise volunteers
                # no week at all, and a clock that cannot see the week would
                # re-send set_week and restart the event clock.
                await self._send(websocket, SessionEvent(
                    event="SESSION_STATE",
                    message=f"week {self.scenario.week}, session "
                            f"{'open' if self.session_open else 'closed'}",
                    data={"week": self.scenario.week,
                          "session_open": bool(self.session_open),
                          "preopen": self.auction_phase == "preopen",
                          "tick": self.tick},
                ))
            elif msg.role == "observer":
                # Market-data only: no portfolio, no grant, no scoring row, and
                # a namespaced id (above) so it can never take over a real seat.
                logger.info("Observer connected: %s", team_id)
            else:
                # Role comes from the ROSTER, not the handshake (audit H7): a
                # trader cannot claim "broker" for margin, or pick the emptier
                # ranking league. The exchange seat runs its own venue process,
                # not a trading portfolio, so refuse it here.
                roster_role = config.role_for_bot(team_id)
                if roster_role == "exchange":
                    await self._send(websocket, ErrorMsg(
                        code="FORBIDDEN",
                        message=(f"{team_id} is an exchange seat, not a trading "
                                 "account — run it with `make exchange`")))
                    return
                role = roster_role or msg.role
                if roster_role and roster_role != msg.role:
                    logger.warning("Role override for %s: claimed %s, roster %s",
                                   team_id, msg.role, roster_role)
                if team_id not in self.portfolios:
                    new_portfolio = True
                    self.portfolios[team_id] = Portfolio(
                        team_id=team_id, role=role, level=msg.level,
                        cash=config.funded_cash_for(team_id),
                    )
                    logger.info(
                        "Joined: %-20s  role=%-8s  level=%d",
                        team_id, role, msg.level,
                    )

            # M15: a FIX session sends its Logon reply here, once the seat is
            # admitted (auth, roster role and portfolio all settled).
            admitted = getattr(websocket, "admitted", None)
            if admitted is not None:
                p = self.portfolios.get(team_id)
                admitted(team_id, p.role if p is not None else msg.role)

            # Protocol 2: the instrument definitions first, so the client
            # knows each symbol's multiplier, tick and expiry before its book.
            # Protocol-1 clients never receive SecurityDef (unchanged).
            if msg.protocol >= 2:
                for symbol in self.books:
                    defn = self._security_def(symbol)
                    if defn is not None:
                        await self._send(websocket, defn)

            # Send current book state so client can build a local picture.
            for symbol, book in list(self.books.items()):
                await self._send(websocket, self._make_snapshot(symbol, book))
            if msg.protocol >= 4 and self.combos.active:   # M27: combo terms + books
                await self.combos.on_connect(websocket)

            # Send current leaderboard so dashboards see connected teams immediately.
            await self._send(websocket, self._build_leaderboard())

            # The venue's fee schedule, at connect. It used to go out only on
            # the teacher's `fee_schedule` command, so a bot that joined a
            # running venue could not learn what it charges until a fill had
            # already cost it money — and a cross-venue arbitrageur priced
            # both legs off the ARB_TAKER_BPS assumption until then. A price
            # list is public information; every role gets it.
            await self._send(websocket,
                             self._fee_schedule_event(config.refresh_venue_fees()))

            # Late joiners: bots gate all trading on the SESSION_OPEN event,
            # which is only broadcast at the moment the teacher opens. A bot
            # that connects (or crash-reconnects) afterwards would otherwise
            # sit dormant for the whole session.
            if self.auction_phase == "preopen":
                await self._send(websocket, SessionEvent(
                    event="SESSION_PREOPEN",
                    message="Pre-open in progress — limit orders only.",
                    data={"symbols": list(self.books.keys()),
                          "ticks": self.auction_ticks_left,
                          "late_join": True},
                ))
            if self.session_open:
                if new_portfolio and msg.role != "observer":
                    # First appearance mid-session: give the same starting
                    # grant everyone else got at the open. Reconnects reuse
                    # the existing portfolio, so this can never double-grant.
                    n = config.starting_shares_for_bot(team_id)   # per-team divided (H1)
                    portfolio = self.portfolios[team_id]
                    if n > 0:
                        for sym in self.books:
                            if not self.specs[sym].grants_starting_inventory:
                                continue
                            portfolio.positions[sym] = (
                                portfolio.positions.get(sym, 0) + n)
                            if sym not in portfolio.avg_cost:
                                portfolio.avg_cost[sym] = self.ref_prices.get(sym, 0.0)
                            self.midsession_grants[sym] = (
                                self.midsession_grants.get(sym, 0) + n)
                        await self._send(
                            websocket, portfolio.to_message(self.ref_prices, self.specs))
                await self._send(websocket, SessionEvent(
                    event="SESSION_OPEN",
                    message="Session already open — you joined mid-session.",
                    data={"symbols": list(self.books.keys()),
                          "tick": self.tick,
                          "starting_shares": config.STARTING_SHARES_PER_SYMBOL,
                          "week": self.scenario.week,
                          "scenario": self.scenario.to_dict(),
                          "late_join": True},
                ))
                # Replay live primary-market state: on_ipo fires off the
                # IPO_OPEN broadcast, so without this a bot that connects
                # (or crash-reconnects) during the window is silently
                # excluded from the deal.
                for deal in list(self.ipos.values()):
                    if deal.state == "announced":
                        await self._send(websocket, SessionEvent(
                            event="IPO_ANNOUNCE",
                            message=(f"IPO: {deal.name} ({deal.symbol}) — "
                                     f"book opens t{deal.open_tick}, "
                                     f"lists t{deal.list_tick}"),
                            data=dict(deal.to_public(), late_join=True),
                        ))
                    elif deal.state == "open":
                        await self._send(websocket, SessionEvent(
                            event="IPO_OPEN",
                            message=(f"{deal.symbol} book is OPEN — "
                                     f"subscribe before t{deal.close_tick}"),
                            data=dict(deal.to_public(), late_join=True),
                        ))

            # ── Message loop ─────────────────────────────────────────
            async for raw_msg in websocket:
                try:
                    # M15 §15.1: a gateway connection hands over the model it
                    # built; a WebSocket always yields text.
                    incoming = (raw_msg if isinstance(raw_msg, BaseModel)
                                else parse_message(json.loads(raw_msg)))
                except (json.JSONDecodeError, KeyError, ValidationError) as exc:
                    await self._send(websocket, ErrorMsg(
                        code="PARSE_ERROR", message=str(exc)
                    ))
                    continue

                if isinstance(incoming, PlaceOrder):
                    await self._handle_place_order(websocket, incoming, team_id)
                elif isinstance(incoming, CancelOrder):
                    await self._handle_cancel_order(websocket, incoming, team_id)
                elif isinstance(incoming, TeacherCommand):
                    await self._handle_teacher_command(websocket, incoming, team_id)
                elif isinstance(incoming, UpgradeRequest):
                    await self._handle_upgrade_request(websocket, incoming, team_id)
                elif isinstance(incoming, SeatRequest):
                    await self._handle_seat_request(websocket, incoming, team_id)
                elif isinstance(incoming, ManualOrder):
                    await self._handle_manual_order(websocket, incoming, team_id)
                elif isinstance(incoming, IPOSubscribe):
                    await self._handle_ipo_subscribe(websocket, incoming, team_id)
                elif isinstance(incoming, FirmInstruction):        # M17
                    await self.firms.handle_instruction(websocket, incoming, team_id)
                elif isinstance(incoming, Incorporate):            # M17
                    await self._handle_incorporate(websocket, incoming, team_id)
                elif isinstance(incoming, PrimaryOrder):           # M22 §22.3
                    await self.primary.handle(websocket, incoming, team_id)
                elif isinstance(incoming, ExerciseRequest):        # M25 §25.4 / M27 §27.5
                    await self._handle_exercise_request(websocket, incoming, team_id)
                else:
                    await self._send(websocket, ErrorMsg(
                        code="UNEXPECTED_MESSAGE",
                        message=f"Unexpected message type: {type(incoming).__name__}",
                    ))

        except websockets.exceptions.ConnectionClosed:
            pass  # expected on normal disconnects
        except Exception:
            logger.exception("Unhandled error for client %s", team_id or "unknown")
        finally:
            # Remove only what THIS socket owns (audit C7): popping by name let
            # any client evict the real dashboard by connecting+disconnecting
            # under its id.
            was_teacher = websocket in self.teacher_ws
            self.teacher_ws.discard(websocket)
            owned_slot = bool(team_id) and self.clients.get(team_id) is websocket
            if owned_slot:
                self.clients.pop(team_id, None)
                self.teacher_clients.discard(team_id)
                self._order_entry_only.discard(team_id)
            self.ws_to_team.pop(websocket, None)
            # Pull this seat's quotes out of every book (config.CANCEL_ON_DISCONNECT).
            # Only when THIS socket still held the routing slot: a superseded
            # duplicate socket closing must never wipe the live connection's
            # orders (the reconnect path above already swept those).
            if owned_slot and not was_teacher \
                    and self._sweeps_orders(conn_role, team_id):
                try:
                    await self._cancel_resting_orders(team_id, reason="disconnect")
                except websockets.exceptions.ConnectionClosed:
                    pass    # another client died mid-broadcast; nothing to do
                except Exception:
                    logger.exception("Cancel-on-disconnect failed for %s", team_id)
            if team_id:
                logger.info("Disconnected: %s", team_id)
                if owned_slot and not team_id.startswith("observer:"):
                    transport = _transport_of(websocket)
                    self._record_aux(type="participant", team_id=team_id,
                                     event="disconnected", role=conn_role,
                                     **({"transport": transport}
                                        if transport != "ws" else {}))

    async def _handle_exercise_request(self, ws: Any, msg: ExerciseRequest,
                                       team_id: str) -> None:
        """ExerciseRequest routing: an option goes to early exercise (M27
        §27.5 — EXERCISE_DISABLED unless the week enables it), anything else
        to the M25 convertible path."""
        if msg.symbol in self.books and self.specs[msg.symbol].asset_class == "option":
            await self.early_exercise.handle(ws, msg, team_id)
            return
        await self.hybrids.handle_exercise(ws, msg, team_id)

    # ------------------------------------------------------------------
    # Order handling
    # ------------------------------------------------------------------

    async def _handle_place_order(
        self, ws: Any, msg: PlaceOrder, team_id: str
    ) -> None:
        """Validate and route a PlaceOrder to the matching engine.

        Binds the request context (_REQ) around the real handler so the
        replies it sends carry the order's cl_ord_id (M15 §15.2).
        """
        token = _REQ.set((ws, msg.cl_ord_id))
        try:
            await self._place_order(ws, msg, team_id)
        finally:
            _REQ.reset(token)

    async def _release_queued_order(self, queued: Any) -> None:
        """M16 §16.5: a queued conversion re-enters the FULL order path at
        its window (re-checked — the balance may have changed). Its quota
        was charged on entry, not again here; a failed re-check is rejected
        to the owner with its code and cl_ord_id."""
        ws = self.clients.get(queued.team_id)
        self.world.releasing = True
        try:
            await self._handle_place_order(ws, queued.msg, queued.team_id)
        finally:
            self.world.releasing = False

    async def _place_order(
        self, ws: Any, msg: PlaceOrder, team_id: str
    ) -> None:
        """The order path proper (see _handle_place_order)."""

        # M27 §27.4: a combo symbol takes the multi-leg path (no combo spec
        # exists unless the week has combos_enabled).
        if self.combos.specs and msg.symbol in self.combos.specs:
            await self.combos.handle_place(ws, msg, team_id)
            return

        # ── Guard rails ──────────────────────────────────────────────
        if not self.session_open:
            if self.auction_phase in ("preopen", "preclose"):
                # Auction windows build a book: resting orders only.
                if msg.order_type not in ("limit", "post_only"):
                    await self._reject(ws, team_id, ErrorMsg(
                        code="AUCTION_ONLY_LIMIT",
                        message=("Pre-open: only limit orders may be entered "
                                 "into the opening auction"),
                    ))
                    return
            else:
                await self._reject(ws, team_id, ErrorMsg(
                    code="SESSION_CLOSED",
                    message="Session not open — wait for SESSION_OPEN event",
                ))
                return
        elif (self.auction_phase == "preclose"
                and msg.order_type not in ("limit", "post_only")):
            # The session is still open during the pre-close, but matching
            # is frozen: marketable orders would rest at a nonsense price.
            await self._reject(ws, team_id, ErrorMsg(
                code="AUCTION_ONLY_LIMIT",
                message=("Closing auction: only limit orders may be entered "
                         "into the closing cross"),
            ))
            return

        if msg.team_id != team_id:
            await self._reject(ws, team_id, ErrorMsg(
                code="TEAM_MISMATCH",
                message="team_id in message does not match your authenticated identity",
            ))
            return

        if msg.symbol not in self.books:
            if self.firms.active:
                # M20: a private company is priced but has no book — say so.
                pspec = self.registry.spec_for(msg.symbol)
                if pspec is not None and pspec.asset_class == "private":
                    _ok, code = instruments.tradeable_now(pspec, self.scenario)
                    await self._reject(ws, team_id, ErrorMsg(
                        code=code,
                        message=(f"{msg.symbol} is a private company — it has no "
                                 f"order book and changes hands only by deal, "
                                 f"exit or seizure"),
                    ))
                    return
            await self._reject(ws, team_id, ErrorMsg(
                code="UNKNOWN_SYMBOL",
                message=f"{msg.symbol!r} is not listed on this exchange",
            ))
            return

        if self.circuit_breaker.is_halted(msg.symbol):
            remaining = self.circuit_breaker.get_resume_time(msg.symbol)
            await self._reject(ws, team_id, ErrorMsg(
                code="SYMBOL_HALTED",
                message=(
                    f"{msg.symbol} trading is halted. "
                    f"Resume in {remaining:.0f}s"
                ),
            ))
            return

        if not (1 <= msg.quantity <= config.MAX_ORDER_SIZE):
            await self._reject(ws, team_id, ErrorMsg(
                code="INVALID_QUANTITY",
                message=f"Quantity must be 1 – {config.MAX_ORDER_SIZE}",
            ))
            return

        portfolio = self.portfolios.get(team_id)
        if portfolio is None:
            await self._reject(ws, team_id, ErrorMsg(code="NO_PORTFOLIO", message="Portfolio not found"))
            return

        if portfolio.role == "observer":
            await self._reject(ws, team_id, ErrorMsg(
                code="FORBIDDEN", message="Observers cannot place orders",
            ))
            return

        # ── Week gates (season scenario) ──────────────────────────────
        # Each week unlocks mechanics. Outside a season these are all
        # permissive, so nothing changes for local play. Each asset class
        # has its own gate flag (exchange/instruments.py:CLASS_GATES).
        spec = self.specs[msg.symbol]
        ok, code = instruments.tradeable_now(spec, self.scenario)
        if not ok:
            if spec.asset_class == "future" and code == "FUTURES_LOCKED":
                # The index future's wording predates the class gates and
                # is what week 1-8 bots see; keep it byte-identical.
                text = (f"{msg.symbol} is not tradeable yet — the index "
                        f"future lists in week 9 (currently week "
                        f"{self.scenario.week})")
            else:
                text = (f"{msg.symbol} is not tradeable this week "
                        f"({spec.asset_class}; week {self.scenario.week})")
            await self._reject(ws, team_id, ErrorMsg(code=code, message=text))
            return

        if msg.order_type == "post_only" and not self.scenario.flag(
                "post_only_allowed"):
            await self._reject(ws, team_id, ErrorMsg(
                code="ORDER_TYPE_LOCKED",
                message=(f"Post-only orders unlock in a later week "
                         f"(week {self.scenario.week}: "
                         f"{self.scenario.label}) — use a limit order"),
            ))
            return

        # ── Regional sessions (M14 §14.1) ─────────────────────────────
        # A closed region rejects MARKET_CLOSED with its next open tick; a
        # region in its pre-open / pre-close takes limit orders into its
        # auction. (M15's per-region transport gate goes right after this.)
        # M16 §16.7: a Connect name (the SHANGHAI shadow market) answers
        # CONNECT_CLOSED / CONNECT_QUOTA instead of the region's own gate.
        if self.world.active and self.world.connect and spec.params.get("connect"):
            connect_err = self.world.connect_gate(spec, msg)
            if connect_err is not None:
                await self._reject(ws, team_id, connect_err)
                return
        if self.regions.active:
            region_err = self.regions.gate(spec, msg.symbol, msg.order_type)
            if region_err is not None:
                await self._reject(ws, team_id, region_err)
                return

        # ── Per-region transport (M15 §15.11) ─────────────────────────
        # A wire week may limit which transports enter orders per region
        # (e.g. a FIX-only Tokyo). Inert unless wire_protocols_enabled.
        if self.scenario.flag("wire_protocols_enabled"):
            region = self.regions.region_of(msg.symbol)
            allowed = self.scenario.order_entry_transports(region)
            if allowed is not None and _transport_of(ws) not in allowed:
                await self._reject(ws, team_id, ErrorMsg(
                    code="TRANSPORT_NOT_ALLOWED",
                    message=(f"{msg.symbol} trades in {region}, which takes "
                             f"orders over {', '.join(sorted(allowed))} only "
                             f"this week (you sent {_transport_of(ws)})"),
                ))
                return

        # ── Message quota ─────────────────────────────────────────────
        # Real venues meter order traffic. Over quota the order is refused,
        # which is what makes quote lifetime a decision rather than a freebie.
        # (M16: a queued conversion released by the engine was charged when
        # it was entered, never again — §16.16.)
        if not (self.world.releasing or self._take_quota(team_id)):
            await self._reject(ws, team_id, ErrorMsg(
                code="RATE_LIMITED",
                message=(
                    f"Message quota exceeded — you may send "
                    f"{self.quota_for(team_id):.0f} order/cancel messages per "
                    f"tick. Slow your requoting or buy a quota increase."
                ),
            ))
            return

        # ── World presets (M16 §16.5, §16.7) ──────────────────────────
        # Connect (both markets open, the northbound quota) and EM
        # convertibility (settled cash only, the window, the queue). The one
        # path every transport and venue goes through. Inert unless a world
        # week is on.
        if self.world.active:
            world_err = self.world.gate(team_id, spec, msg, portfolio)
            if world_err == "queue":
                oid = self.world.conv.enqueue(team_id, msg)
                await self._send(ws, OrderAck(
                    order_id=oid, team_id=team_id, symbol=msg.symbol,
                    side=msg.side, price=float(msg.price),
                    quantity=msg.quantity,
                ))
                return
            if world_err is not None:
                await self._reject(ws, team_id, world_err)
                return

        # ── Pre-trade risk checks ─────────────────────────────────────
        if portfolio.liquidated:
            await self._reject(ws, team_id, ErrorMsg(
                code="LIQUIDATED",
                message="Your account was liquidated — no further trading this session",
            ))
            return

        cur = portfolio.positions.get(msg.symbol, 0)
        worst_pos = cur + msg.quantity if msg.side == "buy" else cur - msg.quantity

        # Short-selling gate: until the week that unlocks it, a sell may only
        # reduce an existing long.
        if (msg.side == "sell" and worst_pos < 0
                and not self.scenario.flag("shorts_allowed")):
            await self._reject(ws, team_id, ErrorMsg(
                code="SHORTS_LOCKED",
                message=(
                    f"Short selling is not unlocked yet (week "
                    f"{self.scenario.week}: {self.scenario.label}). You hold "
                    f"{cur} {msg.symbol} — sell at most that many."
                ),
            ))
            return

        if config.LEVERAGE_ENABLED:
            # ── Earned-leverage regime ────────────────────────────────────
            # An EQUITY-based cap replaces the flat share limit AND the
            # cash-only buying-power test: the team may run gross notional up
            # to leverage_for(level) × equity. Worst case counts every
            # same-side resting order filling on top of this one (the audit-H2
            # "counting resting orders" exposure logic, reused).
            max_lev = config.leverage_for(portfolio.level)
            equity = portfolio.equity(self.ref_prices, specs=self.specs)
            ref_px = self.ref_prices.get(msg.symbol, msg.price) or msg.price
            tkey = config.team_of(team_id) or team_id
            key_fn = lambda t: config.team_of(t) or t
            team_pos = sum(
                p.positions.get(msg.symbol, 0)
                for tid, p in self.portfolios.items()
                if (config.team_of(tid) or tid) == tkey)
            book = self.books.get(msg.symbol)
            open_buys = book.open_quantity(tkey, "buy", key_fn) if book else 0
            open_sells = book.open_quantity(tkey, "sell", key_fn) if book else 0
            worst_sym = (team_pos + open_buys + msg.quantity if msg.side == "buy"
                         else team_pos - open_sells - msg.quantity)
            # Post-trade gross notional: the current book with THIS symbol
            # taken to its worst-case size (futures excluded, see
            # Portfolio.gross_exposure).
            if not instruments.counts_in_gross_exposure(spec):
                worst_gross = portfolio.gross_exposure(self.ref_prices, specs=self.specs)
            else:
                worst_gross = (portfolio.gross_exposure(self.ref_prices, specs=self.specs)
                               - abs(portfolio.positions.get(msg.symbol, 0)) * ref_px
                               + abs(worst_sym) * ref_px)
            cap = max_lev * max(equity, 0.0)
            if worst_gross > cap:
                await self._reject(ws, team_id, ErrorMsg(
                    code="LEVERAGE_LIMIT",
                    message=(
                        f"Order would take gross exposure to ${worst_gross:,.2f}, "
                        f"over your {max_lev:g}x leverage limit on ${equity:,.2f} "
                        f"equity (max ${cap:,.2f})"
                    ),
                ))
                return
        else:
            # Per-symbol position limit — enforced at TEAM scope and counting
            # RESTING orders (audit H2). Otherwise a team split the same risk
            # across N seats (N× the cap) and one bot rested N sub-limit orders
            # that all filled through the cap. Worst case: every same-side resting
            # order for the team fills, plus this order.
            limit = self.position_limit_for(team_id, spec)
            if limit > 0:
                tkey = config.team_of(team_id) or team_id
                key_fn = lambda t: config.team_of(t) or t
                team_pos = sum(
                    p.positions.get(msg.symbol, 0)
                    for tid, p in self.portfolios.items()
                    if (config.team_of(tid) or tid) == tkey)
                book = self.books.get(msg.symbol)
                open_buys = book.open_quantity(tkey, "buy", key_fn) if book else 0
                open_sells = book.open_quantity(tkey, "sell", key_fn) if book else 0
                worst_team = (team_pos + open_buys + msg.quantity if msg.side == "buy"
                              else team_pos - open_sells - msg.quantity)
                if (self.options.over_limit and abs(team_pos) <= limit):
                    self.options.clear_over_limit(team_id, msg.symbol)   # M12
                if abs(worst_team) > limit and not (
                        self.options.over_limit and self.options.may_reduce(
                            team_id, msg.symbol, team_pos, worst_team)) and not (
                        self.firms.active and self.firms.may_reduce(
                            msg.symbol, team_pos, worst_team)) and not (
                        self.etfs.active and self.etfs.house_exempt(
                            team_id, msg.symbol)) and not (
                        self.repo.active and self.repo.house_exempt(
                            team_id, msg.symbol)) and not (     # M24 house CB / MMF
                        self.hybrids.active and self.hybrids.house_exempt(
                            team_id, msg.symbol)):              # M25 house hybrid desks
                    await self._reject(ws, team_id, ErrorMsg(
                        code="POSITION_LIMIT",
                        message=(
                            f"Order would take your team's {msg.symbol} exposure to "
                            f"{worst_team:+d} counting resting orders (limit ±{limit})"
                        ),
                    ))
                    return

            if spec.is_margin_settled:
                # Futures post margin, not notional (exchange/margin.py). Under
                # the flat model the requirement is symmetric: a short contract
                # ties up exactly as much as a long.
                mark_px = self.ref_prices.get(msg.symbol, msg.price) or msg.price
                needed = margin.additional_requirement(spec, cur, worst_pos,
                                                       mark_px)
                if needed > 0:
                    free_cash = portfolio.free_cash(self.specs, self.ref_prices)
                    if free_cash < needed:
                        model = margin.model_for(spec)
                        if isinstance(model, margin.FlatPerContract):
                            basis = (f"${model.per_contract(spec):,.2f} per "
                                     f"contract")
                        else:
                            basis = f"{spec.margin_model} margin"
                        await self._reject(ws, team_id, ErrorMsg(
                            code="INSUFFICIENT_MARGIN",
                            message=(
                                f"{msg.symbol} needs ${needed:,.2f} additional "
                                f"margin ({basis}); you have "
                                f"${free_cash:,.2f} free"
                            ),
                        ))
                        return
            elif msg.side == "buy" and spec.asset_class not in ("fx", "repo"):
                # (M24: a repo buy BORROWS cash — its collateral is checked
                # by RepoEngine.pretrade_check, not buying power.)
                # (M11: an FX pair is an exchange of currencies settling T+2,
                # limited by position_limits["fx"] and gross_ccy, not cash.)
                # MOC ignores its price field and fills at the closing cross, so
                # fund it at the mark like a market order — otherwise price=0
                # defeats the buying-power check entirely (audit C6).
                ref = (
                    msg.price if msg.order_type not in ("market", "moc")
                    else self.ref_prices.get(msg.symbol, msg.price)
                )
                worst_fee = (config.config_for_team(team_id, "taker_fee")
                             if config.MAKER_TAKER_ENABLED
                             else config.FEE_RATE / 2)
                est_cost = ref * msg.quantity * (1.0 + worst_fee)
                if (spec.multiplier != 1.0 or spec.asset_class == "bond"
                        or spec.currency != _VENUE_CCY):
                    # Contract terms (M10 bonds: per-100 quote × 10, plus
                    # the accrued the buyer pays): fund the real cash —
                    # converted to USD for a foreign instrument (M11).
                    est_cost = (instruments.fill_cash(spec, ref, msg.quantity)
                                * (1.0 + worst_fee))
                    if spec.currency != _VENUE_CCY:
                        est_cost *= fx_ledger.rate_to_base(spec.currency)

                # Buying power: brokers may finance inventory on margin.
                buying_power = portfolio.cash
                if config.MARGIN_ENABLED and portfolio.role == "broker":
                    inv_mv = sum(
                        q * self.ref_prices.get(s, 0.0)
                        for s, q in portfolio.positions.items()
                        if q > 0 and instruments.is_inventory(self.specs[s])
                    )
                    buying_power += (
                        config.config_for_team(team_id, "margin_haircut") * inv_mv
                    )
                if self.firms.active:
                    # M18 §18.5: a hedge-fund seat buys on the fund's prime-
                    # broker line, shared across the fund's seats.
                    pb_power = self.firms.buying_power(team_id)
                    if pb_power is not None:
                        buying_power = pb_power

                if buying_power < est_cost:
                    await self._reject(ws, team_id, ErrorMsg(
                        code="INSUFFICIENT_CASH",
                        message=(
                            f"Estimated cost ${est_cost:,.2f}, "
                            f"buying power ${buying_power:,.2f}"
                        ),
                    ))
                    return
        # Rates risk (M10 §10.8): the team's worst-case DV01, counting
        # resting orders, against the week's position_limits["dv01"].
        dv01_error = rates.dv01_limit_error(self, team_id, msg, spec)
        if dv01_error:
            await self._reject(ws, team_id, ErrorMsg(
                code="DV01_LIMIT", message=dv01_error))
            return
        # M21: a halted (defaulted) CDS, the team CS01 limit, cds_lite margin.
        if spec.asset_class in instruments.CDS_CLASSES or (
                spec.asset_class == "bond" and self.credit_derivs.active):
            err = self.credit_derivs.pretrade_check(team_id, portfolio, spec, msg)
            if err is not None:
                await self._reject(ws, team_id, err)
                return
        # M24: repo collateral (REPO_NO_COLLATERAL), REPO_LIMIT, lend cash.
        if spec.asset_class == "repo" and self.repo.active:
            err = self.repo.pretrade_check(team_id, portfolio, spec, msg)
            if err is not None:
                await self._reject(ws, team_id, err)
                return
        # M11: per-currency gross cap (position_limits["gross_ccy"]).
        fx_err = self.fx_engine.check_gross_ccy(team_id, portfolio, spec, msg)
        if fx_err is not None:
            await self._reject(ws, team_id, fx_err)
            return
        # M12: span_lite margin + vega limit on an option order (§12.4).
        # Swaps are covered by the DV01_LIMIT check above.
        if spec.margin_model == "span_lite":
            err = self.options.pretrade_check(team_id, portfolio, spec, msg)
            if err is not None:
                await self._reject(ws, team_id, err)
                return
        # M23: vix_scan margin + vega limit on a VX / variance-swap order.
        if spec.margin_model == "vix_scan" and self.vol_products.active:
            err = self.vol_products.pretrade_check(team_id, portfolio, spec, msg)
            if err is not None:
                await self._reject(ws, team_id, err)
                return
        # M17 §17.5: the firm's AGGREGATE limits across all its seats
        # (gross / DV01 / vega). Inert unless a firm week is on.
        if self.firms.active:
            err = self.firms.check_order(
                team_id, spec,
                self.firms.worst_delta(spec, msg.symbol, cur, worst_pos))
            if err is None and self.firms.extensions:       # M19 PB / capital
                err = self.firms.check_order_pb(team_id, spec, msg, cur, worst_pos)
            if err is not None:
                await self._reject(ws, team_id, err)
                return
            # M20: lockups, no self-tender, no short LP units (inert otherwise).
            err = self.firms.check_order_ext(team_id, spec, msg.symbol,
                                             msg.side, cur, worst_pos)
            if err is not None:
                await self._reject(ws, team_id, err)
                return
        # M22 §22.5: a sell may not dip into encumbered units (a basket in a
        # pending creation, ETF shares in a pending redemption; M24 repo
        # collateral). An empty ledger — every week without them — skips it.
        if msg.side == "sell" and self.encumbrances:
            enc_err = self.encumbrances.sell_error(team_id, msg.symbol, worst_pos,
                                                   self.tick)
            if enc_err is not None:
                await self._reject(ws, team_id, ErrorMsg(code=enc_err[0],
                                                         message=enc_err[1]))
                return
        # Sell orders may create short positions (market makers must be able
        # to post ask quotes before receiving fills). Shorts pay a per-tick
        # borrow fee and count against the position limit above — plus two
        # real-market brakes: the short-sale rule and borrow availability.
        if (msg.side == "sell" and instruments.is_inventory(spec)):
            pos = portfolio.positions.get(msg.symbol, 0)
            new_short = max(0, msg.quantity - max(pos, 0))
            if new_short > 0:
                # SSR (Rule 201): once a symbol is down SSR_TRIGGER_PCT from
                # the open, shorts may only ADD liquidity above the bid —
                # no hitting bids on the way down.
                if msg.symbol in self.ssr_active:
                    best_bid = self.books[msg.symbol].best_bid()
                    passive = (msg.order_type in ("limit", "post_only")
                               and (best_bid is None or msg.price > best_bid))
                    if not passive:
                        await self._reject(ws, team_id, ErrorMsg(
                            code="SSR_RESTRICTED",
                            message=(f"{msg.symbol} is under the short-sale "
                                     f"rule (down {config.SSR_TRIGGER_PCT:.0%}"
                                     f" from open) — shorts must be limit "
                                     f"orders priced above the best bid"),
                        ))
                        return
                # Borrow locate: total short interest per symbol is capped.
                # A locate_desk upgrade adds private borrow beyond the pool.
                cap = config.SHORT_LOCATE_CAP
                if cap > 0 and self.etfs.active and self.etfs.house_exempt(
                        team_id, msg.symbol):
                    cap = 0                          # M22: the ETF desk's furniture
                if cap > 0 and self.hybrids.active and self.hybrids.house_exempt(
                        team_id, msg.symbol):
                    cap = 0                          # M25: the hybrid desks' furniture
                if cap > 0:
                    cap += config.config_for_team(team_id, "locate_extra")
                    outstanding = sum(
                        max(0, -p.positions.get(msg.symbol, 0))
                        for p in self.portfolios.values())
                    if self.hybrids.active:
                        # M25: the house convert desks borrow outside the pool.
                        outstanding -= sum(
                            max(0, -p.positions.get(msg.symbol, 0))
                            for p in self.portfolios.values()
                            if self.hybrids.house_exempt(p.team_id, msg.symbol))
                    if outstanding + new_short > cap:
                        await self._reject(ws, team_id, ErrorMsg(
                            code="BORROW_UNAVAILABLE",
                            message=(f"No borrow: {outstanding} of {cap} "
                                     f"{msg.symbol} shares already short "
                                     f"across the market"),
                        ))
                        return

        # ── LULD price band (erroneous-order collar) ──────────────────
        # A limit price too far from the venue mark is rejected at entry:
        # the halt layers react AFTER a bad print; the band prevents it.
        # Market orders carry no price, and a stop's limit is checked when
        # it fires (it re-enters here as a plain limit).
        band = (self.world.luld_for(msg.symbol) if self.world.active  # M16
                else config.LULD_BAND_PCT)
        if (band > 0
                and msg.order_type in ("limit", "ioc", "post_only")):
            ref = self.ref_prices.get(msg.symbol)
            if self.world.active:                 # M16: SHANGHAI daily limit
                ref = self.world.band_reference(msg.symbol, ref)
            if ref and ref > 0:
                lo = ref * (1 - band)
                hi = ref * (1 + band)
                if spec.asset_class == "option":       # M12: absolute floor
                    lo, hi = self.options.price_band(msg.symbol, ref, lo, hi)
                elif spec.asset_class == "lp_stake":   # M20: secondaries trade at deep discounts
                    from plugins.instruments.private import LP_STAKE_BAND_FLOOR
                    lo = min(lo, ref * LP_STAKE_BAND_FLOOR)
                if not (lo <= msg.price <= hi):
                    await self._reject(ws, team_id, ErrorMsg(
                        code="PRICE_BAND",
                        message=(f"{msg.symbol} {msg.side} at {msg.price} is "
                                 f"outside the LULD band "
                                 f"[{lo:.2f}, {hi:.2f}] around the mark "
                                 f"{ref:.2f} — rejected"),
                    ))
                    return

        # ── Market-on-close: held for the closing auction ─────────────
        if msg.order_type == "moc":
            if not config.CLOSING_AUCTION:
                await self._reject(ws, team_id, ErrorMsg(
                    code="MOC_UNAVAILABLE",
                    message=("This venue runs no closing auction — "
                             "market-on-close orders cannot execute"),
                ))
                return
            oid = f"moc-{uuid.uuid4()}"
            self.moc_orders.setdefault(msg.symbol, {})[oid] = {
                "order_id": oid, "team_id": team_id, "symbol": msg.symbol,
                "side": msg.side, "quantity": int(msg.quantity),
            }
            await self._send(ws, OrderAck(
                order_id=oid, team_id=team_id, symbol=msg.symbol,
                side=msg.side, price=0.0, quantity=msg.quantity,
            ))
            return

        # ── Stop orders: armed at the venue, not matched now ──────────
        if msg.order_type in ("stop", "stop_limit"):
            if not msg.stop_price or msg.stop_price <= 0:
                await self._reject(ws, team_id, ErrorMsg(
                    code="STOP_PRICE_REQUIRED",
                    message="stop/stop_limit orders need stop_price > 0",
                ))
                return
            oid = f"stop-{uuid.uuid4()}"
            self.stop_orders.setdefault(msg.symbol, {})[oid] = {
                "order_id": oid, "team_id": team_id, "symbol": msg.symbol,
                "side": msg.side, "stop_price": float(msg.stop_price),
                "price": float(msg.price), "quantity": int(msg.quantity),
                "order_type": msg.order_type,
            }
            if msg.cl_ord_id:
                # M15: the child order acks under the parent's ClOrdID.
                self.stop_orders[msg.symbol][oid]["cl_ord_id"] = msg.cl_ord_id
            await self._send(ws, OrderAck(
                order_id=oid, team_id=team_id, symbol=msg.symbol,
                side=msg.side, price=float(msg.stop_price),
                quantity=msg.quantity,
            ))
            return

        # ── Match ────────────────────────────────────────────────────
        book = self.books[msg.symbol]
        self.part_stats[team_id]["msgs"] += 1   # order-to-trade ratio numerator
        order, trades = book.place_order(
            team_id=team_id,
            side=msg.side,
            price=msg.price,
            quantity=msg.quantity,
            order_type=msg.order_type,
        )

        if order.rejected:
            await self._send(ws, ErrorMsg(
                code="POST_ONLY_CROSS",
                message=(f"Post-only {msg.side} at {order.price} would cross "
                         f"the book — rejected to protect your maker rebate"),
            ))
            return

        # ── HFT reaction latency (authoritative) ──────────────────────
        # This order was accepted: record the elapsed time since the last
        # market update we broadcast on this symbol. Same perf_counter clock
        # as the snapshot stamp, so the delta is the bot's true reaction time,
        # measured server-side and unfakeable. Only real trading bots count.
        if config.LATENCY_STATS_ENABLED and portfolio.role in ("trader", "broker"):
            now = time.perf_counter()
            last = self._last_snapshot_ts.get(msg.symbol, now)
            latency_us = (now - last) * 1e6
            if latency_us >= 0:
                self._latency_samples[team_id].append(latency_us)

        # Self-trade prevention: tell the owner its resting order was
        # cancelled rather than matched against its own incoming order.
        for cancelled in book.stp_cancels:
            owner_ws = self.clients.get(cancelled.team_id)
            if owner_ws:
                await self._send(owner_ws, ErrorMsg(
                    code="STP_CANCEL",
                    message=(f"Your resting {cancelled.side} "
                             f"{cancelled.remaining} {cancelled.symbol} @ "
                             f"{cancelled.price} was cancelled by self-trade "
                             f"prevention (your own order crossed it)"),
                    order_id=cancelled.order_id,
                ))

        # Queue standing at the moment we rest (0/0 if fully filled or feature
        # off). Lets a bot know where it sits the instant its order is live.
        qa, lq = (book.queue_position(order.order_id)
                  if config.QUEUE_FEEDBACK_ENABLED else (0, 0))
        await self._send(ws, OrderAck(
            order_id=order.order_id,
            team_id=team_id,
            symbol=msg.symbol,
            side=msg.side,
            price=order.price,
            quantity=order.quantity,
            queue_ahead=qa,
            level_qty=lq,
        ))

        # STP-cancelled resting orders vacated their levels; refresh the bots
        # queued behind them before we process fills.
        for c in book.stp_cancels:
            self._queue_cache.pop(c.order_id, None)
            await self._push_queue_updates(msg.symbol, c.side, c.price)

        for trade in trades:
            await self._process_trade(trade)
        if trades:
            await self._check_stop_triggers(msg.symbol, trades[-1].price)

    async def _run_ml_desk(self) -> None:
        """Week 9: let the house desk (exchange/mlalpha.py) print this tick.

        The desk has no portfolio, pays no fee and earns no rebate (see
        _process_trade): it is the venue's own flow, not a participant. Its
        orders are IOC, collared around the mark, and skip halted or
        one-sided books. Each meaningful tell is taped as an aux ml_signal
        record (teacher-only; never broadcast) for the week-9 grader.
        """
        desk = self.ml_alpha
        tradable = set()
        for sym in desk.universe:
            book = self.books.get(sym)
            if (book is not None and not self.circuit_breaker.is_halted(sym)
                    and book.best_bid() is not None
                    and book.best_ask() is not None):
                tradable.add(sym)
        try:
            orders = desk.step(self.tick, tradable)
        except Exception:                       # never let the desk stop a tick
            logger.exception("ml_alpha desk step failed")
            return
        collar = desk.collar()
        for o in orders:
            book = self.books.get(o.symbol)
            mark = self.ref_prices.get(o.symbol)
            if (book is None or not mark or o.quantity < 1
                    or self.circuit_breaker.is_halted(o.symbol)):
                continue
            touch = book.best_ask() if o.side == "buy" else book.best_bid()
            if touch is None:
                continue
            if o.kind == "tell":
                limit = touch           # a tell takes the touch, never more
            else:
                limit = mark * (1 + collar) if o.side == "buy" else mark * (1 - collar)
            _order, trades = book.place_order(
                team_id=mlalpha.DESK_ID, side=o.side, price=round(limit, 2),
                quantity=int(o.quantity), order_type="ioc")
            filled = sum(t.quantity for t in trades)
            if filled:
                desk.on_fill(o.symbol, filled if o.side == "buy" else -filled)
            if o.kind == "tell":
                try:
                    sig = desk.on_tell(self.tick, o.symbol, o.side, filled)
                except Exception:
                    logger.exception("ml_alpha tell failed")
                    sig = None
                if sig is not None:
                    self._record_aux(**sig.as_record())
            for trade in trades:
                await self._process_trade(trade)
            if trades:
                await self._check_stop_triggers(o.symbol, trades[-1].price)

    @staticmethod
    def _stp_key(team_id: str) -> str:
        """STP scope resolver: the bot itself, or its whole roster team."""
        if config.STP_SCOPE == "team":
            return config.team_of(team_id) or team_id
        return team_id

    async def _reject(self, ws, team_id: str, err) -> None:
        """Send a rejection to the bot AND surface it to the teacher relay.

        A student whose orders are silently dying in their bot's console
        burns lab time not knowing they are being throttled/banded/halted.
        The relay copy (throttled to one per bot per second — a rate-limited
        bot would otherwise flood it) reaches the dashboard's market log and
        the team's portal event feed.
        """
        await self._send(ws, err)
        now = time.time()
        if now - self._last_reject_relay.get(team_id, 0.0) < 1.0:
            return
        self._last_reject_relay[team_id] = now
        for teacher in list(self.teacher_clients):
            tws = self.clients.get(teacher)
            if tws:
                await self._send(tws, SessionEvent(
                    event="ORDER_REJECT",
                    message=f"{team_id}: [{err.code}] {err.message}",
                    data={"bot": team_id, "code": err.code,
                          "detail": err.message},
                ))

    async def _check_stop_triggers(self, symbol: str, last_price: float) -> None:
        """Fire armed stops crossed by a print or the venue mark.

        Fired entries are removed BEFORE re-injection, so the recursion a
        triggered stop causes (its own fills re-enter here) terminates.
        """
        pending = self.stop_orders.get(symbol)
        if not pending:
            return
        fired = [e for e in pending.values()
                 if (e["side"] == "buy" and last_price >= e["stop_price"])
                 or (e["side"] == "sell" and last_price <= e["stop_price"])]
        for entry in fired:
            pending.pop(entry["order_id"], None)
            owner_ws = self.clients.get(entry["team_id"])
            if owner_ws:
                await self._send(owner_ws, SessionEvent(
                    event="STOP_TRIGGERED",
                    message=(f"Stop {entry['side']} {entry['quantity']} "
                             f"{symbol} armed at {entry['stop_price']} "
                             f"triggered at {last_price:.2f}"),
                    data={"order_id": entry["order_id"], "symbol": symbol,
                          "trigger_price": last_price},
                ))
            await self._handle_place_order(owner_ws, PlaceOrder(
                team_id=entry["team_id"], symbol=symbol, side=entry["side"],
                order_type=("market" if entry["order_type"] == "stop"
                            else "limit"),
                price=entry["price"], quantity=entry["quantity"],
                cl_ord_id=entry.get("cl_ord_id", ""),
            ), entry["team_id"])

    async def _handle_cancel_order(
        self, ws: Any, msg: CancelOrder, team_id: str
    ) -> None:
        """Cancel a resting limit order. Sends ErrorMsg if not found.

        Binds the request context (_REQ) like _handle_place_order.
        """
        token = _REQ.set((ws, msg.cl_ord_id))
        try:
            await self._cancel_order(ws, msg, team_id)
        finally:
            _REQ.reset(token)

    async def _cancel_order(
        self, ws: Any, msg: CancelOrder, team_id: str
    ) -> None:
        """The cancel path proper (see _handle_cancel_order)."""
        if msg.team_id != team_id:
            await self._send(ws, ErrorMsg(
                code="TEAM_MISMATCH",
                message="team_id does not match your authenticated identity",
            ))
            return

        if self.combos.books and msg.symbol in self.combos.books:   # M27
            await self.combos.handle_cancel(ws, msg, team_id)
            return
        book = self.books.get(msg.symbol)
        if book is None:
            await self._send(ws, ErrorMsg(
                code="UNKNOWN_SYMBOL",
                message=f"{msg.symbol!r} is not listed",
            ))
            return

        # Cancels consume quota too — cancel/replace spam is the thing being
        # metered. Charged on receipt, whether or not the order turns out to
        # exist: a venue meters messages, and billing only successful cancels
        # would let a bot probe the book with junk order ids for free.
        if not self._take_quota(team_id):
            await self._send(ws, ErrorMsg(
                code="RATE_LIMITED",
                message=(
                    f"Message quota exceeded — you may send "
                    f"{self.quota_for(team_id):.0f} order/cancel messages per tick"
                ),
            ))
            return

        # M16: a queued repatriation order is cancellable until released.
        if (self.world.active and msg.order_id.startswith("rpq-")
                and self.world.conv.cancel(team_id, msg.order_id)):
            return

        # Held MOCs are cancellable until the pre-close injects them.
        moc = self.moc_orders.get(msg.symbol, {})
        entry_moc = moc.get(msg.order_id)
        if entry_moc is not None and entry_moc["team_id"] == team_id:
            del moc[msg.order_id]
            return

        # Armed stops live at the venue, not in the book — check them first.
        armed = self.stop_orders.get(msg.symbol, {})
        entry = armed.get(msg.order_id)
        if entry is not None and entry["team_id"] == team_id:
            del armed[msg.order_id]
            return

        cancelled = book.cancel_order(msg.order_id, team_id)
        if cancelled is None:
            await self._send(ws, ErrorMsg(
                code="ORDER_NOT_FOUND",
                message=(
                    f"Order {msg.order_id!r} not found "
                    f"or not owned by {team_id}"
                ),
            ))
            return

        cancel_fee = self._charge_cancel_fee(team_id, cancelled)
        self.part_stats[team_id]["msgs"] += 1   # cancels count toward OTR too
        # An accepted cancel is acknowledged by silence, so the tape would
        # otherwise show a team that requotes furiously as doing nothing.
        self._record_aux(type="order_cancel", team_id=team_id,
                         order_id=cancelled.order_id, symbol=cancelled.symbol,
                         fee=round(cancel_fee, 6))

        # The cancelled order vacated its spot; bots behind it advanced.
        self._queue_cache.pop(cancelled.order_id, None)
        await self._push_queue_updates(cancelled.symbol, cancelled.side,
                                       cancelled.price)
        await self._broadcast_ladder(cancelled.symbol)

    def _sweeps_orders(self, conn_role: str, team_id: str | None) -> bool:
        """Should this connection's resting orders be pulled when it goes away?

        Only trading seats. Observers and the teacher never own orders, and a
        teacher socket may legitimately carry a claimed team_id, so sweeping on
        one would wipe a live bot's book (audit C7 shape). Role is checked from
        the socket's own handshake, plus the namespaced observer id and the
        teacher-id set as belt and braces.
        """
        if not config.CANCEL_ON_DISCONNECT or not team_id:
            return False
        if conn_role in ("observer", "teacher"):
            return False
        if team_id.startswith("observer:") or team_id in self.teacher_clients:
            return False
        return True

    async def _cancel_resting_orders(self, team_id: str, reason: str,
                                     symbol: str | None = None) -> int:
        """Pull every resting order owned by `team_id` off every book
        (or off `symbol`'s book only — an expiry or a roll).

        Same effect as the team cancelling each order itself: the orders leave
        the books, queue standing is re-pushed to the owners left at each
        vacated level, and the observer ladder is refreshed. Deliberately NOT
        the same accounting — no cancellation fee and no order-to-trade
        message credit, because the team sent no message; and never a fill, so
        portfolios, cash, P&L and season state are untouched.

        Returns the number of orders cancelled.
        """
        # Phase 1 — take the orders out of the books. No awaits: a cancelled
        # connection task must not be able to leave half the books swept.
        total = 0
        vacated: dict[str, set[tuple[str, float]]] = {}
        only = symbol
        for symbol, book in list(self.books.items()):
            if only is not None and symbol != only:
                continue
            # Which levels this team was resting at, so the bots left behind
            # get a QueueUpdate. Read through the public book API before the
            # cancel; the sweep itself is cancel_team_orders, which is
            # depth-independent, so a team resting deeper than the scanned
            # levels still loses every order.
            levels: set[tuple[str, float]] = set()
            snap = book.get_snapshot(depth=_SWEEP_SCAN_LEVELS)
            for side, rows in (("buy", snap["bids"]), ("sell", snap["asks"])):
                for price, _qty in rows:
                    for order in book.orders_at(side, price):
                        if order.team_id == team_id:
                            levels.add((side, price))
                            self._queue_cache.pop(order.order_id, None)
            n = book.cancel_team_orders(team_id)
            if not n:
                continue
            total += n
            vacated[symbol] = levels
        if only is None and self.combos.books:       # M27: resting combo orders
            total += self.combos.cancel_team(team_id)

        # Phase 2 — tell everyone else, exactly as a client cancel does.
        for symbol, levels in vacated.items():
            for side, price in sorted(levels):
                await self._push_queue_updates(symbol, side, price)
            await self._broadcast_ladder(symbol)
        if total:
            logger.info("Cancelled %d resting order(s) of %s on %s",
                        total, team_id, reason)
        return total

    async def _handle_teacher_command(
        self, ws: Any, msg: TeacherCommand, team_id: str
    ) -> None:
        """Execute a remote teacher command sent by shock_tool or other tool."""
        if ws not in self.teacher_ws:
            await self._send(ws, ErrorMsg(
                code="FORBIDDEN", message="Only teacher-role connections may send TeacherCommand",
            ))
            return

        cmd = msg.command
        if cmd == "open_session":
            # Ack no-ops explicitly: on hosted deployments the session
            # auto-opens, so START from the dashboard is usually a no-op —
            # without feedback that reads as a dead button.
            already = bool(self.session_open or self.auction_phase)
            await self.open_session()
            await self._send(ws, CommandAck(
                command=cmd, ok=not already,
                detail=("session already open — nothing to do" if already
                        else "session opening")))
        elif cmd == "close_session":
            noop = not (self.session_open or self.auction_phase)
            await self.close_session()
            await self._send(ws, CommandAck(
                command=cmd, ok=not noop,
                detail=("session already closed — nothing to do" if noop
                        else "session closing")))
        elif cmd == "end_session":
            await self.end_session()
            await self._send(ws, CommandAck(
                command=cmd, detail="session ended — week banked"))
        elif cmd == "new_season":
            await self.new_season()
            await self._send(ws, CommandAck(
                command=cmd, detail="new season — all season state wiped"))
        elif cmd == "set_week":
            try:
                week = int(msg.params["week"])
            except (KeyError, TypeError, ValueError):
                await self._send(ws, ErrorMsg(
                    code="MISSING_PARAM", message="week (int) required"))
                return
            failed = await self.set_week(week)
            if failed:                       # M16: a world preset that failed
                await self._send(ws, CommandAck(command=cmd, ok=False,
                                                detail=failed))
                return
            await self._send(ws, CommandAck(
                command=cmd, detail=f"week set to {week}"))
        elif cmd == "inject_shock":
            shock_id = msg.params.get("shock_id", "")
            if not shock_id:
                await self._send(ws, ErrorMsg(code="MISSING_PARAM", message="shock_id required"))
                return
            await self.inject_shock(shock_id, msg.params.get("shock_params"))
            await self._send(ws, CommandAck(
                command=cmd, detail=f"shock fired: {shock_id}"))
        elif cmd == "set_fee_rate":
            try:
                rate = float(msg.params["rate"])
            except (KeyError, ValueError):
                await self._send(ws, ErrorMsg(code="MISSING_PARAM", message="rate (float) required"))
                return
            await self.set_fee_rate(rate)
        elif cmd == "fee_schedule":
            # The roster has already been written by the portal; pick it up
            # and announce it to this venue's clients.
            old = msg.params.get("old") if isinstance(
                msg.params.get("old"), dict) else None
            await self.announce_fee_schedule(old)
        elif cmd == "lift_circuit_breakers":
            await self.lift_circuit_breakers()
            await self._send(ws, CommandAck(
                command=cmd, detail="circuit breakers lifted"))
        elif cmd == "ipo_announce":
            ok, detail = await self.teacher_announce_ipo(msg.params)
            if not ok:
                await self._send(ws, ErrorMsg(code="BAD_IPO", message=detail))
        elif cmd == "flatten_house":
            done = await self.flatten_house_inventory(reason="teacher command")
            await self._send(ws, CommandAck(
                command=cmd, detail=(
                    "house inventory flattened at the reference price: "
                    + (", ".join(f"{b} {sum(abs(q) for q in c.values())} sh"
                                 for b, c in done.items()) or "nothing to do"))))
        elif cmd == "ipo_cancel":
            ok, detail = await self.teacher_cancel_ipo(
                str(msg.params.get("symbol", "")))
            if not ok:
                await self._send(ws, ErrorMsg(code="BAD_IPO", message=detail))
        elif cmd == "list_instrument":
            ok, detail = await self.teacher_list_instrument(msg.params)
            await self._send(ws, CommandAck(command=cmd, ok=ok, detail=detail)
                             if ok else ErrorMsg(code="BAD_LISTING", message=detail))
        elif cmd == "bump_vol":                             # M12 §12.6
            ok, detail = await self.options.teacher_bump_vol(msg.params)
            await self._send(ws, CommandAck(command=cmd, ok=ok, detail=detail)
                             if ok else ErrorMsg(code="BAD_VOL", message=detail))
        elif cmd == "delist":
            ok, detail = await self.teacher_delist(
                str(msg.params.get("symbol", "")),
                force=bool(msg.params.get("force", False)))
            await self._send(ws, CommandAck(command=cmd, ok=ok, detail=detail)
                             if ok else ErrorMsg(code="BAD_DELIST", message=detail))
        elif cmd == "list_combo":                           # M27 §27.4
            ok, detail = await self.combos.teacher_list(dict(msg.params))
            await self._send(ws, CommandAck(command=cmd, ok=ok, detail=detail)
                             if ok else ErrorMsg(code="BAD_COMBO", message=detail))
        elif cmd in ("grant_ap", "revoke_ap", "etf_flow"):  # M22 §22.4, §22.6
            ok, detail = self.etfs.teacher_command(cmd, dict(msg.params))
            await self._send(ws, CommandAck(command=cmd, ok=ok, detail=detail)
                             if ok else ErrorMsg(code="BAD_ETF_COMMAND", message=detail))
        elif cmd in ("incorporate", "dissolve", "firm_capital",
                     "set_prime_broker", "firm_stats",      # M17 §17.7
                     "offer_sub_line", "merge"):            # M27 §27.6 / §27.8
            ok, detail = self.firms.teacher_command(cmd, dict(msg.params))
            await self._firm_reply(ws, cmd, ok, detail,
                                   str(msg.params.get("request_id") or ""),
                                   str(msg.params.get("firm_id") or ""))
        else:
            await self._send(ws, ErrorMsg(
                code="UNKNOWN_COMMAND", message=f"Unknown teacher command: {cmd!r}",
            ))

    # ------------------------------------------------------------------
    # Upgrade purchases (Phase 2 economy)
    # ------------------------------------------------------------------

    async def _handle_upgrade_request(
        self, ws: Any, msg: UpgradeRequest, team_id: str
    ) -> None:
        """Handle a shop purchase submitted through the teacher relay.

        Only teacher-role connections may submit these: the student portal
        verifies the team token over HTTPS and forwards the request on its
        relay connection. The exchange still re-validates everything except
        identity, because it is the only component that can see live cash.
        """
        if ws not in self.teacher_ws:
            await self._send(ws, ErrorMsg(
                code="FORBIDDEN",
                message=("Upgrade purchases must be submitted through the "
                         "student portal"),
            ))
            return

        ok, message, detail = await self.purchase_upgrade(msg.team, msg.upgrade)
        await self._send(ws, SessionEvent(
            event="UPGRADE_RESULT",
            message=message,
            data={"ok": ok, "team": msg.team, "upgrade": msg.upgrade,
                  "request_id": msg.request_id, **detail},
        ))
        if ok:
            await self._broadcast(SessionEvent(
                event="UPGRADE_PURCHASED",
                message=message,
                data={"team": msg.team, "upgrade": msg.upgrade, **detail},
            ))
            await self._broadcast(self._build_leaderboard())

    async def purchase_upgrade(
        self, team: str, key: str
    ) -> tuple[bool, str, dict]:
        """Validate, debit, grant. Returns (ok, message, detail).

        Order of checks matters: nothing is debited until every check has
        passed, and the roster is written last so a failed write cannot leave
        a team charged for an upgrade it does not own.
        """
        if key not in upgrades.CATALOG:
            return False, f"Unknown upgrade {key!r}", {}
        item = upgrades.CATALOG[key]
        cost = float(item["price"])

        if not self.scenario.flag("purchase_window"):
            return False, (
                f"The shop is closed. Purchases are only open during a "
                f"capital-allocation window (weeks 4 and 7); it is currently "
                f"week {self.scenario.week}."
            ), {}

        if upgrades.owned(team).get(key):
            return False, f"{team} already owns {item['label']}", {}

        # Only the team's bots that actually hold cash on THIS exchange can
        # fund the purchase.
        bots = [b for b in upgrades.team_bots(team) if b in self.portfolios]
        if not bots:
            return False, (
                f"No connected bots for {team!r} on this exchange — connect "
                f"a bot before buying"
            ), {}

        bot_cash = {b: self.portfolios[b].cash for b in bots}
        available = sum(c for c in bot_cash.values() if c > 0)
        if available < cost:
            return False, (
                f"{item['label']} costs ${cost:,.0f} but {team} has only "
                f"${available:,.0f} in available cash"
            ), {"cost": cost, "available": round(available, 2)}

        shares = upgrades.split_cost(bot_cash, cost)
        if not shares:
            return False, f"{team} has no fundable cash balance", {}

        if not upgrades.grant(team, key):
            return False, (
                f"Could not record the purchase for {team!r} — is the team in "
                f"the roster?"
            ), {}

        # Debit pro-rata, and credit the hosting exchange team. Venue revenue
        # is exactly where colocation and data money goes in reality, and it
        # shows up in exchange_fees_by_team on the leaderboard.
        for bot, amount in shares.items():
            self.portfolios[bot].cash -= amount
            self.seat_debits += amount
        self.exchange_revenue += cost
        self.purchase_ledger.append({
            "tick": int(self.tick), "week": int(self.scenario.week),
            "team": team, "upgrade": key, "cost": round(cost, 2),
            "split": {b: round(a, 2) for b, a in shares.items()},
        })
        self._season_dirty = True
        # A team venue's shop proceeds go to its owner, like its fees.
        if config.VENUE_REVENUE_TO_OWNER:
            self._credit_venue_owner(cost)

        logger.info(
            "UPGRADE %s bought %s for $%.0f (split across %d bot(s))",
            team, key, cost, len(shares),
        )
        for bot in shares:
            client = self.clients.get(bot)
            if client:
                await self._send(
                    client, self.portfolios[bot].to_message(self.ref_prices, self.specs))

        effect = item["effect"]
        if key == "research_desk":
            hint = leadlag.research_hint()
            if hint:
                effect = "revealed: " + hint["text"]
                for bot in upgrades.team_bots(team):
                    client = self.clients.get(bot)
                    if client:
                        await self._send(client, SessionEvent(
                            event="RESEARCH_DESK", message=hint["text"],
                            data=hint))
        return True, (
            f"{team} bought {item['label']} for ${cost:,.0f} — {effect}"
        ), {
            "cost": cost,
            "split": {b: round(a, 2) for b, a in shares.items()},
            "effect": effect,
        }

    # ------------------------------------------------------------------
    # Seat purchases (Phase 10: grow the firm)
    # ------------------------------------------------------------------

    class _CaptureWS:
        """Collects what the order path would send, for the ticket result."""

        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, payload: str) -> None:
            self.sent.append(payload)

    async def _handle_manual_order(
        self, ws: Any, msg: ManualOrder, team_id: str
    ) -> None:
        """An ORDER TICKET submission from the team portal.

        Same trust model as upgrades/seats: the portal verified the team
        token over HTTP and forwards on the teacher relay; the exchange
        re-validates that the bot belongs to the team, then runs the NORMAL
        order path as that bot — every guard (band, SSR, halts, cash,
        quota) applies exactly as it would to the bot's own order.
        """
        if ws not in self.teacher_ws:
            await self._send(ws, ErrorMsg(
                code="FORBIDDEN",
                message="Manual orders must come through the team portal",
            ))
            return

        if msg.bot_id not in upgrades.team_bots(msg.team):
            await self._send(ws, SessionEvent(
                event="MANUAL_ORDER_RESULT",
                message=f"{msg.bot_id!r} is not one of {msg.team}'s bots",
                data={"ok": False, "request_id": msg.request_id,
                      "error": f"{msg.bot_id!r} is not one of your bots"},
            ))
            return

        # The whole point of the ticket is trying the market BEFORE your
        # bot runs — create the portfolio on demand, exactly as the
        # handshake would (allocated capital + the session's share grant).
        if msg.bot_id not in self.portfolios:
            cfg = config._read_roster().get(msg.team) or {}
            import shared.roster as roster_shape
            role = ("broker" if msg.bot_id in roster_shape.broker_ids_of(cfg)
                    else "trader")
            portfolio = Portfolio(
                team_id=msg.bot_id, role=role, level=1,
                cash=config.funded_cash_for(msg.bot_id))
            self.portfolios[msg.bot_id] = portfolio
            n = config.starting_shares_for_bot(msg.bot_id)   # per-team divided (H1)
            if self.session_open and self._session_granted and n > 0:
                for sym in self.books:
                    if self.specs[sym].grants_starting_inventory:
                        portfolio.positions[sym] = n
                        portfolio.avg_cost[sym] = self.ref_prices.get(sym, 0.0)
                        self.midsession_grants[sym] = (
                            self.midsession_grants.get(sym, 0) + n)

        capture = self._CaptureWS()
        await self._handle_place_order(capture, PlaceOrder(
            team_id=msg.bot_id, symbol=msg.symbol, side=msg.side,
            order_type=msg.order_type, price=msg.price,
            quantity=msg.quantity,
        ), msg.bot_id)

        # Forward everything to the bot's live connection too, then build
        # the ticket verdict from what the order path actually said.
        bot_ws = self.clients.get(msg.bot_id)
        result: dict = {"ok": True, "request_id": msg.request_id}
        detail = f"{msg.side} {msg.quantity} {msg.symbol} submitted"
        for payload in capture.sent:
            if bot_ws:
                await self._send_payload(msg.bot_id, bot_ws, payload)
            data = json.loads(payload)
            if data.get("type") == "error":
                result = {"ok": False, "request_id": msg.request_id,
                          "error": f"[{data.get('code')}] {data.get('message')}"}
                detail = result["error"]
                break
            if data.get("type") == "order_ack":
                detail = (f"Order accepted: {msg.side} {msg.quantity} "
                          f"{msg.symbol} @ {data.get('price')}")
        result["detail"] = detail
        await self._send(ws, SessionEvent(
            event="MANUAL_ORDER_RESULT", message=detail, data=result))

    async def _handle_seat_request(
        self, ws: Any, msg: SeatRequest, team_id: str
    ) -> None:
        """Handle a mid-season hire submitted through the teacher relay.

        Same trust model as an upgrade purchase: the portal has verified the
        student's team token over HTTP and forwards the request on its relay
        connection; the exchange re-validates everything except identity.
        """
        if ws not in self.teacher_ws:
            await self._send(ws, ErrorMsg(
                code="FORBIDDEN",
                message="Seat purchases must be submitted through the portal",
            ))
            return

        ok, message, detail = await self.purchase_seat(
            msg.team, msg.kind, msg.capital, msg.bot_id)
        await self._send(ws, SessionEvent(
            event="SEAT_RESULT",
            message=message,
            data={"ok": ok, "team": msg.team, "kind": msg.kind,
                  "request_id": msg.request_id, **detail},
        ))
        if ok:
            await self._broadcast(SessionEvent(
                event="SEAT_PURCHASED",
                message=message,
                data={"team": msg.team, "kind": msg.kind,
                      "bot_id": detail.get("bot_id", "")},
            ))
            await self._broadcast(self._build_leaderboard())

    # ------------------------------------------------------------------
    # Firms (Part III, M17 §17.3 / §17.7)
    # ------------------------------------------------------------------

    async def _handle_incorporate(
        self, ws: Any, msg: Incorporate, team_id: str
    ) -> None:
        """Incorporate a firm — teacher connections ONLY (§III.7): ownership
        is never self-declared, so a student socket gets FORBIDDEN."""
        if ws not in self.teacher_ws:
            logger.warning("FIRM AUDIT: non-teacher %s sent Incorporate for %r",
                           team_id, msg.team)
            await self._send(ws, ErrorMsg(
                code="FORBIDDEN",
                message="Only the teacher can incorporate a firm"))
            return
        ok, detail, firm = self.firms.incorporate(
            msg.team, msg.firm_type, firm_id=msg.firm_id,
            seats=list(msg.seats) or None, params=dict(msg.params),
            source="teacher")
        await self._firm_reply(ws, "incorporate", ok, detail, msg.request_id,
                               firm.id if firm is not None else msg.firm_id)

    async def _firm_reply(self, ws: Any, cmd: str, ok: bool, detail: str,
                          request_id: str, firm_id: str) -> None:
        """Answer a firm teacher operation: CommandAck / ErrorMsg (every
        teacher tool understands those) plus, for a protocol-3 relay, the
        INSTRUCTION_RESULT that resolves a waiting POST /api/firm/*."""
        await self._send(ws, CommandAck(command=cmd, ok=ok, detail=detail)
                         if ok else ErrorMsg(code="BAD_FIRM", message=detail))
        await self._send(ws, messages.FirmEvent(
            firm_id=firm_id, event="INSTRUCTION_RESULT", message=detail,
            data={"request_id": request_id, "ok": ok, "detail": detail,
                  "action": cmd, "firm_id": firm_id}))
        await self.firms.flush()

    async def purchase_seat(
        self, team: str, kind: str, capital: int = 0, bot_id_hint: str = "",
    ) -> tuple[bool, str, dict]:
        """Validate, write the roster, debit. Returns (ok, message, detail).

        A seat is not an upgrade: for a trader or broker the money is *moved*,
        not spent. It is debited pro-rata from the team's existing bots and
        written into the roster as the new bot's allocated capital, which
        `config.starting_cash_for()` hands over the first time that bot
        connects — so the team's combined net worth is unchanged at the moment
        of purchase, and the new seat starts with exactly what was taken.

        An exchange licence is a genuine outflow: a fee for the right to charge
        other people's flow. It is NOT credited to the hosting venue — you are
        not buying a competing venue from a competitor.
        """
        try:
            cost = seats.validate(kind, capital,
                                  config._read_roster().get(team) or {})
        except seats.SeatError as exc:
            return False, str(exc), {}

        if not self.scenario.flag("purchase_window"):
            return False, (
                f"Hiring is only open during a capital-allocation window "
                f"(weeks 4 and 7); it is currently week {self.scenario.week}."
            ), {}

        if team not in config._read_roster():
            return False, f"Unknown team {team!r}", {}

        # Only the team's bots holding cash on THIS exchange can fund a hire.
        bots = [b for b in upgrades.team_bots(team) if b in self.portfolios]
        if not bots:
            return False, (
                f"No connected bots for {team!r} on this exchange — connect a "
                f"bot before hiring"
            ), {}

        bot_cash = {b: self.portfolios[b].cash for b in bots}
        available = sum(c for c in bot_cash.values() if c > 0)
        if available < cost:
            return False, (
                f"That seat costs ${cost:,.0f} but {team} has only "
                f"${available:,.0f} in available cash"
            ), {"cost": cost, "available": round(available, 2)}

        shares = upgrades.split_cost(bot_cash, cost)
        if not shares:
            return False, f"{team} has no fundable cash balance", {}

        # Roster first: a failed write must not leave a team charged for a
        # seat that does not exist.
        try:
            seat = seats.add_seat(team, kind, int(cost) if kind != "exchange"
                                  else 0, bot_id_hint)
        except seats.SeatError as exc:
            return False, str(exc), {}

        for bot, amount in shares.items():
            self.portfolios[bot].cash -= amount
        if self.firms.active:
            # M17: the hired seat joins its team's firm; a trader/broker's
            # capital stays inside the firm (in flight until it connects).
            self.firms.on_new_seat(team, seat["bot_id"],
                                   0.0 if kind == "exchange" else float(cost))

        logger.info("SEAT %s hired %s for $%.0f (split across %d bot(s))",
                    team, seat["bot_id"], cost, len(shares))
        for bot in shares:
            client = self.clients.get(bot)
            if client:
                await self._send(
                    client, self.portfolios[bot].to_message(self.ref_prices, self.specs))

        label = seats.SEAT_CATALOG[kind]["label"]
        if kind == "exchange":
            what = (f"{team} bought an {label.lower()} for ${cost:,.0f} — "
                    f"venue {seat['bot_id']} on port {seat['port']}")
        else:
            what = (f"{team} hired {seat['bot_id']} with ${cost:,.0f} of "
                    f"capital, debited pro-rata from its existing bots")
        return True, what, {
            "bot_id": seat["bot_id"],
            "cost": cost,
            "capital": seat["capital"],
            "port": seat["port"],
            "split": {b: round(a, 2) for b, a in shares.items()},
            "run": seats.run_command(
                kind, seat["bot_id"],
                port=seat["port"] or config.PORT),
        }

    # ------------------------------------------------------------------
    # Queue feedback (M1)
    # ------------------------------------------------------------------

    async def _push_queue_updates(self, symbol: str, side: str,
                                  price: float) -> None:
        """Push a QueueUpdate to every connected owner of a resting order at one
        price level whose FIFO standing changed (a fill/cancel ahead moved it).

        Owner-only — a team never sees a competitor's resting size. No-op when
        queue feedback is disabled (opaque-queue mode). Change-gated via
        _queue_cache so a busy level does not spam identical updates.
        """
        if not config.QUEUE_FEEDBACK_ENABLED:
            return
        book = self.books.get(symbol)
        if book is None:
            return
        for o in book.orders_at(side, price):
            ws = self.clients.get(o.team_id)
            if ws is None:
                continue
            qa, lq = book.queue_position(o.order_id)
            if self._queue_cache.get(o.order_id) == (qa, lq):
                continue
            self._queue_cache[o.order_id] = (qa, lq)
            await self._send(ws, QueueUpdate(
                order_id=o.order_id, team_id=o.team_id, symbol=symbol,
                side=side, price=price, queue_ahead=qa, level_qty=lq))

    async def _broadcast_observers(self, message: Any) -> None:
        """Send to observer + teacher connections only, never to trading bots.
        The queue ladder reveals per-team resting size, so it must not reach a
        competitor's client."""
        payload = messages.dump_json(message, 1)
        watchers = [(tid, ws) for tid, ws in list(self.clients.items())
                    if tid.startswith("observer:") or tid in self.teacher_clients]
        upgraded, coros_v2 = self._protocol2_sends(message, set(), watchers)
        coros = [self._send_payload(tid, ws, payload)
                 for tid, ws in watchers if tid not in upgraded] + coros_v2
        if coros:
            await asyncio.gather(*coros, return_exceptions=True)

    def _make_ladder(self, symbol: str, book: OrderBook) -> LadderSnapshot:
        """Per-order queue ladder for a symbol: top LADDER_DEPTH price levels
        each side, front-of-queue first, blocks-per-level capped."""
        snap = book.get_snapshot(depth=config.LADDER_DEPTH)
        cap = config.LADDER_MAX_BLOCKS

        def levels(side: str, rows: list) -> list[LadderLevel]:
            out: list[LadderLevel] = []
            for price, agg in rows:
                blocks = [LadderBlock(team_id=o.team_id, qty=o.remaining)
                          for o in book.orders_at(side, price)[:cap]]
                out.append(LadderLevel(price=price, qty=int(agg), blocks=blocks))
            return out

        return LadderSnapshot(symbol=symbol,
                              bids=levels("buy", snap["bids"]),
                              asks=levels("sell", snap["asks"]))

    def _has_ladder_viewers(self) -> bool:
        """True if any observer/teacher is connected to receive the ladder."""
        return any(tid.startswith("observer:") or tid in self.teacher_clients
                   for tid in self.clients)

    async def _broadcast_ladder(self, symbol: str) -> None:
        """Push the queue ladder for one symbol to observers/teacher (no-op if
        disabled, unknown symbol, or nobody is watching — so a normal session
        with no dashboard attached does zero ladder work)."""
        if not config.LADDER_SNAPSHOT_ENABLED or not self._has_ladder_viewers():
            return
        book = self.books.get(symbol)
        if book is not None:
            await self._broadcast_observers(self._make_ladder(symbol, book))

    # ------------------------------------------------------------------
    # Trade settlement
    # ------------------------------------------------------------------

    def _venue_owner_portfolio(self) -> Portfolio | None:
        """The owning team's exchange-node book on THIS venue, created on
        demand (cash 0, no positions). None on the primary venue, or when
        VENUE_REVENUE_TO_OWNER is off. Never placed in self.portfolios."""
        if not config.VENUE_REVENUE_TO_OWNER:
            return None
        node = config.venue_owner_node()
        if not node:
            return None
        pf = self.venue_owner_portfolios.get(node)
        if pf is None:
            pf = Portfolio(team_id=node, role="exchange", level=1, cash=0.0)
            self.venue_owner_portfolios[node] = pf
            logger.info("Venue revenue → owner node %s (port %d)",
                        node, config.PORT)
        return pf

    def _credit_venue_owner(self, amount: float) -> None:
        """Credit venue income to the owning team's node.

        Per-trade net fees and upgrade (shop) purchases made on this venue;
        seat purchases and cancel fees stay venue-only. A transfer of revenue the venue already booked, so no
        money is minted: exchange_revenue is unchanged.
        """
        if not amount:
            return
        pf = self._venue_owner_portfolio()
        if pf is not None:
            pf.cash += amount

    async def _process_trade(self, trade: Trade) -> None:
        """Settle a trade: update portfolios, notify parties, broadcast snapshot.

        Maker/taker model (Level 3, default): the aggressor (taker) pays
        TAKER_FEE_RATE × notional; the resting side (maker) earns
        MAKER_REBATE_RATE × notional as a liquidity rebate. The exchange
        keeps the difference. Legacy model: trade.fee split 50/50.
        """
        notional = trade.price * trade.quantity
        # Mark BEFORE this trade's own impact is applied — the markout baseline.
        mid_at_fill = self.ref_prices.get(trade.symbol)
        fee_notional = notional
        if self.regions.active:
            # M14: per-region volume; a JPY / GBP listing's fee is charged
            # on its USD notional (fees settle in USD, §D.1).
            self.regions.record_trade(trade.symbol, trade.quantity, trade.price)
            fee_notional = self.regions.fee_notional(trade.symbol, notional)

        if config.MAKER_TAKER_ENABLED:
            # Fee tier is per team: a team that bought the fee_tier upgrade
            # pays less as taker and earns more as maker.
            taker_id = trade.buyer_id if trade.aggressor == "buy" else trade.seller_id
            maker_id = trade.seller_id if trade.aggressor == "buy" else trade.buyer_id
            taker_fee = round(
                fee_notional * config.config_for_team(taker_id, "taker_fee"), 8)
            rebate = round(
                fee_notional * config.config_for_team(maker_id, "maker_rebate"), 8)
            # The venue must never pay out more than it collected on a print
            # (audit C5): the fee_tier upgrade resolves taker and maker rates
            # independently and could invert rebate > taker, minting cash. Cap
            # the rebate so the venue keeps at least VENUE_NET_MIN_BPS, and pay
            # NO rebate when maker and taker are the same team (self-dealing).
            max_rebate = max(0.0, taker_fee
                             - fee_notional * config.VENUE_NET_MIN_BPS / 10_000.0)
            rebate = min(rebate, max_rebate)
            if config.team_of(maker_id) is not None \
                    and config.team_of(maker_id) == config.team_of(taker_id):
                rebate = 0.0
            if mlalpha.DESK_ID in (maker_id, taker_id) and self.ml_alpha is not None:
                # The week-9 house desk is the venue's own flow: no fee, no
                # rebate, nothing credited to a venue owner.
                taker_fee = rebate = 0.0
            if trade.aggressor == "buy":     # buyer crossed the spread
                buyer_fee, buyer_rebate  = taker_fee, 0.0
                seller_fee, seller_rebate = 0.0, rebate
            else:                            # seller crossed the spread
                buyer_fee, buyer_rebate  = 0.0, rebate
                seller_fee, seller_rebate = taker_fee, 0.0
            self.exchange_revenue += taker_fee - rebate
            if config.VENUE_REVENUE_TO_OWNER:
                self._credit_venue_owner(taker_fee - rebate)
            fee_paid, rebate_paid = taker_fee, rebate
        else:
            flat = trade.fee
            if (mlalpha.DESK_ID in (trade.buyer_id, trade.seller_id)
                    and self.ml_alpha is not None):
                flat = 0.0
            buyer_fee = seller_fee = flat / 2
            buyer_rebate = seller_rebate = 0.0
            self.exchange_revenue += flat
            if config.VENUE_REVENUE_TO_OWNER:
                self._credit_venue_owner(flat)
            fee_paid, rebate_paid = flat, 0.0

        buyer = self.portfolios.get(trade.buyer_id)
        seller = self.portfolios.get(trade.seller_id)

        # The spec decides how a fill settles: notional for cash
        # instruments, only fees + the position for a future.
        spec = self.specs[trade.symbol]
        if buyer:
            instruments.apply_fill(buyer, spec, "buy", trade.price,
                                   trade.quantity, buyer_fee, buyer_rebate)
        if seller:
            instruments.apply_fill(seller, spec, "sell", trade.price,
                                   trade.quantity, seller_fee, seller_rebate)
        if self.firms.active:                 # M17: incremental firm aggregates
            if buyer:
                self.firms.on_fill(trade.buyer_id, spec, trade.quantity, trade.price)
            if seller:
                self.firms.on_fill(trade.seller_id, spec, -trade.quantity, trade.price)
        if self.world.active:          # M16: capital_control levy, Connect quota
            self.world.on_fill(trade, spec, buyer, seller)
        if self.credit_derivs.active:  # M21: a defaulted bond's auction window
            self.credit_derivs.on_fill(trade, spec)
        if self.vol_products.active:   # M23: the variance-swap ledger
            self.vol_products.on_fill(trade, spec)
        if spec.asset_class == "repo" and self.repo.active:   # M24: the ticket
            self.repo.on_fill(trade, spec)
        if self.hybrids.active:        # M25: a convertible bookbuild's window VWAP
            self.hybrids.on_fill(trade, spec)

        # Passive/aggressive attribution — a pure function of the aggressor,
        # so it holds under both the maker/taker and the legacy flat-fee paths.
        m_id = trade.seller_id if trade.aggressor == "buy" else trade.buyer_id
        t_id = trade.buyer_id if trade.aggressor == "buy" else trade.seller_id
        # Queue an adverse-selection markout for the maker. The maker is long
        # (+qty) when the taker sold into its resting bid, short (-qty) when the
        # taker lifted its resting ask.
        if config.MARKOUT_ENABLED and mid_at_fill:
            signed = trade.quantity if trade.aggressor == "sell" else -trade.quantity
            self._pending_markouts.append({
                "t": time.time(), "symbol": trade.symbol, "maker_id": m_id,
                "signed_qty": signed, "mid": mid_at_fill, "done": set()})
        trade_msg = TradeExecution(
            trade_id=trade.trade_id,
            symbol=trade.symbol,
            price=trade.price,
            quantity=trade.quantity,
            buyer_id=trade.buyer_id,
            seller_id=trade.seller_id,
            aggressor=trade.aggressor,
            fee=fee_paid,
            maker_rebate=rebate_paid,
            maker_id=m_id,
            taker_id=t_id,
        )

        buyer_ws = self.clients.get(trade.buyer_id)
        seller_ws = self.clients.get(trade.seller_id)

        # Each owner's copy names the order of ITS that filled (M15 §15.2);
        # the broadcast copy below does not. Protocol-1 clients never see
        # the field (shared/messages.py PART2_FIELDS).
        upd_b = {"order_id": trade.buy_order_id}
        upd_s = {"order_id": trade.sell_order_id}
        if self._combo_ctx is not None:      # M27: an implied-out combo leg
            upd_b, upd_s = self.combos.owner_updates(trade, upd_b, upd_s)
        if buyer_ws:
            await self._send(buyer_ws, trade_msg.model_copy(update=upd_b))
            if buyer:
                await self._send(buyer_ws, buyer.to_message(self.ref_prices, self.specs))
        if seller_ws:
            await self._send(seller_ws, trade_msg.model_copy(update=upd_s))
            if seller:
                await self._send(seller_ws, seller.to_message(self.ref_prices, self.specs))

        # Apply market impact — shifts price in the aggressor's direction.
        engine = self.price_engines.get(trade.symbol)
        if engine:
            self.ref_prices[trade.symbol] = engine.apply_trade_impact(trade)
            if self.options.active:
                self.options.on_trade(trade)        # M12: iv_last; mark = model
            if config.CIRCUIT_BREAKERS_ENABLED and instruments.uses_price_breakers(spec):
                should_halt, reason = self.circuit_breaker.check_symbol(trade.symbol, engine)
                if should_halt:
                    await self._halt_symbol(trade.symbol, reason)
        else:
            self.ref_prices[trade.symbol] = trade.price

        # Book the fill before broadcasting so the leaderboard that follows
        # already includes it.
        self.trade_log.append(trade)
        self.trade_count += 1
        self._record_trade_stats(trade)

        # Broadcast trade to all observers (teacher relay, dashboards).
        # Buyer and seller already received it directly above.
        await self._broadcast(trade_msg, skip_ids={trade.buyer_id, trade.seller_id})
        await self._broadcast(self._make_snapshot(trade.symbol, self.books[trade.symbol]))
        # A fill consumed the front of the resting (maker) side at this price,
        # so bots queued behind it just advanced — tell them.
        maker_side = "sell" if trade.aggressor == "buy" else "buy"
        await self._push_queue_updates(trade.symbol, maker_side, trade.price)
        await self._broadcast_ladder(trade.symbol)
        # NO leaderboard push here: broadcasting a full leaderboard to every
        # client per trade is O(clients × trades) and was the load-test
        # bottleneck (45 conns fine, 90 saturated). The 2-second leaderboard
        # loop keeps dashboards fresh at a cost that never scales with fills.

        logger.info(
            "TRADE %-8s  %-5s  %4d @ %10.4f  buyer=%-18s  seller=%-18s  fee=%.4f",
            trade.trade_id[:8], trade.symbol, trade.quantity, trade.price,
            trade.buyer_id, trade.seller_id, trade.fee,
        )

    def _record_trade_stats(self, trade: Trade) -> None:
        """Fold one fill into the cumulative per-participant activity counters."""
        notional = trade.price * trade.quantity
        maker_id = trade.seller_id if trade.aggressor == "buy" else trade.buyer_id
        b = self.part_stats[trade.buyer_id]
        b["trade_count"] += 1
        b["volume"] += notional
        b["buy_count"] += 1
        b["shares_bought"] += trade.quantity
        s = self.part_stats[trade.seller_id]
        s["trade_count"] += 1
        s["volume"] += notional
        s["sell_count"] += 1
        s["shares_sold"] += trade.quantity
        self.part_stats[maker_id]["maker_count"] += 1

    # ------------------------------------------------------------------
    # Background loops
    # ------------------------------------------------------------------

    async def _book_snapshot_loop(self) -> None:
        """Push book snapshots to all clients every SNAPSHOT_INTERVAL_SEC."""
        while True:
            await asyncio.sleep(config.SNAPSHOT_INTERVAL_SEC)
            if not self.clients:
                continue
            full = self._open_play_due("_last_open_snap",
                                       config.OPEN_PLAY_SNAPSHOT_INTERVAL_SEC)
            for symbol, book in list(self.books.items()):
                if full:
                    await self._broadcast(self._make_snapshot(symbol, book))
                else:
                    await self._broadcast_offbeat(self._make_snapshot(symbol, book))
                # Observer/teacher-only per-order queue ladder for the QUEUE tab.
                await self._broadcast_ladder(symbol)

    async def _leaderboard_loop(self) -> None:
        """Push the leaderboard every LEADERBOARD_INTERVAL_SEC whenever clients are connected."""
        while True:
            await asyncio.sleep(config.LEADERBOARD_INTERVAL_SEC)
            if not self.clients:
                continue
            if self._open_play_due("_last_open_lb",
                                   config.OPEN_PLAY_LEADERBOARD_INTERVAL_SEC):
                await self._broadcast(self._build_leaderboard())
            elif self._has_offbeat_clients():
                await self._broadcast_offbeat(self._build_leaderboard())

    def _offbeat_client(self, tid: str) -> bool:
        """Clients that keep the full cadence when open play is throttled:
        observers, the teacher and the venue's own (localhost) house bots."""
        return (tid.startswith("observer:") or tid in self.teacher_clients
                or config.is_house_bot(tid))

    def _has_offbeat_clients(self) -> bool:
        return any(self._offbeat_client(tid) for tid in self.clients)

    async def _broadcast_offbeat(self, message: Any) -> None:
        """Throttled open-play beat: send only to _offbeat_client connections
        (not recorded, like the observer-only ladder)."""
        payload = message.model_dump_json()
        coros = [self._send_payload(tid, ws, payload)
                 for tid, ws in list(self.clients.items())
                 if self._offbeat_client(tid)]
        if coros:
            await asyncio.gather(*coros, return_exceptions=True)

    def _open_play_due(self, attr: str, interval: float) -> bool:
        """True when a periodic message should go to EVERY client. Always True
        outside open play or with the throttle off (interval <= 0); in open play
        True at most once per `interval` seconds (the offbeat clients get the rest)."""
        if interval <= 0 or self.scenario.week > 0:
            return True
        now = time.monotonic()
        if now - getattr(self, attr, 0.0) < interval:
            return False
        setattr(self, attr, now)
        return True

    async def _markout_loop(self) -> None:
        """Score pending passive-fill markouts as each horizon elapses.

        markout = (mark_now - mark_at_fill) × signed_qty, attributed to the
        maker. Negative = the maker was adversely selected — the mark moved
        against the fill (the "my fastest fills are my worst fills" lesson).
        """
        while True:
            await asyncio.sleep(0.1)
            if self._pending_markouts:
                self._score_markouts(time.time())

    # Fixed teaching horizons: 100ms / 1s / 5s.
    _MARKOUT_HORIZONS = ((0.1, "markout_100ms"), (1.0, "markout_1s"),
                         (5.0, "markout_5s"))

    def _score_markouts(self, now: float) -> None:
        """Score every pending markout whose horizon has elapsed as of `now`,
        dropping records once all horizons are done. Sync + clock-injected so
        it is unit-testable."""
        keep: list[dict] = []
        for rec in self._pending_markouts:
            age = now - rec["t"]
            mark = self.ref_prices.get(rec["symbol"])
            for secs, key in self._MARKOUT_HORIZONS:
                if secs in rec["done"] or age < secs:
                    continue
                rec["done"].add(secs)
                if mark is None:
                    continue
                ps = self.part_stats[rec["maker_id"]]
                ps[key] += (mark - rec["mid"]) * rec["signed_qty"]
                if secs == 1.0:
                    ps["markout_fills"] += 1
            if len(rec["done"]) < len(self._MARKOUT_HORIZONS):
                keep.append(rec)
        self._pending_markouts = keep

    async def _price_tick_loop(self) -> None:
        """Advance prices once per second through supply/demand.

        Each tick:
          1. The registry advances the SHARED fundamental (same path on every
             venue — plugins/securities/defaults.py).
          2. The book's depth-weighted microprice is blended with it
             (MID_BLEND_WEIGHT internal / the rest fundamental), the move is
             clamped to MAX_TICK_MOVE, and the result becomes fair value.
          3. Engine.tick() decays temporary trade impact and returns
             market_price — flow, not randomness, is the intraday driver.
          4. Market-wide circuit breaker is checked.
        """
        while True:
            await asyncio.sleep(1.0)
            await self.advance_tick()

    async def advance_tick(self) -> None:
        """Advance the game by exactly one tick.

        Extracted from the live loop so the season simulator can drive the
        REAL exchange mechanics at maximum speed with a virtual clock.
        """
        self.tick += 1
        self._refill_quotas()
        rates.before_prices(self)       # M10: step the curve before pricing
        new_prices = self.registry.tick_prices(self.tick)
        # M14: a region that is not trading keeps its marks at the last
        # close while its fundamentals walk on (empty set when inactive).
        asleep = self.regions.frozen_symbols() if self.regions.active else ()

        for sym, fundamental in new_prices.items():
            if asleep and sym in asleep:
                continue
            engine = self.price_engines.get(sym)
            if not engine:
                self.ref_prices[sym] = fundamental
                # An unlisted series (M9 spot) has no book to blend with:
                # its engine just follows the fundamental, so a ramp starts
                # from where the series really is.
                series = self.series_engines.get(sym) if self.series_engines else None
                if series is not None:
                    series.update_fair_value(fundamental)
                continue

            # Endogenous price formation: the traded market outweighs the
            # shared fundamental. The book is read as a depth-weighted
            # microprice, which IS this venue's supply/demand reading.
            internal = self._internal_reference(sym, fundamental)
            # A cash-settled future is MARKED against its index, not against
            # its own book — that is what settlement means. So its book is
            # free to trade at a basis to fair value (a real arbitrage for
            # students to find) without dragging the mark with it.
            spec = self.specs[sym]
            w = instruments.blend_weight(spec)
            fair = (w * internal + (1 - w) * fundamental) if internal else fundamental
            # A future is marked from its index, and that index is built out of
            # prices this clamp has already smoothed. Clamping it a second time
            # would only make the contract lag its own underlying and break the
            # basis a hedger depends on.
            if instruments.clamps_fair_move(spec):
                fair = self._clamp_fair_move(engine.fair_value, fair)
            if self.lead_lag is not None and self.session_open:
                # Hidden week-8 link: this follower echoes its leader's mark
                # move from `lag` ticks ago (exchange/leadlag.py).
                fair *= self.lead_lag.factor(sym)
            if self.ml_alpha is not None and self.session_open:
                # Week 9: a running house-desk program leans the fair value
                # its way (exchange/mlalpha.py; 1.0 unless program_drift_bps).
                fair *= self.ml_alpha.factor(sym, self.tick)

            engine.update_fair_value(fair)
            self.ref_prices[sym] = engine.tick()
        # M11: FX rates follow this tick's pair marks (no-op without FX).
        self.fx_engine.on_prices()

        if self.lead_lag is not None and self.session_open:
            self.lead_lag.record(self.tick, self.ref_prices)
        if (self.ml_alpha is not None and self.session_open
                and self.auction_phase is None):
            # Hidden week-9 order-flow desk (exchange/mlalpha.py).
            await self._run_ml_desk()

        # Auction countdowns: broadcast the indicative cross each tick,
        # then run the cross when the clock reaches zero.
        if self.auction_phase == "preclose":
            self.auction_ticks_left -= 1
            if self.auction_ticks_left <= 0:
                await self._run_closing_cross()
        if self.auction_phase == "preopen":
            self.auction_ticks_left -= 1
            if self.auction_ticks_left <= 0:
                await self._run_opening_cross()
            else:
                indicative = {s: v for s, v in
                              ((sym, b.auction_preview())
                               for sym, b in self.books.items()) if v}
                await self._broadcast(SessionEvent(
                    event="AUCTION_INDICATIVE",
                    message=(f"Opening cross in "
                             f"{self.auction_ticks_left} ticks"),
                    data={"ticks_left": self.auction_ticks_left,
                          "symbols": indicative},
                ))

        # Armed stops also fire on the venue mark, not only on prints — a
        # gap with no trades must still take a student out of a position.
        if self.session_open:
            for sym in [s for s, pend in self.stop_orders.items() if pend]:
                mark = self.ref_prices.get(sym)
                if mark:
                    await self._check_stop_triggers(sym, mark)

        # IPO lifecycle: open the book, price it, list the stock.
        if self.session_open and self.ipos:
            await self._advance_ipos()

        # Short-sale rule triggers: down SSR_TRIGGER_PCT from the open.
        if self.session_open and config.SSR_TRIGGER_PCT > 0:
            for sym, engine in list(self.price_engines.items()):
                if (sym not in self.ssr_active
                        and instruments.is_inventory(self.specs[sym])
                        and engine.session_return() <= -config.SSR_TRIGGER_PCT):
                    self.ssr_active.add(sym)
                    logger.info("SSR ON  %s (down %.1f%% from open)",
                                sym, engine.session_return() * -100)
                    await self._broadcast(SessionEvent(
                        event="SSR_ON",
                        message=(f"{sym} is now under the short-sale rule — "
                                 f"shorts must add liquidity above the bid"),
                        data={"symbol": sym},
                    ))

        # M14: regional opens / closes (auctions, the gap at the open, day
        # orders expiring) and REGION_STATUS — a no-op unless regions_enabled.
        if self.session_open and self.regions.active:
            await self.regions.on_tick()
        # M16: convertibility windows / queue release, Connect, WORLD_STATUS.
        if self.session_open and self.world.active:
            await self.world.on_tick()

        # Calendar: announce, fire, and advance any ramp in progress. Runs
        # after the price blend so a ramp's fair value is not averaged away.
        if self.session_open:
            await self._advance_calendar()
            await rates.on_tick(self)   # M10: CURVE_UPDATE on its cadence

        # Futures variation margin — the "daily" mark, run before the
        # maintenance check so a losing future can actually trigger it —
        # then any expiries (exchange/settlement.py).
        # Hook order: rates (above) → fx → options, then settlement.
        if self.session_open:
            # M11: basis absorption, triangle gauge, FX_UPDATE (no-op w/o FX).
            await self.fx_engine.on_tick()
            await self.options.on_tick()            # M12 (no-op when inert)
            if self.vol_products.active:            # M23: SOQ window, VX marks
                await self.vol_products.on_tick()
            if self.hybrids.active:                 # M25: lattice, calls, conversions
                await self.hybrids.on_tick()
            if self.early_exercise.requests:        # M27 §27.5: end of tick, after matching
                await self.early_exercise.on_tick()
            await self.settlement.on_tick()
            if self.firms.active:                   # M17 (§17.2 hook order)
                await self.firms.on_tick()
            if self.etfs.active:                    # M22: iNAV, strikes
                await self.etfs.on_tick()
            if self.repo.active:                    # M24: repo, specials, MMF
                await self.repo.on_tick()
            if self.combos.active:                  # M27: combo books (protocol 4)
                await self.combos.on_tick()

        # Financing costs and maintenance-margin enforcement.
        if self.session_open:
            await self._apply_carry_and_maintenance()
            # Season bookkeeping: equity snapshots feed risk-adjusted rank,
            # and a periodic checkpoint means a crash costs a minute, not a week.
            self.snapshot_equity()
            if (self.season_persists
                    and time.time() - self._last_season_save
                    >= persistence.SEASON_SAVE_INTERVAL_SEC):
                self.save_season()

        # Market-wide circuit breaker — checked every second.
        if config.CIRCUIT_BREAKERS_ENABLED:
            should_halt, reason, level = self.circuit_breaker.check_market_wide(
                self.price_engines if not self.options.active else
                {s: e for s, e in self.price_engines.items()
                 if instruments.uses_price_breakers(self.specs[s])}
            )
            if should_halt and not self.circuit_breaker.market_halted:
                await self._halt_all_symbols(reason, level)

    def _internal_reference(self, symbol: str, fundamental: float) -> float | None:
        """This venue's own reading of the price, from its book. Never teleports.

        Two-sided book → the depth-weighted microprice, so demand pressure
        (size sitting on each side) moves the reference toward the heavy side.

        One-sided, empty or torn book → the PREVIOUS reference, decayed
        DEAD_BOOK_DECAY of the way toward the fundamental. This is the
        no-teleport rule: a market maker's cancel/replace leaves the book
        momentarily one-sided every requote, and the old code answered that by
        falling back to a possibly-minutes-old last trade, which made the fair
        value jump. Holding the last good reading is what a real venue does.
        """
        book = self.books.get(symbol)
        prev = self._internal_ref.get(symbol)
        if book is not None:
            snap = book.get_snapshot(depth=1)
            micro = price_engine.microprice(snap["bids"], snap["asks"])
            if micro:
                self._internal_ref[symbol] = micro
                return micro
        if prev is None:
            return None
        # Dead book: drift home rather than freeze at a stale level.
        decayed = prev + config.DEAD_BOOK_DECAY * (fundamental - prev)
        self._internal_ref[symbol] = decayed
        return decayed

    @staticmethod
    def _clamp_fair_move(previous: float, proposed: float) -> float:
        """Limit one tick's fair-value move to MAX_TICK_MOVE.

        The blend can only ever propose a big jump when something is wrong (a
        torn book, a market maker's quote landing far from the last one), and a
        student watching a chart cannot tell a bug from a shock. News is NOT
        clamped here: shocks, calendar prints and dividends own the fair value
        directly through the ramp scheduler, so they still move prices fast.
        """
        limit = config.MAX_TICK_MOVE
        if previous <= 0 or limit <= 0:
            return proposed
        ceiling = previous * (1.0 + limit)
        floor = previous * (1.0 - limit)
        return min(ceiling, max(floor, proposed))

    # ------------------------------------------------------------------
    # Market calendar
    # ------------------------------------------------------------------

    async def _advance_calendar(self) -> None:
        """One calendar tick: announcements, firings, then ramp steps.

        Event ticks are SESSION-RELATIVE ("tick 400" = 400 ticks into the
        class), so a restored season with tick 6000+ does not detonate the
        whole calendar at the open.
        """
        tick = self.tick - self.session_open_tick

        # Day clock (M10 §10.1): a new day fires SettlementEngine.on_day
        # (coupons, maturities) before anything else this tick.
        await day_clock.advance(self)

        # The priority feed goes out first, to buyers only (calendar_feed).
        early = self.calendar.due_early_announcements(tick)
        if early:
            await self._announce_calendar(imminent=early,
                                          only_upgrade="calendar_feed")

        due = self.calendar.due_announcements(tick)
        if due:
            await self._announce_calendar(imminent=due)

        for event in self.calendar.due_events(tick):
            if event.kind == DIVIDEND:
                await self._pay_dividend(event)
            elif event.kind == CARRY_SHIFT:
                await self._shift_carry(event)
            elif event.kind in RATES_KINDS:                 # M10 curve / credit
                await rates.fire_event(self, event)
            elif event.kind in FX_KINDS:           # M11: exchange/fx_engine.py
                await self.fx_engine.fire_event(event)
            elif event.kind in VOL_KINDS:
                await self.options.on_vol_event(event)     # M12
            elif event.kind in SECURITIZED_KINDS:          # M13
                await self.securitized.fire_event(event)
            elif event.kind in REGION_KINDS:               # M14
                await self._fire_region_shock(event)
            elif event.kind in WORLD_KINDS:                # M16
                await self.world.fire_event(event)
            elif event.kind in CREDIT_DERIV_KINDS:         # M21
                await self.credit_derivs.fire_event(event)
            elif event.kind in VOL_PRODUCT_KINDS:          # M23 vix_settlement
                await self.vol_products.fire_event(event)
            elif event.kind in HYBRID_KINDS:               # M25 cb_call / suspension
                await self.hybrids.fire_event(event)
            elif event.kind == FLASH:
                await self._fire_flash(event)
            elif event.kind == HEADLINE:
                await self._fire_headline(event, tick)
            else:
                await self._fire_price_event(event)

        # Headline moves whose delay ran out (week-10 news tape). Empty —
        # and free — on every week without a "headlines" spec.
        for event in self.calendar.due_news_moves(tick):
            self._apply_news_move(event)

        # World stories: each act's narration, after its events (flag
        # story_narration, absent from every other week — exchange/story.py).
        if self.scenario.flags.get("story_narration") is True:
            import exchange.story as story_mod
            await story_mod.advance(self, tick)

        # Advance ramps. A ramp owns its symbol's fair value while it runs,
        # so this is applied after the GBM/book blend, not blended into it.
        for sym, fair in self.calendar.step_ramps().items():
            engine = self._ramp_engine(sym)
            if engine is None:
                continue
            if (self.regions.active and sym in self.books
                    and self.regions.is_frozen(sym)):
                # M14: the region sleeps — only the fundamental moves; the
                # mark gaps to it at the region's open.
                self.registry.prices[sym] = fair
                if sym in self.registry.securities:
                    self.registry.securities[sym]["current_price"] = fair
                continue
            engine.update_fair_value(fair)
            self.ref_prices[sym] = engine.market_price
            # Keep the external anchor in step so the GBM continues from the
            # new level once the ramp finishes.
            self.registry.prices[sym] = fair
            if sym in self.registry.securities:
                self.registry.securities[sym]["current_price"] = fair
            if sym not in self.price_engines:
                continue          # an unlisted series has no book to halt
            if config.CIRCUIT_BREAKERS_ENABLED:
                should_halt, reason = self.circuit_breaker.check_symbol(
                    sym, engine)
                if should_halt:
                    await self._halt_symbol(sym, reason)

    async def _announce_calendar(self, imminent: list | None = None,
                                 only_upgrade: str | None = None) -> None:
        """Publish the upcoming event list — timing only, never direction.

        `only_upgrade` narrows delivery to the bots of teams that bought that
        upgrade, which is how the priority calendar feed is enforced: the early
        wave is a per-client send, the normal wave a broadcast. What is being
        sold is delivery speed — the same public facts, sooner.
        """
        upcoming = self.calendar.upcoming(self.tick)
        if imminent:
            names = ", ".join(
                f"{e.kind} {e.symbol or 'MARKET'} @ t{e.tick}" for e in imminent)
            message = f"Upcoming: {names}"
            if only_upgrade:
                message = f"[priority feed] {message}"
        else:
            message = (f"{len(upcoming)} scheduled event(s) this session"
                       if upcoming else "No scheduled events this session")
        msg = SessionEvent(
            event="CALENDAR",
            message=message,
            data={
                "tick": self.tick,
                "week": self.scenario.week,
                "events": upcoming,
                "imminent": [e.public() for e in (imminent or [])],
                "announce_lead": self.calendar.announce_lead,
                "early": bool(only_upgrade),
            },
        )
        if only_upgrade is None:
            await self._broadcast(msg)
            return
        recipients = self._clients_with_upgrade(only_upgrade)
        if not recipients:
            return
        payload = messages.dump_json(msg, 1)
        self._record_broadcast(msg, payload)
        upgraded, coros_v2 = self._protocol2_sends(msg, set(), recipients)
        await asyncio.gather(
            *(self._send_payload(tid, ws, payload) for tid, ws in recipients
              if tid not in upgraded),
            *coros_v2,
            return_exceptions=True)

    def _clients_with_upgrade(self, key: str) -> list[tuple[str, Any]]:
        """(team_id, ws) for every connected bot whose team owns `key`.

        Teacher/observer connections are excluded: a targeted send is a
        product being delivered to a customer, not market data.
        """
        out = []
        for team_id, ws in list(self.clients.items()):
            if team_id in self.teacher_clients:
                continue
            portfolio = self.portfolios.get(team_id)
            if portfolio is not None and portfolio.role == "observer":
                continue
            if config.upgrades_for(team_id).get(key):
                out.append((team_id, ws))
        return out

    async def _fire_price_event(self, event) -> None:
        """Turn an earnings/econ print into ramped price moves."""
        pct = event.resolve()
        targets = ([event.symbol] if event.symbol and not event.market_wide
                   else list(self.books.keys()))
        affected = []
        for sym in targets:
            engine = self._ramp_engine(sym)
            if engine is None:
                continue
            start = engine.fair_value
            if self.regions.active and self.regions.is_frozen(sym):
                # M14: a sleeping region's mark is frozen; the news moves
                # its fundamental (the gap shows at the open).
                start = float(self.registry.prices.get(sym) or start)
            self.calendar.start_ramp(
                sym, start, pct,
                label=f"{event.kind}@{event.tick}")
            affected.append(sym)

        logger.info("CALENDAR %s %s %+.2f%% over %d ticks",
                    event.kind, ",".join(affected) or "-", pct * 100,
                    self.calendar.ramp_ticks)
        await self._broadcast(SessionEvent(
            event="CALENDAR_EVENT",
            message=(f"{event.kind.replace('_', ' ').title()}: "
                     f"{event.symbol or 'market-wide'} moving "
                     f"{pct * 100:+.1f}%"),
            data={
                "kind": event.kind,
                "symbol": event.symbol,
                "market_wide": event.market_wide,
                "pct": round(pct, 6),
                "affected": affected,
                "ramp_ticks": self.calendar.ramp_ticks,
                "overshoot": self.calendar.overshoot,
                "tick": self.tick,
            },
        ))

    async def _fire_region_shock(self, event) -> None:
        """region_shock (M14 §14.3): one drawn move ramps every instrument
        of the region — its equities, and the index series its futures are
        priced from. Derived names (an ADR, options, bonds, FX) follow their
        own inputs. While the region is closed only the fundamentals move
        and its marks gap at the open."""
        region = str(event.extra.get("region", ""))
        pct = event.resolve()
        targets: list[str] = []
        for sym in list(self.books):
            spec = self.specs[sym]
            if (regions_mod.region_of_spec(spec) != region
                    or regional.is_adr(spec)):
                continue
            if spec.asset_class == "equity":
                targets.append(sym)
            elif (spec.asset_class == "future" and spec.underlying
                    and spec.underlying not in self.books
                    and spec.underlying in self.registry.securities):
                self._ensure_series_engine(spec.underlying)
                targets.append(spec.underlying)
        affected = []
        for sym in dict.fromkeys(targets):
            engine = self._ramp_engine(sym)
            if engine is None:
                continue
            start = engine.fair_value
            if self.regions.is_frozen(sym):
                start = float(self.registry.prices.get(sym) or start)
            self.calendar.start_ramp(sym, start, pct,
                                     label=f"{event.kind}@{event.tick}")
            affected.append(sym)
        spilled: list[str] = []
        if self.world.active:                       # M16: follow the sun
            for sym, spct in self.world.spillover_targets(region, pct):
                engine = self._ramp_engine(sym)
                if engine is None or sym in affected:
                    continue
                start = engine.fair_value
                if sym in self.books and self.regions.is_frozen(sym):
                    start = float(self.registry.prices.get(sym) or start)
                self.calendar.start_ramp(sym, start, spct,
                                         label=f"{event.kind}@{event.tick}~spill")
                spilled.append(sym)
        phase = self.regions.phase_of(region) if self.regions.active else "?"
        logger.info("CALENDAR region_shock %s (%s) %s %+.2f%% over %d ticks",
                    region, phase, ",".join(affected) or "-", pct * 100,
                    self.calendar.ramp_ticks)
        await self._broadcast(SessionEvent(
            event="CALENDAR_EVENT",
            message=(f"Region shock: {region} moving {pct * 100:+.1f}%"
                     + (" (closed — gaps at the open)"
                        if phase in ("closed", "preopen") else "")),
            data={"kind": event.kind, "region": region, "phase": phase,
                  "pct": round(pct, 6), "affected": affected,
                  **({"spilled": spilled,
                      "spillover": config.WORLD_SPILLOVER} if spilled else {}),
                  "ramp_ticks": self.calendar.ramp_ticks,
                  "overshoot": self.calendar.overshoot, "tick": self.tick},
        ))

    async def _shift_carry(self, event) -> None:
        """carry_shift (M9 §9.6): set a root's annual carry on both months.

        Specs are frozen, so each month is re-registered in place with
        dataclasses.replace (ArenaRegistry.replace_spec keeps its price);
        the pricers read the carry live, so the curve re-prices next tick.
        """
        root = str(event.symbol or "")
        new = float(event.new_carry)
        changed: dict[str, float] = {}
        for month in (1, 2):
            sym = commodities.month_symbol(root, month)
            spec = self.registry.spec_for(sym)
            if not commodities.is_commodity(spec):
                continue
            changed[sym] = float(spec.params.get("carry", 0.0))
            if changed[sym] != new:
                self.registry.replace_spec(commodities.with_carry(spec, new))
            self.specs.refresh(sym)
            rec = self.listed_instruments.get(sym)
            if rec is not None:
                rec["spec"] = self.specs[sym].to_dict()
        if not changed:
            logger.warning("CALENDAR carry_shift: %s has no listed contracts", root)
            return
        before = next(iter(changed.values()))
        logger.info("CALENDAR carry_shift %s %+.3f → %+.3f", root, before, new)
        await self._send_security_defs([s for s in changed if s in self.books])
        await self._broadcast(SessionEvent(
            event="CALENDAR_EVENT",
            message=(f"Carry shift: {root} carry {before * 100:+.1f}% → "
                     f"{new * 100:+.1f}% a year "
                     f"({'contango' if new > 0 else 'backwardation' if new < 0 else 'flat'})"),
            data={"kind": CARRY_SHIFT, "symbol": root, "carry_before": before,
                  "carry_after": new, "affected": list(changed),
                  "tick": self.tick},
        ))

    def _ramp_engine(self, symbol: str) -> PriceEngine | None:
        """The engine a calendar ramp drives: a listed symbol's, or an
        unlisted series' (M9 `<root>_SPOT`)."""
        engine = self.price_engines.get(symbol)
        if engine is None and self.series_engines:
            engine = self.series_engines.get(symbol)
        return engine

    def _flash_eligible(self, sym: str, pct: float) -> bool:
        """May a flash of `pct` fire on `sym` right now?

        Never on a future (marked from its index), a halted name, or one a
        news ramp is already driving (the flash would cancel the news). With
        circuit breakers on, also never when the move already made over the
        velocity window plus the flash would come within
        FLASH_VELOCITY_HEADROOM of the halt threshold, and never a down
        flash that would trip the short-sale rule: a flash is a short
        mispricing to capture, not a halt or SSR trigger.
        """
        engine = self.price_engines.get(sym)
        if engine is None or sym not in self.books or config.is_future(sym):
            return False
        if self.calendar.has_ramp(sym) or self.circuit_breaker.is_halted(sym):
            return False
        if config.CIRCUIT_BREAKERS_ENABLED:
            hist = engine.price_history
            window = config.VELOCITY_WINDOW_SEC
            if len(hist) >= window and hist[-window] > 0:
                moved = abs(engine.market_price - hist[-window]) / hist[-window]
            else:
                moved = 0.0
            if (moved + abs(pct)
                    >= config.FLASH_VELOCITY_HEADROOM * config.VELOCITY_HALT_PCT):
                return False
        if (pct < 0 and config.SSR_TRIGGER_PCT > 0 and sym not in self.ssr_active
                and engine.session_return() + pct <= -config.SSR_TRIGGER_PCT):
            return False
        return True

    async def _fire_flash(self, event) -> None:
        """Fire an unannounced flash: a one-tick jump of `pct` that walks back
        to the pre-flash fair value over `revert_ticks` ticks.

        The symbol is the event's own, else one picked (with the event's
        pre-drawn `pick`) from those eligible right now, so a series never
        lands on a halted or mid-news name. A FLASH session event goes to
        everyone as it happens — the only public trace of the flash — so the
        recording timestamps it for graders measuring reaction time.
        """
        pct = event.resolve()
        if event.symbol:
            pool = [event.symbol]
        else:
            pool = sorted(event.symbols or self.books.keys())
        candidates = [s for s in pool if self._flash_eligible(s, pct)]
        if not candidates:
            logger.info("FLASH @t%d skipped: no eligible symbol in %s",
                        event.tick, ",".join(pool) or "-")
            return
        pick = event.pick if event.pick is not None else random.random()
        sym = candidates[min(len(candidates) - 1, int(pick * len(candidates)))]
        engine = self.price_engines[sym]
        start = engine.fair_value
        self.calendar.start_flash(sym, start, pct, event.revert_ticks,
                                  label=f"flash@{event.tick}")
        logger.info("FLASH %s %+.2f%% reverting over %d ticks (t%d)",
                    sym, pct * 100, event.revert_ticks, self.tick)
        await self._broadcast(SessionEvent(
            event="FLASH",
            message=(f"Flash: {sym} {pct * 100:+.2f}%, reverting over "
                     f"{event.revert_ticks} ticks"),
            data={
                "symbol": sym,
                "pct": round(pct, 6),
                "revert_ticks": int(event.revert_ticks),
                "tick": self.tick,
                "session_tick": event.tick,
                "start_price": round(start, 4),
            },
        ))

    async def _fire_headline(self, event, session_tick: int) -> None:
        """Print one headline of the week-10 news tape (exchange/headlines.py).

        Everyone gets the TEXT now, as a NEWS session event — never announced
        ahead, never in the CALENDAR stream. The hidden part (tone, delay and
        the signed move) goes to the session recording only, as an aux
        "news_label" record for the grader (scripts/live_readiness.py
        sentiment_reaction); it is never broadcast. The move itself is queued
        for `delay` ticks later (_apply_news_move).
        """
        sym = event.symbol
        if not sym or sym not in self.books or sym not in self.price_engines:
            logger.info("NEWS @t%d skipped: %s is not listed here",
                        event.tick, sym or "-")
            return
        logger.info("NEWS %s %s (t%d)", event.news_id, sym, self.tick)
        await self._broadcast(SessionEvent(
            event="NEWS",
            message=event.headline,
            data={
                "symbol": sym,
                "headline": event.headline,
                "source": event.source,
                "tick": self.tick,
                "id": event.news_id,
            },
        ))
        self._record_aux(type="news_label", id=event.news_id, tick=self.tick,
                         symbol=sym, tone=event.tone, delay=int(event.delay),
                         pct=round(float(event.preset_pct or 0.0), 6),
                         venue=int(config.PORT))
        self.calendar.schedule_news_move(event, session_tick)

    def _apply_news_move(self, event) -> None:
        """A headline's delay ran out: walk the symbol's fair value by the
        pre-drawn move, through a news Ramp with the spec's own shape, labelled
        with the headline id. A flash still reverting on the name is
        superseded from its PRE-flash level, so the news is measured from the
        real price, not the dislocated one. No session event is sent: the move
        is visible in the book like any other."""
        sym = event.symbol
        pct = float(event.preset_pct or 0.0)
        engine = self.price_engines.get(sym)
        if not pct or engine is None or sym not in self.books:
            return
        start = engine.fair_value
        for ramp in self.calendar.ramps:
            if ramp.symbol == sym and ramp.kind == FLASH:
                start = ramp.start_price
        ramp_ticks, settle_ticks, overshoot = (event.news_ramp
                                               or (None, None, None))
        self.calendar.start_ramp(sym, start, pct, label=event.news_id,
                                 ramp_ticks=ramp_ticks,
                                 settle_ticks=settle_ticks,
                                 overshoot=overshoot)
        logger.info("NEWS move %s %s %+.2f%% (t%d)", event.news_id, sym,
                    pct * 100, self.tick)

    async def _pay_dividend(self, event) -> None:
        """Settle a dividend in cash and drop the price ex-dividend.

        Longs receive `amount_per_share`; shorts PAY it, because a borrowed
        share still owes its dividend. The fair value drops by the same amount
        so the dividend is not a free arbitrage for anyone who buys the tick
        before — the ex-dividend adjustment is the whole lesson.
        """
        sym = event.symbol
        amount = float(event.amount_per_share)
        if not sym or sym not in self.books or amount <= 0:
            return

        if self.etfs.active:                 # M22: the funds holding it are paid
            self.etfs.on_dividend(sym, amount)
        paid = 0.0
        for p in list(self.portfolios.values()):
            qty = p.positions.get(sym, 0)
            if not qty or p.role == "observer":
                continue
            cash = qty * amount
            p.cash += cash
            paid += cash
            ws = self.clients.get(p.team_id)
            if ws:
                await self._send(ws, p.to_message(self.ref_prices, self.specs))

        engine = self.price_engines.get(sym)
        if engine:
            engine.update_fair_value(max(0.01, engine.fair_value - amount))
            self.ref_prices[sym] = engine.market_price
            self.registry.prices[sym] = engine.fair_value
            if sym in self.registry.securities:
                self.registry.securities[sym]["current_price"] = engine.fair_value

        self.dividends_net += paid
        logger.info("DIVIDEND %s $%.2f/share  net cash to holders $%.2f",
                    sym, amount, paid)
        await self._broadcast(SessionEvent(
            event="DIVIDEND",
            message=(f"{sym} pays ${amount:.2f}/share — longs credited, "
                     f"shorts debited, price marked down ex-dividend"),
            data={"symbol": sym, "amount_per_share": amount,
                  "net_paid": round(paid, 2), "tick": self.tick},
        ))

    def day_index(self) -> int:
        """Index of the current trading day on the day clock (M10 §10.1).

        day_offset + session ticks // TICKS_PER_DAY while a scored block is
        open; frozen at day_offset in open play and between sessions. See
        exchange/day_clock.py.
        """
        return day_clock.day_index(self)

    async def _apply_carry_and_maintenance(self) -> None:
        """Once per tick: charge financing costs, then liquidate any team
        whose conservatively-marked net worth is below maintenance."""
        # Carry costs: margin interest on borrowed cash, borrow fees on shorts.
        # Idle cash earns interest — the hurdle rate a strategy must beat.
        #
        # Financing accrues ONLY in a scored week. The per-tick rates are
        # sized for a one-hour block (0.000002/tick ≈ 0.7% a session), but
        # the hosted venue ticks around the clock in open play: at that rate
        # idle cash compounded 18.9% a DAY and had grown five-fold by the
        # second graded block, by registration date (found 2026-10-09).
        # Open play is unscored, so it carries no financing either way; the
        # maintenance check below still runs every tick.
        accrue = self.scenario.week > 0 and self.scenario.scoring_counts
        # Rates weeks (M10 §10.6): the rates come off the live curve; every
        # other week keeps the legacy constants (exchange/financing.py).
        fin = financing.curve_rates(self) if accrue else None
        cash_rate = fin.cash if fin else config.CASH_INTEREST_PER_TICK
        # M19: a bank PB client's borrowed cash pays its bank's PB rate
        # (charged by the bank engine), not MARGIN_RATE_PER_TICK.
        pb_seats = self.firms.pb_seats() if self.firms.extensions else ()
        for p in self.portfolios.values():
            if not accrue:
                break
            if p.role == "observer" or p.liquidated:
                continue
            carry = 0.0
            if config.MARGIN_ENABLED:
                # M18 §18.5: a hedge-fund seat's loan is the prime broker's —
                # FirmEngine charges its interest instead of the margin rate.
                if p.cash < 0 and not (self.firms.active
                                       and self.firms.pb_financed(p.team_id)) \
                        and p.team_id not in pb_seats:
                    carry += -p.cash * (fin.margin_for(p.team_id) if fin else
                                        config.config_for_team(
                        p.team_id, "margin_rate"))
                # Short futures owe no stock borrow — there is no share to
                # locate, only margin.
                short_mv = sum(
                    -q * self.ref_prices.get(s, 0.0) * self.specs[s].multiplier
                    for s, q in p.positions.items()
                    if q < 0 and instruments.is_inventory(self.specs[s])
                    # M24 §24.4: the special bond's short pays specialness
                    # (exchange/repo.py) instead of M10's borrow fee.
                    and not (self.repo.active and self.repo.borrow_fee_exempt(s))
                )
                if short_mv > 0:
                    carry += short_mv * (fin.borrow if fin else
                                         config.BORROW_FEE_PER_TICK)
            if config.CARRY_NETTING:
                # Net rule (CARRY_NETTING, default): interest on positive cash
                # and the carry owed are both booked from the tick's opening
                # balance. Negative cash earns nothing (it pays margin).
                interest = (p.cash * cash_rate
                            if p.cash > 0 and cash_rate > 0
                            else 0.0)
                if carry > 0:
                    p.cash -= carry
                    p.total_carry_paid += carry
                if interest > 0:
                    p.cash += interest
                    self.interest_credited += interest
            elif carry > 0:
                p.cash -= carry
                p.total_carry_paid += carry
            elif p.cash > 0 and cash_rate > 0:
                # Legacy rule (CARRY_NETTING=false): a seat that owes any
                # carry this tick earns no interest on its idle cash.
                interest = p.cash * cash_rate
                p.cash += interest
                self.interest_credited += interest

        # M19: the bank engine's pass (interest, PB margin calls and the
        # waterfall, withdrawals, capital) — before the per-seat loop.
        if self.firms.active and self.firms.extensions:
            await self.firms.maintenance_pass(accrue, fin)

        # Maintenance check: force-liquidate teams below the threshold.
        if config.LIQUIDATION_ENABLED:
            # Mark at the venue reference, NOT the team's own resting bid/ask
            # (audit C4): a 1-share self-quote could otherwise inflate marked
            # net worth and dodge the maintenance check.
            for p in list(self.portfolios.values()):
                # A zero-capital seat is NOT exempt (audit H4): its maintenance
                # threshold is just 0, so it liquidates only once net worth goes
                # negative — but it can no longer short with impunity forever.
                if p.role == "observer" or p.liquidated:
                    continue
                nw = p.net_worth(self.ref_prices, specs=self.specs)
                # House bots are the venue's own furniture: liquidating the
                # reference market maker leaves the book one-sided for every
                # student. Never force-flatten them — but say so, once, so a
                # sick house book is still visible in the log and on the wire.
                if config.is_house_bot(p.team_id):
                    if nw < p.starting_cash * config.MAINTENANCE_FRACTION:
                        await self._warn_house_below_maintenance(p, nw)
                    continue
                # Earned-leverage margin call & maintenance (opt-in). Below the
                # call ratio a one-shot warning fires; below the tighter
                # maintenance-margin ratio the team is liquidated, IN ADDITION
                # to the existing net-worth trigger below.
                if config.LEVERAGE_ENABLED:
                    mr = p.margin_ratio(self.ref_prices, specs=self.specs)
                    if mr < config.MARGIN_CALL_RATIO:
                        if not p.margin_called:
                            p.margin_called = True
                            await self._margin_call(p, mr)
                    elif p.margin_called:
                        p.margin_called = False       # recovered above the ratio
                    if mr < config.MAINTENANCE_MARGIN:
                        if self.tick < p.shield_until_tick:
                            continue
                        if await self._try_risk_shield(p, nw):
                            continue
                        await self._liquidate(p, nw)
                        continue
                if nw >= p.starting_cash * config.MAINTENANCE_FRACTION:
                    continue
                if self.tick < p.shield_until_tick:
                    continue        # inside a shield grace period
                if await self._try_risk_shield(p, nw):
                    continue
                await self._liquidate(p, nw)

    # ------------------------------------------------------------------
    # Message quotas, cancellation fees, latency tiers
    # ------------------------------------------------------------------

    def quota_for(self, team_id: str) -> float:
        """Order/cancel messages per tick for one bot (0 = unmetered).

        House bots (config.HOUSE_TEAM_IDS) get their own, much larger budget:
        the reference broker's two-sided ladder is 4 × QUOTE_LEVELS messages
        per symbol per requote, so quoting ten symbols against a student's
        20/tick quota produces nothing but RATE_LIMITED rejections and a
        book that is missing whichever symbols the MM had not reached yet.
        """
        if config.is_house_bot(team_id):
            return float(config.HOUSE_ORDER_QUOTA_PER_TICK)
        return float(config.config_for_team(team_id, "order_quota"))

    def _take_quota(self, team_id: str, n: float = 1.0) -> bool:
        """Consume one message of quota. True if within it.

        Metered at TEAM scope (audit H2): a team's bots share one message
        budget, so buying more seats does not multiply the venue's message
        allowance. Keyed by the roster team when known.
        """
        quota = self.quota_for(team_id)
        if quota <= 0:
            return True
        # A house bot is metered on its OWN id, never pooled with the roster
        # team it happens to sit in: the house MM must not spend the flow
        # bots' allowance (or a student team's, if one shares the seat).
        key = (team_id if config.is_house_bot(team_id)
               else config.team_of(team_id) or team_id)
        bucket = self.quotas.get(key)
        if bucket is None or bucket.refill != quota:
            # First message, or the quota changed (new week / quota upgrade).
            bucket = limits.bucket_for(quota)
            self.quotas[key] = bucket
        return bucket.take(n)

    def _refill_quotas(self) -> None:
        """One tick's allowance for every bot. Called from advance_tick."""
        for bucket in self.quotas.values():
            bucket.tick()

    def _charge_cancel_fee(self, team_id: str, order: Any) -> float:
        """Bill a cancellation, when the week charges for them.

        The fee goes to the venue, like every other exchange fee, and lands in
        total_fees_paid so it shows up in the team's TCA. Returns the amount
        charged (0.0 when the week does not bill cancels) so the caller can
        put it on the tape: total_fees_paid alone cannot say how much of a
        team's bill was cancel spam, which is a week-7 readiness question.
        """
        if not self.scenario.flag("cancellation_fees"):
            return 0.0
        fee = (config.CANCEL_FEE_PER_ORDER
               + config.CANCEL_FEE_PER_SHARE * max(0, order.remaining))
        if fee <= 0:
            return 0.0
        portfolio = self.portfolios.get(team_id)
        if portfolio is None:
            return 0.0
        portfolio.cash -= fee
        portfolio.total_fees_paid += fee
        self.exchange_revenue += fee
        return fee

    def latency_for(self, team_id: str | None) -> float:
        """Outbound delay in seconds for one connection (0 = immediate).

        Observers and the teacher are never delayed — the dashboard must show
        the truth as it happens.
        """
        if not team_id or not self.scenario.flag("latency_enabled"):
            return 0.0
        if team_id in self.teacher_clients:
            return 0.0
        portfolio = self.portfolios.get(team_id)
        if portfolio is None or portfolio.role == "observer":
            return 0.0
        tier_ms = config.config_for_team(team_id, "latency_ms")
        if self.regions.active:
            # M14 §14.2: distance between this venue's region and the team's.
            tier_ms += self.regions.added_latency_ms(team_id)
        return limits.latency_seconds(tier_ms)

    def position_limit_for(self, team_id: str,
                           spec: InstrumentSpec | None = None) -> int:
        """Per-symbol position cap for one bot (0 = unlimited).

        The base value is the week scenario's override or the config default;
        Phase 2 upgrades raise it for teams that bought the increase.

        With a spec, a week's `position_limits[<asset class>]` applies to that
        class instead (equities always use the base value — it IS the equity
        limit). A team's position-limit upgrade scales a class limit by the
        same factor it raises the base by. A class with no entry falls back
        to the base value, which is today's behaviour.

        House bots (config.HOUSE_TEAM_IDS, environment only) are exempt, or
        capped at HOUSE_POSITION_LIMIT_SHARES when that is positive: the
        reference market maker pinned at the student cap quotes one side.
        """
        if (config.HOUSE_POSITION_LIMIT_SHARES >= 0
                and config.is_house_bot(team_id)):
            return config.HOUSE_POSITION_LIMIT_SHARES
        limit = config.config_for_team(team_id, "position_limit")
        if spec is None:
            return limit
        cls = instruments.limit_class(spec)        # M21: the index counts as "cds"
        if cls == "equity":
            return limit
        class_limit = self.scenario.position_limit_of(cls)
        if class_limit is None:
            return limit
        base = config.POSITION_LIMIT_SHARES
        if base > 0 and limit > base:
            return int(class_limit * limit / base)
        return int(class_limit)

    def _bidask_marks(self) -> dict[str, tuple]:
        """symbol → (best_bid, best_ask) for conservative marking, or {}."""
        if not config.CONSERVATIVE_MARKS:
            return {}
        return {
            sym: (book.best_bid(), book.best_ask())
            for sym, book in self.books.items()
        }

    async def _try_risk_shield(self, portfolio: Portfolio, nw: float) -> bool:
        """Spend the team's margin-call insurance instead of liquidating.

        The `risk_shield` upgrade is a one-time policy, held per TEAM (not per
        bot): the first book of the team to breach maintenance consumes it. The
        position is left completely untouched and the team gets
        RISK_SHIELD_GRACE_TICKS to fix it themselves — without a grace period a
        waiver would buy exactly one tick, since the next maintenance check
        would find the same book and the shield would already be spent. The
        roster records "used", so a restart cannot resurrect it and the second
        margin call is real.

        Returns True when the liquidation was waived.
        """
        team = config.team_of(portfolio.team_id)
        if not team or not upgrades.shield_active(team):
            return False
        if not upgrades.consume(team, "risk_shield"):
            return False        # roster write failed — liquidate rather than
                                # silently hand out a free pass
        portfolio.shield_until_tick = self.tick + config.RISK_SHIELD_GRACE_TICKS
        logger.warning("RISK SHIELD spent by %s (%s) net_worth=%.2f",
                       team, portfolio.team_id, nw)
        await self._broadcast(SessionEvent(
            event="RISK_SHIELD",
            message=(f"{portfolio.team_id} hit maintenance margin — "
                     f"{team}'s margin-call insurance waived the liquidation. "
                     f"{config.RISK_SHIELD_GRACE_TICKS} ticks to fix it; the "
                     f"policy is now spent."),
            data={"team_id": portfolio.team_id, "team": team,
                  "net_worth": round(nw, 2),
                  "grace_ticks": config.RISK_SHIELD_GRACE_TICKS},
        ))
        ws = self.clients.get(portfolio.team_id)
        if ws:
            await self._send(ws, portfolio.to_message(self.ref_prices, self.specs))
        return True

    async def _margin_call(self, portfolio: Portfolio, mr: float) -> None:
        """One-shot margin-call warning to a team under the earned-leverage
        regime (config.LEVERAGE_ENABLED). Fires once when margin_ratio first
        drops below MARGIN_CALL_RATIO; the latch clears on recovery."""
        logger.warning("MARGIN CALL %s  margin_ratio=%.3f < %.3f",
                       portfolio.team_id, mr, config.MARGIN_CALL_RATIO)
        ev = SessionEvent(
            event="MARGIN_CALL",
            message=(
                f"Margin call: your equity covers only {mr:.0%} of gross "
                f"exposure (below {config.MARGIN_CALL_RATIO:.0%}). Reduce risk "
                f"or you will be liquidated at {config.MAINTENANCE_MARGIN:.0%}."
            ),
            data={
                "team_id": portfolio.team_id,
                "margin_ratio": round(mr, 4),
                "call_ratio": config.MARGIN_CALL_RATIO,
                "maintenance_margin": config.MAINTENANCE_MARGIN,
                "equity": round(portfolio.equity(self.ref_prices, specs=self.specs), 2),
                "gross_exposure": round(portfolio.gross_exposure(self.ref_prices, specs=self.specs), 2),
            },
        )
        ws = self.clients.get(portfolio.team_id)
        if ws:
            await self._send(ws, ev)

    async def flatten_house_inventory(self, reason: str = "") -> dict[str, dict]:
        """Close every house market maker's inventory at the reference price.

        HOUSE_FLATTEN_AT_WEEK_START runs this when a graded week is set, and
        the teacher command `flatten_house` runs it on demand. Only house ids
        (config.HOUSE_TEAM_IDS, environment only) with role "broker" are
        touched: each position is closed against the venue at the symbol's
        reference price — cash moves by qty x ref, realized P&L books the
        difference to the average cost — so there is no trade, no fee, no
        print, no market impact and nothing changes on any student's book.
        Resting quotes are left alone (the desk requotes around its new,
        flat inventory). Returns {bot: {symbol: qty closed}}.
        """
        done: dict[str, dict] = {}
        for portfolio in list(self.portfolios.values()):
            if (portfolio.role != "broker"
                    or not config.is_house_bot(portfolio.team_id)):
                continue
            closed: dict[str, int] = {}
            for sym, qty in list(portfolio.positions.items()):
                if not qty:
                    continue
                px = self.ref_prices.get(sym)
                if not px or px <= 0:
                    continue          # no mark: leave it rather than guess
                spec = self.specs[sym]
                if spec.is_margin_settled:
                    portfolio.settle_variation(spec, px)
                elif spec.multiplier == 1 and spec.currency == _VENUE_CCY:
                    portfolio.cash += qty * px
                    portfolio.realized_pnl += (
                        px - portfolio.avg_cost.get(sym, px)) * qty
                else:
                    # Multi-asset (branch-only weeks): a contract multiplier
                    # or a foreign currency closes like a liquidation does.
                    portfolio._credit(spec.currency, instruments.close_value(
                        spec, qty, portfolio.avg_cost.get(sym, px), px))
                    portfolio.realized_pnl += (
                        px - portfolio.avg_cost.get(sym, px)) * qty * spec.multiplier
                portfolio.positions[sym] = 0
                closed[sym] = int(qty)
            if not closed:
                continue
            done[portfolio.team_id] = closed
            logger.warning(
                "HOUSE FLATTEN %s (%s): %d symbol(s), %+d net shares, "
                "cash now %.2f", portfolio.team_id, reason or "teacher",
                len(closed), sum(closed.values()), portfolio.cash)
            ws = self.clients.get(portfolio.team_id)
            if ws:
                await self._send(ws, portfolio.to_message(self.ref_prices, self.specs))
        return done

    async def _warn_house_below_maintenance(self, portfolio: Portfolio,
                                            nw: float) -> None:
        """Log ONCE that an exempt house book is below maintenance.

        The exemption (config.HOUSE_TEAM_IDS) must not be silent: a house MM
        bleeding through its maintenance threshold still means something is
        wrong with the calibration (on the hosted arena it was
        BORROW_FEE_PER_TICK compounding across a multi-day open-play session),
        and the teacher should see it. Fires once per book per session.
        """
        if portfolio.house_warned:
            return
        portfolio.house_warned = True
        logger.warning(
            "house MM below maintenance — exempt  %s  net_worth=%.2f < %.2f",
            portfolio.team_id, nw,
            portfolio.starting_cash * config.MAINTENANCE_FRACTION)
        await self._broadcast(SessionEvent(
            event="HOUSE_BELOW_MAINTENANCE",
            message=(f"{portfolio.team_id} is below maintenance margin but is "
                     f"a house bot — exempt from liquidation so the book "
                     f"stays two-sided"),
            data={"team_id": portfolio.team_id, "net_worth": round(nw, 2),
                  "maintenance": round(
                      portfolio.starting_cash * config.MAINTENANCE_FRACTION, 2)},
        ))

    async def _liquidate(self, portfolio: Portfolio, nw: float) -> None:
        """Force-flatten a team below maintenance: close every position at
        market (through the mark by LIQUIDATION_PENALTY) and bar trading."""
        portfolio.liquidated = True
        self._release_primary(portfolio.team_id, "LIQUIDATION")      # M22
        if self.repo.active:              # M24: its repo borrowings default first
            self.repo.on_liquidation(portfolio.team_id)
        for sym, qty in list(portfolio.positions.items()):
            if not qty:
                continue
            if self.specs[sym].asset_class in ("repo", "fund"):
                continue        # M24: lent repo matures; fund shares are cash-like
            ref = self.ref_prices.get(sym, portfolio.avg_cost.get(sym, 0.0))
            # Longs are sold below the mark, shorts covered above it.
            px = ref * (1 - config.LIQUIDATION_PENALTY) if qty > 0 \
                 else ref * (1 + config.LIQUIDATION_PENALTY)
            spec = self.specs[sym]
            if spec.asset_class == "fx":
                # M11: closing a pair books the opposite currency legs (T+2);
                # closing a forward cash-settles its P&L.
                instruments.apply_fill(portfolio, spec,
                                       "sell" if qty > 0 else "buy", px,
                                       abs(qty), 0.0)
            elif spec.asset_class == "varswap" and self.vol_products.active:
                # M23: a variance swap closes through its exact ledger.
                instruments.apply_fill(portfolio, spec, "sell" if qty > 0 else "buy",
                                       px, abs(qty), 0.0)
                self.vol_products.book_side(portfolio, spec, -qty, px)
            elif spec.is_margin_settled:
                # Closing a future settles the variation at the penalty price;
                # there is no notional to credit.
                portfolio.settle_variation(spec, px)
            else:
                portfolio._credit(spec.currency, instruments.close_value(
                    spec, qty, portfolio.avg_cost.get(sym, px), px))   # M21: CDS
                portfolio.realized_pnl += (
                    px - portfolio.avg_cost.get(sym, px)) * qty * spec.multiplier
            portfolio.positions[sym] = 0
        # Pull the team's resting orders off every book.
        for book in self.books.values():
            book.cancel_team_orders(portfolio.team_id)
        logger.warning("LIQUIDATED %s  net_worth=%.2f < maintenance", portfolio.team_id, nw)
        await self._broadcast(SessionEvent(
            event="LIQUIDATION",
            message=(f"{portfolio.team_id} fell below maintenance margin "
                     f"and was force-liquidated"),
            data={"team_id": portfolio.team_id, "net_worth": round(nw, 2)},
        ))
        ws = self.clients.get(portfolio.team_id)
        if ws:
            await self._send(ws, portfolio.to_message(self.ref_prices, self.specs))

    def _release_primary(self, team_id: str, reason: str) -> None:
        """M22 §22.5: a forced sale sells nothing encumbered — the seat's
        queued primary requests are cancelled (and released) first."""
        if self.primary.queue:
            self.primary.cancel_for(team_id, reason)

    def _liquidate_slice(self, portfolio: Portfolio, sym: str, qty: int, *,
                         reason: str) -> float:
        """Force-close `qty` units of ONE position at market (through the mark
        by LIQUIDATION_PENALTY, like _liquidate) — the primitive behind a
        firm's forced deleveraging (M18 §18.4; M19 reuses it). Engine-side:
        no quota, no book, the account is NOT barred. Returns the base-ccy
        cash the slice raised (negative when covering a short). Taped as a
        `forced_close` aux record carrying `reason`."""
        cur = portfolio.positions.get(sym, 0)
        n = min(abs(int(qty)), abs(cur))
        if not n:
            return 0.0
        self._release_primary(portfolio.team_id, "LIQUIDATION")      # M22
        spec = self.specs[sym]
        if spec.asset_class in ("repo", "fund"):
            return 0.0          # M24: a ticket / a fund share is not sold
        if self.repo.active:              # M24: tickets it secures default first
            self.repo.before_forced_sale(portfolio.team_id, sym)
        ref = self.ref_prices.get(sym, portfolio.avg_cost.get(sym, 0.0))
        px = ref * (1 - config.LIQUIDATION_PENALTY) if cur > 0 \
            else ref * (1 + config.LIQUIDATION_PENALTY)
        before = sum(a * (fx_ledger.rate_to_base(c) if c != _VENUE_CCY else 1.0)
                     for c, a in portfolio.cash_by_ccy.items())
        instruments.apply_fill(portfolio, spec, "sell" if cur > 0 else "buy",
                               px, n, 0.0)
        if spec.asset_class == "varswap" and self.vol_products.active:
            self.vol_products.book_side(portfolio, spec, -n if cur > 0 else n, px)  # M23
        after = sum(a * (fx_ledger.rate_to_base(c) if c != _VENUE_CCY else 1.0)
                    for c, a in portfolio.cash_by_ccy.items())
        raised = after - before
        self._record_aux(type="forced_close", team_id=portfolio.team_id,
                         symbol=sym, quantity=n, side="sell" if cur > 0 else "buy",
                         price=round(px, 6), reason=reason, tick=int(self.tick),
                         cash=round(raised, 4))
        return raised

    # ------------------------------------------------------------------
    # Teacher controls (called interactively from CLI or programmatically)
    # ------------------------------------------------------------------

    async def open_session(self) -> None:
        """Open the trading session — all connected bots activate.

        Idempotent: a second START while open (or opening) is a no-op.
        With OPENING_AUCTION_TICKS > 0, START first enters a pre-open:
        limit orders rest without matching, indicative price/imbalance
        broadcasts each tick, then one single-price cross opens the market.
        """
        if self.session_open or self.auction_phase:
            logger.info("open_session ignored — session already open/opening")
            return
        if config.OPENING_AUCTION_TICKS > 0:
            self.auction_phase = "preopen"
            self.auction_ticks_left = config.OPENING_AUCTION_TICKS
            for book in self.books.values():
                book.auction_mode = True
            # Shares are granted at the PRE-open: the opening auction only
            # means something if participants have inventory to sell into it.
            await self._grant_starting_shares()
            logger.info("━━━  PRE-OPEN  ━━━  opening cross in %d ticks",
                        self.auction_ticks_left)
            await self._broadcast(SessionEvent(
                event="SESSION_PREOPEN",
                message=(f"Pre-open: limit orders only — the opening "
                         f"auction crosses in {self.auction_ticks_left} "
                         f"ticks"),
                data={"symbols": list(self.books.keys()),
                      "ticks": self.auction_ticks_left},
            ))
            return
        await self._complete_open()

    async def _grant_starting_shares(self) -> None:
        """Give every trading participant the session's starting shares.

        Runs at most once per session, whichever path (pre-open or direct
        open) reaches it first. Observers never trade — granting them
        shares only distorts the visible share supply.
        """
        if self._session_granted:
            return
        self._session_granted = True
        if config.STARTING_SHARES_PER_SYMBOL <= 0:
            return
        granted = 0
        for portfolio in list(self.portfolios.values()):
            if portfolio.role == "observer":
                continue
            # Grant is divided across the team's seats (audit H1), so seat
            # count no longer multiplies free inventory.
            n = config.starting_shares_for_bot(portfolio.team_id)
            if n <= 0:
                continue
            for sym in self.books:
                # Futures are contracts and coins are bought, not issued.
                if not self.specs[sym].grants_starting_inventory:
                    continue
                portfolio.positions[sym] = portfolio.positions.get(sym, 0) + n
                if sym not in portfolio.avg_cost:
                    portfolio.avg_cost[sym] = self.ref_prices.get(sym, 0.0)
                # NOT ledgered in midsession_grants: the open grant precedes
                # _capture_sod, so start-of-day positions already include it.
            granted += 1
            ws = self.clients.get(portfolio.team_id)
            if ws:
                await self._send(ws, portfolio.to_message(self.ref_prices, self.specs))
        logger.info("Starting shares distributed (per-team divided) to %d participants",
                    granted)

    async def _run_opening_cross(self) -> None:
        """Cross every book at its clearing price, then open the market."""
        results: dict[str, dict] = {}
        for sym, book in list(self.books.items()):
            book.auction_mode = False
            trades = book.auction_execute()
            if trades:
                results[sym] = {"price": trades[-1].price,
                                "volume": sum(t.quantity for t in trades)}
            for trade in trades:
                await self._process_trade(trade)
        self.auction_phase = None
        if results:
            logger.info("OPENING CROSS  %s",
                        "  ".join(f"{s} {r['volume']}@{r['price']:.2f}"
                                  for s, r in results.items()))
        await self._complete_open()
        await self._broadcast(SessionEvent(
            event="AUCTION_RESULT",
            message="Opening auction complete — continuous trading begins",
            data={"phase": "open", "symbols": results},
        ))

    async def _run_closing_cross(self) -> None:
        """Cross every book once, then finish the deferred close."""
        results: dict[str, dict] = {}
        for sym, book in list(self.books.items()):
            book.auction_mode = False
            trades = book.auction_execute()
            if trades:
                results[sym] = {"price": trades[-1].price,
                                "volume": sum(t.quantity for t in trades)}
            for trade in trades:
                await self._process_trade(trade)
        if results:
            logger.info("CLOSING CROSS  %s",
                        "  ".join(f"{s} {r['volume']}@{r['price']:.2f}"
                                  for s, r in results.items()))
        await self._broadcast(SessionEvent(
            event="AUCTION_RESULT",
            message="Closing auction complete",
            data={"phase": "close", "symbols": results},
        ))
        # auction_phase is still "preclose" here ON PURPOSE: close_session
        # only opens the pre-close window when the phase is None, so this
        # call falls through to the real close (which resets the phase).
        await self.close_session(persist=self._pending_close_persist)

    async def _complete_open(self) -> None:
        self.session_open = True
        self.session_open_tick = self.tick
        self.ssr_active.clear()       # a new day clears the short-sale rule
        self._last_season_save = time.time()
        # Opening a session while a week scenario is live names the tape after
        # the week, so a block opened by SESSION_OPEN and one opened by
        # set_week land in the same place for the checker.
        self._start_recording(week=self.scenario.week or None)
        for engine in self.price_engines.values():
            engine.session_open = engine.market_price
        self.regions.on_open()          # M14: hold the regions not yet trading
        self.world.on_open()            # M16: fresh Connect quota (no-op when off)

        await self._grant_starting_shares()

        # First snapshot of the session: the baseline every season return is
        # measured from (taken after the share grant, so the free inventory
        # is not counted as profit).
        self.snapshot_equity(force=True)
        self._capture_sod()

        # Publish the week's calendar. Timing is announced up front; direction
        # is resolved only when each event fires.
        self.calendar.reset()
        await self._announce_calendar()

        # IPOs this week. Issuance is primary-market business: every venue
        # loads the same scenario, so without a gate each student venue
        # would independently book, price and mint the same deal — a bot on
        # two venues would be allocated (and pay) twice. The primary runs
        # the full lifecycle; a secondary venue tracks the deal silently
        # and simply LISTS the security at list-tick (no book, no shares,
        # no cash) so the name trades everywhere — arbitrage, not the
        # issuer, keeps the venues' prints coherent.
        self.ipos = {}
        self.ipo_issuance = config.is_primary_venue()
        for ev in self.scenario.events:
            if ev.get("kind") != "ipo":
                continue
            if ev.get("deal_kind", "equity") != "equity":
                continue           # M25: a convertible bookbuild (exchange/hybrids.py)
            deal = ipo_mod.IPOOffering.from_event(ev)
            if deal is None or deal.symbol in self.books:
                continue           # already listed in an earlier session
            if deal.symbol in self.listed_ipos:
                continue           # done in a prior season session (durable)
            self.ipos[deal.symbol] = deal
            if not self.ipo_issuance:
                logger.info("IPO %s: secondary venue — will list at t%d "
                            "without issuance", deal.symbol, deal.list_tick)
                continue
            logger.info("IPO ANNOUNCED  %s (%s): %d shares, "
                        "$%.2f–%.2f, book t%d–t%d, lists t%d",
                        deal.symbol, deal.name, deal.shares, deal.range_lo,
                        deal.range_hi, deal.open_tick, deal.close_tick,
                        deal.list_tick)
            await self._broadcast(SessionEvent(
                event="IPO_ANNOUNCE",
                message=(f"IPO: {deal.name} ({deal.symbol}) — "
                         f"{deal.shares:,} shares at "
                         f"${deal.range_lo:.2f}–{deal.range_hi:.2f}; book "
                         f"opens t{deal.open_tick}, lists t{deal.list_tick}"),
                data=deal.to_public(),
            ))

        # M13: the week's ABS deal tranches go on the same bookbuild.
        await self.securitized.announce_new_issues()
        # M25: the week's convertible bookbuilds (no-op when off).
        await self.hybrids.announce_new_issues()

        logger.info("━━━  SESSION OPEN  ━━━  week %d (%s)",
                    self.scenario.week, self.scenario.label)
        await self._broadcast(SessionEvent(
            event="SESSION_OPEN",
            message="Trading session is now OPEN. Bots activate!",
            data={"symbols": list(self.books.keys()), "tick": self.tick,
                  "starting_shares": config.STARTING_SHARES_PER_SYMBOL,
                  "week": self.scenario.week,
                  "scenario": self.scenario.to_dict()},
        ))

    def _capture_sod(self) -> None:
        """Freeze the start-of-day baseline the EOD reconciliation diffs against.

        Taken at the completed open — AFTER the share grant — so the day's
        report attributes only what the day itself did.
        """
        self.midsession_grants = {}
        self.sod = {}
        for bot, pf in self.portfolios.items():
            if pf.role == "observer":
                continue
            st = self.part_stats[bot]
            self.sod[bot] = {
                "positions": dict(pf.positions),
                "cash": pf.cash,
                "net_worth": pf.net_worth(self.ref_prices, specs=self.specs),
                "realized": pf.realized_pnl,
                "fees": pf.total_fees_paid,
                "rebates": pf.total_rebates_earned,
                "carry": pf.total_carry_paid,
                "shares_bought": st["shares_bought"],
                "shares_sold": st["shares_sold"],
                "volume": st["volume"],
                "trade_count": st["trade_count"],
            }
        self.sod_market_shares = sum(
            b._total_volume for b in self.books.values())
        self.sod_money = {
            "dividends_net": self.dividends_net,
            "interest_credited": self.interest_credited,
            "seat_debits": self.seat_debits,
            "exchange_revenue": self.exchange_revenue,
            "ipo_proceeds": self.ipo_proceeds,
        }
        self.sod_ipo_issued = dict(self.ipo_issued)

    async def _write_eod_report(self) -> None:
        """The end-of-day reconciliation: positions, flows, P&L, identities.

        Three identities must hold, or the engine minted/destroyed something:

          1. Σ shares bought = Σ shares sold = market volume — every share
             bought was sold by someone, and the venue counted each print once.
          2. Σ EOD positions − Σ SOD positions = mid-session grants plus
             IPO issuance, per symbol — trades only MOVE inventory; only
             grants and primary-market allocations create it.
          3. Per team: ΔNW = Δrealized + Δunrealized − Δfees + Δrebates
             − Δcarry + other cash flows (dividends/interest/variation) —
             reported per team so an attribution gap is visible.
        """
        rows = []
        tot_bought = tot_sold = 0
        sod_pos_by_sym: dict[str, int] = {}
        eod_pos_by_sym: dict[str, int] = {}
        for bot, pf in self.portfolios.items():
            if pf.role == "observer":
                continue
            base = self.sod.get(bot) or {
                "positions": {}, "cash": pf.starting_cash, "net_worth":
                pf.starting_cash, "realized": 0.0, "fees": 0.0,
                "rebates": 0.0, "carry": 0.0, "shares_bought": 0,
                "shares_sold": 0, "volume": 0.0, "trade_count": 0}
            st = self.part_stats[bot]
            bought = st["shares_bought"] - base["shares_bought"]
            sold = st["shares_sold"] - base["shares_sold"]
            tot_bought += bought
            tot_sold += sold
            for sym, q in base["positions"].items():
                sod_pos_by_sym[sym] = sod_pos_by_sym.get(sym, 0) + q
            for sym, q in pf.positions.items():
                eod_pos_by_sym[sym] = eod_pos_by_sym.get(sym, 0) + q
            eod_nw = pf.net_worth(self.ref_prices, specs=self.specs)
            rows.append({
                "bot": bot, "role": pf.role,
                "sod_positions": {k: v for k, v in
                                  base["positions"].items() if v},
                "eod_positions": {k: v for k, v in pf.positions.items() if v},
                "shares_bought": bought, "shares_sold": sold,
                "share_volume": bought + sold,
                "notional_volume": round(st["volume"] - base["volume"], 2),
                "trades": st["trade_count"] - base["trade_count"],
                "sod_net_worth": round(base["net_worth"], 2),
                "eod_net_worth": round(eod_nw, 2),
                "day_pnl": round(eod_nw - base["net_worth"], 2),
                "realized_delta": round(pf.realized_pnl - base["realized"], 2),
                "eod_unrealized": round(pf.unrealized_pnl(self.ref_prices, specs=self.specs), 2),
                "fees_delta": round(pf.total_fees_paid - base["fees"], 2),
                "rebates_delta": round(
                    pf.total_rebates_earned - base["rebates"], 2),
                "carry_delta": round(pf.total_carry_paid - base["carry"], 2),
            })
        rows.sort(key=lambda r: -r["day_pnl"])

        market_shares = sum(
            b._total_volume for b in self.books.values()) - self.sod_market_shares

        # Identity 1: buys = sells = the venue's own count of shares printed.
        volume_ok = (tot_bought == tot_sold == market_shares)
        # Identity 2: inventory is conserved up to mid-session grants.
        symbols = set(sod_pos_by_sym) | set(eod_pos_by_sym)
        pos_breaks = {}
        for sym in symbols:
            issued = (self.ipo_issued.get(sym, 0)
                      - getattr(self, "sod_ipo_issued", {}).get(sym, 0))
            drift = (eod_pos_by_sym.get(sym, 0) - sod_pos_by_sym.get(sym, 0)
                     - self.midsession_grants.get(sym, 0) - issued)
            if drift:
                pos_breaks[sym] = drift
        # Identity 3: money conservation. Every dollar of team-cash change
        # is explained by named flows; anything else was minted or burned.
        money_base = getattr(self, "sod_money", None) or {
            "dividends_net": 0.0, "interest_credited": 0.0,
            "seat_debits": 0.0, "exchange_revenue": 0.0,
            "ipo_proceeds": 0.0}
        money_base.setdefault("ipo_proceeds", 0.0)
        cash_delta = 0.0
        carry_delta = 0.0
        for bot, pf in self.portfolios.items():
            if pf.role == "observer":
                continue
            base = self.sod.get(bot)
            if base is None:
                # Bot funded mid-session: its funding is not a day flow —
                # diff against its own funded starting cash.
                cash_delta += pf.cash - pf.starting_cash
                carry_delta += pf.total_carry_paid
            else:
                cash_delta += pf.cash - base["cash"]
                carry_delta += pf.total_carry_paid - base["carry"]
        explained = (
            (money_base["exchange_revenue"] - self.exchange_revenue)  # fees out
            + (self.dividends_net - money_base["dividends_net"])
            + (self.interest_credited - money_base["interest_credited"])
            - carry_delta
            - (self.seat_debits - money_base["seat_debits"])
            - (self.ipo_proceeds - money_base["ipo_proceeds"]))
        cash_gap = round(cash_delta - explained, 2)
        cash_ok = abs(cash_gap) <= 0.01 * max(1, len(rows))

        checks = {
            "cash_conservation": {
                "ok": cash_ok,
                "sum_team_cash_delta": round(cash_delta, 2),
                "explained_by_flows": round(explained, 2),
                "unexplained_gap": cash_gap,
                "flows": {
                    "fees_to_venue": round(
                        self.exchange_revenue
                        - money_base["exchange_revenue"], 2),
                    "dividends_net": round(
                        self.dividends_net - money_base["dividends_net"], 2),
                    "interest_credited": round(
                        self.interest_credited
                        - money_base["interest_credited"], 2),
                    "carry_burned": round(carry_delta, 2),
                    "seat_capital_in_flight": round(
                        self.seat_debits - money_base["seat_debits"], 2),
                    "ipo_proceeds_to_issuer": round(
                        self.ipo_proceeds - money_base["ipo_proceeds"], 2),
                },
            },
            "volume_identity": {
                "ok": volume_ok,
                "sum_shares_bought": tot_bought,
                "sum_shares_sold": tot_sold,
                "exchange_market_volume": market_shares,
            },
            "position_conservation": {
                "ok": not pos_breaks,
                "midsession_grants": dict(self.midsession_grants),
                "ipo_issued": {k: v - getattr(self, "sod_ipo_issued", {})
                               .get(k, 0) for k, v in self.ipo_issued.items()
                               if v - getattr(self, "sod_ipo_issued", {})
                               .get(k, 0)},
                "breaks": pos_breaks,     # symbol → unexplained share drift
            },
        }
        report = {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "week": self.scenario.week,
            "label": self.scenario.label,
            "tick": self.tick,
            "trades": self.trade_count,
            "checks": checks,
            "teams": rows,
        }

        # REPORTS_DIR so containers can point at the mounted volume; the
        # port in the name so venues closing in the same second (multi-venue
        # weeks) never interleave writes into one corrupt file.
        out_dir = pathlib.Path(
            os.environ.get("REPORTS_DIR", str(pathlib.Path("data") / "reports")))
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = f"{time.strftime('%Y%m%d_%H%M%S')}_p{config.PORT}"
        (out_dir / f"eod_{stamp}.json").write_text(
            json.dumps(report, indent=2) + "\n")

        status = ("PASS" if volume_ok and not pos_breaks and cash_ok
                  else "FAIL")
        logger.info(
            "EOD RECON %s  bought=%d sold=%d market=%d  pos_breaks=%s  "
            "cash_gap=$%.2f  → %s",
            status, tot_bought, tot_sold, market_shares,
            pos_breaks or "none", cash_gap, out_dir / f"eod_{stamp}.json")
        for teacher in list(self.teacher_clients):
            tws = self.clients.get(teacher)
            if tws:
                await self._send(tws, SessionEvent(
                    event="EOD_REPORT",
                    message=(f"EOD reconciliation {status}: "
                             f"{tot_bought} bought = {tot_sold} sold = "
                             f"{market_shares} printed"),
                    data={"checks": checks, "teams": rows[:20]},
                ))

    async def teacher_announce_ipo(self, params: dict) -> tuple[bool, str]:
        """Launch an ad-hoc deal mid-session (teacher command).

        Ticks are relative to session open, the same clock the scenario
        events use — a window already in the past simply opens on the next
        tick. Primary venue only, like every other issuance path.
        """
        if not self.session_open:
            return False, "no session open"
        if not config.is_primary_venue():
            return False, "IPOs are announced at the primary venue only"
        deal = ipo_mod.IPOOffering.from_event(
            {"symbol": params.get("symbol"),
             "name": params.get("name", params.get("symbol")),
             "shares": params.get("shares"),
             "offer_range": [params.get("range_lo"), params.get("range_hi")],
             "window": [params.get("open_tick"), params.get("close_tick")],
             "tick": params.get("list_tick")})
        if deal is None:
            return False, ("params required: symbol, shares, range_lo, "
                           "range_hi, open_tick, close_tick, list_tick")
        if (deal.shares <= 0 or deal.range_lo <= 0
                or deal.range_hi < deal.range_lo
                or not deal.open_tick < deal.close_tick <= deal.list_tick):
            return False, "shares/range/window make no sense"
        if (deal.symbol in self.books or deal.symbol in self.ipos
                or deal.symbol in self.listed_ipos):
            return False, f"{deal.symbol} already exists or already dealt"
        self.ipos[deal.symbol] = deal
        logger.info("IPO ANNOUNCED (teacher)  %s: %d shares, $%.2f–%.2f",
                    deal.symbol, deal.shares, deal.range_lo, deal.range_hi)
        await self._broadcast(SessionEvent(
            event="IPO_ANNOUNCE",
            message=(f"IPO: {deal.name} ({deal.symbol}) — "
                     f"{deal.shares:,} shares at "
                     f"${deal.range_lo:.2f}–{deal.range_hi:.2f}; book "
                     f"opens t{deal.open_tick}, lists t{deal.list_tick}"),
            data=deal.to_public(),
        ))
        return True, f"{deal.symbol} announced"

    async def teacher_cancel_ipo(self, symbol: str) -> tuple[bool, str]:
        """Pull a deal (teacher command). Only before pricing — once cash
        has moved the deal is history, not an intention."""
        deal = self.ipos.get(symbol)
        if deal is None:
            return False, f"no live IPO for {symbol!r}"
        if deal.state not in ("announced", "open"):
            return False, (f"{symbol} is already {deal.state} — "
                           f"cash has moved, cannot cancel")
        del self.ipos[symbol]
        logger.info("IPO CANCELLED  %s (was %s)", symbol, deal.state)
        await self._broadcast(SessionEvent(
            event="IPO_CANCELLED",
            message=f"The {deal.name} ({symbol}) offering has been withdrawn.",
            data=dict(deal.to_public(), state="cancelled"),
        ))
        return True, f"{symbol} cancelled"

    async def _advance_ipos(self) -> None:
        rel = self.tick - self.session_open_tick
        if not getattr(self, "ipo_issuance", True):
            # Secondary venue: no book, no allocation, no minting — just
            # list the name at list-tick so it trades here too. The listing
            # anchor is the range midpoint; the primary's print and the
            # arbitrageurs converge the venues within a few ticks.
            for deal in list(self.ipos.values()):
                if deal.state != "listed" and rel >= deal.list_tick:
                    deal.offer_price = round(
                        (deal.range_lo + deal.range_hi) / 2, 2)
                    await self._list_ipo(deal)
            return
        for deal in list(self.ipos.values()):
            if deal.state == "announced" and rel >= deal.open_tick:
                deal.state = "open"
                logger.info("IPO BOOK OPEN  %s until t%d",
                            deal.symbol, deal.close_tick)
                await self._broadcast(SessionEvent(
                    event="IPO_OPEN",
                    message=(f"{deal.symbol} book is OPEN — subscribe with "
                             f"quantity and max price "
                             f"(${deal.range_lo:.2f}–{deal.range_hi:.2f}) "
                             f"before t{deal.close_tick}"),
                    data=deal.to_public(),
                ))
                if deal.anchors:
                    await self._offer_anchors(deal)          # M20 §20.6
            elif deal.state == "open" and rel >= deal.close_tick:
                await self._price_ipo(deal)
            elif deal.state == "priced" and rel >= deal.list_tick:
                await self._list_ipo(deal)

    async def _offer_anchors(self, deal) -> None:
        """M20 §20.6: each anchor named by the selling fund gets a private
        IPO_ANCHOR_OFFER (arena.Trader.on_ipo sees data.anchor = true); it
        accepts with IPOSubscribe(anchor=True) while the book is open."""
        for bot, (shares, days) in deal.anchors.items():
            ws = self.clients.get(bot)
            if ws is None:
                continue
            await self._send(ws, SessionEvent(
                event="IPO_ANCHOR_OFFER",
                message=(f"Anchor offer: {shares:,} {deal.symbol} at the offer "
                         f"price, filled first and in full, locked {days:g} "
                         f"days after listing — accept before t{deal.close_tick}"),
                data={**deal.to_public(), "anchor": True, "anchor_shares": shares,
                      "lockup_days": days,
                      "selling_holder": deal.selling_holder}))

    async def _price_ipo(self, deal) -> None:
        """Close the book: price, allocate pro-rata, debit the cash."""
        if deal.kind == "note":                 # M26: no issuer self-purchase
            sn_ext = self.firms.ext.get("structured")
            if sn_ext is not None:
                sn_ext.before_price(deal)
        deal.price_and_allocate(
            lambda bot: self.portfolios[bot].cash
            if bot in self.portfolios else 0.0)
        offer = deal.offer_price
        placed = 0
        for bot, qty in list(deal.allocations.items()):
            pf = self.portfolios.get(bot)
            if pf is None:
                continue
            cost = qty * offer * deal.unit_value     # M13: 10 per tranche unit
            pf.cash -= cost
            pf.positions[deal.symbol] = (
                pf.positions.get(deal.symbol, 0) + qty)
            pf.avg_cost[deal.symbol] = offer
            self.ipo_proceeds += cost
            self.ipo_allocations[bot] = (
                self.ipo_allocations.get(bot, 0) + qty)
            placed += qty
            ws = self.clients.get(bot)
            if ws:
                await self._send(ws, pf.to_message(self.ref_prices, self.specs))
        self.ipo_issued[deal.symbol] = (
            self.ipo_issued.get(deal.symbol, 0) + placed)
        if deal.selling_holder:
            # M20 §20.6: the secondary shares' proceeds go to the selling
            # fund's treasury, not to the issuer.
            sold = min(int(deal.secondary_shares), placed)
            cash = sold * offer * deal.unit_value
            self.ipo_proceeds -= cash
            # M26: a note's issuing bank (kind "note") is its selling holder.
            ext = self.firms.ext.get("structured" if deal.kind == "note"
                                     else "private_capital")
            if ext is not None:
                ext.on_ipo_priced(deal, sold, cash)
        # Durable from the moment money moves: cash and positions are
        # committed above, so a restart between pricing and listing must
        # still restore the security (and must never re-run the deal).
        # M13: a deal tranche is durable through the deal state instead
        # (listed_ipos re-lists as an equity).
        if deal.kind == "convertible":
            self.hybrids.on_priced(deal)                  # M25 §25.5
        elif deal.kind == "note":
            pass                  # M26: durable through the structured engine
        elif deal.kind != "equity":
            self.securitized.on_priced(deal)
        else:
            self.listed_ipos[deal.symbol] = {
                "name": deal.name,
                "offer_price": offer,
                "week": self.scenario.week,
                "listed": False,
            }
        subscribed = sum(q for q, _ in deal.subs.values())
        logger.info("IPO PRICED  %s at $%.2f — %d subscribed, %d placed "
                    "(%d bidders)", deal.symbol, offer, subscribed, placed,
                    len(deal.allocations))
        await self._broadcast(SessionEvent(
            event="IPO_PRICED",
            message=(f"{deal.symbol} priced at ${offer:.2f} — "
                     f"{subscribed:,} shares subscribed for "
                     f"{deal.shares:,} offered; lists t{deal.list_tick}"),
            data=deal.to_public(),
        ))

    def _register_listed_security(self, sym: str, name: str,
                                  offer: float, market_price: float,
                                  true_value: float | None = None) -> None:
        """Register an IPO'd security into the live venue.

        Shared by listing day (market starts AT the offer) and season
        restore (market resumes at the last checkpointed price). The
        fundamental is redrawn from the deterministic pop, so every process
        that ever lists `sym` agrees on where the truth sits — unless the
        deal names its true value (M20: a fund's exit lists at the company's
        model value, so the pop is the market discovering V).
        """
        if true_value is None:
            true_value = round(offer * ipo_mod.pop_factor(sym), 2)
        import plugins.securities.defaults as securities
        from plugins.instruments.spec import equity_spec
        self._list_instrument(
            equity_spec(sym, name, tick_size=config.TICK_SIZE),
            securities.make_fundamental(sym, sigma=0.7), true_value,
            "#f0abfc", market_price=market_price)

    def _list_instrument(self, spec: InstrumentSpec, price_fn: Any,
                         base_price: float, color: str,
                         market_price: float | None = None,
                         tick_order: int = 0, register: bool = True,
                         vol: float | None = None) -> None:
        """Create a live listing: registry entry, book, PriceEngine, mark.

        The one seam every runtime listing goes through — IPOs
        (_register_listed_security), scenario `instruments`, the teacher's
        `list_instrument` and the futures roll-forward. The fundamental sits
        at `base_price`; the market starts at `market_price` (default: the
        same). register=False lists a symbol another venue in this process
        already registered on the shared registry, without resetting its
        price. Announcing it (SecurityDef, LISTING) is the caller's job.
        """
        sym = spec.symbol
        if register:
            self.registry.register_instrument(
                spec, price_fn, base_price=base_price, color=color, vol=vol,
                tick_order=tick_order)
            self.registry.prices[sym] = base_price
        self.specs.refresh(sym)
        self.books[sym] = OrderBook(sym, fee_rate=config.FEE_RATE,
                                    tick_size=spec.tick_size,
                                    stp_key=self._stp_key)
        start = market_price if market_price else base_price
        engine = PriceEngine(sym, base_price)
        engine.market_price = start
        engine.session_open = start          # SSR/session-band baseline
        self.price_engines[sym] = engine
        self.ref_prices[sym] = start
        self.expired.discard(sym)
        self._internal_ref.pop(sym, None)
        self.regions.forget(sym)                     # M14 region cache

    def _ensure_series_engine(self, symbol: str) -> PriceEngine | None:
        """A PriceEngine for an unlisted series, so ramps can drive it."""
        if symbol not in self.registry.securities:
            return None
        engine = self.series_engines.get(symbol)
        if engine is None:
            px = float(self.registry.prices.get(symbol) or
                       self.registry.securities[symbol]["defn"].base_price)
            engine = PriceEngine(symbol, px)
            self.series_engines[symbol] = engine
            self.ref_prices[symbol] = px
        return engine

    def _unlist(self, symbol: str) -> None:
        """Remove a symbol's book, engine and venue-held orders (no settling)."""
        self.books.pop(symbol, None)
        self.price_engines.pop(symbol, None)
        self.stop_orders.pop(symbol, None)
        self.moc_orders.pop(symbol, None)
        self._internal_ref.pop(symbol, None)
        self.ssr_active.discard(symbol)
        self.specs.refresh(symbol)
        self.regions.forget(symbol)                  # M14 region cache

    def _security_def(self, symbol: str) -> SecurityDef | None:
        """The registry's SecurityDef for `symbol`, spec dict filled in."""
        entry = self.registry.securities.get(symbol)
        if not entry:
            return None
        defn = entry["defn"]
        if defn.instrument is None:
            defn = defn.model_copy(
                update={"instrument": self.specs[symbol].to_dict()})
        return defn

    async def _send_security_defs(self, symbols: list[str]) -> None:
        """SecurityDef for each symbol to every protocol-2 client.

        Protocol-1 clients never received SecurityDef and still do not.
        """
        targets = [(tid, ws) for tid, ws in list(self.clients.items())
                   if self.protocol.get(tid, 1) >= 2]
        if not targets:
            return
        for sym in symbols:
            defn = self._security_def(sym)
            if defn is None:
                continue
            payload = messages.dump_json(defn, 2)
            await asyncio.gather(
                *(self._send_payload(tid, ws, payload) for tid, ws in targets),
                return_exceptions=True)

    async def _announce_listing(self, symbols: list[str], source: str,
                                message: str | None = None,
                                extra: dict | None = None) -> None:
        """SecurityDef (protocol 2) + a LISTING event + first snapshots."""
        symbols = [s for s in symbols if s in self.books]
        if not symbols:
            return
        await self._send_security_defs(symbols)
        logger.warning("LISTING  %s  (%s)", ", ".join(symbols), source)
        data = {"symbols": symbols, "source": source, "tick": self.tick,
                "instruments": {s: self.specs[s].to_dict() for s in symbols}}
        if extra:
            data.update(extra)
        await self._broadcast(SessionEvent(
            event="LISTING",
            message=message or f"Now listed: {', '.join(symbols)}",
            data=data,
        ))
        for sym in symbols:
            await self._broadcast(self._make_snapshot(sym, self.books[sym]))

    async def _announce_pending_listings(self, source: str) -> None:
        """Announce whatever set_scenario listed (it is synchronous)."""
        pending, self._pending_listings = self._pending_listings, []
        await self._announce_listing(pending, source)

    def _record_listing(self, spec: InstrumentSpec, base_price: float,
                        color: str, source: str,
                        vol: float | None = None) -> None:
        """Remember a runtime listing for the season file (re-listed on boot)."""
        self.listed_instruments[spec.symbol] = {
            "spec": spec.to_dict(), "base_price": float(base_price),
            "color": color, "source": source, "vol": vol,
            "week": self.scenario.week,
        }
        self._season_dirty = True

    def _list_scenario_instruments(self, scen: Any) -> list[str]:
        """List the scenario's `instruments` (M9: the commodity shorthand).

        Only when the week enables commodities; a week without the flag
        lists nothing. Idempotent per symbol. Returns the new symbols.
        """
        new: list[str] = []
        # M11: the FX week's pairs, forwards and EUR instruments.
        if scen.instruments and scen.flag("fx_enabled"):
            new += fx_integration.ensure_registered(self, scen)
        if scen.instruments and scen.flag("commodities_enabled"):
            new += commodities.ensure_registered(self, scen)
        # M12: option chains, swaps and the week's vol surfaces.
        if (scen.flag("options_enabled") or scen.flag("swaps_enabled")
                or self.options.active):
            new += self.options.configure(scen)
        # M23: ARENA_VIX, VX1/VX2 and the variance swaps (after the surfaces).
        if scen.flag("vol_products_enabled") or self.vol_products.active:
            new += self.vol_products.configure(scen)
        # M13: MBS pools (the deal's tranches list through the bookbuild).
        if scen.instruments and scen.flag("securitized_enabled"):
            new += self.securitized.configure(scen)
        # M14: the Tokyo / London names and the ADR.
        if scen.instruments and scen.flag("regions_enabled"):
            new += regional.ensure_registered(self, scen)
        for sym in new:
            self._record_listing(self.specs[sym],
                                 self.registry.prices.get(sym, 0.0),
                                 self.registry.securities[sym]["defn"].color,
                                 "scenario")
        return new

    def _pricer_for(self, spec: InstrumentSpec, vol: float | None) -> Any:
        """A price function for a teacher- or season-listed spec.

        Commodity contracts price off their spot by carry; any other future
        with a registered underlying tracks it; everything else walks its
        own deterministic shared fundamental (like an IPO).
        """
        if commodities.is_commodity(spec):
            return commodities.make_price_fn(spec.symbol)
        if rates_integration.is_rates(spec):              # M10 bonds / ZN
            return rates_integration.make_price_fn(spec)
        if securitized.handles(spec):                     # M13 MBS / ABS
            return securitized.make_price_fn(spec.symbol)
        if credit_integration.handles(spec):              # M21 CDS / index
            return credit_integration.make_price_fn(spec.symbol)
        if etf_instruments.handles(spec):                 # M22 ETFs
            return etf_instruments.price_fn_for(spec, self.registry)
        if repo_instruments.handles(spec):                # M24 repo books
            return repo_mod.make_price_fn(spec.symbol)
        if hybrid_instruments.handles(spec):              # M25 convertibles / preferreds
            return hybrids_mod.price_fn_for(spec, self.registry)
        if regional.handles(spec):                        # M14 SONY, ADR, N225
            return regional.pricer_for(spec)
        if fx_integration.handles(spec):
            return fx_integration.pricer_for(spec)
        if (spec.asset_class in ("option", "swap", "varswap", "note")  # M12/M23/M26:
                or spec.params.get("vx")):        # priced by the venue engines
            from plugins.instruments.options_integration import identity_price_fn
            return identity_price_fn(spec.symbol)
        if spec.is_margin_settled and spec.underlying:
            und = spec.underlying
            reg = self.registry

            def track(prev_price: float, tick: int, params: dict) -> float:
                px = reg.prices.get(und)
                return px if px and px > 0 else prev_price
            return track
        import plugins.securities.defaults as securities
        return securities.make_fundamental(spec.symbol, sigma=vol or 0.3)

    @staticmethod
    def spec_from_params(raw: dict) -> InstrumentSpec:
        """An InstrumentSpec from a command/scenario dict.

        Accepts `class` or `asset_class`; InstrumentSpec fields are taken as
        fields and every other key goes into `params`. Validated. Raises
        ValueError with the reason.
        """
        import dataclasses as _dc
        from plugins.instruments.spec import validate
        fields = {f.name for f in _dc.fields(InstrumentSpec)} - {"params"}
        raw = dict(raw)
        if "asset_class" not in raw:
            raw["asset_class"] = raw.pop("class", None)
        params: dict[str, Any] = dict(raw.pop("params", None) or {})
        kwargs: dict[str, Any] = {}
        for key, value in raw.items():
            if key in fields:
                kwargs[key] = value
            else:
                params[key] = value
        if not kwargs.get("symbol") or not kwargs.get("asset_class"):
            raise ValueError("a listing needs a symbol and a class")
        kwargs.setdefault("name", kwargs["symbol"])
        if kwargs["asset_class"] == "future":
            kwargs.setdefault("settlement", "variation_margin")
        try:
            spec = InstrumentSpec(params=params, **kwargs)
        except TypeError as exc:
            raise ValueError(str(exc)) from None
        validate(spec)
        return spec

    async def teacher_list_instrument(self, params: dict) -> tuple[bool, str]:
        """Teacher command `list_instrument` (§9.5).

        params: a commodity shorthand ({"root": "CL", ...}) or a spec dict
        (symbol, class, fields, class params) plus optional base_price,
        color, vol.
        """
        params = dict(params or {})
        try:
            if "root" in params:
                commodities.validate_shorthand(params, "list_instrument")
                new = commodities.ensure_registered(
                    self, scenario_mod.Scenario(instruments=[params]))
                if not new:
                    return False, f"{params['root']} is already listed"
                for sym in new:
                    self._record_listing(
                        self.specs[sym], self.registry.prices.get(sym, 0.0),
                        self.registry.securities[sym]["defn"].color, "teacher")
                await self._announce_listing(new, "teacher")
                return True, f"listed {', '.join(new)}"
            base = params.pop("base_price", None)
            color = str(params.pop("color", "#a78bfa"))
            vol = params.pop("vol", None)
            spec = self.spec_from_params(params)
        except (ValueError, TypeError) as exc:
            return False, str(exc)
        if spec.symbol in self.books:
            return False, f"{spec.symbol} is already listed"
        if spec.underlying and base is None:
            base = self.registry.prices.get(spec.underlying)
        try:
            base = float(base)
        except (TypeError, ValueError):
            return False, "base_price (number) required"
        if base <= 0:
            return False, "base_price must be > 0"
        vol = float(vol) if vol is not None else None
        self._list_instrument(spec, self._pricer_for(spec, vol), base, color,
                              tick_order=2 if spec.underlying else 0, vol=vol)
        self._record_listing(spec, base, color, "teacher", vol=vol)
        self.options.adopt(spec)           # M12: no-op for other classes
        self.vol_products.adopt(spec)      # M23: no-op for other classes
        await self._announce_listing([spec.symbol], "teacher")
        return True, f"listed {spec.symbol}"

    async def teacher_delist(self, symbol: str,
                             force: bool = False) -> tuple[bool, str]:
        """Teacher command `delist` (§9.5).

        Refuses while any position is open unless force=True, in which case
        every position is settled at the mark exactly like an expiry.
        """
        if symbol not in self.books:
            return False, f"{symbol or '(none)'} is not listed"
        holders = [p.team_id for p in self.portfolios.values()
                   if p.positions.get(symbol)]
        if holders and not force:
            return False, (f"{symbol}: {len(holders)} open position(s) — "
                           f"send force=true to settle them at the mark")
        await self.settlement.expire(symbol, self.specs[symbol],
                                     reason="delist")
        self.expired.discard(symbol)
        self.listed_instruments.pop(symbol, None)
        if symbol in self.registry.securities:
            self.registry.unregister_security(symbol)
        self.specs.refresh(symbol)
        self._season_dirty = True
        return True, (f"delisted {symbol}"
                      + (f" — {len(holders)} position(s) settled"
                         if holders else ""))

    async def _list_ipo(self, deal) -> None:
        """Create the security, book and engine; trading starts NOW.

        The market price starts AT the offer while the fundamental sits at
        the (hidden) true value: the tick-capped engine walks the price
        toward the truth over the next minutes, and the first prints decide
        who captured the pop.
        """
        sym = deal.symbol
        offer = deal.offer_price or deal.range_lo
        if deal.kind == "convertible":
            # M25 §25.5: the convertible lists at the offer (spec fixed at pricing).
            self.hybrids.list_convertible(deal, offer)
            deal.state = "listed"
            if sym not in self.books:
                return
            await self._send_security_defs([sym])
        elif deal.kind == "note":
            # M26: a structured note lists as its own spec, at the offer.
            sn_ext = self.firms.ext.get("structured")
            if sn_ext is not None:
                sn_ext.list_note(deal, offer)
            deal.state = "listed"
            if sym not in self.books:
                return
        elif deal.kind != "equity":
            # M13: a deal tranche lists as its own spec, at the offer.
            self.securitized.list_tranche(deal, offer)
            deal.state = "listed"
            if sym not in self.books:
                return
        else:
            if deal.selling_holder and sym in self.registry.securities:
                # M20: the private series makes way for the listed equity.
                self.registry.unregister_security(sym)
                self.specs.refresh(sym)
            self._register_listed_security(sym, deal.name, offer, offer,
                                           true_value=deal.true_value)
            deal.state = "listed"
            rec = self.listed_ipos.setdefault(
                sym, {"name": deal.name, "offer_price": offer,
                      "week": self.scenario.week})
            rec["listed"] = True
            if deal.selling_holder:
                ext = self.firms.ext.get("private_capital")
                if ext is not None:
                    ext.on_ipo_listed(deal)                 # M20 §20.6
        logger.info("IPO LISTED  %s at $%.2f offer (true value hidden)",
                    sym, offer)
        await self._broadcast(SessionEvent(
            event="IPO_LISTED",
            message=(f"{sym} is now trading — offered at ${offer:.2f}. "
                     f"Where it belongs is yours to discover."),
            data=deal.to_public(),
        ))
        await self._broadcast(self._make_snapshot(sym, self.books[sym]))

    async def _handle_ipo_subscribe(
        self, ws: Any, msg: IPOSubscribe, team_id: str
    ) -> None:
        """An indication of interest — from a bot or the portal relay."""
        bot = msg.team_id
        if ws in self.teacher_ws:
            # Portal path: the dashboard verified the team token; the
            # exchange re-validates that the bot belongs to that team.
            if bot not in upgrades.team_bots(msg.team):
                await self._send(ws, SessionEvent(
                    event="IPO_SUB_RESULT",
                    message=f"{bot!r} is not one of {msg.team}'s bots",
                    data={"ok": False, "request_id": msg.request_id,
                          "error": f"{bot!r} is not one of your bots"}))
                return
        elif bot != team_id:
            await self._send(ws, ErrorMsg(
                code="TEAM_MISMATCH",
                message="team_id does not match your authenticated identity"))
            return

        deal = self.ipos.get(msg.symbol)
        self_buy = None
        if deal is not None and deal.kind == "note":       # M26 §26.3
            sn_ext = self.firms.ext.get("structured")
            self_buy = sn_ext.subscribe_check(bot, deal) if sn_ext is not None else None
        if deal is None:
            ok, detail = False, f"no IPO for {msg.symbol!r}"
        elif self_buy:
            ok, detail = False, self_buy
        elif msg.anchor:
            # M20 §20.6: an anchor's commitment, filled first and in full at
            # the offer — backed by cash at the top of the range.
            pf = self.portfolios.get(bot)
            available = pf.cash if pf is not None else config.starting_cash_for(bot)
            offered = deal.anchors.get(bot)
            qty = min(int(msg.quantity), int(offered[0])) if offered else 0
            if offered is not None and deal.range_hi * deal.unit_value * qty > available:
                ok, detail = False, (
                    f"anchor commitment of {qty} up to ${deal.range_hi:.2f} needs "
                    f"${deal.range_hi * deal.unit_value * qty:,.0f} but you have "
                    f"${available:,.0f}")
            else:
                ok, detail = deal.subscribe_anchor(bot, msg.quantity)
        else:
            px = msg.max_price if msg.max_price > 0 else deal.range_hi
            # Size cap + collateral (audit C8). Uncapped/uncollateralized, one
            # line of student code could bid millions to corner the pro-rata
            # book, or bid huge with no cash to force the clearing price to the
            # top and void the deal for everyone. Cap the indication at the
            # offering size and require it be backed by cash (live if
            # connected, else the bot's roster allocation).
            cap = max(1, int(deal.shares * ipo_mod.MAX_INDICATION_FRACTION))
            pf = self.portfolios.get(bot)
            available = pf.cash if pf is not None else config.starting_cash_for(bot)
            if msg.quantity > cap:
                ok, detail = False, (
                    f"indication of {msg.quantity} exceeds the {cap}-share "
                    f"cap for this deal")
            elif px * deal.unit_value * msg.quantity > available:
                ok, detail = False, (
                    f"indication of {msg.quantity} up to ${px:.2f} needs "
                    f"${px * deal.unit_value * msg.quantity:,.0f} but you "
                    f"have ${available:,.0f}")
            else:
                ok, detail = deal.subscribe(bot, msg.quantity, px)
        # Attribute the indication to the BOT, not the socket: the portal
        # relays subscriptions over the teacher connection, so the owner-copy
        # of IPO_SUB_RESULT would be filed under the dashboard.
        self._record_aux(type="ipo_subscribe", team_id=bot, symbol=msg.symbol,
                         quantity=int(msg.quantity),
                         max_price=float(msg.max_price), ok=bool(ok),
                         **({"anchor": True} if msg.anchor else {}))
        if ws in self.teacher_ws:
            await self._send(ws, SessionEvent(
                event="IPO_SUB_RESULT", message=detail,
                data={"ok": ok, "request_id": msg.request_id,
                      "detail": detail,
                      **({} if ok else {"error": detail})}))
        elif ok:
            await self._send(ws, SessionEvent(
                event="IPO_SUB_RESULT", message=detail,
                data={"ok": True, "symbol": msg.symbol}))
        else:
            await self._reject(ws, bot, ErrorMsg(
                code="NOTE_SELF_PURCHASE" if self_buy else "IPO_REJECTED",
                message=detail))

    async def close_session(self, persist: bool = True) -> None:
        """Close the session and broadcast the final leaderboard.

        `persist` writes the season checkpoint. The teacher's `end_session`
        command is the explicit "bank this week" action; plain
        `close_session` keeps working as it always has.
        """
        # Closing auction: mirror of the pre-open. The first close request
        # freezes continuous matching for CLOSING_AUCTION_TICKS — orders
        # rest into the closing book, the indicative cross broadcasts — and
        # advance_tick runs the cross, then finishes the close for real.
        if (config.CLOSING_AUCTION and self.session_open
                and self.auction_phase is None):
            self.auction_phase = "preclose"
            self.auction_ticks_left = config.CLOSING_AUCTION_TICKS
            self._pending_close_persist = persist
            for book in self.books.values():
                book.auction_mode = True
            # Inject held MOC orders into the closing books as eligible limits.
            # An MOC takes the clearing price, which by construction is inside
            # the LULD band, so pricing the eligibility limit at the band EDGE
            # (not ref*1.5/0.5) still crosses at the cross — but any unfilled
            # remainder can no longer rest 50% off the mark to be picked off
            # later (audit C6).
            band = config.LULD_BAND_PCT if config.LULD_BAND_PCT > 0 else 0.10
            for sym, pending in self.moc_orders.items():
                book = self.books.get(sym)
                ref = self.ref_prices.get(sym) or 0.0
                if book is None or ref <= 0:
                    continue
                for entry in pending.values():
                    px = ref * (1.0 + band if entry["side"] == "buy"
                                else 1.0 - band)
                    book.place_order(team_id=entry["team_id"],
                                     side=entry["side"], price=px,
                                     quantity=entry["quantity"],
                                     order_id=entry["order_id"])
            self.moc_orders.clear()
            logger.info("━━━  PRE-CLOSE  ━━━  closing cross in %d ticks",
                        self.auction_ticks_left)
            await self._broadcast(SessionEvent(
                event="SESSION_PRECLOSE",
                message=(f"Closing auction: limit orders only — the market "
                         f"closes on the cross in "
                         f"{self.auction_ticks_left} ticks"),
                data={"ticks": self.auction_ticks_left},
            ))
            return

        was_open = self.session_open
        if self.etfs.active:                 # M22: unstruck requests cancelled
            await self.etfs.on_close()
        if self.repo.active:                 # M24: the repo market closes too
            await self.mmf.on_close()
            await self.repo.on_close()
        if self.combos.books:                # M27: combo orders are day orders
            self.combos.on_close()
        self.early_exercise.on_close()       # M27: unprocessed requests lapse
        if was_open:
            # The block's days move the venue calendar on (M10 §10.1).
            day_clock.on_close(self)
            try:
                await self._write_eod_report()
            except Exception:
                logger.exception("EOD report failed — session close continues")
        self.session_open = False
        self.auction_phase = None
        self.auction_ticks_left = 0
        self._session_granted = False
        for book in self.books.values():
            book.auction_mode = False
        self.stop_orders.clear()      # stops are day orders
        self.moc_orders.clear()
        if was_open:
            self.snapshot_equity(force=True)
            self.sessions_played += 1
        logger.info("━━━  SESSION CLOSED  ━━━  trades=%d", self.trade_count)
        await self._broadcast(SessionEvent(
            event="SESSION_CLOSED",
            message="Trading session is now CLOSED. Flatten positions.",
            data={"tick": self.tick, "total_trades": self.trade_count,
                  "week": self.scenario.week},
        ))
        await self._broadcast(self._build_leaderboard())
        self._stop_recording()
        if persist and self.season_persists:
            self.save_season()

    async def end_session(self) -> None:
        """Close the session and explicitly bank the season state."""
        await self.close_session(persist=True)
        logger.info("Season checkpointed → %s", persistence.SEASON_PATH)
        await self._broadcast(SessionEvent(
            event="SEASON_SAVED",
            message=f"Week {self.scenario.week} banked to the season file",
            data={"week": self.scenario.week,
                  "sessions_played": self.sessions_played},
        ))

    # ------------------------------------------------------------------
    # Season persistence and scoring
    # ------------------------------------------------------------------

    @property
    def season_persists(self) -> bool:
        """Whether season state is WRITTEN to disk.

        Defaults to "only when a week is configured", so plain local play
        (`make exchange` with no env vars) stays ephemeral exactly as it was
        before the season system existed: nothing is banked from open play.

        Deliberately asymmetric with season_loads — see there.
        """
        mode = config.SEASON_PERSIST
        if mode in ("true", "1", "yes"):
            return True
        if mode in ("false", "0", "no"):
            return False
        return self.scenario.week > 0

    @property
    def season_loads(self) -> bool:
        """Whether an existing season file is READ at startup.

        Reading is NOT gated on the week. The hosted venue boots in open
        play and only switches into a graded week on Friday; a process that
        skipped the read would hold nothing but the teams connected to it,
        and the first checkpoint of the block would overwrite every earlier
        week's standings. Writing stays off until a week is set, so plain
        local play is still ephemeral — with no season file on disk there is
        nothing to read, and nothing is ever written.

        Only SEASON_PERSIST=false turns the read side off.
        """
        return config.SEASON_PERSIST not in ("false", "0", "no")

    def load_season(self, merge: bool = False) -> bool:
        """Restore portfolios, tick, revenue and equity history from disk.

        Called once at startup, at ANY week — including open play (week 0),
        as long as SEASON_PERSIST is not "false". See season_loads: the read
        side is deliberately not gated on the week, because the hosted venue
        boots parked in open play and only switches into the graded week
        later.

        With merge=True the file is folded into what this process already
        holds instead of replacing it: a team on disk but not connected here
        comes back whole, a team trading here keeps its live portfolio, and
        the two equity histories are unioned by tick. That is the safety net
        for a season file this process never read (it booted with the read
        side off, or the file appeared afterwards) — without it, the first
        checkpoint of a week would delete every team that happens not to be
        connected right now.

        Returns True if a season file was loaded. Positions come back as they
        were, so a team that closed a week short NVDA opens the next week
        short NVDA — the whole point of a season.
        """
        if not self.season_loads:
            return False
        state = persistence.load()
        if not state:
            return False
        try:
            # The saved FX rates first: a portfolio holding foreign cash (an
            # FX or world week) converts to USD while it is rebuilt.
            # (No-op for a season file with no "fx" block.)
            self.fx_engine.restore_rates((state.get("fx") or {}).get("rates"))
            for tid, raw in (state.get("portfolios") or {}).items():
                if merge and tid in self.portfolios:
                    continue                  # the live book wins
                self.portfolios[tid] = persistence.portfolio_from_dict(
                    Portfolio, raw)
            disk_history = {
                tid: [(int(t), float(v)) for t, v in hist]
                for tid, hist in (state.get("equity_history") or {}).items()
            }
            if merge:
                for tid, hist in disk_history.items():
                    points = dict(hist)
                    points.update(dict(self.equity_history.get(tid) or []))
                    merged = sorted(points.items())
                    if len(merged) > persistence.EQUITY_HISTORY_MAX:
                        del merged[:len(merged) - persistence.EQUITY_HISTORY_MAX]
                    self.equity_history[tid] = merged
            else:
                self.equity_history = disk_history
            # Owner-node books (VENUE_REVENUE_TO_OWNER). Same rule as
            # exchange_revenue: a plain restore REPLACES (never adds to) what
            # this process holds, so a restart cannot double-count; a merge
            # adds, because the live credit was earned after the file was
            # written (disjoint periods).
            disk_owner = {
                str(tid): persistence.portfolio_from_dict(Portfolio, raw)
                for tid, raw in (state.get("venue_owner_portfolios")
                                 or {}).items()
                if isinstance(raw, dict)
            }
            if merge:
                for tid, pf in disk_owner.items():
                    live = self.venue_owner_portfolios.get(tid)
                    if live is None:
                        self.venue_owner_portfolios[tid] = pf
                    else:
                        live.cash += pf.cash
            elif disk_owner or self.venue_owner_portfolios:
                self.venue_owner_portfolios = disk_owner
            disk_tick = int(state.get("tick", 0))
            disk_revenue = float(state.get("exchange_revenue", 0.0))
            disk_sessions = int(state.get("sessions_played", 0))
            if merge:
                # Disjoint periods: this process's own numbers were earned
                # after the file was written, so they add rather than replace.
                self.tick = max(self.tick, disk_tick)
                self.exchange_revenue += disk_revenue
                self.sessions_played = max(self.sessions_played, disk_sessions)
            else:
                self.tick = disk_tick
                self.exchange_revenue = disk_revenue
                self.sessions_played = disk_sessions
            disk_purchases = [dict(r) for r in (state.get("purchases") or [])
                              if isinstance(r, dict)]
            if merge:
                seen = {(r.get("tick"), r.get("team"), r.get("upgrade"))
                        for r in self.purchase_ledger}
                self.purchase_ledger = sorted(
                    self.purchase_ledger + [
                        r for r in disk_purchases
                        if (r.get("tick"), r.get("team"), r.get("upgrade"))
                        not in seen],
                    key=lambda r: int(r.get("tick") or 0))
            else:
                self.purchase_ledger = disk_purchases
            ipo_state = state.get("ipo") or {}
            issued = {str(k): int(v) for k, v in
                      (ipo_state.get("issued") or {}).items()}
            allocations = {str(k): int(v) for k, v in
                           (ipo_state.get("allocations") or {}).items()}
            proceeds = float(ipo_state.get("proceeds", 0.0))
            if merge:
                issued.update(self.ipo_issued)
                allocations.update(self.ipo_allocations)
                proceeds = max(proceeds, self.ipo_proceeds)
            else:
                self.listed_ipos = {}
            self.ipo_issued = issued
            self.ipo_allocations = allocations
            self.ipo_proceeds = proceeds
            for sym, raw in (ipo_state.get("listed") or {}).items():
                if merge and str(sym) in self.listed_ipos:
                    continue
                rec = {"name": str(raw.get("name", sym)),
                       "offer_price": float(raw.get("offer_price", 0.0)),
                       "week": int(raw.get("week", 0)),
                       "listed": bool(raw.get("listed", True))}
                self.listed_ipos[str(sym)] = rec
                if str(sym) in self.books:
                    continue
                # Re-register the security so the positions students carried
                # out of the IPO week stay tradeable and marked. Trading
                # resumes at the last checkpointed price, not the offer.
                last = float(raw.get("last_price") or rec["offer_price"])
                self._register_listed_security(
                    str(sym), rec["name"], rec["offer_price"], last)
                logger.info("Season restore: relisted %s at $%.2f "
                            "(IPO week %d)", sym, last, rec["week"])
            rates.restore(self, state.get("market_state"))     # M10 curves
            self._restore_instruments(
                (state.get("instruments") or {}).get("listed") or {}, merge)
            day_clock.restore(self, state.get("day_clock"), merge)
            # M17: firms, their NAV history and house accounts (optional
            # key, written only once a firm exists); rebuilds seat_firm.
            self.firms.restore(state.get("firms"), merge)
            # M21: the CDS settlements / premiums this venue already paid.
            self.credit_derivs.restore(state.get("credit_derivs_venue"), merge)
            # M22: the house ETF funds and the issuer (key written only once
            # a fund exists).
            self.etfs.restore(state.get("etfs"), merge)
            # M23: variance-swap observations / ledgers, the relaxation anchor.
            self.vol_products.restore(state.get("vol_products_venue"), merge)
            # M24: open repo tickets (their collateral back on the ledger)
            # and the house MMF (keys written only once they exist).
            self.repo.restore(state.get("funding"), merge)
            self.mmf.restore(state.get("mmf"), merge)
            # M25: the coupons / dividends / conversions this venue executed.
            self.hybrids.restore(state.get("hybrids_venue"), merge)
            # M11: last known FX rates, for balances in a currency no
            # relisted pair anchors (the pairs re-seed their own).
            self.fx_engine.restore_rates((state.get("fx") or {}).get("rates"))
        except (TypeError, ValueError) as exc:
            logger.warning("Season file malformed (%s) — starting fresh", exc)
            return False
        self._season_dirty = True
        self._season_loaded = True
        logger.info(
            "Season %s: %d portfolios, tick %d, %d sessions played",
            "merged" if merge else "restored",
            len(self.portfolios), self.tick, self.sessions_played,
        )
        return True

    def _restore_instruments(self, listed: dict, merge: bool = False) -> None:
        """Re-list the season file's runtime listings (M9 §9.4).

        Each record carries the spec as it stood (after any roll) and the
        last mark, so positions carried out of a commodity week stay
        tradeable and are marked where they were.
        """
        for sym, raw in listed.items():
            sym = str(sym)
            if merge and sym in self.listed_instruments:
                continue
            try:
                spec = InstrumentSpec.from_dict(dict(raw["spec"]))
                base = float(raw.get("base_price") or 0.0)
                last = float(raw.get("last_price") or base)
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Season restore: skipping listing %s (%s)",
                               sym, exc)
                continue
            color = str(raw.get("color") or "#a78bfa")
            vol = raw.get("vol")
            self.listed_instruments[sym] = {
                "spec": spec.to_dict(), "base_price": base, "color": color,
                "source": str(raw.get("source", "restore")), "vol": vol,
                "week": int(raw.get("week", 0) or 0)}
            if sym in self.books:
                self.options.adopt(spec)   # M12: no-op for other classes
                self.vol_products.adopt(spec)   # M23
                continue
            from plugins.instruments import world as world_tables     # M16
            if sym in world_tables.ALL_SYMBOLS and not world_tables.installed():
                # A world week's listing (a restart mid-week): its tables
                # (EM pairs, regional terms) must exist to re-register it.
                world_tables.install()
            order = 0
            if commodities.is_commodity(spec):
                commodities.set_clock(self)
                commodities.register_spot(self.registry, spec.params["root"])
                self._ensure_series_engine(spec.underlying)
                order = int(spec.params.get("month", 1))
            elif fx_integration.handles(spec):
                order = fx_integration.prepare_restore(self, spec)
            elif regional.handles(spec):                   # M14
                order = regional.prepare_restore(self, spec)
            elif etf_instruments.handles(spec):            # M22: after members
                order = etf_instruments.TICK_ORDER
            elif repo_instruments.handles(spec):           # M24
                order = repo_instruments.TICK_ORDER
            elif hybrid_instruments.handles(spec):         # M25: after the stock
                order = hybrid_instruments.TICK_ORDER
            elif spec.underlying:
                order = 2
            try:
                self._list_instrument(
                    spec, self._pricer_for(spec, vol), base or last, color,
                    market_price=last, tick_order=order)
            except (ValueError, KeyError) as exc:
                logger.warning("Season restore: cannot relist %s (%s)", sym, exc)
                self.listed_instruments.pop(sym, None)
                continue
            self.options.adopt(spec)       # M12: no-op for other classes
            self.vol_products.adopt(spec)  # M23: no-op for other classes
            self.hybrids.adopt(spec)       # M25: no-op for other classes
            logger.info("Season restore: relisted %s at %.4f (%s)",
                        sym, last, spec.asset_class)
            if fx_integration.handles(spec):
                fx_integration.seed_ledger(self)
            elif regional.handles(spec):                   # M14: JPY / GBP rate
                regional.seed_ledger(self)

    def save_season(self) -> bool:
        """Checkpoint the season to disk (no-op when the write side is off)."""
        if not self.season_persists:
            return False
        ok = persistence.save(persistence.build_state(self))
        self._last_season_save = time.time()
        if ok:
            # What is on disk is now our state, so a later merge-load would
            # double-count everything we just wrote.
            self._season_loaded = True
            logger.debug("Season checkpointed (tick %d)", self.tick)
        return ok

    async def new_season(self) -> None:
        """Wipe all season state and start over.

        Deletes the season file, clears portfolios and equity history, resets
        revenue and the tick counter. Destructive and teacher-only — the
        dashboard puts it behind a confirmation dialog.
        """
        if self.session_open:
            await self.close_session()
        persistence.wipe()
        for tid in list(self.portfolios):
            for book in self.books.values():
                book.cancel_team_orders(tid)
        self.portfolios.clear()
        self.venue_owner_portfolios.clear()
        self.equity_history.clear()
        self.exchange_revenue = 0.0
        self.trade_log.clear()
        self.trade_count = 0
        self.part_stats.clear()
        self.tick = 0
        self.sessions_played = 0
        self.day_offset = 0           # the calendar restarts with the season
        self.day_fired = -1
        self._last_equity_snapshot_tick = 0
        self._season_dirty = True
        # Nothing on disk any more: a later set_week must not merge-load a
        # file that no longer exists, and open play restarts from tick 0.
        self._season_loaded = False
        if self.scenario.week <= 0:
            self._open_play_since_tick = 0
        self.calendar.reset()
        # The primary market resets with the season: delist every IPO'd
        # security and forget the deals, or the durable done-once guard
        # would block the fresh season's IPO weeks forever.
        for sym in list(self.listed_ipos):
            self.books.pop(sym, None)
            self.price_engines.pop(sym, None)
            self.ref_prices.pop(sym, None)
            self.registry.unregister_security(sym)
            self.specs.refresh(sym)
        self.listed_ipos.clear()
        self.ipos.clear()
        self.ipo_issued.clear()
        self.ipo_allocations.clear()
        self.firms.reset()                  # M17: firms go with the season
        self.ipo_proceeds = 0.0
        # Runtime listings (M9) go too; the week's own scenario listings
        # come straight back, freshly dated.
        for sym in list(self.listed_instruments):
            self._unlist(sym)
            self.ref_prices.pop(sym, None)
            if sym in self.registry.securities:
                self.registry.unregister_security(sym)
        self.listed_instruments.clear()
        self.expired.clear()
        self.market_state.reset()                       # M10: curves restart
        self._pending_listings.extend(
            self._list_scenario_instruments(self.scenario))
        self._pending_listings.extend(rates.on_scenario(self, self.scenario))
        self.purchase_ledger = []
        logger.warning("━━━  NEW SEASON  ━━━  all season state wiped")
        await self._broadcast(SessionEvent(
            event="NEW_SEASON",
            message="A new season has started — all portfolios and scores reset",
            data={"week": self.scenario.week},
        ))
        await self._announce_pending_listings("new_season")
        await self._broadcast(self._build_leaderboard())

    def set_scenario(self, scen: Any) -> None:
        """Install a week's rule set: config overrides plus its calendar.

        The single seam for changing week, so the calendar can never end up
        out of step with the active scenario — and, because switching week
        is also what turns season persistence on and off, the single seam
        for keeping the scored equity series honest across that switch.

        M16: the world engine is configured FIRST — a preset that cannot be
        installed raises world.WorldError before anything else changes, so
        the previous week stays in force.
        """
        self.world.configure(scen)                      # M16 (no-op when off)
        self.scenario.restore()
        self.scenario = scen
        self.scenario.apply()
        self.lead_lag = leadlag.from_scenario(scen)
        self.ml_alpha = mlalpha.from_scenario(scen)
        self.calendar.load(scen.events,
                           headlines=getattr(scen, "headlines", None))
        self.calendar.reset()
        self._season_dirty = True
        # The week's extra listings (M9 `instruments`); set_week announces.
        self._pending_listings.extend(self._list_scenario_instruments(scen))
        self._pending_listings.extend(rates.on_scenario(self, scen))   # M10
        self.regions.configure(scen)                    # M14 (no-op when off)
        self.firms.configure(scen)                      # M17 (no-op when off)
        self._pending_listings.extend(self.etfs.configure(scen))  # M22 (no-op when off)
        self._pending_listings.extend(self.repo.configure(scen))  # M24 (no-op when off)
        self._pending_listings.extend(self.hybrids.configure(scen))  # M25 (no-op when off)
        self.combos.configure(scen)                     # M27 (no-op when off)
        self.world.after_listing()                      # M16 (no-op when off)
        if scen.week <= 0:
            # Parked in open play: remember where free play began so the next
            # switch into a scored week can forget everything after it.
            if self._open_play_since_tick is None:
                self._open_play_since_tick = self.tick
            return
        # Entering a scored week.
        self._drop_open_play_snapshots()
        self._open_play_since_tick = None
        # The write side turns on with the week. If this process never read
        # the season file, read it NOW and merge — otherwise the first
        # checkpoint would overwrite every earlier week with just the state
        # of the teams connected to this process.
        if self.season_persists and not self._season_loaded:
            self.load_season(merge=True)
        if self.session_open:
            # Baseline for the block: the week's return is measured from the
            # equity at the switch, not from the first periodic snapshot.
            self.snapshot_equity(force=True)

    async def set_week(self, week: int) -> str | None:
        """Switch the live rule set to another week's scenario.

        Week 0 is OPEN PLAY — the permissive default the hosted venue runs
        between graded blocks. There is no teacher/season/week00.json (open
        play is the absence of a scenario, not a file), so it is resolved
        here rather than loaded; without this the dashboard could switch INTO
        a week but never back out of one.
        """
        try:
            scen = (scenario_mod.open_play() if week <= 0
                    else scenario_mod.load_week(week))
        except world_mod.WorldError as exc:              # M16: a bad preset
            logger.error("Cannot load week %s: %s", week, exc)
            await self._broadcast(SessionEvent(
                event="WEEK_CHANGE_FAILED",
                message=f"Week {week}: world preset failed — {exc}",
                data={"week": week},
            ))
            return str(exc)
        except (OSError, ValueError) as exc:
            logger.error("Cannot load week %s: %s", week, exc)
            await self._broadcast(SessionEvent(
                event="WEEK_CHANGE_FAILED",
                message=f"No scenario file for week {week}",
                data={"week": week},
            ))
            return None
        try:
            self.set_scenario(scen)
        except world_mod.WorldError as exc:              # M16: previous week stays
            logger.error("Cannot switch to week %s: %s", week, exc)
            await self._broadcast(SessionEvent(
                event="WEEK_CHANGE_FAILED",
                message=f"Week {week}: world preset failed — {exc}",
                data={"week": week},
            ))
            return str(exc)
        await self.world.flush()                         # M16: delist a past world
        logger.info("WEEK → %d (%s)", scen.week, scen.label)
        logger.info("  %s", scen.flag_summary())
        # Roll the tape BEFORE the announcement so WEEK_CHANGED is the first
        # line of the new file: the checker reads it as the start of the
        # graded block. Going back to week 0 closes the tape AFTER the
        # announcement, so the file ends with the marker that ended the block.
        self._roll_week_recording(scen.week)
        await self._broadcast(SessionEvent(
            event="WEEK_CHANGED",
            message=f"Week {scen.week}: {scen.label}",
            data=scen.to_dict(),
        ))
        if scen.week > 0 and config.HOUSE_FLATTEN_AT_WEEK_START:
            # Every graded block opens with a flat, two-sided house book.
            await self.flatten_house_inventory(reason=f"week {scen.week} start")
        await self._announce_calendar()
        await self._announce_pending_listings("scenario")
        await self._broadcast(self._build_leaderboard())
        await self.firms.flush()        # M17: INCORPORATED / FirmState (protocol 3)
        if scen.week <= 0:
            self._stop_recording()
        return None

    def _drop_open_play_snapshots(self) -> None:
        """Forget equity points taken while the venue was in open play.

        The belt-and-braces half of the week-0 rule: snapshot_equity() already
        refuses to append at week 0, but a scenario file that declares week 0
        with scoring on, or state carried in from another path, must not leave
        free-play ticks in the series the graded week is scored from. Points
        at or before the moment open play started are earlier weeks' and are
        kept.
        """
        since = self._open_play_since_tick
        if since is None:
            return
        dropped = 0
        for tid in list(self.equity_history):
            hist = self.equity_history[tid]
            keep = [pt for pt in hist if pt[0] <= since]
            dropped += len(hist) - len(keep)
            if keep:
                self.equity_history[tid] = keep
            else:
                del self.equity_history[tid]
        if dropped:
            self._season_dirty = True
            logger.info("Dropped %d open-play equity snapshot(s) after tick %d",
                        dropped, since)

    def snapshot_equity(self, force: bool = False) -> None:
        """Append one equity point per team, at most every SNAPSHOT_TICKS.

        Only weeks with scoring_counts contribute, so week 1 stays paper.

        Week 0 (open play) never contributes either, whatever the scenario
        claims. The hosted venue runs an always-open session and sits in open
        play between Friday's graded blocks; without this guard a week of
        free-play equity would be sitting in memory when the teacher switches
        to week N, and the first checkpoint would write all of it into every
        team's season mean, vol and drawdown.
        """
        if self.scenario.week <= 0 or not self.scenario.scoring_counts:
            return
        every = max(1, config.SEASON_SNAPSHOT_TICKS)
        if not force and (self.tick - self._last_equity_snapshot_tick) < every:
            return
        self._last_equity_snapshot_tick = self.tick
        for tid, p in self.portfolios.items():
            if p.role == "observer":
                continue
            hist = self.equity_history.setdefault(tid, [])
            # Score at the venue reference, NOT the team's own resting bid/ask
            # (audit C4): marking scored equity at a 1-share self-quote let a
            # team paint its own risk-adjusted score.
            hist.append((self.tick, round(p.net_worth(self.ref_prices, specs=self.specs), 4)))
            if len(hist) > persistence.EQUITY_HISTORY_MAX:
                del hist[:len(hist) - persistence.EQUITY_HISTORY_MAX]
        if self.firms.active:
            self.firms.snapshot()       # M17: firm NAV history, same guard
        if config.VENUE_REVENUE_TO_OWNER:
            # Make sure the owner node exists from the block's first snapshot
            # (at cash 0), so every dollar it earns lands as a return rather
            # than as its opening value.
            self._venue_owner_portfolio()
            for tid, p in self.venue_owner_portfolios.items():
                if tid in self.portfolios:
                    continue        # an exchange seat is refused at handshake
                hist = self.equity_history.setdefault(tid, [])
                hist.append((self.tick, round(p.cash, 4)))
                if len(hist) > persistence.EQUITY_HISTORY_MAX:
                    del hist[:len(hist) - persistence.EQUITY_HISTORY_MAX]
        self._season_dirty = True

    async def inject_shock(self, shock_id: str, params: dict | None = None) -> None:
        """Apply a registered shock and notify all clients.

        The move is applied as a ramp with overshoot (see exchange/calendar.py)
        rather than an instant step, so momentum strategies have something real
        to catch. Set SHOCK_RAMP_TICKS=1 to restore the old instant behaviour.
        """
        try:
            result = self.registry.apply_shock(shock_id, params or {})
        except KeyError:
            logger.error("Unknown shock: %r", shock_id)
            return
        # Route the move through the ramp scheduler. apply_shock has already
        # written the target into registry.prices; the ramp walks the engine's
        # fair value there over the next few ticks.
        for sym, new_price in result.prices.items():
            engine = self.price_engines.get(sym)
            if engine is None:
                self.ref_prices[sym] = new_price
                continue
            start = engine.fair_value
            pct = (new_price / start - 1.0) if start > 0 else 0.0
            if self.calendar.ramp_ticks > 1 and abs(pct) > 1e-9:
                self.calendar.start_ramp(sym, start, pct, label=shock_id)
                # Hold the anchor at the pre-shock level; the ramp advances it.
                self.registry.prices[sym] = start
                if sym in self.registry.securities:
                    self.registry.securities[sym]["current_price"] = start
            else:
                engine.update_fair_value(new_price)
                self.ref_prices[sym] = new_price
        logger.info("SHOCK %s → %s", shock_id, result.message)
        await self._broadcast(SessionEvent(
            event="SHOCK",
            message=result.message,
            data={
                "shock_id": shock_id,
                "affected": result.affected,
                "prices": result.prices,
            },
        ))

    def _fee_schedule_event(self, after: dict,
                            before: dict | None = None) -> SessionEvent:
        """The venue's price list, as the one FEE_SCHEDULE message.

        Built in one place because it goes out on two paths: broadcast when
        the schedule CHANGES (announce_fee_schedule), and sent to each client
        at connect (handle_client), so a bot never has to discover the fee
        from its own fills. `before` defaults to `after` — nothing changed,
        this is just the current schedule.
        """
        was = before or after
        return SessionEvent(
            event="FEE_SCHEDULE",
            message=(f"Venue fee schedule: taker "
                     f"{after['taker'] * 10_000:.1f} bps, maker rebate "
                     f"{after['rebate'] * 10_000:.1f} bps"),
            data={
                "port": config.PORT,
                "taker": after["taker"],
                "rebate": after["rebate"],
                "net": round(after["taker"] - after["rebate"], 8),
                "old": {"taker": was["taker"], "rebate": was["rebate"]},
                "new": {"taker": after["taker"], "rebate": after["rebate"]},
            },
        )

    async def announce_fee_schedule(self, old: dict | None = None) -> None:
        """Re-read this venue's schedule and tell its clients about it.

        The roster is the single source of truth, so the portal writes it and
        then asks the venue (through the dashboard relay, exactly as an
        upgrade purchase travels) to pick it up and announce it. Bots whose
        edge depends on the fee — a cross-venue arbitrageur most of all — get
        the new numbers within a tick instead of discovering them from fills.
        """
        before = old or {"taker": config.TAKER_FEE_RATE,
                         "rebate": config.MAKER_REBATE_RATE}
        after = config.refresh_venue_fees(force=True)
        logger.info("Fee schedule → taker %.1f bps, rebate %.1f bps",
                    after["taker"] * 10_000, after["rebate"] * 10_000)
        await self._broadcast(self._fee_schedule_event(after, before))

    async def set_fee_rate(self, rate: float) -> None:
        """Update the fee rate on all order books and notify clients."""
        config.FEE_RATE = rate
        for book in self.books.values():
            book.fee_rate = rate
        logger.info("Fee rate → %.4f", rate)
        await self._broadcast(SessionEvent(
            event="FEE_RATE_CHANGED",
            message=f"Fee rate updated to {rate:.4f} ({rate * 100:.2f}%)",
            data={"fee_rate": rate},
        ))

    async def lift_circuit_breakers(self) -> None:
        """Immediately clear all active halts and resume trading on every symbol."""
        self.circuit_breaker.market_halted = False
        resumed = []
        for symbol in list(self.books.keys()):
            if self.circuit_breaker.is_halted(symbol):
                self.circuit_breaker.resume_symbol(symbol)
                resumed.append(symbol)
        msg = f"All circuit breakers lifted by teacher ({len(resumed)} symbol(s) resumed)"
        logger.info(msg)
        await self._broadcast(SessionEvent(
            event="MARKET_RESUMED",
            message=msg,
            data={"symbols": resumed},
        ))

    # ------------------------------------------------------------------
    # Teacher CLI
    # ------------------------------------------------------------------

    async def _teacher_cli(self) -> None:
        """Read teacher commands from stdin, one per line."""
        _print_cli_help(self.registry.list_shocks())
        loop = asyncio.get_event_loop()

        while True:
            try:
                line: str = await loop.run_in_executor(None, sys.stdin.readline)
            except (EOFError, KeyboardInterrupt):
                break
            if not line:  # EOF (stdin closed)
                logger.info("Teacher CLI: stdin closed, CLI disabled. Ctrl+C to stop server.")
                break

            parts = line.strip().split()
            if not parts:
                continue
            cmd = parts[0].lower()

            if cmd == "open":
                await self.open_session()
                print("✓  Session opened — bots may now trade")

            elif cmd == "close":
                await self.close_session()
                print("✓  Session closed — final leaderboard broadcast")

            elif cmd == "shock":
                if len(parts) < 2:
                    print("Usage:  shock <id>   |   shock list")
                elif parts[1] == "list":
                    print(f"\n  {'ID':<24} {'Label':<22} Category")
                    print("  " + "─" * 58)
                    for s in self.registry.list_shocks():
                        print(f"  {s['id']:<24} {s['label']:<22} {s['category']}")
                    print()
                else:
                    shock_id = parts[1]
                    await self.inject_shock(shock_id)
                    print(f"✓  Shock {shock_id!r} applied")

            elif cmd == "fees":
                if len(parts) < 2:
                    print("Usage:  fees <rate>   (e.g.  fees 0.002)")
                else:
                    try:
                        rate = float(parts[1])
                        if not (0.0 <= rate <= 0.1):
                            print("Rate should be between 0 and 0.1 (10%)")
                        else:
                            await self.set_fee_rate(rate)
                            print(f"✓  Fee rate → {rate:.4f}  ({rate*100:.2f}%)")
                    except ValueError:
                        print("Invalid rate — use a decimal, e.g.  0.002")

            elif cmd == "status":
                self._print_status()

            elif cmd == "help":
                _print_cli_help(self.registry.list_shocks())

            elif cmd in ("quit", "exit", "q"):
                print("Shutting down exchange server...")
                os.kill(os.getpid(), signal.SIGINT)
                break

            else:
                print(f"Unknown command: {cmd!r}   (type 'help')")

    # ------------------------------------------------------------------
    # Circuit-breaker actions
    # ------------------------------------------------------------------

    async def _halt_symbol(self, symbol: str, reason: str, duration: float | None = None) -> None:
        """Halt trading on one symbol for HALT_DURATION_SEC seconds.

        1. Registers the halt with the circuit breaker.
        2. Cancels all resting orders for that symbol.
        3. Broadcasts a TRADING_HALT SessionEvent.
        4. Schedules auto-resume after the halt duration.
        """
        record = self.circuit_breaker.halt_symbol(symbol, reason, duration)
        logger.warning("HALT %s — %s (halt #%d)", symbol, reason, record["halt_num"])
        # Resting orders remain in the book but cannot be hit while halted
        # (new orders are blocked by the is_halted() check in _handle_place_order).

        await self._broadcast(SessionEvent(
            event="TRADING_HALT",
            message=f"Trading halted on {symbol}: {reason}",
            data={
                "symbol":     symbol,
                "reason":     reason,
                "duration":   record["duration"],
                "resume_at":  record["resume_at"],
                "halt_num":   record["halt_num"],
            },
        ))
        self._spawn(self._resume_symbol(symbol, record["duration"]))

    async def _resume_symbol(self, symbol: str, delay: float) -> None:
        """Re-enable trading on a symbol after the halt duration."""
        await asyncio.sleep(delay)
        resumed = self.circuit_breaker.resume_symbol(symbol)
        if resumed:
            logger.info("RESUME %s", symbol)
            await self._broadcast(SessionEvent(
                event="TRADING_RESUMED",
                message=f"Trading resumed on {symbol}",
                data={"symbol": symbol},
            ))

    async def _halt_all_symbols(self, reason: str, level: int) -> None:
        """Apply a market-wide halt (Levels 1-3).

        Level 3 closes the session entirely.
        Levels 1-2 halt all symbols for a fixed duration then auto-resume.
        """
        # Market-wide halt durations scale off the configured per-symbol halt
        # (default 300s → L1 15min, L2 60min, like real market-wide breakers).
        # Config-driven so the headless simulator can shrink them: hardcoded
        # wall-clock sleeps stalled a virtual-clock season for real minutes.
        durations = {1: config.HALT_DURATION_SEC * 3,
                     2: config.HALT_DURATION_SEC * 12}
        if level == 3:
            logger.warning("MARKET HALT L3 — closing session: %s", reason)
            await self.close_session()
            return

        duration = durations.get(level, config.HALT_DURATION_SEC)
        self.circuit_breaker.market_halted = True
        logger.warning("MARKET HALT L%d (%.0f s) — %s", level, duration, reason)
        await self._broadcast(SessionEvent(
            event="MARKET_HALT",
            message=f"Market-wide Level {level} halt: {reason}",
            data={"level": level, "reason": reason, "duration": duration},
        ))
        # Resume from a BACKGROUND task, never inline (audit H3): this method
        # is awaited from advance_tick, so sleeping here froze the entire tick
        # loop for the halt duration — no maintenance, no liquidation, no
        # snapshots — letting a losing team stop the clock to dodge a margin
        # call. Spawning keeps the clock running while trading is halted.
        self._spawn(self._resume_market(level, duration))

    async def _resume_market(self, level: int, duration: float) -> None:
        """Lift a market-wide halt after `duration` (runs off the tick loop)."""
        await asyncio.sleep(duration)
        self.circuit_breaker.market_halted = False
        await self._broadcast(SessionEvent(
            event="MARKET_RESUMED",
            message="Market-wide halt lifted — trading resumed",
            data={"level": level},
        ))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _make_snapshot(self, symbol: str, book: OrderBook) -> BookSnapshot:
        # Stamp the moment this market update goes out, so the next order on
        # this symbol can be timed against it (HFT reaction-latency measure).
        # perf_counter matches the clock used at the order site in
        # _handle_place_order.
        if config.LATENCY_STATS_ENABLED:
            self._last_snapshot_ts[symbol] = time.perf_counter()
        snap = book.get_snapshot()
        mid = snap["mid_price"]
        spd = snap["spread"]
        ref = self.ref_prices.get(symbol, 0.0)
        entry = self.registry.securities.get(symbol) or {}
        defn = entry.get("defn")
        # Signal inputs (M6): depth-weighted touch + order-book imbalance.
        mp = price_engine.microprice(snap["bids"], snap["asks"])
        region = region_phase = ""
        if self.regions.active:                          # M14 (protocol 2)
            region = self.regions.region_of(symbol)
            region_phase = (self.regions.phase_of(region) if self.session_open
                            else "closed")
        return BookSnapshot(
            symbol=symbol,
            bids=snap["bids"],
            asks=snap["asks"],
            mid_price=mid if mid is not None else ref,
            spread=spd if spd is not None else 0.0,
            ref_price=ref,
            asset_type=getattr(defn, "asset_type", "equity") or "equity",
            microprice=mp if mp is not None else (mid if mid is not None else ref),
            obi=round(book.order_book_imbalance(), 4),
            instrument_mark=self._instrument_mark(
                symbol, mid if mid is not None else ref, ref),
            region=region,
            region_phase=region_phase,
        )

    def _instrument_mark(self, symbol: str, mid: float,
                         mark: float) -> dict[str, float]:
        """Class-specific analytics for BookSnapshot.instrument_mark.

        Empty for every equity and for ARENA10, so the snapshot (and every
        protocol-1 payload, which strips the field anyway) is unchanged.
        M9 commodity futures publish the carry model's inputs: the spot
        series, the annual carry, days to expiry, and the basis of the
        venue's own book against the model mark (a visible arbitrage).
        """
        spec = self.specs[symbol]
        # Order: rates (M10) → fx (M11) → options/swaps (M12) → commodities.
        if rates_integration.is_rates(spec):              # M10 §10.3
            return rates_integration.snapshot_mark(
                spec, self.market_state, mid, mark)
        if fx_integration.handles(spec):
            # M11: FX pairs / forwards, SX5E1 (BUND10Y is a rates spec above).
            return fx_integration.instrument_mark(self, spec, mid, mark)
        if spec.asset_class in ("option", "swap"):
            return self.options.instrument_mark(symbol)    # M12
        if spec.margin_model == "vix_scan" and self.vol_products.active:  # M23
            return self.vol_products.instrument_mark(spec, mid, mark)
        if hybrid_instruments.handles(spec):              # M25 §25.9
            return self.hybrids.instrument_mark(spec, mid, mark)
        if securitized.handles(spec):                     # M13 §13.1
            return self.securitized.instrument_mark(spec, mid, mark)
        if spec.asset_class == "lp_stake":                # M20 §20.7
            ext = self.firms.ext.get("private_capital")
            return ext.lp_mark(symbol) if ext is not None else {}
        if credit_integration.handles(spec):              # M21 §21.3
            return self.credit_derivs.instrument_mark(spec, mid, mark)
        if etf_instruments.handles(spec):                 # M22 §22.2
            return self.etfs.instrument_mark(spec, mid, mark)
        if repo_instruments.handles(spec):                # M24 §24.1
            return self.repo.instrument_mark(spec, mid, mark)
        if spec.asset_class == "note":                    # M26 §26.9
            sn_ext = self.firms.ext.get("structured")
            return (sn_ext.instrument_mark(spec, mid, mark)
                    if sn_ext is not None and sn_ext.active else {})
        if regional.handles(spec):                        # M14 ADR / index futures
            return regional.instrument_mark(self, spec, mid, mark)
        if not commodities.is_commodity(spec):
            return {}
        spot = (self.registry.prices.get(spec.underlying)
                or self.ref_prices.get(spec.underlying) or 0.0)
        return {
            "spot": round(float(spot), 6),
            "carry": float(spec.params.get("carry", 0.0)),
            "days_to_expiry": round(commodities.days_to_expiry(spec, self), 4),
            "basis": round(float(mid) - float(mark), 6),
        }

    def _latency_stats(self, team_id: str) -> dict:
        """Rolling reaction-latency percentiles (µs) for one bot.

        Returns {"lat_p50_us", "lat_p99_us", "lat_p999_us", "lat_samples"} from
        the bot's sample buffer, all None/0 when the feature is off or the bot
        has not reacted to a market update yet. Lower is faster. p99.9 is the
        tail races are actually won on — needs a deep buffer to be meaningful
        (see config.LATENCY_SAMPLE_MAXLEN).
        """
        if not config.LATENCY_STATS_ENABLED:
            return {"lat_p50_us": None, "lat_p99_us": None,
                    "lat_p999_us": None, "lat_samples": 0}
        samples = self._latency_samples.get(team_id)
        if not samples:
            return {"lat_p50_us": None, "lat_p99_us": None,
                    "lat_p999_us": None, "lat_samples": 0}
        s = sorted(samples)
        return {
            "lat_p50_us": round(_percentile(s, 50), 1),
            "lat_p99_us": round(_percentile(s, 99), 1),
            "lat_p999_us": round(_percentile(s, 99.9), 1),
            "lat_samples": len(s),
        }

    def _build_leaderboard(self) -> Leaderboard:
        traders, brokers = [], []
        exchange_fees = round(self.exchange_revenue, 4)
        lb_marks = self._bidask_marks()   # conservative marks: longs@bid, shorts@ask

        # Cumulative per-participant trade stats, maintained on every fill.
        part_stats = self.part_stats

        for team_id, p in self.portfolios.items():
            live_pos = {sym: qty for sym, qty in p.positions.items() if qty}
            live_avg = {sym: round(c, 4) for sym, c in p.avg_cost.items()
                        if p.positions.get(sym)}
            unreal_by_sym: dict[str, float] = {}
            for sym, qty in live_pos.items():
                ref = self.ref_prices.get(sym, p.avg_cost.get(sym, 0.0))
                unreal_by_sym[sym] = round((ref - p.avg_cost.get(sym, ref)) * qty, 2)

            ps = part_stats[team_id]
            entry: dict = {
                "team_id":         team_id,
                "role":            p.role,
                "cash":            round(p.cash, 2),
                "realized_pnl":    round(p.realized_pnl, 2),
                "unrealized_pnl":  round(p.unrealized_pnl(self.ref_prices, specs=self.specs), 2),
                "total_fees_paid": round(p.total_fees_paid, 2),
                "total_rebates_earned": round(p.total_rebates_earned, 2),
                "total_carry_paid": round(p.total_carry_paid, 2),
                "liquidated":      p.liquidated,
                "net_worth":       round(p.net_worth(self.ref_prices, lb_marks, specs=self.specs), 2),
                # Position detail
                "positions":       live_pos,
                "avg_cost":        live_avg,
                "unrealized_by_sym": unreal_by_sym,
                # Activity stats
                "trade_count":     ps["trade_count"],
                "volume":          round(ps["volume"], 2),
                "buy_count":       ps["buy_count"],
                "sell_count":      ps["sell_count"],
                "maker_count":     ps["maker_count"],
            }
            fx_exp = p.fx_exposure(self.ref_prices, self.specs)
            if fx_exp:            # M11: multi-currency books only (MY TEAM, FX tab)
                entry["cash_by_ccy"] = {c: round(v, 2)
                                        for c, v in p.cash_by_ccy.items()}
                entry["fx_exposure"] = fx_exp
            if p.role == "trader":
                traders.append(entry)
            elif p.role == "broker":
                brokers.append(entry)

        traders.sort(key=lambda x: x["net_worth"], reverse=True)
        brokers.sort(key=lambda x: x["net_worth"], reverse=True)

        # Participant summary exposed to the exchange-team detail view
        participants = [
            {
                "team_id":     tid,
                "role":        self.portfolios[tid].role if tid in self.portfolios else "unknown",
                "trade_count": round(ps["trade_count"], 0),
                "volume":      round(ps["volume"], 2),
                # Passive vs aggressive: maker_count fills earned the rebate.
                # passive_pct = share of our fills that were passive (0..100).
                "maker_count": ps["maker_count"],
                "passive_pct": round(100.0 * ps["maker_count"] / ps["trade_count"], 1)
                               if ps["trade_count"] else None,
                "fees_paid":   round(self.portfolios[tid].total_fees_paid, 4)
                               if tid in self.portfolios else 0.0,
                "rebates_earned": round(self.portfolios[tid].total_rebates_earned, 4)
                                  if tid in self.portfolios else 0.0,
                # Adverse-selection markout on passive fills ($ sum; negative =
                # picked off). markout_1s is the headline horizon.
                "markout_1s":  round(ps["markout_1s"], 2),
                "markout_5s":  round(ps["markout_5s"], 2),
                "markout_fills": ps["markout_fills"],
                # Message discipline (M7): order+cancel messages and the
                # order-to-trade ratio. High OTR = book-loading cancel/replace
                # spam; real venues cap it.
                "msgs": ps["msgs"],
                "otr":  round(ps["msgs"] / max(1, ps["trade_count"]), 1),
                # Market-making quality (M5): a pure sum of real dollar
                # components — closed P&L + passive rebate income − adverse
                # selection (1s markout) − inventory financing. No arbitrary
                # weights; rewards tight, well-hedged, rebate-capturing MM.
                "mm_score": round(
                    (self.portfolios[tid].realized_pnl
                     + self.portfolios[tid].total_rebates_earned
                     + ps["markout_1s"]
                     - self.portfolios[tid].total_carry_paid), 2)
                    if tid in self.portfolios else 0.0,
                # Reaction latency (µs, server-side, HFT variant). Additive:
                # absent/None on old consumers. Keys stay consistent across
                # server → leaderboard → dashboard.
                **self._latency_stats(tid),
            }
            for tid, ps in part_stats.items()
        ]
        # M6: P&L net of consumed latency (only when the instructor enables the
        # penalty — otherwise no field, so scoring is untouched by default).
        if config.LATENCY_PENALTY_PER_MS:
            for row in participants:
                p99_ms = (row.get("lat_p99_us") or 0.0) / 1000.0
                row["net_score"] = round(
                    row.get("mm_score", 0.0)
                    - config.LATENCY_PENALTY_PER_MS * p99_ms, 2)

        # M10 §10.11: per-team DV01 ($/bp) for the CURVE tab, rates weeks only.
        if self.scenario.flag("rates_enabled"):
            for row in participants:
                p = self.portfolios.get(row["team_id"])
                row["dv01"] = (round(instruments.portfolio_dv01(p, self.specs), 2)
                               if p else 0.0)
                if self.credit_derivs.active:       # M21: CREDIT card CS01 bars
                    row["cs01"] = (round(credit_integration.portfolio_cs01(
                        p, self.specs), 2) if p else 0.0)

        # M17 §17.7: the firm that owns each seat, in a firm week only.
        if self.firms.active and self.firms.seat_firm:
            for row in participants:
                fid = self.firms.seat_firm.get(row["team_id"])
                if fid:
                    row["firm"] = fid

        participants.sort(key=lambda x: x["volume"], reverse=True)

        return Leaderboard(
            traders=traders,
            brokers=brokers,
            exchange_fees=exchange_fees,
            tick=self.tick,
            participants=participants,
            connected_clients=list(self.clients.keys()),
            season=self._season_block(),
            # Protocol 2 (M10 §10.1): the day clock, published only while a
            # multi-asset week is on so every other payload is unchanged.
            day=self.day_index() if self._multi_asset_on() else 0,
        )

    def _multi_asset_on(self) -> bool:
        """True while the week turns on any multi-asset class flag."""
        return any(self.scenario.flag(f)
                   for f in scenario_mod.MULTI_ASSET_FLAGS)

    def _season_block(self) -> dict:
        """Cached season standings.

        _build_leaderboard() runs on every fill, and scoring walks the whole
        equity history, so this is recomputed only when a new snapshot lands
        (every SEASON_SNAPSHOT_TICKS) or the week changes.
        """
        if self._season_dirty or self._season_cache is None:
            pfs = self.portfolios
            if self.venue_owner_portfolios:
                pfs = {**self.venue_owner_portfolios, **self.portfolios}
            self._season_cache = scoring.build_season_block(
                self.equity_history, pfs, self.scenario,
                purchases=(self.purchase_ledger
                           if scoring.exclude_purchases_enabled() else None))
            if self.firms.history:
                # M17 §17.6: the firm table, only once a firm week has
                # snapshotted (no key at all before — byte-identical).
                self._season_cache["firms"] = self.firms.season_block()
            self._season_dirty = False
        return self._season_cache

    def _print_status(self) -> None:
        lb = self._build_leaderboard()
        w = 66
        print(f"\n  {'─' * w}")
        print(
            f"  Tick {self.tick:>6}   "
            f"Session: {'OPEN  ' if self.session_open else 'CLOSED'}   "
            f"Clients: {len(self.clients):>2}   "
            f"Trades: {self.trade_count:>4}"
        )
        print(f"  {'─' * w}")
        print(f"  {'Team':<22}  {'Role':<8}  {'Net Worth':>14}  {'Fees Paid':>10}")
        print(f"  {'─'*22}  {'─'*8}  {'─'*14}  {'─'*10}")
        for entry in lb.traders + lb.brokers:
            print(
                f"  {entry['team_id']:<22}  {entry['role']:<8}"
                f"  ${entry['net_worth']:>13,.2f}  ${entry['total_fees_paid']:>9,.2f}"
            )
        print(f"\n  Exchange fees collected: ${lb.exchange_fees:,.2f}")
        print(f"  {'─' * w}\n")

    def _spawn(self, coro: Any) -> None:
        """Run a coroutine in the background, keeping a reference to it."""
        task = asyncio.ensure_future(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _send(self, websocket: Any, message: Any) -> None:
        """Send a message to one client; silently ignore connection errors."""
        team_id = self.ws_to_team.get(websocket)
        req = _REQ.get()
        if (req is not None and req[1] and req[0] is websocket
                and (type(message) is OrderAck
                     or (type(message) is ErrorMsg and not message.order_id))
                and not message.cl_ord_id):
            # M15: the reply to the request being handled carries its id.
            message = message.model_copy(update={"cl_ord_id": req[1]})
        protocol = self.protocol.get(team_id, 1) if team_id else 1
        if protocol < 3 and type(message) in messages.PART3_MODELS:
            # Part III (§III.4): a firm message never reaches a client that
            # did not ask for protocol 3 — dropped, no error.
            logger.debug("protocol %d client %s: %s dropped", protocol,
                         team_id, type(message).__name__)
            return
        if protocol < 4 and type(message) in messages.PART4_MODELS:
            # Part IV (§IV.5): a PrimaryResult (M22) reaches protocol-4
            # connections only — dropped, no error, like a firm message.
            logger.debug("protocol %d client %s: %s dropped", protocol,
                         team_id, type(message).__name__)
            return
        self._record_owner_copy(message, team_id)
        await self._send_payload(team_id, websocket, messages.dump_json(
            message, protocol))

    async def _send_payload(self, team_id: str | None, websocket: Any,
                            payload: str) -> None:
        """Deliver one serialised message, honouring the team's latency tier.

        A delayed send is fired as a task rather than awaited, so one slow
        tier never holds up the match loop or anyone else's data.
        """
        delay = self.latency_for(team_id)
        if delay > 0:
            send_after = getattr(websocket, "send_after", None)
            if send_after is not None:
                # M15: an ordered connection (a FIX session) keeps one FIFO
                # under every latency tier — a Fill never overtakes its New.
                send_after(payload, delay)
                return
            self._spawn(self._delayed_send(websocket, payload, delay))
            return
        try:
            await websocket.send(payload)
        except Exception:
            pass

    async def _delayed_send(self, websocket: Any, payload: str,
                            delay: float) -> None:
        """Hold a message for `delay` seconds, then send it."""
        try:
            await asyncio.sleep(delay)
            await websocket.send(payload)
        except Exception:
            pass

    async def _broadcast(
        self, message: Any,
        skip_team: str | None = None,
        skip_ids: set[str] | None = None,
    ) -> None:
        """Send a message to all connected clients."""
        if type(message) in messages.PART3_MODELS or type(message) in messages.PART4_MODELS:
            # Part III (§III.4) / Part IV (§IV.5): protocol-3 (-4)
            # connections only; FIX sessions and the binary feed never carry
            # firm or primary-market messages.
            need = 4 if type(message) in messages.PART4_MODELS else 3
            if self._recorder is not None:
                self._record(message.model_dump_json())
            exclude = (skip_ids or set()) | ({skip_team} if skip_team else set())
            coros = [self._send(ws, message)
                     for tid, ws in list(self.clients.items())
                     if tid not in exclude and tid not in self._order_entry_only
                     and self.protocol.get(tid, 1) >= need]
            if coros:
                await asyncio.gather(*coros, return_exceptions=True)
            return
        if self.fix is not None:
            self.fix.on_broadcast(message)          # M15: session events
        # M15: the binary feed is encoded BEFORE the WebSocket fan-out.
        md_skip = self.md.on_broadcast(message) if self.md is not None else None
        payload = messages.dump_json(message, 1)
        self._record_broadcast(message, payload)
        exclude = (skip_ids or set())
        if skip_team:
            exclude = exclude | {skip_team}
        if self._order_entry_only:
            exclude = exclude | self._order_entry_only   # M15: FIX sessions
        if md_skip:                       # M15 §15.11: a binary-only region
            exclude = exclude | md_skip
        # Protocol-2 clients get the multi-asset form; everyone else the
        # pre-M8 payload, exactly as before.
        upgraded, coros_v2 = self._protocol2_sends(message, exclude)
        if upgraded:
            exclude = exclude | upgraded
        coros = [
            self._send_payload(tid, ws, payload)
            for tid, ws in list(self.clients.items())
            if tid not in exclude
        ]
        coros += coros_v2
        if coros:
            await asyncio.gather(*coros, return_exceptions=True)

    def _protocol2_sends(self, message: Any, exclude: set[str],
                         among: list[tuple[str, Any]] | None = None
                         ) -> tuple[set[str], list]:
        """Sends of the protocol-2 form of `message` to protocol-2 clients.

        Returns (their team ids, the send coroutines). Empty — and nothing
        serialised — for a message class with no multi-asset fields or when
        no client speaks protocol 2.
        """
        if type(message) not in messages.PART2_FIELDS:
            return set(), []
        # Every Part II field at its default (every equity snapshot): the v1
        # payload says the same thing to a v2 client, which fills defaults —
        # skip the second serialisation per broadcast.
        if not messages.has_part2_data(message):
            return set(), []
        targets = [(tid, ws) for tid, ws in (among if among is not None
                                             else list(self.clients.items()))
                   if tid not in exclude and self.protocol.get(tid, 1) >= 2]
        if not targets:
            return set(), []
        full = messages.dump_json(message, 2)
        return ({tid for tid, _ in targets},
                [self._send_payload(tid, ws, full) for tid, ws in targets])

    def _record_broadcast(self, message: Any, payload_v1: str) -> None:
        """Tape a broadcast: the v1 form unless a multi-asset field is set
        (shared/messages.py:record_json), reusing the v1 payload."""
        if self._recorder is None:
            return
        self._record(messages.record_json(message)
                     if messages.has_part2_data(message) else payload_v1)

    # ------------------------------------------------------------------
    # Session recording (replay with scripts/replay_session.py)
    # ------------------------------------------------------------------

    def _record(self, payload: str, aux: bool = False) -> None:
        """Append one message to the session recording (JSONL).

        Every line carries the engine `tick` as well as the wall clock, because
        the graded checks are expressed in ticks ("reacted within 60 ticks of
        the shock") while replay is expressed in seconds.

        `aux=True` marks a record that was NOT broadcast — an owner-only order
        ack/reject, a cancel, a connect/disconnect. Those lines exist so the
        tape shows what each team ATTEMPTED, not just what the market saw;
        scripts/replay_session.py skips them so replay stays a faithful
        re-run of the public feed.

        Stops (once, at WARNING) when the file passes config.RECORD_MAX_MB - a
        long hosted session must never fill the disk. Trading continues and the
        partial file is left on disk: it replays fine.
        """
        if self._recorder is None:
            return
        flag = ', "aux": true' if aux else ''
        line = (f'{{"ts": {time.time():.3f}, "tick": {self.tick}{flag}, '
                f'"msg": {payload}}}\n')
        try:
            self._recorder.write(line)
        except OSError as exc:
            logger.warning("Recording failed (%s) — disabled", exc)
            self._stop_recording()
            return
        self._record_bytes += len(line.encode("utf-8", "replace"))
        cap = self._record_cap_bytes()
        if cap and self._record_bytes > cap and not self._record_capped:
            self._record_capped = True      # log once, not once per frame
            logger.warning(
                "Session recording hit the %.0f MB cap (RECORD_MAX_MB) - "
                "recording stopped: %s", config.RECORD_MAX_MB,
                self._record_path or config.SESSIONS_DIR)
            self._stop_recording()

    def _record_aux(self, **record: Any) -> None:
        """Append one non-broadcast audit record to the tape (team ids only).

        Cheap when nothing is recording: we bail before serialising anything.
        """
        if self._recorder is None:
            return
        self._record(json.dumps(record), aux=True)

    def _record_owner_copy(self, message: Any, team_id: str | None) -> None:
        """Mirror an owner-only message into the tape, tagged with its team.

        Order acks and rejects are sent to the owning socket only, so a tape
        of broadcasts alone shows fills but never attempts — it cannot tell a
        bot that sat dead all session from one that tried every tick and was
        refused. The graded live-readiness bars need exactly that difference.

        Privacy: the team id and the reject CODE, never a token, never the
        team's resting size beyond what its own ack already states.
        """
        if self._recorder is None:
            return
        if isinstance(message, OrderAck):
            # The v1 form: M15's cl_ord_id never reaches the tape.
            self._record(messages.dump_json(message, 1), aux=True)
        elif isinstance(message, ErrorMsg):
            if not team_id:
                return      # pre-handshake error: no team to attribute it to
            self._record_aux(type="order_reject", team_id=team_id,
                             code=message.code, message=message.message)
        elif isinstance(message, SessionEvent) and message.event in _OWNER_AUDIT_EVENTS:
            self._record_aux(type="private_event", team_id=team_id or "",
                             event=message.event, data=message.data)

    @staticmethod
    def _record_cap_bytes() -> int:
        """config.RECORD_MAX_MB as a byte count (0 = uncapped)."""
        try:
            mb = float(config.RECORD_MAX_MB)
        except (TypeError, ValueError):
            return 0
        return int(mb * 1024 * 1024) if mb > 0 else 0

    def _start_recording(self, week: int | None = None) -> None:
        """Open a fresh recording file.

        week=None → the open-play recording tied to SESSION_OPEN/CLOSED, gated
        on config.RECORD_SESSIONS as it always was.

        week=N>0 → a graded live block: sessions/session_weekNN_<ts>.jsonl,
        written when RECORD_SESSIONS *or* config.RECORD_WEEKS is on. The
        hosted venue keeps one week-0 session open for days, so open-play
        recording is often off; Friday's block must be on the tape regardless.

        The file opens with a roll call — one PARTICIPANT record per already
        connected client — because a mid-session roll would otherwise start
        with nobody apparently connected.
        """
        if week:
            if not (config.RECORD_SESSIONS or config.RECORD_WEEKS):
                return
        elif not config.RECORD_SESSIONS:
            return
        self._stop_recording()
        os.makedirs(config.SESSIONS_DIR, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        # Two venues sharing sessions/ get the same set_week at the same
        # second from the season clock, and open(..., "w") would truncate
        # the other venue's tape. A STUDENT venue tags its files with its
        # port; the primary's names are exactly as they always were.
        if not config.is_primary_venue():
            stamp = f"{stamp}_p{config.PORT}"
        name = (f"session_week{week:02d}_{stamp}.jsonl" if week
                else f"session_{stamp}.jsonl")
        path = os.path.join(config.SESSIONS_DIR, name)
        # Line-buffered: the tape is the graded record of a live block, and a
        # venue that dies mid-session must not take the last 8 KB of evidence
        # with it. One small write per message is nothing next to the
        # WebSocket fan-out already happening on the same line.
        self._recorder = open(path, "w", buffering=1)
        self._record_bytes = 0
        self._record_path = path
        self._record_capped = False
        self._record_week = week
        logger.info("Recording session → %s", path)
        for tid in list(self.clients):
            if tid.startswith("observer:"):
                continue
            self._record_aux(type="participant", team_id=tid,
                             event="connected", roll_call=True)

    def _stop_recording(self) -> None:
        if self._recorder:
            self._recorder.close()
            self._recorder = None
        self._record_week = None

    def _roll_week_recording(self, week: int) -> None:
        """Start/stop the per-week tape when the teacher switches scenarios.

        Called BEFORE the WEEK_CHANGED broadcast so that event is the first
        line of the new file — the checker reads it as the start of the block.
        Switching to week 0 (back to open play) is a no-op here: set_week
        stops the tape AFTER its broadcast, so the file ends with the marker
        that ended the block. Re-setting the SAME week keeps the open tape.
        """
        if week <= 0 or week == self._record_week:
            return
        self._start_recording(week=week)


# ---------------------------------------------------------------------------
# Startup helpers
# ---------------------------------------------------------------------------

def _transport_of(conn: Any) -> str:
    """The transport a connection arrived on (M15): "fix" for a gateway
    session, "ws" for everything else. A connection-object attribute, never a
    wire field, so a WebSocket client cannot claim to be FIX. (A websockets
    connection has an asyncio `transport` attribute, hence the str check.)"""
    value = getattr(conn, "transport", None)
    return value if isinstance(value, str) else "ws"


def _get_local_ip() -> str:
    """Best-effort LAN IP detection (falls back to localhost)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def bind_target() -> tuple[str, int]:
    """The (address, port) this venue binds — the one place that decides.

    EXCHANGE_BIND (config.BIND, default 0.0.0.0), never EXCHANGE_HOST:
    EXCHANGE_HOST is the address CLIENTS dial and `make register` leaves the
    hosted arena's public IP there, which no student laptop can bind.
    """
    return config.BIND, config.PORT


def _print_startup(server: ExchangeServer) -> None:
    local_ip = _get_local_ip()
    symbols = " ".join(server.books)
    shocks = " ".join(s["id"] for s in server.registry.list_shocks())

    print()
    print("=" * 62)
    print("         AlgoArena Exchange Server")
    print("=" * 62)
    print(f"  Binding    : {config.BIND}:{config.PORT}   (EXCHANGE_BIND)")
    print(f"  WebSocket  : ws://{config.HOST}:{config.PORT}   (EXCHANGE_HOST — what clients dial)")
    print(f"  Local IP   : ws://{local_ip}:{config.PORT}   ← share with students")
    print(f"  Fee rate   : {config.FEE_RATE:.4f}  ({config.FEE_RATE*100:.2f}%)")
    if config.MAKER_TAKER_ENABLED:
        sched = config.resolve_venue_fees()
        net = (sched["taker"] - sched["rebate"]) * 10_000
        print(f"  Schedule   : taker {sched['taker'] * 10_000:.1f} bps  "
              f"rebate {sched['rebate'] * 10_000:.1f} bps  "
              f"net {net:.1f} bps   [{sched['source']}]")
    print(f"  Initial $  : ${config.INITIAL_CASH:,.0f} per team")
    print("-" * 62)
    print(f"  Symbols    : {symbols}")
    print(f"  Shocks     : {shocks[:52]}")
    print("=" * 62)
    print("  Waiting for participants...  Type 'help' for commands.")
    print("=" * 62)
    print()


def _print_cli_help(shocks: list) -> None:
    print("""
Teacher Commands
────────────────────────────────────────────────────────
  open              Open trading session  (activates bots)
  close             Close session + broadcast final leaderboard
  shock <id>        Apply a market shock
  shock list        List all registered shocks
  fees <rate>       Set fee rate  (e.g.  fees 0.002)
  status            Print current standings
  help              Show this message
  quit              Shut down the server
────────────────────────────────────────────────────────
""")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main() -> None:
    server = ExchangeServer()
    # M15 wire gateway: listeners exist only with WIRE_GATEWAY=true.
    gateway_tasks: list = []
    if config.WIRE_GATEWAY:
        from exchange import gateway
        gateway_tasks = gateway.start_gateway(server)

    # BIND, not HOST: EXCHANGE_HOST is where CLIENTS dial (routinely the
    # hosted arena's public IP, left in `.env` by `make register`), and trying
    # to bind that address is what stopped registered students from running
    # their own local venue. See shared/exchange_url.bind_line_once.
    bind_host, bind_port = bind_target()
    line = bind_line_once(bind_host, bind_port)
    if line:
        logger.info("%s", line)
    logger.info("Exchange binding %s:%s (clients dial ws://%s:%s)",
                bind_host, bind_port, config.HOST, bind_port)
    async with websockets.serve(server.handle_client, bind_host, bind_port):
        _print_startup(server)

        if config.SESSION_AUTOOPEN:
            await server.open_session()
            logger.info("SESSION_AUTOOPEN — session opened at startup")

        # TODO Level 6: Compute and broadcast VWAP; implement analytics endpoint

        try:
            await asyncio.gather(
                server._book_snapshot_loop(),
                server._leaderboard_loop(),
                server._markout_loop(),
                server._price_tick_loop(),
                server._teacher_cli(),
                *gateway_tasks,
            )
        except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
            pass

    logger.info("Exchange server stopped.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
