"""Exact-wording regression tests for the ISC004-parenthesised diagnostics.

The three ruff ISC004 findings in ``skill/implement/scripts/implement.py``
were resolved by wrapping each implicitly concatenated list element in
parentheses — a behaviour-preserving edit (SA-0MXOZ0WBP000OTM4). The rendered
operator-facing text must stay byte-identical, so this module pins the exact
output of both builders involved:

* :func:`_submodule_sync_diagnostic` — the submodule HEAD/gitlink mismatch
  diagnostic (the ``lines = [...]`` literal).
* :func:`_format_model_resolution_refusal` — the "Refusing to drive …"
  child-session refusal message (the ``parts = [...]`` literal).

Any future edit that changes a word, a space or a punctuation mark in these
messages fails here instead of silently reaching an operator.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

from skill.implement.scripts import implement


def test_submodule_sync_diagnostic_text_is_byte_identical() -> None:
    """Full report: mismatch lines, a re-synced item and an unrestorable one."""
    entry = {
        "worktree_path": "/tmp/wt/wl-SA-TEST",
        "reason": "resume",
        "resynced": [
            {"path": "core", "head": "6457a8f5", "recorded": "8b8261c9"},
        ],
        "unrestorable": [
            {
                "path": "vendor/lib",
                "head": None,
                "recorded": "abc1234",
                "reason": "local_modifications",
                "error": "  dirty   tree\nnot clean  ",
            },
        ],
    }
    expected = (
        "Submodule composition mismatch in worktree /tmp/wt/wl-SA-TEST "
        "(reason: resume).\n"
        "A full-suite run measures the submodule *checkout*, not the gitlink, "
        "so a mismatch reds the suite against code this tree does not record. "
        "No local work is ever discarded by the re-sync.\n"
        "- core: checkout 6457a8f5 did not match the gitlink HEAD records "
        "(8b8261c9) — re-synced to 8b8261c9.\n"
        "- vendor/lib: checkout <unreadable> does not match the gitlink HEAD "
        "records (abc1234) and could NOT be re-synced (local_modifications): "
        "dirty tree not clean"
    )
    assert implement._submodule_sync_diagnostic(entry) == expected


def test_submodule_sync_diagnostic_minimal_text_is_byte_identical() -> None:
    """A report with no resynced/unrestorable items renders the two headers."""
    entry = {"worktree_path": "/tmp/wt/wl-SA-TEST", "reason": "start"}
    expected = (
        "Submodule composition mismatch in worktree /tmp/wt/wl-SA-TEST "
        "(reason: start).\n"
        "A full-suite run measures the submodule *checkout*, not the gitlink, "
        "so a mismatch reds the suite against code this tree does not record. "
        "No local work is ever discarded by the re-sync."
    )
    assert implement._submodule_sync_diagnostic(entry) == expected


def test_model_resolution_refusal_text_is_byte_identical() -> None:
    """Full resolution report: pattern, source, error and provider list."""
    resolution = {
        "pattern": "gpt-*",
        "source": "settings",
        "error": "no match",
        "available_providers": ("Local Proxy", "openai"),
    }
    expected = (
        "Refusing to drive SA-TEST: the child-session model cannot be resolved "
        "to one concrete available model"
        ' (pattern "gpt-*", source settings).'
        " no match"
        " Available providers: Local Proxy, openai."
        " Set IMPLEMENT_DRIVE_PROVIDER and IMPLEMENT_DRIVE_MODEL to a concrete "
        "provider/model pair from that list (or fix the Pi settings "
        "defaultProvider/defaultModel) and re-run. No child session was "
        "spawned and no infrastructure retry was consumed."
    )
    assert implement._format_model_resolution_refusal("SA-TEST", resolution) == expected


def test_model_resolution_refusal_minimal_text_is_byte_identical() -> None:
    """No resolution mapping: unknown source and no catalogue available."""
    expected = (
        "Refusing to drive SA-TEST: the child-session model cannot be resolved "
        "to one concrete available model."
        " No model catalogue was available to validate the pattern against."
        " Set IMPLEMENT_DRIVE_PROVIDER and IMPLEMENT_DRIVE_MODEL to a concrete "
        "provider/model pair from that list (or fix the Pi settings "
        "defaultProvider/defaultModel) and re-run. No child session was "
        "spawned and no infrastructure retry was consumed."
    )
    assert implement._format_model_resolution_refusal("SA-TEST", None) == expected
