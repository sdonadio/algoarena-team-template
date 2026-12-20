"""Private-capital class module (M20, docs/MULTI_ASSET_IMPLEMENTATION.md
§20.1 / §20.7): two classes.

* ``private`` — a private company. Registered as an UNLISTED series (priced
  every tick, never a book): nobody can trade it on the CLOB; it changes
  hands only by deal, exit or seizure. exchange/instruments.tradeable_now
  answers ``(False, "PRIVATE_NOT_TRADEABLE")`` for it.
* ``lp_stake`` — one fund's LP interests, ``LP_<FIRM>``: a normal CLOB
  instrument (books, fees, STP, quota), gated by ``private_capital_enabled``.
  One unit = 1 / LP_UNITS of all LP interests; the venue mark is the
  reported NAV per unit (blend weight 0), so the book's discount to NAV is
  visible. The unfunded commitment travels with the unit.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from plugins.instruments.spec import InstrumentSpec

#: Prime-brokerage haircut (§19.4 rank 8: not lendable) and bank risk weight
#: (§19.6: 400%) for both classes — read by the bank's PB / capital code
#: (M19) when it is on the same build.
PB_HAIRCUT: dict[str, float] = {"private": 1.00, "lp_stake": 1.00}
RISK_WEIGHT: dict[str, float] = {"private": 4.00, "lp_stake": 4.00}

#: The LULD collar's floor for LP units, as a fraction of the NAV mark: a
#: secondary sale at 30–50% below NAV is a real price, not a fat finger.
LP_STAKE_BAND_FLOOR = 0.40

PRIVATE_PARAMS: frozenset[str] = frozenset({
    "ebitda0", "growth", "sigma_e", "multiple0", "comp", "beta_m", "sector",
    "shares"})
LP_STAKE_PARAMS: frozenset[str] = frozenset({"firm_id", "lp_units"})


def validate_params(spec: "InstrumentSpec") -> None:
    """Raise ValueError if a private / lp_stake spec is inconsistent."""
    if spec.is_margin_settled:
        raise ValueError(f"{spec.symbol}: a {spec.asset_class} cannot settle "
                         "by variation margin")
    allowed = PRIVATE_PARAMS if spec.asset_class == "private" else LP_STAKE_PARAMS
    unknown = set(spec.params) - allowed
    if unknown:
        raise ValueError(f"{spec.symbol}: unknown {spec.asset_class} params "
                         f"{sorted(unknown)}")
    if spec.asset_class == "private":
        shares = spec.params.get("shares", 1)
        if not isinstance(shares, (int, float)) or shares <= 0:
            raise ValueError(f"{spec.symbol}: shares must be > 0")
    else:
        if not spec.params.get("firm_id"):
            raise ValueError(f"{spec.symbol}: an lp_stake names its fund (firm_id)")
        units = spec.params.get("lp_units", 0)
        if not isinstance(units, (int, float)) or units <= 0:
            raise ValueError(f"{spec.symbol}: lp_units must be > 0")
