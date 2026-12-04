"""Per-child lock contract for ``implement.py finish`` (SA-0MX4SK4K50025E2Q).

Two ``finish`` runs for **one** work item must never overlap. Today
``phase_finish`` takes the *main-checkout* lock (Step 3c) but never the
*per-child* lock that ``start`` (``_phase_start_locked`` → ``_new_child_lock``)
and ``drive`` already take. Everything dangerous — the pre-lock dev-push
full-suite verdict (Step 3b, ``resolve_prelock_full_suite_verdict``) and the
commit itself — therefore happens *before* or *outside* any per-item
serialisation: a duplicate finish can commit/push while the first is still
resolving its verdict, and the live-repo guard then records a moved ref and
fails the running finish closed as ``reason: infrastructure`` (incident
2026-11-20, ``RISE-0MWJHQYEI008ERIB``).

This module is the **red-first behavioural contract** for the sibling
implementation item ``SA-0MX4SK5L9009YWBS`` (*finish acquires the per-child
lock*). It exercises the real ``shared.work_item_lock.WorkItemLock`` (real
``flock`` on a throwaway lock store) and drives ``phase_finish`` through the
established boundary-mocked finish harness, so the only thing under test is the
lock integration and the report contract it promises.

AC mapping
----------
- AC1 ``test_two_finishes_for_one_item_never_overlap`` — two concurrent
  finishes on one work item: exactly one reaches commit/push, the other is
  refused; plus
  ``test_refused_finish_names_the_holder_and_the_lock_path`` for the refusal
  payload, and
  ``test_a_real_finish_subprocess_is_refused_while_the_lock_is_held`` for the
  genuine process boundary.
- AC2 ``test_losing_finish_never_starts_the_prelock_full_suite`` — the refusal
  fires before the expensive, race-prone Step 3b verdict (no
  ``run_tests``/``resolve_prelock_full_suite_verdict`` call attributable to
  the loser, and no ``steps.full_suite_prelock`` entry).
- AC3 ``test_driven_finish_with_the_propagated_token_reenters`` — a finish
  carrying the holder's ``IMPLEMENT_CHILD_LOCK_TOKEN`` re-enters by ownership
  token and is never refused (``reentrant: true``).
- AC4 ``test_dead_pid_lock_is_reclaimed_and_recorded`` — a lock whose recorded
  pid is dead is reclaimed (kernel releases ``flock`` on process death) and the
  reclamation is surfaced in ``steps.child_lock.reclaimed``.
- AC5 ``test_lock_is_released_on_every_exit_path`` — parametrised over
  success, refusal and an unexpected exception: the lock is free afterwards,
  so a later finish is never wedged, and a losing handle never drops the real
  holder's lock.
- AC6 (restored green): the regression module passes and the existing
  ``test_finish_main_checkout_lock.py``, ``test_drive_child_lock.py`` and
  ``test_phase_start_child_lock.py`` suites stay green.

Report contract pinned for ``SA-0MX4SK5L9009YWBS``
--------------------------------------------------
- Success adds ``report["steps"]["child_lock"]`` with ``acquired`` (True),
  ``holder`` (owner metadata), ``reentrant`` (bool), ``reclaimed``
  (metadata or None), ``path`` and ``waited_seconds``.
- A refusal reports ``success: False``, ``action: "skipped-held"``,
  ``held_by`` (``agent``/``pid``/``session_id``/``started_at``),
  ``lock_path``, ``steps.child_lock.acquired: False`` and a ``message`` naming
  the ``agent@pid`` holder, the lock path and the remedy. It commits, pushes
  and comments nothing.
- ``steps.child_lock.reclaimed`` names the dead holder (``agent``, ``pid``,
  ``session_id``, ``started_at``) and never copies the ownership ``token``
  (the same rule as the ``start`` reclamation report,
  ``RECLAIM_REPORTED_KEYS``).

Test-first convention (now live)
-------------------------------
This module began as a red-first contract (strict ``xfail``) for
``SA-0MX4SK5L9009YWBS``. The implementation landed, so the markers were removed
and the red-first pin retired: every test here is now the live expectation.
A regression in the per-child finish lock turns the suite red.

Harness notes
-------------
- The lock store is isolated through the autouse conftest fixture
  (``IMPLEMENT_CHILD_LOCK_DIR``); a real ``flock`` in the developer's
  ``.worklog/locks`` would race the host.
- Two in-process finishes contend on the **same** lock file: ``flock`` locks
  belong to the open file description, so two independent ``os.open`` calls in
  one process do conflict (the same mechanism
  ``test_phase_start_child_lock.py`` relies on).
- Every wall-clock budget is load-scaled through ``IMPLEMENT_TEST_LOAD_SCALE``
  (the ``test_finish_main_checkout_lock.py`` precedent), and the overlap is
  ordered by an event, never by a sleep.
- The refusal reuses the ``start`` contract (``_skipped_held_report``): the
  *report* carries ``lock_path`` while the *message* names the holder and the
  remedy. The tests assert exactly that split.

Known cross-module interaction (owned by ``SA-0MX4SK5L9009YWBS``)
---------------------------------------------------------------
``test_finish_main_checkout_lock.py::test_concurrent_finishes_overlap_their_full_suite_runs``
runs two finishes for the **same** ``WL-TEST`` item and requires both to
succeed. Once the per-child lock lands, that is the very overlap this module
forbids, so the sibling implementation item must give each thread a distinct
item id (or an explicit ownership token) to keep testing the *different items*
overlap of the full-suite verdict. Recorded here so a red from that test is
never misread as a defect in this module.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))

from shared.git_sandbox import fixture_git_env
from shared.work_item_lock import (
    ENV_LOCK_TOKEN,
    WorkItemLock,
    lock_file_path,
)

from skill.implement.scripts import implement

IMPLEMENT_PY = REPO_ROOT / "skill" / "implement" / "scripts" / "implement.py"

#: Synthetic work-item id. The module is in-process (the conftest fixture
#: isolates the lock store) and the subprocess fixture uses a prefix that does
#: not match this repository's own store — never a real item.
ITEM_ID = "QZ-FINISHLOCK"

# ---------------------------------------------------------------------------
# Load-scaled budgets (never a sleep-as-assertion, test-writing-guidelines §11)
# ---------------------------------------------------------------------------

ENV_TEST_LOAD_SCALE = "IMPLEMENT_TEST_LOAD_SCALE"
DEFAULT_TEST_LOAD_SCALE = 1.0

#: How long the winner may take to reach (or leave) the gated step.
GATE_TIMEOUT_SECONDS = 120.0
#: Upper bound on a concurrent finish thread's lifetime.
JOIN_TIMEOUT_SECONDS = 300.0
#: Upper bound on a real ``finish`` subprocess.
SUBPROCESS_TIMEOUT_SECONDS = 300.0


def _test_load_scale() -> float:
    raw = (os.environ.get(ENV_TEST_LOAD_SCALE) or "").strip()
    if not raw:
        return DEFAULT_TEST_LOAD_SCALE
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TEST_LOAD_SCALE
    return value if value > 0 else DEFAULT_TEST_LOAD_SCALE


def _scaled(seconds: float) -> float:
    return seconds * _test_load_scale()


# ---------------------------------------------------------------------------
# Hermetic state
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _hermetic_child_lock_state(monkeypatch):
    """Clear ambient holder-chain state so contention is observable.

    A driven child session exports ``IMPLEMENT_CHILD_LOCK_TOKEN``; inheriting
    it would make every acquire look self-owned and hide the refusal. The
    re-entrancy test sets the token itself (monkeypatch is LIFO).
    """
    monkeypatch.delenv(ENV_LOCK_TOKEN, raising=False)
    monkeypatch.delenv("IMPLEMENT_DRIVE_ACTIVE", raising=False)
    monkeypatch.delenv("IMPLEMENT_KEEP_WORKTREE", raising=False)
    monkeypatch.setattr(implement, "_child_lock_global", None)
    monkeypatch.setattr(implement, "_finish_progress_global", {})
    yield
    lock = implement._child_lock_global
    if lock is not None:
        lock.release()
    implement._child_lock_global = None


def _make_lock(store: Path, *, agent: str = "holder", session: str = "sess-holder"):
    """A real per-child lock bound to the throwaway store."""
    return WorkItemLock(ITEM_ID, agent=agent, session_id=session, worklog_dir=store)


def _acquired(store: Path, *, agent: str = "holder", session: str = "sess-holder"):
    """Acquire a real child lock for :data:`ITEM_ID` (caller must release)."""
    lock = _make_lock(store, agent=agent, session=session)
    result = lock.acquire()
    assert result.acquired is True, result
    return lock, result


def _reaped_pid() -> int:
    """Return the pid of an already-exited (and reaped) process."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=_scaled(60))
    return proc.pid


def _write_stale_lock(store: Path, *, agent: str = "crashed-finisher") -> dict:
    """Write a lock file recording a dead holder (a crashed finish run)."""
    metadata = {
        "agent": agent,
        "pid": _reaped_pid(),
        "session_id": "sess-dead",
        "started_at": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(),
        "token": "dead-holder-token",
    }
    path = lock_file_path(ITEM_ID, store)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(metadata), encoding="utf-8")
    return metadata


# ---------------------------------------------------------------------------
# Boundary-mocked finish harness (adapted from test_finish_main_checkout_lock)
# ---------------------------------------------------------------------------

_FAKE_COMMIT = "1" * 40


def _fake_run_cmd(cmd: list[str], *args, **kwargs) -> subprocess.CompletedProcess:
    stdout = f"{_FAKE_COMMIT}\n" if len(cmd) > 1 and cmd[1] == "rev-parse" else ""
    if len(cmd) > 1 and cmd[1] == "merge-base":
        # The commit is not on origin/dev yet: the already-landed check must
        # proceed to the push instead of short-circuiting it.
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="")
    return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")


def _build_result() -> dict:
    return {
        "success": True,
        "stdout": "no build",
        "stderr": "",
        "exit_code": 0,
        "skipped": True,
    }


def _tests_result(scope: str = "changed") -> dict:
    return {
        "success": True,
        "failures": [],
        "skipped": False,
        "tooling": "suite",
        "scope": scope,
        "notices": [],
    }


def _cleanup_result() -> dict:
    return {"method": "wl_cleanup_worktree", "terminated": 0, "warning": ""}


class _RecordingLock:
    """Delegate a real ``WorkItemLock`` and record its acquire/release."""

    def __init__(self, inner: WorkItemLock, calls: list[tuple[str, ...]]) -> None:
        self._inner = inner
        self._calls = calls

    @property
    def token(self) -> str:
        return self._inner.token

    @property
    def work_item_id(self) -> str:
        # The signal handler reads this to tell a start interruption from a
        # finish one; a faithful proxy keeps the wrapper transparent.
        return self._inner.work_item_id

    def acquire(self):
        calls = self._calls
        result = self._inner.acquire()
        calls.append(
            (
                "lock-acquire",
                threading.current_thread().name,
                "acquired" if result.acquired else "held",
                "reentrant" if result.reentrant else "fresh",
            )
        )
        return result

    def release(self) -> None:
        self._calls.append(("lock-release", threading.current_thread().name))
        self._inner.release()


@contextlib.contextmanager
def _finish_harness(
    tmp_path: Path,
    *,
    calls: list[tuple[str, ...]] | None = None,
    gate_hook=None,
    commit_side_effect: BaseException | None = None,
    quiet_unexpected_log: bool = False,
):
    """Patch every external boundary of ``phase_finish`` (no real git/push).

    ``calls`` records the observable order of the lock, the gate suite, the
    pre-lock verdict, commit and push. ``gate_hook`` runs inside the
    would-be-commit gate (``run_gate_suite``) — i.e. after the per-child lock
    must already be held and before the pre-lock verdict — so a two-holder
    overlap is ordered by an event, never by a sleep.

    Yields:
        ``{"update_status", "comment", "commit", "push"}`` mocks.
    """
    calls = calls if calls is not None else []
    worktree = str(tmp_path / "wt")
    Path(worktree).mkdir(parents=True, exist_ok=True)
    repo_root = str(tmp_path / "main")
    state = implement.ImplementState(
        work_item_id=ITEM_ID,
        worktree_path=worktree,
        repo_root=repo_root,
        parent_branch="dev",
    )
    update_status = MagicMock()
    comment_mock = MagicMock(return_value=True)
    commit_mock = MagicMock(return_value=True)
    if commit_side_effect is not None:
        commit_mock.side_effect = commit_side_effect
    push_mock = MagicMock(return_value=True)

    real_factory = implement._new_child_lock

    def _recording_factory(work_item_id: str) -> _RecordingLock:
        return _RecordingLock(real_factory(work_item_id), calls)

    def _run_gate_suite(cwd: str, scope: str = "changed", base_ref=None):
        calls.append(("gate-suite", threading.current_thread().name))
        if gate_hook is not None:
            gate_hook()
        return (
            _tests_result(scope),
            {
                "tree": "abc1234",
                "scope": scope,
                "cached": False,
                "index_unchanged": True,
            },
        )

    def _run_tests(cwd: str, scope: str = "changed", base_ref=None, fingerprint=None):
        calls.append(("run-tests", threading.current_thread().name, scope))
        return _tests_result(scope)

    real_prelock = implement.resolve_prelock_full_suite_verdict

    def _resolve_prelock(*args, **kwargs):
        calls.append(("prelock", threading.current_thread().name))
        return real_prelock(*args, **kwargs)

    def _commit(*args, **kwargs):
        calls.append(("commit", threading.current_thread().name))
        return commit_mock(*args, **kwargs)

    def _push(*args, **kwargs):
        calls.append(("push", threading.current_thread().name))
        return push_mock(*args, **kwargs)

    with contextlib.ExitStack() as stack:
        if quiet_unexpected_log:
            # A test that deliberately provokes the unexpected-exception branch
            # must not emit ``LOG.exception``: the test-skill runner classifies
            # an ``ERROR`` log record as a suite failure even when the test
            # provokes the branch deliberately.
            stack.enter_context(patch.object(implement.LOG, "exception"))
        stack.enter_context(
            patch.object(implement, "_discover_worktree", return_value=worktree)
        )
        stack.enter_context(patch.object(implement, "read_state", return_value=state))
        stack.enter_context(
            patch.object(implement, "_worktree_placement_violation", return_value=None)
        )
        stack.enter_context(
            patch.object(implement, "run_build", return_value=_build_result())
        )
        stack.enter_context(patch.object(implement, "run_gate_suite", _run_gate_suite))
        stack.enter_context(
            patch.object(
                implement,
                "stage_tested_tree",
                return_value={"success": True, "tree": "abc1234", "expected": "abc1234"},
            )
        )
        stack.enter_context(patch.object(implement, "run_tests", _run_tests))
        stack.enter_context(
            patch.object(
                implement,
                "resolve_prelock_full_suite_verdict",
                side_effect=_resolve_prelock,
            )
        )
        stack.enter_context(patch.object(implement, "_new_child_lock", _recording_factory))
        stack.enter_context(patch.object(implement, "git_commit", _commit))
        stack.enter_context(
            patch.object(implement, "git_get_commit_hash", return_value="abc1234")
        )
        stack.enter_context(patch.object(implement, "git_push_to_dev", _push))
        stack.enter_context(
            patch.object(
                implement,
                "_assert_commit_on_origin_dev",
                return_value={
                    "verified": True,
                    "resolved_commit": _FAKE_COMMIT,
                    "target": "refs/remotes/origin/dev",
                    "target_tip": _FAKE_COMMIT,
                },
            )
        )
        stack.enter_context(patch.object(implement, "_assert_push_subject"))
        stack.enter_context(patch.object(implement, "run_cmd", side_effect=_fake_run_cmd))
        stack.enter_context(
            patch.object(implement, "_record_finish_own_churn", return_value=[])
        )
        stack.enter_context(
            patch.object(
                implement, "cleanup_worktree_processes", return_value=_cleanup_result()
            )
        )
        stack.enter_context(patch.object(implement, "remove_state"))
        stack.enter_context(patch.object(implement, "_remove_worktree", return_value=True))
        stack.enter_context(
            patch.object(
                implement,
                "_sync_parent_branch",
                return_value={"method": "skipped", "success": True},
            )
        )
        stack.enter_context(patch.object(implement, "wl_add_comment", comment_mock))
        stack.enter_context(patch.object(implement, "_surface_postfix_prose"))
        stack.enter_context(
            patch.object(
                implement,
                "_snapshot_main_checkout",
                return_value={"taken_at": "T", "status": {}},
            )
        )
        stack.enter_context(
            patch.object(implement.StatusLifecycle, "update_status", update_status)
        )
        stack.enter_context(
            patch.object(
                implement.StatusLifecycle,
                "show",
                MagicMock(return_value={"workItem": {"status": "completed", "stage": "in_review"}}),
            )
        )
        yield {
            "update_status": update_status,
            "comment": comment_mock,
            "commit": commit_mock,
            "push": push_mock,
        }


def _finish() -> dict:
    """Run one boundary-mocked finish for :data:`ITEM_ID`."""
    return implement.phase_finish(ITEM_ID, json_output=False, no_refactor=True)


@dataclass(frozen=True)
class Overlap:
    """Observations of one deterministic two-finish overlap."""

    winner: dict
    loser: dict
    calls: list[tuple[str, ...]]
    lock_path: Path
    winner_thread: str
    loser_thread: str


WINNER_THREAD = "finish-child-lock-winner"


def _overlap_two_finishes(tmp_path: Path, store: Path) -> Overlap:
    """Run two finishes for one work item with a deterministic overlap.

    The winner is held **inside** the would-be-commit gate, i.e. after it must
    already hold the per-child lock and before the pre-lock full-suite verdict.
    The loser then runs for real while the winner is provably alive, so the
    overlap is fixed by construction.
    """
    winner_inside = threading.Event()
    release_winner = threading.Event()
    calls: list[tuple[str, ...]] = []
    reports: dict[str, dict] = {}

    def gate_hook() -> None:
        if threading.current_thread().name != WINNER_THREAD:
            return
        winner_inside.set()
        if not release_winner.wait(timeout=_scaled(GATE_TIMEOUT_SECONDS)):
            raise AssertionError("the winner's gate was never released")

    def _winner() -> None:
        try:
            with _finish_harness(tmp_path, calls=calls, gate_hook=gate_hook):
                reports["winner"] = _finish()
        except BaseException as exc:  # noqa: BLE001 - surfaced by the test
            reports["winner"] = {
                "success": False,
                "message": f"winner raised {type(exc).__name__}: {exc}",
            }

    lock_path = lock_file_path(ITEM_ID, store)
    winner = threading.Thread(target=_winner, name=WINNER_THREAD, daemon=True)
    winner.start()
    try:
        assert winner_inside.wait(timeout=_scaled(GATE_TIMEOUT_SECONDS)), (
            "the winner never reached the gated step, so the two finishes never "
            "overlapped"
        )
        # The winner's ownership is observable before the loser runs.
        assert lock_path.is_file(), (
            f"no per-child lock file at {lock_path} while the winner is inside "
            "its critical section"
        )
        loser_thread = threading.current_thread().name
        with _finish_harness(tmp_path, calls=calls):
            reports["loser"] = _finish()
    finally:
        release_winner.set()
        winner.join(timeout=_scaled(JOIN_TIMEOUT_SECONDS))
        assert not winner.is_alive(), "the concurrent finish never completed"

    return Overlap(
        winner=reports["winner"],
        loser=reports["loser"],
        calls=calls,
        lock_path=lock_path,
        winner_thread=WINNER_THREAD,
        loser_thread=loser_thread,
    )


# ---------------------------------------------------------------------------
# AC1 - mutual exclusion + refusal payload
# ---------------------------------------------------------------------------


def test_two_finishes_for_one_item_never_overlap(tmp_path, isolated_implement_child_lock_store):
    """Exactly one of two overlapping finishes reaches commit/push."""
    overlap = _overlap_two_finishes(tmp_path, isolated_implement_child_lock_store)

    winner = overlap.winner
    loser = overlap.loser

    assert winner["success"] is True, winner.get("message")
    assert loser["success"] is False, "the held finish must not report success"
    assert loser.get("action") == implement.ACTION_SKIPPED_HELD, loser.get(
        "action"
    )

    # Exactly one commit and one push happened, both the winner's.
    commits = [call for call in overlap.calls if call[0] == "commit"]
    pushes = [call for call in overlap.calls if call[0] == "push"]
    assert commits == [("commit", overlap.winner_thread)], commits
    assert pushes == [("push", overlap.winner_thread)], pushes

    # The winner entered its critical section and recorded ownership.
    lock_step = overlap.winner["steps"]["child_lock"]
    assert lock_step["acquired"] is True
    assert lock_step["path"] == str(overlap.lock_path)


def test_refused_finish_names_the_holder_and_the_lock_path(
    tmp_path, isolated_implement_child_lock_store
):
    """A finish for a held item refuses, naming agent@pid, session and path."""
    store = isolated_implement_child_lock_store
    holder, _held = _acquired(store, agent="other-finisher", session="sess-holder")
    try:
        with _finish_harness(tmp_path) as mocks:
            report = _finish()
    finally:
        holder.release()

    assert report["success"] is False
    assert report.get("action") == implement.ACTION_SKIPPED_HELD

    held_by = report.get("held_by") or {}
    for key in ("agent", "pid", "session_id", "started_at"):
        assert key in held_by, f"held_by is missing {key!r}: {held_by!r}"
    assert held_by["agent"] == "other-finisher"
    assert held_by["pid"] == os.getpid()
    assert held_by["session_id"] == "sess-holder"

    lock_path = lock_file_path(ITEM_ID, store)
    assert report.get("lock_path") == str(lock_path)
    lock_step = report["steps"]["child_lock"]
    assert lock_step["acquired"] is False
    assert lock_step["holder"] == held_by

    message = report.get("message") or ""
    assert "other-finisher" in message and str(os.getpid()) in message, message
    assert any(word in message.lower() for word in ("re-run", "rerun", "once the holder")), (
        f"the refusal must carry an actionable remedy: {message}"
    )

    # A refused finish mutates nothing: no comment, no commit, no push.
    assert mocks["comment"].call_args_list == []
    assert mocks["commit"].call_args_list == []
    assert mocks["push"].call_args_list == []


# ---------------------------------------------------------------------------
# AC2 - the refusal fires before the pre-lock full-suite verdict
# ---------------------------------------------------------------------------


def test_losing_finish_never_starts_the_prelock_full_suite(
    tmp_path, isolated_implement_child_lock_store
):
    """The loser neither runs ``run_tests`` nor records ``full_suite_prelock``."""
    overlap = _overlap_two_finishes(tmp_path, isolated_implement_child_lock_store)

    loser_calls = [call for call in overlap.calls if call[1] == overlap.loser_thread]
    assert not [call for call in loser_calls if call[0] == "run-tests"], (
        "the refused finish started a suite run: " f"{loser_calls}"
    )
    assert not [call for call in loser_calls if call[0] == "prelock"], (
        "the refused finish reached the pre-lock full-suite verdict: "
        f"{loser_calls}"
    )
    assert "full_suite_prelock" not in overlap.loser["steps"], (
        "the loser must not carry a pre-lock verdict entry: "
        f"{overlap.loser['steps'].keys()}"
    )
    assert "child_lock" in overlap.loser["steps"]


# ---------------------------------------------------------------------------
# AC3 - driven session re-entrancy by propagated token
# ---------------------------------------------------------------------------


def test_driven_finish_with_the_propagated_token_reenters(
    tmp_path, isolated_implement_child_lock_store, monkeypatch
):
    """A finish inheriting the holder's token is never refused."""
    store = isolated_implement_child_lock_store
    holder, held = _acquired(store, agent="drive", session="sess-drive")
    try:
        monkeypatch.setenv(ENV_LOCK_TOKEN, held.token)
        with _finish_harness(tmp_path) as mocks:
            report = _finish()

        assert report["success"] is True, report.get("message")
        lock_step = report["steps"]["child_lock"]
        assert lock_step["acquired"] is True
        assert lock_step["reentrant"] is True, lock_step
        assert mocks["commit"].called and mocks["push"].called

        # The outer holder still owns the lock: its metadata is untouched and
        # an independent acquirer is still refused.
        metadata = json.loads(lock_file_path(ITEM_ID, store).read_text(encoding="utf-8"))
        assert metadata == held.owner
        monkeypatch.setenv(ENV_LOCK_TOKEN, "a-different-token")
        probe = _make_lock(store, agent="intruder", session="sess-intruder")
        result = probe.acquire()
        try:
            assert result.acquired is False
        finally:
            probe.release()
    finally:
        holder.release()


# ---------------------------------------------------------------------------
# AC4 - dead-pid reclamation is surfaced in the report
# ---------------------------------------------------------------------------


def test_dead_pid_lock_is_reclaimed_and_recorded(
    tmp_path, isolated_implement_child_lock_store
):
    """A stale dead holder is reclaimed and the reclamation is in the report."""
    store = isolated_implement_child_lock_store
    stale = _write_stale_lock(store, agent="crashed-finisher")

    with _finish_harness(tmp_path) as mocks:
        report = _finish()

    assert report["success"] is True, report.get("message")
    lock_step = report["steps"]["child_lock"]
    assert lock_step["acquired"] is True
    reclaimed = lock_step["reclaimed"]
    assert reclaimed, "the reclamation must be recorded, never only logged"
    for key in ("agent", "pid", "session_id", "started_at"):
        assert reclaimed.get(key) == stale[key], (key, reclaimed)
    assert "token" not in reclaimed, "an ownership token must never reach a report"

    # The finish proceeded normally and the dead holder's metadata was replaced.
    assert mocks["commit"].called and mocks["push"].called
    recorded = json.loads(lock_file_path(ITEM_ID, store).read_text(encoding="utf-8"))
    assert recorded["agent"] != "crashed-finisher"


# ---------------------------------------------------------------------------
# AC5 - release on every exit path
# ---------------------------------------------------------------------------


def _assert_lock_is_free(store: Path) -> None:
    """An independent acquirer takes the lock (no lingering holder)."""
    probe = _make_lock(store, agent="after-exit", session="sess-after")
    result = probe.acquire()
    try:
        assert result.acquired is True, (
            "the per-child lock was not released on this exit path: "
            f"{result.held_by!r}"
        )
    finally:
        probe.release()


def test_lock_is_released_after_a_successful_finish(
    tmp_path, isolated_implement_child_lock_store
):
    """A green finish leaves no holder behind."""
    with _finish_harness(tmp_path):
        report = _finish()

    assert report["success"] is True, report.get("message")
    assert report["steps"]["child_lock"]["acquired"] is True
    _assert_lock_is_free(isolated_implement_child_lock_store)


def test_lock_is_released_after_an_unexpected_exception(
    tmp_path, isolated_implement_child_lock_store
):
    """An unexpected exception mid-finish still releases the lock."""
    with _finish_harness(
        tmp_path,
        commit_side_effect=ValueError("boom"),
        quiet_unexpected_log=True,
    ):
        report = _finish()

    assert report["success"] is False
    assert "ValueError" in (report.get("unexpected_error") or "")
    # The lock really was held when the exception escaped, so "released" below
    # is a fact about the release path and not vacuously true.
    assert report["steps"]["child_lock"]["acquired"] is True
    _assert_lock_is_free(isolated_implement_child_lock_store)


def test_a_refused_finish_never_drops_the_real_holders_lock(
    tmp_path, isolated_implement_child_lock_store
):
    """The losing handle's release is a no-op: the holder keeps the lock."""
    store = isolated_implement_child_lock_store
    holder, held = _acquired(store, agent="other-finisher", session="sess-holder")
    try:
        with _finish_harness(tmp_path):
            report = _finish()
        assert report["success"] is False
        assert report.get("action") == implement.ACTION_SKIPPED_HELD

        # Still held, and the recorded ownership is the real holder's.
        metadata = json.loads(lock_file_path(ITEM_ID, store).read_text(encoding="utf-8"))
        assert metadata == held.owner
        probe = _make_lock(store, agent="intruder", session="sess-intruder")
        result = probe.acquire()
        try:
            assert result.acquired is False
        finally:
            probe.release()
    finally:
        holder.release()

    # Once the holder exits, the next finish is never wedged.
    _assert_lock_is_free(store)


# ---------------------------------------------------------------------------
# AC1 - the real subprocess boundary
# ---------------------------------------------------------------------------


def _run_git(args: list[str], cwd: Path, *, timeout: float = 120.0) -> subprocess.CompletedProcess:
    """Run a fixture ``git`` command hermetically; fail loudly on error."""
    proc = subprocess.run(
        ["git", *args],
        check=False,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
        env=fixture_git_env(),
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"fixture git failed ({proc.returncode}): git {' '.join(args)}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc


def _make_finish_fixture_project(base: Path) -> Path:
    """Create a real git repo plus the item's worktree and state file.

    Returns:
        The path of the ready-to-finish worktree (the subprocess's cwd).
    """
    repo = base / "repo"
    repo.mkdir(parents=True)
    _run_git(["init", "-b", "dev"], repo)
    _run_git(["config", "user.email", "finish-child-lock@example.com"], repo)
    _run_git(["config", "user.name", "finish child lock test"], repo)
    (repo / "README.md").write_text("finish child lock fixture\n", encoding="utf-8")
    _run_git(["add", "README.md"], repo)
    _run_git(["commit", "-m", "fixture: initial commit"], repo)

    worktrees = repo / ".worklog" / "worktrees"
    worktrees.mkdir(parents=True)
    branch = f"wl-{ITEM_ID}-fixture"
    worktree = worktrees / branch
    _run_git(["worktree", "add", "-b", branch, str(worktree), "dev"], repo)

    # A change the finish run would commit if it were ever allowed through.
    (worktree / "change.txt").write_text("finish change\n", encoding="utf-8")
    state = implement.ImplementState(
        work_item_id=ITEM_ID,
        worktree_path=str(worktree),
        repo_root=str(repo.resolve()),
        parent_branch="dev",
    )
    (worktree / implement.STATE_FILE_NAME).write_text(
        json.dumps(state.to_dict()), encoding="utf-8"
    )
    return worktree


def _subprocess_env(store: Path) -> dict[str, str]:
    """Environment for a real ``implement.py finish`` contender."""
    env = fixture_git_env()
    env.pop(ENV_LOCK_TOKEN, None)
    env.pop("IMPLEMENT_DRIVE_ACTIVE", None)
    env.pop("IMPLEMENT_KEEP_WORKTREE", None)
    env.pop("PYTEST_CURRENT_TEST", None)
    # Point the contender at the same isolated lock store the holder used.
    env["IMPLEMENT_CHILD_LOCK_DIR"] = str(store)
    env["IMPLEMENT_FINISH_LOCK_TIMEOUT"] = "0"
    env["IMPLEMENT_START_LOCK_TIMEOUT"] = "0"
    return env


def test_a_real_finish_subprocess_is_refused_while_the_lock_is_held(
    tmp_path, isolated_implement_child_lock_store
):
    """The refusal holds across the real process boundary."""
    store = isolated_implement_child_lock_store
    worktree = _make_finish_fixture_project(tmp_path)
    holder, _held = _acquired(store, agent="other-finisher", session="sess-holder")
    try:
        proc = subprocess.run(
            [sys.executable, str(IMPLEMENT_PY), "finish", ITEM_ID, "--json", "--no-refactor"],
            check=False,
            cwd=str(worktree),
            env=_subprocess_env(store),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_scaled(SUBPROCESS_TIMEOUT_SECONDS),
        )
    finally:
        holder.release()

    assert proc.returncode != 0, (
        "a refused finish must exit non-zero\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr[-4000:]}"
    )
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:  # pragma: no cover - diagnostic path
        pytest.fail(
            f"the refused finish printed no JSON report ({exc})\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr[-4000:]}"
        )

    assert report["success"] is False
    assert report.get("action") == implement.ACTION_SKIPPED_HELD
    held_by = report.get("held_by") or {}
    assert held_by.get("agent") == "other-finisher"
    assert held_by.get("pid") == os.getpid()
    assert held_by.get("session_id") == "sess-holder"
    assert report.get("lock_path") == str(lock_file_path(ITEM_ID, store))

    # Nothing downstream ran: no commit, no push, no pre-lock verdict.
    steps = report.get("steps") or {}
    assert "commit" not in steps, steps
    assert "push" not in steps, steps
    assert "full_suite_prelock" not in steps, steps


# ---------------------------------------------------------------------------
# S4 - finish progress is recorded before the commit (signal accuracy)
# ---------------------------------------------------------------------------


def test_finish_records_progress_before_the_commit(tmp_path):
    """The finish context is live before Step 1, with an empty commit.

    The per-child lock alone would make an early SIGINT look like a ``start``
    interruption (the handler's start branch keys on "no worktree yet"). The
    finish phase therefore records its progress at entry: the item, the
    worktree and an empty commit, so the handler can tell the two phases apart.
    """
    observed: dict[str, object] = {}

    def gate_hook() -> None:
        observed["progress"] = dict(implement._finish_progress_global)
        observed["work_item_id_global"] = implement._work_item_id_global
        observed["worktree_path_global"] = implement._worktree_path_global
        observed["child_lock_held"] = implement._child_lock_global is not None

    with _finish_harness(tmp_path, gate_hook=gate_hook):
        report = _finish()

    assert report["success"] is True, report.get("message")
    assert observed["child_lock_held"] is True
    progress = observed["progress"]
    assert isinstance(progress, dict)
    assert progress["work_item_id"] == ITEM_ID
    assert progress["commit"] == "", progress
    assert progress["worktree_path"] == str(tmp_path / "wt")
    assert observed["work_item_id_global"] == ITEM_ID
    assert observed["worktree_path_global"] == str(tmp_path / "wt")


def test_early_signal_during_finish_records_a_finish_interruption(tmp_path):
    """A signal before the commit names a finish interruption, not a start one.

    Runs the real ``_handle_signal_cleanup`` from inside the would-be-commit
    gate (after the lock is held, before Step 4) and asserts the retained-state
    record is the finish one: it carries the intervention marker and says no
    commit existed. The misleading "Start phase interrupted before the worktree
    was created" comment must never be posted for a finish.
    """
    import signal

    comments: list[str] = []
    fired = {"done": False}

    def gate_hook() -> None:
        if fired["done"]:
            return
        fired["done"] = True
        with (
            patch.object(implement, "_safety_reset_if_in_progress"),
            patch.object(
                implement,
                "cleanup_worktree_processes",
                return_value=_cleanup_result(),
            ),
            patch.object(implement, "_remove_worktree", return_value=True),
            patch.object(implement, "_restore_repo_state"),
            patch.object(implement, "_remove_gate_index"),
            # Keep the production lock held so the finish continues normally;
            # the phase's own finally releases it.
            patch.object(implement, "_release_child_lock"),
        ):
            implement._handle_signal_cleanup(signal.SIGTERM)

    def _comment(_wid: str, body: str) -> bool:
        comments.append(body)
        return True

    with _finish_harness(tmp_path, gate_hook=gate_hook) as mocks:
        mocks["comment"].side_effect = _comment
        report = _finish()

    interruptions = [
        body
        for body in comments
        if body.startswith(implement.INTERRUPTION_COMMENT_MARKER)
    ]
    assert len(interruptions) == 1, comments
    assert "SIGTERM" in interruptions[0]
    assert "Commit: none" in interruptions[0]
    assert not any(
        "Start phase interrupted before the worktree was created" in body
        for body in comments
    ), comments
    assert report["success"] is True, report.get("message")
