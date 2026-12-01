"""E04-S05 against the real schema: NSE's security master into
``instrument_daily_status.is_cas_stock``, beside the other hazard columns, read
back by the reader execution consults before every entry.

The unit tests prove the parse and the sync's decisions. This proves the seams:
the master writing ``is_cas_stock`` - and only it - for each active instrument it
lists and no other; the other sources' columns kept whichever writes first; the
previous trade date's classification read back from the table to name the
day's changes; and the acceptance criterion through the reader execution uses -
a CAS stock and a non-CAS stock, on one day, each get their own square-off
deadline (15:10 and 15:20 less the 5-minute buffer), and an instrument the
master does not list gets the earlier one. That the row's flag becomes the
POSITION's stored deadline is ``test_execution_service_wiring``'s
``test_the_booked_slot_and_cas_deadline_come_from_the_real_tables``. Then the
command, run as an operator runs it, under the services' login.

The instruments and rows this writes are committed (the stores open their own
transactions, as production does), so the fixture removes what it added, at
both ends (QA-E15-28), clearing its days for every instrument.
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from algotrader.common.calendar import MarketCalendar, load_holidays_with_status
from algotrader.common.db import engine as db_engine
from algotrader.common.db.repositories import DailyStatusRepository, InstrumentRepository
from algotrader.execution.session_context import RepositoryContextStore
from algotrader.premarket.cas import (
    CasSync,
    MasterArchive,
    MasterMissingError,
    RepositoryCasStore,
    parse_master,
    resolve_master,
)
from algotrader.premarket.surveillance import Fetched, SyncOutcome

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
FIXTURES = CODE / "tests" / "fixtures"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
AUG01, NOV08, NOV09, NOV30, DEC01 = (
    dt.date(2026, 8, 1),
    dt.date(2026, 11, 8),
    dt.date(2026, 11, 9),
    dt.date(2026, 11, 30),
    dt.date(2026, 12, 1),
)
DAYS = [NOV09, NOV30, DEC01]
AFTER = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.UTC)


def _master(day: dt.date) -> bytes:
    return (FIXTURES / "cas" / f"NSE_CM_security_{day:%d%m%Y}.csv.gz").read_bytes()


#: NSE's masters, and when it wrote them (Last-Modified, read 1 Dec 2026).
SERVED = {
    NOV08: Fetched(_master(NOV08), dt.datetime(2026, 11, 8, 13, 59, 2, tzinfo=dt.UTC)),
    NOV30: Fetched(_master(NOV30), dt.datetime(2026, 11, 30, 14, 42, 3, tzinfo=dt.UTC)),
}
KITE = {
    line
    for line in (FIXTURES / "universe" / "nse_eq_symbols_20261122.txt")
    .read_text("utf-8")
    .splitlines()
    if line and not line.startswith("#")
}
LISTED = {
    name for day in (AUG01, NOV08, NOV30) for name in parse_master(_master(day), session=day).flags
}
#: An instrument Kite lists and no fixture master does: it must stay unknown.
UNLISTED = sorted(KITE - LISTED)[0]
#: The instruments seeded: Kite's names the masters list, and the unlisted one.
SYMBOLS = sorted((KITE & LISTED) | {UNLISTED})
CAS_STOCK, NON_CAS_STOCK = "RELIANCE", "20MICRONS"


def _owner(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _wipe(url: str, before: set[str]) -> None:
    with psycopg.connect(_owner(url), autocommit=True) as conn:
        conn.execute("DELETE FROM instrument_daily_status WHERE trade_date = ANY(%s)", (DAYS,))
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
                "VALUES (%s, 'NSE', %s, 0.01, 1) "
                "ON CONFLICT (exchange, tradingsymbol) DO NOTHING",
                [(s, f"cas-{i}") for i, s in enumerate(SYMBOLS)],
            )
    return before


def _cas_column(url: str, day: dt.date) -> dict[str, bool | None]:
    """Each row's ``is_cas_stock`` for ``day``, by tradingsymbol."""
    with psycopg.connect(_owner(url)) as conn:
        rows = conn.execute(
            "SELECT i.tradingsymbol, s.is_cas_stock FROM instrument_daily_status s "
            "JOIN instruments i ON i.id = s.symbol_id WHERE s.trade_date = %s",
            (day,),
        ).fetchall()
    return {str(r[0]): r[1] for r in rows}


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
def calendar() -> MarketCalendar:
    status = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
    return MarketCalendar(status.dates, covers_years=status.covers_years)


def _sync(
    calendar: MarketCalendar,
    factory: async_sessionmaker[AsyncSession],
    archive: Path,
    served: dict[dt.date, Fetched] = SERVED,
) -> CasSync:
    def fetch(day: dt.date) -> Fetched:
        if day not in served:
            raise MasterMissingError(f"NSE has no security master for {day} (HTTP 404)")
        return served[day]

    async def no_sleep(seconds: float) -> None:
        return None

    return CasSync(
        calendar=calendar,
        archive=MasterArchive(archive),
        store=RepositoryCasStore(factory),
        fetch=fetch,
        sleep=no_sleep,
        now=lambda: AFTER,
    )


async def _upsert(
    factory: async_sessionmaker[AsyncSession], day: dt.date, symbol: str, **columns: Any
) -> None:
    async with factory() as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        row = {"symbol_id": await instruments.symbol_id(symbol), "trade_date": day, **columns}
        await DailyStatusRepository(session, instruments).upsert([row])
        await session.commit()


async def _status(
    factory: async_sessionmaker[AsyncSession], symbol: str, day: dt.date
) -> dict[str, Any] | None:
    async with factory() as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        return await DailyStatusRepository(session, instruments).for_symbol(symbol, day)


class TestTheMaster:
    async def test_each_listed_instrument_gets_its_own_flag_and_no_other_is_written(
        self, seeded, factory, calendar, tmp_path
    ) -> None:
        result = await _sync(calendar, factory, tmp_path).sync_day(DEC01)
        assert result.outcome is SyncOutcome.STORED, result.detail
        active = await RepositoryCasStore(factory).active_symbols()
        flags = parse_master(_master(NOV30), session=NOV30).flags
        expected = {name: flag for name, flag in flags.items() if name in active}
        assert _cas_column(seeded, DEC01) == expected
        assert expected[CAS_STOCK] is True and expected[NON_CAS_STOCK] is False
        assert UNLISTED in active and UNLISTED not in expected
        assert result.written == len(expected) and result.cas == sum(expected.values())

    async def test_a_rerun_writes_the_same_values(
        self, seeded, factory, calendar, tmp_path
    ) -> None:
        await _sync(calendar, factory, tmp_path).sync_day(DEC01)
        first = _cas_column(seeded, DEC01)
        again = await _sync(calendar, factory, tmp_path).sync_day(DEC01)
        assert again.source == "archive"
        assert _cas_column(seeded, DEC01) == first

    async def test_a_refused_master_leaves_the_flag_unknown(
        self, seeded, factory, calendar, tmp_path
    ) -> None:
        before_cas = {NOV30: Fetched(_master(dt.date(2026, 7, 30)), SERVED[NOV30].last_modified)}
        result = await _sync(calendar, factory, tmp_path, before_cas).sync_day(DEC01)
        assert result.outcome is SyncOutcome.REFUSED and "RETDEBT" in result.detail
        assert _cas_column(seeded, DEC01) == {}

    async def test_monday_after_muhurat_is_written_from_the_muhurat_master(
        self, seeded, factory, calendar, tmp_path
    ) -> None:
        result = await _sync(calendar, factory, tmp_path).sync_day(NOV09)
        assert result.outcome is SyncOutcome.STORED, result.detail
        assert result.master_session == NOV08
        assert _cas_column(seeded, NOV09)[CAS_STOCK] is True


class TestBesideTheOtherSources:
    async def test_each_keeps_the_others_columns_whichever_writes_first(
        self, factory, calendar, tmp_path
    ) -> None:
        await _upsert(factory, DEC01, CAS_STOCK, is_fno_ban=True)  # the ban list first
        await _sync(calendar, factory, tmp_path).sync_day(DEC01)
        await _upsert(factory, DEC01, NON_CAS_STOCK, is_fno_ban=False)  # the ban list after
        first = await _status(factory, CAS_STOCK, DEC01)
        after = await _status(factory, NON_CAS_STOCK, DEC01)
        assert first is not None and after is not None
        assert (first["is_fno_ban"], first["is_cas_stock"]) == (True, True)
        assert (after["is_fno_ban"], after["is_cas_stock"]) == (False, False)
        # A source that has not reported stays unknown.
        assert first["is_asm"] is None and after["is_t2t"] is None


class TestTheDeadline:
    """The acceptance criterion: per position, from the day's flag."""

    async def test_a_cas_and_a_non_cas_stock_each_get_their_own_deadline(
        self, factory, calendar, tmp_path
    ) -> None:
        await _sync(calendar, factory, tmp_path).sync_day(DEC01)
        async with factory() as session:
            instruments = InstrumentRepository(session)
            await instruments.refresh_cache()
            store = RepositoryContextStore(
                positions=None,
                instruments=instruments,
                daily_status=DailyStatusRepository(session, instruments),
                strategies=None,
                orders=None,
            )
            rows = {
                s: await store.daily_status(s, DEC01) for s in (CAS_STOCK, NON_CAS_STOCK, UNLISTED)
            }

        def deadline(symbol: str) -> dt.datetime:
            # What RiskContextBuilder.build does with the row (session_context.py).
            row = rows[symbol]
            is_cas = row.get("is_cas_stock") if row is not None else None
            return calendar.deadline_for(DEC01, is_cas_stock=is_cas, buffer_minutes=5)

        assert deadline(CAS_STOCK) == dt.datetime(2026, 12, 1, 15, 5, tzinfo=IST)
        assert deadline(NON_CAS_STOCK) == dt.datetime(2026, 12, 1, 15, 15, tzinfo=IST)
        # Not in NSE's master: unknown - the earlier deadline, and refused at entry.
        assert rows[UNLISTED] is None
        assert deadline(UNLISTED) == dt.datetime(2026, 12, 1, 15, 5, tzinfo=IST)


class TestTheChanges:
    async def test_the_previous_trade_dates_classification_is_read_from_the_table(
        self, factory, calendar, tmp_path
    ) -> None:
        """30 Nov as the system would have recorded it from the 1 Aug master:
        1 Dec names the stocks that entered and left since."""
        store = RepositoryCasStore(factory)
        active = await store.active_symbols()
        august = resolve_master(parse_master(_master(AUG01), session=AUG01), instruments=active)
        await store.write(NOV30, august.flags)
        assert await store.classification(NOV30) == dict(august.flags)

        result = await _sync(calendar, factory, tmp_path).sync_day(DEC01)
        assert {"ICICILIFE", "MAHABANK", "UJJIVANSFB"} <= set(result.entered)
        assert set(result.left) == {"BAJAJHLDNG", "DALBHARAT", "IEX", "IREDA"}

    async def test_a_day_never_classified_reads_as_empty(self, factory) -> None:
        assert await RepositoryCasStore(factory).classification(NOV30) == {}

    async def test_a_row_another_source_wrote_is_not_a_classification(self, factory) -> None:
        """The ban list writes a row for every instrument; its NULL CAS flag is
        no answer, so the day still reads as never classified."""
        await _upsert(factory, NOV30, CAS_STOCK, is_fno_ban=False)
        assert await _status(factory, CAS_STOCK, NOV30) is not None
        assert await RepositoryCasStore(factory).classification(NOV30) == {}


# ---------------------------------------------------------------------------
# The command, as an operator runs it
# ---------------------------------------------------------------------------


@pytest.fixture
def deployed_seeded(deployed_database: dict[str, str]) -> Iterator[dict[str, str]]:
    before = _seed(deployed_database["owner"])
    yield deployed_database
    _wipe(deployed_database["owner"], before)


class TestTheCommand:
    """``scripts/sync_cas.py`` end to end: a process of its own (the test
    process sets the Windows event-loop policy for itself - SIT-011), under the
    services' login the real first-init script creates."""

    @staticmethod
    def _run(url: str, archive: Path, day: str = "2026-12-01") -> subprocess.CompletedProcess[str]:
        script = CODE / "scripts" / "sync_cas.py"
        argv = ["--date", day, "--archive", str(archive), "--offline"]
        return subprocess.run(  # a fixed command: this interpreter, this repository's script
            [sys.executable, str(script), *argv],
            env={**os.environ, "DATABASE_URL": url},
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def test_the_services_login_writes_the_day(self, deployed_seeded, tmp_path) -> None:
        MasterArchive(tmp_path).write(NOV30, _master(NOV30))
        done = self._run(deployed_seeded["svc"], tmp_path)
        assert done.returncode == 0, done.stderr[-2000:]
        written = _cas_column(deployed_seeded["owner"], DEC01)
        assert written[CAS_STOCK] is True and written[NON_CAS_STOCK] is False
        assert UNLISTED not in written
        assert (
            f"1 stored, 0 missing, 0 refused; {len(written)} status row(s) written" in done.stdout
        )
        assert "master=2026-11-30" in done.stdout

    def test_a_login_that_could_rewrite_the_record_is_refused(
        self, deployed_seeded, tmp_path
    ) -> None:
        MasterArchive(tmp_path).write(NOV30, _master(NOV30))
        done = self._run(deployed_seeded["owner"], tmp_path)
        assert done.returncode == 2, done.stderr[-2000:]
        assert _cas_column(deployed_seeded["owner"], DEC01) == {}
        assert "refused:" in done.stderr and "algotrader_svc" in done.stderr

    def test_a_missing_master_exits_1_and_writes_nothing(self, deployed_seeded, tmp_path) -> None:
        done = self._run(deployed_seeded["svc"], tmp_path)  # an empty archive, offline
        assert done.returncode == 1, done.stderr[-2000:]
        assert "0 stored, 1 missing" in done.stdout
        assert _cas_column(deployed_seeded["owner"], DEC01) == {}

    def test_a_tampered_archive_exits_1_and_writes_nothing(self, deployed_seeded, tmp_path) -> None:
        MasterArchive(tmp_path).write(NOV30, _master(dt.date(2026, 7, 30)))
        done = self._run(deployed_seeded["svc"], tmp_path)
        assert done.returncode == 1, done.stderr[-2000:]
        assert "0 stored, 0 missing, 1 refused" in done.stdout
        assert _cas_column(deployed_seeded["owner"], DEC01) == {}

    def test_a_date_before_the_closing_auction_is_a_usage_error(self, tmp_path) -> None:
        done = self._run("postgresql+psycopg://nobody@localhost/none", tmp_path, "2026-07-31")
        assert done.returncode == 2
        assert "closing auction began on 2026-08-03" in done.stderr
