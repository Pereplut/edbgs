"""The role matrix, asserted directly.

01-REQUIREMENTS.md "Role model" is a table, and a table is exactly the kind
of thing that gets implemented almost-right. `edbgs.auth.permissions` is
pure, so every cell of it can be checked here with no database, no HTTP and
no fixtures — and the tests read as the table does.

Covers `FR-AUTH-02` (an officer may not invite at `officer`), `FR-AUTH-07`,
`FR-TEN-06`/`AS-08` (contribution visibility) and `AS-06` (blocking
suspends a membership).
"""

from __future__ import annotations

import pytest

from edbgs.auth import permissions
from edbgs.auth.permissions import ADMIN, ADMIRAL, NONE, OFFICER, PILOT
from edbgs.models.enums import ContributionVisibility, MembershipStatus, Role


class TestMembershipRank:
    def test_active_roles_rank_in_order(self) -> None:
        active = MembershipStatus.active
        assert permissions.membership_rank(Role.pilot, active) == PILOT
        assert permissions.membership_rank(Role.officer, active) == OFFICER
        assert permissions.membership_rank(Role.admiral, active) == ADMIRAL

    def test_blocked_membership_ranks_none(self) -> None:
        """"A blocked member loses read access to that squadron" (AS-06)."""
        for role in Role:
            assert permissions.membership_rank(role, MembershipStatus.blocked) == NONE

    def test_global_admin_outranks_every_membership(self) -> None:
        assert (
            permissions.membership_rank(
                Role.pilot, MembershipStatus.blocked, is_global_admin=True
            )
            == ADMIN
        )


class TestInvitations:
    @pytest.mark.parametrize(
        ("rank", "target", "allowed"),
        [
            (PILOT, Role.pilot, False),
            (OFFICER, Role.pilot, True),
            (ADMIRAL, Role.pilot, True),
            (ADMIN, Role.pilot, True),
            # 06-PLAN.md Phase 1: "An officer inviting at role `officer` is
            # refused."
            (OFFICER, Role.officer, False),
            (ADMIRAL, Role.officer, True),
            (ADMIN, Role.officer, True),
            # "Assign / revoke `admiral`: admin only."
            (ADMIRAL, Role.admiral, False),
            (ADMIN, Role.admiral, True),
        ],
    )
    def test_invitation_authority(self, rank: int, target: Role, allowed: bool) -> None:
        assert permissions.can_invite(rank, target) is allowed

    def test_no_rank_invites_nobody(self) -> None:
        for role in Role:
            assert permissions.can_invite(NONE, role) is False


class TestRoleChanges:
    @pytest.mark.parametrize(
        ("rank", "current", "new", "allowed"),
        [
            # "Promote pilot <-> officer": admiral and above.
            (OFFICER, Role.pilot, Role.officer, False),
            (ADMIRAL, Role.pilot, Role.officer, True),
            (ADMIRAL, Role.officer, Role.pilot, True),
            # Anything involving admiral is admin-only, in both directions.
            (ADMIRAL, Role.officer, Role.admiral, False),
            (ADMIRAL, Role.admiral, Role.pilot, False),
            (ADMIN, Role.officer, Role.admiral, True),
            (ADMIN, Role.admiral, Role.pilot, True),
        ],
    )
    def test_role_change_authority(
        self, rank: int, current: Role, new: Role, allowed: bool
    ) -> None:
        assert permissions.can_change_role(rank, current, new) is allowed

    def test_changing_a_role_to_itself_is_not_a_change(self) -> None:
        assert permissions.can_change_role(ADMIN, Role.pilot, Role.pilot) is False


class TestBlocking:
    @pytest.mark.parametrize(
        ("rank", "target", "allowed"),
        [
            (PILOT, Role.pilot, False),
            (OFFICER, Role.pilot, True),
            (ADMIRAL, Role.pilot, True),
            (ADMIN, Role.pilot, True),
            # The matrix grants exactly one target: a *pilot* membership.
            # Suspending an officer is a demotion first, then a block.
            (OFFICER, Role.officer, False),
            (ADMIRAL, Role.officer, False),
            (ADMIN, Role.admiral, False),
        ],
    )
    def test_block_authority(self, rank: int, target: Role, allowed: bool) -> None:
        assert permissions.can_block(rank, target) is allowed


class TestSquadronLifecycle:
    def test_only_admiral_or_admin_creates_a_squadron(self) -> None:
        assert (
            permissions.can_create_squadron(
                is_global_admin=False, holds_admiral_anywhere=False
            )
            is False
        )
        assert (
            permissions.can_create_squadron(
                is_global_admin=False, holds_admiral_anywhere=True
            )
            is True
        )
        assert (
            permissions.can_create_squadron(
                is_global_admin=True, holds_admiral_anywhere=False
            )
            is True
        )

    def test_delete_requires_admiral(self) -> None:
        assert permissions.can_delete_squadron(OFFICER) is False
        assert permissions.can_delete_squadron(ADMIRAL) is True
        assert permissions.can_delete_squadron(ADMIN) is True


class TestOfficerCapabilities:
    def test_monitoring_and_settings_start_at_officer(self) -> None:
        for capability in (
            permissions.can_manage_monitoring,
            permissions.can_manage_settings,
            permissions.can_view_squadron_audit,
        ):
            assert capability(PILOT) is False
            assert capability(OFFICER) is True
            assert capability(ADMIRAL) is True
            assert capability(ADMIN) is True

    def test_any_active_member_can_read(self) -> None:
        assert permissions.can_read_squadron(NONE) is False
        assert permissions.can_read_squadron(PILOT) is True


class TestContributionVisibility:
    def test_aggregate_only_hides_per_cmdr_rows_from_everyone(self) -> None:
        """UC-05 6a: totals per activity type, no CMDR names — for anyone."""
        for rank in (PILOT, OFFICER, ADMIRAL, ADMIN):
            assert (
                permissions.can_view_contributions(
                    rank, ContributionVisibility.aggregate_only
                )
                is False
            )

    def test_officers_setting_is_the_default_boundary(self) -> None:
        assert (
            permissions.can_view_contributions(PILOT, ContributionVisibility.officers)
            is False
        )
        assert (
            permissions.can_view_contributions(OFFICER, ContributionVisibility.officers)
            is True
        )

    def test_members_setting_opens_it_to_pilots(self) -> None:
        assert (
            permissions.can_view_contributions(PILOT, ContributionVisibility.members)
            is True
        )

    def test_a_non_member_never_sees_contributions(self) -> None:
        for visibility in ContributionVisibility:
            assert permissions.can_view_contributions(NONE, visibility) is False
