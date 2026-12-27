"""Regression tests: a finish crash with a held store lock still releases
the claim (parent AC3, SA-0MX90WZKU008BIRT).

SA-0MX9FOQZ2000FMTY (test-first slice).

Incident: a timed-out finish git step left the hook process tree orphaned
while still holding the worklog store mutation lock
(``.worklog/worklog-data.jsonl.lock``). The unexpected-error path then
called ``_safety_reset_if_in_progress``, whose ``StatusLifecycle.update_status``
could not acquire the lock (30 s timeout); the ``RuntimeError`` was swallowed
as a log line (``Failed to release the claim …``), and the item stayed
``in-progress`` with ``assignee=implement`` — a lingering scheduling hold
that ``wl next`` skips (assignee release invariant).

The contract pinned here (parent AC3):

* a finish crash (anything reaching the ``phase_finish`` unexpected-error
  path) with an unavailable store lock still releases the claim — the item
  ends ``open`` with ``assignee=""`` — by attempting the release again once
  the git step's process tree has been reaped;
* when every release attempt fails, the failure is **visible and actionable**:
  the finish report (``report["message"]`` and/or
  ``report["unexpected_error"]``) and the log name the stale lock
  (``.worklog/worklog-data.jsonl.lock``) and the ``wl unlock`` remedy, so
  the operator is never left with a silent swallow;
* a persistent lock failure never leaves the item ``in-progress`` without
  either a durable release or the actionable message.

All three tests are ``xfail(strict=True)`` until the production fix
(sibling item) lands: today the first failed release is swallowed, the
release is never attempted again, and neither the report nor the log names
the lock or the remedy — exactly the incident shape being pinned. When the
fix lands the tests pass and the strict markers must be removed.

Hermeticity: every test drives ``phase_finish`` through the
``_finish_harness`` pattern from ``test_finish_main_checkout_guard.py`` (all
external boundaries stubbed — no real git, no real ``wl``), plus a
``StatusLifecycle`` double that models the store's ``Failed to acquire file
lock … Run 'wl unlock'`` error while the lock is held. The crash itself is a
``ValueError`` from ``git_commit`` (Step 5), mirroring
``test_finish_child_lock.py``'s unexpected-exception driver.

Note for the fix session: the release-retry contract asserts the reap
boundary is ``cleanup_worktree_processes`` — the process-tree reaping
boundary available at this level. If the fix reaps through a different
wrapper, retarget the ordering assertion at that wrapper so the
"release retried only after the git step's process tree was reaped"
ordering keeps applying.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement  # noqa: E402
from skill.implement.tests.test_finish_main_checkout_guard import (  # noqa: E402
    _cleanup_result,
    _finish_harness,
    _snapshots,
)

#: The store's lock-unavailable error, in the shape the ``wl`` CLI emits when
#: a stale holder keeps ``.worklog/worklog-data.jsonl.lock`` (incident
#: SA-0MX90WZKU008BIRT: "Failed to acquire file lock … Run 'wl unlock' to
#: remove the stale lock").
_LOCK_ERROR = (
    "Failed to acquire file lock "
    "'/repo/.worklog/worklog-data.jsonl.lock': Resource temporarily "
    "unavailable (held for 30 s). Run 'wl unlock' to remove the stale lock."
)

#: The fragments the actionable failure must name (parent AC3).
_LOCK_PATH_FRAGMENT = ".worklog/worklog-data.jsonl.lock"
_REMEDY_FRAGMENT = "wl unlock"


class _HeldStoreLockDouble:
    """A ``StatusLifecycle`` double modelling a held store mutation lock.

    The fake store starts ``open``/unclaimed so the finish's own claim
    (``__enter__`` → ``in-progress`` + assignee) succeeds; the lock is then
    taken at the crash (the orphaned hook tree appearing mid-finish), which
    makes **every** subsequent ``update_status`` raise the store's
    lock-unavailable ``RuntimeError`` — including the exception path's
    ``__exit__`` restore (suppressed, as production does) and the safety
    reset's release attempt.

    Every call is recorded in ``events`` so the tests can pin the ordering
    contract: the release must be retried only after the git step's process
    tree was reaped (``cleanup`` event).
    """

    def __init__(self) -> None:
        self.store: dict[str, str] = {"status": "open", "assignee": ""}
        self.lock_held = False
        self.events: list[tuple] = []

    # -- StatusLifecycle surface ------------------------------------------

    def show(self, work_item_id: str, runner=None) -> dict:
        self.events.append(("show", work_item_id))
        return {"workItem": dict(self.store)}

    def update_status(
        self,
        work_item_id: str,
        status: str | None = None,
        stage: str | None = None,
        assignee: str | None = None,
        **kwargs,
    ) -> dict:
        self.events.append(("update", status, assignee))
        if self.lock_held:
            self.events.append(("lock-fail", status))
            raise RuntimeError(_LOCK_ERROR)
        if status is not None:
            self.store["status"] = status
        if assignee is not None:
            self.store["assignee"] = assignee
        self.events.append(("update-ok", status))
        return {"success": True}

    # -- helpers -----------------------------------------------------------

    def release_attempts(self) -> list[tuple]:
        """Recorded release attempts (writes targeting ``open``)."""
        return [
            event
            for event in self.events
            if event[0] in ("update", "lock-fail") and event[1] == "open"
        ]

    def indices(self, kind: str) -> list[int]:
        return [i for i, e in enumerate(self.events) if e[0] == kind]


def _drive_crash(tmp_path, double: _HeldStoreLockDouble, *, reap_releases_lock: bool):
    """Drive ``phase_finish`` into the unexpected-error path with a held lock.

    The crash is a ``ValueError`` from ``git_commit`` (Step 5) — not a
    classified ``RuntimeError``, so it lands on the unexpected-error handler
    that calls ``_safety_reset_if_in_progress``. The crash also takes the
    store lock (the orphaned hook tree appearing mid-finish). When
    ``reap_releases_lock`` is set, the ``cleanup_worktree_processes`` reap
    boundary releases the lock, modelling the fix's "reap the git step's
    process tree, then retry the release" recovery.
    """

    def _crashing_commit(*args, **kwargs):
        double.lock_held = True
        raise ValueError("simulated finish crash")

    def _reaping_cleanup(worktree_path):
        double.events.append(("cleanup",))
        if reap_releases_lock:
            double.lock_held = False
        return _cleanup_result()

    with _finish_harness(tmp_path) as mocks:
        with (
            patch.object(
                implement.StatusLifecycle, "update_status", double.update_status
            ),
            patch.object(implement.StatusLifecycle, "show", double.show),
            patch.object(
                implement,
                "_snapshot_main_checkout",
                side_effect=_snapshots([{}, {}, {}]),
            ),
            patch.object(implement, "git_commit", side_effect=_crashing_commit),
            patch.object(
                implement,
                "cleanup_worktree_processes",
                side_effect=_reaping_cleanup,
            ),
        ):
            report = implement.phase_finish(
                "WL-TEST", json_output=True, no_refactor=True
            )
    return report, mocks


def _report_text(report) -> str:
    """Every operator-visible string the finish report carries."""
    return json.dumps(report, default=str, sort_keys=True)


def _assert_actionable(report, caplog) -> str:
    """The report and the log name the stale lock and the ``wl unlock`` remedy."""
    text = _report_text(report)
    assert _LOCK_PATH_FRAGMENT in text, (
        "the finish report must name the stale lock "
        f"{_LOCK_PATH_FRAGMENT!r}; got: {report.get('message')!r}"
    )
    assert _REMEDY_FRAGMENT in text, (
        "the finish report must name the 'wl unlock' remedy; got: "
        f"{report.get('message')!r}"
    )
    log_text = caplog.text
    assert _LOCK_PATH_FRAGMENT in log_text, (
        "the log must name the stale lock when the release fails"
    )
    assert _REMEDY_FRAGMENT in log_text, (
        "the log must name the 'wl unlock' remedy when the release fails"
    )
    return text


# ---------------------------------------------------------------------------
# AC: the claim is released once the lock clears (retry after the reap)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "production fix pending (sibling item): today the first failed "
        "release is swallowed and never retried after the git step's "
        "process tree is reaped, leaving the item in-progress on its claim"
    ),
)
def test_finish_crash_with_held_lock_releases_claim_after_process_reap(tmp_path):
    """A crash with a held store lock still ends ``open``/``assignee=""``.

    The release is attempted again once the git step's process tree has been
    reaped (the reap is what frees the stale lock), so the item never survives
    the crash on its scheduling hold.
    """
    double = _HeldStoreLockDouble()
    report, _mocks = _drive_crash(tmp_path, double, reap_releases_lock=True)

    # The crash itself is reported honestly …
    assert report["success"] is False
    assert "ValueError" in (report.get("unexpected_error") or "")

    # … but the claim is durably released: the item ends open, unassigned.
    assert double.store == {"status": "open", "assignee": ""}, double.store

    # The release was attempted again — the first attempt was never the last.
    attempts = double.release_attempts()
    assert len(attempts) >= 2, (
        "the release must be retried after the first attempt fails; "
        f"attempts: {attempts}"
    )
    assert any(e == ("lock-fail", "open") for e in attempts), attempts
    assert ("update-ok", "open") in double.events, double.events

    # Ordering: the successful retry happens only after the git step's
    # process tree was reaped (cleanup) — never before it.
    first_fail = next(
        i for i, e in enumerate(double.events) if e == ("lock-fail", "open")
    )
    cleanups = double.indices("cleanup")
    assert cleanups, "the git step's process tree must be reaped before retry"
    ok_open = [i for i, e in enumerate(double.events) if e == ("update-ok", "open")]
    assert ok_open, double.events
    assert ok_open[0] > cleanups[0] > first_fail, double.events


# ---------------------------------------------------------------------------
# AC: a persistent lock failure is visible and actionable
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "production fix pending (sibling item): today the swallowed release "
        "failure names neither the stale lock nor the 'wl unlock' remedy in "
        "the report or the log"
    ),
)
def test_finish_crash_with_persistent_lock_failure_names_lock_and_remedy(
    tmp_path, caplog
):
    """When every release attempt fails, the operator gets an actionable message.

    The finish report (``report["message"]`` and/or
    ``report["unexpected_error"]``) and the log name the stale lock
    (``.worklog/worklog-data.jsonl.lock``) and the ``wl unlock`` remedy, so
    the failure is never a swallowed warning.
    """
    double = _HeldStoreLockDouble()
    with caplog.at_level(logging.DEBUG, logger="implement.scripts.implement"):
        report, _mocks = _drive_crash(tmp_path, double, reap_releases_lock=False)

    assert report["success"] is False
    assert "ValueError" in (report.get("unexpected_error") or "")
    _assert_actionable(report, caplog)


# ---------------------------------------------------------------------------
# AC: no silent swallow — never in-progress without release or the message
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "production fix pending (sibling item): today a persistent lock "
        "failure leaves the item in-progress with no durable release and no "
        "actionable message — a silent swallow"
    ),
)
def test_persistent_lock_failure_never_silently_leaves_item_in_progress(
    tmp_path, caplog
):
    """A persistent failure leaves either a durable release or the message.

    The item may legitimately still read ``in-progress`` in the store when
    the lock never clears (the store is unreachable), but the failure must
    then be loud: a failed report whose text names the stale lock and the
    ``wl unlock`` remedy. A silent swallow — ``in-progress`` and nothing
    actionable — is never acceptable.
    """
    double = _HeldStoreLockDouble()
    with caplog.at_level(logging.DEBUG, logger="implement.scripts.implement"):
        report, _mocks = _drive_crash(tmp_path, double, reap_releases_lock=False)

    # A release was genuinely attempted (not skipped for lack of trying).
    assert double.release_attempts(), (
        "the safety path must attempt the release at least once"
    )

    released = double.store == {"status": "open", "assignee": ""}
    if released:
        return  # durable release — contract satisfied on its own

    # No durable release: the item reads in-progress, so the report must
    # carry the actionable message (lock path + remedy) — in the report
    # and in the log.
    assert report["success"] is False
    assert double.store["status"] in ("in-progress", "in_progress"), double.store
    _assert_actionable(report, caplog)
