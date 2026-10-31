"""The load harness's own arithmetic and guards (`NFR-PERF-01`).

The p95 figure itself is a deployment measurement, not a test: a percentile
measured on a CI runner describes the runner's neighbours, and a flaky
performance gate is one people learn to re-run until it passes. The threshold
lives in `scripts/loadtest.py`'s exit code so it can be run deliberately,
and 06-PLAN.md records the observed numbers.

What *is* deterministic, and worth pinning, is everything that could make the
harness report a number that is wrong rather than merely noisy:

- the percentile, which must not interpolate a value out of a sample too
  small to support one;
- the refusal to report at all when the run did not actually render the page.
  A login redirect answers in a millisecond, so "p95 = 1 ms" is the classic
  shape of a load test that measured nothing. That guard is the difference
  between a number and a claim.

No services needed.
"""

from __future__ import annotations

import pytest
from loadtest import P95_BUDGET_MS, Samples, percentile, summarise


class TestPercentile:
    def test_a_single_sample_is_its_own_percentile(self) -> None:
        assert percentile([42.0], 0.95) == 42.0

    def test_it_returns_a_real_observation_not_an_interpolation(self) -> None:
        """Nearest-rank, so every reported figure is a latency that actually
        happened. `statistics.quantiles` would invent one between two."""
        values = [10.0, 20.0, 30.0, 40.0]
        assert percentile(values, 0.5) in values
        assert percentile(values, 0.95) in values

    def test_the_median_of_an_ordered_sample(self) -> None:
        assert percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.5) == 3.0

    def test_p95_of_a_hundred_samples_is_the_ninety_fifth(self) -> None:
        values = [float(n) for n in range(1, 101)]
        assert percentile(values, 0.95) == 95.0

    def test_order_does_not_matter(self) -> None:
        shuffled = [50.0, 10.0, 90.0, 30.0, 70.0]
        assert percentile(shuffled, 0.5) == percentile(sorted(shuffled), 0.5)

    def test_one_slow_request_in_twenty_moves_the_max_not_p95(self) -> None:
        """Nearest rank, stated so nobody "fixes" it later: with 20 samples
        p95 is the 19th slowest, so a single outlier shows up in p99 and the
        maximum and not in p95. This is why the harness collects 400 samples
        rather than 20."""
        values = [*([10.0] * 19), 5000.0]
        assert percentile(values, 0.95) == 10.0
        assert percentile(values, 0.99) == 5000.0
        assert max(values) == 5000.0

    def test_a_tail_big_enough_to_matter_does_move_p95(self) -> None:
        """The counterpart: 6 slow in 100 puts p95 in the tail."""
        values = [*([10.0] * 94), *([5000.0] * 6)]
        assert percentile(values, 0.95) == 5000.0

    def test_no_samples_is_an_error_not_a_zero(self) -> None:
        with pytest.raises(ValueError, match="no samples"):
            percentile([], 0.95)


class TestTheGuard:
    def test_an_all_200_run_is_reportable(self) -> None:
        samples = Samples()
        samples.record(elapsed_ms=12.0, status=200)
        assert samples.ok is True

    def test_a_run_with_a_redirect_is_not_reportable(self) -> None:
        """303s are the login redirect: fast, and nothing to do with the page
        under test."""
        samples = Samples()
        samples.record(elapsed_ms=1.0, status=303)
        assert samples.ok is False

    def test_a_single_non_200_poisons_the_run(self) -> None:
        samples = Samples()
        for _ in range(99):
            samples.record(elapsed_ms=10.0, status=200)
        samples.record(elapsed_ms=2.0, status=404)
        assert samples.ok is False, (
            "a 404 among the samples means some requests measured an error page"
        )

    def test_a_transport_error_poisons_the_run(self) -> None:
        samples = Samples()
        samples.record(elapsed_ms=10.0, status=200)
        samples.errors.append("request: connection reset")
        assert samples.ok is False

    def test_an_empty_run_is_not_reportable(self) -> None:
        assert Samples().ok is False


class TestSummary:
    def test_it_reports_the_tail_and_the_count(self) -> None:
        samples = Samples()
        for value in [float(n) for n in range(1, 101)]:
            samples.record(elapsed_ms=value, status=200)

        stats = summarise(samples)
        assert stats["n"] == 100
        assert stats["min"] == 1.0
        assert stats["max"] == 100.0
        assert stats["p50"] == 50.0
        assert stats["p95"] == 95.0
        assert stats["p99"] == 99.0

    def test_the_mean_is_reported_but_is_not_the_percentile(self) -> None:
        """Both are shown deliberately: a mean that looks fine beside a bad
        p95 is the useful part of seeing them together."""
        samples = Samples()
        for _ in range(99):
            samples.record(elapsed_ms=10.0, status=200)
        samples.record(elapsed_ms=10_000.0, status=200)

        stats = summarise(samples)
        # The mean absorbs the outlier almost entirely...
        assert stats["mean"] < 150.0
        # ...and with 100 samples the single slow one is the maximum, not p99
        # (p99 is the 99th slowest). Reporting max alongside the percentiles
        # is what makes a lone pathological request visible at all.
        assert stats["p99"] == 10.0
        assert stats["max"] == 10_000.0


def test_the_budget_matches_the_requirement() -> None:
    """`NFR-PERF-01`: "p95 page render < 500 ms"."""
    assert P95_BUDGET_MS == 500.0
