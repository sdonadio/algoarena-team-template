"""Hybrids (M25): convertible bonds and preferred shares — the pure math,
the instrument table and the class cash hooks.

docs/MULTI_ASSET_IMPLEMENTATION.md §25.1–§25.3. The engine glue (listing,
the per-tick lattice, coupons, dividends, calls, puts, conversion, the
bookbuild) is exchange/hybrids.py.

Convertibles — Tsiveriotis–Fernandes on the M12 CRR lattice
-----------------------------------------------------------
The value splits into an equity part (discounted at ``r``) and a cash part
``C`` (coupons, redemption, a put — discounted at ``r + s``, the issuer's
credit spread). The node grid is M12's (plugins/instruments/options.py:
``k = n − 2j``, ``S · u^k``), vectorised over nodes AND over columns (one
column per bond and per bump), so three bonds with their vega and CS01
bumps are ONE backward induction::

    dt = T/n;  u = e^{σ√dt};  d = 1/u;  p = (e^{(r−q)dt} − d)/(u − d)
    terminal:   V = max(face, CR·S);   C = face if face ≥ CR·S else 0
    each step:  C_h = e^{−(r+s)dt}(p C_u + (1−p) C_d)
                E_h = e^{−r dt}(p (V−C)_u + (1−p) (V−C)_d);   V_h = C_h + E_h
      coupon in (t, t+dt]:  V_h += cpn, C' += cpn
      put at t:             put > V_h  → V = put, C' = put
      callable at t:        V_h > call → V = max(call, CR·S),
                                         C' = 0 if CR·S ≥ call else call
      conversion:           CR·S > V   → V = CR·S, C' = 0

Δ from step 1, Γ from step 2, vega by ±1 vol point, CS01 by +1 bp of
spread. Every price is PER 100 OF FACE; ``CR`` is shares per 100 of face
(the listed contract's ``conversion_ratio`` is per $1,000, so CR/10).

Preferreds — yield to worst on a quarterly perpetual
----------------------------------------------------
``y = zero(30) + spread(rating) + subordination``; perpetual ``D_q/(y/4)``;
to-call ``Σ D_q/(1+y/4)^k + call/(1+y/4)^n``; price = the lower of the two
(negative convexity: the call caps the price as rates fall).

Conventions (INSTRUMENTS.md CONVERTIBLE / PREFERRED)
----------------------------------------------------
* A convertible is quoted CLEAN per 100 of face, tick 0.125, multiplier 10
  (one bond = $1,000 face, as M10). Cash on a fill is DIRTY (the buyer pays
  accrued, ACT/252 as M10) and a held bond is worth clean + accrued.
* A preferred is quoted per share (tick 0.01, lot 1). Its mark is the
  yield-to-worst value plus the dividend accrued since the last payment
  (the price drops by the dividend when it is paid — no free dividend).
* Day fields in the scenario are RELATIVE to the listing day; specs store
  absolute day indices.

Bad inputs raise ``ValueError``; the engine wraps every call (CLAUDE.md
plugin discipline).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

import numpy as np

import plugins.instruments.bonds as bonds
from plugins.instruments.spec import InstrumentSpec

GATE = "hybrids_enabled"
FACE = 1_000.0
CB_TICK = 0.125
CB_MULTIPLIER = 10.0
PFD_TICK = 0.01
CB_TREE_STEPS = 200
VOL_POINT = 0.01
ONE_BP = 1e-4
DIV_PERIOD_DAYS = 63                 # a quarter on the 252-day clock
CLASSES = ("convertible", "preferred")
TICK_ORDER = 6                       # after equities (0), bonds (1…), CDS (4), ETFs (5)
WINDOW_Z = 6.5                       # the lattice's node window, in log-spot std devs

# ---------------------------------------------------------------------------
# The instrument table (§25.1)
# ---------------------------------------------------------------------------

#: Convertibles: symbol → terms. Day fields are relative to the ISSUE; a
#: seasoned listing (``seasoned_days`` > 0) lists that many days after it,
#: so its maturity / call / put days are that much nearer.
CONVERTIBLES: dict[str, dict[str, Any]] = {
    "CB_NVDA_2Y": {"underlying": "NVDA", "rating": "A", "coupon": 0.005,
                   "conversion_ratio": 6.0, "maturity_days": 504,
                   "call_start_day": 252, "call_price": 100.0,
                   "put_day": None, "put_price": None,
                   # §25.10: listed seasoned, past its call start.
                   "seasoned_days": 300, "opt_in": False},
    "CB_TSLA_3Y": {"underlying": "TSLA", "rating": "BB", "coupon": 0.02,
                   "conversion_ratio": 2.5, "maturity_days": 756,
                   "call_start_day": 252, "call_price": 100.0,
                   "put_day": 504, "put_price": 100.0,
                   "seasoned_days": 0, "opt_in": False},
    "CB_AMD_2Y": {"underlying": "AMD", "rating": "BBB", "coupon": 0.01,
                  "conversion_ratio": 5.0, "maturity_days": 504,
                  "call_start_day": 252, "call_price": 100.0,
                  "put_day": None, "put_price": None,
                  "seasoned_days": 0, "opt_in": True},
}

#: Preferreds: symbol → terms (call_day relative to the listing).
PREFERREDS: dict[str, dict[str, Any]] = {
    "CORP_B_PFD": {"issuer": "CORP_B", "par": 25.0, "dividend_rate": 0.06,
                   "frequency": 4, "call_day": 252, "call_price": 25.0,
                   "cumulative": False, "subordination_bp": 200.0},
}

#: §25.1: the equity issuers' default ratings (``hybrids.issuers``).
DEFAULT_EQUITY_ISSUERS: dict[str, str] = {"NVDA": "A", "TSLA": "BB", "AMD": "BBB"}
#: The rating bond an M10 corporate issuer's preferred reads its rating from.
CORPORATE_RATING_BONDS: dict[str, str] = {
    "CORP_A": "CORP_A_AAA", "CORP_B": "CORP_B_A", "CORP_C": "CORP_C_BBB",
    "CORP_D": "CORP_D_BB"}
CORPORATE_DEFAULT_RATINGS: dict[str, str] = {
    "CORP_A": "AAA", "CORP_B": "A", "CORP_C": "BBB", "CORP_D": "BB"}

COLORS: dict[str, str] = {"CB_NVDA_2Y": "#fda4af", "CB_TSLA_3Y": "#f9a8d4",
                          "CB_AMD_2Y": "#f0abfc", "CORP_B_PFD": "#a5f3fc"}

# ---------------------------------------------------------------------------
# The scenario block (§25.10)
# ---------------------------------------------------------------------------

BLOCK_KEYS: frozenset[str] = frozenset({
    "issuers", "list", "first_div_day", "voluntary_conversion",
    "seasoned_days", "launch_hedge_ticks", "call_day", "dealer_float"})
IPO_META_KEYS: frozenset[str] = frozenset({
    "underlying", "coupon", "premium_pct", "maturity_days", "call", "put",
    "issuer", "frequency"})


def default_block() -> dict[str, Any]:
    """The `hybrids` block with every default filled in."""
    return {"issuers": dict(DEFAULT_EQUITY_ISSUERS),
            "list": [s for s, t in CONVERTIBLES.items() if not t["opt_in"]]
                    + list(PREFERREDS),
            "first_div_day": 4, "voluntary_conversion": False,
            "seasoned_days": {}, "launch_hedge_ticks": 20, "call_day": {},
            # The float of a listed (not bookbuilt) issue the house hybrid
            # dealer buys from the issuer at the model price to make markets.
            "dealer_float": {"convertible": 2000, "preferred": 40000}}


def validate_block(raw: Any, where: str = "hybrids") -> dict[str, Any]:
    """Validate a scenario `hybrids` block; return it normalised (defaults
    filled). Raises ValueError naming the offending key."""
    from plugins.curves.credit import RATINGS
    out = default_block()
    if raw is None:
        return out
    here = f"{where}: hybrids"
    if not isinstance(raw, dict):
        raise ValueError(f"{here} must be an object")
    unknown = sorted(set(raw) - BLOCK_KEYS)
    if unknown:
        raise ValueError(f"{here}: unknown key(s) {unknown} — allowed: "
                         f"{', '.join(sorted(BLOCK_KEYS))}")
    if "issuers" in raw:
        iss = raw["issuers"]
        if not isinstance(iss, dict):
            raise ValueError(f"{here}.issuers must be an object")
        for und, rating in iss.items():
            if rating not in RATINGS or rating == "GOVT":
                raise ValueError(f"{here}.issuers.{und}: rating must be one of "
                                 f"{RATINGS[1:]}")
        out["issuers"] = {str(k): str(v) for k, v in iss.items()}
    if "list" in raw:
        lst = raw["list"]
        known = set(CONVERTIBLES) | set(PREFERREDS)
        if not isinstance(lst, list) or any(s not in known for s in lst):
            raise ValueError(f"{here}.list must name symbols from {sorted(known)}")
        out["list"] = list(dict.fromkeys(lst))
    for key in ("first_div_day", "launch_hedge_ticks"):
        if key in raw:
            v = raw[key]
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"{here}.{key} must be a whole number >= 0")
            out[key] = int(v)
    if "dealer_float" in raw:
        df = raw["dealer_float"]
        if not isinstance(df, dict) or any(k not in CLASSES or isinstance(v, bool)
                                           or not isinstance(v, int) or v < 0
                                           for k, v in df.items()):
            raise ValueError(f"{here}.dealer_float must map convertible / preferred "
                             f"to whole numbers >= 0")
        out["dealer_float"] = dict(out["dealer_float"], **df)
    if "voluntary_conversion" in raw:
        if not isinstance(raw["voluntary_conversion"], bool):
            raise ValueError(f"{here}.voluntary_conversion must be true/false")
        out["voluntary_conversion"] = raw["voluntary_conversion"]
    for key, table in (("seasoned_days", CONVERTIBLES), ("call_day", PREFERREDS)):
        if key in raw:
            m = raw[key]
            if not isinstance(m, dict) or any(
                    s not in table or isinstance(v, bool) or not isinstance(v, int)
                    or v < 0 for s, v in m.items()):
                raise ValueError(f"{here}.{key} must map {sorted(table)} to whole "
                                 f"numbers >= 0")
            out[key] = {str(k): int(v) for k, v in m.items()}
    for sym in out["list"]:
        und = CONVERTIBLES.get(sym, {}).get("underlying")
        if und is not None and und not in out["issuers"]:
            raise ValueError(f"{here}.list: {sym} needs an issuer rating for {und} "
                             f"in hybrids.issuers")
    return out


def validate_ipo_meta(ev: dict[str, Any], where: str) -> None:
    """Raise ValueError on a malformed convertible `ipo` event (§25.5)."""
    here = f"{where}: ipo {ev.get('symbol')!r} (deal_kind convertible)"
    meta = ev.get("meta")
    if not isinstance(meta, dict):
        raise ValueError(f"{here} needs a meta object")
    unknown = sorted(set(meta) - IPO_META_KEYS)
    if unknown:
        raise ValueError(f"{here}: unknown meta key(s) {unknown} — allowed: "
                         f"{', '.join(sorted(IPO_META_KEYS))}")
    for key in ("underlying", "coupon", "premium_pct", "maturity_days"):
        if key not in meta:
            raise ValueError(f"{here}: meta.{key} is required")
    try:
        if not float(meta["coupon"]) >= 0:
            raise ValueError
        if not float(meta["premium_pct"]) >= 0:
            raise ValueError
        if not int(meta["maturity_days"]) > 0:
            raise ValueError
        call = meta.get("call") or {}
        put = meta.get("put") or {}
        for blk, keys in ((call, ("start_day", "price")), (put, ("day", "price"))):
            if blk and (not isinstance(blk, dict) or set(blk) != set(keys)):
                raise ValueError
            for k in keys:
                if blk and not float(blk[k]) >= 0:
                    raise ValueError
    except (TypeError, ValueError, KeyError):
        raise ValueError(f"{here}: coupon/premium_pct must be >= 0, maturity_days "
                         f"> 0, call {{start_day, price}}, put {{day, price}}") from None
    rng = ev.get("offer_range") or [98.0, 100.5]
    try:
        lo, hi = float(rng[0]), float(rng[1])
    except (TypeError, ValueError, IndexError):
        raise ValueError(f"{here}: offer_range must be [lo, hi]") from None
    if not 0 < lo <= hi:
        raise ValueError(f"{here}: offer_range must be 0 < lo <= hi (per 100 of face)")


# ---------------------------------------------------------------------------
# Specs
# ---------------------------------------------------------------------------

def is_convertible(spec: Any) -> bool:
    """True for a convertible spec."""
    return spec is not None and getattr(spec, "asset_class", None) == "convertible"


def is_preferred(spec: Any) -> bool:
    """True for a preferred spec."""
    return spec is not None and getattr(spec, "asset_class", None) == "preferred"


def handles(spec: Any) -> bool:
    """True for anything this module prices."""
    return spec is not None and getattr(spec, "asset_class", None) in CLASSES


def convertible_spec(symbol: str, *, underlying: str, issuer: str, coupon: float,
                     conversion_ratio: float, maturity_day: int, issue_day: int,
                     call_start_day: int | None, call_price: float | None,
                     put_day: int | None = None, put_price: float | None = None,
                     frequency: int = 2, face: float = FACE,
                     name: str | None = None) -> InstrumentSpec:
    """A convertible bond (absolute day indices). Validated on registration."""
    params: dict[str, Any] = {
        "issuer": issuer, "underlying": underlying, "coupon": float(coupon),
        "frequency": int(frequency), "conversion_ratio": float(conversion_ratio),
        "maturity_day": int(maturity_day), "issue_day": int(issue_day),
        "call_start_day": None if call_start_day is None else int(call_start_day),
        "call_price": None if call_price is None else float(call_price),
        "put_day": None if put_day is None else int(put_day),
        "put_price": None if put_price is None else float(put_price),
        "face": float(face), "day_count": "ACT/252", "no_grant": True}
    conv = face / conversion_ratio
    return InstrumentSpec(
        symbol, name or f"{underlying} {coupon * 100:g}% convertible "
                        f"(conv. {conv:,.2f})",
        "convertible", currency="USD", multiplier=face / 100.0, tick_size=CB_TICK,
        lot_size=1, settlement="cash_t0", margin_model="none",
        underlying=underlying, params=params)


def preferred_spec(symbol: str, *, issuer: str, par: float = 25.0,
                   dividend_rate: float = 0.06, frequency: int = 4,
                   call_day: int | None = None, call_price: float = 25.0,
                   cumulative: bool = False, subordination_bp: float = 200.0,
                   listing_day: int = 0, name: str | None = None) -> InstrumentSpec:
    """A perpetual callable preferred share (absolute day indices)."""
    params: dict[str, Any] = {
        "issuer": issuer, "par": float(par), "dividend_rate": float(dividend_rate),
        "frequency": int(frequency),
        "call_day": None if call_day is None else int(call_day),
        "call_price": float(call_price), "cumulative": bool(cumulative),
        "subordination_bp": float(subordination_bp),
        "listing_day": int(listing_day), "no_grant": True}
    return InstrumentSpec(
        symbol, name or f"{issuer} {dividend_rate * 100:g}% preferred (${par:g} par)",
        "preferred", currency="USD", multiplier=1.0, tick_size=PFD_TICK, lot_size=1,
        settlement="cash_t0", margin_model="none", params=params)


def standard_convertible(symbol: str, listing_day: int,
                         seasoned_days: int | None = None,
                         rating_issuer: str | None = None) -> InstrumentSpec:
    """One of CONVERTIBLES' issues listed on `listing_day` (seasoned by the
    table's `seasoned_days` unless overridden)."""
    t = CONVERTIBLES[symbol]
    age = int(t["seasoned_days"] if seasoned_days is None else seasoned_days)
    issue = listing_day - age
    put_day = None if t["put_day"] is None else issue + int(t["put_day"])
    return convertible_spec(
        symbol, underlying=t["underlying"], issuer=rating_issuer or t["underlying"],
        coupon=t["coupon"], conversion_ratio=t["conversion_ratio"],
        maturity_day=issue + int(t["maturity_days"]), issue_day=issue,
        call_start_day=issue + int(t["call_start_day"]), call_price=t["call_price"],
        put_day=put_day, put_price=t["put_price"])


def standard_preferred(symbol: str, listing_day: int,
                       call_day: int | None = None) -> InstrumentSpec:
    """One of PREFERREDS' issues listed on `listing_day` (call_day relative)."""
    t = PREFERREDS[symbol]
    rel = int(t["call_day"] if call_day is None else call_day)
    return preferred_spec(symbol, issuer=t["issuer"], par=t["par"],
                          dividend_rate=t["dividend_rate"], frequency=t["frequency"],
                          call_day=listing_day + rel, call_price=t["call_price"],
                          cumulative=t["cumulative"],
                          subordination_bp=t["subordination_bp"],
                          listing_day=listing_day)


def validate_params(spec: Any) -> None:
    """Raise ValueError if a convertible / preferred spec cannot be listed.

    Convertible: issuer, underlying, coupon >= 0, conversion_ratio > 0,
    maturity_day > issue_day, frequency dividing 252, face > 0, a call
    (start day + price) or none, a put (day + price) or none; cash_t0,
    multiplier = face / 100. Preferred: issuer, par > 0, dividend_rate >= 0,
    frequency 4, call_price > 0; cash_t0.
    """
    p = spec.params
    sym = spec.symbol
    if spec.settlement != "cash_t0":
        raise ValueError(f"{sym}: a {spec.asset_class} is a cash instrument (cash_t0)")
    if spec.asset_class == "convertible":
        try:
            coupon = float(p["coupon"])
            cr = float(p["conversion_ratio"])
            mat, issue = int(p["maturity_day"]), int(p["issue_day"])
            face = float(p.get("face", FACE))
            bonds.coupon_period_days(int(p.get("frequency", 2)))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{sym}: a convertible needs coupon, conversion_ratio, "
                             f"maturity_day, issue_day ({exc})") from None
        if not p.get("issuer") or not p.get("underlying"):
            raise ValueError(f"{sym}: a convertible needs an issuer and an underlying")
        if spec.underlying != p.get("underlying"):
            raise ValueError(f"{sym}: spec.underlying must equal params.underlying")
        if coupon < 0 or not cr > 0 or not face > 0 or not mat > issue:
            raise ValueError(f"{sym}: coupon >= 0, conversion_ratio > 0, face > 0, "
                             f"maturity_day > issue_day")
        if abs(spec.multiplier - face / 100.0) > 1e-9:
            raise ValueError(f"{sym}: multiplier must be face / 100")
        if (p.get("call_start_day") is None) != (p.get("call_price") is None):
            raise ValueError(f"{sym}: a call needs both call_start_day and call_price")
        if (p.get("put_day") is None) != (p.get("put_price") is None):
            raise ValueError(f"{sym}: a put needs both put_day and put_price")
        return
    if spec.asset_class == "preferred":
        try:
            par = float(p["par"])
            rate = float(p["dividend_rate"])
            freq = int(p.get("frequency", 4))
            cp = float(p.get("call_price", par))
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{sym}: a preferred needs par and dividend_rate "
                             f"({exc})") from None
        if not p.get("issuer"):
            raise ValueError(f"{sym}: a preferred needs an issuer")
        if not par > 0 or rate < 0 or freq != 4 or not cp > 0:
            raise ValueError(f"{sym}: par > 0, dividend_rate >= 0, frequency 4, "
                             f"call_price > 0")
        return
    raise ValueError(f"{sym}: not a hybrid ({spec.asset_class})")


def color(symbol: str) -> str:
    """Dashboard colour."""
    return COLORS.get(symbol, "#fbcfe8")


# ---------------------------------------------------------------------------
# Convertible schedule and accrued interest (day clock, ACT/252 as M10)
# ---------------------------------------------------------------------------

def coupon_days(spec: InstrumentSpec, day: int) -> list[int]:
    """Remaining coupon days strictly after `day` (maturity included)."""
    p = spec.params
    mat = int(p["maturity_day"])
    if day >= mat or float(p["coupon"]) <= 0:
        return []
    freq = int(p.get("frequency", 2))
    ncd = bonds.next_coupon_after(day, mat, freq)
    period = bonds.coupon_period_days(freq)
    return list(range(ncd, mat + 1, period))


def coupon_amount(spec: InstrumentSpec) -> float:
    """One coupon per 100 of face: 100 × coupon / frequency."""
    p = spec.params
    return 100.0 * float(p["coupon"]) / int(p.get("frequency", 2))


def is_coupon_day(spec: InstrumentSpec, day: int) -> bool:
    """True when `day` is on the convertible's coupon schedule (after issue)."""
    p = spec.params
    if float(p["coupon"]) <= 0:
        return False
    period = bonds.coupon_period_days(int(p.get("frequency", 2)))
    mat = int(p["maturity_day"])
    return int(p.get("issue_day", 0)) < day <= mat and (mat - day) % period == 0


def accrued_at(spec: InstrumentSpec, day: int) -> float:
    """Accrued interest per 100 of face on `day` (0 at or after maturity)."""
    p = spec.params
    mat = int(p["maturity_day"])
    if day >= mat or float(p["coupon"]) <= 0:
        return 0.0
    freq = int(p.get("frequency", 2))
    try:
        ncd = bonds.next_coupon_after(int(day), mat, freq)
        return bonds.accrued_interest(float(p["coupon"]), freq, int(day), ncd, "ACT/252")
    except ValueError:
        return 0.0


def conversion_ratio_per_100(spec: InstrumentSpec) -> float:
    """Shares per 100 of face (the spec's ratio is per $1,000 bond)."""
    p = spec.params
    return float(p["conversion_ratio"]) * 100.0 / float(p.get("face", FACE))


def conversion_price(spec: InstrumentSpec) -> float:
    """$ of face per share: face / conversion_ratio."""
    p = spec.params
    return float(p.get("face", FACE)) / float(p["conversion_ratio"])


# ---------------------------------------------------------------------------
# Tsiveriotis–Fernandes lattice (§25.2)
# ---------------------------------------------------------------------------

@dataclass
class CBTerms:
    """One convertible column for the lattice, per 100 of face.

    Times are in YEARS from today. ``coupons`` lists (t, amount) of the
    remaining coupons; ``call_start`` None = not callable; ``put_t`` None =
    no put.
    """

    S: float
    CR: float                       # shares per 100 of face
    T: float
    sigma: float
    r: float
    s: float                        # credit spread, decimal
    q: float = 0.0
    face: float = 100.0
    coupons: Sequence[tuple[float, float]] = field(default_factory=tuple)
    call_start: float | None = None
    call_price: float = 0.0
    put_t: float | None = None
    put_price: float = 0.0

    def bumped(self, **kw: Any) -> "CBTerms":
        """A copy with some inputs changed (a bump column)."""
        import dataclasses
        return dataclasses.replace(self, **kw)


def _check_terms(t: CBTerms) -> None:
    for name in ("S", "CR", "T", "sigma", "face"):
        v = getattr(t, name)
        if not (math.isfinite(float(v)) and float(v) > 0):
            raise ValueError(f"{name} must be > 0, got {v!r}")
    for name in ("r", "s", "q"):
        if not math.isfinite(float(getattr(t, name))):
            raise ValueError(f"{name} must be finite")


class Lattice:
    """One TF backward induction over m columns, steppable.

    ``advance(k)`` runs at most k backward steps; the engine spreads one
    pricing over CB_PRICE_EVERY_TICKS ticks this way (the tick budget,
    §25.13). ``run()`` finishes it. ``result()`` (once done) returns, per
    column, the dirty value at the root, the holding value at the root
    (before the put / call / conversion checks of today), the root's cash
    part and the step-1 / step-2 node values for Δ and Γ.
    """

    def __init__(self, terms: Sequence[CBTerms], n: int = CB_TREE_STEPS,
                 clamp_p: bool = False) -> None:
        if isinstance(n, bool) or int(n) != n or n < 2:
            raise ValueError(f"n must be an integer >= 2, got {n!r}")
        terms = list(terms)
        if not terms:
            raise ValueError("no columns to price")
        for t in terms:
            _check_terms(t)
        self.n = n = int(n)
        self.terms = terms
        m = self.m = len(terms)
        S = np.array([t.S for t in terms], dtype=float)
        T = np.array([t.T for t in terms], dtype=float)
        sig = np.array([t.sigma for t in terms], dtype=float)
        r = np.array([t.r for t in terms], dtype=float)
        s = np.array([t.s for t in terms], dtype=float)
        q = np.array([t.q for t in terms], dtype=float)
        self.CR = CR = np.array([t.CR for t in terms], dtype=float)
        face = np.array([t.face for t in terms], dtype=float)
        dt = T / n
        self.dt = dt
        lu = sig * np.sqrt(dt)
        u = np.exp(lu)
        d = 1.0 / u
        p = (np.exp((r - q) * dt) - d) / (u - d)
        if np.any((p < 0.0) | (p > 1.0)):
            if not clamp_p:
                raise ValueError("TF lattice: risk-neutral probability outside [0, 1] "
                                 "(sigma too small for the carry); raise n or sigma")
            p = np.clip(p, 0.0, 1.0)
        dc = np.exp(-(r + s) * dt)
        de = np.exp(-r * dt)
        # Merged columns: X = [C | E] — one multiply-add per step for both.
        self.Wu = np.concatenate([dc * p, de * p])
        self.Wd = np.concatenate([dc * (1.0 - p), de * (1.0 - p)])
        # Parity grid: level i nodes are rows n−i … n+i step 2 of G.
        k = np.arange(n, -n - 1, -1, dtype=float)[:, None]
        self.S0, self.u = S, u
        self.G = CR * S * np.exp(lu * k)                       # (2n+1, m)
        par = self.G[0::2]                                     # level n
        V = np.maximum(face, par)
        C = np.where(face >= par, face, 0.0)
        self.X = np.concatenate([C, V - C], axis=1)
        # Per-step schedules (row i = the decisions at t_i = i·dt).
        times = np.arange(n, dtype=float)[:, None] * dt         # (n, m)
        cpn = np.zeros((n, m))
        for j, t in enumerate(terms):
            for tc, amt in t.coupons:
                if not (0.0 < tc <= t.T + 1e-12):
                    continue
                i = min(n - 1, max(0, int(math.ceil(tc / dt[j] - 1e-9)) - 1))
                cpn[i, j] += float(amt)
        self.cpn = cpn
        self.cpn_rows = cpn.any(axis=1)
        cs = np.array([np.inf if t.call_start is None else t.call_start for t in terms])
        self.call_on = times >= (cs - 1e-12)                   # (n, m)
        self.call_rows = self.call_on.any(axis=1)
        self.call_px = np.array([t.call_price for t in terms], dtype=float)
        # K: the call price where the call is live at row i, ∞ elsewhere;
        # callC: the cash part a called node keeps (K, zeroed below where
        # parity reaches the post-call value).
        self.K = np.where(self.call_on, self.call_px, np.inf)
        self.callC = np.where(self.call_on, self.call_px, 0.0)
        put_on = np.zeros((n, m), dtype=bool)
        for j, t in enumerate(terms):
            if t.put_t is not None and 0.0 <= t.put_t < t.T:
                put_on[min(n - 1, int(round(t.put_t / dt[j]))), j] = True
        self.put_on = put_on
        self.put_rows = put_on.any(axis=1)
        self.put_px = np.array([t.put_price for t in terms], dtype=float)
        self.i = n - 1                     # the next step to compute
        # The node window: |k| ≤ Kw = ceil(WINDOW_Z·√n) — WINDOW_Z standard
        # deviations of log-spot (σ√T / log u = √n for every column). Nodes
        # beyond it carry ~e^{−Z²/2} of the probability; the one missing
        # child at each edge is filled with its limit (deep in the money:
        # converted, C = 0, E = parity; deep out: the straight bond, C = the
        # neighbour's, E = 0). The arrays stay full height; only the window's
        # rows are touched each step (the tick budget, §25.13).
        self.Kw = int(math.ceil(WINDOW_Z * math.sqrt(n)))
        X0 = self.X
        self._Xa = X0
        self._Xb = np.empty_like(X0)
        self._T = np.empty_like(X0)
        self._V = np.empty((n + 1, m))
        self._W = np.empty((n + 1, m))
        self._win = [self._window(i) for i in range(n + 1)]
        self._K_rows = list(self.K)
        self._callC_rows = list(self.callC)
        self._cpn_list = [bool(x) for x in self.cpn_rows]
        self._call_list = [bool(x) for x in self.call_rows]
        self._put_list = [bool(x) for x in self.put_rows]
        self.saved: dict[int, np.ndarray] = {}
        self.hold: np.ndarray | None = None

    def _window(self, i: int) -> tuple[int, int]:
        """Rows j (k = i − 2j) of level i inside |k| ≤ Kw."""
        Kw = self.Kw
        return max(0, (i - Kw + 1) // 2), min(i, (i + Kw) // 2)

    @property
    def done(self) -> bool:
        return self.i < 0

    def advance(self, k: int) -> bool:
        """Run up to `k` backward steps. Returns True once finished.

        The call and conversion checks are folded into a handful of array
        operations per step (the tick budget, §25.13): with K the call
        price where the call is live (∞ elsewhere), the post-decision value
        is ``max(par, min(V, K))`` and the cash part survives only where
        parity is below the post-call holding value — equal to the
        spec's sequential rules up to exact ties (which change C, never V).
        """
        m = self.m
        Xa, Xb, T = self._Xa, self._Xb, self._T
        Wu, Wd, G, n = self.Wu, self.Wd, self.G, self.n
        stop = max(-1, self.i - int(k))
        i = self.i
        Vb, Wb = self._V, self._W
        cpn_l, call_l, put_l = self._cpn_list, self._call_list, self._put_list
        Krows, callC = self._K_rows, self._callC_rows
        win = self._win
        mul, add, sub = np.multiply, np.add, np.subtract
        mx, mn, where, less, greater = (np.maximum, np.minimum, np.where, np.less,
                                        np.greater)
        while i > stop:
            lo, hi = win[i]
            lo1, hi1 = win[i + 1]
            if lo < lo1:                         # deep in the money: converted
                Xa[lo, :m] = 0.0
                Xa[lo, m:] = G[n - (i + 1) + 2 * lo]
            if hi + 1 > hi1:                     # deep out of the money: the bond
                Xa[hi + 1, :m] = Xa[hi1, :m]
                Xa[hi + 1, m:] = 0.0
            X = mul(Xa[lo:hi + 1], Wu, out=Xb[lo:hi + 1])
            X += mul(Xa[lo + 1:hi + 2], Wd, out=T[lo:hi + 1])
            C = X[:, :m]
            E = X[:, m:]
            if cpn_l[i]:
                C += self.cpn[i]
            if i == 0:
                self.hold = (C + E)[0].copy()
            par = G[n - i + 2 * lo:n - i + 2 * hi + 1:2]
            if put_l[i]:
                V = C + E
                hit = self.put_on[i] & (self.put_px > V)
                if hit.any():
                    C[...] = where(hit, self.put_px, C)
                    E[...] = where(hit, 0.0, E)
            V = add(C, E, out=Vb[lo:hi + 1])
            if call_l[i]:
                K = Krows[i]
                W = mn(V, K, out=Wb[lo:hi + 1])
                mul(where(greater(V, K), callC[i], C), less(par, W), out=C)
                mx(W, par, out=W)
                sub(W, C, out=E)
            else:
                mul(C, less(par, V), out=C)
                mx(V, par, out=V)
                sub(V, C, out=E)
            if i == 1 or i == 2:
                self.saved[i] = (C + E).copy()
            Xa, Xb = Xb, Xa
            i -= 1
        self._Xa, self._Xb = Xa, Xb
        self.X = Xa
        self.i = i
        return self.done

    def run(self) -> "Lattice":
        """Finish the induction."""
        self.advance(self.n)
        return self

    def result(self) -> dict[str, np.ndarray]:
        """Per column: value (dirty, per 100), hold, cash, delta (shares per
        100 of face) and gamma — the lattice must be done."""
        if not self.done:
            raise ValueError("lattice not finished")
        m = self.m
        V = (self.X[:, :m] + self.X[:, m:])[0]
        C = self.X[0, :m]
        u = self.u
        S = self.S0
        v1, v2 = self.saved[1], self.saved[2]
        delta = (v1[0] - v1[1]) / (S * u - S / u)
        s_uu, s_ud, s_dd = S * u * u, S, S / (u * u)
        gamma = (((v2[0] - v2[1]) / (s_uu - s_ud) - (v2[1] - v2[2]) / (s_ud - s_dd))
                 / (0.5 * (s_uu - s_dd)))
        return {"value": V.copy(), "hold": self.hold.copy(), "cash": C.copy(),
                "delta": delta, "gamma": gamma}


def tf_batch(terms: Sequence[CBTerms], n: int = CB_TREE_STEPS) -> dict[str, np.ndarray]:
    """Price m convertibles in ONE vectorised induction (see :class:`Lattice`)."""
    return Lattice(terms, n).run().result()


def tf_price(t: CBTerms, n: int = CB_TREE_STEPS) -> float:
    """Dirty value per 100 of face of one convertible."""
    return float(tf_batch([t], n)["value"][0])


def bump_columns(t: CBTerms) -> list[CBTerms]:
    """The four columns one bond needs: base, σ ± 1 vol point, s + 1 bp."""
    dn = max(0.01, t.sigma - VOL_POINT)
    return [t, t.bumped(sigma=t.sigma + VOL_POINT), t.bumped(sigma=dn),
            t.bumped(s=t.s + ONE_BP)]


def greeks_from(terms: Sequence[CBTerms], res: dict[str, np.ndarray]
                ) -> list[dict[str, float]]:
    """Per bond (columns in bump_columns order): value, hold, delta, gamma,
    vega (per vol point) and cs01 (per +1 bp of spread), per 100 of face."""
    out = []
    for b in range(len(terms) // 4):
        j = 4 * b
        t = terms[j]
        up, dn = res["value"][j + 1], res["value"][j + 2]
        width = (t.sigma + VOL_POINT) - max(0.01, t.sigma - VOL_POINT)
        out.append({"value": float(res["value"][j]), "hold": float(res["hold"][j]),
                    "cash": float(res["cash"][j]), "delta": float(res["delta"][j]),
                    "gamma": float(res["gamma"][j]),
                    "vega": float((up - dn) / width * VOL_POINT),
                    "cs01": float(res["value"][j + 3] - res["value"][j])})
    return out


def tf_greeks(t: CBTerms, n: int = CB_TREE_STEPS) -> dict[str, float]:
    """Value and greeks of one convertible (per 100 of face)."""
    cols = bump_columns(t)
    return greeks_from(cols, tf_batch(cols, n))[0]


def bond_floor(t: CBTerms) -> float:
    """PV of the remaining coupons and the face at r + s (continuous)."""
    rs = t.r + t.s
    pv = t.face * math.exp(-rs * t.T)
    for tc, amt in t.coupons:
        if 0.0 < tc <= t.T + 1e-12:
            pv += float(amt) * math.exp(-rs * tc)
    return pv


def parity(t: CBTerms) -> float:
    """CR × S per 100 of face."""
    return t.CR * t.S


def premium(clean: float, par: float) -> float:
    """Conversion premium: clean / parity − 1."""
    return clean / par - 1.0 if par > 0 else 0.0


# ---------------------------------------------------------------------------
# Preferreds (§25.3)
# ---------------------------------------------------------------------------

def pfd_yield(zero30: float, spread_bp: float, subordination_bp: float) -> float:
    """y = zero(30) + spread(issuer rating) + subordination (decimals)."""
    return float(zero30) + (float(spread_bp) + float(subordination_bp)) / 1e4


def pfd_dividend(par: float, dividend_rate: float, frequency: int = 4) -> float:
    """D_q = par × rate / frequency."""
    return float(par) * float(dividend_rate) / int(frequency)


def pfd_perpetual(d_q: float, y: float) -> float:
    """Quarterly perpetuity D_q / (y/4)."""
    if not y > 0:
        raise ValueError(f"preferred yield must be > 0, got {y!r}")
    return float(d_q) / (y / 4.0)


def pfd_to_call(d_q: float, y: float, quarters: int, call_price: float) -> float:
    """Σ_{k=1..n} D_q/(1+y/4)^k + call/(1+y/4)^n (n = 0 → the call price)."""
    n = max(0, int(quarters))
    g = 1.0 + y / 4.0
    if n == 0:
        return float(call_price)
    ann = sum(d_q / g ** k for k in range(1, n + 1))
    return ann + float(call_price) / g ** n


def pfd_lost_pv(d_q: float, y: float, quarters: int) -> float:
    """PV of the next `quarters` dividends (a suspension's cost)."""
    g = 1.0 + y / 4.0
    return sum(d_q / g ** k for k in range(1, max(0, int(quarters)) + 1))


def pfd_price(d_q: float, y: float, quarters_to_call: int | None,
              call_price: float, suspended: int = 0) -> dict[str, float]:
    """{perp, to_call, ytw} — the yield-to-worst value, less the PV of any
    suspended (non-cumulative: lost) dividends."""
    perp = pfd_perpetual(d_q, y)
    if quarters_to_call is None:
        to_call = math.inf
    else:
        to_call = pfd_to_call(d_q, y, quarters_to_call, call_price)
    lost = pfd_lost_pv(d_q, y, suspended)
    ytw = min(perp, to_call) - lost
    return {"perp": perp - lost, "to_call": to_call - lost if math.isfinite(to_call)
            else math.inf, "ytw": max(0.0, ytw), "lost_pv": lost}


def quarters_to(day: int, call_day: int | None) -> int | None:
    """Whole quarters (63 days) from `day` to the call day (None = no call)."""
    if call_day is None:
        return None
    return max(0, int(math.ceil((int(call_day) - int(day)) / DIV_PERIOD_DAYS)))


# ---------------------------------------------------------------------------
# Class cash hooks (exchange/instruments.py FILL_CASH / POSITION_VALUE)
# ---------------------------------------------------------------------------

def _market() -> Any:
    from plugins import arena
    return getattr(arena, "market_state", None)


def _today(market: Any = None) -> int:
    ms = market if market is not None and hasattr(market, "day") else _market()
    return int(getattr(ms, "day", 0) or 0)


def accrued(spec: InstrumentSpec, market: Any = None) -> float:
    """Accrued interest per 100 of face today (convertibles; 0 otherwise or
    once called / converted)."""
    if not is_convertible(spec):
        return 0.0
    return accrued_at(spec, _today(market))


def fill_cash(spec: InstrumentSpec, price: float, qty: int, market: Any = None) -> float:
    """Dirty cash for `qty` convertibles at clean `price`; a preferred's
    notional (its quote already carries the accrued dividend)."""
    if is_convertible(spec):
        face = float(spec.params.get("face", FACE))
        return bonds.dirty_cash(float(price), accrued(spec, market), face, qty)
    return spec.notional(price, qty)


def position_value(spec: InstrumentSpec, qty: int, avg_cost: float, mark: float) -> float:
    """A held convertible is worth its dirty value: qty × (mark + AI) × 10."""
    if is_convertible(spec):
        return qty * (mark + accrued(spec)) * spec.multiplier
    return qty * mark * spec.multiplier


def unregister_all(registry: Any) -> None:
    """Remove every hybrid from `registry` (tests)."""
    for sym in list(registry.securities):
        if handles(registry.spec_for(sym)):
            registry.unregister_security(sym)


PriceFn = Callable[[float, int, dict], float]
