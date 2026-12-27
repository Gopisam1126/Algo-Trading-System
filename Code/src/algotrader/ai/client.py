"""One call to a Claude model, and one typed result (E10-S01).

Everything the system asks a model goes through :meth:`AIClient.call`. It
returns an :class:`AISuccess` holding the validated output, or an
:class:`AIFailure` holding the reason. LOW_LEVEL_ARCHITECTURE.md §7 describes
the layer; the prompts, schemas, token budget and callers are other stories.

Design record
-------------
**Decision.** A failure is a different TYPE with no output on it. A caller
cannot read a verdict from a refusal, a cut-off reply or a timeout, because
there is nothing there to read: skipping the trade is what is left.

**Alternatives rejected.**

* *The SDK's* ``messages.parse()``, which the design documents named. It
  validates the text while it handles the response, before its caller can see
  ``stop_reason``: with 0.121.0 a reply cut off by ``max_tokens``, and a
  refusal that carries text, both raise a ``ValidationError`` (probed 24 Dec
  2026). This module calls ``messages.create()`` with the same schema and reads
  the content only after ``stop_reason`` says the model finished.
* *The SDK's own timeout as the tier's limit.* It bounds one ATTEMPT. With two
  retries, 30 seconds could take a minute and a half. One limit covers the
  whole call: attempts, backoff and a server's ``Retry-After``.
* ``asyncio.timeout`` *around the SDK's call.* It ends the call by sending ONE
  cancellation into code that has timers of its own. A timer that ran out in the
  same moment took it, the SDK retried, and a verdict came back 30.4 s into a
  limit of 30 (2 of 30 runs on Windows, 24 Dec 2026). The SDK now runs in a task
  of its own, and the wait for it ends at the limit whatever becomes of it.
* *That wait alone.* It ends only once the event loop is free. While something
  else held the loop, a reply that had come in on time was handled late and
  counted as an answer: 2.6 s against a limit of 1 s. The clock is read again
  when the answer is in hand.
* *Our own retry loop.* The SDK already retries what AC4 lists (429, 5xx,
  connection errors, and 408/409) with backoff, at most :data:`MAX_RETRIES`
  times. One thing could overrule that, a header from the API, and it is
  dropped before the SDK reads it (:func:`_on_response`).

**The failures it prevents.** An order that no review confirmed; a review that
arrives after the price has gone; a verdict read from half a reply; a call with
no time limit; an API key in a log; a call sent to a host, or through a proxy,
that an environment variable names.

**What would make this wrong.** An SDK that sends from outside the awaited call,
or a stop reason other than ``end_turn`` that means "finished" for a request
that sends no tools and no stop sequences. Either shows up as failures in the
log, not as a trade.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import time
from collections.abc import Callable, Sequence
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Generic, Literal, Self, TypeAlias, TypeVar

import anthropic
from anthropic.types import Message, MessageParam, TextBlockParam
from pydantic import BaseModel, ValidationError

from algotrader.common.config import AIConfig
from algotrader.common.logging import get_logger, redact
from algotrader.common.secrets import SecretString
from algotrader.common.text import one_safe_line

log = get_logger(__name__)

#: Passed explicitly, so ``ANTHROPIC_BASE_URL`` cannot send a call - and the key
#: with it - to another host.
API_BASE_URL = "https://api.anthropic.com"
#: Retries after the first attempt (AC4): the SDK's own default, stated here so
#: that a new SDK release cannot change it.
MAX_RETRIES = 2
#: Seconds to open a connection: the SDK's default. Without it one dead
#: connection attempt would use the tier's whole limit and leave no retry. It is
#: the only timer an attempt has: the call's own limit covers everything else.
CONNECT_TIMEOUT_SEC = 5.0
#: How soon a request that has not stopped is told again (:func:`_stop`): before
#: the SDK's shortest wait for a retry (0.375 s) is over, and after the HTTP
#: library has had time to close the connection.
STOP_AGAIN_SEC = 0.05
#: The one stop reason that means the model finished what it was asked for.
FINISHED = "end_turn"
#: How much of one word from the API (a stop reason, an ID) reaches a log line.
_MAX_WORD = 64
#: How much of a longer text is looked at (:func:`_excerpt`), and how much of the
#: end of that is dropped: more than a key's length.
_MAX_READ = 8192
_MAX_KEY = 512

T = TypeVar("T", bound=BaseModel)
Effort: TypeAlias = Literal["low", "medium", "high", "xhigh", "max"]


class Tier(StrEnum):
    """Which model answers and how long it may take: a key of ``ai.models``
    and ``ai.timeouts_sec``."""

    DEEP_SYNTHESIS = "deep_synthesis"
    SESSION_REASONING = "session_reasoning"
    NEWS_TRIAGE = "news_triage"


class FailureReason(StrEnum):
    #: The tier's limit, or the caller's finish time, passed.
    TIMEOUT = "timeout"
    #: Neither a configured limit nor a finish time: the call was not made.
    NO_TIME_LIMIT = "no_time_limit"
    REFUSED = "refused"
    #: Cut off by ``max_tokens`` or by the context window.
    CUT_OFF = "cut_off"
    #: Any other stop reason, including none and one this code has never seen.
    UNEXPECTED_STOP = "unexpected_stop"
    #: The model finished, and what it wrote does not fit the schema.
    INVALID_OUTPUT = "invalid_output"
    RATE_LIMITED = "rate_limited"
    SERVER_ERROR = "server_error"
    #: None could be opened, or it broke before a whole reply had come.
    CONNECTION = "connection"
    #: The API refused the request itself: bad request, key, permission, model.
    REJECTED = "rejected"
    #: A defect on this side, or a reply that is not a message at all.
    INTERNAL = "internal"


@dataclass(frozen=True, slots=True)
class CallRecord:
    """What a call used and how it ended (AC5); ``None`` where nothing said so."""

    tier: str
    requested_model: str | None
    latency_ms: int
    #: The status of every HTTP answer, in order. A call that timed out waiting
    #: out a 429 is not a slow model, and only this says so.
    http_statuses: tuple[int, ...] = ()
    answered_model: str | None = None
    stop_reason: str | None = None
    refusal_category: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    request_id: str | None = None


@dataclass(frozen=True, slots=True)
class AISuccess(Generic[T]):
    output: T
    record: CallRecord


@dataclass(frozen=True, slots=True)
class AIFailure:
    """No answer. It has no ``output`` on purpose: see the design record."""

    reason: FailureReason
    detail: str
    record: CallRecord


AIResult: TypeAlias = AISuccess[T] | AIFailure


class _CallEndedError(Exception):
    """How a step inside :meth:`AIClient.call` ends it. Never leaves this module.

    ``evidence`` is for the log only: the API's own words, or an excerpt of the
    reply.
    """

    def __init__(self, reason: FailureReason, detail: str, evidence: str | None = None) -> None:
        super().__init__(reason, detail)
        self.reason = reason
        self.detail = detail
        self.evidence = evidence


class _SoFar:
    """What is known about a call while it runs; its record is made from this."""

    def __init__(self) -> None:
        self.asked: str | None = None
        self.statuses: list[int] = []
        self.request_id: str | None = None
        self.message: Message | None = None


#: The call a request belongs to. Each request's task has its own copy, so calls
#: that run at the same time do not write into each other's record.
_CURRENT: ContextVar[_SoFar] = ContextVar("ai_call")


async def _on_response(response: Any) -> None:
    """Sees every HTTP answer before the SDK does."""
    # AC4 says what is retried. The SDK would let this header overrule it: a
    # refused key sent three times, an overloaded server tried once.
    response.headers.pop("x-should-retry", None)
    call = _CURRENT.get()
    call.statuses.append(response.status_code)
    call.request_id = response.headers.get("request-id")


class AIClient:
    """The one way this system calls a model. Build it with :meth:`from_config`."""

    def __init__(
        self,
        cfg: AIConfig,
        sdk: anthropic.AsyncAnthropic,
        *,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sdk = sdk
        self._models: dict[Tier, str] = {t: getattr(cfg.models, t.value) for t in Tier}
        self._limits: dict[Tier, int | None] = {t: getattr(cfg.timeouts_sec, t.value) for t in Tier}
        self._now = now
        self._monotonic = monotonic

    @classmethod
    def from_config(cls, cfg: AIConfig, api_key: SecretString, *, transport: Any = None) -> Self:
        """The client for ``cfg``. ``transport`` replaces the network in tests.

        Raises ``ValueError`` for a key that cannot be sent, whose own error in
        the HTTP library quotes it, and for headers the environment would put in
        place of ours. The SDK also reads the proxy settings, which this client does
        not use, and raises for one it cannot take (``ImportError`` for SOCKS). This
        runs once, as a service starts.
        """
        key = api_key.reveal()
        if not key or not key.isascii() or not key.isprintable() or " " in key:
            raise ValueError(
                f"{api_key.name} is empty or holds a character an HTTP header cannot carry"
            )
        if os.environ.get("ANTHROPIC_CUSTOM_HEADERS"):
            raise ValueError(
                "ANTHROPIC_CUSTOM_HEADERS is set: the SDK would send those headers in "
                "place of this client's, the API key's included. Unset it"
            )
        options: dict[str, Any] = {} if transport is None else {"transport": transport}
        return cls(
            cfg,
            anthropic.AsyncAnthropic(
                api_key=key,
                base_url=API_BASE_URL,
                max_retries=MAX_RETRIES,
                http_client=anthropic.DefaultAsyncHttpxClient(
                    # A redirect would carry the key's header to the host it names.
                    follow_redirects=False,
                    # No certificate file and no proxy from the environment: with
                    # both, whoever stands between reads the key and writes the
                    # verdict. The SDK looks proxies up itself, hence the mount.
                    trust_env=False,
                    mounts={API_BASE_URL: None},
                    event_hooks={"response": [_on_response]},
                    **options,
                ),
            ),
        )

    async def aclose(self) -> None:
        await self._sdk.close()

    async def call(
        self,
        tier: Tier,
        *,
        output: type[T],
        messages: Sequence[MessageParam],
        max_tokens: int,
        system: str | Sequence[TextBlockParam] | None = None,
        effort: Effort | None = None,
        finish_by: dt.datetime | None = None,
    ) -> AIResult[T]:
        """Ask ``tier``'s model for an ``output``. Never raises: every way a call
        can end without a valid answer is an :class:`AIFailure`. (Cancelling the
        task still cancels it.)

        ``finish_by`` is an aware time the answer is needed by. The call ends at
        the earlier of it and the tier's configured limit, and is not made when
        there is neither.
        """
        started = self._monotonic()
        so_far = _SoFar()
        try:
            so_far.asked = self._models[tier]
            seconds = self._seconds_allowed(tier, finish_by)
            answer = await self._ask(
                so_far,
                seconds,
                model=so_far.asked,
                max_tokens=max_tokens,
                messages=list(messages),
                system=anthropic.omit if system is None else _system(system),
                output_config=_output_config(output, effort),
            )
            parsed = _read(answer, output)
            if self._monotonic() - started > seconds:
                raise _CallEndedError(
                    FailureReason.TIMEOUT, f"the answer was in hand only after {seconds:g} s"
                )
        except asyncio.CancelledError:
            log.warning(
                "ai_call", outcome="cancelled", **_fields(self._record(tier, started, so_far))
            )
            raise
        except Exception as exc:
            failed = _classify(exc)
            record = self._record(tier, started, so_far)
            log.warning(
                "ai_call",
                outcome=failed.reason.value,
                detail=failed.detail,
                evidence=failed.evidence,
                **_fields(record),
            )
            return AIFailure(failed.reason, failed.detail, record)
        record = self._record(tier, started, so_far)
        log.info("ai_call", outcome="ok", **_fields(record))
        return AISuccess(parsed, record)

    def _seconds_allowed(self, tier: Tier, finish_by: dt.datetime | None) -> float:
        limits: list[float] = []
        configured = self._limits[tier]
        if configured is not None:
            limits.append(configured)
        if finish_by is not None:
            limits.append((finish_by - self._now()).total_seconds())
        if not limits:
            raise _CallEndedError(
                FailureReason.NO_TIME_LIMIT,
                f"ai.timeouts_sec.{tier} is not set and the caller gave no finish time",
            )
        if min(limits) <= 0:
            raise _CallEndedError(FailureReason.TIMEOUT, "the finish time had already passed")
        return min(limits)

    async def _ask(self, so_far: _SoFar, seconds: float, **request: Any) -> Message:
        """The API's reply, or a timeout after ``seconds``."""
        context = copy_context()
        context.run(_CURRENT.set, so_far)
        asking = asyncio.create_task(
            self._sdk.messages.create(
                # An attempt has no timer that could end together with the limit.
                timeout=anthropic.Timeout(None, connect=CONNECT_TIMEOUT_SEC),
                **request,
            ),
            context=context,
        )
        try:
            finished, _ = await asyncio.wait({asking}, timeout=seconds)
        finally:
            _stop(asking)
        if not finished:
            raise _CallEndedError(FailureReason.TIMEOUT, f"no answer within {seconds:g} s")
        if asking.cancelled():
            raise _CallEndedError(FailureReason.INTERNAL, "the request was cancelled, not the call")
        message = asking.result()
        # A 200 whose body is not JSON comes back from the SDK as a plain string.
        if not isinstance(message, Message):
            raise _CallEndedError(FailureReason.INTERNAL, "the reply is not a message")
        so_far.message = message
        return message

    def _record(self, tier: Tier, started: float, so_far: _SoFar) -> CallRecord:
        # The SDK builds a reply without validating it, so any field can be
        # missing or of another type. A record is never the reason a call fails.
        message = so_far.message
        usage = getattr(message, "usage", None)
        return CallRecord(
            tier=str(tier),
            requested_model=so_far.asked,
            latency_ms=round((self._monotonic() - started) * 1000),
            http_statuses=tuple(so_far.statuses),
            answered_model=_word(getattr(message, "model", None)),
            stop_reason=_word(getattr(message, "stop_reason", None)),
            refusal_category=_word(
                getattr(getattr(message, "stop_details", None), "category", None)
            ),
            input_tokens=_count(getattr(usage, "input_tokens", None)),
            output_tokens=_count(getattr(usage, "output_tokens", None)),
            cache_read_tokens=_count(getattr(usage, "cache_read_input_tokens", None)),
            cache_write_tokens=_count(getattr(usage, "cache_creation_input_tokens", None)),
            request_id=_word(so_far.request_id),
        )


def _stop(asking: asyncio.Task[Any]) -> None:
    """End ``asking``, however often it has to be told.

    A timer inside the HTTP library that runs out in the same moment takes a
    cancellation for its own. The SDK then sees an attempt that timed out, waits,
    and sends the next one: past the limit, and paid for.
    """
    if asking.done():
        if not asking.cancelled():
            asking.exception()  # looked at, or asyncio reports it as never retrieved
        return
    asking.cancel()
    asyncio.get_running_loop().call_later(STOP_AGAIN_SEC, _stop, asking)


def _system(system: str | Sequence[TextBlockParam]) -> str | list[TextBlockParam]:
    return system if isinstance(system, str) else list(system)


def _output_config(output: type[BaseModel], effort: Effort | None) -> dict[str, Any]:
    """The schema the API holds the reply to (AC6). It cannot express every
    bound, so ``transform_schema`` moves the rest into descriptions and
    :func:`_read` enforces the whole model again."""
    schema = anthropic.transform_schema(output)
    config: dict[str, Any] = {"format": {"type": "json_schema", "schema": schema}}
    if effort is not None:
        config["effort"] = effort
    return config


def _read(message: Message, output: type[T]) -> T:
    """The validated output - ``stop_reason`` first, content after (AC2)."""
    # Wider than the SDK's type, which does not list every reason the API sends.
    stop: str | None = message.stop_reason
    if stop == "refusal":
        raise _CallEndedError(FailureReason.REFUSED, "the model declined the request")
    if stop in ("max_tokens", "model_context_window_exceeded"):
        raise _CallEndedError(FailureReason.CUT_OFF, f"the reply was cut off ({stop})")
    if stop == "schema_enforcement_failed":
        raise _CallEndedError(FailureReason.INVALID_OUTPUT, "the API could not keep to the schema")
    if stop != FINISHED:
        raise _CallEndedError(FailureReason.UNEXPECTED_STOP, f"stop reason {_word(stop)}")
    texts = [block.text for block in message.content if block.type == "text"]
    if len(texts) != 1:
        raise _CallEndedError(FailureReason.INVALID_OUTPUT, f"{len(texts)} text blocks, expected 1")
    try:
        return output.model_validate_json(texts[0])
    except ValidationError as exc:
        # The rules only. Where they broke goes to the log with the reply: an
        # unknown field's name is the model's own words, like any value.
        errors = exc.errors()
        wrong = [f"{'.'.join(map(str, e['loc'])) or '(whole)'}: {e['type']}" for e in errors]
        kinds = sorted({e["type"] for e in errors})
        raise _CallEndedError(
            FailureReason.INVALID_OUTPUT,
            one_safe_line(f"does not fit {output.__name__}: {', '.join(kinds)}"),
            evidence=f"{_excerpt('; '.join(wrong))} | {_excerpt(texts[0])}",
        ) from None


def _classify(exc: Exception) -> _CallEndedError:
    """The typed failure for whatever ended a call."""
    if isinstance(exc, _CallEndedError):
        return exc
    if isinstance(exc, anthropic.APIConnectionError):  # an attempt's own timeout is one
        return _CallEndedError(
            FailureReason.CONNECTION, f"no connection ({type(exc.__cause__).__name__})"
        )
    if isinstance(exc, anthropic.APIStatusError):
        if exc.status_code == 429:
            reason = FailureReason.RATE_LIMITED
        elif exc.status_code >= 500:
            reason = FailureReason.SERVER_ERROR
        else:
            reason = FailureReason.REJECTED
        detail = f"HTTP {exc.status_code} {_word(exc.type) or ''}".rstrip()
        return _CallEndedError(reason, detail, evidence=_excerpt(exc.message))
    # The type and never the text: an encoding error quotes the key it failed on.
    return _CallEndedError(FailureReason.INTERNAL, type(exc).__name__)


def _excerpt(text: str) -> str:
    """Text the API or the model wrote, made safe to keep.

    Redacted BEFORE it is cut: half a key no longer looks like one, and up to 85
    of a key's 107 characters stayed in the line. Redacting a very long text would
    hold the event loop, so only its start is read, and the end of that start, where
    a key may be cut in half, is dropped. ASCII, because a console that cannot print
    a character raises, and the log call is part of the call.
    """
    safe = redact(text[:_MAX_READ])
    if len(text) > _MAX_READ:
        safe = safe[:-_MAX_KEY]
    return one_safe_line(safe.encode("ascii", "backslashreplace").decode("ascii"))


def _word(value: object) -> str | None:
    """A short token the API sent, made safe to keep."""
    return None if value is None else _excerpt(str(value))[:_MAX_WORD]


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _fields(record: CallRecord) -> dict[str, Any]:
    return {name: getattr(record, name) for name in CallRecord.__dataclass_fields__}
