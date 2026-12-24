"""Tests: the report renders a ``## User Facing Changes`` section.

Covers SA-0MXHXDBQL009914F:

  - ``render_report.py`` accepts an optional ``--user-facing-changes``
    argument; when supplied, the report carries a ``## User Facing Changes``
    section between the headline and ``## Acceptance Criteria``.
  - With no argument, the renderer falls back to the work item's ``## Impact``
    section from its description (through ``render_report_from_workitem`` /
    ``render_from_wl``); only an exact level-2 ``## Impact`` heading matches.
  - When neither source exists the section is omitted entirely (no empty
    heading), mirroring the optional ``## Use Cases`` pattern.
  - The section is advisory: it never affects the session verdict, the pane
    status or the Conclusion.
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

ITEM = "SA-0MXHXDBQL009914F"
HEADING = "## User Facing Changes"

SESSION_ACS_MET = [
    ("1", "Renderer extended", "tests green", "met"),
]
SESSION_ACS_UNMET = [
    ("1", "Renderer extended", "tests green", "unmet"),
]


def _render(user_facing_changes=None, session_acs=None, **kwargs) -> str:
    return rr.render_report(
        skill_name="implement",
        work_item_id=ITEM,
        title="Describe user facing impact of work items on completion",
        headline="Extended the report renderer.",
        acceptance_criteria=(
            SESSION_ACS_MET if session_acs is None else session_acs
        ),
        metadata={},
        user_facing_changes=user_facing_changes,
        **kwargs,
    )


def _section(report: str) -> str:
    """Return the body of the User Facing Changes section."""
    assert HEADING in report, f"section missing from report:\n{report}"
    rest = report.split(HEADING, 1)[1]
    end = rest.find("\n## ")
    return rest if end == -1 else rest[:end]


def _envelope(description: str | None = None) -> str:
    work_item = {
        "id": ITEM,
        "title": "Describe user facing impact of work items on completion",
        "status": "in-progress",
        "priority": "high",
        "issueType": "feature",
        "stage": "in_progress",
    }
    if description is not None:
        work_item["description"] = description
    return json.dumps({
        "success": True,
        "workItem": work_item,
        "children": [],
        "auditResult": None,
    })


def _completed_process(stdout: str):
    proc = mock.Mock()
    proc.stdout = stdout
    proc.stderr = ""
    proc.returncode = 0
    return proc


# ===========================================================================
# Explicit argument rendering
# ===========================================================================


class TestExplicitArgument:
    def test_argument_renders_section_with_supplied_text(self):
        report = _render(
            user_facing_changes="Operators now see the user impact in every report."
        )
        assert HEADING in report
        assert "Operators now see the user impact in every report." in _section(report)

    def test_section_sits_between_headline_and_acceptance_criteria(self):
        report = _render(user_facing_changes="Users see X.")
        headline_pos = report.find("Extended the report renderer.")
        section_pos = report.find(HEADING)
        ac_pos = report.find("## Acceptance Criteria")
        assert headline_pos < section_pos < ac_pos

    @pytest.mark.parametrize("value", [None, "", "   ", "\n"])
    def test_absent_or_blank_argument_omits_section(self, value):
        report = _render(user_facing_changes=value)
        assert HEADING not in report


# ===========================================================================
# ## Impact fallback extraction
# ===========================================================================


class TestImpactFallback:
    def test_from_workitem_extracts_level_two_impact_section(self):
        work_item = {
            "id": ITEM,
            "title": "Test",
            "description": (
                "# Title\n\n## Problem\n\nSome problem.\n\n"
                "## Impact\n\nOperators see the what and the why.\n\n"
                "## Acceptance Criteria\n\n- one\n"
            ),
        }
        report = rr.render_report_from_workitem(
            work_item=work_item,
            skill_name="implement",
            headline="Headline",
            acceptance_criteria=SESSION_ACS_MET,
        )
        assert HEADING in report
        body = _section(report)
        assert "Operators see the what and the why." in body
        # The section ends at the next heading; later sections do not bleed in.
        assert "Acceptance Criteria" not in body
        assert "one" not in body

    def test_explicit_argument_overrides_impact_fallback(self):
        work_item = {
            "id": ITEM,
            "title": "Test",
            "description": "## Impact\n\nFallback sentence.\n",
        }
        report = rr.render_report_from_workitem(
            work_item=work_item,
            skill_name="implement",
            headline="Headline",
            acceptance_criteria=SESSION_ACS_MET,
            user_facing_changes="Explicit sentence.",
        )
        body = _section(report)
        assert "Explicit sentence." in body
        assert "Fallback sentence." not in body

    def test_no_impact_section_omits_heading(self):
        work_item = {
            "id": ITEM,
            "title": "Test",
            "description": "## Problem\n\nNo impact here.\n",
        }
        report = rr.render_report_from_workitem(
            work_item=work_item,
            skill_name="implement",
            headline="Headline",
            acceptance_criteria=SESSION_ACS_MET,
        )
        assert HEADING not in report

    def test_missing_description_omits_heading(self):
        report = rr.render_report_from_workitem(
            work_item={"id": ITEM, "title": "Test"},
            skill_name="implement",
            headline="Headline",
            acceptance_criteria=SESSION_ACS_MET,
        )
        assert HEADING not in report

    def test_level_three_impact_heading_is_not_extracted(self):
        work_item = {
            "id": ITEM,
            "title": "Test",
            "description": "### Impact\n\nTemplate placeholder.\n",
        }
        report = rr.render_report_from_workitem(
            work_item=work_item,
            skill_name="implement",
            headline="Headline",
            acceptance_criteria=SESSION_ACS_MET,
        )
        assert HEADING not in report
        assert "Template placeholder." not in report

    def test_longer_heading_word_is_not_extracted(self):
        work_item = {
            "id": ITEM,
            "title": "Test",
            "description": "## Impactful changes\n\nNot the convention.\n",
        }
        report = rr.render_report_from_workitem(
            work_item=work_item,
            skill_name="implement",
            headline="Headline",
            acceptance_criteria=SESSION_ACS_MET,
        )
        assert HEADING not in report

    def test_empty_impact_section_omits_heading(self):
        work_item = {
            "id": ITEM,
            "title": "Test",
            "description": "## Impact\n\n## Acceptance Criteria\n\n- one\n",
        }
        report = rr.render_report_from_workitem(
            work_item=work_item,
            skill_name="implement",
            headline="Headline",
            acceptance_criteria=SESSION_ACS_MET,
        )
        assert HEADING not in report

    def test_extract_impact_section_helper_returns_body(self):
        description = "## Impact\n\nLine one and line two.\n"
        assert rr.extract_impact_section(description) == "Line one and line two."

    def test_extract_impact_section_helper_handles_non_string(self):
        assert rr.extract_impact_section(None) == ""
        assert rr.extract_impact_section(42) == ""


class TestRenderFromWlFallback:
    def test_render_from_wl_uses_impact_fallback(self):
        envelope = _envelope("## Impact\n\nFrom the work item description.\n")
        with mock.patch.object(
            rr.subprocess, "run", return_value=_completed_process(envelope)
        ):
            report = rr.render_from_wl(
                skill_name="implement",
                work_item_id=ITEM,
                headline="Headline",
                acceptance_criteria=SESSION_ACS_MET,
            )
        assert HEADING in report
        assert "From the work item description." in _section(report)

    def test_render_from_wl_forwards_explicit_argument(self):
        with mock.patch.object(
            rr.subprocess, "run",
            return_value=_completed_process(_envelope("## Impact\n\nFallback.\n")),
        ):
            report = rr.render_from_wl(
                skill_name="implement",
                work_item_id=ITEM,
                headline="Headline",
                acceptance_criteria=SESSION_ACS_MET,
                user_facing_changes="Explicit from caller.",
            )
        body = _section(report)
        assert "Explicit from caller." in body
        assert "Fallback." not in body


# ===========================================================================
# Advisory: verdict / pane independence
# ===========================================================================


class TestVerdictIndependence:
    def test_all_met_still_ready_to_ship(self):
        report = _render(
            user_facing_changes="Users see X.", session_acs=SESSION_ACS_MET
        )
        assert "\u2705 Ready to ship" in report

    def test_unmet_ac_still_not_ready_to_ship(self):
        report = _render(
            user_facing_changes="Users see X.", session_acs=SESSION_ACS_UNMET
        )
        assert "\U0001f6ab Not ready to ship" in report

    def test_audit_gate_still_fails_closed(self):
        report = rr.render_report(
            skill_name="audit",
            work_item_id=ITEM,
            title="Test",
            headline="Headline",
            acceptance_criteria=SESSION_ACS_MET,
            metadata={},
            user_facing_changes="Users see X.",
            audit_verdict=None,
        )
        assert "\U0001f6ab Not ready to ship" in report

    def test_pane_status_is_unaffected_by_the_section(self):
        argv = [
            "render_report.py", ITEM, "--skill-name", "implement",
            "--ac", "Renderer extended|tests green|met",
            "--user-facing-changes", "Users see X.",
            "--no-release-claim",
        ]
        pane = mock.patch.object(
            rr, "update_pane_title", return_value={"updated": True}
        )
        with mock.patch.object(rr.sys, "argv", argv), \
                mock.patch.object(
                    rr, "render_from_wl", return_value="# report"
                ), pane as pane_mock, \
                redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()):
            rr.main()
        assert pane_mock.call_args.args[0] == "done"


# ===========================================================================
# CLI
# ===========================================================================


class TestCli:
    def _run_positional(self, extra_argv):
        import render_report as rr_mod  # local alias for readability

        argv = [
            "render_report.py", ITEM, "--skill-name", "implement",
            "--ac", "Renderer extended|tests green|met",
            "--no-release-claim",
            *extra_argv,
        ]
        stderr = io.StringIO()
        with mock.patch.object(rr_mod.sys, "argv", argv), \
                mock.patch.object(
                    rr_mod.subprocess, "run",
                    return_value=_completed_process(
                        _envelope("## Impact\n\nFallback text.\n")
                    ),
                ), \
                mock.patch.object(
                    rr_mod, "update_pane_title", return_value={"updated": False}
                ), \
                redirect_stderr(stderr):
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                rr_mod.main()
        return buffer.getvalue()

    def _run_json(self, extra_argv, description=None):
        argv = [
            "render_report.py", "--json", "--skill-name", "implement",
            "--ac", "Renderer extended|tests green|met",
            "--no-release-claim",
            *extra_argv,
        ]
        with mock.patch.object(rr.sys, "argv", argv), \
                mock.patch.object(
                    rr.sys, "stdin", io.StringIO(_envelope(description))
                ), \
                mock.patch.object(
                    rr, "update_pane_title", return_value={"updated": False}
                ):
            buffer = io.StringIO()
            with redirect_stdout(buffer), redirect_stderr(io.StringIO()):
                rr.main()
        return buffer.getvalue()

    def test_cli_user_facing_changes_argument_renders_section(self):
        output = self._run_positional(
            ["--user-facing-changes", "Explicit CLI text."]
        )
        assert "Explicit CLI text." in _section(output)

    def test_cli_positional_falls_back_to_impact(self):
        output = self._run_positional([])
        assert "Fallback text." in _section(output)

    def test_cli_json_argument_renders_section(self):
        output = self._run_json(
            ["--user-facing-changes", "Explicit JSON text."]
        )
        assert "Explicit JSON text." in _section(output)

    def test_cli_json_falls_back_to_impact(self):
        output = self._run_json(
            [], description="## Impact\n\nJSON fallback text.\n"
        )
        assert "JSON fallback text." in _section(output)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
