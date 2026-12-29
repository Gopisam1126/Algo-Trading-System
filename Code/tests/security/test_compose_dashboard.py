"""The dashboard's port is on this host and on the VPN, and nowhere else (E17-S01, AC1).

Inside a container api-server listens on one address of its own; the host's side
of the port is opened by Docker, from ``ops/docker-compose.yml``. So for the
container the guarantee is what that file says, and it is held here twice: as
written, and as ``docker compose config`` renders it.

What no test here can see is which network device holds the address in
``DASHBOARD_WIREGUARD_ADDRESS``, and whether the host drops that address when it
arrives on another one. ``scripts/doctor.py`` asks the host's kernel the first; the
second, and the scan from outside the VPN, are the owner's (PRE_LIVE_CHECKLIST).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from typing import Any

import pytest
import yaml

from algotrader.api import connections, login, service
from algotrader.api.settings import PORT, DashboardSettings, SettingsRefusedError, is_private

CODE = Path(__file__).resolve().parents[2]
COMPOSE = CODE / "ops" / "docker-compose.yml"
VPN = "10.8.0.1"


def _file() -> dict[str, Any]:
    return dict(yaml.safe_load(COMPOSE.read_text(encoding="utf-8")))


def _api() -> dict[str, Any]:
    return dict(_file()["services"]["api-server"])


def test_the_port_is_published_on_two_named_addresses() -> None:
    assert _api()["ports"] == [
        f"127.0.0.1:{PORT}:{PORT}",
        f"${{DASHBOARD_WIREGUARD_ADDRESS:-127.0.0.2}}:{PORT}:{PORT}",
    ]


def test_no_service_publishes_a_port_on_every_interface() -> None:
    """``8080:8080`` with no address is ``0.0.0.0`` - and Docker opens it past the
    host's firewall."""
    published = [p for s in _file()["services"].values() for p in s.get("ports") or []]
    assert len(published) >= 4, "control: the dashboard's two, Prometheus and Grafana"
    for port in published:
        on_the_host, _, _inside = str(port).rpartition(":")
        address, _, _number = on_the_host.rpartition(":")
        assert address == "127.0.0.1" or address.startswith("${DASHBOARD_WIREGUARD_ADDRESS"), port


def test_the_container_listens_on_the_address_compose_gives_it() -> None:
    address = _api()["networks"]["dashboard"]["ipv4_address"]
    assert _api()["environment"]["DASHBOARD_CONTAINER_ADDRESS"] == address
    (pool,) = _file()["networks"]["dashboard"]["ipam"]["config"]
    assert IPv4Address(address) in IPv4Network(pool["subnet"])
    assert is_private(IPv4Address(address))


def test_it_comes_back_by_itself() -> None:
    """Decided for the page that will hold the halt (E14-S12), although it means
    the refusal of an unconfigured one is repeated in the log."""
    assert _api()["restart"] == "unless-stopped"


def test_a_stop_is_over_before_docker_ends_it() -> None:
    """The requests on their way, then their audit entries; the rest is closing."""
    needed = service._GRACE_SECONDS + login.DATABASE_SECONDS
    grace = str(_api()["stop_grace_period"])
    assert grace.endswith("s")
    assert int(grace.removesuffix("s")) >= 2 * needed


def test_the_connections_it_takes_fit_its_memory() -> None:
    """Measured (``api/connections.py``): 110 MiB, and 0.62 for each at its costliest."""
    limit = str(_api()["deploy"]["resources"]["limits"]["memory"])
    assert limit.endswith("M")
    assert 110 + connections.OPEN * 0.62 < int(limit[:-1]) * 0.75


def test_only_the_dashboard_is_on_its_network_and_core_stays_internal() -> None:
    """Its network is not internal - Docker publishes no port from one that is -
    so whatever joins it has a way out that ``core`` does not."""
    file = _file()
    assert set(_api()["networks"]) == {"core", "dashboard"}
    on_it = {n for n, s in file["services"].items() if "dashboard" in (s.get("networks") or [])}
    assert on_it == {"api-server"}
    assert file["networks"]["core"]["internal"] is True
    assert not file["networks"]["dashboard"].get("internal")
    # What shuts that way out, on a Linux engine (tried 27 Dec 2026).
    assert file["networks"]["dashboard"]["driver_opts"] == {
        "com.docker.network.bridge.enable_ip_masquerade": "false"
    }


def test_its_own_volumes_did_not_replace_the_shared_ones() -> None:
    """A YAML merge is shallow (18 Nov 2026): a service that declares its own list
    loses the anchor's - here the read-only config and the data volume."""
    shared = _file()["x-app"]["volumes"]
    ours = _api()["volumes"]
    assert set(shared) < set(ours)
    (tls,) = set(ours) - set(shared)
    assert tls == "${DASHBOARD_TLS_DIR:-dashboard-tls}:/run/dashboard-tls:ro"
    assert _api()["environment"]["DASHBOARD_TLS_DIR"] == "/run/dashboard-tls"


@pytest.mark.integration
class TestWhatComposeRenders:
    def _api(self, tmp_path: Path, **settings: str) -> dict[str, Any]:
        docker = shutil.which("docker")
        assert docker, "the docker CLI is required"
        needed = ("POSTGRES_PASSWORD", "ALGOTRADER_APP_DB_PASSWORD", "GRAFANA_PASSWORD")
        values = {name: f"placeholder-{name.lower()}" for name in needed} | settings
        env = tmp_path / "compose.env"
        env.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
        command = [docker, "compose", "--env-file", str(env), "-f", str(COMPOSE), "config"]
        done = subprocess.run(  # a fixed command over a fixed file
            [*command, "--format", "json"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert done.returncode == 0, done.stderr[-2000:]
        return dict(json.loads(done.stdout)["services"]["api-server"])

    @staticmethod
    def _hosts(service: dict[str, Any]) -> list[str]:
        for port in service["ports"]:
            assert (port["target"], port["published"]) == (PORT, str(PORT))
        return [port["host_ip"] for port in service["ports"]]

    def test_with_a_vpn_address(self, tmp_path: Path) -> None:
        service = self._api(tmp_path, DASHBOARD_WIREGUARD_ADDRESS=VPN)
        assert self._hosts(service) == ["127.0.0.1", VPN]
        assert service["environment"]["DASHBOARD_WIREGUARD_ADDRESS"] == VPN

    def test_with_none_it_stays_on_this_host_and_api_server_is_told(self, tmp_path: Path) -> None:
        service = self._api(tmp_path)
        assert all(IPv4Address(host).is_loopback for host in self._hosts(service))
        assert service["environment"]["DASHBOARD_WIREGUARD_ADDRESS"] == ""

    @pytest.mark.parametrize("typed", ["0.0.0.0", "203.0.113.7"])
    def test_a_public_address_typed_there_has_nothing_behind_it(
        self, tmp_path: Path, typed: str
    ) -> None:
        """Compose cannot refuse it, so the same value reaches the process, which
        does: the port is open and no login page answers on it."""
        service = self._api(tmp_path, DASHBOARD_WIREGUARD_ADDRESS=typed)
        assert typed in self._hosts(service), "control: Docker would publish it"
        environ = {k: str(v or "") for k, v in service["environment"].items()}
        environ["DASHBOARD_HOSTNAME"] = "dash.example.test"
        with pytest.raises(SettingsRefusedError, match=r"DASHBOARD_WIREGUARD_ADDRESS.*private"):
            DashboardSettings.from_environment(environ)
