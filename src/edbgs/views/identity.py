"""View models for the Phase 1 identity and tenancy pages.

Implements the rendering half of FR-UI-07 (squadron admin pages: members,
roles, invitations, settings) and the profile page in 05-API.md (`GET /me`).

Each `from_*` classmethod is the single mapping point from ORM row to
template data (CLAUDE.md), which is also where a value gets formatted for
display — a role label, a token's masked state, an audit diff — so a
template never has to decide anything.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from edbgs.auth import permissions
from edbgs.auth.principal import Principal
from edbgs.models.audit import AuditLog
from edbgs.models.enums import ContributionVisibility, MembershipStatus, Role
from edbgs.models.identity import Cmdr, User, UserCmdr
from edbgs.models.tenancy import Invitation, Membership, Squadron
from edbgs.models.tokens import ApiToken
from edbgs.views.base import CurrentUserView, SquadronNavView


class SquadronView(BaseModel):
    """A squadron as its own pages render it."""

    id: int
    slug: str
    name: str
    home_faction_name: str | None
    contribution_visibility: str
    created_at: datetime
    viewer_rank: int
    viewer_role: str

    @property
    def viewer_is_officer(self) -> bool:
        return self.viewer_rank >= permissions.OFFICER


class MemberView(BaseModel):
    """One row of the members table (`FR-UI-07`)."""

    user_id: int
    display_name: str
    email: str
    role: str
    status: str
    granted_at: datetime
    blocked_at: datetime | None
    is_blocked: bool
    # Which controls the *viewer* may render for this row. Computed from the
    # permission matrix here rather than in the template, so the buttons a
    # user sees and the actions the server accepts come from one source.
    can_promote_to: list[str]
    can_block: bool

    @classmethod
    def from_row(
        cls, membership: Membership, user: User, *, viewer_rank: int
    ) -> MemberView:
        promotions = [
            role.value
            for role in Role
            if permissions.can_change_role(viewer_rank, membership.role, role)
        ]
        return cls(
            user_id=user.id,
            display_name=user.display_name,
            email=user.email,
            role=membership.role.value,
            status=membership.status.value,
            granted_at=membership.granted_at,
            blocked_at=membership.blocked_at,
            is_blocked=membership.status is MembershipStatus.blocked,
            can_promote_to=promotions,
            can_block=permissions.can_block(viewer_rank, membership.role),
        )


class InvitationView(BaseModel):
    """One row of the invitations table.

    Carries no token: the plain value exists once, in the link shown at
    creation time (`FR-AUTH-02`, `NFR-SEC-01`).
    """

    id: int
    email: str
    role: str
    created_at: datetime
    expires_at: datetime
    accepted_at: datetime | None
    is_expired: bool

    @property
    def state(self) -> str:
        if self.accepted_at is not None:
            return "accepted"
        return "expired" if self.is_expired else "open"

    @classmethod
    def from_row(cls, invitation: Invitation, *, now: datetime) -> InvitationView:
        return cls(
            id=invitation.id,
            email=invitation.email,
            role=invitation.role.value,
            created_at=invitation.created_at,
            expires_at=invitation.expires_at,
            accepted_at=invitation.accepted_at,
            is_expired=invitation.accepted_at is None and invitation.expires_at <= now,
        )


class CmdrBindingView(BaseModel):
    """A CMDR bound to the signed-in user (`FR-AUTH-05`)."""

    cmdr_id: int
    fid: str
    name: str | None
    bound_at: datetime
    last_seen_at: datetime | None
    is_quarantined: bool

    @classmethod
    def from_row(cls, binding: UserCmdr, cmdr: Cmdr) -> CmdrBindingView:
        return cls(
            cmdr_id=cmdr.id,
            fid=cmdr.fid,
            name=cmdr.name,
            bound_at=binding.bound_at,
            last_seen_at=cmdr.last_seen_at,
            is_quarantined=cmdr.quarantined_at is not None,
        )


class ApiTokenView(BaseModel):
    """An API token as the profile page lists it — never the secret (`FR-AUTH-08`)."""

    id: int
    name: str
    scopes: list[str]
    created_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    @classmethod
    def from_row(cls, token: ApiToken) -> ApiTokenView:
        return cls(
            id=token.id,
            name=token.name,
            scopes=list(token.scopes),
            created_at=token.created_at,
            last_used_at=token.last_used_at,
            revoked_at=token.revoked_at,
        )


class AuditEntryView(BaseModel):
    """One audit row, with its before/after rendered as text (`FR-AUTH-09`)."""

    id: int
    at: datetime
    action: str
    actor_user_id: int | None
    squadron_id: int | None
    target_type: str
    target_id: str | None
    before: str | None
    after: str | None
    ip: str | None

    @staticmethod
    def _render(payload: dict[str, object] | None) -> str | None:
        if not payload:
            return None
        return ", ".join(f"{key}={value!r}" for key, value in sorted(payload.items()))

    @classmethod
    def from_row(cls, entry: AuditLog) -> AuditEntryView:
        return cls(
            id=entry.id,
            at=entry.at,
            action=entry.action,
            actor_user_id=entry.actor_user_id,
            squadron_id=entry.squadron_id,
            target_type=entry.target_type,
            target_id=entry.target_id,
            before=cls._render(entry.before),
            after=cls._render(entry.after),
            ip=entry.ip,
        )


class AdminUserView(BaseModel):
    """One row of `GET /admin/users` (`UC-13` step 2)."""

    id: int
    email: str
    display_name: str
    is_active: bool
    is_global_admin: bool
    created_at: datetime
    last_login_at: datetime | None
    privacy_notice_version: str | None

    @classmethod
    def from_row(cls, user: User) -> AdminUserView:
        return cls(
            id=user.id,
            email=user.email,
            display_name=user.display_name,
            is_active=user.is_active,
            is_global_admin=user.is_global_admin,
            created_at=user.created_at,
            last_login_at=user.last_login_at,
            privacy_notice_version=user.privacy_notice_version,
        )


class InvitationLandingView(BaseModel):
    """What the invitee sees at `GET /invite/{token}` before accepting."""

    squadron_name: str
    role: str
    email: str
    expires_at: datetime
    # True when an account already exists for the invited address: the
    # invitee signs in and re-opens the link instead of setting a password
    # (`FR-AUTH-07`, joining a second squadron).
    requires_sign_in: bool
    privacy_notice_version: str


VISIBILITY_CHOICES: list[tuple[str, str]] = [
    (ContributionVisibility.aggregate_only.value, "Aggregate only — no CMDR names"),
    (ContributionVisibility.officers.value, "Officers and above"),
    (ContributionVisibility.members.value, "All members"),
]


def current_user_view(principal: Principal) -> CurrentUserView:
    return CurrentUserView(
        id=principal.user.id,
        email=principal.user.email,
        display_name=principal.user.display_name,
        is_global_admin=principal.user.is_global_admin,
        privacy_notice_acknowledged=principal.has_acknowledged_privacy_notice,
    )


def squadron_nav(principal: Principal) -> list[SquadronNavView]:
    return [
        SquadronNavView(
            slug=entry.squadron.slug,
            name=entry.squadron.name,
            role=entry.role_label,
            is_officer=entry.rank >= permissions.OFFICER,
            is_admiral=entry.rank >= permissions.ADMIRAL,
        )
        for entry in principal.memberships
    ]


def squadron_from_row(
    squadron: Squadron, *, rank: int, home_faction_name: str | None
) -> SquadronView:
    return SquadronView(
        id=squadron.id,
        slug=squadron.slug,
        name=squadron.name,
        home_faction_name=home_faction_name,
        contribution_visibility=squadron.contribution_visibility.value,
        created_at=squadron.created_at,
        viewer_rank=rank,
        viewer_role=permissions.RANK_LABEL[min(rank, permissions.ADMIN)],
    )
