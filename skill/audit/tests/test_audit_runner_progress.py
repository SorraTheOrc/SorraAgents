"""Tests for audit_runner progress reporting (SA-0MXN53U1Z002OB7Y).

Covers the phase-to-step mapping and allowed transitions (AC1), the
best-effort no-failure guarantee against a broken progress directory (AC2),
the off-by-default linkage gate (AC3), and the wait_for_job watcher linkage
(AC5).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.wl_helpers import stateful_wl_side_effect

EXPECTED_STEP_IDS = [
    audit_runner.PROGRESS_STEP_CONTEXT,
    audit_runner.PROGRESS_STEP_PHASE1,
    audit_runner.PROGRESS_STEP_PHASE2,
    audit_runner.PROGRESS_STEP_REPORT,
]


def _make_mock_runner(description: str):
    mock_runner = mock.MagicMock()

    def _side_effect(cmd):
        cmd_str = " ".join(cmd)
        if "show" in cmd_str and "--children" not in cmd_str and "--json" in cmd_str:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "success": True,
                    "workItem": {"id": "TEST-1", "status": "open"},
                }),
                stderr="",
            )
        if "update" in cmd_str:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True}),
                stderr="",
            )
        if "--children" in cmd_str:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "success": True,
                    "workItem": {
                        "id": "TEST-1",
                        "description": description,
                        "status": "in_progress",
                    },
                    "children": [],
                }),
                stderr="",
            )
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"success": True}),
            stderr="",
        )

    mock_runner.side_effect = stateful_wl_side_effect(_side_effect)
    return mock_runner


def _run_audit(monkeypatch, tmp_path, *, job_id="audit-job-1",
               session_id="sess-audit-1", progress_dir=None):
    """Drive a full cmd_issue flow with mocked wl model and code-quality calls."""
    description = (
        "# Test\n\n## Acceptance Criteria\n\n"
        "- AC1: The first criterion\n- AC2: The second criterion\n"
    )
    pass_batch = {
        "extracted_text": json.dumps([
            {"index": 0, "verdict": "pass", "evidence": "file.py:1"},
            {"index": 1, "verdict": "pass", "evidence": "file.py:2"},
        ]),
    }
    mock_runner = _make_mock_runner(description)
    mock_cq = mock.MagicMock(
        return_value={"success": True, "findings": [], "fixes_applied": 0}
    )
    if progress_dir is not None:
        monkeypatch.setenv(
            "WORKLOG_JOB_PROGRESS_DIR", str(progress_dir)
        )
    if job_id is None:
        monkeypatch.delenv("WORKLOG_JOB_ID", raising=False)
    else:
        monkeypatch.setenv("WORKLOG_JOB_ID", job_id)
    if session_id is None:
        monkeypatch.delenv("PI_SESSION_ID", raising=False)
    else:
        monkeypatch.setenv("PI_SESSION_ID", session_id)

    with mock.patch.object(
        audit_runner, "_call_pi_and_maybe_log", return_value=pass_batch
    ), mock.patch(
        "code_review.scripts.code_quality.run_code_quality", mock_cq
    ):
        rc = audit_runner.cmd_issue(
            "TEST-1", persist=False, force=True, runner=mock_runner,
        )
    return rc


def test_phase_steps_transition_in_order_with_eta_provenance(monkeypatch, tmp_path):
    """AC1: four ordered steps pending→running→done, job/extrapolated ETAs."""
    store = tmp_path / "progress"
    transitions = []
    real_step = audit_runner.job_progress.step

    def _spy_step(*args, **kwargs):
        transitions.append((args[2], kwargs.get("status")))
        return real_step(*args, **kwargs)

    with mock.patch.object(
        audit_runner.job_progress, "step", side_effect=_spy_step
    ):
        rc = _run_audit(monkeypatch, tmp_path, progress_dir=store)
    assert rc == 0

    record = audit_runner.job_progress.read("audit-job-1", "sess-audit-1")
    assert [s["id"] for s in record["steps"]] == EXPECTED_STEP_IDS
    assert [s["eta_source"] for s in record["steps"]] == [
        "extrapolated", "job", "job", "extrapolated",
    ]
    for step in record["steps"]:
        assert isinstance(step["eta_seconds"], (int, float))
        assert step["status"] == "done"
    assert record["status"] == "completed"

    assert transitions == [
        (audit_runner.PROGRESS_STEP_CONTEXT, "running"),
        (audit_runner.PROGRESS_STEP_CONTEXT, "done"),
        (audit_runner.PROGRESS_STEP_PHASE1, "running"),
        (audit_runner.PROGRESS_STEP_PHASE1, "done"),
        (audit_runner.PROGRESS_STEP_PHASE2, "running"),
        (audit_runner.PROGRESS_STEP_PHASE2, "done"),
        (audit_runner.PROGRESS_STEP_REPORT, "running"),
        (audit_runner.PROGRESS_STEP_REPORT, "done"),
    ]


def test_broken_progress_dir_never_changes_verdict_or_output(
    monkeypatch, tmp_path, capsys
):
    """AC2: an unwritable progress location cannot fail or alter the audit."""
    broken_store = tmp_path / "not-a-directory"
    broken_store.write_text("blocks directory creation")
    rc = _run_audit(monkeypatch, tmp_path, progress_dir=broken_store)
    captured = capsys.readouterr()
    assert rc == 0
    assert "Ready to close: Yes" in captured.out
    assert "Traceback" not in captured.out + captured.err
    assert "job-progress" not in captured.err
    assert "job_progress" not in captured.err


def test_publishing_is_off_without_wait_linkage_environment(
    monkeypatch, tmp_path
):
    """AC3: standalone audit (no linkage env) writes no progress record."""
    store = tmp_path / "progress"
    rc = _run_audit(
        monkeypatch, tmp_path, job_id=None, session_id=None,
        progress_dir=store,
    )
    assert rc == 0
    assert not store.exists() or not list(store.rglob("*"))


def test_linkage_requires_both_job_and_session_ids(monkeypatch):
    """AC3: either identifier missing keeps publishing disabled."""
    jp = audit_runner.job_progress
    assert jp.linkage_from_env({}) is None
    assert jp.linkage_from_env({jp.JOB_ID_ENV: "job"}) is None
    assert jp.linkage_from_env({jp.SESSION_ID_ENV: "sess"}) is None
    assert jp.linkage_from_env(
        {jp.JOB_ID_ENV: "job", jp.SESSION_ID_ENV: "sess"}
    ) == ("job", "sess")


def _wait_until(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_wait_for_job_watcher_progress_record_contains_audit_steps(tmp_path):
    """AC5: an audit launched under wait_for_job publishes into its watcher record."""
    store = tmp_path / "progress"
    session_id = "sess-audit-integration"
    job_id = "audit-integration-job"
    marker = tmp_path / "audit.done"
    env = dict(os.environ)
    env["WORKLOG_JOB_PROGRESS_DIR"] = str(store)
    env["PI_SESSION_ID"] = session_id
    env["WORKLOG_JOB_ID"] = job_id
    env["WAIT_NOTIFY"] = ""
    env.pop("HERDR_SOCKET_PATH", None)
    env.pop("HERDR_PANE_ID", None)

    wait_proc = subprocess.Popen(
        [
            sys.executable,
            str(REPO_ROOT / "skill" / "shared" / "wait_for_job.py"),
            "--marker", str(marker),
            "--job-id", job_id,
            "--timeout", "30",
            "--interval", "0.5",
            "--message", "audit progress integration",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        watcher_path = store / session_id / "_watcher.json"
        assert _wait_until(watcher_path.exists), "watcher record was not written"
        watcher = json.loads(watcher_path.read_text())
        progress_path = Path(watcher["progress_path"])
        assert progress_path == store / session_id / f"{job_id}.json"

        # Run the real audit runner entry point under the same linkage env.
        # The unresolvable item id exits at the pre-flight gate, after the
        # audit has published and finalised its ordered phase steps.
        launcher = (
            "import sys; "
            f"sys.path.insert(0, {str(REPO_ROOT / 'skill')!r}); "
            "from audit.scripts import audit_runner; "
            "raise SystemExit(audit_runner.cmd_issue('NOOWNER', json_mode=True))"
        )
        audit = subprocess.run(
            [sys.executable, "-c", launcher],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert audit.returncode != 0
        marker.write_text("done")
        _out, err = wait_proc.communicate(timeout=30)
        assert wait_proc.returncode == 0, err
        assert not watcher_path.exists()

        record = json.loads(progress_path.read_text())
        assert record["job_id"] == job_id
        assert record["session_id"] == session_id
        assert [s["id"] for s in record["steps"]] == EXPECTED_STEP_IDS
        assert record["status"] == "failed"
    finally:
        if wait_proc.poll() is None:
            wait_proc.kill()
            wait_proc.wait(timeout=10)
