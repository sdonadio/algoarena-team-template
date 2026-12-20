"""
plugins/firms/deposit_insurance.py — pricing the deposit backstop (M27 §27.7).

`firms.deposit_insurance.mode`:

    "flat"    (default) today's implicit free backstop: charge 0
    "bucket"  3 / 10 / 30 bp a year for an active / warning / breach bank
    "merton"  the fair premium of the put the insurer writes on the bank:

        P  = D e^{−rT} N(−d2) − A N(−d1)
        d1 = (ln(A/D) + (r + σ_A²/2) T) / (σ_A √T),   d2 = d1 − σ_A √T
        A = total assets (venue marks), D = insured deposits, T = 1 year,
        σ_A = annualised vol of the bank's asset-value returns over its last
              30 snapshots, floor 0.04;  r = the curve's 1-year zero
        fair rate = P / D;  charged = clamp(fair, 2 bp, 300 bp)
        premium per period = rate × D × period_days / 252  → house:deposit_insurance

Optional `insured_frac` (0.8): the §19.2 depositor withdrawals from a bank in
warning or breach are scaled by 1 − insured_frac — insured depositors do not
run, which is why deposit insurance exists and why it must be priced.
"""

from __future__ import annotations

import math
import statistics
from typing import Any, Sequence

MODES = ("flat", "bucket", "merton")
DEFAULTS: dict[str, Any] = {"mode": "flat", "bucket_bp": [3.0, 10.0, 30.0],
                            "floor_bp": 2.0, "cap_bp": 300.0, "sigma_floor": 0.04,
                            "window": 30, "insured_frac": None, "T": 1.0}
SNAPSHOTS_PER_YEAR_DEFAULT = 252.0


def _n(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def merton_put(assets: float, deposits: float, sigma: float, r: float,
               T: float = 1.0) -> float:
    """P = D e^{−rT} N(−d2) − A N(−d1) (0 without deposits)."""
    if deposits <= 0:
        return 0.0
    if assets <= 0:
        return deposits * math.exp(-r * T)
    s = max(1e-12, sigma) * math.sqrt(T)
    d1 = (math.log(assets / deposits) + (r + 0.5 * sigma * sigma) * T) / s
    d2 = d1 - s
    return max(0.0, deposits * math.exp(-r * T) * _n(-d2) - assets * _n(-d1))


def fair_rate(assets: float, deposits: float, sigma: float, r: float,
              T: float = 1.0) -> float:
    """P / D, a fraction of insured deposits per year."""
    return merton_put(assets, deposits, sigma, r, T) / deposits if deposits > 0 else 0.0


def charged_rate(fair: float, floor_bp: float = 2.0, cap_bp: float = 300.0) -> float:
    """clamp(fair, floor, cap) as a fraction."""
    return min(cap_bp / 1e4, max(floor_bp / 1e4, fair))


def bucket_rate(state: str, buckets: Sequence[float] = (3.0, 10.0, 30.0)) -> float:
    """active / warning / breach (and resolution) → bp a year, as a fraction."""
    i = {"active": 0, "warning": 1}.get(str(state or "active"), 2)
    return float(buckets[i]) / 1e4


def premium(rate: float, deposits: float, period_days: float) -> float:
    """rate × D × period_days / 252."""
    return max(0.0, rate) * max(0.0, deposits) * float(period_days) / 252.0


def asset_vol(assets_path: Sequence[float], window: int = 30,
              per_year: float = SNAPSHOTS_PER_YEAR_DEFAULT, floor: float = 0.04) -> float:
    """Annualised stdev of simple returns of the last `window` asset values."""
    tail = [float(x) for x in assets_path if x and x > 0][-(int(window) + 1):]
    r = [b / a - 1.0 for a, b in zip(tail, tail[1:])]
    if len(r) < 2:
        return floor
    return max(floor, statistics.pstdev(r) * math.sqrt(per_year))


def damp(delta: float, insured_frac: float | None, state: str) -> float:
    """A depositor withdrawal (delta < 0) from a bank in warning or breach,
    scaled by 1 − insured_frac (deposits and other banks untouched)."""
    if insured_frac is None or delta >= 0 or state not in ("warning", "breach"):
        return delta
    return delta * (1.0 - float(insured_frac))


def validate(raw: Any, where: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be an object")
    unknown = set(raw) - set(DEFAULTS)
    if unknown:
        raise ValueError(f"{where} has unknown key(s) {sorted(unknown)}")
    out = {**DEFAULTS, **raw}
    if out["mode"] not in MODES:
        raise ValueError(f"{where}.mode must be one of {list(MODES)}")
    b = out["bucket_bp"]
    if not isinstance(b, list) or len(b) != 3 or any(
            isinstance(x, bool) or not isinstance(x, (int, float)) or x < 0 for x in b):
        raise ValueError(f"{where}.bucket_bp must be three numbers >= 0")
    for k in ("floor_bp", "cap_bp", "sigma_floor", "T"):
        v = out[k]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            raise ValueError(f"{where}.{k} must be a number >= 0")
    if out["cap_bp"] < out["floor_bp"] or out["T"] <= 0:
        raise ValueError(f"{where}: cap_bp >= floor_bp and T > 0")
    w = out["window"]
    if isinstance(w, bool) or not isinstance(w, int) or w < 2:
        raise ValueError(f"{where}.window must be an integer >= 2")
    f = out["insured_frac"]
    if f is not None and (isinstance(f, bool) or not isinstance(f, (int, float))
                          or not 0 <= f <= 1):
        raise ValueError(f"{where}.insured_frac must be in [0, 1]")
    return json_copy(out)


def json_copy(d: dict) -> dict:
    import json
    return json.loads(json.dumps(d))
