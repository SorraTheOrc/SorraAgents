
# <!-- REFACTOR-SA-0MYAMP411003N4YH
# smell: formatting
# severity: high
# description: Do not assign a `lambda` expression, use a `def`
# -->
"""Tests: audit runner batch drain mode.

Covers SA-0MTG5TP5Z008QBL5 (add batch drain mode to the audit runner):

- AC1: configurable N items (default 5) processed per dispatch window;
  batch activates when the batch queue holds >= 2 pending items, else
  single-item (backward compatible).
- AC2: strict priority + FIFO ordering among drained items.
- AC3: wall-clock budget enforcement (stop when budget exceeded or queue
  empty).
- AC4: the concurrency slot is released between items.
- AC5: observability metrics (batch_start, batch_end, items_processed,
  queue_remaining, items_included).
- AC6: integration-style coverage of the drain loop under saturation.

The batch drain operates on its OWN queue (``audit-batch``) holding
work-item ids — never ``audit:`` admission tickets — so it cannot disturb
a live launch's admission protocol (SA-0MTG5RYH8005RQNM).
"""

import contextlib
import json
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

# ---------------------------------------------------------------------------
# Ensure repo root is on sys.path (mirrors tests/conftest.py).
# ---------------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.wl_helpers import stateful_wl_side_effect
from shared.process_semaphore import ENV_LOCK_DIR, ENV_MAX_WORKERS
from shared.queue import Priority, PriorityQueue, _queue_file


@pytest.fixture(autouse=True)
def _isolate_queue_and_semaphore(tmp_path, monkeypatch):
    """Isolate queue + semaphore lock dirs and clear relevant env per test."""
    monkeypatch.setenv(ENV_LOCK_DIR, str(tmp_path / "locks"))
    monkeypatch.delenv(ENV_MAX_WORKERS, raising=False)
    monkeypatch.delenv("AUDIT_QUEUE_TIMEOUT", raising=False)
    monkeypatch.delenv("AUDIT_LOCK_TIMEOUT", raising=False)
    monkeypatch.delenv(audit_runner.AUDIT_BATCH_MAX_ITEMS_ENV, raising=False)
    monkeypatch.delenv(audit_runner.AUDIT_BATCH_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv(audit_runner.AUDIT_BATCH_DISABLE_ENV, raising=False)
    monkeypatch.delenv(audit_runner.AUDIT_BATCH_QUEUE_DEPTH_ENV, raising=False)
    monkeypatch.delenv(audit_runner.AUDIT_BATCH_PRIME_SCAN_LIMIT_ENV,
                       raising=False)
    monkeypatch.delenv(audit_runner.AUDIT_BATCH_DRAIN_ALL_ENV, raising=False)


def _batch_queue() -> PriorityQueue:
    return PriorityQueue(audit_runner.AUDIT_BATCH_QUEUE_NAME)


def _enqueue(item_id, priority, timestamp=None):
    _batch_queue().enqueue(item_id, priority, timestamp=timestamp)


def _recording_audit_one():
    """Return (records, audit_one) where audit_one records item/priority."""
    records = []

    def _audit_one(item_id, priority, worklog_root=None):
        records.append((item_id, priority, worklog_root))
        return 0

    return records, _audit_one


# ---------------------------------------------------------------------------
# AC1: multiple items per window + queue-depth activation threshold
# ---------------------------------------------------------------------------


def test_batch_drain_processes_multiple_items_in_one_window():
    """Three queued items are all drained in one pass (multi-item window)."""
    _enqueue("SA-A", Priority.MEDIUM, timestamp=time.monotonic() + 1.0)
    _enqueue("SA-B", Priority.MEDIUM, timestamp=time.monotonic() + 2.0)
    _enqueue("SA-C", Priority.MEDIUM, timestamp=time.monotonic() + 3.0)

    records, audit_one = _recording_audit_one()
    metrics = audit_runner._batch_drain_cycle(audit_one, max_items=5, timeout=60)

    assert [i for i, _, _ in records] == ["SA-A", "SA-B", "SA-C"]
    assert metrics["items_processed"] == 3
    assert metrics["queue_remaining"] == 0
    assert metrics["items_included"] == ["SA-A", "SA-B", "SA-C"]


def test_batch_drain_activates_at_queue_depth_two():
    """Batch triggers only at queue depth >= AUDIT_BATCH_MIN_QUEUE_DEPTH."""
    assert audit_runner._batch_drain_should_run(0) is False
    assert audit_runner._batch_drain_should_run(1) is False
    assert audit_runner._batch_drain_should_run(2) is True
    assert audit_runner._batch_drain_should_run(5) is True


def test_batch_drain_empty_queue_is_noop():
    """An empty batch queue drains zero items without error."""
    records, audit_one = _recording_audit_one()
    metrics = audit_runner._batch_drain_cycle(audit_one, max_items=5, timeout=60)
    assert records == []
    assert metrics["items_processed"] == 0
    assert metrics["queue_remaining"] == 0


def test_batch_max_items_configurable_via_env(monkeypatch):
    """AUDIT_BATCH_MAX_ITEMS overrides the default ceiling (AC1)."""
    assert audit_runner._resolve_batch_max_items() == 5
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_MAX_ITEMS_ENV, "3")
    assert audit_runner._resolve_batch_max_items() == 3
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_MAX_ITEMS_ENV, "0")
    assert audit_runner._resolve_batch_max_items() == 1  # clamped
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_MAX_ITEMS_ENV, "banana")
    assert audit_runner._resolve_batch_max_items() == 5  # invalid -> default


def test_batch_timeout_configurable_via_env(monkeypatch):
    """AUDIT_BATCH_TIMEOUT overrides the default 1800s budget (AC3)."""
    assert audit_runner._resolve_batch_timeout() == 1800.0
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_TIMEOUT_ENV, "42")
    assert audit_runner._resolve_batch_timeout() == 42.0
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_TIMEOUT_ENV, "banana")
    assert audit_runner._resolve_batch_timeout() == 1800.0  # invalid -> default


# ---------------------------------------------------------------------------
# AC2: strict priority + FIFO ordering
# ---------------------------------------------------------------------------


def test_batch_drain_priority_order_fifo_within_tier():
    """Drain order is critical > high > medium > low; FIFO within a tier."""
    _enqueue("SA-HI1", Priority.HIGH, timestamp=time.monotonic() + 1.0)
    _enqueue("SA-CRIT", Priority.CRITICAL, timestamp=time.monotonic() + 0.5)
    _enqueue("SA-MED", Priority.MEDIUM, timestamp=time.monotonic() + 1.0)
    _enqueue("SA-LO", Priority.LOW, timestamp=time.monotonic() + 1.0)
    _enqueue("SA-HI2", Priority.HIGH, timestamp=time.monotonic() + 2.0)

    records, audit_one = _recording_audit_one()
    audit_runner._batch_drain_cycle(audit_one, max_items=10, timeout=60)

    assert [i for i, _, _ in records] == [
        "SA-CRIT", "SA-HI1", "SA-HI2", "SA-MED", "SA-LO",
    ]
    # Each drained item carried the priority it was queued at (AC2).
    by_id = {item_id: (prio, root) for item_id, prio, root in records}
    assert by_id["SA-CRIT"][0] == Priority.CRITICAL
    assert by_id["SA-LO"][0] == Priority.LOW


# ---------------------------------------------------------------------------
# AC3: budget enforcement
# ---------------------------------------------------------------------------


def test_batch_drain_stops_at_max_items_any_priority():
    """More queued items than max_items: only max_items are drained, the
    rest stay queued for the next window."""
    for i in range(7):
        _enqueue(f"SA-{i}", Priority.MEDIUM, timestamp=time.monotonic() + float(i))

    records, audit_one = _recording_audit_one()
    metrics = audit_runner._batch_drain_cycle(audit_one, max_items=5, timeout=60)

    assert len(records) == 5
    assert metrics["items_processed"] == 5
    assert metrics["queue_remaining"] == 2


def test_batch_drain_stops_at_budget():
    """Wall-clock budget stops the loop mid-window: a slow audit_one eats
    the budget and remaining items stay queued."""
    import time

    for i in range(3):
        _enqueue(f"SA-{i}", Priority.MEDIUM, timestamp=time.monotonic() + float(i))

    records = []

    def _slow_audit_one(item_id, priority, worklog_root=None):
        records.append(item_id)
        time.sleep(0.4)  # each item burns most of the budget
        return 0

    # Budget 0.55s: item1 finishes at ~0.4, item2 at ~0.8; the loop-top
    # check after item2 (0.8 >= 0.55) stops before the 3rd item.
    metrics = audit_runner._batch_drain_cycle(
        _slow_audit_one, max_items=5, timeout=0.55
    )

    assert records == ["SA-0", "SA-1"]
    assert metrics["items_processed"] == 2
    assert metrics["queue_remaining"] == 1


# ---------------------------------------------------------------------------
# AC4: the concurrency slot is released between items
# ---------------------------------------------------------------------------

def test_batch_drain_releases_slot_between_items(monkeypatch):
    """With max_workers=1, each drained item's audit_one must acquire the
    audit semaphore successfully — proving the previous item released its
    slot before the next item was dequeued."""
    from shared.process_semaphore import Semaphore

    monkeypatch.setenv(ENV_MAX_WORKERS, "1")
    for i in range(3):
        _enqueue(f"SA-{i}", Priority.MEDIUM, timestamp=time.monotonic() + float(i))

    acquisitions = []

    def _slot_audit_one(item_id, priority, worklog_root=None):
        sem = Semaphore("audit", max_workers=1, timeout=5)
        acquired = sem.acquire(timeout=5)
        acquisitions.append(acquired)
        sem.release()
        return 0

    audit_runner._batch_drain_cycle(_slot_audit_one, max_items=5, timeout=60)

    assert acquisitions == [True, True, True], (
        f"slot not available between items: {acquisitions}"
    )


# ---------------------------------------------------------------------------
# AC5: observability metrics
# ---------------------------------------------------------------------------


def test_batch_drain_logs_metrics_line(capsys):
    """Each window emits one metrics line with all AC5 fields."""
    _enqueue("SA-1", Priority.MEDIUM, timestamp=time.monotonic() + 1.0)
    _enqueue("SA-2", Priority.MEDIUM, timestamp=time.monotonic() + 2.0)

    records, audit_one = _recording_audit_one()
    audit_runner._batch_drain_cycle(audit_one, max_items=5, timeout=60)
    assert len(records) == 2

    line = next(
        ln for ln in capsys.readouterr().err.splitlines()
        if "Audit batch drain:" in ln
    )
    assert "batch_start=20" in line  # ISO timestamp year prefix
    assert "batch_end=20" in line
    assert "items_processed=2" in line
    assert "queue_remaining=0" in line
    assert "items_included=['SA-1', 'SA-2']" in line


def test_batch_drain_metrics_line_emitted_even_when_empty(capsys):
    """A zero-item window still emits the metrics line (observability)."""
    records, audit_one = _recording_audit_one()
    audit_runner._batch_drain_cycle(audit_one, max_items=5, timeout=60)
    assert records == []
    line = next(
        ln for ln in capsys.readouterr().err.splitlines()
        if "Audit batch drain:" in ln
    )
    assert "items_processed=0" in line
    assert "items_included=[]" in line


# ---------------------------------------------------------------------------
# Defensive guards: no admission-ticket theft, no duplicates, skip primary
# ---------------------------------------------------------------------------


def test_batch_drain_skips_admission_tickets_and_primary():
    """The drain never audits `audit:` admission tickets or the caller's
    own primary item."""
    _enqueue("audit:SA-GHOST:999:1", Priority.CRITICAL, timestamp=time.monotonic())
    _enqueue("SA-PRIMARY", Priority.HIGH, timestamp=time.monotonic() + 0.5)
    _enqueue("SA-REAL", Priority.MEDIUM, timestamp=time.monotonic() + 1.0)
    # An idempotent re-enqueue of SA-REAL (same id) must not double-audit.
    _enqueue("SA-REAL", Priority.MEDIUM, timestamp=time.monotonic() + 1.5)

    records, audit_one = _recording_audit_one()
    audit_runner._batch_drain_cycle(
        audit_one, max_items=10, timeout=60,
        skip_ids=frozenset({"SA-PRIMARY"}),
    )

    assert records == [("SA-REAL", Priority.MEDIUM, None)]


# ---------------------------------------------------------------------------
# Queue priming from the in_review backlog
# ---------------------------------------------------------------------------


class _FakeCompletedProcess:
    returncode = 0
    stderr = ""

    def __init__(self, payload):
        self.stdout = json.dumps(payload)


def _in_review_item(item_id, priority, created_at):
    return {
        "id": item_id,
        "priority": priority,
        "createdAt": created_at,
        "stage": "in_review",
        "status": "completed",
        "auditResult": None,
    }


def test_enqueue_pending_audit_items_priority_and_age_order():
    """Priming enqueues oldest-first, critical-before-high-before-medium, and
    caps the batch at max_items."""
    items = [
        _in_review_item("SA-LOW", "low", "2026-08-20T00:00:00Z"),
        _in_review_item("SA-HIGH1", "high", "2026-08-18T00:00:00Z"),
        _in_review_item("SA-CRIT", "critical", "2026-08-19T00:00:00Z"),
        _in_review_item("SA-HIGH2", "high", "2026-08-17T00:00:00Z"),
        _in_review_item("SA-MED", "medium", "2026-08-21T00:00:00Z"),
    ]
    runner = mock.Mock()
    runner.return_value = _FakeCompletedProcess(
        {"success": True, "count": len(items), "workItems": items}
    )

    enqueued = audit_runner._enqueue_pending_audit_items(
        max_items=3, runner=runner
    )

    # Critical first; within high, oldest (SA-HIGH2 from Aug 17) first.
    assert enqueued == ["SA-CRIT", "SA-HIGH2", "SA-HIGH1"]
    queue = _batch_queue()
    assert len(queue) == 3
    # Dequeue all entries: order must match the enqueue (priority + FIFO).
    drained = []
    while True:
        entry = queue.dequeue(timeout=0)
        if entry is None:
            break
        drained.append(entry.item_id)
    assert drained == ["SA-CRIT", "SA-HIGH2", "SA-HIGH1"]


def test_enqueue_pending_audit_items_is_idempotent():
    """Re-priming must not duplicate already-queued work items."""
    items = [
        _in_review_item("SA-A", "high", "2026-08-18T00:00:00Z"),
        _in_review_item("SA-B", "medium", "2026-08-19T00:00:00Z"),
    ]
    runner = mock.Mock()
    runner.return_value = _FakeCompletedProcess(
        {"success": True, "count": len(items), "workItems": items}
    )

    audit_runner._enqueue_pending_audit_items(max_items=5, runner=runner)
    audit_runner._enqueue_pending_audit_items(max_items=5, runner=runner)

    queue = _batch_queue()
    assert len(queue) == 2


def test_enqueue_pending_audit_items_failure_is_best_effort():
    """A failing worklog query primes nothing and never raises."""
    runner = mock.Mock()
    runner.return_value = _FakeCompletedProcess({"success": False, "error": "boom"})
    enqueued = audit_runner._enqueue_pending_audit_items(max_items=5, runner=runner)
    assert enqueued == []
    assert len(_batch_queue()) == 0


# ---------------------------------------------------------------------------
# Trigger wiring: _maybe_run_batch_drain gates on queue depth, never recurses
# ---------------------------------------------------------------------------


def _fake_context(**overrides):
    ctx = mock.Mock(spec=audit_runner._AuditContext)
    ctx.issue_id = "SA-PRIMARY"
    defaults = {
        "persist": True,
        "timeout": None,
        "parent_timeout": None,
        "pi_bin": "pi",
        "model": None,
        "phase1_model": None,
        "model_source": "local",
        "runner": None,
        "json_mode": False,
        "debug_log": None,
        "force": False,
        "worklog_dir": None,
        "batch_phase2": False,
        "green_run": None,
        "audit_children": False,
        "max_child_audits": None,
        "run_tests": False,
        "no_execute": False,
        "max_citations_per_ac": None,
        "child_in_main_slot": False,
    }
    for k, v in defaults.items():
        setattr(ctx, k, overrides.get(k, v))
    return ctx


def test_maybe_run_batch_drain_runs_when_backlogged(tmp_path, monkeypatch, capsys):
    """Queue depth >= 2 triggers a drain over the batch queue with the
    primary item skipped, scoped to the audited item's owning root."""
    root = str(tmp_path)
    _enqueue_with_root("SA-Q1", Priority.HIGH, root,
                       timestamp=time.monotonic() + 1.0)
    _enqueue_with_root("SA-Q2", Priority.MEDIUM, root,
                       timestamp=time.monotonic() + 2.0)

    records = []

    def _audit_one(item_id, priority, worklog_root=None):
        records.append(item_id)
        return 0

    monkeypatch.setattr(
        audit_runner, "_batch_audit_one", lambda ctx: _audit_one
    )
    audit_runner._maybe_run_batch_drain(
        _fake_context(worklog_dir=str(tmp_path / ".worklog"))
    )

    assert records == ["SA-Q1", "SA-Q2"]
    line = next(
        ln for ln in capsys.readouterr().err.splitlines()
        if "Audit batch drain:" in ln
    )
    assert "items_processed=2" in line


def test_maybe_run_batch_drain_noop_when_queue_shallow():
    """Depth < 2: no drain runs (backward-compatible single item)."""
    _enqueue("SA-ONLY", Priority.MEDIUM, timestamp=time.monotonic() + 1.0)
    with mock.patch.object(audit_runner, "_batch_drain_cycle",
                           wraps=audit_runner._batch_drain_cycle) as cycle:
        audit_runner._maybe_run_batch_drain(_fake_context())
        assert cycle.call_count == 0


def test_batch_drain_enabled_only_reports_hard_disable(monkeypatch):
    """``_batch_drain_enabled`` is a hard-disable check, never a trigger
    (SA-0MWY4MA1G0079P5S): it only says whether an explicitly requested
    drain is allowed to run; ``AUDIT_BATCH_DRAIN=0`` blocks every request.
    """
    # Unset / any non-"0" value = hard-disable NOT active (does not mean
    # "drain automatically" — the caller must request the drain).
    assert audit_runner._batch_drain_enabled() is True
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_DISABLE_ENV, "1")
    assert audit_runner._batch_drain_enabled() is True
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_DISABLE_ENV, "true")
    assert audit_runner._batch_drain_enabled() is True
    # "0" is the one value that disables an explicitly requested drain.
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_DISABLE_ENV, "0")
    assert audit_runner._batch_drain_enabled() is False


def test_batch_audit_one_never_recurses(monkeypatch):
    """The drained-item callback invokes cmd_issue with batch_drain=False
    so the batch drain cannot recurse into itself."""
    sentinel_runner = lambda cmd: None  # opaque passthrough
    ctx = _fake_context(runner=sentinel_runner)
    calls = []

    def _fake_cmd_issue(item_id, **kwargs):
        calls.append((item_id, kwargs))
        return 0

    monkeypatch.setattr(audit_runner, "cmd_issue", _fake_cmd_issue)
    callback = audit_runner._batch_audit_one(ctx)
    rc = callback("SA-DRAINED", Priority.HIGH)

    assert rc == 0
    assert len(calls) == 1
    item_id, kwargs = calls[0]
    assert item_id == "SA-DRAINED"
    assert kwargs["batch_drain"] is False
    assert kwargs["no_checkpoint"] is True
    assert kwargs["runner"] is sentinel_runner  # inherits origin runner
    assert kwargs["persist"] is True  # inherits origin persistence

# ---------------------------------------------------------------------------
# Cross-project batch queue (LP-0MW96A9GW009KVF7, parent LP-0MW0KZUJP0019SLS
# AC2/AC3/AC4)
# ---------------------------------------------------------------------------


def _enqueue_with_root(item_id, priority, project_root, timestamp=None):
    _batch_queue().enqueue(
        item_id, priority, project_root=project_root, timestamp=timestamp
    )


def test_drain_routes_each_item_to_its_own_project_root():
    """AC3: a drain from repo A audits a repo-B item against repo B's root.

    The callback receives the entry's project_root so it can route the item's
    worklog operations to the owning project, never a shared default.
    """
    _enqueue_with_root("SA-A", Priority.MEDIUM, "/home/rgardler/projects/SorraAgents")
    _enqueue_with_root("LP-B", Priority.MEDIUM, "/home/rgardler/projects/llm")
    _enqueue_with_root("WL-C", Priority.MEDIUM, "/home/rgardler/projects/ContextHub")

    records, audit_one = _recording_audit_one()
    metrics = audit_runner._batch_drain_cycle(audit_one, max_items=5, timeout=60)

    by_id = {item_id: (prio, root) for item_id, prio, root in records}
    assert by_id["SA-A"][1] == "/home/rgardler/projects/SorraAgents"
    assert by_id["LP-B"][1] == "/home/rgardler/projects/llm"
    assert by_id["WL-C"][1] == "/home/rgardler/projects/ContextHub"
    assert metrics["items_processed"] == 3


def test_drain_legacy_entry_without_root_keeps_none_routing():
    """AC5: an entry with no project_root keeps today's single-root path."""
    _enqueue("SA-LEGACY", Priority.MEDIUM)
    records, audit_one = _recording_audit_one()
    audit_runner._batch_drain_cycle(audit_one, max_items=5, timeout=60)
    assert records == [("SA-LEGACY", Priority.MEDIUM, None)]


def test_batch_metrics_report_projects_included_per_project():
    """AC4: the drain reports which projects contributed (per-project map)."""
    _enqueue_with_root("SA-A", Priority.MEDIUM, "/home/rgardler/projects/SorraAgents")
    _enqueue_with_root("SA-B", Priority.MEDIUM, "/home/rgardler/projects/SorraAgents")
    _enqueue_with_root("LP-C", Priority.MEDIUM, "/home/rgardler/projects/llm")

    _records, audit_one = _recording_audit_one()
    metrics = audit_runner._batch_drain_cycle(audit_one, max_items=5, timeout=60)

    assert metrics["items_included"] == ["SA-A", "SA-B", "LP-C"]
    assert metrics["projects_included"] == {
        "/home/rgardler/projects/SorraAgents": ["SA-A", "SA-B"],
        "/home/rgardler/projects/llm": ["LP-C"],
    }


def test_batch_metrics_line_includes_project_contributions(capsys):
    """AC4: the stderr metrics line names each contributing project."""
    _enqueue_with_root("SA-A", Priority.HIGH, "/home/rgardler/projects/SorraAgents")
    _enqueue_with_root("LP-B", Priority.MEDIUM, "/home/rgardler/projects/llm")

    _records, audit_one = _recording_audit_one()
    audit_runner._batch_drain_cycle(audit_one, max_items=5, timeout=60)

    err = capsys.readouterr().err
    line = next(ln for ln in err.splitlines() if "Audit batch drain:" in ln)
    assert "items_included=['SA-A', 'LP-B']" in line
    assert "projects_included={'/home/rgardler/projects/SorraAgents': ['SA-A'], '/home/rgardler/projects/llm': ['LP-B']}" in line


def test_enqueue_pending_audit_items_stamps_owning_project_root():
    """AC1/AC3: priming stamps each entry with its owning project root."""
    runner = _wl_runner_returning([{
        "workItems": [{"id": "SA-P1", "priority": "high",
                        "createdAt": "2026-11-01T00:00:00Z"}],
    }])

    def _fake_owning(item_id, worklog_dir=None):
        return Path("/home/rgardler/projects/SorraAgents")

    monkeypatch = __import__("pytest").MonkeyPatch()
    monkeypatch.setattr(audit_runner, "_resolve_owning_project_root", _fake_owning)
    try:
        enqueued = audit_runner._enqueue_pending_audit_items(
            max_items=5, runner=runner, worklog_dir="/tmp/whatever/.worklog"
        )
    finally:
        monkeypatch.undo()

    assert enqueued == ["SA-P1"]
    entry = _batch_queue().dequeue(timeout=1.0)
    assert entry is not None
    assert entry.item_id == "SA-P1"
    assert entry.project_root == "/home/rgardler/projects/SorraAgents"


def _wl_runner_returning(stdout_payloads):
    """Build a Runner whose stdout returns *stdout_payloads* in sequence."""
    import subprocess

    iterator = iter(stdout_payloads)

    def _runner(cmd):
        payload = next(iterator, {})
        return subprocess.CompletedProcess(
            list(cmd), 0, stdout=json.dumps(payload), stderr=""
        )

    return _runner



# ---------------------------------------------------------------------------
# SA-0MWY4MA1G0079P5S: `issue <id>` audits only its own item by default.
# The post-audit drain is an explicit opt-in (`--batch-drain`); the
# `AUDIT_BATCH_DRAIN` env var is only ever a hard disable of an already
# requested drain, never a trigger.
# ---------------------------------------------------------------------------

_SELF_ID = "SA-SELF"


def _single_item_worklog_runner(state):
    """Deterministic Runner serving one childless ``cmd_issue`` pipeline.

    The worklog mock is stateful so the post-update lifecycle readback sees
    the state a real ``wl update`` would have applied. ``state`` carries the
    persisted-audit flag so the post-persist readback can return an audit
    object referencing the audited item.
    """
    def _side_effect(cmd):
        cmd_str = " ".join(cmd)
        work_item = {
            "id": _SELF_ID,
            "description": "## Acceptance Criteria\n- AC1: criterion",
            "status": "open",
            "stage": "plan_complete",
            "updatedAt": "2026-08-01T00:00:00.000Z",
        }
        if "audit-show" in cmd_str:
            audit = None
            if state.get("persisted"):
                audit = {
                    "auditedAt": "2026-08-02T00:00:00.000Z",
                    "rawOutput": (
                        f"Ready to close: Yes\n\n## Summary\n"
                        f"Audit report for work item {_SELF_ID}\nall met"
                    ),
                }
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True, "audit": audit}),
                stderr="",
            )
        if "update" in cmd_str:
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )
        if "show" in cmd_str and "--children" in cmd_str:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "success": True, "workItem": work_item, "children": [],
                }),
                stderr="",
            )
        if "show" in cmd_str:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True, "workItem": work_item}),
                stderr="",
            )
        if cmd_str.startswith("git rev-parse"):
            return SimpleNamespace(
                returncode=0, stdout=("a" * 40) + "\n", stderr="",
            )
        if cmd_str.startswith("git "):
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"success": True}), stderr="",
        )

    return mock.Mock(side_effect=stateful_wl_side_effect(_side_effect))


def _run_single_item_audit(*, persist, batch_drain=None, extra_patches=(),
                          command_recorder=None):
    """Run the real ``cmd_issue`` pipeline once with model calls mocked.

    The unrelated merge gate is stubbed (it has its own suite); every other
    phase runs for real so the tail trigger is exercised end-to-end. The
    default ``batch_drain=None`` mirrors the CLI default.

    When *command_recorder* is a list, every ``wl`` command issued through the
    injected Runner is appended to it as a space-joined string, so a test can
    assert that no command for a foreign work item is ever issued.

    Returns ``(rc, persisted_reports)``.
    """
    state = {"persisted": False}
    persisted = []

    def _fake_persist(item_id, report, **kwargs):
        persisted.append((item_id, report))
        state["persisted"] = True
        return 0

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(
            audit_runner, "_phase_merge_gate", return_value=None))
        stack.enter_context(mock.patch.object(
            audit_runner,
            "_call_pi_and_maybe_log",
            return_value={
                "extracted_text": (
                    '[{"index": 0, "verdict": "met", "evidence": "ok"}]'
                ),
                "verdict": "met",
                "evidence": "ok",
            },
        ))
        stack.enter_context(mock.patch(
            "code_review.scripts.code_quality.run_code_quality",
            return_value={"success": True, "findings": [], "fixes_applied": 0},
        ))
        stack.enter_context(mock.patch.object(
            audit_runner, "persist_audit", side_effect=_fake_persist))
        for patcher in extra_patches:
            stack.enter_context(patcher)
        base_runner = _single_item_worklog_runner(state)
        if command_recorder is None:
            runner = base_runner
        else:
            def runner(cmd):
                command_recorder.append(" ".join(cmd))
                return base_runner(cmd)
        rc = audit_runner.cmd_issue(
            _SELF_ID,
            persist=persist,
            batch_drain=batch_drain,
            no_checkpoint=True,
            runner=runner,
        )
    return rc, persisted


def _drain_spy():
    """Patch the drain entry points so a test can assert they are unused."""
    drain_calls: list[str] = []
    cycle_calls: list[dict] = []
    patches = [
        mock.patch.object(
            audit_runner,
            "_maybe_run_batch_drain",
            side_effect=lambda ctx: drain_calls.append(ctx.issue_id),
        ),
        mock.patch.object(
            audit_runner,
            "_batch_drain_cycle",
            side_effect=lambda **kwargs: cycle_calls.append(kwargs),
        ),
    ]
    return drain_calls, cycle_calls, patches


def test_cmd_issue_default_audits_only_itself_and_leaves_queue():
    """AC1: with two foreign entries queued, a default invocation drains
    nothing — it neither calls ``_maybe_run_batch_drain`` nor
    ``_batch_drain_cycle``, audits none of them and leaves them queued."""
    _enqueue("LP-FOREIGN1", Priority.HIGH, timestamp=time.monotonic() + 1.0)
    _enqueue("WL-FOREIGN2", Priority.MEDIUM, timestamp=time.monotonic() + 2.0)

    drain_calls, cycle_calls, patches = _drain_spy()
    rc, persisted = _run_single_item_audit(persist=False, extra_patches=patches)

    assert rc == 0
    assert drain_calls == []
    assert cycle_calls == []
    assert persisted == []
    # Every foreign entry is still queued (untouched, not audited).
    assert len(_batch_queue()) == 2


def _settled_report(report):
    """Drop the per-run reliability telemetry line from a persisted report.

    ``AUDIT_RELIABILITY_SUMMARY`` carries volatile fields (``run_id``,
    ``started_at``, ``elapsed_seconds``) and is not part of the verdict; the
    remaining report text is deterministic for a fixed work item.
    """
    return "\n".join(
        line for line in report.splitlines()
        if not line.startswith("AUDIT_RELIABILITY_SUMMARY")
    )


def test_cmd_issue_default_verdict_identical_with_foreign_entries(monkeypatch):
    """AC1: queue contents never change a default run's exit code or the
    verdict it persists — the foreign-queue run is identical to the
    empty-queue run."""
    rc_empty, persisted_empty = _run_single_item_audit(persist=True)

    # Even if the depth predicate would activate, the default must not drain.
    monkeypatch.setattr(
        audit_runner, "_batch_drain_should_run", lambda depth: True
    )
    _enqueue("LP-FOREIGN1", Priority.HIGH, timestamp=time.monotonic() + 1.0)
    _enqueue("WL-FOREIGN2", Priority.MEDIUM, timestamp=time.monotonic() + 2.0)

    rc_foreign, persisted_foreign = _run_single_item_audit(persist=True)

    assert rc_foreign == rc_empty == 0
    assert [item_id for item_id, _ in persisted_empty] == [_SELF_ID]
    assert [item_id for item_id, _ in persisted_foreign] == [_SELF_ID]
    assert (
        [(item_id, _settled_report(report)) for item_id, report in persisted_foreign]
        == [(item_id, _settled_report(report)) for item_id, report in persisted_empty]
    )
    assert len(_batch_queue()) == 2


@pytest.mark.parametrize("env_value", [None, "1"])
def test_cmd_issue_default_never_drains_even_when_env_not_zero(
        monkeypatch, env_value):
    """AC2: neither the default invocation (``batch_drain=None``) nor any
    ``AUDIT_BATCH_DRAIN`` value other than ``0`` can trigger the drain."""
    if env_value is None:
        monkeypatch.delenv(audit_runner.AUDIT_BATCH_DISABLE_ENV, raising=False)
    else:
        monkeypatch.setenv(audit_runner.AUDIT_BATCH_DISABLE_ENV, env_value)
    _enqueue("LP-FOREIGN1", Priority.HIGH, timestamp=time.monotonic() + 1.0)
    _enqueue("WL-FOREIGN2", Priority.MEDIUM, timestamp=time.monotonic() + 2.0)

    drain_calls, cycle_calls, patches = _drain_spy()
    rc, _ = _run_single_item_audit(persist=False, extra_patches=patches)

    assert rc == 0
    assert drain_calls == []
    assert cycle_calls == []
    assert len(_batch_queue()) == 2


def test_cmd_issue_explicit_batch_drain_runs(monkeypatch):
    """AC2: an explicit ``--batch-drain`` (batch_drain=True) requests the
    post-audit drain and it runs when not hard-disabled."""
    monkeypatch.delenv(audit_runner.AUDIT_BATCH_DISABLE_ENV, raising=False)

    drain_calls, _cycle_calls, patches = _drain_spy()
    rc, _ = _run_single_item_audit(
        persist=False, batch_drain=True, extra_patches=patches,
    )

    assert rc == 0
    assert drain_calls == [_SELF_ID]


def test_cmd_issue_no_batch_drain_flag_stays_off():
    """AC2/AC3: ``--no-batch-drain`` (batch_drain=False) keeps the drain off
    even when the queue is backlogged."""
    _enqueue("LP-FOREIGN1", Priority.HIGH, timestamp=time.monotonic() + 1.0)
    _enqueue("WL-FOREIGN2", Priority.MEDIUM, timestamp=time.monotonic() + 2.0)

    drain_calls, cycle_calls, patches = _drain_spy()
    rc, _ = _run_single_item_audit(
        persist=False, batch_drain=False, extra_patches=patches,
    )

    assert rc == 0
    assert drain_calls == []
    assert cycle_calls == []
    assert len(_batch_queue()) == 2


def test_cmd_issue_explicit_batch_drain_hard_disabled_by_env_zero(monkeypatch):
    """AC3: ``AUDIT_BATCH_DRAIN=0`` still blocks an explicitly requested
    ``--batch-drain`` run (hard disable preserved)."""
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_DISABLE_ENV, "0")
    _enqueue("LP-FOREIGN1", Priority.HIGH, timestamp=time.monotonic() + 1.0)
    _enqueue("WL-FOREIGN2", Priority.MEDIUM, timestamp=time.monotonic() + 2.0)

    drain_calls, cycle_calls, patches = _drain_spy()
    rc, _ = _run_single_item_audit(
        persist=False, batch_drain=True, extra_patches=patches,
    )

    assert rc == 0
    assert drain_calls == []
    assert cycle_calls == []
    assert len(_batch_queue()) == 2


# ---------------------------------------------------------------------------
# SA-0MWY4MDMY004DPMT: an explicit issue-run drain is scoped to the audited
# item's owning project. Foreign and rootless legacy entries stay queued,
# are never dropped, and are counted as skips in the metrics line.
# ---------------------------------------------------------------------------

_SA_ROOT = "/home/rgardler/projects/SorraAgents"
_FOREIGN_ROOT = "/home/rgardler/projects/tce-the-rising"


def test_scoped_drain_audits_only_matching_project_and_skips_others():
    """AC2: only entries owned by the scope root are audited; foreign and
    rootless legacy entries remain queued and are counted as skips."""
    _enqueue_with_root("SA-A", Priority.HIGH, _SA_ROOT,
                       timestamp=time.monotonic() + 1.0)
    _enqueue_with_root("RISE-B", Priority.CRITICAL, _FOREIGN_ROOT,
                       timestamp=time.monotonic() + 2.0)
    _enqueue("LEGACY-C", Priority.MEDIUM, timestamp=time.monotonic() + 3.0)

    records, audit_one = _recording_audit_one()
    metrics = audit_runner._batch_drain_cycle(
        audit_one, max_items=5, timeout=60, scope_root=_SA_ROOT,
    )

    assert [item_id for item_id, _, _ in records] == ["SA-A"]
    assert metrics["items_processed"] == 1
    assert metrics["items_included"] == ["SA-A"]
    assert metrics["skipped_foreign"] == 1
    assert metrics["skipped_unattributed"] == 1
    assert metrics["queue_remaining"] == 2
    # Skipped entries are still queued for their own project's drain.
    remaining = {e.item_id for e in _batch_queue()._list_entries()}
    assert remaining == {"RISE-B", "LEGACY-C"}


def test_scoped_drain_reports_skip_counts_in_metrics_line(capsys):
    """AC3: the stderr metrics line carries skipped_foreign and
    skipped_unattributed alongside the existing fields."""
    _enqueue_with_root("SA-A", Priority.HIGH, _SA_ROOT,
                       timestamp=time.monotonic() + 1.0)
    _enqueue_with_root("RISE-B", Priority.HIGH, _FOREIGN_ROOT,
                       timestamp=time.monotonic() + 2.0)
    _enqueue("LEGACY-C", Priority.HIGH, timestamp=time.monotonic() + 3.0)

    _records, audit_one = _recording_audit_one()
    audit_runner._batch_drain_cycle(
        audit_one, max_items=5, timeout=60, scope_root=_SA_ROOT,
    )

    line = next(ln for ln in capsys.readouterr().err.splitlines()
                if "Audit batch drain:" in ln)
    assert "items_processed=1" in line
    assert "skipped_foreign=1" in line
    assert "skipped_unattributed=1" in line
    assert "queue_remaining=2" in line
    assert "items_included=['SA-A']" in line


def test_scoped_drain_is_idempotent_and_preserves_skipped_entries():
    """AC3 (parent): repeated scoped runs never drop or mutate skips.

    The first run audits the in-scope entry; a second run audits nothing and
    leaves the skipped entry files byte-for-byte equivalent for their own
    project's drain.
    """
    _enqueue_with_root("SA-A", Priority.MEDIUM, _SA_ROOT,
                       timestamp=time.monotonic() + 1.0)
    _enqueue_with_root("RISE-B", Priority.MEDIUM, _FOREIGN_ROOT,
                       timestamp=time.monotonic() + 2.0)
    _enqueue("LEGACY-C", Priority.MEDIUM, timestamp=time.monotonic() + 3.0)

    queue = _batch_queue()

    def _snapshot():
        return {
            e.item_id: (queue._queue_dir / _queue_file(e.item_id)).read_bytes()
            for e in queue._list_entries()
        }

    records, audit_one = _recording_audit_one()
    first = audit_runner._batch_drain_cycle(
        audit_one, max_items=5, timeout=60, scope_root=_SA_ROOT,
    )
    assert [i for i, _, _ in records] == ["SA-A"]
    assert first["skipped_foreign"] == 1
    assert first["skipped_unattributed"] == 1
    preserved = _snapshot()

    second = audit_runner._batch_drain_cycle(
        audit_one, max_items=5, timeout=60, scope_root=_SA_ROOT,
    )
    assert [i for i, _, _ in records] == ["SA-A"]  # nothing new audited
    assert second["items_processed"] == 0
    assert second["skipped_foreign"] == 1
    assert second["skipped_unattributed"] == 1
    # Skipped entry files are unchanged (never rewritten or dropped).
    assert _snapshot() == preserved


def test_scoped_drain_with_undeterminable_root_audits_nothing():
    """AC4: when the audited item's owning root is undeterminable the
    explicit drain audits nothing and reports every entry as a skip."""
    _enqueue_with_root("SA-A", Priority.HIGH, _SA_ROOT,
                       timestamp=time.monotonic() + 1.0)
    _enqueue_with_root("RISE-B", Priority.MEDIUM, _FOREIGN_ROOT,
                       timestamp=time.monotonic() + 2.0)
    _enqueue("LEGACY-C", Priority.LOW, timestamp=time.monotonic() + 3.0)

    records, audit_one = _recording_audit_one()
    metrics = audit_runner._batch_drain_cycle(
        audit_one, max_items=5, timeout=60, scope_root=None,
    )

    assert records == []
    assert metrics["items_processed"] == 0
    # Every stamped entry is foreign when the scope cannot be proven;
    # rootless entries are unattributed.
    assert metrics["skipped_foreign"] == 2
    assert metrics["skipped_unattributed"] == 1
    assert len(_batch_queue()) == 3


def test_scoped_drain_preserved_entry_still_drainable_later():
    """AC3 (parent): a skipped entry can still be drained later by its own
    project via the unscoped ``batch``-style cycle."""
    _enqueue_with_root("SA-A", Priority.MEDIUM, _SA_ROOT,
                       timestamp=time.monotonic() + 1.0)
    _enqueue_with_root("RISE-B", Priority.MEDIUM, _FOREIGN_ROOT,
                       timestamp=time.monotonic() + 2.0)

    records, audit_one = _recording_audit_one()
    audit_runner._batch_drain_cycle(
        audit_one, max_items=5, timeout=60, scope_root=_SA_ROOT,
    )
    assert [i for i, _, _ in records] == ["SA-A"]

    # The explicit cross-project ``batch`` path is unscoped and takes RISE-B.
    audit_runner._batch_drain_cycle(audit_one, max_items=5, timeout=60)
    assert [i for i, _, _ in records] == ["SA-A", "RISE-B"]


def test_maybe_run_batch_drain_resolves_owning_root_and_scopes(monkeypatch):
    """AC4: ``_maybe_run_batch_drain`` scopes the explicit drain to the
    audited item's resolved owning root."""
    owning = Path("/home/rgardler/projects/SorraAgents")
    monkeypatch.setattr(
        audit_runner, "_resolve_owning_project_root", lambda *a, **k: owning
    )
    _enqueue_with_root("SA-A", Priority.HIGH, str(owning),
                       timestamp=time.monotonic() + 1.0)
    _enqueue_with_root("RISE-B", Priority.MEDIUM, _FOREIGN_ROOT,
                       timestamp=time.monotonic() + 2.0)

    records = []

    def _audit_one(item_id, priority, worklog_root=None):
        records.append(item_id)
        return 0

    monkeypatch.setattr(
        audit_runner, "_batch_audit_one", lambda ctx: _audit_one
    )
    metrics = audit_runner._maybe_run_batch_drain(_fake_context())

    assert records == ["SA-A"]
    assert metrics["items_processed"] == 1
    assert metrics["skipped_foreign"] == 1
    # AC2: the foreign entry stays queued for its own project.
    assert {e.item_id for e in _batch_queue()._list_entries()} == {"RISE-B"}


def test_maybe_run_batch_drain_undeterminable_ownership_audits_nothing(monkeypatch):
    """AC4: undeterminable ownership drains nothing and reports the skips."""
    monkeypatch.setattr(
        audit_runner, "_resolve_owning_project_root", lambda *a, **k: None
    )
    _enqueue_with_root("SA-A", Priority.HIGH, _SA_ROOT,
                       timestamp=time.monotonic() + 1.0)
    _enqueue("LEGACY-B", Priority.MEDIUM, timestamp=time.monotonic() + 2.0)

    records = []

    def _audit_one(item_id, priority, worklog_root=None):
        records.append(item_id)
        return 0

    monkeypatch.setattr(
        audit_runner, "_batch_audit_one", lambda ctx: _audit_one
    )
    metrics = audit_runner._maybe_run_batch_drain(_fake_context())

    assert records == []
    assert metrics["items_processed"] == 0
    assert metrics["skipped_foreign"] == 1
    assert metrics["skipped_unattributed"] == 1
    assert len(_batch_queue()) == 2


# ---------------------------------------------------------------------------
# SA-0MWY4M2RE002UM2A: report isolation. A single-item run started for a
# SorraAgents item that observes a foreign queued entry never audits it, never
# writes `wl` state for it, and persists a report whose acceptance-criteria
# rows derive only from the audited item's own worklog data.
#
# Mechanism this regression pins (the parent AC5 completion comment): before
# the fix ``cmd_issue`` drained the host-wide ``audit-batch`` queue after a
# successful primary audit, and ``_batch_audit_one`` re-ran the full
# ``cmd_issue`` pipeline for every dequeued entry — including entries stamped
# with another project's ``project_root``. Each foreign entry then wrote its
# own ``wl update`` / ``audit-show`` / persisted audit against the shared
# worklog store while the origin run was still in flight, which is how another
# project's acceptance criteria and variance rows could surface under this
# item's persisted Phase-2 report. The fix makes the ``issue`` drain opt-in and
# project-scoped, so a single-item run can never call the pipeline for a
# foreign id.
# ---------------------------------------------------------------------------

_FOREIGN_QUEUE_ID = "OTHER-FOREIGN1"
_FOREIGN_QUEUE_ROOT = "/home/rgardler/projects/other"


def _foreign_drain_side_effects(foreign_id=_FOREIGN_QUEUE_ID):
    """Patch the foreign-item pipeline entry points to record any call.

    If the drain ever tried to audit the foreign entry it would route through
    ``_batch_audit_one`` -> ``cmd_issue``; recording those calls is how the
    test proves the foreign id is never processed.
    """
    foreign_calls: list[str] = []
    return foreign_calls, [
        mock.patch.object(
            audit_runner,
            "_batch_audit_one",
            side_effect=lambda ctx: (
                lambda item_id, priority, worklog_root=None: (
                    foreign_calls.append(item_id) or 0
                )
            ),
        ),
    ]


def test_report_isolation_foreign_entry_left_queued_and_unwritten():
    """AC1: with a foreign-rooted (and a rootless legacy) queued entry, a
    default ``issue`` run audits none of them, issues no ``wl`` command that
    names the foreign id, and persists no audit for it."""
    _enqueue_with_root(_FOREIGN_QUEUE_ID, Priority.HIGH,
                       _FOREIGN_QUEUE_ROOT, timestamp=time.monotonic() + 1.0)
    _enqueue("LEGACY-FOREIGN2", Priority.MEDIUM,
             timestamp=time.monotonic() + 2.0)

    commands: list[str] = []
    foreign_calls, patches = _foreign_drain_side_effects()
    rc, persisted = _run_single_item_audit(
        persist=True, extra_patches=patches, command_recorder=commands,
    )

    assert rc == 0
    # No `wl` write/read for the foreign id or its legacy sibling.
    for foreign_id in (_FOREIGN_QUEUE_ID, "LEGACY-FOREIGN2"):
        assert not any(foreign_id in cmd for cmd in commands), (
            f"foreign id {foreign_id} appeared in a wl command: {commands}"
        )
    # No audit for anything but the audited item.
    assert [item_id for item_id, _ in persisted] == [_SELF_ID]
    # The foreign drain callback never ran for the queued entries.
    assert foreign_calls == []
    # Both foreign entries are still queued for their own project's drain.
    queued = {e.item_id for e in _batch_queue()._list_entries()}
    assert queued == {_FOREIGN_QUEUE_ID, "LEGACY-FOREIGN2"}


def test_report_isolation_persisted_rows_derive_only_from_audited_item(
        monkeypatch):
    """AC2: the persisted report's acceptance-criteria rows come only from
    the audited item and its own children — no foreign id, AC text or
    variance row leaks in from a queued foreign entry."""
    monkeypatch.setattr(
        audit_runner, "_resolve_owning_project_root",
        lambda *a, **k: Path(_SA_ROOT),
    )
    _enqueue_with_root(_FOREIGN_QUEUE_ID, Priority.HIGH,
                       _FOREIGN_QUEUE_ROOT, timestamp=time.monotonic() + 1.0)
    _enqueue("LEGACY-FOREIGN2", Priority.MEDIUM,
             timestamp=time.monotonic() + 2.0)

    foreign_calls, patches = _foreign_drain_side_effects()
    rc, persisted = _run_single_item_audit(persist=True, extra_patches=patches)

    assert rc == 0
    assert [item_id for item_id, _ in persisted] == [_SELF_ID]
    _item_id, report = persisted[0]
    # The audited item's own AC text is present…
    assert "AC1: criterion" in report
    # …and nothing from the foreign queued entries is.
    for foreign_id in (_FOREIGN_QUEUE_ID, "LEGACY-FOREIGN2"):
        assert foreign_id not in report
    assert _FOREIGN_QUEUE_ROOT not in report
    assert foreign_calls == []


def test_report_isolation_explicit_batch_drain_skips_foreign_entries(
        monkeypatch):
    """AC3: an explicit ``--batch-drain`` scoped to the audited project skips
    the foreign (and rootless legacy) entries instead of auditing them."""
    monkeypatch.setattr(
        audit_runner, "_resolve_owning_project_root",
        lambda *a, **k: Path(_SA_ROOT),
    )
    _enqueue_with_root(_FOREIGN_QUEUE_ID, Priority.HIGH,
                       _FOREIGN_QUEUE_ROOT, timestamp=time.monotonic() + 1.0)
    _enqueue("LEGACY-FOREIGN2", Priority.MEDIUM,
             timestamp=time.monotonic() + 2.0)

    foreign_calls, patches = _foreign_drain_side_effects()
    commands: list[str] = []
    rc, persisted = _run_single_item_audit(
        persist=True, batch_drain=True, extra_patches=patches,
        command_recorder=commands,
    )

    assert rc == 0
    # The audited item was still persisted exactly once.
    assert [item_id for item_id, _ in persisted] == [_SELF_ID]
    # Scoped to the audited project, the drain skips both foreign entries —
    # no foreign pipeline call, no wl command naming them.
    assert foreign_calls == []
    for foreign_id in (_FOREIGN_QUEUE_ID, "LEGACY-FOREIGN2"):
        assert not any(foreign_id in cmd for cmd in commands)
    assert {e.item_id for e in _batch_queue()._list_entries()} == {
        _FOREIGN_QUEUE_ID, "LEGACY-FOREIGN2",
    }


# ---------------------------------------------------------------------------
# SA-0MWY4M6EM000GCE9: `batch` remains the single explicit cross-project drain
# entry point. These command-level tests pin its priming, per-item worklog
# routing, priority/FIFO order and multi-project window so the single-item
# `issue` fix cannot regress the dispatcher path.
# ---------------------------------------------------------------------------


def test_cmd_batch_primes_routes_and_drains_multi_project(monkeypatch):
    """AC1/AC2: a bare ``batch`` primes from ``wl list``, audits each item
    against its own project's ``.worklog`` in priority + FIFO order, and
    drains multiple projects in one window — the queue is neither
    partitioned nor renamed."""
    items = [
        _in_review_item("SA-A", "high", "2026-08-18T00:00:00Z"),
        _in_review_item("LP-B", "critical", "2026-08-19T00:00:00Z"),
        _in_review_item("WL-C", "medium", "2026-08-20T00:00:00Z"),
    ]
    runner = mock.Mock()
    runner.return_value = _FakeCompletedProcess(
        {"success": True, "count": len(items), "workItems": items}
    )
    roots = {"SA-A": "/proj/a", "LP-B": "/proj/b", "WL-C": "/proj/c"}
    monkeypatch.setattr(
        audit_runner, "_discovered_project_root",
        lambda item_id, worklog_dir=None: roots.get(item_id),
    )
    calls = []

    def _fake_cmd_issue(item_id, **kwargs):
        calls.append((item_id, kwargs.get("worklog_dir")))
        return 0

    monkeypatch.setattr(audit_runner, "cmd_issue", _fake_cmd_issue)

    rc = audit_runner.cmd_batch(max_items=5, timeout=60, runner=runner)

    assert rc == 0
    # Priority order: critical (LP-B) before high (SA-A) before medium (WL-C).
    assert [item_id for item_id, _ in calls] == ["LP-B", "SA-A", "WL-C"]
    # Each item routed to ITS OWN project's ``.worklog`` (cross-project window).
    assert dict(calls) == {
        "LP-B": "/proj/b/.worklog",
        "SA-A": "/proj/a/.worklog",
        "WL-C": "/proj/c/.worklog",
    }
    # The queue is a single shared, unpartitioned queue drained empty.
    assert audit_runner.AUDIT_BATCH_QUEUE_NAME == "audit-batch"
    assert len(_batch_queue()) == 0


def test_cmd_batch_skips_priming_when_queue_backlogged(monkeypatch):
    """AC1: priming is a fallback only — a ``batch`` run over an existing
    backlog does not re-query ``wl list``; it drains the queued entries in
    priority/FIFO order, routing each to its own project."""
    _enqueue_with_root("SA-A", Priority.HIGH, "/proj/a",
                       timestamp=time.monotonic() + 1.0)
    _enqueue_with_root("LP-B", Priority.MEDIUM, "/proj/b",
                       timestamp=time.monotonic() + 2.0)
    runner = mock.Mock(side_effect=AssertionError("priming must not run"))
    calls = []

    def _fake_cmd_issue(item_id, **kwargs):
        calls.append((item_id, kwargs.get("worklog_dir")))
        return 0

    monkeypatch.setattr(audit_runner, "cmd_issue", _fake_cmd_issue)

    rc = audit_runner.cmd_batch(max_items=5, timeout=60, runner=runner)

    assert rc == 0
    assert [item_id for item_id, _ in calls] == ["SA-A", "LP-B"]
    assert dict(calls) == {
        "SA-A": "/proj/a/.worklog",
        "LP-B": "/proj/b/.worklog",
    }
    runner.assert_not_called()  # no re-priming wl query
    assert len(_batch_queue()) == 0


# ---------------------------------------------------------------------------
# SA-0MY1K59PU0041Y9U: backlog larger than queue capacity + pending-only
# selection (no re-enqueue loop over already-fresh items).
# ---------------------------------------------------------------------------

_ITEM_ID_RE = re.compile(r"^[A-Z][A-Z0-9]*-[A-Z0-9-]+$")


def _in_review_row(item_id, priority="medium", created_at="2026-08-01T00:00:00Z",
                   updated_at="2026-09-01T00:00:00.000Z",
                   audited_at=None, audit_result=None):
    """A realistic ``wl list --stage in_review --json`` row."""
    row = _in_review_item(item_id, priority, created_at)
    row["updatedAt"] = updated_at
    row["title"] = f"Item {item_id}"
    row["description"] = "## Objective\n\ntest\n"
    if audited_at is not None:
        row["auditedAt"] = audited_at
    if audit_result is not None:
        row["auditResult"] = audit_result
    return row


def _backlog_runner(rows, audits, issues=()):
    """Runner serving ``wl list --stage in_review`` and per-item audit-show.

    *audits* maps work-item id -> SimpleNamespace produced by
    ``wl_helpers.audit_show_response``. Commands are recorded in the returned
    ``calls`` list so tests can assert no stray queries.
    """
    calls = []

    def _runner(cmd):
        calls.append(list(cmd))
        if "list" in cmd:
            return _FakeCompletedProcess(
                {"success": True, "count": len(rows), "workItems": rows})
        if "audit-show" in cmd:
            item_id = next((t for t in cmd if _ITEM_ID_RE.match(t)), None)
            if item_id in issues:
                return SimpleNamespace(
                    returncode=1, stdout="", stderr="audit-show exploded")
            response = audits.get(item_id)
            if response is None:
                return SimpleNamespace(
                    returncode=0, stderr="",
                    stdout=json.dumps({"success": True, "audit": None}))
            return response
        if "ac" in cmd:
            return SimpleNamespace(
                returncode=0, stderr="",
                stdout=json.dumps({"success": True, "criteria": []}))
        if "show" in cmd:
            item_id = next((t for t in cmd if _ITEM_ID_RE.match(t)), None)
            row = next((r for r in rows if r["id"] == item_id), {})
            return _FakeCompletedProcess(
                {"success": True, "workItem": factor_work_item(row)})
        return _FakeCompletedProcess({"success": True})

    _runner.calls = calls
    return _runner


def factor_work_item(row):
    """Minimal ``wl show`` work item payload matching *row*."""
    return {
        "id": row.get("id"),
        "title": row.get("title", ""),
        "description": row.get("description", ""),
        "status": "completed",
        "stage": "in_review",
        "updatedAt": row.get("updatedAt"),
    }


def _fresh_passing_response(item_id):
    from audit.tests.wl_helpers import audit_show_response

    return audit_show_response(
        ready_to_close=True,
        raw_output=f"Ready to close: Yes\n\nAudit report for work item {item_id}",
        audited_at="2026-10-01T00:00:00.000Z",
    )


def _fresh_failing_response(item_id):
    from audit.tests.wl_helpers import audit_show_response

    return audit_show_response(
        ready_to_close=False,
        raw_output=f"Ready to close: No\n\nAudit report for work item {item_id}",
        audited_at="2026-10-01T00:00:00.000Z",
    )


def _stale_response(item_id):
    """A stored audit older than the item's last update (time gate → stale)."""
    from audit.tests.wl_helpers import audit_show_response

    return audit_show_response(
        ready_to_close=True,
        raw_output=f"Ready to close: Yes\n\nAudit report for work item {item_id}",
        audited_at="2026-01-01T00:00:00.000Z",
    )


def test_batch_prime_handles_backlog_larger_than_queue_capacity():
    """AC1: a 60-item backlog (beyond the shared 50-entry queue cap) primes
    without crashing and the queue is sized to cover it."""
    rows = [
        _in_review_row(f"SA-B{i:03d}", created_at=f"2026-08-01T00:{i:02d}:00Z")
        for i in range(60)
    ]
    runner = _backlog_runner(rows, {})

    enqueued = audit_runner._enqueue_pending_audit_items(
        runner=runner, max_items=None)

    assert len(enqueued) == 60
    queue = audit_runner._open_batch_queue()
    assert len(queue) == 60
    assert queue.max_depth >= 60


def test_batch_queue_capacity_floor_and_env_override(monkeypatch, capsys):
    """AC1: the capacity floor defaults to 500, honours the env override and
    never drops below the backlog it is priming."""
    assert audit_runner._resolve_batch_queue_depth() == \
        audit_runner.AUDIT_BATCH_QUEUE_DEPTH_DEFAULT
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_QUEUE_DEPTH_ENV, "7")
    assert audit_runner._resolve_batch_queue_depth() == 7
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_QUEUE_DEPTH_ENV, "0")
    assert audit_runner._resolve_batch_queue_depth() == 1
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_QUEUE_DEPTH_ENV, "nonsense")
    assert audit_runner._resolve_batch_queue_depth() == \
        audit_runner.AUDIT_BATCH_QUEUE_DEPTH_DEFAULT
    assert "invalid" in capsys.readouterr().err
    # A backlog bigger than the env floor still gets a covering capacity.
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_QUEUE_DEPTH_ENV, "2")
    queue = audit_runner._open_batch_queue(min_depth=9)
    assert queue.max_depth == 9


def test_batch_prime_excludes_fresh_passing_items():
    """AC2: the oldest already-fresh items are skipped, so the items missing
    an audit are selected instead of re-enqueued in a loop."""
    rows = []
    audits = {}
    for i in range(26):
        item_id = f"SA-OLD{i:02d}"
        rows.append(_in_review_row(
            item_id, created_at=f"2026-01-{i + 1:02d}T00:00:00Z",
            audited_at="2026-10-01T00:00:00.000Z", audit_result=True))
        audits[item_id] = _fresh_passing_response(item_id)
    for i in range(26):
        item_id = f"SA-NEW{i:02d}"
        rows.append(_in_review_row(
            item_id, created_at=f"2026-06-{i + 1:02d}T00:00:00Z"))
    runner = _backlog_runner(rows, audits)

    summary = audit_runner._prime_batch_queue(runner=runner)

    assert summary["enqueued_count"] == 26
    assert all(i.startswith("SA-NEW") for i in summary["enqueued"])
    assert summary["counts"][audit_runner.BATCH_NEED_FRESH] == 26
    assert summary["counts"][audit_runner.BATCH_NEED_MISSING] == 26


def test_batch_prime_realistic_51_item_backlog_no_crash():
    """AC1+AC2: the incident shape — 51 in_review items, the oldest 26 already
    fresh — primes only the 26 pending ones and never crashes."""
    rows = []
    audits = {}
    for i in range(26):
        item_id = f"SA-FRESH{i:02d}"
        rows.append(_in_review_row(
            item_id, priority="critical",
            created_at=f"2026-01-{i + 1:02d}T00:00:00Z",
            audited_at="2026-10-01T00:00:00.000Z", audit_result=True))
        audits[item_id] = _fresh_passing_response(item_id)
    for i in range(25):
        rows.append(_in_review_row(
            f"SA-PEND{i:02d}", priority="medium",
            created_at=f"2026-06-{i + 1:02d}T00:00:00Z"))
    runner = _backlog_runner(rows, audits)

    enqueued = audit_runner._enqueue_pending_audit_items(runner=runner)

    assert len(enqueued) == 25
    assert all(i.startswith("SA-PEND") for i in enqueued)
    # Re-priming finds nothing new: no duplicate entries, no loop.
    again = audit_runner._enqueue_pending_audit_items(runner=runner)
    assert again == enqueued
    assert len(audit_runner._open_batch_queue()) == 25


def test_batch_selection_ranks_stale_before_fresh_failing():
    """AC2: missing/stale items are prioritised over a fresh non-passing one."""
    rows = [
        _in_review_row("SA-FAIL", priority="critical",
                       updated_at="2026-09-01T00:00:00.000Z",
                       audited_at="2026-10-01T00:00:00.000Z",
                       audit_result=False),
        _in_review_row("SA-STALE", priority="low",
                       updated_at="2026-09-01T00:00:00.000Z",
                       audited_at="2026-01-01T00:00:00.000Z",
                       audit_result=True),
        _in_review_row("SA-MISS", priority="low"),
    ]
    audits = {
        "SA-FAIL": _fresh_failing_response("SA-FAIL"),
        "SA-STALE": _stale_response("SA-STALE"),
    }
    runner = _backlog_runner(rows, audits)

    summary = audit_runner._prime_batch_queue(runner=runner)

    assert summary["enqueued"] == ["SA-MISS", "SA-STALE", "SA-FAIL"]
    assert summary["counts"][audit_runner.BATCH_NEED_FAILING] == 1
    assert summary["counts"][audit_runner.BATCH_NEED_STALE] == 1
    assert summary["counts"][audit_runner.BATCH_NEED_MISSING] == 1


def test_batch_selection_keeps_fresh_items_under_force():
    """A forced drain re-audits regardless of freshness, so it keeps them."""
    row = _in_review_row("SA-FRESH", updated_at="2026-09-01T00:00:00.000Z",
                         audited_at="2026-10-01T00:00:00.000Z",
                         audit_result=True)
    runner = _backlog_runner([row], {"SA-FRESH": _fresh_passing_response("SA-FRESH")})

    assert audit_runner._prime_batch_queue(
        runner=runner, pending_only=False)["enqueued"] == ["SA-FRESH"]
    assert audit_runner._prime_batch_queue(
        runner=runner)["enqueued"] == []


def test_batch_prime_scan_limit_is_bounded_and_reported(monkeypatch):
    """AC1: the freshness scan is bounded and reports that it was cut short."""
    rows = [_in_review_row(f"SA-S{i}", created_at=f"2026-08-{i + 1:02d}T00:00:00Z")
            for i in range(5)]
    runner = _backlog_runner(rows, {})

    summary = audit_runner._prime_batch_queue(
        runner=runner, scan_limit=2)

    assert summary["selected"] == rows[:2]
    assert summary["scanned"] == 2
    assert summary["scan_limited"] is True


def test_batch_prime_progress_line_reports_backlog(capsys):
    """AC1: priming reports progress (selected / fresh / capacity) on stderr."""
    rows = [
        _in_review_row("SA-1", updated_at="2026-09-01T00:00:00.000Z",
                       audited_at="2026-10-01T00:00:00.000Z",
                       audit_result=True),
        _in_review_row("SA-2"),
    ]
    runner = _backlog_runner(rows, {"SA-1": _fresh_passing_response("SA-1")})

    audit_runner._enqueue_pending_audit_items(runner=runner)

    err = capsys.readouterr().err
    line = next(ln for ln in err.splitlines() if "Audit batch prime:" in ln)
    assert "selected=1" in line
    assert "enqueued=1" in line
    assert "queue_capacity=" in line
    assert "fresh=1" in line


def test_cmd_batch_drain_all_drains_backlog_across_windows(monkeypatch, capsys):
    """AC1: one ``batch --drain-all`` run drains a backlog larger than the
    per-window ceiling, in windows, re-priming between them without repeats."""
    rows = [
        _in_review_row(f"SA-W{i}", created_at=f"2026-08-{i + 1:02d}T00:00:00Z")
        for i in range(7)
    ]
    runner = _backlog_runner(rows, {})
    calls = []

    def _fake_cmd_issue(item_id, **kwargs):
        calls.append(item_id)
        return 0

    monkeypatch.setattr(audit_runner, "cmd_issue", _fake_cmd_issue)

    rc = audit_runner.cmd_batch(max_items=3, timeout=60, runner=runner,
                                drain_all=True, json_mode=True)

    assert rc == 0
    assert len(calls) == 7
    assert len(set(calls)) == 7  # no duplicate re-enqueue loop
    assert len(audit_runner._open_batch_queue()) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["batch"]["windows"] == 3
    assert payload["batch"]["total_items_processed"] == 7
    assert payload["batch"]["drain_all"] is True


def test_cmd_batch_single_window_by_default(monkeypatch):
    """The default stays one window (no surprise long run)."""
    rows = [
        _in_review_row(f"SA-W{i}", created_at=f"2026-08-{i + 1:02d}T00:00:00Z")
        for i in range(7)
    ]
    runner = _backlog_runner(rows, {})
    calls = []
    monkeypatch.setattr(
        audit_runner, "cmd_issue",
        lambda item_id, **kw: calls.append(item_id) or 0)

    assert audit_runner.cmd_batch(max_items=3, timeout=60,
                                  runner=runner) == 0
    assert len(calls) == 3
    # Remaining backlog stays queued for the next window (resumable).
    assert len(audit_runner._open_batch_queue()) == 4


def test_batch_drain_all_env_opt_in(monkeypatch):
    """``AUDIT_BATCH_DRAIN_ALL`` opts in; the CLI flag overrides it."""
    assert audit_runner._resolve_batch_drain_all() is False
    for truthy in ("1", "true", "yes", "on", " TRUE "):
        monkeypatch.setenv(audit_runner.AUDIT_BATCH_DRAIN_ALL_ENV, truthy)
        assert audit_runner._resolve_batch_drain_all() is True
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_DRAIN_ALL_ENV, "0")
    assert audit_runner._resolve_batch_drain_all() is False
    monkeypatch.setenv(audit_runner.AUDIT_BATCH_DRAIN_ALL_ENV, "1")
    assert audit_runner._resolve_batch_drain_all(False) is False


def test_drain_all_flag_wired_in_parser():
    """The ``batch`` subcommand exposes ``--drain-all``."""
    args = audit_runner.build_parser().parse_args(["batch", "--drain-all"])
    assert args.drain_all is True
    assert audit_runner.build_parser().parse_args(["batch"]).drain_all is None


def test_interrupted_drain_keeps_queue_consistent_and_resumable(monkeypatch):
    """AC3: a mid-drain interrupt leaves the remaining entries queued and the
    next run resumes from them without losing the interrupted item."""
    rows = [
        _in_review_row(f"SA-R{i}", created_at=f"2026-08-{i + 1:02d}T00:00:00Z")
        for i in range(4)
    ]
    runner = _backlog_runner(rows, {})
    seen = []

    def _interrupting_cmd_issue(item_id, **kwargs):
        seen.append(item_id)
        if len(seen) == 2:
            raise KeyboardInterrupt
        return 0

    monkeypatch.setattr(audit_runner, "cmd_issue", _interrupting_cmd_issue)

    rc = audit_runner.cmd_batch(max_items=5, timeout=60, runner=runner,
                                drain_all=True)

    assert rc == 130
    # The interrupted entry (SA-R1) went back on the queue next to the two
    # untouched ones; nothing was left inconsistent.
    assert len(audit_runner._open_batch_queue()) == 3

    resumed = []
    monkeypatch.setattr(
        audit_runner, "cmd_issue",
        lambda item_id, **kw: resumed.append(item_id) or 0)
    assert audit_runner.cmd_batch(max_items=5, timeout=60,
                                  runner=runner, drain_all=True) == 0
    # The interrupted item (SA-R1, re-queued on interrupt) is drained by the
    # next run — nothing is lost.
    assert "SA-R1" in resumed
    assert set(resumed) | set(seen[:-1]) >= {"SA-R0", "SA-R1", "SA-R2", "SA-R3"}
    assert len(audit_runner._open_batch_queue()) == 0
