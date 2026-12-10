"""What ``python -m algotrader.execution`` runs: the service, built from config (E23-S08).

## The design record

**The decision.** One function, :func:`build_execution`, builds the execution
service from validated config and the process's environment. The objects are
the same in PAPER and LIVE; the one thing that differs, the client handed to
the trading adapter, is chosen once by
:func:`~algotrader.broker.paper.trading_client`, and the service checks every
collaborator's venue against the mode (audit NR-002). And every repository
call the service makes runs in a transaction of its own, COMMITTED when the
call returns - :class:`CommittedOrders`, :class:`CommittedPositions`,
:class:`CommittedReads`.

**The alternative rejected.** One session for the process, the way the E15
SIT harness composes the stack. Repositories never commit - their callers own
the transaction - and that session never would: the gateway's record of an
order (E15-S02, written BEFORE the broker is called) would still be
uncommitted when the order went out, so a crash after the send would roll the
record back, and the restart would find no SUBMITTING row to ask the broker
about: the duplicate that rule exists to prevent. A session per cycle is the
other option, and it holds a transaction open across broker calls, which
``common/db/engine.py`` forbids.

**The failure it prevents.** An order at the broker that the database never
recorded; a LIVE process that starts with no credentials or no broker session
and fails at its first order instead of at its start; a paper restart that
forgets what it held (:class:`PaperAccountFile`).

**What would make this wrong.** A caller that needs two repository calls to
land together. None does: the gateway's two writes are apart by design, with
the broker call between them, and reconciliation applies each order's state
on its own. One that does gets a unit of its own here, named.

## LIVE refuses today, and says why

LIVE needs the Kite credentials and the day's broker session. Config load
already refuses LIVE without a static IP, the broker's written answer on
algo tagging, and ``ALGOTRADER_CONFIRM_LIVE`` (``common/config.py``). The
session is the one nothing provides: the login (E02-S01) keeps the token in
the memory of whichever process completed it, and storing it for the services
is that story's remaining task. So LIVE refuses with every missing dependency
named, and :data:`SessionHandover` is the seam the token store plugs into.

## What is not here

The degradation monitor (E12-S10) runs once an evening and is scheduled by
the orchestrator, which is not built. The instrument cache is loaded once, at
start: the service is restarted each morning after the instrument sync (a
symbol listed mid-session refuses its tick and is not traded).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

import redis as sync_redis
import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from algotrader.broker.adapter import Venue, venue_of
from algotrader.broker.kite.auth import KiteAuthManager
from algotrader.broker.kite.session import build_client
from algotrader.broker.kite.trading import KiteTradingAdapter
from algotrader.broker.paper import PaperConfig, PaperKite, trading_client
from algotrader.broker.ratelimit import BrokerRateLimiter, RateLimitConfig
from algotrader.common.audit import AuditWriter
from algotrader.common.calendar import IST, MarketCalendar
from algotrader.common.config import AppConfig
from algotrader.common.db.engine import read_only, unit_of_work
from algotrader.common.db.repositories import (
    BarRepository,
    DailyStatusRepository,
    InstrumentRepository,
    OrderRepository,
    PositionRepository,
    StrategyRepository,
)
from algotrader.common.enums import Timeframe
from algotrader.common.health import HeartbeatHealth
from algotrader.common.metrics import get_metrics
from algotrader.common.secrets import SecretsProvider
from algotrader.execution.gateway import GatewayPolicy, OrderGateway
from algotrader.execution.halt import HaltController
from algotrader.execution.live_inputs import (
    BrokerMarginPerShare,
    DailyCloseCorrelations,
    LiveQuotePrice,
    LiveSessionFacts,
    PublishedATR,
    strategy_timeframes,
)
from algotrader.execution.positions import PositionManager, RedisMirror
from algotrader.execution.protective_stop import ProtectiveStop
from algotrader.execution.reconciliation import Reconciler
from algotrader.execution.service import ExecutionService, RedisSignalSource
from algotrader.execution.session_context import RepositoryContextStore
from algotrader.ingest.quotes import quote_reader
from algotrader.strategy.registry import StrategyRegistry

log = logging.getLogger(__name__)

__all__ = [
    "KITE_CREDENTIALS",
    "SESSION_STORY",
    "CommittedOrders",
    "CommittedPositions",
    "CommittedReads",
    "ExecutionProcess",
    "LiveRefusedError",
    "PaperAccountError",
    "PaperAccountFile",
    "SessionHandover",
    "StartRefusedError",
    "build_execution",
]

#: What a LIVE process reads from the secrets provider, by name. Only
#: execution-svc is given these (ops/docker-compose.yml, audit SEC-001).
KITE_CREDENTIALS: Final = ("KITE_API_KEY", "KITE_API_SECRET", "KITE_USER_ID")
#: The story that stores the day's broker token where a service can read it.
SESSION_STORY: Final = "E02-S01"

#: Adopts the day's access token into ``auth`` (``KiteAuthManager.adopt_token``)
#: and returns True, or returns False when there is none. Nothing in production
#: provides one yet (:data:`SESSION_STORY`); a test hands one over.
SessionHandover = Callable[[KiteAuthManager], bool]


class StartRefusedError(RuntimeError):
    """A dependency the service needs to run safely is missing.

    ``__main__`` turns it into a refusal naming each reason (exit 78), not a
    wiring failure (exit 70): nothing is broken, something is not there yet.
    """

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = tuple(reasons)
        super().__init__("; ".join(self.reasons))


class LiveRefusedError(StartRefusedError):
    """LIVE was asked for and a dependency it needs to trade safely is missing."""


class PaperAccountError(StartRefusedError):
    """The persisted paper account cannot be read; nothing is assumed."""

    def __init__(self, reason: str) -> None:
        super().__init__([reason])


# ---------------------------------------------------------------------------
# One committed transaction per repository call
# ---------------------------------------------------------------------------


class _Units:
    """Sessions for the adapters: one per call, each with the shared cache."""

    def __init__(
        self, factory: async_sessionmaker[AsyncSession], instruments: InstrumentRepository
    ) -> None:
        self._factory = factory
        self.instruments = instruments

    @asynccontextmanager
    async def write(self) -> AsyncIterator[tuple[AsyncSession, InstrumentRepository]]:
        """Committed when the block ends, rolled back if it raises."""
        async with unit_of_work(self._factory) as session:
            yield session, self.instruments.with_session(session)

    @asynccontextmanager
    async def read(self) -> AsyncIterator[tuple[AsyncSession, InstrumentRepository]]:
        """Rolled back, always: a read holds no snapshot past its call."""
        async with read_only(self._factory) as session:
            yield session, self.instruments.with_session(session)


class CommittedOrders:
    """The orders table for the gateway, the reconciler and the service.

    ``insert_submitting`` is committed before it returns, so the record of an
    order exists before the broker is asked to place it (E15-S02).
    """

    def __init__(self, units: _Units) -> None:
        self._units = units

    async def insert_submitting(self, order: dict[str, Any]) -> int:
        async with self._units.write() as (session, instruments):
            return await OrderRepository(session, instruments).insert_submitting(order)

    async def attach_broker_id(self, client_order_id: str, broker_order_id: str) -> None:
        async with self._units.write() as (session, instruments):
            await OrderRepository(session, instruments).attach_broker_id(
                client_order_id, broker_order_id
            )

    async def mark_rejected(self, client_order_id: str, *, reason: str | None) -> None:
        async with self._units.write() as (session, instruments):
            await OrderRepository(session, instruments).mark_rejected(
                client_order_id, reason=reason
            )

    async def apply_broker_state(
        self,
        client_order_id: str,
        *,
        status: str,
        filled_quantity: int,
        average_price: Decimal | None,
        broker_order_id: str | None,
    ) -> None:
        async with self._units.write() as (session, instruments):
            await OrderRepository(session, instruments).apply_broker_state(
                client_order_id,
                status=status,
                filled_quantity=filled_quantity,
                average_price=average_price,
                broker_order_id=broker_order_id,
            )

    async def find_by_client_order_id(self, client_order_id: str) -> dict[str, Any] | None:
        async with self._units.read() as (session, instruments):
            return await OrderRepository(session, instruments).find_by_client_order_id(
                client_order_id
            )

    async def orders_placed_since(self, since: dt.datetime) -> list[dict[str, Any]]:
        async with self._units.read() as (session, instruments):
            return await OrderRepository(session, instruments).orders_placed_since(since)


class CommittedPositions:
    """The positions table for the position manager and the risk context."""

    def __init__(self, units: _Units) -> None:
        self._units = units

    async def open_position(self, position: dict[str, Any]) -> int:
        async with self._units.write() as (session, instruments):
            return await PositionRepository(session, instruments).open_position(position)

    async def close_position(
        self,
        position_id: int,
        *,
        exit_price: Decimal,
        exit_reason: str,
        realized_pnl: Decimal,
        closed_at: dt.datetime | None = None,
        max_favourable_excursion: Decimal | None = None,
        max_adverse_excursion: Decimal | None = None,
    ) -> None:
        async with self._units.write() as (session, instruments):
            await PositionRepository(session, instruments).close_position(
                position_id,
                exit_price=exit_price,
                exit_reason=exit_reason,
                realized_pnl=realized_pnl,
                closed_at=closed_at,
                max_favourable_excursion=max_favourable_excursion,
                max_adverse_excursion=max_adverse_excursion,
            )

    async def open_positions(self) -> list[dict[str, Any]]:
        async with self._units.read() as (session, instruments):
            return await PositionRepository(session, instruments).open_positions()

    async def occupied_slots(self) -> set[int]:
        async with self._units.read() as (session, instruments):
            return await PositionRepository(session, instruments).occupied_slots()

    async def closed_since(self, since: dt.datetime) -> list[dict[str, Any]]:
        async with self._units.read() as (session, instruments):
            return await PositionRepository(session, instruments).closed_since(since)


class CommittedReads:
    """The reference reads: instruments, the day's flags, strategies, daily bars."""

    def __init__(self, units: _Units) -> None:
        self._units = units

    async def profile(self, symbol: str) -> dict[str, Any] | None:
        async with self._units.read() as (_session, instruments):
            return await instruments.profile(symbol)

    async def for_symbol(self, symbol: str, trade_date: dt.date) -> dict[str, Any] | None:
        async with self._units.read() as (session, instruments):
            return await DailyStatusRepository(session, instruments).for_symbol(symbol, trade_date)

    async def strategy_by_id(self, strategy_id: str) -> dict[str, Any] | None:
        async with self._units.read() as (session, _instruments):
            return await StrategyRepository(session).strategy_by_id(strategy_id)

    async def warm_up_batch(
        self, symbols: Sequence[str], timeframe: Timeframe, bars_each: int
    ) -> dict[str, list[dict[str, Any]]]:
        async with self._units.read() as (session, instruments):
            return await BarRepository(session, instruments).warm_up_batch(
                symbols, timeframe, bars_each
            )


# ---------------------------------------------------------------------------
# The paper account on disk
# ---------------------------------------------------------------------------


class PaperAccountFile:
    """The paper account, persisted so a restart keeps what it held (E15-S10).

    Without it a restart mid-session reads every open position as not held at
    the paper broker and halts - safe, and the end of that day's paper record.
    The file holds ONE trading day: Kite's order book is a day's, so another
    day's file starts a fresh account. Written whole and atomically (a
    temporary file, flushed, then renamed over the old one), so a crash leaves
    the old account or the new, never half of one.
    """

    def __init__(self, path: Path, *, trade_date: dt.date) -> None:
        self._path = path
        self._trade_date = trade_date.isoformat()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> dict[str, Any] | None:
        """Today's account, ``None`` for a fresh one; raises if unreadable.

        An unreadable file is refused, not replaced: starting fresh over it
        would discard a record nobody chose to discard.
        """
        if not self._path.exists():
            return None
        try:
            stored = json.loads(self._path.read_text(encoding="utf-8"))
            day, account = stored["trade_date"], stored["account"]
            if not isinstance(day, str) or not isinstance(account, dict):
                raise TypeError("trade_date or account has the wrong shape")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise PaperAccountError(
                f"the paper account at {self._path} is unreadable ({type(exc).__name__}); "
                f"move it aside to start a fresh account"
            ) from None
        if day != self._trade_date:
            log.info("the paper account on disk is %s's; today starts a fresh one", day)
            return None
        return account

    def save(self, account: Mapping[str, Any]) -> None:
        """``PaperKite``'s ``on_change``: called inside its lock, so in order.

        A failed write is logged and swallowed: the order it records has
        happened in the simulation either way, and a restart that finds an
        older account halts on what it no longer holds - the safe direction.
        """
        tmp = self._path.with_suffix(".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump({"trade_date": self._trade_date, "account": account}, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except OSError:
            log.exception("could not persist the paper account to %s", self._path)


# ---------------------------------------------------------------------------
# The clients
# ---------------------------------------------------------------------------


def _live_client(
    config: AppConfig, secrets: SecretsProvider, handover: SessionHandover | None
) -> tuple[Any, KiteAuthManager]:
    """The Kite client for LIVE, or every reason it cannot be built."""
    reasons: list[str] = []
    found = {name: secrets.get_optional(name) for name in KITE_CREDENTIALS}
    missing = [name for name, value in found.items() if not value]
    if missing:
        reasons.append(f"no Kite credential in {', '.join(missing)}")
    auth: KiteAuthManager | None = None
    key, secret, user = (found[name] for name in KITE_CREDENTIALS)
    if key and secret and user:
        reauth = config.broker.auth.daily_reauth_time
        auth = KiteAuthManager(
            api_key=key.reveal(),  # the app identifier, not a credential
            api_secret=secret,
            client_id=user.reveal(),
            reauth_hour=reauth.hour,
            reauth_minute=reauth.minute,
        )
    if handover is None:
        reasons.append(
            "no broker session can reach this process: the day's token is held only "
            f"by the process that logged in, and storing it for the services is {SESSION_STORY}"
        )
    elif auth is not None and not (handover(auth) and auth.is_valid()):
        reasons.append("there is no valid broker session for today; log in first")
    if reasons or auth is None:
        raise LiveRefusedError(reasons)
    return build_client(auth), auth


@dataclass(frozen=True)
class ExecutionProcess:
    """The built service and what it consumes - what ``__main__`` runs."""

    service: ExecutionService
    source: RedisSignalSource
    #: The book the service trades over - for the operator's view and tests.
    manager: PositionManager
    audit: AuditWriter
    venue: Venue
    #: The paper account's file, or ``None`` in LIVE.
    paper_account: PaperAccountFile | None


async def build_execution(
    config: AppConfig,
    *,
    factory: async_sessionmaker[AsyncSession],
    redis: aioredis.Redis,
    quotes: sync_redis.Redis,
    calendar: MarketCalendar,
    secrets: SecretsProvider,
    data_dir: Path,
    clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    session_handover: SessionHandover | None = None,
    reconcile_interval_seconds: float = 30.0,
) -> ExecutionProcess:
    """The execution service over ``config``, its stores and its broker.

    ``quotes`` is the SYNCHRONOUS client the paper broker reads quotes
    through (it runs in the adapter's worker threads, E15-S10). ``data_dir``
    is the process's one writable directory: the audit buffer and the paper
    account live there. Raises :class:`LiveRefusedError` when LIVE is asked
    for and cannot be built, and :class:`PaperAccountError` when the paper
    account cannot be read. ``reconcile_interval_seconds`` is the service's
    (LOW_LEVEL_ARCHITECTURE.md §9.1's thirty seconds); a test shortens it.
    """
    instruments = await _instrument_cache(factory)
    timeframes = await _strategy_timeframes(factory)
    units = _Units(factory, instruments)
    orders = CommittedOrders(units)
    positions = CommittedPositions(units)
    reads = CommittedReads(units)

    paper_file = PaperAccountFile(
        data_dir / "paper" / "account.json", trade_date=clock().astimezone(IST).date()
    )
    built: dict[str, Any] = {}

    def paper() -> PaperKite:
        client = PaperKite(
            quotes=quote_reader(quotes),
            clock=clock,
            tick_size=instruments.tick_size,
            config=PaperConfig(opening_cash=config.risk.capital),
            on_change=paper_file.save,
        )
        state = paper_file.load()
        if state is not None:
            try:
                client.restore(state)
            except (KeyError, ValueError, TypeError) as exc:
                raise PaperAccountError(
                    f"the paper account at {paper_file.path} does not restore "
                    f"({type(exc).__name__}); move it aside to start a fresh account"
                ) from None
        return client

    def live() -> Any:
        client, built["auth"] = _live_client(config, secrets, session_handover)
        return client

    client = trading_client(config.system.mode, live=live, paper=paper)
    venue = venue_of(client)
    adapter = KiteTradingAdapter(
        limiter=BrokerRateLimiter(redis, RateLimitConfig.from_execution(config.execution)),
        auth=built.get("auth"),
        client=client,
        algo_id=config.broker.algo_id,
        tick_size_for=instruments.tick_size,
    )
    metrics = get_metrics()
    gateway = OrderGateway(adapter, policy=GatewayPolicy.from_config(config), store=orders)
    halts = HaltController(redis)
    protector = ProtectiveStop(gateway, halter=halts, metrics=metrics)
    manager = PositionManager(
        protector=protector,
        store=positions,
        mirror=RedisMirror(redis),
        calendar=calendar,
        exit_buffer_minutes=config.risk.exit_buffer_minutes,
        metrics=metrics,
    )
    audit = AuditWriter(factory, buffer_dir=data_dir / "audit_buffer")
    reconciler = Reconciler(
        broker=adapter,
        ledger=orders,
        manager=manager,
        protector=protector,
        halter=halts,
        canceller=gateway,
        audit=audit.write,
        metrics=metrics,
    )
    facts = LiveSessionFacts(
        health=HeartbeatHealth(redis),
        atr=_atr_source(redis, timeframes),
        margin=BrokerMarginPerShare(adapter),
        correlations=DailyCloseCorrelations(reads, calendar=calendar),
        prices=LiveQuotePrice(redis),
    )
    service = ExecutionService(
        config=config,
        calendar=calendar,
        gateway=gateway,
        manager=manager,
        reconciler=reconciler,
        protector=protector,
        broker=adapter,
        halts=halts,
        margins=adapter,
        store=RepositoryContextStore(
            positions=positions,
            instruments=reads,
            daily_status=reads,
            strategies=reads,
            orders=orders,
        ),
        orders=orders,
        redis=redis,
        facts=facts,
        clock=clock,
        audit=audit.write,
        reconcile_interval_seconds=reconcile_interval_seconds,
    )
    return ExecutionProcess(
        service=service,
        source=RedisSignalSource(redis),
        manager=manager,
        audit=audit,
        venue=venue,
        paper_account=None if venue is Venue.LIVE else paper_file,
    )


async def _instrument_cache(factory: async_sessionmaker[AsyncSession]) -> InstrumentRepository:
    """The instrument master, loaded once; refused when it is empty.

    An empty master would refuse every tick, so every order - including the
    exits of positions a restart restores. Refusing to start says so first.
    """
    async with read_only(factory) as session:
        instruments = InstrumentRepository(session)
        if await instruments.refresh_cache() == 0:
            raise StartRefusedError(
                ["the instrument master is empty: run the instrument sync before execution"]
            )
    return instruments


async def _strategy_timeframes(factory: async_sessionmaker[AsyncSession]) -> dict[str, Timeframe]:
    """Every registered strategy's timeframe, whose ATR sizes its signals.

    Every VERIFIED record, not only the runnable ones: a strategy promoted
    while this process runs still has its timeframe. One the registry refuses
    has none, and its signals are refused for want of an ATR.
    """
    async with read_only(factory) as session:
        loaded = await StrategyRegistry(StrategyRepository(session)).load()
    for strategy_id, reason in sorted(loaded.rejected.items()):
        log.error("strategy %s is not loaded: %s", strategy_id, reason)
    return strategy_timeframes(record.document for record in loaded.records.values())


class _NoStrategies:
    """The ATR when no strategy is registered: unknown, for every signal."""

    async def atr(self, symbol: str, *, strategy_id: str, now: dt.datetime) -> Decimal | None:
        return None


def _atr_source(redis: aioredis.Redis, timeframes: Mapping[str, Timeframe]) -> Any:
    if not timeframes:
        log.error("no strategy is registered; every signal will be refused for want of an ATR")
        return _NoStrategies()
    return PublishedATR(redis, timeframes=timeframes)
