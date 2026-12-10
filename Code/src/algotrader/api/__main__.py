"""``python -m algotrader.api`` (api-server): not built yet (E23-S08).

The service is the dashboard API.

The command refuses with the reason and the story that builds it, and exits
:data:`~algotrader.common.entrypoint.EXIT_NOT_BUILT` - it never idles as a
container that looks up while doing nothing (audit ARC-001). It beats no
heartbeat, so the health gate refuses entries until it is built.
"""

from __future__ import annotations

from typing import Final

from algotrader.common.entrypoint import not_built

SERVICE: Final = "api-server"
REASON: Final = "the dashboard API and its login are E17-S01's; nothing serves port 8080 yet"


def main() -> None:
    not_built(SERVICE, REASON)


if __name__ == "__main__":
    main()
