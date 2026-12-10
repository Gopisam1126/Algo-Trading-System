"""A strategy's closed trades, as the order book accounts for them (E12-S10).

The degradation monitor (``strategy.monitor``) judges a strategy on its trades
in R. This module is where those trades come from, and the one place the
monitor's inputs meet the database and the order path - so ``strategy/``
imports neither.

## The design record

**The decision.** A strategy's trade is one of its CLOSED ``positions`` rows
(the row carries ``strategy_id``, the entry, the stop it was opened with and
the quantity), valued by the round trip of that row's orders - the same
:func:`~algotrader.execution.day_ledger.round_trips` the daily loss limit and
the day report count in, net of the same charges, and divided by the same
initial risk (:func:`~algotrader.execution.day_stats.r_multiple`). One
definition of what a trade made, so the monitor, the loss limit and the day
report cannot disagree about it.

**The alternatives rejected.** ``positions.realized_pnl``: gross, before every
rupee of charges - a strategy that loses its edge to costs would read as
sound. A per-strategy column on ``orders``: a second record of attribution
that could drift from the position's; the position already says.

**The failure it prevents.** A strategy judged on numbers that are not what
it did to the account; a trade quietly left out of the judgement.

**What would make this wrong.** A fill exited before it was booked has no
positions row and so no strategy: it is in the day's loss figure (RSK-004)
and the day report's unbooked list, and not in any strategy's record. That
is an execution fault reconciliation halts on, not a strategy's result. A
closed row its orders do NOT flatten - a hand edit, an exit outside this
system - makes the whole record unknown, and the monitor cannot judge.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from algotrader.common.db.engine import unit_of_work
from algotrader.common.db.repositories import (
    InstrumentRepository,
    OrderRepository,
    PositionRepository,
    StrategyLifecycleRepository,
    StrategyPerformanceRepository,
)
from algotrader.execution.day_ledger import round_trips
from algotrader.execution.day_stats import r_multiple
from algotrader.strategy.degradation import Trade
from algotrader.strategy.monitor import MonitorUnit

__all__ = ["OrderBookTrades", "database_units", "strategy_trades"]


def strategy_trades(
    positions: Iterable[Mapping[str, Any]], orders: Iterable[Mapping[str, Any]]
) -> tuple[Trade, ...] | None:
    """Each closed position as a trade, oldest close first.

    None - never a shorter list - when one cannot be accounted for: a fill
    with no price, a row whose orders do not flatten it, a row with no risk.
    A record with a trade missing is a record that judges the strategy on
    the trades that are left.
    """
    trips = round_trips(orders)
    if trips is None:
        return None
    by_id = {str(t.correlation_id): t for t in trips}
    out = []
    rows = sorted(positions, key=lambda r: (r["closed_at"], r["position_id"]))
    for row in rows:
        trip = by_id.get(str(row["correlation_id"]))
        if trip is None or trip.open_qty != 0:
            return None
        net = trip.cash - trip.charges
        r = r_multiple(net, row)
        if r is None:
            return None
        out.append(
            Trade(
                position_id=int(row["position_id"]),
                opened_at=row["opened_at"],
                closed_at=row["closed_at"],
                net=net,
                net_r=r,
            )
        )
    return tuple(out)


class _Positions(Protocol):
    async def closed_for_strategy(self, strategy_id: str) -> list[dict[str, Any]]: ...


class _Orders(Protocol):
    async def orders_for_correlations(self, ids: Sequence[Any]) -> list[dict[str, Any]]: ...


class OrderBookTrades:
    """``strategy.monitor.TradeSource`` over the positions and orders tables."""

    def __init__(self, positions: _Positions, orders: _Orders) -> None:
        self._positions = positions
        self._orders = orders

    async def closed_trades(self, strategy_id: str) -> tuple[Trade, ...] | None:
        rows = await self._positions.closed_for_strategy(strategy_id)
        if not rows:
            return ()
        orders = await self._orders.orders_for_correlations([r["correlation_id"] for r in rows])
        return strategy_trades(rows, orders)


def database_units(factory: async_sessionmaker[AsyncSession]) -> Any:
    """The monitor's units: one transaction each, committed when the unit ends."""

    @asynccontextmanager
    async def unit() -> AsyncIterator[MonitorUnit]:
        async with unit_of_work(factory) as session:
            instruments = InstrumentRepository(session)
            yield MonitorUnit(
                lifecycle=StrategyLifecycleRepository(session),
                performance=StrategyPerformanceRepository(session),
                trades=OrderBookTrades(
                    PositionRepository(session, instruments), OrderRepository(session, instruments)
                ),
            )

    return unit
