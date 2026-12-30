"""One call to Telegram's Bot API, and what can come back (E19-S01).

The token is part of every address this module asks for, so no error leaves it with
an address, a request or the HTTP library's own words: a :class:`TelegramError` holds
a kind and Telegram's description. ``httpx`` logs every address too, so it is kept
quiet from here as well as by ``configure_logging``, which a script may not call.

:class:`Method` is every call this system makes. ``setWebhook`` is not among them:
updates are asked for, never delivered, so nothing here listens (AC2, OQ-1).
"""

from __future__ import annotations

import asyncio
import re
from enum import StrEnum
from typing import Any, Final

import httpx

from algotrader.common.logging import quiet_noisy_libraries, redact_start
from algotrader.common.secrets import SecretString
from algotrader.common.text import one_safe_line

__all__ = ["API_BASE_URL", "Kind", "Method", "TelegramApi", "TelegramError", "check_token"]

#: Fixed: an address from the environment would be sent the token.
API_BASE_URL: Final = "https://api.telegram.org"
#: Seconds to open a connection; the call's own limit covers the rest.
CONNECT_SECONDS: Final = 5.0
#: How much of Telegram's description is kept.
_MAX_DESCRIPTION: Final = 200

_TOKEN = re.compile(r"[0-9]{6,20}:[A-Za-z0-9_-]{20,100}")


class Method(StrEnum):
    GET_ME = "getMe"
    GET_CHAT = "getChat"
    GET_UPDATES = "getUpdates"
    SEND_MESSAGE = "sendMessage"
    DELETE_WEBHOOK = "deleteWebhook"


class Kind(StrEnum):
    #: No answer. The request may have been carried out.
    UNREACHABLE = "unreachable"
    #: 429, or 5xx.
    BUSY = "busy"
    #: 409: someone else reads this bot's updates, or a webhook takes them.
    CONFLICT = "conflict"
    #: 401, or 404 for an address with no such bot in it.
    TOKEN_REFUSED = "token refused"  # noqa: S105 - a word for a log line
    #: Any other 4xx: this request will not be accepted however often it is sent.
    REFUSED = "refused"
    #: An answer that is not one of the Bot API's.
    UNREADABLE = "unreadable"


class TelegramError(Exception):
    def __init__(self, kind: Kind, description: str, *, retry_after: float = 0.0) -> None:
        super().__init__(f"{kind.value}: {description}")
        self.kind = kind
        self.description = description
        #: Seconds Telegram asked for, or 0.
        self.retry_after = retry_after


def check_token(token: SecretString) -> None:
    """Raise ``ValueError``, which does not quote it, unless it is shaped like one."""
    if not _TOKEN.fullmatch(token.reveal()):
        raise ValueError(f"{token.name} is not a bot token (digits, a colon, a long word)")


class TelegramApi:
    """``transport`` replaces the network in tests."""

    def __init__(self, token: SecretString, *, transport: Any = None) -> None:
        check_token(token)
        quiet_noisy_libraries()
        self._token = token
        self._http = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(None, connect=CONNECT_SECONDS),
            # A redirect, or a proxy or certificate file named by the environment,
            # would show the token to somebody else.
            follow_redirects=False,
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def call(self, method: Method, *, seconds: float, **params: Any) -> Any:
        """``method``'s result, or a :class:`TelegramError` within ``seconds``."""
        url = f"{API_BASE_URL}/bot{self._token.reveal()}/{method.value}"
        try:
            async with asyncio.timeout(seconds):
                response = await self._http.post(url, json=params)
        except Exception as exc:
            # The type and never the text, whatever it is: some quote the address.
            raise TelegramError(Kind.UNREACHABLE, type(exc).__name__) from None
        return _result(response)


def _result(response: httpx.Response) -> Any:
    try:
        body = response.json()
    except ValueError:
        body = None
    status = response.status_code
    if not isinstance(body, dict):
        kind = Kind.BUSY if status == 429 or status >= 500 else Kind.UNREADABLE
        raise TelegramError(kind, f"HTTP {status}, and not the Bot API's JSON")
    if status == 200 and body.get("ok") is True and "result" in body:
        return body["result"]
    said = one_safe_line(redact_start(str(body.get("description"))))[:_MAX_DESCRIPTION]
    parameters = body.get("parameters")
    wait = parameters.get("retry_after") if isinstance(parameters, dict) else None
    raise TelegramError(
        _kind(status),
        f"HTTP {status} {said}",
        retry_after=float(wait) if type(wait) is int and wait > 0 else 0.0,
    )


def _kind(status: int) -> Kind:
    if status == 409:
        return Kind.CONFLICT
    if status in (401, 404):
        return Kind.TOKEN_REFUSED
    if status == 429 or status >= 500:
        return Kind.BUSY
    return Kind.REFUSED if 400 <= status < 500 else Kind.UNREADABLE
