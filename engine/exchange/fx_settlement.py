"""
exchange/fx_settlement.py — FX settlement: spot T+2 and physical forwards (M11).

docs/MULTI_ASSET_IMPLEMENTATION.md §11.2.

Spot (settlement "cash_t2")
---------------------------
A buy of q lots of EURUSD at p books, at fill time, two currency LEGS in
`portfolio.pending_settlements`:

    {"symbol": "EURUSD", "ccy": "EUR", "amount": +q·1000,   "due_tick": …, "due_day": …}
    {"symbol": "EURUSD", "ccy": "USD", "amount": −q·1000·p, "due_tick": …, "due_day": …}

Nothing else moves except the venue fee/rebate, which is charged in USD at
fill time like every other class (§8.4 simplification). Until the legs are
due they count in `net_worth` at the CURRENT rate — so an unsettled trade is
marked to market — and on the due tick/day `on_tick` moves them into
`cash_by_ccy`: the value is identical either side of the move, so net worth
is continuous across settlement. The signed lot count per pair is still kept
in `positions` / `avg_cost` (P&L attribution, position limits); its
`position_value` is zero (exchange/instruments.py) because the legs carry
the value. Realised P&L on a closing fill is converted from the quote
currency to USD at the fill-time rate.

The clock: M10's day clock
--------------------------
In a scored week a leg is stamped `due_day = day_index() + FX_SETTLE_DAYS`
and settles from the day hook (`on_day`, registered on
SettlementEngine.day_hooks) when the day clock reaches it — T+2 on the
calendar, across session closes (day_offset is persisted).

Open play (week 0) FREEZES the day clock (§D.3), so a trade there would
never settle on it. Only there a leg is stamped with a tick instead,
`due_tick = tick + FX_SETTLE_DAYS × TICKS_PER_DAY` (absolute venue ticks),
and SettlementEngine.on_tick settles it (`on_tick`). A leg carries exactly
one of the two stamps.

Forwards (settlement "physical")
--------------------------------
No cash moves on a forward fill (fees aside). Closing a forward before
expiry cash-settles the closed part's P&L in the quote currency. At expiry
(SettlementEngine.expire → `deliver_forward`) every open position exchanges
the two currencies at its contracted rate, the position's avg_cost:
long q lots → +q·1000 base ccy, −q·1000·avg quote ccy.
"""

from __future__ import annotations

import logging
import weakref
from typing import TYPE_CHECKING, Any

import exchange.config as config
import exchange.fx_ledger as fx_ledger

if TYPE_CHECKING:
    from plugins.instruments.spec import InstrumentSpec

logger = logging.getLogger("exchange.server")

_VENUE_CCY = fx_ledger.BASE
_clock_ref: "weakref.ref[Any] | None" = None


def set_clock(server: Any) -> None:
    """The venue whose tick/day stamps new legs (set by the server)."""
    global _clock_ref
    _clock_ref = weakref.ref(server) if server is not None else None


def _clock() -> Any:
    return _clock_ref() if _clock_ref is not None else None


def settle_after_ticks() -> int:
    """T+N on the tick bridge: FX_SETTLE_DAYS × TICKS_PER_DAY ticks."""
    return max(0, int(config.FX_SETTLE_DAYS)) * max(1, int(config.TICKS_PER_DAY))


def due_stamp(server: Any = None) -> tuple[int | None, int | None]:
    """(due_tick, due_day) for a trade booked now — exactly one is set: the
    day on a live day clock, the tick while it is frozen (open play)."""
    import exchange.day_clock as day_clock
    srv = server if server is not None else _clock()
    if srv is not None and not day_clock.frozen(srv):
        try:
            day = int(srv.day_index())
        except Exception:
            day = 0
        return None, day + max(0, int(config.FX_SETTLE_DAYS))
    tick = int(getattr(srv, "tick", 0)) if srv is not None else 0
    return tick + settle_after_ticks(), None


def is_t2(spec: "InstrumentSpec") -> bool:
    return spec.settlement == "cash_t2"


def is_physical_fx(spec: "InstrumentSpec") -> bool:
    return spec.asset_class == "fx" and spec.settlement == "physical"


def _legs(spec: "InstrumentSpec") -> tuple[str, str]:
    return str(spec.params["base_ccy"]), str(spec.params["quote_ccy"])


def _charge_fees(portfolio: Any, fee: float, rebate: float) -> None:
    portfolio._credit(_VENUE_CCY, rebate - fee)
    portfolio.total_fees_paid += fee
    portfolio.total_rebates_earned += rebate


def _book_lots(portfolio: Any, spec: "InstrumentSpec", price: float,
               signed: int) -> float:
    """Signed-lot bookkeeping; returns the realised P&L in QUOTE currency
    (already folded into realized_pnl converted to USD)."""
    before = portfolio.realized_pnl
    portfolio._book_signed_fill(spec.symbol, price, signed, spec.multiplier)
    local = portfolio.realized_pnl - before
    if local:
        quote = spec.currency
        rate = 1.0 if quote == _VENUE_CCY else fx_ledger.rate_to_base(quote)
        portfolio.realized_pnl = before + local * rate
    return local


def apply_t2_fill(portfolio: Any, spec: "InstrumentSpec", side: str,
                  price: float, qty: int, fee: float, rebate: float = 0.0,
                  server: Any = None) -> None:
    """Book one side of an FX spot fill: fees now, both legs pending T+2."""
    _charge_fees(portfolio, fee, rebate)
    signed = qty if side == "buy" else -qty
    _book_lots(portfolio, spec, price, signed)
    base_ccy, quote_ccy = _legs(spec)
    due_tick, due_day = due_stamp(server)
    units = signed * spec.multiplier
    pending = portfolio.pending_settlements
    pending.append({"symbol": spec.symbol, "ccy": base_ccy,
                    "amount": float(units), "due_tick": due_tick,
                    "due_day": due_day})
    pending.append({"symbol": spec.symbol, "ccy": quote_ccy,
                    "amount": float(-units * price), "due_tick": due_tick,
                    "due_day": due_day})


def apply_forward_fill(portfolio: Any, spec: "InstrumentSpec", side: str,
                       price: float, qty: int, fee: float,
                       rebate: float = 0.0) -> None:
    """Book one side of an FX forward fill.

    No notional moves. The part of the fill that CLOSES an existing position
    cash-settles its P&L in the quote currency now (a forward closed out
    before delivery is settled in cash).
    """
    _charge_fees(portfolio, fee, rebate)
    signed = qty if side == "buy" else -qty
    local = _book_lots(portfolio, spec, price, signed)
    if local:
        portfolio._credit(spec.currency, local)


def apply_ndf_fill(portfolio: Any, spec: "InstrumentSpec", side: str,
                   price: float, qty: int, fee: float,
                   rebate: float = 0.0) -> None:
    """Book one side of an NDF fill (M16 §16.4): fees in USD, the position
    at the fill price; the part that CLOSES an existing position settles its
    USD P&L now, qty × 1000 × (price − entry) / price. No local-currency leg
    is ever booked."""
    _charge_fees(portfolio, fee, rebate)
    signed = qty if side == "buy" else -qty
    old = portfolio.positions.get(spec.symbol, 0)
    entry = portfolio.avg_cost.get(spec.symbol, price)
    closed = 0
    if old and (old > 0) != (signed > 0):
        closed = min(abs(old), abs(signed)) * (1 if old > 0 else -1)
    before = portfolio.realized_pnl
    portfolio._book_signed_fill(spec.symbol, price, signed, spec.multiplier)
    usd = (closed * spec.multiplier * (price - entry) / price) if (closed and price) else 0.0
    portfolio.realized_pnl = before + usd
    if usd:
        portfolio._credit(_VENUE_CCY, usd)


def deliver_forward(portfolio: Any, spec: "InstrumentSpec", qty: int,
                    mark: float) -> None:
    """Physical delivery of an open forward position at its contracted rate.

    The caller (SettlementEngine.expire) removes the position afterwards.
    realized_pnl records the forward's gain against the final mark
    (attribution only — the value already sits in the exchanged currencies).
    """
    if not qty:
        return
    avg = portfolio.avg_cost.get(spec.symbol, mark)
    base_ccy, quote_ccy = _legs(spec)
    units = qty * spec.multiplier
    portfolio._credit(base_ccy, units)
    portfolio._credit(quote_ccy, -units * avg)
    rate = 1.0 if quote_ccy == _VENUE_CCY else fx_ledger.rate_to_base(quote_ccy)
    portfolio.realized_pnl += (mark - avg) * units * rate


def pending_value(portfolio: Any) -> float:
    """Base-currency value of every unsettled leg at the current rates."""
    total = 0.0
    for leg in portfolio.pending_settlements:
        ccy = leg["ccy"]
        amt = float(leg["amount"])
        total += amt if ccy == _VENUE_CCY else amt * fx_ledger.rate_to_base(ccy)
    return total


def settle_due(portfolio: Any, tick: int | None, day: int | None,
               hold: Any = None) -> int:
    """Move every leg due at (tick, day) into cash_by_ccy. Returns the count.
    None for a clock means "do not settle on that clock". `hold(ccy)` True
    keeps a day-clock leg pending (M14: a holiday in that currency's region
    — it settles on the next business day, since due_day <= day still holds).
    """
    keep, moved = [], 0
    for leg in portfolio.pending_settlements:
        due_t = leg.get("due_tick")
        due_d = leg.get("due_day")
        if ((due_t is not None and tick is not None and tick >= int(due_t))
                or (due_d is not None and day is not None and day >= int(due_d)
                    and not (hold is not None and hold(str(leg["ccy"]))))):
            portfolio._credit(str(leg["ccy"]), float(leg["amount"]))
            moved += 1
        else:
            keep.append(leg)
    if moved:
        portfolio.pending_settlements[:] = keep
    return moved


async def on_day(server: Any, day: int) -> None:
    """Day hook (SettlementEngine.day_hooks): settle legs due on `day`."""
    await _settle(server, None, int(day))


async def on_tick(server: Any) -> None:
    """Settle tick-stamped (open-play) legs (SettlementEngine.on_tick)."""
    await _settle(server, int(server.tick), None)


async def _settle(server: Any, tick: int | None, day: int | None) -> None:
    settled: dict[str, int] = {}
    hold = None
    regions = getattr(server, "regions", None)
    if day is not None and regions is not None and regions.active:
        hold = lambda ccy: regions.holiday_for_ccy(ccy, day)   # noqa: E731  M14
    for p in server.portfolios.values():
        if not p.pending_settlements:
            continue
        n = settle_due(p, tick, day, hold)
        if n:
            settled[p.team_id] = n
            ws = server.clients.get(p.team_id)
            if ws:
                await server._send(ws, p.to_message(server.ref_prices,
                                                    server.specs))
    if settled:
        logger.info("FX SETTLED (T+%d)  %s", config.FX_SETTLE_DAYS,
                    "  ".join(f"{t}:{n} legs" for t, n in settled.items()))
