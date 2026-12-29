"""The TOTP fallback: the RFC's own numbers, one use per code (E17-S01, AC2)."""

from __future__ import annotations

import datetime as dt
from base64 import b32encode

import pytest

from algotrader.api.keyring import MIN_KEY_LENGTH, Keyring, KeyringError
from algotrader.api.totp import TotpSecretError, check_secret, code_at, matching_step
from algotrader.common.secrets import SecretString
from tests.dashboard import MORNING, fresh_key, fresh_seed

#: RFC 6238 appendix B, the SHA-1 rows. The RFC's shared secret is this ASCII text.
RFC_SEED = SecretString(b32encode(b"12345678901234567890").decode(), name="rfc")
RFC_VECTORS = {
    59: "94287082",
    1111111109: "07081804",
    1111111111: "14050471",
    1234567890: "89005924",
    2000000000: "69279037",
    20000000000: "65353130",
}


def _at(step: int, seconds: float = 0) -> dt.datetime:
    return dt.datetime.fromtimestamp(step * 30 + seconds, tz=dt.UTC)


@pytest.mark.parametrize(("seconds", "code"), sorted(RFC_VECTORS.items()))
def test_the_rfc_vectors(seconds: int, code: str) -> None:
    assert code_at(RFC_SEED, seconds // 30, digits=8) == code
    # Six digits are the last six of the same number (RFC 4226 5.3), which is
    # what an authenticator app shows and what the login takes.
    assert code_at(RFC_SEED, seconds // 30) == code[-6:]
    now = dt.datetime.fromtimestamp(seconds, tz=dt.UTC)
    assert matching_step(RFC_SEED, code[-6:], now=now, last_step=None) == seconds // 30


STEP = int(MORNING.timestamp()) // 30


@pytest.mark.parametrize(
    ("behind", "accepted"),
    [(-2, False), (-1, False), (0, True), (1, True), (2, False)],
    ids=["two-ahead", "one-ahead", "current", "one-old", "two-old"],
)
def test_the_window_is_this_step_and_the_one_before(behind: int, accepted: bool) -> None:
    seed = fresh_seed()
    step = STEP - behind
    found = matching_step(seed, code_at(seed, step), now=_at(STEP, 29.9), last_step=None)
    assert found == (step if accepted else None)


def test_a_code_works_once() -> None:
    """RFC 6238 5.2: the verifier must not accept the second attempt."""
    seed = fresh_seed()
    code = code_at(seed, STEP)
    first = matching_step(seed, code, now=_at(STEP), last_step=None)
    assert first == STEP
    assert matching_step(seed, code, now=_at(STEP, 5), last_step=first) is None
    # In the next step the same code is still inside the window, and still used.
    assert matching_step(seed, code, now=_at(STEP + 1), last_step=first) is None
    # An older one, unused, is refused as well: time went past it.
    older = code_at(seed, STEP - 1)
    assert matching_step(seed, older, now=_at(STEP), last_step=first) is None
    # Control: the next code is accepted.
    fresh = code_at(seed, STEP + 1)
    assert matching_step(seed, fresh, now=_at(STEP + 1), last_step=first) == STEP + 1


@pytest.mark.parametrize(
    "code",
    # The last but one is six full-width digits: str.isdigit says yes to them.
    [
        "",
        "12345",
        "1234567",
        "12345a",
        "-12345",
        "+12345",
        "1_2345",
        "".join(chr(0xFF10 + n) for n in range(1, 7)),
        "12345\n6",
    ],
)
def test_what_is_not_six_ascii_digits_is_refused(code: str) -> None:
    assert matching_step(fresh_seed(), code, now=MORNING, last_step=None) is None


def test_a_space_in_the_middle_is_how_apps_show_it() -> None:
    seed = fresh_seed()
    code = code_at(seed, STEP)
    assert matching_step(seed, f"{code[:3]} {code[3:]}", now=_at(STEP), last_step=None) == STEP


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("not base32 at all!", "is not base32"),
        ("0189" * 8, "is not base32"),
        ("é" * 32, "is not base32"),
        (b32encode(b"x" * 15).decode(), "holds 120 bits; at least 128"),
        ("JBSWY3DPE", "is not base32"),
    ],
    ids=["words", "digits-outside", "not-ascii", "too-short", "cut-short"],
)
def test_an_unusable_seed_is_refused_without_being_quoted(text: str, said: str) -> None:
    with pytest.raises(TotpSecretError, match=said) as refused:
        check_secret(SecretString(text, name="DASHBOARD_TOTP_SECRET"))
    assert text not in str(refused.value)
    assert refused.value.__cause__ is None


def test_a_seed_may_be_grouped_and_in_lower_case() -> None:
    """As authenticator apps and password managers show it."""
    text = b32encode(b"x" * 20).decode()
    grouped = " ".join(text[i : i + 4] for i in range(0, len(text), 4)).lower()
    assert code_at(SecretString(grouped), STEP) == code_at(SecretString(text), STEP)


class TestKeyring:
    def test_a_short_key_is_refused_by_length_alone(self) -> None:
        with pytest.raises(KeyringError, match="is 31 characters; at least 32") as refused:
            Keyring(SecretString("k" * (MIN_KEY_LENGTH - 1), name="DASHBOARD_SESSION_SECRET"))
        assert "kkk" not in str(refused.value)
        Keyring(SecretString("k" * MIN_KEY_LENGTH))  # control

    def test_no_value_made_for_one_use_is_valid_for_another(self) -> None:
        ring = Keyring(fresh_key())
        same, now = "the-same-text", MORNING
        made = [
            ring.session_mac(same),
            ring.enrolment_mac(same, created_at=now, expires_at=now),
            bytes.fromhex(ring.csrf_token(same)),
            bytes.fromhex(ring.login_csrf_token(same)),
            ring.passkey_seal(credential_id=same.encode(), public_key=b"", label=""),
        ]
        assert len(set(made)) == len(made)

    def test_an_enrolment_code_goes_with_its_times(self) -> None:
        """Whatever zone the database gives them back in."""
        ring, end = Keyring(fresh_key()), MORNING + dt.timedelta(minutes=10)
        minted = ring.enrolment_mac("code", created_at=MORNING, expires_at=end)
        second = dt.timedelta(seconds=1)
        assert minted != ring.enrolment_mac("code", created_at=MORNING + second, expires_at=end)
        assert minted != ring.enrolment_mac("code", created_at=MORNING, expires_at=end + second)
        india = dt.timezone(dt.timedelta(hours=5, minutes=30))
        assert minted == ring.enrolment_mac(
            "code", created_at=MORNING.astimezone(india), expires_at=end.astimezone(india)
        )

    def test_the_parts_of_a_seal_cannot_slide_into_each_other(self) -> None:
        ring = Keyring(fresh_key())
        one = ring.passkey_seal(credential_id=b"ab", public_key=b"c", label="d")
        assert one != ring.passkey_seal(credential_id=b"a", public_key=b"bc", label="d")
        assert one != ring.passkey_seal(credential_id=b"ab", public_key=b"cd", label="")
        assert one != ring.passkey_seal(credential_id=b"ab", public_key=b"x", label="d")
        assert one == ring.passkey_seal(credential_id=b"ab", public_key=b"c", label="d")

    def test_another_key_makes_other_values(self) -> None:
        assert Keyring(fresh_key()).session_mac("t") != Keyring(fresh_key()).session_mac("t")
