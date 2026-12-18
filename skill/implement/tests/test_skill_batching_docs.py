"""Doc-contract tests for the implement skill's batching rule and reference map.

Covers **SA-0MXP8K3O80070YAN** AC1: ``skill/implement/SKILL.md`` states a
concrete batching rule (one ``bash`` call for independent probes; no per-file
``read`` when one command answers; one ``wl --json`` call per question) and
the leaf path names exactly which ``docs/dev/implement-skill-reference.md``
sections are required without opening the full reference. AC2: the step list
and mandatory gates are unchanged.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_MD = REPO_ROOT / "skill" / "implement" / "SKILL.md"
REFERENCE_MD = REPO_ROOT / "docs" / "dev" / "implement-skill-reference.md"


def _read(path: Path) -> str:
    assert path.exists(), f"missing {path}"
    return path.read_text(encoding="utf-8")


def _section(content: str, heading: str) -> str:
    start = content.find(heading)
    assert start != -1, f"missing section {heading!r}"
    end = content.find("\n## ", start + len(heading))
    return content[start:] if end == -1 else content[start:end]


class TestBatchingRule:
    def test_skill_md_states_concrete_batching_rule(self) -> None:
        section = _section(_read(SKILL_MD), "## Batching rule")
        assert "One `bash` call for independent probes" in section
        assert "No per-file `read` when one command answers" in section
        assert "One `wl --json` call per question" in section

    def test_batching_rule_names_the_batching_tools(self) -> None:
        section = _section(_read(SKILL_MD), "## Batching rule")
        assert "rg -n" in section
        assert "wl ac show" in section and "wl show" in section


class TestReferenceMap:
    def test_never_open_the_whole_reference(self) -> None:
        content = _read(SKILL_MD)
        assert "never open the whole file" in content

    def test_map_names_only_existing_reference_sections(self) -> None:
        skill = _read(SKILL_MD)
        reference = _read(REFERENCE_MD).replace("`", "")
        section = _section(skill, "## Reference map")
        headings: list[str] = []
        for line in section.splitlines():
            if not line.startswith("|") or line.startswith("|---") or "Trigger" in line:
                continue
            cells = [c.strip() for c in line.strip().strip("|").split("|", 1)]
            if len(cells) < 2:
                continue
            cell = cells[1].replace("\\`", "`")
            headings.extend(re.findall(r"#{2,3} [^`]+", cell))
        assert headings, "reference map must name section headings verbatim"
        for heading in headings:
            cleaned = heading.replace("`", "").strip()
            assert cleaned in reference, (
                f"reference map names a section missing from the reference: {cleaned!r}"
            )

    def test_map_covers_each_leaf_path_trigger(self) -> None:
        section = _section(_read(SKILL_MD), "## Reference map")
        for trigger in (
            "finish",
            "When \\`finish\\` refuses",
            "Finish lock, verified sync and refusal recovery",
            "IMPLEMENT_WORKTREE_PATH",
            "Worktree submodule re-sync",
            "No-commit finalisation",
            "Auto-implementing blocking work items",
            "Drive failure recovery",
            "Dirty main-checkout recovery playbook",
            "Worktree removal ownership",
            "Worktree base-ref resolution",
        ):
            assert trigger in section, f"reference map missing trigger/section {trigger!r}"


class TestFinishRelaunchGuidance:
    def test_step_9_documents_background_launch_and_pgrep(self) -> None:
        step = _section(_read(SKILL_MD), "9. Commit, Push to dev and mark in_review")
        assert "nohup" in step
        assert "wait_for_job.py" in step
        assert "pgrep -af 'implement.py finish <id>'" in step
        assert "never start a second" in step.lower() or "never re-run" in step.lower()


class TestSafetyGatesUnchanged:
    """AC2: the mandatory gates and refusal semantics remain in the brief."""

    def test_step_list_is_intact(self) -> None:
        content = _read(SKILL_MD)
        for step in (
            "1. Set status and safety gate",
            "2. Safety gate: handle dirty working tree",
            "3. Stash hygiene gate (warn on orphaned stashes)",
            "4. Understand the work item",
            "5. Create a worktree from dev",
            "6. Implement",
            "6.1. Parent recursion (epic/parent items only)",
            "7. Automated self-review",
            "8. Optional refactor step",
            "9. Commit, Push to dev and mark in_review",
        ):
            assert step in content, f"step list lost {step!r}"

    def test_mandatory_gates_still_present(self) -> None:
        content = _read(SKILL_MD)
        for marker in (
            "**MANDATORY — worktree requirement:**",
            "**Code Freeze gate:**",
            "**CRITICAL: Never stash, commit, or revert the user's uncommitted changes",
            "**No-op finish:**",
            "never a retry loop",
            "Do NOT create a Pull Request to `main`.",
            "pre-authorized",
        ):
            assert marker in content, f"mandatory gate lost {marker!r}"

    def test_reference_documents_the_tracked_measure(self) -> None:
        reference = _read(REFERENCE_MD)
        section = _section(reference, "## Agent round trips and skill-read overhead")
        assert "scripts/measure_agent_round_trips.py" in section
        assert "median_read_search_calls" in section or "read_search_calls" in section
        assert "non_bash_minutes" in section
        assert "1.7" in section
