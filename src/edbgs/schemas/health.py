"""View models for the operational health endpoint.

Implements NFR-OPS-03 (structured health reporting): database, Redis,
worker liveness, EDDN connection age and last EDSM poll. Queue depth and
parse-failure rate remain deferred to Phase 9's metrics work; 05-API.md's
full `/healthz` shape names all of them.

The three subsystem blocks are reported **outside `checks`** and never flip
the overall status. That is deliberate: a subscriber that has not yet
received its first message, or a deployment whose first EDSM poll has not
come round, is starting up rather than broken, and a `/healthz` that goes
red during every deploy trains whoever watches it to ignore the alert. The
ages are published so the external check (`NFR-OPS-06`, `AS-15`) applies its
own thresholds — which is the check's job, not this endpoint's.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class CheckResult(BaseModel):
    """Outcome of a single dependency check: never raises, always typed."""

    ok: bool
    detail: str | None = None


class WorkerStatus(BaseModel):
    """Worker liveness, reported but not scored.

    Deliberately outside `checks`: a worker that has not yet written its
    first heartbeat is not a failed dependency, and flipping the endpoint to
    503 during the first seconds after a deploy would train whoever watches
    it to ignore the alert (`NFR-OPS-06`). The external check decides what
    an age of `null` means for it.
    """

    last_heartbeat_age_seconds: float | None = None


class EddnStatusView(BaseModel):
    """EDDN subscriber liveness (`NFR-OPS-03`, `NFR-OPS-06`)."""

    connected: bool = False
    last_message_age_seconds: float | None = None
    # `default_factory`, not `{}`: a mutable default on a model FastAPI
    # uses as a response model is rejected outright, and a shared dict
    # would be a bug even where it is allowed.
    counters: dict[str, int] = Field(default_factory=dict)


class EdsmStatusView(BaseModel):
    """When the twice-daily poll last completed (`FR-ING-07`, `NFR-OPS-03`)."""

    last_poll_age_seconds: float | None = None
    last_poll_result: str | None = None


class HealthResponse(BaseModel):
    """Shape returned by `GET /healthz`."""

    status: Literal["ok", "degraded"]
    checks: dict[str, CheckResult]
    worker: WorkerStatus = Field(default_factory=WorkerStatus)
    eddn: EddnStatusView = Field(default_factory=EddnStatusView)
    edsm: EdsmStatusView = Field(default_factory=EdsmStatusView)
