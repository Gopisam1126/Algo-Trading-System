"""Repository layer — the only place SQLAlchemy is allowed.

**Scope boundary, enforced by a test:** services import repository protocols,
never the ORM. ``grep -r "import sqlalchemy" src/algotrader/{ingest,signals,
execution,premarket}`` must return nothing. That is what makes a service unit
-testable against a dict-backed fake instead of a live database, and what stops
ORM objects — with their lazy loads and session affinity — leaking into
business logic where a detached instance raises ``MissingGreenlet`` at the worst
possible moment.

**The symbol ↔ symbol_id translation lives here and nowhere else.**

Every domain model addresses instruments by ticker string; every table
addresses them by integer foreign key. That impedance mismatch is real
architecture, not plumbing (see ``EPIC01_TECHNICAL_SPEC.md §2.3 E``). Resolving
it per row would issue one query per bar — the pre-market warm-up reads ~150
symbols × 3 timeframes × 200 bars, and a query per row would miss the 45-minute
window by an order of magnitude. :class:`InstrumentRepository` therefore holds a
bidirectional in-memory cache, and it is the only component permitted to
translate.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final, Protocol, cast, runtime_checkable

from sqlalchemy import (
    CursorResult,
    String,
    Table,
    and_,
    column,
    delete,
    func,
    or_,
    select,
    text,
    update,
    values,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from algotrader.common.calendar import IST as _IST
from algotrader.common.calendar import MARKET_OPEN
from algotrader.common.db.models import (
    REJECTION_OUTCOMES,
    DailyPlan,
    DecisionLog,
    Instrument,
    InstrumentDailyStatus,
    Ohlcv,
    Order,
    PlanCandidate,
    Position,
    ShadowSignal,
    Strategy,
    StrategyApproval,
    StrategyPerformance,
    StrategyStateChange,
    StrategyTrial,
    StrategyValidation,
    UniverseFilter,
)
from algotrader.common.enums import (
    Exchange,
    PositionStatus,
    StrategyOrigin,
    StrategyState,
    Timeframe,
    TrialOutcome,
)
from algotrader.common.sectors import NSE_SECTORS
from algotrader.common.text import one_safe_line
from algotrader.common.weekly import StoreGapError, WeekCalendar, sealed_weeks, weekly_bars

log = logging.getLogger(__name__)

#: A SQL identifier this codebase is willing to interpolate. PostgreSQL cannot
#: parameterise identifiers, so column names must be built as text; this is the
#: allowlist that makes doing so safe. Deliberately stricter than PostgreSQL's
#: own rules — no quotes, no dots, no spaces — because every identifier here is
#: a plain column name we wrote ourselves.
_SAFE_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}")

#: PostgreSQL's wire protocol allows at most 65535 bound parameters per
#: statement. Every multi-row INSERT in this module sizes its chunks against
#: this rather than against a row count, because the safe row count depends on
#: how many columns each row carries.
_PG_MAX_BIND_PARAMS = 65535

#: What an instrument upsert may write beside its key (E07-S07). Not
#: ``sector``: its one writer is ``InstrumentRepository.set_sectors``. Not
#: ``id``, ``first_seen`` or ``last_seen``: the table keeps those.
INSTRUMENT_MASTER_COLUMNS: Final = frozenset(
    {"broker_token", "tick_size", "lot_size", "name", "isin", "is_active"}
)
_INSTRUMENT_KEY: Final = frozenset({"tradingsymbol", "exchange"})
#: Descriptive columns a dump may leave blank. Blank is "not stated", so a
#: NULL in a row never replaces a value already stored.
_KEPT_WHEN_UNSTATED: Final = frozenset({"name", "isin"})

#: Batches at or above this size go through COPY into a temp table instead of a
#: multi-row INSERT. Below it, COPY's setup cost exceeds what it saves.
_COPY_THRESHOLD = 5_000

#: The COPY path's conflict guard (ENG-027): the stored bar's raw prices change
#: only when it is synthetic or when the incoming prices are the same.
_KEEP_RAW_PRICES = (
    " WHERE ohlcv.synthetic OR (ohlcv.open = EXCLUDED.open AND ohlcv.high = EXCLUDED.high"
    " AND ohlcv.low = EXCLUDED.low AND ohlcv.close = EXCLUDED.close)"
)


def _distinct_keys(bars: Sequence[dict[str, Any]]) -> int:
    return len({(b["symbol_id"], str(b["timeframe"]), b["ts"]) for b in bars})


class UnknownSymbolError(KeyError):
    """Raised when a ticker has no row in ``instruments``.

    Deliberately loud. Silently skipping an unknown symbol during a bar write
    would lose market data with no error — the bars simply would not be there,
    and the gap would surface days later as an indicator that never warmed up.
    """


# ---------------------------------------------------------------------------
# Protocols — what services depend on
# ---------------------------------------------------------------------------


@runtime_checkable
class InstrumentRepositoryProtocol(Protocol):
    async def symbol_id(self, symbol: str) -> int: ...
    async def symbol_name(self, symbol_id: int) -> str: ...
    async def refresh_cache(self) -> int: ...


@runtime_checkable
class BarRepositoryProtocol(Protocol):
    async def bulk_upsert(self, bars: Sequence[dict[str, Any]]) -> int: ...
    async def latest_n(self, symbol: str, timeframe: Timeframe, n: int) -> list[dict[str, Any]]: ...
    async def warm_up_batch(
        self, symbols: Sequence[str], timeframe: Timeframe, bars_each: int
    ) -> dict[str, list[dict[str, Any]]]: ...


@runtime_checkable
class OrderRepositoryProtocol(Protocol):
    async def insert_submitting(self, order: dict[str, Any]) -> int: ...
    async def attach_broker_id(self, client_order_id: str, broker_order_id: str) -> None: ...
    async def mark_rejected(self, client_order_id: str, *, reason: str | None) -> None: ...
    async def find_by_client_order_id(self, client_order_id: str) -> dict[str, Any] | None: ...
    async def open_orders(self) -> list[dict[str, Any]]: ...


# ---------------------------------------------------------------------------
# Instruments
# ---------------------------------------------------------------------------


class InstrumentRepository:
    """Symbol master, with the bidirectional cache the whole system depends on.

    The cache is loaded once and refreshed by the daily instrument sync. It is
    safe to hold across a session because instrument ids never change — a
    delisted symbol is marked inactive, never deleted or renumbered.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._by_symbol: dict[str, int] = {}
        self._by_id: dict[int, str] = {}
        self._tick_by_symbol: dict[str, Decimal] = {}

    def with_session(self, session: AsyncSession) -> InstrumentRepository:
        """The same cache over another session (E23-S08).

        A service process commits each repository call in a transaction of its
        own (``execution.composition``), so every call builds its repositories
        over a fresh session - and the gateway's synchronous ``tick_size`` must
        still answer from the cache loaded at start. The three dicts are
        SHARED, not copied: a :meth:`refresh_cache` on any sibling, and a
        miss filled by :meth:`symbol_id` on one, is seen by all of them.
        """
        sibling = InstrumentRepository(session)
        sibling._by_symbol = self._by_symbol
        sibling._by_id = self._by_id
        sibling._tick_by_symbol = self._tick_by_symbol
        return sibling

    async def refresh_cache(self) -> int:
        """Load every instrument into the cache. Returns how many.

        One query for the whole table — it is a few thousand rows and the
        alternative is a query per lookup.

        Tick sizes are loaded here too (E15-S01). The column has been populated
        by the instrument sync since E02-S06 and nothing read it: the order
        gateway needs a **synchronous** resolver, because the trading adapter's
        ``tick_size_for`` is a plain callable, and the only way to answer
        synchronously is from a cache filled in advance.
        """
        rows = (
            await self._session.execute(
                select(Instrument.id, Instrument.tradingsymbol, Instrument.tick_size)
            )
        ).all()
        triples = [(int(sid), str(symbol), Decimal(str(tick))) for sid, symbol, tick in rows]
        # Every translation here keys on the trading symbol alone, while the
        # table is unique on (exchange, tradingsymbol). A second exchange's
        # RELIANCE would silently replace the NSE one - its id, its tick size -
        # for every NSE order (audit ENG-002, 16 Nov 2026). The master holds one
        # exchange (``instruments.TRADED_EXCHANGE``); a symbol listed twice is
        # refused, never overwritten.
        listed = Counter(symbol for _, symbol, _ in triples)
        twice = sorted(symbol for symbol, count in listed.items() if count > 1)
        if twice:
            raise ValueError(
                f"the instrument master lists {len(twice)} symbol(s) on more than one "
                f"exchange (first: {twice[0][:32]!r}); symbol translation is not "
                f"exchange-aware, so refusing to guess which is meant"
            )
        # In place, never rebound: siblings from with_session() hold these
        # same dicts. No await between the clears and the updates, so no
        # other coroutine can see a half-loaded cache.
        self._by_symbol.clear()
        self._by_symbol.update({symbol: sid for sid, symbol, _ in triples})
        self._by_id.clear()
        self._by_id.update({sid: symbol for sid, symbol, _ in triples})
        self._tick_by_symbol.clear()
        self._tick_by_symbol.update({symbol: tick for _, symbol, tick in triples})
        return len(self._by_symbol)

    def tick_size(self, symbol: str) -> Decimal:
        """Tick size for ``symbol``, from the cache. **Synchronous, and raises.**

        Synchronous because ``KiteTradingAdapter`` takes ``tick_size_for`` as a
        plain callable; async here would mean changing that contract, and the
        adapter's signature is the one already under test.

        Raises rather than returning a default. A wrong tick size does not fail
        loudly at the broker — it produces a price the exchange refuses, or
        worse, one it accepts at a level nobody chose. ``0.05`` is the common
        NSE tick and would be right often enough to hide the times it is not.
        """
        try:
            return self._tick_by_symbol[symbol]
        except KeyError:
            raise UnknownSymbolError(
                f"no cached tick size for {symbol!r}. Either the instrument sync has "
                f"not run or refresh_cache() was not called; guessing a tick would "
                f"price an order on a grid the exchange does not use."
            ) from None

    async def symbol_id(self, symbol: str) -> int:
        """Ticker -> integer id. Raises :class:`UnknownSymbolError` if absent.

        Falls back to a single query on a cache miss, then caches the result —
        an instrument added mid-session (a new listing) should not require a
        restart.
        """
        if symbol in self._by_symbol:
            return self._by_symbol[symbol]

        sid = (
            await self._session.execute(
                select(Instrument.id).where(Instrument.tradingsymbol == symbol)
            )
        ).scalar_one_or_none()
        if sid is None:
            raise UnknownSymbolError(
                f"{symbol!r} is not in the instruments table. Bars or orders for an "
                f"unknown symbol are dropped silently if this is swallowed — run the "
                f"instrument sync before ingesting."
            )
        self._by_symbol[symbol] = sid
        self._by_id[sid] = symbol
        return int(sid)

    async def symbol_name(self, symbol_id: int) -> str:
        """Integer id -> ticker."""
        if symbol_id in self._by_id:
            return self._by_id[symbol_id]
        name = (
            await self._session.execute(
                select(Instrument.tradingsymbol).where(Instrument.id == symbol_id)
            )
        ).scalar_one_or_none()
        if name is None:
            raise UnknownSymbolError(f"no instrument with id {symbol_id}")
        self._by_id[symbol_id] = name
        self._by_symbol[name] = symbol_id
        return str(name)

    async def profile(self, symbol: str) -> dict[str, Any] | None:
        """What the risk context needs about an instrument: sector and lot size.

        ``None`` when the symbol is not in the master - unknown, which the
        caller refuses on. The sector is returned as stored, ``None`` included:
        an unclassified instrument is a fact the sector check refuses with its
        own message, and inventing a sector here would hide it (E15-S13).
        """
        row = (
            await self._session.execute(
                select(Instrument.sector, Instrument.lot_size).where(
                    Instrument.tradingsymbol == symbol
                )
            )
        ).one_or_none()
        if row is None:
            return None
        sector, lot_size = row
        return {"sector": sector, "lot_size": int(lot_size)}

    async def upsert(self, instruments: Sequence[dict[str, Any]]) -> int:
        """Insert or update instruments from the daily broker sync.

        **Writes the columns its rows carry, and only those** (E07-S07). Until
        then it set ``name`` and ``sector`` from ``EXCLUDED`` while the sync's
        rows carried neither, so every morning it nulled both - and with them
        the sector check's only input. Every row carries the same columns (one
        call cannot write a column for some rows and leave it for others); a
        row carrying ``sector`` is refused, because the sector has one writer,
        :meth:`set_sectors`, and the broker's dump has no sector to state. A
        blank ``name`` or ``isin`` - "not stated" in a dump - does not erase one
        already stored.

        ``last_seen`` is bumped on conflict, which is how a symbol that stops
        appearing in the broker's dump can later be detected and deactivated.

        Chunked under PostgreSQL's bound-parameter limit, like ``bulk_upsert``:
        the real NSE dump (10,338 rows on 22 Nov 2026) at the sync's seven
        columns is 72,366 parameters, which one statement cannot carry
        (SIT-012). Returns the rows inserted or updated, counted from
        ``RETURNING``: the driver's ``rowcount`` for this statement is -1 under
        async psycopg, which is how the sync came to report ``upserted=-1``.
        """
        if not instruments:
            return 0
        keys = frozenset(instruments[0])
        if any(frozenset(row) != keys for row in instruments):
            raise ValueError(
                "every row in one instrument upsert must carry the same columns, so a "
                "column is never written for some rows and left as it was for others"
            )
        if not _INSTRUMENT_KEY <= keys:
            raise ValueError("an instrument row needs tradingsymbol and exchange")
        columns = sorted(keys - _INSTRUMENT_KEY)
        if "sector" in columns:
            raise ValueError(
                "the sector is written by set_sectors (E07-S07), never by the upsert: "
                "the broker's dump states no sector, and a second writer is how the "
                "sync came to erase it every morning"
            )
        unknown = set(columns) - INSTRUMENT_MASTER_COLUMNS
        if unknown:
            raise ValueError(
                f"an instrument upsert writes {sorted(INSTRUMENT_MASTER_COLUMNS)} beside "
                f"the key; got {sorted(unknown)}"
            )
        seen: set[tuple[str, str]] = set()
        for row in instruments:
            key = (str(row["exchange"]), str(row["tradingsymbol"]))
            if key in seen:
                # ON CONFLICT cannot affect a row twice in one statement, and
                # across two chunks the later row would silently win: two
                # tokens for one symbol is not a choice to make here.
                raise ValueError(
                    f"{key[1][:64]!r} on {key[0][:8]} appears twice in one instrument "
                    f"upsert; refusing to choose which row is right"
                )
            seen.add(key)
        stored = Instrument.__table__.c
        per_statement = max(1, _PG_MAX_BIND_PARAMS // len(keys))
        written = 0
        for start in range(0, len(instruments), per_statement):
            insert = pg_insert(Instrument).values(list(instruments[start : start + per_statement]))
            set_: dict[str, Any] = {
                column: (
                    func.coalesce(getattr(insert.excluded, column), stored[column])
                    if column in _KEPT_WHEN_UNSTATED
                    else getattr(insert.excluded, column)
                )
                for column in columns
            }
            set_["last_seen"] = func.current_date()
            upsert = insert.on_conflict_do_update(constraint="uq_instrument", set_=set_).returning(
                Instrument.id
            )
            written += len((await self._session.execute(upsert)).all())
        return written

    async def sectors_of(self, symbols: Iterable[str]) -> dict[str, str | None]:
        """The stored sector of each named NSE instrument (``None``: it has
        none). A symbol the master does not list is absent from the answer."""
        stored = Instrument.__table__.c
        names = sorted(set(symbols))
        found: dict[str, str | None] = {}
        per_select = _PG_MAX_BIND_PARAMS - 1  # the IN list, and the exchange
        for start in range(0, len(names), per_select):
            rows = (
                await self._session.execute(
                    select(stored.tradingsymbol, stored.sector).where(
                        stored.exchange == Exchange.NSE,
                        stored.tradingsymbol.in_(names[start : start + per_select]),
                    )
                )
            ).all()
            found.update(
                {str(name): None if sector is None else str(sector) for name, sector in rows}
            )
        return found

    async def set_sectors(self, sectors: Mapping[str, str]) -> dict[str, str | None]:
        """Write each NSE instrument's sector: the one writer of ``instruments.sector``.

        ``sectors`` maps Kite trading symbols to NSE sector names. Every name
        must be one of NSE's 22 sectors as ``common.sectors.NSE_SECTORS`` spells
        them, and every symbol an NSE instrument in the master; either refusal
        comes before anything is written. Nothing here can store a NULL or blank
        sector, so no write turns a classified instrument back into an unknown
        one - which the sector check would refuse, and for an instrument already
        held, would refuse every new entry for.

        Returns ``{symbol: previous}`` for each instrument whose sector changed
        (``None``: it had none); one already carrying its sector is not written.
        """
        if not sectors:
            return {}
        for symbol, sector in sectors.items():
            if not isinstance(symbol, str) or not symbol:
                raise ValueError("a sector is written for a named trading symbol")
            if sector not in NSE_SECTORS:
                shown = one_safe_line(str(sector))[:80]
                raise ValueError(
                    f"{shown!r} (for {symbol[:32]!r}) is not one of NSE's sectors; a "
                    f"second spelling of a sector would split the sector cap in two"
                )
        stored = Instrument.__table__.c
        symbols = sorted(sectors)
        previous = await self.sectors_of(symbols)
        missing = [s for s in symbols if s not in previous]
        if missing:
            raise UnknownSymbolError(
                f"{len(missing)} symbol(s) to classify are not NSE instruments in the "
                f"master (first: {missing[0][:32]!r}); classify only what the master lists"
            )
        changed = {s: previous[s] for s in symbols if previous[s] != sectors[s]}
        names = sorted(changed)
        per_update = max(1, (_PG_MAX_BIND_PARAMS - 1) // 2)  # two per row, and the exchange
        for start in range(0, len(names), per_update):
            chunk = names[start : start + per_update]
            given = values(column("symbol", String), column("sector", String), name="given").data(
                [(name, sectors[name]) for name in chunk]
            )
            result = await self._session.execute(
                update(cast("Table", Instrument.__table__))
                .where(stored.exchange == Exchange.NSE, stored.tradingsymbol == given.c.symbol)
                .values(sector=given.c.sector)
                .returning(stored.tradingsymbol)
            )
            if len(result.all()) != len(chunk):
                raise RuntimeError(
                    "the instrument master changed while sectors were being written; "
                    "nothing in this transaction should be kept"
                )
        return changed

    async def active_symbols(self) -> frozenset[str]:
        """Every symbol the master marks active - what a base universe resolves
        against (E07-S01). A delisted symbol is kept as a row (E02-S06) but is
        not active, so an index file still naming it reads as unresolved."""
        rows = (
            await self._session.execute(
                select(Instrument.tradingsymbol).where(Instrument.is_active.is_(True))
            )
        ).all()
        return frozenset(str(r[0]) for r in rows)

    async def eligible_today(self) -> list[str]:
        """Today's tradable universe with hazard flags applied.

        Reads ``v_eligible_today``, which anchors the date to Asia/Kolkata
        rather than the server timezone — see the migration for why that
        distinction matters between 00:00 and 05:30 IST.
        """
        from sqlalchemy import text

        rows = (
            await self._session.execute(text("SELECT tradingsymbol FROM v_eligible_today"))
        ).all()
        return [r[0] for r in rows]


# ---------------------------------------------------------------------------
# Bars
# ---------------------------------------------------------------------------


class BarRepository:
    """OHLCV reads and writes."""

    def __init__(self, session: AsyncSession, instruments: InstrumentRepository) -> None:
        self._session = session
        self._instruments = instruments

    async def bulk_upsert(self, bars: Sequence[dict[str, Any]], *, revise: bool = False) -> int:
        """Insert or update bars. Idempotent on ``(symbol_id, timeframe, ts)``.

        Idempotent because ingestion is at-least-once: a reconnect replays
        recent bars, and a backfill overlaps whatever is already stored. Without
        ``ON CONFLICT`` every reconnect would fail the whole batch on a
        duplicate-key error.

        **The raw OHLC of a stored bar is not changed (BR-15).** On a conflict
        the volume, trade count and vwap are updated - a late trade report
        changes those - but only when the open, high, low and close AGREE with
        the stored bar; or when the stored bar is synthetic, which a real one
        replaces. A conflicting bar whose prices differ is NOT applied: it is
        counted and logged, and the stored bar stands. ``revise=True`` is the
        deliberate correction - an operator replacing bars from a source known
        to be right - and overwrites them. The first version overwrote every
        price on every conflict, and its docstring said a corporate action
        "re-adjusts prices" here, which is what the factor columns exist so
        that nothing ever does (audit ENG-027, 17 Nov 2026).

        **Factors are made right in the same transaction.** A new bar gets the
        column default of 1; for a symbol with an ex-date after the bar that is
        wrong, so those symbols are recomputed before this returns.

        Returns the number of bars written - inserted or updated.

        **Chunking is internal and mandatory, not the caller's problem.**
        PostgreSQL's wire protocol allows at most 65535 bound parameters per
        statement. A bar carries up to 12 columns, so a naive 10,000-row batch —
        exactly what the spec's "one TX per batch of ~10k" suggests — sends
        ~120,000 parameters and fails with ``number of parameters must be
        between 0 and 65535``. That would surface during the 24-million-row
        historical backfill, not in a unit test. Splitting here means no caller
        can hit it.
        """
        if not bars:
            return 0
        if any(str(b["timeframe"]) == Timeframe.W1.value for b in bars):
            _refuse_derived(Timeframe.W1)

        # Above this size, COPY into a temp table beats a multi-row INSERT by
        # roughly an order of magnitude. Measured: 100k bars take ~24 s as
        # chunked INSERTs and comfortably under the 10 s budget via COPY. Below
        # it, COPY's temp-table setup costs more than it saves.
        if len(bars) >= _COPY_THRESHOLD:
            written = await self._bulk_upsert_via_copy(bars, revise=revise)
        else:
            written = await self._bulk_upsert_rows(bars, revise=revise)
        refused = _distinct_keys(bars) - written
        if refused > 0:
            log.error(
                "%d bar(s) conflict with a stored bar whose raw OHLC differ and were NOT "
                "applied (BR-15); the stored bars stand. Use revise=True for a correction.",
                refused,
            )
        await self._factors_after(bars)
        return written

    async def _factors_after(self, bars: Sequence[dict[str, Any]]) -> None:
        from algotrader.common.db.corporate_actions import CorporateActionRepository

        earliest: dict[int, dt.date] = {}
        for bar in bars:
            day = bar["ts"].astimezone(_IST).date()
            sid = int(bar["symbol_id"])
            if sid not in earliest or day < earliest[sid]:
                earliest[sid] = day
        actions = CorporateActionRepository(self._session)
        for sid in await actions.symbols_needing_recompute(earliest):
            await actions.recompute_factors(sid)

    async def _bulk_upsert_rows(self, bars: Sequence[dict[str, Any]], *, revise: bool) -> int:

        # Width is taken from the widest row: callers may omit optional columns,
        # and sizing off the first row alone would under-count and still overflow.
        width = max(len(b) for b in bars)
        rows_per_statement = max(1, _PG_MAX_BIND_PARAMS // max(width, 1))

        total = 0
        for start in range(0, len(bars), rows_per_statement):
            chunk = list(bars[start : start + rows_per_statement])
            stmt = pg_insert(Ohlcv).values(chunk)
            stored = Ohlcv.__table__.c
            same_prices = and_(
                stored.open == stmt.excluded.open,
                stored.high == stmt.excluded.high,
                stored.low == stmt.excluded.low,
                stored.close == stmt.excluded.close,
            )
            upsert = stmt.on_conflict_do_update(
                index_elements=["symbol_id", "timeframe", "ts"],
                set_={
                    "open": stmt.excluded.open,
                    "high": stmt.excluded.high,
                    "low": stmt.excluded.low,
                    "close": stmt.excluded.close,
                    "volume": stmt.excluded.volume,
                    "trade_count": stmt.excluded.trade_count,
                    "vwap": stmt.excluded.vwap,
                    "synthetic": stmt.excluded.synthetic,
                },
                where=None if revise else or_(stored.synthetic.is_(True), same_prices),
            ).returning(stored.symbol_id)
            # RETURNING, not rowcount: through the ORM session an INSERT of many
            # VALUES reports rowcount -1. A row the WHERE above skipped is not
            # returned, which is exactly what makes the refusal countable.
            result = await self._session.execute(upsert)
            total += len(result.all())
        return total

    async def _bulk_upsert_via_copy(
        self, bars: Sequence[dict[str, Any]], *, revise: bool = False
    ) -> int:
        """The backfill path: ``COPY`` into a temp table, then upsert from it.

        ``COPY`` is the only way to load 24 million historical bars in
        reasonable time — it streams rows in the binary protocol instead of
        parsing a statement with hundreds of thousands of bound parameters. It
        cannot express ``ON CONFLICT`` itself, hence the temp table: stream into
        it, then a single set-based ``INSERT ... SELECT ... ON CONFLICT DO
        UPDATE`` applies the same idempotency the small path has.

        ``ON COMMIT DROP`` ties the temp table's life to the transaction, so a
        failure midway leaves nothing behind to collide with the next attempt.

        The ``DISTINCT ON`` is not optional. ``ON CONFLICT`` raises
        *"cannot affect row a second time"* if the source contains two rows with
        the same conflict key, and a batch spanning a reconnect legitimately
        can. Keeping the last occurrence matches the small path's behaviour,
        where a later row overwrites an earlier one.
        """
        columns = (
            "symbol_id",
            "timeframe",
            "ts",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "trade_count",
            "vwap",
            "synthetic",
        )
        defaults: dict[str, Any] = {
            "trade_count": None,
            "vwap": None,
            "synthetic": False,
        }

        connection = await self._session.connection()
        raw = await connection.get_raw_connection()
        driver = raw.driver_connection  # psycopg AsyncConnection
        if driver is None:  # pragma: no cover - only if the pool hands back a dead conn
            raise RuntimeError("no raw psycopg connection available for COPY")

        # S608 justification: `columns` and `updatable` below are derived ONLY
        # from the module-level `columns` tuple in this function — fixed
        # identifiers, never caller input, never data. SQL identifiers cannot be
        # parameterised in PostgreSQL, so building them as text is the only
        # option; every VALUE still travels through COPY's binary protocol or a
        # bound parameter. Nothing here is reachable from market data, news, or
        # a request.
        # The justification above is a comment, and a comment does not survive
        # a refactor. This does: every identifier is checked against a strict
        # pattern immediately before it is interpolated, so a future change
        # that made `columns` reachable from data fails loudly here instead of
        # building a query. It also lets the bandit suppression below be backed
        # by an executed check rather than by a promise.
        for identifier in columns:
            if not _SAFE_IDENTIFIER.fullmatch(identifier):
                raise ValueError(
                    f"refusing to build SQL with a non-identifier column name: {identifier!r}"
                )

        col_list = ", ".join(columns)
        async with driver.cursor() as cur:
            # IF NOT EXISTS + TRUNCATE, not a bare CREATE. `ON COMMIT DROP` only
            # fires at COMMIT, so a second call inside the same transaction —
            # which is exactly what a chunked backfill does — would otherwise
            # fail with "relation _bar_load already exists". Reusing the table
            # is also cheaper than recreating it per chunk.
            await cur.execute(
                "CREATE TEMP TABLE IF NOT EXISTS _bar_load "
                "(LIKE ohlcv INCLUDING DEFAULTS) ON COMMIT DROP"
            )
            await cur.execute("TRUNCATE _bar_load")
            async with cur.copy(  # nosec B608 - identifiers validated above
                f"COPY _bar_load ({col_list}) FROM STDIN"
            ) as copy:
                for bar in bars:
                    await copy.write_row(tuple(bar.get(c, defaults.get(c)) for c in columns))

            updatable = [c for c in columns if c not in ("symbol_id", "timeframe", "ts")]
            assignments = ", ".join(f"{c} = EXCLUDED.{c}" for c in updatable)
            # BR-15, as on the small path: a stored bar's raw prices change only
            # over a synthetic bar, or under revise=True. A fixed string.
            guard = "" if revise else _KEEP_RAW_PRICES
            await cur.execute(
                f"INSERT INTO ohlcv ({col_list}) "  # noqa: S608  # nosec B608 - see _SAFE_IDENTIFIER
                f"SELECT DISTINCT ON (symbol_id, timeframe, ts) {col_list} "
                f"FROM _bar_load "
                f"ORDER BY symbol_id, timeframe, ts, ctid DESC "
                f"ON CONFLICT (symbol_id, timeframe, ts) DO UPDATE SET {assignments}{guard}"
            )
            return int(cur.rowcount or 0)

    async def latest_n(self, symbol: str, timeframe: Timeframe, n: int) -> list[dict[str, Any]]:
        """The most recent ``n`` bars, oldest first.

        Ordered ascending on return because every indicator consumes bars in
        chronological order; sorting at each call site would be the same work
        repeated and occasionally forgotten.
        """
        _refuse_derived(timeframe)
        sid = await self._instruments.symbol_id(symbol)
        rows = (
            (
                await self._session.execute(
                    select(Ohlcv)
                    .where(Ohlcv.symbol_id == sid, Ohlcv.timeframe == timeframe.value)
                    .order_by(Ohlcv.ts.desc())
                    .limit(n)
                )
            )
            .scalars()
            .all()
        )
        return [_bar_to_dict(b, symbol) for b in reversed(rows)]

    async def warm_up_batch(
        self,
        symbols: Sequence[str],
        timeframe: Timeframe,
        bars_each: int,
        *,
        before: dt.datetime | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """The last ``bars_each`` bars for many symbols, in **one** query -
        the last before ``before`` (exclusive) when it is given, so a replay
        of a past morning reads what that morning could (E07-S03).

        This is BP-2's workhorse and the reason it exists as a distinct method.
        The pre-market warm-up must load ~150 symbols × 3 timeframes inside a
        45-minute window. A per-symbol loop issuing 450 round trips misses it;
        one query with ``WHERE symbol_id = ANY(...)`` and a window function does
        not. The performance test asserts this, so a well-meaning refactor back
        into a loop fails rather than silently costing the deadline.
        """
        _refuse_derived(timeframe)
        if before is not None and before.tzinfo is None:
            raise ValueError("before must be timezone-aware")
        if not symbols:
            return {}

        ids: dict[int, str] = {}
        for symbol in symbols:
            ids[await self._instruments.symbol_id(symbol)] = symbol

        ranked = (
            select(
                Ohlcv,
                func.row_number()
                .over(
                    partition_by=Ohlcv.symbol_id,
                    order_by=Ohlcv.ts.desc(),
                )
                .label("rn"),
            )
            .where(
                Ohlcv.symbol_id.in_(list(ids)),
                Ohlcv.timeframe == timeframe.value,
                *([] if before is None else [Ohlcv.ts < before]),
            )
            .subquery()
        )

        rows = (
            await self._session.execute(
                select(ranked)
                .where(ranked.c.rn <= bars_each)
                .order_by(ranked.c.symbol_id, ranked.c.ts)
            )
        ).all()

        out: dict[str, list[dict[str, Any]]] = {s: [] for s in symbols}
        for row in rows:
            mapping = row._mapping
            symbol = ids[mapping["symbol_id"]]
            out[symbol].append(_row_to_bar_dict(mapping, symbol))
        return out

    async def range(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: dt.datetime,
        end: dt.datetime,
    ) -> list[dict[str, Any]]:
        """Bars within a half-open time range, oldest first."""
        _refuse_derived(timeframe)
        sid = await self._instruments.symbol_id(symbol)
        rows = (
            (
                await self._session.execute(
                    select(Ohlcv)
                    .where(
                        Ohlcv.symbol_id == sid,
                        Ohlcv.timeframe == timeframe.value,
                        Ohlcv.ts >= start,
                        Ohlcv.ts < end,
                    )
                    .order_by(Ohlcv.ts)
                )
            )
            .scalars()
            .all()
        )
        return [_bar_to_dict(b, symbol) for b in rows]

    async def weekly_batch(
        self,
        symbols: Sequence[str],
        weeks_each: int,
        *,
        calendar: WeekCalendar,
        through: dt.date,
    ) -> dict[str, list[dict[str, Any]]]:
        """The last ``weeks_each`` SEALED weekly bars per symbol, derived from
        the adjusted daily bars (E03-S05) - never stored, never read stored.

        A week is sealed when its last session is on or before ``through`` and
        none of its sessions precedes the store's first one (``common/weekly.py``
        has the rules and why). A symbol that did not trade in a week has no bar
        for it; fewer weeks than asked is the history there is.

        Raises :class:`~algotrader.common.weekly.StoreGapError` when the store
        holds no daily bar at all for a session the calendar trades in one of
        those weeks - a gap in the store, not a stock that did not trade - and
        ``HolidayDataError`` for a ``through`` the calendar does not cover.

        Three queries however many symbols (the store's first session, which of
        the weeks' sessions it holds, the daily bars), as ``warm_up_batch`` is
        one: the 07:30 stage reads the whole eligible universe (E11-S04).
        """
        if weeks_each < 1:
            raise ValueError(f"weeks_each must be at least 1, not {weeks_each}")
        if not symbols:
            return {}
        empty: dict[str, list[dict[str, Any]]] = {s: [] for s in symbols}
        first = await self.first_daily_session()
        if first is None:
            calendar.is_trading_day(through)  # an uncovered year is refused either way
            return empty
        weeks = sealed_weeks(calendar, through=through, store_first=first, count=weeks_each)
        if not weeks:
            return empty
        sessions = [d for week in weeks for d in week.sessions]
        held = await self.daily_sessions_held(sessions)
        missing = [d for d in sessions if d not in held]
        if missing:
            raise StoreGapError(
                f"the store holds no daily bars for {len(missing)} session(s) the calendar "
                f"trades (first: {missing[0].isoformat()}); every week across them would be "
                f"wrong - sync those sessions first"
            )
        ids: dict[int, str] = {}
        for symbol in symbols:
            ids[await self._instruments.symbol_id(symbol)] = symbol
        rows = (
            await self._session.execute(
                select(Ohlcv)
                .where(
                    Ohlcv.symbol_id.in_(list(ids)),
                    Ohlcv.timeframe == Timeframe.D1.value,
                    Ohlcv.ts >= weeks[0].open_ts,
                    Ohlcv.ts < weeks[-1].end_ts,
                )
                .order_by(Ohlcv.symbol_id, Ohlcv.ts)
            )
        ).scalars()
        daily: dict[str, list[dict[str, Any]]] = {s: [] for s in symbols}
        for row in rows:
            symbol = ids[row.symbol_id]
            daily[symbol].append(_bar_to_dict(row, symbol))
        return {symbol: weekly_bars(daily[symbol], weeks) for symbol in symbols}

    async def daily_closes(
        self, symbols: Sequence[str], sessions: Sequence[dt.date]
    ) -> dict[str, dict[dt.date, Decimal]]:
        """Each symbol's ADJUSTED daily close on each named session it traded,
        in one query (E06-S07: relative strength reads the ends of a window).
        A session the symbol did not trade is absent - never a zero."""
        out: dict[str, dict[dt.date, Decimal]] = {s: {} for s in symbols}
        if not symbols or not sessions:
            return out
        ids: dict[int, str] = {}
        for symbol in symbols:
            ids[await self._instruments.symbol_id(symbol)] = symbol
        opens = [
            dt.datetime.combine(d, MARKET_OPEN, tzinfo=_IST).astimezone(dt.UTC) for d in sessions
        ]
        rows = (
            await self._session.execute(
                select(Ohlcv).where(
                    Ohlcv.symbol_id.in_(list(ids)),
                    Ohlcv.timeframe == Timeframe.D1.value,
                    Ohlcv.ts.in_(opens),
                )
            )
        ).scalars()
        for row in rows:
            close = _adjust(row.close, row.price_adj_factor)
            if close is not None:
                out[ids[row.symbol_id]][row.ts.astimezone(_IST).date()] = close
        return out

    async def first_daily_session(self) -> dt.date | None:
        """The IST date of the earliest daily bar the store holds - where its
        history begins - or ``None`` for an empty store."""
        first = (
            await self._session.execute(
                select(func.min(Ohlcv.ts)).where(Ohlcv.timeframe == Timeframe.D1.value)
            )
        ).scalar_one_or_none()
        return None if first is None else first.astimezone(_IST).date()

    async def daily_sessions_held(self, sessions: Sequence[dt.date]) -> set[dt.date]:
        """Which of ``sessions`` the store holds at least one daily bar for, at
        that session's 09:15 IST open - one probe each, in one statement."""
        opens = [dt.datetime.combine(d, MARKET_OPEN, tzinfo=_IST) for d in sessions]
        rows = await self._session.execute(
            text(_HELD_SESSIONS), {"opens": [o.astimezone(dt.UTC) for o in opens]}
        )
        return {r[0].astimezone(_IST).date() for r in rows.all()}

    async def raw_bars_for_audit(
        self, symbol: str, timeframe: Timeframe, n: int
    ) -> list[dict[str, Any]]:
        """Unadjusted bars, exactly as the exchange published them.

        Named to be hard to reach for. Nothing in the trading path may use this:
        indicators, signals and backtests all read adjusted prices via the
        methods above (BR-16). This exists for reconciliation against a source
        and for answering "what did the tape actually say on that day".
        """
        sid = await self._instruments.symbol_id(symbol)
        rows = (
            (
                await self._session.execute(
                    select(Ohlcv)
                    .where(Ohlcv.symbol_id == sid, Ohlcv.timeframe == timeframe.value)
                    .order_by(Ohlcv.ts.desc())
                    .limit(n)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "symbol": symbol,
                "open_ts": b.ts,
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "volume": b.volume,
                "price_adj_factor": b.price_adj_factor,
                "volume_adj_factor": b.volume_adj_factor,
            }
            for b in reversed(rows)
        ]

    async def count(self, symbol: str, timeframe: Timeframe) -> int:
        sid = await self._instruments.symbol_id(symbol)
        return int(
            (
                await self._session.execute(
                    select(func.count())
                    .select_from(Ohlcv)
                    .where(Ohlcv.symbol_id == sid, Ohlcv.timeframe == timeframe.value)
                )
            ).scalar_one()
        )


#: Adjusted prices are quantised to this, matching ``Money`` (NUMERIC(14,4))
#: and the ``Price`` model type's ``decimal_places=4``.
_PRICE_QUANTUM = Decimal("0.0001")


def _adjust(value: Decimal | None, factor: Decimal) -> Decimal | None:
    """Apply an adjustment factor and quantise back to price precision.

    The quantisation is required, not cosmetic. A 1:3 split has factor 1/3,
    stored as NUMERIC(18,10); multiplying a 4-dp price by it yields 14 decimal
    places, and ``Price`` is ``Field(decimal_places=4)``. Without this, every
    adjusted bar for such a symbol raises ``decimal_max_places`` the moment
    anything builds a ``Bar`` from it — the pre-market warm-up for that symbol
    dies, and only for splits whose ratio is not a terminating decimal.

    ``ROUND_HALF_UP`` rather than banker's rounding: prices round the way a
    person expects, and adjusted history is read by humans as well as
    indicators.

    Rounding each field independently is safe for OHLC coherence because
    rounding is monotonic — ``high >= low`` implies ``round(high) >=
    round(low)``, so a coherent raw bar cannot become an incoherent adjusted
    one.

    Adjusted prices do not land on the ₹0.05 tick grid, and should not. They are
    analytical values describing what a past price means today; only live order
    prices need tick alignment.
    """
    if value is None:
        return None
    return (value * factor).quantize(_PRICE_QUANTUM, rounding=ROUND_HALF_UP)


def _adjust_volume(volume: int, factor: Decimal) -> int:
    """Adjusted share count, truncated rather than rounded.

    A consolidation scales volume down and can leave a fraction. Truncating
    under-reports liquidity by at most one share; rounding up would over-report
    it, and this number feeds the liquidity filter that decides whether a symbol
    is tradeable at all. Erring toward "less liquid than it looks" is the safe
    direction.
    """
    return int(volume * factor)


#: Which session opens hold a daily bar. An index probe per session (ts is the
#: hypertable's time index), not a scan of every daily bar in the window.
_HELD_SESSIONS = (
    "SELECT o FROM unnest(CAST(:opens AS timestamptz[])) AS o "
    "WHERE EXISTS (SELECT 1 FROM ohlcv b WHERE b.timeframe = '1d' AND b.ts = o)"
)


def _refuse_derived(timeframe: Timeframe) -> None:
    """Weekly bars are derived from the daily ones and never stored (E03-S05):
    a week across an ex-date has no raw OHLC for the store to keep. Asking the
    store for them would quietly answer nothing - an indicator that never warms
    - so it is refused."""
    if timeframe is Timeframe.W1 or str(timeframe) == Timeframe.W1.value:
        raise ValueError(
            "weekly bars are derived from the daily ones and never stored: read them "
            "with BarRepository.weekly_batch (E03-S05)"
        )


def _bar_to_dict(bar: Ohlcv, symbol: str) -> dict[str, Any]:
    """ORM row -> plain dict, with corporate action adjustment applied.

    BR-16: this is the only shape bars leave the repository in, and it is always
    adjusted. There is deliberately no sibling that returns raw prices, so no
    caller in the trading path can ask for unadjusted data by accident. Use
    :meth:`BarRepository.raw_bars_for_audit` when the unadjusted series is
    genuinely what you want.

    Repositories return dicts, not ORM instances: a detached ORM object raises
    ``MissingGreenlet`` on an unloaded attribute deep inside business logic.
    """
    price_f = bar.price_adj_factor
    volume_f = bar.volume_adj_factor
    return {
        "symbol": symbol,
        "timeframe": bar.timeframe,
        "open_ts": bar.ts,
        "open": _adjust(bar.open, price_f),
        "high": _adjust(bar.high, price_f),
        "low": _adjust(bar.low, price_f),
        "close": _adjust(bar.close, price_f),
        "volume": _adjust_volume(bar.volume, volume_f),
        "trade_count": bar.trade_count,
        "vwap": _adjust(bar.vwap, price_f),
        "synthetic": bar.synthetic,
    }


def _row_to_bar_dict(mapping: Any, symbol: str) -> dict[str, Any]:
    price_f = mapping["price_adj_factor"]
    volume_f = mapping["volume_adj_factor"]
    return {
        "symbol": symbol,
        "timeframe": mapping["timeframe"],
        "open_ts": mapping["ts"],
        "open": _adjust(mapping["open"], price_f),
        "high": _adjust(mapping["high"], price_f),
        "low": _adjust(mapping["low"], price_f),
        "close": _adjust(mapping["close"], price_f),
        "volume": _adjust_volume(mapping["volume"], volume_f),
        "trade_count": mapping["trade_count"],
        "vwap": _adjust(mapping["vwap"], price_f),
        "synthetic": mapping["synthetic"],
    }


# ---------------------------------------------------------------------------
# Hazard flags
# ---------------------------------------------------------------------------


#: The columns of ``instrument_daily_status`` a hazard source may write. The
#: key (``symbol_id``, ``trade_date``) identifies the row; ``fetched_at`` is the
#: database's own clock, never the caller's.
STATUS_COLUMNS = frozenset(
    {
        "is_t2t",
        "is_asm",
        "is_gsm",
        "gsm_stage",
        "asm_category",
        "is_fno_ban",
        "is_cas_stock",
        "has_circuit_band",
        "circuit_band_pct",
        "upper_circuit",
        "lower_circuit",
        "has_earnings_today",
        "market_cap_rs",
        "prev_close",
    }
)
_STATUS_KEY = frozenset({"symbol_id", "trade_date"})


class DailyStatusRepository:
    """Per-symbol per-day hazard flags (BR-8).

    Each hazard source owns some columns and writes **only those**: the
    surveillance roster writes ``is_asm``/``asm_category``/``is_gsm``/
    ``gsm_stage``, the T2T list ``is_t2t``, and so on. A row's other columns keep
    what their own sources wrote, or stay NULL - unknown, which every reader
    refuses. Until E04-S01 an upsert rewrote every column from its own row, so a
    T2T write would have reset the surveillance flags it followed to the
    defaults (then ``false``: checked and clean).
    """

    def __init__(self, session: AsyncSession, instruments: InstrumentRepository) -> None:
        self._session = session
        self._instruments = instruments

    async def upsert(self, rows: Sequence[dict[str, Any]]) -> int:
        """Write the columns ``rows`` carry for each (symbol, day), and only those.

        Every row must carry the same columns - the key plus the source's own
        - so one call cannot set a flag for some rows and leave it to the
        default for others. Chunked under PostgreSQL's bound-parameter limit,
        like ``bulk_upsert``: a day's roster is ~3,600 rows today and one
        statement does not stay under the limit as columns are added (SIT-012).

        Returns the rows inserted or updated, COUNTED from ``RETURNING``: the
        driver's ``rowcount`` for a multi-row ``INSERT ... ON CONFLICT`` is -1
        under async psycopg, which is how the instrument sync came to report
        ``-1`` rows written (SIT-012) - and how this did, until its test ran.
        """
        if not rows:
            return 0
        keys = frozenset(rows[0])
        if any(frozenset(row) != keys for row in rows):
            raise ValueError(
                "every row in one daily-status upsert must carry the same columns, so a "
                "flag is never written for some rows and left unknown for others"
            )
        if not _STATUS_KEY <= keys:
            raise ValueError("a daily-status row needs symbol_id and trade_date")
        columns = sorted(keys - _STATUS_KEY)
        unknown = set(columns) - STATUS_COLUMNS
        if unknown or not columns:
            raise ValueError(
                f"a daily-status upsert writes status columns only; got {sorted(unknown) or 'none'}"
            )
        per_statement = max(1, _PG_MAX_BIND_PARAMS // len(keys))
        written = 0
        for start in range(0, len(rows), per_statement):
            insert = pg_insert(InstrumentDailyStatus).values(
                list(rows[start : start + per_statement])
            )
            upsert = insert.on_conflict_do_update(
                index_elements=["symbol_id", "trade_date"],
                set_={
                    **{c: getattr(insert.excluded, c) for c in columns},
                    "fetched_at": func.now(),
                },
            ).returning(InstrumentDailyStatus.symbol_id)
            written += len((await self._session.execute(upsert)).all())
        return written

    async def for_symbol(self, symbol: str, trade_date: dt.date) -> dict[str, Any] | None:
        sid = await self._instruments.symbol_id(symbol)
        row = (
            await self._session.execute(
                select(InstrumentDailyStatus).where(
                    InstrumentDailyStatus.symbol_id == sid,
                    InstrumentDailyStatus.trade_date == trade_date,
                )
            )
        ).scalar_one_or_none()
        return None if row is None else _status_to_dict(row, symbol)

    async def for_symbols(
        self, symbols: Iterable[str], trade_date: dt.date
    ) -> dict[str, dict[str, Any]]:
        """:meth:`for_symbol` for many symbols in ONE query (E07-S02: the hard
        filters read the whole base universe). A symbol with no row for the day
        is absent - never a row of defaults: absent is unknown, and refused."""
        names = sorted(set(symbols))
        if not names:
            return {}
        rows = (
            await self._session.execute(
                select(Instrument.tradingsymbol, InstrumentDailyStatus)
                .join(Instrument, Instrument.id == InstrumentDailyStatus.symbol_id)
                .where(
                    InstrumentDailyStatus.trade_date == trade_date,
                    Instrument.tradingsymbol.in_(names),
                )
            )
        ).all()
        return {str(name): _status_to_dict(row, str(name)) for name, row in rows}

    async def cas_classification(self, trade_date: dt.date) -> dict[str, bool]:
        """Each instrument's CAS flag for ``trade_date``, by tradingsymbol - the
        ones a source wrote. A NULL is no classification, and is left out, so
        an empty answer means the day was never classified (E04-S05 compares a
        day's scope with the previous day's)."""
        rows = (
            await self._session.execute(
                select(Instrument.tradingsymbol, InstrumentDailyStatus.is_cas_stock)
                .join(Instrument, Instrument.id == InstrumentDailyStatus.symbol_id)
                .where(
                    InstrumentDailyStatus.trade_date == trade_date,
                    InstrumentDailyStatus.is_cas_stock.is_not(None),
                )
            )
        ).all()
        return {str(name): bool(flag) for name, flag in rows}


def _status_to_dict(row: InstrumentDailyStatus, symbol: str) -> dict[str, Any]:
    """The one shape a status row leaves the repository in."""
    return {
        "symbol": symbol,
        "trade_date": row.trade_date,
        "is_t2t": row.is_t2t,
        "is_asm": row.is_asm,
        "is_gsm": row.is_gsm,
        # Detail behind the booleans. GSM stage drives how severe the
        # restriction is (stage 1 is a price band; stage 4 is trade-for-trade
        # with 100% margin), and the ASM category separates short- from
        # long-term. Both are exposed here so the exclusion logic can explain
        # *why* a symbol was skipped rather than only that it was.
        "gsm_stage": row.gsm_stage,
        "asm_category": row.asm_category,
        "is_fno_ban": row.is_fno_ban,
        "is_cas_stock": row.is_cas_stock,
        "has_circuit_band": row.has_circuit_band,
        "circuit_band_pct": row.circuit_band_pct,
        "upper_circuit": row.upper_circuit,
        "lower_circuit": row.lower_circuit,
        "has_earnings_today": row.has_earnings_today,
        # Rupees; None is unknown (E04-S12) - the market-cap filter refuses it.
        "market_cap_rs": row.market_cap_rs,
        "prev_close": row.prev_close,
    }


class UniverseFilterRepository:
    """The hard filters' verdicts (E07-S02), one ``universe_filter`` row per
    base-universe stock per trade date. "Why was X excluded on D" is
    :meth:`why`; the day's whole answer is :meth:`for_day`."""

    def __init__(self, session: AsyncSession, instruments: InstrumentRepository) -> None:
        self._session = session
        self._instruments = instruments

    async def replace_day(self, trade_date: dt.date, verdicts: Sequence[Mapping[str, Any]]) -> int:
        """Replace ``trade_date``'s verdicts with ``verdicts`` - each a
        ``symbol`` with its ``excluded_by``, ``reasons`` and ``pending`` - in
        the caller's transaction, so a reader sees the old day or the new one,
        never half of each. Counted from ``RETURNING``."""
        rows = [
            {
                "trade_date": trade_date,
                "symbol_id": await self._instruments.symbol_id(v["symbol"]),
                "excluded_by": list(v["excluded_by"]),
                "reasons": list(v["reasons"]),
                "pending": list(v["pending"]),
            }
            for v in verdicts
        ]
        await self._session.execute(
            delete(UniverseFilter).where(UniverseFilter.trade_date == trade_date)
        )
        written = 0
        per_statement = max(1, _PG_MAX_BIND_PARAMS // 5)
        for start in range(0, len(rows), per_statement):
            insert = (
                pg_insert(UniverseFilter)
                .values(rows[start : start + per_statement])
                .returning(UniverseFilter.symbol_id)
            )
            written += len((await self._session.execute(insert)).all())
        return written

    async def for_day(self, trade_date: dt.date) -> dict[str, dict[str, Any]]:
        """Every verdict for ``trade_date``, by tradingsymbol."""
        rows = (
            await self._session.execute(
                select(Instrument.tradingsymbol, UniverseFilter)
                .join(Instrument, Instrument.id == UniverseFilter.symbol_id)
                .where(UniverseFilter.trade_date == trade_date)
            )
        ).all()
        return {str(name): _verdict_to_dict(row, str(name)) for name, row in rows}

    async def why(self, symbol: str, trade_date: dt.date) -> dict[str, Any] | None:
        """``symbol``'s verdict for ``trade_date``, or ``None`` when the filters
        never judged it that day (it was not in the base universe, or the
        filters did not run)."""
        sid = await self._instruments.symbol_id(symbol)
        row = (
            await self._session.execute(
                select(UniverseFilter).where(
                    UniverseFilter.trade_date == trade_date, UniverseFilter.symbol_id == sid
                )
            )
        ).scalar_one_or_none()
        return None if row is None else _verdict_to_dict(row, symbol)


def _verdict_to_dict(row: UniverseFilter, symbol: str) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "trade_date": row.trade_date,
        "excluded_by": tuple(row.excluded_by),
        "reasons": tuple(row.reasons),
        "pending": tuple(row.pending),
        "decided_at": row.decided_at,
    }


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------


class OrderRepository:
    """Order persistence, built around the two-transaction submission rule."""

    def __init__(self, session: AsyncSession, instruments: InstrumentRepository) -> None:
        self._session = session
        self._instruments = instruments

    async def insert_submitting(self, order: dict[str, Any]) -> int:
        """TX1 of order submission: record the intent **before** calling the broker.

        The row is written with status ``SUBMITTING`` and no ``broker_order_id``.
        That intermediate state is the entire recovery mechanism: if the process
        dies during the broker call, reconciliation finds a ``SUBMITTING`` row
        and knows to *query* by ``client_order_id`` rather than resubmit — which
        is what stops a timeout from becoming two real positions.
        """
        values = dict(order)
        if "symbol" in values:
            values["symbol_id"] = await self._instruments.symbol_id(values.pop("symbol"))
        values.setdefault("status", "SUBMITTING")
        values.setdefault("placed_at", dt.datetime.now(dt.UTC))
        values.setdefault("last_update_at", dt.datetime.now(dt.UTC))

        result = await self._session.execute(pg_insert(Order).values(**values).returning(Order.id))
        return int(result.scalar_one())

    async def attach_broker_id(self, client_order_id: str, broker_order_id: str) -> None:
        """TX2: record what the broker said, after the call has returned."""
        from sqlalchemy import update

        # Guarded on SUBMITTING (audit ENG-005): reconciliation may already
        # have adopted the row and moved it on (OPEN, FILLED); writing
        # SUBMITTED over that would move an order's state BACKWARDS.
        result = await self._session.execute(
            update(Order)
            .where(Order.client_order_id == client_order_id)
            .where(Order.status == "SUBMITTING")
            .values(
                broker_order_id=broker_order_id,
                status="SUBMITTED",
                last_update_at=dt.datetime.now(dt.UTC),
            )
        )
        await self._expect_one(result, client_order_id, "attach the broker id to")

    async def mark_rejected(self, client_order_id: str, *, reason: str | None) -> None:
        """TX2's other outcome: the broker refused the order (SIT-003).

        ``attach_broker_id`` records the call that succeeded. Nothing recorded
        the call that was REFUSED, so the row kept saying SUBMITTING — "this
        order is in flight" about an order that will never exist — and
        ``open_orders`` below, documented as the reconciliation working set,
        would hand it to the reconciler every 30 seconds forever.

        ``rejection_reason`` is written here because the column has existed
        since the first migration and nothing has ever populated it. The
        broker's reason code is the only explanation of why an order died, and
        it was being discarded with the exception.
        """
        from sqlalchemy import update

        # Guarded on SUBMITTING (ENG-005): a refusal is recorded against the
        # submission it refused, never over a state reconciliation has set.
        result = await self._session.execute(
            update(Order)
            .where(Order.client_order_id == client_order_id)
            .where(Order.status == "SUBMITTING")
            .values(
                status="REJECTED",
                rejection_reason=reason,
                last_update_at=dt.datetime.now(dt.UTC),
            )
        )
        await self._expect_one(result, client_order_id, "mark rejected")

    async def _expect_one(self, result: Any, client_order_id: str, what: str) -> bool:
        """An UPDATE that matched nothing is not a success (audit ENG-005).

        No row at all: the key is wrong, and the caller believes it recorded
        something it did not - raise. A row in another state: the write was
        guarded off on purpose, so say so and report False.
        """
        if result.rowcount == 1:
            return True
        current = await self.find_by_client_order_id(client_order_id)
        if current is None:
            raise LookupError(f"no order {client_order_id} to {what}")
        log.warning(
            "did not %s %s: it is %s, not SUBMITTING", what, client_order_id, current["status"]
        )
        return False

    async def find_by_client_order_id(self, client_order_id: str) -> dict[str, Any] | None:
        """The recovery lookup. Hot path after an ambiguous broker failure.

        ``client_order_id`` is UNIQUE (BR-2), which is what makes
        query-don't-retry safe: without the constraint a race could double
        -insert and this lookup would return an arbitrary one of two rows.
        """
        row = (
            await self._session.execute(
                select(Order).where(Order.client_order_id == client_order_id)
            )
        ).scalar_one_or_none()
        return None if row is None else await self._order_to_dict(row)

    async def open_orders(self) -> list[dict[str, Any]]:
        """Everything not in a terminal state — the reconciliation working set.

        The terminal set is asked of ``OrderStatus.is_terminal`` rather than
        restated here. It was three string literals until E15-S09 - a second
        definition of a fact the state machine owns, which would have silently
        kept reconciling a status the enum had learned was terminal, or stopped
        reconciling one it had learned was not.
        """
        from algotrader.common.enums import OrderStatus

        terminal = tuple(s.value for s in OrderStatus if s.is_terminal)
        rows = (
            (await self._session.execute(select(Order).where(Order.status.notin_(terminal))))
            .scalars()
            .all()
        )
        return [await self._order_to_dict(r) for r in rows]

    async def orders_placed_since(self, since: dt.datetime) -> list[dict[str, Any]]:
        """Every order placed at or after ``since``, in any status.

        The reconciliation loop needs FILLED rows too, not only open ones: which
        broker fills are ours is answered by all of today's orders, and a
        working set that dropped the filled ones would call our own completed
        trades unknown and halt the day on them.
        """
        if since.tzinfo is None:
            raise ValueError(f"{since!r} is naive; which day's orders is ambiguous")
        rows = (
            (
                await self._session.execute(
                    select(Order).where(Order.placed_at >= since).order_by(Order.id)
                )
            )
            .scalars()
            .all()
        )
        return [await self._order_to_dict(r) for r in rows]

    async def orders_for_correlations(self, ids: Sequence[Any]) -> list[dict[str, Any]]:
        """Every order of these correlation ids, any status, in placement order
        (E12-S10: a closed position's round trip, whatever day it ran)."""
        wanted = list({uuid.UUID(str(i)) for i in ids})
        if not wanted:
            return []
        rows = (
            (
                await self._session.execute(
                    select(Order).where(Order.correlation_id.in_(wanted)).order_by(Order.id)
                )
            )
            .scalars()
            .all()
        )
        return [await self._order_to_dict(r) for r in rows]

    async def apply_broker_state(
        self,
        client_order_id: str,
        *,
        status: str,
        filled_quantity: int,
        average_price: Decimal | None,
        broker_order_id: str | None,
    ) -> None:
        """Record what the broker says about one of our orders (E15-S09).

        Deliberately dumb, like ``attach_broker_id`` and ``mark_rejected``:
        persistence, not policy. Whether the move is LEGAL is decided by the
        reconciler against ``execution/order_state.py`` before this is called,
        and the ``fill_not_over`` CHECK refuses a filled quantity above the
        ordered one at the database.

        ``broker_order_id`` is written only when supplied, because adopting a
        SUBMITTING row is exactly the case where we learn it for the first time,
        and every other case must not overwrite it with None.
        """
        from sqlalchemy import update

        values: dict[str, Any] = {
            "status": status,
            "filled_quantity": filled_quantity,
            "average_price": average_price,
            "last_update_at": dt.datetime.now(dt.UTC),
        }
        if broker_order_id is not None:
            values["broker_order_id"] = broker_order_id
        result = await self._session.execute(
            update(Order).where(Order.client_order_id == client_order_id).values(**values)
        )
        if cast("CursorResult[Any]", result).rowcount != 1:
            # ENG-005: a mismatched key was a silent success.
            raise LookupError(f"no order {client_order_id} to apply the broker's state to")

    async def _order_to_dict(self, row: Order) -> dict[str, Any]:
        return {
            "id": row.id,
            "client_order_id": row.client_order_id,
            "broker_order_id": row.broker_order_id,
            "correlation_id": row.correlation_id,
            "symbol": await self._instruments.symbol_name(row.symbol_id),
            "side": row.side,
            "order_type": row.order_type,
            "product": row.product,
            "quantity": row.quantity,
            "limit_price": row.limit_price,
            "trigger_price": row.trigger_price,
            "market_protection": row.market_protection,
            "status": row.status,
            "filled_quantity": row.filled_quantity,
            "average_price": row.average_price,
            "intent": row.intent,
            "placed_at": row.placed_at,
            "last_update_at": row.last_update_at,
            "rejection_reason": row.rejection_reason,
        }


# ---------------------------------------------------------------------------
# Positions
# ---------------------------------------------------------------------------


class PositionRepository:
    """Position persistence and slot allocation."""

    def __init__(self, session: AsyncSession, instruments: InstrumentRepository) -> None:
        self._session = session
        self._instruments = instruments

    async def open_position(self, position: dict[str, Any]) -> int:
        """Open a position and claim its slot in one statement.

        A ``UniqueViolation`` here means the slot or the symbol was taken
        between the Redis lock check and this insert. **That is a normal,
        expected outcome under concurrency, not an error to surface** — callers
        must catch it and treat it as "slot taken". See
        ``EPIC01_TECHNICAL_SPEC.md §8.4``.
        """
        values = dict(position)
        if "symbol" in values:
            values["symbol_id"] = await self._instruments.symbol_id(values.pop("symbol"))
        values.setdefault("status", PositionStatus.OPEN.value)
        result = await self._session.execute(
            pg_insert(Position).values(**values).returning(Position.id)
        )
        return int(result.scalar_one())

    async def open_positions(self) -> list[dict[str, Any]]:
        rows = (
            (
                await self._session.execute(
                    select(Position).where(Position.status != PositionStatus.CLOSED.value)
                )
            )
            .scalars()
            .all()
        )
        return [await self._position_to_dict(r) for r in rows]

    async def occupied_slots(self) -> set[int]:
        """Which slot indices currently hold an open position."""
        rows = (
            (
                await self._session.execute(
                    select(Position.slot_index).where(
                        Position.status != PositionStatus.CLOSED.value
                    )
                )
            )
            .scalars()
            .all()
        )
        return set(rows)

    async def close_position(
        self,
        position_id: int,
        *,
        exit_price: Decimal,
        exit_reason: str,
        realized_pnl: Decimal,
        closed_at: dt.datetime | None = None,
        max_favourable_excursion: Decimal | None = None,
        max_adverse_excursion: Decimal | None = None,
    ) -> None:
        """Close a position. All three exit fields are required together.

        The ``ck_closed_complete`` CHECK enforces this at the database level too
        — a CLOSED row that cannot say when, at what price, or why is an
        unauditable hole in the trade record and a tax-reporting problem.

        The excursions are OPTIONAL because they are journal data, not audit
        data, and a close must never fail for want of them. E15-S05 added
        them: without a writer, "MFE/MAE tracking" would have computed two
        numbers in memory and dropped them at the one moment they become
        history.
        """
        from sqlalchemy import update

        # Guarded on NOT CLOSED, with the row count checked (audit ENG-005):
        # a second close overwrote the first close's price and P&L, and a
        # mismatched id was a silent success. The first close of a position
        # is the record; a repeat is refused, a missing row raises.
        result = await self._session.execute(
            update(Position)
            .where(Position.id == position_id)
            .where(Position.status != PositionStatus.CLOSED.value)
            .values(
                status=PositionStatus.CLOSED.value,
                closed_at=closed_at or dt.datetime.now(dt.UTC),
                exit_price=exit_price,
                exit_reason=exit_reason,
                realized_pnl=realized_pnl,
                max_favourable_excursion=max_favourable_excursion,
                max_adverse_excursion=max_adverse_excursion,
            )
        )
        if cast("CursorResult[Any]", result).rowcount == 1:
            return
        exists = (
            await self._session.execute(select(Position.status).where(Position.id == position_id))
        ).scalar_one_or_none()
        if exists is None:
            raise LookupError(f"no position {position_id} to close")
        log.warning(
            "position %s is already closed; the first close stands and this one is ignored",
            position_id,
        )

    async def closed_since(self, since: dt.datetime) -> list[dict[str, Any]]:
        """Positions closed at or after ``since``, oldest first (E15-S13).

        The loss checks read today's realised P&L and the current losing
        streak, and both are facts about CLOSED trades - an open position's
        P&L is unrealised and lives in the book. Oldest first, so the streak
        is counted backwards from the end without a re-sort.
        """
        if since.tzinfo is None:
            raise ValueError("closed_since needs a timezone-aware instant")
        rows = (
            (
                await self._session.execute(
                    select(Position)
                    .where(Position.status == PositionStatus.CLOSED.value)
                    .where(Position.closed_at >= since)
                    .order_by(Position.closed_at, Position.id)
                )
            )
            .scalars()
            .all()
        )
        return [await self._position_to_dict(r) for r in rows]

    async def closed_for_strategy(self, strategy_id: str) -> list[dict[str, Any]]:
        """Every CLOSED position of ``strategy_id``, oldest close first (E12-S10:
        the degradation monitor's record of what the strategy did)."""
        rows = (
            (
                await self._session.execute(
                    select(Position)
                    .where(Position.strategy_id == strategy_id)
                    .where(Position.status == PositionStatus.CLOSED.value)
                    .order_by(Position.closed_at, Position.id)
                )
            )
            .scalars()
            .all()
        )
        return [await self._position_to_dict(r) for r in rows]

    async def entries_on(self, trade_date: dt.date, strategy_id: str, symbol: str) -> int:
        """Positions ``strategy_id`` opened in ``symbol`` on ``trade_date`` (IST).

        What the signal loop hands the evaluator as ``entries_today``, so
        ``max_entries_per_day`` is enforced against entries that happened
        rather than signals that were sent (E13-S01). Every status counts: a
        position stopped out at 10:00 is still the day's entry. The day is the
        IST trading day; a UTC date would cut the session at 05:30.

        Raises UnknownSymbolError for a symbol not in the master - an answer
        of 0 would be "no entries yet" about an instrument nobody can trade.
        """
        start = dt.datetime.combine(trade_date, dt.time(0, 0), tzinfo=_IST).astimezone(dt.UTC)
        end = start + dt.timedelta(days=1)
        known = (
            await self._session.execute(
                select(Instrument.id).where(Instrument.tradingsymbol == symbol)
            )
        ).scalar_one_or_none()
        if known is None:
            raise UnknownSymbolError(symbol)
        count = (
            await self._session.execute(
                select(func.count(Position.id))
                .where(Position.symbol_id == known)
                .where(Position.strategy_id == strategy_id)
                .where(Position.opened_at >= start)
                .where(Position.opened_at < end)
            )
        ).scalar_one()
        return int(count)

    async def _position_to_dict(self, row: Position) -> dict[str, Any]:
        return {
            "position_id": row.id,
            "correlation_id": row.correlation_id,
            "symbol": await self._instruments.symbol_name(row.symbol_id),
            "strategy_id": row.strategy_id,
            "slot_index": row.slot_index,
            "direction": row.direction,
            "quantity": row.quantity,
            "entry_price": row.entry_price,
            "stop_price": row.stop_price,
            "target_price": row.target_price,
            "opened_at": row.opened_at,
            "squareoff_deadline": row.squareoff_deadline,
            "status": row.status,
            "closed_at": row.closed_at,
            "exit_price": row.exit_price,
            "exit_reason": row.exit_reason,
            "realized_pnl": row.realized_pnl,
            # Omitted until E15-S05, and open_positions() is how the book is
            # rebuilt after a restart - so a restart silently reset every
            # excursion to zero while the columns held the real values. The
            # gap was invisible because the only reader never asked.
            "max_favourable_excursion": row.max_favourable_excursion,
            "max_adverse_excursion": row.max_adverse_excursion,
        }


# ---------------------------------------------------------------------------
# Audit reads
# ---------------------------------------------------------------------------


class DecisionLogRepository:
    """**Reads only.** Writes go through ``AuditWriter`` (E01-S05).

    The separation is not stylistic. An audit entry written inside a business
    transaction vanishes when that transaction rolls back — and a failed attempt
    is often exactly the thing you need to investigate later. ``AuditWriter``
    owns its own session factory and refuses a caller-supplied session, so
    sharing one is impossible rather than merely discouraged.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def by_correlation(self, correlation_id: uuid.UUID) -> list[dict[str, Any]]:
        """One trade, end to end. The audit explorer's main query."""
        rows = (
            (
                await self._session.execute(
                    select(DecisionLog)
                    .where(DecisionLog.correlation_id == correlation_id)
                    .order_by(DecisionLog.ts, DecisionLog.seq)
                )
            )
            .scalars()
            .all()
        )
        return [_decision_to_dict(r) for r in rows]

    async def recent_rejections(self, limit: int = 100) -> list[dict[str, Any]]:
        """ "Why isn't it trading?" — the highest-value debugging query.

        Every spelling a producer writes for "did not trade"
        (:data:`models.REJECTION_OUTCOMES`) - the predicate ``ix_audit_reason``
        covers. It filtered on ``'REJECT'``, which nothing writes (ENG-026).
        """
        rows = (
            (
                await self._session.execute(
                    select(DecisionLog)
                    .where(DecisionLog.outcome.in_(REJECTION_OUTCOMES))
                    .order_by(DecisionLog.ts.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return [_decision_to_dict(r) for r in rows]

    async def max_seq(self) -> int:
        """The current chain head. Used by the audit writer to continue the chain."""
        value = (
            await self._session.execute(select(func.max(DecisionLog.seq)))
        ).scalar_one_or_none()
        return int(value or 0)


def _decision_to_dict(row: DecisionLog) -> dict[str, Any]:
    return {
        "id": row.id,
        "ts": row.ts,
        "seq": row.seq,
        "correlation_id": row.correlation_id,
        "stage": row.stage,
        "symbol_id": row.symbol_id,
        "outcome": row.outcome,
        "reason_code": row.reason_code,
        "payload": row.payload,
        "latency_ms": row.latency_ms,
        "service": row.service,
        "prev_hash": row.prev_hash,
        "row_hash": row.row_hash,
    }


# ---------------------------------------------------------------------------
# Strategy registry
# ---------------------------------------------------------------------------


class StrategyRepository:
    """The ``strategy`` table, for :class:`algotrader.strategy.registry.StrategyRegistry`.

    **Insert and read, nothing else.** A registered document never changes -
    the application role can UPDATE only the lifecycle columns, and cannot
    DELETE at all (migration ``a986f25d3838``) - so a method here that
    rewrote ``dsl`` would fail on the first call in production while passing
    every test that connects as the table owner. State transitions are
    E12-S02's, through those columns.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def insert_strategy(self, row: dict[str, Any]) -> bool:
        """Write one row; False if its id or its content hash is already taken.

        ``ON CONFLICT DO NOTHING`` with no target covers both the primary key
        and ``uq_strategy_dsl_hash``, so a lost race comes back as an answer
        the registry can explain rather than an IntegrityError mid-transaction.
        Any OTHER refusal - a CHECK, the parent foreign key - still raises:
        those mean the registry's own checks were bypassed.
        """
        result = await self._session.execute(
            pg_insert(Strategy).values(**row).on_conflict_do_nothing().returning(Strategy.id)
        )
        return result.scalar_one_or_none() is not None

    async def strategy_by_id(self, strategy_id: str) -> dict[str, Any] | None:
        row = (
            await self._session.execute(select(Strategy).where(Strategy.id == strategy_id))
        ).scalar_one_or_none()
        return None if row is None else _strategy_to_dict(row, await self._approvals([row.id]))

    async def strategy_by_hash(self, dsl_hash: str) -> dict[str, Any] | None:
        row = (
            await self._session.execute(select(Strategy).where(Strategy.dsl_hash == dsl_hash))
        ).scalar_one_or_none()
        return None if row is None else _strategy_to_dict(row, await self._approvals([row.id]))

    async def _approvals(self, ids: Sequence[str] | None = None) -> dict[str, dict[str, Any]]:
        """``strategy_approval`` rows by strategy id (RSK-007). Every read of a
        strategy carries its approval, so the registry can hold a live state
        to one without asking separately."""
        query = select(StrategyApproval)
        if ids is not None:
            query = query.where(StrategyApproval.strategy_id.in_(list(ids)))
        rows = (await self._session.execute(query)).scalars().all()
        return {
            a.strategy_id: {
                "dsl_hash": a.dsl_hash,
                "approved_by": a.approved_by,
                "approved_at": a.approved_at,
                "approved_as": a.approved_as,
                "approved_login": a.approved_login,
            }
            for a in rows
        }

    async def all_strategies(self) -> list[dict[str, Any]]:
        """Every row, in registration order. Dozens, never thousands: the
        registry caps what runs (STRATEGY_ENGINE.md §11 ``registry``), and a
        rejected strategy is one row however many trials it took."""
        rows = (
            (
                await self._session.execute(
                    select(Strategy).order_by(Strategy.hypothesis_frozen_at, Strategy.id)
                )
            )
            .scalars()
            .all()
        )
        approvals = await self._approvals()
        return [_strategy_to_dict(r, approvals) for r in rows]


class StrategyLifecycleRepository:
    """A strategy's state, for :class:`algotrader.strategy.lifecycle.LifecycleMachine`
    (E12-S02) - the one place the application changes it.

    Apart from :class:`StrategyRepository` on purpose: the registry's store
    inserts and reads, and offers no way to change a row
    (``tests/security/test_strategy_registry_integrity.py``). This one reads a
    strategy through it and changes only the lifecycle columns, which is all
    the application role may UPDATE; the database refuses any transition
    STRATEGY_ENGINE 4 does not have, and records each change.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._strategies = StrategyRepository(session)

    async def strategy_by_id(self, strategy_id: str) -> dict[str, Any] | None:
        return await self._strategies.strategy_by_id(strategy_id)

    async def change_state(
        self, strategy_id: str, *, from_state: str, to_state: str, reason: str
    ) -> bool:
        """Move a strategy - only if it is still in ``from_state``, the state its
        gate was checked in. False: something moved it first, and nothing was
        written. The database refuses a transition STRATEGY_ENGINE 4 does not
        have, records the change with ``reason`` in ``strategy_state_change``
        and stamps ``state_changed_at`` with its own clock (E12-S02)."""
        values: dict[str, Any] = {"state": to_state, "state_reason": reason}
        if to_state == StrategyState.RETIRED.value:
            values["retirement_reason"] = reason
        result = await self._session.execute(
            update(Strategy)
            .where(Strategy.id == strategy_id, Strategy.state == from_state)
            .values(**values)
            .returning(Strategy.id)
        )
        return result.scalar_one_or_none() is not None

    async def state_history(self, strategy_id: str) -> list[dict[str, Any]]:
        """Every change of the strategy's state, oldest first."""
        rows = (
            (
                await self._session.execute(
                    select(StrategyStateChange)
                    .where(StrategyStateChange.strategy_id == strategy_id)
                    .order_by(StrategyStateChange.changed_at, StrategyStateChange.id)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "from_state": r.from_state,
                "to_state": r.to_state,
                "reason": r.reason,
                "changed_at": r.changed_at,
                "changed_as": r.changed_as,
                "changed_login": r.changed_login,
                "dsl_hash": r.dsl_hash,
            }
            for r in rows
        ]

    async def latest_validation(self, strategy_id: str) -> dict[str, Any] | None:
        """The strategy's most recent gauntlet run (``strategy_validation``)."""
        row = (
            await self._session.execute(
                select(StrategyValidation)
                .where(StrategyValidation.strategy_id == strategy_id)
                .order_by(StrategyValidation.run_at.desc(), StrategyValidation.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        return {
            "id": row.id,
            "passed": row.passed,
            "run_at": row.run_at,
            # The degradation monitor's baseline (E12-S10): per trade, in net R.
            "observed_sharpe": row.observed_sharpe,
            "win_rate": row.win_rate,
            "max_drawdown_r": row.max_drawdown_r,
        }


class StrategyPerformanceRepository:
    """The degradation monitor's store (E12-S10): which strategies it watches,
    and each day's figures in ``strategy_performance``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def strategies_in(self, states: Sequence[str]) -> list[str]:
        """Ids of the strategies in ``states``, in registration order."""
        known = {s.value for s in StrategyState}
        unknown = [s for s in states if s not in known]
        if unknown:
            raise ValueError(f"not strategy states: {unknown}")
        rows = await self._session.execute(
            select(Strategy.id)
            .where(Strategy.state.in_(list(states)))
            .order_by(Strategy.created_at, Strategy.id)
        )
        return [str(r) for r in rows.scalars().all()]

    async def record(self, row: Mapping[str, Any]) -> None:
        """The day's figures for one strategy. Running the monitor again on the
        same day replaces them: the row says what the latest run saw - so after
        a move, the strategy in its NEW state. The figures that moved it stay in
        that move's ``strategy_state_change.reason``, which nothing rewrites."""
        columns = (
            "strategy_id",
            "as_of",
            "state",
            "trades",
            "wins",
            "realized_pnl",
            "avg_r",
            "realized_sharpe",
            "vs_backtest_ratio",
        )
        if set(row) != set(columns):
            raise ValueError(f"a performance row has exactly {columns}, not {sorted(row)}")
        stmt = pg_insert(StrategyPerformance).values(**dict(row))
        stmt = stmt.on_conflict_do_update(
            index_elements=["strategy_id", "as_of"],
            set_={c: stmt.excluded[c] for c in columns if c not in ("strategy_id", "as_of")},
        )
        await self._session.execute(stmt)

    async def figures(self, strategy_id: str) -> list[dict[str, Any]]:
        """Every recorded day for ``strategy_id``, oldest first."""
        rows = (
            (
                await self._session.execute(
                    select(StrategyPerformance)
                    .where(StrategyPerformance.strategy_id == strategy_id)
                    .order_by(StrategyPerformance.as_of)
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "as_of": r.as_of,
                "state": r.state,
                "trades": r.trades,
                "wins": r.wins,
                "realized_pnl": r.realized_pnl,
                "avg_r": r.avg_r,
                "realized_sharpe": r.realized_sharpe,
                "vs_backtest_ratio": r.vs_backtest_ratio,
            }
            for r in rows
        ]


class StrategyApprovalRepository:
    """Writes ``strategy_approval`` - and only works for ``common.roles.APPROVER_ROLE``.

    The session must have run ``SET ROLE algotrader_approver``: the
    application role has SELECT on the table and no more, which is the point
    (RSK-007), and a member of the approver role writing under its own name
    is refused. The database records the role, the login and the time; the
    caller names the human and the document.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def approve(self, strategy_id: str, *, dsl_hash: str, approved_by: str) -> None:
        await self._session.execute(
            pg_insert(StrategyApproval).values(
                strategy_id=strategy_id, dsl_hash=dsl_hash, approved_by=approved_by
            )
        )


def _strategy_to_dict(row: Strategy, approvals: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "version": row.version,
        "parent_id": row.parent_id,
        "origin": row.origin,
        "state": row.state,
        "dsl": row.dsl,
        "dsl_hash": row.dsl_hash,
        "hypothesis": row.hypothesis,
        "hypothesis_frozen_at": row.hypothesis_frozen_at,
        "applicable_regimes": list(row.applicable_regimes),
        "created_at": row.created_at,
        "created_by": row.created_by,
        "approved_by": row.approved_by,
        "approved_at": row.approved_at,
        "state_changed_at": row.state_changed_at,
        "retirement_reason": row.retirement_reason,
        "approval": approvals.get(row.id),
    }


# ---------------------------------------------------------------------------
# The day's plan and shadow signals (E13-S01)
# ---------------------------------------------------------------------------


class PlanRepository:
    """Reads the day's LOCKED plan. The signal loop's only source of symbols.

    Read-only: the plan is written by the pre-market job (E11-S08) and frozen
    at 09:12. An unlocked plan is still being built, so it is not returned -
    trading the draft of a plan is trading something nobody has frozen.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def locked_plan(self, trade_date: dt.date) -> dict[str, Any] | None:
        plan = (
            await self._session.execute(
                select(DailyPlan)
                .where(DailyPlan.trade_date == trade_date)
                .where(DailyPlan.locked_at.is_not(None))
            )
        ).scalar_one_or_none()
        if plan is None:
            return None
        rows = (
            await self._session.execute(
                select(Instrument.tradingsymbol, PlanCandidate.status, PlanCandidate.rank)
                .join(Instrument, Instrument.id == PlanCandidate.symbol_id)
                .where(PlanCandidate.plan_id == plan.id)
                .order_by(PlanCandidate.rank)
            )
        ).all()
        return {
            "trade_date": plan.trade_date,
            "locked_at": plan.locked_at,
            "config_hash": plan.config_hash,
            "candidates": [
                {"symbol": symbol, "status": status, "rank": rank} for symbol, status, rank in rows
            ],
        }


class ShadowSignalRepository:
    """``shadow_signal``: what a SHADOW strategy would have done (E13-S01).

    The SHADOW route's only destination. Insert-only here; E12-S09's end-of-
    day evaluation fills ``hypothetical_outcome``.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record_shadow_signal(self, row: dict[str, Any]) -> int:
        values = dict(row)
        symbol = values.pop("symbol")
        known = (
            await self._session.execute(
                select(Instrument.id).where(Instrument.tradingsymbol == symbol)
            )
        ).scalar_one_or_none()
        if known is None:
            raise UnknownSymbolError(symbol)
        values["symbol_id"] = known
        result = await self._session.execute(
            pg_insert(ShadowSignal).values(**values).returning(ShadowSignal.id)
        )
        return int(result.scalar_one())


# ---------------------------------------------------------------------------
# The trial registry (E12-S04, STRATEGY_ENGINE.md §6)
# ---------------------------------------------------------------------------

#: Trials run before the registry existed, counted into the DSR denominator.
#: **Zero, deliberately (E12-S04 build concern, 21 Nov 2026):** this system has
#: never run a backtest - the gauntlet (E12-S05..S08) does not exist, and the
#: one shipped strategy was written, not searched for. If the owner has
#: backtested strategies OUTSIDE this system, those runs are trials too and
#: must be recorded before the first DSR is computed (an owner question, on
#: the story). A count that starts at zero when searching already happened
#: makes DSR optimistic exactly when it matters most.
PRE_REGISTRY_TRIALS = 0

_TRIAL_HASH = re.compile(r"^[0-9a-f]{64}$")
_GAUNTLET_CHECK = re.compile(r"^G(?:[1-9]|1[0-2])$")
#: strategy_trial's NUMERIC(8,4) and NUMERIC(5,4) - refused at construction,
#: not at the INSERT, which is the moment the record is wanted.
_STAT_LIMIT = Decimal("10000")


@dataclass(frozen=True, slots=True)
class TrialRecord:
    """One gauntlet run, as the registry stores it. Construction validates:
    holding one proves it fits the table and says something coherent."""

    strategy_id: str
    strategy_hash: str  # StrategyDocument.content_hash(): a hash of behaviour
    origin: StrategyOrigin
    outcome: TrialOutcome
    report: dict[str, Any]
    failed_check: str | None = None
    observed_sharpe: Decimal | None = None
    deflated_sharpe: Decimal | None = None
    pbo: Decimal | None = None
    trade_count: int | None = None
    generation_batch_id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        if not 0 < len(self.strategy_id) <= 64:
            raise ValueError(f"strategy_id must be 1-64 characters, got {len(self.strategy_id)}")
        if not _TRIAL_HASH.match(self.strategy_hash):
            raise ValueError("strategy_hash must be a content hash: 64 lowercase hex characters")
        origin, outcome = StrategyOrigin(self.origin), TrialOutcome(self.outcome)
        if outcome is TrialOutcome.REJECTED:
            if self.failed_check is None or not _GAUNTLET_CHECK.match(self.failed_check):
                raise ValueError(
                    f"a REJECTED trial names the check it failed (G1-G12), "
                    f"not {self.failed_check!r}"
                )
        elif self.failed_check is not None:
            raise ValueError(f"a PASSED trial failed no check, but names {self.failed_check!r}")
        for name in ("observed_sharpe", "deflated_sharpe"):
            value = getattr(self, name)
            if value is not None and not (value.is_finite() and abs(value) < _STAT_LIMIT):
                raise ValueError(f"{name} is {value}: a finite number under {_STAT_LIMIT} in size")
        if self.pbo is not None and not (self.pbo.is_finite() and 0 <= self.pbo <= 1):
            raise ValueError(f"pbo is a probability, not {self.pbo}")
        if self.trade_count is not None and self.trade_count < 0:
            raise ValueError(f"trade_count is {self.trade_count}")
        if not isinstance(self.report, dict) or not self.report:
            raise ValueError("a trial carries its validation report - an empty one records nothing")
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "outcome", outcome)


class TrialRepository:
    """``strategy_trial``: every gauntlet run, pass or fail, forever (BR-4).

    **Insert and count, nothing else** - the application role has INSERT but no
    UPDATE or DELETE (``tests/integration/test_service_login.py`` connects AS the
    service login and is refused both), because deleting a failed trial deflates
    the DSR denominator and inflates every later validation.

    **Every run is a row; the count is of distinct hashes** (STRATEGY_ENGINE.md
    §6). A parameter sweep's settings hash apart, so 20 settings are 20 trials;
    a genuinely identical re-run hashes the same and adds a row but not a
    trial. The count is GLOBAL: §6 speaks of "the relevant search family" and
    defines none, and a larger denominator is the conservative direction for
    DSR. Narrowing it is E12-S07's decision, with a definition.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(self, trial: TrialRecord) -> int:
        """Write one run; its row id. The caller commits."""
        values = {
            "strategy_id": trial.strategy_id,
            "strategy_hash": trial.strategy_hash,
            "origin": str(trial.origin),
            "generation_batch_id": trial.generation_batch_id,
            "observed_sharpe": trial.observed_sharpe,
            "deflated_sharpe": trial.deflated_sharpe,
            "pbo": trial.pbo,
            "trade_count": trial.trade_count,
            "outcome": str(trial.outcome),
            "failed_check": trial.failed_check,
            "report": trial.report,
        }
        result = await self._session.execute(
            pg_insert(StrategyTrial).values(**values).returning(StrategyTrial.id)
        )
        return int(result.scalar_one())

    async def effective_trial_count(self) -> int:
        """The DSR denominator: distinct strategy hashes ever trialled, plus
        :data:`PRE_REGISTRY_TRIALS`. Rejections count; deletions cannot happen."""
        result = await self._session.execute(
            select(func.count(func.distinct(StrategyTrial.strategy_hash)))
        )
        return int(result.scalar_one()) + PRE_REGISTRY_TRIALS  # COUNT always returns a row
