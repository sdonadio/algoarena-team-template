"""
Pydantic v2 message schema library for AlgoArena.

All network messages between the exchange and clients must use these models.
Never send raw dicts — always call model.model_dump_json() and parse with
parse_message() on the receiving end.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, Field, ValidationError, model_serializer

__all__ = [
    # Client → Exchange
    "Handshake",
    "PlaceOrder",
    "CancelOrder",
    "TeacherCommand",
    "UpgradeRequest",
    "SeatRequest",
    "ManualOrder",
    "IPOSubscribe",
    "Incorporate",          # Part III (M17), teacher relay only
    "FirmInstruction",      # Part III (M17), protocol 3
    "PrimaryOrder",         # Part IV (M22), primary market
    "ExerciseRequest",      # Part IV (M25 conversion; M27 options)
    # Exchange → Client
    "OrderAck",
    "QueueUpdate",
    "LadderSnapshot",
    "TradeExecution",
    "BookSnapshot",
    "PortfolioUpdate",
    "Leaderboard",
    "SessionEvent",
    "ErrorMsg",
    "FirmState",            # Part III (M17), protocol 3 only
    "FirmEvent",            # Part III (M17), protocol 3 only
    "PrimaryResult",        # Part IV (M22), protocol 4 only
    "ExerciseNotice",       # Part IV (M25 / M27), protocol 4 only
    # Plugin types
    "Signal",
    "ShockResult",
    "SecurityDef",
    # Dispatcher
    "parse_message",
    "AnyClientMessage",
    "AnyExchangeMessage",
    # Protocol versions (multi-asset, docs/MULTI_ASSET_IMPLEMENTATION.md §8.7)
    "PART2_FIELDS",
    "downgrade",
    "dump_json",
    "has_part2_data",
    "record_json",
    "WIRE_FIELDS",
    # Part III (docs/MULTI_ASSET_IMPLEMENTATION.md §III.4)
    "PART3_TYPES",
    "PART3_MODELS",
    "PUBLIC_FIRM_EVENTS",
    "is_part3",
    # Part IV (docs/MULTI_ASSET_IMPLEMENTATION.md §IV.5)
    "PART4_FIELDS",
    "PROTOCOL4_ONLY_FIELDS",
    "PART4_TYPES",
    "PART4_MODELS",
    "is_part4",
]


# ---------------------------------------------------------------------------
# Wire-gateway correlation fields (M15, docs/MULTI_ASSET_IMPLEMENTATION.md §15.2)
# ---------------------------------------------------------------------------

# FIX needs to correlate every reply with the request that caused it (ClOrdID,
# tag 11) and every fill with the order it filled. Those ids ride on the
# models below as plain string fields that default to "". A field still at its
# default is LEFT OUT of every serialisation, so a bot or tape that never uses
# them sees byte-for-byte the pre-M15 JSON; protocol-1 recipients never see
# them even when set (PART2_FIELDS below).
WIRE_FIELDS: dict[str, frozenset[str]] = {
    "PlaceOrder": frozenset({"cl_ord_id"}),
    "CancelOrder": frozenset({"cl_ord_id"}),
    "OrderAck": frozenset({"cl_ord_id"}),
    "ErrorMsg": frozenset({"cl_ord_id", "order_id"}),
    "TradeExecution": frozenset({"order_id"}),
}


def _omit_empty_wire_fields(model: BaseModel, handler: Any) -> Any:
    """Serialise `model`, dropping its M15 correlation fields while empty.

    Each class that carries them declares a one-line wrap serializer that
    calls this (the class statements stay exactly as course slides quote
    them).
    """
    data = handler(model)
    if isinstance(data, dict):
        for name in WIRE_FIELDS.get(type(model).__name__, ()):
            if data.get(name, None) == "":
                del data[name]
    return data


# ---------------------------------------------------------------------------
# Client → Exchange messages
# ---------------------------------------------------------------------------

class Handshake(BaseModel):
    type: Literal["handshake"] = "handshake"
    team_id: str
    role: Literal["broker", "trader", "observer", "teacher"]
    level: int
    # Team token issued at registration. Verified by the exchange when it
    # runs with AUTH_REQUIRED=true (hosted deployments). Empty for local play.
    token: str = ""
    # Wire protocol the client understands. 1 = every bot written before the
    # multi-asset work: it receives exactly the pre-M8 messages. 2 = the
    # client also understands the multi-asset fields (PART2_FIELDS below).
    # 3 = it also understands the Part III firm messages (PART3_TYPES below;
    # implies 2). A connection below 3 never receives one. 4 = it also
    # understands the Part IV messages (PART4_TYPES below; implies 3).
    protocol: int = 1


class PlaceOrder(BaseModel):
    type: Literal["place_order"] = "place_order"
    team_id: str
    symbol: str
    side: Literal["buy", "sell"]
    order_type: Literal["limit", "market", "ioc", "post_only",
                        "stop", "stop_limit", "moc"]
    # Stop orders: held by the venue, armed at stop_price. A stop buy fires
    # when the market trades/marks AT OR ABOVE stop_price (a stop sell at or
    # below); "stop" then executes as a market order, "stop_limit" as a limit
    # at `price`. Optional so every existing client stays wire-compatible.
    stop_price: float | None = None
    price: float
    quantity: int
    # M15: the client's own order id (FIX ClOrdID, tag 11), echoed on the
    # OrderAck / ErrorMsg this order produces. Optional on every transport.
    cl_ord_id: str = ""

    @model_serializer(mode="wrap")
    def _wire_ser(self, handler: Any) -> Any:
        return _omit_empty_wire_fields(self, handler)


class CancelOrder(BaseModel):
    type: Literal["cancel_order"] = "cancel_order"
    team_id: str
    order_id: str
    symbol: str
    cl_ord_id: str = ""      # M15: echoed on the ErrorMsg a refused cancel gets

    @model_serializer(mode="wrap")
    def _wire_ser(self, handler: Any) -> Any:
        return _omit_empty_wire_fields(self, handler)


class TeacherCommand(BaseModel):
    """Sent by teacher-role clients to control the session remotely.

    Recognised commands: open_session, close_session, end_session,
    new_season, set_week, inject_shock, set_fee_rate, fee_schedule,
    lift_circuit_breakers, ipo_announce, ipo_cancel.
    Firm weeks (M17 §17.7): incorporate (params as Incorporate), dissolve
    {firm_id}, firm_capital {firm_id, amount, ccy?}, set_prime_broker
    {firm_id, pb}, firm_stats.
    ETF weeks (M22 §22.9): grant_ap / revoke_ap {bot_id} (firm weeks only),
    etf_flow {symbol, side, notional, duration_ticks}.
    Extended-firm weeks (M27 §27.9): offer_sub_line {pc_firm, bank | "house"},
    merge {acquirer, target, consideration: "units", effective:
    "next_period_close"}.
    Extra arguments go in params (e.g. {"shock_id": "flash_crash"}).
    """

    type: Literal["teacher_command"] = "teacher_command"
    command: str
    params: dict[str, Any] = Field(default_factory=dict)


class UpgradeRequest(BaseModel):
    """Buy a shop upgrade for a team (Phase 2 economy).

    Sent to the exchange by the student portal through the dashboard's
    teacher relay: the portal has already verified the student's team token,
    and the exchange re-validates everything else (purchase window, not
    already owned, sufficient cash) before debiting.

    The exchange is the only writer of the purchase, so a request that
    arrives twice cannot double-charge.
    """

    type: Literal["upgrade_request"] = "upgrade_request"
    team: str          # team NAME as it appears in the roster
    upgrade: str       # catalog key, e.g. "fee_tier"
    request_id: str = ""   # echoed back on the result, for the portal


class ManualOrder(BaseModel):
    """An order submitted from the team portal's ORDER TICKET.

    Travels the dashboard→exchange relay: the portal verifies the team
    token over HTTP, the exchange re-validates that the bot belongs to the
    team, then routes it through the normal order path AS that bot — the
    fill lands in the bot's portfolio and, if the bot is connected, its
    process sees the ack and execution like any other.
    """

    type: Literal["manual_order"] = "manual_order"
    team: str                                          # roster team NAME
    bot_id: str                                        # which seat trades
    symbol: str
    side: Literal["buy", "sell"]
    order_type: Literal["limit", "market", "ioc"] = "limit"
    price: float = 0.0
    quantity: int = 1
    request_id: str = ""   # echoed back on the result, for the portal


class IPOSubscribe(BaseModel):
    """An indication of interest in an open IPO book.

    Direct from a bot (team_id = the bot itself) or forwarded by the
    portal's teacher relay (team names the roster team; the exchange
    re-validates the bot belongs to it). One indication per bot —
    resubmitting REPLACES, like a real book.
    """

    type: Literal["ipo_subscribe"] = "ipo_subscribe"
    team_id: str                     # the subscribing BOT
    symbol: str
    quantity: int
    max_price: float = 0.0           # 0 → top of the range
    team: str = ""                   # roster team (relay path only)
    request_id: str = ""             # echoed on the result, for the portal
    # M20 §20.6: accept an anchor offer (IPO_ANCHOR_OFFER) — filled first and
    # in full at the offer price, then locked up. Left off the wire while
    # False, so every pre-M20 client's subscription serialises as before.
    anchor: bool = False

    @model_serializer(mode="wrap")
    def _wire_ser(self, handler: Any) -> Any:
        data = handler(self)
        if isinstance(data, dict) and data.get("anchor") is False:
            del data["anchor"]
        return data


class SeatRequest(BaseModel):
    """Hire a new bot mid-season: a trader seat, a broker desk, or a venue.

    Travels the same dashboard→exchange relay path as UpgradeRequest, for the
    same reason: the exchange is the only component that can see live cash, so
    it is the only one that may debit it, and being the single writer means a
    request that arrives twice cannot double-charge.

    `capital` is the allocation for a trader/broker seat — it is debited
    pro-rata from the team's existing bots and becomes the new bot's roster
    capital, which it receives when it first connects. An exchange seat ignores
    it and costs the fixed licence fee.
    """

    type: Literal["seat_request"] = "seat_request"
    team: str                                          # roster team NAME
    kind: Literal["trader", "broker", "exchange"]
    capital: int = 0
    bot_id: str = ""       # optional name suffix, e.g. "scalper"
    request_id: str = ""   # echoed back on the result, for the portal


class Incorporate(BaseModel):
    """Incorporate a firm over a roster team's seats (Part III, M17 §17.3).

    Accepted ONLY from a teacher connection (the dashboard relay): a firm
    exists because the teacher made it, never because a student asked.
    Ownership and seats are checked against the roster at the exchange.
    """

    type: Literal["incorporate"] = "incorporate"
    team: str                                       # roster team NAME
    firm_type: str                                  # a registered firm type
    firm_id: str = ""                               # default: slug(team) + "_" + type
    seats: list[str] = Field(default_factory=list)  # default: every bot of the team
    params: dict[str, Any] = Field(default_factory=dict)
    request_id: str = ""


class FirmInstruction(BaseModel):
    """A seat's (or a house bot's) instruction to its firm (M17 §17.4).

    `action` must be in the firm type's whitelist; the sender is the
    connection's authenticated bot id, and `firm_id` must be the firm that
    owns that bot. M17's one student action is "allocate".
    """

    type: Literal["firm_instruction"] = "firm_instruction"
    firm_id: str
    action: str
    params: dict[str, Any] = Field(default_factory=dict)
    request_id: str = ""


class PrimaryOrder(BaseModel):
    """A primary-market request (Part IV §IV.5, M22 §22.3): create or
    redeem ETF creation units in kind (an authorized participant only), or
    (M24) subscribe / redeem a money-market fund for cash.

    Struck by the exchange at the NEXT strike boundary's engine NAV — the
    sender never chooses the price. The reply is a PrimaryResult (protocol 4).
    """

    type: Literal["primary_order"] = "primary_order"
    product: str                                   # "ARENA10_ETF", "UST_ETF", "MMF" (M24)
    action: Literal["create", "redeem", "subscribe", "redeem_cash"]
    units: int = 0                                 # creation units (ETF)
    amount: float = 0.0                            # cash (MMF)
    request_id: str = ""


class ExerciseRequest(BaseModel):
    """A holder's request to exercise (Part IV §IV.5): voluntary conversion
    of a convertible bond (M25 §25.4, only in a week whose
    ``hybrids.voluntary_conversion`` is on) or, from M27, early exercise of
    an American option. Processed at the end of the tick at that tick's
    mark; the reply is an ExerciseNotice (protocol 4)."""

    type: Literal["exercise_request"] = "exercise_request"
    symbol: str                                    # an American option (M27) or a convertible (M25)
    quantity: int                                  # contracts / bonds, > 0, ≤ the long position
    request_id: str = ""


# ---------------------------------------------------------------------------
# Exchange → Client messages
# ---------------------------------------------------------------------------

class OrderAck(BaseModel):
    type: Literal["order_ack"] = "order_ack"
    order_id: str
    team_id: str
    symbol: str
    side: Literal["buy", "sell"]
    price: float
    quantity: int
    # Queue standing at the moment the order rests (0 for fully-filled/rejected).
    # queue_ahead = shares that will fill before this order at its price level;
    # level_qty = total shares resting at that price+side. Defaults keep older
    # clients and non-queue builds working unchanged.
    queue_ahead: int = 0
    level_qty: int = 0
    cl_ord_id: str = ""      # M15: the PlaceOrder's cl_ord_id

    @model_serializer(mode="wrap")
    def _wire_ser(self, handler: Any) -> Any:
        return _omit_empty_wire_fields(self, handler)


class QueueUpdate(BaseModel):
    """Owner-only push: a resting order's FIFO queue standing changed (a fill or
    cancel ahead of it advanced it; a reprice sent it to the back). Sent only to
    the order's owner so a team's resting size is never leaked to competitors."""
    type: Literal["queue_update"] = "queue_update"
    order_id: str
    team_id: str
    symbol: str
    side: Literal["buy", "sell"]
    price: float
    queue_ahead: int
    level_qty: int


class LadderBlock(BaseModel):
    """One resting order in a price level's FIFO queue (front of queue first)."""
    team_id: str
    qty: int


class LadderLevel(BaseModel):
    price: float
    qty: int                    # total shares resting at this level (may exceed
                                # the sum of `blocks` when the block list is capped)
    blocks: list[LadderBlock]   # front of queue first (earliest arrival)


class LadderSnapshot(BaseModel):
    """Per-order queue depth ladder for one symbol. OBSERVER/TEACHER ONLY — it
    exposes each team's resting size, which must never reach competitors. Drives
    the dashboard QUEUE tab. bids/asks are best price first, capped in depth and
    in blocks-per-level by the exchange."""
    type: Literal["ladder_snapshot"] = "ladder_snapshot"
    symbol: str
    bids: list[LadderLevel]
    asks: list[LadderLevel]


class TradeExecution(BaseModel):
    type: Literal["trade_execution"] = "trade_execution"
    trade_id: str
    symbol: str
    price: float
    quantity: int
    buyer_id: str
    seller_id: str
    aggressor: Literal["buy", "sell"]
    fee: float                      # fee paid by the taker (aggressor side)
    maker_rebate: float = 0.0       # rebate credited to the maker (resting side)
    # Explicit passive/aggressive attribution. The maker (resting order) earns
    # the rebate; the taker (aggressor) pays the fee. Defaults keep older
    # consumers working. A client compares these to its own team_id to know
    # whether its fill was passive (good — rebate) or aggressive (paid up).
    maker_id: str = ""
    taker_id: str = ""
    # M15: the recipient's own order that this fill hit. Set on the two OWNER
    # copies only (buyer's order id to the buyer, seller's to the seller);
    # the public broadcast copy never carries it.
    order_id: str = ""
    # M27 §27.4 (PART4_FIELDS): the combo trade this leg fill belongs to, on
    # the OWNER copies of a multi-leg order's leg fills only. Left out of the
    # JSON while empty (every non-combo fill is byte-identical) and never
    # sent below protocol 4.
    combo_id: str = ""

    @model_serializer(mode="wrap")
    def _wire_ser(self, handler: Any) -> Any:
        data = _omit_empty_wire_fields(self, handler)
        if isinstance(data, dict) and data.get("combo_id", None) == "":
            del data["combo_id"]
        return data


class BookSnapshot(BaseModel):
    type: Literal["book_snapshot"] = "book_snapshot"
    symbol: str
    bids: list[list[float]]   # [[price, qty], ...]
    asks: list[list[float]]   # [[price, qty], ...]
    mid_price: float
    spread: float
    # The venue's own mark: fair value (microprice blended with the shared
    # fundamental) plus undecayed trade impact. Unlike mid_price it exists
    # even when the book is one-sided, and it carries the fundamental, so it
    # is what a market maker should quote AROUND — quoting around the book mid
    # means quoting around your own quotes. Defaults to 0.0 for older venues.
    ref_price: float = 0.0
    # "equity" | "future" | … — lets a market maker discover NEW listings
    # (IPOs) without hardcoding a symbol list, while skipping futures.
    asset_type: str = "equity"
    # Signal inputs (M6) for alpha-in-a-budget bots. microprice = depth-weighted
    # touch (None→0.0 one-sided); obi = order-book imbalance in [-1, 1] (+bids
    # heavy). Cheap edges you can act on — but computing more costs latency,
    # which costs queue position. Defaults keep older consumers working.
    microprice: float = 0.0
    obi: float = 0.0
    # Class-specific analytics (protocol 2): M9+ carry; M10 yield, dv01;
    # M12 greeks. Empty for equities.
    instrument_mark: dict[str, float] = Field(default_factory=dict)
    # World market (protocol 2, M14): the region the symbol trades in
    # ("TOKYO" | "LONDON" | "US" | "FX") and its session phase ("closed" |
    # "preopen" | "open" | "preclose"). Empty outside a regions week.
    region: str = ""
    region_phase: str = ""


class PortfolioUpdate(BaseModel):
    type: Literal["portfolio_update"] = "portfolio_update"
    team_id: str
    cash: float
    positions: dict[str, int]
    realized_pnl: float
    unrealized_pnl: float
    total_fees_paid: float
    total_rebates_earned: float = 0.0
    total_carry_paid: float = 0.0     # margin interest + short borrow fees
    liquidated: bool = False
    net_worth: float
    # Earned-leverage / margin telemetry (default-zero; only meaningful when
    # the exchange runs with config.LEVERAGE_ENABLED).
    gross_exposure: float = 0.0
    leverage: float = 0.0
    margin_ratio: float = 0.0
    borrowed: float = 0.0
    max_leverage: float = 0.0
    # Multi-asset telemetry (protocol 2 only; stripped for protocol-1 clients).
    cash_by_ccy: dict[str, float] = Field(default_factory=dict)   # ccy → balance
    margin_used: float = 0.0          # initial margin tied up (exchange/margin.py)
    greeks: dict[str, dict[str, float]] = Field(default_factory=dict)  # underlying → {delta, gamma, vega, theta}  (M12)
    dv01: float = 0.0                 # (M10)
    fx_exposure: dict[str, float] = Field(default_factory=dict)  # ccy → base-currency value  (M11)
    # M16 §16.10: net pending settlement per currency (T+N EM equity cash,
    # T+2 FX legs), filled only in a world week. Left out of the JSON while
    # empty, so protocol-2 bots see exactly the M15 message otherwise.
    pending_by_ccy: dict[str, float] = Field(default_factory=dict)
    # M21 §IV.5 (PART4_FIELDS): the book's CS01 in $/bp, + = bought
    # protection. Left out of the JSON while 0.0 — every non-credit week's
    # message is byte-identical — and stripped for protocol 1.
    cs01: float = 0.0

    @model_serializer(mode="wrap")
    def _part3_ser(self, handler: Any) -> Any:
        data = handler(self)
        if isinstance(data, dict) and data.get("pending_by_ccy", None) == {}:
            del data["pending_by_ccy"]
        if isinstance(data, dict) and data.get("cs01", None) == 0.0:
            del data["cs01"]
        return data


class Leaderboard(BaseModel):
    type: Literal["leaderboard"] = "leaderboard"
    traders: list[dict[str, Any]]
    brokers: list[dict[str, Any]]
    exchange_fees: float
    tick: int
    # Optional enriched fields (default-empty for backward compat)
    participants: list[dict[str, Any]] = Field(default_factory=list)
    connected_clients: list[str] = Field(default_factory=list)
    # Season section: risk-adjusted standings + per-team equity curves.
    # Empty outside a season (see exchange/scoring.build_season_block).
    season: dict[str, Any] = Field(default_factory=dict)
    # Day-clock index (protocol 2, M10 §10.1): set only while a multi-asset
    # week is on; 0 otherwise.
    day: int = 0


class SessionEvent(BaseModel):
    """A market-wide or owner-only event. `event` is a plain string.

    ETF weeks (M22 §22.9): ETF_NAV (symbol, nav, day, shares_out,
    cash_per_share, expense, distribution) at each day boundary,
    PRIMARY_STRIKE (product, created, redeemed, shares_out, inav, tick),
    and the owner-only ETF_FLOW to house flow bots. ErrorMsg codes:
    ETF_LOCKED, PRIMARY_FORBIDDEN, ENCUMBERED (FIX 103=3).

    Funding weeks (M24 §24.10, only with funding_enabled): REPO_MARGIN_CALL
    (owner-only: ticket, symbol, kind bonds|cash, collateral,
    cash_collateral, owed), REPO_DEFAULT (to both sides: ticket, symbol,
    borrower, lender, seized, owed, collateral_value, shortfall, reason),
    REPO_FAIL (to both sides: ticket, symbol, fails_charge_rate),
    BREAK_THE_BUCK (shadow_nav, nav), MMF_GATE (fee, gated, regime,
    gate_until_day, wla), MMF_NAV (nav, shadow_nav, wla, regime, gated, fee,
    broken, shares_out, aum) every three strike windows, CPI_PRINT (cpi,
    index_ratio {symbol: IR}, surprise_bp, breakeven), LIQUIDITY_CRISIS in a
    funding week without banks; repo_squeeze / fails as CALENDAR_EVENT.
    ErrorMsg codes: REPO_LOCKED, FUND_LOCKED (FIX 103=0), REPO_NO_COLLATERAL,
    REPO_LIMIT (103=3), ENCUMBERED reused; MMF refusals (PrimaryResult.detail
    and ErrorMsg): MMF_AMOUNT, MMF_GATED, INSUFFICIENT_CASH,
    INSUFFICIENT_SHARES.

    Hybrid weeks (M25 §25.8): CB_CALL (symbol, call_price, notice_ticks,
    due_tick, forced, conversion_price), CB_CONVERSION (symbol, reason
    call/maturity, converted {team: shares}, redeemed {team: cash}, parity,
    call_price, accrued), CB_PUT (symbol, put_price, mark, redeemed),
    PFD_SUSPENSION (symbol, quarters, lost_pv — or day, skipped), and the
    owner-only POSITION_OVER_LIMIT (source "conversion"). ErrorMsg codes:
    CONVERTIBLE_LOCKED, PREFERRED_LOCKED; with an ExerciseNotice "rejected":
    CONVERSION_DISABLED, EXERCISE_UNSUPPORTED, INSUFFICIENT_POSITION.

    Structured weeks (M26 §26.8, flag structured_enabled): IPO_ANNOUNCE with
    kind "note" (term_sheet: template, terms, s0, issue_day, maturity_day,
    issue_price, estimated_value, issuer_margin, unit_value, issuer,
    issuer_spread_bp), KNOCK_IN / KNOCK_OUT (symbol, level, mark, day),
    NOTE_COUPON / AUTOCALL / NOTE_REDEMPTION (symbol, per_unit, paid, day,
    shortfall), NOTE_DEFAULT (symbol, recovery, issuer), RETAIL_DEMAND
    (mult, template, symbols). FirmEvent kinds NOTE_ANNOUNCED, NOTE_ISSUED,
    NOTE_PAYMENT, NOTE_BUYBACK, NOTE_BOOK_CLOSE; INSTRUCTION_RESULT codes
    NOTE_BOUNDS; ErrorMsg codes NOTE_LOCKED, NOTE_SELF_PURCHASE.

    Multi-asset events (M8 onward; `data` keys in parentheses): EXPIRY
    (symbol, settlement_price, positions_closed), EXERCISE, COUPON, DELIVERY,
    ROLL, FACTOR_UPDATE, RATE_DECISION, CURVE_UPDATE, VOL_UPDATE, FX_UPDATE,
    WATERFALL, REGION_STATUS (M14: session_tick, tick_in_day, ticks_per_day,
    regions {phase, next_open, next_close, holidays, volume_today, ...},
    symbols {symbol: region}, adr, changed).

    World weeks (M16 §16.8, flag world_enabled): WORLD_STATUS (preset,
    regions, convertibility {ccy: {open, next_window, queue_depth,
    capacity_left_usd, tax_bps}}, connect {quota, used, open}), CONVERTIBILITY
    (currency, open, next_window, queue_depth, capacity_left_usd), DEVALUATION
    (currency, pct, old_rate, new_rate), CAPITAL_CONTROL (currency, window,
    tax_bps, capacity_usd). REGION_STATUS.data.regions[r] gains `breaks` and
    `auctions` only for regions that have them. New ErrorMsg codes in world
    weeks: FX_NOT_CONVERTIBLE, UNSETTLED_CASH, CONNECT_CLOSED, CONNECT_QUOTA.
    """

    type: Literal["session_event"] = "session_event"
    event: str
    message: str
    data: dict[str, Any] = Field(default_factory=dict)


class ErrorMsg(BaseModel):
    type: Literal["error"] = "error"
    code: str
    message: str
    # M15: the request this rejects (PlaceOrder / CancelOrder cl_ord_id), and
    # for STP_CANCEL the resting order that self-trade prevention removed.
    cl_ord_id: str = ""
    order_id: str = ""

    @model_serializer(mode="wrap")
    def _wire_ser(self, handler: Any) -> Any:
        return _omit_empty_wire_fields(self, handler)


class CommandAck(BaseModel):
    """The exchange's reply to a TeacherCommand — success OR no-op.

    Sent only to the commanding teacher connection. `ok` is False when the
    command was valid but had nothing to do (e.g. open_session while the
    session is already open) — the dashboard surfaces `detail` as a toast
    so a no-op never looks like a dead button.
    """

    type: Literal["command_ack"] = "command_ack"
    command: str
    ok: bool = True
    detail: str = ""


class FirmState(BaseModel):
    """A firm's balance sheet, limits and NAV (Part III, M17 §17.7).

    Sent to the firm's own seats and to teacher/observer connections, every
    FIRM_PUBLISH_TICKS and on change — protocol 3 connections only.
    """

    type: Literal["firm_state"] = "firm_state"
    firm_id: str
    firm_type: str
    owners: list[str]
    seats: list[str]
    tick: int
    period: int = 0
    status: str = "active"
    assets: dict[str, float] = Field(default_factory=dict)
    liabilities: dict[str, float] = Field(default_factory=dict)
    equity: float = 0.0
    aum: float = 0.0
    units: float = 0.0
    nav_per_unit: float = 0.0
    capital_ratio: float = 0.0
    capital_requirement: float = 0.0
    limits: dict[str, dict[str, float]] = Field(default_factory=dict)   # name → {used, limit}
    fees: dict[str, float] = Field(default_factory=dict)                # FirmType.fee_schedule
    extra: dict[str, Any] = Field(default_factory=dict)                 # type-specific panel


class FirmEvent(BaseModel):
    """Something that happened to a firm (Part III, M17 §17.7).

    `event`: INCORPORATED, DISSOLVED, PERIOD_CLOSE, ALLOCATION, LIMIT_BREACH,
    CAPITAL_WARNING, CAPITAL_BREACH, INSTRUCTION_RESULT, ERROR (M17); later
    milestones add their own kinds. M27 (§27.9): CLAIM, SOLVENCY_WARNING,
    SOLVENCY_BREACH, CONTRIBUTION, BENEFIT_PAYMENT, FUNDING_WARNING, LONGEVITY,
    POD_CUT, POD_STOP, POD_PAYOUT, FUND_SUBSCRIPTION, FUND_REDEMPTION,
    FUND_PROCEEDS, FUND_REJECTED, LINE_OFFER, LINE_DRAW, LINE_REPAY,
    LINE_STEP_IN, DI_PREMIUM, MERGER_PENDING, MERGED, SETUP. The kinds in PUBLIC_FIRM_EVENTS go to
    every protocol-3 connection, the rest to the firm's seats and the
    teacher only. Never sent below protocol 3.
    """

    type: Literal["firm_event"] = "firm_event"
    firm_id: str
    event: str
    message: str
    data: dict[str, Any] = Field(default_factory=dict)


class PrimaryResult(BaseModel):
    """The outcome of a PrimaryOrder, to its sender only (protocol 4).

    ok=False at request time (PRIMARY_FORBIDDEN, ENCUMBERED, a bad size) or
    ok=True once struck: `strike_tick` and `nav` are the boundary it struck
    at, `cash` the signed cash to the sender (cash component and fee), and
    `delivered` symbol → quantity (+ received, − delivered). A request that
    is accepted and queued gets no result until it strikes.
    """

    type: Literal["primary_result"] = "primary_result"
    request_id: str = ""
    ok: bool
    product: str
    action: str
    units: int = 0
    strike_tick: int = 0
    nav: float = 0.0
    cash: float = 0.0                              # signed, to the sender
    delivered: dict[str, int] = Field(default_factory=dict)
    detail: str = ""


class ExerciseNotice(BaseModel):
    """The outcome of an exercise or a forced conversion, to the owner only
    (protocol 4): ``converted`` (M25: shares delivered at the conversion
    price, accrued forfeited), ``exercised`` / ``assigned`` (M27) or
    ``rejected`` (with the reason in ``detail``)."""

    type: Literal["exercise_notice"] = "exercise_notice"
    symbol: str
    kind: Literal["exercised", "assigned", "converted", "rejected"]
    quantity: int = 0
    strike: float = 0.0                            # K for options; conversion price for convertibles
    deliveries: dict[str, int] = Field(default_factory=dict)   # symbol → ± qty
    cash: float = 0.0
    request_id: str = ""
    detail: str = ""


# ---------------------------------------------------------------------------
# Plugin-related types (not transmitted over the wire — used inside the engine)
# ---------------------------------------------------------------------------

class Signal(BaseModel):
    type: Literal["signal"] = "signal"
    symbol: str
    side: Literal["buy", "sell"]
    quantity: int
    price: float
    confidence: float = 1.0


class ShockResult(BaseModel):
    type: Literal["shock_result"] = "shock_result"
    prices: dict[str, float]
    message: str
    affected: list[str]


class SecurityDef(BaseModel):
    type: Literal["security_def"] = "security_def"
    id: str
    name: str
    asset_type: str
    base_price: float
    color: str
    # The instrument spec as a plain dict (plugins/instruments/spec.py
    # InstrumentSpec.to_dict()); None for an asset type registered without
    # one. Filled by ArenaRegistry.register_security / register_instrument.
    instrument: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Union types
# ---------------------------------------------------------------------------

AnyClientMessage = Annotated[
    Union[Handshake, PlaceOrder, CancelOrder, TeacherCommand, UpgradeRequest,
          SeatRequest, ManualOrder, IPOSubscribe, Incorporate, FirmInstruction,
          PrimaryOrder, ExerciseRequest],
    Field(discriminator="type"),
]

AnyExchangeMessage = Annotated[
    Union[
        OrderAck, QueueUpdate, LadderSnapshot, TradeExecution, BookSnapshot,
        PortfolioUpdate, Leaderboard, SessionEvent, ErrorMsg,
        FirmState, FirmEvent, PrimaryResult, ExerciseNotice,
    ],
    Field(discriminator="type"),
]

AnyPluginType = Annotated[
    Union[Signal, ShockResult, SecurityDef],
    Field(discriminator="type"),
]

# Map every known type discriminator to its model class.
_TYPE_MAP: dict[str, type[BaseModel]] = {
    "handshake": Handshake,
    "place_order": PlaceOrder,
    "cancel_order": CancelOrder,
    "teacher_command": TeacherCommand,
    "upgrade_request": UpgradeRequest,
    "seat_request": SeatRequest,
    "manual_order": ManualOrder,
    "ipo_subscribe": IPOSubscribe,
    "incorporate": Incorporate,
    "firm_instruction": FirmInstruction,
    "primary_order": PrimaryOrder,
    "exercise_request": ExerciseRequest,
    "order_ack": OrderAck,
    "queue_update": QueueUpdate,
    "ladder_snapshot": LadderSnapshot,
    "trade_execution": TradeExecution,
    "book_snapshot": BookSnapshot,
    "portfolio_update": PortfolioUpdate,
    "leaderboard": Leaderboard,
    "session_event": SessionEvent,
    "error": ErrorMsg,
    "command_ack": CommandAck,
    "signal": Signal,
    "shock_result": ShockResult,
    "security_def": SecurityDef,
    "firm_state": FirmState,
    "firm_event": FirmEvent,
    "primary_result": PrimaryResult,
    "exercise_notice": ExerciseNotice,
}


def parse_message(raw: dict[str, Any]) -> BaseModel:
    """Dispatch a raw dict to the correct Pydantic model.

    Raises KeyError if the 'type' field is missing or unrecognised.
    Raises ValidationError if the payload is structurally invalid.
    """
    msg_type = raw.get("type")
    if msg_type is None:
        raise KeyError("Message is missing required 'type' field")
    model_cls = _TYPE_MAP.get(msg_type)
    if model_cls is None:
        raise KeyError(f"Unknown message type: {msg_type!r}")
    return model_cls.model_validate(raw)


# ---------------------------------------------------------------------------
# Protocol versions
# ---------------------------------------------------------------------------

# The multi-asset fields, per class. A protocol-1 client (Handshake.protocol
# == 1, every bot written before M8) never sees them: the exchange serialises
# its messages without these keys, so it receives byte-for-byte the pre-M8
# JSON. They all have defaults, so a v1 client would parse them anyway — the
# stripping exists so v1 traffic and v1 session tapes stay byte-identical.
PART2_FIELDS: dict[type[BaseModel], frozenset[str]] = {
    Handshake: frozenset({"protocol"}),
    SecurityDef: frozenset({"instrument"}),
    BookSnapshot: frozenset({"instrument_mark", "region", "region_phase"}),
    PortfolioUpdate: frozenset({"cash_by_ccy", "margin_used", "greeks",
                                "dv01", "fx_exposure",
                                "pending_by_ccy",             # M16 §16.10
                                "cs01"}),                     # M21 (PART4_FIELDS)
    Leaderboard: frozenset({"day"}),
    # M15 wire-gateway correlation ids (§15.2): never sent to protocol 1.
    PlaceOrder: WIRE_FIELDS["PlaceOrder"],
    CancelOrder: WIRE_FIELDS["CancelOrder"],
    OrderAck: WIRE_FIELDS["OrderAck"],
    ErrorMsg: WIRE_FIELDS["ErrorMsg"],
    TradeExecution: WIRE_FIELDS["TradeExecution"] | {"combo_id"},   # M27 (PART4_FIELDS)
}


def downgrade(message: BaseModel) -> dict[str, Any]:
    """The message as a protocol-1 client sees it: Part II keys dropped."""
    return message.model_dump(exclude=PART2_FIELDS.get(type(message)))


def dump_json(message: BaseModel, protocol: int = 1) -> str:
    """Serialise `message` for a client speaking `protocol`."""
    if protocol < 2:
        exclude = PART2_FIELDS.get(type(message))
        if exclude:
            return message.model_dump_json(exclude=exclude)
    elif protocol < 4 and type(message) in PROTOCOL4_ONLY_FIELDS:
        # M27: a combo leg's combo_id reaches protocol-4 connections only.
        exclude = PROTOCOL4_ONLY_FIELDS[type(message)]
        if any(getattr(message, f, "") for f in exclude):
            return message.model_dump_json(exclude=exclude)
    return message.model_dump_json()


def has_part2_data(message: BaseModel) -> bool:
    """True when any of the message's Part II fields differs from its default."""
    exclude = PART2_FIELDS.get(type(message))
    if not exclude:
        return False
    fields = type(message).model_fields
    return any(getattr(message, f) != fields[f].get_default(call_default_factory=True)
               for f in exclude)


def record_json(message: BaseModel) -> str:
    """Serialise `message` for the session tape.

    Part II keys are written only when one of them is set, so with every
    multi-asset feature off a tape is byte-identical to a pre-M8 one, and once
    a feature is on the tape carries its data.
    """
    return dump_json(message, 2 if has_part2_data(message) else 1)


# ---------------------------------------------------------------------------
# Part III — protocol 3 (docs/MULTI_ASSET_IMPLEMENTATION.md §III.4)
# ---------------------------------------------------------------------------

# Exchange → client message types that only a protocol-3 connection may
# receive. The exchange drops them (no error) for anyone below 3, so every
# bot written before Part III sees exactly the messages it always did.
PART3_TYPES: frozenset[str] = frozenset({"firm_state", "firm_event"})
PART3_MODELS: frozenset[type[BaseModel]] = frozenset({FirmState, FirmEvent})

# FirmEvent kinds broadcast to every protocol-3 connection (the rest go to
# the firm's own seats and the teacher only).
PUBLIC_FIRM_EVENTS: frozenset[str] = frozenset({
    "INCORPORATED", "DISSOLVED", "DEFAULT", "RESOLUTION", "BANK_RUN", "EXIT"})


def is_part3(message: BaseModel) -> bool:
    """True for a message only protocol-3 clients may receive."""
    return type(message) in PART3_MODELS


# ---------------------------------------------------------------------------
# Part IV (docs/MULTI_ASSET_IMPLEMENTATION.md §IV.5)
# ---------------------------------------------------------------------------

# Defaulted fields Part IV adds to existing models. Each is also in
# PART2_FIELDS (stripped for protocol-1 recipients) and is left out of the
# JSON while at its default, so with every Part IV flag off the wire and the
# tape are byte-identical. M21: PortfolioUpdate.cs01. M27:
# TradeExecution.combo_id (owner copies of combo leg fills).
PART4_FIELDS: dict[type[BaseModel], frozenset[str]] = {
    PortfolioUpdate: frozenset({"cs01"}),
    TradeExecution: frozenset({"combo_id"}),                          # M27 §27.4
}

# Part IV fields that only a protocol-4 connection receives (protocol 2 and
# 3 get the message without them; protocol 1 already loses every Part II
# field). M27: TradeExecution.combo_id. (M21's cs01 predates this set and
# stays a protocol-2 field, §21.11.)
PROTOCOL4_ONLY_FIELDS: dict[type[BaseModel], frozenset[str]] = {
    TradeExecution: frozenset({"combo_id"}),
}

# Exchange → client message types only a protocol-4 connection receives
# (§IV.5): dropped, no error, for anyone below 4 — exactly as PART3_TYPES.
# M25 adds "exercise_notice" (conversions; M27 reuses it for options).
PART4_TYPES: frozenset[str] = frozenset({"primary_result",
                                         "exercise_notice"})          # M25
PART4_MODELS: frozenset[type[BaseModel]] = frozenset({PrimaryResult,
                                                      ExerciseNotice})  # M25


def is_part4(message: BaseModel) -> bool:
    """True for a message only protocol-4 clients may receive."""
    return type(message) in PART4_MODELS
