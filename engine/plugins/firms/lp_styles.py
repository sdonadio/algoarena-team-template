"""
plugins/firms/lp_styles.py — the house LP styles as plugins (M27 §27.2, §18.2).

The §18.2 table used to live inside exchange/firm_types/lp_model.py; M27
moves it here behind `plugins.register_lp_style(name, LPStyle)` with the
IDENTICAL numbers, so every hedge-fund week allocates exactly as before
(tests/test_lp_model.py is unchanged). A scenario's
`firms.types.hedge_fund.lps[]` names styles; a name that is not a built-in
row resolves against the registry, so a plugin can add a new kind of LP
(an insurer's general account, a sovereign fund…) without touching the
engine.

Pure data and a registry: no I/O, no RNG, no engine import (lp_model and
the simulator import it).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping


@dataclass(frozen=True)
class LPStyle:
    """One LP's mandate (§18.2 table). Capital in USD."""

    name: str
    capital: float
    invest_frac: float
    s_min: float
    L_full: int
    L_min: int
    d_max: float
    d_kill: float
    lam: float
    max_sub_frac: float
    max_red_frac: float
    lev_penalty: float
    # The `seed` LP "allocates equally to every fund from period 1 (it
    # ignores Sharpe and track record)": with the plain formula a fund with
    # one flat-ish return has S ≈ −50 (the vol floor) and s_min = −1 would
    # give it nothing, so the seed style is equal-weight: a_f = 1 for every
    # fund past L_min and inside d_max (decided by the agent, a knob).
    equal_weight: bool = False

    def panicked(self, mult: float) -> "LPStyle":
        """The `lp_panic {mult}` version of this style (§18.4): redemptions
        clip at `mult ×` max_red_frac (at most everything) and the kill
        drawdown is divided by `mult`."""
        if not mult or mult <= 1.0:
            return self
        return replace(self, max_red_frac=min(1.0, self.max_red_frac * mult),
                       d_kill=self.d_kill / mult)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "LPStyle":
        """A scenario `firms.types.hedge_fund.lps[]` entry (missing keys take
        the registered style of the same name, else the `endowment` row)."""
        base = style(str(raw.get("name", ""))) or DEFAULT_STYLE_BY_NAME["endowment"]
        fields = {k: raw[k] for k in base.__dataclass_fields__ if k in raw}
        out = replace(base, **fields)
        validate(out)
        return out


def validate(s: LPStyle) -> None:
    """ValueError naming the first bad term of a style."""
    if not s.name:
        raise ValueError("an LP style needs a name")
    if s.capital < 0 or not 0 <= s.invest_frac <= 1:
        raise ValueError(f"LP {s.name}: capital >= 0, invest_frac in [0, 1]")
    if s.L_full < 1 or s.L_min < 0:
        raise ValueError(f"LP {s.name}: L_full >= 1, L_min >= 0")
    if s.d_max <= 0 or s.d_kill <= 0:
        raise ValueError(f"LP {s.name}: d_max and d_kill must be > 0")


#: Default LP styles (§18.2) — the numbers M18 shipped, unchanged. A
#: scenario's `firms.types.hedge_fund.lps` replaces the list.
DEFAULT_STYLES: tuple[LPStyle, ...] = (
    LPStyle("pension",   20_000_000, 0.6, 0.05, 40, 15, 0.15, 0.20, 0.3, 0.10, 0.25, 2.0),
    LPStyle("endowment", 10_000_000, 0.8, 0.00, 30, 10, 0.25, 0.35, 0.2, 0.10, 0.20, 1.0),
    LPStyle("fof",       10_000_000, 0.9, 0.10, 20,  8, 0.10, 0.15, 0.7, 0.25, 0.50, 1.0),
    LPStyle("seed",       5_000_000, 1.0, -1.0,  1,  0, 0.30, 0.40, 1.0, 0.20, 0.20, 0.0,
            equal_weight=True),
)
DEFAULT_STYLE_BY_NAME: dict[str, LPStyle] = {s.name: s for s in DEFAULT_STYLES}

#: Styles registered by plugins (name → LPStyle). The built-in rows are not
#: in here: a plugin cannot silently change §18.2's numbers by re-registering
#: "pension" — it registers under its own name.
_REGISTRY: dict[str, LPStyle] = {}


def register(name: str, s: LPStyle) -> None:
    """Register a new LP style under `name` (plugins.register_lp_style).

    Raises ValueError for a built-in name (§18.2's table is fixed) or a bad
    style, TypeError for something that is not an LPStyle."""
    if not isinstance(s, LPStyle):
        raise TypeError(f"LP style {name!r} must be an LPStyle")
    key = str(name or "").strip()
    if not key:
        raise ValueError("an LP style needs a name")
    if key in DEFAULT_STYLE_BY_NAME:
        raise ValueError(f"{key!r} is a built-in §18.2 style; register a new name")
    if s.name != key:
        s = replace(s, name=key)
    validate(s)
    _REGISTRY[key] = s


def unregister(name: str) -> None:
    """Remove a registered style (tests)."""
    _REGISTRY.pop(str(name), None)


def style(name: str) -> LPStyle | None:
    """The style called `name`: a built-in row, else a registered one."""
    return DEFAULT_STYLE_BY_NAME.get(name) or _REGISTRY.get(name)


def registered() -> dict[str, LPStyle]:
    """Every style by name: the built-ins then the plugins'."""
    return {**DEFAULT_STYLE_BY_NAME, **_REGISTRY}
