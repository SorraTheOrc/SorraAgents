"""Vendored ``node_modules`` provisioning for implement and audit worktrees.

SA-0MWQZGZ83001RSO6: the audit's F3 execution worktree and merge-gate
integration worktree are fresh ``origin/dev`` checkouts. ``node_modules`` is
gitignored, so a suite that exercises a vendored pi package under
``.pi/packages/<pkg>/`` fails with ``Cannot find package …`` inside the worktree
even though the populated checkout resolves it fine.

The provisioning logic (previously private to ``implement.py``) is now shared
so the audit skill can apply the same symlink-only, fail-open contract. These
tests pin the extraction: discovery, symlink creation, submodule ordering and
the worktree-local exclude.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from shared import git_sandbox, worktree_deps

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_checkout(root: Path, vendored: tuple[str, ...] = ("pkg-a",)) -> Path:
    """Build a populated host checkout with nested vendored node_modules."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "node_modules").mkdir()
    (root / "README.md").write_text("# repo\n")
    # Heavy/irrelevant trees that discovery must prune.
    (root / ".git").mkdir()
    (root / ".worklog").mkdir()
    for name in vendored:
        pkg = root / ".pi" / "packages" / name
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text(f'{{"name": "{name}"}}\n')
        (pkg / "node_modules").mkdir()
        (pkg / "node_modules" / "dep").mkdir()
    return root


# ---------------------------------------------------------------------------
# iter_nested_node_modules
# ---------------------------------------------------------------------------


class TestIterNestedNodeModules:
    def test_yields_only_nested_candidates(self, tmp_path):
        """Root node_modules and pruned trees are never yielded."""
        root = _make_checkout(tmp_path / "checkout")
        discovered = list(worktree_deps.iter_nested_node_modules(str(root)))
        assert discovered == [(".pi/packages/pkg-a", ".pi/packages/pkg-a/node_modules")]

    def test_multiple_vendored_packages_are_all_discovered(self, tmp_path):
        root = _make_checkout(tmp_path / "checkout", vendored=("pkg-a", "pkg-b"))
        discovered = {
            rel_nm for _rel_parent, rel_nm in
            worktree_deps.iter_nested_node_modules(str(root))
        }
        assert discovered == {
            ".pi/packages/pkg-a/node_modules",
            ".pi/packages/pkg-b/node_modules",
        }

    def test_dependency_tree_is_not_descended(self, tmp_path):
        """A dependency's own nested node_modules is pruned, not yielded."""
        root = _make_checkout(tmp_path / "checkout")
        inner = root / ".pi" / "packages" / "pkg-a" / "node_modules" / "dep"
        (inner / "node_modules").mkdir()
        discovered = list(worktree_deps.iter_nested_node_modules(str(root)))
        assert discovered == [(".pi/packages/pkg-a", ".pi/packages/pkg-a/node_modules")]


# ---------------------------------------------------------------------------
# ensure_nested_node_modules_symlinks
# ---------------------------------------------------------------------------


class TestEnsureNestedNodeModulesSymlinks:
    def test_creates_symlink_pointing_at_host_checkout(self, tmp_path):
        host = _make_checkout(tmp_path / "host")
        worktree = tmp_path / "worktree"
        (worktree / ".pi" / "packages" / "pkg-a").mkdir(parents=True)

        created = worktree_deps.ensure_nested_node_modules_symlinks(
            str(worktree), str(host)
        )

        assert created == 1
        link = worktree / ".pi" / "packages" / "pkg-a" / "node_modules"
        assert link.is_symlink()
        assert link.resolve() == (host / ".pi" / "packages" / "pkg-a" / "node_modules").resolve()

    def test_is_idempotent(self, tmp_path):
        host = _make_checkout(tmp_path / "host")
        worktree = tmp_path / "worktree"
        (worktree / ".pi" / "packages" / "pkg-a").mkdir(parents=True)

        assert worktree_deps.ensure_nested_node_modules_symlinks(
            str(worktree), str(host)
        ) == 1
        assert worktree_deps.ensure_nested_node_modules_symlinks(
            str(worktree), str(host)
        ) == 0
        assert (worktree / ".pi" / "packages" / "pkg-a" / "node_modules").is_symlink()

    def test_skips_when_parent_package_absent_from_worktree(self, tmp_path):
        """Never fabricate a package directory the branch removed."""
        host = _make_checkout(tmp_path / "host")
        worktree = tmp_path / "worktree"
        worktree.mkdir()

        created = worktree_deps.ensure_nested_node_modules_symlinks(
            str(worktree), str(host)
        )
        assert created == 0
        assert not (worktree / ".pi").exists()

    def test_no_repo_root_is_a_noop(self, tmp_path):
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        assert worktree_deps.ensure_nested_node_modules_symlinks(
            str(worktree), None
        ) == 0


# ---------------------------------------------------------------------------
# Declared submodule ordering
# ---------------------------------------------------------------------------


def _write_gitmodules(root: Path, *paths: str) -> None:
    body = "".join(
        f'[submodule "{path}"]\n\tpath = {path}\n\turl = ../{path}.git\n'
        for path in paths
    )
    (root / ".gitmodules").write_text(body)


class TestDeclaredSubmodules:
    def test_reads_declared_paths(self, tmp_path):
        _make_checkout(tmp_path / "host")
        _write_gitmodules(tmp_path / "host", "core")
        assert worktree_deps.iter_declared_submodule_paths(str(tmp_path / "host")) == ("core",)

    def test_missing_gitmodules_is_empty(self, tmp_path):
        _make_checkout(tmp_path / "host")
        assert worktree_deps.iter_declared_submodule_paths(str(tmp_path / "host")) == ()

    def test_first_unpopulated_submodule_detected(self, tmp_path):
        _make_checkout(tmp_path / "host")
        paths = ("core",)
        worktree = tmp_path / "worktree"
        (worktree / "core").mkdir(parents=True)
        assert worktree_deps.first_unpopulated_submodule(
            "core/node_modules", paths, worktree
        ) == "core"

    def test_populated_submodule_is_not_unpopulated(self, tmp_path):
        _make_checkout(tmp_path / "host")
        paths = ("core",)
        worktree = tmp_path / "worktree"
        (worktree / "core").mkdir(parents=True)
        (worktree / "core" / ".git").write_text("gitdir: /nowhere\n")
        assert worktree_deps.first_unpopulated_submodule(
            "core/node_modules", paths, worktree
        ) is None

    def test_candidate_inside_unpopulated_submodule_is_skipped(self, tmp_path):
        """A symlink inside an empty gitlink would block submodule init."""
        host = _make_checkout(tmp_path / "host", vendored=("pkg-a",))
        # Add a nested node_modules inside a declared submodule in the host.
        core_pkg = host / "core" / ".pi" / "packages" / "pkg-a"
        core_pkg.mkdir(parents=True)
        (core_pkg / "node_modules").mkdir()
        _write_gitmodules(host, "core")

        worktree = tmp_path / "worktree"
        # The non-submodule candidate's parent exists (so it *is* linked) ...
        (worktree / ".pi" / "packages" / "pkg-a").mkdir(parents=True)
        # ... but the submodule directory exists and is not checked out (no .git).
        (worktree / "core" / ".pi" / "packages" / "pkg-a").mkdir(parents=True)

        created = worktree_deps.ensure_nested_node_modules_symlinks(
            str(worktree), str(host)
        )
        # The non-submodule candidate is created; the submodule one is skipped.
        assert created == 1
        assert (worktree / ".pi" / "packages" / "pkg-a" / "node_modules").is_symlink()
        assert not (
            worktree / "core" / ".pi" / "packages" / "pkg-a" / "node_modules"
        ).exists()


# ---------------------------------------------------------------------------
# Worktree-local exclude
# ---------------------------------------------------------------------------


class TestWorktreeLocalExclude:
    def test_adds_entry_idempotently(self, tmp_path):
        repo = git_sandbox.init_repo(tmp_path / "repo")
        result = worktree_deps.ensure_worktree_local_exclude_entry(
            repo, "node_modules"
        )
        assert result is True
        # Second call is a no-op.
        assert worktree_deps.ensure_worktree_local_exclude_entry(
            repo, "node_modules"
        ) is True
        exclude = repo / ".git" / "info" / "exclude"
        lines = [
            line.strip() for line in exclude.read_text().splitlines()
        ]
        assert lines.count("node_modules") == 1
