"""
Shared pytest fixtures.

The exchange restores season state from SEASON_PATH the moment an
ExchangeServer is constructed (that is the point of a season). Without
isolation, any real data/season.json on the machine would leak starting
capital and positions into every test that builds a server. This redirects
season persistence to a throwaway directory for the whole test run.
"""

# In the student template the engine lives under engine/ — make it importable.
import pathlib as _pathlib
import sys as _sys
_engine = _pathlib.Path(__file__).resolve().parent.parent / "engine"
if _engine.is_dir() and str(_engine) not in _sys.path:
    _sys.path.insert(0, str(_engine))
del _pathlib, _sys, _engine

import os
import tempfile

# Must be set BEFORE plugins.securities.defaults is first imported: a real
# data/base_prices.json (make sync-prices) would otherwise re-level every
# security at import time and break tests that assume the static bases.
os.environ["BASE_PRICES_PATH"] = os.path.join(
    tempfile.gettempdir(), "algoarena-tests-no-base-prices.json")

import pytest

import exchange.persistence as persistence


@pytest.fixture(autouse=True)
def _isolate_season_state(monkeypatch, tmp_path_factory):
    """Point season persistence at a per-test temporary file."""
    d = tmp_path_factory.mktemp("season")
    monkeypatch.setattr(persistence, "SEASON_PATH", str(d / "season.json"))
    yield


@pytest.fixture(autouse=True)
def _no_session_recording(monkeypatch, tmp_path_factory):
    """Keep test recordings out of the repo's sessions/ directory.

    set_week now rolls a per-week tape whenever config.RECORD_WEEKS is on
    (the hosted default), so without this every test that switches weeks
    would litter sessions/. Tests that are ABOUT recording re-enable the
    flags in their own fixtures, which run after this one.
    """
    import exchange.config as config
    monkeypatch.setattr(config, "RECORD_WEEKS", False)
    monkeypatch.setattr(
        config, "SESSIONS_DIR",
        str(tmp_path_factory.mktemp("sessions")))
    yield


@pytest.fixture(autouse=True)
def _no_scenario_env(monkeypatch):
    """Tests must not inherit a week from the developer's shell."""
    monkeypatch.delenv("GAME_WEEK", raising=False)
    monkeypatch.delenv("SCENARIO_PATH", raising=False)
    yield


@pytest.fixture(autouse=True)
def _no_luld_band(monkeypatch):
    """Disable the LULD price collar for tests by default.

    Most tests pick arbitrary price levels (100.0 on a symbol whose mark
    is 217) and are about quotas, futures, or matching — not the collar.
    The collar's own tests set LULD_BAND_PCT back explicitly.
    """
    import exchange.config as config
    monkeypatch.setattr(config, "LULD_BAND_PCT", 0.0)
    yield


@pytest.fixture(autouse=True)
def _no_commodity_leak():
    """Drop M9 commodity listings from the global registry after each test.

    A scenario with commodities_enabled registers CL/GC/NG on the shared
    `arena` registry; every ExchangeServer built afterwards in the same
    process would then list them too, which would change unrelated tests.
    """
    yield
    from plugins import arena
    import plugins.instruments.commodities as commodities
    commodities.unregister_all(arena)
    commodities.set_clock(None)


@pytest.fixture(autouse=True)
def _no_rates_leak():
    """Drop M10 rates state from the global registry after each test.

    A rates week installs a curve on the registry's shared MarketState,
    hands it to every pricer as params["market"] and lists bonds; every
    ExchangeServer built afterwards in the same process would inherit all
    of it.
    """
    yield
    from plugins import arena
    import plugins.instruments.rates_integration as rates_integration
    rates_integration.unregister_all(arena)
    ms = getattr(arena, "market_state", None)
    if ms is not None:
        ms.reset()
    arena.set_params({})


@pytest.fixture(autouse=True)
def _no_fx_leak():
    """M11: every test starts and ends with a fresh FX ledger and no FX
    listings on the shared registry (a scenario with fx_enabled registers
    the pairs, SX5E1 and BUND10Y process-wide, like the commodities)."""
    import exchange.fx_ledger as fx_ledger
    fx_ledger.install(fx_ledger.FXLedger())
    yield
    fx_ledger.install(fx_ledger.FXLedger())
    try:
        from plugins import arena
        import plugins.instruments.fx_integration as fx_integration
    except ImportError:
        return
    fx_integration.unregister_all(arena)


@pytest.fixture(autouse=True)
def _no_derivative_leak():
    """Drop M12 option/swap listings from the global registry after each test.

    Same reason as _no_commodity_leak: a scenario with options_enabled
    registers its chain on the shared `arena` registry, and every server
    built afterwards would list those contracts too.
    """
    yield
    from plugins import arena
    for sym in [s for s, e in arena.securities.items()
                if getattr(e.get("spec"), "asset_class", None) in ("option", "swap")]:
        arena.unregister_security(sym)


@pytest.fixture(autouse=True)
def _no_securitized_leak():
    """M13: drop MBS pools / ABS tranches (and their DV01 sources) from the
    global registry after each test — a securitized week registers them on
    the shared `arena` registry like the bonds."""
    yield
    from plugins import arena
    import exchange.instruments as instruments
    import plugins.instruments.securitized as securitized
    for sym in [s for s in arena.securities if securitized.handles(arena.spec_for(s))]:
        instruments.DV01_SOURCES.pop(sym, None)
    securitized.unregister_all(arena)


@pytest.fixture(autouse=True)
def _no_credit_leak():
    """M21: drop CDS and index listings from the global registry after each
    test (a credit week registers them process-wide like the bonds; the
    shared MarketState's credit state is reset by _no_rates_leak)."""
    yield
    from plugins import arena
    import plugins.instruments.credit_integration as credit_integration
    credit_integration.unregister_all(arena)


@pytest.fixture(autouse=True)
def _no_hybrids_leak():
    """M25: drop convertibles and preferreds from the global registry after
    each test (a hybrid week registers them process-wide like the bonds; the
    shared MarketState is reset by _no_rates_leak)."""
    yield
    from plugins import arena
    import plugins.instruments.hybrids as hybrids
    hybrids.unregister_all(arena)


@pytest.fixture(autouse=True)
def _no_vol_products_leak():
    """M23: drop ARENA_VIX, VX1/VX2 and the variance swaps from the global
    registry after each test (a vol week registers them process-wide)."""
    yield
    from plugins import arena
    for sym in [s for s, e in arena.securities.items()
                if s == "ARENA_VIX" or getattr(e.get("spec"), "asset_class", None) == "varswap"
                or (getattr(e.get("spec"), "params", None) or {}).get("vx")]:
        arena.unregister_security(sym)


@pytest.fixture(autouse=True)
def _no_regional_leak():
    """M14: drop the world-market listings (SONY, SONY_US, N225_1,
    FTSE100_1 and their index series) from the global registry after each
    test — a regions week registers them process-wide like the others."""
    yield
    from plugins import arena
    import plugins.instruments.regional as regional
    regional.unregister_all(arena)


@pytest.fixture(autouse=True)
def _no_world_leak():
    """M16: a world week registers regions (exchange/regions.REGIONS), merges
    the §16.4 tables into regional / fx / fx_math and registers its names on
    the shared registry — all process-wide. Put everything back after each
    test, and drop market presets a test registered."""
    yield
    from plugins import arena
    import exchange.local_settlement as local_settlement
    import exchange.regions as regions
    import plugins.instruments.world as wtab
    for sym in list(arena.securities):
        if sym in wtab.ALL_SYMBOLS or sym in wtab.SPOTS:
            arena.unregister_security(sym)
    wtab.uninstall()
    regions.unregister_all_dynamic()
    local_settlement.PUBLISH = False
    from plugins.markets.presets import BUILTINS
    for name in list(arena.market_presets):
        if name not in BUILTINS:
            arena.market_presets.pop(name, None)


@pytest.fixture(autouse=True)
def _no_etf_leak():
    """M22: drop ETF listings (and the shared cash-per-share table) from the
    global registry after each test — an ETF week registers them
    process-wide like the bonds."""
    yield
    from plugins import arena
    import plugins.instruments.etf as etf
    etf.unregister_all(arena)


@pytest.fixture(autouse=True)
def _no_funding_leak():
    """M24: drop repo books, bills/CP/TIPS and the MMF spec from the global
    registry after each test, and forget the process-wide hooks (the
    PORTFOLIO_EXTRAS list, the MMF owner and its NAV table)."""
    yield
    from plugins import arena
    import exchange.instruments as instruments
    import exchange.mmf as mmf_engine
    import plugins.instruments.mmf as mmf
    import plugins.instruments.repo as repo
    repo.unregister_all(arena)
    for sym in ("TBILL_1M", "TBILL_3M", "CP_CORP_D_1M", "TIPS10Y", mmf.SYMBOL):
        if sym in arena.securities:
            arena.unregister_security(sym)
    instruments.PORTFOLIO_EXTRAS.clear()
    mmf_engine._OWNER.clear()
    mmf.NAV.clear()
    ms = getattr(arena, "market_state", None)
    if ms is not None:
        ms.funding = None
        ms.inflation = None


@pytest.fixture(autouse=True)
def _no_note_leak():
    """M26: drop structured-note listings from the global registry after
    each test (a structured week registers them process-wide)."""
    yield
    from plugins import arena
    for sym in [s for s, e in arena.securities.items()
                if getattr(e.get("spec"), "asset_class", None) == "note"]:
        arena.unregister_security(sym)


@pytest.fixture(autouse=True)
def _no_headless_arena_leak(monkeypatch):
    """sim.arena.HeadlessArena overrides process-wide config while it runs
    (no recording, no wall-clock latency or region matrix, short halts, its
    own house ids, roster and season file) and puts it back in close(). A
    test that builds an arena without closing it — main's week-9/10 tests
    (test_mlalpha, test_headlines) do — would leave e.g. an empty
    REGION_LATENCY_MS behind for every later test. Snapshot those globals at
    test start; monkeypatch restores them at teardown."""
    import exchange.config as config
    for attr in ("RECORD_SESSIONS", "LATENCY_MS_DEFAULT", "LATENCY_MS_COLOCATED",
                 "REGION_LATENCY_MS", "HOUSE_TEAM_IDS", "HYBRID_HOUSE_IDS",
                 "HALT_DURATION_SEC", "ROSTER_PATH", "SEASON_PERSIST"):
        if hasattr(config, attr):
            monkeypatch.setattr(config, attr, getattr(config, attr))
    yield
