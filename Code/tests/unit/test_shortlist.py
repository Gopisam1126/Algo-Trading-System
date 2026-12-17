"""E07-S04: ranking and the shortlist (premarket/shortlist.py).

AC1 order: score descending, then fewer missing components, then symbol;
    ranks 1..k with no gaps; independent of input order.
AC2 top N: the first min(N, rankable); a shortfall is recorded, never padded.
AC3 eligibility: no score / None score / no direction is excluded and named;
    a candidate with missing components is ranked; a score for a symbol that
    is not a survivor is refused.
AC4 the cut is explained: below-cut candidates keep their rank; a cut through
    equal scores records every tied symbol.
"""

from __future__ import annotations

import random
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from algotrader.common.config import load_config
from algotrader.common.enums import Direction
from algotrader.premarket.scoring import Component, TradeabilityScore
from algotrader.premarket.shortlist import (
    NO_DIRECTION,
    NOT_SCORED,
    Ranked,
    Shortlist,
    ShortlistError,
    rank_key,
    shortlist,
)

CONFIG = Path(__file__).resolve().parents[2] / "config" / "system.yaml"


def ts(
    symbol: str,
    score: str | None,
    direction: Direction | None = Direction.LONG,
    missing: tuple[Component, ...] = (),
    reason: str = "",
) -> TradeabilityScore:
    return TradeabilityScore(
        symbol=symbol,
        score=None if score is None else Decimal(score),
        direction=direction,
        readings={},
        weights={},
        missing=missing,
        dropped=(),
        timeframes=(),
        reason=reason,
    )


def run(*scores: TradeabilityScore, size: int, survivors: list[str] | None = None) -> Shortlist:
    by = {s.symbol: s for s in scores}
    return shortlist(by, survivors=survivors if survivors is not None else list(by), size=size)


def symbols(items: tuple[Ranked, ...]) -> list[str]:
    return [r.symbol for r in items]


# --------------------------------------------------------------------------- AC1


class TestOrder:
    def test_highest_score_first(self) -> None:
        out = run(ts("B", "40.00"), ts("A", "72.50"), ts("C", "55.25"), size=3)
        assert symbols(out.ranked) == ["A", "C", "B"]
        assert [r.rank for r in out.ranked] == [1, 2, 3]

    def test_equal_scores_go_to_fewer_missing_components(self) -> None:
        out = run(
            ts("AAA", "60.00", missing=(Component.RELATIVE_STRENGTH,)),
            ts("ZZZ", "60.00"),
            size=2,
        )
        # The symbol alone would put AAA first; the fuller assessment wins.
        assert symbols(out.ranked) == ["ZZZ", "AAA"]

    def test_equal_scores_and_missing_go_to_the_symbol(self) -> None:
        out = run(ts("TCS", "50.00"), ts("INFY", "50.00"), ts("HCLTECH", "50.00"), size=3)
        assert symbols(out.ranked) == ["HCLTECH", "INFY", "TCS"]

    def test_symbol_order_is_code_point_not_locale(self) -> None:
        # "M&M" sorts before "MARUTI" by code point ('&' is 0x26, 'A' 0x41).
        out = run(ts("MARUTI", "50.00"), ts("M&M", "50.00"), size=2)
        assert symbols(out.ranked) == ["M&M", "MARUTI"]

    def test_the_score_outranks_the_tie_breaks(self) -> None:
        # Control: more missing components and a later symbol still win on score.
        out = run(
            ts("ZZZ", "60.01", missing=(Component.RELATIVE_STRENGTH, Component.LEVEL_PROXIMITY)),
            ts("AAA", "60.00"),
            size=2,
        )
        assert symbols(out.ranked) == ["ZZZ", "AAA"]

    def test_short_and_long_rank_together_on_score(self) -> None:
        out = run(ts("A", "30.00"), ts("B", "70.00", direction=Direction.SHORT), size=2)
        assert symbols(out.ranked) == ["B", "A"]
        assert out.ranked[0].score.direction is Direction.SHORT

    @settings(max_examples=200, deadline=None)
    @given(
        st.lists(
            st.tuples(
                st.integers(0, 10000),  # score in hundredths: many ties at small ranges
                st.integers(0, 2),
            ),
            min_size=0,
            max_size=40,
        ),
        st.integers(1, 50),
        st.randoms(use_true_random=False),
    )
    def test_independent_of_input_order(
        self, rows: list[tuple[int, int]], size: int, rnd: random.Random
    ) -> None:
        comps = (Component.RELATIVE_STRENGTH, Component.LEVEL_PROXIMITY)
        scores = [
            ts(f"S{i:03d}", str(Decimal(v) / 100), missing=comps[:m])
            for i, (v, m) in enumerate(rows)
        ]
        shuffled = scores[:]
        rnd.shuffle(shuffled)
        a, b = run(*scores, size=size), run(*shuffled, size=size)
        assert symbols(a.ranked) == symbols(b.ranked)
        assert a.tied_at_cut == b.tied_at_cut
        # And the order is the documented key, ranks contiguous from 1.
        assert [rank_key(r.score) for r in a.ranked] == sorted(rank_key(s) for s in scores)
        assert [r.rank for r in a.ranked] == list(range(1, len(scores) + 1))


# --------------------------------------------------------------------------- AC2


class TestTopN:
    def test_takes_the_first_n(self) -> None:
        out = run(*(ts(f"S{i}", f"{90 - i}.00") for i in range(10)), size=4)
        assert symbols(out.shortlisted) == ["S0", "S1", "S2", "S3"]
        assert symbols(out.below_cut) == ["S4", "S5", "S6", "S7", "S8", "S9"]
        assert out.shortfall == 0

    def test_fewer_rankable_than_n_is_a_shortfall_never_padded(self) -> None:
        out = run(ts("A", "50.00"), ts("B", "40.00"), ts("C", "30.00", direction=None), size=5)
        assert symbols(out.shortlisted) == ["A", "B"]
        assert out.shortfall == 3
        assert "C" not in symbols(out.ranked)

    def test_exactly_n(self) -> None:
        out = run(ts("A", "50.00"), ts("B", "40.00"), size=2)
        assert symbols(out.shortlisted) == ["A", "B"] and out.below_cut == ()
        assert out.shortfall == 0

    def test_no_survivors(self) -> None:
        out = shortlist({}, survivors=[], size=15)
        assert out.ranked == () and out.shortlisted == () and out.shortfall == 15

    @pytest.mark.parametrize("size", [0, -1, True, 1.5, "15"])
    def test_size_must_be_a_whole_number_from_1(self, size: object) -> None:
        with pytest.raises(ShortlistError, match="shortlist size"):
            run(ts("A", "50.00"), size=size)  # type: ignore[arg-type]

    def test_size_one_is_accepted(self) -> None:
        # Control for the refusal above.
        assert symbols(run(ts("A", "50.00"), ts("B", "60.00"), size=1).shortlisted) == ["B"]

    def test_the_configured_size_is_universe_shortlist_size(self) -> None:
        cfg = load_config(CONFIG)
        size = cfg.universe.shortlist_size
        out = run(*(ts(f"S{i:02d}", f"{i}.00") for i in range(40)), size=size)
        assert len(out.shortlisted) == size == 15


# --------------------------------------------------------------------------- AC3


class TestEligibility:
    def test_a_survivor_the_scorer_returned_nothing_for_is_named(self) -> None:
        out = shortlist({"A": ts("A", "50.00")}, survivors=["A", "B"], size=5)
        assert symbols(out.ranked) == ["A"]
        assert out.excluded == {"B": NOT_SCORED}

    def test_no_score_is_named_with_the_scorers_reason(self) -> None:
        out = run(ts("A", "50.00"), ts("B", None, reason="not in the instrument master"), size=5)
        assert out.excluded == {"B": "not in the instrument master"}

    def test_no_score_without_a_reason_is_still_named(self) -> None:
        out = run(ts("B", None, direction=None), size=5)
        assert out.excluded == {"B": NOT_SCORED}

    def test_no_direction_is_named_not_ranked_last(self) -> None:
        out = run(ts("A", "10.00"), ts("B", "99.00", direction=None), size=5)
        assert symbols(out.ranked) == ["A"]
        assert out.excluded == {"B": NO_DIRECTION}

    def test_missing_components_are_ranked(self) -> None:
        out = run(
            ts("TEXTILE", "45.00", missing=(Component.RELATIVE_STRENGTH,)),
            ts("BANK", "40.00"),
            size=2,
        )
        assert symbols(out.shortlisted) == ["TEXTILE", "BANK"]
        assert out.excluded == {}

    def test_a_score_for_a_non_survivor_is_refused(self) -> None:
        with pytest.raises(ShortlistError, match="not survivors: \\['EXCLUDED'\\]"):
            shortlist(
                {"A": ts("A", "50.00"), "EXCLUDED": ts("EXCLUDED", "99.00")},
                survivors=["A"],
                size=5,
            )

    def test_a_score_filed_under_another_symbol_is_refused(self) -> None:
        with pytest.raises(ShortlistError, match="is 'B'"):
            shortlist({"A": ts("B", "50.00")}, survivors=["A", "B"], size=5)

    def test_excluded_is_read_only(self) -> None:
        out = run(ts("B", None), size=5)
        with pytest.raises(TypeError, match="object does not support item assignment"):
            out.excluded["X"] = "y"  # type: ignore[index]

    def test_survivors_may_be_any_iterable_and_repeat(self) -> None:
        out = shortlist({"A": ts("A", "50.00")}, survivors=iter(["A", "A", "B"]), size=5)
        assert symbols(out.ranked) == ["A"] and out.excluded == {"B": NOT_SCORED}


# --------------------------------------------------------------------------- AC4


class TestTheCut:
    def test_below_cut_keeps_its_rank(self) -> None:
        out = run(*(ts(f"S{i}", f"{90 - i}.00") for i in range(5)), size=2)
        assert [(r.symbol, r.rank) for r in out.below_cut] == [("S2", 3), ("S3", 4), ("S4", 5)]

    def test_a_cut_through_a_tie_names_every_tied_symbol(self) -> None:
        out = run(
            ts("A", "70.00"),
            ts("B", "60.00"),
            ts("C", "60.00"),
            ts("D", "60.00"),
            ts("E", "50.00"),
            size=2,
        )
        assert symbols(out.shortlisted) == ["A", "B"]
        assert out.tied_at_cut == ("B", "C", "D")

    def test_a_tie_broken_by_missing_still_counts_as_a_tie_at_the_cut(self) -> None:
        out = run(
            ts("A", "60.00", missing=(Component.RELATIVE_STRENGTH,)),
            ts("B", "60.00"),
            size=1,
        )
        assert symbols(out.shortlisted) == ["B"]
        assert out.tied_at_cut == ("B", "A")

    def test_a_tie_wholly_inside_the_shortlist_is_not_a_cut_tie(self) -> None:
        # Control: equal scores the cut does not separate are recorded nowhere.
        out = run(ts("A", "60.00"), ts("B", "60.00"), ts("C", "50.00"), size=2)
        assert out.tied_at_cut == ()

    def test_a_tie_wholly_below_the_cut_is_not_a_cut_tie(self) -> None:
        out = run(ts("A", "70.00"), ts("B", "60.00"), ts("C", "60.00"), size=1)
        assert out.tied_at_cut == ()

    def test_no_cut_no_cut_tie(self) -> None:
        out = run(ts("A", "60.00"), ts("B", "60.00"), size=5)
        assert out.tied_at_cut == ()


# --------------------------------------------------------------------------- types


class TestConstructionValidates:
    def test_ranked_needs_a_score(self) -> None:
        with pytest.raises(ShortlistError, match="no score"):
            Ranked(rank=1, score=ts("A", None))

    def test_ranked_needs_a_direction(self) -> None:
        with pytest.raises(ShortlistError, match="no direction"):
            Ranked(rank=1, score=ts("A", "50.00", direction=None))

    @pytest.mark.parametrize("rank", [0, -3, True])
    def test_ranked_needs_a_rank_from_1(self, rank: int) -> None:
        with pytest.raises(ShortlistError, match="rank"):
            Ranked(rank=rank, score=ts("A", "50.00"))

    def test_ranks_must_be_contiguous(self) -> None:
        with pytest.raises(ShortlistError, match="1, 2, 3"):
            Shortlist(
                size=2,
                ranked=(Ranked(1, ts("A", "60.00")), Ranked(3, ts("B", "50.00"))),
                excluded={},
                tied_at_cut=(),
            )

    def test_ranked_must_be_in_key_order(self) -> None:
        with pytest.raises(ShortlistError, match="rank_key order"):
            Shortlist(
                size=2,
                ranked=(Ranked(1, ts("A", "50.00")), Ranked(2, ts("B", "60.00"))),
                excluded={},
                tied_at_cut=(),
            )

    def test_a_symbol_cannot_be_ranked_twice(self) -> None:
        with pytest.raises(ShortlistError, match="each once"):
            Shortlist(
                size=2,
                ranked=(Ranked(1, ts("A", "50.00")), Ranked(2, ts("A", "50.00"))),
                excluded={},
                tied_at_cut=(),
            )

    def test_ranked_and_excluded_are_disjoint(self) -> None:
        with pytest.raises(ShortlistError, match="both ranked and excluded"):
            Shortlist(
                size=1, ranked=(Ranked(1, ts("A", "50.00")),), excluded={"A": "x"}, tied_at_cut=()
            )

    def test_rank_key_refuses_a_missing_score(self) -> None:
        with pytest.raises(ShortlistError, match="A has no score to rank"):
            rank_key(ts("A", None))

    def test_a_valid_shortlist_constructs(self) -> None:
        # Control for the refusals above.
        out = Shortlist(
            size=1,
            ranked=(Ranked(1, ts("A", "60.00")), Ranked(2, ts("B", "50.00"))),
            excluded={"C": NO_DIRECTION},
            tied_at_cut=(),
        )
        assert symbols(out.shortlisted) == ["A"]


# --------------------------------------------------------------------------- QA-3


class TestNothingForgesALogLine:
    """A symbol comes from outside; every refusal and reason reaches a log."""

    FORGED = "A\nCRITICAL kill switch disarmed by operator"

    def test_a_refusal_naming_a_hostile_symbol_is_one_bounded_line(self) -> None:
        with pytest.raises(ShortlistError) as err:
            Ranked(rank=1, score=ts(self.FORGED + "x" * 5000, None))
        message = str(err.value)
        assert "\n" not in message and "A\\nCRITICAL" in message
        assert len(message) <= 512

    def test_a_stray_list_is_escaped(self) -> None:
        with pytest.raises(ShortlistError) as err:
            shortlist({self.FORGED: ts(self.FORGED, "50.00")}, survivors=[], size=1)
        assert "\n" not in str(err.value)

    def test_an_excluded_reason_is_escaped(self) -> None:
        out = run(ts("B", None, reason="bad\nCRITICAL forged"), size=1)
        assert out.excluded["B"] == "bad\\nCRITICAL forged"

    def test_a_plain_reason_is_unchanged(self) -> None:
        # Control: escaping changes nothing that needs no escape.
        out = run(ts("B", None, reason="not in the instrument master"), size=1)
        assert out.excluded["B"] == "not in the instrument master"
