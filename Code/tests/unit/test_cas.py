"""E04-S05: NSE's closing-auction scope, from its security master, per trade date.

Every refusal is tested against a REAL master (trimmed: NSE's header and rows,
fewer of them) with one thing changed, so the check under test is the only
thing that can refuse - the real file passing is each test's control. The facts
the design rests on are asserted against the real files: the flag follows the
stocks with derivatives (15 entered and 5 left between Aug and Nov 2026); a
master from before 3 Aug 2026 has no CAS column; and the masters NSE wrote on
the two closed days that have one (1 Aug, the go-live mock, and 8 Nov, Muhurat)
are what the next session reads.
"""

from __future__ import annotations

import datetime as dt
import gzip
import logging
import urllib.error
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from algotrader.common.calendar import HolidayDataError, MarketCalendar, load_holidays_with_status
from algotrader.common.text import MalformedCsvError
from algotrader.premarket import cas
from algotrader.premarket.cas import (
    CAS_FLAG,
    FIRST_CAS_DAY,
    MIN_ELIGIBLE,
    CasSync,
    MasterArchive,
    MasterError,
    MasterMissingError,
    check_written,
    fetch_master,
    parse_master,
    resolve_master,
)
from algotrader.premarket.surveillance import Fetched, SyncOutcome

CODE = Path(__file__).resolve().parents[2]
FIXTURES = CODE / "tests" / "fixtures"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
GMT = dt.UTC

JUL30 = dt.date(2026, 7, 30)
JUL31, AUG01, AUG02, AUG03 = (
    dt.date(2026, 7, 31),
    dt.date(2026, 8, 1),
    dt.date(2026, 8, 2),
    dt.date(2026, 8, 3),
)
NOV06, NOV07, NOV08, NOV09 = (dt.date(2026, 11, d) for d in (6, 7, 8, 9))
NOV30, DEC01 = dt.date(2026, 11, 30), dt.date(2026, 12, 1)
AFTER = dt.datetime(2026, 12, 1, 12, 0, tzinfo=GMT)


def _real(day: dt.date) -> bytes:
    return (FIXTURES / "cas" / f"NSE_CM_security_{day:%d%m%Y}.csv.gz").read_bytes()


#: When NSE wrote each master (its Last-Modified, read 1 Dec 2026).
WRITTEN = {
    JUL30: dt.datetime(2026, 7, 30, 14, 42, 2, tzinfo=GMT),
    AUG01: dt.datetime(2026, 8, 2, 18, 30, 2, tzinfo=GMT),  # rewritten at 00:00 IST 3 Aug
    NOV06: dt.datetime(2026, 11, 6, 13, 47, 2, tzinfo=GMT),
    NOV08: dt.datetime(2026, 11, 8, 13, 59, 2, tzinfo=GMT),  # after Muhurat
    NOV30: dt.datetime(2026, 11, 30, 14, 42, 3, tzinfo=GMT),
}
SERVED = {day: Fetched(_real(day), at) for day, at in WRITTEN.items() if day != JUL30}

#: Kite's NSE names on 22 Nov 2026 - the instrument master the tests resolve against.
KITE = frozenset(
    line
    for line in (FIXTURES / "universe" / "nse_eq_symbols_20261122.txt")
    .read_text("utf-8")
    .splitlines()
    if line and not line.startswith("#")
)
#: Entered and left the closing auction between 3 Aug and 1 Dec 2026, by name.
#: One pair is a RENAME, not a change of scope: ICICIPRULI became ICICILIFE (one
#: ISIN, INE726G01019; "ICICI PRU LIFE INS CO LTD" -> "ICICI LIFE INSURANCE
#: LTD"), and Kite's 22 Nov list has only the new name.
ENTERED = (
    "ACUTAAS ANANDRATHI APARINDS ATHERENERG COROMANDEL CUB DATAPATTNS ENRIN ICICILIFE "
    "KARURVYSYA MAHABANK NAVINFLUOR SAGILITY SYRMA UJJIVANSFB"
).split()
LEFT = "BAJAJHLDNG DALBHARAT ICICIPRULI IEX IREDA".split()
RENAMED = "ICICIPRULI"


@pytest.fixture
def calendar() -> MarketCalendar:
    status = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
    return MarketCalendar(status.dates, covers_years=status.covers_years)


def _text(raw: bytes) -> str:
    return gzip.decompress(raw).decode("utf-8")


def _gz(text: str) -> bytes:
    return gzip.compress(text.encode("utf-8"), mtime=0)


def _lines(day: dt.date = NOV30) -> list[str]:
    return _text(_real(day)).splitlines()


def _header(day: dt.date = NOV30) -> list[str]:
    return _lines(day)[0].split(",")


def _col(name: str) -> int:
    return _header().index(name)


def _edit(day: dt.date, change: Callable[[list[list[str]]], None]) -> bytes:
    """The real master, split into fields, changed, and joined back. NSE's
    rows have no quoted commas (asserted below), so a split is exact."""
    rows = [line.split(",") for line in _lines(day)]
    change(rows)
    return _gz("\n".join(",".join(r) for r in rows) + "\n")


def _first(rows: list[list[str]], **match: str) -> list[str]:
    for row in rows[1:]:
        if all(row[_col(k)] == v for k, v in match.items()):
            return row
    raise AssertionError(f"no row {match}")


def test_the_real_rows_split_exactly() -> None:
    """The ``_edit`` helper's premise: no quoted field in these masters."""
    for day in (AUG01, NOV06, NOV08, NOV30):
        assert '"' not in _text(_real(day)), day


class TestTheRealMasters:
    def test_each_flags_the_stocks_with_derivatives(self) -> None:
        aug, nov = (
            parse_master(_real(AUG01), session=AUG01),
            parse_master(_real(NOV30), session=NOV30),
        )
        assert len(aug.eligible) == 208
        assert len(nov.eligible) == 218
        assert nov.flags["RELIANCE"] is True and nov.flags["INFY"] is True
        assert nov.flags["20MICRONS"] is False

    def test_the_flag_follows_entries_and_exits(self) -> None:
        aug = set(parse_master(_real(AUG01), session=AUG01).eligible)
        nov = set(parse_master(_real(NOV30), session=NOV30).eligible)
        assert sorted(nov - aug) == ENTERED
        assert sorted(aug - nov) == LEFT

    def test_every_series_of_a_security_is_its_own_kite_name(self) -> None:
        flags = parse_master(_real(NOV30), session=NOV30).flags
        assert {"20MICRONS", "20MICRONS-BE", "20MICRONS-BL", "AAKAAR-SM"} <= set(flags)
        reliance = {name: flag for name, flag in flags.items() if name.startswith("RELIANCE")}
        assert reliance == {"RELIANCE": True}  # the auction is the main-board row's

    def test_a_deleted_row_says_nothing(self) -> None:
        rows = [r.split(",") for r in _lines()[1:]]
        symbol, series, deleted = _col("TckrSymb"), _col("SctySrs"), _col("DelFlg")
        live = {r[symbol] for r in rows if r[deleted] == "N"}
        gone = {
            cas.kite_tradingsymbol(r[symbol], r[series])
            for r in rows
            if r[deleted] == "Y" and r[symbol] not in live
        }
        assert gone, "the fixture keeps rows NSE deleted"
        assert not gone & set(parse_master(_real(NOV30), session=NOV30).flags)

    def test_a_master_from_before_the_closing_auction_is_refused(self) -> None:
        with pytest.raises(MasterError, match="RETDEBT"):
            parse_master(_real(JUL30), session=JUL30)

    def test_the_muhurat_master_says_what_fridays_did(self) -> None:
        friday = parse_master(_real(NOV06), session=NOV06)
        muhurat = parse_master(_real(NOV08), session=NOV08)
        assert dict(muhurat.flags) == dict(friday.flags)

    @pytest.mark.parametrize(
        ("session", "governs"), [(AUG01, AUG03), (NOV06, NOV09), (NOV08, NOV09), (NOV30, DEC01)]
    )
    def test_each_was_written_after_its_session_and_before_the_next_opened(
        self, session: dt.date, governs: dt.date
    ) -> None:
        check_written(WRITTEN[session], session=session, governs=governs)


class TestTheHeader:
    @pytest.mark.parametrize("name", cas.REQUIRED)
    def test_each_column_read_must_be_there_by_name(self, name: str) -> None:
        def rename(rows: list[list[str]]) -> None:
            rows[0][rows[0].index(name)] = name + "X"

        with pytest.raises(MasterError, match=f"no {name} column"):
            parse_master(_edit(NOV30, rename), session=NOV30)

    def test_a_blank_or_repeated_name_is_refused(self) -> None:
        def blank(rows: list[list[str]]) -> None:
            rows[0][5] = ""

        def repeat(rows: list[list[str]]) -> None:
            rows[0][5] = rows[0][6]

        for change in (blank, repeat):
            with pytest.raises(MasterError, match="blank or repeated"):
                parse_master(_edit(NOV30, change), session=NOV30)

    def test_the_columns_are_read_by_name_wherever_they_are(self) -> None:
        """Field 24 meant something else until 3 Aug 2026: move the CAS column
        to the front of every row and the answer is the same."""

        def move(rows: list[list[str]]) -> None:
            at = rows[0].index(CAS_FLAG)
            for row in rows:
                row.insert(0, row.pop(at))

        moved = parse_master(_edit(NOV30, move), session=NOV30)
        assert dict(moved.flags) == dict(parse_master(_real(NOV30), session=NOV30).flags)


class TestTheRows:
    def test_a_row_of_another_width_is_refused(self) -> None:
        for change in (lambda rows: rows[7].pop(), lambda rows: rows[7].append("")):
            with pytest.raises(MasterError, match="line 8 has"):
                parse_master(_edit(NOV30, change), session=NOV30)

    @pytest.mark.parametrize("value", ["2", "", "Y", " 1", "01"])
    def test_a_flag_that_is_not_0_or_1_is_refused(self, value: str) -> None:
        def change(rows: list[list[str]]) -> None:
            rows[9][_col(CAS_FLAG)] = value

        with pytest.raises(MasterError, match=f"line 10: {CAS_FLAG}"):
            parse_master(_edit(NOV30, change), session=NOV30)

    @pytest.mark.parametrize("value", ["", "n", "D", "YES"])
    def test_a_deletion_flag_that_is_not_n_or_y_is_refused(self, value: str) -> None:
        def change(rows: list[list[str]]) -> None:
            rows[9][_col("DelFlg")] = value

        with pytest.raises(MasterError, match="line 10: DelFlg"):
            parse_master(_edit(NOV30, change), session=NOV30)

    def test_a_live_row_with_no_valid_symbol_is_refused(self) -> None:
        def change(rows: list[list[str]]) -> None:
            _first(rows, TckrSymb="20MICRONS", SctySrs="EQ")[_col("TckrSymb")] = "BAD:SYM"

        with pytest.raises(MasterError, match="is not a symbol"):
            parse_master(_edit(NOV30, change), session=NOV30)

    def test_a_deleted_row_is_not_held_to_it(self) -> None:
        """The control: the same bad symbol on a row NSE no longer lists."""

        def change(rows: list[list[str]]) -> None:
            _first(rows, DelFlg="Y")[_col("TckrSymb")] = "BAD:SYM"

        assert len(parse_master(_edit(NOV30, change), session=NOV30).eligible) == 218

    @pytest.mark.parametrize("series", ["E", "EQQ", "eq", "E-"])
    def test_a_live_row_with_no_valid_series_is_refused(self, series: str) -> None:
        def change(rows: list[list[str]]) -> None:
            _first(rows, TckrSymb="20MICRONS", SctySrs="EQ")[_col("SctySrs")] = series

        with pytest.raises(MasterError, match="is not a series"):
            parse_master(_edit(NOV30, change), session=NOV30)

    def test_two_live_rows_for_one_name_are_refused(self) -> None:
        def change(rows: list[list[str]]) -> None:
            rows.append(list(_first(rows, TckrSymb="RELIANCE", SctySrs="EQ")))

        with pytest.raises(MasterError, match="a second live row for RELIANCE"):
            parse_master(_edit(NOV30, change), session=NOV30)

    def test_a_second_row_nse_deleted_is_not_a_second_live_row(self) -> None:
        def change(rows: list[list[str]]) -> None:
            copy = list(_first(rows, TckrSymb="RELIANCE", SctySrs="EQ"))
            copy[_col("DelFlg")], copy[_col(CAS_FLAG)] = "Y", "0"
            rows.append(copy)

        assert parse_master(_edit(NOV30, change), session=NOV30).flags["RELIANCE"] is True

    def test_a_name_kite_would_give_two_securities_is_refused(self) -> None:
        """``X`` in BE and a symbol ``X-BE`` in EQ are both Kite's ``X-BE``."""

        def change(rows: list[list[str]]) -> None:
            twin = list(_first(rows, TckrSymb="20MICRONS", SctySrs="EQ"))
            twin[_col("TckrSymb")] = "20MICRONS-BE"
            rows.append(twin)

        with pytest.raises(MasterError, match="a second live row for 20MICRONS-BE"):
            parse_master(_edit(NOV30, change), session=NOV30)

    def test_blank_lines_at_the_end_carry_nothing(self) -> None:
        raw = _gz(_text(_real(NOV30)) + "\n\n\n")
        assert len(parse_master(raw, session=NOV30).eligible) == 218


class TestTheFloor:
    """A zeroed or lost column would give every stock the later deadline."""

    @staticmethod
    def _keeping(count: int) -> bytes:
        def change(rows: list[list[str]]) -> None:
            flagged = [r for r in rows[1:] if r[_col(CAS_FLAG)] == "1" and r[_col("DelFlg")] == "N"]
            for row in flagged[count:]:
                row[_col(CAS_FLAG)] = "0"

        return _edit(NOV30, change)

    def test_fewer_than_the_floor_is_refused(self) -> None:
        with pytest.raises(MasterError, match=f"flags {MIN_ELIGIBLE - 1} live securities"):
            parse_master(self._keeping(MIN_ELIGIBLE - 1), session=NOV30)

    def test_the_floor_itself_is_accepted(self) -> None:
        assert (
            len(parse_master(self._keeping(MIN_ELIGIBLE), session=NOV30).eligible) == MIN_ELIGIBLE
        )

    def test_a_flag_on_a_deleted_row_does_not_count(self) -> None:
        def change(rows: list[list[str]]) -> None:
            flagged = [r for r in rows[1:] if r[_col(CAS_FLAG)] == "1"]
            for row in flagged[: 218 - MIN_ELIGIBLE + 1]:
                row[_col("DelFlg")] = "Y"

        with pytest.raises(MasterError, match=f"flags {MIN_ELIGIBLE - 1} live"):
            parse_master(_edit(NOV30, change), session=NOV30)


class TestTheFileItself:
    def test_a_file_that_is_not_gzip_is_refused(self) -> None:
        with pytest.raises(MasterError, match="not an intact gzip"):
            parse_master(_text(_real(NOV30)).encode("utf-8"), session=NOV30)

    @pytest.mark.parametrize("cut", [1, 8, 100, 5000])
    def test_a_cut_off_download_is_refused(self, cut: int) -> None:
        with pytest.raises(MasterError, match="gzip"):
            parse_master(_real(NOV30)[:-cut], session=NOV30)

    def test_a_corrupted_body_is_refused_by_the_crc(self) -> None:
        raw = bytearray(_real(NOV30))
        raw[-8] ^= 0xFF  # the trailer's CRC-32
        with pytest.raises(MasterError, match="not an intact gzip"):
            parse_master(bytes(raw), session=NOV30)

    def test_data_after_the_stream_is_refused(self) -> None:
        with pytest.raises(MasterError, match="data after its gzip stream"):
            parse_master(_real(NOV30) + b"trailing", session=NOV30)

    def test_a_second_gzip_member_is_refused(self) -> None:
        with pytest.raises(MasterError, match="data after its gzip stream"):
            parse_master(_real(NOV30) + _gz("x\n"), session=NOV30)

    def test_an_oversized_file_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cas, "MAX_FILE_BYTES", len(_real(NOV30)) - 1)
        with pytest.raises(MasterError, match="exceeds"):
            parse_master(_real(NOV30), session=NOV30)

    def test_one_that_inflates_past_the_bound_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cas, "MAX_TEXT_BYTES", 10_000)
        with pytest.raises(MasterError, match="inflates to more than 10000"):
            parse_master(_real(NOV30), session=NOV30)

    def test_the_bound_itself_is_accepted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cas, "MAX_TEXT_BYTES", len(gzip.decompress(_real(NOV30))))
        assert len(parse_master(_real(NOV30), session=NOV30).eligible) == 218

    def test_a_file_that_is_not_utf8_is_refused(self) -> None:
        with pytest.raises(MasterError, match="not UTF-8"):
            parse_master(gzip.compress(b"TckrSymb\xff\n", mtime=0), session=NOV30)

    def test_an_empty_file_is_refused(self) -> None:
        with pytest.raises(MasterError, match="is empty"):
            parse_master(_gz("\n\n"), session=NOV30)

    def test_a_malformed_csv_is_refused_not_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken(text: str) -> list[list[str]]:
            raise MalformedCsvError("not well-formed CSV (unexpected end of data)")

        monkeypatch.setattr(cas, "csv_rows", broken)
        with pytest.raises(MasterError, match="not well-formed CSV"):
            parse_master(_real(NOV30), session=NOV30)

    def test_a_byte_order_mark_is_not_a_format_change(self) -> None:
        raw = _gz("﻿" + _text(_real(NOV30)))
        assert len(parse_master(raw, session=NOV30).eligible) == 218

    @pytest.mark.parametrize("separator", ["\N{LINE SEPARATOR}", "\x85", "\r"])
    def test_a_refusal_naming_the_file_stays_one_line(self, separator: str) -> None:
        def change(rows: list[list[str]]) -> None:
            rows[9][_col(CAS_FLAG)] = f"1{separator}forged"

        with pytest.raises(MasterError) as caught:
            parse_master(_edit(NOV30, change), session=NOV30)
        assert len(str(caught.value).splitlines()) == 1


_HEAD = ["TckrSymb", "SctySrs", "FinInstrmNm", "ElgbltyClsgAuctnSsn", "DelFlg"]


@settings(max_examples=40, deadline=None)
@given(data=st.data())
def test_any_master_nse_could_write_reads_back_exactly(data: st.DataObject) -> None:
    flagged = data.draw(st.integers(min_value=MIN_ELIGIBLE, max_value=MIN_ELIGIBLE + 40))
    others = data.draw(st.integers(min_value=0, max_value=40))
    flags = data.draw(st.permutations([True] * flagged + [False] * others))
    deleted = data.draw(st.integers(min_value=0, max_value=20))
    lines = [",".join(_HEAD)]
    expected: dict[str, bool] = {}
    for i, flag in enumerate(flags):
        name = f"S{i:04d}"
        lines.append(f"{name},EQ,{name} LTD,{int(flag)},N")
        expected[name] = flag
    lines += [f"D{i:04d},EQ,GONE,1,Y" for i in range(deleted)]
    master = parse_master(_gz("\n".join(lines) + "\n"), session=NOV30)
    assert dict(master.flags) == expected


class TestResolution:
    def _master(self) -> cas.SecurityMaster:
        return parse_master(_real(NOV30), session=NOV30)

    def test_each_instrument_the_master_lists_gets_its_own_flag(self) -> None:
        resolved = resolve_master(self._master(), instruments=KITE | {"NIFTY 50"})
        assert resolved.flags["RELIANCE"] is True
        assert resolved.flags["20MICRONS"] is False
        # Not in NSE's master: not written - unknown, refused, the earlier deadline.
        assert "NIFTY 50" not in resolved.flags
        assert set(resolved.flags) <= KITE
        assert resolved.unresolved == ()

    def test_a_listed_security_the_instrument_master_lacks_is_not_written(self) -> None:
        resolved = resolve_master(self._master(), instruments=KITE - {"20MICRONS"})
        assert "20MICRONS" not in resolved.flags

    def test_a_few_flagged_securities_the_instrument_master_lacks_are_named(self) -> None:
        resolved = resolve_master(self._master(), instruments=KITE - {"RELIANCE", "INFY"})
        assert resolved.unresolved == ("INFY", "RELIANCE")
        assert "RELIANCE" not in resolved.flags

    def test_too_many_is_refused(self) -> None:
        eligible = self._master().eligible
        known = int(cas.MIN_RESOLVED_SHARE * len(eligible))  # 196 of 218: under 90%
        with pytest.raises(MasterError, match=f"only {known} of the 218"):
            resolve_master(self._master(), instruments=KITE - set(eligible[known:]))

    def test_the_share_itself_is_accepted(self) -> None:
        eligible = self._master().eligible
        known = -(-9 * len(eligible) // 10)  # ceil(0.9 * 218) = 197
        resolved = resolve_master(self._master(), instruments=KITE - set(eligible[known:]))
        assert len(resolved.unresolved) == len(eligible) - known

    def test_exactly_the_share_is_accepted_and_one_fewer_refused(self) -> None:
        """At 150 flagged the share is a whole number, 135: the boundary itself."""
        master = parse_master(TestTheFloor._keeping(MIN_ELIGIBLE), session=NOV30)
        eligible = master.eligible
        resolved = resolve_master(master, instruments=KITE - set(eligible[135:]))
        assert len(resolved.unresolved) == 15
        with pytest.raises(MasterError, match="only 134 of the 150"):
            resolve_master(master, instruments=KITE - set(eligible[134:]))

    def test_an_empty_instrument_master_is_refused(self) -> None:
        with pytest.raises(MasterError, match="instrument master is empty"):
            resolve_master(self._master(), instruments=frozenset())


class TestThePublicationWindow:
    def test_written_inside_the_window_is_accepted(self) -> None:
        check_written(dt.datetime(2026, 11, 30, 20, 12, tzinfo=IST), session=NOV30, governs=DEC01)

    @pytest.mark.parametrize(
        "written",
        [
            dt.datetime(2026, 11, 30, 15, 34, tzinfo=IST),  # inside the closing auction
            dt.datetime(2026, 11, 30, 15, 35, tzinfo=IST),  # its last moment, not after it
            dt.datetime(2026, 12, 1, 9, 15, tzinfo=IST),  # T has opened
            dt.datetime(2026, 12, 1, 18, 0, tzinfo=IST),
        ],
    )
    def test_written_outside_it_is_refused(self, written: dt.datetime) -> None:
        with pytest.raises(MasterError, match="not the end-of-day file for 2026-12-01"):
            check_written(written, session=NOV30, governs=DEC01)

    def test_no_last_modified_is_refused(self) -> None:
        with pytest.raises(MasterError, match="no Last-Modified"):
            check_written(None, session=NOV30, governs=DEC01)

    @pytest.mark.parametrize(
        ("session", "ends"),
        [
            (JUL31, dt.time(15, 30)),  # before the closing auction
            (NOV30, dt.time(15, 35)),
            (dt.date(2026, 12, 7), dt.time(15, 40)),  # NSE's new schedule
        ],
    )
    def test_the_window_opens_at_that_days_own_last_moment(
        self, session: dt.date, ends: dt.time
    ) -> None:
        end = dt.datetime.combine(session, ends, tzinfo=IST)
        nxt = session + dt.timedelta(days=3)
        with pytest.raises(MasterError, match="IST: it is not the end-of-day file"):
            check_written(end, session=session, governs=nxt)
        check_written(end + dt.timedelta(seconds=1), session=session, governs=nxt)


class _Response:
    def __init__(self, body: bytes, *, status: int = 200, headers: Mapping[str, str] | None = None):
        self.status = status
        self.headers = dict(headers or {"Last-Modified": "Mon, 30 Nov 2026 14:42:03 GMT"})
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
        fetched = fetch_master(NOV30, opener=_serving(_Response(_real(NOV30)), seen))
        assert seen == [
            "https://nsearchives.nseindia.com/content/cm/NSE_CM_security_30112026.csv.gz"
        ]
        assert fetched.body == _real(NOV30)
        assert fetched.last_modified == WRITTEN[NOV30]

    def test_a_404_is_missing(self) -> None:
        error = urllib.error.HTTPError("u", 404, "Not Found", {}, None)  # type: ignore[arg-type]
        with pytest.raises(MasterMissingError, match="no security master for 2026-11-28"):
            fetch_master(dt.date(2026, 11, 28), opener=_serving(error))

    def test_another_http_error_is_refused_not_missing(self) -> None:
        error = urllib.error.HTTPError("u", 503, "Unavailable", {}, None)  # type: ignore[arg-type]
        with pytest.raises(MasterError, match="HTTP 503") as caught:
            fetch_master(NOV30, opener=_serving(error))
        assert not isinstance(caught.value, MasterMissingError)

    def test_a_status_that_is_not_200_is_refused(self) -> None:
        with pytest.raises(MasterError, match="HTTP 206"):
            fetch_master(NOV30, opener=_serving(_Response(b"x", status=206)))

    def test_an_oversized_response_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(cas, "MAX_FILE_BYTES", 100)
        with pytest.raises(MasterError, match="exceeds 100 bytes"):
            fetch_master(NOV30, opener=_serving(_Response(b"x" * 101)))

    def test_a_failure_to_connect_is_refused(self) -> None:
        with pytest.raises(MasterError, match=r"could not be fetched \(URLError\)"):
            fetch_master(NOV30, opener=_serving(urllib.error.URLError("no route")))

    def test_an_unreadable_last_modified_is_none(self) -> None:
        for value in ("", "yesterday", "Mon, 30 Nov 2026 14:42:03"):
            response = _Response(_real(NOV30), headers={"Last-Modified": value})
            assert fetch_master(NOV30, opener=_serving(response)).last_modified is None

    def test_the_real_opener_opens_nses_archive_and_nothing_else(self) -> None:
        import urllib.request

        with pytest.raises(MasterError, match="not https://nsearchives"):
            cas._open(urllib.request.Request("https://example.com/x.csv.gz"), 1.0)


class TestTheArchive:
    def test_paths_and_absences(self, tmp_path: Path) -> None:
        archive = MasterArchive(tmp_path)
        assert archive.path(NOV30) == tmp_path / "2026" / "NSE_CM_security_30112026.csv.gz"
        assert archive.read(NOV30) is None
        archive.write(NOV30, b"raw")
        assert archive.read(NOV30) == b"raw"
        assert not archive.is_absent(NOV07)
        archive.mark_absent(NOV07, at=AFTER)
        assert archive.is_absent(NOV07)
        assert archive.absent_path(NOV07).name == "NSE_CM_security_07112026.absent"


# ---------------------------------------------------------------------------
# The sync
# ---------------------------------------------------------------------------


class _Store:
    def __init__(self, previous: Mapping[str, bool] | None = None) -> None:
        self.instruments = KITE
        self.previous = dict(previous or {})
        self.written: dict[dt.date, dict[str, bool]] = {}
        self.compared: list[dt.date] = []

    async def active_symbols(self) -> frozenset[str]:
        return self.instruments

    async def classification(self, trade_date: dt.date) -> Mapping[str, bool]:
        self.compared.append(trade_date)
        return self.previous

    async def write(self, trade_date: dt.date, flags: Mapping[str, bool]) -> int:
        self.written[trade_date] = dict(flags)
        return len(flags)


def _serve(by_day: Mapping[dt.date, Fetched], asked: list[dt.date]) -> Callable[[dt.date], Fetched]:
    def fetch(day: dt.date) -> Fetched:
        asked.append(day)
        if day not in by_day:
            raise MasterMissingError(f"NSE has no security master for {day} (HTTP 404)")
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
) -> CasSync:
    return CasSync(
        calendar=calendar,
        archive=MasterArchive(tmp_path),
        store=store or _Store(),
        fetch=_serve(served, asked if asked is not None else []),
        offline=offline,
        sleep=_no_sleep,
        now=lambda: now,
    )


class TestOneTradeDate:
    async def test_t_reads_the_master_of_the_session_before(self, calendar, tmp_path) -> None:
        store, asked = _Store(), []
        result = await _sync(calendar, tmp_path, store=store, asked=asked).sync_day(DEC01)
        assert result.outcome is SyncOutcome.STORED, result.detail
        assert (result.master_session, result.source) == (NOV30, "network")
        assert asked == [NOV30]
        flags = store.written[DEC01]
        assert flags["RELIANCE"] is True and flags["20MICRONS"] is False
        assert result.cas == 218 and result.cas + result.non_cas == result.written == len(flags)
        assert MasterArchive(tmp_path).read(NOV30) == _real(NOV30)

    async def test_monday_after_the_go_live_mock_reads_its_saturday_master(
        self, calendar, tmp_path, caplog
    ) -> None:
        """2 Aug has none; 1 Aug, the go-live mock, has one (identical to
        31 Jul's) and it is the latest - so 3 Aug, the first CAS day, reads it."""
        store, asked = _Store(), []
        with caplog.at_level(logging.WARNING, logger="algotrader.premarket.cas"):
            result = await _sync(calendar, tmp_path, store=store, asked=asked).sync_day(AUG03)
        assert result.outcome is SyncOutcome.STORED, result.detail
        assert asked == [AUG02, AUG01]
        assert result.master_session == AUG01
        # 208 flagged; the renamed one is not in Kite's later list, so it is
        # named and left unknown - never written non-CAS.
        assert (result.cas, result.unresolved) == (207, (RENAMED,))
        assert RENAMED not in store.written[AUG03]
        assert MasterArchive(tmp_path).is_absent(AUG02)
        assert "a day the calendar has no session on" in caplog.text

    async def test_monday_after_muhurat_reads_the_muhurat_master(self, calendar, tmp_path) -> None:
        asked: list[dt.date] = []
        result = await _sync(calendar, tmp_path, asked=asked).sync_day(NOV09)
        assert result.outcome is SyncOutcome.STORED, result.detail
        assert asked == [NOV08]  # never Saturday's, never Friday's
        assert result.master_session == NOV08

    async def test_a_weekday_muhurat_is_read_as_a_closed_day_too(self, calendar, tmp_path) -> None:
        """2027's Muhurat is Friday 29 Oct, closed by the shipped holiday list and
        not by a weekend (E04-S07). Monday 1 Nov must read the master written
        after it, not Thursday's. Served here: 8 Nov 2026's real master, renamed."""
        thursday, friday = dt.date(2027, 10, 28), dt.date(2027, 10, 29)
        saturday, sunday, monday = (friday + dt.timedelta(days=n) for n in (1, 2, 3))
        served = {
            day: Fetched(_real(NOV08), dt.datetime(2027, 10, day.day, 14, 0, tzinfo=GMT))
            for day in (thursday, friday)
        }
        asked: list[dt.date] = []
        now = dt.datetime(2027, 11, 1, 6, 0, tzinfo=IST)
        sync = _sync(calendar, tmp_path, served=served, asked=asked, now=now)
        result = await sync.sync_day(monday)
        assert result.outcome is SyncOutcome.STORED, result.detail
        assert asked == [sunday, saturday, friday]
        assert result.master_session == friday

    async def test_a_closed_day_not_yet_over_is_not_an_absence(self, calendar, tmp_path) -> None:
        """At 23:00 IST on Sunday 2 Aug a 404 cannot say there was no session."""
        store = _Store()
        sunday_night = dt.datetime(2026, 8, 2, 23, 0, tzinfo=IST)
        sync = _sync(calendar, tmp_path, store=store, now=sunday_night)
        result = await sync.sync_day(AUG03)
        assert result.outcome is SyncOutcome.MISSING
        assert "that day is not over" in result.detail
        assert not MasterArchive(tmp_path).is_absent(AUG02)
        assert store.written == {}

    async def test_the_session_before_with_no_master_is_missing(self, calendar, tmp_path) -> None:
        store = _Store()
        served = {d: f for d, f in SERVED.items() if d != NOV30}
        result = await _sync(calendar, tmp_path, store=store, served=served).sync_day(DEC01)
        assert result.outcome is SyncOutcome.MISSING
        assert result.master_session == NOV30 and "HTTP 404" in result.detail
        assert store.written == {}

    async def test_a_master_written_too_late_is_refused_and_not_archived(
        self, calendar, tmp_path
    ) -> None:
        store = _Store()
        late = {NOV30: Fetched(_real(NOV30), dt.datetime(2026, 12, 1, 9, 30, tzinfo=IST))}
        result = await _sync(calendar, tmp_path, store=store, served=late).sync_day(DEC01)
        assert result.outcome is SyncOutcome.REFUSED
        assert "not the end-of-day file" in result.detail
        assert store.written == {} and MasterArchive(tmp_path).read(NOV30) is None

    async def test_a_bad_master_is_refused_and_writes_nothing(self, calendar, tmp_path) -> None:
        store = _Store()
        bad = {NOV30: Fetched(_real(JUL30), WRITTEN[NOV30])}
        result = await _sync(calendar, tmp_path, store=store, served=bad).sync_day(DEC01)
        assert result.outcome is SyncOutcome.REFUSED and "RETDEBT" in result.detail
        assert store.written == {} and MasterArchive(tmp_path).read(NOV30) is None

    async def test_a_master_in_the_archive_is_not_fetched(self, calendar, tmp_path) -> None:
        MasterArchive(tmp_path).write(NOV30, _real(NOV30))
        asked: list[dt.date] = []
        result = await _sync(calendar, tmp_path, asked=asked).sync_day(DEC01)
        assert result.outcome is SyncOutcome.STORED and result.source == "archive"
        assert asked == []

    async def test_a_day_with_no_session_fetches_nothing(self, calendar, tmp_path) -> None:
        asked: list[dt.date] = []
        result = await _sync(calendar, tmp_path, asked=asked).sync_day(NOV08)
        assert result.outcome is SyncOutcome.NOT_A_TRADING_DAY and asked == []

    async def test_before_the_closing_auction_nothing_is_classified(
        self, calendar, tmp_path
    ) -> None:
        asked: list[dt.date] = []
        result = await _sync(calendar, tmp_path, asked=asked).sync_day(JUL31)
        assert result.outcome is SyncOutcome.REFUSED
        assert f"began on {FIRST_CAS_DAY}" in result.detail and asked == []

    async def test_an_uncovered_year_raises(self, calendar, tmp_path) -> None:
        with pytest.raises(HolidayDataError, match="the loaded holiday list covers"):
            await _sync(calendar, tmp_path).sync_day(dt.date(2099, 1, 5))

    async def test_an_instrument_master_that_cannot_be_the_right_one_refuses(
        self, calendar, tmp_path
    ) -> None:
        store = _Store()
        store.instruments = frozenset({"RELIANCE"})
        result = await _sync(calendar, tmp_path, store=store).sync_day(DEC01)
        assert result.outcome is SyncOutcome.REFUSED and "only 1 of the 218" in result.detail
        assert store.written == {}


class TestOffline:
    async def test_the_session_before_not_archived_is_missing(self, calendar, tmp_path) -> None:
        asked: list[dt.date] = []
        result = await _sync(calendar, tmp_path, asked=asked, offline=True).sync_day(DEC01)
        assert result.outcome is SyncOutcome.MISSING and "offline run" in result.detail
        assert asked == []

    async def test_an_unrecorded_closed_day_is_missing(self, calendar, tmp_path) -> None:
        MasterArchive(tmp_path).write(JUL31, _real(AUG01))
        result = await _sync(calendar, tmp_path, offline=True).sync_day(AUG03)
        assert result.outcome is SyncOutcome.MISSING
        assert "does not record whether NSE wrote a master for 2026-08-02" in result.detail

    async def test_recorded_absences_lead_to_the_session_before(self, calendar, tmp_path) -> None:
        archive = MasterArchive(tmp_path)
        archive.mark_absent(AUG02, at=AFTER)
        archive.mark_absent(AUG01, at=AFTER)
        archive.write(JUL31, _real(AUG01))
        result = await _sync(calendar, tmp_path, offline=True).sync_day(AUG03)
        assert result.outcome is SyncOutcome.STORED
        assert (result.master_session, result.source) == (JUL31, "archive")

    async def test_an_online_run_then_an_offline_one_write_the_same(
        self, calendar, tmp_path
    ) -> None:
        online, offline = _Store(), _Store()
        await _sync(calendar, tmp_path, store=online).sync_day(AUG03)
        result = await _sync(calendar, tmp_path, store=offline, offline=True).sync_day(AUG03)
        assert result.outcome is SyncOutcome.STORED
        assert offline.written == online.written


class TestChanges:
    async def test_entries_and_exits_are_reported_and_warned(
        self, calendar, tmp_path, caplog
    ) -> None:
        previous = dict(
            resolve_master(parse_master(_real(AUG01), session=AUG01), instruments=KITE).flags
        )
        store = _Store(previous)
        with caplog.at_level(logging.WARNING, logger="algotrader.premarket.cas"):
            result = await _sync(calendar, tmp_path, store=store).sync_day(DEC01)
        assert store.compared == [NOV30]  # the previous trade date
        assert list(result.entered) == ENTERED
        # The renamed name has no live row on 30 Nov: unknown, so not "left".
        assert list(result.left) == [name for name in LEFT if name != RENAMED]
        assert "15 enter" in caplog.text and "4 leave" in caplog.text and "IREDA" in caplog.text

    async def test_the_first_classified_day_reports_no_change(
        self, calendar, tmp_path, caplog
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="algotrader.premarket.cas"):
            result = await _sync(calendar, tmp_path).sync_day(DEC01)
        assert result.entered == () and result.left == ()
        assert "scope changes" not in caplog.text

    def test_a_name_unknown_today_has_not_left(self) -> None:
        entered, left = cas._changes({"A": True, "B": True, "C": False}, {"A": True, "C": True})
        assert (entered, left) == (("C",), ())

    def test_a_name_never_classified_enters(self) -> None:
        assert cas._changes({"A": True}, {"A": True, "NEW": True}) == (("NEW",), ())

    def test_the_log_line_names_at_most_max_named(self) -> None:
        names = tuple(f"S{i}" for i in range(cas.MAX_NAMED + 5))
        shown = cas._named(names)
        assert shown.count(",") == cas.MAX_NAMED - 1 and shown.endswith("and 5 more")
        assert cas._named(("A", "B")) == "A, B"

    async def test_unresolved_flagged_securities_are_reported(
        self, calendar, tmp_path, caplog
    ) -> None:
        store = _Store()
        store.instruments = KITE - {"RELIANCE"}
        with caplog.at_level(logging.WARNING, logger="algotrader.premarket.cas"):
            result = await _sync(calendar, tmp_path, store=store).sync_day(DEC01)
        assert result.unresolved == ("RELIANCE",) and "RELIANCE" not in store.written[DEC01]
        assert "have no instrument and stay unknown: RELIANCE" in caplog.text


class TestPoliteness:
    def test_a_faster_client_is_refused(self, calendar, tmp_path) -> None:
        with pytest.raises(ValueError, match="public courtesy"):
            CasSync(
                calendar=calendar, archive=MasterArchive(tmp_path), store=_Store(), min_interval=0.5
            )

    async def test_requests_are_a_second_apart(self, calendar, tmp_path) -> None:
        waits: list[float] = []
        ticks = iter([100.0, 100.2, 100.2, 100.4])

        async def sleep(seconds: float) -> None:
            waits.append(seconds)

        sync = CasSync(
            calendar=calendar,
            archive=MasterArchive(tmp_path),
            store=_Store(),
            fetch=_serve(SERVED, []),
            clock=lambda: next(ticks),
            sleep=sleep,
            now=lambda: AFTER,
        )
        await sync.sync_day(AUG03)  # asks 2 Aug, then 1 Aug
        assert waits == [pytest.approx(0.8)]


class TestBackfill:
    async def test_every_session_in_the_range_and_a_report(
        self, calendar, tmp_path, caplog
    ) -> None:
        seen: list[dt.date] = []
        sync = _sync(calendar, tmp_path)
        with caplog.at_level(logging.ERROR, logger="algotrader.premarket.cas"):
            report = await sync.backfill(NOV30, DEC01, progress=lambda r: seen.append(r.trade_date))
        assert seen == [NOV30, DEC01]
        # 30 Nov reads 27 Nov's master, which is not served: missing, and logged.
        assert [r.outcome for r in report.results] == [SyncOutcome.MISSING, SyncOutcome.STORED]
        assert not report.ok and report.of(SyncOutcome.STORED)[0].trade_date == DEC01
        assert "nothing trades on it" in caplog.text

    async def test_a_clean_range_is_ok(self, calendar, tmp_path) -> None:
        report = await _sync(calendar, tmp_path).backfill(DEC01, DEC01)
        assert report.ok and len(report.results) == 1
