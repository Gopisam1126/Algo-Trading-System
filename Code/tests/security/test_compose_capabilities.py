"""Every container drops every capability; two get back exactly what they need.

``ops/docker-compose.yml`` has dropped ALL capabilities from every service since
its first commit (4 Aug 2026) - including the upstream Redis and PostgreSQL
images, whose entrypoints start as root, look through their data directory and
then switch to their own user. Neither could start: both restarted forever, so
the stack had never come up, while ``DEPLOYMENT.md`` said ``make up`` gave you
both. Found by E23-S08's first local run. The container-backed tests could not
see it: testcontainers runs the same images and drops nothing.

The three capabilities given back were measured, not guessed, on a first start
AND a restart (without DAC_OVERRIDE each datastore starts once, then fails on
the data directory it wrote). ``tests/integration/test_compose_stack.py``
starts and restarts both under this file; this module holds the policy, on the
YAML as written and on what ``docker compose config`` renders.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

CODE = Path(__file__).resolve().parents[2]
COMPOSE = CODE / "ops" / "docker-compose.yml"

#: The upstream images that start as root and drop to their own user.
DROPS_TO_ITS_OWN_USER = {"redis", "timescaledb"}
#: What their entrypoints need back - and nothing any other container gets.
NEEDED = {"DAC_OVERRIDE", "SETGID", "SETUID"}


def _check(services: dict[str, Any]) -> None:
    assert DROPS_TO_ITS_OWN_USER <= set(services), "control: the datastores are in the file"
    for name, svc in services.items():
        assert [c.upper() for c in svc.get("cap_drop") or []] == ["ALL"], name
        assert "no-new-privileges:true" in (svc.get("security_opt") or []), name
        added = {c.upper() for c in svc.get("cap_add") or []}
        expected = NEEDED if name in DROPS_TO_ITS_OWN_USER else set()
        assert added == expected, f"{name} adds back {sorted(added)}, not {sorted(expected)}"


def test_the_file_as_written() -> None:
    """``yaml.safe_load`` resolves the anchors and the ``<<`` merges."""
    _check(dict(yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]))


def test_an_app_service_that_asks_for_a_capability_is_refused() -> None:
    """The control: the check refuses what it exists to refuse."""
    services = dict(yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"])
    services["execution-svc"] = {**services["execution-svc"], "cap_add": ["NET_RAW"]}
    with pytest.raises(AssertionError, match="execution-svc adds back"):
        _check(services)
    services = dict(yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"])
    services["redis"] = {**services["redis"], "cap_add": ["SETUID", "SETGID"]}
    with pytest.raises(AssertionError, match="redis adds back"):
        _check(services)


@pytest.mark.integration
def test_what_compose_renders(tmp_path: Path) -> None:
    docker = shutil.which("docker")
    assert docker, "the docker CLI is required"
    env = tmp_path / "compose.env"
    env.write_text(
        "".join(
            f"{k}=placeholder-{k.lower()}\n"
            for k in ("POSTGRES_PASSWORD", "ALGOTRADER_APP_DB_PASSWORD", "GRAFANA_PASSWORD")
        ),
        encoding="utf-8",
    )
    done = subprocess.run(  # a fixed command over a fixed file
        [
            docker,
            "compose",
            "--env-file",
            str(env),
            "-f",
            str(COMPOSE),
            "config",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    _check(dict(json.loads(done.stdout)["services"]))
