"""The strategy lifecycle: STRATEGY_ENGINE.md 4's state machine, each gate checked (E12-S02).

A strategy is registered DRAFT (E12-S01) and earns every later state:
validation, shadow sessions, paper trades, a human's approval. This module is
the one way the application moves it, and the database holds the same rules
for every other writer.

## The design record

**The decision.** One table of transitions, held twice and kept equal: here
(:data:`TRANSITIONS`) and in the database (migration ``f3b7c2d9e8a1``), whose
trigger refuses any other change of state for EVERY writer - a script, an
operator's hand, a test - records each change with its reason in the statement
that makes it, and since RSK-007 refuses ACTIVE or DEGRADED without the
approver's approval of the exact document. :class:`LifecycleMachine` adds what
the database cannot know: each transition's GATE, checked before it asks -

==============================  ==================================================
DRAFT -> VALIDATING             the row verifies: the document compiles, as stored
VALIDATING -> SHADOW            its latest gauntlet run passed (E12-S05..S08)
VALIDATING -> REJECTED          its latest gauntlet run failed
SHADOW -> PAPER                 >= ``shadow_min_sessions`` sessions, live-vs-
                                backtest agreement >= 80%, no infeasible signal
PAPER -> AWAITING_APPROVAL      >= ``paper_min_trades`` trades, expectancy >=
                                ``paper_min_expectancy_r`` after costs
AWAITING_APPROVAL -> ACTIVE     ``algotrader_approver``'s approval of THIS document
ACTIVE -> DEGRADED              the degradation monitor's verdict, or a person
DEGRADED -> ACTIVE              the monitor's verdict that it recovered
-> RETIRED                      a person; from DEGRADED, also the monitor's verdict
-> QUARANTINED                  anyone, with a reason - an emergency brake
==============================  ==================================================

and then asks with a CONDITIONAL update - the state it checked is the only
state it changes, or nothing is written.

**Evidence that does not exist yet is absent, and absent refuses.** Shadow
sessions are E12-S09's to count and paper expectancy and degradation E12-S10's
to measure; until they report, :class:`StoredEvidence` has none and those
promotions are refused with the missing producer named. The thresholds are
here and in the configuration now, so a producer plugs in without a new rule.

**The alternatives rejected.** A machine in Python alone: any other path to
the table - raw SQL, a script, a test helper - moved a strategy anywhere, and
did (six test files jumped DRAFT to PAPER). A rule in the database alone: the
transition is legal but its evidence unread. An evidence object a caller
builds and hands in with the request: the caller could build any object; the
machine asks its own :class:`Evidence` for it. Letting a person restore a
DEGRADED strategy to ACTIVE by hand: that adds risk on a judgement the monitor
exists to make; retiring or degrading by hand only removes it.

**The failure it prevents.** A strategy reaching paper or live capital
without the validation, the shadow sessions, the paper record or the approval
its state claims; a REJECTED strategy coming back; two writers moving one
strategy at once from a state that no longer holds; a change nobody can
explain afterwards.

**What would make this wrong.** A quarantined strategy that turns out sound
can only be RETIRED - it returns as a new version, through validation again,
because whatever put it in quarantine questioned the evidence its old states
rested on. If quarantines prove mostly false alarms, a QUARANTINED -> SHADOW
path (never straight back to live) is the change to make, in both tables. The
paper drawdown has no configured limit (STRATEGY_ENGINE 4.1 says "within
limits" and names none): it is recorded in the transition's reason for the
approver to judge, not gated on a number nobody set.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any, ClassVar, Final, Protocol

from algotrader.common.config import StrategyPromotionConfig
from algotrader.common.enums import StrategyState
from algotrader.common.roles import APPROVER_ROLE
from algotrader.common.text import one_safe_line
from algotrader.strategy.dsl import REGISTRY, PrimitiveRegistry
from algotrader.strategy.registry import StrategyRecord, verify_row

__all__ = [
    "SHADOW_MIN_AGREEMENT",
    "TRANSITIONS",
    "Decision",
    "DegradationEvidence",
    "Evidence",
    "GateRefusedError",
    "IllegalTransitionError",
    "LifecycleError",
    "LifecycleMachine",
    "LifecycleStore",
    "PaperEvidence",
    "ShadowEvidence",
    "StaleStateError",
    "StoredEvidence",
    "Transition",
    "ValidationOutcome",
    "Verdict",
]

S = StrategyState
_EXITS: Final = frozenset({S.QUARANTINED, S.RETIRED})

#: STRATEGY_ENGINE.md 4, exactly as migration ``f3b7c2d9e8a1`` holds it: the
#: forward path, quarantine and retirement from anything still alive, and
#: nothing out of REJECTED or RETIRED; QUARANTINED leads only to RETIRED.
TRANSITIONS: Final[Mapping[StrategyState, frozenset[StrategyState]]] = MappingProxyType(
    {
        S.DRAFT: frozenset({S.VALIDATING}) | _EXITS,
        S.VALIDATING: frozenset({S.SHADOW, S.REJECTED}) | _EXITS,
        S.SHADOW: frozenset({S.PAPER}) | _EXITS,
        S.PAPER: frozenset({S.AWAITING_APPROVAL}) | _EXITS,
        S.AWAITING_APPROVAL: frozenset({S.ACTIVE}) | _EXITS,
        S.ACTIVE: frozenset({S.DEGRADED}) | _EXITS,
        S.DEGRADED: frozenset({S.ACTIVE}) | _EXITS,
        S.QUARANTINED: frozenset({S.RETIRED}),
        S.REJECTED: frozenset(),
        S.RETIRED: frozenset(),
    }
)
if set(TRANSITIONS) != set(StrategyState):  # pragma: no cover - a new state needs its row
    raise RuntimeError("every StrategyState needs its transitions")

#: STRATEGY_ENGINE.md 4.1: live-vs-backtest signal agreement for SHADOW -> PAPER.
SHADOW_MIN_AGREEMENT: Final = Decimal("0.80")


class LifecycleError(ValueError):
    """A move the lifecycle refuses. Built through ``one_safe_line``: messages
    name strategy ids and actors, and reach logs and the history table."""

    def __init__(self, message: str) -> None:
        super().__init__(one_safe_line(message))


class IllegalTransitionError(LifecycleError):
    """Not one of STRATEGY_ENGINE 4's transitions."""


class GateRefusedError(LifecycleError):
    """A legal transition whose evidence is missing or short."""


class StaleStateError(LifecycleError):
    """The strategy left the state its gate was checked in before the move."""


@dataclass(frozen=True)
class Decision:
    """Who moves a strategy, and why. Every change records both."""

    actor: str
    reason: str
    #: Names that are not a person: a decision a PERSON must make cannot be
    #: made under one of these (as ``execution.halt.OperatorAction``).
    NOT_PEOPLE: ClassVar[frozenset[str]] = frozenset(
        {"system", "auto", "automatic", "scheduler", "gauntlet", "monitor", "none", "unknown"}
    )

    def __post_init__(self) -> None:
        for name in ("actor", "reason"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise LifecycleError(f"a lifecycle decision names its {name}")
            object.__setattr__(self, name, one_safe_line(value.strip()))
        if len(self.actor) > 64:
            raise LifecycleError("an actor's name is at most 64 characters")

    @property
    def is_person(self) -> bool:
        name = self.actor.lower()
        return name not in self.NOT_PEOPLE and not name.startswith(("system", "svc", "algotrader"))


@dataclass(frozen=True)
class ValidationOutcome:
    run_id: int
    passed: bool
    run_at: dt.datetime


@dataclass(frozen=True)
class ShadowEvidence:
    """E12-S09's count of a strategy's shadow sessions."""

    sessions: int
    #: Live signals agreeing with the backtest's, 0 to 1.
    agreement: Decimal
    #: Signals at prices that could not have been traded.
    infeasible_signals: int

    def __post_init__(self) -> None:
        _whole(self.sessions, "sessions")
        _whole(self.infeasible_signals, "infeasible_signals")
        _share(self.agreement, "agreement")


@dataclass(frozen=True)
class PaperEvidence:
    """The paper record, net of charges (``strategy.degradation.paper_evidence``)."""

    trades: int
    #: Mean result per trade, in R.
    expectancy_r: Decimal
    #: Deepest fall of cumulative R. In R, not a percentage: a strategy has no
    #: equity of its own to take a percentage of, and R is what the
    #: validation's ``max_drawdown_r`` is in, so the approver compares like
    #: with like (E12-S10).
    max_drawdown_r: Decimal

    def __post_init__(self) -> None:
        _whole(self.trades, "trades")
        _finite(self.expectancy_r, "expectancy_r")
        _finite(self.max_drawdown_r, "max_drawdown_r")
        if self.max_drawdown_r < 0:
            raise LifecycleError(f"a drawdown is 0 or more, not {self.max_drawdown_r}")


class Verdict(StrEnum):
    DEGRADED = "DEGRADED"
    RECOVERED = "RECOVERED"
    RETIRE = "RETIRE"


@dataclass(frozen=True)
class DegradationEvidence:
    """E12-S10's verdict on a live strategy."""

    verdict: Verdict
    detail: str

    def __post_init__(self) -> None:
        if not isinstance(self.verdict, Verdict):
            raise LifecycleError(f"a verdict is one of {[v.value for v in Verdict]}")
        object.__setattr__(self, "detail", one_safe_line(str(self.detail)))


def _whole(value: object, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LifecycleError(f"{name} is a whole number from 0, not {value!r}")


def _finite(value: object, name: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise LifecycleError(f"{name} is a finite Decimal, not {value!r}")


def _share(value: object, name: str) -> None:
    _finite(value, name)
    assert isinstance(value, Decimal)
    if not Decimal(0) <= value <= Decimal(1):
        raise LifecycleError(f"{name} is 0 to 1, not {value}")


class Evidence(Protocol):
    """What each gate reads. ``None``: nothing has measured it."""

    async def validation(self, strategy_id: str) -> ValidationOutcome | None: ...
    async def shadow(self, strategy_id: str) -> ShadowEvidence | None: ...
    async def paper(self, strategy_id: str) -> PaperEvidence | None: ...
    async def degradation(self, strategy_id: str) -> DegradationEvidence | None: ...


class LifecycleStore(Protocol):
    """``common.db.repositories.StrategyLifecycleRepository``."""

    async def strategy_by_id(self, strategy_id: str) -> dict[str, Any] | None: ...
    async def change_state(
        self, strategy_id: str, *, from_state: str, to_state: str, reason: str
    ) -> bool: ...
    async def latest_validation(self, strategy_id: str) -> dict[str, Any] | None: ...


class StoredEvidence:
    """The gauntlet's runs, from ``strategy_validation``, and nothing else:
    shadow sessions, the paper record and degradation are ``None`` here, so
    their moves are refused. ``strategy.monitor.MeasuredEvidence`` extends it
    with the paper record and the degradation verdict, measured from the
    order book (E12-S10); shadow sessions have no producer yet (E12-S09)."""

    def __init__(self, store: LifecycleStore) -> None:
        self._store = store

    async def validation(self, strategy_id: str) -> ValidationOutcome | None:
        row = await self._store.latest_validation(strategy_id)
        if row is None:
            return None
        return ValidationOutcome(run_id=row["id"], passed=bool(row["passed"]), run_at=row["run_at"])

    async def shadow(self, strategy_id: str) -> ShadowEvidence | None:
        return None

    async def paper(self, strategy_id: str) -> PaperEvidence | None:
        return None

    async def degradation(self, strategy_id: str) -> DegradationEvidence | None:
        return None


@dataclass(frozen=True)
class Transition:
    strategy_id: str
    from_state: StrategyState
    to_state: StrategyState
    #: As recorded in ``strategy_state_change``: who, why, and what the gate read.
    reason: str


class LifecycleMachine:
    """Moves strategies, one checked transition at a time."""

    def __init__(
        self,
        store: LifecycleStore,
        promotion: StrategyPromotionConfig,
        *,
        evidence: Evidence | None = None,
        registry: PrimitiveRegistry = REGISTRY,
    ) -> None:
        self._store = store
        self._promotion = promotion
        self._evidence: Evidence = evidence if evidence is not None else StoredEvidence(store)
        self._registry = registry

    async def move(self, strategy_id: str, to: StrategyState, *, decision: Decision) -> Transition:
        """Check ``to`` is reachable and its gate is met, then move - only if
        the strategy is still where it was checked. Raises a
        :class:`LifecycleError` naming why not; nothing is written then."""
        if not isinstance(to, StrategyState):
            raise IllegalTransitionError(f"{to!r} is not a strategy state")
        if not isinstance(decision, Decision):
            raise LifecycleError("a move carries a Decision: who, and why")
        row = await self._store.strategy_by_id(strategy_id)
        if row is None:
            raise LifecycleError(f"no strategy {strategy_id!r}")
        record = verify_row(row, self._registry)  # a corrupt row is refused here
        frm = record.state
        if to not in TRANSITIONS[frm]:
            raise IllegalTransitionError(
                f"strategy {strategy_id} cannot go from {frm.value} to {to.value} "
                f"(STRATEGY_ENGINE 4)"
            )
        because = await self._gate(record, row, frm, to, decision)
        reason = one_safe_line(f"{decision.actor}: {decision.reason} [{because}]")
        moved = await self._store.change_state(
            strategy_id, from_state=frm.value, to_state=to.value, reason=reason
        )
        if not moved:
            raise StaleStateError(
                f"strategy {strategy_id} is no longer {frm.value}: something moved it first; "
                f"nothing was changed"
            )
        return Transition(strategy_id, frm, to, reason)

    async def _gate(
        self,
        record: StrategyRecord,
        row: Mapping[str, Any],
        frm: StrategyState,
        to: StrategyState,
        decision: Decision,
    ) -> str:
        """What the transition rests on, as one clause - or GateRefusedError."""
        sid = record.strategy_id
        if to is S.QUARANTINED:
            return "quarantined"
        if to is S.RETIRED:
            if decision.is_person:
                return "retired by a person"
            if frm is S.DEGRADED:
                verdict = await self._evidence.degradation(sid)
                if verdict is not None and verdict.verdict is Verdict.RETIRE:
                    return f"the degradation monitor: {verdict.detail}"
            raise GateRefusedError(
                f"retiring {sid} is a person's decision ({decision.actor!r} is not one); "
                f"only the degradation monitor's RETIRE verdict (E12-S10) retires a DEGRADED one"
            )
        if (frm, to) == (S.DRAFT, S.VALIDATING):
            return "submitted: the document verifies as stored"
        if frm is S.VALIDATING:
            return await self._validation_gate(sid, passed=(to is S.SHADOW))
        if (frm, to) == (S.SHADOW, S.PAPER):
            return await self._shadow_gate(sid)
        if (frm, to) == (S.PAPER, S.AWAITING_APPROVAL):
            return await self._paper_gate(sid)
        if (frm, to) == (S.AWAITING_APPROVAL, S.ACTIVE):
            return self._approval_gate(record, row)
        if (frm, to) == (S.ACTIVE, S.DEGRADED):
            if decision.is_person:
                return "degraded by a person"
            return await self._verdict_gate(sid, Verdict.DEGRADED)
        if (frm, to) == (S.DEGRADED, S.ACTIVE):
            return await self._verdict_gate(sid, Verdict.RECOVERED)
        raise GateRefusedError(f"no gate for {frm.value} -> {to.value}")  # pragma: no cover

    async def _validation_gate(self, sid: str, *, passed: bool) -> str:
        run = await self._evidence.validation(sid)
        if run is None:
            raise GateRefusedError(f"{sid} has no validation run (the gauntlet, E12-S05..S08)")
        if run.passed is not passed:
            said = "passed" if run.passed else "failed"
            raise GateRefusedError(f"{sid}'s latest validation run #{run.run_id} {said}")
        return f"validation run #{run.run_id} {'passed' if passed else 'failed'}"

    async def _shadow_gate(self, sid: str) -> str:
        ev = await self._evidence.shadow(sid)
        if ev is None:
            raise GateRefusedError(f"{sid} has no shadow record yet (shadow mode, E12-S09)")
        short = []
        if ev.sessions < self._promotion.shadow_min_sessions:
            short.append(f"{ev.sessions} sessions < {self._promotion.shadow_min_sessions}")
        if ev.agreement < SHADOW_MIN_AGREEMENT:
            short.append(f"agreement {ev.agreement} < {SHADOW_MIN_AGREEMENT}")
        if ev.infeasible_signals:
            short.append(f"{ev.infeasible_signals} infeasible signals")
        if short:
            raise GateRefusedError(f"{sid}'s shadow record is short: {'; '.join(short)}")
        return f"shadow: {ev.sessions} sessions, agreement {ev.agreement}, no infeasible signal"

    async def _paper_gate(self, sid: str) -> str:
        ev = await self._evidence.paper(sid)
        if ev is None:
            raise GateRefusedError(
                f"{sid} has no paper record that can be accounted for "
                f"(strategy.monitor.MeasuredEvidence reads it)"
            )
        short = []
        if ev.trades < self._promotion.paper_min_trades:
            short.append(f"{ev.trades} trades < {self._promotion.paper_min_trades}")
        floor = max(self._promotion.paper_min_expectancy_r, Decimal(0))
        if ev.expectancy_r < floor or ev.expectancy_r <= 0:
            short.append(f"expectancy {ev.expectancy_r}R < {floor}R")
        if short:
            raise GateRefusedError(f"{sid}'s paper record is short: {'; '.join(short)}")
        return (
            f"paper: {ev.trades} trades, expectancy {ev.expectancy_r}R, "
            f"max drawdown {ev.max_drawdown_r}R (no limit configured: the approver judges)"
        )

    @staticmethod
    def _approval_gate(record: StrategyRecord, row: Mapping[str, Any]) -> str:
        approval = row.get("approval")
        if (
            not isinstance(approval, Mapping)
            or approval.get("dsl_hash") != record.dsl_hash
            or approval.get("approved_as") != APPROVER_ROLE
        ):
            raise GateRefusedError(
                f"{record.strategy_id} awaits {APPROVER_ROLE}'s approval of this document "
                f"(BR-5): a human decision, never automatic"
            )
        return f"approved by {approval.get('approved_by')}"

    async def _verdict_gate(self, sid: str, want: Verdict) -> str:
        ev = await self._evidence.degradation(sid)
        if ev is None or ev.verdict is not want:
            got = "none" if ev is None else ev.verdict.value
            raise GateRefusedError(
                f"{sid} needs the degradation monitor's {want.value} verdict (E12-S10); "
                f"it has {got}"
            )
        return f"the degradation monitor: {ev.detail}"
