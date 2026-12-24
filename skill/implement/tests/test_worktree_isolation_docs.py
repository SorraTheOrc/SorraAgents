"""Docs-vs-source pins for cross-item recovery (SA-0MX0G2RAY00993FW).

The main-checkout guard's old recovery advice — restore the offending paths
with ``git checkout --`` / ``git restore`` — is destructive when the dirt
belongs to a concurrent session: it discards that session's uncommitted work.
The message and the docs must therefore describe the **cross-item** recovery
path instead (find the owning session, let it commit or finish, re-run
``finish``), and never suggest restoring, stashing or discarding it.

These tests read the documents as text, because the contract under test *is*
the wording an operator sees, and they call the shipped
``_main_checkout_guard_message`` so a later source edit cannot silently
reintroduce the destructive advice. They also pin which routes are enforced
(the chokepoint and the pre-edit tool block) and which remain advisory
(``bash`` redirects and the own-finish variant tracked by
`SA-0MWRCSJK8000H9HA`).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement

WORKTREE_DOC = REPO_ROOT / "docs" / "dev" / "worktree-isolation.md"
REFERENCE_DOC = REPO_ROOT / "docs" / "dev" / "implement-skill-reference.md"

CROSS_ITEM_HEADING = "## Cross-item recovery"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _flat(text: str) -> str:
    """Collapse markdown wrapping/quote markers so phrase pins survive reflow."""
    lines = [re.sub(r"^\s*> ?", "", line) for line in text.splitlines()]
    return re.sub(r"\s+", " ", " ".join(lines))


def _section(text: str, heading: str) -> str:
    """The markdown from *heading* to the next same-or-higher heading."""
    lines = text.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == heading)
    level = len(heading) - len(heading.lstrip("#"))
    pattern = re.compile(rf"^#{{1,{level}}} ")
    end = next(
        (
            i
            for i, line in enumerate(lines[start + 1 :], start=start + 1)
            if pattern.match(line)
        ),
        len(lines),
    )
    return "\n".join(lines[start:end])


def test_worktree_isolation_has_a_cross_item_recovery_section() -> None:
    """The normative isolation doc owns the cross-item recovery guidance."""
    assert CROSS_ITEM_HEADING in _read(WORKTREE_DOC), (
        "docs/dev/worktree-isolation.md lost its cross-item recovery section; "
        "an agent hitting the guard would fall back to the destructive advice"
    )


def test_cross_item_recovery_section_states_the_refusal_and_sequence() -> None:
    """It names the refusal, the owner lookup and the wait-then-re-run path."""
    section = _flat(_section(_read(WORKTREE_DOC), CROSS_ITEM_HEADING))

    assert "Concurrent actor evidence:" in section, (
        "the section must tell the reader where the owning session is named"
    )
    assert "never restore, stash or discard" in section, (
        "the section must forbid restoring/stashing/discarding another session's work"
    )
    assert ".worklog/worktrees/*/.implement_state.json" in section, (
        "an `unknown` attribution must point at the state files"
    )
    assert "wl list --status in-progress" in section, (
        "an `unknown` attribution must point at the in-progress work items"
    )
    assert "commit" in section and "finish" in section, (
        "the section must state that the owning session commits or finishes"
    )
    assert "implement.py finish" in section, "the section must give the re-run command"
    assert "Never `git checkout --` or `git restore`" in section, (
        "the section must explicitly prohibit the old destructive advice"
    )


def test_cross_item_recovery_section_separates_enforced_and_advisory_routes() -> None:
    """The enforcement-status table names what is enforced and what is not."""
    section = _flat(_section(_read(WORKTREE_DOC), CROSS_ITEM_HEADING))

    assert "**enforced**" in section, (
        "the section must mark and explain the enforced routes"
    )
    assert "chokepoint" in section and "_enforce_driven_confinement" in section, (
        "the implement.py chokepoint must be named as enforced"
    )
    assert "pre-edit extension" in section, (
        "the write/edit tool block must be named as enforced"
    )
    assert "`bash`" in section and "**advisory**" in section, (
        "bash redirects must be named as the route that stays advisory"
    )
    assert "SA-0MWRCSJK8000H9HA" in section, (
        "the own-finish variant must name the item tracking it"
    )


def test_guard_message_pins_the_cross_item_recovery_wording() -> None:
    """The shipped abort message never advises discarding the offending paths."""
    known = implement._main_checkout_guard_message(
        "/main",
        ["docs/dev/x.md [ M]"],
        "work item WL-OWNER (session 01a2)",
        "pre_push",
    )
    unknown = implement._main_checkout_guard_message(
        "/main",
        ["docs/dev/x.md [ M]"],
        "unknown",
        "pre_push",
    )

    for message in (known, unknown):
        assert "never restore, stash or discard" in message, (
            "the guard message must forbid destructive recovery"
        )
        assert "git checkout --" not in message, (
            "the guard message must not advise `git checkout --`"
        )
        assert "git restore" not in message, (
            "the guard message must not advise `git restore`"
        )
        assert "re-run `implement.py finish`" in message, (
            "the guard message must give the re-run step"
        )
        assert "Concurrent actor evidence:" in message, (
            "the existing evidence line must stay"
        )

    assert "work item WL-OWNER" in known
    assert "Identify the owning pane/work item" in known
    assert "`.worklog/worktrees/*/.implement_state.json`" in unknown
    assert "`wl list --status in-progress`" in unknown


def test_reference_loud_comment_contract_documents_the_new_clause() -> None:
    """The reference doc's message-content contract matches the shipped clause."""
    text = _read(REFERENCE_DOC)
    lines = text.splitlines()
    start = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("### Loud-comment contract")
    )
    end = next(
        (
            i
            for i, line in enumerate(lines[start + 1 :], start=start + 1)
            if line.startswith(("### ", "## "))
        ),
        len(lines),
    )
    section = "\n".join(lines[start:end])

    assert "_cross_item_recovery_clause" in section, (
        "the loud-comment contract must name the shipped recovery clause"
    )
    assert "never restore, stash or discard" in section, (
        "the contract must state the prohibition"
    )
    assert "recovery command (`git checkout -- <path>" not in section, (
        "the old destructive recovery advice must not remain as the contract"
    )
    assert "`.worklog/worktrees/*/.implement_state.json`" in section
    assert "`wl list --status in-progress`" in section


# ---------------------------------------------------------------------------
# Discovery ownership contract docs (SA-0MX3F57S2007UDFA)
# ---------------------------------------------------------------------------

DISCOVERY_HEADING = "## Worktree discovery ownership (SA-0MX3DNVAQ0094JCB)"
OWNERSHIP_RULE_SENTENCE = (
    "`.implement_state.json`'s `work_item_id` is the single authoritative "
    "ownership record"
)


def test_reference_documents_the_discovery_ownership_contract() -> None:
    """Reference doc states the owner-checked, main-root, deterministic contract."""
    section = _flat(_section(_read(REFERENCE_DOC), DISCOVERY_HEADING))

    assert OWNERSHIP_RULE_SENTENCE in section, (
        "the reference must name the state file's work_item_id as the "
        "single ownership record"
    )
    assert "state file records" in section, (
        "the reference must state that a cwd candidate is owner-checked"
    )
    assert "_get_repo_root" in section and "main checkout" in section, (
        "the reference must state that the fall-through scan is anchored at "
        "the main checkout root"
    )
    assert "lexicographically first" in section and "deterministic" in section, (
        "the reference must document the deterministic multi-match choice"
    )
    assert "test_implement_worktree_discovery_ownership.py" in section, (
        "the reference must name the regression coverage"
    )


def test_worktree_isolation_points_at_the_discovery_ownership_rule() -> None:
    """Isolation doc points at the ownership rule for discovery."""
    text = _flat(_read(WORKTREE_DOC))

    assert "Discovery ownership rule" in text, (
        "worktree-isolation.md must state the discovery ownership rule"
    )
    assert (
        "implement-skill-reference.md#worktree-discovery-ownership" in text
    ), "worktree-isolation.md must link to the reference discovery contract"


def test_discovery_and_removal_docstrings_name_the_single_ownership_rule() -> None:
    """The four docstrings named by the AC state the single ownership rule."""
    for func in (
        implement._discover_worktree,
        implement._resolve_cleanup_worktree,
        implement.phase_cleanup,
        implement._maybe_remove_child_worktree,
    ):
        doc = " ".join((func.__doc__ or "").split())
        assert OWNERSHIP_RULE_SENTENCE in doc, (
            f"{func.__name__} docstring must state the single ownership rule"
        )
