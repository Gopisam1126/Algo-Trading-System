#!/usr/bin/env python
"""Check the stored daily bars against the calendar, NSE's bhavcopy and its bands (E03-S04).

    python scripts/validate_bars.py --start 2026-01-01 --end 2026-11-25
    python scripts/validate_bars.py --date 2026-11-25

Reads, and writes nothing. For every trading day in the range
(``premarket/bar_quality.py``): every session the calendar lists has ``1d``
bars, each at its session's 09:15 IST open; the bars equal what a re-sync from
the archived bhavcopy would store now; the database's guarantees are in force;
no real bar has zero volume; and the adjusted series moves no further than
NSE's band allows unless a recorded corporate action explains it. The bhavcopy
backfill runs the same check over the range it synced.

The database URL comes from ``--database-url`` or ``DATABASE_URL`` and must be
the services' login (``algotrader_svc``): a login that could rewrite the
record is refused, as at every entrypoint (audit SEC-002).

Exit 0 when nothing is an error - warnings (a level shift no recorded action
explains, a session with no archived file) are reported, not failed; 1 when
anything is; 2 on a usage error, a refused login, or a year the holiday list
does not cover.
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
DEFAULT_ARCHIVE = CODE / "data" / "archive" / "bhavcopy"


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
    from algotrader.premarket.bar_quality import BarQualityValidator, RepositoryQualityStore
    from algotrader.premarket.bhavcopy import BhavcopyArchive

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
        validator = BarQualityValidator(
            calendar=calendar,
            store=RepositoryQualityStore(db_engine.create_session_factory(engine)),
            archive=BhavcopyArchive(args.archive),
        )
        try:
            report = await validator.validate(args.start, args.end)
        except HolidayDataError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
    finally:
        await engine.dispose()
    print(report.render(limit=args.examples))
    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--date", type=_date, help="one session (= --start D --end D)")
    parser.add_argument("--start", type=_date)
    parser.add_argument("--end", type=_date)
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument(
        "--examples", type=int, default=10, help="how many of each kind of finding to show"
    )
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
    if args.examples < 1:
        parser.error("--examples must be at least 1")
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
