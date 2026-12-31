"""Doc-contract tests for the standup commit/recovery documentation.

Verifies SA-0MXNY8JMV0045GRP (AC2/AC3): the standup skill reference documents
the atomic, guard-safe commit behaviour of the shipped commit helper and a
"Recovering a leftover standup report" procedure for a leftover staged or
untracked ``standups/YYYY_MM_DD.md`` in the main checkout, and the
worktree-isolation doc cross-references that recovery path from its
main-checkout defect table.

The deliverable is documentation, so these tests assert the documented
contract, in the established style of
``tests/test_worktree_isolation_docs.py``.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_STANDUP_REF = _REPO_ROOT / "docs" / "dev" / "standup-skill-reference.md"
_ISOLATION_DOC = _REPO_ROOT / "docs" / "dev" / "worktree-isolation.md"

_RECOVERY_HEADING = "### Recovering a leftover standup report"


def _read(path: Path) -> str:
    assert path.exists(), f"File not found: {path}"
    return path.read_text(encoding="utf-8")


def _section(content: str, heading: str) -> str:
    """The text of a ``##``/``###`` section, up to the next same-or-higher heading."""
    level = heading.split()[0]
    start = content.find(f"\n{heading}\n")
    assert start != -1, f"Missing heading {heading!r}"
    rest = content[start + len(heading) + 2 :]
    match = re.search(rf"\n#{{{1},{len(level)}}} ", rest)
    end = start + len(heading) + 2 + (match.start() if match else len(rest))
    return content[start:end]


class TestCommitAndPushDocumentsAtomicGuardSafeBehaviour:
    """AC2: Commit-and-push describes the shipped atomic, guard-safe helper."""

    def test_section_exists(self) -> None:
        section = _section(_read(_STANDUP_REF), "## Commit-and-push")
        assert "Atomic and guard-safe" in section

    def test_names_the_refusal_predicate_and_worktree_route(self) -> None:
        section = _section(_read(_STANDUP_REF), "## Commit-and-push")
        assert "main_checkout_dev_commit_refusal" in section
        assert "temporary linked worktree" in section
        assert "ALLOW_MAIN_CHECKOUT_DEV_COMMIT" in section
        assert "never set from the helper" in section


class TestLeftoverStandupReportRecoveryProcedure:
    """AC2: a documented recovery procedure for leftover standup residue."""

    def test_recovery_section_exists(self) -> None:
        content = _read(_STANDUP_REF)
        assert _RECOVERY_HEADING in content

    def test_commit_and_push_links_to_the_recovery_section(self) -> None:
        section = _section(_read(_STANDUP_REF), "## Commit-and-push")
        assert "Recovering a leftover standup report" in section

    def test_documents_the_operator_override_commit_option(self) -> None:
        section = _section(_read(_STANDUP_REF), _RECOVERY_HEADING)
        assert "ALLOW_MAIN_CHECKOUT_DEV_COMMIT=1" in section
        assert "standups/" in section

    def test_documents_the_unstage_and_remove_option(self) -> None:
        section = _section(_read(_STANDUP_REF), _RECOVERY_HEADING)
        # The exact recovery command the shipped helper's rollback warnings emit.
        assert "git reset -q" in section
        assert "rm -f" in section
        assert "re-run" in section.lower()

    def test_names_the_placement_violation_symptom(self) -> None:
        section = _section(_read(_STANDUP_REF), _RECOVERY_HEADING)
        assert "placement_violation" in section


class TestWorktreeIsolationCrossReference:
    """AC3: the isolation doc cross-references the standup recovery path."""

    def test_dirty_main_checkout_table_points_at_the_recovery_path(self) -> None:
        content = _read(_ISOLATION_DOC)
        assert "standup-skill-reference.md#recovering-a-leftover-standup-report" in content

    def test_row_names_the_leftover_staged_standup_file(self) -> None:
        content = _read(_ISOLATION_DOC)
        rows = [line for line in content.splitlines() if line.startswith("|")]
        standup_rows = [line for line in rows if "standup" in line.lower()]
        assert standup_rows, "expected a standup row in a worktree-isolation table"
        assert any("standups/" in line for line in standup_rows)