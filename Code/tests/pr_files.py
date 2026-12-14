"""NSE PR files for the E04-S06 and E04-S12 tests: the real ones under
``tests/fixtures/pr`` (NSE's own, reduced to the ``bc`` and ``bm`` members -
and ``mcap`` in PR010126 and PR091226), and minimal synthetic ones built the
way NSE lays them out."""

from __future__ import annotations

import datetime as dt
import io
import zipfile
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path

from algotrader.common.calendar import IST, MarketCalendar
from algotrader.premarket.corporate_events import (
    BC_HEADER,
    LOOKBACK_DAYS,
    MCAP_HEADER,
    MIN_MARKET_CAP_ROWS,
    PrArchive,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pr"
BC_HEAD = ",".join(BC_HEADER)
BM_HEAD = "COMPANY NAME    SYMBOL     : BM DATE    : BM PURPOSE"
MCAP_HEAD = ",".join(MCAP_HEADER)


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
    mcap: str | None = None,
    mcap_name: str | None = None,
) -> bytes:
    """A PR zip; with an ``mcap`` member only when one is given
    (``mcap_member``), as only the eve file's is read."""
    buffer = io.BytesIO()
    stamp = f"{session:%d%m%Y}"
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(bc_name or f"bc{stamp}.csv", "\n".join([bc_head, *bc]) + "\n")
        archive.writestr(bm_name or f"bm{stamp}.txt", "\n".join([bm_head, *bm]) + "\n")
        if mcap is not None:
            archive.writestr(mcap_name or f"mcap{stamp}.csv", mcap)
    return buffer.getvalue()


def _nse_date(day: dt.date) -> str:
    return f"{day:%d %b %Y}".upper()


def mcap_row(
    session: dt.date,
    symbol: str,
    rupees: str | Decimal,
    *,
    series: str = "EQ",
    category: str = "Listed",
    dated: dt.date | None = None,
) -> str:
    """An ``mcap`` row laid out as NSE's (padded cells, the price column
    unread): trade date, symbol, series, name, category, last trade date,
    face value, issue size, close, market cap."""
    when = _nse_date(dated or session)
    return (
        f"{when},{symbol},{series},{symbol + ' LTD':<25},{category:<10},{when},"
        f"{'10.00':>19},{'1000000':>18},{'100.00':>18},{rupees!s:>18}"
    )


def mcap_member(
    session: dt.date,
    rows: Sequence[str] = (),
    *,
    fill: int | None = None,
    totals: Mapping[str, str] | None = None,
    head: str = MCAP_HEAD,
) -> str:
    """A whole ``mcap`` member: ``rows``, then filler rows (``FILL0000``...,
    Rs 10 lakh each) up to ``MIN_MARKET_CAP_ROWS`` unless ``fill`` says how
    many, then NSE's three total lines - computed from the rows unless
    ``totals`` gives them."""
    count = max(MIN_MARKET_CAP_ROWS - len(rows), 0) if fill is None else fill
    body = [*rows, *(mcap_row(session, f"FILL{i:04d}", "1000000.00") for i in range(count))]
    sums = {"Listed": Decimal(0), "Permitted": Decimal(0)}
    for row in body:
        cells = [cell.strip() for cell in row.split(",")]
        if len(cells) == len(MCAP_HEADER) and cells[4] in sums and cells[9]:
            try:
                sums[cells[4]] += Decimal(cells[9])
            except ArithmeticError:
                pass  # a row a test made unreadable on purpose
    figures = {**{k: f"{v:.2f}" for k, v in sums.items()}, "Total": f"{sum(sums.values()):.2f}"}
    figures.update(totals or {})
    when = _nse_date(session)
    tail = [
        f"{when},{name:<10},  ,{'':<25},{'':<10},{'':<11},{'0.00':>19},{'0':>18},{'0.00':>18},"
        f"{figures[name]:>18}"
        for name in ("Listed", "Permitted", "Total")
    ]
    return "\n".join([head, *body, *tail]) + "\n"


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
