"""The permission rules, as pure functions.

Implements the role matrix in 01-REQUIREMENTS.md "Role model" plus
FR-AUTH-07 (independent role per squadron), FR-TEN-02 (scoped reads are
filtered by membership) and FR-TEN-05/06 (contribution visibility).

Everything here is a pure function over a rank and, where it matters, the
target's current role. No database, no request, no session: the matrix is
the part that must be obviously correct and exhaustively testable, and the
HTTP layer's job is only to supply the rank (`edbgs.auth.dependencies`).

Ranks are integers so "at least officer" is a comparison rather than a set
membership test. `ADMIN` is global and outranks every per-squadron role
(01-REQUIREMENTS.md: "Roles are per squadron, except `admin` which is
global").
"""

from __future__ import annotations

from typing import Final

from edbgs.models.enums import ContributionVisibility, MembershipStatus, Role

NONE: Final = 0
PILOT: Final = 1
OFFICER: Final = 2
ADMIRAL: Final = 3
ADMIN: Final = 4

ROLE_RANK: Final[dict[Role, int]] = {
    Role.pilot: PILOT,
    Role.officer: OFFICER,
    Role.admiral: ADMIRAL,
}

RANK_LABEL: Final[dict[int, str]] = {
    NONE: "none",
    PILOT: "pilot",
    OFFICER: "officer",
    ADMIRAL: "admiral",
    ADMIN: "admin",
}

# What rank an actor needs in order to grant a given role, whether by
# invitation (`FR-AUTH-02`) or by changing an existing membership.
# `pilot` -> officer, `officer` -> admiral (01-REQUIREMENTS.md: "Invite at
# role `officer`: admiral/admin only"), `admiral` -> admin ("Assign / revoke
# `admiral`: admin only").
RANK_REQUIRED_TO_GRANT: Final[dict[Role, int]] = {
    Role.pilot: OFFICER,
    Role.officer: ADMIRAL,
    Role.admiral: ADMIN,
}


def membership_rank(
    role: Role, status: MembershipStatus, *, is_global_admin: bool = False
) -> int:
    """Rank an actor holds in one squadron.

    A blocked membership ranks `NONE`: "A blocked member loses read access to
    that squadron" (01-REQUIREMENTS.md). A global admin outranks the
    membership entirely, including a blocked one.
    """
    if is_global_admin:
        return ADMIN
    if status is not MembershipStatus.active:
        return NONE
    return ROLE_RANK[role]


def can_read_squadron(rank: int) -> bool:
    """Any active member may read their squadron's data (`FR-TEN-02`)."""
    return rank >= PILOT


def can_manage_monitoring(rank: int) -> bool:
    """Add / remove monitored systems (`FR-MON-01`, officer and above)."""
    return rank >= OFFICER


def can_manage_settings(rank: int) -> bool:
    """Set home faction, relations and `contribution_visibility` (`AS-07`)."""
    return rank >= OFFICER


def can_review_divergence(rank: int) -> bool:
    """See cells whose journal and EDDN values disagree (`FR-ATR-10`).

    Officer and above: the requirement says a divergence "flags the
    submission for officer review", and the review surface names commanders
    whose data is under suspicion, which is not a pilot-level read.
    """
    return rank >= OFFICER


def can_invite(rank: int, target_role: Role) -> bool:
    """May `rank` create an invitation granting `target_role`? (`FR-AUTH-02`)

    An officer inviting at role `officer` is refused — that is a Phase 1
    acceptance criterion (06-PLAN.md), not merely a nicety.
    """
    return rank >= RANK_REQUIRED_TO_GRANT[target_role]


def can_change_role(rank: int, current_role: Role, new_role: Role) -> bool:
    """May `rank` move a membership from `current_role` to `new_role`?

    Requires authority over *both* the role being given up and the role
    being granted, so an admiral cannot demote another admiral (that is an
    admin action) on the way to promoting themselves past the matrix.
    """
    if current_role is new_role:
        return False
    return rank >= max(
        RANK_REQUIRED_TO_GRANT[current_role], RANK_REQUIRED_TO_GRANT[new_role]
    )


def can_block(rank: int, target_role: Role) -> bool:
    """May `rank` block or unblock a membership held at `target_role`?

    The matrix grants officers, admirals and admins exactly one target:
    "Block / unblock a `pilot` membership in own squadron". Suspending an
    officer is therefore a demotion first (admiral+), then a block.
    """
    if target_role is not Role.pilot:
        return False
    return rank >= OFFICER


def can_create_squadron(*, is_global_admin: bool, holds_admiral_anywhere: bool) -> bool:
    """Create a squadron (`UC-12`): admin, or an admiral of some squadron.

    Squadron creation has no squadron to hold a rank in, so it is the one
    capability keyed on the principal rather than on a per-squadron rank.
    """
    return is_global_admin or holds_admiral_anywhere


def can_delete_squadron(rank: int) -> bool:
    """Soft-delete a squadron (`UC-12` step 3): admiral of that squadron, or admin."""
    return rank >= ADMIRAL


def can_view_squadron_audit(rank: int) -> bool:
    """View the squadron's audit log (`FR-AUTH-09`, officer and above)."""
    return rank >= OFFICER


def can_view_contributions(rank: int, visibility: ContributionVisibility) -> bool:
    """Per-CMDR contribution breakdown visibility (`FR-TEN-05/06`, `AS-08`).

    Consumed by the activity and attribution views from Phase 5 onwards; the
    rule lives here so there is one place it can be wrong.
    """
    if rank < PILOT:
        return False
    match visibility:
        case ContributionVisibility.aggregate_only:
            # Totals per activity type only, no CMDR names, for anyone
            # (`UC-05` 6a). The setting is the squadron's choice, so it
            # binds officers and admirals too.
            return False
        case ContributionVisibility.officers:
            return rank >= OFFICER
        case ContributionVisibility.members:
            return True
