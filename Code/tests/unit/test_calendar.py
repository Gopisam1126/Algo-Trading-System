"""Tests for the NSE calendar — particularly the per-stock square-off logic.

Constraint C5 says every intraday position must close on OUR schedule, before
the broker's auto square-off.  Since NSE's Closing Auction Session went live
on 2026-08-03 the broker's deadline differs per stock, so these tests exist to
catch a regression that would otherwise show up as unexplained daily slippage.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from algotrader.common.calendar import (
    CAS_SCHEDULE,
    IST,
    SQUAREOFF_CAS_STOCKS,
    SQUAREOFF_FNO,
    SQUAREOFF_NON_CAS,
    CasSession,
    HolidayDataError,
    MarketCalendar,
    _check_cas_schedule,
    cas_session_on,
    load_holidays_with_status,
)


@pytest.fixture
def cal() -> MarketCalendar:
    return MarketCalendar(
        holidays=frozenset({date(2026, 8, 15)}), allow_uncovered=True
    )  # Independence Day


def ist_at(y: int, m: int, d: int, hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=IST)


class TestTradingDays:
    def test_weekday_is_trading_day(self, cal: MarketCalendar) -> None:
        assert cal.is_trading_day(date(2026, 8, 4))  # Tuesday

    def test_saturday_is_not(self, cal: MarketCalendar) -> None:
        assert not cal.is_trading_day(date(2026, 8, 8))  # Saturday

    def test_holiday_is_not(self, cal: MarketCalendar) -> None:
        assert not cal.is_trading_day(date(2026, 8, 15))

    def test_next_trading_day_skips_weekend(self, cal: MarketCalendar) -> None:
        assert cal.next_trading_day(date(2026, 8, 7)) == date(2026, 8, 10)  # Fri -> Mon


class TestSessionState:
    def test_pre_open_window(self, cal: MarketCalendar) -> None:
        assert cal.is_pre_open(ist_at(2026, 8, 4, 9, 5))
        assert not cal.is_pre_open(ist_at(2026, 8, 4, 9, 20))

    def test_market_open_window(self, cal: MarketCalendar) -> None:
        assert cal.is_market_open(ist_at(2026, 8, 4, 11, 0))
        assert not cal.is_market_open(ist_at(2026, 8, 4, 8, 0))
        assert not cal.is_market_open(ist_at(2026, 8, 4, 16, 0))

    def test_cas_stock_continuous_ends_earlier(self, cal: MarketCalendar) -> None:
        """From 3 Aug to 4 Dec 2026 CAS-scope stocks stopped continuous trading
        at 15:15, not 15:30."""
        at_1520 = ist_at(2026, 8, 4, 15, 20)
        assert not cal.is_continuous_for(at_1520, is_cas_stock=True)
        assert cal.is_continuous_for(at_1520, is_cas_stock=False)


class TestTheCasScheduleChangesOn7Dec2026:
    """E04-S08. NSE's circulars of 6 Nov 2026: from 7 Dec 2026 a CAS stock trades
    continuously to 15:30 and the auction runs 15:30-15:40. The times below are
    NSE's published ones, written by hand - never read from the calendar's own
    constants, which would let a wrong constant agree with itself (ENG-020)."""

    @pytest.mark.parametrize(
        ("day", "last_continuous", "first_auction"),
        [
            # 4 Dec 2026, the last Friday under the August rules: 15:15.
            ((2026, 12, 4), (15, 14, 59), (15, 15, 0)),
            # 7 Dec 2026, the first day under the new rules: 15:30.
            ((2026, 12, 7), (15, 29, 59), (15, 30, 0)),
            # A later day keeps the new rules.
            ((2026, 12, 24), (15, 29, 59), (15, 30, 0)),
            # The first CAS day, 3 Aug 2026: 15:15.
            ((2026, 8, 3), (15, 14, 59), (15, 15, 0)),
        ],
    )
    def test_a_cas_stock_trades_continuously_until_that_days_cutoff(
        self,
        cal: MarketCalendar,
        day: tuple[int, int, int],
        last_continuous: tuple[int, int, int],
        first_auction: tuple[int, int, int],
    ) -> None:
        assert cal.is_continuous_for(ist_at(*day, *last_continuous), is_cas_stock=True)
        assert not cal.is_continuous_for(ist_at(*day, *first_auction), is_cas_stock=True)

    def test_before_cas_existed_a_cas_stock_traded_to_15_30(self, cal: MarketCalendar) -> None:
        """31 Jul 2026, the Friday before CAS went live: no auction carve-out."""
        assert cal.is_continuous_for(ist_at(2026, 7, 31, 15, 20), is_cas_stock=True)

    @pytest.mark.parametrize("day", [(2026, 7, 31), (2026, 8, 4), (2026, 12, 4), (2026, 12, 7)])
    def test_a_non_cas_stock_trades_to_15_30_on_every_date(
        self, cal: MarketCalendar, day: tuple[int, int, int]
    ) -> None:
        """Control: the change is for CAS-scope stocks only."""
        assert cal.is_continuous_for(ist_at(*day, 15, 29, 59), is_cas_stock=False)
        assert not cal.is_continuous_for(ist_at(*day, 15, 30), is_cas_stock=False)

    def test_the_schedule_in_force_is_the_latest_entry_on_or_before_the_day(self) -> None:
        assert cas_session_on(date(2026, 8, 2)) is None
        assert cas_session_on(date(2026, 12, 6)) == CasSession(
            effective=date(2026, 8, 3), continuous_end=time(15, 15), auction_end=time(15, 35)
        )
        assert cas_session_on(date(2026, 12, 7)) == CasSession(
            effective=date(2026, 12, 7), continuous_end=time(15, 30), auction_end=time(15, 40)
        )

    def test_the_cas_square_off_precedes_every_continuous_end(self) -> None:
        """15:10 is before 15:15 and 15:30: the change gives a CAS position no
        later exit - Zerodha's post-change CAS square-off is unpublished, and its
        current one (15:12, read 20 Nov 2026) is after ours."""
        for entry in CAS_SCHEDULE:
            assert time(15, 10) < entry.continuous_end

    @pytest.mark.parametrize(
        ("schedule", "match"),
        [
            (
                (
                    CasSession(date(2026, 12, 7), time(15, 30), time(15, 40)),
                    CasSession(date(2026, 8, 3), time(15, 15), time(15, 35)),
                ),
                "increasing date order",
            ),
            ((CasSession(date(2026, 12, 7), time(15, 45), time(15, 50)),), "by 15:30"),
            (
                (CasSession(date(2026, 12, 7), time(15, 5), time(15, 40)),),
                "after the CAS square-off",
            ),
            ((CasSession(date(2026, 12, 7), time(15, 30), time(15, 30)),), "ends before it starts"),
        ],
    )
    def test_an_impossible_schedule_does_not_load(
        self, schedule: tuple[CasSession, ...], match: str
    ) -> None:
        with pytest.raises(ValueError, match=match):
            _check_cas_schedule(schedule)

    def test_the_shipped_schedule_passes_its_own_check(self) -> None:
        """Control for the refusals above."""
        _check_cas_schedule(CAS_SCHEDULE)

    def test_naive_datetime_rejected(self, cal: MarketCalendar) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            cal.is_market_open(datetime(2026, 8, 4, 11, 0))


class TestSquareOffDeadlines:
    """The per-stock deadline is the whole point of this section."""

    def test_broker_times_differ_by_stock_class(self, cal: MarketCalendar) -> None:
        assert cal.broker_squareoff_time(is_cas_stock=True) == SQUAREOFF_CAS_STOCKS
        assert cal.broker_squareoff_time(is_cas_stock=False) == SQUAREOFF_NON_CAS
        assert cal.broker_squareoff_time(is_cas_stock=False, is_fno=True) == SQUAREOFF_FNO

    def test_cas_deadline_is_earlier_than_non_cas(self, cal: MarketCalendar) -> None:
        d = date(2026, 8, 4)
        cas = cal.squareoff_deadline(d, is_cas_stock=True)
        non_cas = cal.squareoff_deadline(d, is_cas_stock=False)
        assert cas < non_cas, "CAS stocks must square off earlier"

    @pytest.mark.parametrize("is_cas,is_fno", [(True, False), (False, False), (False, True)])
    def test_our_deadline_always_precedes_brokers(
        self, cal: MarketCalendar, is_cas: bool, is_fno: bool
    ) -> None:
        """Constraint C5, stated directly.

        We must never be the one being force-closed.
        """
        d = date(2026, 8, 4)
        ours = cal.squareoff_deadline(d, is_cas_stock=is_cas, is_fno=is_fno, buffer_minutes=5)
        broker_time = cal.broker_squareoff_time(is_cas_stock=is_cas, is_fno=is_fno)
        theirs = datetime.combine(d, broker_time, tzinfo=IST).astimezone(UTC)
        assert ours < theirs

    def test_deadline_is_utc(self, cal: MarketCalendar) -> None:
        deadline = cal.squareoff_deadline(date(2026, 8, 4), is_cas_stock=True)
        assert deadline.tzinfo is not None
        assert deadline.utcoffset() == datetime.now(UTC).utcoffset()

    def test_minutes_to_squareoff_counts_down(self, cal: MarketCalendar) -> None:
        moment = ist_at(2026, 8, 4, 14, 0)
        mins = cal.minutes_to_squareoff(moment, is_cas_stock=True, buffer_minutes=5)
        assert 60 < mins < 70  # 14:00 -> 15:05 is 65 minutes


class TestBarAlignment:
    """Bars align to the session start (09:15), not to wall-clock hours."""

    def test_15m_bar_aligns_to_session_start(self, cal: MarketCalendar) -> None:
        aligned = cal.bar_open_time(ist_at(2026, 8, 4, 9, 37), 900)
        assert aligned.astimezone(IST).time() == time(9, 30)

    def test_first_bar_of_session(self, cal: MarketCalendar) -> None:
        aligned = cal.bar_open_time(ist_at(2026, 8, 4, 9, 20), 900)
        assert aligned.astimezone(IST).time() == time(9, 15)

    def test_hourly_bar_is_not_wall_clock_aligned(self, cal: MarketCalendar) -> None:
        """An hourly bar runs 09:15-10:15, NOT 09:00-10:00."""
        aligned = cal.bar_open_time(ist_at(2026, 8, 4, 10, 5), 3600)
        assert aligned.astimezone(IST).time() == time(9, 15)

    @pytest.mark.parametrize(("hour", "minute"), [(8, 30), (9, 7), (15, 30), (15, 45)])
    def test_a_moment_outside_the_session_belongs_to_no_bar(
        self, cal: MarketCalendar, hour: int, minute: int
    ) -> None:
        """CHANGED 16 Nov 2026 (audit TRD-013): this asserted that 08:30 was
        CLAMPED to 09:15 - which put pre-open prints into the bar the opening
        range is built from. Outside 09:15-15:30 there is no bar to name."""
        with pytest.raises(ValueError, match="outside the continuous session"):
            cal.bar_open_time(ist_at(2026, 8, 4, hour, minute), 300)

    def test_the_last_moment_of_the_session_still_has_a_bar(self, cal: MarketCalendar) -> None:
        aligned = cal.bar_open_time(ist_at(2026, 8, 4, 15, 29), 300)
        assert aligned.astimezone(IST).time() == time(15, 25)


class TestOneBarCloseDefinition:
    """Audit ENG-022: two definitions of a bar's close disagreed by 45 minutes
    for the day's last hourly bar."""

    @pytest.mark.parametrize(
        ("open_at", "seconds", "close_at"),
        [
            ((9, 15), 300, (9, 20)),
            ((14, 15), 3600, (15, 15)),
            ((15, 15), 3600, (15, 30)),
            ((15, 15), 900, (15, 30)),
            ((9, 15), 86_400, (15, 30)),
        ],
    )
    def test_a_bar_closes_at_its_interval_or_the_session_close(
        self, open_at: tuple[int, int], seconds: int, close_at: tuple[int, int]
    ) -> None:
        from algotrader.common.calendar import bar_close_time

        opened = ist_at(2026, 8, 4, *open_at)
        assert bar_close_time(opened, seconds) == ist_at(2026, 8, 4, *close_at)

    def test_a_naive_open_is_refused(self) -> None:
        import datetime as _dt

        from algotrader.common.calendar import bar_close_time

        with pytest.raises(ValueError, match="timezone-aware"):
            bar_close_time(_dt.datetime(2026, 8, 4, 9, 15), 300)


class TestTimezoneDiscipline:
    def test_ist_offset(self) -> None:
        offset = datetime(2026, 8, 4, tzinfo=ZoneInfo("Asia/Kolkata")).utcoffset()
        assert offset is not None
        assert offset.total_seconds() == 5.5 * 3600


# ---------------------------------------------------------------------------
# Regression: OHLC coherence
#
# A field_validator on `high` only sees fields declared before it, so checks
# against `low` and `close` were silently no-ops and `close > high` reached
# the indicator engine as a corrupt bar. Fixed by moving to a model_validator.
# ---------------------------------------------------------------------------


class TestBarOHLCCoherence:
    @staticmethod
    def _bar(o: str, h: str, low: str, c: str):
        from decimal import Decimal

        from algotrader.common.enums import Timeframe
        from algotrader.common.models.market import Bar

        return Bar(
            symbol="TEST",
            timeframe=Timeframe.M5,
            open_ts=datetime.now(UTC),
            open=Decimal(o),
            high=Decimal(h),
            low=Decimal(low),
            close=Decimal(c),
            volume=100,
        )

    @pytest.mark.parametrize(
        "name,o,h,low,c",
        [
            ("close above high", "100", "105", "98", "110"),
            ("close below low", "100", "105", "98", "95"),
            ("open above high", "100", "99.5", "98", "99"),
            ("open below low", "100", "105", "101", "102"),
            ("high below low", "100", "97", "99", "98"),
        ],
    )
    def test_incoherent_bars_rejected(self, name, o, h, low, c) -> None:
        with pytest.raises(ValidationError, match=r"is (above|below) (high|low)"):
            self._bar(o, h, low, c)

    def test_coherent_bar_accepted(self) -> None:
        bar = self._bar("100", "105", "98", "102")
        assert bar.high >= bar.close >= bar.low


class TestTradingDaySearchIsBounded:
    """Bad holiday data must fail loudly, not answer confidently.

    An unbounded search does not hang — it returns a wrong date. With a
    malformed list covering six months, ``previous_trading_day(2026-06-15)``
    returned 2025-12-31: a caller fetching "yesterday's close" would silently
    get a price from another season.

    This is a live risk rather than a theoretical one. ``config/nse_holidays.yaml``
    is hand-transcribed from the NSE circular and is currently flagged incomplete
    (blocker B3), so a paste or date-format error is exactly the kind of mistake
    waiting to happen.
    """

    @staticmethod
    def _calendar_with_a_broken_list() -> MarketCalendar:
        from datetime import date as _d
        from datetime import timedelta as _td

        return MarketCalendar(
            frozenset({_d(2026, 1, 1) + _td(days=i) for i in range(400)}), allow_uncovered=True
        )

    def test_previous_trading_day_refuses_to_walk_months_back(self) -> None:
        import datetime as _dt

        from algotrader.common.calendar import HolidayDataError

        with pytest.raises(HolidayDataError, match="almost certainly wrong"):
            self._calendar_with_a_broken_list().previous_trading_day(_dt.date(2026, 6, 15))

    def test_next_trading_day_refuses_to_walk_months_forward(self) -> None:
        import datetime as _dt

        from algotrader.common.calendar import HolidayDataError

        with pytest.raises(HolidayDataError, match="almost certainly wrong"):
            self._calendar_with_a_broken_list().next_trading_day(_dt.date(2026, 6, 15))

    def test_the_error_names_the_file_to_look_at(self) -> None:
        import datetime as _dt

        from algotrader.common.calendar import HolidayDataError

        with pytest.raises(HolidayDataError) as exc:
            self._calendar_with_a_broken_list().previous_trading_day(_dt.date(2026, 6, 15))
        assert "nse_holidays.yaml" in str(exc.value), "the error must say where to look"

    def test_a_normal_long_weekend_still_resolves(self) -> None:
        """The bound must not break real holiday clusters.

        Thu + Fri holidays either side of a weekend is four consecutive
        non-trading days, which NSE genuinely does.
        """
        import datetime as _dt

        holidays = frozenset(
            {_dt.date(2026, 3, 19), _dt.date(2026, 3, 20)}  # Thursday, Friday
        )
        cal = MarketCalendar(holidays, allow_uncovered=True)
        # From Saturday, the previous trading day is Wednesday the 18th.
        assert cal.previous_trading_day(_dt.date(2026, 3, 21)) == _dt.date(2026, 3, 18)
        # From Friday, the next is Monday the 23rd.
        assert cal.next_trading_day(_dt.date(2026, 3, 20)) == _dt.date(2026, 3, 23)


class TestTradingDaysBetweenRejectsAnInvertedRange:
    def test_start_after_end_raises(self) -> None:
        """Silently returning [] would make a reversed backfill a no-op.

        A backfill that reports success having fetched nothing leaves a
        permanent gap — market data cannot be re-derived.
        """
        import datetime as _dt

        cal = MarketCalendar(frozenset(), allow_uncovered=True)
        with pytest.raises(ValueError, match="inverted range"):
            cal.trading_days_between(_dt.date(2026, 6, 15), _dt.date(2026, 6, 1))

    def test_a_single_day_range_is_still_valid(self) -> None:
        import datetime as _dt

        cal = MarketCalendar(frozenset(), allow_uncovered=True)
        assert cal.trading_days_between(_dt.date(2026, 6, 15), _dt.date(2026, 6, 15)) == [
            _dt.date(2026, 6, 15)
        ]

    def test_a_normal_range_excludes_weekends_and_holidays(self) -> None:
        import datetime as _dt

        cal = MarketCalendar(frozenset({_dt.date(2026, 6, 17)}), allow_uncovered=True)
        days = cal.trading_days_between(_dt.date(2026, 6, 15), _dt.date(2026, 6, 21))
        assert days == [
            _dt.date(2026, 6, 15),
            _dt.date(2026, 6, 16),
            _dt.date(2026, 6, 18),
            _dt.date(2026, 6, 19),
        ]


class TestTheHolidayListIsNowVerified:
    """Blocker B3, closed 24 Aug 2026.

    The list was fixed-date entries only, so every lunar-calendar festival —
    Holi, Diwali, Bakri Id, Guru Nanak Jayanti — read as a normal trading day.
    Transcribing it needed three independent publications of the circular
    because the first two disagreed: one omitted 24 Nov (Guru Nanak Jayanti),
    the other omitted 15 Jan (Maharashtra municipal elections, a separate
    special closure rather than part of the annual circular). Both are real.
    """

    def _status(self):
        from algotrader.common.calendar import load_holidays_with_status

        path = Path(__file__).resolve().parents[2] / "config" / "nse_holidays.yaml"
        return load_holidays_with_status(str(path))

    def test_the_file_declares_itself_verified(self) -> None:
        assert self._status().is_trustworthy

    def test_the_lunar_festivals_are_present(self) -> None:
        """The whole point of B3 — these are the ones a fixed-date list misses."""
        dates = self._status().dates
        for day, name in [
            (date(2026, 3, 3), "Holi"),
            (date(2026, 3, 26), "Ram Navami"),
            (date(2026, 5, 28), "Bakri Id"),
            (date(2026, 6, 26), "Muharram"),
            (date(2026, 9, 14), "Ganesh Chaturthi"),
            (date(2026, 10, 20), "Dussehra"),
            (date(2026, 11, 10), "Diwali Balipratipada"),
            (date(2026, 11, 24), "Guru Nanak Jayanti"),
        ]:
            assert day in dates, f"{name} ({day}) missing from the holiday list"

    def test_the_two_contested_dates_are_both_included(self) -> None:
        dates = self._status().dates
        assert date(2026, 1, 15) in dates, "Maharashtra election closure"
        assert date(2026, 11, 24) in dates, "Guru Nanak Jayanti"

    @pytest.mark.parametrize("year", [2026, 2027])
    def test_the_trading_day_count_is_plausible(self, year: int) -> None:
        """A sanity bound rather than an exact figure: NSE runs roughly 245-250
        sessions a year, and a list that produced 260 or 200 would be wrong in
        a way no individual date check would catch."""
        from algotrader.common.calendar import MarketCalendar

        status = self._status()
        cal = MarketCalendar(status.dates, covers_years=status.covers_years)
        trading = sum(
            1 for i in range(365) if cal.is_trading_day(date(year, 1, 1) + timedelta(days=i))
        )
        assert 240 <= trading <= 252, f"{trading} trading days is implausible for NSE"

    def test_muhurat_sunday_is_not_a_normal_trading_day(self) -> None:
        """Muhurat trading is a real session on a SUNDAY. The default is to
        stand down — a one-hour ceremonial session has different liquidity and
        spreads from the sessions every strategy was validated against."""
        from algotrader.common.calendar import MarketCalendar

        status = self._status()
        cal = MarketCalendar(status.dates, covers_years=status.covers_years)
        assert not cal.is_trading_day(date(2026, 11, 8))


class TestAnUncoveredYearIsRefusedNotAnswered:
    """A holiday list is published one year at a time.

    A 2026 file knows nothing about 2027, and answering "no holidays in 2027"
    is a calendar that looks entirely healthy right up to the moment it
    schedules a pre-market run on Republic Day.
    """

    def _calendar(self):
        from algotrader.common.calendar import MarketCalendar

        return MarketCalendar(frozenset({date(2026, 1, 26)}), covers_years=frozenset({2026}))

    def test_a_covered_year_is_answered(self) -> None:
        assert self._calendar().is_trading_day(date(2026, 8, 20))

    def test_an_uncovered_year_raises(self) -> None:
        from algotrader.common.calendar import HolidayDataError

        with pytest.raises(HolidayDataError, match="2027"):
            self._calendar().is_trading_day(date(2027, 1, 5))

    def test_the_error_says_what_to_do(self) -> None:
        from algotrader.common.calendar import HolidayDataError

        with pytest.raises(HolidayDataError, match=r"nse_holidays\.yaml"):
            self._calendar().is_trading_day(date(2027, 1, 5))

    def test_a_calendar_with_no_declared_coverage_refuses_every_date(self) -> None:
        """CHANGED 16 Nov 2026 (audit ENG-024): this asserted that a calendar
        declaring no coverage still answered - for any year, with no holidays
        - and doctor.py built its calendar exactly that way."""
        from algotrader.common.calendar import HolidayDataError, MarketCalendar

        for calendar in (MarketCalendar(), MarketCalendar(frozenset({date(2026, 1, 26)}))):
            with pytest.raises(HolidayDataError, match="the loaded holiday list covers"):
                calendar.is_trading_day(date(2026, 8, 20))

    def test_a_test_calendar_says_by_name_that_it_answers_for_every_year(self) -> None:
        from algotrader.common.calendar import MarketCalendar

        assert MarketCalendar(frozenset(), allow_uncovered=True).is_trading_day(date(2030, 8, 20))

    def test_the_factory_builds_the_shipped_file_with_its_years(self) -> None:
        from algotrader.common.calendar import HolidayDataError, MarketCalendar

        path = Path(__file__).resolve().parents[2] / "config" / "nse_holidays.yaml"
        calendar = MarketCalendar.from_file(str(path))
        assert not calendar.is_trading_day(date(2026, 1, 26))
        # A year no list covers. This named 2027 until its list was added.
        with pytest.raises(HolidayDataError, match="the loaded holiday list covers"):
            calendar.is_trading_day(date(2099, 1, 5))

    def test_the_factory_refuses_a_missing_file(self, tmp_path: Path) -> None:
        from algotrader.common.calendar import HolidayDataError, MarketCalendar

        with pytest.raises(HolidayDataError, match="not found"):
            MarketCalendar.from_file(str(tmp_path / "absent.yaml"))

    def test_the_factory_refuses_a_file_naming_no_year(self, tmp_path: Path) -> None:
        from algotrader.common.calendar import HolidayDataError, MarketCalendar

        empty = tmp_path / "empty.yaml"
        empty.write_text("holidays: []\n", encoding="utf-8")
        with pytest.raises(HolidayDataError, match="no year"):
            MarketCalendar.from_file(str(empty))

    def test_coverage_is_inferred_when_the_file_forgets_to_declare_it(self) -> None:
        from algotrader.common.calendar import HolidayCalendarStatus

        status = HolidayCalendarStatus(
            frozenset({date(2026, 1, 26)}), verified=True, source="t", path=None
        )
        assert status.covers(date(2026, 5, 1))


class TestASpecialSessionFlagCannotLieAboutItsOwnEffect:
    """AUDIT-003, found by the end-to-end audit.

    ``config/nse_holidays.yaml`` declares a ``special_sessions`` block for
    Muhurat trading — a real session that falls on a **Sunday** — with a
    per-entry ``trade:`` flag. The recorded decision (SPRINT02 Q5) is to stand
    down: one ceremonial hour has different liquidity and different spreads
    from every session the strategies were validated against.

    Standing down is what happened, but only because ``is_trading_day`` sees a
    Sunday. **Nothing read the block.** An operator who flipped ``trade: true``
    — a field sitting right there, describing itself — would have changed
    nothing, and had no way to find that out.

    That is the "configuring a limit means the limit is enforced" mistake this
    project already made once, with two exposure caps that were configured and
    binding on nothing (E14-S10). A config field that lies about its own effect
    is worse than no field: it invites a decision it cannot carry out.
    """

    @staticmethod
    def _write(tmp_path, text: str) -> str:
        path = tmp_path / "holidays.yaml"
        path.write_text(text, encoding="utf-8")
        return str(path)

    #: The shipped file, reduced to what this behaviour depends on.
    BASE = (
        "meta:\n"
        "  verified_against_nse_circular: true\n"
        "  covers_years: [2026]\n"
        "holidays:\n"
        "  - 2026-01-26\n"
        "special_sessions:\n"
        "  - date: 2026-11-08\n"
        '    name: "Diwali Laxmi Pujan — Muhurat Trading"\n'
        "    trade: {flag}\n"
    )

    def test_the_shipped_default_loads(self, tmp_path) -> None:
        """`trade: false` is the recorded decision and must keep working."""
        status = load_holidays_with_status(self._write(tmp_path, self.BASE.format(flag="false")))
        assert status.dates
        assert 2026 in status.covers_years

    def test_asking_to_trade_it_stops_the_system_at_load(self, tmp_path) -> None:
        """Not at 13:00 on Diwali. At load, in the pre-market, with a reason."""
        with pytest.raises(HolidayDataError, match="not implemented"):
            load_holidays_with_status(self._write(tmp_path, self.BASE.format(flag="true")))

    def test_the_error_names_the_date_and_the_recorded_decision(self, tmp_path) -> None:
        with pytest.raises(HolidayDataError) as excinfo:
            load_holidays_with_status(self._write(tmp_path, self.BASE.format(flag="true")))
        message = str(excinfo.value)
        assert "2026-11-08" in message
        assert "SPRINT02 Q5" in message
        assert "would change nothing" in message

    def test_a_file_with_no_special_sessions_is_unaffected(self, tmp_path) -> None:
        """The control. The guard must not require the block to exist."""
        plain = (
            "meta:\n"
            "  verified_against_nse_circular: true\n"
            "  covers_years: [2026]\n"
            "holidays:\n"
            "  - 2026-01-26\n"
        )
        assert load_holidays_with_status(self._write(tmp_path, plain)).dates

    def test_the_real_shipped_config_still_loads(self) -> None:
        """The guard is only useful if it does not fire on what we ship."""
        path = Path(__file__).resolve().parents[2] / "config" / "nse_holidays.yaml"
        status = load_holidays_with_status(str(path))
        assert status.verified
        per_year = Counter(d.year for d in status.dates)
        assert (per_year[2026], per_year[2027]) == (19, 19)

    def test_muhurat_still_stands_down(self) -> None:
        """The behaviour the decision asks for, asserted directly rather than
        inferred from the flag — because the flag is not what produces it."""
        path = Path(__file__).resolve().parents[2] / "config" / "nse_holidays.yaml"
        status = load_holidays_with_status(str(path))
        calendar = MarketCalendar(status.dates, covers_years=status.covers_years)
        muhurat = date(2026, 11, 8)
        assert muhurat.strftime("%A") == "Sunday"
        assert calendar.is_trading_day(muhurat) is False


#: Zerodha's published MIS auto square-off times - written here by hand from
#: support.zerodha.com/category/trading-and-markets/trading-faqs/market-sessions/
#: articles/intraday-auto-square-off-timings (read 20 Nov 2026), NOT from the
#: calendar's constants: "CAS stocks 3:12 PM", "Non-CAS stocks 3:25 PM",
#: "F&O contracts 3:26 PM". Re-read the page when it changes; Zerodha "may
#: adjust these timings based on market volatility".
ZERODHA_MIS_SQUAREOFF = {
    (True, False): time(15, 12),
    (False, False): time(15, 25),
    (False, True): time(15, 26),
}


class TestTheDeadlinesAgainstTheBrokersPublishedTimes:
    """Audit ENG-020: every deadline test compared the calendar with the
    calendar's own constants, so moving SQUAREOFF_NON_CAS to 15:25 - Zerodha's
    own time, a deadline ON the force-close - passed all of them."""

    @pytest.mark.parametrize(("is_cas", "is_fno"), list(ZERODHA_MIS_SQUAREOFF))
    def test_our_square_off_time_is_before_zerodhas(
        self, cal: MarketCalendar, is_cas: bool, is_fno: bool
    ) -> None:
        ours = cal.broker_squareoff_time(is_cas_stock=is_cas, is_fno=is_fno)
        assert ours < ZERODHA_MIS_SQUAREOFF[(is_cas, is_fno)]

    def test_a_cas_stock_flagged_fno_gets_the_earliest_time(self, cal: MarketCalendar) -> None:
        """Found by the test above's sibling in test_squareoff: is_fno was
        checked first, so CAS + F&O read 15:25 - after Zerodha's 15:12."""
        got = cal.broker_squareoff_time(is_cas_stock=True, is_fno=True)
        assert got == time(15, 10) and got < ZERODHA_MIS_SQUAREOFF[(True, False)]

    @pytest.mark.parametrize(
        ("is_cas", "is_fno", "deadline"),
        [
            (True, False, time(15, 5)),
            (True, True, time(15, 5)),
            (False, False, time(15, 15)),
            (False, True, time(15, 20)),
        ],
    )
    def test_the_deadline_with_the_default_buffer_is_pinned(
        self, cal: MarketCalendar, is_cas: bool, is_fno: bool, deadline: time
    ) -> None:
        """Literals for what the book stores: our time minus the 5-minute buffer."""
        got = cal.squareoff_deadline(date(2026, 8, 25), is_cas_stock=is_cas, is_fno=is_fno)
        assert got == datetime.combine(date(2026, 8, 25), deadline, tzinfo=IST)
        # A CAS-scope instrument is bounded by the CAS row whatever else it is.
        published = ZERODHA_MIS_SQUAREOFF[(True, False) if is_cas else (False, is_fno)]
        assert got.astimezone(IST).time() < published
