"""Regression tests: ``implement.py phase_start`` auto-implements eligible blockers.

Contract (SA-0MX28JO3W008UU4K, V2 leaf path):

- AC1: a leaf ``start`` on X whose same-repo non-terminal blocker B is
  eligible starts B first (depth-first over B's own blockers) and reports the
  recursion so X resumes without a separate operator command.
- AC2: a blocker that is not ``plan_complete`` is planned first through the
  existing plan subprocess; a planning failure stops recursion with a
  machine-readable ``blocked_auto_implement`` (id + reason).
- AC3: an ineligible blocker (hold, cross-repo prose, Code Freeze, ...) stops
  with ``blocked_auto_implement`` (id + reason) and fails closed — no claim,
  no worktree on the target. Cross-project dependency edges remain coordination
  notes and never gate.
- AC5: provenance — the target gets a comment linking the blocker id and
  outcome; once the blocker reaches a terminal stage the original blocking
  edge is re-validated and the target starts normally.
- AC6: the JSON report carries ``auto_implemented``,
  ``blocked_auto_implement`` and ``resumed_item``.
- AC7: ``IMPLEMENT_NO_AUTO_BLOCKERS=1`` disables the recursion and retains the
  legacy manual ``blocked`` report.

The tests stub only the external boundaries of ``phase_start`` (``wl``,
subprocess ``_invoke_implement``, git, signals, state file) — the same
convention as ``test_phase_start_outbound_gate.py``.
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement

TARGET = "SA-TARGET01"
B1 = "SA-BLOCK001"
B2 = "SA-BLOCK002"
EXT = "OSL-EXT0001"


def _item(
    work_item_id: str,
    *,
    status: str = "open",
    stage: str = "plan_complete",
    assignee: str = "",
    priority: str = "high",
    created_at: str = "2026-01-01T00:00:00.000Z",
) -> dict:
    return {
        "id": work_item_id,
        "title": f"Item {work_item_id}",
        "status": status,
        "stage": stage,
        "assignee": assignee,
        "priority": priority,
        "createdAt": created_at,
        "updatedAt": created_at,
        "deletedBy": "",
        "needsProducerReview": False,
        "description": "",
        "risk": "Medium",
        "effort": "Small",
    }


def _edge(work_item_id: str, status: str = "open") -> dict:
    """A dependency-edge entry as returned by ``wl dep list`` outbound."""
    return {
        "id": work_item_id,
        "title": f"Blocker {work_item_id}",
        "status": status,
        "priority": "high",
        "direction": "depends-on",
    }


def _clean_stash_result() -> dict:
    return {
        "total_stashes": 0,
        "orphaned_stashes": [],
        "matched_stashes": [],
        "has_orphaned": False,
        "warning": None,
    }


class _AcquiredLock:
    """A per-child lock stub that always grants ownership."""

    token = "test-token"

    def acquire(self):
        return MagicMock(
            acquired=True, reentrant=False, reclaimed=None, held_by=None,
            path=None,
        )

    def release(self):
        return None


@pytest.fixture(autouse=True)
def _neutralise_ambient_implement_env(monkeypatch):
    """Keep the matrix hermetic against a driven host session."""
    monkeypatch.delenv("IMPLEMENT_DRIVE_ACTIVE", raising=False)
    monkeypatch.delenv("IMPLEMENT_NO_AUTO_BLOCKERS", raising=False)
    monkeypatch.delenv("IMPLEMENT_KEEP_WORKTREE", raising=False)
    monkeypatch.delenv("IMPLEMENT_AGENT_NAME", raising=False)


class _Harness:
    """Stubbed external boundaries for one ``phase_start`` call."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.edges: dict[str, list[dict]] = {}
        self.invocations: list[tuple[str, str]] = []
        self.starts: list[str] = []
        self.plans: list[str] = []
        self.comments: list[tuple[str, str]] = []
        self.worktree_adds: list[str] = []
        self.fail_start: dict[str, str] = {}
        self.fail_plan: dict[str, tuple[str, str]] = {}
        self.fail_complete: dict[str, tuple[str, str]] = {}
        self.completed: list[str] = []
        self.sessions: list[tuple[str, str]] = []
        self.released_claims: list[str] = []
        self.lifecycle = MagicMock()
        self.worktrees: dict[str, str] = {}

    # -- worklog boundary ---------------------------------------------------

    def show(self, work_item_id: str, *args, **kwargs) -> dict:
        item = self.items.get(work_item_id)
        return dict(item) if item is not None else {}

    def dep_blockers(self, work_item_id: str, *args, **kwargs) -> list[dict]:
        edges = []
        for edge in self.edges.get(work_item_id, []):
            entry = dict(edge)
            item = self.items.get(str(edge.get("id", "")))
            if item is not None:
                # ``wl dep list`` reports the blocker's live status.
                entry["status"] = item.get("status", "open")
            edges.append(entry)
        return edges

    def add_comment(self, work_item_id: str, comment: str, **kwargs) -> bool:
        self.comments.append((work_item_id, comment))
        return True

    # -- subprocess boundary ------------------------------------------------

    def invoke(self, action, work_item_id, **kwargs):
        self.invocations.append((action, work_item_id))
        if action == "plan":
            return self._plan(work_item_id)
        if action == "start":
            return self._start(work_item_id)
        return {"success": True, "work_item_id": work_item_id}

    def _plan(self, work_item_id: str) -> dict:
        self.plans.append(work_item_id)
        failure = self.fail_plan.get(work_item_id)
        if failure is not None:
            reason, message = failure
            return {
                "success": False,
                "work_item_id": work_item_id,
                "reason": reason,
                "message": message,
            }
        item = self.items.setdefault(work_item_id, _item(work_item_id))
        item["stage"] = "plan_complete"
        return {"success": True, "work_item_id": work_item_id}

    def _start(self, work_item_id: str) -> dict:
        self.starts.append(work_item_id)
        failure = self.fail_start.get(work_item_id)
        if failure is not None:
            return {
                "success": False,
                "work_item_id": work_item_id,
                "message": failure,
            }
        item = self.items.setdefault(work_item_id, _item(work_item_id))
        item["status"] = "in-progress"
        path = f"/tmp/wt/{work_item_id}"
        self.worktrees[work_item_id] = path
        return {
            "success": True,
            "work_item_id": work_item_id,
            "worktree_path": path,
            "branch": f"wl-{work_item_id}",
            "message": "Worktree created",
        }

    def _release(self, work_item_id: str) -> dict:
        self.released_claims.append(work_item_id)
        return {"released": False, "reason": "no claim"}

    # -- blocker session boundary (V5) --------------------------------------

    def complete_auto_blocker(
        self, blocker_id: str, worktree_path: str, *, verbose: bool = False
    ) -> dict:
        """Simulate the blocker's implementer session running to completion."""
        self.completed.append(blocker_id)
        self.sessions.append((blocker_id, worktree_path))
        item = self.items.setdefault(blocker_id, _item(blocker_id))
        failure = self.fail_complete.get(blocker_id)
        if failure is not None:
            reason, detail = failure
            item["status"] = "open"
            item["assignee"] = ""
            return {
                "success": False,
                "reason": reason,
                "detail": detail,
                "session": {"success": False, "reason": detail},
                "claim_release": {"released": True, "reason": detail},
            }
        item["status"] = "completed"
        item["stage"] = "in_review"
        item["assignee"] = ""
        return {
            "success": True,
            "reason": "",
            "detail": "",
            "session": {"success": True, "reason": ""},
            "worktree_cleanup": {"removed": True},
        }

    # -- patch context ------------------------------------------------------

    @contextlib.contextmanager
    def patched(self):
        worktree_add = MagicMock(return_value=True)
        worktree_add.side_effect = (
            lambda *a, **k: self.worktree_adds.append(
                k.get("path") or (a[1] if len(a) > 1 else "created")
            ) or True
        )
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch.object(implement, "is_code_freeze_active", return_value=False)
            )
            stack.enter_context(
                patch.object(implement, "wl_dep_blockers", side_effect=self.dep_blockers)
            )
            stack.enter_context(
                patch.object(
                    implement, "_current_checkout_is_linked_worktree", return_value=False
                )
            )
            stack.enter_context(patch.object(implement, "git_status", return_value="## dev\n"))
            stack.enter_context(
                patch.object(implement, "git_has_dirty_files", return_value=False)
            )
            stack.enter_context(
                patch.object(
                    implement, "check_orphaned_stashes",
                    return_value=_clean_stash_result(),
                )
            )
            stack.enter_context(patch.object(implement, "wl_show", side_effect=self.show))
            stack.enter_context(
                patch.object(
                    implement,
                    "_check_and_evaluate_risk_effort",
                    return_value={
                        "success": True,
                        "estimates_provided": True,
                        "risk": "Medium",
                        "effort": "Small",
                    },
                )
            )
            stack.enter_context(
                patch.object(implement, "_get_repo_root", return_value="/tmp/repo")
            )
            stack.enter_context(
                patch.object(
                    implement, "_sync_parent_branch",
                    return_value={"method": "skipped", "success": True},
                )
            )
            stack.enter_context(patch.object(implement, "_is_worktree", return_value=False))
            stack.enter_context(
                patch.object(implement, "_new_child_lock", side_effect=lambda _id: _AcquiredLock())
            )
            stack.enter_context(patch.object(implement, "git_worktree_add", worktree_add))
            stack.enter_context(
                patch.object(implement, "_ensure_node_modules_symlink", return_value=True)
            )
            stack.enter_context(
                patch.object(
                    implement, "_ensure_nested_node_modules_symlinks", return_value=0
                )
            )
            stack.enter_context(
                patch.object(implement, "_ensure_submodules", return_value=True)
            )
            stack.enter_context(patch.object(implement, "_store_signal_globals"))
            stack.enter_context(patch.object(implement, "_register_signal_handlers"))
            stack.enter_context(patch.object(implement, "write_state"))
            stack.enter_context(
                patch.object(implement, "wl_add_comment", side_effect=self.add_comment)
            )
            stack.enter_context(patch.object(implement, "StatusLifecycle", self.lifecycle))
            stack.enter_context(
                patch.object(
                    implement,
                    "worktree_path_for",
                    side_effect=lambda wid, *a, **k: f"/tmp/wt/{wid}",
                )
            )
            stack.enter_context(
                patch.object(implement, "_invoke_implement", side_effect=self.invoke)
            )
            stack.enter_context(
                patch.object(
                    implement,
                    "_complete_auto_blocker",
                    side_effect=self.complete_auto_blocker,
                )
            )
            stack.enter_context(
                patch.object(
                    implement,
                    "_release_orphaned_child_claim",
                    side_effect=self._release,
                )
            )
            yield self

    # -- helpers ------------------------------------------------------------

    def comments_on(self, work_item_id: str) -> list[str]:
        return [body for wid, body in self.comments if wid == work_item_id]

    def start_target(self) -> dict:
        return implement.phase_start(TARGET, json_output=True)


# ===========================================================================
# AC1: eligible blocker is started first; the target is not claimed yet
# ===========================================================================


class TestEligibleBlockerRecursion:
    def test_eligible_blocker_is_auto_implemented_and_target_resumed(self):
        """V5 (parent AC1): one ``start`` on a blocked target implements the
        eligible blocker to a terminal stage and then claims and sets up the
        target in the same invocation — no separate operator command."""
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1)
        harness.edges[TARGET] = [_edge(B1)]

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is True, report
        assert report["resumed_item"] == TARGET
        assert report.get("blocked_auto_implement") is None
        assert report.get("blocked") is not True

        # The blocker was started, carried to a terminal stage by its own
        # implementer session, and the target resumed afterwards.
        assert harness.starts == [B1]
        assert harness.plans == []
        assert harness.completed == [B1]
        assert harness.sessions == [(B1, f"/tmp/wt/{B1}")]
        entries = report["auto_implemented"]
        assert [entry["id"] for entry in entries] == [B1]
        assert entries[0]["outcome"] == "completed"
        assert entries[0]["worktree_path"] == f"/tmp/wt/{B1}"
        assert entries[0]["branch"] == f"wl-{B1}"
        assert entries[0]["worktree_cleanup"] == {"removed": True}

        # The target resumes in this same invocation: claimed + worktree.
        harness.lifecycle.update_status.assert_called_once_with(
            TARGET, "in_progress"
        )
        assert harness.worktree_adds == [f"/tmp/wt/{TARGET}"]
        assert report["worktree_path"] == f"/tmp/wt/{TARGET}"

    def test_nested_blockers_start_the_innermost_first(self):
        """The recursion is depth-first: the innermost blocker is implemented
        first, then its dependant, then the target resumes."""
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1)
        harness.items[B2] = _item(B2)
        harness.edges[TARGET] = [_edge(B1)]
        harness.edges[B1] = [_edge(B2)]

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is True, report
        # Depth-first, blockers before dependents: B2 then B1, then the target.
        assert harness.starts == [B2, B1]
        assert harness.completed == [B2, B1]
        assert [entry["id"] for entry in report["auto_implemented"]] == [B2, B1]
        outcomes = {e["id"]: e["outcome"] for e in report["auto_implemented"]}
        assert outcomes == {B2: "completed", B1: "completed"}
        assert report["resumed_item"] == TARGET
        harness.lifecycle.update_status.assert_called_once_with(
            TARGET, "in_progress"
        )

    def test_non_plan_complete_blocker_is_planned_before_start(self):
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1, stage="intake_complete")
        harness.edges[TARGET] = [_edge(B1)]

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is True, report
        # Plan subprocess runs before the blocker is started, then the
        # blocker's session completes it before the target resumes.
        assert harness.invocations == [("plan", B1), ("start", B1)]
        assert harness.completed == [B1]
        entry = report["auto_implemented"][0]
        assert entry["id"] == B1
        assert entry["outcome"] == "completed"
        assert entry["planned"] is True
        assert entry["action"] == "implement"
        harness.lifecycle.update_status.assert_called_once_with(
            TARGET, "in_progress"
        )

    def test_start_failure_releases_claim_and_reports_blocked_auto_implement(self):
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1)
        harness.edges[TARGET] = [_edge(B1)]
        harness.fail_start[B1] = "worktree refused: confinement violation"

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is False
        blocked = report["blocked_auto_implement"]
        assert blocked["id"] == B1
        assert blocked["reason"] == "start-failed"
        assert "confinement" in blocked["detail"]
        assert report["resumed_item"] == TARGET
        assert report["auto_implemented"][0]["outcome"] == "failed"
        assert harness.released_claims == [B1]
        assert harness.completed == []
        harness.lifecycle.update_status.assert_not_called()
        assert harness.worktree_adds == []


# ===========================================================================
# AC2: plan gate
# ===========================================================================


class TestPlanGate:
    def test_plan_failure_stops_with_blocked_auto_implement(self):
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1, stage="intake_complete")
        harness.edges[TARGET] = [_edge(B1)]
        harness.fail_plan[B1] = ("definition-gate", "ACs are not testable")

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is False
        assert report["blocked"] is True
        blocked = report["blocked_auto_implement"]
        assert blocked["id"] == B1
        assert blocked["reason"] == "definition-gate"
        assert "ACs are not testable" in blocked["detail"]
        assert report["resumed_item"] == TARGET
        # Never started, never claimed.
        assert harness.starts == []
        assert harness.completed == []
        harness.lifecycle.update_status.assert_not_called()
        assert harness.worktree_adds == []
        # Provenance comment names the blocker and the stop reason.
        assert any(B1 in body and "definition-gate" in body for body in harness.comments_on(TARGET))


# ===========================================================================
# AC3: ineligible blocker fails closed; cross-project edges stay notes
# ===========================================================================


class TestIneligibleBlockerAndBoundaries:
    def test_ineligible_assignee_hold_stops_with_blocked_auto_implement(self):
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1, assignee="other-agent")
        harness.edges[TARGET] = [_edge(B1)]

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is False
        assert report["blocked"] is True
        assert [b["id"] for b in report["blocked_by"]] == [B1]
        blocked = report["blocked_auto_implement"]
        assert blocked["id"] == B1
        assert blocked["reason"] == "assignee-hold"
        assert report["resumed_item"] == TARGET
        assert harness.invocations == []
        assert harness.completed == []
        harness.lifecycle.update_status.assert_not_called()
        assert harness.worktree_adds == []

    def test_cross_project_edge_alone_is_a_coordination_note(self):
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[EXT] = _item(EXT)
        harness.edges[TARGET] = [_edge(EXT)]

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is True, report
        assert report.get("blocked") is not True
        assert [b["id"] for b in report["coordination_blockers"]] == [EXT]
        assert "auto_implemented" not in report
        harness.lifecycle.update_status.assert_called_once_with(
            TARGET, "in_progress"
        )
        assert harness.starts == []

    def test_cross_project_edge_does_not_stop_same_repo_recursion(self):
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1)
        harness.items[EXT] = _item(EXT)
        harness.edges[TARGET] = [_edge(B1), _edge(EXT)]

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is True, report
        assert report.get("blocked_auto_implement") is None
        assert [entry["id"] for entry in report["auto_implemented"]] == [B1]
        assert harness.starts == [B1]
        assert harness.completed == [B1]
        harness.lifecycle.update_status.assert_called_once_with(
            TARGET, "in_progress"
        )
        assert [b["id"] for b in report["coordination_blockers"]] == [EXT]


# ===========================================================================
# V5 (parent AC1): inline resume — blocker completion and fail-closed aborts
# ===========================================================================


class TestBlockerSessionFailure:
    def test_failed_blocker_session_aborts_and_releases_the_claim(self):
        """A blocker whose implementer session fails stops the effort with
        ``blocked_auto_implement`` (id + reason ``session-failed``), releases
        the claim and never claims the target."""
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1)
        harness.edges[TARGET] = [_edge(B1)]
        harness.fail_complete[B1] = (
            "session-failed", "implementer session exited 1"
        )

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is False
        assert report["blocked"] is True
        blocked = report["blocked_auto_implement"]
        assert blocked["id"] == B1
        assert blocked["reason"] == "session-failed"
        assert "exited 1" in blocked["detail"]
        assert report["resumed_item"] == TARGET
        entry = report["auto_implemented"][0]
        assert entry["id"] == B1
        assert entry["outcome"] == "failed"
        assert report["orphaned_claim_release"]["released"] is True
        harness.lifecycle.update_status.assert_not_called()
        assert harness.worktree_adds == []

    def test_blocker_still_non_terminal_after_session_reports_not_terminal(self):
        """A session that returns success but leaves the blocker non-terminal
        is a fail-closed ``blocker-not-terminal`` stop, never a silent skip."""
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1)
        harness.edges[TARGET] = [_edge(B1)]

        def _noop_complete(blocker_id, worktree_path, *, verbose=False):
            harness.completed.append(blocker_id)
            harness.items[blocker_id]["status"] = "in-progress"
            return {
                "success": False,
                "reason": "blocker-not-terminal",
                "detail": f"blocker {blocker_id} is still in-progress/plan_complete",
                "session": {"success": True, "reason": ""},
                "claim_release": {"released": True, "reason": "no work"},
            }

        harness.complete_auto_blocker = _noop_complete

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is False
        blocked = report["blocked_auto_implement"]
        assert blocked["id"] == B1
        assert blocked["reason"] == "blocker-not-terminal"
        assert report["auto_implemented"][0]["outcome"] == "failed"
        harness.lifecycle.update_status.assert_not_called()
        assert harness.worktree_adds == []


# ===========================================================================
# AC5: provenance and re-validation on resume
# ===========================================================================


class TestProvenanceAndResume:
    def test_provenance_comment_links_blocker_and_resumed_item(self):
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1)
        harness.edges[TARGET] = [_edge(B1)]

        with harness.patched():
            harness.start_target()

        bodies = harness.comments_on(TARGET)
        assert any(B1 in body and "outcome completed" in body for body in bodies)
        assert any("re-validated" in body for body in bodies)

    def test_target_starts_directly_when_blocker_already_terminal(self):
        """Once the blocker is terminal the outbound gate passes and no
        auto-implementation runs (the original blocking edge re-validated)."""
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1, status="completed", stage="in_review")
        harness.edges[TARGET] = [_edge(B1, status="completed")]

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is True, report
        assert "auto_implemented" not in report
        assert harness.starts == []
        assert harness.completed == []
        harness.lifecycle.update_status.assert_called_once_with(
            TARGET, "in_progress"
        )
        assert harness.worktree_adds == [f"/tmp/wt/{TARGET}"]


class TestOptOut:
    def test_opt_out_retains_manual_blocked_report(self, monkeypatch):
        monkeypatch.setenv("IMPLEMENT_NO_AUTO_BLOCKERS", "1")
        harness = _Harness()
        harness.items[TARGET] = _item(TARGET)
        harness.items[B1] = _item(B1)
        harness.edges[TARGET] = [_edge(B1)]

        with harness.patched():
            report = harness.start_target()

        assert report["success"] is False
        assert report["blocked"] is True
        assert [b["id"] for b in report["blocked_by"]] == [B1]
        assert report.get("blocked_auto_implement") is None
        assert "auto_implemented" not in report
        assert harness.invocations == []
        harness.lifecycle.update_status.assert_not_called()
        assert harness.worktree_adds == []
