"""The certificate is proved before anything listens, or nothing does (E17-S01, AC1).

Every certificate here is made by this run: no key is stored in the repository.
"""

from __future__ import annotations

import datetime as dt
import ssl
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtendedKeyUsageOID

from algotrader.api import tls as module
from algotrader.api.tls import Certificate, TlsRefusedError, _open_to_everyone, server_tls
from algotrader.common.secrets import SecretString
from tests.dashboard import HOSTNAME, make_ca, write_key, write_tls


def _refused(directory: Path, said: str, password: SecretString | None = None) -> str:
    with pytest.raises(TlsRefusedError, match=said) as refused:
        server_tls(directory, HOSTNAME, password)
    assert "PRIVATE KEY" not in str(refused.value)
    return str(refused.value)


def test_control_a_good_certificate_is_accepted(tmp_path: Path) -> None:
    certificate = server_tls(write_tls(tmp_path, make_ca(), days=90), HOSTNAME, None)
    assert certificate.context.minimum_version is ssl.TLSVersion.TLSv1_3
    left = certificate.not_after - dt.datetime.now(dt.UTC)
    assert dt.timedelta(days=89) < left < dt.timedelta(days=91)


@pytest.mark.parametrize("name", ["server.crt", "server.key", "ca.crt"])
def test_a_missing_file_is_named(tmp_path: Path, name: str) -> None:
    write_tls(tmp_path, make_ca())
    (tmp_path / name).unlink()
    _refused(tmp_path, rf"cannot read {name} \(FileNotFoundError\)")


def test_a_missing_directory_names_all_three(tmp_path: Path) -> None:
    said = _refused(tmp_path / "nowhere", "cannot read")
    assert all(name in said for name in ("server.crt", "server.key", "ca.crt"))


@pytest.mark.parametrize("name", ["server.crt", "server.key", "ca.crt"])
def test_a_file_that_is_not_pem(tmp_path: Path, name: str) -> None:
    write_tls(tmp_path, make_ca())
    (tmp_path / name).write_text("not a certificate\n", encoding="utf-8")
    _refused(tmp_path, "ca.crt is not a PEM" if name == "ca.crt" else "cannot be used together")


def test_another_certificates_key(tmp_path: Path) -> None:
    write_tls(tmp_path, make_ca())
    write_key(tmp_path / "server.key", make_ca("other").key)
    _refused(tmp_path, r"cannot be used together \(KEY_VALUES_MISMATCH\)")


def test_a_certificate_for_another_name(tmp_path: Path) -> None:
    write_tls(tmp_path, make_ca(), hostname="other.example.test")
    _refused(tmp_path, f"would refuse server.crt for {HOSTNAME}: Hostname mismatch")


def test_an_expired_certificate(tmp_path: Path) -> None:
    write_tls(tmp_path, make_ca(), days=-1)
    _refused(tmp_path, "certificate has expired")


def test_a_certificate_from_another_ca(tmp_path: Path) -> None:
    write_tls(tmp_path, make_ca("one"), trusted=make_ca("two"))
    _refused(tmp_path, "would refuse server.crt")


def test_a_certificate_that_is_not_for_a_server(tmp_path: Path) -> None:
    write_tls(tmp_path, make_ca(), purpose=ExtendedKeyUsageOID.CLIENT_AUTH)
    _refused(tmp_path, "would refuse server.crt")


class TestWhatAnIphoneRefusesAndOpensslDoesNotMind:
    """https://support.apple.com/en-us/103769, read 24 Dec 2026: for every TLS
    server certificate, one from a private CA included. The three mistakes a
    certificate made by hand usually has, and each is found on the phone."""

    def test_a_name_that_is_only_in_the_subject(self, tmp_path: Path) -> None:
        write_tls(tmp_path, make_ca(), named_in_san=False)
        _refused(tmp_path, f"would refuse server.crt for {HOSTNAME}")

    def test_no_stated_purpose(self, tmp_path: Path) -> None:
        write_tls(tmp_path, make_ca(), purpose=None)
        _refused(tmp_path, "says nothing about its purpose.*extendedKeyUsage=serverAuth")

    def test_more_than_825_days(self, tmp_path: Path) -> None:
        write_tls(tmp_path, make_ca(), age=1, days=825)
        _refused(tmp_path, "valid for 826 days, and an iPhone refuses more than 825")

    def test_control_825_days_exactly(self, tmp_path: Path) -> None:
        server_tls(write_tls(tmp_path, make_ca(), age=1, days=824), HOSTNAME, None)


def test_a_ca_that_expires_first_ends_the_certificate(tmp_path: Path) -> None:
    """``openssl req -x509`` without ``-days`` makes a CA good for 30 days. Every
    certificate under it dies with it, whatever its own date says."""
    certificate = server_tls(write_tls(tmp_path, make_ca(days=30), days=90), HOSTNAME, None)
    left = certificate.not_after - dt.datetime.now(dt.UTC)
    assert dt.timedelta(days=29) < left < dt.timedelta(days=31)


def test_a_ca_file_that_is_not_a_ca(tmp_path: Path) -> None:
    write_tls(tmp_path, make_ca(is_ca=False))
    _refused(tmp_path, "holds no CA certificate|would refuse server.crt")


def test_the_ca_certificate_used_as_the_servers(tmp_path: Path) -> None:
    """``openssl req -x509 -addext subjectAltName=...``: it works in a browser,
    and puts the key that can sign for ANY site on the server."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOSTNAME)])
    both = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOSTNAME)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    ).public_bytes(serialization.Encoding.PEM)
    write_key(tmp_path / "server.key", key)
    (tmp_path / "server.crt").write_bytes(both)
    (tmp_path / "ca.crt").write_bytes(both)
    _refused(tmp_path, "is the CA certificate itself")


class TestACasKeyOnTheServer:
    """The phone trusts whatever that key signs, for any site."""

    def test_a_server_certificate_that_is_a_ca(self, tmp_path: Path) -> None:
        write_tls(tmp_path, make_ca(), is_ca=True)
        _refused(tmp_path, "may sign other certificates.*basicConstraints=CA:FALSE")

    def test_one_key_for_both(self, tmp_path: Path) -> None:
        ca = make_ca()
        write_tls(tmp_path, ca, key=ca.key)
        _refused(tmp_path, "server.key is the key of a CA certificate too")

    def test_one_key_with_a_ca_that_did_not_sign_it(self, tmp_path: Path) -> None:
        """The file may hold more than one: the phone trusts them all."""
        signed, another = make_ca("one"), make_ca("two")
        write_tls(tmp_path, signed, key=another.key)
        with (tmp_path / "ca.crt").open("ab") as trusted:
            trusted.write(another.certificate.public_bytes(serialization.Encoding.PEM))
        _refused(tmp_path, "server.key is the key of a CA certificate too")

    def test_one_key_with_a_ca_whose_certificate_only_lies_there(self, tmp_path: Path) -> None:
        another = make_ca("two")
        write_tls(tmp_path, make_ca("one"), key=another.key)
        old = another.certificate.public_bytes(serialization.Encoding.PEM)
        (tmp_path / "ca-2025.pem").write_bytes(old)
        _refused(tmp_path, "server.key is the key of a CA certificate too")

    def test_control_what_else_may_lie_there(self, tmp_path: Path) -> None:
        """A copy of the server's own certificate, another CA's, and what is none."""
        write_tls(tmp_path, make_ca())
        (tmp_path / "server-old.crt").write_bytes((tmp_path / "server.crt").read_bytes())
        other = make_ca("two").certificate.public_bytes(serialization.Encoding.PEM)
        (tmp_path / "other.cer").write_bytes(other)
        (tmp_path / "notes.pem").write_text("not a certificate", encoding="utf-8")
        (tmp_path / "folder.crt").mkdir()
        server_tls(tmp_path, HOSTNAME, None)

    def test_control_two_cas_with_keys_of_their_own(self, tmp_path: Path) -> None:
        write_tls(tmp_path, make_ca("one"))
        with (tmp_path / "ca.crt").open("ab") as trusted:
            trusted.write(make_ca("two").certificate.public_bytes(serialization.Encoding.PEM))
        server_tls(tmp_path, HOSTNAME, None)

    def test_ca_key_beside_the_three_files(self, tmp_path: Path) -> None:
        ca = make_ca()
        write_tls(tmp_path, ca)
        write_key(tmp_path / "ca.key", ca.key)
        _refused(tmp_path, "ca.key is in DASHBOARD_TLS_DIR")

    @pytest.mark.parametrize("name", ["ca.key", "CA.key"])
    def test_and_one_that_this_user_cannot_open(self, tmp_path: Path, name: str) -> None:
        """A directory here; on a host, the file as openssl writes it, for its owner."""
        write_tls(tmp_path, make_ca())
        (tmp_path / name).mkdir()
        _refused(tmp_path, "ca.key is in DASHBOARD_TLS_DIR")

    def test_a_folder_that_cannot_be_listed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Its files can be opened by name, so the certificate itself is good."""
        write_tls(tmp_path, make_ca())

        def denied(_path: Path) -> Iterator[Path]:
            raise PermissionError("Permission denied")

        monkeypatch.setattr(Path, "iterdir", denied)
        _refused(tmp_path, "cannot be listed .PermissionError.*whether the CA's private key")


class TestAnEncryptedKey:
    PASSWORD = "pass" + "-made-for-this-test"

    def test_without_its_password_it_is_refused_and_does_not_prompt(self, tmp_path: Path) -> None:
        write_tls(tmp_path, make_ca(), key_password=self.PASSWORD)
        _refused(tmp_path, "DASHBOARD_TLS_KEY_PASSWORD is not set")

    def test_with_the_wrong_one(self, tmp_path: Path) -> None:
        write_tls(tmp_path, make_ca(), key_password=self.PASSWORD)
        wrong = "wrong" + "-made-for-this-test"
        said = _refused(tmp_path, "cannot be used together", SecretString(wrong))
        assert wrong not in said

    def test_with_the_right_one(self, tmp_path: Path) -> None:
        write_tls(tmp_path, make_ca(), key_password=self.PASSWORD)
        server_tls(tmp_path, HOSTNAME, SecretString(self.PASSWORD))


def test_a_key_every_user_can_read_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _open_to_everyone(0o100644, "linux")
    assert _open_to_everyone(0o100601, "linux")
    assert not _open_to_everyone(0o100640, "linux")
    assert not _open_to_everyone(0o100666, "win32")
    write_tls(tmp_path, make_ca())
    monkeypatch.setattr(module, "_open_to_everyone", lambda _mode, _platform: True)
    _refused(tmp_path, "server.key can be read by every user on this host")


def test_expiry_is_asked_of_a_clock() -> None:
    at = dt.datetime(2027, 1, 31, tzinfo=dt.UTC)
    certificate = Certificate(ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER), at)
    second = dt.timedelta(seconds=1)
    assert certificate.valid_at(at - second)
    assert not certificate.valid_at(at)
    warned = at - dt.timedelta(days=30)
    assert certificate.expires_soon(warned)
    assert not certificate.expires_soon(warned - second)


def test_a_tls_1_2_client_is_refused(tmp_path: Path) -> None:
    write_tls(tmp_path, make_ca())
    server = server_tls(tmp_path, HOSTNAME, None).context
    client = ssl.create_default_context(cafile=str(tmp_path / "ca.crt"))
    client.maximum_version = ssl.TLSVersion.TLSv1_2
    a, b = ssl.MemoryBIO(), ssl.MemoryBIO()
    ours, theirs = server.wrap_bio(a, b, server_side=True), client.wrap_bio(b, a, False, HOSTNAME)
    with pytest.raises(ssl.SSLWantReadError):
        theirs.do_handshake()
    with pytest.raises(ssl.SSLError, match="UNSUPPORTED_PROTOCOL"):
        ours.do_handshake()
