"""E15-S13 end to end: a signal on the stream becomes a protected position.

Everything real except the broker's HTTP: the Kite adapter maps Kite's own
payload shapes, the orders and positions tables are Postgres, the stream, the
slot locks and the halt latches are Redis, and every decision lands in the
audit chain. The one double besides the account is ``Facts`` - the three live
inputs nothing produces yet (health, ATR, per-share margin) - because with
``NoProducerYet`` the engine rightly refuses everything, and AC1 needs an
approval.

`tests/unit/test_execution_service.py` proves the decisions. This proves the
seams: the stream's wire format, the CAS flag read from the real table, the
real reconciler booking the fill the service registered a plan for, and a
restart that restores the real table before the real cycle.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import random
import uuid
from collections.abc import AsyncIterator
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

import pytest
import redis.asyncio as aioredis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from algotrader.broker.adapter import Venue
from algotrader.broker.kite.trading import KiteTradingAdapter
from algotrader.broker.paper import PaperConfig, PaperKite
from algotrader.common.audit import AuditWriter
from algotrader.common.calendar import MarketCalendar, load_holidays_with_status
from algotrader.common.config import AppConfig
from algotrader.common.db import engine as db_engine
from algotrader.common.db.repositories import (
    BarRepository,
    DailyStatusRepository,
    InstrumentRepository,
    OrderRepository,
    PositionRepository,
)
from algotrader.common.enums import (
    AIVerdict,
    Direction,
    OrderIntent,
    OrderType,
    Product,
    Side,
    Timeframe,
)
from algotrader.common.events import stream as streams
from algotrader.common.events.envelope import Envelope
from algotrader.common.health import (
    TRADING_SERVICES,
    HeartbeatHealth,
    HeartbeatWriter,
    ServiceState,
)
from algotrader.common.models.market import Bar
from algotrader.common.models.trading import OrderRequest, Position, Recommendation
from algotrader.common.redis import keys
from algotrader.execution.day_ledger import day_ledger
from algotrader.execution.end_of_day import LeftoverKind
from algotrader.execution.gateway import GatewayPolicy, OrderGateway, client_order_id
from algotrader.execution.halt import HaltController, HaltReason
from algotrader.execution.live_inputs import (
    BrokerMarginPerShare,
    DailyCloseCorrelations,
    LiveSessionFacts,
    PublishedATR,
    strategy_timeframes,
)
from algotrader.execution.positions import (
    PositionManager,
    ProtectedPosition,
    RedisMirror,
)
from algotrader.execution.protective_stop import ProtectiveStop
from algotrader.execution.reconciliation import Drift, Reconciler
from algotrader.execution.service import GROUP, ExecutionService, Outcome, RedisSignalSource
from algotrader.execution.session_context import RepositoryContextStore
from algotrader.indicators.engine import IndicatorSet
from algotrader.indicators.publish import publish_indicator_state
from algotrader.ingest.quotes import QuoteState
from algotrader.strategy.dsl import load_strategy_yaml
from tests.doubles import (
    CountingLimiter,
    MarketAt,
    RegisteredStrategies,
    nse_equity_tick,
    on_venue,
)
from tests.kite_account import StrictKiteAccount

pytestmark = [pytest.mark.integration]

TRADE_DATE = dt.date(2026, 8, 25)
NOW = dt.datetime(2026, 8, 25, 5, 0, tzinfo=dt.UTC)  # 10:30 IST
#: NSE's sectors, as ``common.sectors`` spells them: the repository refuses any
#: other name (E07-S07).
INSTRUMENTS = {
    "INFY": "Information Technology",
    "TCS": "Information Technology",
    "SBIN": "Financial Services",
}


#: Where every fixture instrument closed last month - the price level its
#: fills are at - which sets its NSE tick (audit NR-006).
FIXTURE_CLOSE = Decimal("1200")


@pytest.fixture
async def engine(migrated_database: str) -> AsyncIterator[object]:
    eng = db_engine.create_engine_from_url(migrated_database)
    yield eng
    await eng.dispose()


@pytest.fixture
async def session(engine: object) -> AsyncIterator[AsyncSession]:
    factory = db_engine.create_session_factory(engine)  # type: ignore[arg-type]
    async with factory() as s:
        await s.execute(text("DELETE FROM decision_log"))
        await s.commit()
        yield s
        await s.rollback()
        # The audit writer commits in its own session; see the reconciliation
        # wiring test for the leak cleaning only at the start once caused.
        await s.execute(text("DELETE FROM decision_log"))
        await s.commit()


@pytest.fixture
def audit(engine: object, tmp_path: Path) -> AuditWriter:
    return AuditWriter(
        db_engine.create_session_factory(engine),  # type: ignore[arg-type]
        buffer_dir=tmp_path / "audit_buffer",
    )


@pytest.fixture
async def instruments(session: AsyncSession) -> InstrumentRepository:
    repo = InstrumentRepository(session)
    await repo.upsert(
        [
            {
                "tradingsymbol": symbol,
                "exchange": "NSE",
                "broker_token": f"svc-tok-{i}",
                # Audit NR-006: NSE's tick for the fixture's price level, not a
                # flat 0.05 (0.10 for a Rs 1,200 stock since 15 Apr 2025).
                "tick_size": nse_equity_tick(FIXTURE_CLOSE),
                "lot_size": 1,
            }
            for i, symbol in enumerate(INSTRUMENTS)
        ]
    )
    # The sector has one writer (E07-S07); an upsert carrying one is refused.
    await repo.set_sectors(INSTRUMENTS)
    await session.flush()
    await repo.refresh_cache()
    daily = DailyStatusRepository(session, repo)
    await daily.upsert(
        [
            {
                "symbol_id": await repo.symbol_id(symbol),
                "trade_date": TRADE_DATE,
                "is_t2t": False,
                "is_asm": False,
                "is_gsm": False,
                "is_fno_ban": False,
                "is_cas_stock": symbol == "TCS",
            }
            for symbol in ("INFY", "TCS")  # SBIN deliberately has no row today
        ]
    )
    await session.flush()
    return repo


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[aioredis.Redis]:
    client = aioredis.from_url(redis_url, decode_responses=True)
    await client.flushall()
    yield client
    await client.aclose()


@pytest.fixture
def calendar() -> MarketCalendar:
    path = Path(__file__).resolve().parents[2] / "config" / "nse_holidays.yaml"
    status = load_holidays_with_status(str(path))
    return MarketCalendar(status.dates, covers_years=status.covers_years)


class KiteAccount(StrictKiteAccount):
    """The shared strict account (audit ENG-008, E24-S08), driven by hand.

    These tests fill and hold explicitly - ``fill(tag, ...)`` and ``hold`` -
    rather than settling each minute, and read ``net`` as Kite's list. Every
    order still goes through the shared account's validation: tick, lot, tag,
    market protection, SDK keywords and order type. Until 20 Nov 2026 this was
    a second, permissive copy that accepted any of them.
    """

    def __init__(self, *, tick_size) -> None:
        super().__init__(tick_size=tick_size)
        self.held: list[dict[str, Any]] = []
        #: E15-S14: what one share of each symbol costs, and a way to fail.
        self.margin_per_share: dict[str, float] = {}
        self.margin_error: Exception | None = None
        self.margin_calls: list[list[dict[str, Any]]] = []

    @property
    def net(self) -> list[dict[str, Any]]:  # type: ignore[override]
        return self.held

    @net.setter
    def net(self, _value: object) -> None:
        # The base class's dict is replaced by the list these tests read.
        pass

    def positions(self) -> dict[str, list[dict[str, Any]]]:
        return {"net": [dict(r) for r in self.held], "day": []}

    def order_margins(self, params: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """E15-S14: ``/margins/orders``, as Kite answers it."""
        self.margin_calls.append(params)
        if self.margin_error is not None:
            raise self.margin_error
        symbol = params[0]["tradingsymbol"]
        total = self.margin_per_share.get(symbol, 240.0) * params[0]["quantity"]
        return [{"type": "equity", "tradingsymbol": symbol, "total": total}]

    def fill(self, tag: str, quantity: int, price: str) -> None:
        for row in self.book:
            if row["tag"] == tag:
                row.update(status="COMPLETE", filled_quantity=quantity, average_price=price)
                return
        raise AssertionError(f"no order tagged {tag}")

    def hold(self, symbol: str, *, quantity: int) -> None:
        self.held.append(
            {
                "tradingsymbol": symbol,
                "exchange": "NSE",
                "product": "MIS",
                "quantity": quantity,
                "day_buy_quantity": quantity,
                "day_sell_quantity": 0,
                "average_price": 1200.0,
                "pnl": 0,
            }
        )


class Facts:
    """The three inputs with no producer yet, answered - so AC1 can approve."""

    async def unhealthy_services(self, *, now: dt.datetime) -> tuple[str, ...] | None:
        return ()

    async def atr(self, symbol: str, *, strategy_id: str, now: dt.datetime) -> Decimal | None:
        return Decimal("12.5")

    async def margin_per_share(self, symbol, price, *, direction, now):
        return Decimal("240")

    async def correlations(self, symbol, against, *, now):
        return {s: Decimal("0.1") for s in against}

    async def last_price(self, symbol: str, *, now: dt.datetime) -> Decimal | None:
        # Audit RSK-002: the market agrees with every recommendation's trigger.
        return Decimal("1200.00")


class Stack:
    """The real execution stack over one Kite account."""

    def __init__(
        self, session, instruments, redis, audit, calendar, account=None, clock=None, facts=None
    ) -> None:
        self.clock = clock or (lambda: NOW)
        self.redis = redis
        self.account = account or KiteAccount(tick_size=instruments.tick_size)
        # Audit NR-002: the service runs in PAPER, so its account must say it is one.
        on_venue(Venue.PAPER, self.account)
        self.adapter = KiteTradingAdapter(
            limiter=CountingLimiter(),
            auth=None,
            client=self.account,
            algo_id="",
            tick_size_for=instruments.tick_size,
        )
        self.orders = OrderRepository(session, instruments)
        self.gateway = OrderGateway(
            self.adapter,
            policy=GatewayPolicy(algo_id=None, market_protection=Decimal("-1")),
            store=self.orders,
        )
        self.halts = HaltController(redis)
        self.protector = ProtectiveStop(self.gateway, halter=self.halts)
        self.positions = PositionRepository(session, instruments)
        self.manager = PositionManager(
            protector=self.protector,
            store=self.positions,
            mirror=RedisMirror(redis),
            calendar=calendar,
        )
        self.reconciler = Reconciler(
            broker=self.adapter,
            ledger=self.orders,
            manager=self.manager,
            protector=self.protector,
            halter=self.halts,
            canceller=self.gateway,
            audit=audit.write,
        )
        self.service = ExecutionService(
            # Audit RSK-001: L4 without approval is the one configuration that
            # places (paper) orders; the shipped L1 places none.
            config=AppConfig(
                autonomy={"level": "L4"},
                notifications={"require_approval_before_entry": False},
            ),
            calendar=calendar,
            gateway=self.gateway,
            manager=self.manager,
            reconciler=self.reconciler,
            protector=self.protector,
            broker=self.adapter,
            halts=self.halts,
            margins=self.adapter,
            store=RepositoryContextStore(
                positions=self.positions,
                instruments=instruments,
                daily_status=DailyStatusRepository(session, instruments),
                # Audit RSK-006: execution reads the strategy's state; RSK-004/5:
                # the day ledger reads today's orders.
                strategies=RegisteredStrategies({"orb_long_v1": "ACTIVE", "orb_classic": "ACTIVE"}),
                orders=self.orders,
            ),
            orders=self.orders,
            redis=redis,
            # E15-S14: a callable, because the live producers read this stack's
            # own adapter and tables.
            facts=facts(self) if facts is not None else Facts(),
            clock=self.clock,
            audit=audit.write,
        )
        self.source = RedisSignalSource(redis, block_ms=50)

    async def publish(self, rec: Recommendation) -> None:
        await streams.publish(
            self.redis,
            keys.stream_signals(),
            Envelope(
                correlation_id=rec.correlation_id,
                emitted_at=NOW,
                emitted_by="signal-svc",
                payload=rec.model_dump(mode="json"),
            ),
            maxlen=streams.default_maxlen(keys.stream_signals()),
        )

    async def consume_one(self):
        await self.source.start()
        (delivery,) = await self.source.next_batch()
        return await self.service.deliver(self.source, delivery)


@pytest.fixture
def stack(session, instruments, redis, audit, calendar) -> Stack:
    return Stack(session, instruments, redis, audit, calendar)


def _rec(symbol: str = "INFY") -> Recommendation:
    return Recommendation(
        correlation_id=uuid.uuid4(),
        symbol=symbol,
        strategy_id="orb_long_v1",
        direction=Direction.LONG,
        trigger_price=Decimal("1200.00"),
        suggested_stop=Decimal("1186.45"),
        timeframe_agreement=3,
        ai_confidence=Decimal("0.82"),
        ai_verdict=AIVerdict.CONFIRM,
        ai_rationale="integration",
        emitted_at=NOW,
    )


async def _audit_rows(session: AsyncSession) -> list[tuple[str, str]]:
    rows = (
        await session.execute(text("SELECT stage, outcome FROM decision_log ORDER BY seq"))
    ).all()
    return [(r.stage, r.outcome) for r in rows]


# ---------------------------------------------------------------------------
# AC1 - an approved signal becomes a ProtectedPosition, end to end
# ---------------------------------------------------------------------------


class TestAc1SignalToProtectedPosition:
    async def test_a_signal_on_the_stream_ends_as_a_protected_position(
        self, stack: Stack, session: AsyncSession
    ) -> None:
        await stack.service.start()
        rec = _rec("INFY")
        await stack.publish(rec)

        result = await stack.consume_one()
        assert result is not None and result.outcome is Outcome.SUBMITTED, result
        (entry,) = stack.account.placed
        assert (entry["tradingsymbol"], entry["transaction_type"]) == ("INFY", "BUY")

        stack.account.fill(entry["tag"], entry["quantity"], "1200.50")
        stack.account.hold("INFY", quantity=entry["quantity"])
        report = await stack.service.tick()

        assert report is not None and report.booked == ["INFY"], report
        assert report.exited == [], "the fill was exited instead of protected"
        tracked = stack.manager.tracked("INFY")
        assert isinstance(tracked, ProtectedPosition)
        assert tracked.position.correlation_id == rec.correlation_id
        stops = [p for p in stack.account.placed if p["order_type"] == "SL-M"]
        assert [(s["transaction_type"], s["quantity"]) for s in stops] == [
            ("SELL", entry["quantity"])
        ]
        assert len(stack.service.pending) == 0, "booked, so no longer pending"

        rows = await _audit_rows(session)
        assert ("risk_approved", "approved") in rows
        assert ("EXECUTION", "SUBMITTED") in rows
        assert ("RECONCILIATION_DRIFT", "BOOKED") in rows

    async def test_the_stream_entry_is_acknowledged(self, stack: Stack) -> None:
        await stack.service.start()
        await stack.publish(_rec())
        await stack.consume_one()
        assert await streams.pending_count(stack.redis, keys.stream_signals(), GROUP) == 0

    async def test_the_booked_slot_and_cas_deadline_come_from_the_real_tables(
        self, stack: Stack, session: AsyncSession
    ) -> None:
        """TCS is a CAS stock in instrument_daily_status: 15:10 minus 5 minutes."""
        await stack.service.start()
        await stack.publish(_rec("TCS"))
        result = await stack.consume_one()
        (entry,) = stack.account.placed
        stack.account.fill(entry["tag"], entry["quantity"], "1200.50")
        stack.account.hold("TCS", quantity=entry["quantity"])
        await stack.service.tick()

        row = (
            await session.execute(
                text("SELECT slot_index, squareoff_deadline FROM positions WHERE status = 'OPEN'")
            )
        ).one()
        assert row.slot_index == result.slot_index
        assert row.squareoff_deadline == dt.datetime(2026, 8, 25, 9, 35, tzinfo=dt.UTC)

    async def test_a_second_signal_while_the_first_is_in_flight_is_refused(
        self, stack: Stack
    ) -> None:
        await stack.service.start()
        await stack.publish(_rec("INFY"))
        await stack.consume_one()
        await stack.publish(_rec("INFY"))
        second = await stack.consume_one()
        assert second is not None and second.outcome is Outcome.REJECTED
        assert len(stack.account.placed) == 1


# ---------------------------------------------------------------------------
# AC2 - a rejected signal places nothing
# ---------------------------------------------------------------------------


class TestAc2ARejectedSignalPlacesNothing:
    async def test_the_kill_switch_in_redis_stops_it_and_the_table_says_why(
        self, stack: Stack, session: AsyncSession
    ) -> None:
        await stack.service.start()
        await stack.halts.arm(HaltReason.MANUAL, detail="drill", armed_by="test", now=NOW)
        await stack.publish(_rec())
        result = await stack.consume_one()

        assert result is not None and result.outcome is Outcome.REJECTED
        assert stack.account.placed == []
        assert (await session.execute(text("SELECT count(*) FROM orders"))).scalar_one() == 0
        assert ("kill_switch", "rejected") in await _audit_rows(session)

    async def test_a_symbol_with_no_row_today_places_nothing(
        self, stack: Stack, session: AsyncSession
    ) -> None:
        """SBIN has no instrument_daily_status row: eligibility unknown."""
        await stack.service.start()
        await stack.publish(_rec("SBIN"))
        result = await stack.consume_one()
        assert result is not None and result.outcome is Outcome.REJECTED
        assert result.reason is not None and result.reason.value == "RISK_ENGINE_FAULT"
        assert stack.account.placed == []

    async def test_a_malformed_entry_is_dead_lettered_and_acknowledged(self, stack: Stack) -> None:
        await stack.service.start()
        payload = _rec().model_dump(mode="json") | {"quantity": 500}
        await streams.publish(
            stack.redis,
            keys.stream_signals(),
            Envelope(
                correlation_id=uuid.uuid4(),
                emitted_at=NOW,
                emitted_by="signal-svc",
                payload=payload,
            ),
            maxlen=100,
        )
        assert await stack.consume_one() is None
        assert stack.account.placed == []
        dlq = keys.stream_dlq(keys.stream_signals())
        assert await streams.stream_length(stack.redis, dlq) == 1
        assert await streams.pending_count(stack.redis, keys.stream_signals(), GROUP) == 0


# ---------------------------------------------------------------------------
# AC3 - a restart restores the book before the first cycle
# ---------------------------------------------------------------------------


async def _held_and_protected(stack: Stack, *, stop: bool = True) -> uuid.UUID:
    """A position this system opened before a restart: the entry it sent and
    that filled, the positions row, the holding, and (unless not) a live stop."""
    corr = uuid.uuid4()
    entry_key = client_order_id(
        correlation_id=corr,
        symbol="INFY",
        side=Side.BUY,
        intent=OrderIntent.ENTRY,
        trade_date=TRADE_DATE,
    )
    await stack.gateway.submit(
        OrderRequest(
            client_order_id=entry_key,
            correlation_id=corr,
            symbol="INFY",
            side=Side.BUY,
            order_type=OrderType.MARKET,
            product=Product.MIS,
            quantity=40,
            intent=OrderIntent.ENTRY,
            algo_id=None,
            market_protection=Decimal("-1"),
        )
    )
    stack.account.fill(stack.adapter.order_key(entry_key), 40, "1200.00")
    position = Position(
        correlation_id=corr,
        symbol="INFY",
        slot_index=0,
        direction=Direction.LONG,
        quantity=40,
        entry_price=Decimal("1200.0000"),
        stop_price=Decimal("1186.4500"),
        opened_at=NOW,
        squareoff_deadline=dt.datetime(2026, 8, 25, 9, 45, tzinfo=dt.UTC),
    )
    await stack.positions.open_position(
        {
            "correlation_id": corr,
            "symbol": "INFY",
            "slot_index": 0,
            "direction": "LONG",
            "quantity": 40,
            "entry_price": position.entry_price,
            "stop_price": position.stop_price,
            "opened_at": position.opened_at,
            "squareoff_deadline": position.squareoff_deadline,
        }
    )
    stack.account.hold("INFY", quantity=40)
    if stop:
        await stack.gateway.submit_stop(position, trade_date=TRADE_DATE)
    return corr


class TestAc3RestartRestoresBeforeTheFirstCycle:
    async def test_a_restarted_service_keeps_what_it_held(
        self, session, instruments, redis, audit, calendar
    ) -> None:
        before = Stack(session, instruments, redis, audit, calendar)
        await _held_and_protected(before)
        # The process restarts: a new stack over the same account and tables.
        after = Stack(session, instruments, redis, audit, calendar, account=before.account)
        report = await after.service.start()

        assert report is not None and not report.halted
        assert report.exited == [], "a held position was exited on restart"
        assert isinstance(after.manager.tracked("INFY"), ProtectedPosition)
        exits = [p for p in after.account.placed if p["transaction_type"] == "SELL"]
        assert [p["order_type"] for p in exits] == ["SL-M"], "only the original stop"
        assert after.service.ready

    async def test_the_control_without_a_restore_it_never_enters_the_book(
        self, session, instruments, redis, audit, calendar
    ) -> None:
        """Reconcile WITHOUT restoring: the stop keeps the holding from being
        exited, but nothing puts it in the book - so no time exit walks it and
        no risk context counts it as held. start() is what makes the difference."""
        before = Stack(session, instruments, redis, audit, calendar)
        await _held_and_protected(before)
        after = Stack(session, instruments, redis, audit, calendar, account=before.account)
        report = await after.service.on_reconnect()  # skips start(): no restore

        assert report is not None and report.promoted == []
        assert after.manager.tracked("INFY") is None
        assert not after.service.ready, "reconciled, but never restored"

    async def test_the_control_an_unprotected_holding_on_an_empty_book_is_exited(
        self, session, instruments, redis, audit, calendar
    ) -> None:
        """S12 constraint 2 shown happening: no restore, no live stop, and the
        position this system opened is read as an unbooked fill and exited."""
        before = Stack(session, instruments, redis, audit, calendar)
        await _held_and_protected(before, stop=False)
        after = Stack(session, instruments, redis, audit, calendar, account=before.account)
        report = await after.service.on_reconnect()

        assert report is not None and report.exited == ["INFY"]
        assert Drift.UNBOOKED in [d.kind for d in report.drifts]

    async def test_restored_first_the_same_holding_is_not_treated_as_unbooked(
        self, session, instruments, redis, audit, calendar
    ) -> None:
        before = Stack(session, instruments, redis, audit, calendar)
        await _held_and_protected(before, stop=False)
        after = Stack(session, instruments, redis, audit, calendar, account=before.account)
        report = await after.service.start()

        assert report is not None
        assert Drift.UNBOOKED not in [d.kind for d in report.drifts]
        assert after.manager.tracked("INFY") is not None

    async def test_a_restored_position_holds_its_slot_for_new_signals(
        self, session, instruments, redis, audit, calendar
    ) -> None:
        before = Stack(session, instruments, redis, audit, calendar)
        await _held_and_protected(before)
        after = Stack(session, instruments, redis, audit, calendar, account=before.account)
        await after.service.start()
        await after.publish(_rec("TCS"))
        result = await after.consume_one()
        assert result is not None and result.outcome is Outcome.SUBMITTED, result
        assert result.slot_index == 1, "slot 0 is held by the restored position"


# ---------------------------------------------------------------------------
# The two repository reads this story added
# ---------------------------------------------------------------------------


class TestTheNewRepositoryReads:
    async def test_profile_reads_sector_and_lot_size(self, instruments) -> None:
        assert await instruments.profile("SBIN") == {"sector": "Financial Services", "lot_size": 1}
        assert await instruments.profile("NOSUCH") is None

    async def test_closed_since_returns_todays_closes_oldest_first(
        self, stack: Stack, session: AsyncSession
    ) -> None:
        ids = []
        for symbol, slot in (("INFY", 0), ("TCS", 1)):
            ids.append(
                await stack.positions.open_position(
                    {
                        "correlation_id": uuid.uuid4(),
                        "symbol": symbol,
                        "slot_index": slot,
                        "direction": "LONG",
                        "quantity": 10,
                        "entry_price": Decimal("1200.0000"),
                        "stop_price": Decimal("1186.4500"),
                        "opened_at": NOW,
                        "squareoff_deadline": dt.datetime(2026, 8, 25, 9, 45, tzinfo=dt.UTC),
                    }
                )
            )
        for position_id, minutes, pnl in ((ids[1], 10, "-50"), (ids[0], 20, "80")):
            await stack.positions.close_position(
                position_id,
                exit_price=Decimal("1195.0000"),
                exit_reason="STOP_HIT",
                realized_pnl=Decimal(pnl),
                closed_at=NOW + dt.timedelta(minutes=minutes),
            )
        closed = await stack.positions.closed_since(NOW)
        assert [r["symbol"] for r in closed] == ["TCS", "INFY"]
        assert [r["realized_pnl"] for r in closed] == [Decimal("-50"), Decimal("80")]
        assert await stack.positions.closed_since(NOW + dt.timedelta(minutes=15)) == closed[1:]

    async def test_closed_since_refuses_a_naive_instant(self, stack: Stack) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            await stack.positions.closed_since(dt.datetime(2026, 8, 25, 5, 0))


# ===========================================================================
# E15-S06 - the square-off timer against the real adapter, tables and halt
# ===========================================================================


def _at_ist(day: dt.date, hour: int, minute: int, second: int = 0) -> dt.datetime:
    from algotrader.common.calendar import IST

    return dt.datetime.combine(day, dt.time(hour, minute, second), tzinfo=IST).astimezone(dt.UTC)


class TestS06TheTimeExitForReal:
    async def test_at_its_deadline_a_position_is_squared_off_and_closed_as_time(
        self, session, instruments, redis, audit, calendar
    ) -> None:
        clock = {"now": NOW}
        stack = Stack(session, instruments, redis, audit, calendar, clock=lambda: clock["now"])
        await stack.service.start()
        await stack.publish(_rec("INFY"))
        await stack.consume_one()
        (entry,) = stack.account.placed
        stack.account.fill(entry["tag"], entry["quantity"], "1200.50")
        stack.account.hold("INFY", quantity=entry["quantity"])
        await stack.service.tick()
        assert isinstance(stack.manager.tracked("INFY"), ProtectedPosition)

        clock["now"] = _at_ist(TRADE_DATE, 15, 15)  # 15:20 minus the buffer
        await stack.service.sweep()

        stop = next(p for p in stack.account.placed if p["order_type"] == "SL-M")
        stop_row = next(r for r in stack.account.book if r["tag"] == stop["tag"])
        assert stop_row["status"] == "CANCELLED", "the stop went first"
        exit_ = stack.account.placed[-1]
        assert (exit_["transaction_type"], exit_["order_type"], exit_["quantity"]) == (
            "SELL",
            "MARKET",
            entry["quantity"],
        )
        assert exit_["market_protection"] == -1.0, "Zerodha rejects an unprotected MARKET"

        stack.account.fill(exit_["tag"], exit_["quantity"], "1210.00")
        stack.account.net[0]["quantity"] = 0
        stack.account.net[0]["day_sell_quantity"] = entry["quantity"]
        clock["now"] = _at_ist(TRADE_DATE, 15, 15, 30)
        await stack.service.on_reconnect()

        assert stack.manager.open_positions() == []
        row = (await session.execute(text("SELECT status, exit_reason FROM positions"))).one()
        assert (row.status, row.exit_reason) == ("CLOSED", "TIME")
        rows = await _audit_rows(session)
        assert ("SQUAREOFF", "TIME_EXIT") in rows
        assert ("RECONCILIATION_DRIFT", "CLOSED") in rows
        assert not (await stack.halts.state()).any_halted

    async def test_yesterdays_open_row_is_not_sold_this_morning(
        self, session, instruments, redis, audit, calendar
    ) -> None:
        """The defect found designing this story: a row left OPEN after the
        broker's own square-off. Restored the next morning with no live stop,
        both reconciliation and the timer would have SOLD 40 shares the account
        does not hold. Now nothing is sent and the session halts."""
        yesterday = dt.date(2026, 8, 24)
        morning = _at_ist(TRADE_DATE, 9, 30)
        stack = Stack(session, instruments, redis, audit, calendar, clock=lambda: morning)
        await stack.positions.open_position(
            {
                "correlation_id": uuid.uuid4(),
                "symbol": "INFY",
                "slot_index": 0,
                "direction": "LONG",
                "quantity": 40,
                "entry_price": Decimal("1200.0000"),
                "stop_price": Decimal("1186.4500"),
                "opened_at": _at_ist(yesterday, 10, 0),
                "squareoff_deadline": _at_ist(yesterday, 15, 15),
            }
        )
        await stack.service.start()

        assert stack.account.placed == [], "an order here sells shares we do not own"
        state = await stack.halts.state()
        assert state.kill_switch
        assert state.records["kill_switch"].reason is HaltReason.POSITION_NOT_HELD
        assert ("RECONCILIATION_DRIFT", "NOT_HELD") in await _audit_rows(session)


# ===========================================================================
# E15-S14 - the live risk inputs, produced for real
# ===========================================================================

_CONFIG = Path(__file__).resolve().parents[2] / "config"
#: The shipped strategy, so the ATR's timeframe comes from a real document.
_ORB = load_strategy_yaml((_CONFIG / "strategies" / "orb_classic.yaml").read_text())


class _Healthy:
    """E20-S05's roll-up does not exist; these tests answer it so the three
    inputs this story produces are the only thing under test."""

    async def unhealthy_services(self, *, now: dt.datetime) -> tuple[str, ...] | None:
        return ()


def _live(session, instruments, calendar):
    def facts(stack: Stack) -> LiveSessionFacts:
        return LiveSessionFacts(
            health=_Healthy(),
            atr=PublishedATR(stack.redis, timeframes=strategy_timeframes([_ORB])),
            margin=BrokerMarginPerShare(stack.adapter),
            correlations=DailyCloseCorrelations(
                BarRepository(session, instruments), calendar=calendar
            ),
            prices=MarketAt(Decimal("1200.00")),
        )

    return facts


async def _publish_atr(
    redis: aioredis.Redis,
    symbol: str,
    *,
    true_range: str = "60",
    last_open: dt.datetime = NOW - dt.timedelta(minutes=5),
) -> Decimal:
    """Warm a real IndicatorSet on 5m bars and publish it the real way."""
    width = Decimal(true_range) / 2
    indicator_set = IndicatorSet(symbol=symbol, timeframe=Timeframe.M5)
    indicator_set.warm_up(
        [
            Bar(
                symbol=symbol,
                timeframe=Timeframe.M5,
                open_ts=last_open - dt.timedelta(minutes=5 * (259 - i)),
                open=Decimal(1200 + i % 7),
                high=Decimal(1200 + i % 7) + width,
                low=Decimal(1200 + i % 7) - width,
                close=Decimal(1200 + i % 7),
                volume=10_000,
            )
            for i in range(260)
        ]
    )
    snapshot = await publish_indicator_state(redis, indicator_set)
    assert snapshot is not None and snapshot.ready and snapshot.atr_14 is not None
    return snapshot.atr_14


async def _daily_history(session, instruments, calendar, *symbols: str, sessions: int = 75):
    """Independent random walks of daily closes, ending yesterday."""
    days = [calendar.previous_trading_day(TRADE_DATE)]
    while len(days) < sessions:
        days.append(calendar.previous_trading_day(days[-1]))
    rows = []
    for seed, symbol in enumerate(symbols):
        rng, price = random.Random(seed), 1000.0
        sid = await instruments.symbol_id(symbol)
        for day in reversed(days):
            price *= math.exp(rng.gauss(0, 0.012))
            close = Decimal(f"{price:.2f}")
            rows.append(
                {
                    "symbol_id": sid,
                    "timeframe": "1d",
                    "ts": _at_ist(day, 9, 15),
                    "open": close,
                    "high": close,
                    "low": close,
                    "close": close,
                    "volume": 100_000,
                }
            )
    await BarRepository(session, instruments).bulk_upsert(rows)
    await session.flush()


def _orb(symbol: str) -> Recommendation:
    return _rec(symbol).model_copy(update={"strategy_id": "orb_classic"})


@pytest.fixture
def live_stack(session, instruments, redis, audit, calendar) -> Stack:
    return Stack(
        session, instruments, redis, audit, calendar, facts=_live(session, instruments, calendar)
    )


class TestS14Ac1AnApprovalSizedFromTheLiveInputs:
    async def test_the_quantity_is_the_risk_budget_over_the_published_atr(
        self, live_stack: Stack
    ) -> None:
        atr = await _publish_atr(live_stack.redis, "INFY")
        await live_stack.service.start()
        await live_stack.publish(_orb("INFY"))
        result = await live_stack.consume_one()

        assert result is not None and result.outcome is Outcome.SUBMITTED, result
        (entry,) = live_stack.account.placed
        stop_distance = (atr * Decimal("1.5")).quantize(Decimal("0.0001"), rounding=ROUND_DOWN)
        # Rs 5,000 of risk (1% of 5 lakh) over the ATR stop: the binding clamp,
        # well inside the 83-share position cap and the 1,666-share margin cap.
        assert entry["quantity"] == int(Decimal(5000) / stop_distance)
        assert entry["quantity"] < 83
        (asked,) = live_stack.account.margin_calls
        assert [(a["tradingsymbol"], a["transaction_type"], a["product"]) for a in asked] == [
            ("INFY", "BUY", "MIS")
        ]

    async def test_a_dear_margin_binds_instead(self, live_stack: Stack) -> None:
        """Rs 8,000 a share against Rs 4 lakh available: 50 shares, below the
        ATR's answer - so the broker's number is the one that sized it."""
        atr = await _publish_atr(live_stack.redis, "INFY")
        live_stack.account.margin_per_share["INFY"] = 8000.0
        await live_stack.service.start()
        await live_stack.publish(_orb("INFY"))
        result = await live_stack.consume_one()

        assert result is not None and result.outcome is Outcome.SUBMITTED, result
        (entry,) = live_stack.account.placed
        assert entry["quantity"] == 50
        assert int(Decimal(5000) / (atr * Decimal("1.5"))) > 50, "the ATR alone allowed more"


class TestS14Ac2EachMissingInputRejectsByName:
    async def _rejected(self, stack: Stack, symbol: str = "INFY"):
        await stack.service.start()
        await stack.publish(_orb(symbol))
        result = await stack.consume_one()
        assert result is not None and result.outcome is Outcome.REJECTED, result
        assert stack.account.placed == [], "a rejected signal placed an order"
        return result

    async def test_no_published_atr(self, live_stack: Stack) -> None:
        result = await self._rejected(live_stack)
        assert "ATR for INFY" in result.detail

    async def test_a_stale_atr(self, live_stack: Stack) -> None:
        """Published half an hour ago: six 5m bars have closed since."""
        await _publish_atr(live_stack.redis, "INFY", last_open=NOW - dt.timedelta(minutes=35))
        result = await self._rejected(live_stack)
        assert "ATR for INFY" in result.detail

    async def test_a_strategy_this_service_was_not_given_has_no_atr(
        self, live_stack: Stack
    ) -> None:
        """The ATR is published on orb_classic's timeframe; a signal from a
        strategy the service does not know is not sized from it."""
        await _publish_atr(live_stack.redis, "INFY")
        await live_stack.service.start()
        await live_stack.publish(_rec("INFY"))  # strategy_id orb_long_v1
        result = await live_stack.consume_one()
        assert result is not None and result.outcome is Outcome.REJECTED
        assert "ATR for INFY" in result.detail
        assert live_stack.account.placed == []

    async def test_the_margin_call_fails(self, live_stack: Stack) -> None:
        await _publish_atr(live_stack.redis, "INFY")
        live_stack.account.margin_error = ConnectionError("Kite /margins/orders timed out")
        result = await self._rejected(live_stack)
        assert "per-share margin requirement for INFY" in result.detail

    async def test_the_broker_answers_zero(self, live_stack: Stack) -> None:
        await _publish_atr(live_stack.redis, "INFY")
        live_stack.account.margin_per_share["INFY"] = 0.0
        result = await self._rejected(live_stack)
        assert "per-share margin requirement for INFY" in result.detail


class TestS14Ac3AnUnknownCorrelationRefusesASecondPosition:
    async def _hold_tcs(self, stack: Stack) -> None:
        await _publish_atr(stack.redis, "TCS")
        await _publish_atr(stack.redis, "INFY")
        await stack.service.start()
        await stack.publish(_orb("TCS"))
        first = await stack.consume_one()
        assert first is not None and first.outcome is Outcome.SUBMITTED, first
        (entry,) = stack.account.placed
        stack.account.fill(entry["tag"], entry["quantity"], "1200.50")
        stack.account.hold("TCS", quantity=entry["quantity"])
        await stack.service.tick()
        assert isinstance(stack.manager.tracked("TCS"), ProtectedPosition)

    async def test_a_held_name_with_no_daily_history(self, live_stack: Stack) -> None:
        await self._hold_tcs(live_stack)
        placed = len(live_stack.account.placed)
        await live_stack.publish(_orb("INFY"))
        result = await live_stack.consume_one()

        assert result is not None and result.outcome is Outcome.REJECTED, result
        assert result.reason is not None and result.reason.value == "RISK_ENGINE_FAULT"
        assert "no correlation available" in result.detail and "TCS" in result.detail
        assert len(live_stack.account.placed) == placed

    async def test_the_control_with_history_the_second_position_is_taken(
        self, live_stack: Stack, session, instruments, calendar
    ) -> None:
        """Same book, daily closes in Postgres for both: computable, low, and
        the second entry goes - so the refusal above was the missing history."""
        await _daily_history(session, instruments, calendar, "INFY", "TCS")
        await self._hold_tcs(live_stack)
        await live_stack.publish(_orb("INFY"))
        result = await live_stack.consume_one()
        assert result is not None and result.outcome is Outcome.SUBMITTED, result

    async def test_history_that_stopped_before_yesterday_is_unknown(
        self, live_stack: Stack, session, instruments, calendar
    ) -> None:
        await _daily_history(session, instruments, calendar, "INFY", "TCS")
        await session.execute(
            text("DELETE FROM ohlcv WHERE timeframe = '1d' AND ts >= :since"),
            {"since": _at_ist(calendar.previous_trading_day(TRADE_DATE), 0, 0)},
        )
        await self._hold_tcs(live_stack)
        await live_stack.publish(_orb("INFY"))
        result = await live_stack.consume_one()
        assert result is not None and result.outcome is Outcome.REJECTED
        assert "no correlation available" in result.detail


# ===========================================================================
# E20-S05 - the health gate, fed by real heartbeats
# ===========================================================================


def _live_with_health(session, instruments, calendar):
    """The E15-S14 producers, with health from the real heartbeat roll-up."""

    def facts(stack: Stack) -> LiveSessionFacts:
        return LiveSessionFacts(
            health=HeartbeatHealth(stack.redis),
            atr=PublishedATR(stack.redis, timeframes=strategy_timeframes([_ORB])),
            margin=BrokerMarginPerShare(stack.adapter),
            correlations=DailyCloseCorrelations(
                BarRepository(session, instruments), calendar=calendar
            ),
            prices=MarketAt(Decimal("1200.00")),
        )

    return facts


async def _others_ready(redis: aioredis.Redis, *, skip: set[str] = frozenset()) -> None:
    """Every trading service except this one beats READY - as each process will."""
    for service in sorted(TRADING_SERVICES - {"execution-svc"} - skip):
        await HeartbeatWriter(redis, service=service).beat(ServiceState.READY, now=NOW)


@pytest.fixture
def healthy_stack(session, instruments, redis, audit, calendar) -> Stack:
    return Stack(
        session,
        instruments,
        redis,
        audit,
        calendar,
        facts=_live_with_health(session, instruments, calendar),
    )


class TestE20S05TheHealthGateForReal:
    async def test_every_service_ready_and_the_signal_is_taken(self, healthy_stack: Stack) -> None:
        await _publish_atr(healthy_stack.redis, "INFY")
        await _others_ready(healthy_stack.redis)
        await healthy_stack.service.start()
        await healthy_stack.service.beat()  # its own READY, as run() does every 10 s
        await healthy_stack.publish(_orb("INFY"))
        result = await healthy_stack.consume_one()
        assert result is not None and result.outcome is Outcome.SUBMITTED, result

    async def test_a_silent_service_is_named_and_nothing_is_placed(
        self, healthy_stack: Stack, session: AsyncSession
    ) -> None:
        await _publish_atr(healthy_stack.redis, "INFY")
        await _others_ready(healthy_stack.redis, skip={"market-ingest"})
        await healthy_stack.service.start()
        await healthy_stack.service.beat()
        await healthy_stack.publish(_orb("INFY"))
        result = await healthy_stack.consume_one()

        assert result is not None and result.outcome is Outcome.REJECTED
        assert result.reason is not None and result.reason.value == "HEALTH_GATE_FAILED"
        assert "market-ingest (no heartbeat)" in result.detail
        assert healthy_stack.account.placed == []
        assert ("health_gate", "rejected") in await _audit_rows(session)

    async def test_the_execution_service_counts_itself(self, healthy_stack: Stack) -> None:
        """Restored and reconciled, but its own heartbeat still says STARTING
        (written before start): the gate waits for it like any other service."""
        await _publish_atr(healthy_stack.redis, "INFY")
        await _others_ready(healthy_stack.redis)
        await healthy_stack.service.beat()  # STARTING
        await healthy_stack.service.start()
        await healthy_stack.publish(_orb("INFY"))
        result = await healthy_stack.consume_one()
        assert result is not None and result.outcome is Outcome.REJECTED
        assert "execution-svc (STARTING" in result.detail

    async def test_the_ttl_really_expires_a_dead_services_heartbeat(
        self, healthy_stack: Stack
    ) -> None:
        """The expiry IS the liveness mechanism - shown in Redis, not assumed."""
        redis = healthy_stack.redis
        await HeartbeatWriter(redis, service="notifier", ttl_seconds=1).beat(
            ServiceState.READY, now=NOW
        )
        health = HeartbeatHealth(redis)
        before = await health.unhealthy_services(now=NOW)
        assert before is not None and not any(s.startswith("notifier") for s in before)
        await asyncio.sleep(1.5)
        after = await health.unhealthy_services(now=NOW)
        assert after is not None and "notifier (no heartbeat)" in after


# ===========================================================================
# E15-S10 - the real execution stack over the paper broker
# ===========================================================================


class _PaperTape:
    """Quotes for the paper broker, stamped at the stack's clock."""

    def __init__(self, clock: dict[str, dt.datetime]) -> None:
        self._clock = clock
        self.quotes: dict[str, QuoteState] = {}

    def __call__(self, symbol: str) -> QuoteState | None:
        return self.quotes.get(symbol)

    def quote(self, symbol: str, ltp: str, **depth: Any) -> None:
        self.quotes[symbol] = QuoteState(
            symbol=symbol, ltp=Decimal(ltp), as_of=self._clock["now"], **depth
        )


def _paper_stack(session, instruments, redis, audit, calendar, **config: Any):
    clock = {"now": NOW}
    tape = _PaperTape(clock)
    paper = PaperKite(
        quotes=tape,
        clock=lambda: clock["now"],
        # The instrument master's tick, as the adapter over it snaps to.
        tick_size=instruments.tick_size,
        config=PaperConfig(**({"slippage_bps": Decimal("0")} | config)),
    )
    stack = Stack(
        session, instruments, redis, audit, calendar, account=paper, clock=lambda: clock["now"]
    )
    return stack, paper, tape, clock


def _paper_orders(paper: PaperKite) -> list[tuple[str, str, int, int, str]]:
    return [
        (o["transaction_type"], o["order_type"], o["quantity"], o["filled_quantity"], o["status"])
        for o in paper.orders()
    ]


class TestE15S10TheRealStackOverPaper:
    async def test_entered_protected_and_stopped_out_on_paper_prices(
        self, session, instruments, redis, audit, calendar
    ) -> None:
        stack, paper, tape, clock = _paper_stack(session, instruments, redis, audit, calendar)
        tape.quote("INFY", "1200.00")
        await stack.service.start()
        await stack.publish(_rec("INFY"))
        result = await stack.consume_one()
        assert result is not None and result.outcome is Outcome.SUBMITTED, result

        report = await stack.service.tick()  # the paper broker fills on this read
        assert report is not None and report.booked == ["INFY"], report
        tracked = stack.manager.tracked("INFY")
        assert isinstance(tracked, ProtectedPosition)
        quantity = tracked.position.quantity
        assert _paper_orders(paper) == [
            ("BUY", "MARKET", quantity, quantity, "COMPLETE"),
            ("SELL", "SL-M", quantity, 0, "TRIGGER PENDING"),
        ]
        assert tracked.position.entry_price == Decimal("1200.0000")

        clock["now"] += dt.timedelta(minutes=1)
        tape.quote("INFY", "1170.00")  # through the stop
        await stack.service.tick()  # the stop fills on this read
        await stack.service.tick()  # and this cycle closes the position
        assert stack.manager.open_positions() == []
        row = (
            await session.execute(text("SELECT status, exit_reason, realized_pnl FROM positions"))
        ).one()
        assert (row.status, row.exit_reason) == ("CLOSED", "STOP")
        assert row.realized_pnl == (Decimal("1170") - Decimal("1200")) * quantity
        (held,) = paper.positions()["net"]
        assert held["quantity"] == 0

    async def test_squared_off_at_the_deadline_on_paper(
        self, session, instruments, redis, audit, calendar
    ) -> None:
        stack, paper, tape, clock = _paper_stack(session, instruments, redis, audit, calendar)
        tape.quote("INFY", "1200.00")
        await stack.service.start()
        await stack.publish(_rec("INFY"))
        await stack.consume_one()
        await stack.service.tick()
        assert isinstance(stack.manager.tracked("INFY"), ProtectedPosition)

        clock["now"] = _at_ist(TRADE_DATE, 15, 15)
        tape.quote("INFY", "1210.00")
        await stack.service.sweep()  # cancels the stop, sends the protected MARKET exit
        clock["now"] += dt.timedelta(seconds=30)
        tape.quote("INFY", "1210.00")
        await stack.service.on_reconnect()  # reads the fill and closes

        statuses = [(o["order_type"], o["status"]) for o in paper.orders()]
        assert statuses == [("MARKET", "COMPLETE"), ("SL-M", "CANCELLED"), ("MARKET", "COMPLETE")]
        row = (await session.execute(text("SELECT status, exit_reason FROM positions"))).one()
        assert (row.status, row.exit_reason) == ("CLOSED", "TIME")
        assert paper.positions()["net"][0]["quantity"] == 0

    async def test_an_entry_the_paper_account_cannot_carry_is_rejected_and_released(
        self, session, instruments, redis, audit, calendar
    ) -> None:
        """The risk engine sized it from the facts it was given (83 shares, the
        20% position cap); the broker's own RMS - margin at 100% against a
        Rs 50,000 account - refused it: the path a live rejection takes."""
        stack, paper, tape, _clock = _paper_stack(
            session,
            instruments,
            redis,
            audit,
            calendar,
            opening_cash=Decimal("50000"),
            margin_rate=Decimal("1"),
        )
        tape.quote("INFY", "1200.00")
        await stack.service.start()
        await stack.publish(_rec("INFY"))
        result = await stack.consume_one()
        assert result is not None and result.outcome is Outcome.SUBMITTED
        report = await stack.service.tick()
        assert report is not None and report.booked == []
        (entry,) = paper.orders()
        assert entry["status"] == "REJECTED" and entry["status_message"].startswith("RMS:")
        assert stack.manager.open_positions() == []
        assert len(stack.service.pending) == 0, "a rejected entry must release its slot"
        assert not (await stack.halts.state()).any_halted

    async def test_a_partly_filled_entry_is_frozen_and_only_what_filled_is_protected(
        self, session, instruments, redis, audit, calendar
    ) -> None:
        """E15-S12's freeze, against a broker that really produces partial
        fills: the first cycle sees 10 of the order filled, cancels the rest so
        no later share can arrive without a stop, and books exactly what filled
        - with a stop for exactly that many."""
        stack, paper, tape, clock = _paper_stack(session, instruments, redis, audit, calendar)
        tape.quote("INFY", "1200.00", ask=Decimal("1200.00"), ask_qty=10)
        await stack.service.start()
        await stack.publish(_rec("INFY"))
        await stack.consume_one()
        for _ in range(4):
            await stack.service.tick()
            clock["now"] += dt.timedelta(seconds=30)
            tape.quote("INFY", "1200.00", ask=Decimal("1200.00"), ask_qty=10)

        entry, *rest = paper.orders()
        assert (entry["status"], entry["filled_quantity"]) == ("CANCELLED", 10)
        assert entry["quantity"] > 10, "the order was larger than the depth"
        tracked = stack.manager.tracked("INFY")
        assert isinstance(tracked, ProtectedPosition), tracked
        assert tracked.position.quantity == 10
        working_stops = [(o["quantity"], o["status"]) for o in rest if o["order_type"] == "SL-M"]
        assert working_stops == [(10, "TRIGGER PENDING")]
        assert paper.positions()["net"][0]["quantity"] == 10
        assert not (await stack.halts.state()).any_halted


# ===========================================================================
# E15-S15 - the end-of-day verdict and statistics, against the real stack
# ===========================================================================

#: 25 Aug 2026's closing auction ends at 15:35 IST (CAS_SCHEDULE).
AFTER_CLOSE = _at_ist(TRADE_DATE, 15, 40)


async def _a_protected_position(stack: Stack) -> int:
    """Enter INFY through the stream and book it with its stop. The quantity."""
    await stack.service.start()
    await stack.publish(_rec("INFY"))
    await stack.consume_one()
    (entry,) = stack.account.placed
    stack.account.fill(entry["tag"], entry["quantity"], "1200.50")
    stack.account.hold("INFY", quantity=entry["quantity"])
    await stack.service.tick()
    assert isinstance(stack.manager.tracked("INFY"), ProtectedPosition)
    return int(entry["quantity"])


async def _squared_off(stack: Stack, clock: dict[str, dt.datetime], quantity: int) -> None:
    clock["now"] = _at_ist(TRADE_DATE, 15, 15)
    await stack.service.sweep()
    exit_ = stack.account.placed[-1]
    stack.account.fill(exit_["tag"], exit_["quantity"], "1210.00")
    stack.account.net[0]["quantity"] = 0
    stack.account.net[0]["day_sell_quantity"] = quantity
    clock["now"] = _at_ist(TRADE_DATE, 15, 15, 30)
    await stack.service.on_reconnect()
    assert stack.manager.open_positions() == []


async def _eod_rows(session: AsyncSession) -> list[tuple[str, Any]]:
    rows = (
        await session.execute(
            text("SELECT outcome, payload FROM decision_log WHERE stage = 'END_OF_DAY'")
        )
    ).all()
    return [(r.outcome, r.payload) for r in rows]


class TestE15S15Ac1TheVerdictFromTheRealReconciler:
    async def test_a_squared_off_day_is_flat(self, session, instruments, redis, audit, calendar):
        clock = {"now": NOW}
        stack = Stack(session, instruments, redis, audit, calendar, clock=lambda: clock["now"])
        quantity = await _a_protected_position(stack)
        await _squared_off(stack, clock, quantity)

        clock["now"] = AFTER_CLOSE
        report = await stack.service.end_of_day()

        assert report.verdict.flat, report.verdict.describe()
        assert report.cycle is not None
        assert not (await stack.halts.state()).any_halted
        ((outcome, payload),) = await _eod_rows(session)
        assert outcome == "FLAT" and payload["flat"] is True
        assert payload["statistics"]["trades"] == 1

    async def test_a_position_left_open_is_named_and_halts(
        self, session, instruments, redis, audit, calendar
    ):
        """The square-off never ran: the book, the row, the broker's holding,
        the working stop at the broker and its unsettled record are each named."""
        clock = {"now": NOW}
        stack = Stack(session, instruments, redis, audit, calendar, clock=lambda: clock["now"])
        await _a_protected_position(stack)

        clock["now"] = AFTER_CLOSE
        report = await stack.service.end_of_day()

        kinds = {(item.kind, item.symbol) for item in report.verdict.leftovers}
        assert kinds == {
            (LeftoverKind.BOOK_POSITION, "INFY"),
            (LeftoverKind.OPEN_RECORD, "INFY"),
            (LeftoverKind.BROKER_POSITION, "INFY"),
            (LeftoverKind.WORKING_ORDER, "INFY"),
            (LeftoverKind.UNSETTLED_ORDER, "INFY"),
        }, report.verdict.describe()
        state = await stack.halts.state()
        assert state.kill_switch
        assert state.records["kill_switch"].reason is HaltReason.BOOK_NOT_FLAT
        ((outcome, payload),) = await _eod_rows(session)
        assert outcome == "NOT_FLAT" and payload["leftover_count"] == 5

    async def test_a_stop_left_working_after_the_exit_is_named(
        self, session, instruments, redis, audit, calendar
    ):
        """AC1's 'a working stop': the position closed, and its stop - which
        our record says was cancelled - is working at the broker again."""
        clock = {"now": NOW}
        stack = Stack(session, instruments, redis, audit, calendar, clock=lambda: clock["now"])
        quantity = await _a_protected_position(stack)
        await _squared_off(stack, clock, quantity)
        stop = next(p for p in stack.account.placed if p["order_type"] == "SL-M")
        row = next(r for r in stack.account.book if r["tag"] == stop["tag"])
        row["status"] = "TRIGGER PENDING"

        clock["now"] = AFTER_CLOSE
        report = await stack.service.end_of_day()

        assert [i.kind for i in report.verdict.leftovers] == [LeftoverKind.WORKING_ORDER]
        assert (await stack.halts.state()).kill_switch

    async def test_before_the_books_close_it_is_refused(
        self, session, instruments, redis, audit, calendar
    ):
        clock = {"now": NOW}
        stack = Stack(session, instruments, redis, audit, calendar, clock=lambda: clock["now"])
        await _a_protected_position(stack)
        clock["now"] = _at_ist(TRADE_DATE, 15, 34)
        with pytest.raises(ValueError, match="books closed"):
            await stack.service.end_of_day()
        assert not (await stack.halts.state()).any_halted
        assert await _eod_rows(session) == []


class TestE15S15Ac2TheStatisticsOnPaper:
    async def test_the_net_is_the_loss_limits_and_within_paise_of_the_account(
        self, session, instruments, redis, audit, calendar
    ):
        """One stop-out and one time exit on the paper broker, whose account
        charges every executed order. The report's net IS day_ledger's for the
        same orders (AC2). Against the paper account's own change it may differ
        by the rounding of the two charge schedules - day_ledger rounds each
        order's charges UP, the paper account to the nearest paisa - so it is
        never ABOVE the account, and never more than a paisa an order below."""
        stack, paper, tape, clock = _paper_stack(session, instruments, redis, audit, calendar)
        tape.quote("INFY", "1200.00")
        tape.quote("TCS", "1200.00")
        await stack.service.start()
        await stack.publish(_rec("INFY"))
        await stack.consume_one()
        await stack.service.tick()
        clock["now"] += dt.timedelta(minutes=1)
        tape.quote("INFY", "1170.00")  # through INFY's stop
        await stack.service.tick()
        await stack.service.tick()

        tape.quote("TCS", "1200.00")
        await stack.publish(_rec("TCS"))
        await stack.consume_one()
        await stack.service.tick()
        clock["now"] = _at_ist(TRADE_DATE, 15, 5)  # TCS is CAS: 15:10 minus the buffer
        tape.quote("TCS", "1215.00")
        await stack.service.sweep()
        clock["now"] += dt.timedelta(seconds=30)
        tape.quote("TCS", "1215.00")
        await stack.service.on_reconnect()
        assert stack.manager.open_positions() == []

        clock["now"] = AFTER_CLOSE
        report = await stack.service.end_of_day()
        assert report.verdict.flat, report.verdict.describe()
        stats = report.statistics
        assert stats is not None

        orders = await stack.orders.orders_placed_since(_at_ist(TRADE_DATE, 0, 0))
        assert stats.net == day_ledger(orders, lambda _s: None).net
        assert (len(stats.trades), stats.wins, stats.losses, stats.booked) == (2, 1, 1, 2)
        assert stats.reconciles and stats.unbooked == ()
        closed = await stack.positions.closed_since(_at_ist(TRADE_DATE, 0, 0))
        assert {str(r["correlation_id"]) for r in closed} == {
            str(t.correlation_id) for t in stats.trades
        }

        account = (
            sum((Decimal(str(h["pnl"])) for h in paper.positions()["net"]), Decimal(0))
            - paper.charges_total
        )
        executed = sum(1 for o in orders if o["filled_quantity"])
        assert stats.net is not None
        assert stats.net <= account
        assert account - stats.net <= Decimal("0.01") * executed

        loser, winner = stats.trades
        assert loser.symbol == "INFY" and loser.r_multiple is not None
        assert loser.r_multiple < Decimal("-1"), "a full stop-out, plus charges"
        assert winner.symbol == "TCS" and winner.r_multiple is not None
        assert winner.r_multiple > 0
