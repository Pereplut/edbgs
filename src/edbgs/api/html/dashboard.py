"""The signed-in landing page.

05-API.md defines `GET /` as the dashboard: "squadron summary, systems
needing attention, recent ticks". Systems and ticks arrive in Phases 3 and
5; Phase 1 renders what exists — the caller's squadrons and their role in
each (`FR-AUTH-07`, `FR-UI-10`) — and states plainly what is not built yet
rather than showing empty panels that look like missing data.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from edbgs.api.html.templating import render_page
from edbgs.auth.dependencies import CurrentPrincipal, OptionalSession, SettingsDep

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    settings: SettingsDep,
    principal: CurrentPrincipal,
    session: OptionalSession,
) -> HTMLResponse:
    return render_page(
        request,
        "dashboard.html",
        settings,
        title="Dashboard",
        principal=principal,
        session=session,
    )
