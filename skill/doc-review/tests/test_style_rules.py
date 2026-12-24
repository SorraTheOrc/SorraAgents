"""Tests for the normative rule registry and extension merge."""

from __future__ import annotations

import pytest
import style_rules
from style_rules import StyleExtensionError, build_rule_set, merge_rules


def test_baseline_covers_every_style_aspect() -> None:
    rule_set = build_rule_set(None)
    ids = set(rule_set.rules)
    expected_families = {
        "STYLE-VOICE-01",
        "STYLE-VOICE-02",
        "STYLE-LANG-01",
        "STYLE-LEN-01",
        "STYLE-LEN-02",
        "STYLE-HEAD-01",
        "STYLE-HEAD-02",
        "STYLE-REF-01",
        "STYLE-CODE-01",
        "STYLE-ENUM-01",
        "STYLE-TERM-01",
        "STYLE-DOCS-01",
        "STYLE-TIME-01",
        "STYLE-META-01",
        "STYLE-FORB-01",
        "LAYOUT-01",
        "LAYOUT-02",
        "LAYOUT-03",
        "LAYOUT-04",
        "LAYOUT-05",
        "LAYOUT-06",
        "LAYOUT-07",
        "LAYOUT-08",
        "REQ-CAP-01",
        "REQ-CAP-02",
        "REQ-CAP-03",
        "REQ-CAP-04",
        "REQ-PROJ-01",
        "REQ-PROJ-02",
        "REQ-PROJ-03",
        "REQ-PROJ-04",
        "REQ-PROJ-05",
        "REQ-PROJ-06",
        "REQ-PROJ-07",
        "REQ-PROJ-08",
    }
    assert expected_families <= ids
    for rule in rule_set.rules.values():
        assert rule.id
        assert rule.description
        assert rule.severity in style_rules.SEVERITIES


def test_absence_of_extension_is_a_no_op() -> None:
    baseline = merge_rules(None)
    empty = merge_rules({})
    assert set(baseline.rules) == set(empty.rules)
    assert baseline.layout == empty.layout
    assert baseline.extension_present is False


def test_extension_can_add_a_rule() -> None:
    rule_set = merge_rules(
        {
            "style_rules": [
                {
                    "id": "STYLE-PROJ-01",
                    "category": "style",
                    "title": "Project term",
                    "description": "Use the project's preferred term.",
                    "severity": "minor",
                }
            ]
        }
    )
    assert "STYLE-PROJ-01" in rule_set.rules
    assert rule_set.rule("STYLE-PROJ-01").description.startswith("Use the project")


def test_extension_can_override_description_without_weakening() -> None:
    rule_set = merge_rules(
        {
            "style_overrides": {
                "STYLE-LANG-01": {
                    "description": "UK English, with project-specific terms.",
                    "severity": "critical",
                }
            }
        }
    )
    rule = rule_set.rule("STYLE-LANG-01")
    assert "project-specific terms" in rule.description
    assert rule.severity == "critical"


@pytest.mark.parametrize(
    "payload",
    [
        {"style_overrides": {"STYLE-LANG-01": {"severity": "minor"}}},
        {
            "style_rules": [
                {
                    "id": "STYLE-LANG-01",
                    "title": "UK English",
                    "description": "weakened",
                    "severity": "minor",
                }
            ]
        },
        {"remove_rules": ["STYLE-LANG-01"]},
        {"disable_rules": ["STYLE-LANG-01"]},
        {"weaken": {"STYLE-LANG-01": "minor"}},
    ],
)
def test_extension_cannot_weaken_or_remove_baseline_rules(payload: dict) -> None:
    with pytest.raises(StyleExtensionError):
        merge_rules(payload)


def test_extension_cannot_make_baseline_project_doc_optional() -> None:
    with pytest.raises(StyleExtensionError):
        merge_rules(
            {
                "required_project_docs": [
                    {"id": "readme", "required": False}
                ]
            }
        )


def test_extension_cannot_make_baseline_capability_obligation_optional() -> None:
    with pytest.raises(StyleExtensionError):
        merge_rules(
            {
                "capability_obligations": [
                    {"id": "developer-reference", "required": False}
                ]
            }
        )


def test_extension_can_add_layout_location_and_waivers() -> None:
    rule_set = merge_rules(
        {
            "layout": {
                "max_docs_depth": 3,
                "locations": [
                    {"id": "guides", "pattern": "guides/*.md", "audience": "user"}
                ],
            },
            "allow_duplicates": [
                {"file": "AGENTS.md", "heading": "Shared", "reason": "mirrored"}
            ],
            "not_applicable": [{"id": "script:legacy", "reason": "internal only"}],
        }
    )
    location_ids = [loc["id"] for loc in rule_set.layout["locations"]]
    assert "guides" in location_ids
    assert rule_set.layout["max_docs_depth"] == 3
    assert rule_set.allow_duplicates[0]["reason"] == "mirrored"
    assert rule_set.not_applicable["script:legacy"] == "internal only"


def test_allow_duplicates_and_waivers_require_a_reason() -> None:
    with pytest.raises(StyleExtensionError):
        merge_rules({"allow_duplicates": [{"file": "README.md"}]})
    with pytest.raises(StyleExtensionError):
        merge_rules({"not_applicable": [{"id": "script:x", "reason": ""}]})


def test_extension_validation_rejects_non_object_data() -> None:
    with pytest.raises(StyleExtensionError):
        merge_rules(["not", "an", "object"])  # type: ignore[arg-type]
