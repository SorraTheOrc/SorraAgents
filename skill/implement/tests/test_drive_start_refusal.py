"""Structured operator-action stop for a refused child ``start``.

Contract under test (RC3 of SA-0MX2HAZ0I0042QXO, item SA-0MX61IYLP007ULP3):

- a refused child ``start`` that needs a human is a structured,
  machine-readable stop — ``stop_reason: "operator-action-required"`` with
  ``operator_action: {reason, paths, remediation}`` — not a generic
  ``start_failed``;
- ``failed_child`` stays reserved for genuine child failures, so the two are
  distinguishable in ``--json``;
- the parent epic records a comment naming the child, the reason and the
  offending paths, so the reason survives the background log;
- the ``parent`` phase invokes ``start`` with ``parse_on_failure=True`` so the
  structured dirty-tree refusal reaches the parent report instead of
  collapsing to a generic error.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement

PARENT_ID = "SA-STOPTESTPARENT"
CHILD_ID = "SA-STOPTESTCHILD"
REFUSED_PATH = "src/dirty-main-checkout.ts"


def _epic() -> dict:
    return {
        "id": PARENT_ID,
        "title": "Epic",
        "status": "in-progress",
        "stage": "plan_complete",
    }


def _child() -> dict:
    return {
        "id": CHILD_ID,
        "title": "Child",
        "status": "open",
        "stage": "intake_complete",
        "parentId": PARENT_ID,
        "assignee": "",
        "sortIndex": 1,
        "description": "no key files section",
    }


def _refusal_message() -> str:
    return (
        "Main-checkout mutation detected before the claim. "
        "Uncommitted changes exist in the main checkout."
    )


def _structured_refusal() -> dict:
    """The phase_start report for a pre-claim dirty-main-checkout refusal."""
    return {
        "phase": "start",
        "work_item_id": CHILD_ID,
        "success": False,
        "message": _refusal_message(),
        "dirty_worktree": True,
        "stop_reason": "operator-action-required",
        "operator_action": {
            "reason": (
                "no Key Files section in the work item description — cannot "
                "judge dirty-file relevance"
            ),
            "paths": [REFUSED_PATH],
            "remediation": implement.OPERATOR_ACTION_REMEDIATION,
        },
    }


# ---------------------------------------------------------------------------
# AC1: the refused start itself is a structured, machine-readable stop
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _mocked_phase_start_refusal(status_output: str):
    """Patch the external boundaries of ``phase_start`` up to the pre-check.

    The start is refused before the claim, so the boundaries after the
    pre-check never run; the lock is faked to keep the test hermetic.
    """
    lock = MagicMock()
    lock.acquire.return_value = SimpleNamespace(
        acquired=True,
        reentrant=False,
        reclaimed=None,
        path=None,
        held_by=None,
    )
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(implement, "is_code_freeze_active", return_value=False)
        )
        stack.enter_context(
            patch.object(implement, "_new_child_lock", return_value=lock)
        )
        stack.enter_context(patch.object(implement, "_set_child_lock"))
        stack.enter_context(patch.object(implement, "_release_child_lock"))
        stack.enter_context(
            patch.object(implement, "_register_signal_handlers")
        )
        stack.enter_context(
            patch.object(
                implement,
                "_outbound_gate",
                return_value={
                    "blocked": False,
                    "blockers": [],
                    "coordination_blockers": [],
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "_current_checkout_is_linked_worktree",
                return_value=False,
            )
        )
        stack.enter_context(
            patch.object(implement, "_get_repo_root", return_value="/tmp/repo")
        )
        stack.enter_context(
            patch.object(
                implement,
                "wl_show",
                return_value={
                    "id": CHILD_ID,
                    "title": "Child",
                    "description": "no key files section",
                    "status": "open",
                    "stage": "intake_complete",
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement, "git_status", return_value=status_output
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "load_implement_extension",
                return_value=None,
            )
        )
        stack.enter_context(
            patch.object(implement, "_parse_expected_dirty", return_value=())
        )
        stack.enter_context(
            patch.object(implement, "wl_add_comment", return_value=True)
        )
        yield


def test_refused_start_reports_structured_operator_action() -> None:
    """A dirty-main-checkout refusal carries stop_reason + operator_action."""
    lifecycle = MagicMock()
    with (
        _mocked_phase_start_refusal(
            f"## dev...dev\n M {REFUSED_PATH}\n"
        ),
        patch.object(implement, "StatusLifecycle", lifecycle),
    ):
        report = implement.phase_start(CHILD_ID, json_output=True)

    assert report["success"] is False
    assert report["dirty_worktree"] is True
    assert report["stop_reason"] == "operator-action-required"
    action = report["operator_action"]
    assert set(action) == {"reason", "paths", "remediation"}
    assert REFUSED_PATH in action["paths"]
    assert action["reason"], "the classifier reason must be carried verbatim"
    for choice in ("commit", "stash", "revert", "abort"):
        assert choice in action["remediation"]
    # The refusal is pre-claim: nothing was written to the child.
    assert lifecycle.update_status.call_count == 0


# ---------------------------------------------------------------------------
# AC4: _invoke_implement parses the structured refusal on a non-zero exit
# ---------------------------------------------------------------------------


def test_invoke_implement_parses_non_zero_report_when_requested() -> None:
    """``parse_on_failure=True`` returns the JSON report on rc != 0."""
    stdout = json.dumps(_structured_refusal())
    completed = subprocess.CompletedProcess(
        args=["implement.py", "start", CHILD_ID, "--json"],
        returncode=2,
        stdout=stdout,
        stderr="",
    )
    with (
        patch.object(
            implement, "_get_repo_root", return_value="/tmp/repo"
        ),
        patch.object(implement, "_resolve_test_timeout", return_value=60),
        patch.object(implement.subprocess, "run", return_value=completed),
    ):
        parsed = implement._invoke_implement(
            "start", CHILD_ID, parse_on_failure=True
        )
        generic = implement._invoke_implement("start", CHILD_ID)

    assert parsed["stop_reason"] == "operator-action-required"
    assert parsed["operator_action"]["paths"] == [REFUSED_PATH]
    assert generic is None, "the None sentinel stays for callers that gate on it"


# ---------------------------------------------------------------------------
# AC2/AC3/AC4: phase_parent maps the refusal to a structured stop + comment
# ---------------------------------------------------------------------------


def _run_phase_parent(invoke_result=None, invoke_mock=None):
    """Run ``phase_parent`` against a parent with one startable child.

    Returns the report, the wl comment calls and the ``_invoke_implement``
    mock (when the caller supplied one).
    """
    def _default_invoke(action, work_item_id, **_kwargs):
        if action == "start":
            result = invoke_result()
            return dict(result) if isinstance(result, dict) else result
        raise AssertionError(f"unexpected subprocess action {action}")

    comments: list[tuple[str, str]] = []

    def _fake_comment(work_item_id, comment, *args, **kwargs):
        comments.append((work_item_id, comment))
        return True

    invoker = invoke_mock or _default_invoke
    with (
        mock.patch.object(
            implement, "is_code_freeze_active", return_value=False
        ),
        mock.patch.object(
            implement,
            "wl_show",
            side_effect=lambda wid, *a, **k: dict(
                {PARENT_ID: _epic(), CHILD_ID: _child()}.get(wid, {})
            ),
        ),
        mock.patch.object(
            implement, "wl_show_children", return_value=[_child()]
        ),
        mock.patch.object(implement, "wl_dep_blockers", return_value=[]),
        mock.patch.object(
            implement,
            "_outbound_gate",
            return_value={
                "blocked": False,
                "blockers": [],
                "coordination_blockers": [],
            },
        ),
        mock.patch.object(implement, "_discover_worktree", return_value=""),
        mock.patch.object(
            implement, "_invoke_implement", side_effect=invoker
        ),
        mock.patch.object(
            implement.StatusLifecycle, "update_status", return_value={}
        ),
        mock.patch.object(
            implement, "wl_add_comment", side_effect=_fake_comment
        ),
    ):
        report = implement.phase_parent(PARENT_ID, json_output=True)
    return report, comments


def test_phase_parent_forwards_structured_stop_without_failed_child() -> None:
    """A structured start refusal becomes stop_reason ≠ failed_child."""
    report, comments = _run_phase_parent(
        invoke_result=_structured_refusal
    )

    assert report["success"] is False
    assert report["stop_reason"] == "operator-action-required"
    assert report["operator_action"]["reason"]
    assert report["operator_action"]["paths"] == [REFUSED_PATH]
    assert "failed_child" not in report
    assert "start_failed" not in report
    assert [wid for wid, _ in comments] == [PARENT_ID]


def test_phase_parent_comments_the_reason_and_paths_on_the_parent_epic() -> None:
    """AC3: the parent epic records the child, reason and offending paths."""
    _, comments = _run_phase_parent(invoke_result=_structured_refusal)

    assert len(comments) == 1
    parent_id, comment = comments[0]
    assert parent_id == PARENT_ID
    assert CHILD_ID in comment
    assert REFUSED_PATH in comment
    assert _structured_refusal()["operator_action"]["reason"] in comment
    for choice in ("commit", "stash", "revert", "abort"):
        assert choice in comment


def test_phase_parent_start_invocation_parses_on_failure() -> None:
    """AC4: the ``start`` subprocess result is parsed even when rc != 0."""
    calls: list[tuple[str, str, dict]] = []

    def _recording_invoke(action, work_item_id, **kwargs):
        calls.append((action, work_item_id, kwargs))
        if action == "start":
            return _structured_refusal()
        raise AssertionError(f"unexpected subprocess action {action}")

    _run_phase_parent(invoke_mock=_recording_invoke)

    start_calls = [
        (wid, kwargs) for action, wid, kwargs in calls if action == "start"
    ]
    assert [wid for wid, _ in start_calls] == [CHILD_ID]
    assert start_calls[0][1].get("parse_on_failure") is True


def test_genuine_start_failure_keeps_start_failed_not_stop_reason() -> None:
    """A None start result remains the generic failed_start path (AC2)."""
    report, _ = _run_phase_parent(invoke_result=lambda: None)

    assert report["success"] is False
    assert report["start_failed"] is True
    assert "stop_reason" not in report
    assert "operator_action" not in report


# ---------------------------------------------------------------------------
# AC2: phase_drive distinguishes the structured stop from failed_child
# ---------------------------------------------------------------------------


def _run_phase_drive(parent_report: dict):
    spawn_calls: list = []

    def _spawn(*args, **kwargs):
        spawn_calls.append((args, kwargs))
        return {"success": True, "returncode": 0, "reason": ""}

    with (
        mock.patch.object(
            implement,
            "wl_show",
            side_effect=lambda wid, *a, **k: dict(
                {PARENT_ID: _epic(), CHILD_ID: _child()}.get(wid, {})
            ),
        ),
        mock.patch.object(
            implement, "wl_show_children", return_value=[_child()]
        ),
        mock.patch.object(implement, "wl_dep_blockers", return_value=[]),
        mock.patch.object(implement, "_discover_worktree", return_value=""),
        mock.patch.object(implement, "wl_add_comment", return_value=True),
        mock.patch.object(
            implement, "_sweep_terminal_child_worktrees"
        ),
    ):
        report = implement.phase_drive(
            PARENT_ID,
            parent_runner=lambda *a, **k: dict(parent_report),
            spawn_session=_spawn,
        )
    return report, spawn_calls


def test_phase_drive_reports_structured_stop_without_failed_child() -> None:
    parent_report = {
        "success": False,
        "next_child": CHILD_ID,
        "message": _refusal_message(),
        "stop_reason": "operator-action-required",
        "operator_action": _structured_refusal()["operator_action"],
        "children_processed": [],
    }

    report, spawns = _run_phase_drive(parent_report)

    assert report["stop_reason"] == "operator-action-required"
    assert report["operator_action"] == _structured_refusal()[
        "operator_action"
    ]
    assert "failed_child" not in report
    assert report["parent_advanced"] is False
    assert report["sessions_spawned"] == 0
    assert spawns == []


def test_phase_drive_still_sets_failed_child_for_genuine_failure() -> None:
    parent_report = {
        "success": False,
        "next_child": CHILD_ID,
        "message": f"Failed to start child {CHILD_ID}",
        "start_failed": True,
        "children_processed": [],
    }

    report, _ = _run_phase_drive(parent_report)

    assert report["failed_child"] == CHILD_ID
    assert "stop_reason" not in report
    assert "operator_action" not in report


# ---------------------------------------------------------------------------
# AC6: docs pin the vocabulary
# ---------------------------------------------------------------------------


def test_docs_record_stop_vocabulary_and_operator_action() -> None:
    reference = (
        REPO_ROOT / "docs" / "dev" / "implement-skill-reference.md"
    ).read_text(encoding="utf-8")
    isolation = (
        REPO_ROOT / "docs" / "dev" / "worktree-isolation.md"
    ).read_text(encoding="utf-8")

    for token in ("stop_reason", "operator-action-required", "failed_child"):
        assert token in reference, f"{token} missing from reference doc"
    for token in (
        "operator_action",
        "stop_reason",
        "remediation",
        "paths",
    ):
        assert token in isolation, f"{token} missing from worktree-isolation doc"


# ---------------------------------------------------------------------------
# SA-0MX61J2I200314BB: continuation past a non-dependency start refusal
# ---------------------------------------------------------------------------

REFUSED_ID = "SA-REFUSEDCHILD"
NEXT_ID = "SA-NEXTCHILD"
DEPENDANT_ID = "SA-DEPENDANTCHILD"
OTHER_ID = "SA-OTHERCHILD"
TERMINAL_DEP_ID = "SA-TERMINALDEP"


def _make_child(cid: str, sort_index: int, status: str = "open") -> dict:
    return {
        "id": cid,
        "title": f"Child {cid}",
        "status": status,
        "stage": "intake_complete",
        "parentId": PARENT_ID,
        "assignee": "",
        "sortIndex": sort_index,
        "description": "no key files section",
    }


def _refusal_for(cid: str) -> dict:
    report = _structured_refusal()
    report["work_item_id"] = cid
    return report


def _start_success(cid: str) -> dict:
    return {
        "phase": "start",
        "work_item_id": cid,
        "success": True,
        "worktree_path": f"/tmp/worktrees/{cid}",
        "branch": f"wl-{cid}",
    }


def _run_phase_parent_multi(
    children: list[dict],
    blockers: dict[str, list[dict]],
    start_results: dict[str, dict],
):
    """Run ``phase_parent`` over *children* with a scripted child ``start``.

    ``blockers`` and ``start_results`` are keyed by child id (the
    ``wl_dep_blockers`` edges and the ``start`` subprocess report).
    Returns ``(report, start_calls, comments)``.
    """
    start_calls: list[str] = []
    comments: list[tuple[str, str]] = []
    by_id = {PARENT_ID: _epic(), **{c["id"]: c for c in children}}

    def _invoke(action, work_item_id, **_kwargs):
        if action == "start":
            start_calls.append(work_item_id)
            result = start_results.get(work_item_id)
            return dict(result) if isinstance(result, dict) else result
        raise AssertionError(f"unexpected subprocess action {action}")

    def _fake_comment(work_item_id, comment, *args, **kwargs):
        comments.append((work_item_id, comment))
        return True

    with (
        mock.patch.object(
            implement, "is_code_freeze_active", return_value=False
        ),
        mock.patch.object(
            implement,
            "wl_show",
            side_effect=lambda wid, *a, **k: dict(by_id.get(wid, {})),
        ),
        mock.patch.object(
            implement, "wl_show_children", return_value=children
        ),
        mock.patch.object(
            implement,
            "wl_dep_blockers",
            side_effect=lambda wid, *a, **k: list(blockers.get(wid, [])),
        ),
        mock.patch.object(
            implement,
            "_outbound_gate",
            return_value={
                "blocked": False,
                "blockers": [],
                "coordination_blockers": [],
            },
        ),
        mock.patch.object(implement, "_discover_worktree", return_value=""),
        mock.patch.object(
            implement, "_invoke_implement", side_effect=_invoke
        ),
        mock.patch.object(
            implement.StatusLifecycle, "update_status", return_value={}
        ),
        mock.patch.object(
            implement, "wl_add_comment", side_effect=_fake_comment
        ),
    ):
        report = implement.phase_parent(PARENT_ID, json_output=True)
    return report, start_calls, comments


def test_phase_parent_continues_to_next_startable_child_after_refusal() -> None:
    """AC1: a refusal with no dependants does not end the chain."""
    refused = _make_child(REFUSED_ID, 1)
    nxt = _make_child(NEXT_ID, 2)

    report, start_calls, _ = _run_phase_parent_multi(
        [refused, nxt],
        {},
        {
            REFUSED_ID: _refusal_for(REFUSED_ID),
            NEXT_ID: _start_success(NEXT_ID),
        },
    )

    assert report["success"] is True
    assert report["next_child"] == NEXT_ID
    assert report["worktree_path"] == f"/tmp/worktrees/{NEXT_ID}"
    assert "stop_reason" not in report
    assert start_calls == [REFUSED_ID, NEXT_ID], (
        "the refused child is attempted once and the next startable child "
        "is started"
    )
    assert [entry["id"] for entry in report["refused_children"]] == [
        REFUSED_ID
    ]
    assert any(
        entry["id"] == REFUSED_ID and entry["action"] == "start-refused"
        for entry in report["children_processed"]
    ), "the skipped refusal must stay visible in children_processed"


def test_phase_parent_stops_when_refused_child_gates_a_dependant() -> None:
    """AC2: a refusal that blocks a dependant stops the chain (no skip)."""
    refused = _make_child(REFUSED_ID, 1)
    dependant = _make_child(DEPENDANT_ID, 2)
    independent = _make_child(OTHER_ID, 3)
    blockers = {
        DEPENDANT_ID: [{"id": REFUSED_ID, "status": "open"}],
    }

    report, start_calls, comments = _run_phase_parent_multi(
        [refused, dependant, independent],
        blockers,
        {REFUSED_ID: _refusal_for(REFUSED_ID)},
    )

    assert report["success"] is False
    assert report["stop_reason"] == "operator-action-required"
    assert report["operator_action"]["paths"] == [REFUSED_PATH]
    assert report["blocking_dependants"] == [DEPENDANT_ID]
    assert report["next_child"] == REFUSED_ID
    assert "failed_child" not in report
    # The chain stops: neither the dependant nor the independent sibling
    # is started.
    assert start_calls == [REFUSED_ID]
    assert [wid for wid, _ in comments] == [PARENT_ID]
    assert DEPENDANT_ID in report["message"]


def test_phase_parent_stops_if_same_child_refused_again_in_same_invocation(
) -> None:
    """Bounded loop: a repeat refusal of the same child stops the chain."""
    refused = _make_child(REFUSED_ID, 1)
    nxt = _make_child(NEXT_ID, 2)
    with mock.patch.object(
        implement,
        "_resolve_implementation_order",
        return_value=([refused, refused, nxt], None),
    ):
        report, start_calls, _ = _run_phase_parent_multi(
            [refused, nxt],
            {},
            {
                REFUSED_ID: _refusal_for(REFUSED_ID),
                NEXT_ID: _start_success(NEXT_ID),
            },
        )

    assert report["success"] is False
    assert report["stop_reason"] == "operator-action-required"
    assert report["next_child"] == REFUSED_ID
    assert "failed_child" not in report
    assert start_calls == [REFUSED_ID, REFUSED_ID]
    assert "refused again" in report["message"]


def test_dependants_reuse_outbound_edges_and_ignore_terminal_children() -> None:
    """AC3: the dependant check reads the existing outbound edges only."""
    blockers_map = {
        REFUSED_ID: [],
        DEPENDANT_ID: [{"id": REFUSED_ID, "status": "open"}],
        OTHER_ID: [{"id": "SA-EXTERNALBLOCKER", "status": "open"}],
        TERMINAL_DEP_ID: [{"id": REFUSED_ID, "status": "completed"}],
    }

    assert implement._refused_child_dependants(
        REFUSED_ID, blockers_map, terminal_ids={TERMINAL_DEP_ID}
    ) == [DEPENDANT_ID]


def test_phase_drive_forwards_skipped_refusal_and_spawns_next_child() -> None:
    """AC1 at the drive seam: the chain continues and names the refusal."""
    refused_entry = {
        "id": REFUSED_ID,
        "title": f"Child {REFUSED_ID}",
        "action": "start-refused",
        "status": "open",
        "operator_action": _structured_refusal()["operator_action"],
    }
    children = [
        _make_child(REFUSED_ID, 1),
        _make_child(NEXT_ID, 2),
    ]
    parent_reports = [
        {
            "success": True,
            "next_child": NEXT_ID,
            "worktree_path": f"/tmp/worktrees/{NEXT_ID}",
            "branch": f"wl-{NEXT_ID}",
            "children_processed": [refused_entry],
            "refused_children": [refused_entry],
            "message": f"Started child {NEXT_ID}.",
        },
        {
            "success": True,
            "parent_advanced": True,
            "message": "advanced",
            "children_processed": [],
        },
    ]
    spawned: list[str] = []

    def _fake_spawner(child_id, worktree_path, timeout, env):
        spawned.append(child_id)
        return {"success": True, "returncode": 0, "reason": ""}

    by_id = {PARENT_ID: _epic(), **{c["id"]: c for c in children}}
    with (
        mock.patch.object(
            implement,
            "wl_show",
            side_effect=lambda wid, *a, **k: dict(by_id.get(wid, {})),
        ),
        mock.patch.object(
            implement, "wl_show_children", return_value=children
        ),
        mock.patch.object(implement, "wl_dep_blockers", return_value=[]),
        mock.patch.object(implement, "_discover_worktree", return_value=""),
        mock.patch.object(implement, "wl_add_comment", return_value=True),
        mock.patch.object(
            implement, "_sweep_terminal_child_worktrees"
        ),
    ):
        report = implement.phase_drive(
            PARENT_ID,
            parent_runner=lambda *a, **k: dict(parent_reports.pop(0)),
            spawn_session=_fake_spawner,
        )

    assert report["success"] is True
    assert report["parent_advanced"] is True
    assert spawned == [NEXT_ID]
    assert report["sessions_spawned"] == 1
    assert [entry["id"] for entry in report["refused_children"]] == [
        REFUSED_ID
    ]
    assert (
        report["refused_children"][0]["operator_action"]["paths"]
        == [REFUSED_PATH]
    )


def test_phase_drive_forwards_blocking_dependants_on_structured_stop() -> None:
    """AC2 at the drive seam: the structured stop names the dependant."""
    parent_report = {
        "success": False,
        "next_child": REFUSED_ID,
        "message": _refusal_message(),
        "stop_reason": "operator-action-required",
        "operator_action": _structured_refusal()["operator_action"],
        "blocking_dependants": [DEPENDANT_ID],
        "children_processed": [],
    }

    report, spawns = _run_phase_drive(parent_report)

    assert report["stop_reason"] == "operator-action-required"
    assert report["blocking_dependants"] == [DEPENDANT_ID]
    assert "failed_child" not in report
    assert report["parent_advanced"] is False
    assert spawns == []
