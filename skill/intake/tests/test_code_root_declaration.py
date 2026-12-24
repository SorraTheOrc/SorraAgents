"""Tests for the intake-side ``## Code Root`` declaration (WL-0MXN5KT25005APPB).

Intake owns two things for a cross-repo item:

  AC1 — the conditional delivery-checkout question. It is asked **only** when
        the item's Key Files cannot exist in the worklog checkout, so an
        in-repo interview gains no question and no empty section.
  AC1/AC4 — the answer is written as a ``## Code Root`` section at the end of
        the description, and re-running with the same answer adds no duplicate
        section.

Every extraction/validation assertion here goes through
``shared.code_root`` (the single reader) rather than a local regex: a writer
that and a reader that disagree about the markdown form is the failure mode
these tests exist to catch (AC3 — no second parser).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

from intake.scripts import intake
from shared.code_root import extract_code_root_from_description
from shared.code_root_declaration import (
    REASON_CHECKOUT_UNKNOWN,
    REASON_IN_REPO,
    REASON_KEY_FILES_OUTSIDE,
    REASON_NO_KEY_FILES,
    render_code_root_section,
    should_ask_for_code_root,
)

ITEM_ID = "TEST-456"

# A real cross-repo shape: the item is tracked in one worklog and delivered in
# another, so its Key Files name paths that do not exist in the worklog tree.
CROSS_REPO_DESCRIPTION = """# Audit runner root attestation

## Acceptance Criteria
- Record the root actually read.

## Key Files

**Key Files:**

- `skill/audit/scripts/audit_runner.py` — record the attestation.
- `skill/audit/tests/test_audit_runner_freshness.py` — cover it.
"""

IN_REPO_DESCRIPTION = """# Shared reader

## Key Files

**Key Files:**

- `skill/shared/code_root.py` — read-only consumer.
"""


def _checkout_with(*relative_paths: str, root: Path) -> Path:
    """Create *relative_paths* inside a fake worklog checkout."""
    for relative in relative_paths:
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x\n")
    return root


# =========================================================================
# 1. should_ask_for_code_root — the conditional question (AC1)
# =========================================================================


class TestShouldAskForCodeRoot:
    """The question fires only when Key Files cannot live in the checkout."""

    def test_no_key_files_section_asks_nothing(self):
        """An item with no Key Files is treated as in-repo (asked nothing)."""
        verdict = should_ask_for_code_root("# Just a story\n", "/nowhere")
        assert verdict["ask"] is False
        assert verdict["reason"] == REASON_NO_KEY_FILES
        assert verdict["key_files"] == []

    def test_key_files_inside_the_checkout_ask_nothing(self, tmp_path):
        """All Key Files present in the worklog checkout → no extra question."""
        checkout = _checkout_with(
            "skill/shared/code_root.py", root=tmp_path
        )
        verdict = should_ask_for_code_root(IN_REPO_DESCRIPTION, str(checkout))
        assert verdict["ask"] is False
        assert verdict["reason"] == REASON_IN_REPO
        assert verdict["outside"] == []

    def test_key_files_absent_from_the_checkout_ask(self, tmp_path):
        """A Key File the checkout cannot hold makes the item cross-repo."""
        checkout = _checkout_with("skill/other/thing.py", root=tmp_path)
        verdict = should_ask_for_code_root(CROSS_REPO_DESCRIPTION, str(checkout))
        assert verdict["ask"] is True
        assert verdict["reason"] == REASON_KEY_FILES_OUTSIDE
        assert verdict["outside"] == [
            "skill/audit/scripts/audit_runner.py",
            "skill/audit/tests/test_audit_runner_freshness.py",
        ]

    def test_absolute_key_file_inside_the_checkout_is_not_outside(self, tmp_path):
        """An absolute path under the checkout still counts as in-repo."""
        checkout = _checkout_with("skill/shared/code_root.py", root=tmp_path)
        description = IN_REPO_DESCRIPTION.replace(
            "`skill/shared/code_root.py`", f"`{checkout}/skill/shared/code_root.py`"
        )
        verdict = should_ask_for_code_root(description, str(checkout))
        assert verdict["ask"] is False
        assert verdict["reason"] == REASON_IN_REPO

    def test_absolute_key_file_elsewhere_is_outside(self, tmp_path):
        """An absolute path in another repository makes the item cross-repo."""
        checkout = _checkout_with("skill/other/thing.py", root=tmp_path)
        description = IN_REPO_DESCRIPTION.replace(
            "`skill/shared/code_root.py`",
            "/home/someone/other/repo/skill/shared/code_root.py",
        )
        verdict = should_ask_for_code_root(description, str(checkout))
        assert verdict["ask"] is True
        assert verdict["outside"] == ["/home/someone/other/repo/skill/shared/code_root.py"]

    def test_unknown_checkout_asks_nothing(self):
        """Without a checkout the verdict cannot judge, so nothing is asked."""
        verdict = should_ask_for_code_root(CROSS_REPO_DESCRIPTION, None)
        assert verdict["ask"] is False
        assert verdict["reason"] == REASON_CHECKOUT_UNKNOWN


# =========================================================================
# 2. render_code_root_section — writing the answer (AC1, AC3, AC4)
# =========================================================================


class TestRenderCodeRootSection:
    """The answer lands as one ``## Code Root`` section, idempotently."""

    def test_appends_at_the_end_when_absent(self):
        result = render_code_root_section("# Story\n", "/home/dev/SorraAgents")
        assert result["changed"] is True
        assert result["action"] == "appended"
        assert result["description"].rstrip().endswith(
            "## Code Root\n\n/home/dev/SorraAgents"
        )

    def test_rerun_with_the_same_answer_adds_no_duplicate(self):
        once = render_code_root_section("# Story\n", "/home/dev/SorraAgents")
        twice = render_code_root_section(once["description"], "/home/dev/SorraAgents")
        assert twice["changed"] is False
        assert twice["action"] == "unchanged"
        assert twice["description"] == once["description"]
        assert twice["description"].count("## Code Root") == 1

    def test_a_changed_answer_replaces_rather_than_duplicates(self):
        once = render_code_root_section("# Story\n", "/home/dev/SorraAgents")
        moved = render_code_root_section(once["description"], "/home/dev/ContextHub")
        assert moved["changed"] is True
        assert moved["action"] == "replaced"
        assert moved["description"].count("## Code Root") == 1
        assert "/home/dev/SorraAgents" not in moved["description"]
        assert extract_code_root_from_description(moved["description"]) == "/home/dev/ContextHub"

    def test_an_empty_section_is_filled_not_duplicated(self):
        drafted = "# Story\n\n## Code Root\n\n## Deliverables\n- thing\n"
        result = render_code_root_section(drafted, "/home/dev/SorraAgents")
        assert result["changed"] is True
        assert result["description"].count("## Code Root") == 1
        assert extract_code_root_from_description(result["description"]) == "/home/dev/SorraAgents"

    def test_sections_after_the_declaration_are_preserved(self):
        """A declaration is not the last section forever — later text survives."""
        drafted = (
            "# Story\n\n## Code Root\n\n/home/dev/SorraAgents\n\n"
            "## Traces to parent acceptance criteria\n\n- Parent AC2\n"
        )
        result = render_code_root_section(drafted, "/home/dev/ContextHub")
        assert "## Traces to parent acceptance criteria" in result["description"]
        assert result["description"].index("## Code Root") < result["description"].index(
            "## Traces to parent"
        )
        assert extract_code_root_from_description(result["description"]) == "/home/dev/ContextHub"

    @pytest.mark.parametrize("answer", ["relative/path", "", "   "])
    def test_a_non_absolute_answer_is_refused(self, answer):
        """Only an absolute checkout path can be written (the reader rejects less)."""
        with pytest.raises(ValueError):
            render_code_root_section("# Story\n", answer)

    def test_written_section_reads_back_through_the_shared_reader(self, tmp_path):
        """Writer/reader agreement — no second parser (AC3)."""
        written = render_code_root_section(
            CROSS_REPO_DESCRIPTION, "/home/rgardler/projects/SorraAgents"
        )["description"]
        assert (
            extract_code_root_from_description(written)
            == "/home/rgardler/projects/SorraAgents"
        )
        # The Key Files section is untouched by the append.
        assert "`skill/audit/scripts/audit_runner.py`" in written


# =========================================================================
# 3. intake.py code-root — the CLI the interview drives
# =========================================================================


class _RunWlRecorder:
    """Records ``run_wl`` calls and answers ``wl show`` from a fixed item."""

    def __init__(self, description: str, show_payload: dict | None = None):
        self.calls: list[list[str]] = []
        self._description = description
        self._show_payload = show_payload

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append(list(cmd))
        if "show" in cmd:
            payload = self._show_payload or {
                "success": True,
                "workItem": {"id": ITEM_ID, "description": self._description},
            }
            return payload
        return {"success": True}


class TestIntakeCodeRootCommand:
    """``intake.py code-root`` answers the question or records the answer."""

    def test_verdict_only_mode_asks_and_writes_nothing(self, tmp_path):
        checkout = _checkout_with("skill/other/thing.py", root=tmp_path)
        recorder = _RunWlRecorder(CROSS_REPO_DESCRIPTION)
        with mock.patch.object(intake, "run_wl", side_effect=recorder):
            result = intake.cmd_code_root(
                ITEM_ID, worklog_checkout=str(checkout), runner=recorder
            )
        assert result["success"] is True
        assert result["ask"] is True
        assert "description" not in result
        assert all("update" not in cmd for cmd in recorder.calls)

    def test_answering_writes_the_declaration_once(self, tmp_path):
        checkout = _checkout_with("skill/other/thing.py", root=tmp_path)
        recorder = _RunWlRecorder("# Story\n")
        with mock.patch.object(intake, "run_wl", side_effect=recorder):
            result = intake.cmd_code_root(
                ITEM_ID,
                code_root="/home/rgardler/projects/SorraAgents",
                worklog_checkout=str(checkout),
                runner=recorder,
            )
        assert result["success"] is True
        assert result["action"] == "appended"
        updates = [cmd for cmd in recorder.calls if "update" in cmd]
        assert len(updates) == 1
        written = updates[0][updates[0].index("-d") + 1]
        assert extract_code_root_from_description(written) == "/home/rgardler/projects/SorraAgents"
        assert written.count("## Code Root") == 1

    def test_a_re_run_with_the_same_answer_writes_nothing(self, tmp_path):
        """Idempotence at the CLI level: no write, no duplicate section."""
        checkout = _checkout_with("skill/other/thing.py", root=tmp_path)
        described = render_code_root_section(
            "# Story\n", "/home/rgardler/projects/SorraAgents"
        )["description"]
        recorder = _RunWlRecorder(described)
        with mock.patch.object(intake, "run_wl", side_effect=recorder):
            result = intake.cmd_code_root(
                ITEM_ID,
                code_root="/home/rgardler/projects/SorraAgents",
                worklog_checkout=str(checkout),
                runner=recorder,
            )
        assert result["action"] == "unchanged"
        assert all("update" not in cmd for cmd in recorder.calls)

    def test_the_cli_exposes_the_subcommand(self):
        parser = intake.build_parser()
        args = parser.parse_args(["code-root", ITEM_ID])
        assert args.command == "code-root"
        assert args.item_id == ITEM_ID

    def test_json_output_shape(self, tmp_path):
        """The command is agent-facing: it always answers with JSON-able data."""
        recorder = _RunWlRecorder(IN_REPO_DESCRIPTION)
        with mock.patch.object(intake, "run_wl", side_effect=recorder):
            result = intake.cmd_code_root(ITEM_ID, worklog_checkout=str(tmp_path), runner=recorder)
        assert json.dumps(result)