"""
exchange/persistence.py — season state on disk.

The season is the meta-game: portfolios, cumulative P&L, and the equity
history that season scoring is computed from all survive across sessions and
across exchange restarts. Everything lives in one JSON file (SEASON_PATH,
default data/season.json), written:

  * on `end_session` / `close_session`
  * every SEASON_SAVE_INTERVAL_SEC while a session is open
  * and read once at startup

Design notes
------------
* Plain dicts, one version field. A save from an older build must never
  crash a newer exchange, so every field is read defensively.
* Positions/avg_cost keys are symbols, which JSON keeps as strings — fine.
* `data/` is gitignored: a season file contains live student capital and is
  environment-specific, never source.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import tempfile
import time
from typing import Any

import exchange.config as config

logger = logging.getLogger(__name__)

# 2 (M8): portfolios carry "cash_by_ccy". A version-1 file still loads —
# every field is read defensively and a missing cash_by_ccy means "all USD".
# The base-currency "cash" total is still written, so an older build can
# read a version-2 file too.
SEASON_VERSION = 2

SEASON_PATH = os.environ.get(
    "SEASON_PATH",
    str(pathlib.Path(__file__).parent.parent / "data" / "season.json"),
)

# How often to checkpoint while a session is open (seconds).
SEASON_SAVE_INTERVAL_SEC = float(os.environ.get("SEASON_SAVE_INTERVAL_SEC", "60"))

# Cap on stored equity snapshots per team (oldest dropped first).
EQUITY_HISTORY_MAX = int(os.environ.get("EQUITY_HISTORY_MAX", "2000"))


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------

def _multi_ccy(p: Any) -> bool:
    """True when the portfolio holds any currency besides the base (USD)."""
    from exchange import fx_ledger
    base = fx_ledger.BASE
    return set(getattr(p, "cash_by_ccy", None) or {base: 0}) != {base}


def season_version(portfolios: Any) -> int:
    """1 for an all-USD season (byte-compatible with pre-M8 builds), else
    SEASON_VERSION (2: some portfolio carries cash_by_ccy)."""
    return SEASON_VERSION if any(_multi_ccy(p) for p in portfolios) else 1


def portfolio_to_dict(p: Any) -> dict[str, Any]:
    """Serialise one Portfolio, including every accounting field."""
    return {
        "team_id": p.team_id,
        "role": p.role,
        "level": p.level,
        "cash": p.cash,
        # Written only when the team holds a non-base currency: an all-USD
        # balance is fully described by "cash" (the loader seeds it from
        # there), so an equity-only season file stays version-1 identical.
        **({"cash_by_ccy": {k: float(v) for k, v in p.cash_by_ccy.items()}}
           if _multi_ccy(p) else {}),
        "positions": {k: int(v) for k, v in p.positions.items()},
        "avg_cost": {k: float(v) for k, v in p.avg_cost.items()},
        "realized_pnl": p.realized_pnl,
        "total_fees_paid": p.total_fees_paid,
        "total_rebates_earned": p.total_rebates_earned,
        "total_carry_paid": p.total_carry_paid,
        "starting_cash": p.starting_cash,
        "liquidated": bool(p.liquidated),
        # M11: unsettled FX legs — written only when there are any, so a
        # season file without FX is unchanged.
        **({"pending_settlements": [dict(leg) for leg in p.pending_settlements]}
           if getattr(p, "pending_settlements", None) else {}),
    }


def portfolio_from_dict(cls: type, raw: dict[str, Any]) -> Any:
    """Rebuild a Portfolio from a saved dict, tolerating missing fields."""
    p = cls(
        team_id=str(raw.get("team_id", "")),
        role=str(raw.get("role", "trader")),
        level=int(raw.get("level", 1)),
        cash=float(raw.get("cash", 0.0)),
    )
    # Version 2 carries the per-currency balances; a version-1 file has only
    # the USD total, which the constructor above already seeded.
    by_ccy = raw.get("cash_by_ccy")
    if isinstance(by_ccy, dict) and by_ccy:
        p.cash_by_ccy = {str(k): float(v) for k, v in by_ccy.items()}
        p.cash_by_ccy.setdefault("USD", 0.0)
    p.positions = {str(k): int(v) for k, v in (raw.get("positions") or {}).items()}
    p.avg_cost = {str(k): float(v) for k, v in (raw.get("avg_cost") or {}).items()}
    p.realized_pnl = float(raw.get("realized_pnl", 0.0))
    p.total_fees_paid = float(raw.get("total_fees_paid", 0.0))
    p.total_rebates_earned = float(raw.get("total_rebates_earned", 0.0))
    p.total_carry_paid = float(raw.get("total_carry_paid", 0.0))
    p.starting_cash = float(raw.get("starting_cash", p.cash) or p.cash)
    # M11: unsettled FX legs (tolerant: a malformed leg is dropped).
    legs = []
    for leg in raw.get("pending_settlements") or []:
        try:
            legs.append({"symbol": str(leg.get("symbol", "")),
                         "ccy": str(leg["ccy"]), "amount": float(leg["amount"]),
                         "due_tick": (int(leg["due_tick"])
                                      if leg.get("due_tick") is not None else None),
                         "due_day": (int(leg["due_day"])
                                     if leg.get("due_day") is not None else None)})
        except (KeyError, TypeError, ValueError, AttributeError):
            logger.warning("Season restore: dropping malformed FX leg %r", leg)
    if legs:
        p.pending_settlements = legs
    # A house bot restored from a season saved BEFORE the exemption existed
    # would come back still barred from trading, and the venue would start
    # with no two-sided quote at all. The exemption is retroactive.
    p.liquidated = (bool(raw.get("liquidated", False))
                    and not config.is_house_bot(p.team_id))
    return p


def build_state(server: Any) -> dict[str, Any]:
    """Snapshot everything about the season that must outlive the process."""
    state = {
        "version": season_version(server.portfolios.values()),
        "saved_at": time.time(),
        "week": server.scenario.week,
        "tick": server.tick,
        "exchange_revenue": server.exchange_revenue,
        "sessions_played": server.sessions_played,
        "portfolios": {
            tid: portfolio_to_dict(p) for tid, p in server.portfolios.items()
        },
        "equity_history": {
            tid: [[int(t), float(v)] for t, v in hist]
            for tid, hist in server.equity_history.items()
        },
        # Primary-market state: which deals already happened (the durable
        # done-once guard) and what each listed security needs to be
        # re-registered on restart — without this, a restart strands every
        # IPO position in a symbol the venue no longer knows.
        "ipo": {
            "listed": {
                sym: dict(rec, last_price=float(
                    server.ref_prices.get(sym) or rec.get("offer_price", 0.0)))
                for sym, rec in server.listed_ipos.items()
            },
            "issued": {k: int(v) for k, v in server.ipo_issued.items()},
            "proceeds": float(server.ipo_proceeds),
            "allocations": {k: int(v)
                            for k, v in server.ipo_allocations.items()},
        },
    }
    # Runtime listings other than IPOs (M9: scenario commodities, teacher
    # list_instrument, roll-forwards) — spec + where trading stood, so a
    # restart re-lists them. Written only when there are any, so an
    # equity-only season file is unchanged.
    # The day clock (M10 §10.1). Written only once it has moved, so an
    # equity-only season file is unchanged.
    if getattr(server, "day_offset", 0) or getattr(server, "day_fired", -1) >= 0:
        import exchange.day_clock as day_clock
        state["day_clock"] = day_clock.to_dict(server)
    # Curves and credit (M10 §10.2), once a rates week has installed them.
    ms = getattr(server, "market_state", None)
    if ms is not None and ms.active:
        state["market_state"] = ms.to_dict()
    listed = getattr(server, "listed_instruments", None)
    if listed:
        state["instruments"] = {
            "listed": {
                sym: dict(rec, last_price=float(
                    server.ref_prices.get(sym) or rec.get("base_price", 0.0)))
                for sym, rec in listed.items()
            },
        }
    # M11: the FX rates (only when a non-base currency is known), so a
    # foreign balance converts on restart before any pair re-anchors it.
    fx = getattr(server, "fx", None)
    if fx is not None and len(fx.rates) > 1:
        state["fx"] = {"rates": fx.snapshot()}
    # M17 §17.8: firms, their NAV history and house accounts — only once a
    # firm exists, so a season without firm weeks writes no new key (no
    # SEASON_VERSION bump: optional and additive, like market_state / fx).
    firms = getattr(server, "firms", None)
    if firms is not None and firms.firms:
        state["firms"] = firms.to_dict()
    # M21: what THIS venue has paid in CDS settlements / premiums (written
    # only once it paid something), so a restart between a credit event and
    # its auction — or after it — pays every holder exactly once.
    credit = getattr(server, "credit_derivs", None)
    paid = credit.to_dict() if credit is not None else {}
    if paid:
        state["credit_derivs_venue"] = paid
    # M22: the house ETF funds and the issuer — only once a fund exists.
    etfs = getattr(server, "etfs", None)
    funds = etfs.to_dict() if etfs is not None else {}
    if funds:
        state["etfs"] = funds
    # M23: variance-swap observations and exact ledgers (only once a vol
    # week has state), so a restart mid-swap pays exactly what is owed.
    vol = getattr(server, "vol_products", None)
    vstate = vol.to_dict() if vol is not None else {}
    if vstate:
        state["vol_products_venue"] = vstate
    # M24: open repo tickets and venue accounts; the house MMF — each only
    # once it exists, so a season with no funding week writes no new key.
    repo = getattr(server, "repo", None)
    tickets = repo.to_dict() if repo is not None else {}
    if tickets:
        state["funding"] = tickets
    mmf = getattr(server, "mmf", None)
    fund = mmf.to_dict() if mmf is not None else {}
    if fund:
        state["mmf"] = fund
    # M25: the coupons, dividends and conversions THIS venue executed (only
    # once something was paid), so a restart never pays one twice.
    hyb = getattr(server, "hybrids", None)
    hstate = hyb.to_dict() if hyb is not None else {}
    if hstate:
        state["hybrids_venue"] = hstate
    # Shop purchases (tick, team, upgrade, cost, per-bot split): what the
    # standings take back out of the equity path under
    # SEASON_EXCLUDE_PURCHASES. Written only when there is one, so a season
    # without a purchase saves exactly as before.
    ledger = getattr(server, "purchase_ledger", None)
    if ledger:
        state["purchases"] = [dict(r) for r in ledger]
    # Owner-node books (config.VENUE_REVENUE_TO_OWNER). Written only when one
    # exists, so a season file from a venue with the flag off is unchanged.
    owners = getattr(server, "venue_owner_portfolios", None)
    if owners:
        state["venue_owner_portfolios"] = {
            tid: portfolio_to_dict(p) for tid, p in owners.items()
        }
    return state


# ---------------------------------------------------------------------------
# Disk I/O
# ---------------------------------------------------------------------------

def save(state: dict[str, Any], path: str | None = None) -> bool:
    """Write the season file atomically. Returns True on success.

    Atomic because the checkpoint runs while students are trading: a torn
    write would lose a whole season.
    """
    target = path or SEASON_PATH
    try:
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=os.path.dirname(os.path.abspath(target)), suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2)
            f.write("\n")
        os.replace(tmp, target)
        return True
    except OSError as exc:
        logger.warning("Season save failed (%s)", exc)
        return False


def load(path: str | None = None) -> dict[str, Any] | None:
    """Read the season file, or None when absent/corrupt."""
    target = path or SEASON_PATH
    try:
        with open(target) as f:
            state = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("Season file unreadable (%s) — starting fresh", exc)
        return None
    if not isinstance(state, dict):
        return None
    return state


def wipe(path: str | None = None) -> bool:
    """Delete the season file (new_season). True if a file was removed."""
    target = path or SEASON_PATH
    try:
        os.remove(target)
        return True
    except OSError:
        return False
