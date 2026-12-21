"""Test-first contract for auto-implementing blocking work items.

Parent: **SA-0MX0JBRKG007ZJ8Z** (*Auto-implement blocking work items within an
implementation effort*). Contract item: **SA-0MX28JI7C001AKL2**.

These tests are the executable form of the parent's AC9 and the contract item's
ACs: recursion order, nested blockers (depth > 1), cycle detection, ineligible
scheduling-hold blockers, abort-on-blocker-failure, the ``drive`` no-longer-
``skip-blocked`` path, assignee release, and the ``IMPLEMENT_NO_AUTO_BLOCKERS=1``
opt-out.

Every test drives the production ``phase_parent`` / ``phase_drive`` through an
in-memory worklog simulator (the same integration style as ``ChainSimulator`` in
``tests/test_implement_parent_loop.py`` and ``_run`` in
``tests/test_implement_drive.py``) — no re-implementation of the orchestration
logic. The implementation items V1–V5 are expected to turn this matrix green.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_IMPLEMENT_PY = _REPO_ROOT / "skill" / "implement" / "scripts" / "implement.py"

PARENT = "SA-PARENT001"
TARGET = "SA-CHILD001"


@pytest.fixture(scope="module")
def implement_mod():
    """Load the module-under-test (skill/implement/scripts/implement.py)."""
    sys.path.insert(0, str(_REPO_ROOT))
    spec = importlib.util.spec_from_file_location(
        "implement_under_test_auto_blockers", _IMPLEMENT_PY
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["implement_under_test_auto_blockers"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _neutralise_ambient_implement_env(monkeypatch):
    """Keep the matrix hermetic against a driven host session."""
    monkeypatch.delenv("IMPLEMENT_DRIVE_ACTIVE", raising=False)
    monkeypatch.delenv("IMPLEMENT_NO_AUTO_BLOCKERS", raising=False)
    monkeypatch.delenv("IMPLEMENT_KEEP_WORKTREE", raising=False)


# ---------------------------------------------------------------------------
# Work-item helpers
# ---------------------------------------------------------------------------


def _item(
    work_item_id: str,
    *,
    status: str = "open",
    stage: str = "plan_complete",
    assignee: str = "",
    priority: str = "medium",
    created_at: str = "2026-01-01T00:00:00.000Z",
    sort_index: int = 1000,
    deleted_by: str = "",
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
        "sortIndex": sort_index,
        "deletedBy": deleted_by,
        "description": "",
    }


def _edge(blocker_id: str) -> dict:
    """An outbound dependency edge as returned by ``wl dep list``."""
    return {
        "id": blocker_id,
        "title": f"Blocker {blocker_id}",
        "status": "open",
        "priority": "high",
        "direction": "depends-on",
    }


def _j(value) -> str:
    """Serialise any report fragment for text assertions."""
    return json.dumps(value, default=str)


def _normalise_records(value) -> list[dict]:
    """Normalise ``blocked_auto_implement`` to a list of records.

    The vocabulary allows a single record (``{"id", "reason"}``), a list of
    records, or a mapping of blocker id to outcome/reason. Accept all three so
    the test pins the machine-readable content, not one container shape.
    """
    if value is None:
        return []
    if isinstance(value, dict):
        if "id" in value or "blocker_id" in value:
            rec = dict(value)
            if "id" not in rec:
                rec["id"] = rec.get("blocker_id", "")
            return [rec]
        records: list[dict] = []
        for key, entry in value.items():
            if isinstance(entry, dict):
                rec = dict(entry)
                rec.setdefault("id", key)
            else:
                rec = {"id": key, "reason": str(entry)}
            records.append(rec)
        return records
    if isinstance(value, list):
        records = []
        for entry in value:
            if isinstance(entry, dict):
                rec = dict(entry)
                if "id" not in rec:
                    rec["id"] = rec.get("blocker_id", "")
                records.append(rec)
            else:
                records.append({"id": str(entry)})
        return records
    return [{"id": str(value)}]


def _blocked_auto_records(reports: list[dict]) -> list[dict]:
    records: list[dict] = []
    for report in reports:
        records.extend(_normalise_records(report.get("blocked_auto_implement")))
    return records


def _auto_ids_from_one(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        if "id" in value or "blocker_id" in value:
            bid = value.get("id") or value.get("blocker_id")
            return [str(bid)] if bid else []
        # Mapping blocker id -> outcome, or a wrapper with a ``blockers`` list.
        ids: list[str] = []
        for key, entry in value.items():
            if key in ("outcome", "reason", "status", "ids", "blockers"):
                continue
            ids.append(str(key))
        for key in ("blockers", "ids"):
            nested = value.get(key)
            if isinstance(nested, list):
                ids.extend(_auto_ids_from_one(nested))
        return ids
    if isinstance(value, list):
        ids = []
        for entry in value:
            if isinstance(entry, dict):
                bid = entry.get("id") or entry.get("blocker_id")
                if bid:
                    ids.append(str(bid))
                for key in ("blockers", "ids"):
                    if isinstance(entry.get(key), list):
                        ids.extend(_auto_ids_from_one(entry[key]))
            else:
                ids.append(str(entry))
        return ids
    return []


def _collect_auto_ids(reports: list[dict]) -> list[str]:
    """Flatten ``auto_implemented`` ids across reports, preserving order."""
    ids: list[str] = []
    for report in reports:
        for bid in _auto_ids_from_one(report.get("auto_implemented")):
            if bid not in ids:
                ids.append(bid)
    return ids


# ---------------------------------------------------------------------------
# In-memory worklog + orchestration simulator
# ---------------------------------------------------------------------------


class AutoBlockerSim:
    """Stateful worklog simulation for ``phase_parent`` / ``phase_drive``.

    Mutable item statuses and live dependency-edge statuses let the recursion
    loop be exercised across repeated phase invocations. A started blocker is
    completed between rounds (the effect of the standard per-item session)
    unless the test scripts a start/finish failure.
    """

    def __init__(
        self,
        mod,
        *,
        parent_id: str = PARENT,
        child_ids: list[str] | None = None,
        items: list[dict] | None = None,
        blockers: dict[str, list[dict]] | None = None,
        fail_start: dict[str, str] | None = None,
        fail_finish: dict[str, str] | None = None,
        code_freeze: bool = False,
    ):
        self.mod = mod
        self.parent_id = parent_id
        self.items: dict[str, dict] = {
            parent_id: _item(
                parent_id,
                status="in-progress",
                stage="plan_complete",
                priority="high",
            )
        }
        for item in items or []:
            self.items[item["id"]] = dict(item)
        self.children = list(child_ids if child_ids is not None else [TARGET])
        self.blockers = {
            key: [dict(edge) for edge in edges]
            for key, edges in (blockers or {}).items()
        }
        self.fail_start = dict(fail_start or {})
        self.fail_finish = dict(fail_finish or {})
        self.code_freeze = code_freeze

        self.started: list[str] = []
        self.start_attempts: list[str] = []
        self.finished: list[str] = []
        self.planned: list[str] = []
        self.update_calls: list[tuple] = []
        self.comments: list[tuple[str, str]] = []
        self.spawned: list[dict] = []
        self.worktrees: dict[str, str] = {}

    # -- worklog boundary --------------------------------------------------

    def _show(self, work_item_id, *args, **kwargs):
        item = self.items.get(work_item_id)
        return dict(item) if item is not None else {}

    def _show_children(self, parent_id, *args, **kwargs):
        if parent_id != self.parent_id:
            return []
        return [
            dict(self.items[cid])
            for cid in self.children
            if cid in self.items
        ]

    def _dep_blockers(self, work_item_id, *args, **kwargs):
        edges: list[dict] = []
        for edge in self.blockers.get(work_item_id, []):
            live = dict(edge)
            bid = str(live.get("id", ""))
            item = self.items.get(bid)
            if item is not None:
                # The edge's own copy may be stale; the live record wins.
                live["status"] = item.get("status", live.get("status", ""))
                live["title"] = item.get("title", live.get("title", ""))
                live["assignee"] = item.get("assignee", "")
            edges.append(live)
        return edges

    # -- lifecycle boundary ------------------------------------------------

    def _update_status(
        self, work_item_id, status, stage=None, assignee=None, **kwargs
    ):
        """Simulate StatusLifecycle.update_status, including the release rule.

        A transition away from active work releases any observed assignee by
        default (``assignee=None``), mirroring ``StatusLifecycle``.
        """
        self.update_calls.append((work_item_id, status, stage, assignee))
        item = self.items.setdefault(
            work_item_id, _item(work_item_id, status=status, stage=stage or "plan_complete")
        )
        normalised = str(status).replace("_", "-")
        item["status"] = normalised
        if stage is not None:
            item["stage"] = stage
        active = normalised == "in-progress"
        if assignee is not None:
            item["assignee"] = assignee
        elif not active:
            item["assignee"] = ""
        return {
            "success": True,
            "workItem": {"id": work_item_id, "status": normalised},
        }

    def _complete(self, work_item_id: str) -> None:
        self.finished.append(work_item_id)
        self._update_status(
            work_item_id, "completed", stage="in_review", assignee=""
        )

    # -- implementation boundary -------------------------------------------

    def _handle_plan(self, work_item_id: str) -> dict:
        self.planned.append(work_item_id)
        item = self.items.setdefault(work_item_id, _item(work_item_id))
        item["stage"] = "plan_complete"
        return {"success": True, "work_item_id": work_item_id}

    def _handle_start(self, work_item_id: str, **kwargs) -> dict:
        self.start_attempts.append(work_item_id)
        if work_item_id in self.fail_start:
            return {
                "success": False,
                "work_item_id": work_item_id,
                "message": self.fail_start[work_item_id],
            }
        self.started.append(work_item_id)
        item = self.items.setdefault(work_item_id, _item(work_item_id))
        item["status"] = "in-progress"
        item.setdefault("stage", "plan_complete")
        path = f"/wt/{work_item_id}"
        self.worktrees[work_item_id] = path
        return {
            "success": True,
            "work_item_id": work_item_id,
            "worktree_path": path,
            "branch": f"wl-{work_item_id}",
            "message": "Worktree created",
        }

    def _handle_finish(self, work_item_id: str) -> dict:
        if work_item_id in self.fail_finish:
            return {
                "success": False,
                "work_item_id": work_item_id,
                "message": self.fail_finish[work_item_id],
            }
        self._complete(work_item_id)
        return {"success": True, "work_item_id": work_item_id}

    def _invoke(self, action, work_item_id, **kwargs):
        if action == "start":
            return self._handle_start(work_item_id)
        if action == "plan":
            return self._handle_plan(work_item_id)
        if action == "finish":
            return self._handle_finish(work_item_id)
        if action == "abort":
            self._update_status(work_item_id, "open", assignee="")
            return {"success": True, "work_item_id": work_item_id}
        return {"success": True, "work_item_id": work_item_id}

    def _add_comment(self, work_item_id, comment, **kwargs):
        self.comments.append((work_item_id, comment))
        return True

    def _discover_worktree(self, work_item_id, *args, **kwargs):
        return self.worktrees.get(work_item_id)

    # -- patch context -----------------------------------------------------

    @contextlib.contextmanager
    def patched(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(self.mod, "wl_show", side_effect=self._show)
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod, "wl_show_children", side_effect=self._show_children
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod, "wl_dep_blockers", side_effect=self._dep_blockers
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod, "phase_start", side_effect=self._handle_start
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod, "_invoke_implement", side_effect=self._invoke
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod,
                    "_discover_worktree",
                    side_effect=self._discover_worktree,
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod, "_has_worktree_changes", return_value=False
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod, "_probe_child_lock", return_value=None
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod.StatusLifecycle,
                    "update_status",
                    side_effect=self._update_status,
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod, "wl_add_comment", side_effect=self._add_comment
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod,
                    "is_code_freeze_active",
                    return_value=self.code_freeze,
                )
            )
            # Drive-side cleanup boundaries: fake worktree paths never exist,
            # and no real git/subprocess work is wanted from a unit test.
            stack.enter_context(
                mock.patch.object(self.mod, "_get_repo_root", return_value="/repo")
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod, "_worktree_has_uncommitted_changes", return_value=False
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod, "cleanup_worktree_processes", return_value={}
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod, "_remove_worktree", return_value=True
                )
            )
            stack.enter_context(
                mock.patch.object(
                    self.mod,
                    "_detect_stranded_child",
                    return_value={
                        "stranded": False,
                        "commit": "",
                        "evidence": "",
                        "reason": "",
                    },
                )
            )
            yield self

    # -- phase drivers -----------------------------------------------------

    def parent_round(self) -> dict:
        return self.mod.phase_parent(self.parent_id, json_output=True)

    def _auto_complete_started_blockers(self, new_starts: list[str]) -> int:
        """Simulate the standard per-item session finishing started blockers."""
        completed = 0
        for wid in new_starts:
            if wid == TARGET:
                continue
            item = self.items.get(wid, {})
            if item.get("status") == "in-progress":
                self._complete(wid)
                completed += 1
        return completed

    def run_parent_recursion(self, *, max_rounds: int = 12) -> list[dict]:
        """Drive ``phase_parent`` through the recursion until nothing moves."""
        reports: list[dict] = []
        with self.patched():
            for _ in range(max_rounds):
                before_started = len(self.started)
                before_state = _j(
                    {
                        wid: (item.get("status"), item.get("stage"))
                        for wid, item in self.items.items()
                    }
                )
                report = self.parent_round()
                reports.append(report)

                new_starts = self.started[before_started:]
                if any(
                    report.get(key)
                    for key in (
                        "blocked_auto_implement",
                        "cycle_detected",
                        "error",
                    )
                ):
                    break
                if report.get("success") is False:
                    break
                if report.get("parent_advanced"):
                    break
                if TARGET in new_starts:
                    break

                completed = self._auto_complete_started_blockers(new_starts)
                after_state = _j(
                    {
                        wid: (item.get("status"), item.get("stage"))
                        for wid, item in self.items.items()
                    }
                )
                if not new_starts and not completed and after_state == before_state:
                    # No forward progress: the current production code stops
                    # with a manual ``skip-blocked`` verdict.
                    break
        return reports

    def _record_spawn(self, child_id, worktree_path):
        """Record a spawn and simulate the child session's step-1 claim.

        The driven child claims the item while it is active; every terminal or
        abort outcome of the auto-started blocker must release that claim.
        """
        item = self.items.setdefault(child_id, _item(child_id))
        item["assignee"] = "implement"
        self.spawned.append(
            {
                "id": child_id,
                "worktree_path": worktree_path,
            }
        )

    def spawn_success(self, child_id, worktree_path, timeout, env, verbose=False):
        self._record_spawn(child_id, worktree_path)
        self._complete(child_id)
        return {"success": True, "returncode": 0, "reason": ""}

    def spawn_failure(self, reason: str):
        def _spawn(child_id, worktree_path, timeout, env, verbose=False):
            self._record_spawn(child_id, worktree_path)
            return {"success": False, "returncode": 1, "reason": reason}

        return _spawn

    def spawn_agent_blocked(self):
        def _spawn(child_id, worktree_path, timeout, env, verbose=False):
            self._record_spawn(child_id, worktree_path)
            return {
                "success": True,
                "returncode": 0,
                "reason": "",
                "agent_status": "blocked",
            }

        return _spawn

    def run_drive(self, spawner) -> dict:
        with self.patched():
            return self.mod.phase_drive(
                self.parent_id,
                json_output=True,
                no_refactor=True,
                spawn_session=spawner,
                parent_runner=lambda action, wid, **kw: self.parent_round(),
            )


def _basic_blocked_setup(
    mod,
    *,
    blockers: dict[str, list[str]],
    blocker_items: list[dict],
    target_status: str = "blocked",
) -> AutoBlockerSim:
    """Build a simulator with target child X held by external blocker IDs."""
    items = [
        _item(
            TARGET,
            status=target_status,
            stage="plan_complete",
            priority="high",
            sort_index=1,
        ),
        *blocker_items,
    ]
    edges = {
        wid: [_edge(bid) for bid in bids] for wid, bids in blockers.items()
    }
    return AutoBlockerSim(
        mod,
        child_ids=[TARGET],
        items=items,
        blockers=edges,
    )


# ===========================================================================
# AC1: recursion order — depth-first, dependency-edge/priority/creation order
# ===========================================================================


class TestRecursionOrder:
    def test_recursion_order_follows_the_declared_dependency_edge_order(
        self, implement_mod
    ):
        """Siblings are walked in the declared dependency-edge order (parent
        AC2 / V1 AC2: dependency-edge order first), and a blocker's own
        blocker is always implemented before it (depth-first)."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={
                TARGET: ["SA-BLOW001", "SA-BHIGH01"],
                "SA-BHIGH01": ["SA-BNEST01"],
            },
            blocker_items=[
                # Declared first as an edge: walked first even though it is
                # low priority and SA-BHIGH01 outranks it.
                _item(
                    "SA-BLOW001",
                    priority="low",
                    created_at="2026-01-01T00:00:00.000Z",
                ),
                _item(
                    "SA-BHIGH01",
                    priority="high",
                    created_at="2026-01-10T00:00:00.000Z",
                ),
                _item(
                    "SA-BNEST01",
                    priority="low",
                    created_at="2026-01-05T00:00:00.000Z",
                ),
            ],
        )

        reports = sim.run_parent_recursion()

        assert sim.started[:3] == [
            "SA-BLOW001",
            "SA-BNEST01",
            "SA-BHIGH01",
        ], f"unexpected recursion order: {sim.started}"
        assert _collect_auto_ids(reports)[:3] == [
            "SA-BLOW001",
            "SA-BNEST01",
            "SA-BHIGH01",
        ]
        # The resumed target is preceded by every blocker.
        if TARGET in sim.started:
            assert sim.started.index(TARGET) > sim.started.index("SA-BHIGH01")

    def test_declared_edge_order_wins_over_priority_and_creation_time(
        self, implement_mod
    ):
        """A blocker declared first is implemented first regardless of a lower
        priority and a later creation time (the declared edge order is the
        primary ordering key)."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLATE01", "SA-BEARLY1"]},
            blocker_items=[
                _item(
                    "SA-BLATE01",
                    priority="low",
                    created_at="2026-01-20T00:00:00.000Z",
                ),
                _item(
                    "SA-BEARLY1",
                    priority="critical",
                    created_at="2026-01-02T00:00:00.000Z",
                ),
            ],
        )

        reports = sim.run_parent_recursion()

        assert sim.started[:2] == ["SA-BLATE01", "SA-BEARLY1"]
        assert _collect_auto_ids(reports)[:2] == ["SA-BLATE01", "SA-BEARLY1"]


# ===========================================================================
# AC2: nested blockers (depth > 1)
# ===========================================================================


class TestNestedBlockers:
    def test_transitive_blocker_chain_is_auto_implemented_innermost_first(
        self, implement_mod
    ):
        """X → B1 → B2 → B3: B3 is implemented first, then B2, then B1,
        transitively before X resumes."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={
                TARGET: ["SA-B1"],
                "SA-B1": ["SA-B2"],
                "SA-B2": ["SA-B3"],
            },
            blocker_items=[
                _item("SA-B1", priority="high"),
                _item("SA-B2", priority="high"),
                _item("SA-B3", priority="high"),
            ],
        )

        reports = sim.run_parent_recursion()

        assert sim.started[:3] == ["SA-B3", "SA-B2", "SA-B1"]
        assert _collect_auto_ids(reports)[:3] == ["SA-B3", "SA-B2", "SA-B1"]
        # The innermost blocker must complete before its dependent starts.
        assert sim.started.index("SA-B3") < sim.started.index("SA-B2")
        assert sim.started.index("SA-B2") < sim.started.index("SA-B1")
        if TARGET in sim.started:
            assert sim.started.index("SA-B1") < sim.started.index(TARGET)


# ===========================================================================
# AC3: cycle detection
# ===========================================================================


class TestCycleDetection:
    def test_dependency_cycle_is_a_machine_readable_error_and_never_loops(
        self, implement_mod
    ):
        """X → B1 → B2 → B1: recursion fails fast with a structured error
        naming the cycle; no blocker is started more than once."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={
                TARGET: ["SA-CYC1"],
                "SA-CYC1": ["SA-CYC2"],
                "SA-CYC2": ["SA-CYC1"],
            },
            blocker_items=[
                _item("SA-CYC1", priority="high"),
                _item("SA-CYC2", priority="high"),
            ],
        )

        reports = sim.run_parent_recursion(max_rounds=6)

        assert len(reports) <= 6, "cycle detection must stop recursion, not loop"
        assert sim.started.count("SA-CYC1") <= 1
        assert sim.started.count("SA-CYC2") <= 1
        assert TARGET not in sim.started
        assert not any(r.get("parent_advanced") for r in reports)

        structured = [
            report.get(key)
            for report in reports
            for key in ("blocked_auto_implement", "cycle_detected", "error")
            if report.get(key)
        ]
        assert structured, (
            "dependency cycle must yield a machine-readable error field "
            f"(reports={_j(reports)[:1500]})"
        )
        assert "cycle" in _j(structured).lower() or "loop" in _j(structured).lower()
        assert "cycle" in _j(reports).lower()


# ===========================================================================
# AC4: ineligible scheduling-hold blocker
# ===========================================================================


class TestIneligibleBlocker:
    def test_scheduling_hold_blocker_stops_with_blocked_auto_implement(
        self, implement_mod
    ):
        """A blocker held by another agent's assignee is never started; the
        report names it in ``blocked_auto_implement`` with a reason."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-HELD01"]},
            blocker_items=[
                _item(
                    "SA-HELD01",
                    assignee="other-agent",
                    priority="high",
                )
            ],
        )

        reports = sim.run_parent_recursion()

        assert "SA-HELD01" not in sim.started
        assert "SA-HELD01" not in sim.start_attempts
        assert TARGET not in sim.started
        # The scheduling hold is not disturbed.
        assert sim.items["SA-HELD01"]["assignee"] == "other-agent"

        records = _blocked_auto_records(reports)
        held = [rec for rec in records if str(rec.get("id")) == "SA-HELD01"]
        assert held, (
            "expected blocked_auto_implement naming SA-HELD01 "
            f"(reports={_j(reports)[:1500]})"
        )
        reason = str(held[0].get("reason", "")).lower()
        assert reason, "blocked_auto_implement must carry a machine-readable reason"
        assert "assign" in reason or "hold" in reason


# ===========================================================================
# AC5: abort-on-blocker-failure
# ===========================================================================


class TestBlockerFailure:
    def test_failed_auto_implemented_blocker_aborts_parent_effort(
        self, implement_mod
    ):
        """When the eligible blocker's start fails, the parent effort aborts
        reporting the blocker id and the failure reason, and does not proceed
        to the target child."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-FAIL01", "SA-AFTER1"]},
            blocker_items=[
                _item("SA-FAIL01", priority="high"),
                _item("SA-AFTER1", priority="low"),
            ],
        )
        sim.fail_start["SA-FAIL01"] = "simulated blocker failure"

        reports = sim.run_parent_recursion(max_rounds=6)

        assert "SA-FAIL01" in sim.start_attempts
        assert TARGET not in sim.started
        # A failed blocker stops recursion; later blockers are not attempted.
        assert "SA-AFTER1" not in sim.started
        assert not any(r.get("parent_advanced") for r in reports)
        assert any(r.get("success") is False for r in reports), (
            f"expected a failed parent report (reports={_j(reports)[:1500]})"
        )
        blob = _j(reports)
        assert "SA-FAIL01" in blob
        assert "simulated blocker failure" in blob


# ===========================================================================
# AC6: drive no-longer-``skip-blocked`` path
# ===========================================================================


class TestDriveRecursion:
    def test_drive_recurses_into_eligible_blocker_instead_of_skip_blocked(
        self, implement_mod
    ):
        """An auto-implementable blocked child's blocker is spawned first, then
        the child resumes; ``drive`` no longer stops at ``skip-blocked``."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLK001"]},
            blocker_items=[_item("SA-BLK001", priority="high")],
        )

        report = sim.run_drive(sim.spawn_success)

        spawned_ids = [entry["id"] for entry in sim.spawned]
        assert spawned_ids[:2] == ["SA-BLK001", TARGET], (
            f"drive must spawn the blocker before the blocked child, got "
            f"{spawned_ids}"
        )
        assert report.get("parent_advanced") is True
        assert report.get("success") is True
        # No longer classified skip-blocked: neither the blocked child nor its
        # blocker is reported as a blocked_children stop.
        blocked_children = list(report.get("blocked_children") or [])
        assert TARGET not in blocked_children
        assert "SA-BLK001" not in blocked_children
        assert not any(
            str(detail.get("id")) == TARGET
            and detail.get("action") == "skip-blocked"
            for detail in report.get("blocked_child_details") or []
        )
        assert "SA-BLK001" in _collect_auto_ids([report]) or any(
            entry.get("id") == "SA-BLK001"
            for entry in report.get("children_driven", [])
        )


# ===========================================================================
# AC7: assignee release on every terminal outcome + drive failure abort
# ===========================================================================


class TestAssigneeRelease:
    def test_auto_started_blocker_assignee_released_after_success(
        self, implement_mod
    ):
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLK001"]},
            blocker_items=[_item("SA-BLK001", priority="high")],
        )

        report = sim.run_drive(sim.spawn_success)

        assert report.get("success") is True
        first_spawn = sim.spawned[0]
        assert first_spawn["id"] == "SA-BLK001"
        # It was claimed while running, then released on the terminal outcome.
        assert sim.items["SA-BLK001"]["assignee"] == ""
        assert sim.items[TARGET]["assignee"] == ""

    def test_auto_started_blocker_assignee_released_after_failure(
        self, implement_mod
    ):
        """A failed driven blocker session stops the effort with the blocker id
        and reason, and releases the blocker's claim."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLK001"]},
            blocker_items=[_item("SA-BLK001", priority="high")],
        )
        spawner = sim.spawn_failure("simulated blocker failure")

        report = sim.run_drive(spawner)

        assert [entry["id"] for entry in sim.spawned] == ["SA-BLK001"]
        assert report.get("failed_child") == "SA-BLK001"
        assert "simulated blocker failure" in _j(report)
        assert not report.get("parent_advanced")
        assert TARGET not in [entry["id"] for entry in sim.spawned]
        assert sim.items["SA-BLK001"]["assignee"] == ""

    def test_auto_started_blocker_assignee_released_after_abort(
        self, implement_mod
    ):
        """An auto-implemented blocker whose driven session reports ``blocked``
        aborts the effort and still releases its assignee claim."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLK001"]},
            blocker_items=[_item("SA-BLK001", priority="high")],
        )

        report = sim.run_drive(sim.spawn_agent_blocked())

        assert [entry["id"] for entry in sim.spawned] == ["SA-BLK001"]
        assert report.get("blocked_child") == "SA-BLK001"
        assert not report.get("parent_advanced")
        assert TARGET not in [entry["id"] for entry in sim.spawned]
        assert sim.items["SA-BLK001"]["assignee"] == ""


# ===========================================================================
# V4 drive wiring: report shape, pre-spawn eligibility, provenance
# ===========================================================================


class TestDriveAutoBlockerWiring:
    def test_drive_report_carries_auto_implemented_and_resumed_child(
        self, implement_mod
    ):
        """``drive --json`` reports ordered ``auto_implemented`` ids with
        outcomes and names the resumed child (V4 AC5, parent AC7/AC8)."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLK001"]},
            blocker_items=[_item("SA-BLK001", priority="high")],
        )

        report = sim.run_drive(sim.spawn_success)

        assert _collect_auto_ids([report]) == ["SA-BLK001"]
        entry = report["auto_implemented"][0]
        assert entry.get("outcome") == "completed"
        assert report.get("resumed_item") == TARGET
        # Provenance comment on the originally-attempted child links the
        # blocker id and its outcome (V4 AC6, parent AC5).
        assert any(
            wid == TARGET and "SA-BLK001" in comment and "outcome" in comment
            for wid, comment in sim.comments
        )

    def test_drive_pre_spawn_revalidation_stops_on_claim_conflict(
        self, implement_mod
    ):
        """A blocker that became ineligible between the parent plan and the
        spawn (another agent's claim) stops recursion with
        ``blocked_auto_implement`` (id + reason), spawns nothing and never
        clears the other agent's hold (V4 AC4, parent AC4)."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLK001"]},
            blocker_items=[_item("SA-BLK001", priority="high")],
        )
        original_start = sim._handle_start

        def _start_then_claim(wid, **kwargs):
            result = original_start(wid, **kwargs)
            if wid == "SA-BLK001":
                sim.items[wid]["assignee"] = "other-agent"
            return result

        sim._handle_start = _start_then_claim

        report = sim.run_drive(sim.spawn_success)

        assert sim.spawned == []
        assert report.get("success") is False
        assert not report.get("parent_advanced")
        assert sim.items["SA-BLK001"]["assignee"] == "other-agent"
        records = _blocked_auto_records([report])
        conflict = [r for r in records if r.get("id") == "SA-BLK001"]
        assert conflict, f"expected blocked_auto_implement: {report}"
        assert "assign" in str(conflict[0].get("reason", "")).lower()
        assert report.get("resumed_item") == TARGET
        # TARGET was never spawned behind its still-held blocker.
        assert TARGET not in [entry["id"] for entry in sim.spawned]

    def test_drive_pre_spawn_ineligibility_releases_our_claim(
        self, implement_mod
    ):
        """When the blocker becomes ineligible at the pre-spawn re-validation
        (a producer-review hold appeared), recursion stops and our own claim on
        the auto-started blocker is released — never an orphaned claim."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLK001"]},
            blocker_items=[_item("SA-BLK001", priority="high")],
        )
        original_start = sim._handle_start

        def _start_then_hold(wid, **kwargs):
            result = original_start(wid, **kwargs)
            if wid == "SA-BLK001":
                sim.items[wid]["assignee"] = "implement"
                sim.items[wid]["needsProducerReview"] = True
            return result

        sim._handle_start = _start_then_hold

        report = sim.run_drive(sim.spawn_success)

        assert sim.spawned == []
        assert report.get("success") is False
        assert sim.items["SA-BLK001"]["assignee"] == ""
        records = _blocked_auto_records([report])
        assert any(
            r.get("id") == "SA-BLK001"
            and "producer" in str(r.get("reason", "")).lower()
            for r in records
        ), f"expected producer-review reason: {records}"

    def test_drive_nested_blockers_implemented_innermost_first(
        self, implement_mod
    ):
        """A driven child's blocker that is itself blocked by an eligible
        blocker recurses depth-first: the innermost blocker is spawned first,
        then its dependant, then the child (V4 AC1/AC2)."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={
                TARGET: ["SA-B1"],
                "SA-B1": ["SA-B2"],
            },
            blocker_items=[
                _item("SA-B1", priority="high"),
                _item("SA-B2", priority="high"),
            ],
        )

        report = sim.run_drive(sim.spawn_success)

        assert [entry["id"] for entry in sim.spawned][:3] == [
            "SA-B2",
            "SA-B1",
            TARGET,
        ]
        assert _collect_auto_ids([report]) == ["SA-B2", "SA-B1"]
        assert report.get("parent_advanced") is True

    def test_drive_auto_implemented_blocker_outside_parent_tree_spawns(
        self, implement_mod
    ):
        """An eligible blocker belonging to another parent (not a direct
        child of the driven parent) is still spawned before the blocked
        child; the auto-implement path owns that ruling (V4 AC1/AC2)."""
        external = _item("SA-BLK001", priority="high")
        external["parentId"] = "SA-OTHERPARENT"
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLK001"]},
            blocker_items=[external],
        )

        report = sim.run_drive(sim.spawn_success)

        assert [entry["id"] for entry in sim.spawned][:2] == [
            "SA-BLK001",
            TARGET,
        ]
        assert report.get("parent_advanced") is True

    def test_drive_ineligible_blocker_retains_skip_blocked_vocabulary(
        self, implement_mod
    ):
        """An ineligible blocker (scheduling hold) keeps the manual
        ``skip-blocked`` / ``blocked_children`` vocabulary and spawns nothing
        (V4 AC3, parent AC6)."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-HELD01"]},
            blocker_items=[
                _item("SA-HELD01", assignee="other-agent", priority="high")
            ],
        )

        report = sim.run_drive(sim.spawn_success)

        assert sim.spawned == []
        assert not report.get("parent_advanced")
        assert TARGET in (report.get("blocked_children") or [])
        assert any(
            str(detail.get("id")) == TARGET
            and detail.get("action") == "skip-blocked"
            for detail in report.get("blocked_child_details") or []
        )
        records = _blocked_auto_records([report])
        assert any(r.get("id") == "SA-HELD01" for r in records)
        assert sim.items["SA-HELD01"]["assignee"] == "other-agent"


# ===========================================================================
# V3 parent wiring: plan gate, resumed child, report shape and provenance
# ===========================================================================


class TestParentRecursionProvenanceAndPlan:
    def test_non_plan_complete_blocker_is_planned_before_auto_start(
        self, implement_mod
    ):
        """A blocker that is not ``plan_complete`` runs the plan gate first,
        then starts; the blocker reaches the target before the target starts."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-PLAN001"]},
            blocker_items=[
                _item("SA-PLAN001", stage="intake_complete", priority="high")
            ],
        )

        reports = sim.run_parent_recursion()

        assert sim.planned[:1] == ["SA-PLAN001"]
        assert sim.started[:2] == ["SA-PLAN001", TARGET]
        first = reports[0]
        entry = (first.get("auto_implemented") or [])[0]
        assert entry.get("id") == "SA-PLAN001"
        assert entry.get("planned") is True

    def test_report_names_resumed_child_and_provenance_comment(
        self, implement_mod
    ):
        """The report carries the resumed child and the origin item receives a
        provenance comment linking the blocker id and its outcome; the edge is
        re-validated once the blocker reaches a terminal stage."""
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLK001"]},
            blocker_items=[_item("SA-BLK001", priority="high")],
        )

        reports = sim.run_parent_recursion()

        first = reports[0]
        assert first.get("resumed_item") == TARGET
        entry = (first.get("auto_implemented") or [])[0]
        assert entry.get("id") == "SA-BLK001"
        assert str(entry.get("outcome") or "")

        origin_comments = [
            comment
            for wid, comment in sim.comments
            if wid == TARGET and "SA-BLK001" in comment
        ]
        assert any("outcome" in c.lower() for c in origin_comments), (
            f"expected provenance comment on {TARGET}: {sim.comments}"
        )
        assert TARGET in sim.started
        assert any(
            wid == TARGET and "Stale block re-validated" in comment
            for wid, comment in sim.comments
        ), "expected the blocking edge to be re-validated after completion"

    def test_plan_failure_aborts_parent_effort_with_blocked_auto_implement(
        self, implement_mod
    ):
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-PLAN001"]},
            blocker_items=[
                _item("SA-PLAN001", stage="intake_complete", priority="high")
            ],
        )
        sim._handle_plan = lambda wid: {
            "success": False,
            "reason": "plan-failed",
            "message": "ill-defined blocker",
        }

        reports = sim.run_parent_recursion(max_rounds=4)

        assert "SA-PLAN001" not in sim.started
        assert TARGET not in sim.started
        assert any(r.get("success") is False for r in reports)
        records = _blocked_auto_records(reports)
        assert any(
            rec.get("id") == "SA-PLAN001"
            and "plan" in str(rec.get("reason", "")).lower()
            for rec in records
        ), f"expected blocked_auto_implement plan failure: {reports}"


# ===========================================================================
# AC8: IMPLEMENT_NO_AUTO_BLOCKERS=1 opt-out
# ===========================================================================


class TestOptOut:
    def test_opt_out_disables_recursion_and_retains_skip_blocked(
        self, implement_mod, monkeypatch
    ):
        """With ``IMPLEMENT_NO_AUTO_BLOCKERS=1`` the eligible blocker is not
        auto-implemented and the manual ``skip-blocked`` verdict is retained."""
        monkeypatch.setenv("IMPLEMENT_NO_AUTO_BLOCKERS", "1")
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLK001"]},
            blocker_items=[_item("SA-BLK001", priority="high")],
        )

        reports = sim.run_parent_recursion(max_rounds=3)

        assert "SA-BLK001" not in sim.started
        assert "SA-BLK001" not in sim.start_attempts
        assert TARGET not in sim.started
        assert _collect_auto_ids(reports) == []
        combined = [entry for r in reports for entry in r.get("children_processed", [])]
        target_entries = [
            entry for entry in combined if str(entry.get("id")) == TARGET
        ]
        assert target_entries, (
            f"expected a manual skip-blocked verdict (reports={_j(reports)[:1200]})"
        )
        assert any(
            entry.get("action") == "skip-blocked" for entry in target_entries
        )
        assert any(
            TARGET in (r.get("blocked_children") or []) for r in reports
        )

    def test_opt_out_disables_drive_recursion(self, implement_mod, monkeypatch):
        monkeypatch.setenv("IMPLEMENT_NO_AUTO_BLOCKERS", "1")
        sim = _basic_blocked_setup(
            implement_mod,
            blockers={TARGET: ["SA-BLK001"]},
            blocker_items=[_item("SA-BLK001", priority="high")],
        )

        report = sim.run_drive(sim.spawn_success)

        assert sim.spawned == []
        assert not report.get("parent_advanced")
        assert TARGET in (report.get("blocked_children") or [])
        assert "SA-BLK001" not in _j(report.get("children_driven", []))
