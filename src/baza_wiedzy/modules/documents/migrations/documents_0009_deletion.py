"""documents: hard deletion of versions and documents (Phase 5 stage C, ADR-038).

Revision ID: documents_0009
Revises: documents_0008
Create Date: 2026-12-10

- doc_file_deletions: storage keys of files whose version was deleted; written in the same
  transaction as the deletion, removed once the file is gone (retried by storage-cleanup).
- doc_documents.last_version_no: the highest version number ever given, so the number of a
  deleted version is never given again. NULL for existing rows (max(version_no) is used).

Expand-only: one new table and one nullable column; 0.5.x never reads them.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "documents_0009"
down_revision: str | Sequence[str] | None = "documents_0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "doc_file_deletions",
        sa.Column("storage_key", sa.Text, nullable=False),
        sa.Column(
            "requested_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("attempts", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.PrimaryKeyConstraint("storage_key", name="pk_doc_file_deletions"),
    )
    op.add_column("doc_documents", sa.Column("last_version_no", sa.Integer, nullable=True))


def downgrade() -> None:
    raise NotImplementedError("Migrations are forward-only; restore a backup to go back.")
