"""E04-S04 against the real schema: NSE's price-band list into
``instrument_daily_status`` (``has_circuit_band``, ``circuit_band_pct``), beside the
other hazard columns, read back by the reader execution and the filters use.

The unit tests prove the parse and the sync's decisions. This proves the seams:
the migration's new column; the list writing its two columns - and only them -
for each active instrument it names, "No Band" as a known false and an unlisted
instrument left unknown; the CAS column kept whichever writes first; the day
after the Budget session read from that Sunday's list; and the command, run as
an operator runs it, under the services' login.

The rows this writes are committed (the stores open their own transactions, as
production does), so the fixture removes what it added, at both ends (QA-E15-28).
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
from typing import Any

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from algotrader.common.calendar import MarketCalendar, load_holidays_with_status
from algotrader.common.db import engine as db_engine
from algotrader.common.db.repositories import DailyStatusRepository, InstrumentRepository
from algotrader.premarket.price_bands import (
    BandListArchive,
    BandListMissingError,
    PriceBandSync,
    RepositoryBandStore,
    parse_band_list,
)
from algotrader.premarket.surveillance import Fetched, SyncOutcome

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
FIXTURES = CODE / "tests" / "fixtures"
FEB01, FEB02, NOV30, DEC01 = (
    dt.date(2026, 2, 1),
    dt.date(2026, 2, 2),
    dt.date(2026, 11, 30),
    dt.date(2026, 12, 1),
)
DAYS = [FEB02, DEC01]
AFTER = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.UTC)


def _list(day: dt.date) -> bytes:
    return gzip.decompress(
        (FIXTURES / "price_bands" / f"sec_list_{day:%d%m%Y}.csv.gz").read_bytes()
    )


#: NSE's lists, and when it wrote them (Last-Modified, read 1 Dec 2026).
SERVED = {
    FEB01: Fetched(_list(FEB01), dt.datetime(2026, 2, 1, 12, 39, 8, tzinfo=dt.UTC)),
    NOV30: Fetched(_list(NOV30), dt.datetime(2026, 11, 30, 13, 21, 8, tzinfo=dt.UTC)),
}
KITE = {
    line
    for line in (FIXTURES / "universe" / "nse_eq_symbols_20261122.txt")
    .read_text("utf-8")
    .splitlines()
    if line and not line.startswith("#")
}
LISTED = set(parse_band_list(_list(NOV30), session=NOV30).bands)
#: An instrument Kite lists and the band list does not: it must stay unknown.
UNLISTED = sorted(KITE - LISTED)[0]
SYMBOLS = sorted((KITE & LISTED) | {UNLISTED})
NO_BAND_STOCK, BANDED_STOCK = "RELIANCE", "20MICRONS"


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
                [(s, f"pb-{i}") for i, s in enumerate(SYMBOLS)],
            )
    return before


def _bands(url: str, day: dt.date) -> dict[str, tuple[bool | None, Decimal | None]]:
    """Each row's (has_circuit_band, circuit_band_pct) for ``day``, by tradingsymbol."""
    with psycopg.connect(_owner(url)) as conn:
        rows = conn.execute(
            "SELECT i.tradingsymbol, s.has_circuit_band, s.circuit_band_pct "
            "FROM instrument_daily_status s JOIN instruments i ON i.id = s.symbol_id "
            "WHERE s.trade_date = %s",
            (day,),
        ).fetchall()
    return {str(r[0]): (r[1], r[2]) for r in rows}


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
) -> PriceBandSync:
    def fetch(day: dt.date) -> Fetched:
        if day not in served:
            raise BandListMissingError(f"NSE has no price-band list for {day} (HTTP 404)")
        return served[day]

    async def no_sleep(seconds: float) -> None:
        return None

    return PriceBandSync(
        calendar=calendar,
        archive=BandListArchive(archive),
        store=RepositoryBandStore(factory),
        fetch=fetch,
        sleep=no_sleep,
        now=lambda: AFTER,
    )


async def _status(
    factory: async_sessionmaker[AsyncSession], symbol: str, day: dt.date
) -> dict[str, Any] | None:
    async with factory() as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        return await DailyStatusRepository(session, instruments).for_symbol(symbol, day)


class TestTheList:
    async def test_each_listed_instrument_gets_its_band_and_no_other_is_written(
        self, seeded, factory, calendar, tmp_path
    ) -> None:
        result = await _sync(calendar, factory, tmp_path).sync_day(DEC01)
        assert result.outcome is SyncOutcome.STORED, result.detail
        active = await RepositoryBandStore(factory).active_symbols()
        bands = parse_band_list(_list(NOV30), session=NOV30).bands
        expected = {n: (b is not None, b) for n, b in bands.items() if n in active}
        assert _bands(seeded, DEC01) == expected
        assert expected[NO_BAND_STOCK] == (False, None)
        assert expected[BANDED_STOCK] == (True, Decimal("20"))
        assert UNLISTED in active and UNLISTED not in expected
        assert result.written == len(expected)
        assert result.no_band == sum(1 for has, _ in expected.values() if not has)

    async def test_a_rerun_writes_the_same_values(
        self, seeded, factory, calendar, tmp_path
    ) -> None:
        await _sync(calendar, factory, tmp_path).sync_day(DEC01)
        first = _bands(seeded, DEC01)
        again = await _sync(calendar, factory, tmp_path).sync_day(DEC01)
        assert again.source == "archive" and _bands(seeded, DEC01) == first

    async def test_a_refused_list_leaves_the_bands_unknown(
        self, seeded, factory, calendar, tmp_path
    ) -> None:
        bad = {NOV30: Fetched(b"Symbol,Series,Band\n", SERVED[NOV30].last_modified)}
        result = await _sync(calendar, factory, tmp_path, bad).sync_day(DEC01)
        assert result.outcome is SyncOutcome.REFUSED
        assert _bands(seeded, DEC01) == {}

    async def test_the_day_after_the_budget_session_reads_its_list(
        self, seeded, factory, calendar, tmp_path
    ) -> None:
        result = await _sync(calendar, factory, tmp_path).sync_day(FEB02)
        assert result.outcome is SyncOutcome.STORED, result.detail
        assert result.list_session == FEB01
        assert _bands(seeded, FEB02)[NO_BAND_STOCK] == (False, None)


class TestBesideTheOtherSources:
    async def test_each_keeps_the_others_columns_whichever_writes_first(
        self, factory, calendar, tmp_path
    ) -> None:
        async def cas(symbol: str, flag: bool) -> None:
            async with factory() as session:
                instruments = InstrumentRepository(session)
                await instruments.refresh_cache()
                row = {
                    "symbol_id": await instruments.symbol_id(symbol),
                    "trade_date": DEC01,
                    "is_cas_stock": flag,
                }
                await DailyStatusRepository(session, instruments).upsert([row])
                await session.commit()

        await cas(NO_BAND_STOCK, True)  # CAS first
        await _sync(calendar, factory, tmp_path).sync_day(DEC01)
        await cas(BANDED_STOCK, False)  # CAS after
        first = await _status(factory, NO_BAND_STOCK, DEC01)
        after = await _status(factory, BANDED_STOCK, DEC01)
        assert first is not None and after is not None
        assert (first["is_cas_stock"], first["has_circuit_band"], first["circuit_band_pct"]) == (
            True,
            False,
            None,
        )
        assert (after["is_cas_stock"], after["has_circuit_band"], after["circuit_band_pct"]) == (
            False,
            True,
            Decimal("20"),
        )
        # A source that has not reported stays unknown.
        assert first["is_t2t"] is None and after["is_fno_ban"] is None


# ---------------------------------------------------------------------------
# The command, as an operator runs it
# ---------------------------------------------------------------------------


@pytest.fixture
def deployed_seeded(deployed_database: dict[str, str]) -> Iterator[dict[str, str]]:
    before = _seed(deployed_database["owner"])
    yield deployed_database
    _wipe(deployed_database["owner"], before)


class TestTheCommand:
    """``scripts/sync_price_bands.py`` end to end: a process of its own, under
    the services' login the real first-init script creates."""

    @staticmethod
    def _run(url: str, archive: Path) -> subprocess.CompletedProcess[str]:
        script = CODE / "scripts" / "sync_price_bands.py"
        argv = ["--date", "2026-12-01", "--archive", str(archive), "--offline"]
        return subprocess.run(  # a fixed command: this interpreter, this repository's script
            [sys.executable, str(script), *argv],
            env={**os.environ, "DATABASE_URL": url},
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def test_the_services_login_writes_the_day(self, deployed_seeded, tmp_path) -> None:
        BandListArchive(tmp_path).write(NOV30, _list(NOV30))
        done = self._run(deployed_seeded["svc"], tmp_path)
        assert done.returncode == 0, done.stderr[-2000:]
        written = _bands(deployed_seeded["owner"], DEC01)
        assert written[NO_BAND_STOCK] == (False, None)
        assert written[BANDED_STOCK] == (True, Decimal("20"))
        assert (
            f"1 stored, 0 missing, 0 refused; {len(written)} status row(s) written" in done.stdout
        )
        assert "list=2026-11-30" in done.stdout

    def test_a_login_that_could_rewrite_the_record_is_refused(
        self, deployed_seeded, tmp_path
    ) -> None:
        BandListArchive(tmp_path).write(NOV30, _list(NOV30))
        done = self._run(deployed_seeded["owner"], tmp_path)
        assert done.returncode == 2, done.stderr[-2000:]
        assert _bands(deployed_seeded["owner"], DEC01) == {}
        assert "refused:" in done.stderr and "algotrader_svc" in done.stderr

    def test_a_missing_list_exits_1_and_writes_nothing(self, deployed_seeded, tmp_path) -> None:
        done = self._run(deployed_seeded["svc"], tmp_path)  # an empty archive, offline
        assert done.returncode == 1, done.stderr[-2000:]
        assert "0 stored, 1 missing" in done.stdout
        assert _bands(deployed_seeded["owner"], DEC01) == {}

    def test_a_tampered_archive_exits_1_and_writes_nothing(self, deployed_seeded, tmp_path) -> None:
        BandListArchive(tmp_path).write(NOV30, b"Symbol,Series,Band\nX,EQ,20\n")
        done = self._run(deployed_seeded["svc"], tmp_path)
        assert done.returncode == 1, done.stderr[-2000:]
        assert "0 stored, 0 missing, 1 refused" in done.stdout
        assert _bands(deployed_seeded["owner"], DEC01) == {}
