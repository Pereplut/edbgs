"""The query layer for squadron-scoped reads.

Implements FR-TEN-02: "Every read of scoped data is filtered by the
caller's squadron memberships at the query layer, not in templates."
CLAUDE.md states the same rule as a security bug class — a template that
filters by squadron is the failure mode this module exists to prevent.

Every function here takes a `Principal` (or an explicit squadron id already
resolved through one) and returns only rows that principal may see.
Soft-deleted squadrons (`squadron.deleted_at`) are excluded everywhere.
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.auth import permissions
from edbgs.auth.principal import Principal, SquadronMembership
from edbgs.models.audit import AuditLog
from edbgs.models.enums import MembershipStatus
from edbgs.models.galaxy import Faction
from edbgs.models.identity import Cmdr, User, UserCmdr
from edbgs.models.tenancy import Invitation, Membership, Squadron
from edbgs.models.tokens import ApiToken


async def load_user(session: AsyncSession, user_id: int) -> User | None:
    return await session.get(User, user_id)


async def load_user_by_email(session: AsyncSession, email: str) -> User | None:
    result = await session.execute(select(User).where(User.email == email))
    return result.scalar_one_or_none()


def _visible_squadrons_stmt() -> Select[tuple[Squadron]]:
    return select(Squadron).where(Squadron.deleted_at.is_(None)).order_by(Squadron.name)


async def load_principal(session: AsyncSession, user: User) -> Principal:
    """Assemble the caller's memberships.

    A global admin is given an entry for every live squadron with rank
    `ADMIN` and no membership row — they are not a member, they outrank the
    concept (01-REQUIREMENTS.md, "`admin` which is global").
    """
    if user.is_global_admin:
        squadrons = (await session.execute(_visible_squadrons_stmt())).scalars().all()
        entries = tuple(
            SquadronMembership(squadron=squadron, membership=None, rank=permissions.ADMIN)
            for squadron in squadrons
        )
        return Principal(user=user, memberships=entries)

    stmt = (
        select(Membership, Squadron)
        .join(Squadron, Squadron.id == Membership.squadron_id)
        .where(Membership.user_id == user.id, Squadron.deleted_at.is_(None))
        .order_by(Squadron.name)
    )
    rows = (await session.execute(stmt)).all()
    entries = tuple(
        SquadronMembership(
            squadron=squadron,
            membership=membership,
            rank=permissions.membership_rank(membership.role, membership.status),
        )
        for membership, squadron in rows
        # A blocked membership ranks NONE and the squadron disappears from
        # the caller's world entirely (06-PLAN.md: "Blocking a pilot removes
        # their access to that squadron only").
        if membership.status is MembershipStatus.active
    )
    return Principal(user=user, memberships=entries)


async def list_squadron_members(
    session: AsyncSession, squadron_id: int
) -> Sequence[tuple[Membership, User]]:
    stmt = (
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.squadron_id == squadron_id)
        .order_by(User.display_name)
    )
    return [(membership, user) for membership, user in (await session.execute(stmt)).all()]


async def get_membership(
    session: AsyncSession, squadron_id: int, user_id: int
) -> Membership | None:
    return await session.get(Membership, (user_id, squadron_id))


async def list_squadron_invitations(
    session: AsyncSession, squadron_id: int
) -> Sequence[Invitation]:
    stmt = (
        select(Invitation)
        .where(Invitation.squadron_id == squadron_id)
        .order_by(Invitation.created_at.desc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def load_invitation_by_token_hash(
    session: AsyncSession, token_hash: str
) -> Invitation | None:
    result = await session.execute(
        select(Invitation).where(Invitation.token_hash == token_hash)
    )
    return result.scalar_one_or_none()


async def list_user_cmdrs(session: AsyncSession, user_id: int) -> Sequence[tuple[UserCmdr, Cmdr]]:
    stmt = (
        select(UserCmdr, Cmdr)
        .join(Cmdr, Cmdr.id == UserCmdr.cmdr_id)
        .where(UserCmdr.user_id == user_id)
        .order_by(Cmdr.name)
    )
    return [(binding, cmdr) for binding, cmdr in (await session.execute(stmt)).all()]


async def load_cmdr_by_fid(session: AsyncSession, fid: str) -> Cmdr | None:
    result = await session.execute(select(Cmdr).where(Cmdr.fid == fid))
    return result.scalar_one_or_none()


async def load_cmdr_binding(session: AsyncSession, cmdr_id: int) -> UserCmdr | None:
    return await session.get(UserCmdr, cmdr_id)


async def list_user_tokens(session: AsyncSession, user_id: int) -> Sequence[ApiToken]:
    stmt = (
        select(ApiToken)
        .where(ApiToken.user_id == user_id)
        .order_by(ApiToken.revoked_at.is_(None).desc(), ApiToken.created_at.desc())
    )
    return list((await session.execute(stmt)).scalars().all())


async def list_audit_entries(
    session: AsyncSession,
    principal: Principal,
    *,
    squadron_id: int | None = None,
    limit: int = 200,
) -> Sequence[AuditLog]:
    """Audit rows the principal may read (`FR-AUTH-09` "View audit log" row).

    Admin sees everything. An officer or admiral sees their own squadrons.
    A pilot sees only their own actions. The scoping happens here, in SQL,
    for the same reason as every other scoped read (`FR-TEN-02`).
    """
    stmt = select(AuditLog).order_by(AuditLog.at.desc()).limit(limit)

    if principal.is_global_admin:
        if squadron_id is not None:
            stmt = stmt.where(AuditLog.squadron_id == squadron_id)
        return list((await session.execute(stmt)).scalars().all())

    officer_squadron_ids = [
        entry.squadron.id
        for entry in principal.memberships
        if permissions.can_view_squadron_audit(entry.rank)
    ]
    if squadron_id is not None:
        if squadron_id not in officer_squadron_ids:
            return []
        stmt = stmt.where(AuditLog.squadron_id == squadron_id)
    elif officer_squadron_ids:
        stmt = stmt.where(
            AuditLog.squadron_id.in_(officer_squadron_ids)
            | (AuditLog.actor_user_id == principal.user.id)
        )
    else:
        stmt = stmt.where(AuditLog.actor_user_id == principal.user.id)

    return list((await session.execute(stmt)).scalars().all())


async def load_faction(session: AsyncSession, faction_id: int) -> Faction | None:
    """Galaxy reference data is global and shared, so this needs no scoping
    (`FR-TEN-01`).
    """
    return await session.get(Faction, faction_id)


async def load_squadron_by_id(session: AsyncSession, squadron_id: int) -> Squadron | None:
    """Unscoped lookup by id. Only for callers holding a row that already
    references the squadron (an invitation the caller proved possession of).
    """
    squadron = await session.get(Squadron, squadron_id)
    if squadron is None or squadron.deleted_at is not None:
        return None
    return squadron


async def load_squadron_by_slug(session: AsyncSession, slug: str) -> Squadron | None:
    """Unscoped lookup. Only for callers that have already checked authority
    (squadron creation's slug-collision check, and the CLI).
    """
    result = await session.execute(
        select(Squadron).where(Squadron.slug == slug, Squadron.deleted_at.is_(None))
    )
    return result.scalar_one_or_none()


async def list_all_users(session: AsyncSession) -> Sequence[User]:
    """Admin-only listing (`GET /admin/users`); callers must check `is_global_admin`."""
    return list((await session.execute(select(User).order_by(User.email))).scalars().all())
