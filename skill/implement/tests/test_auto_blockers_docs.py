"""Docs-vs-source consistency for the auto-implement blocker vocabulary.

Parent **SA-0MX0JBRKG007ZJ8Z** (docs child SA-0MX28JSPV000BH05): an operator
or agent reads the recursion rule, the eligibility gate, the machine-readable
result vocabulary and the ``IMPLEMENT_NO_AUTO_BLOCKERS`` opt-out in
``skill/implement/SKILL.md`` and ``docs/dev/implement-skill-reference.md`` —
never in the source. A renamed verdict constant, a new ``blocked_auto_implement``
reason or a dropped opt-out would silently leave that guidance wrong, so this
test fails in either direction:

* a value documented for the operator must exist in the source constants, and
* every source value must be documented.

The documents are read as text on purpose: the contract under test *is* the
wording an operator sees (same convention as
``test_gate_classification_docs.py``).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement

SKILL_MD = REPO_ROOT / "skill" / "implement" / "SKILL.md"
REFERENCE_DOC = REPO_ROOT / "docs" / "dev" / "implement-skill-reference.md"

#: The opt-out environment variable (read once, applied to the whole plan).
OPT_OUT_ENV = implement.AUTO_IMPLEMENT_OPT_OUT_ENV

#: The machine-readable verdict tokens shared by every entry point.
VERDICT_TOKENS: tuple[str, ...] = (
    implement.VERDICT_AUTO_IMPLEMENTED,
    implement.VERDICT_BLOCKED_AUTO_IMPLEMENT,
    implement.VERDICT_CYCLE_DETECTED,
    "resumed_item",
)

#: The ineligibility / stop reasons the recursion can report — read from the
#: source, so adding a reason without documenting it fails here. ``start-failed``
#: is produced at the entry points (start subprocess outcome), not by the
#: engine, so it is a literal.
REASON_TOKENS: tuple[str, ...] = (
    implement.REASON_TERMINAL,
    implement.REASON_DELETED,
    implement.REASON_NEEDS_PRODUCER_REVIEW,
    implement.REASON_ASSIGNEE_HOLD,
    implement.REASON_CROSS_REPOSITORY,
    implement.REASON_UNKNOWN_REPOSITORY,
    implement.REASON_CODE_FREEZE,
    implement.REASON_UNRESOLVED,
    implement.REASON_DEPENDENCY_CYCLE,
    implement.REASON_MAX_DEPTH,
    implement.REASON_MAX_VISITS,
    implement.REASON_PLAN_FAILED,
    implement.REASON_SESSION_FAILED,
    implement.REASON_BLOCKER_NOT_TERMINAL,
    "start-failed",
)

#: The pre-spawn re-validation verdict for an auto-implemented blocker.
REVALIDATE_VERDICT = implement.REVALIDATE_BLOCKED_AUTO_IMPLEMENT

DOCS: tuple[tuple[str, Path], ...] = (
    ("SKILL.md", SKILL_MD),
    ("implement-skill-reference.md", REFERENCE_DOC),
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _auto_blocker_reason_table_tokens(markdown: str) -> list[str]:
    """The first-column values of the ``blocked_auto_implement`` reason table."""
    lines = markdown.splitlines()
    for index, line in enumerate(lines):
        if "| `reason` | Meaning |" not in line:
            continue
        tokens: list[str] = []
        for row in lines[index + 1 :]:
            if re.match(r"^\|\s*-{3,}", row):
                continue  # the markdown header separator
            match = re.match(r"^\|\s*`([a-z][a-z-]*)`\s*\|", row)
            if match is None:
                break
            tokens.append(match.group(1))
        return tokens
    return []


# ---------------------------------------------------------------------------
# Opt-out — both documents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("doc_name,doc_path", DOCS)
def test_opt_out_env_is_documented(doc_name: str, doc_path: Path) -> None:
    """The opt-out is named in both documents, so manual sequencing is discoverable."""
    assert f"`{OPT_OUT_ENV}`" in _read(doc_path), (
        f"the {OPT_OUT_ENV!r} opt-out is not documented in {doc_name}"
    )


# ---------------------------------------------------------------------------
# Machine-readable verdict vocabulary — both documents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("doc_name,doc_path", DOCS)
@pytest.mark.parametrize("token", VERDICT_TOKENS)
def test_every_verdict_token_is_documented(
    doc_name: str, doc_path: Path, token: str
) -> None:
    """Every result an operator can read in the JSON report is documented."""
    assert f"`{token}`" in _read(doc_path), (
        f"verdict token {token!r} is not documented in {doc_name}"
    )


@pytest.mark.parametrize("doc_name,doc_path", DOCS)
def test_start_failed_reason_exists_in_source(doc_name: str, doc_path: Path) -> None:
    """The documented ``start-failed`` reason is still produced by the source."""
    assert '"start-failed"' in _read(
        REPO_ROOT / "skill" / "implement" / "scripts" / "implement.py"
    ), (
        "the docs reason table lists 'start-failed' but no source path produces "
        "it any more — the vocabulary has drifted"
    )


# ---------------------------------------------------------------------------
# Recursion rule — both documents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("doc_name,doc_path", DOCS)
@pytest.mark.parametrize(
    "keyword",
    ("depth-first", "cycle", "max_depth", "max_visits", "deterministic"),
)
def test_recursion_rule_is_documented(doc_name: str, doc_path: Path, keyword: str) -> None:
    """The recursion rule (deterministic, bounded, cycle-safe) is described."""
    assert keyword in _read(doc_path).lower(), (
        f"the recursion rule keyword {keyword!r} is not documented in {doc_name}"
    )


# ---------------------------------------------------------------------------
# Eligibility gate — both documents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("doc_name,doc_path", DOCS)
@pytest.mark.parametrize(
    "keyword",
    (
        "needsProducerReview",
        "assignee",
        "code freeze",
        "terminal",
        "same repository",
        "soft-deleted",
    ),
)
def test_eligibility_gate_is_documented(
    doc_name: str, doc_path: Path, keyword: str
) -> None:
    """Every eligibility criterion is named in the documents."""
    assert keyword.lower() in _read(doc_path).lower(), (
        f"eligibility keyword {keyword!r} is not documented in {doc_name}"
    )


# ---------------------------------------------------------------------------
# Reason table and drive re-validation — reference document only
# ---------------------------------------------------------------------------


def test_documented_reason_table_matches_the_source_vocabulary() -> None:
    """The reason table lists exactly the reasons the source can produce."""
    documented = _auto_blocker_reason_table_tokens(_read(REFERENCE_DOC))

    assert documented, (
        f"no blocked_auto_implement reason table found in {REFERENCE_DOC.name}: "
        "the operator guidance must list every stop reason with its meaning"
    )
    assert set(documented) == set(REASON_TOKENS), (
        "the documented reasons and the source constants have drifted: "
        f"documented={sorted(set(documented))}, "
        f"source={sorted(set(REASON_TOKENS))}"
    )


def test_revalidation_verdict_is_documented() -> None:
    """The drive pre-spawn re-validation verdict is documented."""
    assert f"`{REVALIDATE_VERDICT}`" in _read(REFERENCE_DOC), (
        f"the pre-spawn re-validation verdict {REVALIDATE_VERDICT!r} is not "
        f"documented in {REFERENCE_DOC.name}"
    )


# ---------------------------------------------------------------------------
# Retained skip-blocked vocabulary — both documents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("doc_name,doc_path", DOCS)
def test_skip_blocked_vocabulary_is_retained_for_ineligible_blockers(
    doc_name: str, doc_path: Path
) -> None:
    """The legacy vocabulary stays documented, scoped to ineligible blockers."""
    markdown = _read(doc_path)

    assert "skip-blocked" in markdown, (
        f"the retained {doc_name} skip-blocked documentation was dropped — "
        "it applies to genuinely ineligible blockers and must survive"
    )
    assert "ineligible" in markdown.lower(), (
        f"{doc_name} must mark the retained skip-blocked vocabulary as "
        "applying to ineligible blockers only"
    )