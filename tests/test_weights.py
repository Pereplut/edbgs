"""The attribution weight model, tested as arithmetic rather than as plumbing.

Covers `FR-ATR-08` and CLAUDE.md domain rule 8: the explained score is
ordinal and directional, and the share it claims of an observed movement is
a share of a fact — never a predicted influence value.

These tests need no database. The model is pure functions over numbers, and
that is deliberate: the part of attribution that is easiest to get quietly
wrong is the part that should be checkable by reading a table of expected
values, which is what this file is.
"""

from __future__ import annotations

import pytest

from edbgs.bgs.weights import (
    HALF_CLAIM_SCORE,
    MODEL_VERSION,
    UNIT_SCALE,
    WEIGHTS,
    claimed_share,
    contribution,
    residual_for,
    scaled_magnitude,
)
from edbgs.models.enums import ActivityType, ActivityUnit


def test_every_activity_type_is_weighted() -> None:
    """A type absent from `WEIGHTS` is silently worth zero.

    That is indistinguishable from a deliberate zero, which is why the
    coverage is asserted rather than left to a comment. Adding a member to
    `ActivityType` without weighting it fails here.
    """
    missing = [member for member in ActivityType if member not in WEIGHTS]
    assert missing == [], f"unweighted activity types: {missing}"


def test_every_unit_is_scaled() -> None:
    missing = [member for member in ActivityUnit if member not in UNIT_SCALE]
    assert missing == [], f"unscaled units: {missing}"


def test_weight_ordering_follows_the_architecture() -> None:
    """"mission completion > bounty redemption > cartographics > trade profit".

    03-ARCHITECTURE.md states the ordering explicitly. The numbers may move;
    this relationship may not, because it is the whole meaning of an ordinal
    weight table.
    """
    assert (
        WEIGHTS[ActivityType.mission_completed]
        > WEIGHTS[ActivityType.bounty_redeemed]
        > WEIGHTS[ActivityType.cartographics]
        > WEIGHTS[ActivityType.trade_sell]
    )


def test_redemption_outranks_issuing() -> None:
    """A voucher moves influence when it is cashed in, not when it is earned.

    Ranking them the other way round would count one kill twice at full
    weight — once as a `Bounty` row and again as a `RedeemVoucher` row.
    """
    assert WEIGHTS[ActivityType.bounty_redeemed] > WEIGHTS[ActivityType.bounty_issued]
    assert WEIGHTS[ActivityType.bond_redeemed] > WEIGHTS[ActivityType.combat_bond_issued]


def test_units_are_comparable_after_scaling() -> None:
    """A million credits and one occurrence are the same size before weighting.

    This is the property that stops credit-denominated activity from
    swamping counted activity by five orders of magnitude and making the
    weights decorative.
    """
    assert scaled_magnitude(1_000_000.0, ActivityUnit.credits) == 1.0
    assert scaled_magnitude(1.0, ActivityUnit.occurrences) == 1.0
    assert scaled_magnitude(100.0, ActivityUnit.tonnes) == 1.0


def test_direction_comes_from_the_row_not_the_type() -> None:
    """The same action is `+` for its beneficiary and `-` for the harmed side."""
    good = contribution(
        ActivityType.bounty_redeemed, 2_000_000.0, ActivityUnit.credits, direction=1
    )
    bad = contribution(
        ActivityType.bounty_redeemed, 2_000_000.0, ActivityUnit.credits, direction=-1
    )
    assert good == pytest.approx(WEIGHTS[ActivityType.bounty_redeemed] * 2)
    assert bad == pytest.approx(-good)


class TestClaimedShare:
    """The one place an ordinal score meets an observed fact (`D-29`)."""

    def test_no_activity_claims_nothing(self) -> None:
        assert claimed_share(0.0, 0.01) == 0.0

    def test_no_movement_leaves_nothing_to_claim(self) -> None:
        assert claimed_share(100.0, 0.0) == 0.0

    def test_activity_pushing_the_other_way_claims_nothing(self) -> None:
        """A squadron that spent the tick helping cannot explain a fall.

        Without this, any activity at all would absorb any movement at all,
        and the residual would stop meaning anything.
        """
        assert claimed_share(50.0, -0.01) == 0.0
        assert claimed_share(-50.0, 0.01) == 0.0

    def test_half_claim_constant_does_what_it_says(self) -> None:
        assert claimed_share(HALF_CLAIM_SCORE, 0.01) == pytest.approx(0.5)
        assert claimed_share(-HALF_CLAIM_SCORE, -0.01) == pytest.approx(0.5)

    def test_share_never_reaches_one(self) -> None:
        """Our own records can never account for *all* of a movement.

        Other squadrons, solo players and NPC drift are always present, so a
        residual of exactly zero is a claim the model is not entitled to
        make. The asymptote is what enforces that.
        """
        assert claimed_share(10_000_000.0, 0.01) < 1.0

    def test_share_is_monotone_in_effort(self) -> None:
        shares = [claimed_share(score, 0.01) for score in (1.0, 10.0, 100.0, 1000.0)]
        assert shares == sorted(shares)


class TestResidual:
    """`residual = observed_delta - normalise(explained_score)` (`D-29`)."""

    def test_no_delta_gives_no_residual(self) -> None:
        """A cell with no previous tick has no delta, so no residual exists.

        Returning 0.0 here would be a number invented out of nothing.
        """
        assert residual_for(500.0, None) is None

    def test_no_activity_leaves_the_whole_delta_unaccounted(self) -> None:
        """06-PLAN.md Phase 6, second acceptance criterion."""
        assert residual_for(0.0, 0.012) == pytest.approx(0.012)

    def test_residual_keeps_the_sign_of_the_movement(self) -> None:
        """A fall stays a fall. Explaining part of it does not flip it.

        The score has to be negative to explain a fall — activity that
        harmed the faction. A *positive* score against a falling influence
        is the disagreement case above, and explains none of it.
        """
        residual = residual_for(-HALF_CLAIM_SCORE, -0.02)
        assert residual is not None
        assert residual < 0
        assert residual == pytest.approx(-0.01)

    def test_residual_is_never_larger_than_the_movement(self) -> None:
        for score in (0.0, 1.0, 40.0, 500.0):
            residual = residual_for(score, 0.03)
            assert residual is not None
            assert 0.0 < residual <= 0.03

    def test_opposing_activity_leaves_the_movement_wholly_unaccounted(self) -> None:
        assert residual_for(-200.0, 0.02) == pytest.approx(0.02)


def test_model_version_is_an_integer_that_can_be_stored() -> None:
    """Every `attribution` row carries it, so it has to be a real value."""
    assert isinstance(MODEL_VERSION, int)
    assert MODEL_VERSION >= 1
