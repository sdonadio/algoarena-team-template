"""MBS pass-through math (milestone M13, §13.1 of docs/MULTI_ASSET_IMPLEMENTATION.md).

Pure functions only: no I/O, no registry, no exchange state. Discounting is
supplied by the caller as ``df(t_years) -> float`` so this module does not
depend on any particular curve implementation.

Conventions
-----------
* One period is one mortgage month; cash-flow time ``t`` of the i-th projected
  month (1-based) is ``i / 12`` years.
* ``PoolState.age_months`` is the number of months already paid. The month
  being paid next is month ``age_months + 1``, and that is the age fed to the
  PSA ramp (so a brand-new pool's first payment uses the 0.2% CPR of month 1).
* Prices are per 100 of **current** face, quoted on a payment date (accrued
  interest zero). Use :func:`accrued_interest` for the dirty adjustment.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Callable, Optional, Sequence

DiscountFn = Callable[[float], float]

#: Mortgage-rate spread over the 10Y zero used by the refinancing incentive.
MORTGAGE_SPREAD = 0.017
#: Fully seasoned CPR of the 100% PSA benchmark and the ramp length (months).
PSA_SEASONED_CPR = 0.06
PSA_RAMP_MONTHS = 30

_BALANCE_TOL = 1e-9


@dataclass(frozen=True)
class PoolState:
    """State of one pass-through pool at a payment date.

    Attributes:
        face: original face of the pool (e.g. 1,000 per unit).
        balance: current outstanding balance; must equal ``face × factor``.
        factor: ``balance / face``, in [0, 1].
        wac: weighted-average coupon of the underlying mortgages (annual).
        coupon: pass-through coupon paid to holders (annual, ``<= wac``).
        wam_months: remaining term in months.
        age_months: months already paid (loan age).
        psa: prepayment speed in PSA units (100 = benchmark).
        servicing: quoted servicing strip (informational). The cash kept by
            the servicer is always ``I − B·coupon/12`` per §13.1, i.e. it is
            implied by ``wac − coupon``; this field is not used in the math.
    """

    face: float
    balance: float
    factor: float
    wac: float
    coupon: float
    wam_months: int
    age_months: int = 0
    psa: float = 100.0
    servicing: float = 0.0

    def __post_init__(self) -> None:
        if not (self.face > 0 and math.isfinite(self.face)):
            raise ValueError(f"face must be positive, got {self.face}")
        if not (0.0 <= self.balance <= self.face * (1 + _BALANCE_TOL)):
            raise ValueError(f"balance must be in [0, face], got {self.balance}")
        if abs(self.factor - self.balance / self.face) > 1e-9:
            raise ValueError(
                f"factor {self.factor} inconsistent with balance/face "
                f"{self.balance / self.face}")
        if self.wac < 0 or self.coupon < 0:
            raise ValueError("wac and coupon must be non-negative")
        if self.coupon > self.wac + 1e-12:
            raise ValueError(
                f"coupon {self.coupon} above wac {self.wac}: servicing would be negative")
        if int(self.wam_months) != self.wam_months or self.wam_months < 0:
            raise ValueError(f"wam_months must be a non-negative int, got {self.wam_months}")
        if int(self.age_months) != self.age_months or self.age_months < 0:
            raise ValueError(f"age_months must be a non-negative int, got {self.age_months}")
        if self.psa < 0:
            raise ValueError(f"psa must be non-negative, got {self.psa}")

    @classmethod
    def new(cls, face: float, wac: float, coupon: float, wam_months: int,
            age_months: int = 0, psa: float = 100.0, factor: float = 1.0,
            servicing: float = 0.0) -> "PoolState":
        """Build a pool from a factor (the form spec ``params`` carry)."""
        return cls(face=face, balance=face * factor, factor=factor, wac=wac,
                   coupon=coupon, wam_months=int(wam_months),
                   age_months=int(age_months), psa=psa, servicing=servicing)


@dataclass(frozen=True)
class CashFlow:
    """One month of pool cash flows (all in currency of the pool's face).

    ``t_years`` and ``discount`` are filled by :func:`project`; a bare
    :func:`step_month` leaves ``t_years = 1/12`` and ``discount = nan``.
    """

    month: int                    # loan age after this payment
    balance_start: float
    interest_to_pool: float       # I  = B · wac/12
    scheduled_principal: float    # SP = PMT − I
    prepayment: float             # PP = (B − SP) · SMM
    servicing: float              # I − B · coupon/12
    coupon_interest: float        # B · coupon/12
    passthrough_to_holders: float  # coupon_interest + SP + PP
    balance_end: float
    cpr: float
    smm: float
    t_years: float = 1.0 / 12.0
    discount: float = float("nan")

    @property
    def principal(self) -> float:
        """Total principal returned to holders (SP + PP)."""
        return self.scheduled_principal + self.prepayment


# ---------------------------------------------------------------------------
# Prepayment model
# ---------------------------------------------------------------------------

def refinancing_incentive(wac: float, ten_year_zero: float,
                          mortgage_spread: float = MORTGAGE_SPREAD) -> float:
    """Refinancing incentive ``wac − (zero(10) + mortgage_spread)`` (decimal)."""
    for name, v in (("wac", wac), ("ten_year_zero", ten_year_zero),
                    ("mortgage_spread", mortgage_spread)):
        if not math.isfinite(v):
            raise ValueError(f"{name} must be finite, got {v}")
    return wac - (ten_year_zero + mortgage_spread)


def psa_cpr(psa: float, age_months: float) -> float:
    """Base PSA ramp: ``0.06 × min(age/30, 1) × psa/100``."""
    if psa < 0 or age_months < 0:
        raise ValueError("psa and age_months must be non-negative")
    return PSA_SEASONED_CPR * min(age_months / PSA_RAMP_MONTHS, 1.0) * psa / 100.0


def incentive_multiplier(incentive: float) -> float:
    """Incentive multiplier of §13.1.

    ``(1 + 4·max(0, inc)) × max(0.3, 1 − 0.5·max(0, −inc)/0.02)``: speeds up
    linearly in a positive incentive, slows down linearly in a negative one
    (half speed at −200 bp) with a floor of 0.3× (reached at −280 bp).
    """
    if not math.isfinite(incentive):
        raise ValueError(f"incentive must be finite, got {incentive}")
    up = 1.0 + 4.0 * max(0.0, incentive)
    down = max(0.3, 1.0 - 0.5 * max(0.0, -incentive) / 0.02)
    return up * down


def cpr(psa: float, age_months: float, incentive: float) -> float:
    """Annual CPR: PSA ramp × incentive multiplier, capped at 1.0.

    ``age_months`` is the age of the month being paid (1 for the first
    payment of a new pool).
    """
    return min(1.0, psa_cpr(psa, age_months) * incentive_multiplier(incentive))


def smm_from_cpr(cpr_annual: float) -> float:
    """Single monthly mortality ``1 − (1 − CPR)^(1/12)``."""
    if not (0.0 <= cpr_annual <= 1.0):
        raise ValueError(f"cpr must be in [0, 1], got {cpr_annual}")
    return 1.0 - (1.0 - cpr_annual) ** (1.0 / 12.0)


# ---------------------------------------------------------------------------
# Monthly engine
# ---------------------------------------------------------------------------

def _scheduled_payment(balance: float, r_m: float, n: int) -> float:
    if n <= 0 or balance <= 0:
        return 0.0
    return balance * annuity_factor(r_m, n)


def annuity_factor(r: float, n: int) -> float:
    """Level payment per unit balance, ``r / (1 − (1 + r)^−n)``, stable as r → 0."""
    if n <= 0:
        raise ValueError(f"n must be positive, got {n}")
    denom = -math.expm1(-n * math.log1p(r))
    return 1.0 / n if denom == 0.0 else r / denom


def _step_with_cpr(state: PoolState, cpr_annual: float) -> tuple[PoolState, CashFlow]:
    smm = smm_from_cpr(cpr_annual)
    b = state.balance
    n = state.wam_months
    r_m = state.wac / 12.0
    if n <= 0 or b <= 0:
        # Retired pool (or degenerate zero-term pool): nothing flows, state unchanged.
        cf = CashFlow(month=state.age_months, balance_start=b, interest_to_pool=0.0,
                      scheduled_principal=0.0, prepayment=0.0, servicing=0.0,
                      coupon_interest=0.0, passthrough_to_holders=0.0,
                      balance_end=b, cpr=cpr_annual, smm=smm)
        return state, cf
    pmt = _scheduled_payment(b, r_m, n)
    interest = b * r_m
    sp = pmt - interest
    if n == 1:
        sp = b  # last payment retires the balance exactly
    sp = min(max(sp, 0.0), b)
    pp = (b - sp) * smm
    coupon_int = b * state.coupon / 12.0
    servicing = interest - coupon_int
    new_balance = b - sp - pp
    if new_balance < 1e-12 * state.face:
        new_balance = 0.0
    new_state = replace(state, balance=new_balance, factor=new_balance / state.face,
                        wam_months=n - 1, age_months=state.age_months + 1)
    cf = CashFlow(month=state.age_months + 1, balance_start=b, interest_to_pool=interest,
                  scheduled_principal=sp, prepayment=pp, servicing=servicing,
                  coupon_interest=coupon_int,
                  passthrough_to_holders=coupon_int + sp + pp,
                  balance_end=new_balance, cpr=cpr_annual, smm=smm)
    return new_state, cf


def current_cpr(state: PoolState, incentive: float) -> float:
    """CPR the pool pays next month given ``incentive``."""
    return cpr(state.psa, state.age_months + 1, incentive)


def step_month(state: PoolState, incentive: float) -> tuple[PoolState, CashFlow]:
    """Advance the pool one month (§13.1 block). Returns ``(new_state, cash_flow)``.

    The CPR is re-evaluated from the PSA ramp at age ``age_months + 1``.
    A pool with zero balance or zero remaining term returns zero cash flows.
    """
    return _step_with_cpr(state, current_cpr(state, incentive))


def project(state: PoolState, incentive: float, df: Optional[DiscountFn] = None,
            oas_bp: float = 0.0, months: Optional[int] = None) -> list[CashFlow]:
    """Static projection: the current CPR held constant to maturity.

    Each returned :class:`CashFlow` carries ``t_years = i/12`` and, when
    ``df`` is given, ``discount = df(t)·exp(−oas·t)``.
    """
    horizon = state.wam_months if months is None else int(months)
    if horizon < 0:
        raise ValueError(f"months must be non-negative, got {months}")
    horizon = min(horizon, state.wam_months)
    oas = oas_bp / 1e4
    c = current_cpr(state, incentive)
    out: list[CashFlow] = []
    s = state
    for i in range(1, horizon + 1):
        if s.balance <= 0:
            break
        s, cf = _step_with_cpr(s, c)
        t = i / 12.0
        disc = float(df(t)) * math.exp(-oas * t) if df is not None else float("nan")
        out.append(replace(cf, t_years=t, discount=disc))
    return out


def price_cashflows(cashflows: Sequence[CashFlow], current_face: float) -> float:
    """Price per 100 of ``current_face`` from discounted pass-through flows."""
    if current_face <= 0:
        return 0.0
    pv = 0.0
    for cf in cashflows:
        if not math.isfinite(cf.discount):
            raise ValueError("cash flows carry no discount factor; project() with df")
        pv += cf.passthrough_to_holders * cf.discount
    return 100.0 * pv / current_face


def clean_price(state: PoolState, incentive: float, df: DiscountFn, oas_bp: float) -> float:
    """Clean price per 100 of **current** face, static CPR, OAS-adjusted discounting."""
    if df is None:
        raise ValueError("df is required")
    return price_cashflows(project(state, incentive, df, oas_bp), state.balance)


def accrued_interest(state: PoolState, fraction_of_period: float) -> float:
    """Accrued coupon per 100 of current face, ``coupon/12 × fraction × 100``."""
    if not (0.0 <= fraction_of_period <= 1.0):
        raise ValueError(f"fraction_of_period must be in [0, 1], got {fraction_of_period}")
    return 100.0 * state.coupon / 12.0 * fraction_of_period


def wal(cashflows: Sequence[CashFlow]) -> float:
    """Weighted-average life (years): ``Σ t_i · principal_i / Σ principal_i``."""
    total = sum(cf.principal for cf in cashflows)
    if total <= 0:
        return 0.0
    return sum(cf.t_years * cf.principal for cf in cashflows) / total


def bumped_df(df: DiscountFn, bump_bp: float) -> DiscountFn:
    """Parallel continuously-compounded bump: ``df(t)·exp(−bump·t)``."""
    b = bump_bp / 1e4
    return lambda t: df(t) * math.exp(-b * t)


def effective_duration(state: PoolState, df_minus: DiscountFn, df_plus: DiscountFn,
                       incentive_fn: Callable[[float], float], oas_bp: float,
                       bump_bp: float = 25.0, df_base: Optional[DiscountFn] = None) -> float:
    """Effective duration ``(P(−b) − P(+b)) / (2 × P × b)``.

    The CPR model is re-run at each bumped curve: ``incentive_fn(bp)`` returns
    the refinancing incentive when the curve is shifted by ``bp`` basis points
    (``−bump_bp`` for ``df_minus``, ``+bump_bp`` for ``df_plus``, 0 for the base).
    ``P`` is priced on ``df_base`` when given; otherwise the midpoint
    ``(P(−b) + P(+b)) / 2`` is used (the signature in the plan carries no
    base curve).
    """
    if bump_bp <= 0:
        raise ValueError(f"bump_bp must be positive, got {bump_bp}")
    p_minus = clean_price(state, incentive_fn(-bump_bp), df_minus, oas_bp)
    p_plus = clean_price(state, incentive_fn(bump_bp), df_plus, oas_bp)
    if df_base is not None:
        p0 = clean_price(state, incentive_fn(0.0), df_base, oas_bp)
    else:
        p0 = 0.5 * (p_minus + p_plus)
    if p0 <= 0:
        return 0.0
    return (p_minus - p_plus) / (2.0 * p0 * bump_bp / 1e4)


def mark(state: PoolState, df: DiscountFn, ten_year_zero: float, oas_bp: float,
         bump_bp: float = 25.0, mortgage_spread: float = MORTGAGE_SPREAD) -> dict[str, float]:
    """The ``instrument_mark`` payload of §13.1.

    Returns ``{price, factor, wal, eff_duration, cpr, oas_bp, incentive}``.
    The 10Y zero is bumped with the curve when computing effective duration.
    """
    def inc(bp: float) -> float:
        return refinancing_incentive(state.wac, ten_year_zero + bp / 1e4, mortgage_spread)

    incentive = inc(0.0)
    cfs = project(state, incentive, df, oas_bp)
    return {
        "price": price_cashflows(cfs, state.balance),
        "factor": state.factor,
        "wal": wal(cfs),
        "eff_duration": effective_duration(state, bumped_df(df, -bump_bp),
                                           bumped_df(df, bump_bp), inc, oas_bp,
                                           bump_bp=bump_bp, df_base=df),
        "cpr": current_cpr(state, incentive),
        "oas_bp": float(oas_bp),
        "incentive": incentive,
    }
