"""The `/api/v1` envelope, error shape and staleness mixin.

Implements 05-API.md "Pagination and shape" and "Error model", and with
them FR-API-01/04: these models *are* the published contract, because the
OpenAPI document is generated from them (`FR-API-04`), so a field renamed
here is a field renamed in the schema clients read.

Three rules from the spec are encoded as types rather than left to each
route to remember:

- **Every list is an envelope**, never a bare JSON array. A top-level array
  has nowhere to put `next_cursor`, so a list that later needs paging
  becomes a breaking change (`Page`).
- **Every object carrying observed data carries its own age** —
  `observed_at`, `source` and `age_seconds` — "so any client can apply its
  own staleness rule" (`FR-UI-05`). `Observed` is the mixin that makes
  leaving them out the unusual thing to do.
- **`meta` names the squadron the rows were scoped to.** A client holding a
  token with several memberships otherwise cannot tell which tenancy
  produced the page it is looking at (`FR-TEN-02`).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def _now() -> datetime:
    return datetime.now(UTC)


class Meta(BaseModel):
    """Envelope metadata: which tenancy, and when the rows were read."""

    model_config = ConfigDict(frozen=True)

    squadron: str | None = Field(
        default=None,
        description="Slug of the squadron the rows were scoped to, if any.",
    )
    generated_at: datetime = Field(
        default_factory=_now,
        description="When the server produced this response (UTC).",
    )


class Page[T](BaseModel):
    """A list response. `next_cursor` is null on the last page."""

    model_config = ConfigDict(frozen=True)

    data: list[T]
    next_cursor: str | None = Field(
        default=None,
        description=(
            "Opaque cursor for the next page. Pass it back as `?cursor=`; "
            "null means there is no next page."
        ),
    )
    meta: Meta = Field(default_factory=Meta)


class Item[T](BaseModel):
    """A single-object response, in the same envelope as a list.

    Carries no `next_cursor`: there is nothing to page through, and a field
    that is always null would invite a client to treat it as meaningful.
    """

    model_config = ConfigDict(frozen=True)

    data: T
    meta: Meta = Field(default_factory=Meta)


class ErrorBody(BaseModel):
    """The inner object of 05-API.md's error model."""

    model_config = ConfigDict(frozen=True)

    code: str = Field(
        description=(
            "One of: unauthenticated, forbidden, not_found, "
            "validation_failed, file_too_large, unsupported_file, "
            "cmdr_not_bound, cmdr_claimed, conflict, rate_limited, internal."
        )
    )
    message: str = Field(description="Human-readable explanation, safe to show a user.")
    details: dict[str, Any] | None = Field(
        default=None, description="Machine-readable specifics, when there are any."
    )


class ErrorResponse(BaseModel):
    """`{"error": {...}}` — the only shape any `/api/v1` failure takes."""

    model_config = ConfigDict(frozen=True)

    error: ErrorBody


class Observed(BaseModel):
    """Mixin for anything observed rather than computed (`FR-UI-05`).

    `age_seconds` is derived on the server rather than left to the client to
    subtract, because the client's clock is not the one the observation was
    stamped against — and a client whose clock is a minute fast would
    otherwise compute a negative age for fresh data.
    """

    observed_at: datetime | None = Field(
        default=None, description="When the underlying observation was made (UTC)."
    )
    source: str | None = Field(
        default=None, description="journal, eddn or edsm (`D-02` precedence order)."
    )
    age_seconds: float | None = Field(
        default=None, description="Server-computed age of `observed_at`, in seconds."
    )


def age_of(observed_at: datetime | None) -> float | None:
    """Seconds since `observed_at`, or None when nothing was observed.

    Clamped at zero: a row stamped slightly in the future (clock skew on the
    writing client, which 03-ARCHITECTURE.md "Failure modes" allows for)
    should read as fresh, not as negative.
    """
    if observed_at is None:
        return None
    return max(0.0, (datetime.now(UTC) - observed_at).total_seconds())


__all__ = [
    "ErrorBody",
    "ErrorResponse",
    "Item",
    "Meta",
    "Observed",
    "Page",
    "age_of",
]
