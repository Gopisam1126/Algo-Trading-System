"""E12-S10: the degradation assessment - each trigger, its threshold, and what it reads.

Every trigger is shown firing ALONE (the others held clear) beside a control on
the other side of its threshold, so a test cannot pass because a neighbour
fired. The numbers are worked by hand in the comments.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from algotrader.common.config import StrategyDegradationConfig
from algotrader.common.enums import StrategyState
from algotrader.common.trades import losing_streak
from algotrader.strategy.degradation import (
    Expectation,
    Record,
    Stats,
    Trade,
    Trigger,
    assess,
    paper_evidence,
    split_by_state,
)
from algotrader.strategy.lifecycle import Verdict

S = StrategyState
T0 = dt.datetime(2026, 11, 2, 4, 0, tzinfo=dt.UTC)
POLICY = StrategyDegradationConfig()
#: Validated: Sharpe 0.30, win rate 0.55, worst fall 8R.
EXP = Expectation(
    run_id=7, sharpe=Decimal("0.30"), win_rate=Decimal("0.55"), max_drawdown_r=Decimal("8")
)


def trades(*rs: float | str, start: dt.datetime = T0, first_id: int = 1) -> list[Trade]:
    """One trade a day, opened at ``start`` + i days and closed an hour later;
    Rs 1,000 a unit of R."""
    out = []
    for i, r in enumerate(rs):
        opened = start + dt.timedelta(days=i)
        value = Decimal(str(r))
        out.append(
            Trade(
                position_id=first_id + i,
                opened_at=opened,
                closed_at=opened + dt.timedelta(hours=1),
                net=value * 1000,
                net_r=value,
            )
        )
    return out


def healthy(n: int = 30, **kw: object) -> list[Trade]:
    """+1.5R and -1R alternating: mean 0.25R, sample sd ~1.27, Sharpe ~0.196
    (above half of 0.30), win rate 0.5 (above 60% of 0.55 = 0.33), streak 1,
    worst fall 1R."""
    return trades(*([1.5, -1] * n)[:n], **kw)  # type: ignore[arg-type]


def record(live: list[Trade], spell: list[Trade] | None = None) -> Record:
    return Record(live=tuple(live), paper=(), spell=tuple(live if spell is None else spell))


def judge(
    state: StrategyState,
    live: list[Trade] | None,
    spell: list[Trade] | None = None,
    *,
    expectation: Expectation | None = EXP,
    policy: StrategyDegradationConfig = POLICY,
) -> object:
    return assess(
        "orb_classic",
        state,
        record=None if live is None else record(live, spell),
        expectation=expectation,
        policy=policy,
    )


def fired(a: object) -> set[str]:
    return {f.split(":")[0] for f in a.fired}  # type: ignore[attr-defined]


class TestStats:
    def test_the_figures_by_hand(self) -> None:
        # R = 1, -1, 2, -1, 1: mean 0.4; squared deviations 0.36+1.96+2.56+1.96+0.36
        # = 7.2, /4 = 1.8, sd 1.34164; Sharpe 0.4/1.34164 = 0.29814.
        s = Stats.of(trades(1, -1, 2, -1, 1))
        assert (s.trades, s.wins) == (5, 3)
        assert s.avg_r == Decimal("0.400")
        assert s.sharpe == Decimal("0.2981")
        assert s.win_rate == Decimal("0.6000")
        assert s.net == Decimal("2000")
        assert s.drawdown_r == 1  # cumulative 1,0,2,1,2: two falls of 1, ends at its best
        assert s.streak == 0

    def test_the_drawdown_is_the_deepest_fall_from_a_best_point(self) -> None:
        # cumulative 1, 0, 2, 1, 0: best 2, ends at 0.
        assert Stats.of(trades(1, -1, 2, -1, -1)).drawdown_r == Decimal(2)

    def test_a_fall_that_came_back_is_still_the_deepest(self) -> None:
        # cumulative 2, -3, 0, 1: fell 5 from 2, ends 1 below it. The baseline
        # is the validation's DEEPEST fall; the live figure is the same measure.
        assert Stats.of(trades(2, -5, 3, 1)).drawdown_r == Decimal(5)

    def test_a_break_even_trade_is_not_a_win(self) -> None:
        # A win made money net of charges; zero did not (mutation #23 survived
        # with wins counted at >= 0: no test had a break-even trade).
        s = Stats.of(trades(1, 0, -1))
        assert (s.wins, s.win_rate) == (1, Decimal("0.3333"))

    def test_a_run_that_only_loses_falls_from_zero(self) -> None:
        assert Stats.of(trades(-1, -1, -1)).drawdown_r == Decimal(3)

    def test_nothing_is_no_figures_not_zero_figures(self) -> None:
        s = Stats.of([])
        assert (s.trades, s.avg_r, s.sharpe, s.win_rate, s.drawdown_r) == (0, None, None, None, 0)

    def test_no_spread_has_no_sharpe(self) -> None:
        assert Stats.of(trades(1, 1, 1)).sharpe is None
        assert Stats.of(trades(1)).sharpe is None  # one trade has no sample sd

    def test_the_streak_is_the_loss_latchs_count(self) -> None:
        run = trades(1, -1, 0, -1, -1)
        assert Stats.of(run).streak == losing_streak(t.net for t in run) == 3


class TestTheLosingStreakHasOneDefinition:
    def test_break_even_neither_extends_nor_ends_it(self) -> None:
        d = Decimal
        assert losing_streak([d(-1), d(0), d(-1)]) == 2
        assert losing_streak([d(1), d(0), d(0)]) == 0
        assert losing_streak([d(-1), d(1), d(-1), d(-1)]) == 2
        assert losing_streak([]) == 0

    @given(st.lists(st.integers(-3, 3), max_size=40))
    def test_it_counts_back_to_the_last_win(self, nets: list[int]) -> None:
        values = [Decimal(n) for n in nets]
        wins = [i for i, n in enumerate(values) if n > 0]
        tail = values[wins[-1] + 1 :] if wins else values
        assert losing_streak(values) == sum(1 for n in tail if n < 0)

    def test_the_day_ledger_uses_it(self) -> None:
        """One definition, so the latch and the monitor cannot disagree."""
        import algotrader.execution.day_ledger as ledger

        assert ledger.losing_streak is losing_streak


class TestATrade:
    def test_a_naive_time_is_refused(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            Trade(1, T0.replace(tzinfo=None), T0, Decimal(1), Decimal(1))

    def test_closing_before_opening_is_refused(self) -> None:
        with pytest.raises(ValueError, match="closed before it opened"):
            Trade(1, T0, T0 - dt.timedelta(minutes=1), Decimal(1), Decimal(1))

    def test_a_net_and_an_r_of_opposite_sign_are_refused(self) -> None:
        with pytest.raises(ValueError, match="disagree"):
            Trade(1, T0, T0, Decimal(-5), Decimal("0.01"))

    def test_a_tiny_loss_rounding_to_zero_r_is_accepted(self) -> None:
        Trade(1, T0, T0, Decimal("-0.40"), Decimal("0.00"))

    def test_a_non_finite_r_is_refused(self) -> None:
        with pytest.raises(ValueError, match="finite"):
            Trade(1, T0, T0, Decimal(1), Decimal("NaN"))


class TestTheBaseline:
    def test_it_reads_the_validation_row(self) -> None:
        e = Expectation.from_row(
            {"id": 3, "observed_sharpe": Decimal("0.4"), "win_rate": None, "max_drawdown_r": 6}
        )
        assert (e.run_id, e.sharpe, e.win_rate, e.max_drawdown_r) == (
            3,
            Decimal("0.4"),
            None,
            Decimal(6),
        )
        assert e.gaps() == ("validation run #3 records no win rate",)

    def test_a_sharpe_of_zero_or_below_is_no_baseline(self) -> None:
        for value in (Decimal(0), Decimal("-0.1"), None):
            e = Expectation(1, value, Decimal("0.5"), Decimal(5))
            assert e.gaps() == ("validation run #1 records no positive Sharpe",)

    def test_a_complete_run_has_no_gaps(self) -> None:
        assert EXP.gaps() == ()


class TestAnActiveStrategy:
    def test_the_control_a_healthy_window_stays_active(self) -> None:
        a = judge(S.ACTIVE, healthy())
        assert a.verdict is None and a.fired == () and a.gaps == ()  # type: ignore[attr-defined]

    def test_the_sharpe_trigger_alone(self) -> None:
        # +1.1/-1 alternating: mean 0.05, sd ~1.07, Sharpe ~0.047 < 0.15;
        # win rate 0.5, streak 1, worst fall 1R - nothing else fires.
        a = judge(S.ACTIVE, trades(*([1.1, -1] * 15)))
        assert fired(a) == {Trigger.SHARPE}
        assert a.verdict is Verdict.DEGRADED  # type: ignore[attr-defined]

    def test_the_sharpe_threshold_is_exact(self) -> None:
        run = healthy()
        realised = Stats.of(run).sharpe
        assert realised is not None
        at_floor = Expectation(1, realised * 2, Decimal("0.5"), Decimal(8))  # 50% of it = realised
        just_over = Expectation(1, realised * 2 + Decimal("0.0002"), Decimal("0.5"), Decimal(8))
        assert Trigger.SHARPE not in fired(judge(S.ACTIVE, run, expectation=at_floor))
        assert Trigger.SHARPE in fired(judge(S.ACTIVE, run, expectation=just_over))

    def test_the_win_rate_trigger_alone(self) -> None:
        # [5, -1, -1] x 10: win rate 0.3333, mean 1.0, Sharpe ~0.35 (fine), streak 2.
        run = trades(*([5, -1, -1] * 10))
        assert fired(judge(S.ACTIVE, run)) == set()  # 60% of 0.55 = 0.33 <= 0.3333
        stricter = Expectation(1, Decimal("0.30"), Decimal("0.60"), Decimal(8))  # floor 0.36
        assert fired(judge(S.ACTIVE, run, expectation=stricter)) == {Trigger.WIN_RATE}
        at_floor = Expectation(1, Decimal("0.30"), Decimal("0.5555"), Decimal(8))  # 0.3333
        assert fired(judge(S.ACTIVE, run, expectation=at_floor)) == set()

    def test_the_streak_trigger_alone_and_before_the_window_fills(self) -> None:
        a = judge(S.ACTIVE, trades(2, -1, -1, -1, -1, -1, -1))  # 7 trades, 6 losing
        assert fired(a) == {Trigger.STREAK}
        assert a.verdict is Verdict.DEGRADED  # type: ignore[attr-defined]
        assert fired(judge(S.ACTIVE, trades(2, -1, -1, -1, -1, -1))) == set()  # 5: control

    def test_the_drawdown_trigger_alone(self) -> None:
        # A 9R loss then wins: fall 9 > 8; streak 0 at the end; 4 trades - no ratios.
        a = judge(S.ACTIVE, trades(-9, "0.1", "0.1", "0.1"))
        assert fired(a) == {Trigger.DRAWDOWN}
        assert fired(judge(S.ACTIVE, trades(-8, "0.1", "0.1", "0.1"))) == set()  # 8: control

    def test_a_fall_beyond_validation_fires_after_it_comes_back(self) -> None:
        # Fell 9R, then won 5R back before the evening: the deepest fall is 9 > 8.
        assert fired(judge(S.ACTIVE, trades(-9, 5))) == {Trigger.DRAWDOWN}
        assert fired(judge(S.ACTIVE, trades(-7, 5))) == set()  # 7: the control

    def test_a_run_with_no_spread_is_judged_by_its_sign(self) -> None:
        """Thirty trades of the same R have no standard deviation and so no
        Sharpe; a run that loses the same every time fails it, one that wins
        the same every time does not (mutation #7 survived: the streak always
        fired beside it, and no test asked which triggers fired)."""
        losing = judge(S.ACTIVE, trades(*(["-0.5"] * 30)))
        assert Trigger.SHARPE in fired(losing)
        assert "every trade -0.500R" in losing.detail  # type: ignore[attr-defined]
        assert fired(judge(S.ACTIVE, trades(*(["0.5"] * 30)))) == set()  # the control

    def test_the_ratio_triggers_wait_for_a_full_window(self) -> None:
        bad = [1.1, -1] * 15
        assert fired(judge(S.ACTIVE, trades(*bad[:29]))) == set()
        assert Trigger.SHARPE in fired(judge(S.ACTIVE, trades(*bad[:30])))

    def test_the_ratios_read_only_the_last_window(self) -> None:
        # 30 poor trades long ago, then 30 healthy: the window is the healthy 30.
        old = trades(*([1.1, -1] * 15))
        recent = healthy(start=T0 + dt.timedelta(days=40), first_id=100)
        assert fired(judge(S.ACTIVE, old + recent)) == set()

    def test_the_drawdown_reads_the_current_spell_not_the_whole_record(self) -> None:
        """A strategy restored after a deep fall is still below its old peak;
        judged on the whole record it would be demoted again at once."""
        old = trades(*([-1] * 20))  # 20R down, before its restore
        spell = healthy(start=T0 + dt.timedelta(days=30), first_id=100)
        assert fired(judge(S.ACTIVE, old + spell, spell)) == set()
        # The control: the same trades as one spell fall 20 - 7.5 = 12.5R > 8.
        assert Trigger.DRAWDOWN in fired(judge(S.ACTIVE, old + spell, old + spell))

    @pytest.mark.parametrize(
        "expectation",
        [
            None,
            Expectation(1, Decimal("0.3"), None, Decimal(8)),
            Expectation(1, Decimal("0.3"), Decimal("0.5"), None),
            Expectation(1, Decimal(0), Decimal("0.5"), Decimal(8)),
        ],
    )
    def test_no_baseline_demotes(self, expectation: Expectation | None) -> None:
        a = judge(S.ACTIVE, healthy(), expectation=expectation)
        assert a.verdict is Verdict.DEGRADED and a.gaps  # type: ignore[attr-defined]
        assert "cannot judge" in a.detail  # type: ignore[attr-defined]

    def test_an_unaccountable_trade_demotes(self) -> None:
        a = judge(S.ACTIVE, None)
        assert a.verdict is Verdict.DEGRADED  # type: ignore[attr-defined]
        assert "cannot account for" in a.detail  # type: ignore[attr-defined]

    def test_the_stored_ratio_is_realised_over_validated(self) -> None:
        a = judge(S.ACTIVE, trades(1, -1, 2, -1, 1))  # Sharpe 0.2981 / 0.30
        assert a.vs_backtest == Decimal("0.994")  # type: ignore[attr-defined]


class TestADegradedStrategy:
    def test_it_is_not_judged_before_its_probation_ends(self) -> None:
        a = judge(S.DEGRADED, [], trades(*([-1, "0.1"] * 7)))  # 14 trades since demotion
        assert a.verdict is None and "judged at 15" in a.detail  # type: ignore[attr-defined]

    def test_still_decaying_after_probation_it_is_retired(self) -> None:
        a = judge(S.DEGRADED, [], trades(*([1.1, -1] * 8)[:15]))  # Sharpe ~0.04
        assert a.verdict is Verdict.RETIRE  # type: ignore[attr-defined]
        assert Trigger.SHARPE in fired(a)

    def test_a_streak_on_probation_retires_it(self) -> None:
        a = judge(S.DEGRADED, [], trades(*([3] * 9 + [-1] * 6)))
        assert fired(a) == {Trigger.STREAK}
        assert a.verdict is Verdict.RETIRE  # type: ignore[attr-defined]

    def test_clean_on_probation_it_waits_for_a_full_window(self) -> None:
        a = judge(S.DEGRADED, [], healthy(15))
        assert a.verdict is None and "restored at 30" in a.detail  # type: ignore[attr-defined]

    def test_a_full_clean_window_since_demotion_restores_it(self) -> None:
        assert judge(S.DEGRADED, [], healthy(30)).verdict is Verdict.RECOVERED  # type: ignore[attr-defined]

    def test_the_trades_that_demoted_it_are_not_judged_again(self) -> None:
        before = trades(*([-1] * 20))
        since = healthy(30, start=T0 + dt.timedelta(days=30), first_id=100)
        a = judge(S.DEGRADED, before + since, since)
        assert a.verdict is Verdict.RECOVERED  # type: ignore[attr-defined]

    def test_with_no_baseline_it_is_neither_restored_nor_retired(self) -> None:
        missing = Expectation(1, Decimal("0.3"), None, Decimal(8))
        for spell in (healthy(30), trades(*([1.1, -1] * 8)[:15])):
            a = judge(S.DEGRADED, [], spell, expectation=missing)
            assert a.verdict is None and a.gaps  # type: ignore[attr-defined]


@pytest.mark.parametrize("state", [s for s in S if s not in (S.ACTIVE, S.DEGRADED)])
def test_only_a_live_strategy_is_judged(state: StrategyState) -> None:
    with pytest.raises(ValueError, match="only a live strategy"):
        judge(state, healthy())


class TestSortingTradesByState:
    def _history(self) -> list[dict[str, object]]:
        steps = ["VALIDATING", "SHADOW", "PAPER", "AWAITING_APPROVAL", "ACTIVE", "DEGRADED"]
        rows = [
            {"to_state": s, "changed_at": T0 + dt.timedelta(days=10 * (i + 1))}
            for i, s in enumerate(steps)
        ]
        rows.append({"to_state": "ACTIVE", "changed_at": T0 + dt.timedelta(days=70)})
        return list(reversed(rows))  # any order in: sorted by time

    def test_each_trade_takes_the_state_it_opened_in(self) -> None:
        # Days 30-39 PAPER, 50-59 ACTIVE, 60-69 DEGRADED, 70+ ACTIVE again.
        days = [5, 32, 45, 50, 55, 61, 70, 75]
        run = [
            Trade(
                d,
                T0 + dt.timedelta(days=d),
                T0 + dt.timedelta(days=d, hours=1),
                Decimal(1),
                Decimal(1),
            )
            for d in days
        ]
        r = split_by_state(run, self._history(), S.ACTIVE)
        assert [t.position_id for t in r.paper] == [32]
        assert [t.position_id for t in r.live] == [50, 55, 61, 70, 75]
        assert [t.position_id for t in r.spell] == [70, 75]  # since it last became ACTIVE

    def test_a_degraded_strategys_spell_is_since_its_demotion(self) -> None:
        history = [h for h in self._history() if h["changed_at"] < T0 + dt.timedelta(days=70)]
        run = trades(*([1] * 20), start=T0 + dt.timedelta(days=50))
        r = split_by_state(run, history, S.DEGRADED)
        assert [t.opened_at.day for t in r.spell] == [t.opened_at.day for t in run[10:]]

    def test_with_no_history_it_is_still_a_draft(self) -> None:
        r = split_by_state(trades(1, 1), [], S.ACTIVE)
        assert r.live == () and r.paper == () and r.spell == ()

    def test_a_live_state_with_no_entry_in_the_history_spans_all_live_trades(self) -> None:
        history = [{"to_state": "ACTIVE", "changed_at": T0}]
        run = trades(1, 1, 1)
        r = split_by_state(run, history, S.DEGRADED)  # no change INTO DEGRADED recorded
        assert r.spell == r.live == tuple(run)

    def test_a_trade_opened_at_the_moment_of_the_change_is_in_the_new_state(self) -> None:
        history = [{"to_state": "ACTIVE", "changed_at": T0}]
        assert split_by_state(trades(1), history, S.ACTIVE).live != ()


class TestThePaperRecord:
    def test_its_figures(self) -> None:
        ev = paper_evidence(trades(1, -1, 2, -1, -1))
        assert (ev.trades, ev.expectancy_r, ev.max_drawdown_r) == (5, Decimal("0.000"), 2)

    def test_the_worst_fall_not_the_last(self) -> None:
        # cumulative -3, -1, 1: the worst fall was 3, it ends at its best.
        assert paper_evidence(trades(-3, 2, 2)).max_drawdown_r == Decimal(3)

    def test_no_trades_is_a_record_of_none(self) -> None:
        ev = paper_evidence([])
        assert (ev.trades, ev.expectancy_r, ev.max_drawdown_r) == (0, 0, 0)


class TestTheConfiguration:
    def test_the_shipped_defaults_are_the_documents(self) -> None:
        c = StrategyDegradationConfig()
        assert (
            c.rolling_window_trades,
            c.sharpe_below_pct_of_backtest,
            c.win_rate_below_pct_of_backtest,
            c.consecutive_losses,
            c.continued_degrade_after_trades,
        ) == (30, 50, 60, 6, 15)

    def test_system_yaml_carries_them(self) -> None:
        from algotrader.common.config import load_config

        cfg = load_config()
        assert cfg.strategy_engine.degradation == StrategyDegradationConfig()

    @pytest.mark.parametrize(
        "kw",
        [
            {"rolling_window_trades": 9},
            {"rolling_window_trades": 201},
            {"sharpe_below_pct_of_backtest": 24},
            {"sharpe_below_pct_of_backtest": 101},
            {"win_rate_below_pct_of_backtest": 24},
            {"consecutive_losses": 1},
            {"consecutive_losses": 13},
            {"continued_degrade_after_trades": 4},
            {"rolling_window_trades": 20, "continued_degrade_after_trades": 21},
        ],
    )
    def test_a_trigger_cannot_be_configured_away(self, kw: dict[str, int]) -> None:
        with pytest.raises(
            ValidationError,
            match=(
                r"must not exceed rolling_window_trades|"
                r"Input should be (greater|less) than or equal to"
            ),
        ):
            StrategyDegradationConfig(**kw)
