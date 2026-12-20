"""
trader/flow_bots.py — background order flow: the market's extras.

Real markets are not just sharks trading against each other. Two kinds of
flow give the game its texture:

* **RetailFlow** — small, random, marketable orders: 1–3 shares, either
  side, crossing the spread. Individually meaningless, collectively the
  uninformed flow every market maker wants to capture. This is the flow
  brokers profit from — and the baseline against which toxic flow
  detection (Level 5) makes sense.

* **InstitutionalVWAP** — a large parent order worked in small child
  slices on a regular clock, always the same side of the same symbol
  until the parent is done. Individually innocuous, collectively a
  PATTERN: persistent one-sided pressure that observant traders can
  detect and trade ahead of (and TCA homework can measure the cost of).

* **ToxicTaker** — informed, aggressive flow. It does not post, ever: it
  crosses the spread, in size, in the direction the market is about to
  move, and it is gone before the move is finished. Its edge is speed of
  reaction, not foresight: `CALENDAR_EVENT` publishes the realised `pct`
  the instant the ramp starts (see exchange/server.py), so a bot that
  reads the event hook and fires on the same tick is trading against
  every quote that has not been pulled yet. Between events it probes
  short-horizon momentum. This is the counterparty a market maker must
  learn to detect and price — the "toxic flow" of Level 5 and of the
  market-making session — and the reason a naive two-sided quote bleeds.

All three are MEAN-REVERTING IN INVENTORY over long horizons: retail's buy
lean fades and flips as a position builds, the VWAP desk alternates
accumulation and distribution parents, and the toxic taker unwinds to flat
once its burst is spent. This matters in a session that stays
open for days — flow that only ever buys pins the market maker into a
permanently growing short, whose financing costs then bankrupt the only
two-sided quote in the book.

* **HouseLP** (hedge-fund weeks, M18 §18.2) — not order flow: a house
  investor. It reads every hedge fund's FirmState (protocol 3; house bots
  watch every firm) and after each PERIOD_CLOSE sends `subscribe` /
  `redeem` FirmInstructions computed by exchange/firm_types/lp_model.plan,
  spread over FIRM_INSTRUCTION_SPREAD_TICKS ticks. Its id must be in the
  venue's HOUSE_TEAM_IDS (env only — never the roster); the style is the
  id's suffix: house_lp_pension / _endowment / _fof / _seed.

Which personality a process gets is decided by its TEAM_ID: ids containing
"toxic" run the informed taker, ids containing "vwap" run the institutional
slicer, ids starting "house_lp_" run a house LP, everything else runs retail
flow.

Run (ids come from the roster; house LPs from HOUSE_TEAM_IDS):
    TEAM_ID=flow_retail_1 python -m trader.flow_bots
    TEAM_ID=flow_vwap_1   python -m trader.flow_bots
    TEAM_ID=flow_toxic_1  python -m trader.flow_bots
    TEAM_ID=house_lp_pension python -m trader.flow_bots
    TEAM_ID=house_credit python -m trader.flow_bots      # M21 credit weeks
    TEAM_ID=house_ap python -m trader.flow_bots          # M22 ETF weeks (AP)
    TEAM_ID=house_etf_flow python -m trader.flow_bots    # M22 ETF weeks (flow)
    TEAM_ID=house_vol python -m trader.flow_bots         # M23 vol weeks
    TEAM_ID=house_cb python -m trader.flow_bots          # M24 funding weeks (corridor)
    TEAM_ID=house_mmf python -m trader.flow_bots         # M24 funding weeks (MMF desk)
    TEAM_ID=house_mmf_inv_1 python -m trader.flow_bots   # M24 (an MMF investor, 1..8)
    TEAM_ID=house_retail_autocall python -m trader.flow_bots   # M26 note weeks
"""

from __future__ import annotations

import os
import random

from arena import Signal, Trader


class RetailFlow(Trader):
    """Small random marketable orders — the uninformed flow.

    Two-sided over any long horizon. Retail leans slightly long when flat
    (BUY_BIAS), but the lean FADES as the account fills up and flips to
    selling once a name is at INVENTORY_TARGET: households take profits and
    raise cash, they do not buy the same stock forever. Without this the
    population is a pure net buyer — it buys until it is out of cash — and
    the only counterparty (the market maker) is forced into an ever-growing
    short that financing costs eventually kill.
    """

    TRADE_PROB = 0.25          # fire on ~1 tick in 4
    MAX_QTY = 3
    BUY_BIAS = 0.52            # retail leans slightly long when flat
    INVENTORY_TARGET = 50      # shares per symbol the account drifts toward
    INVENTORY_PULL = 0.40      # how hard inventory bends the side choice

    def buy_probability(self, held: int) -> float:
        """Chance the next order is a buy, given `held` shares of that name.

        Flat → BUY_BIAS. At (or beyond) INVENTORY_TARGET → BUY_BIAS −
        INVENTORY_PULL, i.e. mostly sells. Clamped to [0, 1].
        """
        target = max(1, self.INVENTORY_TARGET)
        lean = max(-1.0, min(1.0, held / target))
        return max(0.0, min(1.0, self.BUY_BIAS - self.INVENTORY_PULL * lean))

    @staticmethod
    def overlap_factor(market) -> float:
        """World-market weeks (M14): ×2 while London and New York are both
        open (exchange/regions.py:overlap_factor, from REGION_STATUS);
        1.0 in every other week."""
        status = getattr(market, "region_status", lambda: {})() or {}
        return float(status.get("overlap_factor", 1.0) or 1.0)

    @staticmethod
    def world_factor(market, symbol: str) -> float:
        """World weeks (M16): the venue's house-flow factor for `symbol`'s
        region (WorldEngine.flow_factor, published in WORLD_STATUS: thin EM
        flow, the overlap boosts); 1.0 in every other week."""
        world = getattr(market, "world", lambda: {})() or {}
        if not world:
            return 1.0
        region = getattr(market, "region", lambda s: None)(symbol)
        return float((world.get("flow") or {}).get(region, 1.0) or 1.0)

    def on_tick(self, market, portfolio):
        factor = self.overlap_factor(market)
        draw = random.random()
        if draw > self.TRADE_PROB * factor:
            return None
        # The extra flow of the overlap is FX house flow (24h pairs only).
        fx_only = draw > self.TRADE_PROB
        regional = factor != 1.0 or bool(
            getattr(market, "region_status", lambda: {})())
        symbols = [s for s in market.symbols()
                   if market.best_bid(s) is not None
                   and market.best_ask(s) is not None
                   and (not regional or market.is_open(s))
                   and (not fx_only or market.region(s) == "FX")]
        if not symbols:
            return None
        sym = random.choice(symbols)
        wf = self.world_factor(market, sym)                   # M16
        if wf < 1.0 and random.random() > wf:
            return None
        qty = random.randint(1, self.MAX_QTY)
        ask, bid = market.best_ask(sym), market.best_bid(sym)
        held = portfolio.positions.get(sym, 0)
        if random.random() < self.buy_probability(held):
            if portfolio.can_buy(sym, qty, ask):
                return Signal(symbol=sym, side="buy", quantity=qty, price=ask)
        elif portfolio.can_sell(sym, qty):
            return Signal(symbol=sym, side="sell", quantity=qty, price=bid)
        return None


class InstitutionalVWAP(Trader):
    """One large parent order, worked in child slices on a fixed clock.

    Programs ALTERNATE: an accumulation is followed by a distribution of
    what it just bought. A real execution desk works both directions, and
    the alternative — buying every parent until the account is out of cash
    — is a permanent one-way pressure that forces the market maker short
    forever. Each parent is still strictly one-sided in one symbol on a
    fixed clock, which is the pattern students are meant to detect.
    """

    SLICE_EVERY = 8            # ticks between child orders
    CHILD_QTY = 5
    PARENT_CHILDREN = 30       # children per parent (150 shares total)
    NEW_PARENT_EVERY = 60      # look for a new parent this often when idle

    def __init__(self) -> None:
        self._tick = 0
        self._symbol: str | None = None
        self._side: str = "buy"
        self._children_left = 0
        self._accumulated = False     # last parent was a buy → unwind next

    def _next_parent(self, market, portfolio) -> None:
        """Choose the next parent order: distribute, else accumulate."""
        symbols = [s for s in market.symbols()
                   if market.best_bid(s) is not None
                   and market.best_ask(s) is not None]
        if not symbols:
            return
        heaviest = max(symbols, key=lambda s: portfolio.positions.get(s, 0))
        held = portfolio.positions.get(heaviest, 0)
        if self._accumulated and held >= self.CHILD_QTY:
            # Work the inventory back out — never more than we actually hold.
            self._symbol = heaviest
            self._side = "sell"
            self._children_left = min(self.PARENT_CHILDREN,
                                      held // self.CHILD_QTY)
        else:
            self._symbol = random.choice(symbols)
            wf = RetailFlow.world_factor(market, self._symbol)    # M16
            if wf < 1.0 and random.random() > wf:
                self._symbol = None              # thin EM flow: no parent now
                return
            self._side = "buy"
            self._children_left = self.PARENT_CHILDREN
        self._accumulated = self._side == "buy"

    def on_tick(self, market, portfolio):
        self._tick += 1

        # Between parents: occasionally pick the next one.
        if self._children_left <= 0:
            if self._tick % self.NEW_PARENT_EVERY != 0:
                return None
            self._next_parent(market, portfolio)
            return None

        # Working the parent: one child per SLICE_EVERY ticks, at the touch.
        if self._tick % self.SLICE_EVERY != 0:
            return None
        sym = self._symbol
        ask, bid = market.best_ask(sym), market.best_bid(sym)
        if ask is None or bid is None:
            return None
        if self._side == "buy":
            if not portfolio.can_buy(sym, self.CHILD_QTY, ask):
                self._children_left = 0          # out of cash: abandon parent
                return None
            self._children_left -= 1
            return Signal(symbol=sym, side="buy",
                          quantity=self.CHILD_QTY, price=ask)
        if not portfolio.can_sell(sym, self.CHILD_QTY):
            self._children_left = 0
            return None
        self._children_left -= 1
        return Signal(symbol=sym, side="sell",
                      quantity=self.CHILD_QTY, price=bid)


class ToxicTaker(Trader):
    """Informed, aggressive flow — the market maker's natural predator.

    Never posts. Three modes, in priority order:

    1. **Burst.** `CALENDAR_EVENT` (and `SHOCK`) carry the realised `pct` of
       the move that is starting, and the exchange then ramps the price over
       `ramp_ticks`. The taker fires on the same tick, crossing the spread in
       the direction of the ramp for `BURST_TICKS` ticks. Every fill it gets
       is a quote somebody left up one tick too long — that is adverse
       selection, measurable as a markout in `live_readiness.py`.
    2. **Probe.** Between events it reads short-horizon momentum from
       `market.prices()` and takes the touch when the drift exceeds
       `PROBE_TRIGGER`. Small, occasional, and the reason a market maker
       cannot simply widen for thirty seconds after each print.
    3. **Unwind.** `UNWIND_AFTER` ticks past the last burst it works back to
       flat, crossing. Informed flow does not sit on inventory, and a bot
       that only ever bought would pin the house market maker into a
       permanently growing short (see the module docstring).

    Uses only `symbols` / `best_bid` / `best_ask` / `prices`, so it runs
    unchanged against the live `MarketData` and the offline sim view.
    """

    BURST_TICKS = 20           # how long one event burst lasts
    BURST_QTY = 20             # shares per aggressive child
    MIN_PCT = 0.004            # ignore moves smaller than this
    PROBE_LOOKBACK = 12        # ticks of mid history for the momentum probe
    PROBE_TRIGGER = 0.0025     # drift over the lookback that arms a probe
    PROBE_QTY = 6
    PROBE_EVERY = 5            # at most one probe this often
    UNWIND_AFTER = 90          # ticks of quiet before working back to flat
    UNWIND_QTY = 15
    MAX_POSITION = 400         # per symbol, either side

    def __init__(self) -> None:
        self._tick = 0
        self._burst_left = 0
        self._burst_symbol: str | None = None
        self._burst_side = "buy"
        self._last_burst_tick = -10 ** 9

    # ── the event hook is the whole edge ──────────────────────────────
    def on_event(self, event: str, message: str, data: dict) -> None:
        if event not in ("CALENDAR_EVENT", "SHOCK"):
            return
        try:
            pct = float(data.get("pct") or 0.0)
        except (TypeError, ValueError):
            pct = 0.0
        if abs(pct) < self.MIN_PCT:
            return
        affected = [s for s in (data.get("affected") or []) if s]
        symbol = data.get("symbol") or (affected[0] if affected else None)
        if not symbol:
            return
        self._burst_symbol = str(symbol)
        self._burst_side = "buy" if pct > 0 else "sell"
        self._burst_left = self.BURST_TICKS
        self._last_burst_tick = self._tick

    # ── helpers ───────────────────────────────────────────────────────
    @staticmethod
    def _touch(market, symbol: str, side: str) -> float | None:
        return (market.best_ask(symbol) if side == "buy"
                else market.best_bid(symbol))

    def _take(self, market, portfolio, symbol: str, side: str,
              qty: int) -> Signal | None:
        """One marketable order, or None if it is not fundable/allowed."""
        price = self._touch(market, symbol, side)
        if price is None or qty <= 0:
            return None
        held = portfolio.positions.get(symbol, 0)
        room = self.MAX_POSITION - (held if side == "buy" else -held)
        qty = min(qty, max(0, room))
        if qty <= 0:
            return None
        if side == "buy":
            if not portfolio.can_buy(symbol, qty, price):
                return None
        elif not portfolio.can_sell(symbol, qty):
            return None
        return Signal(symbol=symbol, side=side, quantity=qty, price=price)

    def _drift(self, market, symbol: str) -> float:
        prices = market.prices(symbol)
        if len(prices) < self.PROBE_LOOKBACK:
            return 0.0
        first, last = prices[-self.PROBE_LOOKBACK], prices[-1]
        return (last - first) / first if first else 0.0

    # ── the loop ──────────────────────────────────────────────────────
    def on_tick(self, market, portfolio):
        self._tick += 1

        # 1. burst on the event
        if self._burst_left > 0 and self._burst_symbol:
            self._burst_left -= 1
            sig = self._take(market, portfolio, self._burst_symbol,
                             self._burst_side, self.BURST_QTY)
            if sig is not None:
                return sig

        # 2. unwind once the dust has settled
        if self._tick - self._last_burst_tick > self.UNWIND_AFTER:
            for symbol, held in sorted(portfolio.positions.items()):
                if abs(held) < self.UNWIND_QTY:
                    continue
                side = "sell" if held > 0 else "buy"
                sig = self._take(market, portfolio, symbol, side,
                                 self.UNWIND_QTY)
                if sig is not None:
                    return sig

        # 3. probe short-horizon momentum
        if self._tick % self.PROBE_EVERY:
            return None
        best_sym, best_drift = None, 0.0
        for symbol in market.symbols():
            if (market.best_bid(symbol) is None
                    or market.best_ask(symbol) is None):
                continue
            drift = self._drift(market, symbol)
            if abs(drift) > abs(best_drift):
                best_sym, best_drift = symbol, drift
        if best_sym is None or abs(best_drift) < self.PROBE_TRIGGER:
            return None
        side = "buy" if best_drift > 0 else "sell"
        return self._take(market, portfolio, best_sym, side, self.PROBE_QTY)


class HouseLP(Trader):
    """A house investor in hedge funds (M18 §18.2) — the WebSocket twin of
    sim/bots.LPAllocator, on the same pure rule (lp_model.plan)."""

    def __init__(self, lp_id: str | None = None, style=None) -> None:
        from exchange.firm_types.lp_model import DEFAULT_STYLE_BY_NAME
        import exchange.config as xconfig
        self.lp_id = lp_id or os.environ.get("TEAM_ID", "house_lp_seed")
        name = self.lp_id.lower().removeprefix("house_lp_")
        self.style = style or DEFAULT_STYLE_BY_NAME.get(
            name, DEFAULT_STYLE_BY_NAME["seed"])
        self.spread = int(xconfig.FIRM_INSTRUCTION_SPREAD_TICKS)
        self.states: dict[str, dict] = {}
        self.queue: list[tuple[str, str, float]] = []
        self._decide = False
        self._per_tick = 1
        self.sent: list[tuple[str, str, float]] = []

    def on_firm_state(self, state: dict) -> None:
        if state.get("firm_type") == "hedge_fund":
            self.states[str(state.get("firm_id"))] = state

    def on_firm_event(self, event: str, message: str, data: dict) -> None:
        if event == "PERIOD_CLOSE":
            self._decide = True              # every fund closes the same day

    def plan_now(self) -> None:
        """Turn the post-close states into this period's instruction queue."""
        from exchange.firm_types.lp_model import plan
        flows = plan(self.states, self.style, self.lp_id)
        self.queue = [(fid, "subscribe" if amt > 0 else "redeem", abs(amt))
                      for fid, amt in sorted(flows.items())]
        self._per_tick = max(1, -(-len(self.queue) // max(1, self.spread)))

    def on_tick(self, market, portfolio) -> Signal | None:
        if self._decide:
            self._decide = False
            self.plan_now()
        if self.queue and self.firm is not None:
            import asyncio
            from shared.messages import FirmInstruction
            batch, self.queue = self.queue[:self._per_tick], self.queue[self._per_tick:]
            for fid, action, amount in batch:
                msg = FirmInstruction(firm_id=fid, action=action,
                                      params={"amount": round(amount, 2)},
                                      request_id=f"{self.lp_id}:{fid}:{len(self.sent)}")
                asyncio.get_running_loop().create_task(self.firm._send(msg))
                self.sent.append((fid, action, amount))
        return None


def _house_credit_dealer():
    """HouseCreditDealer (credit weeks, M21 §21.10): the hosted house credit
    dealer — the WebSocket twin of sim/bots.CDSMarketMaker. An arena Broker
    that quotes ONLY the CDS and index series, in spread (the reference
    broker's CDS desk, broker/rates_quoting.cds_prices): half-spread
    max(1 bp, 5% of the spread), skewed by its CS01, the off-the-run index
    twice as wide. Its id must be in the venue's HOUSE_TEAM_IDS (env only)
    so its ladder is metered on the house quota."""
    from arena import Broker

    class HouseCreditDealer(Broker):
        credit_only = True

        def on_credit_event(self, issuer, final_price, data):
            return None              # the venue halts the name's book itself

    return HouseCreditDealer()


class HouseAP(Trader):
    """The hosted house authorized participant (ETF weeks, M22 §22.4) — the
    WebSocket twin of sim/etf_bots.ETFArbBot's arbitrage. Its TEAM_ID must
    be in the venue's ETF_HOUSE_AP_IDS AND HOUSE_TEAM_IDS (env only). When
    an ETF trades more than band + ETF_ARB_EDGE_BP over its iNAV it sells
    the ETF and creates from its basket stock at the next strike; when it
    trades that far under, it buys the ETF and redeems — only if the
    redemption pays at the members' bids. One request per ETF per boundary.
    """

    def __init__(self, edge_bp: float | None = None, clip_cu: int = 1) -> None:
        import exchange.config as xconfig
        self.edge_bp = float(xconfig.ETF_ARB_EDGE_BP if edge_bp is None else edge_bp)
        self.clip_cu = int(clip_cu)
        self.pending: set[str] = set()
        self.results: list[dict] = []

    def on_primary_result(self, result: dict) -> None:
        self.pending.discard(str(result.get("product", "")))
        self.results.append(result)

    def _basket_bids(self, market, info: dict, units: int) -> float | None:
        total = 0.0
        for sym, q in (info.get("basket") or {}).items():
            bid = market.best_bid(sym)
            if bid is None:
                return None
            spec = market.instrument(sym) or {}
            total += bid * int(q) * units * float(spec.get("multiplier", 1.0) or 1.0)
        return total

    def on_tick(self, market, portfolio) -> Signal | None:
        import asyncio
        for sym in [s for s in market.symbols() if s.endswith("_ETF")]:
            info = market.etf(sym)
            if not info or sym in self.pending:
                continue
            prem, band = float(info.get("premium_bp", 0.0)), float(info.get("band_bp", 0.0))
            cu = int(info.get("cu_shares") or 0)
            if not cu or not band:
                continue
            n = self.clip_cu * cu
            if prem > band + self.edge_bp:
                basket = info.get("basket") or {}
                if basket and all(portfolio.available(s) >= int(q) * self.clip_cu
                                  for s, q in basket.items()):
                    self.pending.add(sym)
                    asyncio.get_running_loop().create_task(self.create(sym, self.clip_cu))
                    bid = market.best_bid(sym)
                    if bid:
                        return Signal(symbol=sym, side="sell", quantity=min(n, 500),
                                      price=bid)
            elif prem < -(band + self.edge_bp):
                ask = market.best_ask(sym)
                bids = self._basket_bids(market, info, self.clip_cu)
                if ask is None or bids is None or bids - n * ask * 1.003 <= 0:
                    continue          # §22.7: the books do not pay for it
                if portfolio.available(sym) >= n:
                    self.pending.add(sym)
                    asyncio.get_running_loop().create_task(self.redeem(sym, self.clip_cu))
                return Signal(symbol=sym, side="buy", quantity=min(n, 500), price=ask)
        return None


class ETFFlowBot(Trader):
    """House ETF flow (ETF weeks, M22 §22.6) — the twin of
    sim/etf_bots.ETFFlow: a small random market order on an ETF now and
    then, plus each model-portfolio rebalance the venue hands it in an
    owner-only ETF_FLOW event {symbol, side, notional, duration_ticks},
    worked as marketable slices. Its id must be in ETF_FLOW_BOT_IDS and
    HOUSE_TEAM_IDS (env only)."""

    def __init__(self, seed: int | None = None) -> None:
        self.rng = random.Random(seed)
        self.bursts: list[dict] = []

    def on_event(self, event: str, message: str, data: dict) -> None:
        if event == "ETF_FLOW" and data.get("symbol"):
            self.bursts.append({"symbol": str(data["symbol"]), "side": str(data["side"]),
                                "left": float(data["notional"]),
                                "per_tick": float(data["notional"])
                                / max(1, int(data.get("duration_ticks", 1)))})

    def on_tick(self, market, portfolio) -> Signal | None:
        while self.bursts and self.bursts[0]["left"] <= 0:
            self.bursts.pop(0)
        if self.bursts:
            b = self.bursts[0]
            px = (market.best_ask(b["symbol"]) if b["side"] == "buy"
                  else market.best_bid(b["symbol"]))
            if px:
                qty = max(1, min(500, int(min(b["per_tick"], b["left"]) / px)))
                b["left"] -= qty * px
                return Signal(symbol=b["symbol"], side=b["side"], quantity=qty, price=px)
            return None
        etfs = [s for s in market.symbols() if s.endswith("_ETF")]
        if etfs and self.rng.random() < 0.15:
            sym = self.rng.choice(etfs)
            side = self.rng.choice(("buy", "sell"))
            px = market.best_ask(sym) if side == "buy" else market.best_bid(sym)
            if px:
                return Signal(symbol=sym, side=side, quantity=self.rng.randint(1, 40),
                              price=px)
        return None
def _house_vol_dealer():
    """HouseVolDealer (vol weeks, M23 §23.7): the hosted house vol dealer —
    the WebSocket twin of sim/vol_bots.VXMarketMaker. An arena Broker that
    quotes ONLY VX1/VX2 (0.10-point half-spread around the venue fair) and
    the variance swaps (0.25 vol points around the seasoned strike), skewed
    by its net vega (broker/rates_quoting.vol_product_prices). Its id must be
    in the venue's HOUSE_TEAM_IDS (env only) so its ladder is metered on the
    house quota."""
    from arena import Broker

    class HouseVolDealer(Broker):
        vol_only = True

    return HouseVolDealer()


class HouseCentralBank(Trader):
    """The hosted house central bank (funding weeks, M24 §24.3) — the
    WebSocket twin of sim/funding_bots.CentralBank. It keeps the corridor's
    two standing orders on REPO_GC_ON: it LENDS (sells) at the standing
    repo facility SRF = p + 25 bp and BORROWS (buys) at the reverse repo
    RRP = p − 5 bp, `size` contracts each, re-posting whichever edge has no
    order at its level (one Signal a tick). Its id must be in the venue's
    REPO_HOUSE_CB_IDS AND HOUSE_TEAM_IDS (env only): only then does it
    borrow against its off-venue Treasuries and skip the position limit.
    A stale edge order left by a policy move rests harmlessly inside the
    new corridor."""

    def __init__(self, size: int = 400) -> None:
        self.size = int(size)

    def on_tick(self, market, portfolio) -> Signal | None:
        import math
        r = market.repo()
        if not r or r.get("srf") is None or r.get("rrp") is None:
            return None
        srf = math.floor(float(r["srf"]) * 100 + 1e-6) / 100
        rrp = math.ceil(float(r["rrp"]) * 100 - 1e-6) / 100
        ask, bid = market.best_ask("REPO_GC_ON"), market.best_bid("REPO_GC_ON")
        if ask is None or ask > srf + 1e-9:
            return Signal(symbol="REPO_GC_ON", side="sell", quantity=self.size, price=srf)
        if bid is None or bid < rrp - 1e-9:
            return Signal(symbol="REPO_GC_ON", side="buy", quantity=self.size, price=rrp)
        return None


class HouseMMFDesk(Trader):
    """The hosted house money-market fund's repo desk (funding weeks, M24
    §24.6) — the twin of sim/funding_bots.HouseMMFDesk. Its seat IS the
    fund's book (config.MMF_HOUSE_ID, a house bot): every `every` ticks it
    offers its spare cash (above `buffer`) overnight on REPO_GC_ON at GC."""

    def __init__(self, every: int = 10, buffer: float = 2_000_000.0) -> None:
        self.every = int(every)
        self.buffer = float(buffer)
        self.n = 0

    def on_tick(self, market, portfolio) -> Signal | None:
        self.n += 1
        if self.n % self.every:
            return None
        r = market.repo()
        if not r or r.get("gc") is None:
            return None
        spare = int((float(portfolio.cash) - self.buffer) // 1_000_000)
        if spare <= 0:
            return None
        return Signal(symbol="REPO_GC_ON", side="sell", quantity=min(spare, 500),
                      price=round(float(r["gc"]), 2))


class HouseMMFInvestor(Trader):
    """A hosted house MMF investor (funding weeks, M24 §24.6) — the twin of
    sim/funding_bots.MMFInvestor. Its shares are placed by the venue; it
    never trades the books. Once the shadow NAV (market.mmf(), from MMF_NAV)
    falls below its trigger — the k-th of N investors (house_mmf_inv_k)
    runs at the k-th of N triggers spread over [0.9960, 0.9990] — it
    redeems half its holding at the next boundary: the run."""

    def __init__(self, team_id: str = "", n: int = 8) -> None:
        import plugins.instruments.mmf as mm
        try:
            k = int(team_id.rsplit("_", 1)[-1])
        except ValueError:
            k = 1
        trig = mm.investor_triggers(n)
        self.trigger = trig[max(0, min(len(trig) - 1, k - 1))]
        self.sent = False

    def on_tick(self, market, portfolio) -> Signal | None:
        import asyncio
        import math
        m = market.mmf()
        if self.sent or not m or m.get("shadow_nav") is None:
            return None
        held = int(portfolio.positions.get("MMF", 0))
        if held > 0 and float(m["shadow_nav"]) < self.trigger:
            self.sent = True
            amount = math.floor(held * 0.5 * float(m.get("nav") or 1.0))
            asyncio.get_running_loop().create_task(self.redeem_mmf(float(amount)))
        return None


def _house_hybrid_dealer():
    """HouseHybridDealer (hybrid weeks, M25 §25.7): the hosted house dealer
    in convertibles and preferreds — the WebSocket twin of
    sim/hybrid_bots.HybridDealer. An arena Broker that quotes ONLY the
    hybrids, in price: convertibles 0.25 points around the venue's model
    skewed by delta-adjusted inventory, preferreds around the YTW mark
    (broker/rates_quoting.hybrid_prices). Its id must be in the venue's
    HOUSE_TEAM_IDS (env only) so its ladder is metered on the house quota."""
    from arena import Broker

    class HouseHybridDealer(Broker):
        hybrid_only = True

    return HouseHybridDealer()


class HouseConvertArb(Trader):
    """The hosted house convertible arbitrageur (hybrid weeks, M25 §25.5):
    bids every convertible bookbuild, then holds the bonds short Δ shares
    of the underlying — the launch hedge sold in clips over
    `launch_hedge_ticks` (the stock dips on a convertible launch), rebalanced
    to within `band` shares every `rebalance_every` ticks."""

    def __init__(self, bid_frac: float = 0.25, launch_hedge_ticks: int = 20,
                 rebalance_every: int = 20, band: int = 50) -> None:
        self.bid_frac = float(bid_frac)
        self.launch = int(launch_hedge_ticks)
        self.every = int(rebalance_every)
        self.band = int(band)
        self.ticks = 0
        self.launching: dict[str, int] = {}

    def on_ipo(self, symbol, lo, hi, shares, data):
        if data.get("kind") != "convertible":
            return None
        return int(shares * self.bid_frac), hi

    def on_tick(self, market, portfolio) -> Signal | None:
        self.ticks += 1
        for sym in [s for s in market.symbols() if s.startswith("CB_")]:
            cb = market.convertible(sym)
            pos = portfolio.positions.get(sym, 0) if hasattr(portfolio, "positions") else 0
            spec = market.instrument(sym) or {}
            und = spec.get("underlying")
            if not cb or not pos or not und or cb.get("call_notice"):
                continue
            target = -int(round(pos * float(cb.get("delta_shares", 0.0))))
            have = portfolio.positions.get(und, 0)
            gap = target - have
            if sym not in self.launching:
                self.launching[sym] = self.ticks
            launching = self.ticks - self.launching[sym] < self.launch
            if not launching and (self.ticks % self.every or abs(gap) <= self.band):
                continue
            clip = gap if not launching else int(gap / max(1, self.launch - (
                self.ticks - self.launching[sym])))
            if not clip:
                continue
            side = "buy" if clip > 0 else "sell"
            px = market.best_ask(und) if side == "buy" else market.best_bid(und)
            if px:
                return Signal(symbol=und, side=side, quantity=min(abs(clip), 500), price=px)
        return None


class RetailNoteBuyer(Trader):
    """House retail note buyer (structured weeks, M26 §26.3) — the twin of
    sim/structured_bots.RetailNoteBuyer: subscribes to note bookbuilds on
    HEADLINE terms only (autocall coupon, CPN participation, warrant
    leverage; plugins/instruments/structured.retail_units), scaled by its
    capital (RETAIL_NOTE_CAPITAL, default 5,000,000) and by the retail_demand
    multiplier (RETAIL_DEMAND events re-subscribe the open books). It never
    reads the estimated value. The template is the id suffix:
    house_retail_autocall / _cpn / _barrier; any other house_retail* id
    buys every template. Its id must be in HOUSE_TEAM_IDS (env only)."""

    def __init__(self, template: str | None = None, capital: float | None = None) -> None:
        self.template = template
        self.capital = float(capital if capital is not None
                             else os.environ.get("RETAIL_NOTE_CAPITAL", "5000000"))
        self.deals: dict[str, dict] = {}

    def _units(self, deal: dict) -> int:
        import plugins.instruments.structured as sn
        if deal.get("kind") != "note":
            return 0
        if self.template and deal.get("template") != self.template:
            return 0
        sheet = dict(deal.get("term_sheet") or {})
        sheet.setdefault("issue_price", (deal.get("offer_range") or [0])[0])
        sheet.setdefault("unit_value", deal.get("unit_value", 1.0))
        share = self.capital if self.template else self.capital / 3.0
        return min(int(deal.get("shares", 0)),
                   sn.retail_units(sheet, share, float(deal.get("retail_mult", 1.0))))

    def on_ipo(self, symbol, lo, hi, shares, data):
        if data.get("kind") != "note":
            return None
        self.deals[symbol] = dict(data)
        q = self._units(data)
        return (q, hi) if q > 0 else None

    def on_event(self, event: str, message: str, data: dict) -> None:
        if event != "RETAIL_DEMAND":
            return
        bot = getattr(self, "_bot", None)
        if bot is None:
            return
        import asyncio
        from shared.messages import IPOSubscribe
        mult = float(data.get("mult", 1.0))
        for sym in data.get("symbols") or []:
            deal = self.deals.get(sym)
            if deal is None:
                continue
            deal["retail_mult"] = mult
            q = self._units(deal)
            if q > 0:
                asyncio.get_running_loop().create_task(bot._send(IPOSubscribe(
                    team_id=os.environ.get("TEAM_ID", ""), symbol=sym, quantity=q,
                    max_price=float((deal.get("offer_range") or [0, 0])[1]))))

    def on_tick(self, market, portfolio):
        return None


def pick_bot():
    """Personality by TEAM_ID: '*toxic*' → informed, '*vwap*' → institutional,
    'house_lp_*' → a house LP (M18), 'house_credit*' → the house credit
    dealer (M21), 'house_ap*' → the house AP and 'house_etf_flow*' → house
    ETF flow (M22), 'house_vol*' → the house vol dealer (M23),
    'house_hybrid*' → the house hybrids dealer and 'house_convert*' → the
    house convert arbitrageur (M25), 'house_retail*' → a house retail note
    buyer (M26), else retail."""
    team_id = os.environ.get("TEAM_ID", "").lower()
    if team_id.startswith("house_ap"):
        return HouseAP()
    if team_id.startswith("house_etf_flow"):
        return ETFFlowBot()
    if team_id.startswith("house_credit"):
        return _house_credit_dealer()
    if team_id.startswith("house_vol"):
        return _house_vol_dealer()
    if team_id.startswith("house_cb"):
        return HouseCentralBank()
    if team_id == "house_mmf":
        return HouseMMFDesk()
    if team_id.startswith("house_mmf_inv_"):
        return HouseMMFInvestor(team_id)
    if team_id.startswith("house_hybrid"):
        return _house_hybrid_dealer()          # M25
    if team_id.startswith("house_convert"):
        return HouseConvertArb()               # M25
    if team_id.startswith("house_retail"):                      # M26
        tmpl = team_id.rsplit("_", 1)[-1]
        return RetailNoteBuyer(tmpl if tmpl in ("autocall", "cpn", "barrier") else None)
    if team_id.startswith("house_lp_"):
        return HouseLP()
    if "toxic" in team_id:
        return ToxicTaker()
    return InstitutionalVWAP() if "vwap" in team_id else RetailFlow()


if __name__ == "__main__":
    pick_bot().run()
