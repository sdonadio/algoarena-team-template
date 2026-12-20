"""
Broker configuration. Change TEAM_ID to your team name before running.

Environment variables:
    EXCHANGE_HOST       Override exchange hostname (default: localhost)
    EXCHANGE_PORT       Override exchange port (default: 8765)
    TEAM_ID             This broker's identifier
"""

import os

from shared.envfile import load_env
from shared.exchange_url import exchange_urls, resolve_exchange_url

load_env()  # .env from `make register` — shell variables still win

TEAM_ID = os.environ.get("TEAM_ID", "broker_alpha")
# EXCHANGE_URL: full URL override, e.g. wss://feed.arena.example.edu
# (TLS-hosted play); otherwise built from EXCHANGE_HOST/EXCHANGE_PORT.
# Resolved in one shared place, WITH its provenance: a stale EXCHANGE_HOST
# left in `.env` by `make register` points at the hosted arena, and the
# broker logs which of the three sources won when it connects.
EXCHANGE_URL, EXCHANGE_URL_SOURCE = resolve_exchange_url()

# Multi-venue (Level 6): comma-separated list of exchange URLs to quote on
# simultaneously. One BrokerBot instance runs per venue.
#   EXCHANGE_URLS=ws://localhost:8765,ws://localhost:8766 python -m broker.broker
EXCHANGE_URLS, EXCHANGE_URLS_SOURCE = exchange_urls()

# Team token from registration (hosted deployments; empty for local play).
ARENA_TOKEN = os.environ.get("ARENA_TOKEN", "")


# Symbols to market-make. Must match what the exchange has registered.
EQUITY_SYMBOLS: list[str] = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "META", "NFLX", "AMD", "INTC"]

# Crypto pairs are quoted only when the exchange lists them (CRYPTO_SECURITIES=true
# on both sides). Yahoo Finance serves BTC-USD / ETH-USD under these exact
# symbols, 24/7, so the same polling feed works unchanged.
CRYPTO_SYMBOLS: list[str] = ["BTC-USD", "ETH-USD"]
if os.environ.get("CRYPTO_SECURITIES", "false").lower() in ("true", "1", "yes"):
    EQUITY_SYMBOLS = EQUITY_SYMBOLS + CRYPTO_SYMBOLS

# Commodity futures (M9): quoted whenever the venue lists them (a BookSnapshot
# with asset_type "future" for CL1/CL2/GC1/…; see broker/feeds.py). Spread in
# TICKS, from this many bps of the mark (never under 2 ticks); size in
# contracts — one CL contract is ~$70k of crude, so the touch is small.
FUTURES_SPREAD_BPS = float(os.environ.get("FUTURES_SPREAD_BPS", "10"))
FUTURES_QUOTE_SIZE = int(os.environ.get("FUTURES_QUOTE_SIZE", "1"))
# Bonds (M10): quoted in YIELD around the venue mark — bid at y + half,
# ask at y − half (bp), shifted by BOND_SKEW_BP_PER_DV01 × the desk's DV01
# ($/bp; long duration → yields up → sell). Size in bonds ($1,000 face).
BOND_HALF_SPREAD_BP = float(os.environ.get("BOND_HALF_SPREAD_BP", "1.0"))
BOND_SKEW_BP_PER_DV01 = float(os.environ.get("BOND_SKEW_BP_PER_DV01", "0.002"))
BOND_QUOTE_SIZE = int(os.environ.get("BOND_QUOTE_SIZE", "5"))
# MBS pools and ABS tranches (M13 §13.5): quoted in PRICE, MBS_HALF_TICKS
# ticks (1/32) either side of the venue mark — an 8-tick market — and leaned
# by effective duration: the price shift is eff_duration × MBS_SKEW_BP_PER_DV01
# × the desk's DV01 (a long-duration desk cheapens its quotes to get flat).
MBS_HALF_TICKS = int(os.environ.get("MBS_HALF_TICKS", "4"))
MBS_SKEW_BP_PER_DV01 = float(os.environ.get("MBS_SKEW_BP_PER_DV01", "0.002"))
MBS_QUOTE_SIZE = int(os.environ.get("MBS_QUOTE_SIZE", "5"))
# Credit default swaps (M21 §21.10): quoted in SPREAD (bp) around the venue
# mark, half-spread max(CDS_MIN_HALF_BP, CDS_HALF_FRAC × spread), the
# off-the-run index twice as wide, skewed by CDS_SKEW_BP_PER_CS01 bp per $/bp
# of the desk's CS01 (long protection → quotes lower to sell it back).
CDS_MIN_HALF_BP = float(os.environ.get("CDS_MIN_HALF_BP", "1.0"))
CDS_HALF_FRAC = float(os.environ.get("CDS_HALF_FRAC", "0.05"))
CDS_SKEW_BP_PER_CS01 = float(os.environ.get("CDS_SKEW_BP_PER_CS01", "0.005"))
CDS_QUOTE_SIZE = int(os.environ.get("CDS_QUOTE_SIZE", "2"))
# Volatility products (M23 §23.7): VX quoted around the venue fair with a
# VX_HALF_SPREAD-point half-spread, variance swaps in vol points around the
# seasoned strike with VARSWAP_HALF_SPREAD; both shifted by −VOL_SKEW_PER_VEGA
# points per $ of the desk's net vega (long vega → quotes lower).
VX_HALF_SPREAD = float(os.environ.get("VX_HALF_SPREAD", "0.10"))
VARSWAP_HALF_SPREAD = float(os.environ.get("VARSWAP_HALF_SPREAD", "0.25"))
VOL_SKEW_PER_VEGA = float(os.environ.get("VOL_SKEW_PER_VEGA", "0.00005"))
VOL_QUOTE_SIZE = int(os.environ.get("VOL_QUOTE_SIZE", "2"))
# Hybrids (M25 §25.7): convertibles quoted in price per 100 around the
# venue's model (instrument_mark clean) ∓ CB_HALF_SPREAD points, shifted by
# −CB_SKEW_PTS_PER_BOND per bond of DELTA-ADJUSTED inventory (the bonds the
# desk's short stock does not hedge); preferreds around the YTW mark ∓
# PFD_HALF_SPREAD, shifted by −PFD_SKEW_PER_SHARE per share held.
CB_HALF_SPREAD = float(os.environ.get("CB_HALF_SPREAD", "0.25"))
CB_SKEW_PTS_PER_BOND = float(os.environ.get("CB_SKEW_PTS_PER_BOND", "0.01"))
PFD_HALF_SPREAD = float(os.environ.get("PFD_HALF_SPREAD", "0.05"))
PFD_SKEW_PER_SHARE = float(os.environ.get("PFD_SKEW_PER_SHARE", "0.0002"))
HYBRID_QUOTE_SIZE = int(os.environ.get("HYBRID_QUOTE_SIZE", "5"))
# Listed options (M12 §12.7): quoted when the venue lists them (a protocol-2
# connection — set BROKER_PROTOCOL=2 — receives the SecurityDef terms and the
# instrument_mark greeks the quote needs). Quoted IN VOL: bid/ask vol = the
# venue's iv_mark ∓ OPTION_HALF_SPREAD_VOL_PTS vol points, turned into prices
# by the pricer; skewed against the book's net delta. BROKER_DELTA_HEDGE
# turns on the hedge_delta() step: trade the underlying whenever
# |net delta| > DELTA_BAND shares.
OPTION_HALF_SPREAD_VOL_PTS = float(os.environ.get("OPTION_HALF_SPREAD_VOL_PTS", "1.5"))
OPTION_QUOTE_SIZE = int(os.environ.get("OPTION_QUOTE_SIZE", "1"))
OPTION_RATE = float(os.environ.get("OPTION_RATE", "0.045"))
BROKER_DELTA_HEDGE = os.environ.get("BROKER_DELTA_HEDGE", "false").lower() in ("true", "1", "yes")
DELTA_BAND = int(os.environ.get("DELTA_BAND", "200"))
# Handshake protocol. 1 (default) = exactly the pre-M8 messages. 2 also
# receives SecurityDef (multiplier, tick, expiry) and BookSnapshot
# instrument_mark (carry, days to expiry) — what the derived futures centre
# needs when the venue mark is missing. Defaults to 2 when the commodity
# listings are switched on for this deployment.
PROTOCOL = int(os.environ.get(
    "BROKER_PROTOCOL",
    "2" if os.environ.get("COMMODITIES_SECURITIES", "false").lower()
    in ("true", "1", "yes") else "1"))

# FX pairs (M11): quoted whenever the venue lists them (BookSnapshot
# asset_type "fx"). Spread in PIPS (the pair's tick), size in lots of 1,000
# base-currency units; the quote is skewed against the desk's exposure in the
# pair's BASE currency (PortfolioUpdate.fx_exposure, protocol 2): at
# FX_SKEW_FULL_USD of exposure the whole quote shifts FX_MAX_SKEW_PIPS pips.
FX_SPREAD_PIPS = float(os.environ.get("FX_SPREAD_PIPS", "2"))
FX_MAX_SKEW_PIPS = float(os.environ.get("FX_MAX_SKEW_PIPS", "3"))
FX_SKEW_FULL_USD = float(os.environ.get("FX_SKEW_FULL_USD", "250000"))
# An FX deployment needs SecurityDef / fx_exposure: protocol 2 by default.
if (os.environ.get("FX_SECURITIES", "false").lower() in ("true", "1", "yes")
        and "BROKER_PROTOCOL" not in os.environ):
    PROTOCOL = 2

# Yahoo Finance poll interval in seconds (yfinance has no WebSocket feed).
YAHOO_POLL_INTERVAL: float = float(os.environ.get("YAHOO_POLL_INTERVAL", "5"))

# Level 1: fixed $ spread posted around the mid price. Env-tunable so a
# deployment can make the HOUSE market maker quote a deliberately wide market
# (motivating student desks to provide tighter liquidity and win the flow).
BASE_SPREAD = float(os.environ.get("BASE_SPREAD", "0.30"))  # bid=mid-half, ask=mid+half
# …but never wider than this fraction of the price. A flat dollar spread is
# 14 bps of a $220 share and 136 bps of a $22 one; the cap keeps the quoted
# market realistic across a 30x price range. Floor keeps it above the tick.
MAX_SPREAD_BPS = float(os.environ.get("MAX_SPREAD_BPS", "25"))
MIN_SPREAD_ABS = float(os.environ.get("MIN_SPREAD_ABS", "0.02"))
QUOTE_SIZE = 10         # shares at the touch — big enough to survive several fills
# Book depth: levels per side, each half a spread further out and one
# QUOTE_SIZE bigger than the last (10 / 20 / 30 by default). Depth is what
# makes book-imbalance signals readable and market orders walk the ladder.
QUOTE_LEVELS = int(os.environ.get("QUOTE_LEVELS", "3"))
REQUOTE_INTERVAL_SEC = 0.5  # how often to refresh quotes (seconds)

# How many NOT-yet-quoted symbols to open per requote pass. Joining a live
# 10-symbol session used to fire the full ladder for every symbol at once
# (10 × 2 × QUOTE_LEVELS messages in one tick) — instant RATE_LIMITED spam
# on venues with a message quota. Staggering the initial book over a few
# passes stays comfortably under the quota; symbols already quoted are
# unaffected (needs_requote gates those).
QUOTE_BURST_SYMBOLS = int(os.environ.get("QUOTE_BURST_SYMBOLS", "2"))

# Order/cancel messages the requote loop may send per SECOND (0 = unmetered).
# QUOTE_BURST_SYMBOLS only staggers symbols we have never quoted; once every
# symbol is live, a busy market refills `needs_requote` on its own (a filled
# side always needs replacing), and a full cancel+repost is 4 × QUOTE_LEVELS
# messages per symbol. Ten symbols twice a second is ~240 messages/tick
# against a venue quota of 20 — the hosted house MM logged ~280 RATE_LIMITED
# warnings a minute doing exactly that. Matching the exchange's default
# ORDER_QUOTA_PER_TICK keeps the desk inside its allowance; the loop rotates
# the symbol order every pass so nothing starves behind the budget.
REQUOTE_MSG_BUDGET_PER_SEC = float(
    os.environ.get("REQUOTE_MSG_BUDGET_PER_SEC", "20"))

# M16 world weeks: spread multiplier on emerging-market names and their
# currency pairs (a region with a settlement lag or a controlled currency,
# from WORLD_STATUS). Inert outside a world week.
EM_SPREAD_MULT = float(os.environ.get("EM_SPREAD_MULT", "2.0"))

# Seconds for the quote centre to close half the gap to the external (Yahoo)
# reference. Slow on purpose: Yahoo is a 5-second poll of a different market,
# so anchoring fast would import its staleness as noise, while not anchoring at
# all would let the venue drift away from the real security forever.
REFERENCE_HALFLIFE = float(os.environ.get("REFERENCE_HALFLIFE", "45"))

# How far the centre may drift before we requote, in BASIS POINTS of price.
# Relative, not absolute: a flat $0.10 threshold is 45 bps of a $22 share and
# 1.4 bps of a $720 one, so it made cheap names quote almost never (their
# resting quote could sit ~0.9% away from the next desk's, and the touch
# jumped between the two) while expensive names requoted on nothing at all.
# 5 bps of staleness is roughly a tick or two on a large cap.
REQUOTE_THRESHOLD_BPS = float(os.environ.get("REQUOTE_THRESHOLD_BPS", "5"))
# Absolute floor in dollars, so we never chase sub-penny noise.
REQUOTE_THRESHOLD = float(os.environ.get("REQUOTE_THRESHOLD", "0.01"))
# Age at which a quote is refreshed even in a flat market (nothing rests
# forever, and it re-establishes a quote if an ack or a reject went missing).
QUOTE_MAX_AGE_SEC = float(os.environ.get("QUOTE_MAX_AGE_SEC", "30"))

# DEPRECATED (Aug 2026): the broker no longer runs a private random walk.
# Intraday movement comes from order flow at the venue (trade impact) and from
# the shared fundamental, not from noise injected per broker per venue — that
# was measured adding a ~0.06% random jump every 0.5s to every symbol and
# pulling venues apart. Setting these env vars is harmless; they are ignored.
# See docs/SEASON_GUIDE.md "How a price is formed".
INTRADAY_SIGMA = float(os.environ.get("INTRADAY_SIGMA", "0"))      # ignored
REVERSION_HALFLIFE = float(os.environ.get("REVERSION_HALFLIFE", "60"))  # ignored
DEPRECATED_ENV = [name for name in ("INTRADAY_SIGMA", "REVERSION_HALFLIFE")
                  if name in os.environ]

# TODO Level 3: Volatility-adjusted spread
# MIN_SPREAD = 0.05     # tightest spread allowed in calm markets
# MAX_SPREAD = 2.00     # widest spread allowed in volatile markets
# VOL_WINDOW = 20       # number of ticks for rolling vol estimate
# VOL_MULTIPLIER = 5.0  # sensitivity: spread += VOL_MULTIPLIER * realized_vol

# TODO Level 4: Inventory management
# MAX_POSITION = 50     # max shares per side before hard skew kicks in
# SKEW_FACTOR = 0.01   # $ per share of net position to skew quotes

# TODO Level 5: Toxic flow detection
# TOXICITY_THRESHOLD = -0.50   # avg P&L impact per fill before flagging a trader
# TOXICITY_WINDOW = 20         # number of recent fills to consider per counterparty
