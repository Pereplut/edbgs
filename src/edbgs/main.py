"""FastAPI application factory for the `web` process.

Implements NFR-OPS-01 (the `web` process in the three-process topology),
NFR-OPS-03 (structured logging, `/healthz`), NFR-SEC-02 (strict CSP, HSTS)
and, at the process level, NFR-OPS-05 (this process never binds a host port
itself — Caddy is the only container that does, per `docker-compose.yml`).

ASGI target: `edbgs.main:app`.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from edbgs import PROJECT_NAME, maintenance
from edbgs.api.html.admin import router as admin_router
from edbgs.api.html.auth import router as auth_router
from edbgs.api.html.dashboard import router as dashboard_router
from edbgs.api.html.health import router as health_router
from edbgs.api.html.market import router as market_router
from edbgs.api.html.me import router as me_router
from edbgs.api.html.monitoring import router as monitoring_router
from edbgs.api.html.squadrons import router as squadrons_router
from edbgs.api.html.systems import router as systems_router
from edbgs.api.html.templating import get_environment, render_page, templates_dir
from edbgs.api.html.ticks import router as ticks_router
from edbgs.api.html.upload import router as upload_router
from edbgs.api.v1.app import API_PREFIX, create_api
from edbgs.api.v1.errors import error_response
from edbgs.auth.dependencies import LoginRequired
from edbgs.auth.errors import ServiceError
from edbgs.auth.sessions import read_session
from edbgs.logging import configure_logging
from edbgs.models.session import get_engine, get_redis
from edbgs.settings import get_settings

logger = logging.getLogger(__name__)

# NFR-SEC-02: "strict CSP". Everything the pages need is served from this
# origin — there is no CDN, no inline script and no inline style, so the
# policy needs no `unsafe-*` escape hatch. Adding one later should be a
# deliberate, reviewed change rather than a quiet fix for a broken page.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "img-src 'self' data:; "
    "style-src 'self'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "object-src 'none'"
)

SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    # TLS terminates at Caddy (D-16); the app still declares the policy so
    # it is not lost if the proxy config is ever rewritten.
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
}


# Read-only maintenance mode answers with this, because the EDMC plugin
# classifies `>= 500` as retryable and every other 4xx as a batch to discard
# (`D-37`, `plugin/sich/client.py`).
HTTP_SERVICE_UNAVAILABLE = 503


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level, service="web")
    logger.info("web.startup", extra={"env": settings.env})
    try:
        yield
    finally:
        # The maintenance middleware's client (`NFR-OPS-07`). Cached by URL in
        # `models.session` rather than created here, because
        # `httpx.ASGITransport` does not run lifespan and a client living only
        # on `app.state` would be missing in every test.
        await get_redis(settings.redis_url).aclose()
        await get_engine(settings.database_url).dispose()
        logger.info("web.shutdown")


def create_app() -> FastAPI:
    """Build the ASGI application. Safe to call more than once (e.g. in tests)."""
    # No schema or docs page on the HTML surface. The answer to `OQ-08`
    # makes `/login` and `/invite/{token}` the entire unauthenticated
    # surface, and FastAPI's defaults would otherwise publish the whole
    # page route table — including the admin paths — to anyone who asked.
    # The machine surface publishes its own document at
    # `/api/v1/openapi.json`, which is what `FR-API-04` asks for.
    app = FastAPI(
        title=PROJECT_NAME,
        lifespan=lifespan,
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )

    static_dir = templates_dir().parent / "static"
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(dashboard_router)
    app.include_router(me_router)
    app.include_router(squadrons_router)
    app.include_router(monitoring_router)
    app.include_router(systems_router)
    app.include_router(market_router)
    app.include_router(ticks_router)
    app.include_router(upload_router)
    app.include_router(admin_router)

    # The JSON API is a mounted application, not a prefixed router: it
    # publishes its own OpenAPI document and renders its own failures as
    # envelopes rather than pages (`edbgs.api.v1.app` sets out why).
    app.mount(API_PREFIX, create_api(), name="api_v1")

    # Registered BEFORE `security_headers` on purpose. Starlette runs the
    # last-added middleware outermost, so adding this first leaves it inside
    # the header middleware — which means the `503` notice carries the CSP and
    # the rest of `SECURITY_HEADERS` like every other response. Reversed, a
    # refusal would ship without them.
    @app.middleware("http")
    async def maintenance_gate(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Refuse writes while the deployment is closed (`NFR-OPS-07`).

        Reads pass through and pick up a banner via `PageContext`; writes get
        a `503` with `Retry-After`, which is the status the EDMC plugin
        already treats as retryable, so a batch sent mid-migration is spooled
        and replayed rather than dropped (`D-37`).
        """
        settings = get_settings()
        closed = await maintenance.is_enabled(
            get_redis(settings.redis_url),
            static_override=settings.maintenance_mode,
        )
        request.state.maintenance = closed

        if closed and maintenance.blocks(request.method, request.url.path):
            logger.info(
                "web.maintenance_refused",
                extra={"path": request.url.path, "method": request.method},
            )
            headers = {"Retry-After": str(maintenance.RETRY_AFTER_SECONDS)}
            if request.url.path.startswith(API_PREFIX):
                response = error_response(
                    code="maintenance",
                    message=maintenance.NOTICE,
                    status_code=HTTP_SERVICE_UNAVAILABLE,
                )
                response.headers.update(headers)
                return response
            page = render_page(
                request,
                "maintenance.html",
                settings,
                title="Maintenance",
                status_code=HTTP_SERVICE_UNAVAILABLE,
                notice=maintenance.NOTICE,
            )
            page.headers.update(headers)
            return page

        return await call_next(request)

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        for header, value in SECURITY_HEADERS.items():
            response.headers.setdefault(header, value)
        return response

    @app.exception_handler(LoginRequired)
    async def login_required_handler(request: Request, exc: LoginRequired) -> Response:
        """Send a browser to the login form rather than a JSON 401 it cannot act on."""
        return RedirectResponse(url=f"/login?next={exc.next_url}", status_code=303)

    @app.exception_handler(ServiceError)
    async def service_error_handler(request: Request, exc: ServiceError) -> Response:
        """Render a refused action as a page, using 05-API.md's error codes."""
        settings = get_settings()
        logger.info(
            "web.service_error",
            extra={"code": exc.code, "path": request.url.path, "status": exc.status_code},
        )
        return render_page(
            request,
            "error.html",
            settings,
            title="Not available",
            session=read_session(request, settings),
            status_code=exc.status_code,
            code=exc.code,
            detail=exc.message,
        )

    # Fail fast at import time if a template is missing or malformed, rather
    # than on the first request that needs it.
    get_environment()

    return app


app = create_app()
