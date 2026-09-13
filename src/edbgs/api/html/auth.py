"""Session and invitation routes.

Implements FR-AUTH-01 (invite-only: there is no registration route here, and
adding one would be the whole of the failure), FR-AUTH-02 (single-use,
expiring, squadron-scoped invitations), FR-AUTH-03 (email + password,
signed session cookie) and NFR-PRIV-04 (privacy notice shown and
acknowledged at acceptance, with version and timestamp recorded).

05-API.md routes: `GET/POST /login`, `POST /logout`, `GET/POST
/invite/{token}`. OQ-08 is assumed answered as "login page only, no public
content": every other route requires a session.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from edbgs.api.html._responses import SEE_OTHER, csrf_session, redirect, safe_next_url
from edbgs.api.html.flash import error, success
from edbgs.api.html.templating import render_page
from edbgs.auth import queries, service
from edbgs.auth.dependencies import (
    CsrfProtected,
    DbSession,
    OptionalPrincipal,
    SettingsDep,
    client_ip,
)
from edbgs.auth.errors import ServiceError
from edbgs.auth.sessions import clear_session_cookie, new_session, set_session_cookie
from edbgs.views.identity import InvitationLandingView

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/login", response_class=HTMLResponse)
async def login_form(
    request: Request,
    settings: SettingsDep,
    principal: OptionalPrincipal,
    next: str = "/",
) -> Response:
    # An already-signed-in visitor is sent on rather than shown a form that
    # would replace their session.
    if principal is not None:
        return RedirectResponse(url=safe_next_url(next), status_code=SEE_OTHER)

    session, issued = csrf_session(request, settings)
    response = render_page(
        request,
        "login.html",
        settings,
        title="Sign in",
        session=session,
        next_url=safe_next_url(next),
    )
    if issued:
        set_session_cookie(response, session, settings)
    return response


@router.post("/login")
async def login_submit(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    _csrf: CsrfProtected,
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
    next: Annotated[str, Form()] = "/",
) -> RedirectResponse:
    """Authenticate and issue a session cookie.

    A failure says only "incorrect email or password": distinguishing the
    two would make the form an account-enumeration oracle.
    """
    user = await service.authenticate(
        db, email=email, password=password, ip=client_ip(request)
    )
    if user is None:
        logger.info("auth.login_failed", extra={"email_domain": email.rpartition("@")[2]})
        return redirect(
            f"/login?next={safe_next_url(next)}",
            settings,
            error("Incorrect email or password."),
        )

    session = new_session(user_id=user.id, epoch=user.session_epoch)
    response = redirect(safe_next_url(next), settings)
    set_session_cookie(response, session, settings)
    logger.info("auth.login", extra={"user_id": user.id})
    return response


@router.post("/logout")
async def logout(
    request: Request, settings: SettingsDep, _csrf: CsrfProtected
) -> RedirectResponse:
    response = redirect("/login", settings, success("Signed out."))
    clear_session_cookie(response, settings)
    return response


@router.get("/invite/{token}", response_class=HTMLResponse)
async def invitation_landing(
    request: Request,
    token: str,
    settings: SettingsDep,
    db: DbSession,
    principal: OptionalPrincipal,
) -> HTMLResponse:
    """Show the invitation and the privacy notice (`UC-11` step 3)."""
    try:
        invitation = await service.load_open_invitation(db, token)
    except ServiceError as exc:
        session, issued = csrf_session(request, settings)
        response = render_page(
            request,
            "invite_invalid.html",
            settings,
            title="Invitation",
            session=session,
            status_code=exc.status_code,
            reason=exc.message,
        )
        if issued:
            set_session_cookie(response, session, settings)
        return response

    existing_user = await queries.load_user_by_email(db, invitation.email)
    squadron_row = await queries.load_squadron_by_id(db, invitation.squadron_id)

    landing = InvitationLandingView(
        squadron_name=squadron_row.name if squadron_row is not None else "(deleted squadron)",
        role=invitation.role.value,
        email=invitation.email,
        expires_at=invitation.expires_at,
        requires_sign_in=existing_user is not None,
        privacy_notice_version=settings.privacy_notice_version,
    )

    session, issued = csrf_session(request, settings)
    response = render_page(
        request,
        "invite.html",
        settings,
        title=f"Invitation to {landing.squadron_name}",
        principal=principal,
        session=session,
        invitation=landing,
        token=token,
        signed_in_as=principal.user.email if principal is not None else None,
    )
    if issued:
        set_session_cookie(response, session, settings)
    return response


@router.post("/invite/{token}")
async def invitation_accept(
    request: Request,
    token: str,
    settings: SettingsDep,
    db: DbSession,
    principal: OptionalPrincipal,
    _csrf: CsrfProtected,
    display_name: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    privacy_ack: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    """Accept an invitation, creating the account or joining a second squadron."""
    ip = client_ip(request)
    acknowledged = privacy_ack is not None

    try:
        invitation = await service.load_open_invitation(db, token)

        if principal is not None:
            already_acknowledged = principal.has_acknowledged_privacy_notice
            await service.accept_invitation_as_existing_user(
                db,
                invitation=invitation,
                user=principal.user,
                settings=settings,
                privacy_notice_acknowledged=acknowledged or already_acknowledged,
                ip=ip,
            )
            return redirect(
                "/", settings, success("Invitation accepted. Welcome to the squadron.")
            )

        user = await service.accept_invitation_as_new_user(
            db,
            invitation=invitation,
            display_name=display_name,
            password=password,
            privacy_notice_acknowledged=acknowledged,
            settings=settings,
            ip=ip,
        )
    except ServiceError as exc:
        return redirect(f"/invite/{token}", settings, error(exc.message))

    session = new_session(user_id=user.id, epoch=user.session_epoch)
    response = redirect("/", settings, success(f"Welcome, {user.display_name}."))
    set_session_cookie(response, session, settings)
    logger.info("auth.invitation_accepted", extra={"user_id": user.id})
    return response
