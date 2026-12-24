"""NSE's 2027 holiday list and its weekday Muhurat (E04-S07).

The two tables below were transcribed by hand from NSE's own circulars, with
their Day column: NSE/CMTR/78111 (Capital Market) and NSE/FAOP/78112 (F&O),
both dated 22 Dec 2026, which list the same 19 dates. They are the test's own
copy, so a slip in ``config/nse_holidays.yaml`` disagrees with something.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from algotrader.common import calendar as calmod
from algotrader.common.calendar import (
    HolidayCalendarStatus,
    HolidayDataError,
    MarketCalendar,
    load_holidays_with_status,
)

CODE = Path(__file__).resolve().parents[2]
SHIPPED = CODE / "config" / "nse_holidays.yaml"

WEEKDAY_CLOSURES = {
    dt.date(2027, 1, 26): "Tuesday",  # Republic Day
    dt.date(2027, 3, 10): "Wednesday",  # Id-Ul-Fitr (Ramadan Eid)
    dt.date(2027, 3, 22): "Monday",  # Holi
    dt.date(2027, 3, 26): "Friday",  # Good Friday
    dt.date(2027, 4, 14): "Wednesday",  # Dr. Baba Saheb Ambedkar Jayanti
    dt.date(2027, 4, 15): "Thursday",  # Shri Ram Navami
    dt.date(2027, 4, 19): "Monday",  # Shri Mahavir Jayanti
    dt.date(2027, 5, 17): "Monday",  # Bakri Id
    dt.date(2027, 6, 16): "Wednesday",  # Muharram
    dt.date(2027, 10, 29): "Friday",  # Diwali Laxmi Pujan (Muhurat)
}
WEEKEND_HOLIDAYS = {
    dt.date(2027, 3, 6): "Saturday",  # Mahashivratri
    dt.date(2027, 5, 1): "Saturday",  # Maharashtra Day
    dt.date(2027, 8, 15): "Sunday",  # Independence Day
    dt.date(2027, 9, 4): "Saturday",  # Ganesh Chaturthi
    dt.date(2027, 10, 2): "Saturday",  # Mahatma Gandhi Jayanti
    dt.date(2027, 10, 9): "Saturday",  # Dussehra
    dt.date(2027, 10, 30): "Saturday",  # Diwali-Balipratipada
    dt.date(2027, 11, 14): "Sunday",  # Prakash Gurpurb Sri Guru Nanak Dev
    dt.date(2027, 12, 25): "Saturday",  # Christmas
}
CIRCULAR = WEEKDAY_CLOSURES | WEEKEND_HOLIDAYS
MUHURAT = dt.date(2027, 10, 29)
WEEKDAYS_2027 = [
    day
    for n in range(365)
    if (day := dt.date(2027, 1, 1) + dt.timedelta(days=n)).weekday() not in calmod.WEEKEND
]


@pytest.fixture(scope="module")
def status() -> HolidayCalendarStatus:
    return load_holidays_with_status(str(SHIPPED))


@pytest.fixture(scope="module")
def calendar() -> MarketCalendar:
    return MarketCalendar.from_file(str(SHIPPED))


@pytest.fixture(scope="module")
def doctor() -> ModuleType:
    spec = importlib.util.spec_from_file_location("doctor_2027", CODE / "scripts" / "doctor.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


class TestTheShippedListIsTheCirculars:
    """AC1 and AC5."""

    def test_the_transcription_agrees_with_the_circulars_day_column(self) -> None:
        assert (len(WEEKDAY_CLOSURES), len(WEEKEND_HOLIDAYS)) == (10, 9)
        for day, name in CIRCULAR.items():
            assert day.strftime("%A") == name, day

    def test_the_2027_dates_are_exactly_the_circulars(self, status: HolidayCalendarStatus) -> None:
        assert {d for d in status.dates if d.year == 2027} == set(CIRCULAR)

    def test_the_file_is_verified_and_covers_both_years(
        self, status: HolidayCalendarStatus
    ) -> None:
        assert status.is_trustworthy
        assert {2026, 2027} <= status.covers_years
        assert "NSE/CMTR/78111" in status.source

    @pytest.mark.parametrize("day", sorted(WEEKDAY_CLOSURES))
    def test_each_weekday_closure_is_not_a_trading_day(
        self, calendar: MarketCalendar, day: dt.date
    ) -> None:
        assert calendar.is_trading_day(day) is False

    def test_every_other_weekday_of_2027_is_a_trading_day(self, calendar: MarketCalendar) -> None:
        """AC3, the control: a list that closed everything passes the tests above."""
        open_days = [day for day in WEEKDAYS_2027 if calendar.is_trading_day(day)]
        assert open_days == [day for day in WEEKDAYS_2027 if day not in WEEKDAY_CLOSURES]
        assert len(open_days) == 251

    def test_the_2026_list_did_not_change(self, status: HolidayCalendarStatus) -> None:
        in_2026 = {d for d in status.dates if d.year == 2026}
        assert len(in_2026) == 19
        assert {dt.date(2026, 1, 15), dt.date(2026, 11, 24), dt.date(2026, 12, 25)} <= in_2026

    def test_the_calendar_walks_across_the_year_end(self, calendar: MarketCalendar) -> None:
        """On 31 Dec 2026 the next session is a real date; it was a refusal."""
        assert calendar.next_trading_day(dt.date(2026, 12, 31)) == dt.date(2027, 1, 1)
        assert calendar.previous_trading_day(dt.date(2027, 1, 1)) == dt.date(2026, 12, 31)


class TestMuhuratFallsOnAWeekday:
    """AC2 and ADR-0001: in 2026 the weekend closed the day. In 2027 only the list does."""

    def test_it_is_a_holiday_and_a_special_session_stood_down(self) -> None:
        raw = yaml.safe_load(SHIPPED.read_text(encoding="utf-8"))
        assert MUHURAT in raw["holidays"]
        (entry,) = [e for e in raw["special_sessions"] if e["date"] == MUHURAT]
        assert entry["trade"] is False

    def test_the_calendar_closes_it(self, calendar: MarketCalendar) -> None:
        assert MUHURAT.strftime("%A") == "Friday"
        assert calendar.is_trading_day(MUHURAT) is False
        assert calendar.next_trading_day(dt.date(2027, 10, 28)) == dt.date(2027, 11, 1)

    def test_the_loader_no_longer_says_the_session_falls_on_a_sunday(self) -> None:
        doc = calmod._reject_unimplemented_special_sessions.__doc__ or ""
        assert "falls on a **Sunday**" not in doc
        assert "29 October in 2027" in " ".join(doc.split())


class TestASpecialSessionMustBeOnAClosedDay:
    """The guard. ``is_trading_day`` never reads ``special_sessions``, so a weekday
    session listed only there would trade as a full day."""

    @staticmethod
    def _load(tmp_path: Path, special: str, holidays: str = "  - 2027-01-26\n"):
        path = tmp_path / "holidays.yaml"
        path.write_text(
            "meta:\n  verified_against_nse_circular: true\n  covers_years: [2027]\n"
            f"holidays:\n{holidays}special_sessions:\n{special}",
            encoding="utf-8",
        )
        return load_holidays_with_status(str(path))

    def test_a_weekday_session_missing_from_holidays_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(HolidayDataError, match="does not close") as excinfo:
            self._load(tmp_path, "  - date: 2027-10-29\n    trade: false\n")
        assert "Friday 29 October 2027" in str(excinfo.value)
        assert "Add 2027-10-29 to `holidays`" in str(excinfo.value)

    def test_a_quoted_date_is_held_to_the_same_rule(self, tmp_path: Path) -> None:
        with pytest.raises(HolidayDataError, match="does not close"):
            self._load(tmp_path, '  - date: "2027-10-29"\n    trade: false\n')

    def test_every_entry_is_checked_not_only_the_first(self, tmp_path: Path) -> None:
        with pytest.raises(HolidayDataError, match="does not close"):
            self._load(tmp_path, "  - date: 2027-10-31\n  - date: 2027-10-29\n")

    def test_control_the_same_session_listed_in_holidays_loads(self, tmp_path: Path) -> None:
        loaded = self._load(
            tmp_path, "  - date: 2027-10-29\n    trade: false\n", holidays="  - 2027-10-29\n"
        )
        assert loaded.dates == {MUHURAT}

    @pytest.mark.parametrize("weekend", ["2027-10-30", "2027-10-31"])
    def test_control_a_weekend_session_needs_no_listing(self, tmp_path: Path, weekend: str) -> None:
        """2026's shape: Sunday 8 Nov is under ``special_sessions`` alone."""
        assert self._load(tmp_path, f"  - date: {weekend}\n    trade: false\n").verified

    @pytest.mark.parametrize(
        "entry",
        [
            "  - 2027-10-29\n",  # a bare date, not a mapping
            '  - name: "Muhurat"\n    trade: false\n',  # no date
            '  - date: "29 Oct 2027"\n',  # not ISO
        ],
        ids=["bare-date", "no-date", "not-iso"],
    )
    def test_an_entry_with_no_readable_date_is_refused(self, tmp_path: Path, entry: str) -> None:
        with pytest.raises(HolidayDataError, match="no readable date"):
            self._load(tmp_path, entry)

    def test_asking_to_trade_a_weekday_session_is_still_refused(self, tmp_path: Path) -> None:
        with pytest.raises(HolidayDataError, match="not implemented") as excinfo:
            self._load(
                tmp_path, "  - date: 2027-10-29\n    trade: true\n", holidays="  - 2027-10-29\n"
            )
        assert "Sunday" not in str(excinfo.value)


class TestDoctorWith2027Listed:
    """AC4, with the shipped file and a frozen clock."""

    def test_the_section_is_ok_on_24_dec_2026(self, doctor: ModuleType) -> None:
        report = doctor.Report()
        doctor.check_market_calendar(report, today=dt.date(2026, 12, 24))
        assert (report.failures, report.warnings) == ([], [])

    @pytest.mark.parametrize(
        ("today", "left", "level"),
        [
            (dt.date(2027, 12, 3), 21, "ok"),
            (dt.date(2027, 12, 6), 20, "warn"),
            (dt.date(2027, 12, 24), 6, "warn"),
            (dt.date(2027, 12, 27), 5, "fail"),
        ],
    )
    def test_the_next_notice_is_due_in_december_2027(
        self,
        doctor: ModuleType,
        status: HolidayCalendarStatus,
        today: dt.date,
        left: int,
        level: str,
    ) -> None:
        # Held to 2026-27, so adding 2028's list does not change the question.
        years = frozenset({2026, 2027})
        assert years <= status.covers_years
        cal = MarketCalendar(
            frozenset(d for d in status.dates if d.year in years), covers_years=years
        )
        verdict = doctor.calendar_lead_time(cal, today)
        assert (verdict.level, verdict.days_left) == (level, left)
