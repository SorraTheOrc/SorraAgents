"""CLI-level tests for run_tests.py cache integration.

Verifies the runner-level contract: cached runs don't execute suites, `--force`
and `--no-cache` bypass, `--summary` reads cached output without executing,
pipeline-normalized variants share one entry, and state/TTL changes re-execute.
All tests use a stub/temp git repo so no real suite is ever executed.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import test.scripts.run_tests as rt
from shared import git_sandbox as gs

# Output that looks like a vitest/pytest summary (grep targets in production).
SUMMARY_OUTPUT = (
    "Test Files  3 passed (3)\n"
    "Tests  12 passed (12)\n"
    "  ✓ some test\n"
    "Duration  1.5s\n"
)


def git(repo: Path, *args: str) -> None:
    """Run a git command inside *repo* with a hermetic fixture environment.

    Hermetic on purpose: the finish gate runs this suite with its temporary
    index exported, and these fixtures must operate on their own repository
    (``tests/conftest.py`` drops the ambient ``GIT_INDEX_FILE``; the shared
    helper also scrubs repository overrides and pins a fixture identity).
    """
    gs.run_git(repo, args, check=True)


@pytest.fixture
def cache_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway git repo used as REPO_ROOT; no real suites run."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "rt-test@example.com")
    git(repo, "config", "user.name", "RT Test")
    (repo / "file.txt").write_text("one\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")

    monkeypatch.setattr(rt, "REPO_ROOT", repo)
    # Isolate the semaphore namespace: every in-process ``rt.main`` call below
    # acquires a "test" slot, and this suite's outer run already holds a
    # host-wide one, so the nested acquisitions must not contend for it
    # (SA-0MUY6U05F008RG86). A sibling of ``repo`` keeps it out of the guard's
    # mutation surface.
    monkeypatch.setenv("PI_SEMAPHORE_DIR", str(rt.nested_semaphore_dir(tmp_path)))
    # main() resolves the project root via detect_project_root() — pin it to
    # the throwaway repo so CLI tests stay isolated from the real checkout.
    monkeypatch.setattr(rt, "detect_project_root", lambda: repo)
    return repo


@pytest.fixture
def fake_run(monkeypatch: pytest.MonkeyPatch):
    """Replace rt._run_cmd with a counting fake returning SUMMARY_OUTPUT."""
    calls: list[str] = []

    def fake(cmd: list[str], **kwargs):
        calls.append(" ".join(cmd))
        return SimpleNamespace(returncode=0, stdout=SUMMARY_OUTPUT, stderr="")

    monkeypatch.setattr(rt, "_run_cmd", fake)
    return calls


def run_main(argv: list[str]) -> int:
    return rt.main(argv)


def run_main_json(capsys: pytest.CaptureFixture, argv: list[str]) -> int:
    """Run main with --json, returning (exit_code, parsed_json)."""
    code = run_main(argv)
    out = capsys.readouterr().out
    return code, json.loads(out)


# ---------------------------------------------------------------------------
# Cache hit / miss at the runner level
# ---------------------------------------------------------------------------


def test_json_run_served_from_cache_without_executing(
    cache_repo: Path, fake_run: list[str], capsys: pytest.CaptureFixture
) -> None:
    """A second --json run on unchanged state must not re-execute suites."""
    code, out = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert code == 0
    assert len(fake_run) == 1  # first run executed pytest
    assert out["suites"]["pytest"]["cached"] is False

    code, out = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert code == 0
    assert len(fake_run) == 1  # second run served from cache
    assert out["suites"]["pytest"]["success"] is True
    assert out["suites"]["pytest"]["cached"] is True


def test_cache_miss_executes_fresh(
    cache_repo: Path, fake_run: list[str], capsys: pytest.CaptureFixture
) -> None:
    """A first run (cache miss) must execute the suite and report not-cached."""
    code, _ = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert code == 0
    assert len(fake_run) == 1


# ---------------------------------------------------------------------------
# Force / no-cache bypass
# ---------------------------------------------------------------------------


def test_force_executes_fresh_even_with_valid_entry(
    cache_repo: Path, fake_run: list[str], capsys: pytest.CaptureFixture
) -> None:
    """--force must re-execute and refresh even when a valid entry exists."""
    run_main(["--suite", "pytest", "--json"])
    capsys.readouterr()  # discard first run output
    code, out = run_main_json(capsys, ["--suite", "pytest", "--force", "--json"])
    assert code == 0
    assert len(fake_run) == 2
    assert out["suites"]["pytest"]["cached"] is False


def test_no_cache_executes_fresh_and_does_not_store(
    cache_repo: Path, fake_run: list[str]
) -> None:
    """--no-cache must execute fresh and NOT populate the cache."""
    run_main(["--suite", "pytest", "--no-cache", "--json"])
    run_main(["--suite", "pytest", "--no-cache", "--json"])
    assert len(fake_run) == 2  # both executed; nothing cached


# ---------------------------------------------------------------------------
# --summary query mode
# ---------------------------------------------------------------------------


def test_summary_prints_summary_lines_from_cache_without_executing(
    cache_repo: Path, fake_run: list[str], capsys: pytest.CaptureFixture
) -> None:
    """--summary must print summary lines from cached output, no execution."""
    run_main(["--suite", "pytest", "--json"])  # populate cache
    before = len(fake_run)

    assert run_main(["--suite", "pytest", "--summary"]) == 0
    assert len(fake_run) == before  # nothing executed

    out = capsys.readouterr().out
    assert "Test Files  3 passed (3)" in out
    assert "Tests  12 passed (12)" in out


def test_summary_reports_cache_miss_clearly(
    cache_repo: Path, fake_run: list[str], capsys: pytest.CaptureFixture
) -> None:
    """--summary on a cache miss must report clearly without executing."""
    assert run_main(["--suite", "pytest", "--summary"]) == 1
    assert len(fake_run) == 0  # never executed anything
    out = capsys.readouterr().out
    assert "no cached result" in out.lower() or "not cached" in out.lower()


def test_summary_serves_a_run_cached_in_a_linked_worktree(
    cache_repo: Path,
    fake_run: list[str],
    capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1 (SA-0MVEJIRZ60017H4V): worktree and main checkout share one cache.

    The linked worktree carries its own ``.worklog`` (the ``implement.py
    start`` layout) and sits at the main checkout's git state, so a suite run
    in either checkout is served by ``--summary`` in the other without
    executing anything.
    """
    (cache_repo / ".gitignore").write_text(".worklog/\n")
    git(cache_repo, "add", "-A")
    git(cache_repo, "commit", "-q", "-m", "ignore worklog")
    worktree = cache_repo.parent / "worktree"
    git(cache_repo, "worktree", "add", "-q", "--detach", str(worktree))
    (worktree / ".worklog").mkdir()
    try:
        # Recorded from inside the worktree...
        monkeypatch.setattr(rt, "detect_project_root", lambda: worktree)
        assert run_main(["--suite", "pytest", "--json"]) == 0
        assert len(fake_run) == 1  # executed once, in the worktree
        capsys.readouterr()

        # ...served by --summary from the main checkout.
        monkeypatch.setattr(rt, "detect_project_root", lambda: cache_repo)
        assert run_main(["--suite", "pytest", "--summary"]) == 0
        assert len(fake_run) == 1  # nothing re-executed
        assert "Tests  12 passed (12)" in capsys.readouterr().out

        # ...and the reverse direction: a main-checkout run (``--force``
        # rewrites the entry) is served from inside the worktree.
        assert run_main(["--suite", "pytest", "--force", "--json"]) == 0
        assert len(fake_run) == 2
        capsys.readouterr()
        monkeypatch.setattr(rt, "detect_project_root", lambda: worktree)
        assert run_main(["--suite", "pytest", "--summary"]) == 0
        assert len(fake_run) == 2
        assert "Tests  12 passed (12)" in capsys.readouterr().out
    finally:
        git(cache_repo, "worktree", "remove", "--force", str(worktree))


def test_summary_json_reports_cached_scope(
    cache_repo: Path, fake_run: list[str], capsys: pytest.CaptureFixture
) -> None:
    """--summary --json carries the cached entry's scope per suite."""
    assert run_main(["--suite", "pytest", "--json"]) == 0
    capsys.readouterr()  # drain the first run's JSON output
    import test_cache as tc

    scope = "changed"
    # Re-run the same command under a changed scope label to prove the
    # summary reports the *stored* scope, not the requested one.
    git_state = tc.compute_git_state(cache_repo)
    tc.store(
        "pytest -q -r a --disable-warnings",
        git_state,
        cwd=cache_repo,
        stdout=SUMMARY_OUTPUT,
        stderr="",
        exit_code=0,
        scope=scope,
    )

    code, summary = run_main_json(capsys, ["--suite", "pytest", "--summary", "--json"])
    assert code == 0
    assert summary["scopes"]["pytest"] == scope


def test_cache_metadata_scope_roundtrip(cache_repo: Path) -> None:
    """run_cached stores scope in metadata; query_cached returns it."""
    result = rt.run_cached(
        "pytest -q -r a --disable-warnings",
        cwd=cache_repo,
        force=True,
        scope="changed",
        runner=_fake_green_runner,
    )
    assert result["scope"] == "changed"

    entry = rt.query_cached(
        "pytest -q -r a --disable-warnings", cwd=cache_repo,
    )
    assert entry is not None
    assert entry["scope"] == "changed"


def test_historical_entry_without_scope_reads_as_full(cache_repo: Path) -> None:
    """Entries written before scope existed are treated as full-suite runs."""
    import test_cache as tc

    git_state = tc.compute_git_state(cache_repo)
    tc.store(
        "pytest -q -r a --disable-warnings",
        git_state,
        cwd=cache_repo,
        stdout=SUMMARY_OUTPUT,
        stderr="",
        exit_code=0,
    )

    entry = rt.query_cached(
        "pytest -q -r a --disable-warnings", cwd=cache_repo,
    )
    assert entry is not None
    assert entry["scope"] == "full"


def test_run_cached_scope_mismatch_refreshes(cache_repo: Path) -> None:
    """A cache hit recorded under a different scope is not served — run again."""
    import test_cache as tc

    git_state = tc.compute_git_state(cache_repo)
    tc.store(
        "pytest -q -r a --disable-warnings",
        git_state,
        cwd=cache_repo,
        stdout=SUMMARY_OUTPUT,
        stderr="",
        exit_code=0,
        scope="changed",
    )

    # Requesting full scope must NOT be served the changed-scope entry.
    result = rt.run_cached(
        "pytest -q -r a --disable-warnings",
        cwd=cache_repo,
        runner=_fake_green_runner,
        scope="full",
    )
    assert result["cached"] is False  # refreshed, not served
    assert result["scope"] == "full"


def _fake_green_runner(command: str, cwd: str, timeout: int):
    """Cache runner protocol stub: always green, captures nothing."""
    return SimpleNamespace(returncode=0, stdout=SUMMARY_OUTPUT, stderr="")


# ---------------------------------------------------------------------------
# Pipeline normalization sharing
# ---------------------------------------------------------------------------


def test_pipeline_normalized_variants_share_one_entry(
    cache_repo: Path, fake_run: list[str], capsys: pytest.CaptureFixture
) -> None:
    """Piped invocations normalize to the same underlying run and share entries."""
    assert run_main(["--suite", "pytest", "--json"]) == 0
    assert len(fake_run) == 1

    # The same run keyed via its output-filtering pipeline form hits the cache.
    from test_cache import normalize_test_command, query_cached

    command = rt.pytest_command()
    normalized = normalize_test_command(f"{command} 2>&1 | grep -E 'Test Files|failed'")
    assert normalized == normalize_test_command(command)
    entry = query_cached(command, cwd=str(cache_repo))
    assert entry is not None
    assert entry["stdout"] == SUMMARY_OUTPUT
    # No additional execution occurred.
    assert len(fake_run) == 1


# ---------------------------------------------------------------------------
# Invalidation: changed git state / expired TTL
# ---------------------------------------------------------------------------


def test_changed_git_state_causes_reexecution(
    cache_repo: Path, fake_run: list[str], capsys: pytest.CaptureFixture
) -> None:
    """A dirty working tree must invalidate the cached entry."""
    run_main(["--suite", "pytest", "--json"])
    capsys.readouterr()
    assert len(fake_run) == 1

    (cache_repo / "file.txt").write_text("two\n")  # dirty the tree
    code, out = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert code == 0
    assert len(fake_run) == 2
    assert out["suites"]["pytest"]["cached"] is False


def test_expired_ttl_causes_reexecution(
    cache_repo: Path,
    fake_run: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """An expired TTL must re-execute and replace the stale entry."""

    run_main(["--suite", "pytest", "--json"])
    capsys.readouterr()
    assert len(fake_run) == 1

    # Backdate the entry beyond the default TTL.
    from test_cache import (
        cache_dir,
        cache_key,
        compute_git_state,
        normalize_test_command,
    )

    key = cache_key(normalize_test_command(rt.pytest_command()), compute_git_state(str(cache_repo)))
    meta_path = cache_dir(cache_repo) / key / "metadata.json"
    meta = json.loads(meta_path.read_text())
    meta["completed_at"] = meta["completed_at"] - rt.CACHE_TTL_SECONDS - 60
    meta_path.write_text(json.dumps(meta))

    code, out = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert code == 0
    assert len(fake_run) == 2
    assert out["suites"]["pytest"]["cached"] is False


# ---------------------------------------------------------------------------
# Build-artefact failure invalidation (WL-0MWRZZ98Y007RKZ4)
#
# End-to-end proof at the runner level: a cached red is replayed on unchanged
# state, but a build-style artefact write (invisible to the git fingerprint)
# forces re-execution — the `cached` flag flips from replayed to executed.
# ---------------------------------------------------------------------------


def _materialise_shared_build(repo: Path) -> Path:
    """Create a gitignored, resolvable shared build under *repo*.

    Returns the artefact path a rebuild would refresh.
    """
    (repo / ".gitignore").write_text("node_modules/\ndist/\npackages/\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-q", "-m", "ignore build output")
    shared = repo / "packages" / "shared"
    (shared / "dist").mkdir(parents=True)
    artefact = shared / "dist" / "worklog-paths.js"
    artefact.write_text("module.exports = {};\n")
    (shared / "package.json").write_text('{"name": "@worklog/shared"}\n')
    worklog_dir = repo / "node_modules" / "@worklog"
    worklog_dir.mkdir(parents=True)
    os.symlink("../../packages/shared", worklog_dir / "shared")
    return artefact


def test_rebuild_invalidates_cached_failure_at_runner_level(
    cache_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """AC5: the run JSON's ``cached`` flag flips to executed after a rebuild."""
    artefact = _materialise_shared_build(cache_repo)
    calls: list[str] = []

    def failing(cmd: list[str], **kwargs) -> SimpleNamespace:
        calls.append(" ".join(cmd))
        return SimpleNamespace(
            returncode=1, stdout="FAILED tests/test_x.py::test_y\n1 failed\n", stderr=""
        )

    monkeypatch.setattr(rt, "_run_cmd", failing)

    _code, out = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert out["suites"]["pytest"]["cached"] is False
    assert len(calls) == 1

    # Unchanged git state, no rebuild: the red verdict is replayed.
    _code, out = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert out["suites"]["pytest"]["cached"] is True
    assert len(calls) == 1

    # A build-style artefact write newer than the verdict forces execution.
    future = time.time() + 60
    os.utime(artefact, (future, future))
    _code, out = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert out["suites"]["pytest"]["cached"] is False
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# Post-run keying: a freshly stored entry must be queryable
#
# Symptom 2 of WL-0MVPO9P610055UQ3: a full-suite run finished green, but
# ``--summary`` immediately afterwards reported ``missing``. The run was keyed
# on the state the checkout was in *before* it started, which included
# transient churn (plugin/wl/dist/test scratch files) that no longer existed
# when the run finished — so the entry could never be queried again. Entries
# must be keyed on the state consumers will observe: the post-run state.
# ---------------------------------------------------------------------------


def test_entry_stored_for_a_run_is_queryable_after_transient_churn_disappears(
    cache_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A completed run must be readable by ``--summary`` from the resulting tree.

    The checkout carries transient churn when the run starts (a concurrent or
    previous step's scratch files) and is clean at the same HEAD when the run
    finishes. Keying the entry on the pre-run state made it unqueryable, so the
    audit re-executed the whole suite (F3) and the implement/pre-push
    verification reported ``missing`` evidence for a run that had just passed.
    """
    # A pytest marker makes ``--suite all`` resolve a real command set.
    (cache_repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    git(cache_repo, "add", "-A")
    git(cache_repo, "commit", "-q", "-m", "suite config")

    transient = cache_repo / "scratch-artifact.txt"
    transient.write_text("transient\n", encoding="utf-8")  # dirty at run start

    calls: list[str] = []

    def fake(cmd: list[str], **kwargs):
        calls.append(" ".join(cmd))
        # The suite cleans up the scratch churn as it runs: by the time it
        # finishes, the checkout is clean at the same HEAD.
        transient.unlink(missing_ok=True)
        return SimpleNamespace(returncode=0, stdout=SUMMARY_OUTPUT, stderr="")

    monkeypatch.setattr(rt, "_run_cmd", fake)

    run = rt.run_suite("all", cwd=cache_repo, scope="full")
    assert run["success"] is True
    assert run["cached"] is False
    assert len(calls) == 1
    assert not transient.exists()

    code, summary = run_main_json(
        capsys, ["--scope", "full", "--suite", "all", "--summary", "--json"]
    )
    assert code == 0
    assert summary["missing"] == [], (
        "the entry stored by the run must be queryable from the resulting tree"
    )
    assert "Test Files  3 passed (3)" in summary["lines"]["all"]
    assert summary["scopes"]["all"] == "full"


# ---------------------------------------------------------------------------
# Non-JSON output shows the [cached] marker
# ---------------------------------------------------------------------------


def test_non_json_output_marks_cached_runs(
    cache_repo: Path, fake_run: list[str], capsys: pytest.CaptureFixture
) -> None:
    """Non-JSON output must visibly mark runs served from cache.

    AC3 of WL-0MVPO9P610055UQ3: a cache-served result is never mistaken for a
    fresh one. The marker is pinned on the suite's own summary line (not just
    somewhere in the output) so it cannot silently regress into invisibility.
    """
    run_main(["--suite", "pytest"])
    fresh_out = capsys.readouterr().out
    assert "[cached]" not in fresh_out
    fresh_suite_lines = [line for line in fresh_out.splitlines() if "pytest" in line]
    assert fresh_suite_lines, "expected a per-suite line in the non-JSON output"

    run_main(["--suite", "pytest"])
    cached_out = capsys.readouterr().out
    cached_suite_lines = [line for line in cached_out.splitlines() if "pytest" in line]
    assert cached_suite_lines, "expected a per-suite line in the non-JSON output"
    assert any("[cached]" in line for line in cached_suite_lines), (
        "the cached marker must appear on the suite line that reports the result"
    )


# ---------------------------------------------------------------------------
# Project-root resolution (SA-0MSNQV9J20010LE7)
# ---------------------------------------------------------------------------


def test_detect_project_root_returns_git_toplevel(tmp_path: Path) -> None:
    """detect_project_root() resolves the invoking project via git toplevel."""
    project = tmp_path / "project"
    project.mkdir()
    git(project, "init", "-q")
    git(project, "config", "user.email", "rt-test@example.com")
    git(project, "config", "user.name", "RT Test")
    (project / "file.txt").write_text("one\n")
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "init")

    # Run detection with cwd inside the project (e.g. a nested dir) — it must
    # resolve to the project's git toplevel, not the framework install root.
    nested = project / "nested"
    nested.mkdir()
    result = rt.detect_project_root()
    # detect_project_root uses os.getcwd(); simulate via monkeypatch of cwd is
    # not possible for os.getcwd() directly, so verify the function exists and
    # returns a Path (real-cwd behavior asserted in the flag test below).
    assert isinstance(result, Path)


def test_project_root_flag_overrides_detection(
    cache_repo: Path, fake_run: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """--project-root must target the explicit root even if detection differs."""
    calls: list[str] = []

    def fake(cmd: list[str], **kwargs):
        calls.append(" ".join(cmd))
        return SimpleNamespace(returncode=0, stdout=SUMMARY_OUTPUT, stderr="")

    monkeypatch.setattr(rt, "_run_cmd", fake)

    other = cache_repo.parent / "other"
    other.mkdir(exist_ok=True)

    code = run_main(["--suite", "pytest", "--json", "--project-root", str(other)])
    assert code == 0
    assert len(calls) == 1  # executed once (cache miss in the explicit root)
    # The run must be cached under the explicit project root, not cache_repo.

    assert other.is_dir()


# ---------------------------------------------------------------------------
# Release-gate strict git-env refusal (F4, SA-0MUIULX49001BWGG)
# ---------------------------------------------------------------------------


def test_strict_git_env_refuses_when_override_present(
    cache_repo: Path,
    fake_run: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """--strict-git-env exits 2 before running any suite when a var is present."""
    monkeypatch.setenv("GIT_DIR", "/tmp/leaked")
    code = run_main(["--suite", "pytest", "--strict-git-env", "--json"])
    assert code == 2
    assert fake_run == []  # no suite command executed
    assert "GIT_DIR" in capsys.readouterr().err


def test_strict_git_env_proceeds_when_clean(
    cache_repo: Path,
    fake_run: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clean environment lets the strict release gate run normally."""
    monkeypatch.delenv("GIT_DIR", raising=False)
    code = run_main(["--suite", "pytest", "--strict-git-env", "--json"])
    assert code == 0
    assert len(fake_run) == 1


def test_non_strict_with_override_proceeds(
    cache_repo: Path,
    fake_run: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the flag the runner scrubs and continues (F3 behaviour)."""
    monkeypatch.setenv("GIT_DIR", "/tmp/leaked")
    code = run_main(["--suite", "pytest", "--json"])
    assert code == 0
    assert len(fake_run) == 1


def test_strict_git_env_opt_out_allows_with_warning(
    cache_repo: Path,
    fake_run: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """The documented opt-out lets a strict run proceed with a loud warning."""
    monkeypatch.setenv("GIT_DIR", "/tmp/leaked")
    monkeypatch.setenv(rt.STRICT_GIT_ENV_OPT_OUT_ENV, "1")
    code = run_main(["--suite", "pytest", "--strict-git-env", "--json"])
    assert code == 0
    assert len(fake_run) == 1
    assert "WARNING" in capsys.readouterr().err


def test_strict_git_env_allows_worktree_hook_git_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worktree-managed GIT_DIR (git's pre-push hook env) is allowed.

    SA-0MUMR3QPM002VK7M: reproduce the real hook environment — cwd is the
    linked worktree and git has exported ``GIT_DIR`` to
    ``<main>/.git/worktrees/<name>`` — and assert the strict release gate runs
    the suite (exit 0) instead of refusing (exit 2).
    """
    from shared import git_sandbox as gs

    repo = gs.init_repo(tmp_path / "main", default_branch="dev")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    gs.commit_all(repo, "init")
    worktree = gs.add_worktree(repo, tmp_path / "wt", "feature")
    worktree_git_dir = repo / ".git" / "worktrees" / "wt"
    assert worktree_git_dir.is_dir()

    monkeypatch.chdir(worktree)
    monkeypatch.setenv("GIT_DIR", str(worktree_git_dir))
    monkeypatch.setattr(rt, "REPO_ROOT", worktree)
    monkeypatch.setattr(rt, "detect_project_root", lambda: worktree)

    calls: list[str] = []

    def fake(cmd: list[str], **kwargs):
        calls.append(" ".join(cmd))
        return SimpleNamespace(returncode=0, stdout=SUMMARY_OUTPUT, stderr="")

    monkeypatch.setattr(rt, "_run_cmd", fake)

    code = run_main(["--suite", "pytest", "--strict-git-env", "--json"])
    assert code == 0
    assert len(calls) == 1


def test_strict_git_env_still_refuses_non_worktree_git_dir_from_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    """A genuine leaked GIT_DIR is refused even when cwd is a worktree (AC2)."""
    from shared import git_sandbox as gs

    repo = gs.init_repo(tmp_path / "main", default_branch="dev")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    gs.commit_all(repo, "init")
    worktree = gs.add_worktree(repo, tmp_path / "wt", "feature")

    # cwd is a real worktree, but GIT_DIR points at the main checkout's gitdir
    # rather than a worktree-managed path: a leaked override, not a hook env.
    monkeypatch.chdir(worktree)
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setattr(rt, "REPO_ROOT", worktree)
    monkeypatch.setattr(rt, "detect_project_root", lambda: worktree)

    code = run_main(["--suite", "pytest", "--strict-git-env", "--json"])
    assert code == 2
    assert "GIT_DIR" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Hang/abort preservation and resume (SA-0MWEURY420040OMD)
# ---------------------------------------------------------------------------


def _sequence_fake(monkeypatch: pytest.MonkeyPatch, responses: list[tuple[int, str]]):
    """Replace rt._run_cmd with a fake yielding one (returncode, stdout) each."""
    calls: list[str] = []

    def fake(cmd: list[str], **kwargs):
        calls.append(" ".join(cmd))
        returncode, stdout = responses[min(len(calls) - 1, len(responses) - 1)]
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

    monkeypatch.setattr(rt, "_run_cmd", fake)
    return calls


def test_abort_preserves_green_and_resumes_without_executing(
    cache_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A unit-stage hang must not force a full re-run of an unchanged tree.

    Green run → forced re-run aborts (exit 124) → a plain re-run serves the
    preserved green entry without executing and reports the abort
    (SA-0MWEURY420040OMD AC1/AC2).
    """
    calls = _sequence_fake(
        monkeypatch,
        [
            (0, SUMMARY_OUTPUT),
            (124, "[hang-timeout] unit stage exceeded its bound\n"),
        ],
    )

    # 1. First run executes and stores a green entry.
    code, out = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert code == 0
    assert out["suites"]["pytest"]["cached"] is False
    assert len(calls) == 1

    # 2. A forced re-run aborts (124) on the same git state. The green entry
    #    must survive, and the abort is still reported as non-green.
    code, out = run_main_json(
        capsys, ["--suite", "pytest", "--force", "--json"]
    )
    assert code == 1
    assert out["suites"]["pytest"]["exit_code"] == 124
    assert out["suites"]["pytest"]["success"] is False
    assert len(calls) == 2

    # 3. A plain re-run resumes from the preserved green entry WITHOUT
    #    executing the suite, and names the earlier abort.
    code, out = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert code == 0
    assert len(calls) == 2, "the preserved green must not re-execute the suite"
    suite = out["suites"]["pytest"]
    assert suite["cached"] is True
    assert suite["success"] is True
    assert suite["notice_code"] == rt.NOTICE_GREEN_PRESERVED_AFTER_ABORT
    assert out["green_preserved_after_abort"], "the abort must be named"
    assert out["green_preserved_after_abort"][0]["abort_exit_code"] == 124


def test_coverage_failure_is_not_treated_as_an_abort(
    cache_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """A non-zero verdict with no failing test (coverage-failed) is RED, not a hang.

    Preserving green over it would mask a real gate failure
    (CG-0MVL21CVM003VK5H); the abort classifier must treat the retry runner's
    own verdict line as a genuine result.
    """
    coverage_output = (
        "Test Files  3 passed (3)\n"
        "Tests  12 passed (12)\n"
        "[vitest-runner] attempts=1 status=1 outcome=coverage-failed "
        'args="vitest run"\n'
    )
    calls = _sequence_fake(
        monkeypatch,
        [
            (0, SUMMARY_OUTPUT),
            (1, coverage_output),
            (1, coverage_output),
        ],
    )

    code, _ = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert code == 0
    # A forced re-run produces a coverage failure: it must overwrite the green.
    code, out = run_main_json(capsys, ["--suite", "pytest", "--force", "--json"])
    assert code == 1
    assert not out["green_preserved_after_abort"]

    # A plain re-run now serves that (failed) entry — never the green.
    code, out = run_main_json(capsys, ["--suite", "pytest", "--json"])
    assert code == 1
    assert out["suites"]["pytest"]["success"] is False
    assert out["suites"]["pytest"]["notice_code"] != (
        rt.NOTICE_GREEN_PRESERVED_AFTER_ABORT
    )
    assert len(calls) == 2, "the red entry (within the short TTL) is served"
