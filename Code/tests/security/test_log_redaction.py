"""Log redaction must hold on every path a secret could take.

Regression note: the JWT pattern originally required a 20+ character header
after ``eyJ``, which real short-header tokens do not have — so a JWT could
appear in logs unredacted. Now matched on the three-part
header.payload.signature structure instead.
"""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest

structlog = pytest.importorskip("structlog", reason="structlog is a runtime dependency")

from algotrader.common import logging as log_module  # noqa: E402
from algotrader.common.logging import (  # noqa: E402
    NOISY_LIBRARIES,
    RedactingFilter,
    RedactingProcessor,
    configure_logging,
    get_logger,
)
from algotrader.common.secrets import SecretString  # noqa: E402

KNOWN = "MYBROKERSECRET99"


@pytest.fixture
def redactor() -> RedactingProcessor:
    return RedactingProcessor({KNOWN})


def render(redactor: RedactingProcessor, event: dict) -> str:
    return str(redactor(None, "", dict(event)))


class TestKnownValueScrubbing:
    def test_value_in_message(self, redactor: RedactingProcessor) -> None:
        assert KNOWN not in render(redactor, {"message": f"auth with {KNOWN} ok"})

    def test_value_in_list(self, redactor: RedactingProcessor) -> None:
        assert KNOWN not in render(redactor, {"items": [KNOWN, "safe"]})

    def test_value_in_nested_dict(self, redactor: RedactingProcessor) -> None:
        assert KNOWN not in render(redactor, {"outer": {"inner": KNOWN}})


class TestSensitiveKeyNames:
    @pytest.mark.parametrize(
        "key",
        ["password", "api_key", "secret", "access_token", "totp_secret", "authorization"],
    )
    def test_value_redacted_by_key_name(self, redactor: RedactingProcessor, key: str) -> None:
        assert "sensitive-payload" not in render(redactor, {key: "sensitive-payload"})

    def test_nested_sensitive_key(self, redactor: RedactingProcessor) -> None:
        assert "nested-leak" not in render(redactor, {"cfg": {"api_key": "nested-leak"}})


class TestPatternMatching:
    def test_anthropic_key(self, redactor: RedactingProcessor) -> None:
        # Assembled at runtime so secret scanners (gitleaks) don't flag this
        # test fixture as a committed credential. It is not a real key.
        fake = "sk-" + "ant-" + "api03-" + "AbCdEf1234567890XyZ"
        out = render(redactor, {"message": f"key {fake} end"})
        assert "AbCdEf1234567890XyZ" not in out

    def test_short_header_jwt(self, redactor: RedactingProcessor) -> None:
        """Regression: short-header JWTs previously slipped through."""
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc"
        assert "eyJzdWIiOiIxIn0" not in render(redactor, {"message": f"token {jwt}"})

    def test_long_jwt(self, redactor: RedactingProcessor) -> None:
        jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4"
        assert "SflKxwRJSM" not in render(redactor, {"message": jwt})

    def test_bearer_header(self, redactor: RedactingProcessor) -> None:
        out = render(redactor, {"message": "Authorization: Bearer abc123def456ghi789"})
        assert "abc123def456ghi789" not in out

    def test_credential_assignment(self, redactor: RedactingProcessor) -> None:
        out = render(redactor, {"message": "access_token=aBcD1234EfGh5678IjKl"})
        assert "aBcD1234EfGh5678IjKl" not in out


class TestSecretStringHandling:
    def test_secret_string_never_renders(self, redactor: RedactingProcessor) -> None:
        assert "TOPSECRETVAL" not in render(
            redactor, {"cred": SecretString("TOPSECRETVAL", name="c")}
        )


class TestConnectionUriRedaction:
    """A DSN in a log line is a database password on disk.

    Regression: the redactor caught JWTs, bearer tokens and TOTP seeds, but
    nothing matched ``scheme://user:password@host``. SQLAlchemy, Alembic and
    psycopg all put the URL into connection errors, and ``DatabaseConfig.dsn()``
    must return a plain string because SQLAlchemy requires one — so a single
    ``log.error("connecting to %s", dsn)`` wrote the password out in clear text.

    Found by probing the redactor with a real DSN, not by reading it.
    """

    @pytest.mark.parametrize(
        ("uri", "secret"),
        [
            ("postgresql+psycopg://algotrader:SuperSecret123@localhost:5432/db", "SuperSecret123"),
            # percent-encoded passwords must not slip through in escaped form
            ("postgresql+psycopg://u:p%40ss%2Fw0rd@db:5432/x", "p%40ss%2Fw0rd"),
            # Redis conventionally omits the username entirely — this is the
            # exact shape RedisConfig.dsn() emits, and the first version of the
            # pattern required a username and let it through.
            ("redis://:MyRedisPass@redis:6379/0", "MyRedisPass"),
            ("redis://default:MyRedisPass@redis:6379/0", "MyRedisPass"),
            ("amqp://user:brokerpw@rabbit:5672/", "brokerpw"),
            ("https://apiuser:hunter2@api.example.com/v1", "hunter2"),
            ("(OperationalError) failed for postgresql://u:LeakMe99@h:5432/d", "LeakMe99"),
        ],
    )
    def test_password_is_stripped_from_uri(
        self, redactor: RedactingProcessor, uri: str, secret: str
    ) -> None:
        out = render(redactor, {"message": uri})
        assert secret not in out

    def test_host_and_scheme_survive(self, redactor: RedactingProcessor) -> None:
        """Only the password goes.

        A redacted DSN that still names the database is far more useful when
        debugging a connection failure than a wall of asterisks.
        """
        out = render(
            redactor,
            {"message": "postgresql+psycopg://algotrader:pw123456@tsdb:5432/algotrader"},
        )
        for kept in ("postgresql", "algotrader", "tsdb", "5432"):
            assert kept in out
        assert "pw123456" not in out

    def test_the_dsns_this_codebase_actually_generates(self, redactor: RedactingProcessor) -> None:
        """Close the loop against the real producers, not just handwritten strings."""
        from algotrader.common.config import DatabaseConfig, RedisConfig

        db_secret, redis_secret = "RealDbPassword99", "RealRedisPass99"
        for dsn, secret in (
            (DatabaseConfig().dsn(db_secret), db_secret),
            (RedisConfig().dsn(redis_secret), redis_secret),
        ):
            assert secret not in render(redactor, {"message": dsn})

    def test_credentialless_uri_is_untouched(self, redactor: RedactingProcessor) -> None:
        out = render(redactor, {"message": "postgresql+psycopg://algotrader@localhost:5432/db"})
        assert "REDACTED" not in out


class TestNoFalsePositives:
    """Redaction that eats ordinary trading data is its own failure mode."""

    def test_trading_text_survives(self, redactor: RedactingProcessor) -> None:
        out = render(redactor, {"message": "RELIANCE LONG 120 @ 712.40 stop 705.20"})
        for token in ("RELIANCE", "LONG", "712.40", "705.20"):
            assert token in out

    def test_numeric_fields_survive(self, redactor: RedactingProcessor) -> None:
        out = render(redactor, {"quantity": 120, "confidence": 0.82, "symbol": "INFY"})
        assert "120" in out and "0.82" in out and "INFY" in out


class TestRedactionSurvivesExceptions:
    """The traceback path — how a scrubbed message still leaks the password.

    `logging.Formatter.format` renders `record.exc_info` itself, long after every
    filter has run. So a filter that only touches `msg` and `args` can be
    completely correct and still write the DSN password to disk the first time
    `engine.healthcheck` fails, because that logs with `exc_info=True` and
    SQLAlchemy puts the connection URL in its exceptions.

    This is the third redaction defect found in this module by probing rather
    than reading (after the short-JWT header and the missing connection-URI
    pattern), which is why every leak path below is asserted separately instead
    of trusting one representative case.
    """

    PASSWORD = "SuperSecretDbPassw0rd"
    DSN = f"postgresql+psycopg://algotrader:{PASSWORD}@db.internal:5432/algotrader"

    def _capture(self, emit) -> str:
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.addFilter(RedactingFilter(RedactingProcessor({self.PASSWORD})))
        logger = logging.getLogger(f"probe.{id(emit)}")
        logger.handlers = [handler]
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        emit(logger)
        handler.flush()
        return buf.getvalue()

    def test_exc_info_traceback_is_scrubbed(self) -> None:
        def emit(logger):
            try:
                raise ConnectionError(f"could not connect to {self.DSN}")
            except ConnectionError:
                logger.warning("database healthcheck failed", exc_info=True)

        out = self._capture(emit)
        assert self.PASSWORD not in out, "the password leaked through the traceback"
        assert "REDACTED" in out

    def test_an_exception_passed_as_a_format_arg_is_scrubbed(self) -> None:
        """An Exception is not a str, so it used to pass through untouched."""

        def emit(logger):
            try:
                raise ConnectionError(f"could not connect to {self.DSN}")
            except ConnectionError as exc:
                logger.warning("healthcheck failed: %s", exc)

        out = self._capture(emit)
        assert self.PASSWORD not in out, "the password leaked through an exception arg"

    def test_a_chained_exception_is_scrubbed(self) -> None:
        """`raise ... from ...` renders BOTH tracebacks."""

        def emit(logger):
            try:
                try:
                    raise ValueError(f"inner carried {self.DSN}")
                except ValueError as inner:
                    raise RuntimeError("outer") from inner
            except RuntimeError:
                logger.error("wrapped failure", exc_info=True)

        out = self._capture(emit)
        assert self.PASSWORD not in out, "the password leaked from the chained cause"

    def test_stack_info_is_scrubbed(self) -> None:
        def emit(logger):
            token = f"sk-ant-{'x' * 40}"
            logger.warning("state dump %s", token, stack_info=True)

        out = self._capture(emit)
        assert "sk-ant-xxxx" not in out

    def test_the_message_still_survives_redaction(self) -> None:
        """Redaction must not destroy the diagnostic value of the log line.

        A DSN scrubbed to nothing tells you the database failed but not WHICH
        one — the scheme, user and host are deliberately preserved.
        """

        def emit(logger):
            try:
                raise ConnectionError(f"could not connect to {self.DSN}")
            except ConnectionError:
                logger.warning("database healthcheck failed", exc_info=True)

        out = self._capture(emit)
        assert "db.internal" in out, "the host must survive so the log is still useful"
        assert "ConnectionError" in out, "the exception type must survive"

    def test_a_known_secret_in_a_traceback_is_scrubbed_even_without_a_pattern(self) -> None:
        """Registered values are scrubbed by exact match, not only by shape.

        A broker session token has no recognisable format, so the regex layer
        cannot catch it. The known-values layer must reach the traceback too.
        """
        opaque = "Zq7Lm2Xr9Tb4Nv6Hd1Ks"

        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        handler.addFilter(RedactingFilter(RedactingProcessor({opaque})))
        logger = logging.getLogger("probe.opaque")
        logger.handlers = [handler]
        logger.setLevel(logging.DEBUG)
        logger.propagate = False

        try:
            raise RuntimeError(f"broker rejected session {opaque}")
        except RuntimeError:
            logger.error("broker call failed", exc_info=True)
        handler.flush()

        assert opaque not in buf.getvalue()


class TestTheOrderGatewaySwallowsAStoreFailureWithoutLeakingIt:
    """E15-S02 added the first log line in the execution path that renders a
    DATABASE exception's text.

    ``OrderGateway._attach`` deliberately swallows a persistence failure — the
    order is already live, and raising would invite a resubmission. Swallowing
    means logging, and a store failure is exactly the exception most likely to
    carry a DSN: ``OperationalError`` renders the connection URL, password and
    all. The redactor is known to handle this shape; this asserts it on the
    string the gateway actually builds, because "known to handle" and
    "handled here" are different claims.
    """

    DSN = "postgresql+psycopg://algotrader:hunter2SuperSecret@db.internal:5432/algo"

    def test_a_store_exception_carrying_a_dsn_is_scrubbed(
        self, redactor: RedactingProcessor
    ) -> None:
        from algotrader.common.text import one_safe_line

        exc = RuntimeError(f"could not connect to {self.DSN}")
        # Precisely what gateway._attach passes as a %s argument.
        rendered = render(redactor, {"event": "attach failed", "detail": one_safe_line(str(exc))})
        assert "hunter2SuperSecret" not in rendered
        assert "db.internal" in rendered, (
            "the host must survive: a redacted DSN that hides WHICH database "
            "failed is a redaction that costs an operator the diagnosis"
        )

    def test_the_exception_object_itself_is_scrubbed_too(
        self, redactor: RedactingProcessor
    ) -> None:
        """The control on the line above. If a future edit passes ``exc``
        rather than ``str(exc)``, that must not reopen the hole."""
        exc = RuntimeError(f"could not connect to {self.DSN}")
        assert "hunter2SuperSecret" not in render(redactor, {"error": exc})


class TestTheShapesTheBrokerSdkActuallyLogs:
    """Probed 27 Oct 2026 against the formats kiteconnect and a logged payload
    produce. The assignment pattern (`key=value`, `key: value`) is defeated by
    one closing quote, so JSON and Python's dict repr passed every credential
    through in clear - api_key, request_token, checksum, access_token - and
    Kite's own `token key:secret` header had no pattern at all."""

    SECRETS = (
        "kitekey123456",
        "ReqTok0123456789abc",
        "deadbeefcafebabe0123456789abcdef",
        "AbCdEf0123456789xyz",
        "pub0123456789abcdef",
    )

    @pytest.mark.parametrize(
        "line",
        [
            pytest.param(
                'Request: POST https://api.kite.trade/session/token {"api_key": "kitekey123456", '
                '"request_token": "ReqTok0123456789abc", '
                '"checksum": "deadbeefcafebabe0123456789abcdef"}',
                id="kiteconnect-request-json",
            ),
            pytest.param(
                'Request: GET https://api.kite.trade/orders {} {"X-Kite-Version": "3", '
                '"Authorization": "token kitekey123456:AbCdEf0123456789xyz"}',
                id="kiteconnect-auth-header",
            ),
            pytest.param(
                '{"access_token": "AbCdEf0123456789xyz", "public_token": "pub0123456789abcdef"}',
                id="session-response-json",
            ),
            pytest.param(
                "{'access_token': 'AbCdEf0123456789xyz', 'user_id': 'AB1234'}",
                id="python-dict-repr",
            ),
            pytest.param(
                "Authorization: token kitekey123456:AbCdEf0123456789xyz",
                id="raw-header-line",
            ),
            pytest.param(
                "> GET /?api_key=kitekey123456&access_token=AbCdEf0123456789xyz HTTP/1.1",
                id="websocket-request-line",
            ),
        ],
    )
    def test_no_credential_survives(self, line: str) -> None:
        out = RedactingProcessor()._scrub_text(line)
        leaked = [s for s in self.SECRETS if s in out]
        assert not leaked, f"leaked {leaked}: {out}"

    def test_a_registered_value_does_not_blind_the_patterns(self) -> None:
        """The layers interfered. With the access token registered as a
        SecretString, value-scrubbing ran first and turned the header into
        "token <key>:***REDACTED***" - a shape the header pattern does not
        match - so the api key stayed in the line. It passed alone and failed
        in the suite, depending on whether an earlier test had registered the
        token. Reproduced here deterministically."""
        SecretString("AbCdEf0123456789xyz", name="KITE_ACCESS_TOKEN")
        out = RedactingProcessor()._scrub_text(
            "Authorization: token kitekey123456:AbCdEf0123456789xyz"
        )
        assert "kitekey123456" not in out
        assert "AbCdEf0123456789xyz" not in out

    def test_the_key_survives_so_the_line_says_what_was_hidden(self) -> None:
        out = RedactingProcessor()._scrub_text('{"access_token": "AbCdEf0123456789xyz"}')
        assert '"access_token"' in out and "REDACTED" in out

    def test_ordinary_fields_are_not_eaten(self) -> None:
        """The control. Instrument tokens are public ids, ``tokens`` is a list
        of them, and an order's status is not a secret."""
        line = (
            '{"symbol": "INFY", "instrument_token": 408065, "tokens": [1, 2], "status": "COMPLETE"}'
        )
        assert RedactingProcessor()._scrub_text(line) == line


class TestASecretStringScrubsItsOwnValue:
    """``register_secret_values`` was never called anywhere, so the layer the
    redactor calls "the real work" was empty. A SecretString now registers its
    value when it is built - holding a credential properly is enough."""

    def test_a_value_held_in_a_secretstring_is_scrubbed_with_no_key_to_match(self) -> None:
        value = "ZxQw9876UnmatchablePlainValue"
        SecretString(value, name="probe")
        # No key name, no pattern shape - only the value itself identifies it.
        out = RedactingProcessor()._scrub_text(f"handshake carried {value} in the payload")
        assert value not in out

    def test_the_longer_secret_is_scrubbed_whole(self) -> None:
        """Longest first: scrubbing a secret that is a substring of another
        before the other would leave the remainder in the line."""
        short, long_ = "PrefixValue1", "PrefixValue1WithASuffix99"
        SecretString(short, name="a")
        SecretString(long_, name="b")
        out = RedactingProcessor()._scrub_text(f"value={long_}")
        assert "WithASuffix99" not in out

    def test_a_short_value_is_not_registered(self) -> None:
        """The control: a seven-character value would redact ordinary words."""
        from algotrader.common.secrets import known_secret_values

        SecretString("RELIANC", name="short")
        assert "RELIANC" not in known_secret_values()


class TestNoisyLibrariesStayQuietAtDebug:
    def test_the_credential_bearing_loggers_are_on_the_list(self) -> None:
        from algotrader.common.logging import NOISY_LIBRARIES

        for name in ("websockets", "kiteconnect", "requests", "urllib3", "httpx"):
            assert name in NOISY_LIBRARIES, name

    def test_root_debug_does_not_turn_them_on(self) -> None:
        """Pinned per logger, so a ROOT set to DEBUG cannot reach them. Levels
        are saved and restored: this must not reconfigure logging for the rest
        of the suite."""
        import logging as std

        from algotrader.common.logging import NOISY_LIBRARIES, quiet_noisy_libraries

        root = std.getLogger()
        saved_root = root.level
        saved = {name: std.getLogger(name).level for name in NOISY_LIBRARIES}
        try:
            root.setLevel(std.DEBUG)
            quiet_noisy_libraries()
            for name in NOISY_LIBRARIES:
                assert std.getLogger(name).getEffectiveLevel() == std.WARNING, name
        finally:
            root.setLevel(saved_root)
            for name, level in saved.items():
                std.getLogger(name).setLevel(level)


class TestTheBackstopCatchesWhatTheAuditProbedPast:
    """Audit SEC-011 (17 Nov 2026). Each line below passed through the shipped
    patterns unchanged: the assignment pattern matched whole words, and ``_``
    is a word character, so ``request_token`` had no boundary before
    ``token``; header values with a scheme word, a bot token in a URL PATH,
    and a quoted passphrase with spaces all had no rule. The fake values are
    assembled at runtime so the repository's secret scanner does not flag
    this file (the test_log_redaction convention)."""

    TOKEN = "abcd" + "1234efgh5678"
    BOT_SECRET = "AAF" + "abcdefghijklmnopqrstuvwxyz0123456"
    BASIC = "dXNlcjpw" + "YXNzd29yZA=="

    @pytest.mark.parametrize(
        ("line", "secret"),
        [
            ("request_token=" + TOKEN, TOKEN),
            ("refresh_token=" + TOKEN, TOKEN),
            ("api_secret=" + TOKEN, TOKEN),
            ("enctoken=" + TOKEN, TOKEN),
            ("checksum=" + TOKEN, TOKEN),
            ("kite_access_token=" + TOKEN, TOKEN),
            ("KITE_API_SECRET=" + TOKEN, TOKEN),
            ("ANTHROPIC_API_KEY=sk-" + "ant-abc", "sk-ant-abc"),
            ("GET /x?request_token=" + TOKEN + "&action=login", TOKEN),
            ("https://api.telegram.org/bot123456789:" + BOT_SECRET + "/sendMessage", BOT_SECRET),
            ("Authorization: Basic " + BASIC, BASIC),
            ('password="my secret pass phrase"', "pass phrase"),
            ("password='my secret pass phrase'", "pass phrase"),
        ],
    )
    def test_the_secret_is_gone(self, line: str, secret: str) -> None:
        out = RedactingProcessor()._scrub_text(line)
        assert secret not in out, out
        assert "REDACTED" in out

    def test_the_key_is_kept_so_the_line_says_what_was_hidden(self) -> None:
        out = RedactingProcessor()._scrub_text("request_token=" + self.TOKEN)
        assert out.startswith("request_token=")

    def test_a_bot_token_keeps_the_route_around_it(self) -> None:
        url = "https://api.telegram.org/bot123456789:" + self.BOT_SECRET + "/sendMessage"
        out = RedactingProcessor()._scrub_text(url)
        assert out.startswith("https://api.telegram.org/bot")
        assert out.endswith("/sendMessage")

    @pytest.mark.parametrize(
        "line",
        [
            "instrument_token=408065 exchange_token=1594",
            '{"instrument_token": 408065, "exchange_token": 1594}',
            "max_tokens=1024 tokens=[1, 2] input_tokens: 512",
            "RELIANCE LONG 120 @ 712.40 stop 705.20",
            "bot_status=ok reboot in 5s",
        ],
    )
    def test_the_control_public_ids_and_counts_survive(self, line: str) -> None:
        assert RedactingProcessor()._scrub_text(line) == line

    @pytest.mark.parametrize(
        "key", ["request_token", "api_secret", "KITE_API_SECRET", "enctoken", "checksum"]
    )
    def test_a_prefixed_key_name_redacts_its_value(self, key: str) -> None:
        assert self.TOKEN not in render(RedactingProcessor(), {key: self.TOKEN})

    def test_a_public_id_key_keeps_its_value(self) -> None:
        out = render(RedactingProcessor(), {"instrument_token": 408065})
        assert "408065" in out


class TestEveryContainerIsScrubbedAndNoneRaises:
    """SEC-011: a namedtuple value raised TypeError inside the logging
    pipeline, and sets and bytes were never scrubbed."""

    def test_a_namedtuple_value_is_scrubbed_and_keeps_its_type(self) -> None:
        from typing import NamedTuple

        class Session(NamedTuple):
            user: str
            access_token: str

        out = RedactingProcessor({KNOWN})(None, "", {"s": Session("AB1234", "opaque-value-xyz")})
        assert isinstance(out["s"], Session)
        assert out["s"].user == "AB1234"
        assert "opaque-value-xyz" not in str(out), "the field NAME access_token must redact"

    def test_a_set_and_a_frozenset_are_scrubbed(self) -> None:
        out = render(RedactingProcessor({KNOWN}), {"a": {KNOWN, "x"}, "b": frozenset({KNOWN})})
        assert KNOWN not in out

    def test_bytes_are_scrubbed(self) -> None:
        out = render(RedactingProcessor({KNOWN}), {"body": KNOWN.encode() + b" tail"})
        assert KNOWN not in out
        assert "tail" in out

    def test_a_namedtuple_logged_through_the_real_pipeline_does_not_raise(self) -> None:
        from typing import NamedTuple

        class Point(NamedTuple):
            x: int
            y: int

        logger = logging.getLogger("redaction-namedtuple")
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(RedactingFilter(RedactingProcessor()))
        logger.addHandler(handler)
        try:
            logger.warning("at %s", Point(1, 2))
        finally:
            logger.removeHandler(handler)
        assert "Point(x=1, y=2)" in stream.getvalue()


class TestTheRedactorIsLinearOnHostileText:
    """QA, 18 Nov 2026: the SEC-011 assignment pattern began its key at every
    word boundary - after each ``-`` inside a run - and every start re-scanned
    the rest of the run. 6 KB of base64url took 0.9 s and 6 KB of ``a-a-``
    2.9 s, so a 200 KB response body echoed into one log line would have held
    the event loop for minutes. The URI pattern did the same from every scheme
    candidate, and from every ``://`` with no ``@`` after it. Each input below
    is 200 KB; at linear cost each takes milliseconds, so the bound is loose
    enough for a loaded machine and still four orders of magnitude under the
    quadratic cost."""

    TOKEN = "abcd" + "1234efgh5678"

    #: Scrubs each hostile run in a CHILD process and prints the seconds each
    #: took. A child, because a quadratic regex cannot be interrupted in-process:
    #: the old patterns would run this for most of an hour before any assertion
    #: was reached, so the timeout is the assertion.
    PROBE = "\n".join(
        [
            "import sys, time",
            "from algotrader.common.logging import RedactingProcessor",
            "token = sys.argv[1]",
            "runs = ['a-' * 100_000, 'Ab3_-x' * 33_000, 'a.' * 100_000, 'x://u:' * 33_000]",
            "for run in runs:",
            "    line = run + ' api_key=' + token + ' postgresql://app:' + token + '@db'",
            "    began = time.perf_counter()",
            "    out = RedactingProcessor()._scrub_text(line)",
            "    assert token not in out",
            "    print(round(time.perf_counter() - began, 3))",
        ]
    )

    def test_long_runs_are_scrubbed_in_linear_time(self) -> None:
        """Dashed, base64url-shaped, dotted, and URI candidates with no '@'."""
        import subprocess
        import sys

        try:
            done = subprocess.run(  # this interpreter, a fixed script
                [sys.executable, "-c", self.PROBE, self.TOKEN],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired:
            pytest.fail("scrubbing 200 KB runs took over 60 s: a redaction pattern is quadratic")
        assert done.returncode == 0, done.stderr[-2000:]
        seconds = [float(x) for x in done.stdout.split()]
        assert len(seconds) == 4, done.stdout
        assert max(seconds) < 2.0, f"seconds per 200 KB run: {seconds}"

    #: Assembled at runtime so the repository's secret scanner does not read
    #: ``cfg.api_key="...`` as a credential (gitleaks generic-api-key, 18 Nov 2026).
    KEY = "api_" + "key="

    @pytest.mark.parametrize(
        ("line", "kept"),
        [
            ("foo=password=" + TOKEN, "foo=password="),  # a key after a non-credential key
            ("--" + KEY + TOKEN, "--" + KEY),  # a run that starts with '-'
            ("cfg." + KEY + TOKEN, "cfg." + KEY),  # a key after a '.'
            ("1-redis://:" + TOKEN + "@cache:6379", "1-redis://:"),  # scheme after a digit run
            ("postgresql://app:" + TOKEN + "/x@db", "postgresql://app:"),  # a '/' in the password
        ],
    )
    def test_anchoring_the_patterns_redacts_no_less(self, line: str, kept: str) -> None:
        """The control for the change above: every shape the old patterns
        caught, including those where they began part-way through a run."""
        out = RedactingProcessor()._scrub_text(line)
        assert self.TOKEN not in out, out
        assert out.startswith(kept), out


class TestAStructuredLineStaysJson:
    """A structured line is scrubbed as data, twice, and still parses (E10-S01).

    The filter used to run the text patterns over the finished JSON, where the
    value of ``x-api-key: ***REDACTED***",`` ends at the next space: the closing
    quote and the comma went with it, and the record could not be read back.
    """

    SECRET = "abcdef" + "123456"

    @pytest.fixture
    def written(self, monkeypatch: pytest.MonkeyPatch) -> Iterator[io.StringIO]:
        root = logging.getLogger()
        saved = (
            root.handlers[:],
            root.level,
            {n: logging.getLogger(n).level for n in NOISY_LIBRARIES},
        )
        settings = structlog.get_config()
        out = io.StringIO()
        monkeypatch.setattr("sys.stdout", out)
        configure_logging(level="INFO", service="probe")
        try:
            yield out
        finally:
            structlog.contextvars.clear_contextvars()
            structlog.configure(**settings)
            root.handlers[:] = saved[0]
            root.setLevel(saved[1])
            for name, level in saved[2].items():
                logging.getLogger(name).setLevel(level)

    @pytest.mark.parametrize(
        "text",
        [
            "invalid x-api-key: " + SECRET,
            "{'api_key': '" + SECRET + "'}",
            '{"access_token": "' + SECRET + '"}',
            "password=" + SECRET,
            'password="' + SECRET + ' two words"',
            "postgresql://app:" + SECRET + "@db/x",
            "Bearer " + SECRET,
        ],
    )
    def test_the_line_parses_and_the_secret_is_gone(self, written: io.StringIO, text: str) -> None:
        get_logger("p").warning("probe", evidence=text, after="kept")
        line = json.loads(written.getvalue())
        assert self.SECRET not in written.getvalue()
        assert "REDACTED" in line["evidence"]
        assert (line["after"], line["message"]) == ("kept", "probe")

    def test_a_value_that_becomes_text_only_when_rendered(self, written: io.StringIO) -> None:
        """Why there is a second scrub: an object's repr is first text here."""
        secret = self.SECRET

        class Request:
            def __repr__(self) -> str:
                return f"Request(api_key={secret})"

        get_logger("p").warning("probe", request=Request(), nested=[{"request": Request()}])
        json.loads(written.getvalue())
        assert self.SECRET not in written.getvalue()

    @pytest.mark.parametrize("held", [SECRET, {"value": SECRET}, [{"value": SECRET}]])
    def test_a_field_that_appears_only_when_rendered(self, written: io.StringIO, held: Any) -> None:
        """structlog lets an object say how it is logged. Its names count too."""

        class Session:
            def __structlog__(self) -> dict[str, Any]:
                return {"access_token": held, "user": "kept"}

        get_logger("p").warning("probe", session=Session())
        assert self.SECRET not in written.getvalue()
        assert json.loads(written.getvalue())["session"]["user"] == "kept"

    @pytest.mark.parametrize("gap", ["\n", "\r\n", "\t", "\u00a0", "\u2028"])
    @pytest.mark.parametrize(
        "text", ["password=%s", "postgresql://app:%s@db/x", "{'password': %s}"]
    )
    def test_a_line_break_does_not_end_a_credential(
        self, written: io.StringIO, text: str, gap: str
    ) -> None:
        """In the finished line a break is an escape, part of the word. Read back
        as data it is whitespace, where the value ends: the rest was printed."""

        class Settings:
            def __repr__(self) -> str:
                return shown

        head, tail = self.SECRET, "9pLw4T" + "nB8sYc"
        shown = text % (head + gap + tail)
        get_logger("p").warning("probe", text=shown, thing=Settings(), error=ValueError(shown))
        json.loads(written.getvalue())
        assert head not in written.getvalue()
        assert tail not in written.getvalue()

    @pytest.mark.parametrize("gap", ["\n", "\t", "\u00a0"])
    @pytest.mark.parametrize("text", ["Bearer%s", "Basic%s", "token%skey1234:", "password%s= "])
    def test_a_break_where_the_shape_has_one_hides_no_less(
        self, written: io.StringIO, text: str, gap: str
    ) -> None:
        """The other side of the test above: here the pattern needs the whitespace."""
        head, sep, rest = text.partition("%s")
        shown = head + gap + rest + self.SECRET

        class Request:
            def __repr__(self) -> str:
                return shown

        assert sep
        get_logger("p").warning("probe", request=Request())
        json.loads(written.getvalue())
        assert self.SECRET not in written.getvalue()

    @pytest.mark.parametrize("value", ["wxyz-" + "opaque-" + "4417", "first-half\nsecond-half"])
    def test_a_known_value_is_found_in_an_objects_own_text(
        self, written: io.StringIO, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        """Nothing around it looks like a credential, and one holds a line break,
        as a private key does."""
        monkeypatch.setattr(log_module._redactor, "_known", {value})

        class Thing:
            def __repr__(self) -> str:
                return f"<Thing {value}>"

        get_logger("p").warning("probe", thing=Thing())
        assert json.loads(written.getvalue())["thing"] == "<Thing ***REDACTED***>"

    def test_the_break_itself_is_kept(self, written: io.StringIO) -> None:
        """The control: only what a credential runs over is lost."""
        text = "first\nsecond\tthird\u00a0fourth"
        get_logger("p").warning("probe", text=text)
        assert json.loads(written.getvalue())["text"] == text

    def test_a_secret_made_of_digits_is_one_as_a_number_too(
        self, written: io.StringIO, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(log_module._redactor, "_known", {"9081726354"})
        get_logger("p").warning("probe", pin=9081726354, nested={"n": [9081726354]}, price=1010.5)
        line = json.loads(written.getvalue())
        assert "9081726354" not in written.getvalue()
        assert line["price"] == 1010.5, "control: another number stays one"

    @pytest.mark.parametrize(
        "fields",
        [
            {"proxy_authorization": SECRET},
            {"headers": {"X-Authorization": SECRET}},
            {"headers": {"password=" + SECRET: 1}},
            {"password=" + SECRET: 1},
        ],
        ids=["field", "nested-field", "nested-key", "key"],
    )
    def test_key_names_are_covered_as_they_were(
        self, written: io.StringIO, fields: dict[str, Any]
    ) -> None:
        get_logger("p").warning("probe", **fields)
        json.loads(written.getvalue())
        assert self.SECRET not in written.getvalue()

    def test_the_first_scrub_does_not_lean_on_the_second(self) -> None:
        """A console line has only the processor's scrub and the filter's."""
        fields = {"headers": {"password=" + self.SECRET: 1}, "password=" + self.SECRET: [1]}
        nested = RedactingProcessor()(None, "warning", {"event": "probe", "request": fields})
        assert self.SECRET not in repr(nested)

    def test_another_filter_does_not_take_the_lines_word_for_it(self, written: io.StringIO) -> None:
        """A handler whose own processor knows a value this process does not."""
        opaque = "wxyz-" + "opaque-" + "4417"
        other = io.StringIO()
        handler = logging.StreamHandler(other)
        handler.addFilter(RedactingFilter(RedactingProcessor({opaque})))
        logging.getLogger("p2").addHandler(handler)
        try:
            get_logger("p2").warning("probe", note=opaque)
        finally:
            logging.getLogger("p2").removeHandler(handler)
        assert opaque not in other.getvalue()

    def test_a_plain_library_line_is_still_scrubbed(self, written: io.StringIO) -> None:
        """The control: only a line this module rendered is exempt."""
        logging.getLogger("lib").warning("api_key=%s", self.SECRET)
        assert self.SECRET not in written.getvalue()
        assert "REDACTED" in written.getvalue()
