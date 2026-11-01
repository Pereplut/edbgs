"""View models for the operational health endpoint.

Implements NFR-OPS-03 (structured health reporting): database, Redis,
worker liveness, EDDN connection age, last EDSM poll, queue depth and the
one-hour parse-failure rate - 05-API.md's full `/healthz` shape, now
complete.

Queue depth is here rather than only in `/metrics` because `NFR-OPS-06` says
the external check polls *this* endpoint and alerts when depth exceeds a
threshold. It is also exactly the kind of number this endpoint already
publishes: a current reading, reported and not scored, for the external check
to threshold (`D-24`). `/metrics` carries the same figure with labels and
history for graphing; neither is a substitute for the other.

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
    # 05-API.md names both at the top level. `None` means "could not be
    # read", never zero: an empty queue and an unreachable Redis are
    # different facts, and the external check treats them differently.
    queue_depth: int | None = None
    # Fraction of lines in the last hour that failed to parse, or `None` when
    # nothing was ingested in that window - a rate over no data is undefined,
    # not 0.0 (`FR-ING-13`).
    parse_failure_rate_1h: float | None = None
    eddn: EddnStatusView = Field(default_factory=EddnStatusView)
    edsm: EdsmStatusView = Field(default_factory=EdsmStatusView)
