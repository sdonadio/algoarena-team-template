"""
exchange/vol_state.py — the venue's implied-volatility surfaces (M12 §12.1).

One :class:`~plugins.curves.vol.VolSurface` per option underlying, owned by
the venue and read by the option pricer, the span_lite margin scan, the
broker and the dashboard. Nothing here runs unless a scenario enables
``options_enabled``: with the flag off the state is empty and every method
is a no-op, so the equity path is untouched.

Where a surface's ATM level comes from, in order:

1. The scenario ``vol`` block (``{"NVDA": {"atm": 0.55, "skew": -0.10, …}}``)
   — the teacher's override, fixed for the week.
2. ``ARENA10`` only: the ``VIX`` series when one is priced on the registry
   (``broker/feeds.py`` maps it to ``^VIX``) — ``atm = VIX / 100``.
3. Realized vol: ``PriceEngine.rolling_volatility(60)`` annualised on the
   engine's per-tick (per-second) basis, ``σ_annual = σ_tick ×
   √OPTIONS_TICKS_PER_YEAR`` (default 252 × 6.5 × 3600, env-overridable) ×
   ``(1 + VOL_PREMIUM)``. With too little history the security's nominal vol,
   on the same basis, stands in. (Annualising on the day clock,
   √(252 × TICKS_PER_DAY), gave ATM vols of a few percent — every surface
   pinned at the 5% floor — so it was dropped, 2026-10-10.)

Bumps (``vol_crush``, ``vol_spike``, the teacher's ``bump_vol``) are kept as
a per-underlying overlay ``(atm_mult, atm_pts, skew_pts)`` composed on top of
whichever base applies, so re-anchoring realized vol every publish does not
wipe a crush that just happened.

Published as ``SessionEvent("VOL_UPDATE", data={underlying, atm, skew,
convexity, term, premium, source})`` every ``VOL_PUBLISH_TICKS`` and on every
bump. ``server.vol_state`` is the live ``{underlying: VolSurface}`` dict; when
M10's ``server.market_state`` exists the same dict is mirrored into
``market_state.vol``.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Iterable

import exchange.config as config
from plugins.curves.vol import SIGMA_MAX, SIGMA_MIN, VolSurface
from shared.messages import SessionEvent

logger = logging.getLogger("exchange.server")

#: PriceEngine.rolling_volatility annualises per SECOND of a 6.5h session.
ENGINE_ANNUALISATION = math.sqrt(252 * 6.5 * 3600)
#: The registry series that anchors ARENA10's ATM (VIX level, in points).
VIX_SERIES = "VIX"
#: Index underlyings anchored to the VIX series when it is priced.
VIX_ANCHORED = frozenset({"ARENA10"})
#: Rolling-vol window (ticks), §12.1.
REALIZED_WINDOW = 60


def anchor_annualisation() -> float:
    """√OPTIONS_TICKS_PER_YEAR: annualises a per-tick σ for the vol anchor."""
    return math.sqrt(max(1.0, float(config.OPTIONS_TICKS_PER_YEAR)))


def to_anchor_basis(engine_vol: float) -> float:
    """An engine vol (annualised per second) on the anchor's basis — the
    identity at the default OPTIONS_TICKS_PER_YEAR."""
    return engine_vol / ENGINE_ANNUALISATION * anchor_annualisation()


def _clamp(v: float) -> float:
    return max(SIGMA_MIN, min(SIGMA_MAX, v))


class VolState:
    """Per-underlying surfaces for one venue."""

    def __init__(self, server: Any) -> None:
        self.s = server
        # Live surfaces (bump overlay applied). Shared with server.vol_state.
        self.surfaces: dict[str, VolSurface] = {}
        # Scenario `vol` overrides: underlying → parameter dict.
        self.overrides: dict[str, dict[str, Any]] = {}
        # Bump overlay: underlying → [atm_mult, atm_pts, skew_pts].
        self.bumps: dict[str, list[float]] = {}
        # Where each surface's ATM came from ("scenario" | "vix" | "realized"
        # | "nominal") — published so a student can see the anchor.
        self.source: dict[str, str] = {}
        self.underlyings: list[str] = []
        # M23 §23.5 (vol_products_enabled only): a term-slope override
        # underlying → term.a, and a hook adding fields (vix, vx_curve) to
        # one underlying's VOL_UPDATE. Both empty / None otherwise, so the
        # surfaces and the payloads are exactly M12's.
        self.term_a: dict[str, float] = {}
        self.publish_hook: Any = None

    # ------------------------------------------------------------------
    # Setup
    # ------------------------------------------------------------------

    @property
    def active(self) -> bool:
        return bool(self.underlyings)

    def configure(self, scenario: Any, underlyings: Iterable[str]) -> None:
        """Install a week's `vol` block and the underlyings to track.

        Called when a scenario with options is applied. Bumps are reset —
        a new week starts from its own surfaces.
        """
        raw = dict(getattr(scenario, "vol", None) or {})
        self.overrides = {}
        for und, params in raw.items():
            if isinstance(params, dict):
                self.overrides[str(und)] = dict(params)
        self.bumps = {}
        self.underlyings = []
        for und in list(underlyings) + list(self.overrides):
            if und not in self.underlyings:
                self.underlyings.append(und)
        self.refresh()

    def track(self, underlying: str) -> None:
        """Start publishing a surface for one more underlying."""
        if underlying not in self.underlyings:
            self.underlyings.append(underlying)
            self.refresh([underlying])

    def clear(self) -> None:
        """Forget every surface (a week without options)."""
        self.overrides, self.bumps, self.source = {}, {}, {}
        self.term_a = {}
        self.underlyings = []
        self.surfaces.clear()
        self._mirror()

    # ------------------------------------------------------------------
    # Anchoring
    # ------------------------------------------------------------------

    def _engine(self, und: str) -> Any:
        s = self.s
        eng = s.price_engines.get(und)
        if eng is None:
            eng = (getattr(s, "series_engines", None) or {}).get(und)
        return eng

    def realized(self, und: str) -> tuple[float, str]:
        """Annualised realized vol of `und` (anchor basis) and its source tag."""
        eng = self._engine(und)
        rv = 0.0
        if eng is not None:
            try:
                rv = to_anchor_basis(float(eng.rolling_volatility(REALIZED_WINDOW)))
            except Exception:                      # never crash the tick
                logger.exception("rolling_volatility(%s) failed", und)
                rv = 0.0
        if rv > 0 and len(getattr(eng, "price_history", ())) >= REALIZED_WINDOW // 2:
            return rv, "realized"
        entry = self.s.registry.securities.get(und) or {}
        nominal = entry.get("vol") or 0.30
        try:
            nominal = float(nominal)
        except (TypeError, ValueError):
            nominal = 0.30
        return max(1e-6, to_anchor_basis(nominal)), "nominal"

    def base_surface(self, und: str) -> VolSurface:
        """The un-bumped surface for `und` (override > VIX > realized)."""
        o = self.overrides.get(und)
        if o is not None:
            self.source[und] = "scenario"
            d = dict(o)
            d.setdefault("underlying", und)
            d.setdefault("atm", 0.30)
            return VolSurface.from_dict(d)
        premium = float(config.VOL_PREMIUM)
        if und in VIX_ANCHORED:
            vix = self.s.registry.prices.get(VIX_SERIES)
            if vix and vix > 0:
                self.source[und] = "vix"
                return VolSurface(und, atm=_clamp(float(vix) / 100.0),
                                  skew=-0.15, convexity=0.03, premium=premium)
        rv, tag = self.realized(und)
        self.source[und] = tag
        surf = VolSurface.anchored(und, rv, premium=premium)
        if surf.atm < SIGMA_MIN:
            from dataclasses import replace
            surf = replace(surf, atm=SIGMA_MIN)
        return surf

    def _apply_bump(self, und: str, surf: VolSurface) -> VolSurface:
        if und in self.term_a:                     # M23 §23.5 term flip
            from dataclasses import replace
            surf = replace(surf, term=(float(self.term_a[und]), surf.term[1]))
        b = self.bumps.get(und)
        if not b:
            return surf
        mult, pts, skew_pts = b
        try:
            out = surf.bump(atm_pts=pts, skew_pts=skew_pts, atm_mult=mult)
        except ValueError:
            return surf
        if out.atm < SIGMA_MIN or out.atm > SIGMA_MAX:
            from dataclasses import replace
            out = replace(out, atm=_clamp(out.atm))
        return out

    def refresh(self, unds: Iterable[str] | None = None) -> None:
        """Rebuild the live surfaces (base + bump overlay)."""
        for und in (list(unds) if unds is not None else list(self.underlyings)):
            try:
                self.surfaces[und] = self._apply_bump(und, self.base_surface(und))
            except Exception:                      # keep the previous surface
                logger.exception("vol surface for %s failed — kept previous", und)
        self._mirror()

    def _mirror(self) -> None:
        """server.vol_state points at the dict; M10's market_state.vol (shared
        by every venue on the registry) gets a copy of this venue's surfaces,
        so MarketState.reset() can never wipe the live dict."""
        self.s.vol_state = self.surfaces
        ms = getattr(self.s, "market_state", None)
        vol = getattr(ms, "vol", None) if ms is not None else None
        if isinstance(vol, dict):
            vol.update(self.surfaces)
        elif ms is not None:
            try:
                ms.vol = dict(self.surfaces)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def surface(self, und: str) -> VolSurface | None:
        return self.surfaces.get(und)

    def payload(self, und: str) -> dict[str, Any]:
        surf = self.surfaces[und]
        d = surf.to_dict()
        d["source"] = self.source.get(und, "")
        b = self.bumps.get(und)
        if b:
            d["bump"] = {"atm_mult": b[0], "atm_pts": b[1], "skew_pts": b[2]}
        return d

    # ------------------------------------------------------------------
    # Bumps
    # ------------------------------------------------------------------

    def bump(self, underlying: str, atm_mult: float = 1.0, atm_pts: float = 0.0,
             skew_pts: float = 0.0) -> list[str]:
        """Compose a bump onto one underlying (or "ALL"). Returns the names hit."""
        targets = (list(self.underlyings) if str(underlying).upper() == "ALL"
                   else [underlying] if underlying in self.underlyings else [])
        for und in targets:
            b = self.bumps.setdefault(und, [1.0, 0.0, 0.0])
            # new_atm = (atm·m0 + p0)·m + p  →  m' = m0·m, p' = p0·m + p
            b[0] *= float(atm_mult)
            b[1] = b[1] * float(atm_mult) + float(atm_pts)
            b[2] += float(skew_pts)
        if targets:
            self.refresh(targets)
        return targets

    # ------------------------------------------------------------------
    # Publication
    # ------------------------------------------------------------------

    async def publish(self, unds: Iterable[str] | None = None,
                      reason: str = "periodic") -> None:
        """Broadcast one VOL_UPDATE per underlying."""
        s = self.s
        for und in (list(unds) if unds is not None else list(self.underlyings)):
            if und not in self.surfaces:
                continue
            d = self.payload(und)
            d["reason"] = reason
            d["tick"] = s.tick
            if self.publish_hook is not None:      # M23: vix, vx_curve
                try:
                    self.publish_hook(und, d)
                except Exception:                  # never crash the tick
                    logger.exception("VOL_UPDATE hook failed for %s", und)
            await s._broadcast(SessionEvent(
                event="VOL_UPDATE",
                message=(f"{und} implied vol {d['atm'] * 100:.1f} "
                         f"(skew {d['skew']:+.2f})"),
                data=d,
            ))

    async def on_tick(self) -> None:
        """Re-anchor and publish on the VOL_PUBLISH_TICKS cadence."""
        if not self.underlyings:
            return
        every = max(1, int(config.VOL_PUBLISH_TICKS))
        if self.s.tick % every:
            return
        self.refresh()
        await self.publish()
