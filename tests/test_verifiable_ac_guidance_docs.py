"""Doc contract: verifiable acceptance-criteria guidance across plan/audit/implement.

SA-0MY1K5AP50053DHL AC1/AC2/AC5: the plan, audit and implement skills (and
their references) define verifiable AC wording — observable behaviour, never
bare paths/file-modification lists, no retired-symbol requirements, red-first
evidence recorded as a comment — and the audit verdict guidance treats an
unchanged Key File as not, by itself, evidence of a partial behavioural AC.
The lightweight lint (``skill/shared/ac_verifiability.py``) is documented for
plan and audit time.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

PLAN_SKILL = REPO_ROOT / "skill" / "plan" / "SKILL.md"
AUDIT_SKILL = REPO_ROOT / "skill" / "audit" / "SKILL.md"
IMPLEMENT_SKILL = REPO_ROOT / "skill" / "implement" / "SKILL.md"
PLAN_REFERENCE = REPO_ROOT / "docs" / "dev" / "plan-skill-reference.md"
AUDIT_REFERENCE = REPO_ROOT / "docs" / "dev" / "audit-skill-reference.md"
IMPLEMENT_REFERENCE = REPO_ROOT / "docs" / "dev" / "implement-skill-reference.md"

_LINT_CMD = "skill/shared/ac_verifiability.py"
_SKILL_LINT_CMD = "$(skill_path shared)/ac_verifiability.py"


def _read(path: Path) -> str:
    assert path.exists(), f"document not found at {path}"
    return path.read_text(encoding="utf-8")


def _squash(text: str) -> str:
    return " ".join(text.split())


class TestPlanSkillGuidance:
    def test_plan_skill_requires_verifiable_ac_wording(self):
        text = _squash(_read(PLAN_SKILL))
        assert "observable" in text.lower()
        assert "bare file path" in text.lower() or "bare path" in text.lower()
        assert "file-modification list" in text.lower()
        assert "retired-symbol" in text.lower() or "retired symbol" in text.lower()
        assert "red-first" in text.lower()
        assert "comment" in text.lower()

    def test_plan_skill_documents_the_lint_command(self):
        text = _read(PLAN_SKILL)
        assert _SKILL_LINT_CMD in text
        assert "--work-item-id" in text


class TestAuditSkillGuidance:
    def test_audit_verdict_guidance_handles_unchanged_key_files(self):
        text = _squash(_read(AUDIT_SKILL)).lower()
        assert "unchanged" in text
        assert "key file" in text or "key-file" in text
        assert "not" in text and "partial" in text
        assert "behavioural" in text and "scope" in text

    def test_audit_skill_documents_the_lint_at_audit_time(self):
        text = _read(AUDIT_SKILL)
        assert _SKILL_LINT_CMD in text


class TestImplementSkillGuidance:
    def test_implement_skill_records_red_first_evidence_as_comment(self):
        text = _squash(_read(IMPLEMENT_SKILL)).lower()
        assert "observable" in text
        assert "red-first" in text or "test-first" in text
        assert "comment" in text
        assert "file" in text and "path" in text

    def test_implement_skill_references_the_lint(self):
        assert _SKILL_LINT_CMD in _read(IMPLEMENT_SKILL)


class TestReferenceGuidance:
    def test_plan_reference_defines_verifiable_ac_rules_and_lint(self):
        text = _squash(_read(PLAN_REFERENCE))
        assert _LINT_CMD in text
        assert "bare-path" in text
        assert "retired-symbol" in text
        assert "red-first" in text
        assert "observable" in text.lower()

    def test_audit_reference_defines_key_file_evidence_rule_and_lint(self):
        text = _squash(_read(AUDIT_REFERENCE))
        assert "_KEY_FILE_EVIDENCE_RULE" in text
        assert "unchanged" in text.lower()
        assert "behavioural" in text.lower()
        assert _LINT_CMD in text

    def test_implement_reference_defines_red_first_comment_evidence(self):
        text = _squash(_read(IMPLEMENT_REFERENCE))
        assert "red-first" in text.lower() or "test-first" in text.lower()
        assert "comment" in text.lower()
        assert _LINT_CMD in text
