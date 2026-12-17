"""E23-S08: the composition root's own decisions, without a database.

The wiring itself - the service over real stores, a signal to a paper order
with its stop - is ``tests/integration/test_execution_composition.py``.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from algotrader.broker.adapter import Venue, venue_of
from algotrader.broker.kite.auth import KiteAuthManager
from algotrader.common.config import AppConfig
from algotrader.common.db.repositories import InstrumentRepository, UnknownSymbolError
from algotrader.common.enums import Timeframe
from algotrader.common.secrets import SecretNotFoundError, SecretsProvider, SecretString
from algotrader.execution import composition
from algotrader.execution.composition import (
    KITE_CREDENTIALS,
    SESSION_STORY,
    LiveRefusedError,
    PaperAccountError,
    PaperAccountFile,
)
from algotrader.execution.live_inputs import PublishedATR

DAY = dt.date(2026, 8, 25)
#: Assembled so the secret scanner does not read the literal as a credential.
API_SECRET = "kite-" + "secret-not-real"
TOKEN = "access-" + "token-not-real"


class Secrets(SecretsProvider):
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def get(self, key: str) -> SecretString:
        if not self._values.get(key):
            raise SecretNotFoundError(key)
        return SecretString(self._values[key], name=key)


ALL = {"KITE_API_KEY": "kiteappkey", "KITE_API_SECRET": API_SECRET, "KITE_USER_ID": "AB1234"}


def _adopt(*, now: dt.datetime | None = None) -> Any:
    def handover(auth: KiteAuthManager) -> bool:
        auth.adopt_token(TOKEN, now=now)
        return True

    return handover


# ---------------------------------------------------------------------------
# The paper account on disk
# ---------------------------------------------------------------------------


class TestThePaperAccountFile:
    def test_no_file_is_a_fresh_account(self, tmp_path: Path) -> None:
        assert PaperAccountFile(tmp_path / "a.json", trade_date=DAY).load() is None

    def test_it_round_trips_the_day(self, tmp_path: Path) -> None:
        f = PaperAccountFile(tmp_path / "paper" / "a.json", trade_date=DAY)
        account = {"next_seq": 3, "charges": "1.25", "orders": [{"seq": 1}]}
        f.save(account)
        assert f.load() == account
        assert not list((tmp_path / "paper").glob("*.tmp")), "the temporary file was left"

    def test_another_days_account_starts_fresh(self, tmp_path: Path) -> None:
        PaperAccountFile(tmp_path / "a.json", trade_date=DAY).save({"next_seq": 1})
        tomorrow = PaperAccountFile(tmp_path / "a.json", trade_date=DAY + dt.timedelta(days=1))
        assert tomorrow.load() is None

    @pytest.mark.parametrize(
        "text",
        [
            "{not json",
            "[]",
            json.dumps({"account": {}}),
            json.dumps({"trade_date": DAY.isoformat(), "account": []}),
            json.dumps({"trade_date": 20260825, "account": {}}),
        ],
        ids=["not-json", "a-list", "no-date", "account-not-a-mapping", "date-not-a-string"],
    )
    def test_an_unreadable_file_is_refused_never_replaced(self, tmp_path: Path, text: str) -> None:
        path = tmp_path / "a.json"
        path.write_text(text, encoding="utf-8")
        with pytest.raises(PaperAccountError, match="move it aside"):
            PaperAccountFile(path, trade_date=DAY).load()
        assert path.read_text(encoding="utf-8") == text

    def test_a_failed_write_is_logged_and_keeps_the_old_account(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        f = PaperAccountFile(tmp_path / "a.json", trade_date=DAY)
        f.save({"next_seq": 1})

        def full(*_args: object) -> None:
            raise OSError("No space left on device")

        monkeypatch.setattr(os, "replace", full)
        with caplog.at_level(logging.ERROR):
            f.save({"next_seq": 2})  # does not raise
        assert "could not persist the paper account" in caplog.text
        monkeypatch.undo()
        assert f.load() == {"next_seq": 1}


# ---------------------------------------------------------------------------
# LIVE: built only with every dependency it needs, or refused naming each
# ---------------------------------------------------------------------------


def _live(values: dict[str, str], handover: Any) -> tuple[Any, KiteAuthManager]:
    return composition._live_client(AppConfig(), Secrets(values), handover)


class TestLiveRefuses:
    def test_no_credentials_and_no_session_are_both_named(self) -> None:
        with pytest.raises(LiveRefusedError) as refused:
            _live({}, None)
        credentials, session = refused.value.reasons
        assert credentials == "no Kite credential in " + ", ".join(KITE_CREDENTIALS)
        assert SESSION_STORY in session

    @pytest.mark.parametrize("missing", KITE_CREDENTIALS)
    def test_each_missing_credential_is_named_alone(self, missing: str) -> None:
        values = {k: v for k, v in ALL.items() if k != missing}
        with pytest.raises(LiveRefusedError) as refused:
            _live(values, _adopt())
        assert refused.value.reasons == (f"no Kite credential in {missing}",)

    def test_credentials_without_a_handover_refuse_on_the_session(self) -> None:
        with pytest.raises(LiveRefusedError) as refused:
            _live(ALL, None)
        (reason,) = refused.value.reasons
        assert SESSION_STORY in reason

    def test_a_handover_with_no_session_today_refuses(self) -> None:
        with pytest.raises(LiveRefusedError, match="no valid broker session"):
            _live(ALL, lambda _auth: False)

    def test_a_handover_that_says_yes_with_no_token_refuses(self) -> None:
        """The handover's word is not taken: the auth manager must agree."""
        with pytest.raises(LiveRefusedError, match="no valid broker session"):
            _live(ALL, lambda _auth: True)

    def test_yesterdays_session_refuses(self) -> None:
        yesterday = dt.datetime.now(dt.UTC) - dt.timedelta(days=2)
        with pytest.raises(LiveRefusedError, match="no valid broker session"):
            _live(ALL, _adopt(now=yesterday))

    def test_no_reason_carries_a_credential(self) -> None:
        with pytest.raises(LiveRefusedError) as refused:
            _live({**ALL, "KITE_USER_ID": ""}, _adopt())
        assert API_SECRET not in str(refused.value) and TOKEN not in str(refused.value)

    def test_the_control_with_everything_it_builds_a_live_client(self) -> None:
        client, auth = _live(ALL, _adopt())
        assert venue_of(client) is Venue.LIVE
        assert auth.is_valid() and auth.api_key == "kiteappkey"
        assert client.access_token == TOKEN

    def test_the_session_expires_at_the_configured_reauth_time(self) -> None:
        config = AppConfig.model_validate({"broker": {"auth": {"daily_reauth_time": "06:45"}}})
        _client, auth = composition._live_client(config, Secrets(ALL), _adopt())
        assert auth.session is not None
        expires = auth.session.expires_at.astimezone(dt.timezone(dt.timedelta(hours=5.5)))
        assert (expires.hour, expires.minute) == (6, 45)


# ---------------------------------------------------------------------------
# The ATR with no strategy registered
# ---------------------------------------------------------------------------


class TestTheAtrSource:
    def test_no_strategy_means_no_atr_for_any_signal(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.ERROR):
            source = composition._atr_source(object(), {})  # type: ignore[arg-type]
        assert "no strategy is registered" in caplog.text
        now = dt.datetime(2026, 8, 25, 5, 0, tzinfo=dt.UTC)
        assert asyncio.run(source.atr("INFY", strategy_id="orb_classic", now=now)) is None

    def test_with_strategies_it_is_the_published_atr(self) -> None:
        source = composition._atr_source(object(), {"orb_classic": Timeframe.M5})  # type: ignore[arg-type]
        assert isinstance(source, PublishedATR)


# ---------------------------------------------------------------------------
# InstrumentRepository.with_session: one cache, many sessions
# ---------------------------------------------------------------------------


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows

    def scalar_one_or_none(self) -> Any:
        return None  # a cache miss reaches the session: the fake knows nothing


class _Session:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows

    async def execute(self, *_args: object) -> _Rows:
        return _Rows(self.rows)


class TestOneCacheManySessions:
    def test_a_sibling_answers_from_the_cache_loaded_at_start(self) -> None:
        parent = InstrumentRepository(_Session([(7, "INFY", Decimal("0.10"))]))  # type: ignore[arg-type]
        asyncio.run(parent.refresh_cache())
        sibling = parent.with_session(_Session([]))  # type: ignore[arg-type]
        assert sibling.tick_size("INFY") == Decimal("0.10")
        assert asyncio.run(sibling.symbol_id("INFY")) == 7

    def test_a_refresh_on_one_is_seen_by_all(self) -> None:
        parent = InstrumentRepository(_Session([(7, "INFY", Decimal("0.10"))]))  # type: ignore[arg-type]
        asyncio.run(parent.refresh_cache())
        sibling = parent.with_session(_Session([(8, "TCS", Decimal("0.50"))]))  # type: ignore[arg-type]
        asyncio.run(sibling.refresh_cache())
        assert parent.tick_size("TCS") == Decimal("0.50")
        # Each of the three dicts, from the parent: its own session knows nothing
        # of TCS, so only the shared cache can answer (a copied dict would miss).
        parent._session = _Session([])  # type: ignore[assignment]
        assert asyncio.run(parent.symbol_id("TCS")) == 8
        assert asyncio.run(parent.symbol_name(8)) == "TCS"
        with pytest.raises(UnknownSymbolError, match="was not called; guessing a tick would price"):
            parent.tick_size("INFY")  # a refresh REPLACES the master, on every sibling

    def test_the_sibling_reads_through_its_own_session(self) -> None:
        parent = InstrumentRepository(_Session([]))  # type: ignore[arg-type]
        own = _Session([(9, "SBIN", Decimal("0.05"))])
        sibling = parent.with_session(own)  # type: ignore[arg-type]
        assert sibling._session is own
