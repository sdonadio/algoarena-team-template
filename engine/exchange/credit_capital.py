"""
exchange/credit_capital.py — capital treatment of CDS for bank firms (M21 §21.9).

Pure functions the M19 bank engine calls (exchange/firm_types/bank_engine.py
``bank_numbers`` → ``rwa_lines``; ``holdings_of`` adds the cds_lite IM line).
The risk weights are the bank type's own (exchange/firm_types/bank.py
``EXPOSURES``), so a bond and the protection written on its issuer are
weighted by ONE table:

    Exposure                                              Risk weight
    net sold protection on issuer i (single name, or      the issuer's BOND weight × net
      the index decomposed)                                 sold notional (A 50%, BBB 100%, BB 150%)
    bought protection hedging a bond the bank holds       the hedged bond's weight is
      (same issuer, ≤ the bond notional)                    replaced by 20% (B.HEDGED_BOND_RW)
    other bought protection                               market risk only: cds_lite × 12.5

PB (§19.4) is the bank type's haircut table: class "cds" (0.20, rank 6) on a
positive value; a negative value and the cds_lite requirement enter the
client's E_c in full (bank.holding_contribution). Nothing here runs outside
a week with both banks_enabled and credit_derivs_enabled.
"""

from __future__ import annotations

from typing import Any, Mapping

import exchange.instruments as instruments
import exchange.margin as margin
import plugins.instruments.credit_integration as ci
from exchange.firm_types import bank as B


def bond_risk_weight(rating: str) -> float:
    """The bank type's weight for a bond of `rating` (its EXPOSURES table)."""
    spec = type("S", (), {"asset_class": "bond", "params": {"rating": rating},
                          "currency": "USD", "region": "US", "symbol": ""})()
    return float(B.EXPOSURES[B.classify(spec)][1])


def cds_rwa(positions: Mapping[str, int], specs: Mapping[str, Any] | None = None,
            ms: Any = None) -> dict[str, Any]:
    """§21.9 RWA of a book's CDS (and the bond hedges they create):
    {"credit": Σ net sold notional × bond weight, "hedge_relief": the hedged
    bonds' weight replaced by 20% (≤ 0), "market": cds_lite of the other
    bought protection × 12.5, "total", "by_issuer"}."""
    ms = ms if ms is not None else ci._market()
    out: dict[str, Any] = {"credit": 0.0, "hedge_relief": 0.0, "market": 0.0,
                           "total": 0.0, "by_issuer": {}}
    if ms is None or getattr(ms, "credit", None) is None:
        return out
    exposures, _ = margin.cds_exposures(positions, specs, ms)
    credit = ms.credit
    bonds_face: dict[str, float] = {}
    for sym, qty in positions.items():
        if qty <= 0:
            continue
        spec = instruments.lookup(specs, sym)
        if spec.asset_class == "bond":
            iss = credit.issuer_for_symbol(sym)
            if iss is not None:
                bonds_face[iss.id] = (bonds_face.get(iss.id, 0.0)
                                      + qty * float(spec.params.get("face", 1000.0)))
    other_bought = 0.0
    total_bought = 0.0
    for iid, e in exposures.items():
        rating = credit.issuer_rating(iid) or "BBB"
        w = bond_risk_weight(rating)
        sold = max(0.0, e["net_sold_notional"])
        bought = max(0.0, -e["net_sold_notional"])
        hedged = min(bought, bonds_face.get(iid, 0.0))
        row = {"rating": rating, "weight": w, "sold_notional": sold,
               "credit_rwa": sold * w, "hedged_notional": hedged,
               "hedge_relief": -hedged * max(0.0, w - B.HEDGED_BOND_RW)}
        out["credit"] += row["credit_rwa"]
        out["hedge_relief"] += row["hedge_relief"]
        out["by_issuer"][iid] = row
        total_bought += bought
        other_bought += bought - hedged
    if other_bought > 0:
        bought_pos = {s: q for s, q in positions.items() if q > 0
                      and instruments.lookup(specs, s).asset_class in instruments.CDS_CLASSES}
        req = margin.cds_requirement(bought_pos, specs) if bought_pos else 0.0
        out["market"] = req * (other_bought / total_bought) * B.IM_MULT
    out["total"] = out["credit"] + out["market"] + out["hedge_relief"]
    return out


def rwa_lines(positions: Mapping[str, int], specs: Mapping[str, Any] | None = None,
              ms: Any = None) -> dict[str, float]:
    """The CDS lines compute_rwa adds to a bank's RWA."""
    r = cds_rwa(positions, specs, ms)
    return {"cds_credit": r["credit"], "cds_market": r["market"],
            "cds_hedge_relief": r["hedge_relief"]}
