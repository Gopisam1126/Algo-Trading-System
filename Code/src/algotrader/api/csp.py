"""The Content Security Policy, and the reports a browser sends about it (AC5, AC6).

**The policy** starts from nothing (``default-src 'none'``) and allows this origin's
own files. No ``'unsafe-inline'``, no ``'unsafe-eval'``, no other host: an inline
script, a style attribute, a CDN or a frame around the page is blocked by the
browser, and the browser reports it to ``/csp-report``.

``report-uri`` is the older of the two ways to ask for reports, and the only one
every current browser sends at once. **What would make it wrong:** a browser
dropping it. Violations would then still be blocked and no longer logged.

**A report is a stranger's text.** The endpoint is public - a browser sends
reports without the page's CSRF token, and the login page itself can be the one
violated - so anything can be posted to it. :func:`describe` keeps five named
fields, drops every query string (a blocked URL can carry a token), and redacts,
escapes and then cuts each. The lines are budgeted (``common/logbudget.py``).
"""

from __future__ import annotations

import json
import re
from typing import Any, Final

from algotrader.common.logging import redact
from algotrader.common.text import one_safe_line

__all__ = ["POLICY", "REPORT_PATH", "describe"]

REPORT_PATH: Final = "/csp-report"

POLICY: Final = "; ".join(
    (
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self'",
        "connect-src 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        f"report-uri {REPORT_PATH}",
    )
)

_SHOWN: Final = 120


def _shown(value: Any) -> str:
    if not isinstance(value, str | int) or isinstance(value, bool):
        return "?"
    # Redacted whole and cut last: a credential cut in half no longer matches
    # the pattern that would hide it (E20-S05's lesson).
    text = redact(str(value))
    return one_safe_line(re.split(r"[?#]", text, maxsplit=1)[0])[:_SHOWN] or "?"


def describe(body: bytes) -> str:
    """One safe line about a report, whatever was posted."""
    try:
        document = json.loads(body)
        report = document["csp-report"]
        found = [
            report.get("effective-directive") or report.get("violated-directive"),
            report.get("blocked-uri"),
            report.get("document-uri"),
            report.get("source-file"),
            report.get("line-number"),
        ]
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return "an unreadable report"
    directive, blocked, page, source, line = (_shown(v) for v in found)
    return f"{directive} blocked {blocked} on {page} (from {source}, line {line})"
