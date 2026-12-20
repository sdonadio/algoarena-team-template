"""
plugins/instruments/linkers.py — inflation-linked bonds and the CPI (M24,
docs/MULTI_ASSET_IMPLEMENTATION.md §24.7).

`TIPS10Y` is an M10 bond (class ``bond``, ``params["linker"] = True``,
gated by ``funding_enabled``) whose principal is indexed to a CPI. The
inflation state lives on the shared MarketState (``market_state.inflation``,
an :class:`InflationState`), filled from the scenario's
``funding.inflation`` block.

    real zero        z_real(T) = z_nominal(T) − b(T)        Fisher, no risk premium / convexity
    index ratio      IR(t) = CPI_ref(t) / CPI0;  CPI_ref accretes daily at b(0.25)/252,
                     reset to each print
    real clean price P_real: the §10.3 bond formula on z_real (real coupon, semi-annual)
    invoice cash     (P_real + AI_real) × IR × face/100 × qty    (the buyer pays accrued)
    coupon           real_coupon/2 × IR × face per bond
    maturity         face × max(1, IR)                           deflation floor on principal
    breakeven        BE = y(UST10Y) − y_real(TIPS10Y)

A print (``cpi_print`` with the optional ``cpi_mom`` / ``surprise_bp``):
``CPI_new = CPI × (1 + expected_mom + surprise_bp/1e4)`` (or ``cpi_mom``
directly), ``CPI_ref`` resets to it and the breakevens move by
``Δb(T) = surprise_bp × e^{−T/5}`` bp (the short end most). Stated
simplifications (§IV.4): no publication lag, no interpolated reference CPI.

The §24.7 worked example is the test oracle (tests/test_tips.py): UST10Y
98.409663 / 4.448757%, TIPS10Y 97.881912 / 2.111064%, breakeven 233.77 bp,
invoice 102.776008 at IR 1.05, coupon 9.84375, DV01 0.792541 / 0.930945,
hedge 1.1746; CPI 320 → 321.60, IR 1.05 → 1.05525, Δb 4.06 / 20.11 bp.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import plugins.instruments.bonds as bonds
from plugins.curves.rates import _piecewise_linear, tenor_years
from plugins.instruments.spec import InstrumentSpec

GATE = "funding_enabled"
DEFAULT_CPI = 320.0
DEFAULT_BREAKEVEN = 0.023          # 2.30% flat
DEFAULT_EXPECTED_MOM = 0.002       # 0.20% per print
DEFAULT_PERIOD_DAYS = 5            # a print every 5 days
SURPRISE_DECAY_YEARS = 5.0         # Δb(T) = surprise × e^{−T/5}
FACE = 1_000.0
TICK = 0.03125

#: symbol → (name, real coupon, years, first coupon day relative to listing).
LINKERS: dict[str, tuple[str, float, int, int]] = {
    "TIPS10Y": ("US TIPS 10Y", 0.01875, 10, 6),
}
COLORS: dict[str, str] = {"TIPS10Y": "#fda4af"}
#: Keys of the scenario's funding.inflation block.
BLOCK_KEYS: frozenset[str] = frozenset({"cpi", "breakeven", "expected_mom",
                                        "period_days"})


# ---------------------------------------------------------------------------
# The inflation state
# ---------------------------------------------------------------------------

@dataclass
class InflationState:
    """{cpi, cpi_ref, breakeven, expected_mom, period_days} plus the print
    history (market_state.inflation)."""

    cpi: float = DEFAULT_CPI
    cpi_ref: float = DEFAULT_CPI
    breakeven: dict[str, float] = field(default_factory=lambda: {"10Y": DEFAULT_BREAKEVEN})
    expected_mom: float = DEFAULT_EXPECTED_MOM
    period_days: int = DEFAULT_PERIOD_DAYS
    day: int = 0                                  # last day CPI_ref accreted
    prints: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def from_block(cls, raw: dict[str, Any] | None, day: int = 0) -> "InflationState":
        raw = raw or {}
        cpi = float(raw.get("cpi", DEFAULT_CPI))
        be = raw.get("breakeven", DEFAULT_BREAKEVEN)
        if isinstance(be, (int, float)):
            be = {"10Y": float(be)}
        return cls(cpi=cpi, cpi_ref=cpi,
                   breakeven={str(k): float(v) for k, v in dict(be).items()},
                   expected_mom=float(raw.get("expected_mom", DEFAULT_EXPECTED_MOM)),
                   period_days=int(raw.get("period_days", DEFAULT_PERIOD_DAYS)),
                   day=int(day))

    def b(self, t: float) -> float:
        """The breakeven inflation rate at `t` years (linear, flat outside)."""
        return breakeven_at(self.breakeven, t)

    def accrete(self, day: int) -> None:
        """Accrete CPI_ref to `day` at b(0.25)/252 per day."""
        n = int(day) - int(self.day)
        if n <= 0:
            return
        self.cpi_ref = accrete(self.cpi_ref, self.b(0.25), n)
        self.day = int(day)

    def to_dict(self) -> dict[str, Any]:
        return {"cpi": round(self.cpi, 8), "cpi_ref": round(self.cpi_ref, 8),
                "breakeven": {k: round(v, 10) for k, v in self.breakeven.items()},
                "expected_mom": self.expected_mom, "period_days": self.period_days,
                "day": int(self.day), "prints": [dict(p) for p in self.prints[-50:]]}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "InflationState":
        return cls(cpi=float(raw["cpi"]), cpi_ref=float(raw.get("cpi_ref", raw["cpi"])),
                   breakeven={str(k): float(v) for k, v in (raw.get("breakeven") or {}).items()}
                   or {"10Y": DEFAULT_BREAKEVEN},
                   expected_mom=float(raw.get("expected_mom", DEFAULT_EXPECTED_MOM)),
                   period_days=int(raw.get("period_days", DEFAULT_PERIOD_DAYS)),
                   day=int(raw.get("day", 0)),
                   prints=[dict(p) for p in raw.get("prints") or []])


def breakeven_at(pillars: dict[str, float], t: float) -> float:
    """Piecewise-linear breakeven in tenor years, flat beyond the ends."""
    if not pillars:
        return DEFAULT_BREAKEVEN
    knots = sorted((tenor_years(k), float(v)) for k, v in pillars.items())
    return _piecewise_linear(float(t), knots)


def accrete(cpi_ref: float, b_short: float, days: int = 1) -> float:
    """CPI_ref × (1 + b(0.25)/252)^days."""
    return float(cpi_ref) * (1.0 + float(b_short) / bonds.DAYS_PER_YEAR) ** int(days)


def index_ratio(cpi_ref: float, cpi0: float) -> float:
    """IR = CPI_ref / CPI0."""
    return float(cpi_ref) / float(cpi0)


def surprise_shift_bp(surprise_bp: float, t: float) -> float:
    """Δb(T) in bp: surprise × e^{−T/5}."""
    return float(surprise_bp) * math.exp(-float(t) / SURPRISE_DECAY_YEARS)


def new_cpi(cpi: float, expected_mom: float, surprise_bp: float = 0.0,
            cpi_mom: float | None = None) -> float:
    """CPI × (1 + expected_mom + surprise/1e4), or CPI × (1 + cpi_mom)."""
    mom = float(cpi_mom) if cpi_mom is not None else float(expected_mom) + float(surprise_bp) / 1e4
    return float(cpi) * (1.0 + mom)


def apply_print(state: InflationState, *, surprise_bp: float | None = None,
                cpi_mom: float | None = None, day: int | None = None,
                tick: int | None = None) -> dict[str, Any]:
    """A CPI print: the new CPI, CPI_ref reset to it, breakevens moved by
    Δb(T) at each pillar. Returns the print record."""
    before = state.cpi
    s_bp = 0.0 if surprise_bp is None else float(surprise_bp)
    if cpi_mom is not None and surprise_bp is None:
        # A direct month-on-month print: the surprise is its gap to expected.
        s_bp = (float(cpi_mom) - state.expected_mom) * 1e4
    state.cpi = new_cpi(before, state.expected_mom, s_bp if cpi_mom is None else 0.0,
                        cpi_mom)
    ratio_move = state.cpi / state.cpi_ref if state.cpi_ref else 1.0
    state.cpi_ref = state.cpi
    for k in list(state.breakeven):
        state.breakeven[k] = state.breakeven[k] + surprise_shift_bp(s_bp, tenor_years(k)) / 1e4
    if day is not None:
        state.day = int(day)
    rec = {"cpi_before": round(before, 6), "cpi": round(state.cpi, 6),
           "surprise_bp": round(s_bp, 6), "ref_move": round(ratio_move, 10),
           "day": None if day is None else int(day),
           "tick": None if tick is None else int(tick)}
    state.prints.append(rec)
    return rec


# ---------------------------------------------------------------------------
# The real curve and the linker's marks
# ---------------------------------------------------------------------------

class RealCurve:
    """z_real(T) = z_nominal(T) − b(T) (Fisher without risk premium)."""

    def __init__(self, nominal: Any, pillars: dict[str, float]) -> None:
        self.nominal = nominal
        self.pillars = dict(pillars)

    def zero(self, t: float) -> float:
        return float(self.nominal.zero(t)) - breakeven_at(self.pillars, t)

    def df(self, t: float) -> float:
        return math.exp(-self.zero(t) * t)


def is_linker(spec: InstrumentSpec | None) -> bool:
    """True for an inflation-linked bond spec."""
    return bool(spec is not None and spec.asset_class == "bond"
                and spec.params.get("linker"))


def tips_spec(symbol: str, listing_day: int, cpi0: float) -> InstrumentSpec:
    """A §24.7 linker, seasoned like M10's UST10Y (first coupon `first` days
    after listing, `years` × 252 after that)."""
    name, coupon, years, first = LINKERS[symbol]
    maturity = int(listing_day) + first + years * bonds.DAYS_PER_YEAR
    return InstrumentSpec(
        symbol, name, "bond", currency="USD", multiplier=FACE / 100.0,
        tick_size=TICK, lot_size=1, settlement="cash_t0", margin_model="none",
        params={"coupon": coupon, "frequency": 2, "maturity_day": maturity,
                "issue_day": int(listing_day), "face": FACE,
                "day_count": "ACT/252", "rating": "GOVT", "curve": "USD",
                "linker": True, "cpi0": round(float(cpi0), 8), "gate": GATE})


def state_of(ms: Any) -> InflationState | None:
    """The MarketState's inflation state (None outside a funding week)."""
    st = getattr(ms, "inflation", None) if ms is not None else None
    return st if isinstance(st, InflationState) else None


def ir_of(spec: InstrumentSpec, ms: Any = None) -> float:
    """The live index ratio of a linker (1.0 when there is no state)."""
    st = state_of(ms if ms is not None else _market())
    if st is None:
        return 1.0
    return index_ratio(st.cpi_ref, float(spec.params.get("cpi0") or st.cpi_ref))


def linker_mark(curve: Any, pillars: dict[str, float], coupon: float, day: int,
                maturity_day: int, ir: float, frequency: int = 2) -> dict[str, float]:
    """The real bond_mark plus the linker keys: real_yield, real_dv01 (per
    100, real), clean_real, invoice (per 100 nominal: (P + AI) × IR); `dv01`
    is real_dv01 × IR (what the DV01 limit counts, §24.7)."""
    ncd = bonds.next_coupon_after(day, maturity_day, frequency)
    real = bonds.bond_mark(RealCurve(curve, pillars), 0.0, coupon, frequency, day,
                           maturity_day, ncd, "ACT/252")
    out = dict(real)
    out["real_yield"] = real["yield"]
    out["real_dv01"] = real["dv01"]
    out["clean_real"] = real["clean"]
    out["index_ratio"] = float(ir)
    out["invoice"] = (real["clean"] + real["accrued"]) * float(ir)
    out["dv01"] = real["dv01"] * float(ir)
    out["next_coupon_day"] = float(ncd)
    return out


def analytics(spec: InstrumentSpec, ms: Any, day: int | None = None
              ) -> dict[str, float] | None:
    """The linker's instrument_mark on the live curve and inflation state
    (None without a curve). breakeven_bp needs UST10Y's cached yield."""
    st = state_of(ms)
    curve = (getattr(ms, "curves", None) or {}).get(str(spec.params.get("curve", "USD")))
    if st is None or curve is None:
        return None
    p = spec.params
    day = int(getattr(ms, "day", 0) if day is None else day)
    mat = int(p["maturity_day"])
    ir = index_ratio(st.cpi_ref, float(p.get("cpi0") or st.cpi_ref))
    base = {"rating_idx": 0.0, "day": float(day),
            "days_to_maturity": float(max(0, mat - day))}
    if day >= mat:
        px = 100.0 * max(1.0, ir)
        return {"yield": 0.0, "dv01": 0.0, "mod_duration": 0.0, "accrued": 0.0,
                "clean": 100.0, "dirty": 100.0, "spread_bp": 0.0, "real_yield": 0.0,
                "real_dv01": 0.0, "clean_real": 100.0, "index_ratio": ir,
                "invoice": px, "breakeven_bp": 0.0, **base, "matured": 1.0}
    out = linker_mark(curve, st.breakeven, float(p["coupon"]), day, mat, ir,
                      int(p.get("frequency", 2)))
    out.update(base)
    nominal = ((getattr(ms, "marks", None) or {}).get("UST10Y") or {}).get("yield")
    out["breakeven_bp"] = ((float(nominal) - out["real_yield"]) * 1e4
                           if nominal is not None else st.b(10.0) * 1e4)
    out["cpi"] = st.cpi
    out["cpi_ref"] = st.cpi_ref
    return out


def coupon_cash(spec: InstrumentSpec, ms: Any = None) -> float:
    """Cash one linker pays on a coupon date: real_coupon/f × IR × face."""
    p = spec.params
    return float(p.get("face", FACE)) * float(p["coupon"]) / int(p.get("frequency", 2)) \
        * ir_of(spec, ms)


def redemption_price(spec: InstrumentSpec, ms: Any = None) -> float:
    """Price per 100 at maturity: 100 × max(1, IR) (the deflation floor)."""
    return 100.0 * max(1.0, ir_of(spec, ms))


def hedge_ratio(dv01_linker: float, dv01_nominal: float) -> float:
    """Nominal bonds per linker to match DV01 (each per bond, IR included)."""
    return float(dv01_linker) / float(dv01_nominal)


def _market() -> Any:
    from plugins import arena
    return getattr(arena, "market_state", None)


def validate_block(raw: Any, where: str) -> dict[str, Any]:
    """Validate funding.inflation: {cpi > 0, breakeven (number or
    {tenor: rate}), expected_mom, period_days >= 1}."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: funding.inflation must be an object")
    bad = sorted(set(raw) - BLOCK_KEYS)
    if bad:
        raise ValueError(f"{where}: unknown funding.inflation key(s) {bad} — use "
                         f"{', '.join(sorted(BLOCK_KEYS))}")
    try:
        if raw.get("cpi") is not None and not float(raw["cpi"]) > 0:
            raise ValueError(f"{where}: funding.inflation.cpi must be > 0")
        be = raw.get("breakeven")
        if be is not None:
            if isinstance(be, dict):
                for k, v in be.items():
                    tenor_years(k)
                    if not -0.05 < float(v) < 0.5:
                        raise ValueError(f"{where}: funding.inflation.breakeven[{k!r}] "
                                         f"is not a decimal rate")
            else:
                float(be)
        if raw.get("expected_mom") is not None:
            float(raw["expected_mom"])
        if raw.get("period_days") is not None and int(raw["period_days"]) < 1:
            raise ValueError(f"{where}: funding.inflation.period_days must be >= 1")
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith(where):
            raise
        raise ValueError(f"{where}: malformed funding.inflation ({exc})") from None
    return raw
