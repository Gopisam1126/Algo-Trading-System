"""The shipped compose file starts both datastores - and restarts them (E23-S08).

Until E23-S08 nothing had ever run ``docker compose up``, and the first run
found that neither Redis nor TimescaleDB could start: the shared anchor drops
every capability, and both images start as root and switch to their own user.
Every container-backed test passed throughout, because testcontainers runs the
same images and drops nothing. A test that brings up the datastores through the
file itself is the only one that reads what the file does.

The restart matters as much as the start: without DAC_OVERRIDE each starts
once, then fails on the data directory it wrote (measured 10 Dec 2026). The
services' login is checked too - ``ops/postgres/initdb/10-app-login.sh`` runs
inside the same container, under the same capabilities.
"""

from __future__ import annotations

import json
import secrets
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

CODE = Path(__file__).resolve().parents[2]
COMPOSE = CODE / "ops" / "docker-compose.yml"
DATASTORES = ("redis", "timescaledb")
pytestmark = pytest.mark.integration


def _docker() -> str:
    docker = shutil.which("docker")
    assert docker, "the docker CLI is required"
    return docker


class Stack:
    def __init__(self, env_file: Path) -> None:
        self.project = f"algotrader-t{uuid.uuid4().hex[:8]}"
        self.base = [_docker(), "compose", "-p", self.project, "--env-file", str(env_file)]
        self.base += ["-f", str(COMPOSE)]

    def run(self, *args: str, timeout: float = 300) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # a fixed command over a fixed file
            [*self.base, *args], capture_output=True, text=True, timeout=timeout, check=False
        )

    def state(self, service: str) -> dict[str, object]:
        ids = self.run("ps", "-a", "-q", service).stdout.split()
        assert len(ids) == 1, f"{service}: {ids}"
        out = subprocess.run(  # a fixed command
            [_docker(), "inspect", ids[0]], capture_output=True, text=True, check=True, timeout=60
        ).stdout
        return dict(json.loads(out)[0])

    def wait_healthy(self, deadline_s: float = 180) -> dict[str, str]:
        end = time.monotonic() + deadline_s
        while True:
            seen = {}
            for service in DATASTORES:
                state = self.state(service)
                health = state["State"].get("Health") or {}  # type: ignore[union-attr]
                seen[service] = f"{health.get('Status')} restarts={state['RestartCount']}"
            if all(s == "healthy restarts=0" for s in seen.values()):
                return seen
            if time.monotonic() > end:
                logs = self.run("logs", "--tail", "5", *DATASTORES).stdout[-3000:]
                pytest.fail(f"not healthy in {deadline_s}s: {seen}\n{logs}")
            time.sleep(3)


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[Stack]:
    env = tmp_path / "compose.env"
    # Throwaway values, generated here: nothing in the repository holds one.
    env.write_text(
        f"POSTGRES_PASSWORD={secrets.token_hex(16)}\n"
        f"ALGOTRADER_APP_DB_PASSWORD={secrets.token_hex(16)}\n"
        f"GRAFANA_PASSWORD={secrets.token_hex(16)}\n",
        encoding="utf-8",
    )
    up = Stack(env)
    try:
        yield up
    finally:
        up.run("down", "-v", "--remove-orphans")


def test_both_datastores_start_and_restart_under_the_shipped_file(stack: Stack) -> None:
    started = stack.run("up", "-d", *DATASTORES)
    assert started.returncode == 0, started.stderr[-2000:]
    stack.wait_healthy()

    login = stack.run(
        "exec", "-T", "timescaledb", "psql", "-U", "algotrader", "-d", "algotrader", "-tAc",
        "SELECT rolname FROM pg_roles WHERE rolname = 'algotrader_svc' AND rolcanlogin",
    )  # fmt: skip
    assert login.stdout.strip() == "algotrader_svc", login.stderr[-1000:]

    restarted = stack.run("restart", *DATASTORES)
    assert restarted.returncode == 0, restarted.stderr[-2000:]
    stack.wait_healthy()


def test_the_control_without_the_capabilities_redis_cannot_start() -> None:
    """What the file did before E23-S08: drop ALL and give nothing back. The
    image the file pins, run exactly so, exits - so the test above can fail."""
    import yaml

    image = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]["redis"]["image"]
    done = subprocess.run(  # a fixed command
        [_docker(), "run", "--rm", "--cap-drop", "ALL", "--security-opt",
         "no-new-privileges:true", image, "redis-server"],
        capture_output=True, text=True, timeout=120, check=False,
    )  # fmt: skip
    assert done.returncode != 0
    assert "setres" in done.stderr + done.stdout  # setpriv: setresgid/setresuid failed
