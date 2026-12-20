"""
exchange/scenario.py — week scenarios (the season's gate system).

A scenario file describes one week of the season: which mechanics are
unlocked, the position limit, the market-event calendar, and whether the
week counts toward the season score. The exchange loads one at startup
(SCENARIO_PATH, or GAME_WEEK to pick teacher/season/weekNN.json) and the
teacher can switch live with the `set_week` command.

Schema (see docs/SEASON_GUIDE.md for the authoritative reference):

    {
      "week": 4,
      "label": "Market making",
      "flags": {
        "shorts_allowed": true,
        "post_only_allowed": true,
        "circuit_breakers": false,
        "cancellation_fees": false,
        "latency_enabled": false,
        "multi_venue": true,
        "futures_enabled": false,
        "purchase_window": true
      },
      "position_limit": 1000,
      "scoring_counts": true,
      "events": [ {"kind": "earnings", "symbol": "NVDA", "tick": 400,
                   "magnitude_range": [0.03, 0.08]} ]
    }

Multi-asset keys (all optional; docs/MULTI_ASSET_IMPLEMENTATION.md §8.8):
"position_limits" (per asset class, plus the dv01 / vega / gross_ccy risk
aggregates), "instruments" (extra listings, M9), "curves" (M10) and "vol"
(M12), and the class gate flags commodities_enabled, rates_enabled,
fx_enabled, options_enabled, swaps_enabled, securitized_enabled,
regions_enabled — all off by default.

Backward compatibility: with no scenario file the exchange runs
`OPEN_PLAY` — every flag permissive, no config override, and `scoring_counts`
off — so local play (`make exchange` + `make bots`) behaves exactly as it did
before the season system existed, and the always-open hosted venue collects
no season snapshots between graded blocks.
"""

from __future__ import annotations

import json
import logging
import os
import pathlib
import random
from dataclasses import dataclass, field
from typing import Any

import exchange.config as config

logger = logging.getLogger(__name__)

SEASON_DIR = os.environ.get(
    "SEASON_DIR",
    str(pathlib.Path(__file__).parent.parent / "teacher" / "season"),
)

# Every gate, with the value that reproduces pre-season behaviour.
DEFAULT_FLAGS: dict[str, bool] = {
    "shorts_allowed":    True,
    "post_only_allowed": True,
    "circuit_breakers":  False,
    "cancellation_fees": False,
    "latency_enabled":   False,
    "multi_venue":       True,
    "futures_enabled":   False,
    "purchase_window":   False,
    # Multi-asset gates (docs/MULTI_ASSET_IMPLEMENTATION.md). All off: a week
    # file that does not name them lists no such instrument. Left out of
    # to_dict() while off, so the WEEK_CHANGED / SESSION_OPEN broadcasts of
    # every existing week are byte-identical.
    "commodities_enabled": False,
    "rates_enabled":       False,
    "fx_enabled":          False,
    "options_enabled":     False,
    "swaps_enabled":       False,
    "securitized_enabled": False,
    "regions_enabled":     False,
    # M15 wire protocols (FIX order entry + binary market data). Also needs
    # the process switch WIRE_GATEWAY=true, read at boot (exchange/config.py).
    "wire_protocols_enabled": False,
    # Part III (M17): firms own the seats' capital — an overlay, not a role
    # (exchange/firms.py). Off: no firm exists, nothing new is sent.
    "firms_enabled": False,
    # Part III (docs/MULTI_ASSET_IMPLEMENTATION.md §III). M16 world presets:
    # a non-"us" preset implies regions_enabled (exchange/world.py).
    "world_enabled": False,
    # M18: hedge-fund firms (outside LP capital, fees, redemptions, a prime-
    # broker line). Requires firms_enabled (the parser rejects it alone).
    "hedge_funds_enabled": False,
    # M20: private capital funds (needs firms_enabled) — private companies,
    # LP_<FIRM> units on the CLOB, anchored IPO exits and lockups.
    "private_capital_enabled": False,
    # M19: banks — deposits, wholesale funding, prime brokerage, capital
    # (exchange/firm_types/bank.py). Requires firms_enabled.
    "banks_enabled": False,
    # Part IV (M21): single-name CDS, the CDX_ARENA index, auctions, the
    # CDS–bond basis. Requires rates_enabled (the parser rejects it alone).
    "credit_derivs_enabled": False,
    # Part IV (M22): ETFs on the ARENA10 basket, the UST set, a sector;
    # creation/redemption through the primary-market endpoint; APs.
    "etfs_enabled": False,
    # Part IV (M23): ARENA_VIX, VX futures, variance swaps. Requires
    # options_enabled (the parser rejects it alone).
    "vol_products_enabled": False,
    # Part IV (M24): repo (GC / term / special), the corridor, a house
    # money-market fund, TIPS and the CPI. Requires rates_enabled.
    "funding_enabled": False,
    # Part IV (M25): convertible bonds and preferred shares, a convertible
    # bookbuild. Requires rates_enabled and options_enabled.
    "hybrids_enabled": False,
    # Part IV (M26): structured notes issued by bank firms (barrier warrants,
    # autocallables, capital-protected notes). Requires firms_enabled,
    # banks_enabled and options_enabled (the parser rejects it alone).
    "structured_enabled": False,
    # Part IV (M27): the liability-driven and multi-manager firm types
    # (insurer, pension, fund_of_funds, multi_strategy), subscription lines
    # for PC funds, deposit-insurance pricing and teacher mergers
    # (plugins/firms/). Requires firms_enabled (the parser rejects it alone).
    "extended_firms_enabled": False,
    # Part IV (M27 §27.4): multi-leg orders — combo books on a shifted
    # price, implied-out against the outright books, the spread margin credit.
    "combos_enabled": False,
    # Part IV (M27 §27.5): student early exercise of American options
    # (overturns §D item 2). Requires options_enabled.
    "early_exercise_enabled": False,
}

# The Part IV flags (§IV.3): quiet while off, like Part III's.
PART4_FLAGS: frozenset[str] = frozenset({"credit_derivs_enabled",
                                         "etfs_enabled",             # M22
                                         "vol_products_enabled",         # M23
                                         "funding_enabled",          # M24
                                         "hybrids_enabled",          # M25
                                         "structured_enabled",       # M26
                                         "extended_firms_enabled",   # M27 (firms)
                                         "combos_enabled",           # M27 §27.4
                                         "early_exercise_enabled"})  # M27 §27.5

# The Part III flags (§16.1): their own set, so MULTI_ASSET_FLAGS — which
# turns the day clock on — is unchanged.
PART3_FLAGS: frozenset[str] = frozenset({"world_enabled", "firms_enabled",
                                         "hedge_funds_enabled",    # M18
                                         "private_capital_enabled",  # M20
                                         "banks_enabled"}          # M19
                                        | PART4_FLAGS)             # M21 (quiet while off)

# The multi-asset flags above (see to_dict / flag_summary).
MULTI_ASSET_FLAGS: frozenset[str] = frozenset({
    "commodities_enabled", "rates_enabled", "fx_enabled", "options_enabled",
    "swaps_enabled", "securitized_enabled", "regions_enabled",
})

# Flags left out of to_dict() / flag_summary() while off, so every existing
# week broadcasts exactly what it did before they existed: the multi-asset
# gates plus M15's wire flag (which is not a multi-asset class gate and so
# does not turn the day clock on — see ExchangeServer._multi_asset_on).
QUIET_WHEN_OFF_FLAGS: frozenset[str] = (MULTI_ASSET_FLAGS | {
    "wire_protocols_enabled", "firms_enabled"} | PART3_FLAGS | PART4_FLAGS)

# The optional top-level "firms" block (M17 §17.3, §S).
FIRMS_KEYS: frozenset[str] = frozenset({
    "period_days", "incorporate", "limits", "score", "types",
    "deposit_insurance", "sub_lines"})       # M27 §27.6 / §27.7
FIRMS_LIMIT_KEYS: frozenset[str] = frozenset({"gross", "dv01", "vega",
                                              "gross_limit_mult",    # M18
                                              "cs01",                # M21
                                              "repo_leverage"})      # M24
FIRMS_SCORE_KEYS: frozenset[str] = frozenset({
    "ra_weight", "aum_weight", "breach_penalty", "share"})
FIRMS_INCORPORATE_KEYS: frozenset[str] = frozenset({
    "team", "type", "firm_id", "seats", "params",
    "count"})                  # M20: with team "*", at most this many teams

# The optional top-level "wire" block (M15 §15.11).
WIRE_TRANSPORTS: frozenset[str] = frozenset({"ws", "fix"})
WIRE_MD_MODES: frozenset[str] = frozenset({"multicast", "tcp", "both", "off"})
WIRE_MD_KINDS: frozenset[str] = frozenset({"ws", "binary"})

# Keys a scenario's "position_limits" block may use: one per asset class
# (units/contracts/notional per symbol, team scope) plus the risk aggregates
# enforced by later milestones (dv01 M10, vega M12, gross_ccy M11).
POSITION_LIMIT_CLASSES: frozenset[str] = frozenset({
    "equity", "future", "option", "bond", "fx", "swap", "mbs", "abs",
    "lp_stake",                                     # M20 LP units
    "cds",                                      # M21: single names AND the index
    "etf",                                      # M22 ETF shares
    "varswap",                                  # M23 variance swaps (contracts)
    "repo",                                     # M24 open contracts per repo book
    "convertible", "preferred",                 # M25 bonds / shares
    "note"})                                    # M26 structured notes (units)
POSITION_LIMIT_AGGREGATES: frozenset[str] = frozenset({"dv01", "vega", "gross_ccy",
                                                       "cs01"})          # M21

# Flags that map onto an exchange.config global when the scenario is applied.
_FLAG_TO_CONFIG: dict[str, str] = {
    "circuit_breakers": "CIRCUIT_BREAKERS_ENABLED",
}

# Config globals a scenario file may override via its "config" block —
# the market-structure mechanics that phase in across the season. A
# whitelist, because a scenario file is class data, not code: it may tune
# the market's physics, never arbitrary engine internals.
ALLOWED_CONFIG_OVERRIDES: dict[str, type] = {
    "OPENING_AUCTION_TICKS": int,     # pre-open length; 0 = open directly
    "CLOSING_AUCTION": bool,          # closing cross at session end
    "CLOSING_AUCTION_TICKS": int,
    "SSR_TRIGGER_PCT": float,         # short-sale rule trip point; 0 = off
    "SHORT_LOCATE_CAP": int,          # market-wide borrow pool; 0 = unlimited
    "LULD_BAND_PCT": float,           # erroneous-order collar; 0 = off
    # Multi-asset (M10): the day clock and the curve publication cadence.
    "TICKS_PER_DAY": int,             # ticks per trading day (default 240)
    "CURVE_PUBLISH_TICKS": int,       # CURVE_UPDATE every N ticks (default 10)
    # M12 derivatives (docs/MULTI_ASSET_IMPLEMENTATION.md §S)
    "VOL_PUBLISH_TICKS": int,
    "OPTION_PRICE_EVERY_TICKS": int,
    "SPAN_PRICE_SCAN_PCT": float,
    "SPAN_VOL_SCAN_PTS": float,
    "MARGIN_RECOMPUTE_TICKS": int,
    "DELTA_BAND": int,
    # M16 world weeks: intraday call auction length (Xetra midday).
    "MIDDAY_AUCTION_TICKS": int,
    # M21 credit weeks: ticks from a credit event to its auction.
    "CDS_AUCTION_DELAY_TICKS": int,
    # M25 hybrid weeks: the lattice cadence and the call notice.
    "CB_PRICE_EVERY_TICKS": int,
    "CB_CALL_NOTICE_TICKS": int,
    # Market-data cadence (week 7 "fast market"). Applied with the week and
    # restored when it ends, so open play (week 0) always runs the config
    # default — and the OPEN_PLAY_* student throttle, which is env-only and
    # keyed on week 0, is never affected by a week file.
    "SNAPSHOT_INTERVAL_SEC": float,   # book-snapshot broadcast cadence
    "LADDER_DEPTH": int,              # observer/teacher queue-ladder levels
}

# Clamp for overrides where a typo in a week file could hurt the venue
# (a 0.001 s snapshot cadence would saturate the hosted box).
OVERRIDE_BOUNDS: dict[str, tuple[float, float]] = {
    "SNAPSHOT_INTERVAL_SEC": (0.1, 2.0),
    "LADDER_DEPTH": (1, 20),
}


def _cast_override(attr: str, value: Any) -> Any:
    """Cast one whitelisted override and clamp it to OVERRIDE_BOUNDS."""
    out = ALLOWED_CONFIG_OVERRIDES[attr](value)
    bounds = OVERRIDE_BOUNDS.get(attr)
    if bounds is not None:
        lo, hi = bounds
        out = type(out)(min(hi, max(lo, out)))
    return out


@dataclass
class Scenario:
    """One week's rule set."""

    week: int = 0
    label: str = "Open play"
    flags: dict[str, bool] = field(default_factory=lambda: dict(DEFAULT_FLAGS))
    position_limit: int | None = None
    # Order/cancel messages allowed per tick (see exchange/limits.py). None
    # leaves the generous config default, which never bites.
    order_quota: int | None = None
    # Maintenance margin as a fraction of starting capital. None keeps the
    # config default (0.10). Week 5 raises it so the liquidation lesson has
    # teeth: at 0.10, 30 simulated seasons produced zero liquidations.
    maintenance_fraction: float | None = None
    # Whether this week's equity snapshots feed the season score. True by
    # default (an ordinary week file that omits the key counts); week 0 /
    # open play overrides it to False — see open_play().
    scoring_counts: bool = True
    events: list[dict[str, Any]] = field(default_factory=list)
    # Hidden lead-lag links (week 8): the spec only — pairs, lags and signs
    # come from a seed at run time (exchange/leadlag.py). None = no links.
    lead_lag: dict[str, Any] | None = None
    # Hidden learnable signal (week 9, exchange/mlalpha.py): the house desk's
    # order-flow spec only; its meaning table comes from a seed at run time.
    # None = no desk.
    ml_alpha: dict[str, Any] | None = None
    # The finale's news tape (week 10, exchange/headlines.py + calendar.py):
    # the spec only — texts, tones and moves come from a seed at run time.
    # Never published (to_dict leaves it out). None = no headlines.
    headlines: dict[str, Any] | None = None
    # Whitelisted exchange.config overrides (see ALLOWED_CONFIG_OVERRIDES).
    config_overrides: dict[str, Any] = field(default_factory=dict)
    source: str = ""
    # ── Multi-asset (all optional; empty = today's behaviour) ─────────
    # Per-class position limits and risk aggregates. "equity" is the same
    # number as position_limit; a class with no entry falls back to it.
    position_limits: dict[str, float] = field(default_factory=dict)
    # Extra listings this week, as instrument-spec dicts (listed from M9).
    instruments: list[dict[str, Any]] = field(default_factory=list)
    # Market state for the pricers: rate curves (M10) and vol surfaces (M12).
    curves: dict[str, Any] = field(default_factory=dict)
    vol: dict[str, Any] = field(default_factory=dict)
    # Offline anchors for the USD FX pairs (M11): pair → opening mid.
    fx: dict[str, float] = field(default_factory=dict)
    # Regional holidays (M14): region → block-relative day indices with no
    # session for that region (exchange/regions.py).
    holidays: dict[str, list[int]] = field(default_factory=dict)
    # Wire protocols (M15 §15.11): {"fix", "md", "md_depth", "by_region"}.
    # Read only while `wire_protocols_enabled` is on.
    wire: dict[str, Any] = field(default_factory=dict)
    # Firms (M17 §17.3): {"period_days", "incorporate", "limits", "score",
    # "types"}. Read only while `firms_enabled` is on.
    firms: dict[str, Any] = field(default_factory=dict)
    # World presets (M16 §16.1): the validated `world` block, and the
    # resolved MarketPreset (None unless world_enabled). Its instruments,
    # holidays, fx and curves are already merged into the blocks above.
    world: dict[str, Any] = field(default_factory=dict)
    world_preset: Any = field(default=None, repr=False, compare=False)
    # Credit derivatives (M21 §21.13): the validated `credit_derivs` block
    # as written (defaults are filled by the engine). Read only while
    # `credit_derivs_enabled` is on.
    credit_derivs: dict[str, Any] = field(default_factory=dict)
    # ETFs (M22 §22.11): the validated `etfs` block as written (defaults are
    # filled by exchange/etf.py). Read only while `etfs_enabled` is on.
    etfs: dict[str, Any] = field(default_factory=dict)
    # Volatility products (M23 §23.10): the validated `vol_products` block
    # as written (defaults filled by exchange/vol_products.py). Read only
    # while `vol_products_enabled` is on.
    vol_products: dict[str, Any] = field(default_factory=dict)
    # Funding (M24 §24.12): the validated `funding` block as written
    # (defaults filled by exchange/repo.py). Read only while
    # `funding_enabled` is on.
    funding: dict[str, Any] = field(default_factory=dict)
    # Hybrids (M25 §25.10): the validated `hybrids` block as written
    # (defaults are filled by exchange/hybrids.py). Read only while
    # `hybrids_enabled` is on.
    hybrids: dict[str, Any] = field(default_factory=dict)
    # Structured notes (M26 §26.10): the validated `structured` block as
    # written. Read only while `structured_enabled` is on.
    structured: dict[str, Any] = field(default_factory=dict)
    # Multi-leg orders (M27 §27.4): the validated `combos` entries as
    # written and the `combos_config` block (implied_out, fee_mult). Read
    # only while `combos_enabled` is on.
    combos: list[Any] = field(default_factory=list)
    combos_config: dict[str, Any] = field(default_factory=dict)

    # Config values saved by apply(), restored by restore().
    _saved: dict[str, Any] = field(default_factory=dict, repr=False)

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def flag(self, name: str) -> bool:
        """Value of one gate flag (permissive default if unknown)."""
        return bool(self.flags.get(name, DEFAULT_FLAGS.get(name, True)))

    def flag_summary(self) -> str:
        """One-line human summary of what is unlocked."""
        on = [k for k, v in sorted(self.flags.items()) if v]
        off = [k for k, v in sorted(self.flags.items())
               if not v and k not in QUIET_WHEN_OFF_FLAGS]
        lim = self.position_limit if self.position_limit is not None else "config"
        quota = self.order_quota if self.order_quota is not None else "config"
        return (f"week {self.week} · limit {lim} · quota {quota} · "
                f"scoring {'ON' if self.scoring_counts else 'OFF'} · "
                f"on: {', '.join(on) or '—'} · off: {', '.join(off) or '—'}")

    def to_dict(self) -> dict[str, Any]:
        """Public description, safe to broadcast to students.

        Event *directions* are deliberately excluded — see
        exchange/calendar.py: the calendar announces timing, not outcome.

        Multi-asset flags that are off, and multi-asset blocks that are
        empty, are left out: an existing week broadcasts exactly what it
        did before the multi-asset work.
        """
        out = {
            "week": self.week,
            "label": self.label,
            "flags": {k: v for k, v in self.flags.items()
                      if v or k not in QUIET_WHEN_OFF_FLAGS},
            "position_limit": self.position_limit,
            "order_quota": self.order_quota,
            "maintenance_fraction": self.maintenance_fraction,
            "scoring_counts": self.scoring_counts,
            "config": dict(self.config_overrides),
            # Flashes are unannounced: visible only as they fire (FLASH
            # session event), never in the published week.
            "events": [
                {k: v for k, v in ev.items() if k != "direction"}
                for ev in self.events
                # M16 §16.16: an unannounced devaluation never shows its tick.
                if not (ev.get("kind") == "devaluation" and not ev.get("announce"))
                # M22 §22.6: a model-portfolio rebalance (etf_flow) is house
                # flow, never announced — its side would be the trade.
                and ev.get("kind") != "etf_flow"
                # M24 §24.10: an mmf_run is the house investors' flow, too.
                and ev.get("kind") != "mmf_run"
                and str(ev.get("kind", "")) not in ("flash", "headline")
            ],
        }
        if self.position_limits:
            out["position_limits"] = dict(self.position_limits)
        if self.instruments:
            out["instruments"] = [dict(i) for i in self.instruments]
        if self.curves:
            out["curves"] = dict(self.curves)
        if self.vol:
            out["vol"] = dict(self.vol)
        if self.fx:
            out["fx"] = dict(self.fx)
        if self.holidays:
            out["holidays"] = {r: list(d) for r, d in self.holidays.items()}
        if self.wire:
            out["wire"] = json.loads(json.dumps(self.wire))
        if self.firms:
            out["firms"] = json.loads(json.dumps(self.firms))
        if self.world and self.flag("world_enabled"):                 # M16
            out["world"] = json.loads(json.dumps(self.world))
            if self.world_preset is not None:
                out["world"]["preset"] = self.world_preset.name
        if self.credit_derivs and self.flag("credit_derivs_enabled"):  # M21
            out["credit_derivs"] = json.loads(json.dumps(self.credit_derivs))
        if self.etfs and self.flag("etfs_enabled"):                    # M22
            out["etfs"] = json.loads(json.dumps(self.etfs))
        if self.vol_products and self.flag("vol_products_enabled"):    # M23
            out["vol_products"] = json.loads(json.dumps(self.vol_products))
        if self.funding and self.flag("funding_enabled"):              # M24
            out["funding"] = json.loads(json.dumps(self.funding))
        if self.hybrids and self.flag("hybrids_enabled"):              # M25
            out["hybrids"] = json.loads(json.dumps(self.hybrids))
        if self.structured and self.flag("structured_enabled"):        # M26
            out["structured"] = json.loads(json.dumps(self.structured))
        if self.flag("combos_enabled"):                                # M27
            if self.combos:
                out["combos"] = json.loads(json.dumps(self.combos))
            if self.combos_config:
                out["combos_config"] = json.loads(json.dumps(self.combos_config))
        return out

    # ------------------------------------------------------------------
    # Wire protocols (M15 §15.11)
    # ------------------------------------------------------------------

    def wire_on(self) -> bool:
        """The week enables the wire gateway (flag `wire_protocols_enabled`)."""
        return self.flag("wire_protocols_enabled")

    def fix_admitted(self) -> bool:
        """FIX order-entry logons are accepted this week."""
        return self.wire_on() and bool(self.wire.get("fix", True))

    def order_entry_transports(self, region: str) -> frozenset[str] | None:
        """Transports allowed to enter orders on `region`'s books, or None
        when the week puts no limit on it (flag off, no by_region block, or
        the region not named)."""
        if not self.wire_on():
            return None
        entry = (self.wire.get("by_region") or {}).get(region)
        if not entry or "order_entry" not in entry:
            return None
        return frozenset(entry["order_entry"])

    def position_limit_of(self, asset_class: str) -> float | None:
        """This week's per-class position limit, or None (use the default)."""
        return self.position_limits.get(asset_class)

    # ------------------------------------------------------------------
    # Config overrides
    # ------------------------------------------------------------------

    def apply(self) -> None:
        """Push this week's overrides onto exchange.config module globals.

        Only keys the scenario actually specifies are touched, so anything
        the teacher set by env var stays in force.
        """
        self.restore()
        if self.position_limit is not None:
            self._saved["POSITION_LIMIT_SHARES"] = config.POSITION_LIMIT_SHARES
            config.POSITION_LIMIT_SHARES = int(self.position_limit)
        if self.order_quota is not None:
            self._saved["ORDER_QUOTA_PER_TICK"] = config.ORDER_QUOTA_PER_TICK
            config.ORDER_QUOTA_PER_TICK = float(self.order_quota)
        if self.maintenance_fraction is not None:
            self._saved["MAINTENANCE_FRACTION"] = config.MAINTENANCE_FRACTION
            config.MAINTENANCE_FRACTION = float(self.maintenance_fraction)
        for flag, attr in _FLAG_TO_CONFIG.items():
            if flag in self.flags:
                self._saved[attr] = getattr(config, attr)
                setattr(config, attr, bool(self.flags[flag]))
        for attr, value in self.config_overrides.items():
            if attr not in ALLOWED_CONFIG_OVERRIDES:
                continue
            self._saved[attr] = getattr(config, attr)
            setattr(config, attr, _cast_override(attr, value))

    def restore(self) -> None:
        """Undo apply()."""
        for attr, value in self._saved.items():
            setattr(config, attr, value)
        self._saved = {}


# The permissive scenario used whenever no week is configured.
def open_play() -> Scenario:
    """The default rule set: everything allowed, nothing overridden.

    Open play NEVER scores. The hosted venue is always up: the teacher
    switches to week N for the graded Friday block and back to week 0
    afterwards, so the venue spends most of the season here. Those
    free-play returns must not land in anybody's season mean, vol or
    drawdown, hence scoring_counts=False (the exchange also refuses to
    snapshot at week 0 — see ExchangeServer.snapshot_equity).

    Scenario's own default stays True because a week FILE that omits
    `scoring_counts` means "this week counts"; only week 0 is free play.
    """
    return Scenario(scoring_counts=False)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _parse_position_limits(raw: Any, where: str) -> dict[str, float]:
    """Validate a "position_limits" block. Raises ValueError, naming the key."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: position_limits must be an object")
    out: dict[str, float] = {}
    valid = POSITION_LIMIT_CLASSES | POSITION_LIMIT_AGGREGATES
    for key, value in raw.items():
        if key not in valid:
            raise ValueError(
                f"{where}: unknown position_limits key {key!r} — use an asset "
                f"class ({', '.join(sorted(POSITION_LIMIT_CLASSES))}) or a risk "
                f"aggregate ({', '.join(sorted(POSITION_LIMIT_AGGREGATES))})")
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(
                f"{where}: position_limits[{key!r}] must be a number") from None
        if number < 0:
            raise ValueError(f"{where}: position_limits[{key!r}] must be >= 0")
        out[key] = int(number) if key in POSITION_LIMIT_CLASSES else number
    return out


# Class shorthands an "instruments" entry may use instead of a spec dict
# (teacher/season/global/README.md): key → milestone that expands it.
INSTRUMENT_SHORTHANDS: dict[str, str] = {"root": "M9", "chain": "M12", "deal": "M13",
                                         "bonds": "M10", "fx": "M11"}
# The shorthands this build can list.
SUPPORTED_SHORTHANDS: frozenset[str] = frozenset({"root", "bonds", "fx", "chain",
                                                   "deal"})


def _parse_instruments(raw: Any, where: str,
                       extra_regions: Any = ()) -> list[dict[str, Any]]:
    """Validate an "instruments" block.

    Each entry is a spec dict (a symbol and a class) or a class shorthand:
    `root` = a commodity front/back pair (M9, validated by
    plugins/instruments/commodities.py:validate_shorthand — an unknown key
    is an error naming the key). `chain` (M12) is an option chain and `deal`
    (M13) an ABS deal (plugins/instruments/securitized.py:validate_entry).
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{where}: instruments must be a list")
    out = []
    for i, item in enumerate(raw):
        here = f"{where}: instruments[{i}]"
        shorthand = (next((k for k in INSTRUMENT_SHORTHANDS if k in item), None)
                     if isinstance(item, dict) and not item.get("symbol") else None)
        if extra_regions and _is_world_entry(item):           # M16 world names
            from plugins.instruments.world import validate_entry as world_entry
            world_entry(item, here)
            out.append(dict(item))
            continue
        if shorthand == "root" and item.get("root") == "VX":     # M23 VX1/VX2
            from plugins.instruments.vix import validate_shorthand as vx_shorthand
            vx_shorthand(item, here)
        elif shorthand == "root":
            from plugins.instruments.commodities import validate_shorthand
            validate_shorthand(item, here)
        elif shorthand == "bonds":
            from plugins.instruments.rates_integration import validate_entry
            validate_entry(item, here)
        elif shorthand == "fx":
            from plugins.instruments.fx import validate_shorthand as fx_shorthand
            fx_shorthand(item, here)
        elif shorthand == "chain":            # M12 option chain
            from plugins.instruments.options_integration import (
                validate_shorthand as validate_chain)
            validate_chain(item, here)
        elif shorthand == "deal":             # M13 ABS/CLO deal
            from plugins.instruments.securitized import validate_entry as deal_entry
            deal_entry(item, here)
        elif shorthand is not None:
            raise ValueError(
                f"{here}: the {shorthand!r} shorthand arrives in "
                f"{INSTRUMENT_SHORTHANDS[shorthand]} and is not supported yet")
        elif not isinstance(item, dict) or not item.get("symbol") \
                or not (item.get("class") or item.get("asset_class")):
            raise ValueError(
                f"{here} needs a symbol and a class (or a 'root' shorthand)")
        elif (item.get("class") or item.get("asset_class")) == "fx":
            from plugins.instruments.fx import validate_entry as fx_entry
            fx_entry(item, here)
        elif (item.get("class") or item.get("asset_class")) == "varswap":  # M23
            from plugins.instruments.varswap import validate_entry as vs_entry
            vs_entry(item, here)
        elif (item.get("class") or item.get("asset_class")) == "mbs":   # M13
            from plugins.instruments.securitized import validate_entry as mbs_entry
            mbs_entry(item, here)
        elif item.get("symbol") in _regional_symbols():                # M14
            from plugins.instruments.regional import validate_entry as reg_entry
            reg_entry(item, here)
        else:
            from plugins.instruments import rates_integration
            if rates_integration.is_rates_entry(item):       # M10 bond / ZN
                rates_integration.validate_entry(item, here)
        if isinstance(item, dict) and "region" in item:          # M14
            from exchange.regions import validate_region
            validate_region(item["region"], here, extra_regions)
        out.append(dict(item))
    return out


def _is_world_entry(item: Any) -> bool:
    """An M16 §16.4 listing (plugins/instruments/world.py)."""
    from plugins.instruments.world import is_entry
    return is_entry(item)


def _regional_symbols() -> tuple[str, ...]:
    """The M14 world-market listings (plugins/instruments/regional.py)."""
    from plugins.instruments.regional import SYMBOLS
    return SYMBOLS


def _parse_fx_anchors(raw: Any, where: str,
                      extra_pairs: Any = None) -> dict[str, float]:
    """Validate an "fx" block: USD-legged pair → positive opening mid (M11).

    Crosses are never anchors (they are derived), so naming one is an error.
    `extra_pairs` (M16): the world pairs a world week installs.
    """
    if not raw:
        return {}
    from plugins.instruments.fx_math import BASE, PAIRS
    pairs = {**PAIRS, **(extra_pairs or {})}
    out: dict[str, float] = {}
    for pair, mid in dict(raw).items():
        legs = pairs.get(pair)
        if legs is None or BASE not in legs[:2]:
            raise ValueError(f"{where}: fx[{pair!r}] must be a USD-legged pair "
                             f"(crosses are derived, never anchors)")
        try:
            value = float(mid)
        except (TypeError, ValueError):
            raise ValueError(f"{where}: fx[{pair!r}] must be a number") from None
        if not value > 0:
            raise ValueError(f"{where}: fx[{pair!r}] must be > 0")
        out[pair] = value
    return out


def from_dict(raw: dict[str, Any], source: str = "") -> Scenario:
    """Build a Scenario from parsed JSON, filling defaults for absent keys.

    Raises ValueError on a malformed multi-asset block (position_limits,
    instruments) — a typo in a class name must not silently lift a limit.
    """
    where = source or f"week {raw.get('week', 0)}"
    flags = dict(DEFAULT_FLAGS)
    for key, value in (raw.get("flags") or {}).items():
        flags[key] = bool(value)
    limit = raw.get("position_limit")
    maint = raw.get("maintenance_fraction")
    quota = raw.get("order_quota")
    limits = _parse_position_limits(raw.get("position_limits"), where)
    # `position_limit` IS the equity limit. Either key may set it; if both
    # are given they must agree.
    if "equity" in limits:
        if limit is None:
            limit = limits["equity"]
        elif int(limit) != limits["equity"]:
            raise ValueError(
                f"{where}: position_limit ({limit}) and "
                f"position_limits['equity'] ({limits['equity']}) disagree")
    for block in ("curves", "vol", "fx"):
        if raw.get(block) is not None and not isinstance(raw.get(block), dict):
            raise ValueError(f"{where}: {block} must be an object")
    # M16 world presets: resolve the preset (a failing one raises WorldError,
    # a ValueError — the week fails to load) and merge its instruments,
    # holidays, fx and curves UNDER the top-level blocks.
    world_preset = None
    world_block: dict[str, Any] = {}
    extra_regions: tuple[str, ...] = ()
    extra_pairs: dict[str, Any] = {}
    if raw.get("world") is not None or flags.get("world_enabled"):
        from exchange import world as world_mod
        world_preset, world_block = world_mod.expand_raw(raw, flags, where)
        if world_preset is not None and not world_mod.identity(world_preset.name):
            raw = dict(raw)
            raw.update(world_mod.merged_blocks(world_preset, raw))
            extra_regions = tuple(world_preset.regions)
            from plugins.instruments.world import FX_PAIRS
            extra_pairs = dict(FX_PAIRS)
    holidays: dict[str, list[int]] = {}
    if raw.get("holidays"):                                    # M14
        from exchange.regions import parse_holidays
        holidays = parse_holidays(raw.get("holidays"), where, extra_regions)
    wire = _parse_wire(raw.get("wire"), where)                 # M15
    if wire and not flags.get("wire_protocols_enabled"):
        logger.warning("%s: a 'wire' block is present but the flag "
                       "wire_protocols_enabled is off - block ignored", where)
    if flags.get("banks_enabled") and not flags.get("firms_enabled"):   # M19
        raise ValueError(f"{where}: banks_enabled requires firms_enabled")
    firms = _parse_firms(raw.get("firms"), where)              # M17
    if flags.get("hedge_funds_enabled") and not flags.get("firms_enabled"):
        raise ValueError(f"{where}: hedge_funds_enabled requires firms_enabled")
    if flags.get("extended_firms_enabled") and not flags.get("firms_enabled"):
        raise ValueError(f"{where}: extended_firms_enabled requires firms_enabled")
    if firms and not flags.get("firms_enabled"):
        logger.warning("%s: a 'firms' block is present but the flag "
                       "firms_enabled is off - block ignored", where)
    # M21: credit derivatives price off M10's curve and credit state.
    if flags.get("credit_derivs_enabled") and not flags.get("rates_enabled"):
        raise ValueError(f"{where}: credit_derivs_enabled requires rates_enabled")
    credit_derivs: dict[str, Any] = {}
    if raw.get("credit_derivs") is not None:
        from plugins.instruments.credit_integration import validate_block
        validate_block(raw.get("credit_derivs"), where)
        credit_derivs = json.loads(json.dumps(raw["credit_derivs"]))
        if not flags.get("credit_derivs_enabled"):
            logger.warning("%s: a 'credit_derivs' block is present but the flag "
                           "credit_derivs_enabled is off - block ignored", where)
    etfs: dict[str, Any] = {}                                  # M22
    if raw.get("etfs") is not None:
        from plugins.instruments.etf import validate_block as etf_block
        etfs = json.loads(json.dumps(etf_block(raw.get("etfs"), where)))
        if not flags.get("etfs_enabled"):
            logger.warning("%s: an 'etfs' block is present but the flag "
                           "etfs_enabled is off - block ignored", where)
    # M23: vol products are computed from the M12 surface.
    if flags.get("vol_products_enabled") and not flags.get("options_enabled"):
        raise ValueError(f"{where}: vol_products_enabled requires options_enabled")
    vol_products: dict[str, Any] = {}
    if raw.get("vol_products") is not None:
        from exchange.vol_products import validate_block as vp_block
        vp_block(raw.get("vol_products"), where)
        vol_products = json.loads(json.dumps(raw["vol_products"]))
        if not flags.get("vol_products_enabled"):
            logger.warning("%s: a 'vol_products' block is present but the flag "
                           "vol_products_enabled is off - block ignored", where)
    # M24: repo prices off M10's curve, collateral is M10's bonds.
    if flags.get("funding_enabled") and not flags.get("rates_enabled"):
        raise ValueError(f"{where}: funding_enabled requires rates_enabled")
    funding: dict[str, Any] = {}
    if raw.get("funding") is not None:
        from plugins.instruments.repo import validate_block as funding_block
        funding = json.loads(json.dumps(funding_block(raw.get("funding"), where)))
        if not flags.get("funding_enabled"):
            logger.warning("%s: a 'funding' block is present but the flag "
                           "funding_enabled is off - block ignored", where)
    hybrids = _parse_hybrids(raw, flags, where)                # M25
    # M26: notes are issued by bank firms and priced off the M12 surfaces.
    if flags.get("structured_enabled"):
        for need in ("firms_enabled", "banks_enabled", "options_enabled"):
            if not flags.get(need):
                raise ValueError(f"{where}: structured_enabled requires {need}")
    structured: dict[str, Any] = {}
    if raw.get("structured") is not None:
        from plugins.instruments.structured import validate_block as sn_block
        structured = sn_block(raw.get("structured"), where)
        if not flags.get("structured_enabled"):
            logger.warning("%s: a 'structured' block is present but the flag "
                           "structured_enabled is off - block ignored", where)
    combos, combos_config = _parse_combos(raw, flags, where)   # M27 §27.4
    if flags.get("early_exercise_enabled") and not flags.get("options_enabled"):
        raise ValueError(f"{where}: early_exercise_enabled requires options_enabled")
    return Scenario(
        week=int(raw.get("week", 0)),
        label=str(raw.get("label", "")) or f"Week {raw.get('week', 0)}",
        flags=flags,
        position_limit=int(limit) if limit is not None else None,
        maintenance_fraction=float(maint) if maint is not None else None,
        order_quota=int(quota) if quota is not None else None,
        scoring_counts=bool(raw.get("scoring_counts", True)),
        events=list(raw.get("events") or []),
        lead_lag=dict(raw["lead_lag"]) if isinstance(raw.get("lead_lag"), dict) else None,
        ml_alpha=dict(raw["ml_alpha"]) if isinstance(raw.get("ml_alpha"), dict) else None,
        headlines=dict(raw["headlines"]) if isinstance(raw.get("headlines"), dict) else None,
        config_overrides={k: v for k, v in (raw.get("config") or {}).items()
                          if k in ALLOWED_CONFIG_OVERRIDES},
        source=source,
        position_limits=limits,
        instruments=_parse_instruments(raw.get("instruments"), where,
                                       extra_regions),
        curves=dict(raw.get("curves") or {}),
        vol=dict(raw.get("vol") or {}),
        fx=_parse_fx_anchors(raw.get("fx"), where, extra_pairs),
        holidays=holidays,
        wire=wire,
        firms=firms,
        world=world_block,
        world_preset=world_preset,
        credit_derivs=credit_derivs,
        etfs=etfs,
        vol_products=vol_products,
        funding=funding,
        hybrids=hybrids,
        structured=structured,
        combos=combos,
        combos_config=combos_config,
    )


def _parse_combos(raw: dict[str, Any], flags: dict[str, bool],
                  where: str) -> tuple[list[Any], dict[str, Any]]:
    """M27 §27.4: validate the `combos` list and the `combos_config` block
    (shape only — the legs must exist when the week lists them, which
    exchange/combos.py checks). Returns them as written ([], {} when
    absent). Raises ValueError naming the problem."""
    if raw.get("combos") is None and raw.get("combos_config") is None:
        return [], {}
    from plugins.instruments import combo as cmb
    cmb.validate_block(raw.get("combos"), where)
    cmb.validate_config(raw.get("combos_config"), where)
    if not flags.get("combos_enabled"):
        logger.warning("%s: a 'combos' block is present but the flag "
                       "combos_enabled is off - block ignored", where)
    return (json.loads(json.dumps(raw.get("combos") or [])),
            json.loads(json.dumps(raw.get("combos_config") or {})))


def _parse_hybrids(raw: dict[str, Any], flags: dict[str, bool],
                   where: str) -> dict[str, Any]:
    """M25: validate the `hybrids` block, the convertible `ipo` events and
    the rule that an equity issuer cannot default (§25.0). Returns the block
    as written ({} when absent). Raises ValueError naming the problem."""
    if flags.get("hybrids_enabled") and not (flags.get("rates_enabled")
                                             and flags.get("options_enabled")):
        raise ValueError(f"{where}: hybrids_enabled requires rates_enabled and "
                         f"options_enabled")
    events = raw.get("events") or []
    deal_kinds = [ev for ev in events if isinstance(ev, dict)
                  and ev.get("kind") == "ipo" and ev.get("deal_kind") is not None]
    if raw.get("hybrids") is None and not deal_kinds:
        return {}
    from plugins.instruments import hybrids as hy
    block = hy.validate_block(raw.get("hybrids"), where)
    for ev in deal_kinds:
        if ev.get("deal_kind") not in ("equity", "convertible"):
            raise ValueError(f"{where}: ipo {ev.get('symbol')!r}: deal_kind must be "
                             f"'equity' or 'convertible'")
        if ev.get("deal_kind") == "convertible":
            hy.validate_ipo_meta(ev, where)
            und = (ev.get("meta") or {}).get("underlying")
            if und not in block["issuers"]:
                raise ValueError(f"{where}: ipo {ev.get('symbol')!r}: no issuer "
                                 f"rating for {und} in hybrids.issuers")
    equity_issuers = set(block["issuers"])
    for ev in events:
        if not isinstance(ev, dict) or ev.get("kind") != "default":
            continue
        sym = str(ev.get("symbol") or "")
        cb = hy.CONVERTIBLES.get(sym, {}).get("underlying")
        ipo_und = next(((e.get("meta") or {}).get("underlying") for e in deal_kinds
                        if e.get("symbol") == sym), None)
        if cb or ipo_und or sym in equity_issuers:
            raise ValueError(f"{where}: default on {sym}: equity issuers cannot "
                             f"default in v1 (§25.0) — only an M10 corporate can")
    if raw.get("hybrids") is not None and not flags.get("hybrids_enabled"):
        logger.warning("%s: a 'hybrids' block is present but the flag "
                       "hybrids_enabled is off - block ignored", where)
    return json.loads(json.dumps(raw.get("hybrids") or {}))


def _num(value: Any, here: str, minimum: float | None = 0.0) -> float:
    """A JSON number (not a bool), optionally >= minimum."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{here} must be a number")
    if minimum is not None and value < minimum:
        raise ValueError(f"{here} must be >= {minimum:g}")
    return float(value)


def _parse_firms(raw: Any, where: str) -> dict[str, Any]:
    """Validate the optional "firms" block (M17 §17.3, §S). Empty when absent.

    Structure only: whether a firm TYPE is registered and whether a team is
    on the roster are checked when the week is applied (exchange/firms.py),
    because plugins may register types after the scenario file is read.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: firms must be an object")
    unknown = set(raw) - FIRMS_KEYS
    if unknown:
        raise ValueError(f"{where}: firms has unknown key(s) {sorted(unknown)} "
                         f"(allowed: {sorted(FIRMS_KEYS)})")
    out: dict[str, Any] = {}
    if "period_days" in raw:
        pd = raw["period_days"]
        if isinstance(pd, bool) or not isinstance(pd, int) or pd < 1:
            raise ValueError(f"{where}: firms.period_days must be an integer >= 1")
        out["period_days"] = pd
    if "incorporate" in raw:
        entries = raw["incorporate"]
        if not isinstance(entries, list):
            raise ValueError(f"{where}: firms.incorporate must be a list")
        parsed = []
        for i, entry in enumerate(entries):
            here = f"{where}: firms.incorporate[{i}]"
            if not isinstance(entry, dict):
                raise ValueError(f"{here} must be an object")
            bad = set(entry) - FIRMS_INCORPORATE_KEYS
            if bad:
                raise ValueError(f"{here} has unknown key(s) {sorted(bad)}")
            for key in ("team", "type"):
                if not isinstance(entry.get(key), str) or not entry.get(key):
                    raise ValueError(f"{here}.{key} must be a non-empty string")
            if "firm_id" in entry and not isinstance(entry["firm_id"], str):
                raise ValueError(f"{here}.firm_id must be a string")
            if "seats" in entry and (not isinstance(entry["seats"], list) or any(
                    not isinstance(b, str) for b in entry["seats"])):
                raise ValueError(f"{here}.seats must be a list of bot ids")
            if "params" in entry and not isinstance(entry["params"], dict):
                raise ValueError(f"{here}.params must be an object")
            if entry["team"] == "*" and entry.get("firm_id"):
                raise ValueError(f"{here}: team '*' cannot name one firm_id")
            if "count" in entry and (entry["team"] != "*" or isinstance(
                    entry["count"], bool) or not isinstance(entry["count"], int)
                    or entry["count"] < 1):
                raise ValueError(f"{here}.count must be an integer >= 1 "
                                 "(with team '*')")
            parsed.append(dict(entry))
        out["incorporate"] = parsed
    if "limits" in raw:
        lim = raw["limits"]
        if not isinstance(lim, dict) or set(lim) - FIRMS_LIMIT_KEYS:
            raise ValueError(f"{where}: firms.limits takes only "
                             f"{sorted(FIRMS_LIMIT_KEYS)}")
        out["limits"] = {k: _num(v, f"{where}: firms.limits[{k!r}]")
                         for k, v in lim.items()}
    if "score" in raw:
        sc = raw["score"]
        if not isinstance(sc, dict) or set(sc) - FIRMS_SCORE_KEYS:
            raise ValueError(f"{where}: firms.score takes only "
                             f"{sorted(FIRMS_SCORE_KEYS)}")
        out["score"] = {k: _num(v, f"{where}: firms.score[{k!r}]")
                        for k, v in sc.items()}
        if out["score"].get("share", 0.0) > 1.0:
            raise ValueError(f"{where}: firms.score['share'] must be <= 1")
    if "types" in raw:
        if not isinstance(raw["types"], dict) or any(
                not isinstance(v, dict) for v in raw["types"].values()):
            raise ValueError(f"{where}: firms.types must map type → terms object")
        out["types"] = json.loads(json.dumps(raw["types"]))
    for key in ("deposit_insurance", "sub_lines"):                 # M27
        if key in raw:
            from plugins.firms import validate_block
            out[key] = validate_block(key, raw[key], where)
    return out


def _parse_wire(raw: Any, where: str) -> dict[str, Any]:
    """Validate the optional "wire" block (M15 §15.11). Empty when absent."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: wire must be an object")
    allowed = {"fix", "md", "md_depth", "by_region"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"{where}: wire has unknown key(s) {sorted(unknown)} "
                         f"(allowed: {sorted(allowed)})")
    out: dict[str, Any] = {}
    if "fix" in raw:
        if not isinstance(raw["fix"], bool):
            raise ValueError(f"{where}: wire.fix must be true or false")
        out["fix"] = raw["fix"]
    if "md" in raw:
        if raw["md"] not in WIRE_MD_MODES:
            raise ValueError(f"{where}: wire.md must be one of "
                             f"{sorted(WIRE_MD_MODES)}")
        out["md"] = raw["md"]
    if "md_depth" in raw:
        depth = raw["md_depth"]
        if isinstance(depth, bool) or not isinstance(depth, int) \
                or not 1 <= depth <= 32:
            raise ValueError(f"{where}: wire.md_depth must be an integer 1-32")
        out["md_depth"] = depth
    if "by_region" in raw:
        by_region = raw["by_region"]
        if not isinstance(by_region, dict):
            raise ValueError(f"{where}: wire.by_region must be an object")
        from exchange.regions import validate_region
        regions: dict[str, dict[str, list[str]]] = {}
        for region, entry in by_region.items():
            here = f"{where}: wire.by_region[{region!r}]"
            name = validate_region(region, here)
            if not isinstance(entry, dict) or set(entry) - {"order_entry", "md"}:
                raise ValueError(f"{here} takes only order_entry and md lists")
            item: dict[str, list[str]] = {}
            for key, choices in (("order_entry", WIRE_TRANSPORTS),
                                 ("md", WIRE_MD_KINDS)):
                if key not in entry:
                    continue
                vals = entry[key]
                if not isinstance(vals, list) or not vals \
                        or any(v not in choices for v in vals):
                    raise ValueError(f"{here}.{key} must be a non-empty list "
                                     f"drawn from {sorted(choices)}")
                item[key] = list(vals)
            regions[name] = item
        out["by_region"] = regions
    return out


def load_scenario(path: str) -> Scenario:
    """Load one scenario file. Raises FileNotFoundError / ValueError."""
    with open(path) as f:
        return from_dict(json.load(f), source=path)


# Week numbers from here up are the multi-asset scenarios in
# teacher/season/global/ (M9 §9.7), named by topic (week_c1.json …) and
# carrying their number in their own "week" key.
GLOBAL_WEEK_MIN = 11


def global_dir() -> str:
    return os.path.join(SEASON_DIR, "global")


def _global_week_file(week: int) -> str | None:
    """The global/ scenario whose "week" key is `week`, or None."""
    d = global_dir()
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return None
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(d, name)
        try:
            with open(path) as f:
                if int(json.load(f).get("week", -1)) == int(week):
                    return path
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return None


def week_path(week: int) -> str:
    """teacher/season/weekNN.json; for week >= 11, when that file is absent,
    the teacher/season/global/ scenario declaring that week."""
    path = os.path.join(SEASON_DIR, f"week{int(week):02d}.json")
    if int(week) >= GLOBAL_WEEK_MIN and not os.path.exists(path):
        return _global_week_file(week) or path
    return path


def load_week(week: int) -> Scenario:
    """Load teacher/season/weekNN.json. Raises FileNotFoundError."""
    return load_scenario(week_path(week))


def active_scenario() -> Scenario:
    """The scenario the exchange should boot with.

    SCENARIO_PATH wins over GAME_WEEK; with neither set we return the
    permissive OPEN_PLAY scenario so local play is unchanged.
    """
    path = os.environ.get("SCENARIO_PATH")
    if path:
        try:
            return load_scenario(path)
        except (OSError, ValueError):
            return open_play()
    week = os.environ.get("GAME_WEEK")
    if week:
        try:
            return load_week(int(week))
        except (OSError, ValueError):
            return open_play()
    return open_play()


def available_weeks() -> list[int]:
    """Week numbers with a scenario file on disk, ascending."""
    try:
        names = os.listdir(SEASON_DIR)
    except OSError:
        return []
    weeks = []
    for n in names:
        if n.startswith("week") and n.endswith(".json"):
            try:
                weeks.append(int(n[4:-5]))
            except ValueError:
                continue
    return sorted(weeks)


# ---------------------------------------------------------------------------
# Simulator bridge
# ---------------------------------------------------------------------------

def scenario_shocks(scenario: Scenario, max_tick: int) -> list:
    """Resolve a scenario's price events and return them as ScheduledShocks.

    This PINS each event's DIRECTION into the scenario's own event dicts (as
    `direction`), so the exchange's calendar engine will later fire a move of
    the same sign. That is what lets the simulator hand a genuinely correct
    side to the "insider" shock predictor while the exchange remains the thing
    that actually applies the move. The exact magnitude is redrawn from the
    same `magnitude_range` at fire time, so even the insider only knows the
    side and the range — never the precise number.

    Magnitudes and directions are drawn from the global RNG, so a seeded
    season is reproducible.

    Dividends are not price shocks and are skipped — the exchange's calendar
    settles those in cash.
    """
    from exchange.calendar import (REGION_KINDS, RATES_KINDS,
                                   SECURITIZED_KINDS)
    from sim.arena import ScheduledShock

    out = []
    for ev in scenario.events:
        kind = str(ev.get("kind", ""))
        if (kind in ("dividend", "ipo", "carry_shift", "vol_crush", "vol_spike")
                or kind in RATES_KINDS or kind in SECURITIZED_KINDS):   # M13
            continue      # cash / listing / curve events, not price shocks
        if kind in REGION_KINDS:
            continue      # M14: a regional ramp — no single-name equity move
        from exchange.firms import FIRM_EVENT_KINDS              # Part III
        if kind in FIRM_EVENT_KINDS:
            continue      # a firm event (redemption, lp_panic, …): no price move
        if kind in ("payrolls", "central_bank", "fx_intervention", "fx_basis"):
            continue      # M11: FX / curve events — no equity move to attribute
        if kind in ("devaluation", "capital_control", "connect_halt"):
            continue      # M16: currency / Connect events (exchange/world.py)
        if kind == "etf_flow":
            continue      # M22: house ETF flow (exchange/etf.py), no price move
        if kind == "vix_settlement":
            continue      # M23: a settlement, not a price move
        if kind in ("repo_squeeze", "fails", "mmf_run"):
            continue      # M24: funding events (exchange/repo.py), no price move
        if kind in ("cb_call", "pfd_dividend_suspension"):
            continue      # M25: hybrid lifecycle events (exchange/hybrids.py)
        if kind in ("flash", "headline"):
            # Unannounced: nobody, not even the insider predictor, is told
            # about one. The exchange calendar fires it.
            continue
        tick = int(ev.get("tick", 0))
        if tick <= 0:
            continue
        if kind == "risk_off":
            # M11: fixed direction; the equity leg is -magnitude/2.
            if tick <= max_tick:
                m = abs(float(ev.get("magnitude", 0.01)))
                out.append(ScheduledShock(
                    tick=tick, pct=-m / 2, symbol=None,
                    label=f"{kind} MKT {-m / 2:+.1%} t{tick}"))
            continue
        lo, hi = (ev.get("magnitude_range") or [0.03, 0.06])[:2]
        pct = random.uniform(float(lo), float(hi))
        direction = ev.get("direction")
        if direction is None:
            up = random.choice((True, False))
            # Pin it so the exchange fires this exact direction.
            ev["direction"] = "up" if up else "down"
            if not up:
                pct = -pct
        elif str(direction).lower().startswith(("d", "-", "n")):
            pct = -pct
        if tick > max_tick:
            continue           # never reached in a run this short
        symbol = ev.get("symbol") if not ev.get("market_wide") else None
        out.append(ScheduledShock(
            tick=tick, pct=pct, symbol=symbol,
            label=f"{kind} {symbol or 'MKT'} {pct:+.0%} t{tick}",
        ))
    return sorted(out, key=lambda s: s.tick)
