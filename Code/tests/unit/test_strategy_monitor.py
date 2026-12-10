"""E12-S10: the degradation monitor - the moves it makes, the ones it cannot, and its alerts.

Run against an in-memory world: one real strategy row (``row_for``, so the
machine's ``verify_row`` passes), its history, its validation run, its trades
and the figures written - with a unit that commits on success and restores
the world on an exception, as ``unit_of_work`` does.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.common.config import StrategyDegradationConfig, StrategyPromotionConfig
from algotrader.common.enums import StrategyState
from algotrader.common.roles import APPROVER_ROLE
from algotrader.strategy.degradation import Stats, Trade
from algotrader.strategy.dsl import load_strategy_yaml
from algotrader.strategy.lifecycle import Decision, GateRefusedError, LifecycleMachine
from algotrader.strategy.monitor import (
    MONITOR,
    AlertKind,
    DegradationMonitor,
    MeasuredEvidence,
    MonitorAlert,
    MonitorUnit,
    figures,
)
from algotrader.strategy.registry import row_for

S = StrategyState
CODE = Path(__file__).resolve().parents[2]
DOC = load_strategy_yaml((CODE / "config" / "strategies" / "orb_classic.yaml").read_text("utf-8"))
SID = DOC.id
T0 = dt.datetime(2026, 11, 2, 4, 0, tzinfo=dt.UTC)
DAY = dt.date(2026, 12, 10)
VALIDATION = {
    "id": 7,
    "passed": True,
    "run_at": T0,
    "observed_sharpe": Decimal("0.30"),
    "win_rate": Decimal("0.55"),
    "max_drawdown_r": Decimal("8"),
}
APPROVAL = {
    "dsl_hash": DOC.content_hash(),
    "approved_by": "the owner",
    "approved_at": T0,
    "approved_as": APPROVER_ROLE,
    "approved_login": "gopi",
}
ALLOWED = {(S.ACTIVE, S.DEGRADED), (S.DEGRADED, S.RETIRED), (S.DEGRADED, S.ACTIVE)}


def trades(*rs: float | str, start: dt.datetime, first_id: int = 1) -> list[Trade]:
    out = []
    for i, r in enumerate(rs):
        opened = start + dt.timedelta(days=i, hours=1)
        value = Decimal(str(r))
        out.append(Trade(first_id + i, opened, opened + dt.timedelta(hours=1), value * 1000, value))
    return out


def healthy(n: int, start: dt.datetime, first_id: int = 1) -> list[Trade]:
    return trades(*([1.5, -1] * n)[:n], start=start, first_id=first_id)  # type: ignore[arg-type]


class World:
    """One strategy, as every store the monitor reads sees it."""

    def __init__(self, state: StrategyState, *, since: dt.datetime = T0) -> None:
        self.row: dict[str, Any] = {
            **row_for(DOC, now=T0),
            "state": state.value,
            "approval": APPROVAL,
        }
        self.history: list[dict[str, Any]] = [{"to_state": state.value, "changed_at": since}]
        self.validation: dict[str, Any] | None = dict(VALIDATION)
        self.trades: list[Trade] | None = []
        self.after_first_read: list[Trade] | None = None
        self.figures: list[dict[str, Any]] = []
        self.moves: list[tuple[str, str, str]] = []
        self.commits = 0
        self.reads = 0
        self.broken: set[str] = set()
        self.extra_ids: list[str] = []

    # -- the lifecycle store --------------------------------------------------
    async def strategy_by_id(self, strategy_id: str) -> dict[str, Any] | None:
        if strategy_id in self.broken:
            raise RuntimeError("the row could not be read")
        return dict(self.row) if strategy_id == SID else None

    async def change_state(
        self, strategy_id: str, *, from_state: str, to_state: str, reason: str
    ) -> bool:
        if self.row["state"] != from_state:
            return False
        self.row["state"] = to_state
        self.moves.append((from_state, to_state, reason))
        self.history.append({"to_state": to_state, "changed_at": T0 + dt.timedelta(days=400)})
        return True

    async def latest_validation(self, strategy_id: str) -> dict[str, Any] | None:
        return self.validation

    async def state_history(self, strategy_id: str) -> list[dict[str, Any]]:
        return list(self.history)

    # -- the performance store ------------------------------------------------
    async def strategies_in(self, states: Any) -> list[str]:
        mine = [SID] if self.row["state"] in states else []
        return self.extra_ids + mine

    async def record(self, row: Any) -> None:
        self.figures.append(dict(row))

    # -- the trade source -----------------------------------------------------
    async def closed_trades(self, strategy_id: str) -> list[Trade] | None:
        self.reads += 1
        if self.reads > 1 and self.after_first_read is not None:
            return list(self.after_first_read)
        return None if self.trades is None else list(self.trades)

    # -- the unit ---------------------------------------------------------------
    def units(self) -> Any:
        @asynccontextmanager
        async def unit() -> AsyncIterator[MonitorUnit]:
            saved = copy.deepcopy((self.row, self.history, self.figures, self.moves))
            try:
                yield MonitorUnit(lifecycle=self, performance=self, trades=self)
            except BaseException:
                self.row, self.history, self.figures, self.moves = saved
                raise
            self.commits += 1

        return unit


class Alerts:
    def __init__(self, world: World | None = None, *, fail: bool = False) -> None:
        self.sent: list[MonitorAlert] = []
        self.commits_seen: list[int] = []
        self.world = world
        self.fail = fail

    async def send(self, alert: MonitorAlert) -> None:
        if self.world is not None:
            self.commits_seen.append(self.world.commits)
        if self.fail:
            raise ConnectionError("the notifier is down")
        self.sent.append(alert)


def run(world: World, alerts: Alerts | None = None) -> Any:
    monitor = DegradationMonitor(
        world.units(),
        promotion=StrategyPromotionConfig(),
        degradation=StrategyDegradationConfig(),
        alerts=alerts if alerts is not None else Alerts(),
    )
    return asyncio.run(monitor.run(DAY))


class TestTheMovesItMakes:
    def test_a_losing_streak_demotes_an_active_strategy(self) -> None:
        world = World(S.ACTIVE)
        world.trades = trades(2, -1, -1, -1, -1, -1, -1, start=T0)
        alerts = Alerts(world)
        (outcome,) = run(world, alerts)
        assert world.row["state"] == "DEGRADED"
        ((frm, to, reason),) = world.moves
        assert (frm, to) == ("ACTIVE", "DEGRADED")
        assert reason.startswith("monitor: ") and "consecutive_losses" in reason
        assert [a.kind for a in alerts.sent] == [AlertKind.DEGRADED]
        assert outcome.transition is not None and outcome.transition.to_state is S.DEGRADED

    def test_the_alert_goes_out_after_the_move_is_committed(self) -> None:
        world = World(S.ACTIVE)
        world.trades = trades(*([-1] * 6), start=T0)
        alerts = Alerts(world)
        run(world, alerts)
        # One unit to list the strategies, one for the strategy: both committed.
        assert alerts.commits_seen == [2]

    def test_the_days_figures_are_written_with_the_move(self) -> None:
        world = World(S.ACTIVE)
        world.trades = trades(*([-1] * 6), start=T0)
        run(world)
        (row,) = world.figures
        assert row["strategy_id"] == SID and row["as_of"] == DAY and row["state"] == "ACTIVE"
        assert (row["trades"], row["wins"]) == (6, 0)
        assert row["realized_pnl"] == Decimal("-6000.00") and row["avg_r"] == Decimal("-1.000")

    def test_still_decaying_on_probation_a_degraded_strategy_is_retired(self) -> None:
        world = World(S.DEGRADED)
        world.trades = trades(*([1.1, -1] * 8)[:15], start=T0)
        alerts = Alerts()
        run(world, alerts)
        assert world.row["state"] == "RETIRED"
        assert [a.kind for a in alerts.sent] == [AlertKind.RETIRED]
        assert "sharpe_below_validation" in world.moves[0][2]

    def test_a_clean_window_on_probation_restores_it(self) -> None:
        world = World(S.DEGRADED)
        world.trades = healthy(30, start=T0)
        alerts = Alerts()
        run(world, alerts)
        assert world.row["state"] == "ACTIVE"
        assert [a.kind for a in alerts.sent] == [AlertKind.RESTORED]

    def test_a_healthy_strategy_is_left_alone_and_its_ratio_recorded(self) -> None:
        world = World(S.ACTIVE)
        world.trades = healthy(30, start=T0)
        alerts = Alerts()
        run(world, alerts)
        assert world.moves == [] and alerts.sent == []
        (row,) = world.figures
        assert row["vs_backtest_ratio"] is not None and row["vs_backtest_ratio"] > Decimal("0.5")

    def test_an_unaccountable_trade_demotes_and_says_so(self) -> None:
        world = World(S.ACTIVE)
        world.trades = None
        alerts = Alerts()
        run(world, alerts)
        assert world.row["state"] == "DEGRADED"
        assert "cannot account for" in alerts.sent[0].detail


class TestTheMovesItCannotMake:
    """AC: demotion is automatic; promotion never is."""

    @pytest.mark.parametrize("state", list(S))
    @pytest.mark.parametrize("record", ["healthy", "losing", "unknown"])
    def test_whatever_the_state_and_the_record_only_the_three_moves(
        self, state: StrategyState, record: str
    ) -> None:
        world = World(state)
        world.trades = {
            "healthy": healthy(40, start=T0),
            "losing": trades(*([-1] * 20), start=T0),
            "unknown": None,
        }[record]
        run(world)
        for frm, to, _ in world.moves:
            assert (S(frm), S(to)) in ALLOWED

    def test_a_paper_strategy_with_a_fine_record_is_recorded_not_promoted(self) -> None:
        world = World(S.PAPER)
        world.trades = trades(*([1] * 40), start=T0)
        run(world)
        assert world.row["state"] == "PAPER" and world.moves == []
        assert world.figures[0]["state"] == "PAPER" and world.figures[0]["trades"] == 40

    @pytest.mark.parametrize(
        "state", [S.DRAFT, S.VALIDATING, S.SHADOW, S.AWAITING_APPROVAL, S.QUARANTINED, S.RETIRED]
    )
    def test_the_states_it_does_not_watch_get_nothing(self, state: StrategyState) -> None:
        world = World(state)
        world.trades = trades(*([-1] * 10), start=T0)
        assert run(world) == ()
        assert world.figures == [] and world.moves == []

    def test_monitor_is_not_a_person(self) -> None:
        assert not Decision(MONITOR, "x").is_person

    def test_the_gate_reads_the_evidence_again_and_refuses_a_stale_verdict(self) -> None:
        """The monitor's verdict is not the machine's evidence: between the two
        reads the record changed, the gate sees a healthy strategy, and nothing
        moves - but the day's figures are kept."""
        world = World(S.ACTIVE)
        world.trades = trades(*([-1] * 6), start=T0)
        world.after_first_read = healthy(30, start=T0)
        alerts = Alerts()
        run(world, alerts)
        assert world.row["state"] == "ACTIVE" and world.moves == []
        assert [a.kind for a in alerts.sent] == [AlertKind.REFUSED]
        assert "needs the degradation monitor's DEGRADED verdict" in alerts.sent[0].detail
        assert len(world.figures) == 1


class TestWhatItSaysWhenItCannotJudge:
    def test_a_degraded_strategy_with_no_baseline_is_named_every_day(self) -> None:
        world = World(S.DEGRADED)
        world.validation = {**VALIDATION, "win_rate": None}
        world.trades = healthy(30, start=T0)
        alerts = Alerts()
        run(world, alerts)
        assert world.row["state"] == "DEGRADED"
        assert [a.kind for a in alerts.sent] == [AlertKind.CANNOT_JUDGE]
        assert "records no win rate" in alerts.sent[0].detail

    def test_an_active_strategy_with_no_validation_run_is_demoted(self) -> None:
        world = World(S.ACTIVE)
        world.validation = None
        world.trades = healthy(30, start=T0)
        alerts = Alerts()
        run(world, alerts)
        assert world.row["state"] == "DEGRADED"
        assert "no validation run" in alerts.sent[0].detail


class TestFaults:
    def test_one_strategys_fault_does_not_stop_the_rest(self) -> None:
        world = World(S.ACTIVE)
        world.trades = trades(*([-1] * 6), start=T0)
        world.extra_ids = ["boom"]
        world.broken = {"boom"}
        alerts = Alerts()
        outcomes = run(world, alerts)
        assert [o.strategy_id for o in outcomes] == ["boom", SID]
        assert [a.kind for a in alerts.sent] == [AlertKind.FAILED, AlertKind.DEGRADED]
        assert world.row["state"] == "DEGRADED"

    def test_a_failed_read_writes_nothing(self) -> None:
        world = World(S.ACTIVE)
        world.trades = trades(*([-1] * 6), start=T0)

        async def broken(strategy_id: str) -> Any:
            raise OSError("the database went away")

        world.closed_trades = broken  # type: ignore[method-assign]
        alerts = Alerts()
        run(world, alerts)
        assert world.figures == [] and world.moves == [] and world.row["state"] == "ACTIVE"
        assert alerts.sent[0].kind is AlertKind.FAILED and "OSError" in alerts.sent[0].detail

    def test_a_failing_alert_sink_does_not_undo_the_move(self) -> None:
        world = World(S.ACTIVE)
        world.trades = trades(*([-1] * 6), start=T0)
        run(world, Alerts(fail=True))
        assert world.row["state"] == "DEGRADED"

    def test_an_alert_is_one_safe_line(self) -> None:
        a = MonitorAlert(DAY, "x\ny", AlertKind.FAILED, "line one\nCRITICAL forged")
        assert "\n" not in a.strategy_id and "\n" not in a.detail


class TestTheFigures:
    def test_a_figure_the_column_cannot_hold_is_left_empty_not_fatal(self) -> None:
        stats = Stats.of(trades(*(["1.00"] * 29 + ["1.01"]), start=T0))
        assert stats.sharpe is not None and stats.sharpe > 500
        huge = figures(SID, DAY, S.ACTIVE, stats, Decimal("123456"))
        assert huge["vs_backtest_ratio"] is None  # Numeric(6,3)
        assert huge["realized_sharpe"] == stats.sharpe  # Numeric(8,4) holds it

    def test_they_are_at_the_columns_scale(self) -> None:
        row = figures(SID, DAY, S.ACTIVE, Stats.of(trades(1, -1, 2, start=T0)), Decimal("0.12345"))
        assert row["vs_backtest_ratio"] == Decimal("0.123")
        assert row["realized_pnl"] == Decimal("2000.00")


class TestThePaperRecordFeedsTheGate:
    """E12-S02 left PAPER -> AWAITING_APPROVAL with no producer; this is it."""

    def _machine(self, world: World) -> LifecycleMachine:
        evidence = MeasuredEvidence(world, world, StrategyDegradationConfig())
        return LifecycleMachine(world, StrategyPromotionConfig(), evidence=evidence)

    def test_thirty_paper_trades_with_an_edge_pass(self) -> None:
        world = World(S.PAPER)
        world.trades = trades(*([1, "-0.5"] * 15), start=T0)  # expectancy 0.25R
        t = asyncio.run(
            self._machine(world).move(SID, S.AWAITING_APPROVAL, decision=Decision("system", "x"))
        )
        assert "paper: 30 trades, expectancy 0.250R" in t.reason

    def test_twenty_nine_do_not(self) -> None:
        world = World(S.PAPER)
        world.trades = trades(*([1, "-0.5"] * 15)[:29], start=T0)
        with pytest.raises(GateRefusedError, match="29 trades < 30"):
            asyncio.run(
                self._machine(world).move(
                    SID, S.AWAITING_APPROVAL, decision=Decision("system", "x")
                )
            )

    def test_trades_from_before_it_was_on_paper_do_not_count(self) -> None:
        world = World(S.PAPER, since=T0 + dt.timedelta(days=100))
        world.trades = trades(*([1] * 30), start=T0)  # all opened before it became PAPER
        with pytest.raises(GateRefusedError, match="0 trades < 30"):
            asyncio.run(
                self._machine(world).move(
                    SID, S.AWAITING_APPROVAL, decision=Decision("system", "x")
                )
            )

    def test_an_unaccountable_paper_record_is_refused(self) -> None:
        world = World(S.PAPER)
        world.trades = None
        with pytest.raises(GateRefusedError, match="no paper record that can be accounted for"):
            asyncio.run(
                self._machine(world).move(
                    SID, S.AWAITING_APPROVAL, decision=Decision("system", "x")
                )
            )
