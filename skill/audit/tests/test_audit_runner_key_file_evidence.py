"""Prompt-contract: key-file/manifest evidence must not mark behavioural ACs partial.

SA-0MY1K5AP50053DHL AC2: an unchanged listed Key File is not, by itself,
evidence that a behavioural criterion is partial. The rule lives in the shared
constant ``audit_runner._KEY_FILE_EVIDENCE_RULE`` and is interpolated at every
verdict-eliciting audit prompt site and stated in ``skill/audit/SKILL.md``
§ Report format → Verdict guidance, so a future edit cannot drop it from one
phase. Every assertion matches on the constant's text, never duplicated prose.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from audit.scripts import audit_runner  # noqa: E402
from audit.tests.test_audit_runner_verdict_boundary import (  # noqa: E402
    _capture_phase1_batch_prompt,
    _capture_phase1_child_prompt,
    _capture_phase1_parent_prompt,
    _capture_phase2_batch_prompt,
    _capture_phase2_parent_prompt,
)

SKILL_MD = REPO_ROOT / "skill" / "audit" / "SKILL.md"


def _rule() -> str:
    return audit_runner._KEY_FILE_EVIDENCE_RULE


def _verdict_guidance_section() -> str:
    lines = SKILL_MD.read_text(encoding="utf-8").splitlines()
    start = next(
        i for i, line in enumerate(lines) if line.strip() == "### Verdict guidance"
    )
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("#"):
            end = i
            break
    return "\n".join(lines[start:end])


def _capture_phase2_child_prompt() -> str:
    """Build the phase-2 child deep-analysis prompt via the production helper."""
    prompts: list[str] = []

    def _fake_call(issue_id, context, prompt, **kwargs):
        if context.startswith("phase2_child"):
            prompts.append(prompt)
        return {"extracted_text": "[]"}

    child = {
        "id": "CHILD-1",
        "title": "Child",
        "status": "in_progress",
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
        audit_runner._deep_analyze_child(
            0, child, "test-model", "pi", None, None, mock.MagicMock(),
        )
    assert len(prompts) == 1, "one phase-2 child call expected"
    return prompts[0]


class TestSharedKeyFileEvidenceRule:
    """The rule states the behavioural-criterion exception clearly."""

    def test_rule_states_unchanged_file_is_not_partial_alone(self):
        rule = _rule()
        assert isinstance(rule, str) and rule.strip()
        assert "unchanged" in rule.lower()
        assert "partial" in rule
        assert "behavioural" in rule
        assert "scope" in rule


class TestRuleAtPromptSites:
    """The rule appears in the prompt each verdict site builds."""

    def test_phase1_batch_prompt_carries_rule(self):
        assert _rule() in _capture_phase1_batch_prompt()

    def test_phase1_child_screen_prompt_carries_rule(self):
        assert _rule() in _capture_phase1_child_prompt()

    def test_phase1_parent_screen_prompt_carries_rule(self):
        assert _rule() in _capture_phase1_parent_prompt()

    def test_phase2_batch_prompt_carries_rule(self):
        assert _rule() in _capture_phase2_batch_prompt()

    def test_phase2_parent_prompt_carries_rule(self):
        assert _rule() in _capture_phase2_parent_prompt()

    def test_phase2_child_prompt_carries_rule(self):
        assert _rule() in _capture_phase2_child_prompt()


class TestSkillMdVerdictGuidance:
    """SKILL.md Verdict guidance carries the key-file/manifest rule."""

    def test_verdict_guidance_states_unchanged_file_rule(self):
        section = _verdict_guidance_section()
        assert "unchanged" in section.lower()
        assert "partial" in section
        assert "behavioural" in section
        assert "scope" in section
