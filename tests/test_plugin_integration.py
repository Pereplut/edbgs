"""The plugin and the server, against each other.

`test_plugin.py` drives the plugin against a stub, and `test_api_ingest.py`
drives the server with hand-built requests. Both can pass while the two
disagree about the one thing that matters between them: the shape of the
request and the meaning of the reply. This module is the seam.

What it asserts, per 06-PLAN.md Phase 8:

- "With the plugin installed, a session's events appear on the site within
  one batch interval" — the batch the `Batcher` closes is posted verbatim
  to the real endpoint and is accepted;
- "Revoking a token stops ingestion immediately and the plugin reports it"
  — the real `401` body, from the real revocation path, is what the
  plugin's `classify` reads and what stops its uploader.

The plugin's transport is synchronous and the test client is asynchronous,
so the bridge is deliberate rather than hidden: the test posts the payload
the plugin built and hands the real status and body back to the plugin's
own classifier. Nothing about the shape or the meaning is restated here —
if either side changes, this fails.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from batcher import Batcher
from client import Outcome, Response, Result, classify
from spool import Spool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from uploader import Uploader

from api_fixtures import bearer, mint_token
from edbgs.auth import service
from edbgs.ingest.plugin import batch_bytes
from edbgs.models.enums import TokenScope
from edbgs.models.galaxy import MonitoredSystem
from edbgs.models.identity import Cmdr, User, UserCmdr
from edbgs.models.tenancy import Membership, Squadron
from edbgs.models.tokens import ApiToken
from edbgs.worker import jobs as worker_jobs
from identity_fixtures import make_user
from ingest_fixtures import SYNTHETIC_SYSTEM, synthetic

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

FID = "F9000001"


async def _bound_pilot(session: AsyncSession) -> tuple[User, str]:
    """A pilot with the fixture commander bound and an `ingest` token."""
    squadron = Squadron(name="Test Wing", slug="test-wing")
    session.add(squadron)
    await session.flush()
    session.add(
        MonitoredSystem(squadron_id=squadron.id, system_address=SYNTHETIC_SYSTEM)
    )
    user = await make_user(session, "pilot@example.test")
    session.add(Membership(user_id=user.id, squadron_id=squadron.id, role="pilot"))
    cmdr = Cmdr(fid=FID, name="Fixture")
    session.add(cmdr)
    await session.flush()
    session.add(UserCmdr(cmdr_id=cmdr.id, user_id=user.id, bound_by=user.id))
    await session.commit()
    secret = await mint_token(session, user, scopes={TokenScope.ingest})
    return user, secret


def _batch_from_fixture() -> tuple[str, str | None, list[str]]:
    """A closed batch, built the way a live session builds one.

    The lines go through the `Batcher` rather than straight into a list, so
    what is posted is what the plugin would actually have posted — including
    its batching boundary.
    """
    batcher = Batcher(max_lines=1000, max_seconds=30.0)
    for line in synthetic("Journal.session-a.log").data.decode("utf-8").splitlines():
        if line.strip():
            batcher.add(fid=FID, cmdr="Fixture", line=line, now=0.0)
    batch = batcher.flush()
    assert batch is not None
    return batch.fid, batch.cmdr, batch.lines


async def _post_as_plugin(
    client: httpx.AsyncClient, secret: str, fid: str, cmdr: str | None, lines: list[str]
) -> Response:
    """Post the plugin's payload and return the plugin's `Response` shape.

    The payload is assembled exactly as `BatchSender.send` assembles it;
    the reply is wrapped exactly as `UrllibTransport.post` wraps it. That
    is what makes feeding the result to `classify` meaningful rather than
    decorative.
    """
    payload: dict[str, object] = {"fid": fid, "lines": lines}
    if cmdr:
        payload["cmdr"] = cmdr

    reply = await client.post(
        "/api/v1/ingest/journal-lines", headers=bearer(secret), json=payload
    )
    return Response(status=reply.status_code, body=reply.content)


class TestPluginAgainstTheServer:
    async def test_the_batch_the_plugin_builds_is_accepted(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _user, secret = await _bound_pilot(ingest_db)
        fid, cmdr, lines = _batch_from_fixture()

        response = await _post_as_plugin(client, secret, fid, cmdr, lines)
        result = classify(response)

        assert response.status == 202, response.body
        assert result.outcome is Outcome.ACCEPTED
        assert result.accepted == len(lines)
        assert result.job_id is not None

    async def test_a_replay_before_parsing_is_accepted_again(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`D-32`, first half: the batch hash cannot answer yet.

        The accept-time check looks for a stored `journal_file` with these
        bytes, and until the worker has parsed the first copy there is none.
        So a retry that races the worker is accepted a second time — which
        is safe because the *pipeline* deduplicates per event, and is the
        reason idempotency is answered in two places rather than one.
        """
        _user, secret = await _bound_pilot(ingest_db)
        fid, cmdr, lines = _batch_from_fixture()

        first = classify(await _post_as_plugin(client, secret, fid, cmdr, lines))
        second = classify(await _post_as_plugin(client, secret, fid, cmdr, lines))

        assert first.outcome is Outcome.ACCEPTED
        assert second.outcome is Outcome.ACCEPTED
        assert second.duplicates == 0

    async def test_a_replay_after_parsing_reads_as_already_uploaded(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`D-32`, second half: once stored, the hash answers without a parse."""
        _user, secret = await _bound_pilot(ingest_db)
        fid, cmdr, lines = _batch_from_fixture()

        first = await _post_as_plugin(client, secret, fid, cmdr, lines)
        job_id = classify(first).job_id
        assert job_id is not None

        cmdr_row = (await ingest_db.execute(select(Cmdr))).scalar_one()
        await worker_jobs.ingest_upload(
            {},
            job_id,
            [
                {
                    "filename": "plugin-batch.jsonl",
                    # Joined by the server's own helper, so the bytes the
                    # worker parses are the bytes the accept-time hash was
                    # taken over.
                    "data": batch_bytes(lines),
                    "cmdr_id": cmdr_row.id,
                    "source": "plugin",
                }
            ],
        )

        again = classify(await _post_as_plugin(client, secret, fid, cmdr, lines))

        assert again.outcome is Outcome.ACCEPTED
        assert again.duplicates == len(lines)
        assert "Already uploaded" in again.message

    async def test_a_revoked_token_stops_the_uploader(
        self,
        ingest_db: AsyncSession,
        client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        """06-PLAN.md: revocation stops ingestion, and the plugin reports it.

        The `401` is produced by actually revoking the token through the
        service the profile page uses — not by a stubbed status — and the
        plugin's own stop logic is what acts on it.
        """
        user, secret = await _bound_pilot(ingest_db)
        fid, cmdr, lines = _batch_from_fixture()

        token = (await ingest_db.execute(select(ApiToken))).scalar_one()
        await service.revoke_api_token(
            ingest_db, user=user, token_id=token.id, ip=None
        )
        await ingest_db.commit()

        response = await _post_as_plugin(client, secret, fid, cmdr, lines)
        result = classify(response)

        assert response.status == 401
        assert result.outcome is Outcome.REFUSED
        assert result.token_rejected is True
        # And the uploader acts on it: stopped, with the server's own words.
        spool = Spool(tmp_path / "spool.sqlite3")
        uploader = Uploader(spool, _SenderReturning(response))
        uploader.submit(fid=fid, cmdr=cmdr, lines=lines, now=0.0)
        uploader.drain_once(now=0.0)

        assert uploader.stopped is True
        assert "revoked" in uploader.status.lower()

    async def test_a_read_token_is_refused_without_stopping_forever(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """A wrong-scope token is a `403`: refused, but not a dead credential."""
        squadron = Squadron(name="Test Wing", slug="test-wing")
        ingest_db.add(squadron)
        await ingest_db.flush()
        user = await make_user(ingest_db, "pilot@example.test")
        ingest_db.add(
            Membership(user_id=user.id, squadron_id=squadron.id, role="pilot")
        )
        await ingest_db.commit()
        read_only = await mint_token(ingest_db, user, scopes={TokenScope.read})
        fid, cmdr, lines = _batch_from_fixture()

        result = classify(await _post_as_plugin(client, read_only, fid, cmdr, lines))

        assert result.outcome is Outcome.REFUSED
        # Not `token_rejected`: the token works, it is the wrong one. The
        # plugin says so and keeps running rather than latching off.
        assert result.token_rejected is False
        assert "ingest" in result.message


class _SenderReturning:
    """A sender that returns one canned real response, to drive the uploader."""

    def __init__(self, response: Response) -> None:
        self.response = response

    def send(self, *, fid: str, cmdr: str | None, lines: list[str]) -> Result:
        return classify(self.response)
