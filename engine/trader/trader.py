"""
trader/trader.py — AlgoArena trading bot template.

HOW IT WORKS
============

1. Connect & authenticate
   TraderBot opens a WebSocket to the exchange and sends a Handshake.
   You will immediately receive BookSnapshot messages for every symbol
   so your strategy has live data before the first tick fires.

2. Receive market data
   Two streams arrive continuously while the session runs:

   BookSnapshot  — the current order book for one symbol:
                   top bids, top asks, mid price, bid-ask spread.
                   MarketData stores every snapshot.

   TradeExecution — a confirmed trade (yours or someone else's).
                    Useful for tracking momentum and order flow.

3. Generate a trading signal
   Every TICK_INTERVAL_SEC the trading loop calls
   Strategy.generate_signal(market, portfolio).  It returns either
   None (do nothing this tick) or a Signal with symbol, side, qty,
   and a limit price.

4. Risk check
   Before any order leaves the bot, RiskManager.check_order() reviews it.
   Level 1: always approves.  Level 4: you implement position limits,
   cash checks, and a daily-loss halt.

5. Place the order
   If the signal passes risk, a PlaceOrder message goes to the exchange.
   The exchange replies with OrderAck (confirmed) or ErrorMsg (rejected).

6. Track P&L
   After every fill, the exchange sends a PortfolioUpdate containing your
   current cash, open positions, realised P&L, and net worth.
   Portfolio.apply_server_update() keeps your local copy in sync.

7. Session end
   When the teacher fires SESSION_CLOSED, the bot automatically flattens
   all open positions with market orders so your score is locked at
   fair-value prices.

WHERE TO FOCUS
==============
Your competitive edge lives entirely in Strategy.generate_signal().

Start by running Level 1 as-is — it just proves connectivity.  Once you
see fills coming through, comment out the Level 1 block and uncomment one
of the provided options (A–E).  Options A (momentum) and B (mean reversion)
are solid Level 3 starting points.  Everything above that is up to you.

Run:
    python -m trader.trader
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import websockets
import websockets.exceptions
from rich.console import Console
from rich.table import Table

import trader.config as config
from shared.exchange_url import connect_line_once
from shared.messages import (
    BookSnapshot,
    ErrorMsg,
    Handshake,
    Leaderboard,
    OrderAck,
    PlaceOrder,
    PortfolioUpdate,
    SecurityDef,
    SessionEvent,
    Signal,
    TradeExecution,
    parse_message,
)

logger = logging.getLogger(__name__)
_console = Console()


# ─────────────────────────────────────────────────────────────────────────────
# MarketData — live order book and price history
# ─────────────────────────────────────────────────────────────────────────────

class MarketData:
    """Live market state, updated continuously from exchange messages.

    All query methods return None (or 0.0) when data is unavailable, so
    your strategy can safely call them from the very first tick without
    guarding against KeyErrors.
    """

    def __init__(self) -> None:
        # symbol → {"bids": [[price, qty], ...], "asks": [...],
        #            "mid": float, "spread": float}
        self._books: dict[str, dict] = {}

        # Rolling mid-price history, max 200 ticks per symbol (oldest first).
        # Used by momentum and mean-reversion strategies.
        self._price_history: dict[str, deque] = {}

        # Recent confirmed trades — useful for flow analysis and VWAP.
        self._recent_trades: list[TradeExecution] = []

        # Multi-asset (protocol 2, see config.PROTOCOL): instrument specs from
        # SecurityDef and the latest BookSnapshot.instrument_mark per symbol.
        self._instruments: dict[str, dict] = {}
        self._marks: dict[str, dict] = {}
        # Rates weeks (M10): the venue's last CURVE_UPDATE per currency.
        self._curves: dict[str, dict] = {}

        # FX (M11): the venue's FX_UPDATE — currency → USD per unit, and
        # pair → mark.
        self._fx_rates: dict[str, float] = {}
        self._fx_pairs: dict[str, float] = {}
        # Options weeks (M12): the latest VOL_UPDATE per underlying.
        self._vols: dict[str, dict] = {}
        # Securitized weeks (M13): WATERFALL tables per deal (oldest first)
        # and each pool/tranche's FACTOR_UPDATE history.
        self._waterfalls: dict[str, list[dict]] = {}
        self._factors: dict[str, list[dict]] = {}
        # Credit weeks (M21): issuer → the CREDIT_EVENT / CDS_SETTLEMENT data.
        self._credit_events: dict[str, dict] = {}
        # World-market weeks (M14): symbol → region, region → phase, and the
        # latest REGION_STATUS payload.
        self._symbol_region: dict[str, str] = {}
        self._region_phase: dict[str, str] = {}
        self._region_status: dict = {}
        # World weeks (M16): the latest WORLD_STATUS payload.
        self._world: dict = {}
        # Private-capital weeks (M20): company → appraisal inputs at the
        # last period close (PRIVATE_MARKS / PRIVATE_DEAL events).
        self._private: dict[str, dict] = {}
        # Funding weeks (M24): the last MMF_NAV and CPI_PRINT payloads.
        self._mmf: dict = {}
        self._cpi: dict = {}

    # ------------------------------------------------------------------
    # Ingest exchange messages
    # ------------------------------------------------------------------

    def update_book(self, snapshot: BookSnapshot) -> None:
        """Store the latest order book for a symbol."""
        self._books[snapshot.symbol] = {
            "bids":   snapshot.bids,
            "asks":   snapshot.asks,
            "mid":    snapshot.mid_price,
            "spread": snapshot.spread,
        }
        if snapshot.mid_price > 0:
            hist = self._price_history.setdefault(snapshot.symbol, deque(maxlen=200))
            hist.append(snapshot.mid_price)
        if snapshot.instrument_mark:
            self._marks[snapshot.symbol] = dict(snapshot.instrument_mark)
        if getattr(snapshot, "region", ""):                 # M14
            self._symbol_region[snapshot.symbol] = snapshot.region
            if snapshot.region_phase:
                self._region_phase[snapshot.region] = snapshot.region_phase

    def update_instrument(self, defn: SecurityDef) -> None:
        """Store an instrument definition (SecurityDef, protocol 2)."""
        if defn.instrument:
            self._instruments[defn.id] = dict(defn.instrument)

    def update_curve(self, data: dict) -> None:
        """Store a CURVE_UPDATE payload ({currency, day, zeros, ...})."""
        if data and data.get("zeros"):
            self._curves[str(data.get("currency", "USD"))] = dict(data)

    def update_fx(self, data: dict) -> None:
        """Store an FX_UPDATE SessionEvent's rates and pair marks (M11)."""
        self._fx_rates.update({str(k): float(v)
                               for k, v in (data.get("rates") or {}).items()})
        self._fx_pairs.update({str(k): float(v)
                               for k, v in (data.get("pairs") or {}).items()})
    def update_vol(self, data: dict) -> None:
        """Store a VOL_UPDATE surface (options weeks)."""
        und = (data or {}).get("underlying")
        if und:
            self._vols[str(und)] = dict(data)

    def update_structured(self, event: str, data: dict) -> None:
        """Store a WATERFALL table or a FACTOR_UPDATE (securitized weeks)."""
        data = dict(data or {})
        if event == "WATERFALL" and data.get("deal"):
            hist = self._waterfalls.setdefault(str(data["deal"]), [])
            hist.append(data)
            del hist[:-120]
        elif event == "FACTOR_UPDATE" and data.get("symbol"):
            hist = self._factors.setdefault(str(data["symbol"]), [])
            hist.append(data)
            del hist[:-120]

    def update_regions(self, data: dict) -> None:
        """Store a REGION_STATUS SessionEvent (M14): phases, symbol map."""
        data = dict(data or {})
        self._region_status = data
        self._symbol_region.update({str(k): str(v) for k, v in
                                    (data.get("symbols") or {}).items()})
        for region, row in (data.get("regions") or {}).items():
            self._region_phase[str(region)] = str((row or {}).get("phase", ""))

    def update_world(self, event: str, data: dict) -> None:
        """Store a WORLD_STATUS (M16), or fold a CONVERTIBILITY change into it."""
        data = dict(data or {})
        if event == "WORLD_STATUS":
            self._world = data
        elif event == "CONVERTIBILITY" and data.get("currency"):
            conv = dict(self._world.get("convertibility") or {})
            conv[str(data["currency"])] = data
            self._world = {**self._world, "convertibility": conv}

    def update_trade(self, execution: TradeExecution) -> None:
        """Record a confirmed trade (ours or a counterparty's)."""
        self._recent_trades.append(execution)
        if len(self._recent_trades) > 500:
            self._recent_trades = self._recent_trades[-500:]

    # ------------------------------------------------------------------
    # Query interface used by Strategy
    # ------------------------------------------------------------------

    def symbols(self) -> list[str]:
        """All symbols for which we have received at least one book update."""
        return list(self._books.keys())

    def mid_price(self, symbol: str) -> float | None:
        """Current mid price ((best_bid + best_ask) / 2), or None."""
        book = self._books.get(symbol)
        return book["mid"] if book else None

    def best_bid(self, symbol: str) -> float | None:
        """Highest resting bid price, or None if the book is empty."""
        book = self._books.get(symbol)
        if not book or not book["bids"]:
            return None
        return book["bids"][0][0]

    def best_ask(self, symbol: str) -> float | None:
        """Lowest resting ask price, or None if the book is empty."""
        book = self._books.get(symbol)
        if not book or not book["asks"]:
            return None
        return book["asks"][0][0]

    def spread(self, symbol: str) -> float | None:
        """Current bid-ask spread in dollars, or None."""
        book = self._books.get(symbol)
        return book["spread"] if book else None

    def prices(self, symbol: str) -> list[float]:
        """Recent mid prices, oldest first.  Up to 200 values.

        This is the primary input for momentum and mean-reversion signals.
        The list grows longer as ticks accumulate — check len() before
        computing moving averages.
        """
        return list(self._price_history.get(symbol, []))

    def instrument(self, symbol: str) -> dict | None:
        """The instrument spec for `symbol` (asset_class, multiplier,
        tick_size, expiry_day, params …), or None if the venue has not sent
        one. Arrives only on a protocol-2 connection (ARENA_PROTOCOL=2).
        """
        spec = self._instruments.get(symbol)
        return dict(spec) if spec else None

    def mark(self, symbol: str) -> dict:
        """The venue's latest class analytics for `symbol` — for a commodity
        future {"spot", "carry", "days_to_expiry", "basis"}; for a bond
        {"yield", "dv01", "mod_duration", "accrued", "clean", "dirty",
        "spread_bp", ...}. Empty for an equity, or before the first
        protocol-2 snapshot.
        """
        return dict(self._marks.get(symbol) or {})

    def curve(self, currency: str = "USD"):
        """The venue's live zero curve for `currency` (a
        plugins.curves.rates.ZeroCurve: .zero(t), .df(t), .forward(t1, t2)),
        or None outside a rates week / before the first CURVE_UPDATE.
        """
        raw = self._curves.get(currency)
        if not raw:
            return None
        try:
            from plugins.curves.rates import ZeroCurve
            return ZeroCurve.from_dict(raw)
        except Exception:
            return None

    def fx(self, pair: str) -> float | None:
        """The venue's mark for an FX pair ("EURUSD" → USD per EUR), from
        the latest FX_UPDATE, else the pair's book mid; None if unknown."""
        px = self._fx_pairs.get(pair)
        return px if px else self.mid_price(pair)

    def fx_rate(self, ccy: str) -> float | None:
        """USD value of one unit of `ccy` (USD → 1.0), from the latest
        FX_UPDATE; None until the venue has published one. Never 1.0 for a
        currency it has not priced."""
        if ccy == "USD":
            return 1.0
        return self._fx_rates.get(ccy)
    def vol(self, underlying: str):
        """The venue's implied-vol surface for `underlying` (options weeks).

        A plugins.curves.vol.VolSurface — call .sigma(K, F, T) or read .atm /
        .skew — rebuilt from the latest VOL_UPDATE event; the raw dict when
        the surface class is unavailable; None before the first update.
        """
        d = self._vols.get(underlying)
        if not d:
            return None
        try:
            from plugins.curves.vol import VolSurface
            return VolSurface.from_dict(d)
        except Exception:
            return dict(d)

    def waterfall(self, deal: str) -> dict:
        """The latest WATERFALL allocation table of an ABS deal (securitized
        weeks): {period, defaults_count, loss, interest_paid, principal_paid,
        writeoffs, balances, factors, ratings, cumulative_loss_pct,
        trigger_active, ...} plus "history" (every period seen, oldest
        first). Empty before the first period.
        """
        hist = self._waterfalls.get(deal) or []
        if not hist:
            return {}
        return dict(hist[-1], history=[dict(h) for h in hist])

    def mbs(self, symbol: str) -> dict:
        """An MBS pool's (or tranche's) analytics: the venue's latest
        instrument_mark {price, factor, wal, eff_duration, cpr, oas_bp,
        dv01, ...} plus "factor_history" from FACTOR_UPDATE events.
        """
        out = dict(self._marks.get(symbol) or {})
        hist = self._factors.get(symbol)
        if hist:
            out["factor_history"] = [(h.get("day"), h.get("factor_after"))
                                     for h in hist]
        return out

    def cds(self, symbol: str) -> dict:
        """A CDS's (or index series') analytics — the venue's latest
        instrument_mark (credit weeks): {par_spread_bp, upfront_pts, rpv01,
        cs01 ($/bp per contract), hazard, survival_5y, recovery, accrued,
        basis_bp, rating, factor, ...}. Empty before the first snapshot."""
        return dict(self._marks.get(symbol) or {})

    def etf(self, symbol: str) -> dict:
        """An ETF's analytics (ETF weeks, M22) — the venue's latest
        instrument_mark plus the basket per creation unit: {nav (official,
        last day boundary), inav (this tick), premium_bp, band_bp (inside it
        closing a premium costs more than it pays), basket {symbol: qty per
        CU}, cu_shares, cash_per_share, shares_out, basket_value,
        tracking_diff_bp}. Empty before the first snapshot."""
        m = dict(self._marks.get(symbol) or {})
        if not m:
            return {}
        spec = self._instruments.get(symbol) or {}
        basket = (spec.get("params") or {}).get("basket")
        if basket:
            m["basket"] = dict(basket)
        return m

    def credit(self, issuer: str) -> dict:
        """One issuer's credit (credit weeks): {rating, spread_bp, hazard,
        recovery, basis_bp, defaulted} from its single-name CDS mark (and the
        credit event, once there is one). Empty if the issuer has no CDS."""
        m = self._marks.get(f"CDS_{issuer}_5Y") or {}
        ev = self._credit_events.get(issuer) or {}
        if not m and not ev:
            return {}
        from_idx = {0: "GOVT", 1: "AAA", 2: "AA", 3: "A", 4: "BBB", 5: "BB",
                    6: "B", 7: "CCC"}
        r = m.get("rating")
        return {"rating": from_idx.get(int(r)) if r is not None and r >= 0 else None,
                "spread_bp": m.get("par_spread_bp"), "hazard": m.get("hazard"),
                "recovery": ev.get("final_price", 0) / 100.0 if "final_price" in ev
                else m.get("recovery"),
                "basis_bp": m.get("basis_bp"),
                "defaulted": bool(m.get("defaulted") or ev)}

    def vix(self) -> float | None:
        """ARENA_VIX (vol weeks): the 30-day variance replication on the
        ARENA10 surface, from the latest ARENA10 VOL_UPDATE; None before
        the first one (or in a week without vol products)."""
        v = (self._vols.get("ARENA10") or {}).get("vix")
        return float(v) if v is not None else None

    def vx_curve(self) -> list[tuple[str, float, float, float | None]]:
        """The VX term structure (vol weeks): [(symbol, days to expiry,
        fair, book mid)], ARENA_VIX first at 0 days, then VX1, VX2."""
        rows = (self._vols.get("ARENA10") or {}).get("vx_curve") or []
        return [(str(r[0]), float(r[1]), float(r[2]),
                 float(r[3]) if r[3] is not None else None) for r in rows]

    def varswap(self, symbol: str) -> dict:
        """A variance swap's analytics (vol weeks): {strike_fair, mark,
        realised_to_date, remaining_days, vega, ...} — the venue's latest
        instrument_mark. Empty before the first snapshot."""
        return dict(self._marks.get(symbol) or {})

    def repo(self) -> dict:
        """The funding market (funding weeks, M24) from the repo books'
        instrument_mark: {policy, srf, rrp, gc (rates in %), specials
        {symbol: rate %}, specialness_bp, short_interest, haircut_mult,
        gc_widen_bp}. The corridor is [rrp, srf]: the house central bank
        lends without limit at srf and borrows at rrp. Empty in other weeks."""
        gc = self._marks.get("REPO_GC_ON") or {}
        if not gc:
            return {}
        out = {k: gc.get(k) for k in ("policy", "srf", "rrp", "gc", "specialness_bp",
                                      "short_interest", "haircut_mult", "gc_widen_bp")}
        out["specials"] = {sym: m.get("fair") for sym, m in self._marks.items()
                           if sym.startswith("REPO_SPEC_") and m}
        return out

    def mmf(self) -> dict:
        """The house money-market fund (funding weeks): {nav, shadow_nav,
        wla, regime, gated, fee, broken, shares_out, aum} from the last
        MMF_NAV (BREAK_THE_BUCK / MMF_GATE update it). Empty before one."""
        return dict(self._mmf)

    def inflation(self) -> dict:
        """CPI and TIPS (funding weeks): {cpi, index_ratio, breakeven
        {tenor: rate}, breakeven_bp (UST10Y − TIPS10Y), real_yield,
        surprise_bp of the last print}. Empty in other weeks."""
        t = self._marks.get("TIPS10Y") or {}
        if not t and not self._cpi:
            return {}
        out = {"cpi": self._cpi.get("cpi", t.get("cpi")),
               "index_ratio": t.get("index_ratio"),
               "breakeven": dict(self._cpi.get("breakeven") or {}),
               "breakeven_bp": t.get("breakeven_bp"),
               "real_yield": t.get("real_yield"),
               "surprise_bp": self._cpi.get("surprise_bp")}
        return out

    def update_funding(self, event: str, data: dict) -> None:
        """Store an MMF_NAV / BREAK_THE_BUCK / MMF_GATE / CPI_PRINT (M24)."""
        data = dict(data or {})
        if event == "CPI_PRINT":
            self._cpi = data
        elif event == "MMF_NAV":
            self._mmf = data
        elif event == "BREAK_THE_BUCK":
            self._mmf.update({"broken": True, "nav": data.get("nav"),
                              "shadow_nav": data.get("shadow_nav")})
        elif event == "MMF_GATE":
            self._mmf.update({"gated": data.get("gated"), "fee": data.get("fee")})
    def _convertible_bond(self, symbol: str) -> dict:
        """A convertible bond's analytics (hybrid weeks, M25; reached through
        convertible(symbol) below) — the venue's latest
        instrument_mark: {parity, conversion_price, premium_pct, bond_floor,
        delta_shares (per bond), gamma, vega ($/vol pt per bond), cs01 ($/bp
        per bond), clean, dirty, accrued, call_notice, call_schedule,
        put_schedule}. Empty before the first snapshot."""
        m = dict(self._marks.get(symbol) or {})
        if not m:
            return {}
        p = (self._instruments.get(symbol) or {}).get("params") or {}
        m["call_schedule"] = ({"start_day": p.get("call_start_day"),
                               "price": p.get("call_price")}
                              if p.get("call_price") is not None else {})
        m["put_schedule"] = ({"day": p.get("put_day"), "price": p.get("put_price")}
                             if p.get("put_price") is not None else {})
        return m

    def preferred(self, symbol: str) -> dict:
        """A preferred's analytics (hybrid weeks, M25): {ytw, perp_value,
        call_value, yield, next_dividend (day), accrued_div, suspended}.
        Empty before the first snapshot."""
        return dict(self._marks.get(symbol) or {})

    def note(self, symbol: str) -> dict:
        """A structured note's term sheet and marks (structured weeks, M26):
        {template, terms, s0, issuer, estimated_value (the published,
        risk-free value per 100 / per share), holder_value (the venue mark:
        discounted at the issuer's spread), issuer_spread_bp,
        barrier_distance, knocked, next_observation, maturity_day,
        unit_value}. Empty for a symbol that is not a note."""
        spec = self._instruments.get(symbol) or {}
        params = dict(spec.get("params") or {})
        if spec.get("asset_class") != "note" and not params.get("template"):
            return {}
        m = dict(self._marks.get(symbol) or {})
        return {"template": params.get("template"), "terms": dict(params.get("terms") or {}),
                "s0": params.get("s0"), "issuer": params.get("issuer"),
                "estimated_value": m.get("estimated_value", params.get("estimated_value")),
                "holder_value": m.get("holder_value"),
                "issuer_spread_bp": m.get("issuer_spread_bp", params.get("fund_bp")),
                "barrier_distance": m.get("barrier_distance"),
                "knocked": bool(m.get("knocked")),
                "next_observation": m.get("next_observation"),
                "maturity_day": params.get("maturity_day"),
                "unit_value": spec.get("multiplier")}

    def combo(self, symbol: str) -> dict:
        """A multi-leg instrument (spread weeks, M27; protocol 4): {legs
        [[symbol, ratio], ...], net_mark (Σ ratio × leg mark), implied_out
        {bid, ask} (the net you could sell / buy at right now by trading the
        legs on their own books)}. A combo's prices are NET prices — they can
        be negative. Empty before its SecurityDef arrives."""
        spec = self._instruments.get(symbol) or {}
        legs = (spec.get("params") or {}).get("legs")
        if spec.get("asset_class") != "combo" or not legs:
            return {}
        m = self._marks.get(symbol) or {}
        return {"legs": [[leg.get("symbol"), leg.get("ratio")] for leg in legs],
                "net_mark": m.get("net_mark"),
                "implied_out": {"bid": m.get("implied_bid"), "ask": m.get("implied_ask")}}

    def update_credit(self, event: str, data: dict) -> None:
        """Store a CREDIT_EVENT / CDS_SETTLEMENT (credit weeks)."""
        data = dict(data or {})
        issuer = str(data.get("issuer") or "")
        if issuer:
            self._credit_events.setdefault(issuer, {}).update(data)

    def private(self, company: str) -> dict:
        """A private company's appraisal inputs at the last period close
        (private-capital weeks): {ebitda, multiple, value, per_share, comp,
        beta_m, shares, sector, status, day}. Empty before the first
        PRIVATE_MARKS event. The per-tick fundamental is not published."""
        return dict(self._private.get(company) or {})

    def update_private(self, data: dict) -> None:
        """Store a PRIVATE_MARKS (or PRIVATE_DEAL) payload (M20)."""
        for name, row in ((data or {}).get("companies") or {}).items():
            self._private[str(name)] = dict(row)
        if (data or {}).get("company") and (data or {}).get("ebitda") is not None:
            self._private.setdefault(str(data["company"]), {}).update(dict(data))

    def greeks(self, symbol: str) -> dict:
        """Per-share greeks of one listed option: {delta, gamma, vega
        (per vol point), theta (per day), iv_mark, iv_last, T, …}. Empty for
        anything else (or before the first protocol-2 snapshot)."""
        return self.mark(symbol) if "delta" in (self._marks.get(symbol) or {}) else {}

    def chain(self, underlying: str) -> list[str]:
        """Listed option contracts on `underlying` (symbols, sorted)."""
        out = {s for s, spec in self._instruments.items()
               if spec.get("asset_class") == "option"
               and spec.get("underlying") == underlying}
        out |= {s for s in self._books if s.startswith(underlying + "_")
                and s.split("_")[-1][:1] in ("C", "P")}
        return sorted(out)

    def region(self, symbol: str) -> str | None:
        """World-market weeks (M14): where `symbol` trades — "TOKYO",
        "LONDON", "US" or "FX" (24h). None outside a regions week."""
        return self._symbol_region.get(symbol)

    def region_phase(self, region_or_symbol: str) -> str | None:
        """A region's session phase ("closed", "preopen", "open",
        "preclose") — pass a region or a symbol. None if unknown."""
        region = self._symbol_region.get(region_or_symbol, region_or_symbol)
        return self._region_phase.get(region)

    def is_open(self, symbol: str) -> bool:
        """False only when `symbol`'s region is known to be closed (the venue
        would reject MARKET_CLOSED). Always True outside a regions week."""
        return self.region_phase(symbol) != "closed"

    def session(self, region: str) -> dict:
        """A region's session from the last REGION_STATUS (M16): phase,
        next_open, next_close, holidays, and — for a region that has them —
        breaks / auctions as [start, end) ticks of the day. {} if unknown."""
        row = (self._region_status.get("regions") or {}).get(region)
        return dict(row) if row else {}

    def world(self) -> dict:
        """The last WORLD_STATUS (M16 world weeks): preset, regions,
        convertibility, connect, flow factors, T+N names. {} otherwise."""
        return dict(self._world)

    def convertible(self, ccy: str) -> dict:
        """A controlled currency's convertibility (M16): {open, next_window,
        tax_bps, queue_depth, capacity_left_usd}. {} for a free currency.

        Hybrid weeks (M25): given a convertible BOND's symbol instead
        ("CB_TSLA_3Y"), its analytics — {parity, conversion_price,
        premium_pct, bond_floor, delta_shares, gamma, vega, cs01, clean,
        dirty, accrued, call_notice, call_schedule, put_schedule}."""
        spec = self._instruments.get(ccy) or {}
        if spec.get("asset_class") == "convertible" or str(ccy).startswith("CB_"):
            return self._convertible_bond(ccy)
        row = (self._world.get("convertibility") or {}).get(ccy)
        if not row:
            return {}
        return {k: row.get(k) for k in ("open", "next_window", "tax_bps",
                                        "queue_depth", "capacity_left_usd")}

    def region_status(self) -> dict:
        """The latest REGION_STATUS payload: session_tick, tick_in_day,
        regions {phase, next_open, next_close, holidays, volume_today, …},
        symbols, adr {mark, fair, basis_bp}. Empty outside a regions week."""
        return dict(self._region_status)

    def order_book_imbalance(self, symbol: str) -> float:
        """Signed measure of whether buyers or sellers dominate.

        Returns a float in [-1, +1]:
          +1  → all volume is on the bid (strong buy pressure)
          -1  → all volume is on the ask (strong sell pressure)
           0  → balanced book or no data

        Formula: (bid_volume - ask_volume) / (bid_volume + ask_volume)
        """
        book = self._books.get(symbol)
        if not book:
            return 0.0
        bid_vol = sum(qty for _, qty in book["bids"])
        ask_vol = sum(qty for _, qty in book["asks"])
        total = bid_vol + ask_vol
        return (bid_vol - ask_vol) / total if total else 0.0

    # ═══════════════════════════════════════════
    # LEVEL 6 TODO: VWAP
    #
    # Implement vwap(symbol, window_sec) -> float | None
    # Volume-Weighted Average Price over recent confirmed trades.
    # A price above VWAP suggests bullish momentum; below suggests bearish.
    #
    # Hint — _recent_trades is a list[TradeExecution].
    # Each TradeExecution has: symbol, price, quantity.
    # You'll need to attach a timestamp when storing trades.
    #
    # Pseudocode:
    #   import time
    #   cutoff = time.time() - window_sec
    #   relevant = [t for t in self._recent_trades
    #               if t.symbol == symbol and t.timestamp >= cutoff]
    #   if not relevant:
    #       return None
    #   total_value = sum(t.price * t.quantity for t in relevant)
    #   total_qty   = sum(t.quantity for t in relevant)
    #   return total_value / total_qty
    # ═══════════════════════════════════════════


# ─────────────────────────────────────────────────────────────────────────────
# Portfolio — local P&L tracker, synced from server
# ─────────────────────────────────────────────────────────────────────────────

class Portfolio:
    """Local mirror of the exchange's authoritative portfolio record.

    The exchange is always the source of truth.  Call apply_server_update()
    whenever a PortfolioUpdate arrives to keep this object in sync.

    can_buy / can_sell are fast local pre-checks.  The exchange will still
    reject orders that fail its own validation — these are just early filters
    to avoid unnecessary round-trips.
    """

    def __init__(self) -> None:
        self.team_id: str = config.TEAM_ID
        self.cash: float = config.STARTING_CASH
        self.positions: dict[str, int] = {}
        self.realized_pnl: float = 0.0
        self.total_fees_paid: float = 0.0
        self._unrealized_pnl: float = 0.0
        self._net_worth: float = config.STARTING_CASH
        # Earned-leverage / margin telemetry (0 unless the venue runs with
        # LEVERAGE_ENABLED). gross_exposure = |notional| of equity positions;
        # leverage = gross/equity; margin_ratio = equity/gross; borrowed =
        # financed notional; max_leverage = your level's leverage cap.
        self.gross_exposure: float = 0.0
        self.leverage: float = 0.0
        self.margin_ratio: float = 0.0
        self.borrowed: float = 0.0
        self.max_leverage: float = 0.0
        # Multi-asset telemetry (protocol 2): margin tied up by futures and
        # options, and per-underlying greeks {delta, gamma, vega, theta}.
        self.margin_used: float = 0.0
        self.greeks: dict[str, dict] = {}
        # Credit weeks (M21): the book's CS01 in $/bp (+ bought protection).
        self._cs01: float = 0.0
        # Per-currency settled cash and (M16 world weeks) net pending
        # settlement per currency.
        self.cash_by_ccy: dict[str, float] = {}
        self.pending_by_ccy: dict[str, float] = {}
        # ETF weeks (M22): request_id → {symbol: qty} you pledged to a
        # pending creation / redemption (released when its result arrives).
        self.encumbered: dict[str, dict[str, int]] = {}
        # Funding weeks (M24): your open repo tickets, ticket id → the
        # REPO_TICKET payload (side borrow|lend, rate, collateral, …).
        self._repo_tickets: dict[str, dict] = {}

    def apply_server_update(self, update: PortfolioUpdate) -> None:
        """Sync all fields from an authoritative PortfolioUpdate message."""
        self.cash = update.cash
        self.positions = dict(update.positions)
        self.realized_pnl = update.realized_pnl
        self.total_fees_paid = update.total_fees_paid
        self._unrealized_pnl = update.unrealized_pnl
        self._net_worth = update.net_worth
        self.gross_exposure = getattr(update, "gross_exposure", 0.0)
        self.leverage = getattr(update, "leverage", 0.0)
        self.margin_ratio = getattr(update, "margin_ratio", 0.0)
        self.borrowed = getattr(update, "borrowed", 0.0)
        self.max_leverage = getattr(update, "max_leverage", 0.0)
        self.margin_used = getattr(update, "margin_used", 0.0)
        self.greeks = dict(getattr(update, "greeks", None) or {})
        self._cs01 = float(getattr(update, "cs01", 0.0) or 0.0)       # M21
        self.cash_by_ccy = dict(getattr(update, "cash_by_ccy", None) or {})
        self.pending_by_ccy = dict(getattr(update, "pending_by_ccy", None) or {})

    def available(self, symbol: str) -> int:
        """What you may sell or deliver of `symbol` now (ETF weeks): your
        position less what your pending primary requests pledged."""
        held = sum(int(d.get(symbol, 0)) for d in self.encumbered.values())
        return max(0, int(self.positions.get(symbol, 0)) - held)

    def repo_tickets(self) -> list[dict]:
        """Your open repo tickets (funding weeks): [{ticket, symbol, side
        borrow|lend, contracts, notional, rate, status open|failed,
        start_day, maturity_day, collateral {bond: qty pledged}}]. The
        pledged bonds are encumbered — you cannot sell them."""
        return [dict(t) for t in self._repo_tickets.values()]

    def update_repo_ticket(self, data: dict) -> None:
        """Store a REPO_TICKET (M24): open / failed kept, closed dropped."""
        tid = str((data or {}).get("ticket") or "")
        if not tid:
            return
        if data.get("status") in ("open", "failed"):
            self._repo_tickets[tid] = dict(data)
        else:
            self._repo_tickets.pop(tid, None)

    def cs01(self) -> float:
        """Your book's CS01 in $ per bp of credit spread (credit weeks):
        positive when you hold bought protection. 0.0 without a CDS."""
        return self._cs01

    def settled_cash(self, ccy: str = "USD") -> float:
        """Settled cash in one currency (M16; USD falls back to `cash`)."""
        if ccy in self.cash_by_ccy:
            return float(self.cash_by_ccy[ccy])
        return float(self.cash) if ccy == "USD" and not self.cash_by_ccy else 0.0

    def pending(self, ccy: str) -> float:
        """Net pending settlement in one currency (M16 T+N / T+2 legs)."""
        return float(self.pending_by_ccy.get(ccy, 0.0))

    def convertible(self, ccy: str) -> float:
        """What you could convert out of `ccy` now (M16 §16.5): settled cash
        less what you already owe. Exact when a currency's pending legs all
        have one sign, conservative otherwise — the venue decides."""
        return self.settled_cash(ccy) + min(0.0, self.pending(ccy))

    def net_worth(self, market: MarketData) -> float:  # noqa: ARG002
        """Current net worth — cash + mark-to-market value of all positions."""
        return self._net_worth

    def unrealized_pnl(self, market: MarketData) -> float:  # noqa: ARG002
        """Current unrealised P&L (marked to exchange reference prices)."""
        return self._unrealized_pnl

    def can_buy(self, symbol: str, qty: int, price: float) -> bool:
        """True if we have enough cash to buy qty shares at price.

        Includes a small buffer for transaction fees (≈0.1%).
        """
        return self.cash >= price * qty * 1.001

    def can_sell(self, symbol: str, qty: int) -> bool:
        """True if we hold at least qty shares of symbol (no short selling)."""
        return self.positions.get(symbol, 0) >= qty

    def log_status(self, market: MarketData) -> None:
        """Print a formatted portfolio snapshot to the terminal."""
        table = Table(title=f"Portfolio — {self.team_id}", show_lines=False)
        table.add_column("Symbol", style="bold")
        table.add_column("Qty",       justify="right")
        table.add_column("Mid $",     justify="right")
        table.add_column("Mkt Value", justify="right")

        for sym, qty in sorted(self.positions.items()):
            if qty == 0:
                continue
            mid = market.mid_price(sym) or 0.0
            table.add_row(sym, str(qty), f"{mid:.2f}", f"{qty * mid:,.2f}")

        _console.print(table)

        real_c = "green" if self.realized_pnl >= 0 else "red"
        unr_c = "green" if self._unrealized_pnl >= 0 else "red"
        _console.print(
            f"Cash: [bold]${self.cash:,.2f}[/bold]  "
            f"Net Worth: [bold]${self._net_worth:,.2f}[/bold]  "
            f"Realized: [{real_c}]{self.realized_pnl:+,.2f}[/{real_c}]  "
            f"Unrealized: [{unr_c}]{self._unrealized_pnl:+,.2f}[/{unr_c}]  "
            f"Fees paid: {self.total_fees_paid:.2f}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# RiskManager — pre-flight checks before every order
# ─────────────────────────────────────────────────────────────────────────────

class RiskManager:
    """Gates every order before it is sent to the exchange.

    Level 1: all orders pass.
    Level 4: implement real limits using the TODO block below.

    check_order returns (approved: bool, reason: str).
    When approved=False the reason is logged and the order is dropped.
    """

    def check_order(
        self,
        symbol: str,
        side: str,
        qty: int,
        price: float,
        portfolio: Portfolio,
        market: MarketData,
    ) -> tuple[bool, str]:
        """Approve or reject an order before it leaves the bot."""

        # Level 1: unconditionally approve every order.
        return True, "ok"

        # ═══════════════════════════════════════════
        # LEVEL 4 TODO: Real Risk Checks
        #
        # Implement the three guards below in order.
        # Delete the `return True, "ok"` line above first.
        #
        # ── Check 1: Position size limit ──────────────────────────────────
        # current = portfolio.positions.get(symbol, 0)
        # new_pos = current + qty if side == "buy" else current - qty
        # if abs(new_pos) > config.MAX_POSITION_SIZE:
        #     return False, (
        #         f"position limit: {abs(new_pos)} shares would exceed "
        #         f"MAX_POSITION_SIZE={config.MAX_POSITION_SIZE}"
        #     )
        #
        # ── Check 2: Cash / inventory sufficiency ─────────────────────────
        # if side == "buy" and not portfolio.can_buy(symbol, qty, price):
        #     return False, f"insufficient cash ({portfolio.cash:.2f})"
        # if side == "sell" and not portfolio.can_sell(symbol, qty):
        #     return False, f"insufficient position ({portfolio.positions.get(symbol, 0)} held)"
        #
        # ── Check 3: Daily loss halt ───────────────────────────────────────
        # total_loss = -(portfolio.realized_pnl + portfolio._unrealized_pnl)
        # if total_loss >= config.MAX_DAILY_LOSS:
        #     return False, (
        #         f"daily loss limit reached: ${total_loss:,.0f} >= "
        #         f"MAX_DAILY_LOSS=${config.MAX_DAILY_LOSS:,.0f}"
        #     )
        #
        # return True, "ok"
        # ═══════════════════════════════════════════

    def check_stop_loss(
        self,
        symbol: str,
        entry_price: float,
        current_price: float,
        side: str,
    ) -> bool:
        """Return True if this position should be closed to limit losses.

        Level 1: never triggers.
        """
        return False

        # ═══════════════════════════════════════════
        # LEVEL 4 TODO: Stop-Loss Check
        #
        # Close a position automatically when it has lost more than
        # STOP_LOSS_PCT of its entry value.
        #
        # For a long position (we bought — side == "buy"):
        #   The price fell below our entry.
        #   loss_pct = (entry_price - current_price) / entry_price
        #   return loss_pct >= config.STOP_LOSS_PCT
        #
        # For a short position (we sold — side == "sell"):
        #   The price rose above our entry.
        #   loss_pct = (current_price - entry_price) / entry_price
        #   return loss_pct >= config.STOP_LOSS_PCT
        # ═══════════════════════════════════════════


# ─────────────────────────────────────────────────────────────────────────────
# Strategy — YOUR COMPETITIVE EDGE LIVES HERE
# ─────────────────────────────────────────────────────────────────────────────

class Strategy:
    """
    ════════════════════════════════════════════════════════════════════════
    THIS IS WHERE YOU BUILD YOUR EDGE.
    ════════════════════════════════════════════════════════════════════════

    Implement generate_signal() to return a Signal when you want to trade,
    or None to sit out this tick.

    A Signal needs:  symbol, side ("buy"/"sell"), quantity, price (limit).

    The Level 1 starter below proves your bot is wired up correctly.
    Comment it out and enable one of the options below once you're ready
    to compete.
    """

    def generate_signal(
        self, market: MarketData, portfolio: Portfolio
    ) -> Signal | None:
        """Return a trading signal for this tick, or None."""

        # ── LEVEL 1: Connectivity test ────────────────────────────────────────
        #
        # This is NOT a real strategy.  It fires randomly 10% of ticks and
        # places a single-share order just to confirm end-to-end connectivity:
        #   connect → receive book → place order → get fill → see P&L update.
        #
        # Buys at the best ask and sells at the best bid so the order always
        # crosses the spread and fills immediately.
        #
        # Once you see "Fill: bought/sold" in the logs, comment this block
        # out and replace it with a real strategy from the options below.
        # ─────────────────────────────────────────────────────────────────────
        if random.random() < 0.7:
            return None                           # idle 70% of ticks (~1 order/1.5s)

        candidates = [s for s in market.symbols() if market.best_ask(s) is not None]
        if not candidates:
            return None

        symbol = random.choice(candidates)

        # Buy if flat (lift the ask), sell if long (hit the bid)
        if portfolio.positions.get(symbol, 0) == 0:
            ask = market.best_ask(symbol)
            return Signal(symbol=symbol, side="buy", quantity=1, price=ask)
        elif portfolio.can_sell(symbol, 1):
            bid = market.best_bid(symbol)
            if bid is None:
                return None
            return Signal(symbol=symbol, side="sell", quantity=1, price=bid)
        return None
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION A: Momentum (Level 3) ──────────────────────────────────────
        #
        # Theory: when the short-term moving average crosses above the long-term
        # one, the asset is trending up → buy.  The reverse → sell.
        #
        # Parameters: short window = 5, long window = 20, buffer = 0.3%
        # to filter out noise and avoid whipsaw trades.
        #
        # for symbol in market.symbols():
        #     hist = market.prices(symbol)
        #     if len(hist) < 20:
        #         continue                          # not enough history yet
        #
        #     short_ma = sum(hist[-5:])  / 5
        #     long_ma  = sum(hist[-20:]) / 20
        #     mid      = market.mid_price(symbol)
        #
        #     if short_ma > long_ma * 1.003:        # uptrend → buy
        #         if portfolio.can_buy(symbol, 5, mid):
        #             return Signal(symbol=symbol, side="buy",  quantity=5, price=mid)
        #
        #     elif short_ma < long_ma * 0.997:      # downtrend → sell
        #         if portfolio.can_sell(symbol, 5):
        #             return Signal(symbol=symbol, side="sell", quantity=5, price=mid)
        # return None
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION B: Mean Reversion (Level 3) ───────────────────────────────
        #
        # Theory: when a price has moved unusually far from its average,
        # it tends to snap back.  Use a z-score to measure "how unusual."
        #
        #   z = (current_price - mean_20) / std_20
        #   z < -1.5 → oversold → buy (expect bounce)
        #   z >  1.5 → overbought → sell (expect drop)
        #
        # for symbol in market.symbols():
        #     hist = market.prices(symbol)
        #     if len(hist) < 20:
        #         continue
        #
        #     window = hist[-20:]
        #     mean   = sum(window) / 20
        #     var    = sum((x - mean) ** 2 for x in window) / 19  # sample var
        #     if var == 0:
        #         continue
        #     z   = (market.mid_price(symbol) - mean) / var ** 0.5
        #     mid = market.mid_price(symbol)
        #
        #     if z < -1.5 and portfolio.can_buy(symbol, 5, mid):   # oversold
        #         return Signal(symbol=symbol, side="buy",  quantity=5, price=mid)
        #     if z >  1.5 and portfolio.can_sell(symbol, 5):       # overbought
        #         return Signal(symbol=symbol, side="sell", quantity=5, price=mid)
        # return None
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION C: Order Book Imbalance (Level 6) ──────────────────────────
        #
        # Theory: when buy orders heavily outnumber sell orders, price pressure
        # is upward.  Trade in the direction of imbalance before it moves.
        #
        #   imbalance = (bid_volume - ask_volume) / (bid_volume + ask_volume)
        #   imbalance ∈ [-1, +1]
        #
        # for symbol in market.symbols():
        #     imb = market.order_book_imbalance(symbol)
        #     mid = market.mid_price(symbol)
        #     if mid is None:
        #         continue
        #
        #     if imb >  0.4 and portfolio.can_buy(symbol, 5, mid):  # buyers dominate
        #         return Signal(symbol=symbol, side="buy",  quantity=5, price=mid,
        #                       confidence=imb)
        #     if imb < -0.4 and portfolio.can_sell(symbol, 5):      # sellers dominate
        #         return Signal(symbol=symbol, side="sell", quantity=5, price=mid,
        #                       confidence=abs(imb))
        # return None
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION D: Pairs / Relative Value (Level 6) ────────────────────────
        #
        # Theory: if one asset has lagged the broader market, it should
        # eventually catch up.  Buy the laggard, sell the leader.
        #
        # syms = [s for s in market.symbols() if market.mid_price(s) is not None]
        # if not syms:
        #     return None
        # avg = sum(market.mid_price(s) for s in syms) / len(syms)
        # if avg == 0:
        #     return None
        #
        # for symbol in syms:
        #     mid   = market.mid_price(symbol)
        #     ratio = mid / avg
        #
        #     if ratio < 0.95 and portfolio.can_buy(symbol, 5, mid):   # lagging
        #         return Signal(symbol=symbol, side="buy",  quantity=5, price=mid,
        #                       confidence=min(1.0, (0.95 - ratio) * 20))
        #     if ratio > 1.05 and portfolio.can_sell(symbol, 5):       # leading
        #         return Signal(symbol=symbol, side="sell", quantity=5, price=mid,
        #                       confidence=min(1.0, (ratio - 1.05) * 20))
        # return None
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION F: Multi-Venue Smart Order Routing (Level 6) ──────────────
        #
        # Theory: when the same symbol trades on several exchanges, quotes
        # drift apart. Route each order to the venue with the best price —
        # or capture the difference outright (buy cheap venue, sell rich one).
        #
        # LEVEL 6 TODO: connect this bot to a second exchange (see how
        # EXCHANGE_URLS works in broker/config.py for the pattern), keep a
        # book per venue, and before sending any order compare the venues'
        # best bid/ask. What is your edge net of taker fees on both legs?
        # When is it better to rest post_only on one venue instead?
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION E: Your Own Strategy (Level 3+) ────────────────────────────
        #
        # This is intentionally open-ended.  Ideas to get you started:
        #
        #   Technical indicators (all computable from market.prices(symbol)):
        #     RSI, MACD, Bollinger Bands, ATR, Volume-Profile
        #
        #   Machine learning (train offline, predict live):
        #     from sklearn.linear_model import LogisticRegression
        #     Store the trained model in __init__; call .predict() here.
        #     Features: returns, spread, imbalance, recent-trade counts.
        #
        #   Event-driven (react to teacher's shock events):
        #     Store SessionEvent messages in __init__.
        #     When you see "SHOCK: flash_crash", tighten risk or flatten.
        #
        #   Market making (compete with the broker!):
        #     Post bids and asks, earn the spread.
        #     You'll need to track your resting orders like BrokerBot does.
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION G: Trading the event calendar (Level 5) ────────────────────
        #
        # From week 3 the exchange runs a market calendar. Scheduled earnings,
        # economic prints, and dividends are ANNOUNCED IN ADVANCE — you are
        # told the tick and the size range, but never the direction. Two ways
        # to see them:
        #
        #   1. SessionEvent  event="CALENDAR"        (at session open, and
        #      again shortly before each event; see _handle_session_event)
        #   2. HTTP          GET /api/calendar       on the dashboard host
        #
        # When an event fires you get event="CALENDAR_EVENT" carrying the
        # resolved `pct`. Crucially the move does NOT land in one tick: it
        # ramps over ~15 ticks, overshoots by ~30%, then settles back.
        #
        # LEVEL 5 TODO: decide what to do with foreknowledge of TIMING alone.
        # Options to think through, in order of difficulty:
        #   - Risk-off: flatten before an event so you are not the one holding
        #     the position when it moves. What does that cost you in missed P&L?
        #   - Trade the ramp: once CALENDAR_EVENT tells you the direction, the
        #     move still has most of its path left. How late is too late, once
        #     you pay the taker fee both ways?
        #   - Fade the overshoot: the ramp peaks above the final level. Can you
        #     detect the turn without curve-fitting one event?
        # Measure each idea in the simulator before you trust it — the season
        # report's shock-attribution table exists for exactly this.
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION H: Futures — hedging and the roll (Level 7) ───────────────
        #
        # Multi-asset weeks list cash-settled futures: the index future
        # ARENA10 and commodity months such as CL1 (front) / CL2 (next).
        # A contract has a multiplier (one CL contract = 1,000 barrels), posts
        # margin instead of paying the notional, and EXPIRES: the venue
        # announces SessionEvent "ROLL" a couple of days ahead, cash-settles
        # every open position at the mark on "EXPIRY", and the second month
        # then becomes the front (a "LISTING" event names the rename).
        # market.instrument(symbol) and market.mark(symbol) carry the terms
        # and the carry model's inputs on a protocol-2 connection.
        #
        # LEVEL 7 TODO: Hedge your equity basket with a future; roll before
        # expiry. Work out how many contracts offset your basket's dollar
        # exposure (mind the multiplier), keep that hedge as the basket
        # changes, and move it into the next month before the front expires
        # rather than letting it be settled. What does each roll cost you,
        # and when in the notice window is it cheapest?
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION I: Listed options (Level 8) ────────────────────────────────
        #
        # Options weeks list calls and puts on NVDA, AAPL, TSLA (American,
        # physical delivery: 100 shares per contract at the strike) and on
        # ARENA10 (European, cash-settled). Symbols read <und>_<days>D_<C|P>K,
        # e.g. NVDA_7D_C180. The venue marks every contract at its model value
        # and publishes, on a protocol-2 connection, market.greeks(symbol)
        # (per share: delta, gamma, vega per vol point, theta per day),
        # market.vol(underlying) (the surface, refreshed by VOL_UPDATE),
        # market.chain(underlying) and portfolio.greeks (your net delta in
        # shares per underlying). Short options are margined by a scenario
        # scan of your whole book on that underlying (portfolio.margin_used).
        # In-the-money contracts are exercised automatically at expiry.
        #
        # LEVEL 8 TODO: Sell a covered call; keep net delta inside a band;
        # explain your theta. Decide which strike and expiry to write against
        # shares you hold, keep |portfolio.greeks[und]["delta"]| inside your
        # DELTA_BAND as the stock moves, and account in your write-up for how
        # much of your P&L was time decay and how much was the stock.
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION J: Follow the sun (world weeks) ───────────────────────────
        #
        # A hint block, not a level. World weeks run many markets on one day
        # clock: Tokyo, Hong Kong (with a lunch break), Shanghai (only through
        # Connect), Mumbai, Johannesburg, Frankfurt (a midday auction),
        # London, São Paulo, New York and the 24h FX book. market.session(
        # region) tells you a region's phase and next open, market.region(
        # symbol) where a name trades, and market.world() the preset. In an
        # emerging-markets week some currencies convert only inside a daily
        # window, sale proceeds settle two days later, and
        # portfolio.convertible(ccy) is what you could take home today —
        # market.convertible(ccy) says when the window opens.
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION K: Credit default swaps (credit weeks) ─────────────────────
        #   MarketData.credit(issuer) gives each issuer's spread, hazard and recovery;
        #   MarketData.cds(symbol) the CDS mark, upfront and CS01. Decide what you are
        #   paid to carry and what a default would cost you, and size so your CS01 and
        #   jump-to-default fit your limits. When a bond's spread and its CDS spread
        #   disagree, find out whether the gap pays for its funding before trading it.
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION L: Relative value — ETFs (Level 12) ────────────────────────
        #
        # ETF weeks list ARENA10_ETF (100 shares of each ARENA-10 member per
        # 1,000-share creation unit), UST_ETF and, in some weeks, CORP_ETF and
        # SEMI_ETF. market.etf(symbol) gives the iNAV, the premium and the band;
        # portfolio.available(symbol) what you may still sell.
        #
        # TODO Level 12 — Relative value: price a wrapper against what it holds.
        #   MarketData.etf() gives you an ETF's iNAV and the band inside which
        #   closing a premium costs more than it pays. Trade the ETF against its
        #   basket only outside that band, and size it so you can carry both legs;
        #   if you are an authorized participant, close the gap through create()/
        #   redeem() instead. Then (credit weeks): the CDS against its bond. In your
        #   write-up, give the band you computed and how often the price left it.
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION M: Volatility products (vol weeks) ─────────────────────────────
        #   MarketData.vix() is computed from the same surface that marks the
        #   options; MarketData.vx_curve() shows whether the futures sit above or
        #   below it. Decide whether you are paid for carrying the curve and what a
        #   spike costs you; size so the margin scan's crash-plus-spike scenario fits.
        #   For a variance swap, compare what you can expect to realise with the strike.
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION N: Funding and inflation (funding weeks) ───────────────────────
        #   MarketData.repo() shows the corridor, general collateral and the
        #   specials; your open tickets and encumbered bonds are in your Portfolio.
        #   Fund a position only with collateral you can keep posting through a
        #   haircut increase, and know what a squeeze costs you if you are short.
        #   MarketData.inflation() gives the index ratio and breakevens: decide what a
        #   CPI surprise does to a TIPS-versus-Treasury position before the print.
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION O: Convertibles and preferreds (hybrid weeks) ──────────────────
        #   MarketData.convertible() gives parity, the bond floor, the premium and the
        #   delta. A convertible is a bond plus an option on the stock with credit
        #   risk in between: decide which of the three you are being paid for, and
        #   hedge the others. Know what a call notice does to a bond trading above
        #   its call price, and what a rate rally does to a callable preferred.
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION P: Structured notes (structured weeks) ─────────────────────────
        #   MarketData.note() gives each note's terms, its estimated value and the
        #   issuer's spread. Before you buy, write the note as a bond plus options
        #   and price the pieces; know where the barrier is and who owns it. If your
        #   firm is the issuing bank, your margin is earned on day one; the rest of
        #   your P&L is how well you hedge what you sold.
        # ─────────────────────────────────────────────────────────────────────

        # ── OPTION Q: Spreads and early exercise (spread weeks) ───────────────────
        #   A combo symbol trades the net price of its legs as one order; the venue
        #   fills both legs or neither. Use it when the spread, not the level, is your
        #   view. If you hold an American option, Trader.exercise() is now yours to
        #   call: compare what you give up (time value) with what you gain (a
        #   dividend, interest) before you use it — and if you are short, expect it.
        # ─────────────────────────────────────────────────────────────────────


# ─────────────────────────────────────────────────────────────────────────────
# FirmPolicy — firm weeks only (Part III). A bot that never subclasses it is
# unaffected.
# ─────────────────────────────────────────────────────────────────────────────

class FirmPolicy:
    """The decisions a firm makes on top of its seats' trading (firm weeks).

    In a firm week your team's seats are owned by a firm: one balance sheet
    over all of them, limits that apply to the seats TOGETHER, and a score on
    the firm's NAV per unit. The arena SDK (arena.Firm) asks this class for
    the firm-level decisions; every method below has a do-nothing default, so
    an unmodified policy changes nothing.
    """

    # TODO Level 9 — Run the fund (hedge-fund weeks): your seats now manage
    #   outside money. Investors read your NAV per unit, its Sharpe, its drawdown
    #   and how long your record is, and they move capital at every period close.
    #   Decide a target leverage and state it (set_target_leverage); keep the
    #   fund's gross under the prime broker's line; when on_firm_event brings a
    #   REDEMPTION, raise the cash before its due tick yourself rather than let
    #   the venue sell for you. Explain in your write-up how the fees and the
    #   high-water mark changed what your investors earned.

    def target_leverage(self) -> float | None:
        """The gross leverage the fund will run at (Level 9). None = no view."""
        return None

    def on_redemption(self, amount: float, due_tick: int) -> None:
        """Investors asked for `amount` back by `due_tick` (Level 9)."""

    # TODO Level 10 — Run the balance sheet (bank weeks): your broker seat is a
    #   bank's market-making desk, funded by deposits and wholesale money, and
    #   your bank lends to hedge funds against collateral. Set a deposit rate
    #   that keeps your funding without paying away your margin; set prime-
    #   brokerage spreads and haircuts that earn on client loans without lending
    #   against collateral you cannot sell; keep your capital ratio above the
    #   buffer through a client default, and say in your write-up what you would
    #   have cut first when it fell.

    def deposit_rate(self, curve: Any) -> float | None:
        """The rate the bank pays depositors (Level 10). None = keep it."""
        return None

    def pb_terms(self, clients: dict) -> dict | None:
        """Prime-brokerage spreads and haircuts per client (Level 10)."""
        return None

    # TODO Level 11 — Run the private fund (private-capital weeks): your firm
    #   commits investors' money to companies that do not trade. Choose which
    #   deals to invest in and how much to call, and when; your investors see
    #   only the appraisal, which moves slowly. Exit through a trade sale or an
    #   IPO (anchor it, and live with the lockup), distribute the proceeds through
    #   the waterfall, and in your write-up compare your fund's reported returns
    #   with its desmoothed ones: what did the smoothing hide?

    def on_capital_call(self, company: str, amount: float) -> float | None:
        """How much of `amount` to call for `company` now (Level 11)."""
        return None

    def exit_plan(self, companies: dict) -> dict | None:
        """Which holdings to exit, and how (trade sale / IPO) (Level 11)."""
        return None

    def note_terms(self, market: Any) -> dict | None:
        """Structured weeks (a bank): the note to issue next — {template,
        underlying, terms, units, window_ticks, issuer_margin} for
        arena.Firm.issue_note, inside the week's bounds. None = issue nothing."""
        return None

    # TODO Level 13 — Match the liabilities (insurer and pension weeks): your
    #   firm owes money in the future — claims or pensions — and the venue values
    #   those promises on the curve every tick. Measure your liabilities' rate
    #   (and, for pensions, inflation) sensitivity, decide what fraction to hedge
    #   and with what (bonds, swaps, TIPS), and keep your solvency or funded
    #   ratio above its threshold through a rate rally and a claims event. In
    #   your write-up, give the hedge ratio you chose and what it cost in return.

    def liability_hedge(self, firm: Any, market: Any) -> dict | None:
        """The hedge you want against your liabilities now (Level 13):
        e.g. {"hr": 0.8, "orders": [...]}. None = no change."""
        return None

    def on_claim(self, amount: float, due_tick: int) -> None:
        """A catastrophe claim: `amount` is due in cash by `due_tick` (Level 13)."""


# ─────────────────────────────────────────────────────────────────────────────
# TraderBot — WebSocket client that ties everything together
# ─────────────────────────────────────────────────────────────────────────────

class TraderBot:
    """Connect to the exchange, receive data, trade, track P&L.

    Composes MarketData, Portfolio, RiskManager, and Strategy.
    You should only need to edit Strategy; the plumbing here stays fixed.
    """

    def __init__(self) -> None:
        self.market    = MarketData()
        self.portfolio = Portfolio()
        self.risk      = RiskManager()
        self.strategy  = Strategy()

        self._ws: Any = None
        self._session_open = False
        # Wire protocol for the Handshake (ARENA_PROTOCOL; the arena SDK
        # raises it to 3 for a bot with firm hooks).
        self.protocol: int = config.PROTOCOL

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    async def connect(self) -> None:
        """Open a WebSocket to the exchange and send the Handshake."""
        # Say which venue we are dialling and WHERE that address came from,
        # once per venue — a stale EXCHANGE_HOST in `.env` (written by
        # `make register`) otherwise sends a "local" bot to the hosted arena
        # and the only symptom is a handshake timeout. Logged before
        # connect() so the line is there even when the connect never returns.
        line = connect_line_once(config.EXCHANGE_URL)
        if line:
            logger.info("%s", line)
        self._ws = await websockets.connect(config.EXCHANGE_URL)
        hs = Handshake(team_id=config.TEAM_ID, role="trader", level=1,
                       token=config.ARENA_TOKEN, protocol=self.protocol)
        await self._ws.send(hs.model_dump_json())
        logger.info("Connected to %s as %s (trader)", config.EXCHANGE_URL, config.TEAM_ID)

    async def _send(self, msg: Any) -> None:
        """Send a Pydantic message to the exchange."""
        try:
            await self._ws.send(msg.model_dump_json())
        except websockets.exceptions.ConnectionClosed:
            logger.debug("Could not send %s — connection closed", type(msg).__name__)

    # ------------------------------------------------------------------
    # Incoming message dispatcher
    # ------------------------------------------------------------------

    async def listen(self) -> None:
        """Receive exchange messages and route them to the right handlers.

        Runs until the WebSocket closes.
        """
        async for raw in self._ws:
            try:
                msg = parse_message(json.loads(raw))
            except (KeyError, ValueError) as exc:
                logger.warning("Unrecognised message: %s", exc)
                continue

            if isinstance(msg, BookSnapshot):
                self.market.update_book(msg)

            elif isinstance(msg, TradeExecution):
                self.market.update_trade(msg)
                self._on_trade(msg)

            elif isinstance(msg, PortfolioUpdate):
                self.portfolio.apply_server_update(msg)
                logger.debug("Portfolio: net_worth=%.2f", msg.net_worth)
                self._on_portfolio_update(msg)

            elif isinstance(msg, SessionEvent):
                if msg.event == "VOL_UPDATE":
                    self.market.update_vol(msg.data or {})
                await self._on_session_event(msg)

            elif isinstance(msg, OrderAck):
                logger.debug("Ack: %s %d %s @ %.4f",
                             msg.side, msg.quantity, msg.symbol, msg.price)

            elif isinstance(msg, ErrorMsg):
                logger.warning("Exchange error [%s]: %s", msg.code, msg.message)

            elif isinstance(msg, Leaderboard):
                self._on_leaderboard(msg)

            elif isinstance(msg, SecurityDef):
                self.market.update_instrument(msg)

            else:
                await self._on_other_message(msg)

    async def _on_other_message(self, msg: Any) -> None:
        """Hook for message types this template does not handle (the arena
        SDK routes the Part III firm messages here). Default: ignore."""

    def _on_portfolio_update(self, msg: PortfolioUpdate) -> None:
        """Hook after each PortfolioUpdate (the arena SDK routes on_greeks)."""

    def _on_trade(self, msg: TradeExecution) -> None:
        """Log fills that belong to our team."""
        if msg.buyer_id == config.TEAM_ID:
            logger.info("Fill: bought %d %s @ %.4f (fee=%.4f)",
                        msg.quantity, msg.symbol, msg.price, msg.fee / 2)
        elif msg.seller_id == config.TEAM_ID:
            logger.info("Fill: sold   %d %s @ %.4f (fee=%.4f)",
                        msg.quantity, msg.symbol, msg.price, msg.fee / 2)

    async def _on_session_event(self, msg: SessionEvent) -> None:
        if msg.event == "CURVE_UPDATE":
            # Rates weeks: the venue's curve, every few ticks — stored, not
            # logged (see MarketData.curve).
            self.market.update_curve(msg.data or {})
            return
        if msg.event == "FX_UPDATE":
            # M11: FX rates every few ticks — stored, not printed.
            self.market.update_fx(msg.data or {})
            return
        if msg.event in ("WATERFALL", "FACTOR_UPDATE"):
            # M13: stored for market.waterfall() / market.mbs().
            self.market.update_structured(msg.event, msg.data or {})
        if msg.event in ("CREDIT_EVENT", "CDS_SETTLEMENT"):
            # M21: stored for market.credit().
            self.market.update_credit(msg.event, msg.data or {})
        if msg.event in ("MMF_NAV", "BREAK_THE_BUCK", "MMF_GATE", "CPI_PRINT"):
            # M24: stored for market.mmf() / market.inflation().
            self.market.update_funding(msg.event, msg.data or {})
            if msg.event == "MMF_NAV":
                return
        if msg.event == "REPO_TICKET":
            # M24: your tickets, for portfolio.repo_tickets().
            self.portfolio.update_repo_ticket(msg.data or {})
            return
        if msg.event in ("PRIVATE_MARKS", "PRIVATE_DEAL"):
            # M20: stored for market.private().
            self.market.update_private(msg.data or {})
            if msg.event == "PRIVATE_MARKS":
                return
        if msg.event == "REGION_STATUS":
            # M14: regional sessions every few ticks — stored, not printed
            # (see MarketData.region / region_phase / is_open).
            self.market.update_regions(msg.data or {})
            return
        if msg.event in ("WORLD_STATUS", "CONVERTIBILITY"):
            # M16: world weeks — stored, not printed (market.world(),
            # market.convertible(ccy)).
            self.market.update_world(msg.event, msg.data or {})
            return
        logger.info("Session event: %s — %s", msg.event, msg.message)
        if msg.event == "SESSION_PREOPEN":
            # Limit orders may rest into the opening auction. Marketable
            # types are rejected by the venue until the cross.
            self._session_open = True
            _console.print("[yellow]◌  Pre-open — auction builds[/yellow]")
        elif msg.event == "SESSION_OPEN":
            self._session_open = True
            _console.print("[bold green]▶  Session open — trading begins[/bold green]")
        elif msg.event == "SESSION_CLOSED":
            self._session_open = False
            _console.print("[bold red]■  Session closed — flattening positions[/bold red]")
            await self.flatten_all_positions()
        else:
            # Shocks, calendar announcements, dividends, week changes and
            # liquidations all arrive here as SessionEvents. The ones worth
            # storing:
            #
            #   CALENDAR        msg.data["events"]  — upcoming events: kind,
            #                   symbol, tick, magnitude_range. NO direction.
            #   CALENDAR_EVENT  msg.data["pct"]     — an event just fired; the
            #                   move ramps in over data["ramp_ticks"].
            #   DIVIDEND        msg.data["amount_per_share"] — cash settled,
            #                   price marked down ex-dividend.
            #   SHOCK           a teacher-injected move (also ramped).
            #
            # LEVEL 5 TODO: keep the announced calendar somewhere your Strategy
            # can read it (see OPTION G in Strategy.generate_signal) and decide
            # how your risk should change as an event approaches.
            _console.print(f"[yellow]Session: {msg.event} — {msg.message}[/yellow]")

    def _on_leaderboard(self, msg: Leaderboard) -> None:
        """Log our ranking each time the leaderboard is broadcast."""
        for entry in msg.traders:
            if entry.get("team_id") == config.TEAM_ID:
                _console.print(
                    f"[cyan]Tick {msg.tick}[/cyan]  "
                    f"rank=#{entry.get('rank', '?')}  "
                    f"net_worth=${entry.get('net_worth', 0):,.2f}  "
                    f"realized_pnl={entry.get('realized_pnl', 0):+,.2f}"
                )
                break

    # ------------------------------------------------------------------
    # Trading loop
    # ------------------------------------------------------------------

    async def trading_loop(self) -> None:
        """Every TICK_INTERVAL_SEC: signal → risk check → place order.

        The session must be open before any order is sent.
        Strategy exceptions are caught so a buggy signal never crashes the bot.
        """
        while True:
            await asyncio.sleep(config.TICK_INTERVAL_SEC)

            if not self._session_open:
                continue

            # Ask the strategy what to do this tick.
            try:
                signal = self.strategy.generate_signal(self.market, self.portfolio)
            except Exception:
                logger.exception("Strategy raised an exception — skipping tick")
                continue

            if signal is None:
                continue

            # Gate the signal through risk management.
            approved, reason = self.risk.check_order(
                signal.symbol, signal.side, signal.quantity, signal.price,
                self.portfolio, self.market,
            )
            if not approved:
                logger.info("Order blocked [%s]: %s", signal.symbol, reason)
                continue

            await self._place_order(signal)

    async def _place_order(self, signal: Signal) -> None:
        """Send a limit order to the exchange."""
        await self._send(PlaceOrder(
            team_id=config.TEAM_ID,
            symbol=signal.symbol,
            side=signal.side,
            order_type="limit",
            price=signal.price,
            quantity=signal.quantity,
        ))
        logger.debug("Placed: %s %d %s @ %.4f",
                     signal.side, signal.quantity, signal.symbol, signal.price)

    # ------------------------------------------------------------------
    # Session end
    # ------------------------------------------------------------------

    async def flatten_all_positions(self) -> None:
        """Close every open position with a market order.

        Called automatically on SESSION_CLOSED.  Market orders ensure we
        exit even if the book is thin — the exchange cancels any unfilled
        remainder rather than leaving it resting.
        """
        for symbol, qty in list(self.portfolio.positions.items()):
            if qty == 0:
                continue
            side = "sell" if qty > 0 else "buy"
            size = abs(qty)
            logger.info("Flattening: %s %d %s at market", side, size, symbol)
            await self._send(PlaceOrder(
                team_id=config.TEAM_ID,
                symbol=symbol,
                side=side,
                order_type="market",
                price=0.0,          # ignored by exchange for market orders
                quantity=size,
            ))

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Connect to the exchange and run, reconnecting automatically on drop."""
        _print_startup()
        retry_delay = 3.0
        while True:
            try:
                await self.connect()
                self._session_open = False   # reset gate on each reconnect
                self.market = MarketData()   # clear stale book state
                # listen() ends when the connection drops — by RAISING on an
                # abnormal drop, but by RETURNING when the venue closes
                # cleanly (a restarting exchange sends a close frame, so the
                # `async for` just ends). gather()-ing it with the infinite
                # trading loop therefore hung forever on clean closes and the
                # bot never reconnected: the trading loop must die with the
                # connection.
                listener = asyncio.create_task(self.listen())
                trading = asyncio.create_task(self.trading_loop())
                try:
                    await listener
                finally:
                    trading.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await trading
                logger.warning(
                    "Exchange closed the connection — reconnecting in %.0fs",
                    retry_delay)
            except websockets.exceptions.ConnectionClosed as exc:
                logger.warning("Exchange connection closed: %s — reconnecting in %.0fs", exc, retry_delay)
            except OSError as exc:
                logger.warning("Could not reach exchange: %s — retrying in %.0fs", exc, retry_delay)
            except Exception:
                logger.exception("Unexpected error — reconnecting in %.0fs", retry_delay)
            finally:
                if self._ws:
                    # close() is idempotent; the legacy `.closed` attribute
                    # is gone in websockets >= 12 (this line only runs on the
                    # reconnect path, which the hang bug kept unreachable).
                    with contextlib.suppress(Exception):
                        await self._ws.close()
            await asyncio.sleep(retry_delay)


# ─────────────────────────────────────────────────────────────────────────────
# Startup banner
# ─────────────────────────────────────────────────────────────────────────────

def _print_startup() -> None:
    _console.print()
    _console.print("[bold cyan]╔══════════════════════════════════════════════╗[/bold cyan]")
    _console.print("[bold cyan]║       AlgoArena — Trader Bot                 ║[/bold cyan]")
    _console.print("[bold cyan]╠══════════════════════════════════════════════╣[/bold cyan]")
    _console.print(
        f"[bold cyan]║[/bold cyan]  Team:     [bold]{config.TEAM_ID:<34}[/bold][bold cyan]║[/bold cyan]"
    )
    _console.print(
        f"[bold cyan]║[/bold cyan]  Exchange: {config.EXCHANGE_URL:<34}[bold cyan]║[/bold cyan]"
    )
    # Cash is deliberately not printed here: the exchange grants each bot its
    # registered allocation at connect (the local STARTING_CASH is only a
    # fallback), and printing the wrong number confused every first-timer.
    _console.print(
        f"[bold cyan]║[/bold cyan]  Cash:     set at connect"
        f"  Tick: {config.TICK_INTERVAL_SEC:.1f}s"
        f"{'':>8}[bold cyan]║[/bold cyan]"
    )
    _console.print("[bold cyan]╚══════════════════════════════════════════════╝[/bold cyan]")
    _console.print()


# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    asyncio.run(TraderBot().run())
