"""E07-S05: score explainability - the parts, the record, the words, and the day before.

Every score here is made by the real path (``tradeability``, then
``shortlist``), never written by hand, so a test cannot explain a score the
scorer would not produce.
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from algotrader.common.config import ScoringWeights
from algotrader.common.enums import Direction, Timeframe
from algotrader.premarket.explain import (
    NOT_RANKED,
    Composition,
    ExplainError,
    Standing,
    compare,
    describe,
    explain,
    standings,
)
from algotrader.premarket.relative_strength import NOT_IN_MASTER, Strength
from algotrader.premarket.scoring import (
    Breakdown,
    BreakdownError,
    Component,
    Part,
    ScoreInputs,
    TradeabilityScore,
    apportion,
    tradeability,
)
from algotrader.premarket.shortlist import NO_DIRECTION, Shortlist, shortlist

D = Decimal
W, DAY, H = Timeframe.W1, Timeframe.D1, Timeframe.H1
S1, S2 = dt.date(2026, 12, 2), dt.date(2026, 12, 3)
WEIGHTS = ScoringWeights()
CENT = D("0.01")
TREND, RS, VOL, VOLUME, LEVEL, NEWS = (
    Component.TREND_ALIGNMENT,
    Component.RELATIVE_STRENGTH,
    Component.VOLATILITY_FITNESS,
    Component.VOLUME_EXPANSION,
    Component.LEVEL_PROXIMITY,
    Component.CATALYST_NEWS,
)


def _strength(score: str | None) -> Strength:
    return Strength(
        symbol="X",
        sector="Information Technology",
        index="Nifty IT",
        stock_vs_sector=None,
        sector_vs_benchmark=None,
        stock_score=None,
        sector_score=None,
        score=None if score is None else D(score),
        reason="" if score is not None else "no index for the sector",
    )


def _inputs(
    symbol: str,
    session: dt.date,
    *,
    trend: int | None = 1,
    hourly: int | None = None,
    atr: str | None = "3",
    close: str = "100",
    ratio: str | None = "1",
    levels: tuple[str, ...] = ("100",),
) -> ScoreInputs:
    return ScoreInputs(
        symbol=symbol,
        last_session=session,
        trend={W: None, DAY: trend, H: hourly},
        close=D(close),
        atr=None if atr is None else D(atr),
        volume_ratio=None if ratio is None else D(ratio),
        levels=tuple(D(x) for x in levels),
    )


def _scores(
    specs: dict[str, dict[str, Any]],
    session: dt.date,
    *,
    weights: ScoringWeights = WEIGHTS,
    catalysts: dict[str, Decimal | None] | None = None,
) -> dict[str, TradeabilityScore]:
    """``specs``: symbol -> _inputs' keywords, plus ``rs`` (default "0.8")."""
    inputs = {
        s: _inputs(s, session, **{k: v for k, v in spec.items() if k != "rs"})
        for s, spec in specs.items()
    }
    strengths = {s: _strength(spec.get("rs", "0.8")) for s, spec in specs.items()}
    return tradeability(
        inputs, session=session, weights=weights, strengths=strengths, catalysts=catalysts
    )


def _day(specs: dict[str, dict[str, Any]], session: dt.date, **kw: Any) -> Shortlist:
    return shortlist(_scores(specs, session, **kw), survivors=list(specs), size=10)


# The worked example: catalyst dropped, the trend read on 1d alone, so the five
# others carry 25/90, 20/90, 15/90 x 3 of the score.
A = {"rs": "0.8"}  # trend 1, RS 0.8, ATR 3% (band 1), volume 1x (0.5), at a level (1)


# ---------------------------------------------------------------------------
# AC1 - each component's points, adding up to the score exactly
# ---------------------------------------------------------------------------


class TestApportion:
    def test_the_parts_add_up_to_the_total(self) -> None:
        third = D(100) / D(3)
        out = apportion({"a": third, "b": third, "c": third}, D("100.00"), CENT)
        assert out == {"a": D("33.34"), "b": D("33.33"), "c": D("33.33")}

    def test_a_tie_goes_to_the_earlier_key(self) -> None:
        half = D("0.005")
        assert apportion({"x": half, "y": half}, CENT, CENT) == {"x": CENT, "y": D("0.00")}
        assert apportion({"y": half, "x": half}, CENT, CENT) == {"y": CENT, "x": D("0.00")}

    def test_the_largest_remainder_goes_first(self) -> None:
        out = apportion({"a": D("1.004"), "b": D("1.007"), "c": D("1.001")}, D("3.01"), CENT)
        assert out == {"a": D("1.00"), "b": D("1.01"), "c": D("1.00")}

    def test_a_part_with_nothing_to_round_is_never_raised(self) -> None:
        out = apportion({"zero": D(0), "a": D("0.006"), "b": D("0.006")}, CENT, CENT)
        assert out == {"zero": D("0.00"), "a": CENT, "b": D("0.00")}

    def test_more_owed_than_parts_can_take_is_refused(self) -> None:
        with pytest.raises(ValueError, match="cannot be apportioned"):
            apportion({"a": D(1), "b": D("0.5")}, D("1.51"), CENT)

    def test_owing_less_than_nothing_is_refused(self) -> None:
        with pytest.raises(ValueError, match="cannot be apportioned"):
            apportion({"a": D("2.5")}, D("2.49"), CENT)

    def test_a_total_off_the_step_is_refused(self) -> None:
        with pytest.raises(ValueError, match="whole number"):
            apportion({"a": D("1.005")}, D("1.005"), CENT)

    @settings(max_examples=300, deadline=None)
    @given(st.lists(st.decimals(min_value=0, max_value=60, places=6), min_size=1, max_size=6))
    def test_any_parts_rounded_to_their_sum(self, values: list[Decimal]) -> None:
        exact = dict(enumerate(values))
        total = sum(values, D(0)).quantize(CENT, rounding=ROUND_HALF_UP)
        out = apportion(exact, total, CENT)
        assert sum(out.values(), D(0)) == total
        for k, v in exact.items():
            assert abs(out[k] - v) < CENT and out[k] == out[k].quantize(CENT)
            if v == v.quantize(CENT):  # nothing to round: left exactly as it is
                assert out[k] == v


class TestThePoints:
    def test_the_worked_example(self) -> None:
        """Exact parts 27.7778 + 17.7778 + 16.6667 + 8.3333 + 16.6667 =
        87.2222: rounded one by one they make 87.23, one cent over the score
        (87.22). The largest remainders get the three cents owed - trend and
        relative strength (0.0078), then volatility before level (0.0067, a
        tie: the earlier component)."""
        score = _scores({"A": A}, S2)["A"]
        assert score.score == D("87.22")
        assert dict(score.points()) == {
            TREND: D("27.78"),
            RS: D("17.78"),
            VOL: D("16.67"),
            VOLUME: D("8.33"),
            LEVEL: D("16.66"),
        }

    def test_a_lacking_component_is_zero_and_a_dropped_one_has_no_part(self) -> None:
        score = _scores({"A": A, "N": {"rs": None}}, S2)["N"]
        assert score.missing == (RS,) and score.dropped == (NEWS,)
        points = score.points()
        assert points[RS] == 0 and NEWS not in points
        assert sum(points.values()) == score.score

    def test_no_score_no_points(self) -> None:
        only_news = ScoringWeights(
            trend_alignment=D(0),
            relative_strength=D(0),
            volatility_fitness=D(0),
            volume_expansion=D(0),
            level_proximity=D(0),
            catalyst_news=D(1),
        )
        score = _scores({"A": A}, S2, weights=only_news)["A"]
        assert score.score is None and dict(score.points()) == {}

    def test_the_points_cannot_be_rewritten(self) -> None:
        points = _scores({"A": A}, S2)["A"].points()
        with pytest.raises(TypeError, match="object does not support item assignment"):
            points[TREND] = D(0)  # type: ignore[index]

    @settings(max_examples=200, deadline=None)
    @given(
        st.lists(st.integers(0, 1000), min_size=5, max_size=5),
        st.lists(
            st.tuples(
                st.sampled_from([1, -1, 0, None]),
                st.sampled_from([1, -1, None]),
                st.decimals(min_value=D("0.5"), max_value=D(9), places=2),
                st.decimals(min_value=D("0.2"), max_value=D(4), places=2),
                st.one_of(st.none(), st.decimals(min_value=0, max_value=1, places=4)),
                st.one_of(st.none(), st.decimals(min_value=0, max_value=1, places=4)),
            ),
            min_size=1,
            max_size=6,
        ),
    )
    def test_every_score_is_the_sum_of_its_parts(self, cuts: list[int], rows: list[Any]) -> None:
        """Any valid weights (each 0-1, together 1), any readings, with and
        without the catalyst and the hourly: the parts add up to the score,
        each within a cent of reading x weight x 100."""
        edges = sorted(cuts)
        shares = [b - a for a, b in zip([0, *edges], [*edges, 1000], strict=True)]
        weights = ScoringWeights(
            **{c.value: D(s) / D(1000) for c, s in zip(Component, shares, strict=True)}
        )
        inputs = {
            f"S{i}": _inputs(f"S{i}", S2, trend=t, hourly=h, atr=str(a), ratio=str(r))
            for i, (t, h, a, r, _rs, _news) in enumerate(rows)
        }
        strengths = {
            f"S{i}": _strength(None if rs is None else str(rs))
            for i, (*_, rs, _news) in enumerate(rows)
        }
        catalysts = {f"S{i}": news for i, (*_, news) in enumerate(rows)}
        scores = tradeability(
            inputs, session=S2, weights=weights, strengths=strengths, catalysts=catalysts
        )
        assert set(scores) == set(inputs)  # every candidate is scored
        for score in scores.values():
            points = score.points()
            if score.score is None:
                assert dict(points) == {}
                continue
            assert sum(points.values(), D(0)) == score.score
            assert set(points) == set(score.weights)
            for c, p in points.items():
                value = score.readings[c].value
                exact = score.weights[c] * (value if value is not None else D(0)) * 100
                assert D(0) <= p and abs(p - exact) < CENT and p == p.quantize(CENT)
                if value is None:
                    assert p == 0
            # And the record holds the same numbers, consistently.
            assert Breakdown.parse(json.loads(json.dumps(score.breakdown()))) == Breakdown.of(score)


# ---------------------------------------------------------------------------
# AC2 - the record: stored, read back, and refused unless consistent
# ---------------------------------------------------------------------------


def _payload() -> dict[str, Any]:
    return json.loads(json.dumps(_scores({"A": A}, S2)["A"].breakdown()))


class TestTheRecord:
    def test_it_round_trips_exactly(self) -> None:
        score = _scores({"A": A, "N": {"rs": None}}, S2)["N"]
        record = Breakdown.of(score)
        stored = json.loads(json.dumps(record.to_json()))
        assert Breakdown.parse(stored) == record
        assert Breakdown.parse(stored).to_json() == stored  # string for string

    def test_the_stored_key_order_changes_nothing(self) -> None:
        """JSONB returns keys ordered by length, not as written: the parse and
        the words keep the components' own order."""
        payload = _payload()
        shuffled = {k: payload[k] for k in reversed(list(payload))}
        shuffled["components"] = {
            name: dict(reversed(list(part.items())))
            for name, part in sorted(payload["components"].items(), key=lambda kv: len(kv[0]))
        }
        parsed = Breakdown.parse(shuffled)
        assert list(parsed.parts) == list(Component)
        assert parsed == Breakdown.parse(payload)
        assert explain("A", parsed) == explain("A", Breakdown.parse(payload))

    def test_a_parts_sum_off_by_a_cent_is_refused(self) -> None:
        """Volume's 8.33 sits below its exact 8.3333: 8.34 is still within a
        cent of reading x weight - so only the SUM check can refuse it."""
        payload = _payload()
        payload["components"]["volume_expansion"]["points"] = "8.34"
        with pytest.raises(BreakdownError, match=r"add up to 87\.23, not the score 87\.22"):
            Breakdown.parse(payload)

    def test_a_part_more_than_a_cent_from_its_product_is_refused(self) -> None:
        """8.35 is 0.0167 from 0.5000 x 16.6667: the PART check refuses it,
        before the sum - a wider slack would let the sum check answer."""
        payload = _payload()
        payload["components"]["volume_expansion"]["points"] = "8.35"
        with pytest.raises(BreakdownError, match=r"8\.35 points is not 0\.5000 x"):
            Breakdown.parse(payload)

    def test_the_lists_keep_the_enums_order(self) -> None:
        """A list written in another order reads back in the enums' order."""
        day = _scores({"A": {"hourly": 1}, "M": {"hourly": 1, "rs": None, "ratio": None}}, S2)
        payload = json.loads(json.dumps(day["M"].breakdown()))
        assert payload["timeframes"] == ["1d", "1h"]
        assert payload["missing"] == ["relative_strength", "volume_expansion"]
        reordered = {
            **payload,
            "timeframes": ["1h", "1d"],
            "missing": ["volume_expansion", "relative_strength"],
        }
        record = Breakdown.parse(reordered)
        assert record.timeframes == (DAY, H) and record.missing == (RS, VOLUME)
        assert record == Breakdown.parse(payload)

    def test_a_weight_that_breaks_the_sum_of_weights_is_refused(self) -> None:
        """Change only a weight whose reading earns no points, so no part
        check can see it: the weights' own sum must."""
        payload = _scores({"A": {"levels": ("130",)}}, S2)["A"].breakdown()
        assert payload["components"]["level_proximity"]["points"] == "0.00"
        payload["components"]["level_proximity"]["weight"] = "0.300000"
        with pytest.raises(BreakdownError, match="weights add up to"):
            Breakdown.parse(payload)

    @pytest.mark.parametrize(
        ("path", "bad", "message"),
        [
            (("components", "trend_alignment", "points"), "20.00", r"is not 1\.0000 x"),
            (("components", "trend_alignment", "value"), "1.5", "0 to 1"),
            (("components", "trend_alignment", "value"), 1, "stored as a string"),
            (("components", "trend_alignment", "value"), 0.5, "stored as a string"),
            (("components", "trend_alignment", "value"), True, "stored as a string"),
            (("components", "trend_alignment", "value"), "NaN", "finite decimal"),
            (("components", "trend_alignment", "value"), "Infinity", "finite decimal"),
            (("components", "trend_alignment", "value"), "abc", "not a number"),
            (("components", "trend_alignment", "value"), "0.12345", "at most 4 places"),
            (("components", "trend_alignment", "weight"), "-0.1", "0 to 1"),
            (("components", "trend_alignment", "why"), 7, "why is text"),
            (("score",), "87.223", "at most 2 places"),
            (("score",), "101", "0 to 100"),
            (("score",), 87.22, "stored as a string"),
            (("direction",), "UP", "unknown name"),
            (("timeframes",), ["1m"], "some of 1w, 1d, 1h"),
            (("timeframes",), ["1d", "1d"], "some of 1w, 1d, 1h"),
            (("timeframes",), "1d", "is a list"),
            (("missing",), ["relative_strength"], "missing must name"),
            (("dropped",), [], "dropped must name"),
            (("dropped",), ["catalyst_news", "catalyst_news"], "each once"),
            (("dropped",), ["catalyst_news"] * 7, "names more than the 6 there are"),
            (("reason",), None, "reason is text"),
            (("components",), [], "components is an object"),
        ],
    )
    def test_a_record_this_code_did_not_write_is_refused(
        self, path: tuple[str, ...], bad: object, message: str
    ) -> None:
        payload = _payload()
        target = payload
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = bad
        with pytest.raises(BreakdownError, match=message):
            Breakdown.parse(payload)

    def test_an_unknown_component_is_refused(self) -> None:
        payload = _payload()
        payload["components"]["momentum"] = payload["components"].pop("catalyst_news")
        with pytest.raises(BreakdownError, match="unknown name 'momentum'"):
            Breakdown.parse(payload)

    def test_an_absent_component_is_refused(self) -> None:
        payload = _payload()
        del payload["components"]["catalyst_news"]
        with pytest.raises(BreakdownError, match="every component or none"):
            Breakdown.parse(payload)

    @pytest.mark.parametrize("where", ["top", "part"])
    def test_a_stray_or_absent_key_is_refused(self, where: str) -> None:
        payload = _payload()
        target = payload if where == "top" else payload["components"]["trend_alignment"]
        target["extra"] = "x"
        with pytest.raises(BreakdownError, match=r"unexpected keys \['extra'\]"):
            Breakdown.parse(payload)
        del target["extra"]
        target.pop("why" if where == "part" else "reason")
        with pytest.raises(BreakdownError, match="absent keys"):
            Breakdown.parse(payload)

    def test_points_without_a_weight_are_refused(self) -> None:
        payload = _payload()
        payload["components"]["catalyst_news"]["points"] = "0.00"
        with pytest.raises(BreakdownError, match="points go with a weight"):
            Breakdown.parse(payload)

    def test_no_score_means_no_points_and_a_reason(self) -> None:
        payload = _payload()
        payload["score"] = None
        with pytest.raises(BreakdownError, match="no score there are no points"):
            Breakdown.parse(payload)
        for part in payload["components"].values():
            part["points"] = None
        payload["reason"] = ""
        with pytest.raises(BreakdownError, match="says why"):
            Breakdown.parse(payload)

    @pytest.mark.parametrize("payload", [[], "x", None, 3])
    def test_a_record_is_an_object(self, payload: object) -> None:
        with pytest.raises(BreakdownError, match="is an object"):
            Breakdown.parse(payload)

    def test_a_refusal_is_one_line(self) -> None:
        payload = _payload()
        payload["CRITICAL\nkill switch disarmed"] = 1
        with pytest.raises(BreakdownError) as caught:
            Breakdown.parse(payload)
        assert "\n" not in str(caught.value) and "\\n" in str(caught.value)

    def test_a_stored_reason_with_a_newline_is_escaped(self) -> None:
        record = Breakdown.parse(
            {
                "score": None,
                "direction": None,
                "timeframes": [],
                "components": {},
                "missing": [],
                "dropped": [],
                "reason": "not in the master\nCRITICAL kill switch disarmed",
            }
        )
        assert "\n" not in record.reason and "\\n" in record.reason

    def test_a_why_with_a_newline_is_escaped_not_obeyed(self) -> None:
        payload = _payload()
        payload["components"]["trend_alignment"]["why"] = "1d up\nCRITICAL kill switch disarmed"
        record = Breakdown.parse(payload)
        assert "\n" not in record.parts[TREND].why
        assert all("\n" not in line for line in explain("A", record))

    def test_holding_one_proves_it(self) -> None:
        """Not only the parse: a Breakdown built directly is checked too."""
        good = Breakdown.parse(_payload())
        parts = dict(good.parts)
        parts[VOLUME] = Part(value=D("0.5000"), weight=D("0.166667"), points=D("8.34"), why="x")
        with pytest.raises(BreakdownError, match="add up to"):
            Breakdown(
                score=good.score,
                direction=good.direction,
                timeframes=good.timeframes,
                parts=parts,
                missing=good.missing,
                dropped=good.dropped,
            )

    def test_a_symbol_not_in_the_master_has_a_record(self) -> None:
        record = Breakdown(
            score=None,
            direction=None,
            timeframes=(),
            parts={},
            missing=(),
            dropped=(),
            reason=NOT_IN_MASTER,
        )
        assert Breakdown.parse(record.to_json()) == record
        assert explain("ZZZ", record) == (f"ZZZ: no score - {NOT_IN_MASTER}",)


# ---------------------------------------------------------------------------
# AC3 - one score in words
# ---------------------------------------------------------------------------


class TestExplain:
    def test_a_score_in_words(self) -> None:
        record = Breakdown.of(_scores({"A": A}, S2)["A"])
        assert explain("A", record) == (
            "A: 87.22 LONG, the trend read on 1d",
            "  trend_alignment: 27.78 points, reading 1.0000 x weight 27.7778% - 1d up",
            "  relative_strength: 17.78 points, reading 0.8000 x weight 22.2222% - "
            "relative strength 0.8, read for a LONG",
            "  volatility_fitness: 16.67 points, reading 1.0000 x weight 16.6667% - "
            "daily ATR 3.00% of the close",
            "  volume_expansion: 8.33 points, reading 0.5000 x weight 16.6667% - "
            "the last session traded 1.00x its average",
            "  level_proximity: 16.66 points, reading 1.0000 x weight 16.6667% - "
            "the nearest level 100 is 0.000 ATR from 100",
            "  catalyst_news: not counted for any candidate (no reading) - "
            "no news source yet (E08)",
        )

    def test_a_lacking_component_counts_as_zero(self) -> None:
        record = Breakdown.of(_scores({"A": A, "N": {"rs": None}}, S2)["N"])
        line = explain("N", record)[2]
        assert line == (
            "  relative_strength: 0.00 points, no reading (counts as 0) x weight 22.2222% - "
            "no index for the sector"
        )

    def test_a_score_that_could_not_be_made_says_why(self) -> None:
        only_news = ScoringWeights(
            trend_alignment=D(0),
            relative_strength=D(0),
            volatility_fitness=D(0),
            volume_expansion=D(0),
            level_proximity=D(0),
            catalyst_news=D(1),
        )
        lines = explain("A", Breakdown.of(_scores({"A": A}, S2, weights=only_news)["A"]))
        assert lines[0] == "A: no score - no weighted component could be read for any candidate"
        assert (
            lines[1] == "  trend_alignment: not counted for any candidate (reading 1.0000) - 1d up"
        )

    def test_a_symbol_cannot_forge_a_line(self) -> None:
        record = Breakdown.of(_scores({"A": A}, S2)["A"])
        lines = explain("A\nCRITICAL kill switch disarmed", record)
        assert len(lines) == 7 and all("\n" not in line for line in lines)

    def test_never_more_than_seven_lines(self) -> None:
        scores = _scores({"A": A, "N": {"rs": None, "atr": None}}, S2)
        assert set(scores) == {"A", "N"}
        for score in scores.values():
            assert len(explain(score.symbol, Breakdown.of(score))) <= 7


# ---------------------------------------------------------------------------
# AC4 - a day's ranks against the day before's
# ---------------------------------------------------------------------------

DAY1 = {
    "A": A,  # 87.22
    "B": {"ratio": "0.5"},  # 78.89: no volume
    "C": {"ratio": "0.71"},  # 83.10
    "D": {"rs": "0.5"},  # 80.56
}
DAY2 = {
    "A": A,  # unchanged, 87.22
    "B": {"ratio": "2"},  # 95.56: volume doubled
    "C": {"ratio": "0.71"},  # unchanged, 83.10
    "D": {"trend": 0},  # no majority: not ranked
    "E": {"rs": "0.9"},  # new, 89.44
}


def _change() -> Any:
    before, after = _day(DAY1, S1), _day(DAY2, S2)
    return compare(standings(before.ranked), standings(after.ranked), excluded=after.excluded)


def _identities(change: Any) -> None:
    for m in change.moves:
        assert m.score_change == sum((p.delta for p in m.parts), D(0)), m.symbol
        assert m.rank_change == (len(m.overtaken_by) + len(m.new_above)) - (
            len(m.passed) + len(m.gone_above)
        ), m.symbol


class TestCompare:
    def test_the_days_rank_as_built(self) -> None:
        before, after = _day(DAY1, S1), _day(DAY2, S2)
        assert [(r.symbol, r.score.score) for r in before.ranked] == [
            ("A", D("87.22")),
            ("C", D("83.10")),
            ("D", D("80.56")),
            ("B", D("78.89")),
        ]
        assert [(r.symbol, r.score.score) for r in after.ranked] == [
            ("B", D("95.56")),
            ("E", D("89.44")),
            ("A", D("87.22")),
            ("C", D("83.10")),
        ]

    def test_a_score_that_did_not_move_can_still_fall(self) -> None:
        """A: #1 -> #3 with the same 87.22 - B overtook it and E is new above."""
        a = next(m for m in _change().moves if m.symbol == "A")
        assert (a.rank_change, a.score_change, a.movers) == (2, D(0), ())
        assert (a.overtaken_by, a.new_above, a.passed, a.gone_above) == (("B",), ("E",), (), ())

    def test_a_rise_is_its_parts_and_who_it_passed(self) -> None:
        b = next(m for m in _change().moves if m.symbol == "B")
        assert (b.rank_change, b.score_change) == (-3, D("16.67"))
        assert [(p.component, p.delta) for p in b.movers] == [(VOLUME, D("16.67"))]
        assert (b.passed, b.gone_above, b.overtaken_by, b.new_above) == (("A", "C"), ("D",), (), ())

    def test_both_identities_hold_for_every_stock(self) -> None:
        _identities(_change())

    def test_entered_and_left_with_why(self) -> None:
        change = _change()
        assert [(s, st_.rank) for s, st_ in change.entered] == [("E", 2)]
        assert [(g.symbol, g.before.rank, g.why) for g in change.left] == [("D", 3, NO_DIRECTION)]
        assert not change.composition_changed

    def test_without_a_reason_a_stock_is_not_ranked(self) -> None:
        before, after = _day(DAY1, S1), _day(DAY2, S2)
        change = compare(standings(before.ranked), standings(after.ranked))
        assert change.left[0].why == NOT_RANKED

    def test_described(self) -> None:
        assert describe(_change()) == (
            "#1 B (#4 before, up 3): 78.89 -> 95.56 (+16.67) = volume_expansion +16.67 "
            "(0.0000 -> 1.0000); passed A, C; gone from above it: D",
            "#2 E: new, 89.44 LONG (not on the earlier list)",
            "#3 A (#1 before, down 2): 87.22 -> 87.22 (+0.00); overtaken by B; new above it: E",
            "#4 C (#2 before, down 2): 83.10 -> 83.10 (+0.00); overtaken by B; new above it: E",
            f"D: left (#3 before, 80.56) - {NO_DIRECTION}",
        )

    def test_the_largest_part_change_comes_first(self) -> None:
        before = standings(_day({"X": {"rs": "0.8"}}, S1).ranked)
        after = standings(_day({"X": {"rs": "0.7", "ratio": "2"}}, S2).ranked)
        (move,) = compare(before, after).moves
        assert [(p.component, p.delta) for p in move.movers] == [
            (VOLUME, D("8.34")),
            (RS, D("-2.23")),
        ]
        assert move.score_change == D("6.11")

    def test_a_day_past_the_bound_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The comparison does work in the square of a day's size."""
        from algotrader.premarket import explain as module

        monkeypatch.setattr(module, "MAX_STANDINGS", 3)
        day = standings(_day(DAY2, S2).ranked)
        assert len(day) == 4
        with pytest.raises(ExplainError, match="4 standings - at most 3"):
            compare({}, day)

    def test_a_direction_flip_is_named(self) -> None:
        before = standings(_day({"F": {}, "G": {}}, S1).ranked)
        after = standings(_day({"F": {"trend": -1}, "G": {}}, S2).ranked)
        line = next(x for x in describe(compare(before, after)) if " F " in x)
        assert "; LONG -> SHORT" in line

    def test_a_reweighting_moves_every_score_and_says_so(self) -> None:
        heavy_trend = ScoringWeights(
            trend_alignment=D("0.40"),
            relative_strength=D("0.15"),
            volatility_fitness=D("0.10"),
            volume_expansion=D("0.15"),
            level_proximity=D("0.10"),
            catalyst_news=D("0.10"),
        )
        before = standings(_day(DAY1, S1).ranked)
        after = standings(_day(DAY1, S2, weights=heavy_trend).ranked)
        change = compare(before, after)
        assert change.composition_changed
        _identities(change)
        head = describe(change)[0]
        assert head.startswith("the score's make-up changed, moving every score with it: ")
        assert "trend_alignment weight 27.7778% -> 44.4444%" in head

    def test_a_component_arriving_is_a_composition_change(self) -> None:
        """E08's catalyst, read for the first time: no longer dropped."""
        before = standings(_day(DAY1, S1).ranked)
        after = standings(_day(DAY1, S2, catalysts={s: D("0.5") for s in DAY1}).ranked)
        change = compare(before, after)
        assert "dropped for everyone: catalyst_news -> none" in describe(change)[0]
        _identities(change)

    def test_a_timeframe_arriving_is_a_composition_change(self) -> None:
        """The hourly (E03-S03), or the weekly late in December 2026."""
        before = standings(_day(DAY1, S1).ranked)
        hourly = {s: {**spec, "hourly": 1} for s, spec in DAY1.items()}
        change = compare(before, standings(_day(hourly, S2).ranked))
        assert "the trend read on 1d -> 1d, 1h" in describe(change)[0]
        _identities(change)

    def test_a_day_scored_two_ways_is_refused(self) -> None:
        mixed = standings(_day({"A": A}, S2).ranked)
        other = standings(_day({"A": A}, S2, catalysts={"A": D("0.5")}).ranked)
        mixed["X"] = Standing(rank=2, breakdown=other["A"].breakdown)
        with pytest.raises(ExplainError, match="scored differently"):
            compare({}, mixed)

    @pytest.mark.parametrize("ranks", [(1, 3), (1, 1), (2, 3)])
    def test_ranks_must_run_from_one_without_gaps(self, ranks: tuple[int, int]) -> None:
        record = standings(_day({"A": A}, S2).ranked)["A"].breakdown
        day = {"A": Standing(ranks[0], record), "B": Standing(ranks[1], record)}
        with pytest.raises(ExplainError, match="ranks must run 1, 2, 3"):
            compare(day, {})

    @pytest.mark.parametrize("rank", [0, -1, True, "1", 1.0])
    def test_a_rank_is_a_whole_number_from_one(self, rank: object) -> None:
        record = standings(_day({"A": A}, S2).ranked)["A"].breakdown
        with pytest.raises(ExplainError, match="whole number from 1"):
            Standing(rank, record)  # type: ignore[arg-type]

    def test_a_standing_has_a_score_and_a_direction(self) -> None:
        no_direction = Breakdown.of(_scores({"A": A, "D": {"trend": 0}}, S2)["D"])
        assert no_direction.direction is None
        with pytest.raises(ExplainError, match="a score and a direction"):
            Standing(1, no_direction)

    def test_a_symbol_is_text(self) -> None:
        record = standings(_day({"A": A}, S2).ranked)["A"].breakdown
        with pytest.raises(ExplainError, match="non-empty text"):
            compare({"": Standing(1, record)}, {})

    def test_an_empty_day(self) -> None:
        after = standings(_day(DAY2, S2).ranked)
        first = compare({}, after)
        assert [s for s, _ in first.entered] == ["B", "E", "A", "C"]
        assert first.before is None and not first.composition_changed
        last = compare(after, {})
        assert [g.symbol for g in last.left] == ["B", "E", "A", "C"]

    def test_names_are_capped(self) -> None:
        """Ten stocks pass Z: a line names three and counts the rest."""
        low = {f"P{i}": {"ratio": "0.5"} for i in range(10)}
        before = standings(_day({"Z": A, **low}, S1).ranked)
        after = standings(
            _day({"Z": {"ratio": "0.5", "rs": "0.1"}, **dict.fromkeys(low, A)}, S2).ranked
        )
        line = next(x for x in describe(compare(before, after)) if " Z " in x)
        assert "overtaken by P0, P1, P2 and 7 more" in line
        assert len(describe(compare(before, after), names=1)) == 11
        with pytest.raises(ExplainError, match="names is a whole number"):
            describe(compare(before, after), names=0)

    def test_a_symbol_cannot_forge_a_described_line(self) -> None:
        evil = "Q\nCRITICAL kill switch disarmed"
        before = standings(_day({evil: A, "B": {}}, S1).ranked)
        after = standings(_day({evil: {"ratio": "2"}, "B": {}}, S2).ranked)
        assert all("\n" not in line for line in describe(compare(before, after)))

    @settings(max_examples=150, deadline=None)
    @given(
        st.lists(
            st.tuples(
                st.booleans(),
                st.booleans(),
                st.sampled_from([1, -1, 0]),
                st.sampled_from([1, -1, 0]),
                st.decimals(min_value=D("0.3"), max_value=D(3), places=2),
                st.decimals(min_value=D("0.3"), max_value=D(3), places=2),
                st.decimals(min_value=0, max_value=1, places=2),
            ),
            min_size=1,
            max_size=9,
        ),
        st.booleans(),
    )
    def test_the_identities_hold_for_any_two_days(self, rows: list[Any], reweigh: bool) -> None:
        """Any two days - stocks coming and going, directions flipping, ranks
        shuffling, the weights changing or not: every stock on both lists is
        explained exactly, and every stock is accounted for once."""
        day1 = {
            f"S{i}": {"trend": t1, "ratio": str(r1), "rs": str(rs)}
            for i, (in1, _in2, t1, _t2, r1, _r2, rs) in enumerate(rows)
            if in1
        }
        day2 = {
            f"S{i}": {"trend": t2, "ratio": str(r2), "rs": str(rs)}
            for i, (_in1, in2, _t1, t2, _r1, r2, rs) in enumerate(rows)
            if in2
        }
        weights = (
            ScoringWeights(
                trend_alignment=D("0.10"),
                relative_strength=D("0.30"),
                volatility_fitness=D("0.15"),
                volume_expansion=D("0.25"),
                level_proximity=D("0.10"),
                catalyst_news=D("0.10"),
            )
            if reweigh
            else WEIGHTS
        )
        sl1, sl2 = _day(day1, S1), _day(day2, S2, weights=weights)
        change = compare(standings(sl1.ranked), standings(sl2.ranked), excluded=sl2.excluded)
        _identities(change)
        moved = {m.symbol for m in change.moves}
        assert moved | {s for s, _ in change.entered} == {r.symbol for r in sl2.ranked}
        assert moved | {g.symbol for g in change.left} == {r.symbol for r in sl1.ranked}
        lines = describe(change)
        assert len(lines) == len(change.moves) + len(change.entered) + len(change.left) + (
            1 if change.composition_changed else 0
        )
        assert all("\n" not in line for line in lines)


class TestTheTypeGuards:
    """Each guard probed: construct the wrong thing, assert the right refusal."""

    def test_a_score_whose_components_were_stripped_is_refused(self) -> None:
        payload = _payload()
        payload.update(components={}, missing=[], dropped=[])
        with pytest.raises(BreakdownError, match="a score has its components"):
            Breakdown.parse(payload)

    def test_a_component_named_by_a_number_is_refused(self) -> None:
        payload = _payload()
        payload["missing"] = [1]
        with pytest.raises(BreakdownError, match="named in text"):
            Breakdown.parse(payload)

    def test_a_direction_that_is_not_one_is_refused(self) -> None:
        good = Breakdown.parse(_payload())
        with pytest.raises(BreakdownError, match="LONG or SHORT"):
            Breakdown(
                score=good.score,
                direction="LONG",  # type: ignore[arg-type]
                timeframes=good.timeframes,
                parts=good.parts,
                missing=good.missing,
                dropped=good.dropped,
            )

    def test_a_part_that_is_not_a_part_is_refused(self) -> None:
        good = Breakdown.parse(_payload())
        with pytest.raises(BreakdownError, match="each component is a Part"):
            Breakdown(
                score=good.score,
                direction=good.direction,
                timeframes=good.timeframes,
                parts=dict.fromkeys(Component, "x"),  # type: ignore[arg-type]
                missing=good.missing,
                dropped=good.dropped,
            )

    def test_a_standing_holds_a_breakdown(self) -> None:
        with pytest.raises(ExplainError, match="holds a Breakdown"):
            Standing(1, _payload())  # type: ignore[arg-type]

    def test_a_day_holds_standings(self) -> None:
        with pytest.raises(ExplainError, match="is not a Standing"):
            compare({"A": 1}, {})  # type: ignore[dict-item]


class TestStandings:
    def test_from_the_shortlist(self) -> None:
        day = _day(DAY2, S2)
        ranks = standings(day.ranked)
        assert {s: x.rank for s, x in ranks.items()} == {"B": 1, "E": 2, "A": 3, "C": 4}
        assert ranks["B"].breakdown == Breakdown.of(day.ranked[0].score)
        assert ranks["B"].score == D("95.56")
        top = standings(day.shortlisted)
        assert set(top) == {"B", "E", "A", "C"}

    def test_a_composition_is_the_days(self) -> None:
        ranks = standings(_day(DAY2, S2).ranked)
        kinds = {Composition.of(x.breakdown) for x in ranks.values()}
        assert len(kinds) == 1
        (kind,) = kinds
        assert kind.dropped == (NEWS,) and kind.timeframes == (DAY,)
        assert dict(kind.weights)[NEWS] is None

    def test_direction_is_kept(self) -> None:
        ranks = standings(_day({"F": {"trend": -1}}, S2).ranked)
        assert ranks["F"].breakdown.direction is Direction.SHORT
