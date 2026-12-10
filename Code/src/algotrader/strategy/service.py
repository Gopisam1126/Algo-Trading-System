"""``python -m algotrader.strategy.service`` (strategy-svc): not built yet (E23-S08).

The service is the strategy validation service.

The command refuses with the reason and the story that builds it, and exits
:data:`~algotrader.common.entrypoint.EXIT_NOT_BUILT` - it never idles as a
container that looks up while doing nothing (audit ARC-001). It beats no
heartbeat, so the health gate refuses entries until it is built.
"""

from __future__ import annotations

from typing import Final

from algotrader.common.entrypoint import not_built

SERVICE: Final = "strategy-svc"
REASON: Final = (
    "the validation gauntlet it runs is E12-S05..S08's; strategies are registered and "
    "moved through their lifecycle by the registry and the lifecycle machine meanwhile"
)


def main() -> None:
    not_built(SERVICE, REASON)


if __name__ == "__main__":
    main()
