"""embedding model and summary provenance

Revision ID: e7e9c6188ce1
Revises: af4ecdd684ce
Create Date: 2026-12-02 22:14:04.142577

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7e9c6188ce1"
down_revision: str | Sequence[str] | None = "af4ecdd684ce"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# Every vector stored so far came from MiniLM (the only model Pulse has used).
MINILM = "sentence-transformers/all-MiniLM-L6-v2"


def upgrade() -> None:
    """Upgrade schema."""
    # All nullable, so adding them is instant and safe on existing rows.
    op.add_column("articles", sa.Column("embedding_model", sa.String(), nullable=True))
    op.add_column("events", sa.Column("summary_prompt_version", sa.String(), nullable=True))
    op.add_column("events", sa.Column("summary_model", sa.String(), nullable=True))
    # Backfill: label the existing vectors with the model that made them.
    op.execute(
        sa.text("UPDATE articles SET embedding_model = :m WHERE embedding IS NOT NULL").bindparams(
            m=MINILM
        )
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("events", "summary_model")
    op.drop_column("events", "summary_prompt_version")
    op.drop_column("articles", "embedding_model")
