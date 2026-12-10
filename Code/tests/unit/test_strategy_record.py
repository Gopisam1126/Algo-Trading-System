"""E12-S10: a strategy's trades from the order book - the loss limit's arithmetic, or nothing."""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from algotrader.execution.day_stats import day_statistics
from algotrader.execution.strategy_record import OrderBookTrades, strategy_trades

T0 = dt.datetime(2026, 12, 7, 4, 0, tzinfo=dt.UTC)


def _order(cid: uuid.UUID, side: str, qty: int, price: str | None, at: dt.datetime) -> dict:
    return {
        "correlation_id": cid,
        "symbol": "INFY",
        "side": side,
        "filled_quantity": qty,
        "average_price": None if price is None else Decimal(price),
        "last_update_at": at,
    }


def _position(cid: uuid.UUID, pid: int, closed: dt.datetime, **over: Any) -> dict:
    return {
        "position_id": pid,
        "correlation_id": cid,
        "entry_price": Decimal("1500"),
        "stop_price": Decimal("1490"),
        "quantity": 10,
        "opened_at": closed - dt.timedelta(hours=2),
        "closed_at": closed,
        "exit_reason": "STOP",
        **over,
    }


def _trip(pid: int, exit_price: str, closed: dt.datetime) -> tuple[dict, list[dict]]:
    cid = uuid.uuid4()
    orders = [
        _order(cid, "BUY", 10, "1500", closed - dt.timedelta(hours=2)),
        _order(cid, "SELL", 10, exit_price, closed),
    ]
    return _position(cid, pid, closed), orders


class TestTheArithmeticIsTheDayReports:
    def test_net_and_r_equal_the_day_statistics_for_the_same_orders(self) -> None:
        a_pos, a_orders = _trip(1, "1490", T0 + dt.timedelta(hours=3))  # stopped: -100 gross
        b_pos, b_orders = _trip(2, "1525", T0 + dt.timedelta(hours=4))  # +250 gross
        record = strategy_trades([a_pos, b_pos], a_orders + b_orders)
        assert record is not None
        report = day_statistics(
            trade_date=T0.date(),
            orders=a_orders + b_orders,
            closed_positions=[a_pos, b_pos],
            last_price=lambda _s: None,
        )
        assert report is not None
        assert [(t.net, t.net_r) for t in record] == [(t.net, t.r_multiple) for t in report.trades]
        # Net of charges: below the gross -100 and +250.
        assert record[0].net < Decimal(-100) and Decimal(0) < record[1].net < Decimal(250)
        assert record[0].net_r < Decimal(-1)  # a full stop plus its charges

    def test_oldest_close_first_whatever_order_the_rows_came_in(self) -> None:
        late_pos, late_orders = _trip(9, "1510", T0 + dt.timedelta(days=2))
        early_pos, early_orders = _trip(3, "1495", T0)
        record = strategy_trades([late_pos, early_pos], late_orders + early_orders)
        assert record is not None and [t.position_id for t in record] == [3, 9]

    def test_no_rows_is_no_trades(self) -> None:
        assert strategy_trades([], []) == ()


class TestWhatCannotBeAccountedForIsUnknownNotLeftOut:
    def test_a_fill_with_no_price(self) -> None:
        pos, orders = _trip(1, "1490", T0)
        orders[1]["average_price"] = None
        assert strategy_trades([pos], orders) is None

    def test_a_closed_row_its_orders_do_not_flatten(self) -> None:
        pos, orders = _trip(1, "1490", T0)
        assert strategy_trades([pos], orders[:1]) is None  # the exit is not ours

    def test_a_closed_row_with_no_orders_at_all(self) -> None:
        pos, _ = _trip(1, "1490", T0)
        assert strategy_trades([pos], []) is None

    def test_a_row_with_no_risk_to_divide_by(self) -> None:
        pos, orders = _trip(1, "1490", T0)
        pos["stop_price"] = pos["entry_price"]
        assert strategy_trades([pos], orders) is None

    def test_one_bad_trade_makes_the_whole_record_unknown(self) -> None:
        good_pos, good_orders = _trip(1, "1510", T0)
        bad_pos, bad_orders = _trip(2, "1490", T0 + dt.timedelta(hours=1))
        assert strategy_trades([good_pos, bad_pos], good_orders + bad_orders[:1]) is None


class TestTheSource:
    def test_it_asks_for_the_orders_of_exactly_its_positions(self) -> None:
        pos, orders = _trip(1, "1510", T0)
        asked: list[Any] = []

        class Positions:
            async def closed_for_strategy(self, strategy_id: str) -> list[dict]:
                assert strategy_id == "orb_classic"
                return [pos]

        class Orders:
            async def orders_for_correlations(self, ids: Any) -> list[dict]:
                asked.extend(ids)
                return orders

        record = asyncio.run(OrderBookTrades(Positions(), Orders()).closed_trades("orb_classic"))
        assert asked == [pos["correlation_id"]]
        assert record is not None and len(record) == 1

    def test_a_strategy_that_never_traded_asks_for_no_orders(self) -> None:
        class Positions:
            async def closed_for_strategy(self, strategy_id: str) -> list[dict]:
                return []

        class Orders:
            async def orders_for_correlations(self, ids: Any) -> list[dict]:
                raise AssertionError("nothing to ask for")

        assert asyncio.run(OrderBookTrades(Positions(), Orders()).closed_trades("x")) == ()
