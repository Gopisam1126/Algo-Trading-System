#!/usr/bin/env python
"""Record a trade date's corporate actions, earnings flags and market caps
from NSE's PR file (E04-S06, E04-S12).

    python scripts/sync_corporate_events.py --date 2026-12-11
    python scripts/sync_corporate_events.py --start 2026-01-02 --end 2026-12-11
    python scripts/sync_corporate_events.py --date 2026-12-11 --offline

NSE writes ``PR<DDMMYY>.zip`` the evening of every session it holds - the
Budget Sunday and Muhurat too. For each trade date T (the holiday calendar
decides which days are traded):

* **Corporate actions** come from the EVE file - the last one NSE wrote before
  T opened. Every split, bonus, consolidation and dividend of an active
  instrument whose ex-date is T or earlier is written to ``corporate_action``,
  and the adjustment factors of every symbol touched are recomputed in the
  same transaction. Nothing is written before its ex-date's eve: the history
  would change basis while the market still trades on the old one. A rights
  issue, demerger, merger, capital reduction, a bonus of preference shares,
  an action with no ex-date or a purpose that cannot be read is PRINTED, never
  written - a factor for it has to come from a person.
* **``has_earnings_today``** comes from every file NSE wrote in the 70 days
  before T, closed days included (a 404 on a closed day is recorded as an
  absence once that day is over). A stock is flagged when a board meeting
  about results falls within ``universe.hard_filters.earnings_sessions_before``
  sessions before T or ``earnings_sessions_after`` after; the flag is written
  for EVERY active instrument, and only from a complete window - otherwise it
  stays unknown, and unknown is refused at entry.
* **``market_cap_rs``** (rupees) comes from the eve file's ``mcap`` member:
  NSE's own figure for every active instrument it prices, checked against
  NSE's totals. One it does not price stays unknown. A bad or missing ``mcap``
  refuses the market caps alone, never the actions or the earnings flags.

Files are read from the archive if there, otherwise from NSE at most once a
second, checked (written that evening, before T opened; whole; strictly
parsed) and archived. Re-running is safe: the same files write the same rows,
and ``--offline`` never touches the network.

The database URL comes from ``--database-url`` or ``DATABASE_URL``, and must be
the services' login (``algotrader_svc``). A login that could rewrite the audit
trail is refused before anything is fetched (audit SEC-002).

Exit 0 when every session's actions, flags and market caps were written; 1
when any part was missing or refused (each is named); 2 on a usage error, a configuration
that does not load, a login that could rewrite the record, or a date whose eve
is in a year the holiday list does not cover.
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
    from algotrader.premarket.corporate_events import EarningsWindow

CODE = Path(__file__).resolve().parents[1]
DEFAULT_ARCHIVE = CODE / "data" / "archive" / "pr"
DEFAULT_CONFIG = CODE / "config" / "system.yaml"


def _date(text: str) -> dt.date:
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a YYYY-MM-DD date") from None


async def _run(args: argparse.Namespace, window: EarningsWindow) -> int:
    from algotrader.common.calendar import (
        HolidayDataError,
        MarketCalendar,
        load_holidays_with_status,
    )
    from algotrader.common.db import engine as db_engine
    from algotrader.common.db.privilege import LeastPrivilegeError, require_least_privilege
    from algotrader.premarket.corporate_events import (
        CorporateEventsResult,
        CorporateEventSync,
        PrArchive,
        RepositoryEventStore,
    )
    from algotrader.premarket.surveillance import SyncOutcome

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
        sync = CorporateEventSync(
            calendar=calendar,
            archive=PrArchive(args.archive),
            store=RepositoryEventStore(factory),
            window=window,
            offline=args.offline,
        )

        def show(r: CorporateEventsResult) -> None:
            line = (
                f"  {r.trade_date}  actions={r.actions.value:<17} earnings={r.earnings.value:<17} "
                f"market_cap={r.market_cap.value:<17} "
                f"eve={r.eve or '-'} recorded={r.recorded} not_recorded={len(r.unrecorded)} "
                f"written={r.written} flagged={r.flagged} capped={r.capped} "
                f"files={r.files_read} fetched={r.fetched}"
            )
            if r.detail:
                line += f"  {r.detail}"
            print(line, flush=True)
            if r.market_cap_detail and r.market_cap_detail != r.detail:
                print(f"      MARKET CAP: {r.market_cap_detail}", flush=True)
            for unrecorded in r.unrecorded:
                print(f"      NOT RECORDED: {unrecorded}", flush=True)

        try:
            report = await sync.backfill(args.start, args.end, progress=show)
        except HolidayDataError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
    finally:
        await engine.dispose()

    def count(part: str, outcome: SyncOutcome) -> int:
        return sum(getattr(r, part) is outcome for r in report.results)

    print(
        f"\n{len(report.results)} session(s). actions: "
        f"{count('actions', SyncOutcome.STORED)} stored, "
        f"{count('actions', SyncOutcome.MISSING)} missing, "
        f"{count('actions', SyncOutcome.REFUSED)} refused; earnings: "
        f"{count('earnings', SyncOutcome.STORED)} stored, "
        f"{count('earnings', SyncOutcome.MISSING)} missing, "
        f"{count('earnings', SyncOutcome.REFUSED)} refused; market cap: "
        f"{count('market_cap', SyncOutcome.STORED)} stored, "
        f"{count('market_cap', SyncOutcome.MISSING)} missing, "
        f"{count('market_cap', SyncOutcome.REFUSED)} refused; "
        f"{sum(r.recorded for r in report.results)} action row(s), "
        f"{sum(r.written for r in report.results)} earnings flag(s) and "
        f"{sum(r.capped for r in report.results)} market cap(s) written; "
        f"{sum(len(r.unrecorded) for r in report.results)} action(s) not recorded"
    )
    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--date", type=_date, help="one trade date (= --start D --end D)")
    parser.add_argument("--start", type=_date)
    parser.add_argument("--end", type=_date)
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--offline", action="store_true", help="read the archive only")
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

    from pydantic import ValidationError

    from algotrader.common.config import load_config
    from algotrader.common.logging import redact
    from algotrader.common.text import one_safe_line
    from algotrader.premarket.corporate_events import EarningsWindow

    path = args.config or Path(os.environ.get("ALGOTRADER_CONFIG") or DEFAULT_CONFIG)
    try:
        window = EarningsWindow.from_config(load_config(path).universe.hard_filters)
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
    return asyncio.run(_run(args, window))


if __name__ == "__main__":
    sys.exit(main())
