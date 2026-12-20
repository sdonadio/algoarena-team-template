"""
exchange/firm_types/structured_engine.py — the venue side of structured notes (M26).

docs/MULTI_ASSET_IMPLEMENTATION.md §26.3–§26.15. A FirmEngine extension
(``FirmEngine.ext["structured"]``) attached with the other firm types; inert
unless the week turns on ``structured_enabled`` (which requires
``firms_enabled``, ``banks_enabled`` and ``options_enabled``). It owns:

* issuance (§26.3) — the bank instruction ``issue_note`` (offered to bank
  firms only while the flag is on, through FirmEngine's extension
  instructions), the teacher bounds, the estimated value on the term sheet,
  the fixed-price bookbuild (``ipo.IPOOffering(kind="note")``), proceeds to
  the bank treasury (M20's ``selling_holder`` path), the liability, the
  scenario's ``preissue`` list and ``NOTE_SELF_PURCHASE``;
* pricing (§26.2, §IV.7) — every live note repriced on its own slot of a
  ``STRUCT_PRICE_EVERY_TICKS`` cycle (value and Greeks on different ticks,
  so the Monte Carlo is spread over the tick loop) and at once when its
  underlying moves; risk-free fair (the bank's liability, no DVA) and the
  holder value at ``r + s_bank`` (the venue mark);
* the lifecycle (§26.4) — barriers observed on the day-boundary mark
  (KNOCK_IN / KNOCK_OUT), autocall observations (NOTE_COUPON, AUTOCALL),
  redemption (NOTE_REDEMPTION), payments as double entries from the bank
  (treasury, then its seats' cash, then M19's liquidity-failure path),
  arrears, and NOTE_DEFAULT when a bank in resolution pays its note holders
  after depositors and the money market;
* issuer risk and capital (§26.5) — Greeks per underlying, barrier
  distance, the scan with barrier points (``span_lite`` / ``vix_scan``
  grids), the market-risk RWA add-on, the liquidity-ratio term, hedge P&L
  attribution, issuer buybacks cancelled;
* the ``retail_demand`` event (§26.8) and the barrier-defence audit
  (§26.15).

With the flag off ``configure`` leaves ``active`` False and every hook
returns at once: no spec, no instruction, no deal, no season-file key.
"""

from __future__ import annotations

import logging
import math
import time
from typing import Any

import numpy as np

import exchange.config as config
import plugins.instruments.structured as sn
from exchange.firms import RATIO_SENTINEL, Firm, FirmAction, FirmError
from shared.messages import ErrorMsg, SessionEvent

logger = logging.getLogger("exchange.structured")

EXT = "structured"
FLAG = "structured_enabled"
BANK = "bank"
NOTE_COLOR = "#facc15"
TICK_ORDER = 6
#: Session events this extension fires itself (the calendar ignores them).
EVENT_KINDS = frozenset({"retail_demand"})
#: Relative underlying move that reprices a note at once (events, §IV.7).
MOVE_REPRICE = 0.02
#: An issuer-spread move (bp) that reprices the bank's notes' holder marks.
SPREAD_REPRICE_BP = 10.0
#: Slots of a note's pricing cycle (§IV.7 load budget): an autocall's Monte
#: Carlo is spread over PHASES consecutive ticks — paths + fair, holder value
#: on the same paths, the S ± 1% revaluations on the paths scaled (GBM is
#: linear in S; Δ/Γ), vega on a second simulation — so no tick carries more
#: than one simulation or two path revaluations per note.
PHASES = 5
#: Ticks before an observation in which an issuing bank's own trades in the
#: underlying are logged for the teacher (§26.15).
DEFENCE_TICKS = 10
AUDIT_MAX = 500
ATTRIB_MAX = 2000
LOAD_MAX = 20000
LIVE = "live"


def install(engine: Any) -> None:
    """exchange/firm_types.install_all: attach the extension (once)."""
    if EXT not in engine.ext:
        engine.ext[EXT] = StructuredExtension(engine)


def _f(x: Any, default: float = 0.0) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


class StructuredExtension:
    """Structured notes issued by bank firms: issuance to redemption."""

    def __init__(self, engine: Any) -> None:
        self.fe = engine
        self.s = engine.s
        self.active = False
        self.cfg: dict[str, Any] = {}
        self.bounds: dict[str, Any] = dict(sn.DEFAULT_BOUNDS)
        # symbol → note record (see _new_record).
        self.notes: dict[str, dict[str, Any]] = {}
        self.seq: dict[str, int] = {}                  # bank id → last n
        self.events: list[dict[str, Any]] = []
        self.fired: set[int] = set()
        self.preissue: list[dict[str, Any]] = []
        self.pre_done: set[int] = set()
        self.audit: list[dict[str, Any]] = []          # barrier defence
        self.payments: list[dict[str, Any]] = []
        self.attribution: list[dict[str, Any]] = []
        self.load_ms: list[float] = []
        self._z: dict[tuple[str, int, int], np.ndarray] = {}
        self._outbox: list[tuple[Any, Any]] = []
        self.listeners: list[Any] = []

    # ── The FirmEngine extension interface ──────────────────────────

    def reset(self) -> None:
        self.notes.clear()
        self.seq.clear()
        self.fired.clear()
        self.pre_done.clear()
        self.audit.clear()
        self.payments.clear()
        self.attribution.clear()
        self._z.clear()
        self._outbox.clear()

    def configure(self, scen: Any) -> None:
        """set_week: on only with firms + banks + options + structured."""
        self.active = bool(self.fe.active and scen.flag(FLAG)
                           and scen.flag("banks_enabled")
                           and scen.flag("options_enabled"))
        if not self.active:
            self._drop_listings()
            return
        self.cfg = dict(getattr(scen, "structured", None) or {})
        self.bounds = sn.merged_bounds(self.cfg.get("bounds"))
        self.events = [dict(e) for e in (getattr(scen, "events", None) or [])
                       if isinstance(e, dict) and e.get("kind") in EVENT_KINDS]
        self.fired = set()
        self.preissue = [dict(e) for e in self.cfg.get("preissue") or []]
        self.pre_done = set()
        try:
            self.s.specs.structured = self
        except AttributeError:
            pass

    def _drop_listings(self) -> None:
        """A week without the flag: no note symbol is registered or listed
        (§IV.3). A no-op unless an earlier week of this process listed one."""
        s = self.s
        reg = s.registry
        gone = [sym for sym, e in list(reg.securities.items())
                if getattr(e.get("spec"), "asset_class", None) == "note"]
        for sym in gone:
            if sym in s.books:
                s._unlist(sym)
            reg.unregister_security(sym)
            s.specs.refresh(sym)

    def on_incorporated(self, firm: Firm) -> None:
        return None

    def check_order(self, team_id: str, spec: Any, symbol: str, side: str,
                    cur: int, worst_pos: int) -> ErrorMsg | None:
        return None

    def may_reduce(self, symbol: str, team_pos: int, worst_team: int) -> bool:
        return False

    def drain(self) -> None:
        return None

    async def deliver(self) -> None:
        """Send the queued public events (FirmEngine.flush)."""
        if not self._outbox:
            return
        out, self._outbox = self._outbox, []
        for ws, msg in out:
            if ws is None:
                await self.s._broadcast(msg)
            else:
                await self.s._send(ws, msg)
            for fn in list(self.listeners):
                try:
                    fn(msg)
                except Exception:
                    logger.exception("structured listener raised — ignored")

    def on_snapshot(self, firm: Firm) -> None:
        return None

    def _broadcast(self, event: str, message: str, data: dict) -> None:
        self._outbox.append((None, SessionEvent(event=event, message=message,
                                                data=data)))

    # ── Views ────────────────────────────────────────────────────────

    def banks(self) -> list[Firm]:
        return sorted((f for f in self.fe.firms.values()
                       if f.type == BANK and f.live), key=lambda f: f.id)

    def resolve_bank(self, ident: str) -> Firm | None:
        """A firm id, or "@N" — the N-th bank (by id) of the week (§26.10)."""
        ident = str(ident or "")
        if ident.startswith("@"):
            try:
                n = int(ident[1:])
            except ValueError:
                return None
            banks = self.banks()
            return banks[n - 1] if 1 <= n <= len(banks) else None
        f = self.fe.firms.get(ident)
        return f if f is not None and f.type == BANK else None

    def live_notes(self, bank: str | None = None) -> list[dict[str, Any]]:
        return [r for r in self.notes.values() if r["status"] == LIVE
                and (bank is None or r["bank"] == bank)]

    def _rel(self) -> int:
        s = self.s
        if not getattr(s, "session_open", False):
            return 0
        return int(s.tick) - int(getattr(s, "session_open_tick", 0) or 0)

    def _now(self) -> float:
        from exchange.options_engine import day_clock_now
        return float(day_clock_now(self.s))

    def _today(self) -> int:
        try:
            return int(self.s.day_index())
        except Exception:
            return 0

    def _spot(self, und: str) -> float:
        return float(self.s.options.spot(und))

    def _rate(self, T: float) -> float:
        from exchange.options_engine import _rate_source
        return float(_rate_source(self.s)(max(T, 1e-6)))

    def _q(self, und: str, S: float, T: float) -> float:
        return float(self.s.options.dividend_yield(und, S, T)) if S > 0 else 0.0

    def _sigma(self, und: str, K: float, S: float, T: float, r: float,
               q: float) -> float:
        surf = self.s.options.surface(und)
        T = max(T, 1.0 / 252.0)
        F = S * math.exp((r - q) * T) if S > 0 else K
        try:
            sig = float(surf.sigma(K, F, T)) if surf is not None else 0.30
        except Exception:
            sig = 0.30
        return max(0.01, sig)

    def spread_bp(self, bank: Firm | str | None) -> float:
        """s_bank (bp) from the bank's M19 capital ratio (§26.2)."""
        if isinstance(bank, str):
            bank = self.fe.firms.get(bank)
        base, stress = config.NOTE_SPREAD_BASE_BP, config.NOTE_SPREAD_STRESS_BP
        if bank is None:
            return float(base)
        ratio = (bank.state.get("bank_calc") or {}).get("capital_ratio")
        if ratio is None or _f(ratio, RATIO_SENTINEL) >= RATIO_SENTINEL:
            ratio = None
        return sn.issuer_spread_bp(ratio, _f(bank.params.get("buffer_ratio"), 0.105),
                                   base, stress)

    def bank_equity(self, bank: Firm) -> float:
        self.fe.revalue(bank)
        return float(bank.balance_sheet.equity)

    def outstanding_notional(self, bank_id: str) -> float:
        return sum(self._notional(r, r["outstanding"]) for r in self.live_notes(bank_id))

    @staticmethod
    def _notional(rec: dict[str, Any], units: float) -> float:
        if rec["template"] == "barrier":
            return float(units) * float(rec["issue_price"]) * float(rec["mult"])
        return float(units) * sn.NOTIONAL

    # ── Pricing (§26.2) ─────────────────────────────────────────────

    def _normals(self, sym: str, day: int, n: int) -> np.ndarray:
        key = (sym, int(day), int(n))
        z = self._z.get(key)
        if z is None:
            if len(self._z) > 64:
                self._z.clear()
            z = self._z[key] = sn.mc_normals(sym, int(day), n,
                                             int(config.STRUCT_MC_PATHS))
        return z

    def _remaining_obs(self, rec: dict[str, Any]) -> list[int]:
        last = int(rec.get("last_obs_day", -10**9))
        return [int(rec["issue_day"]) + int(d) for d in rec["terms"]["obs_days"]
                if int(rec["issue_day"]) + int(d) > last]

    def value(self, rec: dict[str, Any], spread: float = 0.0, S: float | None = None,
              dsig: float = 0.0, now: float | None = None) -> float:
        """Value per QUOTED unit (per share for a warrant, per 100 of $1,000
        for a note), discounting at r + spread (decimal)."""
        tmpl, t, s0, und = rec["template"], rec["terms"], float(rec["s0"]), rec["underlying"]
        S = self._spot(und) if S is None else float(S)
        if S <= 0:
            return float(rec.get("fair") or rec["issue_price"])
        now = self._now() if now is None else now
        T = max(0.0, (float(rec["maturity_day"]) - now) / sn.TRADING_DAYS)
        r = self._rate(T)
        q = self._q(und, S, T)
        if tmpl == "barrier":
            if rec.get("knocked") and t["kind"] != "dip":
                return 0.0
            K, H = float(t["strike"]) * s0, float(t["barrier"]) * s0
            sig = max(0.01, self._sigma(und, K, S, T, r, q) + dsig)
            call = t["kind"] in ("uoc", "doc")
            if T <= 0:
                v = max(S - K, 0.0) if call else max(K - S, 0.0)
                if t["kind"] == "dip" and not rec.get("knocked"):
                    v = 0.0
            elif t["kind"] == "dip" and rec.get("knocked"):
                v = sn.vanilla(S, K, T, r, q, sig, False)
            else:
                v = sn.barrier_price_daily(t["kind"], S, K, H, T, r, q, sig)
            return v * math.exp(-spread * T)
        if tmpl == "autocall":
            dates = self._remaining_obs(rec)
            if not dates:
                return 0.0
            times = [max(1e-6, (d - now) / sn.TRADING_DAYS) for d in dates]
            Tm = times[-1]
            r = self._rate(Tm)
            q = self._q(und, S, Tm)
            sig = max(0.01, self._sigma(und, float(t["ki"]) * s0, S, Tm, r, q) + dsig)
            Z = self._normals(rec["symbol"], int(math.floor(now)), len(dates))
            out = sn.autocall_value(S, s0, times, t, r, q, sig, Z, spread,
                                    int(rec.get("missed", 0)))
            return out["value"] / sn.NOTE_MULTIPLIER
        sig = max(0.01, self._sigma(und, s0, S, T, r, q) + dsig)
        if spread > 0 and not dsig:
            rec["_in"] = (S, T, r, q, sig, spread)
        v = sn.cpn_value(S, s0, T, r, q, sig, float(t["protection"]),
                         float(t["participation"]), spread, t.get("cap"))
        return v / sn.NOTE_MULTIPLIER

    def greeks(self, rec: dict[str, Any]) -> dict[str, float]:
        """Δ, Γ (per share of the underlying, per quoted unit) and vega (per
        vol point) of the risk-free value by bump-and-revalue (common random
        numbers for the autocall)."""
        S = self._spot(rec["underlying"])
        if S <= 0:
            return {"delta": 0.0, "gamma": 0.0, "vega": 0.0}
        now = self._now()
        h = 0.01 * S
        v0 = float(rec.get("fair") or self.value(rec, 0.0, S, now=now))
        up = self.value(rec, 0.0, S + h, now=now)
        dn = self.value(rec, 0.0, S - h, now=now)
        vu = self.value(rec, 0.0, S, 0.01, now=now)
        return {"delta": (up - dn) / (2 * h), "gamma": (up - 2 * v0 + dn) / (h * h),
                "vega": vu - v0}

    def _ac_paths(self, rec: dict[str, Any], S: float, now: float,
                  dsig: float = 0.0) -> tuple[np.ndarray, list[float], float] | None:
        """Paths of the remaining observation dates (common random numbers
        of the day), their times and r — for the phased autocall pricing."""
        dates = self._remaining_obs(rec)
        if not dates or S <= 0:
            return None
        t, s0, und = rec["terms"], float(rec["s0"]), rec["underlying"]
        times = [max(1e-6, (d - now) / sn.TRADING_DAYS) for d in dates]
        Tm = times[-1]
        r = self._rate(Tm)
        q = self._q(und, S, Tm)
        sig = max(0.01, self._sigma(und, float(t["ki"]) * s0, S, Tm, r, q) + dsig)
        Z = self._normals(rec["symbol"], int(math.floor(now)), len(dates))
        return sn.simulate_paths(S, times, r, q, sig, Z), times, r

    def _ac_pv(self, rec: dict[str, Any], paths: np.ndarray, times: list[float],
               r: float, spread: float) -> float:
        pv = sn.autocall_pv(paths, float(rec["s0"]), times, rec["terms"], r, spread,
                            int(rec.get("missed", 0)))
        return float(pv.mean()) / sn.NOTE_MULTIPLIER

    def _phase(self, rec: dict[str, Any], k: int) -> None:
        """One slice of an autocall's pricing cycle (see PHASES)."""
        if rec["status"] != LIVE:
            return
        S = self._spot(rec["underlying"])
        if S <= 0:
            return
        if k == 0:
            now = self._now()
            got = self._ac_paths(rec, S, now)
            if got is None:
                return
            paths, times, r = got
            rec["_mc"] = (paths, times, r, S, now)
            rec["fair"] = self._ac_pv(rec, paths, times, r, 0.0)
            rec["priced_spot"] = S
            rec["priced_tick"] = int(self.s.tick)
            return
        mc = rec.get("_mc")
        if mc is None:
            return
        paths, times, r, S0_, now = mc
        if k == 1:
            s_bp = self.spread_bp(rec["bank"])
            rec["holder"] = self._ac_pv(rec, paths, times, r, s_bp / 1e4)
            rec["spread_bp"] = round(s_bp, 4)
            self._write_mark(rec)
        elif k == 2:
            rec["_up"] = self._ac_pv(rec, paths * 1.01, times, r, 0.0)
        elif k == 3:
            up = rec.pop("_up", None)
            if up is None:
                return
            dn = self._ac_pv(rec, paths * 0.99, times, r, 0.0)
            v0 = float(rec.get("fair") or 0.0)
            dS = 0.01 * S0_
            g = dict(rec.get("greeks") or {})
            g.update({"delta": (up - dn) / (2 * dS),
                      "gamma": (up - 2 * v0 + dn) / (dS * dS)})
            rec["greeks"] = g
        elif k == 4:
            got = self._ac_paths(rec, S0_, now, 0.01)
            if got is not None:
                vu = self._ac_pv(rec, got[0], got[1], got[2], 0.0)
                g = dict(rec.get("greeks") or {})
                g["vega"] = vu - float(rec.get("fair") or 0.0)
                rec["greeks"] = g


    def reprice(self, rec: dict[str, Any], greeks: bool = True) -> None:
        """Fair (risk-free), holder value (the mark) and Greeks of one note."""
        if rec["status"] != LIVE:
            return
        now = self._now()
        S = self._spot(rec["underlying"])
        if S <= 0:
            return
        s_bp = self.spread_bp(rec["bank"])
        rec["fair"] = self.value(rec, 0.0, S, now=now)
        rec["holder"] = self.value(rec, s_bp / 1e4, S, now=now)
        rec["spread_bp"] = round(s_bp, 4)
        rec["priced_spot"] = S
        rec["priced_tick"] = int(self.s.tick)
        if greeks:
            rec["greeks"] = self.greeks(rec)
        self._write_mark(rec)

    def _write_mark(self, rec: dict[str, Any]) -> None:
        sym = rec["symbol"]
        s = self.s
        if sym not in s.books:
            return
        tick = float(getattr(s.specs[sym], "tick_size", 0.01) or 0.01)
        mark = max(tick, round(float(rec["holder"]), 6))
        s.ref_prices[sym] = mark
        eng = s.price_engines.get(sym)
        if eng is not None:
            eng.impact_buffer = 0.0
            eng.fair_value = mark
            eng.market_price = mark
        reg = s.registry
        if sym in reg.securities:
            reg.prices[sym] = mark
            reg.securities[sym]["current_price"] = mark

    def barrier_level(self, rec: dict[str, Any]) -> float | None:
        t = rec["terms"]
        if rec["template"] == "barrier":
            return float(t["barrier"]) * float(rec["s0"])
        if rec["template"] == "autocall":
            return float(t["ki"]) * float(rec["s0"])
        return None

    def barrier_distance(self, rec: dict[str, Any]) -> float | None:
        """(S − H)/S for a down barrier / knock-in, (H − S)/S for up."""
        H = self.barrier_level(rec)
        S = self._spot(rec["underlying"])
        if H is None or S <= 0:
            return None
        up = rec["template"] == "barrier" and rec["terms"]["kind"] in sn.UP_KINDS
        return (H - S) / S if up else (S - H) / S

    # ── Issuance (§26.3) ────────────────────────────────────────────

    def instructions_for(self, firm: Firm) -> dict[str, Any]:
        """Extension instructions FirmEngine offers a firm (none flag-off)."""
        if not self.active or firm.type != BANK:
            return {}
        return {"issue_note": self.issue_instruction}

    def issue_instruction(self, firm: Firm, sender: str, params: dict) -> str:
        """FirmInstruction(action="issue_note"): validate, publish, open the
        bookbuild. Raises FirmError NOTE_BOUNDS / FIRM_BAD_INSTRUCTION."""
        sym, sheet = self.issue(
            firm, params.get("template"), params.get("underlying"),
            params.get("terms") or {}, params.get("units"),
            params.get("window_ticks", 100), params.get("issuer_margin", 0.0),
            source=f"instruction by {sender}")
        return (f"{sym} announced: {sheet['template']} on {sheet['underlying']}, "
                f"{sheet['units']:,} units at {sheet['issue_price']:.4f}, estimated "
                f"value {sheet['estimated_value']:.4f}")

    def term_sheet(self, firm: Firm, template: Any, underlying: Any, terms: Any,
                   units: Any, margin: Any) -> dict[str, Any]:
        """Validate against the bounds and price the term sheet (no state)."""
        template = str(template or "")
        underlying = str(underlying or "")
        try:
            terms = sn.normalise_terms(template, terms if isinstance(terms, dict) else {})
            m = float(margin if margin is not None else 0.0)
            if not math.isfinite(m):
                raise sn.NoteBoundsError("issuer_margin must be finite")
        except sn.NoteBoundsError as exc:
            raise FirmError("NOTE_BOUNDS", str(exc))
        except (TypeError, ValueError):
            raise FirmError("NOTE_BOUNDS", "issuer_margin must be a number")
        try:
            units = int(units)
        except (TypeError, ValueError):
            raise FirmError("FIRM_BAD_INSTRUCTION", "units must be an integer")
        if units <= 0:
            raise FirmError("FIRM_BAD_INSTRUCTION", "units must be > 0")
        if template != "autocall":
            try:
                sn.check_bounds(template, underlying, terms, m, self.bounds)
            except sn.NoteBoundsError as exc:
                raise FirmError("NOTE_BOUNDS", str(exc))
        else:
            try:          # the autocall's margin is implied below
                sn.check_bounds(template, underlying, terms, 0.0, self.bounds)
            except sn.NoteBoundsError as exc:
                raise FirmError("NOTE_BOUNDS", str(exc))
        S = self._spot(underlying)
        if S <= 0:
            raise FirmError("NOTE_BOUNDS", f"{underlying} has no price")
        today = self._today()
        rec = {"symbol": "", "template": template, "underlying": underlying,
               "terms": terms, "s0": S, "issue_day": today,
               "maturity_day": today + int(terms["days"]), "missed": 0,
               "issue_price": 0.0, "mult": sn.unit_value(template, terms)}
        now = float(today)
        if template == "cpn":
            T = terms["days"] / sn.TRADING_DAYS
            r, s_bp = self._rate(T), self.spread_bp(firm)
            q = self._q(underlying, S, T)
            sig = self._sigma(underlying, S, S, T, r, q)
            d = sn.cpn_decompose(r, s_bp / 1e4, T, sig, terms["protection"], m, q,
                                 terms.get("cap"), S)
            if "participation" not in terms:
                if d["p"] <= 0:
                    raise FirmError("NOTE_BOUNDS", (
                        f"no participation is left at margin {m:.2%}: the zero alone "
                        f"costs {d['zero'] / 10:.2f} per 100"))
                terms["participation"] = round(d["p"], 6)
            rec["sheet_extra"] = {"zero": d["zero"] / 10, "call": d["call"] / 10,
                                  "p_fair": d["p_fair"]}
        if template == "autocall":
            rec["terms"]["obs_days"] = list(terms["obs_days"])
            ev = self.value(dict(rec, symbol=f"SN_TERMS_{firm.id}"), 0.0, S, now=now)
            implied = 1.0 - ev / sn.QUOTE_PER
            mx = float(self.bounds["max_issuer_margin"])
            if not -1e-9 <= implied <= mx + 1e-9:
                raise FirmError("NOTE_BOUNDS", (
                    f"coupon {terms['coupon']:g} implies an issuer margin of "
                    f"{implied:.2%}, outside [0, {mx:.2%}] (estimated value "
                    f"{ev:.2f} per 100)"))
            m = max(0.0, implied)
            price = sn.QUOTE_PER
        else:
            ev = self.value(rec, 0.0, S, now=now)
            price = sn.QUOTE_PER if template == "cpn" else ev * (1.0 + m)
            if template == "cpn":
                ev = self.value(rec, 0.0, S, now=now)
                m = max(0.0, 1.0 - ev / sn.QUOTE_PER)
        if not price > 0 or not ev > 0:
            raise FirmError("NOTE_BOUNDS", "the note has no value at these terms")
        tick = 0.0001 if template == "barrier" else 0.01
        price = max(tick, round(price, 4 if template == "barrier" else 2))
        rec["issue_price"] = price
        sheet = {"template": template, "underlying": underlying, "terms": terms,
                 "s0": round(S, 6), "issue_day": today,
                 "maturity_day": today + int(terms["days"]),
                 "issue_price": price, "estimated_value": round(ev, 6),
                 "issuer_margin": round(m, 6), "unit_value": rec["mult"],
                 "units": units, "issuer": firm.id,
                 "issuer_spread_bp": round(self.spread_bp(firm), 4),
                 **rec.get("sheet_extra", {})}
        if template == "barrier":
            g = self.greeks(dict(rec, symbol="", fair=ev, status=LIVE))
            sheet["leverage"] = round(S * abs(g["delta"]) / price, 4) if price else 0.0
        notional = self._notional({"template": template, "issue_price": price,
                                   "mult": rec["mult"]}, units)
        eq = self.bank_equity(firm)
        if firm.status in ("breach", "resolution") \
                or (firm.state.get("bank_state") in ("breach", "resolution")):
            raise FirmError("NOTE_BOUNDS", f"{firm.id} is in {firm.status}: no new issues")
        mi = float(self.bounds["max_issue_equity_mult"])
        if notional > mi * max(0.0, eq) + 1e-6:
            raise FirmError("NOTE_BOUNDS", (
                f"issue notional ${notional:,.0f} over {mi:g} × equity "
                f"(${mi * max(0.0, eq):,.0f})"))
        mo = float(self.bounds["max_outstanding_equity_mult"])
        out = self.outstanding_notional(firm.id) + sum(
            self._notional(r, r["units"]) for r in self.notes.values()
            if r["bank"] == firm.id and r["status"] == "bookbuild")
        if out + notional > mo * max(0.0, eq) + 1e-6:
            raise FirmError("NOTE_BOUNDS", (
                f"outstanding notes ${out + notional:,.0f} over {mo:g} × equity "
                f"(${mo * max(0.0, eq):,.0f})"))
        sheet["notional"] = round(notional, 2)
        return sheet

    def issue(self, firm: Firm, template: Any, underlying: Any, terms: Any,
              units: Any, window_ticks: Any, margin: Any,
              source: str = "instruction") -> tuple[str, dict[str, Any]]:
        """Publish the term sheet and open the fixed-price bookbuild."""
        import exchange.ipo as ipo_mod
        if not self.active:
            raise FirmError("FIRM_UNKNOWN_ACTION", "structured notes are off this week")
        s = self.s
        if not getattr(s, "session_open", False):
            raise FirmError("FIRM_BAD_INSTRUCTION", "the session is closed")
        if not getattr(s, "ipo_issuance", True):
            raise FirmError("FIRM_BAD_INSTRUCTION", "notes are issued on the primary venue")
        try:
            window = int(window_ticks)
        except (TypeError, ValueError):
            raise FirmError("FIRM_BAD_INSTRUCTION", "window_ticks must be an integer")
        if not 1 <= window <= 2000:
            raise FirmError("FIRM_BAD_INSTRUCTION", "window_ticks must be in [1, 2000]")
        sheet = self.term_sheet(firm, template, underlying, terms, units, margin)
        n = self.seq.get(firm.id, 0) + 1
        sym = sn.note_symbol(firm.id, n)
        while sym in s.books or sym in s.ipos or sym in self.notes:
            n += 1
            sym = sn.note_symbol(firm.id, n)
        self.seq[firm.id] = n
        rel = self._rel()
        open_t, close_t = rel + 1, rel + 1 + window
        deal = ipo_mod.IPOOffering(
            symbol=sym, name=f"{firm.id} {sheet['template']} on {sheet['underlying']}",
            shares=int(sheet["units"]), range_lo=sheet["issue_price"],
            range_hi=sheet["issue_price"], open_tick=open_t, close_tick=close_t,
            list_tick=close_t + 1, kind="note", unit_value=float(sheet["unit_value"]),
            meta={"term_sheet": sheet, "template": sheet["template"],
                  "issuer": firm.id, "underlying": sheet["underlying"],
                  "estimated_value": sheet["estimated_value"],
                  "issue_price": sheet["issue_price"], "retail_mult": 1.0},
            selling_holder=firm.id, secondary_shares=int(sheet["units"]))
        s.ipos[sym] = deal
        rec = {"symbol": sym, "bank": firm.id, "template": sheet["template"],
               "underlying": sheet["underlying"], "terms": sheet["terms"],
               "s0": float(sheet["s0"]), "issue_day": int(sheet["issue_day"]),
               "maturity_day": int(sheet["maturity_day"]),
               "issue_price": float(sheet["issue_price"]),
               "estimated_value": float(sheet["estimated_value"]),
               "margin": float(sheet["issuer_margin"]), "mult": float(sheet["unit_value"]),
               "units": int(sheet["units"]), "outstanding": 0, "status": "bookbuild",
               "knocked": False, "missed": 0, "last_obs_day": int(sheet["issue_day"]),
               "fair": float(sheet["estimated_value"]),
               "holder": float(sheet["estimated_value"]),
               "greeks": {"delta": 0.0, "gamma": 0.0, "vega": 0.0},
               "arrears": {}, "paid": 0.0, "created_tick": int(s.tick),
               "source": source, "slot": PHASES * len(self.notes)}
        self.notes[sym] = rec
        logger.info("NOTE ANNOUNCED %s by %s (%s): %s", sym, firm.id, source, sheet)
        self._broadcast("IPO_ANNOUNCE", (
            f"NOTE: {firm.id} offers {sheet['units']:,} {sym} ({sheet['template']} on "
            f"{sheet['underlying']}) at {sheet['issue_price']:.2f}; estimated value "
            f"{sheet['estimated_value']:.2f} — book opens t{open_t}, closes t{close_t}"),
            {**deal.to_public(), "selling_holder": firm.id})
        self.fe._emit(firm, "NOTE_ANNOUNCED", f"{firm.id} files {sym}",
                      {"symbol": sym, **sheet})
        return sym, sheet

    def subscribe_check(self, bot: str, deal: Any) -> str | None:
        """NOTE_SELF_PURCHASE: the issuing bank's own seats may not subscribe."""
        if not self.active or getattr(deal, "kind", "") != "note":
            return None
        if self.fe.seat_firm.get(bot) == deal.selling_holder:
            logger.warning("FIRM AUDIT: %s (issuer %s) tried to subscribe to its "
                           "own note %s", bot, deal.selling_holder, deal.symbol)
            return (f"{bot} is a seat of {deal.selling_holder}: a bank may not buy "
                    f"its own note {deal.symbol} at issuance")
        return None

    def before_price(self, deal: Any) -> None:
        """Drop any indication from the issuer's own seats (the in-process
        simulator subscribes without the message path)."""
        for bot in list(deal.subs):
            if self.fe.seat_firm.get(bot) == deal.selling_holder:
                deal.subs.pop(bot, None)

    def on_ipo_priced(self, deal: Any, sold: int, cash: float) -> None:
        """The bookbuild closed: proceeds to the bank treasury, liability booked."""
        rec = self.notes.get(deal.symbol)
        bank = self.fe.firms.get(deal.selling_holder)
        if rec is None or bank is None:
            return
        rec["outstanding"] = int(sold)
        rec["proceeds"] = round(cash, 2)
        rec["status"] = LIVE if sold > 0 else "unsold"
        if cash > 0:
            self.fe._move("house:note_buyers", "USD", cash)
            self.fe.apply(bank, FirmAction("transfer", cash, "USD",
                                           src="house:note_buyers",
                                           dst=f"treasury:{bank.id}",
                                           note=f"note proceeds {deal.symbol}"))
        margin_cash = cash - rec["estimated_value"] * rec["mult"] * sold
        rec["day_one"] = round(margin_cash, 2)
        self._refresh_bank_view(bank)
        self.fe._emit(bank, "NOTE_ISSUED",
                      f"{bank.id} issued {sold:,} {deal.symbol} at "
                      f"{deal.offer_price:.2f}: ${cash:,.0f} to the treasury, day-one "
                      f"margin ${margin_cash:,.0f}",
                      {"symbol": deal.symbol, "units": int(sold),
                       "offered": int(deal.shares), "price": deal.offer_price,
                       "proceeds": round(cash, 2), "day_one_margin": round(margin_cash, 2),
                       "estimated_value": rec["estimated_value"],
                       "issuer_margin": rec["margin"]})
        self.fe._queue_state(bank)

    def list_note(self, deal: Any, offer: float) -> None:
        """Listing tick: register the spec, open the book at the offer."""
        rec = self.notes.get(deal.symbol)
        if rec is None or rec["status"] != LIVE or deal.symbol in self.s.books:
            return
        from plugins.instruments.options_integration import identity_price_fn
        spec = sn.note_spec(
            rec["symbol"], template=rec["template"], underlying=rec["underlying"],
            issuer=rec["bank"], s0=rec["s0"], issue_day=rec["issue_day"],
            maturity_day=rec["maturity_day"], terms=rec["terms"],
            estimated_value=rec["estimated_value"], issue_price=rec["issue_price"],
            issuer_margin=rec["margin"], fund_bp=self.spread_bp(rec["bank"]),
            units=rec["units"], seq=self.seq.get(rec["bank"], 0),
            tick_size=0.0001 if rec["template"] == "barrier" else 0.01)
        s = self.s
        s._list_instrument(spec, identity_price_fn(spec.symbol), float(offer),
                           NOTE_COLOR, tick_order=TICK_ORDER)
        s._record_listing(spec, float(offer), NOTE_COLOR, "structured")
        self.reprice(rec)
        bank = self.fe.firms.get(rec["bank"])
        if bank is not None:
            self._refresh_bank_view(bank)

    def adopt(self, spec: Any) -> None:
        """A note re-listed from the season file: the mark is the engine's."""
        rec = self.notes.get(spec.symbol)
        if rec is not None and rec["status"] == LIVE:
            self._write_mark(rec)

    # ── Ticks ────────────────────────────────────────────────────────

    def on_tick(self) -> None:
        if not self.active:
            return
        t0 = time.perf_counter()
        s = self.s
        if getattr(s, "session_open", False) and int(getattr(s.scenario, "week", 0)) > 0:
            self._fire_events()
            self._preissue()
        rel = self._rel()
        every = max(1, int(config.STRUCT_PRICE_EVERY_TICKS))
        touched: set[str] = set()
        for rec in self.live_notes():
            slot = int(rec.get("slot", 0)) % every
            S = self._spot(rec["underlying"])
            moved = (S > 0 and rec.get("priced_spot")
                     and abs(S / float(rec["priced_spot"]) - 1.0) > MOVE_REPRICE)
            k = (rel - slot) % every
            wide = abs(self.spread_bp(rec["bank"]) - _f(rec.get("spread_bp"), 0.0)) \
                > SPREAD_REPRICE_BP and rec.get("spread_bp") is not None
            if wide and not moved and (rec["template"] != "autocall" or rec.get("_mc")):
                # The issuer's credit moved: the holder mark follows at once
                # (closed forms; the autocall on its cached paths).
                if rec["template"] == "autocall":
                    self._phase(rec, 1)
                else:
                    self.reprice(rec, greeks=False)
                touched.add(rec["bank"])
                continue
            if moved:
                self.reprice(rec, greeks=False)       # events: value now
                touched.add(rec["bank"])
            elif rec["template"] == "autocall":
                if k < PHASES:
                    self._phase(rec, k)
                    if k in (1, 4):
                        touched.add(rec["bank"])
            elif k == 0:
                self.reprice(rec, greeks=True)        # closed forms: cheap
                touched.add(rec["bank"])
        self._retry_arrears()
        self._resolution_defaults()
        # The scan (closed-form revaluations of the whole book) has its own
        # slot — the last tick of the cycle, after every note's phases.
        scan_now = rel % every == every - 1
        if scan_now:
            touched |= {r["bank"] for r in self.live_notes()}
        for bid in sorted(touched):
            bank = self.fe.firms.get(bid)
            if bank is not None:
                self._refresh_bank_view(bank, scan=scan_now)
        if self.notes:
            self.load_ms.append((time.perf_counter() - t0) * 1000.0)
            if len(self.load_ms) > LOAD_MAX:
                del self.load_ms[:len(self.load_ms) - LOAD_MAX]

    def _fire_events(self) -> None:
        rel = self._rel()
        for i, ev in enumerate(self.events):
            if i in self.fired:
                continue
            if rel < int(_f(ev.get("tick"), 0)):
                continue
            self.fired.add(i)
            if ev.get("kind") == "retail_demand":
                mult = max(0.0, _f(ev.get("mult"), 1.0))
                tmpl = ev.get("template")
                hit = []
                for sym, deal in self.s.ipos.items():
                    if getattr(deal, "kind", "") != "note" or deal.state not in ("announced", "open"):
                        continue
                    if tmpl and deal.meta.get("template") != tmpl:
                        continue
                    deal.meta["retail_mult"] = mult
                    hit.append(sym)
                self._broadcast("RETAIL_DEMAND", (
                    f"Retail demand ×{mult:g} for open note bookbuilds"
                    + (f" ({tmpl})" if tmpl else "")),
                    {"mult": mult, "template": tmpl, "symbols": hit,
                     "tick": int(self.s.tick)})

    def _preissue(self) -> None:
        """The scenario's pre-issued notes (§26.10), at their window open."""
        rel = self._rel()
        for i, e in enumerate(self.preissue):
            if i in self.pre_done:
                continue
            w = e.get("window") or [rel, rel + 100]
            if rel < int(w[0]):
                continue
            self.pre_done.add(i)
            bank = self.resolve_bank(e.get("bank"))
            if bank is None:
                logger.warning("NOTE preissue %d: no bank %r — skipped", i, e.get("bank"))
                continue
            try:
                sym, _sheet = self.issue(bank, e.get("template"), e.get("underlying"),
                                         dict(e.get("terms") or {}), e.get("units"),
                                         max(1, int(w[1]) - rel - 1),
                                         e.get("issuer_margin", 0.0), source="preissue")
            except FirmError as exc:
                logger.warning("NOTE preissue %d for %s refused: %s", i, bank.id, exc)
                self.fe._emit(bank, "ERROR", f"pre-issued note refused: {exc}",
                              {"code": exc.code, "preissue": i}, scope="teacher")
                continue
            self.fe._queue_state(bank)

    # ── Lifecycle (§26.4) ───────────────────────────────────────────

    def on_day(self, day: int) -> None:
        """Day boundary: observe barriers and autocall dates on the mark."""
        if not self.active:
            return
        for rec in list(self.live_notes()):
            try:
                self._observe(rec, int(day))
            except Exception:
                logger.exception("note observation failed for %s", rec["symbol"])
        for bank in self.banks():
            self._refresh_bank_view(bank)
            start = int(bank.state.get("incorporated_day", 0))
            if day > start and (day - start) % max(1, int(self.fe.period_days)) == 0:
                self._period_close(bank, int(day))

    def _observe(self, rec: dict[str, Any], day: int) -> None:
        S = float(self.s.ref_prices.get(rec["underlying"]) or self._spot(rec["underlying"]))
        if S <= 0:
            return
        t, s0, sym = rec["terms"], float(rec["s0"]), rec["symbol"]
        if rec["template"] == "barrier":
            H = float(t["barrier"]) * s0
            if not rec["knocked"] and day > int(rec["issue_day"]) \
                    and sn.knocked_now(t["kind"], S, H):
                rec["knocked"] = True
                kind = "KNOCK_IN" if t["kind"] == "dip" else "KNOCK_OUT"
                self._broadcast(kind, (
                    f"{sym} {'knocked IN' if kind == 'KNOCK_IN' else 'knocked OUT'}: "
                    f"{rec['underlying']} closed at {S:.2f} vs barrier {H:.2f}"),
                    {"symbol": sym, "level": round(H, 6), "mark": round(S, 6),
                     "day": day})
                if kind == "KNOCK_OUT":
                    self._retire(rec, 0.0, "knocked_out")
                    return
            if day >= int(rec["maturity_day"]):
                K = float(t["strike"]) * s0
                call = t["kind"] in ("uoc", "doc")
                pay = max(S - K, 0.0) if call else max(K - S, 0.0)
                if t["kind"] == "dip" and not rec["knocked"]:
                    pay = 0.0
                cash = pay * float(rec["mult"])
                self._pay(rec, cash, "redemption")
                self._event_payment(rec, "NOTE_REDEMPTION", cash, day)
                self._retire(rec, cash, "matured")
            return
        if rec["template"] == "autocall":
            dates = self._remaining_obs(rec)
            due = [d for d in dates if d <= day]
            for d in due:
                last = d == int(rec["issue_day"]) + int(t["obs_days"][-1])
                rec["last_obs_day"] = d
                cb = float(t["coupon_barrier"]) * s0
                if S >= cb:
                    per = float(t["coupon"]) * ((int(rec["missed"]) + 1)
                                                if t.get("memory", True) else 1)
                    rec["missed"] = 0
                    if per > 0:
                        self._pay(rec, per, "coupon")
                        self._event_payment(rec, "NOTE_COUPON", per, day)
                else:
                    rec["missed"] = int(rec["missed"]) + 1
                if not last and S >= float(t["autocall"]) * s0:
                    self._pay(rec, sn.NOTIONAL, "autocall")
                    self._event_payment(rec, "AUTOCALL", sn.NOTIONAL, day)
                    self._retire(rec, sn.NOTIONAL, "called")
                    return
                if last:
                    ki = float(t["ki"]) * s0
                    prin = sn.NOTIONAL if S >= ki else sn.NOTIONAL * S / s0
                    if S < ki:
                        self._broadcast("KNOCK_IN", (
                            f"{sym} knocked IN at maturity: {rec['underlying']} "
                            f"{S:.2f} below {ki:.2f}"),
                            {"symbol": sym, "level": round(ki, 6), "mark": round(S, 6),
                             "day": day})
                    self._pay(rec, prin, "redemption")
                    self._event_payment(rec, "NOTE_REDEMPTION", prin, day)
                    self._retire(rec, prin, "matured")
                    return
            if due:
                self.reprice(rec)
            return
        if day >= int(rec["maturity_day"]):
            up = max(0.0, S / s0 - 1.0)
            cap = t.get("cap")
            if cap is not None and cap > 1.0:
                up = min(up, cap - 1.0)
            cash = sn.NOTIONAL * (float(t["protection"]) + float(t["participation"]) * up)
            self._pay(rec, cash, "redemption")
            self._event_payment(rec, "NOTE_REDEMPTION", cash, day)
            self._retire(rec, cash, "matured")

    def _event_payment(self, rec: dict[str, Any], kind: str, per_unit: float,
                       day: int) -> None:
        sym = rec["symbol"]
        paid = rec.get("_last_paid", 0.0)
        words = {"NOTE_COUPON": "coupon", "AUTOCALL": "autocalled — redeems",
                 "NOTE_REDEMPTION": "redeems"}[kind]
        self._broadcast(kind, f"{sym} {words} ${per_unit:,.2f} per unit "
                        f"(${paid:,.0f} paid by {rec['bank']})",
                        {"symbol": sym, "per_unit": round(per_unit, 6),
                         "paid": round(paid, 2), "day": day,
                         "shortfall": round(rec.get("_last_short", 0.0), 2)})

    def holders(self, sym: str) -> dict[str, int]:
        return {p.team_id: int(q) for p in self.s.portfolios.values()
                for q in [p.positions.get(sym, 0)] if q and p.role != "observer"}

    def _fund(self, bank: Firm, need: float) -> float:
        """Cash the bank can pay now: its treasury, then its seats' cash, then
        M19's liquidity-failure path (forced wholesale, sweeps, sales)."""
        tre = bank.treasury_by_ccy.get("USD", 0.0)
        if tre + 1e-9 >= need or bank.status == "resolution":
            return max(0.0, tre)
        be = self.fe.bank
        if be is not None:
            try:
                be._sweep_seats(bank, need - tre)
                tre = bank.treasury_by_ccy.get("USD", 0.0)
                if tre + 1e-9 < need:
                    be._raise_cash(bank, need - tre)
            except Exception:
                logger.exception("note payment funding failed for %s", bank.id)
        return max(0.0, bank.treasury_by_ccy.get("USD", 0.0))

    def _pay(self, rec: dict[str, Any], per_unit: float, why: str) -> float:
        """Double entries bank → holders of `per_unit` × position (shorts pay
        the bank). A shortfall becomes arrears owed to the holders."""
        rec["_last_paid"], rec["_last_short"] = 0.0, 0.0
        bank = self.fe.firms.get(rec["bank"])
        held = self.holders(rec["symbol"])
        if bank is None or not held or per_unit <= 0:
            return 0.0
        sym = rec["symbol"]
        # Shorts pay first (their coupons and principal go to the bank).
        for bot, q in sorted(held.items()):
            if q < 0:
                amt = -q * per_unit
                self.fe.apply(bank, FirmAction("transfer", amt, "USD", src=f"seat:{bot}",
                                               dst=f"treasury:{bank.id}",
                                               note=f"{sym} {why}: short pays"))
                self._realise(bot, -amt)
        longs = {b: q for b, q in held.items() if q > 0}
        total = sum(q * per_unit for q in longs.values())
        avail = self._fund(bank, total) if bank.status != "resolution" else 0.0
        frac = 1.0 if total <= 0 else max(0.0, min(1.0, avail / total))
        paid = 0.0
        for bot, q in sorted(longs.items()):
            amt = q * per_unit * frac
            if amt > 1e-9:
                self.fe.apply(bank, FirmAction("transfer", amt, "USD",
                                               src=f"treasury:{bank.id}", dst=f"seat:{bot}",
                                               note=f"{sym} {why}"))
                self._realise(bot, amt if why == "coupon" else 0.0)
                paid += amt
            short = q * per_unit - amt
            if short > 1e-6:
                rec["arrears"][bot] = round(rec["arrears"].get(bot, 0.0) + short, 6)
        rec["paid"] = round(float(rec.get("paid", 0.0)) + paid, 2)
        rec["_last_paid"] = paid
        rec["_last_short"] = total - paid
        self.payments.append({"tick": int(self.s.tick), "symbol": sym, "bank": bank.id,
                              "why": why, "per_unit": round(per_unit, 6),
                              "due": round(total, 2), "paid": round(paid, 2)})
        del self.payments[:-AUDIT_MAX]
        self.fe._emit(bank, "NOTE_PAYMENT",
                      f"{bank.id} paid ${paid:,.0f} on {sym} ({why})"
                      + (f" — SHORT ${total - paid:,.0f}" if total - paid > 1e-6 else ""),
                      {"symbol": sym, "why": why, "per_unit": round(per_unit, 6),
                       "due": round(total, 2), "paid": round(paid, 2),
                       "shortfall": round(total - paid, 2)})
        if total - paid > 1e-6:
            self._shortfall(bank, total - paid)
        for bot in held:
            self._push(bot)
        return paid

    def _realise(self, bot: str, amount: float) -> None:
        p = self.s.portfolios.get(bot)
        if p is not None and amount:
            p.realized_pnl += amount

    def _push(self, bot: str) -> None:
        ws = self.s.clients.get(bot)
        p = self.s.portfolios.get(bot)
        if ws is not None and p is not None:
            self.s._spawn(self.s._send(ws, p.to_message(self.s.ref_prices, self.s.specs)))

    def _shortfall(self, bank: Firm, amount: float) -> None:
        """A payment the bank could not make: M19's liquidity-failure path."""
        st = bank.state
        be = self.fe.bank
        if not st.get("liquidity_failure"):
            st["liquidity_failure"] = int(self.s.tick)
            self.fe._emit(bank, "LIQUIDITY_FAILURE",
                          f"{bank.id} cannot pay ${amount:,.0f} due on its notes from "
                          "its treasury — the venue sells its seats' positions until "
                          "it can", {"shortfall": round(amount, 2), "notes": True})
        if be is not None and bank.status != "resolution" \
                and not be._bank_positions(bank) and not be._seat_cash(bank):
            be._enter_resolution(bank, f"unpaid note payment ${amount:,.0f}")

    def _retry_arrears(self) -> None:
        for rec in self.notes.values():
            if not rec.get("arrears") or rec["status"] == "defaulted":
                continue
            bank = self.fe.firms.get(rec["bank"])
            if bank is None or bank.status == "resolution":
                continue
            need = sum(rec["arrears"].values())
            avail = self._fund(bank, need)
            frac = max(0.0, min(1.0, avail / need)) if need > 0 else 0.0
            if frac <= 0:
                self._shortfall(bank, need)
                continue
            for bot, owed in sorted(rec["arrears"].items()):
                amt = owed * frac
                if bot in self.s.portfolios and amt > 1e-9:
                    self.fe.apply(bank, FirmAction("transfer", amt, "USD",
                                                   src=f"treasury:{bank.id}",
                                                   dst=f"seat:{bot}",
                                                   note=f"{rec['symbol']} arrears"))
                    self._push(bot)
                rec["arrears"][bot] = round(owed - amt, 6)
            rec["arrears"] = {b: v for b, v in rec["arrears"].items() if v > 1e-6}
            rec["paid"] = round(float(rec.get("paid", 0.0)) + need * frac, 2)
            if not rec["arrears"] and bank.state.get("liquidity_failure") \
                    and not any(r.get("arrears") for r in self.notes.values()
                                if r["bank"] == bank.id):
                bank.state["liquidity_failure"] = 0

    def _resolution_defaults(self) -> None:
        """A resolved bank pays its note holders — senior unsecured, after
        depositors and the money market — pro rata (§26.4, NOTE_DEFAULT)."""
        for bank in [f for f in self.fe.firms.values() if f.type == BANK]:
            if bank.status != "resolution" or not bank.state.get("resolved"):
                continue
            recs = [r for r in self.notes.values() if r["bank"] == bank.id
                    and (r["status"] == LIVE or r.get("arrears"))]
            if not recs:
                continue
            claims: list[tuple[dict, str, float]] = []
            for r in recs:
                if r["status"] == LIVE:
                    for bot, q in self.holders(r["symbol"]).items():
                        if q > 0:
                            claims.append((r, bot, q * float(r.get("fair") or 0.0)
                                           * float(r["mult"])))
                for bot, owed in (r.get("arrears") or {}).items():
                    claims.append((r, bot, float(owed)))
            total = sum(c for _r, _b, c in claims)
            avail = max(0.0, bank.treasury_by_ccy.get("USD", 0.0))
            rec_rate = min(1.0, avail / total) if total > 0 else 1.0
            for r, bot, claim in claims:
                amt = claim * rec_rate
                if amt > 1e-9 and bot in self.s.portfolios:
                    self.fe.apply(bank, FirmAction("transfer", amt, "USD",
                                                   src=f"treasury:{bank.id}",
                                                   dst=f"seat:{bot}",
                                                   note=f"{r['symbol']} resolution recovery"))
            for r in recs:
                r["arrears"] = {}
                r["recovery"] = round(rec_rate, 6)
                self._broadcast("NOTE_DEFAULT", (
                    f"{r['symbol']} DEFAULTED with {bank.id}: holders recover "
                    f"{rec_rate:.1%} after depositors and the money market"),
                    {"symbol": r["symbol"], "recovery": round(rec_rate, 6),
                     "issuer": bank.id})
                if r["status"] == LIVE:
                    per = float(r.get("fair") or 0.0) * float(r["mult"]) * rec_rate
                    self._retire(r, per, "defaulted")
                else:
                    r["status"] = "defaulted"

    def _retire(self, rec: dict[str, Any], per_unit_cash: float, status: str) -> None:
        """Close every position at the cash just paid per unit, close the book."""
        s = self.s
        sym = rec["symbol"]
        mult = float(rec["mult"]) or 1.0
        px = float(per_unit_cash) / mult
        book = s.books.get(sym)
        for p in s.portfolios.values():
            q = p.positions.get(sym, 0)
            if q:
                p._book_signed_fill(sym, px, -q, mult)
                p.positions.pop(sym, None)
                p.avg_cost.pop(sym, None)
            if book is not None:
                book.cancel_team_orders(p.team_id)
        rec["outstanding"] = 0
        rec["status"] = status
        rec["closed_tick"] = int(s.tick)
        rec["fair"] = rec["holder"] = 0.0
        if sym in s.books:
            s._unlist(sym)
            s.expired.add(sym)
        s.listed_instruments.pop(sym, None)
        s.ref_prices[sym] = round(px, 6)
        bank = self.fe.firms.get(rec["bank"])
        if bank is not None:
            self._refresh_bank_view(bank)
            self.fe._queue_state(bank)

    # ── Fills: buybacks and the barrier-defence audit ───────────────

    def on_fill(self, bot_id: str, spec: Any, qty: int, price: float) -> None:
        if not self.active:
            return
        firm = self.fe.firm_of(bot_id)
        if spec.asset_class == "note":
            rec = self.notes.get(spec.symbol)
            if rec is not None and qty > 0 and firm is not None \
                    and firm.id == rec["bank"] and rec["status"] == LIVE:
                p = self.s.portfolios.get(bot_id)
                n = min(int(qty), int(rec["outstanding"]), p.positions.get(spec.symbol, 0)
                        if p is not None else 0)
                if n > 0:
                    p.positions[spec.symbol] -= n
                    if p.positions[spec.symbol] == 0:
                        p.positions.pop(spec.symbol, None)
                        p.avg_cost.pop(spec.symbol, None)
                    rec["outstanding"] = int(rec["outstanding"]) - n
                    rec["bought_back"] = int(rec.get("bought_back", 0)) + n
                    self.fe._emit(firm, "NOTE_BUYBACK",
                                  f"{firm.id} bought back {n:,} {spec.symbol} at "
                                  f"{price:.2f}: cancelled", {"symbol": spec.symbol,
                                                            "units": n, "price": price})
                    self._refresh_bank_view(firm)
            return
        if firm is None or firm.type != BANK:
            return
        notes = [r for r in self.live_notes(firm.id)
                 if r["underlying"] == spec.symbol and r["template"] != "cpn"]
        if not notes:
            return
        tpd = max(1, int(config.TICKS_PER_DAY))
        to_close = tpd - (self._rel() % tpd)
        if to_close > DEFENCE_TICKS:
            return
        today = self._today()
        for r in notes:
            if r["template"] == "autocall" and (today + 1) not in self._remaining_obs(r):
                continue
            self.audit.append({"tick": int(self.s.tick), "bank": firm.id, "seat": bot_id,
                               "symbol": spec.symbol, "qty": int(qty),
                               "price": round(float(price), 6), "note": r["symbol"],
                               "ticks_to_observation": int(to_close),
                               "barrier_distance": self.barrier_distance(r)})
            logger.warning("BARRIER DEFENCE AUDIT: %s (%s) traded %+d %s %d ticks "
                           "before %s observes", bot_id, firm.id, qty, spec.symbol,
                           to_close, r["symbol"])
            # Teacher-only and taped: visible, not blocked (§26.15).
            self.fe._emit(firm, "BARRIER_DEFENCE",
                          f"{bot_id} traded {int(qty):+d} {spec.symbol} {to_close} ticks "
                          f"before {r['symbol']} observes", dict(self.audit[-1]),
                          scope="teacher")
            del self.audit[:-AUDIT_MAX]
            break

    # ── Issuer risk, scan and capital (§26.5) ───────────────────────

    def _hedges(self, bank: Firm, und: str) -> list[tuple[str, int, Any]]:
        """(symbol, qty, spec) of the bank seats' positions on `und`: the
        underlying itself and its listed options."""
        out = []
        for b in bank.seats:
            p = self.s.portfolios.get(b)
            if p is None:
                continue
            for sym, q in p.positions.items():
                if not q:
                    continue
                spec = self.s.specs[sym]
                if sym == und or (spec.asset_class == "option" and spec.underlying == und):
                    out.append((sym, int(q), spec))
        return out

    def scan(self, bank: Firm) -> dict[str, Any]:
        """The note book + hedges per underlying on the span_lite grid (or
        vix_scan's for ARENA10) plus two barrier points per live barrier note
        at H ∓ 1 tick (the discontinuity the grid steps over)."""
        import exchange.margin_scan as ms
        import exchange.vix_scan as vxs
        by_und: dict[str, list[dict[str, Any]]] = {}
        for r in self.live_notes(bank.id):
            by_und.setdefault(r["underlying"], []).append(r)
        out: dict[str, Any] = {"loss": 0.0, "by_underlying": {}}
        pct, vol = float(config.SPAN_PRICE_SCAN_PCT), float(config.SPAN_VOL_SCAN_PTS)
        now = self._now()
        for und, recs in sorted(by_und.items()):
            S = self._spot(und)
            if S <= 0:
                continue
            pts = (vxs.scenarios(S, pct, vol) if und == "ARENA10"
                   else ms.scan_scenarios(S, pct, vol))
            try:
                tick = float(self.s.specs[und].tick_size or 0.01)
            except Exception:
                tick = 0.01
            for r in recs:
                H = self.barrier_level(r)
                if H is not None and r["template"] == "barrier" and not r["knocked"]:
                    pts += [(H - tick - S, 0.0), (H + tick - S, 0.0)]
            worst, worst_pt = 0.0, None
            for dS, dsig in pts:
                d_liab = 0.0
                for r in recs:
                    units = float(r["outstanding"]) * float(r["mult"])
                    if r["template"] == "autocall":
                        g = r.get("greeks") or {}
                        de, ga, ve = (_f(g.get("delta")), _f(g.get("gamma")),
                                      _f(g.get("vega")))
                        gterm = 0.5 * ga * dS * dS
                        cap = abs(de * dS)
                        gterm = max(-cap, min(cap, gterm))
                        dv = de * dS + gterm + ve * dsig * 100.0
                    else:
                        base = float(r.get("fair") or 0.0)
                        dv = self.value(r, 0.0, max(1e-6, S + dS), dsig, now=now) - base
                    d_liab += units * dv
                d_hedge = 0.0
                for sym, q, spec in self._hedges(bank, und):
                    if sym == und:
                        d_hedge += q * dS * float(spec.multiplier)
                    else:
                        a = getattr(self.s.options, "analytics", {}).get(sym) or {}
                        d_hedge += q * float(spec.multiplier) * (
                            _f(a.get("delta")) * dS + 0.5 * _f(a.get("gamma")) * dS * dS
                            + _f(a.get("vega")) * dsig * 100.0)
                loss = -(d_hedge - d_liab)
                if loss > worst:
                    worst, worst_pt = loss, (round(dS, 6), round(dsig, 6))
            out["by_underlying"][und] = {"loss": round(worst, 2), "point": worst_pt,
                                         "points": len(pts)}
            out["loss"] += worst
        out["loss"] = round(out["loss"], 2)
        return out

    def rwa_lines(self, bank: Firm) -> dict[str, float]:
        """§19.6 addition: market-risk RWA = 12.5 × max(0, scan loss)."""
        if not self.active or not self.live_notes(bank.id):
            return {}
        sc = (bank.state.get("structured") or {}).get("scan") or self.scan(bank)
        loss = _f(sc.get("loss"))
        return {"structured_market_risk": 12.5 * max(0.0, loss)} if loss > 0 else {}

    def liquidity_due(self, bank: Firm) -> float:
        """Notes maturing within 2 periods: the liquidity ratio's denominator."""
        if not self.active:
            return 0.0
        horizon = self._today() + 2 * max(1, int(self.fe.period_days))
        return sum(float(r["outstanding"]) * float(r.get("fair") or 0.0) * float(r["mult"])
                   for r in self.live_notes(bank.id) if int(r["maturity_day"]) <= horizon)

    def firm_aggregates(self, firm: Firm) -> dict[str, float]:
        """§26.5 limits: the bank's gross and vega include its notes (gross
        at the liability, vega as the bank's short exposure per vol point)."""
        if not self.active or firm.type != BANK:
            return {}
        live = self.live_notes(firm.id)
        if not live:
            return {}
        vega = -sum(float(r["outstanding"]) * float(r["mult"])
                    * _f((r.get("greeks") or {}).get("vega")) for r in live)
        return {"gross": self.liability(firm.id), "vega": vega}

    def _period_close(self, bank: Firm, day: int) -> None:
        """At the bank's period close: the structured book's net delta per
        underlying against DELTA_BAND × 10 (the §26.14 readiness input)."""
        view = bank.state.get("structured") or {}
        greeks = view.get("greeks") or {}
        if not greeks:
            return
        band = float(config.DELTA_BAND) * 10.0
        net = {u: round(_f(g.get("net_delta")), 4) for u, g in greeks.items()}
        rec = {"day": int(day), "tick": int(self.s.tick), "net_delta": net,
               "band": band, "hedged": all(abs(v) <= band for v in net.values())}
        closes = bank.state.setdefault("structured_closes", [])
        closes.append(rec)
        del closes[:-200]
        self.fe._emit(bank, "NOTE_BOOK_CLOSE",
                      f"{bank.id} structured book at the period close: net delta "
                      + ", ".join(f"{u} {v:+,.0f}" for u, v in net.items())
                      + f" (band ±{band:,.0f})", rec)

    def liability(self, bank_id: str) -> float:
        return sum(float(r["outstanding"]) * float(r.get("fair") or 0.0) * float(r["mult"])
                   for r in self.live_notes(bank_id))

    def _attribute(self, bank: Firm, view: dict[str, Any]) -> None:
        """Mark-to-market P&L since the last refresh: the notes (−Δ liability
        on what was outstanding) and the hedges (Δ mark on what was held)."""
        st = bank.state.setdefault("structured_attr", {"note_pnl": 0.0, "hedge_pnl": 0.0,
                                                       "last": {}, "by_und": {}})
        last = st.get("last") or {}
        cur: dict[str, Any] = {"notes": {}, "hedges": {}}
        note_d = hedge_d = 0.0
        by_und = st.setdefault("by_und", {})
        for r in self.live_notes(bank.id):
            key = r["symbol"]
            val = float(r.get("fair") or 0.0) * float(r["mult"])
            cur["notes"][key] = [int(r["outstanding"]), val]
            prev = (last.get("notes") or {}).get(key)
            if prev:
                d = -prev[0] * (val - prev[1])
                note_d += d
                u = by_und.setdefault(r["underlying"], {"note_pnl": 0.0, "hedge_pnl": 0.0})
                u["note_pnl"] = round(u["note_pnl"] + d, 6)
        unds = sorted({r["underlying"] for r in self.notes.values()
                       if r["bank"] == bank.id and r["status"] in (LIVE, "called",
                                                                    "matured")})
        for und in unds:
            for sym, q, spec in self._hedges(bank, und):
                mark = float(self.s.ref_prices.get(sym) or 0.0) * float(spec.multiplier)
                prev_q = cur["hedges"].get(sym, [0, mark, und])[0]
                cur["hedges"][sym] = [prev_q + q, mark, und]       # summed over seats
        for sym, (q, mark, und) in (last.get("hedges") or {}).items():
            try:
                now_mark = (float(self.s.ref_prices.get(sym) or 0.0)
                            * float(self.s.specs[sym].multiplier))
            except Exception:
                now_mark = mark
            d = q * (now_mark - mark)
            hedge_d += d
            u = by_und.setdefault(und, {"note_pnl": 0.0, "hedge_pnl": 0.0})
            u["hedge_pnl"] = round(u["hedge_pnl"] + d, 6)
        st["note_pnl"] = round(float(st["note_pnl"]) + note_d, 6)
        st["hedge_pnl"] = round(float(st["hedge_pnl"]) + hedge_d, 6)
        st["last"] = cur
        if note_d or hedge_d:
            self.attribution.append({"tick": int(self.s.tick), "bank": bank.id,
                                     "note_pnl": st["note_pnl"],
                                     "hedge_pnl": st["hedge_pnl"],
                                     "by_und": {k: dict(v) for k, v in by_und.items()}})
            del self.attribution[:-ATTRIB_MAX]

    def _refresh_bank_view(self, bank: Firm, scan: bool = True) -> None:
        """FirmState.extra.structured (§26.5) and the liability the bank's
        balance sheet reads (risk-free fair value, no DVA)."""
        if not self.active:
            return
        recs = [r for r in self.notes.values() if r["bank"] == bank.id]
        if not recs:
            return
        live = [r for r in recs if r["status"] == LIVE]
        greeks: dict[str, dict[str, float]] = {}
        dist: dict[str, float] = {}
        for r in live:
            g = r.get("greeks") or {}
            u = float(r["outstanding"]) * float(r["mult"])
            agg = greeks.setdefault(r["underlying"], {"delta": 0.0, "gamma": 0.0,
                                                      "vega": 0.0})
            # The bank is SHORT what it sold: its exposure is −units × Greek.
            agg["delta"] -= u * _f(g.get("delta"))
            agg["gamma"] -= u * _f(g.get("gamma"))
            agg["vega"] -= u * _f(g.get("vega"))
            bd = self.barrier_distance(r)
            if bd is not None:
                dist[r["symbol"]] = round(bd, 6)
        for und, agg in greeks.items():
            for sym, q, spec in self._hedges(bank, und):
                if sym == und:
                    agg["hedge_delta"] = agg.get("hedge_delta", 0.0) + q * float(spec.multiplier)
                else:
                    a = getattr(self.s.options, "analytics", {}).get(sym) or {}
                    agg["hedge_delta"] = agg.get("hedge_delta", 0.0) + (
                        q * float(spec.multiplier) * _f(a.get("delta")))
            agg["net_delta"] = agg["delta"] + agg.get("hedge_delta", 0.0)
            for k in list(agg):
                agg[k] = round(agg[k], 4)
        view = {"notional": round(sum(self._notional(r, r["outstanding"]) for r in live), 2),
                "estimated_value": round(sum(float(r["outstanding"]) * r["estimated_value"]
                                             * float(r["mult"]) for r in live), 2),
                "fair": round(self.liability(bank.id), 2),
                "holder_value": round(sum(float(r["outstanding"]) * float(r.get("holder") or 0.0)
                                          * float(r["mult"]) for r in live), 2),
                "day_one_margin": round(sum(_f(r.get("day_one")) for r in recs), 2),
                "issuer_spread_bp": round(self.spread_bp(bank), 4),
                "greeks": greeks, "barrier_distance": dist,
                "notes": [self.public(r) for r in recs][-20:],
                "paid": round(sum(_f(r.get("paid")) for r in recs), 2),
                "arrears": round(sum(sum((r.get("arrears") or {}).values()) for r in recs), 2)}
        bank.state["structured"] = view
        self._attribute(bank, view)
        attr = bank.state.get("structured_attr") or {}
        view["hedge_pnl"] = round(_f(attr.get("hedge_pnl")), 2)
        view["note_pnl"] = round(_f(attr.get("note_pnl")), 2)
        view["attribution"] = {k: {kk: round(vv, 2) for kk, vv in v.items()}
                               for k, v in (attr.get("by_und") or {}).items()}
        prev = (bank.state.get("_structured_prev") or {}).get("scan")
        if not live:
            sc = {"loss": 0.0, "by_underlying": {}}
        elif scan or prev is None:
            sc = self.scan(bank)
        else:
            sc = prev                 # the scan has its own slot (on_tick)
        view["scan"] = sc
        bank.state["_structured_prev"] = {"scan": sc}
        view["rwa_addon"] = round(12.5 * max(0.0, _f(sc.get("loss"))), 2)
        view["liquidity_due"] = round(self.liquidity_due(bank), 2)

    def public(self, r: dict[str, Any]) -> dict[str, Any]:
        """What MarketData.note() and the dashboards show for a note."""
        nxt = None
        if r["status"] == LIVE:
            if r["template"] == "autocall":
                rem = self._remaining_obs(r)
                nxt = rem[0] if rem else None
            else:
                nxt = min(self._today() + 1, int(r["maturity_day"]))
        return {"symbol": r["symbol"], "template": r["template"], "issuer": r["bank"],
                "underlying": r["underlying"], "terms": dict(r["terms"]),
                "s0": round(float(r["s0"]), 6), "issue_day": int(r["issue_day"]),
                "maturity_day": int(r["maturity_day"]), "status": r["status"],
                "units": int(r["units"]), "outstanding": int(r["outstanding"]),
                "issue_price": r["issue_price"],
                "estimated_value": round(float(r["estimated_value"]), 6),
                "fair": round(float(r.get("fair") or 0.0), 6),
                "holder_value": round(float(r.get("holder") or 0.0), 6),
                "issuer_spread_bp": round(float(r.get("spread_bp")
                                                or self.spread_bp(r["bank"])), 4),
                "barrier": self.barrier_level(r),
                "barrier_distance": (self.barrier_distance(r) if r["status"] == LIVE
                                     else None),
                "knocked": bool(r.get("knocked")), "missed": int(r.get("missed", 0)),
                "next_observation": nxt, "unit_value": float(r["mult"]),
                "greeks": {k: round(_f(v), 6) for k, v in (r.get("greeks") or {}).items()},
                "recovery": r.get("recovery")}

    def instrument_mark(self, spec: Any, mid: float, mark: float) -> dict[str, Any]:
        """BookSnapshot.instrument_mark for a note (protocol ≥ 2)."""
        r = self.notes.get(spec.symbol)
        if r is None:
            return {}
        out = {"estimated_value": round(float(r["estimated_value"]), 6),
               "fair": round(float(r.get("fair") or 0.0), 6),
               "holder_value": round(float(r.get("holder") or 0.0), 6),
               "issuer_spread_bp": round(float(r.get("spread_bp") or 0.0), 4),
               "outstanding": int(r["outstanding"]),
               "knocked": 1.0 if r.get("knocked") else 0.0}
        bd = self.barrier_distance(r) if r["status"] == LIVE else None
        if bd is not None:
            out["barrier_distance"] = round(bd, 6)
        if r["template"] == "autocall":
            rem = self._remaining_obs(r)
            if rem:
                out["next_observation"] = rem[0]
        return out

    # ── Persistence (FirmEngine.to_dict ext block, only with notes) ─

    def to_dict(self) -> dict[str, Any]:
        if not self.notes:
            return {}
        return {"notes": {s: {k: v for k, v in r.items() if not k.startswith("_")}
                          for s, r in self.notes.items()},
                "seq": dict(self.seq), "audit": list(self.audit[-100:])}

    def restore(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        for sym, r in (raw.get("notes") or {}).items():
            if isinstance(r, dict) and r.get("symbol") == sym:
                self.notes[str(sym)] = dict(r)
        self.seq.update({str(k): int(v) for k, v in (raw.get("seq") or {}).items()})
        self.audit = [dict(a) for a in raw.get("audit") or [] if isinstance(a, dict)]
