"""Where the dashboard may listen, and every way it refuses to (E17-S01, AC1)."""

from __future__ import annotations

import socket
import sys
from ipaddress import IPv4Address
from pathlib import Path

import pytest

from algotrader.api import listeners as module
from algotrader.api.listeners import (
    LOOPBACK,
    Host,
    Listener,
    ListenRefusedError,
    open_listeners,
    plan_listeners,
)
from algotrader.api.settings import DashboardSettings, SettingsRefusedError
from tests.dashboard import HOSTNAME, free_port

VPN = "10.8.0.1"
GOOD = {
    "DASHBOARD_HOSTNAME": HOSTNAME,
    "DASHBOARD_WIREGUARD_ADDRESS": VPN,
    "DASHBOARD_TLS_DIR": "/etc/dashboard-tls",
}


class Facts:
    """A host that answers as it is told."""

    def __init__(self, *, holds: str | None = VPN, container: bool = False) -> None:
        self._holds = holds
        self._container = container
        self.asked: list[str] = []

    def in_container(self) -> bool:
        return self._container

    def wireguard_address(self, interface: str) -> IPv4Address:
        self.asked.append(interface)
        if self._holds is None:
            raise ListenRefusedError(f"no network interface {interface}")
        return IPv4Address(self._holds)


class TestSettings:
    def test_what_a_good_environment_gives(self) -> None:
        settings = DashboardSettings.from_environment(GOOD)
        assert settings.origin == f"https://{HOSTNAME}:8080"
        assert settings.authority == f"{HOSTNAME}:8080"
        assert settings.wireguard_interface == "wg0"
        assert settings.container_address is None

    @pytest.mark.parametrize("missing", sorted(GOOD))
    @pytest.mark.parametrize("blank", [None, "", "   "], ids=["absent", "empty", "spaces"])
    def test_each_missing_setting_is_named(self, missing: str, blank: str | None) -> None:
        """Compose passes ``${NAME:-}``: an unset one arrives as an empty string."""
        environ = {**GOOD, missing: blank or ""}
        if blank is None:
            del environ[missing]
        with pytest.raises(SettingsRefusedError, match=f"^{missing} is not set") as refused:
            DashboardSettings.from_environment(environ)
        assert len(refused.value.reasons) == 1

    def test_every_fault_is_reported_at_once(self) -> None:
        with pytest.raises(SettingsRefusedError, match="DASHBOARD_HOSTNAME") as refused:
            DashboardSettings.from_environment({"DASHBOARD_WIREGUARD_ADDRESS": "0.0.0.0"})
        named = [reason.split(":")[0].split(" ")[0] for reason in refused.value.reasons]
        assert sorted(named) == sorted(GOOD)

    @pytest.mark.parametrize("variable", ["WIREGUARD_ADDRESS", "CONTAINER_ADDRESS"])
    @pytest.mark.parametrize(
        "address",
        [
            "0.0.0.0",  # every interface
            "127.0.0.1",
            "8.8.8.8",
            "169.254.169.254",  # link-local: a cloud's metadata address
            "100.64.0.1",  # carrier-grade NAT: another customer's side
            "172.32.0.1",  # one past 172.16/12
            "11.0.0.1",
            "224.0.0.1",
            "255.255.255.255",
            "::",
            "fd00::1",
            "10.8.0.1/24",
            "010.8.0.1",
            "167772161",  # 10.0.0.1 as a number
            HOSTNAME,
        ],
    )
    def test_no_address_but_a_private_ipv4_one(self, variable: str, address: str) -> None:
        with pytest.raises(SettingsRefusedError, match=f"^DASHBOARD_{variable}: "):
            DashboardSettings.from_environment({**GOOD, f"DASHBOARD_{variable}": address})

    @pytest.mark.parametrize("address", ["10.0.0.0", "172.16.0.1", "172.31.255.1", "192.168.1.1"])
    def test_control_private_addresses_are_accepted(self, address: str) -> None:
        settings = DashboardSettings.from_environment(
            {**GOOD, "DASHBOARD_WIREGUARD_ADDRESS": address}
        )
        assert str(settings.wireguard_address) == address

    @pytest.mark.parametrize(
        "name",
        [
            "10.8.0.1",  # WebAuthn takes no IP address
            "localhost",
            "Dash.Example.Test",
            "dash.example.test:8080",
            "https://dash.example.test",
            "dash.example.test/",
            "dash_1.example.test",
            "-dash.example.test",
            "dash..test",
            "dash.example.test\n",
            "a" * 64 + ".test",
            ".".join(["a" * 60] * 5),
            "dash.example.1",
        ],
    )
    def test_a_hostname_is_a_domain_name(self, name: str) -> None:
        if name.endswith("\n"):
            # from_environment strips it, so the model is asked directly.
            with pytest.raises(ValueError, match="must be a lower-case domain name"):
                DashboardSettings(
                    hostname=name, wireguard_address=IPv4Address(VPN), tls_dir=Path("t")
                )
            return
        with pytest.raises(SettingsRefusedError, match=r"^DASHBOARD_HOSTNAME: "):
            DashboardSettings.from_environment({**GOOD, "DASHBOARD_HOSTNAME": name})

    @pytest.mark.parametrize("name", ["../lo", "wg0/..", "", "a" * 16, "wg 0", "."])
    def test_an_interface_name_cannot_walk_the_filesystem(self, name: str) -> None:
        with pytest.raises(ValueError, match="must be a network interface name"):
            DashboardSettings(
                hostname=HOSTNAME,
                wireguard_address=IPv4Address(VPN),
                tls_dir=Path("t"),
                wireguard_interface=name,
            )


class TestAListener:
    @pytest.mark.parametrize("address", ["0.0.0.0", "8.8.8.8", "127.0.0.2", "169.254.1.1"])
    def test_cannot_hold_anything_public_or_wild(self, address: str) -> None:
        with pytest.raises(ListenRefusedError, match="refusing to listen"):
            Listener(IPv4Address(address), 8080)


class TestThePlan:
    settings = DashboardSettings.from_environment(GOOD)

    def test_on_the_host_it_is_loopback_and_the_vpn_and_nothing_else(self) -> None:
        facts = Facts()
        plan = plan_listeners(self.settings, facts)
        assert [(str(one.address), one.port) for one in plan] == [
            ("127.0.0.1", 8080),
            (VPN, 8080),
        ]
        assert facts.asked == ["wg0"]

    def test_an_address_the_interface_does_not_hold_is_refused(self) -> None:
        """A cloud host's own card has a private address too, NATed to the public one."""
        with pytest.raises(ListenRefusedError, match=r"wg0 holds 10\.8\.0\.9"):
            plan_listeners(self.settings, Facts(holds="10.8.0.9"))

    def test_no_wireguard_interface_is_refused(self) -> None:
        with pytest.raises(ListenRefusedError, match="no network interface wg0"):
            plan_listeners(self.settings, Facts(holds=None))

    def test_an_interface_holding_a_public_address_is_refused(self) -> None:
        settings = self.settings.model_copy(update={"wireguard_address": IPv4Address("8.8.8.8")})
        with pytest.raises(ListenRefusedError, match="refusing to listen"):
            plan_listeners(settings, Facts(holds="8.8.8.8"))

    def test_in_the_container_it_is_the_container_address_alone(self) -> None:
        settings = self.settings.model_copy(
            update={"container_address": IPv4Address("172.31.17.2")}
        )
        facts = Facts(container=True)
        plan = plan_listeners(settings, facts)
        assert [str(one.address) for one in plan] == ["172.31.17.2"]
        assert facts.asked == [], "the container cannot see the host's interfaces"

    def test_the_container_address_outside_a_container_is_refused(self) -> None:
        """Otherwise one variable would skip the WireGuard check on the host."""
        settings = self.settings.model_copy(
            update={"container_address": IPv4Address("172.31.17.2")}
        )
        with pytest.raises(ListenRefusedError, match="this is not a container"):
            plan_listeners(settings, Facts())

    def test_a_container_without_its_address_is_refused(self) -> None:
        with pytest.raises(ListenRefusedError, match="CONTAINER_ADDRESS is not set"):
            plan_listeners(self.settings, Facts(container=True))


class TestTheHost:
    def _interface(self, root: Path, name: str, uevent: str) -> Host:
        device = root / "sys" / "class" / "net" / name
        device.mkdir(parents=True)
        (device / "uevent").write_text(uevent, encoding="utf-8")
        return Host(root)

    def test_a_missing_interface(self, tmp_path: Path) -> None:
        with pytest.raises(ListenRefusedError, match="no network interface wg0 to be found"):
            Host(tmp_path).wireguard_address("wg0")

    @pytest.mark.parametrize(
        "uevent",
        ["INTERFACE=eth0\nIFINDEX=2\n", "DEVTYPE=wlan\nINTERFACE=wg0\n", "", "X=DEVTYPE=wireguard"],
        ids=["a-network-card", "wifi-named-wg0", "empty", "not-the-key"],
    )
    def test_a_device_that_is_not_wireguard(self, tmp_path: Path, uevent: str) -> None:
        host = self._interface(tmp_path, "wg0", uevent)
        with pytest.raises(ListenRefusedError, match="wg0 is not a WireGuard interface"):
            host.wireguard_address("wg0")

    #: As a real kernel writes it, read from a WireGuard device on 24 Dec 2026.
    REAL = "DEVTYPE=wireguard\nINTERFACE=wg0\nIFINDEX=4\n"

    def test_a_wireguard_device_answers_with_its_address(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        host = self._interface(tmp_path, "wg0", self.REAL)
        monkeypatch.setattr(module, "_interface_address", lambda _name: IPv4Address(VPN))
        assert host.wireguard_address("wg0") == IPv4Address(VPN)

    def test_a_wireguard_device_whose_address_cannot_be_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """What every host that is not Linux answers: unknown, so refused."""
        host = self._interface(tmp_path, "wg0", self.REAL)
        monkeypatch.setattr(module, "_interface_address", lambda _name: None)
        with pytest.raises(ListenRefusedError, match="holds no IPv4 address"):
            host.wireguard_address("wg0")

    def test_the_kernel_itself_is_asked(self) -> None:
        """Not a stand-in: on Linux, where it runs, the answer is the real one."""
        loopback = LOOPBACK if sys.platform == "linux" else None
        assert module._interface_address("lo") == loopback
        assert module._interface_address("no-such-card") is None

    @pytest.mark.parametrize(
        ("typed", "held", "exposed"),
        [
            (VPN, True, False),
            ("10.0.0.5", True, True),
            ("10.0.0.5", False, False),
        ],
        ids=["the VPN's own", "another card's", "nobody's"],
    )
    def test_an_address_on_another_card_is_known(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        typed: str,
        held: bool,
        exposed: bool,
    ) -> None:
        self._interface(tmp_path, "eth0", "INTERFACE=eth0\nIFINDEX=2\n")
        self._interface(tmp_path, "home", self.REAL)  # whatever its name is
        host = self._interface(tmp_path, "docker0", "DEVTYPE=bridge\n")
        (tmp_path / "sys/class/net/bonding_masters").write_text("", encoding="utf-8")
        monkeypatch.setattr(module, "_interface_address", lambda _name: IPv4Address(VPN))
        monkeypatch.setattr(module, "_is_ours", lambda _address: held)
        assert host.on_another_card(IPv4Address(typed)) is exposed

    def test_it_is_not_said_of_a_host_that_cannot_be_asked(self, tmp_path: Path) -> None:
        """Windows and macOS: the address is this host's, and the device unknown."""
        assert Host(tmp_path).on_another_card(LOOPBACK) is False

    def test_which_addresses_are_ours_is_the_kernels_word(self) -> None:
        assert module._is_ours(LOOPBACK)
        assert not module._is_ours(IPv4Address("10.255.255.254"))

    def test_the_container_marker(self, tmp_path: Path) -> None:
        assert not Host(tmp_path).in_container()
        (tmp_path / ".dockerenv").touch()
        assert Host(tmp_path).in_container()


class TestOpening:
    def test_it_listens_where_it_was_told(self) -> None:
        port = free_port()
        (sock,) = open_listeners([Listener(LOOPBACK, port)])
        try:
            assert sock.getsockname() == ("127.0.0.1", port)
            socket.create_connection(("127.0.0.1", port), timeout=5).close()
        finally:
            sock.close()

    def test_all_or_none(self) -> None:
        """A dashboard on loopback alone, when the VPN's address would not bind,
        looks started and is not there for the phone."""
        port = free_port()
        # 10.255.255.254 is private, so a Listener holds it, and not this host's.
        both = [Listener(LOOPBACK, port), Listener(IPv4Address("10.255.255.254"), port)]
        with pytest.raises(ListenRefusedError, match=r"listen on 10\.255\.255\.254") as refused:
            open_listeners(both)
        with pytest.raises(OSError, match=r"."):
            socket.create_connection(("127.0.0.1", port), timeout=1)
        # Kept until here, the refusal holds that call's sockets: what closed the
        # first one was the code, not Python collecting what nobody held.
        assert refused.value.__traceback__ is not None

    def test_a_port_in_use_is_refused(self) -> None:
        port = free_port()
        (sock,) = open_listeners([Listener(LOOPBACK, port)])
        try:
            with pytest.raises(ListenRefusedError, match=f"could not listen on 127.0.0.1:{port}"):
                open_listeners([Listener(LOOPBACK, port)])
        finally:
            sock.close()

    def test_nothing_to_listen_on_is_refused(self) -> None:
        with pytest.raises(ListenRefusedError, match="nothing to listen on"):
            open_listeners([])
