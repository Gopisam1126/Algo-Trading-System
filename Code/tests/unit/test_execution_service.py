"""E15-S13: the execution service, one acceptance criterion at a time.

The risk engine here is the production one - fourteen checks through the
factory - and so are the gateway, the position manager, the slot allocator and
the halt controller. The doubles stand in only for I/O: the broker, the order
table, Redis and the database reads, each answering from configured facts.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from kiteconnect import KiteConnect

from algotrader.broker.adapter import (
    AmbiguousOrderError,
    BrokerPosition,
    MarginSnapshot,
    OrderRejectedError,
    RateLimitError,
    Venue,
    venue_of,
    venue_of_all,
)
from algotrader.broker.kite.trading import KiteTradingAdapter
from algotrader.broker.paper import PaperKite, trading_client, venue_for
from algotrader.common.audit import AuditEntry
from algotrader.common.calendar import MarketCalendar, load_holidays_with_status
from algotrader.common.config import AppConfig
from algotrader.common.enums import (
    AIVerdict,
    Direction,
    OrderIntent,
    RejectReason,
    Side,
    SystemMode,
)
from algotrader.common.events.envelope import Envelope
from algotrader.common.events.stream import Delivery
from algotrader.common.metrics import reset_metrics_for_testing
from algotrader.common.models.trading import OrderRequest, Recommendation
from algotrader.execution import reconciliation as rec_mod
from algotrader.execution.gateway import GatewayPolicy, OrderGateway, client_order_id
from algotrader.execution.halt import HaltController, HaltReason
from algotrader.execution.positions import PositionManager, UnverifiedPosition
from algotrader.execution.protective_stop import ProtectiveStop
from algotrader.execution.risk.checks import all_check_ids
from algotrader.execution.service import ExecutionService, Outcome, VenueMismatchError
from algotrader.execution.session_context import NoProducerYet
from tests.doubles import CountingLimiter, Unreachable, live_config, nse_equity_tick, on_venue

# 10:30 IST on an ordinary Tuesday.
NOW = dt.datetime(2026, 8, 25, 5, 0, tzinfo=dt.UTC)
#: INFY around Rs 1,200: NSE tick 0.10 (audit NR-006).
TICK = nse_equity_tick(Decimal("1200"))
TRADE_DATE = dt.date(2026, 8, 25)
CLEAN = {"is_t2t": False, "is_asm": False, "is_gsm": False, "is_fno_ban": False}


@pytest.fixture(autouse=True)
def _fresh_metrics() -> None:
    reset_metrics_for_testing()


def _calendar() -> MarketCalendar:
    path = Path(__file__).resolve().parents[2] / "config" / "nse_holidays.yaml"
    status = load_holidays_with_status(str(path))
    return MarketCalendar(status.dates, covers_years=status.covers_years)


# ---------------------------------------------------------------------------
# Doubles: I/O only
# ---------------------------------------------------------------------------


class FakeRedis:
    """What SlotManager, the lock helpers and HaltController use."""

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}

    async def set(self, key: str, value: str, *, nx: bool = False, px: int | None = None, **_):
        if nx and key in self.strings:
            return None
        self.strings[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.strings.get(key)

    async def delete(self, key: str) -> int:
        return 1 if self.strings.pop(key, None) is not None else 0

    async def exists(self, key: str) -> int:
        return 1 if key in self.strings else 0

    async def eval(self, script: str, numkeys: int, *args: Any) -> int:
        key, holder = str(args[0]), str(args[1])
        if "DEL" in script and self.strings.get(key) == holder:
            del self.strings[key]
            return 1
        return 0


class Placer:
    """The broker's order calls. Records what the service had done BEFORE each."""

    def __init__(self, service_ref: dict[str, Any]) -> None:
        self.ref = service_ref
        self.submitted: list[OrderRequest] = []
        self.plan_at_send: list[Any] = []
        self.pending_at_send: list[bool] = []
        self.raises: Exception | None = None
        self.found: Any = None
        self.release: asyncio.Event | None = None
        self.events: list[str] | None = None

    async def place_order(self, request: OrderRequest) -> str:
        service: ExecutionService = self.ref["service"]
        self.plan_at_send.append(service._manager.plan_for(request.client_order_id))
        self.pending_at_send.append(request.client_order_id in service.pending)
        if self.events is not None:
            self.events.append("send-start")
        if self.release is not None:
            await self.release.wait()
        if self.events is not None:
            self.events.append("send-end")
        if self.raises is not None:
            raise self.raises
        self.submitted.append(request)
        return f"B-{len(self.submitted)}"

    async def find_by_client_order_id(self, cid: str):
        return self.found

    async def cancel_order(self, broker_order_id: str) -> None:
        return None


class Orders:
    """The orders table: TX1, TX2, the rejection record, the lookup."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.fail_insert: Exception | None = None
        self.fail_find = False

    async def insert_submitting(self, order: dict[str, Any]) -> int:
        if self.fail_insert is not None:
            raise self.fail_insert
        self.rows[order["client_order_id"]] = {**order, "status": "SUBMITTING"}
        return len(self.rows)

    async def attach_broker_id(self, cid: str, broker_order_id: str) -> None:
        self.rows[cid].update(status="SUBMITTED", broker_order_id=broker_order_id)

    async def mark_rejected(self, cid: str, *, reason: str | None) -> None:
        self.rows[cid]["status"] = "REJECTED"

    async def find_by_client_order_id(self, cid: str) -> dict[str, Any] | None:
        if self.fail_find:
            raise ConnectionError("the orders table is unreachable")
        row = self.rows.get(cid)
        return None if row is None else dict(row)


class Store:
    """The context reads, and the positions table the book restores from."""

    def __init__(self) -> None:
        self.profiles: dict[str, dict[str, Any]] = {
            s: {"sector": sector, "lot_size": 1}
            for s, sector in (("INFY", "IT"), ("TCS", "IT"), ("SBIN", "BANKS"))
        }
        self.status: dict[str, dict[str, Any]] = {
            "INFY": {**CLEAN, "is_cas_stock": False},
            "TCS": {**CLEAN, "is_cas_stock": True},
            "SBIN": {**CLEAN, "is_cas_stock": False},
        }
        self.open_rows: list[dict[str, Any]] = []
        self.fail_restore = False
        #: The registered strategies' states (RSK-006). The default strategy is
        #: ACTIVE; a test about state sets its own.
        self.states: dict[str, str] = {"orb_long_v1": "ACTIVE"}
        self.fail_state = False
        #: Today's orders - the day ledger's input (RSK-004/RSK-005).
        self.orders: list[dict[str, Any]] = []

    async def closed_since(self, since: dt.datetime) -> list[dict[str, Any]]:
        return []

    async def open_position_rows(self) -> list[dict[str, Any]]:
        """E15-S15: the rows tomorrow's restore would read."""
        return [dict(r) for r in self.open_rows if r.get("status") != "CLOSED"]

    async def orders_since(self, since: dt.datetime) -> list[dict[str, Any]]:
        return [dict(o) for o in self.orders]

    async def strategy_state(self, strategy_id: str) -> str | None:
        if self.fail_state:
            raise ConnectionError("the strategy table is unreachable")
        return self.states.get(strategy_id)

    async def occupied_slots(self) -> set[int]:
        return {int(r["slot_index"]) for r in self.open_rows}

    async def profile(self, symbol: str) -> dict[str, Any] | None:
        return self.profiles.get(symbol)

    async def daily_status(self, symbol: str, trade_date: dt.date) -> dict[str, Any] | None:
        return self.status.get(symbol)

    # PositionStore
    async def open_position(self, position: dict[str, Any]) -> int:
        self.open_rows.append(dict(position))
        return len(self.open_rows)

    async def open_positions(self) -> list[dict[str, Any]]:
        if self.fail_restore:
            raise ConnectionError("positions table unreachable")
        return [dict(r) for r in self.open_rows]

    async def close_position(self, position_id: int, **kwargs: Any) -> None:
        return None


class Mirror:
    async def write(self, symbol: str, snapshot: Any) -> None:
        return None

    async def clear(self, symbol: str) -> None:
        return None


class Margins:
    async def fetch_margins(self) -> MarginSnapshot:
        return MarginSnapshot(
            available_cash=Decimal("400000"),
            available_margin=Decimal("400000"),
            used_margin=Decimal("0"),
            fetched_at=NOW,
        )


class Facts:
    """Every live input known - the shape a fully wired system would supply."""

    async def unhealthy_services(self, *, now: dt.datetime) -> tuple[str, ...] | None:
        return ()

    async def atr(self, symbol: str, *, strategy_id: str, now: dt.datetime) -> Decimal | None:
        return Decimal("12.5")

    async def margin_per_share(self, symbol, price, *, direction, now):
        return Decimal("240")

    async def correlations(self, symbol, against, *, now):
        return {s: Decimal("0.1") for s in against}

    async def last_price(self, symbol: str, *, now: dt.datetime) -> Decimal | None:
        # The market agrees with the trigger (`_rec`), so the RSK-002 guard
        # passes; TestTheTriggerIsCheckedAgainstTheMarket moves it.
        return Decimal("1200.00")


class Account:
    """What the reconciler reads - here, for the end-of-day verdict (E15-S15)."""

    def __init__(self) -> None:
        self.positions: list[Any] = []
        self.orderbook: list[Any] = []

    async def fetch_orderbook(self) -> list[Any]:
        return list(self.orderbook)

    async def fetch_positions(self) -> list[Any]:
        return list(self.positions)

    def order_key(self, client_order_id: str) -> str:
        return client_order_id[:20]


class Reconciler:
    """Records what the book held, and whether a signal was mid-flight, per cycle."""

    def __init__(self, service_ref: dict[str, Any]) -> None:
        self.ref = service_ref
        self.cycles: list[dict[str, Any]] = []
        self.raises: Exception | None = None
        self.events: list[str] | None = None
        self.broker = Account()
        #: Whether the service's lock was held during each cycle.
        self.locked: list[bool] = []

    async def run_cycle(self, *, now: dt.datetime) -> rec_mod.CycleReport:
        service: ExecutionService = self.ref["service"]
        if self.events is not None:
            self.events.append("cycle")
        self.locked.append(service._guard.locked())
        self.cycles.append(
            {
                "now": now,
                "book": sorted(t.position.symbol for t in service._manager.open_positions()),
            }
        )
        if self.raises is not None:
            raise self.raises
        return rec_mod.CycleReport(cycle_id=uuid4(), at=now)


class Holdings:
    """The broker's net positions, for the square-off timer's holding check."""

    def __init__(self) -> None:
        self.positions: list[Any] = []

    async def fetch_positions(self) -> list[Any]:
        return list(self.positions)


class Emergency:
    """ProtectiveStop.exit_now, recorded."""

    def __init__(self) -> None:
        self.exits: list[tuple[Any, str]] = []

    async def exit_now(self, target, *, trade_date, now, because) -> None:
        self.exits.append((target, because))


class Clock:
    def __init__(self, now: dt.datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> dt.datetime:
        return self.now


class Harness:
    def __init__(
        self,
        *,
        mode: SystemMode = SystemMode.PAPER,
        slots: int = 5,
        facts: Any = None,
        limiter: Any = None,
        autonomy: str = "L4",
        approval: bool = False,
        monkeypatch: pytest.MonkeyPatch | None = None,
    ) -> None:
        # L4 with no per-trade approval is the one configuration that places
        # orders today (audit RSK-001; execution/autonomy.py) - and only in
        # PAPER. The shipped defaults (L1, approval required) place nothing,
        # which TestAutonomyLadderIsEnforced asserts on its own.
        overrides: dict[str, Any] = {
            "system": {"mode": mode},
            # A correlation cap above the slot count is refused (RSK-009).
            "risk": {
                "position_slots": slots,
                "portfolio": {"max_correlated_positions": min(2, slots)},
            },
            "autonomy": {"level": autonomy},
            "notifications": {"require_approval_before_entry": approval},
        }
        if mode is SystemMode.LIVE:
            assert monkeypatch is not None, "a LIVE harness needs monkeypatch (RSK-008)"
            overrides["system"]["static_ip"] = "1.2.3.4"
            self.config = live_config(monkeypatch, overrides)
        else:
            self.config = AppConfig(**overrides)
        self.ref: dict[str, Any] = {}
        self.redis = FakeRedis()
        self.halts = HaltController(self.redis)  # type: ignore[arg-type]
        self.placer = Placer(self.ref)
        self.orders = Orders()
        self.store = Store()
        self.gateway = OrderGateway(
            self.placer,
            policy=GatewayPolicy(algo_id=None, market_protection=Decimal("-1")),
            store=self.orders,
        )
        venue = venue_for(mode)
        self.margins = Margins()
        self.manager = PositionManager(
            protector=Unreachable(venue),  # type: ignore[arg-type]
            store=self.store,
            mirror=Mirror(),
            calendar=_calendar(),
        )
        self.reconciler = Reconciler(self.ref)
        self.holdings = Holdings()
        self.emergency = Emergency()
        # Audit NR-002: each double stands for this mode's account.
        on_venue(venue, self.placer, self.reconciler, self.holdings, self.emergency, self.margins)
        self.clock = Clock()
        self.audit: list[AuditEntry] = []
        self.service = ExecutionService(
            config=self.config,
            calendar=_calendar(),
            gateway=self.gateway,
            manager=self.manager,
            reconciler=self.reconciler,  # type: ignore[arg-type]
            protector=self.emergency,
            broker=self.holdings,
            halts=self.halts,
            margins=self.margins,
            store=self.store,
            orders=self.orders,
            redis=self.redis,  # type: ignore[arg-type]
            facts=facts or Facts(),
            clock=self.clock,
            audit=self._write,
        )
        self.ref["service"] = self.service

    async def _write(self, entry: AuditEntry) -> None:
        self.audit.append(entry)

    def execution_rows(self) -> list[tuple[str, str | None]]:
        return [(e.outcome, e.reason_code) for e in self.audit if e.stage == "EXECUTION"]

    async def started(self) -> Harness:
        await self.service.start()
        return self


def _rec(
    symbol: str = "INFY",
    *,
    verdict: AIVerdict = AIVerdict.CONFIRM,
    emitted_at: dt.datetime = NOW,
    direction: Direction = Direction.LONG,
    confidence: str = "0.82",
    agreement: int = 3,
    strategy_id: str = "orb_long_v1",
) -> Recommendation:
    return Recommendation(
        correlation_id=uuid4(),
        symbol=symbol,
        strategy_id=strategy_id,
        direction=direction,
        trigger_price=Decimal("1200.00"),
        suggested_stop=Decimal("1186.45") if direction is Direction.LONG else Decimal("1213.55"),
        timeframe_agreement=agreement,
        ai_confidence=Decimal(confidence),
        ai_verdict=verdict,
        ai_rationale="probe",
        emitted_at=emitted_at,
    )


def _cid(rec: Recommendation) -> str:
    return client_order_id(
        correlation_id=rec.correlation_id,
        symbol=rec.symbol,
        side=Side.BUY if rec.direction is Direction.LONG else Side.SELL,
        intent=OrderIntent.ENTRY,
        trade_date=TRADE_DATE,
    )


def _open_row(symbol: str = "SBIN", slot: int = 0) -> dict[str, Any]:
    return {
        "position_id": 1,
        "correlation_id": uuid4(),
        "symbol": symbol,
        "strategy_id": "orb_long_v1",
        "slot_index": slot,
        "direction": "LONG",
        "quantity": 50,
        "entry_price": Decimal("800.0000"),
        "stop_price": Decimal("790.0000"),
        "target_price": None,
        "opened_at": NOW,
        "squareoff_deadline": dt.datetime(2026, 8, 25, 9, 45, tzinfo=dt.UTC),
        "status": "OPEN",
    }


# ---------------------------------------------------------------------------
# The engine is the production one
# ---------------------------------------------------------------------------


class TestTheEngineIsTheFactorys:
    def test_all_fourteen_checks_run_in_canonical_order(self) -> None:
        assert Harness().service.check_ids == all_check_ids()

    def test_there_is_no_way_to_hand_the_service_an_engine(self) -> None:
        """QA-VER-01: `RiskEngine(checks=[])` approves everything. The service
        builds its engine itself, so no caller can supply that one."""
        import inspect

        params = inspect.signature(ExecutionService.__init__).parameters
        assert not {"engine", "risk_engine", "checks"} & set(params)


# ---------------------------------------------------------------------------
# AC1 (component) - an approval is sent with its plan already registered
# ---------------------------------------------------------------------------


class TestAc1AnApprovalIsSentWithItsPlan:
    async def test_an_approved_signal_is_submitted(self) -> None:
        h = await Harness().started()
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.SUBMITTED, result.detail
        assert [r.symbol for r in h.placer.submitted] == ["INFY"]
        assert result.client_order_id == _cid(rec)

    async def test_the_plan_and_pending_slot_exist_before_the_broker_is_called(self) -> None:
        """S12 constraint 1: a MARKET entry can fill before submit() returns."""
        h = await Harness().started()
        await h.service.handle(_rec())
        assert h.placer.plan_at_send[0] is not None
        assert h.placer.pending_at_send == [True]

    async def test_the_plan_carries_the_engines_sizing_the_slot_and_the_cas_flag(self) -> None:
        h = await Harness().started()
        rec = _rec("TCS")
        result = await h.service.handle(rec)
        plan = h.manager.plan_for(_cid(rec))
        assert plan is not None
        assert plan.is_cas_stock is True, "CAS comes from instrument_daily_status"
        assert plan.slot_index == result.slot_index == 0
        assert plan.strategy_id == "orb_long_v1"
        assert h.placer.submitted[0].quantity == plan.sizing.quantity

    async def test_the_approval_and_the_submission_are_both_audited(self) -> None:
        h = await Harness().started()
        await h.service.handle(_rec())
        stages = [(e.stage, e.outcome) for e in h.audit]
        assert ("risk_approved", "approved") in stages
        assert ("EXECUTION", "SUBMITTED") in stages

    async def test_an_in_flight_entry_holds_its_symbol(self) -> None:
        h = await Harness().started()
        await h.service.handle(_rec("INFY"))
        second = await h.service.handle(_rec("INFY"))
        assert second.outcome is Outcome.REJECTED
        assert second.reason is RejectReason.ALREADY_HOLDING
        assert len(h.placer.submitted) == 1

    async def test_an_in_flight_entry_holds_its_slot(self) -> None:
        h = await Harness().started()
        first = await h.service.handle(_rec("INFY"))
        second = await h.service.handle(_rec("SBIN"))
        assert {first.slot_index, second.slot_index} == {0, 1}

    async def test_a_full_book_counting_in_flight_entries_is_refused(self) -> None:
        h = await Harness(slots=1).started()
        await h.service.handle(_rec("INFY"))
        second = await h.service.handle(_rec("SBIN"))
        assert second.outcome is Outcome.REJECTED
        assert second.reason is RejectReason.NO_SLOT_AVAILABLE
        assert len(h.placer.submitted) == 1

    async def test_once_reconciliation_forgets_the_plan_the_slot_is_free_again(self) -> None:
        """The control for the two above: pending is released by the plan."""
        h = await Harness(slots=1).started()
        first = await h.service.handle(_rec("INFY"))
        h.manager.forget(first.client_order_id)  # e.g. written SUBMIT_FAILED
        second = await h.service.handle(_rec("SBIN"))
        assert second.outcome is Outcome.SUBMITTED, second.detail
        assert second.slot_index == 0

    async def test_live_mode_sends_nothing_until_the_ladder_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CHANGED by the 10 Nov 2026 audit (RSK-001). This was
        ``test_live_mode_sends_too``, asserting a LIVE entry was SUBMITTED -
        at the shipped autonomy L1 with every entry configured to need a
        human's approval, neither of which anything read.

        Live capital is permitted only at L2 (approval) or L3 (envelope), and
        neither control exists yet, so both refuse every entry. L4 needs months
        of L3 evidence, so a live configuration at L4 does not even load."""
        from pydantic import ValidationError

        for level in ("L2", "L3"):
            h = await Harness(
                mode=SystemMode.LIVE, autonomy=level, monkeypatch=monkeypatch
            ).started()
            result = await h.service.handle(_rec())
            assert result.outcome is Outcome.REFUSED, (level, result.detail)
            assert h.placer.submitted == [], level
        with pytest.raises(ValidationError, match="L4 is not permitted"):
            Harness(mode=SystemMode.LIVE, autonomy="L4", monkeypatch=monkeypatch)


# ---------------------------------------------------------------------------
# AC2 - a signal that is not approved places nothing
# ---------------------------------------------------------------------------


def _nothing_placed(h: Harness, rec: Recommendation) -> None:
    assert h.placer.submitted == []
    assert h.placer.plan_at_send == [], "the broker was called"
    assert h.manager.plan_for(_cid(rec)) is None
    assert len(h.service.pending) == 0
    assert h.orders.rows == {}


class TestAc2ARejectedSignalPlacesNothing:
    async def test_an_armed_kill_switch_places_nothing(self) -> None:
        h = await Harness().started()
        await h.halts.arm(HaltReason.MANUAL, detail="probe", armed_by="test", now=NOW)
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.REJECTED
        assert result.reason is RejectReason.KILL_SWITCH_ACTIVE
        _nothing_placed(h, rec)

    async def test_the_engines_rejection_is_audited_by_the_engine_only(self) -> None:
        h = await Harness().started()
        await h.halts.arm(HaltReason.MANUAL, detail="probe", armed_by="test", now=NOW)
        await h.service.handle(_rec())
        assert [(e.stage, e.outcome) for e in h.audit] == [("kill_switch", "rejected")]

    async def test_a_restricted_symbol_places_nothing(self) -> None:
        h = await Harness().started()
        h.store.status["INFY"]["is_t2t"] = True
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.reason is RejectReason.SYMBOL_NOT_TRADABLE
        _nothing_placed(h, rec)

    async def test_with_no_producers_wired_every_signal_is_rejected(self) -> None:
        """Health, ATR and per-share margin have no producer yet; the
        production facts must reject, naming what was missing."""
        h = await Harness(facts=NoProducerYet()).started()
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.REJECTED
        assert result.reason is RejectReason.RISK_ENGINE_FAULT
        assert "unavailable" in result.detail
        _nothing_placed(h, rec)

    async def test_an_unknown_daily_row_is_rejected_not_traded(self) -> None:
        h = await Harness().started()
        del h.store.status["INFY"]
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.REJECTED
        assert result.reason is RejectReason.RISK_ENGINE_FAULT
        _nothing_placed(h, rec)


class TestRefusedBeforeTheEngine:
    async def test_a_veto_is_refused(self) -> None:
        h = await Harness().started()
        rec = _rec(verdict=AIVerdict.VETO)
        result = await h.service.handle(rec)
        assert (result.outcome, result.reason) == (Outcome.REFUSED, RejectReason.AI_VETO)
        assert h.execution_rows() == [("REFUSED", "AI_VETO")]
        _nothing_placed(h, rec)

    async def test_a_weak_verdict_is_the_engines_to_judge(self) -> None:
        """The control: only VETO is refused here."""
        h = await Harness().started()
        assert (await h.service.handle(_rec(verdict=AIVerdict.WEAK))).outcome is Outcome.SUBMITTED

    async def test_a_stale_signal_is_refused(self) -> None:
        h = await Harness().started()
        rec = _rec(emitted_at=NOW - dt.timedelta(seconds=61))
        result = await h.service.handle(rec)
        assert (result.outcome, result.reason) == (Outcome.REFUSED, RejectReason.STALE_DATA)
        _nothing_placed(h, rec)

    async def test_a_signal_inside_the_age_limit_is_not(self) -> None:
        h = await Harness().started()
        rec = _rec(emitted_at=NOW - dt.timedelta(seconds=59))
        assert (await h.service.handle(rec)).outcome is Outcome.SUBMITTED

    async def test_a_future_dated_signal_is_refused(self) -> None:
        h = await Harness().started()
        rec = _rec(emitted_at=NOW + dt.timedelta(seconds=30))
        result = await h.service.handle(rec)
        assert (result.outcome, result.reason) == (Outcome.REFUSED, RejectReason.STALE_DATA)
        assert "future" in result.detail

    async def test_a_little_clock_skew_is_tolerated(self) -> None:
        h = await Harness().started()
        rec = _rec(emitted_at=NOW + dt.timedelta(seconds=3))
        assert (await h.service.handle(rec)).outcome is Outcome.SUBMITTED

    @pytest.mark.parametrize("mode", [SystemMode.ALERT_ONLY, SystemMode.APPROVAL])
    async def test_a_mode_that_places_no_orders_places_none(self, mode: SystemMode) -> None:
        h = await Harness(mode=mode).started()
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.REFUSED
        assert result.reason is None, "a working mode is not a fault"
        assert mode.value in result.detail
        _nothing_placed(h, rec)

    async def test_an_unknown_instrument_is_refused_with_a_reason(self) -> None:
        h = await Harness().started()
        rec = _rec("WIPRO")
        result = await h.service.handle(rec)
        assert (result.outcome, result.reason) == (
            Outcome.REFUSED,
            RejectReason.RISK_ENGINE_FAULT,
        )
        assert h.execution_rows() == [("REFUSED", "RISK_ENGINE_FAULT")]
        _nothing_placed(h, rec)


class TestDuplicates:
    async def test_a_redelivered_signal_is_not_sent_twice(self) -> None:
        h = await Harness().started()
        rec = _rec()
        await h.service.handle(rec)
        again = await h.service.handle(rec)
        assert again.outcome is Outcome.DUPLICATE
        assert len(h.placer.submitted) == 1

    async def test_an_entry_a_previous_process_sent_is_not_re_evaluated(self) -> None:
        """No plan is registered: re-evaluating could re-size an order already
        at the broker. If it fills, reconciliation exits it (S12 AC3)."""
        h = await Harness().started()
        rec = _rec()
        h.orders.rows[_cid(rec)] = {"client_order_id": _cid(rec), "status": "SUBMITTED"}
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.DUPLICATE
        assert h.manager.plan_for(_cid(rec)) is None
        assert h.placer.plan_at_send == []

    async def test_an_unreadable_ledger_is_treated_as_a_duplicate(self) -> None:
        h = await Harness().started()
        h.orders.fail_find = True
        rec = _rec()
        assert (await h.service.handle(rec)).outcome is Outcome.DUPLICATE
        assert h.placer.plan_at_send == []


# ---------------------------------------------------------------------------
# What a failed send leaves behind
# ---------------------------------------------------------------------------


class TestASendThatFails:
    async def test_a_broker_refusal_releases_the_plan_and_the_slot(self) -> None:
        h = await Harness().started()
        h.placer.raises = OrderRejectedError("insufficient funds")
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.SEND_FAILED
        assert h.manager.plan_for(_cid(rec)) is None
        assert len(h.service.pending) == 0

    async def test_a_rate_limited_send_releases_them_too(self) -> None:
        """CHANGED 16 Nov 2026 (audit RSK-010): the refusal is the ADAPTER's
        bucket now - the gateway's own optional limiter is gone - so it comes
        after TX1 and the row is written REJECTED (known never sent)."""
        h = await Harness().started()
        h.placer.raises = RateLimitError("order rate limit reached")
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.SEND_FAILED
        assert h.manager.plan_for(_cid(rec)) is None
        assert h.orders.rows[_cid(rec)]["status"] == "REJECTED"

    async def test_an_ambiguous_send_keeps_the_plan(self) -> None:
        """Recorded SUBMITTING, absent at the broker on the follow-up query:
        the gateway will not resubmit. If it landed after all, the fill must
        find its plan - reconciliation writes SUBMIT_FAILED and releases it
        if it never does."""
        h = await Harness().started()
        h.placer.raises = AmbiguousOrderError("timed out")
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.UNKNOWN
        assert h.manager.plan_for(_cid(rec)) is not None
        assert _cid(rec) in h.service.pending

    async def test_a_send_that_was_never_recorded_releases_them(self) -> None:
        """TX1 failed, so the broker was never called."""
        h = await Harness().started()
        h.orders.fail_insert = ConnectionError("database unavailable")
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.SEND_FAILED
        assert h.placer.plan_at_send == []
        assert h.manager.plan_for(_cid(rec)) is None
        assert len(h.service.pending) == 0

    async def test_an_unknown_failure_after_recording_keeps_them(self) -> None:
        h = await Harness().started()
        h.placer.raises = RuntimeError("connection reset")
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.UNKNOWN
        assert h.manager.plan_for(_cid(rec)) is not None

    async def test_when_the_ledger_cannot_say_the_plan_is_kept(self) -> None:
        h = await Harness().started()
        h.placer.raises = RuntimeError("connection reset")
        rec = _rec()

        original = h.orders.find_by_client_order_id
        calls = {"n": 0}

        async def flaky(cid: str):
            calls["n"] += 1
            if calls["n"] > 1:  # the duplicate check passes; the follow-up fails
                raise ConnectionError("unreachable")
            return await original(cid)

        h.orders.find_by_client_order_id = flaky  # type: ignore[method-assign]
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.UNKNOWN
        assert h.manager.plan_for(_cid(rec)) is not None


# ---------------------------------------------------------------------------
# AC3 - restore before the first cycle; trade only on a verified book
# ---------------------------------------------------------------------------


class TestAc3RestoreBeforeTheFirstCycle:
    async def test_the_first_cycle_sees_the_restored_book(self) -> None:
        h = Harness()
        h.store.open_rows = [_open_row("SBIN")]
        await h.service.start()
        assert h.reconciler.cycles[0]["book"] == ["SBIN"]
        assert isinstance(h.manager.tracked("SBIN"), UnverifiedPosition)

    async def test_a_restored_position_holds_its_symbol_and_slot(self) -> None:
        h = Harness()
        h.store.open_rows = [_open_row("SBIN", slot=0)]
        await h.service.start()
        held = await h.service.handle(_rec("SBIN"))
        assert held.reason is RejectReason.ALREADY_HOLDING
        other = await h.service.handle(_rec("INFY"))
        assert other.slot_index == 1

    async def test_a_restore_that_fails_stops_the_start(self) -> None:
        h = Harness()
        h.store.fail_restore = True
        with pytest.raises(ConnectionError, match="positions table unreachable"):
            await h.service.start()
        assert h.reconciler.cycles == [], "a cycle ran on a book that was never restored"
        assert not h.service.ready

    async def test_signals_before_start_are_refused(self) -> None:
        h = Harness()
        rec = _rec()
        result = await h.service.handle(rec)
        assert (result.outcome, result.reason) == (
            Outcome.REFUSED,
            RejectReason.HEALTH_GATE_FAILED,
        )
        _nothing_placed(h, rec)

    async def test_a_failed_first_cycle_leaves_the_service_unready(self) -> None:
        h = Harness()
        h.reconciler.raises = ConnectionError("broker unreachable")
        await h.service.start()
        assert not h.service.ready
        assert (await h.service.handle(_rec())).outcome is Outcome.REFUSED

    async def test_the_next_good_cycle_makes_it_ready(self) -> None:
        h = Harness()
        h.reconciler.raises = ConnectionError("broker unreachable")
        await h.service.start()
        h.reconciler.raises = None
        await h.service.tick()
        assert h.service.ready
        assert (await h.service.handle(_rec())).outcome is Outcome.SUBMITTED


# ---------------------------------------------------------------------------
# §9.1 - a cycle never runs in the middle of a signal
# ---------------------------------------------------------------------------


class TestSignalsAndCyclesAreSerialised:
    async def test_a_cycle_waits_for_a_send_in_flight(self) -> None:
        h = await Harness().started()
        events: list[str] = []
        h.placer.events = events
        h.reconciler.events = events
        h.placer.release = asyncio.Event()

        signal = asyncio.create_task(h.service.handle(_rec()))
        while "send-start" not in events:
            await asyncio.sleep(0)
        cycle = asyncio.create_task(h.service.on_reconnect())
        for _ in range(20):
            await asyncio.sleep(0)
        assert "cycle" not in events, "a cycle ran between the send and its outcome"
        h.placer.release.set()
        await asyncio.gather(signal, cycle)
        assert events == ["send-start", "send-end", "cycle"]

    async def test_a_cycle_that_waited_reads_the_clock_when_it_runs(self) -> None:
        h = await Harness().started()
        h.placer.release = asyncio.Event()
        signal = asyncio.create_task(h.service.handle(_rec()))
        for _ in range(5):
            await asyncio.sleep(0)
        cycle = asyncio.create_task(h.service.on_reconnect())
        for _ in range(5):
            await asyncio.sleep(0)
        h.clock.now = NOW + dt.timedelta(seconds=7)
        h.placer.release.set()
        await asyncio.gather(signal, cycle)
        assert h.reconciler.cycles[-1]["now"] == NOW + dt.timedelta(seconds=7)


# ---------------------------------------------------------------------------
# The stream
# ---------------------------------------------------------------------------


class Source:
    def __init__(self) -> None:
        self.acked: list[str] = []
        self.poisoned: list[tuple[str, str]] = []

    async def start(self) -> None:
        return None

    async def next_batch(self) -> list[Delivery]:
        return []

    async def done(self, delivery: Delivery) -> None:
        self.acked.append(delivery.entry_id)

    async def poison(self, delivery: Delivery, reason: str) -> None:
        self.poisoned.append((delivery.entry_id, reason))


def _delivery(rec: Recommendation | None = None, *, payload: dict | None = None, corr=None):
    rec = rec or _rec()
    return Delivery(
        entry_id="1-0",
        envelope=Envelope(
            correlation_id=corr or rec.correlation_id,
            emitted_at=NOW,
            emitted_by="signal-svc",
            payload=payload if payload is not None else rec.model_dump(mode="json"),
        ),
    )


class TestTheStream:
    async def test_a_handled_signal_is_acknowledged(self) -> None:
        h = await Harness().started()
        source = Source()
        result = await h.service.deliver(source, _delivery())
        assert result is not None and result.outcome is Outcome.SUBMITTED
        assert source.acked == ["1-0"] and source.poisoned == []

    async def test_a_refused_signal_is_acknowledged_too(self) -> None:
        """Refused is an outcome, not a failure; retrying it changes nothing."""
        h = await Harness().started()
        source = Source()
        await h.service.deliver(source, _delivery(_rec(verdict=AIVerdict.VETO)))
        assert source.acked == ["1-0"]

    async def test_a_payload_that_is_not_a_recommendation_is_dead_lettered(self) -> None:
        h = await Harness().started()
        source = Source()
        payload = _rec().model_dump(mode="json") | {"quantity": 500}
        assert await h.service.deliver(source, _delivery(payload=payload)) is None
        assert source.acked == []
        assert source.poisoned[0][1].startswith("not a Recommendation")
        assert h.placer.plan_at_send == []

    async def test_an_envelope_that_disagrees_with_its_payload_is_dead_lettered(self) -> None:
        h = await Harness().started()
        source = Source()
        await h.service.deliver(source, _delivery(corr=uuid4()))
        assert "different correlation ids" in source.poisoned[0][1]
        assert h.placer.plan_at_send == []

    async def test_a_handler_defect_is_dead_lettered_not_retried(self) -> None:
        h = await Harness().started()
        source = Source()

        async def broken(rec: Recommendation):
            raise RuntimeError("defect")

        h.service.handle = broken  # type: ignore[method-assign]
        await h.service.deliver(source, _delivery())
        assert source.poisoned == [("1-0", "handling raised RuntimeError")]
        assert source.acked == []


class TestTheRunLoop:
    async def test_run_starts_consumes_and_reconciles_until_stopped(self) -> None:
        h = Harness()
        stop = asyncio.Event()
        deliveries = [_delivery()]

        class OneShot(Source):
            async def next_batch(self) -> list[Delivery]:
                if deliveries:
                    return [deliveries.pop()]
                stop.set()
                return []

        source = OneShot()

        async def no_sleep(_seconds: float) -> None:
            await asyncio.sleep(0)

        h.service._sleep = no_sleep
        await h.service.run(source, stop)
        assert h.service.ready
        assert source.acked == ["1-0"]
        assert len(h.placer.submitted) == 1


class TestTheSignalAgeLimit:
    def test_the_limit_has_a_hard_ceiling_in_code(self) -> None:
        from pydantic import ValidationError

        from algotrader.common.config import MAX_SIGNAL_AGE_SECONDS

        assert AppConfig(execution={"max_signal_age_seconds": MAX_SIGNAL_AGE_SECONDS})
        with pytest.raises(ValidationError, match="Input should be less than or equal"):
            AppConfig(execution={"max_signal_age_seconds": MAX_SIGNAL_AGE_SECONDS + 1})
        with pytest.raises(ValidationError, match="Input should be greater than or equal"):
            AppConfig(execution={"max_signal_age_seconds": 0})

    async def test_the_configured_limit_is_the_one_applied(self) -> None:
        h = Harness()
        h.config = h.config.model_copy(
            update={
                "execution": h.config.execution.model_copy(update={"max_signal_age_seconds": 120})
            }
        )
        h.service = ExecutionService(
            config=h.config,
            calendar=_calendar(),
            gateway=h.gateway,
            manager=h.manager,
            reconciler=h.reconciler,  # type: ignore[arg-type]
            protector=h.emergency,
            broker=h.holdings,
            halts=h.halts,
            margins=h.margins,
            store=h.store,
            orders=h.orders,
            redis=h.redis,  # type: ignore[arg-type]
            facts=Facts(),
            clock=h.clock,
        )
        h.ref["service"] = h.service
        await h.service.start()
        rec = _rec(emitted_at=NOW - dt.timedelta(seconds=100))
        assert (await h.service.handle(rec)).outcome is Outcome.SUBMITTED


class TestTheSecondLayersHoldOnTheirOwn:
    """Branches the ordinary paths cannot reach, because an earlier layer
    refuses first. Each is driven directly so it is the only thing that CAN
    refuse, and the reason is asserted, not just the refusal."""

    async def test_an_approval_with_an_unknown_cas_flag_is_not_sent(self) -> None:
        """A daily row whose flags are clean but whose CAS flag is missing:
        eligibility passes, and the deadline the position needs is unknown."""
        h = await Harness().started()
        del h.store.status["INFY"]["is_cas_stock"]
        rec = _rec()
        result = await h.service.handle(rec)
        assert (result.outcome, result.reason) == (
            Outcome.REFUSED,
            RejectReason.SYMBOL_NOT_TRADABLE,
        )
        assert "CAS flag" in result.detail
        _nothing_placed(h, rec)

    async def test_a_gateway_key_that_differs_from_the_checked_one_is_not_sent(self) -> None:
        """The duplicate check used the service's key. If the gateway derived
        another, that check guarded nothing."""
        h = await Harness().started()
        real = h.gateway.build_entry

        def drifted(decision, recommendation, *, trade_date):
            request = real(decision, recommendation, trade_date=trade_date)
            return request.model_copy(update={"client_order_id": "f" * 32})

        h.gateway.build_entry = drifted  # type: ignore[method-assign]
        rec = _rec()
        result = await h.service.handle(rec)
        assert result.outcome is Outcome.REFUSED
        assert "differs from" in result.detail
        _nothing_placed(h, rec)


class TestNothingSecretReachesTheAuditTable:
    """REC-002/003's rule: decision_log is a sink the log redaction never sees,
    so an exception's TEXT never reaches it - only its type."""

    # Assembled at runtime so secret scanners (gitleaks) don't flag this
    # fixture as a committed credential - as written in one literal it failed
    # CI's Security job (Run 114). It is not a real key.
    SECRET = "api_" + "key=" + "kitekey12345 " + "access_" + "token=" + "tok98765secret"
    DSN = "postgresql://app:" + "hunter2pass" + "@db:5432/algo"

    def _details(self, h: Harness) -> str:
        return " ".join(str(e.payload) for e in h.audit)

    async def test_a_broker_refusal_text_stays_out(self) -> None:
        h = await Harness().started()
        h.placer.raises = OrderRejectedError(self.SECRET)
        result = await h.service.handle(_rec())
        assert result.outcome is Outcome.SEND_FAILED
        assert "OrderRejectedError" in result.detail
        assert "kitekey12345" not in self._details(h)
        assert "kitekey12345" not in result.detail

    async def test_an_unresolved_send_text_stays_out(self) -> None:
        h = await Harness().started()
        h.placer.raises = RuntimeError(self.SECRET)
        result = await h.service.handle(_rec())
        assert result.outcome is Outcome.UNKNOWN
        assert "tok98765secret" not in self._details(h)

    async def test_an_unreadable_context_text_stays_out(self) -> None:
        h = await Harness().started()

        async def failing() -> set[int]:
            raise ConnectionError(f"{TestNothingSecretReachesTheAuditTable.DSN} refused")

        h.store.occupied_slots = failing  # type: ignore[method-assign]
        result = await h.service.handle(_rec())
        assert result.outcome is Outcome.REFUSED
        assert "ConnectionError" in result.detail
        assert "hunter2pass" not in self._details(h)


# ---------------------------------------------------------------------------
# E15-S06 - the square-off timer is part of the service
# ---------------------------------------------------------------------------


def _counter_value(name: str) -> float:
    from algotrader.common.metrics import get_metrics

    return getattr(get_metrics(), name)._value.get()


class TestS06TheTimerRunsInsideTheService:
    async def test_every_reconciliation_tick_also_sweeps(self) -> None:
        """The backstop: a dead timer loop leaves positions exited a cycle late,
        not left for the broker."""
        h = await Harness().started()
        h.clock.now = NOW + dt.timedelta(seconds=30)
        await h.service.tick()
        assert h.service._timer.last_tick_at == NOW + dt.timedelta(seconds=30)

    async def test_a_reconnect_sweeps_too(self) -> None:
        """A restart past a deadline must not wait for the first scheduled tick."""
        h = Harness()
        await h.service.start()
        assert h.service._timer.last_tick_at == NOW

    async def test_nothing_is_swept_before_the_book_is_restored(self) -> None:
        h = Harness()
        assert await h.service.sweep() is None
        assert h.service._timer.last_tick_at is None

    async def test_a_sweep_runs_even_when_reconciliation_is_failing(self) -> None:
        """A position past its deadline is exited whatever the cycle says: the
        timer checks the stop and the broker's holding itself."""
        h = Harness()
        h.reconciler.raises = ConnectionError("broker unreachable")
        await h.service.start()
        assert not h.service.ready
        assert await h.service.sweep() is not None

    async def test_a_silent_timer_loop_is_reported_once(self) -> None:
        h = await Harness().started()
        h.service._timer_heartbeat = NOW - dt.timedelta(seconds=11)
        await h.service.tick()
        await h.service.tick()
        assert _counter_value("squareoff_timer_stalls_total") == 1

    async def test_a_beating_loop_is_not_reported(self) -> None:
        """The control: a heartbeat inside the window is a live loop."""
        h = await Harness().started()
        h.service._timer_heartbeat = NOW - dt.timedelta(seconds=9)
        await h.service.tick()
        assert _counter_value("squareoff_timer_stalls_total") == 0

    async def test_before_the_loop_has_ever_beaten_there_is_nothing_to_report(self) -> None:
        h = await Harness().started()
        await h.service.tick()
        assert _counter_value("squareoff_timer_stalls_total") == 0

    async def test_a_recovered_loop_can_be_reported_again(self) -> None:
        h = await Harness().started()
        h.service._timer_heartbeat = NOW - dt.timedelta(seconds=20)
        await h.service.tick()
        h.service._timer_heartbeat = NOW
        await h.service.tick()
        h.service._timer_heartbeat = NOW - dt.timedelta(seconds=20)
        await h.service.tick()
        assert _counter_value("squareoff_timer_stalls_total") == 2

    async def test_the_run_loop_beats_the_heartbeat(self) -> None:
        h = Harness()
        stop = asyncio.Event()

        class Quiet(Source):
            async def next_batch(self) -> list[Delivery]:
                await asyncio.sleep(0)
                stop.set()
                return []

        async def no_sleep(_seconds: float) -> None:
            await asyncio.sleep(0)

        h.service._sleep = no_sleep
        await h.service.run(Quiet(), stop)
        assert h.service._timer_heartbeat is not None


# ===========================================================================
# E20-S05 - the service's own heartbeat
# ===========================================================================


def _stored_beat(h: Harness) -> Any:
    from algotrader.common.health import Heartbeat

    raw = h.redis.strings.get("control:health:execution-svc")
    return None if raw is None else Heartbeat.model_validate_json(raw)


class TestE20S05TheServiceHeartbeats:
    async def test_before_it_is_ready_it_says_starting(self) -> None:
        from algotrader.common.health import ServiceState

        h = Harness()
        assert await h.service.beat() is ServiceState.STARTING
        beat = _stored_beat(h)
        assert beat.state is ServiceState.STARTING and beat.beat_at == NOW
        assert beat.detail == "not yet restored and reconciled"

    async def test_restored_and_reconciled_it_says_ready(self) -> None:
        from algotrader.common.health import ServiceState

        h = await Harness().started()
        assert h.service.ready
        assert await h.service.beat() is ServiceState.READY
        assert _stored_beat(h).state is ServiceState.READY

    async def test_a_silent_square_off_timer_makes_it_degraded(self) -> None:
        """No new entry while time exits run on the backstop alone - and the
        heartbeat is how every health gate, this service's included, hears it."""
        from algotrader.common.health import ServiceState

        h = await Harness().started()
        h.service._timer_heartbeat = NOW - dt.timedelta(seconds=20)
        await h.service.tick()
        assert await h.service.beat() is ServiceState.DEGRADED
        assert _stored_beat(h).detail == "square-off timer silent"

    async def test_a_failed_write_is_swallowed(self) -> None:
        h = await Harness().started()

        async def down(*_args: Any, **_kwargs: Any) -> None:
            raise ConnectionError("redis down")

        h.redis.set = down  # type: ignore[method-assign]
        assert await h.service.beat() is None

    async def test_the_run_loop_heartbeats_and_survives_a_failing_write(self) -> None:
        """A heartbeat that cannot be written must not take the reconciliation
        loop or the square-off timer down with it."""
        from algotrader.common.health import ServiceState

        h = Harness()
        stop = asyncio.Event()
        writes: list[str] = []
        real_set = h.redis.set

        async def flaky(key: str, value: str, **kwargs: Any) -> Any:
            if key == "control:health:execution-svc":
                writes.append(value)
                if len(writes) == 2:
                    raise ConnectionError("redis blip")
            return await real_set(key, value, **kwargs)

        h.redis.set = flaky  # type: ignore[method-assign]

        class Quiet(Source):
            async def next_batch(self) -> list[Delivery]:
                for _ in range(5):
                    await asyncio.sleep(0)
                stop.set()
                return []

        async def no_sleep(_seconds: float) -> None:
            await asyncio.sleep(0)

        h.service._sleep = no_sleep
        await h.service.run(Quiet(), stop)
        assert len(writes) >= 3, "the loop kept beating after the failed write"
        assert h.service._timer_heartbeat is not None
        assert _stored_beat(h).state is ServiceState.READY


# ---------------------------------------------------------------------------
# Audit 10 Nov 2026 - the controls the configuration promised (RSK-001,
# AI-001, RSK-006, RSK-002)
# ---------------------------------------------------------------------------


class TestAutonomyLadderIsEnforced:
    """RSK-001 (Critical): ``autonomy.level`` and ``require_approval_before_entry``
    were validated and read by nothing; the service traded on ``system.mode``."""

    @pytest.mark.parametrize(
        ("level", "approval", "says"),
        [
            ("L0", False, "places no orders"),
            ("L1", False, "places no orders"),
            ("L2", False, "approval"),
            ("L3", False, "envelope"),
            ("L4", True, "approval"),
        ],
    )
    async def test_every_level_whose_control_is_missing_refuses(
        self, level: str, approval: bool, says: str
    ) -> None:
        h = await Harness(autonomy=level, approval=approval).started()
        result = await h.service.handle(_rec())
        assert result.outcome is Outcome.REFUSED
        assert says in result.detail
        assert h.placer.submitted == []
        assert ("REFUSED", None) in h.execution_rows(), "audited, with no fault code"

    async def test_the_shipped_defaults_place_nothing(self) -> None:
        """AppConfig()'s own autonomy: L1 and approval required."""
        config = AppConfig()
        assert config.autonomy.level.value == "L1"
        assert config.notifications.require_approval_before_entry is True
        h = await Harness(
            autonomy=config.autonomy.level.value,
            approval=config.notifications.require_approval_before_entry,
        ).started()
        assert (await h.service.handle(_rec())).outcome is Outcome.REFUSED
        assert h.placer.submitted == []

    async def test_l4_without_approval_places_a_paper_order(self) -> None:
        """The control: a ladder that refused everything would pass the above."""
        h = await Harness(autonomy="L4", approval=False).started()
        assert (await h.service.handle(_rec())).outcome is Outcome.SUBMITTED


class TestTheConfiguredAIGatesApply:
    """AI-001: ``ai.confidence`` was read by nothing - a WEAK review at 0.0
    confidence was sized exactly like a CONFIRM at 0.99."""

    async def test_confidence_below_min_to_act_is_refused(self) -> None:
        h = await Harness().started()
        result = await h.service.handle(_rec(verdict=AIVerdict.WEAK, confidence="0.10"))
        assert result.outcome is Outcome.REFUSED
        assert result.reason is RejectReason.AI_LOW_CONFIDENCE
        assert h.placer.submitted == []

    async def test_the_boundary_is_inclusive_of_min_to_act(self) -> None:
        h = await Harness().started()
        result = await h.service.handle(_rec(confidence="0.65"))
        assert result.outcome is Outcome.SUBMITTED, result.detail

    async def test_a_timeframe_conflict_is_no_trade(self) -> None:
        h = await Harness().started()
        result = await h.service.handle(_rec(agreement=1))
        assert result.outcome is Outcome.REFUSED
        assert result.reason is RejectReason.TIMEFRAME_CONFLICT

    async def test_two_of_three_is_not_a_conflict(self) -> None:
        h = await Harness().started()
        assert (await h.service.handle(_rec(agreement=2))).outcome is Outcome.SUBMITTED

    async def test_confidence_below_full_size_halves_the_quantity(self) -> None:
        full = await Harness().started()
        await full.service.handle(_rec(confidence="0.90"))
        reduced = await Harness().started()
        await reduced.service.handle(_rec(confidence="0.70"))
        q_full = full.placer.submitted[0].quantity
        q_reduced = reduced.placer.submitted[0].quantity
        assert 0 < q_reduced <= q_full // 2, (q_full, q_reduced)


class TestTheStrategyStateIsReadFromTheDatabase:
    """RSK-006: DEGRADED routed to LIVE exactly like ACTIVE, at full size, and
    nothing at all checked that a signal's strategy may trade."""

    @pytest.mark.parametrize("state", ["SHADOW", "DRAFT", "RETIRED", "QUARANTINED"])
    async def test_a_state_that_does_not_trade_is_refused(self, state: str) -> None:
        h = await Harness().started()
        h.store.states["orb_long_v1"] = state
        result = await h.service.handle(_rec())
        assert result.outcome is Outcome.REFUSED
        assert result.reason is RejectReason.STRATEGY_NOT_PERMITTED
        assert h.placer.submitted == []

    async def test_an_unregistered_strategy_is_refused(self) -> None:
        h = await Harness().started()
        result = await h.service.handle(_rec(strategy_id="never_registered"))
        assert result.reason is RejectReason.STRATEGY_NOT_PERMITTED

    async def test_an_unreadable_state_is_refused_not_assumed(self) -> None:
        h = await Harness().started()
        h.store.fail_state = True
        result = await h.service.handle(_rec())
        assert result.reason is RejectReason.STRATEGY_NOT_PERMITTED

    async def test_a_paper_strategy_trades_in_paper_mode(self) -> None:
        h = await Harness().started()
        h.store.states["orb_long_v1"] = "PAPER"
        assert (await h.service.handle(_rec())).outcome is Outcome.SUBMITTED

    async def test_degraded_trades_at_half_size(self) -> None:
        active = await Harness().started()
        await active.service.handle(_rec())
        degraded = await Harness().started()
        degraded.store.states["orb_long_v1"] = "DEGRADED"
        await degraded.service.handle(_rec())
        q_active = active.placer.submitted[0].quantity
        q_degraded = degraded.placer.submitted[0].quantity
        assert 0 < q_degraded <= q_active // 2, (q_active, q_degraded)

    async def test_degraded_and_low_confidence_compose(self) -> None:
        active = await Harness().started()
        await active.service.handle(_rec(confidence="0.90"))
        both = await Harness().started()
        both.store.states["orb_long_v1"] = "DEGRADED"
        await both.service.handle(_rec(confidence="0.70"))
        assert 0 < both.placer.submitted[0].quantity <= active.placer.submitted[0].quantity // 4


class _MarketAt(Facts):
    def __init__(self, price: Decimal | None) -> None:
        self.price = price

    async def last_price(self, symbol: str, *, now: dt.datetime) -> Decimal | None:
        return self.price


class TestTheTriggerIsCheckedAgainstTheMarket:
    """RSK-002: every notional cap divided rupees by the TRIGGER price, which
    nothing compared with the market."""

    async def test_a_trigger_far_from_the_market_is_refused(self) -> None:
        h = await Harness(facts=_MarketAt(Decimal("1000.00"))).started()
        result = await h.service.handle(_rec())  # trigger 1200
        assert result.outcome is Outcome.REJECTED
        assert result.reason is RejectReason.PRICE_DIVERGENCE
        assert h.placer.submitted == []

    async def test_no_fresh_price_is_a_refusal(self) -> None:
        h = await Harness(facts=_MarketAt(None)).started()
        result = await h.service.handle(_rec())
        assert result.outcome is Outcome.REJECTED
        assert h.placer.submitted == []

    async def test_a_trigger_inside_the_band_trades(self) -> None:
        h = await Harness(facts=_MarketAt(Decimal("1205.00"))).started()
        assert (await h.service.handle(_rec())).outcome is Outcome.SUBMITTED


# ---------------------------------------------------------------------------
# Audit 10 Nov 2026 - RSK-003 (the loss latches are armed), RSK-011 (a failed
# cycle refuses entries), ENG-001 (the loops outlive a transient failure)
# ---------------------------------------------------------------------------


def _trip(buy: str, sell: str, qty: int = 1000, minute: int = 0) -> list[dict[str, Any]]:
    corr = uuid4()
    at = NOW - dt.timedelta(minutes=60 - minute)
    return [
        {
            "correlation_id": corr,
            "symbol": "SBIN",
            "side": "BUY",
            "filled_quantity": qty,
            "average_price": Decimal(buy),
            "last_update_at": at,
        },
        {
            "correlation_id": corr,
            "symbol": "SBIN",
            "side": "SELL",
            "filled_quantity": qty,
            "average_price": Decimal(sell),
            "last_update_at": at + dt.timedelta(minutes=1),
        },
    ]


class TestTheLossLatchesAreArmedByTheService:
    """RSK-003: every SIT test proving 'a recovered P&L does not resume trading'
    armed the latch by hand. These arm nothing by hand."""

    async def test_a_breach_seen_after_a_cycle_arms_the_daily_latch(self) -> None:
        h = await Harness().started()
        h.store.orders = _trip("1000", "984")  # -16,000 gross on 5,00,000 capital
        await h.service.on_reconnect()
        state = await h.halts.state()
        assert state.daily_loss
        assert state.records["daily_loss"].armed_by == "loss-latch"

    async def test_a_recovered_day_stays_halted(self) -> None:
        """The failure loss.py exists to prevent: breach, then a winner."""
        h = await Harness().started()
        h.store.orders = _trip("1000", "984")
        await h.service.on_reconnect()
        h.store.orders += _trip("1000", "1010", minute=30)  # back to -6,000-ish
        result = await h.service.handle(_rec())
        assert result.outcome is Outcome.REJECTED
        assert result.reason is RejectReason.DAILY_LOSS_LIMIT
        assert h.placer.submitted == []

    async def test_a_breach_seen_at_signal_time_arms_it_without_a_cycle(self) -> None:
        h = await Harness().started()
        h.store.orders = _trip("1000", "984")
        result = await h.service.handle(_rec())
        assert result.reason is RejectReason.DAILY_LOSS_LIMIT
        assert (await h.halts.state()).daily_loss

    async def test_three_losers_in_a_row_arm_the_streak_latch(self) -> None:
        h = await Harness().started()
        h.store.orders = (
            _trip("1000", "999", qty=10, minute=0)
            + _trip("1000", "999", qty=10, minute=10)
            + _trip("1000", "999", qty=10, minute=20)
        )
        await h.service.on_reconnect()
        assert (await h.halts.state()).consecutive_loss

    async def test_open_losses_count_towards_the_limit(self) -> None:
        """RSK-005: -12,000 realised with an open position at -6,000 is -3.6%."""
        h = await Harness().started()
        corr = uuid4()
        h.store.orders = [
            *_trip("1000", "988"),
            {
                "correlation_id": corr,
                "symbol": "INFY",
                "side": "BUY",
                "filled_quantity": 50,
                "average_price": Decimal("1320.00"),
                "last_update_at": NOW,
            },
        ]  # INFY live at 1200 (Facts): 50 x -120 = -6,000 open
        result = await h.service.handle(_rec("TCS"))
        assert result.reason is RejectReason.DAILY_LOSS_LIMIT

    async def test_a_quiet_day_arms_nothing(self) -> None:
        """The control."""
        h = await Harness().started()
        h.store.orders = _trip("1000", "1001", qty=10)
        await h.service.on_reconnect()
        assert not (await h.halts.state()).any_halted
        assert (await h.service.handle(_rec())).outcome is Outcome.SUBMITTED


class TestAFailedCycleRefusesEntries:
    """RSK-011: after the first good cycle, signals kept being sent while later
    cycles failed, until the third failure armed BROKER_DISCONNECTED."""

    async def test_one_failed_cycle_refuses_the_next_signal(self) -> None:
        h = await Harness().started()
        h.reconciler.raises = ConnectionError("broker read failed")
        await h.service.on_reconnect()
        assert not h.service.ready
        result = await h.service.handle(_rec())
        assert result.outcome is Outcome.REFUSED
        assert result.reason is RejectReason.HEALTH_GATE_FAILED

    async def test_the_next_good_cycle_lifts_it(self) -> None:
        h = await Harness().started()
        h.reconciler.raises = ConnectionError("broker read failed")
        await h.service.on_reconnect()
        h.reconciler.raises = None
        await h.service.on_reconnect()
        assert (await h.service.handle(_rec())).outcome is Outcome.SUBMITTED


class _FlakySource:
    def __init__(self, stop: asyncio.Event) -> None:
        self.stop = stop
        self.reads = 0

    async def start(self) -> None:
        return None

    async def next_batch(self) -> list[Any]:
        self.reads += 1
        if self.reads == 1:
            raise ConnectionError("redis blip")
        self.stop.set()
        return []

    async def done(self, delivery: Any) -> None:
        return None

    async def poison(self, delivery: Any, reason: str) -> None:
        return None


class TestTheLoopsOutliveATransientFailure:
    """ENG-001: inside the TaskGroup, one Redis error reading stream:signals
    cancelled reconciliation and the square-off timer with positions open."""

    async def test_the_signal_reader_retries_instead_of_raising(self) -> None:
        h = await Harness().started()
        h.service._retry_after = 0
        stop = asyncio.Event()
        source = _FlakySource(stop)
        await asyncio.wait_for(h.service._consume_until(source, stop), timeout=5)
        assert source.reads == 2

    async def test_a_reconciliation_iteration_that_raises_is_retried(self) -> None:
        h = await Harness().started()
        stop = asyncio.Event()
        calls = {"n": 0}

        async def tick() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("redis blip while arming")
            stop.set()

        async def no_wait(_: float) -> None:
            return None

        h.service.tick = tick  # type: ignore[method-assign]
        h.service._sleep = no_wait
        await asyncio.wait_for(h.service._reconcile_until(stop), timeout=5)
        assert calls["n"] == 2

    async def test_a_square_off_sweep_that_raises_is_retried(self) -> None:
        h = await Harness().started()
        stop = asyncio.Event()
        calls = {"n": 0}

        async def sweep() -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("broker read failed")
            stop.set()

        async def no_wait(_: float) -> None:
            return None

        h.service.sweep = sweep  # type: ignore[method-assign]
        h.service._sleep = no_wait
        await asyncio.wait_for(h.service._squareoff_until(stop), timeout=5)
        assert calls["n"] == 2


# ---------------------------------------------------------------------------
# Audit NR-002: the service is built only over its mode's venue
# ---------------------------------------------------------------------------

#: Every collaborator through which the service reads the account or acts on it.
VENUE_BOUND = ("gateway", "manager", "reconciler", "protector", "broker", "margins")


def _build(h: Harness, **swap: Any) -> ExecutionService:
    """The harness's service again, with some collaborators replaced."""
    parts: dict[str, Any] = {
        "gateway": h.gateway,
        "manager": h.manager,
        "reconciler": h.reconciler,
        "protector": h.emergency,
        "broker": h.holdings,
        "margins": h.margins,
    }
    parts.update(swap)
    return ExecutionService(
        config=h.config,
        calendar=_calendar(),
        halts=h.halts,
        store=h.store,
        orders=h.orders,
        redis=h.redis,  # type: ignore[arg-type]
        facts=Facts(),
        clock=h.clock,
        **parts,
    )


def _kite_gateway(client: Any, h: Harness) -> OrderGateway:
    """The REAL order path: a gateway over the Kite adapter over ``client``."""
    adapter = KiteTradingAdapter(
        auth=None,  # type: ignore[arg-type]
        client=client,
        limiter=CountingLimiter(),
        tick_size_for=lambda _s: TICK,
    )
    return OrderGateway(
        adapter,
        policy=GatewayPolicy(algo_id=None, market_protection=Decimal("-1")),
        store=h.orders,
    )


class TestTheVenueMatchesTheMode:
    """A PAPER service could be handed a live Kite client and would have sent
    real orders through it with every paper control in force (NR-002)."""

    def test_a_paper_service_over_a_real_kite_client_is_refused(self) -> None:
        """The probe: the actual SDK class behind the actual adapter and gateway."""
        h = Harness()
        live = _kite_gateway(KiteConnect(api_key="probe"), h)
        with pytest.raises(VenueMismatchError, match=r"paper venue, and gateway does not"):
            _build(h, gateway=live)

    def test_the_same_stack_over_the_paper_client_is_built(self) -> None:
        """The control: only the client differs, and the service builds."""
        h = Harness()
        paper = PaperKite(quotes=lambda _s: None, clock=lambda: NOW, tick_size=lambda _s: TICK)
        assert _build(h, gateway=_kite_gateway(paper, h)) is not None

    def test_a_kite_client_that_claims_to_be_paper_is_still_live(self) -> None:
        class Disguised(KiteConnect):
            venue = Venue.PAPER

        h = Harness()
        with pytest.raises(VenueMismatchError, match="gateway"):
            _build(h, gateway=_kite_gateway(Disguised(api_key="probe"), h))

    @pytest.mark.parametrize("name", VENUE_BOUND)
    def test_any_live_collaborator_refuses_a_paper_service(self, name: str) -> None:
        h = Harness()
        with pytest.raises(VenueMismatchError) as caught:
            _build(h, **{name: Unreachable(Venue.LIVE)})
        # The ONLY one named: the check reads each collaborator, not the first.
        named = str(caught.value).split("and ", 1)[1].split(" do")[0]
        assert named == name

    @pytest.mark.parametrize("name", VENUE_BOUND)
    def test_an_undeclared_collaborator_counts_as_live(self, name: str) -> None:
        """Fail closed: forgetting the declaration refuses, it does not pass."""
        h = Harness()
        with pytest.raises(VenueMismatchError, match=name):
            _build(h, **{name: object()})

    @pytest.mark.parametrize("name", VENUE_BOUND)
    def test_any_paper_collaborator_refuses_a_live_service(
        self, name: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live service reading a simulated book - or exiting through one -
        compares one account's positions with another's orders."""
        h = Harness(mode=SystemMode.LIVE, autonomy="L2", monkeypatch=monkeypatch)
        with pytest.raises(VenueMismatchError, match=rf"live venue, and {name} does not"):
            _build(h, **{name: Unreachable(Venue.PAPER)})

    def test_a_live_service_over_live_collaborators_is_built(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        h = Harness(mode=SystemMode.LIVE, autonomy="L2", monkeypatch=monkeypatch)
        assert h.service is not None

    @pytest.mark.parametrize("mode", list(SystemMode))
    def test_the_client_chosen_is_the_venue_required(self, mode: SystemMode) -> None:
        """trading_client and the service's check are one decision, for every mode."""
        client = trading_client(
            mode,
            live=lambda: KiteConnect(api_key="probe"),
            paper=lambda: PaperKite(
                quotes=lambda _s: None, clock=lambda: NOW, tick_size=lambda _s: TICK
            ),
        )
        h = Harness()
        assert venue_of(_kite_gateway(client, h)) is venue_for(mode)


class TestVenueOf:
    def test_a_string_is_not_a_declaration(self) -> None:
        class Says:
            venue = "paper"

        assert venue_of(Says()) is Venue.LIVE

    def test_one_live_part_makes_the_whole_live(self) -> None:
        assert venue_of_all(Unreachable(Venue.PAPER), object()) is Venue.LIVE
        assert venue_of_all(Unreachable(Venue.PAPER), Unreachable(Venue.PAPER)) is Venue.PAPER

    def test_nothing_is_not_a_simulation(self) -> None:
        with pytest.raises(ValueError, match="at least one"):
            venue_of_all()


class TestEachLayerReportsWhatItIsBuiltOver:
    """The service reads ``venue`` off six objects; each must derive it from
    everything beneath it that reaches the account, or a live part hides."""

    PAPER, LIVE = Unreachable(Venue.PAPER), Unreachable(Venue.LIVE)

    def test_the_gateway_is_its_placer(self) -> None:
        policy = GatewayPolicy(algo_id=None, market_protection=Decimal("-1"))
        assert OrderGateway(self.LIVE, policy=policy, store=Orders()).venue is Venue.LIVE
        assert OrderGateway(self.PAPER, policy=policy, store=Orders()).venue is Venue.PAPER

    def test_the_protector_is_its_gateway(self) -> None:
        halts = HaltController(FakeRedis())  # type: ignore[arg-type]
        assert ProtectiveStop(self.LIVE, halter=halts).venue is Venue.LIVE  # type: ignore[arg-type]
        assert ProtectiveStop(self.PAPER, halter=halts).venue is Venue.PAPER  # type: ignore[arg-type]

    def test_the_manager_is_its_protector(self) -> None:
        def manager(protector: Any) -> PositionManager:
            return PositionManager(
                protector=protector, store=Store(), mirror=Mirror(), calendar=_calendar()
            )

        assert manager(self.LIVE).venue is Venue.LIVE
        assert manager(self.PAPER).venue is Venue.PAPER

    @pytest.mark.parametrize("live", ["broker", "protector", "canceller"])
    def test_the_reconciler_is_live_if_any_part_is(self, live: str) -> None:
        parts: dict[str, Any] = {
            "broker": self.PAPER,
            "protector": self.PAPER,
            "canceller": self.PAPER,
        }
        parts[live] = self.LIVE
        reconciler = rec_mod.Reconciler(
            ledger=Orders(),  # type: ignore[arg-type]
            manager=None,  # type: ignore[arg-type]
            halter=HaltController(FakeRedis()),  # type: ignore[arg-type]
            **parts,
        )
        assert reconciler.venue is Venue.LIVE
        parts[live] = self.PAPER
        assert (
            rec_mod.Reconciler(
                ledger=Orders(),  # type: ignore[arg-type]
                manager=None,  # type: ignore[arg-type]
                halter=HaltController(FakeRedis()),  # type: ignore[arg-type]
                **parts,
            ).venue
            is Venue.PAPER
        )


# ===========================================================================
# E15-S15 - the end of the day, from the service
# ===========================================================================


def _ist_at(day: dt.date, hh: int, mm: int) -> dt.datetime:
    from algotrader.common.calendar import IST

    return dt.datetime.combine(day, dt.time(hh, mm), tzinfo=IST).astimezone(dt.UTC)


#: 25 Aug 2026's closing auction ends at 15:35 IST (CAS_SCHEDULE).
AFTER_CLOSE = _ist_at(TRADE_DATE, 15, 40)


def _mis(symbol: str, quantity: int) -> BrokerPosition:
    return BrokerPosition(
        symbol=symbol,
        exchange="NSE",
        product="MIS",
        quantity=quantity,
        day_buy_quantity=quantity,
        day_sell_quantity=0,
    )


class TestE15S15EndOfDay:
    async def test_refused_before_the_book_is_restored(self) -> None:
        """A final cycle over an empty book exits what it holds (AC3's reason)."""
        h = Harness()
        h.clock.now = AFTER_CLOSE
        with pytest.raises(RuntimeError, match="restored"):
            await h.service.end_of_day()
        assert h.reconciler.cycles == []
        assert await h.service.end_of_day_if_due() is None

    async def test_not_due_during_the_session(self) -> None:
        h = await Harness().started()
        cycles = len(h.reconciler.cycles)
        assert await h.service.end_of_day_if_due() is None
        assert len(h.reconciler.cycles) == cycles

    async def test_once_per_day_after_the_books_close_under_the_lock(self) -> None:
        h = await Harness().started()
        h.clock.now = AFTER_CLOSE
        cycles = len(h.reconciler.cycles)
        report = await h.service.end_of_day_if_due()
        assert report is not None and report.verdict.flat
        assert report.verdict.trade_date == TRADE_DATE
        assert len(h.reconciler.cycles) == cycles + 1
        assert h.reconciler.locked[-1] is True, "the final cycle runs under the service's lock"
        assert await h.service.end_of_day_if_due() is None, "once per day"
        assert len(h.reconciler.cycles) == cycles + 1
        assert [(e.stage, e.outcome) for e in h.audit if e.stage == "END_OF_DAY"] == [
            ("END_OF_DAY", "FLAT")
        ]

    async def test_a_book_left_open_stops_the_next_session_until_cleared(self) -> None:
        """The story's 'halts the next session until cleared': the verdict
        arms the kill switch in the evening, and at 09:30 the next trading
        day a signal is refused on it - with no one having touched the latch."""
        h = await Harness().started()
        h.clock.now = AFTER_CLOSE
        h.reconciler.broker.positions = [_mis("TCS", 25)]
        report = await h.service.end_of_day_if_due()
        assert report is not None and not report.verdict.flat
        state = await h.halts.state()
        assert state.kill_switch and state.records["kill_switch"].reason is HaltReason.BOOK_NOT_FLAT

        tomorrow = _calendar().next_trading_day(TRADE_DATE)
        h.clock.now = _ist_at(tomorrow, 9, 30)
        h.reconciler.broker.positions = []
        result = await h.service.handle(_rec(emitted_at=h.clock.now))
        assert result.outcome is Outcome.REJECTED
        assert result.reason is RejectReason.KILL_SWITCH_ACTIVE

    async def test_a_verdict_that_could_not_arm_is_tried_again(self) -> None:
        h = await Harness().started()
        h.clock.now = AFTER_CLOSE
        h.reconciler.broker.positions = [_mis("TCS", 25)]
        real_arm = h.halts.arm
        calls = {"n": 0}

        async def flaky(*args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("redis blip")
            return await real_arm(*args, **kwargs)

        h.halts.arm = flaky  # type: ignore[method-assign]
        with pytest.raises(ConnectionError, match="redis blip"):
            await h.service.end_of_day_if_due()
        report = await h.service.end_of_day_if_due()
        assert report is not None and (await h.halts.state()).kill_switch

    async def test_run_reaches_the_verdict_on_its_own(self) -> None:
        """The run loop schedules it: no caller has to remember to."""
        h = Harness()
        h.clock.now = AFTER_CLOSE
        stop = asyncio.Event()

        class Quiet:
            async def start(self) -> None:
                return None

            async def next_batch(self) -> list[Any]:
                await asyncio.sleep(0)
                if h.service._eod_done == TRADE_DATE:
                    stop.set()
                return []

            async def done(self, delivery: Any) -> None:
                return None

            async def poison(self, delivery: Any, reason: str) -> None:
                return None

        async def no_sleep(_seconds: float) -> None:
            await asyncio.sleep(0)

        h.service._sleep = no_sleep
        await asyncio.wait_for(h.service.run(Quiet(), stop), timeout=5)
        assert [(e.stage, e.outcome) for e in h.audit if e.stage == "END_OF_DAY"] == [
            ("END_OF_DAY", "FLAT")
        ]
