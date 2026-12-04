#!/usr/bin/env python
"""Store NSE's index values per session from its daily all-indices file (E06-S07).

    python scripts/sync_index_closes.py --date 2026-12-02
    python scripts/sync_index_closes.py --start 2026-01-01 --end 2026-12-02
    python scripts/sync_index_closes.py --start 2026-01-01 --end 2026-12-02 --offline

Every trading day in the range (the holiday calendar decides which; NSE's
Budget and Muhurat Sunday files are not sessions here) is read from the
archive if it is there, otherwise fetched from NSE's archive
(``content/indices/ind_close_all_<DDMMYYYY>.csv``) at most once a second,
parsed strictly, archived, and stored in ``index_close``. A session with no
file is MISSING, never a holiday. Re-running is safe; ``--offline`` reads only
the archive.

The database URL comes from ``--database-url`` or ``DATABASE_URL``, and must be
the services' login (``algotrader_svc``). A login that could rewrite the audit
trail - the owner that runs the migrations - is refused before anything is
fetched (audit SEC-002).

Exit 0 when every session was stored; 1 when any was missing or refused (each
is named); 2 on a usage error, a login that could rewrite the record, or a
year the holiday list does not cover.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import os
import sys
import urllib.parse
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
DEFAULT_ARCHIVE = CODE / "data" / "archive" / "indices"


def _date(text: str) -> dt.date:
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a YYYY-MM-DD date") from None


async def _run(args: argparse.Namespace) -> int:
    from algotrader.common.calendar import (
        HolidayDataError,
        MarketCalendar,
        load_holidays_with_status,
    )
    from algotrader.common.db import engine as db_engine
    from algotrader.common.db.privilege import LeastPrivilegeError, require_least_privilege
    from algotrader.premarket.bhavcopy import DayOutcome
    from algotrader.premarket.index_closes import (
        IndexCloseArchive,
        IndexCloseLoader,
        IndexDayResult,
        RepositoryIndexStore,
    )

    status = load_holidays_with_status(str(CODE / "config" / "nse_holidays.yaml"))
    calendar = MarketCalendar(status.dates, covers_years=status.covers_years)
    engine = db_engine.create_engine_from_url(args.database_url)
    try:
        try:
            async with engine.connect() as conn:
                await require_least_privilege(conn)
        except LeastPrivilegeError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
        loader = IndexCloseLoader(
            calendar=calendar,
            archive=IndexCloseArchive(args.archive),
            store=RepositoryIndexStore(db_engine.create_session_factory(engine)),
            offline=args.offline,
        )

        def show(r: IndexDayResult) -> None:
            line = f"  {r.day}  {r.outcome.value:<17} {r.source or '-':<8} stored={r.stored}"
            print(line + (f"  {r.detail}" if r.detail else ""), flush=True)

        try:
            report = await loader.backfill(args.start, args.end, progress=show)
        except HolidayDataError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
    finally:
        await engine.dispose()
    stored = len(report.of(DayOutcome.STORED))
    missing = len(report.of(DayOutcome.MISSING))
    refused = len(report.of(DayOutcome.REFUSED))
    print(
        f"\nIndex files {args.start}..{args.end}: {len(report.results)} session(s): "
        f"{stored} stored, {missing} missing, {refused} refused; {report.stored} value(s) written"
    )
    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--date", type=_date, help="one session (= --start D --end D)")
    parser.add_argument("--start", type=_date)
    parser.add_argument("--end", type=_date)
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--offline", action="store_true", help="read the archive only")
    parser.add_argument(
        "--database-url",
        default=None,
        help="a URL WITHOUT a password (use DATABASE_URL for one that carries it)",
    )
    args = parser.parse_args(argv)
    if args.database_url is not None and urllib.parse.urlsplit(args.database_url).password:
        # A command line is readable by every process on the host and lands in
        # shell history (QA-SEC-43, as for the bhavcopy backfill).
        parser.error(
            "--database-url carries a password; set DATABASE_URL instead - a command "
            "line is visible to every process on this host"
        )
    if args.date is not None:
        if args.start is not None or args.end is not None:
            parser.error("--date is one day; give it alone, or --start and --end")
        args.start = args.end = args.date
    elif args.start is None or args.end is None:
        parser.error("give --date, or both --start and --end")
    if args.end < args.start:
        parser.error(f"--end {args.end} is before --start {args.start}")
    if args.database_url is None:
        args.database_url = os.environ.get("DATABASE_URL", "")
    if not args.database_url:
        parser.error("no database: pass --database-url or set DATABASE_URL")
    from algotrader.common.db.eventloop import configure_event_loop_policy

    # Before the loop exists: on Windows asyncio.run builds a ProactorEventLoop,
    # which async psycopg refuses at the first query (SIT-011).
    configure_event_loop_policy()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
