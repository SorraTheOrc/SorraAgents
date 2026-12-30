"""Doc-contract: the audit-rejection priority escalation is documented.

SA-0MX3B6NEU0000HIK escalates a work item rejected by an audit (a genuine
explicit ``Ready to close: No`` demotion) to ``critical`` priority so it ranks
at the top of the work queue and blocks the next release at the ship skill's
critical-items gate until it is fixed. All related documentation must cover the
behaviour: the audit skill (``skill/audit/SKILL.md``), its reference
(``docs/dev/audit-skill-reference.md``) and the repository ``README.md`` —
the entry point the release documentation gate (``doc-gate.js``) requires every
shipped capability to be reachable from.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
README = REPO_ROOT / "README.md"
AUDIT_SKILL_MD = REPO_ROOT / "skill" / "audit" / "SKILL.md"
AUDIT_REFERENCE_MD = REPO_ROOT / "docs" / "dev" / "audit-skill-reference.md"


def _read(path: Path) -> str:
    assert path.exists(), f"document not found at {path}"
    return path.read_text(encoding="utf-8")


def test_readme_documents_audit_rejection_escalation():
    """README must cover the escalation, not just generic auditing."""
    text = _read(README)
    assert "Ready to close: No" in text, (
        "README.md must document that an explicit `Ready to close: No` audit "
        "rejection escalates the item to `critical` priority"
    )
    assert "critical" in text.lower(), (
        "README.md must name the critical priority the rejected item is "
        "escalated to"
    )
    # The escalation must be explained (not merely a passing mention of the
    # existing critical-items release gate).
    lower = text.lower()
    assert "escalat" in lower, (
        "README.md must describe the audit-rejection escalation to critical"
    )
    assert "never change priority" in text or "priority unchanged" in lower or (
        "never touch priority" in lower
    ), "README.md must state the non-demoting outcomes leave priority untouched"
    assert (
        "docs/dev/audit-skill-reference.md" in text
        and "skill/audit/SKILL.md" in text
    ), "README.md must link the escalation to the audit docs"


def test_audit_reference_documents_escalation_and_exceptions():
    """The audit reference must document the escalation and its exceptions."""
    text = _read(AUDIT_REFERENCE_MD)
    assert "SA-0MX3B6NEU0000HIK" in text
    assert "Escalation on 'Ready to close: No'" in text
    assert "priority `critical`" in text
    assert "Non-demoting outcomes never touch priority" in text
    assert "Lowering on 'Ready to close: Yes'" in text


def test_audit_skill_documents_escalation_and_manual_example():
    """SKILL.md must document the escalation and the manual fallback flag."""
    text = _read(AUDIT_SKILL_MD)
    assert "--priority critical" in text, (
        "SKILL.md manual remediation commands must carry --priority critical"
    )
    assert "Priority normalisation (both directions)" in text
    assert "never touch its priority" in text
