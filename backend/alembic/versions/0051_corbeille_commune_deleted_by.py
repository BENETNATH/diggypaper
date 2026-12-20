"""Corbeille commune : ``deleted_by`` partout + soft delete models/gold/benchmarks.

Spéc 2026-12-20-corbeille-commune-generalisation §1. Cumulatif (tête 0050) :

- ``watches.deleted_by`` (``deleted_at`` existe déjà via 0050) — « Supprimé par X ».
- ``deleted_at`` + ``deleted_by`` sur ``model_registry``, ``gold_articles``,
  ``benchmark_runs`` — mêmes colonnes nullables sans server_default (R12 : pas
  de backfill, les lignes existantes restent actives/vivantes).
- L'index unique gold (search_id, article_id) devient PARTIEL
  (``WHERE deleted_at IS NULL``, R7) : une référence soft-deleted n'occupe plus
  la contrainte ; le restore par-dessus un jumeau actif sera refusé (409).

FK ``deleted_by`` → ``users.id`` ON DELETE SET NULL : la purge admin d'un user
anonymise la trace sans la faire disparaître.

ADD COLUMN portatif (même motif que 0050) ; l'index partiel porte
``postgresql_where`` ET ``sqlite_where`` (tests sur SQLite).

Revision ID: 0051
Revises: 0050
Create Date: 2026-12-20

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0051"
down_revision: str | Sequence[str] | None = "0050"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GOLD_INDEX = "uq_gold_articles_search_article"
_GOLD_TABLES = ("model_registry", "gold_articles", "benchmark_runs")


def _deleted_by_column() -> sa.Column:
    return sa.Column(
        "deleted_by",
        sa.Uuid(),
        sa.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )


def upgrade() -> None:
    op.add_column("watches", _deleted_by_column())
    for table in _GOLD_TABLES:
        op.add_column(table, sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
        op.add_column(table, _deleted_by_column())
    # Index unique gold → partiel : seules les lignes vivantes sont contraintes (R7).
    op.drop_index(_GOLD_INDEX, table_name="gold_articles")
    op.create_index(
        _GOLD_INDEX,
        "gold_articles",
        ["search_id", "article_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
        sqlite_where=sa.text("deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index(_GOLD_INDEX, table_name="gold_articles")
    # Symétrique : index unique COMPLET (comportement d'avant la corbeille).
    op.create_index(_GOLD_INDEX, "gold_articles", ["search_id", "article_id"], unique=True)
    for table in _GOLD_TABLES:
        op.drop_column(table, "deleted_at")
        op.drop_column(table, "deleted_by")
    op.drop_column("watches", "deleted_by")
