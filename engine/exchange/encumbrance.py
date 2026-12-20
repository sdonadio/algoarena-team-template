"""
exchange/encumbrance.py — the one ledger of assets a seat holds but may not
sell (docs/MULTI_ASSET_IMPLEMENTATION.md §22.5, §IV.7).

Three reasons share it:

* ``lockup``          M20 §20.6 — IPO-exit shares and anchor allocations,
                      locked until ``until_tick`` (LOCKUP_EXPIRY, the
                      ``LOCKUP`` reject code). Owned by the private-capital
                      extension (exchange/firm_types/pc_engine.py), which
                      keeps its exact M20 behaviour and season-file form.
* ``primary``         M22 §22.3 — the basket (or the ETF shares) of a
                      creation / redemption waiting for its strike boundary.
                      Released at the strike, or when the request is
                      cancelled (a forced liquidation releases it first).
* ``repo_collateral`` M24 §24.2 — a bond posted against a repo ticket,
                      encumbered in place until the ticket closes or defaults.

One server owns one ledger (``server.encumbrances``). The order path asks it
whether a sell (or a short) would take the seat below what it may deliver:
``_place_order`` rejects ``ENCUMBERED`` (``LOCKUP`` when the binding entry is
a lockup). An EMPTY ledger answers at once, so with every Part IV flag off
and no lockup the order path is unchanged.

Pure bookkeeping: no I/O, no messages; the reject is built by the caller.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Reason = Literal["lockup", "primary", "repo_collateral"]
REASONS: tuple[str, ...] = ("lockup", "primary", "repo_collateral")


@dataclass
class Encumbrance:
    """`qty` units of one symbol a seat may not sell, and why."""

    qty: int
    reason: Reason
    ref: str                       # request id, repo ticket id, IPO symbol
    until_tick: int | None = None  # lockups only
    # Lockups stay on the ledger (and in the season file) after they expire,
    # flagged, exactly as M20 kept them.
    expired: bool = False
    # Owner-specific fields carried verbatim (M20: "firm", "anchor").
    meta: dict[str, Any] = field(default_factory=dict)

    def live(self, tick: int | None) -> bool:
        """Binding right now (an expired or past-due lockup is not)."""
        if self.expired:
            return False
        return (self.until_tick is None or tick is None
                or int(tick) < int(self.until_tick))


class Encumbrances:
    """Every encumbrance of one venue, in the order they were added (so a
    view of the lockups lists them exactly as M20's list did). See the
    module docstring."""

    def __init__(self) -> None:
        self._rows: list[tuple[str, str, Encumbrance]] = []

    # ── Truthiness: "is there anything at all?" ───────────────────────

    def __bool__(self) -> bool:
        return bool(self._rows)

    def __len__(self) -> int:
        return len(self._rows)

    # ── Mutation ──────────────────────────────────────────────────────

    def add(self, bot: str, symbol: str, enc: Encumbrance) -> None:
        """Record one encumbrance (qty <= 0 is ignored)."""
        if int(enc.qty) <= 0:
            return
        if enc.reason not in REASONS:
            raise ValueError(f"unknown encumbrance reason {enc.reason!r}")
        self._rows.append((str(bot), str(symbol), enc))

    def release(self, bot: str, ref: str) -> int:
        """Drop every entry of `bot` carrying `ref`. Returns the units freed."""
        freed = sum(int(e.qty) for b, _s, e in self._rows if b == bot and e.ref == ref)
        self._rows = [r for r in self._rows if not (r[0] == bot and r[2].ref == ref)]
        return freed

    def clear(self, reason: str | None = None) -> None:
        """Forget every entry (of one reason)."""
        if reason is None:
            self._rows.clear()
        else:
            self._rows = [r for r in self._rows if r[2].reason != reason]

    def expire(self, tick: int) -> list[tuple[str, str, Encumbrance]]:
        """Flag the lockups whose `until_tick` has come (LOCKUP_EXPIRY).
        Returns the newly expired (bot, symbol, entry), in ledger order."""
        out = []
        for bot, sym, e in self._rows:
            if e.reason == "lockup" and not e.expired and e.until_tick is not None \
                    and int(tick) >= int(e.until_tick):
                e.expired = True
                out.append((bot, sym, e))
        return out

    # ── Queries ───────────────────────────────────────────────────────

    def entries(self, reason: str | None = None) -> list[tuple[str, str, Encumbrance]]:
        """(bot, symbol, entry) in ledger order."""
        return [r for r in self._rows if reason is None or r[2].reason == reason]

    def encumbered(self, bot: str, symbol: str, tick: int | None = None,
                   reasons: tuple[str, ...] | None = None) -> int:
        """Units of `symbol` `bot` may not sell right now."""
        return sum(int(e.qty) for b, s, e in self._rows
                   if b == bot and s == symbol and e.live(tick)
                   and (reasons is None or e.reason in reasons))

    def available(self, portfolio: Any, symbol: str, tick: int | None = None) -> int:
        """max(0, position − encumbered): what the seat may deliver or sell."""
        pos = int((getattr(portfolio, "positions", None) or {}).get(symbol, 0))
        bot = str(getattr(portfolio, "team_id", ""))
        return max(0, pos - self.encumbered(bot, symbol, tick))

    def has_other_than(self, bot: str, symbol: str, reason: str,
                       tick: int | None = None) -> bool:
        """True when `bot` has a live entry in `symbol` of another reason."""
        return any(b == bot and s == symbol and e.reason != reason and e.live(tick)
                   for b, s, e in self._rows)

    def sell_error(self, bot: str, symbol: str, worst_pos: int,
                   tick: int | None = None) -> tuple[str, str] | None:
        """(code, text) when a sell that leaves `worst_pos` would dip into
        encumbered units, else None.

        Lockup-only bindings are the private-capital extension's to answer
        (its M20 check runs first, with its own wording); this check speaks
        only when a non-lockup entry exists for the seat and symbol, and then
        counts every live entry (a basket both locked and pending a creation
        cannot be sold twice).
        """
        if not self._rows or not self.has_other_than(bot, symbol, "lockup", tick):
            return None
        total = self.encumbered(bot, symbol, tick)
        if total <= 0 or worst_pos >= total:
            return None
        locked = self.encumbered(bot, symbol, tick, reasons=("lockup",))
        if locked and worst_pos < locked:
            return ("LOCKUP", f"{locked:,} {symbol} locked")
        why = sorted({e.reason for b, s, e in self._rows
                      if b == bot and s == symbol and e.live(tick)})
        return ("ENCUMBERED",
                f"{total:,} {symbol} are encumbered ({', '.join(why)}) — this "
                f"sell would leave {worst_pos:+,}, below the {total:,} you must "
                f"keep to deliver")


def ledger_of(server: Any) -> Encumbrances:
    """The server's ledger, created on first use (stand-in servers in tests
    and offline tools may not have one)."""
    led = getattr(server, "encumbrances", None)
    if led is None:
        led = Encumbrances()
        try:
            server.encumbrances = led
        except AttributeError:
            pass
    return led
