"""
exchange/day_clock.py — the venue's trading-day clock (multi-asset M10, §10.1).

A "day" is config.TICKS_PER_DAY ticks of an OPEN session (240 by default).
The day index is what every dated instrument is written against: bond coupon
and maturity days, future expiry days, accrual.

    day_index = day_offset + (tick − session_open_tick) // TICKS_PER_DAY

* `day_offset` is the day the current block started on. It is persisted in
  the season file and advanced at close_session by the number of days the
  block ran (rounded UP: a block that started day 12 ends the venue on a
  fresh day, so a coupon paid on day 12 is never paid again next block).
* Open play (scenario week 0) never advances the calendar (§D.3): the index
  is frozen at `day_offset` and close_session adds nothing.
* While the session is closed the index is `day_offset` — ticks keep
  advancing between sessions (the price loop never stops), the calendar
  does not.

The server owns the state (`day_offset`, `day_fired`); this module is the
arithmetic plus the one hook that turns a day change into
SettlementEngine.on_day(day). Pure except for that hook.
"""

from __future__ import annotations

import logging
from typing import Any

import exchange.config as config

logger = logging.getLogger("exchange.server")


def ticks_per_day() -> int:
    """config.TICKS_PER_DAY, read live (a scenario may override it), >= 1."""
    return max(1, int(config.TICKS_PER_DAY))


def session_ticks(server: Any) -> int:
    """Ticks since the current session opened (0 while it is closed)."""
    if not getattr(server, "session_open", False):
        return 0
    return max(0, int(server.tick) - int(getattr(server, "session_open_tick", 0)))


def frozen(server: Any) -> bool:
    """True in open play: week 0 never moves the calendar."""
    scen = getattr(server, "scenario", None)
    return scen is None or int(getattr(scen, "week", 0)) <= 0


def day_index(server: Any) -> int:
    """The current day on `server`'s clock (see the module docstring)."""
    offset = int(getattr(server, "day_offset", 0))
    if frozen(server):
        return offset
    return offset + session_ticks(server) // ticks_per_day()


def days_elapsed(server: Any) -> int:
    """Whole days the open session has touched, rounded up (0 if none)."""
    ticks = session_ticks(server)
    if ticks <= 0:
        return 0
    tpd = ticks_per_day()
    return (ticks + tpd - 1) // tpd


def on_close(server: Any) -> int:
    """Fold the closing session's days into `day_offset`. Returns the new
    offset. Called by close_session while the session is still open."""
    if frozen(server):
        return int(server.day_offset)
    elapsed = days_elapsed(server)
    if elapsed:
        server.day_offset = int(server.day_offset) + elapsed
        logger.info("DAY CLOCK  block ran %d day(s) — next block starts day %d",
                    elapsed, server.day_offset)
    return int(server.day_offset)


async def advance(server: Any) -> int | None:
    """Fire SettlementEngine.on_day(day) once for every NEW day.

    Called from _advance_calendar (session open). `day_fired` is the last
    day handed to on_day; it only ever moves forward, so a restart or a
    re-opened block never pays a coupon twice. Returns the day fired, or
    None when nothing changed.
    """
    day = day_index(server)
    if day <= int(getattr(server, "day_fired", -1)):
        return None
    server.day_fired = day
    settlement = getattr(server, "settlement", None)
    if settlement is not None and hasattr(settlement, "on_day"):
        await settlement.on_day(day)
    return day


def to_dict(server: Any) -> dict[str, int]:
    """Season-file form: {"day_offset", "day_fired"}."""
    return {"day_offset": int(getattr(server, "day_offset", 0)),
            "day_fired": int(getattr(server, "day_fired", -1))}


def restore(server: Any, raw: Any, merge: bool = False) -> None:
    """Inverse of to_dict, tolerant of a missing or malformed block.

    merge=True keeps whichever clock is further along (the live process or
    the file), so a merge-load can never move the calendar backwards.
    """
    if not isinstance(raw, dict):
        return
    try:
        offset = max(0, int(raw.get("day_offset", 0) or 0))
        fired = int(raw.get("day_fired", offset - 1))
    except (TypeError, ValueError):
        logger.warning("Season file: unreadable day clock %r — ignored", raw)
        return
    if merge:
        offset = max(offset, int(getattr(server, "day_offset", 0)))
        fired = max(fired, int(getattr(server, "day_fired", -1)))
    server.day_offset = offset
    server.day_fired = fired
