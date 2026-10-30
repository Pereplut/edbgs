"""Turning every `/api/v1` failure into 05-API.md's error envelope.

One shape, no exceptions: `{"error": {"code", "message", "details"}}`. A
client that can parse one failure can parse all of them, which is the whole
point of publishing the code list — and it is why FastAPI's own two default
shapes (`{"detail": "..."}` for `HTTPException`, a list of validation
objects for `RequestValidationError`) are both translated here rather than
left to leak through.

Registered on the `/api/v1` sub-application only. The HTML app keeps its own
handler, which renders a page — the same `ServiceError` becomes a rendered
error for a browser and an envelope for a machine, decided by which
application handled the request rather than by inspecting the path
(`edbgs.main`).
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from edbgs.auth.errors import ServiceError
from edbgs.schemas.api import ErrorBody, ErrorResponse

logger = logging.getLogger(__name__)

# 05-API.md's codes, by status, for failures that arrive as an HTTPException
# (raised by Starlette's routing rather than by our own service layer).
_CODES_BY_STATUS = {
    401: "unauthenticated",
    403: "forbidden",
    404: "not_found",
    405: "not_found",
    409: "conflict",
    413: "file_too_large",
    415: "unsupported_file",
    422: "validation_failed",
    429: "rate_limited",
}


def error_response(
    *,
    code: str,
    message: str,
    status_code: int,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    """The envelope, as a response.

    A `401` carries `WWW-Authenticate: Bearer` because that is what makes it
    a well-formed authentication challenge rather than a bare refusal — the
    EDMC plugin reads the status, but a generic HTTP client reads the header.
    """
    body = ErrorResponse(error=ErrorBody(code=code, message=message, details=details))
    headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
    return JSONResponse(
        status_code=status_code,
        content=body.model_dump(mode="json"),
        headers=headers,
    )


def install_handlers(api: FastAPI) -> None:
    """Register the four translations on the API sub-application."""

    @api.exception_handler(ServiceError)
    async def _service_error(request: Request, exc: ServiceError) -> JSONResponse:
        logger.info(
            "api.service_error",
            extra={
                "code": exc.code,
                "path": request.url.path,
                "status": exc.status_code,
            },
        )
        return error_response(
            code=exc.code,
            message=exc.message,
            status_code=exc.status_code,
            details=exc.details,
        )

    @api.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """A malformed request body or query, as `validation_failed`.

        The per-field errors are kept in `details.fields` rather than
        discarded: a plugin author debugging a 400 needs to know *which*
        field, and the alternative is a round trip through the server log
        they cannot read.
        """
        fields = [
            {
                "location": [str(part) for part in error.get("loc", ())],
                "message": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
            for error in exc.errors()
        ]
        return error_response(
            code="validation_failed",
            message="The request body or query string is not valid.",
            status_code=400,
            details={"fields": fields},
        )

    @api.exception_handler(StarletteHTTPException)
    async def _http_error(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, str) and exc.detail else "Request failed."
        return error_response(
            code=_CODES_BY_STATUS.get(exc.status_code, "internal"),
            message=detail,
            status_code=exc.status_code,
        )

    @api.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        """Anything unforeseen, as `internal` — with the detail in the log only.

        The message is deliberately uninformative to the caller and fully
        informative to the operator: an exception string can name a table, a
        column or a parameter value, and `NFR-SEC-01` ("no secret ever
        logged") has a public-facing counterpart in not handing internals to
        a client that cannot act on them.
        """
        logger.exception("api.unhandled", extra={"path": request.url.path})
        return error_response(
            code="internal",
            message="The server failed to handle this request.",
            status_code=500,
        )


__all__ = ["error_response", "install_handlers"]
