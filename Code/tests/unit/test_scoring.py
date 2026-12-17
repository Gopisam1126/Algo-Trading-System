"""E07-S03: the Tradeability Score - each component by hand, then the composite."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from algotrader.common.calendar import IST
from algotrader.common.config import ScoringWeights, load_config
from algotrader.common.enums import Direction, Timeframe
from algotrader.common.models.market import Bar
from algotrader.indicators.framework import ATR, EMA, VolumeRatio
from algotrader.premarket.relative_strength import Strength
from algotrader.premarket.scoring import (
    BAND,
    LEVEL_REACH_ATR,
    TREND_TIMEFRAMES,
    Component,
    Reading,
    ScoreInputs,
    catalyst_reading,
    decision_levels,
    inputs_from_bars,
    level_proximity,
    relative_strength_reading,
    tradeability,
    trend_alignment,
    volatility_fitness,
    volume_expansion,
)

CODE = Path(__file__).resolve().parents[2]
D = Decimal
W, DAY, H = Timeframe.W1, Timeframe.D1, Timeframe.H1
SESSION = dt.date(2026, 12, 3)
WEIGHTS = ScoringWeights()


def _strength(score: str | None, reason: str = "") -> Strength:
    return Strength(
        symbol="X",
        sector="Information Technology",
        index="Nifty IT",
        stock_vs_sector=None,
        sector_vs_benchmark=None,
        stock_score=None,
        sector_score=None,
        score=None if score is None else D(score),
        reason=reason,
    )


# ---------------------------------------------------------------------------
# AC1 - the weights come from config
# ---------------------------------------------------------------------------


class TestTheWeights:
    def test_the_shipped_config_loads_them(self) -> None:
        weights = load_config(CODE / "config" / "system.yaml").universe.scoring_weights
        assert {c.value: getattr(weights, c.value) for c in Component} == {
            "trend_alignment": D("0.25"),
            "relative_strength": D("0.20"),
            "volatility_fitness": D("0.15"),
            "volume_expansion": D("0.15"),
            "level_proximity": D("0.15"),
            "catalyst_news": D("0.10"),
        }

    @pytest.mark.parametrize(
        "bad",
        [
            {
                "trend_alignment": D("1.10"),
                "relative_strength": D("-0.10"),
                "volatility_fitness": D(0),
                "volume_expansion": D(0),
                "level_proximity": D(0),
                "catalyst_news": D(0),
            },
            {"trend_alignment": D("0.45"), "catalyst_news": D("-0.10")},
        ],
        ids=["above-one", "negative"],
    )
    def test_a_weight_outside_zero_to_one_is_refused_even_summing_to_one(self, bad) -> None:
        """Each set SUMS TO 1 - so the sum check passes it, and only the bound
        can refuse it: a penalty dressed as a weight."""
        fields = {c.value: getattr(ScoringWeights(), c.value) for c in Component} | bad
        assert sum(fields.values(), D(0)) == D(1)
        with pytest.raises(ValidationError, match="greater than or equal to 0"):
            ScoringWeights(**bad)

    def test_weights_that_do_not_sum_to_one_are_refused(self) -> None:
        with pytest.raises(ValidationError, match=r"sum to 1\.0"):
            ScoringWeights(trend_alignment=D("0.35"))

    @pytest.mark.parametrize("component", list(Component))
    def test_each_weight_has_its_own_floor(self, component: Component) -> None:
        """Each component below zero, the sum kept at 1 by its neighbour."""
        other = (
            Component.TREND_ALIGNMENT
            if component is not Component.TREND_ALIGNMENT
            else Component.RELATIVE_STRENGTH
        )
        base = ScoringWeights()
        values = {c.value: getattr(base, c.value) for c in Component}
        values[component.value] = D("-0.05")
        values[other.value] += getattr(base, component.value) + D("0.05")
        assert sum(values.values(), D(0)) == D(1)
        with pytest.raises(ValidationError, match="greater than or equal to 0"):
            ScoringWeights(**values)

    def test_control_a_reweighting_that_sums_to_one_loads(self) -> None:
        weights = ScoringWeights(trend_alignment=D("0.35"), catalyst_news=D("0"))
        assert weights.trend_alignment == D("0.35")

    def test_the_components_are_the_weights(self) -> None:
        assert {c.value for c in Component} == set(ScoringWeights.model_fields)


# ---------------------------------------------------------------------------
# AC2 - each component, by hand
# ---------------------------------------------------------------------------


class TestTrendAlignment:
    @pytest.mark.parametrize(
        ("trend", "value", "direction"),
        [
            ({W: 1, DAY: 1, H: 1}, "1", Direction.LONG),
            ({W: -1, DAY: -1, H: -1}, "1", Direction.SHORT),
            ({W: 1, DAY: 1, H: 0}, "0.6667", Direction.LONG),
            ({W: 1, DAY: 1, H: None}, "0.6667", Direction.LONG),
            ({W: 1, DAY: 1, H: -1}, "0.3333", Direction.LONG),
            ({W: -1, DAY: 1, H: -1}, "0.3333", Direction.SHORT),
            ({W: None, DAY: 1, H: None}, "0.3333", Direction.LONG),
        ],
    )
    def test_agreeing_less_opposing_over_the_timeframes(self, trend, value, direction) -> None:
        reading, got = trend_alignment(trend, TREND_TIMEFRAMES)
        assert (reading.value, got) == (D(value), direction)

    @pytest.mark.parametrize(
        "trend",
        [{W: 1, DAY: -1, H: None}, {W: 0, DAY: 0, H: 0}, {W: 1, DAY: -1, H: 0}],
        ids=["tie", "all-flat", "tie-and-flat"],
    )
    def test_no_majority_is_zero_and_no_direction(self, trend) -> None:
        """Conflict scores 0 - never |agreement| (the abs() defect the
        engineering standard records)."""
        reading, direction = trend_alignment(trend, TREND_TIMEFRAMES)
        assert (reading.value, direction) == (D(0), None)
        assert "no majority" in reading.why

    def test_nothing_readable_is_unknown_not_zero(self) -> None:
        reading, direction = trend_alignment({W: None, DAY: None, H: None}, TREND_TIMEFRAMES)
        assert (reading.value, direction) == (None, None)

    def test_only_the_timeframes_considered_count(self) -> None:
        """The weekly unread for every candidate is dropped: the daily alone
        then decides, and full agreement over what is considered is 1."""
        reading, direction = trend_alignment({W: -1, DAY: 1, H: None}, (DAY,))
        assert (reading.value, direction) == (D(1), Direction.LONG)
        assert trend_alignment({DAY: 1}, ())[0].value is None


class TestRelativeStrength:
    def test_a_long_reads_the_score_a_short_its_complement(self) -> None:
        strength = _strength("0.8125")
        assert relative_strength_reading(strength, Direction.LONG).value == D("0.8125")
        assert relative_strength_reading(strength, Direction.SHORT).value == D("0.1875")

    def test_no_direction_no_reading(self) -> None:
        assert relative_strength_reading(_strength("0.9"), None).value is None

    def test_an_unknown_strength_keeps_its_reason(self) -> None:
        reading = relative_strength_reading(
            _strength(None, "NSE publishes no index for Textiles"), Direction.LONG
        )
        assert reading.value is None and reading.why == "NSE publishes no index for Textiles"
        assert relative_strength_reading(None, Direction.LONG).value is None


class TestVolatilityFitness:
    @pytest.mark.parametrize(
        ("pct", "value"),
        [
            ("1.0", "0"),
            ("1.5", "0"),
            ("2.0", "0.5"),
            ("2.5", "1"),
            ("3.0", "1"),
            ("4.5", "1"),
            ("6.25", "0.5"),
            ("8", "0"),
            ("12", "0"),
        ],
    )
    def test_the_band(self, pct: str, value: str) -> None:
        """ATR as % of the close: 0 at 1.5, 1 from 2.5 to 4.5, 0 at 8."""
        assert volatility_fitness(D(pct), D(100)).value == D(value)

    def test_the_measure_is_named(self) -> None:
        assert volatility_fitness(D("28.6"), D(1000)).why == "daily ATR 2.86% of the close"

    @pytest.mark.parametrize(("atr", "close"), [(None, D(100)), (D(3), None), (D(3), D(0))])
    def test_unknown_without_an_atr_or_a_close(self, atr, close) -> None:
        assert volatility_fitness(atr, close).value is None

    @settings(max_examples=200, deadline=None)
    @given(
        st.decimals(min_value=D("0.01"), max_value=D(20), places=2),
        st.decimals(min_value=D("0.01"), max_value=D(20), places=2),
    )
    def test_it_rises_to_the_band_and_falls_after_it(self, a: Decimal, b: Decimal) -> None:
        lo, hi = sorted((a, b))
        v_lo, v_hi = (volatility_fitness(x, D(100)).value for x in (lo, hi))
        assert v_lo is not None and v_hi is not None
        assert D(0) <= v_lo <= D(1) and D(0) <= v_hi <= D(1)
        if hi <= BAND[1]:
            assert v_lo <= v_hi
        if lo >= BAND[2]:
            assert v_lo >= v_hi


class TestVolumeExpansion:
    @pytest.mark.parametrize(
        ("ratio", "value"),
        [("0", "0"), ("0.25", "0"), ("0.5", "0"), ("1", "0.5"), ("2", "1"), ("5", "1")],
    )
    def test_half_the_average_zero_the_average_half_double_it_one(self, ratio, value) -> None:
        assert volume_expansion(D(ratio)).value == D(value)

    def test_it_is_logarithmic(self) -> None:
        """Halving and doubling are the same distance from the average."""
        root2 = D(2).sqrt()
        assert volume_expansion(root2).value == D("0.75")
        assert volume_expansion(1 / root2).value == D("0.25")

    def test_unknown_without_an_average(self) -> None:
        assert volume_expansion(None).value is None

    @settings(max_examples=200, deadline=None)
    @given(
        st.decimals(min_value=D("0.01"), max_value=D(10), places=3),
        st.decimals(min_value=D("0.01"), max_value=D(10), places=3),
    )
    def test_more_volume_never_reads_less(self, a: Decimal, b: Decimal) -> None:
        lo, hi = sorted((a, b))
        assert volume_expansion(lo).value <= volume_expansion(hi).value


class TestLevelProximity:
    def test_at_a_level_is_one_a_quarter_atr_off_is_zero(self) -> None:
        levels = (D(95), D(105))
        assert level_proximity(D(105), D(4), levels).value == D(1)
        assert level_proximity(D("104.5"), D(4), levels).value == D("0.5")  # 0.125 ATR
        assert level_proximity(D(104), D(4), levels).value == D(0)  # 0.25 ATR
        assert level_proximity(D(100), D(4), levels).value == D(0)

    def test_the_nearest_level_either_side(self) -> None:
        reading = level_proximity(D("95.4"), D(4), (D(95), D(105)))
        assert reading.value == D("0.6") and "the nearest level 95 is 0.100 ATR" in reading.why

    @pytest.mark.parametrize(("atr", "levels"), [(None, (D(1),)), (D(0), (D(1),)), (D(4), ())])
    def test_unknown_without_an_atr_or_a_level(self, atr, levels) -> None:
        assert level_proximity(D(100), atr, levels).value is None

    def test_the_reach_is_a_quarter_atr(self) -> None:
        assert LEVEL_REACH_ATR == D("0.25")


class TestCatalyst:
    def test_none_until_e08(self) -> None:
        reading = catalyst_reading(None)
        assert reading.value is None and "E08" in reading.why
        assert catalyst_reading(D("0.7")).value == D("0.7")


# ---------------------------------------------------------------------------
# The inputs, from bars
# ---------------------------------------------------------------------------


def _bars(
    closes: list[float], *, start: dt.date = dt.date(2026, 6, 1), tf=DAY, vol=1000
) -> list[Bar]:
    out = []
    day = start
    for i, c in enumerate(closes):
        price = D(str(round(c, 2)))
        out.append(
            Bar(
                symbol="X",
                timeframe=tf,
                open_ts=dt.datetime.combine(day, dt.time(9, 15), tzinfo=IST).astimezone(dt.UTC),
                open=price,
                high=price + 2,
                low=price - 2,
                close=price,
                volume=vol if i < len(closes) - 1 else vol * 2,
            )
        )
        day += dt.timedelta(days=1)
    return out


class TestTheInputs:
    def test_a_rising_series_trends_up_once_the_slow_ema_is_warm(self) -> None:
        rising = _bars([100 + i for i in range(60)])
        assert inputs_from_bars("X", rising).trend[DAY] == 1
        assert inputs_from_bars("X", rising[:49]).trend[DAY] is None  # EMA50 not warm

    def test_a_falling_series_trends_down(self) -> None:
        assert inputs_from_bars("X", _bars([300 - i for i in range(60)])).trend[DAY] == -1

    def test_the_indicators_are_the_strategies(self) -> None:
        bars = _bars([100 + (i % 7) * 1.5 for i in range(80)])
        got = inputs_from_bars("X", bars)
        atr, ratio, fast, slow = ATR(14), VolumeRatio(20), EMA(20), EMA(50)
        for b in bars:
            for indicator in (atr, ratio, fast, slow):
                indicator.update(b)
        assert got.atr == D(str(atr.value)) and got.volume_ratio == D(str(ratio.value))
        assert got.volume_ratio == D(2)  # the last session traded double
        assert got.close == bars[-1].close
        assert got.last_session == dt.date(2026, 6, 1) + dt.timedelta(days=79)

    def test_a_synthetic_bar_is_not_a_price_move(self) -> None:
        """A carried-forward bar - here at an absurd price - moves no trend,
        no ATR and no volume, and is not the last session."""
        rising = _bars([100 + i for i in range(60)])
        fake = _bars([5.0] * 10, start=dt.date(2026, 9, 1))
        fake = [b.model_copy(update={"synthetic": True}) for b in fake]
        got = inputs_from_bars("X", [*rising, *fake], hourly=[*rising, *fake])
        clean = inputs_from_bars("X", rising, hourly=rising)
        assert got.trend[DAY] == 1 and got.trend[H] == 1
        assert (got.last_session, got.atr, got.volume_ratio) == (
            clean.last_session,
            clean.atr,
            clean.volume_ratio,
        )

    def test_no_daily_bar_is_no_session(self) -> None:
        got = inputs_from_bars("X", [])
        assert got.last_session is None and got.atr is None and got.levels == ()

    def test_the_weekly_and_hourly_are_their_own(self) -> None:
        got = inputs_from_bars(
            "X",
            _bars([100 + i for i in range(60)]),
            weekly=_bars([300 - i for i in range(55)], tf=W),
            hourly=_bars([100.0] * 10, tf=H),
        )
        assert (got.trend[W], got.trend[DAY], got.trend[H]) == (-1, 1, None)


class TestDecisionLevels:
    def test_the_last_sessions_range_its_pivots_and_the_swings(self) -> None:
        closes = [100, 104, 110, 104, 100, 96, 90, 96, 100, 101]
        bars = _bars(closes)
        levels = set(decision_levels(bars))
        last = bars[-1]
        p = (last.high + last.low + last.close) / 3
        assert {last.high, last.low} <= levels
        assert {2 * p - last.low, 2 * p - last.high} <= levels  # R1, S1
        assert D(112) in levels and D(88) in levels  # the swing high's high, the swing low's low
        assert last.close not in levels and p not in levels


# ---------------------------------------------------------------------------
# AC3 - the composite
# ---------------------------------------------------------------------------


def _inputs(
    symbol: str,
    *,
    trend: dict | None = None,
    atr: str | None = "3",
    close: str = "100",
    ratio: str | None = "1",
    levels: tuple[str, ...] = ("100",),
    session: dt.date | None = SESSION,
) -> ScoreInputs:
    return ScoreInputs(
        symbol=symbol,
        last_session=session,
        trend={W: None, DAY: 1, H: None} if trend is None else trend,
        close=D(close),
        atr=None if atr is None else D(atr),
        volume_ratio=None if ratio is None else D(ratio),
        levels=tuple(D(x) for x in levels),
    )


class TestTheComposite:
    def test_the_weighted_sum_renormalised_over_what_was_read(self) -> None:
        """By hand: the catalyst is read for no one, so the other five carry
        0.90 between them. A: trend 1, RS 0.8, volatility 1 (3%), volume 0.5,
        level 1 -> (0.25 + 0.16 + 0.15 + 0.075 + 0.15) / 0.9 = 87.22."""
        out = tradeability(
            {"A": _inputs("A"), "B": _inputs("B", ratio="2")},
            session=SESSION,
            weights=WEIGHTS,
            strengths={"A": _strength("0.8"), "B": _strength("0.4")},
        )
        a = out["A"]
        assert a.score == D("87.22")
        assert a.dropped == (Component.CATALYST_NEWS,) and a.missing == ()
        assert a.timeframes == (DAY,)
        assert abs(sum(a.weights.values()) - D(1)) < D("1e-20")
        assert a.weights[Component.TREND_ALIGNMENT] == D("0.25") / D("0.9")
        # B: RS 0.4, volume 1 -> (0.25 + 0.08 + 0.15 + 0.15 + 0.15) / 0.9
        assert out["B"].score == D("86.67")

    def test_with_a_catalyst_nothing_is_dropped(self) -> None:
        out = tradeability(
            {"A": _inputs("A")},
            session=SESSION,
            weights=WEIGHTS,
            strengths={"A": _strength("0.8")},
            catalysts={"A": D("0.5")},
        )
        # 0.25 + 0.16 + 0.15 + 0.075 + 0.15 + 0.05
        assert out["A"].score == D("83.50") and out["A"].dropped == ()

    def test_the_configured_weights_are_applied(self) -> None:
        heavy = ScoringWeights(
            trend_alignment=D("0.5"),
            relative_strength=D("0.1"),
            volatility_fitness=D("0.1"),
            volume_expansion=D("0.1"),
            level_proximity=D("0.1"),
            catalyst_news=D("0.1"),
        )
        out = tradeability(
            {"A": _inputs("A", ratio="0.5")},
            session=SESSION,
            weights=heavy,
            strengths={"A": _strength("0.8")},
        )
        # (0.5*1 + 0.1*0.8 + 0.1*1 + 0.1*0 + 0.1*1) / 0.9
        assert out["A"].score == D("86.67")

    def test_a_component_one_candidate_lacks_scores_zero_and_is_named(self) -> None:
        out = tradeability(
            {"A": _inputs("A"), "T": _inputs("T")},
            session=SESSION,
            weights=WEIGHTS,
            strengths={
                "A": _strength("0.8"),
                "T": _strength(None, "NSE publishes no index for Textiles"),
            },
        )
        t = out["T"]
        assert t.missing == (Component.RELATIVE_STRENGTH,)
        assert t.readings[Component.RELATIVE_STRENGTH].why == "NSE publishes no index for Textiles"
        # A's 87.22 less RS's 0.16/0.9 - and never a middle value
        assert t.score == D("69.44")
        assert out["A"].missing == ()

    def test_a_component_no_candidate_has_is_dropped_for_all(self) -> None:
        out = tradeability(
            {"A": _inputs("A", ratio=None), "B": _inputs("B", ratio=None)},
            session=SESSION,
            weights=WEIGHTS,
            strengths={"A": _strength("0.8"), "B": _strength("0.4")},
        )
        assert set(out["A"].dropped) == {Component.CATALYST_NEWS, Component.VOLUME_EXPANSION}
        assert out["A"].missing == ()
        # (0.25 + 0.16 + 0.15 + 0.15) / 0.75
        assert out["A"].score == D("94.67")

    def test_a_stale_bar_is_not_todays(self) -> None:
        """A suspended stock's last levels and volume describe another day."""
        out = tradeability(
            {
                "A": _inputs("A"),
                # Suspended: stale, and too few bars for any trend. It must not
                # count against the daily's coverage (A's trend is still read).
                "S": _inputs(
                    "S", session=dt.date(2026, 11, 27), trend={W: None, DAY: None, H: None}
                ),
            },
            session=SESSION,
            weights=WEIGHTS,
            strengths={"A": _strength("0.8"), "S": _strength("0.9")},
        )
        s = out["S"]
        assert s.direction is None and s.score == D(0)
        assert set(s.missing) == {
            Component.TREND_ALIGNMENT,
            Component.RELATIVE_STRENGTH,
            Component.VOLATILITY_FITNESS,
            Component.VOLUME_EXPANSION,
            Component.LEVEL_PROXIMITY,
        }
        assert s.readings[Component.LEVEL_PROXIMITY].why == (
            "no daily bar for 2026-12-03 (its last is 2026-11-27)"
        )

    def test_a_short_reads_relative_strength_from_the_other_end(self) -> None:
        down = {W: None, DAY: -1, H: None}
        out = tradeability(
            {"S": _inputs("S", trend=down)},
            session=SESSION,
            weights=WEIGHTS,
            strengths={"S": _strength("0.2")},
        )
        assert out["S"].direction is Direction.SHORT
        assert out["S"].readings[Component.RELATIVE_STRENGTH].value == D("0.8")

    def test_no_direction_no_relative_strength(self) -> None:
        out = tradeability(
            {"N": _inputs("N", trend={W: None, DAY: 0, H: None}), "A": _inputs("A")},
            session=SESSION,
            weights=WEIGHTS,
            strengths={"N": _strength("0.9"), "A": _strength("0.8")},
        )
        n = out["N"]
        assert n.direction is None
        assert n.readings[Component.TREND_ALIGNMENT].value == D(0)
        assert Component.RELATIVE_STRENGTH in n.missing

    def test_a_timeframe_most_candidates_cannot_read_is_the_stores_gap(self) -> None:
        """The hourly read for 1 of 10 (the live flush's watched few) is
        dropped for all - else the other nine lose a third of their trend."""
        many = {f"S{i}": _inputs(f"S{i}") for i in range(9)}
        many["W"] = _inputs("W", trend={W: None, DAY: 1, H: 1})
        out = tradeability(many, session=SESSION, weights=WEIGHTS, strengths={})
        assert all(s.timeframes == (DAY,) for s in out.values())
        assert out["S0"].readings[Component.TREND_ALIGNMENT].value == D(1)

    def test_a_timeframe_nine_in_ten_can_read_counts_for_all(self) -> None:
        many = {f"S{i}": _inputs(f"S{i}", trend={W: None, DAY: 1, H: 1}) for i in range(9)}
        many["N"] = _inputs("N")  # a new listing: no hourly
        out = tradeability(many, session=SESSION, weights=WEIGHTS, strengths={})
        assert out["N"].timeframes == (DAY, H)
        assert out["N"].readings[Component.TREND_ALIGNMENT].value == D("0.5")
        assert out["S0"].readings[Component.TREND_ALIGNMENT].value == D(1)

    def test_nothing_readable_is_no_score(self) -> None:
        only_news = ScoringWeights(
            trend_alignment=D(0),
            relative_strength=D(0),
            volatility_fitness=D(0),
            volume_expansion=D(0),
            level_proximity=D(0),
            catalyst_news=D(1),
        )
        out = tradeability({"A": _inputs("A")}, session=SESSION, weights=only_news, strengths={})
        assert out["A"].score is None and "no weighted component" in out["A"].reason

    def test_no_candidates_no_scores(self) -> None:
        assert tradeability({}, session=SESSION, weights=WEIGHTS, strengths={}) == {}

    def test_the_breakdown_is_json(self) -> None:
        out = tradeability(
            {"A": _inputs("A")}, session=SESSION, weights=WEIGHTS, strengths={"A": _strength("0.8")}
        )
        payload = json.loads(json.dumps(out["A"].breakdown()))
        assert payload["score"] == "87.22" and payload["direction"] == "LONG"
        assert payload["dropped"] == ["catalyst_news"] and payload["timeframes"] == ["1d"]
        trend = payload["components"]["trend_alignment"]
        assert trend == {"value": "1.0000", "weight": "0.277778", "points": "27.78", "why": "1d up"}
        assert payload["components"]["catalyst_news"]["weight"] is None
        # E07-S05: the parts add up to the score; a dropped component has none.
        assert payload["components"]["catalyst_news"]["points"] is None
        parts = [c["points"] for c in payload["components"].values() if c["points"] is not None]
        assert sum(map(D, parts)) == D(payload["score"])


class TestTheScoreIsReadOnly:
    def test_no_consumer_can_rewrite_a_breakdown(self) -> None:
        out = tradeability(
            {"A": _inputs("A"), "B": _inputs("B")},
            session=SESSION,
            weights=WEIGHTS,
            strengths={"A": _strength("0.8"), "B": _strength("0.4")},
        )
        with pytest.raises(TypeError, match="object does not support item assignment"):
            out["A"].weights[Component.TREND_ALIGNMENT] = D(1)  # type: ignore[index]
        with pytest.raises(TypeError, match="object does not support item assignment"):
            out["A"].readings[Component.TREND_ALIGNMENT] = Reading(D(1), "x")  # type: ignore[index]


class TestReadingsAreBounded:
    @pytest.mark.parametrize("value", [D("-0.0001"), D("1.0001")])
    def test_a_reading_outside_zero_to_one_is_refused(self, value: Decimal) -> None:
        with pytest.raises(ValueError, match="0 to 1"):
            Reading(value, "x")

    def test_why_is_one_line(self) -> None:
        """It is logged and stored with the plan (QA-SEC-38's rule)."""
        reading = Reading(None, "NSE publishes no index for X\nCRITICAL kill switch disarmed")
        assert "\n" not in reading.why and "\\n" in reading.why


class TestTheScoreAsAWhole:
    @settings(max_examples=150, deadline=None)
    @given(
        st.lists(
            st.tuples(
                st.sampled_from([1, -1, 0, None]),
                st.decimals(min_value=D("0.5"), max_value=D(12), places=2),
                st.decimals(min_value=D("0.1"), max_value=D(5), places=2),
                st.decimals(min_value=D(0), max_value=D(1), places=4),
            ),
            min_size=1,
            max_size=8,
        )
    )
    def test_every_score_is_zero_to_one_hundred(self, rows) -> None:
        inputs = {
            f"S{i}": _inputs(f"S{i}", trend={W: None, DAY: t, H: None}, atr=str(a), ratio=str(r))
            for i, (t, a, r, _) in enumerate(rows)
        }
        strengths = {f"S{i}": _strength(str(s)) for i, (*_, s) in enumerate(rows)}
        scores = tradeability(inputs, session=SESSION, weights=WEIGHTS, strengths=strengths)
        assert set(scores) == set(inputs)  # every candidate is scored
        for score in scores.values():
            assert score.score is not None and D(0) <= score.score <= D(100)
            assert score.score == score.score.quantize(D("0.01"))

    @settings(max_examples=150, deadline=None)
    @given(
        st.decimals(min_value=D(0), max_value=D(1), places=4),
        st.decimals(min_value=D(0), max_value=D("0.5"), places=4),
    )
    def test_a_stronger_reading_never_lowers_the_score(self, rs: Decimal, bump: Decimal) -> None:
        def score(value: Decimal) -> Decimal:
            out = tradeability(
                {"A": _inputs("A"), "B": _inputs("B")},
                session=SESSION,
                weights=WEIGHTS,
                strengths={"A": _strength(str(value)), "B": _strength("0.5")},
            )
            assert out["A"].score is not None
            return out["A"].score

        assert score(min(D(1), rs + bump)) >= score(rs)

    def test_the_order_of_the_candidates_changes_nothing(self) -> None:
        a = {"A": _inputs("A"), "B": _inputs("B", ratio="2"), "C": _inputs("C", atr="9")}
        b = dict(reversed(list(a.items())))
        strengths = {k: _strength("0.6") for k in a}
        one = tradeability(a, session=SESSION, weights=WEIGHTS, strengths=strengths)
        two = tradeability(b, session=SESSION, weights=WEIGHTS, strengths=strengths)
        assert {k: v.score for k, v in one.items()} == {k: v.score for k, v in two.items()}
