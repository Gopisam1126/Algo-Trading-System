"""The dashboard's own files, read once at start and served from memory (AC6).

Everything a page loads comes from this origin. :data:`ASSETS` names each file; a
file dropped into ``static/`` and not named here is not served, because these are
public (the login page needs them) and a directory that serves whatever is in it
is one careless copy from publishing something that is not.

**htmx is vendored**, not fetched: no CDN, and the bytes that were reviewed are
the bytes that run. Version 2.0.11 (npm's ``latest``; 4.x is tagged ``next``),
Zero-Clause BSD, downloaded 24 Dec 2026:

* ``https://registry.npmjs.org/htmx.org/-/htmx.org-2.0.11.tgz``, whose SHA-512
  matched the registry's ``dist.integrity``; the file is its
  ``package/dist/htmx.min.js``;
* the GitHub release ``v2.0.11``'s ``htmx.min.js`` and the same file at the tag
  ``v2.0.11`` are byte for byte the same.

:data:`HTMX_SHA256` is that file's digest, and a different file refuses to load.

**htmx under this CSP** (``templates/base.html``, ``htmx-config``). It would add an
inline ``<style>`` for its request indicator (``includeIndicatorStyles``) and turn
some attributes into code with ``Function()`` (``allowEval``); both are off, as the
policy would block them anyway. It may not run ``<script>`` from a response
(``allowScriptTags``) nor call another origin (``selfRequestsOnly``), and it keeps no
copy of a page in the browser's storage (``historyCacheSize``): a page will hold
positions and P&L, and that copy would outlive the session.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

__all__ = ["ASSETS", "HTMX_SHA256", "HTMX_VERSION", "Asset", "AssetError", "load_assets"]

HTMX_VERSION: Final = "2.0.11"
HTMX_SHA256: Final = "d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717"

STATIC: Final = Path(__file__).parent / "static"

ASSETS: Final[Mapping[str, str]] = {
    "htmx.min.js": "text/javascript; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
}


class AssetError(RuntimeError):
    """A file the pages need is missing or is not the one that was reviewed."""


@dataclass(frozen=True)
class Asset:
    body: bytes
    media_type: str


def load_assets(static: Path = STATIC) -> dict[str, Asset]:
    loaded: dict[str, Asset] = {}
    for name, media_type in ASSETS.items():
        try:
            body = (static / name).read_bytes()
        except OSError as exc:
            raise AssetError(f"cannot read static/{name} ({type(exc).__name__})") from None
        loaded[name] = Asset(body, media_type)
    if hashlib.sha256(loaded["htmx.min.js"].body).hexdigest() != HTMX_SHA256:
        raise AssetError(f"static/htmx.min.js is not htmx {HTMX_VERSION} as it was vendored")
    return loaded
