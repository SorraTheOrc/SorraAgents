"""Regression tests for SESSION-persisted in-main-slot child verdicts.

Part of parent ``SA-0MWWE4XQ8005WM3C``.

The documented in-main-slot resume cycle is: perform each emitted
``[AUDIT_IN_MAIN_SLOT_WORK]`` screen, persist the child audit with the
documented ``wl audit-set <child> --ready-to-close <yes|no> --audit-file
<report>`` command, then re-run the parent to collect the verdicts.

A report written that way is **fingerprint-less in its text** — it carries no
``Audit content fingerprint (vN):`` line — but ``wl`` stores the item's
schema-2 content fingerprint in the audit RECORD (``audit-show --json`` →
``audit.fingerprint``), computed over the child's own title + description.
The reuse gates used to read only the report text, so they treated a
serviced, session-persisted report as having no fingerprint (re-screened it)
and the parent persist loop overwrote it with a pending placeholder (the
clobber).

These tests pin the three behaviours required by the parent item's AC5:

(a) the gap-mapped reuse path adopts a session-persisted, record-fingerprinted
    verdict with zero child screens;
(b) the persist-overwrite guard skips a pending child report over such a
    serviced audit;
(c) the documented ``wl audit-set`` storage shape is accepted by
    ``_get_child_content_fresh_verdict``.

Fixtures model the real ``wl audit-set`` storage shape — the report text has
no embedded fingerprint line and the audit RECORD carries a genuine schema-2
digest. No real ``pi`` or ``audit_runner`` subprocess is invoked; the runner
is a ``mock.MagicMock`` whose ``side_effect`` serves canned ``wl`` output.
"""
from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
from audit.scripts import audit_runner
from audit.tests.test_audit_runner_child_in_main_slot import (
    _e2e_runner,
    _stored_parent_report,
)
from audit.tests.test_audit_runner_phase1 import (
    _make_phase1_runner,
    _phase1_child,
)
from audit.tests.wl_helpers import stateful_wl_side_effect


@pytest.fixture(autouse=True)
def _free_audit_slot():
    """Neutralize the host-wide audit semaphore for deterministic tests."""
    with mock.patch.object(
        audit_runner, "_acquire_audit_slot", return_value=contextlib.nullcontext()
    ):
        yield


CHILD_DESC = "## Acceptance Criteria\n- CAC1: child criterion"
CHILD_KEY_FILE = "src/gap.py"
AUDITED_AT = "2026-08-01T00:00:00.000Z"
PARENT_HEAD = "b" * 40


def _proc(stdout: str):
    """A canned successful ``wl`` result (the runner's return shape)."""
    return SimpleNamespace(returncode=0, stdout=stdout, stderr="")


def _session_persisted_report(
    child_id: str = "CHILD-1",
    verdict: str = "Yes",
    criterion: str = "CAC1: child criterion",
    evidence: str = "src/gap.py:1",
) -> str:
    """A ``wl audit-set --audit-file`` shaped child report.

    Deliberately carries NO ``Audit content fingerprint`` line — exactly what
    the documented session persist command writes. The content fingerprint
    lives in the audit RECORD instead (see :func:`_record_fingerprint`).
    """
    return (
        f"Audit report for work item {child_id}\n\n"
        f"Ready to close: {verdict}\n\n"
        "## Summary\n"
        "Serviced in the main session and persisted by the agent.\n\n"
        "## Acceptance Criteria Status\n\n"
        "| # | Criterion | Verdict | Evidence |\n"
        "|---|-----------|---------|----------|\n"
        f"| 1 | {criterion} | met | {evidence} |"
    )


def _record_fingerprint(child_id: str, title: str, desc: str) -> str:
    """The schema-2 fingerprint ``wl audit-set`` stores in the audit record.

    ``wl`` computes ``computeContentFingerprint({title, description})`` — the
    item-data-only schema-2 formula — regardless of the report text. Reusing
    the runner's own schema-2 digest keeps the fixture byte-for-byte honest
    rather than a stub string.
    """
    fp = audit_runner._compute_content_fingerprint(
        mock.MagicMock(), child_id,
        work_item={"title": title, "description": desc}, schema=2,
    )
    assert fp is not None, "schema-2 fingerprint must be computable"
    return fp


class _SessionPersistedHarness:
    """Mock runner + ``cmd_issue`` driver modelling the ``wl audit-set`` shape.

    *child_audit_raw* maps child id -> report text served by ``wl audit-show``
    (no embedded fingerprint line). *child_audit_fp* maps child id -> the
    schema-2 digest the audit RECORD carries. A child absent from both maps
    has no stored audit.
    """

    def __init__(self, children, *, child_audit_raw=None, child_audit_fp=None,
                 child_updated_at=None):
        self.children = children
        self.child_audit_raw = child_audit_raw or {}
        self.child_audit_fp = child_audit_fp or {}
        self.child_updated_at = child_updated_at or "2026-08-05T00:00:00.000Z"

    def _child(self, child_id="CHILD-1", key_file=None, stage="in_review"):
        desc = CHILD_DESC
        if key_file:
            desc += f"\n\n## Key Files\n- {key_file}"
        return {
            "id": child_id,
            "title": f"Child {child_id}",
            "status": "completed" if stage == "done" else "in_progress",
            "stage": stage,
            "updatedAt": self.child_updated_at,
            "description": desc,
        }

    def _make_runner(self, children):
        """Mock runner for the parent-first (``audit_children=False``) flow."""
        mock_runner = mock.MagicMock()
        child_audit_raw = self.child_audit_raw
        child_audit_fp = self.child_audit_fp
        updated_at = self.child_updated_at

        def _side_effect(cmd):
            cmd_str = " ".join(cmd)

            if "audit-show" in cmd_str:
                child_id = cmd_str.split("audit-show", 1)[1].strip().split()[0]
                if child_id == "TEST-1":
                    return _proc(json.dumps({
                        "success": True,
                        "audit": {
                            "rawOutput": "TEST-1 audit report",
                            "auditedAt": "2026-01-01T00:00:00.000Z",
                        },
                    }))
                raw = child_audit_raw.get(child_id)
                if raw is None:
                    return _proc(json.dumps({"success": True, "audit": None}))
                audit = {"rawOutput": raw, "auditedAt": AUDITED_AT}
                fp = child_audit_fp.get(child_id)
                if fp:
                    # The ``wl audit-set`` storage shape: the digest lives in
                    # the RECORD, not in the report text.
                    audit["fingerprint"] = fp
                return _proc(json.dumps({"success": True, "audit": audit}))

            if "show" in cmd_str and "--children" not in cmd_str \
                    and "TEST-1" in cmd_str:
                return _proc(json.dumps({
                    "success": True,
                    "workItem": {
                        "id": "TEST-1", "status": "open",
                        "stage": "plan_complete",
                    },
                }))

            if "show" in cmd_str and "--children" not in cmd_str:
                child_id = cmd_str.split("show", 1)[1].strip().split()[0]
                return _proc(json.dumps({
                    "success": True,
                    "workItem": {
                        "id": child_id,
                        "title": f"Child {child_id}",
                        "description": CHILD_DESC,
                        "updatedAt": updated_at,
                    },
                }))

            if "--children" in cmd_str:
                return _proc(json.dumps({
                    "success": True,
                    "workItem": {
                        "id": "TEST-1",
                        "description": "## Acceptance Criteria\n"
                                       "- AC1: parent criterion",
                        "status": "in_progress",
                    },
                    "children": children,
                }))

            if "update" in cmd_str:
                return _proc(json.dumps({"success": True}))

            if cmd_str.startswith(("git status", "git diff")):
                return _proc("")

            return _proc(json.dumps({"success": True}))

        mock_runner.side_effect = stateful_wl_side_effect(_side_effect)
        return mock_runner

    def run(self, *, parent_verdict="unmet", gap_file=None, persist=False,
            persist_calls=None, in_main_slot=False, force=False):
        """Run ``cmd_issue`` in the parent-first flow, capturing the result."""
        captured = {}
        pi_calls = []
        triggered: list[str] = []

        def _fake_pi(issue_id, context, prompt, **kwargs):
            pi_calls.append(context)
            if context in ("parent", "phase2_deep"):
                evidence = f"{gap_file}:1" if gap_file else "parent.py:1"
                return {"extracted_text": json.dumps([
                    {"index": 0, "verdict": parent_verdict,
                     "evidence": evidence},
                ])}
            return {"extracted_text": json.dumps([
                {"index": 0, "verdict": "partial",
                 "evidence": "child pending"},
            ])}

        def _passthrough_phase2(work_item, ac_results, child_results, **kwargs):
            return (ac_results, child_results, True)

        original_assemble = audit_runner._assemble_issue_report

        def _capturing_assemble(issue, ac_results, child_results, **kwargs):
            captured["child_results"] = child_results
            captured["ac_results"] = ac_results
            return original_assemble(
                issue, ac_results, child_results, **kwargs)

        def _fake_persist(issue_id, report, worklog_dir=None):
            if persist_calls is not None:
                persist_calls.append((issue_id, report))
            return 0

        def _fake_subprocess_run(cmd, **kwargs):
            cmd_str = " ".join(cmd)
            if "audit_runner.py" in cmd_str and "issue" in cmd_str:
                triggered.append(cmd_str)
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        runner = self._make_runner(self.children)
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log",
                side_effect=_fake_pi))
            stack.enter_context(mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [],
                              "fixes_applied": 0}))
            stack.enter_context(mock.patch.object(
                audit_runner, "_assemble_issue_report",
                side_effect=_capturing_assemble))
            stack.enter_context(mock.patch.object(
                audit_runner, "_run_phase2_deep_analysis",
                side_effect=_passthrough_phase2))
            stack.enter_context(mock.patch.object(
                audit_runner.subprocess, "run",
                side_effect=_fake_subprocess_run))
            stack.enter_context(mock.patch.object(
                audit_runner, "persist_audit", side_effect=_fake_persist))
            stack.enter_context(mock.patch.object(
                audit_runner, "_resolve_audited_head",
                return_value=PARENT_HEAD))
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=persist, force=force, runner=runner,
                json_mode=False, parent_timeout=None,
                audit_children=False,
                child_in_main_slot=in_main_slot,
            )
        captured["pi_calls"] = pi_calls
        captured["triggered"] = triggered
        return rc, captured


class TestSessionPersistedGapMappedReuse:
    """AC5(a): a session-persisted, record-fingerprinted verdict is reused by
    the gap-mapped path with zero child screens."""

    def test_gap_mapped_reuses_session_persisted_verdict(self):
        """The gap-mapped child's stored audit carries no embedded
        fingerprint line but the audit RECORD carries the schema-2 digest, so
        the parent adopts the serviced ``Ready to close: Yes`` verdict, records
        ``reused_from`` + ``child_audit_ready`` and emits no child screen."""
        child_desc_with_key = CHILD_DESC + f"\n\n## Key Files\n- {CHILD_KEY_FILE}"
        raw = {"CHILD-1": _session_persisted_report()}
        fps = {
            "CHILD-1": _record_fingerprint(
                "CHILD-1", "Child CHILD-1", child_desc_with_key,
            ),
        }
        h = _SessionPersistedHarness(
            [{
                "id": "CHILD-1",
                "title": "Child CHILD-1",
                "status": "in_progress",
                "stage": "in_review",
                "updatedAt": "2026-08-05T00:00:00.000Z",
                "description": child_desc_with_key,
            }],
            child_audit_raw=raw, child_audit_fp=fps,
        )
        rc, captured = h.run(
            parent_verdict="unmet", gap_file=CHILD_KEY_FILE,
        )
        assert rc == 0
        child = {c["id"]: c for c in captured["child_results"]}["CHILD-1"]
        assert child.get("reused_from") == AUDITED_AT, (
            "session-persisted gap-mapped child must be reused from its "
            f"stored audit: {child!r}"
        )
        assert child["child_audit_ready"] is True
        child_screen_calls = [
            c for c in captured["pi_calls"] if c.startswith("child:")
        ]
        assert child_screen_calls == [], (
            "a reused session-persisted child must NOT be re-screened: "
            f"{child_screen_calls}"
        )
        assert audit_runner._pending_main_slot_child_ids(
            captured["child_results"]) == []

    def test_gap_mapped_still_screens_when_record_fingerprint_stale(self):
        """Negative control: a session-persisted report whose record digest no
        longer matches the child's content is NOT fresh — the child is still
        screened. Proves the additive fallback does not weaken the content
        gate."""
        child_desc_with_key = CHILD_DESC + f"\n\n## Key Files\n- {CHILD_KEY_FILE}"
        raw = {"CHILD-1": _session_persisted_report()}
        fps = {
            # Digest over DIFFERENT content → stale.
            "CHILD-1": _record_fingerprint(
                "CHILD-1", "Child CHILD-1", "## old child content",
            ),
        }
        h = _SessionPersistedHarness(
            [{
                "id": "CHILD-1",
                "title": "Child CHILD-1",
                "status": "in_progress",
                "stage": "in_review",
                "updatedAt": "2026-08-05T00:00:00.000Z",
                "description": child_desc_with_key,
            }],
            child_audit_raw=raw, child_audit_fp=fps,
        )
        rc, captured = h.run(
            parent_verdict="unmet", gap_file=CHILD_KEY_FILE,
        )
        assert rc == 0
        child = {c["id"]: c for c in captured["child_results"]}["CHILD-1"]
        assert not child.get("reused_from"), (
            f"a stale record fingerprint must NOT be reused: {child!r}"
        )
        assert child["child_audit_ready"] is False
        assert [
            c for c in captured["pi_calls"] if c.startswith("child:")
        ], "a stale session-persisted child must still be screened"


class TestSessionPersistedNeverClobbered:
    """AC5(b): the persist-overwrite guard skips a pending child report over a
    serviced session-persisted audit."""

    def test_persist_skips_pending_over_session_persisted_audit(self):
        """Parent passes (no gaps) and the child's screen is pending; the
        child's stored audit is a fresh ``wl audit-set`` report (record
        digest, no embedded line), so the parent must NOT persist its pending
        placeholder over it."""
        persist_calls: list[tuple[str, str]] = []
        raw = {"CHILD-1": _session_persisted_report()}
        fps = {
            # The guard re-fetches CHILD-1 via ``wl show`` (title
            # "Child CHILD-1", description CHILD_DESC).
            "CHILD-1": _record_fingerprint("CHILD-1", "Child CHILD-1", CHILD_DESC),
        }
        # Child pre-review so the in-main-slot screen stays pending.
        h = _SessionPersistedHarness(
            [], child_audit_raw=raw, child_audit_fp=fps,
        )
        h.children = [h._child("CHILD-1", stage="in_progress")]
        rc, captured = h.run(
            parent_verdict="met", persist=True,
            persist_calls=persist_calls, in_main_slot=True,
        )
        assert rc == 0
        assert audit_runner._pending_main_slot_child_ids(
            captured["child_results"]), (
            "test precondition: child screen must be pending in-main-slot"
        )
        persisted_ids = [i for i, _ in persist_calls]
        assert "CHILD-1" not in persisted_ids, (
            "parent persist must NOT overwrite a serviced session-persisted "
            f"child audit: {persisted_ids}"
        )
        assert "TEST-1" in persisted_ids

    def test_persist_writes_when_no_record_fingerprint(self):
        """Negative control: a truly fingerprint-less report (no embedded line
        AND no record digest) is still overwritten exactly as before — the
        additive fallback never invents a fingerprint."""
        persist_calls: list[tuple[str, str]] = []
        raw = {
            "CHILD-1": (
                "Audit report for work item CHILD-1\n"
                "Ready to close: Yes\n\n## Summary\nlegacy, no fingerprint"
            ),
        }
        h = _SessionPersistedHarness([])
        h.children = [h._child("CHILD-1", stage="in_progress")]
        h.child_audit_raw = raw
        h.child_audit_fp = {}
        rc, captured = h.run(
            parent_verdict="met", persist=True,
            persist_calls=persist_calls, in_main_slot=True,
        )
        assert rc == 0
        assert audit_runner._pending_main_slot_child_ids(
            captured["child_results"])
        persisted_ids = [i for i, _ in persist_calls]
        assert "CHILD-1" in persisted_ids, (
            "a fingerprint-less audit must not block persistence "
            f"(pre-existing behaviour): {persisted_ids}"
        )
        assert "TEST-1" in persisted_ids


class TestRecordFingerprintAcceptance:
    """AC5(c): ``_get_child_content_fresh_verdict`` accepts the documented
    ``wl audit-set`` storage shape."""

    def _runner(self, *, record_fp, raw_output):
        runner = mock.MagicMock()

        def _side_effect(cmd):
            cmd_str = " ".join(cmd)
            if "audit-show" in cmd_str:
                audit = {"rawOutput": raw_output, "auditedAt": AUDITED_AT}
                if record_fp is not None:
                    audit["fingerprint"] = record_fp
                return _proc(json.dumps({"success": True, "audit": audit}))
            if "show" in cmd_str and "--children" not in cmd_str:
                return _proc(json.dumps({
                    "success": True,
                    "workItem": {
                        "id": "CHILD-1",
                        "title": "Child CHILD-1",
                        "description": CHILD_DESC,
                    },
                }))
            return _proc(json.dumps({"success": True}))

        runner.side_effect = _side_effect
        return runner

    def test_accepts_record_fingerprint_without_embedded_line(self):
        """A fresh record digest (schema-2 over the child's current content)
        with a ``Ready to close: Yes`` report and no embedded line yields
        ``(True, auditedAt)`` — zero ambiguity."""
        child = {"id": "CHILD-1", "title": "Child CHILD-1",
                 "description": CHILD_DESC}
        fp = _record_fingerprint("CHILD-1", "Child CHILD-1", CHILD_DESC)
        runner = self._runner(
            record_fp=fp, raw_output=_session_persisted_report(),
        )
        verdict, audited_at = audit_runner._get_child_content_fresh_verdict(
            runner, "CHILD-1", child=child,
        )
        assert verdict is True
        assert audited_at == AUDITED_AT

    def test_rejects_when_no_embedded_line_and_no_record(self):
        """Fingerprint-less in both places → not provably content-fresh →
        ``(None, None)`` (unchanged legacy behaviour)."""
        child = {"id": "CHILD-1", "title": "Child CHILD-1",
                 "description": CHILD_DESC}
        runner = self._runner(
            record_fp=None, raw_output=_session_persisted_report(),
        )
        verdict, audited_at = audit_runner._get_child_content_fresh_verdict(
            runner, "CHILD-1", child=child,
        )
        assert verdict is None
        assert audited_at is None

    def test_embedded_line_still_authoritative_over_record(self):
        """A runner-persisted report that DOES embed a v2 line keeps the
        strict embedded gate even when the record digest disagrees: the
        embedded line wins (the record digest is only a fallback)."""
        child = {"id": "CHILD-1", "title": "Child CHILD-1",
                 "description": CHILD_DESC}
        embedded_fp = _record_fingerprint("CHILD-1", "Child CHILD-1", CHILD_DESC)
        report = (
            "Ready to close: Yes\n\n"
            f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIXES[2]}{embedded_fp}\n\n"
            "## Acceptance Criteria Status\n\n"
            "| # | Criterion | Verdict | Evidence |\n"
            "|---|-----------|---------|----------|\n"
            "| 1 | CAC1: child criterion | met | child.py:1 |"
        )
        # Record digest over DIFFERENT content would fail if consulted, but
        # the embedded line must win.
        runner = self._runner(
            record_fp="0" * 64,
            raw_output=report,
        )
        verdict, audited_at = audit_runner._get_child_content_fresh_verdict(
            runner, "CHILD-1", child=child,
        )
        assert verdict is True
        assert audited_at == AUDITED_AT


class TestSessionPersistedResumeCycleEndToEnd:
    """AC4: the documented resume cycle converges with a session-persisted
    (record-fingerprinted, no embedded line) child audit.

    Mirrors ``TestResumeCycleEndToEnd`` in
    ``test_audit_runner_child_in_main_slot.py`` — first run emits the screen
    and writes the ``<id>.pending-screens.json`` signal; the session services
    the screen and persists the child audit with ``wl audit-set`` (report text
    has no fingerprint line, the audit RECORD carries the digest); the parent
    re-run collects the verdict with zero child ``pi`` calls, clears the
    ``Child screens pending`` gate, empties ``pending_child_screens`` and
    removes the signal.
    """

    def _child(self) -> dict:
        return _phase1_child(1, stage="in_review")

    def _child_record_fp(self) -> str:
        child = self._child()
        fp = audit_runner._compute_content_fingerprint(
            mock.MagicMock(), "CHILD-1",
            work_item={"title": child["title"],
                       "description": child["description"]},
            schema=2,
        )
        assert fp is not None
        return fp

    def _signal(self, tmp_path) -> Path:
        return Path(tmp_path) / (
            f"TEST-1{audit_runner.PENDING_SCREENS_SIGNAL_SUFFIX}"
        )

    def _runner(self, *, child_report, child_record_fp, parent_audit_raw):
        """End-to-end runner that serves the ``wl audit-set`` storage shape.

        Builds on :func:`_e2e_runner` (real parent/child ``wl`` surface, git
        HEAD, checkpoint store) and injects the schema-2 digest into the
        child's audit RECORD — the report text stays fingerprint-less, exactly
        as ``wl audit-set --audit-file`` stores it.
        """
        base_runner, _ = _e2e_runner(
            [self._child()],
            child_audit_raw={"CHILD-1": child_report} if child_report else None,
            parent_audit_raw=parent_audit_raw,
        )
        inner = base_runner.side_effect

        def _side_effect(cmd):
            result = inner(cmd)
            cmd_str = " ".join(str(c) for c in cmd)
            if (
                "audit-show" in cmd_str
                and "CHILD-1" in cmd_str
                and child_record_fp
                and getattr(result, "returncode", 1) == 0
            ):
                data = json.loads(result.stdout)
                if data.get("audit"):
                    data["audit"]["fingerprint"] = child_record_fp
                    return SimpleNamespace(
                        returncode=0, stdout=json.dumps(data), stderr="",
                    )
            return result

        base_runner.side_effect = _side_effect
        return base_runner

    def _run(self, capsys, tmp_path, *, child_report=None, child_record_fp=None,
             parent_audit_raw=None, json_mode=False):
        context_log: list[str] = []

        def _capture(issue_id, context, prompt, **kwargs):
            context_log.append(context)
            return {"extracted_text": json.dumps([
                {"index": 0, "verdict": "met", "evidence": "parent.py:1"},
            ])}

        runner = self._runner(
            child_report=child_report,
            child_record_fp=child_record_fp,
            parent_audit_raw=parent_audit_raw,
        )
        with mock.patch.object(
            audit_runner, "_call_pi_and_maybe_log", side_effect=_capture
        ), mock.patch(
            "code_review.scripts.code_quality.run_code_quality",
            return_value={"success": True, "findings": [],
                          "fixes_applied": 0},
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=False, runner=runner,
                audit_children=True, child_in_main_slot=True,
                json_mode=json_mode, checkpoint_dir=str(tmp_path),
            )
        captured = capsys.readouterr()
        child_ctx = [
            c for c in context_log
            if c.startswith(("child:", "phase2_child"))
        ]
        return rc, captured.out, captured.err, child_ctx

    def test_resume_cycle_converges_with_session_persisted_audit(
        self, tmp_path, capsys,
    ):
        """First run emits the screen + signal; the session persists the
        child audit with the documented ``wl audit-set`` shape; the re-run
        collects it, clears the gate and removes the signal — zero child pi
        calls."""
        signal = self._signal(tmp_path)

        # Run 1 — pre-service: the in-main-slot screen is emitted, the
        # resumable signal is written.
        rc1, out1, err1, ctx1 = self._run(capsys, tmp_path)
        assert rc1 == 0
        assert ctx1 == []
        assert "Child screens pending: 1 (main-slot) — CHILD-1" in out1
        assert audit_runner.IN_MAIN_SLOT_WORK_MARKER in err1
        assert signal.is_file(), "first run did not persist the signal"

        # The session services the screen and persists the child audit with
        # the documented command: report text has NO fingerprint line, the
        # audit RECORD carries the schema-2 digest.
        rc2, out2, err2, ctx2 = self._run(
            capsys, tmp_path,
            child_report=_session_persisted_report(),
            child_record_fp=self._child_record_fp(),
            parent_audit_raw=_stored_parent_report(),
            json_mode=True,
        )
        assert rc2 == 0
        assert ctx2 == [], "a serviced child must cost zero child pi calls"
        # D1: a content-fresh stored parent report does not short-circuit
        # while the pending-screens signal is outstanding.
        assert "Skipping: audit still fresh" not in out2
        assert "Freshness gate bypassed" in err2

        payload = json.loads(out2)
        assert payload["pending_child_screens"] == []
        assert payload["ready_to_close"] is True
        assert not signal.exists(), "pending-screens signal not cleared"


# ---------------------------------------------------------------------------
# SA-0MWY4Z2060040TLK AC3 — legacy time-gate compatibility floor
# ---------------------------------------------------------------------------


def _legacy_child(updated_at: str = "2026-07-31T00:00:00.000Z") -> dict:
    desc = CHILD_DESC + f"\n\n## Key Files\n- {CHILD_KEY_FILE}"
    return {
        "id": "CHILD-1",
        "title": "Child CHILD-1",
        "status": "in_progress",
        "stage": "in_review",
        "updatedAt": updated_at,
        "description": desc,
    }


class TestLegacyTimeGateFallback:
    """A fingerprint-less (older ``wl``) report falls back to the legacy time
    gate in the gap-mapped branch; a time-stale one is still re-screened."""

    def test_gap_mapped_reuses_legacy_time_fresh_fingerprint_less_verdict(self):
        updated = "2026-07-31T00:00:00.000Z"  # BEFORE auditedAt → fresh
        h = _SessionPersistedHarness(
            [_legacy_child(updated)],
            child_audit_raw={"CHILD-1": _session_persisted_report()},
            child_audit_fp={},  # no embedded line AND no record fingerprint
            child_updated_at=updated,
        )
        rc, captured = h.run(parent_verdict="unmet", gap_file=CHILD_KEY_FILE)
        assert rc == 0
        child = {c["id"]: c for c in captured["child_results"]}["CHILD-1"]
        assert child.get("reused_from") == AUDITED_AT, (
            f"time-fresh legacy child must be reused: {child!r}"
        )
        assert child["child_audit_ready"] is True
        assert [c for c in captured["pi_calls"] if c.startswith("child:")] == []

    def test_gap_mapped_still_screens_when_legacy_time_gate_stale(self):
        updated = "2026-08-05T00:00:00.000Z"  # AFTER auditedAt → stale
        h = _SessionPersistedHarness(
            [_legacy_child(updated)],
            child_audit_raw={"CHILD-1": _session_persisted_report()},
            child_audit_fp={},
            child_updated_at=updated,
        )
        rc, captured = h.run(parent_verdict="unmet", gap_file=CHILD_KEY_FILE)
        assert rc == 0
        child = {c["id"]: c for c in captured["child_results"]}["CHILD-1"]
        assert not child.get("reused_from"), (
            f"time-stale legacy child must NOT be reused: {child!r}"
        )
        assert child["child_audit_ready"] is False
        assert [c for c in captured["pi_calls"] if c.startswith("child:")]

    def test_gap_mapped_still_screens_when_updated_at_unavailable(self):
        """Fail-closed: a fingerprint-less report whose ``updatedAt`` cannot
        be determined is NOT time-fresh (the legacy floor must not accept it
        fail-open) — the child is still screened."""
        child = _legacy_child()
        child.pop("updatedAt", None)
        h = _SessionPersistedHarness(
            [child],
            child_audit_raw={"CHILD-1": _session_persisted_report()},
            child_audit_fp={},
            child_updated_at=None,
        )
        rc, captured = h.run(parent_verdict="unmet", gap_file=CHILD_KEY_FILE)
        assert rc == 0
        result = {c["id"]: c for c in captured["child_results"]}["CHILD-1"]
        assert not result.get("reused_from"), (
            f"an unverifiable updatedAt must not yield reuse: {result!r}"
        )
        assert result["child_audit_ready"] is False
        assert [c for c in captured["pi_calls"] if c.startswith("child:")]


# ---------------------------------------------------------------------------
# SA-0MWY4Z4G00052ROF AC2/AC5 — shared serviced predicate + placeholder guard
# ---------------------------------------------------------------------------


def _pending_placeholder_report(child_id: str = "CHILD-1") -> str:
    """A parent-persisted in-main-slot pending placeholder as stored by
    ``wl audit-set`` (``partial`` + the main-session review marker)."""
    return (
        f"Ready to close: No\n\n"
        f"Audit report for work item {child_id}\n\n"
        "## Acceptance Criteria Status\n\n"
        "| # | Criterion | Verdict | Evidence |\n"
        "|---|-----------|---------|----------|\n"
        "| 1 | CAC1: child criterion | partial | In-main-slot child Phase-1 "
        "AC screen emitted to the main LLM slot; verdict pending "
        "main-session review. |"
    )


def _verdict_runner(*, raw_output, record_fp=None,
                    audited_at=AUDITED_AT,
                    updated_at="2026-07-31T00:00:00.000Z"):
    """Minimal runner for ``_stored_child_verdict_is_serviced`` unit tests."""
    runner = mock.MagicMock()

    def _side_effect(cmd):
        cmd_str = " ".join(cmd)
        if "audit-show" in cmd_str:
            if raw_output is None:
                return _proc(json.dumps({"success": True, "audit": None}))
            audit = {"rawOutput": raw_output, "auditedAt": audited_at}
            if record_fp is not None:
                audit["fingerprint"] = record_fp
            return _proc(json.dumps({"success": True, "audit": audit}))
        if "show" in cmd_str and "--children" not in cmd_str:
            work_item = {
                "id": "CHILD-1", "title": "Child CHILD-1",
                "description": CHILD_DESC,
            }
            if updated_at is not None:
                work_item["updatedAt"] = updated_at
            return _proc(json.dumps({"success": True, "workItem": work_item}))
        return _proc(json.dumps({"success": True}))

    runner.side_effect = _side_effect
    return runner


class TestStoredChildVerdictIsServiced:
    """AC2: one shared predicate decides whether a stored child audit is a
    serviced verdict (fresh by content OR legacy time gate, real verdict, and
    not itself a pending placeholder)."""

    def test_content_fresh_record_fingerprint_is_serviced(self):
        fp = _record_fingerprint("CHILD-1", "Child CHILD-1", CHILD_DESC)
        runner = _verdict_runner(
            raw_output=_session_persisted_report(), record_fp=fp,
        )
        assert audit_runner._stored_child_verdict_is_serviced(
            runner, "CHILD-1",
        ) is True

    def test_legacy_time_fresh_report_is_serviced(self):
        runner = _verdict_runner(raw_output=_session_persisted_report())
        assert audit_runner._stored_child_verdict_is_serviced(
            runner, "CHILD-1",
        ) is True

    def test_stale_content_is_not_serviced(self):
        fp = _record_fingerprint(
            "CHILD-1", "Child CHILD-1", "## old child content",
        )
        runner = _verdict_runner(
            raw_output=_session_persisted_report(), record_fp=fp,
        )
        assert audit_runner._stored_child_verdict_is_serviced(
            runner, "CHILD-1",
        ) is False

    def test_legacy_time_stale_report_is_not_serviced(self):
        runner = _verdict_runner(
            raw_output=_session_persisted_report(),
            updated_at="2026-08-05T00:00:00.000Z",
        )
        assert audit_runner._stored_child_verdict_is_serviced(
            runner, "CHILD-1",
        ) is False

    def test_legacy_report_without_updated_at_is_not_serviced(self):
        """Fail-closed: an unverifiable updatedAt never counts as time-fresh."""
        runner = _verdict_runner(
            raw_output=_session_persisted_report(), updated_at=None,
        )
        assert audit_runner._stored_child_verdict_is_serviced(
            runner, "CHILD-1",
        ) is False

    def test_report_without_verdict_is_not_serviced(self):
        runner = _verdict_runner(
            raw_output="Audit report for work item CHILD-1\nno verdict line",
        )
        assert audit_runner._stored_child_verdict_is_serviced(
            runner, "CHILD-1",
        ) is False

    def test_pending_placeholder_is_not_serviced(self):
        runner = _verdict_runner(raw_output=_pending_placeholder_report())
        assert audit_runner._stored_child_verdict_is_serviced(
            runner, "CHILD-1",
        ) is False

    def test_no_stored_audit_is_not_serviced(self):
        runner = _verdict_runner(raw_output=None)
        assert audit_runner._stored_child_verdict_is_serviced(
            runner, "CHILD-1",
        ) is False


class TestNeverClobberedSharedPredicate:
    """AC2/AC5: the persist-overwrite guard uses the shared serviced predicate;
    a legacy time-fresh audit is protected and a stored pending placeholder
    stays overwritable."""

    def test_persist_skips_pending_over_legacy_time_fresh_audit(self):
        persisted: list[tuple[str, str]] = []
        updated = "2026-07-31T00:00:00.000Z"
        h = _SessionPersistedHarness([], child_audit_raw={
            "CHILD-1": _session_persisted_report(),
        }, child_updated_at=updated)
        h.children = [_legacy_child(updated)]
        h.children[0]["stage"] = "in_progress"
        rc, captured = h.run(
            parent_verdict="met", persist=True,
            persist_calls=persisted, in_main_slot=True,
        )
        assert rc == 0
        assert audit_runner._pending_main_slot_child_ids(
            captured["child_results"])
        assert "CHILD-1" not in [i for i, _ in persisted], (
            "a time-fresh legacy serviced audit must not be overwritten: "
            f"{persisted}"
        )

    def test_persist_overwrites_stored_pending_placeholder(self):
        persisted: list[tuple[str, str]] = []
        h = _SessionPersistedHarness([], child_audit_raw={
            "CHILD-1": _pending_placeholder_report(),
        })
        h.children = [h._child("CHILD-1", stage="in_progress")]
        rc, captured = h.run(
            parent_verdict="met", persist=True,
            persist_calls=persisted, in_main_slot=True,
        )
        assert rc == 0
        assert audit_runner._pending_main_slot_child_ids(
            captured["child_results"])
        assert "CHILD-1" in [i for i, _ in persisted], (
            "a stored pending placeholder must stay overwritable so no stale "
            f"pending state is frozen: {persisted}"
        )

    def test_force_bypasses_the_guard_and_persists(self):
        persisted: list[tuple[str, str]] = []
        child_desc_with_key = CHILD_DESC + f"\n\n## Key Files\n- {CHILD_KEY_FILE}"
        fp = _record_fingerprint(
            "CHILD-1", "Child CHILD-1", child_desc_with_key,
        )
        h = _SessionPersistedHarness([], child_audit_raw={
            "CHILD-1": _session_persisted_report(),
        }, child_audit_fp={"CHILD-1": fp})
        h.children = [h._child("CHILD-1", stage="in_progress")]
        rc, _captured = h.run(
            parent_verdict="met", persist=True,
            persist_calls=persisted, in_main_slot=True, force=True,
        )
        assert rc == 0
        assert "CHILD-1" in [i for i, _ in persisted], (
            f"--force must bypass the overwrite guard: {persisted}"
        )


# ---------------------------------------------------------------------------
# SA-0MWY4Z9XN00256T3 AC5 — persist-command surfaces
# ---------------------------------------------------------------------------


class TestPersistCommandSurfaces:
    """The emitted payload, the pending gate text and the signal instructions
    all name the exact ``wl audit-set ... --audit-file`` persist command."""

    def test_emitted_payload_carries_persist_command(self, capsys):
        child = _phase1_child(1)
        mock_runner, _ = _make_phase1_runner([child])
        audit_runner._phase1_review_child_acs(
            0, child,
            phase1_model="test-model", full_model="test-model",
            pi_bin="pi", debug_log=None, timeout=None,
            runner=mock_runner,
            script_failure_callback=lambda ctx, exc: None,
            child_in_main_slot=True,
        )
        err = capsys.readouterr().err
        line = next(
            ln for ln in err.splitlines()
            if audit_runner.IN_MAIN_SLOT_WORK_MARKER in ln
        )
        payload = json.loads(line.split(" ", 3)[3])
        cmd = payload["persist_command"]
        assert "wl audit-set" in cmd
        assert "CHILD-1" in cmd
        assert "--ready-to-close" in cmd and "--audit-file" in cmd

    def test_pending_gate_text_names_persist_command(self):
        child = {
            "id": "CHILD-1", "title": "Child CHILD-1",
            "status": "in_progress", "stage": "in_review",
            "ac_results": [{
                "text": "CAC1", "verdict": "partial",
                "evidence": "pending "
                + audit_runner.MAIN_SLOT_PENDING_EVIDENCE,
            }],
        }
        report = audit_runner._assemble_issue_report(
            {"id": "TEST-1"},
            [{"text": "AC one", "verdict": "met", "evidence": "x.py:1"}],
            [child],
        )
        assert "wl audit-set" in report
        assert "--audit-file" in report
        assert audit_runner.MAIN_SLOT_PENDING_EVIDENCE in report

    def test_signal_instructions_name_persist_command(self, tmp_path):
        audit_runner._write_pending_screens_signal(
            ["CHILD-1"], "TEST-1", tmp_path, str(tmp_path),
        )
        signal = tmp_path / "TEST-1.pending-screens.json"
        data = json.loads(signal.read_text(encoding="utf-8"))
        instructions = data["instructions"]
        assert "wl audit-set" in instructions
        assert "--ready-to-close" in instructions
        assert "--audit-file" in instructions
