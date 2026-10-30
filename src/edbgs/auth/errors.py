"""Typed failures for the identity and tenancy services.

Codes match the error model in 05-API.md so the HTML layer and the JSON API
(Phase 8) can render the same failure without re-deriving it.

`ServiceError` is a plain exception class, deliberately not a frozen
dataclass: Python assigns `__traceback__` on an exception as it propagates,
and a frozen dataclass refuses the write, turning any raised error into an
unrelated `TypeError` at the first `async with` boundary it crosses.
"""

from __future__ import annotations

from typing import Any


class ServiceError(Exception):
    """A refused operation, carrying the 05-API.md error code."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        status_code: int = 400,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.status_code = status_code

    def __repr__(self) -> str:
        return f"ServiceError(code={self.code!r}, status_code={self.status_code})"


def unauthenticated(message: str = "Authentication required.") -> ServiceError:
    """No usable credential was presented (`05-API.md` error model).

    Distinct from `forbidden`, which means the credential was understood and
    is not enough: a revoked token and a token without the needed scope are
    different problems for the client holding it, and the EDMC plugin acts on
    the difference — it stops retrying on a 401 and surfaces a message
    (`UC-02` 3a), where a 403 means the token works but is the wrong one.
    """
    return ServiceError("unauthenticated", message, None, 401)


def validation_failed(message: str, **details: Any) -> ServiceError:
    return ServiceError("validation_failed", message, details or None, 400)


def forbidden(message: str = "You do not have permission to do that.") -> ServiceError:
    return ServiceError("forbidden", message, None, 403)


def not_found(message: str = "Not found.") -> ServiceError:
    return ServiceError("not_found", message, None, 404)


def conflict(message: str, **details: Any) -> ServiceError:
    return ServiceError("conflict", message, details or None, 409)


def file_too_large(message: str, **details: Any) -> ServiceError:
    """`FR-ING-01`: over the per-file or per-request cap."""
    return ServiceError("file_too_large", message, details or None, 413)


def unsupported_file(message: str, **details: Any) -> ServiceError:
    """Not a journal and not a `Market.json` — nothing the parser can take."""
    return ServiceError("unsupported_file", message, details or None, 415)


def cmdr_not_bound(message: str, **details: Any) -> ServiceError:
    """`UC-01` 3a: the FID is unbound, and this caller did not ask to bind it.

    Distinct from `cmdr_claimed`, which means it belongs to somebody else.
    A plugin can act on the difference: the first is fixed on the profile
    page, the second needs an admin (`FR-AUTH-06`).
    """
    return ServiceError("cmdr_not_bound", message, details or None, 409)


def cmdr_claimed(message: str, **details: Any) -> ServiceError:
    """FR-AUTH-06: the FID is already bound to a different user."""
    return ServiceError("cmdr_claimed", message, details or None, 409)
