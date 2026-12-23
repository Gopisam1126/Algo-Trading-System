"""E00-S05a: the broker client ID never reaches a log line or a session's repr in full.

The owner treats the Zerodha client ID as personal data (23 Dec 2026,
requirements review OQ-20): a log may show its last two characters, nothing
more. ``SecretString`` registration does not cover it. The log redactor scrubs
registered values only from eight characters up (``MIN_SCRUB_LENGTH``), and a
Zerodha client ID is six, so before this story both login log lines printed it
in full.

The log assertions read ``caplog``, which sees each record before any handler
filter. They therefore test the code's own masking, not the redactor behind
it.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from algotrader.broker.adapter import BrokerSession
from algotrader.broker.kite import session as ksession
from algotrader.broker.kite.auth import KiteAuthManager, SessionEnvelope
from algotrader.common.secrets import IDENTIFIER_VISIBLE_TAIL, SecretString, mask_identifier

#: Distinctive enough that no timestamp, key or message text contains it by chance.
CLIENT_ID = "ZQ7731"
MASKED = "****31"


def _auth() -> KiteAuthManager:
    return KiteAuthManager(
        api_key="pubkey123", api_secret=SecretString("api_secret_value_x"), client_id=CLIENT_ID
    )


class _FakeKite:
    """Stands in for kiteconnect.KiteConnect at the one call the exchange makes."""

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def generate_session(self, request_token: str, *, api_secret: str) -> dict[str, Any]:
        return {"access_token": "access_token_value_9f", "user_id": CLIENT_ID}


class TestTheHelper:
    """AC4: only the last two characters survive, at every length."""

    @given(st.text(min_size=IDENTIFIER_VISIBLE_TAIL + 1, max_size=64))
    def test_every_character_but_the_last_two_is_replaced(self, value: str) -> None:
        masked = mask_identifier(value)
        assert len(masked) == len(value)
        assert masked[-IDENTIFIER_VISIBLE_TAIL:] == value[-IDENTIFIER_VISIBLE_TAIL:]
        assert set(masked[:-IDENTIFIER_VISIBLE_TAIL]) == {"*"}

    @pytest.mark.parametrize("value", ["", "A", "AB"])
    def test_two_characters_or_fewer_are_masked_entirely(self, value: str) -> None:
        assert mask_identifier(value) == "*" * len(value)

    def test_the_boundary_above_two_keeps_two(self) -> None:
        # CONTROL for the case above: one character longer, and the tail shows.
        assert mask_identifier("ABC") == "*BC"
        assert mask_identifier(CLIENT_ID) == MASKED

    def test_the_tail_is_the_owners_number(self) -> None:
        assert IDENTIFIER_VISIBLE_TAIL == 2


class TestTheLoginFlowLogs:
    """AC1 and its control AC3, through the real login code."""

    def test_session_established_shows_only_the_tail(self, caplog) -> None:
        with caplog.at_level(logging.INFO):
            _auth().adopt_token("access_token_value_9f")
        lines = [r.getMessage() for r in caplog.records if "session established" in r.getMessage()]
        assert lines, "the session-established line went missing"  # AC3
        assert all(MASKED in line for line in lines)  # AC3
        assert CLIENT_ID not in caplog.text  # AC1

    def test_redirect_completion_shows_only_the_tail(self, caplog, monkeypatch) -> None:
        monkeypatch.setattr("kiteconnect.KiteConnect", _FakeKite)
        with caplog.at_level(logging.INFO):
            asyncio.run(
                ksession.exchange_request_token(
                    _auth(), "request_token_1", api_secret=SecretString("api_secret_value_x")
                )
            )
        lines = [
            r.getMessage() for r in caplog.records if "redirect login completed" in r.getMessage()
        ]
        assert lines, "the redirect-completion line went missing"  # AC3
        assert all(MASKED in line for line in lines)  # AC3
        assert CLIENT_ID not in caplog.text  # AC1, both lines of the flow

    def test_a_missing_user_id_is_said_plainly(self, caplog, monkeypatch) -> None:
        class _NoUser(_FakeKite):
            def generate_session(self, request_token: str, *, api_secret: str) -> dict[str, Any]:
                return {"access_token": "access_token_value_9f"}

        monkeypatch.setattr("kiteconnect.KiteConnect", _NoUser)
        with caplog.at_level(logging.INFO):
            asyncio.run(
                ksession.exchange_request_token(
                    _auth(), "request_token_1", api_secret=SecretString("api_secret_value_x")
                )
            )
        assert "redirect login completed for an unnamed account" in caplog.text


class TestSessionObjectsDoNotRenderIt:
    """AC2: logging a session object cannot print the client ID."""

    @pytest.fixture
    def stamps(self) -> dict[str, dt.datetime]:
        now = dt.datetime(2026, 12, 23, 3, 0, tzinfo=dt.UTC)
        return {"authenticated_at": now, "expires_at": now + dt.timedelta(hours=24)}

    @pytest.mark.parametrize("model", [BrokerSession, SessionEnvelope])
    def test_str_repr_and_format_leave_it_out(self, model, stamps) -> None:
        obj = model(broker="zerodha", client_id=CLIENT_ID, **stamps)
        # The last is how ``log.info("%s", session)`` renders it.
        logged = logging.LogRecord("t", logging.INFO, __file__, 0, "%s", (obj,), None)
        for rendered in (str(obj), repr(obj), f"{obj}", f"{obj!r}", logged.getMessage()):
            assert CLIENT_ID not in rendered
            assert "zerodha" in rendered  # CONTROL: the object did render

    @pytest.mark.parametrize("model", [BrokerSession, SessionEnvelope])
    def test_the_field_is_still_there_for_the_code(self, model, stamps) -> None:
        # Hidden from rendering, not from use: the envelope is persisted and
        # read back by field.
        obj = model(broker="zerodha", client_id=CLIENT_ID, **stamps)
        assert obj.client_id == CLIENT_ID
        assert obj.model_dump()["client_id"] == CLIENT_ID
