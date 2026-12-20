"""
exchange/headlines.py — the finale's news tape: a seeded headline generator.

The week-10 finale (teacher/season/week10.json, "headlines") prints a stream
of FICTIONAL wire headlines on the arena's large caps. Each headline carries a
hidden TONE — positive, negative or neutral — and `delay` ticks after it is
printed the venue's fair value moves the tone's way (most of the time; see
exchange/calendar.py `expand_headline_series`). The tone never goes on the
wire: students score the text with a sentiment model of their choice and
trade before the move. The tone is taped teacher-only (aux "news_label").

This module is pure: the template bank, the placeholder fillers and a
deterministic generator. No I/O, no global RNG — every draw comes from the
`random.Random` the caller passes in, so a seed fixes the whole tape.

    generate(n, seed) -> [{"id", "symbol", "headline", "source", "tone"}, ...]

is what scripts/make_headline_practice_set.py writes for students (with a
DIFFERENT seed from the graded box's HEADLINE_SEED) so they can measure their
model's accuracy on the same bank before the block.

The bank
--------
At least 60 templates per tone. Most positive/negative templates carry plain
financial-sentiment words (beats, raises, upgrade / misses, cuts, probe), so a
Loughran-McDonald-style word list reads them; a minority are HARD on purpose:

* negations and double negatives ("fails to miss", "no longer expects delays")
* "narrows loss", "short interest falls" — negative words, positive news
* mixed prints ("beats on revenue, misses on margin, cuts guidance")
* "short interest spikes", analyst up/downgrades, legal/regulatory, product,
  macro links through a customer or supplier
* neutrals that sound like news but carry no direction ("to report results
  Thursday", "names new CFO", "sets record date for dividend")

`self_check()` reports the share of templates (and of generated headlines) a
simple lexicon gets right — the learnability check uses it to make sure the
bank is neither trivial nor impossible.

Every headline is fiction written for the course; none is a claim about a
real company.
"""

from __future__ import annotations

import random
import re
from typing import Any, Iterable

POSITIVE = "positive"
NEGATIVE = "negative"
NEUTRAL = "neutral"
TONES = (POSITIVE, NEGATIVE, NEUTRAL)
TONE_SIGN = {POSITIVE: 1, NEGATIVE: -1, NEUTRAL: 0}

# The arena's large caps (plugins/securities/defaults.py ids and names; a test
# keeps the two in step). The short name is what a wire headline would use.
COMPANIES: dict[str, tuple[str, str]] = {
    "AAPL": ("Apple Inc.", "Apple"),
    "MSFT": ("Microsoft Corp.", "Microsoft"),
    "NVDA": ("NVIDIA Corp.", "NVIDIA"),
    "TSLA": ("Tesla Inc.", "Tesla"),
    "AMZN": ("Amazon.com Inc.", "Amazon"),
    "GOOGL": ("Alphabet Inc.", "Alphabet"),
    "META": ("Meta Platforms Inc.", "Meta"),
    "NFLX": ("Netflix Inc.", "Netflix"),
    "AMD": ("Advanced Micro Devices", "AMD"),
    "INTC": ("Intel Corp.", "Intel"),
}
DEFAULT_UNIVERSE = ("AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "META",
                    "NFLX", "AMD")

# Fake wires and fake brokers — none is a real outlet or bank.
SOURCES = ("ArenaWire", "MarketDesk", "Lakeshore Newswire", "Loop Street Journal",
           "Midway Financial Times", "The Arena Tape", "Wacker Drive Wire",
           "Prairie Markets Daily")
BROKERS = ("Halsted Securities", "Lakeshore Capital", "Wabash Partners",
           "Monroe & Dearborn", "Kinzie Research", "Ashland Equity Research",
           "Canal Street Advisors", "Clybourn Brothers")
PRODUCTS = ("flagship device", "cloud platform", "AI accelerator",
            "subscription bundle", "data-center chip", "streaming tier",
            "autonomy software", "ad platform", "enterprise suite",
            "consumer app")
REGIONS = ("Europe", "China", "India", "Japan", "Brazil", "the US",
           "Southeast Asia", "Canada")
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
ROLES = ("CFO", "chief operating officer", "general counsel",
         "head of investor relations", "chief technology officer",
         "chief marketing officer", "board chair")
CITIES = ("Austin", "Dublin", "Singapore", "Toronto", "Munich", "Chicago",
          "Seattle", "Tel Aviv")

# ---------------------------------------------------------------------------
# The template bank
# ---------------------------------------------------------------------------
# Placeholders: {co} short company name, {tk} ticker, {peer} another
# company's short name, {broker}, {product}, {region}, {day}, {role}, {city},
# {q} quarter, {yr} year, {pct} 2–15%, {spct} 0.5–3%, {eps} dollars per share,
# {bn} billions, {pt} price target, {n} small count, {bps} basis points.

TEMPLATES: dict[str, tuple[str, ...]] = {
    POSITIVE: (
        # earnings and guidance — plain
        "{co} beats {q} estimates as revenue jumps {pct}",
        "{co} {q} EPS of ${eps} tops consensus by {spct}",
        "{tk} raises full-year guidance after strong {q}",
        "{co} posts record quarterly revenue of ${bn} billion",
        "{co} lifts {yr} outlook on robust demand",
        "{tk} margins improve for a third straight quarter, beat forecasts",
        "{co} reports profit above expectations; shares rise after hours",
        "{co} raises dividend {pct} and boosts buyback by ${bn} billion",
        "{tk} earnings surge {pct} on strong {product} sales",
        "{co} guidance tops Street view as orders accelerate",
        "{co} free cash flow climbs to a record ${bn} billion",
        "{tk} revenue growth accelerates to {pct}, above estimates",
        "{co} announces ${bn} billion buyback, its largest ever",
        "{co} declares special dividend of ${eps} per share",
        "{co} subscriber gains exceed forecasts by a wide margin",
        "{tk} delivers upbeat forecast as {product} demand improves",
        # analysts
        "{broker} upgrades {tk} to buy, sees {pct} upside",
        "{broker} raises {co} price target to ${pt}, reiterates outperform",
        "{tk} upgraded to overweight at {broker} on margin improvement",
        "{broker} lifts {co} estimates after strong channel checks",
        "{co} added to {broker} top-picks list for {yr}, upgraded to outperform",
        # product, deals, approvals
        "{co} wins ${bn} billion multi-year cloud contract",
        "{co} secures regulatory approval for {product} in {region}",
        "{co} {product} launch draws record preorders",
        "{tk} shares jump as {co} unveils new {product}",
        "{co} wins landmark supply deal with {peer}",
        "{co} wins approval to expand {product} across {region}",
        "{co} expands partnership with {peer}; analysts see revenue boost",
        "{co} gains market share in {region} for {n} straight quarters",
        "{tk} rallies after {co} confirms {product} ships early",
        "{co} restores full production ahead of schedule",
        "{co} recovers lost ground as {product} sales rebound strongly",
        # legal / regulatory — resolved in its favour
        "{co} wins patent dispute; court clears {product}",
        "Regulators close {co} probe with no action",
        "{co} wins appeal; court overturns fine",
        "{tk} settles litigation for less than reserved, lifts profit view",
        # macro links
        "{peer} raises capex plan; {co} seen as top supplier winner",
        "{co} gains as {peer} picks it for {yr} {product} rollout",
        "Strong {region} demand data lifts {co} sales outlook",
        "{co} to benefit from new {region} trade deal, upgrades follow",
        # numbers-heavy
        "{co} {q} beat: revenue ${bn}B vs ${bn2}B expected, EPS ${eps} vs ${eps2}",
        "{tk} gross margin improves {bps} bps to a record",
        "{co} operating income rises {pct}, beating every estimate",
        "{co} cash pile grows to ${bn} billion; raises payout",
        "{tk} order backlog hits record ${bn} billion",
        "{co} lifts long-term margin target at investor day",
        "{co} doubles {product} capacity on strong demand",
        "{co} beats on both revenue and earnings, raises guidance",
        "{tk} jumps on surprise profit and upbeat forecast",
        "{co} sees {yr} sales growth well above consensus",
        "{co} posts record {q}, strongest in its history",
        "{tk} wins key government contract worth ${bn} billion",
        "{co} {product} tops sales charts in {region}",
        "Insiders buy {co} shares; CEO boosts stake",
        "{co} returns to growth, beating estimates",
        "{tk} profit doubles as costs fall and sales rise",
        # HARD positives (negations, negative words that mean good news)
        "{co} fails to miss estimates for the {nth} straight quarter",
        "{co} narrows loss sharply, ahead of forecasts",
        "{tk} short interest falls to a {n}-year low",
        "{co} says it no longer expects delays for {product}",
        "{co} reports no material impact from {region} disruption",
        "{co} avoids layoffs, reaffirms hiring plan",
        "{tk} credit outlook revised from negative to stable",
        "{co} loss smaller than feared as cost cuts take hold",
        "Fears of slowing {co} demand prove unfounded as sales grow",
        "{co} ends investigation overhang with clean audit",
    ),
    NEGATIVE: (
        # earnings and guidance — plain
        "{co} misses {q} estimates as revenue falls {pct}",
        "{co} {q} EPS of ${eps} misses consensus by {spct}",
        "{tk} cuts full-year guidance after weak {q}",
        "{co} warns of lower {yr} sales on slowing demand",
        "{co} posts surprise loss; shares fall after hours",
        "{tk} margins shrink for a third straight quarter",
        "{co} slashes dividend {pct}, warns on cash",
        "{co} suspends share repurchases as cash burn widens",
        "{tk} revenue declines {pct}, below estimates",
        "{co} guidance falls short of Street view as orders slow",
        "{co} free cash flow drops to a {n}-year low",
        "{co} subscriber numbers decline for the first time",
        "{tk} issues cautious forecast as {product} demand weakens",
        "{co} lowers outlook, citing weaker {region} demand",
        "{co} takes ${bn} billion impairment charge",
        # analysts
        "{broker} downgrades {tk} to sell, sees {pct} downside",
        "{broker} cuts {co} price target to ${pt}, flags margin concerns",
        "{tk} downgraded to underweight at {broker} on weak demand",
        "{broker} lowers {co} estimates after weak channel checks",
        "{co} removed from {broker} top-picks list, rating cut",
        # product, deals, regulation
        "{co} recalls {product} over safety concerns",
        "{co} delays {product} launch to {yr}",
        "Regulators open investigation into {co} {product}",
        "{co} fined ${bn} billion for antitrust breach in {region}",
        "{tk} hit with class-action lawsuit over disclosures",
        "{co} loses ${bn} billion contract to {peer}; shares fall",
        "{co} production halted at {city} plant after fire",
        "{tk} slides as {peer} drops it as supplier",
        "{co} faces export ban in {region}, warns sales at risk",
        "{co} suffers data breach affecting {n} million users",
        "{co} plunges after court blocks {product}",
        "{co} chief executive resigns abruptly amid probe",
        "{co} announces layoffs of {n},000 as sales fall",
        "{co} auditor flags doubts and concerns over revenue recognition",
        "{tk} credit rating cut to junk",
        # macro links
        "{peer} cuts capex plan; {co} seen losing orders",
        "Weak {region} demand data hits {co} sales outlook",
        "{co} margins fall as new tariffs in {region} bite",
        "{peer} warns on demand, dragging {co} lower",
        # numbers-heavy
        "{co} {q}: revenue ${bn}B vs ${bn2}B expected, EPS ${eps} misses",
        "{tk} gross margin contracts {bps} bps, below forecasts",
        "{co} operating income drops {pct}, missing every estimate",
        "{co} cash burn widens to ${bn} billion",
        "{tk} order backlog shrinks for {n} straight quarters",
        "{co} cuts long-term margin target at investor day",
        "{co} reports wider loss as costs rise",
        "{tk} tumbles on profit warning",
        "{co} sees {yr} sales well below consensus",
        "{co} posts weakest {q} in a decade as sales drop",
        "{tk} loses key government contract worth ${bn} billion, shares slide",
        "{co} {product} sales collapse in {region}",
        "Insiders sell {co} shares; CEO cuts stake",
        "{co} sinks to lowest level in {n} years",
        "{tk} earnings fall by half on weak sales",
        "{co} delays earnings report, cites accounting review",
        # HARD negatives (mixed prints, words that sound good, negations)
        "{co} beats on revenue, misses on margin, cuts guidance",
        "{tk} short interest spikes to a record",
        "{co} tops sales estimates but profit warning overshadows",
        "{co} record revenue not enough as guidance disappoints",
        "{co} says recovery will take longer than expected",
        "{tk} no longer expects to hit {yr} growth target",
        "{co} fails to win approval for {product} in {region}",
        "{co} growth stalls; no improvement seen before {yr}",
        "{co} pulls guidance, citing uncertainty",
        "{co} raises prices again as unit sales slump",
    ),
    NEUTRAL: (
        "{co} to report {q} results on {day}",
        "{co} names new {role}",
        "{co} annual meeting set for {day}",
        "{co} sets record date for quarterly dividend",
        "{tk} to present at {broker} technology conference",
        "{co} to hold investor day in {city} next month",
        "{co} files routine quarterly report with regulators",
        "{co} board declares regular quarterly dividend, unchanged",
        "{co} completes previously announced debt refinancing",
        "{co} opens new office in {city}",
        "{co} reaffirms {yr} guidance, in line with prior view",
        "{tk} added to sector index in scheduled rebalance",
        "{co} reports {q} results in line with estimates",
        "{broker} initiates coverage of {tk} at neutral",
        "{broker} reiterates hold on {co}, target unchanged at ${pt}",
        "{co} to change ticker display on exchange website",
        "{co} schedules {q} earnings call for {day} after close",
        "{co} appoints {n} new independent directors",
        "{co} confirms date of annual shareholder letter",
        "{co} to webcast keynote on {day}",
        "{co} publishes annual sustainability report",
        "{co} {role} to speak at industry panel in {city}",
        "{tk} options volume in line with average",
        "{co} shares unchanged in pre-market trading",
        "{co} renews lease on {city} headquarters",
        "{co} updates privacy policy for {region} users",
        "{co} and {peer} to attend the same trade show",
        "{co} to move {region} support center to {city}",
        "{co} releases minor update to {product}",
        "{co} reorganizes reporting segments; totals unchanged",
        "{co} lists notes on {region} exchange, no new debt",
        "{co} to split annual meeting into two sessions",
        "{tk}: {n} analysts to watch {product} demo on {day}",
        "{co} names {city} as host of developer conference",
        "{co} reiterates capital-return policy, no change",
        "{co} {role} retires as planned; successor named",
        "{co} sets {day} date for {q} conference call",
        "{co} marks {n} years since founding",
        "{co} to begin trading on additional venue",
        "{co} files proxy statement ahead of annual meeting",
        "{co} changes fiscal-year reporting calendar",
        "{co} says {product} pricing remains the same",
        "{co} maintains {yr} hiring plan as previously stated",
        "{co} to hold annual meeting virtually",
        "{tk} trading volume near its {n}-day average",
        "{co} board to meet on {day} as scheduled",
        "{co} launches new careers site",
        "{co} confirms {city} office relocation",
        "{co} to release {q} figures before the bell on {day}",
        "{co} statement: no comment on market speculation",
        "{co} names new head of {region} operations",
        "{co} schedules shareholder vote on routine items",
        "{co} {product} available in {n} more languages",
        "{co} restates segment names, no impact on results",
        "{co} awards annual employee stock grants",
        # HARD neutrals (sentiment words, no direction)
        "{co} to report results Thursday; analysts expect a beat and a miss in equal measure",
        "{co} dividend unchanged at ${eps}; record date set",
        "{co} says outlook neither higher nor lower than last quarter",
        "{tk} to be added to, and {peer} kept in, the benchmark index",
        "{co} confirms no change to guidance after investor meetings",
        "{broker} moves {tk} target to ${pt} from ${pt2}, keeps neutral",
        "{co} reports {q} revenue of ${bn}B, matching estimates exactly",
        "{co} lawsuit hearing postponed to {day}",
        "{co} {role} to step down at year-end; search under way",
    ),
}

_ORDINALS = ("second", "third", "fourth", "fifth", "sixth", "seventh")


def _fill(template: str, rng: random.Random, symbol: str,
          universe: Iterable[str]) -> str:
    """Fill every placeholder of one template from `rng`. Pure in rng."""
    _full, short = COMPANIES.get(symbol, (symbol, symbol))
    peers = [s for s in universe if s != symbol and s in COMPANIES] or \
        [s for s in COMPANIES if s != symbol]
    eps = rng.uniform(0.4, 6.0)
    bn = rng.uniform(1.0, 60.0)
    pt = rng.randint(40, 900)
    values: dict[str, Any] = {
        "co": short, "tk": symbol,
        "peer": COMPANIES[rng.choice(peers)][1],
        "broker": rng.choice(BROKERS), "product": rng.choice(PRODUCTS),
        "region": rng.choice(REGIONS), "day": rng.choice(DAYS),
        "role": rng.choice(ROLES), "city": rng.choice(CITIES),
        "q": f"Q{rng.randint(1, 4)}", "yr": str(rng.choice((2026, 2027, 2028))),
        "pct": f"{rng.uniform(2.0, 15.0):.1f}%",
        "spct": f"{rng.uniform(0.5, 3.0):.1f}%",
        "eps": f"{eps:.2f}", "eps2": f"{eps * rng.uniform(0.85, 0.97):.2f}",
        "bn": f"{bn:.1f}", "bn2": f"{bn * rng.uniform(0.9, 0.98):.1f}",
        "pt": str(pt), "pt2": str(max(10, pt + rng.choice((-1, 1)) * rng.randint(5, 30))),
        "n": str(rng.randint(2, 9)), "bps": str(rng.randint(40, 320)),
        "nth": rng.choice(_ORDINALS),
    }
    return template.format(**values)


def headline(rng: random.Random, tone: str, symbol: str,
             universe: Iterable[str] = DEFAULT_UNIVERSE) -> str:
    """One headline of `tone` about `symbol`, drawn from `rng`."""
    template = rng.choice(TEMPLATES[tone])
    return _fill(template, rng, symbol, universe)


def draw_tone(rng: random.Random, weights: dict[str, float] | None) -> str:
    """A tone from `weights` ({"positive": .4, "negative": .4, "neutral": .2})."""
    w = weights or {POSITIVE: 0.4, NEGATIVE: 0.4, NEUTRAL: 0.2}
    tones = [t for t in TONES if float(w.get(t, 0) or 0) > 0]
    if not tones:
        tones = list(TONES)
        return rng.choice(tones)
    total = sum(float(w[t]) for t in tones)
    x = rng.random() * total
    for t in tones:
        x -= float(w[t])
        if x < 0:
            return t
    return tones[-1]


def generate(n: int, seed: int | None,
             universe: Iterable[str] = DEFAULT_UNIVERSE,
             tone_weights: dict[str, float] | None = None) -> list[dict[str, Any]]:
    """`n` headlines with their tones, deterministic in `seed`.

    Returns [{"id", "symbol", "headline", "source", "tone"}, ...]. The same
    bank and the same draw order as the engine's tape, but NOT the same
    sequence: the engine salts its seed per venue and interleaves the move
    draws (see exchange/calendar.py).
    """
    rng = random.Random(seed)
    uni = [str(s) for s in universe]
    out = []
    for i in range(int(n)):
        tone = draw_tone(rng, tone_weights)
        sym = rng.choice(uni)
        out.append({"id": f"h{i + 1:05d}", "symbol": sym,
                    "headline": headline(rng, tone, sym, uni),
                    "source": rng.choice(SOURCES), "tone": tone})
    return out


# ---------------------------------------------------------------------------
# Self-check: how readable is the bank to a simple lexicon?
# ---------------------------------------------------------------------------
# The same short Loughran-McDonald-STYLE word lists the week-8 demo uses
# (course/systematic-trading/week8_demos/d8_news_sentiment.py), so "a simple
# lexicon" here means exactly what the students were shown.

LEX_POSITIVE = frozenset("""beat beats raise raises raised lifts lift boost boosts boosted gain gains
jump jumps surge surges rally rallies climb climbs record strong stronger robust solid
upgrade upgraded upgrades improve improves improving improved expansion expands growth
accelerates approval approves approved wins win won profit profitability doubles tops
exceeds exceed above higher favourable favorable upbeat rise rises rising recovers restores
buyback special dividend outperform confirmed secures""".split())
LEX_NEGATIVE = frozenset("""miss misses missed cut cuts cutting warn warns warning fall falls fell drop
drops slide slides plunge plunges tumble tumbles sink sinks lower lowers weak weaker weakens
decline declines loss losses wider downgrade downgraded downgrades investigation lawsuit
recall recalls fined abuse breach impairment junk delay delays halted disruption shortfall
short shrink shrinks slows slowing slashes suspend suspends withdraws block blocks collapse
collapses cancelled resigns doubts concerns cautious uncertainty burn defaults below layoffs
contracts lows low""".split())
LEX_NEGATORS = frozenset({"not", "no", "never", "without", "fewer", "despite"})


def _norm(text: str) -> list[str]:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9% ]", " ", text.lower())).split()


def lexicon_score(text: str) -> float:
    """(pos - neg) / (pos + neg + 1); a negator flips the next sentiment word."""
    pos = neg = 0
    flip = False
    for w in _norm(text):
        if w in LEX_NEGATORS:
            flip = True
            continue
        s = 1 if w in LEX_POSITIVE else (-1 if w in LEX_NEGATIVE else 0)
        if s:
            s = -s if flip else s
            pos, neg = pos + (s > 0), neg + (s < 0)
            flip = False
    return (pos - neg) / (pos + neg + 1)


def lexicon_label(text: str) -> str:
    s = lexicon_score(text)
    return POSITIVE if s > 0 else (NEGATIVE if s < 0 else NEUTRAL)


def self_check(seed: int = 0, samples: int = 500) -> dict[str, Any]:
    """How well the plain lexicon reads the bank.

    * per tone: the share of TEMPLATES whose filled text the lexicon labels
      with the template's tone (one fill per template, seeded);
    * "nonneutral_generated": accuracy over `samples` generated non-neutral
      headlines (positive vs negative; a lexicon "neutral" counts as wrong) —
      the learnability bar (>= 0.80) in .claude/handover/finale_dec3/.
    """
    rng = random.Random(seed)
    out: dict[str, Any] = {}
    for tone in TONES:
        rows = TEMPLATES[tone]
        right = sum(lexicon_label(_fill(t, rng, "AAPL", DEFAULT_UNIVERSE)) == tone
                    for t in rows)
        out[tone] = {"templates": len(rows), "right": right,
                     "share": right / len(rows)}
    gen = [h for h in generate(samples * 3, seed)
           if h["tone"] != NEUTRAL][:samples]
    right = sum(lexicon_label(h["headline"]) == h["tone"] for h in gen)
    out["nonneutral_generated"] = {"n": len(gen), "right": right,
                                   "share": right / max(1, len(gen))}
    return out
