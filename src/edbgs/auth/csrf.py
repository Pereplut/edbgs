"""CSRF protection for state-changing form posts.

Implements the CSRF half of NFR-SEC-02. The token is the per-session secret
minted in `edbgs.auth.sessions.new_session`, rendered into every form and
compared in constant time on POST.

`SameSite=Lax` already blocks the cross-site form post in current browsers;
this is the second layer, and the one that does not depend on the browser.
"""

from __future__ import annotations

from edbgs.auth.secrets import tokens_equal
from edbgs.auth.sessions import SessionData

CSRF_FIELD_NAME = "csrf_token"


def csrf_token_valid(session: SessionData | None, submitted: str | None) -> bool:
    """True when `submitted` matches the session's CSRF secret."""
    if session is None or not submitted:
        return False
    return tokens_equal(session.csrf, submitted)
