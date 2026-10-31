"""Jinja2 setup and the one entry point for rendering an HTML page.

Autoescaping is on for `.html`, which is what makes NFR-SEC-03 and CLAUDE.md
domain rule 9 hold: journal content, display names and faction names are
untrusted text and are never rendered unescaped. There is deliberately no
use of the `|safe` filter anywhere in `templates/`.

`render_page` builds the `PageContext` every layout needs — identity,
squadron navigation, CSRF token, pending flashes — so no route can forget
the CSRF token and quietly ship a form that fails on submit.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

from edbgs import PROJECT_NAME
from edbgs.api.html import flash
from edbgs.auth.principal import Principal
from edbgs.auth.sessions import SessionData
from edbgs.settings import Settings
from edbgs.views.base import PageContext
from edbgs.views.identity import current_user_view, squadron_nav

# `templates/` lives at the repository root (CLAUDE.md "Layout"), which is
# also the working directory inside the container (`WORKDIR /app`, with the
# directory copied in by the Dockerfile). The second candidate keeps a dev
# server started from another directory working.
_PACKAGE_DIR = Path(__file__).resolve().parents[2]
_CANDIDATES = (Path.cwd() / "templates", _PACKAGE_DIR.parent.parent / "templates")


def templates_dir() -> Path:
    for candidate in _CANDIDATES:
        if candidate.is_dir():
            return candidate
    raise RuntimeError(
        "templates/ not found; looked in " + ", ".join(str(path) for path in _CANDIDATES)
    )


_environment: Environment | None = None


def get_environment() -> Environment:
    """The process-wide Jinja environment.

    `StrictUndefined` turns a typo in a template into an error at render
    time rather than a silently blank cell — a missing influence value that
    renders as nothing is exactly the class of bug this project cannot
    afford.
    """
    global _environment
    if _environment is None:
        _environment = Environment(
            loader=FileSystemLoader(str(templates_dir())),
            autoescape=select_autoescape(default_for_string=True, default=True),
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        # The display name belongs on every page (title, masthead, landing
        # page), and threading a constant through every route's context
        # would only create somewhere to forget it.
        _environment.globals["project_name"] = PROJECT_NAME
    return _environment


def render_page(
    request: Request,
    template: str,
    settings: Settings,
    *,
    title: str,
    principal: Principal | None = None,
    session: SessionData | None = None,
    active_slug: str | None = None,
    status_code: int = 200,
    **context: object,
) -> HTMLResponse:
    """Render `template` with a fully-populated `PageContext`."""
    flashes = flash.read_flashes(request, settings)
    page = PageContext(
        title=title,
        user=current_user_view(principal) if principal is not None else None,
        squadrons=squadron_nav(principal) if principal is not None else [],
        active_slug=active_slug,
        csrf_token=session.csrf if session is not None else "",
        can_create_squadron=principal.can_create_squadron if principal is not None else False,
        flashes=flashes,
        retention_days=settings.raw_event_retention_days,
        # Set by the maintenance middleware; absent in a unit test that
        # builds a request by hand, hence the default.
        maintenance=bool(getattr(request.state, "maintenance", False)),
    )

    body = get_environment().get_template(template).render(
        request=request, page=page, **context
    )
    response = HTMLResponse(content=body, status_code=status_code)
    if flashes:
        flash.clear_flash_cookie(response, settings)
    return response


def render_partial(request: Request, template: str, **context: object) -> HTMLResponse:
    """Render an HTMX fragment: no layout, no `PageContext`.

    A fragment is swapped into a page that already has a masthead and a CSRF
    token, so building a second `PageContext` for it would be waste — and
    rendering the layout twice would nest the whole document inside itself.
    """
    body = get_environment().get_template(template).render(request=request, **context)
    return HTMLResponse(content=body)
