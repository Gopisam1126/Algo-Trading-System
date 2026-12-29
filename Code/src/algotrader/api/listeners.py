"""The sockets the dashboard opens, and the ones it never can (E17-S01, AC1).

The dashboard is reachable from the host itself and from the VPN, and from
nowhere else. How that is held differs between the two ways it runs, and one part
of it only the host can hold.

**Run directly on the host.** This process opens two sockets, 127.0.0.1 and the
WireGuard address, and no other. "WireGuard address" is checked, not believed:
the configured interface must exist, the kernel must call it a WireGuard device
(``DEVTYPE=wireguard`` in ``/sys/class/net/<name>/uevent``), and the address must
be the one it holds. A private address alone proves nothing - a cloud host's own
network card holds one, and the provider maps the public address onto it, so
binding it would publish the login page to the internet. Where the kernel cannot
be asked (Windows, macOS) the answer is a refusal.

**Run in the container.** A container's 127.0.0.1 is its own, so nothing outside
can reach a socket there; the host's side is opened by Docker, from compose's
``ports:``. So the guarantee is held in two places:

* on the host, compose publishes on ``127.0.0.1`` and on
  ``${DASHBOARD_WIREGUARD_ADDRESS}`` and names no other address. Docker then
  listens on exactly those two. The same variable reaches this process, which
  refuses to start on a value that is not private - so a wildcard typed there
  is a published port with nothing behind it;
* in here, the process binds one address: its own on the ``dashboard`` network,
  which compose fixes and passes in ``DASHBOARD_CONTAINER_ADDRESS``. Not
  ``0.0.0.0``: the container is also on ``core``, and the other services there
  have no business with the login page.

What the container cannot check is which device holds the VPN address on the host:
with the network card's own private address typed there, compose publishes the page
on that card and this process starts. ``scripts/doctor.py`` asks the host, and fails
in every mode; nothing runs it before a start. The port scan from outside is the
owner's (PRE_LIVE_CHECKLIST.md). If both are missed the gate still refuses, and
logs, every request whose sender has a public address (``gate.py``) - for as long as
Docker hands that address on, which it does not on Docker Desktop.

**What only the host can hold.** Linux answers for any of its addresses on any of
its network cards. A machine on the host's own network segment that sends the VPN
address to the host's card gets the login page without the VPN, on a direct run
and through Docker alike (both tried, 27 Dec 2026). The internet cannot: nobody
routes a private address. One rule in the WireGuard configuration drops it, and
DEPLOYMENT.md section 6 has it.

**The alternatives rejected.** Bind ``0.0.0.0`` and rely on the firewall: one rule
flushed by an upgrade, or bypassed by Docker's own, and the page is public.
:class:`Listener` cannot hold a wildcard at all. Or tie the socket to the
interface (``SO_BINDTODEVICE``), which does keep the neighbour out: tried, and
after the VPN restarted it heard nothing more and reported nothing, because the
interface that came back was a new one. Docker forwards past it in any case.

**What would make this wrong.** Several IPv4 addresses on the WireGuard
interface (the kernel answers with the first, and a different one is refused),
or a userspace WireGuard, whose device is a plain ``tun``.
"""

from __future__ import annotations

import contextlib
import socket
import struct
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path
from typing import Final, Protocol

from algotrader.api.settings import DashboardSettings, is_private

__all__ = [
    "LOOPBACK",
    "Host",
    "HostFacts",
    "ListenRefusedError",
    "Listener",
    "open_listeners",
    "plan_listeners",
]

LOOPBACK: Final = IPv4Address("127.0.0.1")
_BACKLOG: Final = 64
_SIOCGIFADDR: Final = 0x8915  # linux/sockios.h: an interface's IPv4 address


class ListenRefusedError(RuntimeError):
    """Listening would break the guarantee, or could not be shown to keep it."""


@dataclass(frozen=True)
class Listener:
    """One address and port. Holding one proves it is loopback or private."""

    address: IPv4Address
    port: int

    def __post_init__(self) -> None:
        if self.address != LOOPBACK and not is_private(self.address):
            raise ListenRefusedError(
                f"{self.address} is neither 127.0.0.1 nor a private address; refusing to listen"
            )


class HostFacts(Protocol):
    def in_container(self) -> bool: ...

    def wireguard_address(self, interface: str) -> IPv4Address:
        """The address a WireGuard ``interface`` holds; raises if it is not one."""
        ...


class Host:
    """What the running kernel says. ``root`` is ``/`` except in a test."""

    def __init__(self, root: Path = Path("/")) -> None:
        self._root = root

    def in_container(self) -> bool:
        return (self._root / ".dockerenv").exists()

    def wireguard_address(self, interface: str) -> IPv4Address:
        uevent = self._root / "sys" / "class" / "net" / interface / "uevent"
        try:
            lines = uevent.read_text(encoding="utf-8").splitlines()
        except OSError:
            raise ListenRefusedError(
                f"no network interface {interface} to be found on this host: is WireGuard up?"
            ) from None
        if "DEVTYPE=wireguard" not in lines:
            raise ListenRefusedError(f"{interface} is not a WireGuard interface")
        address = _interface_address(interface)
        if address is None:
            raise ListenRefusedError(f"{interface} holds no IPv4 address that can be read")
        return address

    def on_another_card(self, address: IPv4Address) -> bool:
        """Whether this host answers for ``address`` and no WireGuard device holds it.

        For ``scripts/doctor.py``: from inside a container it cannot be known. ``False``
        where the kernel cannot be asked, too.
        """
        try:
            interfaces = [one.name for one in (self._root / "sys/class/net").iterdir()]
        except OSError:
            return False
        for interface in interfaces:
            with contextlib.suppress(ListenRefusedError):
                if self.wireguard_address(interface) == address:
                    return False
        return _is_ours(address)


def _is_ours(address: IPv4Address) -> bool:
    """Whether a socket can be bound to it, which finds a card's second address too."""
    with socket.socket() as probe:
        try:
            probe.bind((str(address), 0))
        except OSError:
            return False
    return True


def _interface_address(interface: str) -> IPv4Address | None:
    """The interface's IPv4 address, or ``None`` where it cannot be asked."""
    packed: bytes | None = None
    # Positive, not an early return: mypy narrows on sys.platform, and the rest
    # of the function would read as unreachable (common/db/eventloop.py).
    if sys.platform == "linux":
        import fcntl

        request = struct.pack("256s", interface.encode("ascii")[:15])
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                packed = fcntl.ioctl(probe.fileno(), _SIOCGIFADDR, request)[20:24]
            except OSError:
                packed = None
    return None if packed is None else IPv4Address(packed)


def plan_listeners(settings: DashboardSettings, host: HostFacts) -> tuple[Listener, ...]:
    """The sockets this process may open, or :class:`ListenRefusedError`."""
    inside = host.in_container()
    if settings.container_address is not None:
        if not inside:
            raise ListenRefusedError(
                "DASHBOARD_CONTAINER_ADDRESS is set and this is not a container: only "
                "compose sets it, beside the ports it publishes"
            )
        return (Listener(settings.container_address, settings.port),)
    if inside:
        raise ListenRefusedError(
            "inside a container and DASHBOARD_CONTAINER_ADDRESS is not set: a container's "
            "own 127.0.0.1 cannot be reached, and nothing else may be bound"
        )
    held = host.wireguard_address(settings.wireguard_interface)
    if held != settings.wireguard_address:
        raise ListenRefusedError(
            f"DASHBOARD_WIREGUARD_ADDRESS is {settings.wireguard_address} and "
            f"{settings.wireguard_interface} holds {held}"
        )
    return (Listener(LOOPBACK, settings.port), Listener(held, settings.port))


def open_listeners(listeners: Sequence[Listener]) -> list[socket.socket]:
    """Bind and listen on every one, or on none of them."""
    if not listeners:
        raise ListenRefusedError("nothing to listen on")
    opened: list[socket.socket] = []
    try:
        for listener in listeners:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            opened.append(sock)
            if sys.platform == "win32":
                # Windows' SO_REUSEADDR lets another process take the port over.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((str(listener.address), listener.port))
            sock.listen(_BACKLOG)
            sock.setblocking(False)
    except OSError as exc:
        for sock in opened:
            sock.close()
        raise ListenRefusedError(
            f"could not listen on {listener.address}:{listener.port} ({type(exc).__name__}: "
            f"{exc.strerror})"
        ) from None
    return opened
