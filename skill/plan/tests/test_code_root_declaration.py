"""Tests for the plan-side ``## Code Root`` carry-forward and validation.

Covers WL-0MXN5KT25005APPB AC2/AC3/AC4:

  AC2 — the plan skill carries the intake declaration forward when it rewrites
        a description, and validates that the declared path exists and is a
        git working-tree root **before** the item is marked ``plan_complete``.
        An invalid declaration is an Open Question, never a silent drop.
  AC3 — validation delegates to ``shared/code_root.py``; the plan side holds no
        parser of its own.
  AC4 — a description without a declaration is untouched (an in-repo item
        gains no section and no gate failure).

The environment-pinning case matters: a driven implement session exports
``IMPLEMENT_CODE_ROOT``, so a validator that let the environment win would
pass an item whose declaration is broken — the exact failure this gate exists
to catch.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shared.code_root import (
    REASON_EMPTY_DECLARATION,
    REASON_PATH_NOT_FOUND,
    REASON_RELATIVE_PATH,
)
from shared.code_root_declaration import (
    carry_forward_code_root_declaration,
    validate_code_root_declaration,
)

from skill.plan import plan_helpers
from skill.plan.plan_helpers import (
    carry_code_root_declaration,
    check_code_root_declaration,
)

DECLARED = """# Cross-repo item

## Acceptance Criteria
- Do the thing.

## Code Root

/home/dev/delivering-repo
"""


def _git_root(path: Path) -> Path:
    """Initialise a real git working tree so the shared validator can confirm it."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", str(path)], check=True, capture_output=True, text=True
    )
    return path


# =========================================================================
# 1. carry_forward_code_root_declaration — the rewrite keeps the declaration
# =========================================================================


class TestCarryForward:
    """A plan rewrite must not lose the delivery repository."""

    def test_a_dropped_declaration_is_restored(self):
        rewritten = "# Cross-repo item\n\n## Acceptance Criteria\n- Do the thing.\n"
        result = carry_forward_code_root_declaration(DECLARED, rewritten)
        assert result["changed"] is True
        assert result["action"] == "carried_forward"
        assert result["declared"] == "/home/dev/delivering-repo"
        assert "## Code Root" in result["description"]
        assert result["description"].count("## Code Root") == 1

    def test_an_unchanged_declaration_is_untouched(self):
        result = carry_forward_code_root_declaration(DECLARED, DECLARED)
        assert result["changed"] is False
        assert result["action"] == "unchanged"
        assert result["description"] == DECLARED

    def test_an_in_repo_description_gains_no_section(self):
        """No declaration on either side → the description is left alone (AC4)."""
        description = "# In-repo item\n\n## Acceptance Criteria\n- Ship it.\n"
        result = carry_forward_code_root_declaration(description, description)
        assert result["changed"] is False
        assert result["action"] == "nothing_to_carry"
        assert "## Code Root" not in result["description"]

    def test_a_conflicting_rewrite_is_reported_not_silently_merged(self):
        """A different declared root is a decision for the planner, not a merge."""
        conflicting = DECLARED.replace("/home/dev/delivering-repo", "/home/dev/other")
        result = carry_forward_code_root_declaration(DECLARED, conflicting)
        assert result["changed"] is False
        assert result["action"] == "conflict"
        assert result["declared"] == "/home/dev/delivering-repo"
        assert result["other_declared"] == "/home/dev/other"
        assert result["description"] == conflicting


# =========================================================================
# 2. validate_code_root_declaration — the pre-plan_complete gate (AC2, AC3)
# =========================================================================


class TestValidateDeclaration:
    """The declared path must exist and be a git working-tree root."""

    def test_no_declaration_proceeds(self):
        result = validate_code_root_declaration("# In-repo item\n")
        assert result["declared"] is False
        assert result["valid"] is True
        assert result["action"] == "proceed"

    def test_a_valid_git_root_proceeds(self, tmp_path):
        root = _git_root(tmp_path / "delivering")
        description = DECLARED.replace("/home/dev/delivering-repo", str(root))
        result = validate_code_root_declaration(description)
        assert result["declared"] is True
        assert result["valid"] is True
        assert result["action"] == "proceed"
        assert result["code_root"] == str(root)

    def test_a_missing_path_is_an_open_question(self):
        result = validate_code_root_declaration(DECLARED)
        assert result["valid"] is False
        assert result["action"] == "open_question"
        assert result["reason"] == REASON_PATH_NOT_FOUND
        assert result["code_root"] == "/home/dev/delivering-repo"

    def test_a_relative_path_is_an_open_question(self):
        description = DECLARED.replace(
            "/home/dev/delivering-repo", "relative/repo"
        )
        result = validate_code_root_declaration(description)
        assert result["valid"] is False
        assert result["action"] == "open_question"
        assert result["reason"] == REASON_RELATIVE_PATH

    def test_an_empty_declaration_is_an_open_question(self):
        result = validate_code_root_declaration("# Story\n\n## Code Root\n\n")
        assert result["declared"] is True
        assert result["valid"] is False
        assert result["reason"] == REASON_EMPTY_DECLARATION

    def test_an_existing_non_git_directory_is_an_open_question(self, tmp_path):
        plain = tmp_path / "plain"
        plain.mkdir()
        description = DECLARED.replace("/home/dev/delivering-repo", str(plain))
        result = validate_code_root_declaration(description)
        assert result["valid"] is False
        assert result["action"] == "open_question"

    def test_the_environment_cannot_mask_a_broken_declaration(self, tmp_path, monkeypatch):
        """``IMPLEMENT_CODE_ROOT`` must not downgrade an invalid declaration."""
        root = _git_root(tmp_path / "elsewhere")
        monkeypatch.setenv("IMPLEMENT_CODE_ROOT", str(root))
        result = validate_code_root_declaration(DECLARED)
        assert result["valid"] is False
        assert result["action"] == "open_question"
        assert result["reason"] == REASON_PATH_NOT_FOUND


# =========================================================================
# 3. check_code_root_declaration — the CLI the plan skill runs
# =========================================================================


class _FakeResult:
    def __init__(self, stdout: str, returncode: int = 0, stderr: str = ""):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr


class _FakeWlShow:
    """Runner answering ``wl show <id> --json`` with a fixed description."""

    def __init__(self, description: str):
        self._description = description

    def __call__(self, cmd):
        assert cmd[0] == "wl" and "show" in cmd and "--json" in cmd
        return _FakeResult(
            json.dumps(
                {"success": True, "workItem": {"id": "TEST-789", "description": self._description}}
            )
        )


class TestCheckCodeRootDeclaration:
    """The gate is a JSON verdict the plan skill can act on."""

    def test_proceeds_for_an_in_repo_item(self):
        result = check_code_root_declaration(
            "TEST-789", runner=_FakeWlShow("# In-repo item\n")
        )
        assert result["success"] is True
        assert result["action"] == "proceed"
        assert json.dumps(result)

    def test_open_question_for_an_unusable_declaration(self):
        result = check_code_root_declaration("TEST-789", runner=_FakeWlShow(DECLARED))
        assert result["action"] == "open_question"
        assert "/home/dev/delivering-repo" in result["error"]

    def test_an_unreadable_item_is_an_error_not_a_pass(self):
        """A failed fetch must never be reported as a passing gate."""

        def _failing(cmd):
            return _FakeResult("", returncode=1, stderr="no such item")

        result = check_code_root_declaration("TEST-789", runner=_failing)
        assert result["success"] is False
        assert result["action"] == "error"


class _RecordingRunner:
    """Answers ``wl show`` and records every command the helper issues."""

    def __init__(self, description: str, write_returncode: int = 0):
        self.calls: list[list[str]] = []
        self._description = description
        self._write_returncode = write_returncode

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        if "show" in cmd:
            return _FakeResult(
                json.dumps(
                    {
                        "success": True,
                        "workItem": {"id": "TEST-789", "description": self._description},
                    }
                )
            )
        return _FakeResult(
            json.dumps({"success": self._write_returncode == 0}),
            returncode=self._write_returncode,
            stderr="write failed" if self._write_returncode else "",
        )


class TestCarryCodeRootDeclarationCommand:
    """``plan_helpers.py carry-code-root`` writes the restored declaration."""

    def test_a_dropped_declaration_is_written_back(self):
        runner = _RecordingRunner(DECLARED)
        rewritten = "# Cross-repo item\n\n## Acceptance Criteria\n- Do the thing.\n"
        result = carry_code_root_declaration("TEST-789", rewritten, runner=runner)
        assert result["action"] == "carried_forward"
        updates = [cmd for cmd in runner.calls if "update" in cmd]
        assert len(updates) == 1
        assert updates[0][updates[0].index("-d") + 1].count("## Code Root") == 1

    def test_a_conflicting_rewrite_is_not_written(self):
        runner = _RecordingRunner(DECLARED)
        conflicting = DECLARED.replace("/home/dev/delivering-repo", "/home/dev/other")
        result = carry_code_root_declaration("TEST-789", conflicting, runner=runner)
        assert result["action"] == "conflict"
        assert all("update" not in cmd for cmd in runner.calls)

    def test_a_failed_write_is_reported_not_reported_as_carried(self):
        runner = _RecordingRunner(DECLARED, write_returncode=1)
        rewritten = "# Cross-repo item\n\n## Acceptance Criteria\n- Do the thing.\n"
        result = carry_code_root_declaration("TEST-789", rewritten, runner=runner)
        assert result["success"] is False
        assert result["action"] == "error"


class TestPlanCliSurface:
    """The plan skill invokes the gate as ``plan_helpers.py code-root <id>``."""

    def test_code_root_subcommand_returns_the_gate_json(self, monkeypatch, capsys):
        monkeypatch.setattr(
            plan_helpers,
            "_wl_show",
            lambda _id, runner=None: {"id": "TEST-789", "description": "# In-repo\n"},
        )
        monkeypatch.setattr(sys, "argv", ["plan_helpers.py", "code-root", "TEST-789"])
        plan_helpers.main()
        assert json.loads(capsys.readouterr().out)["action"] == "proceed"


# =========================================================================
# 4. The convention is stated once and referenced from both skills (AC5)
# =========================================================================


REFERENCE = REPO_ROOT / "docs" / "dev" / "interview-skill-reference.md"
INTAKE_SKILL = REPO_ROOT / "skill" / "intake" / "SKILL.md"
PLAN_SKILL = REPO_ROOT / "skill" / "plan" / "SKILL.md"
REFERENCE_LINK = "docs/dev/interview-skill-reference.md#code-root-declaration-cross-repo-items"


class TestConventionStatedOnce:
    """One statement in the reference; both SKILL.md files point at it."""

    def test_the_reference_states_the_convention(self):
        text = REFERENCE.read_text()
        assert "## Code Root declaration" in text
        assert "key_files_outside_checkout" in text

    @pytest.mark.parametrize("skill", [INTAKE_SKILL, PLAN_SKILL], ids=lambda p: p.parent.name)
    def test_both_skills_reference_it_without_restating_it(self, skill):
        text = skill.read_text()
        assert REFERENCE_LINK in text
        # Restating the rules would let the two copies drift apart.
        assert "key_files_outside_checkout" not in text
        assert "not_a_git_root" not in text

    def test_both_skills_name_the_command_they_run(self):
        assert "intake.py code-root" in INTAKE_SKILL.read_text()
        assert "plan_helpers.py code-root" in PLAN_SKILL.read_text()