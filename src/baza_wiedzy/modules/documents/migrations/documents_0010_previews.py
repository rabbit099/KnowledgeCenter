"""documents: page previews of PDF versions (Phase 5 stage D, ADR-039).

Revision ID: documents_0010
Revises: documents_0009
Create Date: 2026-12-10

doc_versions:
- preview_status: NULL (no preview asked for: not a PDF, or PREVIEW_AUTO was off), 'pending',
  'ready', 'failed' (damaged file, limits), 'skipped' (password protected);
- preview_pages: number of pages rendered;
- preview_truncated: the PDF has more pages than PREVIEW_MAX_PAGES (only the first are shown);
- preview_error: readable message (English gettext id) for failed and skipped.

Expand-only: nullable columns and a check constraint that NULL satisfies; 0.5.x never reads
them. Existing PDF versions get previews with `baza-wiedzy previews --missing`.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "documents_0010"
down_revision: str | Sequence[str] | None = "documents_0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = "('pending', 'ready', 'failed', 'skipped')"


def upgrade() -> None:
    op.add_column("doc_versions", sa.Column("preview_status", sa.Text, nullable=True))
    op.add_column("doc_versions", sa.Column("preview_pages", sa.Integer, nullable=True))
    op.add_column("doc_versions", sa.Column("preview_truncated", sa.Boolean, nullable=True))
    op.add_column("doc_versions", sa.Column("preview_error", sa.Text, nullable=True))
    op.create_check_constraint(
        "ck_doc_versions_preview_status", "doc_versions", f"preview_status IN {STATES}"
    )


def downgrade() -> None:
    raise NotImplementedError("Migrations are forward-only; restore a backup to go back.")
