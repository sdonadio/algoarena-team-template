"""
Implied-volatility surface for listed options (multi-asset plan M12 §12.1).

A deliberately small parametric surface: one ATM level per underlying, a
linear skew and a quadratic smile in log-moneyness, and a quadratic term
structure around a 30-trading-day reference expiry::

    x        = ln(K / F)
    atm(T)   = atm × (1 + a·(T − T_ref) + b·(T − T_ref)²),   T_ref = 30/252
    sigma    = atm(T) × (1 + skew·x + convexity·x²)          clamped to [0.05, 3.0]

Pure data + math: no I/O, no engine state. The exchange anchors ``atm`` to
realized vol × (1 + premium) and publishes the surface; pricers only read it.

Units: every vol quantity here is a DECIMAL annualised vol (0.25 = 25 vol
points). ``bump(atm_pts=0.05)`` therefore adds 5 vol points.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any

T_REF: float = 30.0 / 252.0
SIGMA_MIN: float = 0.05
SIGMA_MAX: float = 3.0


def _finite(name: str, value: Any) -> float:
    """Return ``value`` as float, raising ValueError if it is not a finite number."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number, got {value!r}")
    try:
        v = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number, got {value!r}") from exc
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return v


@dataclass(frozen=True)
class VolSurface:
    """Parametric implied-vol surface for one underlying.

    Attributes:
        underlying: Underlying symbol (e.g. ``"NVDA"``).
        atm: ATM vol for the reference expiry T_ref (annualised decimal).
        skew: d(sigma)/d(ln(K/F)) as a fraction of ATM; negative = put skew.
        convexity: Smile curvature (coefficient on ln(K/F)²).
        term: ``(a, b)`` term-structure coefficients around T_ref.
        premium: Variance-risk premium: implied = realized × (1 + premium).
    """

    underlying: str
    atm: float
    skew: float = -0.10
    convexity: float = 0.02
    term: tuple[float, float] = field(default=(0.0, 0.0))
    premium: float = 0.20

    def __post_init__(self) -> None:
        if not isinstance(self.underlying, str) or not self.underlying:
            raise ValueError("underlying must be a non-empty string")
        atm = _finite("atm", self.atm)
        if atm <= 0.0:
            raise ValueError(f"atm must be > 0, got {self.atm!r}")
        try:
            term = tuple(self.term)
        except TypeError as exc:
            raise ValueError(f"term must be a pair (a, b), got {self.term!r}") from exc
        if len(term) != 2:
            raise ValueError(f"term must be a pair (a, b), got {self.term!r}")
        # Frozen dataclass: normalise via object.__setattr__ (JSON lists → tuple).
        object.__setattr__(self, "atm", atm)
        object.__setattr__(self, "skew", _finite("skew", self.skew))
        object.__setattr__(self, "convexity", _finite("convexity", self.convexity))
        object.__setattr__(self, "premium", _finite("premium", self.premium))
        object.__setattr__(self, "term", (_finite("term[0]", term[0]),
                                          _finite("term[1]", term[1])))

    # ── construction ──────────────────────────────────────────────────────
    @classmethod
    def anchored(cls, underlying: str, realized: float, premium: float = 0.20,
                 **kwargs: Any) -> "VolSurface":
        """Build a surface whose ATM is ``realized × (1 + premium)``.

        Args:
            underlying: Underlying symbol.
            realized: Annualised realized vol (decimal), must be > 0.
            premium: Variance-risk premium (default 0.20).
            **kwargs: Forwarded to the constructor (skew, convexity, term).
        """
        realized = _finite("realized", realized)
        premium = _finite("premium", premium)
        if realized <= 0.0:
            raise ValueError(f"realized must be > 0, got {realized!r}")
        return cls(underlying=underlying, atm=realized * (1.0 + premium),
                   premium=premium, **kwargs)

    # ── evaluation ────────────────────────────────────────────────────────
    def atm_for(self, T: float) -> float:
        """ATM vol for expiry ``T`` (years) under the quadratic term rule.

        Not clamped by itself; :meth:`sigma` clamps the final value.
        """
        T = _finite("T", T)
        if T <= 0.0:
            raise ValueError(f"T must be > 0, got {T!r}")
        a, b = self.term
        dt = T - T_REF
        return self.atm * (1.0 + a * dt + b * dt * dt)

    def sigma(self, K: float, F: float, T: float) -> float:
        """Implied vol at strike ``K`` for forward ``F`` and expiry ``T``.

        Returns:
            Annualised decimal vol clamped to [0.05, 3.0].
        """
        K = _finite("K", K)
        F = _finite("F", F)
        if K <= 0.0 or F <= 0.0:
            raise ValueError(f"K and F must be > 0, got K={K!r} F={F!r}")
        x = math.log(K / F)
        s = self.atm_for(T) * (1.0 + self.skew * x + self.convexity * x * x)
        return max(SIGMA_MIN, min(SIGMA_MAX, s))

    # ── transforms ────────────────────────────────────────────────────────
    def bump(self, atm_pts: float = 0.0, skew_pts: float = 0.0,
             atm_mult: float = 1.0) -> "VolSurface":
        """Return a new surface with ATM / skew shifted (self is unchanged).

        Args:
            atm_pts: Additive ATM shift in decimal vol (0.05 = +5 vol points).
            skew_pts: Additive shift to ``skew``.
            atm_mult: Multiplicative ATM factor applied before ``atm_pts``
                (``vol_crush`` uses 0.7, ``vol_spike`` 1.5).

        Raises:
            ValueError: if the resulting ATM is not > 0.
        """
        atm_pts = _finite("atm_pts", atm_pts)
        skew_pts = _finite("skew_pts", skew_pts)
        atm_mult = _finite("atm_mult", atm_mult)
        new_atm = self.atm * atm_mult + atm_pts
        if new_atm <= 0.0:
            raise ValueError(f"bumped atm must be > 0, got {new_atm!r}")
        return replace(self, atm=new_atm, skew=self.skew + skew_pts)

    # ── serialisation ─────────────────────────────────────────────────────
    def to_dict(self) -> dict[str, Any]:
        """JSON-safe dict (``term`` as a 2-list)."""
        return {
            "underlying": self.underlying,
            "atm": self.atm,
            "skew": self.skew,
            "convexity": self.convexity,
            "term": [self.term[0], self.term[1]],
            "premium": self.premium,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "VolSurface":
        """Inverse of :meth:`to_dict`; missing optional keys take defaults."""
        if not isinstance(d, dict):
            raise ValueError(f"from_dict expects a dict, got {type(d).__name__}")
        if "underlying" not in d or "atm" not in d:
            raise ValueError("VolSurface dict needs 'underlying' and 'atm'")
        kwargs: dict[str, Any] = {"underlying": d["underlying"], "atm": d["atm"]}
        for key in ("skew", "convexity", "premium"):
            if key in d:
                kwargs[key] = d[key]
        if "term" in d:
            kwargs["term"] = d["term"]
        return cls(**kwargs)
