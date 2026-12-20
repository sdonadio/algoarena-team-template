"""
plugins/instruments/combo.py — multi-leg instruments (M27 §27.4), pure logic.

A combo (``asset_class="combo"``) trades the NET price of its legs,
``net = Σ ratio_i × price_i``, as one order: buying a combo buys every leg
with a positive ratio and sells every leg with a negative one (×|ratio|).
Its book is an ordinary ``shared.orderbook.OrderBook`` on the SHIFTED price
``p' = net + price_offset`` — ``OrderBook.snap_to_tick`` has no zero or
negative level and a spread's net is often negative — and the exchange
converts at the boundary, so clients only ever send and see net prices.

Nothing here does I/O or touches a venue: names, validation, the price
shift, how a combo fill is split into leg prices, the implied-out walk of
the outright books, and the futures spread margin credit. The engine is
exchange/combos.py.

Default combos (§27.4), resolvable from their names alone:

    CMB_CL1_CL2          +1 CL1, −1 CL2 (M9 calendar)     offset 100.00, tick 0.01
    CMB_UST2Y_UST10Y     +k UST2Y, −1 UST10Y, k = round(DV01₁₀/DV01₂) at
                         listing (M10 2s10s, DV01-neutral)  offset 100.00, tick 1/32
    CMB_<UND>_V<K1>_<K2> +1 call K1, −1 call K2, same expiry (M12 vertical)
                                                            offset 50.00, tick 0.05
"""

from __future__ import annotations

import math
import re
from typing import Any, Iterable, Mapping, Sequence

#: Every combo symbol starts with this.
PREFIX = "CMB_"
#: Margin credit on a two-month futures spread (§27.4): this fraction of the
#: smaller leg's pct_of_notional requirement comes back.
SPREAD_CREDIT = 0.75
#: Shifted-price defaults per leg class: (price_offset, tick).
CLASS_DEFAULTS: dict[str, tuple[float, float]] = {
    "future": (100.0, 0.01),
    "bond": (100.0, 1.0 / 32.0),
    "option": (50.0, 0.05),
}
#: The ratio marker of a DV01-neutral leg ("k" resolved at listing).
DV01_RATIO = "dv01"
#: Config keys (`combos_config`) and their defaults.
CONFIG_DEFAULTS: dict[str, Any] = {"implied_out": True, "fee_mult": 1.0}

_VERTICAL = re.compile(r"^CMB_([A-Z0-9]+)_V(\d+(?:\.\d+)?)_(\d+(?:\.\d+)?)$")
_PAIR = re.compile(r"^CMB_([A-Z0-9]+)_([A-Z0-9]+)$")
_ENTRY_KEYS = frozenset({"symbol", "legs", "price_offset", "tick", "expiry_day",
                         "name"})


# ════════════════════════════════════════════════════════════════════════════
# Names and scenario entries
# ════════════════════════════════════════════════════════════════════════════

def is_combo_symbol(symbol: Any) -> bool:
    """A string starting with ``CMB_``."""
    return isinstance(symbol, str) and symbol.startswith(PREFIX)


def is_combo(spec: Any) -> bool:
    """True for a combo InstrumentSpec."""
    return getattr(spec, "asset_class", None) == "combo"


def _num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def parse_legs(raw: Any, where: str = "combo") -> list[tuple[str, Any]]:
    """Legs as ``[(symbol, ratio)]`` from ``[[sym, ratio], …]`` or
    ``[{"symbol", "ratio"}, …]``. A ratio is a non-zero integer, or the
    string ``"dv01"`` on the FIRST leg of a two-leg rates combo. Raises
    ValueError naming the problem."""
    if not isinstance(raw, (list, tuple)) or len(raw) < 2:
        raise ValueError(f"{where}: legs must be a list of at least two legs")
    out: list[tuple[str, Any]] = []
    for i, leg in enumerate(raw):
        if isinstance(leg, dict):
            sym, ratio = leg.get("symbol"), leg.get("ratio")
        elif isinstance(leg, (list, tuple)) and len(leg) == 2:
            sym, ratio = leg
        else:
            raise ValueError(f"{where}: leg {i} must be [symbol, ratio] or "
                             f"{{symbol, ratio}}")
        if not isinstance(sym, str) or not sym or is_combo_symbol(sym):
            raise ValueError(f"{where}: leg {i} symbol must be an outright symbol")
        if ratio == DV01_RATIO:
            if i != 0 or len(raw) != 2:
                raise ValueError(f"{where}: a 'dv01' ratio is allowed only on the "
                                 f"first leg of a two-leg combo")
        elif not (_num(ratio) and float(ratio) == int(ratio) and int(ratio) != 0):
            raise ValueError(f"{where}: leg {i} ratio must be a non-zero integer")
        else:
            ratio = int(ratio)
        out.append((sym, ratio))
    if len({s for s, _ in out}) != len(out):
        raise ValueError(f"{where}: a symbol appears in two legs")
    return out


def default_entry(name: str) -> dict[str, Any] | None:
    """The §27.4 default definition named by `name`, or None.

    ``CMB_<UND>_V<K1>_<K2>`` → a call vertical (expiry resolved at listing);
    ``CMB_UST2Y_UST10Y`` (any two ``UST`` names) → a DV01-neutral curve
    spread; any other ``CMB_<A>_<B>`` → ``+1 A, −1 B`` (offset and tick from
    the legs' class at listing).
    """
    if not is_combo_symbol(name):
        return None
    m = _VERTICAL.match(name)
    if m:
        und, k1, k2 = m.group(1), float(m.group(2)), float(m.group(3))
        if k1 == k2:
            return None
        return {"symbol": name, "kind": "vertical", "underlying": und,
                "strikes": [k1, k2]}
    m = _PAIR.match(name)
    if m:
        a, b = m.group(1), m.group(2)
        if a == b:
            return None
        if a.startswith("UST") and b.startswith("UST"):
            return {"symbol": name, "kind": "curve", "legs": [[a, DV01_RATIO], [b, -1]]}
        return {"symbol": name, "kind": "pair", "legs": [[a, 1], [b, -1]]}
    return None


def normalise_entry(entry: Any, where: str = "combos") -> dict[str, Any]:
    """One `combos` entry (a name or a dict) as a definition dict:
    ``{symbol, kind, legs?, underlying?, strikes?, expiry_day?,
    price_offset?, tick?}``. Raises ValueError naming the problem."""
    if isinstance(entry, str):
        d = default_entry(entry)
        if d is None:
            raise ValueError(f"{where}: {entry!r} is not a default combo name "
                             f"(CMB_<A>_<B> or CMB_<UND>_V<K1>_<K2>) — give its legs")
        return d
    if not isinstance(entry, dict):
        raise ValueError(f"{where}: each entry is a combo name or an object")
    unknown = set(entry) - _ENTRY_KEYS
    if unknown:
        raise ValueError(f"{where}: unknown combo keys {sorted(unknown)}")
    sym = entry.get("symbol")
    if not is_combo_symbol(sym):
        raise ValueError(f"{where}: symbol must start with {PREFIX!r}")
    if entry.get("legs") is None:
        d = default_entry(sym)
        if d is None:
            raise ValueError(f"{where}: {sym}: legs required (not a default name)")
    else:
        d = {"symbol": sym, "kind": "custom",
             "legs": [list(x) for x in parse_legs(entry["legs"], f"{where}: {sym}")]}
    for key in ("price_offset", "tick"):
        if entry.get(key) is not None:
            if not _num(entry[key]) or not float(entry[key]) > 0:
                raise ValueError(f"{where}: {sym}: {key} must be > 0")
            d[key] = float(entry[key])
    if entry.get("expiry_day") is not None:
        e = entry["expiry_day"]
        if not _num(e) or int(e) != e or int(e) < 0:
            raise ValueError(f"{where}: {sym}: expiry_day must be an integer >= 0")
        d["expiry_day"] = int(e)
    if entry.get("name") is not None:
        d["name"] = str(entry["name"])
    return d


def validate_block(raw: Any, where: str = "scenario") -> list[dict[str, Any]]:
    """The scenario's `combos` list, normalised. Raises ValueError."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{where}: combos must be a list")
    out = [normalise_entry(e, f"{where}: combos[{i}]") for i, e in enumerate(raw)]
    syms = [d["symbol"] for d in out]
    if len(set(syms)) != len(syms):
        raise ValueError(f"{where}: combos lists a symbol twice")
    return out


def validate_config(raw: Any, where: str = "scenario") -> dict[str, Any] | None:
    """The `combos_config` block with defaults filled (None when absent)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: combos_config must be an object")
    unknown = set(raw) - set(CONFIG_DEFAULTS)
    if unknown:
        raise ValueError(f"{where}: unknown combos_config keys {sorted(unknown)}")
    cfg = dict(CONFIG_DEFAULTS)
    if "implied_out" in raw:
        if not isinstance(raw["implied_out"], bool):
            raise ValueError(f"{where}: combos_config.implied_out must be true/false")
        cfg["implied_out"] = raw["implied_out"]
    if "fee_mult" in raw:
        if not _num(raw["fee_mult"]) or float(raw["fee_mult"]) < 0:
            raise ValueError(f"{where}: combos_config.fee_mult must be >= 0")
        cfg["fee_mult"] = float(raw["fee_mult"])
    return cfg


def config_of(raw: Any) -> dict[str, Any]:
    """`combos_config` with defaults (an invalid or absent block → defaults)."""
    try:
        return validate_config(raw) or dict(CONFIG_DEFAULTS)
    except ValueError:
        return dict(CONFIG_DEFAULTS)


def validate_params(spec: Any) -> None:
    """Raise ValueError if a combo spec is inconsistent (spec.validate hook)."""
    p = spec.params
    legs = p.get("legs")
    if not isinstance(legs, list) or len(legs) < 2:
        raise ValueError(f"{spec.symbol}: a combo needs at least two legs")
    for leg in legs:
        if not isinstance(leg, dict) or not leg.get("symbol"):
            raise ValueError(f"{spec.symbol}: each leg is {{symbol, ratio}}")
        r = leg.get("ratio")
        if not (_num(r) and int(r) == r and int(r) != 0):
            raise ValueError(f"{spec.symbol}: leg ratios are non-zero integers")
    if not (_num(p.get("price_offset")) and float(p["price_offset"]) > 0):
        raise ValueError(f"{spec.symbol}: price_offset must be > 0")


# ════════════════════════════════════════════════════════════════════════════
# Prices
# ════════════════════════════════════════════════════════════════════════════

def to_book(net: float, offset: float) -> float:
    """Net price → the combo book's shifted price."""
    return round(float(net) + float(offset), 10)


def from_book(price: float, offset: float) -> float:
    """The combo book's shifted price → net price (rounded to 1e-8)."""
    return round(float(price) - float(offset), 8)


def net_price(legs: Sequence[tuple[str, int]], prices: Mapping[str, float]) -> float:
    """``Σ ratio × price`` (None-safe: a missing price counts as 0)."""
    return round(sum(int(r) * float(prices.get(s) or 0.0) for s, r in legs), 10)


def snap(price: float, tick: float) -> float:
    """Round `price` to the nearest multiple of `tick` (half up)."""
    if tick <= 0:
        return float(price)
    return round(math.floor(float(price) / tick + 0.5) * tick, 10)


def leg_prices(legs: Sequence[tuple[str, int]], net: float,
               marks: Mapping[str, float],
               ticks: Mapping[str, float]) -> dict[str, float]:
    """Leg prices of a combo-vs-combo fill at `net` (§27.4 rule 4).

    Legs 1..n−1 at their venue marks rounded to their ticks; the LAST leg at
    the price that makes ``Σ ratio × price = net`` exactly — it may be off its
    tick grid (exactness of the net is preferred to on-tick leg prices).
    """
    out: dict[str, float] = {}
    acc = 0.0
    for sym, r in legs[:-1]:
        p = snap(float(marks.get(sym) or 0.0), float(ticks.get(sym) or 0.0))
        out[sym] = p
        acc += int(r) * p
    last, r_last = legs[-1]
    out[last] = round((float(net) - acc) / int(r_last), 8)
    return out


def leg_side(combo_side: str, ratio: int) -> str:
    """The side a leg trades for a combo order on `combo_side`."""
    buy = (combo_side == "buy") == (int(ratio) > 0)
    return "buy" if buy else "sell"


def leg_orders(legs: Sequence[tuple[str, int]], side: str,
               qty: int) -> list[tuple[str, str, int]]:
    """``[(symbol, side, quantity)]`` a combo order of `qty` on `side` trades."""
    return [(s, leg_side(side, r), abs(int(r)) * int(qty)) for s, r in legs]


def walk(levels: Iterable[Sequence[float]], qty: int) -> tuple[float, float] | None:
    """Sweep `qty` through price levels ``[[price, size], …]`` (best first).

    Returns ``(vwap, worst_price)`` when the levels hold `qty` in full, else
    None (implied-out is all or none)."""
    need = int(qty)
    cost = 0.0
    worst = None
    for px, size in levels:
        take = min(need, int(size))
        if take <= 0:
            continue
        cost += take * float(px)
        worst = float(px)
        need -= take
        if need == 0:
            return cost / int(qty), worst
    return None


def implied_net(legs: Sequence[tuple[str, int]], side: str, qty: int,
                books: Mapping[str, dict[str, list]]) -> dict[str, Any] | None:
    """The achievable net of a `side` combo of `qty` against the outright
    books (§27.4 rule 2): each leg's opposite side swept for |ratio| × qty.

    `books`: symbol → {"bids": [[px, size], …], "asks": [[px, size], …]}
    (best first, the sender's own orders already removed). Returns
    ``{"net", "legs": [(symbol, side, qty, vwap, worst)]}`` when every leg
    fills in full, else None. The net is ``Σ ratio × vwap``.
    """
    out = []
    net = 0.0
    for sym, r in legs:
        lside = leg_side(side, r)
        lq = abs(int(r)) * int(qty)
        book = books.get(sym) or {}
        levels = book.get("asks" if lside == "buy" else "bids") or []
        got = walk(levels, lq)
        if got is None:
            return None
        vwap, worst = got
        net += int(r) * vwap
        out.append((sym, lside, lq, vwap, worst))
    return {"net": round(net, 10), "legs": out}


def within_limit(side: str, net: float, limit: float | None) -> bool:
    """A buy fills at a net ≤ its limit, a sell at ≥ (None = market)."""
    if limit is None:
        return True
    eps = 1e-9
    return net <= limit + eps if side == "buy" else net >= limit - eps


# ════════════════════════════════════════════════════════════════════════════
# Margin credit (§27.4)
# ════════════════════════════════════════════════════════════════════════════

def spread_credit(legs: Iterable[tuple[str, int, float]],
                  credit: float = SPREAD_CREDIT) -> float:
    """Margin credit on opposite positions in two months of one root.

    `legs`: ``(root, signed qty, requirement per contract)`` for each
    pct_of_notional futures position. Longs and shorts of the same root are
    paired contract by contract (in the order given); each pair returns
    `credit` × the smaller leg's per-contract requirement.

    Worked example (§27.4): one CL1 (5,609.60) against one CL2 (5,644.00):
    11,253.60 − 0.75 × 5,609.60 = 7,046.40.
    """
    by_root: dict[str, tuple[list[list[float]], list[list[float]]]] = {}
    for root, qty, per in legs:
        if not qty or per <= 0:
            continue
        longs, shorts = by_root.setdefault(str(root), ([], []))
        (longs if qty > 0 else shorts).append([abs(int(qty)), float(per)])
    total = 0.0
    for longs, shorts in by_root.values():
        i = j = 0
        while i < len(longs) and j < len(shorts):
            n = min(longs[i][0], shorts[j][0])
            total += n * credit * min(longs[i][1], shorts[j][1])
            longs[i][0] -= n
            shorts[j][0] -= n
            if longs[i][0] == 0:
                i += 1
            if shorts[j][0] == 0:
                j += 1
    return total


def futures_root(spec: Any) -> str:
    """The root a futures month belongs to (M9 params["root"], else its
    underlying)."""
    return str(spec.params.get("root") or spec.underlying or spec.symbol)
