"""E11-S03: the 06:30 universe over the real readers, the real tables and NSE's own files.

The unit tests prove the stage's decisions over doubles. This proves the seams,
as the services' login, through the real pipeline and its checkpoint tables:
the base universe resolved against the master in the database (the Kite dump's
symbols of 22 Nov 2026) from NSE's Nifty 50 file; the sectors of NSE's Nifty
500 file written to that master; the REAL hard filters reading the day's status
rows and 20 sessions of daily bars, and every verdict stored in
``universe_filter``; the next morning comparing its list with the one the
checkpoint table holds (``PremarketRunRepository.latest_output``); and a stored
list of another index refusing the day before a verdict is written.

Every row is committed (the readers open their own sessions, as production
does), so the fixture removes what it added at both ends (QA-E15-28) - and
puts back the sector of any instrument that was there before.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import AsyncIterator, Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from algotrader.common.calendar import IST, MarketCalendar, load_holidays_with_status
from algotrader.common.config import UniverseConfig
from algotrader.common.db import engine as db_engine
from algotrader.common.db.premarket_runs import PremarketRunRepository, StageStatus
from algotrader.common.db.repositories import (
    BarRepository,
    DailyStatusRepository,
    InstrumentRepository,
    UniverseFilterRepository,
)
from algotrader.common.enums import SurveillanceCategory
from algotrader.premarket.data_sync import STAGE as DATA_SYNC
from algotrader.premarket.hard_filters import window
from algotrader.premarket.pipeline import (
    AlertKind,
    PipelineAlert,
    PremarketPipeline,
    RunStatus,
    StageContext,
    StageSpec,
)
from algotrader.premarket.universe import SOURCES, load_base_universe
from algotrader.premarket.universe_stage import STAGE, build_universe_stage, universe_spec

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
FIXTURES = CODE / "tests" / "fixtures" / "universe"
_STATUS = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
CAL = MarketCalendar(_STATUS.dates, covers_years=_STATUS.covers_years)
D = Decimal
CRORE = D(10) ** 7
EARLIEST, EARLIER = dt.date(2026, 12, 11), dt.date(2026, 12, 14)
T, T2 = dt.date(2026, 12, 15), dt.date(2026, 12, 16)
SESSIONS = sorted(set(window(CAL, T)) | set(window(CAL, T2)))
KITE = sorted(
    line
    for line in (FIXTURES / "nse_eq_symbols_20261122.txt").read_text("utf-8").splitlines()
    if line and not line.startswith("#")
)
CONFIG = UniverseConfig(base="nifty50")


def _file(base: str, _source: str = SOURCES[0]) -> bytes:
    return (FIXTURES / f"ind_{base}list.csv").read_bytes()


BASE = load_base_universe(CONFIG, as_of=T, master=KITE, fetch=_file).symbols
#: Three stocks the day's status rows exclude; the rest of the base survives.
FLAGGED: dict[str, tuple[dict[str, Any], tuple[str, ...]]] = {
    BASE[0]: ({"is_t2t": True}, ("exclude_t2t",)),
    BASE[1]: (
        {"is_asm": True, "asm_category": SurveillanceCategory.SHORT_TERM},
        ("exclude_asm_gsm",),
    ),
    BASE[2]: ({"has_earnings_today": None}, ("exclude_earnings_today",)),
}
#: The stock the data sync says moved beyond its band with no recorded action.
SHIFTED = BASE[3]


def _plain(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _wipe(owner: str, before: Mapping[str, str | None]) -> None:
    with psycopg.connect(_plain(owner), autocommit=True) as conn:
        conn.execute(
            "DELETE FROM premarket_run WHERE trade_date = ANY(%s)", ([EARLIEST, EARLIER, T, T2],)
        )
        conn.execute("DELETE FROM universe_filter WHERE trade_date = ANY(%s)", ([T, T2],))
        conn.execute(
            "DELETE FROM instrument_daily_status WHERE trade_date = ANY(%s) AND symbol_id IN "
            "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
            ([T, T2], list(BASE)),
        )
        conn.execute(
            "DELETE FROM ohlcv WHERE timeframe = '1d' AND ts = ANY(%s) AND symbol_id IN "
            "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
            ([_open(d) for d in SESSIONS], list(BASE)),
        )
        conn.execute(
            "DELETE FROM instruments WHERE tradingsymbol = ANY(%s)",
            ([s for s in KITE if s not in before],),
        )
        with conn.cursor() as cur:
            cur.executemany(
                "UPDATE instruments SET sector = %s WHERE tradingsymbol = %s",
                [(sector, s) for s, sector in before.items()],
            )


def _open(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time(9, 15), tzinfo=IST).astimezone(dt.UTC)


def _bar(sid: int, day: dt.date) -> dict[str, Any]:
    close = D("2500")
    return {
        "symbol_id": sid,
        "timeframe": "1d",
        "ts": _open(day),
        "open": close,
        "high": close + 40,
        "low": close - 40,
        "close": close,
        "volume": 1_000_000,
        "trade_count": 10,
        "vwap": close,
        "synthetic": False,
    }


def _status(sid: int, day: dt.date, over: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "symbol_id": sid,
        "trade_date": day,
        "is_t2t": False,
        "is_asm": False,
        "asm_category": None,
        "is_gsm": False,
        "gsm_stage": None,
        "is_fno_ban": False,
        "has_earnings_today": False,
        "has_circuit_band": False,  # NSE's "No Band"
        "circuit_band_pct": None,
        "market_cap_rs": 12_000 * CRORE,
        **over,
    }


@pytest.fixture
def seeded(deployed_database: dict[str, str]) -> Iterator[dict[str, str]]:
    owner = deployed_database["owner"]
    with psycopg.connect(_plain(owner)) as conn:
        before: dict[str, str | None] = dict(
            conn.execute(
                "SELECT tradingsymbol, sector FROM instruments WHERE tradingsymbol = ANY(%s)",
                (KITE,),
            ).fetchall()
        )
    _wipe(owner, before)
    with psycopg.connect(_plain(owner), autocommit=True) as conn, conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO instruments (tradingsymbol, exchange, broker_token, tick_size, lot_size) "
            "VALUES (%s, 'NSE', %s, 0.05, 1) ON CONFLICT (exchange, tradingsymbol) DO NOTHING",
            [(s, f"us-{i}") for i, s in enumerate(KITE)],
        )
    yield deployed_database
    _wipe(owner, before)


@pytest.fixture
async def svc(seeded: dict[str, str]) -> AsyncIterator[Any]:
    engine = db_engine.create_engine_from_url(seeded["svc"])
    factory = db_engine.create_session_factory(engine)
    async with db_engine.unit_of_work(factory) as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        bars, statuses = [], []
        for symbol in BASE:
            sid = await instruments.symbol_id(symbol)
            bars += [_bar(sid, day) for day in SESSIONS]
            over = FLAGGED[symbol][0] if symbol in FLAGGED else {}
            statuses += [_status(sid, day, over) for day in (T, T2)]
        await BarRepository(session, instruments).bulk_upsert(bars)
        await DailyStatusRepository(session, instruments).upsert(statuses)
    yield engine
    await engine.dispose()


class Synced:
    """The 05:30 stage's place: the account the universe reads."""

    async def run(self, ctx: StageContext) -> dict[str, Any]:
        return {
            "trade_date": ctx.trade_date.isoformat(),
            "level_shifts": [SHIFTED, "NOTINBASE"],
            "sources": {"bar_check": {"outcome": "CLEAN", "level_shifts": 2}},
        }


class Sink:
    def __init__(self) -> None:
        self.alerts: list[PipelineAlert] = []

    async def send(self, alert: PipelineAlert) -> None:
        self.alerts.append(alert)


async def _morning(engine: Any, day: dt.date, sink: Sink, fetched: list[str]) -> Any:
    def fetch(base: str, source: str) -> bytes:
        fetched.append(base)
        return _file(base, source)

    factory = db_engine.create_session_factory(engine)
    runs = PremarketRunRepository(engine)
    stage = build_universe_stage(factory, CAL, CONFIG, runs=runs, alerts=sink, nfo_rows=None,
                                 fetch=fetch)  # fmt: skip
    specs = [StageSpec(DATA_SYNC, dt.time(6, 30), Synced()), universe_spec(stage)]
    return await PremarketPipeline(
        specs,
        store=runs,
        calendar=CAL,
        alerts=sink,
        clock=lambda: dt.datetime.combine(day, dt.time(5, 30), tzinfo=IST),
    ).run(day, fingerprint="fp")


async def _verdicts(engine: Any, day: dt.date) -> dict[str, tuple[str, ...]]:
    factory = db_engine.create_session_factory(engine)
    async with db_engine.read_only(factory) as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        rows = await UniverseFilterRepository(session, instruments).for_day(day)
    return {s: tuple(r["excluded_by"]) for s, r in rows.items()}


class TestTheMorning:
    async def test_the_base_is_filtered_and_every_verdict_stored(self, svc: Any) -> None:
        sink, fetched = Sink(), []
        outcome = await _morning(svc, T, sink, fetched)
        assert outcome.status is RunStatus.COMPLETE, outcome.reason
        out = outcome.outputs[STAGE]
        stored = await _verdicts(svc, T)
        assert set(stored) == set(BASE)
        assert {s: v for s, v in stored.items() if v} == {s: v[1] for s, v in FLAGGED.items()}
        assert out["survivors"] == sorted(set(BASE) - set(FLAGGED))
        assert out["filters"]["stored"] == len(BASE)
        assert out["base"]["symbols"] == list(BASE)
        assert out["reconstitution"] == {"against": None, "why": "no earlier universe"}
        assert fetched == ["nifty50", "nifty500"]

    async def test_the_sectors_are_written_to_the_master_the_filters_read(self, svc: Any) -> None:
        outcome = await _morning(svc, T, Sink(), [])
        sectors = outcome.outputs[STAGE]["sectors"]
        assert sectors["outcome"] == "STORED"
        factory = db_engine.create_session_factory(svc)
        async with db_engine.read_only(factory) as session:
            held = await InstrumentRepository(session).sectors_of(KITE)
        assert held["RELIANCE"] == "Oil Gas & Consumable Fuels"
        assert held["TCS"] == "Information Technology"
        assert sum(1 for v in held.values() if v) == sectors["classified"] > 450

    async def test_a_shifted_survivor_is_carried_and_alerted_once(self, svc: Any) -> None:
        sink = Sink()
        outcome = await _morning(svc, T, sink, [])
        out = outcome.outputs[STAGE]
        assert SHIFTED in out["survivors"]
        assert out["level_shifted_survivors"] == [SHIFTED]
        assert [(a.kind, a.stage) for a in sink.alerts] == [(AlertKind.ATTENTION, STAGE)]
        assert SHIFTED in sink.alerts[0].detail

    async def test_a_rerun_reuses_the_checkpoint_and_changes_nothing(self, svc: Any) -> None:
        fetched: list[str] = []
        first = await _morning(svc, T, Sink(), fetched)
        again = await _morning(svc, T, Sink(), fetched)
        assert again.status is RunStatus.COMPLETE
        assert all(r.reused for r in again.stages)
        assert again.outputs[STAGE] == first.outputs[STAGE]
        assert fetched == ["nifty50", "nifty500"]


class TestTheNextMorning:
    async def test_it_compares_its_list_with_the_one_the_table_holds(self, svc: Any) -> None:
        await _morning(svc, T, Sink(), [])
        outcome = await _morning(svc, T2, Sink(), [])
        assert outcome.status is RunStatus.COMPLETE, outcome.reason
        assert outcome.outputs[STAGE]["reconstitution"] == {
            "against": T.isoformat(),
            "added": [],
            "removed": [],
        }
        assert set(await _verdicts(svc, T2)) == set(BASE)

    async def test_another_index_in_the_last_list_stops_the_day_before_a_verdict(
        self, svc: Any
    ) -> None:
        # The last universe the table holds is the Nifty Next 50 under the
        # Nifty 50's name: the same size, every name different.
        nifty100 = load_base_universe(
            UniverseConfig(base="nifty100"), as_of=T, master=KITE, fetch=_file
        ).symbols
        next50 = [s for s in nifty100 if s not in set(BASE)]

        class Earlier:
            async def run(self, ctx: StageContext) -> dict[str, Any]:
                return {"base": {"name": "nifty50", "symbols": next50}}

        runs = PremarketRunRepository(svc)
        await PremarketPipeline(
            [StageSpec(STAGE, dt.time(7, 30), Earlier())],
            store=runs,
            calendar=CAL,
            clock=lambda: dt.datetime.combine(EARLIER, dt.time(5, 30), tzinfo=IST),
        ).run(EARLIER, fingerprint="fp")
        sink = Sink()
        outcome = await _morning(svc, T, sink, [])
        assert outcome.status is RunStatus.DEGRADED
        record = (await runs.checkpoints(T))[STAGE]
        assert record.status is StageStatus.FAILED
        assert f"since {EARLIER.isoformat()}" in record.detail
        assert "another index's, or wrong" in record.detail
        assert await _verdicts(svc, T) == {}
        assert [a.kind for a in sink.alerts] == [AlertKind.FAILED, AlertKind.DEGRADED]


class TestTheLastUniverse:
    async def test_the_latest_completed_output_before_the_date_is_read(self, svc: Any) -> None:
        runs = PremarketRunRepository(svc)

        class Says:
            def __init__(self, fail: bool) -> None:
                self.fail = fail

            async def run(self, ctx: StageContext) -> dict[str, Any]:
                if self.fail:
                    raise RuntimeError("refused")
                return {"day": ctx.trade_date.isoformat()}

        async def run(day: dt.date, *, fail: bool) -> None:
            await PremarketPipeline(
                [StageSpec(STAGE, dt.time(7, 30), Says(fail))],
                store=runs,
                calendar=CAL,
                clock=lambda: dt.datetime.combine(day, dt.time(5, 30), tzinfo=IST),
            ).run(day, fingerprint="fp")

        assert await runs.latest_output(STAGE, before=T2) is None
        await run(EARLIEST, fail=False)
        await run(EARLIER, fail=False)
        await run(T, fail=True)  # FAILED: not a universe
        await run(T2, fail=False)  # not BEFORE T2
        assert await runs.latest_output(STAGE, before=T2) == (EARLIER, {"day": "2026-12-14"})
        assert await runs.latest_output(STAGE, before=EARLIER) == (EARLIEST, {"day": "2026-12-11"})
        assert await runs.latest_output(STAGE, before=EARLIEST) is None
        assert await runs.latest_output(DATA_SYNC, before=T2) is None
