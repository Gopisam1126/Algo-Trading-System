"""Claude Code's guard refuses a push to PROD or QA and a staged secret (E23-S13).

``scripts/hooks/claude_guard.py`` runs before every Bash and PowerShell call
Claude Code makes in this repository. PROD's two gates (promote.yml's exit and
promote.py's DEV -> QA-only rule) never see a hand-typed ``git push origin
PROD``, and branch protection on PROD is off - so the one command an agent could
type to reach PROD went through nothing. QA moves only through promote.py, whose
checks a direct push skips.

Each refusal below asserts its *reason*, not just the refusal, so a test cannot
pass because an earlier, unrelated rule refused first. Every family of refusals
has controls: a guard that refused every command would pass every refusal test
and stop all work.

The guard is read from ``scripts/hooks``, which QA carries. The settings that
wire it live in a folder QA promotion strips, so their wiring is checked by the
DEV-side pre-commit hook (``--check-settings``), and here only against
documents this test writes itself.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "hooks" / "claude_guard.py"


def _guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location("claude_guard", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _guard()


def refusal(command: str, cwd: str | None = None, powershell: bool = False) -> str | None:
    """The guard's reason for refusing ``command``, or None if it may run."""
    try:
        guard.check_command(command, cwd, powershell=powershell)
    except guard.RefusalError as exc:
        return str(exc)
    return None


def _repo_on(tmp_path: Path, branch: str) -> Path:
    """A real git repository with ``branch`` checked out."""
    root = tmp_path / "repo"
    root.mkdir()
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q", "-b", "DEV"], check=True)
    (root / "f.txt").write_text("x", encoding="utf-8")
    subprocess.run([*git, "add", "f.txt"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    if branch != "DEV":
        subprocess.run([*git, "checkout", "-q", "-b", branch], check=True)
    return root


# ------------------------------------------------------------ push to PROD/QA


@pytest.mark.parametrize(
    "command",
    [
        "git push origin PROD",
        "git push origin QA",
        "git push origin +PROD",
        "git push origin HEAD:PROD",
        "git push origin DEV:refs/heads/PROD",
        "git push origin refs/heads/DEV:refs/heads/QA",
        "git push origin :QA",
        "git push origin --delete QA",
        "git push origin prod",
        "git push --force origin Qa",
        "git push origin DEV QA",
        "git push origin origin/QA:QA",
        "git -C /some/repo push origin PROD",
        "git -c push.default=current push origin PROD",
        "/usr/bin/git push origin PROD",
        "git.exe push origin PROD",
        "GIT_TRACE=1 git push origin PROD",
        "env GIT_TRACE=1 git push origin PROD",
        "cd /c/repo && git push origin PROD",
        "git status; git push origin QA",
        "git fetch -q origin || git push origin PROD",
        'bash -c "git push origin QA"',
        "sh -c 'cd x && git push origin PROD'",
        "echo $(git push origin PROD)",
        "echo `git push origin QA`",
        "git push origin PROD 2>&1 | tail -3",
        "git push origin PROD; if ($?) { Write-Output done }",
        "& git push origin PROD",
    ],
)
def test_a_push_naming_prod_or_qa_is_refused(command: str) -> None:
    reason = refusal(command)
    assert reason is not None, f"not refused: {command}"
    assert "protected branch" in reason


@pytest.mark.parametrize(
    "command", ["git push --all origin", "git push origin --mirror", "git push --all=origin"]
)
def test_pushing_every_branch_is_refused(command: str) -> None:
    reason = refusal(command)
    assert reason is not None
    assert "pushes every branch" in reason


@pytest.mark.parametrize(
    "command",
    [
        "git push --force origin DEV",
        "git push -f origin DEV",
        "git push -uf origin DEV",
        "git push --force-with-lease origin DEV",
        "git push --force-with-lease=DEV:abc123 origin DEV",
        "git push origin +DEV",
        "git push origin +refs/heads/DEV:refs/heads/DEV",
    ],
)
def test_a_force_push_of_any_branch_is_refused(command: str) -> None:
    reason = refusal(command)
    assert reason is not None, command
    assert "force-pushes" in reason


@pytest.mark.parametrize(
    "command",
    [
        "git push origin DEV",
        "git push -u origin DEV",
        "git push --follow-tags origin DEV",
        "git push --set-upstream origin DEV",
        "git push origin DEV:DEV",
        "git push origin refs/heads/DEV:refs/heads/DEV",
        "git push origin feature/QA-notes",
        "git push origin v1.0",
        "git push origin DEV 2>&1 | tail -5",
        "cd /c/repo && git push origin DEV",
    ],
)
def test_the_control_a_push_to_dev_runs(command: str) -> None:
    assert refusal(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "python scripts/promote.py --from DEV --to QA",
        "python scripts/promote.py --from DEV --to QA --dry-run",
        "git fetch -q origin QA PROD",
        "git log --no-merges --oneline origin/QA..origin/DEV",
        "git rev-parse origin/DEV origin/QA HEAD",
        "git worktree add --detach /tmp/qa origin/QA",
        "git diff origin/PROD -- Code",
        "git branch -a | grep PROD",
    ],
)
def test_the_control_naming_qa_or_prod_without_pushing_runs(command: str) -> None:
    """The lifecycle reads QA and PROD all the time, and promotes with promote.py."""
    assert refusal(command) is None


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m "never git push origin PROD; git add Code/.env"',
        "git commit -F - <<'EOF'\nWhy: git push origin PROD went through nothing.\n"
        "git add Code/.env is refused too.\nEOF",
        "git commit -m \"$(cat <<'EOF'\ngit push origin QA is promote.py's job\nEOF\n)\"",
        "git commit -m @'\nIt's refused: git push origin PROD; git push --all\n'@",
        "echo 'git push origin PROD'",
        'grep -n "git push origin PROD" docs/notes.md',
    ],
)
def test_the_control_a_push_mentioned_in_text_is_not_a_push(command: str) -> None:
    """Commit messages, heredocs, here-strings and quoted arguments are data."""
    assert refusal(command) is None


def test_a_bare_push_from_a_protected_branch_is_refused(tmp_path: Path) -> None:
    root = _repo_on(tmp_path, "QA")
    for command in ("git push", "git push origin", "git push origin HEAD", "git push -u origin @"):
        reason = refusal(command, str(root))
        assert reason is not None, command
        assert "checked-out branch 'QA'" in reason


def test_the_control_a_bare_push_from_dev_runs(tmp_path: Path) -> None:
    root = _repo_on(tmp_path, "DEV")
    for command in ("git push", "git push origin", "git push origin HEAD"):
        assert refusal(command, str(root)) is None, command


def test_a_bare_push_where_the_branch_cannot_be_read_is_refused(tmp_path: Path) -> None:
    """Fail closed: outside a repository the branch is unknown, so no guess."""
    reason = refusal("git push", str(tmp_path))
    assert reason is not None
    assert "could not be read" in reason


def test_head_with_an_explicit_destination_is_judged_by_the_destination(tmp_path: Path) -> None:
    root = _repo_on(tmp_path, "QA")
    assert refusal("git push origin HEAD:DEV", str(root)) is None
    reason = refusal("git push origin HEAD:PROD", str(root))
    assert reason is not None
    assert "protected branch" in reason


def test_a_push_on_a_later_line_is_refused() -> None:
    """A multi-line command is several commands, one per line."""
    reason = refusal("git status\ngit push origin QA")
    assert reason is not None
    assert "protected branch" in reason


def test_a_redirection_is_not_a_command_separator() -> None:
    """``2>&1`` and ``&>`` stay with their command; only a lone ``&`` separates."""
    assert list(guard.split_commands("git push origin DEV 2>&1 | tail")) == [
        "git push origin DEV 2>&1 ",
        " tail",
    ]
    assert list(guard.split_commands("make &> log & git status")) == [
        "make &> log ",
        " git status",
    ]


# ------------------------------------------------------------ gh api


def test_writing_a_protected_ref_through_the_api_is_refused() -> None:
    for command in (
        "gh api -X PATCH repos/o/r/git/refs/heads/PROD -f sha=abc",
        "gh api --method=DELETE repos/o/r/git/refs/heads/QA",
        "gh api repos/o/r/git/refs/heads/QA -f sha=abc -F force=true",
    ):
        reason = refusal(command)
        assert reason is not None, command
        assert "PROD or QA ref" in reason


def test_the_control_reading_a_protected_ref_runs() -> None:
    assert refusal("gh api repos/o/r/git/refs/heads/PROD") is None
    assert refusal("gh api -X PATCH repos/o/r/git/refs/heads/DEV -f sha=abc") is None


# ------------------------------------------------------------ git add


@pytest.mark.parametrize(
    "command",
    [
        "git add Code/.env",
        "git add -f Code/.env",
        "git add --force .env",
        "git add ./Code/.env.local",
        "git add .env.production",
        "git add Code/secrets.env",
        "git stage Code/.env",
        "git add README.md Code/.env",
    ],
)
def test_staging_a_env_file_is_refused(command: str) -> None:
    reason = refusal(command)
    assert reason is not None, command
    assert ".env files hold secrets" in reason


@pytest.mark.parametrize(
    "command",
    [
        "git add Code/data/trades.db",
        "git add -f Code/data/historical/RELIANCE.parquet",
        "git add data/",
        "git add Code/data",
    ],
)
def test_staging_anything_under_data_is_refused(command: str) -> None:
    reason = refusal(command)
    assert reason is not None, command
    assert "nothing under data/" in reason


@pytest.mark.parametrize(
    "command",
    [
        "git add Code/.env.example",
        "git add Code/data/archive/.gitkeep",
        "git add -A",
        "git add .",
        "git add Code/tests/unit/test_data_quality.py",
        "git add Code/src/algotrader/common/env.py",
        "git add Code/.envrc.md",
    ],
)
def test_the_control_staging_ordinary_files_runs(command: str) -> None:
    assert refusal(command) is None


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("git add Code\\.env.local", ".env files hold secrets"),
        ("git add Code\\data\\archive\\2026.csv", "nothing under data/"),
        ("git add -f .\\Code\\data\\trades.db; if ($?) { 'ok' }", "nothing under data/"),
    ],
)
def test_powershell_backslash_paths_are_read_as_paths(command: str, reason: str) -> None:
    """PowerShell's escape is the backtick: ``Code\\data\\x`` is a path there."""
    found = refusal(command, powershell=True)
    assert found is not None, command
    assert reason in found


def test_the_control_powershell_backslash_paths_to_ordinary_files_run() -> None:
    assert refusal("git add Code\\.env.example", powershell=True) is None
    assert refusal("git add Code\\tests\\unit\\test_x.py", powershell=True) is None


# ------------------------------------------------------------ unparseable input


def test_an_unparseable_push_to_prod_is_refused() -> None:
    reason = refusal('git push origin "PROD')
    assert reason is not None
    assert "unparseable" in reason


def test_the_control_an_unparseable_harmless_command_runs() -> None:
    assert refusal('echo "unbalanced') is None


# ------------------------------------------------------------ the entry point


def _payload(command: str, tool: str = "Bash") -> str:
    return json.dumps({"tool_name": tool, "tool_input": {"command": command}, "cwd": str(REPO)})


def test_main_refuses_with_exit_2_and_a_reason(capsys: pytest.CaptureFixture[str]) -> None:
    assert guard.main(_payload("git push origin PROD")) == 2
    assert "claude_guard: refused" in capsys.readouterr().err


def test_the_control_main_lets_dev_through(capsys: pytest.CaptureFixture[str]) -> None:
    assert guard.main(_payload("git push origin DEV")) == 0
    assert capsys.readouterr().err == ""


def test_main_reads_powershell_calls_too() -> None:
    assert guard.main(_payload("git push origin QA; if ($?) { 'ok' }", tool="PowerShell")) == 2


def test_main_with_no_command_lets_the_call_through() -> None:
    assert guard.main(json.dumps({"tool_name": "Bash", "tool_input": {}})) == 0


def test_main_judges_text_that_is_not_json_crudely() -> None:
    assert guard.main("git push origin PROD") == 2
    assert guard.main("ls -la") == 0


def test_a_defect_in_the_parser_does_not_wave_a_push_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A crash falls back to the crude scan: still refuses, still lets work run."""

    def broken(command: str, cwd: str | None = None, depth: int = 0, **_: object) -> None:
        raise RuntimeError("parser defect")

    monkeypatch.setattr(guard, "check_command", broken)
    assert guard.main(_payload("git push origin PROD")) == 2
    assert guard.main(_payload("git status")) == 0


def test_the_script_runs_as_claude_code_runs_it() -> None:
    """The real entry point, as a process, with the JSON on stdin."""
    refused = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=_payload("git push origin PROD"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused.returncode == 2
    assert "protected branch" in refused.stderr
    allowed = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=_payload("git push origin DEV"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert allowed.returncode == 0, allowed.stderr


# ------------------------------------------------------------ settings wiring


def _settings(**overrides: object) -> dict[str, object]:
    hook = {
        "type": "command",
        "command": 'python "$CLAUDE_PROJECT_DIR/scripts/hooks/claude_guard.py"',
        "onFailure": "block",
    }
    settings: dict[str, object] = {
        "permissions": {"deny": list(guard.REQUIRED_DENY)},
        "hooks": {"PreToolUse": [{"matcher": "Bash|PowerShell", "hooks": [hook]}]},
    }
    settings.update(overrides)
    return settings


def test_the_required_deny_rules_are_pinned() -> None:
    """Shrinking the permission layer is a deliberate edit that shows in a diff."""
    rules = {
        "git push *PROD*",
        "git push *QA*",
        "git push *--all*",
        "git push *--mirror*",
        "git push *--force*",
        "git add *.env",
        "git add *.env *",
    }
    assert set(guard.REQUIRED_DENY) == {f"{t}({r})" for t in ("Bash", "PowerShell") for r in rules}


def test_settings_that_wire_the_guard_pass() -> None:
    assert guard.check_settings(json.dumps(_settings())) == []


def test_settings_that_are_not_json_fail() -> None:
    problems = guard.check_settings('{"hooks": {},}')
    assert len(problems) == 1
    assert "not valid JSON" in problems[0]


def test_a_tool_left_unguarded_fails() -> None:
    settings = _settings()
    settings["hooks"]["PreToolUse"][0]["matcher"] = "Bash"  # type: ignore[index]
    problems = guard.check_settings(json.dumps(settings))
    assert problems == [
        "no PreToolUse hook on PowerShell runs scripts/hooks/claude_guard.py with onFailure 'block'"
    ]


def test_a_guard_that_fails_open_fails() -> None:
    settings = _settings()
    del settings["hooks"]["PreToolUse"][0]["hooks"][0]["onFailure"]  # type: ignore[index]
    assert len(guard.check_settings(json.dumps(settings))) == 2


def test_a_missing_deny_rule_fails() -> None:
    settings = _settings(permissions={"deny": list(guard.REQUIRED_DENY[1:])})
    assert guard.check_settings(json.dumps(settings)) == [
        f"permissions.deny lacks {guard.REQUIRED_DENY[0]!r}"
    ]


def test_the_check_settings_command_exits_nonzero_on_a_bad_file(tmp_path: Path) -> None:
    good = tmp_path / "good.json"
    good.write_text(json.dumps(_settings()), encoding="utf-8")
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(_settings(permissions={"deny": []})), encoding="utf-8")
    run = [sys.executable, str(SCRIPT), "--check-settings"]
    assert subprocess.run([*run, str(good)], capture_output=True, check=False).returncode == 0
    failed = subprocess.run([*run, str(bad)], capture_output=True, text=True, check=False)
    assert failed.returncode == 1
    assert "permissions.deny lacks" in failed.stderr


def test_with_no_path_it_checks_the_settings_of_its_own_repository(tmp_path: Path) -> None:
    """The pre-commit hook passes no path: the guard finds SETTINGS_FILE from
    where it sits, so the hook and the file cannot drift apart."""
    copy = tmp_path / "scripts" / "hooks" / "claude_guard.py"
    copy.parent.mkdir(parents=True)
    copy.write_bytes(SCRIPT.read_bytes())
    run = [sys.executable, str(copy), "--check-settings"]
    missing = subprocess.run(run, capture_output=True, text=True, check=False)
    assert missing.returncode == 1
    assert "cannot read" in missing.stderr
    settings = tmp_path / guard.SETTINGS_FILE
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps(_settings()), encoding="utf-8")
    assert subprocess.run(run, capture_output=True, check=False).returncode == 0
    settings.write_text(json.dumps(_settings(permissions={"deny": []})), encoding="utf-8")
    failed = subprocess.run(run, capture_output=True, text=True, check=False)
    assert failed.returncode == 1
    assert "permissions.deny lacks" in failed.stderr


def test_the_pre_commit_hook_checks_the_wiring() -> None:
    """Nothing under Code/ may read the settings (QA does not carry them), so the
    DEV-side pre-commit hook is the check that they still wire the guard."""
    config = yaml.safe_load((REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    hooks = {hook["id"]: hook for repo in config["repos"] for hook in repo["hooks"]}
    hook = hooks["claude-settings"]
    assert hook["entry"] == f"python {guard.HOOK_SCRIPT} --check-settings"
    assert hook["language"] == "python"
    assert hook["pass_filenames"] is False
    assert re.search(hook["files"], guard.SETTINGS_FILE)
    assert re.search(hook["files"], guard.HOOK_SCRIPT)
    assert not re.search(hook["files"], "Code/src/algotrader/main.py")


# --------------------------------------------------------------- git aliases


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("git -c alias.x='push origin PROD' x", "protected branch ('PROD')"),
        ("git -c Alias.X='push origin DEV:QA' x", "protected branch ('DEV:QA')"),
        ("git -c alias.x='push --force origin DEV' x", "force-pushes"),
        ("git -c alias.x='!git push origin PROD' x", "protected branch ('PROD')"),
        ("git -c alias.x='push origin' x PROD", "protected branch ('PROD')"),
        ('git -c alias.x="push \'origin PROD" x', "a git alias this guard cannot read"),
        ("git --config-env=alias.x=PUSH x", "read from the environment"),
        ("git --config-env alias.x=PUSH x", "read from the environment"),
        ("git config alias.pp 'push origin DEV'", "defines an alias that pushes (alias.pp)"),
        ("git config --global alias.pp '!git push'", "defines an alias that pushes (alias.pp)"),
        ("git config set alias.pp 'push origin PROD'", "defines an alias that pushes (alias.pp)"),
        ("git config ALIAS.pp 'push origin DEV'", "defines an alias that pushes (ALIAS.pp)"),
        ("git -c alias.x=x x", "nested too deep"),
    ],
)
def test_a_push_hidden_in_a_git_alias_is_refused(command: str, reason: str) -> None:
    """git expands an alias before it runs: the subcommand the guard reads is
    the alias's name, so the alias is read as what it runs."""
    refused = refusal(command)
    assert refused is not None and reason in refused, refused


@pytest.mark.parametrize(
    "command",
    [
        "git -c alias.st=status st",
        "git -c alias.x='push origin DEV' x",
        "git -c user.name=t -c user.email=t@example.invalid commit -m 'push PROD later'",
        "git config alias.st status",
        "git config user.name 'push PROD'",
        "git -c alias.x=status log",
    ],
)
def test_the_control_an_alias_that_does_not_push_runs(command: str) -> None:
    assert refusal(command) is None


# ------------------------------------- routes around a named branch (QA-SEC-73)


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        # An alias from the environment: git reads it before it runs anything.
        (
            "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.p "
            'GIT_CONFIG_VALUE_0="push origin PROD" git p',
            "set through the environment",
        ),
        (
            'env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.p GIT_CONFIG_VALUE_0="push origin PROD" '
            "git p",
            "set through the environment",
        ),
        (
            "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.p "
            'GIT_CONFIG_VALUE_0="push origin PROD"; git p',
            "set through the environment",
        ),
        (
            "GIT_CONFIG_PARAMETERS=\"'alias.p=push origin PROD'\" git p",
            "set through the environment",
        ),
        ("GIT_CONFIG_GLOBAL=/tmp/elsewhere git push origin DEV", "set through the environment"),
        ("GIT_CONFIG_COUNT=1 git p 'unbalanced", "sets git configuration in the environment"),
        # A name git does not ship can only be an alias or an external program.
        ("git p origin DEV", "'p' is not one of git's own commands"),
        ("git PUSH origin PROD", "'PUSH' is not one of git's own commands"),
        # A refspec that matches branches instead of naming one.
        ("git push origin 'refs/heads/*:refs/heads/*'", "matches branches by pattern"),
        ("git push origin 'refs/heads/D*'", "matches branches by pattern"),
        ("git push origin :", "matches branches by pattern"),
        ("git push origin +:", "matches branches by pattern"),
        # A refspec built when the command runs.
        ('git push origin "DEV:$B"', "built at run time"),
        ("git push origin DEV:${TARGET}", "built at run time"),
        # Settings that change what a push sends while its words name DEV.
        (
            "git -c remote.origin.push=refs/heads/DEV:refs/heads/PROD push origin DEV",
            "configuration override (remote.origin.push=refs/heads/DEV:refs/heads/PROD)",
        ),
        ("git -c push.default=matching push origin", "configuration override (push.default"),
        (
            "git --config-env=push.default=PD push origin DEV",
            "configuration override (push.default",
        ),
        (
            "git config remote.origin.push refs/heads/DEV:refs/heads/PROD",
            "sets remote.origin.push",
        ),
        ("git config --global push.default matching", "sets push.default"),
        ("git config set remote.origin.mirror true", "sets remote.origin.mirror"),
        ("git config include.path ../elsewhere.cfg", "sets include.path"),
        (
            "git config includeIf.gitdir:~/x/.path ../elsewhere.cfg",
            "sets includeIf.gitdir:~/x/.path",
        ),
        ("git config remote.origin.push=DEV:PROD", "sets remote.origin.push=DEV:PROD"),
        ("git remote add --mirror=push m https://example.invalid/r.git", "every later push"),
    ],
)
def test_a_push_the_guard_cannot_read_by_name_is_refused(command: str, reason: str) -> None:
    """Each command pushes PROD, or every branch, while the words the guard reads
    name no protected branch: the target comes from git's configuration, a
    pattern, or text the shell builds at run time."""
    refused = refusal(command)
    assert refused is not None and reason in refused, refused


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        (
            '$env:GIT_CONFIG_COUNT=1; $env:GIT_CONFIG_KEY_0="alias.p"; '
            '$env:GIT_CONFIG_VALUE_0="push origin PROD"; git p',
            "set through the environment",
        ),
        ("Set-Item env:GIT_CONFIG_PARAMETERS x; git p", "set through the environment"),
        ("git push origin DEV:PR`OD", "built at run time"),
        ('git push origin ("PROD")', "protected branch ('(PROD'"),
    ],
)
def test_the_same_routes_are_refused_in_powershell(command: str, reason: str) -> None:
    """PowerShell sets the environment with ``$env:``, escapes with a backtick, and
    groups with parentheses: ``PR`OD`` is ``PROD`` and ``("PROD")`` names it."""
    refused = refusal(command, powershell=True)
    assert refused is not None and reason in refused, refused


@pytest.mark.parametrize(
    "command",
    [
        "git push origin DEV",
        "git push -u origin DEV:DEV",
        "git config --get push.default",
        "git config --get-regexp '^remote\\.'",
        "git config --unset remote.origin.push",
        "git config --list",
        "git -c core.quotepath=off status --short",
        "git -c user.name=t -c user.email=t@example.invalid commit -m 'tidy'",
        "git remote -v",
        "git remote add upstream https://example.invalid/r.git",
        "git worktree add --detach ../qa origin/QA",
        "git rev-parse origin/DEV origin/QA HEAD",
        "git log --no-merges --oneline origin/QA..origin/DEV",
        "git commit-tree -p HEAD -m promote 4b825dc642cb6eb9a060e54bf8d69288fbee4904",
        "git commit -F - <<'EOF'\nGIT_CONFIG_COUNT=1 git p would push PROD\nEOF",
        "git --version",
        "git -c alias.st=status st",
    ],
)
def test_the_control_the_commands_this_lifecycle_runs_still_run(command: str) -> None:
    """The /sdlc and promote.py commands, reads of the settings the guard refuses
    to write, and a commit message that only mentions a refused command."""
    assert refusal(command) is None


def test_git_commands_holds_git_s_own_commands_and_no_alias_name() -> None:
    """The list the unknown-subcommand rule reads: every command this repository
    runs is on it, and a typical alias name is not."""
    used = {
        "add",
        "stage",
        "commit",
        "commit-tree",
        "config",
        "push",
        "fetch",
        "remote",
        "worktree",
        "rev-parse",
        "log",
        "status",
        "diff",
        "show",
        "update-ref",
        "ls-tree",
        "merge-base",
        "cat-file",
        "for-each-ref",
        "branch",
        "stash",
    }
    assert used <= guard.GIT_COMMANDS
    assert not {"p", "st", "co", "PUSH", "Push"} & guard.GIT_COMMANDS


def test_main_refuses_an_alias_from_the_environment_with_exit_2(
    capsys: pytest.CaptureFixture[str],
) -> None:
    command = "GIT_CONFIG_PARAMETERS=\"'alias.p=push origin PROD'\" git p"
    assert guard.main(_payload(command)) == 2
    assert "set through the environment" in capsys.readouterr().err
