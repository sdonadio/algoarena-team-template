"""
exchange/firm_types/bank.py — the `bank` firm type (Part III, M19).

docs/MULTI_ASSET_IMPLEMENTATION.md §19. A bank is a firm whose broker seat is
its market-making desk, funded by house DEPOSITS and WHOLESALE money from the
house money market, which lends to other firms (its prime-brokerage clients)
against haircut collateral and must hold capital against risk-weighted
assets.

This module is the pure part:

    HAIRCUT_CLASSES        haircut default / floor / liquidation rank (§19.4)
    classify(spec)         an instrument → its exposure key
    Holding                one position as the margin and capital maths see it
    margin_excess()        E_c of a client (§19.4)
    compute_rwa()          RWA lines (§19.6), ratios(), bank_state()
    wholesale_rate()       the money-market rate (§19.3)
    BankFirm               the registered FirmType: terms, bounds, instructions,
                           the balance sheet (read from the engine's cache)

The stateful side (interest, margin calls, the waterfall, depositors, the
money market, events, resolution) is exchange/firm_types/bank_engine.py. The
engine — never the bank's code — computes margin, RWA and breaches: the
student's levers are prices and terms inside teacher-set bounds (§19.0).
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from exchange.firms import (BalanceSheet, Firm, FirmAction, FirmContext,
                            FirmError, FirmTypeBase, generic_sheet)

FLAG = "banks_enabled"
TYPE_NAME = "bank"


def _env_f(name: str, default: str) -> float:
    return float(os.environ.get(name, default))


def _env_i(name: str, default: str) -> int:
    return int(os.environ.get(name, default))


# ── Engine knobs (§19.2–§19.6; env overrides, scenario `firms.types.bank`
#    may override the per-bank terms). ─────────────────────────────────────
DEPOSIT_NOTICE_TICKS = _env_i("DEPOSIT_NOTICE_TICKS", "20")
MM_LIMIT_MULT = _env_f("MM_LIMIT_MULT", "10")
WHOLESALE_STRESS_BP = _env_f("WHOLESALE_STRESS_BP", "300")
MARGIN_CALL_TICKS = _env_i("MARGIN_CALL_TICKS", "20")
LIQ_SLICE_FRAC = _env_f("LIQ_SLICE_FRAC", "0.25")
BREACH_RESOLUTION_PERIODS = _env_i("BREACH_RESOLUTION_PERIODS", "2")
RESOLUTION_RATIO = _env_f("BANK_RESOLUTION_RATIO", "0.04")
DEPOSITOR_BETA = _env_f("DEPOSITOR_BETA", "200")
DEPOSITOR_KAPPA = _env_f("DEPOSITOR_KAPPA", "0.2")
MM_CALL_FRAC = _env_f("MM_CALL_FRAC", "0.5")
# Without rates_enabled there is no curve: the 3M zero is this flat rate.
FLAT_RATE = _env_f("BANK_FLAT_RATE", "0.045")
# Interest is computed every tick and POSTED (one journal line per account)
# every N ticks, so the journal and the tape are not flooded (1 = per tick).
INTEREST_POST_TICKS = max(1, _env_i("BANK_INTEREST_POST_TICKS", "10"))
LIQUIDITY_DEPOSIT_RUNOFF = 0.10            # deposits × 0.10 in the liquidity ratio

# Liquidity-ratio denominator "wholesale due within 2 periods": the house
# money market lends overnight, so all of it is due (§19.6).
G10_CCYS = frozenset({"USD", "EUR", "GBP", "JPY", "CHF"})
# Regions counted as emerging markets (M16 adds them; any spec may also
# carry params["em"] = true).
EM_REGIONS = frozenset(r.strip().upper() for r in os.environ.get(
    "BANK_EM_REGIONS",
    "EM,SAO_PAULO,MUMBAI,SHANGHAI,JOHANNESBURG,BRAZIL,INDIA,CHINA,SOUTH_AFRICA",
).split(",") if r.strip())

# Haircut class → (default, floor, liquidation rank) — §19.4's table.
HAIRCUT_CLASSES: dict[str, tuple[float, float, int]] = {
    "fx":        (0.05, 0.02, 1),   # cash in a free currency / fx spot
    "bond_govt": (0.04, 0.02, 2),
    "future":    (0.10, 0.05, 3),   # on initial margin posted
    "equity":    (0.25, 0.15, 4),   # G10 region
    "equity_em": (0.40, 0.30, 4),
    "bond_a":    (0.10, 0.05, 5),   # AAA–A
    "bond_bbb":  (0.15, 0.10, 5),
    "bond_hy":   (0.30, 0.20, 5),   # BB and below
    "option":    (0.50, 0.30, 6),   # long
    "cds":       (0.20, 0.10, 6),   # M21 §21.9: a CDS with positive value
    "swap":      (0.10, 0.05, 6),   # on dv01-based margin
    "mbs":       (0.15, 0.10, 7),   # mbs, abs tranche A
    "abs_b":     (0.30, 0.20, 7),
    "illiquid":  (1.00, 1.00, 8),   # abs tranche E, lp_stake, private (seized)
    # M22 §22.8: ETF shares (ARENA10_ETF / SEMI_ETF, UST_ETF, CORP_ETF).
    "etf_equity": (0.20, 0.10, 4),
    "etf_govt":   (0.05, 0.02, 2),
    "etf_corp":   (0.12, 0.08, 5),
    # M24 §24.8: T-bills, MMF shares (0.10 once the fund broke the buck) and
    # a repo ticket — the borrowed side enters E_c only for its haircut
    # shortfall (bank_engine.holdings_of), the lent side is cash owed back.
    "tbill":      (0.01, 0.01, 1),
    "mmf":        (0.02, 0.02, 1),
    "mmf_broken": (0.10, 0.10, 1),
    "repo":       (0.0, 0.0, 1),
    # M25 §25.6: convertibles and preferreds (rank 5, with the credit book).
    "convertible": (0.25, 0.15, 5),
    "preferred":   (0.30, 0.20, 5),
}
SEIZE_RANK = 8
# M26 §26.6: structured notes held as PB collateral — 0.40 (rank 6), 1.00
# when the note's issuer is the lending bank itself (wrong-way risk). Kept
# out of HAIRCUT_CLASSES so a bank's published haircut table (FirmState) is
# unchanged in every week; not teacher-overridable.
NOTE_HAIRCUT_CLASSES: dict[str, tuple[float, float, int]] = {
    "note":     (0.40, 0.30, 6),
    "note_own": (1.00, 1.00, 6),
}


def _hc_row(cls: str) -> tuple[float, float, int]:
    row = HAIRCUT_CLASSES.get(cls)
    return row if row is not None else NOTE_HAIRCUT_CLASSES[cls]

# Exposure key → (haircut class, risk weight). "future"/"swap" weigh their
# initial margin × 12.5; "option" its delta notional + |vega| × 25 (§19.6).
EXPOSURES: dict[str, tuple[str, float]] = {
    "fx_cash":      ("fx", 1.0),          # net open FX position
    "fx":           ("fx", 1.0),
    "bond_govt":    ("bond_govt", 0.0),   # GOVT in USD, EUR, GBP, JPY, CHF
    "bond_govt_em": ("bond_govt", 0.5),
    "bond_aa":      ("bond_a", 0.2),
    "bond_a":       ("bond_a", 0.5),
    "bond_bbb":     ("bond_bbb", 1.0),
    "bond_hy":      ("bond_hy", 1.5),
    "equity":       ("equity", 1.0),
    "equity_em":    ("equity_em", 1.5),
    "future":       ("future", 1.0),
    "swap":         ("swap", 1.0),
    "option":       ("option", 1.0),
    "mbs":          ("mbs", 0.2),
    "abs_a":        ("mbs", 0.2),
    "abs_b":        ("abs_b", 1.0),
    "abs_e":        ("illiquid", 12.5),
    "lp_stake":     ("illiquid", 4.0),
    "private":      ("illiquid", 4.0),
    # M21 §21.9: weighted at book level by exchange/credit_capital.cds_rwa
    # (sold protection at the issuer's BOND weight above, hedged bonds at
    # HEDGED_BOND_RW, other bought protection cds_lite × IM_MULT); the
    # per-holding term is 0, the weight 1.0 only marks it risk-bearing.
    "cds":          ("cds", 1.0),
    # M22 §22.8: risk weights LOOK THROUGH to the basket, weighted by basket
    # value — equities 100%, GOVT 0%, the corporate basket's ratings (AAA
    # 20%, A 50%, BBB 100%, BB 150%, one bond each at ≈ par) = 80%.
    "etf_equity":   ("etf_equity", 1.0),
    "etf_govt":     ("etf_govt", 0.0),
    "etf_corp":     ("etf_corp", 0.8),
    # M24 §24.5 / §24.8: bills 0%; cash lent in reverse repo against GOVT 0%
    # (other collateral would be 20% — the venue's repo books take only
    # GOVT); the pledged collateral keeps its own weight; MMF shares 20%.
    "bond_tbill":   ("tbill", 0.0),
    "repo":         ("repo", 0.0),
    "mmf":          ("mmf", 0.2),
    "mmf_broken":   ("mmf_broken", 0.2),
    # M25 §25.6: risk weights 100% (convertible) / 150% (preferred: junior).
    "convertible":  ("convertible", 1.0),
    "preferred":    ("preferred", 1.5),
    # M26 §26.6: a bank holding another bank's note — 100%.
    "note":         ("note", 1.0),
    "note_own":     ("note_own", 1.0),
}
HEDGED_BOND_RW = 0.20       # M21: a bond hedged by bought protection (CCP guarantee)
IM_MULT = 12.5              # market-risk proxy on futures / swaps
VEGA_ADDON = 25.0           # option vega add-on
PB_RW_COLLATERALISED = 0.20
PB_RW_UNCOLLATERALISED = 1.00

# Default terms (§19.1) and their teacher bounds.
DEFAULTS: dict[str, Any] = {
    "deposit_rate": None,              # None = zero(0.25) − 50bp, floored at 0
    "deposit_spread_bp": -50.0,
    "pb_spread_bp": 150.0,
    "haircuts": {},                    # overrides of HAIRCUT_CLASSES defaults
    "client_credit_mult": 3.0,         # credit limit = mult × client NAV
    "min_capital_ratio": 0.08,
    "buffer_ratio": 0.105,
    "min_leverage_ratio": 0.03,
    "wholesale_base_bp": 25.0,
    "stress_haircut_mult": 1.5,
    "initial_deposits": 30_000_000.0,
    "initial_deposits_mult": None,     # if set: deposits = mult × equity₀ (wins)
    "pb_spread_bounds_bp": [50.0, 500.0],
    "credit_mult_max": 5.0,
    "deposit_rate_cap_bp": 100.0,      # deposit rate ≤ zero(0.25) + 100bp
}
TEACHER_KEYS = frozenset(DEFAULTS) | {"pb"}
# Keys of `firms.types.bank` the ENGINE reads (bank_engine.py), not bank
# terms: dropped by validate_params when the block is merged into a bank's
# terms at incorporation.
ENGINE_KEYS = frozenset({"auto_banks", "banks", "pb_assign", "pb_pairs", "house_hf",
                         "desk_funding_frac"})


def haircut_floor(cls: str) -> float:
    return _hc_row(cls)[1]


def rank_of(cls: str) -> int:
    return _hc_row(cls)[2]


def default_haircuts() -> dict[str, float]:
    return {k: v[0] for k, v in HAIRCUT_CLASSES.items()}


def validate_haircuts(table: Mapping[str, Any]) -> dict[str, float]:
    """A full table from overrides; ValueError on an unknown class, a value
    below its floor or above 1.0 (§19.4 / §19.14 — no zero haircuts)."""
    if not isinstance(table, Mapping):
        raise ValueError("haircuts must map class → haircut")
    out = default_haircuts()
    for cls, h in table.items():
        if cls not in HAIRCUT_CLASSES:
            raise ValueError(f"unknown haircut class {cls!r} "
                             f"(classes: {', '.join(HAIRCUT_CLASSES)})")
        if isinstance(h, bool) or not isinstance(h, (int, float)) or math.isnan(h):
            raise ValueError(f"haircut {cls} must be a number")
        floor = haircut_floor(cls)
        if h < floor - 1e-12 or h > 1.0:
            raise ValueError(f"haircut {cls} {h:g} outside [{floor:g}, 1.0] "
                             "(its floor is the venue's)")
        out[cls] = float(h)
    return out


def effective_haircuts(table: Mapping[str, float], stress_mult: float = 1.0,
                       crisis_mult: float = 1.0) -> dict[str, float]:
    """min(1, h × stress × crisis), never below the floor (§19.5, §19.7)."""
    m = max(0.0, float(stress_mult)) * max(0.0, float(crisis_mult))
    return {cls: min(1.0, max(haircut_floor(cls), float(h) * m))
            for cls, h in table.items()}


# ── Classification ───────────────────────────────────────────────────────

def _is_em(spec: Any) -> bool:
    params = getattr(spec, "params", {}) or {}
    return bool(params.get("em")) or str(getattr(spec, "region", "US")).upper() in EM_REGIONS


def classify(spec: Any) -> str:
    """The exposure key of an instrument (EXPOSURES)."""
    ac = getattr(spec, "asset_class", "equity")
    params = getattr(spec, "params", {}) or {}
    if ac in ("lp_stake", "private"):
        return ac
    if ac in ("cds", "cds_index"):                 # M21
        return "cds"
    if ac in ("convertible", "preferred"):         # M25 §25.6
        return ac
    if ac == "note":                               # M26 §26.6
        return "note"
    if ac == "etf":                                # M22 §22.8
        if params.get("kind") == "bond":
            basket = params.get("basket") or {}
            return ("etf_govt" if all(str(s).startswith("UST") for s in basket)
                    else "etf_corp")
        return "etf_equity"
    if ac == "fx":
        return "fx"
    if ac == "repo":                               # M24
        return "repo"
    if ac == "fund":                               # M24 money-market fund
        import plugins.instruments.mmf as mmf
        return "mmf_broken" if mmf.NAV.get(getattr(spec, "symbol", ""), 1.0) < 1.0 else "mmf"
    if ac == "bond" and params.get("bill") and not params.get("cp"):
        return "bond_tbill"                        # M24 T-bills (CP: its rating)
    if ac == "bond":
        rating = str(params.get("rating", "GOVT")).upper()
        if rating == "GOVT":
            return "bond_govt" if getattr(spec, "currency", "USD") in G10_CCYS \
                and not _is_em(spec) else "bond_govt_em"
        if rating in ("AAA", "AA"):
            return "bond_aa"
        if rating == "A":
            return "bond_a"
        if rating == "BBB":
            return "bond_bbb"
        return "bond_hy"
    if ac == "future":
        return "future"
    if ac == "swap":
        return "swap"
    if ac == "option":
        return "option"
    if ac == "mbs":
        return "mbs"
    if ac == "abs":
        if params.get("residual"):
            return "abs_e"
        letter = str(getattr(spec, "symbol", "")).rsplit("_", 1)[-1].upper()
        if letter == "E":
            return "abs_e"
        if letter == "B":
            return "abs_b"
        return "abs_a"
    return "equity_em" if _is_em(spec) else "equity"


@dataclass(frozen=True)
class Holding:
    """One position as margin and capital see it (base currency)."""

    symbol: str
    key: str                      # EXPOSURES key
    qty: int = 0
    value: float = 0.0            # signed market value (margin-settled: unsettled variation)
    im: float = 0.0               # initial margin (margin-settled instruments)
    delta_notional: float = 0.0   # options: |delta| × underlying notional
    vega: float = 0.0             # options: vega per vol point × qty
    margin_settled: bool = False

    @property
    def hc_class(self) -> str:
        return EXPOSURES[self.key][0]

    @property
    def rank(self) -> int:
        return rank_of(self.hc_class)


def holding_contribution(h: Holding, haircuts: Mapping[str, float]) -> float:
    """One holding's term in E_c (§19.4): longs (1 − h)|v|, shorts
    −(1 + h)|v|; a margin-settled position its variation − IM × h."""
    hc = float(haircuts.get(h.hc_class, _hc_row(h.hc_class)[0]))
    if h.margin_settled:
        return h.value - h.im * hc
    if h.key == "cds":
        # M21 §21.9: positive value is collateral at (1 − h); a negative
        # value and the cds_lite requirement enter E_c in full as IM.
        return ((1.0 - hc) * h.value if h.value > 0 else h.value) - h.im
    if h.value >= 0:
        return (1.0 - hc) * h.value
    return -(1.0 + hc) * abs(h.value)


def margin_excess(cash_base: float, holdings: Iterable[Holding],
                  haircuts: Mapping[str, float]) -> float:
    """E_c = Σ cash + Σ_long (1−h)|v| − Σ_short (1+h)|v| − Σ IM × h_future."""
    return float(cash_base) + sum(holding_contribution(h, haircuts) for h in holdings)


def collateral_value(holdings: Iterable[Holding],
                     haircuts: Mapping[str, float]) -> float:
    """Σ_long (1 − h) · collateral — the collateralised cap of a PB loan."""
    total = 0.0
    for h in holdings:
        if h.margin_settled or h.value <= 0:
            continue
        hc = float(haircuts.get(h.hc_class, _hc_row(h.hc_class)[0]))
        total += (1.0 - hc) * h.value
    return total


# ── Capital (§19.6) ──────────────────────────────────────────────────────

def exposure_rwa(h: Holding) -> float:
    """RW × |exposure| for one holding."""
    rw = EXPOSURES[h.key][1]
    if h.key == "cds":
        return 0.0          # M21: book-level (compute_rwa's `credit` lines)
    if h.key in ("future", "swap"):
        return rw * h.im * IM_MULT
    if h.key == "option":
        return rw * abs(h.delta_notional) + abs(h.vega) * VEGA_ADDON
    return rw * abs(h.value)


def pb_rwa(drawn: float, collateral: float) -> tuple[float, float, float]:
    """(rwa, collateralised part, uncollateralised part) of one PB loan."""
    drawn = max(0.0, float(drawn))
    coll = min(drawn, max(0.0, float(collateral)))
    unc = drawn - coll
    return (PB_RW_COLLATERALISED * coll + PB_RW_UNCOLLATERALISED * unc, coll, unc)


def compute_rwa(holdings: Iterable[Holding], fx_open: float = 0.0,
                pb_loans: Iterable[tuple[float, float]] = (),
                credit: Mapping[str, float] | None = None) -> dict[str, float]:
    """RWA by line: one per exposure key, "fx_open", "pb_loans", "total".
    M21: `credit` adds the CDS book's lines (exchange/credit_capital.py)."""
    lines: dict[str, float] = {}
    for h in holdings:
        if h.key == "cds":
            continue
        lines[h.key] = lines.get(h.key, 0.0) + exposure_rwa(h)
    for k, v in (credit or {}).items():
        if v:
            lines[k] = lines.get(k, 0.0) + float(v)
    if fx_open:
        lines["fx_open"] = EXPOSURES["fx_cash"][1] * abs(float(fx_open))
    pb = 0.0
    for drawn, coll in pb_loans:
        pb += pb_rwa(drawn, coll)[0]
    if pb:
        lines["pb_loans"] = pb
    lines["total"] = sum(v for k, v in lines.items())
    return lines


def ratios(equity: float, rwa: float, total_assets: float,
           liquid: float, deposits: float, wholesale: float) -> dict[str, float]:
    """capital_ratio = equity / RWA, leverage_ratio = equity / total assets,
    liquidity_ratio = liquid / (deposits × 0.10 + wholesale); inf on a zero
    denominator."""
    def _div(a: float, b: float) -> float:
        return a / b if b > 0 else math.inf
    return {"capital_ratio": _div(equity, rwa),
            "leverage_ratio": _div(equity, total_assets),
            "liquidity_ratio": _div(liquid, deposits * LIQUIDITY_DEPOSIT_RUNOFF
                                    + wholesale)}


def bank_state(r: Mapping[str, float], params: Mapping[str, Any]) -> str:
    """"active" | "warning" | "breach" from the three ratios (§19.6)."""
    mn = float(params.get("min_capital_ratio", DEFAULTS["min_capital_ratio"]))
    buf = float(params.get("buffer_ratio", DEFAULTS["buffer_ratio"]))
    lev = float(params.get("min_leverage_ratio", DEFAULTS["min_leverage_ratio"]))
    if (r["capital_ratio"] < mn or r["leverage_ratio"] < lev
            or r["liquidity_ratio"] < 1.0):
        return "breach"
    if r["capital_ratio"] < buf:
        return "warning"
    return "active"


def wholesale_rate(r3m: float, base_bp: float, ratio: float, buffer: float,
                   crisis_bp: float = 0.0) -> float:
    """zero(0.25) + base + STRESS × max(0, 1 − ratio/buffer) + crisis (§19.3)."""
    stress = 0.0 if math.isinf(ratio) or buffer <= 0 else max(0.0, 1.0 - ratio / buffer)
    return (float(r3m) + float(base_bp) / 1e4
            + WHOLESALE_STRESS_BP / 1e4 * stress + float(crisis_bp) / 1e4)


def zero_3m(ctx: FirmContext | None) -> float:
    """The 3M zero off the live curve, else FLAT_RATE (no rates week)."""
    curve = getattr(ctx, "curve", None) if ctx is not None else None
    if curve is not None:
        try:
            return float(curve.zero(0.25))
        except Exception:
            pass
    return FLAT_RATE


def deposit_rate_of(firm: Firm, r3m: float) -> float:
    st = firm.state
    if st.get("deposit_rate") is not None:
        return float(st["deposit_rate"])
    p = firm.params
    if p.get("deposit_rate") is not None:
        return float(p["deposit_rate"])
    return max(0.0, r3m + float(p.get("deposit_spread_bp", -50.0)) / 1e4)


def deposit_rate_bounds(firm: Firm, r3m: float) -> tuple[float, float]:
    return 0.0, r3m + float(firm.params.get("deposit_rate_cap_bp", 100.0)) / 1e4


def pb_spread_bp_of(firm: Firm) -> float:
    v = firm.state.get("pb_spread_bp")
    return float(v if v is not None else firm.params.get("pb_spread_bp", 150.0))


def haircuts_of(firm: Firm) -> dict[str, float]:
    table = firm.state.get("haircuts")
    if isinstance(table, dict) and table:
        return {**default_haircuts(), **{k: float(v) for k, v in table.items()}}
    return validate_haircuts(firm.params.get("haircuts") or {})


def _note_liability(firm: Firm, liabilities: dict[str, float]) -> None:
    """M26 §26.3/§26.2: notes outstanding at RISK-FREE fair value (no DVA:
    the bank books no gain when its own credit worsens). Absent until the
    bank has issued, so every other balance sheet is unchanged."""
    book = firm.state.get("structured")
    if isinstance(book, dict) and book.get("fair"):
        liabilities["structured_notes"] = float(book["fair"])


def mm_refuses(firm: Firm) -> bool:
    """The money market stops lending below the minimum CAPITAL ratio
    (§19.3) and to a bank in resolution. A liquidity-only breach still
    borrows: that is the liquidity-failure path's first step (§19.2)."""
    if firm.status == "resolution" or firm.state.get("bank_state") == "resolution":
        return True
    ratio = (firm.state.get("bank_calc") or {}).get("capital_ratio")
    if ratio is None:
        return False
    return float(ratio) < float(firm.params.get("min_capital_ratio", 0.08))


def _num(params: Mapping[str, Any], key: str) -> float:
    try:
        v = float(params.get(key))
    except (TypeError, ValueError):
        raise FirmError("FIRM_BAD_INSTRUCTION", f"{key} must be a number")
    if math.isnan(v) or math.isinf(v):
        raise FirmError("FIRM_BAD_INSTRUCTION", f"{key} must be finite")
    return v


# ── The registered type ──────────────────────────────────────────────────

class BankFirm(FirmTypeBase):
    """§19.1. Seats: the broker seat is the market-making desk; trader seats
    are a prop desk; an exchange seat may belong to the bank too."""

    name = TYPE_NAME
    flag = FLAG
    instructions = frozenset({"allocate", "set_deposit_rate", "set_pb_terms",
                              "borrow_wholesale", "repay_wholesale",
                              "accept_client", "drop_client"})
    house_instructions = frozenset({"deposit", "withdraw", "lend"})
    # The bank emits CAPITAL_WARNING / CAPITAL_BREACH on its own thresholds
    # (buffer / minimum ratio), not M17's generic "within 25%" rule.
    own_capital_events = True

    def validate_params(self, params: dict) -> dict:
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        params = {k: v for k, v in params.items() if k not in ENGINE_KEYS}
        unknown = set(params) - TEACHER_KEYS
        if unknown:
            raise ValueError(f"unknown bank term(s) {sorted(unknown)}")
        out = {**DEFAULTS, **params}
        for key in ("min_capital_ratio", "buffer_ratio", "min_leverage_ratio",
                    "wholesale_base_bp", "stress_haircut_mult",
                    "initial_deposits", "client_credit_mult", "pb_spread_bp",
                    "deposit_spread_bp", "credit_mult_max", "deposit_rate_cap_bp"):
            v = out[key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or math.isnan(v):
                raise ValueError(f"{key} must be a number")
            out[key] = float(v)
        for key in ("min_capital_ratio", "buffer_ratio", "min_leverage_ratio",
                    "initial_deposits", "client_credit_mult"):
            if out[key] < 0:
                raise ValueError(f"{key} must be >= 0")
        if out["buffer_ratio"] < out["min_capital_ratio"]:
            raise ValueError("buffer_ratio must be >= min_capital_ratio")
        if out["stress_haircut_mult"] < 1.0:
            raise ValueError("stress_haircut_mult must be >= 1")
        lo, hi = (float(x) for x in out["pb_spread_bounds_bp"])
        out["pb_spread_bounds_bp"] = [lo, hi]
        if not lo <= out["pb_spread_bp"] <= hi:
            raise ValueError(f"pb_spread_bp {out['pb_spread_bp']:g} outside "
                             f"[{lo:g}, {hi:g}]")
        if out["client_credit_mult"] > out["credit_mult_max"]:
            raise ValueError("client_credit_mult above credit_mult_max")
        if out["initial_deposits_mult"] is not None:
            m = out["initial_deposits_mult"]
            if isinstance(m, bool) or not isinstance(m, (int, float)) or m < 0:
                raise ValueError("initial_deposits_mult must be a number >= 0")
            out["initial_deposits_mult"] = float(m)
        if out["deposit_rate"] is not None:
            dr = float(out["deposit_rate"])
            if dr < 0:
                raise ValueError("deposit_rate must be >= 0")
            out["deposit_rate"] = dr
        out["haircuts"] = validate_haircuts(out.get("haircuts") or {})
        return out

    # The balance sheet: the engine fills firm.state["bank_calc"] every tick
    # (it has the specs and the clients' seats); the sheet only reads it.
    def revalue(self, firm: Firm, ctx: FirmContext) -> BalanceSheet:
        calc = firm.state.get("bank_calc")
        if not isinstance(calc, dict):
            sheet = generic_sheet(firm, ctx)
            sheet.liabilities["deposits"] = float(firm.state.get("deposits", 0.0))
            sheet.liabilities["wholesale"] = float(firm.state.get("wholesale", 0.0))
            _note_liability(firm, sheet.liabilities)          # M26
            return sheet
        treasury = sum(float(a) * ctx.rate_to_base(c)
                       for c, a in firm.treasury_by_ccy.items())
        desk = prop = deficits = gross = 0.0
        for bot in firm.seats:
            v = ctx.seat_view(bot)
            if not v.connected:
                continue
            if v.role == "broker":
                desk += max(0.0, v.net_worth)
            else:
                prop += max(0.0, v.net_worth)
            deficits += max(0.0, -v.net_worth)
            gross += v.gross
        assets = {"cash": treasury, "desk": desk, "prop": prop,
                  "pb_loans": float(calc.get("pb_loans", 0.0))}
        liabilities = {"deposits": float(firm.state.get("deposits", 0.0)),
                       "wholesale": float(firm.state.get("wholesale", 0.0))}
        if deficits:
            liabilities["seat_deficits"] = deficits
        _note_liability(firm, liabilities)                    # M26
        return BalanceSheet(assets=assets, liabilities=liabilities,
                            rwa=float(calc.get("rwa", 0.0)), gross=gross)

    def aum(self, firm: Firm, ctx: FirmContext) -> float:
        """Bank AUM = total assets (§17.6)."""
        return firm.balance_sheet.total_assets

    def capital_requirement(self, firm: Firm, ctx: FirmContext) -> float:
        """Published requirement = min_capital_ratio × RWA (§19.6)."""
        return float(firm.params.get("min_capital_ratio", 0.08)) * firm.balance_sheet.rwa

    def fee_schedule(self, firm: Firm, ctx: FirmContext) -> dict[str, float]:
        r = zero_3m(ctx)
        return {"deposit_rate": round(deposit_rate_of(firm, r), 6),
                "pb_rate": round(r + pb_spread_bp_of(firm) / 1e4, 6),
                "wholesale_rate": round(float(firm.state.get("wholesale_rate", 0.0)), 6)}

    def extra(self, firm: Firm, ctx: FirmContext) -> dict[str, Any]:
        calc = firm.state.get("bank_calc") or {}
        r = zero_3m(ctx)
        return {"bank": True,
                "rwa": round(float(calc.get("rwa", 0.0)), 2),
                "rwa_lines": {k: round(v, 2) for k, v in (calc.get("rwa_lines") or {}).items()},
                "ratio": calc.get("capital_ratio"),
                "leverage_ratio": calc.get("leverage_ratio"),
                "liquidity_ratio": calc.get("liquidity_ratio"),
                "bank_state": firm.state.get("bank_state", "active"),
                "thresholds": {k: firm.params.get(k) for k in
                               ("min_capital_ratio", "buffer_ratio",
                                "min_leverage_ratio")},
                "deposits": round(float(firm.state.get("deposits", 0.0)), 2),
                "deposit_rate": round(deposit_rate_of(firm, r), 6),
                "wholesale": round(float(firm.state.get("wholesale", 0.0)), 2),
                "wholesale_rate": round(float(firm.state.get("wholesale_rate", 0.0)), 6),
                "withdrawals_due": [dict(w) for w in firm.state.get("withdrawals") or []][:20],
                "clients": dict(calc.get("clients") or {}),
                "offers": list(firm.state.get("offers") or []),
                "haircuts": haircuts_of(firm),
                "stressed": bool(firm.state.get("stressed")),
                "pb_spread_bp": pb_spread_bp_of(firm),
                # M26 §26.5: the structured book (only once the bank issued).
                **({"structured": firm.state["structured"]}
                   if firm.state.get("structured") else {})}

    # ── Instructions (§19.1) — bounds checked here, server-side ─────────
    def on_instruction(self, firm: Firm, sender: str, action: str, params: dict,
                       ctx: FirmContext) -> list[FirmAction]:
        p = firm.params
        st = firm.state
        r = zero_3m(ctx)
        if action == "set_deposit_rate":
            rate = _num(params, "rate")
            lo, hi = deposit_rate_bounds(firm, r)
            if not lo - 1e-12 <= rate <= hi + 1e-12:
                raise FirmError("FIRM_BAD_INSTRUCTION",
                                f"deposit rate {rate:.4%} outside [{lo:.4%}, {hi:.4%}]")
            return [FirmAction("set_state", data={"deposit_rate": rate},
                               note=f"deposit rate {rate:.4%} by {sender}")]
        if action == "set_pb_terms":
            out: dict[str, Any] = {}
            if "spread_bp" in params:
                bp = _num(params, "spread_bp")
                lo, hi = p.get("pb_spread_bounds_bp", [50.0, 500.0])
                if not float(lo) <= bp <= float(hi):
                    raise FirmError("FIRM_BAD_INSTRUCTION",
                                    f"pb spread {bp:g}bp outside [{lo:g}, {hi:g}]")
                out["pb_spread_bp"] = bp
            if "haircuts" in params:
                try:
                    table = validate_haircuts({**haircuts_of(firm),
                                               **dict(params["haircuts"] or {})})
                except (TypeError, ValueError) as exc:
                    raise FirmError("FIRM_BAD_INSTRUCTION", str(exc))
                out["haircuts"] = table
            if "credit_limit" in params or "client" in params:
                client = str(params.get("client") or "")
                if client not in (st.get("clients") or []):
                    raise FirmError("FIRM_BAD_INSTRUCTION",
                                    f"{client!r} is not a client of {firm.id}")
                if "credit_limit" not in params:
                    raise FirmError("FIRM_BAD_INSTRUCTION",
                                    "client needs a credit_limit")
                lim = _num(params, "credit_limit")
                nav = float(((st.get("bank_calc") or {}).get("clients") or {})
                            .get(client, {}).get("nav", 0.0))
                cap = float(p.get("credit_mult_max", 5.0)) * max(0.0, nav)
                if lim < 0 or lim > cap + 1e-6:
                    raise FirmError("FIRM_BAD_INSTRUCTION",
                                    f"credit limit {lim:,.0f} outside "
                                    f"[0, {cap:,.0f}] (5 × client NAV)")
                limits = dict(st.get("credit_limits") or {})
                limits[client] = lim
                out["credit_limits"] = limits
            if not out:
                raise FirmError("FIRM_BAD_INSTRUCTION",
                                "set_pb_terms needs spread_bp, haircuts or "
                                "client + credit_limit")
            return [FirmAction("set_state", data=out, note=f"pb terms by {sender}")]
        if action == "borrow_wholesale":
            amount = _num(params, "amount")
            if amount <= 0:
                raise FirmError("FIRM_BAD_INSTRUCTION", "amount must be > 0")
            return self._borrow(firm, amount, note=f"borrow_wholesale by {sender}")
        if action == "repay_wholesale":
            amount = _num(params, "amount")
            w = float(st.get("wholesale", 0.0))
            if amount <= 0:
                raise FirmError("FIRM_BAD_INSTRUCTION", "amount must be > 0")
            amount = min(amount, w)
            if amount <= 0:
                raise FirmError("FIRM_BAD_INSTRUCTION", f"{firm.id} owes no wholesale funding")
            if firm.treasury_by_ccy.get("USD", 0.0) + 1e-9 < amount:
                raise FirmError("FIRM_BAD_INSTRUCTION",
                                f"treasury holds {firm.treasury_by_ccy.get('USD', 0.0):,.2f} "
                                f"USD — cannot repay {amount:,.2f}")
            return [FirmAction("transfer", amount, "USD", src=f"treasury:{firm.id}",
                               dst="house:mm", note="repay wholesale"),
                    FirmAction("set_state", data={"wholesale": w - amount})]
        if action == "accept_client":
            client = str(params.get("firm_id") or "")
            offers = list(st.get("offers") or [])
            if client not in offers:
                raise FirmError("FIRM_BAD_INSTRUCTION",
                                f"no prime-brokerage offer for {client!r} — the "
                                "teacher pairs a client with set_prime_broker first")
            offers.remove(client)
            clients = list(st.get("clients") or []) + [client]
            return [FirmAction("set_state", data={"offers": offers, "clients": clients},
                               note=f"accept client {client}")]
        if action == "drop_client":
            client = str(params.get("firm_id") or "")
            if client not in (st.get("clients") or []):
                raise FirmError("FIRM_BAD_INSTRUCTION", f"{client!r} is not a client")
            drops = sorted(set(st.get("pending_drops") or []) | {client})
            return [FirmAction("set_state", data={"pending_drops": drops},
                               note=f"drop client {client} at the next period close")]
        # ── house-only ───────────────────────────────────────────────
        if action == "deposit":
            amount = _num(params, "amount")
            if amount <= 0:
                raise FirmError("FIRM_BAD_INSTRUCTION", "amount must be > 0")
            return [FirmAction("transfer", amount, "USD", src="house:depositors",
                               dst=f"treasury:{firm.id}", note=f"deposit by {sender}"),
                    FirmAction("set_state", data={
                        "deposits": float(st.get("deposits", 0.0)) + amount})]
        if action == "withdraw":
            amount = _num(params, "amount")
            if amount <= 0:
                raise FirmError("FIRM_BAD_INSTRUCTION", "amount must be > 0")
            pending = sum(float(w["amount"]) for w in st.get("withdrawals") or [])
            amount = min(amount, max(0.0, float(st.get("deposits", 0.0)) - pending))
            if amount <= 0:
                raise FirmError("FIRM_BAD_INSTRUCTION", "nothing left to withdraw")
            due = int(ctx.tick) + DEPOSIT_NOTICE_TICKS
            queue = list(st.get("withdrawals") or []) + [
                {"amount": round(amount, 6), "due_tick": due, "by": sender}]
            return [FirmAction("set_state", data={"withdrawals": queue},
                               note=f"withdrawal {amount:,.2f} due t{due}")]
        if action == "lend":
            amount = _num(params, "amount")
            if amount <= 0:
                raise FirmError("FIRM_BAD_INSTRUCTION", "amount must be > 0")
            return self._borrow(firm, amount, note=f"money-market lend by {sender}")
        raise FirmError("FIRM_UNKNOWN_ACTION", f"bank firms take no {action!r}")

    def _borrow(self, firm: Firm, amount: float, note: str) -> list[FirmAction]:
        st = firm.state
        if mm_refuses(firm):
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"the money market does not lend to {firm.id} below its "
                            "minimum capital ratio")
        if st.get("mm_closed"):
            raise FirmError("FIRM_BAD_INSTRUCTION", "the money market is closed to "
                            f"{firm.id} this period")
        w = float(st.get("wholesale", 0.0))
        limit = MM_LIMIT_MULT * max(0.0, firm.balance_sheet.equity)
        if w + amount > limit + 1e-6:
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"wholesale {w:,.0f} + {amount:,.0f} over the money-market "
                            f"limit {limit:,.0f} ({MM_LIMIT_MULT:g} × equity)")
        return [FirmAction("transfer", amount, "USD", src="house:mm",
                           dst=f"treasury:{firm.id}", note=note),
                FirmAction("set_state", data={"wholesale": w + amount})]

    def initial_state(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        """Deposits placed by the house depositors at incorporation (§19.2)."""
        d0 = float(firm.params.get("initial_deposits", 0.0))
        if firm.params.get("initial_deposits_mult"):
            # Scale-free alternative (teacher knob): deposits = mult × the
            # bank's equity once its seats have capital — placed by the
            # engine (BankEngine._place_scaled_deposits), so a venue whose
            # seats start with 100k does not open every bank in a leverage
            # breach.
            d0 = 0.0
        acts: list[FirmAction] = [FirmAction("set_state", data={
            "deposits": 0.0, "wholesale": 0.0, "clients": [], "offers": [],
            "credit_limits": {}, "withdrawals": [], "bank_state": "active",
            "stressed": False, "breach_periods": 0, "margin_calls": {}})]
        if d0 > 0:
            acts += [FirmAction("transfer", d0, "USD", src="house:depositors",
                                dst=f"treasury:{firm.id}", note="initial deposits"),
                     FirmAction("set_state", data={"deposits": d0})]
        return acts


def register(registry: Any) -> None:
    """Register `bank` once (idempotent)."""
    if TYPE_NAME not in getattr(registry, "firm_types", {}):
        registry.register_firm_type(TYPE_NAME, BankFirm())
