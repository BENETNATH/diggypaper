"""model_registry.api_key_hash: lock identity for the per-key OPENAI_API lock.

spec 2026-12-01-parallelisme-par-lead — the same API key is never tapped in
parallel while distinct keys (distinct leads) stay parallel. The column holds
the sha256 hex of the plaintext key (the ciphertext is NOT: GCM nonces are
random). NOT unique: one key can serve several model entries.

Existing OPENAI_API rows are backfilled (decrypt → hash). Corrupted
ciphertexts are left NULL — a job for such a model fails early anyway.

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-01

"""

from collections.abc import Sequence

import sqlalchemy as sa
from cryptography.exceptions import InvalidTag

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0046"
down_revision: str | Sequence[str] | None = "0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _backfill(conn) -> None:
    """Hash the encrypted keys of the existing OPENAI_API rows."""
    import hashlib

    from app.core.crypto import decrypt_secret

    rows = conn.execute(
        sa.text("SELECT id, api_key_enc FROM model_registry WHERE api_key_enc IS NOT NULL")
    ).fetchall()
    for row_id, enc in rows:
        try:
            plain = decrypt_secret(bytes(enc))
        except (ValueError, InvalidTag):
            continue  # corrupted ciphertext: NULL, the job fails early instead
        conn.execute(
            sa.text("UPDATE model_registry SET api_key_hash = :h WHERE id = :id"),
            {"h": hashlib.sha256(plain.encode("utf-8")).hexdigest(), "id": row_id},
        )


def upgrade() -> None:
    op.add_column("model_registry", sa.Column("api_key_hash", sa.String(length=64), nullable=True))
    # Non-unique on purpose: one key can serve several model entries.
    op.create_index("ix_model_registry_api_key_hash", "model_registry", ["api_key_hash"])
    _backfill(op.get_context().connection)


def downgrade() -> None:
    op.drop_index("ix_model_registry_api_key_hash", table_name="model_registry")
    op.drop_column("model_registry", "api_key_hash")
