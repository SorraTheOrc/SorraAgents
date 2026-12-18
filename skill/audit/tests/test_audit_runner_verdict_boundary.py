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
