"""A stand-in for Anthropic's Messages API, one level below the SDK (E10-S01).

The tests run the client production builds - same SDK, headers, retries and
deadline - and replace only the network under it, so what is asserted is what
would have been sent and how a real reply would have been read.
"""

from __future__ import annotations

import io
import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx
import pytest
import structlog
from pydantic import BaseModel, Field

from algotrader.ai.client import AIClient
from algotrader.common.config import AIConfig
from algotrader.common.logging import NOISY_LIBRARIES, configure_logging, get_logger
from algotrader.common.secrets import SecretString

#: Shaped like a real key and assembled here, so no scanner reads it as one.
KEY = "sk-" + "ant-api03-" + "NotARealKey0123456789"


class Verdict(BaseModel):
    """A small answer: a word, a bounded number."""

    verdict: str = Field(max_length=16)
    confidence: float = Field(ge=0, le=1)


GOOD = '{"verdict": "CONFIRM", "confidence": 0.8}'


def message(
    text: str | None = GOOD, stop_reason: str | None = "end_turn", **over: Any
) -> dict[str, Any]:
    """The body of a 200 from ``POST /v1/messages``."""
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-6",
        "content": [] if text is None else [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": 1200,
            "output_tokens": 85,
            "cache_read_input_tokens": 900,
            "cache_creation_input_tokens": 40,
        },
    } | over


def error(status: int, kind: str, text: str = "no", **headers: str) -> httpx.Response:
    """An API error. Retries are told to wait 1 ms unless the test says otherwise."""
    return httpx.Response(
        status,
        json={"type": "error", "error": {"type": kind, "message": text}},
        headers={"retry-after-ms": "1", "request-id": "req_err"} | headers,
    )


class FakeApi:
    """Answers each attempt with the next scripted reply; the last one repeats."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies) or [message()]
        self.requests: list[httpx.Request] = []
        self.times: list[float] = []  # when each arrived

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.times.append(time.monotonic())
        reply = self.replies[min(len(self.requests), len(self.replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            reply = await reply(request)
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply, headers={"request-id": "req_1"})

    @property
    def body(self) -> dict[str, Any]:
        """What the last attempt sent."""
        body: dict[str, Any] = json.loads(self.requests[-1].content)
        return body


def client(api: FakeApi, cfg: AIConfig | None = None, key: str = KEY) -> AIClient:
    return AIClient.from_config(
        cfg or AIConfig(),
        SecretString(key, name="ANTHROPIC_API_KEY"),
        transport=httpx.MockTransport(api),
    )


@contextmanager
def unconfigured_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[io.BytesIO]:
    """What a script that never called ``configure_logging`` prints, on a Windows
    console that has no rupee sign: structlog's own defaults, no redactor."""
    settings = structlog.get_config()
    raw = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(raw, "cp1252", write_through=True))
    structlog.reset_defaults()
    monkeypatch.setattr("algotrader.ai.client.log", structlog.get_logger("script"))
    try:
        yield raw
    finally:
        structlog.configure(**settings)


@contextmanager
def deployed_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[io.StringIO]:
    """Everything the deployed handler writes at DEBUG, global state restored.

    The client's logger is replaced for the duration: structlog keeps the
    configuration a logger first logged with, so a shared one would go on using
    this one after it is gone.
    """
    root = logging.getLogger()
    saved = (root.handlers[:], root.level, {n: logging.getLogger(n).level for n in NOISY_LIBRARIES})
    settings = structlog.get_config()
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)  # the handler binds sys.stdout
    configure_logging(level="DEBUG", service="ai-test")
    monkeypatch.setattr("algotrader.ai.client.log", get_logger("algotrader.ai.client"))
    try:
        yield out
    finally:
        structlog.contextvars.clear_contextvars()
        structlog.configure(**settings)
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])
        for name, level in saved[2].items():
            logging.getLogger(name).setLevel(level)
