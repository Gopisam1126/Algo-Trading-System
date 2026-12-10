"""``python -m algotrader.ingest`` (market-ingest): not built yet (E23-S08).

The service is the market feed.

The command refuses with the reason and the story that builds it, and exits
:data:`~algotrader.common.entrypoint.EXIT_NOT_BUILT` - it never idles as a
container that looks up while doing nothing (audit ARC-001). It beats no
heartbeat, so the health gate refuses entries until it is built.
"""

from __future__ import annotations

from typing import Final

from algotrader.common.entrypoint import not_built

SERVICE: Final = "market-ingest"
REASON: Final = (
    "the feed's process is E23-S10's, and it needs the day's broker token, which only "
    "the process that logged in holds (E02-S01): no tick reaches stream:ticks yet"
)


def main() -> None:
    not_built(SERVICE, REASON)


if __name__ == "__main__":
    main()
