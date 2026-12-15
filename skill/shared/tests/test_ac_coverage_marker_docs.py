"""Documentation contract for the parent-AC marker and auto-close change.

The marker grammar and the pure-gate caller contract are prose contracts shared
between ``skill/shared/tree_coverage.py`` and ``docs/dev/``. This file pins that
the note exists, carries the documented terms callers and authors rely on, and
that the module/function docstrings state the same contract as the parser.

Related work item: WL-0MXMRFD8G000J3NH
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (REPO_ROOT, _SKILLS_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from shared import tree_coverage
from shared.tree_coverage import (
    apply_coverage_review,
    parse_parent_ac_markers,
    run_coverage_review,
)

_DOC_PATH = REPO_ROOT / "docs" / "dev" / "ac-coverage-marker-contract.md"


def _normalise(text: str) -> str:
    return " ".join(text.split())


def _doc() -> str:
    assert _DOC_PATH.is_file(), f"expected marker contract note at {_DOC_PATH}"
    return _DOC_PATH.read_text(encoding="utf-8")


class TestMarkerContractNote:
    """AC: a ``docs/dev/`` note documents the marker and auto-close change."""

    def test_documents_marker_grammar_and_ordering_rule(self):
        doc = _doc()
        assert "**Covers parent AC:** 1, 4, 6" in doc
        assert "1-based" in doc
        assert "parent_acs" in doc
        assert "table rows" in doc.lower() and "prose" in doc.lower()
        # Accepted token forms must be discoverable from the note alone.
        for token in ("AC1", "AC 4", "1-3", "1–3", "ACs"):
            assert token in doc, f"note must document token form {token!r}"

    def test_documents_out_of_range_warning_behaviour(self):
        doc = _normalise(_doc()).lower()
        assert "out-of-range" in doc
        assert "warnings" in doc
        assert "valid siblings" in doc
        assert "still apply" in doc

    def test_documents_auto_close_no_advance_and_caller_ownership(self):
        doc = _normalise(_doc())
        assert "auto_close" in doc
        assert "no stage write" in doc
        assert "no `advanced` key" in doc
        assert "planned or replaced" in doc
        assert "callers own the stage advance" in doc.lower()
        assert "stub_children" in doc and "marker_coverage" in doc

    def test_records_cli_md_check(self):
        doc = _normalise(_doc())
        assert "CLI.md" in doc
        assert "does **not** describe the coverage review's reported shape" in doc


class TestDocstringsStateTheContract:
    """AC: parser, review and apply docstrings state the marker contract."""

    def test_module_and_parser_docstrings(self):
        module_doc = _normalise(tree_coverage.__doc__ or "")
        assert "**Covers parent AC:**" in module_doc
        assert "1-based" in module_doc
        assert "ac-coverage-marker-contract.md" in module_doc

        parser_doc = _normalise(parse_parent_ac_markers.__doc__ or "")
        assert "**Covers parent AC:**" in parser_doc
        assert "1-based" in parser_doc
        assert "warnings" in parser_doc
        assert "out-of-range" in parser_doc.lower()
        assert "AC" in parser_doc and "range" in parser_doc.lower()

    def test_review_docstring_documents_markers_and_stub_children(self):
        review_doc = _normalise(run_coverage_review.__doc__ or "")
        assert "Parent-AC coverage markers" in review_doc
        assert "parse_parent_ac_markers" in review_doc
        assert "stub_children" in review_doc
        assert "marker_coverage" in review_doc
        assert "1-based" in review_doc

    def test_apply_docstring_documents_pure_gate_contract(self):
        apply_doc = _normalise(apply_coverage_review.__doc__ or "")
        assert "auto_close" in apply_doc
        assert "no stage write" in apply_doc
        assert "no ``advanced`` key" in apply_doc
        assert "planned or replaced" in apply_doc
        assert "Caller contract" in apply_doc


class TestDocumentedExamplesMatchParser:
    """The documented token forms are accepted by the production parser."""

    def test_documented_combined_forms_parse_to_positions(self):
        result = parse_parent_ac_markers(
            "**Covers parent ACs:** AC1, 1–3, AC 4", ac_count=4
        )
        assert result == {"positions": [1, 2, 3, 4], "warnings": []}

    def test_documented_out_of_range_behaviour_keeps_valid_siblings(self):
        result = parse_parent_ac_markers(
            "**Covers parent AC:** 1, 9", ac_count=3
        )
        assert result["positions"] == [1]
        assert len(result["warnings"]) == 1
        assert "out of range" in result["warnings"][0]
