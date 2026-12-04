"""E06-S07 against the real schema: NSE's index file into ``index_close``, and
relative strength read back from the store.

The unit tests prove the parse, the loader's decisions and the arithmetic. This
proves the seams: the migration's table and its checks (its grant is MUTABLE,
held by ``test_schema_business_rules.py``); a real session written through
``RepositoryIndexStore``; the upsert chunked and counted past PostgreSQL's
parameter limit; the command, run as an operator runs it, under the services'
login; and ``RelativeStrengthReader`` composing the
instrument master's sectors (written by their one writer), the ADJUSTED daily
closes (a split recorded through ``recompute_factors``) and the index closes -
and refusing a window the store has a gap at.

The rows written are committed (the stores open their own transactions, as
production does), so each fixture removes what it added, at both ends
(QA-E15-28).
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from algotrader.common.calendar import IST, MarketCalendar, load_holidays_with_status
from algotrader.common.db import engine as db_engine
from algotrader.common.db.corporate_actions import CorporateActionRepository
from algotrader.common.db.index_closes import IndexCloseRepository
from algotrader.common.db.repositories import BarRepository, InstrumentRepository
from algotrader.common.weekly import StoreGapError
from algotrader.premarket.bhavcopy import DayOutcome
from algotrader.premarket.index_closes import (
    IndexCloseArchive,
    IndexCloseLoader,
    RepositoryIndexStore,
    parse_index_closes,
)
from algotrader.premarket.relative_strength import (
    NOT_IN_MASTER,
    RelativeStrengthReader,
    window_bounds,
)

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
FIXTURES = CODE / "tests" / "fixtures" / "indices"
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
D = Decimal
DEC2 = dt.date(2026, 12, 2)
START, END = window_bounds(CAL, DEC2)  # 2 Nov and 2 Dec 2026
JUN1, JUN2 = dt.date(2026, 6, 1), dt.date(2026, 6, 2)
APR1 = dt.date(2026, 4, 1)
DAYS = [START, END, JUN1, JUN2, APR1]


def _raw(day: dt.date) -> bytes:
    return (FIXTURES / f"ind_close_all_{day:%d%m%Y}.csv").read_bytes()


def _owner(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _wipe_indices(url: str) -> None:
    with psycopg.connect(_owner(url), autocommit=True) as conn:
        conn.execute("DELETE FROM index_close WHERE trade_date = ANY(%s)", (DAYS,))


def _stored(url: str, day: dt.date) -> dict[str, tuple[Any, ...]]:
    with psycopg.connect(_owner(url)) as conn:
        rows = conn.execute(
            "SELECT index_name, open, high, low, close FROM index_close WHERE trade_date = %s",
            (day,),
        ).fetchall()
    return {str(r[0]): tuple(r[1:]) for r in rows}


def _published(day: dt.date) -> dict[str, tuple[Any, ...]]:
    return {
        r.name: (r.open, r.high, r.low, r.close) for r in parse_index_closes(_raw(day), day=day)
    }


@pytest.fixture
def clean(migrated_database: str) -> Iterator[str]:
    _wipe_indices(migrated_database)
    yield migrated_database
    _wipe_indices(migrated_database)


@pytest.fixture
async def factory(clean: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = db_engine.create_engine_from_url(clean)
    yield db_engine.create_session_factory(engine)
    await engine.dispose()


def _loader(factory: async_sessionmaker[AsyncSession], archive: Path) -> IndexCloseLoader:
    return IndexCloseLoader(
        calendar=CAL,
        archive=IndexCloseArchive(archive),
        store=RepositoryIndexStore(factory),
        offline=True,
    )


class TestTheTable:
    async def test_a_session_is_stored_as_nse_published_it(self, factory, clean, tmp_path) -> None:
        IndexCloseArchive(tmp_path).write(DEC2, _raw(DEC2))
        result = await _loader(factory, tmp_path).sync_day(DEC2)
        assert (result.outcome, result.stored) == (DayOutcome.STORED, 169), result.detail
        stored = _stored(clean, DEC2)
        assert stored == _published(DEC2)
        assert stored["Nifty 50"] == (D("25800.7"), D("25813.85"), D("25536.8"), D("25670.0"))
        assert stored["Nifty Next 100"] == (None, None, None, D("6045.89"))
        assert stored["India VIX"][3] == D("16.1")

    async def test_a_rerun_rewrites_and_a_republished_value_replaces(
        self, factory, clean, tmp_path
    ) -> None:
        archive = IndexCloseArchive(tmp_path)
        archive.write(DEC2, _raw(DEC2))
        await _loader(factory, tmp_path).sync_day(DEC2)
        with psycopg.connect(_owner(clean)) as conn:
            (before,) = conn.execute(
                "SELECT fetched_at FROM index_close WHERE index_name = 'Nifty IT' "
                "AND trade_date = %s",
                (DEC2,),
            ).fetchone()
        corrected = _raw(DEC2).replace(b",32547.25,", b",32600.5,", 1)
        assert corrected != _raw(DEC2)
        archive.write(DEC2, corrected)
        again = await _loader(factory, tmp_path).sync_day(DEC2)
        assert (again.outcome, again.stored) == (DayOutcome.STORED, 169)
        stored = _stored(clean, DEC2)
        assert len(stored) == 169 and stored["Nifty IT"][3] == D("32600.5")
        with psycopg.connect(_owner(clean)) as conn:
            (after,) = conn.execute(
                "SELECT fetched_at FROM index_close WHERE index_name = 'Nifty IT' "
                "AND trade_date = %s",
                (DEC2,),
            ).fetchone()
        assert after > before

    async def test_a_points_index_at_zero_is_stored(self, factory, clean, tmp_path) -> None:
        """SIT-013: NSE's 1 April 2026 file, its Nifty50 Dividend Points at 0.0."""
        IndexCloseArchive(tmp_path).write(APR1, _raw(APR1))
        result = await _loader(factory, tmp_path).sync_day(APR1)
        assert (result.outcome, result.stored) == (DayOutcome.STORED, 147), result.detail
        stored = _stored(clean, APR1)
        assert stored == _published(APR1)
        assert stored["Nifty50 Dividend Points"] == (None, None, None, D(0))

    async def test_a_refused_file_writes_nothing(self, factory, clean, tmp_path) -> None:
        IndexCloseArchive(tmp_path).write(DEC2, _raw(DEC2)[:4000])
        result = await _loader(factory, tmp_path).sync_day(DEC2)
        assert result.outcome is DayOutcome.REFUSED
        assert _stored(clean, DEC2) == {}

    async def test_the_upsert_is_chunked_past_the_parameter_limit(self, factory, clean) -> None:
        """11,000 rows of six columns is 66,000 parameters: one statement
        would fail; the count comes from RETURNING, not rowcount (SIT-012)."""
        rows = [
            {
                "index_name": f"SYNTH {i:05d}",
                "trade_date": day,
                "open": None,
                "high": None,
                "low": None,
                "close": D(100 + i),
            }
            for i in range(5_500)
            for day in (JUN1, JUN2)
        ]
        async with db_engine.unit_of_work(factory) as session:
            assert await IndexCloseRepository(session).upsert(rows) == 11_000
        async with db_engine.unit_of_work(factory) as session:
            assert await IndexCloseRepository(session).upsert(rows) == 11_000  # updates count
        with psycopg.connect(_owner(clean)) as conn:
            (count,) = conn.execute(
                "SELECT count(*) FROM index_close WHERE trade_date = ANY(%s)", ([JUN1, JUN2],)
            ).fetchone()
        assert count == 11_000

    async def test_a_row_with_other_columns_is_refused_before_the_database(self, factory) -> None:
        async with factory() as session:
            repo = IndexCloseRepository(session)
            with pytest.raises(ValueError, match="exactly"):
                await repo.upsert([{"index_name": "X", "trade_date": JUN1, "close": D(1)}])
            assert await repo.upsert([]) == 0

    async def test_closes_reads_the_window_oldest_first(self, factory, clean) -> None:
        def row(day: dt.date, close: str) -> dict[str, Any]:
            return {
                "index_name": "Nifty 50",
                "trade_date": day,
                "open": None,
                "high": None,
                "low": None,
                "close": D(close),
            }

        async with db_engine.unit_of_work(factory) as session:
            await IndexCloseRepository(session).upsert(
                [row(END, "25670"), row(JUN1, "24000"), row(JUN2, "24100.5")]
            )
        async with factory() as session:
            # The primary key's index returns rows sorted whether or not the
            # query asks: with index scans off, only ORDER BY sorts them (the
            # rows went in END first).
            await session.execute(text("SET LOCAL enable_indexscan = off"))
            await session.execute(text("SET LOCAL enable_bitmapscan = off"))
            await session.execute(text("SET LOCAL enable_indexonlyscan = off"))
            repo = IndexCloseRepository(session)
            got = await repo.closes(["Nifty 50", "Nifty Absent"], JUN1, END)
            assert got == {
                "Nifty 50": [(JUN1, D("24000")), (JUN2, D("24100.5")), (END, D("25670"))],
                "Nifty Absent": [],
            }
            assert await repo.closes(["Nifty 50"], JUN2, JUN2) == {
                "Nifty 50": [(JUN2, D("24100.5"))]
            }
            assert await repo.closes([], JUN1, END) == {}
            assert await repo.sessions_held(JUN1, END) == {JUN1, JUN2, END}
            assert await repo.sessions_held(JUN2, START) == {JUN2}


class TestTheDatabaseRefusesWhatTheParserRefuses:
    """The checks hold without the parser: a value NSE never publishes cannot
    be stored by any writer."""

    @pytest.mark.parametrize(
        ("values", "constraint"),
        [
            ((10, 11, 9, 0), "zero_close_is_close_only"),
            ((None, 11, None, 0), "zero_close_is_close_only"),
            ((None, None, None, -5), "close_non_negative"),
            ((0, None, None, 10), "values_positive"),
            ((None, None, -1, 10), "values_positive"),
            ((10, 9, 11, 10), "range_coherent"),
        ],
    )
    def test_an_impossible_value(
        self, clean, values: tuple[int | None, ...], constraint: str
    ) -> None:
        with (
            psycopg.connect(_owner(clean)) as conn,
            pytest.raises(psycopg.errors.CheckViolation) as caught,
        ):
            conn.execute(
                "INSERT INTO index_close (index_name, trade_date, open, high, low, close) "
                "VALUES ('Nifty Probe', DATE '2026-06-01', %s, %s, %s, %s)",
                values,
            )
        assert f"ck_index_close_{constraint}" in str(caught.value)

    def test_control_a_coherent_row_is_stored(self, clean) -> None:
        with psycopg.connect(_owner(clean), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO index_close (index_name, trade_date, open, high, low, close) "
                "VALUES ('Nifty Probe', DATE '2026-06-01', 10, 11, 9, 10.5)"
            )
            conn.execute(
                "INSERT INTO index_close (index_name, trade_date, close) "
                "VALUES ('Nifty Points Probe', DATE '2026-06-01', 0)"
            )
        stored = _stored(clean, JUN1)
        assert stored["Nifty Probe"] == (D(10), D(11), D(9), D("10.5"))
        assert stored["Nifty Points Probe"] == (None, None, None, D(0))  # SIT-013


# ---------------------------------------------------------------------------
# The command as an operator runs it (the grant: MUTABLE_TABLES, held by
# test_schema_business_rules.py)
# ---------------------------------------------------------------------------


@pytest.fixture
def deployed_clean(deployed_database: dict[str, str]) -> Iterator[dict[str, str]]:
    _wipe_indices(deployed_database["owner"])
    yield deployed_database
    _wipe_indices(deployed_database["owner"])


class TestTheCommand:
    """``scripts/sync_index_closes.py`` end to end: a process of its own, under
    the services' login the real first-init script creates."""

    @staticmethod
    def _run(url: str, archive: Path) -> subprocess.CompletedProcess[str]:
        script = CODE / "scripts" / "sync_index_closes.py"
        argv = ["--date", "2026-12-02", "--archive", str(archive), "--offline"]
        return subprocess.run(  # a fixed command: this interpreter, this repository's script
            [sys.executable, str(script), *argv],
            env={**os.environ, "DATABASE_URL": url},
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def test_the_services_login_writes_the_session(self, deployed_clean, tmp_path) -> None:
        IndexCloseArchive(tmp_path).write(DEC2, _raw(DEC2))
        done = self._run(deployed_clean["svc"], tmp_path)
        assert done.returncode == 0, done.stderr[-2000:]
        assert _stored(deployed_clean["owner"], DEC2) == _published(DEC2)
        assert "1 session(s): 1 stored, 0 missing, 0 refused; 169 value(s) written" in done.stdout
        assert "2026-12-02  STORED" in done.stdout

    def test_a_login_that_could_rewrite_the_record_is_refused(
        self, deployed_clean, tmp_path
    ) -> None:
        IndexCloseArchive(tmp_path).write(DEC2, _raw(DEC2))
        done = self._run(deployed_clean["owner"], tmp_path)
        assert done.returncode == 2, done.stderr[-2000:]
        assert _stored(deployed_clean["owner"], DEC2) == {}
        assert "refused:" in done.stderr and "algotrader_svc" in done.stderr

    def test_a_missing_file_exits_1_and_writes_nothing(self, deployed_clean, tmp_path) -> None:
        done = self._run(deployed_clean["svc"], tmp_path)  # an empty archive, offline
        assert done.returncode == 1, done.stderr[-2000:]
        assert "0 stored, 1 missing, 0 refused" in done.stdout
        assert _stored(deployed_clean["owner"], DEC2) == {}

    def test_a_tampered_archive_exits_1_and_writes_nothing(self, deployed_clean, tmp_path) -> None:
        IndexCloseArchive(tmp_path).write(DEC2, _raw(DEC2).replace(b"02-12-2026", b"01-12-2026"))
        done = self._run(deployed_clean["svc"], tmp_path)
        assert done.returncode == 1, done.stderr[-2000:]
        assert "0 stored, 0 missing, 1 refused" in done.stdout
        assert _stored(deployed_clean["owner"], DEC2) == {}


# ---------------------------------------------------------------------------
# Relative strength from the store
# ---------------------------------------------------------------------------

#: symbol -> (sector, raw close at START, raw close at END)
STOCKS: dict[str, tuple[str | None, str, str]] = {
    "RSAAA": ("Information Technology", "2000", "1331"),  # 1:2 split inside: 1000 adjusted
    "RSBBB": ("Information Technology", "100", "121"),
    "RSCCC": ("Automobile and Auto Components", "10", "9.9"),
    "RSDDD": (None, "50", "55"),
    "RSEEE": ("Power", "300", "330"),  # Nifty Power: no close at START
}
UNLISTED = "RSZZZ"
INDICES: dict[str, tuple[str | None, str]] = {
    "Nifty 50": ("100", "110"),
    "Nifty IT": ("200", "242"),
    "Nifty Auto": ("50", "49.5"),
    "Nifty Power": (None, "40000"),
}
SPLIT_EX = dt.date(2026, 11, 16)


def _open(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(9, 15), tzinfo=IST).astimezone(dt.UTC)


def _wipe_strength(url: str) -> None:
    names = list(STOCKS)
    with psycopg.connect(_owner(url), autocommit=True) as conn:
        conn.execute(
            "DELETE FROM ohlcv WHERE symbol_id IN "
            "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
            (names,),
        )
        conn.execute(
            "DELETE FROM corporate_action WHERE symbol_id IN "
            "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
            (names,),
        )
        conn.execute("DELETE FROM instruments WHERE tradingsymbol = ANY(%s)", (names,))
        conn.execute("DELETE FROM index_close WHERE trade_date = ANY(%s)", (DAYS,))


async def _seed_strength(factory: async_sessionmaker[AsyncSession]) -> None:
    async with db_engine.unit_of_work(factory) as session:
        instruments = InstrumentRepository(session)
        await instruments.upsert(
            [
                {
                    "tradingsymbol": s,
                    "exchange": "NSE",
                    "broker_token": f"rs-{i}",
                    "tick_size": D("0.05"),
                    "lot_size": 1,
                }
                for i, s in enumerate(STOCKS)
            ]
        )
    async with db_engine.unit_of_work(factory) as session:
        instruments = InstrumentRepository(session)
        await instruments.set_sectors({s: v[0] for s, v in STOCKS.items() if v[0] is not None})
    async with db_engine.unit_of_work(factory) as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        rows = []
        for symbol, (_sector, first, last) in STOCKS.items():
            sid = await instruments.symbol_id(symbol)
            for day, close in ((START, D(first)), (END, D(last))):
                rows.append(
                    {
                        "symbol_id": sid,
                        "timeframe": "1d",
                        "ts": _open(day),
                        "open": close,
                        "high": close,
                        "low": close,
                        "close": close,
                        "volume": 1000,
                        "trade_count": 10,
                        "vwap": close,
                        "synthetic": False,
                    }
                )
        # The first hourly bar of a session opens at 09:15 too: a daily read by
        # timestamp alone would take its close (999) for RSBBB's day.
        hourly = {**rows[3], "timeframe": "1h", "close": D(999), "high": D(999), "vwap": D(999)}
        assert rows[3]["ts"] == _open(END) and hourly["low"] == D("121")
        rows.append(hourly)
        await BarRepository(session, instruments).bulk_upsert(rows)
        actions = CorporateActionRepository(session)
        sid = await instruments.symbol_id("RSAAA")
        await actions.upsert(
            [
                {
                    "symbol_id": sid,
                    "action_type": "SPLIT",
                    "ex_date": SPLIT_EX,
                    "ratio_from": D(1),
                    "ratio_to": D(2),
                    "source": "test",
                }
            ]
        )
        assert await actions.recompute_factors(sid) > 0
    async with db_engine.unit_of_work(factory) as session:
        await IndexCloseRepository(session).upsert(
            [
                {
                    "index_name": name,
                    "trade_date": day,
                    "open": None,
                    "high": None,
                    "low": None,
                    "close": D(close),
                }
                for name, ends in INDICES.items()
                for day, close in zip((START, END), ends, strict=True)
                if close is not None
            ]
        )


@pytest.fixture
async def strength(
    migrated_database: str,
) -> AsyncIterator[tuple[str, AsyncEngine, async_sessionmaker[AsyncSession]]]:
    _wipe_strength(migrated_database)
    engine = db_engine.create_engine_from_url(migrated_database)
    factory = db_engine.create_session_factory(engine)
    await _seed_strength(factory)
    yield migrated_database, engine, factory
    await engine.dispose()
    _wipe_strength(migrated_database)


class TestTheReader:
    async def test_strength_from_the_store(self, strength) -> None:
        _url, _engine, factory = strength
        out = await RelativeStrengthReader(factory, CAL).read([*STOCKS, UNLISTED], through=DEC2)
        assert set(out) == {*STOCKS, UNLISTED}
        # The worked example of the unit tests, from the store's own numbers.
        assert {s: out[s].score for s in ("RSAAA", "RSBBB", "RSCCC")} == {
            "RSAAA": D("1"),
            "RSBBB": D("0.625"),
            "RSCCC": D("0.125"),
        }
        assert (out["RSAAA"].sector, out["RSAAA"].index) == ("Information Technology", "Nifty IT")
        assert out["RSDDD"].reason == "no sector" and out["RSDDD"].score is None
        assert out["RSEEE"].reason == f"Nifty Power has no close on {START} or {END}"
        assert out[UNLISTED].reason == NOT_IN_MASTER and out[UNLISTED].score is None

    async def test_the_stock_ratio_is_on_the_adjusted_basis(self, strength) -> None:
        """RSAAA's raw closes are 2000 then 1331 - a loser by a third. Its 1:2
        split is recorded, so on one basis it gained 33.1%, and leads."""
        _url, _engine, factory = strength
        out = await RelativeStrengthReader(factory, CAL).read(list(STOCKS), through=DEC2)
        assert out["RSAAA"].stock_vs_sector == D("0.1")
        assert out["RSAAA"].stock_score == D("1")

    async def test_a_window_the_store_has_not_reached_is_a_gap(self, strength) -> None:
        """Through Saturday 5 Dec the window ends Friday 4 Dec, which the store
        does not hold: a gap, not a quiet re-dating to the last day it has."""
        _url, _engine, factory = strength
        with pytest.raises(StoreGapError, match="2026-12-04"):
            await RelativeStrengthReader(factory, CAL).read(
                list(STOCKS), through=dt.date(2026, 12, 5)
            )

    async def test_a_window_end_with_no_bars_is_a_store_gap(self, strength) -> None:
        url, _engine, factory = strength
        with psycopg.connect(_owner(url), autocommit=True) as conn:
            conn.execute(
                "DELETE FROM ohlcv WHERE timeframe = '1d' AND ts = %s AND symbol_id IN "
                "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
                (_open(START), list(STOCKS)),
            )
            (left,) = conn.execute(
                "SELECT count(*) FROM ohlcv WHERE timeframe = '1d' AND ts = %s", (_open(START),)
            ).fetchone()
        assert left == 0  # the precondition: nothing else holds that session
        with pytest.raises(StoreGapError, match=f"no daily bars for {START}"):
            await RelativeStrengthReader(factory, CAL).read(list(STOCKS), through=DEC2)

    async def test_a_window_end_with_no_index_file_is_a_store_gap(self, strength) -> None:
        url, _engine, factory = strength
        with psycopg.connect(_owner(url), autocommit=True) as conn:
            conn.execute("DELETE FROM index_close WHERE trade_date = %s", (START,))
        with pytest.raises(StoreGapError, match=f"no index values for {START}"):
            await RelativeStrengthReader(factory, CAL).read(list(STOCKS), through=DEC2)

    async def test_control_one_index_short_of_history_is_not_a_gap(self, strength) -> None:
        """Nifty Power has no close at START while the others do: that is the
        index's history, read per stock, not the store's gap."""
        _url, _engine, factory = strength
        out = await RelativeStrengthReader(factory, CAL).read(["RSEEE", "RSAAA"], through=DEC2)
        assert out["RSEEE"].score is None and "Nifty Power" in out["RSEEE"].reason

    async def test_the_queries_do_not_grow_with_the_symbols(self, strength) -> None:
        _url, engine, factory = strength
        counted: list[int] = []

        def count(*_args: object, **_kw: object) -> None:
            counted[-1] += 1

        event.listen(engine.sync_engine, "before_cursor_execute", count)
        try:
            for symbols in (["RSAAA", "RSBBB"], [*STOCKS, UNLISTED]):
                counted.append(0)
                await RelativeStrengthReader(factory, CAL).read(symbols, through=DEC2)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", count)
        assert counted[0] == counted[1], counted
