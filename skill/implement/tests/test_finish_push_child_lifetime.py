
# <!-- REFACTOR-SA-0MXOOXG0M0093AJH
# smell: simplification
# severity: medium
# description: Use a single `with` statement with multiple contexts instead of nested `with` statements
# -->

# <!-- REFACTOR-SA-0MXOOXDGY0015KAB
# smell: unused_import
# severity: critical
# description: Redefinition of unused `sandbox` from line 54: `sandbox` redefined here
# -->

# <!-- REFACTOR-SA-0MXOOXAY80090T07
# smell: unknown
# severity: medium
# description: `__enter__` methods in classes like `_SleeperPushHandle` usually return `self` at runtime
# -->
"""A dev-push child must never outlive the ``finish`` that spawned it.

**SA-0MX4SKIZG003082B** — the 2026-11-20 incident shape: ``git_push_to_dev``
spawns ``git push`` with ``start_new_session=True`` so a timeout can kill the
whole pre-push hook tree (``run_tests.py`` and its children). That detachment
meant a *killed or aborted* ``finish`` could not reap the push: the child
reparented to PID 1 and ran ``run_tests.py --scope full`` against a worktree
whose finish had already exited, contributing a false
``reason: infrastructure`` red gate to a driven child.

Every expectation below is pinned against a **real** child process (a sleeper
standing in for ``git push``), so the assertions are about a process actually
being signalled, reaped and gone — never about a fake that reports having been
killed.

Coverage map:

* AC1 — the push child is terminated (or awaited) before ``finish`` returns
  on success, classified abort, unexpected exception, SIGINT and SIGTERM
  (:class:`TestGitPushToDevChildLifetime`, :class:`TestFinishSweep`,
  :class:`TestSignalSweep`).
* AC2 — nothing stays registered as in-flight after a ``finish`` exits, so no
  orphan ``…:refs/heads/dev`` push can be reparented to PID 1.
* AC2 (SIGKILL) — the push child is tied to its parent at the kernel level
  (``PR_SET_PDEATHSIG`` plus a group-killing guardian) and swept at
  interpreter exit (``atexit``), so even a ``finish`` killed with SIGKILL
  leaves no orphaned push or pre-push hook tree
  (:class:`TestParentDeathAndAtexit`).
* AC3 — the incident shape itself: an interrupt lands while the push is still
  running, and no orphaned push remains
  (:class:`TestIncidentShape`).
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Self
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

_SKILL_ROOT = REPO_ROOT / "skill"
if str(_SKILL_ROOT) not in sys.path:
    sys.path.append(_SKILL_ROOT)

from skill.implement.scripts import implement

# The fixture lives in the sibling module; importing it registers it here.
# ``sandbox`` is aliased and rebound below: a direct import of the name is
# reported as unused-then-redefined (ruff F811) by every test method that
# requests the fixture as an argument (SA-0MXOZ12IA003IGG9).
from skill.implement.tests.test_implement_push_from_worktree import (
    _stubbed_finish,
)
from skill.implement.tests.test_implement_push_from_worktree import (
    sandbox as _sandbox_fixture,
)

sandbox = _sandbox_fixture

_REAL_POPEN = subprocess.Popen

#: A sleeper long enough that a leak is unmistakable, short enough that a
#: leaked process cannot outlast the test session.
_HANG_SECONDS = 120.0


# ---------------------------------------------------------------------------
# Helpers — real children, real process state
# ---------------------------------------------------------------------------


def _spawn_sleeper(seconds: float = _HANG_SECONDS) -> subprocess.Popen:
    """Spawn a real child in its own session, standing in for ``git push``.

    Mirrors how the production push child is spawned (``start_new_session``,
    piped stdout/stderr), so the process-group kill under test is exercised
    for real.
    """
    return _REAL_POPEN(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )


def _pid_alive(pid: int) -> bool:
    """True when *pid* still exists (a zombie counts as alive)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - same-generation child
        return True
    return True


def _await_gone(pid: int, timeout: float = 5.0) -> bool:
    """Poll until *pid* is gone; True when it disappeared in time."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _pid_alive(pid)


class _SleeperPush:
    """A ``subprocess.Popen`` factory handing out a real hanging child.

    ``communicate`` is proxied so a test can make it fail (an unexpected
    exception) or hang (a timeout) while the child genuinely keeps running.
    """

    def __init__(
        self, communicate_hook=None, exit_after: float = _HANG_SECONDS
    ) -> None:
        self.hook = communicate_hook
        self.exit_after = exit_after
        self.children: list[subprocess.Popen] = []

    def __call__(self, argv, **kwargs) -> _SleeperPushHandle:
        # Only the dev push is faked; helper git commands (``run_cmd`` /
        # ``subprocess.run``) still run for real.
        if list(argv[:2]) != ["git", "push"]:
            return _REAL_POPEN(argv, **kwargs)
        child = _spawn_sleeper(self.exit_after)
        self.children.append(child)
        return _SleeperPushHandle(child, self.hook)


class _SleeperPushHandle:
    """Delegates the ``Popen`` surface to a real child; ``communicate`` is proxied."""

    def __init__(self, child: subprocess.Popen, hook) -> None:
        self._child = child
        self._hook = hook

    @property
    def pid(self) -> int:
        return self._child.pid

    @property
    def returncode(self) -> int | None:
        return self._child.returncode

    def poll(self) -> int | None:
        return self._child.poll()

    def kill(self) -> None:
        self._child.kill()

    def wait(self, timeout: float | None = None) -> int:
        return self._child.wait(timeout=timeout)

    def communicate(self, timeout: float | None = None):
        if self._hook is not None:
            self._hook()
        return self._child.communicate(timeout=timeout)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info) -> None:
        self._child.__exit__(*exc_info)


@pytest.fixture
def no_live_push_children():
    """Start and finish every test with an empty in-flight push registry."""
    implement._live_push_children.clear()
    yield
    implement._terminate_live_push_children("test teardown")
    assert implement._live_push_children == [], (
        "the test leaked a registered push child"
    )


@pytest.fixture
def push_child_factory(monkeypatch):
    """Route the push's ``Popen`` onto real child processes."""
    factories: list[_SleeperPush] = []

    def install(**kwargs) -> _SleeperPush:
        factory = _SleeperPush(**kwargs)
        monkeypatch.setattr(implement.subprocess, "Popen", factory)
        factories.append(factory)
        return factory

    return install


# ---------------------------------------------------------------------------
# AC1 — ``git_push_to_dev`` never leaves its child running
# ---------------------------------------------------------------------------


class TestGitPushToDevChildLifetime:
    def test_unexpected_exception_kills_the_in_flight_push_child(
        self, tmp_path, push_child_factory, no_live_push_children
    ) -> None:
        """An unexpected exception mid-communicate reaps the detached child."""

        factory = push_child_factory()

        def boom() -> None:
            raise RuntimeError("push child died on us")

        factory.hook = boom

        assert implement.git_push_to_dev(str(tmp_path), "wl-test", "abc123",
                                         timeout=30) is False

        child = factory.children[0]
        assert _await_gone(child.pid), (
            "an unexpected exception left the dev-push child alive — it would "
            "orphan itself to PID 1 and run the full suite (SA-0MX4SKIZG003082B)"
        )
        assert implement._live_push_child_count() == 0

    def test_timeout_terminates_the_push_child(
        self, tmp_path, push_child_factory, no_live_push_children
    ) -> None:
        """The classified abort (timeout) leaves no live push child."""

        factory = push_child_factory()

        with pytest.raises(implement.PushTimeoutError):
            implement.git_push_to_dev(
                str(tmp_path), "wl-test", "abc123", timeout=0.3
            )

        child = factory.children[0]
        assert _await_gone(child.pid)
        assert implement._live_push_child_count() == 0

    def test_successful_push_child_is_awaited_and_reaped(
        self, tmp_path, push_child_factory, no_live_push_children
    ) -> None:
        """A successful push has already waited for (and reaped) its child."""

        factory = push_child_factory(exit_after=0.15)

        assert (
            implement.git_push_to_dev(
                str(tmp_path), "wl-test", "abc123", timeout=30
            )
            is True
        )

        child = factory.children[0]
        assert child.returncode == 0, "the push child never ran to completion"
        assert not _pid_alive(child.pid), "the finished push child was not reaped"
        assert implement._live_push_child_count() == 0


# ---------------------------------------------------------------------------
# AC1/AC2 — ``phase_finish`` sweeps whatever is still in flight
# ---------------------------------------------------------------------------


def _run_finish_with_push(sandbox, pushes, push_impl):
    """Drive ``phase_finish`` with a substituted dev-push boundary."""
    with (
        _stubbed_finish(sandbox, sandbox["feature_short"], pushes),
        patch.object(implement, "git_push_to_dev", push_impl),
    ):
        return implement.phase_finish(
            "SA-TEST", json_output=True, no_refactor=True
        )


class TestFinishSweep:
    @pytest.mark.parametrize(
        "failure",
        [None, "unexpected", "timeout"],
    )
    def test_finish_sweeps_the_live_push_child(
        self,
        sandbox,
        tmp_path,
        failure: str | None,
        monkeypatch,
        no_live_push_children,
    ) -> None:
        """Success, an unexpected exception and a classified abort each leave
        no registered (let alone running) push child behind.
        """

        children: list[subprocess.Popen] = []

        def push_with_live_child(cwd, branch, commit_hash=None, **kwargs):
            child = _spawn_sleeper(0.05 if failure is None else _HANG_SECONDS)
            children.append(child)
            implement._register_live_push_child(child)
            if failure == "unexpected":
                raise RuntimeError("unexpected finish failure mid-push")
            if failure == "timeout":
                raise implement.PushTimeoutError(
                    commit_hash or "abc123", branch, 0.3
                )
            evidence_out = kwargs.get("evidence_out")
            if evidence_out is not None:
                evidence_out.update(
                    {
                        "root": str(cwd),
                        "head": commit_hash,
                        "pushed": commit_hash,
                        "full_suite": "cached",
                    }
                )
            return True

        report = _run_finish_with_push(sandbox, [], push_with_live_child)

        assert implement._live_push_child_count() == 0, (
            "finish returned with a dev-push child still registered as in "
            "flight (SA-0MX4SKIZG003082B)"
        )
        assert _await_gone(children[0].pid), (
            "finish returned while its dev-push child was still running"
        )
        assert report["success"] is (failure is None), report.get("message")

    def test_no_push_child_survives_a_finish_that_exits(
        self, sandbox, no_live_push_children
    ) -> None:
        """AC2 — a finished run owns no detached ``…:refs/heads/dev`` push.

        The incident's orphan showed up as a ``git push …:refs/heads/dev``
        reparented to PID 1; nothing may be registered or running once finish
        returns.
        """
        children: list[subprocess.Popen] = []

        def push_with_live_child(cwd, branch, commit_hash=None, **kwargs):
            child = _spawn_sleeper()
            children.append(child)
            implement._register_live_push_child(child)
            raise RuntimeError("finish aborted while the push was in flight")

        report = _run_finish_with_push(sandbox, [], push_with_live_child)

        assert report["success"] is False
        assert implement._live_push_children == []
        assert _await_gone(children[0].pid)


# ---------------------------------------------------------------------------
# AC1 — SIGINT / SIGTERM
# ---------------------------------------------------------------------------


class TestSignalSweep:
    @pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
    def test_signal_cleanup_terminates_the_live_push_child(
        self, signum, monkeypatch, no_live_push_children
    ) -> None:
        """The SIGINT/SIGTERM cleanup reaps the push child before teardown."""
        for name in ("_worktree_path_global", "_work_item_id_global",
                     "_repo_root_global", "_child_lock_global"):
            monkeypatch.setattr(implement, name, None)
        monkeypatch.setattr(implement, "_gate_index_global", None)

        child = _spawn_sleeper()
        implement._register_live_push_child(child)

        implement._handle_signal_cleanup(signum)

        assert _await_gone(child.pid), (
            f"{signal.Signals(signum).name} left the dev-push child running"
        )
        assert implement._live_push_children == []


# ---------------------------------------------------------------------------
# AC3 — the incident shape: an interrupt lands while the push is running
# ---------------------------------------------------------------------------


class TestIncidentShape:
    def test_interrupt_during_the_push_leaves_no_orphaned_push(
        self, tmp_path, push_child_factory, no_live_push_children
    ) -> None:
        """A signal landing mid-push cannot orphan the push (SA-0MX4SKIZG003082B).

        The timer fires while ``git_push_to_dev`` is blocked inside
        ``communicate`` — the exact window in which the 2026-11-20 orphan was
        left behind — and runs the production signal-cleanup body.
        """

        factory = push_child_factory()
        previous = signal.getsignal(signal.SIGALRM)
        interrupted: list[int] = []

        def _interrupt(_signum, _frame) -> None:
            # ``ITIMER_REAL`` delivers SIGALRM; stand in for the SIGTERM a
            # killed finish receives and run the real handler's cleanup body,
            # minus ``os._exit`` (which would take the test process with it).
            signum = signal.SIGTERM
            interrupted.append(signum)
            implement._handle_signal_cleanup(signum)

        try:
            signal.signal(signal.SIGALRM, _interrupt)
            signal.setitimer(signal.ITIMER_REAL, 0.4)
            assert (
                implement.git_push_to_dev(
                    str(tmp_path), "wl-test", "abc123", timeout=30
                )
                is False
            )
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)

        assert interrupted == [signal.SIGTERM], "the interrupt never landed"
        child = factory.children[0]
        assert _await_gone(child.pid), (
            "an interrupted finish orphaned its dev-push child, which would "
            "reparent to PID 1 and keep running the full suite"
        )


# ---------------------------------------------------------------------------
# AC2 — a SIGKILLed finish (no finally, no signal handler) cannot orphan it
# ---------------------------------------------------------------------------


class TestParentDeathAndAtexit:
    def test_push_spawn_passes_a_parent_death_preexec(
        self, tmp_path, monkeypatch, no_live_push_children
    ) -> None:
        """``git_push_to_dev`` arms the child's lifetime tie at spawn time."""
        recorded: dict = {}
        factory = _SleeperPush(exit_after=0.05)

        def recording_popen(argv, **kwargs):
            if list(argv[:2]) == ["git", "push"]:
                recorded.update(kwargs)
            return factory(argv, **kwargs)

        monkeypatch.setattr(implement.subprocess, "Popen", recording_popen)

        assert (
            implement.git_push_to_dev(
                str(tmp_path), "wl-test", "abc123", timeout=30
            )
            is True
        )
        assert recorded.get("start_new_session") is True, (
            "the timeout process-group kill still needs its own session"
        )
        assert callable(recorded.get("preexec_fn")), (
            "the push child spawned by finish must carry a parent-death tie "
            "(SA-0MX4SKIZG003082B AC2)"
        )

    @pytest.mark.skipif(
        not sys.platform.startswith("linux"),
        reason="PR_SET_PDEATHSIG is Linux-only",
    )
    def test_push_child_is_armed_with_a_parent_death_signal(self) -> None:
        """The real preexec hook sets ``PR_SET_PDEATHSIG = SIGKILL``."""
        probe = (
            "import ctypes\n"
            "value = ctypes.c_int(0)\n"
            "ctypes.CDLL(None).prctl(2, ctypes.byref(value), 0, 0, 0)\n"
            "print(value.value)\n"
        )
        proc = _REAL_POPEN(
            [sys.executable, "-c", probe],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            preexec_fn=implement._push_child_preexec(os.getpid()),
        )
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, err
        assert int(out.strip()) == int(signal.SIGKILL), (
            "the push child's parent-death signal is not armed; a SIGKILLed "
            "finish would orphan it to PID 1"
        )

    @pytest.mark.skipif(
        os.name != "posix", reason="requires fork/preexec_fn"
    )
    def test_sigkilled_finish_leaves_no_orphaned_push_tree(self) -> None:
        """Incident shape under SIGKILL: finish dies, the push tree dies too.

        The helper stands in for ``finish``: it spawns a push-shaped child
        (``start_new_session`` + the production preexec hook) which in turn
        spawns a long sleeper standing in for the pre-push hook's
        ``run_tests.py``. SIGKILLing the helper runs no Python cleanup at all,
        so only the kernel parent-death tie and the push guardian can remove
        the tree.
        """
        helper = f'''
import os, subprocess, sys, time
sys.path.insert(0, {str(REPO_ROOT)!r})
from skill.implement.scripts import implement
push = subprocess.Popen(
    [sys.executable, "-c",
     "import subprocess, sys, time\\n"
     "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\\n"
     "print(g.pid, flush=True)\\n"
     "time.sleep(120)\\n"],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    start_new_session=True,
    preexec_fn=implement._push_child_preexec(os.getpid()),
)
grandchild = int(push.stdout.readline())
print(push.pid, grandchild, flush=True)
time.sleep(120)
'''
        proc = _REAL_POPEN(
            [sys.executable, "-c", helper],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        push_pid = grandchild_pid = 0
        try:
            line = proc.stdout.readline()
            assert line, (
                f"helper never reported pids: {proc.stderr.read()!r}"
            )
            push_pid, grandchild_pid = map(int, line.split())
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
            assert _await_gone(push_pid, timeout=10.0), (
                "a SIGKILLed finish left its dev-push child orphaned to PID 1"
            )
            assert _await_gone(grandchild_pid, timeout=10.0), (
                "the pre-push hook tree outlived the push child and the "
                "SIGKILLed finish"
            )
        finally:
            for pid in (push_pid, grandchild_pid):
                if pid and _pid_alive(pid):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
            if _pid_alive(proc.pid):
                proc.kill()
            try:
                proc.wait(timeout=10)
            except Exception:  # noqa: BLE001, S110 - best-effort cleanup
                pass

    def test_atexit_sweeps_a_registered_push_child(self) -> None:
        """A normal interpreter exit reaps whatever the registry still holds."""
        script = (
            "import subprocess, sys\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "from skill.implement.scripts import implement\n"
            "child = subprocess.Popen(\n"
            "    [sys.executable, '-c', 'import time; time.sleep(120)'],\n"
            "    start_new_session=True,\n"
            ")\n"
            "implement._register_live_push_child(child)\n"
            "print(child.pid, flush=True)\n"
        )
        proc = _REAL_POPEN(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, err = proc.communicate(timeout=20)
        assert proc.returncode == 0, err
        child_pid = int(out.strip())
        assert _await_gone(child_pid), (
            "interpreter exit left a registered dev-push child orphaned to "
            "PID 1"
        )

    def test_live_sweep_terminates_every_registered_child(
        self, no_live_push_children
    ) -> None:
        """The exit sweep must not skip children as it unregisters them."""
        children = [_spawn_sleeper() for _ in range(2)]
        try:
            for child in children:
                implement._register_live_push_child(child)
            terminated = implement._terminate_live_push_children("test sweep")
            assert terminated == 2
            assert implement._live_push_children == []
            for child in children:
                assert _await_gone(child.pid), (
                    f"registered push child pid={child.pid} survived the sweep"
                )
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
        assert implement._live_push_child_count() == 0