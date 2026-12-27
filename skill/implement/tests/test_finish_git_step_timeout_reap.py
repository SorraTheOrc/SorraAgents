"""Regression tests: a timed-out finish main-checkout git step leaves no
orphaned hook tree holding the worklog store lock.

SA-0MX9FOLTI009QSRE (test-first slice of SA-0MX90WZKU008BIRT).

Incident: finish's post-push main-checkout hygiene step
(``_fast_forward_local_dev_for_push`` → ``git checkout dev`` in the main
checkout) ran the checkout's ``post-checkout`` hook, whose ``wl sync``
blocked on a network fetch for over 9 minutes and tripped ``run_cmd``'s
300 s timeout. ``subprocess.run`` on timeout SIGKILLs only the direct ``git``
child, so the ``post-checkout`` → ``wl sync`` tree was orphaned (reparented
to PID 1) while still holding the store mutation lock
(``.worklog/worklog-data.jsonl.lock``). Every subsequent worklog write —
including the abort path's status reset — then failed with ``Failed to
acquire file lock``. The push path already models the fix
(``start_new_session=True`` + ``_kill_process_group`` on ``TimeoutExpired``,
SA-0MUH9R74O002MQDU).

The contract pinned here (parent AC2):

* a timed-out finish main-checkout git step leaves **zero** surviving
  children of the step (every PID of the captured process group is gone or
  reaped — no orphaned hook / lock-holding child);
* the store lock file is not held after the timeout: a subsequent flock
  acquisition of ``.worklog/worklog-data.jsonl.lock`` succeeds;
* a second ordinary worklog-style mutation (lock + append) is not blocked
  after the timed-out step.

The fix (SA-0MX9FP00F005SB0F) spawns the hygiene step in its own process group
(``start_new_session=True``), kills the whole group on timeout, and reports a
classified ``git_step_timeout`` refusal. The hang is injected through a
``git`` shim rather than a ``post-checkout`` hook: the hook-bypass fix
(SA-0MX9FOYP2003I05Z) disables hooks at the git level for these steps, so the
incident's child tree is modelled by a hanging ``git checkout`` shim that
spawns its lock-holding child in the step's process group.

Hermeticity: every scenario runs in a bare-remote + main-checkout sandbox
under ``tmp_path`` built with ``shared.git_sandbox``. The hanging hook and
its lock-holding child live only inside the sandbox; the long-lived children
are killed by PID at teardown, so nothing leaks between tests.

Note for the fix session: the injected budget below caps
``implement.run_cmd``; the hygiene wrapper routes through ``run_cmd`` so the
cap keeps applying.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

from shared import git_sandbox as gs  # noqa: E402

from skill.implement.scripts import implement  # noqa: E402

#: The injected per-step budget: the hanging hook blocks the git step for
#: the whole budget, so today the step trips ``run_cmd``'s timeout inside it.
#: Long enough that the hook's child reliably starts and takes the store
#: lock first, short enough to keep the suite fast.
BUDGET_SECONDS = 6

#: Bounded wait for the lock-taking child to record itself (pure insurance:
#: the step always outlives the child's interpreter startup by the budget).
LOCK_WAIT_SECONDS = 5

#: The long-lived "hook / wl sync" child. Killed by PID at teardown — never
#: left to run its 600 s course.
_HOOK_SLEEP_SECONDS = 600

# The hanging checkout models the incident's ``post-checkout`` → ``wl sync``
# tree:
#   * it records its own PID and process group (the captured step group);
#   * it spawns a background child (in the same process group) that takes
#     an exclusive flock on the sandbox store lock — modelling ``wl sync``
#     holding the mutation lock — records that it took the lock, then
#     sleeps long enough to outlast the step;
#   * the checkout itself blocks (``exec sleep``), modelling the synchronous
#     network fetch that tripped the timeout.
_GIT_SHIM_TEMPLATE = """#!/bin/sh
case " $* " in
  *" checkout "*)
    marker="{marker}"
    lock_path="{lock_path}"
    mkdir -p "$(dirname "$lock_path")"
    pgid=$(ps -o pgid= -p $$ 2>/dev/null | tr -d ' ')
    echo "hook $$ ${{pgid:--1}}" >> "$marker"
    python3 - "$lock_path" "$marker" <<'PYCHILD' &
import fcntl, os, sys, time
lock_path, marker = sys.argv[1], sys.argv[2]
fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
fcntl.flock(fd, fcntl.LOCK_EX)
with open(marker, "a", encoding="utf-8") as fh:
    fh.write("locked %d\\n" % os.getpid())
time.sleep({sleep_seconds})
PYCHILD
    echo "child $!" >> "$marker"
    exec sleep {sleep_seconds}
    ;;
esac
exec {real_git} "$@"
"""


# ---------------------------------------------------------------------------
# Sandbox
# ---------------------------------------------------------------------------


def _rev(cwd: Path, ref: str = "HEAD") -> str:
    return gs.run_git(cwd, ["rev-parse", ref], check=True).stdout.strip()


def _current_branch(cwd: Path) -> str:
    return gs.run_git(
        cwd, ["rev-parse", "--abbrev-ref", "HEAD"], check=True
    ).stdout.strip()


def _install_hanging_git_shim(tmp_path: Path, marker: Path, lock_path: Path) -> Path:
    """Install a ``git`` shim that hangs on ``checkout`` with a child tree.

    The hygiene steps run with hooks disabled at the git level
    (SA-0MX9FOYP2003I05Z), so a ``post-checkout`` hook can never fire. The
    incident shape — a hygiene ``git checkout`` that blocks with a
    lock-holding child in its process group — is injected at the ``git``
    binary instead: a PATH shim that passes every other invocation through
    to the real git and, for ``checkout``, records itself and spawns the
    lock-taking child before blocking (``exec sleep``).

    Installed **after** all fixture setup and prepended to PATH only for the
    timed-out step, so fixture commands use the real git.
    """
    real_git = shutil.which("git")
    assert real_git, "git must be on PATH for the sandbox fixture"
    shim_dir = tmp_path / "shim-bin"
    shim_dir.mkdir(parents=True, exist_ok=True)
    shim = shim_dir / "git"
    shim.write_text(
        _GIT_SHIM_TEMPLATE.format(
            marker=marker,
            lock_path=lock_path,
            sleep_seconds=_HOOK_SLEEP_SECONDS,
            real_git=real_git,
        ),
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim_dir


def _build_sandbox(tmp_path: Path) -> dict[str, Any]:
    """A scratch ``origin`` plus a ``dev`` main checkout resting on ``side``.

    Local ``dev`` sits at the base commit while ``origin/dev`` carries one
    extra commit, so the hygiene step really performs ``git checkout dev`` —
    a real branch switch that runs the ``post-checkout`` hook, never an
    "Already up to date" no-op that would skip it.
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
    gs.run_git(main, ["checkout", "-q", "-b", "side", "dev"], check=True)

    marker = tmp_path / "hook.marker"
    lock_path = main / ".worklog" / "worklog-data.jsonl.lock"
    shim_dir = _install_hanging_git_shim(tmp_path, marker, lock_path)

    assert _rev(main, "dev") == base, "fixture sanity: local dev lags"
    assert _rev(main, "dev") != _rev(remote, "dev"), (
        "fixture sanity: origin/dev must be ahead of local dev"
    )
    assert _current_branch(main) == "side", (
        "fixture sanity: main checkout must rest on another branch so the "
        "checkout to dev is a real branch switch"
    )
    return {
        "tmp": tmp_path,
        "remote": remote,
        "main": main,
        "base": base,
        "remote_tip": remote_tip,
        "marker": marker,
        "lock_path": lock_path,
        "shim_dir": shim_dir,
    }


# ---------------------------------------------------------------------------
# Process-group / store-lock probes
# ---------------------------------------------------------------------------


def _parse_marker(marker: Path) -> dict[str, Any]:
    """Parse the hook marker into ``{hook: [...], child: [...], locked: [...],
    pgid: int|None}``."""
    pids: dict[str, list[int]] = {"hook": [], "child": [], "locked": []}
    pgid: int | None = None
    if marker.exists():
        for line in marker.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            try:
                pid = int(parts[1])
            except ValueError:
                continue
            if parts[0] == "hook":
                pids["hook"].append(pid)
                if len(parts) >= 3:
                    try:
                        captured = int(parts[2])
                        if captured > 0:
                            pgid = captured
                    except ValueError:
                        pass
            elif parts[0] in pids:
                pids[parts[0]].append(pid)
    return {
        "hook": pids["hook"],
        "child": pids["child"],
        "locked": pids["locked"],
        "pgid": pgid,
    }


def _require_reproduced(marker: Path) -> dict[str, Any]:
    """Wait (bounded) for the hook + lock-taking child to record themselves.

    Asserts the scenario actually reproduced — a hollow run where the hook
    never fired or never took the store lock would make the assertions
    below vacuous.
    """
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    entries = _parse_marker(marker)
    while time.monotonic() < deadline and not (
        entries["hook"] and entries["locked"]
    ):
        time.sleep(0.05)
        entries = _parse_marker(marker)
    assert entries["hook"], (
        "the post-checkout hook never ran — the scenario is hollow"
    )
    assert entries["locked"], (
        "the hook's child never took the store lock — the scenario is hollow"
    )
    return entries


def _pid_is_alive(pid: int) -> bool:
    """True when *pid* is alive and not a zombie (dead, pending reaping)."""
    proc = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    out = proc.stdout.strip()
    if not out:
        return False  # gone
    return not out.split()[0].startswith("Z")


def _process_group_survivors(pgid: int) -> list[int]:
    """Every PID of process group *pgid* that is alive and not a zombie."""
    proc = subprocess.run(
        ["ps", "-eo", "pid=,pgid=,stat="],
        capture_output=True,
        text=True,
        timeout=30,
    )
    survivors: list[int] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
            line_pgid = int(parts[1])
        except ValueError:
            continue
        if line_pgid == pgid and not parts[2].startswith("Z"):
            survivors.append(pid)
    return survivors


def _kill_recorded_pids(marker: Path) -> None:
    """Kill every hook/child PID the marker recorded (orphaned sleeps)."""
    for entry in _parse_marker(marker).values():
        if not isinstance(entry, list):
            continue
        for pid in entry:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def _worklog_style_mutation(main: Path) -> None:
    """A second, ordinary worklog-style store mutation (flock + append)."""
    wl_dir = main / ".worklog"
    wl_dir.mkdir(parents=True, exist_ok=True)
    lock_path = wl_dir / "worklog-data.jsonl.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            pytest.fail(
                "a worklog-style mutation was blocked by the store lock "
                f"after the timed-out step: {exc}"
            )
        with open(wl_dir / "worklog-data.jsonl", "a", encoding="utf-8") as fh:
            fh.write(
                json.dumps({"event": "post-timeout-mutation"}) + "\n"
            )
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for var in gs.REPOSITORY_OVERRIDE_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    sandbox = _build_sandbox(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(
        "PATH",
        f"{sandbox['shim_dir']}{os.pathsep}{os.environ.get('PATH', '')}",
    )
    yield sandbox
    _kill_recorded_pids(sandbox["marker"])


@pytest.fixture
def capped_run_cmd():
    """Cap every ``run_cmd`` timeout at :data:`BUDGET_SECONDS`.

    The helper passes its own timeouts (e.g. the fetch step at 120 s); the
    cap injects the small per-step budget so the hanging hook trips the
    timeout in seconds instead of minutes. The helper only ever passes
    ``timeout`` as a keyword, so the wrapper stays a faithful passthrough.
    """
    real_run_cmd = implement.run_cmd

    def _capped(cmd, *args, timeout=300, **kwargs):
        return real_run_cmd(
            cmd, *args, timeout=min(timeout, BUDGET_SECONDS), **kwargs
        )

    with patch.object(implement, "run_cmd", _capped):
        yield


def _drive_timed_out_step(
    sandbox: dict[str, Any],
) -> tuple[float, dict[str, Any]]:
    """Run the finish hygiene step under the small budget.

    Returns ``(elapsed_seconds, refusal_result)``: the fix reaps the process
    group and returns a classified refusal instead of raising.
    """
    start = time.monotonic()
    result = implement._fast_forward_local_dev_for_push(
        str(sandbox["main"]), sandbox["remote_tip"], "dev"
    )
    return time.monotonic() - start, result


# ---------------------------------------------------------------------------
# AC2: a timed-out git step leaves zero surviving children
# ---------------------------------------------------------------------------


def test_timed_out_git_step_leaves_no_surviving_process_tree(
    sandbox, capped_run_cmd
):
    """No child of the timed-out step may survive it (the orphan contract)."""
    elapsed, result = _drive_timed_out_step(sandbox)
    entries = _require_reproduced(sandbox["marker"])
    assert elapsed >= BUDGET_SECONDS * 0.8, (
        f"the step returned in {elapsed:.1f}s, before the {BUDGET_SECONDS}s "
        "budget could time out — the hanging hook did not block the step"
    )

    step_pids = sorted(
        set(entries["hook"]) | set(entries["child"]) | set(entries["locked"])
    )
    survivors = [pid for pid in step_pids if _pid_is_alive(pid)]
    assert not survivors, (
        f"the timed-out step left surviving hook/child processes {survivors} "
        "(orphaned to PID 1) — every child of the step must be gone or reaped"
    )

    # When the step ran in its own process group (the fixed shape), every
    # PID of that captured group must be gone or reaped too. Today the step
    # inherits the test runner's process group, so the group-wide sweep only
    # applies to a dedicated group.
    pgid = entries["pgid"]
    if pgid is not None and pgid != os.getpgid(os.getpid()):
        group_survivors = _process_group_survivors(pgid)
        assert not group_survivors, (
            f"process group {pgid} of the timed-out step still has "
            f"surviving members {group_survivors}"
        )

    # The timed-out step is a classified, actionable refusal (never an
    # unclassified crash) naming the command, the timeout and the commit.
    assert result["method"] == "refused"
    assert result["reason"] == "git_step_timeout"
    warning = result["warning"]
    assert "checkout" in warning and "dev" in warning, warning
    assert f"{BUDGET_SECONDS}s" in warning, warning
    assert str(sandbox["remote_tip"]) in warning, warning


# ---------------------------------------------------------------------------
# AC3/AC4: the store lock is released and a later mutation is not blocked
# ---------------------------------------------------------------------------


def test_store_lock_released_and_mutation_unblocked_after_timeout(
    sandbox, capped_run_cmd
):
    """The orphan's store lock must not block the next worklog mutation."""
    _elapsed, result = _drive_timed_out_step(sandbox)
    assert result["reason"] == "git_step_timeout"
    _require_reproduced(sandbox["marker"])

    # AC3: the store lock file is not held after the timeout — a fresh flock
    # acquisition of the sandbox lock succeeds.
    lock_path = sandbox["lock_path"]
    assert lock_path.exists(), (
        "fixture sanity: the hanging hook's child must have created the "
        "store lock file"
    )
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            pytest.fail(
                "the store lock is still held after the timed-out git step "
                f"(the orphaned hook/child outlived it): {exc}"
            )
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)

    # AC4: a second ordinary worklog-style mutation is not blocked.
    _worklog_style_mutation(sandbox["main"])
    data_path = sandbox["main"] / ".worklog" / "worklog-data.jsonl"
    lines = [
        line
        for line in data_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any("post-timeout-mutation" in line for line in lines), (
        "the post-timeout worklog-style mutation did not land in the "
        "sandbox store"
    )


# ---------------------------------------------------------------------------
# AC: a timed-out hygiene step surfaces as a classified refusal from finish
# ---------------------------------------------------------------------------


def test_phase_finish_reports_classified_git_step_timeout(tmp_path):
    """A GitStepTimeoutError escaping to phase_finish is a classified refusal.

    It must never fall through to the generic ``Unexpected error during
    finish`` message, and the claim release (``open`` + empty assignee) must
    still run.
    """
    from skill.implement.tests.test_finish_main_checkout_guard import (
        _finish_harness,
    )

    exc = implement.GitStepTimeoutError(
        cmd=["git", "-c", "core.hooksPath=/dev/null", "checkout", "dev"],
        cwd=str(tmp_path / "main"),
        timeout=300,
    )
    with _finish_harness(tmp_path) as mocks:
        with patch.object(
            implement, "_fast_forward_local_dev_for_push", side_effect=exc
        ):
            report = implement.phase_finish(
                "WL-TEST", json_output=True, no_refactor=True
            )

    assert report["success"] is False
    message = report["message"]
    assert "Unexpected error during finish" not in message
    assert "git_step_timeout" in message
    assert "checkout" in message
    assert "300" in message
    assert "abc1234" in message or "commit" in message.lower()
    assert str(tmp_path / "wt") in message
    finish_step = report["steps"]["finish"]
    assert finish_step["reason"] == "git_step_timeout"
    assert finish_step["timeout"] == 300
    release_calls = [
        call
        for call in mocks["update_status"].call_args_list
        if call.args[:2] == ("WL-TEST", "open")
        and call.kwargs.get("assignee") == ""
    ]
    assert release_calls, mocks["update_status"].call_args_list
