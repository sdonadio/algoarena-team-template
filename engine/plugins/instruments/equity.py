"""Equity class module: cash equities and anything that settles like one
(crypto coins register as equities with `no_grant`)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from plugins.instruments.spec import InstrumentSpec

# The class-specific parameters an equity takes: `no_grant`, plus the M14
# regional listings' (plugins/instruments/regional.py) — `regional` marks a
# world-market listing, an ADR carries its ratio, basis and FX pair.
KNOWN_PARAMS: frozenset[str] = frozenset({"no_grant", "regional", "adr_ratio",
                                          "adr_basis", "fx_pair",
                                          # M16 world listings (§16.4–§16.7)
                                          "world", "settle_days", "connect",
                                          "limit_mode"})


def validate_params(spec: "InstrumentSpec") -> None:
    """Raise ValueError if an equity spec is inconsistent."""
    if spec.is_margin_settled:
        raise ValueError(f"{spec.symbol}: an equity cannot settle by variation margin")
    unknown = set(spec.params) - KNOWN_PARAMS
    if unknown:
        raise ValueError(f"{spec.symbol}: unknown equity params {sorted(unknown)}")
    if not isinstance(spec.params.get("no_grant", False), bool):
        raise ValueError(f"{spec.symbol}: no_grant must be a bool")
    if spec.settlement == "cash_tn":                       # M16 §16.6
        n = spec.params.get("settle_days")
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 5:
            raise ValueError(f"{spec.symbol}: cash_tn needs params.settle_days 1-5")
