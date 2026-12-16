"""``python -m algotrader.premarket`` (premarket-job): not built yet (E23-S08).

The service is the pre-market pipeline.

The command refuses with the reason and the story that builds it, and exits
:data:`~algotrader.common.entrypoint.EXIT_NOT_BUILT` - it never idles as a
container that looks up while doing nothing (audit ARC-001). It beats no
heartbeat, so the health gate refuses entries until it is built.
"""

from __future__ import annotations

from typing import Final

from algotrader.common.entrypoint import not_built

SERVICE: Final = "premarket-job"
REASON: Final = (
    "of the pre-market pipeline's stages only the 05:30 data sync (E11-S02) and the 06:30 "
    "universe (E11-S03) are built; the analysis, scoring and plan stages are E11-S04..S09's, "
    "so a run would lock no plan, and what starts it each morning is E23-S09"
)


def main() -> None:
    not_built(SERVICE, REASON)


if __name__ == "__main__":
    main()
