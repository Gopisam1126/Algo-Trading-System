"""The dashboard's certificate: proved before anything listens (E17-S01, OQ-1).

**The decision.** ``DASHBOARD_TLS_DIR`` holds three files - ``server.crt``,
``server.key`` and ``ca.crt``, the certificate of the owner's private CA - and
before a socket is opened this module runs a whole TLS handshake against itself,
in memory, as a client that trusts ``ca.crt`` and nothing else and asks for
``DASHBOARD_HOSTNAME``. That checks the chain, the name, the dates, the purpose, and
that the key is the certificate's. If it fails, the process refuses with the
reason, and nothing is ever served in the clear: there is no code path that opens
a socket without the context this returns.

**The alternative rejected.** Comparing the certificate's fields one at a time.
It is a second, partial implementation of what OpenSSL does, and the field
nobody thought to compare is found on the phone, at the moment the page is
needed.

**Three things are added**, because an iPhone refuses them and OpenSSL does not
(https://support.apple.com/en-us/103769, read 24 Dec 2026; a private CA is not
excepted): a name given only in the subject, no ``extendedKeyUsage``, and more than
825 days of validity. They are the usual mistakes in a certificate made by hand.

**A CA's key must not be here.** The phone trusts the CA, so whoever holds its key
can sign a certificate for any site the phone visits. Four ways it gets here are
refused. ``openssl req -x509`` makes one self-signed certificate that is a server's
and a CA's at once; a server certificate can be made a CA by one word in a recipe
(``CA:TRUE``); one key can be used for both, whichever certificate in the directory
is that CA's; and ``ca.key`` can be copied along with the three files. A copy of the
key under another name, or elsewhere on the host, is not seen.

**TLS 1.3 only.** The clients are the owner's own phone and computer.

**What would make this wrong.** A certificate that expires while the process
runs, or whose CA does: browsers then refuse it. :meth:`Certificate.valid_at` is
asked on every heartbeat, and an expired one makes the service DEGRADED
(``service.py``). And a phone with a rule none of this knows: opening the page on
it is the owner's check (PRE_LIVE_CHECKLIST.md).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import ssl
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from algotrader.common.secrets import SecretString

__all__ = [
    "CA_FILE",
    "CERTIFICATE_FILE",
    "EXPIRY_WARNING",
    "KEY_FILE",
    "MAX_VALIDITY",
    "Certificate",
    "TlsRefusedError",
    "server_tls",
]

CERTIFICATE_FILE: Final = "server.crt"
KEY_FILE: Final = "server.key"
CA_FILE: Final = "ca.crt"
#: As DEPLOYMENT.md's recipe names it. It is refused, never read.
CA_KEY_FILE: Final = "ca.key"
#: How long before the certificate expires the log starts saying so.
EXPIRY_WARNING: Final = dt.timedelta(days=30)
#: Apple's limit, from a private CA too. See the module docstring.
MAX_VALIDITY: Final = dt.timedelta(days=825)


class TlsRefusedError(RuntimeError):
    """The dashboard has no certificate a browser would accept."""


@dataclass(frozen=True)
class Certificate:
    """A server context whose certificate has passed the handshake above."""

    context: ssl.SSLContext
    #: When the first certificate of the chain expires: usually, not always, its own.
    not_after: dt.datetime

    def valid_at(self, now: dt.datetime) -> bool:
        return now < self.not_after

    def expires_soon(self, now: dt.datetime) -> bool:
        return now >= self.not_after - EXPIRY_WARNING


def _present(tls_dir: Path) -> None:
    missing = []
    for name in (CERTIFICATE_FILE, KEY_FILE, CA_FILE):
        try:
            with (tls_dir / name).open("rb"):
                pass
        except OSError as exc:
            missing.append(f"{name} ({type(exc).__name__})")
    if missing:
        raise TlsRefusedError(f"cannot read {', '.join(missing)} in DASHBOARD_TLS_DIR")


def _open_to_everyone(mode: int, platform: str) -> bool:
    """Windows has no such bits: ``chmod`` there only sets read-only."""
    return platform != "win32" and bool(mode & stat.S_IRWXO)


def _private(key: Path) -> None:
    if _open_to_everyone(key.stat().st_mode, sys.platform):
        raise TlsRefusedError(f"{KEY_FILE} can be read by every user on this host: chmod 640 it")


def _server_context(tls_dir: Path, password: SecretString | None) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3

    def key_password() -> str:
        # Called only for an encrypted key. Without this callback OpenSSL
        # prompts on the terminal, and a service waits there forever.
        if password is None:
            raise TlsRefusedError(
                f"{KEY_FILE} is encrypted and DASHBOARD_TLS_KEY_PASSWORD is not set"
            )
        return password.reveal()

    try:
        context.load_cert_chain(
            tls_dir / CERTIFICATE_FILE, tls_dir / KEY_FILE, password=key_password
        )
    except (ssl.SSLError, ValueError) as exc:
        # OpenSSL's reason, e.g. KEY_VALUES_MISMATCH: never the file's content.
        reason = getattr(exc, "reason", None) or type(exc).__name__
        raise TlsRefusedError(
            f"{CERTIFICATE_FILE} and {KEY_FILE} cannot be used together ({reason})"
        ) from None
    return context


def _client_context(tls_dir: Path) -> ssl.SSLContext:
    """A client that trusts the owner's CA and no other - not the system's."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # verifies chain and name
    # Python would settle for the subject's common name. No browser does.
    context.hostname_checks_common_name = False
    try:
        context.load_verify_locations(cafile=tls_dir / CA_FILE)
    except ssl.SSLError as exc:
        raise TlsRefusedError(f"{CA_FILE} is not a PEM certificate ({exc.reason})") from None
    if not context.get_ca_certs():
        raise TlsRefusedError(f"{CA_FILE} holds no CA certificate (basicConstraints CA:TRUE)")
    return context


def _handshake(server: ssl.SSLContext, client: ssl.SSLContext, hostname: str) -> None:
    """Both ends of a TLS handshake, in memory. Raises if either refuses."""
    to_server, to_client = ssl.MemoryBIO(), ssl.MemoryBIO()
    ours = server.wrap_bio(to_server, to_client, server_side=True)
    theirs = client.wrap_bio(to_client, to_server, server_hostname=hostname)
    waiting = [theirs, ours]
    for _ in range(10):  # TLS 1.3 needs two passes; ten is a bound, not a count
        for end in tuple(waiting):
            try:
                end.do_handshake()
            except ssl.SSLWantReadError:
                continue
            waiting.remove(end)
        if not waiting:
            return
    raise TlsRefusedError("the certificate's own handshake did not finish")


def _same_key(one: x509.Certificate, other: x509.Certificate) -> bool:
    first, second = (
        each.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        for each in (one, other)
    )
    return first == second


def _is_ca(certificate: x509.Certificate) -> bool:
    try:
        basic = certificate.extensions.get_extension_for_class(x509.BasicConstraints)
    except x509.ExtensionNotFound:
        return False
    return basic.value.ca


def _lying_in(tls_dir: Path) -> list[Path]:
    try:
        return list(tls_dir.iterdir())
    except OSError as exc:
        raise TlsRefusedError(
            f"DASHBOARD_TLS_DIR cannot be listed ({type(exc).__name__}), so nobody can say "
            "whether the CA's private key is in it: let the service's user read the directory"
        ) from None


def _certificates(files: Sequence[Path]) -> list[x509.Certificate]:
    """Every certificate there, under whatever name. One that cannot be read is
    nothing the server uses: what it uses has been read by now."""
    found: list[x509.Certificate] = []
    for path in files:
        if path.suffix in {".crt", ".cer", ".pem"}:
            with contextlib.suppress(OSError, ValueError):
                found += x509.load_pem_x509_certificates(path.read_bytes())
    return found


def _no_ca_key_here(
    tls_dir: Path, leaf: x509.Certificate, trusted: Sequence[x509.Certificate]
) -> None:
    """``server.key`` is ``leaf``'s, which the handshake proved."""
    elsewhere = "is on this host: issue a server certificate from the CA and keep its key elsewhere"
    if leaf in trusted:
        raise TlsRefusedError(
            f"{CERTIFICATE_FILE} is the CA certificate itself, so the CA's private key {elsewhere}"
        )
    if _is_ca(leaf):
        raise TlsRefusedError(
            f"{CERTIFICATE_FILE} may sign other certificates, for any site the phone visits, and "
            "its key is on this host: issue it with basicConstraints=CA:FALSE"
        )
    files = _lying_in(tls_dir)
    if any(_is_ca(other) and _same_key(leaf, other) for other in _certificates(files)):
        raise TlsRefusedError(
            f"{KEY_FILE} is the key of a CA certificate too, so the CA's private key {elsewhere}"
        )
    # By its name. openssl writes a key for its owner alone, so this service could not
    # open it, and the folder that was copied whole looked like one without it.
    if any(path.name.lower() == CA_KEY_FILE for path in files):
        raise TlsRefusedError(
            f"{CA_KEY_FILE} is in DASHBOARD_TLS_DIR: whoever has it can sign a page the phone "
            "will believe. Move it off this host, and make a new CA if anyone else could have "
            "read it"
        )


def _as_a_phone_would(leaf: x509.Certificate) -> None:
    """What an iPhone refuses in a certificate OpenSSL has just accepted."""
    try:
        # Present is enough: the handshake refused one that does not list serverAuth.
        leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage)
    except x509.ExtensionNotFound:
        raise TlsRefusedError(
            f"{CERTIFICATE_FILE} says nothing about its purpose, and an iPhone refuses it: "
            "issue it with extendedKeyUsage=serverAuth"
        ) from None
    validity = leaf.not_valid_after_utc - leaf.not_valid_before_utc
    if validity > MAX_VALIDITY:
        raise TlsRefusedError(
            f"{CERTIFICATE_FILE} is valid for {validity.days} days, and an iPhone refuses more "
            f"than {MAX_VALIDITY.days}"
        )


def server_tls(tls_dir: Path, hostname: str, password: SecretString | None) -> Certificate:
    """The one way to get a server context: from a certificate that was accepted."""
    _present(tls_dir)
    _private(tls_dir / KEY_FILE)
    server = _server_context(tls_dir, password)
    client = _client_context(tls_dir)
    try:
        _handshake(server, client, hostname)
    except ssl.SSLCertVerificationError as exc:
        raise TlsRefusedError(
            f"a browser that trusts {CA_FILE} would refuse {CERTIFICATE_FILE} for {hostname}: "
            f"{exc.verify_message}"
        ) from None
    except ssl.SSLError as exc:
        raise TlsRefusedError(f"the certificate's own handshake failed ({exc.reason})") from None
    served, trusted = (
        x509.load_pem_x509_certificates((tls_dir / name).read_bytes())
        for name in (CERTIFICATE_FILE, CA_FILE)
    )
    leaf = served[0]
    _no_ca_key_here(tls_dir, leaf, trusted)
    _as_a_phone_would(leaf)
    issuers = {certificate.issuer for certificate in served}
    chain = [*served, *(authority for authority in trusted if authority.subject in issuers)]
    return Certificate(server, min(one.not_valid_after_utc for one in chain))
