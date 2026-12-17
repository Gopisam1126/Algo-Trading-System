"""E15-S05: the book, tested one acceptance criterion at a time.

The doubles here record what the manager *did* rather than answering with the
manager's own helpers. That is deliberate and it is QA-E15-12's lesson from
E15-S04: a double that shares an implementation with the system under test
agrees with it by construction and proves nothing.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from algotrader.common.enums import (
    Direction,
    ExitReason,
    OrderIntent,
    OrderStatus,
    OrderType,
    PositionStatus,
    Product,
    Side,
)
from algotrader.common.metrics import get_metrics, reset_metrics_for_testing
from algotrader.common.models.trading import Order, Position, SizingResult
from algotrader.execution.positions import (
    ContradictoryFillError,
    ExitingPosition,
    Marks,
    NotFilledError,
    PositionAlreadyHeldError,
    PositionManager,
    PositionSnapshot,
    ProtectedPosition,
    UnprotectableFillError,
    UnverifiedPosition,
    anchored_stop,
    confirm_fill,
)
from algotrader.execution.protective_stop import (
    EstablishedPosition,
    NakedPositionError,
    StopNotEstablishedError,
)

TRADING_DAY = dt.date(2026, 8, 25)
DEADLINE = dt.datetime(2026, 8, 25, 9, 45, tzinfo=dt.UTC)
NOW = dt.datetime(2026, 8, 25, 5, 0, tzinfo=dt.UTC)
CID = uuid4()


@pytest.fixture(autouse=True)
def _fresh_metrics() -> None:
    reset_metrics_for_testing()


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class RecordingStore:
    """The positions table, as the manager is allowed to see it."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.inserts: list[dict[str, Any]] = []
        self.closes: list[dict[str, Any]] = []
        self.rows = rows or []
        self.next_id = 41

    async def open_position(self, position: dict[str, Any]) -> int:
        self.inserts.append(dict(position))
        self.next_id += 1
        return self.next_id

    async def open_positions(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.rows]

    async def close_position(self, position_id: int, **kwargs: Any) -> None:
        self.closes.append({"position_id": position_id, **kwargs})


class RecordingMirror:
    def __init__(self) -> None:
        self.writes: list[tuple[str, PositionSnapshot]] = []
        self.clears: list[str] = []

    async def write(self, symbol: str, snapshot: PositionSnapshot) -> None:
        self.writes.append((symbol, snapshot))

    async def clear(self, symbol: str) -> None:
        self.clears.append(symbol)

    def last(self, symbol: str) -> PositionSnapshot:
        return [s for sym, s in self.writes if sym == symbol][-1]


class FakeProtector:
    """Stands in for ``ProtectiveStop``. Records, and fails when told to."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.attached: list[Position] = []
        self.exited: list[Any] = []
        self.raises = raises
        self.order: list[str] = []

    async def attach(
        self, position: Position, *, trade_date: dt.date, now: dt.datetime
    ) -> EstablishedPosition:
        self.attached.append(position)
        self.order.append("attach")
        if self.raises is not None:
            raise self.raises
        return EstablishedPosition(
            position=position,
            stop_client_order_id="STOPCID",
            stop_broker_order_id="BROKER-1",
            established_at=now,
        )

    async def exit_now(
        self, target: Any, *, trade_date: dt.date, now: dt.datetime, because: str
    ) -> None:
        self.exited.append((target, because))


class StubCalendar:
    """Records the flags it was asked with; the deadline maths is E04's."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def squareoff_deadline(self, trade_date: dt.date, **kwargs: Any) -> dt.datetime:
        self.calls.append({"trade_date": trade_date, **kwargs})
        return DEADLINE


def _manager(
    *,
    protector: FakeProtector | None = None,
    store: RecordingStore | None = None,
    mirror: RecordingMirror | None = None,
    calendar: StubCalendar | None = None,
    max_quote_age_seconds: float = 60.0,
) -> tuple[PositionManager, FakeProtector, RecordingStore, RecordingMirror, StubCalendar]:
    protector = protector or FakeProtector()
    store = store or RecordingStore()
    mirror = mirror or RecordingMirror()
    calendar = calendar or StubCalendar()
    manager = PositionManager(
        protector=protector,  # type: ignore[arg-type]
        store=store,
        mirror=mirror,
        calendar=calendar,
        exit_buffer_minutes=5,
        max_quote_age_seconds=max_quote_age_seconds,
        metrics=get_metrics(),
    )
    return manager, protector, store, mirror, calendar


def _order(
    *,
    quantity: int = 100,
    filled: int = 100,
    price: str | None = "1200.0000",
    status: OrderStatus = OrderStatus.FILLED,
    side: Side = Side.BUY,
    intent: OrderIntent = OrderIntent.ENTRY,
    symbol: str = "INFY",
) -> Order:
    return Order(
        client_order_id="CID123",
        broker_order_id="BROKER-9",
        correlation_id=CID,
        symbol=symbol,
        side=side,
        order_type=OrderType.MARKET,
        product=Product.MIS,
        quantity=quantity,
        status=status,
        filled_quantity=filled,
        average_price=Decimal(price) if price is not None else None,
        intent=intent,
        placed_at=NOW,
        last_update_at=NOW,
    )


def _sizing(stop: str = "1186.4500", target: str | None = "1230.0000") -> SizingResult:
    return SizingResult(
        quantity=100,
        entry_price=Decimal("1200.0000"),
        stop_price=Decimal(stop),
        target_price=Decimal(target) if target else None,
        capital_at_risk=Decimal("1355.00"),
        binding_constraint="risk_per_trade",
    )


def _position(
    *, quantity: int = 100, entry: str = "1200.0000", stop: str = "1186.4500"
) -> Position:
    return Position(
        position_id=42,
        correlation_id=CID,
        symbol="INFY",
        slot_index=0,
        direction=Direction.LONG,
        quantity=quantity,
        entry_price=Decimal(entry),
        stop_price=Decimal(stop),
        opened_at=NOW,
        squareoff_deadline=DEADLINE,
    )


async def _open(manager: PositionManager, order: Order, sizing: SizingResult) -> Any:
    return await manager.open_from_fill(
        order,
        sizing=sizing,
        slot_index=0,
        trade_date=TRADING_DAY,
        now=NOW,
        is_cas_stock=False,
    )


# ---------------------------------------------------------------------------
# AC1 — a position is opened for what FILLED
# ---------------------------------------------------------------------------


class TestAc1TheQuantityThatFilled:
    @pytest.mark.asyncio
    async def test_a_partial_fill_opens_the_position_that_exists(self) -> None:
        """The defect this story exists to prevent, stated as its test.

        A position recorded as 100 when 40 filled gets a 100-share stop, and
        that stop sells 60 shares that do not exist when it triggers.
        """
        manager, protector, store, _mirror, _cal = _manager()
        tracked = await _open(
            manager, _order(quantity=100, filled=40, price="1201.3000"), _sizing()
        )
        assert tracked.position.quantity == 40
        assert tracked.position.entry_price == Decimal("1201.3000")
        assert protector.attached[0].quantity == 40, "the STOP was sized for the wrong holding"
        assert store.inserts[0]["quantity"] == 40

    @pytest.mark.asyncio
    async def test_a_complete_fill_opens_the_full_quantity(self) -> None:
        """The control. Without it, a manager that always opened 40 would pass
        the test above and nothing else would notice."""
        manager, protector, _s, _m, _c = _manager()
        tracked = await _open(manager, _order(quantity=100, filled=100), _sizing())
        assert tracked.position.quantity == 100
        assert protector.attached[0].quantity == 100

    @pytest.mark.asyncio
    async def test_an_unfilled_entry_opens_nothing_at_all(self) -> None:
        manager, protector, store, mirror, _c = _manager()
        with pytest.raises(NotFilledError, match=r"has filled nothing\. There is no position here"):
            await _open(manager, _order(filled=0, status=OrderStatus.CANCELLED), _sizing())
        assert manager.open_positions() == []
        assert store.inserts == []
        assert mirror.writes == []
        assert protector.attached == []

    @pytest.mark.asyncio
    async def test_a_cancelled_order_that_partly_filled_is_still_a_position(self) -> None:
        """§8.2's documented case: ``PARTIAL -> CANCELLED`` at square-off, and
        the filled quantity is real stock. A status-driven implementation opens
        nothing here and is wrong by a whole position."""
        manager, _p, _s, _m, _c = _manager()
        tracked = await _open(
            manager, _order(quantity=100, filled=30, status=OrderStatus.CANCELLED), _sizing()
        )
        assert tracked.position.quantity == 30

    @pytest.mark.asyncio
    async def test_an_open_order_that_partly_filled_is_still_a_position(self) -> None:
        """Kite reports OPEN for a partially filled order - its own mapping says
        so - which is why status cannot be the gate."""
        manager, _p, _s, _m, _c = _manager()
        tracked = await _open(
            manager, _order(quantity=100, filled=55, status=OrderStatus.OPEN), _sizing()
        )
        assert tracked.position.quantity == 55

    def test_a_fill_larger_than_the_order_is_refused(self) -> None:
        with pytest.raises(ContradictoryFillError, match="cannot fill more"):
            confirm_fill(_order(quantity=10, filled=11))

    def test_a_fill_with_no_price_is_refused(self) -> None:
        """A position that cannot be priced cannot be risked, sized or marked."""
        with pytest.raises(ContradictoryFillError, match="no average price"):
            confirm_fill(_order(filled=40, price=None))

    def test_a_complete_fill_is_reported_complete(self) -> None:
        assert confirm_fill(_order(quantity=10, filled=10)).complete is True
        assert confirm_fill(_order(quantity=10, filled=4)).complete is False

    @pytest.mark.asyncio
    async def test_a_short_entry_becomes_a_short_position(self) -> None:
        manager, _p, _s, _m, _c = _manager()
        tracked = await _open(
            manager, _order(side=Side.SELL), _sizing(stop="1214.0000", target="1170.0000")
        )
        assert tracked.position.direction is Direction.SHORT

    @pytest.mark.asyncio
    async def test_the_deadline_is_asked_for_with_this_stocks_flags(self) -> None:
        """The seam that would silently give every stock the non-CAS deadline."""
        manager, _p, _s, _m, calendar = _manager()
        await manager.open_from_fill(
            _order(),
            sizing=_sizing(),
            slot_index=3,
            trade_date=TRADING_DAY,
            now=NOW,
            is_cas_stock=True,
            is_fno=False,
        )
        assert calendar.calls == [
            {
                "trade_date": TRADING_DAY,
                "is_cas_stock": True,
                "is_fno": False,
                "buffer_minutes": 5,
            }
        ]

    @pytest.mark.asyncio
    async def test_a_naive_timestamp_is_refused(self) -> None:
        manager, _p, _s, _m, _c = _manager()
        with pytest.raises(ValueError, match="naive"):
            await manager.open_from_fill(
                _order(),
                sizing=_sizing(),
                slot_index=0,
                trade_date=TRADING_DAY,
                now=dt.datetime(2026, 8, 25, 5, 0),
                is_cas_stock=False,
            )


# ---------------------------------------------------------------------------
# AC2 — nothing is protected without a verified live stop
# ---------------------------------------------------------------------------


class TestAc2ProtectionIsProved:
    @pytest.mark.asyncio
    async def test_a_failed_stop_produces_no_protected_position(self) -> None:
        manager, _p, _s, mirror, _c = _manager(
            protector=FakeProtector(raises=StopNotEstablishedError("stop refused"))
        )
        with pytest.raises(StopNotEstablishedError, match="stop refused"):
            await _open(manager, _order(), _sizing())
        tracked = manager.tracked("INFY")
        assert isinstance(tracked, ExitingPosition)
        assert not isinstance(tracked, ProtectedPosition)
        assert mirror.last("INFY").protection == "ExitingPosition"
        assert mirror.last("INFY").status is PositionStatus.CLOSING

    def test_the_protected_type_cannot_be_built_from_a_position(self) -> None:
        """Structure, not discipline: there is no constructor that takes a row.

        This is the test that would fail the moment someone 'simplifies'
        ProtectedPosition to hold a Position and a boolean.
        """
        with pytest.raises(TypeError, match=r"got Position\. A position is protected because"):
            ProtectedPosition(_position())  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_the_row_is_written_before_the_stop_is_attached(self) -> None:
        """Ordering, and it is not cosmetic. Dying after the insert costs one
        position; dying after the attach with no row is an unknown position at
        the broker, which §8.3 says trips the kill switch."""
        order_seen: list[str] = []

        class OrderedStore(RecordingStore):
            async def open_position(self, position: dict[str, Any]) -> int:
                order_seen.append("insert")
                return await super().open_position(position)

        protector = FakeProtector()
        protector.order = order_seen
        manager, _p, _s, _m, _c = _manager(protector=protector, store=OrderedStore())
        await _open(manager, _order(), _sizing())
        assert order_seen == ["insert", "attach"]

    @pytest.mark.asyncio
    async def test_the_position_carries_the_id_the_database_gave_it(self) -> None:
        manager, protector, store, _m, _c = _manager()
        tracked = await _open(manager, _order(), _sizing())
        assert tracked.position.position_id == store.next_id
        assert protector.attached[0].position_id == store.next_id, (
            "the stop was attached to a position the database had not identified"
        )

    @pytest.mark.asyncio
    async def test_a_naked_position_error_propagates_untouched(self) -> None:
        """The session is already halted by the time this arrives. The manager
        must not swallow it into 'exiting' - there is no live exit.

        CHANGED 16 Nov 2026 (audit TRD-006): it is now booked as UNVERIFIED.
        Leaving it out of the book left a persisted OPEN row and a real holding
        that the square-off timer (which walks only the book) never time-exited
        and reconciliation never re-tried."""
        manager, _p, _s, mirror, _c = _manager(
            protector=FakeProtector(raises=NakedPositionError("could not exit"))
        )
        with pytest.raises(NakedPositionError, match="could not exit"):
            await _open(manager, _order(), _sizing())
        assert isinstance(manager.tracked("INFY"), UnverifiedPosition)
        assert len(mirror.writes) == 1

    async def test_an_unreadable_stop_is_booked_unverified(self) -> None:
        """TRD-006: the stop's verifying read raised. Not established, not failed."""
        from algotrader.execution.protective_stop import StopUnverifiedError

        manager, _p, _s, _m, _c = _manager(
            protector=FakeProtector(raises=StopUnverifiedError("read failed"))
        )
        with pytest.raises(StopUnverifiedError, match="read failed"):
            await _open(manager, _order(), _sizing())
        assert isinstance(manager.tracked("INFY"), UnverifiedPosition)


# ---------------------------------------------------------------------------
# AC3 — an exiting position stays held until its exit FILLS
# ---------------------------------------------------------------------------


class TestAc3TheExitMustFill:
    async def _exiting(self) -> tuple[PositionManager, RecordingStore, RecordingMirror]:
        manager, _p, store, mirror, _c = _manager(
            protector=FakeProtector(raises=StopNotEstablishedError("stop refused"))
        )
        with pytest.raises(StopNotEstablishedError, match="stop refused"):
            await _open(manager, _order(), _sizing())
        return manager, store, mirror

    @pytest.mark.asyncio
    async def test_the_position_is_still_held_before_the_exit_fills(self) -> None:
        manager, store, _m = await self._exiting()
        assert isinstance(manager.tracked("INFY"), ExitingPosition)
        assert store.closes == [], "closed on the strength of an exit being placed"

    @pytest.mark.asyncio
    async def test_a_filled_exit_closes_the_position(self) -> None:
        manager, store, mirror = await self._exiting()
        result = await manager.confirm_exit(
            _order(
                quantity=100,
                filled=100,
                price="1195.0000",
                side=Side.SELL,
                intent=OrderIntent.SQUAREOFF,
            ),
            now=NOW,
        )
        assert result is None
        assert manager.tracked("INFY") is None
        assert mirror.clears == ["INFY"]
        (close,) = store.closes
        assert close["exit_price"] == Decimal("1195.0000")
        assert close["exit_reason"] == ExitReason.UNPROTECTED.value
        assert close["realized_pnl"] == Decimal("-500.0000")

    @pytest.mark.asyncio
    async def test_a_partially_filled_exit_does_not_close_the_position(self) -> None:
        """A half-exited position is still a position. Calling it closed is the
        same mistake as opening one for the quantity ordered."""
        manager, store, mirror = await self._exiting()
        result = await manager.confirm_exit(
            _order(quantity=100, filled=60, price="1195.0000", side=Side.SELL), now=NOW
        )
        assert isinstance(result, ExitingPosition)
        assert store.closes == []
        assert mirror.clears == []
        assert manager.tracked("INFY") is not None

    @pytest.mark.asyncio
    async def test_the_exit_reason_is_its_own_member(self) -> None:
        """Not STOP (no stop existed), not MANUAL (no human), not KILLSWITCH
        (the session was not halted). Each would send a reader somewhere wrong."""
        manager, store, _m = await self._exiting()
        await manager.confirm_exit(_order(side=Side.SELL, price="1195.0000"), now=NOW)
        assert store.closes[0]["exit_reason"] == "UNPROTECTED"

    @pytest.mark.asyncio
    async def test_an_exit_for_something_we_do_not_hold_is_ignored(self) -> None:
        manager, _p, store, _m, _c = _manager()
        assert await manager.confirm_exit(_order(symbol="WIPRO", side=Side.SELL), now=NOW) is None
        assert store.closes == []

    @pytest.mark.asyncio
    async def test_the_excursions_are_persisted_on_close(self) -> None:
        """The columns existed since the first migration and nothing wrote them."""
        manager, store, _m = await self._exiting()
        await manager.mark(_quote("1240.0000"), now=NOW)
        await manager.mark(_quote("1150.0000"), now=NOW)
        await manager.confirm_exit(_order(side=Side.SELL, price="1195.0000"), now=NOW)
        close = store.closes[0]
        assert close["max_favourable_excursion"] == Decimal("4000.0000")
        assert close["max_adverse_excursion"] == Decimal("-5000.0000")


# ---------------------------------------------------------------------------
# AC4 — marking to market
# ---------------------------------------------------------------------------


class _Quote:
    def __init__(self, ltp: str, *, symbol: str = "INFY", as_of: dt.datetime = NOW) -> None:
        self.symbol = symbol
        self.ltp = Decimal(ltp)
        self.as_of = as_of


def _quote(ltp: str, **kwargs: Any) -> _Quote:
    return _Quote(ltp, **kwargs)


class TestAc4Marks:
    @pytest.mark.asyncio
    async def test_an_unmarked_position_reports_none_rather_than_zero(self) -> None:
        """'We have not priced this' and 'this is flat' are different facts."""
        manager, _p, _s, _m, _c = _manager()
        tracked = await _open(manager, _order(), _sizing())
        assert tracked.marks.unrealised_pnl is None
        assert tracked.marks.max_favourable_excursion == Decimal("0")

    @pytest.mark.asyncio
    async def test_marking_updates_pnl_and_the_mirror(self) -> None:
        manager, _p, _s, mirror, _c = _manager()
        await _open(manager, _order(), _sizing())
        tracked = await manager.mark(_quote("1210.0000"), now=NOW)
        assert tracked is not None
        assert tracked.marks.unrealised_pnl == Decimal("1000.0000")
        assert mirror.last("INFY").unrealised_pnl == Decimal("1000.0000")

    @pytest.mark.asyncio
    async def test_a_stale_quote_does_not_mark(self) -> None:
        """A stale mark is worse than no mark: the daily-loss halt reads this."""
        manager, _p, _s, mirror, _c = _manager(max_quote_age_seconds=30.0)
        await _open(manager, _order(), _sizing())
        writes_before = len(mirror.writes)
        tracked = await manager.mark(
            _quote("1210.0000", as_of=NOW - dt.timedelta(seconds=90)), now=NOW
        )
        assert tracked is not None
        assert tracked.marks.unrealised_pnl is None
        assert len(mirror.writes) == writes_before

    @pytest.mark.asyncio
    async def test_marking_a_symbol_we_do_not_hold_is_a_no_op(self) -> None:
        manager, _p, _s, _m, _c = _manager()
        assert await manager.mark(_quote("1210.0000", symbol="WIPRO"), now=NOW) is None

    @pytest.mark.asyncio
    async def test_the_book_total_refuses_when_anything_is_unpriced(self) -> None:
        """Fail closed: a total that omits the position nobody could price is
        wrong in the direction of continuing to trade."""
        manager, _p, _s, _m, _c = _manager()
        await _open(manager, _order(), _sizing())
        assert manager.unrealised_pnl is None
        await manager.mark(_quote("1210.0000"), now=NOW)
        assert manager.unrealised_pnl == Decimal("1000.0000")

    def test_an_empty_book_is_flat_not_unknown(self) -> None:
        manager, _p, _s, _m, _c = _manager()
        assert manager.unrealised_pnl == Decimal("0")

    @settings(max_examples=60, deadline=None)
    @given(
        prices=st.lists(
            st.decimals(min_value=800, max_value=1600, places=2), min_size=1, max_size=25
        )
    )
    def test_mfe_and_mae_are_the_extremes_of_unrealised_pnl(self, prices: list[Decimal]) -> None:
        """The property, over sequences longer than anyone would hand-write."""
        position = _position()
        marks = Marks()
        for price in prices:
            marks = marks.marked(position, price, now=NOW)
        pnls = [position.unrealized_pnl(p) for p in prices]
        assert marks.max_favourable_excursion == max(max(pnls), Decimal("0"))
        assert marks.max_adverse_excursion == min(min(pnls), Decimal("0"))
        assert marks.unrealised_pnl == pnls[-1]

    @settings(max_examples=60, deadline=None)
    @given(
        prices=st.lists(
            st.decimals(min_value=800, max_value=1600, places=2), min_size=2, max_size=25
        )
    )
    def test_the_extremes_never_move_the_wrong_way(self, prices: list[Decimal]) -> None:
        position = _position()
        marks = Marks()
        for price in prices:
            nxt = marks.marked(position, price, now=NOW)
            assert nxt.max_favourable_excursion >= marks.max_favourable_excursion
            assert nxt.max_adverse_excursion <= marks.max_adverse_excursion
            marks = nxt


# ---------------------------------------------------------------------------
# AC5 — a restored position is never presumed protected
# ---------------------------------------------------------------------------


def _row(**over: Any) -> dict[str, Any]:
    row = {
        "position_id": 7,
        "correlation_id": CID,
        "symbol": "INFY",
        "strategy_id": "orb_long_v1",
        "slot_index": 1,
        "direction": "LONG",
        "quantity": 50,
        "entry_price": Decimal("1200.0000"),
        "stop_price": Decimal("1186.4500"),
        "target_price": None,
        "opened_at": NOW,
        "squareoff_deadline": DEADLINE,
        "status": "OPEN",
        "closed_at": None,
        "exit_price": None,
        "exit_reason": None,
        "realized_pnl": None,
        "max_favourable_excursion": Decimal("2400.0000"),
        "max_adverse_excursion": Decimal("-800.0000"),
    }
    row.update(over)
    return row


class TestAc5RestoreNeverPresumesProtection:
    @pytest.mark.asyncio
    async def test_every_restored_position_is_unverified(self) -> None:
        """``stop_price`` is NOT NULL on every row, so a row can say nothing
        about whether an ORDER is protecting anything."""
        manager, _p, _s, _m, _c = _manager(store=RecordingStore(rows=[_row(), _row(symbol="TCS")]))
        restored = await manager.restore()
        assert len(restored) == 2
        assert all(isinstance(r, UnverifiedPosition) for r in restored)
        assert not any(isinstance(r, ProtectedPosition) for r in manager.open_positions())

    @pytest.mark.asyncio
    async def test_restore_brings_back_the_excursions(self) -> None:
        """Without the repository fix these came back as zero, silently."""
        manager, _p, _s, _m, _c = _manager(store=RecordingStore(rows=[_row()]))
        (restored,) = await manager.restore()
        assert restored.marks.max_favourable_excursion == Decimal("2400.0000")
        assert restored.marks.max_adverse_excursion == Decimal("-800.0000")

    @pytest.mark.asyncio
    async def test_a_row_without_excursions_restores_to_zero_not_none(self) -> None:
        manager, _p, _s, _m, _c = _manager(
            store=RecordingStore(
                rows=[_row(max_favourable_excursion=None, max_adverse_excursion=None)]
            )
        )
        (restored,) = await manager.restore()
        assert restored.marks.max_favourable_excursion == Decimal("0")

    @pytest.mark.asyncio
    async def test_a_restored_position_can_be_marked(self) -> None:
        """The control: restoring into a state nothing can use would satisfy
        every assertion above."""
        manager, _p, _s, _m, _c = _manager(store=RecordingStore(rows=[_row()]))
        await manager.restore()
        tracked = await manager.mark(_quote("1210.0000"), now=NOW)
        assert tracked is not None
        assert tracked.marks.unrealised_pnl == Decimal("500.0000")

    @pytest.mark.asyncio
    async def test_restoring_keeps_the_database_identity(self) -> None:
        manager, _p, _s, _m, _c = _manager(store=RecordingStore(rows=[_row()]))
        (restored,) = await manager.restore()
        assert restored.position.position_id == 7


class TestReplayingAFill:
    """SIT-004. The broker keeps reporting an entry as FILLED after a restart."""

    @pytest.mark.asyncio
    async def test_a_symbol_already_held_is_not_opened_twice(self) -> None:
        manager, protector, store, _m, _c = _manager()
        await _open(manager, _order(), _sizing())
        with pytest.raises(PositionAlreadyHeldError, match="already held"):
            await _open(manager, _order(), _sizing())
        assert len(store.inserts) == 1
        assert len(protector.attached) == 1, "a second stop was placed on one holding"

    @pytest.mark.asyncio
    async def test_a_restored_position_blocks_the_replay_too(self) -> None:
        """The case that matters: after a restart the book is rebuilt from rows,
        and THAT is what has to stop the re-open."""
        manager, protector, _s, _m, _c = _manager(store=RecordingStore(rows=[_row()]))
        await manager.restore()
        with pytest.raises(
            PositionAlreadyHeldError, match=r"Nothing was opened\. Re-opening would put a second"
        ):
            await _open(manager, _order(), _sizing())
        assert protector.attached == []

    @pytest.mark.asyncio
    async def test_an_unfilled_replay_still_reports_the_fill_first(self) -> None:
        """Ordering: nothing filled means there is nothing to open, whatever
        else is true. The fill is the more specific answer."""
        manager, _p, _s, _m, _c = _manager()
        await _open(manager, _order(), _sizing())
        with pytest.raises(NotFilledError, match=r"has filled nothing\. There is no position here"):
            await _open(manager, _order(filled=0), _sizing())

    @pytest.mark.asyncio
    async def test_a_different_symbol_still_opens(self) -> None:
        """The control. A manager that refused every second call would pass
        every test above and trade exactly one position a day."""
        manager, _p, _s, _m, _c = _manager()
        await _open(manager, _order(), _sizing())
        tracked = await _open(manager, _order(symbol="WIPRO"), _sizing())
        assert tracked.position.symbol == "WIPRO"


# ---------------------------------------------------------------------------
# The fill that lands through its own stop
# ---------------------------------------------------------------------------


class TestAFillThroughItsOwnStop:
    @pytest.mark.asyncio
    async def test_it_is_exited_rather_than_kept(self) -> None:
        """A long that fills BELOW its approved stop is already past it. No stop
        can be placed that would not trigger instantly."""
        manager, protector, _s, _m, _c = _manager()
        with pytest.raises(
            UnprotectableFillError, match=r"on the wrong side of entry\. The holding"
        ):
            await _open(manager, _order(price="1180.0000"), _sizing(stop="1186.4500"))
        assert len(protector.exited) == 1
        target, because = protector.exited[0]
        assert target.symbol == "INFY"
        assert target.quantity == 100
        assert target.direction is Direction.LONG
        assert "stop is already breached" in because
        assert manager.open_positions() == []

    @pytest.mark.asyncio
    async def test_nothing_is_persisted_for_it(self) -> None:
        """A row claiming a stop that is not on the protective side of entry
        would be a false record. The exit order carries the correlation_id."""
        manager, _p, store, mirror, _c = _manager()
        with pytest.raises(
            UnprotectableFillError, match=r"on the wrong side of entry\. The holding"
        ):
            await _open(manager, _order(price="1180.0000"), _sizing(stop="1186.4500"))
        assert store.inserts == []
        assert mirror.writes == []

    @pytest.mark.asyncio
    async def test_the_stop_is_never_attached_for_it(self) -> None:
        manager, protector, _s, _m, _c = _manager()
        with pytest.raises(
            UnprotectableFillError, match=r"on the wrong side of entry\. The holding"
        ):
            await _open(manager, _order(price="1186.4500"), _sizing(stop="1186.4500"))
        assert protector.attached == [], "a stop was attached at the entry price"

    @pytest.mark.asyncio
    async def test_a_short_that_fills_above_its_stop_is_also_exited(self) -> None:
        manager, protector, _s, _m, _c = _manager()
        with pytest.raises(
            UnprotectableFillError, match=r"on the wrong side of entry\. The holding"
        ):
            await _open(
                manager,
                _order(side=Side.SELL, price="1220.0000"),
                _sizing(stop="1214.0000", target="1170.0000"),
            )
        assert protector.exited[0][0].direction is Direction.SHORT

    @pytest.mark.asyncio
    async def test_a_fill_just_inside_the_stop_is_kept(self) -> None:
        """The control, and it is the one that matters: a manager that exited
        every fill would pass all four tests above."""
        manager, protector, _s, _m, _c = _manager()
        tracked = await _open(manager, _order(price="1186.4600"), _sizing(stop="1186.4500"))
        assert isinstance(tracked, ProtectedPosition)
        assert protector.exited == []


class TestTheStopFollowsTheFill:
    """Audit RSK-013: the entry is MARKET and the sizer sized from the trigger,
    so keeping the sizer's stop with the real fill made realised risk
    qty x |fill - stop| - 116% of the budget at a 10-rupee slip.

    Trigger 1200, stop 1186.45: the distance is 13.55, and qty x 13.55 is the
    approved risk. Every expectation below is that distance applied by hand.
    """

    @pytest.mark.asyncio
    async def test_an_adverse_fill_moves_the_stop_with_it(self) -> None:
        """Long filled at 1210: stop 1210 - 13.55 = 1196.45, not 1186.45."""
        manager, protector, store, _m, _c = _manager()
        await _open(manager, _order(price="1210.0000"), _sizing())
        assert protector.attached[0].stop_price == Decimal("1196.4500")
        assert store.inserts[0]["stop_price"] == Decimal("1196.4500")
        risk = (Decimal("1210") - protector.attached[0].stop_price) * 100
        assert risk == Decimal("1355.00"), "realised risk is the approved risk"

    @pytest.mark.asyncio
    async def test_a_favourable_fill_keeps_the_approved_stop(self) -> None:
        """Long filled at 1190: 1190 - 13.55 = 1176.45 would LOOSEN it; kept at 1186.45."""
        manager, protector, _s, _m, _c = _manager()
        await _open(manager, _order(price="1190.0000"), _sizing())
        assert protector.attached[0].stop_price == Decimal("1186.4500")

    @pytest.mark.asyncio
    async def test_a_short_filled_low_moves_its_stop_down(self) -> None:
        """Short, trigger 1200, stop 1214 (distance 14), filled at 1190:
        stop 1190 + 14 = 1204."""
        manager, protector, _s, _m, _c = _manager()
        await _open(
            manager,
            _order(side=Side.SELL, price="1190.0000"),
            _sizing(stop="1214.0000", target="1170.0000"),
        )
        assert protector.attached[0].stop_price == Decimal("1204.0000")

    @pytest.mark.asyncio
    async def test_the_target_moves_with_the_fill(self) -> None:
        """E15-S07, through the path that opens a position: trigger 1200 and
        target 1230 (a reward of 30); filled at 1210 the target is 1240, so the
        exit timer takes the policy's R from where the position opened."""
        manager, protector, store, _m, _c = _manager()
        await _open(manager, _order(price="1210.0000"), _sizing())
        assert protector.attached[0].target_price == Decimal("1240.0000")
        assert store.inserts[0]["target_price"] == Decimal("1240.0000")

    @pytest.mark.asyncio
    async def test_a_short_target_moves_with_its_fill(self) -> None:
        manager, protector, _s, _m, _c = _manager()
        await _open(
            manager,
            _order(side=Side.SELL, price="1190.0000"),
            _sizing(stop="1214.0000", target="1170.0000"),
        )
        assert protector.attached[0].target_price == Decimal("1160.0000")

    def test_the_rule_never_loosens(self) -> None:
        sizing = _sizing()
        for fill in ("1150", "1187", "1200", "1250"):
            assert anchored_stop(Direction.LONG, fill=Decimal(fill), sizing=sizing) >= Decimal(
                "1186.4500"
            )


# ---------------------------------------------------------------------------
# Counters, against the real registry (QA-E15-13)
# ---------------------------------------------------------------------------


class TestTheCountersExistOnTheRealMetrics:
    def _names(self) -> set[str]:
        return {
            sample.name for metric in get_metrics().registry.collect() for sample in metric.samples
        }

    def test_every_counter_this_module_increments_is_registered(self) -> None:
        """QA-E15-13 was two counters read by ``getattr`` and registered
        nowhere - satisfied by a double and by nothing else."""
        assert {
            "positions_opened_total",
            "partial_fills_total",
            "unprotectable_fills_total",
        } <= self._names()

    @pytest.mark.asyncio
    async def test_a_partial_fill_is_counted(self) -> None:
        manager, _p, _s, _m, _c = _manager()
        await _open(manager, _order(quantity=100, filled=40), _sizing())
        assert _counter("partial_fills_total") == 1
        assert _counter("positions_opened_total") == 1

    @pytest.mark.asyncio
    async def test_an_unprotectable_fill_is_counted_separately(self) -> None:
        manager, _p, _s, _m, _c = _manager()
        with pytest.raises(
            UnprotectableFillError, match=r"on the wrong side of entry\. The holding"
        ):
            await _open(manager, _order(price="1180.0000"), _sizing())
        assert _counter("unprotectable_fills_total") == 1
        assert _counter("positions_opened_total") == 0


def _counter(name: str) -> float:
    for metric in get_metrics().registry.collect():
        for sample in metric.samples:
            if sample.name == name:
                return sample.value
    raise AssertionError(f"{name} is registered nowhere")


# ===========================================================================
# E15-S12 — the entry plan registry
# ===========================================================================

from algotrader.execution.positions import EntryPlan  # noqa: E402


def _entry_plan(stop: str = "1186.4500", quantity: int = 100) -> EntryPlan:
    return EntryPlan(
        sizing=_sizing(stop=stop).model_copy(update={"quantity": quantity}),
        slot_index=0,
        is_cas_stock=False,
    )


class TestTheEntryPlanRegistry:
    def test_a_registered_plan_is_found_by_its_key(self) -> None:
        manager, *_ = _manager()
        plan = _entry_plan()
        manager.expect_fill("K1", plan)
        assert manager.plan_for("K1") is plan
        assert manager.plan_for("K2") is None

    def test_registering_the_same_plan_twice_is_harmless(self) -> None:
        manager, *_ = _manager()
        manager.expect_fill("K1", _entry_plan())
        manager.expect_fill("K1", _entry_plan())
        assert manager.plan_for("K1") is not None

    def test_a_different_plan_under_one_key_is_refused(self) -> None:
        """One key names one decision; a second plan would silently re-size it."""
        from algotrader.execution.positions import PositionError

        manager, *_ = _manager()
        manager.expect_fill("K1", _entry_plan(stop="1186.4500"))
        with pytest.raises(PositionError, match="one decision"):
            manager.expect_fill("K1", _entry_plan(stop="1180.0000"))

    def test_forgetting_removes_it(self) -> None:
        manager, *_ = _manager()
        manager.expect_fill("K1", _entry_plan())
        manager.forget("K1")
        manager.forget("K1")
        assert manager.plan_for("K1") is None

    def test_a_plan_sized_to_nothing_is_refused(self) -> None:
        with pytest.raises(ValueError, match="sized to nothing"):
            _entry_plan(quantity=0)

    def test_a_negative_slot_is_refused(self) -> None:
        with pytest.raises(ValueError, match="negative"):
            EntryPlan(sizing=_sizing(), slot_index=-1, is_cas_stock=False)


class TestTheCalendarIsRequiredUpFront:
    """E15-S12: without one, the manager failed at its first booking instead."""

    def test_no_calendar_is_refused_at_construction(self) -> None:
        with pytest.raises(TypeError, match="squareoff_deadline"):
            PositionManager(
                protector=FakeProtector(),  # type: ignore[arg-type]
                store=RecordingStore(),
                mirror=RecordingMirror(),
                calendar=None,
            )

    def test_a_calendar_without_deadlines_is_refused(self) -> None:
        with pytest.raises(TypeError, match="squareoff_deadline"):
            PositionManager(
                protector=FakeProtector(),  # type: ignore[arg-type]
                store=RecordingStore(),
                mirror=RecordingMirror(),
                calendar=object(),
            )


class TestTheTargetMovesWithTheFill:
    """E15-S07: the exit timer takes profit at target_price, so it must be the
    policy's R from where the position OPENED, not from the trigger."""

    @staticmethod
    def _sizing(target: Decimal | None) -> Any:
        from algotrader.common.models.trading import SizingResult

        return SizingResult(
            quantity=10,
            entry_price=Decimal("1000"),
            stop_price=Decimal("985"),
            target_price=target,
            capital_at_risk=Decimal("150"),
            binding_constraint="risk",
        )

    def test_a_long_target_is_the_reward_from_the_fill(self) -> None:
        from algotrader.execution.positions import anchored_target

        sizing = self._sizing(Decimal("1030"))
        assert anchored_target(Direction.LONG, fill=Decimal("1004"), sizing=sizing) == Decimal(
            "1034"
        )

    def test_a_short_target_likewise(self) -> None:
        from algotrader.common.models.trading import SizingResult
        from algotrader.execution.positions import anchored_target

        sizing = SizingResult(
            quantity=10,
            entry_price=Decimal("1000"),
            stop_price=Decimal("1015"),
            target_price=Decimal("970"),
            capital_at_risk=Decimal("150"),
            binding_constraint="risk",
        )
        assert anchored_target(Direction.SHORT, fill=Decimal("996"), sizing=sizing) == Decimal(
            "966"
        )

    def test_no_target_stays_no_target(self) -> None:
        from algotrader.execution.positions import anchored_target

        assert (
            anchored_target(Direction.LONG, fill=Decimal("1004"), sizing=self._sizing(None)) is None
        )


class TestATargetMustBeOnTheProfitSide:
    """A target at or through the entry would read as reached at once and exit
    at market on the first sweep."""

    @pytest.mark.parametrize(
        ("direction", "stop", "target"),
        [
            (Direction.LONG, "990", "1000"),
            (Direction.LONG, "990", "995"),
            (Direction.SHORT, "1010", "1000"),
            (Direction.SHORT, "1010", "1005"),
        ],
    )
    def test_a_target_on_the_wrong_side_is_refused(
        self, direction: Direction, stop: str, target: str
    ) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match="target must be"):
            _target_position(direction, Decimal(stop), Decimal(target))

    def test_a_target_on_the_profit_side_builds(self) -> None:
        assert _target_position(Direction.LONG, Decimal("990"), Decimal("1020")).target_price


def _target_position(direction: Direction, stop: Decimal, target: Decimal) -> Any:
    import datetime as _dt
    from uuid import uuid4 as _uuid4

    from algotrader.common.calendar import IST as _IST
    from algotrader.common.models.trading import Position as _Position

    opened = _dt.datetime(2026, 8, 20, 10, 0, tzinfo=_IST).astimezone(_dt.UTC)
    return _Position(
        correlation_id=_uuid4(),
        symbol="INFY",
        slot_index=0,
        direction=direction,
        quantity=10,
        entry_price=Decimal("1000"),
        stop_price=stop,
        target_price=target,
        opened_at=opened,
        squareoff_deadline=opened.replace(hour=9, minute=45),
    )
