"""Docs-vs-source consistency for table-backed acceptance-criteria reads.

SA-0MWY746QB002OXI2 (parent SA-0MWXFFD9N0050SP5): the implement skill must read
a work item's acceptance criteria from the worklog ``acceptance_criteria``
table (``wl ac show <id> --json``) instead of treating the description's prose
checklist as the only source, while a store that has not run
``wl doctor upgrade`` keeps working through the documented prose fallback.

The documents are read as text on purpose: the contract under test *is* the
wording an agent sees in Step 4. Source constants are imported so a renamed
reader marker or fallback wording fails here instead of silently leaving the
guidance stale.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (REPO_ROOT, _SKILLS_ROOT):
    if str(_path) in sys.path:
        sys.path.remove(str(_path))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(1, str(_SKILLS_ROOT))

from shared.tree_coverage import AC_SOURCE_PROSE, AC_SOURCE_TABLE

SKILL_MD = REPO_ROOT / "skill" / "implement" / "SKILL.md"
REFERENCE = REPO_ROOT / "docs" / "dev" / "implement-skill-reference.md"

#: The CLI invocation the shared reader runs for table-backed criteria.
AC_TABLE_COMMAND = "wl ac show"
#: The migration command that creates the table; its absence selects fallback.
MIGRATION_COMMAND = "wl doctor upgrade"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ===========================================================================
# SKILL.md — the instructions an implementing agent reads first
# ===========================================================================


def test_skill_md_instructs_the_table_backed_read() -> None:
    """AC1: Step 4 reads ACs from the table, not only the prose section."""
    skill = _read(SKILL_MD)

    assert AC_TABLE_COMMAND in skill, (
        "SKILL.md must instruct sessions to read acceptance criteria through "
        f"`{AC_TABLE_COMMAND} <id> --json`"
    )
    assert "acceptance_criteria" in skill, (
        "SKILL.md must name the worklog acceptance_criteria table as the AC "
        "source of truth"
    )
    assert "cite" in skill.lower() and "id" in skill, (
        "SKILL.md must tell the session to cite criteria by their stable row "
        "id rather than treating ACs as an anonymous prose checklist"
    )


def test_skill_md_documents_the_unmigrated_store_fallback() -> None:
    """AC1: a store without the table still works via the prose fallback."""
    skill = _read(SKILL_MD)

    assert "fallback" in skill.lower(), (
        "SKILL.md must document the prose fallback for an un-migrated store"
    )
    assert MIGRATION_COMMAND in skill, (
        "SKILL.md must name the migration (`" + MIGRATION_COMMAND + "`) whose "
        "absence selects the fallback"
    )
    assert AC_SOURCE_TABLE in skill and AC_SOURCE_PROSE in skill, (
        "SKILL.md must name the reader's source markers "
        f"({AC_SOURCE_TABLE!r} for table rows, {AC_SOURCE_PROSE!r} for "
        "fallback rows) so a session can tell which path supplied its ACs"
    )


def test_skill_md_states_ac_status_is_advisory() -> None:
    """AC2: no skill gates closure on AC status in this phase."""
    skill = _read(SKILL_MD)

    assert "advisory" in skill.lower(), (
        "SKILL.md must state that per-criterion AC status is advisory"
    )
    assert "no skill gates closure on ac status" in skill.lower(), (
        "SKILL.md must state explicitly that no skill gates closure on AC "
        "status (back-filled criteria start `unmet`)"
    )


# ===========================================================================
# Reference doc — the deep detail an agent or maintainer follows
# ===========================================================================


def test_reference_documents_the_table_backed_read_and_fallback() -> None:
    """AC3: the reference reflects the table read and its prose fallback."""
    reference = _read(REFERENCE)

    assert AC_TABLE_COMMAND in reference, (
        "the implement reference must document the `" + AC_TABLE_COMMAND + "` "
        "table read"
    )
    assert "acceptance_criteria" in reference, (
        "the implement reference must name the acceptance_criteria table"
    )
    assert "fallback" in reference.lower(), (
        "the implement reference must document the prose fallback"
    )
    assert MIGRATION_COMMAND in reference, (
        "the implement reference must name the migration whose absence "
        "selects the fallback"
    )
    assert AC_SOURCE_TABLE in reference and AC_SOURCE_PROSE in reference, (
        "the implement reference must name the reader's source markers "
        f"({AC_SOURCE_TABLE!r}, {AC_SOURCE_PROSE!r})"
    )
    assert "fetch_acceptance_criteria" in reference, (
        "the implement reference must point at the shared reader "
        "(fetch_acceptance_criteria) so the fallback is implemented once"
    )


def test_reference_states_ac_status_is_advisory() -> None:
    """AC2: the advisory caveat is recorded in the reference too."""
    reference = _read(REFERENCE)

    assert "advisory" in reference.lower(), (
        "the implement reference must state that AC status is advisory"
    )
    assert "no skill gates closure on ac status" in reference.lower(), (
        "the implement reference must state explicitly that no skill gates "
        "closure on AC status in this phase"
    )
