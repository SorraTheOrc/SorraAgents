"""Tests for project-local extension handling in the doc-review skill."""

from __future__ import annotations

from pathlib import Path

import doc_review
import pytest
import style_rules
from doc_review_fixtures import write, write_extension
from shared.skill_extensions import SkillExtensionError, load_extension


def test_absent_extension_is_a_proven_no_op(tmp_path: Path) -> None:
    extension = load_extension("doc-review", tmp_path)
    assert extension.present is False
    rule_set = style_rules.build_rule_set(extension)
    assert rule_set.extension_present is False
    assert set(rule_set.rules) == set(style_rules.baseline_rules())


def test_present_extension_loads_prefix_postfix_and_data(tmp_path: Path) -> None:
    write(tmp_path, ".pi/skills_extensions/doc-review/SKILL_PREFIX.md", "Prefix prose.\n")
    write(tmp_path, ".pi/skills_extensions/doc-review/SKILL_POSTFIX.md", "Postfix prose.\n")
    write_extension(tmp_path, {"not_applicable": [{"id": "skill:x", "reason": "internal"}]})

    rule_set = style_rules.load_rule_set(tmp_path)

    assert rule_set.extension_present is True
    assert rule_set.prefix == "Prefix prose.\n"
    assert rule_set.postfix == "Postfix prose.\n"
    assert rule_set.not_applicable["skill:x"] == "internal"


def test_path_traversal_in_skill_name_is_rejected(tmp_path: Path) -> None:
    for bad in ("../doc-review", "doc/review", "..", "", "doc review"):
        with pytest.raises(ValueError):
            load_extension(bad, tmp_path)


def test_malformed_extension_json_is_loud(tmp_path: Path) -> None:
    write(tmp_path, ".pi/skills_extensions/doc-review/extension.json", "{not json")
    with pytest.raises(SkillExtensionError):
        load_extension("doc-review", tmp_path)
    with pytest.raises(doc_review.DocReviewError):
        doc_review.run_review(tmp_path, stages=["structure"], report_only=True, env={})


def test_weakening_extension_fails_the_review(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Hub\n")
    write_extension(
        tmp_path,
        {"style_overrides": {"STYLE-LANG-01": {"severity": "minor"}}},
    )
    with pytest.raises(doc_review.DocReviewError):
        doc_review.run_review(tmp_path, stages=["structure"], report_only=True, env={})


def test_extension_stage_appears_in_the_report(tmp_path: Path) -> None:
    write(tmp_path, "README.md", "# Hub\n")
    write_extension(
        tmp_path,
        {
            "extra_stages": [
                {"id": "house-style", "title": "House style", "description": "Local check."}
            ]
        },
    )
    report = doc_review.run_review(
        tmp_path,
        stages=["structure", "house-style"],
        report_only=True,
        env={},
    )
    assert "house-style" in report["stages"]
    assert report["stages"]["house-style"]["findings"] == []
    assert report["stages"]["house-style"]["definition"]["title"] == "House style"
