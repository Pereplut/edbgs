"""phase 6: attribution and conflicts

Creates `attribution`, `conflict` and `conflict_day` (04-DATA-MODEL.md
"Activity, missions, attribution" and the conflict tables), implementing
`FR-ATR-07`, `FR-ATR-10` and `FR-BGS-02`.

Three things worth reading before changing this:

- **`conflict` uses a partial unique index, not a plain constraint.** At most
  one *unresolved* conflict may exist per `(system, faction pair, type)`, so
  two journals reporting the same war produce one row — but the same two
  factions going to war again next month must be able to start a new one. A
  full unique constraint would forbid the second war; no constraint at all
  would let every observation create a duplicate.
- **The faction pair is ordered** (`faction_a_id < faction_b_id`), enforced
  by a check constraint. The game lists the sides in whatever order it likes
  and `conflict_day` carries the scores per side, so canonical ordering is
  what makes the pair a key rather than a coincidence.
- **`conflict_status` includes `resolved`, which the game never writes.** The
  journal reports `pending`, `active` or an empty string; empty means the
  conflict is over. `resolved` is our symbol for that absence (`D-30`).

Revision ID: c4a1f60b93e7
Revises: d7cf73e578a3
Create Date: 2026-09-09
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c4a1f60b93e7"
down_revision: str | None = "d7cf73e578a3"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

# Created once, explicitly, at the top of `upgrade`. The column definitions
# below reference them with `create_type=False`, because `op.create_table`
# would otherwise emit a second `CREATE TYPE` for the same name — three
# tables share these two enums, and the first table to be created would win
# while the second failed.
CONFLICT_TYPE = postgresql.ENUM(
    "war", "civilwar", "election", name="conflict_type", create_type=False
)
CONFLICT_STATUS = postgresql.ENUM(
    "pending", "active", "resolved", name="conflict_status", create_type=False
)


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("CREATE TYPE conflict_type AS ENUM ('war', 'civilwar', 'election')")
    op.execute("CREATE TYPE conflict_status AS ENUM ('pending', 'active', 'resolved')")

    op.create_table(
        "attribution",
        sa.Column("tick_id", sa.BigInteger(), nullable=False),
        sa.Column("system_address", sa.BigInteger(), nullable=False),
        sa.Column("faction_id", sa.BigInteger(), nullable=False),
        sa.Column("observed_delta", sa.Numeric(precision=12, scale=8), nullable=True),
        sa.Column(
            "explained_score",
            sa.Numeric(precision=16, scale=4),
            server_default="0",
            nullable=False,
        ),
        sa.Column("residual", sa.Numeric(precision=12, scale=8), nullable=True),
        sa.Column("activity_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "breakdown", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        sa.Column("model_version", sa.Integer(), nullable=False),
        sa.Column(
            "computed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "is_divergent", sa.Boolean(), server_default="false", nullable=False
        ),
        sa.Column("divergence", sa.Numeric(precision=12, scale=8), nullable=True),
        sa.ForeignKeyConstraint(
            ["faction_id"],
            ["faction.id"],
            name=op.f("fk_attribution_faction_id_faction"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["system_address"],
            ["star_system.system_address"],
            name=op.f("fk_attribution_system_address_star_system"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tick_id"],
            ["tick.id"],
            name=op.f("fk_attribution_tick_id_tick"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "tick_id", "system_address", "faction_id", name=op.f("pk_attribution")
        ),
    )
    op.create_index(
        "ix_attribution_system_faction",
        "attribution",
        ["system_address", "faction_id"],
        unique=False,
    )
    # Partial: the review page reads only the flagged rows, and they are a
    # small minority of a table that grows with every tick.
    op.create_index(
        "ix_attribution_divergent",
        "attribution",
        ["is_divergent"],
        unique=False,
        postgresql_where=sa.text("is_divergent"),
    )

    op.create_table(
        "conflict",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("system_address", sa.BigInteger(), nullable=False),
        sa.Column("type", CONFLICT_TYPE, nullable=False),
        sa.Column("faction_a_id", sa.BigInteger(), nullable=False),
        sa.Column("faction_b_id", sa.BigInteger(), nullable=False),
        sa.Column("status", CONFLICT_STATUS, nullable=False),
        sa.Column("started_tick_id", sa.BigInteger(), nullable=True),
        sa.Column("resolved_tick_id", sa.BigInteger(), nullable=True),
        sa.Column("winner_faction_id", sa.BigInteger(), nullable=True),
        sa.Column("stake_a_market_id", sa.BigInteger(), nullable=True),
        sa.Column("stake_b_market_id", sa.BigInteger(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "faction_a_id < faction_b_id", name=op.f("ck_conflict_factions_ordered")
        ),
        sa.ForeignKeyConstraint(
            ["faction_a_id"],
            ["faction.id"],
            name=op.f("fk_conflict_faction_a_id_faction"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["faction_b_id"],
            ["faction.id"],
            name=op.f("fk_conflict_faction_b_id_faction"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["resolved_tick_id"],
            ["tick.id"],
            name=op.f("fk_conflict_resolved_tick_id_tick"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["started_tick_id"],
            ["tick.id"],
            name=op.f("fk_conflict_started_tick_id_tick"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["system_address"],
            ["star_system.system_address"],
            name=op.f("fk_conflict_system_address_star_system"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["winner_faction_id"],
            ["faction.id"],
            name=op.f("fk_conflict_winner_faction_id_faction"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_conflict")),
    )
    op.create_index(
        "ix_conflict_system_status",
        "conflict",
        ["system_address", "status"],
        unique=False,
    )
    op.create_index(
        "uq_conflict_open_pair",
        "conflict",
        ["system_address", "faction_a_id", "faction_b_id", "type"],
        unique=True,
        postgresql_where=sa.text("status <> 'resolved'"),
    )

    op.create_table(
        "conflict_day",
        sa.Column("conflict_id", sa.BigInteger(), nullable=False),
        sa.Column("tick_id", sa.BigInteger(), nullable=False),
        sa.Column("score_a", sa.Integer(), nullable=False),
        sa.Column("score_b", sa.Integer(), nullable=False),
        sa.Column("status", CONFLICT_STATUS, nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "source",
            postgresql.ENUM(
                "journal", "eddn", "edsm", name="observation_source", create_type=False
            ),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["conflict_id"],
            ["conflict.id"],
            name=op.f("fk_conflict_day_conflict_id_conflict"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tick_id"],
            ["tick.id"],
            name=op.f("fk_conflict_day_tick_id_tick"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("conflict_id", "tick_id", name=op.f("pk_conflict_day")),
    )
    op.create_index(
        "ix_conflict_day_conflict_id", "conflict_day", ["conflict_id"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_conflict_day_conflict_id", table_name="conflict_day")
    op.drop_table("conflict_day")
    op.drop_index(
        "uq_conflict_open_pair",
        table_name="conflict",
        postgresql_where=sa.text("status <> 'resolved'"),
    )
    op.drop_index("ix_conflict_system_status", table_name="conflict")
    op.drop_table("conflict")
    op.drop_index(
        "ix_attribution_divergent",
        table_name="attribution",
        postgresql_where=sa.text("is_divergent"),
    )
    op.drop_index("ix_attribution_system_faction", table_name="attribution")
    op.drop_table("attribution")

    op.execute("DROP TYPE IF EXISTS conflict_status")
    op.execute("DROP TYPE IF EXISTS conflict_type")
