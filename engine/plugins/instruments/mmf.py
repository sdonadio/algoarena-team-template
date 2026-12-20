"""
plugins/instruments/mmf.py — the house money-market fund (M24,
docs/MULTI_ASSET_IMPLEMENTATION.md §24.6). Pure math and the spec; the venue
side (the fund account, strikes through M22's primary-market endpoint, the
dividend, break-the-buck, fees and gates, the house investors) is
exchange/mmf.py.

`MMF` is asset class ``fund``, NOT listed: no book, never CLOB-tradeable.
Shares exist only through a PrimaryOrder (product "MMF", actions
``subscribe {amount}`` / ``redeem_cash {amount}``), struck at the next
MMF_STRIKE_TICKS (20) boundary, open to every seat.

    stable NAV       = 1.0000 (amortised cost): subscriptions/redemptions at 1.00
    dividend (daily) = (income − ER × AUM / 252) / shares       paid as new shares (ER 0.20%)
    shadow NAV       = Σ market value of holdings / shares
    WLA              = (repo ≤ 5 days + T-bills ≤ 5 days + cash) / AUM
    break the buck   : shadow NAV < 0.9950 → BREAK_THE_BUCK; NAV floats at the shadow (4 dp)
    regime "2014"    : WLA < 30% ⇒ a 1% liquidity fee on redemptions (+ an optional
                       gate of up to gate_days days)
    regime "2023"    : no gates; a mandatory 1% fee when a day's net redemptions
                       exceed 5% of AUM

The §24.6 worked example is the test oracle (tests/test_mmf.py): 100M shares,
repo 50.0M + bills 47.0M + CP 3.0M; CORP_D defaults at 0.40 ⇒ CP 1.2M and
the shadow NAV 0.9820; had 30M left at 1.00 just before, the stayers'
shadow NAV is 0.974286.
"""

from __future__ import annotations

from typing import Any

from plugins.instruments.spec import InstrumentSpec

GATE = "funding_enabled"
SYMBOL = "MMF"
PRODUCT = "MMF"
STABLE_NAV = 1.0
BREAK_LEVEL = 0.9950
EXPENSE_RATIO = 0.0020
WLA_DAYS = 5
WLA_MIN = 0.30
LIQUIDITY_FEE = 0.01
NET_REDEMPTION_FEE_TRIGGER = 0.05      # regime 2023
GATE_DAYS = 2
TARGET_WEIGHTS: dict[str, float] = {"repo": 0.50, "bills": 0.40, "cp": 0.10}
HOUSE_AUM = 200_000_000.0
INVESTORS = 8
TRIGGER_RANGE = (0.9960, 0.9990)
INVESTOR_REDEEM_FRAC = 0.50
PB_HAIRCUT_STABLE = 0.02               # §24.8 (rank 1)
PB_HAIRCUT_BROKEN = 0.10
RISK_WEIGHT = 0.20
REGIMES = ("2014", "2023")
ACTIONS = ("subscribe", "redeem_cash")

#: Keys of funding.mmf.
BLOCK_KEYS: frozenset[str] = frozenset({
    "house_aum", "regime", "gate", "gate_days", "investors", "expense_ratio",
    "strike_ticks", "trigger_range", "weights", "redeem_frac"})

#: symbol → instrument value per share for Portfolio.net_worth (the venue's
#: engine writes it every tick; 1.0 while the buck holds).
NAV: dict[str, float] = {}


def mmf_spec() -> InstrumentSpec:
    """The fund's spec (registered unlisted: no book)."""
    return InstrumentSpec(
        SYMBOL, "Arena Government & Prime Money Fund", "fund", currency="USD",
        multiplier=1.0, tick_size=0.0001, lot_size=1, settlement="cash_t0",
        margin_model="none",
        params={"listed": False, "gate": GATE, "stable_nav": STABLE_NAV,
                "expense_ratio": EXPENSE_RATIO})


def handles(spec: InstrumentSpec | None) -> bool:
    """True for a fund spec."""
    return spec is not None and spec.asset_class == "fund"


def validate_params(spec: InstrumentSpec) -> None:
    """Raise ValueError if a fund spec cannot be registered: unlisted, cash
    settled, multiplier 1."""
    if spec.params.get("listed", False):
        raise ValueError(f"{spec.symbol}: a fund is never listed (no book)")
    if spec.settlement != "cash_t0":
        raise ValueError(f"{spec.symbol}: fund shares settle in cash at the strike")
    if spec.multiplier != 1.0:
        raise ValueError(f"{spec.symbol}: a fund share has multiplier 1")


def position_value(spec: InstrumentSpec, qty: int, avg_cost: float, mark: float) -> float:
    """qty × NAV (stable 1.00, or the floating NAV once broken)."""
    return float(qty) * float(NAV.get(spec.symbol, STABLE_NAV))


def fill_cash(spec: InstrumentSpec, price: float, qty: int, market: Any = None) -> float:
    """Never on the CLOB; shares change hands at the strike (exchange/mmf.py)."""
    return float(qty) * float(price)


# ---------------------------------------------------------------------------
# NAV, dividend, WLA
# ---------------------------------------------------------------------------

def shadow_nav(assets_value: float, shares: float) -> float:
    """Σ market value of the holdings / shares (1.0 for an empty fund)."""
    return float(assets_value) / float(shares) if shares > 0 else STABLE_NAV


def published_nav(shadow: float, broken: bool) -> float:
    """1.0000 while the buck holds; the shadow NAV to 4 dp once broken."""
    return round(float(shadow), 4) if broken else STABLE_NAV


def breaks(shadow: float, level: float = BREAK_LEVEL) -> bool:
    """True when the shadow NAV is below the break level."""
    return float(shadow) < float(level)


def dividend_shares(income: float, aum: float, nav: float = STABLE_NAV,
                    expense_ratio: float = EXPENSE_RATIO, days: int = 1) -> float:
    """New shares paid as the day's dividend: (income − ER × AUM × days/252) /
    NAV, never negative (a stable-NAV fund does not claw back shares — a loss
    shows in the shadow NAV instead)."""
    net = float(income) - float(expense_ratio) * float(aum) * days / 252.0
    return max(0.0, net / float(nav)) if nav > 0 else 0.0


def expense(aum: float, expense_ratio: float = EXPENSE_RATIO, days: int = 1) -> float:
    """The day's expense: ER × AUM / 252."""
    return float(expense_ratio) * float(aum) * days / 252.0


def wla(repo_short: float, bills_short: float, cash: float, aum: float) -> float:
    """Weekly liquid assets / AUM (1.0 for an empty fund)."""
    return (float(repo_short) + float(bills_short) + max(0.0, float(cash))) / float(aum) \
        if aum > 0 else 1.0


# ---------------------------------------------------------------------------
# Liquidity fees and gates
# ---------------------------------------------------------------------------

def liquidity_fee(regime: str, wla_frac: float, day_net_redemptions: float,
                  aum_start_of_day: float) -> float:
    """The fee fraction on a redemption under `regime` (§24.6)."""
    if regime == "2023":
        if aum_start_of_day > 0 and day_net_redemptions > NET_REDEMPTION_FEE_TRIGGER \
                * float(aum_start_of_day):
            return LIQUIDITY_FEE
        return 0.0
    return LIQUIDITY_FEE if float(wla_frac) < WLA_MIN else 0.0


def gate_allowed(regime: str, gate_on: bool) -> bool:
    """Only the 2014 regime may gate, and only when the scenario asks for it."""
    return regime == "2014" and bool(gate_on)


# ---------------------------------------------------------------------------
# Redemptions and the run
# ---------------------------------------------------------------------------

def funding_plan(amount: float, cash: float, bills: list[tuple[str, float]],
                 cp: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """How a redemption of `amount` is met (§24.6 order): cash (incl. the
    repo that matured), then T-bills, then CP — `bills` / `cp` are (symbol,
    value available) in sale order. Returns [(source, value)]; "cash" first."""
    out: list[tuple[str, float]] = []
    left = float(amount)
    take = min(left, max(0.0, float(cash)))
    if take > 0:
        out.append(("cash", take))
        left -= take
    for sym, avail in list(bills) + list(cp):
        if left <= 1e-9:
            break
        take = min(left, max(0.0, float(avail)))
        if take > 0:
            out.append((sym, take))
            left -= take
    return out


def investor_triggers(n: int = INVESTORS, lo: float = TRIGGER_RANGE[0],
                      hi: float = TRIGGER_RANGE[1]) -> list[float]:
    """n triggers spread evenly over [lo, hi], highest first (the first to run)."""
    if n <= 1:
        return [float(hi)]
    step = (float(hi) - float(lo)) / (n - 1)
    return [round(float(hi) - i * step, 6) for i in range(n)]


def validate_block(raw: Any, where: str) -> dict[str, Any]:
    """Validate funding.mmf."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: funding.mmf must be an object")
    bad = sorted(set(raw) - BLOCK_KEYS)
    if bad:
        raise ValueError(f"{where}: unknown funding.mmf key(s) {bad} — use "
                         f"{', '.join(sorted(BLOCK_KEYS))}")
    if raw.get("regime", "2014") not in REGIMES:
        raise ValueError(f"{where}: funding.mmf.regime must be one of {REGIMES}")
    try:
        if raw.get("house_aum") is not None and float(raw["house_aum"]) < 0:
            raise ValueError(f"{where}: funding.mmf.house_aum must be >= 0")
        if raw.get("investors") is not None and int(raw["investors"]) < 0:
            raise ValueError(f"{where}: funding.mmf.investors must be >= 0")
        if raw.get("gate_days") is not None and int(raw["gate_days"]) < 0:
            raise ValueError(f"{where}: funding.mmf.gate_days must be >= 0")
        if raw.get("strike_ticks") is not None and int(raw["strike_ticks"]) < 1:
            raise ValueError(f"{where}: funding.mmf.strike_ticks must be >= 1")
        tr = raw.get("trigger_range")
        if tr is not None and not (float(tr[0]) < float(tr[1]) <= 1.0):
            raise ValueError(f"{where}: funding.mmf.trigger_range must be [lo, hi] <= 1")
        w = raw.get("weights")
        if w is not None:
            if set(w) != set(TARGET_WEIGHTS) or abs(sum(float(v) for v in w.values()) - 1) > 1e-9:
                raise ValueError(f"{where}: funding.mmf.weights must be repo/bills/cp "
                                 f"summing to 1")
    except (TypeError, ValueError, IndexError) as exc:
        if isinstance(exc, ValueError) and str(exc).startswith(where):
            raise
        raise ValueError(f"{where}: malformed funding.mmf ({exc})") from None
    return raw
