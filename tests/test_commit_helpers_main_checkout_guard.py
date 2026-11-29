"""The skill commit helpers refuse a commit on ``dev`` in the main checkout.

SA-0MWM8XZNI0028SRU AC1. Three helpers can create a commit:

* ``skill/audit/scripts/audit_runner.py::_commit_config_remediation``;
* ``skill/code-review/scripts/linter_runner.py::_commit_changes``;
* ``skill/code_review/scripts/linter_runner.py::_commit_changes``.

Each must *refuse* — creating no commit — when it would land on ``dev`` in the
main checkout, and must remain free to commit in a linked worktree or on a
feature branch. The policy is shared (``skill/shared/main_checkout_guard.py``);
these tests pin that every helper actually calls it.

Each case runs against a real throw-away repository built with
``skill.shared.git_sandbox``; the live checkout is never touched.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
for candidate in (REPO_ROOT, REPO_ROOT / "skill"):
    if str(candidate) in sys.path:
        sys.path.remove(str(candidate))
    sys.path.insert(0, str(candidate))

from audit.scripts import audit_runner
from code_review.scripts import linter_runner as code_review_linter
from shared import git_sandbox as gs

# ── helpers ────────────────────────────────────────────────────────────────

def _clean_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Strip inherited git overrides and pin a fixture identity."""
    for var in (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Guard Test")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "guard-test@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "Guard Test")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "guard-test@example.invalid")


def _seed_repo(tmp_path: Path) -> Path:
    repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
    gs.run_git(repo, ["config", "user.name", "Guard Test"], check=True)
    gs.run_git(repo, ["config", "user.email", "guard-test@example.invalid"], check=True)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    gs.run_git(repo, ["add", "README.md"], check=True)
    gs.run_git(repo, ["commit", "-q", "-m", "seed"], check=True)
    return repo


def _head(repo: Path) -> str:
    return gs.run_git(repo, ["rev-parse", "HEAD"], check=True).stdout.strip()


def _runner_for(repo: Path):
    """A ``Runner`` (full command list including ``git``) bound to *repo*."""
    def _run(cmd):
        return subprocess.run(
            cmd,
            cwd=str(repo),
            env=gs.fixture_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )

    return _run


def _load_hyphen_code_review():
    """Import ``skill/code-review/scripts/linter_runner.py`` by file path.

    The directory name contains a hyphen, so it is not a normal package; it
    self-bootstraps its own ``sys.path`` (script dir + ``skill/``).
    """
    path = REPO_ROOT / "skill" / "code-review" / "scripts" / "linter_runner.py"
    spec = importlib.util.spec_from_file_location("_hyphen_linter_runner", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


# ── audit._commit_config_remediation ───────────────────────────────────────

def test_audit_remediation_refuses_on_dev_in_the_main_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_git_env(monkeypatch)
    repo = _seed_repo(tmp_path)
    config = repo / "ruff.toml"
    config.write_text("[lint]\n", encoding="utf-8")
    gs.run_git(repo, ["add", "ruff.toml"], check=True)
    gs.run_git(repo, ["commit", "-q", "-m", "add ruff config"], check=True)
    before = _head(repo)
    # A pending edit the helper would otherwise commit.
    config.write_text("[lint]\nselect = []\n", encoding="utf-8")

    def exploding_runner(_cmd):  # pragma: no cover - must not be called
        raise AssertionError("the runner must not be reached when refusing")

    result = audit_runner._commit_config_remediation(
        exploding_runner, config, repo, "SA-0MABCDEFG0012345"
    )

    assert result is None
    assert _head(repo) == before, "a commit must not have been created"


def test_audit_remediation_commits_in_a_linked_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_git_env(monkeypatch)
    repo = _seed_repo(tmp_path)
    worktree = gs.add_worktree(repo, tmp_path / "wt", "wl-feature", base="dev")
    gs.run_git(worktree, ["config", "user.name", "Guard Test"], check=True)
    gs.run_git(worktree, ["config", "user.email", "guard-test@example.invalid"], check=True)
    config = worktree / "ruff.toml"
    config.write_text("[lint]\n", encoding="utf-8")
    gs.run_git(worktree, ["add", "ruff.toml"], check=True)
    before = _head(worktree)
    config.write_text("[lint]\nselect = []\n", encoding="utf-8")

    result = audit_runner._commit_config_remediation(
        _runner_for(worktree), config, worktree, "SA-0MABCDEFG0012345"
    )

    assert result, "the helper should return the new commit sha in a worktree"
    assert _head(worktree) != before


# ── code_review (underscore) linter_runner._commit_changes ──────────────────

def test_code_review_commit_changes_refuses_on_dev_in_the_main_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_git_env(monkeypatch)
    repo = _seed_repo(tmp_path)
    before = _head(repo)
    (repo / "fixed.py").write_text("x = 1\n", encoding="utf-8")

    committed = code_review_linter._commit_changes(repo, "ruff")

    assert committed is False
    assert _head(repo) == before, "a commit must not have been created"


def test_code_review_commit_changes_commits_in_a_linked_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_git_env(monkeypatch)
    repo = _seed_repo(tmp_path)
    worktree = gs.add_worktree(repo, tmp_path / "wt", "wl-feature", base="dev")
    gs.run_git(worktree, ["config", "user.name", "Guard Test"], check=True)
    gs.run_git(worktree, ["config", "user.email", "guard-test@example.invalid"], check=True)
    before = _head(worktree)
    (worktree / "fixed.py").write_text("x = 1\n", encoding="utf-8")

    committed = code_review_linter._commit_changes(worktree, "ruff")

    assert committed is True
    assert _head(worktree) != before


# ── code-review (hyphen) linter_runner._commit_changes ─────────────────────

def test_hyphen_code_review_commit_changes_refuses_on_dev_in_the_main_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_git_env(monkeypatch)
    module = _load_hyphen_code_review()
    repo = _seed_repo(tmp_path)
    before = _head(repo)
    (repo / "fixed.py").write_text("x = 1\n", encoding="utf-8")

    committed = module._commit_changes(repo, "ruff")

    assert committed is False
    assert _head(repo) == before, "a commit must not have been created"


def test_hyphen_code_review_commit_changes_commits_on_a_feature_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_git_env(monkeypatch)
    module = _load_hyphen_code_review()
    repo = _seed_repo(tmp_path)
    gs.run_git(repo, ["checkout", "-q", "-b", "feature"], check=True)
    before = _head(repo)
    (repo / "fixed.py").write_text("x = 1\n", encoding="utf-8")

    committed = module._commit_changes(repo, "ruff")

    assert committed is True
    assert _head(repo) != before
