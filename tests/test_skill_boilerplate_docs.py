"""Tests for the shared skill-boilerplate consolidation (SA-0MWY54QTA0082JQF).

``skill/skill-linter/`` reported 278 near-duplicate sections across
``skill/*/SKILL.md``; 272 of them were the standardized end-of-session report
block repeated per skill. The consolidation moves the shared prose into
``skill/shared/skill-boilerplate.md`` and leaves each skill with only its own
``--skill-name`` and skill-session ``--ac`` lines.

Coverage:

- the shared doc exists and carries the three agreed sections — the report
  rendering template, the tool-output budget reminder and the background-job
  etiquette reminder;
- every skill that renders the standardized report points at the shared doc and
  keeps its final-step section compact, so the duplication cannot creep back;
- the shared doc's pointers resolve to real files on disk;
- the linter no longer reports a near-duplicate finding inside a final-step
  section (the observable acceptance criterion).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skill"
SHARED_DOC = SKILL_DIR / "shared" / "skill-boilerplate.md"

# The linter is not an importable package (hyphenated dir); load its module by
# path, mirroring ``skill/skill-linter/tests/conftest.py``.
_LINTER_SCRIPTS = SKILL_DIR / "skill-linter" / "scripts"
if str(_LINTER_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_LINTER_SCRIPTS))

import lint_skills

FINAL_STEP_HEADER = "## Final step: standardized end-of-session report"
SECTION_RE = re.compile(
    r"(?m)^#{2,3} Final step: standardized end-of-session report.*?(?=^#{1,3} |\Z)",
    re.DOTALL,
)
SHARED_REF = "../shared/skill-boilerplate.md"
#: The report helper documents the renderer-specific flags itself, so its
#: final-step section is legitimately longer than a calling skill's.
MAX_COMPACT_LINES = 12


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _report_rendering_skills() -> list[Path]:
    return [
        path
        for path in sorted(SKILL_DIR.glob("*/SKILL.md"))
        if FINAL_STEP_HEADER in _text(path) or "### Final step" in _text(path)
    ]


class TestSharedDoc:
    def test_shared_doc_exists(self):
        assert SHARED_DOC.is_file(), (
            "skill/shared/skill-boilerplate.md must exist: it is the single "
            "copy of the boilerplate the skills reference"
        )
        assert SHARED_DOC.stat().st_size > 2000, (
            "the shared doc must carry the full report contract, not a stub"
        )

    def test_doc_carries_the_three_agreed_sections(self):
        text = _text(SHARED_DOC)
        for heading in (
            "## Standardized end-of-session report",
            "## Tool-output budget reminder",
            "## Background job etiquette reminder",
        ):
            assert heading in text, f"shared doc is missing the {heading!r} section"

    def test_doc_contains_the_report_rendering_template(self):
        text = _text(SHARED_DOC)
        assert "render_report.py" in text
        assert "--skill-name <skill-name>" in text
        assert "paste it verbatim into" in text

    def test_doc_names_the_delivering_work_items(self):
        text = _text(SHARED_DOC)
        assert "SA-0MWY54QTA0082JQF" in text
        assert "SA-0MWXB2WIY007JGC5" in text

    def test_doc_pointers_resolve_to_real_files(self):
        targets = {
            "tool-output-budget.md": SKILL_DIR / "shared" / "tool-output-budget.md",
            "background-job-etiquette.md": (
                SKILL_DIR / "shared" / "background-job-etiquette.md"
            ),
            "wait_for_job.py": SKILL_DIR / "shared" / "wait_for_job.py",
        }
        text = _text(SHARED_DOC)
        for name, path in targets.items():
            assert name in text, f"shared doc must link {name}"
            assert path.exists(), f"shared doc links a missing file: {path}"


class TestSkillsReferenceTheSharedDoc:
    def test_there_are_report_rendering_skills(self):
        assert len(_report_rendering_skills()) >= 17

    def test_every_final_step_references_the_shared_doc(self):
        for path in _report_rendering_skills():
            assert SHARED_REF in _text(path), (
                f"{path.parent.name}: final step does not reference "
                f"{SHARED_REF}"
            )

    def test_calling_skills_keep_a_compact_final_step(self):
        """The template lives in one shared doc; a calling skill keeps only
        its own ``--skill-name`` and ``--ac`` lines."""
        for path in _report_rendering_skills():
            if path.parent.name == "report":
                continue
            match = SECTION_RE.search(_text(path))
            assert match, f"{path.parent.name}: no final-step section"
            lines = match.group(0).count("\n")
            assert lines <= MAX_COMPACT_LINES, (
                f"{path.parent.name}: final-step section is {lines} lines "
                f"(max {MAX_COMPACT_LINES}); shared prose belongs in "
                "skill/shared/skill-boilerplate.md"
            )

    def test_every_final_step_still_documents_a_met_ac(self):
        for path in _report_rendering_skills():
            match = SECTION_RE.search(_text(path))
            assert match, f"{path.parent.name}: no final-step section"
            acs = re.findall(r'--ac\s+"([^"]+)"', match.group(0))
            assert acs, f"{path.parent.name}: final step documents no --ac"
            assert any(
                value.split("|")[-1].strip().lower() == "met" for value in acs
            ), f"{path.parent.name}: no concrete `met` session AC example"


class TestNearDuplicateCountReduced:
    def test_no_near_duplicate_findings_in_final_step_sections(self):
        """The linter's observable acceptance criterion: the per-skill report
        block is no longer a near-duplicate of every other skill's."""
        documents = {
            str(path.relative_to(REPO_ROOT)): _text(path)
            for path in _report_rendering_skills()
        }
        findings = lint_skills.scan_documents(documents, include_near=True)
        offending = [
            finding
            for finding in findings
            if finding.kind == lint_skills.KIND_NEAR_DUPLICATE
            and any("Final step" in span.text for span in finding.spans)
        ]
        assert offending == [], (
            "near-duplicate final-step sections reappeared: "
            + ", ".join(
                f"{span.path}:{span.start_line}"
                for finding in offending
                for span in finding.spans
            )
        )

    def test_shared_prose_appears_once_per_skill(self):
        """Guard against re-inlining the long shared paragraphs."""
        shared_marker = "Render the canonical end-of-session report (helper:"
        for path in _report_rendering_skills():
            assert shared_marker not in _text(path), (
                f"{path.parent.name}: re-inlined the shared report prose; "
                "reference skill/shared/skill-boilerplate.md instead"
            )
