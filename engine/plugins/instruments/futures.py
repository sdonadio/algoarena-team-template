"""Future class module: cash-settled futures (index today; commodities M9).

A future settles by variation margin against its mark and posts margin under
one of exchange/margin.py's models. Margin and settlement parameters are
optional: a spec that omits them uses the venue defaults in exchange/config.py
(FUTURES_MARGIN_PER_CONTRACT, FUTURES_SETTLE_TICKS), read live so the env vars
and scenario overrides keep working.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from plugins.instruments.spec import InstrumentSpec


def validate_params(spec: "InstrumentSpec") -> None:
    """Raise ValueError if a future spec is inconsistent."""
    if not spec.is_margin_settled:
        raise ValueError(f"{spec.symbol}: a future must settle by variation_margin")
    if not spec.underlying:
        raise ValueError(f"{spec.symbol}: a future needs an underlying")
    p = spec.params
    if "margin_per_contract" in p and not float(p["margin_per_contract"]) >= 0:
        raise ValueError(f"{spec.symbol}: margin_per_contract must be >= 0")
    if "margin_pct" in p and not 0 < float(p["margin_pct"]) <= 1:
        raise ValueError(f"{spec.symbol}: margin_pct must be in (0, 1]")
    if spec.margin_model == "pct_of_notional" and "margin_pct" not in p:
        raise ValueError(f"{spec.symbol}: pct_of_notional needs params['margin_pct']")
    if "settle_every_ticks" in p and int(p["settle_every_ticks"]) < 1:
        raise ValueError(f"{spec.symbol}: settle_every_ticks must be >= 1")
    # Contract-cycle parameters (M9: commodities; any dated future may use them).
    for key in ("expiry_tick", "roll_notice_ticks", "cycle_ticks",
                "roll_notice_days", "cycle_days"):
        if p.get(key) is not None and int(p[key]) < 0:
            raise ValueError(f"{spec.symbol}: {key} must be >= 0")
    if p.get("commodity"):
        if not p.get("root"):
            raise ValueError(f"{spec.symbol}: a commodity future needs params['root']")
        if int(p.get("month", 0)) not in (1, 2):
            raise ValueError(f"{spec.symbol}: month must be 1 (front) or 2 (back)")
        float(p.get("carry", 0.0))
