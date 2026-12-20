"""
broker/rates_quoting.py — the reference broker's bond desk (multi-asset M10 §10.9).

A bond market maker thinks in YIELD, not price: it quotes a bid yield above
and an ask yield below the market's yield, and leans the whole quote on its
duration risk. Here:

    y_c       = the yield of the venue mark (the instrument_mark yield, moved
                by the mark's distance from the model price, via DV01)
    shift     = BOND_SKEW_BP_PER_DV01 × desk DV01 ($/bp)    long → yields up
    bid_yield = y_c + half + shift          ask_yield = y_c − half + shift

and converts both back to clean prices with the bond module's
price_from_yield (plugins/instruments/bonds.py) when the schedule is known —
the SecurityDef params plus the instrument_mark's day / next_coupon_day,
both protocol-2 data — else with the first-order DV01 approximation
P(y + δ) ≈ P − DV01 × δ.

Pure functions over BrokerState; no I/O. The broker calls bond_prices()
from quote_symbol and turns the pair into a ladder on the bond's tick grid.
"""

from __future__ import annotations

from typing import Any

import broker.config as config
import broker.feeds as feeds


def is_bond(state: Any, symbol: str) -> bool:
    """True when `symbol` is a bond (SecurityDef class, or the fallback table)."""
    spec = state.instruments.get(symbol) or {}
    if spec.get("asset_class"):
        return spec.get("asset_class") == "bond"
    return symbol in feeds.BONDS


def desk_dv01(state: Any) -> float:
    """The desk's DV01 in $/bp: PortfolioUpdate.dv01 when the venue sends it
    (protocol 2), else Σ position × instrument_mark dv01 × multiplier."""
    if getattr(state, "dv01", None):
        return float(state.dv01)
    total = 0.0
    for sym, qty in state.positions.items():
        if not qty or not feeds.is_rates(sym):
            continue
        mark = state.instrument_marks.get(sym) or {}
        terms = state.contract_terms(sym) or (10.0, 0.0)
        total += float(mark.get("dv01", 0.0)) * terms[0] * qty
    return total


def _price_at(state: Any, symbol: str, mark: dict, y: float, clean_at_y0: float,
              y0: float) -> float:
    """Clean price per 100 at yield `y`: exact when the schedule is known,
    first-order (DV01) otherwise."""
    spec = state.instruments.get(symbol) or {}
    params = spec.get("params") or {}
    try:
        from plugins.instruments import bonds
        return bonds.price_from_yield(
            y, float(params["coupon"]), int(params.get("frequency", 2)),
            int(mark["day"]), int(params["maturity_day"]),
            int(mark["next_coupon_day"]), str(params.get("day_count", "ACT/252")))
    except Exception:
        dv01 = float(mark.get("dv01", 0.0))
        return clean_at_y0 - dv01 * (y - y0) * 1e4


def bond_prices(state: Any, symbol: str, centre: float) -> tuple[float, float] | None:
    """(bid, ask) clean prices for a bond quoted in yield around `centre`
    (the venue mark), or None without a yield to quote from."""
    mark = state.instrument_marks.get(symbol) or {}
    y_model = mark.get("yield")
    dv01 = float(mark.get("dv01", 0.0))
    if y_model is None or dv01 <= 0 or mark.get("defaulted"):
        return None
    model = float(mark.get("clean", centre))
    # The venue mark's yield: the model yield moved by the price gap.
    y_c = float(y_model) + (model - centre) / dv01 / 1e4
    half = max(0.0, config.BOND_HALF_SPREAD_BP) / 1e4
    shift = config.BOND_SKEW_BP_PER_DV01 * desk_dv01(state) / 1e4
    bid = _price_at(state, symbol, mark, y_c + half + shift, centre, y_c)
    ask = _price_at(state, symbol, mark, y_c - half + shift, centre, y_c)
    # price_from_yield prices the MODEL's schedule exactly; re-centre it on
    # the venue mark so the two legs straddle where the market trades.
    mid_exact = _price_at(state, symbol, mark, y_c, centre, y_c)
    offset = centre - mid_exact
    bid, ask = bid + offset, ask + offset
    if ask <= bid:
        return None
    return bid, ask


def is_securitized(state: Any, symbol: str) -> bool:
    """True for an MBS pool or an ABS tranche (SecurityDef class, M13)."""
    spec = state.instruments.get(symbol) or {}
    return spec.get("asset_class") in ("mbs", "abs")


def effective_duration(state: Any, symbol: str, centre: float) -> float:
    """The instrument_mark's effective duration; for a tranche (no
    eff_duration published) DV01 per unit / (dirty value per unit) × 1e4."""
    mark = state.instrument_marks.get(symbol) or {}
    if mark.get("eff_duration") is not None:
        return float(mark["eff_duration"])
    spec = state.instruments.get(symbol) or {}
    params = spec.get("params") or {}
    value = centre / 100.0 * float(params.get("face", 1000.0)) * float(
        mark.get("factor", params.get("pool_factor", 1.0)))
    return float(mark.get("dv01", 0.0)) / value * 1e4 if value > 0 else 0.0


def mbs_prices(state: Any, symbol: str, centre: float) -> tuple[float, float] | None:
    """(bid, ask) for a pool or tranche quoted in price (§13.5): the venue
    mark ± MBS_HALF_TICKS ticks, shifted by −eff_duration × lean, the lean
    being MBS_SKEW_BP_PER_DV01 × the desk's DV01 in bp of yield. None for a
    retired pool or without terms."""
    spec = state.instruments.get(symbol) or {}
    mark = state.instrument_marks.get(symbol) or {}
    tick = float(spec.get("tick_size") or 0.03125)
    if centre <= 0 or float(mark.get("factor", 1.0)) <= 0:
        return None
    half = max(1, int(config.MBS_HALF_TICKS)) * tick
    lean_bp = config.MBS_SKEW_BP_PER_DV01 * desk_dv01(state)
    shift = -effective_duration(state, symbol, centre) * centre * lean_bp / 1e4
    bid, ask = centre - half + shift, centre + half + shift
    if bid <= 0 or ask <= bid:
        return None
    return bid, ask


def curve_anchor(state: Any) -> dict[str, float]:
    """Pillar → par yield (decimal) from the polled CBOE yield indices
    (broker/feeds.py:CURVE_FEEDS), whatever has arrived so far."""
    out = {}
    for key, pillar in feeds.CURVE_PILLARS.items():
        px = state.yahoo_prices.get(key)
        if px and px > 0:
            out[pillar] = float(px) / 100.0
    return out


def curve_from_feeds(state: Any) -> Any:
    """A ZeroCurve bootstrapped from curve_anchor(), or None (needs 3M and 5Y)."""
    par = curve_anchor(state)
    if not {"3M", "5Y"} <= set(par):
        return None
    try:
        from plugins.curves.rates import bootstrap_from_par
        return bootstrap_from_par(par)
    except Exception:
        return None


# ── Credit default swaps (M21 §21.10) ────────────────────────────────────

def is_cds(state: Any, symbol: str) -> bool:
    """True for a single-name CDS or an index series (SecurityDef class)."""
    spec = state.instruments.get(symbol) or {}
    return spec.get("asset_class") in ("cds", "cds_index")


def desk_cs01(state: Any) -> float:
    """The desk's CS01 in $/bp (+ bought protection): PortfolioUpdate.cs01
    when the venue sends it, else Σ position × instrument_mark cs01."""
    if getattr(state, "cs01", None):
        return float(state.cs01)
    return sum(float((state.instrument_marks.get(s) or {}).get("cs01", 0.0)) * q
               for s, q in state.positions.items() if q and is_cds(state, s))


def _off_the_run(state: Any, symbol: str) -> bool:
    spec = state.instruments.get(symbol) or {}
    if spec.get("asset_class") != "cds_index":
        return False
    p = spec.get("params") or {}
    root, series = p.get("root"), int(p.get("series", 1))
    return any((s.get("params") or {}).get("root") == root
               and int((s.get("params") or {}).get("series", 1)) > series
               for s in state.instruments.values())


def cds_prices(state: Any, symbol: str, centre: float) -> tuple[float, float] | None:
    """(bid, ask) spreads for a CDS: centre ∓ max(1 bp, 5% × s) (×2 for an
    off-the-run index), the pair shifted by −CDS_SKEW_BP_PER_CS01 × the
    desk's CS01. None for a defaulted name (its book is halted)."""
    mark = state.instrument_marks.get(symbol) or {}
    if centre <= 0 or mark.get("defaulted"):
        return None
    half = max(config.CDS_MIN_HALF_BP, config.CDS_HALF_FRAC * centre)
    if _off_the_run(state, symbol):
        half *= 2.0
    shift = -config.CDS_SKEW_BP_PER_CS01 * desk_cs01(state)
    bid, ask = centre - half + shift, centre + half + shift
    if bid <= 0 or ask <= bid:
        return None
    return bid, ask


# ── Volatility products (M23 §23.7) ──────────────────────────────────────

def is_vol_product(state: Any, symbol: str) -> bool:
    """True for a VX future or a variance swap (SecurityDef terms)."""
    spec = state.instruments.get(symbol) or {}
    return (spec.get("asset_class") == "varswap"
            or bool((spec.get("params") or {}).get("vx")))


def desk_vega(state: Any) -> float:
    """The desk's net vega ($ per vol point) in VX and variance swaps, from
    the venue's instrument marks: VX 100 × β per contract, a swap its
    remaining vega per contract."""
    total = 0.0
    for sym, qty in state.positions.items():
        if not qty or not is_vol_product(state, sym):
            continue
        mark = state.instrument_marks.get(sym) or {}
        spec = state.instruments.get(sym) or {}
        if spec.get("asset_class") == "varswap":
            total += qty * float(mark.get("vega", 100.0))
        else:
            total += qty * float(spec.get("multiplier") or 100.0) * float(mark.get("beta", 1.0))
    return total


def vol_product_prices(state: Any, symbol: str, centre: float) -> tuple[float, float] | None:
    """(bid, ask) for a VX (centre ∓ VX_HALF_SPREAD) or a variance swap
    (∓ VARSWAP_HALF_SPREAD vol points), shifted by −VOL_SKEW_PER_VEGA × the
    desk's net vega."""
    if centre <= 0:
        return None
    spec = state.instruments.get(symbol) or {}
    half = (config.VARSWAP_HALF_SPREAD if spec.get("asset_class") == "varswap"
            else config.VX_HALF_SPREAD)
    shift = -config.VOL_SKEW_PER_VEGA * desk_vega(state)
    bid, ask = centre - half + shift, centre + half + shift
    if bid <= 0 or ask <= bid:
        return None
    return bid, ask


# ── Hybrids (M25 §25.7) ──────────────────────────────────────────────────

def is_hybrid(state: Any, symbol: str) -> bool:
    """True for a convertible bond or a preferred share (SecurityDef class)."""
    spec = state.instruments.get(symbol) or {}
    return spec.get("asset_class") in ("convertible", "preferred")


def delta_adjusted_bonds(state: Any, symbol: str) -> float:
    """The convertible inventory the desk's position in the underlying does
    not hedge, in bonds: pos + und_shares / delta_shares (a long bond hedged
    by Δ shares short counts as zero)."""
    pos = float(state.positions.get(symbol, 0) or 0)
    spec = state.instruments.get(symbol) or {}
    und = spec.get("underlying")
    delta = float((state.instrument_marks.get(symbol) or {}).get("delta_shares", 0.0))
    if not pos or not und or delta <= 1e-9:
        return pos
    return pos + float(state.positions.get(und, 0) or 0) / delta


def hybrid_prices(state: Any, symbol: str, centre: float) -> tuple[float, float] | None:
    """(bid, ask) for a hybrid: around the model (convertible clean / the
    preferred's mark, else `centre`), ∓ the class half-spread, skewed by the
    delta-adjusted inventory (convertibles) or the shares held (preferreds).
    None after a default or during a call notice (the bond is converting)."""
    mark = state.instrument_marks.get(symbol) or {}
    spec = state.instruments.get(symbol) or {}
    if mark.get("defaulted") or mark.get("call_notice"):
        return None
    if spec.get("asset_class") == "convertible":
        model = float(mark.get("clean") or centre or 0.0)
        half = config.CB_HALF_SPREAD
        shift = -config.CB_SKEW_PTS_PER_BOND * delta_adjusted_bonds(state, symbol)
    else:
        model = float(mark.get("mark") or centre or 0.0)
        half = config.PFD_HALF_SPREAD
        shift = -config.PFD_SKEW_PER_SHARE * float(state.positions.get(symbol, 0) or 0)
    if model <= 0:
        return None
    bid, ask = model - half + shift, model + half + shift
    if bid <= 0 or ask <= bid:
        return None
    return bid, ask
