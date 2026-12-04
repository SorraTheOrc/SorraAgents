"""Tests: the report renders worklog acceptance-criteria table rows.

Covers SA-0MWY748UW002KTPK (parent SA-0MWXFFD9N0050SP5):

  - ``render_report.py`` accepts table-backed AC rows (``id``, ``text``,
    ``status``, ``original_text``, ``justification``) — through the
    ``work_item_acceptance_criteria`` parameter, ``render_from_wl``'s
    ``include_ac_table`` and the CLI ``--ac-table`` flag.
  - ``modified`` rows render the preserved original wording and the
    justification; ``met`` rows render as ``met`` from the table status and
    are never re-derived from the criterion text.
  - Table status is advisory (ContextHub decision Q3): it never changes the
    session AC table, the pane status or the Conclusion, and a prose-fallback
    row (no status) renders ``—`` rather than being guessed.
  - The existing ``--ac`` session path is unchanged.

Migrated/pre-migration store states are driven through the shared fixtures in
``shared.tests.ac_table_fixtures`` — no test spawns the real ``wl`` binary and
no test re-implements the reader's normalisation.
"""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from report.scripts import render_report as rr
from shared.tests.ac_table_fixtures import (
    NON_JSON,
    ac_row,
    make_pre_migration_runner,
    reader_row,
)

ITEM = "SA-0MWY748UW002KTPK"

SESSION_ACS = [
    ("1", "Renderer extended for table rows", "tests green", "met"),
]

METADATA = {
    "Type": "\U0001f537 feature",
    "Priority": "\u2b50 high",
    "Status": "\U0001f504 in-progress",
    "Stage": "\U0001f6e0\ufe0f in_progress",
    "Risk": "\u26a0\ufe0f medium",
    "Effort": "\U0001f415 M",
    "Children": "\U0001f465 0",
    "Audit": "\u2705 passed",
}


def _render(work_item_acs=None, session_acs=None) -> str:
    return rr.render_report(
        skill_name="implement",
        work_item_id=ITEM,
        title="report renders AC table rows",
        headline="Extended the report renderer for the AC table.",
        acceptance_criteria=SESSION_ACS if session_acs is None else session_acs,
        metadata=dict(METADATA),
        work_item_acceptance_criteria=work_item_acs,
    )


def _section(report: str) -> str:
    """Return the work-item AC section body (heading to next ``## ``)."""
    marker = "## Work-Item Acceptance Criteria"
    assert marker in report, f"section missing from report:\n{report}"
    start = report.index(marker)
    rest = report[start + len(marker):]
    end = rest.find("\n## ")
    return rest if end == -1 else rest[:end]


# ===========================================================================
# Row normalisation
# ===========================================================================


class TestNormaliseRows:
    def test_reader_rows_keep_status_and_modified_detail(self):
        cli_rows = [
            ac_row("Build is green", 0, status="met", work_item_id=ITEM),
            ac_row(
                "Report renders modified rows",
                1,
                status="modified",
                work_item_id=ITEM,
                original_text="Report renders altered rows",
                justification="Wording aligned with the table vocabulary",
            ),
        ]
        rows = rr.normalise_work_item_acceptance_criteria(
            [reader_row(row) for row in cli_rows]
        )

        assert [row["ac"] for row in rows] == ["1", "2"]
        assert [row["status"] for row in rows] == ["met", "modified"]
        assert rows[1]["original_text"] == "Report renders altered rows"
        assert rows[1]["justification"] == (
            "Wording aligned with the table vocabulary"
        )

    def test_cli_camel_case_rows_are_accepted(self):
        cli_row = ac_row(
            "Report renders modified rows",
            2,
            status="modified",
            work_item_id=ITEM,
            original_text="Old wording",
            justification="New wording is clearer",
        )

        rows = rr.normalise_work_item_acceptance_criteria([cli_row])

        assert rows[0]["status"] == "modified"
        assert rows[0]["original_text"] == "Old wording"
        assert rows[0]["justification"] == "New wording is clearer"

    def test_ac_numbers_follow_position(self):
        rows = rr.normalise_work_item_acceptance_criteria(
            [
                {"text": "third", "position": 2, "status": "met"},
                {"text": "first", "position": 0, "status": "met"},
            ]
        )

        assert [(row["ac"], row["text"]) for row in rows] == [
            ("3", "third"),
            ("1", "first"),
        ]

    def test_rows_without_text_are_dropped(self):
        rows = rr.normalise_work_item_acceptance_criteria(
            [
                {"text": "kept", "position": 0, "status": "met"},
                {"text": "", "position": 1, "status": "met"},
                {"position": 2, "status": "met"},
                "not-a-row",
            ]
        )

        assert [row["text"] for row in rows] == ["kept"]

    def test_missing_and_empty_inputs_yield_no_rows(self):
        assert rr.normalise_work_item_acceptance_criteria(None) == []
        assert rr.normalise_work_item_acceptance_criteria([]) == []

    def test_prose_row_has_unknown_status(self):
        rows = rr.normalise_work_item_acceptance_criteria(
            [{"text": "Prose criterion", "position": 0, "status": None}]
        )

        assert rows[0]["status"] == rr.UNKNOWN_AC_STATUS


# ===========================================================================
# Rendering
# ===========================================================================


class TestRenderWorkItemCriteria:
    def test_section_is_omitted_without_rows(self):
        """An un-migrated caller gets byte-identical historical output."""
        assert _render(None) == _render([])
        assert "## Work-Item Acceptance Criteria" not in _render(None)

    def test_section_renders_each_row_with_its_table_status(self):
        report = _render(
            [
                reader_row(ac_row("Build is green", 0, status="met",
                                   work_item_id=ITEM)),
                reader_row(ac_row("Docs updated", 1, status="unmet",
                                   work_item_id=ITEM)),
            ]
        )
        section = _section(report)

        assert "| AC# | Description | Status |" in section
        assert "|1|Build is green|met|" in section
        assert "|2|Docs updated|unmet|" in section

    def test_met_rows_are_not_recomputed_from_the_criterion_text(self):
        """A ``met`` table row renders ``met`` even when its prose says not."""
        report = _render(
            [{"text": "Not met by the wl show prose, but met in the table",
              "position": 0, "status": "met"}]
        )
        section = _section(report)

        assert "|1|Not met by the wl show prose, but met in the table|met|" in section

    def test_modified_rows_render_original_text_and_justification(self):
        report = _render(
            [
                reader_row(ac_row(
                    "Report renders modified rows",
                    0,
                    status="modified",
                    work_item_id=ITEM,
                    original_text="Report renders altered rows",
                    justification="Table vocabulary alignment",
                )),
            ]
        )
        section = _section(report)

        assert "|1|Report renders modified rows|modified|" in section
        assert "### Modified criteria (advisory)" in section
        assert "- **Report renders modified rows**" in section
        assert "  - Original: Report renders altered rows" in section
        assert "  - Justification: Table vocabulary alignment" in section

    def test_modified_subsection_omitted_when_no_modified_rows(self):
        report = _render(
            [reader_row(ac_row("Build is green", 0, status="met",
                               work_item_id=ITEM))]
        )

        assert "### Modified criteria (advisory)" not in report

    def test_prose_fallback_rows_never_guess_a_status(self):
        report = _render(
            [{"text": "Prose criterion from an un-migrated store",
              "position": 0, "status": None}]
        )
        section = _section(report)

        assert f"|1|Prose criterion from an un-migrated store|" \
               f"{rr.UNKNOWN_AC_STATUS}|" in section
        assert "|met|" not in section

    def test_pipes_in_criteria_do_not_break_the_table(self):
        report = _render(
            [{"text": "a | b", "position": 0, "status": "met"}]
        )

        assert "|1|a \\| b|met|" in report

    def test_section_sits_after_the_session_ac_table(self):
        report = _render(
            [reader_row(ac_row("Build is green", 0, status="met",
                               work_item_id=ITEM))]
        )

        assert report.index("## Acceptance Criteria") < report.index(
            "## Work-Item Acceptance Criteria"
        ) < report.index("## Meta-Data")

    def test_session_ac_table_is_unchanged(self):
        report = _render(
            [reader_row(ac_row("Build is green", 0, status="met",
                               work_item_id=ITEM))]
        )
        session_table = report[
            report.index("## Acceptance Criteria"):
            report.index("## Work-Item Acceptance Criteria")
        ]

        assert "| AC# | Description | Metric | Verdict |" in session_table
        assert "|1|Renderer extended for table rows|tests green|met|" in session_table

    def test_advisory_rows_do_not_change_the_conclusion(self):
        """An ``unmet`` work-item row never gates the session's verdict."""
        report = _render(
            [reader_row(ac_row("Not built yet", 0, status="unmet",
                               work_item_id=ITEM))]
        )

        assert report.startswith("# Completed implement")
        assert "\u2705 Ready to ship" in report

    def test_advisory_rows_are_not_part_of_session_ac_count(self):
        """The advisory section carries no Metric/Verdict columns."""
        report = _render(
            [reader_row(ac_row("Build is green", 0, status="met",
                               work_item_id=ITEM))]
        )
        section = _section(report)

        assert "Metric" not in section
        assert "Verdict" not in section


# ===========================================================================
# Library plumbing (render_from_wl / render_report_from_workitem)
# ===========================================================================


def _envelope() -> str:
    return json.dumps({
        "success": True,
        "workItem": {
            "id": ITEM,
            "title": "report renders AC table rows",
            "status": "in-progress",
            "priority": "medium",
            "issueType": "feature",
            "stage": "in_progress",
        },
        "children": [],
        "auditResult": None,
    })


def _completed_process(stdout: str):
    proc = mock.Mock()
    proc.stdout = stdout
    proc.stderr = ""
    proc.returncode = 0
    return proc


class TestRenderFromWl:
    def test_include_ac_table_fetches_rows_through_the_shared_reader(self):
        rows = [reader_row(ac_row("Build is green", 0, status="met",
                                  work_item_id=ITEM))]
        with mock.patch.object(
            rr.subprocess, "run", return_value=_completed_process(_envelope())
        ), mock.patch.object(
            rr, "fetch_acceptance_criteria", return_value=rows
        ) as fetch:
            report = rr.render_from_wl(
                skill_name="implement",
                work_item_id=ITEM,
                headline="headline",
                acceptance_criteria=SESSION_ACS,
                include_ac_table=True,
            )

        fetch.assert_called_once_with(ITEM)
        assert "## Work-Item Acceptance Criteria" in report
        assert "|1|Build is green|met|" in report

    def test_without_the_flag_no_table_read_happens(self):
        with mock.patch.object(
            rr.subprocess, "run", return_value=_completed_process(_envelope())
        ), mock.patch.object(rr, "fetch_acceptance_criteria") as fetch:
            report = rr.render_from_wl(
                skill_name="implement",
                work_item_id=ITEM,
                headline="headline",
                acceptance_criteria=SESSION_ACS,
            )

        fetch.assert_not_called()
        assert "## Work-Item Acceptance Criteria" not in report

    def test_reader_failure_is_fail_open(self):
        stderr = io.StringIO()
        with mock.patch.object(
            rr.subprocess, "run", return_value=_completed_process(_envelope())
        ), mock.patch.object(
            rr, "fetch_acceptance_criteria", side_effect=RuntimeError("boom")
        ), redirect_stderr(stderr):
            report = rr.render_from_wl(
                skill_name="implement",
                work_item_id=ITEM,
                headline="headline",
                acceptance_criteria=SESSION_ACS,
                include_ac_table=True,
            )

        assert "## Work-Item Acceptance Criteria" not in report
        assert "\u2705 Ready to ship" in report
        assert "boom" in stderr.getvalue()


# ===========================================================================
# Real reader → renderer (prose fallback integration)
# ===========================================================================


class TestProseFallbackIntegration:
    def test_unmigrated_store_renders_rows_without_a_status(self):
        runner = make_pre_migration_runner(NON_JSON)
        runner.set_description(
            ITEM,
            "## Acceptance Criteria\n- Build is green\n- Docs updated\n",
        )

        rows = rr.fetch_acceptance_criteria(ITEM, runner=runner)
        report = _render(rows)
        section = _section(report)

        assert "|1|Build is green|" in section
        assert "|2|Docs updated|" in section
        assert f"|{rr.UNKNOWN_AC_STATUS}|" in section
        assert "|met|" not in section


# ===========================================================================
# CLI
# ===========================================================================


def _run_cli(extra_argv=None):
    argv = ["render_report.py", "--json", "--skill-name", "implement"]
    argv.extend(extra_argv or [])
    with mock.patch.object(rr.sys, "argv", argv), \
            mock.patch.object(
                rr.sys, "stdin", io.StringIO(_envelope())
            ), \
            mock.patch.object(
                rr, "update_pane_title", return_value={"updated": False}
            ):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            rr.main()
    return buffer.getvalue()


class TestCliAcTable:
    def test_ac_table_flag_renders_the_advisory_section(self):
        rows = [reader_row(ac_row(
            "Report renders modified rows",
            0,
            status="modified",
            work_item_id=ITEM,
            original_text="Report renders altered rows",
            justification="Table vocabulary alignment",
        ))]
        with mock.patch.object(
            rr, "fetch_acceptance_criteria", return_value=rows
        ) as fetch:
            output = _run_cli(["--ac-table"])

        fetch.assert_called_once_with(ITEM)
        assert "## Work-Item Acceptance Criteria" in output
        assert "  - Original: Report renders altered rows" in output
        assert "  - Justification: Table vocabulary alignment" in output

    def test_without_the_flag_the_section_is_absent(self):
        with mock.patch.object(rr, "fetch_acceptance_criteria") as fetch:
            output = _run_cli([])

        fetch.assert_not_called()
        assert "## Work-Item Acceptance Criteria" not in output

    def test_cli_session_ac_path_is_unchanged(self):
        with mock.patch.object(rr, "fetch_acceptance_criteria"):
            output = _run_cli([
                "--ac",
                "Renderer extended for table rows|tests green|met",
            ])

        assert "|1|Renderer extended for table rows|tests green|met|" in output
        assert "\u2705 Ready to ship" in output

    def test_cli_reader_failure_still_renders_the_report(self):
        with mock.patch.object(
            rr, "fetch_acceptance_criteria", side_effect=RuntimeError("boom")
        ):
            output = _run_cli(["--ac-table"])

        assert "## Work-Item Acceptance Criteria" not in output
        assert "\u2705 Ready to ship" in output


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
