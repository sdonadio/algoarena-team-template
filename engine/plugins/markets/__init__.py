"""Market presets (M16 §16.3): us, europe, asia, emerging, world.

Imported only by exchange/world.py (lazily), so with no world week the
import graph is unchanged. Importing registers the built-ins on the global
registry; a student/teacher plugin adds its own with
`plugins.register_market_preset(name, fn)`.
"""

from plugins.markets.presets import BUILTINS, register_builtins

register_builtins()

__all__ = ["BUILTINS", "register_builtins"]
