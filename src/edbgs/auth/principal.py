"""The authenticated caller and the squadrons they can act in.

Implements FR-AUTH-07 (a user may belong to several squadrons with an
independent role in each) and supports FR-TEN-02 by carrying the membership
set that every scoped query filters on.

A `Principal` is assembled once per request from the session cookie (or, from
Phase 8, a bearer token, which inherits its owner's memberships per
FR-API-03) and is read-only thereafter.
"""

from __future__ import annotations

from dataclasses import dataclass

from edbgs.auth import permissions
from edbgs.models.enums import Role
from edbgs.models.identity import User
from edbgs.models.tenancy import Membership, Squadron


@dataclass(frozen=True, slots=True)
class SquadronMembership:
    """One squadron the principal can see, with the rank they hold in it."""

    squadron: Squadron
    membership: Membership | None
    rank: int

    @property
    def role_label(self) -> str:
        if self.membership is None:
            return "admin"
        return str(self.membership.role.value)


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated caller, with their memberships resolved."""

    user: User
    memberships: tuple[SquadronMembership, ...]

    @property
    def is_global_admin(self) -> bool:
        return self.user.is_global_admin

    @property
    def has_acknowledged_privacy_notice(self) -> bool:
        """NFR-PRIV-04: an unacknowledged account cannot upload."""
        return self.user.privacy_notice_accepted_at is not None

    def for_slug(self, slug: str) -> SquadronMembership | None:
        """The membership entry for `slug`, or None if the caller has none.

        A caller with no membership must receive `404`, never `403`
        (05-API.md: "do not leak existence"), so this deliberately does not
        distinguish "no such squadron" from "not a member".
        """
        for entry in self.memberships:
            if entry.squadron.slug == slug:
                return entry
        return None

    def rank_in(self, slug: str) -> int:
        entry = self.for_slug(slug)
        return entry.rank if entry is not None else permissions.NONE

    @property
    def holds_admiral_anywhere(self) -> bool:
        return any(
            entry.membership is not None and entry.membership.role is Role.admiral
            for entry in self.memberships
        )

    @property
    def can_create_squadron(self) -> bool:
        return permissions.can_create_squadron(
            is_global_admin=self.is_global_admin,
            holds_admiral_anywhere=self.holds_admiral_anywhere,
        )
