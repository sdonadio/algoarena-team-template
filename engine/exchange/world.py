"""
exchange/world.py — market presets: US, Europe, Asia, emerging, the world (M16).

docs/MULTI_ASSET_IMPLEMENTATION.md §16. Flag `world_enabled` (default OFF).

A week names a PRESET in its `world` block (or inherits env WORLD_PRESET,
default "us"). A preset is a pure function `(overrides) -> MarketPreset`
registered with `plugins.register_market_preset`; the built-ins live in
plugins/markets/presets.py. Two halves:

* Scenario time (pure, `resolve` / `merge` / `expand_raw`, called from
  exchange/scenario.py:from_dict): the preset is looked up and called inside
  try/except (a failing preset raises WorldError, a ValueError, so the week
  fails to load and the previous week stays in force), merged with the
  `world` block (§16.1 merge order: preset → `world` overrides, one level
  deep, lists replace, add_/drop_regions last → the top-level `instruments`,
  `holidays`, `fx`, `curves` blocks, the scenario winning on a duplicate),
  and the merged blocks are written into the Scenario so M9–M14's listing
  machinery lists them. A non-`us` preset sets `regions_enabled`.
* Venue time (`WorldEngine`, one per ExchangeServer, `server.world`):
  registers the preset's regions (exchange/regions.py:register), installs the
  §16.4 tables (plugins/instruments/world.py), the convertibility rules
  (exchange/convertibility.py), the Connect quota, the per-region LULD bands,
  house-flow factors, latency overrides and settlement lags; publishes
  WORLD_STATUS; fires devaluation / capital_control / connect_halt.

The `us` preset is the IDENTITY: it registers no region, lists nothing,
leaves regions_enabled as the week file says and publishes nothing — so a
week with `world_enabled: true, preset: "us"` is byte-identical to the flag
off (tests/test_world_presets.py runs the golden sim both ways).
"""

from __future__ import annotations

import dataclasses
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

import exchange.config as config
import exchange.regions as regions
from exchange.regions import Session
from shared.messages import ErrorMsg, SessionEvent

logger = logging.getLogger("exchange.server")

FLAG = "world_enabled"
IDENTITY = "us"
CONNECT_CODES = ("CONNECT_CLOSED", "CONNECT_QUOTA")


class WorldError(ValueError):
    """A preset failed to resolve or a world block is malformed."""


# ---------------------------------------------------------------------------
# The model (§16.3)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RegionProfile:
    region: str
    settle_days: int = 0                 # T+N cash for equities listed there (0 = today's immediate cash)
    luld_band_pct: float | None = None   # None = config.LULD_BAND_PCT
    house_flow: float = 1.0              # multiplier on house flow-bot order rates in this region
    break_auction: bool = False          # cross at the end of a break (default: plain reopen)


@dataclass(frozen=True)
class ConvertibilityRule:               # §16.5
    currency: str
    window: tuple[float, float] | None = None   # day fractions; None = never convertible
    capacity_usd: float = 0.0           # per window, all teams; 0 = unlimited
    queue: bool = True                  # outside the window: queue (True) or reject (False)
    tax_bps: float = 0.0                # levy on outbound conversion (capital_control)
    overdraft: bool = False             # may a team run a negative balance in this currency?


@dataclass(frozen=True)
class MarketPreset:
    name: str
    label: str
    regions: tuple[str, ...]            # always includes "FX" unless the preset is "us"
    sessions: dict[str, Session]        # sessions for regions not already registered
    currencies: tuple[str, ...]
    instruments: tuple[dict, ...]       # scenario-entry dicts (M9–M14 shapes + §16.4 entries)
    fx_anchors: dict[str, float]        # pair → offline mid (feeds the M11 `fx` block)
    curves: dict[str, dict[str, float]]  # ccy → zero curve (M10 shape)
    holidays: dict[str, tuple[int, ...]]
    profiles: dict[str, RegionProfile]
    overlaps: tuple[tuple[tuple[str, ...], float], ...]   # ((regions…), flow factor)
    convertibility: dict[str, ConvertibilityRule]
    connect: dict[str, dict[str, Any]]  # §16.7
    latency_ms: dict[tuple[str, str], float] = field(default_factory=dict)  # §16.9 overrides


PresetFn = Callable[[dict[str, Any]], MarketPreset]   # (overrides) -> preset; pure

# The §16.2 table: sessions of the regions M14 lacks (day fractions of the
# stylised clock; tz is documentation only).
REGION_CATALOG: dict[str, Session] = {
    "SHANGHAI": Session(0.06, 0.29, tz="Asia/Shanghai", currency="CNY",
                        breaks=((0.15, 0.21),)),
    "HONGKONG": Session(0.06, 0.33, tz="Asia/Hong_Kong", currency="HKD",
                        breaks=((0.17, 0.21),)),
    "MUMBAI": Session(0.16, 0.42, tz="Asia/Kolkata", currency="INR"),
    "JOHANNESBURG": Session(0.29, 0.62, tz="Africa/Johannesburg", currency="ZAR"),
    "FRANKFURT": Session(0.30, 0.65, tz="Europe/Berlin", currency="EUR",
                         auctions=(0.48,)),
    "PARIS": Session(0.30, 0.65, tz="Europe/Paris", currency="EUR"),
    "SAOPAULO": Session(0.54, 0.84, tz="America/Sao_Paulo", currency="BRL"),
}

WORLD_KEYS: frozenset[str] = frozenset({
    "preset", "regions", "add_regions", "drop_regions", "instruments",
    "luld_band_pct", "house_flow", "overlaps", "settle_days", "latency_ms",
    "convertibility", "connect"})
RULE_KEYS: frozenset[str] = frozenset({"window", "capacity_usd", "queue",
                                       "tax_bps", "overdraft"})


def known_regions() -> set[str]:
    """Every region name a world block may use."""
    return set(regions.M14_REGIONS) | set(REGION_CATALOG) | set(regions.REGIONS)


# ---------------------------------------------------------------------------
# Lookup and merge (pure)
# ---------------------------------------------------------------------------

def ensure_builtins() -> None:
    """Register the built-in presets on the global registry (idempotent)."""
    import plugins.markets  # noqa: F401  (registers at import)
    from plugins.markets.presets import register_builtins
    register_builtins()


def identity(name: str | None) -> bool:
    """True for the identity preset ("us")."""
    return str(name or IDENTITY).strip().lower() == IDENTITY


def preset_fn(name: str) -> PresetFn:
    ensure_builtins()
    from plugins import arena
    key = str(name or "").strip().lower()
    fn = arena.market_presets.get(key)
    if fn is None:
        raise WorldError(f"world.preset {name!r} is not a registered market preset "
                         f"(known: {', '.join(sorted(arena.market_presets))})")
    return fn


def resolve(block: dict | None, env_default: str) -> MarketPreset:
    """Look up the block's preset (else `env_default`), call it, merge."""
    block = dict(block or {})
    name = str(block.get("preset") or env_default or IDENTITY).strip().lower()
    fn = preset_fn(name)
    try:
        preset = fn(dict(block))
    except Exception as exc:
        raise WorldError(f"world.preset {name!r} failed: {exc}") from exc
    if not isinstance(preset, MarketPreset):
        raise WorldError(f"world.preset {name!r} returned "
                         f"{type(preset).__name__}, not a MarketPreset")
    if identity(preset.name) or identity(name):
        return preset
    return merge(preset, block)


def _rule_from(ccy: str, raw: Mapping[str, Any],
               base: ConvertibilityRule | None) -> ConvertibilityRule:
    kw = dataclasses.asdict(base) if base is not None else {"currency": ccy}
    for key, value in raw.items():
        if key == "window":
            kw["window"] = None if value is None else (float(value[0]), float(value[1]))
        elif key in ("capacity_usd", "tax_bps"):
            kw[key] = float(value)
        elif key in ("queue", "overdraft"):
            kw[key] = bool(value)
    kw["currency"] = ccy
    if kw.get("window") is not None:
        kw["window"] = tuple(kw["window"])
    return ConvertibilityRule(**kw)


def _entry_region(entry: Mapping[str, Any]) -> str | None:
    """The region a preset entry lists in (None: FX / bonds / unknown)."""
    from plugins.instruments import regional as m14
    from plugins.instruments import world as wtab
    sym = entry.get("symbol")
    if sym in wtab.EQUITIES or sym in wtab.INDEX_FUTURES:
        return wtab.region_of(sym)
    terms = (m14.EQUITIES.get(sym) or m14.INDEX_FUTURES.get(sym)) if sym else None
    if terms:
        return terms.get("region")
    return None


def merge(preset: MarketPreset, overrides: Mapping[str, Any]) -> MarketPreset:
    """§16.1 merge: preset defaults → `world` overrides (dict keys one level
    deep; lists replace; add_/drop_regions applied last). Instruments of a
    dropped region leave with it."""
    o = dict(overrides or {})
    regs = list(o["regions"]) if "regions" in o else list(preset.regions)
    for r in o.get("add_regions") or ():
        if r not in regs:
            regs.append(r)
    drop = {str(r).upper() for r in o.get("drop_regions") or ()}
    regs = [str(r).upper() for r in regs if str(r).upper() not in drop]
    if regs and "FX" not in regs:
        regs.append("FX")
    sessions = {r: s for r, s in preset.sessions.items() if r in regs}
    for r in regs:
        if r not in sessions and r in REGION_CATALOG:
            sessions[r] = REGION_CATALOG[r]
    profiles = dict(preset.profiles)

    def _profile(r: str, **kw: Any) -> None:
        cur = profiles.get(r) or RegionProfile(r)
        profiles[r] = dataclasses.replace(cur, **kw)

    for r, v in (o.get("luld_band_pct") or {}).items():
        _profile(str(r).upper(), luld_band_pct=float(v))
    for r, v in (o.get("house_flow") or {}).items():
        _profile(str(r).upper(), house_flow=float(v))
    for r, v in (o.get("settle_days") or {}).items():
        _profile(str(r).upper(), settle_days=int(v))
    profiles = {r: p for r, p in profiles.items() if r in regs}
    overlaps = preset.overlaps
    if "overlaps" in o:
        overlaps = tuple((tuple(str(x).upper() for x in ov["regions"]),
                          float(ov.get("factor", 1.0))) for ov in o["overlaps"])
    rules = dict(preset.convertibility)
    for ccy, raw in (o.get("convertibility") or {}).items():
        rules[ccy] = _rule_from(ccy, raw, rules.get(ccy))
    connect = {k: dict(v) for k, v in preset.connect.items()}
    for k, v in (o.get("connect") or {}).items():
        connect[str(k).upper()] = {**connect.get(str(k).upper(), {}), **dict(v)}
    connect = {k: v for k, v in connect.items()
               if k in regs and str(v.get("via", "")).upper() in regs}
    latency = dict(preset.latency_ms)
    for key, ms in (o.get("latency_ms") or {}).items():
        a, b = (str(x).upper() for x in str(key).split("|"))
        latency[(a, b)] = latency[(b, a)] = float(ms)
    instruments: dict[str, dict[str, Any]] = {}
    for e in list(preset.instruments) + list(o.get("instruments") or ()):
        key = str(e.get("symbol") or e)
        instruments[key] = dict(e)
    instruments = {k: e for k, e in instruments.items()
                   if (_entry_region(e) or "FX") in regs + ["FX"]
                   and (_entry_region(e) is None or _entry_region(e) in regs)}
    holidays = {r: tuple(d) for r, d in preset.holidays.items() if r in regs}
    return dataclasses.replace(
        preset, regions=tuple(regs), sessions=sessions, profiles=profiles,
        overlaps=overlaps, convertibility=rules, connect=connect,
        latency_ms=latency, instruments=tuple(instruments.values()),
        holidays=holidays)


# ---------------------------------------------------------------------------
# Scenario-time validation and expansion (called by exchange/scenario.py)
# ---------------------------------------------------------------------------

def _check_window(where: str, value: Any) -> None:
    if value is None:
        return
    try:
        a, b = float(value[0]), float(value[1])
    except (TypeError, ValueError, IndexError):
        raise WorldError(f"{where}: window must be [open, close] day fractions") from None
    if not (0.0 <= a < b <= 1.0):
        raise WorldError(f"{where}: window must lie in [0, 1] with open < close "
                         f"(got {value})")


def validate_block(raw: Any, where: str) -> dict[str, Any]:
    """Validate a scenario `world` block; returns a copy. Errors name the key."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise WorldError(f"{where}: world must be an object")
    unknown = sorted(set(raw) - WORLD_KEYS)
    if unknown:
        raise WorldError(f"{where}: world has unknown key(s) {unknown} "
                         f"(allowed: {sorted(WORLD_KEYS)})")
    known = known_regions()
    for key in ("regions", "add_regions", "drop_regions"):
        if key in raw:
            vals = raw[key]
            if not isinstance(vals, list):
                raise WorldError(f"{where}: world.{key} must be a list of regions")
            for r in vals:
                if str(r).upper() not in known:
                    raise WorldError(f"{where}: world.{key} — unknown region {r!r}")
    for key in ("luld_band_pct", "house_flow", "settle_days"):
        if key in raw:
            if not isinstance(raw[key], dict):
                raise WorldError(f"{where}: world.{key} must be an object of region → value")
            for r, v in raw[key].items():
                if str(r).upper() not in known:
                    raise WorldError(f"{where}: world.{key} — unknown region {r!r}")
                try:
                    num = float(v)
                except (TypeError, ValueError):
                    raise WorldError(f"{where}: world.{key}[{r!r}] must be a number") from None
                if key == "settle_days" and (int(num) != num or not 0 <= num <= 5):
                    raise WorldError(f"{where}: world.settle_days[{r!r}] must be an "
                                     f"integer 0-5")
                if key == "luld_band_pct" and not 0 <= num < 1:
                    raise WorldError(f"{where}: world.luld_band_pct[{r!r}] must be in [0, 1)")
                if key == "house_flow" and num < 0:
                    raise WorldError(f"{where}: world.house_flow[{r!r}] must be >= 0")
    if "overlaps" in raw:
        if not isinstance(raw["overlaps"], list):
            raise WorldError(f"{where}: world.overlaps must be a list")
        for i, ov in enumerate(raw["overlaps"]):
            if not isinstance(ov, dict) or not isinstance(ov.get("regions"), list):
                raise WorldError(f"{where}: world.overlaps[{i}] needs regions [..] and a factor")
            for r in ov["regions"]:
                if str(r).upper() not in known:
                    raise WorldError(f"{where}: world.overlaps[{i}] — unknown region {r!r}")
    if "latency_ms" in raw:
        if not isinstance(raw["latency_ms"], dict):
            raise WorldError(f"{where}: world.latency_ms must be an object of \"A|B\" → ms")
        for k, v in raw["latency_ms"].items():
            parts = str(k).split("|")
            if len(parts) != 2 or any(p.upper() not in known for p in parts):
                raise WorldError(f"{where}: world.latency_ms key {k!r} must be "
                                 f"\"REGION|REGION\"")
            if float(v) < 0:
                raise WorldError(f"{where}: world.latency_ms[{k!r}] must be >= 0")
    if "convertibility" in raw:
        if not isinstance(raw["convertibility"], dict):
            raise WorldError(f"{where}: world.convertibility must be an object")
        ccys = {s.currency for s in REGION_CATALOG.values()} | {
            s.currency for s in regions.M14_REGIONS.values()} | {"CNH", "CHF", "AUD"}
        for ccy, rule in raw["convertibility"].items():
            here = f"{where}: world.convertibility[{ccy!r}]"
            if ccy not in ccys or ccy == config.BASE_CURRENCY:
                raise WorldError(f"{here} — unknown or uncontrollable currency")
            if not isinstance(rule, dict) or set(rule) - RULE_KEYS:
                raise WorldError(f"{here} takes only {sorted(RULE_KEYS)}")
            if "window" in rule:
                _check_window(here, rule["window"])
    if "connect" in raw:
        if not isinstance(raw["connect"], dict):
            raise WorldError(f"{where}: world.connect must be an object")
        for r, c in raw["connect"].items():
            if str(r).upper() not in known or not isinstance(c, dict) \
                    or str(c.get("via", "")).upper() not in known:
                raise WorldError(f"{where}: world.connect[{r!r}] needs a known "
                                 f"region and a known 'via'")
    if "instruments" in raw:
        if not isinstance(raw["instruments"], list):
            raise WorldError(f"{where}: world.instruments must be a list")
    return dict(raw)


def expand_raw(raw: dict[str, Any], flags: dict[str, bool],
               where: str) -> tuple[MarketPreset | None, dict[str, Any]]:
    """Scenario-time half (called by scenario.from_dict BEFORE the other
    blocks are validated). Returns (preset or None, the validated block).

    Sets flags["regions_enabled"] for a non-`us` preset; rejects a file that
    turns it off explicitly next to world_enabled."""
    block = validate_block(raw.get("world"), where)
    if not flags.get(FLAG):
        if block:
            logger.warning("%s: a 'world' block is present but the flag "
                           "world_enabled is off - block ignored", where)
        return None, block
    preset = resolve(block, config.WORLD_PRESET)
    if identity(preset.name):
        return preset, block
    explicit = (raw.get("flags") or {}).get("regions_enabled")
    if explicit is not None and not bool(explicit):
        raise WorldError(f"{where}: world_enabled implies regions_enabled; "
                         f"remove regions_enabled:false")
    flags["regions_enabled"] = True
    return preset, block


def merged_blocks(preset: MarketPreset, raw: dict[str, Any]
                  ) -> dict[str, Any]:
    """The preset's instruments / holidays / fx / curves under the scenario's
    top-level blocks (the scenario wins on a duplicate symbol, region or
    currency). Pure; the caller validates the result."""
    from plugins.instruments import world as wtab
    top_instr = list(raw.get("instruments") or [])
    top_syms = {e.get("symbol") for e in top_instr if isinstance(e, dict)}
    instruments = [wtab.normalise(e) if wtab.is_entry(e) else dict(e)
                   for e in preset.instruments if e.get("symbol") not in top_syms]
    instruments += [wtab.normalise(e) if wtab.is_entry(e) else dict(e)
                    for e in top_instr]
    holidays = {r: list(d) for r, d in preset.holidays.items()}
    holidays.update({str(r).upper(): list(d)
                     for r, d in (raw.get("holidays") or {}).items()})
    fx = dict(preset.fx_anchors)
    fx.update(raw.get("fx") or {})
    curves = {c: dict(v) for c, v in preset.curves.items()}
    curves.update(raw.get("curves") or {})
    return {"instruments": instruments, "holidays": holidays, "fx": fx,
            "curves": curves}


# ---------------------------------------------------------------------------
# The venue's world engine
# ---------------------------------------------------------------------------

class WorldEngine:
    """M16 venue state (module docstring). Inert unless a week turns
    world_enabled on with a non-identity preset."""

    def __init__(self, server: Any) -> None:
        from exchange.convertibility import ConvertibilityEngine
        self.s = server
        self.active: bool = False
        self.preset: MarketPreset | None = None
        self.profiles: dict[str, RegionProfile] = {}
        self.conv = ConvertibilityEngine(server)
        # Connect (§16.7): shadow region → {"via", "daily_quota_ccy"}.
        self.connect: dict[str, dict[str, Any]] = {}
        self.connect_used: dict[str, float] = {}
        self.connect_halt_until: int = -1
        self.connect_rejects: dict[str, int] = {}
        # Previous regional close per symbol (daily ±10% limit).
        self.prev_close: dict[str, float] = {}
        # Symbols this engine took off a global venue (regions not in play),
        # handed back on deactivation: sym → (book, engine, ref).
        self._parked: dict[str, tuple[Any, Any, float]] = {}
        self._phases: dict[str, str] = {}
        self._last_publish: int = -1
        self._to_delist: list[str] = []
        self.releasing: bool = False
        self.devaluations: list[dict[str, Any]] = []
        self.controls: list[dict[str, Any]] = []

    # -- configuration -----------------------------------------------------

    def configure(self, scen: Any) -> None:
        """set_scenario / boot, BEFORE anything else: switch on or off.

        Raises WorldError (and leaves the previous world in force) if the
        week's preset cannot be installed."""
        preset = getattr(scen, "world_preset", None)
        on = bool(scen.flag(FLAG)) and preset is not None and not identity(preset.name)
        if not on:
            if self.active:
                self.deactivate()
            self.preset = preset if scen.flag(FLAG) else None
            return
        from plugins.instruments import world as wtab
        previous = (dict(regions.REGIONS), self.active)
        try:
            if self.active:
                self._unregister()
            for r in preset.regions:
                if r == "FX" or r in regions.M14_REGIONS:
                    continue
                sess = preset.sessions.get(r) or REGION_CATALOG.get(r)
                if sess is None:
                    raise WorldError(f"world preset {preset.name}: no session for "
                                     f"region {r}")
                regions.register(r, sess, currency=sess.currency, replace=True)
            wtab.install(settle_days={r: p.settle_days
                                      for r, p in preset.profiles.items()})
        except Exception as exc:
            regions.REGIONS.clear()
            regions.REGIONS.update(previous[0])
            if not previous[1]:
                regions.unregister_all_dynamic()
                wtab.uninstall()
            if isinstance(exc, WorldError):
                raise
            raise WorldError(f"world preset {preset.name}: {exc}") from exc
        import exchange.local_settlement as local_settlement
        local_settlement.PUBLISH = True
        self.preset = preset
        self.profiles = dict(preset.profiles)
        self.conv.configure(preset.convertibility)
        self.connect = {k: dict(v) for k, v in preset.connect.items()}
        self.connect_used = {k: 0.0 for k in self.connect}
        self.connect_halt_until = -1
        self.connect_rejects = {}
        self._phases = {}
        self._last_publish = -1
        self.devaluations, self.controls = [], []
        self.active = True
        logger.info("WORLD ON  preset=%s  regions=%s", preset.name,
                    ",".join(preset.regions))

    def _unregister(self) -> None:
        from plugins.instruments import world as wtab
        regions.unregister_all_dynamic()
        wtab.uninstall()

    def deactivate(self) -> None:
        """Unlist the §16.4 names (settled at the mark by flush()), give back
        parked books, unregister regions, clear rules."""
        from plugins.instruments import world as wtab
        import exchange.local_settlement as local_settlement
        self._to_delist = [sym for sym in self.s.books if sym in wtab.ALL_SYMBOLS
                           or sym in wtab.SPOTS]
        for sym, (book, engine, ref) in self._parked.items():
            self.s.books[sym] = book
            self.s.price_engines[sym] = engine
            self.s.ref_prices[sym] = ref
            self.s.specs.refresh(sym)
        self._parked = {}
        self.conv.configure({})
        self.connect, self.connect_used = {}, {}
        self.profiles = {}
        self.active = False
        local_settlement.PUBLISH = False
        self._unregister()
        logger.info("WORLD OFF")

    async def flush(self) -> list[str]:
        """Settle and delist what deactivate() marked (async half)."""
        gone, self._to_delist = self._to_delist, []
        done = []
        for sym in gone:
            if sym not in self.s.books:
                continue
            try:
                await self.s.settlement.expire(sym, self.s.specs[sym], reason="delist")
                done.append(sym)
            except Exception:
                logger.exception("WORLD: delisting %s failed", sym)
        return done

    def after_listing(self) -> None:
        """After set_scenario listed the week: seed the new currencies'
        ledger rates and apply the regions-in-play venue filter."""
        if not self.active:
            return
        self.seed_ledger()
        self.apply_venue_filter()

    def seed_ledger(self) -> None:
        """Give every preset currency a ledger rate from the first fill on."""
        from plugins.instruments import world as wtab
        from plugins.instruments.fx_integration import anchor_base
        scen = getattr(self.s, "scenario", None)
        for pair, (b, q, _) in wtab.FX_PAIRS.items():
            ccy = q if b == config.BASE_CURRENCY else b
            px = (self.s.ref_prices.get(pair) or self.s.registry.prices.get(pair))
            if not px:
                try:
                    px = anchor_base(pair, scen)
                except Exception:
                    continue
            try:
                self.s.fx.set_from_pair(pair, float(px))
            except Exception:
                try:
                    self.s.fx.set_rate(ccy, 1.0 / float(px))
                except Exception:
                    logger.exception("WORLD: cannot seed %s", ccy)
        self._sync_cny()
        for ccy, pair in (("EUR", "EURUSD"), ("GBP", "GBPUSD"), ("JPY", "USDJPY"),
                          ("CHF", "USDCHF"), ("AUD", "AUDUSD")):
            if self.s.fx.has_rate(ccy):
                continue
            try:
                self.s.fx.set_from_pair(pair, float(
                    self.s.ref_prices.get(pair) or anchor_base(pair, scen)))
            except Exception:
                pass

    def _sync_cny(self) -> None:
        """CNY balances are valued at the CNH rate (one-rate simplification)."""
        if self.s.fx.has_rate("CNH"):
            try:
                self.s.fx.set_rate("CNY", self.s.fx.rate_to_base("CNH"))
            except Exception:
                pass

    def apply_venue_filter(self) -> list[str]:
        """A global venue lists only instruments whose region is in play
        (plus FX) while a world week is active (§16.3). Parked, not lost."""
        if not self.active:
            return []
        allowed = set(self.regions_in_play()) | {"FX"}
        gone = []
        for sym in list(self.s.books):
            if self.s.regions.region_of(sym) in allowed:
                continue
            self._parked[sym] = (self.s.books[sym], self.s.price_engines.get(sym),
                                 float(self.s.ref_prices.get(sym) or 0.0))
            self.s._unlist(sym)
            gone.append(sym)
        if gone:
            logger.info("WORLD %s — not in play: %s", self.preset.name, ", ".join(gone))
        return gone

    # -- queries -------------------------------------------------------------

    def regions_in_play(self) -> tuple[str, ...]:
        return tuple(self.preset.regions) if (self.active and self.preset) else ()

    def profile(self, region: str) -> RegionProfile | None:
        return self.profiles.get(region)

    def luld_for(self, symbol: str) -> float:
        """The region's collar, else config.LULD_BAND_PCT."""
        if not self.active:
            return config.LULD_BAND_PCT
        p = self.profiles.get(self.s.regions.region_of(symbol))
        if p is not None and p.luld_band_pct is not None:
            return float(p.luld_band_pct)
        return config.LULD_BAND_PCT

    def band_reference(self, symbol: str, ref: float | None) -> float | None:
        """§16.7: a daily-limit name's band is measured from the previous
        regional close, every other name's from the rolling mark."""
        if not self.active:
            return ref
        spec = self.s.specs[symbol]
        if spec.params.get("limit_mode") == "daily":
            return self.prev_close.get(symbol) or ref
        return ref

    def flow_factor(self, region: str, tick_in_day: int) -> float:
        """house_flow[region] × the largest overlap factor among overlaps
        containing `region` whose regions are all open at tick_in_day."""
        p = self.profiles.get(region)
        base = float(p.house_flow) if p is not None else 1.0
        best = 1.0
        if self.preset is not None:
            for regs, factor in self.preset.overlaps:
                if region in regs and all(
                        r in regions.REGIONS and regions.is_open(r, tick_in_day)
                        for r in regs):
                    best = max(best, float(factor))
        return base * best

    def spillover_targets(self, region: str, pct: float) -> list[tuple[str, float]]:
        """(symbol, move) for every equity / index series of an in-play
        region that is asleep when `region`'s shock fires (follow the sun;
        config.WORLD_SPILLOVER, decided by the agent)."""
        k = float(getattr(config, "WORLD_SPILLOVER", 0.0) or 0.0)
        if not (self.active and k):
            return []
        from plugins.instruments import regional as m14
        s = self.s
        out: dict[str, float] = {}
        asleep = {r for r in self.regions_in_play()
                  if r not in (region, "FX") and r in regions.REGIONS
                  and s.regions.phase_of(r) in regions.ASLEEP_PHASES}
        for sym in list(s.books):
            spec = s.specs[sym]
            if s.regions.region_of(sym) not in asleep or m14.is_adr(spec):
                continue
            if spec.asset_class == "equity":
                out[sym] = k * pct
            elif (spec.asset_class == "future" and spec.underlying
                  and spec.underlying not in s.books
                  and spec.underlying in s.registry.securities):
                s._ensure_series_engine(spec.underlying)
                out[spec.underlying] = k * pct
        return list(out.items())

    def settle_days_for(self, spec: Any) -> int:
        p = self.profiles.get(regions.region_of_spec(spec))
        return int(p.settle_days) if p is not None else 0

    def break_auction(self, region: str) -> bool:
        p = self.profiles.get(region)
        return bool(p and p.break_auction)

    def latency_override(self, a: str, b: str) -> float | None:
        if self.preset is None:
            return None
        return self.preset.latency_ms.get((a, b))

    # -- Connect (§16.7) --------------------------------------------------------

    def _connect_of(self, spec: Any) -> tuple[str, dict[str, Any]] | None:
        region = regions.region_of_spec(spec)
        entry = self.connect.get(region)
        return (region, entry) if entry else None

    def _both_open(self, a: str, b: str, st: int) -> bool:
        reg = self.s.regions
        return reg.phase_of(a, st) == "open" and reg.phase_of(b, st) == "open"

    def _next_both_open(self, a: str, b: str, st: int) -> int | None:
        tpd = regions.ticks_per_day()
        start = max(st + 1, self.connect_halt_until)
        for t in range(start, start + 4 * tpd):
            if self._both_open(a, b, t):
                return t
        return None

    def connect_gate(self, spec: Any, msg: Any) -> ErrorMsg | None:
        c = self._connect_of(spec)
        if c is None:
            return None
        shadow, entry = c
        via = str(entry.get("via", "HONGKONG")).upper()
        st = self.s.regions.session_tick()
        halted = st < self.connect_halt_until
        if halted or not self._both_open(shadow, via, st):
            nxt = self._next_both_open(shadow, via, st)
            self.connect_rejects["CONNECT_CLOSED"] = \
                self.connect_rejects.get("CONNECT_CLOSED", 0) + 1
            if halted:
                self.connect_rejects["CONNECT_CLOSED_HALT"] = \
                    self.connect_rejects.get("CONNECT_CLOSED_HALT", 0) + 1
            why = "halted" if halted else f"{via} and {shadow} are not both open"
            return ErrorMsg(code="CONNECT_CLOSED", message=(
                f"{msg.symbol} trades through {via}–{shadow} Connect, which is "
                f"closed ({why})"
                + (f" — reopens at session tick {nxt}" if nxt is not None else "")))
        owner = self.s.portfolios.get(msg.team_id)
        local = getattr(owner, "role", "") == "broker"     # the local side (on_fill)
        if msg.side == "buy" and not local:
            quota = float(entry.get("daily_quota_ccy") or 0.0)
            price = float(msg.price or self.s.ref_prices.get(msg.symbol) or 0.0)
            want = int(msg.quantity) * price * spec.multiplier
            used = self.connect_used.get(shadow, 0.0)
            if quota and used + want > quota + 1e-6:
                self.connect_rejects["CONNECT_QUOTA"] = \
                    self.connect_rejects.get("CONNECT_QUOTA", 0) + 1
                return ErrorMsg(code="CONNECT_QUOTA", message=(
                    f"Northbound {shadow} daily quota exhausted: "
                    f"{used:,.0f} of {quota:,.0f} {spec.currency} used, this "
                    f"buy needs {want:,.0f} — sells are always allowed"))
        return None

    # -- order entry / fills -----------------------------------------------------

    def gate(self, team_id: str, spec: Any, msg: Any,
             portfolio: Any) -> ErrorMsg | str | None:
        """Connect, then convertibility (§16.5, §16.7)."""
        if not self.active:
            return None
        # (Connect is checked earlier, before the region gate — server.py.)
        return self.conv.gate(team_id, spec, msg, portfolio)

    def on_fill(self, trade: Any, spec: Any, buyer: Any, seller: Any) -> None:
        if not self.active:
            return
        c = self._connect_of(spec) if self.connect else None
        if c is not None:
            n = float(trade.price) * int(trade.quantity) * spec.multiplier
            # Northbound flow = buys minus sells by FOREIGN participants. The
            # market makers (role "broker": the house desk, a student broker)
            # stand for the local side of the shadow market, so only the
            # other side of their fills counts (simplification, §16.7).
            if buyer is not None and getattr(buyer, "role", "") != "broker":
                self.connect_used[c[0]] = self.connect_used.get(c[0], 0.0) + n
            if seller is not None and getattr(seller, "role", "") != "broker":
                self.connect_used[c[0]] = self.connect_used.get(c[0], 0.0) - n
        if self.conv.rules and spec.asset_class == "fx":
            self.conv.apply_tax(buyer, spec, "buy", trade.price, trade.quantity)
            self.conv.apply_tax(seller, spec, "sell", trade.price, trade.quantity)

    # -- the tick ------------------------------------------------------------------

    def on_open(self) -> None:
        """The block opened: fresh Connect quota and phase tracking."""
        if not self.active:
            return
        self.connect_used = {k: 0.0 for k in self.connect}
        self._phases = {}
        self._last_publish = -1
        for sym in self.s.books:
            if self.s.specs[sym].params.get("limit_mode") == "daily":
                self.prev_close[sym] = float(self.s.ref_prices.get(sym) or 0.0)

    async def on_tick(self) -> None:
        if not (self.active and self.s.session_open):
            return
        st = self.s.regions.session_tick()
        changed = False
        for r in self.regions_in_play():
            if r not in regions.REGIONS:
                continue
            ph = self.s.regions.phases.get(r) or self.s.regions.phase_of(r, st)
            old = self._phases.get(r)
            if ph == old:
                continue
            self._phases[r] = ph
            changed = True
            if r in self.connect and ph == "open" and old in ("preopen", "closed", None):
                self.connect_used[r] = 0.0            # reset at the shadow's open
            if ph == "closed" and old not in (None, "closed"):
                for sym in self.s.books:
                    if self.s.regions.region_of(sym) == r:
                        self.prev_close[sym] = float(self.s.ref_prices.get(sym) or 0.0)
        self._sync_cny()
        await self.conv.on_tick()
        every = max(1, int(config.REGION_PUBLISH_TICKS))
        if changed or self._last_publish < 0 or st - self._last_publish >= every:
            self._last_publish = st
            await self.publish()

    def status(self) -> dict[str, Any]:
        """WORLD_STATUS payload (§16.8)."""
        if self.preset is None:
            return {}
        st = self.s.regions.session_tick()
        tpd = regions.ticks_per_day()
        connect = {}
        for r, e in self.connect.items():
            via = str(e.get("via", "")).upper()
            connect[r] = {"via": via, "quota": float(e.get("daily_quota_ccy") or 0.0),
                          "used": round(self.connect_used.get(r, 0.0), 2),
                          "open": (st >= self.connect_halt_until
                                   and self._both_open(r, via, st)),
                          "halted_until": (self.connect_halt_until
                                           if self.connect_halt_until > st else None)}
        lagged = sorted(sym for sym in self.s.books
                        if self.s.specs[sym].settlement == "cash_tn")
        return {
            "preset": self.preset.name, "label": self.preset.label,
            "regions": list(self.regions_in_play()),
            "session_tick": st, "tick_in_day": st % tpd,
            "convertibility": self.conv.status(),
            "connect": connect,
            "profiles": {r: dataclasses.asdict(p) for r, p in self.profiles.items()},
            "flow": {r: round(self.flow_factor(r, st % tpd), 3)
                     for r in self.regions_in_play() if r != "FX"},
            "lagged": {sym: int(self.s.specs[sym].params.get("settle_days", 0))
                       for sym in lagged},
            "devaluations": list(self.devaluations[-10:]),
        }

    async def publish(self) -> None:
        await self.s._broadcast(SessionEvent(
            event="WORLD_STATUS",
            message=f"World: {self.preset.label if self.preset else ''}",
            data=self.status()))

    # -- events (§16.8) ---------------------------------------------------------------

    async def fire_event(self, event: Any) -> None:
        if not self.active:
            logger.warning("WORLD: %s ignored — no world week", event.kind)
            return
        if event.kind == "devaluation":
            await self._devaluation(event)
        elif event.kind == "capital_control":
            await self._capital_control(event)
        elif event.kind == "connect_halt":
            st = self.s.regions.session_tick()
            n = int(event.extra.get("duration_ticks", 60))
            self.connect_halt_until = st + n
            await self.s._broadcast(SessionEvent(
                event="CALENDAR_EVENT",
                message=f"Connect halted for {n} ticks",
                data={"kind": "connect_halt", "duration_ticks": n,
                      "until_session_tick": self.connect_halt_until,
                      "tick": self.s.tick}))
            await self.publish()

    def _set_level(self, sym: str, new: float) -> None:
        s = self.s
        new = max(0.0001, float(new))
        s.registry.prices[sym] = new
        if sym in s.registry.securities:
            s.registry.securities[sym]["current_price"] = new
        engine = s.price_engines.get(sym)
        if engine is not None:
            engine.impact_buffer = 0.0
            engine.update_fair_value(new)
            s.ref_prices[sym] = engine.market_price
        else:
            s.ref_prices[sym] = new
        s._internal_ref.pop(sym, None)

    async def _devaluation(self, event: Any) -> None:
        from plugins.instruments import fx
        s = self.s
        ccy = str(event.currency or event.extra.get("currency") or "")
        pct = min(0.9, max(0.0, float(event.extra.get("pct", 0.0))))
        if not ccy or pct <= 0:
            return
        moved: dict[str, list[float]] = {}
        pairs = []
        for sym, spec in [(sym, s.specs[sym]) for sym in list(s.books)]:
            if spec.asset_class != "fx" or spec.params.get("pair_kind", "spot") != "spot":
                continue
            b, q = spec.params.get("base_ccy"), spec.params.get("quote_ccy")
            if config.BASE_CURRENCY not in (b, q) or ccy not in (b, q):
                continue
            factor = 1.0 / (1.0 - pct) if q == ccy else (1.0 - pct)
            old = float(s.ref_prices.get(sym) or s.registry.prices.get(sym) or 0.0)
            if old <= 0:
                continue
            # A devaluation gaps through resting quotes: the venue pulls the
            # pair's book so stale quotes cannot drag the mark back.
            for tid in list(s.portfolios):
                await s._cancel_resting_orders(tid, reason=f"{ccy} devaluation",
                                               symbol=sym)
            self._set_level(sym, old * factor)
            fund = s.registry.prices.get(sym)
            moved[sym] = [round(old, 6), round(float(s.ref_prices[sym]), 6)]
            pairs.append(sym)
            try:
                s.fx.set_from_pair(sym, float(s.ref_prices[sym]))
            except Exception:
                logger.exception("WORLD: ledger update for %s failed", sym)
            del fund
        # NDFs on those pairs follow; crosses re-derive.
        for sym in list(s.books):
            spec = s.specs[sym]
            if fx.is_ndf(spec) and spec.underlying in moved:
                o, n = moved[spec.underlying]
                old = float(s.ref_prices.get(sym) or 0.0)
                if old > 0 and o > 0:
                    for tid in list(s.portfolios):        # stale quotes go too
                        await s._cancel_resting_orders(
                            tid, reason=f"{ccy} devaluation", symbol=sym)
                    self._set_level(sym, old * n / o)
                    moved[sym] = [round(old, 6), round(float(s.ref_prices[sym]), 6)]
        try:
            s.fx_engine.sync_crosses()
        except Exception:
            pass
        self._sync_cny()
        # Local equities: ramp by equity_pct in local terms (exporters up).
        eq = float(event.extra.get("equity_pct", 0.0) or 0.0)
        affected = []
        if eq:
            home = {r for r, sess in regions.REGIONS.items()
                    if sess.currency == ccy and not sess.always_open}
            for sym in list(s.books):
                spec = s.specs[sym]
                if spec.asset_class != "equity" or s.regions.region_of(sym) not in home:
                    continue
                engine = s._ramp_engine(sym)
                if engine is None:
                    continue
                start = engine.fair_value
                if s.regions.is_frozen(sym):
                    start = float(s.registry.prices.get(sym) or start)
                s.calendar.start_ramp(sym, start, eq, label=f"devaluation@{event.tick}")
                affected.append(sym)
        old_rate = new_rate = None
        main = f"USD{ccy}"
        if main in moved:
            old_rate, new_rate = moved[main]
        rec = {"currency": ccy, "pct": pct, "old_rate": old_rate,
               "new_rate": new_rate, "session_tick": s.regions.session_tick(),
               "tick": s.tick, "moved": moved, "equities": affected}
        self.devaluations.append(rec)
        credit = getattr(s, "credit_derivs", None)      # M21: the sovereign CDS
        if credit is not None and credit.active:
            await credit.on_devaluation(ccy, pct, key=(
                "devaluation", ccy, int(event.tick), int(s.session_open_tick)))
        logger.warning("DEVALUATION %s %.1f%%  %s", ccy, pct * 100,
                       "  ".join(f"{k} {v[0]}→{v[1]}" for k, v in moved.items()))
        await s._broadcast(SessionEvent(
            event="DEVALUATION",
            message=f"{ccy} devalued {pct:.0%}" + (
                f" — USD{ccy} {old_rate:g} → {new_rate:g}" if old_rate else ""),
            data=rec))
        for sym in moved:
            if sym in s.books:
                await s._broadcast(s._make_snapshot(sym, s.books[sym]))
        for p in s.portfolios.values():
            ws = s.clients.get(p.team_id)
            if ws:
                await s._send(ws, p.to_message(s.ref_prices, s.specs))
        await self.publish()

    async def _capital_control(self, event: Any) -> None:
        ccy = str(event.currency or event.extra.get("currency") or "")
        if not ccy:
            return
        old = self.conv.rules.get(ccy)
        raw: dict[str, Any] = {"window": event.extra.get("window_frac")}
        for key in ("tax_bps", "capacity_usd", "queue"):
            if key in event.extra:
                raw[key] = event.extra[key]
        rule = _rule_from(ccy, raw, old)
        self.conv.set_rule(ccy, rule)
        rec = {"currency": ccy, "window": list(rule.window) if rule.window else None,
               "tax_bps": rule.tax_bps, "capacity_usd": rule.capacity_usd,
               "queue": rule.queue, "session_tick": self.s.regions.session_tick(),
               "tick": self.s.tick}
        self.controls.append(rec)
        logger.warning("CAPITAL CONTROL %s window=%s tax=%sbp", ccy, rec["window"],
                       rule.tax_bps)
        await self.s._broadcast(SessionEvent(
            event="CAPITAL_CONTROL",
            message=(f"{ccy} capital controls: "
                     + ("convertibility SHUT" if rule.window is None else
                        f"window {rule.window[0]:.2f}-{rule.window[1]:.2f} of the day")
                     + (f", {rule.tax_bps:g} bp levy" if rule.tax_bps else "")),
            data=rec))
        await self.publish()


__all__ = ["WorldEngine", "MarketPreset", "RegionProfile", "ConvertibilityRule",
           "REGION_CATALOG", "resolve", "merge", "identity", "WorldError",
           "expand_raw", "merged_blocks"]
