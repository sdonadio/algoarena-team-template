"""InstrumentSpec: everything the exchange needs to know about a listed
instrument that is not its price. One frozen dataclass for every asset class;
class-specific parameters live in `params` and are validated by the class
module (plugins/instruments/<class module>.py:validate_params).

The exchange never branches on a symbol name: it asks the spec (see
exchange/instruments.py for the dispatch). A plain equity is the default for
anything that never registered a spec, so IPO listings and older plugins keep
working unchanged.
"""

from __future__ import annotations

import importlib
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

AssetClass = Literal["equity", "future", "option", "bond", "fx", "swap", "mbs", "abs",
                     "private", "lp_stake",          # M20 private capital
                     "cds", "cds_index",                      # M21 (Part IV)
                     "etf",                                   # M22 (Part IV)
                     "fund",                                  # M24 money-market fund
                     "varswap",                               # M23
                     "repo",                                  # M24 repo books
                     "convertible", "preferred",              # M25 hybrids
                     "note",                                  # M26 structured notes
                     "combo"]                                 # M27 multi-leg orders
# "cash_tn" (M16 §16.6): the position moves at the fill, the cash T+N days
# later (params["settle_days"]) through M11's pending-settlement legs.
Settlement = Literal["cash_t0", "cash_t2", "variation_margin", "physical", "exercise",
                     "cash_tn"]

# Asset class → the module that validates its params. Several classes can
# share one module (both securitized classes live in one file). A class whose
# module does not exist yet cannot be registered — validate() says so.
CLASS_MODULES: dict[str, str] = {
    "equity": "plugins.instruments.equity",
    "future": "plugins.instruments.futures",
    "option": "plugins.instruments.options",
    "bond":   "plugins.instruments.bonds",
    "fx":     "plugins.instruments.fx",
    "swap":   "plugins.instruments.swaps",
    "mbs":    "plugins.instruments.securitized",
    "abs":    "plugins.instruments.securitized",
    # M20: a private company (never tradeable) and a fund's LP units.
    "private":  "plugins.instruments.private",
    "lp_stake": "plugins.instruments.private",
    "cds":       "plugins.instruments.cds",                 # M21
    "cds_index": "plugins.instruments.cds",
    "etf":       "plugins.instruments.etf",                 # M22
    "varswap":   "plugins.instruments.varswap",             # M23
    "fund":      "plugins.instruments.mmf",                 # M24 money-market fund
    "repo":      "plugins.instruments.repo",                # M24 repo books
    "convertible": "plugins.instruments.hybrids",           # M25
    "preferred":   "plugins.instruments.hybrids",
    "note":      "plugins.instruments.structured",          # M26
    "combo":       "plugins.instruments.combo",             # M27 multi-leg orders
}

# Registry asset_type labels that settle as another class. A crypto coin is
# shown as "crypto" on the dashboard but books exactly like an equity.
CLASS_ALIASES: dict[str, str] = {"crypto": "equity"}

SETTLEMENTS: frozenset[str] = frozenset(
    ("cash_t0", "cash_t2", "variation_margin", "physical", "exercise", "cash_tn"))


@dataclass(frozen=True)
class InstrumentSpec:
    """The static description of one listed instrument (not its price)."""

    symbol: str
    name: str
    asset_class: AssetClass
    currency: str = "USD"
    multiplier: float = 1.0
    tick_size: float = 0.01
    lot_size: int = 1
    settlement: Settlement = "cash_t0"
    margin_model: str = "none"          # key in exchange/margin.py:MODELS
    underlying: str | None = None
    expiry_day: int | None = None       # day-clock index (M10); None = perpetual
    region: str = "US"                  # M14; ignored before
    params: dict[str, Any] = field(default_factory=dict)

    # -- derived conveniences (no state) --
    @property
    def is_margin_settled(self) -> bool:
        """True when P&L reaches cash by variation margin, not by notional."""
        return self.settlement == "variation_margin"

    @property
    def grants_starting_inventory(self) -> bool:
        """Whether the session-open share grant includes this instrument.

        Equities only: contracts, coins, bonds and pairs are bought, not
        issued.
        """
        return self.asset_class == "equity" and not self.params.get("no_grant", False)

    def notional(self, price: float, qty: int) -> float:
        """Cash value of `qty` units at `price`, in the spec's currency."""
        return price * qty * self.multiplier

    def to_dict(self) -> dict[str, Any]:
        """Plain-JSON form (SecurityDef.instrument, scenario files)."""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "InstrumentSpec":
        """Inverse of to_dict()."""
        return cls(**raw)


def equity_spec(symbol: str, name: str, *, tick_size: float = 0.01,
                currency: str = "USD", no_grant: bool = False) -> InstrumentSpec:
    """A cash equity (or anything that settles like one, e.g. a coin)."""
    return InstrumentSpec(symbol, name, "equity", currency=currency,
                          tick_size=tick_size,
                          params={"no_grant": no_grant} if no_grant else {})


def future_spec(symbol: str, name: str, *, underlying: str, multiplier: float,
                tick_size: float, margin_model: str = "flat_per_contract",
                expiry_day: int | None = None, currency: str = "USD",
                **params: Any) -> InstrumentSpec:
    """A cash-settled future: variation margin, no notional changes hands."""
    return InstrumentSpec(symbol, name, "future", currency=currency,
                          multiplier=multiplier, tick_size=tick_size,
                          settlement="variation_margin", margin_model=margin_model,
                          underlying=underlying, expiry_day=expiry_day, params=params)


def validate(spec: InstrumentSpec) -> None:
    """Raise ValueError if `spec` cannot be listed.

    Checks the fields every class shares, then hands `params` to the class
    module's validate_params(). Called by the registry at registration, so a
    bad spec fails at import time rather than on the first fill.
    """
    if not spec.symbol:
        raise ValueError("instrument spec needs a symbol")
    if not spec.multiplier > 0:
        raise ValueError(f"{spec.symbol}: multiplier must be > 0 (got {spec.multiplier})")
    if not spec.tick_size > 0:
        raise ValueError(f"{spec.symbol}: tick_size must be > 0 (got {spec.tick_size})")
    if spec.lot_size < 1:
        raise ValueError(f"{spec.symbol}: lot_size must be >= 1 (got {spec.lot_size})")
    if spec.settlement not in SETTLEMENTS:
        raise ValueError(f"{spec.symbol}: unknown settlement {spec.settlement!r}")
    module_name = CLASS_MODULES.get(spec.asset_class)
    if module_name is None:
        raise ValueError(f"{spec.symbol}: unknown asset class {spec.asset_class!r}")
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name != module_name:
            raise                       # the module exists but is broken
        raise ValueError(
            f"{spec.symbol}: asset class {spec.asset_class!r} is not "
            f"supported yet (no module {module_name})") from None
    # The pricing math of a class can land before its engine integration
    # (M10–M13 ship pure-math modules first). Until the module exposes
    # validate_params the class is not listable, and says so plainly.
    validator = getattr(module, "validate_params", None)
    if validator is None:
        raise ValueError(
            f"{spec.symbol}: asset class {spec.asset_class!r} is not "
            f"supported yet ({module_name} has no validate_params)")
    validator(spec)
