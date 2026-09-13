"""API tokens.

Implements FR-AUTH-08 (per-user, named, scoped, hashed at rest, shown once,
revocable, with `last_used_at`) and FR-API-03 (scopes `read` and `ingest`;
a token inherits its owner's memberships and roles, so no role is stored on
the token itself). Shape follows 04-DATA-MODEL.md `api_token`.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Identity, Index, String, Text, func
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from edbgs.models.base import Base


class ApiToken(Base):
    """A bearer token. Only the SHA-256 hash is stored (`NFR-SEC-01`)."""

    __tablename__ = "api_token"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    # `read` / `ingest`, per FR-API-03. Stored as text[] rather than an enum
    # array so adding a scope is a data change, not a type migration.
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_api_token_user_id_created_at", "user_id", "created_at"),)
