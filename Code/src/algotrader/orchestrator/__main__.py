"""``python -m algotrader.orchestrator`` (orchestrator): not built yet (E23-S08).

The service is the scheduler of the trading day.

The command refuses with the reason and the story that builds it, and exits
:data:`~algotrader.common.entrypoint.EXIT_NOT_BUILT` - it never idles as a
container that looks up while doing nothing (audit ARC-001). It beats no
heartbeat, so the health gate refuses entries until it is built.
"""

from __future__ import annotations

from typing import Final

from algotrader.common.entrypoint import not_built

SERVICE: Final = "orchestrator"
REASON: Final = (
    "the scheduler of the trading day is E23-S09's: nothing starts the pre-market "
    "pipeline, the daily broker re-auth (E02-S02) or the evening degradation monitor "
    "(E12-S10)"
)


def main() -> None:
    not_built(SERVICE, REASON)


if __name__ == "__main__":
    main()
