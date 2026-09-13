"""What the attribution panel is allowed to claim.

Covers the Phase 6 acceptance criterion "no screen presents the explained
score as a predicted influence percentage" (`FR-ATR-08`, CLAUDE.md domain
rule 8), and the labelling half of "a tick with no recorded activity shows
the full delta as residual, labelled as unaccounted".

No database: these are properties of the view models, which is where the
rule is enforced. A rule about what the software may claim belongs somewhere
it can be asserted without standing up Postgres — if this needed the `db`
tier it would only be checked when somebody remembered to run it.
"""

from __future__ import annotations

from edbgs.bgs.weights import HALF_CLAIM_SCORE, MODEL_VERSION
from edbgs.views.attribution import AttributionPanel, AttributionRow

SYSTEM = 2000000000001


def _row(
    *,
    observed_delta: float | None,
    explained_score: float,
    residual: float | None,
    activity_count: int,
) -> AttributionRow:
    return AttributionRow(
        system_address=SYSTEM,
        system_name="Somewhere",
        faction_id=1,
        faction_name="A Faction",
        observed_delta=observed_delta,
        explained_score=explained_score,
        residual=residual,
        activity_count=activity_count,
        model_version=MODEL_VERSION,
        is_divergent=False,
        divergence=None,
    )


class TestNeverAPrediction:
    """The score is ordinal. It is never a percentage and never a forecast."""

    def test_the_score_is_rendered_without_a_percent_sign(self) -> None:
        row = _row(
            observed_delta=0.01,
            explained_score=137.5,
            residual=0.004,
            activity_count=9,
        )
        assert "%" not in row.score_label
        # And it is not the influence number wearing a different hat.
        assert row.score_label != row.observed_delta_label

    def test_the_share_is_a_share_of_an_observed_fact(self) -> None:
        """The only percentage the panel shows, and it is bounded by design."""
        row = _row(
            observed_delta=0.01,
            explained_score=HALF_CLAIM_SCORE,
            residual=0.005,
            activity_count=4,
        )
        assert row.share_percent == 50

    def test_no_movement_means_no_share_to_report(self) -> None:
        """A share of nothing is not zero percent — it is undefined."""
        row = _row(
            observed_delta=0.0, explained_score=500.0, residual=0.0, activity_count=12
        )
        assert row.share_percent is None

    def test_the_panel_carries_the_caveat(self) -> None:
        caveat = AttributionPanel().caveat
        assert "not a prediction" in caveat
        assert "interpretation" in caveat


class TestUnaccountedLabelling:
    """"labelled as unaccounted" is a property of the model, not template prose."""

    def test_a_movement_with_no_activity_is_unaccounted(self) -> None:
        row = _row(
            observed_delta=-0.025,
            explained_score=0.0,
            residual=-0.025,
            activity_count=0,
        )
        assert row.is_unaccounted
        assert row.share_percent == 0

    def test_a_movement_with_activity_is_not_labelled_unaccounted(self) -> None:
        row = _row(
            observed_delta=-0.025,
            explained_score=-20.0,
            residual=-0.015,
            activity_count=3,
        )
        assert not row.is_unaccounted

    def test_a_cell_with_no_previous_tick_is_not_unaccounted(self) -> None:
        """No delta is not a movement nobody explained; it is no measurement."""
        row = _row(
            observed_delta=None, explained_score=0.0, residual=None, activity_count=0
        )
        assert not row.is_unaccounted
        assert row.observed_delta_label == "—"
        assert row.residual_label == "—"


class TestPanelOrdering:
    def test_moved_rows_are_largest_movement_first(self) -> None:
        """An officer opening a tick wants the biggest change at the top."""
        small = _row(
            observed_delta=0.002, explained_score=0.0, residual=0.002, activity_count=0
        )
        large = _row(
            observed_delta=-0.04, explained_score=0.0, residual=-0.04, activity_count=0
        )
        still = _row(
            observed_delta=0.0, explained_score=0.0, residual=0.0, activity_count=0
        )
        panel = AttributionPanel(rows=[small, large, still])

        # The unmoved cell is not in the list at all: a table of everything
        # that did not change is noise.
        assert panel.moved_rows == [large, small]
        assert not panel.is_empty
