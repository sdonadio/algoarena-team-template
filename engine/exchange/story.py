"""
exchange/story.py — narration for the cross-asset "world story" scenarios.

A story scenario (teacher/season/world/story_NN_<slug>.json) is an ordinary
week file plus one extra top-level block, `story`, that the scenario parser
ignores (exchange/scenario.py:from_dict keeps only the keys it knows):

    "story": {
      "id": "story_01_rate_hike",
      "title": "A rate hike travels the world",
      "history": "1994 bond rout, 2013 taper tantrum, 2022",
      "acts": [
        {"act": 1, "tick": 300, "window": [290, 420],
         "title": "The Fed surprises",
         "narrative": "Plain-language explanation shown when the act fires.",
         "watch": ["UST2Y", "USDJPY"],
         "predict": [{"series": "rate:USD:2Y", "dir": "up", "min": 20,
                      "why": "the policy rate anchors the front end"}]}
      ]
    }

Two consumers:

* the exchange — when the week's flag `story_narration` is true, each act's
  narrative is broadcast once, at the act's tick, as a SessionEvent
  `STORY` (an existing message model; `event` is a plain string). The flag
  is absent from every other week, so nothing new is ever sent there.
* scripts/story_debrief.py — compares what each act's `predict` list says
  should move with what the market actually did.

Narration never runs ahead of the market: an act's tick must be at or after
every event it groups (validate() enforces it), so the "why" is told only
once the news is out — the calendar's "timing, never direction" rule holds.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

STORY_FLAG = "story_narration"
STORY_EVENT = "STORY"
DIRECTIONS = ("up", "down")
# Series prefixes the debrief understands (scripts/story_debrief.py).
SERIES_KINDS = ("px", "avg", "rate", "spread", "cds", "bank", "nav",
                "events", "corr")

_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def flag_on(scenario: Any) -> bool:
    """True only if the week explicitly sets `story_narration: true`.

    Read from the raw flags dict on purpose: the flag is not one of
    scenario.DEFAULT_FLAGS (so no existing week's broadcast changes), and
    Scenario.flag() is permissive for unknown names.
    """
    flags = getattr(scenario, "flags", None) or {}
    return flags.get(STORY_FLAG) is True


def validate(story: Any, events: list[dict[str, Any]] | None = None,
             where: str = "story") -> dict[str, Any]:
    """Check a `story` block; returns it with acts sorted by tick.

    Raises ValueError on a malformed block. With `events` (the week's event
    list), also checks that every act fires at or after each event it
    groups — the events whose tick falls in (previous act tick, act tick] —
    i.e. that no event fires after the last act.
    """
    if not isinstance(story, dict):
        raise ValueError(f"{where}: story must be an object")
    acts = story.get("acts")
    if not isinstance(acts, list) or not acts:
        raise ValueError(f"{where}: story.acts must be a non-empty list")
    out = []
    for i, act in enumerate(acts):
        here = f"{where}.acts[{i}]"
        if not isinstance(act, dict):
            raise ValueError(f"{here} must be an object")
        for key in ("tick", "title", "narrative"):
            if key not in act:
                raise ValueError(f"{here} needs {key!r}")
        tick = act["tick"]
        if isinstance(tick, bool) or not isinstance(tick, int) or tick <= 0:
            raise ValueError(f"{here}.tick must be a positive integer")
        win = act.get("window", [tick, tick + 120])
        if (not isinstance(win, list) or len(win) != 2
                or not all(isinstance(x, int) for x in win) or win[0] >= win[1]):
            raise ValueError(f"{here}.window must be [start, end] ticks, start < end")
        for j, p in enumerate(act.get("predict") or []):
            ph = f"{here}.predict[{j}]"
            if not isinstance(p, dict) or "series" not in p or "dir" not in p:
                raise ValueError(f"{ph} needs series and dir")
            if str(p["series"]).split(":")[0] not in SERIES_KINDS:
                raise ValueError(f"{ph}: unknown series kind in {p['series']!r} "
                                 f"(one of {', '.join(SERIES_KINDS)})")
            if p["dir"] not in DIRECTIONS:
                raise ValueError(f"{ph}.dir must be 'up' or 'down'")
        out.append(act)
    out.sort(key=lambda a: a["tick"])
    if events:
        # Each event belongs to the first act at or after it; only an event
        # after the last act would go un-narrated.
        last = out[-1]["tick"]
        late = [e for e in events if int(e.get("tick", 0) or 0) > last]
        if late:
            raise ValueError(f"{where}: event(s) after the last act "
                             f"({', '.join(str(e.get('kind')) for e in late)}) "
                             "have no narration")
    return {**story, "acts": out}


def load_story(path: str) -> dict[str, Any] | None:
    """The validated `story` block of a scenario file, or None (cached by
    mtime; a broken block is logged and treated as absent)."""
    if not path:
        return None
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    hit = _cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        with open(path) as f:
            raw = json.load(f)
        story = validate(raw.get("story"), raw.get("events") or [], where=path) \
            if raw.get("story") is not None else None
    except (OSError, ValueError) as exc:
        logger.warning("story: %s ignored (%s)", path, exc)
        story = None
    _cache[path] = (mtime, story)
    return story


def message_for(act: dict[str, Any], story: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """(message, data) for one act's STORY SessionEvent."""
    n = act.get("act", "")
    msg = f"Act {n} — {act['title']}: {act['narrative']}"
    data = {"story": story.get("id", ""), "story_title": story.get("title", ""),
            "act": n, "title": act["title"], "narrative": act["narrative"],
            "watch": list(act.get("watch") or []), "tick": int(act["tick"])}
    return msg, data


async def advance(server: Any, tick: int) -> None:
    """Broadcast every act whose tick has arrived, once per session.

    Called from ExchangeServer._advance_calendar only while flag_on(); never
    raises (a narration problem must not stop the tick).
    """
    try:
        story = load_story(getattr(server.scenario, "source", "") or "")
        if not story:
            return
        key = (server.scenario.source, int(server.session_open_tick))
        fired = getattr(server, "_story_fired", None)
        if fired is None or fired[0] != key:
            fired = (key, set())
            server._story_fired = fired
        from shared.messages import SessionEvent
        for act in story["acts"]:
            ident = int(act["tick"])
            if ident > tick or ident in fired[1]:
                continue
            fired[1].add(ident)
            msg, data = message_for(act, story)
            await server._broadcast(SessionEvent(event=STORY_EVENT, message=msg,
                                                 data=data))
    except Exception:                                   # pragma: no cover
        logger.exception("story narration failed — skipped")
