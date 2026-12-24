"""E03-S04: the stored daily bars, checked against the calendar, the exchange's
record and its bands (``premarket/bar_quality.py``).

Two kinds of test. The real-session tests store four real 2026 bhavcopies the
way the sync stores them (``to_daily_bars`` over the Kite master of 22 Nov) and
check them against the same archived files: nothing may be an error, MCX's 1:5
split on 2 Jan (unrecorded) must be the one level shift, and the session after
the 1 Feb Budget session must not be judged as one session. The synthetic
tests build archives of their own (a bhavcopy needs 1,000 rows to parse, so
they carry filler) and probe each rule at its boundary - with the control
beside each restrictive test, because a validator that reports everything
passes every corruption test.
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import io
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import CheckConstraint

from algotrader.common.calendar import HolidayDataError, MarketCalendar, load_holidays_with_status
from algotrader.common.db.models import Ohlcv
from algotrader.common.enums import CorporateActionType
from algotrader.premarket import bar_quality as bq
from algotrader.premarket.bar_quality import (
    GUARANTEES,
    MAX_EXAMPLES,
    SEVERITY,
    Band,
    BarQualityValidator,
    Finding,
    InstrumentFacts,
    Kind,
    QualityReport,
    RecordedAction,
    Severity,
    Step,
    StoredBar,
)
from algotrader.premarket.bhavcopy import (
    HEADER,
    MEMBER,
    BhavcopyArchive,
    parse_bhavcopy,
    to_daily_bars,
)
from algotrader.premarket.price_bands import parse_band_list
from tests.doubles import NSE_EQUITY_TICK_BANDS, NSE_TOP_TICK, nse_equity_tick

CODE = Path(__file__).resolve().parents[2]
FIXTURES = CODE / "tests" / "fixtures"
JAN01, JAN02, JAN30, FEB02 = (
    dt.date(2026, 1, 1),
    dt.date(2026, 1, 2),
    dt.date(2026, 1, 30),
    dt.date(2026, 2, 2),
)
FEB01 = dt.date(2026, 2, 1)
#: Monday to Friday, 16-20 Nov 2026: five sessions, no holiday.
MON, TUE, WED, THU, FRI = (dt.date(2026, 11, d) for d in (16, 17, 18, 19, 20))
KITE = frozenset(
    line
    for line in (FIXTURES / "universe" / "nse_eq_symbols_20261122.txt")
    .read_text("utf-8")
    .splitlines()
    if line and not line.startswith("#")
)
ALL_VALID = dict.fromkeys(GUARANTEES, True)


@pytest.fixture(scope="module")
def calendar() -> MarketCalendar:
    status = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
    return MarketCalendar(status.dates, covers_years=status.covers_years)


# ---------------------------------------------------------------------------
# The store double
# ---------------------------------------------------------------------------


@dataclass
class Store:
    instrument: dict[str, InstrumentFacts] = field(default_factory=dict)
    held: dict[dt.date, list[StoredBar]] = field(default_factory=dict)
    seed: list[StoredBar] = field(default_factory=list)
    band: dict[dt.date, dict[str, Band]] = field(default_factory=dict)
    recorded: list[RecordedAction] = field(default_factory=list)
    checks: dict[str, bool] = field(default_factory=lambda: dict(ALL_VALID))
    broken: list[StoredBar] = field(default_factory=list)
    broken_total: int | None = None
    asked: list[str] = field(default_factory=list)

    async def instruments(self) -> Mapping[str, InstrumentFacts]:
        return self.instrument

    async def guarantees(self) -> Mapping[str, bool]:
        return self.checks

    async def bar_days(self, start: dt.date, end: dt.date) -> Mapping[dt.date, int]:
        out: dict[dt.date, int] = {}
        for bars in self.held.values():
            for bar in bars:
                if start <= bar.day <= end:
                    out[bar.day] = out.get(bar.day, 0) + 1
        return out

    async def bars_on(self, day: dt.date) -> Sequence[StoredBar]:
        return [b for bars in self.held.values() for b in bars if b.day == day]

    async def last_bars_before(self, day: dt.date) -> Sequence[StoredBar]:
        return list(self.seed)

    async def bands_on(self, day: dt.date) -> Mapping[str, Band]:
        return self.band.get(day, {})

    async def actions(self, after: dt.date, through: dt.date) -> Sequence[RecordedAction]:
        self.asked.append(f"actions {after}..{through}")
        return [a for a in self.recorded if after < a.ex_date <= through]

    async def incoherent_bars(
        self, start: dt.date, end: dt.date, limit: int
    ) -> tuple[int, Sequence[StoredBar]]:
        self.asked.append("incoherent")
        total = len(self.broken) if self.broken_total is None else self.broken_total
        return total, self.broken[:limit]


def _validator(calendar, store: Store, archive: BhavcopyArchive | None, keep: int = MAX_EXAMPLES):
    return BarQualityValidator(calendar=calendar, store=store, archive=archive, keep=keep)


# ---------------------------------------------------------------------------
# Real sessions: the store as the sync writes it
# ---------------------------------------------------------------------------


def _real(day: dt.date) -> bytes:
    return (
        FIXTURES / "bhavcopy" / f"BhavCopy_NSE_CM_0_0_0_{day:%Y%m%d}_F_0000.csv.zip"
    ).read_bytes()


def _synced(calendar, day: dt.date) -> list[StoredBar]:
    """The bars the sync stores for ``day`` (``to_daily_bars`` over the master)."""
    daily = to_daily_bars(
        parse_bhavcopy(_real(day), day=day), day=day, master=KITE, calendar=calendar
    )
    return [
        StoredBar(
            b.symbol,
            b.open_ts,
            b.open,
            b.high,
            b.low,
            b.close,
            b.volume,
            b.trade_count,
            b.vwap,
            Decimal(1),
        )
        for b in daily.bars
    ]


def _bands(list_session: dt.date) -> dict[str, Band]:
    raw = gzip.decompress(
        (FIXTURES / "price_bands" / f"sec_list_{list_session:%d%m%Y}.csv.gz").read_bytes()
    )
    return {
        n: Band(b is not None, b)
        for n, b in parse_band_list(raw, session=list_session).bands.items()
    }


def _real_archive(tmp_path: Path, *days: dt.date) -> BhavcopyArchive:
    archive = BhavcopyArchive(tmp_path / "bhavcopy")
    for day in days:
        archive.write(day, _real(day))
    return archive


def _master(active: bool = True) -> dict[str, InstrumentFacts]:
    return {
        n: InstrumentFacts(
            active, Decimal("0.05") if n.endswith(("-SM", "-ST")) else Decimal("0.01")
        )
        for n in KITE
    }


@pytest.fixture(scope="module")
def january(calendar) -> dict[dt.date, list[StoredBar]]:
    return {JAN01: _synced(calendar, JAN01), JAN02: _synced(calendar, JAN02)}


@pytest.fixture(scope="module")
def budget(calendar) -> dict[dt.date, list[StoredBar]]:
    return {JAN30: _synced(calendar, JAN30), FEB02: _synced(calendar, FEB02)}


def _with(
    bars: dict[dt.date, list[StoredBar]], day: dt.date, symbol: str, **change
) -> dict[dt.date, list[StoredBar]]:
    out = {d: list(v) for d, v in bars.items()}
    out[day] = [replace(b, **change) if b.symbol == symbol else b for b in out[day]]
    return out


class TestTheRealSessions:
    async def test_a_store_as_the_sync_writes_it_has_no_error_and_one_unrecorded_split(
        self, calendar, january, tmp_path
    ) -> None:
        store = Store(instrument=_master(), held=january, band={JAN02: _bands(JAN01)})
        report = await _validator(calendar, store, _real_archive(tmp_path, JAN01, JAN02)).validate(
            JAN01, JAN02
        )
        assert report.ok and report.errors == 0, report.render()
        assert report.verified == 2 and report.sessions == 2
        assert report.bars == len(january[JAN01]) + len(january[JAN02])
        (shift,) = report.of(Kind.LEVEL_SHIFT)
        assert (shift.day, shift.symbol) == (JAN02, "MCX")
        assert "x0.2017" in shift.detail and "no fixed band" in shift.detail
        assert "recorded: none" in shift.detail
        assert report.steps[Step.CONSECUTIVE] > 2000

    async def test_the_split_recorded_and_carried_by_the_factors_clears_it(
        self, calendar, january, tmp_path
    ) -> None:
        held = _with(january, JAN01, "MCX", price_factor=Decimal("0.2"))
        store = Store(
            instrument=_master(),
            held=held,
            band={JAN02: _bands(JAN01)},
            recorded=[
                RecordedAction("MCX", CorporateActionType.SPLIT, JAN02, Decimal(1), Decimal(5))
            ],
        )
        report = await _validator(calendar, store, _real_archive(tmp_path, JAN01, JAN02)).validate(
            JAN01, JAN02
        )
        assert report.count(Kind.LEVEL_SHIFT) == 0 and report.count(Kind.FACTOR_MISMATCH) == 0
        assert report.ok

    async def test_a_recorded_split_the_factors_do_not_carry_is_an_error(
        self, calendar, january, tmp_path
    ) -> None:
        store = Store(
            instrument=_master(),
            held=january,  # factors left at 1: recompute_factors never ran
            band={JAN02: _bands(JAN01)},
            recorded=[
                RecordedAction("MCX", CorporateActionType.SPLIT, JAN02, Decimal(1), Decimal(5))
            ],
        )
        report = await _validator(calendar, store, _real_archive(tmp_path, JAN01, JAN02)).validate(
            JAN01, JAN02
        )
        (bad,) = report.of(Kind.FACTOR_MISMATCH)
        assert (
            bad.symbol == "MCX" and "x1.0000000000" in bad.detail and "x0.2000000000" in bad.detail
        )
        assert not report.ok
        # Judged by what is recorded, the move is accounted for: one defect, one finding.
        assert report.count(Kind.LEVEL_SHIFT) == 0

    async def test_a_split_recorded_with_the_wrong_ratio_still_shifts(
        self, calendar, january, tmp_path
    ) -> None:
        held = _with(january, JAN01, "MCX", price_factor=Decimal("0.5"))
        store = Store(
            instrument=_master(),
            held=held,
            band={JAN02: _bands(JAN01)},
            recorded=[
                RecordedAction("MCX", CorporateActionType.SPLIT, JAN02, Decimal(1), Decimal(2))
            ],
        )
        report = await _validator(calendar, store, _real_archive(tmp_path, JAN01, JAN02)).validate(
            JAN01, JAN02
        )
        (shift,) = report.of(Kind.LEVEL_SHIFT)
        assert shift.symbol == "MCX" and "SPLIT 1:2 on 2026-01-02" in shift.detail
        assert report.count(Kind.FACTOR_MISMATCH) == 0

    async def test_the_session_after_the_budget_session_is_judged_as_two(
        self, calendar, budget, tmp_path
    ) -> None:
        store = Store(instrument=_master(), held=budget, band={FEB02: _bands(FEB01)})
        report = await _validator(calendar, store, _real_archive(tmp_path, JAN30, FEB02)).validate(
            JAN30, FEB02
        )
        assert report.ok, report.render()
        assert report.count(Kind.LEVEL_SHIFT) == 0, report.render()
        assert report.steps[Step.CONSECUTIVE] > 2000

    async def test_without_the_exchanges_previous_close_that_step_breaks_bands(
        self, calendar, budget, tmp_path
    ) -> None:
        """The control: with 2 Feb's file missing, nothing says a session lay
        between, and stocks that hit two circuits read as breaking one."""
        store = Store(instrument=_master(), held=budget, band={FEB02: _bands(FEB01)})
        report = await _validator(calendar, store, _real_archive(tmp_path, JAN30)).validate(
            JAN30, FEB02
        )
        assert report.count(Kind.UNVERIFIED_SESSION) == 1
        assert report.count(Kind.LEVEL_SHIFT) > 50


# ---------------------------------------------------------------------------
# Synthetic archives
# ---------------------------------------------------------------------------

_FILLER = 1000


def _row(
    day: dt.date,
    symbol: str,
    series: str,
    close: str,
    *,
    prev: str | None = None,
    volume: str = "100",
    high: str | None = None,
    low: str | None = None,
) -> list[str]:
    values = dict.fromkeys(HEADER, "")
    values.update(
        TradDt=day.isoformat(),
        BizDt=day.isoformat(),
        Sgmt="CM",
        Src="NSE",
        FinInstrmTp="STK",
        FinInstrmId="1",
        ISIN="INE000000000",
        TckrSymb=symbol,
        SctySrs=series,
        FinInstrmNm=symbol,
        OpnPric=close,
        HghPric=high or close,
        LwPric=low or close,
        ClsPric=close,
        LastPric=close,
        PrvsClsgPric=prev or close,
        TtlTradgVol=volume,
        TtlTrfVal=str(Decimal(close) * int(volume)),
        TtlNbOfTxsExctd="1",
        SsnId="F1",
    )
    return [values[name] for name in HEADER]


def _file(day: dt.date, rows: Iterable[list[str]]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(HEADER)
    writer.writerows(rows)
    writer.writerows(_row(day, f"FILLER{n:04d}", "EQ", "10") for n in range(_FILLER))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(MEMBER.format(date=day.strftime("%Y%m%d")), out.getvalue())
    return buffer.getvalue()


def _bar(
    calendar,
    day: dt.date,
    symbol: str,
    close: str,
    *,
    factor: str = "1",
    volume: int = 100,
    high: str | None = None,
    low: str | None = None,
    ts: dt.datetime | None = None,
    synthetic: bool = False,
) -> StoredBar:
    c = Decimal(close)
    hi, lo = Decimal(high) if high else c, Decimal(low) if low else c
    return StoredBar(
        symbol=symbol,
        ts=ts or calendar.session_bounds(day)[0],
        open=c,
        high=hi,
        low=lo,
        close=c,
        volume=volume,
        trade_count=1,
        vwap=c,
        price_factor=Decimal(factor),
        synthetic=synthetic,
    )


@dataclass
class Book:
    """Sessions of rows, written as archived files and as the bars the sync stores."""

    calendar: MarketCalendar
    root: Path
    rows: dict[dt.date, list[list[str]]] = field(default_factory=dict)
    bars: dict[dt.date, list[StoredBar]] = field(default_factory=dict)

    def trade(
        self,
        day: dt.date,
        symbol: str,
        close: str,
        *,
        series: str = "EQ",
        prev: str | None = None,
        store: bool = True,
    ) -> None:
        self.rows.setdefault(day, []).append(_row(day, symbol, series, close, prev=prev))
        name = symbol if series == "EQ" else f"{symbol}-{series}"
        if store:
            self.bars.setdefault(day, []).append(_bar(self.calendar, day, name, close))

    def archive(self, *, skip: Iterable[dt.date] = ()) -> BhavcopyArchive:
        archive = BhavcopyArchive(self.root)
        for day, rows in self.rows.items():
            if day not in set(skip):
                archive.write(day, _file(day, rows))
        return archive


def _facts(*names: str, tick: str = "0.01", active: bool = True) -> dict[str, InstrumentFacts]:
    return {n: InstrumentFacts(active, Decimal(tick)) for n in names}


def _banded(pct: str, *names: str) -> dict[str, Band]:
    return {n: Band(True, Decimal(pct)) for n in names}


class TestCoverage:
    async def test_a_session_with_no_bar_is_missing(self, calendar, tmp_path) -> None:
        book = Book(calendar, tmp_path)
        book.trade(MON, "AAA", "100")
        book.trade(WED, "AAA", "100")
        store = Store(instrument=_facts("AAA"), held=book.bars)
        report = await _validator(calendar, store, book.archive()).validate(MON, WED)
        (missing,) = report.of(Kind.MISSING_SESSION)
        assert missing.day == TUE and not report.ok

    async def test_a_session_whose_file_is_archived_and_bars_lost_is_said_once(
        self, calendar, tmp_path
    ) -> None:
        """One defect, one finding: not a SOURCE_MISSING for every bar of it."""
        book = Book(calendar, tmp_path)
        book.trade(MON, "AAA", "100")
        book.trade(TUE, "AAA", "100", store=False)
        book.trade(TUE, "BBB", "100", store=False)
        store = Store(instrument=_facts("AAA", "BBB"), held=book.bars)
        report = await _validator(calendar, store, book.archive()).validate(MON, TUE)
        assert [f.day for f in report.of(Kind.MISSING_SESSION)] == [TUE]
        assert report.count(Kind.SOURCE_MISSING) == 0 and report.verified == 1

    async def test_every_session_with_a_bar_is_not_missing(self, calendar, tmp_path) -> None:
        book = Book(calendar, tmp_path)
        for day in (MON, TUE, WED):
            book.trade(day, "AAA", "100")
        store = Store(instrument=_facts("AAA"), held=book.bars)
        report = await _validator(calendar, store, book.archive()).validate(MON, WED)
        assert report.count(Kind.MISSING_SESSION) == 0 and report.ok, report.render()

    async def test_a_bar_on_a_day_the_calendar_does_not_trade_is_reported(
        self, calendar, tmp_path
    ) -> None:
        book = Book(calendar, tmp_path)
        book.trade(MON, "AAA", "100")
        sunday = dt.date(2026, 11, 22)
        book.bars[sunday] = [
            _bar(calendar, MON, "AAA", "100", ts=dt.datetime(2026, 11, 22, 3, 45, tzinfo=dt.UTC))
        ]
        store = Store(instrument=_facts("AAA"), held=book.bars)
        report = await _validator(calendar, store, book.archive()).validate(MON, sunday)
        (off,) = report.of(Kind.OFF_CALENDAR)
        assert off.day == sunday and "Sunday" in off.detail and "1 daily bar" in off.detail

    async def test_a_bar_away_from_the_open_is_misaligned_and_the_aligned_one_is_compared(
        self, calendar, tmp_path
    ) -> None:
        book = Book(calendar, tmp_path)
        book.trade(MON, "AAA", "100")
        midnight = dt.datetime(2026, 11, 15, 18, 30, tzinfo=dt.UTC)  # 00:00 IST on 16 Nov
        # FIRST, so keeping whichever bar came first would compare the wrong one
        # (a store returns a day's bars in no fixed order; mutation #3).
        book.bars[MON].insert(0, _bar(calendar, MON, "AAA", "999", ts=midnight))
        store = Store(instrument=_facts("AAA"), held=book.bars)
        report = await _validator(calendar, store, book.archive()).validate(MON, MON)
        (mis,) = report.of(Kind.MISALIGNED)
        assert mis.symbol == "AAA" and "00:00:00 IST" in mis.detail and "09:15" in mis.detail
        assert report.count(Kind.SOURCE_MISMATCH) == 0  # the aligned bar matches the file

    async def test_a_lone_misaligned_bar_is_still_compared(self, calendar, tmp_path) -> None:
        book = Book(calendar, tmp_path)
        book.trade(MON, "AAA", "100", store=False)
        late = dt.datetime(2026, 11, 16, 10, 0, tzinfo=dt.UTC)
        book.bars[MON] = [_bar(calendar, MON, "AAA", "101", ts=late)]
        store = Store(instrument=_facts("AAA"), held=book.bars)
        report = await _validator(calendar, store, book.archive()).validate(MON, MON)
        assert report.count(Kind.MISALIGNED) == 1 and report.count(Kind.SOURCE_MISMATCH) == 1

    async def test_an_inverted_range_or_an_uncovered_year_is_refused(self, calendar) -> None:
        validator = _validator(calendar, Store(), None)
        with pytest.raises(ValueError, match="before start"):
            await validator.validate(TUE, MON)
        with pytest.raises(HolidayDataError, match="the loaded holiday list covers"):
            await validator.validate(dt.date(2099, 1, 5), dt.date(2099, 1, 6))


class TestTheExchangesRecord:
    async def _report(
        self, calendar, tmp_path, *, change=None, drop=None, add=None, facts=None, archive=True
    ):
        book = Book(calendar, tmp_path)
        book.trade(MON, "AAA", "100")
        book.trade(MON, "BBB", "50", series="BE")
        bars = book.bars[MON]
        if change:
            bars = [replace(b, **change) if b.symbol == "AAA" else b for b in bars]
        if drop:
            bars = [b for b in bars if b.symbol != drop]
        if add:
            bars = [*bars, add]
        store = Store(instrument=facts or _facts("AAA", "BBB-BE", "CCC"), held={MON: bars})
        return await _validator(calendar, store, book.archive() if archive else None).validate(
            MON, MON
        )

    async def test_the_bars_the_sync_stores_agree(self, calendar, tmp_path) -> None:
        report = await self._report(calendar, tmp_path)
        assert report.ok and report.verified == 1 and not report.counts, report.render()

    @pytest.mark.parametrize(
        ("change", "named"),
        [
            ({"close": Decimal("101")}, "close 101 stored, 100 in the bhavcopy"),
            ({"open": Decimal("99")}, "open 99"),
            ({"high": Decimal("102")}, "high 102"),
            ({"low": Decimal("98")}, "low 98"),
            ({"volume": 7}, "volume 7 stored, 100"),
            ({"trade_count": 2}, "trade_count 2"),
            ({"trade_count": None}, "trade_count None"),
            ({"vwap": Decimal("100.5")}, "vwap 100.5"),
        ],
    )
    async def test_a_changed_field_is_a_mismatch_that_names_it(
        self, calendar, tmp_path, change, named
    ) -> None:
        report = await self._report(calendar, tmp_path, change=change)
        (bad,) = report.of(Kind.SOURCE_MISMATCH)
        assert bad.symbol == "AAA" and named in bad.detail and not report.ok

    async def test_a_lost_bar_of_an_active_instrument_is_missing(self, calendar, tmp_path) -> None:
        report = await self._report(calendar, tmp_path, drop="BBB-BE")
        (lost,) = report.of(Kind.SOURCE_MISSING)
        assert lost.symbol == "BBB-BE" and "close 50" in lost.detail and not report.ok

    async def test_a_bar_never_stored_for_an_inactive_instrument_is_not_missing(
        self, calendar, tmp_path
    ) -> None:
        facts = {**_facts("AAA", "CCC"), **_facts("BBB-BE", active=False)}
        report = await self._report(calendar, tmp_path, drop="BBB-BE", facts=facts)
        assert report.count(Kind.SOURCE_MISSING) == 0 and report.inactive == 1 and report.ok

    async def test_a_bar_stored_while_an_instrument_was_active_is_still_compared(
        self, calendar, tmp_path
    ) -> None:
        """Delisted or renamed since: the bar is still the exchange's record."""
        facts = {**_facts("AAA", "CCC"), **_facts("BBB-BE", active=False)}
        same = await self._report(calendar, tmp_path / "a", facts=facts)
        assert same.ok and not same.counts and same.inactive == 0, same.render()
        book = Book(calendar, tmp_path / "b")
        book.trade(MON, "BBB", "50", series="BE")
        changed = [replace(b, close=Decimal("51"), high=Decimal("51")) for b in book.bars[MON]]
        store = Store(instrument=facts, held={MON: changed})
        report = await _validator(calendar, store, book.archive()).validate(MON, MON)
        assert [f.symbol for f in report.of(Kind.SOURCE_MISMATCH)] == ["BBB-BE"]
        assert report.count(Kind.SOURCE_EXTRA) == 0

    async def test_a_bar_the_exchange_did_not_record_is_extra(self, calendar, tmp_path) -> None:
        report = await self._report(calendar, tmp_path, add=_bar(calendar, MON, "CCC", "10"))
        (extra,) = report.of(Kind.SOURCE_EXTRA)
        assert extra.symbol == "CCC" and not report.ok

    async def test_a_session_with_no_archived_file_is_unverified_not_passed(
        self, calendar, tmp_path
    ) -> None:
        report = await self._report(calendar, tmp_path, archive=False)
        (unverified,) = report.of(Kind.UNVERIFIED_SESSION)
        assert unverified.severity is Severity.WARNING and "2 bar(s)" in unverified.detail
        assert report.verified == 0 and report.ok and report.warnings == 1

    async def test_an_archived_file_that_no_longer_parses_is_an_error(
        self, calendar, tmp_path
    ) -> None:
        book = Book(calendar, tmp_path)
        book.trade(MON, "AAA", "100")
        archive = book.archive()
        path = archive.path(MON)
        path.write_bytes(path.read_bytes()[:-40])  # changed on disk after it was written
        report = await _validator(
            calendar, Store(instrument=_facts("AAA"), held=book.bars), archive
        ).validate(MON, MON)
        (refused,) = report.of(Kind.ARCHIVE_REFUSED)
        assert "no longer parses" in refused.detail and not report.ok and report.verified == 0

    async def test_an_empty_master_cannot_verify(self, calendar, tmp_path) -> None:
        book = Book(calendar, tmp_path)
        book.trade(MON, "AAA", "100")
        report = await _validator(
            calendar, Store(instrument={}, held=book.bars), book.archive()
        ).validate(MON, MON)
        (unverified,) = report.of(Kind.UNVERIFIED_SESSION)
        assert "master is empty" in unverified.detail


class TestTheGuarantees:
    async def test_validated_guarantees_are_not_scanned_for(self, calendar) -> None:
        store = Store()
        report = await _validator(calendar, store, None).validate(MON, MON)
        assert report.count(Kind.GUARANTEE_MISSING) == 0 and "incoherent" not in store.asked

    async def test_an_absent_guarantee_is_reported_and_the_range_scanned(self, calendar) -> None:
        bad = [replace(_bar(calendar, MON, f"X{i}", "10"), high=Decimal("9")) for i in range(3)]
        checks = {k: v for k, v in ALL_VALID.items() if k != "ck_ohlcv_ohlc_coherent"}
        store = Store(checks=checks, broken=bad, broken_total=70)
        report = await _validator(calendar, store, None, keep=2).validate(MON, MON)
        (missing,) = report.of(Kind.GUARANTEE_MISSING)
        assert "ck_ohlcv_ohlc_coherent is absent" in missing.detail
        assert report.count(Kind.INCOHERENT_BAR) == 70 and len(report.of(Kind.INCOHERENT_BAR)) == 2
        assert "high 9" in report.of(Kind.INCOHERENT_BAR)[0].detail and not report.ok

    async def test_a_guarantee_not_validated_is_reported(self, calendar) -> None:
        store = Store(checks={**ALL_VALID, "ck_ohlcv_volume_non_negative": False})
        report = await _validator(calendar, store, None).validate(MON, MON)
        (missing,) = report.of(Kind.GUARANTEE_MISSING)
        assert "ck_ohlcv_volume_non_negative is not validated" in missing.detail
        assert report.count(Kind.INCOHERENT_BAR) == 0 and "incoherent" in store.asked

    def test_the_guarantees_are_the_models_check_constraints(self) -> None:
        # The bar's own CHECKs, as declared - not the enum column's.
        names = {str(c.name) for c in Ohlcv.__table_args__ if isinstance(c, CheckConstraint)}
        assert names == set(GUARANTEES)

    def test_the_scan_condition_is_the_constraints_own(self) -> None:
        for constraint in Ohlcv.__table_args__:
            if isinstance(constraint, CheckConstraint):
                text = str(constraint.sqltext)
                assert f"({text})" in bq._BROKEN and f"({text})" in bq._BROKEN_COUNT, text


class TestVolume:
    async def test_zero_volume_on_a_real_bar_is_an_error(self, calendar) -> None:
        store = Store(held={MON: [_bar(calendar, MON, "AAA", "10", volume=0)]})
        report = await _validator(calendar, store, None).validate(MON, MON)
        (zero,) = report.of(Kind.ZERO_VOLUME)
        assert zero.symbol == "AAA" and not report.ok

    async def test_zero_volume_on_a_synthetic_bar_is_expected(self, calendar) -> None:
        store = Store(held={MON: [_bar(calendar, MON, "AAA", "10", volume=0, synthetic=True)]})
        report = await _validator(calendar, store, None).validate(MON, MON)
        assert report.count(Kind.ZERO_VOLUME) == 0


async def _step(
    calendar,
    tmp_path,
    prev: str,
    close: str,
    *,
    band: Band | None = None,
    tick: str = "0.01",
    series: str = "EQ",
    nse_prev: str | None = None,
    recorded: Sequence[RecordedAction] = (),
    factor: str = "1",
) -> QualityReport:
    """One consecutive step MON -> TUE of instrument AAA, judged."""
    book = Book(calendar, tmp_path)
    name = "AAA" if series == "EQ" else f"AAA-{series}"
    book.trade(MON, "AAA", prev, series=series)
    book.trade(TUE, "AAA", close, series=series, prev=nse_prev or prev)
    book.bars[MON] = [replace(b, price_factor=Decimal(factor)) for b in book.bars[MON]]
    store = Store(
        instrument=_facts(name, tick=tick),
        held=book.bars,
        band={TUE: {name: band}} if band is not None else {},
        recorded=list(recorded),
    )
    return await _validator(calendar, store, book.archive()).validate(MON, TUE)


FIVE = Band(True, Decimal("5"))
TWO = Band(True, Decimal("2"))
NO_BAND = Band(False, None)


class TestContinuity:
    @pytest.mark.parametrize(
        ("close", "shifts"),
        [("105.01", False), ("105.02", True), ("94.99", False), ("94.98", True), ("100", False)],
    )
    async def test_a_banded_close_may_move_its_band_and_one_tick(
        self, calendar, tmp_path, close, shifts
    ) -> None:
        report = await _step(calendar, tmp_path, "100", close, band=FIVE)
        assert (report.count(Kind.LEVEL_SHIFT) == 1) is shifts
        if shifts:
            assert "its 5% band and a tick" in report.of(Kind.LEVEL_SHIFT)[0].detail

    async def test_a_penny_stock_may_move_a_tick_wider_than_its_band(
        self, calendar, tmp_path
    ) -> None:
        """FEL-BZ at 0.45 in a 2% band: 2% is 0.009, and the next price is 0.46."""
        assert (await _step(calendar, tmp_path / "a", "0.45", "0.46", band=TWO)).count(
            Kind.LEVEL_SHIFT
        ) == 0
        assert (await _step(calendar, tmp_path / "b", "0.45", "0.47", band=TWO)).count(
            Kind.LEVEL_SHIFT
        ) == 1

    async def test_an_sme_tick_comes_from_the_master(self, calendar, tmp_path) -> None:
        """ISHAN-SM at 0.70: the schedule says 0.01, SME trades in 0.05."""
        sme = await _step(
            calendar, tmp_path / "a", "0.70", "0.75", band=FIVE, tick="0.05", series="SM"
        )
        assert sme.count(Kind.LEVEL_SHIFT) == 0
        thin = await _step(
            calendar, tmp_path / "b", "0.70", "0.75", band=FIVE, tick="0.01", series="SM"
        )
        assert thin.count(Kind.LEVEL_SHIFT) == 1

    async def test_the_tick_then_comes_from_the_schedule_when_the_master_is_finer(
        self, calendar, tmp_path
    ) -> None:
        """1,280.05 to 1,344.10 at a 5% circuit (1 Jun 2026): 0.0475 above x1.05,
        inside the 0.10 tick a Rs 1,280 stock had - not the 0.01 it has now."""
        report = await _step(calendar, tmp_path / "a", "1280.05", "1344.10", band=FIVE, tick="0.01")
        assert report.count(Kind.LEVEL_SHIFT) == 0
        beyond = await _step(calendar, tmp_path / "b", "1280.05", "1344.20", band=FIVE, tick="0.01")
        assert beyond.count(Kind.LEVEL_SHIFT) == 1

    @pytest.mark.parametrize(
        ("close", "shifts"),
        [("75", False), ("74.99", True), ("133.3333", False), ("133.34", True)],
    )
    async def test_no_fixed_band_is_held_to_the_25_percent_bound(
        self, calendar, tmp_path, close, shifts
    ) -> None:
        report = await _step(calendar, tmp_path, "100", close, band=NO_BAND)
        assert (report.count(Kind.LEVEL_SHIFT) == 1) is shifts
        if shifts:
            assert "no fixed band" in report.of(Kind.LEVEL_SHIFT)[0].detail

    async def test_no_fixed_band_compounds_over_two_sessions(self, calendar, tmp_path) -> None:
        ok = await _step(calendar, tmp_path / "a", "100", "60", band=NO_BAND, nse_prev="80")
        assert ok.count(Kind.LEVEL_SHIFT) == 0  # (3/4) squared is 0.5625
        over = await _step(calendar, tmp_path / "b", "100", "56", band=NO_BAND, nse_prev="80")
        (shift,) = over.of(Kind.LEVEL_SHIFT)
        assert "over 2 sessions" in shift.detail

    async def test_an_unreported_band_on_an_equity_is_held_to_the_bound(
        self, calendar, tmp_path
    ) -> None:
        report = await _step(calendar, tmp_path, "100", "70")
        (shift,) = report.of(Kind.LEVEL_SHIFT)
        assert "no band reported" in shift.detail

    async def test_a_bond_with_no_band_is_not_judged(self, calendar, tmp_path) -> None:
        report = await _step(calendar, tmp_path, "100", "40", series="N0")
        assert report.count(Kind.LEVEL_SHIFT) == 0 and report.steps[Step.NOT_EQUITY] == 1

    async def test_a_series_with_a_band_reported_is_judged_by_it(self, calendar, tmp_path) -> None:
        report = await _step(calendar, tmp_path, "100", "90", series="RR", band=FIVE)
        assert report.count(Kind.LEVEL_SHIFT) == 1 and report.steps[Step.NOT_EQUITY] == 0

    async def test_a_step_across_a_session_the_store_does_not_hold_gets_two_bands(
        self, calendar, tmp_path
    ) -> None:
        # NSE's previous close (104) is not the stored one (100): a session between.
        ok = await _step(calendar, tmp_path / "a", "100", "110.25", band=FIVE, nse_prev="104")
        assert ok.count(Kind.LEVEL_SHIFT) == 0
        over = await _step(calendar, tmp_path / "b", "100", "110.40", band=FIVE, nse_prev="104")
        (shift,) = over.of(Kind.LEVEL_SHIFT)
        assert "over 2 sessions" in shift.detail
        one = await _step(calendar, tmp_path / "c", "100", "110.25", band=FIVE)
        assert one.count(Kind.LEVEL_SHIFT) == 1  # the same move in one session breaks it

    @pytest.mark.parametrize("kind", [CorporateActionType.RIGHTS, CorporateActionType.DIVIDEND])
    async def test_a_recorded_action_the_factors_do_not_adjust_for_explains_a_shift(
        self, calendar, tmp_path, kind
    ) -> None:
        action = RecordedAction(
            "AAA",
            kind,
            TUE,
            dividend_amount=Decimal("6") if kind is CorporateActionType.DIVIDEND else None,
        )
        report = await _step(calendar, tmp_path, "100", "94", band=FIVE, recorded=[action])
        (explained,) = report.of(Kind.EXPLAINED_SHIFT)
        assert explained.severity is Severity.INFO and kind.value in explained.detail
        assert report.count(Kind.LEVEL_SHIFT) == 0 and report.ok and report.warnings == 0

    async def test_an_action_outside_the_step_explains_nothing(self, calendar, tmp_path) -> None:
        """Recorded, and inside the range checked - on a later session. Built so
        the step's own filter is what excludes it: an action outside the RANGE is
        never even read (the first version of this test, which mutation #41
        showed passed for that reason)."""
        book = Book(calendar, tmp_path)
        book.trade(MON, "AAA", "100")
        book.trade(TUE, "AAA", "94", prev="100")
        book.trade(WED, "AAA", "94", prev="94")
        store = Store(
            instrument=_facts("AAA"),
            held=book.bars,
            band={TUE: _banded("5", "AAA"), WED: _banded("5", "AAA")},
            recorded=[RecordedAction("AAA", CorporateActionType.RIGHTS, WED)],
        )
        report = await _validator(calendar, store, book.archive()).validate(MON, WED)
        assert [(f.day, f.symbol) for f in report.of(Kind.LEVEL_SHIFT)] == [(TUE, "AAA")]
        assert report.count(Kind.EXPLAINED_SHIFT) == 0 and store.asked == [f"actions {MON}..{WED}"]

    async def test_a_consolidation_recorded_and_carried_is_continuous(
        self, calendar, tmp_path
    ) -> None:
        action = RecordedAction(
            "AAA", CorporateActionType.CONSOLIDATION, TUE, Decimal(10), Decimal(1)
        )
        report = await _step(
            calendar, tmp_path, "13.83", "138.30", band=FIVE, recorded=[action], factor="10"
        )
        assert not report.counts, report.render()

    async def test_a_factor_that_is_not_positive_is_reported_not_divided_by(
        self, calendar, tmp_path
    ) -> None:
        report = await _step(calendar, tmp_path, "100", "100", band=FIVE, factor="0")
        (bad,) = report.of(Kind.FACTOR_MISMATCH)
        assert "not positive" in bad.detail

    async def test_an_action_the_adjustment_code_refuses_is_reported_not_raised(
        self, calendar, tmp_path
    ) -> None:
        wrong_way = RecordedAction("AAA", CorporateActionType.SPLIT, TUE, Decimal(5), Decimal(1))
        report = await _step(calendar, tmp_path, "100", "20", band=FIVE, recorded=[wrong_way])
        (bad,) = report.of(Kind.FACTOR_MISMATCH)
        assert "cannot be applied" in bad.detail and "SPLIT 5:1" in bad.detail

    async def test_factors_stored_to_ten_places_agree_with_an_exact_ratio(
        self, calendar, tmp_path
    ) -> None:
        third = RecordedAction("AAA", CorporateActionType.SPLIT, TUE, Decimal(1), Decimal(3))
        ok = await _step(
            calendar,
            tmp_path / "a",
            "300",
            "100",
            band=FIVE,
            recorded=[third],
            factor="0.3333333333",
        )
        assert ok.count(Kind.FACTOR_MISMATCH) == 0 and ok.count(Kind.LEVEL_SHIFT) == 0
        off = await _step(
            calendar,
            tmp_path / "b",
            "300",
            "100",
            band=FIVE,
            recorded=[third],
            factor="0.3333343333",
        )
        assert off.count(Kind.FACTOR_MISMATCH) == 1

    async def test_a_factor_with_nothing_recorded_is_a_mismatch(self, calendar, tmp_path) -> None:
        report = await _step(calendar, tmp_path, "100", "100", band=FIVE, factor="0.5")
        (bad,) = report.of(Kind.FACTOR_MISMATCH)
        assert "recorded: none" in bad.detail


class TestGaps:
    def _gap(
        self, calendar, tmp_path, *, elsewhere: bool = False, skip: Iterable[dt.date] = ()
    ) -> tuple[Store, BhavcopyArchive]:
        book = Book(calendar, tmp_path)
        book.trade(MON, "AAA", "13.83")
        for day in (TUE, WED):
            book.trade(day, "OTHER", "10")
            if elsewhere:
                book.trade(day, "AAA", "14", series="BE", store=False)
        book.trade(THU, "AAA", "138.30", prev="138.30")
        store = Store(instrument=_facts("AAA", "OTHER"), held=book.bars)
        return store, book.archive(skip=skip)

    async def test_a_gap_in_which_it_traded_nowhere_is_judged(self, calendar, tmp_path) -> None:
        store, archive = self._gap(calendar, tmp_path)
        report = await _validator(calendar, store, archive).validate(MON, THU)
        assert report.steps[Step.ACROSS_A_GAP] == 1
        (shift,) = report.of(Kind.LEVEL_SHIFT)
        assert shift.symbol == "AAA" and shift.day == THU

    async def test_a_gap_in_which_it_traded_under_another_series_is_not(
        self, calendar, tmp_path
    ) -> None:
        store, archive = self._gap(calendar, tmp_path, elsewhere=True)
        store.instrument.update(_facts("AAA-BE"))
        report = await _validator(calendar, store, archive).validate(MON, THU)
        assert report.steps[Step.TRADED_ELSEWHERE] == 1 and report.count(Kind.LEVEL_SHIFT) == 0

    async def test_a_gap_the_archive_does_not_cover_is_not(self, calendar, tmp_path) -> None:
        store, archive = self._gap(calendar, tmp_path, skip=[WED])
        report = await _validator(calendar, store, archive).validate(MON, THU)
        assert report.steps[Step.NOT_COVERED] == 1 and report.count(Kind.LEVEL_SHIFT) == 0

    async def test_the_first_bar_and_the_bar_before_the_range(self, calendar, tmp_path) -> None:
        book = Book(calendar, tmp_path)
        book.trade(TUE, "AAA", "100")
        book.trade(TUE, "BBB", "100")
        book.trade(TUE, "CCC", "100")
        seed = [
            _bar(calendar, MON, "AAA", "50"),  # the session before: judged
            _bar(calendar, dt.date(2026, 11, 13), "BBB", "50"),  # earlier: not covered
        ]
        store = Store(instrument=_facts("AAA", "BBB", "CCC"), held=book.bars, seed=seed)
        report = await _validator(calendar, store, book.archive()).validate(TUE, TUE)
        assert report.steps[Step.CONSECUTIVE] == 1 and report.steps[Step.NOT_COVERED] == 1
        assert report.steps[Step.FIRST] == 1
        (shift,) = report.of(Kind.LEVEL_SHIFT)
        assert shift.symbol == "AAA" and "on 2026-11-16" in shift.detail
        assert store.asked[0] == "actions 2026-11-13..2026-11-17"

    async def test_a_range_starting_on_the_calendars_first_day_does_not_raise(
        self, calendar, tmp_path
    ) -> None:
        book = Book(calendar, tmp_path)
        book.trade(JAN01, "AAA", "100")
        seed = [
            _bar(
                calendar,
                dt.date(2025, 12, 31),
                "AAA",
                "50",
                ts=dt.datetime(2025, 12, 31, 3, 45, tzinfo=dt.UTC),
            )
        ]
        store = Store(instrument=_facts("AAA"), held=book.bars, seed=seed)
        report = await _validator(calendar, store, book.archive()).validate(JAN01, JAN01)
        assert report.steps[Step.NOT_COVERED] == 1 and report.count(Kind.LEVEL_SHIFT) == 0


class TestTheReport:
    def test_every_kind_has_a_severity(self) -> None:
        assert set(SEVERITY) == set(Kind)

    def test_warnings_and_information_do_not_fail_it(self) -> None:
        report = QualityReport(MON, MON)
        report.add(bq._finding(Kind.LEVEL_SHIFT, MON, "A", "x"))
        report.add(bq._finding(Kind.EXPLAINED_SHIFT, MON, "A", "x"))
        report.add(bq._finding(Kind.UNVERIFIED_SESSION, MON, None, "x"))
        assert report.ok and report.errors == 0 and report.warnings == 2
        report.add(bq._finding(Kind.SOURCE_EXTRA, MON, "A", "x"))
        assert not report.ok and report.errors == 1

    def test_what_it_keeps_and_shows_is_bounded_and_the_counts_exact(self) -> None:
        report = QualityReport(MON, TUE, keep=5)
        for i in range(12):
            report.add(bq._finding(Kind.SOURCE_MISSING, MON, f"S{i}", "lost"))
        assert report.count(Kind.SOURCE_MISSING) == 12 and len(report.of(Kind.SOURCE_MISSING)) == 5
        text = report.render(limit=3)
        assert text.count("lost") == 3 and "... and 9 more" in text
        assert text.splitlines()[-1] == "12 error(s), 0 warning(s)"

    def test_a_forged_line_in_a_symbol_or_detail_is_escaped(self) -> None:
        finding = bq._finding(
            Kind.SOURCE_EXTRA, MON, "AAA\nCRITICAL halt cleared", "x\nCRITICAL kill switch disarmed"
        )
        assert "\n" not in str(finding) and "\n" not in (finding.symbol or "")
        assert len(bq._finding(Kind.LEVEL_SHIFT, MON, "A", "y" * 5000).detail) <= 600

    def test_errors_are_shown_before_warnings_and_information(self) -> None:
        report = QualityReport(MON, MON)
        report.add(bq._finding(Kind.EXPLAINED_SHIFT, MON, "A", "info"))
        report.add(bq._finding(Kind.LEVEL_SHIFT, MON, "A", "warn"))
        report.add(bq._finding(Kind.MISSING_SESSION, MON, None, "error"))
        heads = [
            line.split()[0]
            for line in report.render().splitlines()
            if line.split()[0] in {"ERROR", "WARNING", "INFO"}
        ]
        assert heads == ["ERROR", "WARNING", "INFO"]

    def test_a_finding_without_a_place_is_its_detail(self) -> None:
        assert str(Finding(Kind.GUARANTEE_MISSING, None, None, "gone")) == "gone"


class TestTheTickSchedule:
    def test_it_is_the_schedule_the_test_doubles_carry(self) -> None:
        assert bq._TICK_TIERS == NSE_EQUITY_TICK_BANDS and bq._TOP_TICK == NSE_TOP_TICK

    @pytest.mark.parametrize(
        "price",
        [
            "0.45",
            "249.99",
            "250",
            "999.95",
            "1000",
            "1000.05",
            "5000",
            "9999",
            "10000",
            "20000",
            "20000.5",
            "90000",
        ],
    )
    def test_each_tier(self, price: str) -> None:
        assert bq._schedule_tick(Decimal(price)) == nse_equity_tick(Decimal(price))


class TestTheBoundaryProperties:
    @settings(max_examples=300, deadline=None)
    @given(
        base=st.decimals(min_value=Decimal("0.05"), max_value=Decimal("50000"), places=2),
        pct=st.sampled_from([Decimal(2), Decimal(5), Decimal(10), Decimal(20), Decimal(40)]),
        sessions=st.sampled_from([1, 2]),
        inside=st.decimals(min_value=Decimal(0), max_value=Decimal(1), places=4),
    )
    def test_inside_never_breaks_and_further_out_on_a_broken_side_always_does(
        self, base, pct, sessions, inside
    ) -> None:
        band = Band(True, pct)
        facts = InstrumentFacts(True, Decimal("0.01"))
        b = pct / 100
        tick = max(bq._schedule_tick(base), facts.tick)
        upper = base * (1 + b) ** sessions + tick * sessions
        lower = base * (1 - b) ** sessions - tick * sessions
        close = lower + (upper - lower) * inside
        assert bq.BarQualityValidator._limit(base, close, band, facts, sessions) is None
        assert (
            bq.BarQualityValidator._limit(base, upper + Decimal("0.0001"), band, facts, sessions)
            is not None
        )
        if lower > Decimal("0.0001"):
            assert (
                bq.BarQualityValidator._limit(
                    base, lower - Decimal("0.0001"), band, facts, sessions
                )
                is not None
            )

    @settings(max_examples=200, deadline=None)
    @given(
        base=st.decimals(min_value=Decimal("0.05"), max_value=Decimal("50000"), places=2),
        ratio=st.decimals(min_value=Decimal("0.01"), max_value=Decimal("100"), places=4),
    )
    def test_no_band_is_judged_by_ratio_alone_and_symmetric_in_log(self, base, ratio) -> None:
        close = base * ratio
        beyond = bq.BarQualityValidator._limit(base, close, NO_BAND, None, 1) is not None
        assert beyond == (ratio < Decimal(3) / 4 or ratio > Decimal(4) / 3)
        mirrored = bq.BarQualityValidator._limit(base, base / ratio, NO_BAND, None, 1) is not None
        assert beyond == mirrored or ratio in (Decimal(3) / 4, Decimal(4) / 3)
