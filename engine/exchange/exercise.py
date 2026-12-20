"""
exchange/exercise.py — option expiry: exercise and assignment (M12 §12.3).

Called by SettlementEngine.expire() for an option spec whose expiry has been
reached (tick bridge or day clock). In order:

1. Resting orders on the contract are cancelled (reason "expiry") through the
   venue's own sweep.
2. Settlement spot ``S*`` = the underlying's venue mark. ITM test by one
   price tick: ``S* − K ≥ tick`` (call) / ``K − S* ≥ tick`` (put). OTM
   contracts expire worthless: positions zeroed, no cash.
3. Index (cash-settled) options: every long receives ``(S* − K)⁺ × multiplier (10) ×
   qty`` (call; ``(K − S*)⁺`` put) and every short pays the same — cash
   settlement needs no pairing.
4. Single names (physical): longs auto-exercise — ``100 × qty`` shares bought
   (call) / sold (put) at ``K`` through ``instruments.apply_fill(equity_spec,
   …, fee=0)``. Shorts are assigned PRO RATA: ``floor(short_qty × exercised /
   open_interest)`` each, the remainder one contract at a time by a seeded
   draw (``random.Random(f"{symbol}:{day}")``) so a replay reproduces it.
   Each assigned short delivers (call) / receives (put) the shares at ``K``.
   Open interest long == short by construction on a CLOB; if a liquidation
   left them unequal, the venue absorbs the difference (logged) — longs are
   always delivered, unassigned shorts expire worthless.
5. Position limits are NOT enforced on deliveries; a team left over its
   equity limit gets an owner-only ``POSITION_OVER_LIMIT`` event and may only
   reduce (exchange/options_engine.py:may_reduce).
6. Broadcast ``EXERCISE`` ``{symbol, settlement_spot, exercised, assigned,
   itm, cash_settled, strike, right}`` then ``EXPIRY`` ``{symbol,
   settlement_price, positions_closed}``; the book is removed.

Net worth is continuous through expiry. A cash-settled leg is closed at its
intrinsic value (premium realised against the cash it pays); a physical leg
is closed at zero (premium realised) and its exercise value arrives as
shares booked at ``K``. Early exercise is out of scope (§D.2): the American price is
the binomial value, but no exercise action exists for students — except in a
week with ``early_exercise_enabled`` (M27 §27.5, exchange/early_exercise.py),
which reuses ``allocate`` below with the seed ``symbol:tick``.
"""

from __future__ import annotations

import logging
import random
from typing import TYPE_CHECKING, Any

import exchange.config as config
import exchange.instruments as instruments
import plugins.instruments.options as opt
from shared.messages import SessionEvent

if TYPE_CHECKING:
    from plugins.instruments.spec import InstrumentSpec

logger = logging.getLogger("exchange.server")


def is_itm(spec: "InstrumentSpec", spot: float) -> bool:
    """In the money by at least one price tick at the settlement spot."""
    K = float(spec.params["strike"])
    tick = float(spec.tick_size)
    if opt.parse_right(spec.params["right"]):
        return spot - K >= tick - 1e-12
    return K - spot >= tick - 1e-12


def intrinsic(spec: "InstrumentSpec", spot: float) -> float:
    K = float(spec.params["strike"])
    if opt.parse_right(spec.params["right"]):
        return max(spot - K, 0.0)
    return max(K - spot, 0.0)


def allocate(shorts: dict[str, int], exercised: int, seed: str) -> dict[str, int]:
    """Pro-rata assignment of `exercised` contracts over `shorts` {team: qty>0}.

    floor(short × exercised / OI) each, then the remainder one contract at a
    time to a seeded random short with capacity left. Never assigns a team
    more than it is short; the total is min(exercised, OI).
    """
    oi = sum(shorts.values())
    target = min(int(exercised), oi)
    if target <= 0 or oi <= 0:
        return {}
    alloc = {t: (q * target) // oi for t, q in shorts.items()}
    left = target - sum(alloc.values())
    rng = random.Random(seed)
    order = sorted(shorts)
    while left > 0:
        room = [t for t in order if alloc[t] < shorts[t]]
        pick = rng.choice(room)
        alloc[pick] += 1
        left -= 1
    return {t: q for t, q in alloc.items() if q}


def _close_option_leg(p: Any, spec: "InstrumentSpec", value: float) -> None:
    """Realise the option position at `value` per share and drop it."""
    sym = spec.symbol
    qty = p.positions.get(sym, 0)
    if qty:
        avg = p.avg_cost.get(sym, value)
        p.realized_pnl += (value - avg) * qty * spec.multiplier
    p.positions.pop(sym, None)
    p.avg_cost.pop(sym, None)


async def exercise_and_expire(engine: Any, sym: str,
                              spec: "InstrumentSpec") -> dict[str, Any]:
    """Run §12.3 for one contract on `engine.s` (the venue). Returns the
    EXERCISE payload (tests)."""
    s = engine.s
    und = spec.underlying
    spot = float(s.ref_prices.get(und) or s.registry.prices.get(und) or 0.0)
    K = float(spec.params["strike"])
    call = opt.parse_right(spec.params["right"])
    cash = opt.is_cash_settled(spec)
    mult = float(spec.multiplier)
    book = s.books.get(sym)
    if book is not None:
        # Only owners with something resting: an expiry Friday expires dozens
        # of contracts in one tick, and the sweep scans the whole book.
        owners = {o.team_id for o in getattr(book, "_orders", {}).values()}
        for team_id in [t for t in s.portfolios if t in owners]:
            await s._cancel_resting_orders(team_id, "expiry", symbol=sym)

    holders = [p for p in s.portfolios.values() if p.positions.get(sym)]
    longs = {p.team_id: p.positions[sym] for p in holders if p.positions[sym] > 0}
    shorts = {p.team_id: -p.positions[sym] for p in holders if p.positions[sym] < 0}
    closed = {p.team_id: p.positions[sym] for p in holders}
    itm = spot > 0 and is_itm(spec, spot)
    value = intrinsic(spec, spot) if itm else 0.0
    exercised = sum(longs.values()) if itm else 0
    assigned: dict[str, int] = {}
    touched: set[str] = set(closed)

    try:
        day = int(s.day_index())
    except Exception:
        day = 0
    if itm and cash:
        for tid, q in longs.items():
            p = s.portfolios[tid]
            p._credit(spec.currency, value * mult * q)
            _close_option_leg(p, spec, value)
        for tid, q in shorts.items():
            p = s.portfolios[tid]
            p._credit(spec.currency, -value * mult * q)
            _close_option_leg(p, spec, value)
            assigned[tid] = q
    elif itm:
        eq_spec = s.specs[und]
        assigned = allocate(shorts, exercised, f"{sym}:{day}")
        oi = sum(shorts.values())
        if oi != exercised:
            logger.warning("EXERCISE  %s open interest mismatch: %d long vs %d "
                           "short — the venue absorbs %+d contracts", sym,
                           exercised, oi, exercised - sum(assigned.values()))
        long_side = "buy" if call else "sell"
        short_side = "sell" if call else "buy"
        # Physical legs close at ZERO: the premium is realised on the option
        # and the exercise value arrives as shares booked at K (realised when
        # they are sold) — closing at intrinsic would count it twice.
        for tid, q in longs.items():
            p = s.portfolios[tid]
            _close_option_leg(p, spec, 0.0)
            instruments.apply_fill(p, eq_spec, long_side, K, int(q * mult), 0.0)
        for tid, q in shorts.items():
            p = s.portfolios[tid]
            a = assigned.get(tid, 0)
            if a:
                instruments.apply_fill(p, eq_spec, short_side, K, int(a * mult), 0.0)
            _close_option_leg(p, spec, 0.0)
    else:
        for p in holders:
            _close_option_leg(p, spec, 0.0)

    # Close the book: nothing more can trade, rest or trigger on it.
    for p in s.portfolios.values():
        p.positions.pop(sym, None)
        p.avg_cost.pop(sym, None)
        if book is not None:
            book.cancel_team_orders(p.team_id)
    s.books.pop(sym, None)
    s.price_engines.pop(sym, None)
    s.stop_orders.pop(sym, None)
    s.moc_orders.pop(sym, None)
    s.expired.add(sym)
    s.listed_instruments.pop(sym, None)
    s.ref_prices[sym] = value if value else 0.0
    s.options.drop_contract(sym)

    # Deliveries are not position-limited; say so to anyone now over.
    over: list[tuple[str, int, float]] = []
    if itm and not cash:
        eq_spec = s.specs[und]
        for tid in touched:
            p = s.portfolios[tid]
            limit = s.position_limit_for(tid, eq_spec)
            q = p.positions.get(und, 0)
            if limit > 0 and abs(q) > limit:
                over.append((tid, q, limit))
                s.options.mark_over_limit(tid, und)

    logger.info("EXERCISE  %s  S*=%.4f K=%.4f %s  exercised=%d assigned=%s",
                sym, spot, K, "ITM" if itm else "OTM", exercised, assigned)
    for tid in touched:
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
    payload = {"symbol": sym, "underlying": und,
               "settlement_spot": round(spot, 4), "strike": K,
               "right": "call" if call else "put", "itm": itm,
               "cash_settled": cash, "exercised": exercised,
               "assigned": assigned,
               "intrinsic": round(value, 6)}
    await s._broadcast(SessionEvent(
        event="EXERCISE",
        message=(f"{sym} expired {'in' if itm else 'out of'} the money at "
                 f"{spot:.2f} — {exercised} contract(s) "
                 f"{'cash-settled' if cash else 'exercised'}"
                 if itm else f"{sym} expired worthless at {spot:.2f}"),
        data=payload))
    await s._broadcast(SessionEvent(
        event="EXPIRY",
        message=(f"{sym} expired — "
                 + ("cash-settled at intrinsic" if cash else
                    "exercised into shares at the strike" if itm else
                    "worthless")),
        data={"symbol": sym, "settlement_price": round(value, 4),
              "positions_closed": closed}))
    return payload
