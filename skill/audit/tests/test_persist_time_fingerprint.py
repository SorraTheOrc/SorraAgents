"""Persist-time fingerprint recomputation and single-row-read prefetch
(SA-0MX1UQUII001SXTX).

The audit runner captures the content fingerprint once at Phase 1 start
(``_phase_fetch_and_cq``) and embeds it in the report at the persist paths.
Schema 3 hashes each criterion's ``status``, so an AC-row status write
between that capture and the persist — the audit's own AC-status
reconciliation (SA-0MWY747SX001YBR6) or any concurrent tooling — would
leave the freshly persisted digest stale forever: the freshness gate
re-reads the table, never matches, and the pipeline re-runs the same item
(the self-invalidation loop). This module pins the fix:

* **AC1** — the fingerprint is recomputed from a FRESH row read immediately
  before it is persisted (item-level report, dry-run freshness refresh), so
  an audit that reconciles criterion statuses still reads FRESH right after.
* **AC2** — one prefetched row list per audit serves every fingerprint call
  site via ``acceptance_criteria=``; the audit performs one ``wl ac show``
  per row requirement (verdicts at Phase 1, persist-time recompute) instead
  of one per call site — asserted by a call count on the fake runner.
* **AC3** — an unreadable row set fails open: the fingerprint is ``None``
  and the report carries no fingerprint line (never a mismatched digest).
* **AC4** — the schema-2 path performs no AC-row read at all.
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
from audit.tests.wl_helpers import (
    ac_show_response,
    stateful_wl_side_effect,
)

_WORKLOG_DIR = "/tmp/wl-persist-fingerprint-nonexistent"


@pytest.fixture(autouse=True)
def _free_audit_slot():
    """Neutralize the host-wide audit semaphore for deterministic tests."""
    with mock.patch.object(
        audit_runner, "_acquire_audit_slot",
        return_value=contextlib.nullcontext(),
    ):
        yield


_ITEM = {
    "id": "TEST-1",
    "title": "Persist-time fingerprint ordering",
    "description": "## Acceptance Criteria\n- AC1: the digest stays fresh",
}

#: Table rows BEFORE the audit's AC-status reconciliation writes.
_PRE_ROWS = [
    {"id": "SA-A1", "position": 0, "text": "AC1: the digest stays fresh",
     "status": "unmet"},
]

#: Table rows AFTER the reconciliation writes (status flipped to met).
_POST_ROWS = [
    {"id": "SA-A1", "position": 0, "text": "AC1: the digest stays fresh",
     "status": "met"},
]


def _ac_digest(rows, item=None, schema=None):
    """The digest over *rows* (mirrors the gate's re-derivation formula)."""
    wi = dict(_ITEM)
    if item:
        wi.update(item)
    return audit_runner._compute_content_fingerprint(
        None, "TEST-1", work_item=wi, schema=schema,
        acceptance_criteria=rows,
    )


class BasePersistFingerprintFlow:
    """Shared fake-runner plumbing for the childless persist-time flows."""

    PARENT_HEAD = "a" * 40

    def _upper_wl(self, stdout):
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    def _wl_payload(self, payload):
        return json.dumps(payload)

    def _item_payload(self):
        wi = dict(_ITEM, status="in_progress", stage="intake_complete")
        return {"success": True, "workItem": wi, "children": []}

    # -- run-phase runner ---------------------------------------------------

    def _make_run_runner(self, ac_calls, *, fail_attempt=None,
                         persisted=None):
        """Stateful fake ``wl`` runner for a childless ``cmd_issue`` run.

        The acceptance-criteria table MUTATES between the Phase 1 capture
        and the persist (mirroring the reconciler's writes, SA-0MWY747SX001YBR6):
        the FIRST ``wl ac show`` read serves the pre-write rows and every
        later read serves the post-write rows. *fail_attempt* (the 0-based
        read index) raises instead of serving rows — an unreadable table.

        *persisted* (optional) is the mutable ``[(issue_id, report)]`` list
        the caller's ``persist_audit`` fake fills; the runner then serves
        the just-persisted report to the post-persist readback verification
        (``wl audit-show`` after the first call).
        """
        audit_shows = 0

        def _side_effect(cmd):
            nonlocal audit_shows
            tokens = [str(t) for t in cmd]
            cmd_str = " ".join(tokens)
            if "audit-show" in cmd_str:
                audit_shows += 1
                if audit_shows > 1 and persisted:
                    # Post-persist readback verification: serve the report
                    # the fake ``persist_audit`` just stored.
                    return self._upper_wl(self._wl_payload({
                        "success": True,
                        "workItemId": "TEST-1",
                        "audit": {
                            "rawOutput": persisted[-1][1],
                            "auditedAt": "2026-10-29T00:10:00.000Z",
                        },
                    }))
                # No prior audit: the item-level freshness gate cannot
                # short-circuit and the pipeline runs.
                return self._upper_wl(
                    self._wl_payload({"success": True, "audit": None})
                )
            if "ac" in tokens and "show" in tokens:
                attempt = len(ac_calls)
                ac_calls.append(list(tokens))
                if fail_attempt == attempt:
                    raise RuntimeError("wl ac show unavailable")
                rows = _PRE_ROWS if attempt == 0 else _POST_ROWS
                return ac_show_response(rows, work_item_id="TEST-1")
            if "show" in cmd_str and "--children" in cmd_str:
                return self._upper_wl(self._wl_payload(self._item_payload()))
            if "show" in cmd_str:
                return self._upper_wl(
                    self._wl_payload({"success": True, "workItem": _ITEM})
                )
            if "update" in cmd_str:
                return SimpleNamespace(
                    returncode=0, stdout=json.dumps({"success": True}),
                    stderr="",
                )
            if cmd_str.startswith(("git status", "git diff")):
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(
                returncode=0, stdout=json.dumps({"success": True}),
                stderr="",
            )

        mock_runner = mock.MagicMock()
        mock_runner.side_effect = stateful_wl_side_effect(_side_effect)
        return mock_runner

    def _run_cmd_issue(self, runner, *, persist=True, fake_persist=None):
        """Run ``cmd_issue`` with a mocked pipeline (one met AC screen)."""
        pi_result = {
            "extracted_text": json.dumps([
                {"index": 0, "verdict": "met", "evidence": "mocked"},
            ]),
        }

        def _capture(issue_id, context, prompt, **kwargs):
            return pi_result

        def _passthrough_phase2(work_item, ac_results, child_results,
                                **kwargs):
            return (ac_results, child_results, True)

        def _fake_subprocess_run(cmd, **kwargs):
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        patches = [
            mock.patch.object(
                audit_runner, "_call_pi_and_maybe_log", side_effect=_capture
            ),
            mock.patch(
                "code_review.scripts.code_quality.run_code_quality",
                return_value={"success": True, "findings": [],
                              "fixes_applied": 0},
            ),
            mock.patch.object(
                audit_runner, "_run_phase2_deep_analysis",
                side_effect=_passthrough_phase2,
            ),
            mock.patch.object(
                audit_runner.subprocess, "run",
                side_effect=_fake_subprocess_run,
            ),
            mock.patch.object(
                audit_runner, "_resolve_audited_head",
                return_value=self.PARENT_HEAD,
            ),
        ]
        if fake_persist is not None:
            patches.append(mock.patch.object(
                audit_runner, "persist_audit", side_effect=fake_persist,
            ))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            return audit_runner.cmd_issue(
                "TEST-1", persist=persist, runner=runner, batch_drain=False,
            )

    # -- post-audit freshness re-check runner --------------------------------

    def _make_freshness_runner(self, stored_report, rows, *, ac_calls=None):
        """Fake runner serving the just-persisted audit + the post-write rows.

        Models the freshness gate's immediate re-check: ``wl audit-show``
        returns the stored report, ``wl ac show`` serves the post-write
        table, ``wl show`` serves the unchanged item.
        """
        def _side_effect(cmd):
            tokens = [str(t) for t in cmd]
            cmd_str = " ".join(tokens)
            if "audit-show" in cmd_str:
                return self._upper_wl(self._wl_payload({
                    "success": True,
                    "workItemId": "TEST-1",
                    "audit": {
                        "rawOutput": stored_report,
                        "auditedAt": "2026-10-29T00:10:00.000Z",
                    },
                }))
            if "ac" in tokens and "show" in tokens:
                if ac_calls is not None:
                    ac_calls.append(list(tokens))
                return ac_show_response(rows, work_item_id="TEST-1")
            if "show" in cmd_str:
                return self._upper_wl(
                    self._wl_payload({"success": True, "workItem": _ITEM})
                )
            raise AssertionError(f"unexpected wl cmd in gate: {cmd_str}")

        mock_runner = mock.MagicMock()
        mock_runner.side_effect = _side_effect
        return mock_runner

    def _recheck_freshness(self, stored_report, *, rows=None, ac_calls=None):
        """Run the real freshness gate against the just-persisted report."""
        runner = self._make_freshness_runner(
            stored_report, _POST_ROWS if rows is None else rows,
            ac_calls=ac_calls,
        )
        return audit_runner._check_audit_freshness(
            runner, "TEST-1", work_item=dict(_ITEM),
        )


class TestPersistTimeRecomputation(BasePersistFingerprintFlow):
    """AC1 — the persisted fingerprint reflects the table at persist time."""

    def test_audit_that_reconciles_ac_statuses_stays_fresh(self):
        """A fake runner mutates AC statuses between the Phase 1 capture and
        the persist (mirroring the reconciler's writes, SA-0MWY747SX001YBR6);
        the just-persisted audit must still read FRESH immediately after."""
        ac_calls: list[list[str]] = []
        persisted: list[tuple[str, str]] = []
        runner = self._make_run_runner(ac_calls, persisted=persisted)

        def _fake_persist(issue_id, report, worklog_dir=None):
            persisted.append((issue_id, report))
            return 0

        rc = self._run_cmd_issue(runner, fake_persist=_fake_persist)

        assert rc == 0
        assert len(persisted) == 1, "exactly one item-level persist"
        stored_report = persisted[0][1]

        # The stored digest was computed at persist time over the POST-write
        # rows — the state the freshness gate re-reads — so the item reads
        # fresh immediately after the audit (no self-invalidation loop).
        post_digest = _ac_digest(_POST_ROWS)
        assert f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX}{post_digest}" \
            in stored_report

        recheck_calls: list[list[str]] = []
        fresh = self._recheck_freshness(stored_report, ac_calls=recheck_calls)
        assert fresh == stored_report
        assert len(recheck_calls) == 1, recheck_calls

        # Fail-open sanity: had the Phase 1 capture been persisted (pre-write
        # rows), the very same gate would report stale.
        pre_digest = _ac_digest(_PRE_ROWS)
        assert pre_digest != post_digest
        stale_report = stored_report.replace(post_digest, pre_digest)
        assert self._recheck_freshness(stale_report) is None

    def test_one_row_read_per_row_requirement_not_per_call_site(self):
        """AC2 — the audit issues exactly TWO ``wl ac show`` reads for the
        item: ONE Phase 1 prefetch (shared by the capture, the verdicts and
        the remediation fingerprint sites — zero reads there) plus ONE
        persist-time recompute. The naive per-call-site design would issue
        one read per ~10 fingerprint call sites; the flat count pins the
        prefetch contract."""
        ac_calls: list[list[str]] = []
        persisted: list[tuple[str, str]] = []
        runner = self._make_run_runner(ac_calls, persisted=persisted)

        def _fake_persist(issue_id, report, worklog_dir=None):
            persisted.append((issue_id, report))
            return 0

        rc = self._run_cmd_issue(runner, fake_persist=_fake_persist)
        assert rc == 0
        assert len(persisted) == 1
        # First read = Phase 1 prefetch (pre-write rows); second = persist
        # recompute (post-write rows). No further fingerprint site reads.
        assert len(ac_calls) == 2, ac_calls
        assert _ac_digest(_PRE_ROWS) != _ac_digest(_POST_ROWS)
        assert "Audit content fingerprint" in persisted[0][1]

    def test_schema2_path_performs_no_ac_row_read(self):
        """AC4 — a stored schema-2 gate re-derivation issues ZERO
        ``wl ac show`` reads: the schema-2 payload has no acceptance-criteria
        key, so the row read is skipped entirely."""
        digest = _ac_digest(_POST_ROWS, schema=2)
        assert digest is not None
        report = (
            "Ready to close: Yes\n\n"
            "Audit report for work item TEST-1\n\n"
            f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIXES[2]}{digest}\n\n"
            "## Summary\nok"
        )

        def _no_ac_runner(cmd):
            tokens = [str(t) for t in cmd]
            cmd_str = " ".join(tokens)
            if "ac" in tokens and "show" in tokens:
                raise AssertionError(
                    "schema-2 path must never read AC rows", cmd_str
                )
            return self._make_freshness_runner(report, _POST_ROWS)(cmd)

        assert audit_runner._check_audit_freshness(
            _no_ac_runner, "TEST-1", work_item=dict(_ITEM),
        ) == report


class TestPersistTimeFailOpen(BasePersistFingerprintFlow):
    """AC3 — an unreadable row set never yields a mismatched digest."""

    def test_persist_recompute_failure_fails_open(self):
        """When the persist-time fresh read cannot serve the table, the
        fingerprint is ``None`` and the persisted report carries NO
        fingerprint line — the content gate cannot confirm freshness (the
        pipeline re-runs) instead of persisting a digest that cannot match."""
        ac_calls: list[list[str]] = []
        persisted: list[tuple[str, str]] = []
        runner = self._make_run_runner(
            ac_calls, fail_attempt=1, persisted=persisted,
        )

        def _fake_persist(issue_id, report, worklog_dir=None):
            persisted.append((issue_id, report))
            return 0

        rc = self._run_cmd_issue(runner, fake_persist=_fake_persist)
        assert rc == 0
        assert len(persisted) == 1
        stored_report = persisted[0][1]
        assert "Audit content fingerprint" not in stored_report, (
            "an unreadable row set must fail open to NO fingerprint line"
        )
        # The gate cannot confirm freshness: a report without a fingerprint
        # never short-circuits the pipeline (content gate is silent).
        assert audit_runner._extract_content_fingerprint(stored_report) is None

    def test_phase1_prefetch_failure_keeps_the_audit_running(self):
        """A broken table at Phase 1 yields a ``None`` capture but never
        aborts the audit: the run completes and the persist-time recompute
        (which succeeds) still provides a fresh post-write digest."""
        ac_calls: list[list[str]] = []
        persisted: list[tuple[str, str]] = []
        runner = self._make_run_runner(
            ac_calls, fail_attempt=0, persisted=persisted,
        )

        def _fake_persist(issue_id, report, worklog_dir=None):
            persisted.append((issue_id, report))
            return 0

        rc = self._run_cmd_issue(runner, fake_persist=_fake_persist)
        assert rc == 0
        assert len(persisted) == 1
        post_digest = _ac_digest(_POST_ROWS)
        assert f"{audit_runner.AUDIT_CONTENT_FINGERPRINT_PREFIX}{post_digest}" \
            in persisted[0][1]


class TestDryRunFreshnessRefresh(BasePersistFingerprintFlow):
    """AC1 (dry-run path) — the freshness refresh stores a digest computed
    at its own write point, never the Phase 1 capture."""

    def test_dry_run_refresh_uses_persist_time_digest(self):
        """A passing ``--do-not-persist`` run refreshes ``auditedAt`` via
        ``wl audit-set`` carrying a fingerprint recomputed AFTER the
        reconciliation writes — matching the table a later check re-reads."""
        ac_calls: list[list[str]] = []
        fresh_calls: list[dict] = []
        runner = self._make_run_runner(ac_calls)

        def _fake_freshness(issue_id, runner=None, worklog_dir=None,
                            fingerprint=None):
            fresh_calls.append({"issue_id": issue_id,
                                "fingerprint": fingerprint})
            return 0

        with mock.patch.object(
            audit_runner, "persist_audit_freshness",
            side_effect=_fake_freshness,
        ):
            rc = self._run_cmd_issue(runner, persist=False)
        assert rc == 0
        assert len(fresh_calls) == 1, fresh_calls
        # The refresh fingerprint is the POST-write digest — the persist-
        # time recompute value set on the context by ``_phase_report`` — the
        # value a later freshness check re-derives from the mutated table.
        assert fresh_calls[0]["fingerprint"] == _ac_digest(_POST_ROWS)
        # Prefetch + report-assembly recompute; the refresh reuses the
        # recomputed context value (no third read).
        assert len(ac_calls) == 2, ac_calls
