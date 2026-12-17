"""Claude Code's PreToolUse guard: no push to PROD or QA, no secret or data staged.

Wired in the project's Claude Code settings as a PreToolUse hook on the Bash and
PowerShell tools. Claude Code sends the tool call as JSON on stdin; this exits 2
with a reason on stderr to refuse it, and 0 to let it through.

Why it exists. PROD is held by two gates (promote.yml's unconditional exit and
promote.py refusing every promotion but DEV -> QA), and GitHub branch protection
is off on PROD. Neither gate covers a hand-typed ``git push origin PROD``, which
is the one command an agent could type. QA moves only through
``python scripts/promote.py --from DEV --to QA``, which runs its own checks
(CI green on DEV's head, no divergence, the stripped tree verified) - a direct
push to QA skips all of them. The pre-commit hook refuses a staged .env, but
only at commit time; this refuses the ``git add`` itself, ``--force`` included.

What it refuses:

* ``git push`` naming PROD or QA anywhere in a refspec, in any spelling git
  accepts: ``PROD``, ``+PROD``, ``HEAD:PROD``, ``DEV:refs/heads/PROD``,
  ``:PROD`` (delete), ``origin/QA``, any letter case;
* ``git push --all`` and ``git push --mirror``, which push every branch;
* a force push of any branch (``--force``, ``-f``, ``--force-with-lease``, a
  ``+`` refspec): history on a shared branch is never rewritten;
* a ``git push`` with no refspec, or one naming ``HEAD``, while the checked-out
  branch is PROD or QA, or when the branch cannot be read (fail closed);
* a refspec that matches branches by pattern (``refs/heads/*:refs/heads/*``,
  the bare ``:``) or is built at run time (``$B``, a backtick escape);
* a ``git push`` under a configuration override (``-c remote.origin.push=...``,
  ``-c push.default=matching``), and ``git config`` or ``git remote`` writing
  a setting that changes what a later push sends (``remote.*.push``,
  ``remote.*.mirror``, ``push.default``, ``include.path``, ``--mirror``);
* a subcommand that is not one of git's own (``git p``, ``git PUSH``): git
  looks for an alias only then, and an alias from any source - a config file,
  ``include.path``, ``HOME`` - hides what it runs. An inline ``-c alias.x=...``
  is the exception: the guard reads it as what it runs;
* git configuration set through the environment (``GIT_CONFIG_COUNT``,
  ``GIT_CONFIG_KEY_<n>``, ``GIT_CONFIG_PARAMETERS``, ``$env:GIT_CONFIG_*``);
* ``gh api`` calls that write to the PROD or QA ref;
* ``git add`` of a ``.env`` file at any depth (``.env.example`` is allowed: it
  is tracked and holds no secret) or of anything under a ``data/`` folder
  (``.gitkeep`` placeholders are allowed).

The command is read the way a shell reads it, not grepped: heredoc bodies and
quoted arguments are data, so a commit message that mentions ``git push origin
PROD`` is not a push. ``bash -c "..."`` and ``sh -c`` strings are read again as
commands. When the command cannot be tokenised (unbalanced quotes), a crude scan
of the text decides, and it errs towards refusing.

Limits, stated so nobody relies on more: a script file that pushes, a push
from a program other than git, and a git config file written by other means
(``remote.origin.push`` typed into ``.git/config`` with an editor) are not seen.
It is one layer; branch protection on PROD is the layer that holds against
every route (QA-SEC-71).
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

PROTECTED = frozenset({"PROD", "QA"})

#: git's global options that take a separate value (``git -C dir push``).
_GIT_VALUE_OPTIONS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
)

#: git's own commands (``git --list-cmds=main``, Git 2.49). git looks for an
#: alias only when the subcommand is none of these, so any other name runs an
#: alias or an external program that this guard cannot read. A command a later
#: git adds is refused until it is listed here, and the refusal names it.
GIT_COMMANDS = frozenset(
    """
    add am annotate apply archive backfill bisect blame branch bugreport bundle cat-file
    check-attr check-ignore check-mailmap check-ref-format checkout checkout--worker
    checkout-index cherry cherry-pick citool clean clone column commit commit-graph
    commit-tree config count-objects credential credential-cache credential-cache--daemon
    credential-store credential-wincred daemon describe diagnose diff diff-files diff-index
    diff-tree difftool difftool--helper fast-export fast-import fetch fetch-pack
    filter-branch fmt-merge-msg for-each-ref for-each-repo format-patch fsck fsck-objects
    fsmonitor--daemon gc get-tar-commit-id grep gui gui--askpass gui--askyesno gui.tcl
    hash-object help hook http-backend http-fetch http-push imap-send index-pack init
    init-db instaweb interpret-trailers log ls-files ls-remote ls-tree mailinfo mailsplit
    maintenance merge merge-base merge-file merge-index merge-octopus merge-one-file
    merge-ours merge-recursive merge-recursive-ours merge-recursive-theirs merge-resolve
    merge-subtree merge-tree mergetool mktag mktree multi-pack-index mv name-rev notes p4
    pack-objects pack-redundant pack-refs patch-id pickaxe prune prune-packed pull push
    quiltimport range-diff read-tree rebase receive-pack reflog refs remote remote-ext
    remote-fd remote-ftp remote-ftps remote-http remote-https repack replace replay
    request-pull rerere reset restore rev-list rev-parse revert rm send-email send-pack
    sh-i18n--envsubst shortlog show show-branch show-index show-ref sparse-checkout stage
    stash status stripspace submodule submodule--helper subtree survey svn switch
    symbolic-ref tag unpack-file unpack-objects update update-index update-ref
    update-server-info upload-archive upload-archive--writer upload-pack var verify-commit
    verify-pack verify-tag version web--browse whatchanged worktree write-tree
""".split()
)

#: git configuration set through the environment: ``GIT_CONFIG_COUNT`` with
#: ``GIT_CONFIG_KEY_<n>``/``GIT_CONFIG_VALUE_<n>``, ``GIT_CONFIG_PARAMETERS``,
#: ``GIT_CONFIG_GLOBAL``. Any of them can define an alias or a push mapping.
_ENV_CONFIG = re.compile(r"(?<![A-Za-z0-9_])GIT_CONFIG(?:_[A-Za-z0-9_]+)?(?![A-Za-z0-9_])", re.I)

#: Settings that change what ``git push`` sends without its words saying so.
_PUSH_SHAPING = re.compile(
    r"remote\..+\.(?:push|mirror)|push\.default|include\.path|includeif\..+\.path", re.I
)
#: ``git config`` forms that read or remove a setting rather than write one.
_CONFIG_READS = frozenset(
    {
        "--get",
        "--get-all",
        "--get-regexp",
        "--get-urlmatch",
        "--list",
        "-l",
        "--unset",
        "--unset-all",
        "get",
        "list",
        "unset",
    }
)

#: Words that run the rest of the line as a command (``env X=1 git push``).
_PREFIX_COMMANDS = frozenset(
    {"env", "command", "exec", "nohup", "time", "sudo", "xargs", "builtin", "&"}
)

#: ; && || | & and newlines. ``2>&1``, ``&>`` and ``|&`` are redirections, not separators.
_SEPARATORS = re.compile(r"(?:&&|\|\||\|&|[;\n]|\||(?<![<>])&(?![>\d]))")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
#: PowerShell here-strings: @' ... '@ and @" ... "@, each delimiter on its own line.
_HERESTRING = re.compile(r"@(['\"])[ \t]*\r?\n.*?\r?\n\1@", re.S)
#: $( ... ) and `...` substitutions, innermost first.
_SUBSTITUTION = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")


class RefusalError(Exception):
    """The command must not run; ``str(self)`` says why."""


# --------------------------------------------------------------------- parsing


def strip_heredocs(command: str) -> str:
    """Drop heredoc and here-string bodies: what they feed is data, never a command."""
    command = _HERESTRING.sub("''", command)
    lines = command.split("\n")
    out: list[str] = []
    terminators: list[str] = []
    for line in lines:
        if terminators:
            if line.strip() == terminators[0]:
                terminators.pop(0)
            continue
        out.append(line)
        terminators.extend(m.group(2) for m in _HEREDOC.finditer(line))
    return "\n".join(out)


def split_commands(command: str) -> Iterator[str]:
    """Split on ; && || | & and newlines, outside quotes."""
    current: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            current.append(ch)
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and i + 1 < len(command):
                current.append(command[i + 1])
                i += 1
        elif ch in "'\"":
            quote = ch
            current.append(ch)
        elif ch == "\\" and i + 1 < len(command):
            current.append(command[i : i + 2])
            i += 1
        else:
            match = _SEPARATORS.match(command, i)
            if match:
                yield "".join(current)
                current = []
                i = match.end()
                continue
            current.append(ch)
        i += 1
    yield "".join(current)


def tokens(simple: str, powershell: bool = False) -> list[str] | None:
    """shlex tokens of one simple command, or None when it cannot be tokenised.

    PowerShell's escape character is the backtick, so a backslash there is a
    path separator (``Code\\.env``); in a POSIX shell it escapes, as shlex reads it.
    """
    text = simple.strip().lstrip("({").rstrip(")}").strip()
    if powershell:
        text = text.replace("\\", "/")
    if not text:
        return []
    try:
        return shlex.split(text, posix=True)
    except ValueError:
        return None


def _command_words(argv: list[str]) -> list[str]:
    """argv without leading assignments (``X=1``) and wrapper words (``env``)."""
    i = 0
    while i < len(argv):
        word = argv[i]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word) or word in _PREFIX_COMMANDS:
            i += 1
            continue
        break
    return argv[i:]


def _program(word: str) -> str:
    """``/usr/bin/git``, ``git.exe`` and ``& git`` all name git."""
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


def git_subcommand(argv: list[str]) -> tuple[str, list[str], list[str]] | None:
    """(subcommand, its arguments, git's global options) for a git call."""
    if not argv or _program(argv[0]) != "git":
        return None
    i = 1
    globals_: list[str] = []
    while i < len(argv):
        word = argv[i]
        if word in _GIT_VALUE_OPTIONS:
            globals_ += argv[i : i + 2]
            i += 2
        elif word.startswith("-"):
            globals_.append(word)
            i += 1
        else:
            return word, argv[i + 1 :], globals_
    return None


# --------------------------------------------------------------------- policy


def _inline_alias(git_globals: list[str], name: str) -> str | None:
    """The value of ``-c alias.<name>=<value>`` among git's global options.

    git expands an alias before it runs anything, so
    ``git -c alias.x='push origin PROD' x`` pushes PROD while its subcommand
    reads ``x``. An alias taken from the environment cannot be read at all.
    """
    found = None
    for i, word in enumerate(git_globals):
        value = git_globals[i + 1] if i + 1 < len(git_globals) else ""
        if word.startswith("--config-env"):
            spec = word.partition("=")[2] or value
            if spec.lower().startswith("alias."):
                raise RefusalError("a git alias read from the environment hides what it runs")
        if word == "-c":
            key, _, expansion = value.partition("=")
            if key.lower() == f"alias.{name.lower()}":
                found = expansion
    return found


def check_config(args: list[str]) -> None:
    """A stored alias that pushes, or a stored push mapping, would hide the push
    from every later check."""
    for i, word in enumerate(args):
        if word.lower().startswith("alias.") and re.search(r"\bpush\b", " ".join(args[i:]), re.I):
            raise RefusalError(
                f"git config defines an alias that pushes ({word}): the push would run "
                "under a name this guard does not read"
            )
    if _CONFIG_READS.isdisjoint(args):
        for word in args:
            if _PUSH_SHAPING.fullmatch(word.split("=", 1)[0]):
                raise RefusalError(
                    f"git config sets {word}, which changes what a later git push sends "
                    "while its words name something else"
                )


def check_remote(args: list[str]) -> None:
    """``git remote add --mirror`` makes a plain push to that remote a mirror push."""
    for word in args:
        if word.startswith("--mirror"):
            raise RefusalError(
                f"git remote {word} makes every later push to that remote push every "
                "branch, PROD and QA included"
            )


def _names_protected(ref: str) -> bool:
    """Does one side of a refspec name PROD or QA?"""
    ref = ref.lstrip("+").strip().strip("()[]{}")
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/", "heads/"):
        if ref.lower().startswith(prefix):
            ref = ref[len(prefix) :]
    return ref.upper() in PROTECTED


def _current_branch(cwd: str | None, git_globals: list[str]) -> str | None:
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", *git_globals, "rev-parse", "--abbrev-ref", "HEAD"],  # noqa: S607
            cwd=cwd or None,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _config_overrides(git_globals: list[str]) -> list[str]:
    """git's ``-c`` and ``--config-env`` settings, inline alias definitions
    excepted (the guard has already read those as what they run)."""
    found = []
    for i, word in enumerate(git_globals):
        value = git_globals[i + 1] if i + 1 < len(git_globals) else ""
        if word == "-c" and not value.lower().startswith("alias."):
            found.append(value)
        elif word.startswith("--config-env"):
            found.append(word.partition("=")[2] or value)
    return found


def check_push(args: list[str], git_globals: list[str], cwd: str | None) -> None:
    flags = [a for a in args if a.startswith("-")]
    for flag in flags:
        if flag in ("--all", "--mirror") or flag.startswith(("--all=", "--mirror=")):
            raise RefusalError(
                f"git push {flag} pushes every branch, PROD and QA included. "
                "Push DEV by name: git push origin DEV"
            )
    positional = [a for a in args if not a.startswith("-")]
    for word in positional:
        if "$" in word or "`" in word:
            raise RefusalError(
                f"git push {word!r} is built at run time, so what it names cannot be "
                "read. Name the branch: git push origin DEV"
            )
        if "*" in word or word.lstrip("+") == ":":
            raise RefusalError(
                f"git push {word!r} matches branches by pattern, PROD and QA included. "
                "Push DEV by name: git push origin DEV"
            )
        if any(_names_protected(side) for side in word.split(":")):
            raise RefusalError(
                f"git push names a protected branch ({word!r}). PROD moves only with the "
                "owner's explicit permission; QA moves only through "
                "`python scripts/promote.py --from DEV --to QA`"
            )
    overrides = _config_overrides(git_globals)
    if overrides:
        raise RefusalError(
            f"git push under a configuration override ({overrides[0]}): a setting such "
            "as remote.origin.push or push.default changes what it sends. Push DEV by "
            "name, with no -c: git push origin DEV"
        )
    forced = [
        a
        for a in flags
        if a.startswith(("--force", "--force-with-lease", "--force-if-includes"))
        or (not a.startswith("--") and "f" in a[1:])
    ] + [a for a in positional if a.startswith("+")]
    if forced:
        raise RefusalError(
            f"git push {forced[0]} force-pushes: history on a shared branch is never "
            "rewritten. Add a commit instead"
        )
    # The first positional is the remote. A refspec with no colon pushes a local
    # branch to the same name, so HEAD alone means "the checked-out branch".
    refspecs = positional[1:]
    if not refspecs or any(r.lstrip("+").upper() in ("HEAD", "@") for r in refspecs):
        branch = _current_branch(cwd, git_globals)
        if branch is None:
            raise RefusalError(
                "git push without an explicit branch, and the checked-out branch could "
                "not be read - refusing rather than guessing. Name it: git push origin DEV"
            )
        if branch.upper() in PROTECTED:
            raise RefusalError(
                f"git push from the checked-out branch {branch!r} would push a protected "
                "branch. Switch to DEV, or promote with scripts/promote.py"
            )


def _is_env_file(name: str) -> bool:
    base = name.rsplit("/", 1)[-1].lower()
    if base == ".env.example":
        return False
    return base == ".env" or base.startswith(".env.") or base.endswith(".env")


def check_add(args: list[str]) -> None:
    for word in args:
        if word.startswith("-"):
            continue
        path = word.replace("\\", "/").strip()
        while path.startswith("./"):
            path = path[2:]
        if _is_env_file(path):
            raise RefusalError(
                f"git add of {word!r}: .env files hold secrets and never enter git "
                "(only .env.example is tracked)"
            )
        segments = [s for s in path.split("/") if s]
        if "data" in (s.lower() for s in segments) and segments[-1] != ".gitkeep":
            raise RefusalError(
                f"git add of {word!r}: nothing under data/ is committed - market data "
                "and trade records stay on the machine"
            )


def check_gh(argv: list[str]) -> None:
    if len(argv) < 2 or argv[1] != "api":
        return
    joined = " ".join(argv[2:])
    method = "GET"
    for i, word in enumerate(argv):
        if word in ("-X", "--method") and i + 1 < len(argv):
            method = argv[i + 1].upper()
        elif word.startswith("--method="):
            method = word.split("=", 1)[1].upper()
    writes = method != "GET" or re.search(r"(^|\s)(-f|-F|--field|--raw-field|--input)\b", joined)
    if writes and re.search(r"git/refs/heads/(PROD|QA)\b", joined, re.I):
        raise RefusalError("gh api would write the PROD or QA ref directly")


def check_argv(argv: list[str], cwd: str | None, depth: int = 0) -> None:
    for word in argv:
        if _ENV_CONFIG.search(word):
            raise RefusalError(
                f"{word!r}: git configuration set through the environment can define an "
                "alias or a push mapping that no command shows. If this is only text, "
                "put it in a file or a heredoc"
            )
    words = _command_words(argv)
    if not words:
        return
    program = _program(words[0])
    if program in ("bash", "sh", "zsh", "pwsh", "powershell") and depth < 3:
        for i, word in enumerate(words[1:], start=1):
            if word in ("-c", "-Command", "-command") and i + 1 < len(words):
                check_command(
                    words[i + 1], cwd, depth + 1, powershell=program in ("pwsh", "powershell")
                )
        return
    if program == "gh":
        check_gh(words)
        return
    sub = git_subcommand(words)
    if sub is None:
        return
    name, args, git_globals = sub
    alias = _inline_alias(git_globals, name)
    if alias is not None:
        if depth >= 3:
            raise RefusalError("git aliases nested too deep to read")
        if alias.startswith("!"):
            check_command(" ".join([alias[1:], *map(shlex.quote, args)]), cwd, depth + 1)
            return
        try:
            expanded = shlex.split(alias)
        except ValueError:
            raise RefusalError("a git alias this guard cannot read") from None
        check_argv([words[0], *git_globals, *expanded, *args], cwd, depth + 1)
        return
    if name not in GIT_COMMANDS:
        raise RefusalError(
            f"git {name!r} is not one of git's own commands, so git would run an alias "
            "or an external program by that name, and neither shows what it runs. Use "
            "the git command it stands for (a command a newer git added goes in "
            "GIT_COMMANDS)"
        )
    if name == "config":
        check_config(args)
    elif name == "remote":
        check_remote(args)
    elif name == "push":
        check_push(args, git_globals, cwd)
    elif name in ("add", "stage"):
        check_add(args)


def _crude(simple: str) -> None:
    """For text shlex cannot read: refuse anything that looks like the danger."""
    if _ENV_CONFIG.search(simple):
        raise RefusalError("an unparseable command that sets git configuration in the environment")
    if re.search(r"\bgit\b.*\bpush\b.*(\b(PROD|QA)\b|--all\b|--mirror\b)", simple, re.I):
        raise RefusalError("an unparseable command that looks like a push to PROD or QA")
    if re.search(
        r"\bgit\b.*\b(add|stage)\b.*(\.env\b(?!\.example)|(^|[\s/\\])data[/\\])", simple, re.I
    ):
        raise RefusalError("an unparseable command that looks like staging a .env file or data/")


def check_command(
    command: str, cwd: str | None = None, depth: int = 0, powershell: bool = False
) -> None:
    """Raise RefusalError if ``command`` would push PROD or QA or stage a secret."""
    text = strip_heredocs(command)
    if depth < 3:
        for match in _SUBSTITUTION.finditer(text):
            inner = match.group(1) or match.group(2) or ""
            check_command(inner, cwd, depth + 1, powershell)
    for simple in split_commands(text):
        argv = tokens(simple, powershell)
        if argv is None:
            _crude(simple)
            continue
        check_argv(argv, cwd, depth)


# ------------------------------------------------------------------- wiring

#: What the project's Claude Code settings must carry for this guard to run.
HOOK_SCRIPT = "scripts/hooks/claude_guard.py"
#: Where those settings live, from the repository root. The pre-commit hook
#: checks this file; QA does not carry it, so nothing under Code/ reads it.
SETTINGS_FILE = ".claude/settings.json"
HOOKED_TOOLS = ("Bash", "PowerShell")
#: The permission layer beside the hook: deny rules hold in every permission
#: mode, the hook catches the spellings a pattern cannot.
REQUIRED_DENY = tuple(
    f"{tool}({rule})"
    for tool in HOOKED_TOOLS
    for rule in (
        "git push *PROD*",
        "git push *QA*",
        "git push *--all*",
        "git push *--mirror*",
        "git push *--force*",
        "git add *.env",
        "git add *.env *",
    )
)


def check_settings(text: str) -> list[str]:
    """What is wrong with a Claude Code settings document; [] when it wires this guard.

    A settings file that is not valid JSON is ignored whole by Claude Code, so a
    stray comma would switch the guard off without a word - hence the check.
    """
    try:
        settings = json.loads(text)
    except ValueError as exc:
        return [f"not valid JSON ({exc}) - Claude Code would ignore every setting in it"]
    if not isinstance(settings, dict):
        return ["the settings document is not a JSON object"]
    problems: list[str] = []
    entries = settings.get("hooks", {}).get("PreToolUse", [])
    for tool in HOOKED_TOOLS:
        wired = any(
            tool in str(entry.get("matcher", "")).split("|")
            and any(
                hook.get("type") == "command"
                and HOOK_SCRIPT in str(hook.get("command", ""))
                and hook.get("onFailure") == "block"
                for hook in entry.get("hooks", [])
            )
            for entry in entries
            if isinstance(entry, dict)
        )
        if not wired:
            problems.append(
                f"no PreToolUse hook on {tool} runs {HOOK_SCRIPT} with onFailure 'block'"
            )
    deny = settings.get("permissions", {}).get("deny", [])
    problems += [f"permissions.deny lacks {rule!r}" for rule in REQUIRED_DENY if rule not in deny]
    return problems


def commands_in(payload: dict[str, object]) -> Iterable[str]:
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        command = tool_input.get("command")
        if isinstance(command, str):
            yield command


def main(stdin: str) -> int:
    try:
        payload = json.loads(stdin)
    except ValueError:
        # Not the JSON Claude Code sends. Judge the raw text, crudely.
        try:
            _crude(stdin)
        except RefusalError as refusal:
            print(f"claude_guard: refused - {refusal}", file=sys.stderr)
            return 2
        return 0
    if not isinstance(payload, dict):
        return 0
    raw_cwd = payload.get("cwd")
    cwd = raw_cwd if isinstance(raw_cwd, str) else None
    powershell = payload.get("tool_name") == "PowerShell"
    for command in commands_in(payload):
        try:
            try:
                check_command(command, cwd, powershell=powershell)
            except RefusalError:
                raise
            except Exception:  # a defect in this file must not wave a push through
                _crude(command)
        except RefusalError as refusal:
            print(f"claude_guard: refused - {refusal}", file=sys.stderr)
            return 2
    return 0


def default_settings_path() -> str:
    """SETTINGS_FILE in the repository this script sits in (scripts/hooks/)."""
    return str(Path(__file__).resolve().parents[2] / SETTINGS_FILE)


def check_settings_file(path: str) -> int:
    """``--check-settings [PATH]``: the pre-commit hook's entry point."""
    try:
        with open(path, encoding="utf-8") as handle:
            problems = check_settings(handle.read())
    except OSError as exc:
        problems = [f"cannot read {path}: {exc}"]
    for problem in problems:
        print(f"claude_guard: {path}: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--check-settings"] and len(sys.argv) <= 3:
        sys.exit(
            check_settings_file(sys.argv[2] if len(sys.argv) == 3 else default_settings_path())
        )
    sys.exit(main(sys.stdin.read()))
