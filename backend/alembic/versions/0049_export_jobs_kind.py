"""Colonne ``kind`` sur ``export_jobs`` (spec 2026-12-17-export-xlsx-async §1).

L'export xlsx asynchrone réutilise la table ``export_jobs`` du RO-Crate ; la
colonne ``kind`` (``crate`` | ``xlsx``) distingue les deux familles de fichiers.
Les lignes existantes restent ``crate`` (server_default).

ADD COLUMN portatif : pas de branch dialecte (contrairement aux recréations de
contraintes CHECK de 0047/0048 — les tests SQLite construisent la table depuis
les métadonnées, où la colonne est déjà présente).

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-17

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0049"
down_revision: str | Sequence[str] | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "export_jobs",
        sa.Column("kind", sa.String(), nullable=False, server_default="crate"),
    )


def downgrade() -> None:
    op.drop_column("export_jobs", "kind")
