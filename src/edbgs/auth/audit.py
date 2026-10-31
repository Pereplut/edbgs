"""Writing the audit log.

Implements FR-AUTH-09: "Every privileged action is written to an
append-only audit log: actor, squadron, action, target, before/after, IP,
timestamp."

Action names are constants rather than free strings so that a rename is a
type error and not a silently-orphaned filter. `before`/`after` are small
JSON snapshots of the fields that changed — never whole rows, and never a
password hash or a token (`NFR-SEC-01`: no secret is ever logged).
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.models.audit import AuditLog


class AuditAction(StrEnum):
    """The privileged actions Phase 1 records."""

    admin_bootstrapped = "admin.bootstrapped"
    user_disabled = "user.disabled"
    user_enabled = "user.enabled"
    password_changed = "user.password_changed"
    login_failed = "user.login_failed"
    squadron_created = "squadron.created"
    squadron_deleted = "squadron.deleted"
    squadron_settings_changed = "squadron.settings_changed"
    invitation_created = "invitation.created"
    invitation_accepted = "invitation.accepted"
    membership_role_changed = "membership.role_changed"
    membership_blocked = "membership.blocked"
    membership_unblocked = "membership.unblocked"
    cmdr_bound = "cmdr.bound"
    cmdr_bind_refused = "cmdr.bind_refused"
    token_created = "token.created"
    token_revoked = "token.revoked"
    monitored_system_added = "monitored_system.added"
    monitored_system_removed = "monitored_system.removed"
    journal_file_invalidated = "journal_file.invalidated"
    cmdr_quarantined = "cmdr.quarantined"
    cmdr_released = "cmdr.released"
    period_reprocessed = "period.reprocessed"


def record(
    session: AsyncSession,
    *,
    action: AuditAction,
    target_type: str,
    target_id: str | None = None,
    actor_user_id: int | None = None,
    squadron_id: int | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    ip: str | None = None,
) -> AuditLog:
    """Stage one audit row on `session`.

    Added to the caller's transaction on purpose: an audited action and its
    audit row commit together or not at all. A caller that forgets to commit
    loses both, which is the correct failure.
    """
    entry = AuditLog(
        actor_user_id=actor_user_id,
        squadron_id=squadron_id,
        action=action.value,
        target_type=target_type,
        target_id=target_id,
        before=before,
        after=after,
        ip=ip,
    )
    session.add(entry)
    return entry
