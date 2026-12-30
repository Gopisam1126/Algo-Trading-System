"""Every service command either runs its service or refuses, named (E23-S08).

Audit ARC-001 / ENG-015 (10 Nov 2026): docker-compose and the image ran
``python -m algotrader.<pkg>`` against packages with no ``__main__`` - and one
module that did not exist - while DEPLOYMENT.md presented ``make up`` as a
working stack, and the image HEALTHCHECK only imported the package, so nothing
could tell. Until E23-S08 this file held ``PENDING``: the commands that could
not start.

Now every command starts, and is one of two kinds:

* ``COMPOSED`` - a composition root that builds its service from config;
* ``NOT_BUILT`` - a refusal that names the story building it and exits
  ``EXIT_NOT_BUILT`` (``common/entrypoint.py``), run here as a process.

A command that moves from one to the other fails here, so the documents that
list them (DEPLOYMENT.md §6, Code/README.md, MASTER_REFERENCE.md §2) change in
the same commit; a new command must be classified before it is accepted.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from algotrader.common.entrypoint import EXIT_NOT_BUILT, EXIT_REFUSED

CODE = Path(__file__).resolve().parents[2]
COMPOSE = CODE / "ops" / "docker-compose.yml"
DOCKERFILE = CODE / "ops" / "Dockerfile"

#: ``python -m`` targets that build and run their service.
COMPOSED: dict[str, str] = {
    "algotrader.api": "api-server",
    "algotrader.execution": "execution-svc",
    "algotrader.notifier": "notifier",
}

#: ``python -m`` targets that refuse: the service each names, and its story.
NOT_BUILT: dict[str, tuple[str, str]] = {
    "algotrader.orchestrator": ("orchestrator", "E23-S09"),  # also the image CMD
    "algotrader.ingest": ("market-ingest", "E23-S10"),
    "algotrader.signals": ("signal-engine", "E23-S10"),
    "algotrader.macro": ("macro-svc", "E09-S07"),
    "algotrader.premarket": ("premarket-job", "E11-S04"),
    "algotrader.strategy.service": ("strategy-svc", "E12-S05"),
}


def service_commands() -> dict[str, str]:
    """``python -m`` target -> where it is named (compose service or the image CMD)."""
    found: dict[str, str] = {}
    service = ""
    for line in COMPOSE.read_text(encoding="utf-8").splitlines():
        if m := re.match(r"^  ([a-z][a-z0-9-]+):\s*$", line):
            service = m.group(1)
        if m := re.match(r"^\s+command:\s*python -m (\S+)\s*$", line):
            found[m.group(1)] = f"compose {service}"
    cmd = re.search(
        r'^CMD \["python", "-m", "([^"]+)"\]', DOCKERFILE.read_text(encoding="utf-8"), re.M
    )
    assert cmd, "the image CMD is not `python -m <module>` - update this parser"
    found.setdefault(cmd.group(1), "image CMD")
    return found


def can_start(module: str) -> bool:
    """Would ``python -m module`` run something, rather than fail or import and exit?"""
    try:
        spec = importlib.util.find_spec(module)
    except ModuleNotFoundError:  # a parent package is missing
        return False
    if spec is None:
        return False
    if spec.submodule_search_locations is not None:  # a package: needs __main__
        return importlib.util.find_spec(f"{module}.__main__") is not None
    origin = Path(str(spec.origin))
    return bool(
        re.search(r"""__name__\s*==\s*["']__main__["']""", origin.read_text(encoding="utf-8"))
    )


def test_the_parser_finds_every_service_command() -> None:
    """Control: an empty parse would make every other test here vacuous."""
    commands = service_commands()
    services = re.findall(r"^\s+command:\s*python -m ", COMPOSE.read_text(encoding="utf-8"), re.M)
    assert len(services) == 9
    assert "algotrader.orchestrator" in commands


def test_every_command_is_classified_exactly_once() -> None:
    assert not set(COMPOSED) & set(NOT_BUILT)
    assert set(COMPOSED) | set(NOT_BUILT) == set(service_commands())


@pytest.mark.parametrize("module", sorted(service_commands()))
def test_every_command_starts(module: str) -> None:
    assert can_start(module), f"{service_commands()[module]} runs `python -m {module}`"


def _run(module: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", module],
        cwd=CODE,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize("module", sorted(NOT_BUILT))
def test_a_command_not_built_refuses_naming_its_service_and_story(module: str) -> None:
    """As a process, as compose runs it - not ``main()`` in this one, whose
    conftest has already configured what a command must configure (SIT-011)."""
    service, story = NOT_BUILT[module]
    assert service_commands()[module] in (f"compose {service}", "image CMD")
    done = _run(module, dict(os.environ))
    assert done.returncode == EXIT_NOT_BUILT, done.stdout + done.stderr
    lines = [line for line in (done.stdout + done.stderr).splitlines() if line.strip()]
    assert len(lines) == 1, lines
    assert lines[0].startswith(f"{service} is not built: ") and story in lines[0]


def test_the_composed_command_refuses_without_its_database() -> None:
    """The execution root, as a process with no DATABASE_URL: refused with a
    reason - not a traceback, not exit 0, not exit 1."""
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "POSTGRES_PASSWORD")}
    done = _run("algotrader.execution", env)
    assert done.returncode == EXIT_REFUSED, done.stdout + done.stderr
    assert "execution-svc refused to start: set DATABASE_URL" in done.stdout + done.stderr
    assert "Traceback" not in done.stdout + done.stderr


def test_the_composed_command_refuses_a_missing_config() -> None:
    done = _run("algotrader.execution", {**os.environ, "ALGOTRADER_CONFIG": "no/such.yaml"})
    assert done.returncode == EXIT_REFUSED
    assert "the configuration is refused: config file not found" in done.stdout + done.stderr


def test_the_notifier_refuses_without_its_token_and_its_recipient() -> None:
    """Both at once, so that setting it up takes one restart and not two (E19-S01)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("TELEGRAM_")}
    done = _run("algotrader.notifier", env)
    said = done.stdout + done.stderr
    assert done.returncode == EXIT_REFUSED, said
    assert "notifier refused to start: TELEGRAM_BOT_TOKEN is not set" in said
    assert "TELEGRAM_CHAT_ID is not set" in said and "Traceback" not in said


def test_a_service_not_built_is_not_restarted_and_a_built_one_is() -> None:
    """E23-S08's first local run: under ``restart: unless-stopped`` the eight
    refusals restarted every few seconds - a refusal is permanent until the
    service is built - and ``docker compose ps`` read "Restarting (69)" or,
    mid-restart, exit 0. A service that becomes built must get its restarts
    back in the same change; this fails until it does. The value is the STRING
    "no": unquoted, YAML reads it as false."""
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    for service, _story in NOT_BUILT.values():
        assert services[service].get("restart") == "no", service
    for service in COMPOSED.values():
        assert services[service].get("restart") == "unless-stopped", service


def test_prometheus_has_its_configuration() -> None:
    """It mounted ``ops/prometheus``, an empty directory git does not keep, and
    exited at start for want of ``prometheus.yml`` (E23-S08's local run)."""
    services = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]
    mounts = [v.split(":")[0] for v in services["prometheus"]["volumes"]]
    assert "./prometheus" in mounts
    config = yaml.safe_load((COMPOSE.parent / "prometheus" / "prometheus.yml").read_text("utf-8"))
    assert config["scrape_configs"], "control: a scrape list, even if only itself"


def test_the_probe_tells_an_entrypoint_from_a_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control for ``can_start``: a probe that always said False would pass every
    pending test above."""
    for name, files in {
        "runs_pkg": {"__init__.py": "", "__main__.py": "print('up')\n"},
        "bare_pkg": {"__init__.py": '"""placeholder."""\n'},
    }.items():
        (tmp_path / name).mkdir()
        for file, text in files.items():
            (tmp_path / name / file).write_text(text, encoding="utf-8")
    (tmp_path / "guarded.py").write_text('if __name__ == "__main__":\n    pass\n', encoding="utf-8")
    (tmp_path / "unguarded.py").write_text("X = 1\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert can_start("runs_pkg")
    assert can_start("guarded")
    assert not can_start("bare_pkg")
    assert not can_start("unguarded")
    assert not can_start("no_such_module_here")
    assert not can_start("bare_pkg.no_such_child")
