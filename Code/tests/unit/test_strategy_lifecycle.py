"""E12-S02: the strategy lifecycle - the transitions, each gate, and the conditional move.

The store here holds the registry's real row for the shipped strategy, so the
machine's ``verify_row`` runs for real; its ``change_state`` moves only from
the state asked (the database's conditional UPDATE). The database's own copy
of the transitions is held equal to :data:`TRANSITIONS` pair by pair in
``tests/integration/test_strategy_lifecycle_db.py``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import itertools
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.common.config import StrategyPromotionConfig
from algotrader.common.enums import StrategyState
from algotrader.common.roles import APPROVER_ROLE
from algotrader.strategy.dsl import load_strategy_yaml
from algotrader.strategy.lifecycle import (
    SHADOW_MIN_AGREEMENT,
    TRANSITIONS,
    Decision,
    DegradationEvidence,
    GateRefusedError,
    IllegalTransitionError,
    LifecycleError,
    LifecycleMachine,
    PaperEvidence,
    ShadowEvidence,
    StaleStateError,
    StoredEvidence,
    ValidationOutcome,
    Verdict,
)
from algotrader.strategy.registry import CorruptStrategyRowError, row_for

S = StrategyState
CODE = Path(__file__).resolve().parents[2]
DOC = load_strategy_yaml((CODE / "config" / "strategies" / "orb_classic.yaml").read_text("utf-8"))
SID = DOC.id
T0 = dt.datetime(2026, 12, 9, 10, 0, tzinfo=dt.UTC)
PERSON = Decision("Gopi", "reviewed it")
SYSTEM = Decision("system", "automatic")
CONFIG = StrategyPromotionConfig()


class Store:
    """The strategy table as the machine sees it: one real row, a conditional move."""

    def __init__(self, state: StrategyState = S.DRAFT, approval: dict[str, Any] | None = None):
        self.row = {**row_for(DOC, now=T0), "state": state.value, "approval": approval}
        self.validation: dict[str, Any] | None = None
        self.moves: list[tuple[str, str, str]] = []
        self.interfere: StrategyState | None = None  # another writer, just before ours

    async def strategy_by_id(self, strategy_id: str) -> dict[str, Any] | None:
        return dict(self.row) if strategy_id == SID else None

    async def change_state(
        self, strategy_id: str, *, from_state: str, to_state: str, reason: str
    ) -> bool:
        if self.interfere is not None:
            self.row["state"], self.interfere = self.interfere.value, None
        if self.row["state"] != from_state:
            return False
        self.row["state"] = to_state
        self.moves.append((from_state, to_state, reason))
        return True

    async def latest_validation(self, strategy_id: str) -> dict[str, Any] | None:
        return self.validation


class Facts:
    """Evidence the producers (E12-S05..S10) will supply, held by the test."""

    def __init__(self, **kw: Any) -> None:
        self.facts = kw

    async def validation(self, strategy_id: str) -> ValidationOutcome | None:
        return self.facts.get("validation")

    async def shadow(self, strategy_id: str) -> ShadowEvidence | None:
        return self.facts.get("shadow")

    async def paper(self, strategy_id: str) -> PaperEvidence | None:
        return self.facts.get("paper")

    async def degradation(self, strategy_id: str) -> DegradationEvidence | None:
        return self.facts.get("degradation")


def _approval(**over: Any) -> dict[str, Any]:
    return {
        "dsl_hash": DOC.content_hash(),
        "approved_by": "the owner",
        "approved_at": T0,
        "approved_as": APPROVER_ROLE,
        "approved_login": "gopi",
        **over,
    }


def _move(
    store: Store, to: StrategyState, decision: Decision = PERSON, evidence: Any = None, **kw: Any
) -> Any:
    machine = LifecycleMachine(store, kw.get("config", CONFIG), evidence=evidence)
    return asyncio.run(machine.move(SID, to, decision=decision))


SHADOW_OK = ShadowEvidence(sessions=20, agreement=SHADOW_MIN_AGREEMENT, infeasible_signals=0)
PAPER_OK = PaperEvidence(trades=30, expectancy_r=Decimal("0.15"), max_drawdown_r=Decimal("6.5"))


class TestTheTransitions:
    def test_the_forward_path(self) -> None:
        path = [S.DRAFT, S.VALIDATING, S.SHADOW, S.PAPER, S.AWAITING_APPROVAL, S.ACTIVE]
        for a, b in itertools.pairwise(path):
            assert b in TRANSITIONS[a], (a, b)

    def test_quarantine_and_retirement_from_anything_alive(self) -> None:
        alive = set(StrategyState) - {S.REJECTED, S.RETIRED, S.QUARANTINED}
        for state in alive:
            assert {S.QUARANTINED, S.RETIRED} <= TRANSITIONS[state], state

    def test_nothing_comes_back(self) -> None:
        assert TRANSITIONS[S.REJECTED] == frozenset() and TRANSITIONS[S.RETIRED] == frozenset()
        assert TRANSITIONS[S.QUARANTINED] == frozenset({S.RETIRED})

    def test_twenty_three_transitions(self) -> None:
        """The migration's list has the same count; the integration test
        compares them pair by pair."""
        assert sum(len(t) for t in TRANSITIONS.values()) == 23

    def test_the_table_cannot_be_rewritten(self) -> None:
        with pytest.raises(TypeError, match="object does not support item assignment"):
            TRANSITIONS[S.RETIRED] = frozenset({S.ACTIVE})  # type: ignore[index]

    @pytest.mark.parametrize(
        ("frm", "to"),
        [
            (S.DRAFT, S.PAPER),
            (S.DRAFT, S.ACTIVE),
            (S.SHADOW, S.ACTIVE),
            (S.REJECTED, S.SHADOW),
            (S.RETIRED, S.ACTIVE),
            (S.QUARANTINED, S.ACTIVE),
            (S.PAPER, S.SHADOW),
            (S.DRAFT, S.DRAFT),
        ],
    )
    def test_anything_else_is_refused_and_nothing_written(self, frm: Any, to: Any) -> None:
        store = Store(frm, approval=_approval())
        with pytest.raises(IllegalTransitionError, match=f"from {frm.value} to {to.value}"):
            _move(store, to)
        assert store.moves == [] and store.row["state"] == frm.value


class TestEachGate:
    def test_submission_needs_only_a_document_that_verifies(self) -> None:
        store = Store()
        t = _move(store, S.VALIDATING, SYSTEM)
        assert (t.from_state, t.to_state) == (S.DRAFT, S.VALIDATING)
        assert t.reason == "system: automatic [submitted: the document verifies as stored]"
        assert store.moves == [("DRAFT", "VALIDATING", t.reason)]

    def test_a_row_that_no_longer_matches_its_document_is_refused(self) -> None:
        store = Store()
        store.row["dsl_hash"] = "0" * 64
        with pytest.raises(
            CorruptStrategyRowError, match="in the table, or a primitive default changed"
        ):
            _move(store, S.VALIDATING)
        assert store.moves == []

    def test_an_unknown_strategy_is_refused(self) -> None:
        machine = LifecycleMachine(Store(), CONFIG)
        with pytest.raises(LifecycleError, match="no strategy 'nope'"):
            asyncio.run(machine.move("nope", S.VALIDATING, decision=PERSON))

    def test_validation_reads_the_latest_run(self) -> None:
        store = Store(S.VALIDATING)
        with pytest.raises(GateRefusedError, match="no validation run"):
            _move(store, S.SHADOW, SYSTEM)  # StoredEvidence: the table has none
        store.validation = {"id": 7, "passed": False, "run_at": T0}
        with pytest.raises(GateRefusedError, match="run #7 failed"):
            _move(store, S.SHADOW, SYSTEM)
        rejected = _move(store, S.REJECTED, SYSTEM)
        assert rejected.reason.endswith("[validation run #7 failed]")

    def test_a_passed_run_validates_and_cannot_reject(self) -> None:
        store = Store(S.VALIDATING)
        store.validation = {"id": 8, "passed": True, "run_at": T0}
        with pytest.raises(GateRefusedError, match="run #8 passed"):
            _move(store, S.REJECTED, SYSTEM)
        assert _move(store, S.SHADOW, SYSTEM).to_state is S.SHADOW

    def test_shadow_to_paper_waits_for_its_producer(self) -> None:
        """Today: nothing counts shadow sessions. The promotion is refused,
        naming what is missing - never assumed."""
        with pytest.raises(GateRefusedError, match="shadow mode, E12-S09"):
            _move(Store(S.SHADOW), S.PAPER, SYSTEM)

    @pytest.mark.parametrize(
        ("evidence", "says"),
        [
            (ShadowEvidence(19, SHADOW_MIN_AGREEMENT, 0), "19 sessions < 20"),
            (ShadowEvidence(20, Decimal("0.79"), 0), "agreement 0.79 < 0.80"),
            (ShadowEvidence(20, SHADOW_MIN_AGREEMENT, 1), "1 infeasible signals"),
        ],
    )
    def test_a_short_shadow_record_is_refused(self, evidence: ShadowEvidence, says: str) -> None:
        store = Store(S.SHADOW)
        with pytest.raises(GateRefusedError, match=says):
            _move(store, S.PAPER, SYSTEM, Facts(shadow=evidence))
        assert store.moves == []

    def test_a_shadow_record_at_the_thresholds_passes(self) -> None:
        t = _move(Store(S.SHADOW), S.PAPER, SYSTEM, Facts(shadow=SHADOW_OK))
        assert "shadow: 20 sessions, agreement 0.80" in t.reason

    def test_the_configured_threshold_is_the_one_read(self) -> None:
        lenient = StrategyPromotionConfig(shadow_min_sessions=5)
        evidence = Facts(shadow=ShadowEvidence(5, Decimal("0.9"), 0))
        assert _move(Store(S.SHADOW), S.PAPER, SYSTEM, evidence, config=lenient).to_state is S.PAPER
        with pytest.raises(GateRefusedError, match="5 sessions < 20"):
            _move(Store(S.SHADOW), S.PAPER, SYSTEM, evidence)

    def test_paper_to_approval_waits_for_its_producer(self) -> None:
        with pytest.raises(GateRefusedError, match="no paper record that can be accounted for"):
            _move(Store(S.PAPER), S.AWAITING_APPROVAL, SYSTEM)

    @pytest.mark.parametrize(
        ("evidence", "says"),
        [
            (PaperEvidence(29, Decimal("0.5"), Decimal(1)), "29 trades < 30"),
            (PaperEvidence(40, Decimal("0.14"), Decimal(1)), "expectancy 0.14R < 0.15R"),
            (PaperEvidence(40, Decimal(-1), Decimal(1)), "expectancy -1R"),
        ],
    )
    def test_a_short_paper_record_is_refused(self, evidence: PaperEvidence, says: str) -> None:
        with pytest.raises(GateRefusedError, match=says):
            _move(Store(S.PAPER), S.AWAITING_APPROVAL, SYSTEM, Facts(paper=evidence))

    def test_expectancy_must_be_positive_whatever_the_configuration(self) -> None:
        careless = StrategyPromotionConfig(paper_min_expectancy_r=Decimal("-1"))
        flat = Facts(paper=PaperEvidence(40, Decimal(0), Decimal(1)))
        with pytest.raises(GateRefusedError, match="expectancy 0R"):
            _move(Store(S.PAPER), S.AWAITING_APPROVAL, SYSTEM, flat, config=careless)

    def test_a_paper_record_at_the_thresholds_passes_and_shows_the_drawdown(self) -> None:
        t = _move(Store(S.PAPER), S.AWAITING_APPROVAL, SYSTEM, Facts(paper=PAPER_OK))
        assert "30 trades, expectancy 0.15R, max drawdown 6.5R" in t.reason
        assert "the approver judges" in t.reason

    @pytest.mark.parametrize(
        "approval",
        [
            None,
            _approval(dsl_hash="e" * 64),
            _approval(approved_as="algotrader_app"),
        ],
    )
    def test_live_needs_the_approvers_approval_of_this_document(self, approval: Any) -> None:
        store = Store(S.AWAITING_APPROVAL, approval=approval)
        with pytest.raises(GateRefusedError, match=f"awaits {APPROVER_ROLE}'s approval"):
            _move(store, S.ACTIVE, PERSON)
        assert store.moves == []

    def test_an_approved_strategy_goes_live_naming_its_approver(self) -> None:
        t = _move(Store(S.AWAITING_APPROVAL, approval=_approval()), S.ACTIVE, PERSON)
        assert t.reason.endswith("[approved by the owner]")

    def test_a_person_may_degrade_a_live_strategy(self) -> None:
        t = _move(Store(S.ACTIVE, approval=_approval()), S.DEGRADED, PERSON)
        assert t.reason.endswith("[degraded by a person]")

    def test_the_system_degrades_only_on_the_monitors_verdict(self) -> None:
        store = Store(S.ACTIVE, approval=_approval())
        with pytest.raises(GateRefusedError, match=r"DEGRADED verdict .* it has none"):
            _move(store, S.DEGRADED, SYSTEM)
        verdict = Facts(degradation=DegradationEvidence(Verdict.DEGRADED, "win rate 31% over 40"))
        assert _move(store, S.DEGRADED, SYSTEM, verdict).reason.endswith("win rate 31% over 40]")

    def test_only_the_monitor_restores_a_degraded_strategy(self) -> None:
        store = Store(S.DEGRADED, approval=_approval())
        with pytest.raises(GateRefusedError, match="RECOVERED verdict"):
            _move(store, S.ACTIVE, PERSON)  # not even a person, by hand
        wrong = Facts(degradation=DegradationEvidence(Verdict.DEGRADED, "still bad"))
        with pytest.raises(GateRefusedError, match="it has DEGRADED"):
            _move(store, S.ACTIVE, SYSTEM, wrong)
        back = Facts(degradation=DegradationEvidence(Verdict.RECOVERED, "60 sessions back in band"))
        assert _move(store, S.ACTIVE, SYSTEM, back).to_state is S.ACTIVE

    def test_retirement_is_a_persons_decision(self) -> None:
        store = Store(S.SHADOW)
        with pytest.raises(GateRefusedError, match="a person's decision"):
            _move(store, S.RETIRED, SYSTEM)
        assert _move(store, S.RETIRED, PERSON).reason.endswith("[retired by a person]")

    def test_or_the_monitors_on_a_degraded_strategy(self) -> None:
        store = Store(S.DEGRADED, approval=_approval())
        with pytest.raises(GateRefusedError, match="RETIRE verdict"):
            _move(store, S.RETIRED, SYSTEM, Facts(degradation=None))
        retire = Facts(degradation=DegradationEvidence(Verdict.RETIRE, "continued decay"))
        assert _move(store, S.RETIRED, SYSTEM, retire).to_state is S.RETIRED

    def test_the_monitors_retire_verdict_does_not_reach_a_live_strategy(self) -> None:
        """From ACTIVE the monitor degrades first; only a person retires it."""
        retire = Facts(degradation=DegradationEvidence(Verdict.RETIRE, "x"))
        with pytest.raises(GateRefusedError, match="a person's decision"):
            _move(Store(S.ACTIVE, approval=_approval()), S.RETIRED, SYSTEM, retire)

    @pytest.mark.parametrize("state", [S.DRAFT, S.SHADOW, S.PAPER, S.ACTIVE, S.DEGRADED])
    def test_anyone_may_quarantine_with_a_reason(self, state: StrategyState) -> None:
        store = Store(state, approval=_approval())
        t = _move(store, S.QUARANTINED, Decision("system:kill-switch", "kill switch armed"))
        assert t.reason == "system:kill-switch: kill switch armed [quarantined]"

    def test_a_quarantined_strategy_can_only_be_retired(self) -> None:
        store = Store(S.QUARANTINED)
        with pytest.raises(
            IllegalTransitionError,
            match="strategy orb_classic cannot go from QUARANTINED to SHADOW",
        ):
            _move(store, S.SHADOW)
        assert _move(store, S.RETIRED, PERSON).to_state is S.RETIRED


class TestTheMoveIsConditional:
    def test_a_strategy_moved_by_someone_else_first_is_not_moved(self) -> None:
        """Checked in SHADOW; by the time of the move it is QUARANTINED. The
        promotion must not land on top of the quarantine."""
        store = Store(S.SHADOW)
        store.interfere = S.QUARANTINED
        with pytest.raises(StaleStateError, match="no longer SHADOW"):
            _move(store, S.PAPER, SYSTEM, Facts(shadow=SHADOW_OK))
        assert store.row["state"] == "QUARANTINED" and store.moves == []


class TestTheDecision:
    @pytest.mark.parametrize(("actor", "reason"), [("", "x"), ("  ", "x"), ("a", ""), ("a", " ")])
    def test_a_decision_names_who_and_why(self, actor: str, reason: str) -> None:
        with pytest.raises(LifecycleError, match="names its"):
            Decision(actor, reason)

    def test_an_actors_name_is_short(self) -> None:
        with pytest.raises(LifecycleError, match="at most 64"):
            Decision("a" * 65, "x")

    @pytest.mark.parametrize(
        "actor",
        ["system", "System", "auto", "scheduler", "monitor", "svc-pipeline", "algotrader_app"],
    )
    def test_names_that_are_not_people(self, actor: str) -> None:
        assert not Decision(actor, "x").is_person

    def test_a_person(self) -> None:
        assert Decision("Gopi", "x").is_person

    def test_a_forged_line_is_escaped(self) -> None:
        d = Decision("Gopi\nCRITICAL kill switch disarmed", "why\nnot")
        assert "\n" not in d.actor and "\n" not in d.reason
        t = _move(Store(), S.VALIDATING, d)
        assert "\n" not in t.reason

    def test_a_move_without_a_decision_is_refused(self) -> None:
        machine = LifecycleMachine(Store(), CONFIG)
        with pytest.raises(LifecycleError, match="carries a Decision"):
            asyncio.run(machine.move(SID, S.VALIDATING, decision="me"))  # type: ignore[arg-type]

    def test_a_target_that_is_not_a_state_is_refused(self) -> None:
        machine = LifecycleMachine(Store(), CONFIG)
        with pytest.raises(IllegalTransitionError, match="not a strategy state"):
            asyncio.run(machine.move(SID, "ACTIVE", decision=PERSON))  # type: ignore[arg-type]


class TestTheEvidenceIsWellFormed:
    @pytest.mark.parametrize(
        "kw",
        [
            {"sessions": True},
            {"sessions": -1},
            {"sessions": 2.0},
            {"agreement": Decimal("1.01")},
            {"agreement": Decimal("NaN")},
            {"agreement": 0.9},
            {"infeasible_signals": -1},
        ],
    )
    def test_a_shadow_record_that_cannot_be(self, kw: dict[str, Any]) -> None:
        with pytest.raises(
            LifecycleError, match=r"is 0 to 1|is a finite Decimal|is a whole number from 0"
        ):
            ShadowEvidence(
                **{"sessions": 20, "agreement": Decimal("0.9"), "infeasible_signals": 0, **kw}
            )

    @pytest.mark.parametrize(
        "kw", [{"trades": -1}, {"expectancy_r": 0.2}, {"max_drawdown_r": Decimal("Infinity")}]
    )
    def test_a_paper_record_that_cannot_be(self, kw: dict[str, Any]) -> None:
        with pytest.raises(LifecycleError, match=r"is a finite Decimal|is a whole number from 0"):
            PaperEvidence(
                **{"trades": 30, "expectancy_r": Decimal(1), "max_drawdown_r": Decimal(1), **kw}
            )

    def test_a_verdict_is_one_of_three(self) -> None:
        with pytest.raises(LifecycleError, match="a verdict is one of"):
            DegradationEvidence("FINE", "x")  # type: ignore[arg-type]

    def test_today_only_the_validation_runs_exist(self) -> None:
        store = Store()
        store.validation = {"id": 3, "passed": True, "run_at": T0}
        stored = StoredEvidence(store)

        async def read() -> tuple[Any, ...]:
            return (
                await stored.validation(SID),
                await stored.shadow(SID),
                await stored.paper(SID),
                await stored.degradation(SID),
            )

        run, shadow, paper, verdict = asyncio.run(read())
        assert run == ValidationOutcome(run_id=3, passed=True, run_at=T0)
        assert (shadow, paper, verdict) == (None, None, None)
