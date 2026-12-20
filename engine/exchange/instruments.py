"""
exchange/instruments.py — the instrument dispatch.

One module, pure functions, no I/O. Everywhere the exchange used to ask "is
this symbol a future?" it now asks the symbol's InstrumentSpec
(plugins/instruments/spec.py) through one of the predicates below, so a new
asset class is a new spec — not a new `if` in exchange/server.py.

Back-compat rules (docs/MULTI_ASSET_IMPLEMENTATION.md §8.3):

* A symbol with no registered spec is a plain USD equity, which keeps IPO
  listings and tests that never registered a spec working.
* A symbol named in config.FUTURES (env FUTURES, default ARENA10) that has no
  future spec of its own is a flat-margin, variation-settled future, so the
  FUTURES env var keeps meaning what it meant.
* Everything numeric that used to be a config global (futures margin, the
  settlement cadence, the mid-blend weights) is still read from config LIVE,
  never captured at import.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Callable, Mapping

import exchange.config as config
from plugins.instruments.spec import (  # noqa: F401  (CLASS_ALIASES re-exported)
    CLASS_ALIASES,
    InstrumentSpec,
    equity_spec,
    future_spec,
)

# Scenario flag that unlocks trading in each class. A spec can name its own
# gate in params["gate"] (M9: commodity futures use "commodities_enabled").
CLASS_GATES: dict[str, str] = {
    "future": "futures_enabled", "option": "options_enabled",
    "bond": "rates_enabled", "swap": "swaps_enabled", "fx": "fx_enabled",
    "mbs": "securitized_enabled", "abs": "securitized_enabled",
    "lp_stake": "private_capital_enabled",          # M20 LP units on the CLOB
    "cds": "credit_derivs_enabled", "cds_index": "credit_derivs_enabled",  # M21
    "etf": "etfs_enabled",                                                  # M22
    "varswap": "vol_products_enabled",    # M23 (VX: params["gate"], FUTURES_LOCKED)
    "repo": "funding_enabled", "fund": "funding_enabled",                    # M24
    "convertible": "hybrids_enabled", "preferred": "hybrids_enabled",      # M25
    "note": "structured_enabled",         # M26 (NOTE_LOCKED)
    "combo": "combos_enabled",              # M27 (COMBO_LOCKED; never registered)
}

# Reject code per class when its gate is shut. The future's code predates the
# spec dispatch and is on the wire (and in student bots), so it keeps its
# historical spelling; every other class is "<CLASS>_LOCKED" (M21: the index
# shares the single name's CDS_LOCKED).
_LOCK_CODES: dict[str, str] = {"future": "FUTURES_LOCKED", "cds_index": "CDS_LOCKED"}

# M21 §21.3: credit default swaps — single names and the index.
CDS_CLASSES: frozenset[str] = frozenset({"cds", "cds_index"})

# M12: classes that are contracts rather than owned inventory (no borrow, no
# locate, no short-sale rule) and classes whose mark is a model value. M21:
# a CDS is a contract marked at its model spread (blend 0, no fair-move
# clamp, no LULD — a credit event gaps the spread).
# M23: a variance swap is a contract marked at its model (seasoned) strike.
_CONTRACT_CLASSES: frozenset[str] = frozenset({"option", "swap", "varswap"}) | CDS_CLASSES
_MODEL_MARKED: frozenset[str] = frozenset({"option", "swap", "varswap"}) | CDS_CLASSES
# M24 §24.1: a repo book is a ticket ledger (a secured loan, not a share —
# no borrow, no locate) marked at its model rate (the corridor / GC / the
# special); a money-market fund share is never on a book at all.
REPO_CLASSES: frozenset[str] = frozenset({"repo"})
_CONTRACT_CLASSES = _CONTRACT_CLASSES | REPO_CLASSES
_MODEL_MARKED = _MODEL_MARKED | REPO_CLASSES
# M26: a structured note is a fully paid cash instrument (inventory, not a
# contract) marked at the engine's holder value — blend 0, no fair-move
# clamp, no LULD (a knock-in gaps it).
_MODEL_MARKED = _MODEL_MARKED | {"note"}

# Per-class position-limit key when it differs from the class (M21: the
# index counts against position_limits["cds"]).
LIMIT_CLASS: dict[str, str] = {"cds_index": "cds"}


def limit_class(spec: InstrumentSpec) -> str:
    """The position_limits key a spec's per-symbol limit is read from."""
    cls = CLASS_ALIASES.get(spec.asset_class, spec.asset_class)
    return LIMIT_CLASS.get(cls, cls)
# M13: model-marked cash instruments, priced off the curve like a bond.
_SECURITIZED: frozenset[str] = frozenset({"mbs", "abs"})
# M25: convertibles and preferreds — cash inventory marked off a model (the
# TF lattice / yield to worst) blended with the book like a bond; no LULD
# (a convertible moves with its delta and gamma, a call notice gaps it).
HYBRID_CLASSES: frozenset[str] = frozenset({"convertible", "preferred"})


def uses_price_breakers(spec: InstrumentSpec) -> bool:
    """Whether LULD-style per-symbol halts and the market-wide average apply.

    Not to options or swaps (M12): an out-of-the-money option moves tens of
    percent on a small move in its underlying — that is what it is for — and
    halting it (or counting it in the market-wide average) would halt the
    market on gamma, not on news. Nor to the VX futures (M23): their mark is
    the surface's forward variance, which a vol spike moves 40–50% in one
    tick — the lesson, not a malfunction (real VIX futures are not under LULD).
    """
    return (spec.asset_class not in _MODEL_MARKED and not spec.params.get("vx")
            and spec.asset_class not in HYBRID_CLASSES)


# ---------------------------------------------------------------------------
# Spec lookup
# ---------------------------------------------------------------------------

@lru_cache(maxsize=None)
def _default_equity(symbol: str) -> InstrumentSpec:
    return equity_spec(symbol, symbol)


@lru_cache(maxsize=None)
def _legacy_future(symbol: str) -> InstrumentSpec:
    """The spec of a symbol listed as a future only through config.FUTURES."""
    return future_spec(symbol, symbol, underlying=symbol, multiplier=1.0,
                       tick_size=0.01, margin_model="flat_per_contract")


def spec_of(registry: Any, symbol: str) -> InstrumentSpec:
    """Spec for a symbol; an unknown symbol is treated as a plain USD equity
    (keeps IPO listings and tests that never registered a spec working)."""
    s = registry.spec_for(symbol) if registry is not None else None
    if (s is None or s.asset_class == "equity") and config.is_future(symbol):
        return _legacy_future(symbol)
    return s or _default_equity(symbol)


def spec_for_symbol(symbol: str) -> InstrumentSpec:
    """spec_of() against the global registry.

    The fallback for callers that hold no spec table (a Portfolio method
    called without `specs`, an offline script). The exchange itself passes
    its own table and never takes this path per call.
    """
    from plugins import arena
    return spec_of(arena, symbol)


class SpecTable(dict):
    """symbol → InstrumentSpec for one venue, filled lazily from its registry.

    The server builds one and passes it to every Portfolio method, so specs
    are resolved once per symbol rather than per call. A listing or delisting
    calls refresh() for the symbol so a re-registered spec is picked up.
    """

    def __init__(self, registry: Any) -> None:
        super().__init__()
        self.registry = registry
        # M12: the venue's OptionsEngine (exchange/options_engine.py), read
        # by the span_lite margin scan and PortfolioUpdate.greeks. None on a
        # table that no venue owns (offline tools, tests).
        self.analytics: Any = None

    def __missing__(self, symbol: str) -> InstrumentSpec:
        spec = spec_of(self.registry, symbol)
        self[symbol] = spec
        return spec

    def refresh(self, symbol: str | None = None) -> None:
        """Forget one symbol's cached spec (or all of them)."""
        if symbol is None:
            self.clear()
        else:
            self.pop(symbol, None)


def lookup(specs: Mapping[str, InstrumentSpec] | None,
           symbol: str) -> InstrumentSpec:
    """The spec for `symbol` from `specs`, falling back to the registry."""
    if specs is not None:
        try:
            return specs[symbol]
        except KeyError:
            pass
    return spec_for_symbol(symbol)


# ---------------------------------------------------------------------------
# Accounting dispatch
# ---------------------------------------------------------------------------

# Per-class cash hooks (M10+). A class with no entry settles and values
# exactly as before: notional = price × qty × multiplier.
#   FILL_CASH[cls](spec, price, qty, market) -> cash that changes hands
#   POSITION_VALUE[cls](spec, qty, avg_cost, mark) -> net-worth contribution
# M10 registers "bond" (dirty cash: the buyer pays accrued; a held bond is
# worth clean + accrued) at the bottom of this module.
FILL_CASH: dict[str, Callable[..., float]] = {}
POSITION_VALUE: dict[str, Callable[..., float]] = {}


def fill_cash(spec: InstrumentSpec, price: float, qty: int,
              market: Any = None) -> float:
    """Cash for `qty` units at `price` (§10.3): the class hook (bonds: dirty
    cash), else price × qty × multiplier."""
    hook = FILL_CASH.get(spec.asset_class)
    if hook is not None:
        return hook(spec, price, qty, market)
    return spec.notional(price, qty)


def apply_fill(portfolio: Any, spec: InstrumentSpec, side: str, price: float,
               qty: int, fee: float, rebate: float = 0.0) -> None:
    """Book one side of a fill on `portfolio` the way `spec` settles."""
    if spec.settlement == "cash_tn":
        # M16 §16.6: EM equity — position now, cash T+N (pending leg).
        import exchange.local_settlement as local_settlement
        local_settlement.apply_lagged_fill(portfolio, spec, side, price, qty,
                                           fee, rebate)
        return
    if spec.asset_class == "fx" and spec.params.get("pair_kind") == "ndf":
        # M16 §16.4: an NDF is USD variation margin, no currency leg.
        import exchange.fx_settlement as fx_settlement
        fx_settlement.apply_ndf_fill(portfolio, spec, side, price, qty,
                                     fee, rebate)
        return
    if spec.asset_class == "fx":
        # M11: FX spot books T+2 currency legs, an FX forward books only the
        # position (exchange/fx_settlement.py).
        import exchange.fx_settlement as fx_settlement
        if spec.settlement == "cash_t2":
            fx_settlement.apply_t2_fill(portfolio, spec, side, price, qty,
                                        fee, rebate)
        else:
            fx_settlement.apply_forward_fill(portfolio, spec, side, price,
                                             qty, fee, rebate)
        return
    if spec.is_margin_settled:
        portfolio.apply_margin_fill(spec, price, qty, side, fee, rebate)
    elif side == "buy":
        portfolio.apply_buy(spec, price, qty, fee, rebate)
    else:
        portfolio.apply_sell(spec, price, qty, fee, rebate)
    # A class whose cash differs from its quoted notional (a bond's accrued
    # interest) settles the difference here; position and avg_cost stay in
    # quoted (clean) terms.
    if spec.asset_class in FILL_CASH and not spec.is_margin_settled:
        extra = fill_cash(spec, price, qty) - spec.notional(price, qty)
        if extra:
            portfolio._credit(spec.currency, -extra if side == "buy" else extra)


def position_value(spec: InstrumentSpec, qty: int, avg_cost: float,
                   mark: float) -> float:
    """Contribution to net worth in the spec's currency."""
    if spec.asset_class == "fx":
        # M11: a spot pair's value IS its pending legs (then its cash) —
        # Portfolio.net_worth adds those; a forward is its unsettled MTM.
        if spec.settlement == "cash_t2":
            return 0.0
        if spec.params.get("pair_kind") == "ndf":           # M16: USD MTM
            return ndf_pnl(spec, qty, avg_cost, mark)
        return (mark - avg_cost) * qty * spec.multiplier
    if spec.is_margin_settled:
        return (mark - avg_cost) * qty * spec.multiplier      # unsettled variation
    hook = POSITION_VALUE.get(spec.asset_class)
    if hook is not None:
        return hook(spec, qty, avg_cost, mark)
    return qty * mark * spec.multiplier


def ndf_pnl(spec: InstrumentSpec, qty: int, avg_cost: float, mark: float) -> float:
    """USD P&L of an NDF position since its entry/last settlement (§16.4):
    qty × multiplier × (mark − avg) / mark."""
    if not mark:
        return 0.0
    return qty * spec.multiplier * (mark - avg_cost) / mark


#: M12 swaps: symbol → zero-arg callable returning the live DV01 of one unit
#: (the venue swap engine registers it at listing, exchange/swap_engine.py).
DV01_SOURCES: dict[str, Callable[[], float]] = {}


def dv01_per_unit(spec: InstrumentSpec) -> float:
    """DV01 of one unit of `spec` in its OWN currency, $ per bp, sign: long
    duration > 0 (value change for a 1bp fall) — 0 for anything without
    duration.

    Bonds and treasury futures (M10) read the live MarketState; listed swaps
    (M12) read the venue swap engine (a pay-fixed unit is negative).
    """
    if _rates.is_rates(spec):
        return _rates.dv01_per_unit(spec)
    if spec.asset_class == "swap":
        fn = DV01_SOURCES.get(spec.symbol)
        if fn is not None:
            try:
                return float(fn())
            except Exception:
                return 0.0
        return float(spec.params.get("dv01", 0.0))
    if spec.asset_class in _SECURITIZED:
        # M13: MBS pools and ABS tranches register their live DV01 here
        # (exchange/securitized_engine.py) like the swap engine does.
        fn = DV01_SOURCES.get(spec.symbol)
        if fn is not None:
            try:
                return float(fn())
            except Exception:
                return 0.0
        return _securitized.dv01_per_unit(spec.symbol)   # cached mark
    return 0.0


def dv01_base(spec: InstrumentSpec) -> float:
    """dv01_per_unit converted to the base currency (M11 FX ledger), so a
    EUR Bund and a USD swap add up in one team DV01."""
    d = dv01_per_unit(spec)
    if d and spec.currency != config.BASE_CURRENCY:
        import exchange.fx_ledger as fx_ledger
        d *= fx_ledger.rate_to_base(spec.currency)
    return d


def portfolio_dv01(portfolio: Any,
                   specs: Mapping[str, InstrumentSpec] | None = None) -> float:
    """A portfolio's total DV01 in base-currency $ per bp over every class —
    bonds, ZN, swaps (PortfolioUpdate.dv01, §10.8)."""
    total = 0.0
    for sym, qty in portfolio.positions.items():
        if not qty:
            continue
        spec = lookup(specs, sym)
        if spec.asset_class == "equity":
            continue
        total += dv01_base(spec) * qty
    return total


# ---------------------------------------------------------------------------
# Predicates
# ---------------------------------------------------------------------------

# M24: classes whose notional is not exposure — a repo contract's "price"
# is a rate; a money-market share is cash-like (never on a book).
_NO_GROSS: frozenset[str] = frozenset({"repo", "fund"})


def counts_in_gross_exposure(spec: InstrumentSpec) -> bool:
    """Margin-settled instruments post margin, not notional: no gross.

    FX (M11) is governed by the per-currency gross_ccy cap instead, a CDS
    (M21) by cds_lite margin and the CS01 limit.
    """
    return (not spec.is_margin_settled and spec.asset_class != "fx"
            and spec.asset_class not in CDS_CLASSES
            and spec.asset_class not in _NO_GROSS)


def is_inventory(spec: InstrumentSpec) -> bool:
    """Owned inventory: borrowable against, borrowed to short, located.

    A future is a contract, not a share — it is not margin collateral, a
    short one owes no stock borrow, and short-sale rules do not apply.
    Neither is a currency pair (M11): selling EURUSD is buying dollars.
    The same holds for a listed option or a swap (M12): a short call is
    written, not borrowed.
    """
    return (not spec.is_margin_settled and spec.asset_class != "fx"
            and spec.asset_class not in _CONTRACT_CLASSES)


def blend_weight(spec: InstrumentSpec) -> float:
    """Weight of the venue's own book in the mark (the rest is fundamental)."""
    if spec.asset_class == "bond" or spec.asset_class in _SECURITIZED:
        return config.BOND_MID_BLEND_WEIGHT      # M10/M13: the curve model leads
    if spec.asset_class in HYBRID_CLASSES:
        return config.BOND_MID_BLEND_WEIGHT      # M25: the lattice / YTW leads
    if spec.settlement == "physical" and spec.asset_class == "fx":
        return config.FUTURES_MID_BLEND_WEIGHT     # M11: the CIP forward is the mark
    if spec.asset_class in _MODEL_MARKED:
        return 0.0               # M12: mark = model (exchange/options_engine.py)
    if spec.asset_class == "lp_stake":
        return 0.0               # M20: the mark is the reported NAV per unit
    return config.FUTURES_MID_BLEND_WEIGHT if spec.is_margin_settled else config.MID_BLEND_WEIGHT


def clamps_fair_move(spec: InstrumentSpec) -> bool:
    """Whether the per-tick fair-value clamp applies."""
    if spec.asset_class == "bond" or spec.asset_class in _SECURITIZED:
        return False      # a curve-model mark: the curve is clamped instead
    if spec.asset_class in HYBRID_CLASSES:
        return False      # M25: the model mark moves with the stock and the curve
    if spec.settlement == "physical" and spec.asset_class == "fx":
        return False                         # M11: a CIP forward is derived from spot
    if spec.asset_class in _MODEL_MARKED:
        return False             # a model mark moves with its inputs (M12)
    if spec.asset_class == "lp_stake":
        return False             # M20: the appraisal moves the mark, not a walk
    return not spec.is_margin_settled        # marks derived from an index are not re-clamped


def gate_for(spec: InstrumentSpec) -> str | None:
    """Scenario flag that must be on for `spec` to trade (None = always)."""
    return spec.params.get("gate") or CLASS_GATES.get(spec.asset_class)


def lock_code(spec: InstrumentSpec) -> str:
    """Reject code for an order on a class whose week gate is shut."""
    return _LOCK_CODES.get(spec.asset_class, f"{spec.asset_class.upper()}_LOCKED")


def tradeable_now(spec: InstrumentSpec, scenario: Any) -> tuple[bool, str]:
    """Week gate per class. Returns (ok, error_code)."""
    if spec.asset_class == "private":
        # M20: a private company has a fundamental and no book — it changes
        # hands only by deal, exit or seizure, never on the CLOB.
        return False, "PRIVATE_NOT_TRADEABLE"
    gate = gate_for(spec)
    if gate and not scenario.flag(gate):
        return False, lock_code(spec)
    return True, ""


# ---------------------------------------------------------------------------
# Class hooks (registered last: the class modules import this module's deps)
# ---------------------------------------------------------------------------

import plugins.instruments.rates_integration as _rates  # noqa: E402

FILL_CASH["bond"] = _rates.fill_cash
POSITION_VALUE["bond"] = _rates.position_value

import plugins.instruments.securitized as _securitized  # noqa: E402

# M13: dirty cash on the CURRENT face (price per 100 × face × factor).
for _cls in _SECURITIZED:
    FILL_CASH[_cls] = _securitized.fill_cash
    POSITION_VALUE[_cls] = _securitized.position_value

import plugins.instruments.credit_integration as _credit  # noqa: E402

# M21 §21.3: a CDS trades in spread; the cash is the upfront net of accrued
# (qty × N × factor × (U(s) − AI)), and a held contract is worth the same at
# its mark — continuous across coupon dates.
for _cls in CDS_CLASSES:
    FILL_CASH[_cls] = _credit.fill_cash
    POSITION_VALUE[_cls] = _credit.position_value

import plugins.instruments.hybrids as _hybrids  # noqa: E402

# M25 §25.1: a convertible settles DIRTY like an M10 bond (the buyer pays
# accrued) and is held at clean + accrued; a preferred at its quote.
FILL_CASH["convertible"] = _hybrids.fill_cash
POSITION_VALUE["convertible"] = _hybrids.position_value


import plugins.instruments.repo as _repo  # noqa: E402
import plugins.instruments.mmf as _mmf  # noqa: E402

# M24 §24.1: a repo fill moves the principal (the buyer — the borrower —
# receives N per contract); a held contract is the principal owed / owed to
# you (interest and term MTM are per ticket: exchange/repo.py adds them
# through PORTFOLIO_EXTRAS). A fund share is worth the fund's NAV.
FILL_CASH["repo"] = _repo.fill_cash
POSITION_VALUE["repo"] = _repo.position_value
FILL_CASH["fund"] = _mmf.fill_cash
POSITION_VALUE["fund"] = _mmf.position_value

#: M24: per-portfolio value that is not a per-unit mark — repo tickets'
#: accrued interest and term MTM, cash collateral held by a lender. Each
#: entry is a callable(portfolio) -> float (0 for a portfolio it does not
#: know). EMPTY in every week without a funding engine, so
#: Portfolio.net_worth adds nothing (the golden path never sees it).
PORTFOLIO_EXTRAS: list[Callable[[Any], float]] = []


def portfolio_extra(portfolio: Any) -> float:
    """Σ PORTFOLIO_EXTRAS for one portfolio (never raises)."""
    total = 0.0
    for fn in PORTFOLIO_EXTRAS:
        try:
            total += float(fn(portfolio))
        except Exception:
            continue
    return total


def close_value(spec: InstrumentSpec, qty: int, avg_cost: float,
                mark: float) -> float:
    """Cash a forced close (liquidation, delisting) credits for a cash
    position: its notional at `mark` — or, for a class whose cash is not its
    quoted notional (M21 CDS: the upfront), the position's value."""
    if spec.asset_class in CDS_CLASSES:
        return position_value(spec, qty, avg_cost, mark)
    return spec.notional(mark, qty)
