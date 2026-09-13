"""The Live/Legacy galaxy gate.

Implements FR-ING-15 and D-13. This runs **before dedup**, before anything
else touches an event (03-ARCHITECTURE.md Stage 1b), because it is the one
check whose failure is invisible afterwards:

> The Live (4.x) and Legacy (3.8) clients report the **same `SystemAddress`
> for different BGS states**. A Legacy observation written into Live history
> is not a visible error — it is a wrong influence number with a plausible
> timestamp, and it will be averaged into charts and attribution forever.

CLAUDE.md domain rule 10 states the same thing as a rule: gate on
`gameversion` before anything else.

A journal is rejected **whole**, with the reason shown to the uploader
(`FR-ING-15`, 06-PLAN.md Phase 2). Partial acceptance would mean deciding
per event which galaxy it came from, which the data does not support.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

# Live is 4.x. Legacy is 3.8.x. Frontier has shipped nothing else since the
# split, but an unrecognised version is refused rather than assumed Live:
# the cost of wrongly rejecting a file is an error message, and the cost of
# wrongly accepting one is silent corruption of influence history.
LIVE_MAJOR: Final = 4

_VERSION_PATTERN = re.compile(r"^\s*(\d+)\.(\d+)")


class GalaxyGateError(Exception):
    """A journal that must not be ingested. Carries text fit for the uploader."""

    def __init__(self, reason: str, *, game_version: str | None) -> None:
        self.reason = reason
        self.game_version = game_version
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class GalaxyVerdict:
    """The outcome of gating one file or message."""

    is_live: bool
    game_version: str | None
    reason: str | None = None


def classify(game_version: str | None) -> GalaxyVerdict:
    """Decide whether `game_version` denotes the Live galaxy.

    Returns a verdict rather than raising, so callers that count rather than
    reject — the EDDN subscriber drops non-Live messages and counts them in
    metrics rather than logging each (`FR-ING-15`) — can use the same rule.
    """
    if not game_version:
        return GalaxyVerdict(
            is_live=False,
            game_version=game_version,
            reason=(
                "The file header carries no game version, so it cannot be shown "
                "to be from the Live galaxy. Live and Legacy report the same "
                "system ids for different BGS states, so an unidentifiable file "
                "is refused rather than risked."
            ),
        )

    match = _VERSION_PATTERN.match(game_version)
    if match is None:
        return GalaxyVerdict(
            is_live=False,
            game_version=game_version,
            reason=(
                f"Unrecognised game version {game_version!r}. Only Live "
                f"({LIVE_MAJOR}.x) journals are ingested."
            ),
        )

    major = int(match.group(1))
    if major != LIVE_MAJOR:
        return GalaxyVerdict(
            is_live=False,
            game_version=game_version,
            reason=(
                f"This journal is from the Legacy galaxy (game version "
                f"{game_version}). Legacy and Live share system ids but have "
                f"separate BGS states, so Legacy data is never stored."
            ),
        )

    return GalaxyVerdict(is_live=True, game_version=game_version)


def require_live(game_version: str | None) -> str:
    """Return the version, or raise `GalaxyGateError` with the uploader's reason."""
    verdict = classify(game_version)
    if not verdict.is_live or verdict.game_version is None:
        raise GalaxyGateError(verdict.reason or "Not a Live journal", game_version=game_version)
    return verdict.game_version
