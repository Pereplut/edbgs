"""Identity models: users, commanders and the binding between them.

Implements FR-AUTH-03 (password login), FR-AUTH-04 (password change
invalidates other sessions), FR-AUTH-05/06 (CMDR binding, one CMDR to one
user) and NFR-PRIV-04 (privacy notice acknowledgement). Table shapes follow
04-DATA-MODEL.md "Identity and tenancy".

`session_epoch` is an addition to the `user` shape in 04-DATA-MODEL.md; see
D-17 in 00-OVERVIEW.md for why a stateless signed cookie needs it to satisfy
FR-AUTH-04.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from edbgs.models.base import Base


class User(Base):
    """A site account. Created only by invitation (`FR-AUTH-01`) or the admin CLI."""

    __tablename__ = "user"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # Stored lower-cased and stripped; see `edbgs.auth.service.normalise_email`.
    email: Mapped[str] = mapped_column(String(320), unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_global_admin: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # NFR-PRIV-04: acknowledged at invitation acceptance. An account that has
    # not acknowledged the current notice may not upload.
    privacy_notice_version: Mapped[str | None] = mapped_column(String(32))
    privacy_notice_accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # FR-AUTH-04: bumped on every password change. A session cookie carrying
    # a lower epoch is rejected, which logs out every other session without
    # a server-side session store.
    session_epoch: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class Cmdr(Base):
    """An in-game commander, keyed by the stable `FID`; `name` is display only."""

    __tablename__ = "cmdr"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    fid: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str | None] = mapped_column(String(120))
    name_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # FR-ING-16 / FR-ATR-10: quarantine suspends derivation from this CMDR's
    # submissions without deleting anything. Acted on from Phase 2 onwards.
    quarantined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quarantined_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )
    quarantine_reason: Mapped[str | None] = mapped_column(Text)


class UserCmdr(Base):
    """Binding of a CMDR to its owning user.

    `cmdr_id` is the primary key, which is what enforces "a CMDR binds to
    exactly one user" (`FR-AUTH-06`) at the schema level rather than in
    application logic.
    """

    __tablename__ = "user_cmdr"

    cmdr_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("cmdr.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    bound_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    bound_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )
