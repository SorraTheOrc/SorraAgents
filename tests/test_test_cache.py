"""Unit tests for skill/test_cache.py — the per-repo test-run cache.

Covers the correctness contract of the cache: fresh-run persistence, cache
hits served WITHOUT spawning the underlying command, misses, TTL expiry,
git-state change invalidation, corrupt-entry degradation, force bypass,
pipeline normalization sharing, and read-only query mode.
"""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_cache
from shared import git_sandbox as gs
from shared.git_sandbox import fixture_git_env
from test_cache import (
    ABORT_EXIT_CODE,
    ABORT_SIDECAR_FILENAME,
    DEFAULT_TTL_SECONDS,
    FAILED_RUN_TTL_SECONDS,
    FINGERPRINT_KIND_TREE,
    FINGERPRINT_KIND_WORKTREE,
    _default_runner,
    cache_dir,
    cache_key,
    command_closure_reuse_refusal,
    compute_change_set_state,
    compute_git_state,
    compute_tree_state,
    is_abort_result,
    lookup,
    normalize_test_command,
    query_cached,
    run_cached,
    store,
    summary_lines,
)
from test_runner import subprocess_env_with_scrubbed_overrides

SUCCESS_OUTPUT = (
    "Test Files  1 passed (1)\n"
    "Tests  3 passed (3)\n"
    "Duration  1.2s\n"
)


def make_runner(calls: list[str], output: str = SUCCESS_OUTPUT, exit_code: int = 0):
    """Return a runner that records each invoked command string in *calls*."""

    def runner(command: str, cwd: str | Path, timeout: int) -> SimpleNamespace:
        calls.append(command)
        return SimpleNamespace(stdout=output, stderr="", returncode=exit_code)

    return runner


def make_sequence_runner(outputs: list[str]):
    """Return a runner that yields one distinct output per call."""
    calls: list[str] = []
    index = [0]

    def runner(command: str, cwd: str | Path, timeout: int) -> SimpleNamespace:
        calls.append(command)
        output = outputs[min(index[0], len(outputs) - 1)]
        index[0] += 1
        return SimpleNamespace(stdout=output, stderr="", returncode=0)

    return runner, calls


def git(repo: Path, *args: str) -> None:
    """Run a git command inside *repo* with a hermetic fixture environment.

    Hermetic on purpose: the finish gate runs this suite with its temporary
    index exported, and these fixtures must operate on their own repository
    (``tests/conftest.py`` drops the ambient ``GIT_INDEX_FILE``; the shared
    helper also scrubs repository overrides and pins a fixture identity).
    ``fixture_git_env`` is used where a test wants the raw child env; both
    drop the inherited index (SA-0MVQHVHXI007PQAB).
    """
    gs.run_git(repo, args, check=True)


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    """A throwaway git repository with one committed file."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "cache-test@example.com")
    git(repo, "config", "user.name", "Cache Test")
    (repo / "tracked.txt").write_text("one\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return repo


# ---------------------------------------------------------------------------
# Fresh-run persistence and hit/miss behaviour
# ---------------------------------------------------------------------------


def test_fresh_run_persists_stdout_stderr_exit_and_timestamp(
    git_repo: Path,
) -> None:
    """A fresh run must store full stdout, stderr, exit code and timestamp."""
    calls: list[str] = []
    result = run_cached(
        "npm test", cwd=str(git_repo), runner=make_runner(calls, exit_code=1)
    )
    assert result["cached"] is False
    assert result["stdout"] == SUCCESS_OUTPUT
    assert result["exit_code"] == 1
    assert result["completed_at"] > 0
    assert calls == ["npm --silent test"]  # canonicalized command executed

    # A read-only query on the same repo state must find the stored entry.
    entry = query_cached("npm test", cwd=str(git_repo))
    assert entry is not None
    assert entry["stdout"] == SUCCESS_OUTPUT
    assert entry["exit_code"] == 1
    assert entry["cached"] is True
    assert entry["completed_at"] == result["completed_at"]


def test_cache_hit_does_not_spawn_underlying_command(git_repo: Path) -> None:
    """Re-running the same command on unchanged state must NOT execute it."""
    calls: list[str] = []
    runner = make_runner(calls)
    first = run_cached("pytest", cwd=str(git_repo), runner=runner)
    second = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert first["cached"] is False
    assert second["cached"] is True
    assert second["stdout"] == SUCCESS_OUTPUT
    # The underlying command ran exactly once despite two invocations.
    assert len(calls) == 1


def test_cache_miss_triggers_fresh_run(git_repo: Path) -> None:
    """A different command (different normalized key) must execute fresh."""
    calls: list[str] = []
    runner = make_runner(calls)
    run_cached("pytest", cwd=str(git_repo), runner=runner)
    run_cached("npm test", cwd=str(git_repo), runner=runner)
    assert len(calls) == 2
    assert calls == ["pytest -q -r a --disable-warnings", "npm --silent test"]


# ---------------------------------------------------------------------------
# TTL expiry
# ---------------------------------------------------------------------------


def test_expired_ttl_triggers_fresh_run_and_replaces_entry(
    git_repo: Path,
) -> None:
    """An entry older than the TTL must be re-run and replaced."""
    runner, calls = make_sequence_runner(["run-one\n", "run-two\n"])
    run_cached("pytest", cwd=str(git_repo), runner=runner)

    # Backdate the stored entry beyond the default TTL.
    entry = query_cached("pytest", cwd=str(git_repo))
    assert entry is not None
    assert entry["stdout"] == "run-one\n"
    entry_dir = cache_dir(git_repo) / _key_for("pytest", entry["git_state"])
    meta_path = entry_dir / "metadata.json"
    meta = json.loads(meta_path.read_text())
    meta["completed_at"] = meta["completed_at"] - DEFAULT_TTL_SECONDS - 60
    meta_path.write_text(json.dumps(meta))

    result = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert result["cached"] is False
    assert len(calls) == 2  # re-executed after expiry

    # The stale entry was replaced: a fresh query returns the new run.
    fresh = query_cached("pytest", cwd=str(git_repo))
    assert fresh is not None
    assert fresh["stdout"] == "run-two\n"


# ---------------------------------------------------------------------------
# Git-state invalidation
# ---------------------------------------------------------------------------


def test_changed_git_state_triggers_fresh_run(git_repo: Path) -> None:
    """A dirty working tree must invalidate the cache entry."""
    calls: list[str] = []
    runner = make_runner(calls)
    run_cached("pytest", cwd=str(git_repo), runner=runner)

    (git_repo / "tracked.txt").write_text("two\n")  # dirty the tree
    result = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert result["cached"] is False
    assert len(calls) == 2


def test_compute_git_state_changes_when_tree_dirty(git_repo: Path) -> None:
    """compute_git_state must differ when the working tree changes."""
    clean = compute_git_state(str(git_repo))
    (git_repo / "tracked.txt").write_text("two\n")
    dirty = compute_git_state(str(git_repo))
    assert clean != dirty
    # An untracked file is also part of the state.
    (git_repo / "new_file.txt").write_text("new\n")
    assert compute_git_state(str(git_repo)) != dirty


def test_already_dirty_file_content_edit_changes_git_state(git_repo: Path) -> None:
    """Two edits to the same already-dirty file must produce different keys.

    ``git status --porcelain`` reports only the path for an already-dirty
    file, so a status-text fingerprint is identical for both edits and could
    serve the first edit's cached result for the second (AH-0MVFGIV6700329SZ).
    """
    (git_repo / "tracked.txt").write_text("two\n")
    first = compute_git_state(str(git_repo))

    (git_repo / "tracked.txt").write_text("three\n")
    second = compute_git_state(str(git_repo))
    assert first != second

    # Restoring the same content is stable: the fingerprint tracks content,
    # not edit ordering.
    (git_repo / "tracked.txt").write_text("two\n")
    assert compute_git_state(str(git_repo)) == first


def test_untracked_file_content_edit_changes_git_state(git_repo: Path) -> None:
    """Editing an untracked file's content must change the fingerprint."""
    (git_repo / "new_file.txt").write_text("one\n")
    first = compute_git_state(str(git_repo))

    (git_repo / "new_file.txt").write_text("two\n")
    second = compute_git_state(str(git_repo))
    assert first != second

    (git_repo / "new_file.txt").write_text("one\n")
    assert compute_git_state(str(git_repo)) == first


def test_deleted_tracked_file_fingerprint_is_stable(git_repo: Path) -> None:
    """A missing dirty path must not raise and must fingerprint stably."""
    (git_repo / "tracked.txt").unlink()
    assert compute_git_state(str(git_repo)) == compute_git_state(str(git_repo))


def test_second_edit_to_already_dirty_file_is_not_served_from_cache(
    git_repo: Path,
) -> None:
    """A re-edit of an already-dirty file must force a fresh run."""
    calls: list[str] = []
    runner = make_runner(calls)
    (git_repo / "tracked.txt").write_text("two\n")
    first = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert first["cached"] is False

    (git_repo / "tracked.txt").write_text("three\n")
    second = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert second["cached"] is False
    assert len(calls) == 2

    # Unchanged content afterwards is a cache hit again.
    third = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert third["cached"] is True
    assert len(calls) == 2


def test_git_state_is_cwd_aware_worktree_fingerprint(git_repo: Path) -> None:
    """The fingerprint must reflect the repo containing cwd (worktree-aware).

    A subdirectory of the same repo resolves to the same state; a separate
    worktree created from the same commit has its own HEAD so its state
    differs from the main checkout's.
    """
    subdir = git_repo / "sub"
    subdir.mkdir()
    (subdir / "file.txt").write_text("x\n")
    assert compute_git_state(str(subdir)) == compute_git_state(str(git_repo))

    worktree = git_repo.parent / "worktree"
    git(git_repo, "worktree", "add", "-q", "-b", "wt-branch", str(worktree))
    try:
        # The worktree branch has its own HEAD -> different fingerprint.
        assert compute_git_state(str(worktree)) != compute_git_state(str(git_repo))
        # Dirtying the worktree must not affect the main checkout's state.
        (worktree / "tracked.txt").write_text("wt\n")
        assert compute_git_state(str(worktree)) != compute_git_state(str(git_repo))
    finally:
        git(git_repo, "worktree", "remove", "--force", str(worktree))


def test_generated_metadata_is_invisible_to_the_git_state_fingerprint(
    git_repo: Path,
) -> None:
    """A green verdict recorded for one on-disk metadata state is served for another.

    ``compute_git_state`` covers HEAD plus the content of every path ``git
    status`` reports, so gitignored generated metadata is invisible to it. A
    suite that reads on-disk files (a generated wiki registry compared against
    the on-disk document set) therefore cannot be distinguished by the cache
    key: the green entry recorded against a rebuilt-metadata tree is served for
    a tree whose metadata lags — the disk-reading parity false pass
    (SA-0MVQHV8JE007MAK3, parent SA-0MVL2NH1G0094FA2). Binding gate acceptance
    to the would-be-commit tree fingerprint (F7, SA-0MVQHVHXI007PQAB) is what
    closes it; the loose-key behaviour asserted here is why the gate needs it.
    """
    (git_repo / ".gitignore").write_text("_build/\n", encoding="utf-8")
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-q", "-m", "ignore generated metadata")
    registry = git_repo / "_build" / "registry.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({"documents": ["welcome.md"]}), encoding="utf-8")
    lagging_state = compute_git_state(str(git_repo))

    calls: list[str] = []
    runner = make_runner(calls)
    fresh = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert fresh["cached"] is False

    registry.write_text(
        json.dumps({"documents": ["welcome.md", "synthesis.md"]}),
        encoding="utf-8",
    )
    # Rebuilt metadata does not move the fingerprint: both on-disk tree states
    # share one cache key.
    assert compute_git_state(str(git_repo)) == lagging_state

    served = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert served["cached"] is True
    assert served["stdout"] == SUCCESS_OUTPUT
    assert calls == ["pytest -q -r a --disable-warnings"]  # one execution only


# ---------------------------------------------------------------------------
# Indeterminate git state: never serve or store a stale verdict
#
# Symptom 1 of WL-0MVPO9P610055UQ3: a GREEN verdict recorded for one dirty tree
# was served for a different dirty tree, so a RED witness "passed" without the
# fix. The content-hash fingerprint is correct when git reports the tree; the
# residual stale hit came from the *silent degradation* paths — whenever a git
# call (or a dirty path's content read) failed, the fingerprint was replaced
# with a state-independent marker, so every dirty tree shared one cache key for
# the whole TTL. The cache must fail closed instead: an unfingerprintable state
# is never a hit and never a stored key.
# ---------------------------------------------------------------------------


def _corrupt_git_index(repo: Path) -> None:
    """Make ``git status`` fail while ``git rev-parse HEAD`` still succeeds.

    This is the deterministic shape of the transient failures seen in the
    incident (a corrupt or half-written index, a locked repository under
    concurrent agent load, a 30 s git timeout): the pre-fix fingerprint lost
    the dirty-path set and kept only HEAD, so two different dirty trees
    produced the *same* cache key.
    """
    (repo / ".git" / "index").write_bytes(b"not a git index")


def test_indeterminate_git_state_never_serves_a_stale_verdict(
    git_repo: Path,
) -> None:
    """A content-only edit must re-run even when the tree cannot be fingerprinted.

    Regression witness for AC1/symptom 1: run A records a verdict, the *same*
    already-dirty file is edited again (content only — the path and its status
    code are unchanged), and run B must never be served run A's result. The
    pre-fix code served it because a failed ``git status`` degraded the
    fingerprint to HEAD alone.
    """
    calls: list[str] = []
    runner = make_runner(calls)

    (git_repo / "tracked.txt").write_text("two\n")
    _corrupt_git_index(git_repo)
    first = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert first["cached"] is False

    # Content-only edit of a path that was already dirty: same status code,
    # same path, different content.
    (git_repo / "tracked.txt").write_text("three\n")
    second = run_cached("pytest", cwd=str(git_repo), runner=runner)

    assert second["cached"] is False, (
        "an unfingerprintable git state must never serve a cached verdict"
    )
    assert len(calls) == 2, "the second run must execute rather than reuse run A"
    # Nothing was recorded under the degraded (HEAD-only) key either, so no
    # later run can be served a verdict for a state nobody fingerprinted.
    assert query_cached("pytest", cwd=str(git_repo)) is None


def test_unreadable_dirty_path_is_never_assumed_unchanged(git_repo: Path) -> None:
    """A dirty path whose content cannot be read still invalidates the cache.

    The content hash is the only thing that distinguishes two edits of an
    already-dirty file. When the content cannot be read (a root-owned file in
    an agent checkout, a resource error) the fingerprint must be treated as
    unavailable rather than collapsing both edits onto one marker.
    """
    calls: list[str] = []
    runner = make_runner(calls)
    target = git_repo / "tracked.txt"

    target.write_text("two\n")
    assert run_cached("pytest", cwd=str(git_repo), runner=runner)["cached"] is False
    assert len(calls) == 1

    target.write_text("three\n")
    readable_open = Path.open

    def deny_target(self: Path, *args, **kwargs):
        if self.name == target.name:
            raise PermissionError(13, "Permission denied", str(self))
        return readable_open(self, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "open", deny_target)
        unreadable = run_cached("pytest", cwd=str(git_repo), runner=runner)
        repeat = run_cached("pytest", cwd=str(git_repo), runner=runner)

    assert unreadable["cached"] is False
    assert repeat["cached"] is False, (
        "an unreadable dirty path must not become a stable 'unchanged' marker"
    )
    assert len(calls) == 3, "both unreadable-state runs must execute"


def test_repository_override_env_cannot_poison_the_fingerprint(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leaked ``GIT_DIR``/``GIT_WORK_TREE`` must not key the fingerprint.

    Git honours repository-override variables over ``cwd``, so a leaked value
    made ``compute_git_state`` describe a *different* repository: one constant
    key for every state of the tree being tested (the leak class behind the
    2026-09-24/26 live-checkout incidents, SA-0MUIA3OE40001QJX). The
    fingerprint must always describe the repository containing ``cwd``.
    """
    clean = compute_git_state(str(git_repo))
    (git_repo / "tracked.txt").write_text("two\n")
    dirty = compute_git_state(str(git_repo))
    assert clean != dirty

    other = git_repo.parent / "other"
    other.mkdir()
    git(other, "init", "-q")
    git(other, "config", "user.email", "cache-test@example.com")
    git(other, "config", "user.name", "Cache Test")
    (other / "other.txt").write_text("other\n")
    git(other, "add", "-A")
    git(other, "commit", "-q", "-m", "other")

    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))

    assert compute_git_state(str(git_repo)) == dirty, (
        "a leaked repository-override env must not change the fingerprint"
    )


# ---------------------------------------------------------------------------
# Post-run keying: the entry describes the state consumers can observe
# ---------------------------------------------------------------------------


def test_entry_is_keyed_on_the_post_run_state(git_repo: Path) -> None:
    """A verdict is keyed on the tree the run *left behind*, not the one it found.

    Symptom 2 of WL-0MVPO9P610055UQ3: the run started with transient churn
    (here ``scratch.txt``) that it cleaned up itself, so the entry was keyed on
    a state that existed only before the run and could never be queried again.
    The next consumer (``--summary``, the audit's ``query_cached``, the next
    run's pre-check) sees the post-run state, so that is the key.
    """
    clean_state = compute_git_state(str(git_repo))
    scratch = git_repo / "scratch.txt"
    scratch.write_text("churn\n")
    assert compute_git_state(str(git_repo)) != clean_state

    calls: list[str] = []

    def runner(command: str, cwd: str | Path, timeout: int) -> SimpleNamespace:
        calls.append(command)
        (Path(cwd) / "scratch.txt").unlink()  # the run cleans up after itself
        return SimpleNamespace(stdout=SUCCESS_OUTPUT, stderr="", returncode=0)

    result = run_cached("pytest", cwd=str(git_repo), runner=runner)

    assert result["cached"] is False
    assert result["git_state"] == clean_state
    entry = query_cached("pytest", cwd=str(git_repo))
    assert entry is not None, "the entry must be queryable from the resulting tree"
    assert entry["stdout"] == SUCCESS_OUTPUT
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Corrupt entries and force bypass
# ---------------------------------------------------------------------------


def test_corrupt_entry_degrades_to_fresh_run(git_repo: Path) -> None:
    """A corrupt/unreadable cache entry must degrade to a normal run."""
    calls: list[str] = []
    runner = make_runner(calls)
    run_cached("pytest", cwd=str(git_repo), runner=runner)

    entry = query_cached("pytest", cwd=str(git_repo))
    assert entry is not None
    entry_dir = cache_dir(git_repo) / _key_for("pytest", entry["git_state"])
    (entry_dir / "metadata.json").write_text("{not valid json")

    result = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert result["cached"] is False
    assert len(calls) == 2  # degraded to a fresh run without raising

    # Missing stdout file is also treated as corrupt.
    run_cached("npm test", cwd=str(git_repo), runner=runner)
    entry = query_cached("npm test", cwd=str(git_repo))
    assert entry is not None
    entry_dir = cache_dir(git_repo) / _key_for("npm test", entry["git_state"])
    (entry_dir / "stdout.txt").unlink()
    result = run_cached("npm test", cwd=str(git_repo), runner=runner)
    assert result["cached"] is False
    assert len(calls) == 4


def test_force_bypasses_valid_entry(git_repo: Path) -> None:
    """force=True must ignore a valid cached entry and re-run."""
    calls: list[str] = []
    runner = make_runner(calls)
    run_cached("pytest", cwd=str(git_repo), runner=runner)
    result = run_cached("pytest", cwd=str(git_repo), runner=runner, force=True)
    assert result["cached"] is False
    assert len(calls) == 2
    # The forced run refreshes the entry.
    fresh = query_cached("pytest", cwd=str(git_repo))
    assert fresh is not None
    assert fresh["stdout"] == SUCCESS_OUTPUT


def test_no_cache_bypasses_lookup_and_store(git_repo: Path) -> None:
    """no_cache=True must skip lookup AND skip storing the result."""
    calls: list[str] = []
    runner = make_runner(calls)
    run_cached("pytest", cwd=str(git_repo), runner=runner, no_cache=True)
    assert len(calls) == 1
    # Nothing was stored: a direct lookup is a miss.
    state = compute_git_state(str(git_repo))
    assert lookup("pytest", state, cwd=str(git_repo)) is None
    # A subsequent normal run is also a miss and re-executes.
    run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# Pipeline normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "variant",
    [
        "npm test 2>&1 | tail -30",
        'npm test 2>&1 | grep -E "Test Files|failed"',
        "npm test | head",
        "npm test 2>&1 | tee /tmp/test-output.log",
        "npm test",
    ],
)
def test_pipeline_normalized_variants_share_one_entry(
    git_repo: Path, variant: str
) -> None:
    """Output-filtering pipelines must share the underlying run's cache entry."""
    calls: list[str] = []
    runner = make_runner(calls)
    first = run_cached(variant, cwd=str(git_repo), runner=runner)
    assert first["cached"] is False
    assert calls == ["npm --silent test"]

    # All other variants are served from the single cached run.
    for other in [
        "npm test 2>&1 | tail -30",
        'npm test 2>&1 | grep -E "Test Files|failed"',
        "npm test | head",
        "npm test 2>&1 | tee /tmp/test-output.log",
        "npm test",
    ]:
        if other == variant:
            continue
        hit = run_cached(other, cwd=str(git_repo), runner=runner)
        assert hit["cached"] is True, f"expected cache hit for {other}"
    assert len(calls) == 1


def test_non_output_filter_pipeline_does_not_collapse(git_repo: Path) -> None:
    """Semantically different pipelines (e.g. sort) must NOT share the entry."""
    calls: list[str] = []
    runner = make_runner(calls)
    run_cached("npm test", cwd=str(git_repo), runner=runner)
    run_cached("npm test | sort", cwd=str(git_repo), runner=runner)
    assert len(calls) == 2


def test_normalize_test_command_strips_filters_and_redirects() -> None:
    """Pipeline/redirect stripping must be conservative and deterministic."""
    assert normalize_test_command("npm test 2>&1 | tail -30") == "npm --silent test"
    assert normalize_test_command('npm test 2>&1 | grep -E "Test Files|failed"') == "npm --silent test"
    assert normalize_test_command("pytest -q | head") == "pytest -q -r a --disable-warnings"
    # Unknown filters are preserved (no collapse into the plain-npm entry).
    assert normalize_test_command("npm test | sort") != "npm --silent test"
    # A bare `2>&1` redirect on the base command is stripped.
    assert normalize_test_command("npm test 2>&1") == "npm --silent test"


# ---------------------------------------------------------------------------
# Query mode
# ---------------------------------------------------------------------------


def test_query_mode_returns_summary_without_executing(git_repo: Path) -> None:
    """query_cached + summary_lines must return summary lines without running."""
    calls: list[str] = []
    runner = make_runner(calls)
    run_cached("pytest", cwd=str(git_repo), runner=runner)

    entry = query_cached("pytest", cwd=str(git_repo))
    assert entry is not None
    lines = summary_lines(entry["stdout"], entry["stderr"])
    assert any("Test Files" in line for line in lines)
    assert any("Tests" in line for line in lines)
    assert len(calls) == 1  # nothing was executed by the query

    # A custom grep pattern filters further.
    filtered = summary_lines(entry["stdout"], entry["stderr"], pattern="Test Files")
    assert filtered == ["Test Files  1 passed (1)"]


def test_query_mode_reports_miss(git_repo: Path) -> None:
    """A query for an un-cached command returns None (clear miss)."""
    assert query_cached("pytest tests/test_demo.py", cwd=str(git_repo)) is None


# ---------------------------------------------------------------------------
# Storage location
# ---------------------------------------------------------------------------


def test_cache_dir_prefers_worklog(git_repo: Path) -> None:
    """cache_dir must prefer <repo>/.worklog/cache/ when .worklog exists."""
    (git_repo / ".worklog").mkdir()
    assert cache_dir(git_repo) == git_repo / ".worklog" / "cache"


def test_cache_dir_falls_back_to_git_dir(git_repo: Path) -> None:
    """Without .worklog, cache_dir must fall back inside the git dir."""
    cache = cache_dir(git_repo)
    assert str(cache).endswith("test-cache")
    assert ".git" in str(cache)
    assert not str(cache).startswith(str(git_repo / ".worklog"))


def test_cache_dir_non_git_directory_keeps_the_documented_fallback(
    tmp_path: Path,
) -> None:
    """AC2: a non-git directory still resolves <repo>/.test-cache (unchanged)."""
    plain = tmp_path / "plain"
    plain.mkdir()
    assert cache_dir(plain) == plain / ".test-cache"
    (plain / ".worklog").mkdir()
    assert cache_dir(plain) == plain / ".worklog" / "cache"


# ---------------------------------------------------------------------------
# One cache namespace across a worktree and its main checkout
# (SA-0MVEJIRZ60017H4V AC1/AC2)
# ---------------------------------------------------------------------------


def _linked_worktree(repo: Path, name: str = "worktree") -> Path:
    """Create a detached linked worktree of *repo* at its HEAD."""
    worktree = repo.parent / name
    git(repo, "worktree", "add", "-q", "--detach", str(worktree))
    return worktree


def _remove_worktree(repo: Path, worktree: Path) -> None:
    git(repo, "worktree", "remove", "--force", str(worktree))


def test_cache_dir_linked_worktree_shares_the_main_checkout_cache(
    git_repo: Path,
) -> None:
    """AC1: a linked worktree caches in the main checkout's .worklog/cache."""
    (git_repo / ".worklog").mkdir()
    worktree = _linked_worktree(git_repo)
    try:
        expected = git_repo / ".worklog" / "cache"
        assert cache_dir(git_repo) == expected
        assert cache_dir(worktree) == expected
    finally:
        _remove_worktree(git_repo, worktree)


def test_worktree_local_worklog_does_not_fork_the_cache_namespace(
    git_repo: Path,
) -> None:
    """AC1: the `implement.py start` layout (worktree-local .worklog) is shared."""
    (git_repo / ".worklog").mkdir()
    worktree = _linked_worktree(git_repo)
    # implement.py start gives the worktree its own .worklog; it must not
    # become a second cache namespace.
    (worktree / ".worklog").mkdir()
    try:
        assert cache_dir(worktree) == git_repo / ".worklog" / "cache"
    finally:
        _remove_worktree(git_repo, worktree)


def test_linked_worktree_without_a_main_worklog_shares_the_main_git_dir(
    git_repo: Path,
) -> None:
    """AC1: with no .worklog in the main checkout both resolve <main>/.git/test-cache."""
    worktree = _linked_worktree(git_repo)
    try:
        main_cache = (git_repo / ".git" / "test-cache").resolve()
        assert cache_dir(git_repo) == main_cache
        assert cache_dir(worktree) == main_cache
    finally:
        _remove_worktree(git_repo, worktree)


def test_plain_clone_cache_dir_is_unchanged_by_a_sibling_worktree(
    git_repo: Path,
) -> None:
    """AC2: a repository without worktrees resolves exactly as before."""
    assert cache_dir(git_repo) == (git_repo / ".git" / "test-cache").resolve()
    (git_repo / ".worklog").mkdir()
    assert cache_dir(git_repo) == (git_repo / ".worklog" / "cache").resolve()
    worktree = _linked_worktree(git_repo)
    try:
        # Adding a linked worktree changes only the worktree's resolution.
        assert cache_dir(git_repo) == (git_repo / ".worklog" / "cache").resolve()
    finally:
        _remove_worktree(git_repo, worktree)


def test_worktree_run_is_served_from_the_main_checkout_and_back(
    git_repo: Path,
) -> None:
    """AC1: a run cached in either checkout is a hit from the other.

    Both checkouts sit at the same git state (a detached worktree at the main
    checkout's HEAD, ``.worklog`` gitignored), so their fingerprints match and
    the unified namespace makes the entry reachable from either side.
    """
    (git_repo / ".gitignore").write_text(".worklog/\n")
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-q", "-m", "ignore worklog")
    (git_repo / ".worklog").mkdir()
    worktree = _linked_worktree(git_repo)
    (worktree / ".worklog").mkdir()
    try:
        assert compute_git_state(str(worktree)) == compute_git_state(str(git_repo))
        calls: list[str] = []
        runner = make_runner(calls)

        # Recorded from inside the worktree...
        first = run_cached("pytest", cwd=str(worktree), runner=runner)
        assert first["cached"] is False
        # ...served from the main checkout.
        second = query_cached("pytest", cwd=str(git_repo))
        assert second is not None
        assert second["cached"] is True
        assert second["stdout"] == first["stdout"]

        # ...and the reverse direction: a main-checkout run is served from the
        # worktree.
        third = run_cached("pytest", cwd=str(git_repo), force=True, runner=runner)
        assert third["cached"] is False
        fourth = query_cached("pytest", cwd=str(worktree))
        assert fourth is not None
        assert fourth["cached"] is True
        assert len(calls) == 2  # each direction served without executing
    finally:
        _remove_worktree(git_repo, worktree)


def test_cache_entries_are_written_atomically_and_gitignored(
    git_repo: Path,
) -> None:
    """Stored entries live under the cache dir and are ignored by git."""
    calls: list[str] = []
    run_cached("pytest", cwd=str(git_repo), runner=make_runner(calls))
    cache = cache_dir(git_repo)
    assert cache.is_dir()
    # No .tmp files remain after an atomic write.
    assert list(cache.rglob("*.tmp")) == []
    # git status must not report the cache directory as untracked.
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=git_repo,
        capture_output=True,
        text=True,
        check=False,
        env=fixture_git_env(),
    ).stdout
    assert "test-cache" not in status
    assert ".worklog" not in status


# ---------------------------------------------------------------------------
# Concurrent writers sharing one namespace (SA-0MVEJIRZ60017H4V AC3)
# ---------------------------------------------------------------------------


def test_atomic_write_uses_a_unique_temp_file_per_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3: every write publishes through its own temp name.

    A fixed ``.<name>.tmp`` name lets a second writer's ``os.replace``
    publish the first writer's half-written file. Pinning distinct temp names
    is the deterministic half of the no-torn-write contract.
    """
    target = tmp_path / "artifact.txt"
    published_from: list[str] = []
    real_replace = os.replace

    def _spy(src, dst):
        published_from.append(Path(src).name)
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _spy)
    test_cache._atomic_write(target, "first")
    test_cache._atomic_write(target, "second")

    assert len(published_from) == 2
    assert published_from[0] != published_from[1]
    assert target.read_text() == "second"
    # Neither writer leaves its own temp file behind.
    leftovers = [
        entry.name
        for entry in tmp_path.iterdir()
        if entry.name.startswith(f".{target.name}.")
    ]
    assert leftovers == []


def test_concurrent_writers_never_leave_a_torn_entry(git_repo: Path) -> None:
    """AC3: 8 interleaved writers at one key leave a complete, valid entry.

    A linked worktree now writes the same content-addressed key as its main
    checkout, so the two can race. Each published file must be one writer's
    complete payload — never a mix — and no temp file may survive.
    """
    state = compute_git_state(str(git_repo))
    payloads = [("A" * 4096 + "\n") * 200, ("B" * 4096 + "\n") * 200]
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def _writer(index: int) -> None:
        try:
            barrier.wait(timeout=30)
            store(
                "pytest",
                state,
                cwd=str(git_repo),
                stdout=payloads[index % 2],
                stderr="",
                exit_code=index % 2,
            )
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    entry_dir = cache_dir(git_repo) / cache_key(
        normalize_test_command("pytest"), state
    )
    meta = json.loads((entry_dir / "metadata.json").read_text())
    assert meta["git_state"] == state
    assert meta["exit_code"] in (0, 1)
    assert (entry_dir / "stderr.txt").read_text() == ""
    # The published payload is one writer's *whole* output, not a mix.
    assert (entry_dir / "stdout.txt").read_text() in payloads
    assert list(cache_dir(git_repo).rglob("*.tmp")) == []


def test_store_replaces_existing_entry(git_repo: Path) -> None:
    """store() must replace an existing entry for the same key."""
    state = compute_git_state(str(git_repo))
    store("pytest", state, cwd=str(git_repo), stdout="first\n", stderr="", exit_code=0)
    store("pytest", state, cwd=str(git_repo), stdout="second\n", stderr="", exit_code=1)
    entry = lookup("pytest", state, cwd=str(git_repo))
    assert entry is not None
    assert entry["stdout"] == "second\n"
    assert entry["exit_code"] == 1


def _key_for(command: str, git_state: str) -> str:
    """Compute the cache key directory name (mirrors the module internals)."""

    from test_cache import cache_key

    return cache_key(normalize_test_command(command), git_state)


def test_default_ttl_is_two_hours() -> None:
    assert DEFAULT_TTL_SECONDS == 2 * 60 * 60


# ---------------------------------------------------------------------------
# Failed-run cache policy (SA-0MSJELL44009XYIL)
# ---------------------------------------------------------------------------


def _backdate_entry(git_repo: Path, command: str, seconds: float) -> None:
    """Backdate the stored entry's completed_at by *seconds* seconds."""
    entry = query_cached(command, cwd=str(git_repo))
    assert entry is not None
    entry_dir = cache_dir(git_repo) / _key_for(command, entry["git_state"])
    meta_path = entry_dir / "metadata.json"
    meta = json.loads(meta_path.read_text())
    meta["completed_at"] = meta["completed_at"] - seconds
    meta_path.write_text(json.dumps(meta))


def test_failed_run_expires_after_short_ttl(git_repo: Path) -> None:
    """A failed run must NOT be re-served for the full 2h TTL.

    A non-zero exit (e.g. a transient infra failure) expires after the short
    failed-run TTL so a later query/run re-executes fresh instead of being
    served a stale failure as if it were current (SA-0MSJELL44009XYIL).
    """
    calls: list[str] = []
    run_cached("npm test", cwd=str(git_repo), runner=make_runner(calls, exit_code=1))
    # Backdate beyond the failed-run TTL but still within the default TTL.
    _backdate_entry(git_repo, "npm test", FAILED_RUN_TTL_SECONDS + 60)

    assert query_cached("npm test", cwd=str(git_repo)) is None
    # A subsequent run re-executes (miss) rather than serving the stale failure.
    result = run_cached("npm test", cwd=str(git_repo), runner=make_runner(calls, exit_code=1))
    assert result["cached"] is False


def test_failed_run_served_within_short_ttl(git_repo: Path) -> None:
    """A recent failed run is still served (short TTL, not immediate expiry)."""
    calls: list[str] = []
    run_cached("npm test", cwd=str(git_repo), runner=make_runner(calls, exit_code=1))
    _backdate_entry(git_repo, "npm test", FAILED_RUN_TTL_SECONDS - 60)

    entry = query_cached("npm test", cwd=str(git_repo))
    assert entry is not None
    assert entry["exit_code"] == 1
    assert entry["cached"] is True


def test_green_run_keeps_full_ttl(git_repo: Path) -> None:
    """Green runs are unaffected: still served well past the failed-run TTL."""
    calls: list[str] = []
    run_cached("pytest", cwd=str(git_repo), runner=make_runner(calls))
    _backdate_entry(git_repo, "pytest", FAILED_RUN_TTL_SECONDS + 60)

    entry = query_cached("pytest", cwd=str(git_repo))
    assert entry is not None
    assert entry["exit_code"] == 0
    assert entry["cached"] is True


def test_failed_run_ttl_constant_is_short() -> None:
    """The failed-run TTL must be strictly shorter than the default TTL."""
    assert FAILED_RUN_TTL_SECONDS > 0
    assert FAILED_RUN_TTL_SECONDS < DEFAULT_TTL_SECONDS


# ---------------------------------------------------------------------------
# Build-artefact failure invalidation (WL-0MWRZZ98Y007RKZ4)
#
# Build output is gitignored, so a rebuild never changes the git-state cache
# key. A cached FAILURE whose cause was a stale/missing build therefore used to
# be replayed for the whole failed-run TTL even after `npm run build:shared`.
# These tests pin the invalidation contract with controlled mtimes (never
# wall-clock timing): a hit before the artefact write, a miss after it.
# ---------------------------------------------------------------------------


def _materialise_shared_build(repo: Path) -> Path:
    """Create a resolvable ``@worklog/shared`` build the cache can see.

    Mirrors a real checkout: ``packages/shared/dist`` holds the artefact the
    package ``exports`` map resolves, and ``node_modules/@worklog/shared`` is a
    symlink to the package (the link farm the runner loads). The returned path
    is the artefact whose mtime a rebuild would refresh.
    """
    shared = repo / "packages" / "shared"
    dist = shared / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    artefact = dist / "worklog-paths.js"
    artefact.write_text("module.exports = {};\n")
    (shared / "package.json").write_text('{"name": "@worklog/shared"}\n')
    worklog_dir = repo / "node_modules" / "@worklog"
    worklog_dir.mkdir(parents=True, exist_ok=True)
    link = worklog_dir / "shared"
    if not link.exists():
        os.symlink("../../packages/shared", link)
    return artefact


@pytest.fixture
def artefact_repo(git_repo: Path) -> Path:
    """A git repo with a gitignored, resolvable shared build.

    ``packages/``, ``node_modules/`` and ``dist/`` are gitignored so writing
    build output leaves the git-state fingerprint unchanged — exactly the
    condition under which the old cache replayed a stale red.
    """
    (git_repo / ".gitignore").write_text("node_modules/\ndist/\npackages/\n")
    git(git_repo, "add", ".gitignore")
    git(git_repo, "commit", "-q", "-m", "ignore build output")
    _materialise_shared_build(git_repo)
    return git_repo


def _set_mtime(path: Path, epoch: float) -> None:
    """Pin *path*'s mtime explicitly so the test never depends on the clock."""
    os.utime(path, (epoch, epoch))


def test_newest_build_artefact_mtime_resolves_shared_dist(
    artefact_repo: Path,
) -> None:
    """The helper resolves the shared build the run loads (bounded artefact set)."""
    from test_cache import newest_build_artefact_mtime

    artefact = _materialise_shared_build(artefact_repo)
    _set_mtime(artefact, 1_000_000.0)
    assert newest_build_artefact_mtime(artefact_repo) == 1_000_000.0


def test_newest_build_artefact_mtime_is_none_without_a_build(
    git_repo: Path,
) -> None:
    """No resolvable build => None (fail-closed, no invalidation, no loop)."""
    from test_cache import newest_build_artefact_mtime

    assert newest_build_artefact_mtime(git_repo) is None


def test_cached_pass_survives_a_build_artefact_write(artefact_repo: Path) -> None:
    """AC1: a cached pass is still served after a build-style artefact write."""
    calls: list[str] = []
    first = run_cached(
        "npm test", cwd=str(artefact_repo), runner=make_runner(calls)
    )
    assert first["cached"] is False
    assert calls == ["npm --silent test"]

    # A build-style write newer than the green verdict must NOT invalidate it.
    _set_mtime(
        _materialise_shared_build(artefact_repo), first["completed_at"] + 60
    )
    second = run_cached(
        "npm test", cwd=str(artefact_repo), runner=make_runner(calls)
    )
    assert second["cached"] is True
    assert calls == ["npm --silent test"]  # the pass was not re-executed


def test_cached_failure_invalidated_by_newer_build_artefact(
    artefact_repo: Path,
) -> None:
    """AC2/AC3: replay before the rebuild, re-execute after it (red-first)."""
    calls: list[str] = []
    first = run_cached(
        "npm test",
        cwd=str(artefact_repo),
        runner=make_runner(calls, exit_code=1),
    )
    assert first["cached"] is False
    assert first["exit_code"] == 1

    # Same git state, no rebuild: the failure is replayed (cache hit).
    replayed = run_cached(
        "npm test",
        cwd=str(artefact_repo),
        runner=make_runner(calls, exit_code=1),
    )
    assert replayed["cached"] is True
    assert len(calls) == 1

    # A build-style artefact write newer than the verdict: the failure must be
    # re-executed, not replayed, and the refreshed verdict stored.
    _set_mtime(
        _materialise_shared_build(artefact_repo), first["completed_at"] + 60
    )
    rerun = run_cached(
        "npm test", cwd=str(artefact_repo), runner=make_runner(calls)
    )
    assert rerun["cached"] is False
    assert rerun["exit_code"] == 0
    assert len(calls) == 2

    # The refreshed green entry now serves (the invalidation is not sticky).
    served = run_cached(
        "npm test", cwd=str(artefact_repo), runner=make_runner(calls)
    )
    assert served["cached"] is True
    assert len(calls) == 2


def test_query_cached_misses_a_failure_after_a_build_write(
    artefact_repo: Path,
) -> None:
    """Read-only consumers (audit) also stop seeing the rebuilt-over red."""
    calls: list[str] = []
    first = run_cached(
        "npm test",
        cwd=str(artefact_repo),
        runner=make_runner(calls, exit_code=1),
    )
    assert query_cached("npm test", cwd=str(artefact_repo)) is not None

    _set_mtime(
        _materialise_shared_build(artefact_repo), first["completed_at"] + 60
    )
    assert query_cached("npm test", cwd=str(artefact_repo)) is None


def test_root_dist_write_invalidates_cached_failure(git_repo: Path) -> None:
    """AC2: the root ``dist/`` is part of the bounded artefact set too."""
    (git_repo / ".gitignore").write_text("dist/\n")
    (git_repo / "package.json").write_text(
        '{"name": "root", '
        '"dependencies": {"@worklog/shared": "file:packages/shared"}}\n'
    )
    git(git_repo, "add", ".gitignore", "package.json")
    git(git_repo, "commit", "-q", "-m", "declare a local shared dependency")
    root_dist = git_repo / "dist"
    root_dist.mkdir()
    artefact = root_dist / "index.js"
    artefact.write_text("// built\n")

    calls: list[str] = []
    first = run_cached(
        "npm test", cwd=str(git_repo), runner=make_runner(calls, exit_code=1)
    )
    assert first["cached"] is False
    replayed = run_cached(
        "npm test", cwd=str(git_repo), runner=make_runner(calls, exit_code=1)
    )
    assert replayed["cached"] is True

    _set_mtime(artefact, first["completed_at"] + 60)
    rerun = run_cached(
        "npm test", cwd=str(git_repo), runner=make_runner(calls)
    )
    assert rerun["cached"] is False
    assert len(calls) == 2


def test_cached_failure_replayed_when_no_build_artefact_resolves(
    git_repo: Path,
) -> None:
    """AC4: a never-built checkout keeps today's replay (no re-run loop)."""
    calls: list[str] = []
    first = run_cached(
        "npm test", cwd=str(git_repo), runner=make_runner(calls, exit_code=1)
    )
    assert first["cached"] is False
    replayed = run_cached(
        "npm test", cwd=str(git_repo), runner=make_runner(calls, exit_code=1)
    )
    assert replayed["cached"] is True
    assert len(calls) == 1


def test_older_build_artefact_does_not_invalidate_cached_failure(
    artefact_repo: Path,
) -> None:
    """An artefact older than the verdict (no rebuild) keeps the failure cached."""
    calls: list[str] = []
    first = run_cached(
        "npm test",
        cwd=str(artefact_repo),
        runner=make_runner(calls, exit_code=1),
    )
    # Explicitly *older* than the verdict: nothing was rebuilt since.
    _set_mtime(
        _materialise_shared_build(artefact_repo), first["completed_at"] - 60
    )
    replayed = run_cached(
        "npm test",
        cwd=str(artefact_repo),
        runner=make_runner(calls, exit_code=1),
    )
    assert replayed["cached"] is True
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# PATH augmentation for user-installed executables (SA-0MSUZAJPC003BS66)
# ---------------------------------------------------------------------------


def test_default_runner_prepends_local_bin_to_path(git_repo: Path) -> None:
    """_default_runner must prepend ~/.local/bin to PATH for subprocess calls.

    When the audit runner spawns suite commands in a restricted environment
    (missing ~/.local/bin on PATH), user-installed executables like pytest
    must still be found (SA-0MSUZAJPC003BS66).
    """
    captured_env: dict[str, str] = {}
    original_path = os.environ.get("PATH", "")
    local_bin = os.path.expanduser("~/.local/bin")
    # Remove ~/.local/bin from PATH to simulate the restricted environment.
    path_parts = [p for p in original_path.split(os.pathsep) if p != local_bin]
    os.environ["PATH"] = os.pathsep.join(path_parts)

    try:
        import subprocess as sp
        orig_run = sp.run

        def fake_run(cmd, **kwargs):
            captured_env["PATH"] = kwargs.get("env", {}).get("PATH", "")
            return SimpleNamespace(stdout="ok\n", stderr="", returncode=0)

        sp.run = fake_run  # type: ignore[assignment]
        try:
            _default_runner("pytest -q", str(git_repo), 60)
            path_value = captured_env.get("PATH", "")
            assert path_value is not None, "PATH not captured from subprocess.run call"
            # ~/.local/bin must be first on PATH.
            assert path_value.startswith(local_bin + os.pathsep), (
                f"~/.local/bin not at front of PATH: {path_value}"
            )
        finally:
            sp.run = orig_run  # type: ignore[assignment]
    finally:
        os.environ["PATH"] = original_path


def test_scrubbed_env_dedupes_local_bin_to_front() -> None:
    """subprocess_env_with_scrubbed_overrides normalises ~/.local/bin.

    The spawned env must contain ~/.local/bin exactly once, at the front of
    PATH, even when the ambient PATH already repeats it (launcher/profile
    duplication). Without the dedupe, ``test_default_runner_skips_dup_*``
    fails on hosts whose ambient PATH already contains ~/.local/bin.
    """
    local_bin = os.path.expanduser("~/.local/bin")
    base_env = {
        **os.environ,
        "PATH": os.pathsep.join([local_bin, local_bin, "/usr/bin", local_bin]),
    }
    env = subprocess_env_with_scrubbed_overrides(base=base_env)
    parts = env["PATH"].split(os.pathsep)
    assert parts.count(local_bin) == 1, f"~/.local/bin appears {parts.count(local_bin)} times"
    assert parts[0] == local_bin


def test_scrubbed_env_preserves_env_when_no_local_bin() -> None:
    """A PATH without ~/.local/bin is front-loaded with it exactly once."""
    local_bin = os.path.expanduser("~/.local/bin")
    base_env = {**os.environ, "PATH": "/usr/bin:/bin"}
    env = subprocess_env_with_scrubbed_overrides(base=base_env)
    parts = env["PATH"].split(os.pathsep)
    assert parts.count(local_bin) == 1
    assert parts[0] == local_bin
    assert parts[1:] == ["/usr/bin", "/bin"]


def test_default_runner_skips_dup_when_local_bin_already_on_path(git_repo: Path) -> None:
    """When ~/.local/bin is already on PATH, _default_runner must not duplicate it.

    The runner checks before prepending so the path stays clean for callers
    that already have the directory configured.
    """
    captured_env: dict[str, str] = {}
    original_path = os.environ.get("PATH", "")
    # Prepend ~/.local/bin to our own PATH so it is already present.
    local_bin = os.path.expanduser("~/.local/bin")
    if local_bin not in original_path:
        os.environ["PATH"] = local_bin + os.pathsep + original_path

    try:
        import subprocess as sp
        orig_run = sp.run

        def fake_run(cmd, **kwargs):
            captured_env["PATH"] = kwargs.get("env", {}).get("PATH", "")
            return SimpleNamespace(stdout="ok\n", stderr="", returncode=0)

        sp.run = fake_run  # type: ignore[assignment]
        try:
            _default_runner("pytest -q", str(git_repo), 60)
            # Count occurrences - should be exactly one.
            parts = captured_env["PATH"].split(os.pathsep)
            count = parts.count(local_bin)
            assert count == 1, f"~/.local/bin appears {count} times in PATH: {captured_env['PATH']}"
        finally:
            sp.run = orig_run  # type: ignore[assignment]
    finally:
        os.environ["PATH"] = original_path


# ---------------------------------------------------------------------------
# Bytecode isolation for spawned suite runs (SA-0MXES24RM009A26A)
#
# A suite subprocess must never read or write bytecode inside the checkout it
# is testing. Stale in-tree ``__pycache__`` left by an earlier run (of this or
# another worktree) is consulted by the child interpreter, and pytest
# collection then reports ``import file mismatch`` / ``ImportError`` for
# identically-named test modules. The runner therefore disables bytecode
# writing (``PYTHONDONTWRITEBYTECODE``) and points the bytecode cache
# (``PYTHONPYCACHEPREFIX``) at a per-run directory outside the checkout.
# ---------------------------------------------------------------------------


def test_default_runner_isolates_bytecode_from_checkout(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The spawned environment must disable writes and rehome the cache."""
    captured_env: dict[str, str] = {}

    def fake_run(cmd, **kwargs):
        captured_env.update(kwargs.get("env", {}))
        return SimpleNamespace(stdout="ok\n", stderr="", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.delenv("PYTHONPYCACHEPREFIX", raising=False)

    _default_runner("npm test", str(git_repo), 60)

    assert captured_env.get("PYTHONDONTWRITEBYTECODE") == "1"
    prefix = captured_env.get("PYTHONPYCACHEPREFIX")
    assert prefix, "PYTHONPYCACHEPREFIX must be set for the suite subprocess"
    prefix_path = Path(prefix)
    assert prefix_path.is_absolute(), f"prefix must be absolute: {prefix}"
    assert not prefix_path.is_relative_to(git_repo.resolve()), (
        f"bytecode cache must live outside the tested checkout: {prefix}"
    )
    # The per-run prefix directory is removed when the run returns.
    assert not prefix_path.exists(), f"per-run prefix left behind: {prefix}"


def test_default_runner_keeps_caller_pycache_prefix(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicitly configured ``PYTHONPYCACHEPREFIX`` is respected."""
    captured_env: dict[str, str] = {}
    caller_prefix = str(git_repo.parent / "caller-pycache")

    def fake_run(cmd, **kwargs):
        captured_env.update(kwargs.get("env", {}))
        return SimpleNamespace(stdout="ok\n", stderr="", returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("PYTHONPYCACHEPREFIX", caller_prefix)

    _default_runner("npm test", str(git_repo), 60)

    assert captured_env.get("PYTHONPYCACHEPREFIX") == caller_prefix
    assert captured_env.get("PYTHONDONTWRITEBYTECODE") == "1"


def test_default_runner_writes_no_bytecode_into_checkout(tmp_path: Path) -> None:
    """A real child process must leave the tested checkout bytecode-free."""
    (tmp_path / "bytecode_probe.py").write_text("VALUE = 42\n")
    command = shlex.join([sys.executable, "-c", "import bytecode_probe"])

    proc = _default_runner(command, str(tmp_path), 120)

    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "__pycache__").exists(), (
        "suite subprocess wrote bytecode into the tested checkout"
    )


# ---------------------------------------------------------------------------
# Verdict provenance: explicit fingerprint binding (F4, SA-0MVQHVBCC0083VK5)
#
# The finish gate must accept a cached verdict only for the tree the commit
# will produce (parent SA-0MVL2NH1G0094FA2 AC2/AC4). The contract these tests
# pin — implemented by F8 (SA-0MVQHVBHXI007PQAB) — is:
#
#   run_cached(command, *, cwd=..., fingerprint: str | None = None, ...)
#
#   * ``fingerprint is None``  -> historical behaviour, byte for byte:
#     ``compute_git_state(cwd)`` keys the entry, kind ``"worktree"``.
#   * ``fingerprint`` supplied -> that string keys the entry and the lookup
#     (kind ``"tree"``), and the entry records its provenance kind.
#   * an entry whose recorded provenance kind is absent (legacy) or differs is
#     a MISS for a ``"tree"`` request — fail closed, never serve a verdict
#     recorded for a differently-identified tree.
# ---------------------------------------------------------------------------

#: Two distinct, opaque fingerprints standing in for would-be-commit tree SHAs.
TREE_FP_A = "a" * 40
TREE_FP_B = "b" * 40


def _write_legacy_entry(
    repo: Path,
    command: str,
    fingerprint: str,
    *,
    stdout: str = "legacy green\n",
) -> Path:
    """Write a cache entry as a *pre-provenance* version would have stored it.

    The entry predates the ``fingerprint_kind`` metadata field: it is a real
    entry (correct version, matching finger and exit code) that carries no
    statement about which kind of fingerprint keys it. A lookup requesting a
    tree fingerprint must therefore treat it as a miss (fail closed), while a
    default (loose worktree) request keeps serving it.
    """
    entry_dir = test_cache._entry_dir(command, fingerprint, repo, "full")
    entry_dir.mkdir(parents=True, exist_ok=True)
    metadata = {
        "version": test_cache._CACHE_VERSION,
        "command": normalize_test_command(command),
        "git_state": fingerprint,
        "exit_code": 0,
        "completed_at": time.time(),
        "scope": "full",
        "test_type": "full",
    }
    (entry_dir / "metadata.json").write_text(json.dumps(metadata))
    (entry_dir / "stdout.txt").write_text(stdout)
    (entry_dir / "stderr.txt").write_text("")
    return entry_dir


def test_explicit_fingerprint_mismatch_misses_and_reruns(git_repo: Path) -> None:
    """A stored verdict for another tree is a miss: the command re-runs."""
    calls: list[str] = []
    runner = make_runner(calls)
    first = run_cached("pytest", cwd=str(git_repo), fingerprint=TREE_FP_A,
                       runner=runner)
    assert first["cached"] is False
    assert first["git_state"] == TREE_FP_A

    second = run_cached("pytest", cwd=str(git_repo), fingerprint=TREE_FP_B,
                        runner=runner)
    assert second["cached"] is False, "a foreign fingerprint must never hit"
    assert second["git_state"] == TREE_FP_B
    assert len(calls) == 2, "the command must re-run for a foreign fingerprint"


def test_explicit_fingerprint_match_within_ttl_is_a_hit(git_repo: Path) -> None:
    """An identical fingerprint inside the TTL reuses the entry — no spawn."""
    calls: list[str] = []
    runner = make_runner(calls)
    first = run_cached("pytest", cwd=str(git_repo), fingerprint=TREE_FP_A,
                       runner=runner)
    assert first["cached"] is False

    second = run_cached("pytest", cwd=str(git_repo), fingerprint=TREE_FP_A,
                        runner=runner)
    assert second["cached"] is True
    assert second["completed_at"] == first["completed_at"]
    assert len(calls) == 1, "a matching fingerprint must not re-execute"


def test_identical_fingerprint_outside_ttl_misses_and_reruns(
    git_repo: Path,
) -> None:
    """A matching fingerprint is not enough: a stale entry still misses.

    Provenance narrows *which* entry may be served; it must not extend its
    lifetime. An entry recorded days ago for the same tree is still stale and
    the suite must run again.
    """
    calls: list[str] = []
    runner = make_runner(calls)
    first = run_cached("pytest", cwd=str(git_repo), fingerprint=TREE_FP_A,
                       runner=runner)
    assert first["cached"] is False

    entry_dir = test_cache._entry_dir("pytest", TREE_FP_A, git_repo, "full")
    metadata = json.loads((entry_dir / "metadata.json").read_text())
    metadata["completed_at"] = time.time() - 10 * 24 * 60 * 60
    (entry_dir / "metadata.json").write_text(json.dumps(metadata))

    second = run_cached("pytest", cwd=str(git_repo), fingerprint=TREE_FP_A,
                        runner=runner)
    assert second["cached"] is False, "an expired entry must never be served"
    assert len(calls) == 2


def test_legacy_entry_without_provenance_misses_for_a_tree_fingerprint(
    git_repo: Path,
) -> None:
    """Fail closed: a provenance-less entry never satisfies a tree request."""
    _write_legacy_entry(git_repo, "pytest", TREE_FP_A)
    calls: list[str] = []
    runner = make_runner(calls)

    result = run_cached("pytest", cwd=str(git_repo), fingerprint=TREE_FP_A,
                        runner=runner)

    assert result["cached"] is False, (
        "an entry without provenance metadata must never be served as a "
        "tree-bound verdict"
    )
    assert len(calls) == 1, "the provenance-less entry must be bypassed"


def test_default_request_keeps_loose_worktree_fingerprint_semantics(
    git_repo: Path,
) -> None:
    """Existing consumers are untouched: no override => historical behaviour.

    Without an explicit fingerprint the cache keys by ``compute_git_state``
    and keeps serving entries that predate provenance metadata — the test
    skill CLI, audit and pre-push paths must be byte-for-byte unaffected by
    the provenance work (F8 AC3).
    """
    calls: list[str] = []
    runner = make_runner(calls)
    loose_state = compute_git_state(str(git_repo))
    first = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert first["cached"] is False
    assert first["git_state"] == loose_state

    second = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert second["cached"] is True
    assert len(calls) == 1

    # A legacy entry (no provenance metadata) at the loose state is still a hit.
    _write_legacy_entry(git_repo, "node --test", loose_state, stdout="legacy\n")
    legacy = run_cached("node --test", cwd=str(git_repo), runner=runner)
    assert legacy["cached"] is True
    assert legacy["stdout"] == "legacy\n"
    assert len(calls) == 1, "a legacy entry must still be served by default"


def test_unfingerprinted_caller_keeps_the_byte_identical_worktree_key(
    git_repo: Path,
) -> None:
    """AC4: unfingerprinted callers' cache keys are byte for byte unchanged.

    Asserted explicitly, not merely implied: the historical key is the
    SHA-256 prefix (32 hex chars) of ``normalized-command NUL git-state``,
    and an unfingerprinted ``run_cached`` must deposit its entry exactly
    there — the tree namespace at the *same string* is a different entry, and
    a tree request at it still misses (SA-0MW7C6AYO0062GJB AC4).
    """
    calls: list[str] = []
    runner = make_runner(calls)
    loose_state = compute_git_state(str(git_repo))
    normalized = normalize_test_command("pytest")
    expected_key = hashlib.sha256(
        f"{normalized}\x00{loose_state}".encode()
    ).hexdigest()[:32]

    result = run_cached("pytest", cwd=str(git_repo), runner=runner)

    assert result["git_state"] == loose_state
    assert result["fingerprint_kind"] == FINGERPRINT_KIND_WORKTREE
    expected_dir = cache_dir(git_repo) / expected_key
    assert expected_dir.is_dir(), (
        "the unfingerprinted run must deposit its entry at the historical "
        "byte-identical key location"
    )
    assert (expected_dir / "metadata.json").exists()
    # The tree namespace at the same string is a miss: provenance is part of
    # the request, so the loose entry is never tree evidence (and vice versa).
    assert lookup(
        "pytest", loose_state, cwd=str(git_repo), fingerprint_kind=FINGERPRINT_KIND_TREE
    ) is None
    # And the fingerprint-kind-agnostic historical lookup still reads it.
    assert lookup("pytest", loose_state, cwd=str(git_repo)) is not None


# ---------------------------------------------------------------------------
# Tree-state fingerprint: ``git write-tree`` on an explicit index (F8)
#
# The finish gate stages the change set into a temporary index, so the tree the
# commit will produce is ``git write-tree`` of that index — a value no loose
# working-tree fingerprint can express (generated, gitignored metadata moves the
# on-disk tree without moving the loose state; see
# ``test_generated_metadata_is_invisible_to_the_git_state_fingerprint``).
# ``compute_tree_state`` is that fingerprint, and ``run_cached`` binds verdict
# acceptance to it.
# ---------------------------------------------------------------------------


def _git_with_index(repo: Path, index_file: Path, *args: str) -> str:
    """Run ``git <args>`` in *repo* against *index_file*, returning stdout."""
    env = fixture_git_env()
    env["GIT_INDEX_FILE"] = str(index_file)
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )
    return proc.stdout


def _temp_index(repo: Path, *, stage_change: bool = True) -> Path:
    """A temporary index seeded from HEAD, optionally with the change set applied.

    Mirrors what the finish gate builds (``read-tree HEAD`` then ``git add -A``)
    without touching the repository's real index.
    """
    index_path = repo.parent / f"probe-{os.getpid()}-{time.time_ns()}.index"
    _git_with_index(repo, index_path, "read-tree", "HEAD")
    if stage_change:
        _git_with_index(repo, index_path, "add", "-A")
    return index_path


def _head_tree(repo: Path) -> str:
    """The tree SHA of HEAD's commit."""
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=fixture_git_env(),
    )
    return proc.stdout.strip()


def test_compute_tree_state_returns_the_staged_index_tree_sha(
    git_repo: Path,
) -> None:
    """The fingerprint is exactly what ``git write-tree`` reports for that index."""
    (git_repo / "tracked.txt").write_text("two\n", encoding="utf-8")
    (git_repo / "added.txt").write_text("brand new\n", encoding="utf-8")
    index_path = _temp_index(git_repo)

    tree = compute_tree_state(index_path, cwd=git_repo)

    assert tree == _git_with_index(git_repo, index_path, "write-tree").strip()
    assert len(tree) == 40, tree
    assert tree != _head_tree(git_repo), "the staged change set must be visible"
    # The real index was never touched: it still produces HEAD's tree.
    assert _git_with_index(git_repo, git_repo / ".git" / "index", "write-tree").strip() == _head_tree(
        git_repo
    )


def test_compute_tree_state_reads_the_index_not_the_working_tree(
    git_repo: Path,
) -> None:
    """An unstaged edit is invisible: the tree is the index's, not the worktree's."""
    (git_repo / "tracked.txt").write_text("dirty but unstaged\n", encoding="utf-8")
    index_path = _temp_index(git_repo, stage_change=False)

    assert compute_tree_state(index_path, cwd=git_repo) == _head_tree(git_repo)


def test_compute_tree_state_raises_for_an_unusable_index(git_repo: Path) -> None:
    """An unreadable index fails loudly instead of yielding a phantom tree."""
    index_path = git_repo.parent / "not-an-index"
    index_path.write_text("this is not a git index\n", encoding="utf-8")

    with pytest.raises(RuntimeError) as excinfo:
        compute_tree_state(index_path, cwd=git_repo)

    assert str(index_path) in str(excinfo.value), excinfo.value


def test_tree_fingerprint_binding_ignores_loose_worktree_churn(
    git_repo: Path,
) -> None:
    """A tree-bound verdict is keyed by the staged tree, not the loose state.

    The gate hands ``run_cached`` the would-be-commit tree SHA. Churn the
    commit cannot see — untracked files, unstaged edits — moves the loose
    fingerprint but not the tree, so it must not evict a verdict recorded for
    that tree, and a default request must still miss it.
    """
    (git_repo / "tracked.txt").write_text("staged\n", encoding="utf-8")
    index_path = _temp_index(git_repo)
    tree = compute_tree_state(index_path, cwd=git_repo)
    calls: list[str] = []
    runner = make_runner(calls)
    first = run_cached("pytest", cwd=str(git_repo), fingerprint=tree, runner=runner)
    assert first["cached"] is False
    assert first["git_state"] == tree
    assert first["fingerprint_kind"] == "tree"
    loose_before = compute_git_state(str(git_repo))

    (git_repo / "untracked.txt").write_text("loose churn\n", encoding="utf-8")
    assert compute_git_state(str(git_repo)) != loose_before

    second = run_cached("pytest", cwd=str(git_repo), fingerprint=tree, runner=runner)
    assert second["cached"] is True
    assert second["completed_at"] == first["completed_at"]
    assert len(calls) == 1, "tree-bound state did not change, so nothing re-ran"

    # The loose-state key is genuinely different: a default request misses.
    default = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert default["cached"] is False
    assert default["fingerprint_kind"] == "worktree"
    assert len(calls) == 2


def test_tree_bound_entry_never_satisfies_a_loose_request(git_repo: Path) -> None:
    """Provenance is symmetric: a tree-keyed verdict is not loose-state evidence.

    The two fingerprints live in different namespaces even when their strings
    collide, so an entry recorded for a tree can never be served to a consumer
    that asked about the loose working tree (and vice versa: see
    ``test_legacy_entry_without_provenance_misses_for_a_tree_fingerprint``).
    """
    calls: list[str] = []
    runner = make_runner(calls)
    loose_state = compute_git_state(str(git_repo))
    # Force a collision: the tree request uses the loose fingerprint's string.
    primed = run_cached("pytest", cwd=str(git_repo), fingerprint=loose_state, runner=runner)
    assert primed["cached"] is False
    assert primed["fingerprint_kind"] == "tree"

    assert lookup("pytest", loose_state, cwd=str(git_repo)) is None, (
        "a tree verdict must never be served as loose-state evidence"
    )
    tree_hit = lookup(
        "pytest", loose_state, cwd=str(git_repo), fingerprint_kind="tree"
    )
    assert tree_hit is not None and tree_hit["cached"] is True


def test_query_cached_with_explicit_tree_fingerprint_reads_a_tree_entry(
    git_repo: Path,
) -> None:
    """A read-only consumer can look up a tree-keyed verdict (SA-0MWAXC5TD00461FN).

    The dev-push gate records its verdict under the pushed commit's tree SHA
    with ``fingerprint_kind="tree"``. ``query_cached`` historically only
    computed the loose worktree fingerprint, so that verdict was invisible to
    every read-only consumer (post-push verification and the audit path), and
    post-push verification reported a false ``missing`` verdict on every
    successful push. Passing the explicit fingerprint + kind makes the tree
    entry reachable without changing the default (loose) behaviour.
    """
    calls: list[str] = []
    runner = make_runner(calls)
    tree = gs.run_git(
        git_repo, ["rev-parse", "HEAD^{tree}"], check=True
    ).stdout.strip()
    primed = run_cached(
        "pytest", cwd=str(git_repo), fingerprint=tree, runner=runner
    )
    assert primed["fingerprint_kind"] == "tree"
    assert calls == [primed["command"]]

    # The default (loose) query stays a miss: a tree entry is never loose
    # evidence, so the historical semantics are preserved byte for byte.
    assert query_cached("pytest", cwd=str(git_repo)) is None

    # The explicit tree query finds it, and executes nothing.
    hit = query_cached(
        "pytest",
        cwd=str(git_repo),
        fingerprint=tree,
        fingerprint_kind=FINGERPRINT_KIND_TREE,
    )
    assert hit is not None and hit["cached"] is True
    assert hit["fingerprint_kind"] == "tree"
    assert calls == [primed["command"]], (
        "a read-only query must never execute the suite"
    )

    # A fingerprint recorded under the wrong kind is a miss, never a hit.
    assert query_cached(
        "pytest", cwd=str(git_repo), fingerprint=tree
    ) is None


# ---------------------------------------------------------------------------
# Mid-run checkout movement: state_changed_during_run (regression harness)
# ---------------------------------------------------------------------------
#
# TDD harness for SA-0MW3FF18I003KGZE (AC5), tracking child SA-0MW3GCHEL001G8CP.
#
# A full-suite run started in a shared checkout can be corrupted *mid-run* when
# another session's ``implement.py finish`` fast-forwards that checkout: vitest
# imports test files lazily, so the run executes the new test files against the
# old sources and reports failures that exist in neither tree. ``run_cached()``
# reconciles nothing today — it stores the mixed verdict under the *post-run*
# state, so the corrupted result becomes the cached evidence for the incoming
# commit (the 2026-11-03 entry: 13 failures cached against the new commit).
#
# The tests below reproduce the incident deterministically by injecting a
# runner stub that moves the checkout while the call is in flight, and they pin
# the contract the implementation children are being written against:
#
#   ``run_cached()`` returns ``state_changed_during_run=None`` normally; on a
#   mid-run move it returns
#   ``{"notice_code": "state_changed_during_run", "checkout": <abs path>,
#      "before_commit": <sha>, "after_commit": <sha>, "message": <human text>}``,
#   the run is non-green with the distinct exported
#   ``test_cache.STATE_CHANGED_EXIT_CODE`` (75, ``EX_TEMPFAIL``) whatever the
#   stub exited with, ``cached`` is ``False``, ``git_state`` is empty, and no
#   cache entry is written under the pre-run *or* post-run fingerprint.
#
# Controls pin the boundaries: a stable run keeps today's store/hit behaviour
# byte for byte, attributable foreign churn (a path that was already dirty when
# the run started and another session commits it while the run is in flight) is
# never flagged, and a tracked-file rewrite with an unchanged ``HEAD`` is a move
# too (the Q2 = b dimension).
#
# ``xfail(strict=True)`` makes this harness a live red-first net: the tests are
# expected to fail until the contract exists, and ``strict`` turns an
# unexpectedly-passing test into a failure, so an implementation must remove
# this marker (and the marker can never be forgotten).



def _head(repo: Path) -> str:
    """Return the full HEAD commit sha of *repo*."""
    return gs.run_git(repo, ("rev-parse", "HEAD"), check=True).stdout.strip()


def _entry_dir(repo: Path, git_state: str, command: str = "pytest") -> Path:
    """Return the cache entry directory *command* would occupy at *git_state*."""
    return cache_dir(repo) / cache_key(normalize_test_command(command), git_state)


def _commit_tracked(repo: Path, content: str, message: str) -> str:
    """Rewrite a tracked path and commit it, returning the new commit sha.

    Stands in for another session's ``finish`` fast-forward: ``HEAD`` and the
    tracked file move together, so ``git status`` is clean before and after.
    """
    (repo / "tracked.txt").write_text(content, encoding="utf-8")
    return gs.commit_all(repo, message)


@pytest.fixture
def movable_checkout(tmp_path: Path) -> Path:
    """A real checkout a runner stub can move mid-run (shared git_sandbox)."""
    repo = gs.init_repo(tmp_path / "checkout", sandbox_root=tmp_path)
    (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
    gs.commit_all(repo, "init")
    return repo


class TestStateChangedDuringRun:
    """A checkout that moves mid-run is reported and its evidence quarantined."""

    def test_mid_run_move_is_flagged_with_the_resolved_checkout_and_commits(
        self, movable_checkout: Path
    ) -> None:
        """The notice names the code, the checkout and both commits."""
        before_commit = _head(movable_checkout)
        calls: list[str] = []

        def runner(command: str, cwd: str | Path, timeout: int) -> SimpleNamespace:
            calls.append(command)
            _commit_tracked(
                movable_checkout, "moved\n", "concurrent finish fast-forward"
            )
            return SimpleNamespace(stdout=SUCCESS_OUTPUT, stderr="", returncode=0)

        result = run_cached("pytest", cwd=str(movable_checkout), runner=runner)

        after_commit = _head(movable_checkout)
        assert after_commit != before_commit, "the fixture must really move HEAD"
        assert len(calls) == 1

        notice = result["state_changed_during_run"]
        assert notice is not None, "a mid-run checkout move must be reported"
        assert notice["notice_code"] == "state_changed_during_run"
        assert Path(notice["checkout"]) == movable_checkout.resolve()
        assert notice["before_commit"] == before_commit
        assert notice["after_commit"] == after_commit
        assert notice["message"].strip(), "the notice carries a human message"

    def test_mid_run_move_is_non_green_with_the_state_changed_exit_code(
        self, movable_checkout: Path
    ) -> None:
        """A moved run is non-green and never a test failure, even on a red stub."""
        assert test_cache.STATE_CHANGED_EXIT_CODE == 75, "EX_TEMPFAIL"
        red_output = "FAILED tests/test_thing.py::test_thing - AssertionError\n"

        def runner(command: str, cwd: str | Path, timeout: int) -> SimpleNamespace:
            _commit_tracked(
                movable_checkout, "moved\n", "concurrent finish fast-forward"
            )
            return SimpleNamespace(stdout=red_output, stderr="", returncode=1)

        result = run_cached("pytest", cwd=str(movable_checkout), runner=runner)

        assert result["state_changed_during_run"] is not None
        assert result["exit_code"] == test_cache.STATE_CHANGED_EXIT_CODE, (
            "the flagged run's exit code replaces the stub's parseable-failure "
            "exit code, so no consumer can read it as a test verdict"
        )
        assert result["cached"] is False

    def test_mid_run_move_writes_no_cache_entry_under_either_state(
        self, movable_checkout: Path
    ) -> None:
        """Quarantine: neither the pre-run nor the post-run state is keyed."""
        pre_state = compute_git_state(str(movable_checkout))
        pre_commit = _head(movable_checkout)

        def runner(command: str, cwd: str | Path, timeout: int) -> SimpleNamespace:
            _commit_tracked(
                movable_checkout, "moved\n", "concurrent finish fast-forward"
            )
            return SimpleNamespace(stdout=SUCCESS_OUTPUT, stderr="", returncode=0)

        result = run_cached("pytest", cwd=str(movable_checkout), runner=runner)

        assert _head(movable_checkout) != pre_commit, "the fixture must move HEAD"
        post_state = compute_git_state(str(movable_checkout))
        assert post_state != pre_state

        assert lookup("pytest", pre_state, cwd=str(movable_checkout)) is None
        assert lookup("pytest", post_state, cwd=str(movable_checkout)) is None
        assert not _entry_dir(movable_checkout, pre_state).exists(), (
            "no entry directory may exist for the pre-run state"
        )
        assert not _entry_dir(movable_checkout, post_state).exists(), (
            "no entry directory may exist for the post-run state"
        )
        assert query_cached("pytest", cwd=str(movable_checkout)) is None
        assert result["git_state"] == "", "a quarantined run keys no state"

    def test_stable_run_stores_and_is_served_from_cache_without_a_flag(
        self, movable_checkout: Path
    ) -> None:
        """Control (a): no movement keeps today's store/hit behaviour exactly."""
        calls: list[str] = []
        runner = make_runner(calls, output=SUCCESS_OUTPUT, exit_code=3)

        first = run_cached("pytest", cwd=str(movable_checkout), runner=runner)
        assert first["state_changed_during_run"] is None
        assert first["cached"] is False
        assert first["exit_code"] == 3, "the stub's exit code is preserved"
        assert first["stdout"] == SUCCESS_OUTPUT, "the stub's output is preserved"
        assert _entry_dir(movable_checkout, first["git_state"]).is_dir()

        second = run_cached("pytest", cwd=str(movable_checkout), runner=runner)
        assert second["state_changed_during_run"] is None
        assert second["cached"] is True
        assert second["exit_code"] == 3
        assert second["stdout"] == SUCCESS_OUTPUT
        assert second["completed_at"] == first["completed_at"]
        assert len(calls) == 1, "the second call must be served from cache"

    def test_attributed_foreign_churn_is_not_flagged_and_stores(
        self, movable_checkout: Path
    ) -> None:
        """Control (b): churn another session resolves mid-run is not a move.

        The tracked path was already dirty when the run started and another
        session commits that same work while the run is in flight: the whole
        difference is the start-dirty -> end-clean resolution, which the shared
        attribution explains, so the run stores and is never flagged
        (SA-0MUIJAHXS003M7BG false-positive class).
        """
        (movable_checkout / "tracked.txt").write_text(
            "another session WIP\n", encoding="utf-8"
        )
        before_commit = _head(movable_checkout)
        calls: list[str] = []

        def runner(command: str, cwd: str | Path, timeout: int) -> SimpleNamespace:
            calls.append(command)
            gs.commit_all(movable_checkout, "another session commits its own WIP")
            return SimpleNamespace(stdout=SUCCESS_OUTPUT, stderr="", returncode=0)

        result = run_cached("pytest", cwd=str(movable_checkout), runner=runner)

        assert _head(movable_checkout) != before_commit, (
            "the fixture must really move HEAD (via the other session's commit)"
        )
        assert result["state_changed_during_run"] is None
        assert result["cached"] is False
        assert result["exit_code"] == 0
        assert _entry_dir(movable_checkout, result["git_state"]).is_dir(), (
            "attributed churn still stores its entry"
        )
        entry = query_cached("pytest", cwd=str(movable_checkout))
        assert entry is not None
        assert entry["stdout"] == SUCCESS_OUTPUT
        assert len(calls) == 1

    def test_tracked_rewrite_with_unchanged_head_is_flagged(
        self, movable_checkout: Path
    ) -> None:
        """Control (c): the tracked tree moving without HEAD is a move too."""
        before_commit = _head(movable_checkout)
        pre_state = compute_git_state(str(movable_checkout))

        def runner(command: str, cwd: str | Path, timeout: int) -> SimpleNamespace:
            (movable_checkout / "tracked.txt").write_text(
                "rewritten mid-run\n", encoding="utf-8"
            )
            return SimpleNamespace(stdout=SUCCESS_OUTPUT, stderr="", returncode=0)

        result = run_cached("pytest", cwd=str(movable_checkout), runner=runner)

        assert _head(movable_checkout) == before_commit, "HEAD must not move here"
        notice = result["state_changed_during_run"]
        assert notice is not None, "a HEAD-less tracked-tree rewrite is a move"
        assert notice["notice_code"] == "state_changed_during_run"
        assert notice["before_commit"] == before_commit
        assert notice["after_commit"] == before_commit
        assert result["exit_code"] == test_cache.STATE_CHANGED_EXIT_CODE
        assert result["cached"] is False

        post_state = compute_git_state(str(movable_checkout))
        assert post_state != pre_state
        assert lookup("pytest", pre_state, cwd=str(movable_checkout)) is None
        assert lookup("pytest", post_state, cwd=str(movable_checkout)) is None
        assert not _entry_dir(movable_checkout, pre_state).exists()
        assert not _entry_dir(movable_checkout, post_state).exists()


# ---------------------------------------------------------------------------
# Change-set keying (SA-0MWFJS9OL001ZTTC)
#
# A lost dev-push race rebases the commit onto a concurrently advanced parent:
# the commit and its tree are rewritten, the patch is not. These tests pin the
# key that survives that rebase and the safety property that keeps it from ever
# reusing a verdict for genuinely different content.
# ---------------------------------------------------------------------------


def _rev(repo: Path, rev: str) -> str:
    """Full commit sha of *rev* in *repo*."""
    return gs.run_git(repo, ["rev-parse", rev], check=True).stdout.strip()


def _tree_of(repo: Path, rev: str) -> str:
    """Tree sha of *rev* in *repo*."""
    return gs.run_git(repo, ["rev-parse", f"{rev}^{{tree}}"], check=True).stdout.strip()


@pytest.fixture
def change_set_repo(tmp_path: Path) -> Path:
    """*dev* = A (``file.txt`` two lines); *feature* = B (appends a line).

    The feature patch appends to ``file.txt``, so a later upstream edit that
    prepends to the same file still applies cleanly — the case where a rebase
    succeeds but the base content the patch applies to has changed.
    """
    repo = gs.init_repo(tmp_path / "change-set-repo")
    (repo / "file.txt").write_text("a\nb\n", encoding="utf-8")
    gs.commit_all(repo, "A")
    git(repo, "checkout", "-q", "-b", "feature")
    (repo / "file.txt").write_text("a\nb\nc\n", encoding="utf-8")
    gs.commit_all(repo, "B")
    return repo


def _advance_dev(repo: Path, path: str, content: str, message: str) -> str:
    """Commit *content* at *path* on ``dev`` (feature branch left checked out)."""
    git(repo, "checkout", "-q", "dev")
    (repo / path).write_text(content, encoding="utf-8")
    sha = gs.commit_all(repo, message)
    git(repo, "checkout", "-q", "feature")
    return sha


def test_change_set_fingerprint_survives_a_rebase(change_set_repo: Path) -> None:
    """A rebase onto an advanced dev keeps the patch's fingerprint.

    The pre-lock case (HEAD is ``dev``, the target is the would-be commit tree)
    and the dev-push gate's case (HEAD *is* the pushed commit) must derive the
    same key for a pure rebase — that is what makes the lost-race verdict
    reusable. The base trees provably differ, so the equality comes from the
    patch, not from an unchanged tree.
    """
    repo = change_set_repo
    would_be_tree = _tree_of(repo, "feature")
    git(repo, "checkout", "-q", "dev")
    before = compute_change_set_state(
        repo, target_tree=would_be_tree, base_ref="dev"
    )
    assert before is not None
    assert before["base_tree"] == _tree_of(repo, "dev")

    _advance_dev(repo, "unrelated.txt", "unrelated\n", "A2 (unrelated file)")
    pre_rebase = _rev(repo, "feature")
    git(repo, "rebase", "-q", "dev")
    rebased = _rev(repo, "feature")
    rebased_tree = _tree_of(repo, "feature")

    assert rebased != pre_rebase, "the fixture must actually rewrite the commit"
    assert rebased_tree != would_be_tree, "the rebase must produce a new tree"
    after = compute_change_set_state(repo, target_tree=rebased_tree, base_ref="dev")
    assert after is not None
    assert after["base_tree"] != before["base_tree"], (
        "the base really advanced — the hit comes from the patch, not the tree"
    )
    assert after["fingerprint"] == before["fingerprint"]
    assert after["paths"] == before["paths"] == ["file.txt"]


def test_change_set_fingerprint_survives_the_push_landing(
    change_set_repo: Path,
) -> None:
    """The key is unchanged once the pushed ref advances to the commit.

    The dev-push gate records its verdict *before* the ref moves
    (``origin/dev`` is the parent). Post-push verification runs *after* the
    push updated ``origin/dev`` to the pushed commit, so the change set must
    still resolve — against the commit's first parent — or finish's own
    read-only verification would report ``missing`` and refuse the terminal
    transition.
    """
    repo = change_set_repo
    git(repo, "update-ref", "refs/remotes/origin/dev", _rev(repo, "dev"))
    pushed_tree = _tree_of(repo, "feature")
    at_gate = compute_change_set_state(repo, target_tree=pushed_tree)
    assert at_gate is not None
    assert at_gate["base_commit"] == _rev(repo, "dev")

    # The push lands: origin/dev now names the pushed commit itself.
    git(repo, "update-ref", "refs/remotes/origin/dev", _rev(repo, "feature"))
    after_push = compute_change_set_state(repo, target_tree=pushed_tree)

    assert after_push is not None, (
        "a landed commit must still have a change set (measured against its "
        "first parent), or post-push verification cannot find the verdict"
    )
    assert after_push["fingerprint"] == at_gate["fingerprint"]


def test_change_set_fingerprint_binds_the_patch_pre_image(
    change_set_repo: Path,
) -> None:
    """An upstream edit to a touched file changes the key (safety property).

    The rebase succeeds — the appended hunk still applies — but the content it
    now applies to differs. The `--full-index` pre-image object id differs, so
    the fingerprint differs and no verdict measured against the old base can
    be reused. This is the negative half of the reuse contract.
    """
    repo = change_set_repo
    would_be_tree = _tree_of(repo, "feature")
    git(repo, "checkout", "-q", "dev")
    before = compute_change_set_state(
        repo, target_tree=would_be_tree, base_ref="dev"
    )
    assert before is not None

    _advance_dev(repo, "file.txt", "z\na\nb\n", "A2 edits the touched file")
    git(repo, "checkout", "-q", "feature")
    git(repo, "rebase", "-q", "dev")  # applies cleanly: the hunk is at the end
    rebased_tree = _tree_of(repo, "feature")

    after = compute_change_set_state(repo, target_tree=rebased_tree, base_ref="dev")
    assert after is not None
    assert after["paths"] == ["file.txt"]
    assert after["fingerprint"] != before["fingerprint"], (
        "the patch applies to different pre-image content, so its verdict "
        "must not be reused"
    )


def test_empty_change_set_is_never_keyed(git_repo: Path) -> None:
    """A tree identical to its base has no patch: no (shared) empty key."""
    head_tree = _head_tree(git_repo)

    assert compute_change_set_state(git_repo, target_tree=head_tree) is None, (
        "an empty change set must not become a cache key shared by every "
        "other empty change set"
    )
    assert compute_change_set_state(git_repo, target_tree="not-a-sha") is None


def test_run_cached_serves_a_change_set_verdict_after_a_rebase(
    change_set_repo: Path,
) -> None:
    """The rebased push is served from the identical patch — no second run."""
    repo = change_set_repo
    would_be_tree = _tree_of(repo, "feature")
    git(repo, "checkout", "-q", "dev")

    calls: list[str] = []
    first = run_cached(
        "pytest",
        cwd=str(repo),
        fingerprint=would_be_tree,
        runner=make_runner(calls),
        change_set_base_ref="dev",
    )
    assert first["cached"] is False
    assert len(calls) == 1
    pre_lock = compute_change_set_state(
        repo, target_tree=would_be_tree, base_ref="dev"
    )
    assert pre_lock is not None
    assert lookup(
        "pytest",
        pre_lock["fingerprint"],
        cwd=str(repo),
        fingerprint_kind=test_cache.FINGERPRINT_KIND_CHANGE_SET,
    ) is not None, "the run must also record the change-set verdict"

    incoming = _advance_dev(
        repo, "unrelated.txt", "unrelated\n", "A2 (unrelated file)"
    )
    # SA-0MXP8JWJN002T3XA AC3: the incoming dev commit was itself gated green
    # on dev when it landed — record that green tree verdict.
    incoming_tree = _tree_of(repo, incoming)
    incoming_calls: list[str] = []
    incoming_verdict = run_cached(
        "pytest",
        cwd=str(repo),
        fingerprint=incoming_tree,
        runner=make_runner(incoming_calls),
        change_set_base_ref="dev",
    )
    assert incoming_calls and incoming_verdict["cached"] is False
    git(repo, "rebase", "-q", "dev")
    rebased_tree = _tree_of(repo, "feature")
    assert rebased_tree != would_be_tree

    second_calls: list[str] = []
    second = run_cached(
        "pytest",
        cwd=str(repo),
        fingerprint=rebased_tree,
        runner=make_runner(second_calls),
        change_set_base_ref="dev",
    )

    assert second_calls == [], (
        "a rebased commit with the identical patch must not re-execute the "
        "suite — that is the cost this change removes"
    )
    assert second["cached"] is True
    assert second["fingerprint_kind"] == test_cache.FINGERPRINT_KIND_CHANGE_SET
    assert second["reused_via_change_set"] is True
    assert second["change_set_target_tree"] == would_be_tree, (
        "the hit must say which tree the verdict was actually measured on"
    )
    # The inherited verdict is mirrored under the pushed tree's key so
    # tree-keyed consumers (post-push verification, audit) find it — but it
    # states its origin and the tree it was measured on, so it is never read
    # as directly executed tree evidence.
    mirrored = lookup(
        "pytest",
        rebased_tree,
        cwd=str(repo),
        fingerprint_kind=FINGERPRINT_KIND_TREE,
    )
    assert mirrored is not None
    assert mirrored["verdict_origin"] == "change_set_reuse"
    assert mirrored["measured_tree"] == would_be_tree
    assert mirrored["completed_at"] == second["completed_at"], (
        "mirroring must not extend the verdict's lifetime"
    )
    # AC1: the reuse records the base and target trees it was proven against.
    assert mirrored["change_set_base_commit"] == pre_lock["base_commit"]
    assert mirrored["change_set_base_tree"] == pre_lock["base_tree"]
    assert mirrored["change_set_target_tree"] == would_be_tree
    assert mirrored["change_set_paths"] == pre_lock["paths"]


def test_run_cached_never_serves_a_change_set_verdict_for_a_different_patch(
    change_set_repo: Path,
) -> None:
    """A genuine content change on the rebased commit still executes."""
    repo = change_set_repo
    would_be_tree = _tree_of(repo, "feature")
    git(repo, "checkout", "-q", "dev")

    calls: list[str] = []
    run_cached(
        "pytest",
        cwd=str(repo),
        fingerprint=would_be_tree,
        runner=make_runner(calls),
        change_set_base_ref="dev",
    )
    assert len(calls) == 1

    # The change itself is different: the rebased patch is not the measured one.
    _advance_dev(repo, "unrelated.txt", "unrelated\n", "A2 (unrelated file)")
    (repo / "file.txt").write_text("a\nb\nc\nd\n", encoding="utf-8")
    gs.commit_all(repo, "B2 changes the content")
    git(repo, "rebase", "-q", "dev")
    rebased_tree = _tree_of(repo, "feature")

    second_calls: list[str] = []
    second = run_cached(
        "pytest",
        cwd=str(repo),
        fingerprint=rebased_tree,
        runner=make_runner(second_calls),
        change_set_base_ref="dev",
    )

    assert len(second_calls) == 1, "a different patch must miss the cache"
    assert second["cached"] is False
    assert second["fingerprint_kind"] == FINGERPRINT_KIND_TREE


def test_change_set_tracking_can_be_disabled(change_set_repo: Path) -> None:
    """``track_change_set=False`` keeps the pre-change behaviour byte for byte."""
    repo = change_set_repo
    tree = _tree_of(repo, "feature")
    git(repo, "checkout", "-q", "dev")
    change_set = compute_change_set_state(
        repo, target_tree=tree, base_ref="dev"
    )
    assert change_set is not None
    calls: list[str] = []
    run_cached(
        "pytest",
        cwd=str(repo),
        fingerprint=tree,
        runner=make_runner(calls),
        track_change_set=False,
    )
    assert lookup(
        "pytest",
        change_set["fingerprint"],
        cwd=str(repo),
        fingerprint_kind=test_cache.FINGERPRINT_KIND_CHANGE_SET,
    ) is None, "no change-set entry may be written when tracking is off"


# ---------------------------------------------------------------------------
# Hang/abort preservation of green entries (SA-0MWEURY420040OMD)
# ---------------------------------------------------------------------------


def _sidecar_path(git_repo: Path, command: str, git_state: str) -> Path:
    """Resolve the abort side-car path for a command + state."""
    return (
        cache_dir(git_repo)
        / _key_for(command, git_state)
        / ABORT_SIDECAR_FILENAME
    )


def test_is_abort_result_classifies_hangs_signals_and_unparsed_exits() -> None:
    """The abort classifier distinguishes hangs/infra from real red runs."""
    # Exit 124 (bounded-runner hang) and signal kills are always aborts.
    assert is_abort_result(ABORT_EXIT_CODE) is True
    assert is_abort_result(ABORT_EXIT_CODE, "some partial output") is True
    assert is_abort_result(-9) is True
    # A green run is never an abort.
    assert is_abort_result(0) is False
    # A non-zero run WITH a parsable verdict is a genuine red run.
    assert is_abort_result(1, "FAILED tests/test_a.py::test_a - assert 1 == 2") is False
    assert is_abort_result(1, "5 failed, 3 passed in 1.2s") is False
    assert is_abort_result(1, "Test Files  1 failed (1)\nTests  2 failed (2)") is False
    assert is_abort_result(1, "# tests 3\n# pass 2\n# fail 1") is False
    assert is_abort_result(1, "not ok 1 - broken") is False
    # The retry runner's verdict is a parsable outcome even with no failing
    # test (e.g. a coverage threshold), so it is red, never an abort.
    assert (
        is_abort_result(
            1,
            '[vitest-runner] attempts=1 status=1 outcome=coverage-failed args="x"',
        )
        is False
    )
    # A hang verdict is an abort even when reported with a non-124 status.
    assert (
        is_abort_result(
            1, '[vitest-runner] attempts=1 status=1 outcome=hang args="x"'
        )
        is True
    )
    # A non-zero run with no parsable result is an infra abort.
    assert is_abort_result(1, "ENOSPC: no space left on device") is True
    assert is_abort_result(2, "") is True


def test_abort_does_not_overwrite_a_green_entry(git_repo: Path) -> None:
    """A hang/abort must preserve the green entry for the same tree."""
    state = compute_git_state(str(git_repo))
    store(
        "pytest",
        state,
        cwd=str(git_repo),
        stdout=SUCCESS_OUTPUT,
        stderr="",
        exit_code=0,
    )
    store(
        "pytest",
        state,
        cwd=str(git_repo),
        stdout="[hang-timeout] aborted\n",
        stderr="",
        exit_code=ABORT_EXIT_CODE,
        abort=True,
    )

    entry = lookup("pytest", state, cwd=str(git_repo))
    assert entry is not None
    # The green verdict survives.
    assert entry["exit_code"] == 0
    assert entry["stdout"] == SUCCESS_OUTPUT
    # And the abort is recorded alongside it, not silently discarded.
    assert _sidecar_path(git_repo, "pytest", state).is_file()
    assert entry["abort_observed"] is True
    assert entry["abort_exit_code"] == ABORT_EXIT_CODE
    assert entry["abort_completed_at"] is not None
    assert entry["abort_notice"]


def test_lookup_surfaces_the_abort_on_the_preserved_green(git_repo: Path) -> None:
    """The served green carries the abort observation and a notice."""
    calls: list[str] = []
    runner = make_runner(calls)
    first = run_cached("pytest", cwd=str(git_repo), runner=runner)
    assert first["abort_observed"] is False
    assert first["abort_notice"] == ""

    # A later run aborts on the same state; the green must be preserved.
    abort = run_cached(
        "pytest",
        cwd=str(git_repo),
        force=True,
        runner=make_runner([], "", exit_code=ABORT_EXIT_CODE),
        abort_classifier=lambda code, out, err: is_abort_result(code, out, err),
    )
    assert abort["green_preserved"] is True

    resumed = run_cached("pytest", cwd=str(git_repo), runner=make_runner([]))
    assert resumed["cached"] is True
    assert resumed["exit_code"] == 0
    assert resumed["abort_observed"] is True
    assert resumed["abort_exit_code"] == ABORT_EXIT_CODE


def test_a_red_verdict_still_overwrites_a_green_entry(git_repo: Path) -> None:
    """A genuine (non-abort) red verdict must replace the green entry."""
    state = compute_git_state(str(git_repo))
    store(
        "pytest",
        state,
        cwd=str(git_repo),
        stdout=SUCCESS_OUTPUT,
        stderr="",
        exit_code=0,
    )
    store(
        "pytest",
        state,
        cwd=str(git_repo),
        stdout="1 failed in 0.2s\n",
        stderr="",
        exit_code=1,
        abort=False,
    )
    entry = lookup("pytest", state, cwd=str(git_repo))
    assert entry is not None
    assert entry["exit_code"] == 1
    assert entry["abort_observed"] is False
    assert not _sidecar_path(git_repo, "pytest", state).exists()


def test_abort_with_no_prior_green_is_stored_normally(git_repo: Path) -> None:
    """With no green to preserve, the abort itself becomes the current entry."""
    calls: list[str] = []
    result = run_cached(
        "pytest",
        cwd=str(git_repo),
        runner=make_runner(calls, "no output\n", exit_code=ABORT_EXIT_CODE),
        abort_classifier=lambda code, out, err: is_abort_result(code, out, err),
    )
    assert result["abort_result"] is True
    assert result["green_preserved"] is False
    entry = lookup("pytest", result["git_state"], cwd=str(git_repo))
    assert entry is not None
    assert entry["exit_code"] == ABORT_EXIT_CODE
    assert entry["abort_observed"] is False


def test_expired_green_is_not_preserved_by_an_abort(git_repo: Path) -> None:
    """An abort must not resurrect a green entry that is past its TTL."""
    state = compute_git_state(str(git_repo))
    store(
        "pytest",
        state,
        cwd=str(git_repo),
        stdout=SUCCESS_OUTPUT,
        stderr="",
        exit_code=0,
        completed_at=time.time() - DEFAULT_TTL_SECONDS - 60,
    )
    store(
        "pytest",
        state,
        cwd=str(git_repo),
        stdout="[hang-timeout] aborted\n",
        stderr="",
        exit_code=ABORT_EXIT_CODE,
        abort=True,
    )
    entry = lookup("pytest", state, cwd=str(git_repo))
    assert entry is not None
    assert entry["exit_code"] == ABORT_EXIT_CODE  # the abort was written
    assert entry["abort_observed"] is False


def test_abort_under_a_different_git_state_leaves_the_green_untouched(
    git_repo: Path,
) -> None:
    """An abort keyed on another state never touches this state's green."""
    green_state = compute_git_state(str(git_repo))
    store(
        "pytest",
        green_state,
        cwd=str(git_repo),
        stdout=SUCCESS_OUTPUT,
        stderr="",
        exit_code=0,
    )
    # A different state (different key) records its abort normally.
    store(
        "pytest",
        "different-state",
        cwd=str(git_repo),
        stdout="[hang-timeout] aborted\n",
        stderr="",
        exit_code=ABORT_EXIT_CODE,
        abort=True,
    )
    green = lookup("pytest", green_state, cwd=str(git_repo))
    assert green is not None
    assert green["exit_code"] == 0
    assert green["abort_observed"] is False


def test_a_fresh_green_store_clears_a_stale_abort_sidecar(git_repo: Path) -> None:
    """A later green run supersedes the earlier abort observation."""
    state = compute_git_state(str(git_repo))
    store(
        "pytest",
        state,
        cwd=str(git_repo),
        stdout=SUCCESS_OUTPUT,
        stderr="",
        exit_code=0,
    )
    store(
        "pytest",
        state,
        cwd=str(git_repo),
        stdout="[hang-timeout]\n",
        stderr="",
        exit_code=ABORT_EXIT_CODE,
        abort=True,
    )
    assert _sidecar_path(git_repo, "pytest", state).is_file()

    store(
        "pytest",
        state,
        cwd=str(git_repo),
        stdout="fresh green run\n",
        stderr="",
        exit_code=0,
    )
    assert not _sidecar_path(git_repo, "pytest", state).exists()
    entry = lookup("pytest", state, cwd=str(git_repo))
    assert entry is not None
    assert entry["stdout"] == "fresh green run\n"
    assert entry["abort_observed"] is False


def test_run_cached_without_an_abort_classifier_never_preserves(
    git_repo: Path,
) -> None:
    """Pre-existing callers are byte-for-byte unchanged: no preservation."""
    calls: list[str] = []
    run_cached("pytest", cwd=str(git_repo), runner=make_runner(calls))
    result = run_cached(
        "pytest",
        cwd=str(git_repo),
        force=True,
        runner=make_runner(calls, "no output\n", exit_code=ABORT_EXIT_CODE),
    )
    assert result["abort_result"] is False
    assert result["green_preserved"] is False
    entry = lookup("pytest", result["git_state"], cwd=str(git_repo))
    assert entry is not None
    assert entry["exit_code"] == ABORT_EXIT_CODE


# ---------------------------------------------------------------------------
# Opt-in expired command-closure-reuse read (SA-0MXT66PDA001PCFU)
# ---------------------------------------------------------------------------


CLOSURE_COMMAND = "pytest -q -r a --disable-warnings"


def _closure_fixture(tmp_path: Path) -> tuple[Path, str, str]:
    """A hermetic repo whose closure for CLOSURE_COMMAND resolves to *digest*."""
    repo = gs.init_repo(tmp_path / "closure_repo", default_branch="dev")
    (repo / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_demo.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    gs.commit_all(repo, "seed")
    (repo / ".worklog").mkdir()
    tree = gs.run_git(
        repo, ["rev-parse", "HEAD^{tree}"], check=True
    ).stdout.strip()
    import command_closure

    digest = command_closure.compute_command_closure_digest(
        str(repo), CLOSURE_COMMAND, target_tree=tree
    )
    assert digest
    return repo, tree, digest


def test_expired_closure_reuse_entry_is_only_visible_via_opt_in(
    tmp_path: Path,
) -> None:
    """Default readers keep expiry; the opt-in path surfaces the green mirror."""
    repo, tree, digest = _closure_fixture(tmp_path)
    completed_at = time.time() - DEFAULT_TTL_SECONDS - 600
    store(
        CLOSURE_COMMAND,
        tree,
        cwd=str(repo),
        stdout="1 passed\n",
        stderr="",
        exit_code=0,
        completed_at=completed_at,
        fingerprint_kind=FINGERPRINT_KIND_TREE,
        extra_metadata={
            "verdict_origin": "command_closure_reuse",
            "measured_tree": "a" * 40,
            "command_closure": digest,
        },
    )

    assert (
        query_cached(
            CLOSURE_COMMAND,
            cwd=str(repo),
            fingerprint=tree,
            fingerprint_kind=FINGERPRINT_KIND_TREE,
        )
        is None
    )
    assert (
        lookup(
            CLOSURE_COMMAND,
            tree,
            cwd=str(repo),
            fingerprint_kind=FINGERPRINT_KIND_TREE,
        )
        is None
    )

    entry = query_cached(
        CLOSURE_COMMAND,
        cwd=str(repo),
        fingerprint=tree,
        fingerprint_kind=FINGERPRINT_KIND_TREE,
        allow_expired_closure_reuse=True,
    )
    assert entry is not None
    assert entry["verdict_origin"] == "command_closure_reuse"
    assert entry["command_closure"] == digest
    assert entry["completed_at"] == completed_at


def test_opt_in_expiry_never_surfaces_entries_without_a_closure_proof(
    tmp_path: Path,
) -> None:
    """Direct, red, and non-closure-origin expired entries still miss."""
    repo, tree, digest = _closure_fixture(tmp_path)
    expired = time.time() - DEFAULT_TTL_SECONDS - 600

    # Direct tree verdict (no closure proof).
    store(
        CLOSURE_COMMAND,
        tree,
        cwd=str(repo),
        stdout="ok\n",
        stderr="",
        exit_code=0,
        completed_at=expired,
        fingerprint_kind=FINGERPRINT_KIND_TREE,
    )
    assert (
        lookup(
            CLOSURE_COMMAND,
            tree,
            cwd=str(repo),
            fingerprint_kind=FINGERPRINT_KIND_TREE,
            allow_expired_closure_reuse=True,
        )
        is None
    )

    # Red closure-reuse entry (never surfaced past TTL).
    store(
        CLOSURE_COMMAND,
        tree,
        cwd=str(repo),
        stdout="FAILED\n",
        stderr="",
        exit_code=1,
        completed_at=expired,
        fingerprint_kind=FINGERPRINT_KIND_TREE,
        extra_metadata={
            "verdict_origin": "command_closure_reuse",
            "measured_tree": "a" * 40,
            "command_closure": digest,
        },
    )
    assert (
        query_cached(
            CLOSURE_COMMAND,
            cwd=str(repo),
            fingerprint=tree,
            fingerprint_kind=FINGERPRINT_KIND_TREE,
            allow_expired_closure_reuse=True,
        )
        is None
    )

    # Green, expired, but not a closure-reuse origin.
    store(
        CLOSURE_COMMAND,
        tree,
        cwd=str(repo),
        stdout="ok\n",
        stderr="",
        exit_code=0,
        completed_at=expired,
        fingerprint_kind=FINGERPRINT_KIND_TREE,
        extra_metadata={
            "verdict_origin": "change_set_reuse",
            "measured_tree": "a" * 40,
            "command_closure": digest,
        },
    )
    assert (
        query_cached(
            CLOSURE_COMMAND,
            cwd=str(repo),
            fingerprint=tree,
            fingerprint_kind=FINGERPRINT_KIND_TREE,
            allow_expired_closure_reuse=True,
        )
        is None
    )


def test_command_closure_reuse_refusal_proves_the_closure_digest(
    tmp_path: Path,
) -> None:
    """Refusal accepts only a matching recomputed closure digest."""
    repo, tree, digest = _closure_fixture(tmp_path)
    good = {
        "verdict_origin": "command_closure_reuse",
        "command_closure": digest,
        "measured_tree": "a" * 40,
    }
    assert (
        command_closure_reuse_refusal(
            str(repo),
            good,
            command=CLOSURE_COMMAND,
            target_tree=tree,
        )
        is None
    )
    assert (
        command_closure_reuse_refusal(
            str(repo),
            {**good, "command_closure": "0" * 64},
            command=CLOSURE_COMMAND,
            target_tree=tree,
        )
        == "closure_mismatch"
    )
    assert (
        command_closure_reuse_refusal(
            str(repo),
            {**good, "command_closure": ""},
            command=CLOSURE_COMMAND,
            target_tree=tree,
        )
        == "missing_closure_proof"
    )
    assert (
        command_closure_reuse_refusal(
            str(repo),
            {**good, "verdict_origin": "change_set_reuse"},
            command=CLOSURE_COMMAND,
            target_tree=tree,
        )
        == "not_closure_reuse"
    )
    assert (
        command_closure_reuse_refusal(
            str(repo), good, command=CLOSURE_COMMAND, target_tree=None
        )
        == "missing_target_tree"
    )
    assert (
        command_closure_reuse_refusal(
            str(repo),
            good,
            command=CLOSURE_COMMAND,
            target_tree="f" * 40,
        )
        == "closure_unresolvable"
    )


# ---------------------------------------------------------------------------
# Infrastructure failures are never deterministic red verdicts
# (SA-0MY305LUY004GLJL)
# ---------------------------------------------------------------------------


def _killed_is_infrastructure(
    command: str, exit_code: int, stdout: str, stderr: str
) -> bool:
    """Minimal classifier: a signal kill (negative exit) is infrastructure."""
    return exit_code < 0


def test_infrastructure_failure_is_withheld_from_the_cache(git_repo: Path) -> None:
    """A result the classifier marks infrastructure writes no cache entry."""
    calls: list[str] = []
    result = run_cached(
        "pytest",
        cwd=str(git_repo),
        runner=make_runner(calls, "killed\n", exit_code=-9),
        infrastructure_classifier=_killed_is_infrastructure,
    )
    assert result["infrastructure_result"] is True
    assert result["cached"] is False
    assert lookup("pytest", result["git_state"], cwd=str(git_repo)) is None
    assert query_cached("pytest", cwd=str(git_repo)) is None


def test_cached_infrastructure_failure_is_never_served(git_repo: Path) -> None:
    """A stored infrastructure failure is a miss: the suite re-executes."""
    state = compute_git_state(str(git_repo))
    store(
        "pytest",
        state,
        cwd=str(git_repo),
        stdout="killed\n",
        stderr="",
        exit_code=-9,
    )
    # The entry exists (e.g. recorded by a caller without the classifier) ...
    assert lookup("pytest", state, cwd=str(git_repo)) is not None
    calls: list[str] = []
    result = run_cached(
        "pytest",
        cwd=str(git_repo),
        runner=make_runner(calls, SUCCESS_OUTPUT),
        infrastructure_classifier=_killed_is_infrastructure,
    )
    # ... but the classifier refuses to serve it as a deterministic verdict.
    assert len(calls) == 1, "the cached infrastructure failure was served"
    assert result["cached"] is False
    assert result["exit_code"] == 0


def test_deterministic_red_is_still_stored_and_served(git_repo: Path) -> None:
    """A red the classifier does NOT mark infrastructure is cached as before."""
    calls: list[str] = []
    first = run_cached(
        "pytest",
        cwd=str(git_repo),
        runner=make_runner(calls, "1 failed in 0.2s\n", exit_code=1),
        infrastructure_classifier=_killed_is_infrastructure,
    )
    assert first["infrastructure_result"] is False
    calls.clear()
    second = run_cached(
        "pytest",
        cwd=str(git_repo),
        runner=make_runner(calls, "1 failed in 0.2s\n", exit_code=1),
        infrastructure_classifier=_killed_is_infrastructure,
    )
    assert calls == [], "the deterministic cached red should have been served"
    assert second["cached"] is True
    assert second["exit_code"] == 1
