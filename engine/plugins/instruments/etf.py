"""
plugins/instruments/etf.py — exchange-traded funds (M22,
docs/MULTI_ASSET_IMPLEMENTATION.md §22.1–§22.2, §22.6).

An ETF share is INVENTORY like an equity (asset class "etf": shortable under
the same locate/SSR rules, no starting grant) whose fund holds a fixed
basket per creation unit (CU). Pure math and the spec table live here; the
venue side (the house fund account, NAV publication, creations and
redemptions, flows) is exchange/etf.py.

    shares_out              = CU × units outstanding
    NAV (official, per day) = (Σ_i H_i × P_i^close + Cash) / shares_out
    iNAV (every tick)       = (Σ_i H_i × P_i^mark  + Cash) / shares_out     bonds at dirty value
    cash component per CU   = CU × (iNAV − basket value per share)
    premium_bp              = (mid_ETF / iNAV − 1) × 1e4
    band_bp                 = 1e4 × (2 × taker + h_basket + h_etf) + 1e4 × fee / (CU × iNAV)

Because ARENA10 is the equal-weighted average of PRICES
(plugins/securities/futures.py), 100 shares of each member per 1,000-share
CU replicate it exactly: one ETF share = 0.1 share of each member, so the
basket value per share IS the index, with no rebalancing.

The §22.2 worked example is the test oracle (tests/test_etf_nav.py,
tests/test_etf_arb.py): basket 290.20, cash 0.15 ⇒ iNAV 290.35; bid 292.00
⇒ premium 56.83 bp; AP profit per CU +381.38; band 48.61 bp.
"""

from __future__ import annotations

import math
import statistics
from typing import Any, Callable, Mapping

from plugins.instruments.spec import InstrumentSpec

GATE = "etfs_enabled"
TICK_ORDER = 5            # after bonds (1), ZN (2), securitized (3), CDS (4)
SEED_UNITS = 200          # CUs the house issuer creates at configure (§22.1)
DISTRIBUTION_DAYS = 10    # an ETF dividend every N days (§22.2)
CASH_BUFFER = 0.05        # per share kept back from each distribution
BAND_HALF_SPREAD_BP = 5.0  # h_basket = h_etf in the published band (§22.2)

ARENA10_MEMBERS: tuple[str, ...] = (
    "AAPL", "MSFT", "NVDA", "TSLA", "AMZN",
    "GOOGL", "META", "NFLX", "AMD", "INTC",
)

#: symbol → definition (§22.1's table). `kind` decides how a member is
#: valued (equity: venue mark; bond: model clean + accrued, × multiplier).
ETFS: dict[str, dict[str, Any]] = {
    "ARENA10_ETF": {
        "name": "ARENA-10 ETF", "kind": "equity",
        "basket": {s: 100 for s in ARENA10_MEMBERS},
        "cu_shares": 1000, "expense_ratio": 0.0009, "creation_fee": 250.0,
        "default": True, "requires": None, "color": "#fde047",
    },
    "UST_ETF": {
        "name": "US Treasury ETF", "kind": "bond",
        "basket": {"UST2Y": 1, "UST5Y": 1, "UST10Y": 1, "UST30Y": 1},
        "cu_shares": 100, "expense_ratio": 0.0015, "creation_fee": 100.0,
        "default": True, "requires": "rates_enabled", "color": "#93c5fd",
    },
    "CORP_ETF": {
        "name": "Corporate Bond ETF", "kind": "bond",
        "basket": {"CORP_A_AAA": 1, "CORP_B_A": 1, "CORP_C_BBB": 1, "CORP_D_BB": 1},
        "cu_shares": 100, "expense_ratio": 0.0030, "creation_fee": 100.0,
        "default": False, "requires": "rates_enabled", "color": "#86efac",
    },
    "SEMI_ETF": {
        "name": "Semiconductor ETF", "kind": "equity",
        "basket": {"NVDA": 100, "AMD": 100, "INTC": 500},
        "cu_shares": 1000, "expense_ratio": 0.0035, "creation_fee": 150.0,
        "default": False, "requires": None, "color": "#f0abfc",
    },
}

#: Keys the scenario's optional "etfs" block may carry (§22.11).
BLOCK_KEYS: frozenset[str] = frozenset({
    "list", "strike_ticks", "distribution_days", "ap_min_equity",
    "seed_units", "cash_buffer", "max_units_per_strike", "arb_edge_bp",
    "bond_stress_spread_mult"})


# ---------------------------------------------------------------------------
# Specs
# ---------------------------------------------------------------------------

def etf_spec(symbol: str, defn: Mapping[str, Any] | None = None, *,
             seed_units: int = SEED_UNITS) -> InstrumentSpec:
    """The InstrumentSpec of one ETF (§22.1). `defn` defaults to ETFS."""
    d = dict(defn or ETFS[symbol])
    return InstrumentSpec(
        symbol, str(d.get("name", symbol)), "etf", currency="USD",
        tick_size=0.01, lot_size=1, settlement="cash_t0", margin_model="none",
        params={"basket": {str(k): int(v) for k, v in d["basket"].items()},
                "cu_shares": int(d["cu_shares"]),
                "expense_ratio": float(d["expense_ratio"]),
                "creation_fee": float(d["creation_fee"]),
                "kind": str(d.get("kind", "equity")),
                "seed_units": int(seed_units), "no_grant": True})


def validate_params(spec: InstrumentSpec) -> None:
    """Raise ValueError unless `spec` is a listable ETF."""
    p = spec.params
    basket = p.get("basket")
    if not isinstance(basket, dict) or not basket:
        raise ValueError(f"{spec.symbol}: an ETF needs a non-empty basket")
    for sym, q in basket.items():
        if not isinstance(q, int) or isinstance(q, bool) or q <= 0:
            raise ValueError(f"{spec.symbol}: basket[{sym!r}] must be a positive int")
    cu = p.get("cu_shares")
    if not isinstance(cu, int) or isinstance(cu, bool) or cu <= 0:
        raise ValueError(f"{spec.symbol}: cu_shares must be a positive int")
    er = p.get("expense_ratio", 0.0)
    if not isinstance(er, (int, float)) or not 0 <= er <= 0.05:
        raise ValueError(f"{spec.symbol}: expense_ratio must be in [0, 0.05]")
    fee = p.get("creation_fee", 0.0)
    if not isinstance(fee, (int, float)) or fee < 0:
        raise ValueError(f"{spec.symbol}: creation_fee must be >= 0")
    if p.get("kind", "equity") not in ("equity", "bond"):
        raise ValueError(f"{spec.symbol}: kind must be 'equity' or 'bond'")
    if spec.settlement != "cash_t0":
        raise ValueError(f"{spec.symbol}: an ETF settles cash_t0")


def handles(spec: InstrumentSpec | None) -> bool:
    """True for an ETF spec."""
    return spec is not None and spec.asset_class == "etf"


def validate_block(raw: Any, where: str) -> dict[str, Any]:
    """Validate the scenario's "etfs" block (structure only). Returns it
    with nothing filled in; unknown keys and unknown symbols are errors."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: etfs must be an object")
    bad = sorted(set(raw) - BLOCK_KEYS)
    if bad:
        raise ValueError(f"{where}: unknown etfs key(s) {bad} — use "
                         f"{', '.join(sorted(BLOCK_KEYS))}")
    lst = raw.get("list")
    if lst is not None:
        if not isinstance(lst, list) or not all(isinstance(x, str) for x in lst):
            raise ValueError(f"{where}: etfs.list must be a list of symbols")
        unknown = [x for x in lst if x not in ETFS]
        if unknown:
            raise ValueError(f"{where}: etfs.list: unknown ETF(s) {unknown} — "
                             f"known: {', '.join(ETFS)}")
    for key in ("strike_ticks", "distribution_days", "seed_units",
                "max_units_per_strike"):
        if key in raw:
            v = raw[key]
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise ValueError(f"{where}: etfs.{key} must be an int >= 1")
    for key in ("ap_min_equity", "cash_buffer", "arb_edge_bp",
                "bond_stress_spread_mult"):
        if key in raw:
            v = raw[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                raise ValueError(f"{where}: etfs.{key} must be a number >= 0")
    return dict(raw)


def default_list(flags: Mapping[str, bool]) -> list[str]:
    """The ETFs a week lists when its etfs block names none (§22.1)."""
    return [s for s, d in ETFS.items() if d["default"]
            and (d["requires"] is None or flags.get(d["requires"]))]


# ---------------------------------------------------------------------------
# NAV math (§22.2)
# ---------------------------------------------------------------------------

def basket_value(basket: Mapping[str, float], value_of: Callable[[str], float],
                 units: float = 1.0) -> float:
    """Σ_i q_i × units × v_i, with v_i the value of ONE unit of member i."""
    return sum(float(q) * units * float(value_of(sym)) for sym, q in basket.items())


def basket_per_share(basket: Mapping[str, float], cu_shares: int,
                     value_of: Callable[[str], float]) -> float:
    """The basket's value per ETF share (= the index for ARENA10_ETF)."""
    return basket_value(basket, value_of) / float(cu_shares)


def nav(holdings: Mapping[str, float], cash: float, shares_out: float,
        value_of: Callable[[str], float]) -> float:
    """(Σ H_i × v_i + Cash) / shares_out — the official NAV with close
    values, the iNAV with marks. 0 with no shares outstanding."""
    if shares_out <= 0:
        return 0.0
    return (basket_value(holdings, value_of) + float(cash)) / float(shares_out)


def premium_bp(mid: float | None, inav: float) -> float:
    """(mid / iNAV − 1) × 1e4; 0 without a mid or an iNAV."""
    if not mid or not inav or inav <= 0:
        return 0.0
    return (float(mid) / float(inav) - 1.0) * 1e4


def band_bp(inav: float, cu_shares: int, creation_fee: float,
            taker_fee_rate: float, h_basket_bp: float = BAND_HALF_SPREAD_BP,
            h_etf_bp: float = BAND_HALF_SPREAD_BP) -> float:
    """The no-arbitrage band (§22.2): inside it, closing a premium costs more
    than it pays. 1e4 × (2 × taker + h_basket + h_etf) + 1e4 × fee/(CU × iNAV)."""
    fee_bp = (1e4 * float(creation_fee) / (cu_shares * inav)) if inav > 0 else 0.0
    return 1e4 * 2.0 * float(taker_fee_rate) + h_basket_bp + h_etf_bp + fee_bp


def cash_component(cu_shares: int, inav: float, basket_ps: float) -> float:
    """Cash per CU: CU × (iNAV − basket value per share). Paid by the
    creator, received by the redeemer (negative while the fund's cash is)."""
    return float(cu_shares) * (float(inav) - float(basket_ps))


def ap_create_profit(*, basket_mark_ps: float, cu_shares: int, inav: float,
                     etf_bid: float, basket_half_spread: float,
                     taker_fee_rate: float, creation_fee: float) -> dict[str, float]:
    """One CU of the creation arbitrage, step by step (§22.2's table):
    buy the basket at asks `basket_half_spread` over the marks, pay the taker
    fee on it, the cash component and the creation fee, sell the CU's shares
    at `etf_bid` and pay the taker fee on that."""
    buy = cu_shares * basket_mark_ps * (1.0 + basket_half_spread)
    buy_fee = taker_fee_rate * buy
    cash_comp = cash_component(cu_shares, inav, basket_mark_ps)
    sell = cu_shares * etf_bid
    sell_fee = taker_fee_rate * sell
    profit = sell - sell_fee - buy - buy_fee - cash_comp - creation_fee
    return {"basket_cost": -buy, "basket_fee": -buy_fee, "cash_component": -cash_comp,
            "creation_fee": -float(creation_fee), "etf_sale": sell,
            "etf_fee": -sell_fee, "profit": profit}


def daily_expense(nav_ps: float, shares_out: float, expense_ratio: float) -> float:
    """One day's expense accrual: NAV × shares_out × ER / 252."""
    return float(nav_ps) * float(shares_out) * float(expense_ratio) / 252.0


def distributable(cash: float, shares_out: float, buffer_ps: float = CASH_BUFFER) -> float:
    """Per-share distribution: the cash above `buffer_ps` per share (≥ 0)."""
    if shares_out <= 0:
        return 0.0
    return max(0.0, float(cash) / float(shares_out) - float(buffer_ps))


# ---------------------------------------------------------------------------
# Tracking (§22.6)
# ---------------------------------------------------------------------------

def _returns(path: list[float]) -> list[float]:
    return [b / a - 1.0 for a, b in zip(path, path[1:]) if a > 0]


def tracking_difference(nav_path: list[float], index_path: list[float],
                        dist_ps: list[float] | None = None) -> float:
    """TD over a block: total-return NAV growth − index growth. `dist_ps`
    (aligned with nav_path, per-share distributions paid ON that day, ex)
    are reinvested at that day's NAV."""
    if len(nav_path) < 2 or len(index_path) < 2 or nav_path[0] <= 0 \
            or index_path[0] <= 0:
        return 0.0
    growth = 1.0
    dist = dist_ps or [0.0] * len(nav_path)
    for i in range(1, len(nav_path)):
        prev = nav_path[i - 1]
        if prev <= 0:
            continue
        growth *= (nav_path[i] + float(dist[i] if i < len(dist) else 0.0)) / prev
    return (growth - 1.0) - (index_path[-1] / index_path[0] - 1.0)


def tracking_error(a_path: list[float], index_path: list[float]) -> float:
    """√252 × sample stdev of the daily return differences (a: NAV or mid)."""
    ra, ri = _returns(a_path), _returns(index_path)
    diffs = [x - y for x, y in zip(ra, ri)]
    if len(diffs) < 2:
        return 0.0
    return math.sqrt(252.0) * statistics.stdev(diffs)


def expected_td(expense_ratio: float, days: float) -> float:
    """−ER × days / 252 (before the timing of dividend cash)."""
    return -float(expense_ratio) * float(days) / 252.0


def premium_stats(premia_bp: list[float], bands_bp: list[float]) -> dict[str, float]:
    """mean, max |premium| and the fraction of ticks outside the band."""
    if not premia_bp:
        return {"mean_bp": 0.0, "max_abs_bp": 0.0, "outside_frac": 0.0}
    outside = sum(1 for p, b in zip(premia_bp, bands_bp) if abs(p) > b)
    return {"mean_bp": statistics.fmean(premia_bp),
            "max_abs_bp": max(abs(p) for p in premia_bp),
            "outside_frac": outside / len(premia_bp)}


# ---------------------------------------------------------------------------
# The registry pricer
# ---------------------------------------------------------------------------

#: symbol → the fund's cash per share, written by the venue engine(s) so the
#: shared fundamental carries it (the last venue to write wins — the mark
#: blends the venue's own book, and each venue publishes its own iNAV).
CASH_PER_SHARE: dict[str, float] = {}


def make_price_fn(symbol: str, basket: Mapping[str, int], cu_shares: int,
                  value_of: Callable[[str, dict], float | None]) -> Callable:
    """The ETF's fundamental: its basket per share at this tick's member
    fundamentals plus the fund's cash per share. Registered with
    TICK_ORDER, after every member, so it never lags them."""
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        total = 0.0
        for sym, q in basket.items():
            v = value_of(sym, params)
            if v is None or v <= 0:
                return prev_price
            total += q * v
        return total / cu_shares + CASH_PER_SHARE.get(symbol, 0.0)
    return price_fn


def member_value(registry: Any, sym: str, params: dict | None = None) -> float | None:
    """The fundamental value of ONE unit of basket member `sym`: an equity's
    registry price; a bond's model clean price plus accrued, × multiplier
    (its dirty value per bond, §10.3)."""
    px = registry.prices.get(sym)
    if px is None:
        return None
    spec = registry.spec_for(sym)
    if spec is not None and spec.asset_class == "bond":
        import plugins.instruments.rates_integration as ri
        ms = (params or {}).get("market") or getattr(registry, "market_state", None)
        return (float(px) + ri.accrued(spec, ms)) * spec.multiplier
    return float(px)


def price_fn_for(spec: InstrumentSpec, registry: Any = None) -> Callable:
    """The registry pricer of an ETF spec (listing and season restore)."""
    if registry is None:
        from plugins import arena as registry
    reg = registry
    return make_price_fn(spec.symbol, spec.params["basket"],
                         int(spec.params["cu_shares"]),
                         lambda sym, params: member_value(reg, sym, params))


def unregister_all(registry: Any) -> None:
    """Remove every ETF from `registry` (tests) and forget the shared cash."""
    for sym in list(registry.securities):
        if handles(registry.spec_for(sym)):
            registry.unregister_security(sym)
    CASH_PER_SHARE.clear()
