"""Regression tests for the ISC004 fix in ``_modified_criteria_note``.

Producer decision on SA-0MXAANQD4005IUG1 was to *fix* the ``ruff`` ISC004
finding (unparenthesized implicit string concatenation in a collection) in
``skill/audit/scripts/audit_runner.py`` rather than waive it.

Reformatting an implicitly concatenated literal is risk-free only if the
rendered paragraph stays byte-identical, so this module pins both halves of
the decision:

1. **Semantics preserved** — the advisory paragraph placed in the audit report
   is exactly the same text before and after the reformatting, so what a
   producer reads does not change.
2. **Finding stays fixed** — the module passes the work item's own
   ``Audit-Verification-Command``
   (``ruff check --isolated --select ISC004 <path>``).

The two are complementary: (1) would still pass if the concatenation were
broken into separate list entries, and (2) would still pass if the wording
were rewritten. Only together do they pin a pure formatting fix.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from skill.audit.scripts import audit_runner

AUDIT_RUNNER_PATH = REPO_ROOT / "skill" / "audit" / "scripts" / "audit_runner.py"

#: The advisory paragraph exactly as it appears in the report. Parenthesised so
#: this expectation does not itself trip ISC004.
EXPECTED_ADVISORY_PARAGRAPH = (
    "These criteria were re-worded from their original form (table status "
    "`modified`, reported as the audit's `adjusted` verdict — acceptable "
    "variance). The original wording and the reason are shown verbatim. "
    "This is advisory only: AC status never gates closure."
)


def _modified_criterion() -> dict:
    """A single AC result whose table status is ``modified``."""
    return {
        "text": "Docs and CLI are both updated",
        "verdict": "met",
        "table_status": "modified",
        "original_text": "Docs, CLI and CHANGELOG are updated",
        "justification": "CHANGELOG is generated at release time",
    }


class TestAdvisoryParagraphIsUnchangedByTheReformat:
    """The reformatting must not alter the paragraph readers see."""

    def test_paragraph_is_rendered_verbatim_as_one_list_entry(self):
        """The advisory sentence is one list entry with the original wording.

        Pins the fix: the four source fragments must still concatenate into a
        single paragraph. Splitting them into separate entries (or dropping the
        adjacent-string form for ``+``) would change the report.
        """
        lines = audit_runner._modified_criteria_note([_modified_criterion()])

        assert EXPECTED_ADVISORY_PARAGRAPH in lines

    def test_paragraph_appears_in_the_assembled_report(self):
        """The same paragraph reaches the report a producer actually reads."""
        report = audit_runner._assemble_issue_report(
            {"id": "SA-0MXAANQD4005IUG1"},
            [_modified_criterion()],
            [],
            model="m",
            model_source="local",
        )

        assert EXPECTED_ADVISORY_PARAGRAPH in report

    def test_no_note_when_no_criterion_is_modified(self):
        """An unmodified report stays byte-identical (no advisory section)."""
        assert audit_runner._modified_criteria_note(
            [{"text": "AC one", "verdict": "met"}],
        ) == []


class TestModulePassesItsVerificationCommand:
    """The work item's ``Audit-Verification-Command`` must stay green."""

    @pytest.mark.skipif(
        shutil.which("ruff") is None,
        reason="ruff is not installed in this environment",
    )
    def test_audit_runner_is_isc004_clean(self):
        """``ruff check --isolated --select ISC004`` reports no findings."""
        result = subprocess.run(
            [
                "ruff", "check", "--isolated", "--select", "ISC004",
                str(AUDIT_RUNNER_PATH),
            ],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            check=False,
        )

        assert result.returncode == 0, (
            "ISC004 finding(s) reintroduced in audit_runner.py:\n"
            f"{result.stdout}{result.stderr}"
        )
