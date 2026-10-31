"""Shared template context.

CLAUDE.md: "Never pass an ORM object to a template — map to a Pydantic view
model." Everything a Jinja template touches is defined here or in a sibling
module, so a lazy-loading relationship can never turn a render into a
database round trip, and so a template cannot reach a field the view layer
did not deliberately expose.

`PageContext` also carries the CSRF token (`NFR-SEC-02`) and the navigation
the layout needs, which is why every rendered route builds one.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

FlashLevel = Literal["success", "error", "info"]

# `FR-UI-05` marks data stale after two ticks. Ticks arrive in Phase 5, so
# until `tick` exists the threshold is a wall-clock stand-in for "about two
# BGS days". Phase 5 replaces the constant with a real tick count; the
# rendering does not change.
#
# Lives here rather than beside any one page because every observed value in
# the product carries an age, and three view modules now render one.
STALE_AFTER_SECONDS = 2 * 26 * 3600


def age_label(seconds: float | None) -> str:
    """Human age, coarse on purpose: nobody needs seconds on a two-day-old value."""
    if seconds is None:
        return "never"
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} d ago"



class FlashMessage(BaseModel):
    """A one-shot message rendered above the page body."""

    level: FlashLevel
    text: str
    # Rendered in a `<code>` block for values the user must copy once and
    # cannot retrieve later (an invitation link, a new API token).
    copyable: str | None = None


class SquadronNavView(BaseModel):
    """One squadron in the switcher (`FR-UI-10`)."""

    slug: str
    name: str
    role: str
    is_officer: bool
    is_admiral: bool


class CurrentUserView(BaseModel):
    """The signed-in account, as the layout needs it."""

    id: int
    email: str
    display_name: str
    is_global_admin: bool
    privacy_notice_acknowledged: bool


class PageContext(BaseModel):
    """Everything every page needs: identity, navigation, CSRF, messages."""

    title: str
    user: CurrentUserView | None = None
    squadrons: list[SquadronNavView] = []
    active_slug: str | None = None
    csrf_token: str = ""
    can_create_squadron: bool = False
    flashes: list[FlashMessage] = []
    # The raw-event retention window, in days (`OQ-05`). On the page because
    # `NFR-PRIV-04` requires the privacy notice to *state* the period rather
    # than gesture at "a schedule set by the operator" - and because the
    # notice is a partial included from several pages, each of which would
    # otherwise be a place to forget it.
    retention_days: int = 180
    # True while the deployment is closed for writes (`NFR-OPS-07`). On the
    # page so the banner is on every template at once rather than something
    # each one has to remember; the refusal itself is middleware's job.
    maintenance: bool = False

    @property
    def is_admin(self) -> bool:
        return self.user is not None and self.user.is_global_admin
