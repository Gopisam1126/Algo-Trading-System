"""The Tradeability Score: each candidate scored 0-100 before the open (E07-S03).

INDIA_FEATURES_AND_CONFIG.md 5.3: six components, each a 0-1 reading of one
fact about the stock, weighted by ``universe.scoring_weights`` (each 0 to 1,
together 1) - deterministic, explainable, backtestable. Ranking and the
shortlist are E07-S04's; the breakdown's parts and its stored form are here
(E07-S05), and rendering them is ``premarket/explain.py``'s.

## The design record

**The decision.** Each component, as built:

* **trend alignment** (25%) - EMA20 against EMA50 on the weekly, daily and
  hourly bars, the strategy runtime's own trend (``_trend_on``), scored
  (agreeing - opposing) / timeframes considered. The majority sets the
  direction; a tie sets none. Full agreement is 1, conflict near 0.
* **relative strength** (20%) - E06-S07's score for a long, 1 minus it for a
  short. With no direction there is nothing to read it for.
* **volatility fitness** (15%) - the daily ATR(14) as % of the close, as a
  BAND: 0 at 1.5%, rising to 1 at 2.5%, 1 to 4.5%, falling to 0 at 8%.
* **volume expansion** (15%) - the last session's volume over its 20-session
  average (``VolumeRatio(20)``, the strategies' ``volume_ratio_20``), on a
  log scale: half the average 0, the average 0.5, double it 1.
* **level proximity** (15%) - the nearest decision level to the last close
  (the last session's high and low, its R1/S1/R2/S2 pivots, the swing highs
  and lows of 60 sessions), in daily ATRs: 1 at a level, 0 a quarter-ATR away
  or more. A level is where a stop gets defined (the spec: "stocks *at* a
  level offer defined risk ... stocks in the middle of nowhere don't").
* **catalyst** (10%) - news, E08's. Nothing reads news yet.

**Two kinds of unknown.** A component NO candidate has today - the catalyst
until E08 - is dropped for everyone and the weights renormalised over the
rest (``weights`` records what was applied): a constant scale cannot change a
ranking, and no score is held down by a component nobody can have (the
story's build concern: a catalyst stubbed at 0 would depress every score by a
tenth until E08 and split E07-S06's validation window at the change). A
component ONE candidate lacks while others have it - no NSE index for its
sector, too short a history, no direction - scores 0 for that candidate and
is named in ``missing``: a stock the system cannot fully assess ranks below
one it can, and is never given a middle value (E06-S07's rule). A TIMEFRAME
is the store's before it is the stock's: one that fewer than 90% of the
candidates can read is dropped for everyone - the weekly until the store holds
50 sealed weeks (its history begins 1 Jan 2026), the hourly until intraday
history exists (E03-S03), or while the live flush has covered only the few
symbols watched.

**The alternatives rejected.** Imputing 0.5 - the plausible middle that hides
a gap. Ranking every component as relative strength does - the band and the
volume ratio have absolute meanings: a day on 0.6x volume is quiet whatever
the others did. Refusing any candidate with an unknown - every candidate
lacks the catalyst until E08. ``LevelSet.proximity_pct`` - before the open the
price IS the prior close, which it counts as a level, and the pivot sits a
third of the way across the prior bar: every stock would be "at a level".

**The failure it prevents.** A shortlist ordered by numbers that are not the
market's: a trend read from an EMA that has not warmed, volatility rewarded
without limit (stops hit by noise), a component missing for every stock
quietly scaling every score down, a stale bar scored as today's.

**What would make this wrong.** The band and the reach are judgment,
calibrated on 3 Dec 2026 (the Nifty 200: ATR 2.2%-3.9% of the close from the
5th to the 95th percentile, median 2.86%; the volume ratio's median 0.69 and
90th percentile 1.43; the nearest level's median 0.115 ATR and 90th 0.30) -
a change of volatility regime moves what the band means. Until the weekly
warms, the trend reads the daily alone and sets the direction and little else.

## The parts, and the record (E07-S05)

**The decision.** A score's parts are POINTS: each counted component's
reading times its weight times 100, rounded to two places by the largest
remainder (:func:`apportion`) so that the parts add up to the score EXACTLY -
"22/25 trend + 18/20 relative strength + ..." (MVP_UI_AND_LEGAL.md 7.2) is a
sum, and a sum that misses its total by a cent is a ranking nobody can audit.
:class:`Breakdown` is the record: what ``plan_candidate.score_breakdown``
stores (:meth:`Breakdown.to_json`) and what a stored row reads back into
(:meth:`Breakdown.parse`) - one type, so the writer and the reader cannot
drift - and holding one proves its parts add up.

**The alternatives rejected.** Rounding each part by itself: six roundings
miss the score by up to three cents. Redefining the score as the sum of
rounded parts: every E07-S03 score would move by up to 0.03, and the evidence
E07-S03 and E07-S04 were accepted on would no longer describe the code;
rounding the total stays the closer reading of the exact score. Parsing with
Pydantic: lax mode reads a JSON number, a float, as a value - this record
writes every number as a string, and a number that is not one is refused.

**The failure it prevents.** An explanation that does not add up; a tampered
or corrupted row explained as though it were the morning's record.

**What would make this wrong.** A score with more places (the column is
NUMERIC(5,2)): the parts follow ``_SCORE_PLACES``. A writer other than
:meth:`Breakdown.to_json` (E11-S08 persists it): the parse refuses what it
did not write, by design.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, TypeVar

from algotrader.common.calendar import IST
from algotrader.common.config import ScoringWeights
from algotrader.common.enums import Direction, Timeframe
from algotrader.common.models.market import Bar
from algotrader.common.text import one_safe_line
from algotrader.indicators.framework import ATR, EMA, VolumeRatio
from algotrader.indicators.levels import classic_pivots, cluster_levels, find_swings
from algotrader.premarket.relative_strength import NOT_IN_MASTER, Strength

__all__ = [
    "BAND",
    "LEVEL_REACH_ATR",
    "STORE_COVERAGE",
    "TREND_TIMEFRAMES",
    "Breakdown",
    "BreakdownError",
    "Component",
    "Part",
    "Reading",
    "ScoreInputs",
    "TradeabilityReader",
    "TradeabilityScore",
    "apportion",
    "catalyst_reading",
    "decision_levels",
    "inputs_from_bars",
    "level_proximity",
    "relative_strength_reading",
    "tradeability",
    "trend_alignment",
    "volatility_fitness",
    "volume_expansion",
]


class Component(StrEnum):
    """The six components, named as ``universe.scoring_weights`` names them."""

    TREND_ALIGNMENT = "trend_alignment"
    RELATIVE_STRENGTH = "relative_strength"
    VOLATILITY_FITNESS = "volatility_fitness"
    VOLUME_EXPANSION = "volume_expansion"
    LEVEL_PROXIMITY = "level_proximity"
    CATALYST_NEWS = "catalyst_news"


if {c.value for c in Component} != set(ScoringWeights.model_fields):  # pragma: no cover
    raise RuntimeError("Component and ScoringWeights must name the same components")

#: The trend's timeframes (INDIA_FEATURES_AND_CONFIG.md 5.3: weekly, daily, hourly).
TREND_TIMEFRAMES: Final = (Timeframe.W1, Timeframe.D1, Timeframe.H1)
#: The strategy runtime's trend: ``ema_20`` against ``ema_50``.
FAST_EMA: Final = 20
SLOW_EMA: Final = 50
#: A timeframe fewer than this share of the candidates can read is the store's gap.
STORE_COVERAGE: Final = Decimal("0.9")
#: Daily ATR as % of the close: 0 at or below BAND[0], 1 from BAND[1] to
#: BAND[2], 0 at or above BAND[3], linear between.
BAND: Final = (Decimal("1.5"), Decimal("2.5"), Decimal("4.5"), Decimal("8"))
#: The volume ratio read as 0 and as 1, on a log scale between.
VOLUME_ZERO: Final = Decimal("0.5")
VOLUME_FULL: Final = Decimal("2")
#: A level this many daily ATRs from the close, or further, is not "at" it.
LEVEL_REACH_ATR: Final = Decimal("0.25")
#: The sessions whose swing highs and lows are levels.
SWING_SESSIONS: Final = 60
ATR_PERIOD: Final = 14
VOLUME_PERIOD: Final = 20
_PLACES: Final = Decimal("0.0001")
_SCORE_PLACES: Final = Decimal("0.01")
_HUNDRED: Final = Decimal(100)
#: A stored weight's places (the share applied, renormalised).
_WEIGHT_PLACES: Final = Decimal("0.000001")
#: How far a part may sit from its reading x its STORED weight x 100: one step
#: of apportioning, plus the weight's own rounding (half a unit in the sixth
#: place, x 100).
_PART_SLACK: Final = _SCORE_PLACES + Decimal("0.00005")
#: How far the stored weights may sum from 1: six roundings of half a unit.
_WEIGHT_SLACK: Final = Decimal("0.000003")

_K = TypeVar("_K")
_E = TypeVar("_E", bound=StrEnum)


def _q(value: Decimal) -> Decimal:
    return value.quantize(_PLACES, rounding=ROUND_HALF_UP)


def _dec(value: float | None) -> Decimal | None:
    return None if value is None else Decimal(str(value))


@dataclass(frozen=True)
class Reading:
    """One component for one symbol: 0 to 1, or ``None`` - unknown - and in
    either case what it was read from."""

    value: Decimal | None
    why: str

    def __post_init__(self) -> None:
        if self.value is not None and not Decimal(0) <= self.value <= Decimal(1):
            raise ValueError(f"a reading is 0 to 1, not {self.value}")
        # Symbols and levels are interpolated, and the breakdown is logged and
        # stored (plan_candidate.score_breakdown): one line, bounded.
        object.__setattr__(self, "why", one_safe_line(self.why))


@dataclass(frozen=True)
class ScoreInputs:
    """What the components read for one symbol, from its stored bars."""

    symbol: str
    #: The session of its last daily bar; ``None``: it has none.
    last_session: dt.date | None
    #: Per timeframe: +1 (EMA20 above EMA50), -1 (below), 0 (equal), or
    #: ``None`` - not readable (too few bars for the slow EMA).
    trend: Mapping[Timeframe, int | None] = field(default_factory=dict)
    close: Decimal | None = None
    atr: Decimal | None = None
    volume_ratio: Decimal | None = None
    levels: tuple[Decimal, ...] = ()


def _direction(bars: Iterable[Bar]) -> int | None:
    fast, slow = EMA(FAST_EMA), EMA(SLOW_EMA)
    for bar in bars:
        if bar.synthetic:  # a carried-forward bar is not a price move
            continue
        fast.update(bar)
        slow.update(bar)
    if fast.value is None or slow.value is None:
        return None
    return 1 if fast.value > slow.value else -1 if fast.value < slow.value else 0


def decision_levels(daily: Sequence[Bar]) -> tuple[Decimal, ...]:
    """The levels the next session decides at: the last session's high and
    low, its R1/S1/R2/S2 pivots, and the swing highs and lows of the last
    ``SWING_SESSIONS`` sessions (clustered, as ``LevelSet`` clusters them). Not
    the last close - the score measures from it - nor the pivot itself, a third
    of the way across the last bar and so always near."""
    if not daily:
        return ()
    last = daily[-1]
    pivots = classic_pivots(last.high, last.low, last.close)
    highs, lows = find_swings(list(daily[-SWING_SESSIONS:]))
    swings = [
        lv.price for lv in cluster_levels(highs, "resistance") + cluster_levels(lows, "support")
    ]
    return tuple(sorted({last.high, last.low, pivots.r1, pivots.s1, pivots.r2, pivots.s2, *swings}))


def inputs_from_bars(
    symbol: str,
    daily: Sequence[Bar],
    *,
    weekly: Sequence[Bar] = (),
    hourly: Sequence[Bar] = (),
) -> ScoreInputs:
    """Each input read from ADJUSTED bars, oldest first, with the indicators
    the strategies use (TA-Lib's construction, E06)."""
    trend = {
        Timeframe.W1: _direction(weekly),
        Timeframe.D1: _direction(daily),
        Timeframe.H1: _direction(hourly),
    }
    real = [b for b in daily if not b.synthetic]
    if not real:
        return ScoreInputs(symbol=symbol, last_session=None, trend=trend)
    atr, ratio = ATR(ATR_PERIOD), VolumeRatio(VOLUME_PERIOD)
    for bar in real:
        atr.update(bar)
        ratio.update(bar)
    last = real[-1]
    return ScoreInputs(
        symbol=symbol,
        last_session=last.open_ts.astimezone(IST).date(),
        trend=trend,
        close=last.close,
        atr=_dec(atr.value),
        volume_ratio=_dec(ratio.value),
        levels=decision_levels(real),
    )


# ---------------------------------------------------------------------------
# The components - each pure, each 0 to 1 or unknown
# ---------------------------------------------------------------------------


def _word(direction: int | None) -> str:
    if direction is None:
        return "unread"
    return "up" if direction > 0 else "down" if direction < 0 else "flat"


def trend_alignment(
    trend: Mapping[Timeframe, int | None], considered: Sequence[Timeframe]
) -> tuple[Reading, Direction | None]:
    """(agreeing - opposing) / timeframes considered, and the direction the
    majority sets. A timeframe this symbol cannot read neither agrees nor
    opposes - and still counts in the denominator, so less evidence scores
    less. A tie (or all flat) is no direction, and 0."""
    if not considered:
        return Reading(None, "no timeframe is readable for the candidates"), None
    read = {tf: trend.get(tf) for tf in considered}
    up = sum(1 for d in read.values() if d is not None and d > 0)
    down = sum(1 for d in read.values() if d is not None and d < 0)
    why = ", ".join(f"{tf.value} {_word(d)}" for tf, d in read.items())
    if all(d is None for d in read.values()):
        return Reading(None, f"no trend readable ({why})"), None
    if up == down:
        return Reading(Decimal(0), f"no majority ({why})"), None
    direction = Direction.LONG if up > down else Direction.SHORT
    agree, oppose = (up, down) if direction is Direction.LONG else (down, up)
    value = Decimal(agree - oppose) / Decimal(len(considered))
    return Reading(_q(value), why), direction


def relative_strength_reading(strength: Strength | None, direction: Direction | None) -> Reading:
    """E06-S07's score for a long, 1 minus it for a short (a laggard in a
    lagging sector is a short's leader)."""
    if direction is None:
        return Reading(None, "no direction to read relative strength for")
    if strength is None:
        return Reading(None, "no relative strength was read")
    if strength.score is None:
        return Reading(None, strength.reason or "relative strength unknown")
    value = strength.score if direction is Direction.LONG else Decimal(1) - strength.score
    return Reading(_q(value), f"relative strength {strength.score}, read for a {direction.value}")


def volatility_fitness(atr: Decimal | None, close: Decimal | None) -> Reading:
    """The daily ATR as % of the close, scored as a band (``BAND``)."""
    if atr is None or close is None or close <= 0:
        return Reading(None, "no daily ATR(14) - fewer than 15 sessions")
    pct = atr / close * _HUNDRED
    zero_below, full_from, full_to, zero_above = BAND
    if pct <= zero_below or pct >= zero_above:
        value = Decimal(0)
    elif pct < full_from:
        value = (pct - zero_below) / (full_from - zero_below)
    elif pct <= full_to:
        value = Decimal(1)
    else:
        value = (zero_above - pct) / (zero_above - full_to)
    return Reading(_q(value), f"daily ATR {pct.quantize(Decimal('0.01'))}% of the close")


def volume_expansion(ratio: Decimal | None) -> Reading:
    """The last session's volume over its 20-session average, log-scaled:
    ``VOLUME_ZERO`` reads 0, ``VOLUME_FULL`` reads 1 (halving and doubling
    are the same distance from the average)."""
    if ratio is None:
        return Reading(None, "no 20-session volume average - too few sessions, or none traded")
    if ratio <= VOLUME_ZERO:
        value = Decimal(0)
    elif ratio >= VOLUME_FULL:
        value = Decimal(1)
    else:
        value = (ratio.ln() - VOLUME_ZERO.ln()) / (VOLUME_FULL.ln() - VOLUME_ZERO.ln())
    return Reading(
        _q(value), f"the last session traded {ratio.quantize(Decimal('0.01'))}x its average"
    )


def level_proximity(
    close: Decimal | None, atr: Decimal | None, levels: Sequence[Decimal]
) -> Reading:
    """1 at a decision level, falling to 0 ``LEVEL_REACH_ATR`` daily ATRs
    away from the nearest one."""
    if close is None or atr is None or atr <= 0:
        return Reading(None, "no daily ATR(14) to measure the distance in")
    if not levels:
        return Reading(None, "no decision level")
    nearest = min(levels, key=lambda level: abs(level - close))
    distance = abs(nearest - close) / atr
    value = max(Decimal(0), Decimal(1) - distance / LEVEL_REACH_ATR)
    return Reading(
        _q(value),
        f"the nearest level {nearest} is {distance.quantize(Decimal('0.001'))} ATR from {close}",
    )


def catalyst_reading(value: Decimal | None) -> Reading:
    """E08 will supply each symbol's catalyst as a 0-1 reading; until then
    there is none, for anyone, and the component is dropped."""
    if value is None:
        return Reading(None, "no news source yet (E08)")
    return Reading(_q(value), "the news catalyst")


# ---------------------------------------------------------------------------
# The composite
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TradeabilityScore:
    symbol: str
    #: 0 to 100, two places (plan_candidate.tradeability_score NUMERIC(5,2));
    #: ``None`` when no weighted component could be read at all.
    score: Decimal | None
    #: The trend's majority; ``None``: no majority, or no trend read. A plan
    #: candidate needs one (plan_candidate.direction_bias is NOT NULL).
    direction: Direction | None
    readings: Mapping[Component, Reading]
    #: The weights applied: the configured ones, renormalised over ``dropped``.
    weights: Mapping[Component, Decimal]
    #: Components read for other candidates and not this one: each scored 0.
    missing: tuple[Component, ...]
    #: Components read for no candidate today: dropped, weights renormalised.
    dropped: tuple[Component, ...]
    #: The trend's timeframes read today.
    timeframes: tuple[Timeframe, ...]
    reason: str = ""

    def points(self) -> Mapping[Component, Decimal]:
        """Each counted component's part of the score, in points, two places
        like the score: its reading x its weight x 100, apportioned so the
        parts add up to the score exactly (E07-S05). A component this candidate
        lacks is 0 - the score's own rule; a dropped one is not counted and has
        no part. Empty when there is no score."""
        if self.score is None:
            return MappingProxyType({})
        exact: dict[Component, Decimal] = {}
        for c, w in self.weights.items():
            value = self.readings[c].value
            # (w x value) x 100: the score's own product, scaled - so the parts'
            # exact sum IS the sum the score rounded.
            exact[c] = w * (value if value is not None else Decimal(0)) * _HUNDRED
        return MappingProxyType(apportion(exact, self.score, _SCORE_PLACES))

    def breakdown(self) -> dict[str, Any]:
        """For ``plan_candidate.score_breakdown`` (JSONB): :class:`Breakdown`'s
        stored form - every number a string, JSON having no decimal."""
        return Breakdown.of(self).to_json()


def apportion(exact: Mapping[_K, Decimal], total: Decimal, step: Decimal) -> dict[_K, Decimal]:
    """The largest remainder: each of ``exact`` rounded down to ``step``, then
    one ``step`` more to the largest remainders - the earlier key on a tie -
    until the parts add up to ``total`` exactly.

    Each part ends within one ``step`` of its exact value. When ``total`` is the
    exact sum rounded to ``step`` (the score is), the steps owed never outnumber
    the parts with a remainder, so a part with nothing to round - a zero, an
    exact multiple - is never raised. Anything else is refused, never forced."""
    floors = {k: v.quantize(step, rounding=ROUND_FLOOR) for k, v in exact.items()}
    owed_steps = (total - sum(floors.values(), Decimal(0))) / step
    if owed_steps != owed_steps.to_integral_value():
        raise ValueError(f"{total} is not a whole number of {step}")
    owed = int(owed_steps)
    # Largest remainder first; sorted() is stable, so a tie keeps the key order.
    order = sorted((k for k in exact if exact[k] != floors[k]), key=lambda k: floors[k] - exact[k])
    if not 0 <= owed <= len(order):
        raise ValueError(
            f"{total} cannot be apportioned: {owed} steps owed, {len(order)} parts can take one"
        )
    for k in order[:owed]:
        floors[k] += step
    return floors


class BreakdownError(ValueError):
    """A breakdown that is not one this code writes - refused, never explained.

    A stored row is read back from the database, and a message may quote what
    it held: built through ``one_safe_line`` here, once, so no raise site can
    forge a line."""

    def __init__(self, message: str) -> None:
        super().__init__(one_safe_line(message))


def _check_number(number: object, *, places: int, high: Decimal, what: str) -> None:
    if number is None:
        return
    if isinstance(number, bool) or not isinstance(number, Decimal) or not number.is_finite():
        raise BreakdownError(f"{what} is a finite decimal, not {number!r}")
    if not Decimal(0) <= number <= high:
        raise BreakdownError(f"{what} is 0 to {high}, not {number}")
    exponent = number.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -places:
        raise BreakdownError(f"{what} has at most {places} places, not {number}")


@dataclass(frozen=True)
class Part:
    """One component in a breakdown: its reading, the weight it carried, and
    its points - its share of the score."""

    #: 0 to 1, four places; ``None``: no reading.
    value: Decimal | None
    #: The weight applied, six places; ``None``: dropped - counted for no one.
    weight: Decimal | None
    #: Its part of the score, two places; ``None``: not counted, or no score.
    points: Decimal | None
    why: str

    def __post_init__(self) -> None:
        _check_number(self.value, places=4, high=Decimal(1), what="a value")
        _check_number(self.weight, places=6, high=Decimal(1), what="a weight")
        _check_number(self.points, places=2, high=_HUNDRED, what="points")
        if not isinstance(self.why, str):
            raise BreakdownError(f"why is text, not {self.why!r}")
        # Stored with the plan and rendered into the briefing: one line, bounded.
        object.__setattr__(self, "why", one_safe_line(self.why))


#: The stored form's keys, exactly.
_RECORD_KEYS: Final = frozenset(
    {"score", "direction", "timeframes", "components", "missing", "dropped", "reason"}
)
_PART_KEYS: Final = frozenset({"value", "weight", "points", "why"})


def _members(kind: type[_E], names: object, what: str) -> tuple[_E, ...]:
    if not isinstance(names, list | tuple):
        raise BreakdownError(f"{what} is a list, not {names!r}")
    # Each name at most once: a longer list is refused before it is read.
    if len(names) > len(kind):
        raise BreakdownError(f"{what} names more than the {len(kind)} there are")
    return tuple(_member(kind, name, what) for name in names)


def _member(kind: type[_E], name: object, what: str) -> _E:
    if not isinstance(name, str):
        raise BreakdownError(f"{what} is named in text, not {name!r}")
    try:
        return kind(name)
    except ValueError:
        raise BreakdownError(f"{what}: unknown name {name!r}") from None


def _number(raw: object, what: str) -> Decimal | None:
    if raw is None:
        return None
    # Every number is written as a string: a JSON number is a float, and a
    # float is not what was scored.
    if not isinstance(raw, str):
        raise BreakdownError(f"{what} is stored as a string, not {raw!r}")
    try:
        return Decimal(raw)
    except InvalidOperation:
        raise BreakdownError(f"{what} is not a number: {raw!r}") from None


def _record(raw: object, keys: frozenset[str], what: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise BreakdownError(f"{what} is an object, not {type(raw).__name__}")
    if set(raw) != keys:
        extra, absent = sorted(map(str, set(raw) - keys)), sorted(keys - set(raw))
        raise BreakdownError(f"{what}: unexpected keys {extra}, absent keys {absent}")
    return raw


def _text(number: Decimal | None) -> str | None:
    return None if number is None else str(number)


@dataclass(frozen=True)
class Breakdown:
    """A score's record - what ``plan_candidate.score_breakdown`` holds - and
    the one thing the explanation reads, for a score made this morning or a
    row stored a year ago. Holding one proves it is consistent: the parts add
    up to the score, each part is its value x its weight, the weights add up
    to 1, and ``dropped`` and ``missing`` say what the parts say."""

    #: 0 to 100, two places; ``None``: nothing could be scored (``reason``).
    score: Decimal | None
    direction: Direction | None
    #: The trend's timeframes read that day (``TREND_TIMEFRAMES`` order).
    timeframes: tuple[Timeframe, ...]
    #: Every component (``Component`` order), or none: a symbol not in the master.
    parts: Mapping[Component, Part]
    missing: tuple[Component, ...]
    dropped: tuple[Component, ...]
    reason: str = ""

    def __post_init__(self) -> None:
        _check_number(self.score, places=2, high=_HUNDRED, what="the score")
        if self.direction is not None and not isinstance(self.direction, Direction):
            raise BreakdownError(f"a direction is LONG or SHORT, not {self.direction!r}")
        timeframes = tuple(self.timeframes)
        if len(set(timeframes)) != len(timeframes) or not set(timeframes) <= set(TREND_TIMEFRAMES):
            raise BreakdownError(f"the trend's timeframes are some of 1w, 1d, 1h: {timeframes}")
        parts = dict(self.parts)
        if parts and set(parts) != set(Component):
            raise BreakdownError("a breakdown names every component or none")
        if not all(isinstance(p, Part) for p in parts.values()):
            raise BreakdownError("each component is a Part")
        for name, group in (("missing", self.missing), ("dropped", self.dropped)):
            if len(set(group)) != len(group) or not all(isinstance(c, Component) for c in group):
                raise BreakdownError(f"{name} names components, each once: {group}")
        if not isinstance(self.reason, str):
            raise BreakdownError(f"a reason is text, not {self.reason!r}")
        # Orders are the enums' - never a stored row's key order (JSONB sorts keys).
        set_ = object.__setattr__
        set_(self, "timeframes", tuple(tf for tf in TREND_TIMEFRAMES if tf in timeframes))
        set_(self, "parts", MappingProxyType({c: parts[c] for c in Component if c in parts}))
        set_(self, "missing", tuple(c for c in Component if c in self.missing))
        set_(self, "dropped", tuple(c for c in Component if c in self.dropped))
        set_(self, "reason", one_safe_line(self.reason))
        if self.score is None:
            if any(p.points is not None for p in parts.values()):
                raise BreakdownError("with no score there are no points")
            if not self.reason:
                raise BreakdownError("a breakdown with no score says why")
            return
        if not parts:
            raise BreakdownError("a score has its components")
        if {c for c, p in parts.items() if p.weight is None} != set(self.dropped):
            raise BreakdownError("dropped must name exactly the components with no weight")
        lacking = {c for c, p in parts.items() if p.weight is not None and p.value is None}
        if lacking != set(self.missing):
            raise BreakdownError("missing must name exactly the counted components with no value")
        for c, p in parts.items():
            if (p.weight is None) != (p.points is None):
                raise BreakdownError(f"{c.value}: points go with a weight, and only with one")
            if p.weight is not None and p.points is not None:
                value = p.value if p.value is not None else Decimal(0)
                if abs(p.points - value * p.weight * _HUNDRED) > _PART_SLACK:
                    raise BreakdownError(
                        f"{c.value}: {p.points} points is not {value} x {p.weight} x 100"
                    )
        weights = sum((p.weight for p in parts.values() if p.weight is not None), Decimal(0))
        if abs(weights - Decimal(1)) > _WEIGHT_SLACK:
            raise BreakdownError(f"the weights add up to {weights}, not 1")
        total = sum((p.points for p in parts.values() if p.points is not None), Decimal(0))
        if total != self.score:
            raise BreakdownError(f"the parts add up to {total}, not the score {self.score}")

    @classmethod
    def of(cls, score: TradeabilityScore) -> Breakdown:
        """The record of a score made now."""
        points = score.points()
        return cls(
            score=score.score,
            direction=score.direction,
            timeframes=score.timeframes,
            parts={
                c: Part(
                    value=r.value,
                    weight=(
                        score.weights[c].quantize(_WEIGHT_PLACES) if c in score.weights else None
                    ),
                    points=points.get(c),
                    why=r.why,
                )
                for c, r in score.readings.items()
            },
            missing=score.missing,
            dropped=score.dropped,
            reason=score.reason,
        )

    def to_json(self) -> dict[str, Any]:
        """The stored form: every number a string."""
        return {
            "score": _text(self.score),
            "direction": None if self.direction is None else self.direction.value,
            "timeframes": [tf.value for tf in self.timeframes],
            "components": {
                c.value: {
                    "value": _text(p.value),
                    "weight": _text(p.weight),
                    "points": _text(p.points),
                    "why": p.why,
                }
                for c, p in self.parts.items()
            },
            "missing": [c.value for c in self.missing],
            "dropped": [c.value for c in self.dropped],
            "reason": self.reason,
        }

    @classmethod
    def parse(cls, payload: object) -> Breakdown:
        """A stored form read back - refused unless it is exactly what
        :meth:`to_json` writes and its numbers are consistent."""
        record = _record(payload, _RECORD_KEYS, "a breakdown")
        components = record["components"]
        if not isinstance(components, dict):
            raise BreakdownError(f"components is an object, not {type(components).__name__}")
        parts: dict[Component, Part] = {}
        for name, raw in components.items():
            component = _member(Component, name, "a component")
            fields = _record(raw, _PART_KEYS, f"component {name!r}")
            parts[component] = Part(
                value=_number(fields["value"], f"{name}'s value"),
                weight=_number(fields["weight"], f"{name}'s weight"),
                points=_number(fields["points"], f"{name}'s points"),
                why=fields["why"],
            )
        direction = record["direction"]
        return cls(
            score=_number(record["score"], "the score"),
            direction=None if direction is None else _member(Direction, direction, "a direction"),
            timeframes=_members(Timeframe, record["timeframes"], "a timeframe"),
            parts=parts,
            missing=_members(Component, record["missing"], "missing"),
            dropped=_members(Component, record["dropped"], "dropped"),
            reason=record["reason"],
        )


def tradeability(
    inputs: Mapping[str, ScoreInputs],
    *,
    session: dt.date,
    weights: ScoringWeights,
    strengths: Mapping[str, Strength],
    catalysts: Mapping[str, Decimal | None] | None = None,
    timeframes: Sequence[Timeframe] = TREND_TIMEFRAMES,
) -> dict[str, TradeabilityScore]:
    """Every candidate in ``inputs`` scored for the session after ``session``
    (the last session whose bars are in). Pure: no I/O, no clock.

    ``catalysts`` is E08's: ``None`` (no news source) drops the component."""
    if not inputs:
        return {}

    def fresh(i: ScoreInputs) -> bool:
        return i.last_session == session

    # Coverage is measured over the candidates with a bar for the session: a
    # suspended stock's stale bars are its own state, not a gap in the store.
    current = [i for i in inputs.values() if fresh(i)]
    considered = tuple(
        tf
        for tf in timeframes
        if current
        and Decimal(sum(1 for i in current if i.trend.get(tf) is not None))
        >= STORE_COVERAGE * Decimal(len(current))
    )
    readings: dict[str, dict[Component, Reading]] = {}
    directions: dict[str, Direction | None] = {}
    for symbol, i in inputs.items():
        r: dict[Component, Reading] = {}
        direction: Direction | None = None
        if fresh(i):
            r[Component.TREND_ALIGNMENT], direction = trend_alignment(i.trend, considered)
            r[Component.VOLATILITY_FITNESS] = volatility_fitness(i.atr, i.close)
            r[Component.VOLUME_EXPANSION] = volume_expansion(i.volume_ratio)
            r[Component.LEVEL_PROXIMITY] = level_proximity(i.close, i.atr, i.levels)
        else:
            # A stale bar is not today's: a suspended stock's last levels and
            # volume describe another day.
            last = f" (its last is {i.last_session})" if i.last_session else ""
            stale = Reading(None, f"no daily bar for {session}{last}")
            for c in (
                Component.TREND_ALIGNMENT,
                Component.VOLATILITY_FITNESS,
                Component.VOLUME_EXPANSION,
                Component.LEVEL_PROXIMITY,
            ):
                r[c] = stale
        r[Component.RELATIVE_STRENGTH] = relative_strength_reading(strengths.get(symbol), direction)
        r[Component.CATALYST_NEWS] = catalyst_reading(
            None if catalysts is None else catalysts.get(symbol)
        )
        readings[symbol] = {c: r[c] for c in Component}
        directions[symbol] = direction

    dropped = tuple(c for c in Component if all(rs[c].value is None for rs in readings.values()))
    applied = {c: getattr(weights, c.value) for c in Component if c not in dropped}
    total = sum(applied.values(), Decimal(0))
    # One read-only mapping for every score: a consumer that could mutate it
    # would rewrite every candidate's breakdown at once (QA-SEC-32's shape).
    share: Mapping[Component, Decimal] = MappingProxyType(
        {c: w / total for c, w in applied.items()} if total > 0 else {}
    )
    out: dict[str, TradeabilityScore] = {}
    for symbol, rs in readings.items():
        missing = tuple(c for c in applied if rs[c].value is None)
        if not share:
            score, reason = None, "no weighted component could be read for any candidate"
        else:
            total_score = Decimal(0)
            for c, w in share.items():
                value = rs[c].value
                # A component this candidate lacks scores 0 - by design, and
                # named in `missing` (never a middle value).
                total_score += w * (value if value is not None else Decimal(0))
            score = min(_HUNDRED, (total_score * _HUNDRED).quantize(_SCORE_PLACES, ROUND_HALF_UP))
            reason = ""
        out[symbol] = TradeabilityScore(
            symbol=symbol,
            score=score,
            direction=directions[symbol],
            readings=MappingProxyType(rs),
            weights=share,
            missing=missing,
            dropped=dropped,
            timeframes=considered,
            reason=reason,
        )
    return out


#: Bars read per symbol: enough for the slow EMA to converge, the ATR, the
#: volume average and the swing window.
DAILY_BARS: Final = 250
HOURLY_BARS: Final = 300
WEEKS: Final = 60


class TradeabilityReader:
    """The store's view: the bars (daily, weekly, hourly - ADJUSTED, and none
    after the session asked for), E06-S07's relative strength, and the
    configured weights - a fixed number of queries for any number of symbols.

    A session the store holds no daily bar for at all raises
    :class:`~algotrader.common.weekly.StoreGapError` - scored per stock it
    would read as every stock's bar being stale."""

    def __init__(self, factory: Any, calendar: Any, weights: ScoringWeights) -> None:
        self._factory = factory
        self._calendar = calendar
        self._weights = weights

    async def read(
        self, symbols: Iterable[str], *, through: dt.date
    ) -> dict[str, TradeabilityScore]:
        from algotrader.common.db.engine import read_only
        from algotrader.common.db.repositories import BarRepository, InstrumentRepository
        from algotrader.common.weekly import StoreGapError
        from algotrader.premarket.relative_strength import RelativeStrengthReader

        names = sorted(set(symbols))
        cal = self._calendar
        session = through if cal.is_trading_day(through) else cal.previous_trading_day(through)
        # Nothing after the session asked for: a replay of a past morning sees
        # what that morning saw.
        before = dt.datetime.combine(session + dt.timedelta(days=1), dt.time(0), tzinfo=IST)
        async with read_only(self._factory) as db:
            instruments = InstrumentRepository(db)
            await instruments.refresh_cache()
            known = sorted(await instruments.sectors_of(names))
            bars = BarRepository(db, instruments)
            if session not in await bars.daily_sessions_held([session]):
                raise StoreGapError(
                    f"the store holds no daily bars for {session.isoformat()}; sync the "
                    f"bhavcopy first"
                )
            daily = await bars.warm_up_batch(known, Timeframe.D1, DAILY_BARS, before=before)
            hourly = await bars.warm_up_batch(known, Timeframe.H1, HOURLY_BARS, before=before)
            weekly = await bars.weekly_batch(known, WEEKS, calendar=cal, through=session)
        strengths = await RelativeStrengthReader(self._factory, cal).read(known, through=session)
        inputs = {
            s: inputs_from_bars(
                s,
                [Bar(**b) for b in daily.get(s, [])],
                weekly=[Bar(**b) for b in weekly.get(s, [])],
                hourly=[Bar(**b) for b in hourly.get(s, [])],
            )
            for s in known
        }
        out = tradeability(inputs, session=session, weights=self._weights, strengths=strengths)
        for symbol in names:
            if symbol not in out:
                out[symbol] = TradeabilityScore(
                    symbol=symbol,
                    score=None,
                    direction=None,
                    readings={},
                    weights={},
                    missing=(),
                    dropped=(),
                    timeframes=(),
                    reason=NOT_IN_MASTER,
                )
        return out
