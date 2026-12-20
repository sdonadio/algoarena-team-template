"""
span_lite scenario scan for ONE underlying (multi-asset plan M12 §12.4).

Pure function, no engine state: ``exchange/margin.py`` (M8) owns the
portfolio-level wiring, caching (``MARGIN_RECOMPUTE_TICKS``) and the per-
underlying sum; this module only answers "what is the requirement for this
set of positions on underlying U at spot S and vol sigma".

Scan grid (21 scenarios)::

    ΔS ∈ {−3, −2, −1, 0, 1, 2, 3} × price_scan_pct × S
    Δσ ∈ {−vol_scan_pts, 0, +vol_scan_pts}
    loss(s) = Σ_positions [V(S, σ) − V(S + ΔS, σ + Δσ)] × qty × multiplier

with V = option value from ``price_fn`` for options, V = S for equity shares
and futures (so a future contributes −ΔS × qty × multiplier).

Requirement::

    max(0, worst_loss − long_option_value) + min_per_contract × Σ|qty| (options)

Equity shares are OFFSET-ONLY by default (``equity_offset_only=True``): in
each scenario the net share P&L enters as ``min(0, share_loss)``, i.e. shares
may reduce the derivative loss but their own downside is not charged here —
it is already margined by the existing equity leverage/maintenance rules in
``exchange/margin.py``, so charging it again would double count. Without
this, the literal §12.4 formula makes an OTM covered call (long 100 shares +
short 1 call, which is a synthetic short ITM put) require MORE than the naked
call, contradicting §12.10. ``equity_offset_only=False`` gives the literal
formula. Futures are always counted in full (they are margined only here).

``long_option_value`` (Σ V × qty × multiplier over LONG options) is the
"premium already paid" credit: a long option's worst case is losing its
premium, which the holder paid in cash up front, so a long-only option book
needs only the per-contract minimum (§12.10). Pass
``long_option_credit=False`` if the caller's collateral already counts option
marks (the credit would then double count).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Literal, Optional, Sequence

import numpy as np

from plugins.instruments.options import DEFAULT_STEPS, parse_right, price_batch, price_option

Kind = Literal["option", "future", "equity", "cash"]

#: price_fn(position, S, sigma) -> per-unit (per-share) option value.
PriceFn = Callable[["Position", float, float], float]

PRICE_STEPS: tuple[int, ...] = (-3, -2, -1, 0, 1, 2, 3)
SIGMA_FLOOR: float = 0.01


@dataclass(frozen=True)
class Position:
    """One signed position on the scanned underlying.

    Attributes:
        kind: ``"option"``, ``"future"`` or ``"equity"``.
        qty: Signed quantity (contracts or shares); negative = short.
        multiplier: Contract multiplier (100 for options, 1 for shares).
        strike: Option strike (options only).
        right: ``"call"``/``"put"`` (options only).
        T: Years to expiry, > 0 (options only).
        american: Exercise style (options only).
        sigma: Optional per-contract vol (e.g. from the surface at this
            strike); ``None`` → the scan's ``sigma`` argument.
    """

    kind: Kind
    qty: float
    multiplier: float = 1.0
    strike: Optional[float] = None
    right: Optional[str] = None
    T: Optional[float] = None
    american: bool = False
    sigma: Optional[float] = None
    # M25 §25.6: a "cash" position (a convertible) brings its own per-unit
    # value at the base point and at every scan point, repriced on its
    # lattice by the caller: (V0, V(scenario 0), …, V(scenario 20)). It is
    # OFFSET-ONLY, netted with the shares.
    values: Optional[tuple] = None

    def __post_init__(self) -> None:
        if self.kind not in ("option", "future", "equity", "cash"):
            raise ValueError(f"kind must be option|future|equity|cash, got {self.kind!r}")
        if self.kind == "cash" and (self.values is None or len(self.values) != 22):
            raise ValueError("a cash position needs 22 scan values (base + 21)")
        if not math.isfinite(float(self.qty)):
            raise ValueError(f"qty must be finite, got {self.qty!r}")
        if not (math.isfinite(float(self.multiplier)) and self.multiplier > 0):
            raise ValueError(f"multiplier must be > 0, got {self.multiplier!r}")
        if self.kind == "option":
            if self.strike is None or not float(self.strike) > 0:
                raise ValueError(f"option strike must be > 0, got {self.strike!r}")
            if self.T is None or not float(self.T) > 0:
                raise ValueError(f"option T must be > 0, got {self.T!r}")
            parse_right(self.right)
            if self.sigma is not None and not float(self.sigma) > 0:
                raise ValueError(f"option sigma must be > 0, got {self.sigma!r}")


class ModelPricer:
    """Default ``price_fn``: CRR for American, BSM for European (§12.2).

    Callable as ``pricer(position, S, sigma)`` like any ``price_fn``, and
    additionally exposes :meth:`price_many`, which the scan uses to price
    every (position × scenario) column in ONE vectorised call — about 30×
    faster than 22 scalar CRR trees per contract.
    """

    def __init__(self, r: float = 0.045, q: float = 0.0, n: int = DEFAULT_STEPS) -> None:
        if not (math.isfinite(r) and math.isfinite(q)):
            raise ValueError(f"r and q must be finite, got r={r!r} q={q!r}")
        self.r, self.q, self.n = float(r), float(q), int(n)

    def __call__(self, pos: Position, S: float, sigma: float) -> float:
        return price_option(S, float(pos.strike), float(pos.T), self.r, self.q,
                            sigma, str(pos.right), pos.american, self.n)

    def price_many(self, positions: Sequence[Position], S: np.ndarray,
                   sigma: np.ndarray) -> np.ndarray:
        """Price column i = ``positions[i]`` at ``S[i]``, ``sigma[i]``."""
        return price_batch(S, [float(p.strike) for p in positions],
                           [float(p.T) for p in positions], self.r, self.q, sigma,
                           [str(p.right) for p in positions],
                           [bool(p.american) for p in positions], self.n)


def make_price_fn(r: float = 0.045, q: float = 0.0, n: int = DEFAULT_STEPS) -> ModelPricer:
    """Default ``price_fn`` (a :class:`ModelPricer`): CRR if American, else BSM."""
    return ModelPricer(r, q, n)


def scan_scenarios(S: float, price_scan_pct: float = 0.05,
                   vol_scan_pts: float = 0.05) -> list[tuple[float, float]]:
    """The 21 ``(ΔS, Δσ)`` scan points."""
    step = price_scan_pct * S
    return [(k * step, dv) for k in PRICE_STEPS
            for dv in (-vol_scan_pts, 0.0, vol_scan_pts)]


def _scan(positions: Sequence[Position], S: float, sigma: float, price_fn: PriceFn,
          price_scan_pct: float, vol_scan_pts: float, equity_offset_only: bool,
          scenarios: Sequence[tuple[float, float]] | None = None,
          ) -> tuple[list[float], list[float]]:
    """Return (scenario losses, base per-unit value of each option position).

    ``scenarios`` (M23 vix_scan): an explicit ``(ΔS, Δσ)`` list replacing the
    21-point grid; None (every span_lite caller) = the grid, unchanged.
    """
    if not (math.isfinite(S) and S > 0):
        raise ValueError(f"S must be > 0, got {S!r}")
    if not (math.isfinite(sigma) and sigma > 0):
        raise ValueError(f"sigma must be > 0, got {sigma!r}")
    if not (0 <= price_scan_pct < 1 / 3):
        raise ValueError(f"price_scan_pct must be in [0, 1/3), got {price_scan_pct!r}")
    if not (math.isfinite(vol_scan_pts) and vol_scan_pts >= 0):
        raise ValueError(f"vol_scan_pts must be >= 0, got {vol_scan_pts!r}")
    scen = (list(scenarios) if scenarios is not None
            else scan_scenarios(S, price_scan_pct, vol_scan_pts))
    ns = len(scen)
    losses = np.zeros(ns)
    ds = np.array([d for d, _ in scen])
    dv = np.array([v for _, v in scen])
    options = [p for p in positions if p.kind == "option"]
    base: list[float] = []
    if options:
        sig0 = np.array([float(p.sigma) if p.sigma is not None else sigma for p in options])
        # column layout per option: [base, scenario 0 .. scenario ns−1]
        S_cols = np.concatenate([[S], S + ds])
        S_all = np.tile(S_cols, len(options))
        sig_all = np.concatenate(
            [np.concatenate([[s0], np.maximum(SIGMA_FLOOR, s0 + dv)]) for s0 in sig0])
        pos_all = [p for p in options for _ in range(ns + 1)]
        many = getattr(price_fn, "price_many", None)
        if callable(many):
            vals = np.asarray(many(pos_all, S_all, sig_all), dtype=float)
        else:
            vals = np.array([float(price_fn(p, s, v))
                             for p, s, v in zip(pos_all, S_all, sig_all)])
        vals = vals.reshape(len(options), ns + 1)
        size = np.array([float(p.qty) * float(p.multiplier) for p in options])
        losses += ((vals[:, :1] - vals[:, 1:]) * size[:, None]).sum(axis=0)
        base = vals[:, 0].tolist()
    shares = 0.0
    cash_loss = None
    for pos in positions:
        size = float(pos.qty) * float(pos.multiplier)
        if pos.kind == "cash":
            v = np.asarray(pos.values, dtype=float)
            row = (v[0] - v[1:]) * size
            cash_loss = row if cash_loss is None else cash_loss + row
        elif pos.kind == "equity" and equity_offset_only:
            shares += size
        elif pos.kind != "option":      # equity (V = S) or future (V = S × mult)
            losses += -ds * size
    if cash_loss is not None:
        # M25: convertibles and shares together offset the derivatives' loss
        # (convertible arbitrage is charged only on its residual).
        losses += np.minimum(0.0, -ds * shares + cash_loss)
    elif shares:
        losses += np.minimum(0.0, -ds * shares)
    return losses.tolist(), base


def scenario_losses(positions: Sequence[Position], S: float, sigma: float,
                    price_fn: PriceFn, price_scan_pct: float = 0.05,
                    vol_scan_pts: float = 0.05,
                    equity_offset_only: bool = True) -> list[float]:
    """Portfolio loss (positive = loss) in each of the 21 scan scenarios.

    Order matches :func:`scan_scenarios`. ``equity_offset_only``: see the
    module docstring.
    """
    return _scan(positions, S, sigma, price_fn, price_scan_pct, vol_scan_pts,
                 equity_offset_only)[0]


def span_lite_requirement(positions: Sequence[Position], S: float, sigma: float,
                          price_fn: PriceFn, price_scan_pct: float = 0.05,
                          vol_scan_pts: float = 0.05, min_per_contract: float = 5.0,
                          long_option_credit: bool = True,
                          equity_offset_only: bool = True) -> float:
    """span_lite requirement (currency units) for one underlying.

    Args:
        positions: Options, futures and equity shares on this underlying.
        S: Underlying mark.
        sigma: Scan vol for options without a per-position ``sigma``.
        price_fn: ``price_fn(position, S, sigma) -> per-unit value``. If it
            also has ``price_many(positions, S_arr, sigma_arr)`` (as
            :class:`ModelPricer` from :func:`make_price_fn` does) all
            22 × n_options valuations run in one vectorised call.
        price_scan_pct: Price scan step as a fraction of S (default 0.05).
        vol_scan_pts: Vol scan shift in decimal vol (default 0.05).
        min_per_contract: Floor per option contract (default 5.0).
        long_option_credit: Subtract the long-option premium (see module doc).
        equity_offset_only: Shares only offset derivative losses (module doc).

    Returns:
        ``max(0, worst_loss − credit) + min_per_contract × Σ|qty_options|``.
    """
    if not (math.isfinite(min_per_contract) and min_per_contract >= 0):
        raise ValueError(f"min_per_contract must be >= 0, got {min_per_contract!r}")
    positions = list(positions)
    losses, base = _scan(positions, S, sigma, price_fn, price_scan_pct,
                         vol_scan_pts, equity_offset_only)
    worst = max(losses)
    credit = 0.0
    if long_option_credit:
        options = [p for p in positions if p.kind == "option"]
        credit = sum(v * float(p.qty) * float(p.multiplier)
                     for p, v in zip(options, base) if p.qty > 0)
    n_contracts = sum(abs(float(p.qty)) for p in positions if p.kind == "option")
    return max(0.0, worst - credit) + min_per_contract * n_contracts
