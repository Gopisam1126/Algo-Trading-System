"""E03-S05: weekly bars from the daily ones - the week's sessions, its edges, the arithmetic.

Against the real 2026 holiday list (``config/nse_holidays.yaml``), and against
an independent implementation: the ISO calendar's week numbers over the same
daily bars (the SIT adds a pandas resample of every symbol and week of 2026).
"""

from __future__ import annotations

import datetime as dt
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from algotrader.common.calendar import (
    IST,
    HolidayDataError,
    MarketCalendar,
    load_holidays_with_status,
)
from algotrader.common.enums import Timeframe
from algotrader.common.models.market import Bar
from algotrader.common.weekly import Week, sealed_weeks, weekly_bar, weekly_bars

CODE = Path(__file__).resolve().parents[2]
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
#: The same list before 2027's was added (E04-S07): the next year is missing.
CAL_2026 = MarketCalendar(
    frozenset(d for d in _STATUS.dates if d.year == 2026), covers_years=frozenset({2026})
)
STORE_FIRST = dt.date(2026, 1, 1)  # where the bhavcopy backfill begins: a Thursday


def _open(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(9, 15), tzinfo=IST).astimezone(dt.UTC)


def _day(
    day: dt.date,
    o: str = "100",
    h: str = "110",
    lo: str = "90",
    c: str = "105",
    v: int = 1000,
    *,
    vwap: str | None = "101",
    trades: int | None = 10,
    synthetic: bool = False,
    symbol: str = "INFY",
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "timeframe": "1d",
        "open_ts": _open(day),
        "open": Decimal(o),
        "high": Decimal(h),
        "low": Decimal(lo),
        "close": Decimal(c),
        "volume": v,
        "trade_count": trades,
        "vwap": None if vwap is None else Decimal(vwap),
        "synthetic": synthetic,
    }


def _week(monday: dt.date) -> Week:
    return Week(monday, tuple(CAL.trading_days_between(monday, monday + dt.timedelta(days=6))))


class TestSealedWeeks:
    def test_the_week_in_progress_is_not_sealed(self) -> None:
        """Thursday 3 Dec 2026: the week of 30 Nov has a session after it."""
        weeks = sealed_weeks(CAL, through=dt.date(2026, 12, 3), store_first=STORE_FIRST, count=1)
        assert [w.monday for w in weeks] == [dt.date(2026, 11, 23)]

    def test_a_week_ending_on_through_is_sealed(self) -> None:
        weeks = sealed_weeks(CAL, through=dt.date(2026, 11, 27), store_first=STORE_FIRST, count=1)
        assert [w.monday for w in weeks] == [dt.date(2026, 11, 23)]
        # Guru Nanak Jayanti, Tuesday 24 Nov, is not one of its sessions.
        assert weeks[0].sessions == (
            dt.date(2026, 11, 23),
            dt.date(2026, 11, 25),
            dt.date(2026, 11, 26),
            dt.date(2026, 11, 27),
        )

    def test_a_week_whose_monday_is_a_holiday_opens_on_tuesday(self) -> None:
        """Republic Day, Monday 26 Jan 2026: four sessions, stamped at the
        first one's 09:15 IST open."""
        (week,) = sealed_weeks(CAL, through=dt.date(2026, 1, 30), store_first=STORE_FIRST, count=1)
        assert week.monday == dt.date(2026, 1, 26)
        assert week.sessions == tuple(dt.date(2026, 1, d) for d in (27, 28, 29, 30))
        assert week.open_ts == dt.datetime(2026, 1, 27, 3, 45, tzinfo=dt.UTC)

    def test_the_week_the_store_begins_in_is_not_a_week(self) -> None:
        """The backfill began on Thursday 1 Jan 2026; that week's Monday to
        Wednesday were sessions the store never loaded (and 2025 is a year the
        calendar does not cover), so the weeks begin on 5 Jan."""
        weeks = sealed_weeks(CAL, through=dt.date(2026, 1, 30), store_first=STORE_FIRST, count=99)
        assert [w.monday.isoformat() for w in weeks] == [
            "2026-01-05",
            "2026-01-12",
            "2026-01-19",
            "2026-01-26",
        ]

    @pytest.mark.parametrize(
        ("store_first", "kept"),
        [(dt.date(2026, 1, 27), True), (dt.date(2026, 1, 28), False)],
        ids=["first-session-of-the-week", "mid-week"],
    )
    def test_a_store_beginning_inside_a_week(self, store_first: dt.date, kept: bool) -> None:
        """The week of 26 Jan opened on Tuesday 27 Jan: a store that begins
        then holds the whole week, one that begins a day later does not."""
        weeks = sealed_weeks(CAL, through=dt.date(2026, 1, 30), store_first=store_first, count=9)
        assert (dt.date(2026, 1, 26) in [w.monday for w in weeks]) is kept

    def test_count_bounds_the_walk_and_the_weeks_are_oldest_first(self) -> None:
        weeks = sealed_weeks(CAL, through=dt.date(2026, 11, 27), store_first=STORE_FIRST, count=3)
        assert [w.monday for w in weeks] == [
            dt.date(2026, 11, 9),
            dt.date(2026, 11, 16),
            dt.date(2026, 11, 23),
        ]
        # Balipratipada, Tuesday 10 Nov, is not a session of the first.
        assert dt.date(2026, 11, 10) not in weeks[0].sessions
        assert len(weeks[0].sessions) == 4

    def test_a_week_running_into_an_uncovered_year_is_in_progress(self) -> None:
        """Thursday 31 Dec 2026: the week of 28 Dec ends in 2027, which the
        calendar does not cover - its last session cannot be known, so it is
        not sealed. The one before it is (Christmas off)."""
        weeks = sealed_weeks(
            CAL_2026, through=dt.date(2026, 12, 31), store_first=STORE_FIRST, count=1
        )
        assert [w.monday for w in weeks] == [dt.date(2026, 12, 21)]
        assert len(weeks[0].sessions) == 4

    def test_a_week_across_the_year_end_is_sealed_when_both_years_are_listed(self) -> None:
        """The control, on the shipped list: Friday 1 Jan 2027 ends the week of
        28 Dec, so on the 8th that week and the next are both sealed."""
        weeks = sealed_weeks(CAL, through=dt.date(2027, 1, 8), store_first=STORE_FIRST, count=2)
        assert [w.monday for w in weeks] == [dt.date(2026, 12, 28), dt.date(2027, 1, 4)]
        assert weeks[0].sessions[-1] == dt.date(2027, 1, 1)
        assert [len(w.sessions) for w in weeks] == [5, 5]

    def test_a_through_the_calendar_does_not_cover_is_refused(self) -> None:
        with pytest.raises(HolidayDataError, match="the loaded holiday list covers"):
            sealed_weeks(CAL_2026, through=dt.date(2027, 1, 8), store_first=STORE_FIRST, count=1)

    def test_an_earlier_uncovered_year_is_where_the_walk_stops(self) -> None:
        """A store reaching into 2025 still yields no week the calendar cannot
        answer for."""
        weeks = sealed_weeks(
            CAL, through=dt.date(2026, 1, 16), store_first=dt.date(2025, 6, 2), count=99
        )
        assert [w.monday for w in weeks] == [dt.date(2026, 1, 5), dt.date(2026, 1, 12)]

    def test_the_series_stays_contiguous_across_a_year_the_calendar_lacks(self) -> None:
        """A calendar holding 2024 and 2026 but not 2025: the walk stops at the
        first week it cannot answer for, so no series jumps a year."""
        gap_year = MarketCalendar(_STATUS.dates, covers_years={2024, 2026})
        weeks = sealed_weeks(
            gap_year, through=dt.date(2026, 1, 16), store_first=dt.date(2024, 1, 1), count=999
        )
        assert [w.monday for w in weeks] == [dt.date(2026, 1, 5), dt.date(2026, 1, 12)]

    def test_a_count_below_one_is_refused(self) -> None:
        with pytest.raises(ValueError, match="at least 1"):
            sealed_weeks(CAL, through=dt.date(2026, 11, 27), store_first=STORE_FIRST, count=0)

    @pytest.mark.parametrize(
        ("monday", "sessions"),
        [
            (dt.date(2026, 1, 27), (dt.date(2026, 1, 27),)),
            (dt.date(2026, 1, 26), ()),
            (dt.date(2026, 1, 26), (dt.date(2026, 2, 2),)),
            (dt.date(2026, 1, 26), (dt.date(2026, 1, 28), dt.date(2026, 1, 27))),
        ],
        ids=["not-a-monday", "no-session", "outside-the-week", "out-of-order"],
    )
    def test_a_week_is_checked_at_construction(self, monday, sessions) -> None:
        with pytest.raises(
            ValueError,
            match=(r"is not a Monday|has no session|" r"lists sessions outside it or out of order"),
        ):
            Week(monday, sessions)


class TestOneWeeksBar:
    WEEK = _week(dt.date(2026, 11, 16))  # five sessions, 16-20 Nov

    def test_the_bar_is_the_weeks_sessions(self) -> None:
        days = [
            _day(dt.date(2026, 11, 16), "100", "104", "99", "103", 100, vwap="101", trades=5),
            _day(dt.date(2026, 11, 17), "103", "112", "101", "110", 300, vwap="108", trades=7),
            _day(dt.date(2026, 11, 18), "110", "111", "95", "96", 200, vwap="100", trades=6),
            _day(dt.date(2026, 11, 19), "96", "99", "94", "98", 100, vwap="97", trades=4),
            _day(dt.date(2026, 11, 20), "98", "107", "97", "106", 300, vwap="104", trades=8),
        ]
        bar = weekly_bar(self.WEEK, days)
        assert bar == {
            "symbol": "INFY",
            "timeframe": Timeframe.W1.value,
            "open_ts": _open(dt.date(2026, 11, 16)),
            "open": Decimal("100"),
            "high": Decimal("112"),
            "low": Decimal("94"),
            "close": Decimal("106"),
            "volume": 1000,
            "trade_count": 30,
            # (101*100 + 108*300 + 100*200 + 97*100 + 104*300) / 1000
            "vwap": Decimal("103.4000"),
            "synthetic": False,
        }
        assert Bar(**bar).timeframe is Timeframe.W1  # the model takes it as it is

    def test_the_vwap_is_weighted_and_quantised_as_a_price(self) -> None:
        days = [
            _day(dt.date(2026, 11, 16), v=1, vwap="100.0001"),
            _day(dt.date(2026, 11, 17), v=2, vwap="200.0002"),
        ]
        bar = weekly_bar(self.WEEK, days)
        assert bar is not None
        # (100.0001 + 400.0004) / 3 = 166.666833... -> four places, half up
        assert bar["vwap"] == Decimal("166.6668")
        Bar(**bar)  # Price allows four decimal places; more would refuse

    @pytest.mark.parametrize(
        ("change", "field"),
        [({"trades": None}, "trade_count"), ({"vwap": None}, "vwap")],
        ids=["trade-count", "vwap"],
    )
    def test_one_unknown_day_makes_the_week_unknown(self, change, field) -> None:
        days = [_day(dt.date(2026, 11, 16)), _day(dt.date(2026, 11, 17), **change)]
        bar = weekly_bar(self.WEEK, days)
        assert bar is not None and bar[field] is None

    def test_no_volume_is_no_vwap(self) -> None:
        bar = weekly_bar(self.WEEK, [_day(dt.date(2026, 11, 16), v=0, synthetic=True)])
        assert bar is not None and bar["vwap"] is None and bar["volume"] == 0

    def test_synthetic_only_when_every_day_was(self) -> None:
        mixed = [_day(dt.date(2026, 11, 16), synthetic=True), _day(dt.date(2026, 11, 17))]
        every = [_day(dt.date(2026, 11, 16), synthetic=True)]
        assert weekly_bar(self.WEEK, mixed)["synthetic"] is False  # type: ignore[index]
        assert weekly_bar(self.WEEK, every)["synthetic"] is True  # type: ignore[index]

    def test_a_stock_that_traded_two_days_is_a_bar_of_them_stamped_with_the_week(self) -> None:
        """The bhavcopy lists only what traded: an absent day is a day it did
        not, and the week is the days it did. The stamp is still the week's."""
        days = [
            _day(dt.date(2026, 11, 17), "50", "55", "49", "54", 10),
            _day(dt.date(2026, 11, 19), "54", "60", "53", "58", 20),
        ]
        bar = weekly_bar(self.WEEK, days)
        assert bar is not None
        assert (bar["open"], bar["close"], bar["volume"]) == (Decimal("50"), Decimal("58"), 30)
        assert bar["open_ts"] == _open(dt.date(2026, 11, 16))

    def test_a_week_without_trades_has_no_bar(self) -> None:
        assert weekly_bar(self.WEEK, [_day(dt.date(2026, 11, 23))]) is None

    @pytest.mark.parametrize(
        "day",
        [dt.date(2026, 11, 21), dt.date(2026, 11, 22)],
        ids=["saturday", "sunday"],
    )
    def test_a_daily_bar_on_a_day_the_calendar_does_not_trade_is_refused(self, day) -> None:
        with pytest.raises(ValueError, match="does not trade"):
            weekly_bar(self.WEEK, [_day(dt.date(2026, 11, 20)), _day(day)])

    def test_a_naive_open_ts_is_refused(self) -> None:
        """Its IST date - which week it is in - would be a guess."""
        naive = {**_day(dt.date(2026, 11, 16)), "open_ts": dt.datetime(2026, 11, 16, 9, 15)}
        with pytest.raises(ValueError, match="timezone-aware"):
            weekly_bar(self.WEEK, [naive])

    def test_a_bar_on_a_holiday_is_refused(self) -> None:
        week = _week(dt.date(2026, 11, 9))
        with pytest.raises(ValueError, match="2026-11-10"):
            weekly_bar(week, [_day(dt.date(2026, 11, 10))])

    @pytest.mark.parametrize(
        ("days", "message"),
        [
            (
                [_day(dt.date(2026, 11, 16)), _day(dt.date(2026, 11, 17), symbol="TCS")],
                "one symbol",
            ),
            ([{**_day(dt.date(2026, 11, 16)), "timeframe": "1h"}], "1d bars only"),
            ([_day(dt.date(2026, 11, 17)), _day(dt.date(2026, 11, 16))], "time order"),
            ([_day(dt.date(2026, 11, 16)), _day(dt.date(2026, 11, 16))], "one per session"),
        ],
        ids=["two-symbols", "not-daily", "out-of-order", "a-day-twice"],
    )
    def test_the_series_is_checked(self, days, message) -> None:
        with pytest.raises(ValueError, match=message):
            weekly_bar(self.WEEK, days)


class TestManyWeeks:
    def test_weeks_group_by_iso_week_and_an_untraded_week_is_absent(self) -> None:
        weeks = sealed_weeks(CAL, through=dt.date(2026, 11, 27), store_first=STORE_FIRST, count=3)
        days = [
            _day(dt.date(2026, 11, 9), c="101"),
            _day(dt.date(2026, 11, 13), c="102"),
            # nothing in the week of 16 Nov
            _day(dt.date(2026, 11, 27), c="103"),
            _day(dt.date(2026, 11, 30), c="104"),  # outside every week asked for
        ]
        bars = weekly_bars(days, weeks)
        assert [(b["open_ts"], b["close"]) for b in bars] == [
            (_open(dt.date(2026, 11, 9)), Decimal("102")),
            (_open(dt.date(2026, 11, 23)), Decimal("103")),
        ]


# -- the independent implementation -------------------------------------------

#: The sealed weeks of 2026 a generated series is drawn from.
_WEEKS = sealed_weeks(CAL, through=dt.date(2026, 11, 27), store_first=STORE_FIRST, count=99)
_PRICES = st.integers(min_value=1, max_value=5_000_000).map(lambda n: Decimal(n) / 100)
_SPREADS = st.integers(min_value=0, max_value=50_000).map(lambda n: Decimal(n) / 100)


@st.composite
def _series(draw: Any) -> tuple[list[Week], list[dict[str, Any]]]:
    start = draw(st.integers(min_value=0, max_value=len(_WEEKS) - 1))
    weeks = _WEEKS[start : start + draw(st.integers(min_value=1, max_value=6))]
    days: list[dict[str, Any]] = []
    for week in weeks:
        for session in week.sessions:
            if not draw(st.booleans()):
                continue  # did not trade that day
            o, c = draw(_PRICES), draw(_PRICES)
            h = max(o, c) + draw(_SPREADS)
            lo = max(Decimal("0.01"), min(o, c) - draw(_SPREADS))
            days.append(
                _day(
                    session,
                    str(o),
                    str(h),
                    str(lo),
                    str(c),
                    draw(st.integers(min_value=1, max_value=10**9)),
                    vwap=str(draw(_PRICES)),
                )
            )
    return weeks, days


def _by_iso_week(days: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The oracle, written out here: group by the ISO calendar's (year, week)
    of each IST date - not the Monday arithmetic and calendar sessions the code
    uses - and aggregate each group plainly."""
    groups: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for d in days:
        iso = d["open_ts"].astimezone(IST).date().isocalendar()
        groups.setdefault((iso.year, iso.week), []).append(d)
    out = []
    for key in sorted(groups):
        g = groups[key]
        volume = sum(x["volume"] for x in g)
        weighted = sum(x["vwap"] * x["volume"] for x in g)
        out.append(
            {
                "iso": key,
                "open": g[0]["open"],
                "high": max(x["high"] for x in g),
                "low": min(x["low"] for x in g),
                "close": g[-1]["close"],
                "volume": volume,
                "vwap": (weighted / volume).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            }
        )
    return out


class TestAgainstAnIndependentGrouping:
    """Task 3: an independent implementation over the same daily bars - the ISO
    calendar's week numbers and a plain aggregation. (The SIT compares every
    symbol and week of 2026 with a pandas resample; pandas is the research
    extra's, which CI's test environment does not install - a test importing it
    failed CI Run 222 at collection.)"""

    @settings(max_examples=150, deadline=None)
    @given(_series())
    def test_every_week_agrees(self, generated) -> None:
        weeks, days = generated
        ours = weekly_bars(days, weeks)
        theirs = _by_iso_week(days)
        assert len(ours) == len(theirs)
        for bar, want in zip(ours, theirs, strict=True):
            iso = bar["open_ts"].astimezone(IST).date().isocalendar()
            assert (iso.year, iso.week) == want["iso"]
            for field in ("open", "high", "low", "close", "volume", "vwap"):
                assert bar[field] == want[field], field
