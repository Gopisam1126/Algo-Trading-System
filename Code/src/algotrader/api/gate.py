"""The gate every request passes, wrapped around the whole application (E17-S01).

**Deny by default.** The gate sits outside FastAPI, so it runs before any route is
looked up. A request goes through in one of two ways: its exact method and path
are in :data:`PUBLIC`, or it carries a live session. A route added next month by
someone who never read this is protected, because not being listed is what
protects it. The alternative, a dependency on each route or router, protects the
routes somebody remembered. ``tests/security/test_dashboard_gate.py`` walks the
application's own route table and tries every one without a session.

**Public, and why each must be:**

==========================  ====================================================
``GET /login``              there is no session yet to ask for
``POST /login/totp``        signs in
``POST /login/passkey/...``  signs in: ask for a challenge, answer it
``GET /static/<name>``      the login page's own script and style, each named in
                            ``assets.py``; they hold no data
``POST /csp-report``        a browser reports a violation without the page's CSRF
                            token, and the login page can be the one violated
==========================  ====================================================

**In order,** each refusing before the next is asked: a sender on this host or a
private network; HTTPS; a ``Host`` header that is this dashboard's (a DNS name
pointed at the VPN address is another site); one ``Cookie`` header at most, or the
gate and a route could read two different sessions; a session, unless public; for
anything but GET and HEAD, an ``Origin`` that is ours if one is sent and a CSRF
token that belongs to this session (or, before signing in, to this browser); a
whole body, of bounded size, in bounded time - the first part of ``qty=100`` is
``qty=10``, so what a client left half sent is refused. Only :data:`CSRF_EXEMPT`
skips the token: a CSP report changes nothing.

**The sender** is asked because of the one mistake the container cannot see
(``listeners.py``): a published address that is not WireGuard's but the network
card's, which a cloud maps to the public one. A stranger then arrives from a
public address. They find an open port, and nothing behind it.

**Four of these are logged** (:data:`_REFUSALS`), because each is what an attack, or
that mistake, looks like from here. A line has the sender's address and nothing the
sender chose, and each kind has a bound of its own (``common/logbudget.py``).

**The token travels in a header**, never in the form. A page of another origin
cannot set ``X-CSRF-Token`` without asking first, and htmx sends it with every
request (``templates/base.html``).

**When the session cannot be looked up** - the database is down, slow or not
migrated - the answer is 503 and no page. Unknown is not signed in.

**Every response** leaves with the headers in :func:`_headers`, over whatever the
route set, errors included: a route cannot loosen the policy, or forget it. What
is not HTTP never gets here, and uvicorn's answer to it has them from
``connections.py``.

**What would make this wrong.** Mounting this application under a prefix: the gate
compares the path the server received, and the router would then see another.
Anything streaming a request body (an upload) meets :data:`MAX_BODY_BYTES`.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import Awaitable, Callable, Mapping
from ipaddress import AddressValueError, IPv4Address
from typing import Final

from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect, cookie_parser
from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from algotrader.api.assets import ASSETS
from algotrader.api.csp import POLICY, REPORT_PATH
from algotrader.api.keyring import Keyring
from algotrader.api.login import Session
from algotrader.api.settings import is_private
from algotrader.common.logbudget import LogBudget

__all__ = [
    "CSRF_EXEMPT",
    "CSRF_HEADER",
    "LOGIN_COOKIE",
    "LOGIN_PATH",
    "MAX_BODY_BYTES",
    "PUBLIC",
    "SESSION_COOKIE",
    "Gate",
]

log = logging.getLogger(__name__)

#: ``__Host-``: the browser itself refuses such a cookie unless it is Secure,
#: has no Domain and covers the whole path - so no other host can plant one.
SESSION_COOKIE: Final = "__Host-session"
#: Ties the login page's CSRF token to one browser. It signs nobody in.
LOGIN_COOKIE: Final = "__Host-login"
CSRF_HEADER: Final = "x-csrf-token"
LOGIN_PATH: Final = "/login"

PUBLIC: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("GET", LOGIN_PATH),
        ("POST", "/login/totp"),
        ("POST", "/login/passkey/options"),
        ("POST", "/login/passkey"),
        ("POST", REPORT_PATH),
        *(("GET", f"/static/{name}") for name in ASSETS),
    }
)
CSRF_EXEMPT: Final[frozenset[tuple[str, str]]] = frozenset({("POST", REPORT_PATH)})

_READS: Final = frozenset({"GET", "HEAD"})
#: A passkey registration is about 1 KB; the largest form here is a code.
MAX_BODY_BYTES: Final = 32 * 1024
_BODY_SECONDS: Final = 10.0

#: What is worth a line in the log, and at which level.
_REFUSALS: Final[Mapping[str, tuple[int, str]]] = {
    "sender": (
        logging.ERROR,
        "not on a private network: the port may be published on the wrong network card",
    ),
    "host": (logging.WARNING, "for another host name"),
    "origin": (logging.WARNING, "from another site's page"),
    "token": (logging.WARNING, "without this page's token"),
}

_FindSession = Callable[[str | None], Awaitable[Session | None]]


def _headers() -> list[tuple[bytes, bytes]]:
    named: Mapping[str, str] = {
        "content-security-policy": POLICY,
        # Nothing here may be kept: a page holds a CSRF token now and
        # positions later.
        "cache-control": "no-store",
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
        # Not no-referrer: under it a browser sends "Origin: null" with a POST,
        # and the origin check below would refuse the owner's own request.
        "referrer-policy": "same-origin",
        "cross-origin-opener-policy": "same-origin",
        "cross-origin-resource-policy": "same-origin",
        "permissions-policy": (
            "publickey-credentials-get=(self), publickey-credentials-create=(self), "
            "camera=(), microphone=(), geolocation=()"
        ),
        # For a phone that is off the VPN on a hostile network and types the name
        # without https://: it could be shown an imitation that asks for the
        # code. This covers every port of the host's name, not only this one.
        "strict-transport-security": "max-age=31536000",
    }
    return [(name.encode(), value.encode()) for name, value in named.items()]


HEADERS: Final = _headers()
_OURS: Final = frozenset(name for name, _ in HEADERS)


def _with_headers(send: Send) -> Send:
    async def sending(message: Message) -> None:
        if message["type"] == "http.response.start":
            theirs = [(n, v) for n, v in message.get("headers", ()) if n.lower() not in _OURS]
            message = {**message, "headers": [*theirs, *HEADERS]}
        await send(message)

    return sending


def _from_inside(scope: Scope) -> bool:
    """Whether the sender is this host or on a private network. Unknown is no."""
    try:
        address = IPv4Address((scope.get("client") or ("", 0))[0])
    except AddressValueError:
        return False
    return address.is_loopback or is_private(address)


class _BodyTooLargeError(Exception):
    pass


async def _read_body(receive: Receive) -> bytes:
    body = b""
    async with asyncio.timeout(_BODY_SECONDS):
        while True:
            message = await receive()
            if message["type"] != "http.request":
                raise ClientDisconnect
            chunk: bytes = message.get("body", b"")
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                raise _BodyTooLargeError
            if not message.get("more_body", False):
                return body


def _replaying(body: bytes, receive: Receive) -> Receive:
    sent = False

    async def replay() -> Message:
        nonlocal sent
        if sent:
            return await receive()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return replay


class Gate:
    def __init__(
        self,
        app: ASGIApp,
        *,
        find_session: _FindSession,
        keyring: Keyring,
        authority: str,
        origin: str,
    ) -> None:
        self._app = app
        self._find_session = find_session
        self._keyring = keyring
        self._authority = authority
        self._origin = origin
        self._failures = LogBudget()
        self._refusals = {kind: LogBudget() for kind in _REFUSALS}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            # No WebSocket exists here (E17-S02 is server-sent events), and one
            # added later must not be the way round the gate.
            if scope["type"] == "websocket":
                await receive()
                await send({"type": "websocket.close", "code": 1008})
            return
        send = _with_headers(send)
        refusal = await self._judge(scope, receive)
        if isinstance(refusal, Response):
            await refusal(scope, receive, send)
            return
        started = False

        async def watching(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self._app(scope, refusal, watching)
        except Exception as exc:
            # Starlette has answered 500 and raised it again for the server to
            # log. Logged once, here, by the redacting pipeline.
            self._log_failure(f"a dashboard request failed: {scope['method']}", exc)
            if not started:
                await _plain(500, "The request failed.")(scope, receive, send)

    async def _judge(self, scope: Scope, receive: Receive) -> Response | Receive:
        """Why not, as a response - or the body, for the application to read."""
        headers = Headers(scope=scope)
        method, path = scope["method"], scope["path"]
        if not _from_inside(scope):
            self._log_refusal("sender", scope)
            return _plain(403, "This page is not served here.")
        if scope.get("scheme") != "https":
            return _plain(400, "This page is served over HTTPS only.")
        if headers.getlist("host") != [self._authority]:
            self._log_refusal("host", scope)
            return _plain(421, "This is not the address of this page.")
        if len(headers.getlist("cookie")) > 1:
            return _plain(400, "The request has more than one Cookie header.")

        cookies = cookie_parser(headers.get("cookie", ""))
        public = (method, path) in PUBLIC
        state = scope.setdefault("state", {})
        token = cookies.get(SESSION_COOKIE)
        if public:
            browser = cookies.get(LOGIN_COOKIE)
            expected = self._keyring.login_csrf_token(browser) if browser else None
        else:
            try:
                session = await self._find_session(token)
            except Exception as exc:
                self._log_failure("the dashboard session could not be looked up; refusing", exc)
                return _plain(503, "The dashboard cannot check who you are. Nothing is shown.")
            if session is None or token is None:
                return _sign_in(method, headers)
            expected = self._keyring.csrf_token(token)
            state["session"] = session
            state["session_token"] = token
        state["csrf"] = expected

        if method in _READS:
            return receive
        if (method, path) not in CSRF_EXEMPT:
            origin = headers.get("origin")
            if origin is not None and origin != self._origin:
                self._log_refusal("origin", scope)
                return _plain(403, "The request came from another site.")
            given = headers.get(CSRF_HEADER, "")
            if expected is None or not hmac.compare_digest(given.encode(), expected.encode()):
                self._log_refusal("token", scope)
                return _plain(403, "The page is out of date. Reload it and try again.")
        try:
            return _replaying(await _read_body(receive), receive)
        except ClientDisconnect:
            return _plain(400, "The request was cut short.")
        except _BodyTooLargeError:
            return _plain(413, "The request is too large.")
        except TimeoutError:
            return _plain(408, "The request took too long to arrive.")

    def _log_refusal(self, kind: str, scope: Scope) -> None:
        if (unsaid := self._refusals[kind].spend()) is not None:
            level, why = _REFUSALS[kind]
            sender = (scope.get("client") or ("nobody",))[0]
            log.log(
                level, "refused a request from %s: %s (%d more not logged)", sender, why, unsaid
            )

    def _log_failure(self, what: str, exc: Exception) -> None:
        if (unsaid := self._failures.spend()) is not None:
            log.error("%s (%d more not logged)", what, unsaid, exc_info=exc)


def _plain(status: int, text: str) -> Response:
    return PlainTextResponse(text, status_code=status)


def _sign_in(method: str, headers: Headers) -> Response:
    """To the login page - without the address asked for, which may carry a token."""
    if method == "GET" and "hx-request" not in headers:
        return RedirectResponse(LOGIN_PATH, status_code=303)
    return PlainTextResponse("Sign in first.", status_code=401, headers={"HX-Redirect": LOGIN_PATH})
