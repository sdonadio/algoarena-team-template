"""Credit ratings, spreads and rating migration (multi-asset M10, §10.5).

Pure state + math: no I/O, no engine imports. ``CreditState`` is the live
object the exchange will keep in ``market_state.credit``; bond pricers read
``state.issuer_spread(symbol)`` and pass it to
``plugins.instruments.bonds.clean_price`` as ``spread_bp``.

Defaults are **not** produced by migration: ``MIGRATION`` rows cover the
listed ratings only (default mass folded into the diagonal), so a default
only ever happens through the deterministic scenario ``default`` event.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

RATINGS: list[str] = ["GOVT", "AAA", "AA", "A", "BBB", "BB", "B", "CCC"]
SPREADS_BP: dict[str, float] = {"GOVT": 0, "AAA": 40, "AA": 60, "A": 90, "BBB": 150,
                                "BB": 320, "B": 520, "CCC": 950}


def _row(**probs: float) -> dict[str, float]:
    return {r: float(probs.get(r, 0.0)) for r in RATINGS}


#: Annual migration probabilities, ``MIGRATION[from][to]``; every row sums to 1.
#: Simplified from published one-year corporate transition averages; GOVT is
#: absorbing and corporates never migrate to GOVT.
MIGRATION: dict[str, dict[str, float]] = {
    "GOVT": _row(GOVT=1.0),
    "AAA": _row(AAA=0.900, AA=0.090, A=0.007, BBB=0.002, BB=0.001),
    "AA":  _row(AAA=0.010, AA=0.900, A=0.080, BBB=0.006, BB=0.002, B=0.002),
    "A":   _row(AAA=0.001, AA=0.020, A=0.910, BBB=0.060, BB=0.006, B=0.002, CCC=0.001),
    "BBB": _row(AA=0.003, A=0.040, BBB=0.890, BB=0.050, B=0.010, CCC=0.007),
    "BB":  _row(A=0.004, BBB=0.060, BB=0.830, B=0.080, CCC=0.026),
    "B":   _row(BBB=0.003, BB=0.060, B=0.840, CCC=0.097),
    "CCC": _row(BB=0.010, B=0.120, CCC=0.870),
}


class UniformRng(Protocol):
    """``random.Random`` or ``numpy.random.Generator``: ``random() -> [0, 1)``."""

    def random(self) -> float:  # pragma: no cover - protocol
        """Uniform draw in [0, 1)."""
        ...


def _check_rating(rating: str) -> None:
    if rating not in SPREADS_BP:
        raise ValueError(f"unknown rating {rating!r}; expected one of {RATINGS}")


#: M21 §21.1: the M10 corporates as issuers — issuer id → the bond whose
#: rating is the issuer's.
DEFAULT_ISSUERS: dict[str, str] = {
    "CORP_A": "CORP_A_AAA", "CORP_B": "CORP_B_A", "CORP_C": "CORP_C_BBB",
    "CORP_D": "CORP_D_BB",
}


@dataclass
class Issuer:
    """A credit issuer (M21 §21.1): the name a CDS, its bonds and (later) its
    commercial paper / convertibles all refer to.

    Attributes:
        id: issuer id ("CORP_C").
        rating_symbol: the bond whose rating is the issuer's ("CORP_C_BBB");
            empty for a sovereign with no listed bond.
        recovery: assumed recovery for pricing (the event sets the realised one).
        cds_basis_bp: CDS spread minus bond spread at the mark; mean-reverts.
        bond_addon_bp: bond-only spread add-on (spread_widening target "bond").
        sovereign: a sovereign name (no bond, hence no basis).
        defaulted: True once a credit event hit the issuer.
        spread_addon_bp: issuer-wide add-on moving bond AND CDS together
            (spread_widening target "both"); mean-reverts like the basis.
        spread_bp: a sovereign's own spread (no rating bond to read).
        symbols: every listed symbol naming the issuer (its bonds and its
            single-name CDS; an index names constituents, not one issuer).
        realised_recovery: the recovery the credit event set (None before).
    """

    id: str
    rating_symbol: str = ""
    recovery: float = 0.40
    cds_basis_bp: float = 0.0
    bond_addon_bp: float = 0.0
    sovereign: bool = False
    defaulted: bool = False
    spread_addon_bp: float = 0.0
    spread_bp: float | None = None
    symbols: list[str] = field(default_factory=list)
    realised_recovery: float | None = None

    def to_dict(self) -> dict[str, Any]:
        """Plain-JSON form."""
        return {"id": self.id, "rating_symbol": self.rating_symbol,
                "recovery": self.recovery, "cds_basis_bp": self.cds_basis_bp,
                "bond_addon_bp": self.bond_addon_bp, "sovereign": self.sovereign,
                "defaulted": self.defaulted, "spread_addon_bp": self.spread_addon_bp,
                "spread_bp": self.spread_bp, "symbols": list(self.symbols),
                "realised_recovery": self.realised_recovery}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Issuer":
        """Inverse of :meth:`to_dict`."""
        sp = raw.get("spread_bp")
        rr = raw.get("realised_recovery")
        return cls(id=str(raw["id"]), rating_symbol=str(raw.get("rating_symbol", "")),
                   recovery=float(raw.get("recovery", 0.40)),
                   cds_basis_bp=float(raw.get("cds_basis_bp", 0.0)),
                   bond_addon_bp=float(raw.get("bond_addon_bp", 0.0)),
                   sovereign=bool(raw.get("sovereign", False)),
                   defaulted=bool(raw.get("defaulted", False)),
                   spread_addon_bp=float(raw.get("spread_addon_bp", 0.0)),
                   spread_bp=None if sp is None else float(sp),
                   symbols=[str(s) for s in raw.get("symbols") or []],
                   realised_recovery=None if rr is None else float(rr))


@dataclass
class CreditState:
    """Live credit state: spread per rating and rating per issuer symbol.

    Attributes:
        spreads_bp: rating -> spread over the government curve, in bp.
        ratings: issuer/bond symbol -> current rating.
        issuers: M21 issuer id -> :class:`Issuer`. Empty unless a week has
            ``credit_derivs_enabled`` — then (and only then) bonds price off
            :meth:`bond_spread_bp` with their issuer's add-ons and CDS off
            :meth:`cds_spread_bp`.
    """

    spreads_bp: dict[str, float] = field(default_factory=lambda: dict(SPREADS_BP))
    ratings: dict[str, str] = field(default_factory=dict)
    issuers: dict[str, Issuer] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Fill missing rating spreads from :data:`SPREADS_BP` and validate ratings.

        Raises:
            ValueError: on an unknown rating key or issuer rating.
        """
        for r in self.spreads_bp:
            _check_rating(r)
        self.spreads_bp = {**SPREADS_BP, **{k: float(v) for k, v in self.spreads_bp.items()}}
        for r in self.ratings.values():
            _check_rating(r)

    def spread(self, rating: str) -> float:
        """Current spread in bp for ``rating``.

        Raises:
            ValueError: on an unknown rating.
        """
        _check_rating(rating)
        return float(self.spreads_bp[rating])

    def issuer_spread(self, symbol: str) -> float:
        """Spread in bp for the issuer's current rating.

        Raises:
            ValueError: if ``symbol`` has no rating.
        """
        if symbol not in self.ratings:
            raise ValueError(f"no rating for issuer {symbol!r}")
        return self.spread(self.ratings[symbol])

    def set_rating(self, symbol: str, rating: str) -> str | None:
        """Deterministic ``downgrade``/``upgrade`` event: set the rating.
        Returns the new rating if it changed, else ``None``.

        Raises:
            ValueError: on an unknown rating.
        """
        _check_rating(rating)
        old = self.ratings.get(symbol)
        self.ratings[symbol] = rating
        return rating if rating != old else None

    def migrate(self, symbol: str, rng: UniformRng) -> str | None:
        """Draw a new rating for ``symbol`` from its :data:`MIGRATION` row
        (one annual step). Returns the new rating if it changed, else ``None``.

        Deterministic given the rng state (pass a seeded ``random.Random`` or
        ``numpy.random.default_rng(seed)``).

        Raises:
            ValueError: if ``symbol`` has no rating.
        """
        if symbol not in self.ratings:
            raise ValueError(f"no rating for issuer {symbol!r}")
        old = self.ratings[symbol]
        u = float(rng.random())
        acc = 0.0
        new = old
        for to in RATINGS:
            p = MIGRATION[old][to]
            if p <= 0:
                continue
            acc += p
            new = to
            if u < acc:
                break
        self.ratings[symbol] = new
        return new if new != old else None

    def widen(self, bp: float, floor_rating: str = "A") -> None:
        """``credit_cycle``: add ``bp`` to the spread of ``floor_rating`` and
        every worse rating (GOVT never moves). Spreads are floored at 0, so a
        negative ``bp`` tightens.

        Raises:
            ValueError: on an unknown ``floor_rating``.
        """
        _check_rating(floor_rating)
        start = max(RATINGS.index(floor_rating), 1)
        for r in RATINGS[start:]:
            self.spreads_bp[r] = max(0.0, self.spreads_bp[r] + float(bp))

    # -- M21 issuers (§21.1) ----------------------------------------------

    def add_issuer(self, issuer: Issuer) -> Issuer:
        """Register an issuer (idempotent: an existing one is kept)."""
        return self.issuers.setdefault(issuer.id, issuer)

    def issuer_of(self, spec: Any) -> str | None:
        """The issuer a spec names (``spec.params["issuer"]``), or None."""
        if spec is None:
            return None
        iid = (getattr(spec, "params", None) or {}).get("issuer")
        return str(iid) if iid else None

    def issuer_for_symbol(self, symbol: str) -> Issuer | None:
        """The issuer whose bond / single-name CDS is ``symbol`` (or None)."""
        for iss in self.issuers.values():
            if symbol == iss.rating_symbol or symbol in iss.symbols:
                return iss
        return None

    def issuer_rating(self, issuer: str) -> str:
        """The issuer's current rating (its rating bond's); "" for a
        sovereign with no bond."""
        iss = self.issuers[issuer]
        return self.ratings.get(iss.rating_symbol, "") if iss.rating_symbol else ""

    def base_spread_bp(self, issuer: str) -> float:
        """The issuer's spread before the CDS basis: the rating bond's spread
        (``issuer_spread``) plus the issuer-wide add-on; a sovereign's own
        ``spread_bp``.

        Raises:
            KeyError: unknown issuer.
        """
        iss = self.issuers[issuer]
        if iss.spread_bp is not None and (iss.sovereign or not iss.rating_symbol):
            return float(iss.spread_bp) + iss.spread_addon_bp
        return self.issuer_spread(iss.rating_symbol) + iss.spread_addon_bp

    def cds_spread_bp(self, issuer: str) -> float:
        """CDS target spread: ``issuer_spread(rating_symbol) + cds_basis_bp``
        (plus the issuer-wide add-on), floored at 0.

        Raises:
            KeyError: unknown issuer.
        """
        return max(0.0, self.base_spread_bp(issuer) + self.issuers[issuer].cds_basis_bp)

    def bond_spread_bp(self, symbol: str, rating: str | None = None) -> float:
        """A bond's spread: its rating spread plus, if the bond belongs to an
        issuer, the issuer-wide and the bond-only add-ons. Exactly
        ``spread(rating)`` while no issuer is registered (M10 unchanged).

        Raises:
            ValueError: if ``symbol`` has no rating and none is given.
        """
        base = self.spread(rating) if rating is not None else self.issuer_spread(symbol)
        if not self.issuers:
            return base
        iss = self.issuer_for_symbol(symbol)
        if iss is None:
            return base
        return max(0.0, base + iss.spread_addon_bp + iss.bond_addon_bp)

    def basis_bp(self, issuer: str) -> float:
        """CDS minus bond spread at the marks, ``cds_basis_bp − bond_addon_bp``
        (§21.7); 0 for a sovereign, which has no bond."""
        iss = self.issuers[issuer]
        if iss.sovereign or not iss.rating_symbol:
            return 0.0
        return iss.cds_basis_bp - iss.bond_addon_bp

    def default_issuer(self, issuer: str, recovery: float) -> list[str]:
        """Credit event: mark the issuer defaulted at ``recovery`` and return
        every symbol naming it (the rating bond first). Idempotent: a second
        call keeps the first recovery.

        Raises:
            KeyError: unknown issuer.
        """
        iss = self.issuers[issuer]
        if not iss.defaulted:
            iss.defaulted = True
            iss.realised_recovery = min(1.0, max(0.0, float(recovery)))
        out = [iss.rating_symbol] if iss.rating_symbol else []
        return out + [s for s in iss.symbols if s not in out]

    def decay_basis(self, factor: float) -> None:
        """Multiply every issuer's basis parameters (and the issuer-wide
        add-on) by ``factor`` — the §21.7 half-life step at a day boundary."""
        for iss in self.issuers.values():
            iss.cds_basis_bp *= factor
            iss.bond_addon_bp *= factor
            iss.spread_addon_bp *= factor

    def to_dict(self) -> dict[str, Any]:
        """Plain-JSON form for persistence / events (``issuers`` only when
        one exists, so an M10 season file is unchanged)."""
        out: dict[str, Any] = {"spreads_bp": dict(self.spreads_bp),
                               "ratings": dict(self.ratings)}
        if self.issuers:
            out["issuers"] = {k: v.to_dict() for k, v in self.issuers.items()}
        return out

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CreditState":
        """Inverse of :meth:`to_dict`.

        Raises:
            ValueError: on unknown ratings.
        """
        issuers = {str(k): Issuer.from_dict(v)
                   for k, v in (raw.get("issuers") or {}).items()}
        return cls(dict(raw.get("spreads_bp", {})), dict(raw.get("ratings", {})),
                   issuers)
