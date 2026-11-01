"""Prometheus metrics (`NFR-OPS-04`, `D-38`).

Four things `NFR-OPS-04` names - events ingested, parse failures, EDDN lag,
queue depth - plus the exposition format and the token gate.

The rendering is tested as a pure function over a `Snapshot`, because the
format is the part a scraper will reject silently: Prometheus skips a
malformed family rather than erroring, so a typo here would show up as a
graph that is simply never there.

The distinction worth most attention is **absent versus zero**. A queue depth
of 0 and an unreachable Redis are different facts, and an alert built on
`worker_queue_depth > 100` would never fire if an unreadable Redis reported 0.
`TestAbsentIsNotZero` pins that.
"""

from __future__ import annotations

import httpx
import pytest

from edbgs import metrics
from edbgs.metrics import Snapshot, render


def families(text: str) -> dict[str, list[str]]:
    """Parse rendered output into `{metric name: [sample lines]}`."""
    found: dict[str, list[str]] = {}
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        name = line.split("{")[0].split(" ")[0]
        found.setdefault(name, []).append(line)
    return found


class TestTheFormat:
    def test_an_empty_snapshot_renders_nothing_at_all(self) -> None:
        """Not a header with no samples: a family declared and then unfilled
        is what a scraper reports as stale."""
        assert render(Snapshot()) == ""

    def test_every_family_has_help_and_type(self) -> None:
        """Prometheus tolerates their absence; a human reading an unfamiliar
        metric does not."""
        text = render(
            Snapshot(
                events_ingested=10,
                events_unknown=1,
                events_duplicate=2,
                malformed_lines=3,
                files_by_status={"done": 4},
                eddn_last_message_age_seconds=1.5,
                eddn_counters={"stored": 7},
                queue_depth=0,
                worker_heartbeat_age_seconds=2.0,
            )
        )
        names = set(families(text))
        assert names, "nothing rendered"
        for name in names:
            base = name.split("{")[0]
            assert f"# HELP {base} " in text, f"{base} has no HELP"
            assert f"# TYPE {base} " in text, f"{base} has no TYPE"

    def test_the_four_metrics_the_requirement_names_are_present(self) -> None:
        text = render(
            Snapshot(
                events_ingested=100,
                malformed_lines=5,
                eddn_last_message_age_seconds=12.0,
                queue_depth=3,
            )
        )
        names = set(families(text))
        assert "edbgs_events_ingested_total" in names  # events ingested
        assert "edbgs_parse_failures_total" in names  # parse failures
        assert "edbgs_eddn_last_message_age_seconds" in names  # EDDN lag
        assert "edbgs_worker_queue_depth" in names  # queue depth

    def test_every_name_carries_the_prefix(self) -> None:
        text = render(Snapshot(events_ingested=1, queue_depth=0))
        assert all(name.startswith("edbgs_") for name in families(text))

    def test_labels_are_rendered_one_sample_per_value(self) -> None:
        text = render(Snapshot(eddn_counters={"stored": 5, "filtered": 9}))
        samples = families(text)["edbgs_eddn_messages_total"]
        assert 'reason="stored"} 5' in " ".join(samples)
        assert 'reason="filtered"} 9' in " ".join(samples)

    def test_a_label_value_with_a_quote_is_escaped(self) -> None:
        """Counter reasons come from code today, but an unescaped quote would
        corrupt every following line of the scrape, not just its own."""
        text = render(Snapshot(eddn_counters={'od"d': 1}))
        assert r'reason="od\"d"' in text

    def test_integers_do_not_render_in_scientific_notation(self) -> None:
        """`%g` turns 1,000,000 into `1e+06`, which Prometheus accepts and a
        human reading the raw page does not expect."""
        text = render(Snapshot(events_ingested=1_000_000))
        assert "edbgs_events_ingested_total 1000000" in text

    def test_a_large_counter_keeps_every_digit(self) -> None:
        """The reason the formatter is not `%g`, and it is not cosmetic:
        `%g`'s six significant figures would render 1,234,567 as
        `1.23457e+06`. The counter would be *rounded*, so every `rate()` over
        it would be quietly wrong."""
        text = render(Snapshot(events_ingested=1_234_567))
        assert "edbgs_events_ingested_total 1234567" in text

    def test_a_fractional_gauge_round_trips(self) -> None:
        text = render(Snapshot(eddn_last_message_age_seconds=12.25))
        assert "edbgs_eddn_last_message_age_seconds 12.25" in text


class TestAbsentIsNotZero:
    """An unreadable source must not look like a quiet one."""

    def test_an_unread_gauge_is_omitted(self) -> None:
        text = render(Snapshot(events_ingested=1))
        assert "edbgs_worker_queue_depth" not in families(text)

    def test_a_zero_gauge_is_reported(self) -> None:
        """The counterpart: 0 is a real reading and must appear, or a healthy
        empty queue would look like a broken one."""
        text = render(Snapshot(queue_depth=0))
        assert families(text)["edbgs_worker_queue_depth"] == ["edbgs_worker_queue_depth 0"]

    def test_an_eddn_that_has_never_had_a_message_omits_the_age(self) -> None:
        """`D-24`'s rule: starting up is not stalled. Reporting age 0 would
        say the opposite of the truth."""
        text = render(Snapshot(eddn_last_message_age_seconds=None, queue_depth=0))
        assert "edbgs_eddn_last_message_age_seconds" not in families(text)


@pytest.mark.db
class TestCollect:
    async def test_it_reads_both_sources(self, db: object) -> None:
        from edbgs.models.session import get_redis
        from edbgs.settings import get_settings

        settings = get_settings()
        snapshot = await metrics.collect(db, get_redis(settings.redis_url))  # type: ignore[arg-type]  # the db fixture is an AsyncSession

        # Postgres side: an empty database still answers with totals.
        assert snapshot.events_ingested == 0
        assert snapshot.malformed_lines == 0
        # Every status present, so a graph does not vanish before the first
        # rejection.
        assert set(snapshot.files_by_status) >= {"done", "rejected", "failed"}
        # Redis side.
        assert snapshot.queue_depth is not None

    async def test_a_dead_redis_leaves_the_database_metrics(self, db: object) -> None:
        """The whole point of gathering the two independently: a scrape that
        reports nothing because one subsystem is down cannot tell you which."""
        from edbgs.models.session import get_redis

        unreachable = get_redis("redis://127.0.0.1:1/0")
        try:
            snapshot = await metrics.collect(db, unreachable)  # type: ignore[arg-type]  # as above
        finally:
            await unreachable.aclose()
            get_redis.cache_clear()

        assert snapshot.events_ingested == 0, "database metrics were lost"
        assert snapshot.queue_depth is None, "an unreachable Redis must not read as 0"


@pytest.mark.db
class TestTheEndpoint:
    async def test_it_is_absent_when_no_token_is_configured(
        self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Disabled by default, and 404 rather than 401: a 401 would confirm
        the endpoint exists to anyone who asked."""
        from edbgs.settings import get_settings

        monkeypatch.setenv("EDBGS_METRICS_TOKEN", "")
        get_settings.cache_clear()
        try:
            assert (await client.get("/metrics")).status_code == 404
        finally:
            get_settings.cache_clear()

    async def test_a_wrong_token_is_also_a_404(
        self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from edbgs.settings import get_settings

        monkeypatch.setenv("EDBGS_METRICS_TOKEN", "right-token")
        get_settings.cache_clear()
        try:
            response = await client.get(
                "/metrics", headers={"Authorization": "Bearer wrong-token"}
            )
            assert response.status_code == 404
        finally:
            get_settings.cache_clear()

    async def test_no_bearer_prefix_is_a_404(
        self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from edbgs.settings import get_settings

        monkeypatch.setenv("EDBGS_METRICS_TOKEN", "right-token")
        get_settings.cache_clear()
        try:
            response = await client.get(
                "/metrics", headers={"Authorization": "right-token"}
            )
            assert response.status_code == 404
        finally:
            get_settings.cache_clear()

    async def test_the_right_token_gets_the_exposition(
        self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from edbgs.settings import get_settings

        monkeypatch.setenv("EDBGS_METRICS_TOKEN", "right-token")
        get_settings.cache_clear()
        try:
            response = await client.get(
                "/metrics", headers={"Authorization": "Bearer right-token"}
            )
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/plain")
            assert "version=0.0.4" in response.headers["content-type"]
            assert "edbgs_events_ingested_total" in response.text
        finally:
            get_settings.cache_clear()

    async def test_it_needs_no_session(
        self, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Prometheus cannot log in, so the token has to be sufficient on its
        own - no cookie is sent here."""
        from edbgs.settings import get_settings

        monkeypatch.setenv("EDBGS_METRICS_TOKEN", "right-token")
        get_settings.cache_clear()
        try:
            client.cookies.clear()
            response = await client.get(
                "/metrics", headers={"Authorization": "Bearer right-token"}
            )
            assert response.status_code == 200
        finally:
            get_settings.cache_clear()


def test_the_arq_queue_key_is_still_what_arq_uses() -> None:
    """`ARQ_QUEUE_KEY` is written out rather than imported, so that an arq
    rename surfaces here instead of as a queue depth that silently reads 0."""
    from arq.constants import default_queue_name

    assert default_queue_name == metrics.ARQ_QUEUE_KEY
