"""
Interest-rate swap math (multi-asset plan M12 §12.5) — pure functions.

The curve is passed as a callable ``df(t) -> discount factor`` (t in years,
``df(0) = 1``) so this module does not depend on any curve class; the M10
``ZeroCurve`` plugs in as ``curve.df`` (or ``lambda t: exp(-curve.zero(t)*t)``).

All values are PER UNIT NOTIONAL from the point of view of the fixed PAYER
(the swap "buyer": pays fixed, receives float), valued on a float reset date
so the floating leg is worth par minus the final discount factor::

    PV_float = 1 − df(t_n)
    PV_fixed = fixed × Σ_i α_i df(t_i)        α_i = 1 / pay_freq
    mark     = PV_float − PV_fixed

If ``maturity_years × pay_freq`` is not an integer, the schedule is rolled
back from maturity and the first period is a short stub (α_1 < 1/pay_freq).
"""

from __future__ import annotations

import math
from typing import Any, Callable

DiscountCurve = Callable[[float], float]

BP: float = 1e-4


def _num(name: str, value: Any) -> float:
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
    v = _num(name, value)
    if v <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return v


def _freq(pay_freq: Any) -> int:
    if isinstance(pay_freq, bool) or not isinstance(pay_freq, int) or pay_freq < 1:
        raise ValueError(f"pay_freq must be an integer >= 1, got {pay_freq!r}")
    return pay_freq


def _df(curve_df: DiscountCurve, t: float) -> float:
    if not callable(curve_df):
        raise ValueError("curve_df must be a callable df(t) -> float")
    v = _num(f"df({t:g})", curve_df(t))
    if v <= 0.0:
        raise ValueError(f"df({t:g}) must be > 0, got {v!r}")
    return v


def payment_schedule(maturity_years: float, pay_freq: int = 2
                     ) -> list[tuple[float, float]]:
    """Fixed-leg ``(t_i, α_i)`` pairs, rolled back from maturity.

    Returns:
        Ascending list; the last ``t_i`` equals ``maturity_years``.
    """
    maturity = _pos("maturity_years", maturity_years)
    f = _freq(pay_freq)
    n_full = math.floor(maturity * f + 1e-9)
    times = [maturity - k / f for k in range(n_full + 1)]
    times = sorted(t for t in times if t > 1e-9)
    out: list[tuple[float, float]] = []
    prev = 0.0
    for t in times:
        out.append((t, t - prev))
        prev = t
    return out


def annuity(curve_df: DiscountCurve, maturity_years: float, pay_freq: int = 2) -> float:
    """Fixed-leg annuity Σ α_i df(t_i) per unit notional."""
    return sum(a * _df(curve_df, t) for t, a in payment_schedule(maturity_years, pay_freq))


def swap_pv_pay_fixed(curve_df: DiscountCurve, fixed_rate: float,
                      maturity_years: float, pay_freq: int = 2,
                      float_tenor: float = 0.25) -> float:
    """Mark of a pay-fixed swap per unit notional: PV_float − PV_fixed.

    Args:
        curve_df: Discount function df(t).
        fixed_rate: Annual fixed rate (decimal, 0.04 = 4%).
        maturity_years: Remaining life in years (> 0).
        pay_freq: Fixed payments per year (default 2, semi-annual).
        float_tenor: Float reset tenor in years (default 0.25). Validated
            only: on a reset date the float leg is worth ``1 − df(t_n)``
            whatever its tenor, so it does not enter the PV.

    Returns:
        Positive when the payer is in the money (rates above ``fixed_rate``).
    """
    fixed_rate = _num("fixed_rate", fixed_rate)
    _pos("float_tenor", float_tenor)
    pv_float = 1.0 - _df(curve_df, _pos("maturity_years", maturity_years))
    pv_fixed = fixed_rate * annuity(curve_df, maturity_years, pay_freq)
    return pv_float - pv_fixed


def par_rate(curve_df: DiscountCurve, maturity_years: float, pay_freq: int = 2) -> float:
    """Fixed rate that makes a new swap worth 0: ``(1 − df(t_n)) / annuity``."""
    pv_float = 1.0 - _df(curve_df, _pos("maturity_years", maturity_years))
    return pv_float / annuity(curve_df, maturity_years, pay_freq)


def swap_dv01(curve_df_minus: DiscountCurve, curve_df_plus: DiscountCurve,
              fixed_rate: float, maturity_years: float, pay_freq: int = 2,
              float_tenor: float = 0.25) -> float:
    """Central-difference DV01 per unit notional, §12.5 sign convention.

    ``dv01 = (mark(curve −1bp) − mark(curve +1bp)) / 2`` — the value change
    for a 1bp FALL in rates. A pay-fixed swap gains when rates rise, so its
    dv01 is NEGATIVE, with magnitude ≈ annuity × 1bp.

    Args:
        curve_df_minus: The curve shifted down 1bp (see :func:`shift_curve`).
        curve_df_plus: The curve shifted up 1bp.
    """
    m_minus = swap_pv_pay_fixed(curve_df_minus, fixed_rate, maturity_years,
                                pay_freq, float_tenor)
    m_plus = swap_pv_pay_fixed(curve_df_plus, fixed_rate, maturity_years,
                               pay_freq, float_tenor)
    return 0.5 * (m_minus - m_plus)


def float_reset_payment(notional: float, libor_fix: float, fixed_rate: float,
                        alpha: float) -> float:
    """Net 3M coupon to the fixed PAYER: ``notional × (L − R) × α``.

    Positive → the payer receives cash; negative → the payer pays.
    ``notional`` is signed (a short = receive-fixed position flips the sign).
    """
    return (_num("notional", notional) * (_num("libor_fix", libor_fix)
            - _num("fixed_rate", fixed_rate)) * _pos("alpha", alpha))


# ── curve helpers (for callers without the M10 ZeroCurve) ─────────────────

def flat_curve(rate: float) -> DiscountCurve:
    """Continuously-compounded flat curve ``df(t) = exp(−rate·t)``."""
    rate = _num("rate", rate)
    return lambda t: math.exp(-rate * t)


def shift_curve(curve_df: DiscountCurve, bp: float) -> DiscountCurve:
    """Parallel shift of the continuously-compounded zero curve by ``bp`` basis points."""
    if not callable(curve_df):
        raise ValueError("curve_df must be a callable df(t) -> float")
    shift = _num("bp", bp) * BP
    return lambda t: curve_df(t) * math.exp(-shift * t)


# ════════════════════════════════════════════════════════════════════════════
# Listed swaps (engine integration, M12 §12.5)
# ════════════════════════════════════════════════════════════════════════════
#
# A listed IRS trades on the CLOB in RATE: price = fixed rate × 100 (4.40 =
# 4.40%), tick 0.0025 (¼ bp). One unit of position is NOTIONAL_UNIT (100,000)
# of notional; the buyer PAYS fixed. Because a pay-fixed swap at R is worth
# exactly (par − R) × annuity per unit notional, the spec's `multiplier` is
# the dollar value of one PRICE point (1% of rate) on one unit:
#
#     multiplier = NOTIONAL_UNIT × annuity / 100
#
# so the futures machinery — position_value = (mark − avg) × qty × multiplier,
# variation margin, expiry — values the swap exactly. The venue's swap engine
# refreshes the multiplier (the annuity) before every variation settlement.

NOTIONAL_UNIT: float = 100_000.0
SWAP_TICK: float = 0.0025
SWAP_PARAM_KEYS: frozenset[str] = frozenset({
    "fixed_rate", "float_tenor", "pay_freq", "maturity_day", "maturity_years",
    "notional_unit", "settle_every_ticks", "expiry_tick", "dv01", "gate"})

#: The two default contracts (symbol → tenor in years).
DEFAULT_SWAPS: dict[str, float] = {"IRS_5Y": 5.0, "IRS_10Y": 10.0}


def validate_params(spec: Any) -> None:
    """Raise ValueError if a swap spec is inconsistent (spec.validate hook)."""
    p = spec.params
    unknown = sorted(set(p) - SWAP_PARAM_KEYS)
    if unknown:
        raise ValueError(f"{spec.symbol}: unknown swap params {unknown}")
    if not spec.is_margin_settled:
        raise ValueError(f"{spec.symbol}: a swap settles by variation_margin")
    if "fixed_rate" in p:
        _num("fixed_rate", p["fixed_rate"])
    _pos("float_tenor", p.get("float_tenor", 0.25))
    _freq(p.get("pay_freq", 2))
    if p.get("maturity_day") is None and p.get("maturity_years") is None:
        raise ValueError(f"{spec.symbol}: a swap needs maturity_day or maturity_years")
    if p.get("maturity_day") is not None and int(p["maturity_day"]) < 1:
        raise ValueError(f"{spec.symbol}: maturity_day must be >= 1")
    if p.get("maturity_years") is not None:
        _pos("maturity_years", p["maturity_years"])
    _pos("notional_unit", p.get("notional_unit", NOTIONAL_UNIT))
    for key in ("settle_every_ticks", "expiry_tick"):
        if p.get(key) is not None and int(p[key]) < 1:
            raise ValueError(f"{spec.symbol}: {key} must be >= 1")


def is_swap(spec: Any) -> bool:
    """True for a listed-swap spec."""
    return spec is not None and getattr(spec, "asset_class", None) == "swap"


def swap_spec(symbol: str, maturity_years: float, *, fixed_rate: float = 0.0,
              float_tenor: float = 0.25, pay_freq: int = 2,
              maturity_day: int | None = None, multiplier: float | None = None,
              settle_every_ticks: int | None = None,
              expiry_tick: int | None = None) -> Any:
    """The InstrumentSpec of a listed pay-fixed IRS (no registration)."""
    from plugins.instruments.spec import InstrumentSpec
    maturity_years = _pos("maturity_years", maturity_years)
    if maturity_day is None:
        maturity_day = int(round(maturity_years * 252))
    params: dict[str, Any] = {
        "fixed_rate": float(fixed_rate), "float_tenor": float(float_tenor),
        "pay_freq": int(pay_freq), "maturity_day": int(maturity_day),
        "notional_unit": NOTIONAL_UNIT}
    if settle_every_ticks is not None:
        params["settle_every_ticks"] = int(settle_every_ticks)
    if expiry_tick is not None:
        params["expiry_tick"] = int(expiry_tick)
    if multiplier is None:
        multiplier = NOTIONAL_UNIT * annuity(flat_curve(0.045), maturity_years,
                                             int(pay_freq)) / 100.0
    return InstrumentSpec(
        symbol, f"{maturity_years:g}Y USD interest-rate swap (pay fixed)", "swap",
        multiplier=float(multiplier), tick_size=SWAP_TICK,
        settlement="variation_margin", margin_model="dv01_based",
        underlying="USD", expiry_day=int(maturity_day), params=params)


def spec_from_entry(entry: dict[str, Any], ticks_per_day: int) -> Any:
    """A swap spec from a scenario `instruments` entry ({symbol, class: swap, …})."""
    sym = str(entry["symbol"])
    md = entry.get("maturity_day")
    years = entry.get("maturity_years")
    if years is None:
        if md is None:
            years = DEFAULT_SWAPS.get(sym)
            if years is None:
                raise ValueError(f"{sym}: a swap entry needs maturity_day or maturity_years")
        else:
            years = int(md) / 252.0
    settle = entry.get("settle_every_ticks", max(1, int(ticks_per_day)))
    return swap_spec(sym, float(years), fixed_rate=float(entry.get("fixed_rate", 0.0)),
                     float_tenor=float(entry.get("float_tenor", 0.25)),
                     pay_freq=int(entry.get("pay_freq", 2)),
                     maturity_day=int(md) if md is not None else None,
                     settle_every_ticks=int(settle),
                     expiry_tick=entry.get("expiry_tick"))
