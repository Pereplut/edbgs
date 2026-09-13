"""phase 1: identity and tenancy

Creates the Phase 1 tables from 04-DATA-MODEL.md "Identity and tenancy":
`user`, `cmdr`, `user_cmdr`, `squadron`, `squadron_faction`, `membership`,
`invitation`, `api_token`, `audit_log`, plus `faction` from "Galaxy
reference" because `squadron.home_faction_id` and `squadron_faction`
reference it (`FR-TEN-03`).

Two things here are not literal transcriptions of 04-DATA-MODEL.md, both
recorded in 00-OVERVIEW.md's decision log:

- `user.session_epoch` (D-17) — FR-AUTH-04 requires a password change to
  invalidate every other session, and a stateless signed cookie cannot do
  that without a counter to compare against.
- the `audit_log` append-only trigger (D-18) — 04-DATA-MODEL.md specifies
  "no UPDATE/DELETE grant", which depends on how the deployment provisions
  roles; the application connects as the owner, so the property is enforced
  in the schema instead, where it is testable.

Revision ID: 7f1c4a2b9d30
Revises: 38e0cba70d3d
Create Date: 2026-09-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "7f1c4a2b9d30"
down_revision: str | None = "38e0cba70d3d"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

ROLE_ENUM = "role"
MEMBERSHIP_STATUS_ENUM = "membership_status"
CONTRIBUTION_VISIBILITY_ENUM = "contribution_visibility"
SQUADRON_RELATION_ENUM = "squadron_relation"

# Raises on any attempt to modify or remove an audit row (`FR-AUTH-09`,
# 04-DATA-MODEL.md: "Append-only; no UPDATE/DELETE grant").
_APPEND_ONLY_FUNCTION = """
CREATE OR REPLACE FUNCTION edbgs_audit_log_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only (FR-AUTH-09): % rejected', TG_OP;
END;
$$ LANGUAGE plpgsql;
"""

_APPEND_ONLY_TRIGGER = """
CREATE TRIGGER audit_log_append_only
BEFORE UPDATE OR DELETE ON audit_log
FOR EACH ROW EXECUTE FUNCTION edbgs_audit_log_append_only();
"""


def upgrade() -> None:
    role = postgresql.ENUM("pilot", "officer", "admiral", name=ROLE_ENUM)
    membership_status = postgresql.ENUM("active", "blocked", name=MEMBERSHIP_STATUS_ENUM)
    contribution_visibility = postgresql.ENUM(
        "aggregate_only", "officers", "members", name=CONTRIBUTION_VISIBILITY_ENUM
    )
    squadron_relation = postgresql.ENUM(
        "home", "ally", "hostile", "neutral", name=SQUADRON_RELATION_ENUM
    )

    bind = op.get_bind()
    for enum_type in (role, membership_status, contribution_visibility, squadron_relation):
        enum_type.create(bind, checkfirst=True)

    op.create_table(
        "user",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column(
            "is_global_admin", sa.Boolean(), server_default="false", nullable=False
        ),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("privacy_notice_version", sa.String(length=32), nullable=True),
        sa.Column("privacy_notice_accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("session_epoch", sa.Integer(), server_default="0", nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_user")),
        sa.UniqueConstraint("email", name=op.f("uq_user_email")),
    )

    op.create_table(
        "faction",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("allegiance", sa.String(length=40), nullable=True),
        sa.Column("government", sa.String(length=40), nullable=True),
        sa.Column(
            "is_player_faction", sa.Boolean(), server_default="false", nullable=False
        ),
        sa.Column("edsm_id", sa.Integer(), nullable=True),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_faction")),
        sa.UniqueConstraint("name", name=op.f("uq_faction_name")),
    )

    op.create_table(
        "cmdr",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("fid", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=True),
        sa.Column("name_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("quarantined_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("quarantined_by", sa.BigInteger(), nullable=True),
        sa.Column("quarantine_reason", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["quarantined_by"],
            ["user.id"],
            name=op.f("fk_cmdr_quarantined_by_user"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_cmdr")),
        sa.UniqueConstraint("fid", name=op.f("uq_cmdr_fid")),
    )

    op.create_table(
        "user_cmdr",
        sa.Column("cmdr_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "bound_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("bound_by", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(
            ["cmdr_id"],
            ["cmdr.id"],
            name=op.f("fk_user_cmdr_cmdr_id_cmdr"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user.id"],
            name=op.f("fk_user_cmdr_user_id_user"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["bound_by"],
            ["user.id"],
            name=op.f("fk_user_cmdr_bound_by_user"),
            ondelete="SET NULL",
        ),
        # PK on cmdr_id alone: one CMDR, one owner (`FR-AUTH-06`).
        sa.PrimaryKeyConstraint("cmdr_id", name=op.f("pk_user_cmdr")),
    )
    op.create_index(op.f("ix_user_cmdr_user_id"), "user_cmdr", ["user_id"])

    op.create_table(
        "squadron",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("home_faction_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "contribution_visibility",
            postgresql.ENUM(
                "aggregate_only",
                "officers",
                "members",
                name=CONTRIBUTION_VISIBILITY_ENUM,
                create_type=False,
            ),
            server_default="officers",
            nullable=False,
        ),
        sa.Column(
            "settings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["home_faction_id"],
            ["faction.id"],
            name=op.f("fk_squadron_home_faction_id_faction"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_squadron")),
        sa.UniqueConstraint("slug", name=op.f("uq_squadron_slug")),
    )

    op.create_table(
        "squadron_faction",
        sa.Column("squadron_id", sa.BigInteger(), nullable=False),
        sa.Column("faction_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "relation",
            postgresql.ENUM(
                "home",
                "ally",
                "hostile",
                "neutral",
                name=SQUADRON_RELATION_ENUM,
                create_type=False,
            ),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["squadron_id"],
            ["squadron.id"],
            name=op.f("fk_squadron_faction_squadron_id_squadron"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["faction_id"],
            ["faction.id"],
            name=op.f("fk_squadron_faction_faction_id_faction"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "squadron_id", "faction_id", name=op.f("pk_squadron_faction")
        ),
    )

    op.create_table(
        "membership",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("squadron_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "role",
            postgresql.ENUM(
                "pilot", "officer", "admiral", name=ROLE_ENUM, create_type=False
            ),
            nullable=False,
        ),
        sa.Column(
            "status",
            postgresql.ENUM(
                "active", "blocked", name=MEMBERSHIP_STATUS_ENUM, create_type=False
            ),
            server_default="active",
            nullable=False,
        ),
        sa.Column("granted_by", sa.BigInteger(), nullable=True),
        sa.Column(
            "granted_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("blocked_by", sa.BigInteger(), nullable=True),
        sa.Column("blocked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user.id"],
            name=op.f("fk_membership_user_id_user"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["squadron_id"],
            ["squadron.id"],
            name=op.f("fk_membership_squadron_id_squadron"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["granted_by"],
            ["user.id"],
            name=op.f("fk_membership_granted_by_user"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["blocked_by"],
            ["user.id"],
            name=op.f("fk_membership_blocked_by_user"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("user_id", "squadron_id", name=op.f("pk_membership")),
    )

    op.create_table(
        "invitation",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("squadron_id", sa.BigInteger(), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column(
            "role",
            postgresql.ENUM(
                "pilot", "officer", "admiral", name=ROLE_ENUM, create_type=False
            ),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("accepted_user_id", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(
            ["squadron_id"],
            ["squadron.id"],
            name=op.f("fk_invitation_squadron_id_squadron"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["user.id"],
            name=op.f("fk_invitation_created_by_user"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["accepted_user_id"],
            ["user.id"],
            name=op.f("fk_invitation_accepted_user_id_user"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invitation")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_invitation_token_hash")),
    )
    op.create_index(
        "ix_invitation_squadron_id_created_at",
        "invitation",
        ["squadron_id", "created_at"],
    )

    op.create_table(
        "api_token",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["user.id"],
            name=op.f("fk_api_token_user_id_user"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_token")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_api_token_token_hash")),
    )
    op.create_index(
        "ix_api_token_user_id_created_at", "api_token", ["user_id", "created_at"]
    )

    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("actor_user_id", sa.BigInteger(), nullable=True),
        sa.Column("squadron_id", sa.BigInteger(), nullable=True),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("target_type", sa.String(length=64), nullable=False),
        sa.Column("target_id", sa.Text(), nullable=True),
        sa.Column("before", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("after", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("ip", postgresql.INET(), nullable=True),
        sa.Column(
            "at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["user.id"],
            name=op.f("fk_audit_log_actor_user_id_user"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["squadron_id"],
            ["squadron.id"],
            name=op.f("fk_audit_log_squadron_id_squadron"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_log")),
    )
    op.create_index("ix_audit_log_squadron_id_at", "audit_log", ["squadron_id", "at"])
    op.create_index(
        "ix_audit_log_actor_user_id_at", "audit_log", ["actor_user_id", "at"]
    )

    op.execute(_APPEND_ONLY_FUNCTION)
    op.execute(_APPEND_ONLY_TRIGGER)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log")
    op.execute("DROP FUNCTION IF EXISTS edbgs_audit_log_append_only()")

    op.drop_index("ix_audit_log_actor_user_id_at", table_name="audit_log")
    op.drop_index("ix_audit_log_squadron_id_at", table_name="audit_log")
    op.drop_table("audit_log")

    op.drop_index("ix_api_token_user_id_created_at", table_name="api_token")
    op.drop_table("api_token")

    op.drop_index("ix_invitation_squadron_id_created_at", table_name="invitation")
    op.drop_table("invitation")

    op.drop_table("membership")
    op.drop_table("squadron_faction")
    op.drop_table("squadron")

    op.drop_index(op.f("ix_user_cmdr_user_id"), table_name="user_cmdr")
    op.drop_table("user_cmdr")

    op.drop_table("cmdr")
    op.drop_table("faction")
    op.drop_table("user")

    bind = op.get_bind()
    for enum_name in (
        SQUADRON_RELATION_ENUM,
        CONTRIBUTION_VISIBILITY_ENUM,
        MEMBERSHIP_STATUS_ENUM,
        ROLE_ENUM,
    ):
        postgresql.ENUM(name=enum_name).drop(bind, checkfirst=True)
