"""
plugins/instruments/structured.py — structured notes (M26, Part IV).

Three engine-owned templates a bank firm may issue (§26.1); students choose
terms inside teacher bounds, never a payoff (§IV.4):

* ``barrier`` — a warrant on ``ratio`` (10) shares, quoted per share: a
  down-and-in put (``dip``), down-and-out put (``dop``), up-and-out call
  (``uoc``) or down-and-out call (``doc``, a "turbo"), rebate 0. Priced in
  closed form (Reiner–Rubinstein) at the Broadie–Glasserman–Kou shifted
  barrier for daily monitoring.
* ``autocall`` — $1,000 notional quoted per 100: autocall at ``autocall ×
  S0``, memory coupons above ``coupon_barrier × S0``, a European knock-in
  put at ``ki × S0`` at maturity. Monte Carlo on the observation dates only,
  antithetic, with the normals drawn once per (symbol, day) (common random
  numbers for every reprice and every Greek bump that day).
* ``cpn`` — a capital-protected note, $1,000 quoted per 100:
  ``1,000 × [P + p × max(0, S_T/S0 − 1)]`` (optional cap) = the bank's own
  zero-coupon bond + ``p`` ATM calls.

Pure math and spec helpers — no I/O, no server. The venue side
(issuance, observations, payments, capital) is
exchange/firm_types/structured_engine.py.

Units: every function here prices ONE quoted unit's economics — a barrier
option per share, an autocall / CPN per $1,000 of notional. A note's
quoted price is ``per_1000 / 10`` (per 100); a warrant's is the per-share
value (the spec multiplier is the ratio).
"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Mapping, Sequence

import numpy as np

# ── Constants (§26.2, §26.3, §IV.7) ──────────────────────────────────────

TEMPLATES: tuple[str, ...] = ("barrier", "autocall", "cpn")
BARRIER_KINDS: tuple[str, ...] = ("dip", "dop", "uoc", "doc")
UP_KINDS = frozenset({"uoc"})
#: Broadie–Glasserman–Kou: ζ(1/2)/√(2π) — the continuity correction.
BGK_BETA = 0.5826
TRADING_DAYS = 252.0
DAY = 1.0 / TRADING_DAYS                 # Δt of one day-clock observation
NOTIONAL = 1000.0                        # autocall / cpn unit
QUOTE_PER = 100.0                        # notes are quoted per 100 of 1,000
NOTE_MULTIPLIER = NOTIONAL / QUOTE_PER   # 10: cash per quoted point
DEFAULT_RATIO = 10                       # barrier warrant: shares per unit
STRUCT_MC_PATHS = 4000                   # 2,000 antithetic pairs
NOTE_SPREAD_BASE_BP = 80.0
NOTE_SPREAD_STRESS_BP = 400.0
#: Surface underlyings a note may reference (§26.1).
UNDERLYINGS: tuple[str, ...] = ("NVDA", "AAPL", "TSLA", "ARENA10")

#: Teacher bounds (§26.3) and their defaults.
DEFAULT_BOUNDS: dict[str, Any] = {
    "templates": list(TEMPLATES),
    "underlyings": list(UNDERLYINGS),
    "max_days": 30,
    "min_barrier": 0.70,
    "max_issuer_margin": 0.03,
    "max_issue_equity_mult": 2.0,
    "max_outstanding_equity_mult": 5.0,
}

PARAM_KEYS = frozenset({
    "template", "issuer", "s0", "issue_day", "maturity_day", "estimated_value",
    "issue_price", "issuer_margin", "fund_bp", "terms", "units", "seq",
    "no_grant"})


class NoteBoundsError(ValueError):
    """A term outside the teacher's bounds (INSTRUCTION_RESULT NOTE_BOUNDS)."""

    code = "NOTE_BOUNDS"


# ── Normal CDF ───────────────────────────────────────────────────────────

_SQRT2 = math.sqrt(2.0)


def _ncdf(x: float) -> float:
    return 0.5 * math.erfc(-x / _SQRT2)


def _ncdf_vec(x: np.ndarray) -> np.ndarray:
    """Vectorised N(x): M23's full-precision Cody erfc (plugins/instruments/
    vix.py) — numpy has no erfc and scipy is not a dependency."""
    from plugins.instruments.vix import ncdf_vec
    return ncdf_vec(x)


# ════════════════════════════════════════════════════════════════════════════
# Barriers — Reiner–Rubinstein closed form (§26.2)
# ════════════════════════════════════════════════════════════════════════════

def bgk_barrier(H: float, sigma: float, up: bool, dt: float = DAY) -> float:
    """The continuous-formula barrier that prices DAILY monitoring:
    ``H' = H·e^{±0.5826 σ √Δt}`` (+ for an up barrier, − for a down one)."""
    sign = 1.0 if up else -1.0
    return float(H) * math.exp(sign * BGK_BETA * float(sigma) * math.sqrt(dt))


def vanilla(S: float, K: float, T: float, r: float, q: float, sigma: float,
            call: bool) -> float:
    """BSM European price (per share)."""
    if T <= 0 or sigma <= 0:
        return max(S - K, 0.0) if call else max(K - S, 0.0)
    sT = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / sT
    d2 = d1 - sT
    if call:
        return S * math.exp(-q * T) * _ncdf(d1) - K * math.exp(-r * T) * _ncdf(d2)
    return K * math.exp(-r * T) * _ncdf(-d2) - S * math.exp(-q * T) * _ncdf(-d1)


def _abcd(S: float, K: float, H: float, T: float, r: float, q: float,
          sigma: float, phi: float, eta: float) -> tuple[float, float, float, float]:
    b = r - q
    mu = (b - 0.5 * sigma * sigma) / (sigma * sigma)
    sT = sigma * math.sqrt(T)
    x1 = math.log(S / K) / sT + (1 + mu) * sT
    x2 = math.log(S / H) / sT + (1 + mu) * sT
    y1 = math.log(H * H / (S * K)) / sT + (1 + mu) * sT
    y2 = math.log(H / S) / sT + (1 + mu) * sT
    fs = S * math.exp((b - r) * T)
    fk = K * math.exp(-r * T)
    hs1 = (H / S) ** (2 * (mu + 1))
    hs0 = (H / S) ** (2 * mu)
    A = phi * fs * _ncdf(phi * x1) - phi * fk * _ncdf(phi * x1 - phi * sT)
    B = phi * fs * _ncdf(phi * x2) - phi * fk * _ncdf(phi * x2 - phi * sT)
    C = phi * fs * hs1 * _ncdf(eta * y1) - phi * fk * hs0 * _ncdf(eta * y1 - eta * sT)
    D = phi * fs * hs1 * _ncdf(eta * y2) - phi * fk * hs0 * _ncdf(eta * y2 - eta * sT)
    return A, B, C, D


def knocked_now(kind: str, S: float, H: float) -> bool:
    """Whether spot is already through the barrier (in / out triggered)."""
    return S >= H if kind in UP_KINDS else S <= H


def barrier_price(kind: str, S: float, K: float, H: float, T: float, r: float,
                  q: float, sigma: float) -> float:
    """Continuous-monitoring Reiner–Rubinstein value (per share, rebate 0).

    ``kind`` ∈ dip / dop / uoc / doc. Spot already through the barrier: an
    out option is worth 0, an in option the vanilla. At T ≤ 0 the payoff
    (not knocked) is intrinsic."""
    if kind not in BARRIER_KINDS:
        raise ValueError(f"unknown barrier kind {kind!r}")
    S, K, H = float(S), float(K), float(H)
    if not (S > 0 and K > 0 and H > 0):
        raise ValueError("S, K, H must be > 0")
    call = kind in ("uoc", "doc")
    if knocked_now(kind, S, H):
        return vanilla(S, K, T, r, q, sigma, call) if kind == "dip" else 0.0
    if T <= 0 or sigma <= 0:
        return max(S - K, 0.0) if call else max(K - S, 0.0)
    if kind in ("dip", "dop"):
        A, B, C, D = _abcd(S, K, H, T, r, q, sigma, -1.0, 1.0)
        if kind == "dip":
            return B - C + D if K > H else A
        return A - B + C - D if K > H else 0.0
    if kind == "uoc":
        if K >= H:
            return 0.0
        A, B, C, D = _abcd(S, K, H, T, r, q, sigma, 1.0, -1.0)
        return A - B + C - D
    A, B, C, D = _abcd(S, K, H, T, r, q, sigma, 1.0, 1.0)          # doc
    return A - C if K >= H else B - D


def barrier_price_daily(kind: str, S: float, K: float, H: float, T: float,
                        r: float, q: float, sigma: float,
                        dt: float = DAY) -> float:
    """Discrete daily monitoring: the continuous formula at the BGK barrier.
    Knocked status is decided against the TRUE barrier H."""
    if knocked_now(kind, S, H):
        return barrier_price(kind, S, K, H, T, r, q, sigma)
    Hs = bgk_barrier(H, sigma, kind in UP_KINDS, dt)
    if knocked_now(kind, S, Hs):
        # Between H and the shifted barrier: price at a barrier a hair away.
        Hs = S * (1.0 + 1e-9) if kind in UP_KINDS else S * (1.0 - 1e-9)
    return barrier_price(kind, S, K, Hs, T, r, q, sigma)


def _abcd_vec(S, K, H, T, r, q, sigma, phi, eta):
    b = r - q
    mu = (b - 0.5 * sigma * sigma) / (sigma * sigma)
    sT = sigma * np.sqrt(T)
    x1 = np.log(S / K) / sT + (1 + mu) * sT
    x2 = np.log(S / H) / sT + (1 + mu) * sT
    y1 = np.log(H * H / (S * K)) / sT + (1 + mu) * sT
    y2 = np.log(H / S) / sT + (1 + mu) * sT
    fs = S * np.exp((b - r) * T)
    fk = K * np.exp(-r * T)
    hs1 = (H / S) ** (2 * (mu + 1))
    hs0 = (H / S) ** (2 * mu)
    N = _ncdf_vec
    A = phi * fs * N(phi * x1) - phi * fk * N(phi * x1 - phi * sT)
    B = phi * fs * N(phi * x2) - phi * fk * N(phi * x2 - phi * sT)
    C = phi * fs * hs1 * N(eta * y1) - phi * fk * hs0 * N(eta * y1 - eta * sT)
    D = phi * fs * hs1 * N(eta * y2) - phi * fk * hs0 * N(eta * y2 - eta * sT)
    return A, B, C, D


def barrier_price_vec(kinds: Sequence[str], S: Any, K: Any, H: Any, T: Any,
                      r: Any, q: Any, sigma: Any, daily: bool = True,
                      dt: float = DAY) -> np.ndarray:
    """Vectorised barrier values for a book (one row per note).

    Same answers as the scalar barrier_price(_daily) (tested to 1e-12);
    rows whose spot is through the barrier or whose T ≤ 0 fall back to the
    scalar path (rare by construction)."""
    m = len(kinds)
    arr = [np.broadcast_to(np.asarray(x, dtype=float), (m,)).copy()
           for x in (S, K, H, T, r, q, sigma)]
    S, K, H, T, r, q, sig = arr
    kinds = list(kinds)
    out = np.zeros(m)
    up = np.array([k in UP_KINDS for k in kinds])
    Hx = H.copy()
    if daily:
        Hx = H * np.exp(np.where(up, 1.0, -1.0) * BGK_BETA * sig * math.sqrt(dt))
    through = np.where(up, S >= Hx, S <= Hx)
    slow = through | (T <= 0) | (sig <= 0)
    for kind in BARRIER_KINDS:
        sel = np.array([k == kind for k in kinds]) & ~slow
        if not sel.any():
            continue
        phi, eta = {"dip": (-1.0, 1.0), "dop": (-1.0, 1.0),
                    "uoc": (1.0, -1.0), "doc": (1.0, 1.0)}[kind]
        A, B, C, D = _abcd_vec(S[sel], K[sel], Hx[sel], T[sel], r[sel], q[sel],
                               sig[sel], phi, eta)
        k, h = K[sel], Hx[sel]
        if kind == "dip":
            v = np.where(k > h, B - C + D, A)
        elif kind == "dop":
            v = np.where(k > h, A - B + C - D, 0.0)
        elif kind == "uoc":
            v = np.where(k < h, A - B + C - D, 0.0)
        else:
            v = np.where(k >= h, A - C, B - D)
        out[sel] = v
    for i in np.nonzero(slow)[0]:
        f = barrier_price_daily if daily else barrier_price
        args = (kinds[i], S[i], K[i], H[i], T[i], r[i], q[i], sig[i])
        out[i] = f(*args, dt) if daily else f(*args)
    return out


def barrier_greeks(kind: str, S: float, K: float, H: float, T: float, r: float,
                   q: float, sigma: float, daily: bool = True) -> dict[str, float]:
    """Price, Δ, Γ (central differences, 0.1% of S) and vega per vol point."""
    f = barrier_price_daily if daily else barrier_price
    h = max(1e-4, 1e-3 * S)
    v0 = f(kind, S, K, H, T, r, q, sigma)
    up = f(kind, S + h, K, H, T, r, q, sigma)
    dn = f(kind, max(1e-9, S - h), K, H, T, r, q, sigma)
    vu = f(kind, S, K, H, T, r, q, sigma + 0.01)
    return {"price": v0, "delta": (up - dn) / (2 * h),
            "gamma": (up - 2 * v0 + dn) / (h * h), "vega": vu - v0}


# ════════════════════════════════════════════════════════════════════════════
# Autocallables — Monte Carlo on observation dates (§26.2)
# ════════════════════════════════════════════════════════════════════════════

def mc_seed(symbol: str, day: int) -> int:
    """``seed = hash(symbol, day)`` — sha256, stable across processes (the
    builtin hash() is salted per process and would break replays)."""
    digest = hashlib.sha256(f"autocall:{symbol}:{int(day)}".encode()).digest()
    return int.from_bytes(digest[:8], "little")


def mc_normals(symbol: str, day: int, n_dates: int,
               n_paths: int = STRUCT_MC_PATHS) -> np.ndarray:
    """(n_paths, n_dates) standard normals, antithetic (the second half is
    the negated first), drawn from seed(symbol, day)."""
    half = max(1, int(n_paths) // 2)
    rng = np.random.default_rng(mc_seed(symbol, day))
    z = rng.standard_normal((half, max(0, int(n_dates))))
    return np.vstack([z, -z])


def autocall_pv(S_paths: np.ndarray, S0: float, times: Sequence[float],
                terms: Mapping[str, Any], r: float, spread: float = 0.0,
                missed: int = 0, final_index: int | None = None) -> np.ndarray:
    """Present value per path (per $1,000) of the REMAINING observations.

    ``S_paths`` (paths × dates): the underlying at each remaining date;
    ``times``: years from now to each date; ``missed``: coupons already
    missed (memory); the LAST column is maturity (unless ``final_index``).
    Discount at ``r + spread``."""
    S_paths = np.atleast_2d(np.asarray(S_paths, dtype=float))
    n, m = S_paths.shape
    a = float(terms.get("autocall", 1.0)) * S0
    cb = float(terms.get("coupon_barrier", terms.get("autocall", 1.0))) * S0
    ki = float(terms.get("ki", 0.0)) * S0
    cpn = float(terms.get("coupon", 0.0))
    memory = bool(terms.get("memory", True))
    last = m - 1 if final_index is None else int(final_index)
    alive = np.ones(n, dtype=bool)
    miss = np.full(n, float(missed))
    pv = np.zeros(n)
    for j in range(m):
        df = math.exp(-(r + spread) * max(0.0, float(times[j])))
        s = S_paths[:, j]
        ok = alive & (s >= cb)
        pay = np.where(ok, cpn * ((miss + 1.0) if memory else 1.0), 0.0)
        miss = np.where(alive & ~ok, miss + 1.0, np.where(ok, 0.0, miss))
        pv += pay * df
        if j < last:
            called = alive & (s >= a)
            pv += np.where(called, NOTIONAL * df, 0.0)
            alive &= ~called
        else:
            prin = np.where(s >= ki, NOTIONAL, NOTIONAL * s / S0)
            pv += np.where(alive, prin * df, 0.0)
            alive[:] = False
            break
    return pv


def autocall_path_payments(path: Sequence[float], S0: float,
                           terms: Mapping[str, Any]) -> list[dict[str, float]]:
    """The deterministic payments of one hand path (per $1,000): one entry
    per observation reached, {date, coupon, principal, called, ki}."""
    out: list[dict[str, float]] = []
    a = float(terms.get("autocall", 1.0)) * S0
    cb = float(terms.get("coupon_barrier", terms.get("autocall", 1.0))) * S0
    ki = float(terms.get("ki", 0.0)) * S0
    cpn = float(terms.get("coupon", 0.0))
    memory = bool(terms.get("memory", True))
    miss = 0
    for j, s in enumerate(path):
        last = j == len(path) - 1
        rec = {"date": j + 1, "coupon": 0.0, "principal": 0.0, "called": 0.0,
               "ki": 0.0}
        if s >= cb:
            rec["coupon"] = cpn * ((miss + 1) if memory else 1)
            miss = 0
        else:
            miss += 1
        if not last and s >= a:
            rec["principal"] = NOTIONAL
            rec["called"] = 1.0
            out.append(rec)
            break
        if last:
            if s >= ki:
                rec["principal"] = NOTIONAL
            else:
                rec["principal"] = NOTIONAL * s / S0
                rec["ki"] = 1.0
        out.append(rec)
    return out


def simulate_paths(S: float, times: Sequence[float], r: float, q: float,
                   sigma: float, Z: np.ndarray) -> np.ndarray:
    """Exact GBM at the dates: ``ln S_{j+1} = ln S_j + (r − q − σ²/2)Δ_j +
    σ√Δ_j Z``. ``Z`` may have more columns than dates (the leading ones are
    used)."""
    t = np.asarray(times, dtype=float)
    dts = np.diff(np.concatenate([[0.0], np.maximum(t, 0.0)]))
    Zm = Z[:, :len(t)]
    inc = (r - q - 0.5 * sigma * sigma) * dts + sigma * np.sqrt(dts) * Zm
    return float(S) * np.exp(np.cumsum(inc, axis=1))


def autocall_value(S: float, S0: float, times: Sequence[float],
                   terms: Mapping[str, Any], r: float, q: float, sigma: float,
                   Z: np.ndarray, spread: float = 0.0,
                   missed: int = 0) -> dict[str, Any]:
    """Monte Carlo value per $1,000 of the remaining schedule.

    Returns {value, stderr, call_prob (per non-final date), ki_prob}."""
    times = [float(t) for t in times]
    if not times:
        return {"value": 0.0, "stderr": 0.0, "call_prob": [], "ki_prob": 0.0}
    paths = simulate_paths(S, times, r, q, sigma, Z)
    pv = autocall_pv(paths, S0, times, terms, r, spread, missed)
    # Probabilities (diagnostics, the §26.2 table).
    a = float(terms.get("autocall", 1.0)) * S0
    alive = np.ones(paths.shape[0], dtype=bool)
    probs = []
    for j in range(len(times) - 1):
        called = alive & (paths[:, j] >= a)
        probs.append(float(called.mean()))
        alive &= ~called
    ki = float(terms.get("ki", 0.0)) * S0
    ki_prob = float((alive & (paths[:, -1] < ki)).mean())
    n = len(pv)
    return {"value": float(pv.mean()),
            "stderr": float(pv.std(ddof=0) / math.sqrt(n)) if n else 0.0,
            "call_prob": probs, "ki_prob": ki_prob}


# ════════════════════════════════════════════════════════════════════════════
# Capital-protected note — zero + calls (§26.2)
# ════════════════════════════════════════════════════════════════════════════

def cpn_call_per_1000(S: float, S0: float, T: float, r: float, q: float,
                      sigma: float, cap: float | None = None) -> float:
    """(1,000/S0) × [C(S, S0) − C(S, cap·S0)] — the ATM call (call spread
    with a cap) per $1,000 of notional."""
    c = vanilla(S, S0, T, r, q, sigma, True)
    if cap is not None and cap > 1.0:
        c -= vanilla(S, cap * S0, T, r, q, sigma, True)
    return NOTIONAL / S0 * c


def cpn_decompose(r: float, s_bank: float, T: float, sigma: float,
                  protection: float = 1.0, margin: float = 0.0, q: float = 0.0,
                  cap: float | None = None, S0: float = 100.0) -> dict[str, float]:
    """zero, call (per 1,000), fair participation p* and the participation
    offered at issuer margin m: ``p = (1,000(1 − m) − zero) / call``."""
    zero = NOTIONAL * protection * math.exp(-(r + s_bank) * T)
    call = cpn_call_per_1000(S0, S0, T, r, q, sigma, cap)
    p_fair = (NOTIONAL - zero) / call if call > 0 else 0.0
    p = (NOTIONAL * (1.0 - margin) - zero) / call if call > 0 else 0.0
    return {"zero": zero, "call": call, "p_fair": p_fair, "p": p,
            "value": zero + p * call}


def cpn_value(S: float, S0: float, T: float, r: float, q: float, sigma: float,
              protection: float, participation: float, spread: float,
              cap: float | None = None) -> float:
    """Value per $1,000: the protected amount discounted at ``r + spread``
    (the issuer's own zero-coupon bond) + p calls (§26.2's decomposition:
    the call leg is valued risk-free, as the worked example does)."""
    T = max(0.0, T)
    zero = NOTIONAL * protection * math.exp(-(r + spread) * T)
    if T <= 0:
        up = max(0.0, S / S0 - 1.0)
        if cap is not None and cap > 1.0:
            up = min(up, cap - 1.0)
        return NOTIONAL * (protection + participation * up)
    return zero + participation * cpn_call_per_1000(S, S0, T, r, q, sigma, cap)


# ════════════════════════════════════════════════════════════════════════════
# Own credit (§26.2 last paragraph)
# ════════════════════════════════════════════════════════════════════════════

def issuer_spread_bp(ratio: float | None, buffer_ratio: float,
                     base_bp: float = NOTE_SPREAD_BASE_BP,
                     stress_bp: float = NOTE_SPREAD_STRESS_BP) -> float:
    """``s_bank = 80 + 400 × max(0, 1 − ratio / buffer_ratio)`` (bp).
    An unknown / infinite ratio (an all-cash bank) is unstressed."""
    if ratio is None or not math.isfinite(float(ratio)) or buffer_ratio <= 0:
        return float(base_bp)
    return float(base_bp) + float(stress_bp) * max(0.0, 1.0 - float(ratio) / buffer_ratio)


# ════════════════════════════════════════════════════════════════════════════
# Terms, bounds and the spec
# ════════════════════════════════════════════════════════════════════════════

def _f(x: Any, name: str) -> float:
    if isinstance(x, bool):
        raise NoteBoundsError(f"{name} must be a number")
    try:
        v = float(x)
    except (TypeError, ValueError):
        raise NoteBoundsError(f"{name} must be a number") from None
    if not math.isfinite(v):
        raise NoteBoundsError(f"{name} must be finite")
    return v


def merged_bounds(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULT_BOUNDS)
    out.update({k: v for k, v in (raw or {}).items() if k in DEFAULT_BOUNDS})
    return out


def normalise_terms(template: str, terms: Mapping[str, Any]) -> dict[str, Any]:
    """Fill defaults and type-check a template's terms (no bounds yet)."""
    t = dict(terms or {})
    if template == "barrier":
        kind = str(t.get("kind", "dip"))
        if kind not in BARRIER_KINDS:
            raise NoteBoundsError(f"barrier kind must be one of {list(BARRIER_KINDS)}")
        out = {"kind": kind,
               "strike": _f(t.get("strike", 1.0), "strike"),
               "barrier": _f(t.get("barrier", 0.8 if kind != "uoc" else 1.2), "barrier"),
               "days": int(_f(t.get("days", 20), "days")),
               "ratio": int(_f(t.get("ratio", DEFAULT_RATIO), "ratio"))}
        if out["ratio"] < 1:
            raise NoteBoundsError("ratio must be >= 1")
        return out
    if template == "autocall":
        obs = t.get("obs_days") or [3, 6, 9, 12, 15]
        if not isinstance(obs, (list, tuple)) or not obs:
            raise NoteBoundsError("obs_days must be a non-empty list")
        days = [int(_f(d, "obs_days")) for d in obs]
        if any(d <= 0 for d in days) or sorted(set(days)) != days:
            raise NoteBoundsError("obs_days must be increasing positive day counts")
        return {"obs_days": days,
                "autocall": _f(t.get("autocall", 1.0), "autocall"),
                "coupon": _f(t.get("coupon", 0.0), "coupon"),
                "coupon_barrier": _f(t.get("coupon_barrier", t.get("autocall", 1.0)),
                                     "coupon_barrier"),
                "ki": _f(t.get("ki", 0.9), "ki"),
                "memory": bool(t.get("memory", True)),
                "days": days[-1]}
    if template == "cpn":
        cap = t.get("cap")
        return {"protection": _f(t.get("protection", 1.0), "protection"),
                "days": int(_f(t.get("days", 30), "days")),
                "cap": None if cap is None else _f(cap, "cap"),
                **({"participation": _f(t["participation"], "participation")}
                   if "participation" in t else {})}
    raise NoteBoundsError(f"unknown template {template!r} (one of {list(TEMPLATES)})")


def check_bounds(template: str, underlying: str, terms: Mapping[str, Any],
                 margin: float, bounds: Mapping[str, Any]) -> None:
    """Raise NoteBoundsError naming the first bound the terms break."""
    b = merged_bounds(bounds)
    if template not in b["templates"]:
        raise NoteBoundsError(f"template {template!r} not allowed this week "
                              f"(allowed: {', '.join(b['templates'])})")
    if underlying not in b["underlyings"]:
        raise NoteBoundsError(f"underlying {underlying!r} not allowed "
                              f"(allowed: {', '.join(b['underlyings'])})")
    days = int(terms.get("days", 0))
    if days < 1 or days > int(b["max_days"]):
        raise NoteBoundsError(f"tenor {days} days outside [1, {int(b['max_days'])}]")
    mb = float(b["min_barrier"])
    if template == "barrier":
        if terms["kind"] != "uoc" and terms["barrier"] < mb - 1e-12:
            raise NoteBoundsError(f"down barrier {terms['barrier']:.2f} × S0 below "
                                  f"the {mb:.2f} minimum")
        if terms["kind"] == "uoc" and terms["barrier"] <= 1.0:
            raise NoteBoundsError("an up-and-out barrier must be above S0")
        if terms["kind"] in ("dip", "dop", "doc") and terms["barrier"] >= 1.0:
            raise NoteBoundsError("a down barrier must be below S0")
        if terms["strike"] <= 0:
            raise NoteBoundsError("strike must be > 0")
    if template == "autocall":
        if terms["ki"] < mb - 1e-12:
            raise NoteBoundsError(f"knock-in {terms['ki']:.2f} × S0 below the "
                                  f"{mb:.2f} minimum")
        if terms["coupon"] < 0:
            raise NoteBoundsError("coupon must be >= 0")
    if template == "cpn":
        if not 0.0 < terms["protection"] <= 1.0:
            raise NoteBoundsError("protection must be in (0, 1]")
        if terms.get("cap") is not None and terms["cap"] <= 1.0:
            raise NoteBoundsError("cap must be above 1")
    mx = float(b["max_issuer_margin"])
    if not -1e-12 <= margin <= mx + 1e-12:
        raise NoteBoundsError(f"issuer margin {margin:.2%} outside [0, {mx:.2%}]")


def note_symbol(bank: str, n: int) -> str:
    """``SN_<BANK>_<n>`` (e.g. SN_ROCKET_BANK_1)."""
    return f"SN_{str(bank).upper()}_{int(n)}"


def unit_value(template: str, terms: Mapping[str, Any]) -> float:
    """Cash per quoted point: the ratio (warrant) or 10 (a note per 100)."""
    if template == "barrier":
        return float(terms.get("ratio", DEFAULT_RATIO))
    return NOTE_MULTIPLIER


def note_spec(symbol: str, *, template: str, underlying: str, issuer: str,
              s0: float, issue_day: int, maturity_day: int,
              terms: Mapping[str, Any], estimated_value: float,
              issue_price: float, issuer_margin: float, fund_bp: float,
              units: int, seq: int, tick_size: float = 0.01) -> Any:
    """The InstrumentSpec of a note (§26.1)."""
    from plugins.instruments.spec import InstrumentSpec
    label = {"barrier": f"{terms.get('kind', '').upper()} warrant",
             "autocall": "autocallable note", "cpn": "capital-protected note"}[template]
    return InstrumentSpec(
        symbol, f"{issuer} {label} on {underlying}", "note",
        multiplier=unit_value(template, terms), tick_size=tick_size,
        # No expiry_day: the venue's generic expiry would cash-settle at the
        # mark; the structured engine pays the template's redemption instead.
        settlement="cash_t0", margin_model="none", underlying=underlying,
        params={"template": template, "issuer": issuer, "s0": round(float(s0), 6),
                "issue_day": int(issue_day), "maturity_day": int(maturity_day),
                "terms": dict(terms), "estimated_value": round(float(estimated_value), 6),
                "issue_price": round(float(issue_price), 6),
                "issuer_margin": round(float(issuer_margin), 8),
                "fund_bp": float(fund_bp), "units": int(units), "seq": int(seq),
                "no_grant": True})


def validate_params(spec: Any) -> None:
    """spec.validate hook for asset_class "note"."""
    p = spec.params
    unknown = sorted(set(p) - PARAM_KEYS)
    if unknown:
        raise ValueError(f"{spec.symbol}: unknown note params {unknown}")
    if p.get("template") not in TEMPLATES:
        raise ValueError(f"{spec.symbol}: template must be one of {list(TEMPLATES)}")
    if not p.get("issuer"):
        raise ValueError(f"{spec.symbol}: a note needs its issuer")
    if not spec.underlying:
        raise ValueError(f"{spec.symbol}: a note needs an underlying")
    if spec.settlement != "cash_t0" or spec.is_margin_settled:
        raise ValueError(f"{spec.symbol}: a note is a fully paid cash instrument")
    try:
        s0 = float(p["s0"])
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"{spec.symbol}: params['s0'] required") from None
    if not s0 > 0:
        raise ValueError(f"{spec.symbol}: s0 must be > 0")
    if not isinstance(p.get("terms"), dict):
        raise ValueError(f"{spec.symbol}: params['terms'] must be an object")


def handles(spec: Any) -> bool:
    return getattr(spec, "asset_class", None) == "note"


def validate_block(raw: Any, where: str) -> dict[str, Any]:
    """The scenario's `structured` block (§26.10): bounds, retail_capital,
    preissue. Raises ValueError on a malformed block."""
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: structured must be an object")
    allowed = {"bounds", "retail_capital", "preissue", "retail_coefs"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"{where}: unknown structured key(s) {sorted(unknown)}")
    bounds = raw.get("bounds") or {}
    if not isinstance(bounds, dict):
        raise ValueError(f"{where}: structured.bounds must be an object")
    bad = set(bounds) - set(DEFAULT_BOUNDS)
    if bad:
        raise ValueError(f"{where}: unknown structured.bounds key(s) {sorted(bad)}")
    for t in bounds.get("templates") or []:
        if t not in TEMPLATES:
            raise ValueError(f"{where}: structured.bounds.templates: unknown {t!r}")
    for k in ("max_days", "min_barrier", "max_issuer_margin",
              "max_issue_equity_mult", "max_outstanding_equity_mult"):
        if k in bounds:
            v = bounds[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
                raise ValueError(f"{where}: structured.bounds.{k} must be a number >= 0")
    rc = raw.get("retail_capital", 0)
    if isinstance(rc, bool) or not isinstance(rc, (int, float)) or rc < 0:
        raise ValueError(f"{where}: structured.retail_capital must be a number >= 0")
    pre = raw.get("preissue") or []
    if not isinstance(pre, list):
        raise ValueError(f"{where}: structured.preissue must be a list")
    for i, e in enumerate(pre):
        here = f"{where}: structured.preissue[{i}]"
        if not isinstance(e, dict):
            raise ValueError(f"{here} must be an object")
        if e.get("template") not in TEMPLATES:
            raise ValueError(f"{here}.template must be one of {list(TEMPLATES)}")
        if not e.get("bank") or not e.get("underlying"):
            raise ValueError(f"{here} needs bank and underlying")
        try:
            normalise_terms(e["template"], e.get("terms") or {})
        except NoteBoundsError as exc:
            raise ValueError(f"{here}.terms: {exc}") from None
        w = e.get("window")
        if w is not None and (not isinstance(w, list) or len(w) != 2
                              or int(w[0]) >= int(w[1])):
            raise ValueError(f"{here}.window must be [open, close] ticks")
        if int(e.get("units", 0) or 0) <= 0:
            raise ValueError(f"{here}.units must be > 0")
    return json_copy(raw)


# ════════════════════════════════════════════════════════════════════════════
# Retail demand on headline terms (§26.3)
# ════════════════════════════════════════════════════════════════════════════

#: Headline → demand fraction coefficients (scenario structured.retail_coefs).
RETAIL_COEFS: dict[str, float] = {
    "autocall": 0.20,     # annualised coupon at which a buyer goes all in
    "cpn": 0.60,          # participation at which a buyer goes all in
    "barrier": 10.0,      # leverage (S·|Δ|/price) at which a buyer goes all in
}


def headline(sheet: Mapping[str, Any]) -> float:
    """The one number a retail buyer reads off a term sheet (§26.3): the
    annualised coupon (autocall), the participation (cpn) or the leverage
    (warrant). Never the estimated value."""
    t = sheet.get("terms") or {}
    tmpl = sheet.get("template")
    if tmpl == "autocall":
        obs = list(t.get("obs_days") or [])
        days = float(obs[-1]) if obs else 1.0
        per_year = len(obs) / max(1e-9, days / TRADING_DAYS)
        return float(t.get("coupon", 0.0)) / NOTIONAL * per_year
    if tmpl == "cpn":
        return float(t.get("participation", 0.0))
    if tmpl == "barrier":
        return float(sheet.get("leverage", 0.0))
    return 0.0


def retail_units(sheet: Mapping[str, Any], capital: float, mult: float = 1.0,
                 coefs: Mapping[str, float] | None = None) -> int:
    """Units a retail buyer with `capital` subscribes for: a demand fraction
    min(1, headline / coef) × the retail_demand multiplier, over the issue
    price × the unit value."""
    c = dict(RETAIL_COEFS)
    c.update({k: float(v) for k, v in (coefs or {}).items() if k in RETAIL_COEFS})
    tmpl = str(sheet.get("template", ""))
    coef = c.get(tmpl)
    if not coef:
        return 0
    frac = max(0.0, min(1.0, headline(sheet) / coef)) * max(0.0, float(mult))
    price = float(sheet.get("issue_price") or 0.0) * float(sheet.get("unit_value") or 1.0)
    if price <= 0:
        return 0
    return max(0, int(frac * float(capital) // price))


def json_copy(x: Any) -> Any:
    import json
    return json.loads(json.dumps(x))
