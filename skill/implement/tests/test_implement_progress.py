"""Tests for implement.py progress reporting (SA-0MXN544QA005UO3K).

Covers the ordered step model and transitions (AC1), the best-effort
no-failure guarantee against a broken progress directory or a raising progress
module (AC2), the off-by-default linkage gate (AC3), and the per-child drive
progress (AC1).

The finish tests reuse the ``_mocked_phase_finish`` harness from
``test_finish_no_diff_status.py`` (it stubs every external finish boundary —
build, gate, commit, push, the store — so the tests observe only the progress
publishing, not a real suite). The drive tests inject the ``parent_runner`` /
``spawn_session`` seams and stub the external worklog/lock boundaries.
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement
from skill.implement.tests.test_finish_no_diff_status import _mocked_phase_finish

EXPECTED_FINISH_STEP_IDS = [
    implement.PROGRESS_STEP_BUILD,
    implement.PROGRESS_STEP_TESTS,
    implement.PROGRESS_STEP_COMMIT,
    implement.PROGRESS_STEP_PUSH,
]


# ---------------------------------------------------------------------------
# Publisher unit tests
# ---------------------------------------------------------------------------


def test_finish_progress_steps_are_ordered_and_pending():
    """AC1: the finish step plan is ordered build → tests → commit → push."""
    steps = implement._finish_progress_steps()
    assert [step["id"] for step in steps] == EXPECTED_FINISH_STEP_IDS
    assert [step["label"] for step in steps] == [
        "Build",
        "Changed-scope tests",
        "Commit",
        "Push / dev gate",
    ]
    assert [step["status"] for step in steps] == ["pending"] * 4


def test_publisher_disabled_when_linkage_is_incomplete():
    """AC3: either linkage id missing (or an unreadable module) disables it."""

    class _NoLinkage:
        def linkage_from_env(self):
            return None

    class _Raises:
        def linkage_from_env(self):
            raise RuntimeError("linkage exploded")

    assert implement._ImplementProgressPublisher.from_env(_NoLinkage()) is None
    assert implement._ImplementProgressPublisher.from_env(_Raises()) is None
    assert implement._ImplementProgressPublisher.from_env(None) is None


def test_publishing_requires_both_job_and_session_ids():
    """AC3: both WORKLOG_JOB_ID and PI_SESSION_ID are required."""
    jp = implement.job_progress
    assert jp is not None
    assert jp.linkage_from_env({}) is None
    assert jp.linkage_from_env({jp.JOB_ID_ENV: "job"}) is None
    assert jp.linkage_from_env({jp.SESSION_ID_ENV: "sess"}) is None
    assert jp.linkage_from_env(
        {jp.JOB_ID_ENV: "job", jp.SESSION_ID_ENV: "sess"}
    ) == ("job", "sess")


def test_publisher_swallows_every_publish_failure():
    """AC2: a raising progress module never propagates out of any publish call."""

    class _BoomModule:
        def linkage_from_env(self):
            return ("job-1", "sess-1")

        def create(self, *a, **k):
            raise OSError("cannot create record")

        def step(self, *a, **k):
            raise OSError("cannot write step")

        def update(self, *a, **k):
            raise OSError("cannot update message")

        def complete(self, *a, **k):
            raise OSError("cannot complete record")

    publisher = implement._ImplementProgressPublisher.from_env(_BoomModule())
    assert publisher is not None
    # None of these may raise, even though every underlying call does.
    publisher.start(implement._finish_progress_steps(), message="running")
    publisher.mark(implement.PROGRESS_STEP_BUILD, "running")
    publisher.message("halfway")
    publisher.mark(implement.PROGRESS_STEP_BUILD, "done")
    publisher.finish("failed", "boom")


def test_drive_progress_steps_carry_child_index_and_title():
    """AC1: each child step id is the child id; label carries index + title."""
    children = [
        {"id": "SA-A", "title": "First child"},
        {"id": "SA-B", "title": "Second child"},
        {"id": "SA-C", "title": ""},
    ]
    titles = {"SA-A": "First child", "SA-B": "Second child", "SA-C": ""}
    steps = implement._drive_progress_steps(children, titles)
    assert [step["id"] for step in steps] == ["SA-A", "SA-B", "SA-C"]
    assert [step["label"] for step in steps] == [
        "#1 First child",
        "#2 Second child",
        "#3 SA-C",
    ]
    assert [step["status"] for step in steps] == ["pending"] * 3


# ---------------------------------------------------------------------------
# Finish integration — step transitions (AC1) and guarantees (AC2/AC3)
# ---------------------------------------------------------------------------


def _set_linkage(monkeypatch, store: Path, job_id: str, session_id: str) -> None:
    monkeypatch.setenv("WORKLOG_JOB_PROGRESS_DIR", str(store))
    monkeypatch.setenv("WORKLOG_JOB_ID", job_id)
    monkeypatch.setenv("PI_SESSION_ID", session_id)


def test_finish_publishes_ordered_step_transitions(tmp_path, monkeypatch):
    """AC1/AC5: finish publishes build→tests→commit→push running/done in order."""
    store = tmp_path / "progress"
    _set_linkage(monkeypatch, store, "job-finish-1", "sess-finish-1")

    transitions: list[tuple[str, str]] = []
    real_step = implement.job_progress.step

    def _spy_step(*args, **kwargs):
        transitions.append((args[2], kwargs.get("status")))
        return real_step(*args, **kwargs)

    with mock.patch.object(
        implement.job_progress, "step", side_effect=_spy_step
    ):
        with _mocked_phase_finish(
            tmp_path=tmp_path / "wt", outcome="commit"
        ):
            report = implement.phase_finish(
                "OSL-TEST", json_output=True, no_refactor=True
            )

    assert report["success"] is True, report["message"]
    record = implement.job_progress.read("job-finish-1", "sess-finish-1")
    assert [step["id"] for step in record["steps"]] == EXPECTED_FINISH_STEP_IDS
    assert [step["status"] for step in record["steps"]] == ["done"] * 4
    assert record["status"] == "completed"
    assert transitions == [
        (implement.PROGRESS_STEP_BUILD, "running"),
        (implement.PROGRESS_STEP_BUILD, "done"),
        (implement.PROGRESS_STEP_TESTS, "running"),
        (implement.PROGRESS_STEP_TESTS, "done"),
        (implement.PROGRESS_STEP_COMMIT, "running"),
        (implement.PROGRESS_STEP_COMMIT, "done"),
        (implement.PROGRESS_STEP_PUSH, "running"),
        (implement.PROGRESS_STEP_PUSH, "done"),
    ]


def test_finish_build_failure_marks_build_failed(tmp_path, monkeypatch):
    """AC1: a failed build publishes the build step (and overall) as failed."""
    store = tmp_path / "progress"
    _set_linkage(monkeypatch, store, "job-fail", "sess-fail")
    failing_build = {
        "success": False,
        "exit_code": 2,
        "stdout": "",
        "stderr": "compile error",
    }
    with _mocked_phase_finish(tmp_path=tmp_path / "wt", outcome="commit"):
        with mock.patch.object(
            implement, "run_build", return_value=dict(failing_build)
        ):
            report = implement.phase_finish(
                "OSL-TEST", json_output=True, no_refactor=True
            )

    assert report["success"] is False
    record = implement.job_progress.read("job-fail", "sess-fail")
    statuses = {step["id"]: step["status"] for step in record["steps"]}
    assert statuses[implement.PROGRESS_STEP_BUILD] == "failed"
    assert record["status"] == "failed"


def test_broken_progress_dir_never_changes_finish_outcome(tmp_path, monkeypatch):
    """AC2: an unwritable progress location cannot fail or alter finish."""
    broken_store = tmp_path / "not-a-directory"
    broken_store.write_text("blocks directory creation")
    _set_linkage(monkeypatch, broken_store, "job-broken", "sess-broken")

    with _mocked_phase_finish(tmp_path=tmp_path / "wt-broken", outcome="commit"):
        report = implement.phase_finish(
            "OSL-TEST", json_output=True, no_refactor=True
        )

    assert report["success"] is True, report["message"]
    assert report["steps"]["build"]["success"] is True
    assert report["steps"]["commit"]["success"] is True
    assert report["steps"]["push"]["success"] is True


def test_publishing_is_off_without_linkage_environment(tmp_path, monkeypatch):
    """AC3: a standalone finish (no linkage env) writes no progress record."""
    store = tmp_path / "progress"
    monkeypatch.setenv("WORKLOG_JOB_PROGRESS_DIR", str(store))
    monkeypatch.delenv("WORKLOG_JOB_ID", raising=False)
    monkeypatch.delenv("PI_SESSION_ID", raising=False)

    with _mocked_phase_finish(tmp_path=tmp_path / "wt-off", outcome="commit"):
        report = implement.phase_finish(
            "OSL-TEST", json_output=True, no_refactor=True
        )

    assert report["success"] is True, report["message"]
    assert not store.exists() or not list(store.rglob("*"))


# ---------------------------------------------------------------------------
# Drive integration — per-child progress (AC1) and guarantees (AC2)
# ---------------------------------------------------------------------------

EPIC_ID = "SA-PROGEPIC00000001"
CHILD_A = "SA-PROGCHILDA000001"
CHILD_B = "SA-PROGCHILDB000002"


def _drive_children() -> list[dict]:
    return [
        {
            "id": CHILD_A,
            "title": "First child",
            "status": "open",
            "stage": "intake_complete",
            "parentId": EPIC_ID,
            "assignee": "",
            "sortIndex": 1,
        },
        {
            "id": CHILD_B,
            "title": "Second child",
            "status": "open",
            "stage": "intake_complete",
            "parentId": EPIC_ID,
            "assignee": "",
            "sortIndex": 2,
        },
    ]


def _fake_child_lock():
    lock = mock.MagicMock()
    lock.acquire.return_value = SimpleNamespace(
        acquired=True,
        reentrant=False,
        reclaimed=None,
        path=None,
        held_by=None,
    )
    return lock


@contextlib.contextmanager
def _drive_harness(worktree_path: str):
    """Stub every external phase_drive boundary with two clean child passes."""
    parent = {
        "id": EPIC_ID,
        "title": "Epic",
        "status": "in-progress",
        "stage": "plan_complete",
    }
    children = _drive_children()
    items = {EPIC_ID: parent, CHILD_A: children[0], CHILD_B: children[1]}

    reports = iter(
        [
            {
                "success": True,
                "next_child": CHILD_A,
                "worktree_path": worktree_path,
            },
            {
                "success": True,
                "next_child": CHILD_B,
                "worktree_path": worktree_path,
            },
            {
                "success": True,
                "parent_advanced": True,
                "message": "advanced",
                "children_processed": [],
            },
        ]
    )
    advanced = {
        "success": True,
        "parent_advanced": True,
        "message": "advanced",
        "children_processed": [],
    }

    def _parent_runner(*args, **kwargs):
        return next(reports, dict(advanced))

    def _spawn(*args, **kwargs):
        return {"success": True, "returncode": 0, "reason": ""}

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            mock.patch.object(
                implement, "wl_show",
                side_effect=lambda wid, *a, **k: dict(items.get(wid, {})),
            )
        )
        stack.enter_context(
            mock.patch.object(
                implement, "wl_direct_children",
                return_value=(children, []),
            )
        )
        stack.enter_context(
            mock.patch.object(
                implement, "_revalidate_child_startable",
                return_value={"startable": True, "action": "start"},
            )
        )
        stack.enter_context(
            mock.patch.object(
                implement, "_resolve_code_root_for_item",
                return_value={"code_root": worktree_path, "source": "worklog"},
            )
        )
        stack.enter_context(
            mock.patch.object(
                implement, "_new_child_lock",
                side_effect=lambda _cid: _fake_child_lock(),
            )
        )
        stack.enter_context(
            mock.patch.object(implement, "_set_child_lock")
        )
        stack.enter_context(
            mock.patch.object(implement, "_release_child_lock")
        )
        stack.enter_context(
            mock.patch.object(
                implement, "_child_session_env", return_value={}
            )
        )
        stack.enter_context(
            mock.patch.object(implement, "_sweep_terminal_child_worktrees")
        )
        stack.enter_context(
            mock.patch.object(implement, "wl_add_comment", return_value=True)
        )
        yield {"parent_runner": _parent_runner, "spawn": _spawn}


def test_drive_publishes_per_child_progress(tmp_path, monkeypatch):
    """AC1: drive publishes one indexed/labelled step per child, done on success."""
    store = tmp_path / "progress"
    _set_linkage(monkeypatch, store, "job-drive-1", "sess-drive-1")

    with _drive_harness(str(tmp_path / "wt")) as seams:
        report = implement.phase_drive(
            EPIC_ID,
            json_output=True,
            parent_runner=seams["parent_runner"],
            spawn_session=seams["spawn"],
        )

    assert report["success"] is True, report["message"]
    assert report["parent_advanced"] is True
    record = implement.job_progress.read("job-drive-1", "sess-drive-1")
    assert [step["id"] for step in record["steps"]] == [CHILD_A, CHILD_B]
    assert [step["label"] for step in record["steps"]] == [
        "#1 First child",
        "#2 Second child",
    ]
    assert [step["status"] for step in record["steps"]] == ["done", "done"]
    assert record["status"] == "completed"


def test_drive_broken_progress_dir_never_changes_outcome(tmp_path, monkeypatch):
    """AC2: a broken progress directory cannot fail or alter drive."""
    broken_store = tmp_path / "not-a-directory"
    broken_store.write_text("blocks directory creation")
    _set_linkage(monkeypatch, broken_store, "job-drive-broken", "sess-drive-broken")

    with _drive_harness(str(tmp_path / "wt-broken")) as seams:
        report = implement.phase_drive(
            EPIC_ID,
            json_output=True,
            parent_runner=seams["parent_runner"],
            spawn_session=seams["spawn"],
        )

    assert report["success"] is True, report["message"]
    assert report["parent_advanced"] is True
