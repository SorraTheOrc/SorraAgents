#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MX22BFVX008KVUA
# smell: formatting
# severity: low
# description: Shebang is present but file is not executable
# -->
"""Guard: a table AC status never gates closure in this phase.

Covers **SA-0MWY74B55007GH96** (parent SA-0MWXFFD9N0050SP5): AC status is
advisory (ContextHub decision Q3) — 15,172 back-filled criteria start as
``unmet``, so no skill may gate closure on the table's ``status``. This module
locks the two closure decisions that could regress:

* **plan** — the AC coverage review (``shared.tree_coverage.run_coverage_review``
  / ``apply_coverage_review``) decides from criterion *coverage* between parent
  and children, never from a criterion's status. A parent whose rows are
  ``unmet``/``partial`` still reports ``proceed`` and applies ``proceed``.
* **audit** — ``audit_runner._build_issue_json`` computes ``ready_to_close``
  from the audit verdicts only. A ``met`` verdict with an advisory
  ``unmet``/``partial`` table status stays ready; the status is surfaced in the
  advisory reconciliation block, and a failing verdict cannot be overridden by
  a ``met`` status.

The store states come from the shared fixtures
(``shared.tests.ac_table_fixtures``), so no test spawns the real ``wl`` binary.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

from audit.scripts import audit_runner
from shared import tree_coverage
from shared.tests import ac_table_fixtures as fx

PARENT = "SA-0ADVISORYGUARD01"
CHILD = "SA-0ADVISORYGUARD02"

#: Back-filled criteria: rows exist, their status is ``unmet`` or ``partial``.
BACKFILLED_STATUSES = ("unmet", "partial")


@pytest.mark.parametrize("status", BACKFILLED_STATUSES)
def test_plan_closure_ignores_an_advisory_status(status):
    """An ``unmet``/``partial`` row never blocks plan's coverage closure."""
    runner = fx.make_migrated_runner(
        PARENT,
        criteria=[
            fx.ac_row(
                "The build is green",
                0,
                status=status,
                work_item_id=PARENT,
                row_id="SA-A0001",
            ),
            fx.ac_row(
                "The documentation is updated",
                1,
                status=status,
                work_item_id=PARENT,
                row_id="SA-A0002",
            ),
        ],
    )
    # No children: coverage is vacuously complete, exactly as for a parent
    # whose ACs are prose. A status-driven gate would stop here.
    runner.set_children(PARENT, [])

    review = tree_coverage.run_coverage_review(PARENT, runner=runner)
    applied = tree_coverage.apply_coverage_review(PARENT, runner=runner)

    assert review["recommendation"] == "proceed"
    assert applied["action"] == "proceed"
    assert "advanced" not in applied  # the gate never writes the stage
    # The status reached the review as data, not as a gate.
    assert [row["status"] for row in tree_coverage.fetch_acceptance_criteria(
        PARENT, runner=runner
    )] == [status, status]


def test_plan_closure_is_coverage_driven_with_backfilled_statuses():
    """Children cover by row identity regardless of the parent's status."""
    runner = fx.make_migrated_runner(
        PARENT,
        criteria=[
            fx.ac_row(
                "The build is green",
                0,
                status="unmet",
                work_item_id=PARENT,
                row_id="SA-A0001",
            ),
        ],
    )
    runner.set_criteria(
        CHILD,
        [
            fx.ac_row(
                "The build is green",
                0,
                status="partial",
                work_item_id=CHILD,
                row_id="SA-A0001",
            ),
        ],
    )
    runner.set_children(
        PARENT,
        [{"id": CHILD, "title": "Child item", "status": "open", "tags": []}],
    )
    runner.set_dependencies(PARENT, [])
    runner.set_dependencies(CHILD, [])

    review = tree_coverage.run_coverage_review(PARENT, runner=runner)

    assert review["coverage"]["fully_covered"] is True
    assert review["coverage"]["uncovered"] == []
    assert review["recommendation"] == "proceed"


def test_audit_closure_ignores_an_advisory_status():
    """``ready_to_close`` follows verdicts; ``unmet``/``partial`` stay advisory."""
    results = [
        {
            "text": "The build is green",
            "verdict": audit_runner.VERDICT_MET,
            "evidence": "build.log",
            "table_status": "unmet",
            "table_verdict": "unmet",
        },
        {
            "text": "The documentation is updated",
            "verdict": audit_runner.VERDICT_MET,
            "evidence": "docs/dev/release-process.md",
            "table_status": "partial",
            "table_verdict": "partial",
        },
    ]

    payload = audit_runner._build_issue_json({"id": PARENT}, results, [])

    assert payload["ready_to_close"] is True
    reconciliation = payload["ac_table_reconciliation"]
    assert reconciliation["advisory"] is True
    assert [gap["table_status"] for gap in reconciliation["gap_criteria"]] == [
        "unmet",
        "partial",
    ]


def test_audit_status_cannot_rescue_a_failing_verdict():
    """The converse guard: a ``met`` status never turns an unmet verdict into a pass."""
    results = [
        {
            "text": "The build is green",
            "verdict": audit_runner.VERDICT_UNMET,
            "evidence": "build failed",
            "table_status": "met",
            "table_verdict": "met",
        },
    ]

    payload = audit_runner._build_issue_json({"id": PARENT}, results, [])

    assert payload["ready_to_close"] is False
