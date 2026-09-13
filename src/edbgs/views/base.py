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

    @property
    def is_admin(self) -> bool:
        return self.user is not None and self.user.is_global_admin
