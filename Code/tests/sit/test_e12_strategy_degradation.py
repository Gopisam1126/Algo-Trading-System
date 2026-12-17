"""SIT for E12-S10: a live strategy's decline, judged each evening as the services' login.

On a database initialised as compose initialises one, the monitor runs as
``algotrader_svc`` through ``open_service_engine`` - the least-privilege check a
service passes at start - over positions and orders written as the execution
path writes them (two filled orders per closed position):

1. Decline and retirement. Healthy sessions leave it ACTIVE with its figures
   recorded; six full stops demote it to DEGRADED (half size) - and the
   registry still runs it, on the LIVE route; a probation of poor trades retires
   it, and the registry no longer runs it. Running the monitor twice in one
   evening moves nothing twice.
2. Decline and recovery. A clean full window after the demotion restores it.
3. The baseline cannot be lowered: as the services' login, the validation run
   the monitor reads cannot be rewritten or erased.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest

from algotrader.common.config import (
    DatabaseConfig,
    StrategyDegradationConfig,
    StrategyPromotionConfig,
)
from algotrader.common.db import engine as db_engine
from algotrader.common.db.repositories import StrategyRepository
from algotrader.common.enums import StrategyState
from algotrader.execution.service import DEGRADED_SIZE_FACTOR
from algotrader.execution.strategy_record import database_units
from algotrader.signals.loop import ROUTE_BY_STATE, Route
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
_RUNNER = asyncio.Runner()  # one loop for the module (SIT-007)


def _plain(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _run(coro: Any) -> Any:
    return _RUNNER.run(coro)


@pytest.fixture(scope="module", autouse=True)
def _close_runner() -> Iterator[None]:
    yield
    _RUNNER.close()


def _wipe(owner: str) -> None:
    with psycopg.connect(_plain(owner), autocommit=True) as conn:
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
        conn.execute("DELETE FROM instruments WHERE tradingsymbol LIKE 'SITDEG%'")


@pytest.fixture
def dbs(
    deployed_database: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, str]]:
    # A service finds its database as a deployed one does: DATABASE_URL names
    # the services' login, and open_service_engine refuses any other.
    monkeypatch.setenv("DATABASE_URL", deployed_database["svc"])
    _wipe(deployed_database["owner"])
    yield deployed_database
    _wipe(deployed_database["owner"])


class _Alerts:
    def __init__(self) -> None:
        self.sent: list[MonitorAlert] = []

    async def send(self, alert: MonitorAlert) -> None:
        self.sent.append(alert)


class Desk:
    """The world around the strategy: the owner sets it up (registration, the
    gauntlet's run, the approver's walk to ACTIVE) and books trades as the
    execution path would; the monitor runs as the services' login."""

    def __init__(self, dbs: dict[str, str]) -> None:
        self.dbs = dbs
        self.conn = psycopg.connect(_plain(dbs["owner"]), autocommit=True)
        row = self.conn.execute(
            "INSERT INTO instruments (tradingsymbol, exchange, broker_token, tick_size) "
            "VALUES (%s, 'NSE', %s, 0.10) RETURNING id",
            (f"SITDEG{uuid.uuid4().hex[:4].upper()}", uuid.uuid4().hex[:12]),
        ).fetchone()
        assert row is not None
        self.symbol = int(row[0])

    def close(self) -> None:
        self.conn.close()

    def go_live(self) -> None:
        async def register() -> None:
            engine = db_engine.create_engine_from_url(self.dbs["svc"])
            try:
                factory = db_engine.create_session_factory(engine)
                async with db_engine.unit_of_work(factory) as session:
                    await StrategyRegistry(StrategyRepository(session)).register(DOC, now=T0)
            finally:
                await engine.dispose()

        _run(register())
        walk(self.conn, SID, "VALIDATING")  # the gauntlet runs here, and only here
        self.conn.execute(
            "INSERT INTO strategy_validation (strategy_id, run_at, passed, checks, "
            "trial_count_at_run, observed_sharpe, win_rate, max_drawdown_r) "
            "VALUES (%s, now(), true, '{}', 1, 0.30, 0.55, 8)",
            (SID,),
        )
        walk(self.conn, SID, "ACTIVE", approved_by="Gopi")

    def book(self, *exits: str) -> None:
        """Closed longs of 10 at 1,500, stop 1,490; each exit price in turn.

        Each trade is stamped with the DATABASE's clock as it is booked, the
        clock that stamps a state change: a trade booked before an evening's
        demotion is before it, one booked after is after it, as in a session.
        (This harness first dated trades hours ahead, so the six stops that
        caused a demotion counted as trades since it, and the probation was
        judged early - a harness defect, found by this file's first run.)"""
        for exit_price in exits:
            row = self.conn.execute("SELECT clock_timestamp()").fetchone()
            assert row is not None
            opened, cid = row[0], uuid.uuid4()
            closed = opened + dt.timedelta(microseconds=1)
            self.conn.execute(
                "INSERT INTO positions (correlation_id, symbol_id, strategy_id, slot_index, "
                "direction, quantity, entry_price, stop_price, opened_at, squareoff_deadline, "
                "status, closed_at, exit_price, exit_reason) VALUES (%s, %s, %s, 0, 'LONG', 10, "
                "1500, 1490, %s, %s, 'CLOSED', %s, %s, 'STOP')",
                (
                    cid,
                    self.symbol,
                    SID,
                    opened,
                    opened + dt.timedelta(hours=5),
                    closed,
                    Decimal(exit_price),
                ),
            )
            for side, price, at, intent in (
                ("BUY", "1500", opened, "ENTRY"),
                ("SELL", exit_price, closed, "STOP"),
            ):
                self.conn.execute(
                    "INSERT INTO orders (client_order_id, correlation_id, symbol_id, side, "
                    "order_type, product, quantity, limit_price, status, filled_quantity, "
                    "average_price, intent, placed_at, last_update_at) VALUES (%s, %s, %s, %s, "
                    "'LIMIT', 'MIS', 10, %s, 'FILLED', 10, %s, %s, %s, %s)",
                    (
                        f"sit-{uuid.uuid4().hex[:12]}",
                        cid,
                        self.symbol,
                        side,
                        Decimal(price),
                        Decimal(price),
                        intent,
                        at,
                        at,
                    ),
                )

    def evening(self, day: dt.date) -> list[MonitorAlert]:
        """The monitor, as a service runs it."""
        alerts = _Alerts()

        async def go() -> None:
            engine = await db_engine.open_service_engine(DatabaseConfig())
            try:
                monitor = DegradationMonitor(
                    database_units(db_engine.create_session_factory(engine)),
                    promotion=StrategyPromotionConfig(),
                    degradation=StrategyDegradationConfig(),
                    alerts=alerts,
                )
                await monitor.run(day)
            finally:
                await engine.dispose()

        _run(go())
        return alerts.sent

    def state(self) -> str:
        row = self.conn.execute("SELECT state FROM strategy WHERE id = %s", (SID,)).fetchone()
        assert row is not None
        return str(row[0])

    def runnable(self) -> list[StrategyState]:
        async def go() -> list[StrategyState]:
            engine = db_engine.create_engine_from_url(self.dbs["svc"])
            try:
                factory = db_engine.create_session_factory(engine)
                async with db_engine.read_only(factory) as session:
                    loaded = await StrategyRegistry(StrategyRepository(session)).load()
                    return [r.state for r in loaded.runnable]
            finally:
                await engine.dispose()

        return list(_run(go()))

    def history(self) -> list[tuple[str, str, str, str]]:
        return [
            (str(a), str(b), str(c), str(d))
            for a, b, c, d in self.conn.execute(
                "SELECT from_state, to_state, changed_login, reason FROM strategy_state_change "
                "WHERE strategy_id = %s ORDER BY id",
                (SID,),
            ).fetchall()
        ]


@pytest.fixture
def desk(dbs: dict[str, str]) -> Iterator[Desk]:
    d = Desk(dbs)
    yield d
    d.close()


WIN, STOP = "1525", "1490"  # +2.5R and -1R gross, each less its charges
DAY = dt.date(2026, 12, 14)


def test_decline_and_retirement(desk: Desk) -> None:
    desk.go_live()
    desk.book(*([WIN, STOP] * 3))  # six healthy trades
    assert desk.evening(DAY) == []
    assert desk.state() == "ACTIVE"

    desk.book(*([STOP] * 6))  # six full stops in a row
    alerts = desk.evening(DAY + dt.timedelta(days=1))
    assert [a.kind for a in alerts] == [AlertKind.DEGRADED]
    assert desk.state() == "DEGRADED"
    # Still trading, on live capital, at half size.
    assert desk.runnable() == [S.DEGRADED] and ROUTE_BY_STATE[S.DEGRADED] is Route.LIVE
    assert Decimal("0.5") == DEGRADED_SIZE_FACTOR
    assert desk.evening(DAY + dt.timedelta(days=1)) == []  # the same evening again: no second move

    desk.book(*([STOP, "1511"] * 8)[:15])  # probation: a coin flip that pays 1.1R, Sharpe ~0
    alerts = desk.evening(DAY + dt.timedelta(days=2))
    assert [a.kind for a in alerts] == [AlertKind.RETIRED]
    assert desk.state() == "RETIRED" and desk.runnable() == []

    moves = desk.history()[-2:]
    assert [(m[0], m[1]) for m in moves] == [("ACTIVE", "DEGRADED"), ("DEGRADED", "RETIRED")]
    assert {m[2] for m in moves} == {"algotrader_svc"}  # the login the database saw
    assert all(m[3].startswith("monitor: ") for m in moves)
    # The healthy run ended on a stop, so the six stops make seven in a row.
    assert "7 losses in a row (>= 6)" in moves[0][3]
    assert "sharpe_below_validation" in moves[1][3]
    days = desk.conn.execute(
        "SELECT as_of, state FROM strategy_performance WHERE strategy_id = %s ORDER BY as_of",
        (SID,),
    ).fetchall()
    # The second run on the demotion's evening re-judged it as DEGRADED and
    # replaced that evening's row; why it was demoted is in the move's reason.
    assert [d[1] for d in days] == ["ACTIVE", "DEGRADED", "DEGRADED"]


def test_decline_and_recovery(desk: Desk) -> None:
    desk.go_live()
    desk.book(*([STOP] * 6))
    desk.evening(DAY)
    assert desk.state() == "DEGRADED"

    desk.book(*([WIN, STOP] * 7)[:14])
    assert desk.evening(DAY + dt.timedelta(days=1)) == []  # 14 of 15: not judged yet
    desk.book(*([STOP, WIN] * 8))  # 30 since the demotion, healthy
    alerts = desk.evening(DAY + dt.timedelta(days=2))
    assert [a.kind for a in alerts] == [AlertKind.RESTORED]
    assert desk.state() == "ACTIVE" and desk.runnable() == [S.ACTIVE]


_NO_RIGHT = psycopg.errors.InsufficientPrivilege
_NO_RIGHT_SAYS = "permission denied for table strategy_validation"


@pytest.mark.parametrize(
    ("sql", "refusal", "reason"),
    [
        ("UPDATE strategy_validation SET observed_sharpe = 0.01", _NO_RIGHT, _NO_RIGHT_SAYS),
        ("DELETE FROM strategy_validation", _NO_RIGHT, _NO_RIGHT_SAYS),
        # A newer, weaker run: append-only alone allowed it (QA-SEC-51).
        (
            "INSERT INTO strategy_validation (strategy_id, run_at, passed, checks, "
            "trial_count_at_run, observed_sharpe, win_rate, max_drawdown_r) "
            f"VALUES ('{SID}', now(), true, '{{}}', 1, 0.0001, 0.01, 1000)",
            psycopg.errors.CheckViolation,
            "recorded only while its strategy is VALIDATING",
        ),
    ],
    ids=["update", "delete", "insert"],
)
def test_the_services_login_cannot_lower_the_baseline(
    desk: Desk, sql: str, refusal: type[Exception], reason: str
) -> None:
    desk.go_live()
    with psycopg.connect(_plain(desk.dbs["svc"])) as svc:
        with pytest.raises(refusal, match=reason):
            svc.execute(sql)
    row = desk.conn.execute(
        "SELECT observed_sharpe, count(*) OVER () FROM strategy_validation WHERE strategy_id = %s",
        (SID,),
    ).fetchone()
    assert row is not None and row == (Decimal("0.3000"), 1)
