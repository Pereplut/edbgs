"""Fixtures and helpers for the Phase 2 ingestion tests.

The journal corpus is 713 files and 183 MB (04-DATA-MODEL.md), which is a
build step rather than a test suite. These helpers pick from it deliberately:
a named handful for the fast tier, and the whole thing only where throughput
is the thing under test.

`ingest` runs the pipeline directly rather than through the worker, because
what Phase 2's acceptance criteria assert is what ends up in the database —
the queue hop is tested separately and does not need repeating per case.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest.pipeline import FileResult, get_or_create_cmdr, ingest_journal_file, parse_lines
from edbgs.models.galaxy import MonitoredSystem
from edbgs.models.tenancy import Squadron

REPO_ROOT = Path(__file__).resolve().parent.parent
JOURNALS = REPO_ROOT / "tests" / "fixtures" / "journals"
SYNTHETIC = REPO_ROOT / "tests" / "fixtures" / "synthetic"

# Tables the ingest and BGS phases write, cleared between tests. Ordering
# is cosmetic; CASCADE handles the dependencies.
INGEST_TABLES = (
    "attribution",
    "conflict_day",
    "conflict",
    "activity",
    "mission_effect",
    "mission",
    "presence_tick",
    "tick",
    "raw_event",
    "cmdr_location_history",
    "presence_observation",
    "journal_file",
    "ingest_job",
    "monitored_system",
    "market_item",
    "market_state",
    "commodity",
    "station",
    "star_system",
)

# The system the synthetic fixtures visit (`scripts/make_synthetic_fixtures.py`).
SYNTHETIC_SYSTEM = 1178691684707


@dataclass(frozen=True, slots=True)
class Journal:
    """A fixture file, read once."""

    path: Path

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def data(self) -> bytes:
        return self.path.read_bytes()

    @property
    def systems(self) -> set[int]:
        """Every `SystemAddress` the file mentions, for monitoring setup."""
        parsed = parse_lines(self.data)
        return {
            address
            for event in parsed.events
            if (address := getattr(event, "system_address", None)) is not None
        }

    @property
    def fid(self) -> str | None:
        return parse_lines(self.data).fid


def synthetic(name: str) -> Journal:
    return Journal(SYNTHETIC / name)


def corpus(name: str) -> Journal:
    return Journal(JOURNALS / name)


@pytest.fixture
async def ingest_db(db: AsyncSession) -> AsyncIterator[AsyncSession]:
    """A database with the Phase 2 tables cleared as well as the Phase 1 ones."""
    await db.execute(
        text(f"TRUNCATE {', '.join(INGEST_TABLES)} RESTART IDENTITY CASCADE")
    )
    await db.commit()
    yield db


async def make_squadron(
    session: AsyncSession, *, slug: str = "test-wing", monitors: set[int] | None = None
) -> Squadron:
    """A squadron watching `monitors`, so the Stage 5 filter has something to pass."""
    squadron = Squadron(name=slug.replace("-", " ").title(), slug=slug)
    session.add(squadron)
    await session.flush()
    for address in monitors or set():
        session.add(
            MonitoredSystem(squadron_id=squadron.id, system_address=address)
        )
    await session.commit()
    return squadron


async def ingest(
    session: AsyncSession,
    journal: Journal,
    *,
    fid: str | None = None,
    uploaded_by: int | None = None,
) -> FileResult:
    """Run the pipeline over one fixture and commit, as the worker would."""
    parsed = parse_lines(journal.data)
    cmdr = await get_or_create_cmdr(session, fid or parsed.fid or "F0", parsed.cmdr_name)
    await session.flush()
    result = await ingest_journal_file(
        session,
        filename=journal.name,
        data=journal.data,
        uploaded_by=uploaded_by,
        cmdr=cmdr,
    )
    await session.commit()
    return result
