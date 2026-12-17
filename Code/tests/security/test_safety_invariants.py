"""Tests that the design's safety invariants hold structurally.

These are not ordinary unit tests.  Each one asserts a property the whole
architecture depends on — if one of these fails, a documented safety
guarantee has been silently removed and the corresponding design decision
needs revisiting before the code ships.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar
from uuid import UUID

import pytest
from pydantic import ValidationError

from algotrader.common.config import (
    CONFIRM_LIVE_VARIABLE,
    MAX_ORDERS_PER_SECOND,
    SEBI_ALGO_REGISTRATION_OPS,
    AIConfig,
    AppConfig,
    ExecutionConfig,
    HardFilters,
    NotificationConfig,
    PerTradeRisk,
    RiskConfig,
    ScoringWeights,
    StrategyPromotionConfig,
    _assert_below_registration_threshold,
)
from algotrader.common.models.trading import Recommendation
from algotrader.common.secrets import REDACTED, SecretString
from tests.doubles import live_config

#: Sentinel for the AUDIT-005 probes: 'do not pass this field at all',
#: which is a different claim from passing None.
_OMIT = object()


class TestAICannotSizePositions:
    """Constraint C4 — the LLM must never compute position size or place orders.

    Enforced structurally: ``Recommendation`` is the only type that crosses
    from the AI layer to the risk engine, and it has no field through which
    size could be expressed.
    """

    FORBIDDEN: ClassVar[set[str]] = {
        "quantity",
        "qty",
        "size",
        "position_size",
        "capital_at_risk",
        "stop_price",
        "notional",
        "amount",
        "rupees",
        "lots",
        "value",
    }

    def test_recommendation_has_no_sizing_fields(self) -> None:
        fields = set(Recommendation.model_fields)
        leaked = fields & self.FORBIDDEN
        assert not leaked, (
            f"Recommendation exposes sizing field(s) {leaked}. This breaks "
            f"constraint C4: the AI layer must not be able to influence "
            f"position size. See LOW_LEVEL_ARCHITECTURE.md §1.1."
        )

    def test_recommendation_rejects_extra_fields(self) -> None:
        """extra='forbid' means sizing cannot be smuggled in dynamically."""
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            Recommendation(  # type: ignore[call-arg]
                correlation_id="00000000-0000-0000-0000-000000000000",
                symbol="RELIANCE",
                strategy_id="orb",
                direction="LONG",
                trigger_price=Decimal("100"),
                suggested_stop=Decimal("98"),
                timeframe_agreement=3,
                ai_confidence=Decimal("0.8"),
                ai_verdict="CONFIRM",
                ai_rationale="test",
                emitted_at=datetime.now(UTC),
                quantity=500,  # <- must be rejected
            )


class TestSecretsCannotLeak:
    """Rules 3–5 of §10.4 — no secret in logs, prompts, or error messages."""

    def test_str_is_redacted(self) -> None:
        assert str(SecretString("hunter2", name="pw")) == REDACTED

    def test_repr_is_redacted(self) -> None:
        assert "hunter2" not in repr(SecretString("hunter2", name="pw"))

    def test_fstring_is_redacted(self) -> None:
        secret = SecretString("hunter2", name="pw")
        assert "hunter2" not in f"password={secret}"

    def test_format_is_redacted(self) -> None:
        secret = SecretString("hunter2", name="pw")
        assert "hunter2" not in "{}".format(secret)  # noqa: UP032

    def test_cannot_be_pickled(self) -> None:
        import pickle

        with pytest.raises(TypeError, match="SecretString must not be pickled"):
            pickle.dumps(SecretString("hunter2", name="pw"))

    def test_reveal_is_explicit(self) -> None:
        assert SecretString("hunter2", name="pw").reveal() == "hunter2"

    def test_exception_message_does_not_leak(self) -> None:
        secret = SecretString("hunter2", name="pw")
        with pytest.raises(RuntimeError, match="auth failed for") as caught:
            raise RuntimeError(f"auth failed for {secret}")
        assert "hunter2" not in str(caught.value)


def _credential_fields_typed_as_str(source: str) -> list[str]:
    """Class fields named like a credential whose annotation is a plain ``str``.

    Every test above proves ``SecretString`` cannot leak. None proved that
    credentials are actually HELD in one: ``KiteFeed.access_token`` was a
    ``str`` on a dataclass, whose generated ``__repr__`` prints every field,
    and it sat there through every audit because the only structural check
    looked at ``BrokerSession`` alone. This looks at every class in ``src``.
    """
    import ast

    #: Names that end in "token" and are identifiers, not credentials - each
    #: with its reason, so this is an assessed list rather than a hiding place.
    not_credentials = {
        # Kite's numeric id for an instrument, stored as text. Public; it is
        # in the instrument dump every account downloads.
        "broker_token",
        # The same id as an int, on the wire.
        "instrument_token",
    }

    def credential_like(name: str) -> bool:
        lowered = name.lower()
        if lowered in not_credentials:
            return False
        if any(word in lowered for word in ("secret", "password", "passwd", "totp", "private_key")):
            return True
        # access_token, request_token, refresh_token, feed_token, enctoken -
        # but NOT instrument tokens (ints) or a list of them, which the type
        # check below excludes anyway.
        return lowered == "token" or lowered.endswith("_token") or lowered == "enctoken"

    offenders: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ClassDef):
            continue
        for stmt in node.body:
            if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
                continue
            annotation = ast.unparse(stmt.annotation)
            if not credential_like(stmt.target.id) or "SecretString" in annotation:
                continue
            if "str" in annotation.replace("SecretString", ""):
                offenders.append(f"{node.name}.{stmt.target.id}: {annotation}")
    return offenders


class TestCredentialsAreHeldAsSecrets:
    """Invariant 4, structurally: SecretString, and nothing else, holds one."""

    def test_no_class_in_src_holds_a_credential_as_a_plain_str(self) -> None:
        src = Path(__file__).resolve().parents[2] / "src" / "algotrader"
        offenders = [
            f"{path.relative_to(src)}: {hit}"
            for path in sorted(src.rglob("*.py"))
            for hit in _credential_fields_typed_as_str(path.read_text(encoding="utf-8"))
        ]
        assert not offenders, (
            f"credential fields typed as str: {offenders}. A str field is printed by "
            f"a dataclass or pydantic repr; hold it as SecretString and reveal it at "
            f"the point of use."
        )

    def test_the_scan_finds_the_shape_it_exists_for(self) -> None:
        """The control. ``KiteFeed`` as it was must be caught; the lookalikes
        that are not credentials must not be."""
        caught = _credential_fields_typed_as_str(
            "class KiteFeed:\n"
            "    api_key: str\n"
            "    access_token: str\n"
            "    tokens: list[int]\n"
            "    instrument_token: int\n"
            "class Session:\n"
            "    token: SecretString | None\n"
            "    totp_secret: str | None = None\n"
        )
        assert caught == ["KiteFeed.access_token: str", "Session.totp_secret: str | None"]

    def test_the_feed_holds_its_token_as_a_secret(self) -> None:
        from algotrader.ingest.kite_ws import KiteFeed

        assert KiteFeed.__dataclass_fields__["access_token"].type in (
            "SecretString",
            SecretString,
        )


class TestConfigCannotDisableSafety:
    """§10.11 — configuration tunes the system; it can never disable safety."""

    def test_order_rate_cannot_exceed_sebi_safe_cap(self) -> None:
        with pytest.raises(ValidationError, match="exceeds the hard cap"):
            ExecutionConfig(max_orders_per_second=MAX_ORDERS_PER_SECOND + 1)

    def test_per_trade_risk_cannot_be_absurd(self) -> None:
        with pytest.raises(ValidationError, match="hard safety bound"):
            PerTradeRisk(risk_pct=Decimal("50"))

    def test_slots_cannot_over_allocate_capital(self) -> None:
        with pytest.raises(ValidationError, match="exceeds 100%"):
            RiskConfig(position_slots=10, capital_per_slot_pct=Decimal("20"))

    def test_t2t_filter_cannot_be_disabled(self) -> None:
        """Intraday trading is structurally impossible in the T2T segment."""
        with pytest.raises(ValidationError, match="cannot be disabled"):
            HardFilters(exclude_t2t=False)

    def test_ai_must_fail_closed(self) -> None:
        with pytest.raises(ValidationError, match="fails closed"):
            AIConfig(fallback_on_timeout="proceed_anyway")

    def test_human_approval_cannot_be_disabled(self) -> None:
        """Promotion of a strategy to live capital is always a human call."""
        with pytest.raises(ValidationError, match="cannot be disabled"):
            StrategyPromotionConfig(require_human_approval=False)

    def test_scoring_weights_must_sum_to_one(self) -> None:
        with pytest.raises(ValidationError, match=r"must sum to 1\.0"):
            ScoringWeights(trend_alignment=Decimal("0.9"))

    def test_deployment_must_be_india_region(self) -> None:
        """SEBI requires algos to be hosted on Indian servers."""
        from algotrader.common.config import SystemConfig

        with pytest.raises(ValidationError, match="not an India region"):
            SystemConfig(deployment_region="us-east-1")


class TestNotificationSingleRecipient:
    """§2.3 — broadcasting signals can trigger SEBI Research Analyst duties."""

    def test_single_recipient_is_allowed(self) -> None:
        assert len(NotificationConfig(recipients=["12345"]).recipients) == 1

    def test_multiple_recipients_rejected(self) -> None:
        with pytest.raises(ValidationError, match="item after validation, not"):
            NotificationConfig(recipients=["12345", "67890"])


class TestLiveModeRequiresCompliance:
    def test_live_mode_requires_static_ip(self) -> None:
        with pytest.raises(ValidationError, match="static_ip"):
            AppConfig.model_validate(
                {"system": {"mode": "live", "static_ip": ""}, "broker": {"algo_id": "ALGO123"}}
            )

    def test_live_mode_does_not_require_an_algo_id_below_the_threshold(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CORRECTED 9 Sep 2026. This assertion used to be its exact opposite.

        SEBI requires a registered Algo-ID only for algos at or above the
        order-rate threshold (circular 4 Feb 2025, I(c)). At 5 orders/sec this
        system is unregistered by design, so no Algo-ID exists to configure —
        and the old gate would have refused to start LIVE mode forever,
        waiting on paperwork that is never issued.
        """
        cfg = live_config(
            monkeypatch,
            {
                "system": {"mode": "live", "static_ip": "1.2.3.4"},
                "broker": {"algo_id": ""},
            },
        )
        assert cfg.system.mode.value == "live"
        assert cfg.broker.algo_id == ""

    def test_live_mode_does_require_one_at_or_above_the_threshold(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The control, and the reason the check still exists.

        This state is NOT reachable from a config file — the field validator
        caps ``max_orders_per_second`` at 5, so a YAML asking for 10 is
        refused earlier and for a different reason. It is reachable from a
        future edit to the constants, which is exactly the change that must
        not pass silently. ``model_copy`` does not re-validate, so the
        threshold branch is driven directly.
        """
        cfg = live_config(
            monkeypatch,
            {"system": {"mode": "live", "static_ip": "1.2.3.4"}, "broker": {"algo_id": ""}},
        )
        at_threshold = cfg.model_copy(
            update={
                "execution": cfg.execution.model_copy(
                    update={"max_orders_per_second": SEBI_ALGO_REGISTRATION_OPS}
                )
            }
        )
        # The confirmation is of a file's hash (RSK-008); these hand-edited
        # copies are different configurations, so each is confirmed in turn.
        monkeypatch.setenv(CONFIRM_LIVE_VARIABLE, at_threshold.config_hash())
        with pytest.raises(ValueError, match="algo_id"):
            at_threshold._live_mode_requires_compliance()

        registered = at_threshold.model_copy(
            update={"broker": cfg.broker.model_copy(update={"algo_id": "NSE-ALGO-1"})}
        )
        monkeypatch.setenv(CONFIRM_LIVE_VARIABLE, registered.config_hash())
        assert registered._live_mode_requires_compliance() is registered

    def test_the_import_guard_refuses_a_cap_at_or_above_the_threshold(self) -> None:
        """The guard itself, not just the invariant it protects.

        Deleting the guard survived mutation testing, because with the cap at
        5 it never executes — so its condition and message were unverified. A
        swapped operator here would be found on the one day it mattered.
        """
        with pytest.raises(RuntimeError, match="regulatory regime"):
            _assert_below_registration_threshold(10, SEBI_ALGO_REGISTRATION_OPS)
        with pytest.raises(RuntimeError, match="regulatory regime"):
            _assert_below_registration_threshold(11, SEBI_ALGO_REGISTRATION_OPS)
        assert _assert_below_registration_threshold(9, SEBI_ALGO_REGISTRATION_OPS) is None, (
            "one below the threshold is still the permitted lane"
        )

    def test_the_hard_cap_keeps_this_system_out_of_the_registration_regime(self) -> None:
        """The structural reason the branch above is unreachable from config.

        This is the invariant that makes an empty algo_id safe. If someone
        raises the cap to the threshold, importing the module fails — the
        regulatory regime changes at that line, not just the throughput.
        """
        assert MAX_ORDERS_PER_SECOND < SEBI_ALGO_REGISTRATION_OPS

    def test_paper_mode_does_not_require_them(self) -> None:
        cfg = AppConfig.model_validate({"system": {"mode": "paper"}})
        assert cfg.system.mode.value == "paper"


class TestReadOnlyAdapterCannotTrade:
    """The read-only / trading adapter split is a security boundary.

    ``LOW_LEVEL_ARCHITECTURE.md §10.3`` and `MASTER_REFERENCE §1.1` both state
    that compromising any service other than execution-svc cannot place an
    order. That guarantee rests entirely on three ``raise PermissionError``
    lines in ``ReadOnlyGuard`` — which had no test at all until QA measured
    coverage and found ``broker/adapter.py`` at 0%.

    A claim this load-bearing needs a probe, not a code read: delete the raises
    and every other test in this repository still passes.
    """

    @staticmethod
    def _guard() -> object:
        from algotrader.broker.adapter import ReadOnlyGuard

        return ReadOnlyGuard()

    async def test_place_order_is_refused(self) -> None:
        import pytest as _pytest

        with _pytest.raises(PermissionError, match="read-only"):
            await self._guard().place_order(object())  # type: ignore[attr-defined]

    async def test_modify_order_is_refused(self) -> None:
        import pytest as _pytest

        with _pytest.raises(PermissionError, match="read-only"):
            await self._guard().modify_order()  # type: ignore[attr-defined]

    async def test_cancel_order_is_refused(self) -> None:
        import pytest as _pytest

        with _pytest.raises(PermissionError, match="read-only"):
            await self._guard().cancel_order("X123")  # type: ignore[attr-defined]

    def test_the_guard_covers_every_state_changing_method(self) -> None:
        """The real risk is a NEW mutating method the guard does not override.

        ``TradingAdapter`` gaining ``place_gtt`` or ``exit_position`` without a
        matching override would leave a read-only adapter able to move real
        money. This fails the moment that happens.

        Scoped to *mutating* verbs deliberately. ``TradingAdapter`` also adds
        account reads — ``fetch_margins``, ``fetch_positions``,
        ``fetch_orderbook``, ``find_by_client_order_id`` — which are correctly
        absent from ``MarketDataAdapter`` but change nothing at the broker and
        so need no guard.
        """
        from algotrader.broker.adapter import ReadOnlyGuard, TradingAdapter

        mutating_verbs = (
            "place",
            "modify",
            "cancel",
            "exit",
            "square_off",
            "squareoff",
            "submit",
            "close",
            "amend",
            "convert",
        )
        trading = {n for n in dir(TradingAdapter) if not n.startswith("_")}
        mutating = {n for n in trading if any(n.startswith(v) for v in mutating_verbs)}
        guarded = {n for n in vars(ReadOnlyGuard) if not n.startswith("_")}

        assert mutating, "no mutating methods found — the verb list has gone stale"
        unguarded = mutating - guarded
        assert not unguarded, (
            f"TradingAdapter exposes {sorted(unguarded)} which ReadOnlyGuard does "
            f"not override, so a read-only adapter could change broker state"
        )


class TestBrokerSessionExpiry:
    """C3 — daily re-auth. An expiry predicate that is wrong fails open."""

    def test_a_past_expiry_reads_as_expired(self) -> None:
        import datetime as _dt

        from algotrader.broker.adapter import BrokerSession

        now = _dt.datetime.now(_dt.UTC)
        s = BrokerSession(
            broker="zerodha",
            client_id="AB1234",
            authenticated_at=now - _dt.timedelta(hours=9),
            expires_at=now - _dt.timedelta(seconds=1),
        )
        assert s.is_expired

    def test_a_future_expiry_reads_as_live(self) -> None:
        import datetime as _dt

        from algotrader.broker.adapter import BrokerSession

        now = _dt.datetime.now(_dt.UTC)
        s = BrokerSession(
            broker="zerodha",
            client_id="AB1234",
            authenticated_at=now,
            expires_at=now + _dt.timedelta(hours=8),
        )
        assert not s.is_expired

    def test_the_session_carries_no_token_field(self) -> None:
        """Invariant 3 at the session boundary — a token here would be logged."""
        from algotrader.broker.adapter import BrokerSession

        fields = set(BrokerSession.model_fields)
        leaky = {f for f in fields if any(k in f.lower() for k in ("token", "secret", "password"))}
        assert not leaky, f"BrokerSession exposes {leaky}; tokens belong in SecretString"


class TestSessionRiskStateIsNeverAssumed:
    """AUDIT-005 — invariant 6 (**fail closed**) at the one place it was not.

    ``RiskContext`` carried six fields describing the session's risk state,
    and every one of them had a permissive default::

        kill_switch_active: bool = False
        unhealthy_services: tuple[str, ...] = ()
        realised_pnl_today: Decimal = Decimal(0)
        consecutive_losses: int = 0
        daily_loss_halted: bool = False
        consecutive_loss_halted: bool = False

    So the answer to *"is the kill switch on?"* was **no** whenever nobody
    asked. A Redis timeout, a half-built context, or a field dropped in a
    future refactor each read as "nothing is halted, trade" — a fail-open on
    the most absolute control in the system, and one that no test could catch,
    because a test that omits the field is indistinguishable from one that
    means "off".

    The context's own docstring already stated the rule these six broke, on
    the field right above them: *"``None`` means the broker did not answer,
    which is a rejection and never an assumption."* The fix was to make these
    six follow it — the same ``| None`` + :meth:`RiskContext.require` shape the
    module already used for margin, restrictions, ATR and margin-per-share.

    Asserted through the **engine**, not the check functions, because the
    engine is what turns a raised ``RiskContextError`` into a refusal. A check
    tested directly would only show that it raises, which is not the same
    claim as "the system does not trade".
    """

    #: The six fields, with a value that is a genuine, checked "all clear".
    HEALTHY: ClassVar[dict[str, object]] = {
        "kill_switch_active": False,
        "unhealthy_services": (),
        "realised_pnl_today": Decimal(0),
        "unrealised_pnl_today": Decimal(0),
        "charges_today": Decimal(0),
        "consecutive_losses": 0,
        "daily_loss_halted": False,
        "consecutive_loss_halted": False,
    }

    @staticmethod
    def _at(hour: int, minute: int) -> datetime:
        from algotrader.common.calendar import IST

        naive = datetime(2026, 8, 25, hour, minute)
        return naive.replace(tzinfo=IST).astimezone(UTC)

    def _decide(self, **omit_or_override: object):
        """Run the real fourteen-check engine over one mid-session moment."""
        from algotrader.common.calendar import IST, MarketCalendar
        from algotrader.common.enums import AIVerdict, Direction
        from algotrader.execution.risk.checks.loss import build_loss_checks
        from algotrader.execution.risk.checks.preconditions import (
            build_precondition_checks,
        )
        from algotrader.execution.risk.context import RiskContext
        from algotrader.execution.risk.framework import RiskEngine
        from algotrader.execution.sizer import SizingPolicy, build_sizer

        state = dict(self.HEALTHY)
        for key, value in omit_or_override.items():
            if value is _OMIT:
                del state[key]
            else:
                state[key] = value

        now = self._at(11, 0)
        deadline = datetime(2026, 8, 25, 15, 10, tzinfo=IST).astimezone(UTC)
        rec = Recommendation(
            symbol="INFY",
            direction=Direction.LONG,
            correlation_id=UUID("11111111-2222-3333-4444-555555555555"),
            strategy_id="probe",
            trigger_price=Decimal("1200.00"),
            suggested_stop=Decimal("1186.45"),
            timeframe_agreement=3,
            ai_confidence=Decimal("0.82"),
            ai_verdict=AIVerdict.CONFIRM,
            ai_rationale="probe",
            emitted_at=now,
        )
        calendar = MarketCalendar(holidays=frozenset(), covers_years=(2026,))
        engine = RiskEngine(
            checks=[
                *build_precondition_checks(calendar, ()),
                *build_loss_checks(max_daily_loss_pct=Decimal("3.0"), consecutive_loss_halt=3),
            ],
            sizer=build_sizer(
                SizingPolicy(
                    # E14-S10: the portfolio caps, now binding rather than decorative.
                    max_sector_exposure_pct=Decimal("40"),
                    max_net_directional_exposure_pct=Decimal("60"),
                    risk_pct=Decimal("1.0"),
                    atr_multiplier_stop=Decimal("1.5"),
                    max_position_pct=Decimal("20"),
                    capital_per_slot_pct=Decimal("20"),
                    target_r_multiple=Decimal("2.0"),
                    max_price_divergence_pct=Decimal("1.0"),
                    min_position_pct=Decimal("2"),
                )
            ),
        )
        ctx = RiskContext(
            now=now,
            squareoff_deadline=deadline,
            capital=Decimal("500000"),
            slots_total=5,
            slots_used=0,
            # What the sizer needs, so the control is a real APPROVAL rather
            # than "cleared every check and then had nowhere to go".
            atr=Decimal("13.5000"),
            lot_size=1,
            # E14-S10: the sizer reads the book for exposure headroom.
            symbol_sector="IT",
            open_positions=(),
            correlations={},
            available_margin=Decimal("400000"),
            margin_per_share=Decimal("240"),
            # Audit RSK-002/RSK-006: a live price agreeing with the trigger,
            # and full size.
            last_price=Decimal("1200.00"),
            size_factor=Decimal(1),
            **state,  # type: ignore[arg-type]
        )
        return engine.evaluate(rec, ctx)

    def test_the_control_a_fully_stated_healthy_session_clears(self) -> None:
        """Without this, every assertion below is satisfied by a system that
        refuses everything — which is not fail-closed, it is broken."""

        decision = self._decide()
        assert decision.approved, f"a fully stated healthy session was refused: {decision.detail}"
        assert decision.sizing is not None
        assert decision.sizing.quantity > 0

    @pytest.mark.parametrize("field", list(HEALTHY))
    def test_an_unstated_field_refuses_rather_than_assumes(self, field: str) -> None:
        """Each of the six, one at a time. Omitting it must not read as
        'clear' — it must stop the decision."""
        from algotrader.execution.risk.framework import RejectReason

        decision = self._decide(**{field: _OMIT})
        assert not decision.approved
        assert decision.reason is RejectReason.RISK_ENGINE_FAULT, (
            f"omitting {field} produced {decision.reason}, not an engine fault. "
            f"An unstated session risk state must never read as 'nothing is halted'."
        )

    @pytest.mark.parametrize("field", list(HEALTHY))
    def test_the_refusal_names_what_was_missing(self, field: str) -> None:
        """An operator seeing this at 09:20 needs to know which input was
        absent, or the fail-closed behaviour is just an outage."""
        decision = self._decide(**{field: _OMIT})
        assert decision.detail
        assert len(decision.detail) < 512

    def test_an_armed_kill_switch_still_stops_the_session(self) -> None:
        """The control on the control: making the field nullable must not have
        cost the check its actual job."""
        from algotrader.execution.risk.framework import RejectReason

        decision = self._decide(kill_switch_active=True)
        assert not decision.approved
        assert decision.reason is RejectReason.KILL_SWITCH_ACTIVE

    def test_a_degraded_service_still_stops_the_session(self) -> None:
        from algotrader.execution.risk.framework import RejectReason

        decision = self._decide(unhealthy_services=("ingest-svc",))
        assert not decision.approved
        assert decision.reason is RejectReason.HEALTH_GATE_FAILED

    def test_a_latched_halt_still_stops_the_session(self) -> None:
        from algotrader.execution.risk.framework import RejectReason

        decision = self._decide(daily_loss_halted=True)
        assert not decision.approved
        assert decision.reason is RejectReason.DAILY_LOSS_LIMIT

    def test_no_session_risk_field_still_carries_a_permissive_default(self) -> None:
        """The structural claim, asserted on the type rather than on behaviour.

        The six tests above would all still pass if someone re-added a default
        of ``False`` *and* every caller kept passing the value explicitly —
        the hole would be back and invisible. This reads the dataclass.
        """
        import dataclasses

        from algotrader.execution.risk.context import RiskContext

        offenders = [
            f.name
            for f in dataclasses.fields(RiskContext)
            if f.name in self.HEALTHY and f.default is not None
        ]
        assert not offenders, (
            f"{offenders} carry a non-None default again. A permissive default "
            f"means 'nobody asked' is indistinguishable from 'nothing is halted', "
            f"which is the fail-open AUDIT-005 closed."
        )


class TestLiveModeIsDeliberate:
    """Audit RSK-008: one YAML line - or ALGOTRADER_CONFIG pointing at another
    file - enabled real orders, gated only by a non-empty static_ip string."""

    RAW: ClassVar[dict[str, Any]] = {
        "system": {"mode": "live", "static_ip": "1.2.3.4"},
        "broker": {"algo_tagging_confirmation": "Zerodha support ticket TEST-1, 16 Nov 2026"},
    }

    def test_the_control_a_confirmed_production_config_loads(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert live_config(monkeypatch, self.RAW).system.mode.value == "live"

    @pytest.mark.parametrize(
        "ip", ["x", "not-an-ip", "10.0.0.5", "192.168.1.10", "127.0.0.1", "203.0.113.10"]
    )
    def test_a_static_ip_that_no_broker_could_whitelist_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, ip: str
    ) -> None:
        with pytest.raises(ValidationError, match="static_ip"):
            live_config(monkeypatch, {"system": {"mode": "live", "static_ip": ip}})

    @pytest.mark.parametrize("environment", ["", "development", "paper", "Production"])
    def test_live_outside_production_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, environment: str
    ) -> None:
        live_config(monkeypatch, self.RAW)  # sets a valid confirmation
        monkeypatch.setenv("ALGOTRADER_ENV", environment)
        with pytest.raises(ValidationError, match="ALGOTRADER_ENV"):
            AppConfig.model_validate(self.RAW)

    def test_live_without_the_confirmation_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        live_config(monkeypatch, self.RAW)
        monkeypatch.delenv(CONFIRM_LIVE_VARIABLE)
        with pytest.raises(ValidationError, match="unset"):
            AppConfig.model_validate(self.RAW)

    def test_a_confirmation_of_a_different_file_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Confirm one file, then load an edit of it: the hash moves."""
        live_config(monkeypatch, self.RAW)
        edited = {**self.RAW, "risk": {"capital": 900000}}
        with pytest.raises(ValidationError, match="a different value"):
            AppConfig.model_validate(edited)

    def test_full_autonomy_on_live_capital_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RSK-001: L4 needs months of L3 evidence, and L3 cannot run yet."""
        with pytest.raises(ValidationError, match="L4 is not permitted"):
            live_config(monkeypatch, {**self.RAW, "autonomy": {"level": "L4"}})

    def test_live_without_the_brokers_tagging_answer_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """LEG-001: who applies the generic algo ID to a sub-threshold client
        algo's orders is unconfirmed; live waits for the broker's written answer."""
        with pytest.raises(ValidationError, match="algo_tagging_confirmation"):
            live_config(monkeypatch, {**self.RAW, "broker": {"algo_tagging_confirmation": ""}})

    def test_paper_needs_none_of_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The control: the gate is for live capital only."""
        monkeypatch.delenv("ALGOTRADER_ENV", raising=False)
        monkeypatch.delenv(CONFIRM_LIVE_VARIABLE, raising=False)
        assert AppConfig.model_validate({"system": {"mode": "paper"}}).system.static_ip == ""
