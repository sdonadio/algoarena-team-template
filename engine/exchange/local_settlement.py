"""
exchange/local_settlement.py — T+N cash settlement for EM equities (M16 §16.6).

docs/MULTI_ASSET_IMPLEMENTATION.md §16.6. An instrument with settlement
`"cash_tn"` (params["settle_days"] = n >= 1; only a world week registers
one) books a fill like this:

* the POSITION moves now (shares can be sold before settlement, as in every
  real market — a sale nets against the pending purchase);
* the CASH moves later: one leg {"symbol", "ccy": spec.currency, "amount":
  ∓notional, "due_day" | "due_tick"} appended to
  `portfolio.pending_settlements` — M11's leg machinery
  (exchange/fx_settlement.py), so the existing day hook settles it, a
  holiday in the currency's region holds it (RegionEngine.holiday_for_ccy),
  `net_worth` counts it at the current rate and nothing new is persisted;
* fees and rebates stay at fill time, in USD (§D item 1).

The stamp is fx_settlement.due_stamp's with `settle_days` instead of
FX_SETTLE_DAYS: due_day = day_index() + n on a live day clock, due_tick =
tick + n × TICKS_PER_DAY while it is frozen (open play). The brief's
`settles_at_tick` is this existing `due_tick` key.

Buying power counts settled + pending; conversion and withdrawal count
SETTLED cash only (exchange/convertibility.py:convertible_balance).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import exchange.config as config
import exchange.fx_settlement as fx_settlement

if TYPE_CHECKING:
    from plugins.instruments.spec import InstrumentSpec

SETTLEMENT = "cash_tn"
# PortfolioUpdate.pending_by_ccy is filled only in a world week (§16.10):
# exchange/world.py:WorldEngine switches this on and off.
PUBLISH = False


def is_lagged(spec: "InstrumentSpec | None") -> bool:
    return spec is not None and spec.settlement == SETTLEMENT


def settle_days(spec: "InstrumentSpec") -> int:
    return max(1, int(spec.params.get("settle_days", 2)))


def due_stamp(spec: "InstrumentSpec", server: Any = None) -> tuple[int | None, int | None]:
    """(due_tick, due_day) for a lagged fill booked now — exactly one set."""
    import exchange.day_clock as day_clock
    srv = server if server is not None else fx_settlement._clock()
    n = settle_days(spec)
    if srv is not None and not day_clock.frozen(srv):
        try:
            day = int(srv.day_index())
        except Exception:
            day = 0
        return None, day + n
    tick = int(getattr(srv, "tick", 0)) if srv is not None else 0
    return tick + n * max(1, int(config.TICKS_PER_DAY)), None


def apply_lagged_fill(portfolio: Any, spec: "InstrumentSpec", side: str,
                      price: float, qty: int, fee: float, rebate: float = 0.0,
                      server: Any = None) -> None:
    """Book one side of a cash_tn fill: fees and position now, cash later."""
    portfolio._credit(fx_settlement._VENUE_CCY, rebate - fee)
    portfolio.total_fees_paid += fee
    portfolio.total_rebates_earned += rebate
    signed = qty if side == "buy" else -qty
    portfolio._book_signed_fill(spec.symbol, price, signed, spec.multiplier)
    due_tick, due_day = due_stamp(spec, server)
    amount = -signed * float(price) * spec.multiplier      # buy owes, sell receives
    portfolio.pending_settlements.append({
        "symbol": spec.symbol, "ccy": spec.currency, "amount": float(amount),
        "due_tick": due_tick, "due_day": due_day})


def pending_by_ccy(portfolio: Any) -> dict[str, float]:
    """Net pending amount per currency (PortfolioUpdate.pending_by_ccy)."""
    out: dict[str, float] = {}
    for leg in getattr(portfolio, "pending_settlements", None) or ():
        ccy = str(leg["ccy"])
        out[ccy] = out.get(ccy, 0.0) + float(leg["amount"])
    return {c: round(v, 4) for c, v in out.items() if abs(v) > 1e-9}


def pending_outflow(portfolio: Any, ccy: str) -> float:
    """Σ of pending legs in `ccy` with amount < 0 (owed; <= 0)."""
    return sum(float(leg["amount"]) for leg in
               (getattr(portfolio, "pending_settlements", None) or ())
               if str(leg["ccy"]) == ccy and float(leg["amount"]) < 0)


def pending_inflow(portfolio: Any, ccy: str) -> float:
    """Σ of pending legs in `ccy` with amount > 0 (not yet received; >= 0)."""
    return sum(float(leg["amount"]) for leg in
               (getattr(portfolio, "pending_settlements", None) or ())
               if str(leg["ccy"]) == ccy and float(leg["amount"]) > 0)


def next_inflow_day(portfolio: Any, ccy: str) -> tuple[str, int] | None:
    """("day"|"tick", n) of the earliest pending inflow in `ccy` (messages)."""
    best: tuple[str, int] | None = None
    for leg in getattr(portfolio, "pending_settlements", None) or ():
        if str(leg["ccy"]) != ccy or float(leg["amount"]) <= 0:
            continue
        if leg.get("due_day") is not None:
            cand = ("day", int(leg["due_day"]))
        elif leg.get("due_tick") is not None:
            cand = ("tick", int(leg["due_tick"]))
        else:
            continue
        if best is None or cand[1] < best[1]:
            best = cand
    return best


__all__ = ["apply_lagged_fill", "is_lagged", "pending_by_ccy",
           "pending_outflow", "pending_inflow", "due_stamp"]
