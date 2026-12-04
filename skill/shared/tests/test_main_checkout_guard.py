"""Tests for the shared main-checkout dev-commit guard (SA-0MWM8XZNI0028SRU).

The predicate is the Python half of the policy implemented by
``.githooks/pre-commit`` (the shell half lives in
``tests/test_pre_commit_main_checkout_guard.py``). It must:

- refuse a commit on ``dev`` in the **main checkout**;
- allow a commit in a **linked worktree** (a distinct git-dir);
- allow a commit on a **feature branch** in the main checkout;
- allow a commit on a **detached HEAD** (mid-rebase, a verification checkout);
- allow a commit when the deliberate operator override is set;
- **fail open** when the checkout state cannot be determined (a bare dir).

Every case runs against a real git repository built with
``skill.shared.git_sandbox`` (never the live checkout).
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
for candidate in (REPO_ROOT, REPO_ROOT / "skill"):
    if str(candidate) in sys.path:
        sys.path.remove(str(candidate))
    sys.path.insert(0, str(candidate))

from shared import git_sandbox as gs
from shared.main_checkout_guard import (
    OVERRIDE_ENV,
    current_branch,
    main_checkout_dev_commit_refusal,
    override_requested,
)


def _commit(repo: Path, filename: str, content: str, msg: str) -> str:
    path = repo / filename
    path.write_text(content, encoding="utf-8")
    gs.run_git(repo, ["add", filename], check=True)
    gs.run_git(repo, ["commit", "-q", "-m", msg], check=True)
    return gs.run_git(repo, ["rev-parse", "HEAD"], check=True).stdout.strip()


def _repo_on_dev(tmp_path: Path) -> Path:
    repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
    _commit(repo, "README.md", "seed\n", "seed")
    return repo


# ── override detection ──────────────────────────────────────────────────────

def test_override_requested_accepts_truthy_values() -> None:
    for value in ("1", "true", "TRUE", "yes", "on"):
        assert override_requested({OVERRIDE_ENV: value}), value


def test_override_requested_rejects_absent_or_falsey() -> None:
    assert not override_requested({})
    assert not override_requested({OVERRIDE_ENV: ""})
    assert not override_requested({OVERRIDE_ENV: "0"})
    assert not override_requested({OVERRIDE_ENV: "no"})


def test_override_env_name_is_the_documented_one() -> None:
    assert OVERRIDE_ENV == "ALLOW_MAIN_CHECKOUT_DEV_COMMIT"


# ── refusal policy ─────────────────────────────────────────────────────────

def test_refuses_on_dev_in_the_main_checkout(tmp_path: Path) -> None:
    repo = _repo_on_dev(tmp_path)

    refusal = main_checkout_dev_commit_refusal(repo, env={})

    assert refusal is not None
    assert "main checkout" in refusal
    assert "ALLOW_MAIN_CHECKOUT_DEV_COMMIT=1" in refusal
    assert "reconcile-unpushed-dev.sh" in refusal


def test_allows_a_feature_branch_in_the_main_checkout(tmp_path: Path) -> None:
    repo = _repo_on_dev(tmp_path)
    gs.run_git(repo, ["checkout", "-q", "-b", "feature"], check=True)

    assert main_checkout_dev_commit_refusal(repo, env={}) is None


def test_allows_a_linked_worktree_even_on_dev(tmp_path: Path) -> None:
    repo = _repo_on_dev(tmp_path)
    worktree = gs.add_worktree(repo, tmp_path / "wt", "wl-feature", base="dev")

    # A worktree can never be the main checkout, so the branch name is moot —
    # assert the predicate sees a linked worktree regardless.
    assert main_checkout_dev_commit_refusal(worktree, env={}) is None


def test_allows_a_detached_head_in_the_main_checkout(tmp_path: Path) -> None:
    repo = _repo_on_dev(tmp_path)
    gs.run_git(repo, ["checkout", "-q", "--detach", "HEAD"], check=True)

    assert current_branch(repo) is None
    assert main_checkout_dev_commit_refusal(repo, env={}) is None


def test_override_allows_dev_in_the_main_checkout(tmp_path: Path) -> None:
    repo = _repo_on_dev(tmp_path)

    refusal = main_checkout_dev_commit_refusal(repo, env={OVERRIDE_ENV: "1"})

    assert refusal is None


def test_fails_open_outside_any_repository(tmp_path: Path) -> None:
    plain = tmp_path / "not-a-repo"
    plain.mkdir()

    assert main_checkout_dev_commit_refusal(plain, env={}) is None


def test_explicit_branch_argument_skips_git_branch_lookup(tmp_path: Path) -> None:
    repo = _repo_on_dev(tmp_path)

    # Even though the real HEAD is `dev`, an explicitly supplied non-dev
    # branch is honoured (used by callers that know the target branch).
    assert main_checkout_dev_commit_refusal(repo, branch="topic", env={}) is None
    assert main_checkout_dev_commit_refusal(repo, branch="dev", env={}) is not None
