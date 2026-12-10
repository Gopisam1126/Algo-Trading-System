"""``python -m algotrader.macro`` (macro-svc): not built yet (E23-S08).

The service is the market context.

The command refuses with the reason and the story that builds it, and exits
:data:`~algotrader.common.entrypoint.EXIT_NOT_BUILT` - it never idles as a
container that looks up while doing nothing (audit ARC-001). It beats no
heartbeat, so the health gate refuses entries until it is built.
"""

from __future__ import annotations

from typing import Final

from algotrader.common.entrypoint import not_built

SERVICE: Final = "macro-svc"
REASON: Final = (
    "the market context is E09-S07's and the news it reads is E08's; no regime is "
    "published, so no strategy fires"
)


def main() -> None:
    not_built(SERVICE, REASON)


if __name__ == "__main__":
    main()
