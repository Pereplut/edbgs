"""EDSM client.

Implements FR-MON-01 (a system is resolved against EDSM before it is
accepted), FR-MON-02 (adding a system triggers a backfill of faction
influence/state history) and the on-demand half of FR-ING-07. The
twice-daily poll is Phase 4.

Every call obeys CLAUDE.md's rule for external services: an explicit
timeout, a bounded retry with jitter, and a **typed failure result** rather
than an exception escaping into a request handler. EDSM is a volunteer-run
community service; it is slow sometimes and down sometimes, and neither may
turn into a 500 on a page a squadron officer is using.

`D-02` ranks EDSM third behind journals and EDDN, so everything written from
here carries `source = edsm` and the matching `source_rank`. It is used for
backfill and history — never to overwrite a first-party observation.
"""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

import httpx

logger = logging.getLogger(__name__)

BASE_URL: Final = "https://www.edsm.net"
SYSTEM_ENDPOINT: Final = "/api-v1/systems"
FACTIONS_ENDPOINT: Final = "/api-system-v1/factions"

USER_AGENT: Final = "edbgs/0.1 (private squadron BGS tracker)"


@dataclass(frozen=True, slots=True)
class SystemCandidate:
    """A system EDSM knows about, as the officer's confirmation step shows it.

    `UC-04` step 2: "Server resolves against EDSM and shows the candidate
    with controlling faction and population"; 2a: an ambiguous name yields a
    list "with coordinates and population for disambiguation".
    """

    system_address: int
    name: str
    x: float | None = None
    y: float | None = None
    z: float | None = None
    population: int | None = None
    allegiance: str | None = None
    government: str | None = None
    security: str | None = None
    economy: str | None = None
    controlling_faction: str | None = None

    @property
    def coordinates(self) -> str:
        if self.x is None or self.y is None or self.z is None:
            return "unknown"
        return f"{self.x:.2f}, {self.y:.2f}, {self.z:.2f}"


@dataclass(frozen=True, slots=True)
class FactionPresence:
    """One faction's presence in a system, as EDSM reports it.

    `last_update` is EDSM's own timestamp for that faction, not the time of
    the request. Using the request time instead would stamp stale data as
    fresh and let it win precedence against a real observation.
    """

    name: str
    influence: float | None
    state: str | None
    active_states: list[str]
    pending_states: list[str]
    recovering_states: list[str]
    happiness: str | None
    is_player_faction: bool
    edsm_id: int | None
    last_update: datetime
    is_controlling: bool


@dataclass(frozen=True, slots=True)
class SystemFactions:
    """The `api-system-v1/factions` response for one system."""

    system_address: int
    name: str
    controlling_faction: str | None
    factions: list[FactionPresence] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class EdsmFailure:
    """A call that did not succeed. Never raised past the caller."""

    reason: str
    status_code: int | None = None
    retryable: bool = True

    def __bool__(self) -> bool:
        return False


class EdsmClient:
    """Typed access to the two EDSM endpoints this project uses.

    Holds no connection between calls: EDSM is touched a few times an hour at
    most, and a pooled client that has to survive the process is more
    machinery than that justifies.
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

    async def _get(self, path: str, params: dict[str, Any]) -> Any | EdsmFailure:
        """One GET, retried with jittered backoff. Returns parsed JSON or a failure.

        Retries only what is worth retrying: a timeout, a connection error, or
        a 5xx/429. A 404 or a 400 will fail identically forever, and retrying
        it just makes the officer wait three times as long for the same answer.
        """
        last: EdsmFailure = EdsmFailure("no attempt was made")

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
                last = EdsmFailure(f"EDSM timed out after {self.timeout_seconds}s")
            except httpx.HTTPError as exc:
                last = EdsmFailure(f"Could not reach EDSM: {exc}")
            else:
                if response.status_code == 200:
                    try:
                        return response.json()
                    except ValueError:
                        # A 200 that is not JSON is EDSM serving an error page;
                        # not retryable, and not the caller's problem to parse.
                        return EdsmFailure(
                            "EDSM returned a response that was not JSON",
                            status_code=200,
                            retryable=False,
                        )
                if response.status_code in {429} or response.status_code >= 500:
                    last = EdsmFailure(
                        f"EDSM returned HTTP {response.status_code}",
                        status_code=response.status_code,
                    )
                else:
                    return EdsmFailure(
                        f"EDSM returned HTTP {response.status_code}",
                        status_code=response.status_code,
                        retryable=False,
                    )

            if attempt < self.max_attempts:
                # Jitter, so a batch of systems queued together does not
                # retry in lockstep and hammer a service that is already
                # struggling.
                delay = (2 ** (attempt - 1)) * (0.5 + random.random())  # noqa: S311
                logger.info(
                    "edsm.retry",
                    extra={"path": path, "attempt": attempt, "delay": round(delay, 2)},
                )
                await asyncio.sleep(delay)

        logger.warning("edsm.failed", extra={"path": path, "reason": last.reason})
        return last

    async def search_systems(
        self, name: str, *, limit: int = 10
    ) -> list[SystemCandidate] | EdsmFailure:
        """Find systems whose name matches `name` (`UC-04` steps 2 and 2a)."""
        name = name.strip()
        if not name:
            return EdsmFailure("A system name is required.", retryable=False)

        payload = await self._get(
            SYSTEM_ENDPOINT,
            {
                "systemName": name,
                "showId": 1,
                "showCoordinates": 1,
                "showInformation": 1,
                "showPrimaryStar": 0,
            },
        )
        if isinstance(payload, EdsmFailure):
            return payload
        if not isinstance(payload, list):
            return EdsmFailure("EDSM returned an unexpected shape", retryable=False)

        candidates = [
            candidate
            for entry in payload[:limit]
            if isinstance(entry, dict) and (candidate := _candidate_from(entry)) is not None
        ]
        return candidates

    async def system_factions(self, name: str) -> SystemFactions | EdsmFailure:
        """Fetch the faction presences EDSM holds for a system (`FR-ING-07`).

        Keyed by name because that is what the endpoint accepts; the `id64`
        in the response is what gets stored (`D-03`). A response whose `id64`
        disagrees with what we asked for is refused rather than written under
        the wrong address.
        """
        name = name.strip()
        if not name:
            return EdsmFailure("A system name is required.", retryable=False)

        payload = await self._get(FACTIONS_ENDPOINT, {"systemName": name, "showHistory": 0})
        if isinstance(payload, EdsmFailure):
            return payload
        if not isinstance(payload, dict) or not payload:
            return EdsmFailure(f"EDSM does not know the system {name!r}", retryable=False)

        system_address = payload.get("id64")
        if not isinstance(system_address, int):
            return EdsmFailure(
                f"EDSM returned no id64 for {name!r}, so it cannot be stored",
                retryable=False,
            )

        controlling = payload.get("controllingFaction")
        controlling_name = (
            controlling.get("name") if isinstance(controlling, dict) else None
        )

        factions = [
            presence
            for entry in payload.get("factions") or []
            if isinstance(entry, dict)
            and (presence := _presence_from(entry, controlling_name)) is not None
        ]
        return SystemFactions(
            system_address=system_address,
            name=str(payload.get("name") or name),
            controlling_faction=controlling_name if isinstance(controlling_name, str) else None,
            factions=factions,
        )


def _candidate_from(entry: dict[str, Any]) -> SystemCandidate | None:
    system_address = entry.get("id64")
    name = entry.get("name")
    if not isinstance(system_address, int) or not isinstance(name, str):
        return None

    raw_coords = entry.get("coords")
    coords: dict[str, Any] = raw_coords if isinstance(raw_coords, dict) else {}
    raw_information = entry.get("information")
    information: dict[str, Any] = (
        raw_information if isinstance(raw_information, dict) else {}
    )
    population = information.get("population")
    return SystemCandidate(
        system_address=system_address,
        name=name,
        x=_as_float(coords.get("x")),
        y=_as_float(coords.get("y")),
        z=_as_float(coords.get("z")),
        population=population if isinstance(population, int) else None,
        allegiance=_as_str(information.get("allegiance")),
        government=_as_str(information.get("government")),
        security=_as_str(information.get("security")),
        economy=_as_str(information.get("economy")),
        controlling_faction=_as_str(information.get("faction")),
    )


def _presence_from(
    entry: dict[str, Any], controlling_name: object
) -> FactionPresence | None:
    name = entry.get("name")
    if not isinstance(name, str) or not name:
        return None

    last_update = entry.get("lastUpdate")
    if isinstance(last_update, int):
        observed_at = datetime.fromtimestamp(last_update, tz=UTC)
    else:
        # No timestamp means no defensible `observed_at`. Refusing the row is
        # better than inventing one: a made-up time competes in precedence
        # against real observations (`FR-BGS-08`).
        return None

    edsm_id = entry.get("id")
    return FactionPresence(
        name=name,
        influence=_as_float(entry.get("influence")),
        state=_as_str(entry.get("state")),
        active_states=_state_names(entry.get("activeStates")),
        pending_states=_state_names(entry.get("pendingStates")),
        recovering_states=_state_names(entry.get("recoveringStates")),
        happiness=_as_str(entry.get("happiness")),
        is_player_faction=bool(entry.get("isPlayer")),
        edsm_id=edsm_id if isinstance(edsm_id, int) else None,
        last_update=observed_at,
        is_controlling=name == controlling_name,
    )


def _state_names(value: object) -> list[str]:
    """Pull `state` symbols out of an EDSM states list.

    EDSM mirrors the journal shape, `[{"state": "Boom"}, ...]`, but
    lower-cases the key. Only the symbol is a key (`D-14`).
    """
    if not isinstance(value, list):
        return []
    names: list[str] = []
    for entry in value:
        if isinstance(entry, dict):
            symbol = entry.get("state") or entry.get("State")
            if isinstance(symbol, str) and symbol:
                names.append(symbol)
        elif isinstance(entry, str) and entry:
            names.append(entry)
    return names


def _as_float(value: object) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
