"""Test helper for `make smoke` (ADR-041), run by tests/ops/fake_tar/tar in the app container:
permanently delete the oldest unpublished version of a document that has more than one, with
the deletion service and the file purge used by the "Usuń…" button, as the local admin.
Prints only the version ID (a random identifier)."""

from __future__ import annotations

from sqlalchemy import func, select

from baza_wiedzy.cli import _cli_runtime
from baza_wiedzy.core.db.models import User
from baza_wiedzy.core.permissions.service import CurrentUser
from baza_wiedzy.modules.documents import deletion
from baza_wiedzy.modules.documents.models import Document, Version
from baza_wiedzy.modules.documents.storage import LocalStorage

rt = _cli_runtime()
try:
    with rt.session_factory() as db:
        admin = db.scalars(
            select(User).where(User.source == "local").order_by(User.created_at)
        ).first()
        assert admin is not None, "no local admin"
        several = select(Version.document_id).group_by(Version.document_id).having(func.count() > 1)
        version = db.scalars(
            select(Version)
            .join(Document, Document.id == Version.document_id)
            .where(
                Version.document_id.in_(several),
                Document.published_version_id.is_distinct_from(Version.id),
            )
            .order_by(Version.uploaded_at)
        ).first()
        assert version is not None, "no version that can be deleted"
        user = CurrentUser(
            id=admin.id, username=admin.username, display_name=admin.username, source="local",
            is_admin=True,
            permissions=frozenset({"documents.delete", "documents.read_drafts", "documents.read",
                                   "documents.edit_any", "documents.publish_any"}),
        )  # fmt: skip
        result = deletion.delete_version(
            db, user, version.document_id, version.id, confirm=str(version.version_no),
            reason="duplicate", ip=None,
        )  # fmt: skip
        db.commit()
        deletion.purge(db, LocalStorage(rt.settings.storage_dir), result.storage_keys)
        print(f"deleted version {version.id}")
finally:
    rt.close()
