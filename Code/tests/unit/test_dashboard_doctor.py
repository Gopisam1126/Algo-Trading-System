"""doctor makes api-server's own judgement, on the host (E17-S01).

The container cannot see which device holds the VPN address; the host can. These
tests replace only the host's answer about that device.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from ipaddress import IPv4Address
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from algotrader.api import listeners
from algotrader.common import config
from algotrader.common.enums import SystemMode
from tests.dashboard import HOSTNAME, fresh_key, fresh_seed, make_ca, write_tls

CODE = Path(__file__).resolve().parents[2]
VPN, CARD = "10.8.0.1", "10.0.0.5"


@pytest.fixture(scope="module")
def doctor() -> ModuleType:
    spec = importlib.util.spec_from_file_location("script_doctor_dash", CODE / "scripts/doctor.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # @dataclass looks its module up there
    spec.loader.exec_module(module)
    return module


class _Host:
    def in_container(self) -> bool:
        return False

    def wireguard_address(self, interface: str) -> IPv4Address:
        return IPv4Address(VPN)

    def on_another_card(self, address: IPv4Address) -> bool:
        return address == IPv4Address(CARD)


@pytest.fixture
def configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    for name in [n for n in os.environ if n.startswith("DASHBOARD_")]:
        monkeypatch.delenv(name)
    values = {
        "DASHBOARD_HOSTNAME": HOSTNAME,
        "DASHBOARD_WIREGUARD_ADDRESS": VPN,
        "DASHBOARD_TLS_DIR": str(write_tls(tmp_path / "tls", make_ca())),
        "DASHBOARD_SESSION_SECRET": fresh_key().reveal(),
        "DASHBOARD_TOTP_SECRET": fresh_seed().reveal(),
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(listeners, "Host", _Host)
    return values


def _mode(monkeypatch: pytest.MonkeyPatch, mode: SystemMode) -> None:
    loaded = SimpleNamespace(system=SimpleNamespace(mode=mode))
    monkeypatch.setattr(config, "load_config", lambda: loaded)


def test_a_good_one_says_where_it_is_and_until_when(
    doctor: ModuleType, configured: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    report = doctor.Report()
    doctor.check_dashboard(report)
    assert report.failures == report.warnings == []
    said = capsys.readouterr().out
    assert f"https://{HOSTNAME}:8080" in said and f"127.0.0.1, {VPN}" in said
    assert "dashboard certificate" in said


@pytest.mark.parametrize("mode", [SystemMode.PAPER, SystemMode.LIVE])
def test_the_network_cards_address_is_a_failure_in_every_mode(
    doctor: ModuleType,
    configured: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: SystemMode,
) -> None:
    """The container starts on it, and compose publishes the login page there."""
    _mode(monkeypatch, mode)
    monkeypatch.setenv("DASHBOARD_WIREGUARD_ADDRESS", CARD)  # private, and not wg0's
    report = doctor.Report()
    doctor.check_dashboard(report)
    assert report.failures[0] == "the login page would be open outside the VPN"
    assert f"DASHBOARD_WIREGUARD_ADDRESS is {CARD}, which this host holds on a device" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize(
    ("mode", "where"), [(SystemMode.PAPER, "warnings"), (SystemMode.LIVE, "failures")]
)
@pytest.mark.parametrize("typed", ["10.0.0.6", "", "not an address"])
def test_any_other_wrong_address_is_as_grave_as_the_mode(
    doctor: ModuleType,
    configured: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    mode: SystemMode,
    where: str,
    typed: str,
) -> None:
    """Nobody's address publishes nothing: Docker cannot bind it."""
    _mode(monkeypatch, mode)
    monkeypatch.setenv("DASHBOARD_WIREGUARD_ADDRESS", typed)
    report = doctor.Report()
    doctor.check_dashboard(report)
    assert getattr(report, where) == ["api-server would refuse to start"]
    assert len(report.failures + report.warnings) == 1


def test_a_missing_package_is_a_line_and_not_the_end_of_the_run(
    doctor: ModuleType,
    configured: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """It raised, and the broker, calendar, strategy and egress checks after it
    were never made."""
    monkeypatch.delitem(sys.modules, "algotrader.api.service")
    monkeypatch.setitem(sys.modules, "uvicorn", None)
    monkeypatch.delitem(sys.modules, "algotrader.api.connections")
    report = doctor.Report()
    doctor.check_dashboard(report)
    assert report.failures == ["the dashboard cannot be checked"]
    assert "uvicorn" in capsys.readouterr().out


def test_every_fault_is_named_and_no_secret_is(
    doctor: ModuleType,
    configured: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    short = "typed" + "-by-hand"
    monkeypatch.setenv("DASHBOARD_SESSION_SECRET", short)
    monkeypatch.delenv("DASHBOARD_TOTP_SECRET")
    (Path(configured["DASHBOARD_TLS_DIR"]) / "server.key").unlink()
    report = doctor.Report()
    doctor.check_dashboard(report)
    said = capsys.readouterr().out
    assert len(report.failures + report.warnings) == 3
    for part in ("DASHBOARD_SESSION_SECRET is 13 characters", "DASHBOARD_TOTP_SECRET is not set"):
        assert part in said
    assert "cannot read server.key" in said
    assert short not in said


@pytest.mark.parametrize(
    ("mode", "where"), [(SystemMode.PAPER, "warnings"), (SystemMode.LIVE, "failures")]
)
def test_one_not_set_up_is_one_line(
    doctor: ModuleType,
    configured: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    mode: SystemMode,
    where: str,
) -> None:
    _mode(monkeypatch, mode)
    for name in configured:
        monkeypatch.setenv(name, "")
    report = doctor.Report()
    doctor.check_dashboard(report)
    assert getattr(report, where) == ["dashboard not configured"]
    assert len(report.failures + report.warnings) == 1


def test_a_config_that_does_not_load_is_judged_as_live(
    doctor: ModuleType, configured: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> None:
        raise ValueError("no")

    monkeypatch.setattr(config, "load_config", broken)
    monkeypatch.delenv("DASHBOARD_HOSTNAME")
    report = doctor.Report()
    doctor.check_dashboard(report)
    assert report.failures == ["api-server would refuse to start"]


def test_a_certificate_about_to_expire(doctor: ModuleType, configured: dict[str, str]) -> None:
    write_tls(Path(configured["DASHBOARD_TLS_DIR"]), make_ca(), days=10)
    report = doctor.Report()
    doctor.check_dashboard(report)
    assert report.warnings == ["the dashboard certificate expires soon"]
    assert report.failures == []


def test_the_check_is_part_of_the_run(doctor: ModuleType) -> None:
    source = (CODE / "scripts" / "doctor.py").read_text(encoding="utf-8")
    assert "    check_dashboard(r)\n" in source.split("def main()", 1)[1]
