
# <!-- REFACTOR-SA-0MY58JNB5008XTCD
# smell: unused_import
# severity: critical
# description: Undefined name `sandbox_main`
# -->

# <!-- REFACTOR-SA-0MY58JLQ0009KTY6
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
"""Regression tests: finish's main-checkout git hygiene steps never run a
``post-checkout`` / ``post-merge`` hook.

SA-0MX9FOC4Q0075LRR (test-first slice of SA-0MX90WZKU008BIRT).

Incident: ``_fast_forward_local_dev_for_push`` ran ``git checkout dev`` in the
main checkout; the checkout's ``post-checkout`` hook ran ``wl sync``, which
blocked in ``git fetch`` for >9 minutes and tripped ``run_cmd``'s 300 s
timeout. ``_sync_parent_branch`` (Step 8) has the same exposure via
``git merge --ff-only`` (``post-merge`` hook).

The contract pinned here:

* the hygiene operations run with hooks disabled (``-c core.hooksPath=``
  override or the documented ``WORKLOG_SKIP_POST_CHECKOUT`` /
  ``WORKLOG_SKIP_POST_PULL`` bypass), so a hanging hook can never consume
  the step's budget;
* the hooks under test hang **unconditionally** (they never consult a bypass
  variable) and record that they ran via a marker file — so the assertions
  cannot be satisfied by a hook that merely chose to honour an env var, and
  a "fix" that disables the hooks by breaking them fails the marker check in
  the other direction;
* the hygiene still does its job: local ``dev`` really fast-forwards to
  ``origin/dev`` (a no-op-because-disabled regression fails that assertion).

Both tests are ``xfail(strict=True)`` until the production fix (sibling
item) lands: today the hanging hook consumes the whole injected budget and
trips ``run_cmd``'s timeout, which is exactly the incident being pinned.
When the fix lands the tests pass and the strict marker must be removed.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

from shared import git_sandbox as gs

from skill.implement.scripts import implement

# The injected per-command budget. A hook that runs burns at least the whole
# budget (run_cmd kills the git process on timeout); a hook that is bypassed
# keeps the step at plain local-git speed. The elapsed bound separates the
# two by an order of magnitude.
BUDGET_SECONDS = 10
ELAPSED_BOUND_SECONDS = 2

# The hanging hook outlives the killed git process (run_cmd kills git, the
# hook's ``sleep`` is orphaned), so every invocation is killed by PID at
# teardown — never left to run its 600 s course.
_HOOK_SLEEP_SECONDS = 600

_HOOK_BODY = """#!/bin/sh
echo $$ >> "{marker}"
exec sleep {sleep_seconds}
"""

_XFAIL_REASON = (
    "hook-bypass fix not yet implemented (sibling of SA-0MX90WZKU008BIRT): "
    "the unconditional hanging hook consumes the whole budget and trips "
    "run_cmd's timeout — the SA-0MX90WZKU008BIRT incident"
)


def _rev(cwd: Path, ref: str = "HEAD") -> str:
    return gs.run_git(cwd, ["rev-parse", ref], check=True).stdout.strip()


def _install_hanging_hooks(main: Path, hooks_dir: Path, marker: Path) -> None:
    """Point the sandbox's ``core.hooksPath`` at unconditional hanging hooks.

    Both ``post-checkout`` and ``post-merge`` touch the marker (their own
    PID, one per line) and then ``exec sleep`` — they never consult a bypass
    variable, so only git-level hook disabling can satisfy the tests.
    Installed **after** all fixture setup, so no setup command can trip them.
    """
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for hook_name in ("post-checkout", "post-merge"):
        hook = hooks_dir / hook_name
        hook.write_text(
            _HOOK_BODY.format(marker=marker, sleep_seconds=_HOOK_SLEEP_SECONDS),
            encoding="utf-8",
        )
        hook.chmod(0o755)
    gs.run_git(main, ["config", "core.hooksPath", str(hooks_dir)], check=True)


def _build_sandbox(tmp_path: Path, start_branch: str) -> dict:
    """A scratch ``origin``, a ``dev`` main checkout lagging ``origin/dev``.

    Local ``dev`` sits at the base commit while ``origin/dev`` carries one
    extra commit, so both hygiene steps have a real fast-forward to perform —
    a real ``git checkout <branch>`` (post-checkout) and a real
    ``git merge --ff-only`` (post-merge), never an "Already up to date"
    no-op that would skip the hooks and hollow out the test.

    *start_branch* is the branch the main checkout rests on when the hooks
    are installed: ``"side"`` for the fast-forward step (a real branch
    switch on ``git checkout dev``), ``"dev"`` for the parent-branch sync
    (its ``merge --ff-only`` path requires being on ``dev``).
    """
    remote = gs.init_bare_remote(tmp_path / "origin.git")
    main = gs.init_repo(tmp_path / "main", default_branch="dev")
    (main / "README.md").write_text("base\n", encoding="utf-8")
    base = gs.commit_all(main, "base commit")
    gs.add_remote(main, "origin", str(remote))
    gs.run_git(main, ["push", "-q", "origin", "dev"], check=True)

    # Advance origin/dev past local dev (local dev stays at the base).
    gs.run_git(main, ["checkout", "-q", "-b", "advance"], check=True)
    (main / "advanced.txt").write_text("advance\n", encoding="utf-8")
    remote_tip = gs.commit_all(main, "advance origin/dev")
    gs.run_git(main, ["push", "-q", "origin", "HEAD:refs/heads/dev"], check=True)

    # Rest on the requested branch — still hook-free setup.
    if start_branch == "side":
        gs.run_git(main, ["checkout", "-q", "dev"], check=True)
        gs.run_git(main, ["checkout", "-q", "-b", "side"], check=True)
    else:
        gs.run_git(main, ["checkout", "-q", "dev"], check=True)

    marker = tmp_path / "hook-ran.marker"
    hooks_dir = tmp_path / "hooks"
    _install_hanging_hooks(main, hooks_dir, marker)

    assert _rev(main, "dev") == base, "fixture sanity: local dev lags"
    assert _rev(main, "dev") != _rev(remote, "dev"), (
        "fixture sanity: origin/dev must be ahead of local dev"
    )
    return {
        "tmp": tmp_path,
        "remote": remote,
        "main": main,
        "base": base,
        "remote_tip": remote_tip,
        "marker": marker,
    }


def _kill_recorded_hook_pids(marker: Path) -> None:
    """Kill every hook invocation the marker recorded (orphaned sleeps)."""
    if not marker.exists():
        return
    for line in marker.read_text(encoding="utf-8").split():
        try:
            pid = int(line)
        except ValueError:
            continue
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


@pytest.fixture
def ff_sandbox(tmp_path: Path):
    sandbox = _build_sandbox(tmp_path, start_branch="side")
    yield sandbox
    _kill_recorded_hook_pids(sandbox["marker"])


@pytest.fixture
def sync_sandbox(tmp_path: Path):
    sandbox = _build_sandbox(tmp_path, start_branch="dev")
    yield sandbox
    _kill_recorded_hook_pids(sandbox["marker"])


@pytest.fixture
def capped_run_cmd():
    """Cap every ``run_cmd`` timeout at :data:`BUDGET_SECONDS`.

    The helpers pass their own timeouts (e.g. ``fetch`` at 120 s); the cap
    models the step's short budget so a hook that runs is caught in seconds
    instead of minutes. The helpers only ever pass ``timeout`` as a keyword,
    so the wrapper stays a faithful passthrough.
    """
    real_run_cmd = implement.run_cmd

    def _capped(cmd, *args, timeout=300, **kwargs):
        return real_run_cmd(cmd, *args, timeout=min(timeout, BUDGET_SECONDS), **kwargs)

    with patch.object(implement, "run_cmd", _capped):
        yield


# ---------------------------------------------------------------------------
# Step: _fast_forward_local_dev_for_push (post-checkout exposure)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
def test_fast_forward_step_never_runs_hanging_checkout_hook(ff_sandbox, capped_run_cmd):
    """The ``git checkout dev`` hygiene step must not run the post-checkout hook.

    The hook hangs unconditionally, so under the incident behaviour the step
    blocks until ``run_cmd``'s timeout kills it (the whole budget) and the
    marker proves the hook ran. With hooks disabled the step completes at
    plain local-git speed, the marker stays absent, and local ``dev`` still
    fast-forwards to ``origin/dev`` — the hygiene job itself is asserted, so
    a fix that merely breaks the sync would fail here too.
    """
    main = ff_sandbox["main"]
    marker = ff_sandbox["marker"]

    start = time.monotonic()
    try:
        result = implement._fast_forward_local_dev_for_push(
            str(sandbox_main), ff_sandbox["remote_tip"], "dev"
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"the hanging post-checkout hook consumed the {BUDGET_SECONDS}s "
            "budget (run_cmd timeout tripped) — the incident behaviour"
        )
    elapsed = time.monotonic() - start

    assert elapsed < ELAPSED_BOUND_SECONDS, (
        f"hygiene step took {elapsed:.1f}s (> {ELAPSED_BOUND_SECONDS}s): a "
        "hook ran and burned the budget"
    )
    assert not marker.exists(), (
        "the post-checkout hook ran (marker present) — hooks must be "
        "disabled for finish's main-checkout hygiene steps"
    )
    # The hygiene still does its job: local dev fast-forwarded to origin/dev.
    assert result["method"] == "advanced", result
    assert _rev(main, "dev") == _rev(ff_sandbox["remote"], "dev"), (
        f"local dev={_rev(main, 'dev')} must equal origin/dev="
        f"{_rev(ff_sandbox['remote'], 'dev')}"
    )


# ---------------------------------------------------------------------------
# Step: _sync_parent_branch (post-merge exposure)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
def test_sync_parent_branch_never_runs_hanging_merge_hook(sync_sandbox, capped_run_cmd):
    """The ``git merge --ff-only`` parent sync must not run the post-merge hook.

    Same contract as the fast-forward step, on the Step-8 helper: the
    hanging ``post-merge`` hook must never run, the step must finish well
    inside the budget, and local ``dev`` must still sync to ``origin/dev``.
    """
    main = sync_sandbox["main"]
    marker = sync_sandbox["marker"]

    start = time.monotonic()
    try:
        result = implement._sync_parent_branch(str(main), "dev")
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"the hanging post-merge hook consumed the {BUDGET_SECONDS}s "
            "budget (run_cmd timeout tripped) — the incident behaviour"
        )
    elapsed = time.monotonic() - start

    assert elapsed < ELAPSED_BOUND_SECONDS, (
        f"parent-branch sync took {elapsed:.1f}s (> {ELAPSED_BOUND_SECONDS}s): "
        "a hook ran and burned the budget"
    )
    assert not marker.exists(), (
        "the post-merge hook ran (marker present) — hooks must be disabled "
        "for finish's main-checkout hygiene steps"
    )
    # The hygiene still does its job: the sync really fast-forwarded.
    assert result["method"] == "synced", result
    assert _rev(main, "dev") == _rev(sync_sandbox["remote"], "dev"), (
        f"local dev={_rev(main, 'dev')} must equal origin/dev="
        f"{_rev(sync_sandbox['remote'], 'dev')}"
    )
