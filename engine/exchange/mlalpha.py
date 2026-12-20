"""
exchange/mlalpha.py — a hidden, learnable signal in the ORDER FLOW (week 9, machine learning).

Version 3. Versions 1–2 hid a drift in the venue mark; the mark is a smoothed
microprice, so it has structural momentum of its own and a plain momentum rule
"learned" those signals as well as any model did. This version puts the signal
where the smoothing cannot blur it: in the trade tape.

A week file may declare

    "ml_alpha": {"tell_rate": 0.05, "tell_sizes": [1, 8], "fidelity": 0.85,
                 "delay": 3, "program_ticks": 5, "program_qty": [12, 20],
                 "collar_bps": 25, "program_drift_bps": 90,
                 "unwind_rate": 0.5, "unwind_qty": [9, 14], "universe": [...]}

and every venue then runs a house execution desk (DESK_ID, a venue-internal
account with no portfolio, no fees and no score) on each stock of the
universe:

* TELL — each tick, with probability `tell_rate` per stock, the desk prints a
  small marketable order at the touch: random side d (±1), random size in
  `tell_sizes`; k is the size that actually printed. It is on the public tape
  like any print (buyer_id / seller_id = DESK_ID), and it is the only desk
  print on that stock that tick.
* LATENT — the tell's meaning is a hidden table m(k, r) in {+1, -1, 0}, where
  r = 1 if the tell is on the same side as the desk's previous tell on that
  stock (else 0). The latent direction is L = m(k, r) * d: +1 means the desk
  is about to buy, -1 about to sell, 0 the tell meant nothing. The table is
  drawn from a seed (the spec's "seed", else ML_ALPHA_SEED, else random —
  local play never sees the graded table), never from the week file. It is
  balanced (as many "follow" as "fade" cells) and non-monotone in the size,
  so the signed size, the side of the last print and the tape's momentum all
  carry ~nothing about L on their own; a model that can represent the
  (size × repeat) interaction learns all of it.
* PROGRAM — `delay` ticks after a meaningful tell the desk works a program in
  the latent direction (with probability `fidelity`; otherwise the opposite
  way — the tape is a noisy tell), one marketable child of `program_qty`
  shares per tick for `program_ticks` ticks, collared at `collar_bps` from the
  mark, while the venue's fair value leans its way by `program_drift_bps` in
  total (the information a real program carries — this is the tradeable
  move). Flow and move are what a model trained on the week-9 history
  (scripts/make_leadlag_dataset.py --week 9) learns to predict.
* UNWIND — between programs the desk works its inventory back to flat in
  marketable children of `unwind_qty` (always bigger than any tell), so its
  flow nets to zero and no market maker is pinned. No tell while a program on
  that stock is pending or running, so tells never mix with other desk flow.

The tell's tick t and the next delay-1 ticks are the SIGNAL WINDOW: only the
tell is visible, the program has not started. Every meaningful tell is
written to the session recording as an aux "ml_signal" record (teacher-only
tape, never broadcast); scripts/live_readiness.py grades a team's orders in
those windows by agreement with L.

Pure logic here; exchange/server.py executes the orders the desk asks for.
"""

from __future__ import annotations

import logging
import os
import random
from collections import deque
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

DESK_ID = "house_desk"
DEFAULT_UNIVERSE = ("AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "META",
                    "NFLX", "AMD")
DEFAULTS: dict[str, Any] = {
    "tell_rate": 0.05, "tell_sizes": [1, 8], "fidelity": 0.85, "delay": 3,
    "program_ticks": 5, "program_qty": [12, 20], "collar_bps": 25,
    "unwind_rate": 0.5, "unwind_qty": [9, 14], "program_drift_bps": 0.0,
}
# Share of the table's cells per meaning: follow, fade, noise.
_FOLLOW_SHARE = 0.375


@dataclass(frozen=True)
class Params:
    table: dict[tuple[int, int], int]      # (size, repeat) -> +1 / -1 / 0

    def meaning(self, size: int, repeat: int) -> int:
        return self.table.get((int(size), int(bool(repeat))), 0)

    def as_dict(self) -> dict[str, Any]:
        return {f"{k}{'R' if r else 'N'}": m for (k, r), m in sorted(self.table.items())}


def _seed(spec: dict[str, Any]) -> int | None:
    raw = spec.get("seed")
    if raw in (None, ""):
        raw = os.environ.get("ML_ALPHA_SEED", "")
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return sum(ord(c) * 31 ** i for i, c in enumerate(str(raw))) % (2 ** 32)


def _opt(spec: dict[str, Any], key: str) -> Any:
    v = spec.get(key)
    return DEFAULTS[key] if v is None else v


def sizes(spec: dict[str, Any]) -> list[int]:
    lo, hi = sorted(int(x) for x in _opt(spec, "tell_sizes")[:2])
    return list(range(max(1, lo), hi + 1))


def _monotone_share(signs: list[int]) -> float:
    """Best accuracy of a single threshold rule ("follow above k, fade below",
    or the reverse) on a sequence of +1/-1 meanings ordered by size."""
    n = len(signs)
    if not n:
        return 0.0
    best = 0
    for cut in range(n + 1):
        a = sum(1 for i, s in enumerate(signs) if s == (1 if i >= cut else -1))
        best = max(best, a, n - a)
    return best / n


def _acceptable(table: dict[tuple[int, int], int], ks: list[int]) -> bool:
    """A table only a model of the (size x repeat) interaction can read.

    Over the meaningful cells (all equally likely on the tape):
    * no single size threshold ("follow above k, fade below" or the reverse)
      gets more than 60%, pooled or within either repeat state (> 2/3) — a
      straight line through the signed size gets about half;
    * a lookup on the size alone (the majority meaning per size, ignoring the
      repeat state) gets at most 70%;
    * follow and fade are balanced within each repeat state.
    """
    for r in (0, 1):
        seq = [table[(k, r)] for k in ks if table[(k, r)]]
        if len(seq) < 3 or _monotone_share(seq) > 2 / 3 + 1e-9 or abs(sum(seq)) > 1:
            return False
    pooled = [table[(k, r)] for k in ks for r in (0, 1) if table[(k, r)]]
    if _monotone_share(pooled) > 0.6 + 1e-9:
        return False
    right = sum(max(sum(1 for r in (0, 1) if table[(k, r)] == v) for v in (1, -1))
                for k in ks)
    return right / max(1, len(pooled)) <= 0.7 + 1e-9


def draw_params(spec: dict[str, Any], seed: int | None = None) -> Params:
    """The hidden meaning table a spec + seed produce. Pure."""
    rng = random.Random(seed if seed is not None else random.getrandbits(32))
    ks = sizes(spec)
    cells = [(k, r) for r in (0, 1) for k in ks]
    n_follow = max(1, round(len(cells) * _FOLLOW_SHARE))
    pool = [1] * n_follow + [-1] * n_follow + [0] * (len(cells) - 2 * n_follow)
    for _ in range(10_000):
        rng.shuffle(pool)
        table = dict(zip(cells, pool))
        if _acceptable(table, ks):
            return Params(table)
    return Params(table)                    # tiny size ranges: best effort


@dataclass
class Order:
    """An order the desk wants on the book this tick (IOC, collared)."""
    symbol: str
    side: str
    quantity: int
    kind: str                               # "tell" | "program" | "unwind"


@dataclass
class Signal:
    """One meaningful tell: the latent direction and its signal window."""
    tick: int
    symbol: str
    side: str                               # latent direction: "buy" / "sell"
    size: int
    repeat: int
    lo: int
    hi: int

    def as_record(self) -> dict[str, Any]:
        return {"type": "ml_signal", "symbol": self.symbol, "side": self.side,
                "lo": self.lo, "hi": self.hi}


@dataclass
class MLAlpha:
    """Per-venue desk state: last tell side per stock and the live programs."""
    params: Params
    spec: dict[str, Any] = field(default_factory=dict)
    rng: random.Random = field(default_factory=lambda: random.Random(random.getrandbits(64)))
    _last_side: dict[str, int] = field(default_factory=dict)
    # [symbol, side, first tick, last tick, child qty]
    _programs: list[list[Any]] = field(default_factory=list)
    signals: deque = field(default_factory=lambda: deque(maxlen=20_000))
    inventory: dict[str, int] = field(default_factory=dict)
    _tick: int | None = None

    @property
    def universe(self) -> list[str]:
        return sorted(str(s) for s in (self.spec.get("universe") or DEFAULT_UNIVERSE))

    def collar(self) -> float:
        return float(_opt(self.spec, "collar_bps")) / 10_000.0

    def factor(self, sym: str, tick: int) -> float:
        """Multiplier for `sym`'s fair value at `tick`: each running program
        also leans the venue's fair value its way by program_drift_bps spread
        over its ticks (the information a real program carries). 1.0 = none."""
        drift = float(_opt(self.spec, "program_drift_bps")) / 10_000.0
        if not drift:
            return 1.0
        span = max(1, int(_opt(self.spec, "program_ticks")))
        f = 1.0
        for sym_, side, first, last, _q in self._programs:
            if sym_ == sym and first <= tick <= last:
                f *= 1.0 + (drift / span) * (1 if side == "buy" else -1)
        return f

    def on_fill(self, sym: str, signed_qty: int) -> None:
        """The desk's fills (+ bought, - sold), so it can work back to flat."""
        self.inventory[sym] = self.inventory.get(sym, 0) + int(signed_qty)

    def step(self, tick: int, tradable: set[str]) -> list[Order]:
        """The desk's orders for `tick`: running programs, then unwinds, then
        tells. Once per tick; `tradable` = the universe stocks that are listed,
        two-sided and not halted on this venue. The caller executes them and
        reports every fill (on_fill) and every tell's fill (on_tell)."""
        if tick == self._tick:
            return []
        self._tick = tick
        orders: list[Order] = []
        keep = []
        for prog in self._programs:
            sym, side, first, last, qty = prog
            if first <= tick <= last and sym in tradable:
                orders.append(Order(sym, side, qty, "program"))
            if tick < last:
                keep.append(prog)
        self._programs = keep
        busy = {prog[0] for prog in self._programs}

        # Unwind: between programs the desk works its inventory back toward
        # flat in children of `unwind_qty` (always bigger than any tell), so
        # its flow nets to zero and the market makers are not pinned. Below
        # one child it stays put: a smaller unwind would look like a tell.
        ulo, uhi = sorted(int(x) for x in _opt(self.spec, "unwind_qty")[:2])
        ulo = max(ulo, max(sizes(self.spec)) + 1)     # never tell-sized
        uhi = max(uhi, ulo)
        urate = float(_opt(self.spec, "unwind_rate"))
        for sym in self.universe:
            inv = self.inventory.get(sym, 0)
            if (sym in busy or sym not in tradable or abs(inv) < ulo
                    or self.rng.random() >= urate):
                continue
            orders.append(Order(sym, "sell" if inv > 0 else "buy",
                                min(abs(inv), self.rng.randint(ulo, uhi)), "unwind"))
            busy.add(sym)

        # Tells: one thing at a time per stock — no tell while a program on it
        # is pending or running, or in a tick it unwinds, so a tell is never
        # mixed into other desk flow on the tape.
        rate = float(_opt(self.spec, "tell_rate"))
        ks = sizes(self.spec)
        for sym in self.universe:
            if sym not in tradable or sym in busy or self.rng.random() >= rate:
                continue
            side = self.rng.choice(("buy", "sell"))
            orders.append(Order(sym, side, self.rng.choice(ks), "tell"))
        return orders

    def on_tell(self, tick: int, sym: str, side: str, filled: int) -> Signal | None:
        """A tell printed `filled` shares: read its meaning off what the tape
        shows (a partial fill is a smaller tell) and, if it means something,
        schedule the program. Returns the signal, or None."""
        if filled < 1:
            return None                     # nothing printed: no tell happened
        d = 1 if side == "buy" else -1
        repeat = int(self._last_side.get(sym) == d)
        self._last_side[sym] = d
        latent = self.params.meaning(filled, repeat) * d
        if not latent:
            return None
        delay = max(1, int(_opt(self.spec, "delay")))
        span = max(1, int(_opt(self.spec, "program_ticks")))
        qlo, qhi = sorted(int(x) for x in _opt(self.spec, "program_qty")[:2])
        sig = Signal(tick, sym, "buy" if latent > 0 else "sell", filled, repeat,
                     tick, tick + delay - 1)
        self.signals.append(sig)
        go = latent if self.rng.random() < float(_opt(self.spec, "fidelity")) else -latent
        self._programs.append([sym, "buy" if go > 0 else "sell",
                               tick + delay, tick + delay + span - 1,
                               self.rng.randint(qlo, max(qlo, qhi))])
        return sig


def from_scenario(scen: Any) -> MLAlpha | None:
    spec = getattr(scen, "ml_alpha", None)
    if not spec:
        return None
    logger.info("ml_alpha: hidden order-flow desk active")
    return MLAlpha(draw_params(spec, _seed(spec)), dict(spec))
