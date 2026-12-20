"""The built-in market presets (M16 §16.3) — pure data.

Each preset is a function `(overrides: dict) -> MarketPreset`. The engine
merges the scenario's `world` block on top (exchange/world.py:merge), so a
preset function ignores `overrides` unless it wants to react to them.

| Preset | Regions | Currencies |
|---|---|---|
| us | — (the identity) | USD |
| europe | LONDON, FRANKFURT, PARIS, FX | GBP, EUR, CHF |
| asia | TOKYO, HONGKONG, SHANGHAI, FX | JPY, HKD, CNY, AUD |
| emerging | US, SAOPAULO, JOHANNESBURG, MUMBAI, FX | USD, BRL, ZAR, INR |
| world | all eleven | all of the above |
"""

from __future__ import annotations

from typing import Any

from exchange.world import (
    REGION_CATALOG,
    ConvertibilityRule,
    MarketPreset,
    RegionProfile,
)

# -- shared pieces ------------------------------------------------------------

USD_CURVE = {"3M": 0.0525, "2Y": 0.047, "5Y": 0.0445, "10Y": 0.044, "30Y": 0.046}
EUR_CURVE = {"3M": 0.0375, "2Y": 0.030, "5Y": 0.028, "10Y": 0.029, "30Y": 0.031}
GBP_CURVE = {"3M": 0.050, "2Y": 0.043, "5Y": 0.041, "10Y": 0.042, "30Y": 0.0465}
BRL_CURVE = {"3M": 0.105, "2Y": 0.110, "5Y": 0.115, "10Y": 0.120}
INR_CURVE = {"3M": 0.065, "2Y": 0.066, "5Y": 0.068, "10Y": 0.069}
ZAR_CURVE = {"3M": 0.075, "2Y": 0.080, "5Y": 0.088, "10Y": 0.095}
HKD_CURVE = {"3M": 0.040, "2Y": 0.038, "5Y": 0.037, "10Y": 0.037}
CNY_CURVE = {"3M": 0.018, "2Y": 0.016, "5Y": 0.018, "10Y": 0.020}

BUND = {"symbol": "BUND10Y", "class": "bond", "coupon": 0.025,
        "maturity_day": 2520, "rating": "GOVT", "curve": "EUR",
        "frequency": 1, "tick_size": 0.01}


def _fx(*pairs: str) -> list[dict[str, Any]]:
    return [{"symbol": p, "class": "fx"} for p in pairs]


def _eq(*syms: str) -> list[dict[str, Any]]:
    return [{"symbol": s, "class": "equity"} for s in syms]


def _fut(*syms: str) -> list[dict[str, Any]]:
    return [{"symbol": s, "class": "future"} for s in syms]


def _sessions(*regions: str):
    return {r: REGION_CATALOG[r] for r in regions if r in REGION_CATALOG}


EM_PROFILE = dict(settle_days=2, luld_band_pct=0.20, house_flow=0.3)
EM_RULES = {
    "BRL": ConvertibilityRule("BRL", window=(0.60, 0.64), capacity_usd=2_000_000.0,
                              queue=True, overdraft=False),
    "INR": ConvertibilityRule("INR", window=(0.20, 0.24), capacity_usd=1_000_000.0,
                              queue=True, overdraft=False),
}
CONNECT = {"SHANGHAI": {"via": "HONGKONG", "daily_quota_ccy": 50_000_000.0}}

EUROPE_INSTRUMENTS = (
    _fut("FTSE100_1", "SX5E1") + [dict(BUND)]
    + _eq("SAP", "SIE", "MC") + _fut("DAX_1", "CAC40_1")
    + _fx("EURUSD", "GBPUSD", "EURGBP", "USDCHF"))
ASIA_INSTRUMENTS = (
    _eq("SONY") + _fut("N225_1") + _eq("TENCENT", "HSBC_HK") + _fut("HSI_1")
    + _eq("MOUTAI") + _fx("USDJPY", "AUDUSD", "USDHKD", "USDCNH"))
EMERGING_INSTRUMENTS = (
    _eq("PETR4", "VALE3", "NPN", "MTN", "RELIANCE", "INFY")
    + _fx("USDBRL", "USDZAR", "USDINR", "NDF_USDBRL_1M", "NDF_USDINR_1M"))


# -- the presets ----------------------------------------------------------------

def us(overrides: dict[str, Any]) -> MarketPreset:
    """The identity: today's US market. Registers nothing, lists nothing."""
    return MarketPreset(name="us", label="United States (identity)", regions=(),
                        sessions={}, currencies=("USD",), instruments=(),
                        fx_anchors={}, curves={}, holidays={}, profiles={},
                        overlaps=(), convertibility={}, connect={})


def europe(overrides: dict[str, Any]) -> MarketPreset:
    regions = ("LONDON", "FRANKFURT", "PARIS", "FX")
    return MarketPreset(
        name="europe", label="Europe — London, Frankfurt (Xetra), Paris",
        regions=regions, sessions=_sessions(*regions),
        currencies=("GBP", "EUR", "CHF"),
        instruments=tuple(EUROPE_INSTRUMENTS),
        fx_anchors={"EURUSD": 1.08, "GBPUSD": 1.27, "USDCHF": 0.88},
        curves={"USD": USD_CURVE, "EUR": EUR_CURVE, "GBP": GBP_CURVE},
        holidays={"FRANKFURT": (4,)},
        profiles={r: RegionProfile(r, luld_band_pct=0.10)
                  for r in ("LONDON", "FRANKFURT", "PARIS")},
        overlaps=(), convertibility={}, connect={})


def asia(overrides: dict[str, Any]) -> MarketPreset:
    regions = ("TOKYO", "HONGKONG", "SHANGHAI", "FX")
    profiles = {r: RegionProfile(r, luld_band_pct=0.10)
                for r in ("TOKYO", "HONGKONG")}
    profiles["SHANGHAI"] = RegionProfile("SHANGHAI", luld_band_pct=0.10,
                                         house_flow=0.2)
    return MarketPreset(
        name="asia", label="Asia — Tokyo, Hong Kong, Shanghai via Connect",
        regions=regions, sessions=_sessions(*regions),
        currencies=("JPY", "HKD", "CNY", "AUD"),
        instruments=tuple(ASIA_INSTRUMENTS),
        fx_anchors={"USDJPY": 150.0, "AUDUSD": 0.66},
        curves={"USD": USD_CURVE, "HKD": HKD_CURVE, "CNY": CNY_CURVE},
        holidays={"SHANGHAI": (3, 4), "HONGKONG": (4,)},
        profiles=profiles,
        overlaps=((("TOKYO", "HONGKONG"), 1.3),),
        convertibility={}, connect=dict(CONNECT))


def emerging(overrides: dict[str, Any]) -> MarketPreset:
    regions = ("US", "SAOPAULO", "JOHANNESBURG", "MUMBAI", "FX")
    return MarketPreset(
        name="emerging",
        label="Emerging markets — São Paulo, Johannesburg, Mumbai",
        regions=regions, sessions=_sessions(*regions),
        currencies=("USD", "BRL", "ZAR", "INR"),
        instruments=tuple(EMERGING_INSTRUMENTS),
        fx_anchors={},
        curves={"USD": USD_CURVE, "BRL": BRL_CURVE, "INR": INR_CURVE,
                "ZAR": ZAR_CURVE},
        holidays={"SAOPAULO": (2,), "MUMBAI": (5,)},
        profiles={r: RegionProfile(r, **EM_PROFILE)
                  for r in ("SAOPAULO", "JOHANNESBURG", "MUMBAI")},
        overlaps=((("SAOPAULO", "US"), 1.5),),
        convertibility=dict(EM_RULES), connect={})


def world(overrides: dict[str, Any]) -> MarketPreset:
    regions = ("TOKYO", "SHANGHAI", "HONGKONG", "MUMBAI", "JOHANNESBURG",
               "FRANKFURT", "PARIS", "LONDON", "SAOPAULO", "US", "FX")
    parts = (europe(overrides), asia(overrides), emerging(overrides))
    instruments: dict[str, dict[str, Any]] = {}
    for p in parts:
        for e in p.instruments:
            instruments.setdefault(str(e["symbol"]), dict(e))
    profiles: dict[str, RegionProfile] = {}
    holidays: dict[str, tuple[int, ...]] = {}
    curves: dict[str, dict[str, float]] = {"GBP": GBP_CURVE, "EUR": EUR_CURVE}
    anchors: dict[str, float] = {}
    for p in parts:
        profiles.update(p.profiles)
        holidays.update(p.holidays)
        curves.update(p.curves)
        anchors.update(p.fx_anchors)
    return MarketPreset(
        name="world", label="The whole world — follow the sun",
        regions=regions, sessions=_sessions(*regions),
        currencies=("USD", "GBP", "EUR", "CHF", "JPY", "HKD", "CNY", "AUD",
                    "BRL", "ZAR", "INR"),
        instruments=tuple(instruments.values()),
        fx_anchors=anchors, curves=curves, holidays=holidays,
        profiles=profiles,
        overlaps=((("TOKYO", "HONGKONG"), 1.3), (("LONDON", "US"), 2.0),
                  (("SAOPAULO", "US"), 1.5), (("MUMBAI", "FRANKFURT"), 1.2)),
        convertibility=dict(EM_RULES), connect=dict(CONNECT))


BUILTINS = {"us": us, "europe": europe, "asia": asia, "emerging": emerging,
            "world": world}


def register_builtins(registry: Any = None) -> None:
    """Register the five built-ins (a name already taken by a plugin is kept)."""
    if registry is None:
        from plugins import arena as registry
    for name, fn in BUILTINS.items():
        if name not in registry.market_presets:
            registry.register_market_preset(name, fn)
