"""
exchange/firms.py — firms: an overlay that owns seats' capital (Part III, M17).

docs/MULTI_ASSET_IMPLEMENTATION.md §17. In a firm week (scenario flag
`firms_enabled`) a team's seats — its exchange, broker and trader bots — are
also owned by a FIRM with a treasury, a balance sheet over the seats, limits
that apply to the seats in AGGREGATE, a period clock and a score. Roles,
portfolios, quotas, liquidation and the per-role season ranks are unchanged:
a firm is an overlay, not a fourth role (§D.3.1).

    Firm          the container: owners (roster team names), seats (roster
                  bot ids), treasury_by_ccy, NAV units, type params / state
    BalanceSheet  the base-currency view rebuilt by FirmEngine.revalue()
    FirmAction    what a firm-type hook asks the engine to do — every money
                  movement is a double entry between two named accounts
    FirmTypeBase  the no-op firm type every type derives from; PropFirm is
                  M17's one type ("prop", instruction "allocate")
    FirmEngine    the server side: incorporation, instructions, aggregate
                  limits, period closes, publication, persistence, scoring
                  history

Account ids (FirmAction.src / dst):

    seat:<bot_id>          that bot's Portfolio cash in one currency
    treasury:<firm_id>     firm cash outside every seat
    mgmt:<firm_id>         the management company (fees, M18)
    house:<house_id>       a house account (house LP, depositor, money
                           market, prime broker, the teacher's capital)
    lp:<firm_id>:<lp_id>   an LP's capital account inside a fund (a ledger
                           line, not cash; M18)

Principle 1 (§17.0): with the flag off the engine holds no firm, every hook
the server calls returns at once, nothing is written to the season file and
none of the four Part III message classes is ever built. Ownership comes from
the roster and the teacher only (§III.7): nothing a student sends can create,
join or reshape a firm.
"""

from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Protocol

import exchange.config as config
import exchange.fx_ledger as fx_ledger
import exchange.instruments as instruments
import shared.roster as roster_shape
from shared.messages import (PUBLIC_FIRM_EVENTS, ErrorMsg, FirmEvent,
                             FirmInstruction, FirmState)

logger = logging.getLogger("exchange.firms")

FLAG = "firms_enabled"
FirmTypeName = str      # "prop" | "hedge_fund" | "bank" | "private_capital" | registered

FIRM_ID_RE = re.compile(r"^[a-z][a-z0-9_]{2,31}$")
ACTION_KINDS = frozenset({"transfer", "fee", "interest", "issue_units",
                          "redeem_units", "deleverage", "write_off", "event",
                          "set_state"})
# Kinds that move money between two accounts (src → dst, amount > 0).
CASH_KINDS = frozenset({"transfer", "fee", "interest", "write_off"})
# Kinds that change the NAV units outstanding (an optional cash leg).
UNIT_KINDS = frozenset({"issue_units", "redeem_units"})
ACCOUNT_PREFIXES = ("seat", "treasury", "mgmt", "house", "lp")
STATUSES = ("active", "breach", "resolution", "dissolved", "defaulted")
LIMIT_NAMES = ("gross", "dv01", "vega", "cs01")          # M21: cs01
# Default firm-score weights (§17.6).
SCORE_DEFAULTS = {"ra_weight": 0.7, "aum_weight": 0.3, "breach_penalty": 1.0}
# The capital ratio sent on the wire when the denominator is 0 (an all-cash
# firm): JSON has no infinity — same sentinel as PortfolioUpdate.margin_ratio.
RATIO_SENTINEL = 999.0
JOURNAL_IN_STATE = 20       # journal lines carried in FirmState.extra
# Scenario event kinds that belong to the firm engine, not the market
# calendar (§S): exchange/calendar.py ignores them, the simulator never turns
# them into price shocks, and FirmEngine fires them at their tick through the
# owning type's `on_scenario_event` hook. M18 / M19 / M20 kinds.
FIRM_EVENT_KINDS = frozenset({
    "redemption", "lp_panic",                                      # M18
    "bank_run", "counterparty_default", "liquidity_crisis",        # M19
    "private_deal", "private_exit", "appraisal_shock", "lp_default",   # M20
    "retail_demand",                                               # M26
    "claims_event", "longevity_shock"})                            # M27
DELEVERAGE_LOG_MAX = 200    # forced-deleveraging slices kept in firm.state


class FirmError(ValueError):
    """A refused firm operation; `code` is the ErrorMsg code to answer with."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# The model (§17.1)
# ---------------------------------------------------------------------------

@dataclass
class BalanceSheet:
    """Base-currency (USD) view, rebuilt by FirmEngine.revalue(); never written by hand."""

    assets: dict[str, float] = field(default_factory=dict)        # line → value
    liabilities: dict[str, float] = field(default_factory=dict)
    rwa: float = 0.0            # M19 fills it; 0 = not computed
    gross: float = 0.0          # Σ seat gross exposure (the leverage denominator)

    @property
    def total_assets(self) -> float:
        return sum(self.assets.values())

    @property
    def total_liabilities(self) -> float:
        return sum(self.liabilities.values())

    @property
    def equity(self) -> float:
        return self.total_assets - self.total_liabilities

    def capital_ratio(self, rwa: float | None = None) -> float:
        """equity / RWA when a risk-weighted denominator exists (banks, M19),
        else equity / gross assets (a leverage ratio). inf when the
        denominator is 0 (an all-cash firm with no exposure)."""
        denom = rwa if rwa is not None else self.rwa
        if not denom or denom <= 0:
            denom = self.gross
        if not denom or denom <= 0:
            return math.inf
        return self.equity / denom

    def to_dict(self) -> dict[str, Any]:
        return {"assets": {k: round(v, 4) for k, v in self.assets.items()},
                "liabilities": {k: round(v, 4) for k, v in self.liabilities.items()},
                "equity": round(self.equity, 4), "rwa": round(self.rwa, 4),
                "gross": round(self.gross, 4)}


@dataclass
class Firm:
    """One firm: who owns it, which seats, its treasury, units and state."""

    id: str                                # slug, unique, e.g. "rocket_capital"
    type: FirmTypeName
    owner_team_ids: list[str]              # roster team NAMES (usually one)
    seats: list[str]                       # roster bot ids owned (exchange/broker/trader)
    treasury_by_ccy: dict[str, float] = field(default_factory=lambda: {"USD": 0.0})
    units: float = 0.0                     # NAV units outstanding
    params: dict[str, Any] = field(default_factory=dict)   # type-specific terms
    state: dict[str, Any] = field(default_factory=dict)    # type-specific mutable state
    period: int = 0
    status: Literal["active", "breach", "resolution", "dissolved", "defaulted"] = "active"
    incorporated_tick: int = 0
    balance_sheet: BalanceSheet = field(default_factory=BalanceSheet)

    def __post_init__(self) -> None:
        self.treasury_by_ccy.setdefault("USD", 0.0)
        self.state.setdefault("journal", [])

    @property
    def live(self) -> bool:
        """Not dissolved / defaulted: still trading, publishing, scored."""
        return self.status not in ("dissolved", "defaulted")

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "type": self.type,
                "owner_team_ids": list(self.owner_team_ids),
                "seats": list(self.seats),
                "treasury_by_ccy": {c: round(float(v), 6)
                                    for c, v in self.treasury_by_ccy.items()},
                "units": float(self.units), "params": _jsonable(self.params),
                "state": _jsonable(self.state), "period": int(self.period),
                "status": self.status,
                "incorporated_tick": int(self.incorporated_tick)}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Firm":
        status = str(raw.get("status", "active"))
        if status not in STATUSES:
            raise ValueError(f"unknown firm status {status!r}")
        return cls(
            id=str(raw["id"]), type=str(raw["type"]),
            owner_team_ids=[str(t) for t in raw.get("owner_team_ids") or []],
            seats=[str(b) for b in raw.get("seats") or []],
            treasury_by_ccy={str(c): float(v) for c, v in
                             (raw.get("treasury_by_ccy") or {"USD": 0.0}).items()},
            units=float(raw.get("units", 0.0) or 0.0),
            params=dict(raw.get("params") or {}),
            state=dict(raw.get("state") or {}),
            period=int(raw.get("period", 0) or 0),
            status=status,  # type: ignore[arg-type]
            incorporated_tick=int(raw.get("incorporated_tick", 0) or 0))


@dataclass(frozen=True)
class FirmAction:
    """What a firm-type hook asks the engine to do. Every action is a double
    entry between two named accounts; the engine refuses one that is not."""

    kind: Literal["transfer", "fee", "interest", "issue_units", "redeem_units",
                  "deleverage", "write_off", "event", "set_state"]
    amount: float = 0.0
    ccy: str = "USD"
    src: str = ""          # "seat:<bot>", "treasury:<firm>", "house:<id>", "lp:<firm>:<lp>"
    dst: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    note: str = ""


def parse_account(acct: str) -> tuple[str, list[str]]:
    """Split an account id into (prefix, parts). ValueError when malformed."""
    if not isinstance(acct, str) or ":" not in acct:
        raise ValueError(f"malformed account id {acct!r}")
    prefix, _, rest = acct.partition(":")
    if prefix not in ACCOUNT_PREFIXES or not rest:
        raise ValueError(f"unknown account {acct!r}")
    parts = rest.split(":")
    if prefix == "lp":
        if len(parts) != 2 or not all(parts):
            raise ValueError(f"lp account must be lp:<firm>:<lp>, got {acct!r}")
    elif len(parts) != 1:
        raise ValueError(f"malformed account id {acct!r}")
    return prefix, parts


def validate_action(action: FirmAction) -> None:
    """Refuse an action that is not a well-formed double entry (ValueError)."""
    if action.kind not in ACTION_KINDS:
        raise ValueError(f"unknown action kind {action.kind!r}")
    if not isinstance(action.amount, (int, float)) or math.isnan(action.amount) \
            or math.isinf(action.amount):
        raise ValueError("amount must be a finite number")
    if action.amount < 0:
        raise ValueError("negative amount — swap src and dst instead")
    if action.kind in CASH_KINDS or (action.kind in UNIT_KINDS and action.amount):
        if action.amount <= 0 and action.kind in CASH_KINDS:
            raise ValueError(f"{action.kind} needs amount > 0")
        parse_account(action.src)
        parse_account(action.dst)
        if action.src == action.dst:
            raise ValueError("src and dst are the same account")
        if not isinstance(action.ccy, str) or not action.ccy:
            raise ValueError("ccy required")
    if action.kind in UNIT_KINDS:
        units = action.data.get("units")
        if not isinstance(units, (int, float)) or units < 0 or math.isnan(units):
            raise ValueError(f"{action.kind} needs data['units'] >= 0")


# ---------------------------------------------------------------------------
# The read-only context firm-type hooks see
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SeatView:
    """One seat as a firm-type hook sees it (base currency unless noted)."""

    bot_id: str
    role: str = ""
    cash_by_ccy: Mapping[str, float] = field(default_factory=dict)   # settled, per ccy
    positions: Mapping[str, int] = field(default_factory=dict)
    net_worth: float = 0.0
    gross: float = 0.0
    dv01: float = 0.0
    vega: float = 0.0
    pending: float = 0.0          # unsettled legs (M11/M16), base ccy
    maintenance: float = 0.0      # the maintenance requirement on net worth
    liquidated: bool = False
    connected: bool = False       # a Portfolio exists on this venue


@dataclass(frozen=True)
class FirmContext:
    """Read-only view for firm-type hooks: hooks never see the server."""

    tick: int
    day: int
    period: int
    marks: Mapping[str, float]
    fx_rates: Mapping[str, float]
    block: Mapping[str, Any]
    curve: Any = None
    _seats: Mapping[str, SeatView] = field(default_factory=dict)
    # The firm's scored (tick, equity, aum, nav_per_unit) history (M18: the
    # NAV path house LPs read). Read-only.
    history: Any = ()
    # Server-side extensions of the firm types (exchange/firm_types/): read
    # by the hooks, never written (M20 private capital, …).
    ext: Mapping[str, Any] = field(default_factory=dict)

    def seat_view(self, bot: str) -> SeatView:
        return self._seats.get(bot) or SeatView(bot_id=bot)

    def rate_to_base(self, ccy: str) -> float:
        return float(self.fx_rates.get(ccy, 1.0 if ccy == "USD" else 0.0) or 0.0)


class FirmType(Protocol):
    """The hooks a registered firm type implements (§17.1). All are pure:
    they return FirmActions and the engine applies them."""

    name: str
    instructions: frozenset[str]
    house_instructions: frozenset[str]

    def validate_params(self, params: dict) -> dict: ...
    def initial_state(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]: ...
    def on_capital_call(self, firm: Firm, amount: float, ctx: FirmContext) -> list[FirmAction]: ...
    def on_period_close(self, firm: Firm, period: int, ctx: FirmContext) -> list[FirmAction]: ...
    def fee_schedule(self, firm: Firm, ctx: FirmContext) -> dict[str, float]: ...
    def capital_requirement(self, firm: Firm, ctx: FirmContext) -> float: ...
    def on_instruction(self, firm: Firm, sender: str, action: str, params: dict,
                       ctx: FirmContext) -> list[FirmAction]: ...
    def revalue(self, firm: Firm, ctx: FirmContext) -> BalanceSheet: ...
    def on_tick(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]: ...
    def aum(self, firm: Firm, ctx: FirmContext) -> float: ...


def generic_sheet(firm: Firm, ctx: FirmContext) -> BalanceSheet:
    """The generic balance sheet every type starts from (§17.1).

    assets["seats"]     = Σ_seat max(0, net_worth(seat))   (venue marks — audit C4)
    assets["treasury"]  = Σ_ccy treasury × rate_to_base(ccy)
    liabilities["seat_deficits"] = Σ_seat max(0, −net_worth(seat))
    gross               = Σ_seat gross exposure
    Capital debited from existing seats for a hired seat that has not yet
    connected is carried as assets["seats_in_flight"].
    """
    seats_pos = deficits = gross = 0.0
    for bot in firm.seats:
        v = ctx.seat_view(bot)
        if not v.connected:
            continue
        seats_pos += max(0.0, v.net_worth)
        deficits += max(0.0, -v.net_worth)
        gross += v.gross
    treasury = sum(float(a) * ctx.rate_to_base(c)
                   for c, a in firm.treasury_by_ccy.items())
    assets = {"seats": seats_pos, "treasury": treasury}
    in_flight = sum(float(v) for b, v in (firm.state.get("in_flight") or {}).items()
                    if not ctx.seat_view(b).connected)
    if in_flight:
        assets["seats_in_flight"] = in_flight
    return BalanceSheet(assets=assets, liabilities={"seat_deficits": deficits},
                        gross=gross)


class FirmTypeBase:
    """Every hook a no-op; capital requirement 0; the generic balance sheet.

    Derive from it and override only what the type changes (M18–M20)."""

    name: str = "base"
    instructions: frozenset[str] = frozenset({"allocate"})
    house_instructions: frozenset[str] = frozenset()
    # The scenario flag a firm of this type needs on top of firms_enabled
    # ("" = none; M18 "hedge_funds_enabled", …). Incorporation refuses it
    # while the flag is off.
    flag: str = ""
    # FIRM_EVENT_KINDS this type reacts to (on_scenario_event).
    event_kinds: frozenset[str] = frozenset()
    # True when the seats trade on a prime-broker line (M18 §18.5): shared
    # buying power, PB interest instead of the seat margin rate.
    pb_financed: bool = False
    # Re-strike the founders' units at NAV0 on the first scored snapshot when
    # no outside unit has been issued yet (M18: the open's share grant is
    # seed capital, not performance).
    rebase_units_at_open: bool = False

    def validate_params(self, params: dict) -> dict:
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        return dict(params)

    def initial_state(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        return []

    def on_capital_call(self, firm: Firm, amount: float,
                        ctx: FirmContext) -> list[FirmAction]:
        return []

    def on_period_close(self, firm: Firm, period: int,
                        ctx: FirmContext) -> list[FirmAction]:
        return []

    def fee_schedule(self, firm: Firm, ctx: FirmContext) -> dict[str, float]:
        return {}

    def capital_requirement(self, firm: Firm, ctx: FirmContext) -> float:
        return 0.0

    def on_instruction(self, firm: Firm, sender: str, action: str, params: dict,
                       ctx: FirmContext) -> list[FirmAction]:
        return []

    def revalue(self, firm: Firm, ctx: FirmContext) -> BalanceSheet:
        return generic_sheet(firm, ctx)

    def on_tick(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        return []

    def aum(self, firm: Firm, ctx: FirmContext) -> float:
        """Type-defined AUM (§17.6). Prop: equity."""
        return firm.balance_sheet.equity

    def extra(self, firm: Firm, ctx: FirmContext) -> dict[str, Any]:
        """Type-specific FirmState.extra panel (M18–M20 fill it)."""
        return {}

    def reduce_only(self, firm: Firm) -> str | None:
        """A reason the firm may only REDUCE its gross (a margin call, M18),
        or None. Order-path hook: keep it cheap (no context)."""
        return None

    def credit_limit(self, firm: Firm) -> float:
        """The firm's credit line for its seats' shared buying power (only
        read when `pb_financed`). Order-path hook: no context."""
        return 0.0

    def on_scenario_event(self, firm: Firm, event: dict,
                          ctx: FirmContext) -> list[FirmAction]:
        """A scenario event of one of `event_kinds` fired for this firm."""
        return []

    def on_dissolve(self, firm: Firm, ctx: FirmContext) -> list[FirmAction]:
        """Dissolution, after the final close and before the treasury is
        swept to the seats: pay outside investors / depositors (M18+)."""
        return []


class PropFirm(FirmTypeBase):
    """M17's firm type: a proprietary trading firm. Its only instruction is
    `allocate` (move cash between the treasury and its own seats); no house
    instructions; no capital requirement beyond solvency."""

    name = "prop"
    instructions = frozenset({"allocate"})
    house_instructions = frozenset()


def register_builtin_types(registry: Any) -> None:
    """Register `prop` on a registry that does not have it yet."""
    types = getattr(registry, "firm_types", None)
    if types is not None and "prop" not in types:
        registry.register_firm_type("prop", PropFirm())


def default_firm_id(team: str, firm_type: str) -> str:
    """slug(team) + "_" + type, coerced into the firm-id pattern."""
    from exchange.seats import slugify
    fid = f"{slugify(team)}_{firm_type}".lower()
    fid = re.sub(r"[^a-z0-9_]+", "_", fid)
    if not fid or not fid[0].isalpha():
        fid = "f_" + fid
    return fid[:32]


def _jsonable(obj: Any) -> Any:
    """A deep copy that json.dump accepts (tuples → lists, inf → large)."""
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, float) and (math.isinf(obj) or math.isnan(obj)):
        return RATIO_SENTINEL if obj > 0 else 0.0
    return obj


def _fmt(x: float) -> str:
    """A compact money figure for reject texts: 4.92M, 8,000."""
    if abs(x) >= 1e6:
        return f"{x / 1e6:.2f}M"
    return f"{x:,.0f}"


async def _day_hook(server: Any, day: int) -> None:
    """SettlementEngine.day_hooks entry: period closes on the day clock."""
    await server.firms.on_day(day)


# ---------------------------------------------------------------------------
# FirmEngine — the server side (§17.2)
# ---------------------------------------------------------------------------

class FirmEngine:
    """Every firm on one venue. Inert (holds no firm) until a firm week."""

    def __init__(self, server: Any) -> None:
        self.s = server
        self.active: bool = False
        self.firms: dict[str, Firm] = {}
        self.seat_firm: dict[str, str] = {}            # bot_id → firm_id
        # firm_id → [(tick, equity, aum, nav_per_unit), …] — scored firm weeks only.
        self.history: dict[str, list[tuple[int, float, float, float]]] = {}
        # house account id → {ccy: balance} (the other side of every
        # injection, so the conservation identity closes).
        self.house: dict[str, dict[str, float]] = {}
        self.weeks: list[int] = []                     # scored firm weeks seen
        self.cfg: dict[str, Any] = {}                  # the week's firms block
        self.limits: dict[str, float] = {}
        self.period_days: int = config.FIRM_PERIOD_DAYS
        self.score_cfg: dict[str, float] = {}
        # In-process listeners (the simulator): fn(seat_ids, message).
        self.listeners: list[Any] = []
        self._agg: dict[str, dict[str, float]] = {}
        self._outbox: list[tuple[Any, str, str]] = []  # (message, scope, firm_id)
        self._hooked = False
        # Cost of the firm engine on the tick loop (load test, §17.14).
        self.perf: dict[str, float] = {"on_tick_s": 0.0, "ticks": 0,
                                       "max_ms": 0.0, "check_s": 0.0,
                                       "checks": 0}
        self.max_instructions_per_tick = 0
        self._instr_tick = -1
        self._instr_count = 0
        # M18: the relative gross limit (gross ≤ mult × equity; 0 = off).
        self.gross_limit_mult: float = config.FIRM_GROSS_LIMIT_MULT
        # Scenario events of FIRM_EVENT_KINDS: [(session tick, index, event)].
        self.scenario_events: list[tuple[int, int, dict]] = []
        self._events_fired: set[int] = set()
        self._types_loaded = False
        # M19: the bank engine (exchange/firm_types/bank_engine.install puts
        # it in self.ext["bank"] too); None until the types are loaded.
        self.bank: Any = None
        register_builtin_types(server.registry)
        # M20: the firm types' server-side extensions (name → ext), installed
        # with the types by _load_types; each inert until its week flag is on.
        self.ext: dict[str, Any] = {}

    @property
    def extensions(self) -> list[Any]:
        """The extensions with M19's balance-sheet hooks (maintenance_pass,
        check_order_pb, buying_power, pb_seats, extra_for): the bank engine."""
        return [e for e in self.ext.values() if hasattr(e, "maintenance_pass")]

    # ── Lifecycle ────────────────────────────────────────────────────

    def reset(self) -> None:
        """new_season: forget every firm (the season file is gone too)."""
        self.firms.clear()
        self.seat_firm.clear()
        self.history.clear()
        self.house.clear()
        self.weeks.clear()
        self._agg.clear()
        self._outbox.clear()
        self._events_fired.clear()
        for e in self.ext.values():
            e.reset()

    def configure(self, scen: Any) -> None:
        """set_week: on/off, the week's limits, period length, incorporations."""
        on = bool(scen.flag(FLAG))
        self.active = on
        if not on:
            self.cfg, self.limits = {}, {}
            self.scenario_events = []
            for e in self.ext.values():
                e.configure(scen)
            return
        if not self._hooked:
            self.s.settlement.day_hooks.append(_day_hook)
            self._hooked = True
        self._load_types()
        if scen.flag("extended_firms_enabled"):
            self._load_extended()                # M27 (plugins/firms)
        self.cfg = dict(getattr(scen, "firms", {}) or {})
        self.period_days = int(self.cfg.get("period_days", config.FIRM_PERIOD_DAYS))
        lim = dict(self.cfg.get("limits") or {})
        self.gross_limit_mult = float(lim.pop("gross_limit_mult",
                                              config.FIRM_GROSS_LIMIT_MULT))
        self.limits = {k: float(v) for k, v in lim.items()}
        self.scenario_events = sorted(
            (int(ev.get("tick", 0) or 0), i, dict(ev))
            for i, ev in enumerate(getattr(scen, "events", None) or [])
            if isinstance(ev, dict) and ev.get("kind") in FIRM_EVENT_KINDS)
        self._events_fired = set()
        self.score_cfg = {**SCORE_DEFAULTS,
                          "share": config.FIRM_SCORE_WEIGHT,
                          **(self.cfg.get("score") or {})}
        week = int(getattr(scen, "week", 0) or 0)
        if week > 0 and getattr(scen, "scoring_counts", True) \
                and week not in self.weeks:
            self.weeks.append(week)
            self.weeks.sort()
        for e in self.ext.values():
            e.configure(scen)
        self.apply_incorporations()
        for e in self.ext.values():                          # M19
            post = getattr(e, "post_configure", None)
            if post is not None:
                post()
        # Firms carried over from earlier (a restart, a re-run block): their
        # state goes out — and onto the new week's tape — at once.
        for firm in self.firms.values():
            if firm.live:
                firm.state.pop("_taped_tick", None)
                self._queue_state(firm)

    def _load_types(self) -> None:
        """Register the built-in firm types (exchange/firm_types) the first
        time a firm week is configured — never imported with the flag off."""
        if self._types_loaded:
            return
        self._types_loaded = True
        try:
            from exchange.firm_types import install_all, register_all
            register_all(self.s.registry)
            install_all(self)                    # M20: server-side extensions
        except Exception:
            logger.exception("built-in firm types failed to load")

    def _load_extended(self) -> None:
        """M27: register the insurer / pension / fund_of_funds /
        multi_strategy types and attach plugins/firms' extension — only in
        a week that turns extended_firms_enabled on (or a restored season
        that holds such a firm)."""
        try:
            from plugins.firms import install
            install(self)
        except Exception:
            logger.exception("M27 extended firm types failed to load")

    def apply_incorporations(self) -> list[str]:
        """The scenario's `firms.incorporate` entries, idempotent by firm_id
        ("*" = every roster team that has no live firm yet). Returns the ids
        of the firms created."""
        made: list[str] = []
        if not self.active:
            return made
        roster = config._read_roster()
        for entry in self.cfg.get("incorporate") or []:
            team, ftype = entry.get("team", ""), entry.get("type", "")
            teams = ([t for t in roster if not self._team_has_firm(t)
                      and not self._house_team(roster.get(t) or {})]
                     if team == "*" else [team])
            if team == "*" and entry.get("count"):
                # M20: "the first N teams" (roster order) — idempotent, since
                # teams already in a firm of this type count against N.
                have = sum(1 for f in self.firms.values()
                           if f.live and f.type == ftype
                           and f.state.get("source") == "scenario")
                teams = teams[:max(0, int(entry["count"]) - have)]
            for t in teams:
                fid = entry.get("firm_id") or default_firm_id(t, ftype)
                if fid in self.firms:
                    continue                   # idempotent: already made
                ok, detail, firm = self.incorporate(
                    t, ftype, firm_id=fid, seats=entry.get("seats") or None,
                    params=entry.get("params") or None, source="scenario")
                if ok and firm is not None:
                    made.append(firm.id)
                else:
                    logger.warning("FIRMS scenario incorporation of %r skipped: %s",
                                   t, detail)
        return made

    def _team_has_firm(self, team: str) -> bool:
        return any(team in f.owner_team_ids for f in self.firms.values() if f.live)

    @staticmethod
    def _house_team(cfg: dict) -> bool:
        bots = roster_shape.bot_ids_of(cfg)
        return bool(bots) and all(config.is_house_bot(b) for b in bots)

    # ── Views ────────────────────────────────────────────────────────

    def firm_of(self, bot_id: str) -> Firm | None:
        fid = self.seat_firm.get(bot_id)
        return self.firms.get(fid) if fid else None

    def _rebuild_seat_map(self) -> None:
        self.seat_firm = {b: f.id for f in self.firms.values() if f.live
                          for b in f.seats}

    def _units_of(self, spec: Any, symbol: str) -> tuple[float, float, float]:
        """(gross, dv01, vega) of ONE unit of `symbol` in base currency."""
        s = self.s
        mark = s.ref_prices.get(symbol, 0.0) or 0.0
        rate = (fx_ledger.rate_to_base(spec.currency)
                if spec.currency != config.BASE_CURRENCY else 1.0)
        gross = abs(mark) * spec.multiplier * rate
        if spec.asset_class in instruments.CDS_CLASSES:
            # M21: a CDS's notional is N × factor, not spread × multiplier.
            gross = float(spec.params.get("notional", 0.0)) * rate * float(
                (s.market_state.marks.get(symbol) or {}).get("factor", 1.0))
        if spec.params.get("pair_kind") == "ndf":
            # M16: an NDF's notional is its USD amount (1,000 per lot), not
            # local-currency units × the rate (cf. exchange/margin.py).
            gross = spec.multiplier
        dv01 =0.0 if spec.asset_class == "equity" else instruments.dv01_base(spec)
        vega = 0.0
        if spec.asset_class == "option":
            a = getattr(s.options, "analytics", {}).get(symbol)
            if a:
                vega = float(a.get("vega", 0.0)) * spec.multiplier
        return gross, dv01, vega

    def seat_aggregates(self, p: Any) -> dict[str, float]:
        """One portfolio's (gross, signed dv01, signed vega) in base ccy.
        Gross counts EVERY class at notional (futures at price × multiplier,
        §17.5), unlike Portfolio.gross_exposure (equities only)."""
        out = {"gross": 0.0, "dv01": 0.0, "vega": 0.0, "cs01": 0.0}
        for sym, qty in p.positions.items():
            if not qty:
                continue
            spec = self.s.specs[sym]
            g, d, v = self._units_of(spec, sym)
            out["gross"] += abs(qty) * g
            out["dv01"] += qty * d
            out["vega"] += qty * v
            out["cs01"] += qty * _cs01_unit(spec)
        return out

    def recompute(self, firm: Firm) -> dict[str, float]:
        """Full recompute of a firm's aggregates (cache refresh, §17.5)."""
        agg = {"gross": 0.0, "dv01": 0.0, "vega": 0.0, "cs01": 0.0}
        for bot in firm.seats:
            p = self.s.portfolios.get(bot)
            if p is None:
                continue
            for k, v in self.seat_aggregates(p).items():
                agg[k] += v
        for e in self.ext.values():         # M26: a bank's structured book
            more = getattr(e, "firm_aggregates", None)
            for k, v in ((more(firm) or {}).items() if more is not None else ()):
                agg[k] = agg.get(k, 0.0) + v
        self._agg[firm.id] = agg
        return agg

    def aggregates(self, firm: Firm) -> dict[str, float]:
        return self._agg.get(firm.id) or self.recompute(firm)

    def effective_limits(self, firm: Firm) -> dict[str, float]:
        """The limits in force for one firm: the scenario's absolute ones,
        with gross made RELATIVE to equity (M18, M17's open item): gross ≤
        gross_limit_mult × equity, the absolute figure an optional cap. A
        firm with no capital yet has no relative limit."""
        lims = dict(self.limits)
        mult = self.gross_limit_mult
        if mult and mult > 0 and firm.units > 0:
            # M27: a type whose equity is a surplus (a pension: A − L, often
            # negative) names its own base (`gross_limit_base`, assets);
            # every other type keeps equity.
            base_fn = getattr(self._type(firm), "gross_limit_base", None)
            base = (base_fn(firm) if callable(base_fn)
                    else firm.balance_sheet.equity)
            rel = mult * max(0.0, base)
            lims["gross"] = min(rel, lims["gross"]) if "gross" in lims else rel
        return lims

    def limit_usage(self, firm: Firm) -> dict[str, dict[str, float]]:
        """FirmState.limits: name → {used, limit} for the limits in force."""
        agg = self.aggregates(firm)
        return {n: {"used": round(abs(agg[n]), 4), "limit": float(lim)}
                for n, lim in self.effective_limits(firm).items()}

    def _seat_view(self, bot: str) -> SeatView:
        s = self.s
        p = s.portfolios.get(bot)
        if p is None:
            return SeatView(bot_id=bot)
        agg = self.seat_aggregates(p)
        nw = p.net_worth(s.ref_prices, specs=s.specs)
        pending = 0.0
        if p.pending_settlements:
            import exchange.fx_settlement as fx_settlement
            pending = fx_settlement.pending_value(p)
        return SeatView(
            bot_id=bot, role=p.role, cash_by_ccy=dict(p.cash_by_ccy),
            positions={k: v for k, v in p.positions.items() if v},
            net_worth=nw, gross=agg["gross"], dv01=agg["dv01"],
            vega=agg["vega"], pending=pending,
            maintenance=p.starting_cash * config.MAINTENANCE_FRACTION,
            liquidated=bool(p.liquidated), connected=True)

    def context(self, firm: Firm) -> FirmContext:
        s = self.s
        try:
            day = int(s.day_index())
        except Exception:
            day = 0
        rates = dict(getattr(s.fx, "rates", {}) or {})
        rates.setdefault("USD", 1.0)
        ms = getattr(s, "market_state", None)
        curve = None
        if ms is not None and getattr(ms, "active", False):
            try:
                curve = ms.curve("USD")
            except Exception:
                curve = None
        return FirmContext(
            tick=int(s.tick), day=day, period=int(firm.period),
            marks=s.ref_prices, fx_rates=rates, block=self.cfg, curve=curve,
            _seats={b: self._seat_view(b) for b in firm.seats},
            history=self.history.get(firm.id, ()), ext=self.ext)

    def _type(self, firm: Firm) -> Any:
        try:
            return self.s.registry.firm_type(firm.type)
        except KeyError:
            return FirmTypeBase()

    def _hook(self, firm: Firm, name: str, *args: Any) -> Any:
        """Call one firm-type hook; a hook that raises is logged, reported to
        the teacher as FIRM_EVENT ERROR, and its result skipped (None)."""
        fn = getattr(self._type(firm), name, None)
        if fn is None:
            return None
        try:
            return fn(firm, *args)
        except FirmError:
            raise                  # a refused instruction: answered, not a crash
        except Exception as exc:
            logger.exception("firm type %r hook %s raised for %s — skipped",
                             firm.type, name, firm.id)
            self._emit(firm, "ERROR", f"{firm.type}.{name} raised: {exc}",
                       {"hook": name}, scope="teacher")
            return None

    def nav_per_unit(self, firm: Firm) -> float:
        if firm.units > 0:
            return firm.balance_sheet.equity / firm.units
        return config.FIRM_NAV0

    def revalue(self, firm: Firm, ctx: FirmContext | None = None) -> BalanceSheet:
        """Rebuild the balance sheet; fund newly connected seats at NAV.

        A seat whose portfolio first appears AFTER incorporation brings its
        own capital into the firm: that is a subscription, not a return, so
        units are issued for it at the pre-arrival NAV (flow-neutral, §17.6).
        Capital already debited from the firm's other seats for it (a hire,
        `in_flight`) is not counted twice.
        """
        ctx = ctx or self.context(firm)
        sheet = self._hook(firm, "revalue", ctx)
        if not isinstance(sheet, BalanceSheet):
            sheet = generic_sheet(firm, ctx)
        for e in self.ext.values():
            adjust = getattr(e, "adjust_sheet", None)       # M27 (sub-line loans)
            if adjust is not None:
                sheet = adjust(firm, sheet, ctx)
        funded = firm.state.setdefault("funded", {})
        in_flight = firm.state.setdefault("in_flight", {})
        new_cap = 0.0
        for bot in firm.seats:
            v = ctx.seat_view(bot)
            if v.connected and bot not in funded:
                carried = float(in_flight.pop(bot, 0.0) or 0.0)
                funded[bot] = round(v.net_worth, 4)
                new_cap += max(0.0, v.net_worth) - carried
        if firm.units <= 0:
            if sheet.equity > 0:
                firm.units = sheet.equity / config.FIRM_NAV0
        elif new_cap > 0:
            before = sheet.equity - new_cap
            nav = before / firm.units if before > 0 else config.FIRM_NAV0
            firm.units += new_cap / nav
        firm.balance_sheet = sheet
        return sheet

    # ── Incorporation (§17.3) ───────────────────────────────────────

    def incorporate(self, team: str, firm_type: str, *, firm_id: str = "",
                    seats: list[str] | None = None, params: dict | None = None,
                    source: str) -> tuple[bool, str, Firm | None]:
        """Create a firm over `team`'s seats. The one entry point for the
        scenario block, the teacher command and an Incorporate message."""
        if not self.active:
            return False, ("firms are not enabled this week "
                           "(scenario flag firms_enabled is off)"), None
        roster = config._read_roster()
        cfg = roster.get(team)
        if cfg is None:
            return False, f"unknown team {team!r} (not on the roster)", None
        try:
            ftype = self.s.registry.firm_type(firm_type)
        except KeyError:
            return False, (f"unknown firm type {firm_type!r} (registered: "
                           f"{', '.join(self.s.registry.list_firm_types())})"), None
        need = str(getattr(ftype, "flag", "") or "")
        if need and not self.s.scenario.flag(need):
            return False, (f"{firm_type} firms need the scenario flag {need} "
                           "(off this week)"), None
        team_bots = roster_shape.bot_ids_of(cfg)
        seats = list(dict.fromkeys(seats)) if seats else list(team_bots)
        if not seats:
            return False, f"{team} has no seats on the roster", None
        for bot in seats:
            if bot not in team_bots:
                return False, f"{bot} is not a seat of {team}", None
            if bot in self.seat_firm:
                return False, (f"{bot} already belongs to firm "
                               f"{self.seat_firm[bot]}"), None
        if firm_id:
            if not FIRM_ID_RE.match(firm_id):
                return False, (f"firm_id {firm_id!r} must match "
                               "[a-z][a-z0-9_]{2,31}"), None
        else:
            firm_id = default_firm_id(team, firm_type)
        if firm_id in self.firms:
            return False, f"firm id {firm_id!r} is already in use", None
        try:
            # The scenario's firms.types.<type> terms, then the entry's own.
            terms = dict((self.cfg.get("types") or {}).get(firm_type) or {})
            terms.update(params or {})
            params = ftype.validate_params(terms)
        except Exception as exc:
            return False, f"bad {firm_type} terms: {exc}", None
        try:
            day = int(self.s.day_index())
        except Exception:
            day = 0
        firm = Firm(id=firm_id, type=firm_type, owner_team_ids=[team],
                    seats=seats, params=params,
                    state={"journal": [], "incorporated_day": day,
                           "source": source, "funded": {}, "in_flight": {},
                           "allocations_period": 0, "limit_rejects": 0,
                           "limit_rejects_period": 0, "breach_snapshots": 0,
                           "in_breach": False, "breaches": []},
                    incorporated_tick=int(self.s.tick))
        self.firms[firm_id] = firm
        self._rebuild_seat_map()
        ctx = self.context(firm)
        self.revalue(firm, ctx)
        for action in self._hook(firm, "initial_state", ctx) or []:
            self._apply_safe(firm, action)
        for e in self.ext.values():
            e.on_incorporated(firm)
        self.recompute(firm)
        self._roster_mark(team, firm_id)
        detail = (f"{firm_id} incorporated ({firm_type}) for {team}: "
                  f"{len(seats)} seat(s), equity "
                  f"${firm.balance_sheet.equity:,.0f}")
        logger.info("FIRM %s [%s]", detail, source)
        self._emit(firm, "INCORPORATED", detail,
                   {"firm_type": firm_type, "owners": [team],
                    "seats": list(seats), "source": source,
                    "units": round(firm.units, 6),
                    "nav_per_unit": round(self.nav_per_unit(firm), 6)})
        self._queue_state(firm)
        return True, detail, firm

    def _roster_mark(self, team: str, firm_id: str | None) -> None:
        """Informational `"firm"` key on the roster team (the engine's truth
        is self.firms, never this key)."""
        try:
            from exchange.upgrades import _lock, _save_roster
            with _lock:
                roster = config._read_roster()
                cfg = roster.get(team)
                if cfg is None:
                    return
                if firm_id:
                    if cfg.get("firm") == firm_id:
                        return
                    cfg["firm"] = firm_id
                elif "firm" in cfg:
                    del cfg["firm"]
                else:
                    return
                _save_roster(roster)
        except Exception:
            logger.exception("roster firm key write failed for %s", team)

    def dissolve(self, firm_id: str, *, reason: str) -> tuple[bool, str]:
        """Final close, treasury swept to the seats pro rata to net worth."""
        firm = self.firms.get(firm_id)
        if firm is None:
            return False, f"unknown firm {firm_id!r}"
        if not firm.live:
            return False, f"{firm_id} is already {firm.status}"
        ctx = self.context(firm)
        self.revalue(firm, ctx)
        for action in self._hook(firm, "on_period_close", firm.period, ctx) or []:
            self._apply_safe(firm, action)
        # M18: outside investors are paid out at NAV before the sweep.
        ctx = self.context(firm)
        self.revalue(firm, ctx)
        for action in self._hook(firm, "on_dissolve", ctx) or []:
            self._apply_safe(firm, action)
        swept = self._sweep_treasury(firm)
        firm.status = "dissolved"
        self._rebuild_seat_map()
        self._agg.pop(firm.id, None)
        for team in firm.owner_team_ids:
            self._roster_mark(team, None)
        detail = f"{firm_id} dissolved ({reason})"
        logger.info("FIRM %s", detail)
        self._emit(firm, "DISSOLVED", detail,
                   {"reason": reason, "swept": swept})
        return True, detail

    def _sweep_treasury(self, firm: Firm) -> dict[str, dict[str, float]]:
        """Treasury → seats, pro rata to positive net worth (equal shares when
        no seat has any). Cash stays in the treasury if no seat is here."""
        live = [b for b in firm.seats if b in self.s.portfolios]
        out: dict[str, dict[str, float]] = {}
        if not live:
            return out
        weights = {b: max(0.0, self.s.portfolios[b].net_worth(
            self.s.ref_prices, specs=self.s.specs)) for b in live}
        total = sum(weights.values())
        if total <= 0:
            weights = {b: 1.0 for b in live}
            total = float(len(live))
        for ccy, amount in list(firm.treasury_by_ccy.items()):
            if amount <= 0:
                continue
            for i, b in enumerate(live):
                share = (amount * weights[b] / total if i < len(live) - 1
                         else firm.treasury_by_ccy.get(ccy, 0.0))
                if share <= 0:
                    continue
                self._flow_adjust(b, share * fx_ledger.rate_to_base(ccy))
                self.apply(firm, FirmAction("transfer", share, ccy,
                                            src=f"treasury:{firm.id}",
                                            dst=f"seat:{b}", note="dissolve sweep"))
                out.setdefault(b, {})[ccy] = round(share, 4)
        return out

    def firm_capital(self, firm_id: str, amount: float,
                     ccy: str = "USD") -> tuple[bool, str]:
        """Teacher capital in (+) or out (−) of the treasury AT NAV: units are
        issued / redeemed, so it is score-neutral (§17.7)."""
        firm = self.firms.get(firm_id)
        if firm is None or not firm.live:
            return False, f"unknown or closed firm {firm_id!r}"
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            return False, "amount must be a number"
        if not amount or math.isnan(amount) or math.isinf(amount):
            return False, "amount must be non-zero"
        self.revalue(firm)
        nav = self.nav_per_unit(firm)
        if nav <= 0:
            return False, f"{firm_id} NAV per unit is {nav:.4f} — cannot price units"
        base = abs(amount) * fx_ledger.rate_to_base(ccy)
        units = base / nav
        if amount > 0:
            self.apply(firm, FirmAction("issue_units", amount, ccy,
                                        src="house:teacher",
                                        dst=f"treasury:{firm.id}",
                                        data={"units": units},
                                        note="teacher capital"))
        else:
            if firm.treasury_by_ccy.get(ccy, 0.0) < abs(amount) - 1e-9:
                return False, (f"{firm_id} treasury holds "
                               f"{firm.treasury_by_ccy.get(ccy, 0.0):,.2f} {ccy}"
                               f" — cannot withdraw {abs(amount):,.2f}")
            units = min(units, firm.units)
            self.apply(firm, FirmAction("redeem_units", abs(amount), ccy,
                                        src=f"treasury:{firm.id}",
                                        dst="house:teacher",
                                        data={"units": units},
                                        note="teacher withdrawal"))
        self.revalue(firm)
        flows = firm.state.setdefault("period_flows", {})
        flows["capital"] = round(float(flows.get("capital", 0.0)) + base
                                 * (1 if amount > 0 else -1), 2)
        detail = (f"{firm_id}: {'+' if amount > 0 else '-'}{abs(amount):,.2f} "
                  f"{ccy} at NAV {nav:.4f} ({units:,.4f} units)")
        self._queue_state(firm)
        return True, detail

    def on_new_seat(self, team: str, bot_id: str, capital: float) -> None:
        """purchase_seat in a firm week: a hired seat of a firm-owned team
        joins that firm. Its capital was debited from the firm's other seats
        (it is in flight until the bot connects), so it is carried at cost."""
        for firm in self.firms.values():
            if firm.live and team in firm.owner_team_ids:
                if bot_id not in firm.seats:
                    firm.seats.append(bot_id)
                if capital:
                    firm.state.setdefault("in_flight", {})[bot_id] = float(capital)
                self._rebuild_seat_map()
                self._queue_state(firm)
                return

    # ── Applying actions ─────────────────────────────────────────────

    def _move(self, acct: str, ccy: str, delta: float) -> None:
        prefix, parts = parse_account(acct)
        if prefix == "seat":
            p = self.s.portfolios.get(parts[0])
            if p is None:
                raise ValueError(f"seat {parts[0]} has no portfolio on this venue")
            p._credit(ccy, delta)
        elif prefix == "treasury":
            f = self.firms.get(parts[0])
            if f is None:
                raise ValueError(f"unknown firm {parts[0]}")
            f.treasury_by_ccy[ccy] = f.treasury_by_ccy.get(ccy, 0.0) + delta
        elif prefix == "mgmt":
            f = self.firms.get(parts[0])
            if f is None:
                raise ValueError(f"unknown firm {parts[0]}")
            m = f.state.setdefault("mgmt_by_ccy", {})
            m[ccy] = m.get(ccy, 0.0) + delta
        elif prefix == "house":
            h = self.house.setdefault(parts[0], {})
            h[ccy] = h.get(ccy, 0.0) + delta
        elif prefix == "lp":
            f = self.firms.get(parts[0])
            if f is None:
                raise ValueError(f"unknown firm {parts[0]}")
            led = f.state.setdefault("lp_ledger", {})
            line = led.setdefault(parts[1], {})
            line[ccy] = line.get(ccy, 0.0) + delta

    def apply(self, firm: Firm, action: FirmAction) -> None:
        """The ONLY writer of firm money: debit src, credit dst, journal it.
        ValueError (nothing applied) on a malformed action."""
        validate_action(action)
        if action.kind in CASH_KINDS or (action.kind in UNIT_KINDS and action.amount):
            for acct in (action.src, action.dst):     # resolve both first
                prefix, parts = parse_account(acct)
                if prefix == "seat" and parts[0] not in self.s.portfolios:
                    raise ValueError(f"seat {parts[0]} has no portfolio here")
                if prefix in ("treasury", "mgmt", "lp") and parts[0] not in self.firms:
                    raise ValueError(f"unknown firm {parts[0]}")
            if action.data.get("flow_adjust"):
                # M18: a fund moving a seat's cash (a redemption sweep) is a
                # capital flow, not a return, on the SEAT's equity path.
                rate = fx_ledger.rate_to_base(action.ccy)
                for acct, sign in ((action.src, -1.0), (action.dst, 1.0)):
                    pre, parts = parse_account(acct)
                    if pre == "seat":
                        self._flow_adjust(parts[0], sign * float(action.amount) * rate)
            self._move(action.src, action.ccy, -float(action.amount))
            self._move(action.dst, action.ccy, float(action.amount))
            for e in self.ext.values():
                seen = getattr(e, "on_action", None)       # M27 (pod capital flows)
                if seen is not None:
                    seen(firm, action)
        if action.kind == "issue_units":
            firm.units += float(action.data.get("units", 0.0))
        elif action.kind == "redeem_units":
            firm.units = max(0.0, firm.units - float(action.data.get("units", 0.0)))
        elif action.kind == "event":
            self._emit(firm, str(action.data.get("event") or "EVENT"),
                       action.note, dict(action.data.get("data") or {}))
        elif action.kind == "set_state":
            for k, v in action.data.items():
                if k != "journal":
                    firm.state[k] = v
        elif action.kind == "deleverage":
            closed = self._force_close(firm, action) if action.data.get("frac") else {}
            log = firm.state.setdefault("deleverage", [])
            log.append({"tick": int(self.s.tick),
                        **{k: v for k, v in action.data.items() if k != "seats"},
                        "closed": closed})
            del log[:-DELEVERAGE_LOG_MAX]
        line = {"tick": int(self.s.tick), "kind": action.kind,
                "amount": round(float(action.amount), 6), "ccy": action.ccy,
                "src": action.src, "dst": action.dst, "note": action.note}
        if action.kind in UNIT_KINDS:
            line["units"] = round(float(action.data.get("units", 0.0)), 6)
        journal = firm.state.setdefault("journal", [])
        journal.append(line)
        if len(journal) > config.FIRM_JOURNAL_MAX:
            del journal[:len(journal) - config.FIRM_JOURNAL_MAX]
        self.s._record_aux(type="firm_action", firm_id=firm.id, **line)

    def _force_close(self, firm: Firm, action: FirmAction) -> dict[str, dict[str, int]]:
        """Execute a `deleverage` action: close ceil(frac × |qty|) of every
        position of the named seats at market through the server's
        liquidation primitive (a halted book is skipped this tick). Engine
        orders on the seat's behalf: no quota, tagged with the reason."""
        s = self.s
        frac = float(action.data.get("frac") or 0.0)
        reason = str(action.data.get("reason") or "deleverage")
        # M19: an optional symbol subset (the PB waterfall closes by rank).
        only = action.data.get("symbols")
        only = frozenset(only) if only else None
        out: dict[str, dict[str, int]] = {}
        for bot in action.data.get("seats") or firm.seats:
            if bot not in firm.seats:
                continue
            p = s.portfolios.get(bot)
            if p is None or p.liquidated:
                continue
            for sym, qty in sorted(p.positions.items()):
                if not qty or (only is not None and sym not in only):
                    continue
                cb = getattr(s, "circuit_breaker", None)
                if cb is not None and (cb.market_halted or cb.is_halted(sym)):
                    continue
                n = min(abs(qty), max(1, math.ceil(frac * abs(qty))))
                s._liquidate_slice(p, sym, n, reason=reason)
                out.setdefault(bot, {})[sym] = n if qty > 0 else -n
            if bot in out:
                ws = s.clients.get(bot)
                if ws is not None:
                    s._spawn(s._send(ws, p.to_message(s.ref_prices, s.specs)))
        if out:
            self._agg.pop(firm.id, None)
        return out

    def _apply_safe(self, firm: Firm, action: Any) -> bool:
        """apply() for a hook's action: a bad one is logged and skipped."""
        if not isinstance(action, FirmAction):
            logger.warning("firm %s: hook returned %r, not a FirmAction — skipped",
                           firm.id, action)
            return False
        try:
            self.apply(firm, action)
            return True
        except Exception as exc:
            logger.warning("firm %s: action %s refused (%s)", firm.id,
                           action.kind, exc)
            self._emit(firm, "ERROR", f"action {action.kind} refused: {exc}",
                       {"kind": action.kind}, scope="teacher")
            return False

    def _flow_adjust(self, bot: str, delta_base: float) -> None:
        """Make a capital move score-neutral on the SEAT's own equity path.

        The seat's earlier snapshots are scaled by (nw + Δ) / nw so the
        return across the move is zero — the chain-linking a NAV per unit
        does for the firm (§17.4). Call BEFORE the cash moves.
        """
        hist = self.s.equity_history.get(bot)
        p = self.s.portfolios.get(bot)
        if not hist or p is None:
            return
        nw = p.net_worth(self.s.ref_prices, specs=self.s.specs)
        if nw <= 0 or nw + delta_base <= 0:
            return
        f = (nw + delta_base) / nw
        self.s.equity_history[bot] = [(t, round(v * f, 4)) for t, v in hist]
        self.s._season_dirty = True

    # ── Aggregate limits (§17.5) ────────────────────────────────────

    def worst_delta(self, spec: Any, symbol: str, cur: int,
                    worst_pos: int) -> dict[str, float]:
        """The order's worst-case change to the three aggregates: gross by
        the change in |position|, DV01 and vega signed."""
        g, d, v = self._units_of(spec, symbol)
        dq = worst_pos - cur
        return {"gross": (abs(worst_pos) - abs(cur)) * g,
                "dv01": dq * d, "vega": dq * v, "cs01": dq * _cs01_unit(spec)}

    def check_order(self, team_id: str, spec: Any,
                    worst_delta: dict[str, float]) -> ErrorMsg | None:
        """FIRM_LIMIT when the order would take an aggregate over its limit
        and increases it. Reducing orders always pass."""
        firm = self.firm_of(team_id)
        if firm is None or not firm.live:
            return None
        lims = self.effective_limits(firm)
        why = self._reduce_only(firm)
        if not lims and not why:
            return None
        t0 = time.perf_counter()
        try:
            agg = self.aggregates(firm)
            if why and float(worst_delta.get("gross", 0.0)) > 1e-9:
                firm.state["limit_rejects"] = int(firm.state.get("limit_rejects", 0)) + 1
                firm.state["limit_rejects_period"] = int(
                    firm.state.get("limit_rejects_period", 0)) + 1
                firm.state["last_reject_tick"] = int(self.s.tick)
                return ErrorMsg(code="FIRM_LIMIT", message=(
                    f"{firm.id} reducing orders only: {why}"))
            for name in LIMIT_NAMES:
                if name not in lims:
                    continue
                limit = lims[name]
                d = float(worst_delta.get(name, 0.0))
                if name == "gross":
                    used, after = agg["gross"], agg["gross"] + d
                else:
                    used, after = abs(agg[name]), abs(agg[name] + d)
                if after > used + 1e-9 and after > limit:
                    firm.state["limit_rejects"] = int(firm.state.get("limit_rejects", 0)) + 1
                    firm.state["limit_rejects_period"] = int(
                        firm.state.get("limit_rejects_period", 0)) + 1
                    firm.state["last_reject_tick"] = int(self.s.tick)
                    return ErrorMsg(code="FIRM_LIMIT", message=(
                        f"{firm.id} {name} {_fmt(used)} + {_fmt(after - used)} "
                        f"> {_fmt(limit)}"))
            return None
        finally:
            self.perf["check_s"] += time.perf_counter() - t0
            self.perf["checks"] += 1

    # ── Type engines on the order path and the maintenance pass (M19) ──

    def check_order_pb(self, team_id: str, spec: Any, msg: Any, cur: int,
                       worst_pos: int) -> ErrorMsg | None:
        """The type engines' pre-trade checks (bank: PB_MARGIN for a
        prime-brokerage client, CAPITAL_BREACH for a bank in breach)."""
        for ext in self.extensions:
            err = ext.check_order_pb(team_id, spec, msg, cur, worst_pos)
            if err is not None:
                return err
        return None

    def pb_seats(self) -> frozenset[str]:
        """Seats whose borrowing a type engine finances and charges itself
        (their MARGIN_RATE carry is skipped by the venue)."""
        out: frozenset[str] = frozenset()
        for ext in self.extensions:
            out = out | ext.pb_seats()
        return out

    async def maintenance_pass(self, accrue: bool, fin: Any = None) -> None:
        """From _apply_carry_and_maintenance, before the per-seat loop."""
        for ext in self.extensions:
            await ext.maintenance_pass(accrue, fin)

    def on_fill(self, bot_id: str, spec: Any, qty: int, price: float) -> None:
        """Incremental aggregates after a fill of `qty` (signed) units,
        valued at the venue mark like the full recompute."""
        for e in self.ext.values():
            e.on_fill(bot_id, spec, qty, price)
        fid = self.seat_firm.get(bot_id)
        if fid is None or fid not in self._agg:
            return
        p = self.s.portfolios.get(bot_id)
        if p is None:
            return
        after = p.positions.get(spec.symbol, 0)
        before = after - qty
        g, d, v = self._units_of(spec, spec.symbol)
        agg = self._agg[fid]
        agg["gross"] += (abs(after) - abs(before)) * g
        agg["dv01"] += qty * d
        agg["vega"] += qty * v
        agg["cs01"] = agg.get("cs01", 0.0) + qty * _cs01_unit(spec)     # M21

    def _reduce_only(self, firm: Firm) -> str | None:
        fn = getattr(self._type(firm), "reduce_only", None)
        if fn is None:
            return None
        try:
            return fn(firm)
        except Exception:
            logger.exception("firm type %r reduce_only raised — ignored", firm.type)
            return None

    def pb_financed(self, bot_id: str) -> bool:
        """True when `bot_id` is a seat of a firm that trades on a prime-
        broker line (M18 §18.5): its negative cash pays PB interest, not the
        seat margin rate."""
        firm = self.firm_of(bot_id)
        return bool(firm is not None and firm.live
                    and getattr(self._type(firm), "pb_financed", False))

    def buying_power(self, bot_id: str) -> float | None:
        """A PB-financed seat's buying power: its cash plus the fund's
        undrawn line, shared across every seat of the fund (§18.5). None
        for any other seat (the caller keeps its own rule)."""
        for ext in self.extensions:          # M19: a type engine's own line
            bp = ext.buying_power(bot_id)
            if bp is not None:
                return bp
        firm = self.firm_of(bot_id)
        if firm is None or not firm.live:
            return None
        ftype = self._type(firm)
        if not getattr(ftype, "pb_financed", False):
            return None
        s = self.s
        p = s.portfolios.get(bot_id)
        if p is None:
            return None
        drawn = 0.0
        for b in firm.seats:
            q = s.portfolios.get(b)
            if q is None:
                continue
            cash = sum(float(a) * fx_ledger.rate_to_base(c)
                       for c, a in q.cash_by_ccy.items())
            drawn += max(0.0, -cash)
        try:
            limit = float(ftype.credit_limit(firm))
        except Exception:
            logger.exception("firm type %r credit_limit raised", firm.type)
            limit = 0.0
        # The seat's own negative cash is already in `drawn`: count only its
        # positive cash on top of the line's headroom (M19 fix — a seat that
        # had drawn D saw its headroom reduced by D twice).
        return max(0.0, float(p.cash)) + max(0.0, limit - drawn)

    def _over_limits(self, firm: Firm) -> dict[str, dict[str, float]]:
        return {n: u for n, u in self.limit_usage(firm).items()
                if u["used"] > u["limit"] + 1e-9}

    def _check_breach(self, firm: Firm) -> None:
        over = self._over_limits(firm)
        st = firm.state
        tick = int(self.s.tick)
        if over and not st.get("in_breach"):
            st["in_breach"] = True
            st["breach_start_tick"] = tick
            if firm.status == "active":
                firm.status = "breach"
            self._emit(firm, "LIMIT_BREACH",
                       f"{firm.id} is over its firm limit(s): " + ", ".join(
                           f"{n} {_fmt(u['used'])} > {_fmt(u['limit'])}"
                           for n, u in over.items())
                       + " — reducing orders only until back inside",
                       {"limits": over, "tick": tick})
            self._queue_state(firm)
        elif not over and st.get("in_breach"):
            start = int(st.get("breach_start_tick", tick))
            st["in_breach"] = False
            breaches = st.setdefault("breaches", [])
            breaches.append([start, tick])
            del breaches[:-50]
            st["longest_breach_ticks"] = max(int(st.get("longest_breach_ticks", 0)),
                                             tick - start)
            if firm.status == "breach":
                firm.status = "active"
            self._emit(firm, "LIMIT_CLEARED",
                       f"{firm.id} is back inside its firm limits "
                       f"(breach lasted {tick - start} ticks)",
                       {"start_tick": start, "ticks": tick - start})
            self._queue_state(firm)

    def _check_capital(self, firm: Firm, ctx: FirmContext) -> None:
        if getattr(self._type(firm), "own_capital_events", False):
            return                  # the type's engine emits its own (M19 bank)
        req = self._hook(firm, "capital_requirement", ctx)
        req = float(req) if isinstance(req, (int, float)) else 0.0
        eq = firm.balance_sheet.equity
        st = firm.state
        if eq < req:
            if not st.get("capital_breach"):
                st["capital_breach"] = True
                self._emit(firm, "CAPITAL_BREACH",
                           f"{firm.id} equity ${eq:,.0f} is below its capital "
                           f"requirement ${req:,.0f}",
                           {"equity": round(eq, 2), "requirement": round(req, 2)})
        else:
            st["capital_breach"] = False
            warn = req > 0 and eq < req * 1.25
            if warn and not st.get("capital_warned"):
                self._emit(firm, "CAPITAL_WARNING",
                           f"{firm.id} equity ${eq:,.0f} is within 25% of its "
                           f"capital requirement ${req:,.0f}",
                           {"equity": round(eq, 2), "requirement": round(req, 2)})
            st["capital_warned"] = bool(warn)

    # ── The clock ────────────────────────────────────────────────────

    async def on_tick(self) -> None:
        """Recompute / revalue / type hooks / publish on their cadences."""
        if not self.active or not self.firms:
            return
        t0 = time.perf_counter()
        tick = int(self.s.tick)
        for e in self.ext.values():
            e.on_tick()
        live = [f for f in self.firms.values() if f.live]
        if self.scenario_events:
            self._fire_scenario_events(live)
        for firm in live:
            ctx = None
            if tick % config.FIRM_RECOMPUTE_TICKS == 0:
                self.recompute(firm)
                self._check_breach(firm)
            if tick % config.FIRM_REVALUE_TICKS == 0:
                ctx = self.context(firm)
                self.revalue(firm, ctx)
                self._check_capital(firm, ctx)
            actions = self._hook(firm, "on_tick", ctx or self.context(firm)) \
                if type(self._type(firm)).on_tick is not FirmTypeBase.on_tick else None
            for action in actions or []:
                self._apply_safe(firm, action)
            if tick % config.FIRM_PUBLISH_TICKS == 0:
                self._queue_state(firm)
        await self.flush()
        dt = time.perf_counter() - t0
        self.perf["on_tick_s"] += dt
        self.perf["ticks"] += 1
        self.perf["max_ms"] = max(self.perf["max_ms"], dt * 1000.0)

    def _fire_scenario_events(self, live: list[Firm]) -> None:
        """Fire the due FIRM_EVENT_KINDS scenario events (session-relative
        ticks, like the calendar) on every live firm whose type takes the
        kind — `firm` names one firm id, "ALL" (default) every one."""
        s = self.s
        if not getattr(s, "session_open", False) or s.scenario.week <= 0:
            return
        rel = int(s.tick) - int(getattr(s, "session_open_tick", 0) or 0)
        for tick, idx, ev in self.scenario_events:
            if tick > rel:
                break
            if idx in self._events_fired:
                continue
            self._events_fired.add(idx)
            target = str(ev.get("firm") or "ALL")
            for firm in live:
                if target != "ALL" and firm.id != target:
                    continue
                if ev.get("kind") not in getattr(self._type(firm), "event_kinds", ()):
                    continue
                ctx = self.context(firm)
                self.revalue(firm, ctx)
                for action in self._hook(firm, "on_scenario_event", ev, ctx) or []:
                    self._apply_safe(firm, action)
                self.revalue(firm)
                self._queue_state(firm)

    async def on_day(self, day: int) -> None:
        """Period boundaries on the day clock (never in open play)."""
        if not self.active or not self.firms or self.s.scenario.week <= 0:
            return
        for e in self.ext.values():
            e.on_day(day)
        for firm in list(self.firms.values()):
            if not firm.live:
                continue
            start = int(firm.state.get("incorporated_day", 0))
            if day > start and (day - start) % max(1, self.period_days) == 0:
                self.period_close(firm, day)
        await self.flush()

    def period_close(self, firm: Firm, day: int) -> None:
        """revalue → type on_period_close → apply → PERIOD_CLOSE."""
        ctx = self.context(firm)
        self.revalue(firm, ctx)
        for action in self._hook(firm, "on_period_close", firm.period, ctx) or []:
            self._apply_safe(firm, action)
        self.revalue(firm)
        st = firm.state
        tick = int(self.s.tick)
        ongoing = (tick - int(st.get("breach_start_tick", tick))
                   if st.get("in_breach") else 0)
        data = {"period": firm.period, "day": day,
                "equity": round(firm.balance_sheet.equity, 2),
                "nav_per_unit": round(self.nav_per_unit(firm), 6),
                "aum": round(self._aum(firm), 2),
                "in_breach": bool(st.get("in_breach")),
                "breach_ticks": max(int(st.get("longest_breach_ticks", 0)), ongoing),
                "period_ticks": int(self.period_days) * int(config.TICKS_PER_DAY),
                "limit_rejects": int(st.get("limit_rejects_period", 0)),
                "allocations": int(st.get("allocations_period", 0)),
                "flows": dict(st.get("period_flows") or {})}
        firm.period += 1
        st["allocations_period"] = 0
        st["limit_rejects_period"] = 0
        st["last_period_flows"] = dict(st.get("period_flows") or {})
        st["period_flows"] = {}
        self._emit(firm, "PERIOD_CLOSE",
                   f"{firm.id} period {data['period']} closed: equity "
                   f"${data['equity']:,.0f}, NAV/unit {data['nav_per_unit']:.4f}",
                   data)
        self._queue_state(firm)

    def _aum(self, firm: Firm, ctx: FirmContext | None = None) -> float:
        value = self._hook(firm, "aum", ctx or self.context(firm))
        return float(value) if isinstance(value, (int, float)) else firm.balance_sheet.equity

    # ── Instructions (§17.4) ─────────────────────────────────────────

    async def handle_instruction(self, ws: Any, msg: FirmInstruction,
                                 bot_id: str) -> None:
        """Check a FirmInstruction against the roster, apply it, answer."""
        tick = int(self.s.tick)
        if tick != self._instr_tick:
            self._instr_tick, self._instr_count = tick, 0
        self._instr_count += 1
        self.max_instructions_per_tick = max(self.max_instructions_per_tick,
                                             self._instr_count)
        ok, detail, code = False, "", ""
        try:
            if not self.active:
                raise FirmError("FIRM_FORBIDDEN", "firms are not enabled this week")
            if not self.s._take_quota(bot_id):
                raise FirmError("RATE_LIMITED",
                                "Message quota exceeded — firm instructions are "
                                "metered like orders")
            firm = self.firms.get(msg.firm_id)
            if firm is None or not firm.live:
                raise FirmError("FIRM_FORBIDDEN", f"no live firm {msg.firm_id!r}")
            ftype = self._type(firm)
            # M26: instructions a firm-type extension offers this firm this
            # week ({} unless an extension's flag is on — today's path).
            ext_actions = self._ext_instructions(firm)
            if msg.action in getattr(ftype, "house_instructions", frozenset()):
                if not config.is_house_bot(bot_id):
                    logger.warning("FIRM AUDIT: %s sent house-only %r to %s",
                                   bot_id, msg.action, firm.id)
                    raise FirmError("FIRM_FORBIDDEN",
                                    f"{msg.action!r} is a house-only action")
            elif (msg.action in getattr(ftype, "instructions", frozenset())
                  or msg.action in ext_actions
                  or self._ext_handler(firm, msg.action) is not None):
                if self.seat_firm.get(bot_id) != firm.id:
                    logger.warning("FIRM AUDIT: %s (firm %s) sent %r to %s",
                                   bot_id, self.seat_firm.get(bot_id), msg.action,
                                   firm.id)
                    raise FirmError("FIRM_FORBIDDEN",
                                    f"{bot_id} is not a seat of {firm.id}")
            else:
                raise FirmError("FIRM_UNKNOWN_ACTION",
                                f"{firm.type} firms take no {msg.action!r} "
                                f"(allowed: {', '.join(sorted(ftype.instructions))})")
            ext = self._ext_handler(firm, msg.action)
            if msg.action == "allocate":
                detail = self._allocate(firm, bot_id, dict(msg.params))
            elif msg.action in ext_actions:
                try:
                    detail = ext_actions[msg.action](firm, bot_id, dict(msg.params))
                except FirmError:
                    raise
                except Exception as exc:
                    logger.exception("extension instruction %r raised for %s",
                                     msg.action, firm.id)
                    raise FirmError("FIRM_ERROR", f"{msg.action} failed: {exc}")
            elif ext is not None:                      # M27 (sub lines)
                detail = ext.on_instruction(firm, bot_id, msg.action, dict(msg.params))
            else:
                ctx = self.context(firm)
                try:
                    # A type refuses an instruction by raising FirmError (its
                    # code answers the sender); anything else is a type bug.
                    actions = ftype.on_instruction(firm, bot_id, msg.action,
                                                   dict(msg.params), ctx)
                except FirmError:
                    raise
                except Exception as exc:
                    logger.exception("firm type %r on_instruction raised for %s",
                                     firm.type, firm.id)
                    self._emit(firm, "ERROR", f"{firm.type}.on_instruction raised: "
                               f"{exc}", {"hook": "on_instruction"}, scope="teacher")
                    raise FirmError("FIRM_ERROR", f"{msg.action} failed: {exc}")
                for action in actions or []:
                    self._apply_safe(firm, action)
                detail = f"{msg.action} accepted"
            ok = True
            self._queue_state(firm)
        except FirmError as exc:
            code, detail = exc.code, str(exc)
        if not ok:
            await self.s._send(ws, ErrorMsg(code=code, message=detail))
        result = FirmEvent(firm_id=msg.firm_id, event="INSTRUCTION_RESULT",
                           message=detail,
                           data={"request_id": msg.request_id, "ok": ok,
                                 "detail": detail, "action": msg.action,
                                 **({"code": code} if code else {})})
        self._tape(result)
        await self.s._send(ws, result)
        await self.flush()

    def _ext_instructions(self, firm: Firm) -> dict[str, Any]:
        """M26: action → handler(firm, sender, params) -> detail, from every
        extension with `instructions_for` (raises FirmError to refuse)."""
        out: dict[str, Any] = {}
        for e in self.ext.values():
            fn = getattr(e, "instructions_for", None)
            if fn is not None:
                out.update(fn(firm) or {})
        return out

    def _ext_handler(self, firm: Firm, action: str) -> Any:
        """The extension that handles `action` for this firm (M27: draw_line /
        repay_line for a PC fund, accept_sub_line for a bank), or None."""
        for e in self.ext.values():
            handles = getattr(e, "handles", None)
            if handles is not None and handles(firm, action):
                return e
        return None

    def check_order_ext(self, team_id: str, spec: Any, symbol: str, side: str,
                        cur: int, worst_pos: int) -> ErrorMsg | None:
        """Order-path checks the firm-type extensions add (M20: LOCKUP, no
        self-tender, no short LP units). None = pass."""
        for e in self.ext.values():
            err = e.check_order(team_id, spec, symbol, side, cur, worst_pos)
            if err is not None:
                return err
        return None

    def may_reduce(self, symbol: str, team_pos: int, worst_team: int) -> bool:
        """An order that only shrinks a position an extension created over
        the limit (M20: shares a fund received at its IPO exit, anchor
        allocations) passes the per-symbol position limit."""
        return any(e.may_reduce(symbol, team_pos, worst_team)
                   for e in self.ext.values())

    def _allocate(self, firm: Firm, sender: str, params: dict) -> str:
        """Move cash between the treasury and the firm's own seats."""
        src, dst = params.get("from"), params.get("to")
        ccy = str(params.get("ccy") or "USD")
        try:
            amount = float(params.get("amount"))
        except (TypeError, ValueError):
            raise FirmError("FIRM_BAD_INSTRUCTION", "amount must be a number")
        if not (amount > 0) or math.isinf(amount):
            raise FirmError("FIRM_BAD_INSTRUCTION", "amount must be > 0")
        ends = []
        for end in (src, dst):
            if end == "treasury":
                ends.append(f"treasury:{firm.id}")
            elif isinstance(end, str) and end in firm.seats:
                ends.append(f"seat:{end}")
            else:
                raise FirmError("FIRM_FORBIDDEN",
                                f"{end!r} is neither the treasury nor a seat of {firm.id}")
        if ends[0] == ends[1]:
            raise FirmError("FIRM_BAD_INSTRUCTION", "from and to are the same")
        cap = config.FIRM_ALLOCATIONS_PER_PERIOD
        if int(firm.state.get("allocations_period", 0)) >= cap:
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"{firm.id} has used its {cap} allocations this period")
        rate = fx_ledger.rate_to_base(ccy)
        for end in (src, dst):
            if end == "treasury":
                continue
            p = self.s.portfolios.get(end)
            if p is None:
                raise FirmError("FIRM_BAD_INSTRUCTION",
                                f"{end} has no account on this venue yet (connect it first)")
            if p.liquidated:
                raise FirmError("FIRM_FORBIDDEN",
                                f"{end} was liquidated — it cannot send or receive allocations")
        if src == "treasury":
            have = firm.treasury_by_ccy.get(ccy, 0.0)
        else:
            p = self.s.portfolios[src]
            have = p.cash_by_ccy.get(ccy, 0.0)       # settled: pending legs excluded
            if ccy == config.BASE_CURRENCY:
                have -= p.margin_used(self.s.specs, self.s.ref_prices)
        if have + 1e-9 < amount:
            raise FirmError("FIRM_BAD_INSTRUCTION",
                            f"{src} has {have:,.2f} settled {ccy} free — cannot move {amount:,.2f}")
        if src != "treasury":
            p = self.s.portfolios[src]
            nw = p.net_worth(self.s.ref_prices, specs=self.s.specs)
            floor = p.starting_cash * config.MAINTENANCE_FRACTION
            if nw - amount * rate < floor:
                raise FirmError("FIRM_BAD_INSTRUCTION",
                                f"{src} would fall below its maintenance requirement "
                                f"(${floor:,.0f}) after moving {amount:,.2f} {ccy}")
            self._flow_adjust(src, -amount * rate)
        if dst != "treasury":
            self._flow_adjust(dst, amount * rate)
        self.apply(firm, FirmAction("transfer", amount, ccy, src=ends[0],
                                    dst=ends[1], note=f"allocate by {sender}"))
        firm.state["allocations_period"] = int(firm.state.get("allocations_period", 0)) + 1
        flows = firm.state.setdefault("period_flows", {})
        flows["allocations"] = int(flows.get("allocations", 0)) + 1
        self._agg.pop(firm.id, None)
        detail = f"allocated {amount:,.2f} {ccy} {src} → {dst}"
        self._emit(firm, "ALLOCATION", f"{firm.id}: {detail}",
                   {"from": src, "to": dst, "amount": round(amount, 4),
                    "ccy": ccy, "by": sender})
        for bot in (src, dst):
            if bot != "treasury":
                ws = self.s.clients.get(bot)
                if ws is not None:
                    self.s._spawn(self.s._send(ws, self.s.portfolios[bot].to_message(
                        self.s.ref_prices, self.s.specs)))
        return detail

    # ── Teacher operations (§17.7 verbs) ─────────────────────────────

    def teacher_command(self, cmd: str, params: dict) -> tuple[bool, str]:
        """incorporate / dissolve / firm_capital / set_prime_broker."""
        if cmd == "incorporate":
            ok, detail, _ = self.incorporate(
                str(params.get("team", "")),
                str(params.get("firm_type") or params.get("type") or ""),
                firm_id=str(params.get("firm_id", "") or ""),
                seats=list(params.get("seats") or []) or None,
                params=dict(params.get("params") or {}), source="teacher")
            return ok, detail
        if cmd == "dissolve":
            return self.dissolve(str(params.get("firm_id", "")),
                                 reason=str(params.get("reason") or "teacher"))
        if cmd == "firm_capital":
            return self.firm_capital(str(params.get("firm_id", "")),
                                     params.get("amount", 0.0),
                                     str(params.get("ccy") or "USD"))
        if cmd == "set_prime_broker":
            firm = self.firms.get(str(params.get("firm_id", "")))
            if firm is None or not firm.live:
                return False, f"unknown firm {params.get('firm_id')!r}"
            pb = str(params.get("pb") or "")
            if not pb:
                return False, "pb (a firm id or 'house') required"
            firm.params["pb"] = pb
            self._queue_state(firm)
            return True, (f"{firm.id}: prime broker set to {pb} "
                          "(used by hedge-fund and bank weeks)")
        if cmd == "firm_stats":
            # Load test (§17.14 / §C.6): the engine's share of the tick loop.
            import json as _json
            ticks = max(1, int(self.perf["ticks"]))
            return True, _json.dumps({
                "firms": sum(1 for f in self.firms.values() if f.live),
                "ticks": int(self.perf["ticks"]),
                "on_tick_ms_mean": round(self.perf["on_tick_s"] * 1000 / ticks, 4),
                "on_tick_ms_max": round(self.perf["max_ms"], 4),
                "check_order_us_mean": round(self.perf["check_s"] * 1e6
                                             / max(1, int(self.perf["checks"])), 3),
                "checks": int(self.perf["checks"]),
                "max_instructions_per_tick": int(self.max_instructions_per_tick),
                **({"bank_pass_ms_mean": round(
                        self.bank.perf["pass_s"] * 1000
                        / max(1, int(self.bank.perf["passes"])), 4),
                    "bank_pass_ms_max": round(self.bank.perf["max_ms"], 4),
                    "banks": len(self.bank.banks())}
                   if self.bank is not None and self.bank.active else {})})
        for e in self.ext.values():                 # M27: offer_sub_line, merge
            verbs = getattr(e, "TEACHER_VERBS", None) or getattr(
                type(e), "teacher_verbs", None)
            if verbs and cmd in verbs:
                return e.teacher_command(cmd, params)
        return False, f"unknown firm command {cmd!r}"

    # ── Publication ──────────────────────────────────────────────────

    def build_state(self, firm: Firm) -> FirmState:
        ctx = self.context(firm)
        sheet = firm.balance_sheet
        ratio = sheet.capital_ratio()
        if math.isinf(ratio) or math.isnan(ratio):
            ratio = RATIO_SENTINEL
        req = self._hook(firm, "capital_requirement", ctx)
        fees = self._hook(firm, "fee_schedule", ctx)
        extra = self._hook(firm, "extra", ctx)
        st = firm.state
        roles = {}
        for b in firm.seats:
            p = self.s.portfolios.get(b)
            roles[b] = p.role if p is not None else (config.role_for_bot(b) or "")
        return FirmState(
            firm_id=firm.id, firm_type=firm.type,
            owners=list(firm.owner_team_ids), seats=list(firm.seats),
            tick=int(self.s.tick), period=int(firm.period), status=firm.status,
            assets={k: round(v, 2) for k, v in sheet.assets.items()},
            liabilities={k: round(v, 2) for k, v in sheet.liabilities.items()},
            equity=round(sheet.equity, 2), aum=round(self._aum(firm, ctx), 2),
            units=round(firm.units, 6),
            nav_per_unit=round(self.nav_per_unit(firm), 6),
            capital_ratio=round(min(ratio, RATIO_SENTINEL), 6),
            capital_requirement=round(float(req) if isinstance(req, (int, float))
                                      else 0.0, 2),
            limits=self.limit_usage(firm),
            fees=dict(fees) if isinstance(fees, dict) else {},
            extra={"seat_roles": roles,
                   "treasury_by_ccy": {c: round(v, 2)
                                       for c, v in firm.treasury_by_ccy.items()},
                   "in_breach": bool(st.get("in_breach")),
                   "limit_rejects": int(st.get("limit_rejects", 0)),
                   "allocations_period": int(st.get("allocations_period", 0)),
                   "allocations_cap": config.FIRM_ALLOCATIONS_PER_PERIOD,
                   "last_period_flows": dict(st.get("last_period_flows") or {}),
                   "journal": list(st.get("journal") or [])[-JOURNAL_IN_STATE:],
                   **(_jsonable(extra) if isinstance(extra, dict) else {}),
                   **{k: _jsonable(v) for ext in self.extensions
                      for k, v in (ext.extra_for(firm) or {}).items()}})

    def _queue_state(self, firm: Firm) -> None:
        if any(sc == "state" and fid == firm.id for _m, sc, fid in self._outbox):
            return                                  # one state per flush
        self._outbox.append((None, "state", firm.id))

    def _emit(self, firm: Firm, event: str, message: str,
              data: dict | None = None, scope: str | None = None) -> None:
        """Queue a FirmEvent: public kinds to every protocol-3 connection,
        the rest to the firm's seats and the teacher. Taped when flushed —
        after set_week has rolled the week's recording."""
        evt = FirmEvent(firm_id=firm.id, event=event, message=message,
                        data=_jsonable(data or {}))
        self._outbox.append((evt, scope or ("public" if event in PUBLIC_FIRM_EVENTS
                                            else "firm"), firm.id))

    def _tape(self, message: Any) -> None:
        if getattr(self.s, "_recorder", None) is None:
            return
        self.s._record(message.model_dump_json())

    def _watchers(self) -> list[tuple[str, Any]]:
        s = self.s
        # House bots (env HOUSE_TEAM_IDS only) watch every firm too: the
        # house LPs of M18 read every fund's FirmState and PERIOD_CLOSE.
        return [(tid, ws) for tid, ws in list(s.clients.items())
                if (tid.startswith("observer:") or tid in s.teacher_clients
                    or config.is_house_bot(tid))
                and s.protocol.get(tid, 1) >= 3
                and tid not in s._order_entry_only]

    async def flush(self) -> None:
        """Deliver every queued FirmEvent / FirmState (protocol 3 only)."""
        for e in self.ext.values():
            e.drain()                  # requests queued by firm-type hooks
            await e.deliver()
        if not self._outbox:
            return
        out, self._outbox = self._outbox, []
        s = self.s
        tick = int(s.tick)
        for msg, scope, fid in out:
            firm = self.firms.get(fid)
            if firm is None:
                continue
            if scope == "state":
                msg = self.build_state(firm)
                last = int(firm.state.get("_taped_tick", -10**9))
                if tick - last >= config.FIRM_RECORD_TICKS:
                    firm.state["_taped_tick"] = tick
                    self._tape(msg)
            else:
                self._tape(msg)                     # every FirmEvent is taped
            targets: list[tuple[str, Any]] = []
            if scope == "public":
                targets = [(tid, ws) for tid, ws in list(s.clients.items())
                           if s.protocol.get(tid, 1) >= 3
                           and tid not in s._order_entry_only]
            else:
                if scope != "teacher":
                    targets = [(b, s.clients[b]) for b in firm.seats
                               if b in s.clients and s.protocol.get(b, 1) >= 3
                               and b not in s._order_entry_only]
                seen = {t for t, _ in targets}
                targets += [(t, w) for t, w in self._watchers() if t not in seen]
            for _tid, ws in targets:
                await s._send(ws, msg)
            if scope != "teacher":
                for fn in list(self.listeners):
                    try:
                        fn(list(firm.seats), msg)
                    except Exception:
                        logger.exception("firm listener raised — ignored")

    # ── Scoring history (§17.6) ──────────────────────────────────────

    def snapshot(self) -> None:
        """One (tick, equity, aum, nav_per_unit) per live firm — called from
        snapshot_equity, under its scored-week guard."""
        if not self.active:
            return
        tick = int(self.s.tick)
        from exchange.persistence import EQUITY_HISTORY_MAX
        for firm in self.firms.values():
            if not firm.live:
                continue
            ctx = self.context(firm)
            self.revalue(firm, ctx)
            if firm.units <= 0:
                continue                     # no capital yet: nothing to score
            eq = firm.balance_sheet.equity
            hist = self.history.setdefault(firm.id, [])
            if not hist and eq > 0 and getattr(self._type(firm),
                                               "rebase_units_at_open", False) \
                    and not any(j.get("kind") in UNIT_KINDS
                                for j in firm.state.get("journal") or []):
                # M18: the session-open share grant lands between
                # incorporation and the first scored snapshot — seed capital,
                # not a return. Re-strike the GP's units at NAV0 here so the
                # NAV/unit path (fees, HWM, the LPs' drawdown) starts at 100.
                firm.units = eq / config.FIRM_NAV0
            hist.append((tick, round(eq, 4), round(self._aum(firm, ctx), 4),
                         round(self.nav_per_unit(firm), 8)))
            if len(hist) > EQUITY_HISTORY_MAX:
                del hist[:len(hist) - EQUITY_HISTORY_MAX]
            for e in self.ext.values():
                e.on_snapshot(firm)
            req = self._hook(firm, "capital_requirement", ctx)
            req = float(req) if isinstance(req, (int, float)) else 0.0
            breach = eq < req or (config.FIRM_BREACH_COUNTS_LIMITS
                                  and bool(firm.state.get("in_breach")))
            if breach:
                firm.state["breach_snapshots"] = int(
                    firm.state.get("breach_snapshots", 0)) + 1

    def season_block(self) -> dict[str, Any]:
        """`season.firms` (scoring.build_firm_block), or {} without history."""
        if not self.history:
            return {}
        from exchange.scoring import build_firm_block
        return build_firm_block(self.history, self.firms,
                                self.score_cfg or {**SCORE_DEFAULTS,
                                                   "share": config.FIRM_SCORE_WEIGHT},
                                weeks=self.weeks)

    # ── Persistence (§17.8) ──────────────────────────────────────────

    def to_dict(self) -> dict[str, Any]:
        out = {"firms": {fid: f.to_dict() for fid, f in self.firms.items()},
               "history": {fid: [[int(t), float(e), float(a), float(n)]
                                 for t, e, a, n in h]
                           for fid, h in self.history.items()},
               "house": {h: {c: round(v, 6) for c, v in b.items()}
                         for h, b in self.house.items()},
               "weeks": list(self.weeks),
               "score": dict(self.score_cfg)}
        ext = {k: d for k, d in ((k, e.to_dict()) for k, e in self.ext.items()) if d}
        if ext:
            out["ext"] = _jsonable(ext)         # only once an extension holds state
        return out

    def restore(self, raw: Any, merge: bool = False) -> None:
        """Inverse of to_dict; tolerant of a missing or malformed block."""
        if not isinstance(raw, dict):
            return
        for fid, fr in (raw.get("firms") or {}).items():
            if merge and fid in self.firms:
                continue
            try:
                self.firms[str(fid)] = Firm.from_dict(fr)
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning("Season restore: dropping firm %s (%s)", fid, exc)
        for fid, hist in (raw.get("history") or {}).items():
            try:
                pts = [(int(t), float(e), float(a), float(n)) for t, e, a, n in hist]
            except (TypeError, ValueError):
                continue
            if merge and fid in self.history:
                merged = dict((p[0], p) for p in pts)
                merged.update((p[0], p) for p in self.history[fid])
                pts = [merged[t] for t in sorted(merged)]
            self.history[str(fid)] = pts
        for h, bal in (raw.get("house") or {}).items():
            if merge and h in self.house:
                continue
            try:
                self.house[str(h)] = {str(c): float(v) for c, v in bal.items()}
            except (AttributeError, TypeError, ValueError):
                continue
        for w in raw.get("weeks") or []:
            try:
                if int(w) not in self.weeks:
                    self.weeks.append(int(w))
            except (TypeError, ValueError):
                continue
        self.weeks.sort()
        if isinstance(raw.get("score"), dict) and not self.score_cfg:
            self.score_cfg = {k: float(v) for k, v in raw["score"].items()
                              if isinstance(v, (int, float))}
        if any(str((fr or {}).get("type")) in ("insurer", "pension", "fund_of_funds",
                                               "multi_strategy")
               for fr in (raw.get("firms") or {}).values() if isinstance(fr, dict)):
            self._load_types()
            self._load_extended()    # M27: a restored season with an M27 firm
        if raw.get("ext"):
            self._load_types()       # M20: a restored season with extension state
        for k, d in (raw.get("ext") or {}).items():
            if k in self.ext:
                self.ext[k].restore(d)
        self._rebuild_seat_map()


def _cs01_unit(spec: Any) -> float:
    """M21 §21.9: CS01 of one CDS / index contract in $/bp (+ bought
    protection) for the firm cs01 limit, aggregated like DV01; 0 otherwise."""
    if spec.asset_class not in instruments.CDS_CLASSES:
        return 0.0
    from plugins.instruments import credit_integration as ci
    return ci.cs01_per_unit(spec)
