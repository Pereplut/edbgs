"""Append-only audit log.

Implements FR-AUTH-09: "Every privileged action is written to an
append-only audit log: actor, squadron, action, target, before/after, IP,
timestamp." Shape follows 04-DATA-MODEL.md `audit_log`.

04-DATA-MODEL.md specifies "Append-only; no UPDATE/DELETE grant". Grants
depend on how the deployment provisions database roles, and the application
connects as the owner, so append-only is additionally enforced *in the
schema* by a trigger (see the Phase 1 migration): any UPDATE or DELETE
raises. That makes the property testable rather than aspirational.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import INET, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from edbgs.models.base import Base


class AuditLog(Base):
    """One privileged action. Never updated, never deleted."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # Nullable: CLI bootstrap (`create-admin`) has no authenticated actor.
    actor_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )
    squadron_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("squadron.id", ondelete="SET NULL")
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    target_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target_id: Mapped[str | None] = mapped_column(Text)
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    ip: Mapped[str | None] = mapped_column(INET)
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ix_audit_log_squadron_id_at", "squadron_id", "at"),
        Index("ix_audit_log_actor_user_id_at", "actor_user_id", "at"),
    )
