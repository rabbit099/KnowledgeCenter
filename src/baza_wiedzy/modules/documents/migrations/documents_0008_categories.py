"""documents: flat categories and their assignment to documents (Phase 5 stage B, ADR-037).

Revision ID: documents_0008
Revises: documents_0007
Create Date: 2026-12-10

- doc_categories: name as typed (trimmed, at most 60 characters) and name_key, the name folded
  for uniqueness (lower case, Polish letters without diacritics, single spaces), unique.
- doc_document_categories: (document_id, category_id), both ON DELETE CASCADE; an index
  (category_id, document_id) for the category filter and facet of search.

Expand-only: two new tables; 0.5.x never reads them. No reindex: search reads the categories
live from these tables (search_scope), nothing is copied into its index.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision: str = "documents_0008"
down_revision: str | Sequence[str] | None = "documents_0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = pg.UUID(as_uuid=True)
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "doc_categories",
        sa.Column("id", UUID, server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("name_key", sa.Text, nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id", name="pk_doc_categories"),
        sa.UniqueConstraint("name_key", name="uq_doc_categories_name_key"),
    )
    op.create_table(
        "doc_document_categories",
        sa.Column("document_id", UUID, nullable=False),
        sa.Column("category_id", UUID, nullable=False),
        sa.Column("assigned_at", TS, nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("document_id", "category_id", name="pk_doc_document_categories"),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["doc_documents.id"],
            name="fk_doc_document_categories_document_id_doc_documents",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["doc_categories.id"],
            name="fk_doc_document_categories_category_id_doc_categories",
            ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_doc_document_categories_category_id_document_id",
        "doc_document_categories",
        ["category_id", "document_id"],
    )


def downgrade() -> None:
    raise NotImplementedError("Migrations are forward-only; restore a backup to go back.")
