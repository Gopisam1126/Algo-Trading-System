"""Read-only Kite adapter (E02-S03).

Handed to every service that needs prices and to none that may trade. The
:class:`ReadOnlyGuard` mixin makes the trading methods raise, so a wiring
mistake fails loudly at the first attempt instead of quietly succeeding.

Two things worth knowing about the read path:

**It does not need the static IP.** Zerodha validates the whitelist on order
endpoints only, so quotes, instruments and historical candles work from
anywhere. That is why all of E03, E04, E05 and E06 can be built and tested
before the VPS exists.

**Live ticks are not here.** ``subscribe`` deliberately raises. The Kite
WebSocket is E05's story, and it will be built directly on the documented wire
protocol rather than on ``KiteTicker`` — the SDK's ticker drags a Twisted
reactor into an asyncio process that would have to be bridged. Implementing the
protocol avoids that. Raising here keeps the decision visible instead of letting
someone wire up the Twisted path by reflex.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

from kiteconnect import KiteConnect

from algotrader.broker.adapter import (
    AuthenticationError,
    BrokerSession,
    RateLimitError,
    ReadOnlyGuard,
    Venue,
    venue_of,
)
from algotrader.broker.kite import mapping
from algotrader.broker.kite.auth import KiteAuthManager
from algotrader.broker.kite.errors import classify
from algotrader.broker.ratelimit import BrokerRateLimiter, RateLimitExceededError
from algotrader.common.enums import Exchange, Timeframe
from algotrader.common.models.market import Bar, Instrument, Tick
from algotrader.common.text import one_safe_line

log = logging.getLogger(__name__)

#: Kite's interval vocabulary, keyed by ours.
_INTERVAL: dict[Timeframe, str] = {
    Timeframe.M1: "minute",
    Timeframe.M5: "5minute",
    Timeframe.M15: "15minute",
    Timeframe.H1: "60minute",
    Timeframe.D1: "day",
}

#: Unmappable dump rows named one by one before the rest are only counted. A
#: shape change makes every row unmappable, and ten thousand warnings would
#: bury the one line that says so.
MAX_UNMAPPABLE_NAMED = 10

#: ``instruments.name`` is VARCHAR(128); the longest name in the 22 Nov 2026
#: NSE dump is 58 characters.
_MAX_NAME = 128


def _issuer_name(value: object) -> str | None:
    """The dump's ``name``, one line and at most the column's width; ``None``
    when blank (1,736 NSE rows on 22 Nov 2026, nearly all bonds). Cut rather
    than refused: a long name must not drop a tradable instrument."""
    if not isinstance(value, str) or not value.strip():
        return None
    return one_safe_line(" ".join(value.split()))[:_MAX_NAME]


class KiteReads:
    """The read half of the Kite REST API, with no opinion about trading.

    Split out from :class:`KiteMarketDataAdapter` so the trading adapter can
    reuse the reads WITHOUT inheriting ``ReadOnlyGuard``. Having the trading
    adapter inherit a guard and then override it method-by-method inverts the
    relationship: it makes 'can trade' the exception to a read-only rule,
    which is one forgotten override away from a trading adapter that cannot
    place an order.
    Every SDK call is pushed to a worker thread: the client is synchronous, and
    a blocking call inline would stall the event loop for a full network round
    trip — which during the pre-market warm-up stalls every other symbol behind
    it.
    """

    def __init__(
        self,
        *,
        auth: KiteAuthManager,
        client: Any,
        limiter: BrokerRateLimiter | None = None,
    ) -> None:
        self._auth = auth
        self._client = client
        self._limiter = limiter

    @property
    def venue(self) -> Venue:
        """Where this adapter's calls land (audit NR-002).

        A real ``kiteconnect.KiteConnect`` - or any subclass of it - is LIVE
        whatever it declares. Any other client is what it declares
        (:class:`~algotrader.broker.paper.PaperKite` says PAPER), and LIVE if
        it declares nothing.
        """
        if isinstance(self._client, KiteConnect):
            return Venue.LIVE
        return venue_of(self._client)

    # -- session -------------------------------------------------------------

    async def authenticate(self) -> BrokerSession:
        """Return the live session, or refuse.

        This adapter never performs the login itself — the redirect flow needs a
        human. It only reports whether a usable session already exists.
        """
        session = self._auth.session
        if session is None or not self._auth.is_valid():
            raise AuthenticationError(
                "no valid broker session; complete the redirect login from the "
                "dashboard before using this adapter"
            )
        return session

    async def is_session_valid(self) -> bool:
        return self._auth.is_valid()

    # -- reads ---------------------------------------------------------------

    async def _call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        """Run a blocking SDK call off the loop, mapping failures to the taxonomy.

        ``mutating=False`` throughout: nothing in this class changes state at
        the broker, so an unknown failure here is a plain failure rather than
        an ambiguous one.
        """
        if self._limiter is not None:
            try:
                await self._limiter.acquire_data()
            except RateLimitExceededError as exc:
                # Into the taxonomy, as on the order path: callers handle
                # BrokerError subclasses, not the limiter's own RuntimeError.
                raise RateLimitError(str(exc)) from None
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as exc:
            raise classify(exc, mutating=False) from None

    async def fetch_instruments(self, exchange: str = "NSE") -> list[Instrument]:
        """The daily instrument dump.

        Note what this does NOT contain: any surveillance flag. Kite's dump
        carries token, symbol, name, tick size, lot size and segment — there is
        no series, ASM, GSM, T2T, ban or sector field. Those come from E04's NSE
        fetchers and E07-S07's sector sync, which is why they cannot be
        satisfied from the broker.

        **NSE's indices are in the dump and are not instruments** (SIT-012).
        Kite lists each index on the exchange - segment ``INDICES``, 140 rows on
        22 Nov 2026 - with tick 0 and lot 0: nothing can be ordered on one, and
        no tick grid can be read from it. They are counted and the count logged
        once. Until E07-S07 each failed validation and was logged as a
        multi-line warning every morning, which buried the warning that matters:
        any OTHER row that cannot be mapped means the dump's shape has moved.
        Those are still named, one line each, the first few, then counted.
        """
        raw = await self._call(self._client.instruments, exchange)
        out: list[Instrument] = []
        indices = 0
        unmappable = 0
        for row in raw:
            if row.get("segment") == "INDICES":
                indices += 1
                continue
            try:
                out.append(
                    Instrument(
                        symbol=str(row["tradingsymbol"]),
                        exchange=mapping.exchange_in(row.get("exchange", exchange)),
                        broker_token=str(row["instrument_token"]),
                        name=_issuer_name(row.get("name")),
                        # Both REQUIRED. `or "0.05"` was the hardcoded fallback
                        # the trading adapter refuses by design ("right for
                        # most of the market and silently wrong for the rest")
                        # - moved one step upstream, where that refusal could
                        # not see it: the sync stored 0.05 for any row missing
                        # a tick (or carrying 0), and the adapter then snapped
                        # stops to a grid the exchange may reject. A row that
                        # cannot state its own grid is skipped and logged below,
                        # so a rising count says the dump's shape has moved.
                        lot_size=int(mapping.require_field(row, "lot_size", what="an instrument")),
                        tick_size=Decimal(
                            str(mapping.require_field(row, "tick_size", what="an instrument"))
                        ),
                    )
                )
            except (KeyError, ValueError, mapping.MappingError) as exc:
                # One malformed row must not lose the other few thousand, but
                # it must not vanish either — a rising count here means the
                # dump's shape has moved. One line each: a validation error's
                # text is several, and the dump is not ours.
                unmappable += 1
                if unmappable <= MAX_UNMAPPABLE_NAMED:
                    log.warning(
                        "skipping unmappable instrument row %s: %s",
                        one_safe_line(str(row.get("tradingsymbol")))[:64],
                        one_safe_line(" ".join(str(exc).split()))[:240],
                    )
        if unmappable > MAX_UNMAPPABLE_NAMED:
            log.warning(
                "%d unmappable instrument rows in all (the first %d are named above)",
                unmappable,
                MAX_UNMAPPABLE_NAMED,
            )
        if indices:
            log.info(
                "skipped %d index rows (segment INDICES: an index has no tick and "
                "cannot be ordered)",
                indices,
            )
        log.info("fetched %d instruments from %s", len(out), exchange)
        return out

    async def fetch_historical(
        self,
        token: str,
        timeframe: Timeframe,
        start: dt.datetime,
        end: dt.datetime,
        *,
        symbol: str,
    ) -> list[Bar]:
        """Historical candles.

        Included in the ₹500/month Connect plan — there is no longer a separate
        historical add-on, so E03-S03's cost blocker (B4) is resolved.

        CHANGED 16 Nov 2026 (audit TRD-019). The SDK ``strftime``s a datetime's
        WALL time and Kite reads it as IST, so a UTC instant asked for a window
        5h30m early. The instants are converted to IST wall time here and sent
        as the SDK's documented string form; a naive one is refused, since its
        zone is a guess. And the bars were stamped with the instrument TOKEN as
        their symbol, so nothing downstream could join them to a symbol's
        state - the caller now names the symbol.
        """
        from algotrader.common.calendar import IST

        for name, moment in (("start", start), ("end", end)):
            if moment.tzinfo is None:
                raise ValueError(f"{name} must be timezone-aware; its zone would be a guess")
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required: bars are stamped with it")
        interval = _INTERVAL.get(timeframe)
        if interval is None:
            raise mapping.MappingError(
                f"Kite has no historical interval for {timeframe!r}; "
                f"aggregate it from a finer one instead"
            )
        if start >= end:
            raise ValueError(f"start {start.isoformat()} is not before end {end.isoformat()}")

        wall = "%Y-%m-%d %H:%M:%S"  # the SDK's documented string form, in IST
        raw = await self._call(
            self._client.historical_data,
            int(token),
            start.astimezone(IST).strftime(wall),
            end.astimezone(IST).strftime(wall),
            interval,
        )
        bars: list[Bar] = []
        for row in raw:
            bars.append(
                Bar(
                    symbol=symbol,
                    timeframe=timeframe,
                    open_ts=mapping.parse_broker_timestamp(row["date"]),
                    open=Decimal(str(row["open"])),
                    high=Decimal(str(row["high"])),
                    low=Decimal(str(row["low"])),
                    close=Decimal(str(row["close"])),
                    volume=int(row.get("volume") or 0),
                )
            )
        return bars

    async def fetch_quote(self, symbols: list[str]) -> dict[str, Decimal]:
        """Last traded price per ``EXCHANGE:SYMBOL``. Used for staleness checks."""
        if not symbols:
            return {}
        raw = await self._call(self._client.ltp, symbols)
        return {k: Decimal(str(v["last_price"])) for k, v in raw.items()}

    def subscribe(self, tokens: list[str]) -> AsyncIterator[Tick]:
        """Not implemented here — deliberately. See the module docstring.

        A plain method rather than an async generator: a generator body would
        not run until first iteration, so the refusal would surface somewhere
        far from the call that caused it.
        """
        raise NotImplementedError(
            "live tick streaming is E05-S01 and will be built on the documented "
            "Kite WebSocket protocol, not on KiteTicker. KiteTicker pulls in "
            "a Twisted reactor bridged into asyncio; the wire "
            "protocol is fully specified, so neither is necessary."
        )


def instrument_exchange(symbol: str, exchange: Exchange = Exchange.NSE) -> str:
    """Kite addresses instruments as ``NSE:INFY`` in quote calls."""
    return f"{exchange.value}:{symbol}"


class KiteMarketDataAdapter(KiteReads, ReadOnlyGuard):
    """Reads plus a hard refusal on every write.

    This is what every service except ``execution-svc`` receives. The guard is
    last in the MRO on purpose — its ``place_order`` / ``modify_order`` /
    ``cancel_order`` are the only implementations here, so there is nothing to
    accidentally shadow them.
    """
