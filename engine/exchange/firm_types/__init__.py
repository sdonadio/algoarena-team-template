"""
exchange/firm_types — the built-in firm types beyond M17's `prop` (Part III).

One module per type (M18 `hedge_fund`, M19 `bank`, M20 `private_capital`)
plus the pure helper modules they share (`lp_model`, `house_pb`, …).

Registration is LAZY: FirmEngine.configure calls `register_all(registry)`
only when a firm week is configured, so a week with `firms_enabled` off never
imports this package (the flag-off import graph is unchanged, §18.1).

Every module in this package that defines `register(registry)` is called —
a new type is a new file, nothing in this `__init__` changes.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from typing import Any

logger = logging.getLogger("exchange.firm_types")


def register_all(registry: Any) -> list[str]:
    """Import every module of the package and call its `register(registry)`.
    Returns the module names that registered. A module that fails to import
    or register is logged and skipped (plugin discipline: never crash the
    engine)."""
    done: list[str] = []
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
        try:
            mod = importlib.import_module(f"{__name__}.{info.name}")
        except Exception:
            logger.exception("firm type module %s failed to import — skipped",
                             info.name)
            continue
        fn = getattr(mod, "register", None)
        if not callable(fn):
            continue
        try:
            fn(registry)
            done.append(info.name)
        except Exception:
            logger.exception("firm type module %s failed to register — skipped",
                             info.name)
    return done


def install_all(engine: Any) -> list[str]:
    """M20: attach the server-side extensions to a FirmEngine — every module
    of the package that defines `install(engine)` (listings, IPO exits,
    lockups: machinery the pure type hooks cannot express). Called with
    register_all, lazily, so the flag-off import graph stays unchanged; each
    extension is inert until a week turns its flag on. Same skip-and-log
    discipline as register_all."""
    done: list[str] = []
    for info in sorted(pkgutil.iter_modules(__path__), key=lambda m: m.name):
        try:
            mod = importlib.import_module(f"{__name__}.{info.name}")
        except Exception:
            logger.exception("firm type module %s failed to import — skipped",
                             info.name)
            continue
        fn = getattr(mod, "install", None)
        if not callable(fn):
            continue
        try:
            fn(engine)
            done.append(info.name)
        except Exception:
            logger.exception("firm type module %s failed to install — skipped",
                             info.name)
    return done
