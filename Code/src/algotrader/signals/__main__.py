"""``python -m algotrader.signals`` (signal-engine): not built yet (E23-S08).

The service is the strategy loop.

The command refuses with the reason and the story that builds it, and exits
:data:`~algotrader.common.entrypoint.EXIT_NOT_BUILT` - it never idles as a
container that looks up while doing nothing (audit ARC-001). It beats no
heartbeat, so the health gate refuses entries until it is built.
"""

from __future__ import annotations

from typing import Final

from algotrader.common.entrypoint import not_built

SERVICE: Final = "signal-engine"
REASON: Final = (
    "the strategy loop's process is E23-S10's: it reads the locked plan from the "
    "database, which tests/security/test_signal_isolation.py keeps out of signals/, and "
    "its LIVE and PAPER routes end at the AI review (E13-S03); nothing reaches "
    "stream:signals yet"
)


def main() -> None:
    not_built(SERVICE, REASON)


if __name__ == "__main__":
    main()
