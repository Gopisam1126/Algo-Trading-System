"""Nothing is served to someone who has not signed in (E17-S01, AC2 to AC6).

The first class walks the application's OWN route table, so a route added next
month is tried here without anyone adding it to a list. The rest take the
controls one at a time: the CSRF token, the headers, the policy, the pages.

``Login`` is a stand-in that knows two sessions: what a session is and how one
is made are ``tests/integration/test_dashboard_login.py``'s, over PostgreSQL.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
from collections.abc import Iterator
from html.parser import HTMLParser
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any, ClassVar

import pytest
from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, Response
from starlette.routing import Route

from algotrader.api import app as app_module
from algotrader.api import assets as assets_module
from algotrader.api import gate as gate_module
from algotrader.api import login as login_module
from algotrader.api.app import build_app
from algotrader.api.assets import ASSETS, AssetError, load_assets
from algotrader.api.csp import POLICY, REPORT_PATH, describe
from algotrader.api.gate import (
    CSRF_EXEMPT,
    CSRF_HEADER,
    LOGIN_COOKIE,
    MAX_BODY_BYTES,
    PUBLIC,
    SESSION_COOKIE,
    Gate,
)
from algotrader.api.keyring import Keyring
from algotrader.api.login import PasskeyFacts, Refused, Session, SignedIn
from algotrader.api.settings import DashboardSettings
from algotrader.common.logbudget import BURST, SECONDS_PER_LINE, LogBudget, budgeted
from algotrader.common.secrets import SecretString
from tests.dashboard import HOSTNAME, MORNING, Browser, Reply, fresh_key, in_process

SETTINGS = DashboardSettings(
    hostname=HOSTNAME, wireguard_address=IPv4Address("10.8.0.1"), tls_dir=Path("unused")
)
OWNER, OTHER = "o" * 43, "p" * 43
NEW = "n" * 43
RIGHT = "123456"


class StandIn:
    """What the pages ask of ``Login``. Counts every call that reached it."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.broken = False
        self.locked: dt.datetime | None = None
        self.label = "phone"

    async def session(self, token: str | None) -> Session | None:
        if self.broken:
            raise ConnectionRefusedError("the database is down")
        if token not in (OWNER, OTHER):
            return None
        return Session("totp", MORNING, MORNING + dt.timedelta(hours=12))

    async def locked_until(self) -> dt.datetime | None:
        if self.broken:
            raise ConnectionRefusedError("the database is down")
        return self.locked

    async def with_totp(self, code: str, **_facts: Any) -> SignedIn | Refused:
        self.calls.append("with_totp")
        if self.locked or code != RIGHT:
            return Refused(self.locked)
        return SignedIn(SecretString(NEW), MORNING + dt.timedelta(hours=12))

    def passkey_options(self, _browser: str) -> dict[str, Any]:
        self.calls.append("passkey_options")
        return {"challenge": "AAAA"}

    async def with_passkey(self, *_a: Any, **_k: Any) -> Refused:
        self.calls.append("with_passkey")
        return Refused(None)

    async def sign_out(self, _token: str, *, client: str) -> None:
        assert client
        self.calls.append("sign_out")

    async def passkeys(self) -> list[PasskeyFacts]:
        self.calls.append("passkeys")
        return [
            PasskeyFacts("0123456789ab", self.label, MORNING, None, genuine=True),
            PasskeyFacts("ba9876543210", "another", MORNING, MORNING, genuine=False),
        ]

    async def enrolment_options(self, **_k: Any) -> dict[str, Any]:
        self.calls.append("enrolment_options")
        return {"challenge": "AAAA"}

    async def enrol(self, *_a: Any, **_k: Any) -> str:
        self.calls.append("enrol")
        return "0123456789ab"


class Dashboard:
    """The application, its gate and browsers in front of it."""

    def __init__(self) -> None:
        self.login = StandIn()
        self.keyring = Keyring(fresh_key())
        self.gate, self.app = build_app(
            self.login,  # type: ignore[arg-type]
            settings=SETTINGS,
            keyring=self.keyring,
            assets=load_assets(),
        )

    def browser(self, token: str | None = None, **transport: Any) -> Browser:
        browser = Browser(in_process(self.gate, **transport), authority=SETTINGS.authority)
        if token is not None:
            browser.cookies[SESSION_COOKIE] = token
            browser.csrf = self.keyring.csrf_token(token)
        return browser


@pytest.fixture
def dashboard() -> Dashboard:
    return Dashboard()


def _routes(app: FastAPI) -> list[tuple[str, str]]:
    """Every (method, path) the application answers, read from its router."""
    found = []
    for route in app.routes:
        assert isinstance(route, Route), f"{route!r}: this walk cannot see inside a mount"
        for method in route.methods or ():
            if route.path == "/static/{name}":
                found += [(method, f"/static/{name}") for name in ASSETS]
            else:
                assert "{" not in route.path, f"give {route.path} an example here"
                found.append((method, route.path))
    return sorted(found)


ROUTES = _routes(Dashboard().app)


class TestDenyByDefault:
    """AC2: no page is served without an authenticated session."""

    def test_the_walk_sees_the_application(self) -> None:
        """Control: an empty table would pass everything below."""
        assert {("GET", "/"), ("GET", "/passkeys"), ("POST", "/logout")} <= set(ROUTES)
        assert len(ROUTES) == 13

    def test_what_is_public_is_these_and_nothing_else(self) -> None:
        """A change to this list is a change to who can see what: make it here too."""
        assert {
            ("GET", "/login"),
            ("POST", "/login/totp"),
            ("POST", "/login/passkey/options"),
            ("POST", "/login/passkey"),
            ("POST", "/csp-report"),
            ("GET", "/static/htmx.min.js"),
            ("GET", "/static/app.js"),
            ("GET", "/static/app.css"),
        } == PUBLIC
        assert set(ROUTES) >= PUBLIC, "a public entry no route answers"
        assert {("POST", REPORT_PATH)} == CSRF_EXEMPT

    @pytest.mark.parametrize("token", [None, "x" * 43, "", "' OR 1=1 --"])
    @pytest.mark.parametrize(("method", "path"), [r for r in ROUTES if r not in PUBLIC])
    async def test_every_other_route_refuses_without_a_session(
        self, dashboard: Dashboard, method: str, path: str, token: str | None
    ) -> None:
        reply = await dashboard.browser(token).request(method, path)
        assert reply.status == (303 if method == "GET" else 401)
        assert dashboard.login.calls == [], "the route itself ran"
        assert "<" not in reply.text
        assert reply.header("location" if method == "GET" else "hx-redirect") == "/login"

    @pytest.mark.parametrize(
        ("method", "path"), [r for r in ROUTES if r not in PUBLIC and r[0] == "GET"]
    )
    async def test_control_each_page_is_served_with_one(
        self, dashboard: Dashboard, method: str, path: str
    ) -> None:
        reply = await dashboard.browser(OWNER).request(method, path)
        assert reply.status == 200
        assert "Sign out" in reply.text

    async def test_a_route_added_later_is_protected_by_doing_nothing(
        self, dashboard: Dashboard
    ) -> None:
        ran: list[str] = []

        @dashboard.app.api_route("/positions", methods=["GET", "POST"])
        async def positions(request: Request) -> PlainTextResponse:
            ran.append(request.method)
            return PlainTextResponse("secret positions")

        stranger = dashboard.browser()
        assert (await stranger.get("/positions")).status == 303
        assert (await stranger.request("POST", "/positions")).status == 401
        assert ran == []
        assert (await dashboard.browser(OWNER).get("/positions")).text == "secret positions"

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/login/"),
            ("GET", "//login"),
            ("GET", "/LOGIN"),
            ("GET", "/login/totp"),
            ("HEAD", "/login"),
            ("HEAD", "/"),
            ("OPTIONS", "/"),
            ("PUT", "/login"),
            ("DELETE", "/passkeys"),
            ("TRACE", "/"),
            ("get", "/login"),
            ("GET", "/static/"),
            ("GET", "/static/app.js/"),
            ("GET", "/static/../service.py"),
            ("GET", "/static/%2e%2e/service.py"),
            ("GET", "/docs"),
            ("GET", "/redoc"),
            ("GET", "/openapi.json"),
            ("GET", "/no/such/page"),
        ],
    )
    async def test_near_a_public_path_is_not_public(
        self, dashboard: Dashboard, method: str, path: str
    ) -> None:
        reply = await dashboard.browser().request(method, path)
        assert reply.status in (303, 401)
        assert dashboard.login.calls == []

    @pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/static/app.py"])
    async def test_nor_there_for_someone_signed_in(self, dashboard: Dashboard, path: str) -> None:
        assert (await dashboard.browser(OWNER).get(path)).status == 404

    async def test_the_page_asked_for_is_not_carried_to_the_login(
        self, dashboard: Dashboard
    ) -> None:
        """Kite's redirect puts a request_token in the address (E02-S01)."""
        reply = await dashboard.browser().get("/callback?request_token=" + "abcd" * 8)
        assert reply.header("location") == "/login"
        assert "abcd" not in str(reply)

    async def test_an_htmx_request_is_sent_to_the_login_as_htmx_understands(
        self, dashboard: Dashboard
    ) -> None:
        reply = await dashboard.browser().request("GET", "/", headers={"HX-Request": "true"})
        assert (reply.status, reply.header("hx-redirect")) == (401, "/login")

    async def test_when_the_session_cannot_be_looked_up_nothing_is_shown(
        self, dashboard: Dashboard, caplog: pytest.LogCaptureFixture
    ) -> None:
        dashboard.login.broken = True
        for method, path in ROUTES:
            if (method, path) in PUBLIC:
                continue
            reply = await dashboard.browser(OWNER).request(method, path)
            # The gate's own words: a page that was reached and then failed for
            # want of a session is a 503 as well.
            assert (reply.status, reply.text) == (
                503,
                "The dashboard cannot check who you are. Nothing is shown.",
            ), (method, path)
        assert dashboard.login.calls == []
        assert "could not be looked up; refusing" in caplog.text
        assert OWNER not in caplog.text

    async def test_a_crowd_of_failures_is_a_few_tracebacks(
        self, dashboard: Dashboard, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A page that asks again every second would write one a second."""
        dashboard.login.broken = True
        for _ in range(2 * BURST):
            assert (await dashboard.browser(OWNER).get("/")).status == 503
            assert (await dashboard.browser().get("/login")).status == 503
        assert BURST <= len([r for r in caplog.records if r.exc_info]) <= BURST + 2

    async def test_the_login_page_is_not_served_when_the_lock_cannot_be_read(
        self, dashboard: Dashboard
    ) -> None:
        dashboard.login.broken = True
        reply = await dashboard.browser().get("/login")
        assert reply.status == 503
        assert "<" not in reply.text

    async def test_a_websocket_is_closed_whatever_its_path(self, dashboard: Dashboard) -> None:
        @dashboard.app.websocket("/live")
        async def live(socket: Any) -> None:
            await socket.accept()

        sent: list[Any] = []

        async def receive() -> Any:
            return {"type": "websocket.connect"}

        async def send(message: Any) -> None:
            sent.append(message)

        scope = {
            "type": "websocket",
            "path": "/live",
            "headers": [(b"cookie", f"{SESSION_COOKIE}={OWNER}".encode())],
        }
        await dashboard.gate(scope, receive, send)
        assert sent == [{"type": "websocket.close", "code": 1008}]

    async def test_one_sessions_cookie_beside_another_is_judged_once(
        self, dashboard: Dashboard
    ) -> None:
        """Two cookies of the same name: the gate and the route must read the same one."""
        seen: list[str] = []

        @dashboard.app.get("/who")
        async def who(request: Request) -> PlainTextResponse:
            seen.append(request.state.session_token)
            seen.append(request.cookies[SESSION_COOKIE])
            return PlainTextResponse("ok")

        cookie = f"{SESSION_COOKIE}={'x' * 43}; {SESSION_COOKIE}={OWNER}"
        reply = await dashboard.browser().request("GET", "/who", headers={"Cookie": cookie})
        assert reply.status in (200, 303)
        assert len(set(seen)) <= 1

    async def test_two_cookie_headers_are_refused(self, dashboard: Dashboard) -> None:
        """The gate would read the first, and a route both. No browser sends two."""
        assert (await dashboard.browser(OWNER).get("/")).status == 200, "control"
        for cookies in ((OWNER, OTHER), (OTHER, OWNER), (OWNER, OWNER)):
            headers = [(b"cookie", f"{SESSION_COOKIE}={one}".encode()) for one in cookies]
            assert await _status(dashboard, "/", headers) == 400


async def _status(dashboard: Dashboard, path: str, headers: list[tuple[bytes, bytes]]) -> int:
    """A request with these headers as they are, two of a name included."""
    statuses: list[int] = []

    async def send(message: Any) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    async def receive() -> Any:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "query_string": b"",
        "headers": [(b"host", SETTINGS.authority.encode()), *headers],
        "client": ("10.8.0.2", 50000),
    }
    await dashboard.gate(scope, receive, send)
    (status,) = statuses
    return status


class TestWhatIsRefusedIsLogged:
    """Each is what an attack, or a port on the wrong network card, looks like from here."""

    async def _provoke(self, dashboard: Dashboard, kind: str, sender: str = "10.8.0.9") -> None:
        browser = dashboard.browser(OWNER, client=sender)
        if kind == "host":
            await browser.request("GET", f"/{CHOSEN}", headers={"Host": CHOSEN})
        elif kind == "origin":
            await browser.request("POST", "/logout", headers={"Origin": f"https://{CHOSEN}"})
        elif kind == "token":
            await browser.request("POST", "/logout", headers={CSRF_HEADER: CHOSEN})
        else:
            await browser.get(f"/{CHOSEN}")

    @pytest.mark.parametrize(
        ("kind", "sender", "level", "said"),
        [
            ("sender", "203.0.113.9", "ERROR", "the port may be published on the wrong network"),
            ("host", "10.8.0.9", "WARNING", "for another host name"),
            ("origin", "10.8.0.9", "WARNING", "from another site's page"),
            ("token", "10.8.0.9", "WARNING", "without this page's token"),
        ],
    )
    async def test_with_the_senders_address_and_nothing_they_chose(
        self,
        dashboard: Dashboard,
        caplog: pytest.LogCaptureFixture,
        kind: str,
        sender: str,
        level: str,
        said: str,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        await self._provoke(dashboard, kind, sender)
        (record,) = caplog.records
        line = record.getMessage()
        assert record.levelname == level
        assert said in line
        assert sender in line
        assert CHOSEN not in line and OWNER not in line

    async def test_each_kind_has_its_own_bound(
        self, dashboard: Dashboard, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A crowd of one must not hide the first of another."""
        for _ in range(3 * BURST):
            await self._provoke(dashboard, "token")
        lines = len(caplog.records)
        assert BURST <= lines <= BURST + 2
        for kind in ("host", "origin"):
            await self._provoke(dashboard, kind)
        await self._provoke(dashboard, "sender", "203.0.113.9")
        assert len(caplog.records) == lines + 3

    async def test_control_what_is_served_is_not(
        self, dashboard: Dashboard, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG)
        browser = dashboard.browser(OWNER)
        assert (await browser.get("/")).status == 200
        assert (await browser.post_form("/logout")).status == 204
        assert (await dashboard.browser().get("/")).status == 303
        assert caplog.records == []


class TestWhereARequestMayComeFrom:
    @pytest.mark.parametrize(
        ("sender", "served"),
        [
            ("10.8.0.2", True),  # the phone, on the VPN
            ("127.0.0.1", True),
            ("172.31.17.1", True),  # Docker's side of the published port
            ("203.0.113.9", False),
            ("100.64.0.7", False),
            ("::ffff:10.8.0.2", False),
            ("fe80::1", False),
            ("unknown", False),
        ],
    )
    async def test_a_stranger_from_the_internet_finds_nothing(
        self, dashboard: Dashboard, sender: str, served: bool
    ) -> None:
        """If the published address were the network card's and not WireGuard's."""
        browser = dashboard.browser(OWNER, client=sender)
        for path in ("/", "/login", "/static/app.js"):
            reply = await browser.get(path)
            assert (reply.status in (200, 303)) is served, path
            assert served or reply.text == "This page is not served here."

    async def test_plain_http_is_refused(self, dashboard: Dashboard) -> None:
        reply = await dashboard.browser(OWNER, scheme="http").get("/")
        assert (reply.status, dashboard.login.calls) == (400, [])
        assert (await dashboard.browser(scheme="http").get("/login")).status == 400

    @pytest.mark.parametrize(
        "host",
        [
            "evil.example.test:8080",  # a name of theirs, resolved to our VPN address
            HOSTNAME,  # another port is another origin
            f"{HOSTNAME}:8443",
            "10.8.0.1:8080",
            "127.0.0.1:8080",
            "",
            f"{HOSTNAME}:8080.evil.test",
        ],
    )
    async def test_another_host_name_is_refused(self, dashboard: Dashboard, host: str) -> None:
        for path in ("/", "/login"):
            reply = await dashboard.browser(OWNER).request("GET", path, headers={"Host": host})
            assert reply.status == 421

    async def test_two_host_headers_are_refused(self, dashboard: Dashboard) -> None:
        statuses: list[int] = []

        async def send(message: Any) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        async def receive() -> Any:
            return {"type": "http.request", "body": b"", "more_body": False}

        ours = (b"host", SETTINGS.authority.encode())
        for headers, expected in (([ours, (b"host", b"evil.test")], 421), ([ours], 200)):
            scope = {
                "type": "http",
                "method": "GET",
                "scheme": "https",
                "path": "/login",
                "query_string": b"",
                "headers": headers,
                "client": ("10.8.0.2", 50000),
            }
            await dashboard.gate(scope, receive, send)
            assert statuses.pop() == expected


#: A word that only the sender of a request can have put into a log line.
CHOSEN = "chosen-by-a-stranger"

MUTATING = [r for r in ROUTES if r[0] == "POST" and r not in CSRF_EXEMPT]


class TestCsrf:
    """AC4: a mutating request without a valid token is refused; with it, it works."""

    def _ready(self, dashboard: Dashboard, path: str) -> Browser:
        """Signed in, or - for the login's own requests - on the login page."""
        if ("POST", path) not in PUBLIC:
            return dashboard.browser(OWNER)
        browser = dashboard.browser()
        browser.cookies[LOGIN_COOKIE] = "b" * 43
        browser.csrf = dashboard.keyring.login_csrf_token("b" * 43)
        return browser

    def test_the_walk_sees_every_mutating_route(self) -> None:
        assert {p for _, p in MUTATING} == {
            "/login/totp",
            "/login/passkey/options",
            "/login/passkey",
            "/logout",
            "/passkeys/options",
            "/passkeys",
        }

    @pytest.mark.parametrize(("_method", "path"), MUTATING)
    async def test_refused_without_it_and_done_with_it(
        self, dashboard: Dashboard, _method: str, path: str
    ) -> None:
        browser = self._ready(dashboard, path)
        good = browser.csrf
        assert good is not None
        wrong = {
            "none": None,
            "empty": "",
            "one character off": good[:-1] + ("0" if good[-1] != "0" else "1"),
            "another session's": dashboard.keyring.csrf_token(OTHER),
            "another browser's login page": dashboard.keyring.login_csrf_token("c" * 43),
            "not ascii": "\u00e9" * 64,
        }
        for name, token in wrong.items():
            browser.csrf = token
            reply = await browser.post(path, b"code=123456", "application/x-www-form-urlencoded")
            assert reply.status == 403, name
            assert dashboard.login.calls == [], name
        # In the address or in the form is not where the token goes.
        browser.csrf = None
        body = f"code=123456&csrf={good}&{CSRF_HEADER}={good}".encode()
        reply = await browser.post(f"{path}?{CSRF_HEADER}={good}", body, "text/plain")
        assert (reply.status, dashboard.login.calls) == (403, [])

        browser.csrf = good  # control
        reply = await browser.post(path, b"code=123456", "application/x-www-form-urlencoded")
        assert reply.status in (200, 204, 401)
        assert len(dashboard.login.calls) == 1

    @pytest.mark.parametrize(("_method", "path"), [r for r in MUTATING if r in PUBLIC])
    async def test_a_browser_that_never_opened_the_login_page_has_no_token(
        self, dashboard: Dashboard, _method: str, path: str
    ) -> None:
        """Without the login cookie nothing it could send is the right one."""
        browser = self._ready(dashboard, path)
        browser.cookies.clear()
        for token in (browser.csrf, None, ""):
            browser.csrf = token
            assert (await browser.post(path, b"code=123456", "x/y")).status == 403, token
        assert dashboard.login.calls == []

    @pytest.mark.parametrize(("method", "path"), MUTATING)
    @pytest.mark.parametrize(
        "origin", ["https://evil.example.test", "null", f"http://{SETTINGS.authority}", ""]
    )
    async def test_the_right_token_from_another_origin_is_refused(
        self, dashboard: Dashboard, method: str, path: str, origin: str
    ) -> None:
        browser = self._ready(dashboard, path)
        headers = {"Origin": origin, CSRF_HEADER: str(browser.csrf)}
        assert (await browser.request(method, path, headers=headers)).status == 403
        assert dashboard.login.calls == []

    async def test_methods_other_than_post_need_it_too(self, dashboard: Dashboard) -> None:
        browser = dashboard.browser(OWNER)
        for method in ("PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "MADEUP"):
            assert (await browser.request(method, "/")).status == 403, method

    async def test_the_login_token_dies_at_login(self, dashboard: Dashboard) -> None:
        browser = dashboard.browser()
        await browser.open_login()
        before = browser.csrf
        assert (await browser.post_form("/login/totp", code=RIGHT)).status == 204
        browser.cookies[SESSION_COOKIE] = OWNER  # a session this stand-in knows
        assert browser.csrf == before
        assert (await browser.post("/logout", b"", "text/plain")).status == 403


class TestCookies:
    """AC3: HttpOnly, Secure, SameSite=Strict, and twelve hours."""

    @staticmethod
    def _attributes(reply: Reply, name: str) -> set[str]:
        (cookie,) = [c for c in reply.all("set-cookie") if c.startswith(f"{name}=")]
        return {part.strip().lower() for part in cookie.split(";")[1:]}

    async def test_the_session_cookie(self, dashboard: Dashboard) -> None:
        browser = dashboard.browser()
        reply = await browser.sign_in_with_code(RIGHT)
        assert self._attributes(reply, SESSION_COOKIE) == {
            "httponly",
            "secure",
            "samesite=strict",
            "path=/",
            "max-age=43200",
        }
        assert browser.cookies == {SESSION_COOKIE: NEW}, "the login page's cookie is gone"

    async def test_the_login_cookie(self, dashboard: Dashboard) -> None:
        reply = await dashboard.browser().open_login()
        assert self._attributes(reply, LOGIN_COOKIE) == {
            "httponly",
            "secure",
            "samesite=strict",
            "path=/",
        }

    async def test_a_second_tab_does_not_spoil_the_first(self, dashboard: Dashboard) -> None:
        browser = dashboard.browser()
        await browser.open_login()
        first = browser.csrf
        await browser.open_login()
        assert browser.csrf == first

    async def test_a_cookie_of_the_wrong_shape_is_replaced(self, dashboard: Dashboard) -> None:
        browser = dashboard.browser()
        browser.cookies[LOGIN_COOKIE] = "<script>"
        await browser.open_login()
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", browser.cookies[LOGIN_COOKIE])

    async def test_signing_out_drops_the_cookie(self, dashboard: Dashboard) -> None:
        browser = dashboard.browser(OWNER)
        assert (await browser.post("/logout", b"", "text/plain")).status == 204
        assert not browser.signed_in
        assert dashboard.login.calls == ["sign_out"]

    async def test_a_failed_login_sets_no_cookie(self, dashboard: Dashboard) -> None:
        reply = await dashboard.browser().sign_in_with_code("000000")
        assert (reply.status, reply.all("set-cookie")) == (401, [])


class TestEveryResponse:
    """AC5: the policy is on every response, whoever made it."""

    REQUIRED: ClassVar[dict[str, str]] = {
        "content-security-policy": POLICY,
        "cache-control": "no-store",
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
        "referrer-policy": "same-origin",
        "cross-origin-opener-policy": "same-origin",
        "cross-origin-resource-policy": "same-origin",
        "strict-transport-security": "max-age=31536000",
    }

    def _held(self, reply: Reply) -> None:
        for name, value in self.REQUIRED.items():
            assert reply.all(name) == [value], (reply.status, name)

    @pytest.mark.parametrize("token", [None, OWNER], ids=["stranger", "owner"])
    async def test_every_route_page_refusal_and_file(
        self, dashboard: Dashboard, token: str | None
    ) -> None:
        for method, path in [*ROUTES, ("GET", "/nothing-here"), ("PUT", "/")]:
            self._held(await dashboard.browser(token).request(method, path))
        self._held(await dashboard.browser(token, scheme="http").get("/"))
        dashboard.login.broken = True
        self._held(await dashboard.browser(token).get("/"))
        self._held(await dashboard.browser(token).get("/login"))

    async def test_a_route_cannot_loosen_it(self, dashboard: Dashboard) -> None:
        @dashboard.app.get("/loose")
        async def loose() -> HTMLResponse:
            return HTMLResponse(
                "x",
                headers={"Content-Security-Policy": "default-src *", "Cache-Control": "public"},
            )

        self._held(await dashboard.browser(OWNER).get("/loose"))

    async def test_a_route_that_fails(
        self, dashboard: Dashboard, caplog: pytest.LogCaptureFixture
    ) -> None:
        @dashboard.app.get("/broken")
        async def broken() -> Response:
            raise RuntimeError("postgresql://someone:hunter2@db/x")

        reply = await dashboard.browser(OWNER).get("/broken")
        self._held(reply)
        assert reply.status == 503
        assert "hunter2" not in reply.text
        assert len([r for r in caplog.records if "a dashboard request failed" in r.message]) == 1

    async def test_an_application_that_dies_before_answering(self) -> None:
        async def dies(_scope: Any, _receive: Any, _send: Any) -> None:
            raise RuntimeError("nothing sent")

        keyring = Keyring(fresh_key())
        gate = Gate(
            dies,
            find_session=StandIn().session,
            keyring=keyring,
            authority=SETTINGS.authority,
            origin=SETTINGS.origin,
        )
        reply = await Browser(in_process(gate), authority=SETTINGS.authority).get("/login")
        self._held(reply)
        assert reply.status == 500


class TestTheBody:
    async def test_a_large_one_is_refused_before_the_route(self, dashboard: Dashboard) -> None:
        browser = dashboard.browser(OWNER)
        assert (await browser.post("/passkeys", b"x" * (MAX_BODY_BYTES + 1), "x/y")).status == 413
        assert dashboard.login.calls == []
        assert (await browser.post("/passkeys", b"x" * MAX_BODY_BYTES, "x/y")).status == 204

    async def test_half_of_one_is_not_acted_on(self, dashboard: Dashboard) -> None:
        """A phone that loses its signal has sent "qty=10" of "qty=100"."""
        cut = await dashboard.browser(OWNER, whole=False).post("/logout", b"half", "x/y")
        assert (cut.status, dashboard.login.calls) == (400, [])
        assert (await dashboard.browser(OWNER).post("/logout", b"half", "x/y")).status == 204
        assert dashboard.login.calls == ["sign_out"]

    async def test_one_that_never_finishes(
        self, dashboard: Dashboard, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(gate_module, "_BODY_SECONDS", 0.05)
        first = True
        statuses: list[int] = []

        async def receive() -> Any:
            nonlocal first
            if not first:
                await asyncio.sleep(30)
            first = False
            return {"type": "http.request", "body": b"{", "more_body": True}

        async def send(message: Any) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])

        scope = {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/csp-report",
            "query_string": b"",
            "headers": [(b"host", SETTINGS.authority.encode())],
            "client": ("10.8.0.2", 50000),
        }
        await asyncio.wait_for(dashboard.gate(scope, receive, send), 5)
        assert statuses == [408]

    @pytest.mark.parametrize(
        "body",
        [b"", b"{", b"[]", b"null", b"\xff\xfe", b"[" * 20_000, b'{"credential": 7}'],
        ids=["empty", "cut", "list", "null", "not-utf8", "deep", "not-an-object"],
    )
    async def test_a_body_that_is_not_what_was_asked_still_counts(
        self, dashboard: Dashboard, body: bytes
    ) -> None:
        """An unreadable attempt must reach the counter, not end as an error."""
        browser = dashboard.browser()
        await browser.open_login()
        assert (await browser.post("/login/passkey", body, "application/json")).status == 401
        assert (await browser.post("/login/totp", body, "x/y")).status == 401
        assert dashboard.login.calls == ["with_passkey", "with_totp"]

    async def test_a_form_of_many_fields_still_counts(self, dashboard: Dashboard) -> None:
        browser = dashboard.browser()
        await browser.open_login()
        body = b"&".join(b"a=1" for _ in range(500))
        assert (await browser.post("/login/totp", body, "x/y")).status == 401
        assert dashboard.login.calls == ["with_totp"]


# -- the policy and the pages ------------------------------------------------

#: Attributes that make a browser fetch or go somewhere.
_FETCHES = {"src", "href", "action", "formaction", "poster", "data", "srcset", "background"}
_FETCHES |= {"hx-get", "hx-post", "hx-put", "hx-patch", "hx-delete"}


class _Page(HTMLParser):
    """Everything on a page that a strict policy would block or that leaves it."""

    def __init__(self) -> None:
        super().__init__()
        self.inline: list[str] = []
        self.loads: list[str] = []
        self._script_open = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        named = dict(attrs)
        if tag == "style" or "style" in named:
            self.inline.append(f"<{tag}> style")
        self.inline += [n for n in named if re.match(r"on|hx-on|hx-vals|hx-vars", n)]
        self.inline += [n for n, v in attrs if re.match(r"\s*(js|javascript):", v or "", re.I)]
        self._script_open = tag == "script"
        if tag == "script" and "src" not in named:
            self.inline.append("<script> without src")
        self.loads += [str(v) for n, v in attrs if n in _FETCHES]

    def handle_endtag(self, tag: str) -> None:
        self._script_open = self._script_open and tag != "script"

    def handle_data(self, data: str) -> None:
        if self._script_open and data.strip():
            self.inline.append("script text")


def _read(html: str) -> _Page:
    page = _Page()
    page.feed(html)
    return page


@pytest.fixture
def pages(dashboard: Dashboard) -> Iterator[dict[str, str]]:
    async def fetch() -> dict[str, str]:
        found = {"/login": (await dashboard.browser().get("/login")).text}
        for path in ("/", "/passkeys"):
            found[path] = (await dashboard.browser(OWNER).get(path)).text
        return found

    yield asyncio.run(fetch())


class TestThePolicy:
    def test_it_starts_from_nothing_and_allows_this_origin_alone(self) -> None:
        directives = {
            words[0]: words[1:] for words in (part.split() for part in POLICY.split("; "))
        }
        assert directives.pop("report-uri") == [REPORT_PATH]
        assert directives["default-src"] == ["'none'"]
        for name in ("frame-ancestors", "base-uri"):
            assert directives.pop(name) == ["'none'"], "default-src does not cover it"
        assert directives.pop("form-action") == ["'self'"], "default-src does not cover it"
        assert {source for sources in directives.values() for source in sources} == {
            "'none'",
            "'self'",
        }

    def test_the_reader_sees_what_the_policy_would_block(self) -> None:
        """Control for the two tests below."""
        bad = (
            '<p style="x">',
            "<style>a{}</style>",
            '<b onclick="x()">',
            "<script>x()</script>",
            '<a href="javascript:x()">',
            '<b hx-on:click="x()">',
        )
        assert [len(_read(html).inline) > 0 for html in bad] == [True] * len(bad)
        assert _read('<script src="https://cdn.example/x.js"></script>').loads == [
            "https://cdn.example/x.js"
        ]

    def test_no_page_has_anything_inline(self, pages: dict[str, str]) -> None:
        assert len(pages) == 3
        assert {path: found for path, html in pages.items() if (found := _read(html).inline)} == {}

    def test_every_page_loads_from_this_origin_alone(self, pages: dict[str, str]) -> None:
        """AC6. A path with one leading slash: ``//host`` would be another origin."""
        for path, html in pages.items():
            loads = _read(html).loads
            assert {"/static/app.css", "/static/htmx.min.js", "/static/app.js"} <= set(loads), path
            assert [u for u in loads if not re.match(r"/(?!/)", u)] == [], path

    def test_every_file_a_page_names_is_one_that_is_served(self, pages: dict[str, str]) -> None:
        named = {u for html in pages.values() for u in _read(html).loads if "/static/" in u}
        assert named == {f"/static/{name}" for name in ASSETS}

    def test_every_answer_has_a_place_on_the_page(self, pages: dict[str, str]) -> None:
        """A request whose answer goes nowhere fails without a word: signing out did."""
        for path, html in pages.items():
            targets = re.findall(r'hx-target="#([\w-]+)"', html)
            assert len(targets) == html.count("hx-post=") > 0, path
            assert [html.count(f' id="{target}"') for target in targets] == [1] * len(targets), path
            assert "hx-swap" not in html, path

    @pytest.mark.parametrize("name", sorted(ASSETS))
    def test_no_asset_names_another_origin(self, name: str) -> None:
        text = load_assets()[name].body.decode()
        assert re.findall(r"(?:https?:)?//[a-z0-9-]+\.[a-z]{2,}[^\s\"'`]*", text) == []
        assert "@import" not in text and "url(" not in text

    def test_every_template_is_scanned_too(self) -> None:
        """A template no page above renders would be missed by them."""
        for template in app_module.TEMPLATES.iterdir():
            text = template.read_text(encoding="utf-8")
            assert _read(text).inline == [], template.name
            assert "//" not in re.sub(r"https?://www\.w3\.org\S*", "", text), template.name
            assert "| safe" not in text and "|safe" not in text, template.name

    def test_htmx_is_told_to_keep_within_the_policy(self, pages: dict[str, str]) -> None:
        for html in pages.values():
            config = _htmx_config(html)
            assert config["allowEval"] is False
            assert config["allowScriptTags"] is False
            assert config["includeIndicatorStyles"] is False
            assert config["selfRequestsOnly"] is True
            assert config["historyCacheSize"] == 0

    def test_a_page_outwaits_the_service(self, pages: dict[str, str]) -> None:
        """Or it would say that no answer came while one was on its way."""
        # The body, then the session, the work and its audit entry.
        longest = gate_module._BODY_SECONDS + 3 * login_module.DATABASE_SECONDS
        for html in pages.values():
            assert _htmx_config(html)["timeout"] > longest * 1000

    async def test_a_label_is_text_and_never_markup(self, dashboard: Dashboard) -> None:
        """The login refuses such a label; the row could be written by another service."""
        dashboard.login.label = "<script>alert(1)</script>"
        html = (await dashboard.browser(OWNER).get("/passkeys")).text
        assert "<script>alert" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert html.count("not registered by this service") == 1

    async def test_the_lock_is_shown_rounded_up(self, dashboard: Dashboard) -> None:
        dashboard.login.locked = dt.datetime(2026, 12, 24, 3, 0, 1, tzinfo=dt.UTC)
        said = "Login is locked until 24 Dec 2026, 08:31 IST."
        assert said in (await dashboard.browser().get("/login")).text
        reply = await dashboard.browser().sign_in_with_code(RIGHT)
        assert (reply.status, reply.text.strip()) == (429, said)

    def test_a_changed_htmx_is_not_served(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ASSETS:
            (tmp_path / name).write_bytes((assets_module.STATIC / name).read_bytes())
        load_assets(tmp_path)  # control
        with (tmp_path / "htmx.min.js").open("ab") as file:
            file.write(b"\n")
        with pytest.raises(AssetError, match=r"is not htmx 2\.0\.11 as it was vendored"):
            load_assets(tmp_path)
        (tmp_path / "app.css").unlink()
        with pytest.raises(AssetError, match=r"cannot read static/app\.css"):
            load_assets(tmp_path)

    def test_only_listed_files_are_in_the_public_directory(self) -> None:
        assert {p.name for p in assets_module.STATIC.iterdir()} == set(ASSETS)


def _htmx_config(html: str) -> dict[str, Any]:
    found = re.search(r"<meta name=\"htmx-config\" content='([^']+)'>", html)
    assert found is not None
    config: dict[str, Any] = json.loads(found.group(1))
    return config


def _report(**fields: Any) -> bytes:
    return json.dumps({"csp-report": fields}).encode()


class TestReports:
    """AC5: the violation is logged - and a stranger's text is only ever text."""

    async def _post(self, dashboard: Dashboard, body: bytes) -> int:
        browser = dashboard.browser()  # no session, no cookie, no token
        return (await browser.post(REPORT_PATH, body, "application/csp-report")).status

    async def test_a_violation_is_logged(
        self, dashboard: Dashboard, caplog: pytest.LogCaptureFixture
    ) -> None:
        body = _report(
            **{
                "document-uri": f"{SETTINGS.origin}/login",
                "effective-directive": "script-src-elem",
                "blocked-uri": "inline",
                "line-number": 12,
                "source-file": f"{SETTINGS.origin}/login",
            }
        )
        assert await self._post(dashboard, body) == 204
        (line,) = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert line == (
            f"CSP violation: script-src-elem blocked inline on {SETTINGS.origin}/login "
            f"(from {SETTINGS.origin}/login, line 12); 0 more not logged"
        )

    def test_a_report_cannot_carry_a_credential_or_a_line_into_the_log(self) -> None:
        token = "tok" + "en1234567890abcdef"
        line = describe(
            _report(
                **{
                    "document-uri": "https://d/x?note=for-the-owner-alone#f",
                    "blocked-uri": f"postgresql://u:{token}@h/db",
                    "effective-directive": "a\nCRITICAL forged line\x1b[31m",
                    # Eight characters of it fall inside the 120 that are shown.
                    "source-file": f"https://d/{'p' * 90}/bot1234567:{token * 2}",
                }
            )
        )
        assert token[:8] not in line, "a piece of a credential is not redacted text"
        assert "for-the-owner-alone" not in line, "nothing would recognise that one"
        assert "\n" not in line and "\x1b" not in line

    def test_half_a_character_does_not_cost_the_line(self) -> None:
        """No encoder takes it: the line was lost, and a traceback went to stderr."""
        line = describe(b'{"csp-report": {"blocked-uri": "https://x/\\ud800"}}')
        assert "blocked https://x/\\ud800 on" in line
        line.encode()

    def test_a_report_is_a_short_line_however_long_its_fields_are(self) -> None:
        names = ("effective-directive", "blocked-uri", "document-uri", "source-file", "line-number")
        line = describe(_report(**dict.fromkeys(names, "x" * 10_000)))
        assert 5 * 120 < len(line) < 5 * 120 + 40

    @pytest.mark.parametrize(
        "body",
        [b"", b"{}", b"[]", b"null", b"7", b'{"csp-report": 7}', b"[" * 30_000, b"\xff"],
    )
    async def test_anything_else_is_one_line_too(self, dashboard: Dashboard, body: bytes) -> None:
        assert describe(body) == "an unreadable report"
        assert await self._post(dashboard, body) == 204

    async def test_a_flood_is_a_few_lines(
        self, dashboard: Dashboard, caplog: pytest.LogCaptureFixture
    ) -> None:
        for _ in range(200):
            assert await self._post(dashboard, _report()) == 204
        assert BURST <= len([r for r in caplog.records if "CSP" in r.message]) <= BURST + 2

    def test_the_budget_refills_and_says_what_it_dropped(self) -> None:
        now = [0.0]
        budget = LogBudget(lambda: now[0])
        assert [budget.spend() for _ in range(BURST + 3)] == [0] * BURST + [None] * 3
        now[0] += SECONDS_PER_LINE - 0.1
        assert budget.spend() is None
        now[0] += 0.2
        assert budget.spend() == 4
        assert budget.spend() is None
        now[0] += 3600
        assert [budget.spend() for _ in range(BURST + 1)] == [1] + [0] * (BURST - 1) + [None]

    def test_somebody_elses_logger_within_one_says_so_too(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        now = [0.0]
        theirs = logging.getLogger("tests.somebody.else")
        with budgeted(theirs, LogBudget(lambda: now[0])):
            for _ in range(BURST + 2):
                theirs.warning("100%% of %s", "it")
            now[0] += SECONDS_PER_LINE
            theirs.warning("100%% of %s", "it")
        said = [r.getMessage() for r in caplog.records]
        assert said == ["100% of it"] * BURST + ["100% of it (2 more not logged)"]
