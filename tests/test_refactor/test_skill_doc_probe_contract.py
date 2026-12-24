"""Doc-contract tests: linter probe order and skip-reporting contract.

Covers SA-0MXAQVRR4006N2YO (child of SA-0MX93LDD7002TGPO). The probe order
(project-local ``node_modules/.bin/<linter>`` -> ``PATH`` -> unavailable) and
the skip-reporting contract (``linters`` / ``skipped`` sections, reason
vocabulary, and the rule that a skipped linter is never a clean result) ship
in the probe (SA-0MXAQVN96002M843) and report (SA-0MXAQVQJJ004ZT3J) items.

These tests pin the documentation to that shipped behaviour: the ``refactor``
SKILL.md, both ``detection.py`` copies, both ``linter_runner.py`` copies and
``docs/refactor.md``. The reason vocabulary is compared against the shipped
constants, so adding a reason without documenting it fails here.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

from refactor import smell_detection as smell_mod

_SKILL_DOC = REPO_ROOT / "skill" / "refactor" / "SKILL.md"
_REFACTOR_DOC = REPO_ROOT / "docs" / "refactor.md"
_DETECTION_COPIES = (
    REPO_ROOT / "skill" / "code_review" / "scripts" / "detection.py",
    REPO_ROOT / "skill" / "code-review" / "scripts" / "detection.py",
)
_LINTER_RUNNER_COPIES = (
    REPO_ROOT / "skill" / "code_review" / "scripts" / "linter_runner.py",
    REPO_ROOT / "skill" / "code-review" / "scripts" / "linter_runner.py",
)

_SECTION_HEADING = "### Linter probe order and skip reporting"

#: The probe-order sentence every doc that states the order must carry.
_PROBE_ORDER_PHRASE = (
    "project-local `node_modules/.bin/<linter>` → `PATH` → unavailable"
)

#: The four shipped skip reasons the report vocabulary is built from.
_SHIPPED_REASONS = {
    smell_mod.SKIP_LINTER_UNAVAILABLE,
    smell_mod.SKIP_NO_MATCHING_FILES,
    smell_mod.SKIP_CONFIG_MISSING,
    smell_mod.SKIP_LINTER_DISABLED,
}

#: The additive result keys ``probe_linter`` returns.
_PROBE_RESULT_KEYS = ("name", "available", "source", "command", "reason")

#: The three runner-level skip reasons.
_RUNNER_SKIP_REASONS = (
    "linter_unavailable",
    "no_matching_files",
    "config_missing",
)


def _normalise(text: str) -> str:
    return " ".join(text.split())


def _content(path: Path) -> str:
    assert path.exists(), f"File not found: {path}"
    return path.read_text(encoding="utf-8")


def _skill_section() -> str:
    """Body of the probe-order section of ``skill/refactor/SKILL.md``."""
    content = _content(_SKILL_DOC)
    start = content.find(_SECTION_HEADING)
    assert start != -1, f"SKILL.md must contain {_SECTION_HEADING!r}"
    body = content[start + len(_SECTION_HEADING):]
    boundaries = [
        index for marker in ("\n## ", "\n### ") if (index := body.find(marker)) != -1
    ]
    if boundaries:
        body = body[: min(boundaries)]
    return _normalise(body)


def _module_docstring(path: Path) -> str:
    tree = ast.parse(_content(path))
    doc = ast.get_docstring(tree)
    assert doc, f"{path} has no module docstring"
    return _normalise(doc)


class TestShippedVocabulary:
    """The documented vocabulary matches the constants the code emits."""

    def test_reason_vocabulary_is_the_shipped_set(self) -> None:
        assert _SHIPPED_REASONS == {
            "linter_unavailable",
            "no_matching_files",
            "config_missing",
            "linter_disabled",
        }


class TestRefactorSkillDoc:
    """AC1/AC2/AC5: the SKILL.md states the probe order and report contract."""

    def test_documents_probe_order(self) -> None:
        assert _PROBE_ORDER_PHRASE in _skill_section()

    def test_documents_reason_vocabulary(self) -> None:
        section = _skill_section()
        for reason in _SHIPPED_REASONS:
            assert reason in section, f"SKILL.md missing reason {reason!r}"

    def test_documents_report_sections_and_counters(self) -> None:
        section = _skill_section()
        assert "`linters`" in section
        assert "`skipped`" in section
        assert "linters_ran" in section
        assert "linters_skipped" in section

    def test_skipped_is_never_a_clean_result(self) -> None:
        section = _skill_section().lower()
        assert "skipped linter is never a clean result" in section


class TestDetectionDocstrings:
    """AC3/AC5: both detection.py copies document probe order and keys."""

    @pytest.mark.parametrize("path", _DETECTION_COPIES, ids=lambda p: p.parent.parent.name)
    def test_docstring_states_probe_order(self, path: Path) -> None:
        doc = _module_docstring(path)
        assert "node_modules/.bin/<linter>" in doc
        assert "unavailable" in doc
        assert doc.index("node_modules/.bin/<linter>") < doc.index("PATH")

    @pytest.mark.parametrize("path", _DETECTION_COPIES, ids=lambda p: p.parent.parent.name)
    def test_docstring_lists_additive_result_keys(self, path: Path) -> None:
        doc = _module_docstring(path)
        for key in _PROBE_RESULT_KEYS:
            assert f"``{key}``" in doc, f"{path} docstring missing key {key!r}"


class TestLinterRunnerDocstrings:
    """AC3/AC5: both linter_runner.py copies document the skip contract."""

    @pytest.mark.parametrize(
        "path", _LINTER_RUNNER_COPIES, ids=lambda p: p.parent.parent.name
    )
    def test_docstring_documents_skip_reasons(self, path: Path) -> None:
        doc = _module_docstring(path)
        assert "``skip``" in doc
        for reason in _RUNNER_SKIP_REASONS:
            assert reason in doc, f"{path} docstring missing skip reason {reason!r}"


class TestRefactorDoc:
    """AC4: docs/refactor.md never implies an unqualified clean scan."""

    def test_zero_finding_report_names_linters_that_ran(self) -> None:
        doc = _normalise(_content(_REFACTOR_DOC))
        assert "zero-finding report names the linters that ran" in doc
        assert "linters_ran" in doc
