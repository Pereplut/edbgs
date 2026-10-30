"""The profile page: password, CMDR bindings and API tokens.

Implements FR-AUTH-04 (change own password; every other session ends),
FR-AUTH-05/06 (bind 1..n CMDRs by FID; a claimed FID is refused and
audited) and FR-AUTH-08 (named, scoped API tokens, shown once, revocable).

05-API.md route: `GET /me`. The token and CMDR sub-actions post back to
paths under it, and they stay here: `D-34` records why minting a token is
session-only rather than something a bearer token can do, so the JSON
equivalents 05-API.md lists (`POST`/`DELETE /me/tokens`) are deliberately
absent from the Phase 8 API surface. A password and a CSRF token stand
behind this page (`NFR-SEC-02`); nothing stands behind a leaked plugin
credential.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from edbgs.api.html._responses import redirect
from edbgs.api.html.flash import error, success
from edbgs.api.html.templating import render_page
from edbgs.auth import queries, service
from edbgs.auth.dependencies import (
    CsrfProtected,
    CurrentPrincipal,
    DbSession,
    OptionalSession,
    SettingsDep,
    client_ip,
)
from edbgs.auth.errors import ServiceError
from edbgs.auth.sessions import new_session, set_session_cookie
from edbgs.models.enums import TokenScope
from edbgs.views.identity import ApiTokenView, CmdrBindingView

router = APIRouter()


@router.get("/me", response_class=HTMLResponse)
async def profile(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
) -> HTMLResponse:
    bindings = await queries.list_user_cmdrs(db, principal.user.id)
    tokens = await queries.list_user_tokens(db, principal.user.id)

    return render_page(
        request,
        "me.html",
        settings,
        title="Profile",
        principal=principal,
        session=session,
        cmdrs=[CmdrBindingView.from_row(binding, cmdr) for binding, cmdr in bindings],
        tokens=[ApiTokenView.from_row(token) for token in tokens],
        privacy_notice_version=principal.user.privacy_notice_version,
        privacy_notice_accepted_at=principal.user.privacy_notice_accepted_at,
        scopes=[scope.value for scope in TokenScope],
    )


@router.post("/me/password")
async def change_password(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
    current_password: Annotated[str, Form()],
    new_password: Annotated[str, Form()],
) -> RedirectResponse:
    """Change the password and re-issue this session at the new epoch.

    Every other session is invalidated by the epoch bump (`FR-AUTH-04`);
    without re-issuing here, the caller would log themselves out too.
    """
    try:
        await service.change_password(
            db,
            user=principal.user,
            current_password=current_password,
            new_password=new_password,
            ip=client_ip(request),
        )
    except ServiceError as exc:
        return redirect("/me", settings, error(exc.message))

    response = redirect(
        "/me",
        settings,
        success("Password changed. Any other signed-in sessions have been ended."),
    )
    set_session_cookie(
        response,
        new_session(user_id=principal.user.id, epoch=principal.user.session_epoch),
        settings,
    )
    return response


@router.post("/me/cmdrs")
async def bind_cmdr(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
    fid: Annotated[str, Form()],
    name: Annotated[str, Form()] = "",
) -> RedirectResponse:
    try:
        cmdr = await service.bind_cmdr(
            db, user=principal.user, fid=fid, name=name, ip=client_ip(request)
        )
    except ServiceError as exc:
        return redirect("/me", settings, error(exc.message))
    return redirect("/me", settings, success(f"Commander {cmdr.fid} bound to your account."))


@router.post("/me/tokens")
async def create_token(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
    name: Annotated[str, Form()],
    scope: Annotated[list[str] | None, Form()] = None,
) -> RedirectResponse:
    """Issue a token and show the secret exactly once (`FR-AUTH-08`)."""
    try:
        scopes = {TokenScope(value) for value in (scope or [])}
    except ValueError:
        return redirect("/me", settings, error("Unknown token scope."))

    try:
        _token, secret = await service.create_api_token(
            db, user=principal.user, name=name, scopes=scopes, ip=client_ip(request)
        )
    except ServiceError as exc:
        return redirect("/me", settings, error(exc.message))

    return redirect(
        "/me",
        settings,
        success(
            "Token created. Copy it now — it is stored only as a hash and "
            "cannot be shown again.",
            copyable=secret,
        ),
    )


@router.post("/me/tokens/{token_id}/revoke")
async def revoke_token(
    request: Request,
    token_id: int,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
) -> RedirectResponse:
    try:
        token = await service.revoke_api_token(
            db, user=principal.user, token_id=token_id, ip=client_ip(request)
        )
    except ServiceError as exc:
        return redirect("/me", settings, error(exc.message))
    return redirect("/me", settings, success(f"Token {token.name!r} revoked."))
