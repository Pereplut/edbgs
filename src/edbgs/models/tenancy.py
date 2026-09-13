"""Tenancy models: squadrons, memberships and invitations.

Implements FR-TEN-01/03/06 (squadron scoping, home faction and relations,
contribution visibility), FR-AUTH-01/02 (invite-only registration,
squadron-scoped single-use expiring invitations) and FR-AUTH-07 (a user may
hold an independent role in several squadrons). Table shapes follow
04-DATA-MODEL.md "Identity and tenancy".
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
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from edbgs.models.base import Base, pg_enum
from edbgs.models.enums import ContributionVisibility, MembershipStatus, Role, SquadronRelation


class Squadron(Base):
    """The tenant boundary. Soft-deleted; galaxy data is never deleted with it."""

    __tablename__ = "squadron"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    home_faction_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="SET NULL")
    )
    contribution_visibility: Mapped[ContributionVisibility] = mapped_column(
        pg_enum(ContributionVisibility, "contribution_visibility"),
        nullable=False,
        server_default=ContributionVisibility.officers.value,
    )
    settings: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default="{}"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # Soft delete (`UC-12` step 3): membership is revoked, galaxy data untouched.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SquadronFaction(Base):
    """Relation between a squadron and a faction, for us-vs-them framing (`FR-TEN-03`)."""

    __tablename__ = "squadron_faction"

    squadron_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("squadron.id", ondelete="CASCADE"), primary_key=True
    )
    faction_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="CASCADE"), primary_key=True
    )
    relation: Mapped[SquadronRelation] = mapped_column(
        pg_enum(SquadronRelation, "squadron_relation"), nullable=False
    )


class Membership(Base):
    """A user's role in one squadron. Blocking suspends this row, not the account."""

    __tablename__ = "membership"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="CASCADE"), primary_key=True
    )
    squadron_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("squadron.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[Role] = mapped_column(pg_enum(Role, "role"), nullable=False)
    status: Mapped[MembershipStatus] = mapped_column(
        pg_enum(MembershipStatus, "membership_status"),
        nullable=False,
        server_default=MembershipStatus.active.value,
    )
    granted_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )
    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    blocked_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )
    blocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Invitation(Base):
    """A single-use, expiring, squadron-scoped invitation (`FR-AUTH-02`).

    Only the SHA-256 hash of the token is stored (`NFR-SEC-01`); the plain
    token exists once, in the link handed to the officer (`AS-05`: copy-paste,
    no mail server in v1).
    """

    __tablename__ = "invitation"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    squadron_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("squadron.id", ondelete="CASCADE"), nullable=False
    )
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    role: Mapped[Role] = mapped_column(pg_enum(Role, "role"), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accepted_user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )

    __table_args__ = (
        Index("ix_invitation_squadron_id_created_at", "squadron_id", "created_at"),
    )

