#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MX22BHHN007IUVT
# smell: formatting
# severity: low
# description: Shebang is present but file is not executable
# -->
"""End-to-end legacy-store regression for every acceptance-criteria consumer.

Covers **SA-0MWY74B55007GH96** (parent SA-0MWXFFD9N0050SP5): prove that every
skill which consumes acceptance criteria still works against a store that has
**not** run ``wl doctor upgrade`` — an installed ``wl`` without the ``ac``
command and an item with no AC rows. The documented prose fallback in
``shared.tree_coverage.fetch_acceptance_criteria`` is the single implementation;
each consumer is driven through its real entry point so a regression in that
fallback fails here.

Consumers exercised (one test class each):

* ``tree_coverage`` — the shared reader and the full coverage review;
* ``find-related`` — ``read_acceptance_criteria`` → ``extract_keywords``;
* ``audit`` — ``_read_acs_rows`` → advisory metadata → ``_build_issue_json``;
* ``report`` — ``fetch_acceptance_criteria`` → ``render_work_item_...``;
* ``plan`` — ``run_coverage_review`` / ``apply_coverage_review``;
* ``intake`` — ``apply_coverage_review`` advancing to ``intake_complete``.

Every consumer is parametrised over all three pre-migration failure modes
(unknown subcommand, non-JSON output, non-zero exit) via the shared fixtures in
``shared.tests.ac_table_fixtures`` (SA-0MWY74267003UVSD), so no test spawns the
real ``wl`` binary. The fixture records every command, and each test asserts the
consumer only *read* — it never wrote to the acceptance-criteria table.
"""

from __future__ import annotations

import importlib.util
import json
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
from report.scripts import render_report as rr
from shared import tree_coverage
from shared.tests import ac_table_fixtures as fx

_FIND_RELATED_PATH = (
    REPO_ROOT / "skill" / "find-related" / "scripts" / "find_related.py"
)
_spec = importlib.util.spec_from_file_location("find_related", _FIND_RELATED_PATH)
find_related = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(find_related)

PARENT = "SA-0LEGACYSTORE001"
CHILD = "SA-0LEGACYSTORE002"

PARENT_ACS = ("The build is green", "The documentation is updated")
PARENT_DESCRIPTION = (
    "## Goal\n\nLegacy (pre-migration) store fixture.\n\n"
    "## Acceptance Criteria\n" + "".join(f"- {ac}\n" for ac in PARENT_ACS)
)
CHILD_DESCRIPTION = (
    "## Acceptance Criteria\n" + "".join(f"- {ac}\n" for ac in PARENT_ACS)
)

#: The only ``wl ac`` subcommand a consumer may issue: the table is read-only.
_AC_READ_PREFIX = ["wl", "ac", "show"]


def _legacy_runner(mode: str = fx.UNKNOWN_SUBCOMMAND) -> fx.FakeAcTableRunner:
    """A pre-migration store with a parent/child prose pair.

    ``wl ac`` fails in *mode*; every other read (``wl show``, ``wl list
    --parent``, ``wl dep list``) is answered from the in-memory store, which is
    exactly the surface the consumers touch.
    """
    runner = fx.make_pre_migration_runner(mode, PARENT, PARENT_DESCRIPTION)
    runner.set_description(CHILD, CHILD_DESCRIPTION)
    runner.set_children(
        PARENT,
        [{"id": CHILD, "title": "Child item", "status": "open", "tags": []}],
    )
    runner.set_dependencies(PARENT, [])
    runner.set_dependencies(CHILD, [])
    return runner


def _assert_read_only_against_the_ac_table(
    runner: fx.FakeAcTableRunner,
) -> None:
    """The consumer read the AC table and never issued a write to it."""
    ac_calls = [call for call in runner.calls if "ac" in call]
    assert ac_calls, "the consumer never read the acceptance-criteria table"
    for call in ac_calls:
        assert call[:3] == _AC_READ_PREFIX, call


# ===========================================================================
# tree_coverage
# ===========================================================================


class TestTreeCoverageConsumer:
    @pytest.mark.parametrize("mode", fx.PRE_MIGRATION_MODES)
    def test_reader_falls_back_to_prose(self, mode):
        runner = _legacy_runner(mode)

        rows = tree_coverage.fetch_acceptance_criteria(PARENT, runner=runner)

        assert [row["text"] for row in rows] == list(PARENT_ACS)
        assert all(row["source"] == "prose" for row in rows)
        # The table was tried first, then the description prose was read.
        assert runner.calls[0][:3] == ["wl", "ac", "show"]
        assert any(call[:2] == ["wl", "show"] for call in runner.calls)
        _assert_read_only_against_the_ac_table(runner)

    @pytest.mark.parametrize("mode", fx.PRE_MIGRATION_MODES)
    def test_coverage_review_uses_the_prose_criteria(self, mode):
        runner = _legacy_runner(mode)

        review = tree_coverage.run_coverage_review(PARENT, runner=runner)

        assert review["parent_acs"] == list(PARENT_ACS)
        assert review["coverage"]["fully_covered"] is True
        assert review["recommendation"] == "proceed"
        _assert_read_only_against_the_ac_table(runner)


# ===========================================================================
# find-related
# ===========================================================================


class TestFindRelatedConsumer:
    @pytest.mark.parametrize("mode", fx.PRE_MIGRATION_MODES)
    def test_reader_and_keywords_use_the_prose(self, mode):
        runner = _legacy_runner(mode)

        rows = find_related.read_acceptance_criteria(PARENT, runner=runner)
        keywords = find_related.extract_keywords(
            "", PARENT_DESCRIPTION, acceptance_criteria=rows
        )

        assert [row["text"] for row in rows] == list(PARENT_ACS)
        assert all(row["source"] == "prose" for row in rows)
        assert "documentation" in keywords
        _assert_read_only_against_the_ac_table(runner)


# ===========================================================================
# audit
# ===========================================================================


class TestAuditConsumer:
    @pytest.mark.parametrize("mode", fx.PRE_MIGRATION_MODES)
    def test_audit_reads_prose_and_keeps_advisory_metadata_empty(self, mode):
        runner = _legacy_runner(mode)

        rows = audit_runner._read_acs_rows(
            PARENT, PARENT_DESCRIPTION, runner=runner
        )

        assert [row["text"] for row in rows] == list(PARENT_ACS)
        assert all(
            row["source"] == audit_runner.AC_PROSE_SOURCE for row in rows
        )
        # A prose criterion has no table status, so no advisory metadata may
        # be invented for it — the historical verdict result shape is kept.
        results = [
            {"text": text, "verdict": audit_runner.VERDICT_MET, "evidence": ""}
            for text in PARENT_ACS
        ]
        attached = audit_runner._attach_ac_table_metadata(results, rows)
        assert all("table_status" not in result for result in attached)

        payload = audit_runner._build_issue_json({"id": PARENT}, attached, [])
        assert payload["ready_to_close"] is True
        assert payload["ac_table_reconciliation"]["gap_criteria"] == []
        _assert_read_only_against_the_ac_table(runner)


# ===========================================================================
# report
# ===========================================================================


class TestReportConsumer:
    @pytest.mark.parametrize("mode", fx.PRE_MIGRATION_MODES)
    def test_report_renders_prose_rows_without_a_status(self, mode):
        runner = _legacy_runner(mode)

        rows = rr.fetch_acceptance_criteria(PARENT, runner=runner)
        section = "\n".join(rr.render_work_item_acceptance_criteria(rows))

        assert [row["text"] for row in rows] == list(PARENT_ACS)
        assert "## Work-Item Acceptance Criteria" in section
        assert f"|{rr.UNKNOWN_AC_STATUS}|" in section
        assert "|met|" not in section
        _assert_read_only_against_the_ac_table(runner)


# ===========================================================================
# plan
# ===========================================================================


class TestPlanConsumer:
    @pytest.mark.parametrize("mode", fx.PRE_MIGRATION_MODES)
    def test_plan_coverage_review_proceeds_on_prose_coverage(self, mode):
        runner = _legacy_runner(mode)

        applied = tree_coverage.apply_coverage_review(PARENT, runner=runner)

        assert applied["action"] == "proceed"
        assert applied["advanced"] is False  # no target stage supplied
        assert applied["review"]["parent_acs"] == list(PARENT_ACS)
        _assert_read_only_against_the_ac_table(runner)


# ===========================================================================
# intake
# ===========================================================================


class _StageAdvancingRunner:
    """The legacy-store fake plus a success response for the stage write.

    ``apply_coverage_review(..., target_stage=...)`` advances the item through
    ``StatusLifecycle.update_status`` (a ``wl update``). The fake is read-only
    by design, so a test that exercises the advance wraps it with this shim.
    All other commands delegate unchanged, and the shim records the update in
    the base runner's call log so the read-only assertion still sees it.
    """

    def __init__(self, base: fx.FakeAcTableRunner) -> None:
        self.base = base

    @property
    def calls(self) -> list[list[str]]:
        return self.base.calls

    def __call__(self, cmd):
        tokens = [str(token) for token in cmd]
        if "update" in tokens:
            self.base.calls.append(tokens)
            return fx.FakeCompletedProcess(
                json.dumps({"success": True}), 0, ""
            )
        return self.base(cmd)


class TestIntakeConsumer:
    @pytest.mark.parametrize("mode", fx.PRE_MIGRATION_MODES)
    def test_intake_advances_on_prose_coverage(self, mode):
        legacy = _legacy_runner(mode)
        runner = _StageAdvancingRunner(legacy)

        applied = tree_coverage.apply_coverage_review(
            PARENT, target_stage="intake_complete", runner=runner
        )

        assert applied["action"] == "proceed"
        assert applied["advanced"] is True
        assert any(
            "update" in call and "intake_complete" in call
            for call in runner.calls
        )
        _assert_read_only_against_the_ac_table(legacy)
