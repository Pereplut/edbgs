"""Batching policy: when a set of journal lines becomes a request.

Implements `UC-02` step 1 — "batching new lines (default: 30 s or 200
lines)" — as a pure function of what has arrived and what time it is, with
no I/O and no threads, so the policy can be tested without a clock or a
server.

**Why a commander change forces a flush.** A batch carries one `fid`
(05-API.md `POST /ingest/journal-lines`), and EDMC can switch commander
mid-session when a player logs into a second account. Mixing two
commanders' lines into one batch would submit one pilot's actions under the
other's identity, which the server would then refuse as a whole
(`edbgs.ingest.plugin.verify_fid`) — so the boundary is enforced here,
where the lines are still separable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

DEFAULT_MAX_LINES = 200
DEFAULT_MAX_SECONDS = 30.0

# 05-API.md's hard cap. The plugin's own batch size is well under it; this
# exists so a client that was reconfigured to something silly still sends
# requests the server will accept rather than 413s it cannot act on.
SERVER_MAX_LINES = 1000


@dataclass(frozen=True, slots=True)
class Batch:
    """A batch ready to send."""

    fid: str
    cmdr: str | None
    lines: list[str]

    @property
    def line_count(self) -> int:
        return len(self.lines)


@dataclass
class Batcher:
    """Accumulates lines and says when a batch is due.

    `max_lines` is clamped to the server's limit on construction rather
    than checked at send time: a batch that cannot be accepted should never
    be built.
    """

    max_lines: int = DEFAULT_MAX_LINES
    max_seconds: float = DEFAULT_MAX_SECONDS
    _fid: str | None = field(default=None, init=False)
    _cmdr: str | None = field(default=None, init=False)
    _lines: list[str] = field(default_factory=list, init=False)
    _opened_at: float | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.max_lines = max(1, min(self.max_lines, SERVER_MAX_LINES))
        self.max_seconds = max(1.0, self.max_seconds)

    @property
    def pending(self) -> int:
        return len(self._lines)

    def add(self, *, fid: str, cmdr: str | None, line: str, now: float) -> Batch | None:
        """Add one line. Returns a batch when adding it closed one.

        A line arriving for a different commander closes the current batch
        *before* being added, so the returned batch is the previous
        commander's and the new line opens the next one — never the other
        way round.
        """
        ready: Batch | None = None
        if self._fid is not None and fid != self._fid:
            ready = self.flush()

        if self._fid is None:
            self._fid = fid
            self._opened_at = now
        if cmdr:
            self._cmdr = cmdr
        self._lines.append(line)

        if ready is not None:
            return ready
        if len(self._lines) >= self.max_lines:
            return self.flush()
        return None

    def due(self, now: float) -> bool:
        """True when the open batch has been open long enough to send.

        The age of the *batch*, not of the last line: a pilot who docks and
        goes quiet should still have their last few events uploaded within
        the interval, which is what "appear on the site within one batch
        interval" means (06-PLAN.md Phase 8).
        """
        if not self._lines or self._opened_at is None:
            return False
        return (now - self._opened_at) >= self.max_seconds

    def flush(self) -> Batch | None:
        """Close and return the open batch, or None if there is nothing open."""
        if not self._lines or self._fid is None:
            return None
        batch = Batch(fid=self._fid, cmdr=self._cmdr, lines=self._lines)
        self._fid = None
        self._cmdr = None
        self._lines = []
        self._opened_at = None
        return batch


__all__ = [
    "DEFAULT_MAX_LINES",
    "DEFAULT_MAX_SECONDS",
    "SERVER_MAX_LINES",
    "Batch",
    "Batcher",
]
