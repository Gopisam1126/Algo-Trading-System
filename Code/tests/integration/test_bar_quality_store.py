"""E03-S04 against the real schema: the stored daily bars read back and checked.

The unit tests prove the rules on a store double. This proves the seams: the
queries ``RepositoryQualityStore`` runs (an IST day of ``ohlcv``, each
instrument's previous bar, the day's bands from E04-S04, the recorded actions,
the catalogue's CHECK constraints); the store the bhavcopy loader writes
(E03-S01) agreeing with the archive it came from; a split recorded through
``CorporateActionRepository`` and its real ``recompute_factors`` carried
exactly as the validator expects (both derive a ratio with ``factors_for``);
each deliberate corruption of a stored row reported by the next run - the
story's acceptance criterion as written; a guarantee dropped from the catalogue
noticed, and the bar it let in found; and the command, as an operator runs it,
under the services' login.

The rows this writes are committed (the stores open their own transactions, as
production does), so the fixtures remove what they added, at both ends
(QA-E15-28).
"""

from __future__ import annotations

import datetime as dt
import gzip
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from algotrader.common.calendar import MarketCalendar, load_holidays_with_status
from algotrader.common.db import engine as db_engine
from algotrader.common.db.corporate_actions import CorporateActionRepository
from algotrader.common.db.repositories import DailyStatusRepository, InstrumentRepository
from algotrader.premarket.bar_quality import (
    GUARANTEES,
    BarQualityValidator,
    Kind,
    QualityReport,
    RepositoryQualityStore,
    Step,
)
from algotrader.premarket.bhavcopy import (
    BhavcopyArchive,
    BhavcopyLoader,
    DayOutcome,
    RepositoryBarStore,
    parse_bhavcopy,
)
from algotrader.premarket.price_bands import parse_band_list

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
FIXTURES = CODE / "tests" / "fixtures"
JAN01, JAN02 = dt.date(2026, 1, 1), dt.date(2026, 1, 2)
SUNDAY = dt.date(2026, 1, 4)
OPEN = {
    JAN01: dt.datetime(2026, 1, 1, 3, 45, tzinfo=dt.UTC),
    JAN02: dt.datetime(2026, 1, 2, 3, 45, tzinfo=dt.UTC),
}
ZIPS = {
    day: (FIXTURES / "bhavcopy" / f"BhavCopy_NSE_CM_0_0_0_{day:%Y%m%d}_F_0000.csv.zip").read_bytes()
    for day in (JAN01, JAN02)
}
KITE = {
    line
    for line in (FIXTURES / "universe" / "nse_eq_symbols_20261122.txt")
    .read_text("utf-8")
    .splitlines()
    if line and not line.startswith("#")
}
#: An instrument the master holds and neither file lists: the extra bar's owner.
EXTRA = "ZZQUALITYTEST"
SYMBOLS = sorted(
    ({r.tradingsymbol for day, raw in ZIPS.items() for r in parse_bhavcopy(raw, day=day)} & KITE)
    | {EXTRA}
)
#: A stock that trades both days, in a fixed band - the one each test corrupts.
VICTIM = "20MICRONS"


def _owner(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _wipe(url: str, before: set[str]) -> None:
    with psycopg.connect(_owner(url), autocommit=True) as conn:
        ids = [
            r[0]
            for r in conn.execute(
                "SELECT id FROM instruments WHERE tradingsymbol = ANY(%s)", (SYMBOLS,)
            ).fetchall()
        ]
        conn.execute("DELETE FROM ohlcv WHERE symbol_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM corporate_action WHERE symbol_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM instrument_daily_status WHERE symbol_id = ANY(%s)", (ids,))
        added = [s for s in SYMBOLS if s not in before]
        conn.execute("DELETE FROM instruments WHERE tradingsymbol = ANY(%s)", (added,))


def _seed(url: str) -> set[str]:
    with psycopg.connect(_owner(url)) as conn:
        before = {r[0] for r in conn.execute("SELECT tradingsymbol FROM instruments").fetchall()}
    _wipe(url, before)
    with psycopg.connect(_owner(url), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO instruments "
                "(tradingsymbol, exchange, broker_token, tick_size, lot_size) "
                "VALUES (%s, 'NSE', %s, %s, 1) "
                "ON CONFLICT (exchange, tradingsymbol) DO NOTHING",
                [
                    (s, f"bq-{i}", "0.05" if s.endswith(("-SM", "-ST")) else "0.01")
                    for i, s in enumerate(SYMBOLS)
                ],
            )
    return before


def _sql(url: str, statement: str, *params: object) -> None:
    with psycopg.connect(_owner(url), autocommit=True) as conn:
        conn.execute(statement, params)  # type: ignore[arg-type]


@pytest.fixture
def calendar() -> MarketCalendar:
    status = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
    return MarketCalendar(status.dates, covers_years=status.covers_years)


@pytest.fixture
def seeded(migrated_database: str) -> Iterator[str]:
    before = _seed(migrated_database)
    yield migrated_database
    _wipe(migrated_database, before)


@pytest.fixture
async def factory(seeded: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = db_engine.create_engine_from_url(seeded)
    yield db_engine.create_session_factory(engine)
    await engine.dispose()


@pytest.fixture
async def loaded(calendar, factory, tmp_path) -> Path:
    """Both sessions stored by the real loader, from the archive only."""
    archive = BhavcopyArchive(tmp_path / "bhavcopy")
    for day, raw in ZIPS.items():
        archive.write(day, raw)

    def no_network(day: dt.date) -> bytes:
        raise AssertionError(f"the network was asked for {day}")

    loader = BhavcopyLoader(
        calendar=calendar, archive=archive, store=RepositoryBarStore(factory), fetch=no_network
    )
    report = await loader.backfill(JAN01, JAN02)
    assert [r.outcome for r in report.results] == [DayOutcome.STORED, DayOutcome.STORED]
    return tmp_path / "bhavcopy"


async def _validate(factory, calendar, archive: Path, end: dt.date = JAN02) -> QualityReport:
    validator = BarQualityValidator(
        calendar=calendar, store=RepositoryQualityStore(factory), archive=BhavcopyArchive(archive)
    )
    return await validator.validate(JAN01, end)


async def _symbol_id(factory, symbol: str) -> int:
    async with factory() as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        return await instruments.symbol_id(symbol)


class TestTheStoreTheLoaderWrites:
    async def test_it_agrees_with_its_archive_and_shows_the_unrecorded_split(
        self, calendar, factory, loaded
    ) -> None:
        report = await _validate(factory, calendar, loaded)
        assert report.ok, report.render()
        assert report.verified == 2 and report.sessions == 2
        (shift,) = report.of(Kind.LEVEL_SHIFT)
        assert (shift.day, shift.symbol) == (JAN02, "MCX") and "no band reported" in shift.detail
        assert report.steps[Step.CONSECUTIVE] > 2000

    async def test_a_split_recorded_through_the_repository_clears_it(
        self, calendar, factory, loaded
    ) -> None:
        mcx = await _symbol_id(factory, "MCX")
        async with factory() as session:
            actions = CorporateActionRepository(session)
            await actions.upsert(
                [
                    {
                        "symbol_id": mcx,
                        "action_type": "SPLIT",
                        "ex_date": JAN02,
                        "ratio_from": Decimal(1),
                        "ratio_to": Decimal(5),
                        "source": "test",
                    }
                ]
            )
            assert await actions.recompute_factors(mcx) > 0
            await session.commit()
        report = await _validate(factory, calendar, loaded)
        assert report.count(Kind.LEVEL_SHIFT) == 0 and report.count(Kind.FACTOR_MISMATCH) == 0
        assert report.ok, report.render()

    async def test_the_days_bands_are_read_from_the_status_table(
        self, calendar, factory, loaded
    ) -> None:
        raw = gzip.decompress((FIXTURES / "price_bands" / "sec_list_01012026.csv.gz").read_bytes())
        bands = parse_band_list(raw, session=JAN01).bands
        async with factory() as session:
            instruments = InstrumentRepository(session)
            await instruments.refresh_cache()
            rows = [
                {
                    "symbol_id": await instruments.symbol_id(name),
                    "trade_date": JAN02,
                    "has_circuit_band": band is not None,
                    "circuit_band_pct": band,
                }
                for name, band in bands.items()
                if name in SYMBOLS
            ]
            await DailyStatusRepository(session, instruments).upsert(rows)
            await session.commit()
        report = await _validate(factory, calendar, loaded)
        (shift,) = report.of(Kind.LEVEL_SHIFT)
        assert shift.symbol == "MCX" and "no fixed band" in shift.detail

    async def test_a_range_is_judged_from_each_instruments_latest_bar_before_it(
        self, seeded, calendar, factory, loaded
    ) -> None:
        # An older bar too: the step from 2 Jan is to 1 Jan's, not to this one.
        _sql(
            seeded,
            "INSERT INTO ohlcv (symbol_id, timeframe, ts, open, high, low, close, volume) "
            "SELECT id, '1d', %s, 9000, 9000, 9000, 9000, 5 FROM instruments "
            "WHERE tradingsymbol = 'MCX'",
            dt.datetime(2025, 12, 31, 3, 45, tzinfo=dt.UTC),
        )
        validator = BarQualityValidator(
            calendar=calendar,
            store=RepositoryQualityStore(factory),
            archive=BhavcopyArchive(loaded),
        )
        report = await validator.validate(JAN02, JAN02)
        (shift,) = report.of(Kind.LEVEL_SHIFT)
        assert shift.symbol == "MCX" and "on 2026-01-01" in shift.detail
        assert report.steps[Step.CONSECUTIVE] > 2000

    async def test_every_guarantee_is_in_force(self, factory) -> None:
        present = await RepositoryQualityStore(factory).guarantees()
        assert all(present.get(name) is True for name in GUARANTEES), present
        total, bars = await RepositoryQualityStore(factory).incoherent_bars(JAN01, JAN02, 5)
        assert (total, list(bars)) == (0, [])


class TestEachCorruptionOfAStoredRowIsReported:
    """The acceptance criterion: a deliberately corrupted row is reported by the
    next validation run - each way a row can be corrupted, in the real table."""

    async def test_a_changed_close(self, seeded, calendar, factory, loaded) -> None:
        # The high moves with it, or the database refuses the change outright.
        _sql(
            seeded,
            "UPDATE ohlcv SET high = high + 0.05, close = high + 0.05 WHERE ts = %s "
            "AND symbol_id = (SELECT id FROM instruments WHERE tradingsymbol = %s)",
            OPEN[JAN02],
            VICTIM,
        )
        report = await _validate(factory, calendar, loaded)
        (bad,) = report.of(Kind.SOURCE_MISMATCH)
        assert bad.symbol == VICTIM and "close " in bad.detail and not report.ok

    async def test_a_zeroed_volume(self, seeded, calendar, factory, loaded) -> None:
        _sql(
            seeded,
            "UPDATE ohlcv SET volume = 0 WHERE ts = %s AND symbol_id = "
            "(SELECT id FROM instruments WHERE tradingsymbol = %s)",
            OPEN[JAN02],
            VICTIM,
        )
        report = await _validate(factory, calendar, loaded)
        assert [f.symbol for f in report.of(Kind.ZERO_VOLUME)] == [VICTIM]
        assert [f.symbol for f in report.of(Kind.SOURCE_MISMATCH)] == [VICTIM]

    async def test_a_deleted_bar(self, seeded, calendar, factory, loaded) -> None:
        _sql(
            seeded,
            "DELETE FROM ohlcv WHERE ts = %s AND symbol_id = "
            "(SELECT id FROM instruments WHERE tradingsymbol = %s)",
            OPEN[JAN01],
            VICTIM,
        )
        report = await _validate(factory, calendar, loaded)
        (lost,) = report.of(Kind.SOURCE_MISSING)
        assert (lost.day, lost.symbol) == (JAN01, VICTIM) and not report.ok

    async def test_a_moved_timestamp(self, seeded, calendar, factory, loaded) -> None:
        midnight = dt.datetime(2026, 1, 1, 18, 30, tzinfo=dt.UTC)  # 00:00 IST on 2 Jan
        _sql(
            seeded,
            "UPDATE ohlcv SET ts = %s WHERE ts = %s AND symbol_id = "
            "(SELECT id FROM instruments WHERE tradingsymbol = %s)",
            midnight,
            OPEN[JAN02],
            VICTIM,
        )
        report = await _validate(factory, calendar, loaded)
        (moved,) = report.of(Kind.MISALIGNED)
        assert (moved.day, moved.symbol) == (JAN02, VICTIM) and "00:00:00 IST" in moved.detail

    async def test_an_inserted_bar(self, seeded, calendar, factory, loaded) -> None:
        _sql(
            seeded,
            "INSERT INTO ohlcv (symbol_id, timeframe, ts, open, high, low, close, volume) "
            "SELECT id, '1d', %s, 10, 10, 10, 10, 5 FROM instruments WHERE tradingsymbol = %s",
            OPEN[JAN02],
            EXTRA,
        )
        report = await _validate(factory, calendar, loaded)
        (extra,) = report.of(Kind.SOURCE_EXTRA)
        assert (extra.day, extra.symbol) == (JAN02, EXTRA)

    async def test_a_bar_on_a_sunday(self, seeded, calendar, factory, loaded) -> None:
        _sql(
            seeded,
            "INSERT INTO ohlcv (symbol_id, timeframe, ts, open, high, low, close, volume) "
            "SELECT id, '1d', %s, 10, 10, 10, 10, 5 FROM instruments WHERE tradingsymbol = %s",
            dt.datetime(2026, 1, 4, 3, 45, tzinfo=dt.UTC),
            EXTRA,
        )
        report = await _validate(factory, calendar, loaded, end=SUNDAY)
        (off,) = report.of(Kind.OFF_CALENDAR)
        assert off.day == SUNDAY and "Sunday" in off.detail

    async def test_a_factor_nothing_recorded_explains(
        self, seeded, calendar, factory, loaded
    ) -> None:
        _sql(
            seeded,
            "UPDATE ohlcv SET price_adj_factor = 0.5 WHERE ts = %s AND symbol_id = "
            "(SELECT id FROM instruments WHERE tradingsymbol = %s)",
            OPEN[JAN01],
            VICTIM,
        )
        report = await _validate(factory, calendar, loaded)
        (bad,) = report.of(Kind.FACTOR_MISMATCH)
        assert bad.symbol == VICTIM and "recorded: none" in bad.detail and not report.ok

    async def test_a_lost_session(self, seeded, calendar, factory, loaded) -> None:
        _sql(
            seeded,
            "DELETE FROM ohlcv WHERE timeframe = '1d' AND ts = %s AND symbol_id IN "
            "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
            OPEN[JAN02],
            SYMBOLS,
        )
        report = await _validate(factory, calendar, loaded)
        (missing,) = report.of(Kind.MISSING_SESSION)
        assert missing.day == JAN02 and not report.ok


class TestAGuaranteeThatIsGone:
    """All inside ONE transaction that is rolled back, the validator's sessions
    bound to its connection as savepoints. Never committed, because it cannot
    be undone: on a hypertable with compression enabled TimescaleDB drops a
    CHECK and refuses to add one ("operation not supported on hypertables that
    have compression enabled") - found when the first version of this test
    restored the constraint in a ``finally`` and could not."""

    async def test_it_is_noticed_and_the_bar_it_let_in_is_found(
        self, seeded, calendar, factory, loaded
    ) -> None:
        engine = db_engine.create_engine_from_url(seeded)
        try:
            async with engine.connect() as conn:
                transaction = await conn.begin()
                try:
                    await conn.execute(
                        text("ALTER TABLE ohlcv DROP CONSTRAINT ck_ohlcv_ohlc_coherent")
                    )
                    await conn.execute(
                        text(
                            "INSERT INTO ohlcv (symbol_id, timeframe, ts, open, high, low, "
                            "close, volume) SELECT id, '1d', :ts, 10, 9, 11, 10, 5 "
                            "FROM instruments WHERE tradingsymbol = :symbol"
                        ),
                        {"ts": OPEN[JAN02], "symbol": EXTRA},
                    )
                    inside = async_sessionmaker(bind=conn, join_transaction_mode="create_savepoint")
                    report = await BarQualityValidator(
                        calendar=calendar,
                        store=RepositoryQualityStore(inside),
                        archive=BhavcopyArchive(loaded),
                    ).validate(JAN01, JAN02)
                finally:
                    await transaction.rollback()
        finally:
            await engine.dispose()
        (gone,) = report.of(Kind.GUARANTEE_MISSING)
        assert "ck_ohlcv_ohlc_coherent is absent" in gone.detail
        (bad,) = report.of(Kind.INCOHERENT_BAR)
        assert bad.symbol == EXTRA and "high 9" in bad.detail and "low 11" in bad.detail
        assert report.count(Kind.INCOHERENT_BAR) == 1
        # Rolled back: the guarantee is in force again, and the bar is gone.
        present = await RepositoryQualityStore(factory).guarantees()
        assert present.get("ck_ohlcv_ohlc_coherent") is True
        assert (await RepositoryQualityStore(factory).incoherent_bars(JAN01, JAN02, 5))[0] == 0


@pytest.fixture
def deployed_seeded(deployed_database: dict[str, str]) -> Iterator[dict[str, str]]:
    before = _seed(deployed_database["owner"])
    yield deployed_database
    _wipe(deployed_database["owner"], before)


class TestTheCommands:
    """Both commands as an operator runs them: a process of their own (the test
    process sets the Windows loop policy for itself - SIT-011), under the
    services' login the real first-init script creates (audit SEC-002)."""

    @staticmethod
    def _run(name: str, url: str, archive: Path, *extra: str) -> subprocess.CompletedProcess[str]:
        script = CODE / "scripts" / name
        argv = ["--start", "2026-01-01", "--end", "2026-01-02", "--archive", str(archive), *extra]
        return subprocess.run(  # a fixed command: this interpreter, this repository's script
            [sys.executable, str(script), *argv],
            env={**os.environ, "DATABASE_URL": url},
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )

    def test_the_backfill_reports_and_the_check_alone_agrees(
        self, deployed_seeded, tmp_path
    ) -> None:
        archive = BhavcopyArchive(tmp_path)
        for day, raw in ZIPS.items():
            archive.write(day, raw)
        synced = self._run("backfill_bhavcopy.py", deployed_seeded["svc"], tmp_path, "--offline")
        assert synced.returncode == 0, synced.stdout[-3000:] + synced.stderr[-2000:]
        assert "Daily bars 2026-01-01..2026-01-02: 2 session(s)" in synced.stdout
        assert "LEVEL_SHIFT" in synced.stdout and "MCX" in synced.stdout
        assert synced.stdout.rstrip().endswith("OK: no errors")
        alone = self._run("validate_bars.py", deployed_seeded["svc"], tmp_path)
        assert alone.returncode == 0, alone.stdout[-3000:] + alone.stderr[-2000:]
        assert "2 session(s) checked against NSE's bhavcopy" in alone.stdout

    def test_an_error_fails_the_check(self, deployed_seeded, tmp_path) -> None:
        archive = BhavcopyArchive(tmp_path)
        for day, raw in ZIPS.items():
            archive.write(day, raw)
        synced = self._run("backfill_bhavcopy.py", deployed_seeded["svc"], tmp_path, "--offline")
        assert synced.returncode == 0, synced.stderr[-2000:]
        _sql(
            deployed_seeded["owner"],
            "DELETE FROM ohlcv WHERE ts = %s AND symbol_id = "
            "(SELECT id FROM instruments WHERE tradingsymbol = %s)",
            OPEN[JAN02],
            VICTIM,
        )
        done = self._run("validate_bars.py", deployed_seeded["svc"], tmp_path)
        assert done.returncode == 1, done.stdout[-3000:] + done.stderr[-2000:]
        assert "SOURCE_MISSING" in done.stdout and VICTIM in done.stdout

    def test_the_backfill_fails_when_its_check_finds_an_error(
        self, deployed_seeded, tmp_path
    ) -> None:
        archive = BhavcopyArchive(tmp_path)
        for day, raw in ZIPS.items():
            archive.write(day, raw)
        _sql(
            deployed_seeded["owner"],
            "INSERT INTO ohlcv (symbol_id, timeframe, ts, open, high, low, close, volume) "
            "SELECT id, '1d', %s, 10, 10, 10, 10, 5 FROM instruments WHERE tradingsymbol = %s",
            OPEN[JAN02],
            EXTRA,
        )
        synced = self._run("backfill_bhavcopy.py", deployed_seeded["svc"], tmp_path, "--offline")
        assert synced.returncode == 1, synced.stdout[-3000:] + synced.stderr[-2000:]
        assert "2 stored, 0 missing, 0 refused" in synced.stdout
        assert "SOURCE_EXTRA" in synced.stdout and EXTRA in synced.stdout

    def test_a_login_that_could_rewrite_the_record_is_refused(
        self, deployed_seeded, tmp_path
    ) -> None:
        done = self._run("validate_bars.py", deployed_seeded["owner"], tmp_path)
        assert done.returncode == 2, done.stderr[-2000:]
        assert "refused:" in done.stderr and "algotrader_svc" in done.stderr
