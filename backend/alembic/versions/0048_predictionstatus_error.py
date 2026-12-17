"""Statut ERROR des prédictions (spec 2026-12-17-fix-export-32k-et-statut-erreur §1).

La contrainte CHECK ``predictionstatus`` sur ``article_predictions`` (créée par 0001
avec 3 valeurs) doit accepter la 4e valeur du modèle, ``PredictionStatus.ERROR`` :
sans elle, écrire une prédiction ERROR (article au JSON invalide — le job doit
continuer) lève une CheckViolationError → rollback de session → la tâche Celery meurt
et le job reste RUNNING (zombie).

Ne court que sur Postgres : les tests SQLite construisent la table depuis les
métadonnées, où la contrainte dérivée de ``_enum`` contient déjà les 4 valeurs — le
fake-op test n'ouvre aucune base, pas de branch dialecte nécessaire.

downgrade = recréation à 3 valeurs : elle échouera si des lignes ERROR existent —
volontaire (pas de suppression de données en downgrade).

Revision ID: 0048
Revises: 0047
Create Date: 2026-12-17

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0048"
down_revision: str | Sequence[str] | None = "0047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_WITH_ERROR = "('AUTO_ACCEPTED', 'AUTO_REJECTED', 'NEEDS_HUMAN_REVIEW', 'ERROR')"
_LEGACY = "('AUTO_ACCEPTED', 'AUTO_REJECTED', 'NEEDS_HUMAN_REVIEW')"


def _recreate(values: str) -> None:
    # Même nom que la contrainte de 0001 (vérifié en staging via pg_constraint :
    # nom `predictionstatus`, type check — contrainte, pas index).
    op.drop_constraint("predictionstatus", "article_predictions", type_="check")
    op.create_check_constraint("predictionstatus", "article_predictions", f"status IN {values}")


def upgrade() -> None:
    _recreate(_WITH_ERROR)


def downgrade() -> None:
    _recreate(_LEGACY)
