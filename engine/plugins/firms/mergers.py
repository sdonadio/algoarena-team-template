"""
plugins/firms/mergers.py — teacher-run cross-firm mergers (M27 §27.8).

    merge {acquirer, target, consideration: "units", effective: "next_period_close"}

Teacher-only; refused unless both firms are of the same type and neither is
in breach or resolution. At the target's next period close (before either
firm's close runs) the target's seats move to the acquirer (`seat_firm`
rebuilt), its treasury and LP ledger consolidate, and target units convert
at NAV_u(target) / NAV_u(acquirer); the acquirer's owners list gains the
target's teams. A units-for-units merger at NAV creates no goodwill: the
acquirer's NAV per unit is unchanged by construction. Cash consideration is
out of scope.

Scoring: each team's firm history before the merger stands (the target firm
is kept, status `dissolved`, `merged_into` set); afterwards both teams share
the merged firm's history. Supported types: prop, hedge_fund,
multi_strategy, fund_of_funds, insurer, pension (banks and PC funds carry
deposits, loans and commitments a v1 merger does not consolidate).
"""

from __future__ import annotations

from typing import Any

from exchange.firms import Firm, FirmAction

MERGEABLE = frozenset({"prop", "hedge_fund", "multi_strategy", "fund_of_funds",
                       "insurer", "pension"})
BLOCKING = frozenset({"breach", "resolution", "dissolved", "defaulted"})


def conversion_ratio(nav_u_target: float, nav_u_acquirer: float) -> float:
    """Acquirer units per target unit: NAV_u(target) / NAV_u(acquirer)."""
    if nav_u_acquirer <= 0:
        raise ValueError("the acquirer's NAV per unit must be > 0")
    return float(nav_u_target) / float(nav_u_acquirer)


def _in_breach(f: Firm) -> bool:
    for key in ("ins", "pen"):
        st = f.state.get(key) or {}
        if st.get("solvency_state") == "breach" or st.get("funding_state") == "resolution":
            return True
    return f.status in BLOCKING or bool(f.state.get("in_breach")) \
        or bool(f.state.get("capital_breach"))


def schedule(ext: Any, params: dict) -> tuple[bool, str]:
    """The `merge` teacher verb: validate and schedule at the next close."""
    fe = ext.fe
    a_id, t_id = str(params.get("acquirer", "")), str(params.get("target", ""))
    if str(params.get("consideration") or "units") != "units":
        return False, "only consideration 'units' is supported (cash is out of scope)"
    if str(params.get("effective") or "next_period_close") != "next_period_close":
        return False, "effective must be 'next_period_close'"
    acq, tgt = fe.firms.get(a_id), fe.firms.get(t_id)
    if acq is None or tgt is None:
        return False, f"unknown firm {a_id if acq is None else t_id!r}"
    if acq.id == tgt.id:
        return False, "a firm cannot merge with itself"
    if acq.type != tgt.type:
        return False, f"{a_id} is a {acq.type}, {t_id} a {tgt.type}: same type only"
    if acq.type not in MERGEABLE:
        return False, f"{acq.type} firms cannot merge in v1"
    for f in (acq, tgt):
        if _in_breach(f):
            return False, f"{f.id} is in breach or resolution ({f.status})"
    if tgt.state.get("merge_into") or acq.state.get("merge_into"):
        return False, "one of the firms already has a merger pending"
    tgt.state["merge_into"] = acq.id
    fe._emit(tgt, "MERGER_PENDING", f"{t_id} will merge into {a_id} at its next "
             "period close (units for units at NAV)", {"acquirer": a_id, "target": t_id})
    fe._emit(acq, "MERGER_PENDING", f"{a_id} will absorb {t_id} at its next period "
             "close", {"acquirer": a_id, "target": t_id})
    return True, f"{t_id} → {a_id} scheduled for the next period close"


def effect_due(ext: Any, day: int) -> None:
    """Run the mergers whose target closes a period today."""
    fe = ext.fe
    for tgt in [f for f in fe.firms.values() if f.live and f.state.get("merge_into")]:
        start = int(tgt.state.get("incorporated_day", 0))
        if not (day > start and (day - start) % max(1, fe.period_days) == 0):
            continue
        acq = fe.firms.get(str(tgt.state["merge_into"]))
        if acq is None or not acq.live or _in_breach(acq) or _in_breach(tgt):
            tgt.state.pop("merge_into", None)
            fe._emit(tgt, "MERGER_CANCELLED", f"{tgt.id}'s merger was cancelled "
                     "(a party is gone or in breach)", {})
            continue
        merge_now(ext, acq, tgt)


def merge_now(ext: Any, acq: Firm, tgt: Firm) -> dict[str, Any]:
    """Consolidate `tgt` into `acq` at NAV (see the module docstring)."""
    fe = ext.fe
    fe.revalue(acq)
    fe.revalue(tgt)
    u_a, u_t = fe.nav_per_unit(acq), fe.nav_per_unit(tgt)
    k = conversion_ratio(u_t, u_a)
    eq_t = tgt.balance_sheet.equity
    new_units = float(tgt.units) * k
    ctx_a = fe.context(acq)
    # Liabilities first (they move with the book), while both sheets are fresh.
    if acq.type == "insurer":
        ins_a, ins_t = dict(acq.state.get("ins") or {}), tgt.state.get("ins") or {}
        ins_a["reserves"] = list(ins_a.get("reserves") or []) + [
            list(r) for r in ins_t.get("reserves") or []]
        ins_a["payables"] = list(ins_a.get("payables") or []) + [
            dict(x) for x in ins_t.get("payables") or []]
        acq.state["ins"] = ins_a
    elif acq.type == "pension":
        ftype = fe._type(acq)
        l_a = ftype.liabilities(acq, ctx_a)
        l_t = ftype.liabilities(tgt, fe.context(tgt))
        pen = dict(acq.state.get("pen") or {})
        if l_a > 0:
            pen["mult"] = float(pen.get("mult", 1.0)) * (1.0 + l_t / l_a)
        acq.state["pen"] = pen
    # Cash: the target's treasury moves across.
    for ccy, amt in list(tgt.treasury_by_ccy.items()):
        if amt > 1e-9:
            fe.apply(tgt, FirmAction("transfer", amt, ccy, src=f"treasury:{tgt.id}",
                                     dst=f"treasury:{acq.id}", note=f"merger into {acq.id}"))
    # Units: the LP ledger (hedge-fund types) and the rest (the GP's).
    lp_a = {k2: dict(v) for k2, v in (acq.state.get("lp") or {}).items()}
    for lp, line in (tgt.state.get("lp") or {}).items():
        dst = lp_a.setdefault(lp, {"units": 0.0, "paid_in": 0.0, "redeemed": 0.0,
                                   "fees": 0.0})
        dst["units"] = float(dst.get("units", 0.0)) + float(line.get("units", 0.0)) * k
        for f in ("paid_in", "redeemed", "fees"):
            dst[f] = float(dst.get(f, 0.0)) + float(line.get(f, 0.0))
    if lp_a:
        acq.state["lp"] = lp_a
    for q in ("sub_queue", "red_queue", "payables"):
        if tgt.state.get(q):
            acq.state[q] = list(acq.state.get(q) or []) + [dict(x) for x in tgt.state[q]]
    fe.apply(acq, FirmAction("issue_units", 0.0, "USD", data={"units": new_units},
                             note=f"merger: {tgt.units:,.4f} {tgt.id} units × {k:.6f}"))
    # Seats and owners. The seats' capital is paid for by the units above:
    # mark them funded so revalue does not issue units for them again.
    funded = acq.state.setdefault("funded", {})
    for b, v in (tgt.state.get("funded") or {}).items():
        funded.setdefault(b, v)
    for b in tgt.seats:
        if b not in acq.seats:
            acq.seats.append(b)
    for t in tgt.owner_team_ids:
        if t not in acq.owner_team_ids:
            acq.owner_team_ids.append(t)
    moved = list(tgt.seats)
    tgt.state["merged_into"] = acq.id
    tgt.state.pop("merge_into", None)
    tgt.status = "dissolved"
    tgt.state["lp"] = {}
    tgt.units = 0.0
    fe._rebuild_seat_map()
    fe._agg.pop(tgt.id, None)
    fe.recompute(acq)
    fe.revalue(acq)
    for team in acq.owner_team_ids:
        fe._roster_mark(team, acq.id)
    data = {"acquirer": acq.id, "target": tgt.id, "ratio": round(k, 8),
            "units_issued": round(new_units, 6), "target_equity": round(eq_t, 2),
            "nav_per_unit": round(fe.nav_per_unit(acq), 6), "seats": moved}
    msg = (f"{tgt.id} merged into {acq.id}: {tgt.id} units convert at {k:.6f} "
           f"(NAV/unit {u_t:.4f} / {u_a:.4f}); seats {', '.join(moved)} move across")
    fe._emit(acq, "MERGED", msg, data)
    fe._emit(tgt, "MERGED", msg, data)
    fe._queue_state(acq)
    return data
