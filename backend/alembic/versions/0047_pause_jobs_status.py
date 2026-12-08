"""Pause/resume des tâches par LEAD (spec 2026-12-08-pause-reprise-jobs).

- Statut 'PAUSED' ajouté aux CHECK de import_jobs.status, inference_jobs.status
  et benchmark_runs.status (enums stockés en VARCHAR + CHECK nommée, cf. 0002).
- import_jobs.resume_json JSONB NULL — paramètres exacts du task d'origine,
  écrits à la création de la ligne ; le resume les rejoue (même ligne).
  NULL = job non rejouable (crate/connector, legacy).

Revision ID: 0047
Revises: 0046
Create Date: 2026-12-08

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0047"
down_revision: str | Sequence[str] | None = "0046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Portable JSON: plain JSON (SQLite), JSONB on PostgreSQL (cf. 0042).
JSONB = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")

STATUS_LEGACY = "('PENDING', 'RUNNING', 'COMPLETED', 'FAILED')"
STATUS_WITH_PAUSED = "('PENDING', 'RUNNING', 'COMPLETED', 'FAILED', 'PAUSED')"
# Contraintes CHECK nommées par SQLAlchemy (_enum, create_constraint=True) :
# le nom est la concatenation minuscule table+colonne (vérifié par DDL).
_STATUS_CHECKS = (
    ("import_jobs", "importjobstatus"),
    ("inference_jobs", "inferencejobstatus"),
    ("benchmark_runs", "benchmarkstatus"),
)


def _recreate_status_checks(with_paused: bool) -> None:
    condition = STATUS_WITH_PAUSED if with_paused else STATUS_LEGACY
    # 0039/0002: sur SQLite la CHECK est une contrainte de table → batch
    # (recreate) ; sur PostgreSQL, drop/create direct.
    dialect = op.get_bind().dialect.name
    for table, constraint in _STATUS_CHECKS:
        if dialect == "postgresql":
            op.drop_constraint(constraint, table, type_="check")
            op.create_check_constraint(constraint, table, f"status IN {condition}")
        else:
            with op.batch_alter_table(table) as batch_op:
                batch_op.drop_constraint(constraint, type_="check")
                batch_op.create_check_constraint(constraint, f"status IN {condition}")


def upgrade() -> None:
    _recreate_status_checks(with_paused=True)
    op.add_column("import_jobs", sa.Column("resume_json", JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column("import_jobs", "resume_json")
    _recreate_status_checks(with_paused=False)
