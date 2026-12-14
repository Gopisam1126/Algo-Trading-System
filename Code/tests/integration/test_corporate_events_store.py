"""E04-S06 against the real schema: NSE's PR file into ``corporate_action``,
the adjustment factors on ``ohlcv``, and ``has_earnings_today`` in
``instrument_daily_status``.

The unit tests prove the parse and the sync's decisions. This proves the seams:

* MCX's real 1:5 split (ex 2 Jan 2026), from the real eve file, written once,
  with every earlier bar's factor rescaled in the same transaction - so the
  adjusted series runs straight across the ex-date - and a re-run changing
  nothing.
* A bonus rescales, a dividend is recorded and rescales nothing
  (``APPLY_DIVIDEND_ADJUSTMENT`` is off), and a preference-share bonus and a
  rights issue reach no table at all.
* The earnings flag written for every active instrument from a complete
  window, beside a roster flag it leaves alone; and left unknown - NULL - for
  a window with a missing session, or one reaching a year the calendar lacks.
* The market caps (E04-S12): NSE's own figure from the real eve file in
  ``market_cap_rs``, beside the columns other sources wrote; an instrument
  the file does not price left unknown; and zero refused by the table itself.
* The command, run as an operator runs it, under the services' login.

The instruments, bars and rows this writes are committed (the store opens its
own transactions, as production does), so the fixture removes what it added,
at both ends (QA-E15-28). The earnings flag is written for EVERY active
instrument, so its days are cleared for every instrument.
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from algotrader.common.calendar import MarketCalendar, load_holidays_with_status
from algotrader.common.db import engine as db_engine
from algotrader.common.db.repositories import (
    BarRepository,
    DailyStatusRepository,
    InstrumentRepository,
)
from algotrader.common.enums import Timeframe
from algotrader.premarket.corporate_events import (
    CorporateEventSync,
    EarningsWindow,
    PrArchive,
    PrFileMissingError,
    RepositoryEventStore,
)
from algotrader.premarket.surveillance import Fetched, SyncOutcome
from tests.pr_files import (
    bc_row,
    bm_row,
    evening,
    fill_archive,
    make_zip,
    mcap_member,
    mcap_row,
    real,
    window_of,
)

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]
JAN1, JAN2 = dt.date(2026, 1, 1), dt.date(2026, 1, 2)
T = dt.date(2026, 6, 16)  # a window the calendar covers whole
EVE = dt.date(2026, 6, 15)
DAYS = [JAN2, T]
SYMBOLS = ("MCX", "MCX-BE", "EVACME", "EVBETA", "EVGAMMA")
#: The eve of T: one action of each kind the seam has to treat differently.
EVE_BC = [
    bc_row("EVACME", T.isoformat(), "BONUS 1:1"),
    bc_row("EVBETA", T.isoformat(), "INTDIV - RS 5 PER SH"),
    bc_row("EVGAMMA", T.isoformat(), "SCH AGMT-BONUS NCRPS 1:1"),
    bc_row("EVGAMMA", T.isoformat(), "RIGHTS 1:5 @PRM RS 100/-"),
]
EVE_BM = [
    bm_row("EVACME", T),
    bm_row("EVBETA", T, "Fund Raising/Other business matters"),
]
EVE_FILE = make_zip(
    EVE,
    bc=EVE_BC,
    bm=EVE_BM,
    # EVGAMMA is not priced: its market cap must stay unknown.
    mcap=mcap_member(
        EVE,
        [
            mcap_row(EVE, "EVACME", "52345678901.25"),
            mcap_row(EVE, "EVBETA", "1500000000.00", category="Permitted"),
        ],
    ),
)


def _owner(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://")


def _wipe(url: str, before: set[str]) -> None:
    with psycopg.connect(_owner(url), autocommit=True) as conn:
        conn.execute("DELETE FROM instrument_daily_status WHERE trade_date = ANY(%s)", (DAYS,))
        conn.execute("DELETE FROM corporate_action WHERE source LIKE 'nse:PR%%'")
        added = [s for s in SYMBOLS if s not in before]
        conn.execute(
            "DELETE FROM ohlcv WHERE symbol_id IN "
            "(SELECT id FROM instruments WHERE tradingsymbol = ANY(%s))",
            (added,),
        )
        conn.execute("DELETE FROM instruments WHERE tradingsymbol = ANY(%s)", (added,))


def _seed(url: str) -> set[str]:
    with psycopg.connect(_owner(url)) as conn:
        before = {r[0] for r in conn.execute("SELECT tradingsymbol FROM instruments").fetchall()}
    _wipe(url, before)
    with psycopg.connect(_owner(url), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO instruments "
                "(tradingsymbol, exchange, broker_token, tick_size, lot_size) "
                "VALUES (%s, 'NSE', %s, 0.05, 1) "
                "ON CONFLICT (exchange, tradingsymbol) DO NOTHING",
                [(s, f"ce-{i}") for i, s in enumerate(SYMBOLS)],
            )
    return before


async def _seed_bars(
    factory: async_sessionmaker[AsyncSession],
    symbol: str,
    ex: dt.date,
    *,
    before: Decimal,
    after: Decimal,
    volume_before: int,
    volume_after: int,
) -> None:
    """Weekday ``1d`` bars a fortnight either side of ``ex``, priced as the
    raw tape prints a basis change: a cliff that is not a price move."""
    async with factory() as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        symbol_id = await instruments.symbol_id(symbol)
        rows = []
        for offset in range(-14, 8):
            day = ex + dt.timedelta(days=offset)
            if day.weekday() >= 5:
                continue
            price = before if day < ex else after
            rows.append(
                {
                    "symbol_id": symbol_id,
                    "timeframe": "1d",
                    "ts": dt.datetime.combine(day, dt.time(3, 45), tzinfo=dt.UTC),
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": volume_before if day < ex else volume_after,
                }
            )
        await BarRepository(session, instruments).bulk_upsert(rows)
        await session.commit()


def _factors(url: str, symbol: str) -> dict[bool, set[tuple[Decimal, Decimal]]]:
    """The distinct (price, volume) factors on ``symbol``'s bars, keyed by
    whether the bar is before the ex-date its test uses."""
    with psycopg.connect(_owner(url)) as conn:
        rows = conn.execute(
            "SELECT ts, price_adj_factor, volume_adj_factor FROM ohlcv o "
            "JOIN instruments i ON i.id = o.symbol_id WHERE i.tradingsymbol = %s",
            (symbol,),
        ).fetchall()
    ex = JAN2 if symbol.startswith("MCX") else T
    out: dict[bool, set[tuple[Decimal, Decimal]]] = {True: set(), False: set()}
    for ts, price, volume in rows:
        out[ts.date() < ex].add((Decimal(price).normalize(), Decimal(volume).normalize()))
    return out


def _actions(url: str) -> list[tuple[str, str, dt.date, Any, Any, Any, str]]:
    with psycopg.connect(_owner(url)) as conn:
        return [
            (r[0], r[1], r[2], r[3], r[4], r[5], r[6])
            for r in conn.execute(
                "SELECT i.tradingsymbol, a.action_type, a.ex_date, a.ratio_from, a.ratio_to, "
                "a.dividend_amount, a.source FROM corporate_action a "
                "JOIN instruments i ON i.id = a.symbol_id ORDER BY 1, 2, 3"
            ).fetchall()
        ]


def _active(url: str) -> int:
    with psycopg.connect(_owner(url)) as conn:
        row = conn.execute("SELECT count(*) FROM instruments WHERE is_active").fetchone()
        assert row is not None
        return int(row[0])


def _market_caps(url: str, day: dt.date) -> dict[str, Decimal | None]:
    """``market_cap_rs`` by symbol for ``day``'s rows."""
    with psycopg.connect(_owner(url)) as conn:
        return {
            str(r[0]): r[1]
            for r in conn.execute(
                "SELECT i.tradingsymbol, s.market_cap_rs FROM instrument_daily_status s "
                "JOIN instruments i ON i.id = s.symbol_id WHERE s.trade_date = %s",
                (day,),
            ).fetchall()
        }


def _earnings_column(url: str, day: dt.date) -> tuple[int, int, int]:
    """(rows, flagged, unknown) for ``day``'s ``has_earnings_today``."""
    with psycopg.connect(_owner(url)) as conn:
        row = conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE has_earnings_today), "
            "count(*) FILTER (WHERE has_earnings_today IS NULL) "
            "FROM instrument_daily_status WHERE trade_date = %s",
            (day,),
        ).fetchone()
        assert row is not None
        return int(row[0]), int(row[1]), int(row[2])


@pytest.fixture
def seeded(migrated_database: str) -> Iterator[str]:
    before = _seed(migrated_database)
    yield migrated_database
    _wipe(migrated_database, before)


@pytest.fixture
async def factory(seeded: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine: AsyncEngine = db_engine.create_engine_from_url(seeded)
    yield db_engine.create_session_factory(engine)
    await engine.dispose()


@pytest.fixture
def calendar() -> MarketCalendar:
    status = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
    return MarketCalendar(status.dates, covers_years=status.covers_years)


def _serve(files: dict[dt.date, bytes]) -> Any:
    def fetch(day: dt.date) -> Fetched:
        if day not in files:
            raise PrFileMissingError(f"NSE has no PR file for {day} (HTTP 404)")
        return Fetched(files[day], evening(day))

    return fetch


def _sync(
    calendar: MarketCalendar,
    factory: async_sessionmaker[AsyncSession],
    archive: Path,
    files: dict[dt.date, bytes],
) -> CorporateEventSync:
    async def no_wait(_: float) -> None:
        return None

    return CorporateEventSync(
        calendar=calendar,
        archive=PrArchive(archive),
        store=RepositoryEventStore(factory),
        window=EarningsWindow(),
        fetch=_serve(files),
        now=lambda: dt.datetime(2026, 12, 10, 12, tzinfo=dt.UTC),
        sleep=no_wait,
    )


async def _status(
    factory: async_sessionmaker[AsyncSession], symbol: str, day: dt.date
) -> dict[str, Any] | None:
    async with factory() as session:
        instruments = InstrumentRepository(session)
        await instruments.refresh_cache()
        return await DailyStatusRepository(session, instruments).for_symbol(symbol, day)


# ---------------------------------------------------------------------------
# The corporate actions
# ---------------------------------------------------------------------------


class TestMcxSplitFromTheRealEveFile:
    async def _mcx(self, factory: async_sessionmaker[AsyncSession]) -> None:
        for symbol in ("MCX", "MCX-BE"):
            await _seed_bars(
                factory,
                symbol,
                JAN2,
                before=Decimal("11000"),
                after=Decimal("2200"),
                volume_before=1_000,
                volume_after=5_000,
            )

    async def test_written_on_its_eve_with_the_history_rescaled(
        self, seeded: str, factory, calendar, tmp_path
    ) -> None:
        await self._mcx(factory)
        result = await _sync(calendar, factory, tmp_path, {JAN1: real("PR010126")}).sync_day(JAN2)
        assert result.actions is SyncOutcome.STORED and result.eve == JAN1
        assert result.recorded == 2 and result.not_in_master > 0
        assert _actions(seeded) == [
            ("MCX", "SPLIT", JAN2, Decimal(2), Decimal(10), None, "nse:PR010126"),
            ("MCX-BE", "SPLIT", JAN2, Decimal(2), Decimal(10), None, "nse:PR010126"),
        ]
        # Every bar before the ex-date carries the split; none on or after it.
        for symbol in ("MCX", "MCX-BE"):
            assert _factors(seeded, symbol) == {
                True: {(Decimal("0.2"), Decimal(5))},
                False: {(Decimal(1), Decimal(1))},
            }
        # So the adjusted series runs straight across the ex-date: the
        # repository's own read, the one every consumer uses.
        async with factory() as session:
            instruments = InstrumentRepository(session)
            await instruments.refresh_cache()
            bars = await BarRepository(session, instruments).range(
                "MCX",
                Timeframe.D1,
                dt.datetime(2025, 12, 1, tzinfo=dt.UTC),
                dt.datetime(2026, 2, 1, tzinfo=dt.UTC),
            )
        assert len(bars) > 10
        assert {Decimal(b["close"]) for b in bars} == {Decimal("2200")}
        assert {Decimal(b["volume"]) for b in bars} == {Decimal(5_000)}

    async def test_the_earnings_flag_of_a_window_in_an_uncovered_year_stays_unknown(
        self, seeded: str, factory, calendar, tmp_path
    ) -> None:
        """2 Jan's window reaches into 2025, which the calendar does not cover;
        the actions still go in."""
        result = await _sync(calendar, factory, tmp_path, {JAN1: real("PR010126")}).sync_day(JAN2)
        assert result.actions is SyncOutcome.STORED
        assert result.earnings is SyncOutcome.REFUSED and "does not cover" in result.detail
        rows, flagged, unknown = _earnings_column(seeded, JAN2)
        assert flagged == 0 and unknown == rows

    async def test_a_rerun_changes_nothing(self, seeded: str, factory, calendar, tmp_path) -> None:
        await self._mcx(factory)
        sync = _sync(calendar, factory, tmp_path, {JAN1: real("PR010126")})
        await sync.sync_day(JAN2)
        first = (_actions(seeded), _factors(seeded, "MCX"), _market_caps(seeded, JAN2))
        # From the archive the first run filled - and a fresh process.
        again = await _sync(calendar, factory, tmp_path, {}).sync_day(JAN2)
        assert again.actions is SyncOutcome.STORED and again.recorded == 2
        assert again.market_cap is SyncOutcome.STORED
        assert (_actions(seeded), _factors(seeded, "MCX"), _market_caps(seeded, JAN2)) == first

    async def test_mcx_market_cap_is_nses_figure_from_the_same_eve_file(
        self, seeded: str, factory, calendar, tmp_path
    ) -> None:
        """E04-S12 AC2: NSE's number for the session the file is named for,
        written for the trade date it opens - and AC1: MCX-BE, which NSE's 1
        Jan list does not price, has no market cap, not a zero."""
        result = await _sync(calendar, factory, tmp_path, {JAN1: real("PR010126")}).sync_day(JAN2)
        assert result.market_cap is SyncOutcome.STORED and result.capped == 1
        assert _market_caps(seeded, JAN2) == {"MCX": Decimal("560421076941.00")}
        mcx = await _status(factory, "MCX", JAN2)
        assert mcx is not None and mcx["market_cap_rs"] == Decimal("560421076941.00")
        assert await _status(factory, "MCX-BE", JAN2) is None


class TestEachKindMeetsTheTableItsOwnWay:
    async def test_bonus_dividend_preference_bonus_and_rights(
        self, seeded: str, factory, calendar, tmp_path
    ) -> None:
        for symbol in ("EVACME", "EVBETA"):
            await _seed_bars(
                factory,
                symbol,
                T,
                before=Decimal("400"),
                after=Decimal("200") if symbol == "EVACME" else Decimal("395"),
                volume_before=1_000,
                volume_after=2_000,
            )
        files = window_of(T, calendar, {EVE: EVE_FILE})
        result = await _sync(calendar, factory, tmp_path, files).sync_day(T)
        assert (result.actions, result.earnings) == (SyncOutcome.STORED, SyncOutcome.STORED)
        source = f"nse:PR{EVE:%d%m%y}"
        assert _actions(seeded) == [
            ("EVACME", "BONUS", T, Decimal(1), Decimal(2), None, source),
            ("EVBETA", "DIVIDEND", T, None, None, Decimal(5), source),
        ]
        # The bonus halves the history; the dividend leaves it alone.
        assert _factors(seeded, "EVACME")[True] == {(Decimal("0.5"), Decimal(2))}
        assert _factors(seeded, "EVBETA")[True] == {(Decimal(1), Decimal(1))}
        # The preference bonus and the rights issue are named, never written.
        assert any("EVGAMMA" in u and "PREFERENCE SHARES" in u for u in result.unrecorded)
        assert any("EVGAMMA" in u and "RIGHTS" in u for u in result.unrecorded)


# ---------------------------------------------------------------------------
# The earnings flag
# ---------------------------------------------------------------------------


class TestTheMarketCap:
    async def test_written_beside_the_other_sources_and_only_where_priced(
        self, seeded: str, factory, calendar, tmp_path
    ) -> None:
        with psycopg.connect(_owner(seeded), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO instrument_daily_status (symbol_id, trade_date, is_asm) "
                "SELECT id, %s, true FROM instruments WHERE tradingsymbol = 'EVBETA'",
                (T,),
            )
        files = window_of(T, calendar, {EVE: EVE_FILE})
        result = await _sync(calendar, factory, tmp_path, files).sync_day(T)
        assert result.market_cap is SyncOutcome.STORED and result.capped == 2
        caps = _market_caps(seeded, T)
        assert caps["EVACME"] == Decimal("52345678901.25")
        assert caps["EVBETA"] == Decimal("1500000000.00")
        # EVGAMMA's row exists (its earnings flag was written) - with no market cap.
        assert "EVGAMMA" in caps and caps["EVGAMMA"] is None
        beta = await _status(factory, "EVBETA", T)
        assert beta is not None and beta["is_asm"] is True  # left alone
        # Read back as a reader (E07-S02) will read it: through the repository.
        assert beta["market_cap_rs"] == Decimal("1500000000.00")
        gamma = await _status(factory, "EVGAMMA", T)
        assert gamma is not None and gamma["market_cap_rs"] is None

    async def test_a_bad_mcap_leaves_every_market_cap_unknown(
        self, seeded: str, factory, calendar, tmp_path
    ) -> None:
        bare = make_zip(EVE, bc=[bc_row("EVACME", T.isoformat(), "BONUS 1:1")])
        files = window_of(T, calendar, {EVE: bare})
        result = await _sync(calendar, factory, tmp_path, files).sync_day(T)
        assert (result.actions, result.earnings) == (SyncOutcome.STORED, SyncOutcome.STORED)
        assert result.market_cap is SyncOutcome.REFUSED
        assert set(_market_caps(seeded, T).values()) == {None}

    @pytest.mark.parametrize("value", ["0", "0.00", "-1.00"])
    def test_the_table_refuses_a_market_cap_of_zero_or_below(self, seeded: str, value: str) -> None:
        with psycopg.connect(_owner(seeded)) as conn:
            try:
                with pytest.raises(psycopg.errors.CheckViolation, match="market_cap_positive"):
                    conn.execute(
                        "INSERT INTO instrument_daily_status "
                        "(symbol_id, trade_date, market_cap_rs) "
                        "SELECT id, %s, %s FROM instruments WHERE tradingsymbol = 'EVACME'",
                        (T, Decimal(value)),
                    )
            finally:
                conn.rollback()

    def test_the_table_holds_a_paisa_and_the_largest_company(self, seeded: str) -> None:
        """The control: the smallest figure above zero, and one past any
        company's (Rs 10^15), fit the column."""
        with psycopg.connect(_owner(seeded)) as conn:
            try:
                for value in ("0.01", "999999999999999.99"):
                    conn.execute(
                        "INSERT INTO instrument_daily_status "
                        "(symbol_id, trade_date, market_cap_rs) "
                        "SELECT id, %s, %s FROM instruments WHERE tradingsymbol = 'EVACME' "
                        "ON CONFLICT (symbol_id, trade_date) DO UPDATE "
                        "SET market_cap_rs = EXCLUDED.market_cap_rs",
                        (T, Decimal(value)),
                    )
                row = conn.execute(
                    "SELECT market_cap_rs FROM instrument_daily_status s JOIN instruments i "
                    "ON i.id = s.symbol_id WHERE i.tradingsymbol = 'EVACME' AND trade_date = %s",
                    (T,),
                ).fetchone()
                assert row is not None and row[0] == Decimal("999999999999999.99")
            finally:
                conn.rollback()


class TestTheEarningsFlag:
    async def test_every_active_instrument_is_written_beside_the_roster(
        self, seeded: str, factory, calendar, tmp_path
    ) -> None:
        # The roster wrote first; the earnings flag must leave its column alone.
        with psycopg.connect(_owner(seeded), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO instrument_daily_status (symbol_id, trade_date, is_asm) "
                "SELECT id, %s, true FROM instruments WHERE tradingsymbol = 'EVBETA'",
                (T,),
            )
        files = window_of(T, calendar, {EVE: EVE_FILE})
        result = await _sync(calendar, factory, tmp_path, files).sync_day(T)
        assert result.earnings is SyncOutcome.STORED
        active = _active(seeded)
        assert result.written == active and result.flagged == 1
        assert _earnings_column(seeded, T) == (active, 1, 0)
        acme = await _status(factory, "EVACME", T)
        beta = await _status(factory, "EVBETA", T)
        assert acme is not None and acme["has_earnings_today"] is True
        assert acme["is_asm"] is None  # only its own column was written
        assert beta is not None and beta["has_earnings_today"] is False and beta["is_asm"] is True

    async def test_a_missing_session_leaves_every_flag_unknown(
        self, seeded: str, factory, calendar, tmp_path
    ) -> None:
        files = window_of(T, calendar, {EVE: EVE_FILE})
        gap = calendar.previous_trading_day(T - dt.timedelta(days=30))
        del files[gap]
        result = await _sync(calendar, factory, tmp_path, files).sync_day(T)
        assert result.actions is SyncOutcome.STORED  # the eve file was there
        assert result.earnings is SyncOutcome.MISSING and str(gap) in result.detail
        # The market cap needs only the eve file, so T's rows exist - and every
        # earnings flag on them is unknown, none written false.
        assert result.market_cap is SyncOutcome.STORED
        rows, flagged, unknown = _earnings_column(seeded, T)
        assert rows == 2 and flagged == 0 and unknown == rows
        acme = await _status(factory, "EVACME", T)
        assert acme is not None and acme["has_earnings_today"] is None
        assert acme["market_cap_rs"] == Decimal("52345678901.25")


async def test_the_store_reads_the_master_from_the_table(factory) -> None:
    assert set(SYMBOLS) <= await RepositoryEventStore(factory).active_symbols()


# ---------------------------------------------------------------------------
# The command, as an operator runs it
# ---------------------------------------------------------------------------


@pytest.fixture
def deployed_seeded(deployed_database: dict[str, str]) -> Iterator[dict[str, str]]:
    before = _seed(deployed_database["owner"])
    yield deployed_database
    _wipe(deployed_database["owner"], before)


class TestTheCommand:
    """``scripts/sync_corporate_events.py`` end to end: a process of its own
    (the test process sets the Windows event-loop policy for itself -
    SIT-011), under the services' login the real first-init script creates."""

    @staticmethod
    def _run(url: str, archive: Path, **env: str) -> subprocess.CompletedProcess[str]:
        script = CODE / "scripts" / "sync_corporate_events.py"
        argv = ["--date", T.isoformat(), "--archive", str(archive), "--offline"]
        return subprocess.run(  # a fixed command: this interpreter, this repository's script
            [sys.executable, str(script), *argv],
            env={**os.environ, "DATABASE_URL": url, **env},
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    @staticmethod
    def _archive(path: Path, eve: bytes = EVE_FILE) -> Path:
        status = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
        calendar = MarketCalendar(status.dates, covers_years=status.covers_years)
        fill_archive(PrArchive(path), T, calendar, window_of(T, calendar, {EVE: eve}))
        return path

    def test_the_services_login_writes_the_day(self, deployed_seeded, tmp_path) -> None:
        done = self._run(deployed_seeded["svc"], self._archive(tmp_path))
        assert done.returncode == 0, done.stderr[-2000:]
        owner = deployed_seeded["owner"]
        active = _active(owner)
        assert _earnings_column(owner, T) == (active, 1, 0)
        assert [a[:3] for a in _actions(owner)] == [
            ("EVACME", "BONUS", T),
            ("EVBETA", "DIVIDEND", T),
        ]
        assert (
            "1 session(s). actions: 1 stored, 0 missing, 0 refused; earnings: 1 stored, "
            "0 missing, 0 refused; market cap: 1 stored, 0 missing, 0 refused; "
            f"2 action row(s), {active} earnings flag(s) and 2 market cap(s) written; "
            "2 action(s) not recorded"
        ) in done.stdout
        assert _market_caps(owner, T)["EVACME"] == Decimal("52345678901.25")
        assert "NOT RECORDED: EVGAMMA UNMODELLED PREFERENCE SHARES" in done.stdout

    def test_a_bad_mcap_refuses_the_market_cap_alone_and_says_so(
        self, deployed_seeded, tmp_path
    ) -> None:
        """What an operator sees when NSE's mcap member does not add up: the
        day's market cap REFUSED with its reason, the rest of the day written."""
        bad = make_zip(
            EVE,
            bc=EVE_BC,
            bm=EVE_BM,
            mcap=mcap_member(EVE, [mcap_row(EVE, "EVACME", "5.00")], totals={"Total": "1.00"}),
        )
        done = self._run(deployed_seeded["svc"], self._archive(tmp_path, bad))
        assert done.returncode == 1, done.stderr[-2000:]
        owner = deployed_seeded["owner"]
        line = next(ln for ln in done.stdout.splitlines() if ln.startswith(f"  {T}"))
        assert "actions=STORED" in line and "earnings=STORED" in line
        assert "market_cap=REFUSED" in line and "capped=0" in line
        assert f"      MARKET CAP: market cap refused: mcap of {EVE}: the Total rows" in done.stdout
        assert "market cap: 0 stored, 0 missing, 1 refused" in done.stdout
        assert set(_market_caps(owner, T).values()) == {None}
        assert len(_actions(owner)) == 2

    def test_a_login_that_could_rewrite_the_record_is_refused(
        self, deployed_seeded, tmp_path
    ) -> None:
        done = self._run(deployed_seeded["owner"], self._archive(tmp_path))
        assert done.returncode == 2, done.stderr[-2000:]
        assert "refused:" in done.stderr and "algotrader_svc" in done.stderr
        assert _earnings_column(deployed_seeded["owner"], T)[0] == 0
        assert _actions(deployed_seeded["owner"]) == []

    def test_a_missing_archive_exits_1_and_writes_nothing(self, deployed_seeded, tmp_path) -> None:
        done = self._run(deployed_seeded["svc"], tmp_path)  # empty, offline
        assert done.returncode == 1, done.stderr[-2000:]
        assert "actions: 0 stored, 1 missing" in done.stdout
        assert _earnings_column(deployed_seeded["owner"], T)[0] == 0

    def test_a_configuration_that_does_not_load_exits_2(self, deployed_seeded, tmp_path) -> None:
        done = self._run(
            deployed_seeded["svc"],
            self._archive(tmp_path),
            ALGOTRADER_CONFIG=str(tmp_path / "missing.yaml"),
        )
        assert done.returncode == 2, done.stderr[-2000:]
        assert "configuration did not load" in done.stderr
        assert _earnings_column(deployed_seeded["owner"], T)[0] == 0
