# <!-- REFACTOR-SA-0MX1XR4MH004PXIA
# smell: formatting
# severity: low
# description: Shebang is present but file is not executable (shebang removed:
# this is a pytest module, not a script, matching the other 67 audit test
# modules that carry no shebang)
# -->
"""Tests: the audit reconciles acceptance criteria with the AC table.

Covers SA-0MWY747SX001YBR6 (parent SA-0MWXFFD9N0050SP5):

  - AC extraction reads the worklog ``acceptance_criteria`` table first
    (through ``shared.tree_coverage.fetch_acceptance_criteria``) and falls
    back to the ``## Acceptance Criteria`` prose for an un-migrated store.
  - The audit's ``adjusted`` verdict is the mapped equivalent of the table's
    ``modified`` status; the mapping is documented and locked here.
  - A ``met`` table criterion is never an advisory gap; a ``modified``
    criterion is reported with its original wording and justification.
  - AC status is advisory: it never changes a verdict and never gates
    closure.

The migrated/pre-migration store states are driven through the reusable
fixtures in ``shared.tests.ac_table_fixtures`` so no test spawns the real
``wl`` binary and no test re-implements reader logic.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from shared.tests.ac_table_fixtures import (
    NON_JSON,
    NONZERO_EXIT,
    PRE_MIGRATION_MODES,
    UNKNOWN_SUBCOMMAND,
    ac_row,
    make_migrated_runner,
    make_pre_migration_runner,
)

ITEM = "SA-0MWY747SX001YBR6"
TABLE_TOKEN = "migratedtabletoken"
PROSE_ONLY_TOKEN = "proseonlytoken"
FALLBACK_TOKEN = "prosefallbacktoken"


# ===========================================================================
# AC1 — table-first read
# ===========================================================================


class TestReadAcsRowsTableFirst:
    def test_migrated_store_reads_rows_from_the_table(self):
        """AC1: a migrated store yields table rows, not the prose section."""
        runner = make_migrated_runner(
            ITEM,
            criteria=[
                ac_row(TABLE_TOKEN, 0, status="met", work_item_id=ITEM),
            ],
        )
        runner.set_description(
            ITEM, f"## Acceptance Criteria\n- {PROSE_ONLY_TOKEN}\n"
        )

        rows = audit_runner._read_acs_rows(
            ITEM, f"## Acceptance Criteria\n- {PROSE_ONLY_TOKEN}\n", runner,
        )

        assert [row["text"] for row in rows] == [TABLE_TOKEN]
        assert rows[0]["source"] == audit_runner.AC_TABLE_SOURCE
        # The table path was actually exercised (a `wl ac show` call).
        assert any("ac" in call for call in runner.calls)

    def test_table_row_status_and_modification_fields_survive(self):
        """AC1: status, original text and justification reach the caller."""
        runner = make_migrated_runner(
            ITEM,
            criteria=[
                ac_row(
                    "Scope narrowed to the CLI only",
                    0,
                    status="modified",
                    work_item_id=ITEM,
                    original_text="Docs and CLI are both updated",
                    justification="Docs move to the follow-on slice",
                ),
            ],
        )

        row = audit_runner._read_acs_rows(ITEM, "", runner)[0]

        assert row["status"] == "modified"
        assert row["original_text"] == "Docs and CLI are both updated"
        assert row["justification"] == "Docs move to the follow-on slice"


# ===========================================================================
# AC4 — prose fallback for un-migrated stores
# ===========================================================================


class TestProseFallback:
    @pytest.mark.parametrize("mode", PRE_MIGRATION_MODES)
    def test_pre_migration_store_falls_back_to_prose(self, mode):
        """AC4: every pre-migration failure mode still yields prose criteria."""
        runner = make_pre_migration_runner(
            mode,
            ITEM,
            description=f"## Acceptance Criteria\n- {FALLBACK_TOKEN}\n",
        )

        rows = audit_runner._read_acs_rows(
            ITEM, f"## Acceptance Criteria\n- {FALLBACK_TOKEN}\n", runner,
        )

        assert [row["text"] for row in rows] == [FALLBACK_TOKEN]
        assert rows[0]["source"] == audit_runner.AC_PROSE_SOURCE
        assert rows[0]["status"] is None
        assert rows[0]["original_text"] is None
        assert rows[0]["justification"] is None

    def test_no_criteria_keeps_the_sentinel(self):
        """AC4: a description with no AC section keeps the historical sentinel."""
        runner = make_pre_migration_runner(UNKNOWN_SUBCOMMAND, ITEM)

        rows = audit_runner._read_acs_rows(ITEM, "no criteria here", runner)

        assert [row["text"] for row in rows] == [
            "No acceptance criteria defined."
        ]
        assert rows[0]["source"] == audit_runner.AC_PROSE_SOURCE

    def test_reader_failure_degrades_to_prose(self, monkeypatch):
        """An unexpected reader failure never aborts the audit."""
        def boom(*args, **kwargs):
            raise RuntimeError("reader exploded")

        monkeypatch.setattr(
            audit_runner, "fetch_acceptance_criteria", boom
        )

        rows = audit_runner._read_acs_rows(
            ITEM, f"## Acceptance Criteria\n- {FALLBACK_TOKEN}\n",
        )

        assert [row["text"] for row in rows] == [FALLBACK_TOKEN]


# ===========================================================================
# AC2 — adjusted <-> modified vocabulary mapping
# ===========================================================================


class TestStatusVerdictMapping:
    def test_modified_maps_to_adjusted(self):
        """AC2: the table's `modified` is the audit's `adjusted`."""
        assert (
            audit_runner._table_status_to_verdict("modified")
            == audit_runner.VERDICT_ADJUSTED
        )
        assert audit_runner.AC_STATUS_TO_VERDICT["modified"] == (
            audit_runner.VERDICT_ADJUSTED
        )

    def test_every_published_status_maps(self):
        """AC2: all four table statuses map onto a known audit verdict."""
        assert audit_runner.AC_STATUS_TO_VERDICT == {
            "met": audit_runner.VERDICT_MET,
            "unmet": audit_runner.VERDICT_UNMET,
            "partial": audit_runner.VERDICT_PARTIAL,
            "modified": audit_runner.VERDICT_ADJUSTED,
        }

    def test_unknown_or_absent_status_maps_to_none(self):
        """AC2: an unknown/absent status is never guessed into `met`."""
        assert audit_runner._table_status_to_verdict(None) is None
        assert audit_runner._table_status_to_verdict("") is None
        assert audit_runner._table_status_to_verdict("bogus") is None


# ===========================================================================
# AC3 — met is not a gap; modified is shown with its original + justification
# ===========================================================================


class TestAdvisoryGapCriteria:
    def test_met_is_not_a_gap(self):
        """AC3: a `met` criterion is never an advisory gap."""
        results = [
            {"text": "a", "verdict": "met", "table_status": "met"},
        ]
        assert audit_runner._advisory_gap_criteria(results) == []

    def test_modified_is_not_a_gap(self):
        """AC3: `modified` is acceptable variance, not a gap."""
        results = [
            {"text": "a", "verdict": "adjusted", "table_status": "modified"},
        ]
        assert audit_runner._advisory_gap_criteria(results) == []

    def test_unmet_and_partial_are_gaps(self):
        """AC3: only `unmet`/`partial` table statuses are advisory gaps."""
        results = [
            {"text": "a", "verdict": "unmet", "table_status": "unmet"},
            {"text": "b", "verdict": "partial", "table_status": "partial"},
        ]
        assert [r["text"] for r in audit_runner._advisory_gap_criteria(results)] == [
            "a",
            "b",
        ]

    def test_prose_criterion_has_no_advisory_status(self):
        """AC4: a prose criterion (no table status) is not an advisory gap."""
        results = [{"text": "a", "verdict": "unmet", "table_status": None}]
        assert audit_runner._advisory_gap_criteria(results) == []


class TestModifiedCriteriaReporting:
    def _modified_result(self):
        return {
            "text": "Scope narrowed to the CLI only",
            "verdict": "adjusted",
            "evidence": "cli.py:10",
            "table_status": "modified",
            "table_verdict": "adjusted",
            "original_text": "Docs and CLI are both updated",
            "justification": "Docs move to the follow-on slice",
        }

    def test_modified_collected_with_original_and_justification(self):
        """AC3: `_modified_ac_criteria` carries original text + justification."""
        entries = audit_runner._modified_ac_criteria([self._modified_result()])

        assert len(entries) == 1
        assert entries[0]["original_text"] == "Docs and CLI are both updated"
        assert entries[0]["justification"] == "Docs move to the follow-on slice"
        assert entries[0]["table_verdict"] == audit_runner.VERDICT_ADJUSTED

    def test_report_shows_table_status_column_and_modified_section(self):
        """AC3: the report renders the advisory status + modified details."""
        report = audit_runner._assemble_issue_report(
            {"id": ITEM}, [self._modified_result()], [],
            model="m", model_source="local",
        )

        assert "| Table status |" in report
        assert "| modified |" in report
        assert "### Modified criteria (advisory)" in report
        assert "Docs and CLI are both updated" in report
        assert "Docs move to the follow-on slice" in report

    def test_prose_report_is_unchanged(self):
        """AC4: with no table status the report keeps its historical layout."""
        report = audit_runner._assemble_issue_report(
            {"id": ITEM},
            [{"text": "AC one", "verdict": "met", "evidence": ""}],
            [],
            model="m", model_source="local",
        )

        assert "Table status" not in report
        assert "Modified criteria" not in report
        assert "| 1 | AC one | met |  |" in report


# ===========================================================================
# AC3 — advisory: status never gates closure
# ===========================================================================


class TestStatusIsAdvisory:
    def test_modified_status_does_not_break_ready_to_close(self):
        """AC3: a `modified` (adjusted) criterion is acceptable variance."""
        payload = audit_runner._build_issue_json(
            {"id": ITEM},
            [{
                "text": "Scope narrowed",
                "verdict": audit_runner.VERDICT_ADJUSTED,
                "evidence": "cli.py:10",
                "table_status": "modified",
                "table_verdict": audit_runner.VERDICT_ADJUSTED,
                "original_text": "Docs and CLI are both updated",
                "justification": "Docs move to the follow-on slice",
            }],
            [],
        )

        assert payload["ready_to_close"] is True
        reconciliation = payload["ac_table_reconciliation"]
        assert reconciliation["advisory"] is True
        assert reconciliation["modified_criteria"][0]["original_text"] == (
            "Docs and CLI are both updated"
        )
        assert reconciliation["modified_criteria"][0]["justification"] == (
            "Docs move to the follow-on slice"
        )

    def test_met_status_is_not_in_the_advisory_gap_list(self):
        """AC3: a `met` table criterion never appears among advisory gaps."""
        payload = audit_runner._build_issue_json(
            {"id": ITEM},
            [{"text": "AC", "verdict": "met", "evidence": "",
              "table_status": "met"}],
            [],
        )

        assert payload["ac_table_reconciliation"]["gap_criteria"] == []

    def test_table_status_never_overrides_a_failing_verdict(self):
        """AC3: advisory status must not turn a failing verdict into a pass."""
        payload = audit_runner._build_issue_json(
            {"id": ITEM},
            [{"text": "AC", "verdict": "unmet", "evidence": "",
              "table_status": "met"}],
            [],
        )

        # The verdict (not the advisory `met` status) decides closure.
        assert payload["ready_to_close"] is False


# ===========================================================================
# AC2/AC3 — metadata attachment helpers
# ===========================================================================


class TestAttachMetadata:
    def test_attaches_by_text_and_is_idempotent(self):
        """Metadata is matched by criterion text and re-attachment is safe."""
        ac_results = [{"text": "AC one", "verdict": "met", "evidence": ""}]
        rows = [{
            "text": "AC one",
            "status": "modified",
            "original_text": "original one",
            "justification": "because",
            "source": audit_runner.AC_TABLE_SOURCE,
        }]

        audit_runner._attach_ac_table_metadata(ac_results, rows)
        audit_runner._attach_ac_table_metadata(ac_results, rows)

        assert ac_results[0]["table_status"] == "modified"
        assert ac_results[0]["table_verdict"] == audit_runner.VERDICT_ADJUSTED
        assert ac_results[0]["original_text"] == "original one"
        assert ac_results[0]["justification"] == "because"

    def test_no_rows_leaves_results_unchanged(self):
        """A prose/zero-row read adds no advisory keys to the results."""
        ac_results = [{"text": "AC one", "verdict": "met", "evidence": ""}]

        audit_runner._attach_ac_table_metadata(ac_results, None)

        assert ac_results == [{"text": "AC one", "verdict": "met", "evidence": ""}]

    def test_preserves_existing_metadata(self):
        """An existing advisory value is not overwritten on re-attachment."""
        ac_results = [{
            "text": "AC one",
            "verdict": "met",
            "evidence": "",
            "table_status": "met",
        }]
        rows = [{
            "text": "AC one",
            "status": "unmet",
            "original_text": None,
            "justification": None,
            "source": audit_runner.AC_TABLE_SOURCE,
        }]

        audit_runner._attach_ac_table_metadata(ac_results, rows)

        assert ac_results[0]["table_status"] == "met"


# ===========================================================================
# AC4 — pre-migration constant names
# ===========================================================================


def test_source_markers_match_the_shared_reader():
    """AC4: the audit's source markers match the shared reader's vocabulary."""
    from shared.tree_coverage import AC_SOURCE_PROSE, AC_SOURCE_TABLE

    assert audit_runner.AC_TABLE_SOURCE == AC_SOURCE_TABLE
    assert audit_runner.AC_PROSE_SOURCE == AC_SOURCE_PROSE


def test_pre_migration_modes_are_exported():
    """AC4: all documented pre-migration failure modes are covered."""
    assert set(PRE_MIGRATION_MODES) == {
        UNKNOWN_SUBCOMMAND,
        NON_JSON,
        NONZERO_EXIT,
    }
