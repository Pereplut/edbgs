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


def validation_failed(message: str, **details: Any) -> ServiceError:
    return ServiceError("validation_failed", message, details or None, 400)


def forbidden(message: str = "You do not have permission to do that.") -> ServiceError:
    return ServiceError("forbidden", message, None, 403)


def not_found(message: str = "Not found.") -> ServiceError:
    return ServiceError("not_found", message, None, 404)


def conflict(message: str, **details: Any) -> ServiceError:
    return ServiceError("conflict", message, details or None, 409)


def cmdr_claimed(message: str, **details: Any) -> ServiceError:
    """FR-AUTH-06: the FID is already bound to a different user."""
    return ServiceError("cmdr_claimed", message, details or None, 409)
