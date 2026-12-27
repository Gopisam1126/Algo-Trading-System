"""SIT: a signal session whose AI review keeps failing (E10-S01).

The real :class:`SignalLoop` hands real triggers to a stand-in for the caller
E13-S03 builds, which asks the real client, which talks over real sockets to a
server that behaves like the API on a bad day. The question: **does every
trigger the model did not confirm end as no trade, and does the session carry
on to the next bar whatever the API did to the last one?**

The stand-in is what AC3 asks of a caller: a Recommendation is built from an
:class:`AISuccess`, and there is nothing to build one from otherwise.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest

from algotrader.ai.client import AIClient, AIFailure, FailureReason, Tier
from algotrader.common.config import AIConfig, AITimeouts
from algotrader.common.enums import StrategyState, Timeframe
from algotrader.common.models.trading import AIReview, Recommendation, Trigger
from algotrader.common.secrets import SecretString
from algotrader.signals.loop import StrategyOutcome
from algotrader.strategy.registry import RunnableStrategy
from tests.ai_api import GOOD, KEY, FakeApi, Verdict, client, deployed_logging, message
from tests.unit.test_signal_loop import DAY, Desk, _bar, ist, strategy

Answer = Callable[[asyncio.StreamWriter], Awaitable[None]]


def _http(status: int, body: bytes, *headers: str, length: int | None = None) -> bytes:
    size = len(body) if length is None else length
    head = [f"HTTP/1.1 {status} X", "content-type: application/json", f"content-length: {size}"]
    return ("\r\n".join([*head, *headers]) + "\r\n\r\n").encode() + body


def _json(status: int, body: dict[str, Any], *headers: str) -> Answer:
    async def answer(writer: asyncio.StreamWriter) -> None:
        writer.write(_http(status, json.dumps(body).encode(), *headers))

    return answer


async def _hang(writer: asyncio.StreamWriter) -> None:
    await asyncio.sleep(30)


async def _trickle(writer: asyncio.StreamWriter) -> None:
    """Headers at once, then a byte at a time: never idle, never finished."""
    writer.write(_http(200, b"", length=10_000))
    for _ in range(300):
        writer.write(b" ")
        await writer.drain()
        await asyncio.sleep(0.05)


async def _hang_up(writer: asyncio.StreamWriter) -> None:
    writer.close()


async def _half(writer: asyncio.StreamWriter) -> None:
    writer.write(_http(200, json.dumps(message()).encode()[:80], length=4000))
    await writer.drain()
    writer.close()


CONFIRM = _json(200, message(GOOD))
OVERLOADED = _json(529, {"error": {"type": "overloaded_error"}}, "retry-after-ms: 1")


class Api:
    """One scripted answer per attempt, over sockets that stay open: the client
    asks again on the connection it has, as it does with the real API."""

    def __init__(self) -> None:
        self.script: list[Answer] = []
        self.attempts = 0
        self.connections = 0
        self.port = 0

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
                size = int(head.split("content-length:")[1].split("\r\n")[0])
                await reader.readexactly(size)
                self.attempts += 1
                await self.script.pop(0)(writer)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the client gave up first
        finally:
            writer.close()


class _ToLocalhost(httpx.AsyncBaseTransport):
    """The production URL, carried to the local server over a real connection."""

    def __init__(self, api: Api, scheme: str = "http") -> None:
        self._api = api
        self._scheme = scheme
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.anthropic.com"
        request.url = httpx.URL(f"{self._scheme}://127.0.0.1:{self._api.port}{request.url.path}")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


@pytest.fixture
async def api() -> AsyncIterator[Api]:
    api = Api()
    server = await asyncio.start_server(api.serve, "127.0.0.1", 0)
    api.port = server.sockets[0].getsockname()[1]
    try:
        yield api
    finally:
        server.close()


class Reviewer:
    """What E13-S03 will be: a trigger in, a Recommendation or nothing out."""

    def __init__(self, ai: AIClient) -> None:
        self.ai = ai
        self.recommended: list[Recommendation] = []
        self.skipped: list[FailureReason] = []

    async def submit(self, trigger: Trigger, strategy: RunnableStrategy) -> None:
        result = await self.ai.call(
            Tier.SESSION_REASONING,
            output=Verdict,
            messages=[{"role": "user", "content": f"Confirm {trigger.symbol}?"}],
            max_tokens=512,
        )
        if isinstance(result, AIFailure):
            self.skipped.append(result.reason)
            return
        used = result.record
        review = AIReview(
            verdict=result.output.verdict,
            confidence=str(result.output.confidence),
            timeframe_agreement=trigger.timeframe_agreement,
            thesis_alignment="ALIGNED",
            rationale="stand-in",
            model_used=used.answered_model or used.requested_model,
            latency_ms=used.latency_ms,
        )
        self.recommended.append(Recommendation.build(trigger, review, now=trigger.fired_at))


@pytest.fixture
async def reviewer(api: Api) -> AsyncIterator[Reviewer]:
    cfg = AIConfig(timeouts_sec=AITimeouts(session_reasoning=1))
    key = SecretString(KEY, name="ANTHROPIC_API_KEY")
    ai = AIClient.from_config(cfg, key, transport=_ToLocalhost(api))
    yield Reviewer(ai)
    await ai.aclose()


async def _morning(reviewer: Reviewer, bars: int) -> list[StrategyOutcome]:
    """``bars`` five-minute bars, each firing one ACTIVE strategy."""
    desk = Desk([strategy("probe", StrategyState.ACTIVE)])
    desk.live.submit = reviewer.submit  # type: ignore[method-assign]
    outcomes = []
    for i in range(bars):
        opened = ist(DAY, 9, 15) + dt.timedelta(minutes=5 * i)
        report = await desk.feed(_bar("INFY", Timeframe.M5, opened, 1010 + i))
        outcomes += [d.outcome for d in report.decisions]
    return outcomes


async def test_a_bad_day_at_the_api_trades_only_what_was_confirmed(
    api: Api, reviewer: Reviewer, monkeypatch: pytest.MonkeyPatch
) -> None:
    day: list[tuple[list[Answer], FailureReason | None]] = [
        ([CONFIRM], None),
        ([_json(200, message(GOOD, "refusal"))], FailureReason.REFUSED),
        ([_json(200, message('{"verdict": "CONF', "max_tokens"))], FailureReason.CUT_OFF),
        ([OVERLOADED, OVERLOADED, CONFIRM], None),
        ([OVERLOADED, OVERLOADED, OVERLOADED], FailureReason.SERVER_ERROR),
        ([_hang], FailureReason.TIMEOUT),
        ([_trickle], FailureReason.TIMEOUT),
        ([CONFIRM], None),
        ([OVERLOADED, _hang], FailureReason.TIMEOUT),
        ([_json(401, {"error": {"type": "authentication_error"}})], FailureReason.REJECTED),
        ([CONFIRM], None),
    ]
    api.script = [answer for answers, _ in day for answer in answers]
    with deployed_logging(monkeypatch) as out:
        outcomes = await _morning(reviewer, len(day))
        written = out.getvalue()

    assert outcomes == [StrategyOutcome.ROUTED] * len(day), "a failed review stopped the loop"
    assert reviewer.skipped == [reason for _, reason in day if reason is not None]
    confirmed = [i for i, (_, reason) in enumerate(day) if reason is None]
    assert [r.emitted_at for r in reviewer.recommended] == [
        ist(DAY, 9, 20) + dt.timedelta(minutes=5 * i) for i in confirmed
    ]
    assert api.script == [], "every scripted answer was asked for, and no more"
    # A connection the client gave up on is not used again; any other is.
    assert api.connections == 1 + sum(reason is FailureReason.TIMEOUT for _, reason in day)

    lines = [json.loads(line) for line in written.splitlines() if '"ai_call"' in line]
    assert [line["outcome"] for line in lines] == [r.value if r else "ok" for _, r in day]
    assert [line["http_statuses"] for line in lines] == [
        [200], [200], [200], [529, 529, 200], [529, 529, 529], [], [200], [200], [529], [401], [200]
    ]  # fmt: skip
    assert all(
        line["service"] == "ai-test" and line["tier"] == "session_reasoning" for line in lines
    )
    assert KEY not in written


@pytest.mark.parametrize("broken", [_hang_up, _half], ids=["hangs-up", "half-a-reply"])
async def test_a_connection_lost_three_times_is_no_trade_and_then_recovers(
    api: Api, reviewer: Reviewer, broken: Answer
) -> None:
    reviewer.ai._limits[Tier.SESSION_REASONING] = 20  # room for the SDK's real backoff
    api.script = [broken, broken, broken, CONFIRM]
    await _morning(reviewer, 2)
    assert reviewer.skipped == [FailureReason.CONNECTION]
    assert len(reviewer.recommended) == 1
    assert api.attempts == 4


async def test_a_handshake_that_stalls_ends_with_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sixty calls to a server that never finishes the handshake: each ends at its
    limit, and none goes on to another attempt.

    The limits are spread over the moment the connection's own timer runs out, where
    a lost cancellation once let calls through (24 Dec 2026). Whether the two meet
    is chance, so this test does not hold that fix: the unit tests of a lost
    cancellation do.
    """
    monkeypatch.setattr("algotrader.ai.client.CONNECT_TIMEOUT_SEC", 1.0)
    calls, opened = 60, 0

    async def silent(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal opened
        opened += 1
        await asyncio.sleep(30)

    server = await asyncio.start_server(silent, "127.0.0.1", 0, backlog=200)
    api = Api()
    api.port = server.sockets[0].getsockname()[1]
    ai = AIClient.from_config(
        AIConfig(),
        SecretString(KEY, name="ANTHROPIC_API_KEY"),
        transport=_ToLocalhost(api, "https"),
    )
    # A process's first request also looks up what it runs on, which can take most
    # of a second: the calls below would end before they had opened a connection.
    warm = client(FakeApi())
    await warm.call(Tier.SESSION_REASONING, output=Verdict, messages=[], max_tokens=64)

    async def ask(i: int) -> Any:
        await asyncio.sleep(i * 0.002)
        by = dt.datetime.now(dt.UTC) + dt.timedelta(seconds=0.99 + (i % 12) * 0.005)
        return await ai.call(
            Tier.SESSION_REASONING, output=Verdict, messages=[], max_tokens=64, finish_by=by
        )

    results = await asyncio.gather(*(ask(i) for i in range(calls)))
    await asyncio.sleep(0.6)  # the SDK's wait before a first retry is 0.5 s at most
    server.close()
    await ai.aclose()

    assert {type(r) for r in results} == {AIFailure}
    assert {r.reason for r in results} == {FailureReason.TIMEOUT}
    assert max(r.record.latency_ms for r in results) < 3000
    assert 0 < opened <= calls, f"a second attempt went out ({opened})"


async def test_no_server_at_all_is_no_trade(reviewer: Reviewer, api: Api) -> None:
    reviewer.ai._limits[Tier.SESSION_REASONING] = 20
    api.port = 1  # nothing listens here
    outcomes = await _morning(reviewer, 1)
    assert outcomes == [StrategyOutcome.ROUTED]
    assert reviewer.recommended == []
    assert reviewer.skipped[0] in (FailureReason.CONNECTION, FailureReason.TIMEOUT)
