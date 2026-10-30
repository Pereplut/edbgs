"""The parts of the API contract that need no database.

Header parsing (`edbgs.auth.bearer`) and cursor pagination
(`edbgs.api.v1.pagination`) are pure functions over untrusted input, so they
belong in the fast tier: a malformed `Authorization` header and a
hand-edited cursor are exactly the inputs that should still be covered when
`pytest` runs with no services up (06-PLAN.md Phase 0).

The authenticated behaviour those functions feed into — 401s, scopes,
revocation — is in `test_api_auth.py`, which needs a real database.
"""

from __future__ import annotations

import pytest

from edbgs.api.v1.pagination import clamp_limit, decode_cursor, encode_cursor
from edbgs.auth.bearer import extract_bearer
from edbgs.auth.errors import ServiceError


class TestHeaderParsing:
    """A header is parsed, not guessed at (`edbgs.auth.bearer`)."""

    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            ("Bearer abc123", "abc123"),
            ("bearer abc123", "abc123"),  # schemes are case-insensitive
            ("Bearer   abc123  ", "abc123"),
            (None, None),
            ("", None),
            ("abc123", None),  # no scheme is not a bearer token
            ("Basic abc123", None),
            ("Bearer", None),
            ("Bearer    ", None),
        ],
    )
    def test_it_reads_only_a_well_formed_bearer_header(
        self, header: str | None, expected: str | None
    ) -> None:
        assert extract_bearer(header) == expected


class TestPagination:
    """05-API.md "Pagination and shape"."""

    def test_a_cursor_round_trips(self) -> None:
        assert decode_cursor(encode_cursor({"id": 17})) == {"id": 17}

    def test_no_cursor_is_the_first_page(self) -> None:
        assert decode_cursor(None) == {}
        assert decode_cursor("") == {}

    @pytest.mark.parametrize(
        "cursor",
        [
            "not-base64-!!",
            "YWJj",  # valid base64, not JSON
            "WzEsMl0",  # valid JSON, not an object
            "x" * 2000,
        ],
    )
    def test_a_cursor_we_did_not_issue_is_refused(self, cursor: str) -> None:
        """Serving page one for a corrupt cursor is how a paging loop hangs."""
        with pytest.raises(ServiceError) as caught:
            decode_cursor(cursor)

        assert caught.value.code == "validation_failed"


    @pytest.mark.parametrize("limit", [0, -1, 201, 10_000])
    def test_a_limit_outside_the_contract_is_refused(self, limit: int) -> None:
        """05-API.md caps a page at 200; silently clamping would hide the bug."""
        with pytest.raises(ServiceError) as caught:
            clamp_limit(limit)

        assert caught.value.code == "validation_failed"

    def test_an_absent_limit_takes_the_default(self) -> None:
        assert clamp_limit(None) == 50
        assert clamp_limit(200) == 200
