#!/usr/bin/env python3
"""Tests: find-related reads acceptance criteria through the shared AC reader.

Covers SA-0MWY745L0004MERP (parent SA-0MWXFFD9N0050SP5):

  - ``find-related`` obtains ACs through the shared table reader
    (``shared.tree_coverage.fetch_acceptance_criteria``) instead of parsing the
    ``## Acceptance Criteria`` prose out of a full ``wl show``.
  - On a pre-migration store (no ``wl ac`` command) the reader's documented
    prose fallback keeps find-related working.
  - ``wl show`` is still the source for title/description keyword extraction.

The migrated/pre-migration store states are driven through the reusable
fixtures in ``shared.tests.ac_table_fixtures`` so no test spawns the real
``wl`` binary and no test re-implements reader logic.
"""  # noqa: EXE001
from __future__ import annotations

import contextlib
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

import importlib.util

from shared.tests.ac_table_fixtures import (
    UNKNOWN_SUBCOMMAND,
    ac_row,
    make_migrated_runner,
    make_pre_migration_runner,
)

_SCRIPT_PATH = (
    REPO_ROOT / "skill" / "find-related" / "scripts" / "find_related.py"
)
_spec = importlib.util.spec_from_file_location("find_related", _SCRIPT_PATH)
mod = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(mod)

ITEM = "SA-0MWY745L0004MERP"
TABLE_TOKEN = "migratedtabletoken"
PROSE_ONLY_TOKEN = "proseonlytoken"
FALLBACK_TOKEN = "prosefallbacktoken"


# ===========================================================================
# Reader delegation (table and prose fallback)
# ===========================================================================


class TestReaderDelegation:
    def test_migrated_store_reads_ac_rows_from_the_table(self):
        """AC1: a migrated store yields table rows, not the prose section."""
        runner = make_migrated_runner(
            ITEM,
            criteria=[
                ac_row(TABLE_TOKEN, 0, status="met", work_item_id=ITEM),
            ],
        )
        runner.set_description(
            ITEM,
            f"## Acceptance Criteria\n- {PROSE_ONLY_TOKEN}\n",
        )

        rows = mod.read_acceptance_criteria(ITEM, runner=runner)

        assert [row["text"] for row in rows] == [TABLE_TOKEN]
        assert rows[0]["source"] == "table"
        # The table path was actually exercised (a `wl ac show` call).
        assert any("ac" in call for call in runner.calls)

    def test_pre_migration_store_falls_back_to_prose(self):
        """AC2: a store without `wl ac` still yields the prose criteria."""
        runner = make_pre_migration_runner(
            UNKNOWN_SUBCOMMAND,
            ITEM,
            description=f"## Acceptance Criteria\n- {FALLBACK_TOKEN}\n",
        )

        rows = mod.read_acceptance_criteria(ITEM, runner=runner)

        assert [row["text"] for row in rows] == [FALLBACK_TOKEN]
        assert rows[0]["source"] == "prose"
        assert any("ac" in call for call in runner.calls)

    def test_reader_failure_degrades_to_no_criteria(self, monkeypatch):
        """An unexpected reader failure must not abort find-related."""
        def boom(*args, **kwargs):
            raise RuntimeError("reader exploded")

        monkeypatch.setattr(mod, "fetch_acceptance_criteria", boom)

        assert mod.read_acceptance_criteria(ITEM) == []


# ===========================================================================
# Keyword extraction from AC rows
# ===========================================================================


class TestKeywordExtraction:
    def test_table_rows_replace_prose_ac_tokens(self):
        """AC1: AC keywords come from the reader rows, not the prose section."""
        description = (
            f"bodyword\n\n## Acceptance Criteria\n- {PROSE_ONLY_TOKEN}\n"
        )
        rows = [{"text": TABLE_TOKEN, "source": "table"}]

        keywords = mod.extract_keywords(
            "", description, acceptance_criteria=rows
        )

        assert TABLE_TOKEN in keywords
        assert PROSE_ONLY_TOKEN not in keywords
        # Non-AC description text is still tokenized.
        assert "bodyword" in keywords

    def test_prose_fallback_rows_keep_prose_tokens(self):
        """AC2: prose rows preserve the pre-migration keyword behaviour."""
        description = f"## Acceptance Criteria\n- {FALLBACK_TOKEN}\n"
        rows = [{"text": FALLBACK_TOKEN, "source": "prose"}]

        keywords = mod.extract_keywords(
            "", description, acceptance_criteria=rows
        )

        assert keywords == [FALLBACK_TOKEN]

    def test_no_rows_keeps_legacy_description_behaviour(self):
        """AC3: without AC rows the description path is unchanged.

        The legacy path tokenizes the whole description (including the
        ``## Acceptance Criteria`` heading), which is exactly the behaviour a
        direct caller saw before this change.
        """
        description = "## Acceptance Criteria\n- legacyprosetoken\n"

        assert mod.extract_keywords("", description) == [
            "acceptance", "criteria", "legacyprosetoken"
        ]

    def test_title_and_description_still_drive_keywords(self):
        """AC3: title/description tokens survive alongside AC rows."""
        keywords = mod.extract_keywords(
            "showtitleword",
            "showbodyword",
            acceptance_criteria=[{"text": TABLE_TOKEN, "source": "table"}],
        )

        assert "showtitleword" in keywords
        assert "showbodyword" in keywords
        assert TABLE_TOKEN in keywords


# ===========================================================================
# _main wiring
# ===========================================================================


def _run_main(monkeypatch, **overrides):
    """Run ``_main`` with every external seam patched; return observed data."""
    seen: dict = {}

    def fake_reader(work_item_id, runner=None):
        seen["reader_id"] = work_item_id
        return overrides.get("rows", [])

    def fake_show(work_item_id, worklog_flags=None):
        seen["show_id"] = work_item_id
        return {
            "id": work_item_id,
            "title": "showtitleword",
            "description": "showbodyword",
        }

    def fake_collect(keywords, worklog_flags=None, exclude_id=None,
                     repo_path=None, verbose=False, probe_future=None):
        seen["keywords"] = keywords
        return [], []

    monkeypatch.setattr(mod, "StatusLifecycle",
                        lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(mod, "read_acceptance_criteria", fake_reader)
    monkeypatch.setattr(mod, "run_wl_show", fake_show)
    monkeypatch.setattr(mod, "collect_results", fake_collect)
    monkeypatch.setattr(mod, "write_full_report", lambda *a, **k: None)
    monkeypatch.setattr(mod, "run_wl_update", lambda *a, **k: True)
    monkeypatch.setattr(mod, "is_semantic_available", lambda **kw: False)
    monkeypatch.setattr(
        mod.sys, "argv",
        ["find_related.py", "--work-item-id", ITEM, "--json"],
    )

    with pytest.raises(SystemExit):
        mod._main()

    return seen


def test_main_reads_acs_through_the_shared_reader(monkeypatch):
    """AC1/AC3: _main reads AC rows via the reader and keeps `wl show`."""
    seen = _run_main(
        monkeypatch,
        rows=[{"text": TABLE_TOKEN, "source": "table"}],
    )

    assert seen["reader_id"] == ITEM
    assert seen["show_id"] == ITEM
    assert TABLE_TOKEN in seen["keywords"]
    assert "showtitleword" in seen["keywords"]
    assert "showbodyword" in seen["keywords"]
