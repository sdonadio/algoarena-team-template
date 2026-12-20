"""ABS/CLO deal: collateral pool, sequential waterfall, triggers, rating migration.

Milestone M13, §13.2 of docs/MULTI_ASSET_IMPLEMENTATION.md. Pure math: no
I/O, no registry, no exchange state. Discounting is supplied by the caller as
``df(t_years) -> float``.

Per-period order of operations (one period = one month):

1. **Defaults.** ``annual_default = base (2%) × default_multiplier``; monthly
   probability ``p = 1 − (1 − annual)^(1/12)``; defaults drawn as
   ``rng.binomial(performing_loans, p)`` (``rng=None`` → expected value
   ``loans × p``, used for deterministic projection/pricing). Loans are equal
   sized, so the defaulted balance is ``n_def / loans × pool_balance``.
2. **Loss and recovery.** Net loss ``(1 − 40%) × defaulted`` is written off
   equity → B → A immediately; the 40% recovery is queued and arrives as
   principal collections 3 periods later. ``cumulative_loss`` is the running
   net loss in currency; ``cumulative_loss_pct`` divides by original pool.
3. **Collections** on the surviving balance: interest ``B·7.5%/12``,
   scheduled principal (level-payment annuity over the remaining months),
   prepayment ``(B − SP) · prepay_smm``, plus recoveries now due.
4. **Interest waterfall:** fee (0.5%/yr on the beginning pool balance) →
   A interest → B interest → residual interest to equity. While
   ``cumulative_loss_pct > oc_trigger`` (5%), the cash that would pay B
   interest is diverted to A principal (OC test), level-checked each period.
   Shortfalls are recorded, not carried forward.
5. **Principal waterfall:** principal collections (+ any diverted amount)
   100% to A until zero, then B, then equity; anything left after every
   balance is zero goes to equity as excess.
6. **Ratings** migrate on ``cumulative_loss_pct`` (see :func:`rating_migration`).

Cash conservation holds exactly: ``cash_in = interest + SP + PP + recoveries``
equals ``fee + Σ interest paid + Σ principal paid + equity residual``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Callable, Mapping, Optional, Sequence

import numpy as np

from plugins.instruments.mbs import annuity_factor

DiscountFn = Callable[[float], float]

BASE_ANNUAL_DEFAULT = 0.02
RECOVERY_RATE = 0.40
RECOVERY_LAG = 3
EQUITY_YIELD = 0.15

#: Placeholder spread-by-rating table (bp) for :func:`tranche_price`. The
#: plan names ``spread(rating)`` but gives no numbers; scenario params or the
#: credit curve (M10) are expected to override these at integration.
RATING_SPREAD_BP: dict[str, float] = {
    "AAA": 80.0, "AA": 110.0, "A": 150.0, "BBB": 250.0,
    "BB": 450.0, "B": 700.0, "CCC": 1200.0,
}

#: Rating migration thresholds on cumulative net loss (fraction of original
#: pool): (tranche role, threshold, new rating), applied in order.
B_DOWNGRADES = ((0.06, "B"), (0.03, "BB"))
A_DOWNGRADES = ((0.08, "AA"),)


@dataclass(frozen=True)
class Tranche:
    """One liability tranche. ``face`` is original, ``balance`` current."""

    name: str
    rating: str
    face: float
    balance: float
    coupon: float
    is_equity: bool = False
    written_off: float = 0.0

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("tranche name is required")
        if not (self.face > 0 and math.isfinite(self.face)):
            raise ValueError(f"tranche face must be positive, got {self.face}")
        if not (-1e-9 <= self.balance <= self.face * (1 + 1e-12) + 1e-9):
            raise ValueError(f"tranche balance must be in [0, face], got {self.balance}")
        if self.coupon < 0:
            raise ValueError(f"tranche coupon must be non-negative, got {self.coupon}")

    @property
    def factor(self) -> float:
        """Current balance over original face."""
        return max(self.balance, 0.0) / self.face


@dataclass(frozen=True)
class Deal:
    """A single-pool, three-tranche (A/B/E) amortising-loan deal.

    ``tranches`` must be ordered senior → junior with the equity tranche last.
    ``pending_recoveries`` holds ``(due_period, amount)`` pairs.
    """

    name: str
    pool_balance: float
    original_balance: float
    tranches: tuple[Tranche, ...]
    pool_coupon: float = 0.075
    remaining_months: int = 60
    loan_count: float = 300
    cumulative_loss: float = 0.0
    fees_rate: float = 0.005
    oc_trigger: float = 0.05
    recovery_rate: float = RECOVERY_RATE
    recovery_lag: int = RECOVERY_LAG
    base_annual_default: float = BASE_ANNUAL_DEFAULT
    period: int = 0
    pending_recoveries: tuple[tuple[int, float], ...] = ()

    def __post_init__(self) -> None:
        if self.original_balance <= 0 or self.pool_balance < 0:
            raise ValueError("pool balances must be positive")
        if self.pool_balance > self.original_balance * (1 + 1e-12):
            raise ValueError("pool_balance above original_balance")
        if self.remaining_months < 0 or int(self.remaining_months) != self.remaining_months:
            raise ValueError("remaining_months must be a non-negative int")
        if self.loan_count < 0:
            raise ValueError("loan_count must be non-negative")
        if not self.tranches:
            raise ValueError("a deal needs at least one tranche")
        names = [t.name for t in self.tranches]
        if len(set(names)) != len(names):
            raise ValueError(f"duplicate tranche names: {names}")
        if sum(t.is_equity for t in self.tranches) > 1 or (
                any(t.is_equity for t in self.tranches) and not self.tranches[-1].is_equity):
            raise ValueError("at most one equity tranche, and it must be last")
        for v, nm in ((self.fees_rate, "fees_rate"), (self.oc_trigger, "oc_trigger"),
                      (self.recovery_rate, "recovery_rate"),
                      (self.base_annual_default, "base_annual_default")):
            if not (0.0 <= v <= 1.0):
                raise ValueError(f"{nm} must be in [0, 1], got {v}")
        if self.recovery_lag < 0:
            raise ValueError("recovery_lag must be non-negative")

    @property
    def cumulative_loss_pct(self) -> float:
        """Cumulative net loss as a fraction of the original pool."""
        return self.cumulative_loss / self.original_balance

    @property
    def tranche_map(self) -> dict[str, Tranche]:
        """Tranches keyed by name."""
        return {t.name: t for t in self.tranches}

    @property
    def is_finished(self) -> bool:
        """True once the pool is retired and no recovery is outstanding."""
        return (self.pool_balance <= 0 or self.remaining_months == 0) and not self.pending_recoveries


def make_deal1(collateral: float = 30_000_000.0, name: str = "DEAL1") -> Deal:
    """The §13.2 reference deal: $30M, 7.5%, 60 months; A 70% / B 20% / E 10%."""
    if collateral <= 0:
        raise ValueError("collateral must be positive")
    tr = (
        Tranche(f"{name}_A", "AAA", 0.70 * collateral, 0.70 * collateral, 0.050),
        Tranche(f"{name}_B", "BBB", 0.20 * collateral, 0.20 * collateral, 0.070),
        Tranche(f"{name}_E", "NR", 0.10 * collateral, 0.10 * collateral, 0.0, is_equity=True),
    )
    return Deal(name=name, pool_balance=collateral, original_balance=collateral, tranches=tr)


@dataclass(frozen=True)
class WaterfallRecord:
    """Full allocation table of one period (the ``WATERFALL`` payload)."""

    period: int
    pool_balance_start: float
    pool_balance_end: float
    defaults_count: float
    defaulted_balance: float
    loss: float
    recovery_scheduled: float
    recovery_received: float
    interest_collections: float
    scheduled_principal: float
    prepayment: float
    cash_in: float
    fee: float
    interest_due: dict[str, float]
    interest_paid: dict[str, float]
    interest_shortfall: dict[str, float]
    diverted_to_senior: float
    principal_paid: dict[str, float]
    writeoffs: dict[str, float]
    equity_residual: float
    cash_out: float
    trigger_active: bool
    cumulative_loss_pct: float
    balances: dict[str, float]
    factors: dict[str, float]
    ratings: dict[str, str]
    cash_to_tranche: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        """Plain-dict form for a wire message."""
        return {k: (dict(v) if isinstance(v, dict) else v) for k, v in self.__dict__.items()}


def _monthly_default_prob(annual: float) -> float:
    annual = min(max(annual, 0.0), 1.0)
    return 1.0 - (1.0 - annual) ** (1.0 / 12.0)


def run_period(deal: Deal, rng: Optional[np.random.Generator],
               default_multiplier: float = 1.0,
               prepay_smm: float = 0.0) -> tuple[Deal, WaterfallRecord]:
    """Run one waterfall period. Returns ``(new_deal, record)``; ``deal`` is untouched.

    Args:
        deal: current deal state.
        rng: seeded ``numpy.random.Generator`` for the binomial default draw;
            ``None`` uses the expected default count (deterministic).
        default_multiplier: credit-cycle multiplier on the 2% base annual rate.
        prepay_smm: single monthly prepayment rate on the surviving balance.
    """
    if default_multiplier < 0 or not math.isfinite(default_multiplier):
        raise ValueError(f"default_multiplier must be non-negative, got {default_multiplier}")
    if not (0.0 <= prepay_smm <= 1.0):
        raise ValueError(f"prepay_smm must be in [0, 1], got {prepay_smm}")

    period = deal.period + 1
    b0 = deal.pool_balance
    n = deal.remaining_months
    loans = deal.loan_count
    active = b0 > 0 and n > 0 and loans > 0

    # 1. Defaults -----------------------------------------------------------
    p = _monthly_default_prob(deal.base_annual_default * default_multiplier)
    if active:
        if rng is None:
            n_def = loans * p
        else:
            n_def = float(rng.binomial(int(round(loans)), p))
        defaulted = b0 * n_def / loans
    else:
        n_def, defaulted = 0.0, 0.0
    loss = (1.0 - deal.recovery_rate) * defaulted
    recovery_sched = deal.recovery_rate * defaulted

    # 2. Write off E → B → A (junior first) ----------------------------------
    balances = {t.name: t.balance for t in deal.tranches}
    writeoffs = {t.name: 0.0 for t in deal.tranches}
    remaining_loss = loss
    for t in reversed(deal.tranches):
        w = min(remaining_loss, balances[t.name])
        writeoffs[t.name] = w
        balances[t.name] -= w
        remaining_loss -= w
    cum_loss = deal.cumulative_loss + loss
    cum_pct = cum_loss / deal.original_balance

    # 3. Collections on the surviving balance --------------------------------
    b1 = b0 - defaulted
    r_m = deal.pool_coupon / 12.0
    if active and b1 > 0:
        interest = b1 * r_m
        if n == 1:
            sp = b1
        else:
            sp = b1 * annuity_factor(r_m, n) - interest
        sp = min(max(sp, 0.0), b1)
        pp = (b1 - sp) * prepay_smm
    else:
        interest = sp = pp = 0.0
    b_end = b1 - sp - pp
    if b_end < 1e-9:
        b_end = 0.0

    pending = list(deal.pending_recoveries)
    if recovery_sched > 0:
        pending.append((period + deal.recovery_lag, recovery_sched))
    rec_received = sum(a for due, a in pending if due <= period)
    pending = [(due, a) for due, a in pending if due > period]

    cash_in = interest + sp + pp + rec_received

    # 4. Interest waterfall ---------------------------------------------------
    trigger = cum_pct > deal.oc_trigger
    avail_int = interest
    fee_due = deal.fees_rate / 12.0 * b0
    fee = min(fee_due, avail_int)
    avail_int -= fee
    int_due = {t.name: (0.0 if t.is_equity else balances[t.name] * t.coupon / 12.0)
               for t in deal.tranches}
    int_paid = {t.name: 0.0 for t in deal.tranches}
    shortfall = {t.name: 0.0 for t in deal.tranches}
    shortfall["fee"] = fee_due - fee
    diverted = 0.0
    debt = [t for t in deal.tranches if not t.is_equity]
    senior = debt[0].name if debt else None
    for t in debt:
        pay = min(int_due[t.name], avail_int)
        avail_int -= pay
        shortfall[t.name] = int_due[t.name] - pay
        if trigger and t.name != senior:
            diverted += pay          # OC test: junior interest → senior principal
        else:
            int_paid[t.name] = pay
    residual_interest = avail_int

    # 5. Principal waterfall --------------------------------------------------
    avail_prin = sp + pp + rec_received
    prin_paid = {t.name: 0.0 for t in deal.tranches}
    if senior is not None and diverted > 0:
        pay = min(diverted, balances[senior])
        prin_paid[senior] += pay
        balances[senior] -= pay
        avail_prin += diverted - pay  # any excess joins the principal pot
    for t in deal.tranches:
        pay = min(avail_prin, balances[t.name])
        prin_paid[t.name] += pay
        balances[t.name] -= pay
        avail_prin -= pay
    excess_principal = avail_prin

    eq = deal.tranches[-1] if deal.tranches[-1].is_equity else None
    equity_residual = residual_interest + excess_principal
    if eq is not None:
        int_paid[eq.name] = residual_interest
    cash_out = fee + sum(int_paid[t.name] for t in debt) + sum(prin_paid.values()) \
        + equity_residual  # with no equity tranche the residual is released cash

    new_tranches = tuple(
        replace(t, balance=max(balances[t.name], 0.0),
                written_off=t.written_off + writeoffs[t.name])
        for t in deal.tranches)
    new_deal = replace(
        deal, pool_balance=b_end, remaining_months=max(n - 1, 0) if active else n,
        loan_count=max(loans - n_def, 0.0), cumulative_loss=cum_loss,
        period=period, pending_recoveries=tuple(pending), tranches=new_tranches)
    ratings = rating_migration(new_deal)
    new_deal = replace(new_deal, tranches=tuple(
        replace(t, rating=ratings[t.name]) for t in new_deal.tranches))

    cash_to = {t.name: int_paid[t.name] + prin_paid[t.name] for t in deal.tranches}
    if eq is not None:
        cash_to[eq.name] = equity_residual + prin_paid[eq.name]

    rec = WaterfallRecord(
        period=period, pool_balance_start=b0, pool_balance_end=b_end,
        defaults_count=n_def, defaulted_balance=defaulted, loss=loss,
        recovery_scheduled=recovery_sched, recovery_received=rec_received,
        interest_collections=interest, scheduled_principal=sp, prepayment=pp,
        cash_in=cash_in, fee=fee, interest_due=int_due, interest_paid=int_paid,
        interest_shortfall=shortfall, diverted_to_senior=diverted,
        principal_paid=prin_paid, writeoffs=writeoffs, equity_residual=equity_residual,
        cash_out=cash_out, trigger_active=trigger, cumulative_loss_pct=cum_pct,
        balances={t.name: t.balance for t in new_deal.tranches},
        factors={t.name: t.factor for t in new_deal.tranches},
        ratings=ratings, cash_to_tranche=cash_to)
    return new_deal, rec


def rating_migration(deal: Deal) -> dict[str, str]:
    """Ratings implied by cumulative net loss (§13.2).

    Equity is unrated (``"NR"``). The first debt tranche (A) drops AAA → AA at
    ≥ 8%; the second (B) drops BBB → BB at ≥ 3% and → B at ≥ 6%. Ratings
    never improve: a tranche already rated worse keeps its rating.
    """
    order = ["AAA", "AA", "A", "BBB", "BB", "B", "CCC", "CC", "C", "D"]

    def worse(cur: str, new: Optional[str]) -> str:
        if new is None or cur not in order or new not in order:
            return cur
        return new if order.index(new) > order.index(cur) else cur

    loss = deal.cumulative_loss_pct
    out: dict[str, str] = {}
    debt_idx = 0
    for t in deal.tranches:
        if t.is_equity:
            out[t.name] = "NR"
            continue
        table = A_DOWNGRADES if debt_idx == 0 else B_DOWNGRADES if debt_idx == 1 else ()
        target = next((r for thr, r in table if loss >= thr), None)
        out[t.name] = worse(t.rating, target)
        debt_idx += 1
    return out


def project_deal(deal: Deal, periods: Optional[int] = None, default_multiplier: float = 1.0,
                 prepay_smm: float = 0.0) -> dict[str, list[float]]:
    """Deterministic (expected-default) projection of cash to each tranche per period.

    Runs :func:`run_period` with ``rng=None`` until the deal finishes (or
    ``periods``), returning ``{tranche_name: [cash period 1, 2, ...]}``.
    """
    horizon = periods if periods is not None else deal.remaining_months + deal.recovery_lag + 1
    if horizon < 0:
        raise ValueError("periods must be non-negative")
    out: dict[str, list[float]] = {t.name: [] for t in deal.tranches}
    d = deal
    for _ in range(horizon):
        if d.is_finished:
            break
        d, rec = run_period(d, None, default_multiplier, prepay_smm)
        for name in out:
            out[name].append(rec.cash_to_tranche[name])
    return out


def tranche_price(tranche: Tranche, projected_cashflows: Sequence[float],
                  df: Optional[DiscountFn], spread_bp: Optional[float] = None,
                  equity_yield: float = EQUITY_YIELD) -> float:
    """Price per 100 of the tranche's **current** balance.

    Debt: ``Σ cf_i · df(t_i) · exp(−spread · t_i)`` with ``t_i = i/12``;
    ``spread_bp=None`` looks up :data:`RATING_SPREAD_BP` by rating.
    Equity: ``Σ cf_i · (1 + y/12)^(−i)`` at ``equity_yield`` (15%), ``df`` ignored.
    A fully retired tranche prices at 0.
    """
    if tranche.balance <= 0:
        return 0.0
    pv = 0.0
    if tranche.is_equity:
        if equity_yield <= -12:
            raise ValueError("equity_yield too negative")
        for i, cf in enumerate(projected_cashflows, start=1):
            pv += cf * (1.0 + equity_yield / 12.0) ** (-i)
    else:
        if df is None:
            raise ValueError("df is required for a debt tranche")
        if spread_bp is None:
            if tranche.rating not in RATING_SPREAD_BP:
                raise ValueError(f"no spread for rating {tranche.rating!r}")
            spread_bp = RATING_SPREAD_BP[tranche.rating]
        s = spread_bp / 1e4
        for i, cf in enumerate(projected_cashflows, start=1):
            t = i / 12.0
            pv += cf * float(df(t)) * math.exp(-s * t)
    return 100.0 * pv / tranche.balance


def price_deal(deal: Deal, df: DiscountFn, default_multiplier: float = 1.0,
               prepay_smm: float = 0.0,
               spreads_bp: Optional[Mapping[str, float]] = None) -> dict[str, float]:
    """Price every tranche off one deterministic projection: ``{name: price}``."""
    cfs = project_deal(deal, default_multiplier=default_multiplier, prepay_smm=prepay_smm)
    spreads_bp = spreads_bp or {}
    return {t.name: tranche_price(t, cfs[t.name], df, spreads_bp.get(t.name))
            for t in deal.tranches}
