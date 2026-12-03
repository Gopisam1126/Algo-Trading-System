"""NSE's sector vocabulary: what ``instruments.sector`` may hold (E07-S07).

The sector exposure cap (risk check 9) sums notional by this label, so the
label's vocabulary is part of the cap. Two spellings of one sector split it in
two and the cap reaches half as far - silently, because a cap that binds later
looks like one that is working. A sector name outside this list therefore
cannot be stored: ``InstrumentRepository.set_sectors`` refuses it.

## Which level, and why

NSE Indices classifies every company on four levels: macro-economic sector,
sector, industry and basic industry (12 / 22 / 58 / 200 in the structure that
took effect on 31 Mar 2022, "NSE Indices Industry Classification Structure,
March 2022", read 2 Dec 2026; NSE's classification page counts 12 / 22 / 59 /
197 today - the industries moved, the 22 sectors did not). The ``Industry``
column of NSE Indices' constituent files holds the SECTOR level: the Nifty 500
file of 22 Nov 2026 names 20 distinct values, every one of them one of the 22.

The sector level is used as the files state it.

* The industry and basic-industry levels are in no constituent file - only on
  NSE's per-symbol quote pages. And a finer label makes a cap LOOSER: a public
  and a private sector bank are different industries and the same rate
  decision. A coarser bucket binds sooner, which is the conservative side.
* The macro-economic level is coarser still: it puts chemicals, cement and
  steel in one "Commodities" bucket, which do not move as one.

## Spelling

The files drop the commas NSE's structure document uses ("Oil Gas &
Consumable Fuels" for "Oil, Gas & Consumable Fuels"); the vocabulary is the
files' spelling, and :func:`canonical_sector` maps either to it.

**What would make this wrong.** NSE's annual review renaming or adding a
sector: the sector sync then refuses the file and names the value, the stored
sectors stay as they were, and this list is updated after checking NSE's
classification page - a code change, as every hard bound here is.
"""

from __future__ import annotations

import re
from typing import Final

#: NSE's 22 sectors, spelled as NSE Indices' constituent files spell them.
NSE_SECTORS: Final[frozenset[str]] = frozenset(
    {
        "Automobile and Auto Components",
        "Capital Goods",
        "Chemicals",
        "Construction",
        "Construction Materials",
        "Consumer Durables",
        "Consumer Services",
        "Diversified",
        "Fast Moving Consumer Goods",
        "Financial Services",
        "Forest Materials",
        "Healthcare",
        "Information Technology",
        "Media Entertainment & Publication",
        "Metals & Mining",
        "Oil Gas & Consumable Fuels",
        "Power",
        "Realty",
        "Services",
        "Telecommunication",
        "Textiles",
        "Utilities",
    }
)

_NOISE = re.compile(r"[\s,]+")


def _key(text: str) -> str:
    return _NOISE.sub(" ", text).strip().casefold()


_BY_KEY: Final[dict[str, str]] = {_key(name): name for name in NSE_SECTORS}


def canonical_sector(text: str) -> str | None:
    """The vocabulary's spelling of ``text``, or ``None`` when it is not one of
    NSE's sectors. Commas, runs of whitespace and case do not distinguish."""
    return _BY_KEY.get(_key(text))
