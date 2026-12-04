"""Lifecycle-preserving cascade writes for child audits (SA-0MX613YUO004C5ZL).

Runner half of WL-0MX58L8GA003HXM6. A parent audit that persists a *child*
audit is a read-only side effect: it must never move the child, and an
unconfirmed restore must be visible on the child rather than stderr-only.

Acceptance criteria pinned here:

* **AC1 (flag forwarding + graceful degradation)** — ``persist_audit`` forwards
  ``--preserve-lifecycle`` to **both** wl audit writes (``wl audit-set`` and
  ``wl update --audit-text``) when ``preserve_lifecycle=True``; a ``wl`` build
  that rejects the flag as unknown is retried without it, so the verdict still
  persists (legacy demote-then-restore behaviour).
* **AC2 (runner uses it)** — ``_persist_child_audit`` persists with
  ``preserve_lifecycle=True``, so no demotion happens for a delivered child.
* **AC3 (durable restore-failure record)** — a restore that cannot be verified
  or confirmed persists a comment on the child naming the prior lifecycle.

Everything is exercised through a fake runner; no real ``wl`` is invoked.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.scripts import persist_audit as persist_module
from audit.scripts.persist_audit import persist_audit


def _proc(returncode: int = 0, stdout: str = "", stderr: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class RecordingRunner:
    """Fake wl runner recording argv, with optional rejection of a flag."""

    def __init__(self, reject_flag: str | None = None):
        self.calls: list[list[str]] = []
        self.reject_flag = reject_flag

    def __call__(self, cmd, **_kwargs):
        argv = list(cmd)
        self.calls.append(argv)
        joined = " ".join(argv)
        if self.reject_flag and self.reject_flag in argv:
            return _proc(
                returncode=1,
                stderr=f"error: unknown option '{self.reject_flag}'",
            )
        if "audit-set" in joined:
            return _proc(stdout='{"success": true}')
        if "--audit-text" in joined:
            return _proc(stdout='{"success": true}')
        if "--priority" in joined:
            return _proc(stdout='{"success": true}')
        if " show " in f" {joined} ":
            return _proc(stdout=json.dumps({
                "success": True,
                "workItem": {"id": "SA-0TESTCHILD000001", "priority": "high",
                             "stage": "plan_complete"},
            }))
        return _proc(stdout='{"success": true}')

    def commands(self, needle: str) -> list[list[str]]:
        return [cmd for cmd in self.calls if needle in " ".join(cmd)]


def _report(verdict: str = "No") -> str:
    return f"Audit of SA-0TESTCHILD000001\nReady to close: {verdict}\nDetail line\n"


class TestPreserveLifecycleFlagForwarding:
    """AC1: both audit writes carry the flag, and only when asked."""

    def test_flag_forwarded_to_audit_set_and_audit_text_update(self):
        runner = RecordingRunner()

        rc = persist_audit(
            "SA-0TESTCHILD000001", _report("No"),
            runner=runner, worklog_dir=None, preserve_lifecycle=True,
        )

        assert rc == 0
        audit_set = runner.commands("audit-set")
        assert audit_set, "expected a wl audit-set call"
        assert persist_module.PRESERVE_LIFECYCLE_FLAG in audit_set[0]

        audit_text = runner.commands("--audit-text")
        assert audit_text, "expected a wl update --audit-text call"
        assert persist_module.PRESERVE_LIFECYCLE_FLAG in audit_text[0]

    def test_flag_absent_by_default(self):
        runner = RecordingRunner()

        rc = persist_audit(
            "SA-0TESTCHILD000001", _report("No"), runner=runner,
        )

        assert rc == 0
        for cmd in runner.calls:
            assert persist_module.PRESERVE_LIFECYCLE_FLAG not in cmd

    def test_legacy_wl_unknown_option_degrades_instead_of_failing(self):
        """A wl build that predates the flag must not fail the persist."""
        runner = RecordingRunner(reject_flag=persist_module.PRESERVE_LIFECYCLE_FLAG)

        rc = persist_audit(
            "SA-0TESTCHILD000001", _report("No"),
            runner=runner, preserve_lifecycle=True,
        )

        assert rc == 0, "persistence must succeed on a legacy wl"
        audit_set = runner.commands("audit-set")
        assert len(audit_set) == 2, "expected the rejected call plus a retry"
        assert persist_module.PRESERVE_LIFECYCLE_FLAG in audit_set[0]
        assert persist_module.PRESERVE_LIFECYCLE_FLAG not in audit_set[1]
        # The retried call is the accepted one (rc 0 already asserted).
        audit_text = runner.commands("--audit-text")
        assert audit_text, "expected a wl update --audit-text call"
        assert persist_module.PRESERVE_LIFECYCLE_FLAG not in audit_text[-1]

    def test_cli_flag_is_forwarded(self):
        with mock.patch.object(persist_module, "persist_audit", return_value=0) as patched:
            rc = persist_module.main([
                "--issue-id", "SA-0TESTCHILD000001",
                "--report", _report("No"),
                "--preserve-lifecycle",
            ])

        assert rc == 0
        assert patched.call_args.kwargs["preserve_lifecycle"] is True

    def test_cli_defaults_to_lifecycle_moving(self):
        with mock.patch.object(persist_module, "persist_audit", return_value=0) as patched:
            persist_module.main([
                "--issue-id", "SA-0TESTCHILD000001",
                "--report", _report("No"),
            ])

        assert patched.call_args.kwargs["preserve_lifecycle"] is False


class TestChildPersistUsesPreservation:
    """AC2: the cascade persist asks for lifecycle neutrality."""

    def test_persist_child_audit_requests_preserve_lifecycle(self):
        with mock.patch.object(audit_runner, "persist_audit", return_value=0) as patched:
            rc, _report_text = audit_runner._persist_child_audit(
                "SA-0TESTCHILD000001", "Child", "completed", "in_review",
                [{"text": "AC", "verdict": audit_runner.VERDICT_MET, "evidence": "ok"}],
            )

        assert rc == 0
        assert patched.call_args.kwargs["preserve_lifecycle"] is True

    def test_legacy_persist_audit_signature_still_works(self):
        """An injected persist_audit without the keyword falls back cleanly."""

        def _legacy_persist(issue_id, report, worklog_dir=None):
            return 0

        with mock.patch.object(audit_runner, "persist_audit", side_effect=_legacy_persist):
            rc, _report_text = audit_runner._persist_child_audit(
                "SA-0TESTCHILD000001", "Child", "completed", "in_review",
                [{"text": "AC", "verdict": audit_runner.VERDICT_MET, "evidence": "ok"}],
            )

        assert rc == 0


class TestRestoreFailureIsDurable:
    """AC3: a demoted child that cannot be restored gets a persisted comment."""

    def _runner(self, *, show_status: str = "open", show_stage: str = "plan_complete",
                update_applies: bool = False):
        state = {"status": show_status, "stage": show_stage}
        calls: list[list[str]] = []

        def runner(cmd):
            argv = list(cmd)
            calls.append(argv)
            joined = " ".join(argv)
            if " show " in f" {joined} ":
                if show_status == "":
                    return _proc(returncode=1, stderr="not found")
                return _proc(stdout=json.dumps({
                    "success": True,
                    "workItem": {"id": "SA-0TESTCHILD000001", **state},
                }))
            if " update " in f" {joined} ":
                if update_applies:
                    if "--status" in argv:
                        state["status"] = argv[argv.index("--status") + 1]
                    if "--stage" in argv:
                        state["stage"] = argv[argv.index("--stage") + 1]
                return _proc(stdout='{"success": true}')
            return _proc(stdout='{"success": true}')

        return runner, calls

    def test_unconfirmed_restore_persists_a_comment(self):
        runner, calls = self._runner(
            show_status="open", show_stage="plan_complete", update_applies=False,
        )

        restored = audit_runner._restore_child_pre_audit_lifecycle(
            "SA-0TESTCHILD000001", "completed", "in_review", runner=runner,
        )

        assert restored is False
        comments = [cmd for cmd in calls if "comment" in cmd and "add" in cmd]
        assert comments, "expected a persisted comment on the child"
        comment_text = comments[0][comments[0].index("--comment") + 1]
        assert "completed/in_review" in comment_text
        assert "FAILED" in comment_text
        assert "SA-0TESTCHILD000001" in comment_text

    def test_unverifiable_readback_persists_a_comment(self):
        runner, calls = self._runner(show_status="")

        restored = audit_runner._restore_child_pre_audit_lifecycle(
            "SA-0TESTCHILD000001", "completed", "in_review", runner=runner,
        )

        assert restored is False
        comments = [cmd for cmd in calls if "comment" in cmd and "add" in cmd]
        assert comments, "expected a persisted comment on the child"
        assert "completed/in_review" in comments[0][comments[0].index("--comment") + 1]

    def test_successful_restore_writes_no_comment(self):
        runner, calls = self._runner(
            show_status="open", show_stage="plan_complete", update_applies=True,
        )

        restored = audit_runner._restore_child_pre_audit_lifecycle(
            "SA-0TESTCHILD000001", "completed", "in_review", runner=runner,
        )

        assert restored is True
        assert not [cmd for cmd in calls if "comment" in cmd and "add" in cmd]
