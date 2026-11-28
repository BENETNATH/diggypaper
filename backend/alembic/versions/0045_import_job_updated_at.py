"""import_jobs.updated_at: last progress of an import (stuck-import sweep).

Revision ID: 0045
Revises: 0044
Create Date: 2026-11-28

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0045"
down_revision: str | Sequence[str] | None = "0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing rows get now(): a RUNNING import gets the full grace period.
    op.add_column(
        "import_jobs",
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True
        ),
    )


def downgrade() -> None:
    op.drop_column("import_jobs", "updated_at")
