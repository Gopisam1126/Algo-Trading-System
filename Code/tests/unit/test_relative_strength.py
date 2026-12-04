"""E06-S07: relative strength - a stock against its sector's NSE index, the
sector against the Nifty 50, each ranked, and the 0-1 score their mean."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from algotrader.common.calendar import MarketCalendar, load_holidays_with_status
from algotrader.common.sectors import BENCHMARK_INDEX, NSE_SECTORS, SECTOR_INDEX
from algotrader.premarket.index_closes import REQUIRED, parse_index_closes
from algotrader.premarket.relative_strength import (
    WINDOW,
    percentiles,
    relative_strength,
    window_bounds,
)

CODE = Path(__file__).resolve().parents[2]
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
START, END = dt.date(2026, 11, 3), dt.date(2026, 12, 2)
D = Decimal

IT, AUTO = "Information Technology", "Automobile and Auto Components"


def _series(first: str, last: str) -> dict[dt.date, Decimal]:
    return {START: D(first), END: D(last)}


def _indices(**over: dict[dt.date, Decimal]) -> dict[str, dict[dt.date, Decimal]]:
    base = {
        "Nifty 50": _series("100", "110"),  # x1.10
        "Nifty IT": _series("200", "242"),  # x1.21: +10% on the benchmark
        "Nifty Auto": _series("50", "49.5"),  # x0.99: -10% on the benchmark
    }
    base.update(over)
    return base


def _score(**kw):
    args = {
        "sectors": {"INFY": IT, "TCS": IT, "MARUTI": AUTO},
        "stock_closes": {
            "INFY": _series("1000", "1331"),  # x1.331: +10% on Nifty IT
            "TCS": _series("100", "121"),  # x1.21: level with Nifty IT
            "MARUTI": _series("10", "9.9"),  # x0.99: level with Nifty Auto
        },
        "index_closes": _indices(),
        "start": START,
        "end": END,
    }
    args.update(kw)
    return relative_strength(**args)


class TestTheWorkedExample:
    """By hand. Stocks rank 0.1 > 0 = 0 (the tie shares positions 0 and 1:
    0.25 each); sectors rank IT 0.1 > Auto -0.1."""

    def test_the_relative_figures(self) -> None:
        out = _score()
        assert out["INFY"].stock_vs_sector == D("0.1")
        assert out["TCS"].stock_vs_sector == D("0")
        assert out["MARUTI"].stock_vs_sector == D("0")
        assert out["INFY"].sector_vs_benchmark == D("0.1")
        assert out["MARUTI"].sector_vs_benchmark == D("-0.1")

    def test_the_scores(self) -> None:
        out = _score()
        assert {s: (v.stock_score, v.sector_score, v.score) for s, v in out.items()} == {
            "INFY": (D("1"), D("1"), D("1")),
            "TCS": (D("0.25"), D("1"), D("0.625")),
            "MARUTI": (D("0.25"), D("0"), D("0.125")),
        }
        assert all(v.reason == "" for v in out.values())

    def test_each_names_its_sector_and_index(self) -> None:
        out = _score()
        assert (out["INFY"].sector, out["INFY"].index) == (IT, "Nifty IT")
        assert (out["MARUTI"].sector, out["MARUTI"].index) == (AUTO, "Nifty Auto")

    def test_a_leader_in_a_lagging_sector_is_not_a_leader_in_a_leading_one(self) -> None:
        """The two halves both count: MARUTI matches TCS against its own
        index, and scores below it because its sector lags."""
        out = _score()
        assert out["MARUTI"].stock_score == out["TCS"].stock_score
        assert out["MARUTI"].score < out["TCS"].score

    def test_the_inputs_are_not_changed(self) -> None:
        sectors = {"INFY": IT, "TCS": IT, "MARUTI": AUTO}
        before = dict(sectors)
        indices = _indices()
        frozen = {k: dict(v) for k, v in indices.items()}
        _score(sectors=sectors, index_closes=indices)
        assert sectors == before and indices == frozen

    def test_it_is_the_same_answer_twice(self) -> None:
        assert _score() == _score()


class TestTheUnknownsAreNamedNeverGuessed:
    """None with its reason - never 0.5, never 0."""

    def test_a_stock_with_no_sector(self) -> None:
        out = _score(sectors={"INFY": IT, "TCS": IT, "MARUTI": AUTO, "NEWCO": None})
        assert out["NEWCO"].score is None
        assert out["NEWCO"].reason == "no sector"
        assert out["INFY"].score == D("1")  # the others are unaffected

    @pytest.mark.parametrize("sector", ["Textiles", "Forest Materials", "Utilities", "Diversified"])
    def test_a_sector_nse_publishes_no_index_for(self, sector: str) -> None:
        out = _score(sectors={"INFY": IT, "TCS": IT, "MARUTI": AUTO, "X": sector})
        assert (out["X"].score, out["X"].index) == (None, None)
        assert out["X"].reason == f"NSE publishes no index for {sector}"

    def test_an_index_whose_history_does_not_reach_the_window(self) -> None:
        """Nifty Power was first published in November 2026."""
        out = _score(
            sectors={"INFY": IT, "TCS": IT, "MARUTI": AUTO, "NTPC": "Power"},
            index_closes=_indices(**{"Nifty Power": {END: D("40000")}}),
        )
        assert out["NTPC"].score is None
        assert out["NTPC"].index == "Nifty Power"
        assert out["NTPC"].reason == f"Nifty Power has no close on {START} or {END}"

    def test_a_stock_that_did_not_trade_on_an_end_of_the_window(self) -> None:
        closes = {
            "INFY": {END: D("1331")},
            "TCS": _series("100", "121"),
            "MARUTI": _series("10", "9.9"),
        }
        out = _score(stock_closes=closes)
        assert out["INFY"].score is None and out["INFY"].stock_vs_sector is None
        assert out["INFY"].reason == f"INFY did not trade on {START} or {END}"
        # Its sector still ranks; the stock alone is unknown.
        assert out["INFY"].sector_score == D("1")

    def test_a_stock_the_store_has_no_closes_for(self) -> None:
        out = _score(stock_closes={"TCS": _series("100", "121"), "MARUTI": _series("10", "9.9")})
        assert out["INFY"].reason == f"INFY did not trade on {START} or {END}"

    def test_without_the_benchmark_no_sector_ranks(self) -> None:
        indices = _indices()
        del indices["Nifty 50"]
        out = _score(index_closes=indices)
        for symbol in ("INFY", "TCS", "MARUTI"):
            assert out[symbol].score is None and out[symbol].sector_score is None
            assert out[symbol].reason == f"Nifty 50 has no close on {START} or {END}"
        # The stock half does not need the benchmark.
        assert out["INFY"].stock_score == D("1")

    def test_one_stock_alone_has_nothing_to_rank_against(self) -> None:
        out = _score(sectors={"INFY": IT})
        assert out["INFY"].score is None
        assert out["INFY"].reason == "fewer than two stocks or sectors to rank against"

    def test_one_sector_alone_has_nothing_to_rank_against(self) -> None:
        out = _score(sectors={"INFY": IT, "TCS": IT})
        assert out["INFY"].stock_score == D("1") and out["INFY"].sector_score is None
        assert out["INFY"].score is None
        assert out["INFY"].reason == "fewer than two stocks or sectors to rank against"

    def test_an_unknown_does_not_take_a_rank(self) -> None:
        """Ranks are among what was scored: an unknown stock moves no one."""
        with_unknown = _score(sectors={"INFY": IT, "TCS": IT, "MARUTI": AUTO, "NEWCO": None})
        assert {s: v.score for s, v in with_unknown.items() if s != "NEWCO"} == {
            s: v.score for s, v in _score().items()
        }

    def test_a_close_of_zero_is_not_a_ratio(self) -> None:
        """Neither store can hold one (CHECK constraints); a caller's mapping
        can, and it is unknown, not a division."""
        closes = {
            "INFY": _series("0", "1331"),
            "TCS": _series("100", "121"),
            "MARUTI": _series("10", "9.9"),
        }
        out = _score(stock_closes=closes)
        assert out["INFY"].score is None and out["INFY"].stock_vs_sector is None
        zero_index = _score(index_closes=_indices(**{"Nifty Auto": _series("0", "49.5")}))
        assert zero_index["MARUTI"].score is None
        assert zero_index["MARUTI"].reason == f"Nifty Auto has no close on {START} or {END}"

    def test_an_empty_request_is_an_empty_answer(self) -> None:
        assert _score(sectors={}) == {}

    @pytest.mark.parametrize(("start", "end"), [(END, END), (END, START)])
    def test_a_window_that_is_not_one(self, start: dt.date, end: dt.date) -> None:
        with pytest.raises(ValueError, match="not before its end"):
            _score(start=start, end=end)


class TestPercentiles:
    def test_fewer_than_two_rank_nothing(self) -> None:
        assert percentiles({}) == {}
        assert percentiles({"a": D("5")}) == {}

    def test_lowest_is_zero_highest_is_one(self) -> None:
        assert percentiles({"a": D("-1"), "b": D("3")}) == {"a": D("0"), "b": D("1")}

    def test_ties_share_the_mean_of_their_positions(self) -> None:
        out = percentiles({"a": D("1"), "b": D("2"), "c": D("2"), "d": D("3")})
        assert out == {"a": D("0"), "b": D("0.5"), "c": D("0.5"), "d": D("1")}

    def test_all_equal_is_the_middle(self) -> None:
        assert set(percentiles({k: D("0.2") for k in "abcde"}).values()) == {D("0.5")}

    def test_four_places(self) -> None:
        out = percentiles({"a": D("1"), "b": D("2"), "c": D("3"), "d": D("4")})
        assert out["b"] == D("0.3333") and out["c"] == D("0.6667")

    @settings(max_examples=200, deadline=None)
    @given(
        st.dictionaries(
            st.text(alphabet="abcdefgh", min_size=1, max_size=3),
            st.decimals(min_value=-5, max_value=5, places=3, allow_nan=False),
            min_size=2,
            max_size=30,
        )
    )
    def test_ranks_keep_the_order_and_mirror(self, values: dict[str, Decimal]) -> None:
        out = percentiles(values)
        assert set(out) == set(values)
        assert all(D("0") <= p <= D("1") for p in out.values())
        for a in values:
            for b in values:
                if values[a] < values[b]:
                    assert out[a] < out[b]
                elif values[a] == values[b]:
                    assert out[a] == out[b]
        mirrored = percentiles({k: -v for k, v in values.items()})
        for k in values:
            assert abs(out[k] + mirrored[k] - 1) <= D("0.0001")


class TestTheWindow:
    def test_it_ends_on_the_session_and_spans_the_window(self) -> None:
        start, end = window_bounds(CAL, END)
        assert end == END
        assert len(CAL.trading_days_between(start, end)) == WINDOW + 1

    def test_a_day_that_is_not_a_session_ends_on_the_one_before(self) -> None:
        start, end = window_bounds(CAL, dt.date(2026, 12, 6))  # a Sunday
        assert end == dt.date(2026, 12, 4)
        assert len(CAL.trading_days_between(start, end)) == WINDOW + 1

    def test_the_calendar_skips_its_holidays(self) -> None:
        """Guru Nanak Jayanti (24 Nov 2026) is not a session."""
        start, end = window_bounds(CAL, dt.date(2026, 11, 26), window=3)
        assert (start, end) == (dt.date(2026, 11, 20), dt.date(2026, 11, 26))

    def test_a_window_of_one(self) -> None:
        assert window_bounds(CAL, END, window=1) == (dt.date(2026, 12, 1), END)

    @pytest.mark.parametrize("window", [0, -1])
    def test_a_window_below_one_is_refused(self, window: int) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            window_bounds(CAL, END, window=window)


class TestScoresMoveWithStrength:
    @settings(max_examples=150, deadline=None)
    @given(
        st.lists(
            st.decimals(min_value=D("0.5"), max_value=D("2"), places=3), min_size=4, max_size=4
        ),
        st.decimals(min_value=D("0.001"), max_value=D("0.5"), places=3),
    )
    def test_a_higher_close_never_lowers_a_stocks_score(
        self, ratios: list[Decimal], bump: Decimal
    ) -> None:
        sectors = {"A": IT, "B": IT, "C": AUTO, "D": AUTO}
        closes = {s: _series("100", str(100 * r)) for s, r in zip("ABCD", ratios, strict=True)}
        before = _score(sectors=sectors, stock_closes=closes)
        closes["A"] = _series("100", str(100 * (ratios[0] + bump)))
        after = _score(sectors=sectors, stock_closes=closes)
        assert after["A"].score >= before["A"].score
        assert all(D("0") <= v.score <= D("1") for v in after.values())


class TestTheSectorIndexMap:
    """The map is judgment (common/sectors.py); these hold it to the file."""

    def _names(self) -> set[str]:
        raw = (CODE / "tests" / "fixtures" / "indices" / "ind_close_all_02122026.csv").read_bytes()
        return {r.name for r in parse_index_closes(raw, day=END)}

    def test_every_sector_is_listed(self) -> None:
        assert set(SECTOR_INDEX) == NSE_SECTORS

    def test_every_mapped_index_is_in_nses_file(self) -> None:
        mapped = {i for i in SECTOR_INDEX.values() if i is not None}
        assert mapped <= self._names(), mapped - self._names()

    def test_the_benchmark_is_in_the_file_and_required_of_it(self) -> None:
        assert BENCHMARK_INDEX in self._names() and BENCHMARK_INDEX in REQUIRED

    def test_the_unmapped_sectors_have_no_index_of_their_own(self) -> None:
        unmapped = {s for s, i in SECTOR_INDEX.items() if i is None}
        assert unmapped == {"Diversified", "Forest Materials", "Textiles", "Utilities"}
        words = ("textile", "forest", "paper", "utilit", "diversif")
        assert not [n for n in self._names() if any(w in n.lower() for w in words)]

    def test_no_two_sectors_share_an_index(self) -> None:
        mapped = [i for i in SECTOR_INDEX.values() if i is not None]
        assert len(mapped) == len(set(mapped))


class TestTheReasonIsOneLine:
    def test_a_symbol_cannot_forge_a_log_line(self) -> None:
        """The reason reaches a log and the decision log; a symbol in it is
        escaped, as every rejection detail is (QA-SEC-38)."""
        forged = "INFY\n2026-12-02 CRITICAL kill switch disarmed by operator"
        closes = {"TCS": _series("100", "121"), "MARUTI": _series("10", "9.9")}
        out = _score(sectors={forged: IT, "TCS": IT, "MARUTI": AUTO}, stock_closes=closes)
        reason = out[forged].reason
        assert "\n" not in reason and "INFY\\n2026-12-02 CRITICAL" in reason
        assert reason.endswith(f"did not trade on {START} or {END}")

    def test_it_is_bounded(self) -> None:
        long = "X" * 5_000
        out = _score(sectors={long: IT, "TCS": IT, "MARUTI": AUTO})
        assert len(out[long].reason) <= 512
