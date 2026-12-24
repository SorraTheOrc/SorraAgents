"""Tests for the shared Key-Files parser (``skill/shared/key_files.py``).

The parser is the single source of truth for ``## Key Files`` extraction and
path overlap: ``implement.py``'s dirty-tree classifier and
``concurrent_actor``'s multi-candidate correlation both delegate here
(SA-0MX0G2M2J006XYQV). The classifier's own behaviour is pinned by
``tests/test_implement_dirty_tree_guidance.py``; these tests cover the parser
and overlap primitives the new consumer relies on.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))

from shared.key_files import (
    dirty_file_matches_key_files,
    extract_key_files_from_description,
    overlapping_paths,
)


def test_extracts_heading_and_bold_section_forms():
    description = (
        "Intro\n\n"
        "## Key Files (predicted)\n"
        "- `skill/shared/key_files.py`\n"
        "- packages/shared/src.ts\n"
        "\n## Deliverables\n- not-a-file.txt\n"
    )

    assert extract_key_files_from_description(description) == [
        "skill/shared/key_files.py",
        "packages/shared/src.ts",
    ]

    bold = "**Key Files:**\n- `a/b.py`\n"
    assert extract_key_files_from_description(bold) == ["a/b.py"]


def test_bold_marker_under_a_heading_does_not_end_the_list():
    """A description carrying both heading forms still yields its key files.

    Real work items (e.g. WL-0MXN5KT25005APPB) write ``## Key Files`` followed
    by the plan writer's ``**Key Files:**`` marker. Treating that marker as a
    section terminator produced an empty list — "relevance cannot be judged" —
    for exactly the items whose Key Files matter.
    """
    description = (
        "## Key Files\n\n"
        "**Key Files:**\n\n"
        "- `skill/audit/scripts/audit_runner.py` — record the root.\n"
        "- `skill/audit/tests/test_audit_runner_freshness.py` — cover it.\n"
        "\n## Deliverables\n- not-a-file.txt\n"
    )

    assert extract_key_files_from_description(description) == [
        "skill/audit/scripts/audit_runner.py",
        "skill/audit/tests/test_audit_runner_freshness.py",
    ]


def test_absent_section_returns_empty_list():
    assert extract_key_files_from_description("") == []
    assert extract_key_files_from_description("## Problem\nnothing here\n") == []


def test_overlap_matches_equality_prefix_and_basename():
    key_files = ["packages/shared/src.ts"]

    assert dirty_file_matches_key_files("packages/shared/src.ts", key_files)
    assert dirty_file_matches_key_files("packages/shared/src.ts.bak", key_files) is False
    assert dirty_file_matches_key_files("packages/shared/src.ts/child.py", key_files)
    assert dirty_file_matches_key_files("packages/shared", key_files)
    assert dirty_file_matches_key_files("elsewhere/src.ts", key_files)


def test_overlapping_paths_preserves_input_order():
    offending = ["docs/a.md", "packages/shared/src.ts", "src/app.py"]

    assert overlapping_paths(offending, ["packages/shared/src.ts", "src/app.py"]) == [
        "packages/shared/src.ts",
        "src/app.py",
    ]
    assert overlapping_paths(offending, []) == []
