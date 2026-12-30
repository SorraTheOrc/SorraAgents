"""Integration tests: the CPU-availability gate in run_tests.py.

Covers SA-0MXIV59PR008683O (only run tests if CPU < 80%):

- AC1/AC5: the gate runs *before* the concurrency semaphore is acquired, so a
  queued run never holds a slot while idle-waiting (deadlock avoidance is
  load-bearing — waiting after acquisition would starve the other lanes).
- AC1/AC5: cache-hit runs bypass the gate entirely (the gate, like the
  semaphore, only guards actual executions).
- AC3/AC5: ``TEST_CPU_THRESHOLD`` / ``TEST_CPU_WAIT_TIMEOUT`` env overrides
  are resolved per acquisition and passed to the shared wait helper.
- Constraint A2/AC5: expiry of ``TEST_CPU_WAIT_TIMEOUT`` surfaces as a clear
  ``test cpu wait timed out:`` failure notice (a ``TestConcurrencyTimeout``
  family error, so existing contention consumers keep working).
- Wiring pin: the runner calls the *shared* helper
  (``skill/shared/wait_for_cpu.py``), not a local reimplementation.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_SCRIPT_DIR = Path(__file__).resolve().parent
_RUNNER_DIR = _SCRIPT_DIR.parent / "scripts"
if str(_RUNNER_DIR) not in sys.path:
    sys.path.insert(0, str(_RUNNER_DIR))

import run_tests
from run_tests import (
    CPU_BUSY_NOTICE_PREFIX,
    NOTICE_SLOT_BUSY,
    TestConcurrencyTimeout,
    TestCpuWaitTimeout,
    _cached_runner,
    paced_runner,
    run_suite,
)

pytest.importorskip("shared.process_semaphore")

from shared.process_semaphore import ENV_LOCK_DIR
from shared.wait_for_cpu import (
    THRESHOLD_ENV,
    WAIT_TIMEOUT_ENV,
    CpuWaitTimeout,
)

_OK_PROC = SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.fixture(autouse=True)
def _isolated_environment(tmp_path, monkeypatch):
    """Isolate the host-wide semaphore and neutralise the CPU gate's real
    sampler (a permissive threshold + no blocking sampling) so these tests
    exercise the *wiring*, never real host load."""
    monkeypatch.setenv(ENV_LOCK_DIR, str(tmp_path / "locks"))
    monkeypatch.setenv(THRESHOLD_ENV, "101")  # every reading proceeds
    monkeypatch.setenv(WAIT_TIMEOUT_ENV, "5")
    monkeypatch.setattr(
        run_tests, "wait_for_cpu", lambda *a, **k: None, raising=True
    )


def _record_gate(monkeypatch, events: list, kwargs: dict | None = None):
    """Replace ``run_tests.wait_for_cpu`` with a recorder."""

    def fake_gate(*args, **kw):
        events.append("cpu_gate")
        if kwargs is not None:
            kwargs.update(kw)

    monkeypatch.setattr(run_tests, "wait_for_cpu", fake_gate, raising=True)


def _record_slot(monkeypatch, events: list):
    """Replace ``run_tests.Semaphore`` with a fake that records entry."""

    class FakeSemaphore:
        def __init__(self, *args, **kw):
            pass

        def __enter__(self):
            events.append("slot_acquire")
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(run_tests, "Semaphore", FakeSemaphore, raising=True)


# ---------------------------------------------------------------------------
# AC1/AC5: the gate runs before semaphore acquisition
# ---------------------------------------------------------------------------


def test_cpu_gate_runs_before_semaphore_acquisition(monkeypatch, tmp_path):
    """An actual execution waits for CPU headroom *before* it touches the
    semaphore — a queued run must never hold a slot while idle-waiting."""
    events: list[str] = []
    _record_gate(monkeypatch, events)
    _record_slot(monkeypatch, events)

    runner = paced_runner(runner=lambda cmd, cwd, timeout: _OK_PROC)
    proc = runner("pytest -q tests/test_one.py", str(tmp_path), 60)

    assert proc is _OK_PROC
    assert events == ["cpu_gate", "slot_acquire"]


def test_gate_resolution_reaches_both_lanes(monkeypatch, tmp_path):
    """The fast lane (partial runs) is gated by the same precondition: the
    gate still runs before slot acquisition."""
    events: list[str] = []
    _record_gate(monkeypatch, events)
    _record_slot(monkeypatch, events)

    runner = paced_runner(
        runner=lambda cmd, cwd, timeout: _OK_PROC, lane="fast"
    )
    proc = runner("pytest -q tests/test_one.py", str(tmp_path), 60)

    assert proc is _OK_PROC
    assert events == ["cpu_gate", "slot_acquire"]


# ---------------------------------------------------------------------------
# AC3/AC5: env-var overrides resolved per acquisition
# ---------------------------------------------------------------------------


def test_env_overrides_are_passed_to_the_gate(monkeypatch, tmp_path):
    """``TEST_CPU_THRESHOLD`` / ``TEST_CPU_WAIT_TIMEOUT`` values are resolved
    at acquisition time and handed to the shared wait helper."""
    monkeypatch.setenv(THRESHOLD_ENV, "42")
    monkeypatch.setenv(WAIT_TIMEOUT_ENV, "99")
    events: list[str] = []
    kwargs: dict = {}
    _record_gate(monkeypatch, events, kwargs)
    _record_slot(monkeypatch, events)

    runner = paced_runner(runner=lambda cmd, cwd, timeout: _OK_PROC)
    runner("pytest -q tests/test_one.py", str(tmp_path), 60)

    assert kwargs.get("threshold") == 42.0
    assert kwargs.get("timeout") == 99.0


# ---------------------------------------------------------------------------
# AC1/AC5: cache hits bypass the gate
# ---------------------------------------------------------------------------


def test_cache_hit_bypasses_cpu_gate(monkeypatch, tmp_path):
    """A cached result is served without ever consulting the CPU gate — the
    gate, like the semaphore, only guards actual executions."""

    def exploding_gate(*args, **kw):  # pragma: no cover - must not run
        raise AssertionError("CPU gate consulted on a cache hit")

    monkeypatch.setattr(run_tests, "wait_for_cpu", exploding_gate, raising=True)
    hit = {
        "stdout": "passed",
        "stderr": "",
        "exit_code": 0,
        "cached": True,
        "scope": "full",
    }
    with mock.patch("run_tests.run_cached", return_value=hit):
        result = run_suite("pytest", cwd=tmp_path, use_cache=True, force=True)

    assert result["success"] is True
    assert result["cached"] is True


# ---------------------------------------------------------------------------
# Constraint A2: expiry surfaces as a clear failure notice
# ---------------------------------------------------------------------------


def test_cpu_wait_timeout_raises_typed_error(monkeypatch, tmp_path):
    """``CpuWaitTimeout`` from the shared helper becomes a
    ``TestCpuWaitTimeout`` carrying the stable notice prefix — and remains a
    ``TestConcurrencyTimeout`` so existing contention consumers keep working."""

    def timing_out(*args, **kw):
        raise CpuWaitTimeout(
            "CPU usage still >= 80% after 1800s; raise TEST_CPU_WAIT_TIMEOUT "
            "to wait longer or lower TEST_CPU_THRESHOLD."
        )

    monkeypatch.setattr(run_tests, "wait_for_cpu", timing_out, raising=True)

    with pytest.raises(TestCpuWaitTimeout) as excinfo:
        _cached_runner("pytest -q tests/test_one.py", str(tmp_path), 60)

    exc = excinfo.value
    assert isinstance(exc, TestConcurrencyTimeout)
    assert str(exc).startswith(CPU_BUSY_NOTICE_PREFIX)
    assert "TEST_CPU_WAIT_TIMEOUT" in str(exc)


def test_run_suite_reports_cpu_wait_failure_notice(monkeypatch, tmp_path):
    """An expired CPU wait makes the suite fail with the clear notice (never
    a crash, never executing the suite)."""

    def timing_out(*args, **kw):
        raise CpuWaitTimeout(
            "CPU usage still >= 80% after 5s; raise TEST_CPU_WAIT_TIMEOUT "
            "to wait longer or lower TEST_CPU_THRESHOLD."
        )

    monkeypatch.setattr(run_tests, "wait_for_cpu", timing_out, raising=True)

    result = run_suite("pytest", cwd=tmp_path, use_cache=False, force=True)

    assert result["success"] is False
    assert result.get("notice_code") == NOTICE_SLOT_BUSY
    assert str(result["notice"]).startswith(CPU_BUSY_NOTICE_PREFIX)


def test_cpu_gate_heartbeat_goes_to_stderr_not_stdout(
    monkeypatch, tmp_path, capsys
):
    """A heartbeat emitted while waiting must reach the operator on stderr —
    never stdout, which carries the parseable ``--json`` document."""

    def waiting_gate(*args, **kw):
        emit = kw.get("emit")
        assert emit is not None, "the runner must supply a gate emit sink"
        emit("Waiting for CPU availability to run tests (1 minutes)")

    monkeypatch.setattr(run_tests, "wait_for_cpu", waiting_gate, raising=True)
    with mock.patch(
        "run_tests._run_cmd",
        return_value=SimpleNamespace(
            returncode=0, stdout="1 passed", stderr=""
        ),
    ):
        result = run_suite("pytest", cwd=tmp_path, use_cache=False, force=True)

    captured = capsys.readouterr()
    assert result["success"] is True
    assert "Waiting for CPU availability" not in captured.out
    assert (
        "Waiting for CPU availability to run tests (1 minutes)"
        in captured.err
    )


# ---------------------------------------------------------------------------
# Wiring pin: the shared helper, not a local reimplementation
# ---------------------------------------------------------------------------


def test_gate_is_wired_to_the_shared_helper(monkeypatch):
    """``run_tests`` calls the shared ``skill/shared/wait_for_cpu.py``
    helper (identity-pinned so a future local fork fails loudly)."""
    import shared.wait_for_cpu as shared_module

    # The autouse fixture patches the gate for isolation; undo it to inspect
    # the real module-level binding.
    monkeypatch.undo()
    assert run_tests.wait_for_cpu is shared_module.wait_for_cpu
    assert run_tests.resolve_cpu_threshold is shared_module.resolve_cpu_threshold
    assert run_tests.CpuWaitTimeout is shared_module.CpuWaitTimeout