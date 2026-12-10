"""E23-S08: the execution service as ``python -m algotrader.execution`` builds it.

Everything is the production wiring - :func:`build_execution` over the
shipped ``config/system.yaml``, the services' database login, real Redis, the
real paper broker, the strategy registry, the heartbeat health gate and every
live input producer. The test changes three things only: the clock (anchored
at 10:30 IST on a trading day, then running in real time), the autonomy level
(the shipped L1 places nothing, by design), and the reconciliation interval.

The world outside the service is played by hand, as its producers would play
it: the other six services' heartbeats, a quote in ``state:quote``, the ATR in
``state:indicator`` and a Recommendation on ``stream:signals``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
import redis as sync_redis
import yaml

from algotrader.broker.adapter import Venue
from algotrader.common.calendar import MarketCalendar
from algotrader.common.config import AppConfig
from algotrader.common.db import engine as db_engine
from algotrader.common.db.repositories import InstrumentRepository, StrategyRepository
from algotrader.common.entrypoint import EXIT_REFUSED
from algotrader.common.enums import AIVerdict, Direction, Timeframe
from algotrader.common.events import stream as streams
from algotrader.common.events.envelope import Envelope
from algotrader.common.health import TRADING_SERVICES, HeartbeatWriter, ServiceState
from algotrader.common.models.market import Bar
from algotrader.common.models.trading import Recommendation
from algotrader.common.redis import keys, state
from algotrader.common.redis.client import build_client
from algotrader.common.secrets import EnvSecretsProvider
from algotrader.execution.composition import (
    SESSION_STORY,
    CommittedOrders,
    CommittedPositions,
    ExecutionProcess,
    LiveRefusedError,
    StartRefusedError,
    _Units,
    build_execution,
)
from algotrader.execution.halt import HaltReason
from algotrader.execution.positions import ProtectedPosition
from algotrader.execution.service import SERVICE
from algotrader.indicators.engine import IndicatorSet
from algotrader.indicators.publish import publish_indicator_state
from algotrader.ingest.quotes import QuoteState
from algotrader.strategy.dsl import load_strategy_yaml
from algotrader.strategy.registry import StrategyRegistry
from tests.approvals import walk
from tests.doubles import live_config

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
CONFIG = CODE / "config"
DOC = load_strategy_yaml((CONFIG / "strategies" / "orb_classic.yaml").read_text())
SYMBOL = "E2EPAPER"
TRADE_DATE = dt.date(2026, 8, 25)
START = dt.datetime(2026, 8, 25, 5, 0, tzinfo=dt.UTC)  # 10:30 IST
PRICE = Decimal("1200.00")


def _plain(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _wipe(owner: str) -> None:
    with psycopg.connect(_plain(owner), autocommit=True) as conn:
        for table in (
            "orders",
            "positions",
            "instrument_daily_status",
            "strategy_performance",
            "strategy_approval",
            "strategy_state_change",
            "strategy_validation",
            "strategy",
        ):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM instruments WHERE tradingsymbol = %s", (SYMBOL,))


def _config(**overrides: Any) -> AppConfig:
    """The SHIPPED configuration, with ``overrides`` merged one level deep."""
    raw = yaml.safe_load((CONFIG / "system.yaml").read_text(encoding="utf-8"))
    for section, values in overrides.items():
        raw[section] = {**raw.get(section, {}), **values}
    return AppConfig.model_validate(raw)


#: The one configuration that places (paper) orders: L4 without approval (RSK-001).
TRADING = {"autonomy": {"level": "L4"}, "notifications": {"require_approval_before_entry": False}}


class Clock:
    """Anchored at :data:`START`, then real time: the service's loops sleep for real."""

    def __init__(self) -> None:
        self._t0 = time.monotonic()

    def __call__(self) -> dt.datetime:
        return START + dt.timedelta(seconds=time.monotonic() - self._t0)


class World:
    """The database and Redis as the rest of the stack leaves them."""

    def __init__(self, dbs: dict[str, str], redis: Any, clock: Clock) -> None:
        self.dbs, self.redis, self.clock = dbs, redis, clock
        self.owner = psycopg.connect(_plain(dbs["owner"]), autocommit=True)

    def close(self) -> None:
        self.owner.close()

    async def seed(self, *, strategy_state: str = "PAPER") -> None:
        row = self.owner.execute(
            "INSERT INTO instruments (tradingsymbol, exchange, broker_token, tick_size, "
            "lot_size, sector) VALUES (%s, 'NSE', %s, 0.10, 1, 'Information Technology') "
            "RETURNING id",
            (SYMBOL, uuid.uuid4().hex[:12]),
        ).fetchone()
        assert row is not None
        self.owner.execute(
            "INSERT INTO instrument_daily_status (symbol_id, trade_date, is_t2t, is_asm, "
            "is_gsm, is_fno_ban, is_cas_stock) VALUES (%s, %s, false, false, false, false, "
            "false)",
            (row[0], TRADE_DATE),
        )
        engine = db_engine.create_engine_from_url(self.dbs["svc"])
        try:
            factory = db_engine.create_session_factory(engine)
            async with db_engine.unit_of_work(factory) as session:
                await StrategyRegistry(StrategyRepository(session)).register(DOC, now=START)
        finally:
            await engine.dispose()
        walk(self.owner, DOC.id, strategy_state)

    async def quote(self) -> None:
        """The quote market-ingest keeps current, as of now."""
        now = self.clock()
        await state.set_state(
            self.redis,
            keys.quote(SYMBOL),
            QuoteState(
                symbol=SYMBOL,
                ltp=PRICE,
                bid=PRICE - Decimal("0.10"),
                ask=PRICE,
                bid_qty=5_000,
                ask_qty=5_000,
                as_of=now,
            ),
            ttl_seconds=600,
        )

    async def market(self) -> None:
        """A fresh quote, and the ATR the strategy side would have published."""
        await self.quote()
        now = self.clock()
        indicator_set = IndicatorSet(symbol=SYMBOL, timeframe=Timeframe.M5)
        last_open = now - dt.timedelta(minutes=5)
        indicator_set.warm_up(
            [
                Bar(
                    symbol=SYMBOL,
                    timeframe=Timeframe.M5,
                    open_ts=last_open - dt.timedelta(minutes=5 * (259 - i)),
                    open=PRICE + i % 7,
                    high=PRICE + i % 7 + 15,
                    low=PRICE + i % 7 - 15,
                    close=PRICE + i % 7,
                    volume=10_000,
                )
                for i in range(260)
            ]
        )
        snapshot = await publish_indicator_state(self.redis, indicator_set)
        assert snapshot is not None and snapshot.ready

    async def others_ready(self) -> None:
        for service in TRADING_SERVICES:
            if service != SERVICE:
                await HeartbeatWriter(self.redis, service=service).beat(
                    ServiceState.READY, now=self.clock()
                )

    async def signal(self) -> Recommendation:
        rec = Recommendation(
            correlation_id=uuid.uuid4(),
            symbol=SYMBOL,
            strategy_id=DOC.id,
            direction=Direction.LONG,
            trigger_price=PRICE,
            suggested_stop=Decimal("1186.40"),
            timeframe_agreement=3,
            ai_confidence=Decimal("0.82"),
            ai_verdict=AIVerdict.CONFIRM,
            ai_rationale="e2e",
            emitted_at=self.clock(),
        )
        await streams.publish(
            self.redis,
            keys.stream_signals(),
            Envelope(
                correlation_id=rec.correlation_id,
                emitted_at=rec.emitted_at,
                emitted_by="signal-engine",
                payload=rec.model_dump(mode="json"),
            ),
            maxlen=streams.default_maxlen(keys.stream_signals()),
        )
        return rec

    def orders(self) -> list[tuple[str, str, str]]:
        return [
            (str(r[0]), str(r[1]), str(r[2]))
            for r in self.owner.execute(
                "SELECT side, order_type, status FROM orders ORDER BY id"
            ).fetchall()
        ]

    def positions(self) -> list[tuple[str, int]]:
        return [
            (str(r[0]), int(r[1]))
            for r in self.owner.execute("SELECT status, quantity FROM positions").fetchall()
        ]

    async def heartbeat_of(self, service: str) -> str | None:
        raw = await self.redis.get(keys.health(service))
        return None if raw is None else str(json.loads(raw)["state"])


@pytest.fixture
def dbs(
    deployed_database: dict[str, str], monkeypatch: pytest.MonkeyPatch, redis_url: str
) -> Iterator[dict[str, str]]:
    # As a deployed service finds them: DATABASE_URL names the services' login
    # (open_service_engine refuses any other) and REDIS_URL the shared Redis.
    monkeypatch.setenv("DATABASE_URL", deployed_database["svc"])
    monkeypatch.setenv("REDIS_URL", redis_url)
    _wipe(deployed_database["owner"])
    yield deployed_database
    _wipe(deployed_database["owner"])


@pytest.fixture
async def redis(dbs: dict[str, str]) -> AsyncIterator[Any]:
    client = build_client(_config().redis)
    await client.flushall()
    yield client
    await client.flushall()
    await client.aclose()


@pytest.fixture
def quotes(redis_url: str) -> Iterator[sync_redis.Redis]:
    client = sync_redis.Redis.from_url(redis_url, decode_responses=True)
    yield client
    client.close()


@pytest.fixture
async def world(dbs: dict[str, str], redis: Any) -> AsyncIterator[World]:
    w = World(dbs, redis, Clock())
    yield w
    w.close()


class Stack:
    """``__main__``'s steps, with the engine and clients handed in."""

    def __init__(self, config: AppConfig, redis: Any, quotes: Any, data_dir: Path) -> None:
        self.config, self.redis, self.quotes, self.data_dir = config, redis, quotes, data_dir
        self.engines: list[Any] = []

    async def build(self, clock: Callable[[], dt.datetime], **kw: Any) -> ExecutionProcess:
        engine = await db_engine.open_service_engine(self.config.database)
        self.engines.append(engine)
        return await build_execution(
            self.config,
            factory=db_engine.create_session_factory(engine),
            redis=self.redis,
            quotes=self.quotes,
            calendar=MarketCalendar.from_file(str(CONFIG / "nse_holidays.yaml")),
            secrets=EnvSecretsProvider(),
            data_dir=self.data_dir,
            clock=clock,
            # 1 s, not 30: two reads a cycle stay inside the 3/s data budget.
            reconcile_interval_seconds=1.0,
            **kw,
        )

    async def close(self) -> None:
        for engine in self.engines:
            await engine.dispose()


async def _until(predicate: Callable[[], Any], *, seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("timed out waiting for the condition")


@asynccontextmanager
async def running(process: ExecutionProcess, world: World) -> AsyncIterator[None]:
    """``service.run`` until the block ends, with the quote kept fresh as the
    feed keeps it - the paper broker fills on nothing older than 10 s."""
    stop = asyncio.Event()

    async def feed() -> None:
        while not stop.is_set():
            await world.quote()
            await asyncio.sleep(1.0)

    tasks = [
        asyncio.create_task(process.service.run(process.source, stop)),
        asyncio.create_task(feed()),
    ]
    try:
        yield
    finally:
        stop.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=20)


class TestAc2ASignalBecomesAPaperOrderWithItsStop:
    async def test_through_the_production_wiring(
        self, world: World, redis: Any, quotes: Any, tmp_path: Path
    ) -> None:
        await world.seed()
        await world.market()
        await world.others_ready()
        stack = Stack(_config(**TRADING), redis, quotes, tmp_path)
        try:
            process = await stack.build(world.clock)
            assert process.venue is Venue.PAPER
            async with running(process, world):
                # READY only once restored and reconciled - and the signal is
                # sent after it, so the real heartbeat passes the health gate.
                await _until(lambda: _is(world.heartbeat_of(SERVICE), "READY"))
                await world.signal()
                await _until(lambda: world.positions() and _stop_working(world.orders()))
        finally:
            await stack.close()

        (entry, stop_order) = world.orders()
        assert entry[:2] == ("BUY", "MARKET") and entry[2] in ("COMPLETE", "FILLED")
        assert stop_order[:2] == ("SELL", "SLM")
        ((status, quantity),) = world.positions()
        assert status == "OPEN" and quantity > 0
        # The paper account is on disk, as the broker saw it.
        saved = json.loads((tmp_path / "paper" / "account.json").read_text(encoding="utf-8"))
        assert saved["trade_date"] == TRADE_DATE.isoformat()
        assert [(o["side"], o["order_type"], o["status"]) for o in saved["account"]["orders"]] == [
            ("BUY", "MARKET", "COMPLETE"),
            ("SELL", "SL-M", "TRIGGER PENDING"),
        ]

    async def test_a_restart_keeps_the_protected_position(
        self, world: World, redis: Any, quotes: Any, tmp_path: Path
    ) -> None:
        await world.seed()
        await world.market()
        await world.others_ready()
        stack = Stack(_config(**TRADING), redis, quotes, tmp_path)
        try:
            first = await stack.build(world.clock)
            async with running(first, world):
                await _until(lambda: _is(world.heartbeat_of(SERVICE), "READY"))
                await world.signal()
                await _until(lambda: world.positions() and _stop_working(world.orders()))

            second = await stack.build(world.clock)
            await second.service.start()
            tracked = second.manager.tracked(SYMBOL)
            assert isinstance(tracked, ProtectedPosition), tracked
            assert not (await _halts(redis)).any_halted
        finally:
            await stack.close()

    async def test_the_control_without_the_paper_account_the_restart_halts(
        self, world: World, redis: Any, quotes: Any, tmp_path: Path
    ) -> None:
        """What the file is for: with it gone, the restart finds a booked
        position the paper broker does not hold, and halts."""
        await world.seed()
        await world.market()
        await world.others_ready()
        stack = Stack(_config(**TRADING), redis, quotes, tmp_path)
        try:
            first = await stack.build(world.clock)
            async with running(first, world):
                await _until(lambda: _is(world.heartbeat_of(SERVICE), "READY"))
                await world.signal()
                await _until(lambda: world.positions() and _stop_working(world.orders()))

            (tmp_path / "paper" / "account.json").unlink()
            second = await stack.build(world.clock)
            await second.service.start()
            halts = await _halts(redis)
            assert halts.any_halted
            assert HaltReason.POSITION_NOT_HELD.value in halts.describe()
        finally:
            await stack.close()

    async def test_the_shipped_autonomy_places_nothing(
        self, world: World, redis: Any, quotes: Any, tmp_path: Path
    ) -> None:
        """The control for the override: L1 (alert only) as shipped sends no order."""
        await world.seed()
        await world.market()
        await world.others_ready()
        stack = Stack(_config(), redis, quotes, tmp_path)
        try:
            process = await stack.build(world.clock)
            async with running(process, world):
                await _until(lambda: _is(world.heartbeat_of(SERVICE), "READY"))
                await world.signal()
                await _until(lambda: _consumed(redis), seconds=10)
        finally:
            await stack.close()
        assert world.orders() == []
        assert world.positions() == []


class TestAc4LiveRefusesWhileASafetyDependencyIsMissing:
    async def test_no_credentials_and_no_session_are_each_named(
        self, world: World, redis: Any, quotes: Any, tmp_path: Path, monkeypatch: Any
    ) -> None:
        await world.seed()
        for name in ("KITE_API_KEY", "KITE_API_SECRET", "KITE_USER_ID"):
            monkeypatch.delenv(name, raising=False)
        config = _live_config(monkeypatch)
        stack = Stack(config, redis, quotes, tmp_path)
        try:
            with pytest.raises(LiveRefusedError) as refused:
                await stack.build(world.clock)
        finally:
            await stack.close()
        reasons = " ".join(refused.value.reasons)
        assert "KITE_API_KEY, KITE_API_SECRET, KITE_USER_ID" in reasons
        assert SESSION_STORY in reasons
        assert not (tmp_path / "paper").exists(), "a LIVE build touched the paper account"

    async def test_with_credentials_the_missing_session_still_refuses(
        self, world: World, redis: Any, quotes: Any, tmp_path: Path, monkeypatch: Any
    ) -> None:
        await world.seed()
        # Assembled so the secret scanner does not read them as credentials.
        monkeypatch.setenv("KITE_API_KEY", "e2e" + "apikey")
        monkeypatch.setenv("KITE_API_SECRET", "e2e" + "not-a-secret")
        monkeypatch.setenv("KITE_USER_ID", "AB1234")
        config = _live_config(monkeypatch)
        stack = Stack(config, redis, quotes, tmp_path)
        try:
            with pytest.raises(LiveRefusedError) as refused:
                await stack.build(world.clock)
        finally:
            await stack.close()
        (reason,) = refused.value.reasons
        assert SESSION_STORY in reason
        assert "not-a-secret" not in str(refused.value)


def _live_config(monkeypatch: Any) -> AppConfig:
    """LIVE as config load accepts it: the static IP, the broker's written
    answer and the operator's confirmation of this file's hash, all present
    - so what refuses is the composition, not the config."""
    raw = yaml.safe_load((CONFIG / "system.yaml").read_text(encoding="utf-8"))
    raw["system"] = {**raw["system"], "mode": "live", "static_ip": "1.2.3.4"}
    # The shipped file says "" - which would override the helper's stand-in.
    raw["broker"] = {**raw["broker"], "algo_tagging_confirmation": "test fixture, 10 Dec 2026"}
    return live_config(monkeypatch, raw)


async def _is(read: Any, expected: str) -> bool:
    return bool(await read == expected)


def _stop_working(orders: list[tuple[str, str, str]]) -> bool:
    return len(orders) == 2 and orders[1][:2] == ("SELL", "SLM")


async def _halts(redis: Any) -> Any:
    from algotrader.execution.halt import HaltController

    return await HaltController(redis).state()


async def _consumed(redis: Any) -> bool:
    """The execution group has read the signal and acknowledged it."""
    groups = await redis.xinfo_groups(keys.stream_signals())
    return any(
        g["name"] == "execution-svc" and g["last-delivered-id"] != "0-0" and int(g["pending"]) == 0
        for g in groups
    )


class TestEveryWriteIsCommittedWhenItReturns:
    """QA-E23-01: the E15 SIT ran the service over one session that never
    committed, which in production voids record-before-send. Each write is
    read back over the OWNER's own connection - another session, as a
    restarted process would read it - the moment the call returns."""

    async def test_each_write_is_on_record_when_it_returns(self, world: World) -> None:
        await world.seed()
        engine = await db_engine.open_service_engine(_config().database)
        try:
            factory = db_engine.create_session_factory(engine)
            async with db_engine.read_only(factory) as session:
                instruments = InstrumentRepository(session)
                await instruments.refresh_cache()
            units = _Units(factory, instruments)
            orders, positions = CommittedOrders(units), CommittedPositions(units)

            def row(sql: str, *args: object) -> tuple[Any, ...] | None:
                return world.owner.execute(sql, args).fetchone()

            def order(cid: str) -> dict[str, Any]:
                return {
                    "client_order_id": cid,
                    "correlation_id": uuid.uuid4(),
                    "symbol": SYMBOL,
                    "side": "BUY",
                    "order_type": "MARKET",
                    "product": "MIS",
                    "quantity": 10,
                    "intent": "ENTRY",
                }

            sent, refused = f"e23-{uuid.uuid4().hex[:12]}", f"e23-{uuid.uuid4().hex[:12]}"
            status = "SELECT status, broker_order_id FROM orders WHERE client_order_id = %s"
            await orders.insert_submitting(order(sent))
            assert row(status, sent) == ("SUBMITTING", None)
            await orders.attach_broker_id(sent, "B-1")
            assert row(status, sent) == ("SUBMITTED", "B-1")
            await orders.apply_broker_state(
                sent, status="FILLED", filled_quantity=10, average_price=PRICE, broker_order_id=None
            )
            assert row(status, sent) == ("FILLED", "B-1")
            await orders.insert_submitting(order(refused))
            await orders.mark_rejected(refused, reason="RMS:Margin Exceeds")
            assert row(
                "SELECT status, rejection_reason FROM orders WHERE client_order_id = %s", refused
            ) == ("REJECTED", "RMS:Margin Exceeds")

            pid = await positions.open_position(
                {
                    "correlation_id": uuid.uuid4(),
                    "symbol": SYMBOL,
                    "slot_index": 0,
                    "direction": "LONG",
                    "quantity": 10,
                    "entry_price": PRICE,
                    "stop_price": Decimal("1186.40"),
                    "opened_at": START,
                    "squareoff_deadline": START + dt.timedelta(hours=4, minutes=40),
                }
            )
            assert row("SELECT status FROM positions WHERE id = %s", pid) == ("OPEN",)
            await positions.close_position(
                pid,
                exit_price=PRICE,
                exit_reason="TIME",
                realized_pnl=Decimal("0"),
                closed_at=START + dt.timedelta(hours=1),
            )
            assert row("SELECT status FROM positions WHERE id = %s", pid) == ("CLOSED",)
        finally:
            await engine.dispose()


class TestAnEmptyInstrumentMasterRefuses:
    """An empty master would refuse every tick, so every order - the exits of
    restored positions too. It is a refusal naming the sync (78), never a
    wiring fault (70) - QA-E23-10."""

    async def test_in_process(
        self, dbs: dict[str, str], redis: Any, quotes: Any, tmp_path: Path
    ) -> None:
        stack = Stack(_config(), redis, quotes, tmp_path)
        try:
            with pytest.raises(StartRefusedError, match="instrument master is empty"):
                await stack.build(Clock())
        finally:
            await stack.close()

    def test_as_the_process_compose_runs(
        self, dbs: dict[str, str], redis_url: str, tmp_path: Path
    ) -> None:
        """``python -m algotrader.execution`` itself, over the services' login
        and real Redis: the refusal ``build_execution`` raises reaches the exit
        code as a refusal, with one line naming it."""
        env = {
            **os.environ,
            "DATABASE_URL": dbs["svc"],
            "REDIS_URL": redis_url,
            "ALGOTRADER_DATA_DIR": str(tmp_path),
        }
        done = subprocess.run(
            [sys.executable, "-m", "algotrader.execution"],
            cwd=CODE,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        out = done.stdout + done.stderr
        assert done.returncode == EXIT_REFUSED, out
        assert "execution-svc refused to start: the instrument master is empty" in out
        assert "Traceback" not in out
