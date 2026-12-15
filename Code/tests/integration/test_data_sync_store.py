"""E11-S02: the 05:30 data sync over the real syncs, the real tables and NSE's own files.

Trade date 9 Nov 2026 - the Monday after the Muhurat session. Its archives
are what an evening's online run leaves, from NSE's real files: the roster,
the price-band list and the security master NSE wrote on the Muhurat Sunday
(8 Nov), the F&O ban list for 9 Nov, and a PR file for every session of the
earnings window (synthetic, laid out as NSE's - ``tests/pr_files.py``). There
is no bhavcopy or index file for 6 Nov in the fixtures, so those two and the
check of 6 Nov's stored bars are what an offline run cannot store: the stage
must FAIL naming exactly them - and the five that did store must have written
their columns. The stage runs as the services' login, as the morning will,
through the real pipeline and its checkpoint tables.

Two seams the doubles cannot show have a trade date of their own: 23 Nov 2026,
whose previous session (20 Nov) has a real bhavcopy in the fixtures, so the
check reads the bars the same morning just stored from it; and the open
positions the roster's "held and flagged" is asked about, read from the real
positions table.
"""

from __future__ import annotations

import datetime as dt
import gzip
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import psycopg
import pytest

from algotrader.common.calendar import IST, MarketCalendar, load_holidays_with_status
from algotrader.common.config import HardFilters
from algotrader.common.db import engine as db_engine
from algotrader.common.db.premarket_runs import PremarketRunRepository
from algotrader.premarket.bar_quality import QualityReport
from algotrader.premarket.bhavcopy import BhavcopyArchive, DayOutcome, DayResult
from algotrader.premarket.cas import MasterArchive
from algotrader.premarket.corporate_events import EarningsWindow, PrArchive
from algotrader.premarket.data_sync import STAGE, build_data_sync, data_sync_spec
from algotrader.premarket.fno_ban import FnoBanArchive
from algotrader.premarket.index_closes import IndexDayResult
from algotrader.premarket.pipeline import (
    PremarketPipeline,
    RunStatus,
    StageContext,
    StageSpec,
)
from algotrader.premarket.price_bands import BandListArchive
from algotrader.premarket.surveillance import RosterArchive
from tests.pr_files import fill_archive, make_zip, mcap_member, mcap_row, window_of

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
FIXTURES = CODE / "tests" / "fixtures"
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
T = dt.date(2026, 11, 9)
NOV06, NOV08 = dt.date(2026, 11, 6), dt.date(2026, 11, 8)
KITE = sorted(
    line
    for line in (FIXTURES / "universe" / "nse_eq_symbols_20261122.txt")
    .read_text("utf-8")
    .splitlines()
    if line and not line.startswith("#")
)
RELIANCE_CAP = "1900000000000.00"
#: The PR file of 6 Nov, the eve of 9 Nov: no action, one market cap.
EVE_FILE = make_zip(NOV06, mcap=mcap_member(NOV06, [mcap_row(NOV06, "RELIANCE", RELIANCE_CAP)]))
#: The Monday whose previous session's bhavcopy the fixtures hold.
T2, NOV20 = dt.date(2026, 11, 23), dt.date(2026, 11, 20)
NOV20_OPEN = dt.datetime(2026, 11, 20, 3, 45, tzinfo=dt.UTC)
BHAV_NOV20 = (FIXTURES / "bhavcopy" / "BhavCopy_NSE_CM_0_0_0_20261120_F_0000.csv.zip").read_bytes()
#: Two open positions: one the 8 Nov roster puts under a measure, one it does not.
HELD = {"A2ZINFRA": uuid.UUID(int=0xE1102A), "RELIANCE": uuid.UUID(int=0xE1102B)}


def _gunzip(path: Path) -> bytes:
    return gzip.decompress(path.read_bytes())


def _evening(root: Path) -> None:
    """What the online run of the evenings before 9 Nov left in the archives."""
    RosterArchive(root / "surveillance").write(
        NOV08, _gunzip(FIXTURES / "surveillance" / "REG1_IND081126.csv.gz")
    )
    FnoBanArchive(root / "fno_ban").write(
        T, _gunzip(FIXTURES / "fno_ban" / "fo_secban_09112026.csv.gz")
    )
    BandListArchive(root / "price_bands").write(
        NOV08, _gunzip(FIXTURES / "price_bands" / "sec_list_08112026.csv.gz")
    )
    MasterArchive(root / "cas").write(
        NOV08, (FIXTURES / "cas" / "NSE_CM_security_08112026.csv.gz").read_bytes()
    )
    fill_archive(PrArchive(root / "pr"), T, CAL, window_of(T, CAL, {NOV06: EVE_FILE}))


def _plain(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _wipe(owner: str, before: set[str]) -> None:
    with psycopg.connect(_plain(owner), autocommit=True) as conn:
        conn.execute("DELETE FROM premarket_run WHERE trade_date = ANY(%s)", ([T, T2],))
        conn.execute("DELETE FROM instrument_daily_status WHERE trade_date = ANY(%s)", ([T, T2],))
        conn.execute("DELETE FROM corporate_action WHERE source LIKE 'nse:PR%%'")
        conn.execute("DELETE FROM positions WHERE correlation_id = ANY(%s)", (list(HELD.values()),))
        conn.execute(
            "DELETE FROM ohlcv WHERE timeframe = '1d' AND ts = %s AND symbol_id IN "
            "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
            (NOV20_OPEN, KITE),
        )
        added = [s for s in KITE if s not in before]
        conn.execute("DELETE FROM instruments WHERE tradingsymbol = ANY(%s)", (added,))


@pytest.fixture
def seeded(deployed_database: dict[str, str]) -> Iterator[dict[str, str]]:
    owner = deployed_database["owner"]
    with psycopg.connect(_plain(owner)) as conn:
        before = {r[0] for r in conn.execute("SELECT tradingsymbol FROM instruments").fetchall()}
    _wipe(owner, before)
    with psycopg.connect(_plain(owner), autocommit=True) as conn, conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO instruments (tradingsymbol, exchange, broker_token, tick_size, lot_size) "
            "VALUES (%s, 'NSE', %s, 0.05, 1) ON CONFLICT (exchange, tradingsymbol) DO NOTHING",
            [(s, f"ds-{i}") for i, s in enumerate(KITE)],
        )
    yield deployed_database
    _wipe(owner, before)


@pytest.fixture
async def svc(seeded: dict[str, str]) -> AsyncIterator[Any]:
    engine = db_engine.create_engine_from_url(seeded["svc"])
    yield engine
    await engine.dispose()


def _stage(engine: Any, root: Path) -> Any:
    return build_data_sync(
        db_engine.create_session_factory(engine),
        CAL,
        archive_root=root,
        earnings=EarningsWindow.from_config(HardFilters()),
        master=None,
        offline=True,
    )


class Reads:
    """The 06:30 stage's place."""

    def __init__(self) -> None:
        self.calls, self.seen = 0, None

    async def run(self, ctx: StageContext) -> dict[str, Any]:
        self.calls += 1
        self.seen = ctx.output(STAGE)
        return {"read": True}


def _pipeline(engine: Any, stage: Any, reads: Reads, day: dt.date = T) -> PremarketPipeline:
    return PremarketPipeline(
        [data_sync_spec(stage), StageSpec("universe", dt.time(7), reads)],
        store=PremarketRunRepository(engine),
        calendar=CAL,
        clock=lambda: dt.datetime.combine(day, dt.time(5, 30), tzinfo=IST),
    )


def _ctx(day: dt.date) -> StageContext:
    deadline = dt.datetime.combine(day, dt.time(6, 30), tzinfo=IST)
    return StageContext(trade_date=day, deadline=deadline, upstream={})


def _hold(owner: str) -> None:
    """``HELD``'s positions, open since the session before - left over."""
    opened = dt.datetime(2026, 11, 6, 4, 0, tzinfo=dt.UTC)
    with psycopg.connect(_plain(owner), autocommit=True) as conn:
        for slot, (symbol, correlation_id) in enumerate(HELD.items()):
            conn.execute(
                "INSERT INTO positions (correlation_id, symbol_id, slot_index, direction, "
                "quantity, entry_price, stop_price, opened_at, squareoff_deadline, status) "
                "SELECT %s, id, %s, 'LONG', 10, 100, 95, %s, %s, 'OPEN' FROM instruments "
                "WHERE exchange = 'NSE' AND tradingsymbol = %s",
                (correlation_id, slot, opened, opened + dt.timedelta(hours=5, minutes=30), symbol),
            )


def _bars_on(owner: str, open_ts: dt.datetime) -> int:
    with psycopg.connect(_plain(owner)) as conn:
        row = conn.execute(
            "SELECT count(*) FROM ohlcv WHERE timeframe = '1d' AND ts = %s", (open_ts,)
        ).fetchone()
    assert row is not None
    return int(row[0])


def _status(owner: str) -> dict[str, tuple[Any, ...]]:
    with psycopg.connect(_plain(owner)) as conn:
        rows = conn.execute(
            "SELECT i.tradingsymbol, s.is_asm, s.is_gsm, s.is_t2t, s.is_fno_ban, "
            "s.has_circuit_band, s.circuit_band_pct, s.is_cas_stock, s.has_earnings_today, "
            "s.market_cap_rs FROM instrument_daily_status s "
            "JOIN instruments i ON i.id = s.symbol_id WHERE s.trade_date = %s",
            (T,),
        ).fetchall()
    return {str(r[0]): tuple(r[1:]) for r in rows}


def _checkpoint(owner: str, day: dt.date = T) -> tuple[str, str, Any]:
    with psycopg.connect(_plain(owner)) as conn:
        row = conn.execute(
            "SELECT status, detail, output FROM premarket_checkpoint "
            "WHERE trade_date = %s AND stage = %s",
            (day, STAGE),
        ).fetchone()
    assert row is not None
    return str(row[0]), str(row[1]), row[2]


class StoredBars:
    async def sync_day(self, day: dt.date, /) -> DayResult:
        return DayResult(day, DayOutcome.STORED, bars=2400, source="archive")


class StoredIndices:
    async def sync_day(self, day: dt.date, /) -> IndexDayResult:
        return IndexDayResult(day, DayOutcome.STORED, stored=140, source="archive")


class CleanCheck:
    async def validate(self, start: dt.date, end: dt.date, /) -> QualityReport:
        return QualityReport(start, end, sessions=1, bars=2400, verified=1)


def _with_the_session(stage: Any) -> Any:
    """The three sources the fixtures hold no 6 Nov file for, answering
    STORED - so the stage can complete over the five real ones."""
    return replace(
        stage, bhavcopy=StoredBars(), index_closes=StoredIndices(), bar_check=CleanCheck()
    )


class TestAMorningOverTheRealSyncs:
    async def test_what_did_not_store_is_named_and_what_did_is_written(
        self, seeded: dict[str, str], svc: Any, tmp_path: Path
    ) -> None:
        _evening(tmp_path)
        reads = Reads()
        outcome = await _pipeline(svc, _stage(svc, tmp_path), reads).run(T, fingerprint="fp")

        assert outcome.status is RunStatus.DEGRADED
        status, detail, output = _checkpoint(seeded["owner"])
        assert status == "FAILED"
        assert output is None
        named = "(bhavcopy, bar_check, index_closes)"
        assert detail.startswith(f"DataSyncError: 3 of 9 sources not stored for {T} {named}: ")
        assert "bhavcopy MISSING (not in the archive (offline run))" in detail
        assert "bar_check ERRORS (1 error(s): MISSING_SESSION)" in detail
        assert "index_closes MISSING (not in the archive (offline run))" in detail
        for stored in ("surveillance", "fno_ban", "price_bands", "cas", "corporate_events"):
            assert stored not in detail
        assert reads.calls == 0

        # Every source that stored wrote its column, for the instruments it names.
        rows = _status(seeded["owner"])
        asm, gsm, t2t, ban, banded, pct, cas, earnings, cap = rows["RELIANCE"]
        # RELIANCE has derivatives: NSE lists it "No Band" (E04-S04).
        assert (asm, gsm, t2t, ban, banded, pct, cas, earnings) == (
            False, False, False, False, False, None, True, False,
        )  # fmt: skip
        assert str(cap) == RELIANCE_CAP
        assert rows["KAYNES"][3] is True  # NSE's ban list for 9 Nov 2026
        assert all(r[3] is not None and r[7] is not None for r in rows.values())

    async def test_a_morning_with_every_source_completes_and_feeds_the_next_stage(
        self, seeded: dict[str, str], svc: Any, tmp_path: Path
    ) -> None:
        _evening(tmp_path)
        reads = Reads()
        stage = _with_the_session(_stage(svc, tmp_path))
        outcome = await _pipeline(svc, stage, reads).run(T, fingerprint="fp")

        assert outcome.status is RunStatus.COMPLETE
        status, _, output = _checkpoint(seeded["owner"])
        assert status == "COMPLETED"
        assert output["trade_date"] == "2026-11-09"
        assert output["session"] == "2026-11-06"
        assert {k: v["outcome"] for k, v in output["sources"].items()} == {
            "instrument_master": "NOT_RUN",
            "bhavcopy": "STORED",
            "corporate_events": "STORED",
            "bar_check": "CLEAN",
            "index_closes": "STORED",
            "surveillance": "STORED",
            "fno_ban": "STORED",
            "price_bands": "STORED",
            "cas": "STORED",
        }
        assert output["sources"]["surveillance"]["roster"] == "2026-11-08"
        assert output["sources"]["fno_ban"]["banned_named"] == ["KAYNES"]
        assert output["sources"]["corporate_events"]["eve"] == "2026-11-06"
        assert reads.seen == output

    async def test_a_second_run_writes_the_same_rows(
        self, seeded: dict[str, str], svc: Any, tmp_path: Path
    ) -> None:
        _evening(tmp_path)
        stage = _with_the_session(_stage(svc, tmp_path))
        ctx = _ctx(T)
        first = await stage.run(ctx)
        rows = _status(seeded["owner"])
        again = await stage.run(ctx)
        assert _status(seeded["owner"]) == rows
        assert again == first
        assert len(rows) > 2000


class TestTheSeamsTheDoublesStandIn:
    async def test_the_check_reads_the_bars_the_morning_just_stored(
        self, seeded: dict[str, str], svc: Any, tmp_path: Path
    ) -> None:
        BhavcopyArchive(tmp_path / "bhavcopy").write(NOV20, BHAV_NOV20)
        outcome = await _pipeline(svc, _stage(svc, tmp_path), Reads(), day=T2).run(
            T2, fingerprint="fp"
        )

        assert outcome.status is RunStatus.DEGRADED  # nothing else is archived for T2
        status, detail, _ = _checkpoint(seeded["owner"], T2)
        assert status == "FAILED"
        assert "index_closes MISSING" in detail
        assert "bhavcopy " not in detail  # stored ...
        assert "bar_check " not in detail  # ... and compared with the file it came from
        assert _bars_on(seeded["owner"], NOV20_OPEN) > 3000

    async def test_a_held_position_the_roster_flags_is_named(
        self, seeded: dict[str, str], svc: Any, tmp_path: Path
    ) -> None:
        _evening(tmp_path)
        _hold(seeded["owner"])
        out = await _with_the_session(_stage(svc, tmp_path)).run(_ctx(T))

        assert out["held_flagged"] == ["A2ZINFRA"]  # RELIANCE is held and under no measure
        assert out["sources"]["surveillance"]["held_flagged"] == ["A2ZINFRA"]
