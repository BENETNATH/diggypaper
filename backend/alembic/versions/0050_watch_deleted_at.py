"""Colonne ``deleted_at`` sur ``watches`` (spec 2026-12-20-veille-suppression-annulable §1).

Soft delete de la veille : DELETE pose ``deleted_at`` (corbeille conservée 30 jours,
purge beat quotidienne). Colonne nullable sans server_default — les watches
existantes restent actives, pas de backfill (R7).

ADD COLUMN portatif : pas de branch dialecte (même motif que 0049).

Revision ID: 0050
Revises: 0049
Create Date: 2026-12-20

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0050"
down_revision: str | Sequence[str] | None = "0049"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "watches",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("watches", "deleted_at")
