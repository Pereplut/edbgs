"""Password hashing.

Implements NFR-SEC-01 (Argon2id) and the password half of FR-AUTH-03.

`verify_password` never raises and never logs the password or the hash: a
wrong password, a malformed hash and an unknown algorithm all return
`False`, so callers cannot accidentally distinguish "no such user" from
"wrong password" by exception type.
"""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, InvalidHashError

# argon2-cffi's defaults are Argon2id with the library's current recommended
# parameters; pinning them here would freeze the cost factor at whatever was
# current when this was written.
_hasher = PasswordHasher()

MIN_PASSWORD_LENGTH = 12


def hash_password(password: str) -> str:
    """Return an Argon2id hash (algorithm and parameters encoded in the string)."""
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Return True when `password` matches `password_hash`; never raise."""
    try:
        return _hasher.verify(password_hash, password)
    except (Argon2Error, InvalidHashError, TypeError, ValueError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """True when the stored hash uses weaker parameters than the current default."""
    try:
        return _hasher.check_needs_rehash(password_hash)
    except (InvalidHashError, ValueError):
        return True


def password_policy_error(password: str) -> str | None:
    """Return a human-readable reason the password is unacceptable, or None.

    Deliberately length-only. Composition rules ("one digit, one symbol")
    push users towards predictable substitutions; length is what actually
    costs an attacker.
    """
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    return None
