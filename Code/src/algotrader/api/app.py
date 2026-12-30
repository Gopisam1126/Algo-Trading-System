"""The dashboard's pages: the login, the shell and the passkeys (E17-S01).

FastAPI and Jinja2 render whole pages; htmx sends the forms. The panels that go
on the shell are E17-S02's and E17-S03's.

Nothing here decides who may see a page: that is ``gate.py``, wrapped around the
application :func:`build_app` returns, before a route is looked up. A route added
below is protected by doing nothing.

FastAPI's own ``/docs``, ``/redoc`` and ``/openapi.json`` are off. The first two
load their scripts from a CDN, and all three describe the control plane.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from algotrader.api.assets import Asset
from algotrader.api.csp import REPORT_PATH, describe
from algotrader.api.gate import LOGIN_COOKIE, LOGIN_PATH, SESSION_COOKIE, Gate
from algotrader.api.keyring import Keyring
from algotrader.api.login import (
    SESSION_LIFETIME,
    EnrolmentRefusedError,
    Login,
    Refused,
    SignedIn,
)
from algotrader.api.settings import DashboardSettings
from algotrader.common.calendar import IST
from algotrader.common.logbudget import LogBudget

__all__ = ["build_app"]

log = logging.getLogger(__name__)

TEMPLATES: Final = Path(__file__).parent / "templates"
_BROWSER: Final = re.compile(r"[A-Za-z0-9_-]{43}")
_HOME: Final = "/"
#: One sentence for every way an attempt can fail: which one it was is in the
#: log, not on a page a stranger can read.
_DENIED: Final = "That did not sign you in."


def _json_object(body: bytes) -> dict[str, Any]:
    """The posted JSON object, or an empty one: whoever reads it will refuse that."""
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _form(body: bytes) -> dict[str, str]:
    """A urlencoded form's first values. Bounded: the gate bounds the body."""
    try:
        fields = parse_qs(body.decode("utf-8", "replace"), max_num_fields=8)
    except ValueError:
        return {}
    return {name: values[0] for name, values in fields.items()}


def _client(request: Request) -> str:
    """The peer's address. From the socket: no header can claim another."""
    return request.client.host if request.client else "unknown"


def _ist(moment: dt.datetime) -> str:
    return moment.astimezone(IST).strftime("%d %b %Y, %H:%M IST")


def _until(moment: dt.datetime) -> str:
    """Rounded up to the minute: by the time shown, login is open again."""
    return _ist(moment + dt.timedelta(seconds=59))


def _why_not(refused: Refused) -> str:
    if refused.locked_until is None:
        return _DENIED
    return f"Login is locked until {_until(refused.locked_until)}."


def _set_cookie(response: Response, name: str, value: str, max_age: int | None) -> None:
    response.set_cookie(
        name, value, max_age=max_age, path="/", secure=True, httponly=True, samesite="strict"
    )


def _signed_in(result: SignedIn) -> Response:
    response = Response(status_code=204, headers={"HX-Redirect": _HOME})
    _set_cookie(
        response, SESSION_COOKIE, result.token.reveal(), int(SESSION_LIFETIME.total_seconds())
    )
    # The page the login cookie belonged to is finished with.
    _set_cookie(response, LOGIN_COOKIE, "", 0)
    return response


class _Pages:
    def __init__(self) -> None:
        self._env = Environment(
            loader=FileSystemLoader(TEMPLATES),
            autoescape=True,
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self._env.filters["ist"] = _ist

    def page(self, name: str, *, csrf: str, status: int = 200, **facts: Any) -> HTMLResponse:
        # As JSON for hx-headers; the template engine escapes it for HTML.
        headers = json.dumps({"X-CSRF-Token": csrf})
        text = self._env.get_template(name).render(csrf=csrf, csrf_headers=headers, **facts)
        return HTMLResponse(text, status_code=status)

    def message(self, text: str, status: int) -> HTMLResponse:
        return HTMLResponse(
            self._env.get_template("message.html").render(text=text), status_code=status
        )


def build_app(
    login: Login,
    *,
    settings: DashboardSettings,
    keyring: Keyring,
    assets: Mapping[str, Asset],
) -> tuple[Gate, FastAPI]:
    """The gate to serve, and the application inside it for a test to walk."""
    app = FastAPI(
        title="dashboard", openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False
    )
    pages = _Pages()
    reports = LogBudget()

    @app.exception_handler(Exception)
    async def could_not_answer(_request: Request, _exc: Exception) -> Response:
        # Usually the database. The gate logs the exception itself.
        return PlainTextResponse("The dashboard could not answer. Try again.", 503)

    # -- public (gate.PUBLIC) -----------------------------------------------

    @app.get(LOGIN_PATH)
    async def login_page(request: Request) -> Response:
        if await login.session(request.cookies.get(SESSION_COOKIE)) is not None:
            return Response(status_code=303, headers={"Location": _HOME})
        locked_until = await login.locked_until()
        # Kept if the browser has one, so a second tab does not spoil the first.
        browser = request.cookies.get(LOGIN_COOKIE, "")
        if _BROWSER.fullmatch(browser) is None:
            browser = secrets.token_urlsafe(32)
        page = pages.page(
            "login.html",
            csrf=keyring.login_csrf_token(browser),
            message=_why_not(Refused(locked_until)) if locked_until else "",
        )
        _set_cookie(page, LOGIN_COOKIE, browser, None)
        return page

    @app.post("/login/totp")
    async def login_totp(request: Request) -> Response:
        result = await login.with_totp(
            _form(await request.body()).get("code", ""),
            previous=request.cookies.get(SESSION_COOKIE),
            client=_client(request),
        )
        if isinstance(result, SignedIn):
            return _signed_in(result)
        return pages.message(_why_not(result), 429 if result.locked_until else 401)

    @app.post("/login/passkey/options")
    async def passkey_options(request: Request) -> Response:
        return JSONResponse(login.passkey_options(request.state.csrf))

    @app.post("/login/passkey")
    async def login_passkey(request: Request) -> Response:
        result = await login.with_passkey(
            _json_object(await request.body()),
            browser=request.state.csrf,
            previous=request.cookies.get(SESSION_COOKIE),
            client=_client(request),
        )
        if isinstance(result, SignedIn):
            return _signed_in(result)
        return PlainTextResponse(_why_not(result), 429 if result.locked_until else 401)

    @app.post(REPORT_PATH)
    async def csp_report(request: Request) -> Response:
        body = await request.body()
        if (unsaid := reports.spend()) is not None:
            log.warning("CSP violation: %s; %d more not logged", describe(body), unsaid)
        return Response(status_code=204)

    @app.get("/static/{name}")
    async def static(name: str) -> Response:
        asset = assets.get(name)
        if asset is None:
            return PlainTextResponse("Not Found", 404)
        return Response(asset.body, media_type=asset.media_type)

    # -- signed in ----------------------------------------------------------

    @app.get(_HOME)
    async def home(request: Request) -> Response:
        return pages.page("home.html", csrf=request.state.csrf, session=request.state.session)

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        await login.sign_out(request.state.session_token, client=_client(request))
        response = Response(status_code=204, headers={"HX-Redirect": LOGIN_PATH})
        _set_cookie(response, SESSION_COOKIE, "", 0)
        return response

    @app.get("/passkeys")
    async def passkeys(request: Request) -> Response:
        return pages.page(
            "passkeys.html",
            csrf=request.state.csrf,
            session=request.state.session,
            passkeys=await login.passkeys(),
        )

    @app.post("/passkeys/options")
    async def enrolment_options(request: Request) -> Response:
        asked = _json_object(await request.body())
        try:
            options = await login.enrolment_options(
                code=str(asked.get("code", "")),
                label=str(asked.get("label", "")),
                browser=request.state.csrf,
                client=_client(request),
            )
        except EnrolmentRefusedError as exc:
            return PlainTextResponse(str(exc), 400)
        return JSONResponse(options)

    @app.post("/passkeys")
    async def enrol(request: Request) -> Response:
        asked = _json_object(await request.body())
        credential = asked.get("credential")
        try:
            await login.enrol(
                credential if isinstance(credential, dict) else {},
                code=str(asked.get("code", "")),
                label=str(asked.get("label", "")),
                browser=request.state.csrf,
                client=_client(request),
            )
        except EnrolmentRefusedError as exc:
            return PlainTextResponse(str(exc), 400)
        return Response(status_code=204)

    gate = Gate(
        app,
        find_session=login.session,
        keyring=keyring,
        authority=settings.authority,
        origin=settings.origin,
    )
    return gate, app
