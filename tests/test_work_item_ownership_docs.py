"""Doc-contract tests: the work-item repository ownership rule (SA-0MXBZU1OA0088P8X).

The rule is a documentation deliverable, so these tests pin the documented
contract in the established style of
``tests/test_impact_completion_convention_docs.py``: the ownership rule must
appear in the global guidance (``AGENTS_GLOBAL.md``, the source of truth
installed as ``~/.pi/agent/AGENTS.md``), name the cross-repository creation
procedure, link the new ``docs/dev/work-item-ownership.md`` reference and name
the shared ownership-resolution helper as the source of truth. The reference
document pins the procedure itself (``wl sync`` before and after creation from
inside the target repository root, ``wl create --worklog-dir <target>/.worklog``,
the ContextHub ``assertDataFileInCwdRepo`` guard and the reason the cwd
requirement is mandatory), and the two existing worklog docs must
cross-reference it rather than restating a competing copy.

Every link an installed reader of ``~/.pi/agent/AGENTS.md`` may follow is an
absolute path (pinned separately by ``tests/test_agents_global_links.py``);
links inside ``docs/dev/`` are repo-relative and must resolve from there.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_AGENTS_GLOBAL = _REPO_ROOT / "AGENTS_GLOBAL.md"
_OWNERSHIP_DOC = _REPO_ROOT / "docs" / "dev" / "work-item-ownership.md"
_SYNC_DOC = _REPO_ROOT / "docs" / "dev" / "worklog-sync.md"
_PROTECTION_DOC = _REPO_ROOT / "docs" / "dev" / "worklog-cross-project-protection.md"
_HELPER = "skill/shared/work_item_ownership.py"

#: The canonical phrases shared by the rule statement and its documentation.
_RULE_PHRASE = "whose code its acceptance criteria will change"
_DISCOVERED_FROM = "discovered-from:<origin-id>"
_SYNC_GUARD = "assertDataFileInCwdRepo"
_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")


def _content(path: Path) -> str:
    assert path.exists(), f"File not found: {path}"
    return path.read_text(encoding="utf-8")


def _section(content: str, heading: str) -> str:
    """Body of *heading*, whitespace-normalised, up to the next ``## `` heading."""
    start = content.find(heading)
    assert start != -1, f"Content must contain {heading!r}"
    body = content[start + len(heading):]
    next_heading = body.find("\n## ")
    if next_heading != -1:
        body = body[:next_heading]
    return " ".join(body.split())


def _normalised(content: str) -> str:
    return " ".join(content.split())


class TestGlobalGuidance:
    """AC1: ``AGENTS_GLOBAL.md`` states the ownership rule."""

    def test_rule_stated_in_important_rules(self) -> None:
        section = _normalised(_section(_content(_AGENTS_GLOBAL), "## Important Rules"))
        assert _RULE_PHRASE in section
        assert "work item is created in the repository" in section

    def test_discovered_item_requirement_named(self) -> None:
        """AC1: a foreign discovered item is created in its own repository's
        worklog with ``discovered-from:<origin-id>`` recorded for traceability."""
        section = _section(_content(_AGENTS_GLOBAL), "## Important Rules")
        assert _DISCOVERED_FROM in section
        assert "traceability" in section

    def test_never_created_in_the_discovering_repository(self) -> None:
        section = _normalised(_content(_AGENTS_GLOBAL)).lower()
        assert "never in the discovering repository" in section

    def test_helper_named_as_source_of_truth(self) -> None:
        """AC3: the shared ownership-resolution helper is the source of truth."""
        section = _section(_content(_AGENTS_GLOBAL), "## Important Rules")
        assert _HELPER in section
        assert "source of truth" in section


class TestGlobalGuidanceLink:
    """AC3: ``AGENTS_GLOBAL.md`` links the ownership reference."""

    def test_ownership_doc_linked_by_absolute_path(self) -> None:
        targets = [
            match.group(1).split("#", 1)[0]
            for match in _LINK_RE.finditer(_content(_AGENTS_GLOBAL))
        ]
        linked = [t for t in targets if t.endswith("docs/dev/work-item-ownership.md")]
        assert linked, (
            "AGENTS_GLOBAL.md must link docs/dev/work-item-ownership.md"
        )
        for target in linked:
            assert Path(target).is_absolute(), (
                f"an installed reader of ~/.pi/agent/AGENTS.md resolves "
                f"{target!r} against ~/.pi/agent/ — it must be absolute"
            )
            # In a linked worktree the canonical checkout does not carry the
            # new doc on this branch yet; the same repo-relative path inside
            # this checkout is the file the commit adds.
            repo_relative = target.split("/SorraAgents/", 1)[-1]
            assert Path(target).exists() or (_REPO_ROOT / repo_relative).exists(), (
                f"Linked file missing: {target}"
            )

    def test_linked_doc_exists_in_this_checkout(self) -> None:
        _content(_OWNERSHIP_DOC)


class TestCrossRepositoryProcedure:
    """AC2: the creation procedure and the sync guard it depends on."""

    def test_reference_document_exists(self) -> None:
        _content(_OWNERSHIP_DOC)

    def test_sync_runs_before_and_after_creation(self) -> None:
        normalised = _normalised(_content(_OWNERSHIP_DOC))
        assert "wl sync" in normalised
        assert "before and after" in normalised.lower()

    def test_sync_runs_from_inside_the_target_repository_root(self) -> None:
        section = _section(_content(_OWNERSHIP_DOC), "## Cross-repository creation procedure")
        assert "inside the target repository root" in section

    def test_create_names_the_worklog_dir_flag(self) -> None:
        section = _section(_content(_OWNERSHIP_DOC), "## Cross-repository creation procedure")
        assert "wl create --worklog-dir <target>/.worklog" in section

    def test_sync_guard_and_its_reason_are_documented(self) -> None:
        """AC5: the ``assertDataFileInCwdRepo`` guard is named and the reason the
        cwd requirement is mandatory is documented."""
        section = _section(_content(_OWNERSHIP_DOC), "## Cross-repository creation procedure")
        assert _SYNC_GUARD in section
        assert "Cross-project sync blocked" in section
        assert "mandatory" in section.lower()

    def test_worklog_dir_alone_does_not_satisfy_the_guard(self) -> None:
        section = _section(_content(_OWNERSHIP_DOC), "## Cross-repository creation procedure")
        assert "does not satisfy the guard" in section

    def test_safe_fallback_policy_is_documented(self) -> None:
        """The unresolved-ownership policy is never silent and never foreign."""
        section = _section(_content(_OWNERSHIP_DOC), "## Safe-fallback policy")
        assert "never" in section.lower()
        assert "resolved=False" in section

    def test_resolution_order_names_the_helper_precedence(self) -> None:
        section = _section(_content(_OWNERSHIP_DOC), "## Ownership resolution")
        assert "resolve_creation_target" in section
        for source in ("parent_id", "repo_root", "owning_path", "prefix"):
            assert source in section

    def test_relative_links_resolve(self) -> None:
        """Every repo-relative link in the reference document resolves."""
        base = _OWNERSHIP_DOC.parent
        dangling = []
        for match in _LINK_RE.finditer(_content(_OWNERSHIP_DOC)):
            target = match.group(1).split("#", 1)[0]
            if not target or "://" in target:
                continue
            path = Path(target)
            resolved = path if path.is_absolute() else base / path
            if not resolved.exists():
                dangling.append(f"{target!r} -> {resolved}")
        assert not dangling, "Dangling links in work-item-ownership.md: " + "; ".join(dangling)


class TestWorklogDocsCrossReference:
    """AC4: the two existing worklog docs cross-reference the ownership rule."""

    def test_sync_doc_cross_references(self) -> None:
        content = _content(_SYNC_DOC)
        assert "work-item-ownership.md" in content
        assert "worklog-cross-project-protection.md" in content

    def test_sync_doc_names_the_sync_guard(self) -> None:
        content = _content(_SYNC_DOC)
        assert _SYNC_GUARD in content
        assert "before and after" in _normalised(content).lower()

    def test_protection_doc_cross_references(self) -> None:
        content = _normalised(_content(_PROTECTION_DOC))
        assert "work-item-ownership.md" in content
        assert _RULE_PHRASE in content
        assert _DISCOVERED_FROM in content


class TestWordingConsistency:
    """The rule wording is identical where it is quoted."""

    def test_rule_phrase_matches_across_docs(self) -> None:
        for path in (_AGENTS_GLOBAL, _OWNERSHIP_DOC, _PROTECTION_DOC):
            assert _RULE_PHRASE in _normalised(_content(path)), (
                f"{path.name} must use the canonical phrase {_RULE_PHRASE!r}"
            )


_SKILLS_ROOT = _REPO_ROOT / "skill"
_README = _REPO_ROOT / "README.md"
_HELPER_REL = "../shared/work_item_ownership.py"
_OWNERSHIP_DOC_REL = "../../docs/dev/work-item-ownership.md"

#: Every agent-driven creation-site skill that must state the ownership rule.
_CREATION_SITE_SKILLS = (
    "implement",
    "intake",
    "plan",
    "triage",
    "agent-log-review",
    "refactor",
    "audit",
)


def _skill_path(name: str) -> Path:
    return _SKILLS_ROOT / name / "SKILL.md"


def _link_targets(content: str) -> list[str]:
    return [
        match.group(1).split("#", 1)[0]
        for match in _LINK_RE.finditer(content)
    ]


class TestCreationSiteSkills:
    """AC1-AC3: every creation-site skill documents ownership before creating."""

    def test_each_creation_site_states_the_ownership_rule(self) -> None:
        for name in _CREATION_SITE_SKILLS:
            content = _normalised(_content(_skill_path(name)))
            assert _RULE_PHRASE in content, f"{name}/SKILL.md must state the ownership rule"
            assert "work item" in content, (
                f"{name}/SKILL.md must name the work item's owning repository"
            )

    def test_each_creation_site_pins_the_discovered_from_requirement(self) -> None:
        for name in _CREATION_SITE_SKILLS:
            content = _content(_skill_path(name))
            assert "discovered-from:" in content, (
                f"{name}/SKILL.md must require discovered-from provenance"
            )

    def test_each_creation_site_states_parent_inheritance(self) -> None:
        for name in _CREATION_SITE_SKILLS:
            content = _normalised(_content(_skill_path(name)))
            assert "--parent" in content, f"{name}/SKILL.md must name --parent"
            assert "inherits the parent" in content, (
                f"{name}/SKILL.md must state that a child created under --parent "
                "inherits the parent item's repository"
            )

    def test_each_creation_site_links_the_reference_and_helper(self) -> None:
        for name in _CREATION_SITE_SKILLS:
            skill = _skill_path(name)
            content = _content(skill)
            targets = _link_targets(content)
            assert _OWNERSHIP_DOC_REL in targets, (
                f"{name}/SKILL.md must link docs/dev/work-item-ownership.md"
            )
            assert _HELPER_REL in targets, (
                f"{name}/SKILL.md must link skill/shared/work_item_ownership.py"
            )
            for target in (_OWNERSHIP_DOC_REL, _HELPER_REL):
                resolved = (skill.parent / target).resolve()
                assert resolved.exists(), f"Dangling link in {name}/SKILL.md: {target}"

    def test_creation_command_samples_target_the_owning_store(self) -> None:
        """AC1: no creation-site skill documents a blind `wl create` sample.

        The ownership rule is only enforceable when a copy-pasteable creation
        command carries the owning store (`--worklog-dir <owning>/.worklog`);
        a bare `wl create` sample would write into the cwd store.
        """
        for name in _CREATION_SITE_SKILLS:
            for line in _content(_skill_path(name)).splitlines():
                stripped = line.strip().lstrip("-*` ").strip()
                if stripped.startswith("wl create"):
                    assert "--worklog-dir" in line, (
                        f"{name}/SKILL.md documents a blind `wl create` command "
                        f"without --worklog-dir: {line.strip()}"
                    )

    def test_ownership_doc_pins_rule_and_discovered_from(self) -> None:
        content = _normalised(_content(_OWNERSHIP_DOC))
        assert _RULE_PHRASE in content
        assert _DISCOVERED_FROM in content
        assert "discovered-from:" in content

    def test_ownership_doc_names_every_creation_site(self) -> None:
        content = _content(_OWNERSHIP_DOC)
        assert "## Creation-site guidance" in content
        for name in _CREATION_SITE_SKILLS:
            assert f"../../skill/{name}/SKILL.md" in content, (
                f"work-item-ownership.md must name the {name} creation site"
            )

    def test_ownership_doc_creation_site_links_resolve(self) -> None:
        base = _OWNERSHIP_DOC.parent
        for target in _link_targets(_content(_OWNERSHIP_DOC)):
            if not target or "://" in target:
                continue
            resolved = (base / target).resolve()
            assert resolved.exists(), f"Dangling link in work-item-ownership.md: {target}"


class TestReadmeOwnershipParity:
    """AC4: README's worklog-dir resolution paragraph reflects ownership."""

    def test_readme_states_creation_time_ownership_resolution(self) -> None:
        content = _normalised(_content(_README))
        assert "Creation-time ownership resolution" in content
        assert _RULE_PHRASE in content
        assert _DISCOVERED_FROM in content
        assert "resolve_creation_target" in content
        assert "skill/shared/work_item_ownership.py" in content
        assert "--parent" in content and "inherits the parent" in content

    def test_readme_links_the_ownership_reference(self) -> None:
        content = _content(_README)
        assert "docs/dev/work-item-ownership.md" in content
        for target in _link_targets(content):
            if target == "docs/dev/work-item-ownership.md":
                assert (_REPO_ROOT / target).exists()
                break
        else:
            raise AssertionError("README.md must link docs/dev/work-item-ownership.md")
