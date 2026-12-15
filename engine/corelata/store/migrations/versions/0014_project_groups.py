"""project.groups: the groups a project is restricted to (CRL-214)

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-15 10:00:00.000000

With `auth.groups_header` set, a project that names groups is read only by callers the sign-in
proxy puts in one of them (and by `auth.admin_groups`). `groups` is a nullable JSONB list without a
default: NULL on every existing project, read as open to everyone, as `[]` is, so nothing is
rewritten or backfilled and every existing project stays as it was. Add-only.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "project", sa.Column("groups", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("project", "groups")
