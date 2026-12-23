"""SIT: doctor gives notice before the holiday calendar runs out (E04-S14).

The component tests prove each threshold at its boundary. This walks the
clock across the year's end on the deployed tree's own holiday file. The
question is the one the story exists for: does the operator hear about the
missing list in time, with doctor's verdict only ever getting worse as the
days pass, before the calendar itself starts refusing dates?
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from algotrader.common.calendar import (
    HolidayDataError,
    MarketCalendar,
    load_holidays_with_status,
)

CODE = Path(__file__).resolve().parents[2]
ORDER = {"ok": 0, "warn": 1, "fail": 2}


@pytest.fixture(scope="module")
def doctor() -> ModuleType:
    spec = importlib.util.spec_from_file_location("doctor_sit", CODE / "scripts" / "doctor.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def deployed() -> MarketCalendar:
    status = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
    return MarketCalendar(status.dates, covers_years=status.covers_years)


def _last_covered(cal: MarketCalendar) -> int:
    year = dt.date.today().year - 1
    while not cal.covers(dt.date(year, 1, 1)) or cal.covers(dt.date(year + 1, 1, 1)):
        year += 1
        assert year < 2100, "no covered year found"
    return year


class TestTheYearRunsOut:
    def test_the_verdict_only_worsens_and_comes_before_the_refusal(
        self, doctor: ModuleType, deployed: MarketCalendar
    ) -> None:
        last = _last_covered(deployed)
        day, end = dt.date(last, 11, 1), dt.date(last + 1, 1, 10)
        seen: list[tuple[dt.date, str, int]] = []
        while day <= end:
            verdict = doctor.calendar_lead_time(deployed, day)
            seen.append((day, verdict.level, verdict.days_left))
            day += dt.timedelta(days=1)

        levels = [ORDER[level] for _, level, _ in seen]
        assert levels == sorted(levels), "the verdict got better as the days passed"
        first_warn = next(d for d, level, _ in seen if level == "warn")
        first_fail = next(d for d, level, _ in seen if level == "fail")
        # The notice comes in trading days, while the year still has them.
        assert len(deployed.trading_days_between(first_warn, dt.date(last, 12, 31))) == 20
        assert len(deployed.trading_days_between(first_fail, dt.date(last, 12, 31))) == 5
        # And the calendar does refuse the day after its last covered year,
        # which is what the notice is for.
        with pytest.raises(HolidayDataError):
            deployed.is_trading_day(dt.date(last + 1, 1, 1))
        assert (
            seen[-1][1] == "fail"
            and str(last + 1)
            in doctor.calendar_lead_time(deployed, dt.date(last + 1, 1, 4)).message
        )

    def test_the_section_as_the_operator_reads_it(
        self, doctor: ModuleType, deployed: MarketCalendar, capsys: pytest.CaptureFixture[str]
    ) -> None:
        last = _last_covered(deployed)
        # Mid-year: quiet. A WARN day: a warning that names the fix, no failure.
        # A FAIL day: the failure doctor's exit code carries.
        quiet, warned, failed = doctor.Report(), doctor.Report(), doctor.Report()
        doctor.check_market_calendar(quiet, today=dt.date(last, 6, 1))
        assert quiet.failures == [] and quiet.warnings == []
        warn_day = next(
            dt.date(last, 12, d)
            for d in range(1, 32)
            if doctor.calendar_lead_time(deployed, dt.date(last, 12, d)).level == "warn"
        )
        doctor.check_market_calendar(warned, today=warn_day)
        assert warned.failures == [] and len(warned.warnings) == 1
        doctor.check_market_calendar(failed, today=dt.date(last, 12, 31))
        assert len(failed.failures) == 1
        assert f"add NSE's {last + 1} holidays" in capsys.readouterr().out
