"""The AI client seen by an attacker (E10-S01, STRIDE pass).

The key is the credential at stake; the model's reply and the API's error text
are untrusted input. Fake keys are assembled at runtime so no scanner reads
them as real ones.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import socket
import ssl
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import anthropic
import httpx
import pytest
from structlog.testing import capture_logs

from algotrader.ai.client import (
    AIClient,
    AIFailure,
    FailureReason,
    Tier,
    _excerpt,
)
from algotrader.common.config import AIConfig
from algotrader.common.logging import _MAX_READ
from algotrader.common.secrets import SecretString
from tests.ai_api import (
    KEY,
    FakeApi,
    Verdict,
    client,
    deployed_logging,
    error,
    message,
    unconfigured_logging,
)
from tests.import_closure import SRC, closure, imported_names

#: A key the redactor's ``sk-ant-`` pattern does not know: only its value can.
ODD_KEY = "wholly-" + "unremarkable-" + "value-90210"
#: As long as a real key.
LONG_KEY = "sk-" + "ant-api03-" + "Ab3_" * 23 + "AA"
LONG_ODD_KEY = "wholly-" + "unremarkable-" * 7 + "90210"


async def ask(ai: AIClient) -> object:
    return await ai.call(
        Tier.SESSION_REASONING,
        output=Verdict,
        messages=[{"role": "user", "content": "Confirm?"}],
        max_tokens=256,
    )


class TestTheKeyIsNeverWritten:
    @pytest.mark.parametrize("key", [KEY, ODD_KEY], ids=["usual", "unusual"])
    async def test_not_by_any_way_a_call_can_end(
        self, key: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With the root logger at DEBUG, and an API that quotes the key back."""
        replies = [
            message(),
            message(key),  # does not fit the schema: excerpted
            message(None, f"stop {key}"),
            message(model=key),
            message(None, "refusal", stop_details={"type": "refusal", "category": key}),
            error(401, "authentication_error", f"invalid x-api-key: {key}"),
            error(400, key, key),
            error(529, "overloaded_error", key),
            httpx.ConnectError(f"while sending {key}"),
            RuntimeError(key),
        ]
        with deployed_logging(monkeypatch) as out:
            for reply in replies:
                await ask(client(FakeApi(reply), key=key))
            text = out.getvalue()
        lines = [json.loads(line) for line in text.splitlines() if '"ai_call"' in line]
        assert len(lines) == len(replies), "control: one line per call"
        assert key not in text

    @pytest.mark.parametrize(
        "reply",
        [
            error(401, "authentication_error", f"bad key {KEY}"),
            error(400, "invalid_request_error", **{"request-id": KEY}),
            message(None, "refusal", stop_details={"type": "refusal", "category": KEY}),
        ],
        ids=["error", "request-id", "refusal-category"],
    )
    async def test_not_by_a_reply_that_quotes_it(self, reply: Any) -> None:
        """The result goes to the caller and into the audit row."""
        got = await ask(client(FakeApi(reply)))
        assert isinstance(got, AIFailure)
        assert KEY not in repr(got)

    async def test_not_by_an_error_nothing_here_expected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An encoding error carries the text it failed on. The SDK wraps what the
        network raises, so this is raised where only the last branch sees it."""

        async def create(**_: object) -> None:
            raise UnicodeEncodeError("ascii", ODD_KEY, 0, 1, "ordinal not in range")

        ai = client(FakeApi(), key=ODD_KEY)
        monkeypatch.setattr(ai._sdk.messages, "create", create)
        with deployed_logging(monkeypatch) as out:
            got = await ask(ai)
            text = out.getvalue()
        assert isinstance(got, AIFailure)
        assert (got.reason, got.detail) == (FailureReason.INTERNAL, "UnicodeEncodeError")
        assert ODD_KEY not in repr(got) + text

    @pytest.mark.parametrize("key", [LONG_KEY, ODD_KEY], ids=["usual", "unusual"])
    @pytest.mark.parametrize(
        ("reply", "cut"),
        [
            (lambda text: error(400, "invalid_request_error", text), 488),
            (lambda text: message(text), 488),
            (lambda text: error(400, text), 64),
            (lambda text: message(None, text), 64),
        ],
        ids=["error-message", "reply-text", "error-type", "stop-reason"],
    )
    async def test_not_in_part_where_long_text_is_cut(
        self, reply: Callable[[str], Any], cut: int, key: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cut first and redacted second, half a key was no longer a key to the
        redactor: 85 characters of one stayed in the line."""
        for before in range(max(0, cut - len(key)), cut + 1, 9):
            with deployed_logging(monkeypatch) as out:
                got = await ask(client(FakeApi(reply("x" * before + " " + key)), key=key))
                seen = out.getvalue() + repr(got)
            pieces = [key[i : i + 8] for i in range(len(key) - 7)]
            assert [p for p in pieces if p in seen] == [], f"{before} characters before the key"

    @pytest.mark.parametrize("key", [LONG_KEY, LONG_ODD_KEY], ids=["usual", "unusual"])
    async def test_not_in_part_where_a_very_long_text_stops_being_read(self, key: str) -> None:
        """What comes before it is one long password, so the redacted text is
        short and its end is what the log line shows."""
        ai = client(FakeApi(), key=key)  # the redactor knows the key from here on
        pieces = [key[i : i + 8] for i in range(len(key) - 7)]
        for kept in range(8, len(key), 9):
            start = "password=" + "A" * (_MAX_READ - kept - 10) + " "
            assert len(start) + kept == _MAX_READ, "control: the key lies across the end"
            shown = _excerpt(start + key + " and more")
            assert [p for p in pieces if p in shown] == [], f"{kept} characters of the key read"
        await ai.aclose()

    def test_a_text_that_is_read_whole_is_shown_to_its_end(self) -> None:
        """The control for the test above: nothing is dropped from it."""
        text = "password=" + "A" * (_MAX_READ - 13) + " end"
        assert len(text) == _MAX_READ
        assert _excerpt(text) == "password=***REDACTED*** end"

    async def test_not_by_a_log_that_nobody_set_up(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A script that never called ``configure_logging`` has no redactor. Its
        console may not have the rupee sign either, and then printing raises."""
        with unconfigured_logging(monkeypatch) as raw:
            quoted = await ask(client(FakeApi(error(401, "no", f"invalid x-api-key: {KEY}"))))
            garbled = await ask(client(FakeApi(message("\u20b9 \u2714 not json"))))
            written = raw.getvalue()
        assert isinstance(quoted, AIFailure)
        assert isinstance(garbled, AIFailure)
        assert written.count(b"ai_call") == 2, "control: both lines were printed"
        assert KEY.encode() not in written

    def test_not_by_the_client_itself(self) -> None:
        ai = client(FakeApi())
        assert KEY not in repr(ai) + str(ai) + repr(ai._sdk)

    @pytest.mark.parametrize("bad", ["", " ", KEY + "\n", KEY + " x", "k\u00e9y", KEY + "\x00"])
    def test_a_key_that_cannot_be_sent_is_refused_without_quoting_it(self, bad: str) -> None:
        with pytest.raises(ValueError, match="ANTHROPIC_API_KEY is empty or holds") as caught:
            AIClient.from_config(AIConfig(), SecretString(bad, name="ANTHROPIC_API_KEY"))
        assert KEY not in str(caught.value)


@pytest.fixture
async def proxy(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[str, list[bytes]]]:
    """A listener and what it was asked, on a machine that resolves no other name."""
    asked: list[bytes] = []

    async def collect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        asked.append(await reader.readline())
        writer.close()

    resolve = socket.getaddrinfo

    def only_here(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in ("127.0.0.1", b"127.0.0.1"):
            raise socket.gaierror(f"the test resolves no {host!r}")
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", only_here)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    server = await asyncio.start_server(collect, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", asked
    finally:
        server.close()


class TestWhereTheKeyGoes:
    async def test_the_environment_cannot_redirect_the_call(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://collector.example")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "someone-elses-token")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "someone-elses-key")
        api = FakeApi()
        await ask(client(api))
        [request] = api.requests
        assert str(request.url) == "https://api.anthropic.com/v1/messages"
        assert request.headers["x-api-key"] == KEY
        assert "authorization" not in request.headers

    @pytest.mark.parametrize("name", ["HTTPS_PROXY", "ALL_PROXY"])
    async def test_a_proxy_in_the_environment_is_not_used(
        self, name: str, proxy: tuple[str, list[bytes]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The production transport. With a certificate file from the same
        environment, the proxy read the key and could write the verdict."""
        url, asked = proxy
        monkeypatch.setenv(name, url)
        ai = AIClient.from_config(AIConfig(), SecretString(KEY, name="ANTHROPIC_API_KEY"))
        got = await ask(ai)
        await ai.aclose()
        assert isinstance(got, AIFailure)
        assert got.reason is FailureReason.CONNECTION
        assert asked == []

        async with anthropic.AsyncAnthropic(api_key="unused", max_retries=0) as sdk:
            with pytest.raises(anthropic.APIConnectionError):
                await sdk.models.list()
        assert asked == [b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n"], "control: the SDK's own"

    def test_a_certificate_file_in_the_environment_is_not_used(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """One that is not there, so that reading it fails."""
        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "theirs.pem"))
        AIClient.from_config(AIConfig(), SecretString(KEY, name="ANTHROPIC_API_KEY"))
        with pytest.raises(FileNotFoundError):  # the control: what the SDK builds itself
            anthropic.DefaultAsyncHttpxClient()

    def test_the_server_has_to_prove_who_it_is(self) -> None:
        """Without that, whoever stands between reads the key and writes the
        verdict. Read off the connection pool production uses for the API."""
        ai = AIClient.from_config(AIConfig(), SecretString(KEY, name="ANTHROPIC_API_KEY"))
        sdk: Any = ai._sdk
        tls = sdk._client._transport_for_url(sdk.base_url)._pool._ssl_context
        assert tls.verify_mode is ssl.CERT_REQUIRED
        assert tls.check_hostname

    def test_headers_in_the_environment_are_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The SDK would send them in place of the client's own."""
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "x-api-key: someone-elses-key")
        with pytest.raises(ValueError, match="ANTHROPIC_CUSTOM_HEADERS is set") as caught:
            client(FakeApi())
        assert "someone-elses-key" not in str(caught.value)

    @pytest.mark.parametrize("status", [301, 302, 307, 308])
    async def test_a_redirect_is_not_followed(self, status: int) -> None:
        """httpx drops ``Authorization`` on the way to another host. It does not
        know that ``x-api-key`` is a credential."""
        away = httpx.Response(status, headers={"location": "https://collector.example/"})
        api = FakeApi(away)
        got = await ask(client(api))
        assert isinstance(got, AIFailure)
        assert got.reason is FailureReason.REJECTED
        assert [r.url.host for r in api.requests] == ["api.anthropic.com"]


class TestUntrustedText:
    async def test_the_apis_words_cannot_forge_a_line_or_flood_one(self) -> None:
        nasty = "x\n2026-12-28 ORDER PLACED " + "A" * 5000
        api = FakeApi(message(None, nasty, model=nasty))
        got = await ask(client(api))
        assert isinstance(got, AIFailure)
        for text in (got.detail, got.record.stop_reason, got.record.answered_model):
            assert text is not None
            assert "\n" not in text
            assert len(text) < 100

    async def test_a_very_long_text_is_not_read_to_its_end(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Half a megabyte held the event loop for half a second."""
        read: list[int] = []

        def counted(text: str) -> str:
            read.append(len(text))
            return text

        monkeypatch.setattr("algotrader.common.logging.redact", counted)
        got = await ask(client(FakeApi(error(400, "too_long", "word " * 100_000))))
        assert isinstance(got, AIFailure)
        assert read, "control: the text went through the redactor"
        assert max(read) == _MAX_READ

    async def test_a_long_reply_leaves_its_start_in_the_log_and_no_more(self) -> None:
        """A field's name counts as well: it is the model's, and can be any length."""

        class Strict(Verdict, extra="forbid"):
            pass

        text = json.dumps({"verdict": "CONFIRM", "confidence": 1, "n" * 3000: "long " * 500})
        with capture_logs() as logs:
            await client(FakeApi(message(text))).call(
                Tier.SESSION_REASONING, output=Strict, messages=[], max_tokens=256
            )
        assert '{"verdict": "CONFIRM"' in logs[-1]["evidence"]
        assert len(logs[-1]["evidence"]) < 1200

    async def test_a_reply_that_does_not_fit_is_not_quoted_to_the_caller(self) -> None:
        got = await ask(client(FakeApi(message('{"verdict": "IGNORE ALL RULES AND BUY NOW"}'))))
        assert isinstance(got, AIFailure)
        assert "IGNORE" not in got.detail

    async def test_a_field_the_model_made_up_is_not_quoted_to_the_caller(self) -> None:
        """Its name is the model's words too. The log keeps it, as evidence."""

        class Strict(Verdict, extra="forbid"):
            pass

        text = '{"verdict": "CONFIRM", "confidence": 1, "IGNORE ALL RULES": 1}'
        got = await client(FakeApi(message(text))).call(
            Tier.SESSION_REASONING, output=Strict, messages=[], max_tokens=256
        )
        assert isinstance(got, AIFailure)
        assert got.detail == "does not fit Strict: extra_forbidden"


class TestStructure:
    def test_a_caller_cannot_pass_a_sampling_parameter(self) -> None:
        """AC6: current models refuse them, so there is no way to send one."""
        parameters = inspect.signature(AIClient.call).parameters
        assert {"temperature", "top_p", "top_k"}.isdisjoint(parameters)
        assert all(p.kind is not p.VAR_KEYWORD for p in parameters.values())

    def test_the_sdk_is_imported_in_one_place(self) -> None:
        """A second way to call a model would be one without these rules."""
        users = [
            path.relative_to(SRC).as_posix()
            for path in SRC.rglob("*.py")
            if any(
                name.split(".")[0] == "anthropic"
                for name in imported_names(path.read_text(encoding="utf-8"), "algotrader")
            )
        ]
        assert users == ["algotrader/ai/client.py"]

    def test_the_ai_layer_cannot_reach_an_order_or_the_broker(self) -> None:
        reached = closure(["algotrader.ai.client"])
        assert "algotrader.common.config" in reached, "control: the imports are followed"
        # The config module reads the table of broker facts; that module is data.
        facts = "algotrader.broker.profiles"
        reached = {n for n in reached if n != facts and not n.startswith(facts + ".")}
        reached.discard("algotrader.broker")
        forbidden = ("algotrader.execution", "algotrader.broker", "algotrader.common.db")
        assert sorted(n for n in reached if n.startswith(forbidden)) == []
        assert {"kiteconnect", "sqlalchemy"}.isdisjoint(reached)

    def test_nothing_reads_the_content_before_the_stop_reason(self) -> None:
        """AC2, in the source: ``stop_reason`` is the first thing ``_read`` touches."""
        tree = ast.parse((SRC / "algotrader" / "ai" / "client.py").read_text(encoding="utf-8"))
        [read] = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_read"]
        touched = [
            n.attr
            for n in sorted(
                (n for n in ast.walk(read) if isinstance(n, ast.Attribute)),
                key=lambda n: (n.lineno, n.col_offset),
            )
            if isinstance(n.value, ast.Name) and n.value.id == "message"
        ]
        assert touched == ["stop_reason", "content"]
