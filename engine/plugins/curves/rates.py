"""Zero-coupon yield curve and par-yield bootstrap (multi-asset M10, §10.2).

Pure math, no I/O and no engine state. A :class:`ZeroCurve` maps tenor labels
("3M", "2Y", ...) to continuously-compounded zero rates (decimals, so 4.5% is
``0.045``). Between pillars the zero rate is interpolated linearly in tenor
years; beyond the first/last pillar it is held flat.

Bad inputs raise :class:`ValueError`. The engine must call these through the
usual plugin ``try/except`` (CLAUDE.md, plugin discipline).
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Literal

#: The standard pillar set, label -> tenor in years.
TENORS: dict[str, float] = {"3M": 0.25, "2Y": 2.0, "5Y": 5.0, "10Y": 10.0, "30Y": 30.0}

BumpKind = Literal["parallel", "steepener", "twist"]

_TENOR_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([MmYy])\s*$")


def tenor_years(label: str) -> float:
    """Convert a tenor label such as ``"3M"`` or ``"10Y"`` to years.

    Labels in :data:`TENORS` map to their table value; any other ``<n>M`` or
    ``<n>Y`` label is parsed (months / 12, years as-is).

    Raises:
        ValueError: if the label cannot be parsed or is not positive.
    """
    if label in TENORS:
        return TENORS[label]
    m = _TENOR_RE.match(str(label))
    if not m:
        raise ValueError(f"unparseable tenor label {label!r}")
    n = float(m.group(1))
    years = n / 12.0 if m.group(2).upper() == "M" else n
    if years <= 0:
        raise ValueError(f"tenor must be positive, got {label!r}")
    return years


def _piecewise_linear(x: float, knots: list[tuple[float, float]]) -> float:
    """Linear interpolation through ``knots`` (sorted by x), flat outside."""
    if x <= knots[0][0]:
        return knots[0][1]
    if x >= knots[-1][0]:
        return knots[-1][1]
    for (x0, y0), (x1, y1) in zip(knots, knots[1:]):
        if x0 <= x <= x1:
            if x1 == x0:
                return y1
            w = (x - x0) / (x1 - x0)
            return y0 + w * (y1 - y0)
    return knots[-1][1]  # pragma: no cover - unreachable for sorted knots


@dataclass
class ZeroCurve:
    """A continuously-compounded zero curve for one currency.

    Attributes:
        currency: ISO currency code, e.g. ``"USD"``.
        zeros: tenor label -> continuously-compounded zero rate (decimal).
        day: as-of day index (informational; pricing functions take ``day``
            explicitly and do not read it).
    """

    currency: str
    zeros: dict[str, float]
    day: int = 0
    _pillars: list[tuple[float, float]] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Validate the pillars and cache them sorted by tenor years.

        Raises:
            ValueError: if ``zeros`` is empty, has duplicate tenors, an
                unparseable label, or a non-finite rate.
        """
        if not self.zeros:
            raise ValueError("ZeroCurve needs at least one pillar")
        pillars: dict[float, float] = {}
        for label, rate in self.zeros.items():
            t = tenor_years(label)
            r = float(rate)
            if not math.isfinite(r):
                raise ValueError(f"non-finite zero rate for {label!r}: {rate!r}")
            if t in pillars:
                raise ValueError(f"duplicate tenor {label!r} ({t} years)")
            pillars[t] = r
        self._pillars = sorted(pillars.items())

    # -- core ----------------------------------------------------------------
    def zero(self, t: float) -> float:
        """Continuously-compounded zero rate at ``t`` years.

        Linear in zero rate between pillars, flat beyond either end.

        Raises:
            ValueError: if ``t`` is negative or not finite.
        """
        if not math.isfinite(t) or t < 0:
            raise ValueError(f"t must be a finite non-negative number of years, got {t!r}")
        return _piecewise_linear(t, self._pillars)

    def df(self, t: float) -> float:
        """Discount factor ``exp(-zero(t) * t)``; ``df(0) == 1``.

        Raises:
            ValueError: if ``t`` is negative or not finite.
        """
        return math.exp(-self.zero(t) * t)

    def forward(self, t1: float, t2: float) -> float:
        """Simple (money-market) forward rate between ``t1`` and ``t2`` years:
        ``(df(t1) / df(t2) - 1) / (t2 - t1)``.

        Raises:
            ValueError: if ``t2 <= t1`` or either time is invalid.
        """
        if not t2 > t1:
            raise ValueError(f"forward needs t2 > t1, got t1={t1!r}, t2={t2!r}")
        return (self.df(t1) / self.df(t2) - 1.0) / (t2 - t1)

    # -- scenarios -------------------------------------------------------------
    def bump(self, kind: BumpKind, bp: float) -> "ZeroCurve":
        """Return a new curve with a shape shock applied (this one is unchanged).

        * ``parallel``: every pillar ``+= bp/1e4``.
        * ``steepener``: 2Y ``-bp/2``, 30Y ``+bp/2``, linear in tenor years in
          between; held flat outside [2Y, 30Y] (so 3M moves like 2Y).
        * ``twist``: 3M and 2Y ``+bp/2``, 5Y unchanged, 10Y and 30Y ``-bp/2``;
          linear in tenor years between those knots, flat outside.

        Non-standard pillars are shifted by the same piecewise-linear profile.

        Raises:
            ValueError: on an unknown ``kind`` or non-finite ``bp``.
        """
        if not math.isfinite(bp):
            raise ValueError(f"bp must be finite, got {bp!r}")
        h = bp / 2.0 / 1e4
        if kind == "parallel":
            knots = [(0.0, bp / 1e4)]
        elif kind == "steepener":
            knots = [(2.0, -h), (30.0, h)]
        elif kind == "twist":
            knots = [(0.25, h), (2.0, h), (5.0, 0.0), (10.0, -h), (30.0, -h)]
        else:
            raise ValueError(f"unknown bump kind {kind!r}")
        new = {label: rate + _piecewise_linear(tenor_years(label), knots)
               for label, rate in self.zeros.items()}
        return ZeroCurve(self.currency, new, self.day)

    # -- persistence / wire --------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        """Plain-JSON form ``{"currency", "day", "zeros"}`` (CURVE_UPDATE payload)."""
        return {"currency": self.currency, "day": int(self.day), "zeros": dict(self.zeros)}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ZeroCurve":
        """Inverse of :meth:`to_dict`. ``day`` defaults to 0 when absent.

        Raises:
            ValueError: if required keys are missing or the pillars are invalid.
        """
        try:
            currency = str(raw["currency"])
            zeros = {str(k): float(v) for k, v in dict(raw["zeros"]).items()}
        except (KeyError, TypeError) as exc:
            raise ValueError(f"bad ZeroCurve dict: {exc}") from exc
        return cls(currency, zeros, int(raw.get("day", 0)))


# --------------------------------------------------------------------------
# Bootstrap
# --------------------------------------------------------------------------

def _solve_monotone(fn: Any, lo: float = -0.5, hi: float = 2.0, tol: float = 1e-15) -> float:
    """Bisection root of a continuous function with a sign change on [lo, hi]."""
    flo, fhi = fn(lo), fn(hi)
    if flo == 0:
        return lo
    if fhi == 0:
        return hi
    if (flo > 0) == (fhi > 0):
        raise ValueError("bootstrap: no root in the search interval (implausible yields)")
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        fm = fn(mid)
        if fm == 0 or (hi - lo) < tol:
            return mid
        if (fm > 0) == (flo > 0):
            lo, flo = mid, fm
        else:
            hi = mid
    return 0.5 * (lo + hi)


def par_bond_pv(curve: ZeroCurve, par_yield: float, maturity: float, frequency: int = 2) -> float:
    """PV per 1 of face of a bond paying ``par_yield/frequency`` at
    ``maturity - k/frequency`` (k = 0, 1, ...) and 1 at ``maturity``.

    Equals 1.0 for every coupon tenor of a curve built by
    :func:`bootstrap_from_par`.

    Raises:
        ValueError: if ``maturity * frequency`` is not a positive integer.
    """
    n = maturity * frequency
    if n < 1 or abs(n - round(n)) > 1e-9:
        raise ValueError(f"maturity {maturity} is not a whole number of coupon periods")
    times = [i / frequency for i in range(1, int(round(n)) + 1)]
    c = par_yield / frequency
    return sum(c * curve.df(t) for t in times) + curve.df(times[-1])


def bootstrap_from_par(par_yields: dict[str, float], frequency: int = 2,
                       *, currency: str = "USD", day: int = 0,
                       percent: bool = False) -> ZeroCurve:
    """Build a :class:`ZeroCurve` from par yields.

    * Tenors under one year (e.g. 3M) are money-market zeros:
      ``z = ln(1 + y*T) / T``.
    * Tenors of one year or more are par bonds with ``frequency`` coupons per
      year; ``z(T)`` solves ``sum(y/f * df(t_i)) + df(T) = 1``. The solve is
      self-consistent with the curve's own interpolation (intermediate coupon
      dates that fall between pillars use the interpolated zero including the
      pillar being solved), so every input par bond reprices to exactly par.
    * If ``"2Y"`` is absent but ``"3M"`` and ``"5Y"`` are present, a
      synthetic 2Y pillar ``z(2Y) = z(3M) + 0.6 * (z(5Y) - z(3M))`` is added,
      solved jointly with the 5Y pillar.

    Args:
        par_yields: tenor label -> par yield (decimal, or percent if
            ``percent=True`` - yfinance ``^TNX`` style).
        frequency: coupons per year for the par bonds (default 2).
        currency: curve currency.
        day: as-of day index stamped on the curve.
        percent: interpret inputs as percent (4.25 -> 0.0425).

    Raises:
        ValueError: on empty input, bad tenors, ``frequency < 1``, or yields
            for which no zero rate exists.
    """
    if not par_yields:
        raise ValueError("bootstrap_from_par needs at least one par yield")
    if int(frequency) != frequency or frequency < 1:
        raise ValueError(f"frequency must be a positive integer, got {frequency!r}")
    scale = 0.01 if percent else 1.0
    items = sorted(((tenor_years(k), k, float(v) * scale) for k, v in par_yields.items()))
    synth_2y = "2Y" not in par_yields and "3M" in par_yields and "5Y" in par_yields

    zeros: dict[str, float] = {}
    for t, label, y in items:
        if not math.isfinite(y):
            raise ValueError(f"non-finite par yield for {label!r}")
        if t < 1.0:
            if 1.0 + y * t <= 0:
                raise ValueError(f"par yield {y} for {label!r} gives a non-positive growth factor")
            zeros[label] = math.log(1.0 + y * t) / t
            continue

        add_synth = synth_2y and label == "5Y"

        def residual(z: float, label: str = label, y: float = y, t: float = t,
                     add_synth: bool = add_synth) -> float:
            trial = dict(zeros)
            trial[label] = z
            if add_synth:
                z3 = zeros["3M"]
                trial["2Y"] = z3 + 0.6 * (z - z3)
            return par_bond_pv(ZeroCurve(currency, trial, day), y, t, frequency) - 1.0

        z = _solve_monotone(residual)
        zeros[label] = z
        if add_synth:
            z3 = zeros["3M"]
            zeros["2Y"] = z3 + 0.6 * (z - z3)

    # keep pillar order by tenor for readability of to_dict()
    ordered = dict(sorted(zeros.items(), key=lambda kv: tenor_years(kv[0])))
    return ZeroCurve(currency, ordered, day)
