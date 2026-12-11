"""NSE PR files for the E04-S06 tests: the real ones under
``tests/fixtures/pr`` (NSE's own, reduced to the ``bc`` and ``bm`` members), and
minimal synthetic ones built the way NSE lays them out."""

from __future__ import annotations

import datetime as dt
import io
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from algotrader.common.calendar import IST, MarketCalendar
from algotrader.premarket.corporate_events import BC_HEADER, LOOKBACK_DAYS, PrArchive

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pr"
BC_HEAD = ",".join(BC_HEADER)
BM_HEAD = "COMPANY NAME    SYMBOL     : BM DATE    : BM PURPOSE"


def real(stem: str) -> bytes:
    """NSE's file, e.g. ``real("PR010126")``."""
    return (FIXTURES / f"{stem}.zip").read_bytes()


def make_zip(
    session: dt.date,
    *,
    bc: Sequence[str] = (),
    bm: Sequence[str] = (),
    bc_head: str = BC_HEAD,
    bm_head: str = BM_HEAD,
    bc_name: str | None = None,
    bm_name: str | None = None,
) -> bytes:
    buffer = io.BytesIO()
    stamp = f"{session:%d%m%Y}"
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(bc_name or f"bc{stamp}.csv", "\n".join([bc_head, *bc]) + "\n")
        archive.writestr(bm_name or f"bm{stamp}.txt", "\n".join([bm_head, *bm]) + "\n")
    return buffer.getvalue()


def bc_row(symbol: str, ex: str, purpose: str, series: str = "EQ") -> str:
    """A ``bc`` row: series, symbol, name, record date, BC start/end, ex-date,
    no-delivery start/end, purpose."""
    return f"{series},{symbol},{symbol} Ltd,{ex},,,{ex},,,{purpose}"


def bm_row(symbol: str, when: dt.date, purpose: str = "Financial Results") -> str:
    return f"{symbol} Limited {symbol} : {when:%d-%b-%Y}".upper() + f" : {purpose}"


def evening(day: dt.date) -> dt.datetime:
    """When NSE writes a session's PR file (16:40 IST, as on real days)."""
    return dt.datetime.combine(day, dt.time(16, 40), tzinfo=IST)


def window_of(
    trade_date: dt.date,
    calendar: MarketCalendar,
    special: Mapping[dt.date, bytes] | None = None,
) -> dict[dt.date, bytes]:
    """A minimal file for every session of T's window, plus ``special``."""
    files: dict[dt.date, bytes] = {}
    day = trade_date - dt.timedelta(days=LOOKBACK_DAYS)
    while day < trade_date:
        if calendar.is_trading_day(day):
            files[day] = make_zip(day)
        day += dt.timedelta(days=1)
    files.update(special or {})
    return files


def fill_archive(
    archive: PrArchive,
    trade_date: dt.date,
    calendar: MarketCalendar,
    files: Mapping[dt.date, bytes],
) -> None:
    """What a completed online run leaves for T: every file NSE wrote in the
    window, each written that evening, and an absence for each other day - so
    ``--offline`` can run."""
    day = trade_date - dt.timedelta(days=LOOKBACK_DAYS)
    while day < trade_date:
        if day in files:
            archive.keep(day, files[day], written=evening(day))
        else:
            assert not calendar.is_trading_day(day), f"no file for the session {day}"
            archive.mark_absent(day, at=dt.datetime.combine(day, dt.time(23, 59), tzinfo=IST))
        day += dt.timedelta(days=1)
