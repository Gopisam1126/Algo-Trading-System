#!/usr/bin/env python
"""Apply the hard filters to the day's base universe and store each verdict (E07-S02).

    python scripts/filter_universe.py --date 2026-12-11
    python scripts/filter_universe.py --date 2026-12-11 --file ind_nifty200list.csv
    python scripts/filter_universe.py --date 2026-12-11 --why RELIANCE

Builds the configured base universe (``universe.base``: the index's
constituent file from niftyindices.com or NSE's archive, a saved copy with
``--file``, or ``custom_symbols``), resolves it against the instrument master,
and applies every ``universe.hard_filters`` filter for trade date T: the day's
status row (T2T, ASM/GSM, F&O ban, earnings, price band, market cap - each
written by its own sync, which must have run for T) and the adjusted daily
bars of the 20 sessions before T (price, volume, range - the bhavcopy
backfill must have run through the previous session). The spread is judged
at the pre-open from a live quote and is reported PENDING. Prints how many
survive each filter, in turn, and every stock excluded with every filter it
failed; stores each verdict in ``universe_filter``, replacing T's. ``--why
SYMBOL`` reads one stored verdict and changes nothing.

A filter switched off in configuration is reported DISABLED. A fact a source
has not reported excludes the stock, and its reason says which fact.

The database URL comes from ``--database-url`` or ``DATABASE_URL``, and must be
the services' login (``algotrader_svc``). A login that could rewrite the audit
trail - the owner that runs the migrations - is refused before anything is
read, as every service entrypoint refuses it (audit SEC-002).

Exit 0 when the verdicts were stored; 1 when the day was refused (nothing is
written then) or the survivors are implausibly few (written, and ALERT
printed), or ``--why`` found no verdict; 2 on a usage error, a configuration
that does not load, or a login that could rewrite the record.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import os
import sys
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from algotrader.common.config import AppConfig

CODE = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = CODE / "config" / "system.yaml"


def _date(text: str) -> dt.date:
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a YYYY-MM-DD date") from None


async def _why(factory: object, symbol: str, trade_date: dt.date) -> int:
    from algotrader.common.calendar import IST
    from algotrader.common.db.engine import read_only
    from algotrader.common.db.repositories import InstrumentRepository, UniverseFilterRepository
    from algotrader.common.text import one_safe_line

    async with read_only(factory) as db:
        instruments = InstrumentRepository(db)
        await instruments.refresh_cache()
        if symbol not in await instruments.active_symbols():
            print(f"{one_safe_line(symbol[:40])}: not an active symbol in the master")
            return 1
        row = await UniverseFilterRepository(db, instruments).why(symbol, trade_date)
    if row is None:
        print(
            f"{symbol} {trade_date.isoformat()}: no verdict - not in that day's base universe, "
            f"or the filters did not run"
        )
        return 1
    state = "EXCLUDED" if row["excluded_by"] else ("PENDING" if row["pending"] else "ELIGIBLE")
    # IST at the display boundary: the database hands back UTC, and an
    # operator reads an unlabelled 10:32 as the morning (found by the SIT).
    decided = f"{row['decided_at'].astimezone(IST):%Y-%m-%d %H:%M} IST"
    print(f"{symbol} {trade_date.isoformat()}: {state} (decided {decided})")
    for name, reason in zip(row["excluded_by"], row["reasons"], strict=True):
        print(f"  {name}: {reason}")
    for name in row["pending"]:
        print(f"  {name}: pending until the pre-open")
    return 0


async def _run(args: argparse.Namespace, config: AppConfig) -> int:
    from algotrader.common.calendar import (
        HolidayDataError,
        MarketCalendar,
        load_holidays_with_status,
    )
    from algotrader.common.db import engine as db_engine
    from algotrader.common.db.privilege import LeastPrivilegeError, require_least_privilege
    from algotrader.common.db.repositories import InstrumentRepository
    from algotrader.common.weekly import StoreGapError
    from algotrader.premarket.hard_filters import HardFilterError, HardFilterReader, store_report
    from algotrader.premarket.universe import (
        UniverseSourceError,
        build_base_universe,
        load_base_universe,
        parse_constituents,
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
        factory = db_engine.create_session_factory(engine)
        if args.why is not None:
            return await _why(factory, args.why, args.date)
        async with db_engine.read_only(factory) as db:
            master = await InstrumentRepository(db).active_symbols()
        try:
            if args.raw is not None:
                base = config.universe.base
                if base not in ("nifty50", "nifty100", "nifty200", "nifty500"):
                    print(
                        f"refused: --file is an index file and the base is {base}", file=sys.stderr
                    )
                    return 2
                universe = build_base_universe(
                    base=base,
                    as_of=args.date,
                    master=master,
                    constituents=parse_constituents(args.raw, base=base),
                )
            else:
                universe = await asyncio.to_thread(
                    load_base_universe, config.universe, as_of=args.date, master=master
                )
            reader = HardFilterReader(factory, calendar, config.universe.hard_filters)
            report = await reader.read(universe.symbols, trade_date=args.date)
        except (UniverseSourceError, HardFilterError, StoreGapError, HolidayDataError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        written = await store_report(factory, report)
    finally:
        await engine.dispose()
    print(
        f"base universe {universe.base}: {len(universe)} symbols"
        + (f", {len(universe.unresolved)} not in the master" if universe.unresolved else "")
    )
    print(report.render())
    for symbol, verdict in report.verdicts.items():
        if verdict.excluded:
            reasons = "; ".join(f"{e.filter}: {e.detail}" for e in verdict.excluded)
            print(f"  EXCLUDED {symbol}: {reasons}")
    print(f"{written} verdict(s) stored for {args.date.isoformat()}")
    return 1 if report.implausibly_small else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--date", type=_date, required=True, help="the trade date T")
    parser.add_argument(
        "--file", type=Path, help="a saved copy of the base index's constituent file"
    )
    parser.add_argument("--why", metavar="SYMBOL", help="show one stored verdict and stop")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="system.yaml (default: ALGOTRADER_CONFIG, else config/system.yaml)",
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
    if args.why is not None and args.file is not None:
        parser.error("--why reads a stored verdict; --file has nothing to do with it")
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

    from pydantic import ValidationError

    from algotrader.common.config import load_config
    from algotrader.common.logging import redact
    from algotrader.common.text import one_safe_line

    path = args.config or Path(os.environ.get("ALGOTRADER_CONFIG") or DEFAULT_CONFIG)
    try:
        config = load_config(path)
    except (OSError, ValidationError, ValueError) as exc:
        print(
            f"refused: the configuration did not load: {one_safe_line(redact(str(exc)))}",
            file=sys.stderr,
        )
        return 2

    from algotrader.common.db.eventloop import configure_event_loop_policy

    # Before the loop exists: on Windows asyncio.run builds a ProactorEventLoop,
    # which async psycopg refuses at the first query (SIT-011).
    configure_event_loop_policy()
    return asyncio.run(_run(args, config))


if __name__ == "__main__":
    sys.exit(main())
