"""
exchange/firm_types/private_cos.py — private companies (M20 §20.1).

A private company has a fundamental and NO book: nobody can trade it on the
CLOB; it changes hands only by deal, exit or seizure. Each is registered as
an unlisted series (M9's `listed=False`: priced every tick, never booked)
with `asset_class="private"`, so `exchange/instruments.tradeable_now`
answers `(False, "PRIVATE_NOT_TRADEABLE")`.

Fundamental, per day-clock day (Δ = 1/252, a seeded draw per company/day):

    E_{d+1} = E_d × exp((g − σ_e²/2)·Δ + σ_e·√Δ·Z_d)        EBITDA path
    M_t     = multiple0 × (P_comp,t / P_comp,0)^β_m           multiple follows public comparables
    V_t     = E_d × M_t                                       enterprise = equity value (no debt, v1)

EBITDA steps once per day (the per-tick cost is one multiply); the multiple
follows its comparable every tick, so a market move reaches the model value
at once while the APPRAISAL (exchange/firm_types/private_capital.py) only
sees it at the next period close. The registry price of a company is V per
fully diluted share (`shares`), so an IPO lists it at a per-share value.

The draws are hashed from (company, seed, day) — stateless, so a restart
reproduces the same path and every venue sharing the registry agrees.
"""

from __future__ import annotations

import hashlib
import math
import struct
from dataclasses import dataclass, field
from typing import Any, Mapping

DT = 1.0 / 252.0

# §20.1 defaults (scenario `firms.types.private_capital.companies` overrides).
# `shares` (fully diluted, for an IPO) is not in the spec's table: chosen so
# the per-share value is a familiar $10–$30.
DEFAULT_COMPANIES: dict[str, dict[str, Any]] = {
    "PRIV_ACME": {"name": "Acme Industrial Software", "ebitda0": 2_000_000.0,
                  "growth": 0.20, "sigma_e": 0.25, "multiple0": 15.0,
                  "comp": "ARENA10", "beta_m": 1.2,
                  "sector": "industrial software", "shares": 2_000_000},
    "PRIV_NOVA": {"name": "Nova Biotech", "ebitda0": 500_000.0,
                  "growth": 0.40, "sigma_e": 0.60, "multiple0": 30.0,
                  "comp": "NVDA", "beta_m": 1.5, "sector": "biotech",
                  "shares": 1_000_000},
    "PRIV_TERRA": {"name": "Terra Infrastructure", "ebitda0": 5_000_000.0,
                   "growth": 0.05, "sigma_e": 0.10, "multiple0": 10.0,
                   "comp": "UST10Y", "beta_m": 0.8, "sector": "infrastructure",
                   "shares": 5_000_000},
}
COMPANY_KEYS = frozenset({"name", "ebitda0", "growth", "sigma_e", "multiple0",
                          "comp", "beta_m", "sector", "shares"})


def z_draw(name: str, seed: str, day: int) -> float:
    """A standard normal draw, deterministic in (company, seed, day)."""
    digest = hashlib.sha256(f"private:{name}:{seed}:{day}".encode()).digest()
    u1 = max(1e-12, struct.unpack("<Q", digest[:8])[0] / 2**64)
    u2 = struct.unpack("<Q", digest[8:16])[0] / 2**64
    return math.sqrt(-2.0 * math.log(u1)) * math.cos(2.0 * math.pi * u2)


def ebitda_step(e: float, growth: float, sigma: float, z: float,
                dt: float = DT) -> float:
    """One day of the EBITDA GBM."""
    return e * math.exp((growth - 0.5 * sigma * sigma) * dt + sigma * math.sqrt(dt) * z)


def multiple_of(multiple0: float, p_comp: float | None, p_comp0: float | None,
                beta: float) -> float:
    """multiple0 × (P_comp / P_comp,0)^β (multiple0 when the comp is unpriced)."""
    if not p_comp or not p_comp0 or p_comp <= 0 or p_comp0 <= 0:
        return multiple0
    return multiple0 * (p_comp / p_comp0) ** beta


def validate_company(name: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    """Defaults filled; ValueError naming the key on a bad term."""
    if not isinstance(raw, Mapping):
        raise ValueError(f"companies[{name!r}] must be an object")
    unknown = set(raw) - COMPANY_KEYS
    if unknown:
        raise ValueError(f"companies[{name!r}] has unknown key(s) {sorted(unknown)}")
    base = dict(DEFAULT_COMPANIES.get(name) or {
        "name": name, "ebitda0": 1_000_000.0, "growth": 0.10, "sigma_e": 0.30,
        "multiple0": 12.0, "comp": "ARENA10", "beta_m": 1.0, "sector": "",
        "shares": 1_000_000})
    base.update(raw)
    for key in ("ebitda0", "multiple0", "shares"):
        v = base.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            raise ValueError(f"companies[{name!r}].{key} must be > 0")
    for key in ("growth", "beta_m"):
        v = base.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"companies[{name!r}].{key} must be a number")
    if not isinstance(base.get("sigma_e"), (int, float)) or base["sigma_e"] < 0:
        raise ValueError(f"companies[{name!r}].sigma_e must be >= 0")
    return base


@dataclass
class Company:
    """One private company: its terms and its fundamental state."""

    symbol: str
    name: str
    ebitda0: float
    growth: float
    sigma_e: float
    multiple0: float
    comp: str
    beta_m: float
    sector: str = ""
    shares: float = 1_000_000.0
    seed: str = "arena"
    ebitda: float = 0.0
    day: int | None = None              # last day stepped to (None = not started)
    comp0: float | None = None          # comparable price at the start
    status: str = "private"             # private | ipo | listed
    last_close: dict[str, float] = field(default_factory=dict)   # MarketData.private()

    def __post_init__(self) -> None:
        if not self.ebitda:
            self.ebitda = float(self.ebitda0)

    @classmethod
    def from_terms(cls, symbol: str, terms: Mapping[str, Any],
                   seed: str) -> "Company":
        t = validate_company(symbol, terms)
        return cls(symbol=symbol, name=str(t["name"]), ebitda0=float(t["ebitda0"]),
                   growth=float(t["growth"]), sigma_e=float(t["sigma_e"]),
                   multiple0=float(t["multiple0"]), comp=str(t["comp"]),
                   beta_m=float(t["beta_m"]), sector=str(t.get("sector") or ""),
                   shares=float(t["shares"]), seed=seed)

    # ── The fundamental ─────────────────────────────────────────────

    def step_to(self, day: int) -> int:
        """Advance EBITDA one draw per day up to `day`. Returns days stepped."""
        if self.day is None:
            self.day = int(day)
            return 0
        n = 0
        while self.day < day:
            self.ebitda = ebitda_step(self.ebitda, self.growth, self.sigma_e,
                                      z_draw(self.symbol, self.seed, self.day))
            self.day += 1
            n += 1
        return n

    def multiple(self, prices: Mapping[str, float]) -> float:
        p = prices.get(self.comp)
        if self.comp0 is None and p:
            self.comp0 = float(p)
        return multiple_of(self.multiple0, p, self.comp0, self.beta_m)

    def value(self, prices: Mapping[str, float]) -> float:
        """V_t = E_d × M_t (whole company, equity = enterprise value)."""
        return self.ebitda * self.multiple(prices)

    def per_share(self, prices: Mapping[str, float]) -> float:
        return self.value(prices) / self.shares

    def close(self, prices: Mapping[str, float]) -> dict[str, float]:
        """Snapshot the appraisal inputs (published at each period close)."""
        m = self.multiple(prices)
        self.last_close = {"ebitda": round(self.ebitda, 2), "multiple": round(m, 6),
                           "value": round(self.ebitda * m, 2),
                           "per_share": round(self.ebitda * m / self.shares, 6),
                           "day": int(self.day or 0)}
        return self.last_close

    def public(self) -> dict[str, Any]:
        """MarketData.private(company): terms + the last close (no per-tick value)."""
        return {"company": self.symbol, "name": self.name, "sector": self.sector,
                "comp": self.comp, "beta_m": self.beta_m, "shares": self.shares,
                "status": self.status, **self.last_close}

    def to_dict(self) -> dict[str, Any]:
        return {"symbol": self.symbol, "name": self.name, "ebitda0": self.ebitda0,
                "growth": self.growth, "sigma_e": self.sigma_e,
                "multiple0": self.multiple0, "comp": self.comp,
                "beta_m": self.beta_m, "sector": self.sector,
                "shares": self.shares, "seed": self.seed,
                "ebitda": float(self.ebitda), "day": self.day,
                "comp0": self.comp0, "status": self.status,
                "last_close": dict(self.last_close)}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "Company":
        c = cls(symbol=str(raw["symbol"]), name=str(raw.get("name", raw["symbol"])),
                ebitda0=float(raw["ebitda0"]), growth=float(raw["growth"]),
                sigma_e=float(raw["sigma_e"]), multiple0=float(raw["multiple0"]),
                comp=str(raw["comp"]), beta_m=float(raw["beta_m"]),
                sector=str(raw.get("sector") or ""),
                shares=float(raw.get("shares") or 1_000_000.0),
                seed=str(raw.get("seed") or "arena"),
                ebitda=float(raw.get("ebitda") or raw["ebitda0"]),
                day=(int(raw["day"]) if raw.get("day") is not None else None),
                comp0=(float(raw["comp0"]) if raw.get("comp0") else None),
                status=str(raw.get("status") or "private"))
        c.last_close = dict(raw.get("last_close") or {})
        return c


def private_spec(company: Company) -> Any:
    """The InstrumentSpec of an unlisted private company."""
    from plugins.instruments.spec import InstrumentSpec
    return InstrumentSpec(
        company.symbol, company.name, "private",
        params={"ebitda0": company.ebitda0, "growth": company.growth,
                "sigma_e": company.sigma_e, "multiple0": company.multiple0,
                "comp": company.comp, "beta_m": company.beta_m,
                "sector": company.sector, "shares": company.shares})


def make_price_fn(company: Company, registry: Any) -> Any:
    """Registry pricer: V per share from the company's state and the comp's
    live registry price (the comp is priced first: tick_order 5)."""
    def price_fn(prev_price: float, tick: int, params: dict) -> float:
        px = company.per_share(registry.prices)
        return px if px > 0 else prev_price
    price_fn.__name__ = f"private_{company.symbol}"
    return price_fn
