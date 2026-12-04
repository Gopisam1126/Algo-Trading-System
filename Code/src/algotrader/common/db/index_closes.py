"""Reads and writes of ``index_close``: NSE's index values per session (E06-S07)."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from algotrader.common.db.models import IndexClose

#: PostgreSQL's bound-parameter limit, as ``repositories._PG_MAX_BIND_PARAMS``.
_PG_MAX_BIND_PARAMS: Final = 65535
_COLUMNS: Final = ("index_name", "trade_date", "open", "high", "low", "close")


class IndexCloseRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def upsert(self, rows: Sequence[dict[str, Any]]) -> int:
        """Write index values; idempotent on (index_name, trade_date). Every row
        carries exactly the six columns. Chunked under the parameter limit and
        counted from ``RETURNING`` (the multi-row rowcount is -1 under async
        psycopg - SIT-012)."""
        if not rows:
            return 0
        if any(frozenset(row) != frozenset(_COLUMNS) for row in rows):
            raise ValueError(f"an index_close row carries exactly {list(_COLUMNS)}")
        per_statement = max(1, _PG_MAX_BIND_PARAMS // len(_COLUMNS))
        written = 0
        for start in range(0, len(rows), per_statement):
            insert = pg_insert(IndexClose).values(list(rows[start : start + per_statement]))
            upsert = insert.on_conflict_do_update(
                index_elements=["index_name", "trade_date"],
                set_={
                    "open": insert.excluded.open,
                    "high": insert.excluded.high,
                    "low": insert.excluded.low,
                    "close": insert.excluded.close,
                    "fetched_at": func.now(),
                },
            ).returning(IndexClose.index_name)
            written += len((await self._session.execute(upsert)).all())
        return written

    async def closes(
        self, names: Iterable[str], start: dt.date, end: dt.date
    ) -> dict[str, list[tuple[dt.date, Decimal]]]:
        """The named indices' closes on sessions in ``[start, end]``, oldest
        first. An index with none in the range is an empty list."""
        wanted = sorted(set(names))
        out: dict[str, list[tuple[dt.date, Decimal]]] = {name: [] for name in wanted}
        if not wanted:
            return out
        rows = await self._session.execute(
            select(IndexClose.index_name, IndexClose.trade_date, IndexClose.close)
            .where(
                IndexClose.index_name.in_(wanted),
                IndexClose.trade_date >= start,
                IndexClose.trade_date <= end,
            )
            .order_by(IndexClose.index_name, IndexClose.trade_date)
        )
        for name, day, close in rows.all():
            out[str(name)].append((day, Decimal(close)))
        return out

    async def sessions_held(self, start: dt.date, end: dt.date) -> set[dt.date]:
        """Sessions in ``[start, end]`` for which any index value is stored."""
        rows = await self._session.execute(
            select(IndexClose.trade_date)
            .where(IndexClose.trade_date >= start, IndexClose.trade_date <= end)
            .distinct()
        )
        return {day for (day,) in rows.all()}
