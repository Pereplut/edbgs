"""The plugin's local spool: batches that have not been acknowledged yet.

Implements `UC-02` 2a ("server unreachable -> plugin queues to a local
SQLite spool and replays on reconnect") and the Phase 8 criterion "killing
the server mid-session loses nothing".

**Why SQLite and not a list in memory.** The sentence the criterion turns on
is "killing the server", but the case that actually loses data is killing
*EDMC* — a crash, a reboot, a laptop lid closed mid-session. An in-memory
queue satisfies the literal wording and loses everything to the thing most
likely to happen. SQLite gives durability for one file and no dependencies:
it is in the standard library, EDMC ships it, and a plugin that needed a
package install would not be installed.

**Why batches and not lines.** A batch is the unit the server
acknowledges, and the unit idempotency is defined over (`D-32`). Spooling
lines and rebatching them on replay would produce different bytes and so a
different batch hash, which turns one duplicate-detected replay into a
re-parse.

Stdlib only, and no import of `edbgs`: this module runs inside EDMC, which
knows nothing about the server's code.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS batch (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    fid         TEXT    NOT NULL,
    cmdr        TEXT,
    lines       TEXT    NOT NULL,
    queued_at   REAL    NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT
);
CREATE INDEX IF NOT EXISTS ix_batch_queued_at ON batch (queued_at);
"""

# A spool that grows without limit is a disk-full bug waiting for a long
# outage. The oldest batches are dropped first: the newest state of the
# galaxy is the more useful half, and the server can be re-fed an old
# session from the journal files on disk, which is what the upload form is
# for.
MAX_SPOOLED_BATCHES = 2000


@dataclass(frozen=True, slots=True)
class SpooledBatch:
    """One unacknowledged batch, as it came off the spool."""

    id: int
    fid: str
    cmdr: str | None
    lines: list[str]
    attempts: int

    @property
    def line_count(self) -> int:
        return len(self.lines)


class Spool:
    """Durable FIFO of unacknowledged batches, safe across threads.

    One connection, guarded by a lock, with `check_same_thread=False`: the
    plugin has a sender thread and EDMC's own journal thread, and two
    connections to one SQLite file would take turns being locked out of it.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._write() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock, self._db:
            yield self._db

    def add(self, *, fid: str, cmdr: str | None, lines: list[str], now: float) -> int:
        """Spool a batch and return its id. Trims the oldest if over the cap."""
        payload = json.dumps(lines)
        with self._write() as db:
            cursor = db.execute(
                "INSERT INTO batch (fid, cmdr, lines, queued_at) VALUES (?, ?, ?, ?)",
                (fid, cmdr, payload, now),
            )
            db.execute(
                "DELETE FROM batch WHERE id NOT IN "
                "(SELECT id FROM batch ORDER BY id DESC LIMIT ?)",
                (MAX_SPOOLED_BATCHES,),
            )
        return int(cursor.lastrowid or 0)

    def next_batch(self) -> SpooledBatch | None:
        """The oldest unacknowledged batch, or None when the spool is empty.

        Oldest first, so events reach the server in the order the game wrote
        them. Order is a convenience rather than a correctness requirement —
        the server resolves location from its own timeline by timestamp
        (domain rule 4) and ingestion is order-independent (`FR-ING-09`) —
        but a server reading a session in order is a server whose logs can
        be followed.
        """
        with self._lock:
            row = self._db.execute(
                "SELECT id, fid, cmdr, lines, attempts FROM batch "
                "ORDER BY id LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return SpooledBatch(
            id=int(row["id"]),
            fid=str(row["fid"]),
            cmdr=row["cmdr"],
            lines=list(json.loads(row["lines"])),
            attempts=int(row["attempts"]),
        )

    def acknowledge(self, batch_id: int) -> None:
        """Drop a batch the server accepted — or told us it already had.

        A duplicate is an acknowledgement: the server holds the bytes, so
        keeping them to retry forever would be a loop (`D-32`).
        """
        with self._write() as db:
            db.execute("DELETE FROM batch WHERE id = ?", (batch_id,))

    def record_failure(self, batch_id: int, error: str) -> None:
        """Count an attempt and keep the batch for the next one."""
        with self._write() as db:
            db.execute(
                "UPDATE batch SET attempts = attempts + 1, last_error = ? "
                "WHERE id = ?",
                (error[:500], batch_id),
            )

    def pending(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT COUNT(*) AS n FROM batch").fetchone()
        return int(row["n"])

    def pending_lines(self) -> int:
        """Lines still unacknowledged, for the status line EDMC shows."""
        with self._lock:
            rows = self._db.execute("SELECT lines FROM batch").fetchall()
        return sum(len(json.loads(row["lines"])) for row in rows)

    def close(self) -> None:
        with self._lock:
            self._db.close()


__all__ = ["MAX_SPOOLED_BATCHES", "Spool", "SpooledBatch"]
