"""Smoke test for the audit skill documentation.

Verifies that SKILL.md contains the canonical runner invocations and report header
required by downstream consumers (persist_audit, agents).
"""
from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_MD = REPO_ROOT / "skill" / "audit" / "SKILL.md"
AUDIT_REFERENCE_MD = REPO_ROOT / "docs" / "dev" / "audit-skill-reference.md"
SHIP_REFERENCE_MD = (
    REPO_ROOT / "skill" / "ship" / "docs" / "dev" / "ship-skill-reference.md"
)
AUDIT_RUNNER_PY = REPO_ROOT / "skill" / "audit" / "scripts" / "audit_runner.py"


def _skill_md_text() -> str:
    return SKILL_MD.read_text(encoding="utf-8")


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class TestAuditSkillDoc:
    """Assert the runner contract is documented in SKILL.md."""

    def test_issue_invocation_present(self):
        """SKILL.md must document audit_runner.py issue."""
        assert "audit_runner.py issue" in _skill_md_text()

    def test_project_invocation_present(self):
        """SKILL.md must document audit_runner.py project."""
        assert "audit_runner.py project" in _skill_md_text()

    def test_ready_to_close_header_present(self):
        """SKILL.md must document the canonical Ready to close: header."""
        assert "Ready to close:" in _skill_md_text()

    def test_no_legacy_step_procedure(self):
        """Legacy 8-step procedure must be removed."""
        text = _skill_md_text()
        # The old doc had numbered steps like "1. Detect whether", "2. If no work item", etc.
        # The new doc should not have the old step markers
        assert "## Steps" not in text
        assert "Deep code review of acceptance criteria (parent work item)" not in text
        assert "Deep code review of children" not in text

    def test_do_not_persist_flag_documented(self):
        """SKILL.md must document the --do-not-persist flag."""
        text = _skill_md_text()
        assert "--do-not-persist" in text

    def test_pi_bin_flag_documented(self):
        """SKILL.md must document the --pi-bin flag."""
        text = _skill_md_text()
        assert "--pi-bin" in text

    def test_model_flag_documented(self):
        """SKILL.md must document the --model flag."""
        text = _skill_md_text()
        assert "--model" in text

    def test_debug_log_flag_documented(self):
        """SKILL.md must document the --debug-log flag."""
        text = _skill_md_text()
        assert "--debug-log" in text

    def test_model_source_flag_documented(self):
        """SKILL.md must document the --model-source flag."""
        text = _skill_md_text()
        assert "--model-source" in text
        assert "remote" in text or "local" in text

    def test_model_source_choices_documented(self):
        """SKILL.md must mention remote and local as choices for --model-source."""
        text = _skill_md_text()
        assert "remote" in text.lower()
        assert "local" in text.lower()

    def test_exit_codes_documented(self):
        """SKILL.md must document exit code semantics."""
        text = _skill_md_text()
        assert "Exit Codes" in text or "exit code" in text.lower()

    def test_section_order_documented(self):
        """SKILL.md must document the canonical section order for issue mode."""
        text = _skill_md_text()
        assert "## Summary" in text
        assert "## Acceptance Criteria Status" in text
        assert "## Children Status" in text

    def test_scripts_section_only_runner_and_persist(self):
        """Scripts section must only reference audit_runner.py and persist_audit.py."""
        text = _skill_md_text()
        assert "audit_runner.py" in text
        assert "persist_audit.py" in text


class TestAuditSkillReadyToCloseCriteria:
    """Assert that SKILL.md contains correct ready-to-close criteria guidance
    for the model, particularly that children in `in_review` stage do NOT block
    closure and that extraneous release-process constraints are prohibited."""

    def test_in_review_children_acceptable(self):
        """SKILL.md must state that children in in_review stage are acceptable and do NOT block closure."""
        text = _skill_md_text()
        # Check for explicit language that in_review children don't block closure
        assert "in_review" in text
        assert "do NOT block closure" in text or "does not block closure" in text or "do not block closure" in text.lower()

    def test_in_review_or_done_stage_acceptable(self):
        """SKILL.md must mention in_review or done as acceptable child stages."""
        text = _skill_md_text()
        assert "in_review" in text and "done" in text
        # Verify the ready-to-close criteria explicitly lists in_review/done as acceptable
        assert "in_review" in text and "done" in text

    def test_no_release_process_in_audit_verdict(self):
        """SKILL.md must prohibit adding release-process constraints like 'must be merged to main' in audit verdicts."""
        text = _skill_md_text()
        # The SKILL.md must include a clear statement that release-process
        # constraints (e.g., "must be merged to main") are NOT an audit concern
        # and must not appear in audit verdicts
        has_explicit_prohibition = (
            "release process" in text.lower()
            or "merged to main" in text.lower()
            or "release constraints" in text.lower()
        )
        has_prohibition_marker = (
            "MUST NOT" in text
            or "DO NOT" in text
            or "must not" in text
            or "do not" in text
        )
        # Check either they're together in context, or the intent is clearly communicated
        if has_explicit_prohibition:
            assert has_prohibition_marker, (
                "If release process is mentioned, there must be a prohibition marker"
            )
        else:
            # The release process might not be explicitly named, but there must be
            # a clear prohibition against adding constraints outside the defined criteria
            assert "not an audit concern" in text.lower() or "not a closure constraint" in text.lower()

    def test_guidance_for_models_includes_ready_to_close(self):
        """The Guidance for models section must reference the ready-to-close criteria."""
        text = _skill_md_text()
        # Find the Guidance for models section
        guidance_idx = text.find("## Guidance for models")
        assert guidance_idx >= 0, "Guidance for models section must exist"
        # The section after this point should contain a reference to ready-to-close logic
        guidance_section = text[guidance_idx:]
        assert "ready-to-close" in guidance_section.lower() or "Ready to close" in guidance_section

    def test_phase1_children_stage_check_documented_in_guidance(self):
        """The Guidance for models section must document that Phase 1 includes a children stage check."""
        text = _skill_md_text()
        guidance_idx = text.find("## Guidance for models")
        assert guidance_idx >= 0
        guidance_section = text[guidance_idx:]
        assert "Phase 1" in guidance_section
        assert "children" in guidance_section.lower()


class TestAuditSkillSafetyInstructions:
    """Assert that SKILL.md contains critical safety instructions that
    prevent models from modifying work items during audit evaluation."""

    def test_safety_designation_present(self):
        """SKILL.md must include a safety designation with permitted/forbidden actions."""
        text = _skill_md_text()
        # Must have some safety designation about what is and isn't allowed
        assert any(marker in text for marker in ["READ-ONLY", "MUST NOT", "⚠️"])

    def test_no_close_modify_create_delete_prohibition(self):
        """SKILL.md must prohibit closing, modifying, creating, or deleting work items."""
        text = _skill_md_text()
        assert "Do NOT close" in text or "Do NOT modify" in text or "Do NOT create" in text or "Do NOT delete" in text

    def test_no_wl_state_commands_prohibition(self):
        """SKILL.md must prohibit executing wl commands that change state."""
        text = _skill_md_text()
        assert "wl" in text
        assert "state-modifying" in text or "change state" in text

    def test_structured_markdown_report_instruction(self):
        """SKILL.md must instruct the model to produce only a structured markdown report."""
        text = _skill_md_text()
        assert "structured markdown report" in text or "structured evaluation report" in text

    def test_ambiguity_return_instruction(self):
        """SKILL.md must instruct the model to return immediately if ambiguity is detected."""
        text = _skill_md_text()
        assert "ambiguity" in text.lower()
        assert "return immediately" in text.lower()

    def test_refuse_state_modifying_commands(self):
        """SKILL.md must instruct the model to refuse state-modifying wl commands."""
        text = _skill_md_text()
        assert "refuse" in text.lower()
        assert "wl" in text


class TestAuditSkillWorkItemIdDetection:
    """Assert that SKILL.md contains explicit work item ID detection instructions."""

    def test_regex_pattern_present(self):
        """SKILL.md must include explicit regex for work item ID detection."""
        text = _skill_md_text()
        assert "[A-Z]{2}-[A-Z0-9]+" in text or "[A-Z]{2}-[A-Z0-9]+\\b" in text

    def test_pre_flight_affirmation_present(self):
        """SKILL.md must include a pre-flight affirmation step."""
        text = _skill_md_text()
        assert "Pre-flight affirmation" in text

    def test_verification_guard_present(self):
        """SKILL.md must include the pre-flight affirmation guard text."""
        text = _skill_md_text()
        assert "Pass --force to bypass this pre-flight guard" in text

    def test_scan_match_branch_structure(self):
        """SKILL.md must use active 'scan → match → branch' structure."""
        text = _skill_md_text()
        assert "Scan for a work item ID" in text
        assert "No ID found" in text
        assert "ID found" in text

    def test_item_level_routes_to_wl_show(self):
        """SKILL.md must route item-level audits to `wl show`."""
        text = _skill_md_text()
        # Verify the item-level path references wl show with children
        assert "wl show" in text
        assert "--children" in text

    def test_project_level_routes_to_wl_list(self):
        """SKILL.md must route project-level audits to `wl list`."""
        text = _skill_md_text()
        assert "wl list" in text
        assert "wl in_progress" in text


class TestFingerprintSchemaTransitionDocs:
    """The schema-2 -> schema-3 transition must be documented consistently.

    These assertions pin the accepted-schema set and both versioned marker
    lines so a later edit cannot quietly reintroduce a v2-only statement. They
    cover every surface the freshness contract is written to: the audit skill,
    the audit reference, the ship reference and the runner docstrings.
    """

    def test_skill_md_documents_accepted_schema_set(self):
        text = _skill_md_text()
        assert "{2, 3}" in text
        assert "AUDIT_CONTENT_FINGERPRINT_SCHEMAS" in text

    def test_skill_md_documents_both_marker_versions(self):
        text = _skill_md_text()
        assert "Audit content fingerprint (v2):" in text
        assert "Audit content fingerprint (v3):" in text

    def test_skill_md_documents_schema3_ac_rows_and_advisory_status(self):
        text = _skill_md_text()
        assert "acceptance_criteria" in text
        assert "position" in text
        assert "advisory" in text.lower()
        assert "never gates closure" in text.lower()

    def test_skill_md_documents_schema2_retention(self):
        text = _skill_md_text()
        assert "retained only until ContextHub" in text

    def test_skill_md_active_prefix_is_not_v2_only(self):
        text = _skill_md_text()
        assert "v2 only" not in text.lower()
        assert (
            'AUDIT_CONTENT_FINGERPRINT_PREFIX = "Audit content fingerprint (v2): "'
            not in text
        )

    def test_audit_reference_documents_schema_set_and_markers(self):
        text = _read_text(AUDIT_REFERENCE_MD)
        assert "{2, 3}" in text
        assert "accepted-schema set" in text.lower()
        assert "Audit content fingerprint (v2):" in text
        assert "Audit content fingerprint (v3):" in text
        assert "AUDIT_CONTENT_FINGERPRINT_SCHEMAS" in text
        assert "AUDIT_CONTENT_FINGERPRINT_PREFIXES" in text

    def test_audit_reference_documents_schema3_payload(self):
        text = _read_text(AUDIT_REFERENCE_MD)
        assert "acceptance_criteria" in text
        assert "position" in text

    def test_audit_reference_documents_retention_and_advisory(self):
        text = _read_text(AUDIT_REFERENCE_MD)
        assert "retained only until ContextHub" in text
        assert "dropped by a later work item" in text
        assert "advisory" in text.lower()
        assert "never gates closure" in text.lower()

    def test_audit_reference_documents_migration_and_check_freshness(self):
        text = _read_text(AUDIT_REFERENCE_MD)
        assert "Only one re-audit per legacy item" in text
        assert "check-freshness" in text
        assert "hasFingerprint" in text
        assert "declared fingerprint schema unsupported" in text

    def test_audit_reference_does_not_claim_v2_only(self):
        text = _read_text(AUDIT_REFERENCE_MD)
        assert "v2 only" not in text.lower()
        assert "schema 2 only" not in text.lower()
        assert (
            'AUDIT_CONTENT_FINGERPRINT_PREFIX = "Audit content fingerprint (v2): "'
            not in text
        )

    def test_ship_reference_documents_both_markers(self):
        text = _read_text(SHIP_REFERENCE_MD)
        assert "Audit content fingerprint (v2):" in text
        assert "Audit content fingerprint (v3):" in text
        assert "AUDIT_CONTENT_FINGERPRINT_PREFIXES" in text
        assert "both" in text.lower()

    def test_ship_reference_does_not_claim_v2_only(self):
        text = _read_text(SHIP_REFERENCE_MD)
        assert "v2 only" not in text.lower()

    def test_runner_docstrings_document_accepted_set_and_markers(self):
        text = _read_text(AUDIT_RUNNER_PY)
        assert "_AUDIT_CONTENT_FINGERPRINT_SCHEMAS = frozenset({2, 3})" in text
        assert "AUDIT_CONTENT_FINGERPRINT_PREFIXES" in text
        assert "(v2)" in text
        assert "(v3)" in text
        assert "acceptance_criteria" in text


class TestAuditSkillImperativeDirective:
    """Assert that SKILL.md frontmatter description contains imperative
    execution directives that prevent permission-asking behavior."""

    @staticmethod
    def _extract_description(text: str) -> str:
        """Extract the description field from YAML frontmatter."""
        if text.startswith("---"):
            end = text.find("---", 3)
            if end != -1:
                frontmatter = text[3:end].strip()
                for line in frontmatter.split("\n"):
                    if line.startswith("description:"):
                        # Handle both quoted and unquoted values
                        val = line[12:].strip().strip('"')
                        return val
        return ""

    def test_description_contains_immediately(self):
        """The description must contain an immediate execute directive."""
        text = _skill_md_text()
        desc = self._extract_description(text)
        # Must contain imperative language telling the model to execute immediately
        assert "immediately" in desc.lower() or "EXECUTE" in desc

    def test_description_does_not_ask_permission(self):
        """The description must instruct the model to NOT ask permission."""
        text = _skill_md_text()
        desc = self._extract_description(text)
        # Must explicitly tell the model NOT to ask permission
        assert "Do NOT ask" in desc or "do not ask" in desc.lower()

    def test_description_starts_with_imperative(self):
        """The description must start with an imperative execution command."""
        text = _skill_md_text()
        desc = self._extract_description(text)
        # The description should start with an imperative verb
        assert desc.startswith(("EXECUTE", "Execute", "Run"))


class TestAuditSkillBodyExecutionDirective:
    """Assert that SKILL.md body starts with an EXECUTION DIRECTIVE section
    immediately after the # Audit heading, before any other content.
    This ensures the model sees the directive first when the skill is loaded."""

    def test_body_has_execution_directive_section(self):
        """The body must contain an EXECUTION DIRECTIVE section."""
        text = _skill_md_text()
        # Check for the execution directive heading
        assert "EXECUTION DIRECTIVE" in text, (
            "SKILL.md body must have an EXECUTION DIRECTIVE section"
        )

    def test_execution_directive_is_before_overview(self):
        """The EXECUTION DIRECTIVE must appear before ## Overview."""
        text = _skill_md_text()
        directive_pos = text.find("EXECUTION DIRECTIVE")
        overview_pos = text.find("## Overview")
        assert directive_pos != -1, "EXECUTION DIRECTIVE section not found"
        assert overview_pos != -1, "## Overview not found"
        assert directive_pos < overview_pos, (
            "EXECUTION DIRECTIVE must appear before ## Overview in the body"
        )

    def test_execution_directive_contains_execute_immediately(self):
        """The EXECUTION DIRECTIVE must tell the model to execute immediately."""
        text = _skill_md_text()
        directive_start = text.find("EXECUTION DIRECTIVE")
        # Find the end of the directive section (next ## heading or end of text)
        overview_start = text.find("## Overview")
        if overview_start > directive_start:
            directive_section = text[directive_start:overview_start]
        else:
            directive_section = text[directive_start:]
        assert "Execute immediately" in directive_section or "EXECUTE immediately" in text, (
            "Directive must instruct immediate execution"
        )

    def test_execution_directive_contains_do_not_ask(self):
        """The EXECUTION DIRECTIVE must tell the model to NOT ask permission."""
        text = _skill_md_text()
        directive_start = text.find("EXECUTION DIRECTIVE")
        overview_start = text.find("## Overview")
        if overview_start > directive_start:
            directive_section = text[directive_start:overview_start]
        else:
            directive_section = text[directive_start:]
        assert "Do NOT ask" in directive_section, (
            "Directive must say 'Do NOT ask' to prevent permission-seeking"
        )

    def test_execution_directive_mentions_skill_invocation(self):
        """The directive must reference /skill:audit to connect it to the invocation mechanism."""
        text = _skill_md_text()
        assert "/skill:audit" in text, (
            "Directive must reference /skill:audit to anchor the invocation context"
        )

    def test_body_directive_is_prominent_first_content(self):
        """The EXECUTION DIRECTIVE must appear early, ideally as the first
        substantive content after the # Audit heading."""
        text = _skill_md_text()
        # Find the text between # Audit and first ## section heading
        audit_heading = text.find("# Audit")
        # The first ## heading after # Audit should be EXECUTION DIRECTIVE
        first_heading_after_audit_start = text.find("##", audit_heading)
        if first_heading_after_audit_start != -1:
            next_newline = text.find("\n", first_heading_after_audit_start)
            first_heading_line = text[first_heading_after_audit_start:next_newline].strip() if next_newline != -1 else ""
            assert "EXECUTION DIRECTIVE" in first_heading_line, (
                f"First section after # Audit must be EXECUTION DIRECTIVE, got: {first_heading_line}"
            )

class TestCrossRepoSymlinkScopeDocs:
    """A symlinked ``skill/**`` makes the default scope silently wrong.

    WL-0MXMR5XSF002KKJF documents the failure mode recorded by
    WL-0MXMGGFT900783BE: ContextHub's ``skill/shared`` symlinks to
    ``~/.pi/agent/skills/shared`` (a SorraAgents checkout), so a touched path
    *exists* in the worklog-owner root through the symlink while being
    untracked in that repository's git. The existence probe that used to
    "prove" the scope was correct therefore passed, the merge gate found no
    commits/branch and fail-opened, and the audit published a fully-cited
    verdict about a tree the item never touched.

    These assertions pin the guidance an operator or audit agent needs — the
    failure mode, the detection signal, the scope-evidence abort guard and the
    ``--code-root`` remedy — while keeping the ``--code-root`` suppression
    contract (WL-0MWZI6QJ1004FKHI) intact.
    """

    _SECTION_HEADING = "### Explicit code-repository root for cross-repo items"

    def _code_root_section(self) -> str:
        """Return the reference's whole cross-repo ``--code-root`` section."""
        text = _read_text(AUDIT_REFERENCE_MD)
        start = text.find(self._SECTION_HEADING)
        assert start != -1, (
            "audit-skill-reference.md must keep the cross-repo --code-root "
            "section (WL-0MXMR5XSF002KKJF)"
        )
        end = text.find("\n### ", start + len(self._SECTION_HEADING))
        return text[start:] if end == -1 else text[start:end]

    def _symlink_block(self) -> str:
        """Return the symlinked-``skill/**`` guidance block."""
        section = self._code_root_section()
        start = section.find("Symlinked `skill/**`")
        assert start != -1, (
            "the cross-repo section must document the symlinked skill/** "
            "failure mode (WL-0MXMR5XSF002KKJF)"
        )
        return section[start:]

    def test_reference_names_symlink_escape_and_silently_wrong_scope(self):
        block = self._symlink_block()
        assert "skill/shared" in block
        assert "~/.pi/agent/skills" in block
        assert "symlink" in block.lower()
        assert "silently" in block.lower() or "silent" in block.lower()

    def test_reference_rejects_existence_as_scope_proof(self):
        """FAIL criterion: existence in the owning root must not read as proof."""
        block = self._symlink_block()
        assert "does not prove" in block
        assert "untracked" in block

    def test_reference_names_the_detection_signal(self):
        block = self._symlink_block()
        assert "git ls-files" in block
        assert "no commits/branch" in block
        assert "Scope verification: could not be verified" in block

    def test_reference_names_the_code_root_remedy(self):
        block = self._symlink_block()
        assert "--code-root" in block
        assert "Audit scope error" in block

    def test_reference_documents_scope_evidence_guard_contract(self):
        section = self._code_root_section()
        assert "_detect_scope_evidence_error" in section
        assert "merge_gate_no_evidence" in section
        assert "AuditScopeError" in section
        # Trigger shape: fail closed only on positive evidence, fail open
        # otherwise.
        assert "fail open" in section.lower()
        assert "positive evidence" in section.lower()
        # Zero model calls before the abort.
        assert "zero" in section.lower()

    def test_reference_guard_evaluates_effective_audited_root(self):
        """A correct --code-root must suppress the guard (WL-0MWZI6QJ1004FKHI)."""
        section = self._code_root_section()
        assert "effective audited root" in section
        assert "WL-0MWZI6QJ1004FKHI" in section
        assert "suppress" in section.lower()

    def test_reference_records_guard_beside_cross_repo_preflight(self):
        """The guard is additive: the existing pre-flight keeps its contract."""
        section = self._code_root_section()
        assert "additive" in section.lower()
        assert "_detect_cross_repo_scope_error" in section

    def test_skill_md_condenses_symlink_failure_mode_guard_and_remedy(self):
        text = _skill_md_text()
        assert "skill/**" in text
        assert "symlink" in text.lower()
        assert "--code-root" in text
        assert "Audit scope error" in text
        # The condensed note stays a model-facing brief: it must not restate
        # the reference's trigger-shape detail.
        assert "_detect_scope_evidence_error" not in text
        assert "merge_gate_no_evidence" not in text

    def test_reference_audit_scope_section_documents_unresolved_statement(self):
        """The ## Audit Scope report contract carries the unresolved-scope line."""
        text = _read_text(AUDIT_REFERENCE_MD)
        assert "Scope verification: could not be verified" in text
        assert "Unresolved-scope statement" in text
