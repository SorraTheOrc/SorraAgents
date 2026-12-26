#!/usr/bin/env python3
"""Runner-level tests for operator-facing in-scope gap-remediation guidance.

Work item: SA-0MXLP0BJ9000E00Y — the audit skill carries permission to close
gaps in implementation.

When an audit reports unmet/partial acceptance criteria the closing sentence is
the operator's only prompt to act, so it must name the concrete remediation
path (the implement skill's worktree lifecycle) instead of an unanswerable
"would you like me to address the gaps?" question.

Scope note: this module covers the *gap-remediation guidance* only. The ruff
config remediation loop (SA-0MST01OIN008MXYT) is covered separately by
``test_audit_runner_remediation.py``.

All tests run offline against pure helpers.
"""  # noqa: EXE001
from __future__ import annotations

from pathlib import Path

# ``conftest.py`` in this directory bootstraps the skills root onto sys.path.
from audit.scripts import audit_runner

SKILL_MD = Path(__file__).resolve().parents[1] / "SKILL.md"

_READY_REPORT = (
    "Ready to close: Yes\n"
    "\n"
    "## Summary\n"
    "\n"
    "Every acceptance criterion is satisfied by the implementation.\n"
)

_NOT_READY_REPORT = (
    "Ready to close: No\n"
    "\n"
    "## Summary\n"
    "\n"
    "AC2 is unmet: the retry path is not wired.\n"
)


class TestNotReadyClosingGuidance:
    """The not-ready closing sentence carries the remediation path (AC4)."""

    def test_not_ready_sentence_names_the_implement_skill(self) -> None:
        text = audit_runner._CLOSING_NOT_READY.lower()
        assert "implement" in text, (
            "the not-ready closing sentence must name the implement-skill "
            "remediation path, not an unanswerable open question"
        )

    def test_not_ready_sentence_is_an_offer_not_a_gate(self) -> None:
        """The standing permission is informational: the offer wording stays."""
        text = audit_runner._CLOSING_NOT_READY.lower()
        assert "would you like" in text, (
            "the sentence remains an offer; the standing permission is what "
            "makes it actionable, not a confirmation gate"
        )

    def test_not_ready_sentence_records_the_scope_boundary(self) -> None:
        """Out-of-scope gaps are routed to a discovered-from work item."""
        text = audit_runner._CLOSING_NOT_READY.lower()
        assert "discovered-from" in text, (
            "the guidance must state that gaps outside the audited item's own "
            "area of influence become a discovered-from work item"
        )

    def test_get_closing_sentence_emits_guidance_for_not_ready(self) -> None:
        """AC4: a not-ready report emits the operator-facing guidance."""
        sentence = audit_runner._get_closing_sentence(_NOT_READY_REPORT)
        assert sentence == audit_runner._CLOSING_NOT_READY
        assert "implement" in sentence.lower()

    def test_get_closing_sentence_unchanged_for_ready(self) -> None:
        """A passing verdict keeps the ready-to-release closing sentence."""
        assert audit_runner._get_closing_sentence(_READY_REPORT) == (
            audit_runner._CLOSING_READY
        )

    def test_get_closing_sentence_defaults_to_not_ready_guidance(self) -> None:
        """A missing verdict line falls back to the remediation guidance."""
        sentence = audit_runner._get_closing_sentence("Ready to close: Maybe\n")
        assert sentence == audit_runner._CLOSING_NOT_READY


class TestClosingSentenceDocumentedInSkill:
    """The documented closing sentence must not drift from the emitted one."""

    def test_skill_md_closing_sentence_matches_runner_constant(self) -> None:
        text = SKILL_MD.read_text()
        documented = next(
            (line for line in text.splitlines()
             if line.strip().startswith("5. **Closing sentence**")),
            "",
        )
        assert documented, "SKILL.md must document the issue-level closing sentence"
        assert audit_runner._CLOSING_NOT_READY in documented, (
            "SKILL.md documents a not-ready closing sentence that no longer "
            "matches the sentence the runner emits"
        )
        assert audit_runner._CLOSING_READY in documented