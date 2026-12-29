"""Where the dashboard listens and what it is called (E17-S01, OQ-1).

**The decision.** Five environment variables, given to ``api-server`` and to no
other service. Every one that must be the owner's has no default: an unset name,
address or certificate directory is a refusal to start that names the variable.

==================================  ==============================================
``DASHBOARD_HOSTNAME``              the name the browser uses and the certificate
                                    carries; also WebAuthn's RP ID
``DASHBOARD_WIREGUARD_ADDRESS``     this host's address on the VPN
``DASHBOARD_TLS_DIR``               holds ``server.crt``, ``server.key``, ``ca.crt``
``DASHBOARD_WIREGUARD_INTERFACE``   the VPN interface; ``wg0`` unless set
``DASHBOARD_CONTAINER_ADDRESS``     set by compose, never by hand (``listeners.py``)
==================================  ==============================================

**The alternative rejected.** A ``dashboard:`` block in ``config/system.yaml``,
validated with everything else in ``AppConfig``. Two costs. The repository is
public, and that file is committed: the host's name and VPN address would be
published. And ``AppConfig`` is one model that every service loads, so a typing
error in the dashboard's hostname would stop ``execution-svc`` from starting -
with positions open and nothing to square them off.

**Why a hostname, when the VPN address would reach the page.** WebAuthn refuses
an IP address: "Only the domain format of host is allowed here" (WebAuthn
Level 3, 5.1.3 step 8 and its note, read 24 Dec 2026). On ``https://10.x.x.x``
a passkey can be neither registered nor used, whatever the certificate says.

**What is not configurable.** The port, the 12-hour session, the five failures
and the 15-minute lock are code. A setting that loosens a login is a way in.

**What would make this wrong.** A second dashboard host: one name, one address
and one certificate is what these five say.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from ipaddress import AddressValueError, IPv4Address, IPv4Network
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

__all__ = ["PORT", "PRIVATE_NETWORKS", "DashboardSettings", "SettingsRefusedError", "is_private"]

#: The port on the host and in the container: one number, so the origin the
#: browser reports is the origin the passkey was registered for.
PORT: Final = 8080

#: The only addresses this process will ever bind besides 127.0.0.1 (RFC 1918).
#: Listed as what is accepted: a wildcard, a public address, link-local,
#: multicast and carrier-grade NAT are refused by not being here.
PRIVATE_NETWORKS: Final = tuple(
    IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
#: At least two labels, the last starting with a letter - so never an address.
_HOSTNAME: Final = re.compile(rf"(?:{_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")
_INTERFACE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,14}")  # IFNAMSIZ - 1

_REQUIRED: Final = {
    "hostname": ("DASHBOARD_HOSTNAME", "the name the phone opens and the certificate carries"),
    "wireguard_address": ("DASHBOARD_WIREGUARD_ADDRESS", "this host's address on the VPN"),
    "tls_dir": ("DASHBOARD_TLS_DIR", "the directory holding server.crt, server.key and ca.crt"),
}
_OPTIONAL: Final = {
    "wireguard_interface": "DASHBOARD_WIREGUARD_INTERFACE",
    "container_address": "DASHBOARD_CONTAINER_ADDRESS",
}


class SettingsRefusedError(ValueError):
    """The dashboard's settings are missing or wrong. ``reasons`` names each."""

    def __init__(self, reasons: list[str]) -> None:
        self.reasons = tuple(reasons)
        super().__init__("; ".join(reasons))


def is_private(address: IPv4Address) -> bool:
    return any(address in network for network in PRIVATE_NETWORKS)


class DashboardSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    hostname: str = Field(max_length=253)
    wireguard_address: IPv4Address
    tls_dir: Path
    wireguard_interface: str = "wg0"
    #: Set only inside the container: its own address on the dashboard network.
    container_address: IPv4Address | None = None
    port: int = Field(default=PORT, ge=1024, le=65535)

    @field_validator("hostname")
    @classmethod
    def _is_a_domain(cls, value: str) -> str:
        if _HOSTNAME.fullmatch(value) is None:
            raise ValueError(
                "must be a lower-case domain name with a dot in it: WebAuthn accepts no "
                "IP address, and a bare word is not a name a certificate should carry"
            )
        return value

    @field_validator("wireguard_address", "container_address", mode="before")
    @classmethod
    def _ipv4(cls, value: object) -> object:
        if isinstance(value, str):
            try:
                return IPv4Address(value)
            except AddressValueError:
                raise ValueError("must be an IPv4 address") from None
        return value

    @field_validator("wireguard_address", "container_address")
    @classmethod
    def _private(cls, value: IPv4Address | None) -> IPv4Address | None:
        if value is not None and not is_private(value):
            raise ValueError(
                "must be a private address (10/8, 172.16/12 or 192.168/16): never a "
                "wildcard, a loopback or a public one"
            )
        return value

    @field_validator("wireguard_interface")
    @classmethod
    def _interface(cls, value: str) -> str:
        if _INTERFACE.fullmatch(value) is None:
            raise ValueError("must be a network interface name")
        return value

    @property
    def authority(self) -> str:
        """What the ``Host`` header must say."""
        return f"{self.hostname}:{self.port}"

    @property
    def origin(self) -> str:
        """The one origin the dashboard has: CSRF, CSP and WebAuthn all use it."""
        return f"https://{self.authority}"

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> DashboardSettings:
        """Read the settings, or raise naming EVERY variable that is wrong."""
        values: dict[str, str] = {}
        reasons: list[str] = []
        for name, (variable, meaning) in _REQUIRED.items():
            value = environ.get(variable, "").strip()
            if value:
                values[name] = value
            else:
                reasons.append(f"{variable} is not set ({meaning})")
        for name, variable in _OPTIONAL.items():
            if value := environ.get(variable, "").strip():
                values[name] = value
        try:
            settings = cls.model_validate(values)
        except ValidationError as exc:
            variables = {n: v for n, (v, _) in _REQUIRED.items()} | _OPTIONAL
            for error in exc.errors(include_url=False, include_input=False):
                field = str(error["loc"][0])
                if error["type"] != "missing":  # already named above
                    reasons.append(f"{variables[field]}: {error['msg']}")
            raise SettingsRefusedError(reasons) from None
        return settings
