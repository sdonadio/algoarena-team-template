"""
exchange/firm_types/bank_engine.py — the server side of the bank (M19).

docs/MULTI_ASSET_IMPLEMENTATION.md §19.2–§19.7. One BankEngine per venue,
attached to the FirmEngine (`server.firms.bank`) only in a week whose
scenario turns on `banks_enabled` (it requires `firms_enabled`). It owns
everything that needs the server — the specs, the clients' portfolios, the
forced-sale primitive — and that the pure firm-type hooks cannot do:

    relationships   who is whose prime-brokerage client (scenario / teacher
                    `set_prime_broker` + the bank's `accept_client`)
    the PB book     every client's margin excess E_c, drawn, credit limit;
                    pre-trade PB_MARGIN; margin calls; the liquidation
                    waterfall by rank; seizure of rank-8 holdings; defaults
    funding         interest (deposits, wholesale, PB loans, idle cash) in
                    scored weeks; the house money market; withdrawals with
                    notice and the liquidity-failure path
    capital         RWA, the three ratios, warning / breach / resolution and
                    their consequences; the §19.5 stressed-bank feedback
    depositors      the §19.2 rule at every period close (house accounts,
                    applied by the engine — deterministic, no instruction
                    burst)
    events          bank_run, counterparty_default, liquidity_crisis (§19.7)

Money: every movement is a FirmEngine.apply double entry. A PB loan is a
client seat's negative cash; the bank FUNDS it by moving the same amount
from its treasury to the clearing account `house:pb_<bank>` (so the bank's
`pb_loans` asset is that balance and its equity is unchanged by a draw). A
repayment moves it back; a default writes it off from the clearing account
to the client seat (the client's negative cash is reset, the loss moves to
the bank). Interest has a named counterparty (`house:depositors`,
`house:mm`, `house:cash_rate`), deposit-insurance payouts come from
`house:deposit_insurance`.
"""

from __future__ import annotations

import dataclasses

import logging
import math
import time
import weakref
from typing import Any

import exchange.config as config
import exchange.fx_ledger as fx_ledger
import exchange.instruments as instruments
import exchange.margin as margin_mod
import shared.roster as roster_shape
from exchange.firm_types import bank as B
from exchange.firm_types import depositors as dep
from exchange.firm_types.house_pb import PBLine
from exchange.firms import RATIO_SENTINEL, Firm, FirmAction, FirmError
from shared.messages import ErrorMsg, SessionEvent

logger = logging.getLogger("exchange.bank")

KINDS = ("bank_run", "counterparty_default", "liquidity_crisis")
HOUSE_DEPOSITOR = "house_depositors"


def install(engine: Any) -> None:
    """exchange/firm_types.install_all: attach the bank engine to a
    FirmEngine (once) as ext["bank"] and `engine.bank`; inert until a week
    turns banks_enabled on."""
    if "bank" not in engine.ext:
        engine.ext["bank"] = BankEngine(engine)
    engine.bank = engine.ext["bank"]


#: Live bank engines (weak): the one module-level M18 PB resolver asks each
#: in turn, so a test process with many servers never crosses lenders.
_ENGINES: "weakref.WeakSet[BankEngine]" = weakref.WeakSet()


def _bank_pb_resolver(fund: Firm, ctx: Any, house_line: PBLine) -> PBLine | None:
    """HedgeFund.PB_RESOLVERS["bank"] (M18 §18.5 hook): the line of a fund
    whose params["pb"] names a bank that accepted it, else None (the house
    line stays). See BankEngine.pb_line."""
    for eng in list(_ENGINES):
        line = eng.pb_line(fund, house_line)
        if line is not None:
            return line
    return None


def _hook_hedge_funds() -> None:
    """Register the resolver with M18's hedge-fund type (idempotent; a
    no-op if the module is absent)."""
    try:
        from exchange.firm_types.hedge_fund import HedgeFund
    except Exception:                                  # pragma: no cover
        return
    HedgeFund.PB_RESOLVERS["bank"] = _bank_pb_resolver


def _fin(x: float) -> float:
    """A JSON-safe ratio (inf → the wire sentinel)."""
    return RATIO_SENTINEL if math.isinf(x) or math.isnan(x) else round(float(x), 6)


class BankEngine:
    """Prime brokerage, funding, capital and the bank events for one venue."""

    def __init__(self, firms_engine: Any) -> None:
        self.fe = firms_engine
        self.s = firms_engine.s
        self.active = False
        self.cfg: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        self.crisis: dict[str, Any] | None = None
        self.client_calc: dict[str, dict[str, Any]] = {}   # client firm id → calc
        self._pb_seats: frozenset[str] = frozenset()
        self.perf = {"pass_s": 0.0, "passes": 0, "max_ms": 0.0}
        self.contagion: list[dict[str, Any]] = []          # evidence for the sim

    # ── The firm-type extension interface (M20 install_all) ─────────
    # Everything the bank does runs from maintenance_pass / on_day /
    # configure; the other FirmEngine extension hooks are no-ops. Bank
    # state lives in the firms' own state (persisted with them).

    def reset(self) -> None:
        self.active = False
        self.events, self.crisis = [], None
        self.client_calc = {}
        self._pb_seats = frozenset()
        self.contagion = []
        _ENGINES.discard(self)

    def on_incorporated(self, firm: Firm) -> None:
        return None

    def on_fill(self, bot_id: str, spec: Any, qty: int, price: float) -> None:
        return None

    def on_tick(self) -> None:
        return None

    def check_order(self, team_id: str, spec: Any, symbol: str, side: str,
                    cur: int, worst_pos: int) -> ErrorMsg | None:
        return None                     # the bank's checks: check_order_pb

    def may_reduce(self, symbol: str, team_pos: int, worst_team: int) -> bool:
        return False

    def drain(self) -> None:
        return None

    async def deliver(self) -> None:
        return None

    def on_snapshot(self, firm: Firm) -> None:
        return None

    def to_dict(self) -> dict[str, Any]:
        return {}

    def restore(self, raw: Any) -> None:
        return None

    # ── Lifecycle ────────────────────────────────────────────────────

    def configure(self, scen: Any) -> None:
        """set_week, BEFORE the scenario's incorporations: register `bank`,
        read the block and the week's bank events, incorporate the banks and
        the house hedge fund the block names."""
        self.active = bool(self.fe.active and scen.flag(B.FLAG))
        if not self.active:
            self.events, self.crisis = [], None
            self._pb_seats = frozenset()
            _ENGINES.discard(self)
            return
        B.register(self.s.registry)
        _ENGINES.add(self)
        _hook_hedge_funds()
        self.cfg = dict(((self.fe.cfg.get("types") or {}).get("bank")) or {})
        self.crisis = None
        fired = set()
        for f in self.fe.firms.values():
            fired |= set(f.state.get("bank_events_fired") or [])
        self.events = []
        for i, raw in enumerate(scen.events or []):
            if isinstance(raw, dict) and raw.get("kind") in KINDS:
                ev = dict(raw)
                ev["_key"] = f"{ev['kind']}@{int(ev.get('tick', 0))}#{i}"
                ev["_fired"] = ev["_key"] in fired
                self.events.append(ev)
        self._pre_incorporate()

    def post_configure(self) -> None:
        """After the scenario's incorporations: alternate clients across
        banks (`pb_assign: "alternate"`), fund the desks, publish."""
        if not self.active:
            return
        pairs = dict(self.cfg.get("pb_pairs") or {})      # team → bank id
        for f in self.fe.firms.values():
            if (f.live and f.type != B.TYPE_NAME and "pb_seen" not in f.state
                    and f.state.get("source") == "scenario"):
                for team in f.owner_team_ids:
                    lender = pairs.get(team)
                    if lender in self.fe.firms and f.params.get("pb") in (None, "", "house"):
                        f.params["pb"] = lender
        if self.cfg.get("pb_assign") == "alternate":
            banks = sorted(self.banks(), key=lambda f: f.id)
            if banks:
                i = 0
                for f in sorted(self.fe.firms.values(), key=lambda f: f.id):
                    if (not f.live or f.type == B.TYPE_NAME or "pb_seen" in f.state
                            or f.state.get("source") != "scenario"
                            or f.params.get("pb") not in (None, "", "house")):
                        continue
                    f.params["pb"] = banks[i % len(banks)].id
                    i += 1
        self._place_scaled_deposits()
        self._sync_relationships()
        for bank in self.banks():
            self._refresh_bank(bank)

    def _pre_incorporate(self) -> None:
        roster = config._read_roster()
        names = list(self.cfg.get("banks") or [])
        n_auto = int(self.cfg.get("auto_banks", 0) or 0)
        if n_auto > 0 and not names:
            cands = sorted(t for t, c in roster.items()
                           if (c.get("brokers") or c.get("broker"))
                           and not self.fe._house_team(c) and not t.startswith("house_"))
            names = cands[:n_auto]
        for i, team in enumerate(names):
            fid = f"bank_{i + 1}"
            if fid in self.fe.firms or self.fe._team_has_firm(team):
                continue
            ok, detail, _ = self.fe.incorporate(team, B.TYPE_NAME, firm_id=fid,
                                                source="scenario")
            if not ok:
                logger.warning("BANK scenario incorporation of %r skipped: %s",
                               team, detail)
        hh = self.cfg.get("house_hf")
        if isinstance(hh, dict):
            team = str(hh.get("team") or "house_hf")
            fid = str(hh.get("firm_id") or "house_hf")
            if team in roster and fid not in self.fe.firms \
                    and not self.fe._team_has_firm(team):
                ftype = ("hedge_fund" if self.s.scenario.flag("hedge_funds_enabled")
                         else "prop")
                ok, detail, _ = self.fe.incorporate(
                    team, ftype, firm_id=fid,
                    params={"pb": str(hh.get("lender") or "bank_1")},
                    source="scenario")
                if not ok:
                    logger.warning("BANK house_hf incorporation skipped: %s", detail)

    def _place_scaled_deposits(self) -> None:
        """`initial_deposits_mult`: once a bank's seats have capital, the
        house depositors place mult × its equity; then `desk_funding_frac`
        of the deposits goes to the desk. Each happens once per bank."""
        frac = float(self.cfg.get("desk_funding_frac", 0.0) or 0.0)
        for bank in self.banks():
            st = bank.state
            mult = bank.params.get("initial_deposits_mult")
            if mult and not st.get("deposits_placed"):
                self.fe.revalue(bank)
                eq = bank.balance_sheet.equity
                if eq <= 0:
                    continue
                d0 = float(mult) * eq
                self.fe.apply(bank, FirmAction("transfer", d0, "USD",
                                               src="house:depositors",
                                               dst=f"treasury:{bank.id}",
                                               note="initial deposits"))
                st["deposits"] = float(st.get("deposits", 0.0)) + d0
                st["deposits_placed"] = round(d0, 2)
            elif not mult:
                st.setdefault("deposits_placed", True)
            if frac > 0 and st.get("deposits_placed") and not st.get("desk_funded"):
                self._fund_desk(bank, frac)

    def _fund_desk(self, bank: Firm, frac: float) -> None:
        """Teacher option `desk_funding_frac`: that share of the initial
        deposits goes to the market-making desk at incorporation (the bank
        lends its deposits out; the treasury keeps the rest as liquidity)."""
        desk = self._desk_seat(bank)
        amount = frac * float(bank.state.get("deposits", 0.0))
        if desk is None or amount <= 0 or bank.treasury_by_ccy.get("USD", 0.0) < amount:
            return
        self.fe._flow_adjust(desk, amount)
        self.fe.apply(bank, FirmAction("transfer", amount, "USD",
                                       src=f"treasury:{bank.id}", dst=f"seat:{desk}",
                                       note="deposits funded to the desk"))
        bank.state["desk_funded"] = round(amount, 2)

    # ── Views ────────────────────────────────────────────────────────

    def banks(self) -> list[Firm]:
        return [f for f in self.fe.firms.values()
                if f.type == B.TYPE_NAME and f.live]

    def lender_of(self, firm: Firm | None) -> Firm | None:
        """The bank whose PB client `firm` is (accepted), else None."""
        if firm is None or not firm.live or firm.type == B.TYPE_NAME:
            return None
        pb = firm.params.get("pb")
        bank = self.fe.firms.get(pb) if isinstance(pb, str) else None
        if bank is None or bank.type != B.TYPE_NAME or not bank.live \
                or bank.status == "resolution":
            return None
        return bank if firm.id in (bank.state.get("clients") or []) else None

    def pb_seats(self) -> frozenset[str]:
        """Seats whose borrowed cash is a bank PB loan (their margin carry is
        the bank's PB rate, charged here, not MARGIN_RATE_PER_TICK)."""
        return self._pb_seats if self.active else frozenset()

    def pb_rate(self, bank: Firm) -> float:
        """The bank's PB loan rate: funding zero(0.25) + its PB spread."""
        return self._r3m() + B.pb_spread_bp_of(bank) / 1e4

    def pb_line(self, fund: Firm, house_line: PBLine) -> PBLine | None:
        """M18's PB line for a fund this bank lends to (§18.5 × §19.4): the
        bank is the lender, the rate its funding + PB spread, the limit its
        client credit limit; `lender_charges` — the bank's own accrual, not
        the hedge fund's house-PB hook, charges the interest. None when the
        fund is not this engine's or no accepting bank lends to it."""
        if not self.active or self.fe.firms.get(fund.id) is not fund:
            return None
        bank = self.lender_of(fund)
        if bank is None:
            return None
        calc = self.client_calc.get(fund.id) or self.client_numbers(bank, fund)
        return PBLine(lender=bank.id, limit=max(0.0, float(calc["limit"])),
                      drawn=float(house_line.drawn), rate=self.pb_rate(bank),
                      lender_charges=True)

    def _is_pb_financed(self, firm: Firm | None) -> bool:
        """An M18 hedge fund (or any type trading on a PB line)."""
        if firm is None:
            return False
        try:
            return bool(getattr(self.s.registry.firm_type(firm.type), "pb_financed", False))
        except KeyError:
            return False

    def _desk_seat(self, bank: Firm) -> str | None:
        for b in bank.seats:
            p = self.s.portfolios.get(b)
            if p is not None and p.role == "broker":
                return b
        return next((b for b in bank.seats if b in self.s.portfolios), None)

    def _prop_seat(self, bank: Firm) -> str | None:
        for b in bank.seats:
            p = self.s.portfolios.get(b)
            if p is not None and p.role == "trader":
                return b
        return self._desk_seat(bank)

    def _r3m(self) -> float:
        ms = getattr(self.s, "market_state", None)
        if ms is not None and getattr(ms, "active", False):
            try:
                c = ms.curve("USD")
                if c is not None:
                    return float(c.zero(0.25))
            except Exception:
                pass
        return B.FLAT_RATE

    def _per_tick(self, rate: float) -> float:
        return float(rate) / (252.0 * max(1, int(config.TICKS_PER_DAY)))

    def _crisis_mult(self) -> float:
        return float(self.crisis.get("haircut_mult", 1.25)) if self.crisis else 1.0

    def haircuts_for(self, bank: Firm) -> dict[str, float]:
        """The bank's effective haircuts: its table × the §19.5 stress
        multiplier (below the buffer) × the liquidity-crisis multiplier."""
        stress = float(bank.params.get("stress_haircut_mult", 1.5)) \
            if bank.state.get("stressed") else 1.0
        return B.effective_haircuts(B.haircuts_of(bank), stress, self._crisis_mult())

    def haircut_mult(self, bank: Firm) -> float:
        stress = float(bank.params.get("stress_haircut_mult", 1.5)) \
            if bank.state.get("stressed") else 1.0
        return stress * self._crisis_mult()

    # ── Holdings and the margin maths ───────────────────────────────

    def holding(self, symbol: str, qty: int, avg: float | None = None) -> B.Holding:
        s = self.s
        spec = s.specs[symbol]
        mark = s.ref_prices.get(symbol, avg or 0.0) or 0.0
        avg = mark if avg is None else avg
        rate = (fx_ledger.rate_to_base(spec.currency)
                if spec.currency != config.BASE_CURRENCY else 1.0)
        key = B.classify(spec)
        if spec.is_margin_settled:
            value = (mark - avg) * qty * spec.multiplier * rate
            try:
                im = margin_mod.model_for(spec).requirement(spec, qty, mark) * rate
            except Exception:
                im = 0.0
            return B.Holding(symbol, key, qty, value, im=im, margin_settled=True)
        value = instruments.position_value(spec, qty, avg, mark) * rate
        dn = vega = 0.0
        if spec.asset_class == "option":
            a = getattr(s.options, "analytics", {}).get(symbol) or {}
            und = s.ref_prices.get(spec.underlying or "", 0.0) or 0.0
            dn = abs(float(a.get("delta", 0.0)) * qty * spec.multiplier * und * rate)
            vega = float(a.get("vega", 0.0)) * qty * spec.multiplier
        return B.Holding(symbol, key, qty, value, delta_notional=dn, vega=vega)

    def holdings_of(self, p: Any) -> list[B.Holding]:
        out = [self.holding(sym, q, p.avg_cost.get(sym))
               for sym, q in p.positions.items() if q]
        repo = getattr(self.s, "repo", None)
        if repo is not None and repo.active and any(h.key == "repo" for h in out):
            # M24 §24.5: a repo borrowing counts only for its haircut
            # shortfall (its bonds are encumbered, so not PB collateral).
            out = [dataclasses.replace(h, value=repo.pb_value(p.team_id, h.symbol))
                   if h.key == "repo" else h for h in out]
        if any(h.key == "cds" for h in out):
            # M21 §21.9: the portfolio's cds_lite requirement enters E_c as
            # initial margin (one portfolio-level line).
            out.append(B.Holding("CDS_LITE", "cds", 0, 0.0,
                                 im=margin_mod.cds_requirement(p.positions, self.s.specs)))
        return out

    def _unencumbered(self, bot: str, hs: list[B.Holding]) -> list[B.Holding]:
        """M22 §22.8: units pledged to a pending primary request (or, M24, a
        repo) are not collateral until struck — their share of each long
        holding's value is left out. The empty ledger returns `hs` as is."""
        led = getattr(self.s, "encumbrances", None)
        if not led:
            return hs
        out = []
        tick = getattr(self.s, "tick", None)
        for h in hs:
            enc = led.encumbered(bot, h.symbol, tick, ("primary", "repo_collateral"))
            if enc and h.qty > 0 and not h.margin_settled:
                keep = max(0, h.qty - enc) / h.qty
                h = dataclasses.replace(h, qty=max(0, h.qty - enc), value=h.value * keep)
            out.append(h)
        return out

    @staticmethod
    def cash_base(p: Any) -> float:
        return sum(float(v) * (1.0 if c == config.BASE_CURRENCY
                               else fx_ledger.rate_to_base(c))
                   for c, v in p.cash_by_ccy.items())

    def client_numbers(self, bank: Firm, client: Firm,
                       haircuts: dict[str, float] | None = None) -> dict[str, Any]:
        """E_c, drawn_c, collateral, credit limit for one client (§19.4)."""
        hc = haircuts or self.haircuts_for(bank)
        cash = excess = drawn = coll = 0.0
        seats = []
        for b in client.seats:
            p = self.s.portfolios.get(b)
            if p is None:
                continue
            seats.append(b)
            c = self.cash_base(p)
            hs = self.holdings_of(p)
            if self._has_notes:
                hs = self._own_notes(bank, hs)          # M26 §26.6 wrong-way
            cash += c
            drawn += max(0.0, -c)
            excess += B.margin_excess(c, hs, hc)
            coll += B.collateral_value(self._unencumbered(b, hs), hc)
        nav = float(client.balance_sheet.equity)
        limits = bank.state.get("credit_limits") or {}
        limit = (float(limits[client.id]) if client.id in limits else
                 float(bank.params.get("client_credit_mult", 3.0)) * max(0.0, nav))
        return {"excess": excess, "drawn": drawn, "collateral": coll,
                "limit": limit, "nav": nav, "cash": cash, "seats": seats}

    @property
    def _structured(self) -> Any:
        """M26: the structured-notes extension while its week flag is on."""
        e = self.fe.ext.get("structured")
        return e if e is not None and getattr(e, "active", False) else None

    @property
    def _has_notes(self) -> bool:
        e = self._structured
        return bool(e is not None and e.notes)

    def _own_notes(self, bank: Firm, hs: list[B.Holding]) -> list[B.Holding]:
        """M26 §26.6: a note issued by the lender itself is collateral at a
        1.00 haircut (wrong-way risk)."""
        out = []
        for h in hs:
            if h.key == "note":
                spec = self.s.specs[h.symbol]
                if (spec.params or {}).get("issuer") == bank.id:
                    h = dataclasses.replace(h, key="note_own")
            out.append(h)
        return out

    # ── The tick pass (from _apply_carry_and_maintenance) ───────────

    async def maintenance_pass(self, accrue: bool, fin: Any = None) -> None:
        """Every tick of a bank week, before the per-seat maintenance loop."""
        if not self.active:
            return
        t0 = time.perf_counter()
        tick = int(self.s.tick)
        await self._fire_events(tick)
        await self._expire_crisis(tick)
        if any(not b.state.get("deposits_placed") or
               (self.cfg.get("desk_funding_frac") and not b.state.get("desk_funded"))
               for b in self.banks()):
            self._place_scaled_deposits()
        self._sync_relationships()
        post = tick % B.INTEREST_POST_TICKS == 0
        for bank in self.banks():
            if bank.status == "resolution":
                continue
            hc = self.haircuts_for(bank)
            for cid in list(bank.state.get("clients") or []):
                client = self.fe.firms.get(cid)
                if client is None or not client.live:
                    continue
                calc = self.client_calc[cid] = self.client_numbers(bank, client, hc)
                # M18's order path reads the bank's line (credit_limit).
                client.state["pb_limit"] = round(float(calc["limit"]), 2)
            if post:
                self._sync_lending(bank)
            if accrue:
                self._accrue(bank, fin, post)
            for cid in list(bank.state.get("clients") or []):
                client = self.fe.firms.get(cid)
                if client is not None and client.live:
                    self._margin(bank, client)
            self._withdrawals(bank)
        for bank in self.banks():
            if bank.status == "resolution":
                self._resolve_step(bank)
            self._refresh_bank(bank)
        await self.fe.flush()
        dt = time.perf_counter() - t0
        self.perf["pass_s"] += dt
        self.perf["passes"] += 1
        self.perf["max_ms"] = max(self.perf["max_ms"], dt * 1000.0)

    # ── Relationships ────────────────────────────────────────────────

    def _sync_relationships(self) -> None:
        banks = {f.id: f for f in self.banks()}
        for f in list(self.fe.firms.values()):
            if f.type == B.TYPE_NAME:
                continue
            pb = f.params.get("pb")
            if not f.live:
                for bank in banks.values():
                    self._remove_client(bank, f.id)
                continue
            if "pb_seen" not in f.state:
                f.state["pb_seen"] = pb
                if pb in banks:
                    self._add_client(banks[pb], f, accepted=True)
            elif pb != f.state.get("pb_seen"):
                old = f.state.get("pb_seen")
                f.state["pb_seen"] = pb
                if old in banks:
                    self._remove_client(banks[old], f.id)
                if pb in banks:
                    self._add_client(banks[pb], f, accepted=False)
        seats = set()
        for bank in banks.values():
            for cid in bank.state.get("clients") or []:
                c = self.fe.firms.get(cid)
                if c is not None and c.live:
                    seats.update(c.seats)
        self._pb_seats = frozenset(seats)

    def _add_client(self, bank: Firm, client: Firm, accepted: bool) -> None:
        if accepted:
            cl = list(bank.state.get("clients") or [])
            if client.id not in cl:
                bank.state["clients"] = cl + [client.id]
                self.fe._emit(bank, "PB_CLIENT", f"{client.id} is a prime-brokerage "
                              f"client of {bank.id}", {"client": client.id})
        else:
            offers = list(bank.state.get("offers") or [])
            if client.id not in offers:
                bank.state["offers"] = offers + [client.id]
                self.fe._emit(bank, "PB_OFFER", f"the teacher offers {client.id} "
                              f"to {bank.id} as a PB client (accept_client)",
                              {"client": client.id})

    def _remove_client(self, bank: Firm, cid: str) -> None:
        for key in ("clients", "offers", "pending_drops"):
            lst = list(bank.state.get(key) or [])
            if cid in lst:
                lst.remove(cid)
                bank.state[key] = lst
        (bank.state.get("margin_calls") or {}).pop(cid, None)
        self.client_calc.pop(cid, None)
        client = self.fe.firms.get(cid)
        if client is not None:
            client.state.pop("pb_limit", None)       # back to the house line

    # ── Funding the loans; interest ─────────────────────────────────

    def _clearing(self, bank: Firm) -> str:
        return f"house:pb_{bank.id}"

    def _sync_lending(self, bank: Firm) -> None:
        """Treasury ↔ house:pb_<bank> so the clearing balance = Σ drawn."""
        target = sum(float((self.client_calc.get(cid) or {}).get("drawn", 0.0))
                     for cid in bank.state.get("clients") or [])
        acct = self._clearing(bank)
        lent = float(self.fe.house.get(acct[6:], {}).get("USD", 0.0))
        diff = target - lent
        if abs(diff) < 0.005:
            return
        if diff > 0:
            self.fe.apply(bank, FirmAction("transfer", diff, "USD",
                                           src=f"treasury:{bank.id}", dst=acct,
                                           note="PB loans funded"))
        else:
            self.fe.apply(bank, FirmAction("transfer", -diff, "USD", src=acct,
                                           dst=f"treasury:{bank.id}",
                                           note="PB loans repaid"))

    def lent(self, bank: Firm) -> float:
        return float(self.fe.house.get(f"pb_{bank.id}", {}).get("USD", 0.0))

    def _accrue(self, bank: Firm, fin: Any, post: bool) -> None:
        """Interest per tick (scored weeks only); posted every
        INTEREST_POST_TICKS as one entry per account pair."""
        st = bank.state
        acc = st.setdefault("accrued", {})
        r = self._r3m()
        d_rate = B.deposit_rate_of(bank, r)
        w_rate = float(st.get("wholesale_rate", 0.0) or 0.0)
        pb_rate = self.pb_rate(bank)
        # Idle treasury cash earns the curve's cash rate (zero(0.25) −
        # CASH_RATE_SPREAD, the rate seat cash earns in a rates week) — also
        # without rates_enabled, so deposits never become free money at the
        # legacy per-tick constant.
        cash_rate = fin.cash if fin is not None else self._per_tick(
            max(0.0, r - float(config.CASH_RATE_SPREAD)))
        acc["deposits"] = acc.get("deposits", 0.0) + float(st.get("deposits", 0.0)) \
            * self._per_tick(d_rate)
        acc["wholesale"] = acc.get("wholesale", 0.0) + float(st.get("wholesale", 0.0)) \
            * self._per_tick(w_rate)
        tre = bank.treasury_by_ccy.get("USD", 0.0)
        if tre > 0 and cash_rate > 0:
            acc["cash"] = acc.get("cash", 0.0) + tre * cash_rate
        for cid in st.get("clients") or []:
            client = self.fe.firms.get(cid)
            if client is None or not client.live:
                continue
            for b in client.seats:
                p = self.s.portfolios.get(b)
                if p is None or p.liquidated:
                    continue
                c = self.cash_base(p)
                if c < 0:
                    key = f"pb:{b}"
                    acc[key] = acc.get(key, 0.0) + (-c) * self._per_tick(pb_rate)
        if not post:
            return
        for key, amount in list(acc.items()):
            if amount <= 1e-9:
                continue
            if key == "deposits":
                act = FirmAction("interest", amount, "USD", src=f"treasury:{bank.id}",
                                 dst="house:depositors", note="deposit interest")
            elif key == "wholesale":
                act = FirmAction("interest", amount, "USD", src=f"treasury:{bank.id}",
                                 dst="house:mm", note="wholesale interest")
            elif key == "cash":
                act = FirmAction("interest", amount, "USD", src="house:cash_rate",
                                 dst=f"treasury:{bank.id}", note="treasury cash interest")
            else:
                seat = key[3:]
                if seat not in self.s.portfolios or seat not in self._pb_seats \
                        or self.s.portfolios[seat].liquidated:
                    continue            # defaulted / left since it accrued: forgiven
                p = self.s.portfolios[seat]
                act = FirmAction("interest", amount, "USD", src=f"seat:{seat}",
                                 dst=f"treasury:{bank.id}", note="PB loan interest")
                p.total_carry_paid += amount
                client = self.fe.firm_of(seat)
                if self._is_pb_financed(client):       # M18's HF panel figure
                    client.state["pb_interest_paid"] = float(
                        client.state.get("pb_interest_paid", 0.0)) + amount
            try:
                self.fe.apply(bank, act)
            except ValueError as exc:
                logger.warning("bank %s interest %s refused: %s", bank.id, key, exc)
        st["accrued"] = {}

    # ── Margin calls and the waterfall (§19.4) ──────────────────────

    def _margin(self, bank: Firm, client: Firm) -> None:
        calc = self.client_calc.get(client.id)
        if calc is None:
            return
        calls = bank.state.setdefault("margin_calls", {})
        mc = calls.get(client.id)
        tick = int(self.s.tick)
        e = float(calc["excess"])
        if mc is None:
            if e >= -0.01:
                return
            mc = {"amount": round(-e, 2), "tick": tick, "phase": "call",
                  "cure_by": tick + B.MARGIN_CALL_TICKS,
                  "stressed": bool(bank.state.get("stressed")),
                  "haircut_mult": round(self.haircut_mult(bank), 6)}
            calls[client.id] = mc
            client.state["pb_margin_calls"] = int(client.state.get("pb_margin_calls", 0)) + 1
            data = {"client": client.id, "lender": bank.id, "amount": mc["amount"],
                    "cure_by": mc["cure_by"], "excess": round(e, 2),
                    "stressed_lender": mc["stressed"],
                    "haircut_mult": mc["haircut_mult"]}
            msg = (f"MARGIN CALL {client.id}: margin excess ${e:,.0f} at {bank.id}'s "
                   f"haircuts — post ${-e:,.0f} or reduce by tick {mc['cure_by']}")
            self.fe._emit(client, "MARGIN_CALL", msg, data)
            self.fe._emit(bank, "MARGIN_CALL", msg, data)
            if mc["stressed"]:
                # Evidence for the contagion lesson: would this client have
                # been called at its lender's UNSTRESSED haircuts?
                base = B.effective_haircuts(B.haircuts_of(bank), 1.0, self._crisis_mult())
                unstressed = self.client_numbers(bank, client, base)["excess"]
                mc["excess_unstressed"] = round(unstressed, 2)
                self.contagion.append({"tick": tick, "client": client.id,
                                       "lender": bank.id, "amount": mc["amount"],
                                       "excess_unstressed": round(unstressed, 2)})
        elif mc["phase"] == "call" and e >= 0:
            calls.pop(client.id, None)
            self.fe._emit(client, "MARGIN_CURED", f"{client.id} cured its margin call",
                          {"client": client.id, "lender": bank.id, "excess": round(e, 2)})
            return
        if mc["phase"] == "call" and tick >= int(mc["cure_by"]):
            mc["phase"] = "waterfall"
            client.state["pb_waterfalls"] = int(client.state.get("pb_waterfalls", 0)) + 1
            for b in client.seats:
                for book in self.s.books.values():
                    book.cancel_team_orders(b)
            self.fe._emit(client, "LIQUIDATION",
                          f"{client.id} did not cure its margin call — the {bank.id} "
                          "waterfall closes positions by liquidation rank",
                          {"client": client.id, "lender": bank.id, "phase": "start",
                           "excess": round(e, 2)})
        if mc["phase"] == "waterfall":
            self._waterfall_step(bank, client)

    def _client_positions(self, client: Firm) -> list[tuple[Any, str, int, B.Holding]]:
        out = []
        for b in client.seats:
            p = self.s.portfolios.get(b)
            if p is None:
                continue
            for sym, q in list(p.positions.items()):
                if q:
                    out.append((p, sym, q, self.holding(sym, q, p.avg_cost.get(sym))))
        return out

    def _halted(self, sym: str) -> bool:
        cb = getattr(self.s, "circuit_breaker", None)
        return bool(cb is not None and (sym in cb.halted or cb.market_halted))

    def _waterfall_step(self, bank: Firm, client: Firm) -> None:
        """One tick of the waterfall: sweep the client's treasury, then close
        ceil(LIQ_SLICE_FRAC × |qty|) of every position in the lowest rank
        still held, stopping the moment E_c ≥ 0; rank 8 is seized."""
        hc = self.haircuts_for(bank)
        seats = [b for b in client.seats if b in self.s.portfolios]
        tre = client.treasury_by_ccy.get("USD", 0.0)
        if tre > 0 and seats:
            self.fe.apply(client, FirmAction("transfer", tre, "USD",
                                             src=f"treasury:{client.id}",
                                             dst=f"seat:{seats[0]}",
                                             note="PB waterfall: treasury swept"))
        if self._recheck(bank, client, hc):
            return
        held = self._client_positions(client)
        if not held:
            self._default(bank, client, reason="waterfall")
            return
        rank = min(h.rank for _p, _s, _q, h in held)
        if rank >= B.SEIZE_RANK:
            for p, sym, q, h in held:
                if h.rank >= B.SEIZE_RANK:
                    self._seize(bank, client, p, sym, q, hc)
            if not self._recheck(bank, client, hc) and not self._client_positions(client):
                self._default(bank, client, reason="waterfall")
            return
        moved = False
        for p, sym, q, h in held:
            if h.rank != rank or self._halted(sym):
                continue
            # M18's forced deleveraging (FirmEngine._force_close): one
            # ceil(LIQ_SLICE_FRAC × |qty|) slice of this position, journalled
            # on the client as a `deleverage` action with reason pb_margin.
            before = p.positions.get(sym, 0)
            self.fe.apply(client, FirmAction(
                "deleverage", data={"frac": B.LIQ_SLICE_FRAC, "reason": "pb_margin",
                                    "seats": [p.team_id], "symbols": [sym],
                                    "lender": bank.id, "rank": rank},
                note=f"PB waterfall rank {rank} ({bank.id})"))
            if p.positions.get(sym, 0) != before:
                moved = True
            if self._recheck(bank, client, hc):
                return
        if not moved and all(self._halted(s) for _p, s, _q, h in held if h.rank == rank):
            return                         # every book of this rank halted: next tick

    def _recheck(self, bank: Firm, client: Firm, hc: dict[str, float]) -> bool:
        """Recompute E_c; True (and the call is closed) once E_c ≥ 0."""
        calc = self.client_numbers(bank, client, hc)
        self.client_calc[client.id] = calc
        if calc["excess"] >= 0:
            (bank.state.get("margin_calls") or {}).pop(client.id, None)
            self.fe._emit(client, "LIQUIDATION",
                          f"{client.id}: the waterfall stopped — margin excess "
                          f"${calc['excess']:,.0f} ≥ 0",
                          {"client": client.id, "lender": bank.id, "phase": "end",
                           "excess": round(calc["excess"], 2)})
            self._push(client)
            return True
        return False

    def _seize(self, bank: Firm, client: Firm, p: Any, sym: str, qty: int,
               hc: dict[str, float]) -> None:
        """Rank 8: the holding moves to the bank's prop seat at haircut value
        (zero for a 1.00 haircut) — seized, not sold."""
        dst_id = self._prop_seat(bank)
        dst = self.s.portfolios.get(dst_id) if dst_id else None
        if dst is None:
            return
        h = self.holding(sym, qty, p.avg_cost.get(sym))
        value = max(0.0, (1.0 - hc.get(h.hc_class, 1.0)) * h.value)
        avg = p.avg_cost.get(sym, 0.0)
        p.positions[sym] = 0
        dst_q = dst.positions.get(sym, 0)
        mark = self.s.ref_prices.get(sym, avg)
        dst.avg_cost[sym] = ((dst.avg_cost.get(sym, mark) * dst_q + mark * qty)
                             / (dst_q + qty)) if dst_q + qty else mark
        dst.positions[sym] = dst_q + qty
        if value > 0:
            self.fe.apply(bank, FirmAction("transfer", value, "USD",
                                           src=f"seat:{dst_id}", dst=f"seat:{p.team_id}",
                                           note=f"seized {qty} {sym} at haircut value"))
        self.s._record_aux(type="forced_close", team_id=p.team_id, symbol=sym,
                           qty=qty, price=0.0, reason="pb_seizure",
                           tick=int(self.s.tick), to=dst_id)
        self.fe._emit(client, "LIQUIDATION", f"{client.id}: {qty} {sym} seized by "
                      f"{bank.id} at ${value:,.0f}",
                      {"client": client.id, "lender": bank.id, "phase": "seize",
                       "symbol": sym, "qty": qty, "value": round(value, 2)})

    def _write_off(self, bank: Firm, client: Firm, amount: float, note: str) -> float:
        """Reset the client seats' negative cash by up to `amount` from the
        clearing account (the loss moves to the bank). Returns the total."""
        self._sync_lending(bank)
        acct = self._clearing(bank)
        left = float(amount)
        total = 0.0
        negs = []
        for b in client.seats:
            p = self.s.portfolios.get(b)
            if p is not None and p.cash_by_ccy.get("USD", 0.0) < 0:
                negs.append((b, -p.cash_by_ccy["USD"]))
        owed = sum(v for _b, v in negs)
        for b, v in negs:
            share = min(v, left * v / owed) if owed > 0 else 0.0
            if share <= 1e-9:
                continue
            self.fe.apply(bank, FirmAction("write_off", share, "USD", src=acct,
                                           dst=f"seat:{b}", note=note))
            total += share
        bank.state["pb_losses"] = round(float(bank.state.get("pb_losses", 0.0)) + total, 2)
        return total

    def _default(self, bank: Firm, client: Firm, reason: str,
                 recovery: float | None = None, loss_first: float = 0.0) -> None:
        """Positions exhausted with drawn > recovered → client default."""
        self._net_client_cash(client)
        self._recheck_silent(bank, client)
        drawn = float(self.client_calc.get(client.id, {}).get("drawn", 0.0))
        loss = loss_first + (self._write_off(bank, client, drawn, f"{client.id} default")
                             if drawn > 0 else 0.0)
        client.status = "defaulted"
        for b in client.seats:
            p = self.s.portfolios.get(b)
            if p is not None:
                p.liquidated = True
                for book in self.s.books.values():
                    book.cancel_team_orders(b)
        self._remove_client(bank, client.id)
        self.fe._rebuild_seat_map()
        self._sync_lending(bank)
        self._sync_relationships()
        data = {"client": client.id, "loss": round(loss, 2), "lender": bank.id,
                "reason": reason}
        if recovery is not None:
            data["recovery"] = recovery
        self.fe._emit(client, "DEFAULT", f"{client.id} DEFAULTED on its prime broker "
                      f"{bank.id}: loss ${loss:,.0f}", data)
        bank.state.setdefault("defaults", []).append({"tick": int(self.s.tick), **data})
        self._refresh_bank(bank)
        for b in client.seats:
            self._push_seat(b)

    def _net_client_cash(self, client: Firm, treasury: bool = True) -> None:
        """Before a write-off: the client's positive seat cash (and treasury,
        unless `treasury` is False) pays its own negative seats first — only
        the net is the bank's loss."""
        seats = [(b, self.s.portfolios[b]) for b in client.seats
                 if b in self.s.portfolios]
        tre = client.treasury_by_ccy.get("USD", 0.0) if treasury else 0.0
        for b, p in seats:
            need = -p.cash_by_ccy.get("USD", 0.0)
            if need <= 1e-9:
                continue
            if tre > 1e-9:
                take = min(tre, need)
                self.fe.apply(client, FirmAction("transfer", take, "USD",
                                                 src=f"treasury:{client.id}",
                                                 dst=f"seat:{b}", note="netting"))
                tre -= take
                need -= take
            for ob, op in seats:
                if need <= 1e-9:
                    break
                have = op.cash_by_ccy.get("USD", 0.0)
                if ob == b or have <= 1e-9:
                    continue
                take = min(have, need)
                self.fe.apply(client, FirmAction("transfer", take, "USD",
                                                 src=f"seat:{ob}", dst=f"seat:{b}",
                                                 note="netting"))
                need -= take

    def _recheck_silent(self, bank: Firm, client: Firm) -> None:
        self.client_calc[client.id] = self.client_numbers(bank, client)

    def _push(self, firm: Firm) -> None:
        for b in firm.seats:
            self._push_seat(b)
        self.fe._queue_state(firm)

    def _push_seat(self, bot: str) -> None:
        ws = self.s.clients.get(bot)
        p = self.s.portfolios.get(bot)
        if ws is not None and p is not None:
            self.s._spawn(self.s._send(ws, p.to_message(self.s.ref_prices, self.s.specs)))

    # ── Withdrawals, liquidity failure, the money market ───────────

    def _pay(self, bank: Firm, w: dict[str, Any]) -> float:
        avail = bank.treasury_by_ccy.get("USD", 0.0)
        pay = min(float(w["amount"]), max(0.0, avail))
        if pay <= 1e-9:
            return 0.0
        if w.get("kind") == "mm_call":
            self.fe.apply(bank, FirmAction("transfer", pay, "USD",
                                           src=f"treasury:{bank.id}", dst="house:mm",
                                           note="wholesale called"))
            bank.state["wholesale"] = max(0.0, float(bank.state.get("wholesale", 0.0)) - pay)
        else:
            self.fe.apply(bank, FirmAction("transfer", pay, "USD",
                                           src=f"treasury:{bank.id}",
                                           dst="house:depositors", note="withdrawal paid"))
            bank.state["deposits"] = max(0.0, float(bank.state.get("deposits", 0.0)) - pay)
        w["amount"] = round(float(w["amount"]) - pay, 6)
        return pay

    def _withdrawals(self, bank: Firm) -> None:
        tick = int(self.s.tick)
        queue = list(bank.state.get("withdrawals") or [])
        due = [w for w in queue if int(w.get("due_tick", 0)) <= tick]
        tre = bank.treasury_by_ccy.get("USD", 0.0)
        need = sum(float(w["amount"]) for w in due) + max(0.0, -tre)
        if need <= 1e-6:
            return
        self._sync_lending(bank)
        short = need - max(0.0, bank.treasury_by_ccy.get("USD", 0.0))
        if short > 1e-6:
            self._raise_cash(bank, short)
        for w in due:
            self._pay(bank, w)
        bank.state["withdrawals"] = [w for w in queue if float(w["amount"]) > 1e-6]
        left = sum(float(w["amount"]) for w in bank.state["withdrawals"]
                   if int(w.get("due_tick", 0)) <= tick)
        if left > 1e-6:
            if not self._bank_positions(bank) and not self._seat_cash(bank):
                self._enter_resolution(bank, f"unpaid withdrawal ${left:,.0f}")
            elif not bank.state.get("liquidity_failure"):
                bank.state["liquidity_failure"] = tick
                self.fe._emit(bank, "LIQUIDITY_FAILURE",
                              f"{bank.id} cannot pay ${left:,.0f} of due withdrawals "
                              "from its treasury — the venue sells its seats' "
                              "positions until it can", {"shortfall": round(left, 2)})
        elif bank.state.get("liquidity_failure"):
            bank.state["liquidity_failure"] = 0

    def _raise_cash(self, bank: Firm, short: float) -> None:
        """The liquidity-failure path: wholesale up to the money market's
        limit, then the seats' free cash, then slices of the seats' positions."""
        st = bank.state
        if not st.get("mm_closed") and not B.mm_refuses(bank):
            w = float(st.get("wholesale", 0.0))
            room = B.MM_LIMIT_MULT * max(0.0, bank.balance_sheet.equity) - w
            amount = min(short, room)
            if amount > 1e-6:
                self.fe.apply(bank, FirmAction("transfer", amount, "USD", src="house:mm",
                                               dst=f"treasury:{bank.id}",
                                               note="forced wholesale draw"))
                st["wholesale"] = w + amount
                st["forced_draws"] = int(st.get("forced_draws", 0)) + 1
                # One event per DEPOSIT_NOTICE_TICKS window (the draws of a
                # thin treasury repeat every tick), carrying the window total.
                pend = float(st.get("forced_draw_unreported", 0.0)) + amount
                tick = int(self.s.tick)
                if tick - int(st.get("forced_draw_event_tick", -10**9)) >= B.DEPOSIT_NOTICE_TICKS:
                    self.fe._emit(bank, "WHOLESALE_DRAW",
                                  f"{bank.id} drew ${pend:,.0f} from the money market "
                                  "to meet its payments", {"amount": round(pend, 2),
                                                           "forced": True})
                    st["forced_draw_event_tick"] = tick
                    pend = 0.0
                st["forced_draw_unreported"] = pend
                short -= amount
        if short <= 1e-6:
            return
        short -= self._sweep_seats(bank, short)
        if short <= 1e-6:
            return
        self._sell_round(bank)

    def _seat_cash(self, bank: Firm) -> float:
        total = 0.0
        for b in bank.seats:
            p = self.s.portfolios.get(b)
            if p is not None:
                total += max(0.0, p.free_cash(self.s.specs, self.s.ref_prices))
        return total

    def _sweep_seats(self, bank: Firm, amount: float) -> float:
        got = 0.0
        for b in bank.seats:
            if got >= amount - 1e-9:
                break
            p = self.s.portfolios.get(b)
            if p is None:
                continue
            free = max(0.0, min(p.cash_by_ccy.get("USD", 0.0),
                                p.free_cash(self.s.specs, self.s.ref_prices)))
            take = min(free, amount - got)
            if take <= 1e-6:
                continue
            self.fe._flow_adjust(b, -take)
            self.fe.apply(bank, FirmAction("transfer", take, "USD", src=f"seat:{b}",
                                           dst=f"treasury:{bank.id}",
                                           note="liquidity: seat cash swept"))
            got += take
        return got

    def _bank_positions(self, bank: Firm) -> list[tuple[Any, str, int, B.Holding]]:
        out = []
        for b in bank.seats:
            p = self.s.portfolios.get(b)
            if p is None:
                continue
            for sym, q in list(p.positions.items()):
                if q:
                    out.append((p, sym, q, self.holding(sym, q, p.avg_cost.get(sym))))
        return out

    def _sell_round(self, bank: Firm) -> bool:
        held = [x for x in self._bank_positions(bank) if x[3].rank < B.SEIZE_RANK]
        if not held:
            return False
        rank = min(h.rank for _p, _s, _q, h in held)
        for p, sym, q, h in held:
            if h.rank == rank and not self._halted(sym):
                self.s._liquidate_slice(p, sym, max(1, math.ceil(B.LIQ_SLICE_FRAC * abs(q))),
                                        reason="bank_liquidity")
        return True

    # ── Capital, state transitions, the stressed-bank feedback ─────

    def _liquid(self, bank: Firm, hc: dict[str, float]) -> float:
        liquid = sum(float(a) * (1.0 if c == "USD" else fx_ledger.rate_to_base(c))
                     for c, a in bank.treasury_by_ccy.items())
        liquid += self._seat_cash(bank)
        for _p, _s, _q, h in self._bank_positions(bank):
            if h.key == "bond_govt" and h.value > 0:
                liquid += h.value * (1.0 - hc.get("bond_govt", 0.04))
        return liquid

    def bank_numbers(self, bank: Firm) -> dict[str, Any]:
        hc = B.haircuts_of(bank)
        holdings: list[B.Holding] = []
        fx_open = 0.0
        for b in bank.seats:
            p = self.s.portfolios.get(b)
            if p is None:
                continue
            holdings += self.holdings_of(p)
            fx_open += sum(abs(float(v) * fx_ledger.rate_to_base(c))
                           for c, v in p.cash_by_ccy.items() if c != config.BASE_CURRENCY)
        loans = []
        clients: dict[str, Any] = {}
        calls = bank.state.get("margin_calls") or {}
        for cid in bank.state.get("clients") or []:
            calc = self.client_calc.get(cid)
            if calc is None:
                client = self.fe.firms.get(cid)
                if client is None or not client.live:
                    continue
                calc = self.client_calc[cid] = self.client_numbers(bank, client)
            loans.append((calc["drawn"], calc["collateral"]))
            mc = calls.get(cid)
            clients[cid] = {"drawn": round(calc["drawn"], 2),
                            "excess": round(calc["excess"], 2),
                            "limit": round(calc["limit"], 2),
                            "nav": round(calc["nav"], 2),
                            "collateral": round(calc["collateral"], 2),
                            "haircut_mult": round(self.haircut_mult(bank), 6),
                            "margin_call": dict(mc) if mc else None}
        credit = None
        if any(h.key == "cds" for h in holdings):        # M21 §21.9
            import exchange.credit_capital as credit_capital
            pos: dict[str, int] = {}
            for b in bank.seats:
                p = self.s.portfolios.get(b)
                for sym, q in (p.positions.items() if p is not None else ()):
                    if q:
                        pos[sym] = pos.get(sym, 0) + q
            credit = credit_capital.rwa_lines(pos, self.s.specs)
        lines = B.compute_rwa(holdings, fx_open, loans, credit)
        sn_ext = self._structured                        # M26 §26.5
        if sn_ext is not None:
            add = sn_ext.rwa_lines(bank)
            if add:
                lines.update(add)
                lines["total"] = sum(v for k, v in lines.items() if k != "total")
        return {"rwa": lines["total"], "rwa_lines": lines, "clients": clients,
                "pb_loans": self.lent(bank), "liquid": self._liquid(bank, hc)}

    def _refresh_bank(self, bank: Firm) -> None:
        st = bank.state
        calc = self.bank_numbers(bank)
        st["bank_calc"] = dict(calc)
        sheet = self.fe.revalue(bank)
        # M24 §24.5: overnight repo the bank borrowed is due within two
        # periods (rollover risk) — it joins wholesale in the denominator.
        repo = getattr(self.s, "repo", None)
        rb = repo.firm_repo(bank.seats) if repo is not None and repo.active else None
        # M26 §26.5: notes maturing within 2 periods count like wholesale.
        sn_ext = self._structured
        due = sn_ext.liquidity_due(bank) if sn_ext is not None else 0.0
        r = B.ratios(sheet.equity, calc["rwa"], sheet.total_assets, calc["liquid"],
                     float(st.get("deposits", 0.0)),
                     float(st.get("wholesale", 0.0)) + (rb["on_borrowed"] if rb else 0.0)
                     + due)
        st["bank_calc"].update({k: _fin(v) for k, v in r.items()})
        if rb is not None:
            st["bank_calc"]["repo"] = round(rb["borrowed"], 2)
        st["bank_calc"]["equity"] = round(sheet.equity, 2)
        st["bank_calc"]["total_assets"] = round(sheet.total_assets, 2)
        buf = float(bank.params.get("buffer_ratio", 0.105))
        mn = float(bank.params.get("min_capital_ratio", 0.08))
        st["wholesale_rate"] = round(B.wholesale_rate(
            self._r3m(), float(bank.params.get("wholesale_base_bp", 25.0)),
            r["capital_ratio"], buf,
            float(self.crisis.get("widen_bp", 0.0)) if self.crisis else 0.0), 8)
        if bank.status == "resolution":
            return
        new = B.bank_state(r, bank.params)
        prev = st.get("bank_state", "active")
        if sheet.equity < 0:
            self._enter_resolution(bank, f"equity ${sheet.equity:,.0f} < 0")
            return
        if new != prev:
            st["bank_state"] = new
            data = {"ratio": _fin(r["capital_ratio"]),
                    "leverage_ratio": _fin(r["leverage_ratio"]),
                    "liquidity_ratio": _fin(r["liquidity_ratio"]),
                    "min": mn, "buffer": buf, "rwa": round(calc["rwa"], 2),
                    "equity": round(sheet.equity, 2), "from": prev, "to": new}
            if new == "warning":
                self.fe._emit(bank, "CAPITAL_WARNING",
                              f"{bank.id} capital ratio {r['capital_ratio']:.2%} is below "
                              f"its {buf:.1%} buffer — no distributions, stress haircuts "
                              "for every client", data)
            elif new == "breach":
                self.fe._emit(bank, "CAPITAL_BREACH",
                              f"{bank.id} is in BREACH (ratio "
                              f"{r['capital_ratio']:.2%}, leverage "
                              f"{r['leverage_ratio']:.2%}, liquidity "
                              f"{_fin(r['liquidity_ratio']):.2f}) — RWA-increasing "
                              "orders and new PB drawings refused", data)
            else:
                self.fe._emit(bank, "CAPITAL_RESTORED",
                              f"{bank.id} is back above its buffer", data)
            self.fe._queue_state(bank)
        bank.status = "breach" if new == "breach" else "active"
        stressed = r["capital_ratio"] < buf
        if stressed != bool(st.get("stressed")):
            st["stressed"] = stressed
            if stressed:
                st.setdefault("stress_ticks", []).append(int(self.s.tick))
        st["min_ratio_seen"] = min(float(st.get("min_ratio_seen", RATIO_SENTINEL)),
                                   _fin(r["capital_ratio"]))

    # ── Period close (depositors, money-market call, resolution clock) ──

    def on_day(self, day: int) -> None:
        """FirmEngine.on_day, BEFORE the period closes: the depositors move
        once for every bank whose period closes today; MM calls; drops."""
        if not self.active:
            return
        closing = [b for b in self.banks() if self._closes(b, day)]
        if not closing:
            return
        tick = int(self.s.tick)
        live = [b for b in self.banks() if b.status != "resolution"]
        for bank in closing:
            st = bank.state
            calc = st.get("bank_calc") or {}
            ratio = float(calc.get("capital_ratio") or RATIO_SENTINEL)
            st.setdefault("period_ratios", []).append(round(ratio, 6))
            del st["period_ratios"][:-200]
            st.setdefault("period_states", []).append(st.get("bank_state", "active"))
            del st["period_states"][:-200]
            self.fe._emit(bank, "CAPITAL_CHECK",
                          f"{bank.id} period close: capital ratio {ratio:.2%} "
                          f"({st.get('bank_state', 'active')})",
                          {"ratio": round(ratio, 6),
                           "state": st.get("bank_state", "active"),
                           "leverage_ratio": calc.get("leverage_ratio"),
                           "liquidity_ratio": calc.get("liquidity_ratio"),
                           "buffer": float(bank.params.get("buffer_ratio", 0.105)),
                           "min": float(bank.params.get("min_capital_ratio", 0.08))})
            st["mm_closed"] = False
            if bank.status == "resolution":
                continue
            if ratio < B.RESOLUTION_RATIO:
                st["breach_periods"] = int(st.get("breach_periods", 0)) + 1
            else:
                st["breach_periods"] = 0
            if st["breach_periods"] >= B.BREACH_RESOLUTION_PERIODS:
                self._enter_resolution(bank, f"capital ratio below "
                                       f"{B.RESOLUTION_RATIO:.0%} for "
                                       f"{st['breach_periods']} period closes")
                continue
            if B.mm_refuses(bank):         # below the minimum capital ratio (§19.3)
                w = float(st.get("wholesale", 0.0))
                st["mm_closed"] = True
                if w > 0:
                    amount = B.MM_CALL_FRAC * w
                    st.setdefault("withdrawals", []).append(
                        {"amount": round(amount, 6), "due_tick": tick + B.DEPOSIT_NOTICE_TICKS,
                         "by": "house_mm", "kind": "mm_call"})
                    self.fe._emit(bank, "WHOLESALE_CALL",
                                  f"the money market calls ${amount:,.0f} of {bank.id}'s "
                                  "wholesale funding", {"amount": round(amount, 2)})
            for cid in list(st.get("pending_drops") or []):
                client = self.fe.firms.get(cid)
                self._remove_client(bank, cid)
                if client is not None:
                    client.params["pb"] = "house"
                    client.state["pb_seen"] = "house"
                    self.fe._emit(client, "PB_DROPPED", f"{bank.id} dropped {cid}: "
                                  "it moves to the house prime-broker line",
                                  {"client": cid, "lender": bank.id})
            st["pending_drops"] = []
        # The depositors (§19.2), once, across every live bank.
        if live and any(b in live for b in closing):
            self.depositor_flows(live, tick)

    def _closes(self, firm: Firm, day: int) -> bool:
        start = int(firm.state.get("incorporated_day", 0))
        return day > start and (day - start) % max(1, self.fe.period_days) == 0

    def depositor_flows(self, banks: list[Firm], tick: int) -> dict[str, float]:
        r = self._r3m()
        deposits = {b.id: float(b.state.get("deposits", 0.0)) for b in banks}
        pending = {b.id: sum(float(w["amount"]) for w in b.state.get("withdrawals") or []
                             if w.get("kind") != "mm_call") for b in banks}
        rates = {b.id: B.deposit_rate_of(b, r) for b in banks}
        q = {b.id: dep.quality(float((b.state.get("bank_calc") or {}).get(
                 "capital_ratio") or RATIO_SENTINEL),
                 float(b.params.get("buffer_ratio", 0.105)),
                 float(b.params.get("min_capital_ratio", 0.08)),
                 state=b.state.get("bank_state")) for b in banks}
        effective = {k: max(0.0, deposits[k] - pending[k]) for k in deposits}
        flows = dep.flows(effective, rates, q, B.DEPOSITOR_BETA, B.DEPOSITOR_KAPPA)
        damp = getattr(self, "flow_damping", None)     # M27 §27.7 insured_frac
        for b in banks:
            delta = flows.get(b.id, 0.0)
            if damp is not None:
                delta = damp(b, delta)
            if abs(delta) < 1.0:
                continue
            ctx = self.fe.context(b)
            action = "deposit" if delta > 0 else "withdraw"
            try:
                acts = self.s.registry.firm_type(B.TYPE_NAME).on_instruction(
                    b, HOUSE_DEPOSITOR, action, {"amount": abs(delta)}, ctx)
            except FirmError as exc:
                logger.info("depositor %s at %s refused: %s", action, b.id, exc)
                continue
            for a in acts or []:
                self.fe.apply(b, a)
            self.fe._emit(b, "DEPOSIT_FLOW",
                          f"depositors {'placed' if delta > 0 else 'withdraw'} "
                          f"${abs(delta):,.0f} {'at' if delta > 0 else 'from'} {b.id}",
                          {"delta": round(delta, 2), "rate": round(rates[b.id], 6),
                           "q": q[b.id], "deposits": round(deposits[b.id], 2),
                           "due_tick": (tick + B.DEPOSIT_NOTICE_TICKS
                                        if delta < 0 else tick)})
            hist = b.state.setdefault("deposit_history", [])
            hist.append([tick, round(float(b.state.get("deposits", 0.0)), 2)])
            del hist[:-200]
        return flows

    # ── Resolution ───────────────────────────────────────────────────

    def _enter_resolution(self, bank: Firm, why: str) -> None:
        if bank.status == "resolution":
            return
        bank.status = "resolution"
        bank.state["bank_state"] = "resolution"
        bank.state["resolution_tick"] = int(self.s.tick)
        for cid in list(bank.state.get("clients") or []) + list(bank.state.get("offers") or []):
            client = self.fe.firms.get(cid)
            self._remove_client(bank, cid)
            if client is not None:
                client.params["pb"] = "house"
                client.state["pb_seen"] = "house"
        self._sync_lending(bank)               # clients' loans leave with them
        for b in bank.seats:
            p = self.s.portfolios.get(b)
            if p is not None:
                p.liquidated = True
                for book in self.s.books.values():
                    book.cancel_team_orders(b)
        bank.state["withdrawals"] = []
        self.fe._emit(bank, "RESOLUTION", f"{bank.id} enters RESOLUTION ({why}): the "
                      "venue liquidates its seats, pays depositors first, then the "
                      "money market; its clients move to the house line",
                      {"reason": why, "deposits": round(float(bank.state.get("deposits", 0.0)), 2),
                       "wholesale": round(float(bank.state.get("wholesale", 0.0)), 2)})
        self._sync_relationships()

    def _resolve_step(self, bank: Firm) -> None:
        if bank.state.get("resolved"):
            return
        self._sync_lending(bank)
        self._sell_round(bank)
        self._sweep_seats(bank, math.inf)
        # A seat's deficit (shorts bought back at the penalty price) is the
        # bank's own debt: the treasury covers it before any creditor.
        for b in bank.seats:
            p = self.s.portfolios.get(b)
            need = -p.cash_by_ccy.get("USD", 0.0) if p is not None else 0.0
            have = bank.treasury_by_ccy.get("USD", 0.0)
            if need > 1e-6 and have > 1e-6:
                self.fe.apply(bank, FirmAction("transfer", min(need, have), "USD",
                                               src=f"treasury:{bank.id}", dst=f"seat:{b}",
                                               note="resolution: seat deficit covered"))
        for kind, acct in (("deposits", "house:depositors"), ("wholesale", "house:mm")):
            owed = float(bank.state.get(kind, 0.0))
            pay = min(owed, max(0.0, bank.treasury_by_ccy.get("USD", 0.0)))
            if pay > 1e-6:
                self.fe.apply(bank, FirmAction("transfer", pay, "USD",
                                               src=f"treasury:{bank.id}", dst=acct,
                                               note=f"resolution: {kind} repaid"))
                bank.state[kind] = owed - pay
        if self._bank_positions(bank) and any(
                h.rank < B.SEIZE_RANK for _p, _s, _q, h in self._bank_positions(bank)):
            return
        d = float(bank.state.get("deposits", 0.0))
        if d > 1e-6:
            self.fe.apply(bank, FirmAction("transfer", d, "USD",
                                           src="house:deposit_insurance",
                                           dst="house:depositors",
                                           note=f"deposit insurance pays {bank.id}'s "
                                                "depositors"))
            bank.state["insured_payout"] = round(d, 2)
            bank.state["deposits"] = 0.0
        w = float(bank.state.get("wholesale", 0.0))
        if w > 1e-6:
            bank.state["mm_loss"] = round(w, 2)
            bank.state["wholesale"] = 0.0
        bank.state["resolved"] = True
        self.fe._emit(bank, "RESOLVED", f"{bank.id} resolved: deposit insurance "
                      f"${d:,.0f}, money-market loss ${w:,.0f}",
                      {"insured": round(d, 2), "mm_loss": round(w, 2)}, scope="teacher")

    # ── Events (§19.7) ───────────────────────────────────────────────

    async def _fire_events(self, tick: int) -> None:
        for ev in self.events:
            if ev["_fired"] or int(ev.get("tick", 0)) > tick:
                continue
            ev["_fired"] = True
            for f in self.banks():
                f.state.setdefault("bank_events_fired", []).append(ev["_key"])
            try:
                await self.fire(ev)
            except Exception:
                logger.exception("bank event %s failed — skipped", ev.get("kind"))

    async def fire(self, ev: dict[str, Any]) -> None:
        kind = ev.get("kind")
        tick = int(self.s.tick)
        if kind == "bank_run":
            target = str(ev.get("firm") or "ALL")
            if target.startswith("@"):         # M26 §26.10: "@N" = the N-th bank
                banks = sorted(self.banks(), key=lambda f: f.id)
                try:
                    target = banks[int(target[1:]) - 1].id
                except (ValueError, IndexError):
                    target = "(none)"
            pct = max(0.0, min(1.0, float(ev.get("pct", 0.1))))
            for bank in self.banks():
                if target not in ("ALL", bank.id) or bank.status == "resolution":
                    continue
                amount = pct * float(bank.state.get("deposits", 0.0))
                if amount <= 0:
                    continue
                bank.state.setdefault("withdrawals", []).append(
                    {"amount": round(amount, 6), "due_tick": tick + B.DEPOSIT_NOTICE_TICKS,
                     "by": HOUSE_DEPOSITOR, "kind": "run"})
                self.fe._emit(bank, "BANK_RUN", f"BANK RUN on {bank.id}: depositors "
                              f"withdraw {pct:.0%} (${amount:,.0f}) by tick "
                              f"{tick + B.DEPOSIT_NOTICE_TICKS}",
                              {"pct": pct, "amount": round(amount, 2),
                               "due_tick": tick + B.DEPOSIT_NOTICE_TICKS})
        elif kind == "counterparty_default":
            self.counterparty_default(str(ev.get("firm") or ""),
                                      float(ev.get("recovery", 0.4)))
        elif kind == "liquidity_crisis":
            self.crisis = {"widen_bp": float(ev.get("widen_bp", 100.0)),
                           "haircut_mult": float(ev.get("haircut_mult", 1.25)),
                           "until": tick + int(ev.get("duration_ticks", 300)),
                           "start": tick}
            await self.s._broadcast(SessionEvent(
                event="LIQUIDITY_CRISIS",
                message=(f"Liquidity crisis: wholesale funding +{self.crisis['widen_bp']:g}bp "
                         f"and every bank's haircuts ×{self.crisis['haircut_mult']:g} until "
                         f"tick {self.crisis['until']}"),
                data={k: v for k, v in self.crisis.items()}))

    async def _expire_crisis(self, tick: int) -> None:
        if self.crisis and tick >= int(self.crisis["until"]):
            ended = self.crisis
            self.crisis = None
            await self.s._broadcast(SessionEvent(
                event="LIQUIDITY_CRISIS_END",
                message="The liquidity crisis is over: haircuts and wholesale rates restored",
                data={"start": ended["start"], "until": ended["until"]}))

    def _resolve_client(self, ident: str) -> Firm | None:
        f = self.fe.firms.get(ident)
        if f is not None:
            return f
        for f in self.fe.firms.values():
            if ident in f.owner_team_ids and f.type != B.TYPE_NAME:
                return f
        return None

    def counterparty_default(self, ident: str, recovery: float) -> dict[str, Any] | None:
        """A sudden default (§19.7): the PB loan is written down to
        recovery × drawn (no waterfall), the client is `defaulted`, its
        positions are closed and the proceeds repay what is left."""
        client = self._resolve_client(ident)
        bank = self.lender_of(client)
        if client is None or bank is None:
            logger.warning("counterparty_default: %r is not a bank PB client", ident)
            return None
        recovery = max(0.0, min(1.0, recovery))
        # The loan is the seats' net borrowing; the fund's treasury (an M18
        # fund's LP subscriptions) is part of the estate, recovered below.
        self._net_client_cash(client, treasury=False)
        self._recheck_silent(bank, client)
        drawn = float(self.client_calc[client.id]["drawn"])
        loss1 = self._write_off(bank, client, (1.0 - recovery) * drawn,
                                f"{client.id} counterparty default")
        for p, sym, q, _h in self._client_positions(client):
            self.s._liquidate_slice(p, sym, abs(q), reason="counterparty_default")
        self._recheck_silent(bank, client)
        self._default(bank, client, reason="counterparty_default",
                      recovery=recovery, loss_first=loss1)
        # The defaulted counterparty's estate (whatever its seats hold after
        # the bank recovered recovery × drawn) goes to its other creditors —
        # a house account — not back to the defaulter.
        for b in client.seats:
            p = self.s.portfolios.get(b)
            left = p.cash_by_ccy.get("USD", 0.0) if p is not None else 0.0
            if left > 1e-6:
                self.fe.apply(client, FirmAction("transfer", left, "USD", src=f"seat:{b}",
                                                 dst="house:defaulted_estates",
                                                 note=f"{client.id} estate to its "
                                                      "other creditors"))
        out = {"client": client.id, "lender": bank.id, "drawn": round(drawn, 2),
               "loss": round(float(bank.state["defaults"][-1]["loss"]), 2),
               "recovery": recovery}
        bank.state.setdefault("counterparty_defaults", []).append(out)
        return out

    # ── Order path (server._handle_place_order) ─────────────────────

    def buying_power(self, bot: str) -> float | None:
        """A PB client seat's buying power: its cash + the undrawn credit
        line (None = not a PB seat / no new drawings: cash rules apply)."""
        if not self.active or bot not in self._pb_seats:
            return None
        firm = self.fe.firm_of(bot)
        bank = self.lender_of(firm)
        if bank is None or bank.state.get("bank_state") in ("breach", "resolution"):
            return None
        if firm.id in (bank.state.get("margin_calls") or {}):
            return None
        if self._is_pb_financed(firm):
            return None      # M18's shared-line rule, on the bank's pb_limit
        p = self.s.portfolios.get(bot)
        calc = self.client_calc.get(firm.id)
        if p is None or calc is None:
            return None
        # What the seat may still spend: its own cash, then the undrawn line
        # (its negative cash is already part of `drawn`).
        return max(0.0, p.cash) + max(0.0, float(calc["limit"]) - float(calc["drawn"]))

    def check_order_pb(self, team_id: str, spec: Any, msg: Any, cur: int,
                       worst_pos: int) -> ErrorMsg | None:
        """PB_MARGIN for a PB client; CAPITAL_BREACH for a bank in breach."""
        if not self.active:
            return None
        firm = self.fe.firm_of(team_id)
        if firm is None:
            return None
        increasing = abs(worst_pos) > abs(cur) or (worst_pos * cur < 0)
        if firm.type == B.TYPE_NAME:
            if firm.state.get("bank_state") == "breach" and increasing:
                rw = B.EXPOSURES[B.classify(spec)][1]
                if rw > 0:
                    return ErrorMsg(code="CAPITAL_BREACH", message=(
                        f"{firm.id} is in capital breach — orders that increase its "
                        "risk-weighted assets are refused until it is back above "
                        f"{float(firm.params.get('min_capital_ratio', 0.08)):.0%}"))
            return None
        if team_id not in self._pb_seats:
            return None
        bank = self.lender_of(firm)
        if bank is None:
            return None
        p = self.s.portfolios.get(team_id)
        if p is None:
            return None
        if firm.id in (bank.state.get("margin_calls") or {}) and increasing:
            return ErrorMsg(code="PB_MARGIN", message=(
                f"{firm.id} is under a margin call from {bank.id} — reducing orders only"))
        side = 1 if msg.side == "buy" else -1
        book = self.s.books.get(msg.symbol)
        resting = book.open_quantity(team_id, msg.side, lambda t: t) if book else 0
        dq = side * (int(msg.quantity) + int(resting))
        new_pos = cur + dq
        if abs(new_pos) <= abs(cur) and new_pos * cur >= 0:
            return None                    # a reducing order always passes
        mark = self.s.ref_prices.get(msg.symbol, msg.price) or msg.price
        px = msg.price if msg.order_type not in ("market", "moc") and msg.price else mark
        rate = (fx_ledger.rate_to_base(spec.currency)
                if spec.currency != config.BASE_CURRENCY else 1.0)
        hc = self.haircuts_for(bank)
        old_h = self.holding(msg.symbol, cur, mark) if cur else None
        new_h = self.holding(msg.symbol, new_pos, mark)
        if spec.is_margin_settled:
            # A future moves no cash at the fill: only its initial margin
            # (× the future haircut) changes E_c.
            d_cash = 0.0
            h_cls = hc.get(new_h.hc_class, 0.10)
            delta = -(new_h.im - (old_h.im if old_h else 0.0)) * h_cls
        else:
            d_cash = -dq * px * spec.multiplier * rate
            delta = (B.holding_contribution(new_h, hc)
                     - (B.holding_contribution(old_h, hc) if old_h else 0.0) + d_cash)
        calc = self.client_numbers(bank, firm, hc)
        e_after = calc["excess"] + delta
        seat_cash = self.cash_base(p)
        drawn_after = calc["drawn"] - max(0.0, -seat_cash) + max(0.0, -(seat_cash + d_cash))
        if bank.state.get("bank_state") in ("breach", "resolution") \
                and drawn_after > calc["drawn"] + 1e-6:
            return ErrorMsg(code="PB_MARGIN", message=(
                f"{bank.id} is in capital breach — no new prime-brokerage drawings"))
        if e_after < 0 and delta < 0:
            return ErrorMsg(code="PB_MARGIN", message=(
                f"{firm.id} margin excess ${calc['excess']:,.0f} → ${e_after:,.0f} "
                f"< 0 at {bank.id}'s haircuts (worst case, resting orders counted)"))
        if drawn_after > calc["limit"] + 1e-6 and drawn_after > calc["drawn"] + 1e-6:
            return ErrorMsg(code="PB_MARGIN", message=(
                f"{firm.id} PB drawn ${drawn_after:,.0f} > credit limit "
                f"${calc['limit']:,.0f} at {bank.id}"))
        return None

    # ── Publication ──────────────────────────────────────────────────

    def extra_for(self, firm: Firm) -> dict[str, Any]:
        """FirmState.extra["pb"] for a PB client (§19.8)."""
        if not self.active or firm.type == B.TYPE_NAME:
            return {}
        bank = self.lender_of(firm)
        if bank is None:
            return {}
        calc = self.client_calc.get(firm.id) or self.client_numbers(bank, firm)
        mc = (bank.state.get("margin_calls") or {}).get(firm.id)
        return {"pb": {"lender": bank.id, "drawn": round(calc["drawn"], 2),
                       "excess": round(calc["excess"], 2),
                       "limit": round(calc["limit"], 2),
                       "headroom": round(max(0.0, calc["limit"] - calc["drawn"]), 2),
                       "rate": round(self.pb_rate(bank), 6),
                       "haircut_mult": round(self.haircut_mult(bank), 6),
                       "margin_call": dict(mc) if mc else None}}
