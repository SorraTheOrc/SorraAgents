"""Tests for the V1 auto-implement blocker eligibility gate and recursion engine.

Contract item: **SA-0MX28JKOG009Z0HV** (V1). Parent: **SA-0MX0JBRKG007ZJ8Z**.

The engine is the shared, read-only core that decides whether a blocker may be
auto-implemented (``auto_implement_eligible``) and walks blockers depth-first
in deterministic order (``build_auto_implement_plan``) with a plan gate,
explicit depth/visit bounds, cycle detection, the machine-readable verdict
vocabulary and the ``IMPLEMENT_NO_AUTO_BLOCKERS=1`` opt-out.

Tests drive the production functions with injected read-only lookups (no real
``wl`` calls, no worklog writes).
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement

OWNER = "SA-OWNER001"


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
    needs_producer_review: bool = False,
    description: str = "",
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
        "needsProducerReview": needs_producer_review,
        "description": description,
    }


def _edge(blocker_id: str, status: str = "open") -> dict:
    return {
        "id": blocker_id,
        "title": f"Blocker {blocker_id}",
        "status": status,
        "priority": "high",
        "direction": "depends-on",
    }


def _resolvers(items: dict[str, dict], edges: dict[str, list[str]]):
    """Return read-only ``show`` / ``dep_blockers`` callables over the fixtures."""

    def show(work_item_id: str) -> dict:
        item = items.get(work_item_id)
        return dict(item) if item is not None else {}

    def dep_blockers(work_item_id: str) -> list[dict]:
        return [_edge(bid) for bid in edges.get(work_item_id, [])]

    return show, dep_blockers


def _plan(
    items: dict[str, dict],
    edges: dict[str, list[str]],
    *,
    target: str | dict = OWNER,
    **kwargs,
) -> dict:
    show, dep_blockers = _resolvers(items, edges)
    kwargs.setdefault("code_freeze_active", False)
    kwargs.setdefault("agent", "implement")
    return implement.build_auto_implement_plan(
        target, show=show, dep_blockers=dep_blockers, **kwargs
    )


# ===========================================================================
# AC0: eligibility predicate
# ===========================================================================


class TestEligibilityPredicate:
    def test_clean_non_terminal_same_project_blocker_is_eligible(self):
        verdict = implement.auto_implement_eligible(
            _item("SA-BLOCK001"),
            owner_id=OWNER,
            agent="implement",
            code_freeze_active=False,
        )
        assert verdict["eligible"] is True
        assert verdict["reason"] == ""
        assert verdict["id"] == "SA-BLOCK001"

    def test_terminal_blocker_is_ineligible(self):
        verdict = implement.auto_implement_eligible(
            _item("SA-BLOCK001", status="completed"),
            owner_id=OWNER,
            code_freeze_active=False,
        )
        assert verdict["eligible"] is False
        assert verdict["reason"] == "terminal"

    def test_deleted_blocker_is_ineligible(self):
        verdict = implement.auto_implement_eligible(
            _item("SA-BLOCK001", deleted_by="Map"),
            owner_id=OWNER,
            code_freeze_active=False,
        )
        assert verdict["eligible"] is False
        assert verdict["reason"] == "deleted"

    def test_producer_review_hold_is_ineligible(self):
        verdict = implement.auto_implement_eligible(
            _item("SA-BLOCK001", needs_producer_review=True),
            owner_id=OWNER,
            code_freeze_active=False,
        )
        assert verdict["eligible"] is False
        assert verdict["reason"] == "needs-producer-review"

    def test_other_agent_assignee_is_a_scheduling_hold(self):
        verdict = implement.auto_implement_eligible(
            _item("SA-BLOCK001", assignee="other-agent"),
            owner_id=OWNER,
            agent="implement",
            code_freeze_active=False,
        )
        assert verdict["eligible"] is False
        assert verdict["reason"] == "assignee-hold"
        assert "other-agent" in verdict["detail"]

    def test_own_assignee_is_not_a_hold(self):
        verdict = implement.auto_implement_eligible(
            _item("SA-BLOCK001", assignee="implement"),
            owner_id=OWNER,
            agent="implement",
            code_freeze_active=False,
        )
        assert verdict["eligible"] is True

    def test_cross_repository_blocker_is_ineligible(self):
        verdict = implement.auto_implement_eligible(
            _item("VC-OTHER001"),
            owner_id=OWNER,
            code_freeze_active=False,
        )
        assert verdict["eligible"] is False
        assert verdict["reason"] == "cross-repository"

    def test_undeterminable_repository_fails_closed(self):
        for bad_id in ("", "-MISSING"):
            verdict = implement.auto_implement_eligible(
                _item(bad_id),
                owner_id=OWNER,
                code_freeze_active=False,
            )
            assert verdict["eligible"] is False, bad_id
            assert verdict["reason"] in (
                "unknown-repository",
                "unresolved",
            ), (bad_id, verdict)

        verdict = implement.auto_implement_eligible(
            _item("SA-BLOCK001"),
            owner_id="",
            code_freeze_active=False,
        )
        assert verdict["eligible"] is False
        assert verdict["reason"] == "unknown-repository"

    def test_code_freeze_makes_blocker_ineligible(self):
        verdict = implement.auto_implement_eligible(
            _item("SA-BLOCK001"),
            owner_id=OWNER,
            code_freeze_active=True,
        )
        assert verdict["eligible"] is False
        assert verdict["reason"] == "code-freeze"


# ===========================================================================
# AC1: deterministic depth-first recursion order
# ===========================================================================


class TestRecursionEngineOrder:
    def test_depth_first_order_follows_the_declared_dependency_edge_order(self):
        """Siblings are walked in the declared dependency-edge order (V1 AC2:
        dependency-edge order first), and a blocker's own blocker is always
        implemented before it (depth-first)."""
        items = {
            OWNER: _item(OWNER),
            "SA-BLOW001": _item("SA-BLOW001", priority="low", created_at="2026-01-01T00:00:00.000Z"),
            "SA-BHIGH01": _item("SA-BHIGH01", priority="high", created_at="2026-01-10T00:00:00.000Z"),
            "SA-BNEST01": _item("SA-BNEST01", priority="low", created_at="2026-01-05T00:00:00.000Z"),
        }
        edges = {
            # SA-BLOW001 is declared first, so it is implemented first even
            # though SA-BHIGH01 outranks it on priority and creation time.
            OWNER: ["SA-BLOW001", "SA-BHIGH01"],
            "SA-BHIGH01": ["SA-BNEST01"],
        }
        result = _plan(items, edges)
        assert result["success"] is True
        assert [s["id"] for s in result["auto_implemented"]] == [
            "SA-BLOW001",
            "SA-BNEST01",
            "SA-BHIGH01",
        ]
        assert result["resumed_item"] == OWNER
        assert result["blocked_auto_implement"] is None

    def test_declared_edge_order_wins_over_priority_and_creation_time(self):
        """An earlier-declared blocker is walked first regardless of a lower
        priority and a later creation time (V1 AC2: edge order is primary)."""
        items = {
            OWNER: _item(OWNER),
            "SA-LATE001": _item(
                "SA-LATE001",
                priority="low",
                created_at="2026-01-20T00:00:00.000Z",
            ),
            "SA-EARLY01": _item(
                "SA-EARLY01",
                priority="critical",
                created_at="2026-01-02T00:00:00.000Z",
            ),
        }
        edges = {OWNER: ["SA-LATE001", "SA-EARLY01"]}
        result = _plan(items, edges)
        assert [s["id"] for s in result["auto_implemented"]] == [
            "SA-LATE001",
            "SA-EARLY01",
        ]

    def test_order_key_tiebreaks_are_priority_then_creation_then_id(self):
        """The documented tie-breaks after the edge order are priority
        (critical first), then creation time, then id."""
        order_key = implement._auto_blocker_order_key
        shared_creation = "2026-01-01T00:00:00.000Z"
        # Same declaration slot -> priority decides.
        assert order_key(
            0, "SA-B", {"priority": "critical", "createdAt": "2026-02-01"}
        ) < order_key(
            0, "SA-A", {"priority": "low", "createdAt": shared_creation}
        )
        # Same priority and slot -> creation time decides.
        assert order_key(
            0, "SA-LATE", {"priority": "medium", "createdAt": "2026-01-20"}
        ) > order_key(
            0, "SA-EARLY", {"priority": "medium", "createdAt": shared_creation}
        )
        # Same priority and creation -> id decides.
        assert order_key(
            0, "SA-AAA0001", {"priority": "high", "createdAt": shared_creation}
        ) < order_key(
            0, "SA-BBB0001", {"priority": "high", "createdAt": shared_creation}
        )
        # A later declaration slot always sorts after an earlier one.
        assert order_key(
            1, "SA-AAA0001", {"priority": "critical", "createdAt": shared_creation}
        ) > order_key(
            0, "SA-ZZZ0001", {"priority": "low", "createdAt": "2027-01-01"}
        )

    def test_transitive_chain_is_innermost_first(self):
        items = {
            OWNER: _item(OWNER),
            "SA-B1": _item("SA-B1", priority="high"),
            "SA-B2": _item("SA-B2", priority="high"),
            "SA-B3": _item("SA-B3", priority="high"),
        }
        edges = {OWNER: ["SA-B1"], "SA-B1": ["SA-B2"], "SA-B2": ["SA-B3"]}
        result = _plan(items, edges)
        assert [s["id"] for s in result["auto_implemented"]] == [
            "SA-B3",
            "SA-B2",
            "SA-B1",
        ]

    def test_terminal_blockers_are_skipped_not_planned_or_blocked(self):
        items = {
            OWNER: _item(OWNER),
            "SA-DONE001": _item("SA-DONE001", status="completed"),
            "SA-OPEN001": _item("SA-OPEN001", priority="high"),
        }
        edges = {OWNER: ["SA-DONE001", "SA-OPEN001"]}
        result = _plan(items, edges)
        assert result["success"] is True
        assert [s["id"] for s in result["auto_implemented"]] == ["SA-OPEN001"]
        assert result["blocked_auto_implement"] is None

    def test_prose_blocked_by_is_resolved_alongside_edges(self):
        items = {
            OWNER: _item(OWNER, description="Blocked by: SA-PROSE01"),
            "SA-PROSE01": _item("SA-PROSE01", priority="high"),
        }
        result = _plan(items, {})
        assert result["success"] is True
        assert [s["id"] for s in result["auto_implemented"]] == ["SA-PROSE01"]

    def test_diamond_blocker_is_emitted_once(self):
        items = {
            OWNER: _item(OWNER),
            "SA-A": _item("SA-A", priority="high"),
            "SA-B": _item("SA-B", priority="medium"),
            "SA-SHARED": _item("SA-SHARED", priority="low"),
        }
        edges = {
            OWNER: ["SA-A", "SA-B"],
            "SA-A": ["SA-SHARED"],
            "SA-B": ["SA-SHARED"],
        }
        result = _plan(items, edges)
        ids = [s["id"] for s in result["auto_implemented"]]
        assert result["success"] is True
        assert ids.count("SA-SHARED") == 1
        assert ids.index("SA-SHARED") < ids.index("SA-A")
        assert ids.index("SA-SHARED") < ids.index("SA-B")


# ===========================================================================
# AC2: plan gate
# ===========================================================================


class TestDeletedBlocker:
    def test_deleted_blocker_stops_the_walk_with_blocked_auto_implement(self):
        """A soft-deleted blocker is ineligible and stops the walk with a
        machine-readable ``blocked_auto_implement`` (reason ``deleted``) —
        never a silent skip (V2 AC3, parent AC4)."""
        items = {
            OWNER: _item(OWNER),
            "SA-DEL001": _item("SA-DEL001", deleted_by="Map"),
        }
        result = _plan(items, {OWNER: ["SA-DEL001"]})
        assert result["success"] is False
        assert result["auto_implemented"] == []
        blocked = result["blocked_auto_implement"]
        assert blocked["id"] == "SA-DEL001"
        assert blocked["reason"] == "deleted"

    def test_status_deleted_blocker_also_stops_the_walk(self):
        """A blocker whose status is ``deleted`` follows the same path."""
        items = {
            OWNER: _item(OWNER),
            "SA-DEL002": _item("SA-DEL002", status="deleted"),
        }
        result = _plan(items, {OWNER: ["SA-DEL002"]})
        assert result["success"] is False
        blocked = result["blocked_auto_implement"]
        assert blocked["id"] == "SA-DEL002"
        assert blocked["reason"] == "deleted"


class TestPlanGate:
    def test_non_plan_complete_blocker_requires_plan_step(self):
        items = {
            OWNER: _item(OWNER),
            "SA-UNPLANNED": _item("SA-UNPLANNED", stage="intake_complete"),
        }
        result = _plan(items, {OWNER: ["SA-UNPLANNED"]})
        assert result["success"] is True
        step = result["auto_implemented"][0]
        assert step["id"] == "SA-UNPLANNED"
        assert step["action"] == "plan"

    def test_plan_complete_blocker_requires_implement_step(self):
        items = {OWNER: _item(OWNER), "SA-READY001": _item("SA-READY001")}
        result = _plan(items, {OWNER: ["SA-READY001"]})
        assert result["auto_implemented"][0]["action"] == "implement"

    def test_plan_runner_success_advances_to_implementation(self):
        items = {
            OWNER: _item(OWNER),
            "SA-UNPLANNED": _item("SA-UNPLANNED", stage="intake_complete"),
        }
        calls: list[str] = []

        def runner(work_item_id: str) -> dict:
            calls.append(work_item_id)
            return {"success": True, "work_item_id": work_item_id}

        result = _plan(items, {OWNER: ["SA-UNPLANNED"]}, plan_runner=runner)
        assert calls == ["SA-UNPLANNED"]
        assert result["success"] is True
        assert result["blocked_auto_implement"] is None
        assert result["auto_implemented"][0]["action"] == "implement"
        assert result["auto_implemented"][0]["planned"] is True

    def test_plan_runner_failure_blocks_with_id_and_reason(self):
        items = {
            OWNER: _item(OWNER),
            "SA-UNPLANNED": _item("SA-UNPLANNED", stage="intake_complete"),
        }
        result = _plan(
            items,
            {OWNER: ["SA-UNPLANNED"]},
            plan_runner=lambda wid: {
                "success": False,
                "reason": "ill-defined",
                "message": "acceptance criteria are not testable",
            },
        )
        assert result["success"] is False
        blocked = result["blocked_auto_implement"]
        assert blocked["id"] == "SA-UNPLANNED"
        assert blocked["reason"] == "ill-defined"
        assert "testable" in blocked["detail"]

    def test_plan_gate_precedes_implementation_for_nested_blockers(self):
        items = {
            OWNER: _item(OWNER),
            "SA-B1": _item("SA-B1", stage="plan_complete"),
            "SA-B2": _item("SA-B2", stage="intake_complete"),
        }
        calls: list[str] = []

        def runner(work_item_id: str) -> dict:
            calls.append(work_item_id)
            return {"success": True}

        result = _plan(items, {OWNER: ["SA-B1"], "SA-B1": ["SA-B2"]}, plan_runner=runner)
        assert calls == ["SA-B2"]
        assert [s["id"] for s in result["auto_implemented"]] == ["SA-B2", "SA-B1"]
        assert result["auto_implemented"][0]["action"] == "implement"
        assert result["auto_implemented"][1]["action"] == "implement"


# ===========================================================================
# AC3: bounds (max depth / max visits)
# ===========================================================================


class TestBounds:
    def test_max_depth_exceeded_returns_machine_readable_limit_error(self):
        items = {OWNER: _item(OWNER)}
        for idx in range(1, 6):
            wid = f"SA-D{idx}"
            items[wid] = _item(wid)
        edges = {OWNER: ["SA-D1"]}
        for idx in range(1, 5):
            edges[f"SA-D{idx}"] = [f"SA-D{idx + 1}"]

        result = _plan(items, edges, max_depth=2)
        assert result["success"] is False
        blocked = result["blocked_auto_implement"]
        assert blocked["reason"] == "max-depth"
        assert blocked["id"].startswith("SA-D")
        assert result["visits"] <= 5

    def test_max_visits_exceeded_returns_machine_readable_limit_error(self):
        items = {OWNER: _item(OWNER)}
        edges = {OWNER: []}
        for idx in range(1, 8):
            wid = f"SA-V{idx}"
            items[wid] = _item(wid)
            edges[OWNER].append(wid)

        result = _plan(items, edges, max_visits=3)
        assert result["success"] is False
        assert result["blocked_auto_implement"]["reason"] == "max-visits"
        assert result["visits"] == 4

    def test_default_bounds_terminate_a_large_graph(self):
        items = {OWNER: _item(OWNER)}
        edges = {OWNER: []}
        for idx in range(1, 80):
            wid = f"SA-N{idx:03d}"
            items[wid] = _item(wid)
            edges[OWNER].append(wid)

        result = _plan(items, edges)
        assert result["success"] is False
        assert result["blocked_auto_implement"]["reason"] == "max-visits"


# ===========================================================================
# AC4: cycle detection
# ===========================================================================


class TestCycleDetection:
    def test_dependency_cycle_is_reported_naming_the_cycle(self):
        items = {
            OWNER: _item(OWNER),
            "SA-CYC1": _item("SA-CYC1"),
            "SA-CYC2": _item("SA-CYC2"),
        }
        edges = {
            OWNER: ["SA-CYC1"],
            "SA-CYC1": ["SA-CYC2"],
            "SA-CYC2": ["SA-CYC1"],
        }
        result = _plan(items, edges, max_visits=50)
        assert result["success"] is False
        blocked = result["blocked_auto_implement"]
        assert blocked["reason"] == "dependency-cycle"
        cycle = result["cycle_detected"]
        assert cycle is not None
        assert "SA-CYC1" in cycle["path"] and "SA-CYC2" in cycle["path"]
        assert cycle["path"].split(" -> ")[0] == cycle["path"].split(" -> ")[-1]
        assert result["visits"] < 50

    def test_cycle_back_to_target_is_detected(self):
        items = {OWNER: _item(OWNER), "SA-CYC1": _item("SA-CYC1")}
        edges = {OWNER: ["SA-CYC1"], "SA-CYC1": [OWNER]}
        result = _plan(items, edges, max_visits=50)
        assert result["success"] is False
        assert result["blocked_auto_implement"]["reason"] == "dependency-cycle"
        assert OWNER in result["cycle_detected"]["path"]


# ===========================================================================
# AC5: read-only — never claims, creates worktrees or changes status
# ===========================================================================


class TestReadOnly:
    def test_engine_never_mutates_inputs_and_performs_no_writes(self, monkeypatch):
        items = {
            OWNER: _item(OWNER),
            "SA-B1": _item("SA-B1", priority="high"),
            "SA-B2": _item("SA-B2", stage="intake_complete"),
        }
        edges = {OWNER: ["SA-B1"], "SA-B1": ["SA-B2"]}
        before_items = copy.deepcopy(items)
        before_edges = copy.deepcopy(edges)

        def _forbid(*args, **kwargs):
            raise AssertionError("engine must not perform worklog writes")

        monkeypatch.setattr(implement, "wl_add_comment", _forbid)
        monkeypatch.setattr(implement.StatusLifecycle, "update_status", _forbid)

        result = _plan(items, edges)
        assert result["success"] is True
        assert items == before_items
        assert edges == before_edges
        assert set(result.keys()) >= {
            "success",
            "resumed_item",
            "auto_implemented",
            "blocked_auto_implement",
            "opt_out",
        }


# ===========================================================================
# AC6: IMPLEMENT_NO_AUTO_BLOCKERS=1 opt-out
# ===========================================================================


class TestOptOut:
    def test_opt_out_short_circuits_planning(self, monkeypatch):
        monkeypatch.setenv("IMPLEMENT_NO_AUTO_BLOCKERS", "1")
        items = {OWNER: _item(OWNER), "SA-BLOCK001": _item("SA-BLOCK001")}
        calls: list[str] = []

        def show(work_item_id: str) -> dict:
            calls.append(work_item_id)
            return dict(items.get(work_item_id, {}))

        result = implement.build_auto_implement_plan(
            OWNER,
            show=show,
            dep_blockers=lambda wid: [_edge("SA-BLOCK001")],
            code_freeze_active=False,
        )
        assert result["opt_out"] is True
        assert result["auto_implemented"] == []
        assert result["blocked_auto_implement"] is None
        assert calls == []

    def test_opt_out_helper_reads_env(self, monkeypatch):
        monkeypatch.delenv("IMPLEMENT_NO_AUTO_BLOCKERS", raising=False)
        assert implement.auto_implement_opt_out() is False
        monkeypatch.setenv("IMPLEMENT_NO_AUTO_BLOCKERS", "1")
        assert implement.auto_implement_opt_out() is True
        monkeypatch.setenv("IMPLEMENT_NO_AUTO_BLOCKERS", "0")
        assert implement.auto_implement_opt_out() is False


# ===========================================================================
# AC7: machine-readable result vocabulary
# ===========================================================================


class TestVocabulary:
    def test_success_vocabulary_shape(self):
        items = {OWNER: _item(OWNER), "SA-B1": _item("SA-B1")}
        result = _plan(items, {OWNER: ["SA-B1"]})
        assert result["success"] is True
        assert result["resumed_item"] == OWNER
        assert result["auto_implemented"] == [
            {
                "id": "SA-B1",
                "outcome": "planned",
                "action": "implement",
                "stage": "plan_complete",
                "planned": False,
            }
        ]
        assert result["blocked_auto_implement"] is None
        assert result["cycle_detected"] is None

    def test_blocked_vocabulary_carries_id_and_reason(self):
        items = {
            OWNER: _item(OWNER),
            "SA-HELD01": _item("SA-HELD01", assignee="other-agent"),
        }
        result = _plan(items, {OWNER: ["SA-HELD01"]})
        assert result["success"] is False
        blocked = result["blocked_auto_implement"]
        assert blocked["id"] == "SA-HELD01"
        assert blocked["reason"] == "assignee-hold"
        assert blocked["detail"]
        assert result["auto_implemented"] == []
        assert result["resumed_item"] == OWNER

    def test_cross_repo_blocker_blocks_recursion(self):
        items = {OWNER: _item(OWNER), "VC-OTHER001": _item("VC-OTHER001")}
        result = _plan(items, {OWNER: ["VC-OTHER001"]})
        assert result["success"] is False
        assert result["blocked_auto_implement"]["id"] == "VC-OTHER001"
        assert result["blocked_auto_implement"]["reason"] == "cross-repository"

    def test_unresolvable_blocker_fails_closed(self):
        items = {OWNER: _item(OWNER)}
        result = _plan(items, {OWNER: ["SA-MISSING1"]})
        assert result["success"] is False
        assert result["blocked_auto_implement"]["id"] == "SA-MISSING1"
        assert result["blocked_auto_implement"]["reason"] == "unresolved"

    def test_code_freeze_blocks_recursion(self):
        items = {OWNER: _item(OWNER), "SA-B1": _item("SA-B1")}
        result = _plan(items, {OWNER: ["SA-B1"]}, code_freeze_active=True)
        assert result["success"] is False
        assert result["blocked_auto_implement"]["id"] == "SA-B1"
        assert result["blocked_auto_implement"]["reason"] == "code-freeze"

    def test_held_blocker_stops_before_later_blockers(self):
        items = {
            OWNER: _item(OWNER),
            "SA-HELD01": _item("SA-HELD01", assignee="other-agent", priority="high"),
            "SA-AFTER1": _item("SA-AFTER1", priority="low"),
        }
        result = _plan(items, {OWNER: ["SA-HELD01", "SA-AFTER1"]})
        assert result["success"] is False
        assert result["blocked_auto_implement"]["id"] == "SA-HELD01"
        assert result["auto_implemented"] == []
