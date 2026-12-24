"""E06-S07: NSE's daily all-indices file - parsed strictly, fetched, archived, loaded.

The fixtures are NSE's own files for 1 Jan, 13 Nov and 2 Dec 2026
(``tests/fixtures/indices``): 144, 167 and 169 indices.
"""

from __future__ import annotations

import datetime as dt
import io
import urllib.error
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.common.calendar import HolidayDataError, MarketCalendar, load_holidays_with_status
from algotrader.premarket.bhavcopy import DayOutcome
from algotrader.premarket.index_closes import (
    MAX_ZERO_CLOSES,
    MIN_INDICES,
    REQUIRED,
    SOURCE,
    IndexCloseArchive,
    IndexCloseError,
    IndexCloseLoader,
    IndexCloseMissingError,
    IndexRow,
    fetch_index_closes,
    parse_index_closes,
)

CODE = Path(__file__).resolve().parents[2]
FIXTURES = CODE / "tests" / "fixtures" / "indices"
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
DEC2, NOV13, JAN1 = dt.date(2026, 12, 2), dt.date(2026, 11, 13), dt.date(2026, 1, 1)
APR1 = dt.date(2026, 4, 1)


def _raw(day: dt.date) -> bytes:
    return (FIXTURES / f"ind_close_all_{day:%d%m%Y}.csv").read_bytes()


def _lines(day: dt.date = DEC2) -> list[str]:
    return _raw(day).decode("utf-8-sig").splitlines()


def _edited(change, day: dt.date = DEC2) -> bytes:
    lines = _lines(day)
    return ("\n".join(change(lines)) + "\n").encode("utf-8")


def _close_only(lines: list[str]) -> list[int]:
    """Rows of indices NSE computes from closes alone (open, high, low '-'),
    none of them required."""
    return [
        i
        for i, line in enumerate(lines[1:], start=1)
        if line.split(",")[2:5] == ["-", "-", "-"] and line.split(",")[0] not in REQUIRED
    ]


def _row(lines: list[str], name: str) -> int:
    return next(i for i, line in enumerate(lines) if line.startswith(name + ","))


class TestTheRealFiles:
    @pytest.mark.parametrize(
        ("day", "count"), [(JAN1, 144), (APR1, 147), (NOV13, 167), (DEC2, 169)]
    )
    def test_each_session_parses_whole(self, day: dt.date, count: int) -> None:
        rows = parse_index_closes(_raw(day), day=day)
        assert len(rows) == count
        assert {r.day for r in rows} == {day}
        assert REQUIRED <= {r.name for r in rows}

    def test_the_values_are_nses(self) -> None:
        rows = {r.name: r for r in parse_index_closes(_raw(DEC2), day=DEC2)}
        assert rows["Nifty 50"] == IndexRow(
            name="Nifty 50",
            day=DEC2,
            open=Decimal("25800.7"),
            high=Decimal("25813.85"),
            low=Decimal("25536.8"),
            close=Decimal("25670.0"),
        )
        assert rows["India VIX"].close == Decimal("16.1")

    def test_a_close_only_index_has_no_open_high_or_low(self) -> None:
        """NSE publishes "-" for indices computed from closes alone."""
        row = next(
            r for r in parse_index_closes(_raw(DEC2), day=DEC2) if r.name == "Nifty Next 100"
        )
        assert (row.open, row.high, row.low) == (None, None, None)
        assert row.close > 0

    def test_a_points_index_at_zero_is_a_value(self) -> None:
        """SIT-013: the Nifty50 Dividend Points restarts from 0.0 each 1 April;
        NSE's file for every session to 23 Apr 2026 carries the zero, and
        'close > 0' refused all fifteen whole."""
        rows = {r.name: r for r in parse_index_closes(_raw(APR1), day=APR1)}
        points = rows["Nifty50 Dividend Points"]
        assert (points.open, points.high, points.low, points.close) == (None, None, None, 0)
        assert rows["Nifty 50"].close == Decimal("22679.4")
        assert [r.name for r in rows.values() if r.close == 0] == ["Nifty50 Dividend Points"]

    def test_the_sector_indices_nse_added_on_15_june(self) -> None:
        """Absent in January and April, present by November: a window that
        reaches back before 15 Jun 2026 cannot score these sectors."""
        jan = {r.name for r in parse_index_closes(_raw(JAN1), day=JAN1)}
        apr = {r.name for r in parse_index_closes(_raw(APR1), day=APR1)}
        nov = {r.name for r in parse_index_closes(_raw(NOV13), day=NOV13)}
        new = {"Nifty Capital Goods", "Nifty Power", "Nifty Telecommunications"}
        assert new.isdisjoint(jan) and new.isdisjoint(apr) and new <= nov


class TestRefusals:
    """Each refuses the whole file - never a partial session."""

    @pytest.mark.parametrize(
        ("raw", "message"),
        [
            pytest.param(b"<html><body>busy</body></html>", "header", id="an-html-page"),
            pytest.param(b"", "header", id="empty"),
            pytest.param(b"\xff\xfe\x00junk", "not UTF-8", id="not-utf8"),
            pytest.param(b'"' + b"A" * 140_000 + b'"\n', "not well-formed CSV", id="bad-csv"),
            pytest.param(b"x" * (300 * 1024), "bytes", id="too-big"),
        ],
    )
    def test_a_file_that_is_not_the_file(self, raw: bytes, message: str) -> None:
        with pytest.raises(IndexCloseError, match=message):
            parse_index_closes(raw, day=DEC2)

    def test_a_row_dated_another_session(self) -> None:
        def change(lines):
            i = _row(lines, "Nifty IT")
            lines[i] = lines[i].replace("02-12-2026", "01-12-2026")
            return lines

        with pytest.raises(IndexCloseError, match="dated '01-12-2026'"):
            parse_index_closes(_edited(change), day=DEC2)

    def test_yesterdays_file_served_for_today(self) -> None:
        with pytest.raises(IndexCloseError, match="dated"):
            parse_index_closes(_raw(DEC2), day=dt.date(2026, 12, 3))

    def test_an_index_listed_twice(self) -> None:
        def change(lines):
            return [*lines, lines[_row(lines, "Nifty IT")]]

        with pytest.raises(IndexCloseError, match="twice"):
            parse_index_closes(_edited(change), day=DEC2)

    @pytest.mark.parametrize(
        ("cell", "value", "message"),
        [
            (5, "-", "Closing Index Value"),
            (5, "0", "Nifty IT's close is 0, and it is not a points index"),
            (5, "0.00001", "at most 4 places"),
            (2, "0", "Nifty IT's Open Index Value is 0"),
            (4, "0", "Nifty IT's Low Index Value is 0"),
            (2, "abc", "Open Index Value"),
            (3, "-5", "High Index Value"),
        ],
    )
    def test_a_bad_value(self, cell: int, value: str, message: str) -> None:
        def change(lines):
            i = _row(lines, "Nifty IT")
            parts = lines[i].split(",")
            parts[cell] = value
            lines[i] = ",".join(parts)
            return lines

        with pytest.raises(IndexCloseError, match=message):
            parse_index_closes(_edited(change), day=DEC2)

    def test_a_required_index_at_zero(self) -> None:
        """A required index may not stand at zero even alone - the benchmark
        of every sector's strength."""

        def change(lines):
            i = _row(lines, "Nifty 50")
            parts = lines[i].split(",")
            parts[2:6] = ["-", "-", "-", "0.0"]
            lines[i] = ",".join(parts)
            return lines

        with pytest.raises(IndexCloseError, match="Nifty 50's close is 0"):
            parse_index_closes(_edited(change), day=DEC2)

    def test_more_indices_at_zero_than_nse_has(self) -> None:
        """Four: NSE has one points index; the bound (3) is written here as a
        number, so moving it is a change this test sees."""

        def change(lines):
            close_only = _close_only(lines)[:4]
            assert len(close_only) == 4
            for i in close_only:
                parts = lines[i].split(",")
                parts[5] = "0.0"
                lines[i] = ",".join(parts)
            return lines

        with pytest.raises(IndexCloseError, match="4 indices at zero"):
            parse_index_closes(_edited(change), day=DEC2)

    def test_control_as_many_at_zero_as_nse_may_have(self) -> None:
        def change(lines):
            for i in _close_only(lines)[:3]:
                parts = lines[i].split(",")
                parts[5] = "0.0"
                lines[i] = ",".join(parts)
            return lines

        rows = parse_index_closes(_edited(change), day=DEC2)
        assert sum(1 for r in rows if r.close == 0) == 3 == MAX_ZERO_CLOSES

    def test_a_high_below_the_low(self) -> None:
        def change(lines):
            i = _row(lines, "Nifty IT")
            parts = lines[i].split(",")
            parts[3], parts[4] = "100", "200"
            lines[i] = ",".join(parts)
            return lines

        with pytest.raises(IndexCloseError, match="below its low"):
            parse_index_closes(_edited(change), day=DEC2)

    def test_a_truncated_file(self) -> None:
        with pytest.raises(IndexCloseError, match="truncated"):
            parse_index_closes(_edited(lambda lines: lines[: MIN_INDICES - 1]), day=DEC2)

    @pytest.mark.parametrize("name", sorted(REQUIRED))
    def test_a_file_without_a_required_index(self, name: str) -> None:
        with pytest.raises(IndexCloseError, match=f"lacks {name}"):
            parse_index_closes(
                _edited(lambda lines: [ln for ln in lines if not ln.startswith(name + ",")]),
                day=DEC2,
            )

    def test_a_row_with_the_wrong_number_of_fields(self) -> None:
        def change(lines):
            lines[_row(lines, "Nifty IT")] += ",extra"
            return lines

        with pytest.raises(IndexCloseError, match="fields"):
            parse_index_closes(_edited(change), day=DEC2)

    @pytest.mark.parametrize(
        "name", ["", "N" * 81, "Nifty\x1bIT"], ids=["blank", "long", "control"]
    )
    def test_an_unusable_name(self, name: str) -> None:
        def change(lines):
            i = _row(lines, "Nifty IT")
            lines[i] = name + lines[i][len("Nifty IT") :]
            return lines

        with pytest.raises(IndexCloseError, match="unusable index name"):
            parse_index_closes(_edited(change), day=DEC2)


class _Response:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body, self.status = body, status

    def read(self, limit: int = -1) -> bytes:
        return self._body if limit < 0 else self._body[:limit]

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class TestTheFetch:
    def test_the_file_comes_from_nses_archive_named_for_the_session(self) -> None:
        seen: list[str] = []

        def opener(request, timeout):
            seen.append(request.full_url)
            return _Response(_raw(DEC2))

        assert fetch_index_closes(DEC2, opener=opener) == _raw(DEC2)
        assert seen == [SOURCE.format(date="02122026")]

    def test_a_404_is_missing_not_a_refusal(self) -> None:
        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO())

        with pytest.raises(IndexCloseMissingError, match="NSE has no index file"):
            fetch_index_closes(DEC2, opener=opener)

    def test_another_http_error_is_a_refusal(self) -> None:
        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 503, "Busy", {}, io.BytesIO())

        with pytest.raises(IndexCloseError, match="HTTP 503") as caught:
            fetch_index_closes(DEC2, opener=opener)
        assert not isinstance(caught.value, IndexCloseMissingError)

    def test_a_non_200_answer_is_a_refusal(self) -> None:
        with pytest.raises(IndexCloseError, match="HTTP 204"):
            fetch_index_closes(DEC2, opener=lambda r, t: _Response(b"", status=204))

    def test_an_oversized_answer_is_a_refusal(self) -> None:
        with pytest.raises(IndexCloseError, match="exceeds"):
            fetch_index_closes(DEC2, opener=lambda r, t: _Response(b"x" * (300 * 1024)))

    def test_the_opener_refuses_any_other_origin(self) -> None:
        import urllib.request

        from algotrader.premarket.index_closes import _open

        with pytest.raises(IndexCloseError, match="refusing to open"):
            _open(urllib.request.Request("https://example.com/x.csv"), 1.0)


class TestTheArchive:
    def test_a_session_lives_under_its_year(self, tmp_path: Path) -> None:
        archive = IndexCloseArchive(tmp_path)
        assert archive.read(DEC2) is None
        path = archive.write(DEC2, b"data")
        assert path == tmp_path / "2026" / "ind_close_all_02122026.csv"
        assert archive.read(DEC2) == b"data"
        assert not list(tmp_path.rglob("*.partial"))


class FakeStore:
    def __init__(self) -> None:
        self.stored: list[IndexRow] = []

    async def store(self, rows) -> int:
        self.stored.extend(rows)
        return len(rows)


def _loader(tmp_path: Path, fetch=None, **kw: Any) -> tuple[IndexCloseLoader, FakeStore, list]:
    store = FakeStore()
    asked: list[dt.date] = []

    def default_fetch(day: dt.date) -> bytes:
        asked.append(day)
        return _raw(day)

    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    loader = IndexCloseLoader(
        calendar=CAL,
        archive=IndexCloseArchive(tmp_path),
        store=store,
        fetch=fetch or default_fetch,
        clock=lambda: 0.0,
        sleep=sleep,
        **kw,
    )
    return loader, store, asked


class TestTheLoader:
    async def test_a_session_is_fetched_parsed_archived_and_stored(self, tmp_path: Path) -> None:
        loader, store, asked = _loader(tmp_path)
        result = await loader.sync_day(DEC2)
        assert (result.outcome, result.stored, result.source) == (DayOutcome.STORED, 169, "network")
        assert asked == [DEC2]
        assert (tmp_path / "2026" / "ind_close_all_02122026.csv").read_bytes() == _raw(DEC2)
        assert store.stored == list(parse_index_closes(_raw(DEC2), day=DEC2))

    async def test_an_archived_session_is_not_fetched(self, tmp_path: Path) -> None:
        IndexCloseArchive(tmp_path).write(DEC2, _raw(DEC2))
        loader, _store, asked = _loader(tmp_path)
        result = await loader.sync_day(DEC2)
        assert (result.outcome, result.source, asked) == (DayOutcome.STORED, "archive", [])

    @pytest.mark.parametrize(
        "day", [dt.date(2026, 2, 1), dt.date(2026, 11, 8), dt.date(2026, 12, 6)]
    )
    async def test_a_day_the_calendar_does_not_trade_is_not_asked_for(
        self, day: dt.date, tmp_path: Path
    ) -> None:
        """The Budget and Muhurat Sundays have files at NSE; they are not
        sessions here, as the bhavcopy skips them."""
        loader, _store, asked = _loader(tmp_path)
        result = await loader.sync_day(day)
        assert (result.outcome, asked) == (DayOutcome.NOT_A_TRADING_DAY, [])

    async def test_offline_a_session_not_archived_is_missing(self, tmp_path: Path) -> None:
        loader, _store, asked = _loader(tmp_path, offline=True)
        result = await loader.sync_day(DEC2)
        assert (result.outcome, asked) == (DayOutcome.MISSING, [])

    async def test_a_404_is_missing(self, tmp_path: Path) -> None:
        def fetch(day):
            raise IndexCloseMissingError("HTTP 404")

        loader, store, _asked = _loader(tmp_path, fetch=fetch)
        result = await loader.sync_day(DEC2)
        assert result.outcome is DayOutcome.MISSING and not store.stored

    async def test_a_refused_file_is_neither_stored_nor_archived(self, tmp_path: Path) -> None:
        loader, store, _asked = _loader(tmp_path, fetch=lambda day: b"<html>busy</html>")
        result = await loader.sync_day(DEC2)
        assert result.outcome is DayOutcome.REFUSED and "header" in result.detail
        assert not store.stored and not list(tmp_path.rglob("*.csv"))

    async def test_a_fetch_error_is_a_refusal(self, tmp_path: Path) -> None:
        def fetch(day):
            raise IndexCloseError("HTTP 503")

        loader, _store, _asked = _loader(tmp_path, fetch=fetch)
        assert (await loader.sync_day(DEC2)).outcome is DayOutcome.REFUSED

    async def test_fetches_are_a_second_apart(self, tmp_path: Path) -> None:
        """A fetch that failed still counts: the next waits its interval."""
        sleeps: list[float] = []

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)

        def fetch(day: dt.date) -> bytes:
            if day != DEC2:
                raise IndexCloseMissingError("HTTP 404")
            return _raw(day)

        loader = IndexCloseLoader(
            calendar=CAL,
            archive=IndexCloseArchive(tmp_path),
            store=FakeStore(),
            fetch=fetch,
            clock=lambda: 100.0,
            sleep=sleep,
        )
        report = await loader.backfill(dt.date(2026, 11, 30), DEC2)
        assert [r.outcome for r in report.results] == [
            DayOutcome.MISSING,
            DayOutcome.MISSING,
            DayOutcome.STORED,
        ]
        assert sleeps == [1.0, 1.0]

    async def test_an_archived_session_costs_no_wait(self, tmp_path: Path) -> None:
        sleeps: list[float] = []

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)

        archive = IndexCloseArchive(tmp_path)
        archive.write(DEC2, _raw(DEC2))
        archive.write(NOV13, _raw(NOV13))
        loader = IndexCloseLoader(
            calendar=CAL,
            archive=archive,
            store=FakeStore(),
            fetch=lambda day: pytest.fail("an archived session was fetched"),
            clock=lambda: 100.0,
            sleep=sleep,
        )
        assert (await loader.sync_day(NOV13)).outcome is DayOutcome.STORED
        assert (await loader.sync_day(DEC2)).outcome is DayOutcome.STORED
        assert sleeps == []

    def test_an_impolite_interval_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="public courtesy"):
            _loader(tmp_path, min_interval=0.5)

    async def test_a_backfill_reports_each_session(self, tmp_path: Path) -> None:
        archive = IndexCloseArchive(tmp_path)
        archive.write(DEC2, _raw(DEC2))
        loader, _store, _asked = _loader(tmp_path, offline=True)
        report = await loader.backfill(dt.date(2026, 11, 30), DEC2)
        assert [r.outcome for r in report.results] == [
            DayOutcome.MISSING,
            DayOutcome.MISSING,
            DayOutcome.STORED,
        ]
        assert not report.ok and report.stored == 169

    async def test_a_year_the_calendar_does_not_cover_is_refused(self, tmp_path: Path) -> None:
        loader, _store, asked = _loader(tmp_path)
        with pytest.raises(HolidayDataError, match="the loaded holiday list covers"):
            await loader.backfill(dt.date(2099, 1, 1), dt.date(2099, 1, 5))
        assert asked == []


@pytest.fixture(scope="module")
def script() -> Any:
    import importlib.util

    path = CODE / "scripts" / "sync_index_closes.py"
    spec = importlib.util.spec_from_file_location("sync_index_closes", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestTheCommand:
    def test_a_password_on_the_command_line_is_refused(self, script: Any, capsys: Any) -> None:
        """Assembled at runtime so no scanner reads the fixture as a credential."""
        secret = "s3cret" + "-for-test"
        url = "postgresql+psycopg://svc:" + secret + "@localhost/algotrader"
        with pytest.raises(SystemExit) as caught:
            script.main(["--date", "2026-12-02", "--database-url", url])
        assert caught.value.code == 2
        err = capsys.readouterr().err
        assert "DATABASE_URL" in err and secret not in err

    def test_control_a_url_without_a_password_passes_the_guard(
        self, script: Any, capsys: Any
    ) -> None:
        url = "postgresql+psycopg://svc@localhost/algotrader"
        with pytest.raises(SystemExit, match=r"^2$"):
            script.main(["--start", "2026-12-02", "--end", "2026-12-01", "--database-url", url])
        err = capsys.readouterr().err
        assert "carries a password" not in err and "before --start" in err

    @pytest.mark.parametrize(
        "argv",
        [
            ["--date", "2026-12-02", "--start", "2026-12-01"],
            ["--date", "2026-12-02", "--end", "2026-12-03"],
            ["--start", "2026-12-01"],
            ["--end", "2026-12-02"],
            [],
        ],
    )
    def test_a_date_or_a_whole_range_is_required(self, script: Any, argv: list[str]) -> None:
        with pytest.raises(SystemExit) as caught:
            script.main([*argv, "--database-url", "x"])
        assert caught.value.code == 2

    def test_no_database_is_a_usage_error(self, script: Any, monkeypatch: Any) -> None:
        monkeypatch.delenv("DATABASE_URL", raising=False)
        with pytest.raises(SystemExit) as caught:
            script.main(["--date", "2026-12-02"])
        assert caught.value.code == 2

    def test_a_date_that_is_not_one(self, script: Any) -> None:
        with pytest.raises(SystemExit) as caught:
            script.main(["--date", "02-12-2026", "--database-url", "x"])
        assert caught.value.code == 2
