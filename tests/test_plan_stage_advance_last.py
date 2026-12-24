"""Regression tests: the coverage gate never advances; the skill advances last.

Parent: SA-0MXN2QBHJ0095ODO (only advance the stage once the current work is
fully complete) — slice SA-0MXN5Y46N007SN78.

The AC coverage review is a **pure gate** (AC2): it records its verdict and
performs no stage write on any path. The plan and intake skills read that
verdict and advance the stage themselves as the session's **last** work-item
mutation (AC1/AC3): children -> effort/risk -> "Planning Complete" comment ->
advance. ``_ordering_violations`` is the ordering check; a mutation found after
the stage advance fails it, and a stage write at the gate (before the planning
work) fails it too.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PLAN_MD = _REPO_ROOT / "skill" / "plan" / "SKILL.md"
_INTAKE_MD = _REPO_ROOT / "skill" / "intake" / "SKILL.md"
_REFERENCE_MD = _REPO_ROOT / "docs" / "dev" / "plan-skill-reference.md"

_PLAN_ADVANCE = 'stage="plan_complete"'
_INTAKE_ADVANCE = 'stage="intake_complete"'

#: Work-item mutations that must never follow the stage advance.
_MUTATION_TOKENS = (
    "wl create",
    "wl dep add",
    "wl comment add",
    "check-effort-risk",
    "Planning Complete",
    "apply_coverage_review",
)


def _workflow_body(content: str) -> str:
    """Return only the workflow steps, not the trailing reference blocks."""
    for marker in ("\n## Bundled Resources", "\n## Final step"):
        if marker in content:
            content = content.split(marker, 1)[0]
    return content


def _ordering_violations(
    content: str, advance: str = _PLAN_ADVANCE
) -> list[str]:
    """Return mutation tokens that appear *after* the last stage advance.

    The last advance is the session's terminal mutation. Anything that mutates
    the item — a created child, a dependency, an estimate, a comment, or a
    second coverage review — after it means the item became dispatchable
    before the planning work was finished.
    """
    content = _workflow_body(content)
    advance_at = content.rfind(advance)
    if advance_at < 0:
        raise AssertionError(f"no {advance!r} in the workflow document")
    tail = content[advance_at + len(advance):]
    return [token for token in _MUTATION_TOKENS if token in tail]


def _section(content: str, start_marker: str) -> str:
    """Extract text from *start_marker* to the next same-level heading."""
    start = content.index(start_marker)
    level = len(start_marker) - len(start_marker.lstrip("#"))
    rest = content[start + len(start_marker):]
    if level:
        heading = re.compile(rf"^#{{1,{level}}}\s", re.MULTILINE)
        match = heading.search(rest)
        return content[start:start + len(start_marker) + (
            match.start() if match else len(rest)
        )]
    # A numbered step marker: stop at the next numbered step or level-2 heading.
    next_step = re.search(r"^(?:##\s|[0-9]+(?:\.[0-9]+)*\.\s)", rest, re.MULTILINE)
    return content[start:start + len(start_marker) + (
        next_step.start() if next_step else len(rest)
    )]


class TestCoverageGateIsVerdictOnlyInDocs:
    """The skills call the gate without a stage target (AC2/AC5)."""

    def test_plan_skill_does_not_pass_target_stage(self) -> None:
        content = _PLAN_MD.read_text(encoding="utf-8")
        assert "apply_coverage_review(<work-item-id>)" in content
        assert "target_stage=" not in content

    def test_intake_skill_does_not_pass_target_stage(self) -> None:
        content = _INTAKE_MD.read_text(encoding="utf-8")
        assert "apply_coverage_review(<work-item-id>)" in content
        assert "target_stage=" not in content

    def test_plan_gate_step_carries_no_stage_write(self) -> None:
        content = _PLAN_MD.read_text(encoding="utf-8")
        gate = _section(content, "**AC coverage review (final step")
        assert _PLAN_ADVANCE not in gate

    def test_reference_documents_the_pure_gate_and_advance_last_rule(self) -> None:
        content = _REFERENCE_MD.read_text(encoding="utf-8")
        assert re.search(r"pure gate", content, re.IGNORECASE)
        section = content[
            content.index("## AC coverage review: a pure gate"):
        ]
        assert "last" in section.lower()
        assert "advance" in section.lower()


class TestPlanAdvanceIsTheLastMutation:
    """Plan creates children, records estimates and comments before advancing."""

    def test_no_mutation_follows_the_stage_advance(self) -> None:
        content = _PLAN_MD.read_text(encoding="utf-8")
        assert _ordering_violations(content) == []

    def test_planning_work_precedes_the_stage_advance(self) -> None:
        content = _PLAN_MD.read_text(encoding="utf-8")
        gate = content.index("AC coverage review (final step")
        children = content.index("7. Update work items")
        effort = content.index("8. Calculate Effort and Risk")
        comment = content.index("Planning Complete.")
        advance = content.rfind(_PLAN_ADVANCE)
        assert gate < children < effort < comment < advance

    def test_stage_advance_is_not_in_the_update_work_items_step(self) -> None:
        content = _PLAN_MD.read_text(encoding="utf-8")
        step = _section(content, "7. Update work items")
        assert _PLAN_ADVANCE not in step

    def test_ordering_check_fails_when_the_advance_precedes_planning_work(
        self,
    ) -> None:
        """AC3: a stage write at the gate, before the planning work, fails."""
        regressed = (
            "**AC coverage review (final step):**\n"
            "apply_coverage_review(<work-item-id>)\n"
            'StatusLifecycle.update_status(<id>, "open", stage="plan_complete")\n'
            "7. Update work items\n"
            'wl create --title "Child" --parent <id>\n'
            "8. Calculate Effort and Risk\n"
            "check-effort-risk <id>\n"
            'wl comment add <id> --comment "Planning Complete."\n'
        )

        violations = _ordering_violations(regressed)

        assert "wl create" in violations
        assert "check-effort-risk" in violations
        assert "Planning Complete" in violations


class TestIntakeAdvanceIsTheLastMutation:
    """Intake defers its stage advance to Finishing, after effort/risk."""

    def test_no_mutation_follows_the_intake_stage_advance(self) -> None:
        content = _INTAKE_MD.read_text(encoding="utf-8")
        assert _ordering_violations(content, _INTAKE_ADVANCE) == []

    def test_intake_stage_advance_is_in_finishing(self) -> None:
        content = _INTAKE_MD.read_text(encoding="utf-8")
        finishing = _section(content, "### 12. Finishing")
        assert _INTAKE_ADVANCE in finishing

    def test_intake_gate_step_carries_no_stage_write(self) -> None:
        content = _INTAKE_MD.read_text(encoding="utf-8")
        gate = _section(content, "### 9. Update the work item and verify coverage")
        assert "target_stage=" not in gate
        assert "apply_coverage_review(<work-item-id>)" in gate
