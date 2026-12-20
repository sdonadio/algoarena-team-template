"""
exchange/rates.py — the rates week's engine glue (multi-asset M10).

Everything the ExchangeServer does for rates goes through here, so the
server itself only gains one-line hook calls:

    on_scenario(server, scen)      a week was applied: curve, credit, listings
    before_prices(server)          each tick, before the registry prices:
                                   step the shared curve, set the pricing day
    on_tick(server)                each open tick: CURVE_UPDATE on cadence
    bump(server, ...)              a curve move + its CURVE_UPDATE

The state lives in the venue's MarketState (exchange/market_state.py),
shared by every venue on one registry; the pricers and the instrument specs
live in plugins/instruments/rates_integration.py.

With rates_enabled off and no curve ever installed, every function here is a
no-op — the equity path never reaches it (golden run, §8.12).
"""

from __future__ import annotations

import logging
import random
from typing import Any

import exchange.config as config
import exchange.market_state as market_state_mod
import plugins.instruments.rates_integration as ri
from plugins.curves.credit import CreditState
from shared.messages import SessionEvent

logger = logging.getLogger("exchange.server")

FLAG = "rates_enabled"


def enabled(server: Any) -> bool:
    """True while the week has rates_enabled."""
    return bool(server.scenario.flag(FLAG))


# ---------------------------------------------------------------------------
# Activation
# ---------------------------------------------------------------------------

def activate(server: Any, scen: Any) -> None:
    """Install the week's curves (and an empty credit state) on the shared
    MarketState, and hand it to every pricer as params["market"].

    Each currency's curve restarts from its anchor (start-of-week curve =
    anchor): scenario `curves` > synced yfinance yields > DEFAULT_ZEROS.
    """
    ms = server.market_state
    ms.day = server.day_index()
    currencies = ["USD"] + [c for c in (getattr(scen, "curves", None) or {})
                            if c != "USD"]
    for ccy in currencies:
        try:
            anchor = market_state_mod.anchor_for(scen, ccy)
        except ValueError as exc:
            logger.error("Scenario curve %s unusable (%s) — default curve", ccy, exc)
            anchor = market_state_mod.anchor_for(None, ccy)
        ms.set_anchor(ccy, anchor)
    if ms.credit is None:
        ms.credit = CreditState()
    server.registry.set_params({"market": ms})
    logger.info("RATES ON  %s", "  ".join(
        f"{c}: " + " ".join(f"{p} {z * 100:.2f}%" for p, z in ms.curves[c].zeros.items())
        for c in currencies))


def on_scenario(server: Any, scen: Any) -> list[str]:
    """set_scenario / boot hook: a rates week installs its market state.

    Returns the symbols it listed (announced by the caller).
    """
    if not scen.flag(FLAG):
        return []
    activate(server, scen)
    listed = list_instruments(server, scen)
    if scen.flag("credit_derivs_enabled"):       # M21: issuers + CDS on the curve
        import exchange.credit_derivs as credit_derivs
        listed += credit_derivs.on_scenario(server, scen)
    return listed


def list_instruments(server: Any, scen: Any) -> list[str]:
    """List the week's rates instruments on `server` (§10.3/§10.4).

    Day fields in the scenario are relative to today (the block's first
    day); each listing is priced off the live curve, registered once on the
    shared registry (a second venue reuses it) and recorded for the season
    file. Idempotent per symbol. Returns the newly listed symbols.
    """
    entries = ri.scenario_entries(scen)
    if not entries:
        return []
    ms = server.market_state
    reg = server.registry
    today = server.day_index()
    listed: list[str] = []
    for spec in ri.expand(entries, listing_day=today):
        sym = spec.symbol
        if sym in server.books:
            continue
        if ri.is_bond(spec) and ms.credit is not None:
            ms.credit.set_rating(sym, str(spec.params.get("rating", "GOVT")))
            ms.defaults.pop(sym, None)
        existing = reg.spec_for(sym)
        register = existing != spec
        if not register:
            spec = existing
        base = (ri.model_price(spec, ms, reg) if register
                else reg.prices.get(sym)) or 100.0
        server._list_instrument(spec, ri.make_price_fn(spec), base,
                                ri.color(sym), tick_order=ri.tick_order(spec),
                                register=register)
        server._record_listing(spec, base, ri.color(sym), "scenario")
        listed.append(sym)
    if listed:
        logger.info("RATES LISTED  %s (day %d)", ", ".join(listed), today)
    return listed


def restore(server: Any, raw: Any) -> bool:
    """Season-file hook: bring the market state back (bonds stay priced)."""
    ms = server.market_state
    if not ms.restore(raw):
        return False
    server.registry.set_params({"market": ms})
    return True


# ---------------------------------------------------------------------------
# The tick
# ---------------------------------------------------------------------------

def before_prices(server: Any) -> None:
    """Advance the shared curve one tick (idempotent across venues) and set
    the day the pricers price on. A no-op until a curve exists."""
    ms = server.market_state
    if not ms.active:
        return
    ms.day = server.day_index()
    if server.registry._params.get("market") is not ms:
        server.registry.set_params({"market": ms})
    ms.step(server.tick)
    if ms.credit_derivs is not None:             # M21: spread_widening ramps
        engine = getattr(server, "credit_derivs", None)
        if engine is not None:
            engine.before_prices()


async def publish_curves(server: Any, reason: str = "tick",
                         currency: str | None = None,
                         data: dict | None = None) -> None:
    """Broadcast CURVE_UPDATE for every curve (or one currency)."""
    for msg in server.market_state.publish(
            "CURVE_UPDATE", currency=currency, reason=reason, data=data,
            tick=server.tick - server.session_open_tick):
        await server._broadcast(msg)


async def on_tick(server: Any) -> None:
    """Every open tick of a rates week: CURVE_UPDATE every
    config.CURVE_PUBLISH_TICKS session ticks (and on the first)."""
    if not enabled(server) or not server.market_state.active:
        return
    every = max(1, int(config.CURVE_PUBLISH_TICKS))
    session_tick = server.tick - server.session_open_tick
    if session_tick % every == 0 or session_tick == 1:
        await publish_curves(server)
    if server.market_state.credit_derivs is not None:   # M21: auctions due
        engine = getattr(server, "credit_derivs", None)
        if engine is not None:
            await engine.on_tick()


# ---------------------------------------------------------------------------
# Risk: the team DV01 limit (§10.8)
# ---------------------------------------------------------------------------

def team_dv01_range(server: Any, team_key: str) -> tuple[float, float, float]:
    """(current, most-long, most-short) team DV01 in $/bp.

    Team scope like the share limit (every seat of the roster team), and
    worst case counting resting orders: most-long assumes every resting
    order that ADDS duration fills, most-short every one that removes it.
    """
    import exchange.instruments as instruments
    key_fn = lambda t: config.team_of(t) or t      # noqa: E731
    cur = up = down = 0.0
    for sym, book in server.books.items():
        spec = server.specs[sym]
        d = instruments.dv01_base(spec)
        if not d:
            continue
        pos = sum(p.positions.get(sym, 0) for tid, p in server.portfolios.items()
                  if key_fn(tid) == team_key)
        buys = book.open_quantity(team_key, "buy", key_fn)
        sells = book.open_quantity(team_key, "sell", key_fn)
        adds, cuts = (buys, sells) if d > 0 else (sells, buys)
        cur += d * pos
        up += d * pos + abs(d) * adds
        down += d * pos - abs(d) * cuts
    return cur, up, down


def dv01_limit_error(server: Any, team_id: str, msg: Any, spec: Any) -> str | None:
    """The DV01_LIMIT reject text for this order, or None if it is fine.

    Only while the week has rates_enabled or swaps_enabled and a
    position_limits["dv01"] — ONE check for bonds, ZN (M10) and listed swaps
    (M12), foreign DV01 converted to base $/bp through the FX ledger (M11). An
    order that REDUCES the team's worst-case |DV01| is always allowed, even
    above the limit (a team must be able to get back inside it).
    """
    # One limit over bonds, ZN (M10) and listed swaps (M12), in base $/bp.
    if not (enabled(server) or server.scenario.flag("swaps_enabled")
            or server.scenario.flag("securitized_enabled")):     # M13 MBS/ABS
        return None
    limit = server.scenario.position_limit_of("dv01")
    if not limit:
        return None
    import exchange.instruments as instruments
    d = instruments.dv01_base(spec)
    if not d:
        return None
    team_key = config.team_of(team_id) or team_id
    _, up, down = team_dv01_range(server, team_key)
    signed = d * msg.quantity * (1 if msg.side == "buy" else -1)
    before, after = (up, up + signed) if signed > 0 else (down, down + signed)
    if abs(after) <= limit or abs(after) <= abs(before):
        return None
    return (f"Order would take your team's DV01 to ${after:+,.2f}/bp counting "
            f"resting orders (limit ±${limit:,.0f}/bp)")


# ---------------------------------------------------------------------------
# Coupons, maturity, default (SettlementEngine.on_day, §10.3)
# ---------------------------------------------------------------------------

async def _send_portfolios(server: Any, team_ids: Any) -> None:
    for team_id in team_ids:
        ws = server.clients.get(team_id)
        if ws:
            await server._send(ws, server.portfolios[team_id].to_message(
                server.ref_prices, server.specs))


async def pay_coupon(server: Any, sym: str, spec: Any, day: int) -> dict[str, float]:
    """Pay one coupon on `sym`: every long receives face × coupon / f per
    bond, every short pays it. Broadcasts COUPON. Returns {team: amount}."""
    per_bond = ri.coupon_cash(spec)
    paid: dict[str, float] = {}
    for p in server.portfolios.values():
        qty = p.positions.get(sym, 0)
        if not qty or p.role == "observer":
            continue
        amount = qty * per_bond
        p._credit(spec.currency, amount)
        paid[p.team_id] = round(amount, 4)
    logger.info("COUPON  %s day %d  $%.2f/bond  %d holder(s)", sym, day,
                per_bond, len(paid))
    await _send_portfolios(server, paid)
    await server._broadcast(SessionEvent(
        event="COUPON",
        message=(f"{sym} paid its coupon: ${per_bond:,.2f} per bond — longs "
                 f"credited, shorts debited"),
        data={"symbol": sym, "per_bond": round(per_bond, 6), "day": day,
              "paid": paid, "tick": server.tick},
    ))
    return paid


async def mature(server: Any, sym: str, spec: Any) -> None:
    """Redeem `sym` at maturity: face (100) — or the recovery after a
    default — through SettlementEngine.expire (positions closed, book
    removed, EXPIRY broadcast)."""
    recovery = server.market_state.defaults.get(sym)
    px = 100.0 * recovery if recovery is not None else 100.0
    if spec.params.get("linker"):            # M24: face × max(1, IR)
        import plugins.instruments.linkers as linkers
        px = linkers.redemption_price(spec, server.market_state)
    server.ref_prices[sym] = px
    logger.info("MATURITY  %s redeemed at %.4f", sym, px)
    await server.settlement.expire(sym, spec)


async def on_day(server: Any, day: int) -> None:
    """Day hook: coupons on coupon days, redemption at maturity. A defaulted
    bond pays no coupon and redeems at its recovery."""
    ms = server.market_state
    regions = getattr(server, "regions", None)
    for sym in list(server.books):
        spec = server.specs[sym]
        if not ri.is_bond(spec):
            continue
        if regions is not None and regions.holiday_for(spec, day):
            continue        # M14: a regional holiday — paid next business day
        due = regions.due_days(spec, day) if regions is not None else [day]
        if sym not in ms.defaults and any(ri.is_coupon_day(spec, d) for d in due) \
                and not (spec.params.get("bill") and not spec.params.get("coupon")):
            await pay_coupon(server, sym, spec, day)
        if day >= int(spec.params["maturity_day"]):
            await mature(server, sym, spec)


async def default_issuer(server: Any, sym: str, recovery: float = 0.4,
                         key: Any = None) -> bool:
    """A bond defaults (§10.5): its mark jumps to recovery × 100, coupons
    stop, maturity pays the recovery. Returns False if `sym` is not a bond."""
    spec = server.specs[sym] if sym in server.books else server.registry.spec_for(sym)
    if not ri.is_bond(spec):
        return False
    ms = server.market_state
    recovery = min(1.0, max(0.0, float(recovery)))
    if key is None or ms.once(key):
        ms.defaults[sym] = recovery
    px = 100.0 * ms.defaults.get(sym, recovery)
    ms.marks[sym] = ri.bond_analytics(spec, ms) or ms.marks.get(sym, {})
    reg = server.registry
    reg.prices[sym] = px
    if sym in reg.securities:
        reg.securities[sym]["current_price"] = px
    engine = server.price_engines.get(sym)
    if engine is not None:
        engine.impact_buffer = 0.0
        engine.update_fair_value(px)
    server.ref_prices[sym] = px
    logger.warning("DEFAULT  %s — marked at recovery %.1f", sym, px)
    return True


# ---------------------------------------------------------------------------
# Calendar events (§10.5 credit, §10.7 curve)
# ---------------------------------------------------------------------------

def event_key(server: Any, event: Any) -> tuple:
    """Once-only key for a calendar event across the venues of one market:
    the kind, its session tick and symbol, and the block it fired in."""
    return (event.kind, int(event.tick), event.symbol or "",
            int(server.session_open_tick))


async def _announce(server: Any, event: Any, message: str, **data: Any) -> None:
    await server._broadcast(SessionEvent(
        event="CALENDAR_EVENT", message=message,
        data={"kind": event.kind, "symbol": event.symbol, "tick": server.tick,
              **data}))


async def _rerate(server: Any, event: Any) -> None:
    """downgrade / upgrade: the issuer's rating moves; the bond reprices at
    the new rating's spread on the next tick (only that issuer)."""
    ms = server.market_state
    sym, to = str(event.symbol), str(event.extra["to"])
    hybrids = getattr(server, "hybrids", None)
    if hybrids is not None and hybrids.handles_symbol(sym) and ms.credit is not None:
        await hybrids.rerate(event)          # M25: the hybrid's issuer is rerated
        return
    spec = server.registry.spec_for(sym)
    if not ri.is_bond(spec) or ms.credit is None:
        logger.warning("CALENDAR %s: %s is not a listed bond", event.kind, sym)
        return
    before = ri.rating_of(spec, ms)
    try:
        if ms.once(event_key(server, event)):
            ms.credit.set_rating(sym, to)
    except ValueError as exc:
        logger.warning("CALENDAR %s %s: %s", event.kind, sym, exc)
        return
    if spec.params.get("rating") != to:
        import dataclasses
        server.registry.replace_spec(dataclasses.replace(
            spec, params=dict(spec.params, rating=to)))
    server.specs.refresh(sym)
    rec = server.listed_instruments.get(sym)
    if rec is not None:
        rec["spec"] = server.specs[sym].to_dict()
    old_bp, new_bp = ms.credit.spread(before), ms.credit.spread(to)
    logger.info("CALENDAR %s %s %s → %s (%+.0f bp)", event.kind, sym, before,
                to, new_bp - old_bp)
    await server._send_security_defs([sym] if sym in server.books else [])
    await _announce(server, event,
                    f"{event.kind.title()}: {sym} {before} → {to} "
                    f"(spread {old_bp:.0f} → {new_bp:.0f} bp)",
                    rating_before=before, rating_after=to,
                    spread_bp_before=old_bp, spread_bp_after=new_bp)


async def _default(server: Any, event: Any) -> None:
    sym = str(event.symbol)
    recovery = float(event.extra.get("recovery", 0.4))
    hybrids = getattr(server, "hybrids", None)
    if hybrids is not None and hybrids.handles_symbol(sym):
        await hybrids.default_preferred(sym, event)    # M25: junior → 0
        return
    if not await default_issuer(server, sym, recovery,
                                key=event_key(server, event)):
        logger.warning("CALENDAR default: %s is not a listed bond", sym)
        return
    rec = server.market_state.defaults.get(sym, recovery)
    await _announce(server, event,
                    f"DEFAULT: {sym} — coupons stop, marked at recovery "
                    f"{rec * 100:.0f}", recovery=rec)
    if server.market_state.credit_derivs is not None:   # M21: issuer credit event
        engine = getattr(server, "credit_derivs", None)
        if engine is not None:
            await engine.on_bond_default(sym, rec, event)
    if getattr(server.market_state, "funding", None) is not None:   # M24: its CP too
        engine = getattr(server, "repo", None)
        if engine is not None:
            await engine.on_bond_default(sym, rec)


async def _credit_cycle(server: Any, event: Any) -> None:
    """Spreads of A and below widen by widen_bp; the ABS pool's default rate
    (M13) scales by default_multiplier."""
    ms = server.market_state
    widen = float(event.extra.get("widen_bp", 0.0))
    mult = float(event.extra.get("default_multiplier", 1.0))
    floor = str(event.extra.get("floor_rating", "A"))
    if ms.credit is None:
        ms.credit = CreditState()
    if ms.once(event_key(server, event)):
        try:
            ms.credit.widen(widen, floor)
        except ValueError as exc:
            logger.warning("CALENDAR credit_cycle: %s", exc)
            return
        ms.default_multiplier *= mult
    logger.info("CALENDAR credit_cycle %+.0f bp from %s down, defaults ×%.2f",
                widen, floor, mult)
    await _announce(server, event,
                    f"Credit cycle: spreads {widen:+.0f} bp from {floor} down",
                    widen_bp=widen, default_multiplier=mult,
                    spreads_bp=dict(ms.credit.spreads_bp))


async def fire_event(server: Any, event: Any) -> None:
    """Fire one M10 calendar event (exchange/calendar.py RATES_KINDS).

    Every mutation of the shared market state is once-only per event key,
    so N venues firing the same calendar apply it once; each venue still
    announces it to its own clients.
    """
    from exchange import calendar as cal
    try:
        if event.kind in (cal.DOWNGRADE, cal.UPGRADE):
            await _rerate(server, event)
        elif event.kind == cal.DEFAULT:
            await _default(server, event)
        elif event.kind == cal.CREDIT_CYCLE:
            await _credit_cycle(server, event)
        elif event.kind in cal.CURVE_KINDS:
            await _curve_event(server, event)
    except Exception:
        logger.exception("CALENDAR %s failed — skipped", event.kind)


def _draw_bp(server: Any, event: Any, key: tuple) -> float:
    """The signed bp of a fed_decision / cpi_print: size uniform in bp_range,
    direction from the scenario or a coin flip — drawn once per key, so
    every venue announces the same number."""
    ms = server.market_state
    if key in ms.resolved:
        return ms.resolved[key]
    lo, hi = event.magnitude_range
    size = random.uniform(float(lo), float(hi))
    if event.forced_direction:
        down = str(event.forced_direction).lower().startswith(("d", "-", "n"))
    else:
        down = random.choice((True, False))
    bp = -size if down else size
    ms.resolved[key] = bp
    return bp


async def _curve_event(server: Any, event: Any) -> None:
    """fed_decision (parallel), cpi_print (twist), treasury_auction (one
    tenor up for duration_ticks, then back) — curve ramps, not symbol ramps."""
    from exchange import calendar as cal
    ms = server.market_state
    ccy = str(event.extra.get("currency", "USD"))
    if ccy not in ms.anchors:
        logger.warning("CALENDAR %s: no %s curve", event.kind, ccy)
        return
    key = event_key(server, event)
    ramp = max(0, int(event.extra.get("ramp_ticks", config.CURVE_RAMP_TICKS)))
    if event.kind == cal.TREASURY_AUCTION:
        tenor = str(event.extra["tenor"])
        bp = float(event.extra["bp"])
        duration = max(1, int(event.extra.get("duration_ticks", 120)))
        up = max(1, min(ramp or 10, duration // 4))
        hold = max(0, duration - 2 * up)
        await bump(server, ccy, "tenor", bp, ramp_ticks=up, hold_ticks=hold,
                   tenor=tenor, label=f"treasury_auction@{event.tick}", key=key)
        await _announce(server, event,
                        f"Treasury auction: {tenor} tails — {tenor} yields "
                        f"{bp:+.1f} bp for ~{duration} ticks (supply pressure)",
                        currency=ccy, tenor=tenor, bp=bp, duration_ticks=duration,
                        ramp_ticks=up)
        return
    bp = _draw_bp(server, event, key)
    if event.kind == cal.CPI_PRINT and getattr(server.market_state, "funding", None) is not None:
        engine = getattr(server, "repo", None)       # M24 §24.7: the inflation leg
        if engine is not None:
            await engine.on_cpi_print(event, key)
    shape = "parallel" if event.kind == cal.FED_DECISION else "twist"
    await bump(server, ccy, shape, bp, ramp_ticks=ramp,
               label=f"{event.kind}@{event.tick}", key=key)
    direction = "hike" if bp > 0 else "cut" if bp < 0 else "hold"
    if event.kind == cal.FED_DECISION:
        await server._broadcast(SessionEvent(
            event="RATE_DECISION",
            message=(f"Fed decision: {direction} {abs(bp):.1f} bp — the "
                     f"{ccy} curve moves in parallel over {ramp} ticks"),
            data={"kind": event.kind, "currency": ccy, "bp": round(bp, 4),
                  "direction": direction, "bp_range": list(event.magnitude_range),
                  "ramp_ticks": ramp, "tick": server.tick}))
    else:
        await _announce(server, event,
                        f"CPI print: the {ccy} curve twists {bp:+.1f} bp "
                        f"(front end {'up' if bp > 0 else 'down'}, long end "
                        f"{'down' if bp > 0 else 'up'})",
                        currency=ccy, bp=round(bp, 4), shape="twist",
                        bp_range=list(event.magnitude_range), ramp_ticks=ramp)


async def bump(server: Any, currency: str, kind: str, bp: float, *,
               ramp_ticks: int = 0, hold_ticks: int | None = None,
               tenor: str | None = None, label: str = "",
               key: Any = None) -> bool:
    """Apply a curve move and announce it (CURVE_UPDATE reason "bump").

    `key` makes the move once-only across the venues sharing the market
    state (each venue's calendar fires the same event); every venue still
    announces it to its own clients. Returns True if this call applied it.
    """
    ms = server.market_state
    applied = key is None or ms.once(key)
    if applied:
        ms.bump(currency, kind, bp, ramp_ticks=ramp_ticks,
                hold_ticks=hold_ticks, tenor=tenor, label=label)
        logger.info("CURVE BUMP  %s %s %+.1f bp%s over %d ticks%s", currency,
                    kind, bp, f" ({tenor})" if tenor else "", ramp_ticks,
                    f", held {hold_ticks}" if hold_ticks is not None else "")
    await publish_curves(server, reason="bump", currency=currency, data={
        "bump": {"kind": kind, "bp": round(float(bp), 4), "tenor": tenor,
                 "ramp_ticks": int(ramp_ticks), "hold_ticks": hold_ticks,
                 "label": label}})
    return applied
