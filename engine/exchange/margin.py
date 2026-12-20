"""
exchange/margin.py — initial-margin models for margin-settled instruments.

A future does not pay its notional: it posts margin. How much is the spec's
`margin_model` (a key in MODELS) applied to its position. Pure functions over
specs and marks, no I/O.

    flat_per_contract   |qty| × params["margin_per_contract"]
                        (ARENA10: config.FUTURES_MARGIN_PER_CONTRACT, $40)
    pct_of_notional     |qty| × mark × multiplier × params["margin_pct"]  (M9)
    dv01_based          |DV01 $/bp × qty| × config.DV01_MARGIN_BP       (M10)
    none                0

A flat-per-contract spec that does not set `margin_per_contract` uses the
venue default config.FUTURES_MARGIN_PER_CONTRACT, read live — the env var,
and anything that adjusts it at runtime, keeps working.

    span_lite           per-underlying scenario scan over options + futures +
                        shares (M12 §12.4; exchange/margin_scan.py)
    dv01_based          |dv01 × qty| × config.DV01_MARGIN_BP (swaps, M12 §12.5)

portfolio_requirement() is a per-symbol sum plus, when the portfolio holds
any span_lite contract, the per-underlying scan (no inter-underlying offset).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Mapping, Protocol

import exchange.config as config
import exchange.fx_ledger as fx_ledger
import exchange.instruments as instruments

if TYPE_CHECKING:
    from plugins.instruments.spec import InstrumentSpec


class MarginModel(Protocol):
    """One way of turning a position into an initial-margin requirement."""

    key: str

    def requirement(self, spec: "InstrumentSpec", qty: int, mark: float) -> float:
        """Margin for `qty` units at `mark`, per symbol, >= 0."""
        ...


class FlatPerContract:
    """A fixed dollar amount per contract, long or short alike."""

    key = "flat_per_contract"

    @staticmethod
    def per_contract(spec: "InstrumentSpec") -> float:
        """The spec's per-contract figure, or the venue default (live)."""
        return float(spec.params.get("margin_per_contract",
                                     config.FUTURES_MARGIN_PER_CONTRACT))

    def requirement(self, spec: "InstrumentSpec", qty: int, mark: float) -> float:
        return abs(qty) * self.per_contract(spec)


class PctOfNotional:
    """A fraction of the position's notional at the mark."""

    key = "pct_of_notional"

    def requirement(self, spec: "InstrumentSpec", qty: int, mark: float) -> float:
        if spec.params.get("pair_kind") == "ndf":
            # M16: an NDF's notional is its USD amount (1,000 per lot), not
            # quote-currency units × the rate.
            return abs(qty) * spec.multiplier * float(spec.params["margin_pct"])
        return abs(qty) * mark * spec.multiplier * float(spec.params["margin_pct"])


class NoMargin:
    """Nothing posted (cash instruments)."""

    key = "none"

    def requirement(self, spec: "InstrumentSpec", qty: int, mark: float) -> float:
        return 0.0


class SpanLite:
    """Portfolio-level scenario scan for options (M12 §12.4).

    The real requirement is computed per UNDERLYING over every option,
    future and share on it (span_lite_group below, from
    portfolio_requirement). `requirement` here is the standalone figure for
    one position — the same scan over that position alone — for callers
    that ask per symbol.
    """

    key = "span_lite"

    def requirement(self, spec: "InstrumentSpec", qty: int, mark: float) -> float:
        if not qty:
            return 0.0
        return span_lite_group(spec.underlying, [(spec, qty)], None, {})


class Dv01Based:
    """Rates risk margin (M10 §10.8, ZN and swaps): the loss on a
    config.DV01_MARGIN_BP-bp move, |DV01 $/bp × qty| × DV01_MARGIN_BP.

    The DV01 comes from the live market state
    (exchange/instruments.py:dv01_per_unit — bonds/ZN from M10's
    MarketState, swaps from the venue's swap engine, M12). Before the
    contract's first price there is none; the requirement then falls back to
    params["margin_pct"] (default 3%) of notional, so margin is never zero.
    """

    key = "dv01_based"

    def requirement(self, spec: "InstrumentSpec", qty: int, mark: float) -> float:
        dv01 = instruments.dv01_per_unit(spec)
        if dv01:
            return abs(dv01 * qty) * float(config.DV01_MARGIN_BP)
        return (abs(qty) * mark * spec.multiplier
                * float(spec.params.get("margin_pct", 0.03)))


class CdsLite:
    """Credit default swaps (M21 §21.8): a per-issuer CS01 scan plus a
    jump-to-default charge for net sellers, over every CDS and the index
    decomposed into its names (cds_lite_requirement below, from
    portfolio_requirement). `requirement` is one position's standalone
    figure."""

    key = "cds_lite"

    def requirement(self, spec: "InstrumentSpec", qty: int, mark: float) -> float:
        if not qty:
            return 0.0
        exposures, n = cds_exposures({spec.symbol: qty}, {spec.symbol: spec})
        return cds_lite_requirement(exposures, n)


class VixScan:
    """The ARENA10-complex scan with vol-of-vol stress (M23 §23.6;
    exchange/vix_scan.py). The real requirement is portfolio-level —
    ``portfolio_requirement`` hands the whole complex to the venue's
    VolProductsEngine, and its pre-trade check runs the scan with the
    order. Per symbol (the generic futures check) only the per-contract
    floor is charged, so a hedging VX order is never refused on its own."""

    key = "vix_scan"

    def requirement(self, spec: "InstrumentSpec", qty: int, mark: float) -> float:
        return abs(qty) * float(config.SPAN_MIN_PER_CONTRACT)


MODELS: dict[str, MarginModel] = {
    m.key: m for m in (FlatPerContract(), PctOfNotional(), NoMargin(),
                       SpanLite(), Dv01Based(), CdsLite(), VixScan())
}


def _vix_engine(specs: Any) -> Any:
    """The venue's VolProductsEngine while vol_products_enabled is on (M23),
    else None — every pre-M23 path sees None and is unchanged."""
    eng = getattr(specs, "vol_products", None)
    return eng if eng is not None and getattr(eng, "active", False) else None


def requires_margin(spec: "InstrumentSpec") -> bool:
    """True when a spec posts initial margin (M21: any model but "none", so
    a cash_t0 class such as a CDS can carry margin). For every pre-M21
    class this is exactly "margin-settled or span_lite"."""
    return spec.margin_model != "none"


def model_for(spec: "InstrumentSpec") -> MarginModel:
    """The spec's margin model. Raises KeyError naming the unknown key."""
    try:
        return MODELS[spec.margin_model]
    except KeyError:
        raise KeyError(f"{spec.symbol}: unknown margin model "
                       f"{spec.margin_model!r} (known: {sorted(MODELS)})") from None


def symbol_requirement(spec: "InstrumentSpec", qty: int, mark: float) -> float:
    """Initial margin for one symbol's position, in the BASE currency.

    A model computes in the spec's currency; M11 converts a foreign one
    (SX5E1's margin is EUR) through the FX ledger. USD specs are untouched.
    """
    req = model_for(spec).requirement(spec, qty, mark)
    if spec.currency != fx_ledger.BASE and req:
        req *= fx_ledger.rate_to_base(spec.currency)
    return req


def portfolio_requirement(portfolio: Any,
                          specs: Mapping[str, "InstrumentSpec"] | None,
                          marks: Mapping[str, float] | None) -> float:
    """Total margin tied up by a portfolio's margin-settled positions.

    Summed in position order, so for ARENA10 the figure is exactly the pre-M8
    Portfolio.futures_margin(). A portfolio holding any span_lite contract
    (a listed option, M12) adds the per-underlying scan (span_requirement);
    futures on a scanned underlying are then margined inside the scan, not
    by their own model.
    """
    marks = marks or {}
    span_unds = _span_underlyings(portfolio, specs)
    vixe = _vix_engine(specs)                   # M23: the ARENA10 complex
    vix_on = vixe is not None and vixe.holds_complex(portfolio, specs)
    if vix_on:
        span_unds.discard(vixe_und(vixe))
    total = 0
    has_cds = False
    # M27 §27.4: the futures spread credit, only while combos_enabled (the
    # venue's ComboEngine on specs.combos) — every other week skips it.
    combos = getattr(specs, "combos", None)
    spread_legs: list | None = [] if (combos is not None and combos.credit_on) else None
    for sym, qty in portfolio.positions.items():
        if not qty:
            continue
        spec = instruments.lookup(specs, sym)
        if not requires_margin(spec):
            continue
        if vix_on and vixe.in_complex(spec):
            continue                            # scanned by vix_scan below
        if spec.asset_class in instruments.CDS_CLASSES:      # M21: portfolio-level
            has_cds = True
            continue
        if span_unds and _scan_key(spec, span_unds) is not None:
            continue
        if not spec.is_margin_settled:
            continue        # (only span_lite options get here; scanned above)
        mark = marks.get(sym) or portfolio.avg_cost.get(sym, 0.0)
        req = symbol_requirement(spec, qty, mark)
        total += req
        if (spread_legs is not None and spec.margin_model == "pct_of_notional"
                and spec.asset_class == "future" and req):
            from plugins.instruments.combo import futures_root
            spread_legs.append((futures_root(spec), qty, req / abs(qty)))
    if spread_legs:
        from plugins.instruments.combo import spread_credit
        total -= spread_credit(spread_legs)
    if span_unds:
        total += span_requirement(portfolio, specs, marks, span_unds)
    if has_cds:
        total += cds_requirement(portfolio.positions, specs)
    if vix_on:
        total += vixe.cached_requirement(portfolio, specs, marks)
    return total


def vixe_und(engine: Any) -> str:
    """The underlying a vix_scan complex replaces in span_lite (ARENA10)."""
    return str(getattr(engine, "UND", None) or "ARENA10")


# ---------------------------------------------------------------------------
# cds_lite (M21 §21.8)
# ---------------------------------------------------------------------------

def cds_lite_requirement(exposures: Mapping[str, Mapping[str, float]],
                         n_contracts: float) -> float:
    """The §21.8 requirement from per-issuer exposures::

        scan_i = |CS01_i| × max(CDS_SCAN_BP_MIN, CDS_SCAN_FRAC × s_i)
        JTD_i  = max(0, net_sold_notional_i) × (1 − R_i − U_i)
        req    = Σ_i (scan_i + JTD_MARGIN_FRAC × JTD_i) + CDS_MIN_PER_CONTRACT × Σ|qty|

    ``exposures[issuer]`` = {cs01 (signed, + bought protection),
    net_sold_notional, bond_cs01 (>= 0: long bonds' spread DV01), spread_bp,
    recovery, upfront}. A long bond offsets bought protection's scan only —
    the M12 offset-only rule: it absorbs CDS losses, it is never charged for
    its own downside.
    """
    req = 0.0
    floor = float(config.CDS_SCAN_BP_MIN)
    frac = float(config.CDS_SCAN_FRAC)
    for e in exposures.values():
        c = float(e.get("cs01", 0.0))
        if c > 0:
            c = max(0.0, c - float(e.get("bond_cs01", 0.0)))
        scan = abs(c) * max(floor, frac * float(e.get("spread_bp", 0.0)))
        sold = max(0.0, float(e.get("net_sold_notional", 0.0)))
        jtd = sold * max(0.0, 1.0 - float(e.get("recovery", 0.4)) - float(e.get("upfront", 0.0)))
        req += scan + float(config.JTD_MARGIN_FRAC) * jtd
    return req + float(config.CDS_MIN_PER_CONTRACT) * float(n_contracts)


def cds_exposures(positions: Mapping[str, int],
                  specs: Mapping[str, "InstrumentSpec"] | None,
                  ms: Any = None) -> tuple[dict[str, dict[str, float]], float]:
    """Per-issuer exposures of every CDS / index position in `positions`
    (the index decomposed: each contract puts factor / n_live × N on each
    live name) plus long issuer bonds as the scan offset; and Σ|contracts|."""
    from plugins.instruments import credit_integration as ci
    ms = ms if ms is not None else ci._market()
    out: dict[str, dict[str, float]] = {}
    n = 0.0
    if ms is None or getattr(ms, "credit", None) is None:
        return out, n
    credit = ms.credit
    marks = getattr(ms, "marks", None) or {}

    def row(iid: str) -> dict[str, float] | None:
        if iid in out:
            return out[iid]
        unit = ci.issuer_unit(ms, iid)
        if unit is None:
            return None
        out[iid] = {"cs01": 0.0, "net_sold_notional": 0.0, "bond_cs01": 0.0,
                    "spread_bp": unit["spread_bp"], "recovery": unit["recovery"],
                    "upfront": unit["upfront"], "rpv01": unit["rpv01"]}
        return out[iid]

    for sym, qty in positions.items():
        if not qty:
            continue
        spec = instruments.lookup(specs, sym)
        if spec.asset_class not in instruments.CDS_CLASSES:
            continue
        n += abs(qty)
        notional = ci.notional_of(spec)
        if spec.asset_class == "cds":
            iid = str(spec.params.get("issuer"))
            iss = credit.issuers.get(iid)
            if iss is None or iss.defaulted:
                continue
            r = row(iid)
            if r is None:
                continue
            cs01 = float((marks.get(sym) or {}).get("cs01", r["rpv01"] * notional / 1e4))
            r["cs01"] += qty * cs01
            r["net_sold_notional"] -= qty * notional
            continue
        rec = ci.index_record(spec, ms)
        live = [c for c in rec["live"]
                if c in credit.issuers and not credit.issuers[c].defaulted]
        if not live:
            continue
        per = float(rec["factor"]) / len(live) * notional
        for iid in live:
            r = row(iid)
            if r is None:
                continue
            r["cs01"] += qty * per * r["rpv01"] / 1e4
            r["net_sold_notional"] -= qty * per
    if out:
        for sym, qty in positions.items():
            if qty <= 0:
                continue
            spec = instruments.lookup(specs, sym)
            if spec.asset_class != "bond":
                continue
            iss = credit.issuer_for_symbol(sym)
            if iss is None or iss.id not in out:
                continue
            out[iss.id]["bond_cs01"] += qty * instruments.dv01_per_unit(spec)
    return out, n


def cds_requirement(positions: Mapping[str, int],
                    specs: Mapping[str, "InstrumentSpec"] | None,
                    extra: Mapping[str, int] | None = None) -> float:
    """cds_lite margin of `positions` (+ `extra` {symbol: dqty}), base ccy."""
    if extra:
        positions = dict(positions)
        for sym, dq in extra.items():
            positions[sym] = positions.get(sym, 0) + dq
    exposures, n = cds_exposures(positions, specs)
    if not n:
        return 0.0
    return cds_lite_requirement(exposures, n)


# ---------------------------------------------------------------------------
# span_lite (M12 §12.4)
# ---------------------------------------------------------------------------

def _span_underlyings(portfolio: Any,
                      specs: Mapping[str, "InstrumentSpec"] | None) -> set[str]:
    """Underlyings of every open span_lite (option) position."""
    out: set[str] = set()
    for sym, qty in portfolio.positions.items():
        if qty and "_" in sym:          # option symbols are <und>_<n>D_<C|P><K>
            spec = instruments.lookup(specs, sym)
            if spec.margin_model == "span_lite" and spec.underlying:
                out.add(spec.underlying)
    return out


def _scan_key(spec: "InstrumentSpec", unds: set[str]) -> str | None:
    """The scanned underlying a position belongs to, or None.

    Options on U, shares of U, and futures on U (whose symbol or whose
    underlying is U — ARENA10 options sit on the ARENA10 future itself).
    """
    if spec.margin_model == "span_lite":
        return spec.underlying if spec.underlying in unds else None
    if spec.asset_class == "convertible":            # M25 §25.6: offset-only
        return spec.underlying if spec.underlying in unds else None
    if spec.symbol in unds:
        return spec.symbol
    if spec.asset_class == "future" and spec.underlying in unds:
        return spec.underlying
    return None


def span_group(portfolio: Any, specs: Mapping[str, "InstrumentSpec"] | None,
               und: str, extra: Mapping[str, int] | None = None
               ) -> list[tuple["InstrumentSpec", int]]:
    """(spec, qty) of every position scanned under `und` (+ `extra` deltas)."""
    positions = dict(portfolio.positions)
    for sym, dq in (extra or {}).items():
        positions[sym] = positions.get(sym, 0) + dq
    out = []
    for sym, qty in positions.items():
        if not qty:
            continue
        spec = instruments.lookup(specs, sym)
        if _scan_key(spec, {und}) == und:
            out.append((spec, qty))
    return out


def span_lite_group(und: str, group: list[tuple["InstrumentSpec", int]],
                    analytics: Any, marks: Mapping[str, float]) -> float:
    """span_lite requirement for one underlying's positions (§12.4).

    Delegates to exchange/margin_scan.span_lite_requirement with the M12
    defaults equity_offset_only=True, long_option_credit=True. Inputs come
    from the venue's OptionsEngine (`analytics`: spot, T, iv_mark, r, q per
    contract); without one (an offline table) T comes from the spec's
    expiry day, sigma = 0.30, r = OPTIONS_FLAT_RATE, q = 0.
    """
    from exchange import margin_scan as ms
    import plugins.instruments.options as opt
    if not group:
        return 0.0
    S = analytics.spot(und) if analytics is not None else 0.0
    S = S or float(marks.get(und) or 0.0)
    n_contracts = sum(abs(q) for spec, q in group if spec.margin_model == "span_lite")
    if S <= 0:
        # No mark for the underlying: the per-contract floor only.
        return float(config.SPAN_MIN_PER_CONTRACT) * n_contracts
    positions = []
    r = float(config.OPTIONS_FLAT_RATE)
    q_div = 0.0
    base_sigma = 0.30
    if analytics is not None:
        surf = analytics.vol.surface(und)
        if surf is not None:
            base_sigma = surf.atm
    first = True
    for spec, qty in group:
        if spec.margin_model == "span_lite":
            a = analytics.analytics.get(spec.symbol) if analytics is not None else None
            if a is not None:
                T, sigma = a["T"], a["iv_mark"]
                if first:
                    r, q_div, first = a["_r"], a["_q"], False
            else:
                T = max(1.0 / 252.0, float(spec.expiry_day or 30) / 252.0)
                sigma = base_sigma
            positions.append(ms.Position(
                "option", qty, spec.multiplier, strike=float(spec.params["strike"]),
                right=spec.params["right"], T=T, american=opt.is_american(spec),
                sigma=sigma))
        elif spec.is_margin_settled:
            positions.append(ms.Position("future", qty, spec.multiplier))
        elif spec.asset_class == "convertible":
            # M25 §25.6: repriced on its lattice at every scan point.
            hyb = getattr(getattr(analytics, "s", None), "hybrids", None)
            vals = None
            if hyb is not None and hyb.active:
                pts = ms.scan_scenarios(S, float(config.SPAN_PRICE_SCAN_PCT),
                                        float(config.SPAN_VOL_SCAN_PTS))
                vals = hyb.scan_values(spec.symbol, S, base_sigma, pts)
            if vals is not None:
                positions.append(ms.Position("cash", qty, 1.0, values=tuple(vals)))
        else:
            positions.append(ms.Position("equity", qty, spec.multiplier))
    pricer = ms.make_price_fn(r, q_div, int(config.OPTION_TREE_STEPS))
    return ms.span_lite_requirement(
        positions, S, base_sigma, pricer,
        price_scan_pct=float(config.SPAN_PRICE_SCAN_PCT),
        vol_scan_pts=float(config.SPAN_VOL_SCAN_PTS),
        min_per_contract=float(config.SPAN_MIN_PER_CONTRACT),
        long_option_credit=True, equity_offset_only=True)


def _span_to_base(group: list, req: float) -> float:
    """A scan computes in the options' currency; M11 converts a foreign one
    to the base currency, as symbol_requirement does (USD untouched)."""
    ccy = next((spec.currency for spec, _ in group
                if spec.margin_model == "span_lite"), fx_ledger.BASE)
    if ccy != fx_ledger.BASE and req:
        req *= fx_ledger.rate_to_base(ccy)
    return req


def span_requirement(portfolio: Any, specs: Mapping[str, "InstrumentSpec"] | None,
                     marks: Mapping[str, float] | None,
                     unds: set[str] | None = None) -> float:
    """Sum over underlyings of the span_lite scan (no inter-underlying offset).

    Cached on `portfolio.margin_cache` per underlying: recomputed every
    MARGIN_RECOMPUTE_TICKS ticks of the venue clock, and immediately when
    any position in the underlying's group changes (a fill).
    """
    import logging
    marks = marks or {}
    unds = unds if unds is not None else _span_underlyings(portfolio, specs)
    analytics = getattr(specs, "analytics", None)
    bucket = None
    if analytics is not None:
        bucket = int(analytics.s.tick) // max(1, int(config.MARGIN_RECOMPUTE_TICKS))
    cache = getattr(portfolio, "margin_cache", None)
    if cache is None:
        cache = {}
        try:
            portfolio.margin_cache = cache
        except AttributeError:
            pass
    total = 0.0
    for und in sorted(unds):
        group = span_group(portfolio, specs, und)
        key = (bucket, tuple(sorted((spec.symbol, q) for spec, q in group)))
        hit = cache.get(und)
        if bucket is not None and hit is not None and hit[0] == key:
            total += _span_to_base(group, hit[1])
            continue
        try:
            req = span_lite_group(und, group, analytics, marks)
        except Exception:               # a scan must never crash the venue
            logging.getLogger("exchange.server").exception(
                "span_lite scan for %s failed — per-contract floor used", und)
            req = float(config.SPAN_MIN_PER_CONTRACT) * sum(
                abs(q) for spec, q in group if spec.margin_model == "span_lite")
        cache[und] = (key, req)                 # own currency; FX applied live
        total += _span_to_base(group, req)
    return total


def span_additional(portfolio: Any, specs: Mapping[str, "InstrumentSpec"] | None,
                    marks: Mapping[str, float] | None, und: str,
                    extra: Mapping[str, int]) -> float:
    """Extra span margin `extra` {symbol: dqty} would need on `und` (uncached)."""
    marks = marks or {}
    vixe = _vix_engine(specs)                   # M23: ARENA10 → vix_scan
    if vixe is not None and und == vixe_und(vixe):
        return vixe.additional(portfolio, specs, marks, extra)
    analytics = getattr(specs, "analytics", None)
    now = span_lite_group(und, span_group(portfolio, specs, und), analytics, marks)
    after_group = span_group(portfolio, specs, und, extra)
    after = span_lite_group(und, after_group, analytics, marks)
    return _span_to_base(after_group, max(0.0, after - now))


def portfolio_greeks(portfolio: Any,
                     specs: Mapping[str, "InstrumentSpec"] | None
                     ) -> dict[str, dict[str, float]]:
    """PortfolioUpdate.greeks (M12): per-underlying net greeks, {} without options."""
    analytics = getattr(specs, "analytics", None)
    if analytics is None:
        return {}
    if not analytics.contracts:
        hyb = getattr(analytics.s, "hybrids", None)      # M25: convertibles only
        if hyb is None or not hyb.active:
            return {}
    return analytics.portfolio_greeks(portfolio, specs)


def additional_requirement(spec: "InstrumentSpec", cur_qty: int,
                           worst_qty: int, mark: float) -> float:
    """Extra margin an order needs to take the position from cur to worst."""
    return max(0.0, symbol_requirement(spec, worst_qty, mark)
               - symbol_requirement(spec, cur_qty, mark))
