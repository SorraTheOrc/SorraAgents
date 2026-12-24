"""Focused coverage for ``_hash_build_config`` (SA-0MXYWCM6X0097BW0).

The PERF402 finding replaced the shared-tsconfig ``for``/``append`` loop in
``_hash_build_config`` with ``configs.extend(...)``. These tests pin the
behaviour that loop must preserve, independent of the surrounding cache
machinery:

* tsconfig files under **both** *root* and *shared* feed the hash (the exact
  loop under refactor — a regression that drops the shared glob changes the
  hash);
* the hash is deterministic for identical inputs;
* fail-closed cases (missing manifest, symlinked tsconfig) return ``None``.

Hermetic: throwaway temp directories only, no subprocesses, no network.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

import build_cache


def _make_tree(tmp_path: Path) -> tuple[Path, Path]:
    """A root worktree layout with the required manifests in place."""
    root = tmp_path / "root"
    shared = root / "packages" / "shared"
    shared.mkdir(parents=True)
    (root / "package.json").write_text('{"name": "root"}')
    (shared / "package.json").write_text('{"name": "shared"}')
    (root / "tsconfig.base.json").write_text("{}")
    return root, shared


def test_hash_is_deterministic_for_identical_inputs(tmp_path: Path) -> None:
    root, shared = _make_tree(tmp_path)
    assert build_cache._hash_build_config(root, shared) == build_cache._hash_build_config(
        root, shared
    )


def test_shared_tsconfig_content_changes_hash(tmp_path: Path) -> None:
    """Pins the refactored loop: the shared rglob must feed the hash."""
    root, shared = _make_tree(tmp_path)
    before = build_cache._hash_build_config(root, shared)
    (shared / "tsconfig.lib.json").write_text('{"compilerOptions": {}}')
    after = build_cache._hash_build_config(root, shared)
    assert before is not None
    assert after != before


def test_shared_tsconfig_removal_changes_hash(tmp_path: Path) -> None:
    root, shared = _make_tree(tmp_path)
    (shared / "tsconfig.base.json").write_text("{}")
    with_hash = build_cache._hash_build_config(root, shared)
    (shared / "tsconfig.base.json").unlink()
    assert with_hash != build_cache._hash_build_config(root, shared)


def test_root_tsconfig_content_changes_hash(tmp_path: Path) -> None:
    root, shared = _make_tree(tmp_path)
    before = build_cache._hash_build_config(root, shared)
    (root / "tsconfig.base.json").write_text('{"extends": "./other.json"}')
    assert before != build_cache._hash_build_config(root, shared)


def test_missing_root_manifest_fails_closed(tmp_path: Path) -> None:
    root, shared = _make_tree(tmp_path)
    (root / "package.json").unlink()
    assert build_cache._hash_build_config(root, shared) is None


def test_symlinked_shared_tsconfig_fails_closed(tmp_path: Path) -> None:
    root, shared = _make_tree(tmp_path)
    target = tmp_path / "outside.json"
    target.write_text("{}")
    (shared / "tsconfig.link.json").symlink_to(target)
    assert build_cache._hash_build_config(root, shared) is None