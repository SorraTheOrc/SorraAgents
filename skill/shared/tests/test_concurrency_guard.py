"""Concurrency guard test suite (SA-0MSAK2L5P0066GW8).

Contract-first tests that drive the design of the shared cross-process
semaphore (SA-0MSAK2P3J0065POO) and verify the guard behaviour required by
the fan-out investigation (SA-0MSAEKOQE009TEB4):

- AC1: N concurrent audit-style invocations are bounded to the configured
  maximum (active count never exceeds the ceiling).
- AC2: Waiting invocations proceed once a slot frees (no deadlock, no
  starvation for a small bounded wait).
- AC3: Concurrent `wl sync`-style invocations serialize (max 1 active).
- AC4: Configurable ceiling via env var (AUDIT_MAX_CONCURRENCY) takes effect.
- AC5: Runnable via the standard test runner; passes once implementation
  features land.

These tests exercise the semaphore through real subprocesses (cross-process
advisory locking) using lightweight worker shims that mimic an audit/pi or
wl-sync style workload. The suite skips cleanly (``importorskip``) until the
semaphore module lands in SA-0MSAK2P3J0065POO, so this file can be committed
green in advance of the implementation.
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT_FOR_TESTS = REPO_ROOT / "skill"
if str(_SKILLS_ROOT_FOR_TESTS) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT_FOR_TESTS))
import errno
import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
SEMAPHORE_MODULE = "shared.process_semaphore"

pytest.importorskip(SEMAPHORE_MODULE)

from shared.process_semaphore import (
    DEFAULT_MAX_WORKERS,
    ENV_LOCK_DIR,
    ENV_MAX_WORKERS,
    Semaphore,
)


@pytest.fixture(autouse=True)
def _isolate_guard_namespace(tmp_path, monkeypatch):
    """Give every guard test a private semaphore namespace (AC3).

    A retried or repeated pytest invocation receives a fresh ``tmp_path``, so
    it can never inherit slot files left by an earlier run, and no guard test
    touches the host-wide namespace other suites use. Deliberately does *not*
    clear ``AUDIT_MAX_CONCURRENCY``: the worker harness itself must ignore an
    ambient value (AC2), so clearing it here would mask the regression.
    """
    monkeypatch.setenv(ENV_LOCK_DIR, str(tmp_path / "semaphores"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a worker environment with no inherited env ceiling.

    An ambient ``AUDIT_MAX_CONCURRENCY`` (exported by the shell, leaked by a
    sibling test, or inherited from the agent session) must never reach a
    guard worker: the worker template would let it override the explicit
    ``SEM_MAX`` and silently widen the pool (SA-0MXIBOD9P0001SWF). Tests that
    deliberately exercise the env-var path request it explicitly through
    ``_run_workers(..., env_ceiling=...)``, which re-adds it together with the
    ``SEM_USE_ENV_CEILING`` opt-in flag.
    """
    env = dict(os.environ)
    env.pop(ENV_MAX_WORKERS, None)
    if extra:
        env.update(extra)
    return env


WORKER_TEMPLATE = r"""
import json
import os
import sys
import time

sys.path.insert(0, os.environ["REPO_ROOT"])
sys.path.insert(0, os.environ["SKILLS_ROOT"])

from shared.process_semaphore import Semaphore  # noqa: E402

name = os.environ["SEM_NAME"]
max_workers = int(os.environ.get("SEM_MAX", "2"))
timeout = float(os.environ.get("SEM_TIMEOUT", "30"))
hold = float(os.environ.get("SEM_HOLD", "0.4"))
env_ceiling = os.environ.get("AUDIT_MAX_CONCURRENCY")
# The env ceiling only applies when the test asks for it explicitly, so an
# ambient/leaked AUDIT_MAX_CONCURRENCY can never override SEM_MAX.
use_env_ceiling = os.environ.get("SEM_USE_ENV_CEILING") == "1"

result = {"acquired": None, "released": None, "error": None,
          "lock_dir": None}
try:
    if use_env_ceiling and env_ceiling:
        sem = Semaphore(name)  # ceiling explicitly requested from env var
    else:
        sem = Semaphore(name, max_workers=max_workers, timeout=timeout)
    # Report the namespace the worker resolved so a test can assert isolation.
    result["lock_dir"] = str(sem._slot_dir.parent)
    with sem:
        result["acquired"] = time.time()  # recorded AFTER acquire succeeds
        print(json.dumps(result), file=sys.stderr, flush=True)  # acquisition signal
        time.sleep(hold)
        result["released"] = time.time()
except Exception as exc:  # noqa: BLE001
    result["error"] = f"{type(exc).__name__}: {exc}"

print(json.dumps(result))
sys.exit(0 if result["acquired"] is not None else 1)
"""


def _run_workers(
    n,
    sem_name,
    max_workers=2,
    hold=0.4,
    timeout=30,
    env_ceiling=None,
    lock_dir=None,
):
    """Launch *n* concurrent worker subprocesses sharing one semaphore.

    Each invocation runs in its own semaphore namespace (a fresh
    ``call-<uuid>`` subdirectory of the base lock dir) unless *lock_dir* is
    given, so two batches in the same wall-clock second — a retry, or two
    calls in one test — can never inherit each other's slot files
    (SA-0MXIBOD9P0001SWF AC3).

    Returns a list of parsed result dicts (acquired/released timestamps).
    """
    if lock_dir is None:
        base = Path(
            os.environ.get(ENV_LOCK_DIR) or tempfile.mkdtemp(prefix="guard-sem-")
        )
        lock_dir = base / f"call-{uuid.uuid4().hex[:12]}"
    lock_dir = Path(lock_dir)
    procs = []
    for _ in range(n):
        extra = {
            "REPO_ROOT": str(REPO_ROOT),
            "SKILLS_ROOT": str(REPO_ROOT / "skill"),
            "SEM_NAME": sem_name,
            "SEM_MAX": str(max_workers),
            "SEM_HOLD": str(hold),
            "SEM_TIMEOUT": str(timeout),
            ENV_LOCK_DIR: str(lock_dir),
        }
        if env_ceiling is not None:
            extra[ENV_MAX_WORKERS] = str(env_ceiling)
            extra["SEM_USE_ENV_CEILING"] = "1"
        env = _child_env(extra)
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
            results.append({"acquired": None, "released": None, "error": f"bad output: {out} {err}"})
    return results


def _max_concurrent(results):
    """Compute the maximum number of overlapping acquisitions."""
    intervals = [
        (r["acquired"], r["released"])
        for r in results
        if r.get("acquired") is not None and r.get("released") is not None
    ]
    intervals.sort()
    active = 0
    max_active = 0
    events = []
    for start, end in intervals:
        events.append((start, 1))
        events.append((end, -1))
    events.sort(key=lambda e: (e[0], -e[1]))
    for _ts, delta in events:
        active += delta
        max_active = max(max_active, active)
    return max_active


# ---------------------------------------------------------------------------
# AC1: active count never exceeds the configured maximum
# ---------------------------------------------------------------------------


@pytest.mark.smoke
def test_active_never_exceeds_max():
    """With max_workers=2, 8 concurrent workers never have >2 active."""
    name = f"guard-max-{int(time.time())}"
    results = _run_workers(8, name, max_workers=2, hold=0.3, timeout=30)
    acquired = [r for r in results if r.get("acquired") is not None]
    assert len(acquired) == 8, f"not all workers acquired: {results}"
    assert _max_concurrent(results) <= 2, f"max concurrency exceeded: {results}"


# ---------------------------------------------------------------------------
# AC2: waiting invocations proceed once a slot frees (no deadlock)
# ---------------------------------------------------------------------------


@pytest.mark.smoke
def test_waiters_proceed_after_slot_frees(monkeypatch):
    """Workers beyond the ceiling must all complete within a bounded wait.

    Ten consecutive batches run with an *ambient* ``AUDIT_MAX_CONCURRENCY``
    above 1 (the leak path): the explicit ``max_workers=1`` must still bound
    every batch (SA-0MXIBOD9P0001SWF AC1). Before the fix, the worker template
    let the inherited env ceiling win, so two workers overlapped.
    """
    monkeypatch.setenv("AUDIT_MAX_CONCURRENCY", "4")
    for attempt in range(10):
        name = f"guard-wait-{int(time.time())}-{attempt}"
        results = _run_workers(3, name, max_workers=1, hold=0.05, timeout=30)
        acquired = [r for r in results if r.get("acquired") is not None]
        assert len(acquired) == 3, f"starvation/deadlock: {results}"
        assert _max_concurrent(results) <= 1, (
            f"ambient env ceiling leaked into attempt {attempt}: {results}"
        )


# ---------------------------------------------------------------------------
# AC3: serialization (max 1 active) — wl-sync style workload
# ---------------------------------------------------------------------------


@pytest.mark.smoke
def test_serialize_max_one():
    """With max_workers=1, no two workers overlap — like concurrent wl sync."""
    name = f"guard-serialize-{int(time.time())}"
    results = _run_workers(3, name, max_workers=1, hold=0.25, timeout=30)
    assert _max_concurrent(results) == 1, f"not serialized: {results}"
    assert all(r.get("acquired") is not None for r in results)


def test_ambient_env_ceiling_cannot_override_explicit_max_workers(monkeypatch):
    """AC2: an inherited AUDIT_MAX_CONCURRENCY never widens the pool.

    The parent pytest process exports 4 (the leak path: a shell export, a
    sibling test, or the agent session). A batch that explicitly asks for
    ``max_workers=1`` must still serialize at one active worker.
    """
    monkeypatch.setenv("AUDIT_MAX_CONCURRENCY", "4")
    name = f"guard-ambient-{int(time.time())}"
    results = _run_workers(3, name, max_workers=1, hold=0.15, timeout=30)
    assert all(r.get("acquired") is not None for r in results), results
    assert _max_concurrent(results) <= 1, f"ambient env ceiling won: {results}"


def test_run_workers_invocations_use_isolated_namespaces(tmp_path, monkeypatch):
    """AC3: two batches in the same second never share a semaphore namespace.

    Both calls reuse one name built from ``int(time.time())`` (as every guard
    test does) and the first batch creates two slots. The second batch asks
    for a single worker: if it inherited the first batch's slot files it would
    discover the extra slot and overlap. Each ``_run_workers`` invocation must
    therefore own a fresh namespace under the test-scoped lock directory.
    """
    base = tmp_path / "locks"
    monkeypatch.setenv(ENV_LOCK_DIR, str(base))
    name = f"guard-retry-{int(time.time())}"
    first = _run_workers(2, name, max_workers=2, hold=0.15, timeout=30)
    second = _run_workers(3, name, max_workers=1, hold=0.15, timeout=30)

    first_dirs = {r.get("lock_dir") for r in first if r.get("lock_dir")}
    second_dirs = {r.get("lock_dir") for r in second if r.get("lock_dir")}
    assert len(first_dirs) == 1, first
    assert len(second_dirs) == 1, second
    assert first_dirs != second_dirs, "two invocations shared a semaphore namespace"
    assert all(str(d).startswith(str(base)) for d in first_dirs | second_dirs), (
        f"worker namespace escaped the test-scoped lock dir {base}: "
        f"{first_dirs | second_dirs}"
    )
    assert all(r.get("acquired") is not None for r in second), second
    assert _max_concurrent(second) == 1, (
        f"retried batch inherited slot files from the previous batch: {second}"
    )


# ---------------------------------------------------------------------------
# AC4: configurable ceiling via env var (AUDIT_MAX_CONCURRENCY)
# ---------------------------------------------------------------------------


def test_env_ceiling_takes_effect():
    """AUDIT_MAX_CONCURRENCY=1 must bound a 3-worker batch to 1 active."""
    name = f"guard-env-{int(time.time())}"
    results = _run_workers(3, name, hold=0.25, timeout=30, env_ceiling=1)
    assert _max_concurrent(results) <= 1, f"env ceiling ignored: {results}"
    assert all(r.get("acquired") is not None for r in results)


def test_env_ceiling_default_without_var(monkeypatch):
    """Without AUDIT_MAX_CONCURRENCY, Semaphore(name) uses the documented default."""
    monkeypatch.delenv(ENV_MAX_WORKERS, raising=False)
    sem = Semaphore(f"guard-default-{int(time.time())}")
    assert sem.max_workers == DEFAULT_MAX_WORKERS


# ---------------------------------------------------------------------------
# Timeout / fail-fast behaviour
# ---------------------------------------------------------------------------


def _launch_holder(sem_name, hold=3.0, max_workers=1):
    """Launch a background worker that holds one slot for *hold* seconds.

    Returns (proc, env) so the caller can acquire while the holder runs.
    Blocks until the holder reports acquisition (bounded by 15s).
    """
    env = _child_env(
        {
            "REPO_ROOT": str(REPO_ROOT),
            "SKILLS_ROOT": str(REPO_ROOT / "skill"),
            "SEM_NAME": sem_name,
            "SEM_MAX": str(max_workers),
            "SEM_HOLD": str(hold),
            "SEM_TIMEOUT": "30",
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", WORKER_TEMPLATE],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    # Poll the holder's stderr until it reports acquisition (JSON line).
    deadline = time.time() + 15.0
    while time.time() < deadline:
        line = proc.stderr.readline()
        if not line:
            break
        try:
            parsed = json.loads(line.strip())
            if parsed.get("acquired") is not None:
                return proc, env
        except json.JSONDecodeError:
            continue
    # Holder never acquired (or already finished); fail fast is not possible.
    proc.kill()
    proc.wait(timeout=10)
    raise RuntimeError("holder worker failed to acquire slot")


def test_timeout_raises_when_busy():
    """A bounded acquire must raise once the wait deadline is exceeded."""
    name = f"guard-timeout-{int(time.time())}"
    proc, _env = _launch_holder(name, hold=3.0)
    try:
        # Slot is busy; a 0.2s bounded acquire must time out.
        sem = Semaphore(name, max_workers=1, timeout=0.2)
        with pytest.raises(TimeoutError):
            sem.acquire()
        sem.release()  # idempotent no-op after failed acquire
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_fail_fast_option():
    """timeout=0 means fail fast (raise) when no slot is free."""
    name = f"guard-fast-{int(time.time())}"
    proc, _env = _launch_holder(name, hold=3.0)
    try:
        sem = Semaphore(name, max_workers=1, timeout=0)
        with pytest.raises(TimeoutError):
            sem.acquire()
        sem.release()
    finally:
        proc.kill()
        proc.wait(timeout=10)


# ---------------------------------------------------------------------------
# Cleanup: lock released on error and on process death (no stale locks)
# ---------------------------------------------------------------------------


def test_release_on_exception():
    """A worker that raises inside the context must still release the slot."""
    name = f"guard-exc-{int(time.time())}"
    script = (
        "import json, os, sys, time\n"
        "sys.path.insert(0, os.environ['REPO_ROOT'])\n"
        "from skill.shared.process_semaphore import Semaphore\n"
        "name = os.environ['SEM_NAME']\n"
        "try:\n"
        "    with Semaphore(name, max_workers=1, timeout=10):\n"
        "        print('acquired', flush=True)\n"
        "        raise RuntimeError('boom')\n"
        "except RuntimeError:\n"
        "    print('released', flush=True)\n"
    )
    env = _child_env({"REPO_ROOT": str(REPO_ROOT), "SEM_NAME": name})
    subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, check=True
    )
    # Slot must be free now: a fresh acquire succeeds immediately.
    sem = Semaphore(name, max_workers=1, timeout=5)
    with sem:
        pass


def test_lock_released_after_worker_killed():
    """Killing a holder (SIGKILL) must not leave a stale lock (flock auto-release)."""
    name = f"guard-kill-{int(time.time())}"
    env = _child_env(
        {
            "REPO_ROOT": str(REPO_ROOT),
            "SEM_NAME": name,
            "SEM_MAX": "1",
            "SEM_HOLD": "30",  # hold long enough to kill
            "SEM_TIMEOUT": "60",
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", WORKER_TEMPLATE],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    # Give the worker time to acquire the slot.
    time.sleep(0.8)
    proc.kill()
    proc.wait(timeout=10)
    # The slot must now be free: acquire succeeds without a long wait.
    t0 = time.monotonic()
    sem = Semaphore(name, max_workers=1, timeout=5)
    with sem:
        pass
    assert time.monotonic() - t0 < 3.0, "stale lock blocked acquisition"


# ---------------------------------------------------------------------------
# Arrival-ordered turnstile (SA-0MVSJX5HS002DJHI)
#
# Fairness is *ordering*, not capacity: with one slot, waiters must be served
# in arrival (ticket) order, so a waiter at queue position N is bounded by
# N x the hold time instead of being overtaken indefinitely by later
# arrivals. Each worker records the ticket it was granted and the instant it
# acquired, so the ordering is asserted from recorded sequence — never from
# sleep durations.
# ---------------------------------------------------------------------------

#: A worker that starts only when its start-file exists, then records the
#: ticket it was granted and the acquisition timestamp. Printing "arrived"
#: (just before calling acquire) lets the harness launch the next worker only
#: once its predecessor is ready, so launch order is controlled.
ORDERED_WORKER_TEMPLATE = r"""
import json
import os
import sys
import time

sys.path.insert(0, os.environ["REPO_ROOT"])
sys.path.insert(0, os.environ["SKILLS_ROOT"])

from shared.process_semaphore import Semaphore  # noqa: E402

name = os.environ["SEM_NAME"]
max_workers = int(os.environ.get("SEM_MAX", "1"))
timeout = float(os.environ.get("SEM_TIMEOUT", "30"))
hold = float(os.environ.get("SEM_HOLD", "0.15"))
start_file = os.environ["SEM_START_FILE"]

result = {"ticket": None, "acquired": None, "released": None, "error": None}
sem = Semaphore(name, max_workers=max_workers, timeout=timeout)
# Wait until the harness releases this worker to arrive.
deadline = time.time() + 30
while not os.path.exists(start_file):
    if time.time() > deadline:
        print(json.dumps({**result, "error": "start timeout"}))
        sys.exit(1)
    time.sleep(0.005)
print("arrived", file=sys.stderr, flush=True)
try:
    with sem:
        result["acquired"] = time.time()
        result["ticket"] = sem.last_ticket
        time.sleep(hold)
        result["released"] = time.time()
except Exception as exc:  # noqa: BLE001
    result["error"] = f"{type(exc).__name__}: {exc}"

print(json.dumps(result))
sys.exit(0 if result["acquired"] is not None else 1)
"""


def _run_ordered_workers(n, sem_name, tmp_path, max_workers=1, hold=0.15, timeout=30):
    """Launch *n* workers one at a time, in a controlled launch order.

    Worker *i* is released only once worker *i-1* has reported it is about to
    call ``acquire()``, so the arrivals are strictly ordered in practice. Each
    result carries the granted ticket and the acquisition timestamp.
    """
    procs = []
    results = []
    for i in range(n):
        start_file = tmp_path / f"start-{i}"
        start_file.write_text("go", encoding="utf-8")
        env = _child_env(
            {
                "REPO_ROOT": str(REPO_ROOT),
                "SKILLS_ROOT": str(REPO_ROOT / "skill"),
                "SEM_NAME": sem_name,
                "SEM_MAX": str(max_workers),
                "SEM_HOLD": str(hold),
                "SEM_TIMEOUT": str(timeout),
                "SEM_START_FILE": str(start_file),
            }
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", ORDERED_WORKER_TEMPLATE],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        procs.append(proc)
        # Wait until this worker has arrived (about to enter acquire) before
        # launching the next, so the launch order is deterministic.
        deadline = time.time() + 15.0
        while time.time() < deadline:
            line = proc.stderr.readline()
            if line.strip() == "arrived":
                break
        else:  # pragma: no cover - worker failed to start
            proc.kill()
            proc.wait(timeout=10)
            raise RuntimeError(f"ordered worker {i} never arrived")

    for proc in procs:
        out, err = proc.communicate(timeout=timeout + 30)
        try:
            results.append(json.loads(out.strip()))
        except json.JSONDecodeError:
            results.append({"error": f"bad output: {out} {err}"})
    return results


def test_slots_are_granted_in_arrival_order(tmp_path):
    """One slot, four ordered waiters: no later arrival overtakes an earlier."""
    name = f"guard-fifo-{int(time.time())}"
    results = _run_ordered_workers(4, name, tmp_path, max_workers=1, hold=0.15)

    assert all(r.get("error") is None for r in results), results
    assert all(r.get("acquired") is not None for r in results), results
    tickets = [r["ticket"] for r in results]
    assert all(t is not None for t in tickets), (
        f"every waiting acquire must report the ticket it was granted: {results}"
    )
    assert len(set(tickets)) == 4, f"tickets must be distinct arrivals: {tickets}"

    # The fairness contract: a lower ticket (earlier arrival) always acquires
    # before a higher ticket (later arrival). There is exactly one slot, so
    # there is no legitimate overlap.
    ordered = sorted(results, key=lambda r: r["ticket"])
    acquisitions = [r["acquired"] for r in ordered]
    assert acquisitions == sorted(acquisitions), (
        "a later arrival overtook an earlier one: "
        f"tickets={tickets} acquisitions={acquisitions}"
    )


def test_killed_queued_waiter_does_not_hold_its_turn(tmp_path):
    """SIGKILLing a queued waiter must not strand the next waiter.

    The killed waiter holds the lowest outstanding ticket while queued; its
    ``flock`` is released by the kernel, so the next waiter must reclaim the
    turn and acquire within a bounded time (no stale tickets, no PID
    bookkeeping).
    """
    name = f"guard-fifo-kill-{int(time.time())}"
    start = tmp_path / "start-kill"
    start.write_text("go", encoding="utf-8")
    env = _child_env(
        {
            "REPO_ROOT": str(REPO_ROOT),
            "SKILLS_ROOT": str(REPO_ROOT / "skill"),
            "SEM_NAME": name,
            "SEM_MAX": "1",
            "SEM_HOLD": "30",
            "SEM_TIMEOUT": "60",
            "SEM_START_FILE": str(start),
        }
    )
    # A holder takes (and keeps) the only slot.
    holder_env = _child_env(
        {
            "REPO_ROOT": str(REPO_ROOT),
            "SKILLS_ROOT": str(REPO_ROOT / "skill"),
            "SEM_NAME": name,
            "SEM_MAX": "1",
            "SEM_HOLD": "30",
            "SEM_TIMEOUT": "60",
        }
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", WORKER_TEMPLATE],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=holder_env,
    )
    try:
        # Wait until the holder reports acquisition.
        deadline = time.time() + 15.0
        while time.time() < deadline:
            line = holder.stderr.readline()
            if line.strip() and "acquired" in line:
                break
        # A second waiter queues behind the holder (lowest outstanding ticket).
        queued = subprocess.Popen(
            [sys.executable, "-c", ORDERED_WORKER_TEMPLATE],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        deadline = time.time() + 15.0
        while time.time() < deadline:
            line = queued.stderr.readline()
            if line.strip() == "arrived":
                break
        # Let it allocate its ticket and enter the wait, then kill it in place.
        time.sleep(0.3)
        queued.kill()
        queued.wait(timeout=10)

        # Free the slot: the next waiter must not be blocked by the dead turn.
        holder.kill()
        holder.wait(timeout=10)

        t0 = time.monotonic()
        sem = Semaphore(name, max_workers=1, timeout=10)
        with sem:
            pass
        elapsed = time.monotonic() - t0
        assert elapsed < 5.0, (
            "a killed queued waiter must not hold its turn; "
            f"next acquisition took {elapsed:.1f}s"
        )
    finally:
        for proc in (holder,):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


def _turnstile_has_locked_ticket(sem):
    """True when the turnstile directory holds a ticket locked by a live waiter.

    A locked (``flock``-held) ticket file is an outstanding arrival: its owner
    has allocated the ticket and is still queued. A reclaimable (unlocked)
    ticket file belongs to a waiter that acquired, timed out or died.
    """
    try:
        names = os.listdir(sem._turnstile_dir)
    except OSError:
        return False
    for entry in names:
        if not entry.isdigit():
            continue
        path = sem._turnstile_dir / entry
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return True  # locked: a live waiter holds this ticket
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
    return False


def test_fail_fast_acquires_free_slot_while_tickets_are_outstanding(tmp_path):
    """A fail-fast caller (timeout=0) must take a free slot immediately even
    when tickets are outstanding — the turnstile bypass must not gate it.

    Closes the audit gap (AC3): the free-slot fail-fast case was only asserted
    with no outstanding ticket, and the outstanding-ticket case only exercised
    the full-pool ``TimeoutError`` path, so “slot free while tickets
    outstanding” was never exercised. Here the only holder is killed so the
    slot is free at the exact moment a frozen (SIGSTOPed) waiter still holds
    the lowest ticket — without the bypass, a fail-fast caller behind that
    ticket would raise immediately instead of acquiring.
    """
    name = f"guard-ff-free-{int(time.time())}"

    # A holder takes (and keeps) the only slot.
    holder_env = _child_env(
        {
            "REPO_ROOT": str(REPO_ROOT),
            "SKILLS_ROOT": str(REPO_ROOT / "skill"),
            "SEM_NAME": name,
            "SEM_MAX": "1",
            "SEM_HOLD": "30",
            "SEM_TIMEOUT": "60",
        }
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", WORKER_TEMPLATE],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=holder_env,
    )
    queued = None
    try:
        # Wait until the holder reports acquisition.
        deadline = time.time() + 15.0
        while time.time() < deadline:
            line = holder.stderr.readline()
            if line.strip() and "acquired" in line:
                break
        else:  # pragma: no cover - holder failed to start
            holder.kill()
            holder.wait(timeout=10)
            raise RuntimeError("holder worker failed to acquire slot")

        # A second waiter queues behind the holder (lowest outstanding ticket).
        start = tmp_path / "start-ff-free"
        start.write_text("go", encoding="utf-8")
        queued_env = _child_env(
            {
                "REPO_ROOT": str(REPO_ROOT),
                "SKILLS_ROOT": str(REPO_ROOT / "skill"),
                "SEM_NAME": name,
                "SEM_MAX": "1",
                "SEM_HOLD": "30",
                "SEM_TIMEOUT": "60",
                "SEM_START_FILE": str(start),
            }
        )
        queued = subprocess.Popen(
            [sys.executable, "-c", ORDERED_WORKER_TEMPLATE],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=queued_env,
        )
        deadline = time.time() + 15.0
        while time.time() < deadline:
            line = queued.stderr.readline()
            if line.strip() == "arrived":
                break
        else:  # pragma: no cover - waiter failed to start
            queued.kill()
            queued.wait(timeout=10)
            raise RuntimeError("queued worker never arrived")

        # Wait until the waiter holds a locked ticket (it is genuinely
        # queued), then FREEZE it in place with SIGSTOP: it stays alive so its
        # kernel flock stays held (an outstanding ticket), but it can never
        # retry the pool — the upcoming free slot is uncontested and the test
        # is deterministic (no sleep-duration ordering).
        probe = Semaphore(name, max_workers=1, timeout=5)
        deadline = time.monotonic() + 5.0
        while (
            not _turnstile_has_locked_ticket(probe)
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        assert _turnstile_has_locked_ticket(probe), (
            "queued worker never held a ticket"
        )
        os.kill(queued.pid, signal.SIGSTOP)
        assert _turnstile_has_locked_ticket(probe), (
            "ticket not held after freeze — SIGSTOP released the flock"
        )

        # Free the slot while the frozen waiter's ticket stays outstanding.
        holder.kill()
        holder.wait(timeout=10)

        # The fail-fast caller must bypass the turnstile and take the slot now
        # (audit_runner's timeout=0 semantics: no turnstile deadlock).
        fast = Semaphore(name, max_workers=1, timeout=0)
        t0 = time.monotonic()
        assert fast.acquire() is True
        elapsed = time.monotonic() - t0
        fast.release()

        assert elapsed < 1.0, (
            "fail-fast caller queued behind an outstanding ticket; "
            f"took {elapsed:.2f}s"
        )
        assert fast.last_ticket is None, (
            "fail-fast callers must be exempt from the turnstile"
        )
    finally:
        for proc in (holder, queued):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)


# ---------------------------------------------------------------------------
# Dynamic slot discovery across processes (SA-0MVWKZ4QD006L2E0)
#
# A waiter whose own ceiling is 2 must still use a free higher-index slot that
# another process created. Before the fix, ``_try_acquire_slot`` probed only
# ``range(max_workers)``, so a two-slot waiter never opened slot files 2..7 and
# could wait out its whole bound while capacity sat idle (the 105-minute stall).
# The discovery assertion runs against the dynamic-discovery implementation;
# the strict ``xfail`` marker that pinned it test-first has been removed by the
# implementation child. The own-ceiling assertion stays active too.
# ---------------------------------------------------------------------------

#: A worker that acquires a slot and reports which slot index it holds by
#: matching the inode of its held file descriptor against the slot files. It
#: also snapshots the namespace before/after so "no extra slots created" can
#: be asserted cross-process.
DISCOVERY_WORKER_TEMPLATE = r"""
import json
import os
import sys
import time

sys.path.insert(0, os.environ["REPO_ROOT"])
sys.path.insert(0, os.environ["SKILLS_ROOT"])

from shared.process_semaphore import Semaphore  # noqa: E402

name = os.environ["SEM_NAME"]
max_workers = int(os.environ.get("SEM_MAX", "2"))
timeout = float(os.environ.get("SEM_TIMEOUT", "10"))
slot_dir = os.environ["SEM_SLOT_DIR"]


def _slot_names():
    try:
        return sorted(int(n) for n in os.listdir(slot_dir) if n.isdigit())
    except OSError:
        return []


before = _slot_names()
result = {"acquired": None, "slot": None, "error": None,
          "before": before, "after": None}
try:
    sem = Semaphore(name, max_workers=max_workers, timeout=timeout)
    with sem:
        result["acquired"] = time.time()
        held_fd = sem._held_fd
        st = os.fstat(held_fd)
        for n in _slot_names():
            path = os.path.join(slot_dir, str(n))
            try:
                ps = os.stat(path)
            except OSError:
                continue
            if (ps.st_dev, ps.st_ino) == (st.st_dev, st.st_ino):
                result["slot"] = n
                break
        result["after"] = _slot_names()
except Exception as exc:  # noqa: BLE001
    result["error"] = f"{type(exc).__name__}: {exc}"
    result["after"] = _slot_names()

print(json.dumps(result))
sys.exit(0 if result["acquired"] is not None else 1)
"""


def _hold_named_slots(sem_name, ceiling, count):
    """Create slots ``0..ceiling-1`` and acquire *count* of them in-process."""
    holders = []
    for _ in range(count):
        sem = Semaphore(sem_name, max_workers=ceiling, timeout=5)
        sem.acquire()
        holders.append(sem)
    return holders


def test_low_ceiling_waiter_uses_higher_index_slot_created_by_another_process(
    tmp_path, monkeypatch
):
    """AC1: a max_workers=2 subprocess acquires higher-index slot 3.

    The parent process creates slots 0..3 (ceiling 4), holds 0, 1 and 2, and
    leaves slot 3 free. A subprocess waiter whose own ceiling is 2 must
    discover and acquire slot 3 well inside its timeout — the snapshot-ceiling
    probe would only ever see slots 0 and 1.
    """
    monkeypatch.setenv(ENV_LOCK_DIR, str(tmp_path / "locks"))
    name = f"guard-discovery-{int(time.time())}"
    holders = _hold_named_slots(name, ceiling=4, count=3)  # holds 0, 1, 2
    slot_dir = str(tmp_path / "locks" / name)
    try:
        env = _child_env(
            {
                "REPO_ROOT": str(REPO_ROOT),
                "SKILLS_ROOT": str(REPO_ROOT / "skill"),
                "SEM_NAME": name,
                "SEM_MAX": "2",
                "SEM_TIMEOUT": "8",
                "SEM_SLOT_DIR": slot_dir,
            }
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", DISCOVERY_WORKER_TEMPLATE],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        out, err = proc.communicate(timeout=40)
        try:
            result = json.loads(out.strip())
        except json.JSONDecodeError:
            result = {"error": f"bad output: {out!r} {err!r}"}
        assert result.get("acquired") is not None, result
        assert result.get("slot") == 3, (
            f"waiter must acquire the free higher-index slot 3: {result}"
        )
    finally:
        for holder in holders:
            holder.release()


def test_low_ceiling_waiter_creates_no_slots_above_its_ceiling(
    tmp_path, monkeypatch
):
    """AC2: the subprocess waiter creates no slot files of its own.

    Slots 0..3 already exist (created by the parent's higher ceiling), so a
    max_workers=2 waiter must leave the namespace unchanged: it may use higher
    slots another process created, but it must never create more than its own
    ``0..max_workers-1`` floor.
    """
    monkeypatch.setenv(ENV_LOCK_DIR, str(tmp_path / "locks"))
    name = f"guard-discovery-own-{int(time.time())}"
    holders = _hold_named_slots(name, ceiling=4, count=3)  # holds 0, 1, 2
    slot_dir = str(tmp_path / "locks" / name)
    try:
        env = _child_env(
            {
                "REPO_ROOT": str(REPO_ROOT),
                "SKILLS_ROOT": str(REPO_ROOT / "skill"),
                "SEM_NAME": name,
                "SEM_MAX": "2",
                "SEM_TIMEOUT": "8",
                "SEM_SLOT_DIR": slot_dir,
            }
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", DISCOVERY_WORKER_TEMPLATE],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        out, _err = proc.communicate(timeout=40)
        try:
            result = json.loads(out.strip())
        except json.JSONDecodeError:
            result = {"error": f"bad output: {out!r}"}
        # The namespace must gain no new slot files: the waiter created nothing.
        assert result.get("after") == result["before"], (
            "waiter created slot files beyond its own ceiling: "
            f"before={result['before']} after={result['after']}"
        )
        assert result["after"] == [0, 1, 2, 3], result
    finally:
        for holder in holders:
            holder.release()


