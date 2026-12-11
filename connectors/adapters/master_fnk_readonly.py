"""Read-only adapter for an explicitly mounted Master FNK project snapshot.

This adapter never opens the FNK vault, reads credentials, executes commands,
or mutates the source tree. Supply a trusted local checkout/snapshot root.
"""
from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Iterable

from ..interfaces import Resource, ResourceContent

_DEFAULT_EXCLUDED = {
    ".git", ".github", ".venv", "venv", "__pycache__", "node_modules",
    "vault", "vault.enc", "secrets", "credentials", "private", ".env",
}
_SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore"}
_MAX_READ_BYTES = 2 * 1024 * 1024


class MasterFNKReadOnlyAdapter:
    """Expose safe project files from a local Master FNK checkout as read-only data."""

    def __init__(self, root: str | Path, *, max_read_bytes: int = _MAX_READ_BYTES,
                 excluded_names: Iterable[str] = ()) -> None:
        self.root = Path(root).expanduser().resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("Master FNK root must be a directory")
        if max_read_bytes < 1:
            raise ValueError("max_read_bytes must be positive")
        self.max_read_bytes = min(int(max_read_bytes), _MAX_READ_BYTES)
        self.excluded_names = _DEFAULT_EXCLUDED | {x.lower() for x in excluded_names}

    def discover(self) -> list[Resource]:
        return self.list_resources()

    def list_resources(self, parent_id: str | None = None) -> list[Resource]:
        parent = self._resolve(parent_id or "")
        if not parent.is_dir():
            raise NotADirectoryError(parent_id)
        resources: list[Resource] = []
        for item in sorted(parent.iterdir(), key=lambda p: p.name.lower()):
            if item.is_symlink() or self._is_excluded(item):
                continue
            if not (item.is_dir() or item.is_file()):
                continue
            rel = item.relative_to(self.root).as_posix()
            metadata = {}
            if item.is_file():
                try:
                    metadata["size"] = item.stat().st_size
                except OSError:
                    continue
            resources.append(Resource(rel, item.name, "directory" if item.is_dir() else "file", metadata))
        return resources

    def read_resource(self, resource_id: str) -> ResourceContent:
        path = self._resolve(resource_id)
        if path == self.root or not path.is_file() or self._is_excluded(path):
            raise PermissionError("Resource is not an allowed regular project file")
        size = path.stat().st_size
        if size > self.max_read_bytes:
            raise ValueError(f"Resource exceeds {self.max_read_bytes} byte read limit")
        data = path.read_bytes()
        return ResourceContent(
            resource_id=path.relative_to(self.root).as_posix(),
            content=data,
            media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            metadata={"size": len(data), "read_only": True},
        )

    def _resolve(self, resource_id: str) -> Path:
        raw = self.root / resource_id
        # Reject symlink components before resolve() erases their identity.
        current = self.root
        for part in Path(resource_id).parts:
            if part in ("", "."):
                continue
            if part == "..":
                raise PermissionError("Path traversal is not allowed")
            current = current / part
            if current.is_symlink():
                raise PermissionError("Symbolic links are not readable")
        candidate = raw.resolve(strict=True)
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise PermissionError("Path escapes the configured Master FNK root") from exc
        return candidate

    def _is_excluded(self, path: Path) -> bool:
        if any(part.lower() in self.excluded_names for part in path.relative_to(self.root).parts):
            return True
        if path.suffix.lower() in _SENSITIVE_SUFFIXES:
            return True
        if path.name.lower().startswith((".env", "id_rsa", "id_ed25519")):
            return True
        return False
