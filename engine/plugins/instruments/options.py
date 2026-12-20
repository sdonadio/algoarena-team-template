"""
Listed-option pricers (multi-asset plan M12 §12.2) — pure math, numpy + stdlib.

Two models:

* **Black–Scholes–Merton** (European; ``ARENA10`` index options):
  :func:`bsm_price`, :func:`bsm_greeks`.
* **Cox–Ross–Rubinstein binomial** (American single names, ``n = 50``):
  :func:`crr_price`, :func:`crr_greeks` (scalar) and the vectorised
  :func:`crr_batch` / :func:`crr_chain` / :func:`crr_chain_greeks`, which
  price many contracts in ONE backward induction (columns of an
  ``(n+1) × m`` value matrix).

Conventions (every function):

* ``S`` spot, ``K`` strike, ``T`` years to expiry (> 0), ``r`` continuously
  compounded rate, ``q`` continuous dividend yield, ``sigma`` annualised
  decimal vol (> 0).
* ``right`` is ``"call"`` or ``"put"`` (``"C"``/``"P"`` accepted, any case).
* Greeks dict keys: ``price``, ``delta``, ``gamma``, ``vega_per_point``
  (per 1 vol point = per 0.01 of sigma) and ``theta_per_day`` (per trading
  day = 1/252 year). Prices and Greeks are PER SHARE — the exchange applies
  the contract multiplier (100).
* Bad inputs raise ``ValueError``. Callers inside the engine still wrap these
  calls in try/except (CLAUDE.md plugin discipline).

Strike grid rule (:func:`strike_grid`): ``step = round_to_grid(S × 0.025)``,
never below the grid, where the grid is chosen by price band:

    S < 25        → 0.5
    25 ≤ S < 100  → 1.0
    100 ≤ S < 250 → 2.5
    S ≥ 250       → 5.0
"""

from __future__ import annotations

import math
import time
from typing import Any, Callable

import numpy as np

TRADING_DAYS: float = 252.0
ONE_DAY: float = 1.0 / TRADING_DAYS
VOL_POINT: float = 0.01
DEFAULT_STEPS: int = 50

_SQRT2 = math.sqrt(2.0)
_INV_SQRT_2PI = 1.0 / math.sqrt(2.0 * math.pi)


# ════════════════════════════════════════════════════════════════════════════
# Input validation
# ════════════════════════════════════════════════════════════════════════════

def _num(name: str, value: Any) -> float:
    """Coerce ``value`` to a finite float or raise ValueError."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number, got {value!r}")
    try:
        v = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number, got {value!r}") from exc
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return v


def _pos(name: str, value: Any) -> float:
    """Coerce ``value`` to a finite float > 0 or raise ValueError."""
    v = _num(name, value)
    if v <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return v


def parse_right(right: Any) -> bool:
    """Return True for a call, False for a put.

    Accepts ``"call"``, ``"put"``, ``"C"``, ``"P"`` (case-insensitive).

    Raises:
        ValueError: on anything else.
    """
    if isinstance(right, str):
        r = right.strip().lower()
        if r in ("call", "c"):
            return True
        if r in ("put", "p"):
            return False
    raise ValueError(f"right must be 'call' or 'put', got {right!r}")


def _check(S: Any, K: Any, T: Any, r: Any, q: Any, sigma: Any
           ) -> tuple[float, float, float, float, float, float]:
    """Validate the common scalar inputs."""
    return (_pos("S", S), _pos("K", K), _pos("T", T), _num("r", r),
            _num("q", q), _pos("sigma", sigma))


def _ncdf(x: float) -> float:
    """Standard normal CDF via erfc (accurate in both tails)."""
    return 0.5 * math.erfc(-x / _SQRT2)


def _npdf(x: float) -> float:
    """Standard normal density."""
    return _INV_SQRT_2PI * math.exp(-0.5 * x * x)


def intrinsic(S: float, K: float, right: str) -> float:
    """Exercise value ``(S − K)⁺`` (call) or ``(K − S)⁺`` (put)."""
    S = _pos("S", S)
    K = _pos("K", K)
    return max(S - K, 0.0) if parse_right(right) else max(K - S, 0.0)


# ════════════════════════════════════════════════════════════════════════════
# Black–Scholes–Merton
# ════════════════════════════════════════════════════════════════════════════

def _d1d2(S: float, K: float, T: float, r: float, q: float, sigma: float
          ) -> tuple[float, float]:
    sqrt_t = math.sqrt(T)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / (sigma * sqrt_t)
    return d1, d1 - sigma * sqrt_t


def bsm_price(S: float, K: float, T: float, r: float, q: float, sigma: float,
              right: str) -> float:
    """Black–Scholes–Merton price of a European option (per share).

    Raises:
        ValueError: on non-positive S/K/T/sigma, non-finite r/q, bad right.
    """
    S, K, T, r, q, sigma = _check(S, K, T, r, q, sigma)
    is_call = parse_right(right)
    d1, d2 = _d1d2(S, K, T, r, q, sigma)
    df_q = math.exp(-q * T)
    df_r = math.exp(-r * T)
    if is_call:
        return S * df_q * _ncdf(d1) - K * df_r * _ncdf(d2)
    return K * df_r * _ncdf(-d2) - S * df_q * _ncdf(-d1)


def bsm_greeks(S: float, K: float, T: float, r: float, q: float, sigma: float,
               right: str) -> dict[str, float]:
    """BSM price and Greeks (per share) with the §12.2 formulas.

    Returns:
        ``{"price", "delta", "gamma", "vega_per_point", "theta_per_day"}``.
        Vega is per 1 vol point (/100); theta is per trading day (/252).
        The put theta is the standard counterpart of the spec's call theta:
        ``−S e^{−qT} φ(d1) σ/(2√T) + r K e^{−rT} N(−d2) − q S e^{−qT} N(−d1)``.
    """
    S, K, T, r, q, sigma = _check(S, K, T, r, q, sigma)
    is_call = parse_right(right)
    d1, d2 = _d1d2(S, K, T, r, q, sigma)
    sqrt_t = math.sqrt(T)
    df_q = math.exp(-q * T)
    df_r = math.exp(-r * T)
    pdf = _npdf(d1)
    gamma = df_q * pdf / (S * sigma * sqrt_t)
    vega = S * df_q * pdf * sqrt_t
    decay = -S * df_q * pdf * sigma / (2.0 * sqrt_t)
    if is_call:
        price = S * df_q * _ncdf(d1) - K * df_r * _ncdf(d2)
        delta = df_q * _ncdf(d1)
        theta = decay - r * K * df_r * _ncdf(d2) + q * S * df_q * _ncdf(d1)
    else:
        price = K * df_r * _ncdf(-d2) - S * df_q * _ncdf(-d1)
        delta = df_q * (_ncdf(d1) - 1.0)
        theta = decay + r * K * df_r * _ncdf(-d2) - q * S * df_q * _ncdf(-d1)
    return {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "vega_per_point": vega * VOL_POINT,
        "theta_per_day": theta / TRADING_DAYS,
    }


# ════════════════════════════════════════════════════════════════════════════
# CRR binomial — scalar
# ════════════════════════════════════════════════════════════════════════════

def _check_steps(n: Any) -> int:
    if isinstance(n, bool) or not isinstance(n, (int, np.integer)) or n < 2:
        raise ValueError(f"n must be an integer >= 2, got {n!r}")
    return int(n)


def _crr_params(T: float, r: float, q: float, sigma: float, n: int
                ) -> tuple[float, float, float, float]:
    """Return ``(log_u, d, p, disc)`` for one lattice; p must lie in [0, 1]."""
    dt = T / n
    log_u = sigma * math.sqrt(dt)
    u = math.exp(log_u)
    d = 1.0 / u
    p = (math.exp((r - q) * dt) - d) / (u - d)
    if not 0.0 <= p <= 1.0:
        raise ValueError(
            f"CRR risk-neutral probability {p:.6f} outside [0, 1] "
            f"(sigma too small for the carry over dt={dt:g}); raise n or sigma")
    return log_u, d, p, math.exp(-r * dt)


def _crr_scalar(S: float, K: float, T: float, r: float, q: float, sigma: float,
                is_call: bool, american: bool, n: int
                ) -> tuple[float, list[np.ndarray]]:
    """One-strike CRR backward induction.

    Returns:
        ``(price, [V_step2, V_step1])`` — the option values at tree steps 2
        and 1 (needed for Δ/Γ).
    """
    log_u, d, p, disc = _crr_params(T, r, q, sigma, n)
    k = n - 2.0 * np.arange(n + 1)
    nodes = S * np.exp(log_u * k)
    sign = 1.0 if is_call else -1.0
    V = np.maximum(sign * (nodes - K), 0.0)
    saved: list[np.ndarray] = []
    for i in range(n - 1, -1, -1):
        V = disc * (p * V[:-1] + (1.0 - p) * V[1:])
        nodes = nodes[:-1] * d
        if american:
            V = np.maximum(V, sign * (nodes - K))
        if i in (2, 1):
            saved.append(V.copy())
    return float(V[0]), saved


def crr_price(S: float, K: float, T: float, r: float, q: float, sigma: float,
              right: str, american: bool, n: int = DEFAULT_STEPS) -> float:
    """CRR binomial price (per share), American or European.

    Args:
        american: True → early exercise checked at every node.
        n: Number of tree steps (default 50, must be >= 2).

    Raises:
        ValueError: bad inputs, or a lattice with p outside [0, 1].
    """
    S, K, T, r, q, sigma = _check(S, K, T, r, q, sigma)
    n = _check_steps(n)
    price, _ = _crr_scalar(S, K, T, r, q, sigma, parse_right(right),
                           bool(american), n)
    return price


def crr_greeks(S: float, K: float, T: float, r: float, q: float, sigma: float,
               right: str, american: bool, n: int = DEFAULT_STEPS
               ) -> dict[str, float]:
    """CRR price and Greeks (per share).

    * Δ, Γ from the first two tree steps (standard lattice estimators).
    * Vega by central re-pricing at sigma ± 1 vol point (one-sided upward if
      ``sigma <= 0.01``), reported per vol point.
    * Theta per day = V(T − 1/252) − V(T); if ``T <= 1/252`` the "tomorrow"
      value is the intrinsic value.

    Returns:
        ``{"price", "delta", "gamma", "vega_per_point", "theta_per_day"}``.
    """
    S, K, T, r, q, sigma = _check(S, K, T, r, q, sigma)
    n = _check_steps(n)
    is_call = parse_right(right)
    american = bool(american)
    price, (v2, v1) = _crr_scalar(S, K, T, r, q, sigma, is_call, american, n)
    u = math.exp(sigma * math.sqrt(T / n))
    d = 1.0 / u
    delta = (v1[0] - v1[1]) / (S * u - S * d)
    s_uu, s_ud, s_dd = S * u * u, S, S * d * d
    gamma = (((v2[0] - v2[1]) / (s_uu - s_ud) - (v2[1] - v2[2]) / (s_ud - s_dd))
             / (0.5 * (s_uu - s_dd)))
    up, _ = _crr_scalar(S, K, T, r, q, sigma + VOL_POINT, is_call, american, n)
    if sigma > VOL_POINT:
        dn, _ = _crr_scalar(S, K, T, r, q, sigma - VOL_POINT, is_call, american, n)
        vega = 0.5 * (up - dn)
    else:
        vega = up - price
    if T > ONE_DAY:
        tomorrow, _ = _crr_scalar(S, K, T - ONE_DAY, r, q, sigma, is_call,
                                  american, n)
    else:
        tomorrow = max(S - K, 0.0) if is_call else max(K - S, 0.0)
    return {
        "price": price,
        "delta": float(delta),
        "gamma": float(gamma),
        "vega_per_point": vega,
        "theta_per_day": tomorrow - price,
    }


# ════════════════════════════════════════════════════════════════════════════
# CRR binomial — vectorised
# ════════════════════════════════════════════════════════════════════════════

def _as_col(name: str, value: Any, m: int, positive: bool) -> np.ndarray:
    """Broadcast ``value`` to a float vector of length ``m`` and validate."""
    try:
        a = np.asarray(value, dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric, got {value!r}") from exc
    if a.ndim > 1:
        raise ValueError(f"{name} must be a scalar or 1-D array")
    try:
        a = np.broadcast_to(a, (m,)).astype(float)
    except ValueError as exc:
        raise ValueError(f"{name} has length {a.size}, expected 1 or {m}") from exc
    if not np.all(np.isfinite(a)):
        raise ValueError(f"{name} must be finite")
    if positive and np.any(a <= 0.0):
        raise ValueError(f"{name} must be > 0")
    return a


def _rights_col(right: Any, m: int) -> np.ndarray:
    """Broadcast a right (or a sequence of rights) to a bool is_call vector."""
    if isinstance(right, str):
        return np.full(m, parse_right(right), dtype=bool)
    rights = [parse_right(x) for x in right]
    if len(rights) == 1:
        return np.full(m, rights[0], dtype=bool)
    if len(rights) != m:
        raise ValueError(f"right has length {len(rights)}, expected 1 or {m}")
    return np.asarray(rights, dtype=bool)


def _batch_len(*values: Any) -> int:
    m = 1
    for v in values:
        size = np.size(v)
        if size != 1:
            if m != 1 and size != m:
                raise ValueError(f"inconsistent batch lengths {m} and {size}")
            m = size
    return m


def _crr_batch_core(S: np.ndarray, K: np.ndarray, T: np.ndarray, r: np.ndarray,
                    q: np.ndarray, sigma: np.ndarray, is_call: np.ndarray,
                    american: np.ndarray, n: int, keep_steps: bool
                    ) -> tuple[np.ndarray, list[np.ndarray]]:
    """Backward induction for m columns at once (all inputs length m)."""
    dt = T / n
    log_u = sigma * np.sqrt(dt)
    u = np.exp(log_u)
    d = 1.0 / u
    p = (np.exp((r - q) * dt) - d) / (u - d)
    if np.any((p < 0.0) | (p > 1.0)):
        raise ValueError("CRR risk-neutral probability outside [0, 1] for some "
                         "column (sigma too small for the carry); raise n or sigma")
    disc = np.exp(-r * dt)
    a_up = disc * p            # discounted up/down weights, per column
    a_dn = disc * (1.0 - p)
    k = (n - 2.0 * np.arange(n + 1))[:, None]
    nodes = S * np.exp(log_u * k)                      # (n+1, m)
    sign = np.where(is_call, 1.0, -1.0)
    V = np.maximum(sign * (nodes - K), 0.0)
    any_amer = bool(american.any())
    all_amer = bool(american.all())
    saved: list[np.ndarray] = []
    for i in range(n - 1, -1, -1):
        V = a_up * V[:-1] + a_dn * V[1:]
        if any_amer:
            nodes = nodes[:-1] * d
            ex = sign * (nodes - K)
            V = np.maximum(V, ex) if all_amer else np.where(american, np.maximum(V, ex), V)
        if keep_steps and i in (2, 1):
            saved.append(V.copy())
    return V[0], saved


def crr_batch(S: Any, K: Any, T: Any, r: Any, q: Any, sigma: Any, right: Any,
              american: Any, n: int = DEFAULT_STEPS) -> np.ndarray:
    """Price m contracts in one vectorised CRR induction.

    Every argument is a scalar or a length-m array (broadcast), so one call
    can mix strikes, rights, expiries, styles — and even underlyings. Each
    column carries its own lattice parameters (u, d, p) derived from its own
    sigma and T, so the result equals :func:`crr_price` column by column.

    Args:
        right: ``"call"``/``"put"`` or a sequence of them.
        american: bool or a bool sequence.

    Returns:
        ``np.ndarray`` of m per-share prices.
    """
    n = _check_steps(n)
    rights_len = 1 if isinstance(right, str) else len(right)
    m = _batch_len(S, K, T, r, q, sigma, american, np.empty(rights_len))
    cols = (_as_col("S", S, m, True), _as_col("K", K, m, True),
            _as_col("T", T, m, True), _as_col("r", r, m, False),
            _as_col("q", q, m, False), _as_col("sigma", sigma, m, True))
    amer = np.broadcast_to(np.asarray(american, dtype=bool), (m,))
    prices, _ = _crr_batch_core(*cols, _rights_col(right, m), amer, n, False)
    return prices


def crr_chain(S: float, strikes: Any, T: float, r: float, q: float,
              sigmas: Any, right: str, american: bool,
              n: int = DEFAULT_STEPS) -> np.ndarray:
    """Price one underlying/expiry/right strike chain in a single lattice.

    The node grid is computed once and the payoff is an ``(n+1) × n_strikes``
    matrix. ``sigmas`` may be a scalar (one shared lattice, the §12.2 case) or
    one vol per strike from the surface (each column then has its own u/d/p —
    still a single vectorised induction).

    Returns:
        ``np.ndarray`` of per-share prices, one per strike; equal to
        ``[crr_price(S, K, T, r, q, s, right, american, n) for K, s in ...]``
        to 1e-9.
    """
    strikes = np.atleast_1d(np.asarray(strikes, dtype=float))
    if strikes.ndim != 1 or strikes.size == 0:
        raise ValueError("strikes must be a non-empty 1-D array")
    return crr_batch(S, strikes, T, r, q, sigmas, right, bool(american), n)


def crr_chain_greeks(S: Any, strikes: Any, T: Any, r: Any, q: Any, sigmas: Any,
                     right: Any, american: Any, n: int = DEFAULT_STEPS
                     ) -> dict[str, np.ndarray]:
    """Vectorised :func:`crr_greeks` for m contracts in ONE induction.

    Base, sigma+1pt, sigma−1pt and T−1day columns are stacked into a single
    ``(n+1) × 4m`` lattice. Arguments broadcast like :func:`crr_batch`.

    Returns:
        Dict of length-m arrays: ``price``, ``delta``, ``gamma``,
        ``vega_per_point``, ``theta_per_day``.
    """
    n = _check_steps(n)
    rights_len = 1 if isinstance(right, str) else len(right)
    m = _batch_len(S, strikes, T, r, q, sigmas, american, np.empty(rights_len))
    S_ = _as_col("S", S, m, True)
    K_ = _as_col("strikes", strikes, m, True)
    T_ = _as_col("T", T, m, True)
    r_ = _as_col("r", r, m, False)
    q_ = _as_col("q", q, m, False)
    s_ = _as_col("sigmas", sigmas, m, True)
    call = _rights_col(right, m)
    amer = np.broadcast_to(np.asarray(american, dtype=bool), (m,))

    two_sided = s_ > VOL_POINT
    s_dn = np.where(two_sided, s_ - VOL_POINT, s_)
    has_tomorrow = T_ > ONE_DAY
    T_tom = np.where(has_tomorrow, T_ - ONE_DAY, T_)

    def rep(x: np.ndarray) -> np.ndarray:
        return np.concatenate([x, x, x, x])

    V, (v2, v1) = _crr_batch_core(
        rep(S_), rep(K_), np.concatenate([T_, T_, T_, T_tom]), rep(r_), rep(q_),
        np.concatenate([s_, s_ + VOL_POINT, s_dn, s_]), rep(call), rep(amer),
        n, True)
    price, up, dn, tom = V[:m], V[m:2 * m], V[2 * m:3 * m], V[3 * m:]
    v1, v2 = v1[:, :m], v2[:, :m]
    u = np.exp(s_ * np.sqrt(T_ / n))
    d = 1.0 / u
    delta = (v1[0] - v1[1]) / (S_ * u - S_ * d)
    s_uu, s_dd = S_ * u * u, S_ * d * d
    gamma = (((v2[0] - v2[1]) / (s_uu - S_) - (v2[1] - v2[2]) / (S_ - s_dd))
             / (0.5 * (s_uu - s_dd)))
    vega = np.where(two_sided, 0.5 * (up - dn), up - price)
    intr = np.maximum(np.where(call, 1.0, -1.0) * (S_ - K_), 0.0)
    theta = np.where(has_tomorrow, tom, intr) - price
    return {"price": price, "delta": delta, "gamma": gamma,
            "vega_per_point": vega, "theta_per_day": theta}


_erfc = np.frompyfunc(math.erfc, 1, 1)


def _ncdf_vec(x: np.ndarray) -> np.ndarray:
    return 0.5 * _erfc(-x / _SQRT2).astype(float)


def bsm_batch(S: Any, K: Any, T: Any, r: Any, q: Any, sigma: Any,
              right: Any) -> np.ndarray:
    """Vectorised :func:`bsm_price` (arguments broadcast like :func:`crr_batch`)."""
    rights_len = 1 if isinstance(right, str) else len(right)
    m = _batch_len(S, K, T, r, q, sigma, np.empty(rights_len))
    S_, K_, T_ = (_as_col("S", S, m, True), _as_col("K", K, m, True),
                  _as_col("T", T, m, True))
    r_, q_, s_ = (_as_col("r", r, m, False), _as_col("q", q, m, False),
                  _as_col("sigma", sigma, m, True))
    call = _rights_col(right, m)
    sqrt_t = np.sqrt(T_)
    d1 = (np.log(S_ / K_) + (r_ - q_ + 0.5 * s_ * s_) * T_) / (s_ * sqrt_t)
    d2 = d1 - s_ * sqrt_t
    sign = np.where(call, 1.0, -1.0)
    return sign * (S_ * np.exp(-q_ * T_) * _ncdf_vec(sign * d1)
                   - K_ * np.exp(-r_ * T_) * _ncdf_vec(sign * d2))


def price_batch(S: Any, K: Any, T: Any, r: Any, q: Any, sigma: Any, right: Any,
                american: Any, n: int = DEFAULT_STEPS) -> np.ndarray:
    """Vectorised :func:`price_option`: CRR columns where American, BSM elsewhere."""
    rights_len = 1 if isinstance(right, str) else len(right)
    m = _batch_len(S, K, T, r, q, sigma, american, np.empty(rights_len))
    amer = np.broadcast_to(np.asarray(american, dtype=bool), (m,))
    call = _rights_col(right, m)
    cols = [np.broadcast_to(np.asarray(v, dtype=float), (m,))
            for v in (S, K, T, r, q, sigma)]
    out = np.empty(m)
    for mask, is_amer in ((amer, True), (~amer, False)):
        if not mask.any():
            continue
        sub = [c[mask] for c in cols]
        rights = ["call" if c else "put" for c in call[mask]]
        out[mask] = (crr_batch(*sub, rights, True, n) if is_amer
                     else bsm_batch(*sub, rights))
    return out


# ════════════════════════════════════════════════════════════════════════════
# Dispatch helper
# ════════════════════════════════════════════════════════════════════════════

def price_option(S: float, K: float, T: float, r: float, q: float, sigma: float,
                 right: str, american: bool, n: int = DEFAULT_STEPS) -> float:
    """Per-share price with the §12.2 model choice: CRR if American, else BSM."""
    if american:
        return crr_price(S, K, T, r, q, sigma, right, True, n)
    return bsm_price(S, K, T, r, q, sigma, right)


def option_greeks(S: float, K: float, T: float, r: float, q: float,
                  sigma: float, right: str, american: bool,
                  n: int = DEFAULT_STEPS) -> dict[str, float]:
    """Price + Greeks with the §12.2 model choice: CRR if American, else BSM."""
    if american:
        return crr_greeks(S, K, T, r, q, sigma, right, True, n)
    return bsm_greeks(S, K, T, r, q, sigma, right)


# ════════════════════════════════════════════════════════════════════════════
# Implied vol
# ════════════════════════════════════════════════════════════════════════════

IV_LO: float = 1e-4
IV_HI: float = 5.0


def implied_vol(price: float, S: float, K: float, T: float, r: float, q: float,
                right: str, american: bool = False, n: int = DEFAULT_STEPS,
                tol: float = 1e-8, max_iter: int = 200) -> float:
    """Implied vol by a safeguarded Newton/bisection hybrid.

    Newton steps use the analytic BSM vega; any step leaving the current
    bracket falls back to bisection, so convergence is guaranteed. With
    ``american=True`` the target model is CRR (BSM vega is then only the
    Newton slope estimate).

    Args:
        price: Observed per-share option price (e.g. last trade, for iv_last).
        tol: Stop when |model − price| < tol or the bracket is narrower than tol.

    Returns:
        Annualised decimal vol in [1e-4, 5.0] (for CRR the lower end is
        raised to the smallest vol with a valid lattice, 1.01·|r − q|·√(T/n)).

    Raises:
        ValueError: bad inputs, or a price outside the model's attainable
        range over [1e-4, 5.0] (e.g. below intrinsic / no-arbitrage bound).
    """
    price = _num("price", price)
    S, K, T, r, q, _ = _check(S, K, T, r, q, 1.0)
    parse_right(right)
    tol = _pos("tol", tol)

    def model(sig: float) -> float:
        if american:
            return crr_price(S, K, T, r, q, sig, right, True, n)
        return bsm_price(S, K, T, r, q, sig, right)

    lo, hi = IV_LO, IV_HI
    if american:
        # CRR needs p in [0, 1]: sigma·√dt ≥ |r − q|·dt.
        lo = max(lo, 1.01 * abs(r - q) * math.sqrt(T / _check_steps(n)) + 1e-12)
    f_lo, f_hi = model(lo) - price, model(hi) - price
    if f_lo > tol or f_hi < -tol:
        raise ValueError(
            f"price {price!r} outside attainable range "
            f"[{f_lo + price:.10g}, {f_hi + price:.10g}] for implied vol")
    if abs(f_lo) <= tol:
        return lo
    if abs(f_hi) <= tol:
        return hi
    sig = 0.5 * (lo + hi)
    # Brenner–Subrahmanyam ATM seed, kept inside the bracket.
    seed = math.sqrt(2.0 * math.pi / T) * price / S
    if lo < seed < hi:
        sig = seed
    for _ in range(max_iter):
        f = model(sig) - price
        if abs(f) < tol:
            return sig
        if f > 0.0:
            hi = sig
        else:
            lo = sig
        if hi - lo < tol:
            return 0.5 * (lo + hi)
        vega = bsm_greeks(S, K, T, r, q, sig, right)["vega_per_point"] / VOL_POINT
        nxt = sig - f / vega if vega > 1e-12 else float("nan")
        sig = nxt if lo < nxt < hi else 0.5 * (lo + hi)
    return sig


# ════════════════════════════════════════════════════════════════════════════
# Strike grid and symbols
# ════════════════════════════════════════════════════════════════════════════

def strike_grid_unit(S: float) -> float:
    """Price-band strike grid: 0.5 (<25), 1 (<100), 2.5 (<250), else 5."""
    S = _pos("S", S)
    if S < 25.0:
        return 0.5
    if S < 100.0:
        return 1.0
    if S < 250.0:
        return 2.5
    return 5.0


def round_to_grid(x: float, grid: float) -> float:
    """Round ``x`` half-up to a multiple of ``grid``, never below one grid unit."""
    x = _num("x", x)
    grid = _pos("grid", grid)
    return max(grid, math.floor(x / grid + 0.5) * grid)


def strike_grid(S: float, n_strikes: int = 5, step: float | None = None
                ) -> list[float]:
    """Listed strikes centred on spot.

    ``step`` defaults to ``round_to_grid(S × 0.025, strike_grid_unit(S))``.
    The centre strike is ``S`` rounded to ``step``; strikes run from
    ``centre − (n//2)·step`` upward, so an even ``n_strikes`` has one more
    strike below the centre than above. Non-positive strikes are dropped.

    Returns:
        Ascending list of strikes (floats rounded to 1e-6).
    """
    S = _pos("S", S)
    if isinstance(n_strikes, bool) or not isinstance(n_strikes, int) or n_strikes < 1:
        raise ValueError(f"n_strikes must be an integer >= 1, got {n_strikes!r}")
    if step is None:
        step = round_to_grid(S * 0.025, strike_grid_unit(S))
    else:
        step = _pos("step", step)
    centre = math.floor(S / step + 0.5) * step
    strikes = [round(centre + k * step, 6)
               for k in range(-(n_strikes // 2), n_strikes - n_strikes // 2)]
    return [k for k in strikes if k > 0.0]


def _fmt_strike(strike: float) -> str:
    if float(strike).is_integer():
        return str(int(strike))
    return f"{strike:.4f}".rstrip("0").rstrip(".")


def option_symbol(underlying: str, expiry_day: int, right: str, strike: float) -> str:
    """Contract symbol ``<und>_<expiry_day>D_<C|P><strike>``, e.g. ``NVDA_20D_C180``.

    Whole strikes print without decimals; fractional strikes keep up to four
    (``AMD_7D_P182.5``).
    """
    if not isinstance(underlying, str) or not underlying or "_" in underlying:
        raise ValueError(f"underlying must be a non-empty string without '_', "
                         f"got {underlying!r}")
    if isinstance(expiry_day, bool) or not isinstance(expiry_day, (int, np.integer)) \
            or expiry_day < 0:
        raise ValueError(f"expiry_day must be an integer >= 0, got {expiry_day!r}")
    strike = _pos("strike", strike)
    letter = "C" if parse_right(right) else "P"
    return f"{underlying}_{int(expiry_day)}D_{letter}{_fmt_strike(strike)}"


def parse_option_symbol(symbol: str) -> dict[str, Any]:
    """Inverse of :func:`option_symbol`.

    Returns:
        ``{"underlying", "expiry_day", "right", "strike"}``.

    Raises:
        ValueError: if ``symbol`` does not match the pattern.
    """
    try:
        und, exp, tail = symbol.split("_")
        if not exp.endswith("D") or tail[0] not in "CP":
            raise ValueError
        expiry_day = int(exp[:-1])
        strike = float(tail[1:])
    except (ValueError, IndexError, AttributeError) as exc:
        raise ValueError(f"not an option symbol: {symbol!r}") from exc
    if not und or expiry_day < 0 or not strike > 0.0:
        raise ValueError(f"not an option symbol: {symbol!r}")
    return {"underlying": und, "expiry_day": expiry_day,
            "right": "call" if tail[0] == "C" else "put", "strike": strike}


# ════════════════════════════════════════════════════════════════════════════
# Vectorised BSM Greeks
# ════════════════════════════════════════════════════════════════════════════

def bsm_chain_greeks(S: Any, K: Any, T: Any, r: Any, q: Any, sigma: Any,
                     right: Any) -> dict[str, np.ndarray]:
    """Vectorised :func:`bsm_greeks` (arguments broadcast like :func:`crr_batch`).

    Returns:
        Dict of length-m arrays: ``price``, ``delta``, ``gamma``,
        ``vega_per_point``, ``theta_per_day`` — equal to the scalar
        :func:`bsm_greeks` column by column.
    """
    rights_len = 1 if isinstance(right, str) else len(right)
    m = _batch_len(S, K, T, r, q, sigma, np.empty(rights_len))
    S_, K_, T_ = (_as_col("S", S, m, True), _as_col("K", K, m, True),
                  _as_col("T", T, m, True))
    r_, q_, s_ = (_as_col("r", r, m, False), _as_col("q", q, m, False),
                  _as_col("sigma", sigma, m, True))
    call = _rights_col(right, m)
    sqrt_t = np.sqrt(T_)
    d1 = (np.log(S_ / K_) + (r_ - q_ + 0.5 * s_ * s_) * T_) / (s_ * sqrt_t)
    d2 = d1 - s_ * sqrt_t
    df_q = np.exp(-q_ * T_)
    df_r = np.exp(-r_ * T_)
    pdf = _INV_SQRT_2PI * np.exp(-0.5 * d1 * d1)
    n_d1, n_d2 = _ncdf_vec(d1), _ncdf_vec(d2)
    n_md1, n_md2 = 1.0 - n_d1, 1.0 - n_d2
    gamma = df_q * pdf / (S_ * s_ * sqrt_t)
    vega = S_ * df_q * pdf * sqrt_t
    decay = -S_ * df_q * pdf * s_ / (2.0 * sqrt_t)
    price = np.where(call, S_ * df_q * n_d1 - K_ * df_r * n_d2,
                     K_ * df_r * n_md2 - S_ * df_q * n_md1)
    delta = np.where(call, df_q * n_d1, df_q * (n_d1 - 1.0))
    theta = np.where(call,
                     decay - r_ * K_ * df_r * n_d2 + q_ * S_ * df_q * n_d1,
                     decay + r_ * K_ * df_r * n_md2 - q_ * S_ * df_q * n_md1)
    return {"price": price, "delta": delta, "gamma": gamma,
            "vega_per_point": vega * VOL_POINT,
            "theta_per_day": theta / TRADING_DAYS}


# ════════════════════════════════════════════════════════════════════════════
# Listed contracts (engine integration, M12 §12.2)
# ════════════════════════════════════════════════════════════════════════════

#: Contract multiplier (shares per contract) — single-name options.
MULTIPLIER: float = 100.0
#: Index-option multiplier (index points per contract). 10, not 100, so an
#: ARENA10 options book can be delta-hedged inside the 40-contract ARENA10
#: futures limit (the future's multiplier is 1; decided 2026-10-10).
INDEX_MULTIPLIER: float = 10.0
#: Price tick of a contract whose model price is >= TICK_BREAK at listing.
TICK_WIDE: float = 0.05
#: Price tick below TICK_BREAK ("0.01 under $3").
TICK_NARROW: float = 0.01
TICK_BREAK: float = 3.0

OPTION_PARAM_KEYS: frozenset[str] = frozenset({
    "strike", "right", "style", "no_grant", "expiry_tick", "cash_settled",
    "gate"})


def tick_for_price(price: float) -> float:
    """The listing tick for a contract worth `price` per share (§12.2)."""
    return TICK_NARROW if price < TICK_BREAK else TICK_WIDE


def validate_params(spec: Any) -> None:
    """Raise ValueError if an option spec is inconsistent (spec.validate hook)."""
    p = spec.params
    unknown = sorted(set(p) - OPTION_PARAM_KEYS)
    if unknown:
        raise ValueError(f"{spec.symbol}: unknown option params {unknown}")
    if spec.settlement != "exercise":
        raise ValueError(f"{spec.symbol}: an option settles by exercise")
    if spec.is_margin_settled:
        raise ValueError(f"{spec.symbol}: an option is not variation-margined")
    if not spec.underlying:
        raise ValueError(f"{spec.symbol}: an option needs an underlying")
    try:
        strike = float(p["strike"])
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"{spec.symbol}: params['strike'] (number) required") from None
    if not (math.isfinite(strike) and strike > 0):
        raise ValueError(f"{spec.symbol}: strike must be > 0")
    parse_right(p.get("right"))
    if p.get("style", "american") not in ("american", "european"):
        raise ValueError(f"{spec.symbol}: style must be 'american' or 'european'")
    if spec.expiry_day is None and p.get("expiry_tick") is None:
        raise ValueError(f"{spec.symbol}: an option needs expiry_day or expiry_tick")
    if p.get("expiry_tick") is not None and int(p["expiry_tick"]) < 0:
        raise ValueError(f"{spec.symbol}: expiry_tick must be >= 0")
    if "no_grant" in p and not isinstance(p["no_grant"], bool):
        raise ValueError(f"{spec.symbol}: no_grant must be a bool")


def is_option(spec: Any) -> bool:
    """True for a listed-option spec."""
    return spec is not None and getattr(spec, "asset_class", None) == "option"


def is_american(spec: Any) -> bool:
    return spec.params.get("style", "american") == "american"


def is_cash_settled(spec: Any) -> bool:
    """Index options cash-settle; single names deliver shares (§12.3).

    Explicit `params["cash_settled"]` wins; otherwise European = index = cash.
    """
    if "cash_settled" in spec.params:
        return bool(spec.params["cash_settled"])
    return not is_american(spec)


def option_spec(underlying: str, expiry_day: int, right: str, strike: float, *,
                style: str = "american", expiry_tick: int | None = None,
                tick_size: float = TICK_WIDE,
                cash_settled: bool | None = None,
                multiplier: float = MULTIPLIER) -> Any:
    """The InstrumentSpec of one listed contract (no registration).

    `multiplier`: MULTIPLIER (100) for single names, INDEX_MULTIPLIER (10)
    for index options (the listing passes it).
    """
    from plugins.instruments.spec import InstrumentSpec
    is_call = parse_right(right)
    params: dict[str, Any] = {
        "strike": float(strike), "right": "call" if is_call else "put",
        "style": style, "no_grant": True}
    if expiry_tick is not None:
        params["expiry_tick"] = int(expiry_tick)
    if cash_settled is not None:
        params["cash_settled"] = bool(cash_settled)
    sym = option_symbol(underlying, expiry_day, right, strike)
    label = "call" if is_call else "put"
    return InstrumentSpec(
        sym, f"{underlying} {_fmt_strike(strike)} {label} {expiry_day}D", "option",
        multiplier=float(multiplier), tick_size=tick_size, settlement="exercise",
        margin_model="span_lite", underlying=underlying,
        expiry_day=int(expiry_day), params=params)


def list_chain(underlying: str, expiries: list[int], n_strikes: int = 5,
               step: float | None = None, *, spot: float,
               style: str = "american", ticks_per_day: int | None = None,
               rights: tuple[str, ...] = ("call", "put"),
               multiplier: float = MULTIPLIER) -> list[Any]:
    """Specs for a strike × expiry × right chain centred on `spot`.

    Strikes come from :func:`strike_grid` (the §12.2 grid rule) and are the
    same for every expiry. With `ticks_per_day` each contract also carries
    the M9 tick bridge `expiry_tick = expiry_day × ticks_per_day`, so it
    expires inside a block before the M10 day clock exists. The tick size is
    left at TICK_WIDE; the caller narrows it once a model price is known.
    """
    if not expiries:
        raise ValueError("list_chain needs at least one expiry day")
    strikes = strike_grid(spot, n_strikes, step)
    out = []
    for day in expiries:
        day = int(day)
        tick = day * int(ticks_per_day) if ticks_per_day else None
        for right in rights:
            for k in strikes:
                out.append(option_spec(underlying, day, right, k, style=style,
                                       expiry_tick=tick, multiplier=multiplier))
    return out


def price(spec: Any, S: float, sigma: float, T: float, r: float,
          q: float = 0.0, n: int = DEFAULT_STEPS) -> float:
    """Per-share model price of a listed contract (§12.7 broker helper).

    CRR for an American (single-name) spec, BSM for a European (index) one.
    """
    return price_option(S, float(spec.params["strike"]), T, r, q, sigma,
                        spec.params["right"], is_american(spec), n)


# ════════════════════════════════════════════════════════════════════════════
# Benchmark (not a test)
# ════════════════════════════════════════════════════════════════════════════

def benchmark_chain(n_contracts: int = 60, n: int = DEFAULT_STEPS,
                    repeats: int = 200,
                    printer: Callable[[str], None] = print) -> dict[str, float]:
    """Time a full American CRR repricing of ``n_contracts`` contracts.

    The set mimics a week_o1 listing: underlyings × 2 expiries × calls/puts
    × strikes, all priced in ONE :func:`crr_batch` call (price only) and one
    :func:`crr_chain_greeks` call (price + Δ Γ vega θ).

    Returns:
        ``{"price_ms", "greeks_ms"}`` — median milliseconds per repricing.
    """
    if n_contracts < 1:
        raise ValueError("n_contracts must be >= 1")
    spots = [180.0, 230.0, 250.0, 120.0, 45.0, 600.0]
    S, K, T, sig, call = [], [], [], [], []
    i = 0
    while len(S) < n_contracts:
        spot = spots[(i // 20) % len(spots)]
        strikes = strike_grid(spot, 5)
        expiry = (7.0, 28.0)[(i // 10) % 2] / 252.0
        S.append(spot)
        K.append(strikes[i % 5])
        T.append(expiry)
        sig.append(0.45)
        call.append("call" if (i // 5) % 2 == 0 else "put")
        i += 1
    args = (np.array(S), np.array(K), np.array(T), 0.045, 0.0, np.array(sig), call)

    def median_ms(fn: Callable[[], Any]) -> float:
        fn()
        times = []
        for _ in range(repeats):
            t0 = time.perf_counter()
            fn()
            times.append((time.perf_counter() - t0) * 1e3)
        times.sort()
        return times[len(times) // 2]

    price_ms = median_ms(lambda: crr_batch(*args, True, n))
    greeks_ms = median_ms(lambda: crr_chain_greeks(*args, True, n))
    printer(f"CRR n={n}, {n_contracts} American contracts: "
            f"price {price_ms:.3f} ms, price+greeks {greeks_ms:.3f} ms per repricing")
    return {"price_ms": price_ms, "greeks_ms": greeks_ms}


if __name__ == "__main__":  # pragma: no cover
    benchmark_chain()
