"""Why a stock scored what it did, and why its rank moved since the day before (E07-S05).

MVP_UI_AND_LEGAL.md 7.2: "a bare '87' is unaccountable; showing that it's
22/25 trend + 18/20 relative strength + 12/15 volatility + ... makes the
ranking debuggable." E07-S03 scores; ``scoring.Breakdown`` records each score
with its parts, which add up to it exactly; this module says it in words -
:func:`explain` for one score, :func:`compare` and :func:`describe` for a
day's ranks against the day before's. All of it reads a ``Breakdown``, never
a live score: this morning's score and a row stored last month (E11-S08
stores them) are explained by the same code, from the same record. Nothing
here renders a page or sends a message: the plan view (E17-S06) and the
briefing (E19-S02) call it.

## The design record

**The decision.** A rank change is explained exactly, by two identities that
hold for every symbol ranked on both days:

* the score's change is the sum of its parts' changes (each day's parts add
  up to that day's score - ``scoring.apportion``);
* the rank's change is (those that overtook it + those new above it) minus
  (those it passed + those above it before and not on today's list) - each
  day's ranks run 1, 2, 3 ... (E07-S04, and refused otherwise), so every
  place above a stock is one of those or a stock above it on both days.

A change in the score's COMPOSITION - the weights applied, a component
dropped for everyone, the trend's timeframes - moves every score with no
change in any stock, and is reported once, for the day: the weekly trend
arrives when the store holds 50 sealed weeks (late December 2026), the hourly
with E03-S03, the catalyst with E08.

**The alternatives rejected.** Re-reading yesterday's inputs to explain
yesterday: a later corporate action re-adjusts the bars and a config change
re-weights them - the record of the morning is what was stored that morning.
Explaining a rank by its own score alone: a stock whose score did not move
can still fall, and the reason is who moved past it. Assuming ranks follow
scores: the AI may re-rank within the shortlist (E11-S06), so ranks are
explained as given.

**The failure it prevents.** A rank change blamed on a stock when the score's
make-up changed; an explanation whose numbers do not add up; a stored row's
key order (JSONB orders keys by length) reordering an explanation; a list
with a gap, or two days' standings mixed in one, explained as though whole.

**What would make this wrong.** If E11-S08 stores only the shortlist,
yesterday's list is its top N: a stock from below yesterday's cut is "not on
the earlier list" although it was ranked - the identities hold for the lists
given, and say no more than they were given.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from algotrader.common.enums import Timeframe
from algotrader.common.text import one_safe_line
from algotrader.premarket.scoring import Breakdown, Component, Part
from algotrader.premarket.shortlist import Ranked

__all__ = [
    "NAMES",
    "NOT_RANKED",
    "Composition",
    "DayChange",
    "ExplainError",
    "Left",
    "Move",
    "PartChange",
    "Standing",
    "compare",
    "describe",
    "explain",
    "standings",
]

#: Why a stock on the earlier list is not on today's, when nothing better is known.
NOT_RANKED: Final = "not ranked today"
#: How many symbols a line names before it counts the rest.
NAMES: Final = 3
#: The most standings a day may hold. A day's list is at most its universe -
#: the Nifty 500 at the largest named base - and a comparison does work in the
#: square of it: a list past this is not a plan, and is refused.
MAX_STANDINGS: Final = 2500

_HUNDRED: Final = Decimal(100)


class ExplainError(ValueError):
    """Standings that cannot be compared as given - refused, never guessed.

    Messages name symbols, which come from outside: built through
    ``one_safe_line`` here, once."""

    def __init__(self, message: str) -> None:
        super().__init__(one_safe_line(message))


def _counted(points: Decimal | None) -> Decimal:
    """A part as the score counted it. ``None`` is a component dropped for
    every candidate that day - counted for no one, which is 0 in the sum; a
    lacking reading already carries its 0 as points."""
    return points if points is not None else Decimal(0)


def _pct(weight: Decimal | None) -> str:
    """A weight as the percentage stored (four places, trailing zeros off):
    16.6667%, not 16.67% - a part apportioned down to 16.66 must not read as
    1.0000 x 16.67%."""
    if weight is None:
        return "not counted"
    return f"{(weight * _HUNDRED).normalize():f}%"


def _signed(number: Decimal) -> str:
    return f"{number:+}"


def _names(symbols: Sequence[str], limit: int) -> str:
    shown = ", ".join(symbols[:limit])
    rest = len(symbols) - limit
    return f"{shown} and {rest} more" if rest > 0 else shown


def _timeframes(timeframes: Sequence[Timeframe]) -> str:
    return ", ".join(tf.value for tf in timeframes) or "no timeframe"


# ---------------------------------------------------------------------------
# One score
# ---------------------------------------------------------------------------


def _reading(value: Decimal | None) -> str:
    return "no reading" if value is None else f"reading {value}"


def _part_line(component: Component, part: Part) -> str:
    name = component.value
    if part.weight is None or part.points is None:
        return f"  {name}: not counted for any candidate ({_reading(part.value)}) - {part.why}"
    if part.value is None:
        return (
            f"  {name}: {part.points} points, no reading (counts as 0) x weight "
            f"{_pct(part.weight)} - {part.why}"
        )
    return (
        f"  {name}: {part.points} points, {_reading(part.value)} x weight "
        f"{_pct(part.weight)} - {part.why}"
    )


def explain(symbol: str, breakdown: Breakdown) -> tuple[str, ...]:
    """One score in words: a header, then each component in ``Component``
    order - its points, its reading x its weight, and why. The points add up
    to the score exactly (each rounded to two places so that they do); a
    component the stock lacks counts as 0; one dropped for everyone, or every
    component of a score that could not be made, was not counted. At most
    seven lines, each one safe line."""
    if breakdown.score is None:
        head = f"{symbol}: no score - {breakdown.reason}"
    else:
        direction = "no direction" if breakdown.direction is None else breakdown.direction.value
        head = (
            f"{symbol}: {breakdown.score} {direction}, the trend read on "
            f"{_timeframes(breakdown.timeframes)}"
        )
    lines = [head, *(_part_line(c, p) for c, p in breakdown.parts.items())]
    return tuple(one_safe_line(line) for line in lines)


# ---------------------------------------------------------------------------
# A day against the day before
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Standing:
    """A stock's place on one day's list: its rank and its record. Holding
    one proves it has a score and a direction, as a plan candidate does."""

    rank: int
    breakdown: Breakdown

    def __post_init__(self) -> None:
        if isinstance(self.rank, bool) or not isinstance(self.rank, int) or self.rank < 1:
            raise ExplainError(f"a rank is a whole number from 1, not {self.rank!r}")
        if not isinstance(self.breakdown, Breakdown):
            raise ExplainError("a standing holds a Breakdown")
        if self.breakdown.score is None or self.breakdown.direction is None:
            raise ExplainError("a ranked stock has a score and a direction")

    @property
    def score(self) -> Decimal:
        assert self.breakdown.score is not None  # checked at construction
        return self.breakdown.score


def standings(ranked: Iterable[Ranked]) -> dict[str, Standing]:
    """Today's standings from the shortlist: ``Shortlist.ranked`` (everyone
    ranked) or ``Shortlist.shortlisted`` (the top N)."""
    return {r.symbol: Standing(rank=r.rank, breakdown=Breakdown.of(r.score)) for r in ranked}


@dataclass(frozen=True)
class Composition:
    """What a day's scores were made of: the same for every stock that day."""

    #: Each component's weight, ``None`` where dropped (``Component`` order).
    weights: tuple[tuple[Component, Decimal | None], ...]
    dropped: tuple[Component, ...]
    timeframes: tuple[Timeframe, ...]

    @classmethod
    def of(cls, breakdown: Breakdown) -> Composition:
        return cls(
            weights=tuple((c, p.weight) for c, p in breakdown.parts.items()),
            dropped=breakdown.dropped,
            timeframes=breakdown.timeframes,
        )

    def changes_since(self, before: Composition) -> tuple[str, ...]:
        """What moved every score at once, one clause each."""
        out = []
        then = dict(before.weights)
        for component, weight in self.weights:
            if then.get(component) != weight:
                out.append(
                    f"{component.value} weight {_pct(then.get(component))} -> {_pct(weight)}"
                )
        if before.dropped != self.dropped:
            was = ", ".join(c.value for c in before.dropped) or "none"
            now = ", ".join(c.value for c in self.dropped) or "none"
            out.append(f"dropped for everyone: {was} -> {now}")
        if before.timeframes != self.timeframes:
            out.append(
                f"the trend read on {_timeframes(before.timeframes)} -> "
                f"{_timeframes(self.timeframes)}"
            )
        return tuple(out)


@dataclass(frozen=True)
class PartChange:
    component: Component
    before: Part
    after: Part

    @property
    def delta(self) -> Decimal:
        """The change in this component's points - in the score's own sum."""
        return _counted(self.after.points) - _counted(self.before.points)


@dataclass(frozen=True)
class Move:
    """A stock ranked on both days, and every fact its rank change is made of."""

    symbol: str
    before: Standing
    after: Standing
    #: Below it before, above it now (today's rank order).
    overtaken_by: tuple[str, ...]
    #: Above it before, below it now (today's rank order).
    passed: tuple[str, ...]
    #: Above it now, not on the earlier list (today's rank order).
    new_above: tuple[str, ...]
    #: Above it before, not on today's list (the earlier rank order).
    gone_above: tuple[str, ...]

    @property
    def rank_change(self) -> int:
        """Places moved: negative rose, positive fell."""
        return self.after.rank - self.before.rank

    @property
    def score_change(self) -> Decimal:
        return self.after.score - self.before.score

    @property
    def parts(self) -> tuple[PartChange, ...]:
        """Every component's change (``Component`` order); their deltas add up
        to ``score_change`` exactly."""
        before, after = self.before.breakdown.parts, self.after.breakdown.parts
        return tuple(PartChange(c, before[c], after[c]) for c in Component)

    @property
    def movers(self) -> tuple[PartChange, ...]:
        """The components that moved the score, largest first (a tie in
        ``Component`` order)."""
        moved = [p for p in self.parts if p.delta != 0]
        return tuple(sorted(moved, key=lambda p: -abs(p.delta)))


@dataclass(frozen=True)
class Left:
    """A stock on the earlier list and not on today's."""

    symbol: str
    before: Standing
    why: str


@dataclass(frozen=True)
class DayChange:
    """A day's list against the day before's."""

    #: Each day's composition; ``None`` for an empty list.
    before: Composition | None
    after: Composition | None
    #: Ranked on both days (today's rank order).
    moves: tuple[Move, ...]
    #: Today's, not on the earlier list (today's rank order).
    entered: tuple[tuple[str, Standing], ...]
    #: The earlier list's, not on today's (the earlier rank order).
    left: tuple[Left, ...]

    @property
    def composition_changed(self) -> bool:
        return self.before is not None and self.after is not None and self.before != self.after


def _composition(day: str, ranks: Mapping[str, Standing]) -> Composition | None:
    """A day's one composition; refused if its standings disagree or its ranks
    do not run 1, 2, 3 ..."""
    if len(ranks) > MAX_STANDINGS:
        raise ExplainError(f"{day}: {len(ranks)} standings - at most {MAX_STANDINGS}")
    for symbol, standing in ranks.items():
        if not isinstance(symbol, str) or not symbol:
            raise ExplainError(f"{day}: a symbol is non-empty text, not {symbol!r}")
        if not isinstance(standing, Standing):
            raise ExplainError(f"{day}: {symbol} is not a Standing")
    if sorted(s.rank for s in ranks.values()) != list(range(1, len(ranks) + 1)):
        raise ExplainError(f"{day}: ranks must run 1, 2, 3 ... with none shared or skipped")
    kinds = {Composition.of(s.breakdown) for s in ranks.values()}
    if len(kinds) > 1:
        raise ExplainError(
            f"{day}: its standings were scored differently - two days mixed, or a row altered"
        )
    return next(iter(kinds), None)


def compare(
    before: Mapping[str, Standing],
    after: Mapping[str, Standing],
    *,
    excluded: Mapping[str, str] | None = None,
) -> DayChange:
    """Today's list (``after``) against the earlier one (``before``), each a
    symbol -> :class:`Standing` with ranks 1..n. ``excluded`` is today's
    ``Shortlist.excluded``: why a stock that left was not ranked. Pure."""
    then = _composition("the earlier list", before)
    now = _composition("today's list", after)
    # Ranks run 1..n (checked), so a stock's rank - 1 is how many sit above it.
    order_now = sorted(after, key=lambda s: after[s].rank)
    order_then = sorted(before, key=lambda s: before[s].rank)
    moves = []
    for x in (s for s in order_now if s in before):
        b, a = before[x].rank, after[x].rank
        above_now, below_now = order_now[: a - 1], order_now[a:]
        above_then = order_then[: b - 1]
        moves.append(
            Move(
                symbol=x,
                before=before[x],
                after=after[x],
                overtaken_by=tuple(s for s in above_now if s in before and before[s].rank > b),
                passed=tuple(s for s in below_now if s in before and before[s].rank < b),
                new_above=tuple(s for s in above_now if s not in before),
                gone_above=tuple(s for s in above_then if s not in after),
            )
        )
    why = excluded or {}
    return DayChange(
        before=then,
        after=now,
        moves=tuple(moves),
        entered=tuple((s, after[s]) for s in order_now if s not in before),
        left=tuple(
            Left(symbol=s, before=before[s], why=one_safe_line(why.get(s, NOT_RANKED)))
            for s in order_then
            if s not in after
        ),
    )


def _rank_words(change: int) -> str:
    if change < 0:
        return f"up {-change}"
    return f"down {change}" if change > 0 else "unchanged"


def _move_line(move: Move, names: int) -> str:
    b, a = move.before, move.after
    line = (
        f"#{a.rank} {move.symbol} (#{b.rank} before, {_rank_words(move.rank_change)}): "
        f"{b.score} -> {a.score} ({_signed(move.score_change)})"
    )
    movers = move.movers
    if movers:
        line += " = " + ", ".join(
            f"{p.component.value} {_signed(p.delta)}"
            f" ({p.before.value if p.before.value is not None else 'none'}"
            f" -> {p.after.value if p.after.value is not None else 'none'})"
            for p in movers
        )
    if b.breakdown.direction != a.breakdown.direction:
        assert b.breakdown.direction is not None and a.breakdown.direction is not None
        line += f"; {b.breakdown.direction.value} -> {a.breakdown.direction.value}"
    if move.overtaken_by:
        line += f"; overtaken by {_names(move.overtaken_by, names)}"
    if move.passed:
        line += f"; passed {_names(move.passed, names)}"
    if move.new_above:
        line += f"; new above it: {_names(move.new_above, names)}"
    if move.gone_above:
        line += f"; gone from above it: {_names(move.gone_above, names)}"
    return line


def describe(change: DayChange, *, names: int = NAMES) -> tuple[str, ...]:
    """The comparison in words: the composition first if it changed, then
    every stock on today's list in rank order, then those that left. Each
    line one safe line; each list of symbols names at most ``names``."""
    if isinstance(names, bool) or not isinstance(names, int) or names < 1:
        raise ExplainError(f"names is a whole number from 1, not {names!r}")
    lines = []
    if change.composition_changed:
        assert change.before is not None and change.after is not None
        lines.append(
            "the score's make-up changed, moving every score with it: "
            + "; ".join(change.after.changes_since(change.before))
        )
    by_rank: list[tuple[int, str]] = [(m.after.rank, _move_line(m, names)) for m in change.moves]
    for symbol, standing in change.entered:
        direction = standing.breakdown.direction
        assert direction is not None  # a Standing has one
        by_rank.append(
            (
                standing.rank,
                f"#{standing.rank} {symbol}: new, {standing.score} {direction.value} "
                f"(not on the earlier list)",
            )
        )
    lines += [text for _rank, text in sorted(by_rank)]
    lines += [
        f"{gone.symbol}: left (#{gone.before.rank} before, {gone.before.score}) - {gone.why}"
        for gone in change.left
    ]
    return tuple(one_safe_line(line) for line in lines)
