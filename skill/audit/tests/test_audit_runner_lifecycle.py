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
from audit.tests.wl_helpers import stateful_wl_side_effect


def _assert_cas_lifecycle_write(
    updates, *, status, stage, producer_flag=None, priority=None,
):
    """Assert the terminal lifecycle write's contract, CAS guard included.

    AC5 (SA-0MWFMV31W00532T3): restore/demotion writes carry
    ``--if-status``/``--if-stage`` so they can never blind-overwrite a
    concurrent writer. The exact CAS *values* (the pair equals the state read
    immediately before the write) are pinned by
    ``test_audit_runner_restore_race.py::TestRestoreCasGuards``, which drives a
    harness with full control of the observed lifecycle; here the guard's
    presence and the unchanged lifecycle contract are what matter.

    *priority* (SA-0MX3B6NEU0000HIK AC8): ``None`` (default) asserts the write
    carries no ``--priority`` flag at all — every non-demoting write keeps its
    hands off priority; a string asserts the write sets exactly that priority
    (the explicit-``No`` demotion passes ``"critical"``).
    """
    assert updates, "expected at least one wl update command"
    cmd = updates[-1]
    if cmd[:1] == ["wl"] and len(cmd) >= 3 and cmd[1] == "--worklog-dir":
        cmd = ["wl"] + cmd[3:]

    def value(command, flag):
        return command[command.index(flag) + 1] if flag in command else None

    assert cmd[:3] == ["wl", "update", "TEST-1"], cmd
    assert value(cmd, "--status") == status, cmd
    assert value(cmd, "--stage") == stage, cmd
    assert value(cmd, "--assignee") == "", cmd
    if producer_flag is None:
        assert "--needs-producer-review" not in cmd, cmd
    else:
        assert value(cmd, "--needs-producer-review") == producer_flag, cmd
    if priority is None:
        assert "--priority" not in cmd, cmd
    else:
        assert value(cmd, "--priority") == priority, cmd
    assert value(cmd, "--if-status"), cmd
    assert value(cmd, "--if-stage"), cmd
    assert cmd[-1] == "--json", cmd


class TestCoerceValidStatusStage:
    """Unit tests for the _coerce_valid_status_stage helper.

    Ensures the helper validates status/stage pairs against the
    _STATUS_STAGE_COMPAT mapping and coerces invalid combinations to valid
    defaults (preserving the captured status, adjusting only the stage).
    """

    def test_valid_combo_returns_unchanged(self):
        """A valid (status, stage) pair is returned as-is."""
        result = audit_runner._coerce_valid_status_stage("open", "plan_complete")
        assert result == ("open", "plan_complete")

        result = audit_runner._coerce_valid_status_stage("completed", "in_review")
        assert result == ("completed", "in_review")

        result = audit_runner._coerce_valid_status_stage("completed", "done")
        assert result == ("completed", "done")

    def test_none_status_defaults_to_open(self):
        """None status defaults to 'open'."""
        result = audit_runner._coerce_valid_status_stage(None, "plan_complete")
        assert result == ("open", "plan_complete")

    def test_none_stage_applies_default_logic(self):
        """None stage uses the fallback: in_review for completed, plan_complete otherwise."""
        result = audit_runner._coerce_valid_status_stage("completed", None)
        assert result == ("completed", "in_review")

        result = audit_runner._coerce_valid_status_stage("open", None)
        assert result == ("open", "plan_complete")

    def test_invalid_combo_blocked_in_review_coerces_to_plan_complete(self, capsys):
        """blocked/in_review is invalid → coerced to blocked/plan_complete."""
        result = audit_runner._coerce_valid_status_stage("blocked", "in_review")
        assert result == ("blocked", "plan_complete")
        err = capsys.readouterr().err
        assert "Warning" in err
        assert "blocked/in_review" in err
        assert "coercing to (blocked/plan_complete)" in err

    def test_invalid_combo_in_progress_in_review_is_recovered_to_completed(self, capsys):
        """WL-0MV85WE7Q00044P9: the legacy audit-claim hybrid
        in-progress/in_review is restored to completed/in_review — never
        coerced to in-progress/plan_complete (which strands review-queue items)."""
        result = audit_runner._coerce_valid_status_stage("in-progress", "in_review")
        assert result == ("completed", "in_review")
        err = capsys.readouterr().err
        assert "legacy audit-claim" in err

    def test_legacy_hybrid_in_progress_done_is_recovered_to_completed(self):
        """WL-0MV85WE7Q00044P9: in-progress/done is likewise a legacy hybrid
        and restores to completed/done."""
        result = audit_runner._coerce_valid_status_stage("in-progress", "done")
        assert result == ("completed", "done")

    def test_invalid_combo_blocked_done_coerces(self, capsys):
        """blocked/done is invalid → coerced to blocked/plan_complete."""
        result = audit_runner._coerce_valid_status_stage("blocked", "done")
        assert result == ("blocked", "plan_complete")
        err = capsys.readouterr().err
        assert "coercing to" in err

    def test_all_valid_combinations(self):
        """Every valid combo from the mapping is accepted unchanged."""
        for status, valid_stages in audit_runner._STATUS_STAGE_COMPAT.items():
            for stage in valid_stages:
                result = audit_runner._coerce_valid_status_stage(status, stage)
                assert result == (status, stage), (
                    f"Expected ({status}, {stage}) to be valid"
                )

    def test_unknown_status_defaults_to_plan_complete(self, capsys):
        """An unknown status falls back to plan_complete for the stage."""
        result = audit_runner._coerce_valid_status_stage("unknown-status", "in_review")
        assert result == ("unknown-status", "plan_complete")
        err = capsys.readouterr().err
        assert "Warning" in err


@pytest.fixture(autouse=True)
def _free_audit_slot():
    """Neutralize the host-wide audit semaphore for deterministic unit tests.

    ``_call_pi`` acquires the real cross-process audit semaphore before
    launching the (mocked) subprocess. Under concurrent audit load the
    semaphore can saturate, making these timing-path unit tests flaky (see
    SA-0MSCDC4750019G9Y, SA-0MSCDC76A007JCJK). Replace it with a
    null-context so the mocked return paths are exercised directly.

    The real semaphore behavior is covered separately by
    ``test_audit_runner_concurrency.py``.
    """
    with mock.patch.object(
        audit_runner, "_acquire_audit_slot", return_value=contextlib.nullcontext()
    ):
        yield

class TestVerdictDrivenStatusLifecycle:
    """Tests for the verdict-driven status transition in cmd_issue's finally.

    The audit runner must leave the work item in a state consistent with its
    audit verdict (SA-0MSAWFTZX003T042):

      - Ready to close: Yes → status=completed, stage=in_review (stage kept
        as 'done' when the item is already in a terminal done stage)
      - Ready to close: No → status=open, stage=plan_complete
      - Failure / unparseable verdict (infrastructure failure) → restore the
        captured pre-audit status/stage + cleared assignee; the item is
        never demoted to open unless the verdict was an explicit No
      - Freshness-gate skip → no lifecycle transitions
    """

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _make_runner(self, updates, status="open", stage="plan_complete",
                     description="", children=None, fail_children_show=False,
                     parent_id=None, priority="high", assignee=""):
        """Build a mock runner that records every ``wl update`` command.

        Handles the exact ``wl`` command sequence issued by ``cmd_issue``:
        status capture, in_progress claim, children fetch, and the
        verdict-driven terminal transition in the ``finally`` block.

        *assignee* models the item's ``wl show`` claim field (always present
        in the real payload) and is kept stateful across ``--assignee``
        writes so a release readback reflects the applied write.
        """
        mock_runner = mock.MagicMock()
        claim = {"assignee": assignee}

        def _side_effect(cmd):
            cmd_str = " ".join(cmd)

            if "update" in cmd_str:
                updates.append(list(cmd))
                if "--assignee" in cmd:
                    claim["assignee"] = cmd[cmd.index("--assignee") + 1]
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}), stderr="",
                )

            # Original status/stage capture → wl show <id> --json.
            # The captured work item carries an optional parentId so tests can
            # exercise the top-level vs child producer-review gating.
            if "show" in cmd_str and "--children" not in cmd_str:
                wi = {
                    "id": "TEST-1", "status": status, "stage": stage,
                    "assignee": claim["assignee"],
                }
                if priority is not None:
                    wi["priority"] = priority
                if parent_id is not None:
                    wi["parentId"] = parent_id
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({"success": True, "workItem": wi}),
                    stderr="",
                )

            # wl show <id> --children --json (optionally failing)
            if "--children" in cmd_str:
                if fail_children_show:
                    return SimpleNamespace(returncode=1, stdout="", stderr="boom")
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": "TEST-1",
                            "description": description,
                            "status": status,
                            "stage": stage,
                        },
                        "children": children or [],
                    }),
                    stderr="",
                )

            # Fallback for any unexpected command
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )

        mock_runner.side_effect = stateful_wl_side_effect(_side_effect)
        return mock_runner

    def _run_issue(self, updates, verdict_report, runner=None, **runner_kwargs):
        """Run cmd_issue with a controlled report verdict and no real subprocesses."""
        mock_runner = runner or self._make_runner(updates, **runner_kwargs)
        with (
            mock.patch.object(
                audit_runner, "_assemble_issue_report",
                return_value=verdict_report,
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [], "fixes_applied": 0},
            ),
        ):
            return audit_runner.cmd_issue(
                "TEST-1", persist=False, force=True, runner=mock_runner,
            )

    def _last_update(self, updates):
        """Return the last wl update command recorded (the terminal transition).

        Strips a leading ``--worklog-dir <path>`` pair that StatusLifecycle
        injects when the audit runner is invoked from inside a git worktree,
        so the assertions below are cwd-independent.
        """
        assert updates, "expected at least one wl update command"
        cmd = updates[-1]
        if cmd[:1] == ["wl"] and len(cmd) >= 3 and cmd[1] == "--worklog-dir":
            cmd = ["wl"] + cmd[3:]
        return cmd

    # ------------------------------------------------------------------
    # Ready to close: Yes
    # ------------------------------------------------------------------

    def test_ready_yes_sets_completed_in_review_with_producer_hold(self):
        """AC1: Ready to close: Yes → status=completed, stage=in_review.

        Applies regardless of the pre-audit status (here: in_progress). The
        item has no parent, so the terminal update sets the restored
        --needs-producer-review flag and clears the audit claim
        (WL-0MVAMS4RO000H3B0 F6 / Q2=C).
        """
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            status="in_progress", stage="in_progress",
        )
        assert self._last_update(updates) == [
            "wl", "update", "TEST-1",
            "--status", "completed", "--stage", "in_review",
            "--assignee", "", "--needs-producer-review", "yes", "--json",
        ]

    def test_ready_yes_child_clears_assignee(self):
        """AC2: Ready to close: Yes on a child item (has a parent) clears the
        assignee — the parent's review covers the subtree, so no
        ``needsProducerReview`` hold.
        """
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            status="in_progress", stage="in_progress",
            parent_id="PARENT-1",
        )
        assert self._last_update(updates) == [
            "wl", "update", "TEST-1",
            "--status", "completed", "--stage", "in_review",
            "--assignee", "", "--json",
        ]

    def test_ready_yes_keeps_terminal_done_stage(self):
        """AC1: Ready to close: Yes keeps a pre-existing 'done' stage, and a
        top-level item gets the ``needsProducerReview`` hold."""
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            status="completed", stage="done",
        )
        last = self._last_update(updates)
        assert "--status" in last and "completed" in last
        assert "--stage" not in last  # stage stays 'done'
        assert "--needs-producer-review" in last and "yes" in last
        assert last[last.index("--assignee") + 1] == ""

    def test_ready_yes_child_keeps_terminal_done_stage(self):
        """AC2: A child keeps a pre-existing 'done' stage and clears the
        assignee (no ``needsProducerReview`` hold)."""
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            status="completed", stage="done",
            parent_id="PARENT-1",
        )
        last = self._last_update(updates)
        assert "--status" in last and "completed" in last
        assert "--stage" not in last  # stage stays 'done'
        assert "--needs-producer-review" not in last
        assert last[last.index("--assignee") + 1] == ""

    def test_ready_yes_idempotent_on_completed_in_review(self):
        """AC6: Re-auditing a completed/in_review item with Yes stays completed/in_review."""
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            status="completed", stage="in_review",
        )
        assert self._last_update(updates) == [
            "wl", "update", "TEST-1",
            "--status", "completed", "--stage", "in_review",
            "--assignee", "", "--needs-producer-review", "yes", "--json",
        ]

    # ------------------------------------------------------------------
    # Ready to close: No
    # ------------------------------------------------------------------

    def test_ready_no_sets_open_plan_complete(self):
        """AC2: Ready to close: No → status=open, stage=plan_complete.

        Applies regardless of the pre-audit status (here: completed/in_review,
        i.e. a failing re-audit demotes the item). An independent top-level
        ``No`` also flags the item for producer review (SA-0MVR9B1UH002BUST
        AC3).
        """
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: No\n\n## Summary\n2 unmet.",
            status="completed", stage="in_review",
        )
        _assert_cas_lifecycle_write(
            updates, status="open", stage="plan_complete", producer_flag="yes",
            priority="critical",
        )

    def test_ready_no_moves_open_item_to_plan_complete(self):
        """AC2: No on an already-open item still lands at open/plan_complete."""
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: No\n\n## Summary\nunmet.",
            status="open", stage="in_progress",
        )
        _assert_cas_lifecycle_write(
            updates, status="open", stage="plan_complete", producer_flag="yes",
            priority="critical",
        )

    def test_ready_no_escalates_priority_to_critical(self):
        """AC1 (SA-0MX3B6NEU0000HIK): a genuine explicit No demotion also sets
        priority critical, and the wl show readback reports it."""
        updates = []
        runner = self._make_runner(
            updates, status="completed", stage="in_review", priority="high",
        )
        rc = self._run_issue(
            runner,
            verdict_report="Ready to close: No\n\n## Summary\n2 unmet.",
            runner=runner,
        )
        assert rc == 0
        _assert_cas_lifecycle_write(
            updates, status="open", stage="plan_complete", producer_flag="yes",
            priority="critical",
        )
        show = runner(["wl", "show", "TEST-1", "--json"])
        item = json.loads(show.stdout)["workItem"]
        assert item["priority"] == "critical"

    def test_ready_no_child_demotion_escalates_without_producer_flag(self):
        """AC4: a child item demoted by its own independent failing audit is
        escalated to critical too; the producer flag stays top-level-only."""
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: No\n\n## Summary\nunmet.",
            status="completed", stage="in_review",
            parent_id="PARENT-1",
        )
        _assert_cas_lifecycle_write(
            updates, status="open", stage="plan_complete",
            priority="critical",
        )

    def test_ready_no_already_critical_is_idempotent(self):
        """AC3: an already-critical item stays critical in one demotion write
        (no duplicate or conflicting priority write)."""
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: No\n\n## Summary\nunmet.",
            status="completed", stage="in_review", priority="critical",
        )
        _assert_cas_lifecycle_write(
            updates, status="open", stage="plan_complete", producer_flag="yes",
            priority="critical",
        )
        priority_writes = [u for u in updates if "--priority" in u]
        assert len(priority_writes) == 1, updates

    def test_ready_no_from_lower_priorities_ends_critical(self):
        """AC3: demotion from any lower (or missing) priority ends critical."""
        for prior in ("high", "medium", "low", "", None):
            updates = []
            self._run_issue(
                updates,
                verdict_report="Ready to close: No\n\n## Summary\nunmet.",
                status="completed", stage="in_review", priority=prior,
            )
            _assert_cas_lifecycle_write(
                updates, status="open", stage="plan_complete",
                producer_flag="yes", priority="critical",
            )

    def test_ready_yes_does_not_touch_priority(self):
        """AC5: a passing advance never writes a priority escalation."""
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            status="completed", stage="in_review",
        )
        assert "--priority" not in self._last_update(updates)

    def test_infra_failure_restore_does_not_escalate_priority(self):
        """AC5: an infrastructure-failure restore leaves priority untouched."""
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes",
            status="completed", stage="in_review",
            fail_children_show=True,
        )
        assert "--priority" not in self._last_update(updates)

    def test_unparseable_verdict_does_not_escalate_priority(self):
        """AC5: a parse-failure restore leaves priority untouched."""
        updates = []
        self._run_issue(
            updates,
            verdict_report="## Summary\nNo verdict line present",
            status="completed", stage="in_review",
        )
        assert "--priority" not in self._last_update(updates)

    # ------------------------------------------------------------------
    # Failure / unparseable verdict
    # ------------------------------------------------------------------

    def test_failure_restores_safe_state_and_clears_assignee(self):
        """AC4: On failure the item is never left in_progress; assignee cleared."""
        updates = []
        # wl show --children fails → early exit with script_failure recorded
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes",
            status="open", stage="plan_complete",
            fail_children_show=True,
        )
        last = self._last_update(updates)
        assert "--status" in last and "open" in last
        assert "--stage" in last and "plan_complete" in last
        assert "--assignee" in last and "" in last

    def test_failure_on_in_progress_item_restores_pre_audit_state(self):
        """AC2: An infra failure while the pre-audit status was in_progress
        restores in_progress (assignee cleared) — never demotes to open.
        """
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes",
            status="in_progress", stage="in_progress",
            fail_children_show=True,
        )
        last = self._last_update(updates)
        assert "--status" in last and "in_progress" in last
        assert "--stage" in last and "in_progress" in last
        assert "--assignee" in last and "" in last

    def test_failure_on_in_review_item_keeps_in_review(self):
        """AC2: An infra failure on a completed/in_review item (e.g. a re-audit
        hitting a model timeout) keeps it at completed/in_review so the item is
        not kicked back to the actionable queue.
        """
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes",
            status="completed", stage="in_review",
            fail_children_show=True,
        )
        last = self._last_update(updates)
        assert "--status" in last and "completed" in last
        assert "--stage" in last and "in_review" in last
        assert "--assignee" in last and "" in last

    def test_failure_takes_precedence_over_parseable_yes_report(self):
        """AC7: An infra failure combined with an otherwise-parseable Yes report
        must NOT advance the item — the failure means the audit did not complete
        cleanly, so the verdict cannot be trusted. The item stays at its
        pre-audit state (here in_progress), never completed/in_review.
        """
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            status="in_progress", stage="in_progress",
            fail_children_show=True,
        )
        last = self._last_update(updates)
        assert "--status" in last and "in_progress" in last
        assert "--stage" in last and "in_progress" in last
        assert "--assignee" in last and "" in last
        # The item must NOT advance to completed — failure takes precedence.
        assert "completed" not in last

    def test_unparseable_verdict_falls_back_to_safe_state(self):
        """AC4: An unparseable verdict must not blindly set completed/open."""
        updates = []
        self._run_issue(
            updates,
            verdict_report="## Summary\nNo verdict line present",
            status="completed", stage="in_review",
        )
        last = self._last_update(updates)
        # Restored to the captured pre-audit state, assignee cleared
        assert "--status" in last and "completed" in last
        assert "--stage" in last and "in_review" in last
        assert "--assignee" in last and "" in last

    def test_failure_on_invalid_combo_blocked_in_review_coerces(self):
        """AC1: A failure on an item whose captured state is invalid
        (blocked/in_review) coerces to a valid combination (blocked/plan_complete)
        instead of failing all restore attempts.

        This is the regression case for SA-0MUIVCJLW000RUC1: when an item is
        imported or refiled with an incompatible status/stage combo, the
        restore path must still succeed by coercing the stage.
        """
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes",
            status="blocked", stage="in_review",
            fail_children_show=True,
        )
        last = self._last_update(updates)
        assert "--status" in last and "blocked" in last
        assert "--stage" in last and "plan_complete" in last
        assert "--assignee" in last and "" in last

    def test_failure_on_legacy_hybrid_in_progress_in_review_recovers_to_completed(self):
        """WL-0MV85WE7Q00044P9: an infra failure while the captured pre-audit
        state is the legacy audit-claim hybrid in-progress/in_review restores
        to completed/in_review (never in-progress/plan_complete)."""
        updates = []
        self._run_issue(
            updates,
            verdict_report="Ready to close: Yes",
            status="in-progress", stage="in_review",
            fail_children_show=True,
        )
        last = self._last_update(updates)
        assert "--status" in last and "completed" in last
        assert "--stage" in last and "in_review" in last
        assert "--assignee" in last and "" in last

    # ------------------------------------------------------------------
    # Freshness gate skip
    # ------------------------------------------------------------------

    def test_freshness_skip_performs_no_transitions(self):
        """AC5: A fresh audit skips with zero status/stage transitions."""
        updates = []
        mock_runner = self._make_runner(updates)
        with mock.patch.object(
            audit_runner, "_check_audit_freshness",
            return_value="Skipping: audit still fresh\n<existing report>",
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=False, runner=mock_runner,
            )
        assert rc == 0
        assert updates == []

    def test_freshness_skip_releases_a_pre_run_claim(self):
        """SA-0MXPAOAJQ0098CO5: the fresh-skip exit releases the claim.

        The freshness skip returns before the terminal lifecycle, so the
        release hangs off ``cmd_issue``'s gate-exit chokepoint: a pre-run
        claim (the dispatcher's ``Audit (D)``) is cleared with no status or
        stage transition.
        """
        updates = []
        mock_runner = self._make_runner(updates, assignee="Audit (D)")
        with mock.patch.object(
            audit_runner, "_check_audit_freshness",
            return_value="Skipping: audit still fresh\n<existing report>",
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=False, runner=mock_runner,
            )
        assert rc == 0
        assert len(updates) == 1, updates
        assert "--status" not in updates[0] and "--stage" not in updates[0]
        assert updates[0][updates[0].index("--assignee") + 1] == ""

    # ------------------------------------------------------------------
    # Pre-flight affirmation guard (SA-0MSL1Z1WU005O5IY)
    # ------------------------------------------------------------------

    def test_preflight_guard_aborts_on_in_progress_item(self):
        """AC2: an in_progress item without --force does not start an audit.

        The guard aborts BEFORE the status lifecycle: no ``wl update`` is
        issued, no report is produced, and the pre-audit state is preserved.
        """
        updates = []
        mock_runner = self._make_runner(
            updates, status="in_progress", stage="in_progress",
        )
        rc = audit_runner.cmd_issue(
            "TEST-1", persist=False, force=False, runner=mock_runner,
        )
        assert rc == 1
        assert updates == [], "guard must abort before any wl update"

    def test_preflight_guard_releases_a_pre_run_claim(self):
        """SA-0MXPAOAJQ0098CO5: the pre-flight refusal releases the claim.

        The guard aborts before the status lifecycle; the only write is the
        assignee release, so an item refused as ``already in_progress`` is
        not left on a scheduling hold.
        """
        updates = []
        mock_runner = self._make_runner(
            updates, status="in_progress", stage="in_progress",
            assignee="Audit (D)",
        )
        rc = audit_runner.cmd_issue(
            "TEST-1", persist=False, force=False, runner=mock_runner,
        )
        assert rc == 1
        assert len(updates) == 1, updates
        assert "--status" not in updates[0] and "--stage" not in updates[0]
        assert updates[0][updates[0].index("--assignee") + 1] == ""

    def test_preflight_guard_bypassed_with_force(self):
        """AC2: --force bypasses the guard and the audit proceeds normally."""
        updates = []
        rc = self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            status="in_progress", stage="in_progress",
        )
        assert rc == 0
        assert self._last_update(updates) == [
            "wl", "update", "TEST-1",
            "--status", "completed", "--stage", "in_review",
            "--assignee", "", "--needs-producer-review", "yes", "--json",
        ]

    def test_preflight_guard_allows_open_items(self):
        """AC2: an open item audits normally without --force."""
        updates = []
        mock_runner = self._make_runner(
            updates, status="open", stage="plan_complete",
        )
        with mock.patch.object(
            audit_runner, "_assemble_issue_report",
            return_value="Ready to close: Yes\n\n## Summary\nAll met.",
        ), mock.patch(
            "code_review.scripts.code_quality.run_code_quality",
            return_value={"success": True, "findings": [], "fixes_applied": 0},
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=False, runner=mock_runner,
            )
        assert rc == 0
        assert self._last_update(updates) == [
            "wl", "update", "TEST-1",
            "--status", "completed", "--stage", "in_review",
            "--assignee", "", "--needs-producer-review", "yes", "--json",
        ]

    # ------------------------------------------------------------------
    # Infra-failure fallback verdicts (SA-0MSG9SLGI002OF7V)
    #
    # A "Ready to close: No" verdict produced solely from infrastructure-
    # failure fallbacks (concurrency-limit timeout, provider error,
    # unparseable Pi output, Phase-2 deep-analysis timeout) must restore the
    # captured pre-audit status/stage (assignee cleared) — it must NEVER
    # demote a completed/in_review item to open/plan_complete. Only an
    # explicit model "No" with genuine parseable verdicts may demote.
    # ------------------------------------------------------------------

    def _run_issue_fallback(self, updates, pi_side_effect, *,
                            description="", children=None,
                            status="completed", stage="in_review",
                            audit_children=False):
        """Run cmd_issue through the REAL AC-screening fallback blocks.

        *pi_side_effect* is a callable(issue_id, context, prompt, **kwargs)
        returning the Pi result dict for each call. *description* must
        contain acceptance criteria so the parent AC screening executes and
        its fallback block is reachable. The terminal ``wl update`` is
        recorded in *updates* for assertion.

        *audit_children* opts into the full per-child flow (child Phase 2
        deep analysis); the parent-first default inherits passed children
        instead (SA-0MSKB6VJA005N43F).
        """
        mock_runner = self._make_runner(
            updates, status=status, stage=stage,
            description=description, children=children,
        )
        with (
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log",
                side_effect=pi_side_effect,
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [], "fixes_applied": 0},
            ),
        ):
            return audit_runner.cmd_issue(
                "TEST-1", persist=False, force=True, runner=mock_runner,
                audit_children=audit_children,
            )

    def _assert_restored_completed_in_review(self, updates):
        """Assert the terminal wl update restores completed/in_review with a
        cleared assignee and does NOT demote to open/plan_complete."""
        last = self._last_update(updates)
        assert "--status" in last and "completed" in last
        assert "--stage" in last and "in_review" in last
        assert "--assignee" in last and "" in last
        assert "open" not in last  # never demoted to the actionable queue

    @staticmethod
    def _met_array(num_acs):
        """A parseable all-met verdict array covering *num_acs* criteria."""
        return {
            "verdict": "met",
            "evidence": "file.py:1",
            "extracted_text": json.dumps([
                {"index": i, "verdict": "met", "evidence": "file.py:1"}
                for i in range(num_acs)
            ]),
            "elapsed_seconds": 0.1,
        }

    def test_concurrency_fallback_restores_completed_in_review(self):
        """AC1: concurrency-limit fallback restores, never demotes.

        A parent AC-screening Pi result carrying ``_concurrency_timeout``
        falls back to diagnostic ``partial`` verdicts. The assembled report
        ends "Ready to close: No" but the item must be restored to its
        pre-audit completed/in_review state (assignee cleared), not demoted.
        """
        updates = []

        def _pi(issue_id, context, prompt, **kwargs):
            return {
                "verdict": "unmet",
                "evidence": (
                    "Audit concurrency limit reached: semaphore 'audit' busy: "
                    "no slot free within 300.0s (max_workers=5)"
                ),
                "raw_stdout": "", "raw_stderr": "", "extracted_text": "",
                "_concurrency_timeout": True,
                "elapsed_seconds": 0.1,
            }

        self._run_issue_fallback(
            updates, _pi,
            description="## Acceptance Criteria\n1. AC one\n2. AC two",
        )
        self._assert_restored_completed_in_review(updates)

    def test_provider_error_fallback_restores_completed_in_review(self):
        """AC2: provider-error fallback restores, never demotes.

        A parent AC-screening Pi result carrying ``_provider_error`` degrades
        the verdicts to ``partial`` with provider diagnostics; Phase 2
        output is unparseable (no error markers) so no script_failure is
        recorded — the fallback "No" must still restore, not demote.
        """
        updates = []

        def _pi(issue_id, context, prompt, **kwargs):
            if context == "parent":
                return {
                    "verdict": "unmet",
                    "evidence": "Pi provider error: finish_reason: error",
                    "raw_stdout": "", "raw_stderr": "",
                    "extracted_text": "",
                    "_provider_error": True,
                    "_provider_error_message": "finish_reason: error",
                    "elapsed_seconds": 0.1,
                }
            # Phase 2: unparseable output (no error markers) so no
            # script_failure is recorded — the fallback "No" is the only
            # signal driving the lifecycle decision.
            return {"verdict": "unmet", "evidence": "", "extracted_text": "not json"}

        self._run_issue_fallback(
            updates, _pi,
            description="## Acceptance Criteria\n1. AC one\n2. AC two",
        )
        self._assert_restored_completed_in_review(updates)

    def test_unparseable_output_fallback_restores_completed_in_review(self):
        """AC3: unparseable-output fallback restores, never demotes.

        A parent AC-screening Pi result with non-JSON text and no error
        markers falls back to ``partial`` verdicts; the fallback "No" must
        restore the pre-audit completed/in_review state.
        """
        updates = []

        def _pi(issue_id, context, prompt, **kwargs):
            return {
                "verdict": "unmet", "evidence": "",
                "extracted_text": "the model output is not json",
            }

        self._run_issue_fallback(
            updates, _pi,
            description="## Acceptance Criteria\n1. AC one\n2. AC two",
        )
        self._assert_restored_completed_in_review(updates)

    def test_phase2_child_timeout_restores_completed_in_review(self):
        """AC4: Phase-2 child deep-analysis timeout restores, never demotes.

        The child's Phase 2 deep-analysis call times out (``_timeout``
        marker): the child ACs degrade to ``partial`` WITHOUT recording a
        script_failure (the child timeout path has no failure callback), so
        the report ends "Ready to close: No" with script_failure=None — the
        item must be restored, not demoted.
        """
        updates = []
        child = {
            "id": "CHILD-1", "title": "Child", "status": "open",
            "stage": "in_review",
            "description": "## Acceptance Criteria\n1. Child AC one",
        }

        def _pi(issue_id, context, prompt, **kwargs):
            if context.startswith("phase2_child"):
                return {
                    "verdict": "unmet",
                    "evidence": (
                        "Pi model call timed out after 600s. Manual audit required."
                    ),
                    "raw_stdout": "", "raw_stderr": "", "extracted_text": "",
                    "_timeout": True,
                    "elapsed_seconds": 0.1,
                }
            return self._met_array(2)

        self._run_issue_fallback(
            updates, _pi,
            description="## Acceptance Criteria\n1. AC one\n2. AC two",
            children=[child],
            audit_children=True,  # child Phase 2 deep analysis is opt-in (SA-0MSKB6VJA005N43F)
        )
        self._assert_restored_completed_in_review(updates)


class _CompatWlRunner:
    """Stateful ``wl`` runner modelling the worklog's status/stage validation.

    Real ``wl update`` rejects ``in-progress`` paired with a stage outside the
    audit-runner transitional whitelist (idea, intake_complete, plan_complete,
    in_review). A completed item sits at ``completed``/``done``, so a bare
    ``--status in_progress`` claim fails with an incompatible-combination
    error — exactly the failure this regression pins (SA-0MUWKGW9W004QXQZ).
    """

    _IN_PROGRESS_STAGES = frozenset(
        {"idea", "intake_complete", "plan_complete", "in_review"}
    )

    def __init__(self, status="completed", stage="done", fail_children=False):
        self.status = status
        self.stage = stage
        self.fail_children = fail_children
        self.commands = []
        self.updates = []

    def __call__(self, cmd):
        cmd = list(cmd)
        self.commands.append(cmd)
        cmd_str = " ".join(cmd)

        if "update" in cmd:
            self.updates.append(cmd)
            new_status = self.status
            new_stage = self.stage
            if "--status" in cmd:
                new_status = cmd[cmd.index("--status") + 1]
            if "--stage" in cmd:
                new_stage = cmd[cmd.index("--stage") + 1]
            if (
                new_status in ("in_progress", "in-progress")
                and new_stage not in self._IN_PROGRESS_STAGES
            ):
                return SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr=(
                        "Invalid status/stage combination: status "
                        f'"{new_status}" is not compatible with stage '
                        f'"{new_stage}".'
                    ),
                )
            self.status, self.stage = new_status, new_stage
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr=""
            )

        if "--children" in cmd_str:
            if self.fail_children:
                return SimpleNamespace(returncode=1, stdout="", stderr="boom")
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "success": True,
                    "workItem": {
                        "id": "TEST-1", "description": "",
                        "status": self.status, "stage": self.stage,
                    },
                    "children": [],
                }),
                stderr="",
            )

        if "show" in cmd_str and "--json" in cmd_str:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "success": True,
                    "workItem": {
                        "id": "TEST-1", "status": self.status,
                        "stage": self.stage,
                    },
                }),
                stderr="",
            )

        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"success": True}), stderr=""
        )


class TestDoneItemReaudit:
    """Re-auditing a terminal completed/done item (SA-0MUWKGW9W004QXQZ).

    Before the fix, ``cmd_issue`` unconditionally claimed the item with
    ``wl update <id> --status in_progress``. For a ``completed``/``done``
    item the worklog rejects ``in-progress``/``done`` as an incompatible
    status/stage pair, so a terminal item could never be re-audited unless
    it was reopened. A done item is already terminal — there is nothing to
    claim — so the runner must run the audit and let the verdict-driven
    terminal lifecycle keep/restore ``done``.
    """

    def _run_issue(self, runner, verdict_report):
        with (
            mock.patch.object(
                audit_runner, "_assemble_issue_report",
                return_value=verdict_report,
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [], "fixes_applied": 0},
            ),
        ):
            return audit_runner.cmd_issue(
                "TEST-1", persist=False, force=True, runner=runner,
            )

    def test_done_item_audit_does_not_issue_invalid_claim(self):
        """A completed/done item is never claimed in-progress (invalid combo)."""
        runner = _CompatWlRunner(status="completed", stage="done")
        rc = self._run_issue(
            runner, "Ready to close: Yes\n\n## Summary\nAll met.",
        )
        assert rc == 0, "re-auditing a done item must not fail at the claim"
        invalid_claims = [
            cmd for cmd in runner.updates
            if "--status" in cmd
            and cmd[cmd.index("--status") + 1] in ("in_progress", "in-progress")
        ]
        assert invalid_claims == [], (
            "a done item must not be claimed in-progress; "
            f"got {invalid_claims}"
        )

    def test_done_item_yes_verdict_keeps_done_stage(self):
        """Ready to close: Yes on a done item keeps completed/done."""
        runner = _CompatWlRunner(status="completed", stage="done")
        rc = self._run_issue(
            runner, "Ready to close: Yes\n\n## Summary\nAll met.",
        )
        assert rc == 0
        assert (runner.status, runner.stage) == ("completed", "done")

    def test_done_item_no_verdict_demotes_to_plan_complete(self):
        """An explicit Ready to close: No demotes a done item for rework."""
        runner = _CompatWlRunner(status="completed", stage="done")
        rc = self._run_issue(
            runner, "Ready to close: No\n\n## Summary\n2 unmet.",
        )
        assert rc == 0
        assert (runner.status, runner.stage) == ("open", "plan_complete")
        assert runner.updates, "expected a demotion write"
        demotion = runner.updates[-1]
        assert demotion[demotion.index("--priority") + 1] == "critical"

    def test_done_item_failure_restores_done(self):
        """An infra failure restores the pre-audit completed/done state."""
        runner = _CompatWlRunner(
            status="completed", stage="done", fail_children=True,
        )
        self._run_issue(
            runner, "Ready to close: Yes\n\n## Summary\nAll met.",
        )
        assert (runner.status, runner.stage) == ("completed", "done")


class TestLifecycleVerification:
    """Post-update lifecycle readback verification (WL-0MSVVFBJ2003RRYK).

    The terminal ``wl update`` may exit 0 while the item's status/stage
    silently stays unchanged (a swallowed update) — the audit runner must
    verify the transition through an independent ``wl show`` readback,
    retry transient failures AND verification mismatches, then fail loudly
    with a non-zero exit instead of reporting a silent success:

      - Ready to close: Yes → item MUST end verified completed/in_review
      - Ready to close: No  → item MUST end verified open/plan_complete
      - Infra failure       → item MUST end verified at pre-audit state
      - A swallowed update  → non-zero exit + clear diagnostic + best-effort
        restore of the pre-audit state (WL-0MSWFRM800073Y81)
    """

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _make_swallow_runner(self, updates, status="open", stage="idea",
                             parent_id=None, description="",
                             fail_children_show=False):
        """Build a runner whose ``wl update`` ALWAYS reports success but never
        applies — the silently-swallowed update this work item targets.

        ``wl show`` keeps returning the fixed pre-audit state, so the
        post-update readback verification can never confirm the transition.
        """
        mock_runner = mock.MagicMock()

        def _side_effect(cmd):
            cmd_str = " ".join(cmd)
            if "update" in cmd_str:
                updates.append(list(cmd))
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}), stderr="",
                )
            if "show" in cmd_str and "--children" not in cmd_str and "--json" in cmd_str:
                wi = {"id": "TEST-1", "status": status, "stage": stage}
                if parent_id is not None:
                    wi["parentId"] = parent_id
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({"success": True, "workItem": wi}),
                    stderr="",
                )
            if "--children" in cmd_str:
                if fail_children_show:
                    return SimpleNamespace(returncode=1, stdout="", stderr="boom")
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": "TEST-1", "description": description,
                            "status": status, "stage": stage,
                        },
                        "children": [],
                    }),
                    stderr="",
                )
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )

        mock_runner.side_effect = _side_effect
        return mock_runner

    def _run_issue(self, updates, verdict_report, runner=None, **runner_kwargs):
        """Run cmd_issue with a controlled report verdict and a swallow runner."""
        mock_runner = runner or self._make_swallow_runner(updates, **runner_kwargs)
        with (
            mock.patch.object(
                audit_runner, "_assemble_issue_report",
                return_value=verdict_report,
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [], "fixes_applied": 0},
            ),
        ):
            return audit_runner.cmd_issue(
                "TEST-1", persist=False, force=True, runner=mock_runner,
            )

    @staticmethod
    def _update_statuses(updates):
        """Return the (status, stage) tuples of every recorded wl update."""
        out = []
        for cmd in updates:
            status = stage = None
            for i, tok in enumerate(cmd):
                if tok == "--status" and i + 1 < len(cmd):
                    status = cmd[i + 1]
                elif tok == "--stage" and i + 1 < len(cmd):
                    stage = cmd[i + 1]
            out.append((status, stage))
        return out

    # ------------------------------------------------------------------
    # Swallowed update detection (AC1/AC3: never a silent success)
    # ------------------------------------------------------------------

    def test_swallowed_yes_update_fails_nonzero_with_diagnostic(self, capsys):
        """AC1: a 'Yes' verdict whose wl update is swallowed (exit 0, state
        unchanged) exits non-zero with a clear diagnostic — never rc 0."""
        updates = []
        rc = self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            status="open", stage="idea",
        )
        assert rc != 0, "a swallowed lifecycle update must fail the run"
        err = capsys.readouterr().err
        assert "Failed to apply terminal status transition" in err
        assert "TEST-1" in err
        # The terminal update was retried up to _STATUS_RESTORE_MAX_ATTEMPTS
        # times (the restore to pre-audit open/idea is a separate update).
        terminal_updates = [
            (s, t) for s, t in self._update_statuses(updates)
            if s == "completed"
        ]
        assert len(terminal_updates) == 3, (
            "expected the terminal update to be retried 3 times, got "
            f"{len(terminal_updates)}"
        )
        assert all(s == "completed" and t == "in_review"
                   for s, t in terminal_updates)

    def test_swallowed_yes_update_restores_pre_audit_state(self, capsys):
        """AC2 (WL-0MSWFRM800073Y81): after retries are exhausted the runner
        restores the captured pre-audit state and logs the restore."""
        updates = []
        rc = self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            status="open", stage="idea",
        )
        assert rc != 0
        # The final wl update must restore open/idea and clear the assignee.
        last = updates[-1]
        assert "--status" in last and last[last.index("--status") + 1] == "open"
        assert "--stage" in last and last[last.index("--stage") + 1] == "idea"
        assert "--assignee" in last and last[last.index("--assignee") + 1] == ""
        err = capsys.readouterr().err
        assert "Restored TEST-1 to pre-audit state" in err

    def test_swallowed_no_update_fails_nonzero(self, capsys):
        """AC2: a 'No' verdict whose demote update is swallowed fails loudly."""
        updates = []
        rc = self._run_issue(
            updates,
            verdict_report="Ready to close: No\n\n## Summary\n2 unmet.",
            status="completed", stage="in_review",
        )
        assert rc != 0, "a swallowed demote must fail the run"
        err = capsys.readouterr().err
        assert "Failed to apply terminal status transition" in err
        terminal_updates = [
            (s, t) for s, t in self._update_statuses(updates)
            if s == "open"
        ]
        assert len(terminal_updates) == 3
        assert all(s == "open" and t == "plan_complete"
                   for s, t in terminal_updates)

    def test_swallowed_restore_update_fails_nonzero(self, capsys):
        """AC2: an infra-failure restore whose update is swallowed fails loudly.

        The claim (``--status in_progress``) applies but the terminal restore
        is swallowed, so the item is left in_progress — the readback cannot
        confirm the pre-audit state and the run must surface the failure.
        """
        updates = []
        state = {"status": "open", "stage": "plan_complete"}

        def _side_effect(cmd):
            cmd_str = " ".join(cmd)
            if "update" in cmd_str and "--status" in cmd_str:
                updates.append(list(cmd))
                # The in_progress claim applies; every later update is
                # silently swallowed.
                if "in_progress" in cmd_str:
                    state["status"] = "in_progress"
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}), stderr="",
                )
            if "show" in cmd_str and "--children" not in cmd_str and "--json" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {"id": "TEST-1", "status": state["status"],
                                     "stage": state["stage"]},
                    }),
                    stderr="",
                )
            if "--children" in cmd_str:
                return SimpleNamespace(returncode=1, stdout="", stderr="boom")
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )

        mock_runner = mock.MagicMock()
        mock_runner.side_effect = _side_effect
        rc = self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            runner=mock_runner,
        )
        assert rc != 0
        err = capsys.readouterr().err
        assert "Failed to apply terminal status transition" in err

    # ------------------------------------------------------------------
    # Verification passes when the update applies (stateful wl)
    # ------------------------------------------------------------------

    def test_yes_verification_passes_when_update_applies(self):
        """AC1: a real (stateful) worklog reflects the terminal update, so the
        readback verification passes and the run exits 0."""
        updates = []
        mock_runner = mock.MagicMock()
        state = {"status": "open", "stage": "idea"}

        def _side_effect(cmd):
            cmd_str = " ".join(cmd)
            if "update" in cmd_str:
                updates.append(list(cmd))
                for i, tok in enumerate(cmd):
                    if tok == "--status" and i + 1 < len(cmd):
                        state["status"] = cmd[i + 1]
                    elif tok == "--stage" and i + 1 < len(cmd):
                        state["stage"] = cmd[i + 1]
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}), stderr="",
                )
            if "show" in cmd_str and "--children" not in cmd_str and "--json" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {"id": "TEST-1", "status": state["status"],
                                     "stage": state["stage"]},
                    }),
                    stderr="",
                )
            if "--children" in cmd_str:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {"id": "TEST-1", "description": "",
                                     "status": "open", "stage": "idea"},
                        "children": [],
                    }),
                    stderr="",
                )
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )

        mock_runner.side_effect = _side_effect
        rc = self._run_issue(
            updates,
            verdict_report="Ready to close: Yes\n\n## Summary\nAll met.",
            runner=mock_runner,
        )
        assert rc == 0, "an applied+verified transition must exit 0"
        # Exactly one terminal update (no retries) after the claim.
        terminal_updates = [
            (s, t) for s, t in self._update_statuses(updates)
            if s == "completed"
        ]
        assert terminal_updates == [("completed", "in_review")]


class _LifecycleStateRunner:
    """Minimal stateful ``wl`` runner for direct lifecycle calls.

    Applies ``wl update`` mutations to a modelled status/stage so the
    post-update readback verification (WL-0MSVVFBJ2003RRYK) passes, and
    records every command for assertions.
    """

    def __init__(self, initial=("in_progress", "in_progress")):
        self.status, self.stage = initial
        self.commands = []
        self.updates = []

    def __call__(self, cmd):
        cmd = list(cmd)
        self.commands.append(cmd)
        if "update" in cmd:
            self.updates.append(cmd)
            if "--status" in cmd:
                self.status = cmd[cmd.index("--status") + 1]
            if "--stage" in cmd:
                self.stage = cmd[cmd.index("--stage") + 1]
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}), stderr="",
            )
        if "show" in cmd and "--children" not in cmd:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "success": True,
                    "workItem": {
                        "id": "TEST-1", "status": self.status,
                        "stage": self.stage,
                    },
                }),
                stderr="",
            )
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"success": True}), stderr="",
        )


class TestCascadeOnPassingParentAudit:
    """AC1/AC3/AC5: the descendant cascade fires only on a verified passing
    parent audit and is suppressed under dry-run.

    These tests drive :func:`_apply_terminal_lifecycle` directly with a
    constructed context, patching the cascade helper so the verdict/authorisation
    gating is asserted in isolation from the cascade's own behaviour (covered
    by ``test_audit_runner_children.py``).
    """

    def _ctx(self, runner, *, verdict="yes", persist=True, completed=True,
             script_failure=None):
        ctx = audit_runner._AuditContext(
            issue_id="TEST-1", persist=persist, timeout=None,
            parent_timeout=None, pi_bin="pi", model=None,
            model_source="default", runner=runner, json_mode=False,
            debug_log=None, force=True, worklog_dir=None, batch_phase2=False,
            green_run=None, audit_children=False, max_child_audits=None,
            run_tests=False,
        )
        ctx.audit_verdict = verdict
        ctx.audit_completed = completed
        ctx.script_failure = script_failure
        ctx.original_status = "in_progress"
        ctx.original_stage = "in_progress"
        ctx.wi = {"id": "TEST-1", "parentId": None}
        return ctx

    def _apply(self, ctx):
        with mock.patch.object(
            audit_runner, "_cascade_descendants_terminal", return_value=0,
        ) as cascade:
            rc = audit_runner._apply_terminal_lifecycle(ctx)
        return rc, cascade

    def test_passing_parent_audit_triggers_cascade(self):
        runner = _LifecycleStateRunner()
        rc, cascade = self._apply(self._ctx(runner))
        assert rc == 0
        cascade.assert_called_once()
        args, kwargs = cascade.call_args
        assert args[0] == "TEST-1"
        assert isinstance(args[1], str) and args[1]
        assert kwargs["persist"] is True
        assert kwargs["runner"] is runner

    def test_dry_run_suppresses_cascade(self):
        runner = _LifecycleStateRunner()
        rc, cascade = self._apply(self._ctx(runner, persist=False))
        assert rc == 0
        cascade.assert_not_called()

    def test_failing_parent_audit_does_not_cascade(self):
        runner = _LifecycleStateRunner(("completed", "in_review"))
        _rc, cascade = self._apply(self._ctx(runner, verdict="no"))
        cascade.assert_not_called()
        # Existing demotion behaviour is unchanged.
        assert any(
            "--status" in cmd and cmd[cmd.index("--status") + 1] == "open"
            and "--stage" in cmd and cmd[cmd.index("--stage") + 1] == "plan_complete"
            for cmd in runner.updates
        )

    def test_incomplete_run_does_not_cascade(self):
        runner = _LifecycleStateRunner()
        _rc, cascade = self._apply(
            self._ctx(runner, verdict="yes", completed=False)
        )
        cascade.assert_not_called()

    def test_script_failure_restore_does_not_cascade(self):
        runner = _LifecycleStateRunner(("completed", "in_review"))
        _rc, cascade = self._apply(
            self._ctx(
                runner, verdict="yes",
                script_failure={"script": "x", "error": "boom"},
            )
        )
        cascade.assert_not_called()

    def test_cascade_failure_never_aborts_audit(self):
        runner = _LifecycleStateRunner()
        with mock.patch.object(
            audit_runner, "_cascade_descendants_terminal",
            side_effect=RuntimeError("cascade exploded"),
        ):
            rc = audit_runner._apply_terminal_lifecycle(self._ctx(runner))
        assert rc == 0


class TestProducerReviewFlagWrite:
    """The terminal lifecycle writes the flag from the resolved decision.

    SA-0MWJ8WGQD0073MG1 AC1/AC2/AC3: ``--needs-producer-review yes`` is
    written only for a ``required`` decision. A ``preserved`` or ``untouched``
    decision passes no flag argument at all — suppression means no write, and
    the runner never clears the flag.

    The decision predicate itself is covered by
    ``test_audit_runner_producer_review.py`` (child SA-0MWJCDH5K002M5H5).
    These tests drive the *write site* end-to-end through the same production
    path: :func:`_apply_terminal_lifecycle` resolves the decision via
    ``_resolve_producer_review_decision`` and must write — or not write — the
    flag accordingly. The three contexts below resolve to each action with
    production logic, so the write can never disagree with the decision.
    """

    _UNCHANGED_FINGERPRINT = "fp-unchanged-content"

    def _ctx(self, runner, *, verdict="yes", prior_audit=None,
             ship_triggered=False):
        ctx = audit_runner._AuditContext(
            issue_id="TEST-1", persist=True, timeout=None,
            parent_timeout=None, pi_bin="pi", model=None,
            model_source="default", runner=runner, json_mode=False,
            debug_log=None, force=True, worklog_dir=None, batch_phase2=False,
            green_run=None, audit_children=False, max_child_audits=None,
            run_tests=False,
        )
        ctx.audit_verdict = verdict
        ctx.audit_completed = True
        ctx.original_status = "in_progress"
        ctx.original_stage = "in_progress"
        ctx.wi = {"id": "TEST-1", "parentId": None}
        ctx.prior_audit = prior_audit
        ctx.ship_triggered = ship_triggered
        return ctx

    def _apply(self, ctx):
        with mock.patch.object(
            audit_runner, "_cascade_descendants_terminal", return_value=0,
        ):
            rc = audit_runner._apply_terminal_lifecycle(ctx)
        assert rc == 0
        assert ctx.runner.updates, "expected a terminal lifecycle write"
        cmd = ctx.runner.updates[-1]
        # Strip the worklog-dir prefix StatusLifecycle injects in a worktree.
        if cmd[:1] == ["wl"] and len(cmd) >= 3 and cmd[1] == "--worklog-dir":
            cmd = ["wl"] + cmd[3:]
        return cmd

    def test_required_writes_the_flag(self):
        """``required`` (never-reviewed passing audit) writes the flag."""
        runner = _LifecycleStateRunner()
        cmd = self._apply(self._ctx(runner))
        assert "--needs-producer-review" in cmd
        assert cmd[cmd.index("--needs-producer-review") + 1] == "yes"

    def test_preserved_writes_no_flag(self):
        """``preserved`` (reviewed unchanged pass) passes no flag argument.

        Suppression is a no-write, never ``--needs-producer-review no``.
        """
        prior = {
            "readyToClose": True,
            "fingerprint": self._UNCHANGED_FINGERPRINT,
            "currentFingerprint": self._UNCHANGED_FINGERPRINT,
            "evidence_fingerprint": "ev-unchanged-work",
            "currentEvidenceFingerprint": "ev-unchanged-work",
        }
        runner = _LifecycleStateRunner()
        cmd = self._apply(self._ctx(runner, prior_audit=prior))
        assert "--needs-producer-review" not in cmd

    def test_untouched_writes_no_flag(self):
        """``untouched`` (ship-triggered verification pass) writes no flag.

        Suppression is a no-write, never ``--needs-producer-review no``.
        """
        runner = _LifecycleStateRunner()
        cmd = self._apply(self._ctx(runner, ship_triggered=True))
        assert "--needs-producer-review" not in cmd


# ---------------------------------------------------------------------------
# Gate early-exit claim release (SA-0MXPAOAJQ0098CO5)
# ---------------------------------------------------------------------------


class _GateExitRunner:
    """Minimal stateful ``wl`` runner for the gate-exit release tests.

    Models only what the ``_phase_gate`` early-exit release touches:
    ``wl show <id> --json`` readbacks and ``wl update --assignee`` writes.
    """

    def __init__(self, item: dict):
        self.item = dict(item)
        self.commands: list[list[str]] = []
        self.fail_update = False

    @property
    def updates(self) -> list[list[str]]:
        return [command for command in self.commands if "update" in command]

    def __call__(self, cmd):
        command = [str(token) for token in cmd]
        self.commands.append(command)
        if "show" in command:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"success": True, "workItem": dict(self.item)}
                ),
                stderr="",
            )
        if "update" in command:
            if self.fail_update:
                return SimpleNamespace(
                    returncode=1, stdout="", stderr="simulated wl failure"
                )
            for flag, key in (
                ("--assignee", "assignee"),
                ("--status", "status"),
                ("--stage", "stage"),
            ):
                if flag in command:
                    self.item[key] = command[command.index(flag) + 1]
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"success": True, "workItem": dict(self.item)}
                ),
                stderr="",
            )
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"success": True}), stderr=""
        )


def _gate_item(**overrides) -> dict:
    item = {
        "id": "TEST-1",
        "status": "in-progress",
        "stage": "plan_complete",
        "assignee": "Audit (D)",
        "needsProducerReview": False,
    }
    item.update(overrides)
    return item


def _run_cmd_issue_with_gate_exit(runner: _GateExitRunner, gate_rc: int) -> int:
    """Drive ``cmd_issue`` to its ``_phase_gate`` early-return exit.

    The gate itself is stubbed to return *gate_rc* — every real early-exit
    path (fresh-skip ``0``; validation / pre-flight refusals ``1``) returns
    through the same ``cmd_issue`` chokepoint, which is what the release
    under test hangs off.
    """
    with (
        mock.patch.object(audit_runner, "_phase_gate", return_value=gate_rc),
        mock.patch.object(
            audit_runner._AuditProgressPublisher, "from_env", return_value=None
        ),
    ):
        return audit_runner.cmd_issue("TEST-1", runner=runner, json_mode=True)


class TestGateEarlyExitClaimRelease:
    """Every ``_phase_gate`` early exit releases the item's claim.

    SA-0MXPAOAJQ0098CO5 (AC1/AC2/AC3): the gate's early-return paths return
    before ``cmd_issue``'s guarded region, so the terminal lifecycle never
    runs for them. A claim taken before the run (the dispatcher's
    ``Audit (D)``) must not survive the exit as a scheduling hold, and the
    release must reuse the shared ``should_release_assignee`` predicate.
    """

    def test_fresh_skip_exit_releases_dispatcher_claim(self):
        """The fresh-skip exit (``return 0``) clears a pre-run claim."""
        runner = _GateExitRunner(_gate_item())

        rc = _run_cmd_issue_with_gate_exit(runner, gate_rc=0)

        assert rc == 0
        assert runner.item["assignee"] == ""
        assert runner.updates, "the fresh-skip exit never released the claim"

    def test_refusal_exit_releases_claim_and_keeps_exit_code(self):
        """A validation refusal (``return 1``) also releases; rc stands."""
        runner = _GateExitRunner(_gate_item())

        rc = _run_cmd_issue_with_gate_exit(runner, gate_rc=1)

        assert rc == 1
        assert runner.item["assignee"] == ""

    def test_release_never_clears_the_producer_review_flag(self):
        """``needsProducerReview`` is the only persistent hold (AC1)."""
        runner = _GateExitRunner(
            _gate_item(needsProducerReview=True)
        )

        rc = _run_cmd_issue_with_gate_exit(runner, gate_rc=0)

        assert rc == 0
        assert runner.item["assignee"] == ""
        assert runner.item["needsProducerReview"] is True
        assert not any(
            "--needs-producer-review" in command
            for command in runner.updates
        ), "the release must never write the producer-review flag"

    def test_empty_claim_issues_no_update(self):
        """An already-unclaimed item is not re-written (no-op release)."""
        runner = _GateExitRunner(_gate_item(assignee=""))

        rc = _run_cmd_issue_with_gate_exit(runner, gate_rc=0)

        assert rc == 0
        assert runner.updates == [], (
            "a no-claim item must not receive an assignee write"
        )

    def test_release_failure_forces_nonzero_exit(self):
        """A failed release is never a silent success (fresh-skip → rc 1)."""
        runner = _GateExitRunner(_gate_item())
        runner.fail_update = True

        rc = _run_cmd_issue_with_gate_exit(runner, gate_rc=0)

        assert rc == 1, "a failed claim release must surface a non-zero exit"

    def test_release_reuses_the_shared_claim_predicate(self):
        """The release consults ``should_release_assignee`` (AC3)."""
        runner = _GateExitRunner(_gate_item(assignee="Map"))
        real_predicate = audit_runner.should_release_assignee
        consulted: list[dict] = []

        def spy(item):
            consulted.append(dict(item))
            return real_predicate(item)

        with mock.patch.object(audit_runner, "should_release_assignee", spy):
            rc = _run_cmd_issue_with_gate_exit(runner, gate_rc=0)

        assert rc == 0
        assert consulted, (
            "the gate-exit release must reuse the shared "
            "should_release_assignee predicate, not re-derive claim semantics"
        )
        assert runner.item["assignee"] == ""
