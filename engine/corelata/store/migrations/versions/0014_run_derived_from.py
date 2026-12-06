"""run.derived_from_run_id: checks of reports an analyst edited after delivery (CRL-168)

Revision ID: 0014
Revises: 0012
Create Date: 2026-12-06 10:00:00.000000

An analyst edits a delivered report in Word and uploads it again; a check of the edited report
names the run that delivered it, so the engine can carry over the evidence, quotes and review
marks of every sentence left as it was and audit only the analyst's. `derived_from_run_id` is a
nullable column without a default, NULL on every existing run, so nothing is rewritten or
backfilled. Its foreign key is ON DELETE SET NULL, like `parent_run_id`: the check keeps its own
trace (the delivered claims it carried are in its report) when the delivered run goes.
Add-only.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("run", sa.Column("derived_from_run_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "run_derived_from_run_id_fkey",
        "run",
        "run",
        ["derived_from_run_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint("run_derived_from_run_id_fkey", "run", type_="foreignkey")
    op.drop_column("run", "derived_from_run_id")
