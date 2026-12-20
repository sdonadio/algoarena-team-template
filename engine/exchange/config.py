"""
Exchange configuration. Environment variables override all defaults.

See CLAUDE.md for the full list of supported env vars.
"""

import math
import os

import shared.roster as roster_shape

# Two different addresses, and conflating them was a real bug:
#
#   EXCHANGE_BIND  the address THIS SERVER BINDS (a local interface, or the
#                  0.0.0.0 wildcard). Only the venue reads it.
#   EXCHANGE_HOST  the address CLIENTS DIAL (see shared/exchange_url.py).
#                  `make register` writes the hosted arena's public IP into
#                  `.env` and shared/envfile.load_env() feeds it to every
#                  process, so this is routinely an address that does NOT
#                  exist on the student's laptop.
#
# HOST used to be the bind address too, so a registered student could not
# start their own local venue at all: the bind failed with
# "OSError: [Errno 49] Can't assign requested address" and nothing said why.
BIND = os.environ.get("EXCHANGE_BIND", "0.0.0.0")
HOST = os.environ.get("EXCHANGE_HOST", "localhost")
PORT = int(os.environ.get("EXCHANGE_PORT", "8765"))

# Require team tokens at handshake (hosted/AWS deployments). Local play
# defaults to open access. Tokens are issued by the registration API and
# verified against TOKENS_PATH — see shared/auth.py and docs/AWS_DEPLOY.md.
AUTH_REQUIRED = os.environ.get("AUTH_REQUIRED", "false").lower() in ("true", "1", "yes")
# Hosted arenas run 24/7 so students can practise between classes — reopen the
# session automatically on startup (nightly unattended-upgrades bounce the
# service). Local play keeps the teacher's explicit START.
SESSION_AUTOOPEN = os.environ.get("SESSION_AUTOOPEN", "false").lower() in ("true", "1", "yes")

# List BTC-USD / ETH-USD alongside the equities (plugins/securities/crypto.py).
# Off by default so the equity-only courses see no change; the Real-Time
# Intelligent Systems week-5 lab turns it on for both venues and both brokers.
CRYPTO_ENABLED = os.environ.get("CRYPTO_SECURITIES", "false").lower() in ("true", "1", "yes")
# List the M9 commodity futures (CL/GC/NG front + second month) at boot, as
# perpetual months, whatever the week (plugins/instruments/commodities.py).
# Off by default; a scenario with commodities_enabled lists them anyway.
COMMODITIES_ENABLED = os.environ.get(
    "COMMODITIES_SECURITIES", "false").lower() in ("true", "1", "yes")
FEE_RATE = float(os.environ.get("ARENA_FEE_RATE", "0.001"))
# Minimum price increment (Reg NMS Rule 612: one penny). The book snaps
# incoming prices toward the passive side. Ticks are what make queue
# priority real — with infinite granularity, pennying is free.
TICK_SIZE = float(os.environ.get("ARENA_TICK_SIZE", "0.01"))
# Self-trade prevention scope: "bot" (an order never matches ITS OWN resting
# order) or "team" (never matches ANY of its roster team's orders — full
# firm-level STP, disabling intra-team internalization).
# Self-trade-prevention scope. "team" (default) blocks a team from crossing
# its own bots — wash trading between your own seats (audit C2). "bot" only
# blocks a bot crossing itself, which permitted intra-team wash trades.
STP_SCOPE = os.environ.get("STP_SCOPE", "team").lower()

INITIAL_CASH = 100_000.0          # starting cash for every team
SNAPSHOT_INTERVAL_SEC = 0.5       # book-snapshot broadcast cadence
LEADERBOARD_INTERVAL_SEC = 2.0    # leaderboard broadcast cadence
# Open play (week 0) only: slower periodic book snapshots / leaderboard for
# student bots, to cut the hosted venue's egress. Observers, the teacher and house bots keep
# the normal cadence; graded weeks are untouched. 0 = off (default).
OPEN_PLAY_SNAPSHOT_INTERVAL_SEC = float(os.getenv("OPEN_PLAY_SNAPSHOT_INTERVAL_SEC", "0"))
OPEN_PLAY_LEADERBOARD_INTERVAL_SEC = float(os.getenv("OPEN_PLAY_LEADERBOARD_INTERVAL_SEC", "0"))
MAX_ORDER_SIZE = 500               # max shares / units per single order
SESSION_DURATION_SEC = 3600        # nominal session length (teacher may close early)

# ── Price formation ───────────────────────────────────────────────────────────
# Equity market structure, mapped onto the game:
#
#   fundamental  one shared news process per symbol, identical on every venue
#                (plugins/securities/defaults.py — deterministic in
#                (symbol, tick, FUNDAMENTAL_SEED), so no networking needed)
#   discovery    the venue's own book, read as a depth-weighted MICROPRICE:
#                imbalanced demand moves it toward the heavy side
#   impact       every fill pushes the price in the aggressor's direction
#                (see the impact engine below) — the main intraday driver
#
# How much the traded market (the microprice) outweighs the shared fundamental
# when setting fair value. High, because a real equity's price IS its market;
# the remaining fundamental weight is the common information that keeps
# fragmented venues in line, the way arbitrage and consolidated data do.
MID_BLEND_WEIGHT = float(os.environ.get("MID_BLEND_WEIGHT", "0.85"))

# Largest fair-value move allowed in ONE tick from the blend above, as a
# fraction. Real prices do not teleport: a name that moves 0.2% in a second is
# already moving fast. Shocks, calendar prints and dividends bypass this — they
# own the fair value directly through the ramp scheduler (exchange/calendar.py),
# which is how news is allowed to move a price several percent in seconds.
MAX_TICK_MOVE = float(os.environ.get("MAX_TICK_MOVE", "0.002"))

# When a book is one-sided, empty or torn, the venue keeps its PREVIOUS
# internal reference instead of falling back to a stale last trade (which is
# what used to make the mid teleport during a market maker's cancel/replace).
# A book that stays dead drifts this fraction of the way home to the
# fundamental each tick, so an abandoned symbol converges instead of freezing.
DEAD_BOOK_DECAY = float(os.environ.get("DEAD_BOOK_DECAY", "0.05"))

# ── Price Impact Engine ───────────────────────────────────────────────────────
IMPACT_COEFFICIENT    = 0.0001  # base impact per dollar notional
IMPACT_MODEL          = "sqrt"  # "linear" | "sqrt"  (sqrt is more realistic)
PERMANENT_FRACTION    = 0.30    # fraction of impact that permanently shifts fair value
MEAN_REVERSION_SPEED  = 0.10    # fraction of temp impact that decays per tick

# ── Circuit Breakers (Level 4) ────────────────────────────────────────────────
# Disabled by default so shocks don't freeze the game. Set CIRCUIT_BREAKERS=true to enable.
CIRCUIT_BREAKERS_ENABLED = os.environ.get("CIRCUIT_BREAKERS", "false").lower() in ("true", "1", "yes")
VELOCITY_WINDOW_SEC   = 60      # lookback window for velocity check (seconds)
VELOCITY_HALT_PCT     = 0.05    # halt if price moves 5% in VELOCITY_WINDOW_SEC
SESSION_HALT_PCT      = 0.25    # halt if price moves 25% from session open
# LULD price band: limit prices further than this from the venue mark are
# rejected at entry (the erroneous-order collar every real venue runs).
# Halts stop trading AFTER a move; the band stops the fat-finger PRINT from
# happening at all. 0 disables.
LULD_BAND_PCT = float(os.environ.get("LULD_BAND_PCT", "0.10"))
# Short-sale rule (Rule 201): tripped when a symbol falls this far below the
# session open; from then on shorts may only rest above the bid. 0 disables.
SSR_TRIGGER_PCT = float(os.environ.get("SSR_TRIGGER_PCT", "0.10"))
# Borrow availability: total short interest per symbol across the whole
# market is capped at this many shares (a locate, in effect). 0 = unlimited.
SHORT_LOCATE_CAP = int(os.environ.get("SHORT_LOCATE_CAP", "2000"))
# Private borrow beyond the market pool — granted by the locate_desk upgrade.
SHORT_LOCATE_EXTRA = 0

# ── Auctions ──────────────────────────────────────────────────────────────────
# Opening auction: START enters a pre-open of this many ticks — limit orders
# rest without matching, indicative price/imbalance broadcasts every tick,
# then one volume-maximizing cross opens the market. 0 = open directly
# (the historical behavior; local tests and quick demos want this).
OPENING_AUCTION_TICKS = int(os.environ.get("OPENING_AUCTION_TICKS", "0"))
# Closing auction: the first close request freezes continuous matching for
# this many ticks (orders rest into the closing book), then one cross prints
# the official close and the session ends.
CLOSING_AUCTION = os.environ.get("CLOSING_AUCTION", "false").lower() in ("true", "1", "yes")
CLOSING_AUCTION_TICKS = int(os.environ.get("CLOSING_AUCTION_TICKS", "5"))
HALT_DURATION_SEC     = 300     # default halt duration (5 minutes)
MARKET_WIDE_L1_PCT    = -0.07   # market-wide Level 1 breaker (-7%)
MARKET_WIDE_L2_PCT    = -0.13   # market-wide Level 2 breaker (-13%)

# ── Margin facility ────────────────────────────────────────────────────────────
# Market makers (role=broker) may borrow against their long inventory:
#   buying power = cash + MARGIN_HAIRCUT × long inventory market value
# Borrowed cash (negative balance) pays interest every tick, and short
# positions pay a stock-borrow fee every tick — realistic financing costs
# that punish bad inventory management without killing the market.
MARGIN_ENABLED       = os.environ.get("MARGIN", "true").lower() in ("true", "1", "yes")
MARGIN_HAIRCUT       = float(os.environ.get("MARGIN_HAIRCUT", "0.5"))
MARGIN_RATE_PER_TICK = float(os.environ.get("MARGIN_RATE_PER_TICK", "0.00002"))   # on borrowed cash
BORROW_FEE_PER_TICK  = float(os.environ.get("BORROW_FEE_PER_TICK", "0.00001"))    # on short notional

# ── Position limits & liquidation ──────────────────────────────────────────────
# Per-symbol absolute position cap enforced at order entry (0 = unlimited).
POSITION_LIMIT_SHARES = int(os.environ.get("POSITION_LIMIT_SHARES", "1000"))
# If a team's conservatively-marked net worth falls below
# MAINTENANCE_FRACTION × starting capital, the exchange force-flattens all
# positions at market (with a penalty spread) and bars further trading.
LIQUIDATION_ENABLED  = os.environ.get("LIQUIDATION", "true").lower() in ("true", "1", "yes")
MAINTENANCE_FRACTION = float(os.environ.get("MAINTENANCE_FRACTION", "0.10"))
LIQUIDATION_PENALTY  = float(os.environ.get("LIQUIDATION_PENALTY", "0.01"))   # 1% through the mark
# How long the `risk_shield` upgrade's one-time waiver holds the maintenance
# check off after it fires (≈1 minute at the default half-second tick). Without
# a grace window the waiver would buy exactly one tick: the next check finds
# the same book, and the policy is already spent.
RISK_SHIELD_GRACE_TICKS = int(os.environ.get("RISK_SHIELD_GRACE_TICKS", "120"))

# ── House bots (the venue's own liquidity and flow) ───────────────────────────
# The house market maker and the background flow bots are FURNITURE, not
# competitors: their P&L is play money and the class depends on them being
# able to quote two-sided all week. A multi-day "open play" session charges
# them BORROW_FEE_PER_TICK on a short book every tick, so the reference MM
# eventually trips the maintenance check, gets liquidated, and the book goes
# one-sided for everyone (observed twice on the hosted arena, ~30 h after
# each start). House ids are therefore exempt from:
#   * the maintenance/margin liquidation check (a warning is logged instead)
#   * the per-tick order/cancel message quota, which a 10-symbol two-sided
#     ladder blows through on every requote (HOUSE_ORDER_QUOTA_PER_TICK)
#
# SECURITY: this list comes from the ENVIRONMENT ONLY — never from the roster,
# never from registration, never from anything a student can write. A student
# cannot become a house bot by naming their team, because with
# AUTH_REQUIRED=true the team id they may claim is bound to their token.
def house_team_ids_from_env(env: "os._Environ | dict[str, str] | None" = None
                            ) -> tuple[str, ...]:
    """Parse HOUSE_TEAM_IDS (+ the LIQUIDATION_EXEMPT alias) into ids.

    Comma-separated, whitespace-tolerant, duplicate- and blank-free, order
    preserved. `LIQUIDATION_EXEMPT` is accepted as an additive alias so a
    deployment that only wants the liquidation exemption can say so.
    """
    src = os.environ if env is None else env
    raw = ",".join(filter(None, (
        src.get("HOUSE_TEAM_IDS", "house_bots_broker"),
        src.get("LIQUIDATION_EXEMPT", ""),
    )))
    return tuple(dict.fromkeys(
        part.strip() for part in raw.split(",") if part.strip()))


HOUSE_TEAM_IDS: tuple[str, ...] = house_team_ids_from_env()
# Order/cancel messages per tick for a house bot (0 = unmetered). A two-sided
# QUOTE_LEVELS=3 ladder is 12 messages per symbol per requote, so ten symbols
# need far more than the ORDER_QUOTA_PER_TICK=20 a student team gets.
HOUSE_ORDER_QUOTA_PER_TICK = float(
    os.environ.get("HOUSE_ORDER_QUOTA_PER_TICK", "200"))


def is_house_bot(team_id: str | None) -> bool:
    """True when `team_id` is one of the venue-operated bots (env list only)."""
    return bool(team_id) and team_id in HOUSE_TEAM_IDS


# Per-symbol position cap for a HOUSE bot (Dec 2026). On Nov 13 the house MM
# opened the graded block at the student cap (1,000 shares long in nearly
# every symbol, carried over from earlier blocks and open play), got 6,699
# POSITION_LIMIT rejects and quoted one side for the hour. House ids
# (HOUSE_TEAM_IDS, environment only) are therefore exempt from the student
# cap like they are from liquidation:
#   0  (default) = no cap for house bots
#   N  > 0       = a house-only cap of N shares
#   -1           = the pre-Dec rule: house bots get the student cap
HOUSE_POSITION_LIMIT_SHARES = int(
    os.environ.get("HOUSE_POSITION_LIMIT_SHARES", "0"))

# Flatten the house market maker's inventory when a GRADED week is set
# (set_week N>0: the season clock does it at the pre-open of every block), so
# every block opens with a flat, two-sided house book. The inventory is closed
# against the venue at the reference price: no trade, no fee, no market
# impact, nothing on any student's book. Default false (pre-Dec behaviour).
# Only house ids whose role is "broker" are flattened (the flow bots keep
# their books); the teacher command `flatten_house` does the same on demand.
HOUSE_FLATTEN_AT_WEEK_START = os.environ.get(
    "HOUSE_FLATTEN_AT_WEEK_START", "false").lower() in ("true", "1", "yes")

# ── Earned leverage & margin tiers (opt-in) ──────────────────────────────────
# When LEVERAGE_ENABLED, a team's buying power is governed by its EQUITY and a
# per-level leverage multiple, instead of the flat share cap + cash-only
# buying-power test. Higher unlock levels earn more leverage. Everything here
# is INERT while the flag is False — the pre-trade path and the maintenance
# loop keep their existing behaviour exactly, so the game plays as before.
LEVERAGE_ENABLED = os.environ.get("LEVERAGE_ENABLED", "false").lower() in ("true", "1", "yes")

_DEFAULT_LEVERAGE_BY_LEVEL: dict[int, float] = {1: 1.0, 2: 1.0, 3: 1.5, 4: 2.0, 5: 3.0, 6: 4.0}


def _parse_leverage_by_level(raw: str | None) -> dict[int, float]:
    """Parse "1:1.0,2:1.0,3:1.5,..." from the env, else the default table."""
    if not raw:
        return dict(_DEFAULT_LEVERAGE_BY_LEVEL)
    out: dict[int, float] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            lvl, mult = part.split(":")
            out[int(lvl)] = float(mult)
        except (ValueError, TypeError):
            continue
    return out or dict(_DEFAULT_LEVERAGE_BY_LEVEL)


LEVERAGE_BY_LEVEL = _parse_leverage_by_level(os.environ.get("LEVERAGE_BY_LEVEL"))
# Below this equity/gross ratio a team gets a one-shot margin-call warning.
MARGIN_CALL_RATIO = float(os.environ.get("MARGIN_CALL_RATIO", "0.25"))
# Below this equity/gross ratio the team is force-liquidated (leverage regime).
MAINTENANCE_MARGIN = float(os.environ.get("MAINTENANCE_MARGIN", "0.20"))


def leverage_for(level: int) -> float:
    """Max gross-notional-to-equity multiple for a team at this unlock level."""
    return LEVERAGE_BY_LEVEL.get(level, 1.0)


# ── Conservative marking ────────────────────────────────────────────────────────
# Mark longs at best bid and shorts at best ask (when a book exists) for net
# worth and liquidation checks — the way real risk systems mark.
CONSERVATIVE_MARKS = os.environ.get("CONSERVATIVE_MARKS", "true").lower() in ("true", "1", "yes")

# ── Disconnect handling ──────────────────────────────────────────────────────
# When a participant's socket closes, pull every order it still has resting
# off every book. Real venues do exactly this (a market maker's session drop
# cancels its quotes) and without it a dead process leaves a bit-identical
# two-sided book behind forever, so an abandoned market looks healthy and
# students debug a phantom. Cancelling is NOT a fill: portfolios, cash, P&L
# and season state are untouched. Observers and the teacher own no orders and
# are never swept. Set false to keep orders resting across a disconnect.
CANCEL_ON_DISCONNECT = os.environ.get(
    "CANCEL_ON_DISCONNECT", "true").lower() in ("true", "1", "yes")

# ── Session recording ───────────────────────────────────────────────────────────
# Record every broadcast message to sessions/session_<ts>.jsonl between
# SESSION_OPEN and SESSION_CLOSED. Replay with scripts/replay_session.py.
RECORD_SESSIONS = os.environ.get("RECORD_SESSIONS", "true").lower() in ("true", "1", "yes")
SESSIONS_DIR    = os.environ.get("SESSIONS_DIR", "sessions")
# How many recent fills the server keeps in memory. Cumulative counters
# (trade_count, part_stats) are never trimmed, so trimming the log only
# affects the "recent trades" view, not the leaderboard.
TRADE_LOG_MAXLEN = int(os.environ.get("TRADE_LOG_MAXLEN", "20000"))
# Hard ceiling on ONE session recording, in megabytes. A long hosted session
# (or a runaway broadcast loop) would otherwise fill the disk; at the cap the
# exchange stops writing, logs once at WARNING, and keeps trading. The file
# already written stays on disk and replays fine.
RECORD_MAX_MB = float(os.environ.get("RECORD_MAX_MB", "512"))
# Record every GRADED LIVE BLOCK to its own file, independently of
# RECORD_SESSIONS. The hosted venue runs one always-open week-0 session for
# days at a time (SESSION_AUTOOPEN), so the open/close-tied recording above is
# either off or one enormous file. The teacher's `set_week` to a week > 0 is
# the real start of Friday's graded block: it rolls a fresh
# sessions/session_weekNN_<ts>.jsonl, and `set_week 0` closes it. That tape is
# what scripts/live_readiness.py grades, so it stays on even when open play is
# not being recorded.
RECORD_WEEKS = os.environ.get("RECORD_WEEKS", "true").lower() in ("true", "1", "yes")

# ── Per-team capital allocation ───────────────────────────────────────────────
# Teams created with scripts/create_team.py choose how to invest their budget
# across exchange / broker / trader seats. Allocations are stored in the
# roster (teacher/teams.json) under each team's "capital" map. Bots listed
# there start with their allocated capital instead of INITIAL_CASH.
ROSTER_PATH = os.environ.get(
    "ROSTER_PATH",
    os.path.join(os.path.dirname(__file__), "..", "teacher", "teams.json"),
)

_roster_cache: dict = {"key": None, "data": {}}


def _read_roster() -> dict:
    """Parse the roster file, or {} if it is missing/unreadable.

    Cached on the file's (mtime, size): the dashboard writes the roster while
    the exchange runs (registrations, upgrade purchases) and the exchange must
    see those edits without a restart, but re-reading on EVERY call made
    team-scoped STP (config.team_of, called per matched price level) do a file
    read per level. The mtime key gives both: fresh on write, cheap otherwise.
    """
    import json
    try:
        st = os.stat(ROSTER_PATH)
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        _roster_cache["key"] = None
        _roster_cache["data"] = {}
        return {}
    if key == _roster_cache["key"]:
        return _roster_cache["data"]
    try:
        with open(ROSTER_PATH) as f:
            roster = json.load(f)
        data = roster if isinstance(roster, dict) else {}
    except (OSError, ValueError):
        data = {}
    _roster_cache["key"] = key
    _roster_cache["data"] = data
    return data


# What fraction of a bot's allocation a STUDENT venue funds. The roster
# capital is real money exactly once — at the primary. Before this rule,
# every venue granted the full allocation, so connecting to N venues minted
# N× capital (audit finding R2). A quarter is a margin deposit: enough to
# quote and settle on a secondary venue, not a second fortune.
SECONDARY_VENUE_CASH_FRACTION = float(
    os.environ.get("SECONDARY_VENUE_CASH_FRACTION", "0.25"))


def venue_cash_fraction() -> float:
    """1.0 on the primary venue, SECONDARY_VENUE_CASH_FRACTION on a venue
    whose port belongs to a roster team (a student-licensed venue)."""
    for team_cfg in _read_roster().values():
        try:
            if int(team_cfg.get("exchange_port") or 0) == PORT:
                return SECONDARY_VENUE_CASH_FRACTION
        except (TypeError, ValueError):
            continue
    return 1.0


def funded_cash_for(team_id: str) -> float:
    """The cash THIS venue actually funds the bot with at first connect."""
    return starting_cash_for(team_id) * venue_cash_fraction()


def is_primary_venue() -> bool:
    """True on the primary (teacher-run) venue.

    Primary-only activities — capital funding at 100%, and the primary
    market (IPOs) — key off this. A student-licensed venue running the
    same week scenario must not mint the same deal a second time.
    """
    return venue_cash_fraction() >= 1.0


# Credit a STUDENT venue's net fee income (taker fee minus maker rebate, per
# trade) to the owning team's `exchange` node, so a licensed venue's revenue
# counts in that team's net worth and season score. Default OFF: with the
# flag off the venue's revenue stays display-only, exactly as before. Has no
# effect on the primary (house) venue, which has no owner.
VENUE_REVENUE_TO_OWNER = os.environ.get(
    "VENUE_REVENUE_TO_OWNER", "false").lower() in ("true", "1", "yes")


def venue_owner_node(port: int | None = None) -> str | None:
    """The roster `exchange` node id of the team that owns the venue on
    `port` (default: this process's PORT), or None on the primary venue /
    a port no roster team owns / an owner entry with no exchange node."""
    target = PORT if port is None else int(port)
    for team_cfg in _read_roster().values():
        if not isinstance(team_cfg, dict):
            continue
        try:
            if int(team_cfg.get("exchange_port") or 0) != target:
                continue
        except (TypeError, ValueError):
            continue
        node = team_cfg.get("exchange")
        return str(node) if node else None
    return None


def starting_cash_for(team_id: str) -> float:
    """Return the capital allocated to this bot in the roster, or INITIAL_CASH."""
    for team_cfg in _read_roster().values():
        cap = team_cfg.get("capital") or {}
        if team_id in cap:
            try:
                return float(cap[team_id])
            except (TypeError, ValueError):
                break
    return INITIAL_CASH


def starting_shares_for_bot(bot_id: str) -> int:
    """Per-symbol starting-share grant for one bot, DIVIDED across its team's
    seats (audit H1). The old grant was STARTING_SHARES_PER_SYMBOL per bot, so
    a 7-seat team started with 7x the free inventory of a 1-seat team; now a
    team's total is ~STARTING_SHARES_PER_SYMBOL per symbol however many seats
    it bought. A bot with no roster team (local play) gets the full amount.
    """
    n = STARTING_SHARES_PER_SYMBOL
    if n <= 0:
        return 0
    for cfg in _read_roster().values():
        if bot_id in roster_shape.bot_ids_of(cfg) \
                or bot_id in (cfg.get("capital") or {}):
            seats = len(roster_shape.bot_ids_of(cfg, include_exchange=False)) or 1
            return n // seats
    return n


def role_for_bot(bot_id: str) -> str | None:
    """The declared seat role of a bot id across the roster, or None if the
    bot is not a declared seat anywhere (audit H7 — role must come from the
    roster, not the handshake)."""
    for cfg in _read_roster().values():
        role = roster_shape.role_of(cfg, bot_id)
        if role is not None:
            return role
    return None


def team_of(bot_id: str) -> str | None:
    """Team name owning this bot id, via the roster.

    The `capital` map counts here, unlike in `shared.roster.bot_ids_of`: an
    allocation is proof of ownership even when the seat is not declared, and
    resolving OWNERSHIP too generously only ever costs a team its own upgrades.
    Role is never inferred from it — see shared/roster.py.
    """
    for name, cfg in _read_roster().items():
        if bot_id in roster_shape.bot_ids_of(cfg) \
                or bot_id in (cfg.get("capital") or {}):
            return name
    return None


def upgrades_for(bot_id: str) -> dict:
    """The owning team's purchased upgrades: {"fee_tier": true, ...}."""
    team = team_of(bot_id)
    if team is None:
        return {}
    ups = _read_roster().get(team, {}).get("upgrades") or {}
    return ups if isinstance(ups, dict) else {}


# ── Purchasable upgrades (the engine-side effect table) ───────────────────────
# Prices and shop copy live in teacher/registration.py (the economy owns
# those); the engine owns what each upgrade DOES. The key list here is the
# single source of truth for both.
#
# Each tunable maps to its config attribute, the upgrades that improve it, and
# which direction "better" is — so an upgrade can never make a team worse off
# than the base configuration.
UPGRADE_EFFECTS: dict[str, dict] = {
    "position_limit": {
        "attr": "POSITION_LIMIT_SHARES",
        "by_upgrade": {"position_limit": 2000},
        "lower_is_better": False,
    },
    "margin_haircut": {
        "attr": "MARGIN_HAIRCUT",
        "by_upgrade": {"margin_plus": 0.65},
        "lower_is_better": False,
    },
    "margin_rate": {
        "attr": "MARGIN_RATE_PER_TICK",
        # A financing discount: cheaper carry on borrowed cash.
        "by_upgrade": {"margin_plus": 0.000014},
        "lower_is_better": True,
    },
    "locate_extra": {
        "attr": "SHORT_LOCATE_EXTRA",
        # A securities-lending relationship: private borrow beyond the pool.
        "by_upgrade": {"locate_desk": 2000},
        "lower_is_better": False,
    },
    "taker_fee": {
        "attr": "TAKER_FEE_RATE",
        "by_upgrade": {"fee_tier": 0.0012},
        "lower_is_better": True,
    },
    "maker_rebate": {
        "attr": "MAKER_REBATE_RATE",
        "by_upgrade": {"fee_tier": 0.0012},
        "lower_is_better": False,
    },
    "order_quota": {
        "attr": "ORDER_QUOTA_PER_TICK",
        # Doubling is applied relative to the base quota, so a week that
        # tightens the quota still leaves the upgrade worth twice as much.
        "by_upgrade": {"order_quota": None},
        "multiplier": {"order_quota": 2.0},
        "lower_is_better": False,
    },
    "latency_ms": {
        "attr": "LATENCY_MS_DEFAULT",
        "by_upgrade": {"colocation": None},
        "from_attr": {"colocation": "LATENCY_MS_COLOCATED"},
        "lower_is_better": True,
    },
}


# Optional: make fee_tier a RELATIVE discount on this venue's own schedule
# instead of the fixed 12 bp above. Unset (the default) keeps the fixed rate.
# A venue with punitive fees sets it so that the upgrade cannot buy its way
# out of them: FEE_TIER_DISCOUNT=0.25 → taker fee x0.75, and a maker fee
# (negative rebate) is cut by 25% too, a positive rebate raised by 25%.
def _fee_tier_discount() -> float | None:
    raw = os.environ.get("FEE_TIER_DISCOUNT", "").strip()
    if not raw:
        return None
    try:
        d = float(raw)
    except ValueError:
        return None
    return d if 0.0 < d < 1.0 else None


FEE_TIER_DISCOUNT = _fee_tier_discount()


def config_for_team(bot_id: str, key: str):
    """Resolve a tunable for one bot: base config value, then upgrades.

    The base value already reflects any week-scenario override, because
    scenarios write straight onto these module globals (exchange/scenario.py).
    Upgrades are looked up per call so a mid-session purchase takes effect
    immediately.
    """
    spec = UPGRADE_EFFECTS.get(key)
    if spec is None:
        raise KeyError(f"Unknown per-team tunable: {key!r}")
    if key in ("taker_fee", "maker_rebate"):
        # The venue's own schedule is the base for both fee tunables, so a
        # live roster edit reaches settlement (throttled — see
        # refresh_venue_fees).
        refresh_venue_fees()
    base = globals()[spec["attr"]]
    value = base
    owned = upgrades_for(bot_id)
    lower_is_better = bool(spec.get("lower_is_better"))

    for upgrade_key, fixed in spec["by_upgrade"].items():
        if not owned.get(upgrade_key):
            continue
        if (upgrade_key == "fee_tier" and FEE_TIER_DISCOUNT is not None
                and key in ("taker_fee", "maker_rebate")):
            d = FEE_TIER_DISCOUNT
            candidate = base * (1 - d) if key == "taker_fee" else base + abs(base) * d
        elif fixed is not None:
            candidate = fixed
        elif upgrade_key in (spec.get("multiplier") or {}):
            # Relative effect (e.g. "double the quota"), so a week that
            # tightens the base still leaves the upgrade proportionally worth it.
            candidate = base * spec["multiplier"][upgrade_key]
        elif upgrade_key in (spec.get("from_attr") or {}):
            candidate = globals()[spec["from_attr"][upgrade_key]]
        else:
            continue
        # Upgrades only ever help: keep whichever value favours the team.
        value = min(value, candidate) if lower_is_better else max(value, candidate)
    return value

# ── Season ────────────────────────────────────────────────────────────────────
# The season is the 10-week meta-game: portfolios and equity history persist
# across sessions (see exchange/persistence.py) and rank is risk-adjusted
# (exchange/scoring.py). All of it is inert until a week scenario is loaded
# via SCENARIO_PATH or GAME_WEEK, so local play is unaffected.
#
# How often (in ticks) to append an equity snapshot per team while a session
# is open. Snapshots are the input to season scoring, so this sets the
# resolution of the vol and drawdown numbers.
SEASON_SNAPSHOT_TICKS = int(os.environ.get("SEASON_SNAPSHOT_TICKS", "60"))

# Whether the exchange reads and writes the season file (data/season.json).
# Read and write are deliberately asymmetric — see ExchangeServer.season_loads
# and .season_persists:
#   "auto"  (default) — WRITE only when a week is configured (GAME_WEEK /
#           SCENARIO_PATH / set_week), but always READ an existing season file
#           at startup, whatever the week. The hosted venue boots parked in
#           open play (week 0) and only switches into the graded week on
#           Friday; a boot that skipped the read would overwrite every earlier
#           week at the block's first checkpoint. Plain local play is still
#           ephemeral: with no season file there is nothing to read, and open
#           play writes nothing.
#   "true"  — always persist, even in open play (read and write).
#   "false" — never persist: neither read nor written (the simulator sets
#           this, see sim/arena.py).
# Independently of this switch, open play (week 0) NEVER contributes equity
# snapshots to the season score — see ExchangeServer.snapshot_equity().
SEASON_PERSIST = os.environ.get("SEASON_PERSIST", "auto").lower()

# ── Market calendar & shock ramps ─────────────────────────────────────────────
# Events come from the week scenario file (see exchange/calendar.py). They are
# ANNOUNCED this many ticks ahead — timing is public, direction never is.
CALENDAR_ANNOUNCE_LEAD = int(os.environ.get("CALENDAR_ANNOUNCE_LEAD", "120"))
# Real news moves a price over seconds to minutes, with an overshoot that
# fades. Every price event (calendar or teacher-injected) walks to
# SHOCK_OVERSHOOT × move over SHOCK_RAMP_TICKS, then settles to the move over
# half as many ticks again. Set SHOCK_RAMP_TICKS=1 for the old instant step.
SHOCK_RAMP_TICKS = int(os.environ.get("SHOCK_RAMP_TICKS", "15"))
SHOCK_OVERSHOOT  = float(os.environ.get("SHOCK_OVERSHOOT", "1.3"))
# Seed for a week file's flash series (the {"kind": "flash", "every": N}
# form — exchange/calendar.py). Empty (default) = drawn from the global RNG
# when the week loads: reproducible in the seeded simulator, unknowable live.
# Only consulted when a week actually schedules flashes.
FLASH_SEED = os.environ.get("FLASH_SEED", "")
# Seed for a week file's news tape (the "headlines" spec — exchange/calendar.py
# expand_headline_series, week 10 finale). Same rules as FLASH_SEED: salted by
# PORT so every venue prints its own tape; empty = the global RNG at load.
# On the box it comes from a root-only systemd drop-in, never from a file
# students can read. Only consulted when a week actually has headlines.
HEADLINE_SEED = os.environ.get("HEADLINE_SEED", "")
# A flash is skipped on a symbol whose move over the velocity window plus the
# flash itself would reach this fraction of VELOCITY_HALT_PCT (circuit
# breakers on), so a flash can never be the thing that halts a name.
FLASH_VELOCITY_HEADROOM = float(os.environ.get("FLASH_VELOCITY_HEADROOM", "0.6"))

# ── Interest on idle cash ─────────────────────────────────────────────────────
# Positive balances earn this per tick in the carry pass — the hurdle rate a
# strategy has to beat before "just hold cash" is the wrong answer. Kept well
# below MARGIN_RATE_PER_TICK so borrowing is never free money.
# 0.000002/tick ≈ 0.7% over a 3600-tick session.
CASH_INTEREST_PER_TICK = float(os.environ.get("CASH_INTEREST_PER_TICK", "0.000002"))
# CARRY_NETTING (default true, Dec 2026): per tick a seat earns interest on
# its POSITIVE cash AND pays the carry it owes (stock-borrow fee on shorts,
# margin interest on negative cash), the two netted into one cash move.
# false = the pre-Dec rule: a seat that owes ANY carry in a tick earns no
# interest at all that tick (a short with idle cash forfeited its interest).
# Kept reachable for the golden regression runs and as the rollback switch.
CARRY_NETTING = os.environ.get("CARRY_NETTING", "true").lower() in (
    "true", "1", "yes")

# ── Message quotas (Level 5 / week 7) ─────────────────────────────────────────
# Per-team token bucket on order and cancel messages, refilled every tick.
# The default is deliberately generous — a two-sided quote across ten symbols
# is 20 messages — so quotas do not bite until a week scenario tightens
# `order_quota`. 0 disables metering entirely.
ORDER_QUOTA_PER_TICK = float(os.environ.get("ORDER_QUOTA_PER_TICK", "20"))
# Burst allowance = quota × this. Market makers legitimately fire one order
# per symbol per requote, so the burst has to cover a full refresh.
ORDER_QUOTA_BURST_MULTIPLE = float(os.environ.get("ORDER_QUOTA_BURST_MULTIPLE", "3"))

# ── Cancellation fees (week 7) ────────────────────────────────────────────────
# Charged per cancelled order, and optionally per resting share pulled, when
# the week's `cancellation_fees` flag is on. Teaches quote-lifetime
# management: cancel/replace every tick stops being free.
CANCEL_FEE_PER_ORDER = float(os.environ.get("CANCEL_FEE_PER_ORDER", "0.05"))
CANCEL_FEE_PER_SHARE = float(os.environ.get("CANCEL_FEE_PER_SHARE", "0.0"))

# ── Reaction-latency measurement (HFT course variant) ─────────────────────────
# The exchange stamps the wall-clock time of every book snapshot it broadcasts
# per symbol, then measures the elapsed time to each bot's next accepted order
# on that symbol — its server-side, unfakeable REACTION LATENCY. Rolling
# per-bot p50/p99 (microseconds) ride along in the leaderboard's `participants`
# rows and surface on the dashboard's exchange detail card. Cheap, but gated so
# it can be switched off entirely on branches/courses that don't want it.
LATENCY_STATS_ENABLED = os.environ.get("LATENCY_STATS", "true").lower() in ("true", "1", "yes")
# How many recent reaction-latency samples to retain per bot for the percentiles.
# Needs to be deep enough that the p99.9 tail is meaningful (~1000+ samples);
# 2000 keeps a stable tail without much memory (a few KB per bot).
LATENCY_SAMPLE_MAXLEN = int(os.environ.get("LATENCY_SAMPLE_MAXLEN", "2000"))

# Queue feedback: when on, the exchange tells a bot its FIFO queue standing —
# queue_ahead/level_qty on the OrderAck, and a QueueUpdate push (owner-only)
# when a fill or cancel ahead of it moves it. Turn OFF for the "opaque queue"
# capstone, where students must estimate position from the trade/cancel tape.
QUEUE_FEEDBACK_ENABLED = os.environ.get("QUEUE_FEEDBACK", "true").lower() in ("true", "1", "yes")

# Queue depth-ladder feed for the dashboard QUEUE tab: per-order blocks per
# price level, OBSERVER/TEACHER ONLY (reveals per-team resting size). Independent
# of QUEUE_FEEDBACK (the teacher always sees the true ladder, even in the opaque
# capstone). Bounded by LADDER_DEPTH price levels and LADDER_MAX_BLOCKS per level.
LADDER_SNAPSHOT_ENABLED = os.environ.get("LADDER_SNAPSHOT", "true").lower() in ("true", "1", "yes")
LADDER_DEPTH = int(os.environ.get("LADDER_DEPTH", "6"))
LADDER_MAX_BLOCKS = int(os.environ.get("LADDER_MAX_BLOCKS", "25"))

# Markouts / adverse selection: after a PASSIVE (maker) fill, how did the mark
# move against the maker over the next 100ms / 1s / 5s? Negative markout = the
# maker got picked off ("my fastest fills are my worst fills"). Attributed to
# the maker only. Horizons are fixed at 100ms/1s/5s (the standard teaching set).
MARKOUT_ENABLED = os.environ.get("MARKOUT", "true").lower() in ("true", "1", "yes")

# M6: optional explicit latency penalty so "P&L net of the latency you spent"
# is visible even in a scenario where latency does not naturally bite.
#   net_score = mm_score - LATENCY_PENALTY_PER_MS * p99_latency_ms
# Default 0.0 (OFF) — a game-balance knob for the instructor to tune per
# scenario. When 0, net_score is not emitted (no silent balance change).
LATENCY_PENALTY_PER_MS = float(os.environ.get("LATENCY_PENALTY_PER_MS", "0.0"))

# ── Latency tiers (week 7) ────────────────────────────────────────────────────
# When the week's `latency_enabled` flag is on, the exchange delays each
# team's OUTBOUND messages by its tier. Observers and the teacher are never
# delayed. Colocation (shop upgrade) cuts the delay to LATENCY_MS_COLOCATED.
LATENCY_MS_DEFAULT   = float(os.environ.get("LATENCY_MS_DEFAULT", "200"))
LATENCY_MS_COLOCATED = float(os.environ.get("LATENCY_MS_COLOCATED", "20"))

# ── Index futures (week 9) ────────────────────────────────────────────────────
# Symbols the exchange settles as CASH-SETTLED FUTURES rather than as shares:
#   * a fill posts margin instead of paying the notional
#   * open positions are marked to the index and settled in cash every
#     FUTURES_SETTLE_TICKS ticks (the "daily" variation margin call)
#   * no starting-share grant, no dividends, no stock-borrow fee on shorts
# Tradeable only when the week's `futures_enabled` flag is on.
FUTURES: set[str] = {
    s.strip() for s in os.environ.get("FUTURES", "ARENA10").split(",") if s.strip()
}
# Initial margin per contract, each side. Symmetric: a short contract carries
# the same requirement as a long one.
FUTURES_MARGIN_PER_CONTRACT = float(
    os.environ.get("FUTURES_MARGIN_PER_CONTRACT", "40"))
# Ticks between variation-margin settlements ("daily" mark).
FUTURES_SETTLE_TICKS = int(os.environ.get("FUTURES_SETTLE_TICKS", "300"))


# How much a future's OWN book influences its mark. Zero by default: a
# cash-settled future is marked against its index, so its book may trade at a
# basis (an arbitrage for students to find) without moving the settlement
# price. Contrast MID_BLEND_WEIGHT above, which is high for cash equities
# because those genuinely have no reference outside the market.
FUTURES_MID_BLEND_WEIGHT = float(os.environ.get("FUTURES_MID_BLEND_WEIGHT", "0.0"))


def is_future(symbol: str) -> bool:
    """True if this symbol settles as a cash-settled future."""
    return symbol in FUTURES


CRYPTO_SYMBOLS: frozenset[str] = frozenset({"BTC-USD", "ETH-USD"})


def is_crypto(symbol: str) -> bool:
    """True for the opt-in crypto pairs (plugins/securities/crypto.py)."""
    return symbol in CRYPTO_SYMBOLS


def grants_starting_shares(symbol: str) -> bool:
    """Does SESSION_OPEN hand every participant STARTING_SHARES of this symbol?

    Equities: yes. Futures: no — they are contracts, not shares. Crypto: no —
    20 BTC is $1.6M against a $100k starting balance, so a grant would dwarf
    the cash and make every bot a whale; coins are bought, not issued.
    """
    return not (is_future(symbol) or is_crypto(symbol))


# ── Multi-asset (docs/MULTI_ASSET_IMPLEMENTATION.md) ─────────────────────────
# The exchange itself no longer branches on is_future / grants_starting_shares:
# it asks each symbol's InstrumentSpec (exchange/instruments.py). The globals
# above stay as the inputs the specs read — FUTURES names extra futures,
# FUTURES_MARGIN_PER_CONTRACT and FUTURES_SETTLE_TICKS are the flat-margin and
# settlement defaults — so every existing env var keeps working.
#
# Ticks in one trading day on the day clock (expiries, coupons, accrual).
# Used from M10; defined now so specs can be written against it.
TICKS_PER_DAY = int(os.environ.get("TICKS_PER_DAY", "240"))
# Every score, net worth and leaderboard figure is in this currency
# (exchange/fx_ledger.py). Not an env var: changing it is a redesign.
BASE_CURRENCY = "USD"

# ── Rates (M10, docs/MULTI_ASSET_IMPLEMENTATION.md §10) ──────────────────────
# Read live; only consulted while a week has rates_enabled (or bonds are
# listed), so none of them touches the equity path.
#
# The curve's deterministic random walk (exchange/market_state.py): per-tick
# sd of the level and slope factors in bp, mean reversion per tick, and the
# clamp on the noise-driven 10Y move (bp per tick).
CURVE_WALK_BP_PER_TICK = float(os.environ.get("CURVE_WALK_BP_PER_TICK", "0.25"))
CURVE_SLOPE_BP_PER_TICK = float(os.environ.get("CURVE_SLOPE_BP_PER_TICK", "0.10"))
CURVE_WALK_REVERSION = float(os.environ.get("CURVE_WALK_REVERSION", "0.002"))
CURVE_MAX_BP_PER_TICK = float(os.environ.get("CURVE_MAX_BP_PER_TICK", "2.0"))
# A CURVE_UPDATE SessionEvent every N ticks (and on every curve event).
CURVE_PUBLISH_TICKS = int(os.environ.get("CURVE_PUBLISH_TICKS", "10"))
# Ticks a curve event (fed_decision / cpi_print) ramps in over by default.
CURVE_RAMP_TICKS = int(os.environ.get("CURVE_RAMP_TICKS", "20"))
# Weight of a bond's own book in its mark (the rest is the curve model).
# Bonds are evaluated-priced: lower than MID_BLEND_WEIGHT so the curve leads.
BOND_MID_BLEND_WEIGHT = float(os.environ.get("BOND_MID_BLEND_WEIGHT", "0.5"))
# dv01_based margin (ZN, swaps): |DV01 $/bp x qty| x this many bp of move.
DV01_MARGIN_BP = float(os.environ.get("DV01_MARGIN_BP", "100"))
# Curve-driven financing (§10.6, rates weeks only): borrowed cash pays
# zero(3M) + MARGIN_SPREAD, short notional pays zero(3M) x BORROW_FEE_FRACTION,
# idle cash earns zero(3M) - CASH_RATE_SPREAD; all annual, accrued per tick
# as rate / (252 x TICKS_PER_DAY).
MARGIN_SPREAD = float(os.environ.get("MARGIN_SPREAD", "0.015"))
BORROW_FEE_FRACTION = float(os.environ.get("BORROW_FEE_FRACTION", "0.2"))
CASH_RATE_SPREAD = float(os.environ.get("CASH_RATE_SPREAD", "0.005"))

# ── Credit derivatives (M21, docs/MULTI_ASSET_IMPLEMENTATION.md §21) ─────────
# Read live; only consulted while a week has credit_derivs_enabled.
# Ticks between a credit event and its settlement auction (§21.6).
CDS_AUCTION_DELAY_TICKS = int(os.environ.get("CDS_AUCTION_DELAY_TICKS", "20"))
# bond_vwap auctions: the final price is clamped to recovery × 100 ± this.
AUCTION_CAP_PTS = float(os.environ.get("AUCTION_CAP_PTS", "5"))
# cds_lite margin (§21.8): CS01 scan of max(CDS_SCAN_BP_MIN, CDS_SCAN_FRAC ×
# spread) bp, plus JTD_MARGIN_FRAC of a net seller's jump-to-default, plus
# CDS_MIN_PER_CONTRACT per contract.
CDS_SCAN_BP_MIN = float(os.environ.get("CDS_SCAN_BP_MIN", "25"))
CDS_SCAN_FRAC = float(os.environ.get("CDS_SCAN_FRAC", "0.5"))
JTD_MARGIN_FRAC = float(os.environ.get("JTD_MARGIN_FRAC", "0.20"))
CDS_MIN_PER_CONTRACT = float(os.environ.get("CDS_MIN_PER_CONTRACT", "25"))

# ── ETFs (M22, docs/MULTI_ASSET_IMPLEMENTATION.md §22) ───────────────────────
# Read live; only consulted while a week has etfs_enabled. A week's "etfs"
# block (strike_ticks, max_units_per_strike, arb_edge_bp) overrides them.
# Creations / redemptions strike at the next boundary (tick % N == 0).
ETF_STRIKE_TICKS = int(os.environ.get("ETF_STRIKE_TICKS", "20"))
# Creation units per authorized participant per strike (§22.3 rule 2).
ETF_MAX_UNITS_PER_STRIKE = int(os.environ.get("ETF_MAX_UNITS_PER_STRIKE", "20"))
# The house AP trades the premium only beyond band + this (bp, §22.4).
ETF_ARB_EDGE_BP = float(os.environ.get("ETF_ARB_EDGE_BP", "5"))
# House authorized participants (§22.4). ENVIRONMENT ONLY, like
# HOUSE_TEAM_IDS: an id is an AP only if it is ALSO a house bot, so neither
# the roster nor a handshake can make a student an AP (teachers grant
# student APs with `grant_ap` in firm weeks).
ETF_HOUSE_AP_IDS: tuple[str, ...] = tuple(
    t.strip() for t in os.environ.get("ETF_HOUSE_AP_IDS", "house_ap").split(",")
    if t.strip())
# House ETF flow bots told of a model-portfolio rebalance (etf_flow) by an
# owner-only ETF_FLOW event (trader/flow_bots.py:ETFFlowBot).
ETF_FLOW_BOT_IDS: tuple[str, ...] = tuple(
    t.strip() for t in os.environ.get("ETF_FLOW_BOT_IDS", "house_etf_flow").split(",")
    if t.strip())
# ── Volatility products (M23, docs/MULTI_ASSET_IMPLEMENTATION.md §23) ────────
# Read live; only consulted while a week has vol_products_enabled. A week's
# `vol_products` block overrides the first four (exchange/vol_products.py).
# ν in the VX convexity adjustment e^{−ν²T/2} (§23.2).
VOL_OF_VOL = float(os.environ.get("VOL_OF_VOL", "0.9"))
# The VX1 special opening quotation: mean ARENA_VIX over this many ticks (§23.3).
SOQ_WINDOW_TICKS = int(os.environ.get("SOQ_WINDOW_TICKS", "5"))
# vix_scan (§23.6): the two crash-plus-spike stress points add +1x / +2x this
# many decimal vol points; κ of β(T) = e^{−κT} for VX and variance swaps.
VOV_SCAN_PTS = float(os.environ.get("VOV_SCAN_PTS", "0.10"))
VIX_MEAN_REVERSION = float(os.environ.get("VIX_MEAN_REVERSION", "6.0"))
# ── Structured notes (M26, docs/MULTI_ASSET_IMPLEMENTATION.md §26) ───────────
# Read live; only consulted while a week has structured_enabled.
# Notes are repriced every N ticks (and on fills and events, §IV.7).
STRUCT_PRICE_EVERY_TICKS = max(1, int(os.environ.get("STRUCT_PRICE_EVERY_TICKS", "20")))
# Autocall Monte Carlo paths per note (antithetic pairs = half).
STRUCT_MC_PATHS = max(2, int(os.environ.get("STRUCT_MC_PATHS", "4000")))
# Holder marks carry the issuing bank's spread (§26.2): base + stress × max(0,
# 1 − capital ratio / buffer ratio), in bp.
NOTE_SPREAD_BASE_BP = float(os.environ.get("NOTE_SPREAD_BASE_BP", "80"))
NOTE_SPREAD_STRESS_BP = float(os.environ.get("NOTE_SPREAD_STRESS_BP", "400"))

# ── Funding: repo, the corridor, the house MMF (M24, §24) ───────────────────
# Read live; only consulted while a week has funding_enabled. A week's
# "funding" block overrides the scenario-level knobs.
# Repo margining cadence (§24.2 rule 4) — and at every day boundary.
REPO_MARGIN_TICKS = int(os.environ.get("REPO_MARGIN_TICKS", "20"))
# The house central bank (§24.3): it keeps the corridor's two standing
# orders on REPO_GC_ON and borrows against its own (off-venue) Treasury
# portfolio, so its tickets pledge nothing on the venue. ENVIRONMENT ONLY,
# and an id counts only if it is ALSO a house bot (HOUSE_TEAM_IDS) — no
# team can become the backstop (§24.17).
REPO_HOUSE_CB_IDS: tuple[str, ...] = tuple(
    t.strip() for t in os.environ.get("REPO_HOUSE_CB_IDS", "house_cb").split(",")
    if t.strip())
# The house money-market fund's account (§24.6): its holdings live in this
# seat (repo lent on REPO_GC_ON, T-bills, CP). Must also be a house bot.
MMF_HOUSE_ID = os.environ.get("MMF_HOUSE_ID", "house_mmf")
# MMF subscriptions / redemptions strike at the next boundary (tick % N).
MMF_STRIKE_TICKS = int(os.environ.get("MMF_STRIKE_TICKS", "20"))
# The house institutional MMF investors (the run): ids house_mmf_inv_1..N.
MMF_INVESTOR_PREFIX = os.environ.get("MMF_INVESTOR_PREFIX", "house_mmf_inv_")
# ── Hybrids (M25, docs/MULTI_ASSET_IMPLEMENTATION.md §25) ────────────────────
# Read live; only consulted while a week has hybrids_enabled.
# One TF lattice pricing of every listed convertible (base + vega ± + CS01
# columns, n = CB_TREE_STEPS) completes every CB_PRICE_EVERY_TICKS ticks,
# its backward steps spread evenly over those ticks (the §IV.7 load budget);
# between completions the mark moves with the published delta and gamma.
CB_PRICE_EVERY_TICKS = int(os.environ.get("CB_PRICE_EVERY_TICKS", "5"))
CB_TREE_STEPS = int(os.environ.get("CB_TREE_STEPS", "200"))
# Ticks between an issuer call notice and the forced conversion (§25.4).
CB_CALL_NOTICE_TICKS = int(os.environ.get("CB_CALL_NOTICE_TICKS", "120"))
# House hybrid bots (the convert-arb launch hedger and the dealer quoting
# convertibles / preferreds). ENVIRONMENT ONLY, and only honoured for ids
# that are also HOUSE_TEAM_IDS (like ETF_HOUSE_AP_IDS).
HYBRID_HOUSE_IDS: tuple[str, ...] = tuple(
    t.strip() for t in os.environ.get(
        "HYBRID_HOUSE_IDS", "house_hybrid_dealer,house_convert_arb").split(",")
    if t.strip())


# ── Starting inventory ────────────────────────────────────────────────────────
# Each connected participant receives this many shares of every listed symbol
# when the teacher fires SESSION_OPEN. Set to 0 to start with cash-only.
STARTING_SHARES_PER_SYMBOL = int(os.environ.get("STARTING_SHARES", "20"))

# ── Maker/Taker fee model (Level 3) ───────────────────────────────────────────
# The passive (resting) side of a trade MAKES liquidity and earns a rebate.
# The aggressive (crossing) side TAKES liquidity and pays the fee.
# The exchange keeps the difference. This is how real equity venues reward
# market makers: brokers quoting two-sided markets earn rebate income on
# every fill, replenishing the cash they spend holding inventory.
# Disable with MAKER_TAKER=false to fall back to the flat 50/50 fee split.
MAKER_TAKER_ENABLED = os.environ.get("MAKER_TAKER", "true").lower() in ("true", "1", "yes")
TAKER_FEE_RATE    = float(os.environ.get("TAKER_FEE_RATE", "0.0015"))   # 0.15% of notional
MAKER_REBATE_RATE = float(os.environ.get("MAKER_REBATE_RATE", "0.0010"))  # 0.10% of notional
# TODO Level 5: MAX_ORDERS_PER_MIN_PER_TEAM


# ── Per-venue fee schedules (the exchange as a competitor) ────────────────────
# An exchange-owning team picks its OWN taker fee and maker rebate — that is
# how real venues compete — within teacher-set bounds that make the choice a
# trade-off rather than a way to break the game:
#
#   * taker in [TAKER_MIN_BPS, TAKER_MAX_BPS]: below the floor a venue cannot
#     fund its own rebate; above the ceiling the flow simply goes elsewhere.
#   * rebate in [0, taker - VENUE_NET_MIN_BPS]: the venue always nets at
#     least VENUE_NET_MIN_BPS per matched trade, so it can never rebate itself
#     into bankruptcy.
#
# The schedule lives in the roster under the team's "fees" key:
#     "fees": {"taker": 0.0015, "rebate": 0.0010}
# and is matched to a running exchange by its `exchange_port`.
TAKER_MIN_BPS      = 5.0
TAKER_MAX_BPS      = 30.0
REBATE_MIN_BPS     = 0.0
VENUE_NET_MIN_BPS  = 2.0
DEFAULT_TAKER_BPS  = 15.0
DEFAULT_REBATE_BPS = 10.0
# How often the resolver may re-read the roster. Cheap enough to do on demand
# (settlement asks for the rate on every fill) while keeping a live teacher or
# portal edit visible within half a minute, with no restart.
VENUE_FEE_REFRESH_SEC = float(os.environ.get("VENUE_FEE_REFRESH_SEC", "30"))

# Explicit env vars always win over the roster: a teacher who pins a rate on
# the command line means it. Captured once, at import.
_TAKER_FEE_FROM_ENV    = "TAKER_FEE_RATE" in os.environ
_MAKER_REBATE_FROM_ENV = "MAKER_REBATE_RATE" in os.environ

_last_fee_refresh = 0.0


# Float tolerance for the fee-bound checks below (basis points).
_FEE_BPS_EPS = 1e-6


def validate_fee_bps(taker_bps: float, rebate_bps: float) -> tuple[float, float]:
    """Check a proposed schedule against the teacher bounds.

    Returns (taker_bps, rebate_bps) as floats, or raises ValueError with a
    message that is safe to show a student.
    """
    try:
        taker = float(taker_bps)
        rebate = float(rebate_bps)
    except (TypeError, ValueError):
        raise ValueError("Fees must be numbers, in basis points") from None
    if not (math.isfinite(taker) and math.isfinite(rebate)):
        raise ValueError("Fees must be numbers, in basis points")
    # The roster stores RATES (0.0006) and venue_fees_for() checks them as
    # rate * 1e4, which is not exact in binary floating point: 0.0006 * 1e4 is
    # 5.999999999999999, so a legal 6 / 4 bps schedule failed "rebate <=
    # taker - 2" and the venue silently fell back to the default schedule.
    # Every bound is compared with a tolerance far below any meaningful fee
    # (1e-6 bps), so representation noise can never reject a legal schedule.
    eps = _FEE_BPS_EPS
    if not TAKER_MIN_BPS - eps <= taker <= TAKER_MAX_BPS + eps:
        raise ValueError(
            f"Taker fee must be between {TAKER_MIN_BPS:g} and "
            f"{TAKER_MAX_BPS:g} bps (you asked for {taker:g})")
    if rebate < REBATE_MIN_BPS - eps:
        raise ValueError("Maker rebate cannot be negative")
    if rebate > taker - VENUE_NET_MIN_BPS + eps:
        raise ValueError(
            f"Maker rebate must leave the venue at least "
            f"{VENUE_NET_MIN_BPS:g} bps per trade — with a {taker:g} bps "
            f"taker fee the most you can rebate is "
            f"{taker - VENUE_NET_MIN_BPS:g} bps")
    return taker, rebate


def venue_fees_for(port: int | None = None) -> dict | None:
    """The roster fee schedule of the exchange running on `port`.

    Returns {"taker": rate, "rebate": rate} as fractions of notional, or None
    when no roster team owns that port or its entry has no valid schedule.
    An out-of-bounds roster entry is ignored rather than honoured — the
    exchange never charges a schedule the teacher's bounds forbid.
    """
    target = PORT if port is None else int(port)
    for cfg in _read_roster().values():
        own = cfg.get("exchange_port")
        if not own:
            continue
        try:
            if int(own) != target:
                continue
        except (TypeError, ValueError):
            continue
        fees = cfg.get("fees")
        if not isinstance(fees, dict):
            return None
        try:
            taker = float(fees["taker"])
            rebate = float(fees["rebate"])
            validate_fee_bps(taker * 10_000.0, rebate * 10_000.0)
        except (KeyError, TypeError, ValueError):
            return None
        return {"taker": taker, "rebate": rebate}
    return None


def resolve_venue_fees(port: int | None = None) -> dict:
    """The schedule this exchange actually charges: env → roster → default."""
    roster = venue_fees_for(port)
    taker = TAKER_FEE_RATE if _TAKER_FEE_FROM_ENV else (
        roster["taker"] if roster else DEFAULT_TAKER_BPS / 10_000.0)
    rebate = MAKER_REBATE_RATE if _MAKER_REBATE_FROM_ENV else (
        roster["rebate"] if roster else DEFAULT_REBATE_BPS / 10_000.0)
    taker_src = "env" if _TAKER_FEE_FROM_ENV else ("roster" if roster else "default")
    rebate_src = "env" if _MAKER_REBATE_FROM_ENV else ("roster" if roster else "default")
    return {"taker": taker, "rebate": rebate,
            "source": taker_src if taker_src == rebate_src
                      else f"taker:{taker_src} rebate:{rebate_src}"}


def refresh_venue_fees(force: bool = False) -> dict:
    """Re-resolve TAKER_FEE_RATE / MAKER_REBATE_RATE from the roster.

    Called on demand by `config_for_team()` (i.e. on every settled trade) but
    throttled to VENUE_FEE_REFRESH_SEC, so an exchange-owning team's live fee
    change from the portal takes effect within half a minute with no restart,
    at the cost of one file read per half minute.

    Only a valid roster schedule ever writes the globals: with no "fees" entry
    the module defaults (and anything a test or scenario has set) are left
    exactly as they are.
    """
    global TAKER_FEE_RATE, MAKER_REBATE_RATE, _last_fee_refresh
    import time as _time
    now = _time.monotonic()
    if not force and now - _last_fee_refresh < VENUE_FEE_REFRESH_SEC:
        return {"taker": TAKER_FEE_RATE, "rebate": MAKER_REBATE_RATE}
    _last_fee_refresh = now
    roster = venue_fees_for()
    if roster is None:
        return {"taker": TAKER_FEE_RATE, "rebate": MAKER_REBATE_RATE}
    if not _TAKER_FEE_FROM_ENV:
        TAKER_FEE_RATE = roster["taker"]
    if not _MAKER_REBATE_FROM_ENV:
        MAKER_REBATE_RATE = roster["rebate"]
    return {"taker": TAKER_FEE_RATE, "rebate": MAKER_REBATE_RATE}


# ── FX and multi-currency (M11, docs/MULTI_ASSET_IMPLEMENTATION.md §11) ───────
# List the FX spot pairs, crosses, the 3M EURUSD forward and the two EUR
# instruments (SX5E1, BUND10Y) at boot, whatever the week. Off by default; a
# scenario with fx_enabled lists them anyway (plugins/instruments/fx_integration.py).
FX_ENABLED = os.environ.get("FX_SECURITIES", "false").lower() in ("true", "1", "yes")
# FX_UPDATE SessionEvent cadence (rates, pair marks, triangle gauge), in ticks.
FX_PUBLISH_TICKS = int(os.environ.get("FX_PUBLISH_TICKS", "10"))
# Spot settles T + FX_SETTLE_DAYS trading days (2 = T+2) on M10's day clock;
# in open play (day clock frozen) after FX_SETTLE_DAYS × TICKS_PER_DAY ticks
# instead (exchange/fx_settlement.py).
FX_SETTLE_DAYS = int(os.environ.get("FX_SETTLE_DAYS", "2"))
# Flat continuously-compounded zero rates per currency: the curve fallback a
# forward / SX5E1 uses for a currency M10's MarketState does not carry
# (plugins/instruments/fx_integration.py:curves_for).
FX_FLAT_RATES: dict[str, float] = {
    "USD": 0.045, "EUR": 0.03, "GBP": 0.0425, "JPY": 0.005,
    "CHF": 0.01, "AUD": 0.04,
}
# UIP-style drift coupling for a central_bank event: a Δz move in a
# currency's curve adds ±k·Δz (annualised) to the fundamental drift of every
# spot pair that has it as a leg (§11.3).
FX_UIP_K = float(os.environ.get("FX_UIP_K", "2.0"))
# A cross's basis (fx_basis event) is a finite pool of mispriced flow: every
# lot an aggressor trades AGAINST the dislocation absorbs 1/capacity of what
# is left (exchange/fx_engine.py). 0 = the basis never decays.
FX_BASIS_CAPACITY_LOTS = float(os.environ.get("FX_BASIS_CAPACITY_LOTS", "40"))
# ── M12 derivatives: listed options and swaps ────────────────────────────────
# docs/MULTI_ASSET_IMPLEMENTATION.md §12. Everything here is inert unless a
# scenario enables `options_enabled` / `swaps_enabled` (both default OFF).
#
# Flat continuously-compounded rate the option and swap pricers use when no
# M10 curve is live (server.market_state.curves["USD"]); see
# exchange/options_engine.py:_rate_source.
OPTIONS_FLAT_RATE = float(os.environ.get("OPTIONS_FLAT_RATE", "0.045"))
# VOL_UPDATE cadence (ticks) and the variance-risk premium over realized vol
# that anchors a surface with no scenario `vol` override (§12.1).
VOL_PUBLISH_TICKS = int(os.environ.get("VOL_PUBLISH_TICKS", "10"))
VOL_PREMIUM = float(os.environ.get("VOL_PREMIUM", "0.20"))
# Ticks per year the realized-vol anchor annualises a per-tick σ with
# (σ_annual = σ_tick × √OPTIONS_TICKS_PER_YEAR). Default: the price engine's
# own per-second basis, 252 × 6.5 × 3600 — the basis the securities' nominal
# vols and the price paths are generated on (decided 2026-10-10). A scenario
# `vol` block overrides the anchor entirely.
OPTIONS_TICKS_PER_YEAR = float(os.environ.get("OPTIONS_TICKS_PER_YEAR",
                                              str(252 * 6.5 * 3600)))
# Reprice the option chain every N ticks (1 = every tick; §12.2 fallback 2).
OPTION_PRICE_EVERY_TICKS = int(os.environ.get("OPTION_PRICE_EVERY_TICKS", "1"))
# CRR binomial steps for American single-name options (§D.2: n = 50).
OPTION_TREE_STEPS = int(os.environ.get("OPTION_TREE_STEPS", "50"))
# span_lite portfolio margin (§12.4): price scan step (fraction of spot),
# vol scan (decimal vol), per-contract floor, and the cache lifetime.
SPAN_PRICE_SCAN_PCT = float(os.environ.get("SPAN_PRICE_SCAN_PCT", "0.05"))
SPAN_VOL_SCAN_PTS = float(os.environ.get("SPAN_VOL_SCAN_PTS", "0.05"))
SPAN_MIN_PER_CONTRACT = float(os.environ.get("SPAN_MIN_PER_CONTRACT", "5.0"))
MARGIN_RECOMPUTE_TICKS = int(os.environ.get("MARGIN_RECOMPUTE_TICKS", "5"))
# The §C.3 options readiness band (shares of net delta) and the reference
# broker's delta-hedge band.
DELTA_BAND = int(os.environ.get("DELTA_BAND", "200"))

# ── M14 world market: regions and sessions ───────────────────────────────────
# docs/MULTI_ASSET_IMPLEMENTATION.md §14. Everything here is inert unless a
# scenario enables `regions_enabled` (default OFF): with the flag off no
# region is ever consulted and the equity path is byte-identical.
#
# The region this venue serves. Empty = a global venue (every instrument).
# A student venue sets it through arena.Exchange.region (or this env var);
# in a regions week it then lists only that region's instruments plus the
# 24h FX book (§14.2, exchange/regions.py:RegionEngine.apply_venue_filter).
VENUE_REGION = os.environ.get("VENUE_REGION", "").strip().upper()
# REGION_STATUS SessionEvent cadence in ticks while a regions week is open
# (it also goes out on every phase change). Feeds the WORLD tab and the SDK.
REGION_PUBLISH_TICKS = int(os.environ.get("REGION_PUBLISH_TICKS", "10"))
# Added one-way delay (ms) between a venue's region and a team's region
# (roster `"region"`, default "US"), on top of the latency tier, when the
# week has BOTH latency_enabled and regions_enabled (§14.2). Same region = 0.
REGION_LATENCY_MS: dict[tuple[str, str], float] = {
    ("TOKYO", "US"): 150.0, ("US", "TOKYO"): 150.0,
    ("TOKYO", "LONDON"): 120.0, ("LONDON", "TOKYO"): 120.0,
    ("LONDON", "US"): 70.0, ("US", "LONDON"): 70.0,
}
# M16 §16.9: the world matrix, symmetric, same stylised scale. A pair is
# used only while a world week has registered both regions
# (RegionEngine.added_latency_ms); M14's three pairs keep their values.
_WORLD_LATENCY_MS: dict[tuple[str, str], float] = {
    ("TOKYO", "SHANGHAI"): 50, ("TOKYO", "HONGKONG"): 45, ("TOKYO", "MUMBAI"): 120,
    ("TOKYO", "JOHANNESBURG"): 250, ("TOKYO", "FRANKFURT"): 125,
    ("TOKYO", "PARIS"): 122, ("TOKYO", "SAOPAULO"): 260,
    ("SHANGHAI", "HONGKONG"): 30, ("SHANGHAI", "MUMBAI"): 110,
    ("SHANGHAI", "JOHANNESBURG"): 230, ("SHANGHAI", "FRANKFURT"): 185,
    ("SHANGHAI", "PARIS"): 185, ("SHANGHAI", "LONDON"): 190,
    ("SHANGHAI", "SAOPAULO"): 290, ("SHANGHAI", "US"): 200,
    ("HONGKONG", "MUMBAI"): 90, ("HONGKONG", "JOHANNESBURG"): 220,
    ("HONGKONG", "FRANKFURT"): 175, ("HONGKONG", "PARIS"): 178,
    ("HONGKONG", "LONDON"): 180, ("HONGKONG", "SAOPAULO"): 280,
    ("HONGKONG", "US"): 190,
    ("MUMBAI", "JOHANNESBURG"): 140, ("MUMBAI", "FRANKFURT"): 105,
    ("MUMBAI", "PARIS"): 108, ("MUMBAI", "LONDON"): 110,
    ("MUMBAI", "SAOPAULO"): 300, ("MUMBAI", "US"): 190,
    ("JOHANNESBURG", "FRANKFURT"): 155, ("JOHANNESBURG", "PARIS"): 152,
    ("JOHANNESBURG", "LONDON"): 150, ("JOHANNESBURG", "SAOPAULO"): 210,
    ("JOHANNESBURG", "US"): 200,
    ("FRANKFURT", "PARIS"): 8, ("FRANKFURT", "LONDON"): 10,
    ("FRANKFURT", "SAOPAULO"): 190, ("FRANKFURT", "US"): 80,
    ("PARIS", "LONDON"): 8, ("PARIS", "SAOPAULO"): 185, ("PARIS", "US"): 75,
    ("LONDON", "SAOPAULO"): 180, ("SAOPAULO", "US"): 110,
}
for (_a, _b), _ms in _WORLD_LATENCY_MS.items():
    REGION_LATENCY_MS.setdefault((_a, _b), float(_ms))
    REGION_LATENCY_MS.setdefault((_b, _a), float(_ms))
del _a, _b, _ms

# ── M16 world presets (docs/MULTI_ASSET_IMPLEMENTATION.md §16) ───────────────
# The preset a week with `world_enabled` uses when its `world` block names
# none. It never switches anything on by itself, and the default `us` is the
# identity (registers no region, lists nothing).
WORLD_PRESET = os.environ.get("WORLD_PRESET", "us").strip().lower() or "us"
# Length (ticks) of an intraday call auction (Xetra midday, §16.2).
MIDDAY_AUCTION_TICKS = int(os.environ.get("MIDDAY_AUCTION_TICKS", "2"))
# Follow-the-sun spillover (decided by the agent, §16.14): in a world week a
# region_shock also moves the fundamentals of every in-play region that is
# asleep (closed / pre-open / lunch) by WORLD_SPILLOVER × the drawn move, so
# the news shows as a gap at their next opens. 0 = M14 behaviour.
WORLD_SPILLOVER = float(os.environ.get("WORLD_SPILLOVER", "0.5"))


def region_of_team(bot_id: str) -> str:
    """A bot's home region from its roster team (`"region"`, default "US")."""
    team = team_of(bot_id)
    if team is None:
        return "US"
    raw = (_read_roster().get(team) or {}).get("region")
    return str(raw).strip().upper() if raw else "US"


# ── M15 wire protocols gateway (docs/MULTI_ASSET_IMPLEMENTATION.md §15.11) ────
# FIX 4.4 order entry over TCP and a binary market-data feed, run as asyncio
# tasks inside this process (exchange/gateway/). Two switches: WIRE_GATEWAY
# (this env var, read at boot) decides whether anything BINDS at all; the
# scenario flag `wire_protocols_enabled` decides whether a bound gateway
# admits FIX logons this week. Both default OFF: with WIRE_GATEWAY unset no
# port opens and nothing is encoded.
def _env_flag(name: str, default: str = "false") -> bool:
    return os.environ.get(name, default).strip().lower() in ("true", "1", "yes")


WIRE_GATEWAY = _env_flag("WIRE_GATEWAY")

# FIX order entry (§15.3–§15.6).
FIX_BIND = os.environ.get("FIX_BIND", BIND)
FIX_PORT = int(os.environ.get("FIX_PORT", "9878"))
FIX_TARGET_COMP_ID = os.environ.get("FIX_TARGET_COMP_ID", "ARENA")
# TLS for FIX (and the MD TCP/recovery listeners). Required when
# AUTH_REQUIRED=true unless FIX_ALLOW_PLAINTEXT=true (classroom LAN only).
FIX_TLS_CERT = os.environ.get("FIX_TLS_CERT", "")
FIX_TLS_KEY = os.environ.get("FIX_TLS_KEY", "")
FIX_ALLOW_PLAINTEXT = _env_flag("FIX_ALLOW_PLAINTEXT")
FIX_HEARTBEAT_MIN = int(os.environ.get("FIX_HEARTBEAT_MIN", "1"))
FIX_HEARTBEAT_MAX = int(os.environ.get("FIX_HEARTBEAT_MAX", "60"))
FIX_LOGON_TIMEOUT_SEC = float(os.environ.get("FIX_LOGON_TIMEOUT_SEC", "10"))
FIX_LOGOUT_GRACE_SEC = float(os.environ.get("FIX_LOGOUT_GRACE_SEC", "2"))
FIX_SENDING_TIME_TOLERANCE_SEC = float(
    os.environ.get("FIX_SENDING_TIME_TOLERANCE_SEC", "120"))   # 0 = off
FIX_MAX_MSG_BYTES = int(os.environ.get("FIX_MAX_MSG_BYTES", "4096"))
FIX_MAX_BUFFER_BYTES = int(os.environ.get("FIX_MAX_BUFFER_BYTES", "65536"))
FIX_STORE_MAX = int(os.environ.get("FIX_STORE_MAX", "10000"))
FIX_ADMIN_MSGS_PER_SEC = int(os.environ.get("FIX_ADMIN_MSGS_PER_SEC", "10"))
FIX_RESEND_PER_MIN = int(os.environ.get("FIX_RESEND_PER_MIN", "10"))
FIX_MAX_SESSIONS = int(os.environ.get("FIX_MAX_SESSIONS", "200"))
FIX_MAX_PENDING_PER_IP = int(os.environ.get("FIX_MAX_PENDING_PER_IP", "4"))

# Binary market data (§15.8–§15.10). TLS for the MD-TCP stream and the
# recovery port is the FIX_TLS_* pair above (same rule, §15.16).
MD_BIND = os.environ.get("MD_BIND", BIND)
MD_MULTICAST_GROUP = os.environ.get("MD_MULTICAST_GROUP", "239.192.15.1")
MD_MULTICAST_PORT = int(os.environ.get("MD_MULTICAST_PORT", "31001"))
MD_MULTICAST_TTL = int(os.environ.get("MD_MULTICAST_TTL", "1"))
MD_MULTICAST_IFACE = os.environ.get("MD_MULTICAST_IFACE", "0.0.0.0")
MD_TCP_PORT = int(os.environ.get("MD_TCP_PORT", "31002"))
MD_RECOVERY_PORT = int(os.environ.get("MD_RECOVERY_PORT", "31003"))
MD_BOOK_DEPTH = max(1, min(32, int(os.environ.get("MD_BOOK_DEPTH", "5"))))
MD_HEARTBEAT_SEC = float(os.environ.get("MD_HEARTBEAT_SEC", "1.0"))
MD_DIRECTORY_SEC = float(os.environ.get("MD_DIRECTORY_SEC", "10"))
MD_MAX_DATAGRAM = int(os.environ.get("MD_MAX_DATAGRAM", "1400"))
MD_RETRANS_BUFFER = int(os.environ.get("MD_RETRANS_BUFFER", "65536"))
MD_RETRANS_MAX = int(os.environ.get("MD_RETRANS_MAX", "1000"))
MD_RECOVERY_PER_SEC = float(os.environ.get("MD_RECOVERY_PER_SEC", "5"))
MD_TCP_MAX_BUFFER = int(os.environ.get("MD_TCP_MAX_BUFFER", "1048576"))
# Connection caps for the MD-TCP stream and the recovery port (§15.16):
# total subscribers, connections per source IP, and seconds a connection
# may stay silent before its Login (TCP stream) or between requests
# (recovery port) before it is closed.
MD_MAX_SUBSCRIBERS = int(os.environ.get("MD_MAX_SUBSCRIBERS", "200"))
MD_MAX_CONN_PER_IP = int(os.environ.get("MD_MAX_CONN_PER_IP", "32"))
MD_LOGIN_TIMEOUT_SEC = float(os.environ.get("MD_LOGIN_TIMEOUT_SEC", "10"))
MD_RECOVERY_IDLE_SEC = float(os.environ.get("MD_RECOVERY_IDLE_SEC", "60"))

# ── M17 firms: incorporation, balance sheets, aggregate limits ───────────────
# (docs/MULTI_ASSET_IMPLEMENTATION.md §17). Inert unless a scenario turns on
# `firms_enabled`; every knob below is read only by exchange/firms.py.
FIRM_NAV0 = float(os.environ.get("FIRM_NAV0", "100"))              # NAV/unit at incorporation
FIRM_JOURNAL_MAX = int(os.environ.get("FIRM_JOURNAL_MAX", "2000"))  # journal lines kept per firm
FIRM_ALLOCATIONS_PER_PERIOD = int(os.environ.get("FIRM_ALLOCATIONS_PER_PERIOD", "4"))
FIRM_RECOMPUTE_TICKS = max(1, int(os.environ.get("FIRM_RECOMPUTE_TICKS", "5")))   # full aggregate recompute
FIRM_REVALUE_TICKS = max(1, int(os.environ.get("FIRM_REVALUE_TICKS", "5")))       # balance-sheet rebuild
FIRM_PUBLISH_TICKS = max(1, int(os.environ.get("FIRM_PUBLISH_TICKS", "10")))      # FirmState cadence
FIRM_RECORD_TICKS = max(1, int(os.environ.get("FIRM_RECORD_TICKS", "60")))        # FirmState on the tape
FIRM_PERIOD_DAYS = max(1, int(os.environ.get("FIRM_PERIOD_DAYS", "2")))           # scenario default
# Share of the team's season result that the firm score carries, scaled by
# firm weeks / scored weeks (§17.6, open question 2 in §D.3: 0.30 proposed).
# FIRM_SCORE_SHARE is the spec's name for the same knob; either sets it.
FIRM_SCORE_WEIGHT = float(os.environ.get(
    "FIRM_SCORE_WEIGHT", os.environ.get("FIRM_SCORE_SHARE", "0.30")))
# Whether a snapshot over an aggregate LIMIT counts toward breach_frac as well
# as one under the capital requirement (agent's default: yes — the week_i1
# lesson is coordinating the desk inside the firm's limits).
FIRM_BREACH_COUNTS_LIMITS = _env_flag("FIRM_BREACH_COUNTS_LIMITS", "true")
# M18 (resolves M17's open item): the firm GROSS limit is RELATIVE to equity —
# gross ≤ FIRM_GROSS_LIMIT_MULT × equity, the scenario's absolute
# `firms.limits.gross` an optional cap; `firms.limits.gross_limit_mult`
# overrides per week, 0 turns the relative limit off. Firm weeks only.
FIRM_GROSS_LIMIT_MULT = float(os.environ.get("FIRM_GROSS_LIMIT_MULT", "4.0"))
# §III.7: house LP / depositor bots spread their period-close instructions
# over this many ticks after PERIOD_CLOSE (the burst bound).
FIRM_INSTRUCTION_SPREAD_TICKS = max(1, int(os.environ.get(
    "FIRM_INSTRUCTION_SPREAD_TICKS", "5")))
