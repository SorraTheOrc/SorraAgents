"""Tests for the implement.py worktree placement enforcement gate.

Regression: agents frequently do implementation work outside git worktrees.
`implement.py finish` must refuse (non-zero exit) when it is run from
outside the worktree while the main checkout holds uncommitted changes,
instead of silently building/testing/committing an empty worktree and
marking the item in_review (which stranded the agent's changes in the
main checkout).

This test suite exercises `_worktree_placement_violation()` directly:

1. Violation detected: cwd outside worktree + dirty main checkout + empty worktree.
2. Violation detected: cwd inside the worktree but the main checkout is dirty
   (a stray absolute-path write is invisible to cwd).
3. No violation: cwd outside worktree but main checkout is clean.
4. No violation: main checkout dirty only inside .worklog/.
5. No violation: ambient main-checkout dirt captured in the session baseline
   while the work lives in the worktree (pre-existing dirt is exempt).

Related work item: SA-0MSGKAWXQ009VVG2.

The real-git fixture is routed through ``skill/shared/git_sandbox.py`` so a
leaked repository-override environment (``GIT_DIR``/``GIT_WORK_TREE``/
``GIT_CONFIG*``) can never redirect the git subprocesses away from the
``tmp_path`` sandbox; ``GIT_DIR`` in particular overrides ``cwd`` and made the
fixture fail at ``git commit`` (SA-0MUK4CK2O008N9G9, test anti-pattern #7 in
``skill/shared/test-writing-guidelines.md``).
"""

import subprocess
import sys
from pathlib import Path

import pytest
from shared import git_sandbox as gs

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parent.parent
_IMPLEMENT_PY = _REPO_ROOT / "skill" / "implement" / "scripts" / "implement.py"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _run_violation_check(
    worktree_path: Path,
    cwd: Path,
    repo_root: Path,
    runner_dir: Path,
    *,
    use_baseline: bool = False,
) -> subprocess.CompletedProcess:
    """Run _worktree_placement_violation() in a subprocess.

    Args:
        worktree_path: Absolute path to the worktree.
        cwd: Directory to report as the current directory.
        repo_root: Absolute path to the main repo root.
        runner_dir: Scratch directory OUTSIDE the repos for the runner
            script (so it never dirties the checkout under test).
        use_baseline: Record a session baseline (capturing the current dirt as
            pre-existing) and pass it to the guard, exercising the
            baseline-aware ambient-dirt exemption.

    Returns:
        subprocess.CompletedProcess whose stdout contains a RESULT: line
        (either ``RESULT:None`` or ``RESULT:<message>``).
    """
    if use_baseline:
        invoke = (
            "baseline = mod.record_session_baseline(\n"
            f"    {str(repo_root)!r}, {str(worktree_path)!r}, "
            "'SA-TESTENFORCE', 'dev'\n"
            ")\n"
            "result = mod._worktree_placement_violation(\n"
            f"    {str(worktree_path)!r}, cwd={str(cwd)!r}, "
            f"repo_root={str(repo_root)!r}, baseline=baseline\n"
            ")"
        )
    else:
        invoke = (
            "result = mod._worktree_placement_violation(\n"
            f"    {str(worktree_path)!r}, cwd={str(cwd)!r}, "
            f"repo_root={str(repo_root)!r}\n"
            ")"
        )
    runner_source = f"""\
import sys
sys.path.insert(0, {str(_REPO_ROOT)!r})
import importlib.util
spec = importlib.util.spec_from_file_location(
    "implement_under_test",
    {str(_IMPLEMENT_PY)!r},
)
mod = importlib.util.module_from_spec(spec)
mod.__package__ = "implement_scripts"
sys.modules["implement_under_test"] = mod
spec.loader.exec_module(mod)

{invoke}
if result is None:
    print("RESULT:None")
else:
    print("RESULT:" + result)
"""
    runner_dir.mkdir(parents=True, exist_ok=True)
    runner_path = runner_dir / "_test_worktree_gate.py"
    runner_path.write_text(runner_source)
    return subprocess.run(  # noqa: PLW1510
        [sys.executable, str(runner_path)],
        capture_output=True,
        text=True,
        timeout=30,
        # The runner calls ``_worktree_placement_violation``, which shells out
        # to git using the inherited environment. Scrub repository overrides so
        # a poisoned ``GIT_DIR`` cannot make the gate inspect the wrong repo,
        # and drop an inherited ``GIT_INDEX_FILE`` so the fixture repos can never
        # stage into the finish gate's temporary index
        # (SA-0MVWQ4FZ4003S0GE).
        env=gs.fixture_git_env(),
    )


def _result_of(proc: subprocess.CompletedProcess) -> str:
    """Extract the RESULT: value from the subprocess output."""
    stdout_lines = proc.stdout.strip().splitlines()
    result_lines = [l for l in stdout_lines if l.startswith("RESULT:")]
    assert len(result_lines) == 1, (
        f"Expected exactly one RESULT: line, got {result_lines}\n"
        f"STDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    )
    return result_lines[0].replace("RESULT:", "").strip()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def worktree_env(tmp_path):
    """Create a minimal git repo (dev branch) with a worktree.

    The repo and worktree are created through the shared hermetic sandbox so
    they never depend on (or are redirected by) the ambient environment.

    Returns dict with:
        - repo_root: Path to the main repo
        - worktree_dir: Path to the worktree
    """
    repo_root = gs.init_repo(tmp_path / "main_repo", default_branch="main")

    # Create an initial commit
    (repo_root / "README.md").write_text("# Test", encoding="utf-8")
    gs.commit_all(repo_root, "Initial commit")

    # Create dev branch at the initial commit
    gs.run_git(repo_root, ["branch", "dev"], check=True)

    # Create a worktree from dev
    worktree_dir = (tmp_path / "test_worktree").resolve()
    gs.add_worktree(repo_root, worktree_dir, "wl-test-branch", base="dev")

    return {
        "repo_root": repo_root.resolve(),
        "worktree_dir": worktree_dir,
    }


# ---------------------------------------------------------------------------
# Test 1: Violation detected — dirty main checkout, cwd outside worktree
# ---------------------------------------------------------------------------


def test_gate_detects_work_done_in_main_checkout(worktree_env, tmp_path):
    """finish must refuse when changes were made in the main checkout
    instead of the worktree.
    """
    repo_root = worktree_env["repo_root"]
    worktree_dir = worktree_env["worktree_dir"]

    # Simulate the regression: implement in the main checkout (not the worktree)
    (repo_root / "README.md").write_text("# Test\n# dirty change\n")

    proc = _run_violation_check(worktree_dir, repo_root, repo_root, tmp_path)

    assert proc.returncode == 0, (
        f"Script failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    )
    result = _result_of(proc)
    assert result != "None", (
        "Expected a placement violation message, got None.\n"
        f"STDOUT:{proc.stdout}"
    )
    assert "worktree" in result.lower()
    assert "main checkout" in result.lower()
    # The recovery instruction is on the message's final line; assert
    # against the full stdout because ``_result_of`` only extracts the
    # first (RESULT:) line of a multi-line message.
    assert "implement.py finish" in proc.stdout


# ---------------------------------------------------------------------------
# Test 2: Violation detected — dirty main checkout even with cwd in worktree
# ---------------------------------------------------------------------------


def test_gate_detects_dirty_main_even_from_inside_worktree(
    worktree_env, tmp_path
):
    """The tightened rule: cwd inside the worktree no longer hides main dirt.

    A child can write through an absolute path under the main checkout while
    its cwd is the worktree, so the main-checkout scan runs regardless of cwd
    (parent SA-0MWRCSJK8000H9HA).
    """
    repo_root = worktree_env["repo_root"]
    worktree_dir = worktree_env["worktree_dir"]

    # Dirty main checkout; finish runs from inside a worktree that holds work.
    (repo_root / "README.md").write_text("# Test\n# dirty change\n")
    (worktree_dir / "code.py").write_text("x = 1\n")

    proc = _run_violation_check(worktree_dir, worktree_dir, repo_root, tmp_path)

    assert proc.returncode == 0, (
        f"Script failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    )
    result = _result_of(proc)
    assert result != "None", (
        "Expected a placement violation even when cwd is the worktree.\n"
        f"STDOUT:{proc.stdout}"
    )
    assert "main checkout" in result.lower()
    assert str(worktree_dir) in result
    assert "README.md" in proc.stdout


# ---------------------------------------------------------------------------
# Test 3: No violation — main checkout clean, work lives in the worktree
# ---------------------------------------------------------------------------


def test_gate_allows_finish_from_clean_main_checkout(worktree_env, tmp_path):
    """finish run from the main checkout must pass when the main checkout
    is clean and the changes live in the worktree.
    """
    repo_root = worktree_env["repo_root"]
    worktree_dir = worktree_env["worktree_dir"]

    # Work is in the worktree; main checkout stays clean
    (worktree_dir / "code.py").write_text("x = 1\n")

    proc = _run_violation_check(worktree_dir, repo_root, repo_root, tmp_path)

    assert proc.returncode == 0, (
        f"Script failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    )
    assert _result_of(proc) == "None", (
        "Expected no violation when the main checkout is clean.\n"
        f"STDOUT:{proc.stdout}"
    )


# ---------------------------------------------------------------------------
# Test 4: No violation — main checkout dirty only in .worklog/
# ---------------------------------------------------------------------------


def test_gate_ignores_worklog_changes_in_main_checkout(worktree_env, tmp_path):
    """Routine .worklog/ churn in the main checkout must not trigger the gate."""
    repo_root = worktree_env["repo_root"]
    worktree_dir = worktree_env["worktree_dir"]

    worklog_dir = repo_root / ".worklog"
    worklog_dir.mkdir(exist_ok=True)
    (worklog_dir / "worklog-data.jsonl").write_text('{"id": "SA-TEST"}\n')

    proc = _run_violation_check(worktree_dir, repo_root, repo_root, tmp_path)

    assert proc.returncode == 0, (
        f"Script failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    )
    assert _result_of(proc) == "None", (
        "Expected no violation for .worklog-only changes.\n"
        f"STDOUT:{proc.stdout}"
    )


# ---------------------------------------------------------------------------
# Test 5: No violation — ambient dirt captured in the session baseline
# ---------------------------------------------------------------------------


def test_gate_exempts_ambient_main_dirt_with_work_in_worktree(
    worktree_env, tmp_path
):
    """Pre-existing (ambient) main dirt in the session baseline is exempt.

    The tightened rule inspects the main checkout even when the worktree holds
    work; the exemption for unrelated dirt that pre-dates the session is
    carried by the session baseline, not by the worktree's state
    (parent SA-0MWRCSJK8000H9HA).
    """
    repo_root = worktree_env["repo_root"]
    worktree_dir = worktree_env["worktree_dir"]

    # Main checkout has unrelated uncommitted changes; the work is in the
    # worktree (uncommitted file there). The baseline snapshot is recorded
    # when the guard runs, so the dirt is captured as pre-existing.
    (repo_root / "README.md").write_text("# Test\n# unrelated dirt\n")
    (worktree_dir / "code.py").write_text("x = 1\n")

    proc = _run_violation_check(
        worktree_dir, worktree_dir, repo_root, tmp_path, use_baseline=True
    )

    assert proc.returncode == 0, (
        f"Script failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    )
    assert _result_of(proc) == "None", (
        "Expected ambient main dirt to be exempt when the work is in the "
        "worktree and captured in the session baseline.\n"
        f"STDOUT:{proc.stdout}"
    )
