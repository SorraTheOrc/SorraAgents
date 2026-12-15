"""Incident-shape end-to-end regression test (SA-0MX61IHXC002VHDI).

Acceptance test for the whole epic SA-0MX2HAZ0I0042QXO (incident
PH-0MX0B11KH007TTZY). The incident combined three defects:

- **RC1** — a plain untracked ``Patch`` file in the main checkout refused a
  child ``start`` whose description carried no ``## Key Files`` section;
- **RC2** — ``wl show --children`` returns the whole subtree, so a grandchild
  triage item was classified as an epic-level child and started ahead of the
  genuinely startable direct child;
- **RC3** — the refused ``start`` ended the whole drive chain.

This test reproduces that shape end to end and drives it through the public
``implement.py`` phases with the injectable ``parent_runner``/``spawn_session``
seams (production code, not a re-implementation of driver logic):

- the main checkout reports a single plain untracked file (``?? Patch``);
- the epic's subtree lists a grandchild triage item with no ``Key Files``
  section ahead of a startable direct child;
- the driver runs the real ``phase_parent`` (and, through its ``start``
  subprocess seam, the real ``phase_start`` gate), then spawns the direct
  child's session.

Asserted: the direct child is started and spawned, the grandchild is never
started or spawned (reported info-only under ``descendants``), the start
reports success with the untracked debris left untouched, and the drive
reports success for that step.
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement

EPIC_ID = "SA-INCIDENTEPIC00001"
DIRECT_CHILD_ID = "SA-INCIDENTCHILD002"
GRANDCHILD_ID = "SA-INCIDENTGRAND003"
PATCH_PATH = "Patch"
INCIDENT_STATUS = f"## dev...dev\n?? {PATCH_PATH}\n"
NO_KEY_FILES = "Auto-filed triage item with no key files section."


def _item(
    item_id: str,
    parent_id: str | None,
    *,
    title: str,
    description: str,
    status: str = "open",
    stage: str = "intake_complete",
    sort_index: int = 1,
) -> dict:
    return {
        "id": item_id,
        "title": title,
        "description": description,
        "status": status,
        "stage": stage,
        "parentId": parent_id,
        "assignee": "",
        "sortIndex": sort_index,
    }


def _clean_stash_result() -> dict:
    return {
        "total_stashes": 0,
        "orphaned_stashes": [],
        "matched_stashes": [],
        "has_orphaned": False,
        "warning": None,
    }


def _fake_lock() -> MagicMock:
    lock = MagicMock()
    lock.acquire.return_value = SimpleNamespace(
        acquired=True,
        reentrant=False,
        reclaimed=None,
        path=None,
        held_by=None,
    )
    return lock


@contextlib.contextmanager
def _incident_harness(tmp_path: Path):
    """Run the incident shape through the real phases with boundary doubles.

    The worklog store and git are external boundaries (``wl show`` and
    ``git status``); everything between them — ``phase_drive``,
    ``phase_parent``, ``wl_direct_children`` and ``phase_start``'s
    pre-claim gate — is production code.
    """
    epic = _item(
        EPIC_ID,
        None,
        title="Epic",
        description="## Summary\nIncident-shape regression epic.\n",
        status="in-progress",
        stage="plan_complete",
    )
    direct_child = _item(
        DIRECT_CHILD_ID,
        EPIC_ID,
        title="Direct child",
        description=NO_KEY_FILES,
        sort_index=2,
    )
    grandchild = _item(
        GRANDCHILD_ID,
        DIRECT_CHILD_ID,
        title="Grandchild triage item",
        description=NO_KEY_FILES,
        sort_index=1,
    )
    items = {
        EPIC_ID: epic,
        DIRECT_CHILD_ID: direct_child,
        GRANDCHILD_ID: grandchild,
    }
    # The incident's subtree payload: the grandchild appears ahead of the
    # genuinely startable direct child.
    subtree = [grandchild, direct_child]

    parent_reports: list[dict] = []
    start_calls: list[str] = []
    start_reports: dict[str, dict] = {}
    spawn_calls: list[str] = []
    status_calls: list[tuple] = []
    comments: list[tuple[str, str]] = []
    patch_file = tmp_path / PATCH_PATH
    patch_file.write_bytes(b"")

    class _FakeStatusLifecycle:
        @classmethod
        def update_status(
            cls, work_item_id, status, stage=None, assignee=None, **_kwargs
        ):
            status_calls.append((work_item_id, status, stage, assignee))
            item = items.get(work_item_id)
            if item is not None:
                item["status"] = status
                if stage is not None:
                    item["stage"] = stage
                item["assignee"] = assignee or ""
            return {
                "success": True,
                "workItem": {"id": work_item_id, "status": status},
            }

    def _show(work_item_id, *_args, **_kwargs):
        return dict(items.get(work_item_id, {}))

    def _invoke(action, work_item_id, **_kwargs):
        if action == "start":
            start_calls.append(work_item_id)
            report = implement.phase_start(work_item_id, json_output=True)
            start_reports[work_item_id] = report
            return report
        raise AssertionError(f"unexpected subprocess action {action}")

    def _spawn(child_id, *_args, **_kwargs):
        spawn_calls.append(child_id)
        # A driven session implements the direct child to a terminal state.
        items[child_id]["status"] = "completed"
        items[child_id]["stage"] = "in_review"
        return {"success": True, "returncode": 0, "reason": ""}

    def _parent_runner(action, work_item_id, **kwargs):
        assert action == "parent"
        report = implement.phase_parent(work_item_id, json_output=True, **kwargs)
        parent_reports.append(report)
        return report

    with contextlib.ExitStack() as stack:
        # ── shared external boundaries ──────────────────────────────
        stack.enter_context(
            patch.object(implement, "is_code_freeze_active", return_value=False)
        )
        stack.enter_context(
            patch.object(
                implement, "wl_show", side_effect=_show
            )
        )
        stack.enter_context(
            patch.object(implement, "wl_show_children", return_value=subtree)
        )
        stack.enter_context(
            patch.object(implement, "wl_dep_blockers", return_value=[])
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
            patch.object(implement, "_discover_worktree", return_value="")
        )
        stack.enter_context(
            patch.object(implement, "_sweep_terminal_child_worktrees")
        )
        stack.enter_context(
            patch.object(
                implement,
                "wl_add_comment",
                side_effect=lambda wid, text, *a, **k: comments.append(
                    (wid, text)
                )
                or True,
            )
        )
        stack.enter_context(
            patch.object(implement, "StatusLifecycle", _FakeStatusLifecycle)
        )
        stack.enter_context(
            patch.object(implement, "_invoke_implement", side_effect=_invoke)
        )
        stack.enter_context(
            patch.object(implement, "_new_child_lock", side_effect=lambda _id: _fake_lock())
        )
        stack.enter_context(patch.object(implement, "_set_child_lock"))
        stack.enter_context(patch.object(implement, "_release_child_lock"))
        stack.enter_context(patch.object(implement, "_register_signal_handlers"))

        # ── phase_start external boundaries (the gate is real) ──────
        stack.enter_context(
            patch.object(implement, "_get_repo_root", return_value=str(tmp_path))
        )
        stack.enter_context(
            patch.object(
                implement,
                "_current_checkout_is_linked_worktree",
                return_value=False,
            )
        )
        stack.enter_context(
            patch.object(implement, "git_status", return_value=INCIDENT_STATUS)
        )
        stack.enter_context(
            patch.object(
                implement,
                "check_orphaned_stashes",
                return_value=_clean_stash_result(),
            )
        )
        stack.enter_context(
            patch.object(implement, "load_implement_extension", return_value=None)
        )
        stack.enter_context(
            patch.object(implement, "_parse_expected_dirty", return_value=())
        )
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
            patch.object(
                implement,
                "warn_self_referential_upstream",
                return_value={"status": "skipped"},
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "_sync_parent_branch_locked",
                return_value={
                    "method": "skipped",
                    "success": True,
                    "reason": "test",
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "worktree_path_for",
                side_effect=lambda wid, _slug: str(tmp_path / f"wt-{wid}"),
            )
        )
        stack.enter_context(
            patch.object(implement, "_is_worktree", return_value=False)
        )
        stack.enter_context(
            patch.object(
                implement,
                "_resolve_start_base",
                return_value={
                    "method": "local_dev",
                    "base": "dev",
                    "ref": "dev",
                    "reason": "test",
                    "skipped_local": False,
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "reconcile_orphaned_branch",
                return_value={"action": "none"},
            )
        )
        stack.enter_context(
            patch.object(implement, "_git_config_get", return_value=None)
        )
        stack.enter_context(
            patch.object(implement, "git_worktree_add", return_value=True)
        )
        stack.enter_context(
            patch.object(implement, "assert_parent_tracking_untouched")
        )
        stack.enter_context(
            patch.object(implement, "_ensure_submodules", return_value=True)
        )
        stack.enter_context(
            patch.object(implement, "_sync_submodule_worktrees", return_value={})
        )
        stack.enter_context(
            patch.object(
                implement,
                "_prepare_node_modules",
                return_value={
                    "shared_resolution_ok": True,
                    "shared_resolution": {"applicable": False, "ok": True},
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement, "_ensure_nested_node_modules_symlinks", return_value=0
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "_ensure_shared_build",
                return_value={"action": "skipped", "message": ""},
            )
        )
        stack.enter_context(patch.object(implement, "_store_signal_globals"))
        stack.enter_context(patch.object(implement, "write_state"))
        stack.enter_context(patch.object(implement, "clear_spawn_failure"))
        stack.enter_context(
            patch.object(implement, "record_session_baseline", return_value={})
        )

        drive_report = implement.phase_drive(
            EPIC_ID,
            json_output=True,
            parent_runner=_parent_runner,
            spawn_session=_spawn,
        )

    yield SimpleNamespace(
        drive_report=drive_report,
        parent_reports=parent_reports,
        start_calls=start_calls,
        start_reports=start_reports,
        spawn_calls=spawn_calls,
        status_calls=status_calls,
        comments=comments,
        items=items,
        patch_file=patch_file,
    )


def test_drive_starts_direct_child_not_grandchild_in_incident_shape(
    tmp_path: Path,
) -> None:
    """The incident shape now drives the direct child and succeeds."""
    with _incident_harness(tmp_path) as run:
        drive = run.drive_report

        assert drive["success"] is True, drive
        assert drive["parent_advanced"] is True
        assert drive["sessions_spawned"] == 1
        assert "failed_child" not in drive
        assert "stop_reason" not in drive

        # The direct child was started and driven; the grandchild never was.
        assert run.spawn_calls == [DIRECT_CHILD_ID]
        assert run.start_calls == [DIRECT_CHILD_ID]
        assert GRANDCHILD_ID not in run.start_calls
        assert GRANDCHILD_ID not in run.spawn_calls
        assert run.items[GRANDCHILD_ID]["status"] == "open"
        assert run.items[GRANDCHILD_ID]["stage"] == "intake_complete"
        assert all(
            wid != GRANDCHILD_ID for wid, *_ in run.status_calls
        ), "the grandchild's lifecycle must never be touched"


def test_parent_reports_success_for_the_direct_child_step(
    tmp_path: Path,
) -> None:
    """The parent report for the step names the direct child and succeeds."""
    with _incident_harness(tmp_path) as run:
        first = run.parent_reports[0]

        assert first["success"] is True, first
        assert first["next_child"] == DIRECT_CHILD_ID
        assert [c["id"] for c in first["children"]] == [DIRECT_CHILD_ID]
        assert [d["id"] for d in first["descendants"]] == [GRANDCHILD_ID]
        assert all(
            entry.get("id") != GRANDCHILD_ID
            for entry in first.get("children_processed", [])
        )

        assert run.parent_reports[-1]["parent_advanced"] is True


def test_start_passes_the_untracked_debris_gate_without_key_files(
    tmp_path: Path,
) -> None:
    """RC1: ``?? Patch`` is allowed and left untouched in the main checkout."""
    with _incident_harness(tmp_path) as run:
        start = run.start_reports[DIRECT_CHILD_ID]

        assert start["success"] is True, start
        assert start["main_checkout_pre_check"]["verdict"] == "pass"
        decision = start["dirty_decision"]
        assert decision["dirty"] is True
        assert decision["can_proceed"] is True
        assert decision["untracked_only"] is True
        assert decision["key_files"] == []
        assert decision["dirty_files"] == [PATCH_PATH]
        assert decision["left_behind_kind"] == "untracked"
        assert start["dirty_worktree_left_behind"] == [PATCH_PATH]
        assert start["left_behind_kind"] == "untracked"

        # The gate is read-only: the operator's stray file is still there.
        assert run.patch_file.exists()
        assert run.patch_file.read_bytes() == b""
