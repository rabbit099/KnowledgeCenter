"""Local file storage on the `storage` volume (/data/storage).

Originals: originals/<aa>/<bb>/<uuid>, written once and made read-only (originals are
immutable). Uploads are first written to .incoming/ on the SAME volume and moved with an atomic
rename, so a crash never leaves a half-written original. Orphaned incoming files (crash during
an upload) are removed when older than an hour.

Deletion (Phase 5 stage C, ADR-038): an original is removed only together with its version
(hard delete); `remove` takes every file of a key (original and derived files) and is
idempotent. Originals that no version refers to (a failed removal, a crash between storing a
file and committing its version) are found by `original_keys` and storage-cleanup.
"""

from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

INCOMING = ".incoming"
ORIGINALS = "originals"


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

    def paths_of(self, key: str) -> list[Path]:
        """Every file stored for a key: the original and its derived files (none yet; previews
        come in Phase 5 stage D and are added here, so deletion removes them too)."""
        return [self.original_path(key)]

    def remove(self, key: str) -> int:
        """Remove every file of a key; idempotent (a missing file is not an error). Returns the
        number of files removed; OSError propagates (the caller keeps the deletion row)."""
        removed = 0
        for path in self.paths_of(key):
            try:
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
