"""Time-based one-time passwords, RFC 6238, for the login's fallback (E17-S01).

**The decision.** Forty lines over ``hmac``, held to the RFC's own test vectors
(``tests/unit/test_dashboard_totp.py``), with the parameters every
authenticator app defaults to: SHA-1, 30 seconds, six digits. **Rejected:** a
library. It would be one more package in the process that guards the login, to
save the arithmetic below - and the part worth getting right, that a code works
once, is the caller's to store either way.

**The failure it prevents.** A code seen over a shoulder, or replayed from a
log, inside the window it is still valid for. RFC 6238 section 5.2: "The
verifier MUST NOT accept the second attempt of the OTP after the successful
validation has been issued for the first OTP". :func:`matching_step` therefore
takes the last step accepted and returns the one it accepts now; the caller
stores it in the same transaction that opens the session.

**The window** is the current step and the one before it: section 5.2 recommends
"at most one time step" for the delay between reading a code and sending it. A
code from the future is refused, so a phone whose clock runs ahead by more than
the time it takes to type six digits will be refused too - set its clock.

**What would make this wrong.** A server clock far from the phone's: every code
is then refused, never accepted.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import hmac
import re
from typing import Final

from algotrader.common.secrets import SecretString

__all__ = [
    "DIGITS",
    "MIN_SECRET_BYTES",
    "STEP_SECONDS",
    "TotpSecretError",
    "check_secret",
    "code_at",
    "matching_step",
]

STEP_SECONDS: Final = 30
DIGITS: Final = 6
#: RFC 4226 section 4, R6: "The length of the shared secret MUST be at least 128 bits."
MIN_SECRET_BYTES: Final = 16

_CODE: Final = re.compile(r"[0-9]{6}")


class TotpSecretError(ValueError):
    """The configured seed is unusable. Never says what it holds."""


def _key(secret: SecretString) -> bytes:
    text = secret.reveal().replace(" ", "").replace("-", "").upper().rstrip("=")
    try:
        key = base64.b32decode(text + "=" * (-len(text) % 8))
    except (binascii.Error, ValueError):
        # ``from None``: the cause's message could quote the text it was given.
        raise TotpSecretError(f"{secret.name} is not base32") from None
    if len(key) < MIN_SECRET_BYTES:
        raise TotpSecretError(
            f"{secret.name} holds {len(key) * 8} bits; at least {MIN_SECRET_BYTES * 8} are needed"
        )
    return key


def check_secret(secret: SecretString) -> None:
    """Refuse a seed that is not base32 or is too short, before anything serves."""
    _key(secret)


def code_at(secret: SecretString, step: int, *, digits: int = DIGITS) -> str:
    """The code for one time step (RFC 4226 section 5.3's dynamic truncation)."""
    # SHA-1 is what the authenticator apps implement. HMAC-SHA-1 does not rest
    # on collision resistance, which is the property SHA-1 lost.
    digest = hmac.new(_key(secret), step.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return str(number % 10**digits).zfill(digits)


def matching_step(
    secret: SecretString, code: str, *, now: dt.datetime, last_step: int | None
) -> int | None:
    """The time step ``code`` is accepted for, or ``None``.

    ``None`` for a wrong code, a malformed one, one outside the window, and one
    at or before ``last_step`` - a code already used. The caller cannot tell
    which, and so cannot say. Both candidates are always compared, each in
    constant time.
    """
    given = code.replace(" ", "")
    if _CODE.fullmatch(given) is None:
        return None
    current = int(now.timestamp()) // STEP_SECONDS
    accepted: int | None = None
    for step in (current - 1, current):
        if hmac.compare_digest(code_at(secret, step).encode(), given.encode()):
            accepted = step
    if accepted is None or (last_step is not None and accepted <= last_step):
        return None
    return accepted
