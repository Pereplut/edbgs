"""Cursor pagination for `/api/v1` lists.

Implements 05-API.md "Pagination and shape": `?cursor=`, `limit` ≤ 200, and
an opaque `next_cursor` in the envelope.

**Keyset, not offset.** A cursor carries the sort key of the last row
returned, and the next page asks for rows after it. `OFFSET 400` would
re-read and discard four hundred rows on every page, and — worse for data
that moves — would silently skip or repeat rows when an observation lands
between two requests. The keys used are stable ones (`SystemAddress`, a
tick id, a `captured_at`), never a row number.

**Opaque, not secret.** The cursor is base64url over JSON, so it is
readable by anyone who cares to look, and that is fine: it names a position
in a result set the caller is already authorised to read. Tenancy is never
carried in the cursor — it is re-derived from the caller's principal on
every request (`FR-TEN-02`, CLAUDE.md domain rule 7), so a hand-edited
cursor can reorder a caller's own page and cannot reach another squadron's
rows.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable
from typing import Any

from edbgs.auth.errors import validation_failed

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
"""05-API.md: "limit ≤ 200"."""

# A cursor is a handful of scalars. Anything larger did not come from us,
# and decoding it would mean parsing an arbitrary-sized payload from an
# untrusted client (`NFR-SEC-03`).
MAX_CURSOR_BYTES = 1024


def clamp_limit(limit: int | None) -> int:
    """The page size to use, refusing a nonsensical one rather than guessing.

    A client that asks for 10 000 rows has misread the contract, and
    silently returning 200 would hide that until it bit them on a partial
    page they never expected (`05-API.md`).
    """
    if limit is None:
        return DEFAULT_LIMIT
    if limit < 1:
        raise validation_failed("`limit` must be at least 1.", limit=limit)
    if limit > MAX_LIMIT:
        raise validation_failed(
            f"`limit` must be {MAX_LIMIT} or less.", limit=limit, max_limit=MAX_LIMIT
        )
    return limit


def encode_cursor(values: dict[str, Any]) -> str:
    """Pack the last row's sort keys into an opaque cursor."""
    raw = json.dumps(values, separators=(",", ":"), default=str).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str | None) -> dict[str, Any]:
    """Unpack a cursor, or `{}` when there is none.

    Every failure mode — wrong padding, not base64, not JSON, not an object
    — is one error: the client cannot act differently on any of them, and
    the only sound response to a cursor we did not issue is to refuse it
    rather than start from the beginning. Silently serving page one for a
    corrupt cursor is how a paging loop becomes infinite.
    """
    if not cursor:
        return {}
    if len(cursor) > MAX_CURSOR_BYTES:
        raise validation_failed("`cursor` is not a cursor this server issued.")

    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        decoded = json.loads(raw)
    except (binascii.Error, UnicodeEncodeError, ValueError):
        raise validation_failed(
            "`cursor` is not a cursor this server issued."
        ) from None
    if not isinstance(decoded, dict):
        raise validation_failed("`cursor` is not a cursor this server issued.")
    return {str(key): value for key, value in decoded.items()}


def cursor_int(cursor: dict[str, Any], key: str) -> int | None:
    """One integer key out of a decoded cursor, or None if absent.

    Validated here rather than at the query, because a cursor is untrusted
    input and `WHERE id < :value` with a string in `:value` is a 500 the
    client cannot read (`NFR-SEC-03`).
    """
    if key not in cursor:
        return None
    value = cursor[key]
    # `bool` is an `int` in Python, and a cursor carrying `true` where an id
    # belongs did not come from `encode_cursor`.
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    raise validation_failed("`cursor` is not a cursor this server issued.")


def next_cursor_for[R](
    rows: list[R], limit: int, build: Callable[[R], dict[str, Any]]
) -> str | None:
    """The cursor for the page after `rows`, or None when this page is the last.

    Takes the page already trimmed to `limit`, so "a full page" is the only
    signal that more may exist. That can produce one empty final page, which
    is the standard keyset trade and is cheaper than counting the whole
    result set on every request to avoid it.
    """
    if len(rows) < limit:
        return None
    return encode_cursor(build(rows[-1]))


__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "clamp_limit",
    "cursor_int",
    "decode_cursor",
    "encode_cursor",
    "next_cursor_for",
]
