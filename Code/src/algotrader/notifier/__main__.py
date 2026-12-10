"""``python -m algotrader.notifier`` (notifier): not built yet (E23-S08).

The service is the Telegram notifier.

The command refuses with the reason and the story that builds it, and exits
:data:`~algotrader.common.entrypoint.EXIT_NOT_BUILT` - it never idles as a
container that looks up while doing nothing (audit ARC-001). It beats no
heartbeat, so the health gate refuses entries until it is built.
"""

from __future__ import annotations

from typing import Final

from algotrader.common.entrypoint import not_built

SERVICE: Final = "notifier"
REASON: Final = "the Telegram bot is E19-S01's; no alert, briefing or approval request is sent yet"


def main() -> None:
    not_built(SERVICE, REASON)


if __name__ == "__main__":
    main()
