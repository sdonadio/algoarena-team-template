"""
exchange/options_engine.py — the venue side of listed options (M12).

One OptionsEngine per ExchangeServer (``server.options``). It owns:

* the vol surfaces (exchange/vol_state.py, ``server.vol_state``);
* the per-tick repricing of every listed contract in ONE vectorised call per
  model — a CRR lattice for the American (single-name) contracts
  (``crr_chain_greeks``: price + Δ Γ vega θ for all of them at once) and a
  vectorised BSM for the European (index) ones;
* the per-contract analytics published as ``BookSnapshot.instrument_mark``
  ``{mark, delta, gamma, vega, theta, iv_last, iv_mark, intrinsic, T}``
  (per share; vega per vol point, theta per trading day);
* the per-team greeks per underlying (``PortfolioUpdate.greeks``) and the
  inputs the span_lite margin scan reads (exchange/margin.py);
* the vol events (``vol_crush`` / ``vol_spike``) and the teacher's
  ``bump_vol``; the swap book (exchange/swap_engine.py) hangs off it too.

Inert unless a scenario enables ``options_enabled`` (or ``swaps_enabled``):
with no contracts, no surfaces and no swaps, ``on_tick`` returns at once and
no message is ever sent, so the equity path is byte-identical.

The mark of an option is the MODEL value (blend weight 0, like a future's
index mark): the book is free to trade away from it, which is the visible
"edge" a vol trader hunts. A fill moves the book, not the mark.

Inputs per contract (§12.2):

* ``S``  the underlying's venue mark (``server.ref_prices[underlying]``);
* ``T``  years to expiry on M10's day clock ``(expiry_day − day) / 252``
  (day fractional inside a scored block), or on the M9 tick bridge
  ``(expiry_tick − session_tick) / TICKS_PER_DAY / 252`` when the listing
  gave an explicit ``expiry_ticks``; floored at one tick
  ``1 / (252 · TICKS_PER_DAY)``;
* ``r``  ``_rate_source(server)(T)``: M10's ``market_state.curves["USD"]``
  zero rate when that exists, else ``config.OPTIONS_FLAT_RATE`` (0.045);
* ``q``  Σ dividends on the calendar inside ``T`` / S / T;
* ``σ``  ``surface.sigma(K, F, T)`` with ``F = S·e^{(r−q)T}``.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Callable

import numpy as np

import exchange.config as config
import plugins.instruments.options as opt
from exchange.vol_state import VolState
from shared.messages import SessionEvent

logger = logging.getLogger("exchange.server")

#: Session events the dashboard / SDK handle (dispatch tables).
VOL_EVENTS = ("vol_crush", "vol_spike")


# ---------------------------------------------------------------------------
# Market-state interface (M10 seam)
# ---------------------------------------------------------------------------

def _usd_curve(server: Any) -> Any:
    """M10's live USD ZeroCurve — ``server.market_state.curves["USD"]`` (the
    registry-shared MarketState every venue has since M10) — else None."""
    ms = getattr(server, "market_state", None)
    if ms is None:
        return None
    curve = None
    if hasattr(ms, "curve") and callable(ms.curve):
        try:
            curve = ms.curve("USD")
        except Exception:
            curve = None
    if curve is None:
        curves = getattr(ms, "curves", None)
        if curves is None and isinstance(ms, dict):
            curves = ms.get("curves")
        if isinstance(curves, dict):
            curve = curves.get("USD")
    return curve if curve is not None and hasattr(curve, "zero") else None


def _rate_source(server: Any) -> Callable[[float], float]:
    """Continuously-compounded zero rate ``r(T)`` for the pricers.

    M10's ``server.market_state.curves["USD"]`` (a ZeroCurve with ``zero(t)``
    and ``df(t)``); the flat ``config.OPTIONS_FLAT_RATE`` (0.045) only as the
    last resort — a week without rates_enabled has no curve.
    """
    curve = _usd_curve(server)
    if curve is not None:
        def zero(t: float) -> float:
            try:
                return float(curve.zero(max(float(t), 1e-6)))
            except Exception:
                return float(config.OPTIONS_FLAT_RATE)
        return zero
    rate = float(config.OPTIONS_FLAT_RATE)
    return lambda t: rate


def _df_source(server: Any) -> Callable[[float], float]:
    """Discount function ``df(t)`` (the swap pricer's curve)."""
    curve = _usd_curve(server)
    if curve is not None and hasattr(curve, "df"):
        def df(t: float) -> float:
            return float(curve.df(max(0.0, float(t))))
        return df
    zero = _rate_source(server)
    return lambda t: math.exp(-zero(t) * t)


# ---------------------------------------------------------------------------
# Clocks
# ---------------------------------------------------------------------------

def session_tick(server: Any) -> int:
    """Ticks since the session opened (0 while it is closed)."""
    if not getattr(server, "session_open", False):
        return 0
    return max(0, int(server.tick) - int(getattr(server, "session_open_tick", 0)))


def min_T() -> float:
    """One tick, in years: the floor on time to expiry."""
    return 1.0 / (252.0 * max(1, config.TICKS_PER_DAY))


def day_clock_now(server: Any) -> float:
    """M10's day index, fractional inside the day (theta decays per tick in
    a scored block; frozen in open play, like the day clock itself)."""
    import exchange.day_clock as day_clock
    try:
        day = float(server.day_index())
    except Exception:
        return 0.0
    try:
        if not day_clock.frozen(server):
            tpd = day_clock.ticks_per_day()
            day += (day_clock.session_ticks(server) % tpd) / tpd
    except Exception:
        pass
    return day


def years_to_expiry(spec: Any, server: Any) -> float:
    """T for `spec` (floored at one tick): an explicit tick-bridge
    ``expiry_tick`` when the listing asked for one, else M10's day clock
    ``(expiry_day − day) / 252`` — the order M11's forwards use."""
    tpd = max(1, config.TICKS_PER_DAY)
    tick = spec.params.get("expiry_tick")
    if tick is not None:
        left = int(tick) - session_tick(server)
        return max(min_T(), left / tpd / 252.0)
    if spec.expiry_day is not None:
        return max(min_T(), (int(spec.expiry_day) - day_clock_now(server)) / 252.0)
    return 30.0 / 252.0


def ticks_to_expiry(spec: Any, server: Any) -> float:
    """Ticks left (fractional when only the day clock dates the contract)."""
    return years_to_expiry(spec, server) * 252.0 * max(1, config.TICKS_PER_DAY)


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------

class OptionsEngine:
    """Vol surfaces, chain repricing and option analytics for one venue."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self.vol = VolState(server)
        self.vol._mirror()
        # Listed contracts on this venue, listing order.
        self.contracts: list[str] = []
        # symbol → instrument_mark dict (+ private inputs, keys starting "_").
        self.analytics: dict[str, dict[str, float]] = {}
        self.iv_last: dict[str, float] = {}
        # Swaps (M12 §12.5): set by configure() when swaps_enabled.
        self.swaps: Any = None
        self.reprice_ms: list[float] = []
        # (team key, symbol) left over the equity limit by an exercise
        # delivery (§12.3): such a team may only REDUCE that position.
        self.over_limit: set[tuple[str, str]] = set()
        # The span_lite margin scan and PortfolioUpdate.greeks read the
        # analytics through the venue's spec table (exchange/margin.py).
        try:
            server.specs.analytics = self
        except AttributeError:
            pass

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    @property
    def active(self) -> bool:
        return bool(self.contracts or self.vol.active
                    or (self.swaps is not None and self.swaps.active))

    def add_contract(self, symbol: str) -> None:
        if symbol not in self.contracts:
            self.contracts.append(symbol)
        try:
            self._price([symbol])
        except Exception:
            logger.exception("OPTIONS  first pricing of %s failed", symbol)

    def adopt(self, spec: Any) -> None:
        """A contract re-listed from the season file joins its engine."""
        if spec.asset_class == "option":
            self.vol.track(spec.underlying)
            self.add_contract(spec.symbol)
        elif spec.asset_class == "swap":
            from exchange.swap_engine import SwapEngine
            if self.swaps is None:
                self.swaps = SwapEngine(self.s)
            self.swaps.add_contract(spec.symbol)

    def drop_contract(self, symbol: str) -> None:
        if symbol in self.contracts:
            self.contracts.remove(symbol)
        self.analytics.pop(symbol, None)
        self.iv_last.pop(symbol, None)

    def live_contracts(self) -> list[str]:
        books = self.s.books
        return [s for s in self.contracts if s in books]

    def chain(self, underlying: str) -> list[str]:
        """Listed contracts on `underlying`."""
        specs = self.s.specs
        return [s for s in self.live_contracts() if specs[s].underlying == underlying]

    def underlyings(self) -> list[str]:
        out: list[str] = []
        for s in self.live_contracts():
            u = self.s.specs[s].underlying
            if u not in out:
                out.append(u)
        return out

    def configure(self, scenario: Any) -> list[str]:
        """Apply a week's options/swaps blocks. Returns newly listed symbols."""
        from plugins.instruments import options_integration as oi
        listed: list[str] = []
        if scenario.flag("options_enabled"):
            self.vol.configure(scenario, oi.chain_underlyings(scenario))
            listed += oi.ensure_registered(self.s, scenario)
            # Contracts another venue in this process registered earlier got a
            # book at construction (shared registry): price them here too.
            for sym, book in list(self.s.books.items()):
                spec = self.s.specs[sym]
                if spec.asset_class == "option" and sym not in self.contracts:
                    self.vol.track(spec.underlying)
                    self.add_contract(sym)
        elif self.vol.active:
            self.vol.clear()
        if scenario.flag("swaps_enabled"):
            from exchange.swap_engine import SwapEngine
            if self.swaps is None:
                self.swaps = SwapEngine(self.s)
            listed += self.swaps.configure(scenario)
        return listed

    # ------------------------------------------------------------------
    # Post-exercise position limits (§12.3)
    # ------------------------------------------------------------------

    @staticmethod
    def _team_key(team_id: str) -> str:
        return config.team_of(team_id) or team_id

    def mark_over_limit(self, team_id: str, symbol: str) -> None:
        self.over_limit.add((self._team_key(team_id), symbol))

    def may_reduce(self, team_id: str, symbol: str, team_pos: int,
                   worst: int) -> bool:
        """An order that does not grow an exercise-inflated position is allowed.

        Only for a (team, symbol) an exercise delivery left over its limit;
        everyone else is checked exactly as before. The latch clears once
        the position is back inside the limit.
        """
        key = (self._team_key(team_id), symbol)
        if key not in self.over_limit:
            return False
        return abs(worst) <= abs(team_pos)

    def clear_over_limit(self, team_id: str, symbol: str) -> None:
        self.over_limit.discard((self._team_key(team_id), symbol))

    # ------------------------------------------------------------------
    # Pre-trade risk (§12.4): span_lite margin and the vega limit
    # ------------------------------------------------------------------

    def pretrade_check(self, team_id: str, portfolio: Any, spec: Any,
                       msg: Any) -> Any:
        """ErrorMsg rejecting an option order, or None to let it through.

        Worst case counts this bot's resting orders on the symbol, like the
        share-limit code: buy → cur + open buys + qty, sell → cur − open
        sells − qty. The span scan runs once on that worst position; the
        extra requirement must fit in free cash (cash − margin already
        used). The scenario's position_limits["vega"] caps Σ_U |net vega|
        ($ per vol point) at the worst case, unless the order reduces it.
        """
        if spec.asset_class == "swap":
            return None        # DV01_LIMIT: rates.dv01_limit_error (one check)
        from exchange import margin
        from shared.messages import ErrorMsg
        s = self.s
        sym = msg.symbol
        cur = portfolio.positions.get(sym, 0)
        book = s.books.get(sym)
        if book is not None:
            key_fn = lambda t: t                       # noqa: E731
            rest = book.open_quantity(team_id, msg.side, key_fn)
        else:
            rest = 0
        worst = (cur + rest + msg.quantity if msg.side == "buy"
                 else cur - rest - msg.quantity)
        extra = {sym: worst - cur}
        try:
            needed = margin.span_additional(portfolio, s.specs, s.ref_prices,
                                            spec.underlying, extra)
        except Exception:
            logger.exception("span_lite pre-trade scan failed for %s", sym)
            needed = 0.0
        if needed > 0:
            free = portfolio.free_cash(s.specs, s.ref_prices)
            if free < needed:
                return ErrorMsg(code="INSUFFICIENT_MARGIN", message=(
                    f"{sym} needs ${needed:,.2f} additional margin "
                    f"(span_lite scan of your {spec.underlying} book); "
                    f"you have ${free:,.2f} free"))
        limit = s.scenario.position_limit_of("vega")
        if limit:
            after = self.team_vega(portfolio, extra)
            if after > float(limit) and after > self.team_vega(portfolio):
                return ErrorMsg(code="VEGA_LIMIT", message=(
                    f"Order would take your net vega to ${after:,.0f} per vol "
                    f"point counting resting orders (limit ${float(limit):,.0f})"))
        return None

    # ------------------------------------------------------------------
    # Pricing inputs
    # ------------------------------------------------------------------

    def spot(self, underlying: str) -> float:
        s = self.s
        return float(s.ref_prices.get(underlying)
                     or s.registry.prices.get(underlying) or 0.0)

    def dividend_yield(self, underlying: str, S: float, T: float) -> float:
        """q = Σ calendar dividends on `underlying` inside T / S / T (§12.2)."""
        cal = getattr(self.s, "calendar", None)
        if cal is None or S <= 0 or T <= 0:
            return 0.0
        now = session_tick(self.s)
        horizon = now + T * 252.0 * max(1, config.TICKS_PER_DAY)
        total = 0.0
        for ev in cal.events:
            if (ev.kind == "dividend" and ev.symbol == underlying and not ev.fired
                    and now < ev.tick <= horizon):
                total += float(ev.amount_per_share or 0.0)
        return total / S / T if total else 0.0

    def surface(self, underlying: str):
        surf = self.vol.surface(underlying)
        if surf is None:
            self.vol.track(underlying)
            surf = self.vol.surface(underlying)
        return surf

    def inputs(self, symbol: str) -> dict[str, Any]:
        """S, K, T, r, q, σ and the contract terms for one listed option."""
        spec = self.s.specs[symbol]
        und = spec.underlying
        S = self.spot(und)
        K = float(spec.params["strike"])
        T = years_to_expiry(spec, self.s)
        r = _rate_source(self.s)(T)
        q = self.dividend_yield(und, S, T)
        surf = self.surface(und)
        F = S * math.exp((r - q) * T) if S > 0 else K
        sigma = surf.sigma(K, F, T) if surf is not None else 0.30
        return {"S": S, "K": K, "T": T, "r": r, "q": q, "sigma": sigma,
                "call": opt.parse_right(spec.params["right"]),
                "american": opt.is_american(spec), "mult": spec.multiplier,
                "underlying": und}

    def model_price(self, spec: Any) -> float:
        """Scalar model price of a spec (listing time; not per tick)."""
        und = spec.underlying
        S = self.spot(und)
        K = float(spec.params["strike"])
        T = years_to_expiry(spec, self.s)
        r = _rate_source(self.s)(T)
        q = self.dividend_yield(und, S, T)
        surf = self.surface(und)
        sigma = surf.sigma(K, S * math.exp((r - q) * T), T) if surf else 0.30
        return opt.price_option(S, K, T, r, q, sigma, spec.params["right"],
                                opt.is_american(spec), config.OPTION_TREE_STEPS)

    # ------------------------------------------------------------------
    # Repricing
    # ------------------------------------------------------------------

    def _price(self, symbols: list[str]) -> None:
        """Price `symbols` (vectorised) and write marks + analytics."""
        if not symbols:
            return
        rows = []
        for sym in symbols:
            x = self.inputs(sym)
            if x["S"] <= 0:
                continue
            rows.append((sym, x))
        if not rows:
            return
        out: dict[str, dict[str, float]] = {}
        for american in (True, False):
            sub = [(sym, x) for sym, x in rows if x["american"] == american]
            if not sub:
                continue
            S = np.array([x["S"] for _, x in sub])
            K = np.array([x["K"] for _, x in sub])
            T = np.array([x["T"] for _, x in sub])
            r = np.array([x["r"] for _, x in sub])
            q = np.array([x["q"] for _, x in sub])
            sig = np.array([x["sigma"] for _, x in sub])
            rights = ["call" if x["call"] else "put" for _, x in sub]
            if american:
                g = opt.crr_chain_greeks(S, K, T, r, q, sig, rights, True,
                                         config.OPTION_TREE_STEPS)
            else:
                g = opt.bsm_chain_greeks(S, K, T, r, q, sig, rights)
            for i, (sym, x) in enumerate(sub):
                model = float(g["price"][i])
                intr = max(x["S"] - x["K"], 0.0) if x["call"] else max(x["K"] - x["S"], 0.0)
                out[sym] = {
                    "mark": max(model, 0.01),
                    "delta": float(g["delta"][i]),
                    "gamma": float(g["gamma"][i]),
                    "vega": float(g["vega_per_point"][i]),
                    "theta": float(g["theta_per_day"][i]),
                    "iv_last": float(self.iv_last.get(sym, x["sigma"])),
                    "iv_mark": float(x["sigma"]),
                    "intrinsic": intr,
                    "T": float(x["T"]),
                    "_model": model, "_S": x["S"], "_K": x["K"], "_r": x["r"],
                    "_q": x["q"],
                }
        s = self.s
        reg = s.registry
        for sym, a in out.items():
            self.analytics[sym] = a
            mark = a["mark"]
            s.ref_prices[sym] = mark
            eng = s.price_engines.get(sym)
            if eng is not None:
                eng.impact_buffer = 0.0
                eng.fair_value = mark
                eng.market_price = mark
            if sym in reg.securities:
                reg.prices[sym] = mark
                reg.securities[sym]["current_price"] = mark

    def reprice(self, force: bool = False) -> None:
        """Reprice every live contract (every OPTION_PRICE_EVERY_TICKS)."""
        live = self.live_contracts()
        if len(live) != len(self.contracts):
            for sym in [c for c in self.contracts if c not in live]:
                self.drop_contract(sym)
        if not live:
            return
        every = max(1, int(config.OPTION_PRICE_EVERY_TICKS))
        if not force and self.s.tick % every:
            return
        import time
        t0 = time.perf_counter()
        try:
            self._price(live)
        except Exception:          # a pricer must never crash the tick
            logger.exception("OPTIONS  chain repricing failed — marks kept")
        self.reprice_ms.append((time.perf_counter() - t0) * 1e3)
        if len(self.reprice_ms) > 5000:
            del self.reprice_ms[:1000]

    async def on_tick(self) -> None:
        """Once per tick while the session is open."""
        if not self.active:
            return
        self.reprice()
        await self.vol.on_tick()
        if self.swaps is not None and self.swaps.active:
            await self.swaps.on_tick()

    def on_trade(self, trade: Any) -> None:
        """A print in a contract: refresh iv_last; the mark stays the model."""
        sym = trade.symbol
        if self.swaps is not None and sym in self.swaps.analytics:
            self.swaps.on_trade(trade)
            return
        a = self.analytics.get(sym)
        if a is None:
            return
        self.s.ref_prices[sym] = a["mark"]
        spec = self.s.specs[sym]
        try:
            # BSM inversion even for American contracts: an approximation
            # (documented), but ~50x cheaper than inverting the lattice.
            iv = opt.implied_vol(float(trade.price), a["_S"], a["_K"], a["T"],
                                 a["_r"], a["_q"], spec.params["right"], False)
        except (ValueError, ZeroDivisionError, OverflowError):
            return
        self.iv_last[sym] = iv
        a["iv_last"] = iv

    @staticmethod
    def obvious_error_width(ref: float) -> float:
        """Absolute price-band half-width for an option (Cboe-style table).

        The equity LULD band is a percentage of the mark, which on a $0.40
        option is four cents — narrower than any real quote. Options use
        the listed-options CATASTROPHIC-error widths instead (the obvious-
        error ones are narrower than a 1.5-vol-point quote on a $4 option,
        and the mark here is a model value the book may fairly disagree with).
        """
        for top, width in ((2.0, 0.50), (5.0, 1.00), (10.0, 1.50),
                           (20.0, 2.00), (50.0, 2.50), (100.0, 3.00)):
            if ref < top:
                return width
        return 4.00

    def price_band(self, symbol: str, ref: float, lo: float,
                   hi: float) -> tuple[float, float]:
        """Widen the LULD band `[lo, hi]` to the obvious-error width."""
        w = self.obvious_error_width(ref)
        return min(lo, max(0.0, ref - w)), max(hi, ref + w)

    # ------------------------------------------------------------------
    # Published analytics
    # ------------------------------------------------------------------

    def instrument_mark(self, symbol: str) -> dict[str, float]:
        """BookSnapshot.instrument_mark for one contract (§12.2 keys)."""
        if self.swaps is not None and symbol in self.swaps.analytics:
            return self.swaps.instrument_mark(symbol)
        a = self.analytics.get(symbol)
        if a is None:
            return {}
        return {k: round(float(v), 6) for k, v in a.items() if not k.startswith("_")}

    def portfolio_greeks(self, portfolio: Any,
                         specs: Any = None) -> dict[str, dict[str, float]]:
        """Net greeks per underlying for one portfolio.

        Units: delta in SHARES of the underlying (options × Δ × multiplier,
        plus the shares themselves and futures × multiplier — what a delta
        hedger trades against), gamma in shares per $1, vega in $ per vol
        point, theta in $ per trading day. Empty when the portfolio holds
        no option.
        """
        specs = specs if specs is not None else self.s.specs
        out: dict[str, dict[str, float]] = {}
        opt_unds: set[str] = set()
        for sym, qty in portfolio.positions.items():
            if not qty:
                continue
            a = self.analytics.get(sym)
            if a is None:
                continue
            spec = specs[sym]
            u = spec.underlying
            opt_unds.add(u)
            g = out.setdefault(u, {"delta": 0.0, "gamma": 0.0, "vega": 0.0,
                                   "theta": 0.0})
            size = qty * spec.multiplier
            g["delta"] += a["delta"] * size
            g["gamma"] += a["gamma"] * size
            g["vega"] += a["vega"] * size
            g["theta"] += a["theta"] * size
        hyb = getattr(self.s, "hybrids", None)
        if hyb is not None and hyb.active:          # M25 §25.6: convertibles
            for u, row in hyb.greeks_rows(portfolio, specs).items():
                opt_unds.add(u)
                g = out.setdefault(u, {"delta": 0.0, "gamma": 0.0, "vega": 0.0,
                                       "theta": 0.0})
                for k, v in row.items():
                    g[k] += v
        if not opt_unds:
            return {}
        for sym, qty in portfolio.positions.items():
            if not qty or sym in self.analytics:
                continue
            spec = specs[sym]
            if spec.asset_class == "convertible":
                continue                            # M25: counted above
            u = sym if sym in opt_unds else (spec.underlying if spec.underlying in opt_unds
                                             and spec.asset_class == "future" else None)
            if u is None:
                continue
            out[u]["delta"] += qty * spec.multiplier
        return {u: {k: round(v, 4) for k, v in g.items()} for u, g in out.items()}

    def team_vega(self, portfolio: Any, extra: dict[str, int] | None = None) -> float:
        """Σ over underlyings of |net vega| ($ per vol point), optionally with
        `extra` {symbol: qty} added to the positions (the pre-trade worst case)."""
        per: dict[str, float] = {}
        positions = dict(portfolio.positions)
        for sym, q in (extra or {}).items():
            positions[sym] = positions.get(sym, 0) + q
        for sym, qty in positions.items():
            a = self.analytics.get(sym)
            if not qty or a is None:
                continue
            spec = self.s.specs[sym]
            per[spec.underlying] = per.get(spec.underlying, 0.0) + a["vega"] * qty * spec.multiplier
        vp = getattr(self.s, "vol_products", None)
        if vp is not None and vp.active:            # M23: VX + variance swaps
            vp.add_vega(per, positions, portfolio)
        return sum(abs(v) for v in per.values())

    # ------------------------------------------------------------------
    # Vol events
    # ------------------------------------------------------------------

    async def bump(self, underlying: str, atm_mult: float = 1.0,
                   atm_pts: float = 0.0, skew_pts: float = 0.0,
                   reason: str = "bump", announce: str | None = None) -> list[str]:
        """Shift one surface (or "ALL"), reprice now, publish VOL_UPDATE."""
        hit = self.vol.bump(underlying, atm_mult=atm_mult, atm_pts=atm_pts,
                            skew_pts=skew_pts)
        if not hit:
            return []
        self.reprice(force=True)
        if announce:
            await self.s._broadcast(SessionEvent(
                event="CALENDAR_EVENT", message=announce,
                data={"kind": reason, "underlying": underlying,
                      "affected": hit, "atm_mult": atm_mult,
                      "atm_pts": atm_pts, "skew_pts": skew_pts,
                      "tick": self.s.tick}))
        await self.vol.publish(hit, reason=reason)
        return hit

    async def teacher_bump_vol(self, params: dict) -> tuple[bool, str]:
        """Teacher command `bump_vol` {underlying | "ALL", atm_mult?, atm_pts?,
        skew_pts?} — e.g. {"underlying": "NVDA", "atm_pts": 0.05}."""
        params = dict(params or {})
        und = str(params.get("underlying") or params.get("symbol") or "")
        if not und:
            return False, "underlying (symbol or ALL) required"
        try:
            mult = float(params.get("atm_mult", 1.0))
            pts = float(params.get("atm_pts", 0.0))
            skew = float(params.get("skew_pts", 0.0))
        except (TypeError, ValueError):
            return False, "atm_mult / atm_pts / skew_pts must be numbers"
        if mult <= 0:
            return False, "atm_mult must be > 0"
        if not self.vol.active:
            return False, "no option underlyings this week"
        try:
            hit = await self.bump(und, atm_mult=mult, atm_pts=pts, skew_pts=skew,
                                  reason="bump_vol",
                                  announce=(f"Teacher vol bump: {und} ATM ×{mult:g}"
                                            f" {pts * 100:+.1f} pts, skew {skew:+.2f}"))
        except ValueError as exc:
            return False, str(exc)
        if not hit:
            return False, f"{und} has no vol surface this week"
        return True, ", ".join(f"{u} atm {self.vol.surfaces[u].atm * 100:.1f}"
                               for u in hit)

    async def on_vol_event(self, event: Any) -> None:
        """calendar vol_crush / vol_spike (§12.6)."""
        und = event.underlying or event.symbol or "ALL"
        mult = float(event.atm_mult if event.atm_mult is not None else
                     (0.7 if event.kind == "vol_crush" else 1.5))
        skew = float(event.skew_pts or 0.0)
        word = "Vol crush" if event.kind == "vol_crush" else "Vol spike"
        vp = getattr(self.s, "vol_products", None)
        if vp is not None and vp.active:            # M23 §23.5 term flip
            vp.before_vol_event(event)
        hit = await self.bump(und, atm_mult=mult, skew_pts=skew,
                              reason=event.kind,
                              announce=(f"{word}: {und} implied vol ×{mult:g}"
                                        + (f", skew {skew:+.2f}" if skew else "")))
        logger.info("CALENDAR %s %s ×%.2f skew %+.2f → %s", event.kind, und,
                    mult, skew, ",".join(hit) or "-")
