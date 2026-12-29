"""Whatever is sent to the dashboard, what must hold still holds (E17-S01)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import unicodedata

from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from algotrader.api.csp import describe
from algotrader.api.gate import PUBLIC, SESSION_COOKIE
from algotrader.api.passkeys import credential_id_of
from algotrader.api.totp import STEP_SECONDS, code_at, matching_step
from tests.dashboard import MORNING, Browser, fresh_seed, in_process
from tests.security.test_dashboard_gate import SETTINGS, Dashboard

#: What is asked here is never how fast: on a busy machine either of Hypothesis's
#: time limits fails a right answer (27 Dec 2026).
UNTIMED = settings(deadline=None, suppress_health_check=[HealthCheck.too_slow])

JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(), inner, max_size=4),
    max_leaves=12,
)
REPORTS = st.dictionaries(
    st.sampled_from(["effective-directive", "blocked-uri", "document-uri", "source-file", "x"]),
    JSON,
)


@UNTIMED
@given(
    st.binary(max_size=400) | st.builds(lambda r: json.dumps({"csp-report": r}).encode(), REPORTS)
)
def test_a_report_becomes_one_short_printable_line(body: bytes) -> None:
    line = describe(body)
    assert 0 < len(line) < 700
    assert not [c for c in line if unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"}]


@given(
    method=st.sampled_from(["GET", "HEAD", "POST", "PUT", "OPTIONS", "get"]) | st.text(max_size=8),
    path=st.builds(
        lambda head, tail: head + tail,
        st.sampled_from(["/", "/login", "/static/app.js", "/csp-report", "/passkeys", ""]),
        st.text(max_size=12),
    ),
    token=st.none() | st.text(alphabet="abcXYZ019_-", min_size=1, max_size=50),
)
@settings(UNTIMED, max_examples=300)
def test_what_is_not_listed_is_never_served_to_a_stranger(
    method: str, path: str, token: str | None
) -> None:
    assume("?" not in path and (method, path) not in PUBLIC)
    dashboard = Dashboard()
    stranger = Browser(in_process(dashboard.gate), authority=SETTINGS.authority)
    if token is not None:
        stranger.cookies[SESSION_COOKIE] = token
    reply = asyncio.run(stranger.request(method, path))
    assert reply.status in (303, 401)
    assert dashboard.login.calls == []


@UNTIMED
@given(
    seconds=st.integers(min_value=0, max_value=2 * 86400),
    behind=st.integers(min_value=-4, max_value=4),
    used=st.none() | st.integers(min_value=-4, max_value=4),
)
def test_a_code_is_accepted_for_its_step_and_the_next_and_once(
    seconds: int, behind: int, used: int | None
) -> None:
    seed = fresh_seed()
    now = MORNING + dt.timedelta(seconds=seconds)
    current = int(now.timestamp()) // STEP_SECONDS
    step = current - behind
    last = None if used is None else current - used
    code = code_at(seed, step)
    # Two steps can share a six-digit code; the claim is about a code that is one step's.
    assume([code_at(seed, current - n) for n in range(-4, 5)].count(code) == 1)
    accepted = matching_step(seed, code, now=now, last_step=last)
    assert accepted == (step if behind in (0, 1) and (last is None or step > last) else None)


@UNTIMED
@given(JSON)
def test_an_id_is_bytes_or_nothing(raw: object) -> None:
    found = credential_id_of({"rawId": raw})
    assert found is None or isinstance(found, bytes)
