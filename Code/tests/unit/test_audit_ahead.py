"""The record of an act is on disk before the act is done (E17-S01, second review N1, N2, N6).

The chain here is a list: what is at stake is the disk, and what becomes of an entry
whose act nobody can vouch for. ``tests/integration/test_audit_ahead.py`` has the chain.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from algotrader.common import audit_ahead
from algotrader.common.audit import AuditEntry, AuditError
from algotrader.common.audit_ahead import NOT_KNOWN, AheadWriter, sole_user

pytestmark = [pytest.mark.unit]

CODE = Path(__file__).resolve().parents[2]


class Chain(AheadWriter):
    """An AheadWriter whose chain is ``rows``. ``down``: what every entry meets there."""

    def __init__(self, directory: Path, *, insert_seconds: float = 5) -> None:
        super().__init__(None, directory=directory, insert_seconds=insert_seconds)  # type: ignore[arg-type]
        self.rows: list[AuditEntry] = []
        self.tried = 0
        self.looked = 0
        self.answers_late = 0
        self.down: Exception | None = None

    async def _insert(self, entry: AuditEntry) -> str:
        self.tried += 1
        if self.down is not None:
            raise self.down
        self.rows.append(entry)
        if self.answers_late:
            self.answers_late -= 1
            raise TimeoutError
        return "hash"

    async def _there(self, entry: AuditEntry) -> bool:
        self.looked += 1
        return any(row.correlation_id == entry.correlation_id for row in self.rows)

    def said(self) -> list[tuple[str, Any]]:
        return [(row.outcome, row.payload["n"]) for row in self.rows]


@pytest.fixture
def kept(tmp_path: Path) -> Path:
    return tmp_path / "kept"


@pytest.fixture
def writer(kept: Path) -> Chain:
    return Chain(kept)


def _entry(n: int) -> AuditEntry:
    return AuditEntry(uuid.uuid4(), "TEST", "GRANTED", "test", {"n": n}, reason_code="WHY")


def _outage() -> OperationalError:
    return OperationalError("INSERT", {}, Exception("the server went away"))


def _full(*_args: object, **_facts: object) -> None:
    raise OSError(errno.ENOSPC, "No space left on device")


def _errors(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


class TestAnAct:
    async def test_it_is_on_disk_before_it_is_done_and_in_the_chain_after(
        self, writer: Chain, kept: Path
    ) -> None:
        intent = writer.intend([_entry(1), _entry(2)])
        assert [json.loads(p.read_text())["payload"]["n"] for p in sorted(kept.iterdir())] == [1, 2]
        assert await writer.land() and writer.rows == [], "nobody can say yet what became of it"
        assert writer.waiting() == 2
        writer.settle(intent, done=True)
        assert await writer.land()
        assert writer.said() == [("GRANTED", 1), ("GRANTED", 2)]
        assert (list(kept.iterdir()), writer.waiting()) == ([], 0)

    async def test_one_without_an_answer_is_said_to_be_that(self, writer: Chain) -> None:
        entry = _entry(1)
        writer.settle(writer.intend([entry]), done=False)
        assert await writer.land()
        (row,) = writer.rows
        assert (row.outcome, row.payload) == (NOT_KNOWN, {"n": 1, "meant": "GRANTED"})
        assert (row.correlation_id, row.reason_code) == (entry.correlation_id, "WHY")

    @pytest.mark.parametrize(
        ("settled", "outcome"), [(False, NOT_KNOWN), (True, "GRANTED")], ids=["before", "after"]
    )
    async def test_a_process_that_ended_left_it_for_the_next(
        self, writer: Chain, kept: Path, settled: bool, outcome: str
    ) -> None:
        intent = writer.intend([_entry(1)])
        if settled:
            writer.settle(intent, done=True)
        after = Chain(kept)
        assert after.waiting() == 1
        assert await after.land()
        assert after.said() == [(outcome, 1)]

    async def test_they_land_in_the_order_they_came(self, writer: Chain) -> None:
        intents = [writer.intend([_entry(n)]) for n in range(12)]
        for intent in reversed(intents):
            writer.settle(intent, done=True)
        await asyncio.gather(*(writer.land() for _ in range(5)))
        assert [n for _, n in writer.said()] == list(range(12))

    async def test_one_that_is_wrong_is_the_callers_error_and_nothing_is_kept(
        self, writer: Chain, kept: Path
    ) -> None:
        wrong = AuditEntry(uuid.uuid4(), "TEST", "X", "test", {"n": float("nan")})
        for entries in ([wrong], [_entry(1), wrong]):
            with pytest.raises(AuditError):
                writer.intend(entries)
        assert not kept.exists(), "the act was refused, and the first tells of it"
        assert writer.waiting() == 0


class TestTheChainIsAway:
    async def test_it_waits_and_says_so_once(
        self, writer: Chain, caplog: pytest.LogCaptureFixture
    ) -> None:
        writer.settle(writer.intend([_entry(1)]), done=True)
        writer.settle(writer.intend([_entry(2)]), done=True)
        writer.down = _outage()
        for _ in range(3):
            assert await writer.land() is False
        assert writer.tried == 3, "the second has no better chance than the first"
        assert len(_errors(caplog)) == 1 and "DO NOT REACH THE CHAIN" in _errors(caplog)[0]
        assert writer.waiting() == 2
        writer.down = None
        assert await writer.land()
        assert writer.said() == [("GRANTED", 1), ("GRANTED", 2)]
        assert "audit entries reach the chain again" in caplog.text
        # And it is news again when it comes back.
        writer.settle(writer.intend([_entry(3)]), done=True)
        writer.down = _outage()
        assert await writer.land() is False
        assert len(_errors(caplog)) == 2

    async def test_a_chain_that_says_nothing_is_away_too(self, kept: Path) -> None:
        class Silent(Chain):
            async def _insert(self, entry: AuditEntry) -> str:
                await asyncio.sleep(60)
                return await super()._insert(entry)

        writer = Silent(kept, insert_seconds=0.05)
        writer.settle(writer.intend([_entry(1)]), done=True)
        assert await asyncio.wait_for(writer.land(), 5) is False
        assert writer.waiting() == 1

    async def test_one_the_database_refuses_holds_up_no_other(
        self, writer: Chain, kept: Path
    ) -> None:
        writer.settle(writer.intend([_entry(1)]), done=True)
        writer.down = IntegrityError("INSERT", {}, Exception("a constraint"))
        assert await writer.land()
        writer.down = None
        writer.settle(writer.intend([_entry(2)]), done=True)
        assert await writer.land()
        assert writer.said() == [("GRANTED", 2)]
        (refused,) = (kept / "quarantine" / "refused.jsonl").read_text().splitlines()
        assert json.loads(json.loads(refused)["line"])["payload"] == {"n": 1}


class TestTheChainAnswersLate:
    """It has the entry, and nobody heard (third look, M2). What it has is looked for;
    ``tests/integration/test_audit_ahead.py`` does that over a real one."""

    async def test_it_is_not_there_again_for_each_try(self, writer: Chain, kept: Path) -> None:
        writer.settle(writer.intend([_entry(1)]), done=True)
        writer.answers_late = 1
        assert await writer.land() is False
        for _ in range(3):
            assert await writer.land()
        assert writer.said() == [("GRANTED", 1)]
        assert list(kept.iterdir()) == []

    async def test_what_a_process_that_ended_left_is_looked_for_too(
        self, writer: Chain, kept: Path
    ) -> None:
        writer.settle(writer.intend([_entry(1)]), done=True)
        writer.answers_late = 1
        assert await writer.land() is False
        after = Chain(kept)
        after.rows = writer.rows
        assert await after.land()
        assert after.said() == [("GRANTED", 1)]

    async def test_a_new_one_costs_no_question(self, writer: Chain) -> None:
        for n in range(3):
            writer.settle(writer.intend([_entry(n)]), done=True)
            assert await writer.land()
        assert (writer.tried, writer.looked) == (3, 0)


class TestTheDiskIsInTrouble:
    @pytest.mark.parametrize("room", ["none", "for half of it"])
    async def test_a_disk_that_takes_nothing_does_not_cost_the_entry(
        self,
        writer: Chain,
        kept: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        room: str,
    ) -> None:
        def append(path: Path, line: str) -> None:
            if room != "none":
                path.write_text(line[:20], encoding="utf-8")
            _full()

        monkeypatch.setattr(audit_ahead, "_append_durably", append)
        done, doubtful = _entry(1), _entry(2)
        for entry, known in ((done, True), (doubtful, False)):
            writer.settle(writer.intend([entry]), done=known)
        assert list(kept.iterdir()) == [], "half an entry is of no use to anybody"
        assert writer.waiting() == 2
        # Should the process end now, the log has all there is to know.
        first, second = _errors(caplog)
        assert "AUDIT DISK UNUSABLE" in first and str(done.correlation_id) in first
        assert str(doubtful.correlation_id) in second
        writer.down = _outage()
        assert await writer.land() is False
        assert writer.waiting() == 2
        writer.down = None
        assert await writer.land()
        assert writer.said() == [("GRANTED", 1), (NOT_KNOWN, 2)]
        assert writer.waiting() == 0

    async def test_a_file_that_will_not_go_is_not_landed_again(
        self, writer: Chain, kept: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writer.settle(writer.intend([_entry(1)]), done=True)
        with monkeypatch.context() as stuck:
            stuck.setattr(Path, "unlink", _full)
            for _ in range(3):
                assert await writer.land(), "the chain has it"
            assert len(list(kept.iterdir())) == 1, "control"
        assert writer.said() == [("GRANTED", 1)]
        assert await writer.land()
        assert list(kept.iterdir()) == []

    async def test_one_that_cannot_be_renamed_is_still_known_to_be_done(
        self, writer: Chain, kept: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        intent = writer.intend([_entry(1)])
        with monkeypatch.context() as stuck:
            stuck.setattr(Path, "rename", _full)
            writer.settle(intent, done=True)
        assert await writer.land()
        assert writer.said() == [("GRANTED", 1)]
        assert list(kept.iterdir()) == []

    async def test_and_its_intent_stays_until_the_chain_has_it(
        self,
        writer: Chain,
        kept: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Third look, M1: it went first, and a process that ended then left no trace of
        an act that was done."""
        entry = _entry(1)
        intent = writer.intend([entry])
        with monkeypatch.context() as stuck:
            stuck.setattr(Path, "rename", _full)
            writer.settle(intent, done=True)
        whole, *more = _errors(caplog)
        assert "AUDIT DISK UNUSABLE" in whole and str(entry.correlation_id) in whole and not more
        writer.down = _outage()
        for _ in range(3):
            assert await writer.land() is False
        assert "but for 1 that only this process has" in _errors(caplog)[1]
        assert (writer.waiting(), writer.not_on_disk()) == (1, 1)
        after = Chain(kept)  # the process ends here
        assert await after.land()
        assert after.said() == [(NOT_KNOWN, 1)]

    async def test_what_only_this_process_has_lands_though_the_directory_cannot_be_listed(
        self, writer: Chain, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with monkeypatch.context() as stuck:
            stuck.setattr(audit_ahead, "_append_durably", _full)
            writer.settle(writer.intend([_entry(1)]), done=True)
            stuck.setattr(Path, "iterdir", _full)
            assert await writer.land() is False, "what is on disk is not known"
            assert writer.said() == [("GRANTED", 1)]
        assert await writer.land()
        assert writer.said() == [("GRANTED", 1)]

    @pytest.mark.parametrize(
        "content", [b"\xff\xfe\x00 not text", b'{"n": 1', b"", b"[]", b'{"stage": "X"}']
    )
    async def test_what_is_no_entry_is_set_aside_and_said(
        self, writer: Chain, kept: Path, caplog: pytest.LogCaptureFixture, content: bytes
    ) -> None:
        kept.mkdir()
        (kept / "0.done").write_bytes(content)
        writer.settle(writer.intend([_entry(2)]), done=True)
        assert await writer.land()
        assert writer.said() == [("GRANTED", 2)]
        assert not (kept / "0.done").exists()
        (refused,) = (kept / "quarantine" / "refused.jsonl").read_text().splitlines()
        expected = content.decode(errors="backslashreplace").strip()
        assert json.loads(refused)["line"] == expected
        assert "AUDIT ENTRY REFUSED" in caplog.text

    @pytest.mark.parametrize("trouble", ["cannot be read", "has no room in quarantine"])
    async def test_what_cannot_be_dealt_with_stays_and_holds_up_no_other(
        self,
        writer: Chain,
        kept: Path,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        trouble: str,
    ) -> None:
        kept.mkdir()
        bad = kept / "0.done"
        bad.write_text("torn", encoding="utf-8")
        writer.settle(writer.intend([_entry(2)]), done=True)
        read = Path.read_text

        def refuse(path: Path, *args: Any, **facts: Any) -> str:
            if path == bad:
                raise PermissionError(errno.EACCES, "Permission denied")
            return read(path, *args, **facts)

        with monkeypatch.context() as stuck:
            if trouble == "cannot be read":
                stuck.setattr(Path, "read_text", refuse)
            else:
                stuck.setattr(writer, "_quarantine", _full)
            for _ in range(3):
                assert await writer.land() is False, "it is not dropped without a word"
        assert writer.said() == [("GRANTED", 2)]
        assert bad.read_text(encoding="utf-8") == "torn"
        assert len(_errors(caplog)) == 1
        assert await writer.land(), "control: once that is over"
        assert not bad.exists()

    async def test_a_directory_that_cannot_be_listed_ends_nothing(
        self, writer: Chain, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Nor does it end a service that stops, and says what it leaves behind."""
        writer.settle(writer.intend([_entry(1)]), done=True)
        with monkeypatch.context() as stuck:
            stuck.setattr(Path, "iterdir", _full)
            assert await writer.land() is False
            assert writer.waiting() == 0
        assert writer.waiting() == 1, "control: it is there"


_HOLDS = """
import sys, time
from pathlib import Path
from algotrader.common.audit_ahead import sole_user
with sole_user(Path(sys.argv[1])) as mine:
    print(mine, flush=True)
    time.sleep(60)
"""


class TestOneDirectoryOneProcess:
    def test_a_second_user_is_told(self, kept: Path) -> None:
        with sole_user(kept) as mine, sole_user(kept) as theirs:
            assert (mine, theirs) == (True, False)
        with sole_user(kept) as mine:
            assert mine, "control: it was given back"

    def test_or_waits_as_long_as_it_says(self, kept: Path) -> None:
        with ThreadPoolExecutor(1) as other:

            def ask(wait: float) -> bool:
                with sole_user(kept, wait=wait) as theirs:
                    return theirs

            with sole_user(kept):
                assert other.submit(ask, 0.2).result(5) is False
                asked = other.submit(ask, 30)
                time.sleep(0.3)
                assert not asked.done(), "control: it is waiting"
            assert asked.result(5) is True

    def test_it_is_given_back_however_the_process_ends(self, kept: Path) -> None:
        holder = subprocess.Popen(
            [sys.executable, "-c", _HOLDS, str(kept)],
            cwd=CODE,
            env={**os.environ, "PYTHONPATH": str(CODE / "src")},
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert holder.stdout is not None
            assert holder.stdout.readline() == "True\n"
            with sole_user(kept) as mine:
                assert not mine, "control: that process has it"
        finally:
            holder.kill()
            holder.communicate()
        with sole_user(kept, wait=5) as mine:
            assert mine

    def test_a_disk_without_room_for_the_lock_stops_nobody(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        (tmp_path / "file").write_text("in the way of a directory", encoding="utf-8")
        with sole_user(tmp_path / "file" / "kept") as mine:
            assert mine
        assert "nobody can say who else uses" in caplog.text

    async def test_what_another_program_left_is_let_be_while_nobody_knows_if_it_is_at_work(
        self,
        writer: Chain,
        kept: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A lock that only root can open, after one command run as root (third look, L2):
        its act in hand landed as one that nobody can vouch for."""
        theirs = Chain(kept)
        intent = theirs.intend([_entry(1)])

        def refuse(*_args: object) -> int:
            raise PermissionError(errno.EACCES, "Permission denied")

        with monkeypatch.context() as locked:
            locked.setattr(audit_ahead.os, "open", refuse)
            for _ in range(3):
                assert await writer.land_left() is False, "it waits, and nobody lands it"
            assert writer.rows == []
            assert len(_errors(caplog)) == 1 and len(caplog.records) == 1
            theirs.settle(intent, done=True)
            assert await theirs.land()
            assert await writer.land_left(), "control: nothing waits"
            locked.setattr(Path, "iterdir", _full)
            assert await writer.land_left() is False, "nobody can say that nothing does"
        assert theirs.said() == [("GRANTED", 1)]
        theirs.intend([_entry(2)])  # and that process ends
        assert await writer.land_left()
        assert writer.said() == [(NOT_KNOWN, 2)], "control: with the lock it is landed"

    async def test_its_file_is_no_entry(self, writer: Chain, kept: Path) -> None:
        with sole_user(kept) as mine:
            assert mine
            writer.settle(writer.intend([_entry(1)]), done=True)
            assert await writer.land()
        assert writer.said() == [("GRANTED", 1)]
