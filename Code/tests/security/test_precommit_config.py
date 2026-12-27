"""The pre-commit barrier is one pre-commit can find, and its rules match this tree (audit SEC-010).

It lived in Code/, below the git root, so ``pre-commit install`` never found
it; its .env rule was anchored at the root and could not match Code/.env; its
safety hook ran a tests/ directory that does not exist from the root; and its
ruff was not CI's. Held here statically, so the config cannot drift back.

The owner's first install (18 Nov 2026) then found two more, both in the
config that fixed the first four:

- the local hooks ran ``bash -c``, and on Windows ``bash`` on the PATH was WSL's
  launcher, which failed both with ``execvpe(/bin/bash)``;
- the ruff hook passed ``--config Code/pyproject.toml`` and ``--fix``. Passed
  that way, the config's paths resolve against the repository root, so the
  project's own package and per-file rules were lost, and ``--fix`` rewrote
  92 files into an import order CI rejects.

Each is held below. The .env rule was probed end to end in a scratch
repository: a forced ``git add Code/.env`` was refused at commit.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
CONFIG = REPO / ".pre-commit-config.yaml"


def _hooks() -> dict[str, dict[str, Any]]:
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    return {
        hook["id"]: {**hook, "rev": repo.get("rev"), "repo": repo["repo"]}
        for repo in config["repos"]
        for hook in repo["hooks"]
    }


def test_the_config_is_at_the_git_root_and_only_there() -> None:
    assert CONFIG.exists()
    assert not (REPO / "Code" / ".pre-commit-config.yaml").exists()


@pytest.mark.parametrize(
    ("path", "refused"),
    [
        ("Code/.env", True),
        (".env", True),
        ("Code/.env.local", True),
        ("deep/x/.env.prod", True),
        ("Code/.env.example", False),  # the template is meant to be committed
        (".env.example", False),
        ("Code/src/algotrader/common/envelope.py", False),
        ("Code/.envrc.md", False),
    ],
)
def test_the_env_rule_matches_at_any_depth(path: str, refused: bool) -> None:
    """pre-commit selects a hook's files with re.search on `files`, minus
    `exclude`; a `fail` hook refuses every file it selects."""
    hook = _hooks()["no-env-files"]
    assert hook["language"] == "fail"
    selected = bool(re.search(hook["files"], path)) and not re.search(hook["exclude"], path)
    assert selected is refused


def test_no_local_hook_needs_a_shell() -> None:
    local = {hook_id: hook for hook_id, hook in _hooks().items() if hook["repo"] == "local"}
    assert local, "no local hook - nothing was checked"
    for hook_id, hook in local.items():
        assert not re.search(r"\b(bash|sh|cmd|powershell)\b", str(hook.get("entry", ""))), hook_id


def test_ruff_is_the_version_ci_runs() -> None:
    constraints = (REPO / "Code" / "constraints.txt").read_text(encoding="utf-8")
    pinned = re.search(r"^ruff==(\S+)$", constraints, re.M)
    assert pinned is not None
    assert _hooks()["ruff"]["rev"] == f"v{pinned.group(1)}"


def test_ruff_only_checks_and_finds_the_projects_config_itself() -> None:
    hooks = _hooks()
    for hook_id in ("ruff", "ruff-format"):
        args = hooks[hook_id].get("args", [])
        assert "--fix" not in args, f"{hook_id} must not rewrite the owner's files"
        assert "--config" not in args, f"{hook_id}: --config resolves its paths from the root"
    assert "--check" in hooks["ruff-format"].get("args", [])


def test_the_doc_claims_hook_checks_the_pre_live_checklist() -> None:
    """E24-S09: the design documents are checked only by this hook (QA does not
    carry them), so its absence - or a list that dropped the checklist, which
    called B1 closed five days after the audit reopened it - checks nothing."""
    hook = _hooks()["doc-claims"]
    assert hook["entry"] == "python scripts/hooks/doc_claims.py"
    assert all(re.search(hook["files"], p) for p in ("README.md", "Code/CLAUDE.md"))
    assert re.search(hook["files"], "Code/tests/unit/test_doc_claims.py")
    text = (REPO / "scripts" / "hooks" / "doc_claims.py").read_text(encoding="utf-8")
    assert '"PRE_LIVE_CHECKLIST"' in text and '"MASTER_REFERENCE"' in text
    # E23-S12: the history moved out of Code/CLAUDE.md, where the suite checked
    # it on every branch; this list is now the only thing that checks it.
    assert '"ENGINEERING_HISTORY"' in text
    assert "DOC_CLAIMS_EXTRA" in text
    assert "DOC_CLAIMS_EXTRA" in (
        REPO / "Code" / "tests" / "unit" / "test_doc_claims.py"
    ).read_text(encoding="utf-8")


def test_the_safety_hook_runs_the_projects_tests_in_code() -> None:
    hook = _hooks()["safety-invariants"]
    script = REPO / "scripts" / "hooks" / "safety_invariants.py"
    assert hook["entry"] == "python scripts/hooks/safety_invariants.py"
    text = script.read_text(encoding="utf-8")
    assert '"tests/security"' in text and "cwd=CODE" in text
    assert (REPO / "Code" / "tests" / "security").is_dir()


@pytest.mark.parametrize("name", ["safety_invariants", "doc_claims"])
def test_a_hook_tests_the_tree_it_runs_in(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The venv's own install can name another checkout: on 27 Dec 2026 a commit in
    one worktree ran its tests against the code of the next."""
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / "hooks" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    hook = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hook)
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").touch()
    ran: dict[str, Any] = {}

    def run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        ran.update(kwargs)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(hook, "CODE", tmp_path)
    monkeypatch.setattr(subprocess, "run", run)
    assert hook.main() == 0
    assert ran["cwd"] == tmp_path
    assert ran["env"]["PYTHONPATH"] == str(tmp_path / "src")


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def test_a_commit_from_a_linked_worktree_leaves_the_repository_alone(tmp_path: Path) -> None:
    """There git gives a hook the repository's full paths. The safety hook's tests
    build repositories of their own, and ran `git init` and `git add` on that one:
    it was marked bare and its index replaced (27 Dec 2026)."""
    repo, elsewhere = tmp_path / "repo", tmp_path / "elsewhere"
    repo.mkdir()
    elsewhere.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("a", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "first")
    _git(repo, "worktree", "add", "-q", str(tmp_path / "linked"))
    git_dir = repo / ".git" / "worktrees" / "linked"
    index = (git_dir / "index").read_bytes()
    env = {**os.environ, "GIT_DIR": str(git_dir), "GIT_INDEX_FILE": str(git_dir / "index")}

    builds_one = ["tests/security/test_story_gate.py", "-k", "the_secret_scan_reads_changed"]
    done = subprocess.run(
        [sys.executable, "-m", "pytest", *builds_one, "-q", "-p", "no:cacheprovider", "--no-cov"],
        cwd=REPO / "Code",
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stdout[-2000:]
    assert _git(repo, "config", "core.bare") == "false"
    assert (git_dir / "index").read_bytes() == index

    # The control: under the same variables, the command such a test starts with.
    _git(elsewhere, "init", "-q", env=env)
    assert _git(repo, "config", "core.bare") == "true"


def test_the_secret_scan_hook_is_present() -> None:
    assert "gitleaks" in _hooks()
