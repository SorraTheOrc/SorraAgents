"""Doc-contract tests for the scope-aware freshness gate (WL-0MXMR10K6008X2UD).

The parent item (WL-0MXMGG527008Y8GI AC6) requires the scope component, the
pre-F3 ordering and the fail-safe rules to be documented so the next operator
does not rediscover the failure mode. This module pins the documentation
surfaces:

- ``docs/dev/audit-skill-reference.md`` § Freshness Gate documents the scope
  component (outside the digest), repository-identity normalisation and
  worktree parity, the pre-F3 ordering, the fail-safe rules, the one-time
  re-audit wave and the probe's ``--code-root`` / ``AUDIT_CODE_ROOT`` contract.
- ``skill/audit/SKILL.md`` § Freshness Gate carries the concise scope +
  ordering bullet.
- The ``check-freshness --help`` text and the ship-gate docs do not drift from
  those documented statements.

The behaviour itself is covered next to the code
(``skill/audit/tests/test_audit_runner_freshness.py``,
``test_audit_runner_scope_precheck.py`` and
``test_audit_runner_check_freshness.py``) — this module only pins the docs.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_AUDIT_DOC = _REPO_ROOT / "docs" / "dev" / "audit-skill-reference.md"
_AUDIT_SKILL = _REPO_ROOT / "skill" / "audit" / "SKILL.md"
_AUDIT_RUNNER = _REPO_ROOT / "skill" / "audit" / "scripts" / "audit_runner.py"
_SHIP_DOCS = (
    _REPO_ROOT / "docs" / "dev" / "ship-skill-reference.md",
    _REPO_ROOT / "skill" / "ship" / "docs" / "dev" / "ship-skill-reference.md",
)


def _normalised(path: Path) -> str:
    """Collapse whitespace so assertions survive line rewrapping."""
    assert path.exists(), f"doc not found at {path}"
    return " ".join(path.read_text(encoding="utf-8").split())


def _freshness_section(path: Path) -> str:
    """Return the whole ``## Freshness Gate`` section of *path* (normalised)."""
    text = path.read_text(encoding="utf-8")
    heading = "## Freshness Gate"
    start = text.find(heading)
    assert start != -1, f"{path} must keep its Freshness Gate section"
    end = text.find("\n## ", start + len(heading))
    section = text[start:] if end == -1 else text[start:end]
    return " ".join(section.split())


class TestFreshnessGateReferenceDocs:
    """AC2/AC4: the reference doc documents the scope component completely."""

    def test_scope_component_sits_outside_the_digest(self):
        section = _freshness_section(_AUDIT_DOC)
        assert "Scope component" in section
        assert "outside the digest" in section
        assert "outside the content fingerprint" in section
        assert "zero git calls" in section

    def test_repository_identity_normalisation_and_worktree_parity(self):
        section = _freshness_section(_AUDIT_DOC)
        assert "repository identity" in section
        assert "git rev-parse --git-common-dir" in section
        assert "worktree parity" in section
        assert "same repository" in section

    def test_pre_f3_ordering(self):
        section = _freshness_section(_AUDIT_DOC)
        assert "_stored_audit_scope_precheck" in section
        assert "Pre-F3 ordering" in section
        assert "before the green-run/F3 suite resolution" in section

    def test_fail_safe_rules(self):
        section = _freshness_section(_AUDIT_DOC)
        assert "stored audit scope not recorded" in section
        assert "<unavailable>" in section
        assert "fail stale, never fail fresh" in section
        assert "audit scope changed: recorded" in section
        assert "audit scope could not be determined" in section

    def test_probe_code_root_and_env_contract(self):
        section = _freshness_section(_AUDIT_DOC)
        assert "--code-root" in section
        assert "AUDIT_CODE_ROOT" in section
        assert "_resolve_audit_scope_root" in section

    def test_one_time_re_audit_wave_recorded_as_expected(self):
        section = _freshness_section(_AUDIT_DOC)
        assert "One-time re-audit wave" in section
        assert "bounded" in section.lower()
        assert "self-healing" in section.lower()
        assert "no config escape hatch" in section.lower()


class TestFreshnessGateSkillDocs:
    """AC3: SKILL.md carries the concise scope + ordering bullet."""

    def test_skill_md_scope_bullet_and_ordering(self):
        section = _freshness_section(_AUDIT_SKILL)
        assert "Scope component" in section
        assert "repository identity" in section
        assert "git rev-parse --git-common-dir" in section
        assert "before" in section and "F3 suite resolution" in section
        assert "_stored_audit_scope_precheck" in section
        assert "--code-root" in section and "AUDIT_CODE_ROOT" in section
        assert "stored audit scope not recorded" in section


class TestFreshnessGateHelpAndShipDocs:
    """AC5: no drift between the probe --help text, docs and ship-gate docs."""

    def test_check_freshness_help_matches_docs(self):
        def _help(*args: str) -> str:
            proc = subprocess.run(
                [sys.executable, str(_AUDIT_RUNNER), *args, "--help"],
                capture_output=True, text=True, check=False, timeout=120,
            )
            assert proc.returncode == 0, proc.stderr
            return " ".join(proc.stdout.split())

        subcommand_help = _help("check-freshness")
        assert "--code-root" in subcommand_help
        assert "AUDIT_CODE_ROOT" in subcommand_help
        assert "scope" in subcommand_help.lower()
        runner_help = _help()
        assert "recorded audit scope" in runner_help
        reference = _freshness_section(_AUDIT_DOC)
        assert "--code-root" in reference and "AUDIT_CODE_ROOT" in reference
        assert "recorded audit scope" in reference.lower()
        skill = _freshness_section(_AUDIT_SKILL)
        assert "--code-root" in skill and "AUDIT_CODE_ROOT" in skill

    def test_ship_gate_docs_mention_probe_scope_where_release_gate_affected(self):
        for path in _SHIP_DOCS:
            doc = _normalised(path)
            assert "--code-root" in doc
            assert "scope-aware since WL-0MXMR0ZK800463B6" in doc
            assert "the release gate does not pass a code root yet" in doc
