"""Generated coverage stubs are excluded from parent advancement.

Contract (WL-0MXORV0IA003PTAU, parent epic WL-0MXMHJ50U009D4KH AC3):

The AC coverage review (``skill/shared/tree_coverage.py``) tags every
auto-created ``Close coverage gap:`` stub with ``coverage-stub`` and exposes
``is_coverage_stub_child(child)``. The ``implement.py`` parent phase must treat
those stubs as generated, non-planned children:

- a coverage-stub child is never counted in the terminal-child accounting that
  drives "all children terminal => advance the parent";
- a parent whose only direct children are coverage stubs is NOT advanced;
- a parent whose real (non-stub) children are terminal still advances, with the
  excluded stubs reported separately (``stub_children``) and named separately in
  the summary comment;
- ``_classify_child`` / ``_next_child_to_implement`` report a stub as excluded
  and never start it;
- stub identity is the ``coverage-stub`` tag and is status-independent.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (str(REPO_ROOT), str(_SKILLS_ROOT)):
    if _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)

from shared.tree_coverage import COVERAGE_STUB_TAG

from skill.implement.scripts import implement

PARENT_ID = "SA-PARENT0000000001"
STUB_ID = "SA-STUB000000000002"
STUB2_ID = "SA-STUB000000000003"
REAL_ID = "SA-REAL000000000004"
REAL2_ID = "SA-REAL000000000005"


def _item(
    item_id: str,
    *,
    status: str = "open",
    tags: list[str] | None = None,
    title: str = "",
    deleted_by: str = "",
) -> dict:
    """A child work-item dict in the shape ``wl show --children`` yields."""
    return {
        "id": item_id,
        "title": title or f"Item {item_id}",
        "status": status,
        "stage": "intake_complete",
        "parentId": PARENT_ID,
        "assignee": "",
        "priority": "high",
        "sortIndex": 1000,
        "deletedBy": deleted_by,
        "tags": list(tags or []),
    }


def _stub(item_id: str = STUB_ID, **kwargs) -> dict:
    return _item(
        item_id,
        title="Close coverage gap: parent criterion",
        tags=[COVERAGE_STUB_TAG],
        **kwargs,
    )


def _real(item_id: str = REAL_ID, **kwargs) -> dict:
    return _item(item_id, **kwargs)


def _parent() -> dict:
    return {
        "id": PARENT_ID,
        "title": "Parent",
        "status": "in-progress",
        "stage": "plan_complete",
    }


def _run_parent(children: list[dict]) -> dict:
    """Run ``phase_parent`` with mocked wl / start / finish plumbing."""
    calls: dict = {
        "update_status": [], "phase_start": [], "comments": [],
    }

    def fake_phase_start(child_id, **kwargs):
        calls["phase_start"].append(child_id)
        return {
            "success": True,
            "work_item_id": child_id,
            "worktree_path": f"/wt/{child_id}",
            "branch": f"wl-{child_id}",
            "message": "Worktree created",
        }

    def fake_invoke(action, child_id, **kwargs):
        if action == "start":
            return fake_phase_start(child_id, **kwargs)
        if action == "finish":
            return {"success": True, "work_item_id": child_id}
        raise AssertionError(f"unexpected action {action}")

    def fake_update_status(work_item_id, status, stage=None, assignee=None, **kwargs):
        calls["update_status"].append((work_item_id, status, stage, assignee))
        return {"success": True,
                "workItem": {"id": work_item_id, "status": status}}

    def fake_add_comment(work_item_id, comment):
        calls["comments"].append((work_item_id, comment))
        return True

    with (
        mock.patch.object(implement, "wl_show", return_value=_parent()),
        mock.patch.object(
            implement, "wl_show_children", return_value=list(children)
        ),
        mock.patch.object(implement, "wl_dep_blockers", return_value=[]),
        mock.patch.object(implement, "phase_start", side_effect=fake_phase_start),
        mock.patch.object(
            implement, "_invoke_implement", side_effect=fake_invoke
        ),
        mock.patch.object(implement, "_discover_worktree", return_value=None),
        mock.patch.object(implement, "_has_worktree_changes", return_value=False),
        mock.patch.object(
            implement.StatusLifecycle,
            "update_status",
            side_effect=fake_update_status,
        ),
        mock.patch.object(implement, "wl_add_comment", side_effect=fake_add_comment),
        mock.patch.object(implement, "is_code_freeze_active", return_value=False),
    ):
        report = implement.phase_parent(PARENT_ID, json_output=True)
    report["_calls"] = calls
    return report


class TestStubClassification:
    def test_stub_is_classified_as_excluded_for_every_status(self):
        for status, deleted_by in (
            ("open", ""),
            ("in_progress", ""),
            ("in_review", ""),
            ("completed", ""),
            ("open", "operator"),
        ):
            stub = _stub(status=status, deleted_by=deleted_by)
            assert (
                implement._classify_child(stub, [], [stub])
                == implement.ACTION_SKIP_COVERAGE_STUB
            ), status

    def test_real_child_is_still_classified_normally(self):
        real = _real()
        assert implement._classify_child(real, [], [real]) == "implement"
        terminal = _real(status="completed")
        assert (
            implement._classify_child(terminal, [], [terminal])
            == "skip-terminal"
        )

    def test_next_child_to_implement_skips_a_stub(self):
        stub = _stub()
        assert implement._next_child_to_implement([stub], {}) is None
        real = _real()
        assert implement._next_child_to_implement([stub, real], {}) is real

    def test_stub_is_not_terminal_for_dependency_accounting(self):
        """A terminal stub must not satisfy a real child's blocker edge."""
        stub = _stub(status="completed")
        real = _real(status="open")
        assert implement._is_terminal_child(stub) is True
        blockers = {REAL_ID: [{"id": STUB_ID, "direction": "depends-on"}]}
        assert (
            implement._next_child_to_implement([stub, real], blockers)
            is None
        )


class TestStubOnlyParentNeverAdvances:
    def test_stub_only_children_do_not_advance_parent(self):
        children = [
            _stub(STUB_ID, status="open"),
            _stub(STUB2_ID, status="in_review"),
        ]
        report = _run_parent(children)

        assert report["success"] is True
        assert not report.get("parent_advanced")
        assert report["_calls"]["update_status"] == []
        assert report["_calls"]["phase_start"] == []
        assert {s["id"] for s in report.get("stub_children", [])} == {
            STUB_ID, STUB2_ID,
        }
        assert "planned or replaced" in report.get("message", "")

    def test_stub_only_children_are_reported_with_reason(self):
        report = _run_parent([_stub(STUB_ID, status="open")])
        stubs = report.get("stub_children", [])
        assert len(stubs) == 1
        assert stubs[0]["id"] == STUB_ID
        assert "coverage stub" in stubs[0]["reason"]

    def test_stub_only_rerun_is_idempotent(self):
        children = [_stub(STUB_ID, status="open")]
        first = _run_parent(children)
        second = _run_parent(children)
        assert first["_calls"]["update_status"] == []
        assert second["_calls"]["update_status"] == []
        assert first["_calls"]["phase_start"] == []
        assert second["_calls"]["phase_start"] == []


class TestRealChildrenStillAdvance:
    def test_terminal_real_children_advance_with_stub_named_separately(self):
        children = [
            _real(REAL_ID, status="completed"),
            _real(REAL2_ID, status="in_review"),
            _stub(STUB_ID, status="open"),
        ]
        report = _run_parent(children)

        assert report["success"] is True
        assert report.get("parent_advanced") is True
        assert report["_calls"]["update_status"] == [
            (PARENT_ID, "completed", "in_review", "")
        ]
        assert report["_calls"]["phase_start"] == []
        assert {s["id"] for s in report.get("stub_children", [])} == {STUB_ID}
        summary = report["_calls"]["comments"][0][1]
        assert "Generated coverage stubs" in summary
        assert STUB_ID in summary
        # The stub is reported in its own section, after the real children.
        stub_section = summary.split("Generated coverage stubs", 1)[1]
        assert STUB_ID in stub_section
        assert REAL_ID not in stub_section

    def test_terminal_real_children_without_stubs_still_advance(self):
        report = _run_parent([_real(REAL_ID, status="completed")])
        assert report.get("parent_advanced") is True
        assert report["_calls"]["update_status"] == [
            (PARENT_ID, "completed", "in_review", "")
        ]
        assert "stub_children" not in report

    def test_open_stub_does_not_hold_back_a_real_child(self):
        children = [
            _stub(STUB_ID, status="open"),
            _real(REAL_ID, status="open"),
        ]
        report = _run_parent(children)
        assert report["success"] is True
        assert not report.get("parent_advanced")
        assert report["next_child"] == REAL_ID
        assert report["_calls"]["phase_start"] == [REAL_ID]

    def test_stub_status_is_ignored_for_advancement(self):
        children = [
            _real(REAL_ID, status="completed"),
            _stub(STUB_ID, status="in_review"),
        ]
        report = _run_parent(children)
        assert report.get("parent_advanced") is True


class TestDriveReportNamesStubs:
    def test_drive_report_carries_stub_children(self):
        stub_summary = [{
            "id": STUB_ID,
            "title": "Close coverage gap: parent criterion",
            "reason": "generated coverage stub (coverage-stub tag); not planned work",
        }]
        parent_report = {
            "success": True,
            "parent_advanced": False,
            "stub_children": stub_summary,
            "message": "Only coverage stubs exist; parent not advanced.",
            "children_processed": [],
        }

        with (
            mock.patch.object(implement, "wl_show", return_value=_parent()),
            mock.patch.object(
                implement, "wl_show_children", return_value=[_stub(STUB_ID)]
            ),
            mock.patch.object(implement, "wl_add_comment", return_value=True),
            mock.patch.object(implement, "_sweep_terminal_child_worktrees"),
        ):
            report = implement.phase_drive(
                PARENT_ID,
                parent_runner=lambda *a, **k: dict(parent_report),
                spawn_session=lambda *a, **k: {
                    "success": True, "returncode": 0, "reason": "",
                },
            )

        assert report.get("stub_children") == stub_summary
        assert not report.get("parent_advanced")
