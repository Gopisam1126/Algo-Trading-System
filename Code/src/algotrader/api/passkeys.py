"""The WebAuthn half of the login: challenges, options and verification (E17-S01).

Everything cryptographic is ``py_webauthn``'s. What is decided here is what it is
asked to insist on, every time: the challenge this process issued, the one
origin, the one RP ID, a present AND verified user (a fingerprint or PIN, not a
tap on a found phone), a signature by the registered key, and a counter that
moved forward if either side counts.

**A failed counter is a refusal.** WebAuthn 7.2 calls a counter that did not move
"a signal, but not proof, that the authenticator may be cloned" and leaves the
choice to the relying party. This one refuses: the owner still has the TOTP
code, and a cloned key is not something to be let in while it is looked into.
Passkeys synced by a phone's password manager always report zero and are
unaffected.

**A challenge carries its own proof**: a random part, its end, and an HMAC over
both, the purpose and the browser it was made for. Nothing is kept for one that
is only asked for, so whoever can open the login page can ask as often as they
like: the shared book this replaced had room for 64, and the sixty-fifth pushed
the owner's out. Kept, until they expire, are those that were answered and
judged, which is what makes each work once; the lock allows five of those to a
stranger. The key is made anew by each process: after a restart nobody remembers
which were used, so none from before it is good, and the owner taps again. A
second worker process would refuse the first one's, not accept them. Its two minutes
are the process's own and not the clock's: one that was set ahead and back would have
forgotten that a challenge was answered, and then taken it for a live one.
"""

from __future__ import annotations

import datetime as dt
import hmac
import json
import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

import webauthn
from webauthn.helpers import base64url_to_bytes, parse_client_data_json
from webauthn.helpers.structs import (
    AttestationConveyancePreference,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

__all__ = [
    "CHALLENGE_LIFETIME",
    "Challenges",
    "NewPasskey",
    "PasskeyRefusedError",
    "Purpose",
    "RelyingParty",
    "credential_id_of",
]

#: Long enough to unlock a phone and choose a passkey, twice over.
CHALLENGE_LIFETIME: Final = dt.timedelta(minutes=2)
_NONCE_BYTES: Final = 16  # WebAuthn level 3, 13.4.3: at least 16 random bytes
_END_BYTES: Final = 8
#: The one user. WebAuthn asks for an opaque handle that says nothing about them.
_USER_HANDLE: Final = b"dashboard-owner"


class Purpose(StrEnum):
    LOGIN = "login"
    ENROL = "enrol"


class PasskeyRefusedError(Exception):
    """The response did not verify. The message may quote it: bound it to log it."""


class Challenges:
    """Made here, for one browser and one purpose, for two minutes, for one answer."""

    def __init__(self, monotonic: Callable[[], float]) -> None:
        self._monotonic = monotonic
        self._key = secrets.token_bytes(32)
        self._used: dict[bytes, int] = {}

    def _now(self) -> int:
        return int(self._monotonic() * 1000)

    def _proof(self, purpose: Purpose, browser: str, body: bytes) -> bytes:
        # ``body`` has one length and a purpose no NUL, so the parts cannot shift.
        said = body + purpose.encode() + b"\0" + browser.encode()
        return hmac.digest(self._key, said, "sha256")

    def issue(self, purpose: Purpose, browser: str) -> bytes:
        ends = self._now() + int(CHALLENGE_LIFETIME.total_seconds() * 1000)
        body = secrets.token_bytes(_NONCE_BYTES) + ends.to_bytes(_END_BYTES, "big")
        return body + self._proof(purpose, browser, body)

    def take(self, purpose: Purpose, browser: str, credential: Mapping[str, Any]) -> bytes | None:
        """The challenge ``credential`` answers, if it is live, and from now on it is
        not. ``None``: whatever else the answer holds, it cannot be a right one."""
        try:
            said = credential["response"]["clientDataJSON"]
            challenge = bytes(parse_client_data_json(base64url_to_bytes(said)).challenge)
        except Exception:  # as in _refused: a stranger wrote it
            return None
        body, proof = challenge[: _NONCE_BYTES + _END_BYTES], challenge[_NONCE_BYTES + _END_BYTES :]
        if not hmac.compare_digest(proof, self._proof(purpose, browser, body)):
            return None
        now, ends = self._now(), int.from_bytes(body[_NONCE_BYTES:], "big")
        self._used = {one: until for one, until in self._used.items() if until > now}
        if now >= ends or challenge in self._used:
            return None
        self._used[challenge] = ends
        return challenge


@dataclass(frozen=True)
class NewPasskey:
    credential_id: bytes
    public_key: bytes
    sign_count: int


def credential_id_of(credential: Mapping[str, Any]) -> bytes | None:
    """Which passkey a response claims to be from, or ``None`` if it does not say."""
    raw = credential.get("rawId")
    if not isinstance(raw, str):
        return None
    try:
        return base64url_to_bytes(raw)
    except ValueError:  # binascii.Error, or a character that is not ASCII
        return None


class RelyingParty:
    """What the browser is asked for, and what is accepted back."""

    def __init__(self, *, hostname: str, origin: str) -> None:
        self._rp_id = hostname
        self._origin = origin

    def login_options(self, challenge: bytes) -> dict[str, Any]:
        """No credential list: the page is public, and it would name them."""
        options = webauthn.generate_authentication_options(
            rp_id=self._rp_id,
            challenge=challenge,
            timeout=int(CHALLENGE_LIFETIME.total_seconds() * 1000),
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        return dict(json.loads(webauthn.options_to_json(options)))

    def enrolment_options(self, challenge: bytes, existing: Sequence[bytes]) -> dict[str, Any]:
        options = webauthn.generate_registration_options(
            rp_id=self._rp_id,
            rp_name="Algo Trading dashboard",
            user_id=_USER_HANDLE,
            user_name="owner",
            user_display_name="Dashboard owner",
            challenge=challenge,
            timeout=int(CHALLENGE_LIFETIME.total_seconds() * 1000),
            attestation=AttestationConveyancePreference.NONE,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=[PublicKeyCredentialDescriptor(id=c) for c in existing],
        )
        return dict(json.loads(webauthn.options_to_json(options)))

    def verify_login(
        self,
        credential: Mapping[str, Any],
        *,
        challenge: bytes,
        public_key: bytes,
        sign_count: int,
    ) -> int:
        """The passkey's new counter, or :class:`PasskeyRefusedError`."""
        try:
            self._same_origin(credential)
            handle = credential["response"].get("userHandle")
            if handle and base64url_to_bytes(handle) != _USER_HANDLE:
                raise PasskeyRefusedError("the passkey belongs to another user")
            verified = webauthn.verify_authentication_response(
                credential=dict(credential),
                expected_challenge=challenge,
                expected_rp_id=self._rp_id,
                expected_origin=self._origin,
                credential_public_key=public_key,
                credential_current_sign_count=sign_count,
                require_user_verification=True,
            )
        except Exception as exc:
            raise _refused(exc) from None
        return verified.new_sign_count

    def verify_enrolment(self, credential: Mapping[str, Any], *, challenge: bytes) -> NewPasskey:
        try:
            self._same_origin(credential)
            verified = webauthn.verify_registration_response(
                credential=dict(credential),
                expected_challenge=challenge,
                expected_rp_id=self._rp_id,
                expected_origin=self._origin,
                require_user_verification=True,
            )
        except Exception as exc:
            raise _refused(exc) from None
        return NewPasskey(
            credential_id=verified.credential_id,
            public_key=verified.credential_public_key,
            sign_count=verified.sign_count,
        )

    @staticmethod
    def _same_origin(credential: Mapping[str, Any]) -> None:
        """Refuse a prompt answered inside another site's frame.

        ``crossOrigin`` is in what the authenticator signs, and py_webauthn
        parses it and does not look at it. The page also forbids framing
        (``frame-ancestors 'none'``); this holds if a browser ignores that.
        """
        data = parse_client_data_json(base64url_to_bytes(credential["response"]["clientDataJSON"]))
        if data.cross_origin:
            raise PasskeyRefusedError("the passkey was used inside another site's frame")


def _refused(exc: Exception) -> PasskeyRefusedError:
    """Any exception at all is a response that did not verify.

    The library parses CBOR, JSON, base64 and keys that a stranger wrote, and
    what a damaged one raises depends on where it is damaged. Listing the types
    would make the unlisted one an unhandled error - which rolls back the
    transaction that counts the failure, and is an attempt that costs nothing.
    """
    if isinstance(exc, PasskeyRefusedError):
        return exc
    return PasskeyRefusedError(f"{type(exc).__name__}: {exc}")
