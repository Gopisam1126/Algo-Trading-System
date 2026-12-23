"""SIT: the broker client ID never leaves the process in full through the logs (E00-S05a).

The component tests read log records before any handler. This asks what only
the deployed logging stack can answer. With ``configure_logging`` installed as
every service's entrypoint installs it (JSON to stdout, the redacting filter,
the noisy libraries pinned), and at DEBUG so that nothing is held back by
level, does a whole login day keep the client ID out of what is actually
written? That day runs:

- credentials from the environment, as the composition root reads them;
- the redirect exchange, with the broker SDK logging its own debug lines;
- the session established, the session and its envelope logged as objects;
- the evening re-authentication notice;
- a failed exchange.

The owner's rule (23 Dec 2026, review OQ-20): its last two characters at most.
"""

from __future__ import annotations

import asyncio
import io
import logging
from collections.abc import Iterator
from typing import Any, ClassVar

import pytest

from algotrader.broker.adapter import BrokerError
from algotrader.broker.kite import session as ksession
from algotrader.broker.kite.auth import KiteAuthManager
from algotrader.common.logging import NOISY_LIBRARIES, configure_logging
from algotrader.common.secrets import EnvSecretsProvider, SecretString

#: Six characters, like a real Zerodha client ID, so the value redactor's
#: eight-character floor does not scrub it: only the masking can keep it out.
CLIENT_ID = "ZQ7731"
MASKED = "****31"
ACCESS_TOKEN = "sit_access_token_value_51f2"


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> Iterator[io.StringIO]:
    """Everything the deployed handler writes, with the global logging state restored."""
    import structlog

    root = logging.getLogger()
    saved = (root.handlers[:], root.level, {n: logging.getLogger(n).level for n in NOISY_LIBRARIES})
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)  # configure_logging's handler binds sys.stdout
    configure_logging(level="DEBUG", service="sit-e00")
    try:
        yield out
    finally:
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        for name, level in saved[2].items():
            logging.getLogger(name).setLevel(level)
        structlog.reset_defaults()


@pytest.fixture
def auth(monkeypatch: pytest.MonkeyPatch) -> KiteAuthManager:
    """Built the way the composition root builds it, from the environment."""
    monkeypatch.setenv("KITE_API_KEY", "sitpubkey")
    monkeypatch.setenv("KITE_API_SECRET", "sit_api_secret_value_77")
    monkeypatch.setenv("KITE_USER_ID", CLIENT_ID)
    secrets = EnvSecretsProvider()
    names = ("KITE_API_KEY", "KITE_API_SECRET", "KITE_USER_ID")
    key, secret, user = (secrets.get(n) for n in names)
    return KiteAuthManager(api_key=key.reveal(), api_secret=secret, client_id=user.reveal())


class _Kite:
    """The SDK at its one call, logging the response at DEBUG as kiteconnect does."""

    response: ClassVar[dict[str, Any]] = {
        "access_token": ACCESS_TOKEN,
        "user_id": CLIENT_ID,
        "user_name": "SIT Account Holder",
    }

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def generate_session(self, request_token: str, *, api_secret: str) -> dict[str, Any]:
        logging.getLogger("kiteconnect.connect").debug("Response: 200 %s", self.response)
        return dict(self.response)


def _exchange(auth: KiteAuthManager) -> None:
    asyncio.run(
        ksession.exchange_request_token(
            auth, "sit_request_token", api_secret=SecretString("sit_api_secret_value_77")
        )
    )


class TestALoginDayThroughTheDeployedLogging:
    def test_the_whole_day_writes_the_id_only_masked(
        self, written: io.StringIO, auth: KiteAuthManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("kiteconnect.KiteConnect", _Kite)
        app = logging.getLogger("algotrader.sit")
        _exchange(auth)
        app.info("session object: %s", auth.session)
        app.info("envelope object: %r", auth.envelope())
        notice = auth.invalidate("evening re-authentication")
        app.info("operator notice: %s", notice.message)

        text = written.getvalue()
        assert CLIENT_ID not in text
        assert ACCESS_TOKEN not in text
        assert "SIT Account Holder" not in text  # the SDK's debug line never reached the handler
        # CONTROL: the day did log, and the ID appears in its permitted form.
        assert "redirect login completed for " + MASKED in text
        assert "broker session established for " + MASKED in text
        assert "session object:" in text and "envelope object:" in text

    def test_a_failed_exchange_names_no_one(
        self, written: io.StringIO, auth: KiteAuthManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _Refusing(_Kite):
            def generate_session(self, request_token: str, *, api_secret: str) -> dict[str, Any]:
                from kiteconnect.exceptions import TokenException

                # Kite's own wording for an expired or reused request token.
                raise TokenException("Token is invalid or has expired.")

        monkeypatch.setattr("kiteconnect.KiteConnect", _Refusing)
        with pytest.raises(BrokerError) as raised:
            _exchange(auth)
        logging.getLogger("algotrader.sit").warning("login failed: %s", raised.value)
        assert auth.session is None
        # Nothing this process adds to the failure names the account.
        assert CLIENT_ID not in str(raised.value)
        assert CLIENT_ID not in written.getvalue()
        assert "login failed: " in written.getvalue()  # CONTROL: the failure was written
        # NOT covered (SIT-017, LOW, raised as E00-S05b): classify() carries the
        # broker's text into the error unchanged, so a broker message that named
        # the client ID would reach the log in full. Kite's known login messages
        # do not; whether any of its messages do is unverified.
