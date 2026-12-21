"""Docs-vs-source consistency for the cross-repo code-root contract.

WL-0MXN5KWQG001V7YB: an operator who hits a cross-repo work item (tracked in
one project's worklog, delivered in another checkout) must be able to find the
declaration form, resolution precedence, placement, refusal verdict and remedy
from the documentation alone. A renamed flag, environment variable, reason
constant or report key would silently leave that guidance wrong, so these
tests read the documents as text and compare them with the shipped
``shared/code_root.py`` and ``implement.py`` vocabulary in both directions:
every shipped value is documented, and every documented flag is accepted by
the real parser.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (str(REPO_ROOT), str(_SKILLS_ROOT)):
    if _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)

from shared import code_root as cr

from skill.implement.scripts import implement

WORKTREE_DOC = REPO_ROOT / "docs" / "dev" / "worktree-isolation.md"
REFERENCE_DOC = REPO_ROOT / "docs" / "dev" / "implement-skill-reference.md"
SKILL_MD = REPO_ROOT / "skill" / "implement" / "SKILL.md"

WORKTREE_HEADING = "## Cross-repo items: the code root declaration"
REFERENCE_HEADING = (
    "## Cross-repo delivery checkout and code-root resolution"
)
WORKTREE_ANCHOR = "#cross-repo-items-the-code-root-declaration"
REFERENCE_ANCHOR = (
    "#cross-repo-delivery-checkout-and-code-root-resolution"
)

#: Every refusal reason the reader or implement can record.
REASON_VALUES: tuple[str, ...] = (
    cr.REASON_EMPTY_DECLARATION,
    cr.REASON_MULTIPLE_PATHS,
    cr.REASON_RELATIVE_PATH,
    cr.REASON_PATH_NOT_FOUND,
    cr.REASON_NOT_A_GIT_ROOT,
    implement.REASON_KEY_FILES_ABSENT,
    "unresolved_code_root",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _flat(text: str) -> str:
    """Collapse markdown wrapping/quote markers so phrase pins survive reflow."""
    lines = [re.sub(r"^\s*> ?", "", line) for line in text.splitlines()]
    return re.sub(r"\s+", " ", " ".join(lines))


def _section(text: str, heading: str) -> str:
    """The markdown from *heading* to the next same-or-higher heading.

    Headings inside fenced code blocks (e.g. the example ``## Code Root``
    declaration) are content, not section boundaries.
    """
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == heading)
    level = len(heading) - len(heading.lstrip("#"))
    pattern = re.compile(rf"^#{{1,{level}}} ")
    in_fence = False
    end = len(lines)
    for i in range(start + 1, len(lines)):
        stripped = lines[i].strip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if not in_fence and pattern.match(lines[i]):
            end = i
            break
    return "\n".join(lines[start:end])


def test_worktree_isolation_cross_repo_section_covers_the_operator_facts() -> None:
    """The isolation page owns the declaration, precedence, placement and
    worked example an operator needs."""
    section = _flat(_section(_read(WORKTREE_DOC), WORKTREE_HEADING))

    assert "## Code Root" in section
    assert "one absolute path" in section
    assert (
        "`--code-root <path>` flag > `IMPLEMENT_CODE_ROOT` > the item's "
        "`## Code Root` declaration > the worklog checkout"
    ) in section, "the resolution precedence order is missing or changed"
    assert ".worklog/worktrees/wl-<id>-<slug>" in section
    assert "<code-root>" in section
    assert implement.CODE_ROOT_ENV in section
    assert "IMPLEMENT_WORKTREE_PATH" in section
    assert "delivering repository's main checkout" in section
    assert "never auto-derived" in section
    assert "WL-0MXWTXN3P0021E6S" in section, (
        "the never-auto-derived statement must link the derivation work item"
    )
    assert "WL-" in section and "ContextHub" in section
    assert "SorraAgents" in section
    assert "implement.py start WL-0MXN4WVSB008M42R" in section
    assert "--code-root /home/rgardler/projects/SorraAgents" in section
    assert "Cross-repo refusal for" in section
    assert "Bootstrap note" in section
    assert "install_pi.sh" in section


def test_worktree_isolation_documents_every_refusal_reason_and_remedy() -> None:
    """The reason vocabulary and the exact remedy match the shipped values."""
    section = _flat(_section(_read(WORKTREE_DOC), WORKTREE_HEADING))

    for reason in REASON_VALUES:
        assert reason in section, (
            f"refusal reason {reason!r} is shipped but not documented in "
            "worktree-isolation.md"
        )

    verdict, message = implement._cross_repo_refusal(
        "SA-0TEST",
        {
            "reason": cr.REASON_NOT_A_GIT_ROOT,
            "source": cr.SOURCE_DECLARATION,
            "error": "code root is not a git working-tree root: /x",
            "missing_key_files": [],
            "worklog_checkout": "/main",
        },
        "## Code Root\n\n/x\n",
        None,
    )
    for phrase in (
        "Cross-repo refusal for",
        "Declared code root:",
        "Key Files absent from the worklog checkout",
        "Remedy:",
    ):
        assert phrase in message, phrase
        assert phrase in section, phrase
    assert verdict["remedy"] in section, (
        "the documented remedy must be the exact shipped remedy text"
    )


def test_worktree_isolation_links_the_cross_repo_section_from_the_env_guard() -> None:
    """The IMPLEMENT_WORKTREE_PATH section points at the cross-repo section."""
    section = _section(_read(WORKTREE_DOC), "## `IMPLEMENT_WORKTREE_PATH`")

    assert WORKTREE_ANCHOR in section, (
        "IMPLEMENT_WORKTREE_PATH must cross-link the cross-repo section"
    )


def test_worktree_isolation_state_file_section_is_qualified() -> None:
    """The state-file section names the delivering repository, not the log."""
    section = _flat(
        _section(
            _read(WORKTREE_DOC),
            "## The state file: `repo_root` is the main checkout",
        )
    )

    assert "delivering repository's main checkout root" in section
    assert "cross-repo item" in section
    assert "resolved code root" in section


def test_reference_documents_resolution_option_and_refusal_shape() -> None:
    """The reference passage matches the shipped option, verdict and report."""
    section = _flat(_section(_read(REFERENCE_DOC), REFERENCE_HEADING))

    for action in ("start", "parent", "drive"):
        args = implement.parse_args([action, "SA-0TEST", "--code-root", "/x"])
        assert args.code_root == "/x", action
    assert "--code-root <path>" in section
    assert implement.CODE_ROOT_ENV in section
    assert "worklog-checkout" in section
    assert "key_files_absent_from_worklog_checkout" in section
    assert "missing_key_files" in section
    assert "worktree, branch" in section
    assert "released back to `open`" in section
    assert "spawn zero sessions" in section

    for reason in REASON_VALUES:
        assert reason in section, (
            f"refusal reason {reason!r} is shipped but not documented in "
            "implement-skill-reference.md"
        )

    resolved = {
        "reason": cr.REASON_RELATIVE_PATH,
        "source": cr.SOURCE_DECLARATION,
        "error": "code root must be an absolute path: 'repo'",
        "missing_key_files": [],
        "worklog_checkout": "/main",
    }
    verdict, _ = implement._cross_repo_refusal(
        "SA-0TEST", resolved, "## Code Root\n\nrepo\n", None
    )
    for key in ("cross_repo_refusal", "code_root", "code_root_source",
                "code_root_flag", "success", "message"):
        assert f'"{key}"' in section, (
            f"report key {key!r} is shipped but not documented"
        )
    for key in verdict:
        assert f'"{key}"' in section, (
            f"cross_repo_refusal key {key!r} is shipped but not documented"
        )
    assert "absent (no ## Code Root declaration)" in section
    assert "empty ## Code Root declaration" in section


def test_reference_state_file_section_is_qualified_to_delivering_repo() -> None:
    """The reference's repo_root section is qualified to the delivering repo."""
    section = _flat(
        _section(
            _read(REFERENCE_DOC),
            "## Implement state file: `repo_root` is always the main checkout",
        )
    )

    assert "delivering repository's main checkout root" in section
    assert "cross-repo item" in section
    assert "resolved code root" in section


@pytest.mark.parametrize("doc", (WORKTREE_DOC, REFERENCE_DOC), ids=lambda p: p.name)
def test_cross_repo_docs_name_every_shipped_reason(doc: Path) -> None:
    """Both documents keep the full reason vocabulary visible."""
    text = _flat(_read(doc))

    for reason in REASON_VALUES:
        assert reason in text, f"{reason!r} missing from {doc.name}"


def test_skill_md_carries_only_a_pointer_to_the_cross_repo_references() -> None:
    """SKILL.md links both references without restating the rule details."""
    text = _read(SKILL_MD)

    assert WORKTREE_ANCHOR in text
    assert REFERENCE_ANCHOR in text
    assert "`## Code Root`" in text
    assert REFERENCE_HEADING.lstrip("# ") in text
    for detail in REASON_VALUES:
        assert detail not in text, (
            f"SKILL.md must only point at the references, not restate {detail!r}"
        )
