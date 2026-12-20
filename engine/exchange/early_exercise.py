"""
exchange/early_exercise.py — student early exercise of American options
(M27 §27.5), flag ``early_exercise_enabled`` (requires ``options_enabled``).

Overturns §D item 2 (price-only American options) for the weeks that turn
the flag on; approved to build and merge behind it (default OFF). With the
flag off an ExerciseRequest on an option is rejected ``EXERCISE_DISABLED``
(ErrorMsg + ExerciseNotice "rejected") and nothing else happens: no quota,
no queue, no tape record of its own.

* ``ExerciseRequest(symbol, quantity)`` (M25's class) on an AMERICAN option —
  single names; ``ARENA10_*`` and any European contract are rejected
  ``EXERCISE_EUROPEAN``. Quantity ≤ the long position minus encumbrances
  (checked at request time and again when processed). One quota unit per
  request. Out-of-the-money exercise is allowed (the holder's loss) with a
  warning in ``detail``.
* Processed at the END of the tick, after matching, through §12.3's
  physical-delivery path: the exerciser buys (call) / sells (put) ``100 ×
  qty`` shares at ``K`` and the option leg closes at zero (premium realised);
  the same quantity is ASSIGNED to the shorts that tick pro rata, the
  remainder by a seeded draw (seed = ``symbol:tick``, reproducible —
  exchange/exercise.py:allocate). Requests on one symbol in one tick are
  pooled into one assignment.
* ``ExerciseNotice(kind="exercised" | "assigned")`` to each party (protocol
  4), a public ``EXERCISE`` event with ``{early: true}``, PortfolioUpdates.
* Margin is recomputed immediately for both sides (the span cache is keyed
  on positions, and the underlying's entry is dropped); the maintenance
  check later in the same tick can liquidate an assigned short.
* An assignment-created short is exempt from locate at creation (as at
  expiry) and then pays borrow, is under SSR and the share limit
  (``POSITION_OVER_LIMIT``, reduce only).
* Marks do not change: the CRR price already assumes optimal exercise.
"""

from __future__ import annotations

import logging
import math
from typing import Any

import exchange.instruments as instruments
import plugins.instruments.options as opt
from exchange.exercise import allocate
from shared.messages import ErrorMsg, ExerciseNotice, SessionEvent

logger = logging.getLogger("exchange.server")

FLAG = "early_exercise_enabled"


# ════════════════════════════════════════════════════════════════════════════
# The decision (pure; the §27.5 worked example)
# ════════════════════════════════════════════════════════════════════════════

def interest_on_strike(K: float, r: float, tau_days: float,
                       days_per_year: float = 252.0) -> float:
    """``K (1 − e^{−rτ})`` — what a call holder earns by paying K later."""
    return float(K) * (1.0 - math.exp(-float(r) * float(tau_days) / days_per_year))


def exercise_before_dividend(S: float, K: float, D: float, r: float,
                             tau_days: float, time_value: float = 0.0) -> bool:
    """A deep ITM American call should be exercised just before the ex-date
    when the dividend beats the interest on K plus the remaining time value
    (§27.5: S 200, K 150, D 3.00, τ 10 days, r 4.5% → 0.27 < 3.00 → True)."""
    if S <= K:
        return False
    return float(D) > interest_on_strike(K, r, tau_days) + max(0.0, float(time_value))


# ════════════════════════════════════════════════════════════════════════════
# The engine
# ════════════════════════════════════════════════════════════════════════════

class EarlyExerciseEngine:
    """Queues ExerciseRequests on options and runs them at the tick's end."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self.requests: list[tuple[Any, str, Any]] = []
        # One entry per processed exercise, for the sim report, readiness and
        # the dashboard: {tick, symbol, underlying, team, quantity, strike,
        # right, spot, itm, assigned {team: qty}, request_id}.
        self.log: list[dict[str, Any]] = []
        # (team, kind) → ExerciseNotices delivered to a connected client.
        self.delivered: dict[tuple[str, str], int] = {}

    @property
    def active(self) -> bool:
        sc = self.s.scenario
        return bool(sc.flag(FLAG)) and bool(sc.flag("options_enabled"))

    # ------------------------------------------------------------------
    # Requests
    # ------------------------------------------------------------------

    async def _reject(self, ws: Any, team_id: str, msg: Any, code: str,
                      detail: str, record: bool = True) -> None:
        note = ExerciseNotice(symbol=msg.symbol, kind="rejected",
                              quantity=int(msg.quantity), request_id=msg.request_id,
                              detail=code)
        if record:
            self.s._record_aux(type="exercise_notice", team_id=team_id,
                               **note.model_dump(exclude={"type"}))
        if ws is not None:
            await self.s._send(ws, ErrorMsg(code=code, message=detail))
            await self.s._send(ws, note)

    def _available(self, team_id: str, symbol: str) -> int:
        p = self.s.portfolios.get(team_id)
        have = int(p.positions.get(symbol, 0)) if p is not None else 0
        enc = getattr(self.s, "encumbrances", None)
        if enc is not None and getattr(enc, "entries", None):
            try:
                have -= int(enc.encumbered(team_id, symbol))
            except Exception:
                pass
        return have

    async def handle(self, ws: Any, msg: Any, team_id: str) -> None:
        """An ExerciseRequest on an option symbol."""
        s = self.s
        if not self.active:
            await self._reject(ws, team_id, msg, "EXERCISE_DISABLED",
                               "Early exercise is not enabled this week — options "
                               "are exercised automatically at expiry", record=False)
            return
        spec = s.specs[msg.symbol]
        if not opt.is_american(spec):
            await self._reject(ws, team_id, msg, "EXERCISE_EUROPEAN",
                               f"{msg.symbol} is European — exercised only at expiry")
            return
        if not s.session_open:
            await self._reject(ws, team_id, msg, "SESSION_CLOSED",
                               "Session not open — exercises run at the end of an open tick")
            return
        if not s._take_quota(team_id):
            await self._reject(ws, team_id, msg, "RATE_LIMITED",
                               "Message quota exceeded (an exercise counts as one)")
            return
        q = int(msg.quantity)
        if q <= 0 or q > self._available(team_id, msg.symbol):
            await self._reject(ws, team_id, msg, "INSUFFICIENT_POSITION", (
                f"Exercise {q} {msg.symbol}: you may exercise at most "
                f"{max(0, self._available(team_id, msg.symbol))} (your long position "
                f"less anything encumbered)"))
            return
        self.requests.append((ws, team_id, msg))

    def on_close(self) -> None:
        """Unprocessed requests do not survive the session."""
        self.requests = []

    # ------------------------------------------------------------------
    # End of tick
    # ------------------------------------------------------------------

    async def on_tick(self) -> None:
        """Process the tick's requests (after matching). Never raises."""
        if not self.requests:
            return
        pending, self.requests = self.requests, []
        try:
            by_symbol: dict[str, list[tuple[Any, str, Any, int]]] = {}
            for ws, team_id, msg in pending:
                sym = msg.symbol
                if sym not in self.s.books:
                    await self._reject(ws, team_id, msg, "EXERCISE_UNSUPPORTED",
                                       f"{sym} is no longer listed")
                    continue
                q = int(msg.quantity)
                taken = sum(x[3] for x in by_symbol.get(sym, []) if x[1] == team_id)
                if q <= 0 or q > self._available(team_id, sym) - taken:
                    await self._reject(ws, team_id, msg, "INSUFFICIENT_POSITION", (
                        f"Exercise {q} {sym}: your position changed before the "
                        f"end of the tick"))
                    continue
                by_symbol.setdefault(sym, []).append((ws, team_id, msg, q))
            for sym, reqs in by_symbol.items():
                await self._exercise(sym, reqs)
        except Exception:
            logger.exception("early exercise failed — requests dropped")

    async def _exercise(self, sym: str, reqs: list[tuple[Any, str, Any, int]]) -> None:
        s = self.s
        spec = s.specs[sym]
        und = spec.underlying
        eq_spec = s.specs[und]
        K = float(spec.params["strike"])
        call = opt.parse_right(spec.params["right"])
        mult = float(spec.multiplier)
        spot = float(s.ref_prices.get(und) or s.registry.prices.get(und) or 0.0)
        tick = int(s.tick)
        total = sum(q for *_, q in reqs)
        exercisers = {r[1] for r in reqs}
        shorts = {p.team_id: -p.positions[sym] for p in s.portfolios.values()
                  if p.positions.get(sym, 0) < 0 and p.team_id not in exercisers}
        assigned = allocate(shorts, total, f"{sym}:{tick}")
        if sum(assigned.values()) != total:
            logger.warning("EARLY EXERCISE  %s: %d exercised vs %d open short — the "
                           "venue absorbs %+d contracts", sym, total, sum(shorts.values()),
                           total - sum(assigned.values()))
        itm = spot > 0 and (spot - K if call else K - spot) > 0
        long_side, short_side = ("buy", "sell") if call else ("sell", "buy")
        touched: set[str] = set()
        notes: list[tuple[str, Any, ExerciseNotice]] = []
        for ws, team_id, msg, q in reqs:
            p = s.portfolios[team_id]
            self._close_leg(p, sym, q, mult)
            n = int(q * mult)
            instruments.apply_fill(p, eq_spec, long_side, K, n, 0.0)
            touched.add(team_id)
            warn = "" if itm else (f"; out of the money at {spot:.2f} — exercising "
                                   f"lost the option's value")
            notes.append((team_id, ws, ExerciseNotice(
                symbol=sym, kind="exercised", quantity=q, strike=K,
                deliveries={sym: -q, und: n if call else -n},
                cash=round(-K * n if call else K * n, 4), request_id=msg.request_id,
                detail=f"early{warn}")))
            self.log.append({"tick": tick, "symbol": sym, "underlying": und,
                             "team": team_id, "quantity": q, "strike": K,
                             "right": "call" if call else "put",
                             "spot": round(spot, 4), "itm": itm,
                             "assigned": dict(assigned), "request_id": msg.request_id})
        for team_id, a in sorted(assigned.items()):
            p = s.portfolios[team_id]
            self._close_leg(p, sym, -a, mult)
            n = int(a * mult)
            instruments.apply_fill(p, eq_spec, short_side, K, n, 0.0)
            touched.add(team_id)
            notes.append((team_id, s.clients.get(team_id), ExerciseNotice(
                symbol=sym, kind="assigned", quantity=a, strike=K,
                deliveries={sym: a, und: -n if call else n},
                cash=round(K * n if call else -K * n, 4),
                detail="early exercise assigned to you (pro rata, seeded)")))
        # Margin: recompute now for both sides (§27.5 consequence 4).
        for tid in touched:
            cache = getattr(s.portfolios[tid], "margin_cache", None)
            if isinstance(cache, dict):
                cache.pop(und, None)
        over: list[tuple[str, int, float]] = []
        for tid in touched:
            limit = s.position_limit_for(tid, eq_spec)
            q = s.portfolios[tid].positions.get(und, 0)
            if limit > 0 and abs(q) > limit:
                over.append((tid, q, limit))
                s.options.mark_over_limit(tid, und)
        for team_id, ws, note in notes:
            s._record_aux(type="exercise_notice", team_id=team_id,
                          **note.model_dump(exclude={"type"}))
            if ws is not None:
                await s._send(ws, note)
                key = (team_id, note.kind)
                self.delivered[key] = self.delivered.get(key, 0) + 1
        for tid in sorted(touched):
            ws = s.clients.get(tid)
            if ws:
                await s._send(ws, s.portfolios[tid].to_message(s.ref_prices, s.specs))
        for tid, q, limit in over:
            ws = s.clients.get(tid)
            if ws:
                await s._send(ws, SessionEvent(
                    event="POSITION_OVER_LIMIT",
                    message=(f"Exercise left you {q:+d} {und} (limit ±{limit:g}) — "
                             f"you may only reduce it"),
                    data={"symbol": und, "position": q, "limit": limit,
                          "source": sym}))
        logger.info("EARLY EXERCISE  %s  S=%.4f K=%.4f  %d exercised by %s  assigned=%s",
                    sym, spot, K, total, sorted(exercisers), assigned)
        await s._broadcast(SessionEvent(
            event="EXERCISE",
            message=(f"{sym}: {total} contract(s) exercised early at {K:g} — "
                     f"assigned pro rata to the shorts"),
            data={"symbol": sym, "underlying": und, "strike": K,
                  "right": "call" if call else "put", "early": True,
                  "settlement_spot": round(spot, 4), "itm": itm,
                  "exercised": total, "assigned": dict(assigned),
                  "cash_settled": False, "tick": tick}))

    @staticmethod
    def _close_leg(p: Any, sym: str, signed: int, mult: float) -> None:
        """Close `signed` contracts of the option at zero (premium realised)
        — the exercise value arrives as shares booked at K, exactly as at
        expiry (exchange/exercise.py)."""
        qty = int(p.positions.get(sym, 0))
        avg = p.avg_cost.get(sym, 0.0)
        p.realized_pnl += (0.0 - avg) * signed * mult
        left = qty - signed
        if left:
            p.positions[sym] = left
        else:
            p.positions.pop(sym, None)
            p.avg_cost.pop(sym, None)

    def stats(self) -> dict[str, Any]:
        return {"exercises": len(self.log),
                "contracts": sum(e["quantity"] for e in self.log),
                "assigned": sum(sum(e["assigned"].values()) for e in self.log)}
