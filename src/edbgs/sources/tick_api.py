"""Community tick API client — EDCD's BGS tick detector.

Answers the second half of `FR-BGS-07`: "a community tick API, polled by
the worker". `OQ-02` asked which API and whether it is reachable; the
answer recorded in 07-OPEN-QUESTIONS.md is <https://tick.edcd.io/>, and
`D-35` supersedes `D-26` accordingly.

The contract, verified against the live service rather than assumed:

    GET /api/tick
    -> "2026-10-30T16:58:04+00:00"

    GET /api/ticks?start=2026-10-25&end=2026-10-27
    -> [{"TIME": "2026-10-26T09:11:45+00:00"},
        {"TIME": "2026-10-26T16:11:05+00:00"},
        {"TIME": "2026-10-27T16:57:46+00:00"}]

Two things that sample shows, which the code is built around:

- **`/api/tick` returns a bare JSON string, not an object.** A client
  written against an assumed `{"time": ...}` would parse nothing and report
  "no tick" forever, which is the quiet failure `D-26` was worried about.
- **A calendar day can carry two ticks.** 2026-10-26 above has two. Nothing
  here treats a tick as daily, and 06-PLAN.md already says so for conflict
  days ("a calendar day may hold none or two").

Timestamps arrive with an explicit `+00:00`. They are normalised to
timezone-aware UTC here, at the boundary, because a naive datetime reaching
the database is a test failure (domain rule 2, `NFR-QUAL-03`).

The service documents no rate limit and suggests polling `/api/tick` every
60 s. `edbgs.worker.jobs` polls more slowly than that — see the cron
comments — because a tick that is minutes old is no less useful to a
bucketing job that runs hourly, and this is a volunteer-run service.

Like the EDSM client, every call obeys CLAUDE.md's rule for external
services: explicit timeout, bounded retry with jitter, and a **typed
failure result** rather than an exception reaching a worker job.
"""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Final

import httpx

logger = logging.getLogger(__name__)

BASE_URL: Final = "https://tick.edcd.io"
LATEST_ENDPOINT: Final = "/api/tick"
RANGE_ENDPOINT: Final = "/api/ticks"

USER_AGENT: Final = "edbgs/0.1 (private squadron BGS tracker)"

# The field name in `/api/ticks`. Upper case, as the service writes it.
TIME_KEY: Final = "TIME"

# `/api/ticks` defaults `start` to 2014-12-16 — the whole history of the
# game. A request without an explicit start would return thousands of rows
# to answer a question about this week.
EARLIEST_START: Final = date(2014, 12, 16)


@dataclass(frozen=True, slots=True)
class TickApiFailure:
    """A call that did not succeed. Never raised past the caller.

    Falsy, so a caller can write `if not result:` — and, more to the point,
    so that a failure is never mistaken for "there are no ticks". The
    difference matters: no ticks would be a reason to stop looking, and a
    failure is a reason to try again later with the inferred ticks left
    exactly as they were.
    """

    reason: str
    status_code: int | None = None
    retryable: bool = True

    def __bool__(self) -> bool:
        return False


def parse_timestamp(raw: object) -> datetime | None:
    """One API timestamp as timezone-aware UTC, or None if it is not one.

    Returns None rather than raising: one unparseable entry in a range
    response is worth skipping and counting, not worth discarding the other
    ticks in the same reply over.

    A value with no offset is read as UTC — the service documents UTC and
    sends `+00:00` — but it is logged, because a timestamp that stopped
    carrying its offset is a change in somebody else's contract and the
    first place it would show up is a tick an hour or two out of place.
    """
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        logger.warning("tick_api.naive_timestamp", extra={"value": raw})
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class TickApiClient:
    """Typed access to the two endpoints of the community tick API.

    Holds no connection between calls, for the same reason the EDSM client
    does not: this is touched a handful of times an hour, and a pooled
    client that has to survive the process is more machinery than that
    justifies.
    """

    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        timeout_seconds: float = 10.0,
        max_attempts: int = 3,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max_attempts
        # Injected in tests so no test touches the network.
        self._transport = transport

    async def _get(
        self, path: str, params: dict[str, Any] | None = None
    ) -> Any | TickApiFailure:
        """One GET, retried with jittered backoff. Parsed JSON or a failure.

        Retries a timeout, a connection error, a 429 and a 5xx. A 4xx will
        fail identically forever — retrying a malformed date range three
        times just delays the same answer.
        """
        last: TickApiFailure = TickApiFailure("no attempt was made")

        for attempt in range(1, self.max_attempts + 1):
            try:
                async with httpx.AsyncClient(
                    base_url=self.base_url,
                    timeout=self.timeout_seconds,
                    transport=self._transport,
                    headers={"User-Agent": USER_AGENT},
                ) as client:
                    response = await client.get(path, params=params)
            except httpx.TimeoutException:
                last = TickApiFailure(
                    f"The tick API timed out after {self.timeout_seconds}s"
                )
            except httpx.HTTPError as exc:
                last = TickApiFailure(f"Could not reach the tick API: {exc}")
            else:
                if response.status_code == 200:
                    try:
                        return response.json()
                    except ValueError:
                        return TickApiFailure(
                            "The tick API returned a response that was not JSON",
                            status_code=200,
                            retryable=False,
                        )
                if response.status_code == 429 or response.status_code >= 500:
                    last = TickApiFailure(
                        f"The tick API returned HTTP {response.status_code}",
                        status_code=response.status_code,
                    )
                else:
                    return TickApiFailure(
                        f"The tick API returned HTTP {response.status_code}",
                        status_code=response.status_code,
                        retryable=False,
                    )

            if attempt < self.max_attempts:
                delay = (2 ** (attempt - 1)) * (0.5 + random.random())  # noqa: S311
                logger.info(
                    "tick_api.retry",
                    extra={"path": path, "attempt": attempt, "delay": round(delay, 2)},
                )
                await asyncio.sleep(delay)

        logger.warning("tick_api.failed", extra={"path": path, "reason": last.reason})
        return last

    async def latest_tick(self) -> datetime | TickApiFailure:
        """The most recent tick the service has detected (`GET /api/tick`).

        The response is a bare JSON string, so a dict or a list here means
        the contract changed and is reported as such rather than silently
        read as "no tick yet".
        """
        payload = await self._get(LATEST_ENDPOINT)
        if isinstance(payload, TickApiFailure):
            return payload

        moment = parse_timestamp(payload)
        if moment is None:
            return TickApiFailure(
                "The tick API returned something that is not a timestamp",
                retryable=False,
            )
        return moment

    async def ticks_between(
        self, start: date, end: date
    ) -> list[datetime] | TickApiFailure:
        """Every tick in `[start, end]`, oldest first (`GET /api/ticks`).

        Both bounds are inclusive dates, which is what the service accepts —
        so this cannot ask about part of a day. That is fine for its one
        caller: confirming ticks we inferred days ago needs whole days of
        coverage, not a precise cut.

        Unparseable entries are skipped and counted rather than failing the
        call: a reply with four good ticks and one malformed one should
        confirm four ticks.
        """
        if end < start:
            return TickApiFailure(
                "The tick API range ends before it starts", retryable=False
            )
        if start < EARLIEST_START:
            start = EARLIEST_START

        payload = await self._get(
            RANGE_ENDPOINT,
            {"start": start.isoformat(), "end": end.isoformat()},
        )
        if isinstance(payload, TickApiFailure):
            return payload
        if not isinstance(payload, list):
            return TickApiFailure(
                "The tick API returned an unexpected shape for a range",
                retryable=False,
            )

        moments: list[datetime] = []
        skipped = 0
        for entry in payload:
            raw = entry.get(TIME_KEY) if isinstance(entry, dict) else None
            moment = parse_timestamp(raw)
            if moment is None:
                skipped += 1
                continue
            moments.append(moment)

        if skipped:
            logger.warning(
                "tick_api.unparseable_entries",
                extra={"skipped": skipped, "returned": len(payload)},
            )
        return sorted(moments)


__all__ = [
    "BASE_URL",
    "LATEST_ENDPOINT",
    "RANGE_ENDPOINT",
    "TickApiClient",
    "TickApiFailure",
    "parse_timestamp",
]
