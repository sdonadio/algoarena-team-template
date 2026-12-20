"""
exchange/compat.py — the pre-M8 futures API, kept as thin aliases.

M8 (docs/MULTI_ASSET_IMPLEMENTATION.md) replaced the futures special case in
exchange/server.py with the instrument-spec dispatch (exchange/instruments.py,
exchange/margin.py, exchange/settlement.py). The old method names are still
called by tests/test_futures.py — which must pass unchanged — and possibly by
teacher scripts written against the old API, so they survive here as aliases
onto the new code. Nothing in the exchange itself calls them.

New code should use:

    Portfolio.apply_futures_fill(sym, ...)  →  Portfolio.apply_margin_fill(spec, ...)
    Portfolio.settle_future(sym, mark)      →  Portfolio.settle_variation(spec, mark)
    Portfolio.futures_margin()              →  Portfolio.margin_used(specs, marks)
    ExchangeServer._settle_futures()        →  ExchangeServer.settlement.on_tick()
"""

from __future__ import annotations

import exchange.instruments as instruments
from plugins.instruments.spec import InstrumentSpec


def _margin_settled_spec(symbol: str) -> InstrumentSpec:
    """The symbol's spec if it settles by variation margin, else the legacy
    future spec — the old API only ever meant 'treat this as a future'."""
    spec = instruments.spec_for_symbol(symbol)
    if spec.is_margin_settled:
        return spec
    return instruments._legacy_future(symbol)


class LegacyPortfolioAPI:
    """Mixin for exchange.server.Portfolio: the pre-M8 futures methods."""

    def apply_futures_fill(self, symbol: str, price: float, qty: int,
                           side: str, fee: float, rebate: float = 0.0) -> None:
        """Alias of apply_margin_fill() for a symbol (pre-M8 name)."""
        self.apply_margin_fill(_margin_settled_spec(symbol), price, qty, side,
                               fee, rebate)

    def settle_future(self, symbol: str, mark: float) -> float:
        """Alias of settle_variation() for a symbol (pre-M8 name)."""
        return self.settle_variation(_margin_settled_spec(symbol), mark)

    def futures_margin(self) -> float:
        """Alias of margin_used() (pre-M8 name)."""
        return self.margin_used()


class LegacyServerAPI:
    """Mixin for exchange.server.ExchangeServer: the pre-M8 settlement hook."""

    async def _settle_futures(self) -> None:
        """Settle variation margin on every future NOW, whatever its cadence
        (pre-M8 name; the tick loop calls self.settlement.on_tick())."""
        await self.settlement._variation_margin(force=True)
