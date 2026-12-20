"""
plugins/instruments/repo.py — repurchase agreements (M24,
docs/MULTI_ASSET_IMPLEMENTATION.md §24.1–§24.4).

A repo book trades the RATE of a secured cash loan. Pure math and the spec
table live here; the venue side (tickets, collateral, margining, default,
the corridor, specials and fails) is exchange/repo.py.

Conventions (INSTRUMENTS.md REPO_GC_ON / REPO_GC_1W / REPO_SPEC_UST10Y_ON)
--------------------------------------------------------------------------
* Quote: the repo rate in PERCENT, tick 0.01 (1 bp).
* Lot: one contract lends / borrows N = 1,000,000 of cash
  (``params["notional"]``).
* A BUY is BORROWING cash (the buyer pays the rate and posts collateral) —
  the M12 convention, the buyer pays the price; a SELL is lending cash.
* Cash on a fill: the lender's N per contract moves to the borrower at once
  (:func:`fill_cash` is −qty × N: the buyer RECEIVES). A held contract is
  worth −qty × N (the borrower owes the principal, the lender is owed it);
  the accrued interest and a term ticket's mark-to-market are per ticket
  and come from the venue's ticket ledger, not from this per-unit hook.
* The spec's ``multiplier`` is the contract's dollar value of one rate POINT
  over its term (N × term / 252 / 100: $39.68 overnight, $198.41 for a
  week), so the venue's generic notional-based views (realized/unrealized
  P&L) read a first-order dollar figure, as M21's CDS multiplier does. A
  stated departure from §24.1's ``multiplier = 1,000,000``: with that
  value a 5 bp spread between a borrow and a lend would book $50,000 of
  "realized P&L" for $1.98 of interest.
* Day count ACT/252 on the day clock (the venue's one year; real repo is
  ACT/360 — a stated simplification). Interest accrues per day boundary.
* ``p`` is the policy rate: the curve's overnight point ``curve.zero(1/252)``
  (flat from 3M until M10 has an O/N tenor), moved by ``fed_decision``.

    GC overnight fair       p + gc_spread_bp                (clamped to the corridor)
    corridor                RRP = p − 5 bp  ≤  GC  ≤  SRF = p + 25 bp
    GC term (5 days) fair   curve.zero(5/252) + gc_spread_bp
    special fair            GC − specialness
    SI                      Σ max(0, −position(UST10Y)) / outstanding
    specialness             clamp(base + k·max(0, SI − thr) + squeeze, 0, GC − floor)
    floor                   −max(0, FAILS_CHARGE_REF − p)
    interest                N × rate × days / 252
    term MTM                N × (r_ticket − r_mark) × τ_rem × df(τ_rem)   (+ borrower)
    collateral needed       N / (1 − h) at dirty value

The §24.2 and §24.4 worked examples are the test oracle (tests/test_repo.py,
tests/test_specials.py): 10,360 bonds, 2,103.17 a day, 198.41 a day.
With ``funding_enabled`` off nothing here is ever called.
"""

from __future__ import annotations

import math
from typing import Any

from plugins.instruments.spec import InstrumentSpec

GATE = "funding_enabled"
CONTRACT = 1_000_000.0          # cash per contract (§24.1)
TICK = 0.01                     # 1 bp, the rate in percent
TICK_ORDER = 7                  # after bonds (1) … ETFs (5)
DAYS_PER_YEAR = 252
ON_YEARS = 1.0 / DAYS_PER_YEAR  # the overnight point of the curve

GC_ON = "REPO_GC_ON"
GC_1W = "REPO_GC_1W"
SPEC_ON = "REPO_SPEC_UST10Y_ON"
SPECIAL_BOND = "UST10Y"

#: symbol → definition (§24.1's table). term_days 0 = overnight (matures at
#: the next day-clock boundary).
REPOS: dict[str, dict[str, Any]] = {
    GC_ON: {"name": "GC repo overnight", "term_days": 0, "collateral": "GC",
            "color": "#67e8f9"},
    GC_1W: {"name": "GC repo 1 week", "term_days": 5, "collateral": "GC",
            "color": "#22d3ee"},
    SPEC_ON: {"name": "Special repo UST10Y overnight", "term_days": 0,
              "collateral": SPECIAL_BOND, "color": "#f472b6"},
}

#: General collateral, in the FIXED order the engine pledges it (§24.2 rule
#: 1: deterministic, so replays agree).
GC_ORDER: tuple[str, ...] = ("TBILL_1M", "TBILL_3M", "UST2Y", "UST5Y",
                             "UST10Y", "UST30Y")

#: Haircut per collateral class (§24.1; each >= HAIRCUT_FLOOR).
DEFAULT_HAIRCUTS: dict[str, float] = {"GOVT": 0.02, "TBILL": 0.01}
HAIRCUT_FLOOR = 0.01

SRF_SPREAD_BP = 25.0            # standing repo facility above p (§24.3)
RRP_SPREAD_BP = 5.0             # reverse repo below p
FAILS_CHARGE_REF = 0.03         # the TMPG fails-charge reference rate (§24.4)
SPECIAL_HOUSE_SPREAD_BP = 25.0  # the securities lender's spread on an uncovered short
SPECIAL_DEFAULTS: dict[str, float] = {"base_bp": 0.0, "k_bp": 500.0,
                                      "si_threshold": 0.20,
                                      "outstanding": 50_000.0}
MAX_REPO_LEVERAGE = 10.0        # open borrowing / net worth (§24.8)

#: Keys of the scenario's optional "funding" block (§24.12, §S).
BLOCK_KEYS: frozenset[str] = frozenset({
    "gc_spread_bp", "haircuts", "special", "mmf", "inflation",
    "max_repo_leverage", "margin_ticks", "list"})
SPECIAL_KEYS: frozenset[str] = frozenset({
    "symbol", "outstanding", "base_bp", "k_bp", "si_threshold"})
HAIRCUT_KEYS: frozenset[str] = frozenset(DEFAULT_HAIRCUTS)


# ---------------------------------------------------------------------------
# Specs
# ---------------------------------------------------------------------------

def handles(spec: InstrumentSpec | None) -> bool:
    """True for a repo spec."""
    return spec is not None and spec.asset_class == "repo"


def multiplier_for(term_days: int, notional: float = CONTRACT) -> float:
    """$ per 1.00 rate point over the contract's term (see the module
    docstring): N × max(1, term) / 252 / 100."""
    return round(float(notional) * max(1, int(term_days)) / DAYS_PER_YEAR / 100.0, 6)


def repo_spec(symbol: str, haircut: float | None = None) -> InstrumentSpec:
    """The §24.1 spec of one listed repo book."""
    d = REPOS[symbol]
    term = int(d["term_days"])
    h = DEFAULT_HAIRCUTS["GOVT"] if haircut is None else float(haircut)
    return InstrumentSpec(
        symbol, str(d["name"]), "repo", currency="USD",
        multiplier=multiplier_for(term), tick_size=TICK, lot_size=1,
        settlement="physical", margin_model="none",
        params={"term_days": term, "collateral": str(d["collateral"]),
                "haircut": h, "notional": CONTRACT, "gate": GATE})


def validate_params(spec: InstrumentSpec) -> None:
    """Raise ValueError if a repo spec cannot be listed (§24.1).

    Params: term_days (>= 0; 0 = overnight), collateral ("GC" or a bond
    symbol), haircut in [HAIRCUT_FLOOR, 1), notional > 0. A repo is a
    ticket ledger: settlement physical, no margin model.
    """
    p = spec.params
    sym = spec.symbol
    if spec.settlement != "physical":
        raise ValueError(f"{sym}: a repo settles through its ticket ledger (physical)")
    try:
        term = int(p["term_days"])
        h = float(p.get("haircut", DEFAULT_HAIRCUTS["GOVT"]))
        n = float(p.get("notional", CONTRACT))
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"{sym}: a repo needs numeric term_days, haircut, notional") from None
    if term < 0:
        raise ValueError(f"{sym}: term_days must be >= 0 (0 = overnight)")
    if not HAIRCUT_FLOOR <= h < 1:
        raise ValueError(f"{sym}: haircut must be in [{HAIRCUT_FLOOR}, 1)")
    if not n > 0:
        raise ValueError(f"{sym}: notional must be > 0")
    if not isinstance(p.get("collateral", "GC"), str) or not p.get("collateral", "GC"):
        raise ValueError(f"{sym}: collateral must be 'GC' or a bond symbol")


def notional_of(spec: InstrumentSpec) -> float:
    """Cash per contract."""
    return float(spec.params.get("notional", CONTRACT))


def is_special(spec: InstrumentSpec) -> bool:
    """True for a special (one-bond) repo."""
    return handles(spec) and spec.params.get("collateral", "GC") != "GC"


def is_overnight(spec: InstrumentSpec) -> bool:
    return int(spec.params.get("term_days", 0)) == 0


def eligible(spec: InstrumentSpec) -> tuple[str, ...]:
    """The collateral a ticket on `spec` may pledge, in pledge order."""
    coll = str(spec.params.get("collateral", "GC"))
    return GC_ORDER if coll == "GC" else (coll,)


def fill_cash(spec: InstrumentSpec, price: float, qty: int, market: Any = None) -> float:
    """Cash the BUYER pays for `qty` contracts: −qty × N (it receives the loan)."""
    return -float(qty) * notional_of(spec)


def position_value(spec: InstrumentSpec, qty: int, avg_cost: float, mark: float) -> float:
    """The principal: the borrower (qty > 0) owes N per contract, the lender
    is owed it. Interest and term MTM are per ticket (exchange/repo.py)."""
    return -float(qty) * notional_of(spec)


# ---------------------------------------------------------------------------
# Rates: the corridor, GC, term
# ---------------------------------------------------------------------------

def policy_rate(curve: Any) -> float:
    """p: the curve's overnight zero (flat from 3M until an O/N pillar)."""
    return float(curve.zero(ON_YEARS))


def corridor(p: float) -> tuple[float, float]:
    """(RRP, SRF) as fractions: p − 5 bp, p + 25 bp."""
    return p - RRP_SPREAD_BP / 1e4, p + SRF_SPREAD_BP / 1e4


def gc_rate(p: float, gc_spread_bp: float = 0.0, widen_bp: float = 0.0) -> float:
    """The GC overnight fair rate p + spread (+ a crisis widening), clamped
    into the corridor: with the SRF, GC can widen only to the backstop."""
    rrp, srf = corridor(p)
    return min(srf, max(rrp, p + (float(gc_spread_bp) + float(widen_bp)) / 1e4))


def term_rate(curve: Any, days: int, gc_spread_bp: float = 0.0,
              widen_bp: float = 0.0) -> float:
    """A term GC fair rate: curve.zero(days/252) + spread (+ widening)."""
    return float(curve.zero(days / DAYS_PER_YEAR)) + (float(gc_spread_bp)
                                                      + float(widen_bp)) / 1e4


def interest(notional: float, rate: float, days: float) -> float:
    """N × rate × days / 252 (rate a fraction)."""
    return float(notional) * float(rate) * float(days) / DAYS_PER_YEAR


def term_mtm(notional: float, r_ticket: float, r_mark: float, tau_rem: float,
             df: float) -> float:
    """A term ticket's mark-to-market to the BORROWER: N × (r_mark −
    r_ticket) × τ_rem × df(τ_rem). §24.2 rule 2 writes the lender's side,
    N × (r_ticket − r_mark) × τ × df; the borrower holds its negative and
    gains when rates rise (it locked the lower rate)."""
    return float(notional) * (float(r_mark) - float(r_ticket)) * float(tau_rem) * float(df)


# ---------------------------------------------------------------------------
# Collateral
# ---------------------------------------------------------------------------

def haircut_class(symbol: str) -> str:
    """"TBILL" for a bill, "GOVT" for everything else (§24.1)."""
    return "TBILL" if str(symbol).startswith("TBILL") else "GOVT"


def haircut_for(symbol: str, haircuts: dict[str, float] | None = None,
                mult: float = 1.0) -> float:
    """The haircut on `symbol` as collateral, × a crisis multiplier, floored
    at HAIRCUT_FLOOR and capped below 1."""
    table = dict(DEFAULT_HAIRCUTS)
    table.update(haircuts or {})
    h = float(table.get(haircut_class(symbol), table["GOVT"])) * float(mult)
    return min(0.95, max(HAIRCUT_FLOOR, h))


def collateral_value_needed(notional: float, haircut: float) -> float:
    """N / (1 − h): the dirty value of bonds that secures N."""
    return float(notional) / (1.0 - float(haircut))


def bonds_for(value: float, dirty_per_bond: float) -> int:
    """Whole bonds worth at least `value` at `dirty_per_bond` (rounded up)."""
    if dirty_per_bond <= 0:
        raise ValueError("dirty_per_bond must be > 0")
    return int(math.ceil(float(value) / float(dirty_per_bond) - 1e-9))


# ---------------------------------------------------------------------------
# Specials, squeezes, fails (§24.4)
# ---------------------------------------------------------------------------

def special_floor(p: float) -> float:
    """The lowest a special rate goes: −max(0, FAILS_CHARGE_REF − p)."""
    return -max(0.0, FAILS_CHARGE_REF - float(p))


def short_interest(short_bonds: float, outstanding: float) -> float:
    """SI: bonds held short across the market / bonds outstanding."""
    return max(0.0, float(short_bonds)) / float(outstanding) if outstanding > 0 else 0.0


def specialness_bp(si: float, gc: float, p: float, squeeze_bp: float = 0.0, *,
                   base_bp: float = SPECIAL_DEFAULTS["base_bp"],
                   k_bp: float = SPECIAL_DEFAULTS["k_bp"],
                   si_threshold: float = SPECIAL_DEFAULTS["si_threshold"]) -> float:
    """clamp(base + k × max(0, SI − thr) + squeeze, 0, GC − floor), in bp."""
    raw = float(base_bp) + float(k_bp) * max(0.0, float(si) - float(si_threshold)) \
        + float(squeeze_bp)
    cap = (float(gc) - special_floor(p)) * 1e4
    return min(max(0.0, cap), max(0.0, raw))


def special_rate(gc: float, specialness: float) -> float:
    """GC − specialness (both fractions / bp → fraction)."""
    return float(gc) - float(specialness) / 1e4


def squeeze_bp(peak_bp: float, elapsed: int, duration_ticks: int) -> float:
    """A repo_squeeze's add-on `elapsed` ticks after it fired: the full
    peak for `duration_ticks`, then a decay with half-life duration/2."""
    if elapsed < 0:
        return 0.0
    d = max(1, int(duration_ticks))
    if elapsed <= d:
        return float(peak_bp)
    return float(peak_bp) * 0.5 ** ((elapsed - d) / (d / 2.0))


def fails_charge(p: float, value: float, days: float = 1.0) -> float:
    """The daily fails charge the failing side pays: max(0, 3% − p) × value
    × days / 252 — zero whenever p >= 3% (failing is free)."""
    return max(0.0, FAILS_CHARGE_REF - float(p)) * float(value) * float(days) / DAYS_PER_YEAR


def special_short_charge(specialness_bp_: float, short_value: float,
                         ticks_per_day: int,
                         house_spread_bp: float = SPECIAL_HOUSE_SPREAD_BP) -> float:
    """Per tick, what an UNCOVERED short pays the securities lender:
    (specialness + 25 bp) × short value / (252 × TPD)."""
    return ((float(specialness_bp_) + float(house_spread_bp)) / 1e4 * float(short_value)
            / (DAYS_PER_YEAR * max(1, int(ticks_per_day))))


def fails_draw(ticket_id: str, pct: float, seed: Any = "") -> bool:
    """True when ticket `ticket_id` fails under a `fails {pct}` event:
    seeded by the ticket id, so every replay fails the same tickets."""
    import random
    return random.Random(f"fails:{seed}:{ticket_id}").random() < float(pct)


# ---------------------------------------------------------------------------
# The scenario block
# ---------------------------------------------------------------------------

def validate_block(raw: Any, where: str) -> dict[str, Any]:
    """Validate the scenario's "funding" block (structure; values are filled
    in by the engine). Unknown keys are errors naming the key."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: funding must be an object")
    bad = sorted(set(raw) - BLOCK_KEYS)
    if bad:
        raise ValueError(f"{where}: unknown funding key(s) {bad} — use "
                         f"{', '.join(sorted(BLOCK_KEYS))}")
    for key in ("gc_spread_bp", "max_repo_leverage", "margin_ticks"):
        if raw.get(key) is not None:
            try:
                float(raw[key])
            except (TypeError, ValueError):
                raise ValueError(f"{where}: funding.{key} must be a number") from None
    hc = raw.get("haircuts")
    if hc is not None:
        if not isinstance(hc, dict):
            raise ValueError(f"{where}: funding.haircuts must be an object")
        bad = sorted(set(hc) - HAIRCUT_KEYS)
        if bad:
            raise ValueError(f"{where}: unknown funding.haircuts key(s) {bad} — "
                             f"use {', '.join(sorted(HAIRCUT_KEYS))}")
        for k, v in hc.items():
            try:
                h = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"{where}: funding.haircuts[{k!r}] must be a number") from None
            if not HAIRCUT_FLOOR <= h < 1:
                raise ValueError(f"{where}: funding.haircuts[{k!r}] must be in "
                                 f"[{HAIRCUT_FLOOR}, 1) (the floor is 1%)")
    sp = raw.get("special")
    if sp is not None:
        if not isinstance(sp, dict):
            raise ValueError(f"{where}: funding.special must be an object")
        bad = sorted(set(sp) - SPECIAL_KEYS)
        if bad:
            raise ValueError(f"{where}: unknown funding.special key(s) {bad}")
        if sp.get("symbol", SPECIAL_BOND) != SPECIAL_BOND:
            raise ValueError(f"{where}: funding.special.symbol must be {SPECIAL_BOND} "
                             f"(the one special repo book in v1)")
        if sp.get("outstanding") is not None and not float(sp["outstanding"]) > 0:
            raise ValueError(f"{where}: funding.special.outstanding must be > 0")
    lst = raw.get("list")
    if lst is not None:
        if not isinstance(lst, list) or any(s not in REPOS for s in lst):
            raise ValueError(f"{where}: funding.list must name repo books from "
                             f"{sorted(REPOS)}")
    if raw.get("mmf") is not None:
        from plugins.instruments.mmf import validate_block as mmf_block
        mmf_block(raw["mmf"], where)
    if raw.get("inflation") is not None:
        from plugins.instruments.linkers import validate_block as infl_block
        infl_block(raw["inflation"], where)
    return raw


def unregister_all(registry: Any) -> None:
    """Remove every repo book from `registry` (tests)."""
    for sym in list(registry.securities):
        if handles(registry.spec_for(sym)):
            registry.unregister_security(sym)
