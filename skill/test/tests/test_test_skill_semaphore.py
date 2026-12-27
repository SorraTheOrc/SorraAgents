"""Integration tests: test skill + shared concurrency semaphore.

Covers SA-0MTG5U75A001F1RG (extend the test skill to use the shared
concurrency primitive):

- AC1: `run_tests.py` bounds concurrent test runs via the shared "test"
  semaphore — a saturated slot makes an ACTUAL run wait (bounded, not
  fail-fast) and report a clear failure notice instead of crashing.
- AC2: test runs use the "test" semaphore namespace, independent of the
  "audit" namespace (holding the audit slot never blocks test runs).
- AC3: `TEST_MAX_CONCURRENCY` env var configures the ceiling; values are
  clamped/validated like the audit runner's `AUDIT_MAX_CONCURRENCY`.
- AC4: cache hits are served WITHOUT acquiring a slot — the semaphore only
  gates actual executions, so cache read/write/dedup/TTL are unchanged.
- AC5: concurrent test-style runs are bounded cross-process (real
  subprocesses through the real `_test_concurrency_slot` context manager).

Also pins the *calibrated default* (SA-0MVWZQ269009SJXV AC2, superseding the
deleted SA-0MVE995PV0077QB5 slice): the resolved ceiling is 6 with no env
override, its rationale cites the calibration artifact and the work item, and
an un-overridden cross-process batch never exceeds 6 active slots. The
pinning test stays inert until the constant raise lands, then activates
permanently so a silent reversion to 2 fails.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

# ---------------------------------------------------------------------------
# Bootstrap sys.path — mirror test_run_tests_scope.py so `import run_tests`
# works regardless of collection order (the stdlib `test` package would
# otherwise shadow <skills>/test when only the skills root is on sys.path).
# ---------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_SCRIPT_DIR = Path(__file__).resolve().parent
_RUNNER_DIR = _SCRIPT_DIR.parent / "scripts"  # <skills>/test/scripts
if str(_RUNNER_DIR) not in sys.path:
    sys.path.insert(0, str(_RUNNER_DIR))

from run_tests import (
    NOTICE_SLOT_BUSY,
    SLOT_BUSY_NOTICE_PREFIX,
    TEST_LOCK_JITTER_DEFAULT,
    TEST_LOCK_JITTER_ENV,
    TEST_LOCK_TIMEOUT_DEFAULT,
    TEST_LOCK_TIMEOUT_ENV,
    TEST_MAX_CONCURRENCY_DEFAULT,
    TEST_MAX_CONCURRENCY_ENV,
    TEST_SEMAPHORE_NAME,
    TestConcurrencyTimeout,
    _cached_runner,
    _test_lock_jitter,
    _test_lock_timeout,
    _test_semaphore_max_workers,
    paced_runner,
    run_suite,
)

pytest.importorskip("shared.process_semaphore")

from shared.process_semaphore import ENV_LOCK_DIR, Semaphore


@pytest.fixture(autouse=True)
def _isolate_semaphore_dir(tmp_path, monkeypatch):
    """Isolate the shared lock dir and clear test/audit env per test."""
    monkeypatch.setenv(ENV_LOCK_DIR, str(tmp_path / "locks"))
    # The CPU availability gate (SA-0MXIV59PR008683O) is orthogonal to these
    # semaphore/namespace pins and its sampling window inflates their tight
    # timing bounds — disable it here; its own coverage lives in
    # test_run_tests_cpu_gate.py.
    monkeypatch.setenv("TEST_CPU_THRESHOLD", "101")
    monkeypatch.delenv(TEST_MAX_CONCURRENCY_ENV, raising=False)
    monkeypatch.delenv(TEST_LOCK_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv(TEST_LOCK_JITTER_ENV, raising=False)
    monkeypatch.delenv("AUDIT_MAX_CONCURRENCY", raising=False)
    monkeypatch.delenv("AUDIT_LOCK_TIMEOUT", raising=False)


# ---------------------------------------------------------------------------
# Cross-process worker shims (real _test_concurrency_slot in subprocesses)
# ---------------------------------------------------------------------------

WORKER_TEMPLATE = r"""
import json
import os
import sys
import time

sys.path.insert(0, os.environ["RUNNER_DIR"])

from run_tests import _test_concurrency_slot  # noqa: E402

hold = float(os.environ.get("SEM_HOLD", "0.3"))
result = {"acquired": None, "released": None, "error": None}
try:
    with _test_concurrency_slot():
        result["acquired"] = time.time()
        print(json.dumps(result), file=sys.stderr, flush=True)
        time.sleep(hold)
        result["released"] = time.time()
except Exception as exc:  # noqa: BLE001
    result["error"] = f"{type(exc).__name__}: {exc}"

print(json.dumps(result))
sys.exit(0 if result["acquired"] is not None else 1)
"""


def _run_workers(n, hold=0.3, timeout=30, *, use_default_ceiling=False):
    """Launch *n* concurrent worker subprocesses sharing the "test" slot.

    Each worker goes through the real ``_test_concurrency_slot`` context
    manager (the exact path run_tests.py uses to bound executions). By default
    ``TEST_MAX_CONCURRENCY`` is inherited from the test environment; with
    *use_default_ceiling* the variable is removed from the child environment
    so the calibrated default is resolved with no override
    (SA-0MVWZQ269009SJXV AC2).
    """
    procs = []
    for _ in range(n):
        env = dict(os.environ)
        if use_default_ceiling:
            env.pop(TEST_MAX_CONCURRENCY_ENV, None)
        env.update(
            {
                "RUNNER_DIR": str(_RUNNER_DIR),
                "SEM_HOLD": str(hold),
            }
        )
        procs.append(
            subprocess.Popen(
                [sys.executable, "-c", WORKER_TEMPLATE],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
        )
    results = []
    for p in procs:
        out, err = p.communicate(timeout=timeout + 30)
        try:
            results.append(json.loads(out.strip()))
        except json.JSONDecodeError:
            results.append(
                {
                    "acquired": None,
                    "released": None,
                    "error": f"bad output: {out} {err}",
                }
            )
    return results


def _max_concurrent(results):
    """Compute the maximum number of overlapping slot holdings."""
    intervals = [
        (r["acquired"], r["released"])
        for r in results
        if r.get("acquired") is not None and r.get("released") is not None
    ]
    events = []
    for start, end in intervals:
        events.append((start, 1))
        events.append((end, -1))
    events.sort(key=lambda e: (e[0], -e[1]))
    active = 0
    max_active = 0
    for _ts, delta in events:
        active += delta
        max_active = max(max_active, active)
    return max_active


# ---------------------------------------------------------------------------
# AC3: env resolution for the test ceiling and lock timeout
# ---------------------------------------------------------------------------


def test_default_ceiling():
    """Without TEST_MAX_CONCURRENCY, the ceiling is the documented default."""
    assert _test_semaphore_max_workers() == TEST_MAX_CONCURRENCY_DEFAULT


def test_ceiling_from_env(monkeypatch):
    """TEST_MAX_CONCURRENCY env drives the ceiling; invalid/zero are safe."""
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "1")
    assert _test_semaphore_max_workers() == 1
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "0")
    assert _test_semaphore_max_workers() == 1  # clamped to >= 1
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "bogus")
    assert _test_semaphore_max_workers() == TEST_MAX_CONCURRENCY_DEFAULT


def test_lock_timeout_resolution(monkeypatch):
    """TEST_LOCK_TIMEOUT env drives the bounded wait; invalid falls back."""
    assert _test_lock_timeout() == TEST_LOCK_TIMEOUT_DEFAULT
    monkeypatch.setenv(TEST_LOCK_TIMEOUT_ENV, "0.25")
    assert _test_lock_timeout() == 0.25
    monkeypatch.setenv(TEST_LOCK_TIMEOUT_ENV, "bogus")
    assert _test_lock_timeout() == TEST_LOCK_TIMEOUT_DEFAULT


def test_lock_jitter_resolution(monkeypatch):
    """TEST_LOCK_JITTER drives the deadline stagger; invalid/out-of-range
    values fall back to the default (SA-0MVEDOF7A004TSWD)."""
    assert _test_lock_jitter() == TEST_LOCK_JITTER_DEFAULT
    monkeypatch.setenv(TEST_LOCK_JITTER_ENV, "0.25")
    assert _test_lock_jitter() == 0.25
    monkeypatch.setenv(TEST_LOCK_JITTER_ENV, "0")
    assert _test_lock_jitter() == 0.0  # explicit opt-out is honoured
    monkeypatch.setenv(TEST_LOCK_JITTER_ENV, "bogus")
    assert _test_lock_jitter() == TEST_LOCK_JITTER_DEFAULT
    monkeypatch.setenv(TEST_LOCK_JITTER_ENV, "1.5")
    assert _test_lock_jitter() == TEST_LOCK_JITTER_DEFAULT
    monkeypatch.setenv(TEST_LOCK_JITTER_ENV, "-0.1")
    assert _test_lock_jitter() == TEST_LOCK_JITTER_DEFAULT


def test_saturation_notice_has_stagger_guidance(monkeypatch, tmp_path):
    """AC3: the saturation notice tells callers to wait a staggered delay
    before retrying (so a herd does not re-enter the pool in lockstep)."""
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "1")
    monkeypatch.setenv(TEST_LOCK_TIMEOUT_ENV, "0.2")

    holder = Semaphore(TEST_SEMAPHORE_NAME, max_workers=1, timeout=5)
    holder.acquire()
    try:
        result = run_suite("pytest", cwd=tmp_path, use_cache=False, force=True)
    finally:
        holder.release()

    assert result["success"] is False
    notice = result["notice"]
    assert "no free slot within 0s" in notice, notice
    assert "staggered delay" in notice, notice
    assert "retrying" in notice, notice


def test_saturation_with_all_present_slots_reports_slot_busy(
    monkeypatch, tmp_path
):
    """AC3: genuinely full pool still reports the unchanged ``slot_busy``.

    Every slot present in the namespace — including higher indices 2..7 the
    waiter's own ceiling never creates — is held for the whole
    ``TEST_LOCK_TIMEOUT``. The run must still raise ``TestConcurrencyTimeout``
    carrying the shipped ``slot_busy`` code and the existing staggered-retry
    guidance, so ``slot_busy`` keeps meaning genuine saturation (never "the
    waiter failed to discover capacity").
    """
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "2")
    monkeypatch.setenv(TEST_LOCK_TIMEOUT_ENV, "0.2")

    # Create slots 0..7 and hold every one of them.
    holders = []
    for _ in range(8):
        sem = Semaphore(TEST_SEMAPHORE_NAME, max_workers=8, timeout=5)
        sem.acquire()
        holders.append(sem)
    try:
        result = run_suite("pytest", cwd=tmp_path, use_cache=False, force=True)
    finally:
        for sem in holders:
            sem.release()

    assert result["success"] is False, result
    assert result.get("notice_code") == NOTICE_SLOT_BUSY, result
    notice = result["notice"]
    assert notice.startswith(SLOT_BUSY_NOTICE_PREFIX), notice
    assert "no free slot within 0s" in notice, notice
    assert "staggered delay" in notice, notice
    assert "retrying" in notice, notice


# ---------------------------------------------------------------------------
# AC1: run_tests.py execution is gated by the "test" semaphore
# ---------------------------------------------------------------------------


def test_run_suite_waits_bounded_on_saturated_slot(monkeypatch, tmp_path):
    """With the "test" slot held, an ACTUAL run waits (bounded, no
    fail-fast) and reports a clear concurrency notice instead of
    executing or crashing."""
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "1")
    monkeypatch.setenv(TEST_LOCK_TIMEOUT_ENV, "0.3")

    holder = Semaphore(TEST_SEMAPHORE_NAME, max_workers=1, timeout=5)
    holder.acquire()
    try:
        start = time.monotonic()
        result = run_suite("pytest", cwd=tmp_path, use_cache=False, force=True)
        elapsed = time.monotonic() - start
    finally:
        holder.release()

    assert result["success"] is False
    assert "concurrency slot" in result["notice"], result
    # Bounded wait (>= the 0.3s bound), not fail-fast and not a hang.
    assert elapsed >= 0.2, f"did not wait for the bound: {elapsed:.2f}s"
    assert elapsed < 5.0, f"wait exceeded the bound: {elapsed:.2f}s"


def test_cached_runner_waits_bounded_on_saturated_slot(monkeypatch, tmp_path):
    """The cache-miss runner (_cached_runner) is gated: with the slot held
    it raises TestConcurrencyTimeout after the bound (AC1 cache path)."""
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "1")
    monkeypatch.setenv(TEST_LOCK_TIMEOUT_ENV, "0.2")

    holder = Semaphore(TEST_SEMAPHORE_NAME, max_workers=1, timeout=5)
    holder.acquire()
    try:
        start = time.monotonic()
        with pytest.raises(TestConcurrencyTimeout):
            _cached_runner("pytest -q -r a", str(tmp_path), 60)
        elapsed = time.monotonic() - start
    finally:
        holder.release()

    assert elapsed >= 0.15, f"did not wait for the bound: {elapsed:.2f}s"
    assert elapsed < 5.0, f"wait exceeded the bound: {elapsed:.2f}s"


def test_run_suite_proceeds_when_slot_free(monkeypatch, tmp_path):
    """With a free slot the run executes normally (mocked command)."""
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "1")

    with mock.patch(
        "run_tests._run_cmd",
        return_value=SimpleNamespace(stdout="passed", stderr="", returncode=0),
    ):
        result = run_suite("pytest", cwd=tmp_path, use_cache=False, force=True)

    assert result["success"] is True
    assert result["notice"] == ""


# ---------------------------------------------------------------------------
# AC4: cache hits never acquire a slot
# ---------------------------------------------------------------------------


def test_cached_hit_served_without_slot(monkeypatch, tmp_path):
    """A cached result is served immediately even while the "test" slot is
    held — the semaphore gates executions only, never cache lookups."""
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "1")
    monkeypatch.setenv(TEST_LOCK_TIMEOUT_ENV, "0.2")

    holder = Semaphore(TEST_SEMAPHORE_NAME, max_workers=1, timeout=5)
    holder.acquire()
    try:
        hit = {
            "stdout": "passed",
            "stderr": "",
            "exit_code": 0,
            "cached": True,
            "scope": "full",
        }
        with mock.patch("run_tests.run_cached", return_value=hit):
            start = time.monotonic()
            result = run_suite("pytest", cwd=tmp_path, use_cache=True, force=True)
            elapsed = time.monotonic() - start
    finally:
        holder.release()

    assert result["success"] is True
    assert result["cached"] is True
    # Well under the 0.2s bound: served without acquiring the held slot.
    assert elapsed < 0.15, f"cache hit blocked on the slot: {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# AC2: "test" namespace is independent of the "audit" namespace
# ---------------------------------------------------------------------------


def test_test_namespace_independent_of_audit(monkeypatch, tmp_path):
    """Holding the "audit" semaphore never blocks a "test" run (AC2)."""
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "1")

    audit_holder = Semaphore("audit", max_workers=1, timeout=5)
    audit_holder.acquire()
    try:
        with mock.patch(
            "run_tests._run_cmd",
            return_value=SimpleNamespace(stdout="passed", stderr="", returncode=0),
        ):
            start = time.monotonic()
            result = run_suite("pytest", cwd=tmp_path, use_cache=False, force=True)
            elapsed = time.monotonic() - start
    finally:
        audit_holder.release()

    assert result["success"] is True, result
    assert elapsed < 1.0, f"audit holder blocked test run: {elapsed:.2f}s"


# ---------------------------------------------------------------------------
# AC5: cross-process concurrency is bounded
# ---------------------------------------------------------------------------


def test_concurrent_runs_bounded_cross_process(monkeypatch):
    """N concurrent test-style runs (real subprocesses, real
    _test_concurrency_slot) never exceed the TEST_MAX_CONCURRENCY ceiling."""
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "2")
    results = _run_workers(6, hold=0.3, timeout=30)
    acquired = [r for r in results if r.get("acquired") is not None]
    assert len(acquired) == 6, f"not all workers acquired: {results}"
    assert _max_concurrent(results) <= 2, f"ceiling exceeded: {results}"
    assert all(r.get("error") is None for r in results), results


def test_single_ceiling_serializes_cross_process(monkeypatch):
    """TEST_MAX_CONCURRENCY=1 serializes concurrent runs (max 1 active)."""
    monkeypatch.setenv(TEST_MAX_CONCURRENCY_ENV, "1")
    results = _run_workers(3, hold=0.2, timeout=30)
    acquired = [r for r in results if r.get("acquired") is not None]
    assert len(acquired) == 3, f"starvation/deadlock: {results}"
    assert _max_concurrent(results) == 1, f"not serialized: {results}"


# ---------------------------------------------------------------------------
# Calibrated default ceiling (SA-0MVWZQ269009SJXV AC2)
# ---------------------------------------------------------------------------

#: Calibration artifact cited by the raised constant's rationale. Its citation
#: in ``run_tests.py`` lands with the constant raise (SA-0MVF796SL006XV80);
#: until then the pinning test is inert so this test-first slice keeps the
#: tree green. Once present the test stays active, so reverting the constant
#: to 2 fails instead of silently skipping.
CALIBRATION_ARTIFACT = "docs/dev/test-ceiling-validation.json"
CALIBRATION_ARTIFACT_NAME = CALIBRATION_ARTIFACT.rsplit("/", 1)[-1]
CALIBRATED_WORK_ITEM = "SA-0MVWZQ269009SJXV"
RUNNER_SOURCE_PATH = _RUNNER_DIR / "run_tests.py"


def _runner_source_text() -> str:
    return RUNNER_SOURCE_PATH.read_text(encoding="utf-8")


#: Activation marker computed once at import: the constant raise
#: (SA-0MVF796SL006XV80) introduces the work-item id and calibration-artifact
#: citation into ``run_tests.py``. Before that the pinning test is red against
#: the pre-change tree (resolved default 2), so it is skipped to keep this
#: test-first slice green. After either citation lands the guard is permanently
#: inert, and the test asserts *both* citations adjacent to the constant, so a
#: reversion to 2 (or a citation removed from the rationale) fails instead of
#: silently skipping.
_RUNNER_SOURCE = _runner_source_text()
_CALIBRATED_DEFAULT_LANDED = (
    CALIBRATED_WORK_ITEM in _RUNNER_SOURCE
    or CALIBRATION_ARTIFACT_NAME in _RUNNER_SOURCE
)


def _adjacent_constant_comment(source: str, name: str) -> str:
    """Return the constant's adjacent comment block and its constant group.

    The concurrency constants share one commented group (``TEST_SEMAPHORE_NAME``,
    ``TEST_MAX_CONCURRENCY_ENV``, ``TEST_MAX_CONCURRENCY_DEFAULT``), so walk up
    from *name* through the group to the blank line that separates the block
    from the preceding code.
    """
    lines = source.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith(name))
    block_start = index
    while block_start > 0 and lines[block_start - 1].strip():
        block_start -= 1
    return "\n".join(lines[block_start : index + 1])


@pytest.mark.skipif(
    not _CALIBRATED_DEFAULT_LANDED,
    reason=(
        "calibrated default not yet landed (SA-0MVF796SL006XV80): "
        f"{RUNNER_SOURCE_PATH.name} does not yet cite {CALIBRATED_WORK_ITEM}"
    ),
)
def test_default_is_calibrated_ceiling():
    """Without TEST_MAX_CONCURRENCY the resolved ceiling is the calibrated 6.

    The rationale (constant's adjacent comment) must cite the parent work item
    and the calibration artifact, so the value stays evidence-backed. Reverting
    the constant to 2 while keeping the citation fails here.
    """
    source = _runner_source_text()
    assert _test_semaphore_max_workers() == 6
    assert TEST_MAX_CONCURRENCY_DEFAULT == 6
    rationale = _adjacent_constant_comment(source, "TEST_MAX_CONCURRENCY_DEFAULT")
    assert CALIBRATED_WORK_ITEM in rationale, rationale
    assert CALIBRATION_ARTIFACT_NAME in rationale, rationale


def test_default_ceiling_bounded_cross_process():
    """The un-overridden default bounds concurrency to at most 6 slots.

    Mirrors ``test_concurrent_runs_bounded_cross_process`` but never sets
    ``TEST_MAX_CONCURRENCY``: nine real subprocess workers resolve the default
    (more workers than the ceiling, so the bound is actually exercised),
    so the bound is exercised rather than incidental.
    """
    assert TEST_MAX_CONCURRENCY_ENV not in os.environ
    results = _run_workers(9, hold=0.3, timeout=60, use_default_ceiling=True)
    acquired = [r for r in results if r.get("acquired") is not None]
    assert len(acquired) == 9, f"not all workers acquired: {results}"
    assert _max_concurrent(results) <= 6, f"default ceiling exceeded: {results}"
    assert all(r.get("error") is None for r in results), results


# ---------------------------------------------------------------------------
# paced_runner: reusable pacer entry point (SA-0MUKHCO02009EQFG)
# ---------------------------------------------------------------------------


class TestPacedRunner:
    """``paced_runner`` wraps a cache runner so real executions hold a slot.

    ``run_cached`` invokes its runner only on a cache MISS, so wrapping the
    runner (not ``run_cached``) gives the intended semantics: real
    executions are paced, cache hits never acquire a slot.
    """

    def test_wrapper_does_not_acquire_until_invoked(self):
        """Merely building the wrapper must not touch the semaphore."""
        with mock.patch(
            "run_tests._test_concurrency_slot",
        ) as slot:
            paced = paced_runner(lambda cmd, cwd, t: SimpleNamespace())
            slot.assert_not_called()
            paced("pytest", "/tmp", 10)
            slot.assert_called_once()

    def test_invocation_holds_slot_around_runner(self):
        """The wrapped runner runs inside the ``_test_concurrency_slot``."""
        order: list[str] = []
        lanes: list[str] = []

        @contextlib.contextmanager
        def _fake_slot(lane="full"):
            lanes.append(lane)
            order.append("acquire")
            try:
                yield
            finally:
                order.append("release")

        def _runner(cmd, cwd, timeout):
            order.append("execute")
            return SimpleNamespace(stdout="ok", stderr="", returncode=0)

        with mock.patch("run_tests._test_concurrency_slot", _fake_slot):
            result = paced_runner(_runner)("pytest", "/tmp", 10)

        assert result.stdout == "ok"
        assert lanes == ["full"], lanes
        assert order == ["acquire", "execute", "release"]

    def test_lane_is_forwarded_to_the_slot(self):
        """The pacer publishes its lane so partial runs use the fast pool.

        The lane travels as ambient state (:func:`run_tests._slot_lane`), so the
        slot context manager itself stays zero-argument for callers and test
        doubles; the acquisition must observe the fast lane here.
        """
        import run_tests as run_tests_module

        lanes: list[str] = []

        @contextlib.contextmanager
        def _fake_slot():
            lanes.append(run_tests_module._SLOT_LANE.get())
            yield

        with mock.patch("run_tests._test_concurrency_slot", _fake_slot):
            paced_runner(
                lambda cmd, cwd, t: SimpleNamespace(), lane="fast"
            )("pytest", "/tmp", 10)

        assert lanes == ["fast"], lanes
        # The ambient lane is restored afterwards — a fast partial run can never
        # leak its lane into the caller's next (full) execution.
        assert run_tests_module._SLOT_LANE.get() == "full"

    def test_timeout_propagates_as_test_concurrency_timeout(self):
        """A saturated slot surfaces as ``TestConcurrencyTimeout``."""
        @contextlib.contextmanager
        def _busy_slot(lane="full"):
            raise TestConcurrencyTimeout("busy")
            yield  # pragma: no cover

        with (
            mock.patch("run_tests._test_concurrency_slot", _busy_slot),
            pytest.raises(TestConcurrencyTimeout),
        ):
            paced_runner(
                lambda cmd, cwd, t: SimpleNamespace()
            )("pytest", "/tmp", 10)


class TestPacedRunnerTelemetry:
    """``paced_runner(on_wait=...)`` reports slot-acquisition telemetry."""

    def test_on_wait_receives_queued_at_and_wait_seconds(self):
        order: list[str] = []
        waits: list[tuple[float, float]] = []

        @contextlib.contextmanager
        def _fake_slot(lane="full"):
            order.append("acquire")
            try:
                yield
            finally:
                order.append("release")

        def _runner(cmd, cwd, timeout):
            order.append("execute")
            return SimpleNamespace(stdout="ok", stderr="", returncode=0)

        with mock.patch("run_tests._test_concurrency_slot", _fake_slot):
            paced_runner(
                _runner,
                on_wait=lambda queued_at, wait: waits.append((queued_at, wait)),
            )("pytest", "/tmp", 10)

        assert len(waits) == 1
        queued_at, wait = waits[0]
        assert isinstance(queued_at, float)
        assert wait >= 0.0
        # Telemetry fires after acquisition, before execution.
        assert order == ["acquire", "execute", "release"]

    def test_no_callback_is_silent(self):
        """Omitting ``on_wait`` keeps the previous behaviour (no callback)."""
        with mock.patch(
            "run_tests._test_concurrency_slot",
            contextlib.nullcontext,
        ):
            result = paced_runner(
                lambda c, w, t: SimpleNamespace(stdout="ok", stderr="", returncode=0)
            )("pytest", "/tmp", 10)
        assert result.stdout == "ok"
