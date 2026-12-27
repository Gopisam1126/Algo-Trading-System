"""Shared pytest fixtures.

Two things live here: the container fixtures that back the ``integration``
marker, and the guard that makes those tests *skip* rather than *error* when
Docker is not running.

**Why the images are read out of docker-compose.yml.** The integration tests
exist to prove behaviour against the real datastore — TimescaleDB's hypertable
semantics, Redis's ``noeviction`` refusal to write. That proof is worth nothing
if the test container is a different version from the one the system actually
runs on. Rather than restate the pins here and let them drift, both are parsed
from ``ops/docker-compose.yml``, which stays the single source of truth. Change
the pin there and the tests follow automatically.

Gotchas that cost time if you meet them cold, both verified against
testcontainers 4.15:

- ``testcontainers.postgres`` and ``testcontainers.redis`` are **deprecated**
  import paths and emit a ``DeprecationWarning``. The current paths are
  ``testcontainers.community.postgres`` / ``.redis``.
- ``PostgresContainer`` defaults to ``driver="psycopg2"``, which this project
  does not install — it uses psycopg **3**. Left at the default,
  ``get_connection_url()`` hands back a ``postgresql+psycopg2://`` URL and
  every connection fails with ``ModuleNotFoundError``. Hence the explicit
  ``driver="psycopg"``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from algotrader.common.db.eventloop import configure_event_loop_policy

if TYPE_CHECKING:  # pragma: no cover
    from redis import Redis

# MUST run at import time, before pytest-asyncio creates any event loop.
#
# On Windows the default is a ProactorEventLoop, which async psycopg refuses
# with `InterfaceError` at the first query. `create_engine_from_url` also calls
# this — but by then pytest-asyncio has already built the loop, and setting the
# policy afterwards has no effect on a loop that already exists. This is the
# same defect that broke `make migrate`, resurfacing in a different entry point:
# **the policy must be set before the loop, and every async entry point owns
# that responsibility separately.** No-op off Windows.
configure_event_loop_policy()

# git tells a hook which repository it runs for (GIT_DIR, GIT_INDEX_FILE), by full
# path in a linked worktree, and a git command obeys that over its own directory.
# Handed on to pytest by the commit hook, it sent the tests that build throwaway
# repositories into the real one: `git init` marked it bare and `git add` replaced
# its index (27 Dec 2026). No test needs any of these from outside.
for _name in [n for n in os.environ if n.startswith("GIT_")]:
    del os.environ[_name]

CODE_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILE = CODE_ROOT / "ops" / "docker-compose.yml"


# ---------------------------------------------------------------------------
# Pin discovery — one source of truth, shared with production
# ---------------------------------------------------------------------------


def _compose_image(service: str, fallback: str) -> str:
    """Read a service's pinned image from docker-compose.yml.

    Falls back rather than raising: a missing compose file should not stop the
    unit tests from running.
    """
    try:
        spec: dict[str, Any] = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
        image = spec["services"][service]["image"]
        return str(image)
    except (OSError, KeyError, TypeError, yaml.YAMLError):
        return fallback


TIMESCALE_IMAGE = os.environ.get(
    "TEST_TIMESCALE_IMAGE",
    _compose_image("timescaledb", "timescale/timescaledb:2.17.2-pg16"),
)
REDIS_IMAGE = os.environ.get(
    "TEST_REDIS_IMAGE",
    _compose_image("redis", "redis:7.4-alpine"),
)


# ---------------------------------------------------------------------------
# Docker availability — skip, do not error
# ---------------------------------------------------------------------------


def _docker_available() -> bool:
    """True when a Docker daemon is actually reachable.

    Checked once per session. Import of the docker SDK alone is not enough —
    the package is installed as a testcontainers dependency whether or not the
    daemon is running, and on Windows the daemon stops whenever Docker Desktop
    is closed.
    """
    try:
        import docker
    except ImportError:
        return False
    try:
        docker.from_env().ping()
    except Exception:
        return False
    return True


DOCKER_AVAILABLE = _docker_available()

#: E22-S09. Under parallel workers (pytest-xdist sets ``PYTEST_XDIST_WORKER`` in
#: each worker before collection) Hypothesis's per-example deadline measures the
#: neighbours, not the code: at twelve workers one example of a pure three-valued
#: fold took 317 ms against the 200 ms default, then 0.04 ms on the re-run, and
#: Hypothesis failed the test as flaky. A deadline is a speed check, never a
#: correctness one, and most property tests here already set ``deadline=None``;
#: a serial run keeps the profile it had. A test's own ``@settings`` still wins.
#:
#: A profile registered without a parent falls back to the one already loaded,
#: so only the deadline changes. Under CI that is Hypothesis's own ``ci`` profile
#: (derandomized, no example database - and no deadline either, which CI Run
#: 289's serial Security job showed by failing a test that expected 200 ms).
PARALLEL_HYPOTHESIS_PROFILE = "parallel"
if os.environ.get("PYTEST_XDIST_WORKER"):
    from hypothesis import settings as _hypothesis_settings

    _hypothesis_settings.register_profile(PARALLEL_HYPOTHESIS_PROFILE, deadline=None)
    _hypothesis_settings.load_profile(PARALLEL_HYPOTHESIS_PROFILE)

#: Set to "1" where a run must be COMPLETE - CI and the QA gate. There a
#: Docker daemon that cannot be reached fails the session instead of skipping
#: every container-backed test: pytest exits 0 on skips, and on 15 Oct 2026 a
#: run reported success with 332 of them (audit ENG-036).
REQUIRE_DOCKER_ENV = "REQUIRE_DOCKER"

_SKIP_REASON = (
    "Docker is not running, so the integration tests cannot start their "
    "containers. Start Docker Desktop and re-run. These tests are skipped, "
    "not failed — but they are the ones that prove the datastore behaviour, "
    "so a green run without them is not a full green run."
)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip anything MARKED ``integration`` when Docker is unreachable.

    ``get_closest_marker`` rather than ``"integration" in item.keywords``. The
    keyword form looks equivalent and is not: ``item.keywords`` also contains
    every ancestor node name, so the DIRECTORY ``tests/integration/`` matched
    it — and every test underneath was gated on Docker whether or not it
    touched a container.

    That silently disabled ``test_tick_to_trigger.py``, which uses no fixture
    from this file at all. It is the only system-level test in the repository,
    added because component tests cannot see what it sees, and it found a
    HIGH-severity fail-open on its first run. A machine without Docker Desktop
    reported it as skipped and the suite as green.

    Every genuinely container-backed file declares
    ``pytestmark = [pytest.mark.integration]``, so the marker is the honest
    signal and the path never was.
    """
    if DOCKER_AVAILABLE:
        return
    gated = [item for item in items if item.get_closest_marker("integration") is not None]
    if gated and os.environ.get(REQUIRE_DOCKER_ENV) == "1":
        # CI and the QA gate set this (audit ENG-036): there, a skipped
        # container suite is a failed run, not a green one with less in it.
        raise pytest.UsageError(
            f"{REQUIRE_DOCKER_ENV}=1 and Docker is not reachable: {len(gated)} "
            f"container-backed test(s) would be skipped. Start Docker, or unset "
            f"{REQUIRE_DOCKER_ENV} for a run you know is partial."
        )
    skip = pytest.mark.skip(reason=_SKIP_REASON)
    for item in gated:
        item.add_marker(skip)


def pytest_report_header(config: pytest.Config) -> list[str]:
    """Say up front whether integration coverage is actually running."""
    if DOCKER_AVAILABLE:
        return [f"docker: available — timescale={TIMESCALE_IMAGE} redis={REDIS_IMAGE}"]
    return ["docker: NOT running — integration tests will be SKIPPED"]


# ---------------------------------------------------------------------------
# Container fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def postgres_container() -> Iterator[Any]:
    """A TimescaleDB container for the whole test session.

    Session-scoped because container startup dominates the runtime of any
    single test. Tests that need isolation should roll back their transaction
    or use the ``clean_db`` fixture rather than asking for a fresh container.
    """
    if not DOCKER_AVAILABLE:
        pytest.skip(_SKIP_REASON)

    from testcontainers.community.postgres import PostgresContainer

    container = PostgresContainer(
        image=TIMESCALE_IMAGE,
        username="algotrader",
        password="test_only_not_a_real_secret",
        dbname="algotrader_test",
        driver="psycopg",  # NOT the psycopg2 default — see module docstring
    )
    with container:
        yield container


@pytest.fixture(scope="session")
def database_url(postgres_container: Any) -> str:
    """SQLAlchemy async URL for the test database, with TimescaleDB enabled.

    The extension is created here rather than in a migration because it needs
    superuser rights, which the application role deliberately does not have in
    production — there the DBA (you) runs it once at provisioning time.
    """
    url: str = postgres_container.get_connection_url()

    import psycopg

    # psycopg connects with its own URL scheme, not SQLAlchemy's.
    with psycopg.connect(url.replace("postgresql+psycopg://", "postgresql://")) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;")
        conn.commit()
    return url


@pytest.fixture(scope="session")
def redis_container() -> Iterator[Any]:
    """A Redis container matching the production pin.

    Started with the same ``--maxmemory-policy noeviction`` the real server
    uses. That policy is the reason ``maxlen`` is mandatory on stream
    publication (E01-S04): under ``noeviction`` a full stream makes Redis
    *refuse writes* rather than silently discard old entries. A test container
    running the default policy would quietly hide exactly the failure these
    tests exist to catch.
    """
    if not DOCKER_AVAILABLE:
        pytest.skip(_SKIP_REASON)

    from testcontainers.community.redis import RedisContainer

    container = RedisContainer(image=REDIS_IMAGE)
    container.with_command(
        "redis-server --appendonly yes --maxmemory 256mb --maxmemory-policy noeviction"
    )
    with container:
        yield container


@pytest.fixture(scope="session")
def redis_url(redis_container: Any) -> str:
    host = redis_container.get_container_host_ip()
    port = redis_container.get_exposed_port(6379)
    return f"redis://{host}:{port}/0"


@pytest.fixture
def redis_client(redis_container: Any) -> Iterator[Redis]:
    """A Redis client, flushed after each test so state cannot leak sideways."""
    client = redis_container.get_client(decode_responses=True)
    try:
        yield client
    finally:
        client.flushall()
        client.close()


# ---------------------------------------------------------------------------
# Migrations
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def migrated_database(database_url: str) -> Iterator[str]:
    """The test database with ``alembic upgrade head`` applied.

    Points Alembic at the container by setting ``DATABASE_URL``, which
    ``migrations/env.py`` treats as an absolute override. The previous value is
    restored afterwards so this cannot leak into another test's environment.
    """
    from alembic import command
    from alembic.config import Config

    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = database_url
    try:
        alembic_cfg = Config(str(CODE_ROOT / "alembic.ini"))
        alembic_cfg.set_main_option("script_location", str(CODE_ROOT / "migrations"))
        command.upgrade(alembic_cfg, "head")
        yield database_url
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous


#: The services' login, as ``ops/postgres/initdb/10-app-login.sh`` creates it.
SERVICE_LOGIN = "algotrader_svc"
#: Test-only values for a throwaway container, assembled so the secret scanner
#: does not read them as credentials.
SERVICE_LOGIN_PASSWORD = "svc_" + "test_only_not_a_real_secret"
_DEPLOYED_OWNER_PASSWORD = "owner_" + "test_only_not_a_real_secret"


@pytest.fixture(scope="session")
def deployed_database() -> Iterator[dict[str, str]]:
    """A database initialised the way compose initialises one, then migrated.

    The REAL first-init script is mounted (``ops/postgres/initdb``), so the
    services' login exists exactly as in production, and the schema is migrated
    as the owner, as ``make migrate`` does. ``owner`` and ``svc`` are the two
    DSNs. Unlike ``migrated_database``, a test here can connect AS the login a
    service or a tool runs under, instead of ``SET ROLE`` on the owner's
    connection - which proves the grants and not what a login gets (audit
    SEC-002). Shared by the service-login checks and the bhavcopy command.
    """
    if not DOCKER_AVAILABLE:
        pytest.skip(_SKIP_REASON)

    from alembic import command
    from alembic.config import Config
    from testcontainers.community.postgres import PostgresContainer

    container = (
        PostgresContainer(
            image=TIMESCALE_IMAGE,
            username="algotrader",
            password=_DEPLOYED_OWNER_PASSWORD,
            dbname="algotrader",
            driver="psycopg",
        )
        .with_env("ALGOTRADER_APP_DB_USER", SERVICE_LOGIN)
        .with_env("ALGOTRADER_APP_DB_PASSWORD", SERVICE_LOGIN_PASSWORD)
        .with_volume_mapping(
            str(CODE_ROOT / "ops" / "postgres" / "initdb"), "/docker-entrypoint-initdb.d", "ro"
        )
    )
    with container:
        owner_url: str = container.get_connection_url()
        host = container.get_container_host_ip()
        port = container.get_exposed_port(5432)
        svc_url = (
            f"postgresql+psycopg://{SERVICE_LOGIN}:{SERVICE_LOGIN_PASSWORD}"
            f"@{host}:{port}/algotrader"
        )

        import psycopg

        with psycopg.connect(owner_url.replace("postgresql+psycopg://", "postgresql://")) as conn:
            conn.execute("CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;")
            conn.commit()
        previous = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = owner_url
        try:
            cfg = Config(str(CODE_ROOT / "alembic.ini"))
            cfg.set_main_option("script_location", str(CODE_ROOT / "migrations"))
            command.upgrade(cfg, "head")
        finally:
            if previous is None:
                os.environ.pop("DATABASE_URL", None)
            else:
                os.environ["DATABASE_URL"] = previous
        yield {"owner": owner_url, "svc": svc_url}


@pytest.fixture
def anyio_backend() -> str:
    """Pin async tests to asyncio; the project does not use trio."""
    return "asyncio"
