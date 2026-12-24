"""Working-tree snapshot and restore for the doc-review skill.

The author model must never leave the tree half-rewritten: if a stage or an
LLM call fails, the skill restores the working tree to the snapshot it took
before the first edit. This module snapshots every Markdown file under the
project root (excluding vendored/VCS directories) so restore also removes
files the failed pass created and re-creates files it deleted.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

_EXCLUDED_DIRS = frozenset(
    {".git", ".worklog", ".pi", "node_modules", "__pycache__", ".venv", "venv"}
)


def _iter_markdown(root: Path) -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _EXCLUDED_DIRS and not d.startswith(".")
        )
        for filename in sorted(filenames):
            if filename.endswith(".md"):
                path = Path(dirpath) / filename
                found.append(path.relative_to(root).as_posix())
    return sorted(found)


@dataclass
class Checkpoint:
    """In-memory snapshot of a project's Markdown files."""

    root: Path
    _files: dict[str, bytes] = field(default_factory=dict)
    _captured: bool = False

    def capture(self) -> int:
        """Take the snapshot; returns the number of files captured."""
        self._files = {
            rel: (self.root / rel).read_bytes() for rel in _iter_markdown(self.root)
        }
        self._captured = True
        return len(self._files)

    def _require_captured(self) -> None:
        if not self._captured:
            raise RuntimeError("Checkpoint.capture() must be called first")

    def changed_paths(self) -> list[str]:
        """Paths added, removed or modified relative to the snapshot."""
        self._require_captured()
        current = set(_iter_markdown(self.root))
        changed = set(current ^ set(self._files))
        for rel, data in self._files.items():
            if rel in current and (self.root / rel).read_bytes() != data:
                changed.add(rel)
        return sorted(changed)

    def restore(self) -> list[str]:
        """Restore the snapshot, returning the paths that changed."""
        self._require_captured()
        before = self.changed_paths()
        current = set(_iter_markdown(self.root))
        for rel in sorted(current - set(self._files)):
            (self.root / rel).unlink()
        for rel, data in self._files.items():
            path = self.root / rel
            if not path.exists() or path.read_bytes() != data:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        return before
