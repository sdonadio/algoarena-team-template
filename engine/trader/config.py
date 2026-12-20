"""
Trader configuration. Change TEAM_ID to your team name before running.

Environment variables:
    EXCHANGE_URL    Full exchange URL, e.g. wss://feed.arena.example.edu
                    (TLS-hosted play — overrides host/port)
    EXCHANGE_HOST   Override exchange hostname (default: localhost)
    EXCHANGE_PORT   Override exchange port (default: 8765)
"""

import os

from shared.envfile import load_env
from shared.exchange_url import resolve_exchange_url

load_env()  # .env from `make register` — shell variables still win

TEAM_ID = os.environ.get("TEAM_ID", "trader_alpha")
# Resolved in one shared place, WITH its provenance: a stale EXCHANGE_HOST
# left in `.env` by `make register` points at the hosted arena, and the bot
# logs which of the three sources won when it connects.
EXCHANGE_URL, EXCHANGE_URL_SOURCE = resolve_exchange_url()

# Team token from registration (hosted deployments; empty for local play).
ARENA_TOKEN = os.environ.get("ARENA_TOKEN", "")

# Handshake protocol. 1 (default) = exactly the messages every bot has always
# received. 2 adds the multi-asset data: SecurityDef per symbol (multiplier,
# tick size, expiry) and BookSnapshot.instrument_mark — read them with
# market.instrument(symbol) / market.mark(symbol).
PROTOCOL = int(os.environ.get("ARENA_PROTOCOL", "1"))

STARTING_CASH = 100_000.0         # Starting cash — must match exchange config

# Symbols to trade. The exchange sends a BookSnapshot for every registered
# symbol on connect, so SYMBOLS is effectively populated automatically.
SYMBOLS: list[str] = ["AAPL", "TSLA", "BTC"]

TICK_INTERVAL_SEC = float(os.environ.get("TICK_INTERVAL", "0.5"))  # How often the trading loop fires

# Level 4 risk limits — used by RiskManager once you implement it.
MAX_POSITION_SIZE = 20            # Max shares held per symbol (long or short)
MAX_DAILY_LOSS = 5_000.0          # Halt trading if total loss exceeds this
STOP_LOSS_PCT = 0.02              # Close a position if it loses > 2% of entry
