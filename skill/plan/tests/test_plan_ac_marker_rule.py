"""The plan skill's child-creation step writes the parent-AC marker.

The AC coverage reader (``skill/shared/tree_coverage.py``) trusts a child's
``**Covers parent AC:**`` marker line over fuzzy prose similarity. This file
pins the **writer** half (SA-0MXO84YZW002WS4M) in ``skill/plan/SKILL.md`` step 7
(Update work items): every child of a parent with acceptance criteria must
carry the marker, with positions taken from the parent's reviewed AC order
(``run_coverage_review()``'s ``parent_acs``), and the child description template
shown in that step must include it. A child description built from the template
parses with no warnings and drives the reader to ``proceed`` with no generated
stub children, replayed against the live ``WL-0MXM21EC800532WG`` epic fixture.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (str(REPO_ROOT), str(_SKILLS_ROOT)):
    if _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)

from skill.shared.tests.test_tree_coverage import (
    _WL_0MXM21EC800532WG_CHILDREN,
    _WL_0MXM21EC800532WG_PARENT_ACS,
    _WL_0MXM21EC800532WG_PARENT_ID,
    _ac_section,
    _ProseRunner,
)
from skill.shared.tree_coverage import (
    apply_coverage_review,
    parse_parent_ac_markers,
    run_coverage_review,
)

_PLAN_SKILL = _SKILLS_ROOT / "plan" / "SKILL.md"

#: The bold marker label the reader's grammar accepts (contract line form).
_TEMPLATE_LABEL_RE = re.compile(r"^\*\*Covers parent AC:\*\*\s*(.*)$")


def _skill_text() -> str:
    assert _PLAN_SKILL.is_file(), f"plan skill not found at {_PLAN_SKILL}"
    return _PLAN_SKILL.read_text(encoding="utf-8")


def _step_7_section() -> str:
    """Extract the ``7. Update work items`` process step from the skill."""
    text = _skill_text()
    match = re.search(
        r"^7\. Update work items.*?(?=^8\. )",
        text,
        flags=re.DOTALL | re.MULTILINE,
    )
    assert match, "skill/plan/SKILL.md must keep the '7. Update work items' step"
    return match.group(0)


def _template_marker_line() -> str:
    """The marker line from the child-description template in step 7."""
    section = _step_7_section()
    for block in re.findall(r"```markdown\n(.*?)```", section, flags=re.DOTALL):
        for line in block.splitlines():
            stripped = line.strip()
            if _TEMPLATE_LABEL_RE.match(stripped):
                return stripped
    raise AssertionError(
        "step 7's child description template must carry the "
        "'**Covers parent AC:**' marker line"
    )


class TestPlanSkillMarkerRule:
    """AC1: step 7 instructs and templates the marker, pinning the contract."""

    def test_step_7_requires_the_marker_line(self):
        section = _step_7_section()
        assert "**Covers parent AC:**" in section
        assert "<positions>" in section

    def test_step_7_child_description_template_carries_the_marker(self):
        # The marker must be in the template/example shown in the step, not
        # only in prose elsewhere.
        assert _template_marker_line() == "**Covers parent AC:** 1, 4, 6"

    def test_names_the_source_of_positions(self):
        section = _step_7_section()
        assert "run_coverage_review()" in section
        assert "parent_acs" in section
        assert "wl ac show" in section
        assert "table order" in section
        assert "reviewed AC" in section

    def test_child_of_parent_without_acs_omits_the_marker(self):
        section = _step_7_section().lower()
        assert "no" in section and "acceptance criteria" in section
        assert "omit the marker" in section
        assert "never write an empty marker" in section

    def test_replanning_keeps_existing_marker_positions(self):
        section = _step_7_section().lower()
        assert "re-planning" in section or "replanning" in section
        assert "keeps them unchanged" in section
        assert "duplicate the marker line" in section

    def test_no_second_marker_spelling_is_introduced(self):
        # The writer side must not invent a new field or spelling: only the
        # contract's bold marker label appears in the step.
        section = _step_7_section()
        labels = re.findall(r"Covers parent ACs?:", section)
        assert labels, "step 7 must name the marker label"
        assert set(labels) == {"Covers parent AC:"}
        assert "**Covers parent AC:**" in section


class TestTemplateMarkerMatchesReaderContract:
    """AC1/AC2: the template marker parses cleanly and drives a proceed."""

    def test_template_marker_parses_with_no_warnings(self):
        label_match = _TEMPLATE_LABEL_RE.match(_template_marker_line())
        assert label_match, "template marker line must use the contract label"
        parsed = parse_parent_ac_markers(
            _template_marker_line(), ac_count=6
        )
        assert parsed == {"positions": [1, 4, 6], "warnings": []}

    def test_template_marker_drives_review_to_proceed_without_stub_children(
        self,
    ):
        """AC2: fixture replay of the live epic with template-built children."""
        marker_line = _template_marker_line()
        label_match = _TEMPLATE_LABEL_RE.match(marker_line)
        assert label_match
        label = marker_line.split("**")[1]  # "Covers parent AC:" inside bold

        parent_id = _WL_0MXM21EC800532WG_PARENT_ID
        ac_count = len(_WL_0MXM21EC800532WG_PARENT_ACS)
        descriptions = {parent_id: _ac_section(_WL_0MXM21EC800532WG_PARENT_ACS)}
        for child in _WL_0MXM21EC800532WG_CHILDREN:
            child_marker = f"**{label}** {child['marker']}"
            parsed = parse_parent_ac_markers(
                child_marker, ac_count=ac_count
            )
            assert parsed["warnings"] == [], (child["id"], parsed)
            assert parsed["positions"], child["id"]
            descriptions[child["id"]] = (
                f"{child_marker}\n\n" + _ac_section(child["acs"])
            )

        children = [
            {
                "id": child["id"],
                "title": child["title"],
                "status": "completed",
            }
            for child in _WL_0MXM21EC800532WG_CHILDREN
        ]
        review = run_coverage_review(
            parent_id,
            runner=_ProseRunner(descriptions, children={parent_id: children}),
        )
        assert review["recommendation"] == "proceed"

        apply_runner = _ProseRunner(
            descriptions, children={parent_id: children}
        )
        result = apply_coverage_review(parent_id, runner=apply_runner)
        assert result["created_children"] == []
        assert apply_runner.created == []
