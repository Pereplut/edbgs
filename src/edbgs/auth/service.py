"""Identity and tenancy operations.

Implements FR-AUTH-01..09 and FR-TEN-01/03/06. Every function here is the
single place a given privileged change happens, so that the matching audit
write (`FR-AUTH-09`) cannot be forgotten by a new caller: the route layer
calls these, never the ORM directly.

None of these commit. The caller owns the transaction, so an action and its
audit row land together (see `edbgs.auth.audit.record`).
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.auth import audit, permissions, queries
from edbgs.auth.audit import AuditAction
from edbgs.auth.errors import (
    ServiceError,
    cmdr_claimed,
    conflict,
    forbidden,
    not_found,
    validation_failed,
)
from edbgs.auth.passwords import (
    hash_password,
    needs_rehash,
    password_policy_error,
    verify_password,
)
from edbgs.auth.principal import Principal
from edbgs.auth.secrets import generate_token, hash_token
from edbgs.models.enums import ContributionVisibility, MembershipStatus, Role, TokenScope
from edbgs.models.galaxy import Faction
from edbgs.models.identity import Cmdr, User, UserCmdr
from edbgs.models.tenancy import Invitation, Membership, Squadron
from edbgs.models.tokens import ApiToken
from edbgs.settings import Settings

# `StationFaction: {"Name": "FleetCarrier"}` is a synthetic marker, not a
# minor faction (04-DATA-MODEL.md "Notes from the sample data"; CLAUDE.md
# domain rule 3). Guarded at every entry point that can create a faction row.
SYNTHETIC_FACTION_NAMES = frozenset({"FleetCarrier"})

# A hash of a value nobody knows, used only to spend comparable time on the
# unknown-account login path. Generated at import, never stored.
_TIMING_DECOY_HASH = hash_password(generate_token())

_SLUG_STRIP = re.compile(r"[^a-z0-9]+")
_FID_PATTERN = re.compile(r"^F[0-9]{1,20}$")


def now() -> datetime:
    """Timezone-aware UTC. The only clock this package reads (`NFR-QUAL-03`)."""
    return datetime.now(UTC)


def normalise_email(raw: str) -> str:
    return raw.strip().lower()


def slugify(value: str) -> str:
    """A URL slug for a squadron. Non-ASCII names normalise rather than vanish."""
    decomposed = unicodedata.normalize("NFKD", value)
    ascii_only = decomposed.encode("ascii", "ignore").decode("ascii").lower()
    return _SLUG_STRIP.sub("-", ascii_only).strip("-")[:64]


# ---------------------------------------------------------------------------
# Authentication (FR-AUTH-03, FR-AUTH-04)
# ---------------------------------------------------------------------------


async def authenticate(
    session: AsyncSession, *, email: str, password: str, ip: str | None
) -> User | None:
    """Verify credentials and stamp `last_login_at`, or return None.

    Returns the same None for "no such account", "wrong password" and
    "disabled account" so the response cannot be used to enumerate users.
    A failed attempt against a *known* account is audited (`FR-AUTH-09`);
    an attempt against an unknown address is not, so the audit log does not
    become a list of addresses someone guessed.
    """
    user = await queries.load_user_by_email(session, normalise_email(email))
    if user is None:
        # Spend comparable time on the unknown-account path so response
        # timing does not answer "does this address have an account?".
        verify_password(_TIMING_DECOY_HASH, password)
        return None

    password_ok = verify_password(user.password_hash, password)
    if not password_ok or not user.is_active:
        audit.record(
            session,
            action=AuditAction.login_failed,
            target_type="user",
            target_id=str(user.id),
            actor_user_id=user.id,
            after={"reason": "bad_password" if not password_ok else "account_disabled"},
            ip=ip,
        )
        return None

    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    user.last_login_at = now()
    return user


async def change_password(
    session: AsyncSession,
    *,
    user: User,
    current_password: str,
    new_password: str,
    ip: str | None,
) -> None:
    """Change a password and invalidate every other session (`FR-AUTH-04`).

    Bumping `session_epoch` invalidates every cookie issued for this account,
    including the caller's; the route re-issues the caller's cookie at the new
    epoch so the session that made the change survives and the others do not.
    """
    if not verify_password(user.password_hash, current_password):
        raise validation_failed("Current password is incorrect.")

    policy_error = password_policy_error(new_password)
    if policy_error is not None:
        raise validation_failed(policy_error)

    if verify_password(user.password_hash, new_password):
        raise validation_failed("New password must differ from the current one.")

    user.password_hash = hash_password(new_password)
    user.session_epoch += 1

    audit.record(
        session,
        action=AuditAction.password_changed,
        target_type="user",
        target_id=str(user.id),
        actor_user_id=user.id,
        after={"session_epoch": user.session_epoch},
        ip=ip,
    )


# ---------------------------------------------------------------------------
# Squadrons (FR-TEN-01/03/06, UC-12)
# ---------------------------------------------------------------------------


async def create_squadron(
    session: AsyncSession, *, principal: Principal, name: str, ip: str | None
) -> Squadron:
    """Create a squadron. Admiral of some squadron, or admin (`UC-12`)."""
    if not principal.can_create_squadron:
        raise forbidden("Only an admiral or an admin may create a squadron.")

    name = name.strip()
    if not name:
        raise validation_failed("Squadron name is required.")

    slug = slugify(name)
    if not slug:
        raise validation_failed("Squadron name must contain at least one letter or digit.")
    if await queries.load_squadron_by_slug(session, slug) is not None:
        raise conflict(f"A squadron with the URL slug {slug!r} already exists.", slug=slug)

    squadron = Squadron(
        name=name,
        slug=slug,
        contribution_visibility=ContributionVisibility.officers,
        settings={},
    )
    session.add(squadron)
    await session.flush()

    # The creator becomes an admiral of the new squadron unless they are a
    # global admin, who needs no membership to act (and should not silently
    # acquire one).
    if not principal.is_global_admin:
        session.add(
            Membership(
                user_id=principal.user.id,
                squadron_id=squadron.id,
                role=Role.admiral,
                status=MembershipStatus.active,
                granted_by=principal.user.id,
            )
        )

    audit.record(
        session,
        action=AuditAction.squadron_created,
        target_type="squadron",
        target_id=str(squadron.id),
        actor_user_id=principal.user.id,
        squadron_id=squadron.id,
        after={"name": squadron.name, "slug": squadron.slug},
        ip=ip,
    )
    return squadron


async def delete_squadron(
    session: AsyncSession, *, principal: Principal, squadron: Squadron, ip: str | None
) -> None:
    """Soft-delete (`UC-12` step 3). Galaxy data is never deleted with a squadron."""
    if not permissions.can_delete_squadron(principal.rank_in(squadron.slug)):
        raise forbidden("Only an admiral of this squadron or an admin may delete it.")
    if squadron.deleted_at is not None:
        return

    squadron.deleted_at = now()
    audit.record(
        session,
        action=AuditAction.squadron_deleted,
        target_type="squadron",
        target_id=str(squadron.id),
        actor_user_id=principal.user.id,
        squadron_id=squadron.id,
        before={"deleted_at": None},
        after={"deleted_at": squadron.deleted_at.isoformat()},
        ip=ip,
    )


async def get_or_create_faction(session: AsyncSession, name: str) -> Faction:
    """Resolve a faction by name, creating the reference row on first use.

    Refuses the synthetic `FleetCarrier` name outright (CLAUDE.md domain
    rule 3) — it arrives from journals as a `StationFaction.Name` and is not
    a minor faction.
    """
    name = name.strip()
    if not name:
        raise validation_failed("Faction name is required.")
    if name in SYNTHETIC_FACTION_NAMES:
        raise validation_failed(
            f"{name!r} is a synthetic station-faction marker, not a minor faction."
        )

    result = await session.execute(select(Faction).where(Faction.name == name))
    existing = result.scalar_one_or_none()
    if existing is not None:
        return existing

    faction = Faction(name=name)
    session.add(faction)
    await session.flush()
    return faction


async def update_squadron_settings(
    session: AsyncSession,
    *,
    principal: Principal,
    squadron: Squadron,
    home_faction_name: str | None,
    contribution_visibility: ContributionVisibility,
    ip: str | None,
) -> None:
    """Set home faction and contribution visibility (`FR-TEN-03/06`, `AS-07`)."""
    if not permissions.can_manage_settings(principal.rank_in(squadron.slug)):
        raise forbidden("Only an officer of this squadron may change its settings.")

    before = {
        "home_faction_id": squadron.home_faction_id,
        "contribution_visibility": squadron.contribution_visibility.value,
    }

    if home_faction_name and home_faction_name.strip():
        faction = await get_or_create_faction(session, home_faction_name)
        squadron.home_faction_id = faction.id
    else:
        squadron.home_faction_id = None

    squadron.contribution_visibility = contribution_visibility

    audit.record(
        session,
        action=AuditAction.squadron_settings_changed,
        target_type="squadron",
        target_id=str(squadron.id),
        actor_user_id=principal.user.id,
        squadron_id=squadron.id,
        before=before,
        after={
            "home_faction_id": squadron.home_faction_id,
            "contribution_visibility": squadron.contribution_visibility.value,
        },
        ip=ip,
    )


# ---------------------------------------------------------------------------
# Invitations (FR-AUTH-01/02, UC-11)
# ---------------------------------------------------------------------------


async def create_invitation(
    session: AsyncSession,
    *,
    principal: Principal,
    squadron: Squadron,
    email: str,
    role: Role,
    settings: Settings,
    ip: str | None,
) -> tuple[Invitation, str]:
    """Issue a single-use, expiring invitation. Returns the row and the plain token.

    The plain token is returned once, to be rendered into a copy-paste link
    (`AS-05`: no mail server in v1); only its SHA-256 hash is stored
    (`NFR-SEC-01`).
    """
    rank = principal.rank_in(squadron.slug)
    if not permissions.can_invite(rank, role):
        raise forbidden(
            f"A {permissions.RANK_LABEL[rank]} may not invite at role {role.value}."
        )

    email = normalise_email(email)
    if "@" not in email:
        raise validation_failed("A valid email address is required.")

    token = generate_token()
    invitation = Invitation(
        squadron_id=squadron.id,
        email=email,
        role=role,
        token_hash=hash_token(token),
        created_by=principal.user.id,
        expires_at=now() + timedelta(hours=settings.invitation_ttl_hours),
    )
    session.add(invitation)
    await session.flush()

    audit.record(
        session,
        action=AuditAction.invitation_created,
        target_type="invitation",
        target_id=str(invitation.id),
        actor_user_id=principal.user.id,
        squadron_id=squadron.id,
        after={
            "email": email,
            "role": role.value,
            "expires_at": invitation.expires_at.isoformat(),
        },
        ip=ip,
    )
    return invitation, token


async def load_open_invitation(session: AsyncSession, token: str) -> Invitation:
    """Return a usable invitation for `token`, or raise.

    Single-use and expiring (`FR-AUTH-02`): an already-accepted or expired
    token is refused with a message the invitee can act on (`UC-11` 3a).
    """
    invitation = await queries.load_invitation_by_token_hash(session, hash_token(token))
    if invitation is None:
        raise not_found("This invitation link is not valid.")
    if invitation.accepted_at is not None:
        raise conflict("This invitation has already been used.")
    if invitation.expires_at <= now():
        raise conflict("This invitation has expired. Ask for a new one.")
    return invitation


async def accept_invitation_as_new_user(
    session: AsyncSession,
    *,
    invitation: Invitation,
    display_name: str,
    password: str,
    privacy_notice_acknowledged: bool,
    settings: Settings,
    ip: str | None,
) -> User:
    """Create the invited account and its membership.

    NFR-PRIV-04: the privacy notice is shown and acknowledged here, and the
    acknowledged version and timestamp are recorded on the account. Refusing
    without it is the point — an unacknowledged account cannot upload.
    """
    if not privacy_notice_acknowledged:
        raise validation_failed("You must acknowledge the privacy notice to continue.")

    display_name = display_name.strip()
    if not display_name:
        raise validation_failed("A display name is required.")

    policy_error = password_policy_error(password)
    if policy_error is not None:
        raise validation_failed(policy_error)

    if await queries.load_user_by_email(session, invitation.email) is not None:
        raise conflict(
            "An account already exists for this address. Sign in first, then open "
            "the invitation link again."
        )

    user = User(
        email=invitation.email,
        display_name=display_name,
        password_hash=hash_password(password),
        privacy_notice_version=settings.privacy_notice_version,
        privacy_notice_accepted_at=now(),
    )
    session.add(user)
    await session.flush()

    await _accept_invitation_common(session, invitation=invitation, user=user, ip=ip)
    return user


async def accept_invitation_as_existing_user(
    session: AsyncSession,
    *,
    invitation: Invitation,
    user: User,
    settings: Settings,
    privacy_notice_acknowledged: bool,
    ip: str | None,
) -> None:
    """Add an existing account to a second squadron (`FR-AUTH-07`).

    The invitation is bound to an address, so it may only be redeemed by the
    account holding that address; anything else would let a forwarded link
    graft membership onto an unrelated account.
    """
    if user.email != invitation.email:
        raise forbidden("This invitation was issued to a different email address.")

    if user.privacy_notice_accepted_at is None:
        if not privacy_notice_acknowledged:
            raise validation_failed("You must acknowledge the privacy notice to continue.")
        user.privacy_notice_version = settings.privacy_notice_version
        user.privacy_notice_accepted_at = now()

    await _accept_invitation_common(session, invitation=invitation, user=user, ip=ip)


async def _accept_invitation_common(
    session: AsyncSession, *, invitation: Invitation, user: User, ip: str | None
) -> None:
    existing = await queries.get_membership(session, invitation.squadron_id, user.id)
    if existing is None:
        session.add(
            Membership(
                user_id=user.id,
                squadron_id=invitation.squadron_id,
                role=invitation.role,
                status=MembershipStatus.active,
                granted_by=invitation.created_by,
            )
        )
    elif existing.status is MembershipStatus.blocked:
        raise forbidden("This membership is blocked. Ask an officer to unblock it.")

    invitation.accepted_at = now()
    invitation.accepted_user_id = user.id

    audit.record(
        session,
        action=AuditAction.invitation_accepted,
        target_type="invitation",
        target_id=str(invitation.id),
        actor_user_id=user.id,
        squadron_id=invitation.squadron_id,
        after={
            "user_id": user.id,
            "role": invitation.role.value,
            "privacy_notice_version": user.privacy_notice_version,
        },
        ip=ip,
    )


# ---------------------------------------------------------------------------
# Memberships (role matrix, UC-12)
# ---------------------------------------------------------------------------


async def set_membership_role(
    session: AsyncSession,
    *,
    principal: Principal,
    squadron: Squadron,
    target_user_id: int,
    new_role: Role,
    ip: str | None,
) -> Membership:
    """Promote or demote within one squadron. Never touches other squadrons."""
    membership = await queries.get_membership(session, squadron.id, target_user_id)
    if membership is None:
        raise not_found("That user is not a member of this squadron.")

    rank = principal.rank_in(squadron.slug)
    if not permissions.can_change_role(rank, membership.role, new_role):
        raise forbidden(
            f"A {permissions.RANK_LABEL[rank]} may not change a "
            f"{membership.role.value} to {new_role.value}."
        )

    before = {"role": membership.role.value}
    membership.role = new_role
    membership.granted_by = principal.user.id
    membership.granted_at = now()

    audit.record(
        session,
        action=AuditAction.membership_role_changed,
        target_type="membership",
        target_id=f"{squadron.id}:{target_user_id}",
        actor_user_id=principal.user.id,
        squadron_id=squadron.id,
        before=before,
        after={"role": new_role.value},
        ip=ip,
    )
    return membership


async def set_membership_blocked(
    session: AsyncSession,
    *,
    principal: Principal,
    squadron: Squadron,
    target_user_id: int,
    blocked: bool,
    ip: str | None,
) -> Membership:
    """Block or unblock a pilot's membership in this squadron only (`AS-06`)."""
    membership = await queries.get_membership(session, squadron.id, target_user_id)
    if membership is None:
        raise not_found("That user is not a member of this squadron.")

    rank = principal.rank_in(squadron.slug)
    if not permissions.can_block(rank, membership.role):
        raise forbidden(
            f"A {permissions.RANK_LABEL[rank]} may only block a pilot's membership."
        )

    before = {"status": membership.status.value}
    if blocked:
        membership.status = MembershipStatus.blocked
        membership.blocked_by = principal.user.id
        membership.blocked_at = now()
    else:
        membership.status = MembershipStatus.active
        membership.blocked_by = None
        membership.blocked_at = None

    audit.record(
        session,
        action=(
            AuditAction.membership_blocked if blocked else AuditAction.membership_unblocked
        ),
        target_type="membership",
        target_id=f"{squadron.id}:{target_user_id}",
        actor_user_id=principal.user.id,
        squadron_id=squadron.id,
        before=before,
        after={"status": membership.status.value},
        ip=ip,
    )
    return membership


# ---------------------------------------------------------------------------
# CMDR bindings (FR-AUTH-05/06)
# ---------------------------------------------------------------------------


async def bind_cmdr(
    session: AsyncSession, *, user: User, fid: str, name: str | None, ip: str | None
) -> Cmdr:
    """Bind a CMDR to `user`, keyed on the stable FID.

    A CMDR binds to exactly one user; attempting to bind a claimed FID fails
    and is written to the audit log (`FR-AUTH-06`).
    """
    fid = fid.strip().upper()
    if not _FID_PATTERN.match(fid):
        raise validation_failed(
            "A Frontier ID looks like F2899320 — find it in the Commander "
            "or LoadGame line of a journal file."
        )

    cmdr = await queries.load_cmdr_by_fid(session, fid)
    if cmdr is None:
        cmdr = Cmdr(fid=fid, name=(name or "").strip() or None, name_updated_at=now())
        session.add(cmdr)
        await session.flush()

    binding = await queries.load_cmdr_binding(session, cmdr.id)
    if binding is not None:
        if binding.user_id == user.id:
            return cmdr
        audit.record(
            session,
            action=AuditAction.cmdr_bind_refused,
            target_type="cmdr",
            target_id=str(cmdr.id),
            actor_user_id=user.id,
            after={"fid": fid, "reason": "already_bound"},
            ip=ip,
        )
        raise cmdr_claimed(
            "That commander is already bound to another account. If this is "
            "yours, an admin can resolve it.",
            fid=fid,
        )

    session.add(UserCmdr(cmdr_id=cmdr.id, user_id=user.id, bound_by=user.id))
    audit.record(
        session,
        action=AuditAction.cmdr_bound,
        target_type="cmdr",
        target_id=str(cmdr.id),
        actor_user_id=user.id,
        after={"fid": fid},
        ip=ip,
    )
    return cmdr


# ---------------------------------------------------------------------------
# API tokens (FR-AUTH-08)
# ---------------------------------------------------------------------------


async def create_api_token(
    session: AsyncSession,
    *,
    user: User,
    name: str,
    scopes: set[TokenScope],
    ip: str | None,
) -> tuple[ApiToken, str]:
    """Issue a token. Returns the row and the plain secret, shown exactly once."""
    name = name.strip()
    if not name:
        raise validation_failed("Give the token a name so you can recognise it later.")
    if not scopes:
        raise validation_failed("Select at least one scope.")

    secret = generate_token()
    token = ApiToken(
        user_id=user.id,
        name=name,
        token_hash=hash_token(secret),
        scopes=sorted(scope.value for scope in scopes),
    )
    session.add(token)
    await session.flush()

    audit.record(
        session,
        action=AuditAction.token_created,
        target_type="api_token",
        target_id=str(token.id),
        actor_user_id=user.id,
        after={"name": token.name, "scopes": token.scopes},
        ip=ip,
    )
    return token, secret


async def revoke_api_token(
    session: AsyncSession, *, user: User, token_id: int, ip: str | None
) -> ApiToken:
    """Revoke a token. Revocation takes effect immediately (`UC-02` 3a)."""
    token = await session.get(ApiToken, token_id)
    if token is None or token.user_id != user.id:
        raise not_found("No such token.")
    if token.revoked_at is not None:
        return token

    token.revoked_at = now()
    audit.record(
        session,
        action=AuditAction.token_revoked,
        target_type="api_token",
        target_id=str(token.id),
        actor_user_id=user.id,
        after={"name": token.name},
        ip=ip,
    )
    return token


# ---------------------------------------------------------------------------
# Global administration (UC-13)
# ---------------------------------------------------------------------------


async def set_user_active(
    session: AsyncSession,
    *,
    principal: Principal,
    target_user_id: int,
    active: bool,
    ip: str | None,
) -> User:
    """Enable or disable an account globally. Admin only (`UC-13` step 2)."""
    if not principal.is_global_admin:
        raise forbidden("Only an admin may disable an account.")
    if target_user_id == principal.user.id:
        raise validation_failed("You cannot disable your own account.")

    target = await queries.load_user(session, target_user_id)
    if target is None:
        raise not_found("No such user.")

    before = {"is_active": target.is_active}
    target.is_active = active
    if not active:
        # Disabling must drop live sessions, not merely block the next login.
        target.session_epoch += 1

    audit.record(
        session,
        action=AuditAction.user_enabled if active else AuditAction.user_disabled,
        target_type="user",
        target_id=str(target.id),
        actor_user_id=principal.user.id,
        before=before,
        after={"is_active": active},
        ip=ip,
    )
    return target


def parse_role(raw: str) -> Role:
    try:
        return Role(raw)
    except ValueError as exc:
        raise validation_failed(f"{raw!r} is not a valid role.") from exc


def parse_visibility(raw: str) -> ContributionVisibility:
    try:
        return ContributionVisibility(raw)
    except ValueError as exc:
        raise validation_failed(f"{raw!r} is not a valid visibility setting.") from exc


__all__ = [
    "ServiceError",
    "accept_invitation_as_existing_user",
    "accept_invitation_as_new_user",
    "authenticate",
    "bind_cmdr",
    "change_password",
    "create_api_token",
    "create_invitation",
    "create_squadron",
    "delete_squadron",
    "get_or_create_faction",
    "load_open_invitation",
    "normalise_email",
    "now",
    "parse_role",
    "parse_visibility",
    "revoke_api_token",
    "set_membership_blocked",
    "set_membership_role",
    "set_user_active",
    "slugify",
    "update_squadron_settings",
]
