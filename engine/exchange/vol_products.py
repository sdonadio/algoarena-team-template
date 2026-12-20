"""
exchange/vol_products.py — the venue side of the volatility products (M23).

One VolProductsEngine per ExchangeServer (``server.vol_products``). It owns:

* ``ARENA_VIX`` (§23.1) — the 30-day variance replication on the ARENA10
  surface, an UNLISTED registry series recomputed every time the ARENA10
  surface is published (every ``VOL_PUBLISH_TICKS`` and on every bump) and
  added to that ``VOL_UPDATE`` as ``data.vix`` / ``data.vx_curve``; kept in
  ``market_state.vix``;
* the VX futures ``VX1`` / ``VX2`` (§23.2) — model-marked at ``F_VX`` (forward
  variance less the convexity term), rolled by the M9 machinery, the front
  month settled by the special opening quotation (§23.3,
  ``vix_settlement``): the mean ARENA_VIX over ``SOQ_WINDOW_TICKS``;
* the variance swaps ``VARSWAP_A10_<n>D`` (§23.4) — realised variance on the
  day-boundary marks of ARENA10, a mark at the seasoned strike, and an EXACT
  per-position ledger (Σ N_var, Σ N_var K²) settled into cash at every fill,
  every day and at expiry (``VARSWAP_SETTLEMENT``);
* the §23.5 surface dynamics — ``vol_spike`` flips the ARENA10 term slope to
  ``term_a_spike`` and the ATM and slope relax back with a
  ``vol_halflife_days`` half-life at every day boundary (``vol_crush``
  mirrors it with ``term_a_normal``);
* the ``vix_scan`` margin of the ARENA10 complex and the vega it adds to
  the M12 ``VEGA_LIMIT`` (§23.6, pure math in exchange/vix_scan.py).

Inert unless a scenario enables ``vol_products_enabled`` (which requires
``options_enabled``): with the flag off nothing is registered, no hook is
installed, ``on_tick`` / ``on_day`` return at once and the equity path is
byte-identical.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any, Mapping

import exchange.config as config
import plugins.instruments.varswap as vs
import plugins.instruments.vix as vix
from shared.messages import ErrorMsg, SessionEvent

logger = logging.getLogger("exchange.server")

FLAG = vix.GATE
UND = vix.INDEX_UNDERLYING          # "ARENA10"
VIX_COLOR = "#fb7185"
VX_COLOR = "#f472b6"
VARSWAP_COLOR = "#c084fc"
TICK_ORDER = 5                      # after the options (3) and swaps (4)

#: The `vol_products` scenario block and its defaults (§23.10, §D.4).
DEFAULTS: dict[str, Any] = {
    "vol_of_vol": None,             # None → config.VOL_OF_VOL (0.9)
    "term_a_spike": -0.8,
    "term_a_normal": 0.5,
    "vol_halflife_days": 3.0,
    "soq_source": "surface",
    "soq_window_ticks": None,       # None → config.SOQ_WINDOW_TICKS (5)
}
SOQ_SOURCES = ("surface", "mids")


def validate_block(raw: Any, where: str = "vol_products") -> dict[str, Any]:
    """Validate a scenario ``vol_products`` block; return it with defaults."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: vol_products must be an object")
    unknown = sorted(set(raw) - set(DEFAULTS))
    if unknown:
        raise ValueError(f"{where}: unknown vol_products key(s) {unknown} — "
                         f"allowed: {', '.join(sorted(DEFAULTS))}")
    out = dict(DEFAULTS)
    for key, value in raw.items():
        if key == "soq_source":
            if value not in SOQ_SOURCES:
                raise ValueError(f"{where}: vol_products.soq_source must be one of "
                                 f"{SOQ_SOURCES}")
            out[key] = value
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{where}: vol_products.{key} must be a number")
        if key in ("vol_of_vol", "vol_halflife_days", "soq_window_ticks") and value <= 0:
            raise ValueError(f"{where}: vol_products.{key} must be > 0")
        out[key] = int(value) if key == "soq_window_ticks" else float(value)
    return out


class VolProductsEngine:
    """ARENA_VIX, VX, variance swaps, the surface dynamics and vix_scan."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self._on = False
        self.cfg: dict[str, Any] = dict(DEFAULTS)
        self.vix: float | None = None
        self.vix_info: dict[str, float] = {}
        self.vix_history: list[tuple[int, float]] = []
        self.vx: list[str] = []
        self.vx_fair: dict[str, float] = {}
        # Variance swaps: symbol → {"closes": [S_0, S_1, …], "close_days": [...],
        # "obs", "tenor", "k_fair", "mark", "E", "df", "frac", "rem_days"}.
        self.varswaps: dict[str, dict[str, Any]] = {}
        # (team_id, symbol) → {"a": Σ N_var, "b": Σ N_var K², "paid", "avg"}.
        self.ledger: dict[tuple[str, str], dict[str, float]] = {}
        # SOQ windows: symbol → {"start", "values", "source", "done", "price"}.
        self.soq: dict[str, dict[str, Any]] = {}
        # §23.5: the pre-event values the ARENA10 surface relaxes back to.
        self.anchor: dict[str, Any] | None = None
        self.last_day: int | None = None
        self.settlements: list[dict[str, Any]] = []
        self.load_ms: list[float] = []

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    @property
    def active(self) -> bool:
        return self._on

    def configure(self, scen: Any) -> list[str]:
        """Apply a week: list ARENA_VIX, VX and the variance swaps (flag on),
        or switch everything off. Returns the newly listed symbols."""
        if not scen.flag(FLAG) or not scen.flag("options_enabled"):
            if self._on:
                self.clear()
            return []
        self.cfg = validate_block(getattr(scen, "vol_products", None) or {})
        self._on = True
        opts = self.s.options
        opts.vol.track(UND)
        opts.vol.publish_hook = self._on_publish
        try:
            self.s.specs.vol_products = self
        except AttributeError:
            pass
        self._register_vix()
        listed: list[str] = []
        for entry in [dict(e) for e in (getattr(scen, "instruments", None) or [])
                      if vix.is_vx_entry(e)]:
            listed += self._list_vx(entry)
        for entry in vs.scenario_entries(scen):
            listed += self._list_varswap(entry)
        self.recompute(reason="listing")
        if listed:
            logger.info("VOL PRODUCTS LISTED  %s  (ARENA_VIX %.2f)", ", ".join(listed),
                        self.vix or 0.0)
        return listed

    def clear(self) -> None:
        """A week without vol products: hooks off, overlay dropped."""
        self._on = False
        vol = self.s.options.vol
        if vol.publish_hook == self._on_publish:
            vol.publish_hook = None
        if UND in vol.term_a:
            vol.term_a.pop(UND, None)
            vol.refresh([UND]) if UND in vol.underlyings else None
        self.anchor = None
        self.soq = {}
        try:
            if getattr(self.s.specs, "vol_products", None) is self:
                self.s.specs.vol_products = None
        except AttributeError:
            pass

    def adopt(self, spec: Any) -> None:
        """A VX / variance swap re-listed from the season file."""
        if vix.is_vx(spec) and spec.symbol not in self.vx:
            self.vx.append(spec.symbol)
        elif vs.is_varswap(spec):
            self._varswap_state(spec)

    # ------------------------------------------------------------------
    # Inputs
    # ------------------------------------------------------------------

    def surface(self) -> Any:
        return self.s.options.surface(UND)

    def spot(self) -> float:
        return float(self.s.options.spot(UND))

    def rate_fn(self) -> Any:
        from exchange.options_engine import _rate_source
        return _rate_source(self.s)

    def q(self, T: float) -> float:
        S = self.spot()
        return self.s.options.dividend_yield(UND, S, T) if S > 0 else 0.0

    def tpd(self) -> int:
        return max(1, int(config.TICKS_PER_DAY))

    def session_tick(self) -> int:
        from exchange.options_engine import session_tick
        return session_tick(self.s)

    def listed_expiries(self) -> dict[float, list[str]]:
        """Days to expiry → listed ARENA10 option symbols."""
        from exchange.options_engine import years_to_expiry
        out: dict[float, list[str]] = {}
        for sym in self.s.options.chain(UND):
            spec = self.s.specs[sym]
            d = round(years_to_expiry(spec, self.s) * vix.YEAR_DAYS, 9)
            out.setdefault(d, []).append(sym)
        return out

    def vol_of_vol(self) -> float:
        v = self.cfg.get("vol_of_vol")
        return float(v if v is not None else config.VOL_OF_VOL)

    def soq_window(self) -> int:
        v = self.cfg.get("soq_window_ticks")
        return max(1, int(v if v is not None else config.SOQ_WINDOW_TICKS))

    # ------------------------------------------------------------------
    # ARENA_VIX
    # ------------------------------------------------------------------

    def _register_vix(self) -> None:
        reg = self.s.registry
        if vix.VIX_SYMBOL not in reg.securities:
            from plugins.instruments.options_integration import identity_price_fn
            base = 100.0 * float(getattr(self.surface(), "atm", 0.20))
            reg.register_security(vix.VIX_SYMBOL, "ARENA VIX (30-day, from the surface)",
                                  "index", round(base, 6), VIX_COLOR,
                                  identity_price_fn(vix.VIX_SYMBOL), vol=None,
                                  tick_order=TICK_ORDER, listed=False)

    def _mids_quotes(self, expiries: dict[float, list[str]], n1: float,
                     n2: float) -> dict[float, dict[int, float]]:
        """§23.3 "mids": listed OTM book mids on the grid at the pair's expiries."""
        import math as _m
        out: dict[float, dict[int, float]] = {}
        S = self.spot()
        rate = self.rate_fn()
        for days in (n1, n2):
            syms = expiries.get(days) or []
            if not syms:
                continue
            T = days / vix.YEAR_DAYS
            F = S * _m.exp((rate(T) - self.q(T)) * T)
            rows = []
            for sym in syms:
                book = self.s.books.get(sym)
                if book is None:
                    continue
                bid, ask = book.best_bid(), book.best_ask()
                if not bid or not ask:
                    continue
                spec = self.s.specs[sym]
                rows.append((float(spec.params["strike"]), str(spec.params["right"]),
                             0.5 * (bid + ask)))
            q = vix.mids_to_quotes(F, rows)
            if q:
                out[days] = q
        return out

    # σ²(T) depends only on the surface and T: with K_i = F e^{x_i} the
    # forward, the rate and the dividend yield cancel out of the Cboe sum
    # (Q ∝ S e^{−qT}, ΔK/K² ∝ 1/F, F = S e^{(r−q)T}). So the replication is
    # memoised per (surface, T) and every recompute prices only the tenors
    # it has not seen — one vectorised call (the §IV.7 load budget).

    @staticmethod
    def _surf_key(surf: Any) -> tuple:
        return (surf.atm, surf.skew, surf.convexity, surf.term[0], surf.term[1])

    def s2_batch(self, Ts: list[float]) -> list[float]:
        """σ²(T) for each T (decimal), from the memo or one batched call."""
        surf = self.surface()
        key = self._surf_key(surf)
        if key != getattr(self, "_s2_key", None):
            self._s2: dict[float, float] = {}
            self._s2_key = key
        rounded = [round(float(T), 12) for T in Ts]
        need = sorted({T for T in rounded if T not in self._s2 and T > 0})
        if need:
            S = self.spot()
            rate = self.rate_fn()
            vals = vix.sigma2_many(surf, S, [rate(t) for t in need],
                                   [self.q(t) for t in need], need)
            self._s2.update(zip(need, (float(v) for v in vals)))
            if len(self._s2) > 512:
                for k in list(self._s2)[:256]:
                    self._s2.pop(k, None)
        return [self._s2.get(T, 0.0) for T in rounded]

    def compute_vix(self, source: str = "surface") -> dict[str, float] | None:
        """ARENA_VIX from the live surface (no state change)."""
        surf, S = self.surface(), self.spot()
        if surf is None or S <= 0:
            return None
        expiries = self.listed_expiries()
        n1, n2, listed = vix.choose_pair(expiries)
        if source == "mids":
            quotes = self._mids_quotes(expiries, n1, n2)
            return vix.vix_index(surf, S, self.rate_fn(), self.q(n2 / vix.YEAR_DAYS),
                                 listed_days=expiries, quotes_by_days=quotes)
        s1, s2 = self.s2_batch([n1 / vix.YEAR_DAYS, n2 / vix.YEAR_DAYS])
        return {"vix": vix.constant_maturity(n1, s1, n2, s2), "n1": n1, "n2": n2,
                "sigma2_1": s1, "sigma2_2": s2, "listed": 1.0 if listed else 0.0}

    def _tenors(self) -> list[float]:
        """Every T the next recompute needs (index pair, VX legs, swaps)."""
        Ts: list[float] = []
        try:
            n1, n2, _ = vix.choose_pair(self.listed_expiries())
            Ts += [n1 / vix.YEAR_DAYS, n2 / vix.YEAR_DAYS]
        except Exception:
            pass
        for sym in self.live_vx():
            te = max(0.0, self.vx_days(self.s.specs[sym])) / vix.YEAR_DAYS
            Ts += [te, te + vix.TARGET_DAYS / vix.YEAR_DAYS]
        for sym in self.live_varswaps():
            st = self.varswaps[sym]
            Ts.append(st.get("rem_days", 0.0) / vix.YEAR_DAYS)
        return [T for T in Ts if T > 0]

    def recompute(self, reason: str = "periodic") -> None:
        """VIX, the VX fair values and the variance-swap marks, now."""
        t0 = time.perf_counter()
        try:
            if self.surface() is not None and self.spot() > 0:
                self.s2_batch(self._tenors())          # one batched call
            out = self.compute_vix()
        except Exception:                          # a pricer never crashes the tick
            logger.exception("ARENA_VIX recompute failed — kept %s", self.vix)
            out = None
        if out is not None:
            self.vix, self.vix_info = float(out["vix"]), out
            self.vix_history.append((int(self.s.tick), self.vix))
            del self.vix_history[:-5000]
            reg = self.s.registry
            if vix.VIX_SYMBOL in reg.securities:
                reg.prices[vix.VIX_SYMBOL] = self.vix
                reg.securities[vix.VIX_SYMBOL]["current_price"] = self.vix
            self.s.ref_prices[vix.VIX_SYMBOL] = self.vix
            ms = getattr(self.s, "market_state", None)
            if ms is not None:
                try:
                    ms.vix = self.vix
                except Exception:
                    pass
        try:
            self._reprice_vx()
            self._reprice_varswaps()
        except Exception:
            logger.exception("VOL PRODUCTS repricing failed — marks kept")
        self.write_marks()
        self.load_ms.append((time.perf_counter() - t0) * 1e3)
        del self.load_ms[:-5000]

    def _on_publish(self, und: str, d: dict[str, Any]) -> None:
        """VolState.publish hook: every ARENA10 VOL_UPDATE recomputes the
        index first and carries it (§23.1, §23.8)."""
        if not self._on or und != UND:
            return
        if d.get("reason") != "soq":
            self.recompute(reason=str(d.get("reason") or ""))
        if self.vix is not None:
            d["vix"] = round(self.vix, 6)
            d["vix_pair"] = [self.vix_info.get("n1"), self.vix_info.get("n2")]
        d["vx_curve"] = [[sym, round(days, 4), round(fair, 6),
                          (round(mid, 6) if mid is not None else None)]
                         for sym, days, fair, mid in self.vx_curve()]
        for sym, w in self.soq.items():
            if not w.get("done") and w.get("values"):
                d["soq_vix"] = round(w["values"][-1], 6)
                d["soq_symbol"] = sym

    # ------------------------------------------------------------------
    # VX futures
    # ------------------------------------------------------------------

    def _list_vx(self, entry: dict[str, Any]) -> list[str]:
        from plugins.instruments.options_integration import (identity_price_fn,
                                                             listing_day_of)
        s, reg = self.s, self.s.registry
        front, back = vix.expand_shorthand(entry, self.tpd(), listing_day_of(s))
        listed = []
        for spec in (front, back):
            if spec.symbol not in self.vx:
                self.vx.append(spec.symbol)
            if spec.symbol in s.books:
                continue
            fair = self._vx_value(spec) or 20.0
            base = round(fair, 6)
            if reg.spec_for(spec.symbol) != spec:
                reg.register_instrument(spec, identity_price_fn(spec.symbol),
                                        base_price=base, color=VX_COLOR,
                                        tick_order=TICK_ORDER)
            else:
                base = reg.prices.get(spec.symbol, base)
            s._list_instrument(spec, None, base, VX_COLOR, tick_order=TICK_ORDER,
                               register=False)
            listed.append(spec.symbol)
        return listed

    def vx_days(self, spec: Any) -> float:
        import plugins.instruments.commodities as commodities
        return commodities.days_to_expiry(spec, self.s)

    def _vx_value(self, spec: Any) -> float | None:
        surf, S = self.surface(), self.spot()
        if surf is None or S <= 0:
            return None
        days = max(0.0, self.vx_days(spec))
        te = days / vix.YEAR_DAYS
        s_te, s_te2 = self.s2_batch([te, te + vix.TARGET_DAYS / vix.YEAR_DAYS])
        return vix.vx_from(s_te, s_te2, days, self.vol_of_vol())

    def _reprice_vx(self) -> None:
        for sym in self.live_vx():
            if sym in self.soq and self.soq[sym].get("done"):
                continue                       # settled at the SOQ
            v = self._vx_value(self.s.specs[sym])
            if v is not None:
                self.vx_fair[sym] = max(0.05, v)

    def live_vx(self) -> list[str]:
        return [s for s in self.vx if s in self.s.books]

    def vx_curve(self) -> list[tuple[str, float, float, float | None]]:
        """(symbol, days to expiry, fair, book mid) — spot first as ARENA_VIX."""
        out: list[tuple[str, float, float, float | None]] = []
        if self.vix is not None:
            out.append((vix.VIX_SYMBOL, 0.0, self.vix, None))
        for sym in sorted(self.live_vx()):
            book = self.s.books.get(sym)
            mid = book.mid_price() if book is not None else None
            out.append((sym, self.vx_days(self.s.specs[sym]),
                        self.vx_fair.get(sym, self.s.ref_prices.get(sym, 0.0)), mid))
        return out

    def curve_shape(self) -> str:
        c = {sym: fair for sym, _, fair, _ in self.vx_curve()}
        if self.vix is None or "VX1" not in c or "VX2" not in c:
            return "mixed"
        return vix.curve_shape(self.vix, c["VX1"], c["VX2"])

    # ------------------------------------------------------------------
    # Variance swaps
    # ------------------------------------------------------------------

    def _varswap_state(self, spec: Any) -> dict[str, Any]:
        st = self.varswaps.get(spec.symbol)
        if st is None:
            st = self.varswaps[spec.symbol] = {
                "closes": [], "close_days": [],
                "obs": spec.params.get("obs", "daily"),
                "tenor": int(spec.params.get("tenor_days", vs.DEFAULT_TENOR_DAYS)),
                "k_fair": 0.0, "mark": 0.0, "E": 0.0, "df": 1.0, "frac": 0.0,
                "rem_days": float(spec.params.get("tenor_days", vs.DEFAULT_TENOR_DAYS)),
                "realised": 0.0}
        return st

    def _list_varswap(self, entry: dict[str, Any]) -> list[str]:
        from plugins.instruments.options_integration import (identity_price_fn,
                                                             listing_day_of)
        s, reg = self.s, self.s.registry
        vs.validate_entry(entry)
        tenor = int(entry.get("tenor_days") or vs.SYMBOL_RE.match(entry["symbol"]).group(1))
        spec = vs.varswap_spec(tenor, expiry_day=listing_day_of(s) + tenor,
                               expiry_tick=tenor * self.tpd(),
                               obs=entry.get("obs", "daily"),
                               settle_every_ticks=self.tpd())
        st = self._varswap_state(spec)
        if spec.symbol in s.books:
            return []
        S = self.spot()
        if S > 0 and not st["closes"]:
            st["closes"], st["close_days"] = [S], [None]
        self._mark_varswap(spec.symbol, spec)
        base = round(max(st["mark"], spec.tick_size), 6)
        if reg.spec_for(spec.symbol) != spec:
            reg.register_instrument(spec, identity_price_fn(spec.symbol),
                                    base_price=base, color=VARSWAP_COLOR,
                                    tick_order=TICK_ORDER)
        else:
            base = reg.prices.get(spec.symbol, base)
        s._list_instrument(spec, None, base, VARSWAP_COLOR, tick_order=TICK_ORDER,
                           register=False)
        return [spec.symbol]

    def live_varswaps(self) -> list[str]:
        return [s for s in self.varswaps if s in self.s.books]

    def _annualisation(self, st: dict[str, Any]) -> float:
        return vix.YEAR_DAYS * (self.tpd() if st["obs"] == "tick" else 1)

    def _n_total(self, st: dict[str, Any]) -> int:
        return int(st["tenor"]) * (self.tpd() if st["obs"] == "tick" else 1)

    def _mark_varswap(self, sym: str, spec: Any = None) -> None:
        """Seasoned-strike mark, E[σ²], df, frac, remaining K_fair."""
        st = self.varswaps[sym]
        spec = spec if spec is not None else self.s.specs[sym]
        n_total = self._n_total(st)
        n = max(0, len(st["closes"]) - 1)
        frac = min(1.0, n / n_total) if n_total else 1.0
        realised = vs.realised_variance(st["closes"], self._annualisation(st))
        rem_obs = max(0, n_total - n)
        rem_days = rem_obs / (self.tpd() if st["obs"] == "tick" else 1)
        T = rem_days / vix.YEAR_DAYS
        surf, S = self.surface(), self.spot()
        k_fair = st.get("k_fair", 0.0)
        r = 0.0
        if T > 0 and surf is not None and S > 0:
            r = float(self.rate_fn()(T))
            k_fair = 100.0 * math.sqrt(max(0.0, self.s2_batch([T])[0]))
        elif T <= 0:
            k_fair = 0.0
        E = vs.expected_variance(frac, realised, k_fair)
        st.update({"frac": frac, "realised": realised, "rem_days": rem_days,
                   "k_fair": k_fair, "E": E, "df": math.exp(-r * T),
                   "mark": math.sqrt(max(0.0, E))})

    def _reprice_varswaps(self) -> None:
        for sym in self.live_varswaps():
            self._mark_varswap(sym)

    def _observe(self, sym: str, day: int | None) -> None:
        st = self.varswaps[sym]
        if len(st["closes"]) - 1 >= self._n_total(st):
            return                                  # every observation taken
        S = self.spot()
        if S <= 0:
            return
        st["closes"].append(S)
        st["close_days"].append(day)

    # -- the exact ledger ------------------------------------------------

    def on_fill(self, trade: Any, spec: Any) -> None:
        """Book a variance-swap fill on both ledgers and settle each side at
        the fill (the only cash that moves for a varswap fill)."""
        if not vs.is_varswap(spec) or trade.symbol not in self.varswaps:
            return
        sym, price, qty = trade.symbol, float(trade.price), int(trade.quantity)
        if price <= 0:
            return
        for tid, signed in ((trade.buyer_id, qty), (trade.seller_id, -qty)):
            p = self.s.portfolios.get(tid)
            if p is not None:
                self.book_side(p, spec, signed, price)

    def book_side(self, p: Any, spec: Any, signed: int, price: float) -> None:
        """One side of a variance-swap fill (already booked on the Portfolio):
        the ledger takes N_var = 100 q / 2K and the position settles at once.
        Also the one-sided forced closes (liquidation, deleveraging)."""
        sym = spec.symbol
        if sym not in self.varswaps or not price > 0:
            return
        led = self.ledger.setdefault((p.team_id, sym), {"a": 0.0, "b": 0.0, "paid": 0.0,
                                                        "avg": price})
        post = p.positions.get(sym, 0)
        pre = post - signed
        if pre and (pre > 0) != (signed > 0):
            # Portfolio._book_signed_fill realised (price − avg) on the
            # closed part; the ledger books the exact amount instead.
            closed = min(abs(pre), abs(signed))
            direction = 1 if pre > 0 else -1
            p.realized_pnl -= ((price - float(led["avg"])) * closed * direction
                               * spec.multiplier)
        nv = vs.n_var(signed, price)
        led["a"] += nv
        led["b"] += nv * price * price
        self._settle(p, sym, spec)

    def _settle(self, p: Any, sym: str, spec: Any) -> float:
        """Pay V − paid for one ledger (exact), avg_cost → the mark."""
        led = self.ledger.get((p.team_id, sym))
        st = self.varswaps.get(sym)
        if led is None or st is None:
            return 0.0
        value = vs.ledger_value(led["a"], led["b"], st["E"], st["df"])
        amount = value - led["paid"]
        if amount:
            p._credit(spec.currency, amount)
            p.realized_pnl += amount
        led["paid"] = value
        mark = st["mark"]
        led["avg"] = mark
        if p.positions.get(sym, 0):
            p.avg_cost[sym] = mark
        elif abs(led["a"]) < 1e-9 and abs(led["b"]) < 1e-6:
            self.ledger.pop((p.team_id, sym), None)
        return amount

    def settle_symbol(self, sym: str) -> dict[str, float]:
        """Daily variation margin of one variance swap: every ledger on it."""
        if sym not in self.varswaps:
            return {}
        spec = self.s.specs[sym]
        self._mark_varswap(sym, spec)
        self.s.ref_prices[sym] = self.varswaps[sym]["mark"]    # the generic VM pays 0
        out: dict[str, float] = {}
        for (tid, s2) in list(self.ledger):
            if s2 != sym:
                continue
            p = self.s.portfolios.get(tid)
            if p is None:
                continue
            amt = self._settle(p, sym, spec)
            if amt:
                out[tid] = out.get(tid, 0.0) + amt
        return out

    async def before_expiry(self, sym: str, spec: Any) -> None:
        """Final settlement: the payoff N_var (σ²_R − K²) on every ledger,
        then VARSWAP_SETTLEMENT. The generic expiry then pays 0 (avg = mark)."""
        st = self.varswaps.get(sym)
        if st is None:
            return
        self._mark_varswap(sym, spec)
        st["E"], st["df"] = st["realised"], 1.0
        st["mark"] = math.sqrt(max(0.0, st["realised"]))
        self.s.ref_prices[sym] = st["mark"]
        paid: dict[str, float] = {}
        strikes: dict[str, float] = {}
        for (tid, s2) in list(self.ledger):
            if s2 != sym:
                continue
            p = self.s.portfolios.get(tid)
            led = self.ledger[(tid, s2)]
            if p is None:
                continue
            if led["a"]:
                strikes[tid] = round(math.sqrt(max(0.0, led["b"] / led["a"])), 6)
            payoff = vs.ledger_value(led["a"], led["b"], st["realised"], 1.0)
            amt = self._settle(p, sym, spec)
            paid[tid] = round(payoff, 2)
            if amt:
                logger.info("VARSWAP %s  %s settles %+.2f", sym, tid, amt)
            self.ledger.pop((tid, sym), None)
        rec = {"symbol": sym, "realised_var": round(st["realised"], 6),
               "realised_vol": round(st["mark"], 6), "strike": strikes,
               "paid": paid, "observations": len(st["closes"]) - 1,
               "tick": self.s.tick}
        self.settlements.append(rec)
        await self.s._broadcast(SessionEvent(
            event="VARSWAP_SETTLEMENT",
            message=(f"{sym} settled: realised vol {st['mark']:.2f} over "
                     f"{rec['observations']} observations"),
            data=rec))

    # ------------------------------------------------------------------
    # Marks
    # ------------------------------------------------------------------

    def write_marks(self) -> None:
        """Model marks onto the venue (ref price, engine, registry)."""
        s = self.s
        reg = s.registry
        rows = [(sym, self.vx_fair.get(sym)) for sym in self.live_vx()]
        rows += [(sym, self.varswaps[sym]["mark"]) for sym in self.live_varswaps()]
        for sym, mark in rows:
            if mark is None or not mark > 0:
                continue
            w = 0.0
            try:
                import exchange.instruments as instruments
                w = instruments.blend_weight(s.specs[sym])
            except Exception:
                w = 0.0
            if sym in reg.securities:
                reg.prices[sym] = mark
                reg.securities[sym]["current_price"] = mark
            eng = s.price_engines.get(sym)
            if w == 0.0:
                s.ref_prices[sym] = mark
                if eng is not None:
                    eng.impact_buffer = 0.0
                    eng.fair_value = mark
                    eng.market_price = mark

    def instrument_mark(self, spec: Any, mid: float, mark: float) -> dict[str, float]:
        """BookSnapshot.instrument_mark for VX and variance swaps."""
        sym = spec.symbol
        if vix.is_vx(spec):
            days = self.vx_days(spec)
            fair = self.vx_fair.get(sym, mark)
            out = {"fair": round(fair, 6), "vix": round(self.vix or 0.0, 6),
                   "days_to_expiry": round(days, 4),
                   "convexity": round(vix.convexity_factor(days, self.vol_of_vol()), 6),
                   "beta": round(vix.beta(days, config.VIX_MEAN_REVERSION), 6),
                   "basis": round(float(mid) - fair, 6) if mid else 0.0}
            w = self.soq.get(sym)
            if w and w.get("done"):
                out["soq"] = round(float(w["price"]), 6)
            return out
        st = self.varswaps.get(sym)
        if st is None:
            return {}
        return {"strike_fair": round(st["k_fair"], 6), "mark": round(st["mark"], 6),
                "realised_to_date": round(math.sqrt(max(0.0, st["realised"])), 6),
                "realised_var": round(st["realised"], 6),
                "remaining_days": round(st["rem_days"], 4),
                "elapsed": round(st["frac"], 6), "df": round(st["df"], 8),
                "vega": round(self.varswap_vega_per_contract(sym), 6),
                "observations": max(0, len(st["closes"]) - 1)}

    def varswap_vega_per_contract(self, sym: str, strike: float | None = None) -> float:
        """$ per vol point of ONE contract struck at `strike` (default: the mark)."""
        st = self.varswaps.get(sym)
        if st is None:
            return 0.0
        k = strike if strike else (st["mark"] or st["k_fair"] or 1.0)
        return vs.remaining_vega(vs.MULTIPLIER, st["k_fair"], k, st["frac"])

    # ------------------------------------------------------------------
    # Tick, day, events
    # ------------------------------------------------------------------

    async def on_tick(self) -> None:
        """Every tick while the session is open: tick observations, the SOQ
        window, the model marks."""
        if not self._on:
            return
        t0 = time.perf_counter()
        for sym, st in self.varswaps.items():
            if sym not in self.s.books:
                continue
            if st["obs"] == "tick" and not st.get("started"):
                S = self.spot()             # S_0 = the first open tick's mark
                if S > 0 and len(st["closes"]) <= 1:
                    st["closes"], st["close_days"] = [S], [None]
                st["started"] = True
            elif not st["closes"]:
                S = self.spot()
                if S > 0:
                    st["closes"], st["close_days"] = [S], [None]
            elif st["obs"] == "tick":
                self._observe(sym, None)
                self._mark_varswap(sym)
        for sym in list(self.soq):
            await self._advance_soq(sym)
        self.write_marks()
        self.load_ms.append((time.perf_counter() - t0) * 1e3)
        del self.load_ms[:-5000]

    async def on_day(self, day: int) -> None:
        """Day boundary: daily observations, the §23.5 relaxation, reprice."""
        if not self._on:
            return
        first = self.last_day is None
        if not first and day <= int(self.last_day):
            return
        self.last_day = day
        for sym, st in self.varswaps.items():
            if sym not in self.s.books or st["obs"] != "daily":
                continue
            if not st["closes"] or first and len(st["closes"]) <= 1:
                S = self.spot()
                if S > 0:
                    st["closes"], st["close_days"] = [S], [day]
                continue
            self._observe(sym, day)
        relaxed = self._relax(day)
        if relaxed:
            self.s.options.vol.refresh([UND])
            self.s.options.reprice(force=True)
            await self.s.options.vol.publish([UND], reason="vol_relax")
        else:
            # Recompute through the publish hook: every recompute reaches
            # the SDK's on_vol (§23.9).
            await self.s.options.vol.publish([UND], reason="day")

    def before_vol_event(self, event: Any) -> None:
        """§23.5: a vol_spike / vol_crush on ARENA10 (or ALL) sets the term
        slope (term_a_spike / term_a_normal) before M12's bump reprices and
        publishes; the pre-event values become the relaxation anchor."""
        und = str(event.underlying or event.symbol or "ALL")
        if und.upper() != "ALL" and und != UND:
            return
        vol = self.s.options.vol
        if UND not in vol.underlyings:
            return
        if self.anchor is None:
            b = vol.bumps.get(UND) or [1.0, 0.0, 0.0]
            base = vol.base_surface(UND)
            self.anchor = {"mult": float(b[0]), "pts": float(b[1]),
                           "term_a": float(vol.term_a.get(UND, base.term[0]))}
        key = "term_a_spike" if event.kind == "vol_spike" else "term_a_normal"
        vol.term_a[UND] = float(self.cfg.get(key, DEFAULTS[key]))
        try:
            self.anchor["day"] = int(self.s.day_index())
        except Exception:
            self.anchor["day"] = 0
        logger.info("VOL PRODUCTS  %s on %s: ARENA10 term.a → %+.2f (relaxes, "
                    "half-life %g days)", event.kind, und, vol.term_a[UND],
                    float(self.cfg.get("vol_halflife_days", 3.0)))

    def _relax(self, day: int) -> bool:
        """One day of decay toward the anchor. True if the surface changed."""
        a = self.anchor
        if a is None or day <= int(a.get("day", -1)):
            return False
        vol = self.s.options.vol
        k = 0.5 ** (1.0 / float(self.cfg.get("vol_halflife_days") or 3.0))
        b = vol.bumps.get(UND)
        done = True
        if b is not None:
            b[0] = a["mult"] + (b[0] - a["mult"]) * k
            b[1] = a["pts"] + (b[1] - a["pts"]) * k
            done = abs(b[0] - a["mult"]) < 1e-4 and abs(b[1] - a["pts"]) < 1e-6
        if UND in vol.term_a:
            ta = a["term_a"] + (vol.term_a[UND] - a["term_a"]) * k
            vol.term_a[UND] = ta
            done = done and abs(ta - a["term_a"]) < 1e-4
        if done:
            if b is not None:
                b[0], b[1] = a["mult"], a["pts"]
            vol.term_a.pop(UND, None)
            self.anchor = None
        return True

    def holds_expiry(self, sym: str) -> bool:
        """A VX with params["soq"] waits for its vix_settlement: True while
        one is scheduled (unfired) or its window is still running."""
        w = self.soq.get(sym)
        if w is not None:
            return not w.get("done")
        cal = getattr(self.s, "calendar", None)
        from exchange.calendar import VIX_SETTLEMENT
        return any(ev.kind == VIX_SETTLEMENT and ev.symbol == sym and not ev.fired
                   for ev in (getattr(cal, "events", None) or []))

    async def fire_event(self, event: Any) -> None:
        """vix_settlement {tick, symbol}: open the SOQ window (§23.3)."""
        if not self._on:
            return
        sym = str(event.symbol or "VX1")
        if sym not in self.s.books:
            logger.warning("vix_settlement: %s is not listed — ignored", sym)
            return
        self.soq[sym] = {"start": int(self.s.tick), "values": [], "ticks": [],
                         "source": self.cfg.get("soq_source", "surface"),
                         "done": False, "price": None}
        logger.warning("SOQ  %s window opens (%d ticks, source %s)", sym,
                       self.soq_window(), self.soq[sym]["source"])

    async def _advance_soq(self, sym: str) -> None:
        w = self.soq[sym]
        if w.get("done"):
            return
        out = self.compute_vix(source=w["source"])
        if out is None:
            return
        w["values"].append(float(out["vix"]))
        w["ticks"].append(int(self.s.tick))
        # The window recomputes every tick (not on the publish cadence).
        self.recompute(reason="soq")
        await self.s.options.vol.publish([UND], reason="soq")
        if len(w["values"]) < self.soq_window():
            return
        price = vix.soq(w["values"])
        w.update({"done": True, "price": price})
        spec = self.s.specs[sym]
        snap = round(round(price / spec.tick_size) * spec.tick_size, 6)
        self.vx_fair[sym] = price
        self.s.ref_prices[sym] = price
        eng = self.s.price_engines.get(sym)
        if eng is not None:
            eng.impact_buffer, eng.fair_value, eng.market_price = 0.0, price, price
        await self.s._broadcast(SessionEvent(
            event="VIX_SETTLEMENT",
            message=f"{sym} special opening quotation {price:.4f} ({w['source']})",
            data={"symbol": sym, "soq": round(price, 6), "soq_tick_rounded": snap,
                  "source": w["source"], "window": len(w["values"]),
                  "values": [round(v, 6) for v in w["values"]],
                  "ticks": list(w["ticks"]), "tick": self.s.tick}))
        await self.s.settlement.expire(sym, spec)

    # ------------------------------------------------------------------
    # Roll (M9 §9.4 for VX)
    # ------------------------------------------------------------------

    async def roll_forward(self, expired: Any) -> None:
        """VX2 becomes VX1 (positions renamed, no P&L) and a new VX2 lists
        one cycle later — the M9 roll, with VX's own pricer and SOQ flag."""
        from dataclasses import replace
        from plugins.instruments.options_integration import identity_price_fn
        s, reg = self.s, self.s.registry
        front_sym, back_sym = f"{vix.VX_ROOT}1", f"{vix.VX_ROOT}2"
        back = s.specs[back_sym]
        mark = s.ref_prices.get(back_sym) or reg.prices.get(back_sym, 0.0)
        for team_id in list(s.portfolios):
            await s._cancel_resting_orders(team_id, "roll", symbol=back_sym)
        if back_sym in s.books:
            for team_id in list(s.portfolios):
                s.books[back_sym].cancel_team_orders(team_id)
        s._unlist(back_sym)
        p = dict(back.params, month=1, soq=True)
        new_front = replace(back, symbol=front_sym, name="ARENA VIX future, front",
                            params=p)
        p2 = dict(back.params, month=2, soq=False)
        cycle_days = int(p2.get("cycle_days", vix.VX_CYCLE_DAYS))
        if p2.get("expiry_tick") is not None:
            p2["expiry_tick"] = int(p2["expiry_tick"]) + int(
                p2.get("cycle_ticks") or cycle_days * self.tpd())
        new_back = replace(back, symbol=back_sym, name="ARENA VIX future, second month",
                           expiry_day=(back.expiry_day + cycle_days
                                       if back.expiry_day is not None else None),
                           params=p2)
        back_base = self._vx_value(new_back) or mark
        if reg.spec_for(front_sym) != new_front:
            reg.register_instrument(new_front, identity_price_fn(front_sym),
                                    base_price=mark, color=VX_COLOR, tick_order=TICK_ORDER)
            reg.register_instrument(new_back, identity_price_fn(back_sym),
                                    base_price=back_base, color=VX_COLOR,
                                    tick_order=TICK_ORDER)
        else:
            mark = reg.prices.get(front_sym, mark)
            back_base = reg.prices.get(back_sym, back_base)
        s._list_instrument(new_front, None, mark, VX_COLOR, tick_order=TICK_ORDER,
                           register=False)
        s._list_instrument(new_back, None, back_base, VX_COLOR, tick_order=TICK_ORDER,
                           register=False)
        self.soq.pop(front_sym, None)
        moved: dict[str, int] = {}
        for pf in s.portfolios.values():
            if back_sym not in pf.positions and back_sym not in pf.avg_cost:
                continue
            qty = pf.positions.pop(back_sym, 0)
            avg = pf.avg_cost.pop(back_sym, mark)
            if qty:
                pf.positions[front_sym] = qty
                pf.avg_cost[front_sym] = avg
                moved[pf.team_id] = qty
        for sp, base in ((new_front, mark), (new_back, back_base)):
            s._record_listing(sp, base, VX_COLOR, "roll")
        self.recompute(reason="roll")
        logger.warning("━━━  ROLL  %s → %s  ━━━  %d position(s) renamed, no cash "
                       "moved", back_sym, front_sym, len(moved))
        for team_id in moved:
            ws = s.clients.get(team_id)
            if ws:
                await s._send(ws, s.portfolios[team_id].to_message(s.ref_prices, s.specs))
        await s._announce_listing(
            [front_sym, back_sym], "roll",
            message=(f"{back_sym} is now {front_sym} (positions carried over, "
                     f"no P&L); a new {back_sym} is listed"),
            extra={"root": vix.VX_ROOT, "renamed": {back_sym: front_sym},
                   "positions_moved": moved, "expiry_day": new_back.expiry_day,
                   "expiry_tick": new_back.params.get("expiry_tick")})

    # ------------------------------------------------------------------
    # Margin (vix_scan, §23.6) and limits
    # ------------------------------------------------------------------

    def in_complex(self, spec: Any) -> bool:
        """The ARENA10 complex: the ARENA10 future, ARENA10 options, VX,
        variance swaps."""
        if vix.is_vx(spec) or vs.is_varswap(spec):
            return True
        if spec.symbol == UND:
            return True
        return spec.margin_model == "span_lite" and spec.underlying == UND

    def holds_complex(self, portfolio: Any, specs: Any = None) -> bool:
        """Whether the vix_scan applies to `portfolio`: an ARENA10 option, a
        VX or a variance swap (or a variance ledger left at zero contracts)."""
        import exchange.instruments as instruments
        for sym, qty in portfolio.positions.items():
            if not qty or sym == UND:
                continue
            spec = instruments.lookup(specs, sym)
            if self.in_complex(spec):
                return True
        tid = getattr(portfolio, "team_id", None)
        return any(t == tid for (t, _s) in self.ledger)

    def _scan_inputs(self, portfolio: Any, specs: Any,
                     extra: Mapping[str, int] | None) -> dict[str, Any]:
        from exchange import margin, margin_scan as ms
        import exchange.instruments as instruments
        import plugins.instruments.options as opt
        an = self.s.options
        group = margin.span_group(portfolio, specs, UND, extra)
        S = self.spot()
        r, q_div, first = float(config.OPTIONS_FLAT_RATE), 0.0, True
        surf = an.vol.surface(UND)
        base_sigma = surf.atm if surf is not None else 0.30
        rows = []
        for spec, qty in group:
            if spec.margin_model == "span_lite":
                a = an.analytics.get(spec.symbol)
                if a is not None:
                    T, sigma = a["T"], a["iv_mark"]
                    if first:
                        r, q_div, first = a["_r"], a["_q"], False
                else:
                    T = max(1.0 / 252.0, float(spec.expiry_day or 30) / 252.0)
                    sigma = base_sigma
                rows.append(ms.Position("option", qty, spec.multiplier,
                                        strike=float(spec.params["strike"]),
                                        right=spec.params["right"], T=T,
                                        american=opt.is_american(spec), sigma=sigma))
            elif spec.is_margin_settled:
                rows.append(ms.Position("future", qty, spec.multiplier))
            else:
                rows.append(ms.Position("equity", qty, spec.multiplier))
        positions = dict(portfolio.positions)
        for sym, dq in (extra or {}).items():
            positions[sym] = positions.get(sym, 0) + dq
        from exchange import vix_scan
        vxs, books = [], []
        tid = getattr(portfolio, "team_id", None)
        for sym in self.live_vx():
            qty = positions.get(sym, 0)
            if qty:
                vxs.append(vix_scan.VXPosition(qty, self.vx_days(instruments.lookup(specs, sym)),
                                               vix.VX_MULTIPLIER))
        for sym in self.live_varswaps():
            st = self.varswaps[sym]
            led = self.ledger.get((tid, sym))
            a = float(led["a"]) if led else 0.0
            dq = (extra or {}).get(sym, 0)
            if dq:
                a += vs.n_var(dq, st["mark"] or st["k_fair"] or 20.0)
            qty = positions.get(sym, 0)
            if a or qty:
                books.append(vix_scan.VarSwapPosition(
                    a=a, frac=st["frac"], k_fair=st["k_fair"] or st["mark"],
                    days=st["rem_days"], df=st["df"], qty=qty))
        return {"options": rows, "S": S, "sigma": base_sigma, "r": r, "q": q_div,
                "vx": vxs, "varswaps": books}

    def requirement(self, portfolio: Any, specs: Any, marks: Mapping[str, float] | None,
                    extra: Mapping[str, int] | None = None,
                    detail: dict | None = None) -> float:
        """vix_scan of the portfolio's ARENA10 complex (+ `extra` deltas)."""
        from exchange import margin_scan as ms
        from exchange import vix_scan
        x = self._scan_inputs(portfolio, specs, extra)
        n = (sum(abs(p.qty) for p in x["options"] if p.kind == "option")
             + sum(abs(v.qty) for v in x["vx"]) + sum(abs(b.qty) for b in x["varswaps"]))
        if x["S"] <= 0:
            return float(config.SPAN_MIN_PER_CONTRACT) * n
        if not (x["options"] or x["vx"] or x["varswaps"]):
            return 0.0
        pricer = ms.make_price_fn(x["r"], x["q"], int(config.OPTION_TREE_STEPS))
        return vix_scan.vix_scan_requirement(
            x["options"], x["S"], x["sigma"], pricer, x["vx"], x["varswaps"],
            price_scan_pct=float(config.SPAN_PRICE_SCAN_PCT),
            vol_scan_pts=float(config.SPAN_VOL_SCAN_PTS),
            vov_pts=float(config.VOV_SCAN_PTS), kappa=float(config.VIX_MEAN_REVERSION),
            min_per_contract=float(config.SPAN_MIN_PER_CONTRACT),
            long_option_credit=True, equity_offset_only=True, detail=detail)

    def cached_requirement(self, portfolio: Any, specs: Any,
                           marks: Mapping[str, float] | None) -> float:
        """requirement(), cached like span_lite (MARGIN_RECOMPUTE_TICKS
        buckets; recomputed at once when a complex position changes)."""
        bucket = int(self.s.tick) // max(1, int(config.MARGIN_RECOMPUTE_TICKS))
        tid = getattr(portfolio, "team_id", None)
        key = (bucket,
               tuple(sorted((s, q) for s, q in portfolio.positions.items() if q)),
               tuple(sorted((s, round(v["a"], 9)) for (t, s), v in self.ledger.items()
                            if t == tid)))
        cache = getattr(portfolio, "margin_cache", None)
        if cache is None:
            cache = {}
            try:
                portfolio.margin_cache = cache
            except AttributeError:
                pass
        hit = cache.get("vix_scan")
        if hit is not None and hit[0] == key:
            return hit[1]
        try:
            req = self.requirement(portfolio, specs, marks)
        except Exception:
            logger.exception("vix_scan failed — per-contract floor used")
            req = float(config.SPAN_MIN_PER_CONTRACT) * sum(
                abs(q) for q in portfolio.positions.values())
        cache["vix_scan"] = (key, req)
        return req

    def additional(self, portfolio: Any, specs: Any, marks: Mapping[str, float] | None,
                   extra: Mapping[str, int]) -> float:
        now = self.requirement(portfolio, specs, marks)
        after = self.requirement(portfolio, specs, marks, extra)
        return max(0.0, after - now)

    def add_vega(self, per: dict[str, float], positions: Mapping[str, int],
                 portfolio: Any) -> None:
        """Add VX (100 × β(T_e) per contract) and variance-swap vega (the
        ledger's remaining vega) to the ARENA10 bucket of team_vega."""
        tid = getattr(portfolio, "team_id", None)
        kappa = float(config.VIX_MEAN_REVERSION)
        total = 0.0
        for sym in self.live_vx():
            qty = positions.get(sym, 0)
            if qty:
                total += qty * vix.VX_MULTIPLIER * vix.beta(
                    self.vx_days(self.s.specs[sym]), kappa)
        for sym in self.live_varswaps():
            st = self.varswaps[sym]
            led = self.ledger.get((tid, sym))
            a = float(led["a"]) if led else 0.0
            held = portfolio.positions.get(sym, 0)
            dq = positions.get(sym, 0) - held
            if dq:
                a += vs.n_var(dq, st["mark"] or st["k_fair"] or 20.0)
            # dV/dK_fair per vol point = 2 a K_fair (1 − frac) df
            total += 2.0 * a * st["k_fair"] * (1.0 - st["frac"]) * st["df"]
        if total:
            per[UND] = per.get(UND, 0.0) + total

    def pretrade_check(self, team_id: str, portfolio: Any, spec: Any, msg: Any) -> Any:
        """INSUFFICIENT_MARGIN (vix_scan) and VEGA_LIMIT on a VX / variance-
        swap order, counting this bot's resting orders (§23.6)."""
        s = self.s
        sym = msg.symbol
        cur = portfolio.positions.get(sym, 0)
        book = s.books.get(sym)
        rest = book.open_quantity(team_id, msg.side, lambda t: t) if book is not None else 0
        worst = (cur + rest + msg.quantity if msg.side == "buy"
                 else cur - rest - msg.quantity)
        extra = {sym: worst - cur}
        try:
            needed = self.additional(portfolio, s.specs, s.ref_prices, extra)
        except Exception:
            logger.exception("vix_scan pre-trade scan failed for %s", sym)
            needed = 0.0
        if needed > 0:
            free = portfolio.free_cash(s.specs, s.ref_prices)
            if free < needed:
                return ErrorMsg(code="INSUFFICIENT_MARGIN", message=(
                    f"{sym} needs ${needed:,.2f} additional margin (vix_scan of "
                    f"your ARENA10 complex, crash-plus-spike stress included); "
                    f"you have ${free:,.2f} free"))
        limit = s.scenario.position_limit_of("vega")
        if limit:
            opts = s.options
            after = opts.team_vega(portfolio, extra)
            if after > float(limit) and after > opts.team_vega(portfolio):
                return ErrorMsg(code="VEGA_LIMIT", message=(
                    f"Order would take your net vega to ${after:,.0f} per vol "
                    f"point counting resting orders, VX and variance swaps "
                    f"included (limit ${float(limit):,.0f})"))
        return None

    # ------------------------------------------------------------------
    # Persistence (season-file key "vol_products_venue")
    # ------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Observations, ledgers and the relaxation anchor; {} when there is
        nothing (a season without vol weeks writes no key)."""
        if not (self.ledger or any(st["closes"] for st in self.varswaps.values())
                or self.anchor):
            return {}
        return {
            "closes": {sym: {"closes": list(st["closes"]),
                             "close_days": list(st["close_days"])}
                       for sym, st in self.varswaps.items() if st["closes"]},
            "ledger": {f"{t}|{s}": dict(v) for (t, s), v in self.ledger.items()},
            "anchor": dict(self.anchor) if self.anchor else None,
            "term_a": dict(self.s.options.vol.term_a),
            "last_day": self.last_day,
        }

    def restore(self, raw: Any, merge: bool = False) -> None:
        if not isinstance(raw, dict):
            return
        try:
            for sym, rec in (raw.get("closes") or {}).items():
                spec = self.s.specs[sym]
                st = self._varswap_state(spec) if vs.is_varswap(spec) else None
                if st is not None and (not merge or not st["closes"]):
                    st["closes"] = [float(x) for x in rec.get("closes") or []]
                    st["close_days"] = list(rec.get("close_days") or [])
            for key, v in (raw.get("ledger") or {}).items():
                t, s = str(key).split("|", 1)
                if merge and (t, s) in self.ledger:
                    continue
                self.ledger[(t, s)] = {k: float(v[k]) for k in ("a", "b", "paid", "avg")}
            if raw.get("anchor") and self.anchor is None:
                self.anchor = dict(raw["anchor"])
            for und, ta in (raw.get("term_a") or {}).items():
                self.s.options.vol.term_a.setdefault(str(und), float(ta))
            if raw.get("last_day") is not None:
                self.last_day = int(raw["last_day"])
        except (TypeError, ValueError, KeyError):
            logger.warning("Season file: unreadable vol_products_venue — ignored")


async def on_day(server: Any, day: int) -> None:
    """SettlementEngine day hook (registered at construction; no-op off)."""
    engine = getattr(server, "vol_products", None)
    if engine is not None and engine.active:
        await engine.on_day(day)
