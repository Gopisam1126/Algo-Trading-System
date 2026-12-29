"""What a passkey's answer must prove, one property at a time (E17-S01, AC2).

The authenticator is software and the cryptography is real: each case below is a
validly signed answer that is wrong in exactly one way.
"""

from __future__ import annotations

from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric import ec

from algotrader.api.passkeys import (
    CHALLENGE_LIFETIME,
    Challenges,
    PasskeyRefusedError,
    Purpose,
    RelyingParty,
    credential_id_of,
)
from tests.dashboard import HOSTNAME, Authenticator

ORIGIN = f"https://{HOSTNAME}:8080"
PARTY = RelyingParty(hostname=HOSTNAME, origin=ORIGIN)
CHALLENGE = bytes(range(32))


def _registered(passkey: Authenticator) -> bytes:
    options = PARTY.enrolment_options(CHALLENGE, [])
    return PARTY.verify_enrolment(passkey.register(options), challenge=CHALLENGE).public_key


class TestEnrolment:
    def test_what_the_browser_is_asked_for(self) -> None:
        options = PARTY.enrolment_options(CHALLENGE, [b"already"])
        assert options["rp"]["id"] == HOSTNAME
        chosen = options["authenticatorSelection"]
        assert chosen["userVerification"] == "required"
        assert chosen["residentKey"] == "required"
        assert options["attestation"] == "none"
        assert options["excludeCredentials"] == [{"id": "YWxyZWFkeQ", "type": "public-key"}]
        assert options["timeout"] == 120_000

    def test_control_a_real_registration_verifies(self) -> None:
        passkey = Authenticator(ORIGIN)
        new = PARTY.verify_enrolment(
            passkey.register(PARTY.enrolment_options(CHALLENGE, [])), challenge=CHALLENGE
        )
        assert new.credential_id == passkey.credential_id
        assert new.sign_count == 0

    @pytest.mark.parametrize(
        "wrong",
        [
            {"origin": "https://evil.example.test:8080"},
            {"origin": f"http://{HOSTNAME}:8080"},
            {"origin": f"https://{HOSTNAME}"},
            {"cross_origin": True},
            {"verified": False},
            {"rp_id": "example.test"},
        ],
        ids=["another-site", "plain-http", "another-port", "framed", "no-fingerprint", "rp-id"],
    )
    def test_each_wrong_thing_is_refused(self, wrong: dict[str, Any]) -> None:
        answer = Authenticator(ORIGIN).register(PARTY.enrolment_options(CHALLENGE, []), **wrong)
        with pytest.raises(PasskeyRefusedError, match=r"."):
            PARTY.verify_enrolment(answer, challenge=CHALLENGE)

    def test_another_challenge_is_refused(self) -> None:
        answer = Authenticator(ORIGIN).register(PARTY.enrolment_options(CHALLENGE, []))
        with pytest.raises(PasskeyRefusedError, match="challenge"):
            PARTY.verify_enrolment(answer, challenge=bytes(32))


class TestLogin:
    def test_the_public_page_names_no_passkey(self) -> None:
        options = PARTY.login_options(CHALLENGE)
        assert options["rpId"] == HOSTNAME
        assert options["userVerification"] == "required"
        assert options.get("allowCredentials", []) == []

    def _verify(
        self, passkey: Authenticator, answer: dict[str, Any], *, count: int = 0, key: bytes
    ) -> int:
        return PARTY.verify_login(answer, challenge=CHALLENGE, public_key=key, sign_count=count)

    def test_control_a_real_assertion_verifies(self) -> None:
        passkey = Authenticator(ORIGIN)
        key = _registered(passkey)
        answer = passkey.sign(PARTY.login_options(CHALLENGE))
        assert self._verify(passkey, answer, key=key) == 1

    @pytest.mark.parametrize(
        "wrong",
        [
            {"origin": "https://evil.example.test:8080"},
            {"origin": f"http://{HOSTNAME}:8080"},
            {"cross_origin": True},
            {"verified": False},
            {"rp_id": "example.test"},
            {"challenge": "AAAA"},
            {"key": ec.generate_private_key(ec.SECP256R1())},
            {"user_handle": b"somebody-else"},
        ],
        ids=[
            "another-site",
            "plain-http",
            "framed",
            "no-fingerprint",
            "rp-id",
            "challenge",
            "another-key",
            "another-user",
        ],
    )
    def test_each_wrong_thing_is_refused(self, wrong: dict[str, Any]) -> None:
        passkey = Authenticator(ORIGIN)
        key = _registered(passkey)
        answer = passkey.sign(PARTY.login_options(CHALLENGE), **wrong)
        with pytest.raises(PasskeyRefusedError, match=r"."):
            self._verify(passkey, answer, key=key)

    @pytest.mark.parametrize(
        ("stored", "reported", "accepted"),
        [(5, 6, True), (5, 5, False), (5, 4, False), (5, 0, False), (0, 0, True)],
        ids=["moved-on", "stood-still", "went-back", "back-to-zero", "synced-passkeys-say-zero"],
    )
    def test_the_counter_must_move_forward(
        self, stored: int, reported: int, accepted: bool
    ) -> None:
        """A cloned authenticator is behind the real one, or level with it."""
        passkey = Authenticator(ORIGIN)
        key = _registered(passkey)
        answer = passkey.sign(PARTY.login_options(CHALLENGE), count=reported)
        if accepted:
            assert self._verify(passkey, answer, count=stored, key=key) == reported
        else:
            with pytest.raises(PasskeyRefusedError, match="sign count"):
                self._verify(passkey, answer, count=stored, key=key)

    @pytest.mark.parametrize(
        "damage",
        [
            {},
            {"response": None},
            {"response": {}},
            {"response": {"clientDataJSON": 7}},
            {"response": {"clientDataJSON": "é"}},
            {"response": {"clientDataJSON": "e30"}},
            {"response": {"clientDataJSON": "bnVsbA"}},
        ],
        ids=["empty", "null", "no-fields", "a-number", "not-ascii", "empty-json", "json-null"],
    )
    def test_any_damage_is_a_refusal_and_never_another_error(self, damage: dict[str, Any]) -> None:
        """An error the caller does not expect would roll back the counted failure."""
        with pytest.raises(PasskeyRefusedError, match=r"."):
            PARTY.verify_login(damage, challenge=CHALLENGE, public_key=b"", sign_count=0)
        with pytest.raises(PasskeyRefusedError, match=r"."):
            PARTY.verify_enrolment(damage, challenge=CHALLENGE)

    @pytest.mark.parametrize("raw", [None, 7, "é", "A", [], {}])
    def test_an_id_that_is_not_one_is_none(self, raw: object) -> None:
        assert credential_id_of({"rawId": raw}) is None
        assert credential_id_of({}) is None

    def test_control_an_id_is_read(self) -> None:
        assert credential_id_of({"rawId": "YWJj"}) == b"abc"


class _Seconds:
    """What ``time.monotonic`` counts."""

    now = 1000.0

    def __call__(self) -> float:
        return self.now


class TestChallenges:
    """Each carries its own proof, so nothing is kept for one that is only asked for."""

    @staticmethod
    def _answer(challenge: bytes) -> dict[str, Any]:
        return Authenticator(ORIGIN).sign(PARTY.login_options(challenge))

    def test_one_works_once(self) -> None:
        made = Challenges(_Seconds())
        challenge = made.issue(Purpose.LOGIN, "browser")
        answer = self._answer(challenge)
        assert made.take(Purpose.LOGIN, "browser", answer) == challenge
        assert made.take(Purpose.LOGIN, "browser", answer) is None

    def test_it_is_for_one_browser_and_one_purpose(self) -> None:
        made = Challenges(_Seconds())
        challenge = made.issue(Purpose.LOGIN, "browser")
        answer = self._answer(challenge)
        assert made.take(Purpose.LOGIN, "another", answer) is None
        assert made.take(Purpose.ENROL, "browser", answer) is None
        assert made.take(Purpose.LOGIN, "browser", answer) == challenge, "control: and still live"

    def test_it_expires(self) -> None:
        clock = _Seconds()
        made = Challenges(clock)
        first, second = (self._answer(made.issue(Purpose.LOGIN, "a")) for _ in range(2))
        clock.now += CHALLENGE_LIFETIME.total_seconds() - 1
        assert made.take(Purpose.LOGIN, "a", first) is not None
        clock.now += 1
        assert made.take(Purpose.LOGIN, "a", second) is None

    def test_nobody_else_can_make_one_or_change_it(self) -> None:
        """Longer life, another browser's, a stranger's own: every byte is under the key."""
        made = Challenges(_Seconds())
        real = made.issue(Purpose.LOGIN, "a")
        for n in range(len(real)):
            forged = real[:n] + bytes([real[n] ^ 1]) + real[n + 1 :]
            assert made.take(Purpose.LOGIN, "a", self._answer(forged)) is None, n
        for forged in (
            b"",
            bytes(56),
            real[:-1],
            real + b"x",
            Challenges(_Seconds()).issue(Purpose.LOGIN, "a"),
        ):
            assert made.take(Purpose.LOGIN, "a", self._answer(forged)) is None
        assert made.take(Purpose.LOGIN, "a", self._answer(real)) == real, "control"

    @pytest.mark.parametrize(
        "credential",
        [{}, {"response": None}, {"response": {"clientDataJSON": 7}}, {"response": []}],
    )
    def test_an_answer_that_names_none_has_none(self, credential: dict[str, Any]) -> None:
        assert Challenges(_Seconds()).take(Purpose.LOGIN, "a", credential) is None

    def test_asking_keeps_nothing_and_an_answer_is_kept_while_it_could_be_repeated(self) -> None:
        clock = _Seconds()
        made = Challenges(clock)
        for n in range(1000):
            made.issue(Purpose.LOGIN, f"b{n}")
        assert made._used == {}
        made.take(Purpose.LOGIN, "a", self._answer(made.issue(Purpose.LOGIN, "a")))
        assert len(made._used) == 1
        clock.now += CHALLENGE_LIFETIME.total_seconds()
        made.take(Purpose.LOGIN, "a", self._answer(made.issue(Purpose.LOGIN, "a")))
        assert len(made._used) == 1, "the first is past its time and gone"
