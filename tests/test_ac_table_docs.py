"""Doc-contract: every skill doc that describes ACs describes the table read.

SA-0MWY74A2P007BCH0 (parent SA-0MWXFFD9N0050SP5) requires that the remaining
skill documentation agree with the implemented acceptance-criteria behaviour:

- criteria are read **table-first** from the worklog ``acceptance_criteria``
  table through ``wl ac show <id> --json``;
- a store that has not run ``wl doctor upgrade`` keeps working through the
  documented ``## Acceptance Criteria`` prose fallback implemented once in
  ``skill/shared/tree_coverage.py::fetch_acceptance_criteria``;
- the reader marks rows ``source="table"`` or ``source="prose"`` so a session
  can tell which path supplied its criteria;
- **status is advisory** (ContextHub decision Q3, table delivered by
  ``WL-0MWXBHODR002ZLJG``): no skill gates closure on AC status.

``skill/implement/SKILL.md``, its reference and ``skill/report/SKILL.md`` are
covered by their own suites (``skill/implement/tests/test_ac_table_read_docs.py``
and the report AC-table tests); this module pins the plan and intake skill docs
and the two reference docs named by the work item.

The documents are read as text on purpose: the contract under test *is* the
wording an agent sees. Source constants are imported so a renamed reader marker
fails here instead of silently leaving the guidance stale.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (REPO_ROOT, _SKILLS_ROOT):
    if str(_path) in sys.path:
        sys.path.remove(str(_path))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(1, str(_SKILLS_ROOT))

from shared.tree_coverage import AC_SOURCE_PROSE, AC_SOURCE_TABLE

PLAN_SKILL = REPO_ROOT / "skill" / "plan" / "SKILL.md"
INTAKE_SKILL = REPO_ROOT / "skill" / "intake" / "SKILL.md"
PLAN_REFERENCE = REPO_ROOT / "docs" / "dev" / "plan-skill-reference.md"
AUDIT_REFERENCE = REPO_ROOT / "docs" / "dev" / "audit-skill-reference.md"
README = REPO_ROOT / "README.md"

#: The CLI invocation the shared reader runs for table-backed criteria.
AC_TABLE_COMMAND = "wl ac show"
#: The migration command whose absence selects the prose fallback.
MIGRATION_COMMAND = "wl doctor upgrade"
#: The ContextHub item that delivers the AC table (foreign dependency).
CONTEXTHUB_AC_TABLE = "WL-0MWXBHODR002ZLJG"
#: The reader marker literals a doc must show, built from the source constants.
TABLE_MARKER = f'source="{AC_SOURCE_TABLE}"'
PROSE_MARKER = f'source="{AC_SOURCE_PROSE}"'


def _read(path: Path) -> str:
    assert path.exists(), f"document not found at {path}"
    return path.read_text(encoding="utf-8")


def _assert_table_read_and_fallback(doc: str, label: str) -> None:
    """Shared contract: table read, documented fallback, source markers."""
    assert AC_TABLE_COMMAND in doc, (
        f"{label} must document the `{AC_TABLE_COMMAND} <id> --json` table read"
    )
    assert "acceptance_criteria" in doc, (
        f"{label} must name the worklog acceptance_criteria table"
    )
    assert "fallback" in doc.lower(), (
        f"{label} must document the prose fallback for an un-migrated store"
    )
    assert MIGRATION_COMMAND in doc, (
        f"{label} must name the migration (`{MIGRATION_COMMAND}`) whose "
        "absence selects the fallback"
    )
    assert TABLE_MARKER in doc and PROSE_MARKER in doc, (
        f"{label} must name the reader's source markers "
        f"({TABLE_MARKER} / {PROSE_MARKER})"
    )


def _assert_advisory_caveat(doc: str, label: str) -> None:
    """Shared contract: status is advisory; no closure gating."""
    assert "advisory" in doc.lower(), (
        f"{label} must state that per-criterion AC status is advisory"
    )
    assert "no skill gates closure on ac status" in doc.lower(), (
        f"{label} must state explicitly that no skill gates closure on AC "
        "status (back-filled criteria start `unmet`)"
    )


def test_plan_skill_reads_the_table_with_a_prose_fallback() -> None:
    """AC1: the plan skill's AC guidance starts from the table."""
    skill = _read(PLAN_SKILL)

    _assert_table_read_and_fallback(skill, "skill/plan/SKILL.md")
    assert "cite" in skill.lower() and "id" in skill, (
        "skill/plan/SKILL.md must tell the session to cite criteria by their "
        "stable row id rather than treating ACs as a prose checklist"
    )


def test_plan_skill_states_ac_status_is_advisory() -> None:
    """AC3: the advisory caveat appears wherever plan describes ACs."""
    _assert_advisory_caveat(_read(PLAN_SKILL), "skill/plan/SKILL.md")


def test_intake_skill_reads_the_table_with_a_prose_fallback() -> None:
    """AC1: the intake skill's AC guidance starts from the table."""
    skill = _read(INTAKE_SKILL)

    _assert_table_read_and_fallback(skill, "skill/intake/SKILL.md")
    assert "cite" in skill.lower() and "id" in skill, (
        "skill/intake/SKILL.md must tell the session to cite criteria by their "
        "stable row id rather than treating ACs as a prose checklist"
    )


def test_intake_skill_states_ac_status_is_advisory() -> None:
    """AC3: the advisory caveat appears wherever intake describes ACs."""
    _assert_advisory_caveat(_read(INTAKE_SKILL), "skill/intake/SKILL.md")


def test_plan_reference_matches_the_implemented_behaviour() -> None:
    """AC2: the plan reference reflects the shared reader and fallback."""
    reference = _read(PLAN_REFERENCE)

    _assert_table_read_and_fallback(reference, "docs/dev/plan-skill-reference.md")
    _assert_advisory_caveat(reference, "docs/dev/plan-skill-reference.md")
    assert "fetch_acceptance_criteria" in reference, (
        "the plan reference must point at the shared reader "
        "(fetch_acceptance_criteria) so the fallback is implemented once"
    )
    assert CONTEXTHUB_AC_TABLE in reference, (
        "the plan reference must cross-reference the ContextHub dependency "
        f"({CONTEXTHUB_AC_TABLE}) that delivers the AC table"
    )
    # Coverage compares rows by identity when both sides are table-backed.
    assert "row identity" in reference, (
        "the plan reference must document that table-backed criteria are "
        "compared by row identity, not fuzzy similarity"
    )
    assert "met" in reference.lower(), (
        "the plan reference must document that a `met` parent criterion is "
        "never reported as an uncovered gap"
    )


def test_readme_ac_terminology_points_at_the_table_and_advisory_status() -> None:
    """AC2/AC3: the README's AC terminology reflects the implemented read."""
    readme = _read(README)

    assert AC_TABLE_COMMAND in readme, (
        f"README.md must document the `{AC_TABLE_COMMAND} <id> --json` table read"
    )
    assert "acceptance_criteria" in readme, (
        "README.md must name the worklog acceptance_criteria table"
    )
    assert "fallback" in readme.lower(), (
        "README.md must document the prose fallback for an un-migrated store"
    )
    assert MIGRATION_COMMAND in readme, (
        f"README.md must name the migration (`{MIGRATION_COMMAND}`) whose "
        "absence selects the fallback"
    )
    assert "fetch_acceptance_criteria" in readme, (
        "README.md must point at the shared reader rather than a re-implemented "
        "fallback"
    )
    assert TABLE_MARKER in readme and PROSE_MARKER in readme, (
        "README.md must name the reader's source markers "
        f"({TABLE_MARKER} / {PROSE_MARKER})"
    )
    _assert_advisory_caveat(readme, "README.md")
    assert CONTEXTHUB_AC_TABLE in readme, (
        "README.md must cross-reference the ContextHub dependency "
        f"({CONTEXTHUB_AC_TABLE}) that delivers the AC table"
    )


def test_audit_reference_is_consistent_with_the_shared_reader() -> None:
    """AC2/AC3: the audit reference names the reader, table and advisory rule."""
    reference = _read(AUDIT_REFERENCE)

    assert AC_TABLE_COMMAND in reference, (
        f"the audit reference must document the `{AC_TABLE_COMMAND}` table read"
    )
    assert "fetch_acceptance_criteria" in reference, (
        "the audit reference must point at the shared reader"
    )
    assert TABLE_MARKER in reference and PROSE_MARKER in reference, (
        "the audit reference must name the reader's source markers "
        f"({TABLE_MARKER} / {PROSE_MARKER})"
    )
    _assert_advisory_caveat(reference, "docs/dev/audit-skill-reference.md")
    assert CONTEXTHUB_AC_TABLE in reference, (
        "the audit reference must cross-reference the ContextHub dependency "
        f"({CONTEXTHUB_AC_TABLE}) that delivers the AC table"
    )
