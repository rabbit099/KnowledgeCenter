"""documents: version notes and the time of the last metadata change (Phase 5 stage A, ADR-036).

Revision ID: documents_0007
Revises: documents_0006
Create Date: 2026-12-07

- doc_versions.note: an optional short note typed with a new version ("what changed"); shown on
  the document page to people who see the version history, never logged or audited.
- doc_documents.metadata_changed_at: set when the title or the description is edited; search
  compares it with srch_documents.indexed_at to find index rows with an old title (search-check,
  worker start).

Expand-only: two nullable columns, NULL for every existing row; 0.5.x never reads them.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "documents_0007"
down_revision: str | Sequence[str] | None = "documents_0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("doc_versions", sa.Column("note", sa.Text, nullable=True))
    op.add_column(
        "doc_documents",
        sa.Column("metadata_changed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    raise NotImplementedError("Migrations are forward-only; restore a backup to go back.")
