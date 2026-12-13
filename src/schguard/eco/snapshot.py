"""Atomic directory snapshot & SHA-256 verified rollback for .eprj3 folder projects."""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

IGNORED_DIRS = {".git", ".schguard_snapshots", ".schguard_reports", ".schguard_cache", "__pycache__", ".tmp"}


def _iter_project_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part in IGNORED_DIRS for part in rel_parts):
            continue
        files.append(p)
    return files


def compute_manifest(project_dir: Path) -> dict[str, str]:
    """Compute relative-path -> SHA-256 manifest for all tracked files in an .eprj3 folder."""
    root = project_dir.resolve()
    manifest: dict[str, str] = {}
    for file_path in _iter_project_files(root):
        rel = file_path.relative_to(root).as_posix()
        manifest[rel] = hashlib.sha256(file_path.read_bytes()).hexdigest()
    return manifest


def manifest_digest(manifest: dict[str, str]) -> str:
    """Compute a single deterministic SHA-256 digest over an entire project manifest."""
    h = hashlib.sha256()
    for rel in sorted(manifest):
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(manifest[rel].encode("ascii"))
        h.update(b"\n")
    return h.hexdigest()


@dataclass
class SnapshotDiff:
    """File-level diff between snapshot baseline and current project directory."""

    added: list[str]
    modified: list[str]
    removed: list[str]

    @property
    def is_clean(self) -> bool:
        return not (self.added or self.modified or self.removed)


class ProjectSnapshot:
    """Transactional backup of a local .eprj3 directory with cryptographic rollback verification."""

    def __init__(self, project_dir: Path, backup_root: Path | None = None) -> None:
        self.project_dir = project_dir.resolve()
        if not self.project_dir.is_dir():
            raise FileNotFoundError(f"工程目录不存在: {self.project_dir}")

        self._owns_temp = backup_root is None
        if backup_root is None:
            self._backup_dir = Path(tempfile.mkdtemp(prefix="schguard_snap_"))
        else:
            self._backup_dir = backup_root.resolve()
            self._backup_dir.mkdir(parents=True, exist_ok=True)

        self.baseline_manifest = compute_manifest(self.project_dir)
        self.baseline_digest = manifest_digest(self.baseline_manifest)

        for rel in self.baseline_manifest:
            src = self.project_dir / rel
            dst = self._backup_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    def baseline_file(self, project_file: Path) -> Path | None:
        """Return the backed-up baseline copy for `project_file`, or None if newly created."""
        try:
            rel = project_file.resolve().relative_to(self.project_dir)
        except ValueError:
            return None
        candidate = self._backup_dir / rel
        return candidate if candidate.is_file() else None

    def diff(self) -> SnapshotDiff:
        """Compare current project directory against snapshot baseline."""
        current = compute_manifest(self.project_dir)
        base = self.baseline_manifest
        added = sorted(k for k in current if k not in base)
        removed = sorted(k for k in base if k not in current)
        modified = sorted(k for k in base if k in current and current[k] != base[k])
        return SnapshotDiff(added=added, modified=modified, removed=removed)

    def restore(self) -> str:
        """Restore project directory to exact baseline state and verify SHA-256 equality."""
        current = compute_manifest(self.project_dir)
        # Remove files added after snapshot
        for rel in current:
            if rel not in self.baseline_manifest:
                target = self.project_dir / rel
                if target.exists():
                    target.unlink()

        # Restore all baseline files
        for rel in self.baseline_manifest:
            src = self._backup_dir / rel
            dst = self.project_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

        restored_manifest = compute_manifest(self.project_dir)
        restored_digest = manifest_digest(restored_manifest)
        if restored_digest != self.baseline_digest:
            raise RuntimeError(
                f"回滚校验失败: expected={self.baseline_digest}, actual={restored_digest}"
            )
        return restored_digest

    def cleanup(self) -> None:
        """Delete temporary snapshot directory if owned by this instance."""
        if self._owns_temp and self._backup_dir.exists():
            shutil.rmtree(self._backup_dir, ignore_errors=True)

    def __enter__(self) -> ProjectSnapshot:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.cleanup()
