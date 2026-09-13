"""Event-level deduplication.

Implements FR-ING-08: "Ingestion is idempotent. File key
`(fid, fileheader_timestamp, part)`; event key
`(fid, timestamp, event, payload_hash)`."

The hash is what makes re-uploads, plugin retries and overlapping EDDN
messages all safe (03-ARCHITECTURE.md Stage 2), and CLAUDE.md states the
assumption plainly: every message and file arrives more than once, out of
order.

Canonical JSON — sorted keys, no insignificant whitespace — because the same
event re-serialised with different key order must hash the same. Without
that, a re-upload through a different client would look like new data.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any


def canonical_json(payload: dict[str, Any]) -> str:
    """Deterministic JSON for hashing: sorted keys, compact, UTF-8 preserved.

    `ensure_ascii=False` so a localised name hashes by its characters rather
    than by an escape sequence — two clients writing the same text must agree
    (`FR-ING-17`).
    """
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def dedup_hash(
    *,
    fid: str | None,
    timestamp: datetime,
    event: str,
    payload: dict[str, Any],
) -> bytes:
    """The 32-byte key for one event.

    `fid` is part of the key because two commanders can genuinely produce
    identical events at the same instant — two pilots docking together
    generate the same `Docked` payload — and those are two observations, not
    one. `None` (EDDN, which carries no CMDR) hashes as the empty string.
    """
    digest = hashlib.sha256()
    digest.update((fid or "").encode("utf-8"))
    digest.update(b"\x00")
    # isoformat, not str(): the latter drops the 'T' and varies by tzinfo type.
    digest.update(timestamp.isoformat().encode("utf-8"))
    digest.update(b"\x00")
    digest.update(event.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(canonical_json(payload).encode("utf-8"))
    return digest.digest()


def file_sha256(data: bytes) -> str:
    """Hex digest of a whole uploaded file, stored on `journal_file.sha256`."""
    return hashlib.sha256(data).hexdigest()
