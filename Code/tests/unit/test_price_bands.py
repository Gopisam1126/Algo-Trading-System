"""E04-S04: NSE's price bands, from its "Price Band complete list", per trade date.

Every refusal is tested against a REAL list with one thing changed, so the check
under test is the only thing that can refuse - the real list passing is each
test's control. The facts the design rests on are asserted against the real
files: "No Band" is NSE's exact answer for every stock with derivatives; a list
is named for the session whose evening wrote it; and NSE wrote one after both
sessions the calendar does not trade (1 Feb 2026, the Budget; 8 Nov, Muhurat).
"""

from __future__ import annotations

import datetime as dt
import gzip
import logging
import urllib.error
from collections.abc import Callable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from algotrader.common.calendar import HolidayDataError, MarketCalendar, load_holidays_with_status
from algotrader.common.text import MalformedCsvError
from algotrader.premarket import price_bands as pb
from algotrader.premarket.price_bands import (
    NO_BAND,
    BandListArchive,
    BandListError,
    BandListMissingError,
    PriceBandSync,
    check_written,
    fetch_band_list,
    parse_band_list,
    resolve_band_list,
)
from algotrader.premarket.surveillance import Fetched, SyncOutcome

CODE = Path(__file__).resolve().parents[2]
FIXTURES = CODE / "tests" / "fixtures"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
GMT = dt.UTC
JAN30, JAN31, FEB01, FEB02 = (
    dt.date(2026, 1, 30),
    dt.date(2026, 1, 31),
    dt.date(2026, 2, 1),
    dt.date(2026, 2, 2),
)
NOV06, NOV07, NOV08, NOV09 = (dt.date(2026, 11, d) for d in (6, 7, 8, 9))
NOV30, DEC01 = dt.date(2026, 11, 30), dt.date(2026, 12, 1)
AFTER = dt.datetime(2026, 12, 1, 12, 0, tzinfo=GMT)


def _real(day: dt.date) -> bytes:
    return gzip.decompress(
        (FIXTURES / "price_bands" / f"sec_list_{day:%d%m%Y}.csv.gz").read_bytes()
    )


#: When NSE wrote each list (its Last-Modified, read 1 Dec 2026).
WRITTEN = {
    JAN30: dt.datetime(2026, 1, 30, 12, 43, 8, tzinfo=GMT),
    FEB01: dt.datetime(2026, 2, 1, 12, 39, 8, tzinfo=GMT),  # after the Budget session
    NOV06: dt.datetime(2026, 11, 6, 13, 2, 9, tzinfo=GMT),
    NOV08: dt.datetime(2026, 11, 8, 12, 49, 9, tzinfo=GMT),  # after Muhurat
    NOV30: dt.datetime(2026, 11, 30, 13, 21, 8, tzinfo=GMT),
}
SERVED = {day: Fetched(_real(day), at) for day, at in WRITTEN.items()}
KITE = frozenset(
    line
    for line in (FIXTURES / "universe" / "nse_eq_symbols_20261122.txt")
    .read_text("utf-8")
    .splitlines()
    if line and not line.startswith("#")
)


@pytest.fixture
def calendar() -> MarketCalendar:
    status = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
    return MarketCalendar(status.dates, covers_years=status.covers_years)


def _rows(day: dt.date = NOV30) -> list[list[str]]:
    """The real list as fields; its rows have no quoted commas (asserted below)."""
    return [line.split(",") for line in _real(day).decode("utf-8").splitlines()]


def _join(rows: list[list[str]]) -> bytes:
    return ("\n".join(",".join(r) for r in rows) + "\n").encode("utf-8")


def _edit(change: Callable[[list[list[str]]], None], day: dt.date = NOV30) -> bytes:
    rows = _rows(day)
    change(rows)
    return _join(rows)


def _first(rows: list[list[str]], symbol: str, series: str = "EQ") -> list[str]:
    return next(r for r in rows[1:] if r[0] == symbol and r[1] == series)


def test_the_real_rows_split_exactly() -> None:
    for day in WRITTEN:
        text = _real(day).decode("utf-8")
        assert all(len(line.split(",")) == 5 for line in text.splitlines() if line), day


class TestTheRealLists:
    def test_each_parses_with_its_bands(self) -> None:
        nov = parse_band_list(_real(NOV30), session=NOV30).bands
        assert len(nov) == 3621
        assert sum(1 for band in nov.values() if band is None) == 565
        assert nov["RELIANCE"] is None and nov["MAHABANK"] is None  # stocks with derivatives
        assert nov["20MICRONS"] == Decimal("20")
        assert nov["ALKALI-BE"] == Decimal("5")

    def test_the_budget_and_muhurat_sundays_have_lists(self) -> None:
        assert parse_band_list(_real(FEB01), session=FEB01).bands["RELIANCE"] is None
        assert len(parse_band_list(_real(NOV08), session=NOV08).bands) == 3623

    @pytest.mark.parametrize(
        ("session", "governs"),
        [(JAN30, FEB02), (FEB01, FEB02), (NOV06, NOV09), (NOV08, NOV09), (NOV30, DEC01)],
    )
    def test_each_was_written_after_its_session_and_before_the_next_opened(
        self, session: dt.date, governs: dt.date
    ) -> None:
        check_written(WRITTEN[session], session=session, governs=governs)


class TestTheHeader:
    @pytest.mark.parametrize("name", pb.REQUIRED)
    def test_each_column_read_must_be_there_by_name(self, name: str) -> None:
        def rename(rows: list[list[str]]) -> None:
            rows[0][rows[0].index(name)] = name + "X"

        with pytest.raises(BandListError, match=f"no {name} column"):
            parse_band_list(_edit(rename), session=NOV30)

    def test_a_blank_or_repeated_name_is_refused(self) -> None:
        def blank(rows: list[list[str]]) -> None:
            rows[0][2] = ""

        def repeat(rows: list[list[str]]) -> None:
            rows[0][4] = rows[0][2]

        for change in (blank, repeat):
            with pytest.raises(BandListError, match="blank or repeated"):
                parse_band_list(_edit(change), session=NOV30)

    def test_the_columns_are_read_by_name_wherever_they_are(self) -> None:
        def move(rows: list[list[str]]) -> None:
            for row in rows:
                row.insert(0, row.pop(3))

        moved = parse_band_list(_edit(move), session=NOV30)
        assert dict(moved.bands) == dict(parse_band_list(_real(NOV30), session=NOV30).bands)


class TestTheRows:
    def test_a_row_of_another_width_is_refused(self) -> None:
        for change in (lambda rows: rows[7].pop(), lambda rows: rows[7].append("x")):
            with pytest.raises(BandListError, match="line 8 has"):
                parse_band_list(_edit(change), session=NOV30)

    @pytest.mark.parametrize(
        "value", ["0", "00", "100", "-5", "20%", "no band", "NoBand", "", "2.555", " 20"]
    )
    def test_a_band_that_is_neither_is_refused(self, value: str) -> None:
        def change(rows: list[list[str]]) -> None:
            _first(rows, "20MICRONS")[3] = value

        with pytest.raises(BandListError, match="is neither a band nor"):
            parse_band_list(_edit(change), session=NOV30)

    @pytest.mark.parametrize(("value", "read"), [("2.5", "2.5"), ("40", "40"), ("05", "5")])
    def test_a_band_in_the_format_is_read(self, value: str, read: str) -> None:
        def change(rows: list[list[str]]) -> None:
            _first(rows, "20MICRONS")[3] = value

        bands = parse_band_list(_edit(change), session=NOV30).bands
        assert bands["20MICRONS"] == Decimal(read)

    def test_a_row_with_no_valid_symbol_is_refused(self) -> None:
        def change(rows: list[list[str]]) -> None:
            _first(rows, "20MICRONS")[0] = "BAD:SYM"

        with pytest.raises(BandListError, match="is not a symbol"):
            parse_band_list(_edit(change), session=NOV30)

    @pytest.mark.parametrize("series", ["E", "EQQ", "eq"])
    def test_a_row_with_no_valid_series_is_refused(self, series: str) -> None:
        def change(rows: list[list[str]]) -> None:
            _first(rows, "20MICRONS")[1] = series

        with pytest.raises(BandListError, match="is not a series"):
            parse_band_list(_edit(change), session=NOV30)

    def test_two_rows_for_one_name_are_refused(self) -> None:
        def change(rows: list[list[str]]) -> None:
            rows.append(list(_first(rows, "20MICRONS")))

        with pytest.raises(BandListError, match="a second row for 20MICRONS"):
            parse_band_list(_edit(change), session=NOV30)

    def test_blank_lines_at_the_end_carry_nothing(self) -> None:
        assert len(parse_band_list(_real(NOV30) + b"\n\n", session=NOV30).bands) == 3621

    @pytest.mark.parametrize("separator", ["\N{LINE SEPARATOR}", "\x85"])
    def test_a_refusal_naming_the_file_stays_one_line(self, separator: str) -> None:
        def change(rows: list[list[str]]) -> None:
            _first(rows, "20MICRONS")[3] = f"2{separator}0"

        with pytest.raises(BandListError) as caught:
            parse_band_list(_edit(change), session=NOV30)
        assert len(str(caught.value).splitlines()) == 1


class TestTheFloors:
    """A list that lost rows, or its "No Band" marker, reads as stocks no
    source classified - or the widest stocks as banded ones."""

    def test_fewer_rows_than_the_floor_are_refused(self) -> None:
        def cut(rows: list[list[str]]) -> None:
            del rows[pb.MIN_ROWS :]

        with pytest.raises(BandListError, match=f"has {pb.MIN_ROWS - 1} rows"):
            parse_band_list(_edit(cut), session=NOV30)

    def test_the_row_floor_itself_is_accepted(self) -> None:
        def cut(rows: list[list[str]]) -> None:
            # keep every "No Band" row so only the row count is near its floor
            keep = [rows[0]] + [r for r in rows[1:] if r[3] == NO_BAND]
            banded = [r for r in rows[1:] if r[3] != NO_BAND]
            rows[:] = keep + banded[: pb.MIN_ROWS - len(keep) + 1]

        assert len(parse_band_list(_edit(cut), session=NOV30).bands) == pb.MIN_ROWS

    def test_too_few_without_a_band_is_refused(self) -> None:
        def mark(rows: list[list[str]]) -> None:
            without = [r for r in rows[1:] if r[3] == NO_BAND]
            for row in without[pb.MIN_NO_BAND - 1 :]:
                row[3] = "20"

        with pytest.raises(BandListError, match=f"has {pb.MIN_NO_BAND - 1} 'No Band' rows"):
            parse_band_list(_edit(mark), session=NOV30)

    def test_too_few_with_a_band_is_refused(self) -> None:
        def mark(rows: list[list[str]]) -> None:
            banded = [r for r in rows[1:] if r[3] != NO_BAND]
            for row in banded[pb.MIN_BANDED - 1 :]:
                row[3] = NO_BAND

        with pytest.raises(BandListError, match=f"has {pb.MIN_BANDED - 1} banded rows"):
            parse_band_list(_edit(mark), session=NOV30)


class TestTheFileItself:
    def test_a_file_that_is_not_utf8_is_refused(self) -> None:
        with pytest.raises(BandListError, match="not UTF-8"):
            parse_band_list(b"Symbol\xff\n", session=NOV30)

    def test_an_oversized_file_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(pb, "MAX_FILE_BYTES", len(_real(NOV30)) - 1)
        with pytest.raises(BandListError, match="exceeds"):
            parse_band_list(_real(NOV30), session=NOV30)

    def test_an_empty_file_is_refused(self) -> None:
        with pytest.raises(BandListError, match="is empty"):
            parse_band_list(b"\n\n", session=NOV30)

    def test_a_malformed_csv_is_refused_not_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(text: str) -> list[list[str]]:
            raise MalformedCsvError("not well-formed CSV (unexpected end of data)")

        monkeypatch.setattr(pb, "csv_rows", broken)
        with pytest.raises(BandListError, match="not well-formed CSV"):
            parse_band_list(_real(NOV30), session=NOV30)

    def test_a_byte_order_mark_is_not_a_format_change(self) -> None:
        assert len(parse_band_list(b"\xef\xbb\xbf" + _real(NOV30), session=NOV30).bands) == 3621

    def test_a_row_cut_inside_its_band_is_refused_not_misread(self) -> None:
        """A download cut inside the last row's band ("20" to "2") has lost the
        Remarks column with it: the row is short, never a narrower band."""
        text = _real(NOV30).decode("utf-8").rstrip("\n")
        last = text.rsplit("\n", 1)[1]
        cut = text[: len(text) - len(last)] + last[: last.rindex(",")]
        with pytest.raises(BandListError, match="fields, not the header's 5"):
            parse_band_list(cut.encode("utf-8"), session=NOV30)


_HEAD = "Symbol,Series,Security Name,Band,Remarks"


# The floors make the smallest valid list 2,000 rows, so a list is drawn as a
# count per band and a shuffle - not as 2,000 separate draws. The shuffle of
# 2,000 rows still draws per row: a large base example is the domain here.
@settings(max_examples=30, deadline=None, suppress_health_check=[HealthCheck.large_base_example])
@given(
    counts=st.lists(st.integers(min_value=380, max_value=460), min_size=5, max_size=5),
    without=st.integers(min_value=pb.MIN_NO_BAND, max_value=pb.MIN_NO_BAND + 60),
    shuffle=st.randoms(use_true_random=False),
)
def test_any_list_nse_could_write_reads_back_exactly(
    counts: list[int], without: int, shuffle: Any
) -> None:
    order = [
        band for band, n in zip(("2", "5", "10", "20", "40"), counts, strict=True) for _ in range(n)
    ]
    order += [NO_BAND] * without
    shuffle.shuffle(order)
    lines = [_HEAD] + [f"S{i:05d},EQ,S{i:05d} LTD,{band},-" for i, band in enumerate(order)]
    parsed = parse_band_list(_join([line.split(",") for line in lines]), session=NOV30).bands
    assert {k: (None if v is None else str(v)) for k, v in parsed.items()} == {
        f"S{i:05d}": (None if band == NO_BAND else band) for i, band in enumerate(order)
    }


class TestResolution:
    def _list(self) -> pb.BandList:
        return parse_band_list(_real(NOV30), session=NOV30)

    def test_each_listed_instrument_gets_its_own_band(self) -> None:
        resolved = resolve_band_list(self._list(), instruments=KITE | {"NIFTY 50"})
        assert resolved.bands["RELIANCE"] is None
        assert resolved.bands["20MICRONS"] == Decimal("20")
        assert "NIFTY 50" not in resolved.bands  # unlisted: not written, unknown
        assert set(resolved.bands) <= KITE

    def test_the_share_boundary(self) -> None:
        band_list = self._list()
        equities = sorted(name for name in band_list.bands if "-" not in name)
        need = -(-4 * len(equities) // 5)  # ceil(80%)
        known = (KITE - set(equities)) | set(equities[:need])
        resolve_band_list(band_list, instruments=frozenset(known))
        fewer = (KITE - set(equities)) | set(equities[: need - 1])
        with pytest.raises(BandListError, match=f"only {need - 1} of the {len(equities)}"):
            resolve_band_list(band_list, instruments=frozenset(fewer))

    def test_exactly_the_share_is_accepted_and_one_fewer_refused(self) -> None:
        """2,100 EQ names: 80% is a whole number, 1,680 - the boundary itself
        (the real list's 2,791 puts it between two counts)."""
        names = [f"S{i:05d}" for i in range(2100)]
        lines = [_HEAD] + [
            f"{name},EQ,{name} LTD,{'20' if i < 2000 else NO_BAND},-"
            for i, name in enumerate(names)
        ]
        band_list = parse_band_list(_join([line.split(",") for line in lines]), session=NOV30)
        resolve_band_list(band_list, instruments=frozenset(names[:1680]))
        with pytest.raises(BandListError, match="only 1679 of the 2100"):
            resolve_band_list(band_list, instruments=frozenset(names[:1679]))

    def test_an_empty_instrument_master_is_refused(self) -> None:
        with pytest.raises(BandListError, match="instrument master is empty"):
            resolve_band_list(self._list(), instruments=frozenset())


class TestThePublicationWindow:
    @pytest.mark.parametrize(
        "written",
        [
            dt.datetime(2026, 11, 30, 15, 35, tzinfo=IST),  # the auction's last moment
            dt.datetime(2026, 12, 1, 9, 15, tzinfo=IST),  # T has opened
        ],
    )
    def test_written_outside_it_is_refused(self, written: dt.datetime) -> None:
        with pytest.raises(BandListError, match="not the evening list for 2026-12-01"):
            check_written(written, session=NOV30, governs=DEC01)

    def test_no_last_modified_is_refused(self) -> None:
        with pytest.raises(BandListError, match="no Last-Modified"):
            check_written(None, session=NOV30, governs=DEC01)

    @pytest.mark.parametrize(
        ("session", "ends"),
        [
            (JAN30, dt.time(15, 30)),
            (NOV30, dt.time(15, 35)),
            (dt.date(2026, 12, 7), dt.time(15, 40)),
        ],
    )
    def test_the_window_opens_at_that_days_own_last_moment(
        self, session: dt.date, ends: dt.time
    ) -> None:
        end = dt.datetime.combine(session, ends, tzinfo=IST)
        nxt = session + dt.timedelta(days=3)
        with pytest.raises(BandListError, match="IST: it is not the evening list"):
            check_written(end, session=session, governs=nxt)
        check_written(end + dt.timedelta(seconds=1), session=session, governs=nxt)


class _Response:
    def __init__(self, body: bytes, *, status: int = 200, headers: Mapping[str, str] | None = None):
        self.status = status
        self.headers = dict(headers or {"Last-Modified": "Mon, 30 Nov 2026 13:21:08 GMT"})
        self._body = body

    def read(self, limit: int) -> bytes:
        return self._body[:limit]

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def _serving(response: Any, seen: list[str] | None = None) -> Any:
    def opener(request: Any, timeout: float) -> Any:
        if seen is not None:
            seen.append(request.full_url)
        if isinstance(response, BaseException):
            raise response
        return response

    return opener


class TestFetching:
    def test_the_url_names_the_session_and_last_modified_is_read(self) -> None:
        seen: list[str] = []
        fetched = fetch_band_list(NOV30, opener=_serving(_Response(_real(NOV30)), seen))
        assert seen == ["https://nsearchives.nseindia.com/content/equities/sec_list_30112026.csv"]
        assert fetched.body == _real(NOV30) and fetched.last_modified == WRITTEN[NOV30]

    def test_a_404_is_missing_and_another_error_is_refused(self) -> None:
        missing = urllib.error.HTTPError("u", 404, "Not Found", {}, None)  # type: ignore[arg-type]
        with pytest.raises(BandListMissingError, match="no price-band list for 2026-11-28"):
            fetch_band_list(dt.date(2026, 11, 28), opener=_serving(missing))
        down = urllib.error.HTTPError("u", 503, "Unavailable", {}, None)  # type: ignore[arg-type]
        with pytest.raises(BandListError, match="HTTP 503") as caught:
            fetch_band_list(NOV30, opener=_serving(down))
        assert not isinstance(caught.value, BandListMissingError)

    def test_a_status_that_is_not_200_is_refused(self) -> None:
        with pytest.raises(BandListError, match="HTTP 206"):
            fetch_band_list(NOV30, opener=_serving(_Response(b"x", status=206)))

    def test_an_oversized_response_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(pb, "MAX_FILE_BYTES", 100)
        with pytest.raises(BandListError, match="exceeds 100 bytes"):
            fetch_band_list(NOV30, opener=_serving(_Response(b"x" * 101)))

    def test_a_failure_to_connect_is_refused(self) -> None:
        with pytest.raises(BandListError, match=r"could not be fetched \(URLError\)"):
            fetch_band_list(NOV30, opener=_serving(urllib.error.URLError("no route")))

    def test_an_unreadable_last_modified_is_none(self) -> None:
        for value in ("", "yesterday", "Mon, 30 Nov 2026 13:21:08"):
            response = _Response(_real(NOV30), headers={"Last-Modified": value})
            assert fetch_band_list(NOV30, opener=_serving(response)).last_modified is None

    def test_the_real_opener_opens_nses_archive_and_nothing_else(self) -> None:
        import urllib.request

        with pytest.raises(BandListError, match="not https://nsearchives"):
            pb._open(urllib.request.Request("https://example.com/sec_list.csv"), 1.0)


def test_the_archive_paths_and_absences(tmp_path: Path) -> None:
    archive = BandListArchive(tmp_path)
    assert archive.path(NOV30) == tmp_path / "2026" / "sec_list_30112026.csv"
    archive.write(NOV30, b"raw")
    assert archive.read(NOV30) == b"raw"
    archive.mark_absent(NOV07, at=AFTER)
    assert (
        archive.is_absent(NOV07) and archive.absent_path(NOV07).name == "sec_list_07112026.absent"
    )


# ---------------------------------------------------------------------------
# The sync
# ---------------------------------------------------------------------------


class _Store:
    def __init__(self) -> None:
        self.instruments = KITE
        self.written: dict[dt.date, dict[str, Decimal | None]] = {}

    async def active_symbols(self) -> frozenset[str]:
        return self.instruments

    async def write(self, trade_date: dt.date, bands: Mapping[str, Decimal | None]) -> int:
        self.written[trade_date] = dict(bands)
        return len(bands)


def _serve(by_day: Mapping[dt.date, Fetched], asked: list[dt.date]) -> Callable[[dt.date], Fetched]:
    def fetch(day: dt.date) -> Fetched:
        asked.append(day)
        if day not in by_day:
            raise BandListMissingError(f"NSE has no price-band list for {day} (HTTP 404)")
        return by_day[day]

    return fetch


async def _no_sleep(seconds: float) -> None:
    return None


def _sync(
    calendar: MarketCalendar,
    tmp_path: Path,
    *,
    store: _Store | None = None,
    served: Mapping[dt.date, Fetched] = SERVED,
    asked: list[dt.date] | None = None,
    offline: bool = False,
    now: dt.datetime = AFTER,
) -> PriceBandSync:
    return PriceBandSync(
        calendar=calendar,
        archive=BandListArchive(tmp_path),
        store=store or _Store(),
        fetch=_serve(served, asked if asked is not None else []),
        offline=offline,
        sleep=_no_sleep,
        now=lambda: now,
    )


class TestOneTradeDate:
    async def test_t_reads_the_list_of_the_session_before(self, calendar, tmp_path) -> None:
        store, asked = _Store(), []
        result = await _sync(calendar, tmp_path, store=store, asked=asked).sync_day(DEC01)
        assert result.outcome is SyncOutcome.STORED, result.detail
        assert (result.list_session, result.source, asked) == (NOV30, "network", [NOV30])
        bands = store.written[DEC01]
        assert bands["RELIANCE"] is None and bands["20MICRONS"] == Decimal("20")
        assert result.written == len(bands) == result.banded + result.no_band
        assert BandListArchive(tmp_path).read(NOV30) == _real(NOV30)

    async def test_the_day_after_the_budget_session_reads_its_list(
        self, calendar, tmp_path, caplog
    ) -> None:
        asked: list[dt.date] = []
        with caplog.at_level(logging.WARNING, logger="algotrader.premarket.price_bands"):
            result = await _sync(calendar, tmp_path, asked=asked).sync_day(FEB02)
        assert result.outcome is SyncOutcome.STORED, result.detail
        assert asked == [FEB01] and result.list_session == FEB01
        assert "a day the calendar has no session on" in caplog.text

    async def test_monday_after_muhurat_reads_the_muhurat_list(self, calendar, tmp_path) -> None:
        asked: list[dt.date] = []
        result = await _sync(calendar, tmp_path, asked=asked).sync_day(NOV09)
        assert result.outcome is SyncOutcome.STORED and asked == [NOV08]

    async def test_a_closed_day_with_none_is_recorded_and_skipped(self, calendar, tmp_path) -> None:
        asked: list[dt.date] = []
        served = {d: f for d, f in SERVED.items() if d != FEB01}
        result = await _sync(calendar, tmp_path, served=served, asked=asked).sync_day(FEB02)
        assert result.outcome is SyncOutcome.STORED and result.list_session == JAN30
        assert asked == [FEB01, JAN31, JAN30]
        assert BandListArchive(tmp_path).is_absent(FEB01)

    async def test_a_closed_day_not_yet_over_is_not_an_absence(self, calendar, tmp_path) -> None:
        store = _Store()
        sunday_night = dt.datetime(2026, 11, 8, 23, 0, tzinfo=IST)
        served = {d: f for d, f in SERVED.items() if d != NOV08}
        sync = _sync(calendar, tmp_path, store=store, served=served, now=sunday_night)
        result = await sync.sync_day(NOV09)
        assert result.outcome is SyncOutcome.MISSING and "that day is not over" in result.detail
        assert not BandListArchive(tmp_path).is_absent(NOV08) and store.written == {}

    async def test_the_session_before_with_no_list_is_missing(self, calendar, tmp_path) -> None:
        store = _Store()
        served = {d: f for d, f in SERVED.items() if d != NOV30}
        result = await _sync(calendar, tmp_path, store=store, served=served).sync_day(DEC01)
        assert result.outcome is SyncOutcome.MISSING and "HTTP 404" in result.detail
        assert store.written == {}

    async def test_a_list_written_too_late_is_refused_and_not_archived(
        self, calendar, tmp_path
    ) -> None:
        store = _Store()
        late = {NOV30: Fetched(_real(NOV30), dt.datetime(2026, 12, 1, 9, 30, tzinfo=IST))}
        result = await _sync(calendar, tmp_path, store=store, served=late).sync_day(DEC01)
        assert result.outcome is SyncOutcome.REFUSED and "not the evening list" in result.detail
        assert store.written == {} and BandListArchive(tmp_path).read(NOV30) is None

    async def test_a_bad_list_is_refused_and_writes_nothing(self, calendar, tmp_path) -> None:
        store = _Store()
        bad = {NOV30: Fetched(b"Symbol,Series,Band\n", WRITTEN[NOV30])}
        result = await _sync(calendar, tmp_path, store=store, served=bad).sync_day(DEC01)
        assert result.outcome is SyncOutcome.REFUSED and "rows, fewer than" in result.detail
        assert store.written == {} and BandListArchive(tmp_path).read(NOV30) is None

    async def test_a_list_in_the_archive_is_not_fetched(self, calendar, tmp_path) -> None:
        BandListArchive(tmp_path).write(NOV30, _real(NOV30))
        asked: list[dt.date] = []
        result = await _sync(calendar, tmp_path, asked=asked).sync_day(DEC01)
        assert result.outcome is SyncOutcome.STORED and result.source == "archive" and asked == []

    async def test_a_day_with_no_session_fetches_nothing(self, calendar, tmp_path) -> None:
        asked: list[dt.date] = []
        result = await _sync(calendar, tmp_path, asked=asked).sync_day(NOV08)
        assert result.outcome is SyncOutcome.NOT_A_TRADING_DAY and asked == []

    async def test_an_uncovered_year_raises(self, calendar, tmp_path) -> None:
        with pytest.raises(HolidayDataError, match="the loaded holiday list covers"):
            await _sync(calendar, tmp_path).sync_day(dt.date(2027, 1, 4))

    async def test_an_instrument_master_that_cannot_be_the_right_one_refuses(
        self, calendar, tmp_path
    ) -> None:
        store = _Store()
        store.instruments = frozenset({"RELIANCE"})
        result = await _sync(calendar, tmp_path, store=store).sync_day(DEC01)
        assert result.outcome is SyncOutcome.REFUSED and "only 1 of the" in result.detail


class TestOffline:
    async def test_the_session_before_not_archived_is_missing(self, calendar, tmp_path) -> None:
        asked: list[dt.date] = []
        result = await _sync(calendar, tmp_path, asked=asked, offline=True).sync_day(DEC01)
        assert result.outcome is SyncOutcome.MISSING and "offline run" in result.detail
        assert asked == []

    async def test_an_unrecorded_closed_day_is_missing(self, calendar, tmp_path) -> None:
        BandListArchive(tmp_path).write(NOV06, _real(NOV06))
        result = await _sync(calendar, tmp_path, offline=True).sync_day(NOV09)
        assert result.outcome is SyncOutcome.MISSING
        assert "does not record whether NSE wrote a list for 2026-11-08" in result.detail

    async def test_an_online_run_then_an_offline_one_write_the_same(
        self, calendar, tmp_path
    ) -> None:
        online, offline = _Store(), _Store()
        served = {d: f for d, f in SERVED.items() if d != FEB01}
        await _sync(calendar, tmp_path, store=online, served=served).sync_day(FEB02)
        result = await _sync(calendar, tmp_path, store=offline, offline=True).sync_day(FEB02)
        assert result.outcome is SyncOutcome.STORED and offline.written == online.written


class TestPolitenessAndRanges:
    def test_a_faster_client_is_refused(self, calendar, tmp_path) -> None:
        with pytest.raises(ValueError, match="public courtesy"):
            PriceBandSync(
                calendar=calendar,
                archive=BandListArchive(tmp_path),
                store=_Store(),
                min_interval=0.5,
            )

    async def test_requests_are_a_second_apart(self, calendar, tmp_path) -> None:
        waits: list[float] = []
        ticks = iter([100.0, 100.3, 100.3, 100.6, 100.6, 100.9])

        async def sleep(seconds: float) -> None:
            waits.append(seconds)

        served = {d: f for d, f in SERVED.items() if d != FEB01}
        sync = PriceBandSync(
            calendar=calendar,
            archive=BandListArchive(tmp_path),
            store=_Store(),
            fetch=_serve(served, []),
            clock=lambda: next(ticks),
            sleep=sleep,
            now=lambda: AFTER,
        )
        await sync.sync_day(FEB02)  # asks 1 Feb, 31 Jan, then 30 Jan
        assert waits == [pytest.approx(0.7), pytest.approx(0.7)]

    async def test_a_range_reports_every_session(self, calendar, tmp_path, caplog) -> None:
        seen: list[dt.date] = []
        with caplog.at_level(logging.ERROR, logger="algotrader.premarket.price_bands"):
            report = await _sync(calendar, tmp_path).backfill(
                NOV30, DEC01, progress=lambda r: seen.append(r.trade_date)
            )
        assert seen == [NOV30, DEC01]
        assert [r.outcome for r in report.results] == [SyncOutcome.MISSING, SyncOutcome.STORED]
        assert not report.ok and "its bands stay unknown" in caplog.text
        clean = await _sync(calendar, tmp_path).backfill(DEC01, DEC01)
        assert clean.ok
