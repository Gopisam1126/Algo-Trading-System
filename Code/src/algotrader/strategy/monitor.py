"""The degradation monitor: each day, every strategy's figures, and the moves they earn (E12-S10).

``DegradationMonitor.run(as_of)`` walks every PAPER, ACTIVE and DEGRADED
strategy, one transaction each: it records the day's figures in
``strategy_performance`` (``vs_backtest_ratio`` among them - STRATEGY_ENGINE 8's
"key number"), and for a live strategy whose assessment
(:func:`algotrader.strategy.degradation.assess`) carries a verdict, asks the
lifecycle machine to make the move as ``monitor`` - and alerts on it.

## The design record

**The decision.** The monitor holds no authority of its own. It asks
:class:`~algotrader.strategy.lifecycle.LifecycleMachine` like any caller, and
the machine's gate asks :class:`MeasuredEvidence` - which reads the trades and
the validation again, itself - for the verdict. A monitor that handed the
machine its verdict would be a caller vouching for its own evidence, the
thing E12-S02's design record refused. ``monitor`` is not a person
(``Decision.NOT_PEOPLE``), so the gate grants it exactly the moves its verdict
supports: demote, retire a DEGRADED strategy, restore one - and no promotion.

**The alternatives rejected.** One transaction for the whole run: one
strategy's unreadable record would roll back every other strategy's move. A
move without its figures: the day's row is written in the same transaction as
the move it explains, so the record of "why" cannot be missing where the move
happened. Raising on the first failure: the next strategy's demotion would wait
a day for an unrelated fault; each failure is alerted and the walk goes on.

**The failure it prevents.** A decaying strategy kept at full size because
the check that would demote it never ran, ran on someone's say-so, or stopped
at another strategy's bad data; a demotion nobody hears about.

**What would make this wrong.** Running it before the day's trades are booked:
it judges the trades it can see. It belongs after the end-of-day verdict
(``execution.end_of_day``), which books the last fills; nothing schedules it
yet - the process entrypoints are E23-S08's. A missed day loses only that
day's figures: the assessment reads the whole record, so the next run judges
everything the missed one would have.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from typing import Any, Final, Protocol

from algotrader.common.config import StrategyDegradationConfig, StrategyPromotionConfig
from algotrader.common.enums import StrategyState
from algotrader.common.text import one_safe_line
from algotrader.strategy.degradation import (
    Assessment,
    Expectation,
    Record,
    Stats,
    Trade,
    assess,
    paper_evidence,
    split_by_state,
)
from algotrader.strategy.dsl import REGISTRY, PrimitiveRegistry
from algotrader.strategy.lifecycle import (
    Decision,
    DegradationEvidence,
    LifecycleError,
    LifecycleMachine,
    LifecycleStore,
    PaperEvidence,
    StoredEvidence,
    Transition,
    Verdict,
)

__all__ = [
    "MONITOR",
    "AlertKind",
    "AlertSink",
    "DegradationMonitor",
    "LoggingAlerts",
    "MeasuredEvidence",
    "MonitorAlert",
    "MonitorStore",
    "MonitorUnit",
    "Outcome",
    "PerformanceStore",
    "TradeSource",
]

logger = logging.getLogger(__name__)

S = StrategyState
#: Who the monitor's moves are made by. Not a person: the gate gives it only
#: what its verdict supports.
MONITOR: Final = "monitor"
#: The states it records figures for. SHADOW places no orders and has no trades.
WATCHED: Final = (S.PAPER, S.ACTIVE, S.DEGRADED)
_TARGET: Final = {
    Verdict.DEGRADED: S.DEGRADED,
    Verdict.RETIRE: S.RETIRED,
    Verdict.RECOVERED: S.ACTIVE,
}


class TradeSource(Protocol):
    """``execution.strategy_record.OrderBookTrades`` is the real one."""

    async def closed_trades(self, strategy_id: str) -> Sequence[Trade] | None:
        """Oldest first by close; None when a trade cannot be accounted for."""
        ...


class MonitorStore(LifecycleStore, Protocol):
    """``common.db.repositories.StrategyLifecycleRepository``."""

    async def state_history(self, strategy_id: str) -> list[dict[str, Any]]: ...


class PerformanceStore(Protocol):
    """``common.db.repositories.StrategyPerformanceRepository``."""

    async def strategies_in(self, states: Sequence[str]) -> list[str]: ...
    async def record(self, row: Mapping[str, Any]) -> None: ...


@dataclass(frozen=True)
class MonitorUnit:
    """What one transaction offers the monitor."""

    lifecycle: MonitorStore
    performance: PerformanceStore
    trades: TradeSource


class MeasuredEvidence(StoredEvidence):
    """The gauntlet's runs, plus the paper record and the degradation verdict,
    measured from the order book each time they are asked for."""

    def __init__(
        self, store: MonitorStore, trades: TradeSource, policy: StrategyDegradationConfig
    ) -> None:
        super().__init__(store)
        self._lifecycle = store
        self._trades = trades
        self._policy = policy

    async def record(self, strategy_id: str, state: StrategyState) -> Record | None:
        trades = await self._trades.closed_trades(strategy_id)
        if trades is None:
            return None
        history = await self._lifecycle.state_history(strategy_id)
        return split_by_state(trades, history, state)

    async def expectation(self, strategy_id: str) -> Expectation | None:
        row = await self._lifecycle.latest_validation(strategy_id)
        return None if row is None else Expectation.from_row(row)

    async def assessment(self, strategy_id: str) -> Assessment | None:
        """None unless the strategy is live (ACTIVE or DEGRADED)."""
        row = await self._lifecycle.strategy_by_id(strategy_id)
        if row is None:
            return None
        state = S(row["state"])
        if not state.places_live_orders:
            return None
        return assess(
            strategy_id,
            state,
            record=await self.record(strategy_id, state),
            expectation=await self.expectation(strategy_id),
            policy=self._policy,
        )

    async def paper(self, strategy_id: str) -> PaperEvidence | None:
        trades = await self._trades.closed_trades(strategy_id)
        if trades is None:
            return None
        history = await self._lifecycle.state_history(strategy_id)
        return paper_evidence(split_by_state(trades, history, S.PAPER).paper)

    async def degradation(self, strategy_id: str) -> DegradationEvidence | None:
        found = await self.assessment(strategy_id)
        if found is None or found.verdict is None:
            return None
        return DegradationEvidence(verdict=found.verdict, detail=found.detail)


class AlertKind(StrEnum):
    DEGRADED = "DEGRADED"
    RETIRED = "RETIRED"
    RESTORED = "RESTORED"
    #: A live strategy the monitor cannot judge - every day until fixed.
    CANNOT_JUDGE = "CANNOT_JUDGE"
    #: The machine refused the monitor's move (the record changed in between).
    REFUSED = "REFUSED"
    #: Reading or recording failed; the strategy was left where it was.
    FAILED = "FAILED"


_MOVED: Final = {S.DEGRADED: AlertKind.DEGRADED, S.RETIRED: AlertKind.RETIRED}


@dataclass(frozen=True)
class MonitorAlert:
    as_of: dt.date
    strategy_id: str
    kind: AlertKind
    detail: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "strategy_id", one_safe_line(self.strategy_id))
        object.__setattr__(self, "detail", one_safe_line(self.detail))


class AlertSink(Protocol):
    async def send(self, alert: MonitorAlert) -> None: ...


class LoggingAlerts:
    """The default sink: an ERROR line each. The notifier (E19) delivers them
    to the owner; until it exists, the log is where a demotion is seen."""

    async def send(self, alert: MonitorAlert) -> None:
        logger.error(
            "strategy monitor %s: %s %s: %s",
            alert.as_of.isoformat(),
            alert.strategy_id,
            alert.kind.value,
            alert.detail,
        )


@dataclass(frozen=True)
class Outcome:
    """What the run did with one strategy."""

    strategy_id: str
    state: StrategyState | None
    #: The day's figures as recorded; None when nothing could be recorded.
    figures: Mapping[str, Any] | None
    transition: Transition | None
    alert: MonitorAlert | None


def _fit(value: Decimal | None, digits: int, places: int) -> Decimal | None:
    """``value`` at the column's scale, or None if it would not fit - a figure
    the row cannot hold must not fail the row (and with it the move)."""
    if value is None:
        return None
    quantum = Decimal(1).scaleb(-places)
    q = value.quantize(quantum, rounding=ROUND_HALF_EVEN)
    return q if abs(q) < Decimal(10) ** (digits - places) else None


def figures(
    strategy_id: str, as_of: dt.date, state: StrategyState, stats: Stats, vs: Decimal | None
) -> dict[str, Any]:
    """A ``strategy_performance`` row (columns: Pnl 14,2; Pct6 6,3; Stat 8,4)."""
    return {
        "strategy_id": strategy_id,
        "as_of": as_of,
        "state": state.value,
        "trades": stats.trades,
        "wins": stats.wins,
        "realized_pnl": _fit(stats.net, 14, 2),
        "avg_r": _fit(stats.avg_r, 6, 3),
        "realized_sharpe": _fit(stats.sharpe, 8, 4),
        "vs_backtest_ratio": _fit(vs, 6, 3),
    }


class DegradationMonitor:
    """Runs once a trading day, after the books close."""

    def __init__(
        self,
        units: Callable[[], AbstractAsyncContextManager[MonitorUnit]],
        *,
        promotion: StrategyPromotionConfig,
        degradation: StrategyDegradationConfig,
        alerts: AlertSink | None = None,
        registry: PrimitiveRegistry = REGISTRY,
    ) -> None:
        self._units = units
        self._promotion = promotion
        self._policy = degradation
        self._alerts: AlertSink = alerts if alerts is not None else LoggingAlerts()
        self._registry = registry

    async def run(self, as_of: dt.date) -> tuple[Outcome, ...]:
        """Every watched strategy, each in its own transaction."""
        async with self._units() as unit:
            ids = await unit.performance.strategies_in([s.value for s in WATCHED])
        outcomes = []
        for sid in ids:
            try:
                outcome = await self._one(sid, as_of)
            except Exception as exc:  # one strategy's fault must not stop the rest
                logger.error("the monitor could not judge strategy %s", sid, exc_info=True)
                alert = MonitorAlert(
                    as_of, sid, AlertKind.FAILED, f"left where it was: {type(exc).__name__}"
                )
                outcome = Outcome(sid, None, None, None, alert)
            if outcome.alert is not None:
                await self._send(outcome.alert)
            outcomes.append(outcome)
        return tuple(outcomes)

    async def _send(self, alert: MonitorAlert) -> None:
        try:
            await self._alerts.send(alert)
        except Exception:
            # The move is committed; a sink that fails must not undo or hide it.
            logger.error(
                "alert sink failed: %s %s: %s",
                alert.strategy_id,
                alert.kind.value,
                alert.detail,
                exc_info=True,
            )

    async def _one(self, sid: str, as_of: dt.date) -> Outcome:
        async with self._units() as unit:
            evidence = MeasuredEvidence(unit.lifecycle, unit.trades, self._policy)
            row = await unit.lifecycle.strategy_by_id(sid)
            if row is None:
                return Outcome(sid, None, None, None, None)
            state = S(row["state"])
            if state is S.PAPER:
                record = await evidence.record(sid, state)
                stats = Stats.of(record.paper) if record is not None else None
                if stats is None:
                    return Outcome(sid, state, None, None, None)
                fig = figures(sid, as_of, state, stats, None)
                await unit.performance.record(fig)
                return Outcome(sid, state, fig, None, None)
            if not state.places_live_orders:
                return Outcome(sid, state, None, None, None)

            found = await evidence.assessment(sid)
            assert found is not None  # live, so assessed
            fig = figures(sid, as_of, state, found.judged, found.vs_backtest)
            await unit.performance.record(fig)
            if found.verdict is None:
                alert = (
                    MonitorAlert(as_of, sid, AlertKind.CANNOT_JUDGE, found.detail)
                    if found.gaps
                    else None
                )
                return Outcome(sid, state, fig, None, alert)

            machine = LifecycleMachine(
                unit.lifecycle, self._promotion, evidence=evidence, registry=self._registry
            )
            target = _TARGET[found.verdict]
            try:
                moved = await machine.move(
                    sid, target, decision=Decision(actor=MONITOR, reason=found.detail)
                )
            except LifecycleError as exc:
                return Outcome(
                    sid, state, fig, None, MonitorAlert(as_of, sid, AlertKind.REFUSED, str(exc))
                )
            kind = _MOVED.get(target, AlertKind.RESTORED)
            return Outcome(sid, state, fig, moved, MonitorAlert(as_of, sid, kind, found.detail))
