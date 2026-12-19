"""Tests for the repository-derived capability inventory."""

from __future__ import annotations

import json
from pathlib import Path

import capability_inventory
from doc_review_fixtures import write


def test_inventory_derives_surfaces_from_repository_artefacts(tmp_path: Path) -> None:
    write(tmp_path, "skill/widget/SKILL.md", "---\nname: widget\n---\n\n# Widget\n")
    write(tmp_path, "command/design.md", "# Design command\n")
    write(tmp_path, "scripts/build_widget.py", "print('hi')\n")
    write(
        tmp_path,
        "package.json",
        json.dumps({"scripts": {"build": "echo build", "lint:docs": "echo lint"}}),
    )

    caps = capability_inventory.discover_capabilities(tmp_path)
    by_id = {cap.id: cap for cap in caps}

    assert "skill:widget" in by_id
    assert by_id["skill:widget"].source == "skill/widget/SKILL.md"
    assert "command:design" in by_id
    assert "script:build_widget" in by_id
    # Generic lifecycle hooks are not distinct capabilities.
    assert "npm:build" not in by_id
    assert "npm:lint:docs" in by_id


def test_inventory_does_not_read_documentation(tmp_path: Path) -> None:
    write(tmp_path, "skill/widget/SKILL.md", "# Widget\n")
    # Documentation claiming a capability that does not exist must not appear.
    write(tmp_path, "README.md", "The imaginary feature exists.\n")
    caps = capability_inventory.discover_capabilities(tmp_path)
    assert [c.name for c in caps] == ["widget"]


def test_empty_repository_reports_incomplete_not_clean(tmp_path: Path) -> None:
    inventory = capability_inventory.build_inventory(tmp_path)
    assert inventory["complete"] is False
    assert inventory["source"] == "none"
    assert inventory["warnings"]


def test_prompt_fallback_supplies_the_inventory(tmp_path: Path) -> None:
    def prompt() -> list[str]:
        return ["Manual capability"]

    inventory = capability_inventory.build_inventory(
        tmp_path, prompt_fallback=prompt
    )
    assert inventory["complete"] is True
    assert inventory["source"] == "prompted"
    assert inventory["capabilities"][0]["name"] == "Manual capability"


def test_empty_prompt_fallback_stays_incomplete(tmp_path: Path) -> None:
    inventory = capability_inventory.build_inventory(
        tmp_path, prompt_fallback=list
    )
    assert inventory["complete"] is False
    assert inventory["warnings"]


def test_inventory_file_overrides_auto_discovery(tmp_path: Path) -> None:
    write(tmp_path, "skill/widget/SKILL.md", "# Widget\n")
    file_path = tmp_path / "inventory.json"
    file_path.write_text(
        json.dumps({"capabilities": [{"name": "manual", "kind": "manual"}]}),
        encoding="utf-8",
    )
    inventory = capability_inventory.build_inventory(
        tmp_path, inventory_file=file_path
    )
    assert inventory["source"] == "manual"
    assert [c["name"] for c in inventory["capabilities"]] == ["manual"]
