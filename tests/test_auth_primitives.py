"""Password hashing, secret storage, session cookies and CSRF.

Implements the fast-tier checks for NFR-SEC-01 (Argon2id passwords, SHA-256
token hashes, no secret logged), FR-AUTH-03 (signed `HttpOnly` `SameSite=Lax`
cookie), FR-AUTH-04 (the session epoch that ends other sessions) and the
CSRF half of NFR-SEC-02.

No database and no HTTP: these are the primitives everything else trusts.
"""

from __future__ import annotations

import hashlib
import time

from edbgs.auth import passwords
from edbgs.auth.csrf import csrf_token_valid
from edbgs.auth.secrets import generate_token, hash_token, tokens_equal
from edbgs.auth.sessions import SessionData, deserialise, new_session, serialise
from edbgs.settings import Settings


def _settings(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "env": "test",
        "secret_key": "test-secret-key-not-used-anywhere-real",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]  # kwargs are validated by pydantic


class TestPasswords:
    def test_hash_is_argon2id_and_verifies(self) -> None:
        digest = passwords.hash_password("correct horse battery staple")
        assert digest.startswith("$argon2id$")
        assert passwords.verify_password(digest, "correct horse battery staple")

    def test_wrong_password_is_false_not_an_exception(self) -> None:
        digest = passwords.hash_password("correct horse battery staple")
        assert passwords.verify_password(digest, "wrong") is False

    def test_malformed_hash_is_false_not_an_exception(self) -> None:
        """A corrupt row must not turn a login into a 500."""
        assert passwords.verify_password("not-a-hash", "anything") is False
        assert passwords.verify_password("", "anything") is False

    def test_salting_makes_two_hashes_of_one_password_differ(self) -> None:
        first = passwords.hash_password("same password twice")
        second = passwords.hash_password("same password twice")
        assert first != second

    def test_policy_rejects_short_passwords_only(self) -> None:
        assert passwords.password_policy_error("short") is not None
        assert passwords.password_policy_error("a" * 12) is None


class TestSecrets:
    def test_tokens_are_unique_and_urlsafe(self) -> None:
        tokens = {generate_token() for _ in range(50)}
        assert len(tokens) == 50
        for token in tokens:
            assert "/" not in token and "+" not in token and "=" not in token

    def test_hash_is_sha256_hex(self) -> None:
        token = "a-known-token"
        assert hash_token(token) == hashlib.sha256(token.encode()).hexdigest()
        assert len(hash_token(token)) == 64

    def test_hash_does_not_contain_the_token(self) -> None:
        token = generate_token()
        assert token not in hash_token(token)

    def test_constant_time_comparison_still_compares(self) -> None:
        assert tokens_equal("abc", "abc") is True
        assert tokens_equal("abc", "abd") is False


class TestSessionCookie:
    def test_round_trip(self) -> None:
        settings = _settings()
        session = new_session(user_id=7, epoch=3)
        restored = deserialise(serialise(session, settings), settings)
        assert restored == session

    def test_a_tampered_cookie_is_rejected(self) -> None:
        settings = _settings()
        raw = serialise(new_session(user_id=7, epoch=0), settings)

        # Mutate the payload, not the signature: the signature's trailing
        # base64 character carries bits that decode away, so flipping it can
        # still yield the same signature bytes and verify.
        payload, timestamp, signature = raw.split(".")
        mutated = payload[:-1] + ("A" if payload[-1] != "A" else "B")
        assert mutated != payload

        assert deserialise(f"{mutated}.{timestamp}.{signature}", settings) is None

    def test_a_cookie_signed_with_another_key_is_rejected(self) -> None:
        raw = serialise(new_session(user_id=7, epoch=0), _settings())
        other = _settings(secret_key="a-completely-different-key")
        assert deserialise(raw, other) is None

    def test_an_expired_cookie_is_rejected(self) -> None:
        # itsdangerous stamps whole seconds, so a 1 s lifetime needs a sleep
        # of just over 2 s to be certain the age has crossed it.
        settings = _settings(session_max_age_seconds=1)
        raw = serialise(new_session(user_id=7, epoch=0), settings)
        time.sleep(2.1)
        assert deserialise(raw, settings) is None

    def test_garbage_is_rejected_rather_than_raising(self) -> None:
        settings = _settings()
        assert deserialise("", settings) is None
        assert deserialise("not.a.cookie", settings) is None

    def test_each_session_carries_its_own_csrf_secret(self) -> None:
        first = new_session(user_id=1, epoch=0)
        second = new_session(user_id=1, epoch=0)
        assert first.csrf != second.csrf


class TestCsrf:
    def test_matching_token_passes(self) -> None:
        session = new_session(user_id=1, epoch=0)
        assert csrf_token_valid(session, session.csrf) is True

    def test_another_sessions_token_fails(self) -> None:
        session = new_session(user_id=1, epoch=0)
        other = new_session(user_id=1, epoch=0)
        assert csrf_token_valid(session, other.csrf) is False

    def test_missing_token_or_session_fails(self) -> None:
        session = SessionData(user_id=1, epoch=0, csrf="abc")
        assert csrf_token_valid(session, None) is False
        assert csrf_token_valid(session, "") is False
        assert csrf_token_valid(None, "abc") is False
