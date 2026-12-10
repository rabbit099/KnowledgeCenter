"""Local file storage on the `storage` volume (/data/storage).

Originals: originals/<aa>/<bb>/<uuid>, written once and made read-only (originals are
immutable). Uploads are first written to .incoming/ on the SAME volume and moved with an atomic
rename, so a crash never leaves a half-written original. Orphaned incoming files (crash during
an upload) are removed when older than an hour.

Deletion (Phase 5 stage C, ADR-038): an original is removed only together with its version
(hard delete); `remove` takes every file of a key (original and derived files) and is
idempotent. Originals that no version refers to (a failed removal, a crash between storing a
file and committing its version) are found by `original_keys` and storage-cleanup.

Derived files (Phase 5 stage D, ADR-039): page previews of a PDF version in
derived/<aa>/<bb>/<key>/page-NNNN.webp, keyed by the storage key of the version's original
(one key per version). They are rendered into a temporary directory on the same volume and
moved into place with one rename (`install_preview`), so a page set is complete or absent.
`remove` takes them together with the original; directories that no version refers to are
found by `derived_keys`.
"""

from __future__ import annotations

import os
import shutil
import time
import uuid
from pathlib import Path

INCOMING = ".incoming"
ORIGINALS = "originals"
DERIVED = "derived"
PAGE_NAME = "page-{:04d}.webp"


class LocalStorage:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def incoming_path(self) -> Path:
        directory = self.root / INCOMING
        directory.mkdir(parents=True, exist_ok=True, mode=0o750)
        return directory / f"{uuid.uuid4().hex}.part"

    def original_path(self, key: str) -> Path:
        uuid.UUID(hex=key)  # the key is always a generated UUID, never user input
        return self.root / ORIGINALS / key[:2] / key[2:4] / key

    def store(self, incoming: Path) -> str:
        """Move an incoming file to its final, read-only place; return the storage key."""
        key = uuid.uuid4().hex
        target = self.original_path(key)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        os.chmod(incoming, 0o440)
        os.replace(incoming, target)  # atomic on the same file system
        return key

    def derived_dir(self, key: str) -> Path:
        uuid.UUID(hex=key)
        return self.root / DERIVED / key[:2] / key[2:4] / key

    def preview_page(self, key: str, number: int) -> Path:
        """Page `number` (1-based) of the preview of a version."""
        return self.derived_dir(key) / PAGE_NAME.format(number)

    def install_preview(self, key: str, rendered: Path) -> None:
        """Move a directory of rendered pages into place, replacing an older preview. The
        caller holds the lock of the version row, so a deletion cannot run in between."""
        target = self.derived_dir(key)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        if target.exists():
            shutil.rmtree(target)
        os.replace(rendered, target)

    def paths_of(self, key: str) -> list[Path]:
        """Every file and directory stored for a key: the original and its derived files."""
        return [self.original_path(key), self.derived_dir(key)]

    def remove(self, key: str) -> int:
        """Remove every file of a key; idempotent (a missing file is not an error). Returns the
        number of files removed; OSError propagates (the caller keeps the deletion row)."""
        removed = 0
        for path in self.paths_of(key):
            try:
                if path.is_dir():
                    files = sum(1 for p in path.iterdir() if p.is_file())
                    shutil.rmtree(path)
                    removed += files
                else:
                    path.unlink()
                    removed += 1
            except FileNotFoundError:
                continue
        return removed

    def original_keys(self, older_than_seconds: int) -> list[str]:
        """Keys of stored originals older than the limit (for the orphan check)."""
        root = self.root / ORIGINALS
        if not root.is_dir():
            return []
        limit = time.time() - older_than_seconds
        keys: list[str] = []
        for path in root.glob("*/*/*"):
            try:
                uuid.UUID(hex=path.name)
                if path.is_file() and path.stat().st_mtime < limit:
                    keys.append(path.name)
            except (ValueError, FileNotFoundError):
                continue
        return keys

    def derived_keys(self, older_than_seconds: int) -> list[str]:
        """Keys of derived directories older than the limit (for the orphan check)."""
        root = self.root / DERIVED
        if not root.is_dir():
            return []
        limit = time.time() - older_than_seconds
        keys: list[str] = []
        for path in root.glob("*/*/*"):
            try:
                uuid.UUID(hex=path.name)
                if path.is_dir() and path.stat().st_mtime < limit:
                    keys.append(path.name)
            except (ValueError, FileNotFoundError):
                continue
        return keys

    def cleanup_incoming(self, older_than_seconds: int = 3600) -> int:
        directory = self.root / INCOMING
        if not directory.is_dir():
            return 0
        limit = time.time() - older_than_seconds
        removed = 0
        for item in directory.iterdir():
            try:
                if item.is_file() and item.stat().st_mtime < limit:
                    item.unlink()
                    removed += 1
            except FileNotFoundError:
                continue
        return removed


def get_storage(state: object) -> LocalStorage:
    """The storage of this application instance (created on first use, kept on app.state)."""
    storage = getattr(state, "documents_storage", None)
    if storage is None:
        storage = LocalStorage(state.settings.storage_dir)  # type: ignore[attr-defined]
        state.documents_storage = storage  # type: ignore[attr-defined]
    return storage
