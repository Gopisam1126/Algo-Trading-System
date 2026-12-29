"""Every value the dashboard signs or stores a proof of, under one key (E17-S01).

**The decision.** One secret, ``DASHBOARD_SESSION_SECRET``, given to
``api-server`` and to nothing else, keys an HMAC-SHA-256 for each use: the
stored form of a session token and of an enrolment code (with the code's times), the
two CSRF tokens, and the seals on a session's row and on a passkey's. Each use has its own label
and every part is length-prefixed, so a value made for one use is never valid for
another.

**The alternative rejected.** Storing ``sha256(token)`` and trusting the row.
All nine services share one database login (``algotrader_svc``), so whatever
one of them can INSERT, a compromised signal-engine can: with a plain hash it
would write itself a session, or register its own passkey, and own the page
that will carry the kill switch. With a key only this process holds, a row that
this service did not write, or that says something else than it wrote, does not
verify.

**What a seal does not say is whether a row is still wanted.** One that was
deleted, and is put back as it was, verifies: a passkey that was revoked, a
session that was ended or a code that was used (until its time is over). And what
changes with every attempt has no seal, because the same holds for it: an older copy
of the login guard's row is a lock that is gone. The two counts are like it, a
passkey's ``sign_count`` and an enrolment code's ``attempts``. Whoever has the
services' database login can do these things. The owner accepts that until
``api-server`` has a login of its own: ADR-0002.

**What would make this wrong.** The key reaching another service - compose hands
it to ``api-server`` alone and ``tests/security/test_compose_secrets.py`` holds
that. Changing the key signs everyone out and voids every passkey: they are
registered again from the host.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
from typing import Final

from algotrader.common.secrets import SecretString

__all__ = ["MIN_KEY_LENGTH", "Keyring", "KeyringError"]

#: ``secrets.token_urlsafe(32)`` is 43 characters. Anything under 32 is not one
#: of those, and is probably something a person typed.
MIN_KEY_LENGTH: Final = 32


class KeyringError(ValueError):
    """The configured key is unusable. Never says what it holds."""


def _times(*moments: dt.datetime) -> list[bytes]:
    return [when.astimezone(dt.UTC).isoformat().encode("ascii") for when in moments]


class Keyring:
    __slots__ = ("_secret",)

    def __init__(self, secret: SecretString) -> None:
        if len(secret) < MIN_KEY_LENGTH:
            raise KeyringError(
                f"{secret.name} is {len(secret)} characters; at least {MIN_KEY_LENGTH} are needed"
            )
        self._secret = secret

    def _mac(self, use: bytes, *parts: bytes) -> bytes:
        mac = hmac.new(self._secret.reveal().encode("utf-8"), digestmod=hashlib.sha256)
        for part in (use, *parts):
            mac.update(len(part).to_bytes(8, "big"))
            mac.update(part)
        return mac.digest()

    def session_mac(self, token: str) -> bytes:
        """What the database holds in place of a session token."""
        return self._mac(b"session", token.encode("utf-8"))

    def session_seal(
        self, *, token_mac: bytes, method: str, created_at: dt.datetime, expires_at: dt.datetime
    ) -> bytes:
        """The proof that api-server itself began this session, so and then."""
        return self._mac(
            b"session-row", token_mac, method.encode("utf-8"), *_times(created_at, expires_at)
        )

    def enrolment_mac(
        self, code: str, *, created_at: dt.datetime, expires_at: dt.datetime
    ) -> bytes:
        """What the database holds in place of an enrolment code: with other times in
        its row, no code is the right one."""
        return self._mac(b"enrolment", code.encode("utf-8"), *_times(created_at, expires_at))

    def csrf_token(self, session_token: str) -> str:
        """The CSRF token of one session: it dies with it and fits no other."""
        return self._mac(b"csrf", session_token.encode("utf-8")).hex()

    def login_csrf_token(self, browser: str) -> str:
        """The CSRF token of the login page, tied to that browser's cookie."""
        return self._mac(b"login-csrf", browser.encode("utf-8")).hex()

    def passkey_seal(self, *, credential_id: bytes, public_key: bytes, label: str) -> bytes:
        """The proof that api-server itself registered this passkey."""
        return self._mac(b"passkey", credential_id, public_key, label.encode("utf-8"))
