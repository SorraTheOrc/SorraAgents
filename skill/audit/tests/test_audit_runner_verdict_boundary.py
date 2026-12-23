"""Verdict-boundary prompt contract: the shared `partial`-vs-`adjusted` rule.

WL-0MXMRGS3H001LA66 (AC1 of WL-0MXMGGPZC009V7RS).

The audit label sits on a pass/fail boundary: ``partial`` blocks closure,
``adjusted`` does not. The rule that separates them must be stated once, in
the shared constant ``audit_runner._VERDICT_BOUNDARY_RULE``, and interpolated
at every prompt site that elicits a verdict — both phases — plus the audit
skill doc, so a future edit cannot silently drop it from one phase.

The contract pinned here:

- the rule is present at all four ``audit_runner.py`` prompt sites (phase-1
  batch, phase-1 child screen, phase-2 batch, phase-2 parent) and at the
  phase-1 parent screen, and is stated in ``skill/audit/SKILL.md``
  § Report format → Verdict guidance;
- the rule states both directions: a literal requirement that is unmet while
  the underlying intent survives is ``partial``; ``adjusted`` is permitted
  only with an explicit variance justification that is not a restatement of
  the evidence.

Every assertion matches on the shared constant's text (interpolation), never
on duplicated prose, so rewording the rule needs no test edit. The module
fails before the constant exists and passes unchanged once the sites
interpolate it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.test_audit_runner_phase1 import (
    _make_phase1_runner,
    _phase1_child,
)

SKILL_MD = REPO_ROOT / "skill" / "audit" / "SKILL.md"

_ISSUE = {
    "id": "TEST-1",
    "title": "Test item",
    "description": "## Acceptance Criteria\n1. AC one\n",
}


def _rule() -> str:
    """The shared boundary-rule fragment (fails until the constant exists)."""
    return audit_runner._VERDICT_BOUNDARY_RULE


def _rule_directions() -> tuple[str, str]:
    """The two directional clauses the fragment must state."""
    return (
        audit_runner._VERDICT_BOUNDARY_RULE_PARTIAL,
        audit_runner._VERDICT_BOUNDARY_RULE_ADJUSTED,
    )


def _verdict_guidance_section() -> str:
    """Return the ``### Verdict guidance`` section of ``skill/audit/SKILL.md``."""
    lines = SKILL_MD.read_text().splitlines()
    start = next(
        i for i, line in enumerate(lines) if line.strip() == "### Verdict guidance"
    )
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("#"):
            end = i
            break
    return "\n".join(lines[start:end])


def _variance_decisions_section() -> str:
    """Return the ``## Variance Decisions`` section of ``skill/audit/SKILL.md``."""
    lines = SKILL_MD.read_text().splitlines()
    start = next(
        i for i, line in enumerate(lines)
        if line.strip() == "## Variance Decisions"
    )
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("## "):
            end = i
            break
    return "\n".join(lines[start:end])


def _skill_md_verdict_changes_section() -> str:
    """Return the ``## Verdict Changes vs Previous Audit`` section of SKILL.md."""
    lines = SKILL_MD.read_text().splitlines()
    start = next(
        i for i, line in enumerate(lines)
        if line.strip() == "## Verdict Changes vs Previous Audit"
    )
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("## "):
            end = i
            break
    return "\n".join(lines[start:end])


def _capture_phase1_batch_prompt() -> str:
    """Build the phase-1 batch prompt via the production helper and return it."""
    prompts: list[str] = []
    pending = [(0, _phase1_child(1))]

    def _fake_call(issue_id, context, prompt, **kwargs):
        prompts.append(prompt)
        return {"extracted_text": json.dumps([
            {"child": 0, "index": 0, "verdict": "met", "evidence": "f.py:1"},
        ])}

    runner, _audit_shows = _make_phase1_runner([])
    with mock.patch.object(
        audit_runner, "_call_pi_and_maybe_log", side_effect=_fake_call,
    ):
        audit_runner._phase1_review_children_batched(
            pending, "test-model", "test-model", "pi", None, None,
            runner, lambda *a: None,
        )
    assert len(prompts) == 1, "one phase-1 batch call expected"
    return prompts[0]


def _capture_phase1_child_prompt() -> str:
    """Build the phase-1 child-screen prompt via the production helper."""
    prompts: list[str] = []
    batch = [{"index": 0, "verdict": "met", "evidence": "f.py:1"}]

    def _fake_screen(issue_id, context, prompt, model, pi_bin, debug_log,
                     timeout, ac_fallback_used, on_runtime_error,
                     failure_label, child_screen=False, parent_screen=False,
                     enable_tools=True, priority=None):
        prompts.append(prompt)
        return (
            {"verdict": "met", "evidence": "", "extracted_text": json.dumps(batch)},
            batch,
            json.dumps(batch),
        )

    runner, _audit_shows = _make_phase1_runner([_phase1_child(1)])
    with mock.patch.object(
        audit_runner, "_call_phase1_screen", side_effect=_fake_screen,
    ), mock.patch.object(
        audit_runner, "_build_file_scope_manifest", return_value="manifest",
    ):
        audit_runner._phase1_review_child_acs(
            0, _phase1_child(1), "test-model", "test-model", "pi", None, None,
            runner, lambda *a, **k: None,
        )
    assert len(prompts) == 1, "one phase-1 child-screen call expected"
    return prompts[0]


def _capture_phase1_parent_prompt() -> str:
    """Build the phase-1 parent-screen prompt via the production helper."""
    prompts: list[str] = []
    batch = [{"index": 0, "verdict": "met", "evidence": "f.py:1"}]

    def _fake_screen(issue_id, context, prompt, model, pi_bin, debug_log,
                     timeout, ac_fallback_used, on_runtime_error,
                     failure_label, child_screen=False, parent_screen=False,
                     enable_tools=True, priority=None):
        if context == "parent":
            prompts.append(prompt)
        return (
            {"verdict": "met", "evidence": "", "extracted_text": json.dumps(batch)},
            batch,
            json.dumps(batch),
        )

    ctx = _make_ctx()
    with mock.patch.object(
        audit_runner, "_call_phase1_screen", side_effect=_fake_screen,
    ), mock.patch.object(
        audit_runner, "_build_file_scope_manifest", return_value="manifest",
    ), mock.patch.object(
        audit_runner, "_validate_file_scope_manifest", return_value=None,
    ), mock.patch.object(
        audit_runner, "_resolve_touched_files", return_value=[],
    ):
        audit_runner._phase1_parent_screening(ctx)
    assert len(prompts) == 1, "one phase-1 parent-screen call expected"
    return prompts[0]


def _capture_phase2_batch_prompt() -> str:
    """Build the phase-2 batch prompt via the production helper."""
    prompts: list[str] = []

    def _fake_call(issue_id, context, prompt, **kwargs):
        if context == "phase2_batch":
            prompts.append(prompt)
        return {"extracted_text": "[]"}

    ac_results = [{"text": "AC one", "verdict": "partial", "evidence": "f.py:1"}]
    child = {
        "id": "CHILD-1", "title": "Child", "status": "in_progress",
        "stage": "in_progress",
        "ac_results": [
            {"text": "CAC1", "verdict": "partial", "evidence": "f.py:1"},
        ],
    }
    with mock.patch.object(
        audit_runner, "_call_pi_and_maybe_log", side_effect=_fake_call,
    ), mock.patch.object(
        audit_runner, "_build_file_scope_manifest", return_value="manifest",
    ):
        audit_runner._run_batch_phase2(
            _ISSUE, ac_results, [(0, child)], [child],
            "test-model", "pi", None, None, mock.MagicMock(),
        )
    assert len(prompts) == 1, "one phase-2 batch call expected"
    return prompts[0]


def _capture_phase2_parent_prompt() -> str:
    """Build the phase-2 parent deep-analysis prompt via the production helper."""
    prompts: list[str] = []

    def _fake_call(issue_id, context, prompt, **kwargs):
        if context == "phase2_deep":
            prompts.append(prompt)
        return {"extracted_text": "[]"}

    ac_results = [{"text": "AC one", "verdict": "partial", "evidence": "f.py:1"}]
    with mock.patch.object(
        audit_runner, "_call_pi_and_maybe_log", side_effect=_fake_call,
    ), mock.patch.object(
        audit_runner, "_build_file_scope_manifest", return_value="manifest",
    ), mock.patch.object(
        audit_runner, "_validate_file_scope_manifest", return_value=None,
    ), mock.patch.object(
        audit_runner, "_resolve_touched_files", return_value=[],
    ):
        audit_runner._run_phase2_deep_analysis(
            _ISSUE, ac_results, [], "test-model", runner=mock.MagicMock(),
            owning_root=Path("."),
        )
    assert len(prompts) == 1, "one phase-2 parent call expected"
    return prompts[0]


def _make_ctx() -> audit_runner._AuditContext:
    """A minimal ``_AuditContext`` for the phase-1 parent-screen test."""
    runner = mock.MagicMock()
    runner.side_effect = None
    ctx = audit_runner._AuditContext(
        issue_id="TEST-1", persist=False, timeout=None,
        parent_timeout=None, pi_bin="pi", model=None, model_source="local",
        runner=runner, json_mode=False, debug_log=None, force=False,
        worklog_dir=None, batch_phase2=False, green_run=None,
        audit_children=False, max_child_audits=None, run_tests=False,
    )
    ctx.acs = ["AC one"]
    ctx.work_item = dict(_ISSUE)
    ctx.ac_results = []
    ctx.owning_root = "."
    ctx.resolved_model = "test-model"
    ctx.resolved_phase1_model = "test-model"
    return ctx


class TestSharedRuleStatesBothDirections:
    """The fragment itself must state both sides of the boundary."""

    def test_rule_is_a_non_empty_fragment_stating_both_verdicts(self):
        rule = _rule()
        assert isinstance(rule, str) and rule.strip()
        assert "partial" in rule
        assert "adjusted" in rule

    def test_rule_states_both_directions(self):
        rule = _rule()
        partial_clause, adjusted_clause = _rule_directions()
        assert partial_clause and adjusted_clause
        assert partial_clause in rule
        assert adjusted_clause in rule
        # The two directions are distinct statements, not one restatement.
        assert partial_clause != adjusted_clause


class TestBoundaryRuleAtPromptSites:
    """AC1: the shared fragment appears in the prompt each site builds."""

    def test_phase1_batch_prompt_carries_boundary_rule(self):
        prompt = _capture_phase1_batch_prompt()
        assert _rule() in prompt

    def test_phase1_child_screen_prompt_carries_boundary_rule(self):
        prompt = _capture_phase1_child_prompt()
        assert _rule() in prompt

    def test_phase1_parent_screen_prompt_carries_boundary_rule(self):
        prompt = _capture_phase1_parent_prompt()
        assert _rule() in prompt

    def test_phase2_batch_prompt_carries_boundary_rule(self):
        prompt = _capture_phase2_batch_prompt()
        assert _rule() in prompt

    def test_phase2_parent_prompt_carries_boundary_rule(self):
        prompt = _capture_phase2_parent_prompt()
        assert _rule() in prompt

    def test_every_site_prompt_carries_both_directions(self):
        partial_clause, adjusted_clause = _rule_directions()
        prompts = {
            "phase1_batch": _capture_phase1_batch_prompt(),
            "phase1_child": _capture_phase1_child_prompt(),
            "phase1_parent": _capture_phase1_parent_prompt(),
            "phase2_batch": _capture_phase2_batch_prompt(),
            "phase2_parent": _capture_phase2_parent_prompt(),
        }
        missing = [
            name for name, prompt in prompts.items()
            if partial_clause not in prompt or adjusted_clause not in prompt
        ]
        assert not missing, (
            "verdict-boundary rule directions missing from prompt site(s): "
            + ", ".join(missing)
        )


class TestSkillMdVerdictGuidanceContract:
    """AC1: SKILL.md § Report format → Verdict guidance states the rule."""

    def test_verdict_guidance_section_states_both_clauses(self):
        section = _verdict_guidance_section()
        partial_clause, adjusted_clause = _rule_directions()
        assert partial_clause in section, (
            "Verdict guidance must state that a literal requirement unmet "
            "while the intent survives is 'partial'"
        )
        assert adjusted_clause in section, (
            "Verdict guidance must state that 'adjusted' requires an explicit "
            "variance justification"
        )

    def test_variance_decisions_section_requires_explicit_justification(self):
        section = _variance_decisions_section()
        assert "explicit variance justification" in section, (
            "Variance Decisions must require an explicit variance justification"
        )
        assert "restatement of the evidence" in section, (
            "Variance Decisions justification must be more than a restatement "
            "of the evidence"
        )


# ===========================================================================
# AC2/AC5 (WL-0MXMRHCD9005J8EH) — unjustified adjusted verdicts downgrade
# ===========================================================================
#
# The pass/fail boundary must not depend on which label the model sampled: an
# `adjusted` verdict with no variance justification (or one that merely
# restates its evidence) assembles as `partial` in both assemblers, and the
# downgrade is visible in the report (`## Variance Decisions` row + AC table
# verdict + `Ready to close:` line).

_PARENT_ISSUE = {
    "id": "TEST-PARENT",
    "title": "Parent test item",
    "description": "## Acceptance Criteria\n1. Support four release channels\n",
}
_CHILD_ITEM = {
    "id": "TEST-CHILD",
    "title": "Child test item",
    "status": "in_review",
    "stage": "in_review",
}
_CRITERION = "Support four release channels"
#: Evidence saying the literal requirement is unmet while the intent survives.
_LITERAL_UNMET_EVIDENCE = (
    "cli.py:10 — only two of the four release channels are implemented, so "
    "the stated requirement is not literally met; the sequenced-release "
    "intent survives."
)
#: A genuine variance justification, distinct from the evidence text.
_GENUINE_JUSTIFICATION = (
    "the two implemented channels ship in paired blocks covering the same "
    "release sequence the criterion intended, accepted as equivalent variance"
)


def _issue_report(ac_results: list[dict]) -> str:
    return audit_runner._assemble_issue_report(
        _PARENT_ISSUE, ac_results, [], model="test-model",
        model_source="local",
    )


def _child_report(ac_results: list[dict]) -> str:
    return audit_runner._assemble_child_audit_report(
        _CHILD_ITEM, ac_results, model="test-model", model_source="local",
    )


def _ac_table_verdict(report: str, criterion: str) -> str:
    """Return the verdict cell of *criterion*'s AC-table row."""
    for line in report.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if len(cells) >= 3 and cells[1] == criterion:
            return cells[2]
    raise AssertionError(f"no AC table row for criterion {criterion!r}")


def _variance_row(report: str, criterion: str) -> str | None:
    """Return *criterion*'s row inside the `## Variance Decisions` table."""
    lines = report.splitlines()
    try:
        start = next(
            i for i, line in enumerate(lines)
            if line.strip() == "## Variance Decisions"
        )
    except StopIteration:
        return None
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        if criterion in line:
            return line
    return None


def _ready_line(report: str) -> str:
    return report.splitlines()[0]


class TestUnjustifiedAdjustedDowngrade:
    """AC2: adjusted without a real justification assembles as partial."""

    def _row(self, **extra) -> dict:
        return {"text": _CRITERION, "verdict": "adjusted", **extra}

    def test_case_a_adjusted_without_justification_is_partial(self):
        report = _issue_report([self._row(evidence="")])

        assert _ac_table_verdict(report, _CRITERION) == "partial"
        variance = _variance_row(report, _CRITERION)
        assert variance is not None, (
            "a downgraded criterion must stay visible in Variance Decisions"
        )
        assert "downgrad" in variance.lower(), variance
        assert _ready_line(report) == "Ready to close: No"

    def test_case_b_justification_restating_evidence_is_partial(self):
        row = self._row(
            evidence=_LITERAL_UNMET_EVIDENCE,
            justification=_LITERAL_UNMET_EVIDENCE,
        )
        report = _issue_report([row])

        assert _ac_table_verdict(report, _CRITERION) == "partial"
        variance = _variance_row(report, _CRITERION)
        assert variance is not None
        assert "downgrad" in variance.lower(), variance
        assert _ready_line(report) == "Ready to close: No"

    def test_case_c_genuine_justification_stays_adjusted(self):
        row = self._row(
            evidence=_LITERAL_UNMET_EVIDENCE,
            justification=_GENUINE_JUSTIFICATION,
        )
        report = _issue_report([row])

        assert _ac_table_verdict(report, _CRITERION) == "adjusted"
        variance = _variance_row(report, _CRITERION)
        assert variance is not None
        assert "downgrad" not in variance.lower(), variance
        assert _GENUINE_JUSTIFICATION in variance
        assert _ready_line(report) == "Ready to close: Yes"

    def test_prompt_sourced_genuine_justification_stays_adjusted(self):
        """A prompt-sourced adjusted verdict (justification in `evidence`)
        stands when its evidence is not a bare citation or criterion echo."""
        report = _issue_report([self._row(evidence=_GENUINE_JUSTIFICATION)])

        assert _ac_table_verdict(report, _CRITERION) == "adjusted"
        assert _ready_line(report) == "Ready to close: Yes"

    def test_case_d_modified_row_without_justification_matches_case_a(self):
        modified = {
            "text": _CRITERION,
            "verdict": "adjusted",
            "evidence": _LITERAL_UNMET_EVIDENCE,
            "table_status": "modified",
            "table_verdict": "adjusted",
            "original_text": "Support four release channels with docs",
            "justification": None,
        }
        modified_report = _issue_report([modified])
        unjustified_report = _issue_report([self._row(evidence="")])

        assert _ac_table_verdict(modified_report, _CRITERION) == "partial"
        assert _ac_table_verdict(modified_report, _CRITERION) == (
            _ac_table_verdict(unjustified_report, _CRITERION)
        )
        assert _ready_line(modified_report) == _ready_line(unjustified_report)
        variance = _variance_row(modified_report, _CRITERION)
        assert variance is not None
        assert "downgrad" in variance.lower(), variance

    def test_modified_row_with_justification_stays_adjusted(self):
        """AC5: a `modified` row keeps its mapping when it has a justification."""
        modified = {
            "text": _CRITERION,
            "verdict": "adjusted",
            "evidence": _LITERAL_UNMET_EVIDENCE,
            "table_status": "modified",
            "table_verdict": "adjusted",
            "original_text": "Support four release channels with docs",
            "justification": "Docs move to the follow-on slice",
        }
        report = _issue_report([modified])

        assert _ac_table_verdict(report, _CRITERION) == "adjusted"
        assert _ready_line(report) == "Ready to close: Yes"


class TestChildAssemblerDowngrade:
    """AC2: the child assembler enforces the same downgrade rule."""

    def test_child_unjustified_adjusted_downgrades_to_partial(self):
        report = _child_report([
            {"text": _CRITERION, "verdict": "adjusted", "evidence": ""},
        ])

        assert _ac_table_verdict(report, _CRITERION) == "partial"
        variance = _variance_row(report, _CRITERION)
        assert variance is not None
        assert "downgrad" in variance.lower(), variance
        assert _ready_line(report) == "Ready to close: No"

    def test_child_genuine_justification_stays_adjusted(self):
        report = _child_report([{
            "text": _CRITERION,
            "verdict": "adjusted",
            "evidence": _LITERAL_UNMET_EVIDENCE,
            "justification": _GENUINE_JUSTIFICATION,
        }])

        assert _ac_table_verdict(report, _CRITERION) == "adjusted"
        assert _ready_line(report) == "Ready to close: Yes"


class TestDowngradeHelperContract:
    """The pure downgrade helper returns marked copies, never mutating input."""

    def test_returns_new_list_and_marks_downgraded_rows(self):
        original = [
            {"text": _CRITERION, "verdict": "adjusted", "evidence": ""},
        ]
        snapshot = [dict(original[0])]

        result = audit_runner._downgrade_unjustified_adjusted(original)

        assert original == snapshot, "the helper must not mutate its input"
        assert result[0]["verdict"] == "partial"
        assert result[0]["downgraded_from"] == "adjusted"

    def test_keeps_met_and_genuine_adjusted_rows_unchanged(self):
        rows = [
            {"text": _CRITERION, "verdict": "met", "evidence": "cli.py:1"},
            {
                "text": _CRITERION,
                "verdict": "adjusted",
                "evidence": _LITERAL_UNMET_EVIDENCE,
                "justification": _GENUINE_JUSTIFICATION,
            },
        ]

        assert audit_runner._downgrade_unjustified_adjusted(rows) == rows

    def test_justification_echoing_criterion_is_downgraded(self):
        """An echo (exact or substring) of the criterion is no variance reason."""
        rows = [
            {
                "text": _CRITERION,
                "verdict": "adjusted",
                "evidence": _LITERAL_UNMET_EVIDENCE,
                "justification": _CRITERION,
            },
            {
                "text": _CRITERION,
                "verdict": "adjusted",
                "evidence": _LITERAL_UNMET_EVIDENCE,
                "justification": "four release channels",
            },
        ]

        result = audit_runner._downgrade_unjustified_adjusted(rows)

        assert [row["verdict"] for row in result] == ["partial", "partial"]
        assert [row["downgraded_from"] for row in result] == [
            "adjusted", "adjusted",
        ]


# ===========================================================================
# WL-0MXMRHM66007C18G (AC2, AC5) — downgrade wired into both assemblers
# ===========================================================================

def _issue_report_with_children(
    ac_results: list[dict], child_results: list[dict],
) -> str:
    return audit_runner._assemble_issue_report(
        _PARENT_ISSUE, ac_results, child_results, model="test-model",
        model_source="local",
    )


def _child_result(verdict: str | None, **ac_extra) -> dict:
    ac = {"text": _CRITERION, "verdict": verdict, "evidence": ""}
    ac.update(ac_extra)
    return {
        "id": "TEST-CHILD",
        "title": "Child test item",
        "status": "in_progress",
        "stage": "in_review",
        "ac_results": [ac],
    }


class TestParentAssemblerChildDowngrade:
    """The parent assembler downgrades child `ac_results` before closure."""

    def test_unjustified_child_adjusted_blocks_parent_closure(self):
        parent_acs = [
            {"text": "Parent AC", "verdict": "met", "evidence": "p.py:1"},
        ]
        child = _child_result(
            "adjusted", justification=None,
            evidence=_LITERAL_UNMET_EVIDENCE,
        )
        report = _issue_report_with_children(parent_acs, [child])

        assert _ready_line(report) == "Ready to close: No"
        variance = _variance_row(report, _CRITERION)
        assert variance is not None
        assert "TEST-CHILD" in variance, variance
        assert "downgrad" in variance.lower(), variance

    def test_genuine_child_justification_keeps_parent_closure_open(self):
        parent_acs = [
            {"text": "Parent AC", "verdict": "met", "evidence": "p.py:1"},
        ]
        child = _child_result(
            "adjusted",
            justification=_GENUINE_JUSTIFICATION,
            evidence=_LITERAL_UNMET_EVIDENCE,
        )
        report = _issue_report_with_children(parent_acs, [child])

        assert _ready_line(report) == "Ready to close: Yes"
        variance = _variance_row(report, _CRITERION)
        assert variance is not None
        assert "downgrad" not in variance.lower(), variance
        assert _GENUINE_JUSTIFICATION in variance

    def test_parent_report_does_not_mutate_child_ac_results(self):
        parent_acs = [
            {"text": "Parent AC", "verdict": "met", "evidence": "p.py:1"},
        ]
        child = _child_result("adjusted", justification=None, evidence="")
        snapshot = [dict(child["ac_results"][0])]

        report = _issue_report_with_children(parent_acs, [child])

        assert child["ac_results"] == snapshot, (
            "downgrade must operate on copies, never mutate caller rows"
        )
        assert "downgrad" in (_variance_row(report, _CRITERION) or "").lower()


class TestChildAcResultsHelperContract:
    """`_downgrade_child_ac_results` is pure across nested child rows."""

    def test_returns_copies_with_downgraded_child_rows(self):
        children = [_child_result("adjusted", justification=None, evidence="")]
        snapshot = [
            {**child, "ac_results": [dict(ac) for ac in child["ac_results"]]}
            for child in children
        ]

        result = audit_runner._downgrade_child_ac_results(children)

        assert children == snapshot, "helper must not mutate its input"
        assert result is not children
        assert result[0]["ac_results"][0]["verdict"] == "partial"
        assert result[0]["ac_results"][0]["downgraded_from"] == "adjusted"
        assert children[0]["ac_results"][0]["verdict"] == "adjusted"

    def test_non_dict_child_rows_pass_through_unchanged(self):
        rows = ["not-a-child-dict"]
        result = audit_runner._downgrade_child_ac_results(rows)
        assert result == rows

# ===========================================================================
# WL-0MXMRHS0X007ZZFB (AC6) — documentation matches the shipped downgrade
# ===========================================================================

SKILL_REF = REPO_ROOT / "docs" / "dev" / "audit-skill-reference.md"


class TestDocsDescribeDowngradeReportRow:
    """AC6: the skill doc and reference describe the downgrade evidence."""


    def test_skill_md_variance_decisions_documents_status_and_downgraded_row(self):
        section = _variance_decisions_section()
        assert "| Status |" in section
        assert "downgraded to partial" in section
        assert "no variance justification beyond the evidence" in section
        assert "Acceptance Criteria Status" in section

    def test_reference_doc_documents_predicate_call_sites_and_modified_mapping(self):
        text = " ".join(SKILL_REF.read_text().split())
        assert "_downgrade_unjustified_adjusted" in text
        assert "restates the evidence" in text
        for site in (
            "_assemble_issue_report",
            "_assemble_child_audit_report",
            "_build_issue_json",
        ):
            assert site in text, f"missing downgrade call site {site}"
        assert "modified" in text and "adjusted" in text
        assert "downgraded to `partial`" in text or "downgraded to partial" in text


class TestDocsRecordVerdictBoundaryRule:
    """WL-0MXMRH5YY009UNVP (AC6): reference names the rule's source and sites."""

    def test_reference_doc_names_single_boundary_constant_and_its_clauses(self):
        text = SKILL_REF.read_text()
        for constant in (
            "_VERDICT_BOUNDARY_RULE",
            "_VERDICT_BOUNDARY_RULE_PARTIAL",
            "_VERDICT_BOUNDARY_RULE_ADJUSTED",
        ):
            assert constant in text, f"missing boundary constant {constant}"

    def test_reference_doc_names_all_five_guidance_sites(self):
        text = SKILL_REF.read_text()
        for site in (
            "_phase1_review_children_batched",
            "_phase1_review_child_acs",
            "_phase1_parent_screening",
            "_run_batch_phase2",
            "_run_phase2_deep_analysis",
        ):
            assert site in text, f"missing boundary guidance site {site}"

    def test_reference_doc_points_to_downgrade_and_advisory_diff(self):
        text = " ".join(SKILL_REF.read_text().split())
        assert "_downgrade_unjustified_adjusted" in text
        assert "Verdict changed vs previous audit:" in text
        assert "never changes" in text and "readyToClose" in text


class TestSkillMdDocumentsAdvisoryPreviousAuditDiff:
    """SA-0MXTGNNHQ009QH9M AC2: SKILL.md documents the advisory re-audit diff."""

    def test_skill_md_documents_advisory_diff_line_and_section(self):
        text = " ".join(SKILL_MD.read_text().split())
        assert "Verdict changed vs previous audit:" in text, (
            "SKILL.md must name the advisory stderr line"
        )
        assert "Verdict Changes vs Previous Audit" in text, (
            "SKILL.md must document the report section"
        )
        assert "advisory" in text.lower()
        assert "ready-to-close" in text.lower() or "readyToClose" in text
        assert "forced" in text.lower() and "stale" in text.lower()

    def test_skill_md_states_the_diff_emits_nothing_without_a_usable_audit(self):
        section = _skill_md_verdict_changes_section()
        assert "identical" in section.lower()
        assert "unparsable" in section.lower() or "absent" in section.lower()



# ===========================================================================
# WL-0MXMRHZ2K007LFAL (AC3) — advisory previous-audit verdict diff
# ===========================================================================
#
# A forced/stale re-audit must make a residual verdict flip visible without
# changing the gate: compare current AC verdicts with the stored report's
# table (reusing `_parse_audit_report_acs`), keyed on unchanged criterion
# text, print one `Verdict changed vs previous audit:` line per changed
# criterion on stderr, and record the same difference in a report section.
# Absent/unparsable stored audits and identical verdict sets emit nothing.

_PRIOR_CRITERION = "Support four release channels"
_OTHER_CRITERION = "Document the release sequence"


def _stored_audit_report(*rows: tuple[str, str]) -> str:
    """Build a stored audit report with the canonical AC table."""
    table = "\n".join(
        f"| {i} | {text} | {verdict} | evidence.py:{i} |"
        for i, (text, verdict) in enumerate(rows, 1)
    )
    return (
        "Ready to close: No\n\n"
        "Audit report for work item TEST-PARENT\n\n"
        "## Acceptance Criteria Status\n\n"
        "| # | Criterion | Verdict | Evidence |\n"
        "|---|-----------|---------|----------|\n"
        f"{table}\n"
    )


def _report_with_diff(ac_results: list[dict],
                      prior_verdict_changes: list[dict] | None) -> str:
    return audit_runner._assemble_issue_report(
        _PARENT_ISSUE, ac_results, [], model="test-model",
        model_source="local",
        prior_verdict_changes=prior_verdict_changes,
    )


def _verdict_changes_section(report: str) -> str | None:
    """Return the body of the previous-audit verdict-changes section."""
    lines = report.splitlines()
    try:
        start = next(
            i for i, line in enumerate(lines)
            if line.strip() == "## Verdict Changes vs Previous Audit"
        )
    except StopIteration:
        return None
    body: list[str] = []
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        body.append(line)
    return "\n".join(body)


class TestPreviousAuditVerdictDiffHelper:
    """The pure diff helper compares keyed on unchanged criterion text."""

    def test_reports_changed_verdict_with_before_and_after(self):
        stored = _stored_audit_report(
            (_PRIOR_CRITERION, "met"),
            (_OTHER_CRITERION, "met"),
        )
        current = [
            {"text": _PRIOR_CRITERION, "verdict": "partial",
             "evidence": "cli.py:1"},
            {"text": _OTHER_CRITERION, "verdict": "met",
             "evidence": "docs/release.md:1"},
        ]

        changes = audit_runner._diff_previous_audit_verdicts(current, stored)

        assert changes == [{
            "text": _PRIOR_CRITERION,
            "before": "met",
            "after": "partial",
        }]

    def test_identical_verdict_set_yields_no_changes(self):
        stored = _stored_audit_report((_PRIOR_CRITERION, "met"))
        current = [
            {"text": _PRIOR_CRITERION, "verdict": "met",
             "evidence": "cli.py:1"},
        ]

        assert audit_runner._diff_previous_audit_verdicts(current, stored) == []

    def test_absent_and_unparsable_stored_audit_yields_nothing(self):
        current = [
            {"text": _PRIOR_CRITERION, "verdict": "partial",
             "evidence": "cli.py:1"},
        ]
        for stored in (
            None,
            "",
            "   ",
            "Ready to close: No\nNo acceptance criteria table here.",
            "| # | Criterion | Verdict | Evidence |\n|---|---|---|---|\n",
        ):
            assert audit_runner._diff_previous_audit_verdicts(current, stored) == []

    def test_reworded_criterion_is_skipped_not_reported_as_flip(self):
        stored = _stored_audit_report((_PRIOR_CRITERION, "met"))
        current = [{
            "text": _PRIOR_CRITERION + " with docs",
            "verdict": "partial",
            "evidence": "cli.py:1",
        }]

        assert audit_runner._diff_previous_audit_verdicts(current, stored) == []

    def test_helper_never_mutates_current_rows(self):
        stored = _stored_audit_report((_PRIOR_CRITERION, "met"))
        current = [
            {"text": _PRIOR_CRITERION, "verdict": "partial",
             "evidence": "cli.py:1"},
        ]
        snapshot = [dict(current[0])]

        audit_runner._diff_previous_audit_verdicts(current, stored)

        assert current == snapshot


class TestPreviousAuditVerdictDiffReport:
    """The diff renders a report section and never changes ready-to-close."""

    def test_section_appears_only_when_a_difference_exists(self):
        current = [
            {"text": _PRIOR_CRITERION, "verdict": "partial",
             "evidence": "cli.py:1"},
        ]
        changes = [{
            "text": _PRIOR_CRITERION,
            "before": "met",
            "after": "partial",
        }]

        with_diff = _report_with_diff(current, changes)
        without_diff = _report_with_diff(current, [])

        section = _verdict_changes_section(with_diff)
        assert section is not None
        assert _PRIOR_CRITERION in section
        assert "met" in section and "partial" in section
        assert _verdict_changes_section(without_diff) is None
        assert "## Verdict Changes vs Previous Audit" not in without_diff

    def test_prior_no_current_yes_still_assembles_ready_yes(self, capsys):
        current = [
            {"text": _PRIOR_CRITERION, "verdict": "met",
             "evidence": "cli.py:1"},
        ]
        stored = _stored_audit_report((_PRIOR_CRITERION, "partial"))

        changes = audit_runner._diff_previous_audit_verdicts(current, stored)
        audit_runner._emit_prior_verdict_changes(changes)
        with_diff = _report_with_diff(current, changes)
        err = capsys.readouterr().err

        assert _ready_line(with_diff) == "Ready to close: Yes"
        assert _ready_line(with_diff) == _ready_line(
            _report_with_diff(current, None)
        )
        assert _ac_table_verdict(with_diff, _PRIOR_CRITERION) == "met"
        assert _verdict_changes_section(with_diff) is not None
        assert err.count(audit_runner.VERDICT_CHANGED_PREFIX) == 1

    def test_prior_yes_current_no_still_assembles_ready_no(self, capsys):
        current = [
            {"text": _PRIOR_CRITERION, "verdict": "partial",
             "evidence": "cli.py:1"},
        ]
        stored = _stored_audit_report((_PRIOR_CRITERION, "met"))

        changes = audit_runner._diff_previous_audit_verdicts(current, stored)
        audit_runner._emit_prior_verdict_changes(changes)
        with_diff = _report_with_diff(current, changes)
        err = capsys.readouterr().err

        assert _ready_line(with_diff) == "Ready to close: No"
        assert _ready_line(with_diff) == _ready_line(
            _report_with_diff(current, None)
        )
        assert _ac_table_verdict(with_diff, _PRIOR_CRITERION) == "partial"
        assert _verdict_changes_section(with_diff) is not None
        assert err.count(audit_runner.VERDICT_CHANGED_PREFIX) == 1


class TestPreviousAuditVerdictDiffStderr:
    """Each changed criterion emits exactly one advisory stderr line."""

    def test_emits_exactly_once_per_changed_criterion(self, capsys):
        stored = _stored_audit_report(
            (_PRIOR_CRITERION, "met"),
            (_OTHER_CRITERION, "met"),
        )
        current = [
            {"text": _PRIOR_CRITERION, "verdict": "partial",
             "evidence": "cli.py:1"},
            {"text": _OTHER_CRITERION, "verdict": "unmet",
             "evidence": "docs/release.md:1"},
        ]

        changes = audit_runner._diff_previous_audit_verdicts(current, stored)
        audit_runner._emit_prior_verdict_changes(changes)
        err = capsys.readouterr().err

        lines = [
            line for line in err.splitlines()
            if audit_runner.VERDICT_CHANGED_PREFIX in line
        ]
        assert len(lines) == 2, err
        assert sum(_PRIOR_CRITERION in line for line in lines) == 1
        assert sum(_OTHER_CRITERION in line for line in lines) == 1
        assert all("met -> partial" in line or "met -> unmet" in line
                   for line in lines)

    def test_identical_or_missing_audit_emits_nothing(self, capsys):
        current = [
            {"text": _PRIOR_CRITERION, "verdict": "met",
             "evidence": "cli.py:1"},
        ]
        stored = _stored_audit_report((_PRIOR_CRITERION, "met"))

        for report in (stored, None, "", "unparsable stored audit"):
            changes = audit_runner._diff_previous_audit_verdicts(current, report)
            audit_runner._emit_prior_verdict_changes(changes)

        captured = capsys.readouterr()
        assert captured.err == ""
        assert audit_runner.VERDICT_CHANGED_PREFIX not in captured.out

    def test_summary_preserves_stored_report_text_for_reuse(self):
        stored = _stored_audit_report((_PRIOR_CRITERION, "met"))
        summary = audit_runner._summarise_prior_audit({
            "readyToClose": False,
            "auditedAt": "2026-12-18T00:00:00Z",
            "rawOutput": stored,
        })

        assert summary["rawOutput"] == stored


# ===========================================================================
# WL-0MXMRIAOK0090R8C (AC3) — forced/stale re-audit wiring of the diff
# ===========================================================================
#
# The helper-level tests above pin the pure diff and its report section. These
# drive `_phase_report` with `ctx.prior_audit` as populated by the existing
# `_fetch_prior_audit` / `_check_audit_freshness` path (the forced and stale
# re-audit paths), asserting the real stderr emit + report section and that
# the diff "after" matches the report's post-reconciliation AC verdict.

def _prior_audit_with_report(stored_report: str | None) -> dict:
    return {
        "readyToClose": False,
        "fingerprint": None,
        "fingerprint_schema": None,
        "auditedAt": None,
        "rawOutput": stored_report,
    }


def _phase_report_ctx(ac_results: list[dict], prior_audit: dict | None, *,
                      ac_rows: list[dict] | None = None
                      ) -> audit_runner._AuditContext:
    ctx = _make_ctx()
    ctx.issue_id = "TEST-PARENT"
    ctx.work_item = dict(_PARENT_ISSUE)
    ctx.wi = {"id": "TEST-PARENT", "title": "Parent test item"}
    ctx.owning_root = "."
    ctx.ac_results = ac_results
    ctx.ac_rows = ac_rows or []
    ctx.prior_audit = prior_audit
    return ctx


def _run_phase_report(ctx: audit_runner._AuditContext, capsys):
    with mock.patch.object(
        audit_runner, "_compute_content_fingerprint", return_value="fp",
    ):
        rc = audit_runner._phase_report(ctx)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


class TestPhaseReportPriorVerdictDiff:
    """`_phase_report` consumes ctx.prior_audit without a new store call."""

    def test_forced_reaudit_emits_one_stderr_line_and_report_section(
        self, capsys,
    ):
        stored = _stored_audit_report(
            (_PRIOR_CRITERION, "met"),
            (_OTHER_CRITERION, "met"),
        )
        ctx = _phase_report_ctx(
            [
                {"text": _PRIOR_CRITERION, "verdict": "partial",
                 "evidence": "cli.py:1"},
                {"text": _OTHER_CRITERION, "verdict": "met",
                 "evidence": "docs/release.md:1"},
            ],
            _prior_audit_with_report(stored),
        )

        rc, out, err = _run_phase_report(ctx, capsys)

        assert rc == 0
        lines = [
            line for line in err.splitlines()
            if audit_runner.VERDICT_CHANGED_PREFIX in line
        ]
        assert len(lines) == 1, err
        assert _PRIOR_CRITERION in lines[0]
        assert "met -> partial" in lines[0]
        section = _verdict_changes_section(out)
        assert section is not None, out
        assert "| met | partial |" in section
        assert "Ready to close: No" in out

    def test_diff_never_changes_ready_to_close(self, capsys):
        stored = _stored_audit_report((_PRIOR_CRITERION, "partial"))
        ctx = _phase_report_ctx(
            [{"text": _PRIOR_CRITERION, "verdict": "met",
              "evidence": "cli.py:1"}],
            _prior_audit_with_report(stored),
        )

        rc, out, err = _run_phase_report(ctx, capsys)

        assert rc == 0
        assert "Ready to close: Yes" in out
        assert _verdict_changes_section(out) is not None
        assert audit_runner.VERDICT_CHANGED_PREFIX in err

    def test_missing_or_identical_prior_audit_emits_nothing(self, capsys):
        current_row = {
            "text": _PRIOR_CRITERION, "verdict": "met",
            "evidence": "cli.py:1",
        }
        stored_same = _stored_audit_report((_PRIOR_CRITERION, "met"))
        cases = [
            None,
            _prior_audit_with_report(None),
            _prior_audit_with_report(""),
            _prior_audit_with_report("unparsable stored audit"),
            _prior_audit_with_report(stored_same),
        ]
        for prior in cases:
            ctx = _phase_report_ctx([dict(current_row)], prior)
            rc, out, err = _run_phase_report(ctx, capsys)
            assert rc == 0
            assert audit_runner.VERDICT_CHANGED_PREFIX not in err, err
            assert "## Verdict Changes vs Previous Audit" not in out, out

    def test_diff_after_matches_report_post_reconciliation_verdict(
        self, capsys,
    ):
        """The diff's "after" is the report's AC verdict, not a pre-metadata
        downgrade of an adjusted row whose justification lives in ac_rows."""
        stored = _stored_audit_report((_PRIOR_CRITERION, "met"))
        ctx = _phase_report_ctx(
            [{"text": _PRIOR_CRITERION, "verdict": "adjusted",
              "evidence": "cli.py:10"}],
            _prior_audit_with_report(stored),
            ac_rows=[{
                "text": _PRIOR_CRITERION,
                "status": "modified",
                "justification": _GENUINE_JUSTIFICATION,
            }],
        )

        rc, out, err = _run_phase_report(ctx, capsys)

        assert rc == 0
        assert _ac_table_verdict(out, _PRIOR_CRITERION) == "adjusted"
        section = _verdict_changes_section(out)
        assert section is not None, out
        assert "| met | adjusted |" in section, section
        assert "| met | partial |" not in section
        assert audit_runner.VERDICT_CHANGED_PREFIX in err


# ===========================================================================
# WL-0MXMRIO5Y0087VAW (AC4) — assembler determinism across repeated runs
# ===========================================================================
#
# The whole point of the downgrade and the previous-audit diff is that the
# verdict gate is a pure function of the model output and the evidence: the
# same inputs assembled again (or assembled from the same independent rows in
# another order) must yield the same verdict-bearing report and the same
# ready-to-close value. These tests drive the production assemblers and diff
# helpers directly, reusing the downgrade and diff fixtures above — no
# re-implementation and no wall-clock or ordering inputs.

#: Assemblies per determinism assertion. Two is the minimum the AC names;
#: three avoids passing by luck on a single repeated call.
_DETERMINISM_RUNS = 3

_MET_CRITERION = "Keep the CLI flags stable"


def _determinism_ac_results() -> list[dict]:
    """Mixed downgrade fixtures: met, genuine adjusted, unjustified adjusted."""
    return [
        {
            "text": _MET_CRITERION,
            "verdict": "met",
            "evidence": "cli.py:1",
        },
        {
            "text": _CRITERION,
            "verdict": "adjusted",
            "evidence": _LITERAL_UNMET_EVIDENCE,
            "justification": _GENUINE_JUSTIFICATION,
        },
        {
            "text": _OTHER_CRITERION,
            "verdict": "adjusted",
            "evidence": _LITERAL_UNMET_EVIDENCE,
            "justification": "",
        },
    ]


def _assemble_repeatedly(assemble, runs: int = _DETERMINISM_RUNS) -> list[str]:
    """Assemble the same inputs *runs* times and return every report body."""
    return [assemble() for _ in range(runs)]


def _section(report: str, heading: str) -> str | None:
    """Return the *heading* section of *report*, stopping at the next heading."""
    lines = report.splitlines()
    try:
        start = next(
            i for i, line in enumerate(lines) if line.strip() == heading
        )
    except StopIteration:
        return None
    body = [lines[start]]
    for line in lines[start + 1:]:
        if line.startswith("## "):
            break
        body.append(line)
    return "\n".join(body)


def _verdict_bearing_report_view(report: str) -> str:
    """Return the verdict-bearing parts of *report* in document order.

    Used where the stream around the report carries per-run metadata (such as
    the ``_phase_report`` reliability summary) that is deliberately not part of
    the determinism contract.
    """
    parts = [_ready_line(report)]
    for heading in (
        "## Acceptance Criteria Status",
        "## Variance Decisions",
        "## Verdict Changes vs Previous Audit",
    ):
        section = _section(report, heading)
        if section is not None:
            parts.append(section)
    return "\n\n".join(parts)


def _variance_status_and_justification(row: str | None) -> str:
    """Return a variance row's order-independent cells (status + justification)."""
    assert row is not None, "expected a Variance Decisions row"
    cells = [cell.strip() for cell in row.strip().strip("|").split("|")]
    # | # | Source | Criterion | Status | Justification |
    return " | ".join(cells[3:])


class TestAssemblerDeterminism:
    """AC4: repeated assembly from the same model output is byte-identical."""

    def test_issue_assembly_repeated_is_byte_identical(self):
        ac_results = _determinism_ac_results()
        child = _child_result(
            "adjusted", justification=None, evidence=_LITERAL_UNMET_EVIDENCE,
        )

        bodies = _assemble_repeatedly(
            lambda: _issue_report_with_children(
                [dict(r) for r in ac_results],
                [{**child, "ac_results": [dict(a) for a in child["ac_results"]]}],
            )
        )

        assert all(body == bodies[0] for body in bodies[1:]), (
            "repeated assembly of the same inputs must be byte-identical"
        )
        assert _ready_line(bodies[0]) == "Ready to close: No"

    def test_child_assembly_repeated_is_byte_identical(self):
        bodies = _assemble_repeatedly(
            lambda: _child_report(
                [dict(r) for r in _determinism_ac_results()],
            )
        )

        assert all(body == bodies[0] for body in bodies[1:]), (
            "repeated child assembly of the same inputs must be byte-identical"
        )
        assert _ready_line(bodies[0]) == "Ready to close: No"

    def test_issue_assembly_with_previous_audit_diff_is_byte_identical(self):
        stored = _stored_audit_report((_PRIOR_CRITERION, "met"))
        current = [{
            "text": _PRIOR_CRITERION, "verdict": "partial",
            "evidence": "cli.py:1",
        }]
        changes = audit_runner._diff_previous_audit_verdicts(current, stored)
        assert len(changes) == 1

        bodies = _assemble_repeatedly(
            lambda: _report_with_diff(
                [dict(r) for r in current], [dict(c) for c in changes],
            )
        )

        assert all(body == bodies[0] for body in bodies[1:])
        assert _ready_line(bodies[0]) == "Ready to close: No"
        section = _verdict_changes_section(bodies[0])
        assert section is not None
        assert all(
            _verdict_changes_section(body) == section for body in bodies[1:]
        )

    def test_adjusted_without_justification_is_partial_on_every_run(self):
        for _ in range(_DETERMINISM_RUNS):
            issue_report = _issue_report([
                {"text": _CRITERION, "verdict": "adjusted", "evidence": ""},
            ])
            assert _ac_table_verdict(issue_report, _CRITERION) == "partial"
            variance = _variance_row(issue_report, _CRITERION)
            assert variance is not None
            assert "downgrad" in variance.lower(), variance
            assert _ready_line(issue_report) == "Ready to close: No"

            child_report = _child_report([
                {"text": _CRITERION, "verdict": "adjusted", "evidence": ""},
            ])
            assert _ac_table_verdict(child_report, _CRITERION) == "partial"
            assert _ready_line(child_report) == "Ready to close: No"

    def test_reverse_element_order_keeps_order_independent_verdicts(self):
        rows = _determinism_ac_results()

        forward = _issue_report([dict(r) for r in rows])
        backward = _issue_report([dict(r) for r in reversed(rows)])

        for row in rows:
            assert _ac_table_verdict(backward, row["text"]) == (
                _ac_table_verdict(forward, row["text"])
            )
        assert _ready_line(backward) == _ready_line(forward)
        assert _ready_line(forward) == "Ready to close: No"

        for criterion in (_CRITERION, _OTHER_CRITERION):
            assert _variance_status_and_justification(
                _variance_row(backward, criterion)
            ) == _variance_status_and_justification(
                _variance_row(forward, criterion)
            )
        assert _variance_status_and_justification(
            _variance_row(forward, _CRITERION)
        ).startswith("adjusted |")
        assert _variance_status_and_justification(
            _variance_row(forward, _OTHER_CRITERION)
        ).startswith("downgraded to partial |")

    def test_reverse_element_order_diff_yields_same_change_set(self):
        stored_rows = [(_PRIOR_CRITERION, "met"), (_OTHER_CRITERION, "met")]
        current_rows = [
            {"text": _PRIOR_CRITERION, "verdict": "partial",
             "evidence": "cli.py:1"},
            {"text": _OTHER_CRITERION, "verdict": "unmet",
             "evidence": "docs/release.md:1"},
        ]

        forward = audit_runner._diff_previous_audit_verdicts(
            [dict(r) for r in current_rows],
            _stored_audit_report(*stored_rows),
        )
        backward = audit_runner._diff_previous_audit_verdicts(
            [dict(r) for r in reversed(current_rows)],
            _stored_audit_report(*reversed(stored_rows)),
        )

        def _key(change: dict) -> tuple[str, str, str]:
            return (change["text"], change["before"], change["after"])

        assert len(forward) == len(backward) == 2
        assert sorted(forward, key=_key) == sorted(backward, key=_key)

    def test_previous_audit_diff_emits_exactly_one_stderr_line_per_run(
        self, capsys,
    ):
        stored = _stored_audit_report(
            (_PRIOR_CRITERION, "met"),
            (_OTHER_CRITERION, "met"),
        )
        ac_results = [
            {"text": _PRIOR_CRITERION, "verdict": "partial",
             "evidence": "cli.py:1"},
            {"text": _OTHER_CRITERION, "verdict": "met",
             "evidence": "docs/release.md:1"},
        ]

        emitted: list[str] = []
        views: list[str] = []
        for _ in range(_DETERMINISM_RUNS):
            ctx = _phase_report_ctx(
                [dict(r) for r in ac_results],
                _prior_audit_with_report(stored),
            )
            rc, out, err = _run_phase_report(ctx, capsys)

            assert rc == 0
            lines = [
                line for line in err.splitlines()
                if audit_runner.VERDICT_CHANGED_PREFIX in line
            ]
            assert len(lines) == 1, err
            assert _PRIOR_CRITERION in lines[0]
            assert "met -> partial" in lines[0]
            assert _ready_line(out) == "Ready to close: No"
            assert _verdict_changes_section(out) is not None

            emitted.append(lines[0])
            views.append(_verdict_bearing_report_view(out))

        assert len(set(emitted)) == 1
        assert all(view == views[0] for view in views[1:])
