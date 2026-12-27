"""The AI section of the configuration (E10-S01, acceptance criteria 1 and 3)."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from algotrader.common.config import (
    PUBLISHED_MODEL_IDS,
    PUBLISHED_MODELS_CHECKED_ON,
    AIConfig,
    AIGenerationConfig,
    AIModels,
    AITimeouts,
    AppConfig,
)
from tests.conftest import CODE_ROOT

#: The "Model status" table of platform.claude.com/docs/en/about-claude/
#: model-deprecations, transcribed for this test on the day below. The code's
#: list is held to it, so adding a model means reading the page again.
PAGE_READ_ON = date(2026, 12, 24)
PAGE = """
claude-fable-5-2            Active
claude-mythos-5-2           Active
claude-fable-5-1            Active
claude-mythos-5-1           Active
claude-fable-5              Active
claude-mythos-5             Active
claude-mythos-preview       Deprecated
claude-opus-5-6             Active
claude-opus-5-5             Active
claude-opus-5               Active
claude-opus-4-8             Active
claude-opus-4-7             Active
claude-opus-4-6             Active
claude-opus-4-5-20251101    Deprecated
claude-opus-4-1-20250805    Retired
claude-opus-4-20250514      Retired
claude-sonnet-5-6           Active
claude-sonnet-5-5           Active
claude-sonnet-5             Active
claude-sonnet-4-6           Active
claude-sonnet-4-5-20250929  Retired
claude-sonnet-4-20250514    Retired
claude-3-7-sonnet-20250219  Retired
claude-haiku-5-5            Active
claude-haiku-4-5-20251001   Active
claude-3-5-haiku-20241022   Retired
claude-3-haiku-20240307     Retired
"""
STATUS: dict[str, str] = dict(line.split() for line in PAGE.split("\n") if line)  # type: ignore[misc]

#: Every key in the configuration that names a model.
MODEL_KEYS = [
    ("ai", "models", "deep_synthesis"),
    ("ai", "models", "session_reasoning"),
    ("ai", "models", "news_triage"),
    ("strategy_engine", "ai_generation", "model"),
]


def shipped() -> dict[str, Any]:
    text = (CODE_ROOT / "config" / "system.yaml").read_text(encoding="utf-8")
    raw: dict[str, Any] = yaml.safe_load(text)
    return raw


def with_model(key: tuple[str, ...], value: object) -> dict[str, Any]:
    raw = shipped()
    node = raw
    for part in key[:-1]:
        node = node[part]
    assert key[-1] in node, "the shipped file no longer sets this key"
    node[key[-1]] = value
    return raw


class TestModelIds:
    def test_the_list_is_the_pages_active_models(self) -> None:
        active = {model_id for model_id, status in STATUS.items() if status == "Active"}
        assert active == PUBLISHED_MODEL_IDS
        assert PAGE_READ_ON == PUBLISHED_MODELS_CHECKED_ON

    @pytest.mark.parametrize("model_id", sorted(m for m, s in STATUS.items() if s != "Active"))
    def test_a_deprecated_or_retired_model_does_not_load(self, model_id: str) -> None:
        with pytest.raises(ValidationError, match="is not an Active model"):
            AIModels(deep_synthesis=model_id)

    def test_the_shipped_file_names_the_owners_models(self) -> None:
        """OQ-15: the newest Opus and Sonnet on the build date, and Haiku 5.5."""
        cfg = AppConfig.model_validate(shipped())
        assert cfg.ai.models.model_dump() == {
            "deep_synthesis": "claude-opus-5-6",
            "session_reasoning": "claude-sonnet-5-6",
            "news_triage": "claude-haiku-5-5",
        }
        assert cfg.strategy_engine.ai_generation.model == cfg.ai.models.deep_synthesis

    def test_the_defaults_are_the_shipped_values(self) -> None:
        """Pydantic does not validate a default, so nothing else would notice."""
        cfg = AppConfig.model_validate(shipped())
        assert AIModels() == cfg.ai.models
        assert AIGenerationConfig().model == cfg.strategy_engine.ai_generation.model
        assert {*AIModels().model_dump().values(), AIGenerationConfig().model} <= (
            PUBLISHED_MODEL_IDS
        )

    @pytest.mark.parametrize("key", MODEL_KEYS, ids=".".join)
    @pytest.mark.parametrize(
        "bad",
        [
            "claude-opus-5-66",
            "claude-haiku-4-5",  # an alias: the published ID carries its date
            "claude-opus-4-5-20251101",  # deprecated: retires 22 Jan 2027
            "claude-sonnet-4-5-20250929",  # retired
            "Claude-Opus-5-6",
            "claude-opus-5-6 ",
            "gpt-5",
            "",
            None,
        ],
    )
    def test_an_id_that_is_not_published_does_not_load(
        self, key: tuple[str, ...], bad: object
    ) -> None:
        with pytest.raises(ValidationError) as caught:
            AppConfig.model_validate(with_model(key, bad))
        assert [e["loc"] for e in caught.value.errors()] == [key]

    @pytest.mark.parametrize("key", MODEL_KEYS, ids=".".join)
    def test_every_published_id_does(self, key: tuple[str, ...]) -> None:
        for model_id in PUBLISHED_MODEL_IDS:
            AppConfig.model_validate(with_model(key, model_id))

    def test_the_refusal_says_what_to_do_on_one_line(self) -> None:
        with pytest.raises(ValidationError) as caught:
            AIModels(news_triage="claude\nERROR forged line")
        [error] = caught.value.errors()
        assert "\n" not in error["msg"]
        assert "PUBLISHED_MODEL_IDS in common/config.py" in error["msg"]


class TestTimeLimits:
    def test_the_owners_ceiling_is_the_only_value_set(self) -> None:
        """OQ-9: 30 s until measured. The other two were never given a number."""
        limits = AppConfig.model_validate(shipped()).ai.timeouts_sec
        assert limits == AITimeouts()
        assert limits.model_dump() == {
            "deep_synthesis": None,
            "session_reasoning": 30,
            "news_triage": None,
        }

    @pytest.mark.parametrize("seconds", [31, 3600, 0, -1, None])
    def test_the_in_session_limit_cannot_be_raised_or_removed(self, seconds: int | None) -> None:
        with pytest.raises(ValidationError):
            AITimeouts(session_reasoning=seconds)  # type: ignore[arg-type]

    @pytest.mark.parametrize("seconds", [1, 12, 30])
    def test_a_measured_value_under_it_is_accepted(self, seconds: int) -> None:
        assert AITimeouts(session_reasoning=seconds).session_reasoning == seconds

    @pytest.mark.parametrize("tier", ["deep_synthesis", "news_triage"])
    def test_the_other_two_take_a_value_once_one_is_measured(self, tier: str) -> None:
        assert getattr(AITimeouts(**{tier: 1}), tier) == 1

    @pytest.mark.parametrize("tier", ["deep_synthesis", "news_triage"])
    @pytest.mark.parametrize("seconds", [0, -5])
    def test_no_limit_is_zero_or_less(self, tier: str, seconds: int) -> None:
        with pytest.raises(ValidationError):
            AITimeouts(**{tier: seconds})

    def test_the_old_key_is_refused_not_ignored(self) -> None:
        with pytest.raises(ValidationError, match="session_timeout_sec"):
            AIConfig.model_validate({"session_timeout_sec": 15})


def test_there_is_one_provider() -> None:
    with pytest.raises(ValidationError):
        AIConfig.model_validate({"provider": "another"})
