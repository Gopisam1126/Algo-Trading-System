"""E12-S10 against the real tables: the baseline the monitor reads, the figures it
writes, and the monitor itself - demoting and retiring a registered strategy
from the positions and orders it really traded.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from algotrader.common.config import StrategyDegradationConfig, StrategyPromotionConfig
from algotrader.common.db import engine as db_engine
from algotrader.common.db.repositories import (
    InstrumentRepository,
    OrderRepository,
    PositionRepository,
    StrategyLifecycleRepository,
    StrategyPerformanceRepository,
    StrategyRepository,
)
from algotrader.common.enums import StrategyState
from algotrader.execution.strategy_record import database_units
from algotrader.strategy.dsl import load_strategy_yaml
from algotrader.strategy.monitor import AlertKind, DegradationMonitor, MonitorAlert
from algotrader.strategy.registry import StrategyRegistry
from tests.approvals import walk

pytestmark = [pytest.mark.integration]

S = StrategyState
CODE = Path(__file__).resolve().parents[2]
DOC = load_strategy_yaml((CODE / "config" / "strategies" / "orb_classic.yaml").read_text("utf-8"))
SID = DOC.id
T0 = dt.datetime(2026, 12, 9, 10, 0, tzinfo=dt.UTC)
DAY = dt.date(2026, 12, 10)
_RUNNER = asyncio.Runner()


def _plain(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _run(coro: Any) -> Any:
    return _RUNNER.run(coro)


@pytest.fixture(scope="module", autouse=True)
def _close_runner() -> Iterator[None]:
    yield
    _RUNNER.close()


def _wipe(url: str) -> None:
    with psycopg.connect(_plain(url), autocommit=True) as conn:
        for table in (
            "strategy_performance",
            "orders",
            "positions",
            "strategy_approval",
            "strategy_state_change",
            "strategy_validation",
            "strategy",
        ):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("DELETE FROM instruments WHERE tradingsymbol LIKE 'DEG%'")


@pytest.fixture
def url(migrated_database: str) -> Iterator[str]:
    _wipe(migrated_database)
    yield migrated_database
    _wipe(migrated_database)


@pytest.fixture
def owner(url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(_plain(url), autocommit=True) as conn:
        yield conn


def _register(url: str) -> None:
    async def go() -> None:
        engine = db_engine.create_engine_from_url(url)
        try:
            factory = db_engine.create_session_factory(engine)
            async with db_engine.unit_of_work(factory) as session:
                await StrategyRegistry(StrategyRepository(session)).register(DOC, now=T0)
        finally:
            await engine.dispose()

    _run(go())


def _validation(conn: psycopg.Connection, **over: Any) -> None:
    """The gauntlet's run. A run is recorded only while its strategy is
    VALIDATING (the trigger refuses any other state), so a DRAFT strategy is
    submitted first, as the gauntlet's would be."""
    if _state_of(conn) == "DRAFT":
        walk(conn, SID, "VALIDATING")
    _insert_run(conn, **over)


def _state_of(conn: psycopg.Connection) -> str:
    row = conn.execute("SELECT state FROM strategy WHERE id = %s", (SID,)).fetchone()
    assert row is not None
    return str(row[0])


def _insert_run(conn: psycopg.Connection, **over: Any) -> None:
    values = {
        "strategy_id": SID,
        "run_at": T0,
        "passed": True,
        "checks": "{}",
        "trial_count_at_run": 1,
        "observed_sharpe": Decimal("0.30"),
        "win_rate": Decimal("0.55"),
        "max_drawdown_r": Decimal("8"),
        **over,
    }
    cols, marks = ", ".join(values), ", ".join(["%s"] * len(values))
    conn.execute(
        f"INSERT INTO strategy_validation ({cols}) VALUES ({marks})", tuple(values.values())
    )


def _instrument(conn: psycopg.Connection) -> int:
    row = conn.execute(
        "INSERT INTO instruments (tradingsymbol, exchange, broker_token, tick_size) "
        "VALUES (%s, 'NSE', %s, 0.10) RETURNING id",
        (f"DEG{uuid.uuid4().hex[:6].upper()}", uuid.uuid4().hex[:12]),
    ).fetchone()
    assert row is not None
    return int(row[0])


def _trade(
    conn: psycopg.Connection,
    symbol_id: int,
    opened: dt.datetime,
    exit_price: str,
    *,
    sid: str = SID,
) -> None:
    """One closed long of 10 at 1,500 with a stop at 1,490, and its two filled orders."""
    cid = uuid.uuid4()
    closed = opened + dt.timedelta(hours=1)
    conn.execute(
        "INSERT INTO positions (correlation_id, symbol_id, strategy_id, slot_index, direction, "
        "quantity, entry_price, stop_price, opened_at, squareoff_deadline, status, closed_at, "
        "exit_price, exit_reason) VALUES (%s, %s, %s, 0, 'LONG', 10, 1500, 1490, %s, %s, "
        "'CLOSED', %s, %s, 'STOP')",
        (cid, symbol_id, sid, opened, opened + dt.timedelta(hours=5), closed, Decimal(exit_price)),
    )
    for side, price, at, intent in (
        ("BUY", "1500", opened, "ENTRY"),
        ("SELL", exit_price, closed, "STOP"),
    ):
        conn.execute(
            "INSERT INTO orders (client_order_id, correlation_id, symbol_id, side, order_type, "
            "product, quantity, limit_price, status, filled_quantity, average_price, intent, "
            "placed_at, last_update_at) VALUES (%s, %s, %s, %s, 'LIMIT', 'MIS', 10, %s, "
            "'FILLED', 10, %s, %s, %s, %s)",
            (
                f"deg-{uuid.uuid4().hex[:12]}",
                cid,
                symbol_id,
                side,
                Decimal(price),
                Decimal(price),
                intent,
                at,
                at,
            ),
        )


def _state(conn: psycopg.Connection) -> str:
    row = conn.execute("SELECT state FROM strategy WHERE id = %s", (SID,)).fetchone()
    assert row is not None
    return str(row[0])


class _Alerts:
    def __init__(self) -> None:
        self.sent: list[MonitorAlert] = []

    async def send(self, alert: MonitorAlert) -> None:
        self.sent.append(alert)


def _monitor(url: str, alerts: _Alerts) -> Any:
    async def go() -> Any:
        engine = db_engine.create_engine_from_url(url)
        try:
            monitor = DegradationMonitor(
                database_units(db_engine.create_session_factory(engine)),
                promotion=StrategyPromotionConfig(),
                degradation=StrategyDegradationConfig(),
                alerts=alerts,
            )
            return await monitor.run(DAY)
        finally:
            await engine.dispose()

    return _run(go())


def _read(url: str, fn: Any) -> Any:
    async def go() -> Any:
        engine = db_engine.create_engine_from_url(url)
        try:
            factory = db_engine.create_session_factory(engine)
            async with db_engine.read_only(factory) as session:
                return await fn(session)
        finally:
            await engine.dispose()

    return _run(go())


class TestTheValidationRunIsARecord:
    def test_the_application_cannot_rewrite_or_erase_a_run(
        self, url: str, owner: psycopg.Connection
    ) -> None:
        _register(url)
        _validation(owner)
        for sql in (
            "UPDATE strategy_validation SET observed_sharpe = 0.01",
            "DELETE FROM strategy_validation",
        ):
            with owner.transaction(force_rollback=True):
                owner.execute("SET LOCAL ROLE algotrader_app")
                with pytest.raises(
                    psycopg.errors.InsufficientPrivilege,
                    match="permission denied for table strategy_validation",
                ):
                    owner.execute(sql)

    def test_the_control_it_may_still_add_one(self, url: str, owner: psycopg.Connection) -> None:
        _register(url)
        walk(owner, SID, "VALIDATING")
        with owner.transaction(force_rollback=True):
            owner.execute("SET LOCAL ROLE algotrader_app")
            _insert_run(owner)

    @pytest.mark.parametrize("state", ["DRAFT", "SHADOW", "ACTIVE", "DEGRADED"])
    @pytest.mark.parametrize("role", [None, "algotrader_app"])
    def test_a_run_is_recorded_only_while_validating(
        self, url: str, owner: psycopg.Connection, state: str, role: str | None
    ) -> None:
        """Append-only left INSERT, and the monitor reads the LATEST run: a
        newer, weaker run added to a live strategy would have been its baseline
        from then on (QA-SEC-51). Refused for every writer, the owner too."""
        _register(url)
        if state != "DRAFT":
            _validation(owner)  # the run that validated it
            walk(owner, SID, state)
        weaker = {"observed_sharpe": Decimal("0.0001"), "max_drawdown_r": Decimal(1000)}
        refused = re.escape(f"recorded only while its strategy is VALIDATING; strategy {SID} is")
        with owner.transaction(force_rollback=True):
            if role:
                owner.execute(f"SET LOCAL ROLE {role}")
            with pytest.raises(psycopg.errors.CheckViolation, match=refused + f" {state}"):
                _insert_run(owner, **weaker)
        runs = owner.execute(
            "SELECT observed_sharpe FROM strategy_validation WHERE strategy_id = %s", (SID,)
        ).fetchall()
        assert runs == ([] if state == "DRAFT" else [(Decimal("0.3000"),)])

    def test_a_run_waits_for_a_move_out_of_validating_and_is_then_refused(
        self, url: str, owner: psycopg.Connection
    ) -> None:
        """The trigger reads the strategy FOR SHARE: a run cannot read a
        VALIDATING that a concurrent, uncommitted move is replacing - it waits
        for the move, then sees where the strategy went."""
        _register(url)
        walk(owner, SID, "VALIDATING")
        with psycopg.connect(_plain(url)) as mover, psycopg.connect(_plain(url)) as gauntlet:
            mover.execute(
                "UPDATE strategy SET state = 'SHADOW', state_reason = 'validated' WHERE id = %s",
                (SID,),
            )  # open: the move is not committed yet
            gauntlet.execute("SET lock_timeout = '300ms'")
            with pytest.raises(
                psycopg.errors.LockNotAvailable, match="canceling statement due to lock timeout"
            ):
                _insert_run(gauntlet)
            gauntlet.rollback()
            mover.commit()
            with pytest.raises(psycopg.errors.CheckViolation, match="is SHADOW"):
                _insert_run(gauntlet)
            gauntlet.rollback()

    @pytest.mark.parametrize(
        ("column", "value"), [("win_rate", Decimal("1.5")), ("max_drawdown_r", Decimal(-1))]
    )
    def test_a_baseline_out_of_its_domain_is_refused(
        self, url: str, owner: psycopg.Connection, column: str, value: Decimal
    ) -> None:
        _register(url)
        with pytest.raises(psycopg.errors.CheckViolation, match="violates check constraint"):
            _validation(owner, **{column: value})

    def test_the_repository_reads_the_baseline(self, url: str, owner: psycopg.Connection) -> None:
        _register(url)
        _validation(owner, run_at=T0 - dt.timedelta(days=1), win_rate=Decimal("0.40"))
        _validation(owner)
        row = _read(url, lambda s: StrategyLifecycleRepository(s).latest_validation(SID))
        assert (row["observed_sharpe"], row["win_rate"], row["max_drawdown_r"]) == (
            Decimal("0.3000"),
            Decimal("0.5500"),
            Decimal("8.0000"),
        )


class TestTheFigures:
    def _row(self, **over: Any) -> dict[str, Any]:
        return {
            "strategy_id": SID,
            "as_of": DAY,
            "state": "ACTIVE",
            "trades": 30,
            "wins": 15,
            "realized_pnl": Decimal("1234.50"),
            "avg_r": Decimal("0.250"),
            "realized_sharpe": Decimal("0.1960"),
            "vs_backtest_ratio": Decimal("0.653"),
            **over,
        }

    def _write(self, url: str, *rows: dict[str, Any]) -> None:
        async def go() -> None:
            engine = db_engine.create_engine_from_url(url)
            try:
                factory = db_engine.create_session_factory(engine)
                async with db_engine.unit_of_work(factory) as session:
                    for row in rows:
                        await StrategyPerformanceRepository(session).record(row)
            finally:
                await engine.dispose()

        _run(go())

    def test_a_second_run_on_the_same_day_replaces_the_row(self, url: str) -> None:
        _register(url)
        self._write(url, self._row(), self._row(trades=31, wins=16))
        rows = _read(url, lambda s: StrategyPerformanceRepository(s).figures(SID))
        assert [(r["trades"], r["wins"]) for r in rows] == [(31, 16)]

    def test_more_wins_than_trades_is_refused(self, url: str) -> None:
        _register(url)
        with pytest.raises(Exception, match="ck_strategy_performance_wins_within_trades") as caught:
            self._write(url, self._row(wins=31))
        assert isinstance(
            caught.value.__cause__ or caught.value.orig, psycopg.errors.CheckViolation
        )  # type: ignore[attr-defined]

    def test_a_row_with_a_column_missing_is_refused_before_the_database(self, url: str) -> None:
        row = self._row()
        del row["avg_r"]
        with pytest.raises(ValueError, match="exactly"):
            self._write(url, row)


class TestTheReaders:
    def test_a_strategys_closed_positions_and_their_orders(
        self, url: str, owner: psycopg.Connection
    ) -> None:
        _register(url)
        symbol = _instrument(owner)
        _trade(owner, symbol, T0 + dt.timedelta(days=2), "1495")
        _trade(owner, symbol, T0 + dt.timedelta(days=1), "1490")
        _trade(owner, symbol, T0, "1510", sid="someone_else")
        # Still open: not yet a trade. Read as one, its trip would make the whole
        # record unpriceable (mutation #47 survived: no fixture held one).
        owner.execute(
            "INSERT INTO positions (correlation_id, symbol_id, strategy_id, slot_index, "
            "direction, quantity, entry_price, stop_price, opened_at, squareoff_deadline, "
            "status) VALUES (%s, %s, %s, 1, 'LONG', 10, 1500, 1490, %s, %s, 'OPEN')",
            (
                uuid.uuid4(),
                symbol,
                SID,
                T0 + dt.timedelta(days=3),
                T0 + dt.timedelta(days=3, hours=5),
            ),
        )

        async def read(session: Any) -> Any:
            instruments = InstrumentRepository(session)
            rows = await PositionRepository(session, instruments).closed_for_strategy(SID)
            orders = await OrderRepository(session, instruments).orders_for_correlations(
                [r["correlation_id"] for r in rows]
            )
            return rows, orders

        rows, orders = _read(url, read)
        assert [r["exit_price"] for r in rows] == [Decimal("1490"), Decimal("1495")]  # oldest first
        assert len(orders) == 4 and {o["correlation_id"] for o in orders} == {
            r["correlation_id"] for r in rows
        }

    def test_the_watched_strategies(self, url: str, owner: psycopg.Connection) -> None:
        _register(url)
        found = _read(url, lambda s: StrategyPerformanceRepository(s).strategies_in(["DRAFT"]))
        assert found == [SID]
        with pytest.raises(ValueError, match="not strategy states"):
            _read(url, lambda s: StrategyPerformanceRepository(s).strategies_in(["LIVE"]))


class TestTheMonitorOnTheRealTables:
    def test_a_losing_streak_demotes_then_continued_decay_retires(
        self, url: str, owner: psycopg.Connection
    ) -> None:
        _register(url)
        _validation(owner)
        walk(owner, SID, "ACTIVE")
        live_from = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1)
        symbol = _instrument(owner)
        for i in range(6):  # six full stops: -100 gross each, minus charges
            _trade(owner, symbol, live_from + dt.timedelta(days=i), "1490")

        alerts = _Alerts()
        (_outcome,) = _monitor(url, alerts)
        assert _state(owner) == "DEGRADED"
        assert [a.kind for a in alerts.sent] == [AlertKind.DEGRADED]
        history = owner.execute(
            "SELECT from_state, to_state, reason FROM strategy_state_change "
            "WHERE strategy_id = %s ORDER BY id DESC LIMIT 1",
            (SID,),
        ).fetchone()
        assert history is not None and history[:2] == ("ACTIVE", "DEGRADED")
        assert history[2].startswith("monitor: ") and "6 losses in a row" in history[2]
        figures = owner.execute(
            "SELECT state, trades, wins, avg_r FROM strategy_performance WHERE strategy_id = %s",
            (SID,),
        ).fetchall()
        assert len(figures) == 1 and figures[0][:3] == ("ACTIVE", 6, 0)
        assert figures[0][3] < Decimal(-1)  # a full stop plus its charges

        # Probation: fifteen more poor trades, all opened after the demotion.
        after = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1)
        for i in range(15):
            _trade(owner, symbol, after + dt.timedelta(days=10 + i), "1511" if i % 2 else "1490")
        alerts = _Alerts()
        _monitor(url, alerts)
        assert _state(owner) == "RETIRED"
        assert [a.kind for a in alerts.sent] == [AlertKind.RETIRED]
        reason = owner.execute(
            "SELECT retirement_reason FROM strategy WHERE id = %s", (SID,)
        ).fetchone()
        assert reason is not None and reason[0].startswith("monitor: ")

    def test_a_healthy_live_strategy_is_left_alone(
        self, url: str, owner: psycopg.Connection
    ) -> None:
        _register(url)
        _validation(owner)
        walk(owner, SID, "ACTIVE")
        start = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=1)
        symbol = _instrument(owner)
        for i in range(30):  # +2.5R winners and full stops, alternating
            _trade(owner, symbol, start + dt.timedelta(days=i), "1525" if i % 2 == 0 else "1490")
        alerts = _Alerts()
        _monitor(url, alerts)
        assert _state(owner) == "ACTIVE" and alerts.sent == []
        ratio = owner.execute(
            "SELECT vs_backtest_ratio FROM strategy_performance WHERE strategy_id = %s", (SID,)
        ).fetchone()
        assert ratio is not None and ratio[0] is not None and ratio[0] > Decimal("0.5")
