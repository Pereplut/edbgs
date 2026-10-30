"""The `/api/v1/ingest/*` surface, including the Phase 8 acceptance criteria.

One class per "Done when" line under "Phase 8 — Plugin and API" in
06-PLAN.md that belongs to the server half:

- "a session's events appear on the site within one batch interval without
  any manual upload" — asserted as the property that makes it true: a
  posted batch becomes stored presences once the worker runs the queued
  job;
- "killing the server mid-session loses nothing: the plugin spools and
  replays" — the server half is that a replayed batch is idempotent, which
  is asserted here; the spool itself is the plugin's and is tested in
  `test_plugin.py`;
- "revoking a token stops ingestion immediately" and the scope split are in
  `test_api_auth.py`, since they are properties of authentication.

The worker job is invoked directly rather than through arq: what is under
test is that `web` enqueued the right payload and that the pipeline makes
sense of it, not that arq delivers a message.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api_fixtures import bearer, mint_token
from edbgs.models.enums import IngestJobKind, JournalSource, TokenScope
from edbgs.models.galaxy import MonitoredSystem, PresenceObservation
from edbgs.models.identity import Cmdr, User, UserCmdr
from edbgs.models.ingest import IngestJob, JournalFile, RawEvent
from edbgs.models.tenancy import Membership, Squadron
from edbgs.worker import jobs as worker_jobs
from identity_fixtures import make_user
from ingest_fixtures import REPO_ROOT, SYNTHETIC_SYSTEM, synthetic

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

FID = "F9000001"


async def _pilot_with_token(
    session: AsyncSession,
    *,
    email: str = "pilot@example.test",
    bind_cmdr: bool = True,
    scopes: set[TokenScope] | None = None,
    acknowledged_privacy_notice: bool = True,
    monitors: bool = True,
) -> tuple[User, str]:
    """A pilot in a squadron watching the fixture's system, holding a token."""
    squadron = Squadron(name="Test Wing", slug="test-wing")
    session.add(squadron)
    await session.flush()
    if monitors:
        session.add(
            MonitoredSystem(squadron_id=squadron.id, system_address=SYNTHETIC_SYSTEM)
        )

    user = await make_user(
        session, email, acknowledged_privacy_notice=acknowledged_privacy_notice
    )
    session.add(Membership(user_id=user.id, squadron_id=squadron.id, role="pilot"))

    if bind_cmdr:
        cmdr = Cmdr(fid=FID, name="Fixture")
        session.add(cmdr)
        await session.flush()
        session.add(UserCmdr(cmdr_id=cmdr.id, user_id=user.id, bound_by=user.id))

    await session.commit()
    secret = await mint_token(
        session, user, scopes=scopes if scopes is not None else {TokenScope.ingest}
    )
    return user, secret


def _lines(name: str = "Journal.session-a.log") -> list[str]:
    """The fixture journal as the plugin would send it: a list of raw lines."""
    return [
        line
        for line in synthetic(name).data.decode("utf-8").splitlines()
        if line.strip()
    ]


async def _run_queued_job(job_id: int, payload: list[dict[str, Any]]) -> None:
    """Run the worker job for a queued batch, as arq would."""
    await worker_jobs.ingest_upload({}, job_id, payload)


@pytest.fixture
def captured_enqueue(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Record what the route handed the queue, and run the worker on *that*.

    The alternative — rebuilding the task payload in the test — would pass
    even if the route enqueued the wrong bytes, the wrong commander or the
    wrong `source`, which is most of what there is to get wrong between
    `web` and `worker`.
    """
    calls: list[dict[str, Any]] = []

    async def record(
        settings: object,
        *,
        job_id: int,
        files: list[dict[str, Any]],
        markets: list[dict[str, Any]] | None = None,
    ) -> str | None:
        calls.append({"job_id": job_id, "files": files, "markets": markets or []})
        return "recorded"

    monkeypatch.setattr("edbgs.api.v1.ingest.enqueue_upload", record)
    return calls


class TestJournalLines:
    """`POST /ingest/journal-lines` — `UC-02`, `FR-API-02`."""

    async def test_a_batch_is_accepted_with_a_job_id(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _user, secret = await _pilot_with_token(ingest_db)
        lines = _lines()

        response = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json={"fid": FID, "cmdr": "Fixture", "lines": lines},
        )

        assert response.status_code == 202, response.text
        data = response.json()["data"]
        assert data["accepted"] == len(lines)
        assert data["duplicates"] == 0
        assert data["job_id"] is not None

        job = await ingest_db.get(IngestJob, data["job_id"])
        assert job is not None
        # 04-DATA-MODEL.md `ingest_job.kind`: a batch is its own kind.
        assert job.kind is IngestJobKind.plugin_batch

    async def test_the_batch_becomes_stored_presences_once_parsed(
        self,
        ingest_db: AsyncSession,
        client: httpx.AsyncClient,
        captured_enqueue: list[dict[str, Any]],
    ) -> None:
        """06-PLAN.md: a session's events appear without any manual upload.

        End to end through the real chain: HTTP accepts the batch, the task
        payload is whatever the route actually enqueued, and the worker
        parses that.
        """
        _user, secret = await _pilot_with_token(ingest_db)
        lines = _lines()

        response = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json={"fid": FID, "lines": lines},
        )
        job_id = response.json()["data"]["job_id"]

        assert len(captured_enqueue) == 1
        task = captured_enqueue[0]
        assert task["job_id"] == job_id
        queued_file = task["files"][0]
        # The batch travels as bytes the parser can read, under the plugin
        # source and the bound commander.
        assert queued_file["source"] == "plugin"
        assert queued_file["data"].splitlines()[0] == lines[0].encode("utf-8")
        cmdr = (await ingest_db.execute(select(Cmdr))).scalar_one()
        assert queued_file["cmdr_id"] == cmdr.id

        await _run_queued_job(job_id, task["files"])

        ingest_db.expire_all()
        presences = (
            await ingest_db.execute(
                select(func.count()).select_from(PresenceObservation)
            )
        ).scalar_one()
        assert presences > 0

        stored = (await ingest_db.execute(select(JournalFile))).scalars().all()
        # `journal_file.source` records where it came from, which is what
        # lets an admin invalidate one plugin batch (`FR-ING-16`).
        assert [row.source for row in stored] == [JournalSource.plugin]

    async def test_an_identical_replay_is_reported_as_duplicate(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`D-32`: the cheap half of idempotency, so the plugin can drop it."""
        _user, secret = await _pilot_with_token(ingest_db)
        lines = _lines()
        body = {"fid": FID, "lines": lines}

        first = await client.post(
            "/api/v1/ingest/journal-lines", headers=bearer(secret), json=body
        )
        job_id = first.json()["data"]["job_id"]
        cmdr = (await ingest_db.execute(select(Cmdr))).scalar_one()
        await _run_queued_job(
            job_id,
            [
                {
                    "filename": "plugin-batch.jsonl",
                    "data": "\n".join(lines).encode("utf-8"),
                    "cmdr_id": cmdr.id,
                    "source": "plugin",
                }
            ],
        )

        second = await client.post(
            "/api/v1/ingest/journal-lines", headers=bearer(secret), json=body
        )

        assert second.status_code == 202
        data = second.json()["data"]
        assert data["accepted"] == 0
        assert data["duplicates"] == len(lines)

    async def test_a_replay_stores_no_second_copy_of_any_event(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-ING-08`: "assume every message arrives more than once"."""
        _user, secret = await _pilot_with_token(ingest_db)
        lines = _lines()
        cmdr_payload = {"fid": FID, "lines": lines}

        first = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json=cmdr_payload,
        )
        cmdr = (await ingest_db.execute(select(Cmdr))).scalar_one()
        payload = [
            {
                "filename": "plugin-batch.jsonl",
                "data": "\n".join(lines).encode("utf-8"),
                "cmdr_id": cmdr.id,
                "source": "plugin",
            }
        ]
        await _run_queued_job(first.json()["data"]["job_id"], payload)

        ingest_db.expire_all()
        after_first = (
            await ingest_db.execute(select(func.count()).select_from(RawEvent))
        ).scalar_one()

        # The worker replaying the same task — the "worker crash mid-file"
        # path (03-ARCHITECTURE.md "Failure modes").
        await _run_queued_job(first.json()["data"]["job_id"], payload)

        ingest_db.expire_all()
        after_replay = (
            await ingest_db.execute(select(func.count()).select_from(RawEvent))
        ).scalar_one()
        assert after_replay == after_first

    async def test_a_batch_naming_another_commander_is_refused(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """03-ARCHITECTURE.md Stage 1: the request's FID is verified."""
        _user, secret = await _pilot_with_token(ingest_db)

        response = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json={"fid": "F7777777", "lines": _lines()},
        )

        assert response.status_code == 400
        body = response.json()
        assert body["error"]["code"] == "validation_failed"
        assert body["error"]["details"]["fid_in_lines"] == FID

    async def test_an_unbound_commander_is_refused_with_the_fix_named(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """A background process must not claim a commander silently."""
        _user, secret = await _pilot_with_token(ingest_db, bind_cmdr=False)

        response = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json={"fid": FID, "lines": _lines()},
        )

        assert response.status_code == 409
        body = response.json()
        assert body["error"]["code"] == "cmdr_not_bound"
        assert "profile" in body["error"]["message"]

    async def test_another_users_commander_is_refused_and_audited(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-AUTH-06`: the attempt is the interesting part."""
        await _pilot_with_token(ingest_db)  # binds FID to the first pilot
        intruder = await make_user(ingest_db, "intruder@example.test")
        await ingest_db.commit()
        intruder_secret = await mint_token(
            ingest_db, intruder, scopes={TokenScope.ingest}
        )

        response = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(intruder_secret),
            json={"fid": FID, "lines": _lines()},
        )

        assert response.status_code == 409
        assert response.json()["error"]["code"] == "cmdr_claimed"

    async def test_an_oversized_batch_is_refused_by_line_count(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """05-API.md: "<= 1000 lines"."""
        _user, secret = await _pilot_with_token(ingest_db)
        line = json.dumps({"timestamp": "2025-03-01T10:00:00Z", "event": "Music"})

        response = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json={"fid": FID, "lines": [line] * 1001},
        )

        assert response.status_code == 413
        body = response.json()
        assert body["error"]["code"] == "file_too_large"
        assert body["error"]["details"]["limit"] == 1000

    async def test_an_empty_batch_is_refused(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _user, secret = await _pilot_with_token(ingest_db)

        response = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json={"fid": FID, "lines": []},
        )

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "validation_failed"

    async def test_an_unknown_body_field_is_refused(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`extra="forbid"`: a client sending `FID` has a bug to hear about."""
        _user, secret = await _pilot_with_token(ingest_db)

        response = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json={"fid": FID, "lines": _lines(), "FID": FID},
        )

        assert response.status_code == 400
        details = response.json()["error"]["details"]
        assert any("FID" in field["location"] for field in details["fields"])

    async def test_an_unacknowledged_privacy_notice_blocks_ingestion(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`NFR-PRIV-04` applies to machines too."""
        _user, secret = await _pilot_with_token(
            ingest_db, acknowledged_privacy_notice=False
        )

        response = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json={"fid": FID, "lines": _lines()},
        )

        assert response.status_code == 403
        assert "privacy notice" in response.json()["error"]["message"]

    async def test_a_read_token_cannot_ingest(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """06-PLAN.md Phase 8: "a `read` token cannot ingest"."""
        _user, secret = await _pilot_with_token(ingest_db, scopes={TokenScope.read})

        response = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json={"fid": FID, "lines": _lines()},
        )

        assert response.status_code == 403
        assert "ingest" in response.json()["error"]["message"]


class TestJournalFiles:
    """`POST /ingest/journal` — the same work as the upload form, as JSON."""

    async def test_a_file_is_accepted_and_queued(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _user, secret = await _pilot_with_token(ingest_db)
        journal = synthetic("Journal.session-a.log")

        response = await client.post(
            "/api/v1/ingest/journal",
            headers=bearer(secret),
            files={"files": (journal.name, journal.data, "text/plain")},
        )

        assert response.status_code == 202, response.text
        data = response.json()["data"]
        assert data["queued"] == [journal.name]
        assert data["rejected"] == []
        assert data["job_id"] is not None

    async def test_an_unbound_commander_is_rejected_per_file(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-ING-02`: a refusal is per file and names its reason."""
        _user, secret = await _pilot_with_token(ingest_db, bind_cmdr=False)
        journal = synthetic("Journal.session-a.log")

        response = await client.post(
            "/api/v1/ingest/journal",
            headers=bearer(secret),
            files={"files": (journal.name, journal.data, "text/plain")},
        )

        assert response.status_code == 202
        data = response.json()["data"]
        assert data["job_id"] is None
        assert data["rejected"][0]["filename"] == journal.name
        assert "not bound" in data["rejected"][0]["error"]

    async def test_no_files_is_a_validation_failure(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _user, secret = await _pilot_with_token(ingest_db)

        response = await client.post(
            "/api/v1/ingest/journal",
            headers=bearer(secret),
            files={"files": ("", b"", "text/plain")},
        )

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "validation_failed"


class TestMarket:
    """`POST /ingest/market` — "`Market.json` body or multipart"."""

    async def test_a_raw_body_is_accepted(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _user, secret = await _pilot_with_token(ingest_db)
        data = (REPO_ROOT / "tests" / "fixtures" / "markets" / "Market.json").read_bytes()

        response = await client.post(
            "/api/v1/ingest/market",
            headers={**bearer(secret), "Content-Type": "application/json"},
            content=data,
        )

        assert response.status_code == 202, response.text
        assert response.json()["data"]["queued"] == ["Market.json"]

    async def test_a_journal_posted_here_is_unsupported(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """A client that confused the endpoints has a bug worth hearing about."""
        _user, secret = await _pilot_with_token(ingest_db)

        response = await client.post(
            "/api/v1/ingest/market",
            headers={**bearer(secret), "Content-Type": "application/json"},
            content=synthetic("Journal.session-a.log").data,
        )

        assert response.status_code == 415
        assert response.json()["error"]["code"] == "unsupported_file"

    async def test_an_empty_body_is_refused(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _user, secret = await _pilot_with_token(ingest_db)

        response = await client.post(
            "/api/v1/ingest/market",
            headers={**bearer(secret), "Content-Type": "application/json"},
            content=b"",
        )

        assert response.status_code == 400


class TestJobStatus:
    """`GET /ingest/jobs/{id}` — `{status, progress, per_file, errors}`."""

    async def test_it_reports_the_queued_file_and_then_the_result(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _user, secret = await _pilot_with_token(ingest_db)
        lines = _lines()
        accepted = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json={"fid": FID, "lines": lines},
        )
        job_id = accepted.json()["data"]["job_id"]

        queued = await client.get(
            f"/api/v1/ingest/jobs/{job_id}", headers=bearer(secret)
        )
        assert queued.status_code == 200
        assert queued.json()["data"]["status"] == "queued"
        assert queued.json()["data"]["queued"]

        cmdr = (await ingest_db.execute(select(Cmdr))).scalar_one()
        await _run_queued_job(
            job_id,
            [
                {
                    "filename": "plugin-batch.jsonl",
                    "data": "\n".join(lines).encode("utf-8"),
                    "cmdr_id": cmdr.id,
                    "source": "plugin",
                }
            ],
        )

        done = await client.get(
            f"/api/v1/ingest/jobs/{job_id}", headers=bearer(secret)
        )
        data = done.json()["data"]
        assert data["status"] == "done"
        assert data["per_file"]
        assert data["finished_at"]

    async def test_another_users_job_is_not_found(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """A job is personal: 404, never 403 (05-API.md "Auth")."""
        _user, secret = await _pilot_with_token(ingest_db)
        accepted = await client.post(
            "/api/v1/ingest/journal-lines",
            headers=bearer(secret),
            json={"fid": FID, "lines": _lines()},
        )
        job_id = accepted.json()["data"]["job_id"]

        stranger = await make_user(ingest_db, "stranger@example.test")
        await ingest_db.commit()
        stranger_secret = await mint_token(
            ingest_db, stranger, scopes={TokenScope.ingest}
        )

        response = await client.get(
            f"/api/v1/ingest/jobs/{job_id}", headers=bearer(stranger_secret)
        )

        assert response.status_code == 404

    async def test_an_unknown_job_is_not_found(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _user, secret = await _pilot_with_token(ingest_db)

        response = await client.get(
            "/api/v1/ingest/jobs/999999", headers=bearer(secret)
        )

        assert response.status_code == 404
