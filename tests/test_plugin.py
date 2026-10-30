"""The EDMC plugin's policy: batching, spooling, retrying, stopping.

Covers the two Phase 8 criteria that belong to the client rather than the
server:

- "Killing the server mid-session loses nothing: the plugin spools and
  replays."
- "Revoking a token stops ingestion immediately **and the plugin reports
  it**." The server half (the `401` itself) is in `test_api_auth.py`; what
  is asserted here is that the plugin acts on it — stops, says why, and
  resumes when a new token is pasted.

No EDMC, no network and no sleeping: the transport is a stub, the clock is
an argument, and the sender loop is a method the test calls. The modules
under test import nothing but the standard library, which is what makes
that possible (`plugin/README.md`).

Unmarked, so this runs in the fast tier with no Postgres: the plugin has no
database of ours. Its own SQLite spool goes in `tmp_path`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from batcher import SERVER_MAX_LINES, Batcher
from client import (
    BACKOFF_CAP_SECONDS,
    BatchSender,
    Outcome,
    Response,
    backoff_delay,
    classify,
    endpoint,
)
from settings import PluginSettings, problems
from spool import MAX_SPOOLED_BATCHES, Spool
from uploader import Uploader

LINE = json.dumps({"timestamp": "2025-03-01T10:00:00Z", "event": "FSDJump"})
FID = "F9000001"


class StubTransport:
    """A transport that answers from a script and records what it was sent."""

    def __init__(self, *responses: Response) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def post(
        self, url: str, *, token: str, payload: dict[str, Any], timeout: float
    ) -> Response:
        self.calls.append(
            {"url": url, "token": token, "payload": payload, "timeout": timeout}
        )
        if not self.responses:
            return accepted_response(len(payload["lines"]))
        return self.responses.pop(0)


def accepted_response(accepted: int, *, job_id: int = 7) -> Response:
    """What `/ingest/journal-lines` answers for a fresh batch."""
    return Response(
        status=202,
        body=json.dumps(
            {
                "data": {"job_id": job_id, "accepted": accepted, "duplicates": 0},
                "meta": {"squadron": None, "generated_at": "2026-10-30T00:00:00Z"},
            }
        ).encode("utf-8"),
    )


def duplicate_response(duplicates: int, *, job_id: int = 7) -> Response:
    return Response(
        status=202,
        body=json.dumps(
            {"data": {"job_id": job_id, "accepted": 0, "duplicates": duplicates}}
        ).encode("utf-8"),
    )


def error_response(status: int, code: str, message: str) -> Response:
    """05-API.md's envelope, which is what the plugin reads its message from."""
    return Response(
        status=status,
        body=json.dumps(
            {"error": {"code": code, "message": message, "details": None}}
        ).encode("utf-8"),
    )


def make_uploader(tmp_path: Path, *responses: Response) -> tuple[Uploader, StubTransport]:
    transport = StubTransport(*responses)
    spool = Spool(tmp_path / "spool.sqlite3")
    sender = BatchSender(
        base_url="https://sich.example", token="tok", transport=transport
    )
    return Uploader(spool, sender), transport


class TestBatcher:
    """`UC-02` step 1: "batching new lines (default: 30 s or 200 lines)"."""

    def test_a_full_batch_closes_itself(self) -> None:
        batcher = Batcher(max_lines=3)

        assert batcher.add(fid=FID, cmdr="A", line=LINE, now=0.0) is None
        assert batcher.add(fid=FID, cmdr="A", line=LINE, now=1.0) is None
        batch = batcher.add(fid=FID, cmdr="A", line=LINE, now=2.0)

        assert batch is not None
        assert batch.line_count == 3
        assert batch.fid == FID
        assert batcher.pending == 0

    def test_a_batch_is_due_after_the_interval(self) -> None:
        batcher = Batcher(max_lines=200, max_seconds=30.0)
        batcher.add(fid=FID, cmdr="A", line=LINE, now=100.0)

        assert batcher.due(129.0) is False
        assert batcher.due(130.0) is True

    def test_the_interval_runs_from_the_first_line_not_the_last(self) -> None:
        """A pilot who docks and goes quiet still gets their events uploaded."""
        batcher = Batcher(max_seconds=30.0)
        batcher.add(fid=FID, cmdr="A", line=LINE, now=0.0)
        batcher.add(fid=FID, cmdr="A", line=LINE, now=25.0)

        assert batcher.due(31.0) is True

    def test_an_empty_batcher_is_never_due(self) -> None:
        assert Batcher().due(10_000.0) is False
        assert Batcher().flush() is None

    def test_a_commander_change_closes_the_batch_first(self) -> None:
        """A batch carries one `fid`; mixing two would misattribute actions."""
        batcher = Batcher(max_lines=100)
        batcher.add(fid=FID, cmdr="A", line=LINE, now=0.0)

        closed = batcher.add(fid="F7777777", cmdr="B", line=LINE, now=1.0)

        assert closed is not None
        assert closed.fid == FID
        assert closed.line_count == 1
        # The new line opened the next batch rather than being lost.
        assert batcher.pending == 1
        rest = batcher.flush()
        assert rest is not None
        assert rest.fid == "F7777777"

    def test_the_batch_size_is_clamped_to_the_servers_limit(self) -> None:
        """A misconfigured client must not build a request the server 413s."""
        assert Batcher(max_lines=10_000).max_lines == SERVER_MAX_LINES
        assert Batcher(max_lines=0).max_lines == 1


class TestSpool:
    """`UC-02` 2a: the durable queue."""

    def test_a_batch_survives_being_reopened(self, tmp_path: Path) -> None:
        """The case that actually loses data is EDMC dying, not the server."""
        path = tmp_path / "spool.sqlite3"
        spool = Spool(path)
        spool.add(fid=FID, cmdr="A", lines=[LINE, LINE], now=1.0)
        spool.close()

        reopened = Spool(path)
        batch = reopened.next_batch()

        assert batch is not None
        assert batch.fid == FID
        assert batch.lines == [LINE, LINE]
        assert reopened.pending() == 1

    def test_it_is_a_fifo(self, tmp_path: Path) -> None:
        spool = Spool(tmp_path / "spool.sqlite3")
        spool.add(fid=FID, cmdr="A", lines=["first"], now=1.0)
        spool.add(fid=FID, cmdr="A", lines=["second"], now=2.0)

        first = spool.next_batch()
        assert first is not None and first.lines == ["first"]
        spool.acknowledge(first.id)
        second = spool.next_batch()
        assert second is not None and second.lines == ["second"]

    def test_acknowledging_empties_it(self, tmp_path: Path) -> None:
        spool = Spool(tmp_path / "spool.sqlite3")
        batch_id = spool.add(fid=FID, cmdr="A", lines=[LINE], now=1.0)

        spool.acknowledge(batch_id)

        assert spool.pending() == 0
        assert spool.next_batch() is None

    def test_a_failure_is_counted_against_the_batch(self, tmp_path: Path) -> None:
        spool = Spool(tmp_path / "spool.sqlite3")
        batch_id = spool.add(fid=FID, cmdr="A", lines=[LINE], now=1.0)

        spool.record_failure(batch_id, "unreachable")
        spool.record_failure(batch_id, "unreachable")

        batch = spool.next_batch()
        assert batch is not None
        # Which is what makes the backoff grow rather than retry at a fixed
        # rate forever.
        assert batch.attempts == 2

    def test_it_drops_the_oldest_rather_than_growing_without_limit(
        self, tmp_path: Path
    ) -> None:
        """A long outage must not fill the disk."""
        spool = Spool(tmp_path / "spool.sqlite3")
        for index in range(MAX_SPOOLED_BATCHES + 5):
            spool.add(fid=FID, cmdr="A", lines=[str(index)], now=float(index))

        assert spool.pending() == MAX_SPOOLED_BATCHES
        oldest = spool.next_batch()
        assert oldest is not None
        # The first five are gone; the newest state of the galaxy is kept.
        assert oldest.lines == ["5"]

    def test_it_counts_lines_for_the_status_line(self, tmp_path: Path) -> None:
        spool = Spool(tmp_path / "spool.sqlite3")
        spool.add(fid=FID, cmdr="A", lines=[LINE, LINE], now=1.0)
        spool.add(fid=FID, cmdr="A", lines=[LINE], now=2.0)

        assert spool.pending_lines() == 3


class TestClassify:
    """The three outcomes, one per kind of answer."""

    def test_a_202_is_accepted(self) -> None:
        result = classify(accepted_response(12))

        assert result.outcome is Outcome.ACCEPTED
        assert result.accepted == 12
        assert result.job_id == 7
        assert "12" in result.message

    def test_a_duplicate_is_also_accepted(self) -> None:
        """`D-32`: the server has the bytes, so retrying would be a loop."""
        result = classify(duplicate_response(200))

        assert result.outcome is Outcome.ACCEPTED
        assert result.duplicates == 200
        assert "Already uploaded" in result.message

    def test_a_202_with_an_unreadable_body_is_still_accepted(self) -> None:
        """Discarding an acknowledgement would resend work the server has."""
        result = classify(Response(status=202, body=b"not json"))

        assert result.outcome is Outcome.ACCEPTED

    def test_a_transport_failure_is_a_retry(self) -> None:
        result = classify(Response(status=None, error="connection refused"))

        assert result.outcome is Outcome.RETRY
        assert "connection refused" in result.message

    @pytest.mark.parametrize("status", [500, 502, 503, 504, 429])
    def test_a_server_side_failure_is_a_retry(self, status: int) -> None:
        result = classify(error_response(status, "internal", "Something broke."))

        assert result.outcome is Outcome.RETRY

    def test_a_401_is_refused_and_flags_the_token(self) -> None:
        """`UC-02` 3a: stop retrying, and say what to do about it."""
        result = classify(
            error_response(401, "unauthenticated", "This API token is not valid.")
        )

        assert result.outcome is Outcome.REFUSED
        assert result.token_rejected is True
        # The server's own words, not "HTTP 401".
        assert result.message == "This API token is not valid."

    @pytest.mark.parametrize(
        ("status", "code"),
        [
            (400, "validation_failed"),
            (403, "forbidden"),
            (409, "cmdr_not_bound"),
            (413, "file_too_large"),
        ],
    )
    def test_a_client_side_refusal_is_not_retried(
        self, status: int, code: str
    ) -> None:
        result = classify(error_response(status, code, "No."))

        assert result.outcome is Outcome.REFUSED
        assert result.token_rejected is False


class TestBackoff:
    def test_it_grows_and_is_capped(self) -> None:
        early = backoff_delay(0, jitter=0.0)
        later = backoff_delay(3, jitter=0.0)

        assert early == pytest.approx(5.0)
        assert later == pytest.approx(40.0)
        assert backoff_delay(50, jitter=0.0) == pytest.approx(BACKOFF_CAP_SECONDS)

    def test_it_is_jittered(self) -> None:
        """Every copy of the plugin wakes to the same clock."""
        delays = {backoff_delay(4) for _ in range(20)}

        assert len(delays) > 1
        assert all(1.0 <= delay <= BACKOFF_CAP_SECONDS * 1.3 for delay in delays)

    def test_it_never_returns_zero(self) -> None:
        assert all(backoff_delay(attempt) >= 1.0 for attempt in range(6))


class TestEndpoint:
    @pytest.mark.parametrize(
        "base",
        [
            "https://sich.example",
            "https://sich.example/",
            "https://sich.example/api/v1",
            "  https://sich.example  ",
        ],
    )
    def test_both_roots_a_pilot_might_paste_resolve(self, base: str) -> None:
        assert endpoint(base) == "https://sich.example/api/v1/ingest/journal-lines"


class TestUploader:
    """The retry policy over the spool."""

    def test_a_batch_is_sent_and_dropped(self, tmp_path: Path) -> None:
        uploader, transport = make_uploader(tmp_path, accepted_response(1))
        uploader.submit(fid=FID, cmdr="A", lines=[LINE], now=0.0)

        step = uploader.drain_once(now=0.0)

        assert step.sent is True
        assert step.result is not None and step.result.outcome is Outcome.ACCEPTED
        assert uploader.spool.pending() == 0
        assert transport.calls[0]["payload"] == {
            "fid": FID,
            "lines": [LINE],
            "cmdr": "A",
        }
        assert transport.calls[0]["token"] == "tok"

    def test_a_batch_is_spooled_before_it_is_sent(self, tmp_path: Path) -> None:
        """Spooled on submit, not on failure: a crash between the two loses it."""
        uploader, _transport = make_uploader(tmp_path)

        uploader.submit(fid=FID, cmdr="A", lines=[LINE], now=0.0)

        assert uploader.spool.pending() == 1

    def test_an_unreachable_server_keeps_the_batch_and_backs_off(
        self, tmp_path: Path
    ) -> None:
        """06-PLAN.md: "killing the server mid-session loses nothing"."""
        uploader, transport = make_uploader(
            tmp_path, Response(status=None, error="connection refused")
        )
        uploader.submit(fid=FID, cmdr="A", lines=[LINE], now=0.0)

        first = uploader.drain_once(now=0.0)

        assert first.sent is True
        assert uploader.spool.pending() == 1
        assert first.waiting_for > 0
        assert "Retrying in" in uploader.status

        # Still inside the backoff window: nothing is sent.
        held = uploader.drain_once(now=0.5)
        assert held.sent is False
        assert len(transport.calls) == 1

    def test_it_replays_the_spool_when_the_server_returns(
        self, tmp_path: Path
    ) -> None:
        uploader, transport = make_uploader(
            tmp_path,
            Response(status=None, error="connection refused"),
            accepted_response(2),
        )
        uploader.submit(fid=FID, cmdr="A", lines=[LINE, LINE], now=0.0)

        failed = uploader.drain_once(now=0.0)
        assert uploader.spool.pending() == 1

        # Past the backoff window.
        replayed = uploader.drain_once(now=failed.waiting_for + 1.0)

        assert replayed.sent is True
        assert uploader.spool.pending() == 0
        assert len(transport.calls) == 2
        # The same bytes, which is what makes the server's dedup work.
        assert transport.calls[0]["payload"] == transport.calls[1]["payload"]

    def test_a_replayed_batch_recognised_as_duplicate_is_dropped(
        self, tmp_path: Path
    ) -> None:
        """The acknowledgement the plugin lost the first time (`D-32`)."""
        uploader, _transport = make_uploader(tmp_path, duplicate_response(2))
        uploader.submit(fid=FID, cmdr="A", lines=[LINE, LINE], now=0.0)

        uploader.drain_once(now=0.0)

        assert uploader.spool.pending() == 0
        assert "Already uploaded" in uploader.status

    def test_a_revoked_token_stops_the_plugin_and_reports_it(
        self, tmp_path: Path
    ) -> None:
        """06-PLAN.md: "revoking a token … the plugin reports it"."""
        uploader, transport = make_uploader(
            tmp_path,
            error_response(
                401, "unauthenticated", "This API token is not valid. It may have been revoked."
            ),
        )
        uploader.submit(fid=FID, cmdr="A", lines=[LINE], now=0.0)

        uploader.drain_once(now=0.0)

        assert uploader.stopped is True
        assert "revoked" in uploader.status
        # And nothing else is attempted while it is stopped.
        uploader.submit(fid=FID, cmdr="A", lines=[LINE], now=1.0)
        held = uploader.drain_once(now=100.0)
        assert held.sent is False
        assert len(transport.calls) == 1

    def test_a_new_token_resumes_and_replays(self, tmp_path: Path) -> None:
        """Pasting a working token is the fix, and the backlog goes out."""
        uploader, transport = make_uploader(
            tmp_path,
            error_response(401, "unauthenticated", "Revoked."),
            accepted_response(1),
        )
        uploader.submit(fid=FID, cmdr="A", lines=[LINE], now=0.0)
        uploader.drain_once(now=0.0)
        assert uploader.stopped is True

        uploader.submit(fid=FID, cmdr="A", lines=[LINE], now=1.0)
        uploader.sender = BatchSender(
            base_url="https://sich.example", token="new", transport=transport
        )
        uploader.resume()
        step = uploader.drain_once(now=2.0)

        assert uploader.stopped is False
        assert step.sent is True
        assert transport.calls[-1]["token"] == "new"

    def test_a_permanently_refused_batch_does_not_block_the_queue(
        self, tmp_path: Path
    ) -> None:
        """A FIFO where one bad batch is retried forever stops every good one."""
        uploader, _transport = make_uploader(
            tmp_path,
            error_response(400, "validation_failed", "Not a batch."),
            accepted_response(1),
        )
        uploader.submit(fid=FID, cmdr="A", lines=["bad"], now=0.0)
        uploader.submit(fid=FID, cmdr="A", lines=[LINE], now=0.0)

        uploader.drain_once(now=0.0)
        second = uploader.drain_once(now=0.0)

        assert uploader.spool.pending() == 0
        assert second.result is not None
        assert second.result.outcome is Outcome.ACCEPTED

    def test_an_empty_spool_is_idle(self, tmp_path: Path) -> None:
        uploader, transport = make_uploader(tmp_path)

        step = uploader.drain_once(now=0.0)

        assert step.idle is True
        assert transport.calls == []

    def test_an_unconfigured_plugin_keeps_the_batch(self, tmp_path: Path) -> None:
        """Nothing is thrown away because the settings were not filled in."""
        transport = StubTransport()
        spool = Spool(tmp_path / "spool.sqlite3")
        uploader = Uploader(
            spool, BatchSender(base_url="", token="", transport=transport)
        )
        uploader.submit(fid=FID, cmdr="A", lines=[LINE], now=0.0)

        step = uploader.drain_once(now=0.0)

        assert transport.calls == []
        assert spool.pending() == 1
        assert step.result is not None
        assert "not configured" in step.result.message


class TestSettings:
    def test_a_token_is_masked_for_display(self) -> None:
        """`NFR-SEC-01`: EDMC's settings window ends up in screenshots."""
        settings = PluginSettings(url="https://sich.example", token="abcdefghijklmnop")

        masked = settings.masked_token()

        assert masked.startswith("abcd")
        assert masked.endswith("mnop")
        assert "efghijkl" not in masked

    def test_a_short_token_is_masked_completely(self) -> None:
        assert PluginSettings(token="abc").masked_token() == "***"

    def test_the_status_line_never_contains_the_token(self) -> None:
        settings = PluginSettings(url="https://sich.example", token="secret-token")

        assert "secret-token" not in settings.describe()

    def test_it_is_inactive_until_configured(self) -> None:
        assert PluginSettings().is_active is False
        assert PluginSettings(url="https://sich.example").is_active is False
        assert (
            PluginSettings(url="https://sich.example", token="t", enabled=False).is_active
            is False
        )
        assert PluginSettings(url="https://sich.example", token="t").is_active is True

    def test_plain_http_to_a_remote_host_is_a_problem(self) -> None:
        """A bearer token over plain http is a token on the wire."""
        found = problems("http://sich.example", "token")

        assert any("not encrypted" in problem for problem in found)

    def test_plain_http_to_localhost_is_allowed(self) -> None:
        assert problems("http://127.0.0.1:8000", "token") == []

    def test_a_url_without_a_scheme_is_a_problem(self) -> None:
        found = problems("sich.example", "token")

        assert any("https://" in problem for problem in found)

    def test_an_empty_token_is_a_problem(self) -> None:
        found = problems("https://sich.example", "  ")

        assert any("token" in problem for problem in found)
