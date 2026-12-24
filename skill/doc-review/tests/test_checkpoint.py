"""Tests for the working-tree checkpoint used to keep failures atomic."""

from __future__ import annotations

from pathlib import Path

from checkpoint import Checkpoint
from doc_review_fixtures import write


def test_restore_reverts_modifications_and_creations(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Before\n")
    write(tmp_path, "docs/remove.md", "# Removed\n")
    write(tmp_path, "notes.txt", "non-markdown stays untouched\n")

    checkpoint = Checkpoint(tmp_path)
    captured = checkpoint.capture()
    assert captured == 2

    (tmp_path / "README.md").write_text("# After\n", encoding="utf-8")
    (tmp_path / "docs/remove.md").unlink()
    write(tmp_path, "docs/new.md", "# New\n")
    (tmp_path / "notes.txt").write_text("changed\n", encoding="utf-8")

    assert checkpoint.changed_paths() == [
        "README.md",
        "docs/new.md",
        "docs/remove.md",
    ]
    restored = checkpoint.restore()

    assert set(restored) == {"README.md", "docs/new.md", "docs/remove.md"}
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == "# Before\n"
    assert (tmp_path / "docs/remove.md").read_text(encoding="utf-8") == "# Removed\n"
    assert not (tmp_path / "docs/new.md").exists()
    # Non-markdown files are out of scope and untouched.
    assert (tmp_path / "notes.txt").read_text(encoding="utf-8") == "changed\n"
    assert checkpoint.changed_paths() == []


def test_vendored_directories_are_excluded(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Hub\n")
    write(tmp_path, "node_modules/pkg/README.md", "# Vendored\n")

    checkpoint = Checkpoint(tmp_path)
    assert checkpoint.capture() == 1
