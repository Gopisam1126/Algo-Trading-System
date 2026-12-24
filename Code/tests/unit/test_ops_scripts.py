"""The operator scripts report what they checked, and nothing they did not (audit W6).

- ENG-014: the reachability probe read 4 KB of a JSON reply and parsed that, so
  a reachable host serving a longer answer was reported as blocked.
- ENG-041: two probes fetched stand-ins (a landing page, a status API) while
  the summary declared B8 resolved for the endpoints the stories need.
- ENG-042: doctor's .env check looked in the current directory, and on Windows
  judged POSIX mode bits that carry no access control there.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

CODE = Path(__file__).resolve().parents[2]


def _script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"script_{name}", CODE / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # Registered first: @dataclass resolves its class's module through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _Reply:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body, self.status = body, status

    def read(self, n: int = -1) -> bytes:
        return self._body if n < 0 else self._body[:n]

    def __enter__(self) -> _Reply:
        return self

    def __exit__(self, *_: object) -> None:
        return None


class _Opener:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def open(self, _request: object, timeout: float) -> _Reply:
        return _Reply(self._body)


@pytest.fixture(scope="module")
def reach() -> ModuleType:
    return _script("check_data_reachability")


def _json_probe(reach: ModuleType) -> object:
    return next(p for p in reach.PROBES if p.expect_json)


class TestAJsonReplyIsReadWhole:
    def test_a_20_kb_json_reply_is_a_pass(self, reach: ModuleType) -> None:
        body = json.dumps({"data": ["x" * 100] * 200}).encode()
        assert len(body) > 20_000
        assert reach._probe(_json_probe(reach), _Opener(body)).ok

    def test_the_control_an_html_page_is_not_json(self, reach: ModuleType) -> None:
        result = reach._probe(_json_probe(reach), _Opener(b"<html>Access Denied</html>"))
        assert not result.ok
        assert "not JSON" in result.detail

    def test_a_reply_over_the_cap_is_refused_not_parsed(
        self, reach: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(reach, "MAX_JSON_BYTES", 1024)
        result = reach._probe(_json_probe(reach), _Opener(b"[" + b"1," * 2000 + b"1]"))
        assert not result.ok
        assert "exceeds 1024 bytes" in result.detail


class TestAPassSaysWhatItProved:
    def test_the_stand_in_probes_are_marked_as_stand_ins(self, reach: ModuleType) -> None:
        stand_ins = {p.name for p in reach.PROBES if not p.is_the_endpoint}
        assert stand_ins == {"NSE all-reports page", "NSE market status API"}

    def test_a_clean_run_with_stand_ins_does_not_declare_b8_resolved(
        self, reach: ModuleType
    ) -> None:
        report = reach.Report()
        report.results = [reach.Result(p, True, "HTTP 200") for p in reach.PROBES]
        summary = reach.summary_when_reachable(report)
        assert "B8 is NOT yet resolved" in summary
        assert "NSE all-reports page" in summary and "NSE market status API" in summary

    def test_the_control_only_real_endpoints_resolve_b8(self, reach: ModuleType) -> None:
        report = reach.Report()
        report.results = [
            reach.Result(p, True, "HTTP 200") for p in reach.PROBES if p.is_the_endpoint
        ]
        assert "B8 is resolved for THIS host" in reach.summary_when_reachable(report)


@pytest.fixture(scope="module")
def doctor() -> ModuleType:
    return _script("doctor")


class TestDoctorChecksTheProjectsEnvFile:
    def test_it_is_the_projects_file_wherever_doctor_runs_from(self, doctor: ModuleType) -> None:
        assert doctor.ENV_FILE.is_absolute()
        assert doctor.ENV_FILE == CODE / ".env"

    def test_a_world_readable_file_warns_on_posix(self, doctor: ModuleType, tmp_path: Path) -> None:
        env = tmp_path / ".env"
        env.write_text("X=1\n", encoding="utf-8")
        os.chmod(env, 0o644)
        report = doctor.Report()
        doctor.check_env_file_permissions(report, env, posix=True)
        assert report.warnings == [".env is group/world readable"]

    def test_on_windows_it_says_it_did_not_check(self, doctor: ModuleType, tmp_path: Path) -> None:
        env = tmp_path / ".env"
        env.write_text("X=1\n", encoding="utf-8")
        report = doctor.Report()
        doctor.check_env_file_permissions(report, env, posix=False)
        assert report.warnings == [".env permissions not checked on this platform"]

    def test_no_file_no_finding(self, doctor: ModuleType, tmp_path: Path) -> None:
        report = doctor.Report()
        doctor.check_env_file_permissions(report, tmp_path / ".env", posix=True)
        assert report.warnings == [] and report.failures == []


@pytest.fixture(scope="module")
def cal2026():
    """The shipped file's 2026 list alone, as it stood until 2027 was added
    (E04-S07), and the shipped file's own load status."""
    from algotrader.common.calendar import MarketCalendar, load_holidays_with_status

    status = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
    assert {2026, 2027} <= status.covers_years
    only_2026 = frozenset(d for d in status.dates if d.year == 2026)
    return MarketCalendar(only_2026, covers_years=frozenset({2026})), status


@pytest.fixture
def lists_2026_only(cal2026, monkeypatch: pytest.MonkeyPatch) -> None:
    """doctor reads a holiday file whose next year is missing."""
    from algotrader.common import calendar as calmod

    _, status = cal2026
    listed = calmod.HolidayCalendarStatus(
        frozenset(d for d in status.dates if d.year == 2026),
        verified=True,
        source="the shipped 2026 list alone",
        path=status.path,
        covers_years=frozenset({2026}),
    )
    monkeypatch.setattr(calmod, "load_holidays_with_status", lambda _p: listed)


class TestDoctorWarnsBeforeTheHolidayListRunsOut:
    """E04-S14: the calendar refuses every date past its covered years, so doctor
    must say so while there is still time to add the next year's list.

    Frozen clock throughout: each case passes ``today``, so none depends on the
    day the suite runs (review DC9). The calendar is the real 2026 file's, so
    the counts are the exchange's, not a fixture's.
    """

    def _verdict(self, doctor: ModuleType, cal2026, today: dt.date, years=None):
        cal, status = cal2026
        if years is not None:
            from algotrader.common.calendar import MarketCalendar

            cal = MarketCalendar(status.dates, covers_years=frozenset(years))
        return doctor.calendar_lead_time(cal, today)

    # AC1, at both boundaries, with the dates the owner was given (WARN 3 Dec, FAIL 24 Dec)
    @pytest.mark.parametrize(
        ("today", "left", "level"),
        [
            (dt.date(2026, 12, 2), 21, "ok"),
            (dt.date(2026, 12, 3), 20, "warn"),
            (dt.date(2026, 12, 23), 6, "warn"),
            (dt.date(2026, 12, 24), 5, "fail"),
            (dt.date(2026, 12, 31), 1, "fail"),
        ],
    )
    def test_ok_then_warn_then_fail_as_the_year_runs_out(
        self, doctor: ModuleType, cal2026, today: dt.date, left: int, level: str
    ) -> None:
        verdict = self._verdict(doctor, cal2026, today)
        assert (verdict.level, verdict.days_left) == (level, left)

    def test_the_thresholds_are_the_owners_numbers(self, doctor: ModuleType) -> None:
        assert (doctor.CALENDAR_WARN_TRADING_DAYS, doctor.CALENDAR_FAIL_TRADING_DAYS) == (20, 5)

    def test_a_weekend_day_counts_only_the_trading_days_after_it(
        self, doctor: ModuleType, cal2026
    ) -> None:
        # Sat 26 Dec: Christmas Fri 25 and the weekend are closed; 28-31 Dec remain.
        assert self._verdict(doctor, cal2026, dt.date(2026, 12, 26)).days_left == 4

    # AC2
    def test_a_year_the_list_does_not_cover_fails(self, doctor: ModuleType, cal2026) -> None:
        verdict = self._verdict(doctor, cal2026, dt.date(2027, 1, 4))
        assert verdict.level == "fail"
        assert "2027" in verdict.message

    # AC3: the next year present removes the lead-time verdict at the same dates
    @pytest.mark.parametrize("today", [dt.date(2026, 12, 3), dt.date(2026, 12, 24)])
    def test_with_the_next_year_covered_there_is_nothing_to_warn_about(
        self, doctor: ModuleType, cal2026, today: dt.date
    ) -> None:
        verdict = self._verdict(doctor, cal2026, today, years={2026, 2027})
        assert verdict.level == "ok"
        assert verdict.days_left > doctor.CALENDAR_WARN_TRADING_DAYS

    # The section as doctor prints it, with a frozen clock
    def test_the_section_fails_from_24_dec_and_names_the_fix(
        self, doctor: ModuleType, lists_2026_only: None, capsys
    ) -> None:
        report = doctor.Report()
        doctor.check_market_calendar(report, today=dt.date(2026, 12, 24))
        assert any("5 trading days" in f for f in report.failures), report.failures
        assert "nse_holidays.yaml" in capsys.readouterr().out

    def test_the_section_only_warns_on_23_dec(
        self, doctor: ModuleType, lists_2026_only: None
    ) -> None:
        report = doctor.Report()
        doctor.check_market_calendar(report, today=dt.date(2026, 12, 23))
        assert report.failures == []
        assert any("6 trading days" in w for w in report.warnings), report.warnings

    def test_republic_day_is_checked_in_the_current_year(self, doctor: ModuleType, capsys) -> None:
        report = doctor.Report()
        doctor.check_market_calendar(report, today=dt.date(2026, 6, 1))
        assert "26 Jan 2026 correctly excluded" in capsys.readouterr().out
        assert report.failures == []

    def test_republic_day_follows_the_year_not_2026(
        self, doctor: ModuleType, monkeypatch, tmp_path: Path, capsys
    ) -> None:
        # A 2027-only list, today in 2027: the check must ask about 26 Jan 2027.
        # Asking about 2026 would hit an uncovered year and raise.
        from algotrader.common import calendar as calmod

        listed = tmp_path / "holidays_2027.yaml"
        listed.write_text(
            "meta:\n  verified_against_nse_circular: true\n  covers_years: [2027]\n"
            "holidays:\n  - 2027-01-26\n",
            encoding="utf-8",
        )
        real = calmod.load_holidays_with_status
        monkeypatch.setattr(calmod, "load_holidays_with_status", lambda _p: real(str(listed)))
        report = doctor.Report()
        doctor.check_market_calendar(report, today=dt.date(2027, 6, 1))
        assert "26 Jan 2027 correctly excluded" in capsys.readouterr().out
        assert report.failures == []

    def test_the_date_has_no_default(self, doctor: ModuleType) -> None:
        """A default of "now" is how three tests came to read the real clock."""
        with pytest.raises(TypeError, match="today"):
            doctor.check_market_calendar(doctor.Report())

    def test_main_asks_about_todays_date_in_ist(
        self, doctor: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``today`` has no default (E04-S07), so ``main`` supplies it: the
        exchange's date, not UTC's, which is still yesterday until 05:30 IST.
        Two zones 26 hours apart are never on the same date, so a ``main`` that
        ignored the calendar's zone gets at least one of them wrong."""
        from zoneinfo import ZoneInfo

        from algotrader.common import calendar as calmod

        for name in [n for n in vars(doctor) if n.startswith("check_")]:
            monkeypatch.setattr(doctor, name, lambda *_a, **_k: None)
        asked: list[dt.date] = []
        monkeypatch.setattr(
            doctor, "check_market_calendar", lambda _r, *, today: asked.append(today)
        )
        for zone in (ZoneInfo("Etc/GMT-14"), ZoneInfo("Etc/GMT+12")):
            monkeypatch.setattr(calmod, "IST", zone)
            before = dt.datetime.now(zone).date()
            assert doctor.main() == 0
            assert before <= asked[-1] <= dt.datetime.now(zone).date()
        assert len(asked) == 2 and asked[0] > asked[1]

    def test_the_holiday_file_says_what_doctor_does(self) -> None:
        # AC5: the comment once promised a failure doctor never made.
        text = (CODE / "config" / "nse_holidays.yaml").read_text(encoding="utf-8")
        assert "fails when the current date runs past" not in text
        assert "WARNs at 20" in text and "FAILs at 5" in text
