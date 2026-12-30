"""Contract tests for the shared job-progress protocol (SA-0MXN527L50031KWM).

These tests are authored **before** ``skill/shared/job_progress.py`` (sibling
feature SA-0MXN52K7R004QBU6) so the protocol contract is pinned by executable
specification. Until that module lands they fail with an explicit "module
missing" message (never a fixture error). Unlike a static marker, the red-first
``xfail(strict=True)`` guard below is computed at import time: it clears itself
the moment the module exists, so the contract tests pass unchanged when the
sibling implementation lands.

Contract exercised here
-----------------------
Module: ``skill/shared/job_progress.py`` (imported as ``shared.job_progress``).

Constants
    ``PROGRESS_DIR_ENV`` — environment variable overriding the progress store
    root (tests redirect it to a temporary directory).

Data model
    A JSON record with ``schema_version`` (1), ``job_id``, ``session_id``,
    ``message``, ``status``, ordered ``steps`` (each with ``id``, ``label``,
    ``status``, ``eta_seconds``, ``eta_source`` where ``eta_source`` is
    ``job`` or ``extrapolated``), ``started_at``, ``updated_at`` and
    ``completed_at`` (``None`` until complete).

Free functions
    ``create(job_id, session_id, *, message="", steps=None) -> dict``
        Creates a record (default status ``running``, default step status
        ``pending``) and returns it.
    ``update(job_id, session_id, *, message=None, status=None, steps=None) -> dict``
        Updates the named fields, refreshing ``updated_at``.
    ``step(job_id, session_id, step_id, *, label=None, status=None,
           eta_seconds=None, eta_source=None) -> dict``
        Updates a step (``status`` is one of pending/running/done/failed);
        upserts the step if it does not exist yet.
    ``complete(job_id, session_id, *, status="completed", message=None) -> dict``
        Marks the record terminal and sets ``completed_at``.
    ``read(job_id, session_id) -> dict``
        Returns the record, or ``{}`` when missing/corrupt/truncated.
    ``cleanup_stale(max_age_seconds) -> list[str]``
        Removes records older than the TTL and returns the removed job ids.

CLI (``python3 skill/shared/job_progress.py <cmd> ...``)
    Subcommands ``set``/``update``/``step``/``complete``/``show`` with
    ``--job-id``, ``--session-id`` and ``--json``; ``step`` also accepts
    ``--step-id``, ``--label``, ``--status``, ``--eta-seconds`` and
    ``--eta-source``.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))

_MODULE_PATH = _SKILLS_ROOT / "shared" / "job_progress.py"


def _module_present() -> bool:
    try:
        return importlib.util.find_spec("shared.job_progress") is not None
    except (ImportError, ValueError):
        return False


_RED_FIRST = not _module_present()
RED_FIRST_REASON = (
    "red-first: skill/shared/job_progress.py is not implemented until "
    "SA-0MXN52K7R004QBU6 lands"
)
# Self-clearing red-first net: the condition flips to False when the module
# lands, so the implementation child leaves this test file unchanged.
pytestmark = pytest.mark.xfail(
    condition=_RED_FIRST, strict=True, reason=RED_FIRST_REASON
)


def _jp():
    """Import the protocol module lazily (clean per-test ImportError when absent)."""
    try:
        return importlib.import_module("shared.job_progress")
    except ImportError as exc:
        raise ImportError(
            f"missing module skill/shared/job_progress.py: {exc}"
        ) from exc


def _store(jp, tmp_path, monkeypatch) -> Path:
    """Redirect the progress store to a per-test temporary directory."""
    store = tmp_path / "progress"
    monkeypatch.setenv(jp.PROGRESS_DIR_ENV, str(store))
    return store


def _run_cli(args, env):
    return subprocess.run(
        [sys.executable, str(_MODULE_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def _record_file(root: Path, job_id: str) -> Path:
    """Locate the JSON file backing *job_id* under the store root."""
    for path in sorted(root.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("job_id") == job_id:
            return path
    raise AssertionError(f"no JSON record found for job_id={job_id!r} under {root}")


def _step(record: dict, step_id: str) -> dict:
    matches = [s for s in record.get("steps", []) if s.get("id") == step_id]
    assert len(matches) == 1, f"expected one step {step_id!r}, got {record.get('steps')!r}"
    return matches[0]


def _parse_ts(value) -> datetime:
    assert isinstance(value, str) and value, f"expected timestamp string, got {value!r}"
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# ---------------------------------------------------------------------------
# AC1 — full record lifecycle (create / update / per-step status / ETA / complete)
# ---------------------------------------------------------------------------


def test_create_record_has_schema_fields_and_defaults(tmp_path, monkeypatch):
    jp = _jp()
    _store(jp, tmp_path, monkeypatch)
    steps = [
        {"id": "intake", "label": "Intake", "status": "done",
         "eta_seconds": 0, "eta_source": "job"},
        {"id": "build", "label": "Build", "status": "pending",
         "eta_seconds": 300, "eta_source": "job"},
    ]
    record = jp.create("job-1", "sess-1", message="Starting", steps=steps)

    assert record["schema_version"] == 1
    assert record["job_id"] == "job-1"
    assert record["session_id"] == "sess-1"
    assert record["message"] == "Starting"
    assert record["status"] == "running"
    assert record["completed_at"] is None
    _parse_ts(record["started_at"])
    _parse_ts(record["updated_at"])
    assert [s["id"] for s in record["steps"]] == ["intake", "build"]
    assert [s["status"] for s in record["steps"]] == ["done", "pending"]

    # A step supplied without a status defaults to pending.
    minimal = jp.create(
        "job-min", "sess-1", steps=[{"id": "only", "label": "Only"}]
    )
    assert _step(minimal, "only")["status"] == "pending"


def test_update_message_and_step_status_lifecycle(tmp_path, monkeypatch):
    jp = _jp()
    _store(jp, tmp_path, monkeypatch)
    jp.create(
        "job-2",
        "sess-1",
        message="queued",
        steps=[
            {"id": "plan", "label": "Plan", "status": "pending"},
            {"id": "build", "label": "Build", "status": "pending"},
        ],
    )

    record = jp.update("job-2", "sess-1", message="planning now")
    assert record["message"] == "planning now"

    record = jp.step("job-2", "sess-1", "plan", status="running")
    assert _step(record, "plan")["status"] == "running"

    record = jp.step("job-2", "sess-1", "plan", status="done")
    assert _step(record, "plan")["status"] == "done"

    record = jp.step("job-2", "sess-1", "build", status="running")
    assert _step(record, "build")["status"] == "running"

    record = jp.step("job-2", "sess-1", "build", status="failed")
    assert _step(record, "build")["status"] == "failed"

    # Read-back agrees with the returned records.
    readback = jp.read("job-2", "sess-1")
    assert readback["message"] == "planning now"
    assert _step(readback, "plan")["status"] == "done"
    assert _step(readback, "build")["status"] == "failed"


def test_step_can_add_a_step_and_record_all_four_statuses(tmp_path, monkeypatch):
    jp = _jp()
    _store(jp, tmp_path, monkeypatch)
    jp.create("job-3", "sess-1")
    jp.step("job-3", "sess-1", "new-step", label="New step", status="pending")
    record = jp.step("job-3", "sess-1", "new-step", status="running")
    assert _step(record, "new-step")["label"] == "New step"
    assert _step(record, "new-step")["status"] == "running"

    observed = {"pending", "running", "done", "failed"}
    seen = set()
    for status in ("pending", "running", "done", "failed"):
        updated = jp.step("job-3", "sess-1", "new-step", status=status)
        seen.add(_step(updated, "new-step")["status"])
    assert seen == observed


def test_eta_fields_distinguish_job_supplied_and_extrapolated(tmp_path, monkeypatch):
    jp = _jp()
    _store(jp, tmp_path, monkeypatch)
    jp.create(
        "job-eta",
        "sess-1",
        steps=[
            {"id": "review", "label": "Review", "status": "running",
             "eta_seconds": 300, "eta_source": "job"},
            {"id": "report", "label": "Report", "status": "pending",
             "eta_seconds": 900, "eta_source": "extrapolated"},
        ],
    )

    record = jp.step(
        "job-eta", "sess-1", "report", eta_seconds=600, eta_source="extrapolated"
    )
    review = _step(record, "review")
    report = _step(record, "report")
    assert review["eta_seconds"] == 300
    assert review["eta_source"] == "job"
    assert report["eta_seconds"] == 600
    assert report["eta_source"] == "extrapolated"


def test_complete_sets_terminal_status_and_completed_at(tmp_path, monkeypatch):
    jp = _jp()
    _store(jp, tmp_path, monkeypatch)
    jp.create("job-4", "sess-1", message="working")
    record = jp.complete("job-4", "sess-1")

    assert record["status"] == "completed"
    _parse_ts(record["completed_at"])
    _parse_ts(record["updated_at"])

    jp.create("job-5", "sess-1")
    failed = jp.complete("job-5", "sess-1", status="failed")
    assert failed["status"] == "failed"
    _parse_ts(failed["completed_at"])

    assert jp.read("job-4", "sess-1")["status"] == "completed"


# ---------------------------------------------------------------------------
# AC2 — atomic writes and graceful corruption handling
# ---------------------------------------------------------------------------


def test_read_missing_or_corrupt_record_returns_empty_dict(tmp_path, monkeypatch):
    jp = _jp()
    store = _store(jp, tmp_path, monkeypatch)
    assert jp.read("does-not-exist", "sess-1") == {}

    jp.create("job-corrupt", "sess-1", message="original")
    record_path = _record_file(store, "job-corrupt")
    record_path.write_text("{not valid json", encoding="utf-8")
    assert jp.read("job-corrupt", "sess-1") == {}

    # Truncated JSON (a partial write) also degrades to "no data".
    jp.create("job-truncated", "sess-1", message="original")
    trunc_path = _record_file(store, "job-truncated")
    raw = trunc_path.read_bytes()
    trunc_path.write_bytes(raw[: max(1, len(raw) // 2)])
    assert jp.read("job-truncated", "sess-1") == {}


def test_logical_write_leaves_no_temp_files_behind(tmp_path, monkeypatch):
    jp = _jp()
    store = _store(jp, tmp_path, monkeypatch)
    jp.create("job-clean", "sess-1", message="v0")
    for i in range(1, 5):
        jp.update("job-clean", "sess-1", message=f"v{i}")

    leftovers = [
        p.name
        for p in store.rglob("*")
        if p.is_file() and (".tmp" in p.name or p.name.endswith(".part"))
    ]
    assert leftovers == [], f"atomic write left temp files behind: {leftovers}"


def test_concurrent_reader_never_observes_partial_record(tmp_path, monkeypatch):
    jp = _jp()
    _store(jp, tmp_path, monkeypatch)
    jp.create("job-atomic", "sess-1", message="v0", steps=[
        {"id": "s", "label": "Step", "status": "running"},
    ])

    stop = threading.Event()
    failures: list[str] = []
    reads = 0

    def reader():
        nonlocal reads
        while not stop.is_set():
            record = jp.read("job-atomic", "sess-1")
            reads += 1
            if not record:
                failures.append("observed empty/partial record")
                return
            if (
                record.get("job_id") != "job-atomic"
                or "message" not in record
                or "steps" not in record
            ):
                failures.append(f"observed incomplete record: {record!r}")
                return

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        for i in range(1, 60):
            jp.update("job-atomic", "sess-1", message=f"v{i}")
    finally:
        stop.set()
        thread.join(timeout=10)

    assert not thread.is_alive(), "reader thread did not stop"
    assert reads > 0, "reader did not run"
    assert not failures, failures


def test_records_are_session_scoped(tmp_path, monkeypatch):
    jp = _jp()
    store = _store(jp, tmp_path, monkeypatch)
    jp.create("shared-job", "sess-a", message="from A")
    jp.create("shared-job", "sess-b", message="from B")

    assert jp.read("shared-job", "sess-a")["message"] == "from A"
    assert jp.read("shared-job", "sess-b")["message"] == "from B"
    assert len(list(store.rglob("*.json"))) == 2


# ---------------------------------------------------------------------------
# AC3 — TTL cleanup and the shell-facing CLI
# ---------------------------------------------------------------------------


def test_cleanup_stale_removes_only_expired_records(tmp_path, monkeypatch):
    jp = _jp()
    store = _store(jp, tmp_path, monkeypatch)
    jp.create("job-stale", "sess-1", message="old")
    stale_path = _record_file(store, "job-stale")
    old_iso = "2020-01-01T00:00:00Z"
    data = json.loads(stale_path.read_text(encoding="utf-8"))
    data["started_at"] = old_iso
    data["updated_at"] = old_iso
    stale_path.write_text(json.dumps(data), encoding="utf-8")
    old_epoch = time.time() - 86_400
    os.utime(stale_path, (old_epoch, old_epoch))

    jp.create("job-fresh", "sess-1", message="new")

    removed = jp.cleanup_stale(max_age_seconds=60)

    assert "job-stale" in removed
    assert "job-fresh" not in removed
    assert jp.read("job-stale", "sess-1") == {}
    assert jp.read("job-fresh", "sess-1")["message"] == "new"


def test_watcher_record_roundtrip_and_cleanup_protection(tmp_path, monkeypatch):
    """Watcher records register/read/remove and survive stale-progress cleanup."""
    jp = _jp()
    _store(jp, tmp_path, monkeypatch)
    session = "sess-watch"
    record = jp.register_watcher(
        "job-1", session,
        markers=["marker file /tmp/m"],
        logs=["/tmp/job.log"],
        timeout=30,
        progress_path=str(jp.record_path("job-1", session)),
        message="watching",
    )
    assert record["record_type"] == "watcher"
    assert record["job_id"] == "job-1"
    assert record["session_id"] == session
    assert jp.read_watcher(session)["job_id"] == "job-1"
    # cleanup_stale must not age out a lifecycle-managed watcher record.
    jp.cleanup_stale(max_age_seconds=-1)
    assert jp.read_watcher(session)["job_id"] == "job-1"
    assert jp.remove_watcher(session) is True
    assert jp.read_watcher(session) == {}
    assert jp.remove_watcher(session) is False


def test_cli_publishes_full_lifecycle_with_json_output(tmp_path):
    jp = _jp()
    store = tmp_path / "cli-progress"
    env = dict(os.environ)
    env[jp.PROGRESS_DIR_ENV] = str(store)

    def run(*args):
        result = _run_cli(list(args), env)
        assert result.returncode == 0, (
            f"CLI {' '.join(args)} failed ({result.returncode}): "
            f"{result.stderr}"
        )
        return json.loads(result.stdout)

    created = run(
        "set", "--job-id", "cli-job", "--session-id", "cli-sess",
        "--message", "starting", "--json",
    )
    assert created["job_id"] == "cli-job"
    assert created["message"] == "starting"
    assert created["schema_version"] == 1

    added = run(
        "step", "--job-id", "cli-job", "--session-id", "cli-sess",
        "--step-id", "build", "--label", "Build", "--status", "running",
        "--eta-seconds", "300", "--eta-source", "job", "--json",
    )
    build = _step(added, "build")
    assert build["label"] == "Build"
    assert build["status"] == "running"
    assert build["eta_seconds"] == 300
    assert build["eta_source"] == "job"

    updated = run(
        "update", "--job-id", "cli-job", "--session-id", "cli-sess",
        "--message", "halfway", "--json",
    )
    assert updated["message"] == "halfway"

    done = run(
        "step", "--job-id", "cli-job", "--session-id", "cli-sess",
        "--step-id", "build", "--status", "done", "--json",
    )
    assert _step(done, "build")["status"] == "done"

    completed = run(
        "complete", "--job-id", "cli-job", "--session-id", "cli-sess",
        "--json",
    )
    assert completed["status"] == "completed"
    _parse_ts(completed["completed_at"])

    shown = run(
        "show", "--job-id", "cli-job", "--session-id", "cli-sess", "--json"
    )
    assert shown["job_id"] == "cli-job"
    assert shown["message"] == "halfway"
    assert shown["status"] == "completed"
    assert _step(shown, "build")["status"] == "done"
