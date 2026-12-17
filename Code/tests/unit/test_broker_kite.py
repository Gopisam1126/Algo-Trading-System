"""Behaviour of the Kite adapters, against a fake client (E02-S03/S04/S06/S07).

No network and no credentials. What is under test is this codebase's handling
of the broker's shapes — the SDK is not the thing being verified.

The fake deliberately returns the payload shapes Kite documents, including the
awkward ones: naive IST timestamps, prices as strings, a status vocabulary
wider than ours.
"""

from __future__ import annotations

import datetime as dt
import logging
import uuid
from decimal import Decimal
from typing import Any, ClassVar

import pytest

from algotrader.broker.adapter import AmbiguousOrderError, DuplicateBrokerOrderError
from algotrader.broker.kite import mapping
from algotrader.broker.kite.auth import KiteAuthManager, next_expiry
from algotrader.broker.kite.instruments import InstrumentSync, tick_grid_is_respected
from algotrader.broker.kite.market_data import MAX_UNMAPPABLE_NAMED, KiteMarketDataAdapter
from algotrader.broker.kite.trading import KiteTradingAdapter, StaleMarginError
from algotrader.common.enums import Exchange, OrderIntent, OrderStatus, OrderType, Product, Side
from algotrader.common.models.market import Instrument
from algotrader.common.models.trading import OrderRequest
from algotrader.common.secrets import SecretString
from tests.doubles import CountingLimiter, kite_nse_dump
from tests.kite_account import check_place_order


def _auth() -> KiteAuthManager:
    auth = KiteAuthManager(
        api_key="pubkey", api_secret=SecretString("secret_value_x"), client_id="AB1234"
    )
    auth.adopt_token("access_token_value")
    return auth


class FakeKite:
    """Stands in for ``KiteConnect``, returning documented payload shapes."""

    def __init__(self, **canned: Any) -> None:
        self.canned = canned
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def place_order(self, **kwargs: Any) -> str:
        check_place_order(kwargs)  # SDK keywords and tag shape (audit ENG-008, E24-S08)
        self.calls.append(("place_order", kwargs))
        if isinstance(self.canned.get("place_order"), Exception):
            raise self.canned["place_order"]
        return self.canned.get("place_order", "240819000000001")

    def modify_order(self, **kwargs: Any) -> str:
        self.calls.append(("modify_order", kwargs))
        return "240819000000001"

    def cancel_order(self, **kwargs: Any) -> str:
        self.calls.append(("cancel_order", kwargs))
        return "240819000000001"

    def orders(self) -> list[dict[str, Any]]:
        self.calls.append(("orders", {}))
        return self.canned.get("orders", [])

    def positions(self) -> dict[str, Any]:
        self.calls.append(("positions", {}))
        return self.canned.get("positions", {"net": []})

    def margins(self, segment: str) -> dict[str, Any]:
        self.calls.append(("margins", {"segment": segment}))
        return self.canned.get("margins", {})

    def instruments(self, exchange: str) -> list[dict[str, Any]]:
        self.calls.append(("instruments", {"exchange": exchange}))
        return self.canned.get("instruments", [])

    def historical_data(self, *args: Any) -> list[dict[str, Any]]:
        self.calls.append(("historical_data", {"args": args}))
        return self.canned.get("historical_data", [])

    def ltp(self, symbols: list[str]) -> dict[str, Any]:
        self.calls.append(("ltp", {"symbols": symbols}))
        return self.canned.get("ltp", {})


def _order_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "order_id": "240819000000001",
        "tag": "a" * 20,
        "tradingsymbol": "INFY",
        "transaction_type": "BUY",
        "order_type": "MARKET",
        "product": "MIS",
        "quantity": 10,
        "price": 0,
        "trigger_price": 0,
        "status": "COMPLETE",
        "filled_quantity": 10,
        "average_price": "1502.35",
        # Kite returns NAIVE IST datetimes.
        "order_timestamp": dt.datetime(2026, 8, 19, 9, 20, 15),
        "status_message": None,
    }
    row.update(overrides)
    return row


def _request(**overrides: Any) -> OrderRequest:
    base: dict[str, Any] = {
        "client_order_id": "a" * 32,
        "correlation_id": uuid.uuid4(),
        "symbol": "INFY",
        "side": Side.BUY,
        "order_type": OrderType.MARKET,
        "product": Product.MIS,
        "quantity": 10,
        "intent": OrderIntent.ENTRY,
        "market_protection": Decimal(-1),
    }
    base.update(overrides)
    return OrderRequest(**base)


class TestPriceAndTimeConversion:
    def test_paise_convert_exactly(self) -> None:
        """Float division here would introduce error into every price."""
        assert mapping.paise_to_rupees(250075) == Decimal("2500.75")
        assert isinstance(mapping.paise_to_rupees(1), Decimal)

    def test_a_naive_broker_timestamp_is_treated_as_ist(self) -> None:
        """Reading it as UTC would shift every order 5h30m into the past and
        silently corrupt any time-ordered reconstruction of a trade."""
        parsed = mapping.parse_broker_timestamp(dt.datetime(2026, 8, 19, 9, 20, 0))
        assert parsed.tzinfo is dt.UTC
        assert parsed == dt.datetime(2026, 8, 19, 3, 50, 0, tzinfo=dt.UTC)

    def test_an_unparseable_timestamp_raises(self) -> None:
        with pytest.raises(mapping.MappingError, match="unparseable broker timestamp"):
            mapping.parse_broker_timestamp("not a time")

    def test_an_unknown_status_becomes_reconcile_required(self) -> None:
        """Guessing OPEN would strand a position; guessing REJECTED would
        fabricate one. Escalating is the only safe answer."""
        assert mapping.status_in("SOME NEW STATUS") is OrderStatus.RECONCILE_REQUIRED

    def test_known_statuses_map(self) -> None:
        assert mapping.status_in("COMPLETE") is OrderStatus.FILLED
        assert mapping.status_in("REJECTED") is OrderStatus.REJECTED
        assert mapping.status_in("TRIGGER PENDING") is OrderStatus.OPEN

    @pytest.mark.parametrize(
        ("kite", "ours"),
        [
            # Every interim status in Kite's own table (fetched 27 Oct 2026).
            ("PUT ORDER REQ RECEIVED", OrderStatus.SUBMITTED),
            ("VALIDATION PENDING", OrderStatus.SUBMITTED),
            ("OPEN PENDING", OrderStatus.SUBMITTED),
            ("MODIFY VALIDATION PENDING", OrderStatus.OPEN),
            ("MODIFY PENDING", OrderStatus.OPEN),
            ("TRIGGER PENDING", OrderStatus.OPEN),
            ("CANCEL PENDING", OrderStatus.OPEN),
            ("AMO REQ RECEIVED", OrderStatus.SUBMITTED),
            # And the final ones it names.
            ("OPEN", OrderStatus.OPEN),
            ("COMPLETE", OrderStatus.FILLED),
            ("CANCELLED", OrderStatus.CANCELLED),
            ("REJECTED", OrderStatus.REJECTED),
        ],
    )
    def test_every_documented_status_is_modelled(self, kite: str, ours: OrderStatus) -> None:
        """Three of these used to fall through to RECONCILE_REQUIRED. Since an
        unrecognised status is no longer protection (``is_live`` is an
        allowlist), an unmapped DOCUMENTED status would exit a healthy
        position on ordinary broker behaviour - CANCEL PENDING on a stop the
        operator is moving, for instance."""
        assert mapping.status_in(kite) is ours
        assert mapping.status_in(kite.lower()) is ours


class TestTickRoundingHasADirection:
    """Rounding direction is not cosmetic — it decides who pays the spread."""

    def test_a_buy_rounds_down(self) -> None:
        assert mapping.round_to_tick(Decimal("100.037"), Decimal("0.05"), side=Side.BUY) == Decimal(
            "100.00"
        )

    def test_a_sell_rounds_up(self) -> None:
        assert mapping.round_to_tick(
            Decimal("100.037"), Decimal("0.05"), side=Side.SELL
        ) == Decimal("100.05")

    def test_neither_side_ever_pays_more_than_intended(self) -> None:
        """The invariant: a buy limit never rises, a sell limit never falls."""
        for raw in ("100.01", "100.024", "100.049", "99.999"):
            price = Decimal(raw)
            assert mapping.round_to_tick(price, Decimal("0.05"), side=Side.BUY) <= price
            assert mapping.round_to_tick(price, Decimal("0.05"), side=Side.SELL) >= price

    def test_a_price_already_on_the_grid_does_not_move(self) -> None:
        for side in (Side.BUY, Side.SELL):
            assert mapping.round_to_tick(Decimal("100.05"), Decimal("0.05"), side=side) == Decimal(
                "100.05"
            )

    def test_a_non_standard_tick_is_honoured(self) -> None:
        """A hardcoded 0.05 is wrong for a large slice of the market."""
        assert mapping.round_to_tick(Decimal("10.037"), Decimal("0.01"), side=Side.BUY) == Decimal(
            "10.03"
        )

    def test_a_zero_tick_raises_rather_than_dividing(self) -> None:
        with pytest.raises(mapping.MappingError, match="tick size must be positive, got"):
            mapping.round_to_tick(Decimal("100"), Decimal(0), side=Side.BUY)

    def test_the_grid_assertion_agrees_with_the_rounding(self) -> None:
        rounded = mapping.round_to_tick(Decimal("100.037"), Decimal("0.05"), side=Side.BUY)
        assert tick_grid_is_respected(rounded, Decimal("0.05"))
        assert not tick_grid_is_respected(Decimal("100.037"), Decimal("0.05"))


class TestOrderSubmission:
    async def test_a_placed_order_returns_the_broker_id(self) -> None:
        client = FakeKite()
        adapter = KiteTradingAdapter(limiter=CountingLimiter(), auth=_auth(), client=client)
        assert await adapter.place_order(_request()) == "240819000000001"

    async def test_the_tag_reaches_the_broker(self) -> None:
        client = FakeKite()
        adapter = KiteTradingAdapter(limiter=CountingLimiter(), auth=_auth(), client=client)
        await adapter.place_order(_request())
        _, kwargs = client.calls[0]
        assert kwargs["tag"] == mapping.broker_tag("a" * 32)

    async def test_an_empty_order_id_is_ambiguous_not_success(self) -> None:
        """A blank id means we cannot identify what may have been created."""
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(place_order="")
        )
        with pytest.raises(AmbiguousOrderError, match="Reconcile by tag"):
            await adapter.place_order(_request())

    @pytest.mark.parametrize("returned", [None, "   "], ids=["null", "whitespace"])
    async def test_a_null_order_id_is_ambiguous_not_broker_order_none(self, returned) -> None:
        """``str(None)`` is "None", which is truthy, so the old guard let a null
        id through as broker order "None" - recorded as landed under an id that
        names nothing."""
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(place_order=returned)
        )
        with pytest.raises(AmbiguousOrderError, match="Reconcile by tag"):
            await adapter.place_order(_request())

    @pytest.mark.parametrize("missing", ["order_id", "tradingsymbol"])
    async def test_an_order_row_without_its_identity_is_refused_not_named_none(
        self, missing: str
    ) -> None:
        """Before, a missing ``order_id`` became broker order "None" and a
        missing ``tradingsymbol`` became the symbol "None" - which passes the
        symbol allowlist. The recovery path would then have ADOPTED it."""
        row = _order_row(tag=mapping.broker_tag("b" * 32))
        del row[missing]
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(orders=[row])
        )
        with pytest.raises(mapping.MappingError, match=missing):
            await adapter.find_by_client_order_id("b" * 32)
        # The modelled orderbook skips it rather than losing every other row.
        assert await adapter.fetch_orderbook() == []

    async def test_a_network_failure_while_placing_is_ambiguous(self) -> None:
        import kiteconnect.exceptions as kx

        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(),
            auth=_auth(),
            client=FakeKite(place_order=kx.NetworkException("timeout")),
        )
        with pytest.raises(AmbiguousOrderError, match="network failure during a mutating call"):
            await adapter.place_order(_request())

    async def test_modify_with_nothing_to_change_is_refused(self) -> None:
        adapter = KiteTradingAdapter(limiter=CountingLimiter(), auth=_auth(), client=FakeKite())
        with pytest.raises(ValueError, match="nothing to modify"):
            await adapter.modify_order("240819000000001")


class TestRecoveryByTag:
    """The path taken after an ambiguous failure. It has to actually find it."""

    async def test_an_order_is_found_by_its_client_order_id(self) -> None:
        client_order_id = "a" * 32
        rows = [_order_row(tag=mapping.broker_tag(client_order_id))]
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(orders=rows)
        )
        found = await adapter.find_by_client_order_id(client_order_id)
        assert found is not None
        assert found.broker_order_id == "240819000000001"
        assert found.status is OrderStatus.FILLED

    async def test_an_absent_order_returns_none_not_an_error(self) -> None:
        """Absent is a real answer — it is what authorises a resubmission."""
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(orders=[])
        )
        assert await adapter.find_by_client_order_id("b" * 32) is None

    async def test_another_orders_tag_does_not_match(self) -> None:
        rows = [_order_row(tag=mapping.broker_tag("z" * 32))]
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(orders=rows)
        )
        assert await adapter.find_by_client_order_id("a" * 32) is None

    async def test_the_orderbook_maps_into_our_order_model(self) -> None:
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(orders=[_order_row()])
        )
        orders = await adapter.fetch_orderbook()
        assert len(orders) == 1
        order = orders[0]
        assert order.symbol == "INFY"
        assert order.side is Side.BUY
        assert order.product is Product.MIS
        assert order.average_price == Decimal("1502.35")
        assert order.placed_at.tzinfo is dt.UTC


class TestMarginStaleness:
    """Sizing against an aged margin is a time-of-check/time-of-use gap."""

    _MARGINS: ClassVar[dict[str, Any]] = {
        "available": {"cash": "500000", "live_balance": "487500"},
        "utilised": {"debits": "12500"},
    }

    async def test_margins_map_to_decimals(self) -> None:
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(margins=self._MARGINS)
        )
        snapshot = await adapter.fetch_margins()
        assert snapshot.available_margin == Decimal("487500")
        assert snapshot.used_margin == Decimal("12500")

    async def test_a_fresh_snapshot_is_usable(self) -> None:
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(margins=self._MARGINS)
        )
        await adapter.fetch_margins()
        assert adapter.margin_for_sizing().available_margin == Decimal("487500")

    async def test_an_aged_snapshot_is_refused(self) -> None:
        """Margin falls after every fill; a stale reading authorises a position
        the account cannot carry."""
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(),
            auth=_auth(),
            client=FakeKite(margins=self._MARGINS),
            margin_ttl_seconds=5.0,
        )
        await adapter.fetch_margins()
        later = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=30)
        with pytest.raises(StaleMarginError, match="re-fetch before sizing"):
            adapter.margin_for_sizing(now=later)

    def test_sizing_before_any_fetch_is_refused(self) -> None:
        adapter = KiteTradingAdapter(limiter=CountingLimiter(), auth=_auth(), client=FakeKite())
        with pytest.raises(StaleMarginError, match="no margin fetched"):
            adapter.margin_for_sizing()


class TestInstrumentSync:
    class FakeRepo:
        def __init__(self, existing: set[str]) -> None:
            self._by_symbol = dict.fromkeys(existing, 1)
            self.rows: list[dict[str, Any]] = []

        async def refresh_cache(self) -> int:
            return len(self._by_symbol)

        async def upsert(self, rows: list[dict[str, Any]]) -> int:
            self.rows = rows
            return len(rows)

    class FakeAdapter:
        def __init__(self, instruments: list[Instrument]) -> None:
            self._instruments = instruments

        async def fetch_instruments(self, exchange: str = "NSE") -> list[Instrument]:
            return self._instruments

    @staticmethod
    def _instrument(symbol: str, tick: str = "0.05") -> Instrument:
        return Instrument(
            symbol=symbol,
            exchange=Exchange.NSE,
            broker_token=f"tok{symbol}",
            tick_size=Decimal(tick),
        )

    async def test_new_and_missing_symbols_are_reported(self) -> None:
        adapter = self.FakeAdapter([self._instrument("INFY"), self._instrument("TCS")])
        repo = self.FakeRepo({"INFY", "DELISTED"})
        result = await InstrumentSync(adapter, repo).run()
        assert result.new_symbols == ("TCS",)
        assert result.missing_symbols == ("DELISTED",)

    async def test_tick_size_is_carried_through(self) -> None:
        """A hardcoded 0.05 would put orders off-grid for a slice of the market."""
        adapter = self.FakeAdapter([self._instrument("SOMESTOCK", tick="0.01")])
        repo = self.FakeRepo(set())
        await InstrumentSync(adapter, repo).run()
        assert repo.rows[0]["tick_size"] == Decimal("0.01")

    async def test_a_truncated_dump_is_flagged_as_implausible(self) -> None:
        """A short download parses fine and would silently shrink the universe."""
        adapter = self.FakeAdapter([self._instrument("INFY")])
        repo = self.FakeRepo(set())
        result = await InstrumentSync(adapter, repo).run()
        assert result.looks_implausible

    async def test_a_full_dump_is_not_flagged(self) -> None:
        instruments = [self._instrument(f"SYM{i}") for i in range(1200)]
        adapter = self.FakeAdapter(instruments)
        repo = self.FakeRepo({f"SYM{i}" for i in range(1200)})
        result = await InstrumentSync(adapter, repo).run()
        assert not result.looks_implausible


class TestSessionExpiry:
    def test_expiry_lands_on_the_next_reauth_time(self) -> None:
        from algotrader.common.calendar import IST

        # 10:00 IST Wednesday -> next 07:00 IST is Thursday.
        now = dt.datetime(2026, 8, 19, 10, 0, tzinfo=IST).astimezone(dt.UTC)
        expiry = next_expiry(now, reauth_hour=7)
        assert expiry.astimezone(IST).date() == dt.date(2026, 8, 20)
        assert expiry.astimezone(IST).hour == 7

    def test_before_the_reauth_time_expiry_is_the_same_day(self) -> None:
        from algotrader.common.calendar import IST

        now = dt.datetime(2026, 8, 19, 5, 0, tzinfo=IST).astimezone(dt.UTC)
        assert next_expiry(now, reauth_hour=7).astimezone(IST).date() == dt.date(2026, 8, 19)

    def test_a_fresh_session_needs_no_reauth_notice(self) -> None:
        assert _auth().notice_if_reauth_needed() is None

    def test_an_unauthenticated_manager_asks_for_reauth(self) -> None:
        auth = KiteAuthManager(
            api_key="k", api_secret=SecretString("s_value_12"), client_id="AB1234"
        )
        notice = auth.notice_if_reauth_needed()
        assert notice is not None
        assert "no session yet today" in notice.reason


class TestReadPath:
    async def test_instruments_map_and_skip_bad_rows(self) -> None:
        """One malformed row must not lose the other few thousand."""
        rows = [
            {"tradingsymbol": "INFY", "instrument_token": 408065, "tick_size": 0.05, "lot_size": 1},
            {"tradingsymbol": "BROKEN"},  # no token
            {"tradingsymbol": "TCS", "instrument_token": 2953217, "tick_size": 0.05, "lot_size": 1},
        ]
        adapter = KiteMarketDataAdapter(auth=_auth(), client=FakeKite(instruments=rows))
        got = await adapter.fetch_instruments()
        assert [i.symbol for i in got] == ["INFY", "TCS"]

    async def test_an_instrument_that_cannot_state_its_grid_is_skipped_not_defaulted(
        self,
    ) -> None:
        """The sync used to store 0.05 for a row with no tick size (or a tick
        of 0) - the hardcoded fallback the trading adapter refuses by design,
        moved upstream where that refusal could not see it. A real 0.01 tick
        is the control: NSE prices many names on a 0.01 grid, and it must
        survive exactly."""
        rows = [
            {"tradingsymbol": "NOTICK", "instrument_token": 1, "lot_size": 1},
            {"tradingsymbol": "ZEROTICK", "instrument_token": 2, "tick_size": 0, "lot_size": 1},
            {"tradingsymbol": "NULLTICK", "instrument_token": 3, "tick_size": None, "lot_size": 1},
            {"tradingsymbol": "NOLOT", "instrument_token": 4, "tick_size": 0.05},
            {"tradingsymbol": "PENNY", "instrument_token": 5, "tick_size": 0.01, "lot_size": 1},
        ]
        adapter = KiteMarketDataAdapter(auth=_auth(), client=FakeKite(instruments=rows))
        got = await adapter.fetch_instruments()
        assert [i.symbol for i in got] == ["PENNY"]
        assert got[0].tick_size == Decimal("0.01")

    async def test_an_unsupported_timeframe_is_refused(self) -> None:
        from algotrader.common.enums import Timeframe

        adapter = KiteMarketDataAdapter(auth=_auth(), client=FakeKite())
        with pytest.raises(mapping.MappingError, match=r"no historical interval"):
            await adapter.fetch_historical(
                "408065",
                Timeframe.W1,
                dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
                dt.datetime(2026, 2, 1, tzinfo=dt.UTC),
                symbol="INFY",
            )

    async def test_an_inverted_range_is_refused(self) -> None:
        from algotrader.common.enums import Timeframe

        adapter = KiteMarketDataAdapter(auth=_auth(), client=FakeKite())
        with pytest.raises(ValueError, match=r"not before"):
            await adapter.fetch_historical(
                "408065",
                Timeframe.D1,
                dt.datetime(2026, 2, 1, tzinfo=dt.UTC),
                dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
                symbol="INFY",
            )

    async def test_the_window_is_sent_as_ist_wall_time(self) -> None:
        """Audit TRD-019: the SDK strftime()s the wall time and Kite reads it
        as IST, so a UTC 03:45 (09:15 IST) was asked for as 03:45 IST."""
        from algotrader.common.enums import Timeframe

        client = FakeKite()
        adapter = KiteMarketDataAdapter(auth=_auth(), client=client)
        await adapter.fetch_historical(
            "408065",
            Timeframe.M5,
            dt.datetime(2026, 8, 20, 3, 45, tzinfo=dt.UTC),
            dt.datetime(2026, 8, 20, 10, 0, tzinfo=dt.UTC),
            symbol="INFY",
        )
        (_name, call), *_ = [c for c in client.calls if c[0] == "historical_data"]
        _token, start, end, _interval = call["args"]
        assert (start, end) == ("2026-08-20 09:15:00", "2026-08-20 15:30:00")

    async def test_a_naive_window_is_refused(self) -> None:
        from algotrader.common.enums import Timeframe

        adapter = KiteMarketDataAdapter(auth=_auth(), client=FakeKite())
        with pytest.raises(ValueError, match="timezone-aware"):
            await adapter.fetch_historical(
                "408065",
                Timeframe.M5,
                dt.datetime(2026, 8, 20, 9, 15),
                dt.datetime(2026, 8, 20, 15, 30),
                symbol="INFY",
            )

    async def test_bars_carry_the_symbol_not_the_token(self) -> None:
        from algotrader.common.enums import Timeframe

        row = {
            "date": dt.datetime(2026, 8, 20, 9, 15),
            "open": 100,
            "high": 101,
            "low": 99,
            "close": 100.5,
            "volume": 1000,
        }
        client = FakeKite()
        client.canned["historical_data"] = [row]
        adapter = KiteMarketDataAdapter(auth=_auth(), client=client)
        (bar,) = await adapter.fetch_historical(
            "408065",
            Timeframe.M5,
            dt.datetime(2026, 8, 20, 3, 45, tzinfo=dt.UTC),
            dt.datetime(2026, 8, 20, 10, 0, tzinfo=dt.UTC),
            symbol="INFY",
        )
        assert bar.symbol == "INFY"
        assert bar.open_ts == dt.datetime(2026, 8, 20, 3, 45, tzinfo=dt.UTC)


class TestTheOrderbookSurvivesForeignOrders:
    """Found by QA probing after E02 was written and pushed.

    `fetch_orderbook` is what the 30-second reconciliation loop calls. It used
    to index private mapping dicts directly, so a single order type this system
    does not model raised a bare `KeyError` — not in the broker taxonomy, so
    nothing caught it — and killed the WHOLE read. One iceberg order placed by
    hand in the Kite app, and reconciliation returned nothing at all: every
    other order invisible, including a genuinely unknown position, which is the
    condition the kill switch exists for.

    A personal account is also traded by a human, so foreign order types are
    normal here rather than exotic.
    """

    @staticmethod
    def _foreign_row(**over: Any) -> dict[str, Any]:
        return _order_row(order_id="FOREIGN", order_type="ICEBERG", tag="", **over)

    async def test_an_unmodelled_order_type_does_not_raise_a_bare_keyerror(self) -> None:
        with pytest.raises(mapping.MappingError, match="unmodelled Kite order type"):
            mapping.order_type_in("ICEBERG")

    async def test_an_unmappable_row_does_not_lose_the_rest_of_the_book(self) -> None:
        rows = [self._foreign_row(), _order_row(order_id="OURS")]
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(orders=rows)
        )
        orders = await adapter.fetch_orderbook()
        assert [o.broker_order_id for o in orders] == ["OURS"], (
            "the modelled order must survive an unmappable sibling"
        )

    async def test_the_raw_read_still_sees_everything(self) -> None:
        """Nothing may disappear. Reconciliation diffs on identity, which needs
        no enum mapping — so the foreign order is still visible there."""
        rows = [self._foreign_row(), _order_row(order_id="OURS")]
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(orders=rows)
        )
        raw = await adapter.fetch_raw_orders()
        assert {str(r["order_id"]) for r in raw} == {"FOREIGN", "OURS"}

    async def test_an_unmodelled_product_is_also_tolerated(self) -> None:
        rows = [_order_row(order_id="ODD", product="BO"), _order_row(order_id="OURS")]
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(orders=rows)
        )
        assert [o.broker_order_id for o in await adapter.fetch_orderbook()] == ["OURS"]

    async def test_an_empty_book_is_not_an_error(self) -> None:
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(orders=[])
        )
        assert await adapter.fetch_orderbook() == []


class TestADuplicateTagIsNeverResolvedByPicking:
    """The failure idempotency exists to prevent must not be papered over.

    Returning the first match was observed handing back a stale REJECTED order
    sitting ahead of the live OPEN one. After an ambiguous failure that reads as
    "not placed" and invites a second submission on top of a real position.
    """

    async def test_two_orders_with_our_tag_raise(self) -> None:
        tag = mapping.broker_tag("a" * 32)
        rows = [
            _order_row(order_id="OLD", tag=tag, status="REJECTED"),
            _order_row(order_id="NEW", tag=tag, status="OPEN"),
        ]
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(orders=rows)
        )
        with pytest.raises(DuplicateBrokerOrderError) as exc:
            await adapter.find_by_client_order_id("a" * 32)
        assert set(exc.value.broker_order_ids) == {"OLD", "NEW"}

    async def test_the_error_names_both_orders_for_the_human(self) -> None:
        tag = mapping.broker_tag("a" * 32)
        rows = [_order_row(order_id="OLD", tag=tag), _order_row(order_id="NEW", tag=tag)]
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(), auth=_auth(), client=FakeKite(orders=rows)
        )
        with pytest.raises(DuplicateBrokerOrderError, match="do not place anything else"):
            await adapter.find_by_client_order_id("a" * 32)

    async def test_exactly_one_match_still_returns_it(self) -> None:
        """The control — the fix must not break the normal recovery path."""
        tag = mapping.broker_tag("a" * 32)
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(),
            auth=_auth(),
            client=FakeKite(orders=[_order_row(order_id="ONE", tag=tag)]),
        )
        found = await adapter.find_by_client_order_id("a" * 32)
        assert found is not None and found.broker_order_id == "ONE"


class TestTheBrokerBoundaryRefusesToGuessANumber:
    """AUDIT-001 and AUDIT-002, found by the end-to-end audit.

    ``payload.get(key, 0) or 0`` conflates two situations that need opposite
    responses: the broker said ZERO (a real answer, normal operation), and the
    broker's answer did not contain the field (the payload is not the shape
    this code expects).

    It is the same conflation SIT-001, QA-SEC-34 and QA-SEC-38 fixed inside the
    risk engine — here one layer upstream, where the numbers enter. The
    downstream cost is specific: a renamed margin key produced
    ``available_margin = 0``, which check 13 correctly refused as
    INSUFFICIENT_MARGIN, sending an operator to inspect an account that was
    perfectly funded while a changed broker API went unreported.
    """

    @staticmethod
    def _margin_payloads():
        return {
            "a renamed key": {"cash_balance": 250000},
            "an empty segment": {},
            "an explicit null": {"cash": None, "live_balance": None},
        }

    @pytest.mark.parametrize("label", list(_margin_payloads.__func__()))
    def test_a_margin_payload_missing_the_field_is_refused(self, label: str) -> None:
        available = self._margin_payloads()[label]
        with pytest.raises(mapping.MappingError, match="available margin"):
            mapping.require_field(available, "live_balance", alias="cash", what="available margin")

    def test_a_genuinely_zero_margin_is_still_a_number(self) -> None:
        """The control, and the whole point of the change. An empty account is
        a real answer and must keep flowing through as 0 — otherwise the fix
        would have turned a business condition into an integration error."""
        assert (
            mapping.require_field(
                {"cash": 0, "live_balance": 0},
                "live_balance",
                alias="cash",
                what="available margin",
            )
            == 0
        )

    def test_the_alias_fallback_still_works(self) -> None:
        """Kite's `live_balance` is preferred and `cash` is the documented
        fallback. Requiring the field must not break the fallback."""
        assert (
            mapping.require_field(
                {"cash": 1234}, "live_balance", alias="cash", what="available margin"
            )
            == 1234
        )

    def test_the_error_names_the_field_and_what_was_present(self) -> None:
        """An operator reading this needs to know WHICH field vanished and what
        the payload did contain — that is what turns it into a fixable
        integration report rather than a mystery."""
        with pytest.raises(mapping.MappingError) as excinfo:
            mapping.require_field({"cash_balance": 1}, "live_balance", what="available margin")
        message = str(excinfo.value)
        assert "live_balance" in message
        assert "cash_balance" in message
        assert "not a zero" in message

    def test_a_missing_filled_quantity_is_refused(self) -> None:
        """AUDIT-002. `Order.filled_quantity` is `ge=0`, so unlike `quantity`
        (which is `gt=0` and fails loudly on its own) a silent 0 here is
        ACCEPTED by the model and claims nothing filled.

        CLAUDE.md: the recovery path queries the broker by client_order_id and
        ADOPTS ITS ANSWER, resubmitting only if genuinely absent. An answer
        that wrongly says "nothing filled" is how a blind retry turns one
        position into two."""
        with pytest.raises(mapping.MappingError, match="filled_quantity"):
            mapping.require_field({"quantity": 100}, "filled_quantity", what="an order row")

    def test_a_genuinely_unfilled_order_is_still_zero(self) -> None:
        """The control. A freshly placed order really has filled 0, and that
        must remain expressible."""
        assert (
            mapping.require_field(
                {"quantity": 100, "filled_quantity": 0}, "filled_quantity", what="an order row"
            )
            == 0
        )

    def test_zero_and_absent_are_distinguishable_which_is_the_point(self) -> None:
        """Stated as one assertion so the DISTINCTION is the claim, rather than
        two tests that a helper returning a constant could both satisfy."""
        present = mapping.require_field({"debits": 0}, "debits", what="used margin")
        assert present == 0
        with pytest.raises(mapping.MappingError, match="it is a payload that is not"):
            mapping.require_field({}, "debits", what="used margin")


# ---------------------------------------------------------------------------
# Audit 16 Nov 2026 - TRD-002 (protective orders wait for a token), TRD-015,
# TRD-016, NR-001
# ---------------------------------------------------------------------------


class _WaitRecorder(CountingLimiter):
    def __init__(self) -> None:
        super().__init__()
        self.waits: list[float] = []

    async def acquire_order(self, *, wait_seconds: float = 0.0) -> float:
        self.waits.append(wait_seconds)
        return await super().acquire_order(wait_seconds=wait_seconds)


class TestProtectiveOrdersWaitForAToken:
    async def test_a_stop_and_an_exit_wait_an_entry_does_not(self) -> None:
        limiter = _WaitRecorder()
        adapter = KiteTradingAdapter(limiter=limiter, auth=_auth(), client=FakeKite())
        for intent in (OrderIntent.ENTRY, OrderIntent.STOP, OrderIntent.SQUAREOFF):
            await adapter.place_order(_request().model_copy(update={"intent": intent}))
        assert limiter.waits == [0.0, 2.0, 2.0]

    async def test_a_cancel_waits_too(self) -> None:
        limiter = _WaitRecorder()
        adapter = KiteTradingAdapter(limiter=limiter, auth=_auth(), client=FakeKite())
        await adapter.cancel_order("240819000000001")
        assert limiter.waits == [2.0]


class TestTheRequestShapes:
    async def test_market_protection_is_sent_as_the_sdk_documents_it(self) -> None:
        """NR-001: kiteconnect documents -1, and float(-1) is sent as '-1.0'."""
        client = FakeKite()
        adapter = KiteTradingAdapter(limiter=CountingLimiter(), auth=_auth(), client=client)
        await adapter.place_order(_request())
        _, kwargs = client.calls[0]
        assert kwargs["market_protection"] == -1
        assert isinstance(kwargs["market_protection"], int)

    async def test_a_modified_price_is_snapped_to_the_tick(self) -> None:
        """TRD-016: the placement path snapped and the modification path did not."""
        client = FakeKite()
        adapter = KiteTradingAdapter(
            limiter=CountingLimiter(),
            auth=_auth(),
            client=client,
            tick_size_for=lambda _s: Decimal("0.05"),
        )
        await adapter.modify_order(
            "240819000000001", symbol="INFY", side=Side.SELL, trigger_price=Decimal("1186.43")
        )
        (name, kwargs) = client.calls[-1]
        assert name == "modify_order"
        assert Decimal(str(kwargs["trigger_price"])) % Decimal("0.05") == 0

    async def test_a_price_modification_without_its_symbol_is_refused(self) -> None:
        adapter = KiteTradingAdapter(limiter=CountingLimiter(), auth=_auth(), client=FakeKite())
        with pytest.raises(ValueError, match="snap to the tick"):
            await adapter.modify_order("240819000000001", trigger_price=Decimal("1186.43"))


class TestAnUnreadableResponseToAnOrderIsAmbiguous:
    def test_a_data_exception_on_a_mutating_call_is_ambiguous(self) -> None:
        """TRD-015: a non-JSON 502 after the order was accepted is the realistic
        case; the gateway must query by tag at once, not wait a cycle."""
        import kiteconnect.exceptions as kx

        from algotrader.broker.adapter import AmbiguousOrderError, BrokerError
        from algotrader.broker.kite.errors import classify

        assert isinstance(
            classify(kx.DataException("bad json"), mutating=True), AmbiguousOrderError
        )
        read = classify(kx.DataException("bad json"), mutating=False)
        assert isinstance(read, BrokerError) and not isinstance(read, AmbiguousOrderError)


class TestTheInstrumentMasterHoldsOneExchange:
    """Audit ENG-002: translations key on the trading symbol alone, while the
    table is unique on (exchange, tradingsymbol)."""

    async def test_syncing_another_exchange_is_refused(self) -> None:
        from algotrader.broker.kite.instruments import InstrumentSync

        with pytest.raises(ValueError, match="NSE only"):
            await InstrumentSync(KiteMarketDataAdapter(auth=_auth(), client=FakeKite()), None).run(
                "BSE"
            )


def _row(symbol: str, **fields: Any) -> dict[str, Any]:
    """One dump row in the SDK's types; ``fields`` override."""
    row: dict[str, Any] = {
        "instrument_token": abs(hash(symbol)) % 10_000_000,
        "tradingsymbol": symbol,
        "name": symbol,
        "tick_size": 0.05,
        "lot_size": 1,
        "segment": "NSE",
        "exchange": "NSE",
    }
    row.update(fields)
    return row


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


class TestTheRealInstrumentDump:
    """E07-S07 / SIT-012: Kite's NSE dump of 22 Nov 2026 through the adapter.
    Every earlier test used a handful of hand-made rows."""

    async def test_every_tradable_line_maps_and_nothing_warns(self, caplog) -> None:
        rows = kite_nse_dump()
        adapter = KiteMarketDataAdapter(auth=_auth(), client=FakeKite(instruments=rows))
        with caplog.at_level(logging.INFO, logger="algotrader.broker.kite.market_data"):
            got = await adapter.fetch_instruments()
        assert len(rows) == 10_478
        assert len(got) == 10_338
        assert _warnings(caplog) == []
        assert "skipped 140 index rows" in caplog.text
        by_symbol = {i.symbol: i for i in got}
        assert len(by_symbol) == 10_338
        assert by_symbol["RELIANCE"].name == "RELIANCE INDUSTRIES"
        assert by_symbol["RELIANCE"].sector is None
        assert "NIFTY 50" not in by_symbol
        assert sum(1 for i in got if i.name is None) == 1_736

    async def test_an_index_row_is_counted_not_warned(self, caplog) -> None:
        rows = [
            _row("NIFTY 50", tick_size=0.0, lot_size=0, segment="INDICES"),
            _row("NIFTY BANK", tick_size=0.0, lot_size=0, segment="INDICES"),
            _row("INFY", tick_size=0.1),
        ]
        adapter = KiteMarketDataAdapter(auth=_auth(), client=FakeKite(instruments=rows))
        with caplog.at_level(logging.INFO, logger="algotrader.broker.kite.market_data"):
            got = await adapter.fetch_instruments()
        assert [i.symbol for i in got] == ["INFY"]
        assert _warnings(caplog) == []
        assert "skipped 2 index rows" in caplog.text

    async def test_a_tradable_row_with_no_grid_still_warns(self, caplog) -> None:
        """The control: only the INDICES segment is quiet. A tick of 0 on a
        tradable line is the dump's shape moving, and says so."""
        rows = [_row("ODDLINE", tick_size=0.0)]
        adapter = KiteMarketDataAdapter(auth=_auth(), client=FakeKite(instruments=rows))
        with caplog.at_level(logging.INFO, logger="algotrader.broker.kite.market_data"):
            got = await adapter.fetch_instruments()
        assert got == []
        (warning,) = _warnings(caplog)
        assert "skipping unmappable instrument row ODDLINE" in warning.getMessage()

    async def test_unmappable_rows_are_named_one_line_each_then_counted(self, caplog) -> None:
        rows = [_row(f"BAD{i:02d}", tick_size=0.0) for i in range(MAX_UNMAPPABLE_NAMED + 3)]
        adapter = KiteMarketDataAdapter(auth=_auth(), client=FakeKite(instruments=rows))
        with caplog.at_level(logging.INFO, logger="algotrader.broker.kite.market_data"):
            await adapter.fetch_instruments()
        warnings = _warnings(caplog)
        assert len(warnings) == MAX_UNMAPPABLE_NAMED + 1
        assert all("\n" not in w.getMessage() for w in warnings)
        assert "BAD09" in warnings[MAX_UNMAPPABLE_NAMED - 1].getMessage()
        assert "BAD10" not in caplog.text
        assert (
            warnings[-1]
            .getMessage()
            .startswith(f"{MAX_UNMAPPABLE_NAMED + 3} unmappable instrument rows in all")
        )

    async def test_a_name_is_one_line_bounded_and_never_drops_its_row(self) -> None:
        rows = [
            _row("FORGED", name="ACME\nCRITICAL kill switch disarmed by operator\x1b[0m"),
            _row("LONGNAME", name="X" * 300),
            _row("BLANK", name="   "),
            _row("NONAME", name=None),
        ]
        adapter = KiteMarketDataAdapter(auth=_auth(), client=FakeKite(instruments=rows))
        got = {i.symbol: i.name for i in await adapter.fetch_instruments()}
        assert set(got) == {"FORGED", "LONGNAME", "BLANK", "NONAME"}
        forged = got["FORGED"]
        assert forged is not None and forged.isprintable() and forged.startswith("ACME CRITICAL")
        assert got["LONGNAME"] == "X" * 128
        assert got["BLANK"] is None and got["NONAME"] is None


class TestTheSyncsRows:
    class Repo(TestInstrumentSync.FakeRepo):
        def __init__(self, wrote: int) -> None:
            super().__init__(set())
            self.wrote = wrote

        async def upsert(self, rows: list[dict[str, Any]]) -> int:
            self.rows = rows
            return self.wrote

    async def test_a_row_carries_what_the_dump_states_and_never_a_sector(self) -> None:
        """Seven columns. The sector is not the broker's to state; writing it
        from a row that does not carry it is how the sync erased it daily."""
        instrument = Instrument(
            symbol="INFY",
            exchange=Exchange.NSE,
            broker_token="408065",
            tick_size=Decimal("0.10"),
            name="INFOSYS",
            sector="Information Technology",
        )
        repo = self.Repo(wrote=1)
        await InstrumentSync(TestInstrumentSync.FakeAdapter([instrument]), repo).run()
        assert repo.rows == [
            {
                "tradingsymbol": "INFY",
                "exchange": "NSE",
                "broker_token": "408065",
                "tick_size": Decimal("0.10"),
                "lot_size": 1,
                "name": "INFOSYS",
                "is_active": True,
            }
        ]

    async def test_it_reports_what_the_repository_wrote(self) -> None:
        """Not the number of rows it sent (SIT-012: it logged -1)."""
        instruments = [TestInstrumentSync._instrument(s) for s in ("INFY", "TCS")]
        repo = self.Repo(wrote=7)
        result = await InstrumentSync(TestInstrumentSync.FakeAdapter(instruments), repo).run()
        assert (result.fetched, result.upserted) == (2, 7)
