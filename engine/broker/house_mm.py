"""
broker/house_mm.py — the HOUSE market maker: broker.broker plus inventory control.

The venue's reference market maker runs the student broker template
(broker/broker.py), whose Level 4 inventory skew is a TODO left for the
students. Left at Level 1 the house desk quotes symmetrically whatever it
holds, and its inventory is a random walk with drift: on the hosted FINM
arena it ratcheted from ~400 net shares (week 2) to ~11,800 (week 7) — the
students sell their block-open share grants into it — and on Nov 13 it
opened the graded block at the 1,000-share position limit in nearly every
symbol, so its bid was rejected 6,699 times and the house book was one-sided
for the hour.

This module is the house desk only. It is launched in place of
broker.broker for the house bot ids (scripts/launch_bots.py, env
HOUSE_BROKER_MODULE=broker.house_mm) and adds two bounded controls, both OFF
by default so the module quotes exactly like broker.broker until configured:

* Inventory skew (HOUSE_INV_SKEW_BPS, default 0 = off): both quotes move
  against the inventory by HOUSE_INV_SKEW_BPS of the price at
  HOUSE_INV_TARGET shares (linear, clipped at ±1 x target), and never by more
  than HOUSE_INV_SKEW_MAX_FRAC of the half-spread, so the desk leans its book
  without ever crossing its own mid. Long -> lower bid and ask (sell more,
  buy less); short -> the opposite.
* Size-down (HOUSE_INV_MAX, default 0 = off): the side that ADDS to the
  inventory is scaled by (1 - |inventory| / HOUSE_INV_MAX), floored at
  HOUSE_INV_MIN_SIZE shares so the house book stays two-sided; the side that
  reduces it keeps its full size.

The exchange side complements this: house ids are exempt from the per-symbol
position limit (exchange/config.py HOUSE_POSITION_LIMIT_SHARES), and
HOUSE_FLATTEN_AT_WEEK_START flattens the desk at the start of every graded
week.

Run:  TEAM_ID=house_bots_broker python -m broker.house_mm
"""

from __future__ import annotations

import asyncio
import logging
import os

from broker.broker import BrokerBot, BrokerState, _run_all_venues


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


#: Skew at HOUSE_INV_TARGET shares, in basis points of price (0 = no skew).
HOUSE_INV_SKEW_BPS = _env_float("HOUSE_INV_SKEW_BPS", 0.0)
#: Inventory (shares, per symbol, per venue) at which the skew is full.
HOUSE_INV_TARGET = max(1.0, _env_float("HOUSE_INV_TARGET", 500.0))
#: Bound on the skew as a fraction of the half-spread (< 1: never crosses mid).
HOUSE_INV_SKEW_MAX_FRAC = min(1.0, max(0.0, _env_float(
    "HOUSE_INV_SKEW_MAX_FRAC", 0.9)))
#: Inventory at which the inventory-adding side is at its minimum size
#: (0 = no size-down).
HOUSE_INV_MAX = max(0.0, _env_float("HOUSE_INV_MAX", 0.0))
#: Floor for the inventory-adding side, so the book stays two-sided.
HOUSE_INV_MIN_SIZE = max(1, int(_env_float("HOUSE_INV_MIN_SIZE", 1)))


def inventory_skew(net: int, centre: float, half_spread: float,
                   skew_bps: float | None = None,
                   target: float | None = None,
                   max_frac: float | None = None) -> float:
    """Dollar skew to add to both quotes for a net position of `net` shares.

    Linear in the inventory up to `target` shares, `skew_bps` of `centre` at
    the target, clipped to ±`max_frac` x `half_spread`. Sign is against the
    inventory: long -> negative (both quotes lower). Unset arguments read
    the module settings (HOUSE_INV_*).
    """
    skew_bps = HOUSE_INV_SKEW_BPS if skew_bps is None else skew_bps
    target = HOUSE_INV_TARGET if target is None else max(1.0, target)
    max_frac = HOUSE_INV_SKEW_MAX_FRAC if max_frac is None else max_frac
    if skew_bps <= 0 or not net or centre <= 0:
        return 0.0
    frac = max(-1.0, min(1.0, net / target))
    raw = -frac * skew_bps / 1e4 * centre
    bound = max(0.0, max_frac * half_spread)
    return max(-bound, min(bound, raw))


def sized_for_inventory(base: int, net: int, side: str,
                        inv_max: float | None = None,
                        min_size: int | None = None) -> int:
    """`base` scaled down on the side that ADDS to inventory `net`.

    A buy adds to a long, a sell adds to a short. The reducing side (and
    every side when inv_max <= 0) keeps `base`. Unset arguments read the
    module settings (HOUSE_INV_MAX, HOUSE_INV_MIN_SIZE).
    """
    inv_max = HOUSE_INV_MAX if inv_max is None else inv_max
    min_size = HOUSE_INV_MIN_SIZE if min_size is None else min_size
    if inv_max <= 0 or not net:
        return base
    adds = (side == "buy" and net > 0) or (side == "sell" and net < 0)
    if not adds:
        return base
    scale = max(0.0, 1.0 - abs(net) / inv_max)
    return max(min_size, min(base, int(round(base * scale))))


class HouseBrokerState(BrokerState):
    """BrokerState whose skew leans against the desk's own inventory."""

    def compute_skew(self, symbol: str) -> float:
        net = int(self.positions.get(symbol, 0) or 0)
        centre = (self.exchange_prices.get(symbol)
                  or self.yahoo_prices.get(symbol) or 0.0)
        half = self.compute_spread(symbol) / 2
        return inventory_skew(net, centre, half)


class HouseBrokerBot(BrokerBot):
    """BrokerBot with the house inventory controls (see module docstring)."""

    def __init__(self, exchange_url: str | None = None) -> None:
        super().__init__(exchange_url)
        self.state = HouseBrokerState()

    def level_sizes(self, symbol: str, lvl: int) -> tuple[int, int]:
        base_bid, base_ask = super().level_sizes(symbol, lvl)
        net = int(self.state.positions.get(symbol, 0) or 0)
        return (sized_for_inventory(base_bid, net, "buy"),
                sized_for_inventory(base_ask, net, "sell"))


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger(__name__).info(
        "house MM: skew %.1f bp at %d sh (max %.0f%% of half-spread), "
        "size-down at %d sh (floor %d)", HOUSE_INV_SKEW_BPS,
        HOUSE_INV_TARGET, HOUSE_INV_SKEW_MAX_FRAC * 100, HOUSE_INV_MAX,
        HOUSE_INV_MIN_SIZE)
    asyncio.run(_run_all_venues(HouseBrokerBot))
