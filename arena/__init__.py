"""
arena — the student SDK. This is the ONLY package you need to import.

Three base classes, one per role. Derive the one(s) your team bought and
implement the hook methods; every hook has a sensible default, so an empty
subclass already runs. All the plumbing — connections, authentication,
reconnects, message parsing, order management, settlement — is handled for
you and is NOT your problem.

    from arena import Trader, Broker, Exchange, Signal

    class MyTrader(Trader):
        def on_tick(self, market, portfolio):
            ...                     # your edge
            return Signal(symbol="AAPL", side="buy", quantity=5, price=...)

    if __name__ == "__main__":
        MyTrader().run()

What each role overrides:

    Trader    on_tick()        decide a trade (or None) each tick
              on_fill()        react to your own executions
              on_event()       shocks, calendar events, dividends

    Broker    spread()         how wide you quote
              skew()           shift quotes to manage inventory
              toxic()          refuse to quote a counterparty
              on_fill()        react to your quotes being hit

    Exchange  taker_bps /      your published fee schedule
              rebate_bps
              accept_order()   veto orders before they reach the book
              on_trade()       observe every trade on your venue

The engine underneath (shared/, exchange/, broker/, trader/) is readable —
studying it is encouraged — but you never need to edit it.
"""

# In the student template the engine lives under engine/ — make it importable.
import pathlib as _pathlib
import sys as _sys
_engine = _pathlib.Path(__file__).resolve().parent.parent / "engine"
if _engine.is_dir() and str(_engine) not in _sys.path:
    _sys.path.insert(0, str(_engine))
del _pathlib, _sys, _engine

# Credentials from `make register` (.env) — loaded before any config module
# reads os.environ. Variables already set in the shell always win.
from shared.envfile import load_env as _load_env
_load_env()

from shared.messages import Signal

from arena.broker import Broker
from arena.exchange import Exchange
from arena.trader import Trader, as_signal_fn

__all__ = ["Trader", "Broker", "Exchange", "Signal", "as_signal_fn"]

# Wire protocols (M15, docs/WIRE.md): imported on first use, so a bot that
# never touches FIX or the binary feed pays nothing for it — a plain
# `import arena` loads exactly what it always did.
_LAZY = {"FixClient": "arena.fix_client", "ExecReport": "arena.fix_client",
         "FixLogonError": "arena.fix_client",
         "MdClient": "arena.md_client",
         # arena.run(MyTrader(), transport="fix", transport_md="binary")
         "run": "arena.wire", "WireTraderBot": "arena.wire",
         # Part III firms (M17): arena.Firm, and the FirmPolicy stub
         "Firm": "arena.firm", "FirmPolicy": "trader.trader"}


def __getattr__(name: str):
    if name in _LAZY:
        import importlib
        return getattr(importlib.import_module(_LAZY[name]), name)
    raise AttributeError(f"module 'arena' has no attribute {name!r}")
