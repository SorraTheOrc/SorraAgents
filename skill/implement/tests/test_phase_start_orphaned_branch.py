"""Regression tests: ``implement.py start`` survives an orphaned branch.

``implement.py abort`` removes the worktree directory but leaves the
``wl-<id>-<slug>`` branch behind. A later ``start`` therefore finds the tree
absent while the branch still exists, and the historical
``git worktree add --track -b <branch> …`` failed with "a branch named …
already exists", stalling ``parent``/``drive`` chains
(VC-0MXAPAGZM000M33B).

The fix reconciles the branch before registering the tree:

* no branch → create as before (no regression);
* orphaned branch with **no** unique commits → delete and recreate from the
  resolved base (the surgical abort-path fix);
* orphaned branch **ahead** of the base → re-attach the worktree so the
  crashed run's commits are never discarded;
* branch checked out in another worktree → refuse loudly instead of doing a
  silent takeover.

The integration tests run the real ``phase_start`` (real ``git`` repo, real
``git_worktree_add``/``git_worktree_attach``/``reconcile_orphaned_branch``)
and patch only the external boundaries (worklog, node_modules, signal
handlers, state file), mirroring
``test_phase_start_resume_from_worktree.py``.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement

ITEM_ID = "SA-ORPHANBR"
TITLE = "Test item"
SLUG = implement.slug_from_title(TITLE)
BRANCH = implement.branch_name_for(ITEM_ID, SLUG)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _git_out(repo: Path, *args: str) -> str:
    return _git(repo, *args).stdout.strip()


@pytest.fixture()
def git_repo(tmp_path: Path) -> Path:
    """Create a minimal git repo whose current branch is ``dev``."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("# Test repo\n")
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "test@test.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "checkout", "-b", "dev")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


def _commit_file(repo: Path, name: str = "work.txt") -> str:
    (repo / name).write_text(name)
    _git(repo, "add", name)
    _git(repo, "commit", "-m", f"add {name}")
    return _git_out(repo, "rev-parse", "HEAD")


def _expected_worktree(repo: Path) -> Path:
    return repo / implement.worktree_path_for(ITEM_ID, SLUG)


# ---------------------------------------------------------------------------
# Unit tests: reconcile_orphaned_branch
# ---------------------------------------------------------------------------


def test_no_branch_returns_none(git_repo: Path) -> None:
    """AC3: with neither worktree nor branch the historical path is unchanged."""
    result = implement.reconcile_orphaned_branch(BRANCH, "unused", "dev", str(git_repo))
    assert result["action"] == "none"
    assert result["branch"] == BRANCH


def test_orphaned_branch_without_unique_commits_is_deleted(git_repo: Path) -> None:
    """AC1 (Option A): a branch with no unique work is deleted and recreated."""
    _git(git_repo, "branch", BRANCH, "dev")
    assert implement._local_branch_tip(str(git_repo), BRANCH) is not None

    result = implement.reconcile_orphaned_branch(
        BRANCH, "unused", "dev", str(git_repo)
    )

    assert result["action"] == "deleted", result
    assert result["tip"] == _git_out(git_repo, "rev-parse", "dev")
    assert implement._local_branch_tip(str(git_repo), BRANCH) is None


def test_orphaned_branch_with_unique_commits_is_reused(git_repo: Path) -> None:
    """A crashed run's commits are preserved by re-attaching the worktree."""
    _git(git_repo, "branch", BRANCH, "dev")
    _git(git_repo, "checkout", BRANCH)
    tip = _commit_file(git_repo, "crashed-work.txt")
    _git(git_repo, "checkout", "dev")

    result = implement.reconcile_orphaned_branch(
        BRANCH, "unused", "dev", str(git_repo)
    )

    assert result["action"] == "reused", result
    assert result["ahead"] == 1
    assert result["tip"] == tip
    # The branch still exists and still points at the crash-run commit.
    assert implement._local_branch_tip(str(git_repo), BRANCH) == tip


def test_branch_checked_out_elsewhere_is_conflict(git_repo: Path) -> None:
    """A branch held by another worktree is reported, never silently taken."""
    other = git_repo.parent / "other-worktree"
    _git(git_repo, "worktree", "add", "-b", BRANCH, str(other), "dev")

    result = implement.reconcile_orphaned_branch(
        BRANCH, "unused", "dev", str(git_repo)
    )

    assert result["action"] == "conflict", result
    assert Path(result["worktree"]).resolve() == other.resolve()


# ---------------------------------------------------------------------------
# Integration tests: real phase_start
# ---------------------------------------------------------------------------


def _empty_stash_result() -> dict:
    return {
        "total_stashes": 0,
        "orphaned_stashes": [],
        "matched_stashes": [],
        "has_orphaned": False,
        "warning": None,
    }


@contextlib.contextmanager
def _patch_externals():
    """Patch ``phase_start``'s boundaries except the git worktree logic."""
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(implement, "is_code_freeze_active", return_value=False)
        )
        stack.enter_context(
            patch.object(implement, "git_status", return_value="## dev\n")
        )
        stack.enter_context(
            patch.object(implement, "git_has_dirty_files", return_value=False)
        )
        stack.enter_context(
            patch.object(
                implement, "check_orphaned_stashes",
                return_value=_empty_stash_result(),
            )
        )
        stack.enter_context(
            patch.object(
                implement, "wl_show",
                return_value={
                    "id": ITEM_ID,
                    "title": TITLE,
                    "risk": "Low",
                    "effort": "S",
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement, "_check_and_evaluate_risk_effort",
                return_value={
                    "success": True,
                    "estimates_provided": True,
                    "risk": "Low",
                    "effort": "S",
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement, "_outbound_gate",
                return_value={
                    "blocked": False,
                    "blockers": [],
                    "coordination_blockers": [],
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement, "_sync_parent_branch_locked",
                return_value={"method": "skipped", "success": True},
            )
        )
        stack.enter_context(
            patch.object(
                implement, "warn_self_referential_upstream",
                return_value={"status": "ok", "defect_count": 0},
            )
        )
        stack.enter_context(
            patch.object(
                implement, "_prepare_node_modules",
                return_value={
                    "link_created": False,
                    "shared_resolution_ok": True,
                    "shared_resolution": {
                        "applicable": False,
                        "ok": True,
                        "resolved_root": None,
                    },
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement, "_ensure_shared_build",
                return_value={"action": "not_applicable", "message": "noop"},
            )
        )
        stack.enter_context(
            patch.object(
                implement, "_ensure_nested_node_modules_symlinks",
                return_value=0,
            )
        )
        stack.enter_context(
            patch.object(implement, "_ensure_submodules", return_value=True)
        )
        stack.enter_context(patch.object(implement, "_store_signal_globals"))
        stack.enter_context(patch.object(implement, "_register_signal_handlers"))
        stack.enter_context(patch.object(implement, "write_state"))
        stack.enter_context(patch.object(implement, "wl_add_comment"))
        stack.enter_context(
            patch.object(implement, "StatusLifecycle", MagicMock())
        )
        stack.enter_context(
            patch.object(implement, "_parse_expected_dirty", return_value=())
        )
        stack.enter_context(
            patch.object(implement, "load_implement_extension", return_value=None)
        )
        yield


def test_start_deletes_orphaned_branch_and_creates_worktree(
    git_repo: Path, monkeypatch
) -> None:
    """AC1/AC2: a tree-less branch is reconciled and start succeeds."""
    _git(git_repo, "branch", BRANCH, "dev")
    expected = _expected_worktree(git_repo)

    monkeypatch.chdir(git_repo)
    with _patch_externals():
        report = implement.phase_start(ITEM_ID, json_output=True)

    assert report["success"] is True, report
    assert report["steps"]["branch_reconciliation"]["action"] == "deleted"
    assert expected.is_dir(), f"worktree was not created at {expected}"
    assert (expected / ".git").is_file()
    # The recreated branch now points at the base, not the stale tip.
    assert (
        implement._local_branch_tip(str(git_repo), BRANCH)
        == _git_out(git_repo, "rev-parse", "dev")
    )


def test_start_reuses_orphaned_branch_with_commits(
    git_repo: Path, monkeypatch
) -> None:
    """A branch ahead of the base is re-attached, preserving its commits."""
    _git(git_repo, "branch", BRANCH, "dev")
    _git(git_repo, "checkout", BRANCH)
    tip = _commit_file(git_repo, "crashed-work.txt")
    _git(git_repo, "checkout", "dev")
    expected = _expected_worktree(git_repo)

    monkeypatch.chdir(git_repo)
    with _patch_externals():
        report = implement.phase_start(ITEM_ID, json_output=True)

    assert report["success"] is True, report
    assert report["steps"]["branch_reconciliation"]["action"] == "reused"
    assert expected.is_dir()
    assert _git_out(expected, "rev-parse", "HEAD") == tip, (
        "the re-attached worktree must sit on the crashed run's commit"
    )


def test_start_creates_worktree_when_branch_absent(
    git_repo: Path, monkeypatch
) -> None:
    """AC3: no branch and no tree keeps the historical creation path."""
    expected = _expected_worktree(git_repo)

    monkeypatch.chdir(git_repo)
    with _patch_externals():
        report = implement.phase_start(ITEM_ID, json_output=True)

    assert report["success"] is True, report
    assert report["steps"]["branch_reconciliation"]["action"] == "none"
    assert expected.is_dir()
    assert (expected / ".git").is_file()


def test_start_conflict_refuses_and_reports_holder(
    git_repo: Path, monkeypatch
) -> None:
    """A branch held by another worktree makes start fail with a clear reason."""
    other = git_repo.parent / "other-worktree"
    _git(git_repo, "worktree", "add", "-b", BRANCH, str(other), "dev")

    monkeypatch.chdir(git_repo)
    with _patch_externals():
        report = implement.phase_start(ITEM_ID, json_output=True)

    assert report["success"] is False, report
    assert report.get("branch_conflict", {}).get("action") == "conflict"
    assert "already checked out" in report["message"]
    assert not _expected_worktree(git_repo).exists()
