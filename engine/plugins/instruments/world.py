"""World-market listings for the M16 presets (§16.4).

docs/MULTI_ASSET_IMPLEMENTATION.md §16.4. Same machinery as
plugins/instruments/regional.py (M14): this module only DECLARES tables. At
world-week configure time exchange/world.py calls `install()`, which merges
them into regional's dicts (`regional.extend`), the FX pair tables
(fx_math.PAIRS, fx.SPOT_TABLE) and the flat fallback rates — never at
import, so M14's and M11's tables are unchanged with the flag off. `uninstall()`
puts everything back when the world week ends.

| Symbol | Region | Ccy | Class | Feed | Anchor | Tick | Lot / mult |
|---|---|---|---|---|---|---|---|
| SAP | FRANKFURT | EUR | equity | SAP.DE | 230 | 0.05 | 1 |
| SIE | FRANKFURT | EUR | equity | SIE.DE | 200 | 0.02 | 1 |
| DAX_1 | FRANKFURT | EUR | future | ^GDAXI → DAX_SPOT | 23,000 | 1.0 | ×25 |
| MC | PARIS | EUR | equity | MC.PA | 600 | 0.10 | 1 |
| CAC40_1 | PARIS | EUR | future | ^FCHI → CAC40_SPOT | 7,800 | 0.5 | ×10 |
| TENCENT | HONGKONG | HKD | equity | 0700.HK | 480 | 0.20 | 100 |
| HSBC_HK | HONGKONG | HKD | equity | 0005.HK | 95 | 0.05 | 400 |
| HSI_1 | HONGKONG | HKD | future | ^HSI → HSI_SPOT | 24,000 | 1.0 | ×50 |
| MOUTAI | SHANGHAI | CNY | equity (Connect) | 600519.SS | 1,500 | 0.01 | 100 |
| RELIANCE | MUMBAI | INR | equity | RELIANCE.NS | 1,400 | 0.05 | 1 |
| INFY | MUMBAI | INR | equity | INFY.NS | 1,600 | 0.05 | 1 |
| PETR4 | SAOPAULO | BRL | equity | PETR4.SA | 37 | 0.01 | 100 |
| VALE3 | SAOPAULO | BRL | equity | VALE3.SA | 58 | 0.01 | 100 |
| NPN | JOHANNESBURG | ZAR | equity | NPN.JO (ZAc ÷ 100) | 4,800 | 1.00 | 1 |
| MTN | JOHANNESBURG | ZAR | equity | MTN.JO (ZAc ÷ 100) | 130 | 0.01 | 100 |

FX additions (M11 mechanics): USDHKD (peg band 7.75–7.85), USDCNH, USDINR,
USDBRL, USDZAR. CNY balances are valued at the CNH rate (one-rate
simplification). Non-deliverable forwards NDF_USDBRL_1M / NDF_USDINR_1M
(pair_kind "ndf", USD-settled): see plugins/instruments/fx.py:ndf_spec.

The anchors are approximate (2026-10) placeholders until the first
scripts/sync_base_prices.py run writes data/base_prices.json.
"""

from __future__ import annotations

from typing import Any

# symbol → regional.EQUITIES-shaped terms (+ "world": True and, for an EM
# region, "settle_days" filled in by exchange/world.py from the profile).
EQUITIES: dict[str, dict[str, Any]] = {
    "SAP": {"name": "SAP (Xetra)", "region": "FRANKFURT", "currency": "EUR",
            "tick_size": 0.05, "lot_size": 1, "base": 230.0, "sigma": 0.25,
            "color": "#60a5fa"},
    "SIE": {"name": "Siemens (Xetra)", "region": "FRANKFURT", "currency": "EUR",
            "tick_size": 0.02, "lot_size": 1, "base": 200.0, "sigma": 0.25,
            "color": "#38bdf8"},
    "MC": {"name": "LVMH (Euronext Paris)", "region": "PARIS", "currency": "EUR",
           "tick_size": 0.10, "lot_size": 1, "base": 600.0, "sigma": 0.28,
           "color": "#c084fc"},
    "TENCENT": {"name": "Tencent (HKEX)", "region": "HONGKONG", "currency": "HKD",
                "tick_size": 0.20, "lot_size": 100, "base": 480.0, "sigma": 0.32,
                "color": "#f472b6"},
    "HSBC_HK": {"name": "HSBC (HKEX)", "region": "HONGKONG", "currency": "HKD",
                "tick_size": 0.05, "lot_size": 400, "base": 95.0, "sigma": 0.20,
                "color": "#fb7185"},
    "MOUTAI": {"name": "Kweichow Moutai (SSE, via Connect)", "region": "SHANGHAI",
               "currency": "CNY", "tick_size": 0.01, "lot_size": 100,
               "base": 1_500.0, "sigma": 0.25, "color": "#ef4444",
               "connect": "HONGKONG", "limit_mode": "daily"},
    "RELIANCE": {"name": "Reliance Industries (NSE)", "region": "MUMBAI",
                 "currency": "INR", "tick_size": 0.05, "lot_size": 1,
                 "base": 1_400.0, "sigma": 0.25, "color": "#f59e0b"},
    "INFY": {"name": "Infosys (NSE)", "region": "MUMBAI", "currency": "INR",
             "tick_size": 0.05, "lot_size": 1, "base": 1_600.0, "sigma": 0.25,
             "color": "#fbbf24"},
    "PETR4": {"name": "Petrobras PN (B3)", "region": "SAOPAULO", "currency": "BRL",
              "tick_size": 0.01, "lot_size": 100, "base": 37.0, "sigma": 0.35,
              "color": "#22c55e"},
    "VALE3": {"name": "Vale ON (B3)", "region": "SAOPAULO", "currency": "BRL",
              "tick_size": 0.01, "lot_size": 100, "base": 58.0, "sigma": 0.30,
              "color": "#4ade80"},
    "NPN": {"name": "Naspers (JSE)", "region": "JOHANNESBURG", "currency": "ZAR",
            "tick_size": 1.00, "lot_size": 1, "base": 4_800.0, "sigma": 0.30,
            "color": "#a3e635"},
    "MTN": {"name": "MTN Group (JSE)", "region": "JOHANNESBURG", "currency": "ZAR",
            "tick_size": 0.01, "lot_size": 100, "base": 130.0, "sigma": 0.35,
            "color": "#84cc16"},
}
INDEX_FUTURES: dict[str, dict[str, Any]] = {
    "DAX_1": {"name": "DAX future", "region": "FRANKFURT", "currency": "EUR",
              "underlying": "DAX_SPOT", "multiplier": 25.0, "tick_size": 1.0,
              "margin_pct": 0.08, "expiry_day": 63, "color": "#3b82f6"},
    "CAC40_1": {"name": "CAC 40 future", "region": "PARIS", "currency": "EUR",
                "underlying": "CAC40_SPOT", "multiplier": 10.0, "tick_size": 0.5,
                "margin_pct": 0.08, "expiry_day": 63, "color": "#a855f7"},
    "HSI_1": {"name": "Hang Seng future", "region": "HONGKONG", "currency": "HKD",
              "underlying": "HSI_SPOT", "multiplier": 50.0, "tick_size": 1.0,
              "margin_pct": 0.10, "expiry_day": 63, "color": "#ec4899"},
}
SPOTS: dict[str, dict[str, Any]] = {
    "DAX_SPOT": {"name": "DAX index", "base": 23_000.0, "sigma": 0.18,
                 "region": "FRANKFURT", "color": "#3b82f6"},
    "CAC40_SPOT": {"name": "CAC 40 index", "base": 7_800.0, "sigma": 0.17,
                   "region": "PARIS", "color": "#a855f7"},
    "HSI_SPOT": {"name": "Hang Seng index", "base": 24_000.0, "sigma": 0.22,
                 "region": "HONGKONG", "color": "#ec4899"},
}
FEED_TICKERS: dict[str, str] = {
    "SAP": "SAP.DE", "SIE": "SIE.DE", "MC": "MC.PA", "TENCENT": "0700.HK",
    "HSBC_HK": "0005.HK", "MOUTAI": "600519.SS", "RELIANCE": "RELIANCE.NS",
    "INFY": "INFY.NS", "PETR4": "PETR4.SA", "VALE3": "VALE3.SA",
    "NPN": "NPN.JO", "MTN": "MTN.JO",
    "DAX_SPOT": "^GDAXI", "CAC40_SPOT": "^FCHI", "HSI_SPOT": "^HSI",
}
# Johannesburg quotes in cents (ZAc): the feed is divided by 100.
ZAC_FEEDS: frozenset[str] = frozenset({"NPN", "MTN"})

# FX spot pairs (quote ccy per 1 base): pair → (base, quote, pip) and the
# fx.SPOT_TABLE row (name, ticker, anchor, vol, colour), plus params.
FX_PAIRS: dict[str, tuple[str, str, float]] = {
    "USDHKD": ("USD", "HKD", 0.0001),
    "USDCNH": ("USD", "CNH", 0.0001),
    "USDINR": ("USD", "INR", 0.01),
    "USDBRL": ("USD", "BRL", 0.0001),
    "USDZAR": ("USD", "ZAR", 0.0001),
}
FX_SPOT_TABLE: dict[str, tuple[str, str, float, float, str]] = {
    "USDHKD": ("US dollar / Hong Kong dollar", "HKD=X", 7.80, 0.01, "#f9a8d4"),
    "USDCNH": ("US dollar / offshore yuan", "CNH=X", 7.20, 0.04, "#fca5a5"),
    "USDINR": ("US dollar / Indian rupee", "INR=X", 84.00, 0.05, "#fcd34d"),
    "USDBRL": ("US dollar / Brazilian real", "BRL=X", 5.50, 0.15, "#86efac"),
    "USDZAR": ("US dollar / South African rand", "ZAR=X", 18.00, 0.15, "#bef264"),
}
# HKMA convertibility undertaking: the pair's fundamental is clamped.
FX_PARAMS: dict[str, dict[str, Any]] = {"USDHKD": {"peg_band": [7.75, 7.85]}}
# NDFs (§16.4): symbol → (pair, tenor days).
NDFS: dict[str, tuple[str, int]] = {"NDF_USDBRL_1M": ("USDBRL", 21),
                                    "NDF_USDINR_1M": ("USDINR", 21)}
# Flat fallback short rates for the new currencies (FX_FLAT_RATES shape) —
# the 3M point of each preset curve. CNH shares CNY's.
FLAT_RATES: dict[str, float] = {"BRL": 0.105, "INR": 0.065, "ZAR": 0.075,
                                "HKD": 0.040, "CNY": 0.018, "CNH": 0.018}

SYMBOLS: tuple[str, ...] = tuple(EQUITIES) + tuple(INDEX_FUTURES)
ALL_SYMBOLS: tuple[str, ...] = SYMBOLS + tuple(FX_PAIRS) + tuple(NDFS)

ENTRY_KEYS: frozenset[str] = frozenset({
    "symbol", "class", "asset_class", "name", "region", "currency", "tick_size",
    "lot_size", "multiplier", "margin_model", "margin_pct", "expiry_day",
    "expiry_tick", "base_price", "pair_kind", "pair", "underlying"})

_saved: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Scenario entries
# ---------------------------------------------------------------------------

def is_entry(entry: Any) -> bool:
    """True for an `instruments` entry naming one of this module's symbols."""
    return isinstance(entry, dict) and entry.get("symbol") in ALL_SYMBOLS


def class_of(symbol: str) -> str:
    if symbol in INDEX_FUTURES:
        return "future"
    if symbol in FX_PAIRS or symbol in NDFS:
        return "fx"
    return "equity"


def region_of(symbol: str) -> str:
    if symbol in EQUITIES:
        return EQUITIES[symbol]["region"]
    if symbol in INDEX_FUTURES:
        return INDEX_FUTURES[symbol]["region"]
    return "FX"


def normalise(entry: dict[str, Any]) -> dict[str, Any]:
    """{"symbol": "VALE3"} → a full entry ({symbol, class[, pair_kind, pair]})."""
    e = dict(entry)
    sym = str(e["symbol"])
    e.setdefault("class", class_of(sym))
    if sym in NDFS:
        e.setdefault("pair_kind", "ndf")
        e.setdefault("pair", NDFS[sym][0])
    return e


def validate_entry(entry: dict[str, Any], where: str = "instruments") -> None:
    """Raise ValueError (naming the key) for a malformed world entry."""
    sym = entry.get("symbol")
    if sym not in ALL_SYMBOLS:
        raise ValueError(f"{where}: {sym!r} is not a world-market symbol")
    unknown = sorted(set(entry) - ENTRY_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown key(s) {unknown} for {sym}")
    cls = entry.get("class") or entry.get("asset_class") or class_of(sym)
    if cls != class_of(sym):
        raise ValueError(f"{where}: {sym} is class {class_of(sym)!r}, not {cls!r}")
    terms = EQUITIES.get(sym) or INDEX_FUTURES.get(sym)
    if terms and "currency" in entry and entry["currency"] != terms["currency"]:
        raise ValueError(f"{where}: {sym} is a {terms['currency']} instrument, "
                         f"not {entry['currency']}")
    if terms and "region" in entry and str(entry["region"]).upper() != terms["region"]:
        raise ValueError(f"{where}: {sym} trades in {terms['region']}")
    for key in ("tick_size", "multiplier", "margin_pct"):
        if key in entry and not float(entry[key]) > 0:
            raise ValueError(f"{where}: {sym} {key} must be > 0")


# ---------------------------------------------------------------------------
# Install / uninstall (world-week configure time only)
# ---------------------------------------------------------------------------

def install(settle_days: dict[str, int] | None = None,
            fx_anchors: dict[str, float] | None = None) -> None:
    """Merge the world tables into regional / fx / fx_math / config.

    `settle_days`: region → T+N for its equities (from the region profiles).
    Idempotent: a second call re-applies the settle days only."""
    global _saved
    import exchange.config as config
    import exchange.fx_engine as fx_engine
    import plugins.instruments.fx as fx
    import plugins.instruments.fx_math as fx_math
    import plugins.instruments.regional as regional
    if _saved is None:
        _saved = {"PAIRS": dict(fx_math.PAIRS), "SPOT_TABLE": dict(fx.SPOT_TABLE),
                  "FLAT": dict(config.FX_FLAT_RATES),
                  "ANCHOR_PAIRS": fx_engine.ANCHOR_PAIRS}
    days = {str(k).upper(): int(v) for k, v in (settle_days or {}).items()}
    eqs = {}
    for sym, t in EQUITIES.items():
        row = dict(t, world=True)
        n = days.get(t["region"], 0)
        if n > 0:
            row["settle_days"] = n
        eqs[sym] = row
    regional.extend(equities=eqs, index_futures=INDEX_FUTURES, spots=SPOTS,
                    feeds=FEED_TICKERS)
    fx_math.PAIRS.update(FX_PAIRS)
    fx.SPOT_TABLE.update(FX_SPOT_TABLE)
    fx.SPOT_PARAMS.update({k: dict(v) for k, v in FX_PARAMS.items()})
    for ccy, r in FLAT_RATES.items():
        config.FX_FLAT_RATES.setdefault(ccy, r)
    fx_engine.ANCHOR_PAIRS = tuple(
        p for p, (b, q, _) in fx_math.PAIRS.items() if fx_math.BASE in (b, q))


def uninstall() -> None:
    """Restore M14's / M11's tables (a world week ended; tests)."""
    global _saved
    import plugins.instruments.regional as regional
    regional.restore_tables()
    if _saved is None:
        return
    import exchange.config as config
    import exchange.fx_engine as fx_engine
    import plugins.instruments.fx as fx
    import plugins.instruments.fx_math as fx_math
    fx_math.PAIRS.clear()
    fx_math.PAIRS.update(_saved["PAIRS"])
    fx.SPOT_TABLE.clear()
    fx.SPOT_TABLE.update(_saved["SPOT_TABLE"])
    fx.SPOT_PARAMS.clear()
    config.FX_FLAT_RATES.clear()
    config.FX_FLAT_RATES.update(_saved["FLAT"])
    fx_engine.ANCHOR_PAIRS = _saved["ANCHOR_PAIRS"]
    _saved = None


def installed() -> bool:
    return _saved is not None


def entries_for(symbols: list[str]) -> list[dict[str, Any]]:
    """Scenario entries for a list of world symbols (normalised)."""
    return [normalise({"symbol": s}) for s in symbols]


__all__ = ["EQUITIES", "INDEX_FUTURES", "SPOTS", "FX_PAIRS", "NDFS", "SYMBOLS",
           "ALL_SYMBOLS", "install", "uninstall", "validate_entry", "normalise"]
