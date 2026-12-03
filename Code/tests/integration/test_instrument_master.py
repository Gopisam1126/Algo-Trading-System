"""E07-S07 against the real schema: the instrument master's two writers.

The instrument sync writes what Kite's dump states; the sector sync writes
NSE's sector; neither can erase the other's column. Kite's real NSE dump of
22 Nov 2026 goes through the real read adapter, the real sync and the real
repository - every earlier sync test used a handful of rows, and nothing
asserted the count for a dump the size of the real one (SIT-012).

Each test runs inside ONE transaction that is rolled back. The repository
stores' own sessions join it as savepoints (``join_transaction_mode=
"create_savepoint"``), so ``unit_of_work`` commits into a savepoint and no row
outlives the test. The commands run as processes, as an operator runs them,
under the services' login (``deployed_database``).
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from algotrader.broker.kite.auth import KiteAuthManager
from algotrader.broker.kite.instruments import InstrumentSync, SyncResult
from algotrader.broker.kite.market_data import KiteMarketDataAdapter
from algotrader.common.db import engine as db_engine
from algotrader.common.db.repositories import (
    _PG_MAX_BIND_PARAMS,
    InstrumentRepository,
    UnknownSymbolError,
)
from algotrader.common.enums import AIVerdict, Direction, RejectReason
from algotrader.common.models.trading import Recommendation
from algotrader.common.secrets import SecretString
from algotrader.execution.risk.checks import build_sector_exposure_check
from algotrader.execution.risk.context import OpenPosition, RiskContext
from algotrader.premarket.sectors import (
    MAX_RECLASSIFIED,
    SECTOR_INDEX,
    RepositorySectorStore,
    SectorSourceError,
    SectorSync,
    classify,
)
from algotrader.premarket.universe import HEADER, parse_constituents
from tests.doubles import kite_nse_dump

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
NIFTY500_PATH = CODE / "tests" / "fixtures" / "universe" / "ind_nifty500list.csv"
NIFTY500 = NIFTY500_PATH.read_bytes()
DUMP = kite_nse_dump()
TRADABLE = [row for row in DUMP if row["segment"] != "INDICES"]
SYMBOLS = sorted(row["tradingsymbol"] for row in TRADABLE)
AS_OF = dt.date(2026, 11, 22)
#: The sync's row: the key and five columns the dump states.
SYNC_WIDTH = 7


class DumpClient:
    """Kite's client as the read adapter uses it for the dump."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def instruments(self, exchange: str) -> list[dict[str, Any]]:
        assert exchange == "NSE"
        return self.rows


def _adapter(rows: list[dict[str, Any]]) -> KiteMarketDataAdapter:
    auth = KiteAuthManager(
        api_key="pubkey", api_secret=SecretString("secret_value_x"), client_id="AB1234"
    )
    auth.adopt_token("access_token_value")
    return KiteMarketDataAdapter(auth=auth, client=DumpClient(rows))


def _sectors_by_file() -> dict[str, str]:
    """What the file says, resolved against the dump - the oracle."""
    return dict(
        classify(
            parse_constituents(NIFTY500, base=SECTOR_INDEX), master=SYMBOLS, as_of=AS_OF
        ).sectors
    )


def _moved(n: int) -> dict[str, str]:
    """``n`` constituents under a sector that is not the file's."""
    oracle = _sectors_by_file()
    return {s: "Power" if oracle[s] != "Power" else "Realty" for s in sorted(oracle)[:n]}


def _tampered(symbol: str, industry: str) -> bytes:
    rows = list(csv.reader(io.StringIO(NIFTY500.decode("utf-8-sig"))))[1:]
    for row in rows:
        if row[2] == symbol:
            row[1] = industry
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(HEADER)
    writer.writerows(rows)
    return out.getvalue().encode("utf-8")


@pytest.fixture
async def conn(migrated_database: str) -> AsyncIterator[AsyncConnection]:
    engine = db_engine.create_engine_from_url(migrated_database)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                # A clean slate inside the transaction: whatever another test
                # left committed, no instrument starts with a sector or name.
                await connection.execute(text("UPDATE instruments SET sector = NULL, name = NULL"))
                yield connection
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


@pytest.fixture
def inside(conn: AsyncConnection) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=conn, join_transaction_mode="create_savepoint")


async def _sync(inside: async_sessionmaker[AsyncSession], rows: list[dict[str, Any]]) -> SyncResult:
    async with db_engine.unit_of_work(inside) as session:
        return await InstrumentSync(_adapter(rows), InstrumentRepository(session)).run()


async def _column(conn: AsyncConnection, column: str, symbols: list[str]) -> dict[str, Any]:
    assert column in ("sector", "name", "tick_size", "is_active")
    rows = await conn.execute(
        text(
            f"SELECT tradingsymbol, {column} FROM instruments "
            "WHERE exchange = 'NSE' AND tradingsymbol = ANY(:symbols)"
        ),
        {"symbols": symbols},
    )
    return {str(symbol): value for symbol, value in rows.all()}


async def _set(inside: async_sessionmaker[AsyncSession], sectors: dict[str, str]) -> Any:
    async with db_engine.unit_of_work(inside) as session:
        return await InstrumentRepository(session).set_sectors(sectors)


class TestTheRealDumpLands:
    """AC4 (SIT-012): a dump the size of the real one, at the sync's seven
    columns, writes every row and reports the count it wrote."""

    def test_the_premise_one_statement_could_not_carry_it(self) -> None:
        assert len(TRADABLE) == 10_338
        assert len(TRADABLE) * SYNC_WIDTH == 72_366 > _PG_MAX_BIND_PARAMS

    async def test_every_line_lands_and_is_counted(self, inside, conn) -> None:
        result = await _sync(inside, DUMP)
        assert (result.fetched, result.upserted) == (10_338, 10_338)
        counted = await conn.execute(
            text(
                "SELECT count(*) FROM instruments "
                "WHERE exchange = 'NSE' AND tradingsymbol = ANY(:symbols)"
            ),
            {"symbols": SYMBOLS},
        )
        assert counted.scalar_one() == 10_338
        names = await _column(conn, "name", ["RELIANCE", "875NHAI29-N6"])
        assert names == {"RELIANCE": "RELIANCE INDUSTRIES", "875NHAI29-N6": None}

    async def test_a_rerun_writes_the_same_rows_again(self, inside, conn) -> None:
        await _sync(inside, DUMP)
        again = await _sync(inside, DUMP)
        assert again.upserted == 10_338
        assert again.new_symbols == ()
        counted = await conn.execute(
            text("SELECT count(*) FROM instruments WHERE tradingsymbol = ANY(:symbols)"),
            {"symbols": SYMBOLS},
        )
        assert counted.scalar_one() == 10_338

    @pytest.mark.parametrize("extra", [0, 1])
    async def test_the_chunk_bound_is_exact(self, inside, conn, extra: int) -> None:
        """At exactly one statement's worth of rows, and one row over it."""
        n = _PG_MAX_BIND_PARAMS // SYNC_WIDTH + extra
        rows = [
            {
                "tradingsymbol": f"ZZCHUNK{i:05d}",
                "exchange": "NSE",
                "broker_token": f"zz-{i}",
                "tick_size": Decimal("0.05"),
                "lot_size": 1,
                "name": None,
                "is_active": True,
            }
            for i in range(n)
        ]
        async with db_engine.unit_of_work(inside) as session:
            assert await InstrumentRepository(session).upsert(rows) == n
        counted = await conn.execute(
            text("SELECT count(*) FROM instruments WHERE tradingsymbol LIKE 'ZZCHUNK%'")
        )
        assert counted.scalar_one() == n


class TestTheSyncLeavesTheSectorAlone:
    """AC2: a second sync leaves sector and name as they were."""

    async def test_a_second_sync_keeps_every_sector(self, inside, conn) -> None:
        await _sync(inside, DUMP)
        given = {"INFY": "Information Technology", "HDFCBANK": "Financial Services"}
        await _set(inside, given)
        names_before = await _column(conn, "name", list(given))
        await _sync(inside, DUMP)
        assert await _column(conn, "sector", list(given)) == given
        assert await _column(conn, "name", list(given)) == names_before

    async def test_a_blank_name_does_not_erase_one_stored_and_a_stated_tick_is_written(
        self, inside, conn
    ) -> None:
        """The columns a row states are written; a name it leaves blank is
        "not stated" and the stored one stands. Both halves, so neither a sync
        that writes nothing nor one that writes everything passes."""
        await _sync(inside, DUMP)
        (infy_name,) = (await _column(conn, "name", ["INFY"])).values()
        assert infy_name
        changed = [
            {**row, "name": "", "tick_size": 0.2} if row["tradingsymbol"] == "INFY" else row
            for row in DUMP
        ]
        await _sync(inside, changed)
        assert await _column(conn, "name", ["INFY"]) == {"INFY": infy_name}
        assert await _column(conn, "tick_size", ["INFY"]) == {"INFY": Decimal("0.2")}

    async def test_a_stated_name_replaces_the_stored_one_and_last_seen_moves(
        self, inside, conn
    ) -> None:
        """A name the dump STATES is written (a company renamed); and every row
        the sync sees moves its last_seen to today - how a symbol that stops
        appearing is later found."""
        await _sync(inside, DUMP)
        await conn.execute(
            text(
                "UPDATE instruments SET last_seen = DATE '2026-01-01' "
                "WHERE exchange = 'NSE' AND tradingsymbol = 'INFY'"
            )
        )
        renamed = [
            {**row, "name": "INFOSYS LIMITED"} if row["tradingsymbol"] == "INFY" else row
            for row in DUMP
        ]
        await _sync(inside, renamed)
        assert await _column(conn, "name", ["INFY"]) == {"INFY": "INFOSYS LIMITED"}
        seen = await conn.execute(
            text(
                "SELECT last_seen = current_date FROM instruments "
                "WHERE exchange = 'NSE' AND tradingsymbol = 'INFY'"
            )
        )
        assert seen.scalar_one() is True


def _row(symbol: str, **extra: Any) -> dict[str, Any]:
    return {
        "tradingsymbol": symbol,
        "exchange": "NSE",
        "broker_token": f"tok-{symbol}",
        "tick_size": Decimal("0.05"),
        "lot_size": 1,
        **extra,
    }


class TestTheUpsertRefuses:
    @pytest.mark.parametrize(
        ("rows", "message"),
        [
            pytest.param([_row("ZZREF1", sector="Power")], "set_sectors", id="a-sector"),
            pytest.param(
                [_row("ZZREF1", name="A"), _row("ZZREF2")], "same columns", id="mixed-columns"
            ),
            pytest.param(
                [_row("ZZREF1", first_seen=dt.date(2026, 1, 1))], "first_seen", id="a-table-column"
            ),
            pytest.param([_row("ZZREF1"), _row("ZZREF1")], "twice", id="a-duplicate"),
            pytest.param(
                [{"tradingsymbol": "ZZREF1", "broker_token": "t", "tick_size": 1, "lot_size": 1}],
                "tradingsymbol and exchange",
                id="no-exchange",
            ),
        ],
    )
    async def test_it_refuses_before_writing(self, inside, conn, rows, message: str) -> None:
        with pytest.raises(ValueError, match=message):
            async with db_engine.unit_of_work(inside) as session:
                await InstrumentRepository(session).upsert(rows)
        counted = await conn.execute(
            text("SELECT count(*) FROM instruments WHERE tradingsymbol LIKE 'ZZREF%'")
        )
        assert counted.scalar_one() == 0


class TestSetSectors:
    async def test_it_returns_the_previous_sector_of_what_it_changed(self, inside, conn) -> None:
        await _sync(inside, DUMP)
        assert await _set(inside, {"INFY": "Information Technology"}) == {"INFY": None}
        assert await _set(inside, {"INFY": "Information Technology"}) == {}
        assert await _set(inside, {"INFY": "Financial Services"}) == {
            "INFY": "Information Technology"
        }
        assert await _column(conn, "sector", ["INFY"]) == {"INFY": "Financial Services"}

    @pytest.mark.parametrize("bad", ["IT", "", "Information technology services", None])
    async def test_a_name_outside_nses_list_is_refused_and_nothing_written(
        self, inside, conn, bad
    ) -> None:
        await _sync(inside, DUMP)
        with pytest.raises(ValueError, match="not one of NSE's sectors"):
            await _set(inside, {"TCS": "Information Technology", "INFY": bad})
        assert await _column(conn, "sector", ["TCS", "INFY"]) == {"TCS": None, "INFY": None}

    async def test_a_symbol_the_master_lacks_is_refused_and_nothing_written(
        self, inside, conn
    ) -> None:
        await _sync(inside, DUMP)
        with pytest.raises(UnknownSymbolError, match="ZZNOTLISTED"):
            await _set(inside, {"TCS": "Information Technology", "ZZNOTLISTED": "Power"})
        assert await _column(conn, "sector", ["TCS"]) == {"TCS": None}

    async def test_another_exchanges_listing_is_not_touched(self, inside, conn) -> None:
        """The master holds NSE only today; a BSE row of the same symbol must
        not take an NSE classification if one ever appears."""
        await _sync(inside, DUMP)
        await conn.execute(
            text(
                "INSERT INTO instruments (tradingsymbol, exchange, broker_token, tick_size, "
                "lot_size) VALUES ('INFY', 'BSE', 'bse-infy', 0.05, 1)"
            )
        )
        await _set(inside, {"INFY": "Information Technology"})
        bse = await conn.execute(
            text("SELECT sector FROM instruments WHERE exchange = 'BSE' AND tradingsymbol = 'INFY'")
        )
        assert bse.scalar_one() is None
        assert await _column(conn, "sector", ["INFY"]) == {"INFY": "Information Technology"}


class TestTheSectorSync:
    """AC1 and AC3, with the sector sync's own repository store."""

    async def test_every_constituent_gets_the_files_sector(self, inside, conn) -> None:
        await _sync(inside, DUMP)
        report = await SectorSync(RepositorySectorStore(inside)).run(
            as_of=AS_OF, raw=NIFTY500, source="saved"
        )
        oracle = _sectors_by_file()
        assert (report.classified, report.sectors, len(report.newly)) == (500, 20, 500)
        assert await _column(conn, "sector", list(oracle)) == oracle
        classified = await conn.execute(
            text("SELECT count(*) FROM instruments WHERE exchange = 'NSE' AND sector IS NOT NULL")
        )
        assert classified.scalar_one() == 500

    async def test_a_second_run_writes_nothing(self, inside) -> None:
        await _sync(inside, DUMP)
        sync = SectorSync(RepositorySectorStore(inside))
        await sync.run(as_of=AS_OF, raw=NIFTY500)
        again = await sync.run(as_of=AS_OF, raw=NIFTY500)
        assert (len(again.newly), again.reclassified, again.unchanged) == (0, (), 500)

    async def test_a_reclassification_is_written_and_named(self, inside, conn) -> None:
        await _sync(inside, DUMP)
        await _set(inside, {"INFY": "Financial Services"})
        report = await SectorSync(RepositorySectorStore(inside)).run(as_of=AS_OF, raw=NIFTY500)
        assert report.reclassified == (("INFY", "Financial Services", "Information Technology"),)
        assert await _column(conn, "sector", ["INFY"]) == {"INFY": "Information Technology"}

    async def test_a_bulk_reclassification_waits_for_the_operator(self, inside, conn) -> None:
        """More than MAX_RECLASSIFIED names moving at once is refused and
        nothing written; accepted, every one is."""
        await _sync(inside, DUMP)
        moved = _moved(MAX_RECLASSIFIED + 1)
        await _set(inside, moved)
        sync = SectorSync(RepositorySectorStore(inside))
        with pytest.raises(SectorSourceError, match="--accept-reclassifications"):
            await sync.run(as_of=AS_OF, raw=NIFTY500)
        assert await _column(conn, "sector", list(moved)) == moved
        report = await sync.run(as_of=AS_OF, raw=NIFTY500, accept_reclassifications=True)
        assert len(report.reclassified) == MAX_RECLASSIFIED + 1
        oracle = _sectors_by_file()
        assert await _column(conn, "sector", list(oracle)) == oracle

    async def test_a_refused_file_leaves_every_sector_as_it_was(self, inside, conn) -> None:
        await _sync(inside, DUMP)
        sync = SectorSync(RepositorySectorStore(inside))
        await sync.run(as_of=AS_OF, raw=NIFTY500)
        oracle = _sectors_by_file()
        with pytest.raises(SectorSourceError, match="'Software' for TCS"):
            await sync.run(as_of=AS_OF, raw=_tampered("TCS", "Software"))
        assert await _column(conn, "sector", list(oracle)) == oracle

    async def test_a_sync_after_it_keeps_every_sector(self, inside, conn) -> None:
        """The morning order: sync, sectors, and tomorrow's sync again."""
        await _sync(inside, DUMP)
        await SectorSync(RepositorySectorStore(inside)).run(as_of=AS_OF, raw=NIFTY500)
        await _sync(inside, DUMP)
        oracle = _sectors_by_file()
        assert await _column(conn, "sector", list(oracle)) == oracle


CAPITAL = Decimal("500000")
NOW = dt.datetime(2026, 11, 23, 4, 30, tzinfo=dt.UTC)


def _rec(symbol: str) -> Recommendation:
    return Recommendation(
        correlation_id=UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
        symbol=symbol,
        strategy_id="orb_long_v1",
        direction=Direction.LONG,
        trigger_price=Decimal("1200.00"),
        suggested_stop=Decimal("1186.40"),
        timeframe_agreement=3,
        ai_confidence=Decimal("0.82"),
        ai_verdict=AIVerdict.CONFIRM,
        ai_rationale="probe",
        emitted_at=NOW,
    )


def _context(candidate_sector: str | None, held: tuple[OpenPosition, ...]) -> RiskContext:
    return RiskContext(
        kill_switch_active=False,
        unhealthy_services=(),
        realised_pnl_today=Decimal(0),
        unrealised_pnl_today=Decimal(0),
        charges_today=Decimal(0),
        consecutive_losses=0,
        daily_loss_halted=False,
        consecutive_loss_halted=False,
        now=NOW,
        squareoff_deadline=dt.datetime(2026, 11, 23, 9, 40, tzinfo=dt.UTC),
        capital=CAPITAL,
        slots_total=5,
        slots_used=len(held),
        symbol_sector=candidate_sector,
        open_positions=held,
        correlations={},
        lot_size=1,
        last_price=Decimal("1200.00"),
        size_factor=Decimal(1),
    )


class TestTheSectorCheckJudgesRealSectors:
    """The seam: the sectors the sync wrote, read back through the profile the
    risk context is built from, judged by check 9. Until E07-S07 every
    instrument's profile said None and the check refused every candidate."""

    async def test_the_cap_binds_within_a_real_sector_and_not_across(self, inside) -> None:
        await _sync(inside, DUMP)
        await SectorSync(RepositorySectorStore(inside)).run(as_of=AS_OF, raw=NIFTY500)
        async with db_engine.read_only(inside) as session:
            repo = InstrumentRepository(session)
            profiles = {s: await repo.profile(s) for s in ("ICICIBANK", "HDFCBANK", "INFY")}
        sector = {s: p["sector"] for s, p in profiles.items() if p is not None}
        assert sector == {
            "ICICIBANK": "Financial Services",
            "HDFCBANK": "Financial Services",
            "INFY": "Information Technology",
        }
        held = (
            OpenPosition(
                symbol="ICICIBANK",
                direction=Direction.LONG,
                quantity=2500,
                entry_price=Decimal("100"),
                stop_price=Decimal("95"),
                sector=sector["ICICIBANK"],
            ),
        )
        check = build_sector_exposure_check(Decimal("40")).fn
        refused = check(_rec("HDFCBANK"), _context(sector["HDFCBANK"], held))
        assert not refused.passed
        assert refused.reason is RejectReason.SECTOR_EXPOSURE_LIMIT
        assert "'Financial Services' already holds 50.0%" in refused.detail
        assert check(_rec("INFY"), _context(sector["INFY"], held)).passed

    async def test_an_instrument_outside_the_file_stays_unknown_and_is_refused(
        self, inside
    ) -> None:
        """AC3. UJJIVANSFB is an F&O stock outside the Nifty 500 (22 Nov 2026):
        unclassified, so refused - never guessed."""
        await _sync(inside, DUMP)
        await SectorSync(RepositorySectorStore(inside)).run(as_of=AS_OF, raw=NIFTY500)
        async with db_engine.read_only(inside) as session:
            profile = await InstrumentRepository(session).profile("UJJIVANSFB")
        assert profile == {"sector": None, "lot_size": 1}
        check = build_sector_exposure_check(Decimal("40")).fn
        with pytest.raises(ValueError, match="UJJIVANSFB has no sector classification"):
            check(_rec("UJJIVANSFB"), _context(profile["sector"], ()))


def _owner(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


@pytest.fixture
def deployed_master(deployed_database: dict[str, str]) -> Iterator[dict[str, str]]:
    """The Nifty 500 constituents (and UJJIVANSFB) in the deployed database's
    master, with no sector; removed afterwards, and any row that was there
    before put back to no sector."""
    wanted = sorted(set(_sectors_by_file()) | {"UJJIVANSFB"})
    with psycopg.connect(_owner(deployed_database["owner"]), autocommit=True) as db:
        before = {
            r[0]
            for r in db.execute(
                "SELECT tradingsymbol FROM instruments WHERE tradingsymbol = ANY(%s)", (wanted,)
            ).fetchall()
        }
        with db.cursor() as cur:
            cur.executemany(
                "INSERT INTO instruments (tradingsymbol, exchange, broker_token, tick_size, "
                "lot_size) VALUES (%s, 'NSE', %s, 0.05, 1) "
                "ON CONFLICT (exchange, tradingsymbol) DO NOTHING",
                [(s, f"sec-{i}") for i, s in enumerate(wanted)],
            )
        db.execute("UPDATE instruments SET sector = NULL WHERE tradingsymbol = ANY(%s)", (wanted,))
    yield deployed_database
    with psycopg.connect(_owner(deployed_database["owner"]), autocommit=True) as db:
        added = [s for s in wanted if s not in before]
        db.execute("DELETE FROM instruments WHERE tradingsymbol = ANY(%s)", (added,))
        db.execute("UPDATE instruments SET sector = NULL WHERE tradingsymbol = ANY(%s)", (wanted,))


def _stored(url: str, symbols: list[str]) -> dict[str, str | None]:
    with psycopg.connect(_owner(url)) as db:
        rows = db.execute(
            "SELECT tradingsymbol, sector FROM instruments WHERE tradingsymbol = ANY(%s)",
            (symbols,),
        ).fetchall()
    return {str(s): c for s, c in rows}


class TestTheCommand:
    """``scripts/sync_sectors.py`` as an operator runs it: a process of its own
    (SIT-011), under the services' login the real first-init script creates."""

    @staticmethod
    def _run(url: str, *argv: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # a fixed command: this interpreter, this repository's script
            [sys.executable, str(CODE / "scripts" / "sync_sectors.py"), *argv],
            env={**os.environ, "DATABASE_URL": url},
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def test_it_classifies_and_a_rerun_changes_nothing(self, deployed_master) -> None:
        first = self._run(deployed_master["svc"], "--file", str(NIFTY500_PATH))
        assert first.returncode == 0, first.stdout[-2000:] + first.stderr[-2000:]
        assert (
            "500 instrument(s) in 20 sector(s); 500 newly classified, 0 reclassified, 0 unchanged"
        ) in first.stdout
        assert "Placeholders, not yet listed: DUMMYHEG" in first.stdout
        oracle = _sectors_by_file()
        assert _stored(deployed_master["owner"], list(oracle)) == oracle
        assert _stored(deployed_master["owner"], ["UJJIVANSFB"]) == {"UJJIVANSFB": None}
        again = self._run(deployed_master["svc"], "--file", str(NIFTY500_PATH))
        assert again.returncode == 0, again.stderr[-2000:]
        assert "0 newly classified, 0 reclassified, 500 unchanged" in again.stdout

    def test_a_refused_file_exits_1_and_writes_nothing(self, deployed_master, tmp_path) -> None:
        bad = tmp_path / "ind_nifty500list.csv"
        bad.write_bytes(_tampered("TCS", "Software"))
        done = self._run(deployed_master["svc"], "--file", str(bad))
        assert done.returncode == 1, done.stdout[-2000:] + done.stderr[-2000:]
        assert "refused:" in done.stderr and "'Software' for TCS" in done.stderr
        oracle = _sectors_by_file()
        assert set(_stored(deployed_master["owner"], list(oracle)).values()) == {None}

    def test_a_bulk_reclassification_needs_the_operators_flag(self, deployed_master) -> None:
        first = self._run(deployed_master["svc"], "--file", str(NIFTY500_PATH))
        assert first.returncode == 0, first.stderr[-2000:]
        moved = _moved(MAX_RECLASSIFIED + 1)
        with psycopg.connect(_owner(deployed_master["owner"]), autocommit=True) as db:
            with db.cursor() as cur:
                cur.executemany(
                    "UPDATE instruments SET sector = %s "
                    "WHERE exchange = 'NSE' AND tradingsymbol = %s",
                    [(sector, symbol) for symbol, sector in moved.items()],
                )
        refused = self._run(deployed_master["svc"], "--file", str(NIFTY500_PATH))
        assert refused.returncode == 1, refused.stdout[-2000:] + refused.stderr[-2000:]
        assert "--accept-reclassifications" in refused.stderr
        assert _stored(deployed_master["owner"], list(moved)) == moved
        accepted = self._run(
            deployed_master["svc"], "--file", str(NIFTY500_PATH), "--accept-reclassifications"
        )
        assert accepted.returncode == 0, accepted.stderr[-2000:]
        assert f"{MAX_RECLASSIFIED + 1} reclassified" in accepted.stdout

    def test_a_login_that_could_rewrite_the_record_is_refused(self, deployed_master) -> None:
        done = self._run(deployed_master["owner"], "--file", str(NIFTY500_PATH))
        assert done.returncode == 2, done.stderr[-2000:]
        assert "refused:" in done.stderr and "algotrader_svc" in done.stderr

    def test_a_password_on_the_command_line_is_refused(self) -> None:
        done = self._run("", "--database-url", "postgresql+psycopg://u:" + "pw@localhost:1/x")
        assert done.returncode == 2
        assert "carries a password" in done.stderr

    def test_an_unreadable_file_is_a_usage_error(self, tmp_path) -> None:
        done = self._run("postgresql+psycopg://u@localhost:1/x", "--file", str(tmp_path / "no"))
        assert done.returncode == 2
        assert "cannot read --file" in done.stderr
