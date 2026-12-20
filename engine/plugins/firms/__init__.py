"""
plugins/firms — M27's firm types and firm mechanisms (Part IV, §27.1–§27.8).

    lp_styles.py          the §18.2 house LP styles as a registry (always on:
                          exchange/firm_types/lp_model.py reads it)
    insurer.py            `insurer`        P&C, claims reserves on the curve, SCR
    pension.py            `pension`        defined benefit, funded ratio, HR
    fund_of_funds.py      `fund_of_funds`  allocations to other teams' funds
    multi_strategy.py     `multi_strategy` pods with capital, limits, stops
    sub_lines.py          subscription credit lines for PC funds (§27.6)
    deposit_insurance.py  deposit-insurance pricing for banks (§27.7)
    mergers.py            teacher-run mergers (§27.8)
    extended.py           the FirmEngine extension that ties them to the venue

Principle 1: nothing here is imported, registered or installed unless a week
turns `extended_firms_enabled` on (exchange/firms.FirmEngine.configure calls
`install`), except lp_styles (pure data, identical §18.2 numbers). Keep this
module light: lp_model imports the package on every hedge-fund week.
"""

from __future__ import annotations

from typing import Any

FLAG = "extended_firms_enabled"
EXT = "extended"
TYPE_MODULES = ("insurer", "pension", "fund_of_funds", "multi_strategy")
EXTENDED_TYPES = frozenset(TYPE_MODULES)


def install(engine: Any) -> None:
    """Register the four M27 firm types on the server's registry and attach
    the extension as engine.ext["extended"] (both idempotent)."""
    import importlib
    reg = engine.s.registry
    for name in TYPE_MODULES:
        mod = importlib.import_module(f"{__name__}.{name}")
        mod.register(reg)
    if EXT not in engine.ext:
        from plugins.firms.extended import ExtendedFirms
        engine.ext[EXT] = ExtendedFirms(engine)


def validate_block(key: str, raw: Any, where: str) -> dict[str, Any]:
    """Validate a scenario `firms.deposit_insurance` / `firms.sub_lines`
    block (ValueError naming the problem); returns it with defaults filled."""
    if key == "deposit_insurance":
        from plugins.firms.deposit_insurance import validate
    else:
        from plugins.firms.sub_lines import validate
    return validate(raw, f"{where}: firms.{key}")
