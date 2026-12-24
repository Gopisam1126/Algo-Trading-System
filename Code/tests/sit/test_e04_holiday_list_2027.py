"""SIT: the deployed holiday list carried through 2027 (E04-S07).

The component tests hold the list to NSE's circular. This asks what the
assembled entry path does with it: the deployed file, the deployed calendar
and the real risk engine, asked at 10:00 IST on every day of the year, all
day on the weekday Muhurat, across the year end, and with a damaged file.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from uuid import UUID

import pytest

from algotrader.common.calendar import IST, HolidayDataError, MarketCalendar
from algotrader.common.enums import AIVerdict, Direction, RejectReason
from algotrader.common.models.trading import Recommendation, RiskDecision
from algotrader.execution.risk.checks import build_precondition_checks
from algotrader.execution.risk.context import RiskContext
from algotrader.execution.risk.framework import RiskEngine

CODE = Path(__file__).resolve().parents[2]
DEPLOYED = CODE / "config" / "nse_holidays.yaml"
NO_TRADE_WINDOWS = ((dt.time(9, 15), dt.time(9, 20)), (dt.time(15, 0), dt.time(15, 30)))
MUHURAT = dt.date(2027, 10, 29)
#: NSE/CMTR/78111's weekday closures, transcribed by hand from the circular.
CLOSURES = {
    dt.date(2027, month, day)
    for month, day in (
        (1, 26),
        (3, 10),
        (3, 22),
        (3, 26),
        (4, 14),
        (4, 15),
        (4, 19),
        (5, 17),
        (6, 16),
        (10, 29),
    )
}


def _calendar(path: Path = DEPLOYED) -> MarketCalendar:
    return MarketCalendar.from_file(str(path))


def _ask(calendar: MarketCalendar, day: dt.date, at: dt.time) -> RiskDecision:
    """The verdict on one entry, from the checks a live entry meets first."""
    now = dt.datetime.combine(day, at, tzinfo=IST).astimezone(dt.UTC)
    engine = RiskEngine(checks=build_precondition_checks(calendar, NO_TRADE_WINDOWS))
    return engine.evaluate(
        Recommendation(
            correlation_id=UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
            symbol="INFY",
            strategy_id="orb_long_v1",
            direction=Direction.LONG,
            trigger_price=Decimal("1200.00"),
            suggested_stop=Decimal("1186.45"),
            timeframe_agreement=3,
            ai_confidence=Decimal("0.82"),
            ai_verdict=AIVerdict.CONFIRM,
            ai_rationale="sit",
            emitted_at=now,
        ),
        RiskContext(
            kill_switch_active=False,
            unhealthy_services=(),
            realised_pnl_today=Decimal(0),
            unrealised_pnl_today=Decimal(0),
            charges_today=Decimal(0),
            consecutive_losses=0,
            daily_loss_halted=False,
            consecutive_loss_halted=False,
            now=now,
            squareoff_deadline=dt.datetime.combine(day, dt.time(15, 10), tzinfo=IST).astimezone(
                dt.UTC
            ),
            capital=Decimal("500000"),
            slots_total=5,
            slots_used=0,
            open_positions=(),
            correlations={},
            lot_size=1,
            last_price=Decimal("1200.00"),
            size_factor=Decimal(1),
        ),
    )


class TestTheYear:
    def test_the_engine_opens_on_exactly_the_sessions_nse_holds(self) -> None:
        calendar, opened = _calendar(), set()
        for n in range(365):
            day = dt.date(2027, 1, 1) + dt.timedelta(days=n)
            decision = _ask(calendar, day, dt.time(10, 0))
            if "trading_window" in decision.checks_passed:
                opened.add(day)
            else:  # refused as a closed market, never as a fault or for want of a list
                assert decision.reason is RejectReason.OUTSIDE_TRADING_WINDOW, (day, decision)
        weekdays = {
            day
            for n in range(365)
            if (day := dt.date(2027, 1, 1) + dt.timedelta(days=n)).weekday() < 5
        }
        assert opened == weekdays - CLOSURES
        assert len(opened) == 251

    def test_the_weekday_muhurat_is_refused_at_every_minute(self) -> None:
        """NSE has not announced the session's hours, so no hour may be open."""
        calendar = _calendar()
        for minute in range(0, 24 * 60, 5):
            decision = _ask(calendar, MUHURAT, dt.time(minute // 60, minute % 60))
            assert decision.reason is RejectReason.OUTSIDE_TRADING_WINDOW, (minute, decision)
        # The control: the day before and the next session trade as usual.
        for day in (dt.date(2027, 10, 28), dt.date(2027, 11, 1)):
            assert "trading_window" in _ask(calendar, day, dt.time(10, 0)).checks_passed, day


class TestTheYearTurnsOver:
    def test_a_restart_on_new_years_day_trades_and_yesterdays_process_agrees(self) -> None:
        running = _calendar()  # started in 2026 and still up
        assert running.next_trading_day(dt.date(2026, 12, 31)) == dt.date(2027, 1, 1)
        restarted = _calendar()
        for calendar in (running, restarted):
            decision = _ask(calendar, dt.date(2027, 1, 1), dt.time(10, 0))
            assert "trading_window" in decision.checks_passed, decision

    def test_doctor_is_quiet_through_the_turn_of_the_year(self) -> None:
        doctor = _doctor()
        for n in range(20):
            report = doctor.Report()
            day = dt.date(2026, 12, 24) + dt.timedelta(days=n)
            doctor.check_market_calendar(report, today=day)
            assert (report.failures, report.warnings) == ([], []), day


class TestADamagedFile:
    @staticmethod
    def _without(tmp_path: Path, *lines: str) -> Path:
        kept = DEPLOYED.read_text(encoding="utf-8").splitlines()
        for start in lines:
            (hit,) = [line for line in kept if line.startswith(start)]
            kept.remove(hit)
        damaged = tmp_path / "nse_holidays.yaml"
        damaged.write_text("\n".join(kept) + "\n", encoding="utf-8")
        return damaged

    def test_losing_the_muhurat_holiday_stops_the_load(self, tmp_path: Path) -> None:
        """Not a Friday that trades: a process that will not start."""
        with pytest.raises(HolidayDataError, match="does not close"):
            _calendar(self._without(tmp_path, "  - 2027-10-29 "))

    def test_last_years_file_refuses_the_new_year(self, tmp_path: Path) -> None:
        """The deployment that never got the new list still fails closed."""
        old = tmp_path / "nse_holidays.yaml"
        text = DEPLOYED.read_text(encoding="utf-8")
        assert text.count("covers_years: [2026, 2027]") == 1
        old.write_text(
            text.replace("covers_years: [2026, 2027]", "covers_years: [2026]"), encoding="utf-8"
        )
        decision = _ask(_calendar(old), dt.date(2027, 1, 1), dt.time(10, 0))
        assert not decision.approved
        assert decision.reason is RejectReason.RISK_ENGINE_FAULT
        assert "HolidayDataError" in (decision.detail or "")


def _doctor() -> ModuleType:
    spec = importlib.util.spec_from_file_location("doctor_sit_2027", CODE / "scripts" / "doctor.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module
