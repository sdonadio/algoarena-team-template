"""
broker/feeds.py — which yfinance ticker feeds which arena symbol.

docs/MULTI_ASSET_IMPLEMENTATION.md §9.3. Until M9 the broker assumed "arena
symbol == yfinance ticker", which is true for every equity and crypto pair
but not for a commodity: the arena prices `CL_SPOT` (an unlisted series) off
the continuous contract `CL=F`, and the listed months `CL1`/`CL2` are not on
Yahoo at all — they are derived from the spot by carry.

FEEDS maps every symbol the broker may POLL to (yf_ticker, transform); the
polling thread stores `transform(last_price)` in `state.yahoo_prices[sym]`.
FUTURE_UNDERLYING maps every listed commodity month to the series it is
derived from. SYNTHETIC names the arena symbols that are deliberately not on
any feed (model- or index-priced). tests/test_feeds.py checks that every
registered symbol is in exactly one of these.

Self-contained on purpose: the broker is a separate process and does not
import the exchange's plugins. tests/test_feeds.py cross-checks the
commodity table against plugins/instruments/commodities.py.
"""

from __future__ import annotations

from typing import Callable, NamedTuple


def identity(price: float) -> float:
    """The default transform: the feed's last price as-is."""
    return price


class Feed(NamedTuple):
    """One external reference: the yfinance ticker and a price transform."""

    yf_ticker: str
    transform: Callable[[float], float] = identity


EQUITIES: tuple[str, ...] = ("AAPL", "MSFT", "NVDA", "TSLA", "AMZN",
                             "GOOGL", "META", "NFLX", "AMD", "INTC")
CRYPTO: tuple[str, ...] = ("BTC-USD", "ETH-USD")

# Commodity root → yfinance continuous front contract (M9 §9.1).
COMMODITY_FEEDS: dict[str, str] = {"CL": "CL=F", "GC": "GC=F", "NG": "NG=F"}
# Commodity root → (multiplier, tick size): the fallback contract terms for a
# broker that has no SecurityDef (a protocol-1 connection never gets one).
COMMODITY_TERMS: dict[str, tuple[float, float]] = {
    "CL": (1_000.0, 0.01), "GC": (100.0, 0.10), "NG": (10_000.0, 0.001)}

FEEDS: dict[str, Feed] = {sym: Feed(sym) for sym in EQUITIES + CRYPTO}
FEEDS.update({f"{root}_SPOT": Feed(ticker)
              for root, ticker in COMMODITY_FEEDS.items()})

# M12 §12.1: the CBOE VIX anchors ARENA10's implied-vol surface. A venue
# that prices a "VIX" series (registry symbol, level in vol points) uses it
# as the index ATM (exchange/vol_state.py:VIX_SERIES); nothing lists it.
FEEDS["VIX"] = Feed("^VIX")
VOL_ANCHORS: dict[str, str] = {"ARENA10": "VIX"}

# Listed commodity month → the spot series it is priced from.
FUTURE_UNDERLYING: dict[str, str] = {
    f"{root}{month}": f"{root}_SPOT"
    for root in COMMODITY_FEEDS for month in (1, 2)}

# Rates (M10). Bonds and the treasury future are priced off the venue's
# curve model, so they have no feed of their own (synthetic); the curve's
# real-world ANCHORS are the CBOE yield indices, in percent. The broker
# polls them as curve_anchor() inputs and scripts/sync_base_prices.py writes
# them to data/base_prices.json, where the exchange bootstraps its default
# USD curve from them (exchange/market_state.py:feed_anchor).
CURVE_FEEDS: dict[str, Feed] = {
    "USD_3M": Feed("^IRX"),     # 13-week bill (discount yield)
    "USD_5Y": Feed("^FVX"),
    "USD_10Y": Feed("^TNX"),
    "USD_30Y": Feed("^TYX"),
}
#: Curve-feed key → curve pillar.
CURVE_PILLARS: dict[str, str] = {"USD_3M": "3M", "USD_5Y": "5Y",
                                 "USD_10Y": "10Y", "USD_30Y": "30Y"}
BONDS: tuple[str, ...] = ("UST2Y", "UST5Y", "UST10Y", "UST30Y",
                          "CORP_A_AAA", "CORP_B_A", "CORP_C_BBB", "CORP_D_BB")
RATES_FUTURES: tuple[str, ...] = ("ZN",)
#: Fallback contract terms for a broker without SecurityDef (protocol 1):
#: per-100 quotes × 10 ($1,000 face), 1/32 (bonds) and 1/64 (ZN) ticks.
RATES_TERMS: dict[str, tuple[float, float]] = {
    **{b: (10.0, 0.03125) for b in BONDS}, "ZN": (10.0, 0.015625)}

# FX (M11 §11.2): the five USD-legged spot pairs, quoted the market way
# (quote ccy per 1 base ccy). Yahoo's JPY=X / CHF=X ARE USD/JPY and USD/CHF
# (about 150 yen / 0.88 franc per dollar), so no transform is needed;
# inverting them would quote USDJPY at 0.0067. tests/test_feeds.py
# cross-checks the table against plugins/instruments/fx.py.
FX_FEEDS: dict[str, str] = {"EURUSD": "EURUSD=X", "GBPUSD": "GBPUSD=X",
                            "AUDUSD": "AUDUSD=X", "USDJPY": "JPY=X",
                            "USDCHF": "CHF=X"}
# Pair → pip (its tick), for a broker that has no SecurityDef.
FX_PIPS: dict[str, float] = {"EURUSD": 0.0001, "GBPUSD": 0.0001,
                             "AUDUSD": 0.0001, "USDJPY": 0.01,
                             "USDCHF": 0.0001, "EURJPY": 0.01,
                             "EURGBP": 0.0001}
FX_LOT: float = 1_000.0
FEEDS.update({pair: Feed(ticker) for pair, ticker in FX_FEEDS.items()})
# The EUR index series SX5E1 is priced from (plugins/instruments/fx_integration.py).
FEEDS["SX5E_SPOT"] = Feed("^STOXX50E")

# World market (M14 §14.2, plugins/instruments/regional.py): SONY's Tokyo
# line (yen), its NYSE ADR (dollars, one share per ADR) and the index
# series the regional futures are priced from. The futures themselves are
# derived by carry (synthetic).
REGIONAL_FEEDS: dict[str, str] = {"SONY": "6758.T", "SONY_US": "SONY",
                                  "N225_SPOT": "^N225", "FTSE100_SPOT": "^FTSE"}
FEEDS.update({sym: Feed(ticker) for sym, ticker in REGIONAL_FEEDS.items()})

# World presets (M16 §16.4, plugins/instruments/world.py): the regional names
# in local currency, the index series the world futures are priced from and
# the EM FX pairs. Johannesburg quotes in cents (ZAc): divided by 100.
def _zac(price: float) -> float:
    """ZAc (South African cents) → ZAR."""
    return price / 100.0


WORLD_FEEDS: dict[str, str] = {
    "SAP": "SAP.DE", "SIE": "SIE.DE", "MC": "MC.PA", "TENCENT": "0700.HK",
    "HSBC_HK": "0005.HK", "MOUTAI": "600519.SS", "RELIANCE": "RELIANCE.NS",
    "INFY": "INFY.NS", "PETR4": "PETR4.SA", "VALE3": "VALE3.SA",
    "NPN": "NPN.JO", "MTN": "MTN.JO",
    "DAX_SPOT": "^GDAXI", "CAC40_SPOT": "^FCHI", "HSI_SPOT": "^HSI",
    "USDHKD": "HKD=X", "USDCNH": "CNH=X", "USDINR": "INR=X",
    "USDBRL": "BRL=X", "USDZAR": "ZAR=X",
}
WORLD_ZAC: frozenset[str] = frozenset({"NPN", "MTN"})
FEEDS.update({sym: Feed(t, _zac if sym in WORLD_ZAC else identity)
              for sym, t in WORLD_FEEDS.items()})
#: World pair → pip, for a broker that has no SecurityDef.
WORLD_FX_PIPS: dict[str, float] = {"USDHKD": 0.0001, "USDCNH": 0.0001,
                                   "USDINR": 0.01, "USDBRL": 0.0001,
                                   "USDZAR": 0.0001}

# On no feed by design: derived from other symbols, or a synthetic wave.
# M11: crosses derive from two legs, the forward by CIP, SX5E1 by carry from
# SX5E_SPOT, BUND10Y off the EUR curve.
SYNTHETIC: frozenset[str] = frozenset(
    {"ARENA10", "SYNTH"} | set(FUTURE_UNDERLYING) | set(RATES_TERMS)
    | {"EURJPY", "EURGBP", "FXFWD_EURUSD_3M", "SX5E1", "BUND10Y"}
    | {"N225_1", "FTSE100_1"}                               # M14
    | {"DAX_1", "CAC40_1", "HSI_1", "NDF_USDBRL_1M", "NDF_USDINR_1M"}  # M16
    | {"ARENA10_ETF", "UST_ETF", "CORP_ETF", "SEMI_ETF"}   # M22: NAV from the basket
    | {"REPO_GC_ON", "REPO_GC_1W", "REPO_SPEC_UST10Y_ON",   # M24: model rates,
       "TBILL_1M", "TBILL_3M", "CP_CORP_D_1M", "TIPS10Y"}   # bills, CP, linkers
    | {"CB_NVDA_2Y", "CB_TSLA_3Y", "CB_AMD_2Y", "CORP_B_PFD"})  # M25: model-marked


def is_fx_pair(symbol: str) -> bool:
    """True for an M11 FX spot pair or cross (EURUSD, EURJPY, ...)."""
    return symbol in FX_PIPS


def feed_for(symbol: str) -> Feed | None:
    """The feed polled for `symbol`, or None (derived / synthetic / unknown).
    Curve anchors (USD_3M …) poll their yield index."""
    return FEEDS.get(symbol) or CURVE_FEEDS.get(symbol)


def poll_symbol(symbol: str) -> str | None:
    """The arena symbol whose feed backs `symbol`: itself, or a future's spot."""
    if symbol in FEEDS:
        return symbol
    return FUTURE_UNDERLYING.get(symbol)


def is_commodity_future(symbol: str) -> bool:
    """True for a listed M9 commodity month (CL1, NG2, ...)."""
    return symbol in FUTURE_UNDERLYING


def contract_terms(symbol: str) -> tuple[float, float] | None:
    """(multiplier, tick size) of a commodity month or a rates instrument
    from the fallback tables."""
    if symbol in RATES_TERMS:
        return RATES_TERMS[symbol]
    if not is_commodity_future(symbol):
        return None
    return COMMODITY_TERMS.get(symbol[:-1])


def is_rates(symbol: str) -> bool:
    """True for a listed M10 bond or treasury future."""
    return symbol in RATES_TERMS
