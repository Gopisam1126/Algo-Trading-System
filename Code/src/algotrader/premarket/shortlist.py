"""Ranking and the shortlist: the top N survivors by Tradeability Score (E07-S04).

INDIA_FEATURES_AND_CONFIG.md 5.3: "the top N by score (configurable, default
~15) are passed to the AI deep-synthesis stage ... the hard filters and the
numeric score decide who gets *considered*." The hard filters (E07-S02) say
who survives; E07-S03 scores them; this module orders them and cuts at the
size its caller passes (this module does not read ``universe.shortlist_size``;
the pipeline stage, E11, will pass it). Persisting ``plan_candidate`` rows is the
pipeline's (E11); re-ranking within the shortlist is the AI's (E10).

## The design record

**The decision.** :func:`shortlist` ranks every rankable survivor by score,
highest first, and takes the first ``size``. The order is total and depends on
nothing but the scores: equal scores go to the candidate with fewer
``missing`` components (the one the system assessed more fully), then to the
symbol in ascending code-point order. Ranks run 1, 2, 3 ... with no gaps and
no shared rank, so ``plan_candidate.rank`` orders a plan without ambiguity.

**Who is rankable.** A survivor needs a score and a direction: a plan
candidate stores both (``tradeability_score`` and ``direction_bias`` are NOT
NULL). One without either - no score at all, or a trend with no majority - is
named in ``excluded`` with the reason, never ranked at the bottom with a
stand-in. A candidate with ``missing`` components IS rankable: its score
already counts each one as 0 (E07-S03), so it ranks below an otherwise equal
stock the system could read; refusing it would also refuse, permanently, every
stock in a sector NSE publishes no index for.

**The alternatives rejected.** Python's stable sort on the score alone - its
tie order is the input order, and the input is whatever mapping the caller
built, in whatever order it built it: two runs over the same data could
shortlist different stocks. Shared
ranks for equal scores ("competition ranking") - a cut through a tie then
takes more than N or an arbitrary subset. Padding a short list with
unrankable survivors - a stock with no direction would reach the AI stage with
none.

**The failure it prevents.** A shortlist that changes between two runs over
the same morning's data, so a replay cannot reproduce what the system
considered; a stock the hard filters excluded reaching the AI because its
score was in the mapping (refused: the scores must belong to the survivors).

**What would make this wrong.** If ties at the cut become common - scores are
two decimal places - the symbol order would decide real selections; the
``tied_at_cut`` record shows how often that happens. If E08's catalyst or a
finer score makes ties rare, the tie-breaks stop mattering.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Final

from algotrader.common.text import one_safe_line
from algotrader.premarket.scoring import TradeabilityScore

__all__ = [
    "NOT_SCORED",
    "NO_DIRECTION",
    "Ranked",
    "Shortlist",
    "ShortlistError",
    "rank_key",
    "shortlist",
]

#: Why a survivor is not ranked: the scorer returned nothing for it.
NOT_SCORED: Final = "not scored"
#: Why a survivor is not ranked: its trend has no majority.
NO_DIRECTION: Final = "no direction: the trend has no majority"


class ShortlistError(ValueError):
    """The inputs cannot be shortlisted as given - refused, never guessed.

    Every message names symbols, which come from outside (the instrument
    master, a constituent file), and reaches a log: it is built through
    ``one_safe_line`` here, once, so no raise site can forge a line."""

    def __init__(self, message: str) -> None:
        super().__init__(one_safe_line(message))


def _check_size(size: object) -> None:
    # bool is an int; "15" from an untyped source is not a size.
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise ShortlistError(f"the shortlist size is a whole number from 1, not {size!r}")


def rank_key(score: TradeabilityScore) -> tuple[Decimal, int, str]:
    """The total order: score descending, fewer missing components, symbol."""
    if score.score is None:
        raise ShortlistError(f"{score.symbol} has no score to rank")
    return (-score.score, len(score.missing), score.symbol)


@dataclass(frozen=True)
class Ranked:
    """One rankable survivor and its place. Holding one proves it has a
    score and a direction."""

    rank: int
    score: TradeabilityScore

    def __post_init__(self) -> None:
        if isinstance(self.rank, bool) or not isinstance(self.rank, int) or self.rank < 1:
            raise ShortlistError(f"a rank is a whole number from 1, not {self.rank!r}")
        if self.score.score is None:
            raise ShortlistError(f"{self.score.symbol} has no score; it cannot be ranked")
        if self.score.direction is None:
            raise ShortlistError(f"{self.score.symbol} has no direction; it cannot be ranked")

    @property
    def symbol(self) -> str:
        return self.score.symbol


@dataclass(frozen=True)
class Shortlist:
    """Every rankable survivor in order, the cut, and who was not ranked."""

    #: The shortlist size asked for (``universe.shortlist_size``).
    size: int
    #: Every rankable survivor, rank 1 first - the shortlist and below it.
    ranked: tuple[Ranked, ...]
    #: Survivors that could not be ranked, each with why.
    excluded: Mapping[str, str]
    #: When the cut falls between equal scores: every candidate with the last
    #: shortlisted score, either side of the cut, in rank order. Empty otherwise.
    tied_at_cut: tuple[str, ...]

    def __post_init__(self) -> None:
        _check_size(self.size)
        if [r.rank for r in self.ranked] != list(range(1, len(self.ranked) + 1)):
            raise ShortlistError("ranks must run 1, 2, 3 ... in order")
        keys = [rank_key(r.score) for r in self.ranked]
        if keys != sorted(keys) or len(set(keys)) != len(keys):
            raise ShortlistError("ranked candidates must be in rank_key order, each once")
        if overlap := {r.symbol for r in self.ranked} & set(self.excluded):
            raise ShortlistError(f"both ranked and excluded: {sorted(overlap)}")

    @property
    def shortlisted(self) -> tuple[Ranked, ...]:
        """The first ``size`` - fewer when fewer were rankable."""
        return self.ranked[: self.size]

    @property
    def below_cut(self) -> tuple[Ranked, ...]:
        return self.ranked[self.size :]

    @property
    def shortfall(self) -> int:
        """How many places the rankable survivors could not fill."""
        return max(0, self.size - len(self.ranked))


def shortlist(
    scores: Mapping[str, TradeabilityScore],
    *,
    survivors: Iterable[str],
    size: int,
) -> Shortlist:
    """Rank the survivors by score and cut at ``size``. Pure: no I/O, no clock.

    ``scores`` is :meth:`TradeabilityReader.read`'s result for the survivors.
    A score for a symbol that is not a survivor is refused: the hard filters
    decide who is considered, and a stock they excluded must not be ranked."""
    _check_size(size)
    names = set(survivors)
    if strays := sorted(set(scores) - names):
        raise ShortlistError(f"scores for symbols that are not survivors: {strays[:10]}")
    for key, value in scores.items():
        if value.symbol != key:
            raise ShortlistError(f"the score under {key!r} is {value.symbol!r}'s")
    excluded: dict[str, str] = {}
    rankable: list[TradeabilityScore] = []
    for symbol in sorted(names):
        s = scores.get(symbol)
        if s is None:
            excluded[symbol] = NOT_SCORED
        elif s.score is None:
            excluded[symbol] = one_safe_line(s.reason) if s.reason else NOT_SCORED
        elif s.direction is None:
            excluded[symbol] = NO_DIRECTION
        else:
            rankable.append(s)
    rankable.sort(key=rank_key)
    ranked = tuple(Ranked(rank=i, score=s) for i, s in enumerate(rankable, 1))
    tied: tuple[str, ...] = ()
    if 0 < size < len(ranked):
        last = ranked[size - 1].score.score
        if ranked[size].score.score == last:
            tied = tuple(r.symbol for r in ranked if r.score.score == last)
    return Shortlist(
        size=size,
        ranked=ranked,
        excluded=MappingProxyType(excluded),
        tied_at_cut=tied,
    )
