"""Unit tests for the dirty-tree relevance classifier (SA-0MX61IU0Q002IYIJ).

An untracked path in the main checkout is never carried into a worktree
created from ``HEAD``, so an untracked-only dirty tree must not block a start
even when the work item has no ``## Key Files`` section. Tracked modifications
keep the conservative behaviour.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement


class TestUntrackedOnlyProceeds:
    def test_untracked_only_proceeds_without_key_files(self):
        decision = implement.classify_dirty_tree_relevance(
            "## dev...dev\n?? Patch\n",
            "triage item with no key files section",
        )
        assert decision["dirty"] is True
        assert decision["can_proceed"] is True
        assert decision["untracked_only"] is True
        assert decision["dirty_files"] == ["Patch"]
        assert decision["left_behind_kind"] == "untracked"

    def test_untracked_only_proceeds_with_key_files(self):
        decision = implement.classify_dirty_tree_relevance(
            "## dev...dev\n?? notes/scratch.md\n",
            "## Key Files\n\n- `skill/implement/scripts/implement.py`\n",
        )
        assert decision["can_proceed"] is True
        assert decision["untracked_only"] is True
        assert decision["left_behind_kind"] == "untracked"

    def test_untracked_overlapping_key_files_still_proceeds(self):
        decision = implement.classify_dirty_tree_relevance(
            "## dev...dev\n?? skill/implement/scripts/implement.py\n",
            "## Key Files\n\n- `skill/implement/scripts/implement.py`\n",
        )
        assert decision["can_proceed"] is True
        assert decision["untracked_only"] is True

    def test_multiple_untracked_entries_proceed(self):
        decision = implement.classify_dirty_tree_relevance(
            "## dev...dev\n?? a.txt\n?? dir/b.txt\n",
            "no key files",
        )
        assert decision["can_proceed"] is True
        assert decision["untracked_only"] is True
        assert decision["dirty_files"] == ["a.txt", "dir/b.txt"]


class TestTrackedStillConservative:
    def test_mixed_untracked_and_tracked_blocks_without_key_files(self):
        decision = implement.classify_dirty_tree_relevance(
            "## dev...dev\n?? Patch\n M src/mystery.ts\n",
            "no key files section",
        )
        assert decision["dirty"] is True
        assert decision["can_proceed"] is False
        assert decision["untracked_only"] is False
        assert decision["left_behind_kind"] == "mixed"

    def test_tracked_only_blocks_without_key_files(self):
        decision = implement.classify_dirty_tree_relevance(
            "## dev...dev\n M src/mystery.ts\n",
            "no key files section",
        )
        assert decision["dirty"] is True
        assert decision["can_proceed"] is False
        assert decision["untracked_only"] is False
        assert decision["left_behind_kind"] == "tracked"

    def test_expected_dirty_untracked_is_ignored(self):
        decision = implement.classify_dirty_tree_relevance(
            "## dev...dev\n?? .llm-wiki/note.md\n",
            "no key files section",
            expected_dirty=(".llm-wiki/",),
        )
        assert decision["dirty"] is False
        assert decision["can_proceed"] is True
        assert decision["untracked_only"] is False


class TestPorcelainEntryHelper:
    def test_helper_parses_codes_and_rename_destination(self):
        entries = implement._porcelain_status_entries(
            "## dev...dev\n?? Patch\n M src/a.py\nR  old.py -> new.py\n"
        )
        assert entries == [
            ("??", "Patch"),
            (" M", "src/a.py"),
            ("R ", "new.py"),
        ]

    def test_dirty_paths_from_status_filters_worklog_and_expected(self):
        status = (
            "## dev...dev\n"
            "?? .worklog/state.json\n"
            "?? .llm-wiki/note.md\n"
            " M tracked.py\n"
            "?? leftover.txt\n"
        )
        assert implement.dirty_paths_from_status(
            status, expected_dirty=(".llm-wiki/",)
        ) == ["tracked.py", "leftover.txt"]

    def test_classifier_uses_the_shared_entry_helper(self, monkeypatch):
        calls = []
        original = implement._porcelain_status_entries

        def spy(status_output):
            calls.append(status_output)
            return original(status_output)

        monkeypatch.setattr(implement, "_porcelain_status_entries", spy)
        implement.classify_dirty_tree_relevance(
            "## dev...dev\n?? Patch\n", "no key files"
        )
        assert calls, "classifier must reuse the shared porcelain-entry helper"
