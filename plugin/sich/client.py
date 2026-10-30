"""Posting a batch, and deciding what a failure means.

Implements `UC-02` steps 2-4 and its two alternates: a transport failure is
retried with backoff (2a), and a `401` stops the plugin and surfaces a
message rather than retrying (3a).

**The three outcomes.** Every response is sorted into exactly one of them,
because each needs a different action and conflating any two produces a
known failure:

- `ACCEPTED` — the server has the bytes. Drop the batch. A `duplicates`
  answer counts as accepted (`D-32`): the server already holds it, so
  retrying would be a loop.
- `RETRY` — nobody can say yet. Keep the batch, wait, try again. Transport
  errors, `5xx`, `429`.
- `REFUSED` — the server understood and said no, and no amount of retrying
  changes that: a revoked token (`401`), a wrong scope or an unbound
  commander (`403`/`409`), a batch the server will never accept (`400`,
  `413`). Keep nothing and tell the pilot, because the fix is on the site,
  not in the plugin.

`401` deserves its own flag on the result: it is the one refusal that means
*stop sending anything at all*, since every subsequent batch would fail the
same way and a plugin hammering a revoked token is indistinguishable from
an attack.

Stdlib only (`urllib`), so the plugin installs by copying a folder. A
`Transport` protocol sits in front of it so the tests exercise the retry
policy without a socket.
"""

from __future__ import annotations

import json
import logging
import random
import urllib.error
import urllib.request
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol

logger = logging.getLogger(__name__)

USER_AGENT = "sich-edmc-plugin/1.0"
DEFAULT_TIMEOUT = 20.0

# Backoff: 5 s, 10 s, 20 s, 40 s, … capped. Jittered, because every copy of
# this plugin wakes to the same clock — the server coming back up must not
# be met by every pilot's spool at once (`NFR-PERF-01` is 20 concurrent
# users, not 20 simultaneous replays).
BACKOFF_BASE_SECONDS = 5.0
BACKOFF_CAP_SECONDS = 300.0
BACKOFF_JITTER = 0.25


class Outcome(Enum):
    """What to do with the batch that produced this response."""

    ACCEPTED = "accepted"
    RETRY = "retry"
    REFUSED = "refused"


@dataclass(frozen=True, slots=True)
class Result:
    """The outcome of one attempt, and what to tell the pilot."""

    outcome: Outcome
    message: str
    status: int | None = None
    job_id: int | None = None
    accepted: int = 0
    duplicates: int = 0
    token_rejected: bool = False

    @property
    def should_drop(self) -> bool:
        """True when the batch must leave the spool — accepted or hopeless."""
        return self.outcome in (Outcome.ACCEPTED, Outcome.REFUSED)


@dataclass(frozen=True, slots=True)
class Response:
    """A transport's answer: a status and a body, or a transport error."""

    status: int | None
    body: bytes = b""
    error: str | None = None


class Transport(Protocol):
    """How a request leaves the machine. Replaced wholesale in tests."""

    def post(
        self, url: str, *, token: str, payload: dict[str, Any], timeout: float
    ) -> Response: ...


class UrllibTransport:
    """The real one: `urllib` with an explicit timeout and no redirects.

    No redirect following. A token is an `Authorization` header, and
    `urllib` would happily replay it to wherever a redirect pointed —
    including a different host. A misconfigured URL should fail loudly
    rather than send the credential somewhere new.
    """

    def post(
        self, url: str, *, token: str, payload: dict[str, Any], timeout: float
    ) -> Response:
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(request, timeout=timeout) as reply:
                return Response(status=int(reply.status), body=reply.read())
        except urllib.error.HTTPError as exc:
            # An HTTP error is still an answer, and the body carries the
            # server's error envelope — which is the message worth showing.
            return Response(status=int(exc.code), body=exc.read())
        except urllib.error.URLError as exc:
            return Response(status=None, error=str(exc.reason))
        except (TimeoutError, OSError) as exc:
            return Response(status=None, error=str(exc))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def backoff_delay(attempts: int, *, jitter: float = BACKOFF_JITTER) -> float:
    """Seconds to wait before attempt number `attempts + 1`.

    Doubling, capped, then jittered by +/- `jitter`. The same shape the EDDN
    subscriber uses (`edbgs.eddn.relay`) and for the same reason: an
    unjittered retry train is a thundering herd with extra steps.
    """
    # `2.0 **`, not `2 **`: an int raised to an int is `Any` to mypy,
    # because a negative exponent would make it a float.
    raw = min(BACKOFF_BASE_SECONDS * (2.0 ** max(0, attempts)), BACKOFF_CAP_SECONDS)
    spread = raw * jitter
    return max(1.0, raw + random.uniform(-spread, spread))


def _message_from(body: bytes, fallback: str) -> str:
    """The server's own error message, if it sent its envelope.

    05-API.md guarantees `{"error": {"code", "message"}}` for every
    failure, so the message a pilot sees is the one the server wrote —
    "this API token is not valid, it may have been revoked" is actionable
    where "HTTP 401" is not.
    """
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return fallback
    if isinstance(parsed, dict):
        error = parsed.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            if isinstance(message, str) and message:
                return message
    return fallback


def classify(response: Response) -> Result:
    """Sort one response into the three outcomes."""
    if response.status is None:
        # No answer at all: the server may be down, the laptop may be
        # offline, the DNS may be wrong. All of them are "try later".
        return Result(
            outcome=Outcome.RETRY,
            message=f"Sich unreachable ({response.error or 'no response'}). Spooled.",
        )

    status = response.status

    if status in (200, 201, 202):
        job_id, accepted, duplicates = _read_acknowledgement(response.body)
        if duplicates and not accepted:
            return Result(
                outcome=Outcome.ACCEPTED,
                message=f"Already uploaded ({duplicates} lines).",
                status=status,
                job_id=job_id,
                duplicates=duplicates,
            )
        return Result(
            outcome=Outcome.ACCEPTED,
            message=f"Uploaded {accepted} lines.",
            status=status,
            job_id=job_id,
            accepted=accepted,
            duplicates=duplicates,
        )

    if status == 401:
        return Result(
            outcome=Outcome.REFUSED,
            message=_message_from(
                response.body,
                "Sich rejected the API token. Create a new one on your "
                "profile and paste it into the plugin settings.",
            ),
            status=status,
            token_rejected=True,
        )

    if status == 429 or status >= 500:
        return Result(
            outcome=Outcome.RETRY,
            message=_message_from(
                response.body, f"Sich returned {status}. Spooled for retry."
            ),
            status=status,
        )

    return Result(
        outcome=Outcome.REFUSED,
        message=_message_from(response.body, f"Sich refused the batch ({status})."),
        status=status,
    )


def _read_acknowledgement(body: bytes) -> tuple[int | None, int, int]:
    """`(job_id, accepted, duplicates)` out of the `202` envelope.

    Tolerant of a body it cannot parse: the status already said the batch
    was accepted, and a plugin that discarded an acknowledgement over a
    changed field name would resend work the server has.
    """
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, 0, 0
    data = parsed.get("data") if isinstance(parsed, dict) else None
    if not isinstance(data, dict):
        return None, 0, 0
    job_id = data.get("job_id")
    return (
        job_id if isinstance(job_id, int) else None,
        int(data.get("accepted") or 0),
        int(data.get("duplicates") or 0),
    )


def endpoint(base_url: str) -> str:
    """The batch endpoint for a configured base URL.

    Accepts the site root (`https://sich.example`) or the API root, because
    both are things a pilot will paste, and a plugin that silently posted to
    a 404 would spool forever while looking configured.
    """
    trimmed = base_url.strip().rstrip("/")
    if trimmed.endswith("/api/v1"):
        return f"{trimmed}/ingest/journal-lines"
    return f"{trimmed}/api/v1/ingest/journal-lines"


class Sender(Protocol):
    """Anything that can post one batch and say what happened.

    The uploader's retry policy depends on this rather than on
    `BatchSender`, so a test can drive the policy with a canned response and
    `prefs_changed` can swap the sender wholesale when a pilot pastes a new
    token.
    """

    def send(self, *, fid: str, cmdr: str | None, lines: list[str]) -> Result: ...


@dataclass(slots=True)
class BatchSender:
    """Posts one batch and classifies the answer."""

    base_url: str
    token: str
    transport: Transport
    timeout: float = DEFAULT_TIMEOUT

    def send(self, *, fid: str, cmdr: str | None, lines: list[str]) -> Result:
        if not self.base_url.strip():
            return Result(
                outcome=Outcome.RETRY,
                message="Sich URL is not configured. Open the plugin settings.",
            )
        if not self.token.strip():
            return Result(
                outcome=Outcome.RETRY,
                message="Sich API token is not configured. Open the plugin settings.",
            )

        payload: dict[str, Any] = {"fid": fid, "lines": lines}
        if cmdr:
            payload["cmdr"] = cmdr

        response = self.transport.post(
            endpoint(self.base_url),
            token=self.token,
            payload=payload,
            timeout=self.timeout,
        )
        result = classify(response)
        logger.debug(
            "sich.batch_sent",
            extra={"status": result.status, "outcome": result.outcome.value},
        )
        return result


__all__ = [
    "BACKOFF_CAP_SECONDS",
    "BatchSender",
    "Sender",
    "Outcome",
    "Response",
    "Result",
    "Transport",
    "UrllibTransport",
    "backoff_delay",
    "classify",
    "endpoint",
]
