"""The AI client: one call, one typed result (E10-S01, acceptance criteria 2-6).

Each test drives :meth:`AIClient.call` on the client production builds, with
only the network replaced (``tests/ai_api.py``).
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import gc
import json
import time
from collections import Counter
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from structlog.testing import capture_logs

from algotrader.ai.client import (
    MAX_RETRIES,
    AIClient,
    AIFailure,
    AIResult,
    AISuccess,
    FailureReason,
    Tier,
)
from algotrader.common.config import AIConfig, AIModels, AITimeouts
from algotrader.common.tasks import STOP_AGAIN_SECONDS, end_task
from tests.ai_api import GOOD, FakeApi, Verdict, client, error, message

NOW = dt.datetime(2026, 12, 28, 3, 15, tzinfo=dt.UTC)  # 08:45 IST


async def ask(ai: AIClient, tier: Tier = Tier.SESSION_REASONING, **over: Any) -> AIResult[Verdict]:
    request: dict[str, Any] = {
        "output": Verdict,
        "messages": [{"role": "user", "content": "Confirm this trade?"}],
        "max_tokens": 1024,
    }
    return await ai.call(tier, **(request | over))


async def failure(ai: AIClient, tier: Tier = Tier.SESSION_REASONING, **over: Any) -> AIFailure:
    result = await ask(ai, tier, **over)
    assert isinstance(result, AIFailure), result
    return result


class Clock:
    """The client's stopwatch, moved only by the test."""

    def __init__(self) -> None:
        self.seconds = 100.0

    def __call__(self) -> float:
        return self.seconds

    def reply_after(self, seconds: float, reply: Any = None) -> Callable[..., Any]:
        """An API that takes ``seconds`` by this clock and none by the real one."""

        async def answer(_: httpx.Request) -> httpx.Response:
            self.seconds += seconds
            return httpx.Response(200, json=reply or message())

        return answer


async def hang(_: httpx.Request) -> httpx.Response:
    await asyncio.sleep(60)
    raise AssertionError("the call outlived its limit")


async def loses_the_cancellation(_: httpx.Request) -> httpx.Response:
    """The HTTP library when a timer of its own runs out with the limit: it takes
    the one cancellation for that timer's, and reports an attempt that timed out."""
    try:
        await asyncio.sleep(60)
    except asyncio.CancelledError:
        raise httpx.ReadTimeout("the attempt's own timer") from None
    raise AssertionError("the call outlived its limit")


async def slow(_: httpx.Request) -> httpx.Response:
    await asyncio.sleep(5)
    return httpx.Response(200, json=message())


async def nothing_more_happens(api: FakeApi) -> None:
    """Long enough for the SDK's wait before a first retry (0.5 s at most)."""
    sent = len(api.requests)
    await asyncio.sleep(0.6)
    assert len(api.requests) == sent, "a request went out after the call had ended"
    assert asyncio.all_tasks() == {asyncio.current_task()}, "something is still running"


class TestAnAnswer:
    async def test_a_finished_reply_is_validated_and_returned(self) -> None:
        result = await ask(client(FakeApi()))
        assert isinstance(result, AISuccess)
        assert result.output == Verdict(verdict="CONFIRM", confidence=0.8)

    async def test_thinking_before_the_text_is_not_the_answer(self) -> None:
        """The configured models think by default: a thinking block comes first."""
        thinking = {"type": "thinking", "thinking": "", "signature": "s"}
        reply = message(content=[thinking, {"type": "text", "text": GOOD}])
        assert isinstance(await ask(client(FakeApi(reply))), AISuccess)

    async def test_each_tier_asks_its_own_configured_model(self) -> None:
        cfg = AIConfig(
            models=AIModels(
                deep_synthesis="claude-opus-5-5",
                session_reasoning="claude-sonnet-5-5",
                news_triage="claude-haiku-4-5-20251001",
            ),
            timeouts_sec=AITimeouts(deep_synthesis=5, news_triage=5),
        )
        asked = {}
        for tier in Tier:
            api = FakeApi()
            await ask(client(api, cfg), tier)
            asked[tier.value] = api.body["model"]
        assert asked == cfg.models.model_dump()

    def test_the_tiers_are_exactly_the_configured_ones(self) -> None:
        tiers = {t.value for t in Tier}
        assert tiers == set(AIModels.model_fields) == set(AITimeouts.model_fields)

    async def test_a_tiers_plain_name_does(self) -> None:
        """It raised, after the answer had been paid for."""
        result = await ask(client(FakeApi()), "session_reasoning")
        assert isinstance(result, AISuccess)
        assert result.record.tier == "session_reasoning"

    @pytest.mark.parametrize("tier", ["nonsense", None, ["session_reasoning"]])
    async def test_a_tier_that_does_not_exist_is_a_failure_and_no_call(self, tier: Any) -> None:
        api = FakeApi()
        got = await failure(client(api), tier)
        assert (got.reason, api.requests) == (FailureReason.INTERNAL, [])
        assert (got.record.tier, got.record.requested_model) == (str(tier), None)


class TestStopReasonComesBeforeContent:
    """AC2. The content of every one of these is a VALID answer, so a client
    that read it first would return a verdict the model never finished giving."""

    @pytest.mark.parametrize(
        ("stop", "reason"),
        [
            ("refusal", FailureReason.REFUSED),
            ("max_tokens", FailureReason.CUT_OFF),
            ("model_context_window_exceeded", FailureReason.CUT_OFF),
            ("schema_enforcement_failed", FailureReason.INVALID_OUTPUT),
            ("stop_sequence", FailureReason.UNEXPECTED_STOP),
            ("tool_use", FailureReason.UNEXPECTED_STOP),
            ("pause_turn", FailureReason.UNEXPECTED_STOP),
            ("a_reason_added_next_year", FailureReason.UNEXPECTED_STOP),
            (None, FailureReason.UNEXPECTED_STOP),
        ],
    )
    async def test_anything_but_finished_is_a_typed_failure(
        self, stop: str | None, reason: FailureReason
    ) -> None:
        got = await failure(client(FakeApi(message(GOOD, stop))))
        assert got.reason is reason
        assert got.record.stop_reason == stop

    @pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
    @pytest.mark.parametrize("text", [None, "", '{"verdict": "CONF', "I can't help with that."])
    async def test_unreadable_content_does_not_hide_the_stop_reason(
        self, stop: str, text: str | None
    ) -> None:
        """What ``messages.parse()`` raises a ValidationError on."""
        got = await failure(client(FakeApi(message(text, stop))))
        assert got.reason in (FailureReason.REFUSED, FailureReason.CUT_OFF)

    async def test_a_refusal_keeps_its_category(self) -> None:
        details = {"type": "refusal", "category": "general_harms", "explanation": None}
        got = await failure(client(FakeApi(message(None, "refusal", stop_details=details))))
        assert got.record.refusal_category == "general_harms"

    async def test_a_failure_has_no_output_to_read(self) -> None:
        """The structure AC3 rests on: no verdict exists on this type."""
        got = await failure(client(FakeApi(message(GOOD, "refusal"))))
        assert not hasattr(got, "output")

    async def test_a_result_cannot_be_changed_afterwards(self) -> None:
        good = await ask(client(FakeApi()))
        bad = await failure(client(FakeApi(message(GOOD, "refusal"))))
        for result, name in ((good, "output"), (bad, "reason"), (good.record, "stop_reason")):
            with pytest.raises(dataclasses.FrozenInstanceError):
                setattr(result, name, None)


class TestOutputThatDoesNotFit:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "not json",
            "[]",
            "{}",
            '{"verdict": "CONFIRM"}',
            '{"verdict": "CONFIRM", "confidence": 1.5}',  # a bound the API cannot enforce
            '{"verdict": "CONFIRM", "confidence": null}',
        ],
    )
    async def test_it_is_refused(self, text: str) -> None:
        got = await failure(client(FakeApi(message(text))))
        assert got.reason is FailureReason.INVALID_OUTPUT

    @pytest.mark.parametrize("texts", [[], [GOOD, GOOD]])
    async def test_there_is_exactly_one_answer(self, texts: list[str]) -> None:
        blocks = [{"type": "text", "text": t} for t in texts]
        got = await failure(client(FakeApi(message(content=blocks))))
        assert got.reason is FailureReason.INVALID_OUTPUT
        assert got.detail == f"{len(texts)} text blocks, expected 1"

    @pytest.mark.parametrize(
        "reply",
        [
            httpx.Response(200, text="<html>gateway</html>", headers={"content-type": "text/html"}),
            httpx.Response(200, text="{", headers={"content-type": "application/json"}),
            httpx.Response(200, json={}),
            httpx.Response(200, json=[]),
            httpx.Response(200, json=message(content=None)),
            httpx.Response(200, json=message(usage=None, stop_reason=7)),
        ],
        ids=["html", "broken-json", "empty-object", "list", "null-content", "wrong-types"],
    )
    async def test_a_200_that_is_not_a_message_is_a_failure(self, reply: httpx.Response) -> None:
        assert (await failure(client(FakeApi(reply)))).reason in (
            FailureReason.INTERNAL,
            FailureReason.UNEXPECTED_STOP,
        )


class TestTheTimeLimit:
    """AC3 and AC4: the limit covers the whole call, retries and waits included."""

    async def test_a_call_that_outlives_its_tier_is_a_timeout(self) -> None:
        cfg = AIConfig(timeouts_sec=AITimeouts(session_reasoning=1))
        started = time.monotonic()
        got = await failure(client(FakeApi(hang), cfg))
        assert got.reason is FailureReason.TIMEOUT
        assert 0.9 < time.monotonic() - started < 5
        assert got.record.latency_ms >= 900

    async def test_a_server_that_asks_for_a_long_wait_does_not_get_it(self) -> None:
        """A 429 with Retry-After 30 s: the wait is inside the limit, not after it.
        The record keeps what the API said, or a rate limit reads as a slow model."""
        cfg = AIConfig(timeouts_sec=AITimeouts(session_reasoning=1))
        headers = {"retry-after": "30", "request-id": "req_429"}
        limited = httpx.Response(429, json={}, headers=headers)
        api = FakeApi(error(529, "overloaded_error"), limited)
        started = time.monotonic()
        got = await failure(client(api, cfg))
        assert got.reason is FailureReason.TIMEOUT
        assert time.monotonic() - started < 5
        assert len(api.requests) == 2
        assert got.record.http_statuses == (529, 429)
        assert got.record.request_id == "req_429"

    async def test_a_lost_cancellation_does_not_stretch_the_limit(self) -> None:
        """It did: the SDK retried, and the retry's verdict came back as an answer."""
        api = FakeApi(loses_the_cancellation, slow)
        ai = client(api)
        ai._now = lambda: NOW
        started = time.monotonic()
        got = await failure(ai, finish_by=NOW + dt.timedelta(seconds=0.2))
        assert got.reason is FailureReason.TIMEOUT
        assert time.monotonic() - started < 3, "it waited for the retry"
        await nothing_more_happens(api)

    async def test_a_lost_cancellation_does_not_keep_a_cancelled_call_alive(self) -> None:
        api = FakeApi(loses_the_cancellation, slow)
        task = asyncio.create_task(ask(client(api)))
        while not api.requests:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await nothing_more_happens(api)

    async def test_a_call_that_timed_out_leaves_nothing_running(self) -> None:
        """The control: the usual case, where the first cancellation is enough."""
        api = FakeApi(hang)
        ai = client(api)
        ai._now = lambda: NOW
        await failure(ai, finish_by=NOW + dt.timedelta(seconds=0.2))
        await nothing_more_happens(api)

    async def test_a_request_that_fails_as_it_is_stopped_is_not_a_lost_error(self) -> None:
        """asyncio reports an exception nobody looked at, traceback and all."""
        reported: list[dict[str, Any]] = []
        asyncio.get_running_loop().set_exception_handler(lambda _, what: reported.append(what))

        async def fails() -> None:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                raise RuntimeError("while stopping") from None

        task = asyncio.create_task(fails())
        await asyncio.sleep(0)
        end_task(task)
        await asyncio.sleep(3 * STOP_AGAIN_SECONDS)
        assert task.done()
        del task
        gc.collect()
        assert reported == []

    async def test_an_attempt_has_a_timer_for_its_connection_only(self) -> None:
        """Any other would end with the limit or after it, and is one more timer to
        take the cancellation. This one leaves time for a retry."""
        api = FakeApi()
        await ask(client(api))
        timers = {"connect": 5.0, "read": None, "write": None, "pool": None}
        assert api.requests[0].extensions["timeout"] == timers

    async def test_a_request_cancelled_from_inside_does_not_cancel_the_caller(self) -> None:
        async def cancelled(_: httpx.Request) -> httpx.Response:
            raise asyncio.CancelledError

        got = await failure(client(FakeApi(cancelled)))
        assert got.reason is FailureReason.INTERNAL
        assert got.detail == "the request was cancelled, not the call"

    async def test_slow_attempts_share_one_limit(self) -> None:
        """Each attempt is quick enough on its own; together they are not."""

        async def slow_529(_: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.4)
            return error(529, "overloaded_error")

        cfg = AIConfig(timeouts_sec=AITimeouts(session_reasoning=1))
        api = FakeApi(slow_529)
        assert (await failure(client(api, cfg))).reason is FailureReason.TIMEOUT
        assert len(api.requests) > 1

    async def test_the_callers_finish_time_ends_the_call(self) -> None:
        ai = client(FakeApi(hang))
        ai._now = lambda: NOW
        got = await failure(ai, Tier.DEEP_SYNTHESIS, finish_by=NOW + dt.timedelta(seconds=0.2))
        assert got.reason is FailureReason.TIMEOUT
        assert got.detail == "no answer within 0.2 s"

    async def test_the_earlier_of_the_two_limits_wins(self) -> None:
        cfg = AIConfig(timeouts_sec=AITimeouts(session_reasoning=1))
        ai = client(FakeApi(hang), cfg)
        ai._now = lambda: NOW
        got = await failure(ai, finish_by=NOW + dt.timedelta(hours=1))
        assert got.detail == "no answer within 1 s"

    @pytest.mark.parametrize("late", [0, 1, 3600])
    async def test_a_finish_time_already_past_makes_no_call(self, late: int) -> None:
        """Asked of a client that has already made a call. The SDK waits once, on
        its first, and there the deadline would end the call before it was sent
        whether or not anything had checked."""
        api = FakeApi()
        ai = client(api)
        assert isinstance(await ask(ai), AISuccess)
        ai._now = lambda: NOW
        got = await failure(ai, finish_by=NOW - dt.timedelta(seconds=late))
        assert got.reason is FailureReason.TIMEOUT
        assert got.detail == "the finish time had already passed"
        assert len(api.requests) == 1

    @pytest.mark.parametrize(
        ("took", "in_time"), [(29.9, True), (30.0, True), (30.1, False), (300.0, False)]
    )
    async def test_an_answer_in_hand_after_the_limit_is_not_an_answer(
        self, took: float, in_time: bool
    ) -> None:
        """The wait ends only once the event loop is free. A reply handled late,
        because something else had held the loop, came back as a success."""
        clock = Clock()
        ai = client(FakeApi(clock.reply_after(took)))
        ai._monotonic = clock
        result = await ask(ai)
        assert isinstance(result, AISuccess) is in_time
        if isinstance(result, AIFailure):
            assert result.reason is FailureReason.TIMEOUT
            assert result.detail == "the answer was in hand only after 30 s"
            assert result.record.output_tokens == 85, "it was paid for, and is recorded"

    async def test_an_answer_in_hand_after_the_callers_finish_time_is_not_one(self) -> None:
        """The same, against the earlier of the two limits."""
        clock = Clock()
        ai = client(FakeApi(clock.reply_after(12)))
        ai._monotonic = clock
        ai._now = lambda: NOW
        got = await failure(ai, finish_by=NOW + dt.timedelta(seconds=10))
        assert got.reason is FailureReason.TIMEOUT
        assert got.detail == "the answer was in hand only after 10 s"

    async def test_a_held_event_loop_does_not_stretch_the_limit(self) -> None:
        """The same thing on the real clock. The loop is held after the last wait,
        so the reply is in before the limit's own timer gets to run."""

        async def held(_: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.01)
            time.sleep(1.2)
            return httpx.Response(200, json=message())

        cfg = AIConfig(timeouts_sec=AITimeouts(session_reasoning=1))
        got = await failure(client(FakeApi(held), cfg))
        assert got.reason is FailureReason.TIMEOUT
        assert got.record.latency_ms >= 1200

    @pytest.mark.parametrize("tier", [Tier.DEEP_SYNTHESIS, Tier.NEWS_TRIAGE])
    async def test_an_unmeasured_tier_without_a_finish_time_makes_no_call(self, tier: Tier) -> None:
        """``null`` in the config is "not measured", never "no limit"."""
        api = FakeApi()
        got = await failure(client(api), tier)
        assert (got.reason, api.requests) == (FailureReason.NO_TIME_LIMIT, [])

    @pytest.mark.parametrize("tier", [Tier.DEEP_SYNTHESIS, Tier.NEWS_TRIAGE])
    async def test_with_a_finish_time_it_is_made(self, tier: Tier) -> None:
        finish = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5)
        assert isinstance(await ask(client(FakeApi()), tier, finish_by=finish), AISuccess)

    async def test_a_finish_time_without_a_zone_is_a_failure_not_a_guess(self) -> None:
        api = FakeApi()
        naive = dt.datetime(2026, 12, 28, 9, 0)
        got = await failure(client(api), finish_by=naive)
        assert (got.reason, api.requests) == (FailureReason.INTERNAL, [])


class TestRetries:
    """AC4: transient errors twice more, others never."""

    @pytest.mark.parametrize(
        ("status", "kind", "reason"),
        [
            (429, "rate_limit_error", FailureReason.RATE_LIMITED),
            (500, "api_error", FailureReason.SERVER_ERROR),
            (503, "api_error", FailureReason.SERVER_ERROR),
            (529, "overloaded_error", FailureReason.SERVER_ERROR),
        ],
    )
    async def test_a_transient_error_is_tried_three_times_in_all(
        self, status: int, kind: str, reason: FailureReason
    ) -> None:
        api = FakeApi(error(status, kind))
        got = await failure(client(api))
        assert (got.reason, len(api.requests)) == (reason, 1 + MAX_RETRIES)
        assert got.detail == f"HTTP {status} {kind}"
        assert got.record.request_id == "req_err"

    async def test_a_dead_connection_is_tried_three_times_in_all(self) -> None:
        api = FakeApi(httpx.ConnectError("refused"))
        got = await failure(client(api))
        assert (got.reason, len(api.requests)) == (FailureReason.CONNECTION, 1 + MAX_RETRIES)
        assert got.detail == "no connection (ConnectError)"
        first, second = api.times[1] - api.times[0], api.times[2] - api.times[1]
        assert first > 0.3, "no backoff: the SDK waits 0.5 s, less up to a quarter"
        assert second > 0.7, "the second wait is twice the first"

    async def test_an_answer_on_the_last_try_is_an_answer(self) -> None:
        """The control: retrying is worth something."""
        api = FakeApi(error(529, "overloaded_error"), error(429, "rate_limit_error"), message())
        assert isinstance(await ask(client(api)), AISuccess)
        assert len(api.requests) == 3

    @pytest.mark.parametrize(
        ("status", "kind"),
        [
            (400, "invalid_request_error"),
            (401, "authentication_error"),
            (402, "billing_error"),
            (403, "permission_error"),
            (404, "not_found_error"),
            (413, "request_too_large"),
        ],
    )
    async def test_an_error_that_will_not_change_is_tried_once(
        self, status: int, kind: str
    ) -> None:
        api = FakeApi(error(status, kind))
        got = await failure(client(api))
        assert (got.reason, len(api.requests)) == (FailureReason.REJECTED, 1)
        assert got.detail == f"HTTP {status} {kind}"

    @pytest.mark.parametrize(
        ("status", "says", "attempts"), [(400, "true", 1), (401, "true", 1), (529, "false", 3)]
    )
    async def test_a_header_cannot_change_what_is_retried(
        self, status: int, says: str, attempts: int
    ) -> None:
        """The SDK obeys ``x-should-retry``: a refused key was sent three times."""
        api = FakeApi(error(status, "an_error", **{"x-should-retry": says}))
        await failure(client(api))
        assert len(api.requests) == attempts

    async def test_a_connection_that_never_opens_is_not_called_a_slow_model(self) -> None:
        api = FakeApi(error(529, "overloaded_error"), httpx.ConnectTimeout("5 s"))
        got = await failure(client(api))
        assert got.reason is FailureReason.CONNECTION
        assert got.detail == "no connection (ConnectTimeout)"
        assert got.record.http_statuses == (529,)

    def test_two_retries_is_the_owners_number(self) -> None:
        assert MAX_RETRIES == 2


class TestTheRequest:
    """AC6, read off the wire."""

    async def test_it_carries_the_schema_and_no_sampling_parameter(self) -> None:
        api = FakeApi()
        await ask(client(api), system="You review trades.", effort="medium")
        body = api.body
        assert {"temperature", "top_p", "top_k"}.isdisjoint(body)
        assert body["output_config"]["effort"] == "medium"
        sent = body["output_config"]["format"]
        assert sent["type"] == "json_schema"
        assert set(sent["schema"]["properties"]) == set(Verdict.model_fields)
        assert sent["schema"]["additionalProperties"] is False
        assert (body["system"], body["max_tokens"]) == ("You review trades.", 1024)
        assert not body.get("stream")

    async def test_what_the_caller_left_out_is_not_sent(self) -> None:
        api = FakeApi()
        await ask(client(api))
        assert set(api.body) == {"model", "max_tokens", "messages", "output_config"}
        assert set(api.body["output_config"]) == {"format"}

    async def test_a_schema_the_api_cannot_take_is_a_failure(self) -> None:
        class Odd(BaseModel):
            when: Callable[[], None]

        api = FakeApi()
        got = await failure(client(api), output=Odd)
        assert (got.reason, api.requests) == (FailureReason.INTERNAL, [])

    async def test_an_argument_that_fails_is_a_failure(self) -> None:
        def broken() -> Iterator[Any]:
            raise RuntimeError("the prompt could not be built")
            yield

        api = FakeApi()
        got = await failure(client(api), messages=broken())
        assert (got.reason, api.requests) == (FailureReason.INTERNAL, [])
        assert got.detail == "RuntimeError"


class TestTheLogLine:
    """AC5: one line per call, whatever happened to it."""

    async def _line(self, api: FakeApi, tier: Tier = Tier.SESSION_REASONING) -> dict[str, Any]:
        with capture_logs() as logs:
            await ask(client(api), tier)
        lines = [entry for entry in logs if entry["event"] == "ai_call"]
        assert len(lines) == 1, logs
        return dict(lines[0])

    async def test_an_answer(self) -> None:
        reply = message(model="claude-sonnet-5-6-as-served")
        line = await self._line(FakeApi(reply))
        assert line.pop("latency_ms") >= 0
        assert line == {
            "event": "ai_call",
            "log_level": "info",
            "outcome": "ok",
            "tier": "session_reasoning",
            "requested_model": "claude-sonnet-5-6",
            "http_statuses": (200,),
            "answered_model": "claude-sonnet-5-6-as-served",
            "stop_reason": "end_turn",
            "refusal_category": None,
            "input_tokens": 1200,
            "output_tokens": 85,
            "cache_read_tokens": 900,
            "cache_write_tokens": 40,
            "request_id": "req_1",
        }

    async def test_a_refusal_was_still_paid_for(self) -> None:
        line = await self._line(FakeApi(message(None, "refusal")))
        assert (line["log_level"], line["outcome"]) == ("warning", "refused")
        assert (line["input_tokens"], line["stop_reason"]) == (1200, "refusal")

    async def test_a_reply_that_does_not_fit_leaves_an_excerpt(self) -> None:
        line = await self._line(FakeApi(message('{"verdict": "MAYBE"}')))
        assert line["outcome"] == "invalid_output"
        assert line["detail"] == "does not fit Verdict: missing"
        assert line["evidence"] == 'confidence: missing | {"verdict": "MAYBE"}'

    async def test_calls_at_the_same_time_keep_their_own_record(self) -> None:
        seen: Counter[str] = Counter()

        async def answer(request: httpx.Request) -> httpx.Response:
            asked = json.loads(request.content)["messages"][0]["content"]
            seen[asked] += 1
            await asyncio.sleep(0.01)
            if asked == "busy" and seen[asked] == 1:
                return error(529, "overloaded_error")
            return httpx.Response(200, json=message(), headers={"request-id": f"req_{asked}"})

        ai = client(FakeApi(answer))
        busy, quiet = await asyncio.gather(
            *(ask(ai, messages=[{"role": "user", "content": who}]) for who in ("busy", "quiet"))
        )
        assert (busy.record.http_statuses, busy.record.request_id) == ((529, 200), "req_busy")
        assert (quiet.record.http_statuses, quiet.record.request_id) == ((200,), "req_quiet")

    async def test_an_error_keeps_the_apis_words_out_of_the_result(self) -> None:
        api = FakeApi(error(400, "invalid_request_error", "max_tokens: too large"))
        with capture_logs() as logs:
            got = await failure(client(api))
        assert "max_tokens: too large" in logs[-1]["evidence"]
        assert "too large" not in got.detail

    async def test_the_latency_is_the_time_the_call_took(self) -> None:
        clock = Clock()
        ai = client(FakeApi(clock.reply_after(3.5)))
        ai._monotonic = clock
        assert (await ask(ai)).record.latency_ms == 3500

    async def test_a_call_that_was_never_made(self) -> None:
        line = await self._line(FakeApi(), Tier.NEWS_TRIAGE)
        assert (line["outcome"], line["answered_model"]) == ("no_time_limit", None)
        assert line["input_tokens"] is None

    async def test_a_cancelled_call_is_logged_and_stays_cancelled(self) -> None:
        with capture_logs() as logs:
            task = asyncio.create_task(ask(client(FakeApi(hang))))
            await asyncio.sleep(0.1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert [e["outcome"] for e in logs] == ["cancelled"]

    async def test_counts_of_the_wrong_type_are_dropped(self) -> None:
        usage = {"input_tokens": "many", "output_tokens": True}
        line = await self._line(FakeApi(message(usage=usage)))
        assert (line["input_tokens"], line["output_tokens"]) == (None, None)


async def test_closing_the_client_closes_its_connections() -> None:
    ai = client(FakeApi())
    await ai.aclose()
    assert ai._sdk.is_closed()
