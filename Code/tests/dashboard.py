"""What the dashboard's tests need to be on the other side of it (E17-S01).

* :class:`Authenticator` - a passkey in software. It makes real key pairs, real
  CBOR and real signatures, laid out as WebAuthn Level 3 section 6 says, so the
  server's verification runs for real. Each thing an attacker could get wrong is
  an argument.
* :func:`make_ca` and friends - a private CA, made anew for each run. No key is
  ever stored in the repository.
* :class:`Site` - the gate, the pages and the login over a real database.
* :class:`Cable` - the network in front of a datastore, to pull out or go quiet.
* :class:`Browser` - cookies kept and dropped as a browser does, over either
  transport: :func:`in_process` calls the ASGI application, :func:`over_tls`
  opens a real TLS connection that trusts only the CA it is given.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import ssl
from base64 import b32encode, urlsafe_b64encode
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import cbor2
import psycopg
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from algotrader.api.app import build_app
from algotrader.api.assets import load_assets
from algotrader.api.gate import CSRF_HEADER, LOGIN_COOKIE, SESSION_COOKIE
from algotrader.api.keyring import Keyring
from algotrader.api.login import Login
from algotrader.api.passkeys import RelyingParty
from algotrader.api.settings import DashboardSettings
from algotrader.api.totp import STEP_SECONDS, code_at
from algotrader.common.audit import AuditEntry
from algotrader.common.audit_ahead import AheadWriter, Intent, in_doubt
from algotrader.common.secrets import SecretString

#: A name nobody can register: RFC 6761 keeps .test for this.
HOSTNAME = "dash.example.test"
#: 24 Dec 2026, 08:00 IST: a trading day's morning.
MORNING = dt.datetime(2026, 12, 24, 2, 30, tzinfo=dt.UTC)


def fresh_seed() -> SecretString:
    return SecretString(b32encode(os.urandom(20)).decode(), name="DASHBOARD_TOTP_SECRET")


def fresh_key() -> SecretString:
    return SecretString(secrets.token_urlsafe(32), name="DASHBOARD_SESSION_SECRET")


class Clock:
    """The time the service is told it is."""

    def __init__(self, now: dt.datetime = MORNING) -> None:
        self.now = now

    def __call__(self) -> dt.datetime:
        return self.now

    def advance(self, **by: float) -> None:
        self.now += dt.timedelta(**by)


def totp_now(seed: SecretString, clock: Callable[[], dt.datetime], *, steps: int = 0) -> str:
    """What the authenticator app shows, ``steps`` time steps from now."""
    return code_at(seed, int(clock().timestamp()) // STEP_SECONDS + steps)


def wrong_code(seed: SecretString, clock: Callable[[], dt.datetime]) -> str:
    """Six digits that no step near now produces."""
    near = {totp_now(seed, clock, steps=s) for s in range(-3, 4)}
    return next(c for c in (f"{n:06d}" for n in range(100)) if c not in near)


# -- a passkey ---------------------------------------------------------------


def _b64(raw: bytes) -> str:
    return urlsafe_b64encode(raw).rstrip(b"=").decode()


@dataclass
class Authenticator:
    """One passkey on one device. ``counts=False`` reports zero, as synced ones do."""

    origin: str
    counts: bool = True
    key: ec.EllipticCurvePrivateKey = field(
        default_factory=lambda: ec.generate_private_key(ec.SECP256R1())
    )
    credential_id: bytes = field(default_factory=lambda: os.urandom(32))
    count: int = 0
    rp_id: str = ""

    def _client_data(self, kind: str, challenge: str, origin: str | None, cross: bool) -> bytes:
        return json.dumps(
            {
                "type": kind,
                "challenge": challenge,
                "origin": origin or self.origin,
                "crossOrigin": cross,
            }
        ).encode()

    def _flags(self, *, verified: bool, attested: bool) -> bytes:
        return bytes([0x01 | (0x04 if verified else 0) | (0x40 if attested else 0)])

    def cose_key(self) -> bytes:
        point = self.key.public_key().public_numbers()
        return cbor2.dumps(
            {1: 2, 3: -7, -1: 1, -2: point.x.to_bytes(32, "big"), -3: point.y.to_bytes(32, "big")}
        )

    def register(
        self,
        options: Mapping[str, Any],
        *,
        origin: str | None = None,
        cross_origin: bool = False,
        verified: bool = True,
        rp_id: str | None = None,
    ) -> dict[str, Any]:
        """Answer ``navigator.credentials.create`` (WebAuthn 7.1)."""
        self.rp_id = options["rp"]["id"]
        data = (
            hashlib.sha256((rp_id or self.rp_id).encode()).digest()
            + self._flags(verified=verified, attested=True)
            + self.count.to_bytes(4, "big")
            + bytes(16)  # aaguid
            + len(self.credential_id).to_bytes(2, "big")
            + self.credential_id
            + self.cose_key()
        )
        return self._credential(
            clientDataJSON=self._client_data(
                "webauthn.create", options["challenge"], origin, cross_origin
            ),
            attestationObject=cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data}),
        )

    def sign(
        self,
        options: Mapping[str, Any],
        *,
        origin: str | None = None,
        cross_origin: bool = False,
        verified: bool = True,
        rp_id: str | None = None,
        challenge: str | None = None,
        count: int | None = None,
        user_handle: bytes = b"dashboard-owner",
        key: ec.EllipticCurvePrivateKey | None = None,
    ) -> dict[str, Any]:
        """Answer ``navigator.credentials.get`` (WebAuthn 7.2)."""
        if self.counts:
            self.count += 1
        client_data = self._client_data(
            "webauthn.get", challenge or options["challenge"], origin, cross_origin
        )
        data = (
            hashlib.sha256((rp_id or options["rpId"]).encode()).digest()
            + self._flags(verified=verified, attested=False)
            + (self.count if count is None else count).to_bytes(4, "big")
        )
        signature = (key or self.key).sign(
            data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256())
        )
        return self._credential(
            clientDataJSON=client_data,
            authenticatorData=data,
            signature=signature,
            userHandle=user_handle,
        )

    def _credential(self, **response: bytes) -> dict[str, Any]:
        return {
            "id": _b64(self.credential_id),
            "rawId": _b64(self.credential_id),
            "type": "public-key",
            "response": {name: _b64(value) for name, value in response.items()},
        }


# -- a certificate -----------------------------------------------------------


@dataclass(frozen=True)
class Authority:
    key: ec.EllipticCurvePrivateKey
    certificate: x509.Certificate


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def make_ca(name: str = "test CA", *, is_ca: bool = True, days: float = 400) -> Authority:
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(_name(name))
        .issuer_name(_name(name))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=400))
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return Authority(key, certificate)


def write_tls(
    directory: Path,
    ca: Authority,
    *,
    hostname: str = HOSTNAME,
    days: float = 90,
    age: float = 200,
    purpose: x509.ObjectIdentifier | None = ExtendedKeyUsageOID.SERVER_AUTH,
    named_in_san: bool = True,
    key_password: str | None = None,
    trusted: Authority | None = None,
    is_ca: bool = False,
    key: ec.EllipticCurvePrivateKey | None = None,
) -> Path:
    """``server.crt``, ``server.key`` and ``ca.crt``, as an owner would lay them out."""
    key = key or ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(hostname))
        .issuer_name(ca.certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=age))
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.key.public_key()), critical=False
        )
    )
    if named_in_san:
        names = x509.SubjectAlternativeName([x509.DNSName(hostname)])
        builder = builder.add_extension(names, critical=False)
    if purpose is not None:
        builder = builder.add_extension(x509.ExtendedKeyUsage([purpose]), critical=False)
    certificate = builder.sign(ca.key, hashes.SHA256())
    directory.mkdir(parents=True, exist_ok=True)
    write_key(directory / "server.key", key, key_password)
    pem = serialization.Encoding.PEM
    (directory / "server.crt").write_bytes(certificate.public_bytes(pem))
    (directory / "ca.crt").write_bytes((trusted or ca).certificate.public_bytes(pem))
    return directory


def write_key(path: Path, key: ec.EllipticCurvePrivateKey, password: str | None = None) -> None:
    encryption: serialization.KeySerializationEncryption = serialization.NoEncryption()
    if password is not None:
        encryption = serialization.BestAvailableEncryption(password.encode())
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption)
    )
    path.chmod(0o600)


# -- a browser ---------------------------------------------------------------


@dataclass(frozen=True)
class Reply:
    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes

    def header(self, name: str) -> str | None:
        return next((v for n, v in self.headers if n.lower() == name.lower()), None)

    def all(self, name: str) -> list[str]:
        return [v for n, v in self.headers if n.lower() == name.lower()]

    @property
    def text(self) -> str:
        return self.body.decode()

    def json(self) -> Any:
        return json.loads(self.body)


Send = Callable[[str, str, dict[str, str], bytes], Awaitable[Reply]]


def in_process(
    app: Any, *, scheme: str = "https", client: str = "10.8.0.2", whole: bool = True
) -> Send:
    """Call the ASGI application as uvicorn does. Not ``whole``: the client leaves mid-body."""

    async def send(method: str, path: str, headers: dict[str, str], body: bytes) -> Reply:
        plain, _, query = path.partition("?")
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": scheme,
            "path": plain,
            "raw_path": plain.encode(),
            "query_string": query.encode(),
            "root_path": "",
            "headers": [(n.lower().encode(), v.encode()) for n, v in headers.items()],
            "client": (client, 50000),
            "server": ("10.8.0.1", 8080),
        }
        messages: list[Mapping[str, Any]] = []
        incoming = [{"type": "http.request", "body": body, "more_body": not whole}]

        async def receive() -> Any:
            return incoming.pop(0) if incoming else {"type": "http.disconnect"}

        async def collect(message: Any) -> None:
            messages.append(message)

        await app(scope, receive, collect)
        start = messages[0]
        starts = [m for m in messages if m["type"] == "http.response.start"]
        assert starts == [start], "one request has one answer: uvicorn refuses a second"
        return Reply(
            start["status"],
            tuple((n.decode(), v.decode()) for n, v in start["headers"]),
            b"".join(m.get("body", b"") for m in messages[1:]),
        )

    return send


class _ToLoopback(http.client.HTTPSConnection):
    """Resolves the dashboard's name to 127.0.0.1, as a phone's DNS would to the VPN.

    The name still goes into SNI, the certificate check and the ``Host`` header.
    """

    def connect(self) -> None:
        import socket

        raw = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        self.sock = self._context.wrap_socket(  # type: ignore[attr-defined]
            raw, server_hostname=self.host
        )


def over_tls(hostname: str, port: int, ca_file: Path) -> Send:
    """A real connection per request, trusting the private CA and nothing else."""
    context = ssl.create_default_context(cafile=str(ca_file))

    def blocking(method: str, path: str, headers: dict[str, str], body: bytes) -> Reply:
        connection = _ToLoopback(hostname, port, context=context, timeout=15)
        try:
            connection.request(method, path, body=body or None, headers=headers)
            answer = connection.getresponse()
            return Reply(answer.status, tuple(answer.getheaders()), answer.read())
        finally:
            connection.close()

    async def send(method: str, path: str, headers: dict[str, str], body: bytes) -> Reply:
        return await asyncio.to_thread(blocking, method, path, headers, body)

    return send


class Browser:
    """One browser: its cookies, and the CSRF token of the page it is on."""

    def __init__(self, send: Send, *, authority: str) -> None:
        self._send = send
        self._authority = authority
        self.cookies: dict[str, str] = {}
        self.csrf: str | None = None

    async def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes = b"",
    ) -> Reply:
        sent = {"Host": self._authority}
        if self.cookies:
            sent["Cookie"] = "; ".join(f"{n}={v}" for n, v in self.cookies.items())
        reply = await self._send(method, path, {**sent, **(headers or {})}, body)
        for cookie in reply.all("set-cookie"):
            self._keep(cookie)
        if found := re.search(r'<meta name="csrf-token" content="([^"]+)">', _text_of(reply)):
            self.csrf = found.group(1)
        return reply

    def _keep(self, cookie: str) -> None:
        first, *attributes = [part.strip() for part in cookie.split(";")]
        name, _, value = first.partition("=")
        named = {a.partition("=")[0].lower(): a.partition("=")[2] for a in attributes}
        # What a browser does with a __Host- cookie that breaks the rules: nothing.
        if name.startswith("__Host-") and (
            "secure" not in named or named.get("path") != "/" or "domain" in named
        ):
            return
        if named.get("max-age") == "0":
            self.cookies.pop(name, None)
        else:
            self.cookies[name] = value

    async def get(self, path: str, **headers: str) -> Reply:
        return await self.request("GET", path, headers=headers)

    async def post(self, path: str, body: bytes, kind: str) -> Reply:
        headers = {
            "Content-Type": kind,
            "Content-Length": str(len(body)),
            "Origin": f"https://{self._authority}",
        }
        if self.csrf is not None:
            headers[CSRF_HEADER] = self.csrf
        return await self.request("POST", path, headers=headers, body=body)

    async def post_form(self, path: str, **fields: str) -> Reply:
        return await self.post(
            path, urlencode(fields).encode(), "application/x-www-form-urlencoded"
        )

    async def post_json(self, path: str, value: Any) -> Reply:
        return await self.post(path, json.dumps(value).encode(), "application/json")

    @property
    def signed_in(self) -> bool:
        return SESSION_COOKIE in self.cookies

    async def open_login(self) -> Reply:
        reply = await self.get("/login")
        assert LOGIN_COOKIE in self.cookies or reply.status != 200
        return reply

    async def sign_in_with_code(self, code: str) -> Reply:
        await self.open_login()
        return await self.post_form("/login/totp", code=code)

    async def sign_in_with_passkey(self, passkey: Authenticator, **wrong: Any) -> Reply:
        await self.open_login()
        options = (await self.post_json("/login/passkey/options", {})).json()
        return await self.post_json("/login/passkey", passkey.sign(options, **wrong))

    async def add_passkey(self, passkey: Authenticator, code: str, label: str) -> Reply:
        """From a signed-in browser, with a code minted on the host."""
        assert (await self.get("/passkeys")).status == 200
        asked = await self.post_json("/passkeys/options", {"code": code, "label": label})
        if asked.status != 200:
            return asked
        return await self.post_json(
            "/passkeys",
            {"code": code, "label": label, "credential": passkey.register(asked.json())},
        )


def _text_of(reply: Reply) -> str:
    kind = reply.header("content-type") or ""
    return reply.text if kind.startswith("text/html") else ""


# -- the whole thing, over a database -----------------------------------------


class Records(AheadWriter):
    """What the login hands over to be recorded, kept in a list."""

    def __init__(self) -> None:
        self.entries: list[AuditEntry] = []

    def intend(self, entries: Sequence[AuditEntry]) -> Intent:
        return Intent(tuple((entry, None) for entry in entries))

    def settle(self, intent: Intent, *, done: bool) -> None:
        self.entries += [entry if done else in_doubt(entry) for entry, _ in intent.kept]

    async def land(self) -> bool:
        return True


class Site:
    """The login, the pages and the gate over a real database: one process's worth.

    Build a second one on the same ``factory``, ``seed`` and ``key`` and it is the
    same service restarted, or a second copy of it.
    """

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        *,
        clock: Clock,
        seed: SecretString,
        key: SecretString,
        audit: AheadWriter | None = None,
        monotonic: Callable[[], float] | None = None,
        port: int = 8080,
    ) -> None:
        self.settings = DashboardSettings(
            hostname=HOSTNAME,
            wireguard_address=IPv4Address("10.8.0.1"),
            tls_dir=Path("unused"),
            port=port,
        )
        self.clock = clock
        self.seed = seed
        records = Records()
        self.records = records.entries
        self.keyring = Keyring(key)
        self.login = Login(
            factory,
            keyring=self.keyring,
            totp_secret=seed,
            relying_party=RelyingParty(hostname=HOSTNAME, origin=self.settings.origin),
            audit=audit or records,
            clock=clock,
            monotonic=monotonic or (lambda: clock().timestamp()),
        )
        self.gate, _ = build_app(
            self.login, settings=self.settings, keyring=self.keyring, assets=load_assets()
        )

    def browser(self) -> Browser:
        return Browser(in_process(self.gate), authority=self.settings.authority)

    def passkey(self, **facts: Any) -> Authenticator:
        return Authenticator(self.settings.origin, **facts)

    def code(self, *, steps: int = 0) -> str:
        return totp_now(self.seed, self.clock, steps=steps)

    async def owner(self) -> Browser:
        """A browser signed in with the code, half a minute later than before."""
        self.clock.advance(seconds=30)
        browser = self.browser()
        reply = await browser.sign_in_with_code(self.code())
        assert reply.status == 204, reply.text
        return browser

    async def enrolled(self, **facts: Any) -> Authenticator:
        """A passkey registered the way the owner does it."""
        passkey = self.passkey(**facts)
        code = (await self.login.mint_enrolment_code()).reveal()
        reply = await (await self.owner()).add_passkey(passkey, code, "phone")
        assert reply.status == 204, reply.text
        return passkey


@dataclass(eq=False)
class _Line:
    """One connection through the cable. ``dead``: both ends think it is open."""

    dead: bool = False
    client_left: bool = False


class Cable:
    """The network between the service and one datastore. It can be pulled out, or
    go quiet: a connection stays open and nothing more is carried, which is what a
    host that slept or a lost route leaves behind."""

    def __init__(self, url: str) -> None:
        parts = urlsplit(url)
        assert parts.hostname is not None and parts.port is not None
        self._to = (parts.hostname, parts.port)
        self._server: asyncio.Server | None = None
        self._open: dict[asyncio.StreamWriter, _Line] = {}
        self._quiet = False
        #: The server carries out the next COMMIT, and its answer is lost.
        self.lose_a_commit = False
        self.lines: list[_Line] = []
        self.port = free_port()
        self.url = url.replace(f"{parts.hostname}:{parts.port}", f"127.0.0.1:{self.port}")
        assert self.url != url

    async def plug(self) -> None:
        self._quiet = False
        if self._server is None:
            self._server = await asyncio.start_server(self._carry, "127.0.0.1", self.port)

    async def pull(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for writer in tuple(self._open):
            writer.close()
        await asyncio.sleep(0.05)

    def kill_open(self) -> int:
        """What is open now carries nothing more. A new connection is healthy."""
        alive = {line for line in self._open.values() if not line.dead}
        for line in alive:
            line.dead = True
        return len(alive)

    def silence(self) -> None:
        """Everything is accepted and nothing is answered."""
        self.kill_open()
        self._quiet = True

    async def _carry(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = _Line(dead=self._quiet)
        self.lines.append(line)
        far_reader, far_writer = await asyncio.open_connection(*self._to)
        self._open |= {writer: line, far_writer: line}

        async def copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            with contextlib.suppress(OSError):
                while data := await source.read(65536):
                    if not line.dead:
                        sink.write(data)
                        await sink.drain()
                    if self.lose_a_commit and source is reader and b"COMMIT" in data:
                        self.lose_a_commit, line.dead = False, True
            line.client_left |= source is reader
            if not line.dead:  # nor is the far end told that this one has gone
                sink.close()

        await asyncio.gather(copy(reader, far_writer), copy(far_reader, writer))
        for end in (writer, far_writer):
            del self._open[end]


def free_port() -> int:
    """One to listen on later. The kernel gives ports of this range to nobody by
    itself (Linux starts at 32768, Windows at 49152); one that it chose could go to
    another program's outgoing connection before the test takes it. Not ``random``:
    pytest-randomly seeds that alike in every worker."""
    while True:
        port = 20_000 + secrets.randbelow(12_000)
        with socket.socket() as probe, contextlib.suppress(OSError):
            probe.bind(("127.0.0.1", port))
            return port


def reset_login_tables(owner_url: str) -> None:
    """As the migration leaves them. Needs the owner: a service may not."""
    with psycopg.connect(owner_url.replace("postgresql+psycopg://", "postgresql://")) as conn:
        conn.execute(
            "TRUNCATE dashboard_login_guard, dashboard_session, dashboard_passkey,"
            " dashboard_enrolment"
        )
        conn.execute("INSERT INTO dashboard_login_guard (id, failures) VALUES (1, 0)")
        conn.commit()
