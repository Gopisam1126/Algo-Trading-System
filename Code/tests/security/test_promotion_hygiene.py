"""What each branch is allowed to carry, asserted rather than remembered.

`scripts/promote.py` strips `Documents/` from the tree it pushes to QA: design
specs, the backlog, the tracker workbook and the architecture diagrams are
written and read on DEV, and QA exists to verify the deployable system.

That creates a failure mode which is easy to introduce and unpleasant to
diagnose. A test or workflow step that reads a stripped path passes on DEV, and
then fails on QA only — after promotion, on a branch nobody is actively editing,
with an error that points at a missing file rather than at the promotion rule
that removed it.

So the rule is checked here, on DEV, where it is cheap: **nothing that runs on
QA may read a path the QA promotion strips.**

These are deliberately crude text scans. A more precise check would need to
resolve every path expression in the repository, and the crude version fails in
the safe direction — it flags a mention that turns out to be harmless, rather
than missing one that is not.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
CODE = REPO / "Code"


def _excluded_for(branch: str) -> tuple[str, ...]:
    """Read the exclusion list from the promotion script itself.

    Imported rather than restated, so the test cannot drift away from the rule
    it is checking — a copy would eventually disagree with the original and
    assert nothing useful.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("promote_tool", REPO / "scripts" / "promote.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.EXCLUDED.get(branch, ()))


class TestNothingRunningOnQaReadsAStrippedPath:
    def test_the_exclusion_list_is_what_we_expect(self) -> None:
        """Pins the rule so widening it is a deliberate edit that shows up in a
        diff, not a quiet change of behaviour."""
        assert _excluded_for("QA") == ("Documents", "scripts/tracker", ".claude")

    @pytest.mark.parametrize("subdir", ["src", "tests", "scripts", "migrations"])
    def test_no_python_under_code_reads_an_excluded_path(self, subdir: str) -> None:
        excluded = _excluded_for("QA")
        offenders: list[str] = []
        root = CODE / subdir
        if not root.exists():
            pytest.skip(f"{subdir} not present")

        for path in root.rglob("*.py"):
            if "__pycache__" in path.parts or path.name == Path(__file__).name:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            for name in excluded:
                # A path expression, not prose: quoted, or joined, or a literal
                # segment with a separator. Prose mentions in a docstring are
                # fine and must not fail this.
                pattern = rf'["\'/\\]{re.escape(name)}[/"\'\\]'
                if re.search(pattern, text):
                    offenders.append(f"{path.relative_to(REPO)} -> {name}")
        assert not offenders, (
            "these read a path that QA promotion strips, so they pass on DEV "
            "and fail on QA:\n  " + "\n  ".join(offenders)
        )

    def test_no_ci_step_reads_an_excluded_path(self) -> None:
        """The CI workflow runs on QA, so a step reading a stripped path breaks
        the branch it was promoted to."""
        excluded = _excluded_for("QA")
        workflow = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        offenders = []
        for line in workflow.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue  # a comment cannot read a file
            for name in excluded:
                if f"{name}/" in stripped:
                    offenders.append(stripped[:100])
        assert not offenders, "ci.yml runs on QA and references a stripped path:\n  " + "\n  ".join(
            offenders
        )

    def test_the_makefile_targets_ci_runs_do_not_need_it(self) -> None:
        makefile = (CODE / "Makefile").read_text(encoding="utf-8")
        excluded = _excluded_for("QA")
        offenders = [
            line.strip()
            for line in makefile.splitlines()
            if not line.strip().startswith("#") and any(f"{name}/" in line for name in excluded)
        ]
        assert not offenders, f"Makefile references a stripped path: {offenders}"


class TestThePromotionRuleIsSafe:
    def test_promote_never_force_pushes(self) -> None:
        """A force push on a promotion branch discards whatever was there. The
        script's whole safety argument rests on this."""
        source = (REPO / "scripts" / "promote.py").read_text(encoding="utf-8")
        for forbidden in ("--force", "-f ", "+refs/"):
            assert forbidden not in source, f"promote.py contains {forbidden!r}"

    def test_promote_verifies_the_result(self) -> None:
        """Pushing and assuming it landed is how a promotion silently does
        nothing."""
        source = (REPO / "scripts" / "promote.py").read_text(encoding="utf-8")
        assert "TREE MISMATCH" in source
        assert "PUSH DID NOT LAND" in source

    def test_promote_refuses_on_divergence(self) -> None:
        source = (REPO / "scripts" / "promote.py").read_text(encoding="utf-8")
        assert "REFUSING" in source
        assert "--no-merges" in source, (
            "the divergence check must exclude merge commits, or every "
            "promotion looks like divergence"
        )


def _promote_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("promote_tool_b", REPO / "scripts" / "promote.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestTheScriptCannotPromoteToProd:
    """The /sdlc skill's first rule is "never push to PROD", and it cited
    promote.yml's exit 1 as the gate - a workflow this script never touches.
    `--from DEV --to PROD` would have pushed DEV's whole tree to PROD,
    skipping QA. Now refused, before any git command runs."""

    @pytest.mark.parametrize(
        ("source", "target"),
        [("DEV", "PROD"), ("QA", "PROD"), ("DEV", "prod"), ("DEV", "main"), ("QA", "QA")],
    )
    def test_every_promotion_but_dev_to_qa_is_refused(self, source, target) -> None:
        assert _promote_module().refusal(source, target) is not None

    def test_dev_to_qa_is_allowed(self) -> None:
        """The control: a refusal that refused everything passes the test above."""
        assert _promote_module().refusal("DEV", "QA") is None

    def test_each_layer_holds_on_its_own(self) -> None:
        """Two independent layers refuse PROD - an explicit PROD refusal, and
        an allowlist that never names PROD. Either alone suffices, so a test
        of the outcome cannot see one of them break; each is pinned here."""
        module = _promote_module()
        assert module.ALLOWED == frozenset({("DEV", "QA")})
        for source in ("DEV", "QA"):
            assert "never promotes to PROD" in module.refusal(source, "PROD")

    def test_prod_is_refused_before_git_is_touched(self, monkeypatch) -> None:
        module = _promote_module()

        def tripwire(*_args, **_kwargs):
            raise AssertionError("git was called for a PROD promotion")

        monkeypatch.setattr(module, "git", tripwire)
        assert module.main(["--from", "DEV", "--to", "PROD"]) == 1


class TestOnlyACommitCiPassedIsPromoted:
    """The script's docstring named "promoting a commit CI never saw" as a
    failure it prevents, and nothing in it asked CI. ``ci_verdict`` is the
    decision; ``main`` refuses on any verdict, and on any failure to ask."""

    SHA = "a" * 40

    def _run(
        self, conclusion, *, status="completed", name="CI", sha=None, at="2026-10-28T05:00:00Z"
    ):
        return {
            "head_sha": sha or self.SHA,
            "name": name,
            "status": status,
            "conclusion": conclusion,
            "created_at": at,
        }

    def test_a_green_run_is_a_pass(self) -> None:
        assert _promote_module().ci_verdict([self._run("success")], self.SHA) is None

    @pytest.mark.parametrize(
        "runs",
        [
            [],
            [{"head_sha": "b" * 40, "name": "CI", "status": "completed", "conclusion": "success"}],
            [
                {
                    "head_sha": "a" * 40,
                    "name": "Promote",
                    "status": "completed",
                    "conclusion": "success",
                }
            ],
        ],
        ids=["no-run", "another-commit", "another-workflow"],
    )
    def test_no_ci_run_for_this_commit_is_a_refusal(self, runs) -> None:
        assert "has not seen" in _promote_module().ci_verdict(runs, self.SHA)

    def test_a_red_or_unfinished_run_is_a_refusal(self) -> None:
        module = _promote_module()
        assert "failure" in module.ci_verdict([self._run("failure")], self.SHA)
        assert "in_progress" in module.ci_verdict([self._run(None, status="in_progress")], self.SHA)

    def test_the_latest_run_decides(self) -> None:
        """A re-run that passed after a failure is a pass; a failure after a
        pass is not."""
        module = _promote_module()
        fail_then_pass = [
            self._run("failure", at="2026-10-28T05:00:00Z"),
            self._run("success", at="2026-10-28T06:00:00Z"),
        ]
        pass_then_fail = [
            self._run("success", at="2026-10-28T05:00:00Z"),
            self._run("failure", at="2026-10-28T06:00:00Z"),
        ]
        assert module.ci_verdict(fail_then_pass, self.SHA) is None
        assert module.ci_verdict(pass_then_fail, self.SHA) is not None

    def _level_repo(self, module, monkeypatch) -> None:
        """A healthy, undiverged DEV/QA pair whose QA tree is already right.

        Everything except the CI check would let ``main`` finish with 0, so a
        refusal can ONLY come from the check under test. The first version of
        these tests answered every git call with a hash - which the divergence
        check reads as "QA has commits DEV lacks" - so they passed with the CI
        check deleted outright (mutations P4, P5). Passing for the wrong
        reason is a test defect; this fixture removes the wrong reason.
        """

        def fake_git(*args, **_kwargs):
            if args[0] == "log":
                return ""  # no divergence
            if args[0] == "rev-list":
                return "0"
            return self.SHA

        monkeypatch.setattr(module, "git", fake_git)
        monkeypatch.setattr(module, "filtered_tree", lambda *a, **k: self.SHA)

    def test_an_unanswerable_question_refuses(self, monkeypatch, capsys) -> None:
        """GitHub down or rate-limited is "unknown", and unknown is not green."""
        module = _promote_module()
        self._level_repo(module, monkeypatch)

        def unreachable(*_args, **_kwargs):
            raise OSError("network unreachable")

        monkeypatch.setattr(module, "fetch_runs", unreachable)
        assert module.main(["--from", "DEV", "--to", "QA"]) == 1
        assert "could not ask GitHub whether CI passed" in capsys.readouterr().out

    def test_a_red_commit_is_refused_by_main(self, monkeypatch, capsys) -> None:
        module = _promote_module()
        self._level_repo(module, monkeypatch)
        monkeypatch.setattr(module, "fetch_runs", lambda *a, **k: [self._run("failure")])
        assert module.main(["--from", "DEV", "--to", "QA"]) == 1
        assert "concluded 'failure'" in capsys.readouterr().out

    def test_a_green_commit_proceeds_past_the_check(self, monkeypatch) -> None:
        """The control on the two above: with CI green and the target already
        carrying the right tree, main reaches its "nothing to do" exit."""
        module = _promote_module()
        self._level_repo(module, monkeypatch)
        monkeypatch.setattr(module, "fetch_runs", lambda *a, **k: [self._run("success")])
        assert module.main(["--from", "DEV", "--to", "QA"]) == 0


class FakeRepo:
    """A DEV/QA pair behind a fake ``git``, holding only what main asks of it.

    Every check main makes reads THIS state, so a test can make exactly one of
    them refuse and know the refusal came from that check (audit ENG-044: the
    tests above prove the rule by searching promote.py's source for strings,
    and one of those strings, "REFUSING", also occurs in unrelated code).
    """

    DEV, QA, TREE, OTHER, MADE = "d" * 40, "q" * 40, "t" * 40, "o" * 40, "c" * 40

    def __init__(self) -> None:
        self.diverged = ""  # a non-merge commit only QA has
        self.lands = True  # whether the push moves origin/QA
        self.tree_after = self.TREE  # QA's tree once the push lands
        self.pushes: list[tuple[str, ...]] = []
        self.commits: list[tuple[str, ...]] = []
        self.qa = self.QA

    def git(self, *args: str, check: bool = True) -> str:
        cmd = args[0]
        if cmd == "fetch":
            return ""
        if cmd == "log":
            return self.diverged
        if cmd == "rev-list":
            return "1"
        if cmd == "push":
            self.pushes.append(args)
            if self.lands:
                self.qa = self.MADE
            return ""
        if cmd == "commit-tree":
            self.commits.append(args)
            return self.MADE
        if cmd == "ls-tree":
            return ""
        if cmd == "rev-parse":
            ref = args[1]
            if ref == "origin/DEV":
                return self.DEV
            if ref == "origin/QA":
                return self.qa
            if ref == "origin/QA^{tree}":
                return self.tree_after if self.qa == self.MADE else self.OTHER
        raise AssertionError(f"unexpected git call: {args}")

    def install(self, module, monkeypatch) -> None:
        monkeypatch.setattr(module, "git", self.git)
        monkeypatch.setattr(module, "filtered_tree", lambda *a, **k: self.TREE)
        green = {
            "head_sha": self.DEV,
            "name": "CI",
            "status": "completed",
            "conclusion": "success",
            "created_at": "2026-11-18T05:00:00Z",
        }
        monkeypatch.setattr(module, "fetch_runs", lambda *a, **k: [green])


class TestThePromotionBehaves:
    """Behaviour, not source text: with a fake git, each refusal is the only
    thing that CAN refuse, and the control promotes."""

    def test_a_target_with_commits_the_source_lacks_is_refused_and_never_pushed(
        self, monkeypatch, capsys
    ) -> None:
        module, repo = _promote_module(), FakeRepo()
        repo.diverged = "abc1234 a hotfix made on QA"
        repo.install(module, monkeypatch)
        assert module.main(["--from", "DEV", "--to", "QA"]) == 1
        assert "the target has commits the source does not" in capsys.readouterr().out
        assert repo.pushes == [], "a diverged target must never be pushed to"

    def test_a_push_that_did_not_land_is_a_failure(self, monkeypatch, capsys) -> None:
        module, repo = _promote_module(), FakeRepo()
        repo.lands = False
        repo.install(module, monkeypatch)
        assert module.main(["--from", "DEV", "--to", "QA"]) == 1
        assert "PUSH DID NOT LAND" in capsys.readouterr().out

    def test_a_tree_that_is_not_the_filtered_source_is_a_failure(self, monkeypatch, capsys) -> None:
        module, repo = _promote_module(), FakeRepo()
        repo.tree_after = "x" * 40
        repo.install(module, monkeypatch)
        assert module.main(["--from", "DEV", "--to", "QA"]) == 1
        assert "TREE MISMATCH" in capsys.readouterr().out

    def test_the_control_a_clean_promotion_pushes_once_and_never_forces(self, monkeypatch) -> None:
        module, repo = _promote_module(), FakeRepo()
        repo.install(module, monkeypatch)
        assert module.main(["--from", "DEV", "--to", "QA"]) == 0
        [push] = repo.pushes
        refspec = push[-1]
        assert refspec == f"{FakeRepo.MADE}:refs/heads/QA"
        assert not refspec.startswith("+"), "a leading + is a force push"
        assert not any(a in ("--force", "-f", "--force-with-lease") for a in push), push

    def test_the_promotion_commit_carries_no_co_author_trailer(self, monkeypatch) -> None:
        """The owner stopped Co-Authored-By trailers on 17 Dec 2026 for every new
        commit, this script's included (earlier history keeps its own)."""
        module, repo = _promote_module(), FakeRepo()
        repo.install(module, monkeypatch)
        assert module.main(["--from", "DEV", "--to", "QA"]) == 0
        [commit] = repo.commits
        message = commit[commit.index("-m") + 1]
        assert message.startswith("Promote DEV to QA")
        assert "minus Documents" in message, "the control: this is the real message"
        assert "co-authored-by" not in message.lower()
        assert not message.endswith("\n")


class TestTheStripDoesNotDependOnWhereItIsStarted:
    """QA-E04-17 (1 Dec 2026). Git reads a pathspec relative to the current
    directory, so a promotion started from ``Code/`` stripped nothing - ``git rm
    --cached --ignore-unmatch Documents`` matched no ``Code/Documents`` - and
    both "absent" checks (``ls-tree <tree> Documents``) looked there too and
    passed. A real run would have pushed Documents, scripts/tracker and .claude
    onto QA and reported success. Every git command now runs at ``ROOT``.

    These run the REAL git and the real ``filtered_tree`` on a throwaway
    repository - the fakes above replace exactly the code that was wrong. No
    commit is made: ``read-tree`` takes a tree, so no identity, signing or hook
    of the host's is involved."""

    FILES = (
        "Documents/spec.md",
        "scripts/tracker/build.py",
        ".claude/skills/sdlc/SKILL.md",
        "Code/src/app.py",
        "scripts/promote.py",
    )

    def _tree(self, tmp_path: Path) -> tuple[Path, str]:
        import subprocess

        root = tmp_path / "repo"
        for rel in self.FILES:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{rel}\n", encoding="utf-8")
        git = ["git", "-C", str(root)]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "-A"], check=True)
        tree = subprocess.run(
            [*git, "write-tree"], check=True, capture_output=True, text=True
        ).stdout.strip()
        return root, tree

    def test_from_a_subdirectory_it_strips_exactly_what_it_strips_from_the_top(
        self, tmp_path, monkeypatch
    ) -> None:
        module = _promote_module()
        root, tree = self._tree(tmp_path)
        monkeypatch.setattr(module, "ROOT", root)
        excluded = module.EXCLUDED["QA"]

        monkeypatch.chdir(root / "Code")
        from_code = module.filtered_tree(tree, excluded)
        monkeypatch.chdir(root)
        from_top = module.filtered_tree(tree, excluded)

        assert from_code == from_top
        kept = module.git("ls-tree", "-r", "--name-only", from_code).splitlines()
        assert sorted(kept) == ["Code/src/app.py", "scripts/promote.py"]

    def test_the_absent_check_reads_the_top_of_the_tree(self, tmp_path, monkeypatch) -> None:
        module = _promote_module()
        root, tree = self._tree(tmp_path)
        monkeypatch.setattr(module, "ROOT", root)
        monkeypatch.chdir(root / "Code")
        stripped = module.filtered_tree(tree, module.EXCLUDED["QA"])
        for path in module.EXCLUDED["QA"]:
            # The control: on the whole tree the check must SEE each path, or
            # "absent" below proves nothing - which is how it passed before.
            assert module.git("ls-tree", "--name-only", tree, path, check=False) == path
            assert module.git("ls-tree", "--name-only", stripped, path, check=False) == ""
