"""
``ARENA_VIX`` and the VX futures — pure math (multi-asset plan M23 §23.1–§23.3).

The listed ARENA10 chain has five strikes per expiry, far too sparse for the
Cboe methodology (its truncation error would dominate), so the index applies
the VIX formula to the **surface** on a dense synthetic strike grid — the
same formula, on the complete chain the listed options are marked from::

    σ²(T) = (2/T) Σ_i (ΔK_i / K_i²) e^{rT} Q(K_i)  −  (1/T) (F/K_0 − 1)²
        F    = S e^{(r − q)T}
        K_i  = F · e^{x_i},  x_i = −1 + 0.01·i,  i = 0..200
        K_0  = the largest grid strike ≤ F            (= F: the correction is 0)
        ΔK_i = (K_{i+1} − K_{i−1}) / 2, one-sided at the ends
        Q    = BSM out-of-the-money price at σ = surface.sigma(K_i, F, T):
               puts below K_0, calls above, their mean at K_0

30-day constant maturity on the day clock (year = 252 days)::

    VIX = 100 · sqrt{ [T_1 σ²(T_1) (N_2 − 30)/(N_2 − N_1)
                       + T_2 σ²(T_2) (30 − N_1)/(N_2 − N_1)] × 252/30 }

with N_1 < 30 ≤ N_2 the listed ARENA10 expiries (in days) bracketing 30
with N_1 ≥ 7, else the synthetic pair (23, 37).

VX fair value (§23.2) — forward 30-day variance from the same replication,
less the lognormal convexity of VIX::

    σ²_fwd(T_e) = (T_e' σ²(T_e') − T_e σ²(T_e)) / (30/252),  T_e' = T_e + 30/252
    F_VX        = 100 · sqrt(σ²_fwd) · exp(−ν² T_e / 2)

Pure functions: numpy + the M12 pricers, no engine state. The venue side is
exchange/vol_products.py. Units: variances are DECIMAL (0.04 = 20 vol
points squared / 1e4); VIX and VX values are in index points (20.0).
"""

from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from plugins.curves.vol import SIGMA_MAX, SIGMA_MIN, T_REF

#: Index and future roots.
VIX_SYMBOL = "ARENA_VIX"
VX_ROOT = "VX"
#: The underlying the index is computed on (the ARENA10 future = the index).
INDEX_UNDERLYING = "ARENA10"

#: Day-clock year and the constant maturity (days).
YEAR_DAYS = 252.0
TARGET_DAYS = 30.0
#: Synthetic near / next pair when the chain does not bracket 30 days.
SYNTHETIC_PAIR: tuple[float, float] = (23.0, 37.0)
#: The near expiry must be at least this many days out.
MIN_NEAR_DAYS = 7.0

#: The synthetic strike grid: 201 log-moneyness points on [−1, 1].
GRID_N = 201
GRID_STEP = 0.01
GRID_X: np.ndarray = -1.0 + GRID_STEP * np.arange(GRID_N)
#: Index of K_0 (= F) on the grid.
K0_INDEX = GRID_N // 2

#: §23.2 defaults (§D.4): VX multiplier ($ per index point), tick, ν.
VX_MULTIPLIER = 100.0
VX_TICK = 0.05
VOL_OF_VOL = 0.9
VX_CYCLE_DAYS = 21
VX_ROLL_NOTICE_DAYS = 2

GATE = "vol_products_enabled"


# ════════════════════════════════════════════════════════════════════════════
# The surface on the grid
# ════════════════════════════════════════════════════════════════════════════

def surface_sigmas(surface: Any, T: float, x: np.ndarray = GRID_X) -> np.ndarray:
    """``surface.sigma(F·e^x, F, T)`` for every x, vectorised.

    The surface is a function of log-moneyness ``ln(K/F)`` only, so on the
    grid ``K_i = F e^{x_i}`` the smile is exactly ``atm(T)·(1 + skew·x +
    convexity·x²)``, clamped like :meth:`VolSurface.sigma`.
    """
    atm_t = float(surface.atm_for(T))
    s = atm_t * (1.0 + float(surface.skew) * x + float(surface.convexity) * x * x)
    return np.clip(s, SIGMA_MIN, SIGMA_MAX)


def grid_strikes(F: float) -> np.ndarray:
    """The 201 synthetic strikes ``F·e^{x_i}``."""
    return float(F) * np.exp(GRID_X)


def delta_k(K: np.ndarray) -> np.ndarray:
    """ΔK_i = (K_{i+1} − K_{i−1}) / 2, one-sided at the ends."""
    d = np.empty_like(K)
    d[1:-1] = (K[2:] - K[:-2]) / 2.0
    d[0] = K[1] - K[0]
    d[-1] = K[-1] - K[-2]
    return d


def _bsm(S: float, K: np.ndarray, T: float, r: float, q: float,
         sigma: np.ndarray, call: bool) -> np.ndarray:
    from plugins.instruments.options import _ncdf_vec
    sq = math.sqrt(T)
    d1 = (np.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * sq)
    d2 = d1 - sigma * sq
    if call:
        return S * math.exp(-q * T) * _ncdf_vec(d1) - K * math.exp(-r * T) * _ncdf_vec(d2)
    return K * math.exp(-r * T) * _ncdf_vec(-d2) - S * math.exp(-q * T) * _ncdf_vec(-d1)


def otm_quotes(S: float, F: float, K: np.ndarray, T: float, r: float, q: float,
               sigma: np.ndarray, k0: int = K0_INDEX) -> np.ndarray:
    """Q(K_i): BSM OTM puts below K_0, calls above, their mean at K_0."""
    puts = _bsm(S, K, T, r, q, sigma, False)
    calls = _bsm(S, K, T, r, q, sigma, True)
    Q = np.where(np.arange(len(K)) < k0, puts, calls)
    Q[k0] = 0.5 * (puts[k0] + calls[k0])
    return Q


def variance_from_quotes(K: np.ndarray, Q: np.ndarray, F: float, T: float,
                         r: float, k0: int = K0_INDEX) -> float:
    """The Cboe sum ``(2/T) Σ ΔK/K² e^{rT} Q − (1/T)(F/K_0 − 1)²``."""
    dK = delta_k(K)
    total = float(np.sum(dK / (K * K) * Q))
    return (2.0 / T) * math.exp(r * T) * total - (1.0 / T) * (F / float(K[k0]) - 1.0) ** 2


def sigma2(surface: Any, S: float, r: float, q: float, T: float,
           quotes: Mapping[int, float] | None = None) -> float:
    """σ²(T) replicated on the surface (decimal variance).

    ``quotes`` (the ``"mids"`` SOQ source, §23.3): grid index → an observed
    OTM price that replaces the surface quote at that strike.
    """
    return float(sigma2_many(surface, S, [r], [q], [T], [quotes])[0])


# W. J. Cody's rational approximations of erfc (CALERF), vectorised: full
# double precision (max relative error 4.4e-16 against math.erfc on
# [−30, 30]) without the per-element Python call of a frompyfunc.
_CA = (3.16112374387056560e00, 1.13864154151050156e02, 3.77485237685302021e02,
       3.20937758913846947e03, 1.85777706184603153e-1)
_CB = (2.36012909523441209e01, 2.44024637934444173e02, 1.28261652607737228e03,
       2.84423683343917062e03)
_CC = (5.64188496988670089e-1, 8.88314979438837594e00, 6.61191906371416295e01,
       2.98635138197400131e02, 8.81952221241769090e02, 1.71204761263407058e03,
       2.05107837782607147e03, 1.23033935479799725e03, 2.15311535474403846e-8)
_CD = (1.57449261107098347e01, 1.17693950891312499e02, 5.37181101862009858e02,
       1.62138957456669019e03, 3.29079923573345963e03, 4.36261909014324716e03,
       3.43936767414372164e03, 1.23033935480374942e03)
_CP = (3.05326634961232344e-1, 3.60344899949804439e-1, 1.25781726111229246e-1,
       1.60837851487422766e-2, 6.58749161529837803e-4, 1.63153871373020978e-2)
_CQ = (2.56852019228982242e00, 1.87295284992346725e00, 5.27905102951428412e-1,
       6.05183413124413191e-2, 2.33520497626869185e-3)
_SQRPI = 5.6418958354775628695e-1


def erfc_vec(x: Any) -> np.ndarray:
    """erfc(x) elementwise (Cody 1969)."""
    x = np.asarray(x, dtype=float)
    y = np.abs(x)
    ysq = y * y
    num, den = _CA[4] * ysq, ysq
    for i in range(3):
        num, den = (num + _CA[i]) * ysq, (den + _CB[i]) * ysq
    r1 = 1.0 - y * (num + _CA[3]) / (den + _CB[3])
    yt = np.trunc(y * 16.0) / 16.0
    ex = np.exp(-yt * yt) * np.exp(-(y - yt) * (y + yt))
    num, den = _CC[8] * y, y
    for i in range(7):
        num, den = (num + _CC[i]) * y, (den + _CD[i]) * y
    r2 = (num + _CC[7]) / (den + _CD[7])
    iq = 1.0 / np.maximum(ysq, 16.0)
    num, den = _CP[5] * iq, iq
    for i in range(4):
        num, den = (num + _CP[i]) * iq, (den + _CQ[i]) * iq
    r3 = (_SQRPI - iq * (num + _CP[4]) / (den + _CQ[4])) / np.maximum(y, 4.0)
    out = np.where(y <= 0.46875, r1, ex * np.where(y <= 4.0, r2, r3))
    return np.where(x < 0, 2.0 - out, out)


def ncdf_vec(x: Any) -> np.ndarray:
    """Standard normal CDF elementwise, N(x) = erfc(−x/√2) / 2."""
    return 0.5 * erfc_vec(-np.asarray(x, dtype=float) / math.sqrt(2.0))


#: −1 (put) below K_0, +1 (call) from K_0 up — at K_0 = F the call and the
#: put are equal (parity), so the "mean of the two" is the call.
_SIGN = np.where(np.arange(GRID_N) < K0_INDEX, -1.0, 1.0)

def sigma2_many(surface: Any, S: float, rs: Sequence[float], qs: Sequence[float],
                Ts: Sequence[float],
                quotes: Sequence[Mapping[int, float] | None] | None = None
                ) -> np.ndarray:
    """σ²(T_j) for several expiries in ONE vectorised pass (m × 201 grid).

    The engine's whole recompute — the index pair, both VX legs, every
    variance swap — is a single call (§IV.7 load budget).
    """
    T = np.asarray(Ts, dtype=float)[:, None]
    r = np.asarray(rs, dtype=float)[:, None]
    q = np.asarray(qs, dtype=float)[:, None]
    if not S > 0 or np.any(T <= 0):
        raise ValueError(f"sigma2 needs S > 0 and T > 0 (S={S!r}, T={list(Ts)!r})")
    F = S * np.exp((r - q) * T)
    K = F * np.exp(GRID_X)[None, :]
    a, b = surface.term
    dt = T - T_REF
    atm_t = float(surface.atm) * (1.0 + a * dt + b * dt * dt)
    x = GRID_X[None, :]
    sig = np.clip(atm_t * (1.0 + float(surface.skew) * x
                           + float(surface.convexity) * x * x), SIGMA_MIN, SIGMA_MAX)
    sq = np.sqrt(T)
    d1 = (np.log(S / K) + (r - q + 0.5 * sig * sig) * T) / (sig * sq)
    d2 = d1 - sig * sq
    w = _SIGN[None, :]
    Q = w * (S * np.exp(-q * T) * ncdf_vec(w * d1) - K * np.exp(-r * T) * ncdf_vec(w * d2))
    for j, qd in enumerate(quotes or ()):
        for i, px in (qd or {}).items():
            if 0 <= int(i) < GRID_N and px is not None and float(px) >= 0:
                Q[j, int(i)] = float(px)
    dK = np.empty_like(K)
    dK[:, 1:-1] = (K[:, 2:] - K[:, :-2]) / 2.0
    dK[:, 0] = K[:, 1] - K[:, 0]
    dK[:, -1] = K[:, -1] - K[:, -2]
    total = np.sum(dK / (K * K) * Q, axis=1)
    Tf, rf, Ff = T[:, 0], r[:, 0], F[:, 0]
    k0 = K[:, K0_INDEX]
    return (2.0 / Tf) * np.exp(rf * Tf) * total - (1.0 / Tf) * (Ff / k0 - 1.0) ** 2


def sigma2_scalar(surface: Any, S: float, r: float, q: float, T: float) -> float:
    """:func:`sigma2` as a plain Python loop over the grid (the test's
    "vectorised == scalar" reference; never used by the engine)."""
    from plugins.instruments.options import bsm_price
    F = S * math.exp((r - q) * T)
    K = [F * math.exp(-1.0 + GRID_STEP * i) for i in range(GRID_N)]
    total = 0.0
    for i, k in enumerate(K):
        if i == 0:
            dk = K[1] - K[0]
        elif i == GRID_N - 1:
            dk = K[-1] - K[-2]
        else:
            dk = (K[i + 1] - K[i - 1]) / 2.0
        sig = surface.sigma(k, F, T)
        if i < K0_INDEX:
            qk = bsm_price(S, k, T, r, q, sig, "put")
        elif i > K0_INDEX:
            qk = bsm_price(S, k, T, r, q, sig, "call")
        else:
            qk = 0.5 * (bsm_price(S, k, T, r, q, sig, "put")
                        + bsm_price(S, k, T, r, q, sig, "call"))
        total += dk / (k * k) * qk
    k0 = K[K0_INDEX]
    return (2.0 / T) * math.exp(r * T) * total - (1.0 / T) * (F / k0 - 1.0) ** 2


# ════════════════════════════════════════════════════════════════════════════
# Constant maturity
# ════════════════════════════════════════════════════════════════════════════

def weights(n1: float, n2: float, target: float = TARGET_DAYS) -> tuple[float, float]:
    """Interpolation weights (w1, w2) on the near / next total variance."""
    if not n2 > n1:
        raise ValueError(f"need N_2 > N_1 (got {n1!r}, {n2!r})")
    return (n2 - target) / (n2 - n1), (target - n1) / (n2 - n1)


def constant_maturity(n1: float, s1: float, n2: float, s2: float,
                      target: float = TARGET_DAYS) -> float:
    """The 30-day index (points) from σ²(N_1), σ²(N_2) (days, decimal)."""
    w1, w2 = weights(n1, n2, target)
    t1, t2 = n1 / YEAR_DAYS, n2 / YEAR_DAYS
    total = (t1 * s1 * w1 + t2 * s2 * w2) * YEAR_DAYS / target
    return 100.0 * math.sqrt(max(0.0, total))


def choose_pair(listed_days: Iterable[float],
                target: float = TARGET_DAYS) -> tuple[float, float, bool]:
    """(N_1, N_2, listed?) — the listed expiries bracketing `target` with
    N_1 ≥ 7 (the latest near, the earliest next), else (23, 37, False)."""
    days = sorted({float(d) for d in listed_days if d is not None})
    near = [d for d in days if MIN_NEAR_DAYS <= d < target]
    nxt = [d for d in days if d >= target]
    if near and nxt:
        return near[-1], nxt[0], True
    return SYNTHETIC_PAIR[0], SYNTHETIC_PAIR[1], False


def vix_index(surface: Any, S: float, r_of: Any, q: float = 0.0,
              listed_days: Iterable[float] = (),
              quotes_by_days: Mapping[float, Mapping[int, float]] | None = None
              ) -> dict[str, float]:
    """ARENA_VIX and its inputs.

    ``r_of`` is a float or a callable ``r(T)`` (the curve's zero rate).
    Returns ``{vix, n1, n2, sigma2_1, sigma2_2, listed}``.
    """
    n1, n2, listed = choose_pair(listed_days)
    rate = r_of if callable(r_of) else (lambda _t, _r=float(r_of): _r)
    t1, t2 = n1 / YEAR_DAYS, n2 / YEAR_DAYS
    qd = quotes_by_days or {}
    s1 = sigma2(surface, S, rate(t1), q, t1, qd.get(n1))
    s2 = sigma2(surface, S, rate(t2), q, t2, qd.get(n2))
    return {"vix": constant_maturity(n1, s1, n2, s2), "n1": n1, "n2": n2,
            "sigma2_1": s1, "sigma2_2": s2, "listed": 1.0 if listed else 0.0}


# ════════════════════════════════════════════════════════════════════════════
# VX fair value
# ════════════════════════════════════════════════════════════════════════════

def forward_variance(surface: Any, S: float, r_of: Any, q: float,
                     days_to_expiry: float) -> float:
    """σ²_fwd(T_e): the 30-day variance starting at the future's expiry."""
    rate = r_of if callable(r_of) else (lambda _t, _r=float(r_of): _r)
    te = max(0.0, float(days_to_expiry)) / YEAR_DAYS
    tw = TARGET_DAYS / YEAR_DAYS
    te2 = te + tw
    s2 = sigma2(surface, S, rate(te2), q, te2)
    if te <= 0:
        return s2
    s1 = sigma2(surface, S, rate(te), q, te)
    return max(0.0, (te2 * s2 - te * s1) / tw)


def convexity_factor(days_to_expiry: float, vol_of_vol: float = VOL_OF_VOL) -> float:
    """e^{−ν² T_e / 2}: E[VIX] below sqrt(E[VIX²]) for a lognormal VIX."""
    te = max(0.0, float(days_to_expiry)) / YEAR_DAYS
    return math.exp(-float(vol_of_vol) ** 2 * te / 2.0)


def forward_from(s2_te: float, s2_te2: float, days_to_expiry: float) -> float:
    """σ²_fwd from σ²(T_e) and σ²(T_e + 30 days) (decimal)."""
    te = max(0.0, float(days_to_expiry)) / YEAR_DAYS
    tw = TARGET_DAYS / YEAR_DAYS
    if te <= 0:
        return max(0.0, float(s2_te2))
    return max(0.0, ((te + tw) * float(s2_te2) - te * float(s2_te)) / tw)


def vx_from(s2_te: float, s2_te2: float, days_to_expiry: float,
            vol_of_vol: float = VOL_OF_VOL) -> float:
    """F_VX from the two replicated variances (the engine's batched path)."""
    return (100.0 * math.sqrt(forward_from(s2_te, s2_te2, days_to_expiry))
            * convexity_factor(days_to_expiry, vol_of_vol))


def vx_fair(surface: Any, S: float, r_of: Any, q: float, days_to_expiry: float,
            vol_of_vol: float = VOL_OF_VOL) -> float:
    """F_VX = 100 · sqrt(σ²_fwd) · e^{−ν² T_e / 2} (index points)."""
    fwd = forward_variance(surface, S, r_of, q, days_to_expiry)
    return 100.0 * math.sqrt(fwd) * convexity_factor(days_to_expiry, vol_of_vol)


def curve_shape(spot: float, front: float, back: float) -> str:
    """"contango" (back > front > spot), "backwardation" (spot > front >
    back), else "mixed"."""
    if back > front > spot:
        return "contango"
    if spot > front > back:
        return "backwardation"
    return "mixed"


def beta(days: float, kappa: float) -> float:
    """β(T) = e^{−κT}: how much of a VIX move a T-day vol claim carries (§23.6)."""
    return math.exp(-float(kappa) * max(0.0, float(days)) / YEAR_DAYS)


# ════════════════════════════════════════════════════════════════════════════
# SOQ (§23.3)
# ════════════════════════════════════════════════════════════════════════════

def soq(values: Sequence[float]) -> float:
    """The special opening quotation: the mean of the window's VIX values."""
    vals = [float(v) for v in values]
    if not vals:
        raise ValueError("SOQ window is empty")
    return sum(vals) / len(vals)


def nearest_grid_index(F: float, strike: float) -> int:
    """The grid index whose strike is nearest `strike` (in log-moneyness)."""
    x = math.log(float(strike) / float(F))
    return int(min(GRID_N - 1, max(0, round((x + 1.0) / GRID_STEP))))


def mids_to_quotes(F: float, listed: Iterable[tuple[float, str, float]]
                   ) -> dict[int, float]:
    """``"mids"`` source: (strike, right, mid) of listed contracts with a
    book → {grid index: mid} for the OUT-OF-THE-MONEY side only (puts below
    F, calls above), inside the grid."""
    out: dict[int, float] = {}
    for strike, right, mid in listed:
        if mid is None or not strike > 0:
            continue
        x = math.log(float(strike) / float(F))
        if not -1.0 <= x <= 1.0:
            continue
        is_call = str(right).lower().startswith("c")
        i = nearest_grid_index(F, strike)
        if (i < K0_INDEX and is_call) or (i > K0_INDEX and not is_call):
            continue
        out[i] = float(mid)
    return out


# ════════════════════════════════════════════════════════════════════════════
# VX specs and the scenario shorthand {"root": "VX", ...}
# ════════════════════════════════════════════════════════════════════════════

SHORTHAND_KEYS: frozenset[str] = frozenset({
    "root", "front_expiry_day", "back_expiry_day", "front_expiry_tick",
    "back_expiry_tick", "roll_notice_days", "roll_notice_ticks", "cycle_days",
    "cycle_ticks"})


def is_vx_entry(entry: Any) -> bool:
    """A scenario ``instruments`` entry naming the VX root."""
    return isinstance(entry, dict) and entry.get("root") == VX_ROOT and not entry.get("symbol")


def is_vx(spec: Any) -> bool:
    """True for a VX future spec (params["vx"])."""
    return bool(spec is not None and getattr(spec, "params", {}).get("vx"))


def validate_shorthand(entry: dict[str, Any], where: str = "instruments") -> None:
    """Raise ValueError (naming the key) for a malformed {root: "VX", …}."""
    unknown = sorted(set(entry) - SHORTHAND_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown VX shorthand key(s) {unknown} — "
                         f"allowed: {', '.join(sorted(SHORTHAND_KEYS))}")
    for key in SHORTHAND_KEYS - {"root"}:
        if entry.get(key) is None:
            continue
        v = entry[key]
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError(f"{where}: {key} must be an integer >= 0")
    f, b = entry.get("front_expiry_day"), entry.get("back_expiry_day")
    if f is None or b is None:
        raise ValueError(f"{where}: the VX shorthand needs front_expiry_day and "
                         f"back_expiry_day")
    if int(b) <= int(f):
        raise ValueError(f"{where}: back_expiry_day must be after front_expiry_day")


def vx_spec(month: int, *, expiry_day: int | None, expiry_tick: int | None,
            roll_notice_days: int = VX_ROLL_NOTICE_DAYS,
            roll_notice_ticks: int | None = None,
            cycle_days: int = VX_CYCLE_DAYS, cycle_ticks: int | None = None) -> Any:
    """``VX1`` (month 1) / ``VX2`` (month 2) — §23.2."""
    from plugins.instruments.spec import future_spec
    params: dict[str, Any] = {
        "vx": True, "gate": GATE, "root": VX_ROOT, "month": int(month),
        "soq": int(month) == 1,
        "roll_notice_days": int(roll_notice_days), "cycle_days": int(cycle_days),
    }
    if expiry_tick is not None:
        params["expiry_tick"] = int(expiry_tick)
    if roll_notice_ticks is not None:
        params["roll_notice_ticks"] = int(roll_notice_ticks)
    if cycle_ticks is not None:
        params["cycle_ticks"] = int(cycle_ticks)
    label = "front" if int(month) == 1 else "second month"
    return future_spec(f"{VX_ROOT}{int(month)}", f"ARENA VIX future, {label}",
                       underlying=VIX_SYMBOL, multiplier=VX_MULTIPLIER,
                       tick_size=VX_TICK, margin_model="vix_scan",
                       expiry_day=expiry_day, **params)


def expand_shorthand(entry: dict[str, Any], ticks_per_day: int,
                     listing_day: int = 0) -> tuple[Any, Any]:
    """(VX1, VX2) specs for a {root: "VX", …} entry — the M9 tick bridge
    (expiry_tick = day × TICKS_PER_DAY, session-relative) unless explicit
    ticks are given; expiry_day is absolute (listing day + d)."""
    validate_shorthand(entry)
    tpd = max(1, int(ticks_per_day))

    def ticks(key_tick: str, key_day: str) -> int:
        if entry.get(key_tick) is not None:
            return int(entry[key_tick])
        return int(entry[key_day]) * tpd

    notice_days = int(entry.get("roll_notice_days", VX_ROLL_NOTICE_DAYS))
    cycle_days = int(entry.get("cycle_days", VX_CYCLE_DAYS))
    common = dict(
        roll_notice_days=notice_days,
        roll_notice_ticks=(int(entry["roll_notice_ticks"])
                           if entry.get("roll_notice_ticks") is not None
                           else notice_days * tpd),
        cycle_days=cycle_days,
        cycle_ticks=(int(entry["cycle_ticks"]) if entry.get("cycle_ticks") is not None
                     else cycle_days * tpd))
    front = vx_spec(1, expiry_day=listing_day + int(entry["front_expiry_day"]),
                    expiry_tick=ticks("front_expiry_tick", "front_expiry_day"), **common)
    back = vx_spec(2, expiry_day=listing_day + int(entry["back_expiry_day"]),
                   expiry_tick=ticks("back_expiry_tick", "back_expiry_day"), **common)
    return front, back
