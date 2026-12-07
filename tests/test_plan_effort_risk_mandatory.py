"""Tests that skill/plan/SKILL.md enforces the effort/risk step as mandatory.

These tests verify that the /plan skill specification (skill/plan/SKILL.md)
marks step 8 ("Calculate Effort and Risk") as mandatory and cannot be
skipped, states the consequence of skipping, and provides a pre-completion
guard (step 8.1) that must pass before the plan is marked complete. They
also verify the relocated reference documents the same requirement.

Root cause this guards against: agents running the plan skill frequently
skipped step 8, leaving work items without effort/risk estimates and
triggering unnecessary producer approval requests (SA-0MXD6MDZ80052IT4).

Related work item: SA-0MXD6MDZ80052IT4
"""

import re
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PLAN_MD = _REPO_ROOT / "skill" / "plan" / "SKILL.md"
_REFERENCE_MD = _REPO_ROOT / "docs" / "dev" / "plan-skill-reference.md"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def plan_content() -> str:
    """Load skill/plan/SKILL.md content once per module."""
    assert _PLAN_MD.exists(), f"skill/plan/SKILL.md not found at {_PLAN_MD}"
    return _PLAN_MD.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def reference_content() -> str:
    """Load docs/dev/plan-skill-reference.md content once per module."""
    assert _REFERENCE_MD.exists(), (
        f"plan skill reference not found at {_REFERENCE_MD}"
    )
    return _REFERENCE_MD.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


def _find_step_section(content: str, step_label: str) -> str | None:
    """Extract the text of a numbered process step by its leading label.

    The plan skill numbers steps as ``8. Calculate Effort and Risk`` and
    ``8.1. Pre-completion guard``; both are matched by the leading token.
    Returns None if the label is not found.
    """
    pattern = re.compile(rf"^{re.escape(step_label)}", re.MULTILINE)
    match = pattern.search(content)
    if not match:
        return None
    start = match.start()
    rest = content[match.end():]
    # A following numbered step (``N.`` or ``N.M.``) or a level-2 heading
    # ends the section.
    next_step = re.search(r"^(?:##\s|[0-9]+(?:\.[0-9]+)*\.\s)", rest, re.MULTILINE)
    end = match.end() + next_step.start() if next_step else len(content)
    return content[start:end]


# ---------------------------------------------------------------------------
# Tests: SKILL.md step 8 is mandatory and cannot be skipped
# ---------------------------------------------------------------------------


class TestCalculateEffortAndRiskStepIsMandatory:
    """Verify step 8 explicitly marks effort/risk calculation as mandatory."""

    def test_step_8_exists(self, plan_content: str) -> None:
        """Step 8 must exist and name effort and risk."""
        step = _find_step_section(plan_content, "8. Calculate Effort and Risk")
        assert step is not None, (
            "skill/plan/SKILL.md must contain step "
            "'8. Calculate Effort and Risk'"
        )

    def test_step_8_heading_declares_mandatory(self, plan_content: str) -> None:
        """The step 8 heading must declare that the step is mandatory."""
        step = _find_step_section(plan_content, "8. Calculate Effort and Risk")
        assert step is not None
        heading = step.splitlines()[0].lower()
        assert "mandatory" in heading, (
            "Step 8 heading must declare the step mandatory (e.g. "
            "'(agent responsibility; mandatory — cannot skip)'). "
            f"Got: {heading!r}"
        )

    def test_step_8_body_states_mandatory(self, plan_content: str) -> None:
        """The step 8 body must state the step is mandatory / cannot skip."""
        step = _find_step_section(plan_content, "8. Calculate Effort and Risk")
        assert step is not None
        body = step.lower()
        assert "mandatory" in body, "Step 8 body must state the step is mandatory"
        assert "skip" in body, "Step 8 body must address skipping the step"

    def test_step_8_states_consequence_of_skipping(
        self, plan_content: str
    ) -> None:
        """Step 8 must state the consequence of skipping the step."""
        step = _find_step_section(plan_content, "8. Calculate Effort and Risk")
        assert step is not None
        body = step.lower()
        consequence_patterns = [
            r"consequence",
            r"if you (omit|skip)",
            r"without (them|effort)",
            r"approval (requests|request)",
            r"producer approval",
        ]
        assert any(re.search(pat, body) for pat in consequence_patterns), (
            "Step 8 must state the consequence of skipping the effort/risk "
            "evaluation (e.g. unnecessary producer approval requests)."
        )

    def test_step_8_invokes_effort_risk_runner(self, plan_content: str) -> None:
        """Step 8 must tell the agent how to run the effort/risk evaluation."""
        step = _find_step_section(plan_content, "8. Calculate Effort and Risk")
        assert step is not None
        assert re.search(r"check-effort-risk|effort_and_risk", step), (
            "Step 8 must reference the check-effort-risk command or the "
            "effort_and_risk skill so the agent knows how to run it."
        )


# ---------------------------------------------------------------------------
# Tests: pre-completion guard (step 8.1)
# ---------------------------------------------------------------------------


class TestPreCompletionGuard:
    """Verify step 8.1 gates Finishing on effort/risk being present."""

    def test_guard_step_exists(self, plan_content: str) -> None:
        """Step 8.1 (pre-completion guard) must exist."""
        step = _find_step_section(plan_content, "8.1. Pre-completion guard")
        assert step is not None, (
            "skill/plan/SKILL.md must contain step "
            "'8.1. Pre-completion guard'"
        )

    def test_guard_blocks_finishing(self, plan_content: str) -> None:
        """The guard must block Finishing when effort/risk are missing."""
        step = _find_step_section(plan_content, "8.1. Pre-completion guard")
        assert step is not None
        body = step.lower()
        assert "finish" in body, (
            "The pre-completion guard must reference the Finishing step it "
            "gates."
        )
        assert re.search(r"do not\s+finish|not complete|must return to step 8", body), (
            "The pre-completion guard must instruct the agent not to finish "
            "when effort/risk values are missing."
        )

    def test_guard_requires_valid_values(self, plan_content: str) -> None:
        """The guard must require valid effort.tshirt and risk.level values."""
        step = _find_step_section(plan_content, "8.1. Pre-completion guard")
        assert step is not None
        assert "effort.tshirt" in step and "risk.level" in step, (
            "The pre-completion guard must require valid effort.tshirt and "
            "risk.level values in its output."
        )


# ---------------------------------------------------------------------------
# Tests: reference documentation is consistent
# ---------------------------------------------------------------------------


class TestReferenceDocumentationConsistency:
    """Verify the plan skill reference documents the same mandatory guard."""

    def test_reference_documents_guard_section(
        self, reference_content: str
    ) -> None:
        """The reference must document the pre-completion effort/risk guard."""
        assert re.search(
            r"##\s*Pre-completion effort/risk guard", reference_content
        ), (
            "docs/dev/plan-skill-reference.md must contain a "
            "'Pre-completion effort/risk guard' section."
        )

    def test_reference_cross_references_step_8(
        self, reference_content: str
    ) -> None:
        """The guard reference must cross-reference step 8 and step 8.1."""
        section_match = re.search(
            r"##\s*Pre-completion effort/risk guard.*?(?=\n##\s|\Z)",
            reference_content,
            re.DOTALL,
        )
        assert section_match is not None
        section = section_match.group(0)
        assert "step 8" in section.lower(), (
            "The guard reference must cross-reference step 8 (the mandatory "
            "effort/risk calculation)."
        )
        assert "step 8.1" in section.lower(), (
            "The guard reference must identify itself as step 8.1."
        )

    def test_reference_requires_effort_risk(self, reference_content: str) -> None:
        """The guard reference must state effort/risk must be present."""
        section_match = re.search(
            r"##\s*Pre-completion effort/risk guard.*?(?=\n##\s|\Z)",
            reference_content,
            re.DOTALL,
        )
        assert section_match is not None
        section = section_match.group(0)
        assert "effort.tshirt" in section and "risk.level" in section, (
            "The guard reference must require valid effort.tshirt and "
            "risk.level values."
        )
