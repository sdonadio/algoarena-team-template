"""
Variance swaps on ARENA10 — pure math and the class module (M23 §23.4).

``VARSWAP_A10_21D`` (and any tenor a scenario lists, ``VARSWAP_A10_<n>D``):
class ``varswap``, settled by variation margin, margined by ``vix_scan``.
The CLOB trades the strike in VOL POINTS (tick 0.05); a position is signed
vega-notional units of $100 per vol point (multiplier 100); the buyer
receives realised variance::

    N_vega (per contract)  = 100 × qty
    N_var                  = N_vega / (2K)                K = the fill price (vol points)
    σ²_R                   = (A / n) Σ_{d=1..n} ln(S_d / S_{d−1})² × 1e4      vol² points
                             A = 252 (daily closes) or 252 × TICKS_PER_DAY (obs "tick");
                             no mean subtracted (market standard)
    payoff at expiry       = N_var × (σ²_R − K²)
    fair strike            K_fair(T) = 100 · sqrt(σ²(T))            the §23.1 replication
    mark-to-market at t    V_t = N_var × [ (t/T) σ²_R,0→t + ((T − t)/T) K_fair(T − t)² − K² ] × df(T − t)
    remaining vega         ≈ N_vega × (K_fair(T − t) / K) × (T − t)/T

The venue's mark is the "seasoned strike" ``m = sqrt((t/T) σ²_R + ((T−t)/T)
K_fair(T−t)²)`` — the strike at which the running contract is worth zero —
so the book trades around it. Exact P&L is kept per position by
exchange/vol_products.py (each fill carries its own N_var = 100 q / 2K).
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Any, Iterable, Sequence

if TYPE_CHECKING:
    from plugins.instruments.spec import InstrumentSpec

GATE = "vol_products_enabled"
MULTIPLIER = 100.0
TICK = 0.05
DEFAULT_TENOR_DAYS = 21
YEAR_DAYS = 252.0
SYMBOL_RE = re.compile(r"^VARSWAP_A10_(\d+)D$")
#: Observation modes: one return per day-clock day, or per tick (a swap
#: inside a single block).
OBS_MODES = ("daily", "tick")
ENTRY_KEYS: frozenset[str] = frozenset({"symbol", "class", "asset_class",
                                        "tenor_days", "obs"})


def symbol_for(tenor_days: int) -> str:
    return f"VARSWAP_A10_{int(tenor_days)}D"


# ════════════════════════════════════════════════════════════════════════════
# Math
# ════════════════════════════════════════════════════════════════════════════

def log_returns(closes: Sequence[float]) -> list[float]:
    return [math.log(float(b) / float(a)) for a, b in zip(closes[:-1], closes[1:])
            if a and b and a > 0 and b > 0]


def realised_variance(closes: Sequence[float], annualisation: float = YEAR_DAYS) -> float:
    """σ²_R in vol² points from consecutive marks (0 with fewer than two)."""
    rets = log_returns(closes)
    if not rets:
        return 0.0
    return float(annualisation) / len(rets) * sum(r * r for r in rets) * 1e4


def n_var(qty: float, strike: float) -> float:
    """Variance notional of `qty` contracts struck at `strike` vol points."""
    if not strike > 0:
        raise ValueError(f"strike must be > 0 (got {strike!r})")
    return MULTIPLIER * float(qty) / (2.0 * float(strike))


def payoff(nvar: float, realised: float, strike: float) -> float:
    """N_var × (σ²_R − K²)."""
    return float(nvar) * (float(realised) - float(strike) ** 2)


def expected_variance(frac_elapsed: float, realised: float, k_fair_remaining: float) -> float:
    """(t/T) σ²_R + ((T − t)/T) K_fair(T − t)² — the variance the swap is
    expected to pay on (vol² points)."""
    f = min(1.0, max(0.0, float(frac_elapsed)))
    return f * float(realised) + (1.0 - f) * float(k_fair_remaining) ** 2


def mark_strike(frac_elapsed: float, realised: float, k_fair_remaining: float) -> float:
    """The seasoned strike sqrt(E[σ²]) — the venue mark in vol points."""
    return math.sqrt(max(0.0, expected_variance(frac_elapsed, realised, k_fair_remaining)))


def value(nvar: float, strike: float, frac_elapsed: float, realised: float,
          k_fair_remaining: float, df: float = 1.0) -> float:
    """V_t = N_var × [E[σ²] − K²] × df(T − t)."""
    return (float(nvar) * (expected_variance(frac_elapsed, realised, k_fair_remaining)
                           - float(strike) ** 2) * float(df))


def ledger_value(a: float, b: float, expected: float, df: float = 1.0) -> float:
    """Value of a book of swaps with Σ N_var = a and Σ N_var K² = b."""
    return (float(a) * float(expected) - float(b)) * float(df)


def remaining_vega(nvega: float, k_fair_remaining: float, strike: float,
                   frac_elapsed: float) -> float:
    """≈ N_vega × (K_fair(T − t)/K) × (T − t)/T, $ per vol point."""
    if not strike > 0:
        return 0.0
    f = min(1.0, max(0.0, float(frac_elapsed)))
    return float(nvega) * float(k_fair_remaining) / float(strike) * (1.0 - f)


def fair_strike(surface: Any, S: float, r: float, q: float, T: float) -> float:
    """K_fair(T) = 100 sqrt(σ²(T)) from the §23.1 replication (vol points)."""
    from plugins.instruments.vix import sigma2
    if T <= 0:
        return 0.0
    return 100.0 * math.sqrt(max(0.0, sigma2(surface, S, r, q, T)))


# ════════════════════════════════════════════════════════════════════════════
# Spec + class module
# ════════════════════════════════════════════════════════════════════════════

def varswap_spec(tenor_days: int, *, expiry_day: int | None = None,
                 expiry_tick: int | None = None, obs: str = "daily",
                 settle_every_ticks: int | None = None,
                 underlying: str = "ARENA10") -> "InstrumentSpec":
    """The spec of one ARENA10 variance swap (no registration)."""
    from plugins.instruments.spec import InstrumentSpec
    params: dict[str, Any] = {"gate": GATE, "tenor_days": int(tenor_days),
                              "obs": str(obs)}
    if expiry_tick is not None:
        params["expiry_tick"] = int(expiry_tick)
    if settle_every_ticks is not None:
        params["settle_every_ticks"] = int(settle_every_ticks)
    return InstrumentSpec(
        symbol=symbol_for(tenor_days), name=f"ARENA10 {int(tenor_days)}-day variance swap",
        asset_class="varswap", multiplier=MULTIPLIER, tick_size=TICK,
        settlement="variation_margin", margin_model="vix_scan",
        underlying=underlying, expiry_day=expiry_day, params=params)


def validate_params(spec: "InstrumentSpec") -> None:
    """Raise ValueError if a variance-swap spec is inconsistent."""
    if not spec.is_margin_settled:
        raise ValueError(f"{spec.symbol}: a variance swap settles by variation_margin")
    if not spec.underlying:
        raise ValueError(f"{spec.symbol}: a variance swap needs an underlying")
    p = spec.params
    if int(p.get("tenor_days", 0)) < 1:
        raise ValueError(f"{spec.symbol}: tenor_days must be >= 1")
    if p.get("obs", "daily") not in OBS_MODES:
        raise ValueError(f"{spec.symbol}: obs must be one of {OBS_MODES}")


def is_varswap(spec: Any) -> bool:
    return getattr(spec, "asset_class", None) == "varswap"


def is_varswap_entry(entry: Any) -> bool:
    return isinstance(entry, dict) and (entry.get("class") or entry.get("asset_class")) == "varswap"


def validate_entry(entry: dict[str, Any], where: str = "instruments") -> None:
    """A scenario {"symbol": "VARSWAP_A10_21D", "class": "varswap", …} entry."""
    unknown = sorted(set(entry) - ENTRY_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown variance-swap key(s) {unknown} — "
                         f"allowed: {', '.join(sorted(ENTRY_KEYS))}")
    m = SYMBOL_RE.match(str(entry.get("symbol", "")))
    if not m:
        raise ValueError(f"{where}: a variance swap symbol is VARSWAP_A10_<n>D")
    tenor = entry.get("tenor_days", int(m.group(1)))
    if isinstance(tenor, bool) or not isinstance(tenor, int) or tenor < 1:
        raise ValueError(f"{where}: tenor_days must be an integer >= 1")
    if int(tenor) != int(m.group(1)):
        raise ValueError(f"{where}: tenor_days ({tenor}) disagrees with the symbol")
    if entry.get("obs", "daily") not in OBS_MODES:
        raise ValueError(f"{where}: obs must be one of {OBS_MODES}")


def scenario_entries(scenario: Any) -> list[dict[str, Any]]:
    return [dict(e) for e in (getattr(scenario, "instruments", None) or [])
            if is_varswap_entry(e)]


def symbols(entries: Iterable[dict[str, Any]]) -> list[str]:
    return [str(e["symbol"]) for e in entries]
