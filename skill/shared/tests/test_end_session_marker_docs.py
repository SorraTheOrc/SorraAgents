"""Documentation contract for the end-of-session ``</end_session>`` marker.

The end-of-session ordering is a prose contract shared between
``skill/shared/skill-boilerplate.md``, every skill's ``## Final step``
section and the ``docs/dev/`` references. This file pins that:

* the shared boilerplate states one unambiguous ordering — the
  ``<work-item-id>: <one-line summary>`` line precedes ``</end_session>``,
  which is explicitly the very last line of the agent's final message with
  nothing after it;
* every skill ``Final step`` section that instructs pasting the report
  carries the same marker-last rule;
* no documentation file still instructs emitting text after the marker
  (e.g. the old "paste it verbatim ..., then close with `<id>: <summary>`."
  sentence which put the summary last);
* ``render_report.py`` still terminates a terminal report with
  ``</end_session>`` on its own final line.

Related work item: SA-0MXP880D20051J6J
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
_SCRIPTS_ROOT = _SKILLS_ROOT / "report" / "scripts"
for _path in (REPO_ROOT, _SKILLS_ROOT, _SCRIPTS_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

BOILERPLATE_PATH = _SKILLS_ROOT / "shared" / "skill-boilerplate.md"
MARKER = "</end_session>"
MARKER_LAST_PHRASE = "nothing after it"
SUMMARY_LINE = "<work-item-id>: <one-line summary>"

# The contradictory instruction: a sentence ending right after the summary
# line, with no marker-last clause (the old "then close with ..." wording).
_FORBIDDEN_SUMMARY_LAST = re.compile(
    r"then close with:?\s*`?<work-item-id>:\s*<[a-z -]*summary>`?\."
)
# The marker followed by further text in the same sentence.
_FORBIDDEN_TEXT_AFTER_MARKER = re.compile(
    r"</end_session>[^.\n]*\bthen\b"
)

_FINAL_STEP_HEADING = re.compile(r"^#{2,3} Final step", re.MULTILINE)
_NEXT_HEADING = re.compile(r"^#{1,3} ", re.MULTILINE)


def _normalise(text: str) -> str:
    return " ".join(text.split())


def _final_step_sections(skill_md: str) -> list[str]:
    """Return every ``Final step`` section body from a ``SKILL.md`` file."""
    sections = []
    for match in _FINAL_STEP_HEADING.finditer(skill_md):
        start = match.end()
        nxt = _NEXT_HEADING.search(skill_md, start)
        end = nxt.start() if nxt else len(skill_md)
        sections.append(skill_md[start:end])
    return sections


def _doc_files() -> list[Path]:
    roots = [REPO_ROOT / "skill", REPO_ROOT / "docs", REPO_ROOT / "command"]
    files: list[Path] = []
    for root in roots:
        if not root.is_dir():
            continue
        files.extend(sorted(root.rglob("*.md")))
    return files


class TestBoilerplateMarkerRule:
    """AC 1: the shared boilerplate states one unambiguous marker-last ordering."""

    def test_states_summary_before_marker_with_nothing_after(self):
        text = _normalise(BOILERPLATE_PATH.read_text(encoding="utf-8"))
        assert MARKER in text
        assert "very last line" in text
        assert MARKER_LAST_PHRASE in text
        # The summary line is stated first, and the marker-last rule after it.
        summary_idx = text.find(SUMMARY_LINE)
        marker_last_idx = text.find("very last line")
        assert summary_idx != -1, "boilerplate must name the summary line"
        assert summary_idx < marker_last_idx, (
            "boilerplate must place the summary line before the marker-last rule"
        )

    def test_does_not_end_its_instruction_on_the_summary_line(self):
        text = _normalise(BOILERPLATE_PATH.read_text(encoding="utf-8"))
        assert not _FORBIDDEN_SUMMARY_LAST.search(text)


class TestSkillFinalStepSections:
    """AC 2/4: every skill ``Final step`` section carries the marker-last rule."""

    def test_report_pasting_final_steps_state_marker_last(self):
        checked = 0
        for skill_md in sorted((REPO_ROOT / "skill").glob("*/SKILL.md")):
            for section in _final_step_sections(
                skill_md.read_text(encoding="utf-8")
            ):
                if "paste it verbatim" not in _normalise(section):
                    continue
                checked += 1
                text = _normalise(section)
                assert MARKER in text, (
                    f"{skill_md} Final step pastes the report but never "
                    "states the </end_session> marker rule"
                )
                assert "very last line" in text, (
                    f"{skill_md} Final step must state the marker is the "
                    "very last line"
                )
                assert MARKER_LAST_PHRASE in text, (
                    f"{skill_md} Final step must state nothing follows the "
                    "marker"
                )
        assert checked >= 16, (
            f"expected at least 16 report-pasting Final step sections, got {checked}"
        )


class TestNoContradictoryInstructionRemains:
    """AC 2/4: a repo-wide scan finds no instruction placing text after the marker."""

    def test_no_file_ends_instruction_on_summary_without_marker_rule(self):
        offenders = []
        for path in _doc_files():
            text = path.read_text(encoding="utf-8", errors="replace")
            if _FORBIDDEN_SUMMARY_LAST.search(_normalise(text)):
                offenders.append(str(path.relative_to(REPO_ROOT)))
        assert not offenders, (
            "files still instruct closing with the summary line last (no "
            f"</end_session> clause): {offenders}"
        )

    def test_no_file_places_text_after_the_marker(self):
        offenders = []
        for path in _doc_files():
            text = _normalise(path.read_text(encoding="utf-8", errors="replace"))
            if _FORBIDDEN_TEXT_AFTER_MARKER.search(text):
                offenders.append(str(path.relative_to(REPO_ROOT)))
        assert not offenders, (
            f"files instruct text after </end_session>: {offenders}"
        )

    def test_dev_references_pasting_paragraphs_carry_marker_last_rule(self):
        reference = REPO_ROOT / "docs" / "dev" / "implement-skill-reference.md"
        paragraphs = reference.read_text(encoding="utf-8").split("\n\n")
        pasting = [p for p in paragraphs if "paste it verbatim" in _normalise(p)]
        assert pasting, "expected the implement reference to describe pasting"
        for paragraph in pasting:
            text = _normalise(paragraph)
            assert MARKER in text, "reference paragraph omits the marker"
            assert "very last line" in text
            assert MARKER_LAST_PHRASE in text


class TestRendererTerminatesWithMarker:
    """AC 3: render_report.py still ends a terminal report with the marker."""

    def _render(self) -> str:
        from render_report import render_report

        return render_report(
            skill_name="test",
            work_item_id="SA-0TEST0000000001",
            title="Test work item",
            headline="Test headline.",
            acceptance_criteria=[
                ("AC1", "Deliverable", "metric", "met"),
            ],
            metadata={},
            colour=False,
        )

    def test_marker_is_the_final_line_of_a_terminal_report(self):
        report = self._render()
        lines = report.rstrip("\n").splitlines()
        assert lines[-1] == MARKER
