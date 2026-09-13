"""EDDN message envelope and the schema filter.

Implements FR-ING-06: "The EDDN subscriber consumes `journal/1`,
`commodity/3`, `outfitting/2`, `shipyard/2`; test/beta schemas are ignored."

An EDDN message is a zlib-compressed JSON object with three parts: a
`$schemaRef` naming what it is, a `header` describing who uploaded it, and a
`message` carrying the payload. The header's `uploaderID` is used for
deduplication only and is never stored against a CMDR
(03-ARCHITECTURE.md Stage 1) — it identifies a stranger's game client, and
this project has no business keeping it.

**Where `gameversion` lives.** 03-ARCHITECTURE.md says to gate on
`header.gameversion` / `header.gamebuild`, and that is where EDDN puts it —
but relays have carried it inside `message` too, depending on the uploader's
software. Both are read, header first, so the galaxy gate cannot be evaded
by an older uploader putting it in the other place (`FR-ING-15`).
"""

from __future__ import annotations

import json
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

SCHEMA_PREFIX: Final = "https://eddn.edcd.io/schemas/"

JOURNAL_SCHEMA: Final = "journal/1"
COMMODITY_SCHEMA: Final = "commodity/3"
OUTFITTING_SCHEMA: Final = "outfitting/2"
SHIPYARD_SCHEMA: Final = "shipyard/2"

ACCEPTED_SCHEMAS: Final[frozenset[str]] = frozenset(
    {JOURNAL_SCHEMA, COMMODITY_SCHEMA, OUTFITTING_SCHEMA, SHIPYARD_SCHEMA}
)

# EDDN publishes test copies of every schema under a `/test` suffix. They
# carry deliberately fabricated data and must never reach storage.
TEST_SUFFIXES: Final = ("/test", "/beta")


class DecodeError(Exception):
    """A relay frame that could not be turned into a message."""


@dataclass(frozen=True, slots=True)
class EddnMessage:
    """One decoded EDDN message."""

    schema: str
    header: dict[str, Any]
    message: dict[str, Any]

    @property
    def uploader_id(self) -> str:
        """Used for deduplication only; never stored (03-ARCHITECTURE.md Stage 1)."""
        value = self.header.get("uploaderID")
        return value if isinstance(value, str) else ""

    @property
    def software(self) -> str:
        name = self.header.get("softwareName")
        version = self.header.get("softwareVersion")
        return f"{name} {version}".strip() if isinstance(name, str) else ""

    @property
    def game_version(self) -> str | None:
        """`gameversion`, header first then message. See the module docstring."""
        for source in (self.header, self.message):
            value = source.get("gameversion")
            if isinstance(value, str) and value:
                return value
        return None

    @property
    def game_build(self) -> str | None:
        for source in (self.header, self.message):
            value = source.get("gamebuild") or source.get("build")
            if isinstance(value, str) and value:
                return value
        return None

    @property
    def event(self) -> str | None:
        value = self.message.get("event")
        return value if isinstance(value, str) else None

    @property
    def system_address(self) -> int | None:
        value = self.message.get("SystemAddress")
        return value if isinstance(value, int) else None

    @property
    def timestamp(self) -> str | None:
        value = self.message.get("timestamp")
        return value if isinstance(value, str) else None

    @property
    def gateway_timestamp(self) -> datetime | None:
        raw = self.header.get("gatewayTimestamp")
        if not isinstance(raw, str):
            return None
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None


def short_schema(schema_ref: str) -> str:
    """`https://eddn.edcd.io/schemas/journal/1` -> `journal/1`."""
    return schema_ref.removeprefix(SCHEMA_PREFIX)


def is_accepted(schema_ref: str) -> bool:
    """True for the four schemas this project consumes (`FR-ING-06`).

    A test or beta variant is rejected even when its base schema is accepted:
    `journal/1/test` carries fabricated data, and one row of it in an
    influence history is indistinguishable from a real one afterwards.
    """
    short = short_schema(schema_ref)
    if any(short.endswith(suffix) for suffix in TEST_SUFFIXES):
        return False
    return short in ACCEPTED_SCHEMAS


def decode(frame: bytes) -> EddnMessage:
    """Decompress and parse one relay frame.

    Raises `DecodeError` for anything unusable. The relay is a public
    firehose: malformed frames happen, and one must cost a counter increment
    rather than the subscriber's life.
    """
    try:
        raw = zlib.decompress(frame)
    except zlib.error as exc:
        raise DecodeError(f"not zlib: {exc}") from exc

    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise DecodeError(f"not JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise DecodeError("payload is not an object")

    schema_ref = payload.get("$schemaRef")
    if not isinstance(schema_ref, str):
        raise DecodeError("no $schemaRef")

    header = payload.get("header")
    message = payload.get("message")
    if not isinstance(header, dict) or not isinstance(message, dict):
        raise DecodeError("header or message missing")

    return EddnMessage(schema=short_schema(schema_ref), header=header, message=message)
