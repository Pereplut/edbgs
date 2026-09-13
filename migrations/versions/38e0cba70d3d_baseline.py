"""baseline

Implements NFR-OPS-01 (schema migrations are part of the deployable unit).

Intentionally empty: 04-DATA-MODEL.md defines no tables for Phase 0 (the
first tables — `user`, `cmdr`, `squadron`, etc. — belong to Phase 1,
identity and tenancy, per 06-PLAN.md). This revision exists so `alembic
upgrade head` / `alembic downgrade base` has something real to apply and
roll back, establishing the migration chain before any schema exists.

Revision ID: 38e0cba70d3d
Revises:
Create Date: 2026-09-05 11:07:14.483253
"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "38e0cba70d3d"
down_revision: str | None = None
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    """No-op: Phase 0 baseline, no tables defined yet."""


def downgrade() -> None:
    """No-op: Phase 0 baseline, no tables defined yet."""
