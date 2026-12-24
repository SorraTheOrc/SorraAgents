"""``phase_parent``/``phase_drive`` act only on DIRECT children (SA-0MX61INXG008DAGV).

Contract under test (RC2 of SA-0MX2HAZ0I0042QXO, incident PH-0MX0B11KH007TTZY):

``wl show <id> --children --json`` returns the whole **subtree**, not just the
direct children. In the incident a grandchild triage item
(``parentId`` = a non-epic intermediate) was classified as an epic-level
child and the driver started it ahead of the genuinely startable child.

The contract:

- ``phase_parent`` and ``phase_drive`` act only on items whose ``parentId``
  equals the invoked work item; an item whose ``parentId`` differs is a
  **descendant** and is never started, finished or spawned by either phase
  (AC1, AC3).
- Descendants are reported separately as informational ``descendants`` in the
  parent and drive reports (AC2).
- The split reuses the single ``wl show --children`` traversal — no second
  worklog fetch.
- An integration fixture with a grandchild asserts both halves: the direct
  child is startable, and the grandchild is excluded, reported under
  ``descendants`` and left with its status untouched (AC4).
- Re-running is idempotent: a grandchild is never re-created or re-started.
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

from skill.implement.scripts import implement

EPIC_ID = "SA-EPIC00000000001"
CHILD_ID = "SA-CHILD00000000002"
GRANDCHILD_ID = "SA-GRAND00000000003"
MIDDLE_ID = CHILD_ID  # the grandchild's parent is the direct child


def _item(
    item_id: str,
    parent_id: str,
    *,
    status: str = "open",
    stage: str = "intake_complete",
    sort_index: int = 1,
) -> dict:
    """A work-item dict in the shape ``wl show --children`` yields."""
    return {
        "id": item_id,
        "title": f"Item {item_id}",
        "status": status,
        "stage": stage,
        "parentId": parent_id,
        "assignee": "",
        "sortIndex": sort_index,
    }


def _epic() -> dict:
    return {"id": EPIC_ID, "title": "Epic", "status": "in-progress",
            "stage": "plan_complete"}


def _direct_child() -> dict:
    return _item(CHILD_ID, EPIC_ID)


def _grandchild() -> dict:
    return _item(GRANDCHILD_ID, MIDDLE_ID, status="open")


def _dispatch_wl_show(items: dict[str, dict]):
    """A ``wl_show`` stand-in that dispatches on the requested id."""

    def _show(work_item_id: str, *args, **kwargs):
        return dict(items.get(work_item_id, {}))

    return _show


# ---------------------------------------------------------------------------
# Unit: the split helper
# ---------------------------------------------------------------------------


class TestSplitDirectChildren:
    def test_child_whose_parent_id_matches_is_direct(self):
        direct, descendants = implement.split_direct_children(
            [_direct_child()], EPIC_ID
        )
        assert [c["id"] for c in direct] == [CHILD_ID]
        assert descendants == []

    def test_grandchild_is_a_descendant_not_a_child(self):
        direct, descendants = implement.split_direct_children(
            [_direct_child(), _grandchild()], EPIC_ID
        )
        assert [c["id"] for c in direct] == [CHILD_ID]
        assert [d["id"] for d in descendants] == [GRANDCHILD_ID]

    def test_order_is_preserved_within_each_bucket(self):
        second = _item("SA-CHILD00000000004", EPIC_ID, sort_index=2)
        direct, descendants = implement.split_direct_children(
            [second, _grandchild(), _direct_child()], EPIC_ID
        )
        assert [c["id"] for c in direct] == ["SA-CHILD00000000004", CHILD_ID]
        assert [d["id"] for d in descendants] == [GRANDCHILD_ID]

    def test_missing_or_empty_parent_id_is_treated_as_direct(self):
        """Defensive: a partial payload without ``parentId`` stays direct.

        A direct child whose payload omits ``parentId`` must not silently
        vanish from the epic (which would strand the parent forever); only a
        *differing* ``parentId`` — the incident's signature — is a descendant.
        """
        no_field = {"id": "SA-NOFIELD0000000005", "status": "open"}
        empty = _item("SA-EMPTY00000000006", "", status="open")
        direct, descendants = implement.split_direct_children(
            [no_field, empty], EPIC_ID
        )
        assert {c["id"] for c in direct} == {
            "SA-NOFIELD0000000005", "SA-EMPTY00000000006",
        }
        assert descendants == []

    def test_empty_input(self):
        assert implement.split_direct_children([], EPIC_ID) == ([], [])


class TestWlDirectChildren:
    def test_one_traversal_splits_direct_children_from_descendants(self):
        """AC: reuse the existing fetch — no second worklog traversal."""
        mixed = [_direct_child(), _grandchild()]
        with mock.patch.object(
            implement, "wl_show_children", return_value=mixed
        ) as fetch:
            direct, descendants = implement.wl_direct_children(EPIC_ID)
        fetch.assert_called_once_with(EPIC_ID)
        assert [c["id"] for c in direct] == [CHILD_ID]
        assert [d["id"] for d in descendants] == [GRANDCHILD_ID]


# ---------------------------------------------------------------------------
# Integration: phase_parent with a grandchild fixture
# ---------------------------------------------------------------------------


def _run_phase_parent_with_grandchild(tmp_path: Path):
    """Run ``phase_parent`` against the epic; record every wl write.

    ``wl show --children`` returns the subtree ``[direct child, grandchild]``
    exactly as production does; ``wl show`` dispatches per id.
    """
    invoked: list[tuple[str, str]] = []
    status_calls: list[tuple] = []
    child_worktree = tmp_path / "wl-child"
    child_worktree.mkdir(exist_ok=True)

    def _invoke(action, work_item_id, **_kwargs):
        invoked.append((action, work_item_id))
        if action == "start":
            return {
                "success": True,
                "worktree_path": str(child_worktree),
                "branch": "wl-child",
            }
        raise AssertionError(f"unexpected subprocess action {action}")

    def _update_status(work_item_id, status, stage=None, assignee=None, **_kw):
        status_calls.append((work_item_id, status, stage, assignee))
        return {"success": True,
                "workItem": {"id": work_item_id, "status": status}}

    with (
        mock.patch.object(implement, "is_code_freeze_active", return_value=False),
        mock.patch.object(
            implement,
            "wl_show",
            side_effect=_dispatch_wl_show({
                EPIC_ID: _epic(),
                CHILD_ID: _direct_child(),
                GRANDCHILD_ID: _grandchild(),
            }),
        ),
        mock.patch.object(
            implement,
            "wl_show_children",
            return_value=[_direct_child(), _grandchild()],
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
        mock.patch.object(implement, "_invoke_implement", side_effect=_invoke),
        mock.patch.object(
            implement.StatusLifecycle,
            "update_status",
            side_effect=_update_status,
        ),
        mock.patch.object(implement, "wl_add_comment", return_value=True),
    ):
        report = implement.phase_parent(EPIC_ID, json_output=True)

    report["_invoked"] = invoked
    report["_status_calls"] = status_calls
    return report


class TestPhaseParentDirectChildrenOnly:
    def test_direct_child_is_startable(self):
        """AC1/AC4: the direct child is classified and started."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            report = _run_phase_parent_with_grandchild(Path(tmp))
        assert report["success"] is True
        assert report["next_child"] == CHILD_ID
        assert [c["id"] for c in report["children"]] == [CHILD_ID]
        assert ("start", CHILD_ID) in report["_invoked"]

    def test_grandchild_is_excluded_from_the_child_list(self):
        """AC1: a grandchild is never classified as an epic child."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            report = _run_phase_parent_with_grandchild(Path(tmp))
        assert all(
            c["id"] != GRANDCHILD_ID for c in report["children"]
        )

    def test_grandchild_is_reported_under_descendants(self):
        """AC2: descendants are informational data in the parent report."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            report = _run_phase_parent_with_grandchild(Path(tmp))
        descendants = report.get("descendants", [])
        assert [d["id"] for d in descendants] == [GRANDCHILD_ID]
        assert descendants[0]["status"] == "open"

    def test_grandchild_is_never_started_or_status_touched(self):
        """AC1/AC4: the grandchild's status is left unchanged."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            report = _run_phase_parent_with_grandchild(Path(tmp))
        assert all(action != GRANDCHILD_ID for _, action in report["_invoked"])
        assert all(
            item_id != GRANDCHILD_ID
            for item_id, *_ in report["_status_calls"]
        )

    def test_rerun_is_idempotent_for_the_grandchild(self):
        """Notes: re-running must not re-create or re-start a grandchild."""
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            first = _run_phase_parent_with_grandchild(Path(tmp))
            second = _run_phase_parent_with_grandchild(Path(tmp))
        assert first["next_child"] == second["next_child"] == CHILD_ID
        assert all(
            action != GRANDCHILD_ID for _, action in second["_invoked"]
        )


# ---------------------------------------------------------------------------
# Pre-spawn re-validation (AC3)
# ---------------------------------------------------------------------------


class TestRevalidateDirectChildrenOnly:
    def test_grandchild_is_not_startable(self):
        with mock.patch.object(
            implement, "wl_show", return_value=_grandchild()
        ):
            verdict = implement._revalidate_child_startable(
                GRANDCHILD_ID, children=[_direct_child()], parent_id=EPIC_ID
            )
        assert verdict["startable"] is False
        assert verdict["action"] == "skip-not-direct-child"
        assert GRANDCHILD_ID in verdict["reason"] or "direct" in verdict["reason"]

    def test_direct_child_stays_startable(self):
        with mock.patch.object(
            implement, "wl_show", return_value=_direct_child()
        ):
            verdict = implement._revalidate_child_startable(
                CHILD_ID, children=[_direct_child()], parent_id=EPIC_ID
            )
        assert verdict["startable"] is True

    def test_without_parent_id_the_check_is_skipped(self):
        """Backwards compatibility: no parent id ⇒ no parentage verdict."""
        with mock.patch.object(
            implement, "wl_show", return_value=_grandchild()
        ):
            verdict = implement._revalidate_child_startable(
                GRANDCHILD_ID, children=[_direct_child()]
            )
        assert verdict["startable"] is True


class TestPhaseDriveNeverSpawnsGrandchild:
    """AC3: a stale/stale-acting parent report naming a grandchild as
    ``next_child`` is refused before any spawn."""

    def test_grandchild_next_child_is_never_spawned(self):
        spawn_calls: list = []

        def _spawn(*args, **kwargs):
            spawn_calls.append((args, kwargs))
            return {"success": True, "returncode": 0, "reason": ""}

        parent_report = {
            "success": True,
            "next_child": GRANDCHILD_ID,
            "worktree_path": "/tmp/never-used",
        }

        with (
            mock.patch.object(
                implement,
                "wl_show",
                side_effect=_dispatch_wl_show({
                    EPIC_ID: _epic(),
                    CHILD_ID: _direct_child(),
                    GRANDCHILD_ID: _grandchild(),
                }),
            ),
            mock.patch.object(
                implement,
                "wl_show_children",
                return_value=[_direct_child(), _grandchild()],
            ),
            mock.patch.object(implement, "wl_dep_blockers", return_value=[]),
            mock.patch.object(implement, "_discover_worktree", return_value=""),
            mock.patch.object(implement, "wl_add_comment", return_value=True),
            mock.patch.object(implement, "_sweep_terminal_child_worktrees"),
        ):
            report = implement.phase_drive(
                EPIC_ID,
                parent_runner=lambda *a, **k: dict(parent_report),
                spawn_session=_spawn,
            )

        assert spawn_calls == []
        assert report.get("sessions_spawned", 0) == 0
        verdicts = [
            v for v in report["revalidated_children"]
            if v["id"] == GRANDCHILD_ID
        ]
        assert verdicts, "the grandchild verdict must be recorded"
        assert all(v["action"] == "skip-not-direct-child" for v in verdicts)
        assert report["success"] is True  # a soft refusal, not a failure

    def test_drive_report_carries_descendants(self):
        """AC2: the drive report names the informational descendants."""
        parent_report = {
            "success": True,
            "parent_advanced": True,
            "message": "advanced",
            "children_processed": [],
        }
        with (
            mock.patch.object(
                implement,
                "wl_show",
                side_effect=_dispatch_wl_show({EPIC_ID: _epic()}),
            ),
            mock.patch.object(
                implement,
                "wl_show_children",
                return_value=[_direct_child(), _grandchild()],
            ),
            mock.patch.object(implement, "wl_add_comment", return_value=True),
            mock.patch.object(implement, "_sweep_terminal_child_worktrees"),
        ):
            report = implement.phase_drive(
                EPIC_ID,
                parent_runner=lambda *a, **k: dict(parent_report),
                spawn_session=lambda *a, **k: {
                    "success": True, "returncode": 0, "reason": "",
                },
            )
        assert [d["id"] for d in report.get("descendants", [])] == [
            GRANDCHILD_ID
        ]