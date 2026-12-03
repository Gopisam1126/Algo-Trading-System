#!/usr/bin/env python
"""Write ``instruments.sector`` from the Nifty 500 constituent file (E07-S07).

    python scripts/sync_sectors.py
    python scripts/sync_sectors.py --file ind_nifty500list.csv

Reads NSE Indices' Nifty 500 constituent file - from niftyindices.com, or the
same file on nsearchives.nseindia.com when the publisher answers with a web
page - or a saved copy with ``--file``; parses it strictly; resolves it against
the instrument master's active symbols; and writes each constituent's sector:
NSE's own, one of the 22 in ``common/sectors.py``. A name that leaves the file
keeps its sector; one NSE reclassified changes and is named. A file that would
move more than 25 classified names at once is refused until the operator has
checked NSE's classification and passes ``--accept-reclassifications``. Run it
after the instrument sync, which never writes a sector. Re-running is safe: an
unchanged file writes nothing.

The database URL comes from ``--database-url`` or ``DATABASE_URL``, and must be
the services' login (``algotrader_svc``). A login that could rewrite the audit
trail - the owner that runs the migrations - is refused before anything is
fetched, as every service entrypoint refuses it (audit SEC-002).

Exit 0 when the sectors were written (or already were); 1 when the file, its
classification or the master was refused - nothing is written then, and the
stored sectors stand; 2 on a usage error or a login that could rewrite the
record.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import os
import sys
import urllib.parse
from pathlib import Path


async def _run(args: argparse.Namespace) -> int:
    from algotrader.common.calendar import IST
    from algotrader.common.db import engine as db_engine
    from algotrader.common.db.privilege import LeastPrivilegeError, require_least_privilege
    from algotrader.premarket.sectors import RepositorySectorStore, SectorSync
    from algotrader.premarket.universe import UniverseSourceError

    engine = db_engine.create_engine_from_url(args.database_url)
    try:
        try:
            async with engine.connect() as conn:
                await require_least_privilege(conn)
        except LeastPrivilegeError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
        sync = SectorSync(RepositorySectorStore(db_engine.create_session_factory(engine)))
        try:
            report = await sync.run(
                as_of=dt.datetime.now(IST).date(),
                raw=args.raw,
                source=str(args.file) if args.file is not None else "",
                accept_reclassifications=args.accept_reclassifications,
            )
        except UniverseSourceError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
    finally:
        await engine.dispose()
    print(report.render())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--file", type=Path, help="a saved copy of ind_nifty500list.csv, read instead"
    )
    parser.add_argument(
        "--accept-reclassifications",
        action="store_true",
        help="write a file that moves more than 25 classified names at once - only after "
        "checking NSE's classification says so",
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
    args.raw = None
    if args.file is not None:
        from algotrader.premarket.universe import MAX_FILE_BYTES

        try:
            with args.file.open("rb") as handle:
                # One byte over the bound, so the parser refuses a file that is
                # not a constituent file instead of this reading all of it.
                args.raw = handle.read(MAX_FILE_BYTES + 1)
        except OSError as exc:
            parser.error(f"cannot read --file: {type(exc).__name__}")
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
