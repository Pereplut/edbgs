"""Squadron lifecycle and administration pages.

Implements FR-UI-07 (squadron admin pages: members, roles, invitations,
settings), FR-TEN-02 (every read is scoped through the caller's
memberships), FR-TEN-03/06 (home faction, contribution visibility),
FR-AUTH-02 (invitations) and the role matrix in 01-REQUIREMENTS.md.

05-API.md routes: `GET /squadrons`, `POST /squadrons`, `DELETE
/squadrons/{slug}`, `GET /squadrons/{slug}/members`, `.../invitations`,
`.../settings`, `.../review` (`FR-ATR-10`, added in Phase 6 and recorded in
05-API.md in the same change). HTML forms cannot issue DELETE, so deletion posts to
`/squadrons/{slug}/delete`; the `DELETE` verb belongs to the JSON API in
Phase 8.

Authority is decided in `edbgs.auth.service`, which is what actually
enforces the matrix. The route layer's own checks exist so a forbidden
control is never rendered — they are not the enforcement point.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.api.html._responses import redirect
from edbgs.api.html.attribution_queries import review_panel
from edbgs.api.html.flash import error, success
from edbgs.api.html.templating import render_page
from edbgs.auth import permissions, queries, service
from edbgs.auth.dependencies import (
    CsrfProtected,
    CurrentPrincipal,
    DbSession,
    OptionalSession,
    SettingsDep,
    client_ip,
    squadron_context,
)
from edbgs.auth.errors import ServiceError, not_found
from edbgs.auth.principal import Principal
from edbgs.bgs import presence as bgs
from edbgs.bgs.attribution import DIVERGENCE_TOLERANCE
from edbgs.models.enums import Role
from edbgs.views.identity import (
    VISIBILITY_CHOICES,
    AuditEntryView,
    InvitationView,
    MemberView,
    SquadronView,
    squadron_from_row,
)

router = APIRouter()


async def _squadron_view(
    db: AsyncSession, principal: Principal, slug: str
) -> tuple[SquadronView, int]:
    """Resolve `slug` through the caller's memberships and map it for display."""
    entry = squadron_context(slug, principal)
    home_faction_name = None
    if entry.squadron.home_faction_id is not None:
        faction = await queries.load_faction(db, entry.squadron.home_faction_id)
        home_faction_name = faction.name if faction is not None else None
    return (
        squadron_from_row(entry.squadron, rank=entry.rank, home_faction_name=home_faction_name),
        entry.rank,
    )


@router.get("/squadrons", response_class=HTMLResponse)
async def squadron_list(
    request: Request,
    settings: SettingsDep,
    principal: CurrentPrincipal,
    session: OptionalSession,
) -> HTMLResponse:
    return render_page(
        request,
        "squadrons.html",
        settings,
        title="Squadrons",
        principal=principal,
        session=session,
    )


@router.post("/squadrons")
async def squadron_create(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
    name: Annotated[str, Form()],
) -> RedirectResponse:
    try:
        squadron = await service.create_squadron(
            db, principal=principal, name=name, ip=client_ip(request)
        )
    except ServiceError as exc:
        return redirect("/squadrons", settings, error(exc.message))
    return redirect(
        f"/squadrons/{squadron.slug}/settings",
        settings,
        success(f"Squadron {squadron.name!r} created. Set its home faction next."),
    )


@router.post("/squadrons/{slug}/delete")
async def squadron_delete(
    request: Request,
    slug: str,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
) -> RedirectResponse:
    entry = squadron_context(slug, principal)
    try:
        await service.delete_squadron(
            db, principal=principal, squadron=entry.squadron, ip=client_ip(request)
        )
    except ServiceError as exc:
        return redirect(f"/squadrons/{slug}/settings", settings, error(exc.message))
    return redirect(
        "/squadrons",
        settings,
        success(
            f"Squadron {entry.squadron.name!r} deleted. Systems, factions and "
            "observations are untouched."
        ),
    )


@router.get("/squadrons/{slug}/members", response_class=HTMLResponse)
async def members_page(
    request: Request,
    slug: str,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
) -> HTMLResponse:
    entry = squadron_context(slug, principal)
    squadron, rank = await _squadron_view(db, principal, slug)
    rows = await queries.list_squadron_members(db, entry.squadron.id)

    return render_page(
        request,
        "squadron_members.html",
        settings,
        title=f"{entry.squadron.name} — members",
        principal=principal,
        session=session,
        active_slug=slug,
        squadron=squadron,
        members=[
            MemberView.from_row(membership, user, viewer_rank=rank)
            for membership, user in rows
        ],
        roles=[role.value for role in Role],
        can_administer=permissions.can_manage_settings(rank),
    )


@router.post("/squadrons/{slug}/members/{user_id}/role")
async def change_member_role(
    request: Request,
    slug: str,
    user_id: int,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
    role: Annotated[str, Form()],
) -> RedirectResponse:
    entry = squadron_context(slug, principal)
    try:
        new_role = service.parse_role(role)
        await service.set_membership_role(
            db,
            principal=principal,
            squadron=entry.squadron,
            target_user_id=user_id,
            new_role=new_role,
            ip=client_ip(request),
        )
    except ServiceError as exc:
        return redirect(f"/squadrons/{slug}/members", settings, error(exc.message))
    return redirect(
        f"/squadrons/{slug}/members", settings, success(f"Role changed to {role}.")
    )


@router.post("/squadrons/{slug}/members/{user_id}/block")
async def block_member(
    request: Request,
    slug: str,
    user_id: int,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
    blocked: Annotated[str, Form()] = "true",
) -> RedirectResponse:
    """Block or unblock a pilot's membership in this squadron only (`AS-06`)."""
    entry = squadron_context(slug, principal)
    should_block = blocked.lower() in {"true", "1", "on", "yes"}
    try:
        await service.set_membership_blocked(
            db,
            principal=principal,
            squadron=entry.squadron,
            target_user_id=user_id,
            blocked=should_block,
            ip=client_ip(request),
        )
    except ServiceError as exc:
        return redirect(f"/squadrons/{slug}/members", settings, error(exc.message))

    return redirect(
        f"/squadrons/{slug}/members",
        settings,
        success(
            "Membership blocked. Their access to this squadron only is suspended; "
            "data they already uploaded is retained."
            if should_block
            else "Membership restored."
        ),
    )


@router.get("/squadrons/{slug}/invitations", response_class=HTMLResponse)
async def invitations_page(
    request: Request,
    slug: str,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
) -> HTMLResponse:
    entry = squadron_context(slug, principal)
    squadron, rank = await _squadron_view(db, principal, slug)
    rows = await queries.list_squadron_invitations(db, entry.squadron.id)

    return render_page(
        request,
        "squadron_invitations.html",
        settings,
        title=f"{entry.squadron.name} — invitations",
        principal=principal,
        session=session,
        active_slug=slug,
        squadron=squadron,
        invitations=[InvitationView.from_row(row, now=service.now()) for row in rows],
        # Only the roles this caller may actually grant are offered
        # (`FR-AUTH-02`: an officer inviting at `officer` is refused).
        invitable_roles=[
            role.value for role in Role if permissions.can_invite(rank, role)
        ],
        invitation_ttl_hours=settings.invitation_ttl_hours,
        can_invite=any(permissions.can_invite(rank, role) for role in Role),
    )


@router.post("/squadrons/{slug}/invitations")
async def create_invitation(
    request: Request,
    slug: str,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
    email: Annotated[str, Form()],
    role: Annotated[str, Form()],
) -> RedirectResponse:
    entry = squadron_context(slug, principal)
    try:
        invited_role = service.parse_role(role)
        _invitation, token = await service.create_invitation(
            db,
            principal=principal,
            squadron=entry.squadron,
            email=email,
            role=invited_role,
            settings=settings,
            ip=client_ip(request),
        )
    except ServiceError as exc:
        return redirect(f"/squadrons/{slug}/invitations", settings, error(exc.message))

    link = str(request.base_url).rstrip("/") + f"/invite/{token}"
    return redirect(
        f"/squadrons/{slug}/invitations",
        settings,
        success(
            "Invitation created. Send this link to the invitee — it is shown "
            "once and cannot be recovered.",
            copyable=link,
        ),
    )


@router.get("/squadrons/{slug}/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    slug: str,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
) -> HTMLResponse:
    squadron, rank = await _squadron_view(db, principal, slug)
    return render_page(
        request,
        "squadron_settings.html",
        settings,
        title=f"{slug} — settings",
        principal=principal,
        session=session,
        active_slug=slug,
        squadron=squadron,
        visibility_choices=VISIBILITY_CHOICES,
        can_edit=permissions.can_manage_settings(rank),
        can_delete=permissions.can_delete_squadron(rank),
    )


@router.post("/squadrons/{slug}/settings")
async def update_settings(
    request: Request,
    slug: str,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
    home_faction: Annotated[str, Form()] = "",
    contribution_visibility: Annotated[str, Form()] = "officers",
) -> RedirectResponse:
    entry = squadron_context(slug, principal)
    try:
        visibility = service.parse_visibility(contribution_visibility)
        await service.update_squadron_settings(
            db,
            principal=principal,
            squadron=entry.squadron,
            home_faction_name=home_faction,
            contribution_visibility=visibility,
            ip=client_ip(request),
        )
    except ServiceError as exc:
        return redirect(f"/squadrons/{slug}/settings", settings, error(exc.message))
    return redirect(f"/squadrons/{slug}/settings", settings, success("Settings saved."))


@router.get("/squadrons/{slug}/audit", response_class=HTMLResponse)
async def squadron_audit(
    request: Request,
    slug: str,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
) -> HTMLResponse:
    """The squadron's audit log (`FR-AUTH-09`: officers see their own squadron)."""
    entry = squadron_context(slug, principal)
    if not permissions.can_view_squadron_audit(entry.rank):
        raise not_found()

    squadron, _rank = await _squadron_view(db, principal, slug)
    entries = await queries.list_audit_entries(db, principal, squadron_id=entry.squadron.id)

    return render_page(
        request,
        "audit.html",
        settings,
        title=f"{entry.squadron.name} — audit log",
        principal=principal,
        session=session,
        active_slug=slug,
        squadron=squadron,
        entries=[AuditEntryView.from_row(row) for row in entries],
        scope_label=f"squadron {entry.squadron.name}",
    )


@router.get("/squadrons/{slug}/review", response_class=HTMLResponse)
async def divergence_review(
    request: Request,
    slug: str,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
) -> HTMLResponse:
    """Cells where our journals and EDDN disagree (`FR-ATR-10`).

    The requirement is that divergence "flags the submission for officer
    review rather than silently overwriting". Nothing here overwrites: the
    resolver keeps applying source precedence, and this page is the review
    the requirement asks for. Acting on it means quarantining the CMDR,
    which is an admin action on the invalidation path (`AS-07`).
    """
    entry = squadron_context(slug, principal)
    if not permissions.can_review_divergence(entry.rank):
        raise not_found()

    squadron, _rank = await _squadron_view(db, principal, slug)
    visible = await bgs.monitored_system_addresses(db, entry.squadron.id)

    return render_page(
        request,
        "squadron_review.html",
        settings,
        title=f"{entry.squadron.name} — data review",
        principal=principal,
        session=session,
        active_slug=slug,
        squadron=squadron,
        panel=await review_panel(db, system_addresses=visible),
        tolerance_percent=DIVERGENCE_TOLERANCE * 100,
    )
