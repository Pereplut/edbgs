"""The ordinal attribution weights, and the one place a score meets a fact.

Implements the weight half of 03-ARCHITECTURE.md "Attribution model" and
`FR-ATR-07/08`. `AS-12`: weights are ordinal config values, hand-set and
versioned — not fitted, because fitting them would need labelled data that
does not exist.

Read this before changing a number, because two of the three functions here
are the difference between a defensible tool and a confident lie.

The formula the architecture gives is::

    explained_score = Σ weight(activity_type) * magnitude * direction
    residual        = observed_delta - normalise(explained_score)

Two problems the formula does not solve on its own, both settled by `D-29`:

**Magnitudes are not comparable.** A 500,000 cr bounty and one completed
mission are both "magnitude", in credits and in occurrences. Multiplying an
ordinal weight by raw credits makes the weights irrelevant — every credit
event swamps every count event by five orders of magnitude. `UNIT_SCALE`
converts a magnitude to a comparable size *before* the weight is applied, so
the weights actually rank what they claim to rank.

**An ordinal score cannot be subtracted from an influence delta.** They have
no common unit, and inventing a "this many score points equal this much
influence" constant would be exactly the prediction `FR-ATR-08` and CLAUDE.md
domain rule 8 forbid. `claimed_share` instead maps the score to a *share of
the movement that was actually observed* — a number in `[0, 1)` that says how
much of an observed fact our records plausibly account for, never how much
influence our actions produced. The observed delta stays the only quantity in
influence units, and the residual is a part of it.

The share saturates rather than scaling linearly: `s / (s + HALF_CLAIM)`. It
is 0 with no activity, approaches 1 with a great deal, and can never reach it
— our own records can never account for *all* of a movement, because other
squadrons and NPC drift are always present. And it is 0 whenever the sign of
our activity disagrees with the sign of the movement: actions that push a
faction up cannot explain it falling.
"""

from __future__ import annotations

from typing import Final

from edbgs.models.enums import ActivityType, ActivityUnit

MODEL_VERSION: Final = 1
"""The (weights, scales, half-claim) triple below, as one version number.

Stored on every `attribution` row. Bump it when any number in this module
changes, so rows computed under the old model stay readable as what they
were rather than being silently reinterpreted (03-ARCHITECTURE.md: "a fitted
model gets its own version column and never overwrites the ordinal
baseline").
"""

WEIGHTS: Final[dict[ActivityType, float]] = {
    # 03-ARCHITECTURE.md gives the ordering explicitly: "mission completion >
    # bounty redemption > cartographics > trade profit". The numbers are
    # ranks with gaps, not measurements — the gaps exist so a later insertion
    # does not need every other number to move.
    ActivityType.mission_completed: 10.0,
    ActivityType.bond_redeemed: 7.0,
    ActivityType.bounty_redeemed: 6.0,
    # Issuing is not redeeming. A bounty voucher moves influence when it is
    # *cashed in*, not when it is earned, so the issuing row is ranked well
    # below the redemption to avoid counting one kill twice at full weight.
    ActivityType.combat_bond_issued: 2.0,
    ActivityType.bounty_issued: 1.5,
    ActivityType.capship_bond: 3.0,
    ActivityType.search_rescue: 4.0,
    ActivityType.cartographics: 3.0,
    ActivityType.exobiology: 3.0,
    ActivityType.trade_sell: 2.0,
    ActivityType.bartender_sale: 1.0,
    # Buying moves influence far less than selling, and in the same
    # direction: it is still commerce at that station.
    ActivityType.trade_buy: 0.5,
    # Negative contributions. The sign does not live here — it comes from
    # whether the row names the faction as beneficiary or as harmed — so
    # these are magnitudes of significance like every other entry.
    ActivityType.mission_failed: 8.0,
    ActivityType.mission_abandoned: 4.0,
    ActivityType.crime_committed: 5.0,
    ActivityType.fine_paid: 1.0,
    ActivityType.died: 1.0,
}
"""Ordinal significance per activity type. Never a coefficient in influence.

Every member of `ActivityType` must appear: a type absent here would be
silently worth zero, which is indistinguishable from a deliberate zero. The
test suite asserts the coverage rather than trusting this comment.
"""

UNIT_SCALE: Final[dict[ActivityUnit, float]] = {
    # One million credits is roughly one "unit of effort" — the size at which
    # a trade run or a bounty haul is comparable to a single completed
    # mission. A round number chosen to be legible, not measured.
    ActivityUnit.credits: 1_000_000.0,
    ActivityUnit.tonnes: 100.0,
    ActivityUnit.occurrences: 1.0,
}
"""Divisor applied to a magnitude before its weight, so units can be summed."""

HALF_CLAIM_SCORE: Final = 40.0
"""The explained score at which our records claim half of an observed move.

The single hand-set constant in the model, and the one to change if the
residuals across a squadron read as systematically too large or too small.
It is a scale, not a conversion: doubling it halves what we claim of every
movement, and changes no number that is presented as a fact.
"""


def scaled_magnitude(magnitude: float, unit: ActivityUnit) -> float:
    """A magnitude in units that can be compared across activity types."""
    return magnitude / UNIT_SCALE.get(unit, 1.0)


def contribution(
    activity_type: ActivityType, magnitude: float, unit: ActivityUnit, *, direction: int
) -> float:
    """One activity row's ordinal contribution to one faction's score.

    `direction` is `+1` when the row names this faction as the beneficiary
    and `-1` when it names it as harmed (03-ARCHITECTURE.md). A row that
    names the same faction as both — which the data does not produce, but
    nothing forbids — would contribute nothing, which is the honest answer.
    """
    return WEIGHTS.get(activity_type, 0.0) * scaled_magnitude(magnitude, unit) * direction


def claimed_share(explained_score: float, observed_delta: float) -> float:
    """How much of an observed movement our records plausibly account for.

    Returns a share in `[0, 1)`, never the influence value itself. Zero when
    there is no activity, and zero when our activity points the other way:
    a squadron that spent the tick helping a faction has not explained that
    faction falling, and pretending otherwise would let any activity at all
    absorb any movement at all.

    The asymptote matters as much as the shape. `s / (s + k)` never reaches
    1, so a residual is never exactly zero — "we account for all of it" is a
    claim this model is not entitled to make.
    """
    if observed_delta == 0 or explained_score == 0:
        return 0.0
    if (explained_score > 0) != (observed_delta > 0):
        return 0.0
    magnitude = abs(explained_score)
    return magnitude / (magnitude + HALF_CLAIM_SCORE)


def residual_for(explained_score: float, observed_delta: float | None) -> float | None:
    """The part of an observed movement our records do not account for.

    `None` in, `None` out: a cell with no previous tick has no delta, and a
    residual computed against a delta that does not exist would be a number
    invented from nothing.
    """
    if observed_delta is None:
        return None
    return observed_delta * (1.0 - claimed_share(explained_score, observed_delta))
