"""The login over real PostgreSQL, as the login every service shares (E17-S01, AC2, AC3).

What holds the lock, the one-use code and the session is a row and a row lock, so
it is proved against the real database, connected as ``algotrader_svc``. A second
:class:`~tests.dashboard.Site` on the same tables stands for a restart, or for a
second copy of the service running beside the first.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import logging
import os
import re
import subprocess
import sys
import time
from argparse import Namespace
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import psycopg
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.pool import QueuePool
from sqlalchemy.util import await_only

from algotrader.api import login as login_module
from algotrader.api import manage
from algotrader.api.gate import CSRF_HEADER, LOGIN_COOKIE, SESSION_COOKIE
from algotrader.api.login import (
    MAX_ENROLMENT_ATTEMPTS,
    MAX_PASSKEYS,
    EnrolmentRefusedError,
    LoginStoreError,
    Refused,
    Revoked,
    SignedIn,
)
from algotrader.common.audit import AuditEntry, AuditError, verify_chain
from algotrader.common.audit_ahead import AheadWriter, Intent
from algotrader.common.config import DatabaseConfig
from algotrader.common.db.engine import (
    create_engine,
    create_engine_from_url,
    create_session_factory,
    dispose,
    read_only,
    unit_of_work,
)
from algotrader.common.db.models import REJECTION_OUTCOMES, DecisionLog
from algotrader.common.logbudget import BURST
from algotrader.common.secrets import SecretString
from tests.dashboard import (
    Browser,
    Cable,
    Clock,
    Records,
    Reply,
    Site,
    fresh_key,
    fresh_seed,
    reset_login_tables,
    wrong_code,
)

pytestmark = [pytest.mark.integration]

CODE = Path(__file__).resolve().parents[2]

Factory = async_sessionmaker[AsyncSession]


@pytest.fixture
async def factory(deployed_database: dict[str, str]) -> AsyncIterator[Factory]:
    reset_login_tables(deployed_database["owner"])
    engine = create_engine_from_url(deployed_database["svc"])
    yield create_session_factory(engine)
    await dispose(engine)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def build(factory: Factory, clock: Clock) -> Callable[[], Site]:
    """Each call is the same service started again: same tables, seed and key."""
    seed, key = fresh_seed(), fresh_key()
    return lambda: Site(factory, clock=clock, seed=seed, key=key)


@pytest.fixture
def site(build: Callable[[], Site]) -> Site:
    return build()


async def _value(factory: Factory, sql: str) -> Any:
    async with read_only(factory) as db:
        return (await db.execute(text(sql))).scalar()


async def _column(factory: Factory, sql: str) -> list[Any]:
    async with read_only(factory) as db:
        return list((await db.execute(text(sql))).scalars())


async def _rows(factory: Factory, sql: str) -> list[dict[str, Any]]:
    async with read_only(factory) as db:
        return [dict(row) for row in (await db.execute(text(sql))).mappings()]


async def _run(factory: Factory, sql: str, **values: Any) -> None:
    async with unit_of_work(factory) as db:
        await db.execute(text(sql), values)


async def _fail(site: Site, times: int = 1) -> list[Reply]:
    """Wrong codes, each from a browser that has never been seen before."""
    return [
        await site.browser().sign_in_with_code(wrong_code(site.seed, site.clock))
        for _ in range(times)
    ]


async def _open(site: Site, code: str | None = None) -> bool:
    """Whether a right code signs in now."""
    return (await site.browser().sign_in_with_code(code or site.code())).status == 204


async def _sign_in_again(site: Site, browser: Browser) -> None:
    """The login page sends someone signed in away, so ask as its form does."""
    browser.cookies[LOGIN_COOKIE] = "b" * 43
    browser.csrf = site.keyring.login_csrf_token("b" * 43)
    assert (await browser.post_form("/login/totp", code=site.code())).status == 204


class TestSigningIn:
    async def test_with_a_totp_code(self, site: Site) -> None:
        browser = site.browser()
        assert (await browser.get("/")).status == 303
        reply = await browser.sign_in_with_code(site.code())
        assert (reply.status, reply.header("hx-redirect")) == (204, "/")
        home = await browser.get("/")
        assert home.status == 200
        assert "Signed in by totp on 24 Dec 2026, 08:00 IST." in home.text
        assert "ends on 24 Dec 2026, 20:00 IST." in home.text
        # And the login page now has nothing to ask.
        assert (await browser.get("/login")).header("location") == "/"

    async def test_with_a_passkey(self, site: Site) -> None:
        passkey = await site.enrolled()
        browser = site.browser()
        assert (await browser.sign_in_with_passkey(passkey)).status == 204
        assert "Signed in by passkey" in (await browser.get("/")).text
        # Again, from another browser: the counter has moved and is accepted.
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 204

    async def test_with_a_passkey_that_reports_no_counter(self, site: Site) -> None:
        """A phone's own password manager syncs passkeys and always says zero."""
        passkey = await site.enrolled(counts=False)
        for _ in range(2):
            assert (await site.browser().sign_in_with_passkey(passkey)).status == 204

    async def test_a_wrong_code_is_refused_and_opens_nothing(self, site: Site) -> None:
        browser = site.browser()
        reply = await browser.sign_in_with_code(wrong_code(site.seed, site.clock))
        assert (reply.status, reply.text.strip()) == (401, "That did not sign you in.")
        assert not browser.signed_in
        assert (await browser.get("/")).status == 303

    async def test_every_refusal_reads_the_same(self, site: Site) -> None:
        """Which part was wrong is in the log, not on a page a stranger reads."""
        passkey = await site.enrolled()
        used = site.code()
        browser = site.browser()
        await browser.open_login()
        replies = [
            (await _fail(site))[0],
            await site.browser().sign_in_with_code(used),
            await site.browser().sign_in_with_passkey(site.passkey()),
            await site.browser().sign_in_with_passkey(passkey, verified=False),
            await browser.post_json("/login/passkey", {}),
        ]
        assert {(r.status, r.text.strip()) for r in replies} == {(401, "That did not sign you in.")}
        reasons = [e.reason_code for e in site.records if e.outcome == "DENIED"]
        assert reasons == ["WRONG_CODE", "WRONG_CODE", "UNKNOWN_PASSKEY", "BAD_ASSERTION"]
        # Control: the passkey itself still works.
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 204


class TestTheLock:
    """AC2: five failures in a row lock login for fifteen minutes."""

    async def test_the_fifth_locks_and_the_fourth_does_not(self, site: Site) -> None:
        assert [r.status for r in await _fail(site, 4)] == [401] * 4
        fifth = (await _fail(site))[0]
        assert fifth.status == 429
        assert "Login is locked until 24 Dec 2026, 08:15 IST." in fifth.text
        assert not await _open(site)

    async def test_control_four_failures_do_not_lock(self, site: Site) -> None:
        await _fail(site, 4)
        assert await _open(site)

    async def test_it_lasts_fifteen_minutes_and_no_longer(self, site: Site) -> None:
        await _fail(site, 5)
        site.clock.advance(minutes=14, seconds=59)
        assert "Login is locked" in (await site.browser().get("/login")).text
        assert not await _open(site)
        site.clock.advance(seconds=1)
        assert "Login is locked" not in (await site.browser().get("/login")).text
        assert await _open(site)

    async def test_one_that_has_ended_does_not_come_back_with_the_clock(self, site: Site) -> None:
        """A host's clock is corrected backwards now and then."""
        await _fail(site, 5)
        site.clock.advance(minutes=15)
        assert await _open(site)
        site.clock.advance(minutes=-5)
        assert (await _fail(site))[0].status == 401

    async def test_while_locked_right_and_wrong_get_one_answer(self, site: Site) -> None:
        passkey = await site.enrolled()
        site.clock.advance(seconds=30)
        await _fail(site, 5)
        right = await site.browser().sign_in_with_code(site.code())
        wrong = (await _fail(site))[0]
        assert (right.status, right.headers, right.body) == (
            wrong.status,
            wrong.headers,
            wrong.body,
        )
        key = await site.browser().sign_in_with_passkey(passkey)
        stranger = await site.browser().sign_in_with_passkey(site.passkey())
        assert (key.status, key.headers, key.body) == (429, stranger.headers, stranger.body)
        # Nor was the right code spent, or anything judged at all.
        assert [e.reason_code for e in site.records].count("WRONG_CODE") == 5
        site.clock.advance(minutes=15)
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 204

    async def test_attempts_while_locked_do_not_extend_it(self, site: Site) -> None:
        """Or anyone on the VPN could keep the owner out for as long as they liked
        with one request; as it is they need five every fifteen minutes."""
        await _fail(site, 5)
        for _ in range(14):
            site.clock.advance(minutes=1)
            await _fail(site)
        site.clock.advance(minutes=1)
        assert await _open(site)

    async def test_after_it_the_count_starts_again(self, site: Site) -> None:
        await _fail(site, 5)
        site.clock.advance(minutes=15)
        assert [r.status for r in await _fail(site, 4)] == [401] * 4
        assert await _open(site)

    async def test_a_success_ends_the_row(self, site: Site) -> None:
        for _ in range(3):
            await _fail(site, 4)
            assert await _open(site)
            site.clock.advance(seconds=30)
        assert [r.status for r in await _fail(site, 5)] == [401] * 4 + [429]

    async def test_the_two_methods_share_one_count(self, site: Site) -> None:
        passkey = await site.enrolled()
        await _fail(site, 2)
        assert (await site.browser().sign_in_with_passkey(site.passkey())).status == 401
        assert (await site.browser().sign_in_with_passkey(passkey, verified=False)).status == 401
        assert (await _fail(site))[0].status == 429
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 429

    @pytest.mark.parametrize("body", [b"", b"{", b"[]", b'{"rawId":"AAAA"}', b"\xff" * 9])
    async def test_an_answer_to_no_challenge_is_refused_and_not_a_guess(
        self, site: Site, body: bytes, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Whatever else is in it, it cannot sign anyone in, so it costs the owner
        nothing: otherwise five empty requests are a lock."""
        passkey = await site.enrolled()
        browser = site.browser()
        await browser.open_login()
        for _ in range(40):
            reply = await browser.post("/login/passkey", body, "application/json")
            assert (reply.status, reply.text.strip()) == (401, "That did not sign you in.")
        assert "DENIED" not in {e.outcome for e in site.records}
        lines = [r for r in caplog.records if "to no challenge" in r.getMessage()]
        assert 1 <= len(lines) <= 12
        await _fail(site, 4)
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 204, "not locked"

    async def test_nor_is_a_real_answer_that_comes_too_late(self, site: Site) -> None:
        """The owner put the phone down between the prompt and the finger."""
        passkey = await site.enrolled()
        for _ in range(6):
            browser = site.browser()
            await browser.open_login()
            options = (await browser.post_json("/login/passkey/options", {})).json()
            site.clock.advance(minutes=2)
            reply = await browser.post_json("/login/passkey", passkey.sign(options))
            assert reply.status == 401
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 204

    async def test_a_wrong_answer_to_a_live_challenge_counts(self, site: Site) -> None:
        """AC2 rests on this: whatever could have been right is judged and counted."""
        stranger = site.passkey()
        for expected in (401, 401, 401, 401, 429):
            assert (await site.browser().sign_in_with_passkey(stranger)).status == expected

    async def test_a_damaged_answer_from_a_registered_passkey_counts(self, site: Site) -> None:
        """An error instead of a refusal would roll the count back: free guesses."""
        passkey = await site.enrolled()
        for field, value in (
            ("signature", "AAAA"),
            ("authenticatorData", "AAAA"),
            ("signature", 7),
            ("userHandle", {}),
        ):
            browser = site.browser()
            await browser.open_login()
            options = (await browser.post_json("/login/passkey/options", {})).json()
            answer = passkey.sign(options)
            answer["response"][field] = value
            assert (await browser.post_json("/login/passkey", answer)).status == 401, field
        assert (await _fail(site))[0].status == 429

    async def test_a_restart_does_not_clear_it(self, build: Callable[[], Site]) -> None:
        await _fail(build(), 3)
        await _fail(build(), 1)
        after = build()
        assert (await _fail(after))[0].status == 429
        assert not await _open(build())
        page = await build().browser().get("/login")
        assert "Login is locked until" in page.text

    async def test_a_crowd_gets_five_attempts(self, build: Callable[[], Site]) -> None:
        """Forty at once, over two copies of the service."""
        one, two = build(), build()
        replies = await asyncio.gather(*(_fail(site) for site in (one, two) * 20))
        assert Counter(r[0].status for r in replies) == {401: 4, 429: 36}
        said = Counter((e.outcome, e.reason_code) for e in one.records + two.records)
        assert said.pop(("DENIED", "WHILE_LOCKED")) in (2, 3, 4), "each copy's 1st and 10th"
        assert said == {("DENIED", "WRONG_CODE"): 4, ("LOCKED", "WRONG_CODE"): 1}

    async def test_a_crowd_at_the_door_leaves_room_for_who_is_inside(
        self, site: Site, factory: Factory
    ) -> None:
        """Forty attempts wait for the one row. Were each to wait holding a
        connection, they would hold every one there is, and an open session would
        get no page."""
        owner = await site.owner()
        async with unit_of_work(factory) as db:
            await db.execute(text("SELECT 1 FROM dashboard_login_guard FOR UPDATE"))
            crowd = [
                asyncio.create_task(site.login.with_totp("000000", previous=None, client="c"))
                for _ in range(40)
            ]
            await asyncio.sleep(0.3)
            assert not any(attempt.done() for attempt in crowd), "control: they are waiting"
            assert (await asyncio.wait_for(owner.get("/"), 3)).status == 200
        await asyncio.gather(*crowd)

    async def test_a_locked_login_does_not_fill_the_log(
        self, site: Site, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An attempt costs a stranger nothing, and each would be a line."""
        await _fail(site, 5)
        for _ in range(40):
            await site.login.with_totp("000000", previous=None, client="c")
        said = [r for r in caplog.records if "refused: locked" in r.getMessage()]
        assert 1 <= len(said) <= 20

    @pytest.mark.parametrize(
        ("sql", "refusal"),
        [
            ("UPDATE dashboard_login_guard SET failures = 5", "five_failures_lock"),
            ("UPDATE dashboard_login_guard SET failures = -1", "five_failures_lock"),
            ("DELETE FROM dashboard_login_guard", "permission denied"),
            ("INSERT INTO dashboard_login_guard (id, failures) VALUES (2, 0)", "permission denied"),
            ("UPDATE dashboard_enrolment SET attempts = 5", "five_attempts_end_it"),
            ("UPDATE dashboard_enrolment SET expires_at = expires_at", "permission denied"),
            (
                "INSERT INTO dashboard_enrolment"
                " SELECT 2, code_mac, created_at, expires_at, 0 FROM dashboard_enrolment",
                "one_row",
            ),
            (
                "INSERT INTO dashboard_enrolment SELECT 1, code_mac, created_at,"
                " created_at + interval '601 seconds', 0 FROM dashboard_enrolment",
                "ten_minutes",
            ),
        ],
    )
    async def test_the_database_holds_the_bounds_as_well(
        self, site: Site, factory: Factory, sql: str, refusal: str
    ) -> None:
        """Whatever the code does: nine services share this database login."""
        await site.login.mint_enrolment_code()
        with pytest.raises(DBAPIError, match=refusal):
            await _run(factory, sql)

    async def test_a_right_code_in_a_crowd_works_once(self, build: Callable[[], Site]) -> None:
        one, two = build(), build()
        code = one.code()
        replies = await asyncio.gather(
            *(s.browser().sign_in_with_code(code) for s in (one, two) * 4)
        )
        assert Counter(r.status for r in replies)[204] == 1

    async def test_a_used_code_is_refused_after_a_restart(self, build: Callable[[], Site]) -> None:
        site = build()
        assert await _open(site)
        assert not await _open(build())
        site.clock.advance(seconds=29)
        assert not await _open(build(), site.code(steps=-1))
        site.clock.advance(seconds=30)
        assert await _open(build())


class TestASession:
    """AC3."""

    async def test_it_ends_twelve_hours_after_it_began_however_much_it_is_used(
        self, site: Site
    ) -> None:
        browser = site.browser()
        await browser.sign_in_with_code(site.code())
        for _ in range(11):
            site.clock.advance(hours=1)
            assert (await browser.get("/")).status == 200
        site.clock.advance(minutes=59, seconds=59)
        assert (await browser.get("/")).status == 200
        site.clock.advance(seconds=1)
        assert (await browser.get("/")).status == 303
        assert browser.signed_in, "the browser still sends it: the server refuses it"

    async def test_a_login_makes_a_new_one_and_ends_the_old(self, site: Site) -> None:
        browser = await site.owner()
        old = browser.cookies[SESSION_COOKIE]
        site.clock.advance(seconds=30)
        await _sign_in_again(site, browser)
        new = browser.cookies[SESSION_COOKIE]
        assert new != old
        assert (await browser.get("/")).status == 200
        browser.cookies[SESSION_COOKIE] = old
        assert (await browser.get("/")).status == 303

    async def test_a_cookie_planted_before_login_is_not_adopted(self, site: Site) -> None:
        """Session fixation: the attacker knows the value the browser arrives with."""
        planted = "f" * 43
        browser = site.browser()
        browser.cookies[SESSION_COOKIE] = planted
        assert (await browser.sign_in_with_code(site.code())).status == 204
        assert browser.cookies[SESSION_COOKIE] != planted
        browser.cookies[SESSION_COOKIE] = planted
        assert (await browser.get("/")).status == 303

    async def test_signing_out_ends_it_on_the_server(self, site: Site) -> None:
        browser, other = await site.owner(), await site.owner()
        kept = browser.cookies[SESSION_COOKIE]
        await browser.get("/")
        assert (await browser.post_form("/logout")).status == 204
        browser.cookies[SESSION_COOKIE] = kept
        assert (await browser.get("/")).status == 303
        assert (await other.get("/")).status == 200, "control: only that one"

    async def test_it_survives_a_restart(self, build: Callable[[], Site]) -> None:
        cookies = (await build().owner()).cookies
        browser = build().browser()
        browser.cookies = dict(cookies)
        assert (await browser.get("/")).status == 200

    async def test_the_database_holds_nothing_that_opens_a_page(
        self, site: Site, factory: Factory
    ) -> None:
        token = (await site.owner()).cookies[SESSION_COOKIE]
        stored = bytes(await _value(factory, "SELECT token_mac FROM dashboard_session"))
        assert stored != hashlib.sha256(token.encode()).digest()
        thief = site.browser()
        for guess in (stored.hex(), stored.hex()[:43]):
            thief.cookies[SESSION_COOKIE] = guess
            assert (await thief.get("/")).status == 303

    async def test_another_service_cannot_write_itself_a_session(
        self, site: Site, factory: Factory
    ) -> None:
        """Every service has this database login. It can INSERT; it has no key."""
        token = "t" * 43
        for mac in (hashlib.sha256(token.encode()).digest(), token.encode()[:32]):
            await _run(
                factory,
                "INSERT INTO dashboard_session VALUES (:mac, 'totp', :at, :end, :mac)",
                mac=mac,
                at=site.clock.now,
                end=site.clock.now + dt.timedelta(hours=12),
            )
        browser = site.browser()
        browser.cookies[SESSION_COOKIE] = token
        assert (await browser.get("/")).status == 303

    async def test_a_new_key_signs_everyone_out(self, site: Site, factory: Factory) -> None:
        passkey = await site.enrolled()
        cookies = (await site.owner()).cookies
        rekeyed = Site(factory, clock=site.clock, seed=site.seed, key=fresh_key())
        browser = rekeyed.browser()
        browser.cookies = dict(cookies)
        assert (await browser.get("/")).status == 303
        assert (await rekeyed.browser().sign_in_with_passkey(passkey)).status == 401

    async def test_the_database_refuses_a_longer_one(self, site: Site, factory: Factory) -> None:
        now = site.clock.now
        insert = "INSERT INTO dashboard_session VALUES (:mac, 'totp', :at, :end, :mac)"
        with pytest.raises(DBAPIError, match="absolute_12_hours"):
            await _run(
                factory, insert, mac=b"m" * 32, at=now, end=now + dt.timedelta(hours=12, seconds=1)
            )
        with pytest.raises(DBAPIError, match="permission denied"):
            await _run(factory, "UPDATE dashboard_session SET expires_at = now()")

    async def test_ended_rows_are_cleared_at_the_next_login(
        self, site: Site, factory: Factory
    ) -> None:
        for _ in range(3):
            await site.owner()
        site.clock.advance(hours=12)
        await site.owner()
        assert await _value(factory, "SELECT count(*) FROM dashboard_session") == 1


class TestWhatTheSharedDatabaseLoginCanDo:
    """Nine services have it. What each could write, against what api-server reads."""

    async def _put_back(self, factory: Factory, **changed: str) -> None:
        """The one session's row, deleted and written again with other values."""
        async with unit_of_work(factory) as db:
            await db.execute(text("CREATE TEMP TABLE kept AS SELECT * FROM dashboard_session"))
            await db.execute(text("DELETE FROM dashboard_session"))
            for column, value in changed.items():
                await db.execute(text(f"UPDATE kept SET {column} = {value}"))
            await db.execute(text("INSERT INTO dashboard_session SELECT * FROM kept"))
            await db.execute(text("DROP TABLE kept"))

    @pytest.mark.parametrize(
        "changed",
        [
            {"expires_at": "expires_at + interval '1 day'", "created_at": "created_at + '1 day'"},
            {"expires_at": "expires_at - interval '1 second'"},
            {"created_at": "created_at + interval '1 microsecond'"},
            {"method": "'passkey'"},
            {"token_mac": "decode(repeat('ab', 32), 'hex')"},
        ],
        ids=["prolonged", "end", "beginning", "method", "another-token"],
    )
    async def test_a_session_with_other_facts_is_not_one(
        self,
        site: Site,
        factory: Factory,
        changed: dict[str, str],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        browser = await site.owner()
        await self._put_back(factory, **changed)
        site.clock.advance(minutes=1, days=1 if "1 day" in str(changed) else 0)
        assert (await browser.get("/")).status == 303
        if "token_mac" not in changed:
            assert "was not written by api-server as it stands" in caplog.text

    async def test_nor_is_one_with_the_facts_of_another(self, site: Site, factory: Factory) -> None:
        """A browser that signed in an hour ago is given the later end of a new one."""
        old = await site.owner()
        site.clock.advance(hours=1)
        new = await site.owner()
        await self._put_back(
            factory,
            seal="(SELECT seal FROM kept ORDER BY created_at DESC LIMIT 1)",
            created_at="(SELECT max(created_at) FROM kept)",
            expires_at="(SELECT max(expires_at) FROM kept)",
        )
        assert (await old.get("/")).status == 303
        assert (await new.get("/")).status == 200, "control"

    async def test_a_changed_row_is_a_few_lines_however_often_it_is_shown(
        self, site: Site, factory: Factory, caplog: pytest.LogCaptureFixture
    ) -> None:
        browser = await site.owner()
        await self._put_back(factory, seal="decode(repeat('ab', 32), 'hex')")
        for _ in range(3 * BURST):
            assert (await browser.get("/")).status == 303
        said = [r for r in caplog.records if "was not written by api-server" in r.getMessage()]
        assert len(said) == BURST

    async def test_an_enrolment_code_with_another_end_is_not_one(
        self, site: Site, factory: Factory
    ) -> None:
        """A code that was used, and its row put back with a new end."""
        code = (await site.login.mint_enrolment_code()).reveal()
        kept = await _rows(factory, "SELECT * FROM dashboard_enrolment")
        browser = await site.owner()
        assert (await browser.add_passkey(site.passkey(), code, "phone")).status == 204
        put_back = "INSERT INTO dashboard_enrolment VALUES (:id, :code_mac, :c, :e, :attempts)"
        now = site.clock()
        facts = {"id": 1, "code_mac": kept[0]["code_mac"], "attempts": 0}
        later = {"c": now, "e": now + dt.timedelta(minutes=10)}
        await _run(factory, put_back, **facts, **later)
        assert (await browser.add_passkey(site.passkey(), code, "thief")).status == 400
        # Accepted (ADR-0002): as it was, it is good until its own end.
        await _run(factory, "DELETE FROM dashboard_enrolment")
        was = {"c": kept[0]["created_at"], "e": kept[0]["expires_at"]}
        await _run(factory, put_back, **facts, **was)
        assert (await browser.add_passkey(site.passkey(), code, "again")).status == 204

    async def test_accepted_the_count_of_a_passkey_and_of_wrong_codes(
        self, site: Site, factory: Factory
    ) -> None:
        """Neither has a seal: a cloned key's old counter passes, and guessing at an
        enrolment code starts again."""
        passkey = await site.enrolled()
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 204
        behind = {"count": 1}
        assert (await site.browser().sign_in_with_passkey(passkey, **behind)).status == 401
        await _run(factory, "UPDATE dashboard_passkey SET sign_count = 0")
        assert (await site.browser().sign_in_with_passkey(passkey, **behind)).status == 204
        code = (await site.login.mint_enrolment_code()).reveal()
        browser = await site.owner()
        for _ in range(2 * MAX_ENROLMENT_ATTEMPTS):
            await _run(factory, "UPDATE dashboard_enrolment SET attempts = 0")
            assert (await browser.add_passkey(site.passkey(), "AAAAA-AAAAA", "x")).status == 400
        assert (await browser.add_passkey(site.passkey(), code, "phone")).status == 204

    async def test_accepted_the_same_row_put_back_is_the_same_session(
        self, site: Site, factory: Factory
    ) -> None:
        """ADR-0002: signing out does not hold against this login, until the twelve
        hours are over. Nor do the other three below. A story takes it away."""
        browser = await site.owner()
        await self._put_back(factory)
        assert (await browser.get("/")).status == 200
        site.clock.advance(hours=12)
        assert (await browser.get("/")).status == 303

    async def test_accepted_the_lock_the_used_code_and_a_revoked_passkey(
        self, site: Site, factory: Factory
    ) -> None:
        passkey = await site.enrolled()
        kept = await _rows(factory, "SELECT * FROM dashboard_passkey")
        await site.login.revoke_passkey((await site.login.passkeys())[0].fingerprint)
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 401, "control"
        await _run(
            factory,
            "INSERT INTO dashboard_passkey VALUES (:credential_id, :public_key, :sign_count,"
            " :label, :seal, :created_at, :last_used_at)",
            **kept[0],
        )
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 204
        await _fail(site, 5)
        assert not await _open(site), "control: locked"
        await _run(
            factory, "UPDATE dashboard_login_guard SET locked_until = NULL, last_totp_step = NULL"
        )
        assert await _open(site), "a code that was used, while locked"


class TestAWrongClock:
    async def test_an_answer_does_not_come_back_with_it(
        self, factory: Factory, clock: Clock
    ) -> None:
        """Ahead and back again: what was answered in between is still remembered."""
        site = Site(
            factory, clock=clock, seed=fresh_seed(), key=fresh_key(), monotonic=time.monotonic
        )
        passkey = await site.enrolled(counts=False)
        challenge = site.login.passkey_options("b")
        answer = passkey.sign(challenge)

        async def signs_in(answer: Any) -> bool:
            done = await site.login.with_passkey(answer, browser="b", previous=None, client="c")
            return isinstance(done, SignedIn)

        assert await signs_in(answer)
        clock.advance(minutes=3)
        assert await signs_in(passkey.sign(site.login.passkey_options("b"))), "control"
        clock.advance(minutes=-3)
        assert not await signs_in(answer)

    """A host's clock can be a day ahead and then be put right."""

    @pytest.mark.parametrize("by", ["heartbeat", "login"])
    async def test_a_session_from_the_future_never_opens_a_page(self, site: Site, by: str) -> None:
        passkey = await site.enrolled()
        site.clock.advance(days=1)
        browser = await site.owner()
        assert (await browser.get("/")).status == 200, "control: the clock is what it is"
        site.clock.advance(days=-1)
        assert (await browser.get("/")).status == 303
        # Nor when that time has come round, twenty-four hours after the login.
        if by == "heartbeat":
            await site.login.check()
            ended = site.records[-1]
            assert (ended.outcome, ended.reason_code) == ("ENDED", "CLOCK_WAS_AHEAD")
            assert ended.payload == {"sessions": "1"}
            said = len(site.records)
            await site.login.check()
            assert len(site.records) == said, "control: a heartbeat that ends none"
        else:
            assert (await site.browser().sign_in_with_passkey(passkey)).status == 204
        site.clock.advance(days=1, minutes=1)
        assert (await browser.get("/")).status == 303

    @pytest.mark.parametrize("by", ["heartbeat", "attempt"])
    async def test_a_lock_from_the_future_is_one_of_fifteen_minutes(
        self, site: Site, by: str
    ) -> None:
        site.clock.advance(days=1)
        await _fail(site, 5)
        site.clock.advance(days=-1)
        page = await site.browser().get("/login")
        assert "Login is locked until 24 Dec 2026, 08:15 IST." in page.text
        if by == "heartbeat":
            await site.login.check()
        else:
            assert not await _open(site)
        site.clock.advance(minutes=14, seconds=59)
        assert not await _open(site), "it is a lock, though its end was wrong"
        site.clock.advance(seconds=1)
        assert await _open(site)

    async def test_an_enrolment_code_from_the_future_is_none(self, site: Site) -> None:
        """It would have been good for a day and ten minutes."""
        browser = await site.owner()
        site.clock.advance(days=1)
        code = (await site.login.mint_enrolment_code()).reveal()
        site.clock.advance(days=-1)
        assert (await browser.add_passkey(site.passkey(), code, "phone")).status == 400
        code = (await site.login.mint_enrolment_code()).reveal()
        assert (await browser.add_passkey(site.passkey(), code, "phone")).status == 204, "control"

    async def test_a_used_code_holds_back_every_code_until_its_time_and_no_passkey(
        self, site: Site
    ) -> None:
        """What DEPLOYMENT says to do about it."""
        passkey = await site.enrolled()
        site.clock.advance(days=1)
        assert await _open(site)
        site.clock.advance(days=-1)
        assert not await _open(site)
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 204


class TestAPasskeyLogin:
    async def _signed(self, site: Site, passkey: Any) -> tuple[Browser, dict[str, Any]]:
        browser = site.browser()
        await browser.open_login()
        options = (await browser.post_json("/login/passkey/options", {})).json()
        return browser, passkey.sign(options)

    async def test_a_stranger_cannot_push_out_the_owners_challenge(self, site: Site) -> None:
        """They may open the login page and ask as often as they like."""
        passkey = await site.enrolled()
        browser, answer = await self._signed(site, passkey)
        stranger = site.browser()
        for _ in range(100):
            await stranger.open_login()
            assert (await stranger.post_json("/login/passkey/options", {})).status == 200
            del stranger.cookies[LOGIN_COOKIE]  # another browser each time
        assert (await browser.post_json("/login/passkey", answer)).status == 204

    async def test_an_answer_works_once(self, site: Site) -> None:
        browser, answer = await self._signed(site, await site.enrolled())
        assert (await browser.post_json("/login/passkey", answer)).status == 204
        again = site.browser()
        await again.open_login()
        assert (await again.post_json("/login/passkey", answer)).status == 401

    async def test_an_answer_for_another_browser_is_refused(self, site: Site) -> None:
        _, answer = await self._signed(site, await site.enrolled())
        thief = site.browser()
        await thief.open_login()
        await thief.post_json("/login/passkey/options", {})
        assert (await thief.post_json("/login/passkey", answer)).status == 401

    async def test_an_answer_too_late_is_refused(self, site: Site) -> None:
        browser, answer = await self._signed(site, await site.enrolled())
        site.clock.advance(minutes=2)
        assert (await browser.post_json("/login/passkey", answer)).status == 401

    async def test_a_cloned_passkey_is_refused(self, site: Site) -> None:
        """The clone's counter is where it was when it was copied."""
        passkey = await site.enrolled()
        for _ in range(3):
            assert (await site.browser().sign_in_with_passkey(passkey)).status == 204
        passkey.count = 1
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 401
        passkey.count = 3  # control: the real one, one further on
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 204

    async def test_a_passkey_another_service_wrote_is_refused_loudly(
        self, site: Site, factory: Factory, caplog: pytest.LogCaptureFixture
    ) -> None:
        planted = await site.enrolled()
        await _run(factory, "DELETE FROM dashboard_passkey")
        await _run(
            factory,
            "INSERT INTO dashboard_passkey VALUES (:id, :key, 0, 'phone', :seal, :at, NULL)",
            id=planted.credential_id,
            key=planted.cose_key(),
            seal=bytes(32),
            at=site.clock.now,
        )
        assert (await site.browser().sign_in_with_passkey(planted)).status == 401
        assert [r.levelno for r in caplog.records if "was not written by" in r.message] == [
            logging.CRITICAL
        ]
        assert [k.genuine for k in await site.login.passkeys()] == [False]

    async def test_a_registered_row_cannot_be_given_another_key(
        self, site: Site, factory: Factory
    ) -> None:
        await site.enrolled()
        with pytest.raises(DBAPIError, match="permission denied"):
            await _run(factory, "UPDATE dashboard_passkey SET public_key = '\\x00'")


class TestAddingAPasskey:
    async def _try(self, site: Site, code: str, **label: str) -> Reply:
        browser = await site.owner()
        return await browser.add_passkey(site.passkey(), code, label.get("label", "phone"))

    async def test_it_needs_a_session_and_a_code_from_the_host(self, site: Site) -> None:
        """The first passkey is not an open door, and neither half opens it alone."""
        code = (await site.login.mint_enrolment_code()).reveal()
        stranger = site.browser()
        await stranger.open_login()
        for path in ("/passkeys/options", "/passkeys"):
            assert (await stranger.post_json(path, {"code": code, "label": "x"})).status == 401
        assert (await self._try(site, "")).status == 400
        assert (await self._try(site, "AAAAA-AAAAA")).status == 400
        assert await site.login.passkeys() == []
        assert (await self._try(site, code)).status == 204  # control
        assert [k.label for k in await site.login.passkeys()] == ["phone"]

    async def test_without_one_minted_nothing_is_accepted(self, site: Site) -> None:
        reply = await self._try(site, "ABCDE-FGHJK")
        assert reply.status == 400
        assert "manage enrol" in reply.text

    async def test_a_code_works_once(self, site: Site) -> None:
        code = (await site.login.mint_enrolment_code()).reveal()
        assert (await self._try(site, code)).status == 204
        assert (await self._try(site, code)).status == 400

    async def test_and_adds_one_passkey_when_two_browsers_have_asked(self, site: Site) -> None:
        """The first step only looks at the code. The second spends it."""
        body = {"code": (await site.login.mint_enrolment_code()).reveal(), "label": "phone"}
        answers = []
        for browser in (await site.owner(), await site.owner()):
            await browser.get("/passkeys")
            options = (await browser.post_json("/passkeys/options", body)).json()
            answers.append((browser, {**body, "credential": site.passkey().register(options)}))
        replies = [await browser.post_json("/passkeys", answer) for browser, answer in answers]
        assert [r.status for r in replies] == [204, 400]
        assert "not accepted" in replies[1].text
        assert len(await site.login.passkeys()) == 1

    async def test_a_code_lasts_ten_minutes(self, site: Site) -> None:
        code = (await site.login.mint_enrolment_code()).reveal()
        browser = await site.owner()
        site.clock.advance(minutes=9, seconds=29)
        asked = await browser.post_json("/passkeys/options", {"code": code, "label": "x"})
        assert asked.status == 403, "control: the token comes with the page"
        await browser.get("/passkeys")
        body = {"code": code, "label": "x"}
        assert (await browser.post_json("/passkeys/options", body)).status == 200
        site.clock.advance(seconds=1)
        assert (await browser.post_json("/passkeys/options", body)).status == 400

    async def test_five_wrong_guesses_end_it(self, site: Site) -> None:
        code = (await site.login.mint_enrolment_code()).reveal()
        for _ in range(5):
            assert (await self._try(site, "AAAAA-AAAAA")).status == 400
        assert (await self._try(site, code)).status == 400

    async def test_control_four_do_not(self, site: Site) -> None:
        code = (await site.login.mint_enrolment_code()).reveal()
        for _ in range(4):
            await self._try(site, "AAAAA-AAAAA")
        # Typed as people type: lower case, a space for the hyphen.
        assert (await self._try(site, code.lower().replace("-", " "))).status == 204

    async def test_a_new_code_replaces_the_old(self, site: Site) -> None:
        old = (await site.login.mint_enrolment_code()).reveal()
        new = (await site.login.mint_enrolment_code()).reveal()
        assert (await self._try(site, old)).status == 400
        assert (await self._try(site, new)).status == 204

    async def test_the_answer_must_be_to_this_browsers_challenge(self, site: Site) -> None:
        code = (await site.login.mint_enrolment_code()).reveal()
        browser, other = await site.owner(), await site.owner()
        for one in (browser, other):
            await one.get("/passkeys")
        body = {"code": code, "label": "phone"}
        options = (await browser.post_json("/passkeys/options", body)).json()
        answer = {**body, "credential": site.passkey().register(options)}
        assert (await other.post_json("/passkeys", answer)).status == 400
        assert (await browser.post_json("/passkeys", answer)).status == 204

    async def test_an_answer_that_does_not_verify_adds_nothing(self, site: Site) -> None:
        code = (await site.login.mint_enrolment_code()).reveal()
        browser = await site.owner()
        await browser.get("/passkeys")
        body = {"code": code, "label": "phone"}
        for credential in (None, 7, {}, {"rawId": "AAAA"}):
            await browser.post_json("/passkeys/options", body)
            reply = await browser.post_json("/passkeys", {**body, "credential": credential})
            assert (reply.status, "same code" in reply.text) == (400, True)
        options = (await browser.post_json("/passkeys/options", body)).json()
        answer = site.passkey().register(options, verified=False)
        reply = await browser.post_json("/passkeys", {**body, "credential": answer})
        assert (reply.status, "did not verify" in reply.text) == (400, True)
        assert await site.login.passkeys() == []

    @pytest.mark.parametrize("label", ["", " ", "<b>", "a" * 65, "line\nbreak", "फ़ोन", "-x"])
    async def test_a_label_is_plain_text(self, site: Site, label: str) -> None:
        code = (await site.login.mint_enrolment_code()).reveal()
        reply = await self._try(site, code, label=label)
        assert (reply.status, "Name the device" in reply.text) == (400, True)
        # Asked of the second step too, which a client can reach on its own.
        with pytest.raises(EnrolmentRefusedError, match="not accepted"):
            await site.login.enrol({}, code=code, label=label, browser="b", client="c")

    async def test_one_passkey_is_registered_once_and_ten_at_most(self, site: Site) -> None:
        passkey = await site.enrolled()
        code = (await site.login.mint_enrolment_code()).reveal()
        reply = await (await site.owner()).add_passkey(passkey, code, "again")
        assert "registered already" in reply.text
        for _ in range(MAX_PASSKEYS - 1):
            await site.enrolled()
        # At the first step: at the second, the phone has stored one that never works.
        browser = await site.owner()
        await browser.get("/passkeys")
        body = {"code": (await site.login.mint_enrolment_code()).reveal(), "label": "eleventh"}
        reply = await browser.post_json("/passkeys/options", body)
        assert (reply.status, "Too many passkeys" in reply.text) == (400, True)

    async def test_the_last_place_is_not_given_twice(self, site: Site) -> None:
        """Two browsers can each have asked while one place was left."""
        for _ in range(MAX_PASSKEYS - 1):
            await site.enrolled()
        late = await site.owner()
        await late.get("/passkeys")
        code = (await site.login.mint_enrolment_code()).reveal()
        asked = await late.post_json("/passkeys/options", {"code": code, "label": "late"})
        assert asked.status == 200
        assert (await self._try(site, code)).status == 204
        answer = {
            "code": (await site.login.mint_enrolment_code()).reveal(),
            "label": "late",
            "credential": site.passkey().register(asked.json()),
        }
        assert "Too many passkeys" in (await late.post_json("/passkeys", answer)).text
        assert len(await site.login.passkeys()) == MAX_PASSKEYS

    async def test_only_the_host_mints(self, site: Site) -> None:
        """No page does: a stolen session must not be able to make itself permanent."""
        browser = await site.owner()
        await browser.get("/passkeys")
        for path in ("/enrol", "/passkeys/code", "/passkeys/enrol"):
            assert (await browser.post_json(path, {})).status in (404, 405)


class TestFromTheHost:
    async def _manage(self, site: Site, command: str, **facts: str) -> int:
        return await manage.run(Namespace(command=command, **facts), site.login)

    async def test_enrol_list_and_revoke(
        self, site: Site, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert await self._manage(site, "enrol") == 0
        code = capsys.readouterr().out.split()[0]
        passkey = site.passkey()
        assert (await (await site.owner()).add_passkey(passkey, code, "phone")).status == 204
        await self._manage(site, "passkeys")
        listed = capsys.readouterr().out
        assert "phone  registered 24 Dec 2026 08:00 IST, never used" in listed
        phone = site.browser()
        await phone.sign_in_with_passkey(passkey)
        await self._manage(site, "passkeys")
        assert "last used 24 Dec 2026 08:00 IST" in capsys.readouterr().out

        assert await self._manage(site, "revoke", id="000000000000") == 1
        assert (await phone.get("/")).status == 200, "control: nothing was revoked"
        assert await self._manage(site, "revoke", id=listed.split()[0]) == 0
        assert (await phone.get("/")).status == 303, "the lost phone is signed out"
        assert (await site.browser().sign_in_with_passkey(passkey)).status == 401

    @pytest.mark.parametrize(
        "moment", ["DELETE FROM dashboard_passkey", "DELETE FROM dashboard_session", "COMMIT"]
    )
    async def test_revoking_ends_a_session_the_phone_opens_meanwhile(
        self, site: Site, factory: Factory, moment: str
    ) -> None:
        """The thief's phone signs in at each step of the owner's ``revoke``."""
        passkey = await site.enrolled(counts=False)  # one that reports no counter
        await site.browser().sign_in_with_passkey(passkey)
        phone, signing_in = site.browser(), []
        engine = factory.kw["bind"].sync_engine

        def let_the_phone_in(*_args: object) -> None:
            if not signing_in:
                signing_in.append(asyncio.ensure_future(phone.sign_in_with_passkey(passkey)))
                await_only(asyncio.wait(signing_in, timeout=1))

        def before_a_statement(_c: Any, _u: Any, statement: str, *_rest: object) -> None:
            if statement.startswith(moment):
                let_the_phone_in()

        event.listen(engine, "before_cursor_execute", before_a_statement)
        if moment == "COMMIT":
            event.listen(engine, "commit", let_the_phone_in)
        wanted = login_module.fingerprint(passkey.credential_id)
        assert await site.login.revoke_passkey(wanted) is Revoked.REMOVED
        assert signing_in, "control: the phone tried at that moment"
        await asyncio.wait_for(signing_in[0], 10)
        assert await site.login.passkeys() == []
        assert (await phone.get("/")).status == 303

    def test_as_a_process_over_the_real_tables(
        self, site: Site, deployed_database: dict[str, str], tmp_path: Path
    ) -> None:
        """As the owner types it: its own event loop, engine and audit writer."""
        env = {
            **os.environ,
            "DATABASE_URL": deployed_database["svc"],
            "ALGOTRADER_DATA_DIR": str(tmp_path),
            "DASHBOARD_HOSTNAME": "dash.example.test",
            "DASHBOARD_WIREGUARD_ADDRESS": "10.8.0.1",
            "DASHBOARD_TLS_DIR": "not/read/here",
            "DASHBOARD_SESSION_SECRET": fresh_key().reveal(),
            "DASHBOARD_TOTP_SECRET": fresh_seed().reveal(),
        }
        done = subprocess.run(
            [sys.executable, "-m", "algotrader.api.manage", "enrol"],
            cwd=Path(__file__).resolve().parents[2],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        assert re.match(r"[2-9A-Z]{5}-[2-9A-Z]{5}\n", done.stdout)
        assert done.stderr == ""

    async def test_end_sessions(self, site: Site, capsys: pytest.CaptureFixture[str]) -> None:
        browsers = [await site.owner(), await site.owner()]
        assert await self._manage(site, "end-sessions") == 0
        assert capsys.readouterr().out == "2 session(s) ended\n"
        assert [(await b.get("/")).status for b in browsers] == [303, 303]

    async def test_new_secrets_are_ones_the_login_takes(self, factory: Factory) -> None:
        lines = dict(
            line.split("=", 1) for line in manage.new_secrets().splitlines() if "SECRET=" in line
        )
        seed = SecretString(lines["DASHBOARD_TOTP_SECRET"])
        site = Site(
            factory,
            clock=Clock(),
            seed=seed,
            key=SecretString(lines["DASHBOARD_SESSION_SECRET"]),
        )
        assert await _open(site)
        assert manage.new_secrets() != manage.new_secrets()


class TestWhenTheDatabaseCannotAnswer:
    async def test_no_page_and_no_login(self, build: Callable[[], Site], clock: Clock) -> None:
        site = build()
        browser = await site.owner()
        engine = create_engine_from_url(
            "postgresql+psycopg://nobody@127.0.0.1:1/nothing", connect_timeout_seconds=1
        )
        try:
            down = Site(
                create_session_factory(engine), clock=clock, seed=site.seed, key=fresh_key()
            )
            lost = down.browser()
            lost.cookies = dict(browser.cookies)
            assert (await lost.get("/")).status == 503
            assert (await lost.get("/login")).status == 503
            # What cannot be a session is refused without asking.
            lost.cookies[SESSION_COOKIE] = "not-one-of-ours"
            assert (await lost.get("/")).status == 303
            stranger = down.browser()
            stranger.cookies[LOGIN_COOKIE] = "b" * 43
            stranger.csrf = down.keyring.login_csrf_token("b" * 43)
            reply = await stranger.post_form("/login/totp", code=site.code())
            assert reply.status == 503
            assert not stranger.signed_in
        finally:
            await dispose(engine)

    async def test_a_missing_guard_row_is_not_a_count_of_zero(
        self, site: Site, deployed_database: dict[str, str]
    ) -> None:
        owner = deployed_database["owner"].replace("postgresql+psycopg://", "postgresql://")
        with psycopg.connect(owner) as conn:
            conn.execute("DELETE FROM dashboard_login_guard")
            conn.commit()
        with pytest.raises(LoginStoreError, match="run the migrations"):
            await site.login.with_totp(site.code(), previous=None, client="c")
        assert (await site.browser().get("/login")).status == 503

    async def test_a_store_that_hangs_is_a_refusal_in_bounded_time(
        self, site: Site, factory: Factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        browser = site.browser()
        await browser.open_login()
        with monkeypatch.context() as hurried:
            hurried.setattr(login_module, "DATABASE_SECONDS", 0.3)
            async with unit_of_work(factory) as db:
                await db.execute(text("SELECT 1 FROM dashboard_login_guard FOR UPDATE"))
                asked = browser.post_form("/login/totp", code=site.code())
                assert (await asyncio.wait_for(asked, 5)).status == 503
                with pytest.raises(TimeoutError):  # what the heartbeat asks
                    await asyncio.wait_for(site.login.check(), 5)
                assert await site.login.locked_until() is None, "though a page is served"
        await site.login.check()
        assert await _open(site), "control: once the row is free, the same code works"

    async def test_and_so_is_a_queue_behind_it(
        self, site: Site, factory: Factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Twenty waiting in turn, each for as long as one may, would be six seconds."""
        monkeypatch.setattr(login_module, "DATABASE_SECONDS", 0.3)
        async with unit_of_work(factory) as db:
            await db.execute(text("SELECT 1 FROM dashboard_login_guard FOR UPDATE"))
            attempts = [
                site.login.with_totp("000000", previous=None, client="c") for _ in range(20)
            ]
            ended = await asyncio.wait_for(asyncio.gather(*attempts, return_exceptions=True), 3)
        assert {type(one) for one in ended} == {TimeoutError}

    async def test_the_wait_for_a_turn_is_bounded_by_itself(
        self, site: Site, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Whoever has the turn gives it back at their own limit. This does not rest on it."""
        monkeypatch.setattr(login_module, "DATABASE_SECONDS", 0.3)
        await site.login._turn.acquire()
        waiting = asyncio.create_task(site.login.with_totp("000000", previous=None, client="c"))
        ended, _ = await asyncio.wait({waiting}, timeout=3)
        assert ended and isinstance(waiting.exception(), TimeoutError)
        site.login._turn.release()
        assert (await _fail(site))[0].status == 401, "control: with a turn it is judged"

    async def test_and_the_visit_has_what_the_wait_left_of_the_limit(
        self, site: Site, factory: Factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(login_module, "DATABASE_SECONDS", 2.0)
        loop = asyncio.get_running_loop()
        async with unit_of_work(factory) as db:
            await db.execute(text("SELECT 1 FROM dashboard_login_guard FOR UPDATE"))
            await site.login._turn.acquire()
            began = loop.time()
            asked = asyncio.create_task(site.login.with_totp("000000", previous=None, client="c"))
            await asyncio.sleep(1.5)
            site.login._turn.release()
            with pytest.raises(TimeoutError):
                await asked
            assert 1.9 < loop.time() - began < 3.0, "two seconds in all, not three and a half"

    async def test_a_crowd_does_not_make_the_service_look_degraded(self, site: Site) -> None:
        """The heartbeat asks what an attempt would meet. It does not queue with them."""
        crowd = [
            asyncio.create_task(site.login.with_totp("000000", previous=None, client="c"))
            for _ in range(100)
        ]
        await asyncio.sleep(0.02)
        await site.login.check()
        judged = sum(one.done() for one in crowd)
        await asyncio.wait_for(asyncio.gather(*crowd, return_exceptions=True), 30)
        assert judged < 50, f"it waited for {judged} of 100"

    async def test_and_so_is_a_page(
        self, site: Site, factory: Factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A page makes no attempt, so the limit on attempts is not the one it meets."""
        browser = await site.owner()
        with monkeypatch.context() as hurried:
            hurried.setattr(login_module, "DATABASE_SECONDS", 0.3)
            async with unit_of_work(factory) as db:
                await db.execute(text("LOCK TABLE dashboard_session IN ACCESS EXCLUSIVE MODE"))
                for path in ("/", "/passkeys", "/login"):
                    assert (await asyncio.wait_for(browser.get(path), 3)).status == 503, path
        assert (await browser.get("/")).status == 200, "control: once it is free"


class TestAConnectionThatIsDead:
    """Both ends think it is open and nothing is carried: not a refusal, not an end."""

    @pytest.fixture
    async def cable(self, deployed_database: dict[str, str]) -> AsyncIterator[Cable]:
        cable = Cable(deployed_database["svc"])
        await cable.plug()
        yield cable
        await cable.pull()

    @pytest.fixture(params=[1.0, None], ids=["as the service opens it", "with no options"])
    async def engine(
        self,
        request: pytest.FixtureRequest,
        cable: Cable,
        factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> AsyncIterator[AsyncEngine]:
        """The limit must not rest on what the connection was opened with."""
        monkeypatch.setenv("DATABASE_URL", cable.url)
        engine = create_engine(DatabaseConfig(), answer_within=request.param)
        yield engine
        await dispose(engine)

    async def test_it_costs_one_attempt_and_is_thrown_away(
        self, engine: AsyncEngine, cable: Cable, clock: Clock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        site = Site(create_session_factory(engine), clock=clock, seed=fresh_seed(), key=fresh_key())
        await site.login.check()
        assert cable.kill_open() == 1, "control: it is the one in the pool"
        with monkeypatch.context() as hurried:
            hurried.setattr(login_module, "DATABASE_SECONDS", 1.0)
            with pytest.raises(TimeoutError, match="no answer within"):
                await asyncio.wait_for(site.login.check(), 3)
        # Its turn is over, whatever has become of the connection.
        assert await asyncio.wait_for(_open(site), 10)
        async with asyncio.timeout(5):  # closed at the socket
            while not cable.lines[0].client_left:
                await asyncio.sleep(0.01)
        pool = engine.pool
        assert isinstance(pool, QueuePool)
        kept = [line for line in cable.lines if not line.client_left]
        assert {line.dead for line in kept} == {False}
        assert pool.checkedout() == 0
        # A record that lost its connection may lie in the pool, empty: whoever
        # takes it connects anew. Those with a connection are the ones left open.
        records = [pool._pool.get_nowait() for _ in range(pool.checkedin())]
        for one in records:
            pool._pool.put_nowait(one)
        assert sum(one.dbapi_connection is not None for one in records) == len(kept)

    @pytest.mark.parametrize("engine", [3.0], indirect=True)
    async def test_one_that_dies_holding_the_row_does_not_keep_it(
        self,
        engine: AsyncEngine,
        cable: Cable,
        factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The server is not told that the client went. It has to notice, in the
        three seconds that this engine asked for."""

        class Dies(Clock):
            armed = False

            def __call__(self) -> dt.datetime:
                if self.armed:
                    cable.kill_open()  # it is read once the row is locked
                return super().__call__()

        seed, key, dies = fresh_seed(), fresh_key(), Dies()
        dying = Site(create_session_factory(engine), clock=dies, seed=seed, key=key)
        await dying.login.check()
        dies.armed = True
        with monkeypatch.context() as hurried:
            hurried.setattr(login_module, "DATABASE_SECONDS", 1.0)
            with pytest.raises(TimeoutError):
                await dying.login.with_totp("000000", previous=None, client="c")
        holding = "SELECT count(*) FROM pg_stat_activity WHERE state = 'idle in transaction'"
        assert await _value(factory, holding) == 1, "control: the server believes it is there"
        assert await _open(Site(factory, clock=Clock(), seed=seed, key=key))

    @pytest.mark.parametrize("engine", [5.0], indirect=True)
    async def test_the_kernel_and_the_server_are_told_to_notice(self, engine: AsyncEngine) -> None:
        async with engine.connect() as conn:
            raw = (await conn.get_raw_connection()).driver_connection
            assert raw is not None
            asked = raw.info.get_parameters()
            settings = [
                (await conn.execute(text(f"SHOW {name}"))).scalar()
                for name in ("idle_in_transaction_session_timeout", "statement_timeout")
            ]
        assert (asked["connect_timeout"], asked["tcp_user_timeout"]) == ("5", "3000")
        assert asked.get("keepalives", "1") == "1", "libpq leaves out what is its default"
        assert [asked[f"keepalives_{n}"] for n in ("idle", "interval", "count")] == ["5", "2", "3"]
        assert settings == ["5s", "30s"], "and the one every service has is still there"

    async def test_work_that_misses_the_word_to_stop_commits_nothing(
        self, site: Site, factory: Factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The driver can take the first cancellation for its own. The caller has
        been refused by then, so what the work goes on to do must not count."""
        went_on = asyncio.Event()

        async def work(db: AsyncSession) -> None:
            await db.execute(text("UPDATE dashboard_login_guard SET failures = 4"))
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(60)
            went_on.set()

        with monkeypatch.context() as hurried:
            hurried.setattr(login_module, "DATABASE_SECONDS", 0.5)
            with pytest.raises(TimeoutError):
                await site.login._visit(work)
        await asyncio.wait_for(went_on.wait(), 5)
        await site.login.check()  # behind it: the row is free once it has ended
        assert await _value(factory, "SELECT failures FROM dashboard_login_guard") == 0
        await site.login._visit(
            lambda db: db.execute(text("UPDATE dashboard_login_guard SET failures = 4"))
        )
        assert await _value(factory, "SELECT failures FROM dashboard_login_guard") == 4, "control"


class TestAnActNobodyCanSayWasDone:
    """The server carries out the COMMIT, and its answer is lost (second review, N1):
    a disk that was slow to sync, or a connection that died between the two."""

    @pytest.fixture
    async def cable(self, deployed_database: dict[str, str]) -> AsyncIterator[Cable]:
        cable = Cable(deployed_database["svc"])
        await cable.plug()
        yield cable
        await cable.pull()

    @pytest.fixture
    async def frail(
        self, cable: Cable, factory: Factory, clock: Clock, tmp_path: Path
    ) -> AsyncIterator[Site]:
        """A site whose connections go through the cable. Its record goes past it."""
        engine = create_engine_from_url(cable.url)
        audit = AheadWriter(factory, directory=tmp_path / "kept", insert_seconds=5)
        yield Site(
            create_session_factory(engine),
            clock=clock,
            seed=fresh_seed(),
            key=fresh_key(),
            audit=audit,
        )
        await dispose(engine)

    async def _lost(
        self, site: Site, cable: Cable, monkeypatch: pytest.MonkeyPatch, act: Awaitable[Any]
    ) -> None:
        """``act`` is given up at the limit, on a connection that carried its COMMIT."""
        with monkeypatch.context() as hurried:
            hurried.setattr(login_module, "DATABASE_SECONDS", 1.0)
            cable.lose_a_commit = True
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(act, 5)
        assert not cable.lose_a_commit, "control: there was a COMMIT"

    async def _entries(self, factory: Factory, site: Site) -> list[tuple[Any, ...]]:
        """What the chain says, once the next heartbeat has been."""
        assert await site.login._audit.land()
        rows = await _rows(
            factory,
            "SELECT outcome, reason_code, payload FROM decision_log"
            " WHERE stage = 'DASHBOARD_LOGIN' ORDER BY seq",
        )
        return [(r["outcome"], r["reason_code"], r["payload"]) for r in rows]

    @pytest.mark.parametrize(
        "what",
        ["code", "wrong code", "passkey", "sign out", "all sessions", "mint", "guess", "enrol"],
    )
    async def test_it_says_so_and_of_what(
        self,
        frail: Site,
        cable: Cable,
        factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        what: str,
    ) -> None:
        site, login = frail, frail.login
        passkey = await site.enrolled(counts=False)
        browser = await site.owner()
        site.clock.advance(seconds=30)
        code = (await login.mint_enrolment_code()).reveal()
        await browser.get("/passkeys")
        asked = await browser.post_json("/passkeys/options", {"code": code, "label": "new"})
        new = site.passkey()
        told = {
            "code": code,
            "label": "new",
            "browser": browser.csrf,
            "client": "c",
        }
        answer = passkey.sign(login.passkey_options("b"))
        acts: dict[str, tuple[Callable[[], Awaitable[Any]], str, str | None, dict[str, str]]] = {
            "code": (
                lambda: login.with_totp(site.code(), previous=None, client="c"),
                "GRANTED",
                None,
                {"method": "totp", "client": "c"},
            ),
            "wrong code": (
                lambda: login.with_totp("000000", previous=None, client="c"),
                "DENIED",
                "WRONG_CODE",
                {"method": "totp", "client": "c"},
            ),
            "passkey": (
                lambda: login.with_passkey(answer, browser="b", previous=None, client="c"),
                "GRANTED",
                None,
                {
                    "method": "passkey",
                    "client": "c",
                    "passkey": login_module.fingerprint(passkey.credential_id),
                },
            ),
            "sign out": (
                lambda: login.sign_out(browser.cookies[SESSION_COOKIE], client="c"),
                "ENDED",
                "SIGNED_OUT",
                {
                    "method": "totp",
                    "client": "c",
                    "signed_in_at": (site.clock() - dt.timedelta(seconds=30)).isoformat(),
                },
            ),
            "all sessions": (login.end_all_sessions, "ENDED", "ALL_SESSIONS", {"sessions": "2"}),
            "mint": (login.mint_enrolment_code, "MINTED", None, {}),
            "guess": (
                lambda: login.enrolment_options(**{**told, "code": "AAAAA-AAAAA"}),
                "DENIED",
                "WRONG_ENROLMENT_CODE",
                {"client": "c", "attempts": "1"},
            ),
            "enrol": (
                lambda: login.enrol(new.register(asked.json()), **told),
                "ENROLLED",
                None,
                {
                    "passkey": login_module.fingerprint(new.credential_id),
                    "label": "new",
                    "client": "c",
                },
            ),
        }
        act, meant, reason, facts = acts[what]
        before = await self._entries(factory, site)
        caplog.clear()
        await self._lost(site, cable, monkeypatch, act())
        said = (await self._entries(factory, site))[len(before) :]
        assert said == [("NOT_KNOWN", reason, {**facts, "meant": meant})]
        (line,) = [r.getMessage() for r in caplog.records if "not known whether" in r.getMessage()]
        assert meant in line and all(value in line for value in facts.values())
        if what == "enrol":
            assert len(await login.passkeys()) == 2, "control: it was done"

    async def test_revoke_run_again_can_say_that_it_is_gone(
        self,
        frail: Site,
        cable: Cable,
        factory: Factory,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        site = frail
        wanted = login_module.fingerprint((await site.enrolled()).credential_id)
        before = await self._entries(factory, site)

        async def revoke(which: str) -> int:
            return await manage.run(Namespace(command="revoke", id=which), site.login)

        await self._lost(site, cable, monkeypatch, revoke(wanted))
        assert await site.login.passkeys() == [], "control: it was done"
        # A session that another service wrote back meanwhile goes with it.
        browser = await site.owner()
        assert await revoke(wanted) == 0
        assert capsys.readouterr().out.startswith("it is gone already; every session has ended\n")
        assert (await browser.get("/")).status == 303
        assert await revoke("0" * 12) == 1, "control: one that never was"
        assert "the audit chain knows of none that had" in capsys.readouterr().err
        said = (await self._entries(factory, site))[len(before) :]
        assert said == [
            ("NOT_KNOWN", "PASSKEY_REVOKED", {"passkey": wanted, "meant": "ENDED"}),
            ("GRANTED", None, {"method": "totp", "client": "10.8.0.2"}),
            ("ENDED", "PASSKEY_GONE", {"passkey": wanted}),
        ]

    async def test_control_one_that_was_refused_before_its_commit_leaves_nothing(
        self, site: Site, factory: Factory, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """It was certainly not done, and there is nothing to doubt."""

        async def refused(db: AsyncSession) -> None:
            db.add(login_module.DashboardLoginGuard(id=2))  # there is one, and its id is 1

        with pytest.raises(DBAPIError):
            await site.login._visit(refused, lambda _: [login_module._entry("X", None)])
        site.clock.advance(seconds=30)
        async with unit_of_work(factory) as db:
            await db.execute(text("SELECT 1 FROM dashboard_login_guard FOR UPDATE"))
            with monkeypatch.context() as hurried:
                hurried.setattr(login_module, "DATABASE_SECONDS", 0.3)
                with pytest.raises(TimeoutError):
                    await site.login.with_totp(site.code(), previous=None, client="c")
        assert site.records == []


#: What the audit chain says of the login since this test began.
_OUTCOMES = (
    "SELECT outcome FROM decision_log WHERE stage = 'DASHBOARD_LOGIN'"
    " AND ts > (SELECT min(created_at) FROM dashboard_session) ORDER BY seq"
)

_SIGNS_IN = """
import asyncio, os, sys
from algotrader.api import login
from algotrader.common.audit_ahead import AheadWriter
from algotrader.common.db.engine import create_engine_from_url, create_session_factory
from algotrader.common.db.eventloop import configure_event_loop_policy
from tests.dashboard import Clock, Site, fresh_key, fresh_seed

async def main():
    login.DATABASE_SECONDS = 2.0
    factory = create_session_factory(create_engine_from_url(os.environ["DATABASE_URL"]))
    audit = AheadWriter(factory, directory=os.environ["BUFFER"], insert_seconds=5)
    if sys.argv[1] == "after its COMMIT":
        audit.settle = lambda *_, **__: os._exit(9)
    now = Clock(login._utc_now())
    site = Site(factory, clock=now, seed=fresh_seed(), key=fresh_key(), audit=audit)
    reply = await site.browser().sign_in_with_code(site.code())
    print("signed in:", reply.status, flush=True)
    await asyncio.sleep(60)

configure_event_loop_policy()
asyncio.run(main())
"""


class TestTheRecord:
    async def test_each_attempt_is_in_the_audit_chain_and_not_among_the_rejections(
        self, factory: Factory, clock: Clock, tmp_path: Path
    ) -> None:
        audit = AheadWriter(factory, directory=tmp_path / "buffer", insert_seconds=5)
        site = Site(factory, clock=clock, seed=fresh_seed(), key=fresh_key(), audit=audit)
        await _fail(site, 5)
        site.clock.advance(minutes=15)
        browser = await site.owner()
        await browser.get("/")
        await browser.post_form("/logout")
        async with read_only(factory) as db:
            rows = (
                await db.execute(
                    text(
                        "SELECT outcome, reason_code, payload::text FROM decision_log"
                        " WHERE stage = 'DASHBOARD_LOGIN' ORDER BY seq DESC LIMIT 7"
                    )
                )
            ).all()
            assert (await verify_chain(db)).verified
        assert [(o, r) for o, r, _ in reversed(rows)] == [
            *[("DENIED", "WRONG_CODE")] * 4,
            ("LOCKED", "WRONG_CODE"),
            ("GRANTED", None),
            ("ENDED", "SIGNED_OUT"),
        ]
        assert not {o for o, _, _ in rows} & set(REJECTION_OUTCOMES)
        assert DecisionLog.__tablename__ == "decision_log"
        assert audit.waiting() == 0

    async def test_a_stuck_chain_does_not_keep_the_owner_out(
        self, factory: Factory, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nine services share its one lock. The entries are on disk, and land in order."""
        monkeypatch.setattr(login_module, "DATABASE_SECONDS", 1.0)
        # The answer has a limit of its own: the landing's is far away.
        audit = AheadWriter(factory, directory=tmp_path / "buffer", insert_seconds=60)
        site = Site(factory, clock=clock, seed=fresh_seed(), key=fresh_key(), audit=audit)
        said = "SELECT outcome FROM decision_log WHERE stage = 'DASHBOARD_LOGIN' ORDER BY seq"
        before = len(await _column(factory, said))
        async with unit_of_work(factory) as db:
            await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('audit_chain'))"))
            browser = await asyncio.wait_for(site.owner(), 6)
            assert (await browser.get("/")).status == 200
            assert (await asyncio.wait_for(browser.post_form("/logout"), 6)).status == 204
            assert (await _column(factory, said))[before:] == [], "control: nothing can be written"
            assert audit.waiting() == 2
            # The process may end now, and it does not wait for ever to do so.
            await asyncio.wait_for(site.login.recorded(), 3)
        assert await audit.land()
        assert (await _column(factory, said))[before:] == ["GRANTED", "ENDED"]

    async def test_a_process_that_stops_waits_for_an_entry_on_its_way(
        self, factory: Factory, clock: Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        audit = AheadWriter(factory, directory=tmp_path / "buffer", insert_seconds=60)
        site = Site(factory, clock=clock, seed=fresh_seed(), key=fresh_key(), audit=audit)
        async with unit_of_work(factory) as db:
            await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('audit_chain'))"))
            with monkeypatch.context() as hurried:
                hurried.setattr(login_module, "DATABASE_SECONDS", 1.0)
                await site.owner()
            stopping = asyncio.create_task(site.login.recorded())
            await asyncio.sleep(0.2)
            assert audit.waiting() == 1 and not stopping.done()
        await stopping
        assert audit.waiting() == 0

    async def test_a_passkeys_login_says_which_passkey(self, site: Site) -> None:
        phone, laptop = await site.enrolled(), await site.enrolled()
        site.records.clear()
        for passkey in (laptop, phone):
            assert (await site.browser().sign_in_with_passkey(passkey)).status == 204
        assert [(e.outcome, e.payload) for e in site.records] == [
            (
                "GRANTED",
                {
                    "method": "passkey",
                    "client": "10.8.0.2",
                    "passkey": login_module.fingerprint(passkey.credential_id),
                },
            )
            for passkey in (laptop, phone)
        ]

    async def test_the_end_of_a_session_says_whose_it_was(self, site: Site) -> None:
        """How it had signed in and when, which finds the entry of that login."""
        browser = await site.owner()
        began = site.clock()
        site.clock.advance(minutes=1)
        await _sign_in_again(site, browser)
        site.clock.advance(minutes=1)
        await browser.get("/")
        assert (await browser.post_form("/logout")).status == 204
        said = [(e.outcome, e.reason_code, e.payload) for e in site.records]
        first = {"method": "totp", "client": "10.8.0.2", "signed_in_at": began.isoformat()}
        later = (began + dt.timedelta(minutes=1)).isoformat()
        assert said == [
            ("GRANTED", None, {"method": "totp", "client": "10.8.0.2"}),
            ("GRANTED", None, {"method": "totp", "client": "10.8.0.2"}),
            ("ENDED", "REPLACED", first),
            ("ENDED", "SIGNED_OUT", {**first, "signed_in_at": later}),
        ]

    async def test_control_a_login_that_replaces_nothing_ends_nothing(self, site: Site) -> None:
        browser = await site.owner()
        await browser.get("/")
        await browser.post_form("/logout")
        site.clock.advance(minutes=1)
        await _sign_in_again(site, browser)
        site.clock.advance(hours=12)  # it ended by itself, as its GRANTED entry says
        await _sign_in_again(site, browser)
        assert [e.outcome for e in site.records] == ["GRANTED", "ENDED", "GRANTED", "GRANTED"]

    async def test_attempts_while_locked_are_counted_and_not_judged(self, site: Site) -> None:
        """A leaked seed shows up here, and the chain cannot be filled from outside."""
        await _fail(site, 5)
        site.records.clear()
        assert not await _open(site), "control: the right code, and it is locked"
        await _fail(site, 11)
        assert not await _open(site)
        assert [(e.outcome, e.reason_code, e.payload) for e in site.records] == [
            (
                "DENIED",
                "WHILE_LOCKED",
                {"method": "totp", "client": "10.8.0.2", "attempts": count},
            )
            for count in ("1", "10")
        ]
        # The next lock is counted by itself.
        site.clock.advance(minutes=15)
        await _fail(site, 5)
        site.records.clear()
        await _fail(site, 2)
        assert [e.payload["attempts"] for e in site.records] == ["1"]

    async def test_each_wrong_enrolment_code_is_recorded_and_so_is_its_end(
        self, site: Site, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Somebody with a live session is trying to stay for good."""
        code = (await site.login.mint_enrolment_code()).reveal()
        browser = await site.owner()
        await browser.get("/passkeys")
        site.records.clear()
        caplog.clear()

        async def guess(code: str) -> int:
            asked = await browser.post_json("/passkeys/options", {"code": code, "label": "x"})
            return asked.status

        assert [await guess("AAAAA-AAAAA") for _ in range(5)] == [400] * 5
        assert await guess(code) == 400, "the owner's own code went with the fifth"
        said = [(e.outcome, e.reason_code, e.payload) for e in site.records]
        assert said == [
            ("DENIED", why, {"client": "10.8.0.2", "attempts": nth})
            for why, nth in (
                *(("WRONG_ENROLMENT_CODE", nth) for nth in "1234"),
                ("ENROLMENT_CODE_USED_UP", "5"),
                ("NO_ENROLMENT_CODE", "1"),
            )
        ]
        lines = [r.getMessage() for r in caplog.records if "enrolment code refused" in r.message]
        assert len(lines) == 6
        assert "the right one no longer works either" in lines[4]
        assert "AAAAA" not in "".join(lines) and code not in "".join(lines)
        # With none to guess at there is no end to it, so it is counted.
        for _ in range(10):
            await guess("AAAAA-AAAAA")
        assert [e.payload["attempts"] for e in site.records][6:] == ["10"]

    async def test_and_one_at_the_second_step_too(self, site: Site) -> None:
        await site.login.mint_enrolment_code()
        site.records.clear()
        with pytest.raises(EnrolmentRefusedError, match="not accepted"):
            await site.login.enrol({}, code="AAAAA-AAAAA", label="x", browser="b", client="c")
        assert [(e.reason_code, e.payload["client"]) for e in site.records] == [
            ("WRONG_ENROLMENT_CODE", "c")
        ]

    @pytest.mark.parametrize(
        ("moment", "said", "outcome"),
        [
            ("after its answer", "signed in: 204\n", "GRANTED"),
            ("after its COMMIT", "", "NOT_KNOWN"),
        ],
    )
    async def test_a_process_that_ends_loses_nothing(
        self,
        deployed_database: dict[str, str],
        factory: Factory,
        tmp_path: Path,
        moment: str,
        said: str,
        outcome: str,
    ) -> None:
        """A real process, ended as SIGKILL ends one, while the chain is locked."""
        environment = {
            **os.environ,
            "DATABASE_URL": deployed_database["svc"],
            "BUFFER": str(tmp_path / "buffer"),
        }
        async with unit_of_work(factory) as db:
            await db.execute(text("SELECT pg_advisory_xact_lock(hashtext('audit_chain'))"))
            doomed = subprocess.Popen(
                [sys.executable, "-c", _SIGNS_IN, moment],
                cwd=CODE,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert doomed.stdout is not None
                line = await asyncio.to_thread(doomed.stdout.readline)
                assert line == said, doomed.kill() or doomed.communicate()[1]
            finally:
                doomed.kill()
                await asyncio.to_thread(doomed.communicate)
            assert await _value(factory, "SELECT count(*) FROM dashboard_session") == 1
            assert await _column(factory, _OUTCOMES) == [], "control: nothing could be written"
        # The service comes back, and its first heartbeat finds the entry.
        after = AheadWriter(factory, directory=tmp_path / "buffer", insert_seconds=5)
        assert after.waiting() == 1
        assert await after.land()
        assert await _column(factory, _OUTCOMES) == [outcome]
        assert after.waiting() == 0

    async def test_an_entry_that_is_wrong_is_a_refusal(
        self, factory: Factory, clock: Clock
    ) -> None:
        """It is a bug. What it tells of would be missing from the record without a
        word, so that is not done."""

        class Wrong(Records):
            def intend(self, entries: Sequence[AuditEntry]) -> Intent:
                raise AuditError("a non-string key")

        site = Site(factory, clock=clock, seed=fresh_seed(), key=fresh_key(), audit=Wrong())
        with pytest.raises(AuditError, match="a non-string key"):
            await site.login.with_totp(site.code(), previous=None, client="c")
        assert await _value(factory, "SELECT count(*) FROM dashboard_session") == 0

    async def test_a_full_disk_does_not_keep_the_owner_out(
        self, factory: Factory, clock: Clock, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "file").write_text("in the way of a directory", encoding="utf-8")
        audit = AheadWriter(factory, directory=tmp_path / "file" / "kept", insert_seconds=5)
        site = Site(factory, clock=clock, seed=fresh_seed(), key=fresh_key(), audit=audit)
        said = "SELECT outcome FROM decision_log WHERE stage = 'DASHBOARD_LOGIN' ORDER BY seq"
        before = len(await _column(factory, said))
        browser = await site.owner()
        assert (await browser.get("/")).status == 200
        assert (await _column(factory, said))[before:] == ["GRANTED"]
        assert "AUDIT DISK UNUSABLE" in caplog.text

    async def test_what_a_stranger_sent_is_one_safe_line_of_the_log(
        self, site: Site, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A refused passkey's reason quotes the origin its answer named."""
        passkey = await site.enrolled()
        pasted = fresh_key().reveal()
        forged = f"https://evil.example.test/?access_token={pasted}\ndashboard login granted by x"
        reply = await site.browser().sign_in_with_passkey(passkey, origin=forged)
        assert reply.status == 401
        (said,) = [r.getMessage() for r in caplog.records if "BAD_ASSERTION" in r.getMessage()]
        assert "evil.example.test" in said, "control: the reason is in the line"
        assert "\n" not in said
        assert pasted not in said

    async def test_no_secret_reaches_a_log_a_repr_or_the_record(
        self, factory: Factory, clock: Clock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Every credential in play, through every path there is, at DEBUG."""
        caplog.set_level(logging.DEBUG)
        seed, key = fresh_seed(), fresh_key()
        site = Site(factory, clock=clock, seed=seed, key=key)
        minted = await site.login.mint_enrolment_code()
        browser = await site.owner()
        secrets = {
            seed.reveal(),
            key.reveal(),
            minted.reveal(),
            minted.reveal().replace("-", ""),
            browser.cookies[SESSION_COOKIE],
        }
        used = site.code()
        passkey = site.passkey()
        assert (await browser.add_passkey(passkey, minted.reveal(), "phone")).status == 204
        assert browser.csrf is not None
        secrets |= {used, browser.csrf}
        phone = site.browser()
        assert (await phone.sign_in_with_passkey(passkey)).status == 204
        secrets.add(phone.cookies[SESSION_COOKIE])
        granted = await site.login.with_totp(site.code(), previous=None, client="c")
        assert isinstance(granted, Refused), "the code was used"
        await _fail(site, 5)
        site.clock.advance(minutes=16)
        granted = await site.login.with_totp(site.code(), previous=None, client="c")
        assert isinstance(granted, SignedIn)
        secrets.add(granted.token.reveal())
        # A credential sent where it does not belong, as people paste things.
        token = phone.cookies[SESSION_COOKIE]
        await phone.request("GET", f"/{token}?code={token}", headers={CSRF_HEADER: token})
        await phone.request("GET", "/", headers={"Host": token})

        kept = "\n".join(
            [r.getMessage() for r in caplog.records]
            + [repr(e) for e in site.records]
            + [repr(site.login), repr(site.keyring), repr(granted), repr(minted)]
        )
        assert "dashboard login granted by totp" in kept, "control: this text is searched"
        assert [s[:4] for s in secrets if s in kept] == []
