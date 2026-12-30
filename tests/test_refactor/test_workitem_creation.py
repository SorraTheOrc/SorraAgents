"""Tests for work item creation from detected code smells.

These tests verify that:
- Work items are created with correct title, description, and tags via ``wl create``
- Priority is mapped correctly from smell severity levels
- Duplicate work items are prevented via existing REFACTOR comment detection
- Worklog CLI calls are properly constructed and invoked

The target implementation lives in skill/refactor/workitem_creation.py.

Related work items:
- SA-0MQA70XZK0033GOE
- SA-0MQJLXMV7002X1VY (Refactor skill creates phantom work items)
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

# Ensure repo root is on sys.path
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def temp_dir() -> Path:
    """Create a temporary directory for test file operations."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def sample_smell_critical() -> dict[str, Any]:
    """A critical-severity code smell finding."""
    return {
        "file": "src/main.py",
        "line": 42,
        "severity": "critical",
        "message": "Hardcoded API key detected in source code",
        "source": "linter",
        "smell_type": "security",
        "code": "S105",
    }


@pytest.fixture
def sample_smell_high() -> dict[str, Any]:
    """A high-severity code smell finding."""
    return {
        "file": "src/main.py",
        "line": 15,
        "severity": "high",
        "message": "Function `process_data` has cyclomatic complexity of 25",
        "source": "llm",
        "smell_type": "complex_function",
        "code": "CC001",
    }


@pytest.fixture
def sample_smell_medium() -> dict[str, Any]:
    """A medium-severity code smell finding."""
    return {
        "file": "src/utils.py",
        "line": 30,
        "severity": "medium",
        "message": "`os` imported but unused",
        "source": "linter",
        "smell_type": "unused_import",
        "code": "F401",
    }


@pytest.fixture
def sample_smell_low() -> dict[str, Any]:
    """A low-severity code smell finding."""
    return {
        "file": "src/utils.py",
        "line": 5,
        "severity": "low",
        "message": "Missing docstring for public function `helper`",
        "source": "linter",
        "smell_type": "documentation",
        "code": "D100",
    }


@pytest.fixture
def mock_wl_create_json() -> str:
    """Mock JSON output from a successful ``wl create`` command."""
    result = {
        "success": True,
        "workItem": {
            "id": "SA-0MOCK1234X000WORK",
            "title": "Refactor: Security issue in src/main.py",
            "status": "open",
            "priority": "high",
        },
    }
    return json.dumps(result)


# ---------------------------------------------------------------------------
# Helper: mock subprocess.run for wl commands
# ---------------------------------------------------------------------------


def _strip_worklog_dir(argv: list[str] | str) -> list[str]:
    """Return *argv* without its ``--worklog-dir <path>`` global flag pair.

    Creation sites resolve the owning store through the shared
    ``work_item_ownership`` helper and pass ``--worklog-dir``; stripping the
    flag keeps these fakes matching the underlying ``wl`` command shape.
    """
    tokens = (
        list(argv) if isinstance(argv, (list, tuple)) else str(argv).split()
    )
    if "--worklog-dir" in tokens:
        idx = tokens.index("--worklog-dir")
        del tokens[idx:idx + 2]
    return tokens


def _wl_subcommand(tokens: list[str]) -> str | None:
    """Return the ``wl`` subcommand in *tokens*, skipping global flags."""
    i = 1 if tokens and tokens[0] == "wl" else 0
    while i < len(tokens):
        if tokens[i] == "--worklog-dir":
            i += 2
            continue
        if tokens[i].startswith("-"):
            i += 1
            continue
        return tokens[i]
    return None


def _make_fake_subprocess_run(
    responses: dict[str, subprocess.CompletedProcess],
) -> Any:
    """Build a fake subprocess.run that returns predefined responses.

    ``responses`` maps a cmd string (``" ".join(cmd)``) to a
    ``subprocess.CompletedProcess`` instance.  If a command is not found the
    fake raises ``FileNotFoundError``. Resolved ``--worklog-dir`` flags are
    ignored when matching, since ownership wiring is covered by dedicated
    tests.
    """

    def fake_run(
        cmd: list[str] | str,
        *args: Any,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess:
        key = " ".join(_strip_worklog_dir(cmd))
        if key not in responses:
            raise FileNotFoundError(f"Unexpected command: {key}")
        return responses[key]

    return fake_run


def _cp(
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess:
    """Shortcut to build a subprocess.CompletedProcess instance."""
    return subprocess.CompletedProcess(
        args=[],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _build_wl_create_cmd(title: str, description: str, priority: str) -> str:
    """Build the expected ``wl create`` command string for matching."""
    return (
        f"wl create --title {title} --description {description}"
        f" --priority {priority} --issue-type task --tags Refactor --json"
    )


# The single exact-identity lookup command (SA-0MWE1E4GQ004E1JG AC3).
FINDING_KEY_LIST_CMD = "wl list Refactor-Finding-Key: --json"


# ---------------------------------------------------------------------------
# Tests: Priority Mapping
# ---------------------------------------------------------------------------


class TestPriorityMapping:
    """Priority mapping from smell severity to work item priority."""

    def test_critical_severity_maps_to_high_priority(self):
        """Critical severity maps to 'high' priority."""
        from refactor.workitem_creation import severity_to_priority

        assert severity_to_priority("critical") == "high"

    def test_high_severity_maps_to_high_priority(self):
        """High severity maps to 'high' priority."""
        from refactor.workitem_creation import severity_to_priority

        assert severity_to_priority("high") == "high"

    def test_medium_severity_maps_to_medium_priority(self):
        """Medium severity maps to 'medium' priority."""
        from refactor.workitem_creation import severity_to_priority

        assert severity_to_priority("medium") == "medium"

    def test_low_severity_maps_to_low_priority(self):
        """Low severity maps to 'low' priority."""
        from refactor.workitem_creation import severity_to_priority

        assert severity_to_priority("low") == "low"

    def test_unknown_severity_defaults_to_medium_priority(self):
        """Unknown severity defaults to 'medium' priority."""
        from refactor.workitem_creation import severity_to_priority

        assert severity_to_priority("unknown") == "medium"
        assert severity_to_priority("") == "medium"
        assert severity_to_priority("blah") == "medium"


# ---------------------------------------------------------------------------
# Tests: Work Item Title Generation
# ---------------------------------------------------------------------------


class TestWorkItemTitleGeneration:
    """Title generation for smell-based work items."""

    def test_title_includes_smell_type(self, sample_smell_critical):
        """Title contains the smell type label."""
        from refactor.workitem_creation import build_smell_title

        title = build_smell_title(sample_smell_critical)
        assert "security" in title.lower()

    def test_title_includes_file_path(self, sample_smell_high):
        """Title contains the file path."""
        from refactor.workitem_creation import build_smell_title

        title = build_smell_title(sample_smell_high)
        assert "src/main.py" in title

    def test_title_starts_with_refactor_prefix(self, sample_smell_medium):
        """Title starts with 'Refactor:' prefix."""
        from refactor.workitem_creation import build_smell_title

        title = build_smell_title(sample_smell_medium)
        assert title.startswith("Refactor:")

    def test_title_is_reasonable_length(self, sample_smell_low):
        """Title is not excessively long."""
        from refactor.workitem_creation import build_smell_title

        title = build_smell_title(sample_smell_low)
        assert len(title) < 200


# ---------------------------------------------------------------------------
# Tests: Work Item Description Generation
# ---------------------------------------------------------------------------


class TestWorkItemDescriptionGeneration:
    """Description generation for smell-based work items."""

    def test_description_includes_file_and_line(self, sample_smell_critical):
        """Description contains the file path and line number."""
        from refactor.workitem_creation import build_smell_description

        desc = build_smell_description(sample_smell_critical)
        assert "src/main.py" in desc
        assert "42" in desc or ":42" in desc

    def test_description_includes_smell_type_and_severity(
        self, sample_smell_high
    ):
        """Description contains the smell type and severity."""
        from refactor.workitem_creation import build_smell_description

        desc = build_smell_description(sample_smell_high)
        assert "complex_function" in desc
        assert "high" in desc

    def test_description_includes_message(self, sample_smell_medium):
        """Description contains the original detection message."""
        from refactor.workitem_creation import build_smell_description

        desc = build_smell_description(sample_smell_medium)
        assert "os" in desc
        assert "unused" in desc

    def test_description_is_markdown_formatted(self, sample_smell_low):
        """Description uses markdown formatting for readability."""
        from refactor.workitem_creation import build_smell_description

        desc = build_smell_description(sample_smell_low)
        assert "**" in desc or "## " in desc or "- " in desc or "`" in desc


# ---------------------------------------------------------------------------
# Tests: Worklog CLI Integration
# ---------------------------------------------------------------------------


class TestWorklogCLIIntegration:
    """Worklog CLI integration for creating work items."""

    @pytest.fixture
    def referent_critical(self, temp_dir: Path, sample_smell_critical):
        """Create the file referenced by sample_smell_critical on disk."""
        smell = dict(sample_smell_critical)
        file_path = temp_dir / smell["file"]
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("import os\n")
        smell["file"] = str(file_path)
        return smell

    @pytest.fixture
    def referent_medium(self, temp_dir: Path, sample_smell_medium):
        """Create the file referenced by sample_smell_medium on disk."""
        smell = dict(sample_smell_medium)
        file_path = temp_dir / smell["file"]
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("import os\n")
        smell["file"] = str(file_path)
        return smell

    @pytest.fixture
    def referent_high(self, temp_dir: Path, sample_smell_high):
        """Create the file referenced by sample_smell_high on disk."""
        smell = dict(sample_smell_high)
        file_path = temp_dir / smell["file"]
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("import os\n")
        smell["file"] = str(file_path)
        return smell

    def test_creates_work_item_via_wl_cli(
        self,
        monkeypatch,
        referent_critical,
        mock_wl_create_json,
    ):
        """Calls ``wl create`` with correct arguments and returns the ID."""
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
            create_smell_work_item,
            severity_to_priority,
        )

        title = build_smell_title(referent_critical)
        description = build_smell_description(referent_critical)
        priority = severity_to_priority(referent_critical["severity"])

        expected_list_cmd = FINDING_KEY_LIST_CMD
        expected_create_cmd = _build_wl_create_cmd(title, description, priority)

        responses = {
            expected_list_cmd: _cp(stdout='{"success":true,"workItems":[]}'),
            expected_create_cmd: _cp(stdout=mock_wl_create_json),
        }
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )

        work_item_id = create_smell_work_item(referent_critical)
        assert work_item_id == "SA-0MOCK1234X000WORK"

    def test_creates_work_item_with_correct_priority(
        self, monkeypatch, referent_medium, mock_wl_create_json
    ):
        """Work item is created with the priority mapped from severity."""
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
            create_smell_work_item,
            severity_to_priority,
        )

        title = build_smell_title(referent_medium)
        description = build_smell_description(referent_medium)
        priority = severity_to_priority(referent_medium["severity"])

        expected_list_cmd = FINDING_KEY_LIST_CMD
        expected_create_cmd = _build_wl_create_cmd(title, description, priority)

        responses = {
            expected_list_cmd: _cp(stdout='{"success":true,"workItems":[]}'),
            expected_create_cmd: _cp(stdout=mock_wl_create_json),
        }
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )

        work_item_id = create_smell_work_item(referent_medium)
        assert work_item_id is not None
        assert work_item_id.startswith("SA-")

    def test_includes_refactor_tag(
        self, monkeypatch, referent_high, mock_wl_create_json
    ):
        """Work item is created with 'Refactor' tag."""
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
            create_smell_work_item,
            severity_to_priority,
        )

        title = build_smell_title(referent_high)
        description = build_smell_description(referent_high)
        priority = severity_to_priority(referent_high["severity"])

        expected_list_cmd = FINDING_KEY_LIST_CMD
        expected_create_cmd = _build_wl_create_cmd(title, description, priority)

        responses = {
            expected_list_cmd: _cp(stdout='{"success":true,"workItems":[]}'),
            expected_create_cmd: _cp(stdout=mock_wl_create_json),
        }
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )

        work_item_id = create_smell_work_item(referent_high)
        assert work_item_id is not None

    def test_creates_work_item_with_valid_issue_type(
        self, monkeypatch, referent_high, mock_wl_create_json
    ):
        """Every filed item carries a configured issue type (SA-0MY691CB3008M19O)."""
        from refactor.workitem_creation import create_smell_work_item

        captured: list[list[str]] = []

        def _fake_run(cmd, *args, **kwargs):
            tokens = _strip_worklog_dir(cmd)
            captured.append(tokens)
            key = " ".join(tokens)
            if key == FINDING_KEY_LIST_CMD:
                return _cp(stdout='{"success":true,"workItems":[]}')
            if key.startswith("wl create "):
                return _cp(stdout=mock_wl_create_json)
            raise FileNotFoundError(f"Unexpected command: {key}")

        monkeypatch.setattr(subprocess, "run", _fake_run)

        assert create_smell_work_item(referent_high) is not None

        create_cmds = [c for c in captured if len(c) > 1 and c[1] == "create"]
        assert len(create_cmds) == 1
        cmd = create_cmds[0]
        assert "--issue-type" in cmd
        issue_type = cmd[cmd.index("--issue-type") + 1]
        assert issue_type in {
            "bug", "docs", "feature", "task", "epic", "chore"
        }

    def test_filed_tags_are_canonical_only(
        self, monkeypatch, referent_high, mock_wl_create_json
    ):
        """The filed item uses the canonical tag only, never a synonym."""
        from refactor.workitem_creation import create_smell_work_item

        captured: list[list[str]] = []

        def _fake_run(cmd, *args, **kwargs):
            tokens = _strip_worklog_dir(cmd)
            captured.append(tokens)
            key = " ".join(tokens)
            if key == FINDING_KEY_LIST_CMD:
                return _cp(stdout='{"success":true,"workItems":[]}')
            if key.startswith("wl create "):
                return _cp(stdout=mock_wl_create_json)
            raise FileNotFoundError(f"Unexpected command: {key}")

        monkeypatch.setattr(subprocess, "run", _fake_run)

        assert create_smell_work_item(referent_high) is not None

        create_cmds = [c for c in captured if len(c) > 1 and c[1] == "create"]
        assert len(create_cmds) == 1
        cmd = create_cmds[0]
        tags = cmd[cmd.index("--tags") + 1]
        assert tags == "Refactor"
        assert "refactor" not in tags.split(",")

    def test_handles_wl_cli_failure_gracefully(
        self, monkeypatch, sample_smell_low
    ):
        """When ``wl create`` fails, returns None rather than crashing."""
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
            create_smell_work_item,
            severity_to_priority,
        )

        title = build_smell_title(sample_smell_low)
        description = build_smell_description(sample_smell_low)
        priority = severity_to_priority(sample_smell_low["severity"])

        expected_cmd = _build_wl_create_cmd(title, description, priority)
        # Simulate a non-zero return code
        responses = {expected_cmd: _cp(returncode=1, stderr="error")}
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )

        result = create_smell_work_item(sample_smell_low)
        assert result is None

    def test_handles_wl_cli_unexpected_output(
        self, monkeypatch, sample_smell_critical
    ):
        """When ``wl create`` returns unparseable output, returns None."""
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
            create_smell_work_item,
            severity_to_priority,
        )

        title = build_smell_title(sample_smell_critical)
        description = build_smell_description(sample_smell_critical)
        priority = severity_to_priority(sample_smell_critical["severity"])

        expected_cmd = _build_wl_create_cmd(title, description, priority)
        responses = {expected_cmd: _cp(stdout="not valid json {{{")}
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )

        result = create_smell_work_item(sample_smell_critical)
        assert result is None

    def test_handles_missing_wl_command(
        self, monkeypatch, sample_smell_medium
    ):
        """When ``wl`` is not installed, returns None rather than crashing."""
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
            create_smell_work_item,
            severity_to_priority,
        )

        title = build_smell_title(sample_smell_medium)
        description = build_smell_description(sample_smell_medium)
        priority = severity_to_priority(sample_smell_medium["severity"])

        expected_cmd = _build_wl_create_cmd(title, description, priority)
        responses = {expected_cmd: _cp(returncode=127, stderr="command not found")}
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )

        result = create_smell_work_item(sample_smell_medium)
        assert result is None

    def test_empty_smell_list_returns_empty(
        self,
        monkeypatch,
    ):
        """Creating work items from an empty list returns an empty list."""
        from refactor.workitem_creation import create_smell_work_items

        results = create_smell_work_items([])
        assert results == []

    def test_create_multiple_work_items(
        self,
        monkeypatch,
        temp_dir,
        sample_smell_critical,
        sample_smell_medium,
        mock_wl_create_json,
    ):
        """Creating work items for multiple smells returns all IDs."""
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
            create_smell_work_item,
            severity_to_priority,
        )

        # Create files on disk
        fp1 = temp_dir / "src" / "main.py"
        fp1.parent.mkdir(parents=True, exist_ok=True)
        fp1.write_text("import os\n")

        scent1 = dict(sample_smell_critical)
        scent1["file"] = str(fp1)

        scent2 = dict(sample_smell_medium)
        fp2 = temp_dir / "src" / "utils.py"
        fp2.parent.mkdir(parents=True, exist_ok=True)
        fp2.write_text("import sys\n")
        scent2["file"] = str(fp2)

        title1 = build_smell_title(scent1)
        desc1 = build_smell_description(scent1)
        pri1 = severity_to_priority(scent1["severity"])
        cmd1 = _build_wl_create_cmd(title1, desc1, pri1)

        empty_list = '{"success":true,"workItems":[]}'
        responses = {
            FINDING_KEY_LIST_CMD: _cp(stdout=empty_list),
            cmd1: _cp(stdout=mock_wl_create_json),
        }
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )

        # Test first smell
        id1 = create_smell_work_item(scent1)
        assert id1 == "SA-0MOCK1234X000WORK"


# ---------------------------------------------------------------------------
# Tests: Duplicate Prevention
# ---------------------------------------------------------------------------


class TestDuplicatePrevention:
    """Duplicate work item prevention via code comment detection."""

    def test_detects_existing_refactor_comment(
        self, monkeypatch, temp_dir: Path
    ):
        """Detects a REFACTOR comment pointing to a live work item."""
        file_path = temp_dir / "src" / "example.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(
            "# <!-- REFACTOR-SA-0MOCK9999\n"
            "# smell: security\n"
            "# description: Hardcoded API key\n"
            "# -->\n"
            "import os\n"
            "\n"
            'API_KEY = "sk-12345"\n'
        )

        live_list = json.dumps({
            "success": True,
            "workItems": [{"id": "SA-0MOCK9999", "status": "open"}],
        })
        responses = {FINDING_KEY_LIST_CMD: _cp(stdout=live_list)}
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        from refactor.workitem_creation import has_existing_smell_comment

        assert (
            has_existing_smell_comment(str(file_path), "security") is True
        )

    def test_no_duplicate_when_no_comment_exists(self, temp_dir: Path):
        """Returns False when no REFACTOR comment exists for the smell type."""
        file_path = temp_dir / "src" / "example.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(
            "import os\n"
            "\n"
            'API_KEY = "sk-12345"\n'
        )

        from refactor.workitem_creation import has_existing_smell_comment

        assert (
            has_existing_smell_comment(str(file_path), "security") is False
        )

    def test_different_smell_type_not_blocked(self, temp_dir: Path):
        """REFACTOR comment for one smell type does not block a different type."""
        file_path = temp_dir / "src" / "example.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(
            "# <!-- REFACTOR-SA-0MOCK9999\n"
            "# smell: security\n"
            "# description: Hardcoded API key\n"
            "# -->\n"
            "import os\n"
        )

        from refactor.workitem_creation import has_existing_smell_comment

        # Different smell type should not be blocked
        assert (
            has_existing_smell_comment(str(file_path), "complex_function")
            is False
        )

    def test_skip_creation_when_duplicate_exists(
        self,
        monkeypatch,
        temp_dir: Path,
        sample_smell_critical,
    ):
        """Work item creation is skipped when a duplicate REFACTOR comment exists."""
        file_path = temp_dir / "src" / "main.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(
            "# <!-- REFACTOR-SA-0MOCK9999\n"
            "# smell: security\n"
            "# description: Hardcoded API key\n"
            "# -->\n"
            'API_KEY = "sk-12345"\n'
        )

        from refactor.workitem_creation import (
            create_smell_work_item,
        )

        live_list = json.dumps({
            "success": True,
            "workItems": [{"id": "SA-0MOCK9999", "status": "open"}],
        })
        responses = {FINDING_KEY_LIST_CMD: _cp(stdout=live_list)}
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        # Override the file path in the smell to match our temp file
        smell = dict(sample_smell_critical)
        smell["file"] = str(file_path)

        # If the module has duplicate detection, it should skip and return None
        result = create_smell_work_item(smell)
        assert result is None

    def test_creates_work_item_when_no_duplicate(
        self,
        monkeypatch,
        temp_dir: Path,
        sample_smell_high,
        mock_wl_create_json,
    ):
        """Work item is created when no duplicate REFACTOR comment exists."""
        file_path = temp_dir / "src" / "main.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("import os\n")

        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
            create_smell_work_item,
            severity_to_priority,
        )

        smell = dict(sample_smell_high)
        smell["file"] = str(file_path)

        title = build_smell_title(smell)
        description = build_smell_description(smell)
        priority = severity_to_priority(smell["severity"])

        expected_cmd = _build_wl_create_cmd(title, description, priority)
        responses = {expected_cmd: _cp(stdout=mock_wl_create_json)}
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )

        result = create_smell_work_item(smell)
        assert result == "SA-0MOCK1234X000WORK"

    def test_empty_file_returns_false(self, temp_dir: Path):
        """An empty file has no existing REFACTOR comments."""
        file_path = temp_dir / "empty.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("")

        from refactor.workitem_creation import has_existing_smell_comment

        assert (
            has_existing_smell_comment(str(file_path), "security") is False
        )

    def test_nonexistent_file_returns_false(self, temp_dir: Path):
        """A nonexistent file returns False (no duplicate)."""
        file_path = temp_dir / "nonexistent.py"

        from refactor.workitem_creation import has_existing_smell_comment

        assert (
            has_existing_smell_comment(str(file_path), "security") is False
        )


# ---------------------------------------------------------------------------
# Tests: Lifecycle-aware REFACTOR comment guard (SA-0MXCBATQ60052WAA)
# ---------------------------------------------------------------------------


class TestLifecycleAwareSmellCommentGuard:
    """Guard 2 only suppresses a smell while its marker points at a live item."""

    @staticmethod
    def _write_marker_file(temp_dir: Path, body: str) -> Path:
        file_path = temp_dir / "src" / "example.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(body)
        return file_path

    @staticmethod
    def _marker_block(item_id: str, smell: str) -> str:
        return (
            f"# <!-- REFACTOR-{item_id}\n"
            f"# smell: {smell}\n"
            "# description: A code smell\n"
            "# -->\n"
        )

    @staticmethod
    def _mock_list(monkeypatch, work_items: list[dict[str, Any]]) -> None:
        payload = json.dumps({"success": True, "workItems": work_items})
        responses = {FINDING_KEY_LIST_CMD: _cp(stdout=payload)}
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

    @pytest.mark.parametrize("status", ["open", "in-progress"])
    def test_live_marker_suppresses_smell(
        self, monkeypatch, temp_dir: Path, status: str
    ):
        """AC1: a matching marker pointing at a live item returns True."""
        file_path = self._write_marker_file(
            temp_dir, self._marker_block("SA-0LIVEXX", "security")
        )
        self._mock_list(
            monkeypatch, [{"id": "SA-0LIVEXX", "status": status}]
        )

        from refactor.workitem_creation import has_existing_smell_comment

        assert has_existing_smell_comment(str(file_path), "security") is True

    @pytest.mark.parametrize("status", ["completed", "deleted"])
    def test_terminal_marker_does_not_suppress_smell(
        self, monkeypatch, temp_dir: Path, status: str
    ):
        """AC2: a marker pointing at a completed/deleted item returns False."""
        file_path = self._write_marker_file(
            temp_dir, self._marker_block("SA-0GONEX", "security")
        )
        self._mock_list(
            monkeypatch, [{"id": "SA-0GONEX", "status": status}]
        )

        from refactor.workitem_creation import has_existing_smell_comment

        assert has_existing_smell_comment(str(file_path), "security") is False

    def test_unknown_marker_id_does_not_suppress_smell(
        self, monkeypatch, temp_dir: Path
    ):
        """AC2: a marker whose ID resolves to no item returns False."""
        file_path = self._write_marker_file(
            temp_dir, self._marker_block("SA-0MISSING", "security")
        )
        self._mock_list(monkeypatch, [])

        from refactor.workitem_creation import has_existing_smell_comment

        assert has_existing_smell_comment(str(file_path), "security") is False

    def test_mixed_markers_suppress_when_any_marker_is_live(
        self, monkeypatch, temp_dir: Path
    ):
        """Mixed markers: one terminal + one live still suppresses the file."""
        file_path = self._write_marker_file(
            temp_dir,
            self._marker_block("SA-0DONEXX", "security")
            + self._marker_block("SA-0OPENXX", "security"),
        )
        self._mock_list(
            monkeypatch,
            [
                {"id": "SA-0DONEXX", "status": "completed"},
                {"id": "SA-0OPENXX", "status": "open"},
            ],
        )

        from refactor.workitem_creation import has_existing_smell_comment

        assert has_existing_smell_comment(str(file_path), "security") is True

    def test_mixed_smell_types_only_match_requested_type(
        self, monkeypatch, temp_dir: Path
    ):
        """Mixed markers with different smell types are matched individually."""
        file_path = self._write_marker_file(
            temp_dir,
            self._marker_block("SA-0DONEXX", "security")
            + self._marker_block("SA-0OPENXX", "complex_function"),
        )
        self._mock_list(
            monkeypatch,
            [
                {"id": "SA-0DONEXX", "status": "completed"},
                {"id": "SA-0OPENXX", "status": "open"},
            ],
        )

        from refactor.workitem_creation import has_existing_smell_comment

        assert has_existing_smell_comment(str(file_path), "security") is False
        assert (
            has_existing_smell_comment(str(file_path), "complex_function")
            is True
        )

    def test_lifecycle_check_is_one_batched_wl_list_call(
        self, monkeypatch, temp_dir: Path
    ):
        """AC3: several markers resolve with one wl list, never wl show."""
        file_path = self._write_marker_file(
            temp_dir,
            self._marker_block("SA-0ONEXXX", "security")
            + self._marker_block("SA-0TWOXXX", "security")
            + self._marker_block("SA-0THREEXX", "security"),
        )
        payload = json.dumps({
            "success": True,
            "workItems": [{"id": "SA-0TWOXXX", "status": "open"}],
        })
        commands: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            argv = list(cmd)
            commands.append(argv)
            return _cp(stdout=payload)

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        from refactor.workitem_creation import has_existing_smell_comment

        assert has_existing_smell_comment(str(file_path), "security") is True
        assert commands == [["wl", "list", "Refactor-Finding-Key:", "--json"]]
        assert not any("show" in cmd for cmd in commands)

    def test_lookup_nonzero_exit_fails_open(
        self, monkeypatch, temp_dir: Path
    ):
        """AC4: a failed wl list returns False so the smell is filed."""
        file_path = self._write_marker_file(
            temp_dir, self._marker_block("SA-0LIVEXX", "security")
        )
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **k: _cp(returncode=1, stderr="wl failed"),
        )
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        from refactor.workitem_creation import has_existing_smell_comment

        assert has_existing_smell_comment(str(file_path), "security") is False

    def test_lookup_invalid_json_fails_open(
        self, monkeypatch, temp_dir: Path
    ):
        """AC4: unparseable wl list output returns False."""
        file_path = self._write_marker_file(
            temp_dir, self._marker_block("SA-0LIVEXX", "security")
        )
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **k: _cp(returncode=0, stdout="not json {{{"),
        )
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        from refactor.workitem_creation import has_existing_smell_comment

        assert has_existing_smell_comment(str(file_path), "security") is False

    def test_lookup_exception_fails_open(
        self, monkeypatch, temp_dir: Path
    ):
        """AC4: a subprocess failure returns False."""
        file_path = self._write_marker_file(
            temp_dir, self._marker_block("SA-0LIVEXX", "security")
        )

        def boom(*args, **kwargs):
            raise FileNotFoundError("wl disappeared")

        monkeypatch.setattr(subprocess, "run", boom)
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        from refactor.workitem_creation import has_existing_smell_comment

        assert has_existing_smell_comment(str(file_path), "security") is False

    def test_missing_wl_binary_fails_open(
        self, monkeypatch, temp_dir: Path
    ):
        """AC4: when wl is unavailable the check fails open."""
        file_path = self._write_marker_file(
            temp_dir, self._marker_block("SA-0LIVEXX", "security")
        )
        monkeypatch.setattr("shutil.which", lambda _name: None)
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **k: pytest.fail("wl must not be invoked"),
        )

        from refactor.workitem_creation import has_existing_smell_comment

        assert has_existing_smell_comment(str(file_path), "security") is False

    @staticmethod
    def _smell(file_path: Path) -> dict[str, Any]:
        return {
            "file": str(file_path),
            "line": 42,
            "severity": "medium",
            "message": "Hardcoded API key",
            "source": "linter",
            "smell_type": "security",
            "code": "S105",
        }

    @staticmethod
    def _stateful_wl(
        items: list[dict[str, Any]],
    ) -> tuple[Any, list[list[str]]]:
        """Fake wl runner whose list reflects items created during the test."""
        created: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            argv = list(cmd)
            sub = _wl_subcommand(argv)
            if sub == "list":
                return _cp(
                    stdout=json.dumps(
                        {"success": True, "workItems": list(items)}
                    )
                )
            if sub == "create":
                created.append(argv)
                title = argv[argv.index("--title") + 1]
                description = argv[argv.index("--description") + 1]
                items.append({
                    "id": "SA-0NEWXX",
                    "title": title,
                    "description": description,
                    "status": "open",
                })
                return _cp(
                    stdout=json.dumps(
                        {"success": True, "workItem": {"id": "SA-0NEWXX"}}
                    )
                )
            raise FileNotFoundError(" ".join(argv))

        return fake_run, created

    @pytest.mark.parametrize(
        "initial_items",
        [
            pytest.param(
                [{"id": "SA-0GONEX", "status": "completed"}],
                id="completed-item",
            ),
            pytest.param(
                [{"id": "SA-0GONEX", "status": "deleted"}],
                id="deleted-item",
            ),
            pytest.param([], id="missing-id"),
        ],
    )
    def test_terminal_or_unknown_marker_files_new_item(
        self, monkeypatch, temp_dir: Path, initial_items: list[dict[str, Any]]
    ):
        """AC2/AC5: a stale marker no longer blocks filing the smell."""
        file_path = self._write_marker_file(
            temp_dir, self._marker_block("SA-0GONEX", "security")
        )
        items = list(initial_items)
        fake_run, created = self._stateful_wl(items)
        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        from refactor.workitem_creation import create_smell_work_item

        result = create_smell_work_item(
            self._smell(file_path), repo_root=str(temp_dir)
        )

        assert result == "SA-0NEWXX"
        assert len(created) == 1

    def test_live_marker_suppresses_item_creation(
        self, monkeypatch, temp_dir: Path
    ):
        """AC1/AC5: a marker pointing at an open item blocks filing."""
        file_path = self._write_marker_file(
            temp_dir, self._marker_block("SA-0LIVEXX", "security")
        )
        items = [{"id": "SA-0LIVEXX", "status": "open"}]
        fake_run, created = self._stateful_wl(items)
        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        from refactor.workitem_creation import create_smell_work_item

        result = create_smell_work_item(
            self._smell(file_path), repo_root=str(temp_dir)
        )

        assert result is None
        assert not created

    def test_rerunning_scan_files_stale_marker_smell_once(
        self, monkeypatch, temp_dir: Path
    ):
        """AC6: a second scan finds the newly filed item and creates nothing."""
        file_path = self._write_marker_file(
            temp_dir, self._marker_block("SA-0GONEX", "security")
        )
        items = [{"id": "SA-0GONEX", "status": "completed"}]
        fake_run, created = self._stateful_wl(items)
        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        from refactor.workitem_creation import create_smell_work_item

        smell = self._smell(file_path)
        first = create_smell_work_item(smell, repo_root=str(temp_dir))
        second = create_smell_work_item(smell, repo_root=str(temp_dir))

        assert first == "SA-0NEWXX"
        assert second is None
        assert len(created) == 1


# ---------------------------------------------------------------------------
# Tests: Non-Existent File Handling (AC1, AC2)
# ---------------------------------------------------------------------------


class TestNonExistentFileHandling:
    """Work item creation is skipped when the referenced file does not exist.

    Related acceptance criteria (SA-0MQJLXMV7002X1VY):
    - AC1: Create work items only when the source file exists on disk
    - AC2: Log a warning and skip creation when file does not exist
    """

    def test_skip_creation_when_file_does_not_exist(
        self,
        sample_smell_critical,
    ):
        """create_smell_work_item returns None when the file does not exist."""
        from refactor.workitem_creation import create_smell_work_item

        smell = dict(sample_smell_critical)
        smell["file"] = "/nonexistent/path/file.py"

        result = create_smell_work_item(smell)
        assert result is None, (
            f"Expected None when file does not exist, got {result!r}"
        )

    def test_skip_creation_when_file_does_not_exist_batch(
        self,
        sample_smell_critical,
        sample_smell_medium,
    ):
        """Batch creation skips smells whose files do not exist."""
        from refactor.workitem_creation import create_smell_work_items

        smell1 = dict(sample_smell_critical)
        smell1["file"] = "/nonexistent/main.py"

        smell2 = dict(sample_smell_medium)
        smell2["file"] = "/nonexistent/utils.py"

        results = create_smell_work_items([smell1, smell2])
        assert results == [], (
            f"Expected empty list when all files are nonexistent, got {results!r}"
        )

    def test_warning_logged_when_file_does_not_exist(
        self,
        sample_smell_critical,
    ):
        """A warning is logged when skipping creation for a non-existent file."""
        from refactor.workitem_creation import create_smell_work_item

        smell = dict(sample_smell_critical)
        smell["file"] = "/nonexistent/path/file.py"

        # Capture log output at WARNING level
        logger = logging.getLogger("refactor.workitem_creation")
        try:
            from io import StringIO
        except ImportError:
            from io import StringIO
        log_capture = StringIO()
        handler = logging.StreamHandler(log_capture)
        handler.setLevel(logging.WARNING)
        logger.addHandler(handler)
        original_level = logger.level
        logger.setLevel(logging.WARNING)

        try:
            result = create_smell_work_item(smell)
            assert result is None
            log_output = log_capture.getvalue()
            assert "does not exist" in log_output.lower() or "nonexistent" in log_output.lower() or "skipping" in log_output.lower(), (
                f"Expected warning log about non-existent file, got: {log_output}"
            )
        finally:
            logger.removeHandler(handler)
            logger.setLevel(original_level)


# ---------------------------------------------------------------------------
# Tests: Worklog-Based Duplicate Prevention (AC3)
# ---------------------------------------------------------------------------


class TestWorklogDuplicatePrevention:
    """Duplicate detection via worklog database query as secondary safety net.

    Related acceptance criteria (SA-0MQJLXMV7002X1VY):
    - AC3: Query worklog database to check for existing work items with the
      same (file, line, code) combination
    """

    def test_skip_when_worklog_has_existing_item(
        self,
        monkeypatch,
        temp_dir,
        sample_smell_critical,
    ):
        """Work item creation is skipped when worklog has an existing Refactor item
        for the same finding identity."""
        from refactor.workitem_creation import (
            build_finding_key,
            create_smell_work_item,
        )

        # Create the actual file on disk so the file existence check passes
        file_path = temp_dir / "src" / "main.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("import os\n")

        smell = dict(sample_smell_critical)
        smell["file"] = str(file_path)

        # The existing item carries the exact identity marker, computed the
        # same way production does (repo-relative, no line number).
        identity = build_finding_key(smell, repo_root=str(temp_dir))
        mock_list_output = json.dumps({
            "success": True,
            "workItems": [
                {
                    "id": "SA-0MOCK9999X000EXIST",
                    "title": "Refactor: Security issue in src/main.py",
                    "description": (
                        f"Refactor-Finding-Key: {identity}\n"
                        "Refactor-Affected-Lines: 42\n"
                    ),
                    "tags": ["Refactor"],
                    "status": "open",
                    "priority": "high",
                }
            ],
        })

        # Build expected wl list command
        expected_list_cmd = FINDING_KEY_LIST_CMD

        responses = {}
        # Set up mock response for wl list
        cp_list = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=mock_list_output, stderr=""
        )
        responses[expected_list_cmd] = cp_list

        def _fake_run(cmd, *args, **kwargs):
            key = " ".join(_strip_worklog_dir(cmd))
            if key in responses:
                return responses[key]
            # Default: return empty for any other command
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout='{"success":true,"workItems":[]}', stderr=""
            )

        monkeypatch.setattr(subprocess, "run", _fake_run)
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        result = create_smell_work_item(smell, repo_root=str(temp_dir))
        assert result is None, (
            f"Expected None when worklog has existing item, got {result!r}"
        )

    def test_allows_creation_when_worklog_has_no_match(
        self,
        monkeypatch,
        temp_dir,
        sample_smell_critical,
        mock_wl_create_json,
    ):
        """Work item creation proceeds when worklog has no matching Refactor items."""
        # Create the actual file on disk
        file_path = temp_dir / "src" / "main.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("import os\n")

        smell = dict(sample_smell_critical)
        smell["file"] = str(file_path)

        # Mock wl list returning no matching items
        empty_list_output = json.dumps({
            "success": True,
            "workItems": [],
        })

        expected_list_cmd = FINDING_KEY_LIST_CMD

        # Build expected wl create command
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
            severity_to_priority,
        )
        title = build_smell_title(smell, repo_root=str(temp_dir))
        description = build_smell_description(smell, repo_root=str(temp_dir))
        priority = severity_to_priority(smell["severity"])
        expected_create_cmd = f"wl create --title {title} --description {description} --priority {priority} --issue-type task --tags Refactor --json"

        responses = {
            expected_list_cmd: subprocess.CompletedProcess(
                args=[], returncode=0, stdout=empty_list_output, stderr=""
            ),
            expected_create_cmd: subprocess.CompletedProcess(
                args=[], returncode=0, stdout=mock_wl_create_json, stderr=""
            ),
        }

        def _fake_run(cmd, *args, **kwargs):
            key = " ".join(_strip_worklog_dir(cmd))
            if key in responses:
                return responses[key]
            raise FileNotFoundError(f"Unexpected command: {key}")

        monkeypatch.setattr(subprocess, "run", _fake_run)
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        from refactor.workitem_creation import create_smell_work_item

        result = create_smell_work_item(smell, repo_root=str(temp_dir))
        assert result == "SA-0MOCK1234X000WORK"


# ---------------------------------------------------------------------------
# Tests: Module-Level Batch Creation
# ---------------------------------------------------------------------------


class TestBatchWorkItemCreation:
    """Batch creation of work items from multiple smells."""

    def test_create_smell_work_items_batch(
        self,
        monkeypatch,
        temp_dir,
        mock_wl_create_json,
    ):
        """Batch creation returns work item IDs for each smell."""
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
            create_smell_work_items,
            severity_to_priority,
        )

        # Create files on disk for two smells
        fp1 = temp_dir / "src" / "main.py"
        fp1.parent.mkdir(parents=True, exist_ok=True)
        fp1.write_text("import os\n")

        fp2 = temp_dir / "src" / "utils.py"
        fp2.parent.mkdir(parents=True, exist_ok=True)
        fp2.write_text("import sys\n")

        smell1 = {
            "file": str(fp1), "line": 42, "severity": "critical",
            "message": "Hardcoded API key detected", "source": "linter",
            "smell_type": "security", "code": "S105",
        }
        smell2 = {
            "file": str(fp2), "line": 30, "severity": "medium",
            "message": "`os` imported but unused", "source": "linter",
            "smell_type": "unused_import", "code": "F401",
        }

        mock_json2 = json.dumps({
            "success": True,
            "workItem": {
                "id": "SA-0MOCK5678X000WORK",
                "title": "Refactor: Unused import in src/utils.py",
                "status": "open",
                "priority": "medium",
            },
        })

        title1 = build_smell_title(smell1)
        desc1 = build_smell_description(smell1)
        pri1 = severity_to_priority(smell1["severity"])
        cmd1 = _build_wl_create_cmd(title1, desc1, pri1)

        title2 = build_smell_title(smell2)
        desc2 = build_smell_description(smell2)
        pri2 = severity_to_priority(smell2["severity"])
        cmd2 = _build_wl_create_cmd(title2, desc2, pri2)

        empty_list = '{"success":true,"workItems":[]}'

        # Each smell gets its own response; also mock wl list
        responses = {
            FINDING_KEY_LIST_CMD: _cp(stdout=empty_list),
            cmd1: _cp(stdout=mock_wl_create_json),
            cmd2: _cp(stdout=mock_json2),
        }
        monkeypatch.setattr(
            subprocess, "run", _make_fake_subprocess_run(responses)
        )

        smells = [smell1, smell2]
        results = create_smell_work_items(smells)
        assert len(results) == 2
        assert results[0] == "SA-0MOCK1234X000WORK"
        assert results[1] == "SA-0MOCK5678X000WORK"

    def test_batch_with_empty_list_returns_empty(self):
        """Batch creation with an empty list returns an empty list."""
        from refactor.workitem_creation import create_smell_work_items

        assert create_smell_work_items([]) == []

    def test_batch_skips_duplicates(
        self,
        monkeypatch,
        temp_dir: Path,
        sample_smell_critical,
    ):
        """Batch creation skips smells that already have REFACTOR comments."""
        file_path = temp_dir / "src" / "main.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(
            "# <!-- REFACTOR-SA-0MOCK9999\n"
            "# smell: security\n"
            "# description: Hardcoded API key\n"
            "# -->\n"
            'API_KEY = "sk-12345"\n'
        )

        # Create a second file that does exist (no REFACTOR comment)
        clean_file = temp_dir / "src" / "utils.py"
        clean_file.parent.mkdir(parents=True, exist_ok=True)
        clean_file.write_text("import sys\n")

        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
            create_smell_work_items,
            severity_to_priority,
        )

        smell_with_dup = dict(sample_smell_critical)
        smell_with_dup["file"] = str(file_path)

        smell_clean = {
            "file": str(clean_file), "line": 30, "severity": "medium",
            "message": "`os` imported but unused", "source": "linter",
            "smell_type": "unused_import", "code": "F401",
        }

        # Build expected wl create command for the clean smell
        title = build_smell_title(smell_clean)
        desc = build_smell_description(smell_clean)
        pri = severity_to_priority(smell_clean["severity"])
        expected_create_cmd = _build_wl_create_cmd(title, desc, pri)

        mock_json = json.dumps({
            "success": True,
            "workItem": {
                "id": "SA-0MOCK5678X000WORK",
                "title": "Refactor: Unused import in src/utils.py",
            },
        })

        live_list = json.dumps({
            "success": True,
            "workItems": [{"id": "SA-0MOCK9999", "status": "open"}],
        })
        responses = {
            FINDING_KEY_LIST_CMD: _cp(stdout=live_list),
            expected_create_cmd: _cp(stdout=mock_json),
        }
        monkeypatch.setattr(subprocess, "run", _make_fake_subprocess_run(responses))
        monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

        results = create_smell_work_items([smell_with_dup, smell_clean])
        # Only the non-duplicate smell should be attempted
        assert len(results) == 1
        assert results[0] == "SA-0MOCK5678X000WORK"


# ---------------------------------------------------------------------------
# Tests: Error Handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    """Error handling for work item creation."""

    def test_handles_missing_severity_key(self):
        """Missing severity key defaults to medium priority."""
        from refactor.workitem_creation import severity_to_priority

        assert severity_to_priority(None) == "medium"

    def test_handles_missing_file_key(self, monkeypatch):
        """Missing file key in smell still generates a work item."""
        from refactor.workitem_creation import build_smell_title

        smell: dict[str, Any] = {
            "line": 1,
            "severity": "high",
            "message": "Some issue",
            "source": "linter",
            "smell_type": "unknown",
            "code": "X001",
        }
        # Should not raise, produce a reasonable title
        title = build_smell_title(smell)
        assert isinstance(title, str)
        assert len(title) > 0

    def test_handles_missing_message_key(self):
        """Missing message key produces a generic description."""
        from refactor.workitem_creation import build_smell_description

        smell: dict[str, Any] = {
            "file": "src/test.py",
            "line": 10,
            "severity": "medium",
            "source": "linter",
            "smell_type": "unknown",
            "code": "",
        }
        desc = build_smell_description(smell)
        assert isinstance(desc, str)
        assert len(desc) > 0

    def test_handles_invalid_severity_values(self):
        """Invalid severity values are mapped to medium priority."""
        from refactor.workitem_creation import severity_to_priority

        for invalid in [None, "", "invalid", 1, [], {}]:
            result = severity_to_priority(invalid)
            assert result == "medium", f"Expected 'medium' for {invalid!r}, got {result!r}"


# ---------------------------------------------------------------------------
# Tests: Repository-relative path normalisation (AC1, AC2)
# ---------------------------------------------------------------------------


class TestRepoRelativePathNormalisation:
    """Work items record repository-relative paths, never absolute worktree paths.

    Related acceptance criteria:
    - AC1: Refactor work items record a repo-relative path, never absolute,
           never a ``.worklog/worktrees/**`` prefix.
    - AC2: A finding whose target resolves under ``.worklog/worktrees/**`` is
           skipped, never filed as a standalone item.
    - AC3: The same file scanned from two different worktrees produces one item.
    """

    def test_repo_relative_path_already_relative(self):
        """Already-relative paths pass through unchanged."""
        from refactor.workitem_creation import _repo_relative_path

        result = _repo_relative_path("skill/refactor/workitem_creation.py")
        assert result == "skill/refactor/workitem_creation.py"

    def test_repo_relative_path_normalises_absolute(self, monkeypatch):
        """Absolute paths are converted to repo-relative via git rev-parse."""
        from refactor.workitem_creation import _repo_relative_path

        absolute = "/home/user/project/skill/refactor/workitem_creation.py"

        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, *args, **kwargs: (subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="/home/user/project", stderr="",
            ) if "rev-parse" in " ".join(cmd) else _cp()),
        )

        result = _repo_relative_path(absolute)
        assert result == "skill/refactor/workitem_creation.py"

    def test_repo_relative_path_handles_trailing_slash(self):
        """Trailing slashes are normalised away."""
        from refactor.workitem_creation import _repo_relative_path

        result = _repo_relative_path("/some/path/skill/refactor/", repo_root="/some/path")
        assert result == "skill/refactor"

    def test_build_smell_title_uses_repo_relative_path(self):
        """Title uses repo-relative path, never absolute."""
        from refactor.workitem_creation import build_smell_title

        smell: dict[str, Any] = {
            "file": "skill/implement/scripts/implement.py",
            "smell_type": "security",
            "message": "Test",
        }
        title = build_smell_title(smell)
        assert "skill/implement/scripts/implement.py" in title
        assert "/" in title or "skill/" in title
        # Ensure no absolute path leakage
        assert not title.startswith("Refactor:") or not title[9:].startswith("/")

    def test_build_smell_description_uses_repo_relative_path(self):
        """Description uses repo-relative path, never absolute."""
        from refactor.workitem_creation import build_smell_description

        smell: dict[str, Any] = {
            "file": "skill/implement/scripts/implement.py",
            "line": 42,
            "severity": "high",
            "smell_type": "complex_function",
            "source": "linter",
            "message": "Test description",
        }
        desc = build_smell_description(smell)
        assert "skill/implement/scripts/implement.py" in desc
        assert "`skill/implement/scripts/implement.py`" in desc

    def test_no_worktree_path_in_title_or_description(self, monkeypatch):
        """Neither title nor description contains .worklog/worktrees."""
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
        )

        repo_root = "/home/user/project"
        smell: dict[str, Any] = {
            "file": f"{repo_root}/skill/implement/scripts/implement.py",
            "line": 42,
            "severity": "high",
            "smell_type": "complex_function",
            "source": "linter",
            "message": "Test",
        }

        # Resolve the default repo root from git.
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, *args, **kwargs: subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=repo_root, stderr="",
            )
            if "rev-parse" in " ".join(cmd)
            else _cp(),
        )

        title = build_smell_title(smell)
        desc = build_smell_description(smell)

        assert ".worklog/worktrees" not in title
        assert ".worklog/worktrees" not in desc
        assert repo_root not in title
        assert repo_root not in desc

    def test_no_worktree_path_when_scanned_from_worktree_root(self):
        """A scan rooted in an implement worktree yields a repo-relative identity."""
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
        )

        worktree_root = (
            "/home/user/project/.worklog/worktrees/wl-ABC123-xyz"
        )
        smell: dict[str, Any] = {
            "file": f"{worktree_root}/skill/implement/scripts/implement.py",
            "line": 42,
            "severity": "high",
            "smell_type": "complex_function",
            "source": "linter",
            "message": "Test",
        }

        title = build_smell_title(smell, repo_root=worktree_root)
        desc = build_smell_description(smell, repo_root=worktree_root)

        assert ".worklog/worktrees" not in title
        assert ".worklog/worktrees" not in desc
        assert "skill/implement/scripts/implement.py" in title
        assert "skill/implement/scripts/implement.py" in desc

    def test_same_file_different_worktrees_produce_same_title(self):
        """Same repo-relative file scanned from two worktrees produces identical title."""
        from refactor.workitem_creation import (
            build_smell_description,
            build_smell_title,
        )

        smell: dict[str, Any] = {
            "line": 42,
            "severity": "high",
            "smell_type": "complex_function",
            "source": "linter",
            "message": "Test",
        }

        wt1_root = "/home/user/project/.worklog/worktrees/wl-ABC123-xyz"
        wt2_root = "/home/user/project/.worklog/worktrees/wl-DEF456-abc"

        smell1 = dict(smell)
        smell1["file"] = f"{wt1_root}/skill/implement/scripts/implement.py"

        smell2 = dict(smell)
        smell2["file"] = f"{wt2_root}/skill/implement/scripts/implement.py"

        title1 = build_smell_title(smell1, repo_root=wt1_root)
        title2 = build_smell_title(smell2, repo_root=wt2_root)
        desc1 = build_smell_description(smell1, repo_root=wt1_root)
        desc2 = build_smell_description(smell2, repo_root=wt2_root)

        assert title1 == title2, (
            f"Titles differ for same repo-relative file: {title1!r} vs {title2!r}"
        )
        assert desc1 == desc2, "Descriptions differ for the same repo-relative file"
        assert title1 == "Refactor: Complex Function in skill/implement/scripts/implement.py"

    def test_same_file_two_worktrees_produces_one_item(self, monkeypatch, temp_dir):
        """Scanning the same file from two worktrees creates only one item (AC3)."""
        import refactor.workitem_creation as wic

        wt1_root = str(temp_dir / ".worklog" / "worktrees" / "wl-AAA-1")
        wt2_root = str(temp_dir / ".worklog" / "worktrees" / "wl-BBB-2")
        rel_file = "skill/implement/scripts/implement.py"
        for root in (wt1_root, wt2_root):
            f = Path(root) / rel_file
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("# dummy\n")

        base_smell: dict[str, Any] = {
            "line": 42,
            "severity": "high",
            "smell_type": "complex_function",
            "source": "linter",
            "message": "Test",
            "code": "S112",
        }
        smell1 = dict(base_smell, file=f"{wt1_root}/{rel_file}")
        smell2 = dict(base_smell, file=f"{wt2_root}/{rel_file}")

        created: list[dict[str, Any]] = []

        def fake_run(cmd, *args, **kwargs):
            key = " ".join(_strip_worklog_dir(cmd))
            if key.startswith("wl list"):
                return _cp(stdout=json.dumps({"success": True, "workItems": created}))
            if key.startswith("wl create"):
                created.append({
                    "id": "SA-0MOCK0001X000ONE",
                    "title": wic.build_smell_title(smell1, repo_root=wt1_root),
                    "description": wic.build_smell_description(smell1, repo_root=wt1_root),
                })
                return _cp(
                    stdout=json.dumps(
                        {"success": True, "workItem": {"id": "SA-0MOCK0001X000ONE"}}
                    )
                )
            raise FileNotFoundError(key)

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(wic.shutil, "which", lambda _name: "/usr/bin/wl")

        id1 = wic.create_smell_work_item(smell1, repo_root=wt1_root)
        id2 = wic.create_smell_work_item(smell2, repo_root=wt2_root)

        assert id1 == "SA-0MOCK0001X000ONE"
        assert id2 is None, "Second worktree scan must be deduplicated, not re-filed"
        assert len(created) == 1


class TestWorktreePathExclusion:
    """Findings under .worklog/worktrees/ are skipped, never filed."""

    def test_skip_finding_under_worktree_root(self, monkeypatch, temp_dir):
        """A smell whose file resolves to .worklog/worktrees/ is skipped."""
        from refactor.workitem_creation import create_smell_work_item

        # Create a file inside a simulated worktree path
        wt_path = temp_dir / ".worklog" / "worktrees" / "wl-ABC123-xyz"
        smell_file = wt_path / "skill" / "implement" / "scripts" / "implement.py"
        smell_file.parent.mkdir(parents=True, exist_ok=True)
        smell_file.write_text("# dummy")

        smell: dict[str, Any] = {
            "file": str(smell_file),
            "line": 42,
            "severity": "high",
            "smell_type": "complex_function",
            "source": "linter",
            "message": "Test",
        }

        # Mock git rev-parse to return the temp_dir as repo root
        monkeypatch.setattr(
            subprocess, "run",
            lambda cmd, *args, **kwargs: (
                subprocess.CompletedProcess(
                    args=cmd, returncode=0,
                    stdout=str(temp_dir),
                    stderr="",
                )
                if "rev-parse" in " ".join(cmd)
                else _cp()
            ),
        )

        result = create_smell_work_item(smell)
        assert result is None, (
            f"Expected None for worktree-resolved path, got {result!r}"
        )

    def test_skip_finding_under_nested_worktrees_dir(self, monkeypatch, temp_dir):
        """A finding whose repo-relative path is under .worklog/worktrees/ is skipped."""
        from refactor.workitem_creation import create_smell_work_item

        # A file that resolves (relative to the scan root) under .worklog/worktrees.
        smell_file = temp_dir / ".worklog" / "worktrees" / "wl-ABC123-xyz" / "src" / "main.py"
        smell_file.parent.mkdir(parents=True, exist_ok=True)
        smell_file.write_text("# dummy")

        smell: dict[str, Any] = {
            "file": str(smell_file),
            "line": 42,
            "severity": "high",
            "smell_type": "complex_function",
            "source": "linter",
            "message": "Test",
        }

        # Mock git rev-parse to return temp_dir as the repo root.
        monkeypatch.setattr(
            subprocess, "run",
            lambda cmd, *args, **kwargs: (
                subprocess.CompletedProcess(
                    args=cmd, returncode=0,
                    stdout=str(temp_dir),
                    stderr="",
                )
                if "rev-parse" in " ".join(cmd)
                else _cp()
            ),
        )

        result = create_smell_work_item(smell)
        assert result is None, (
            f"Expected None for worktree-resolved path, got {result!r}"
        )


class TestDocHygiene:
    """Doc hygiene tests for SKILL.md."""

    SKILL_MD = Path(__file__).resolve().parent.parent.parent / "skill" / "refactor" / "SKILL.md"

    def test_skill_md_has_status_management_instructions(self):
        """SKILL.md must reference StatusLifecycle for status management (not manual wl commands)."""
        content = self.SKILL_MD.read_text()
        assert "StatusLifecycle" in content, "SKILL.md must reference StatusLifecycle for status management"
        assert "in_progress" in content, "SKILL.md must reference setting status to in_progress"
        assert "open --json" not in content, "SKILL.md must NOT contain ad-hoc wl update --status commands"
        assert "wl update <id> --status" not in content, "SKILL.md must NOT contain ad-hoc wl update --status commands"


# ---------------------------------------------------------------------------
# Tests: Identity dedupe — cross-family twin suppression (AC5)
# ---------------------------------------------------------------------------


def _twin_capable_workitem_creation():
    """Import the module; skip unless cross-family twin support has landed.

    The refactor producer learns to consult the audit false-positive-chore
    family in SA-0MWE1EAR30045VHO (F3), which introduces the
    ``AUDIT_FP_TITLE_MARKER`` constant. Guarding on that constant keeps this
    test dormant until its sibling item implements the contract.
    """
    from refactor import workitem_creation as wic

    if not hasattr(wic, "AUDIT_FP_TITLE_MARKER"):
        pytest.skip(
            "cross-family twin suppression not yet implemented "
            "(SA-0MWE1EAR30045VHO)"
        )
    return wic


class TestIdentityDedupeScenarios:
    """End-to-end identity dedupe scenarios that exercise the wl seam.

    Related acceptance criteria (SA-0MWE1DXPW00846UV):
    - AC5: the refactor producer suppresses creation when an audit-created
      open item of the form ``ruff <RULE> in <path> — candidate false
      positive`` already exists (twin suppression).
    """

    @staticmethod
    def _fake_run(tmp_path, list_items, created, commands):
        """Fake git + wl runner returning *list_items* for every ``wl list``."""

        def fake_run(cmd, *args, **kwargs):
            argv = (
                list(cmd)
                if isinstance(cmd, (list, tuple))
                else str(cmd).split()
            )
            commands.append(argv)
            prog = argv[0] if argv else ""
            if prog == "git" and "rev-parse" in argv:
                return _cp(stdout=str(tmp_path))
            if prog == "wl":
                sub = _wl_subcommand(argv)
                if sub == "list":
                    return _cp(
                        stdout=json.dumps(
                            {"success": True, "workItems": list_items}
                        )
                    )
                if sub == "create":
                    created.append(argv)
                    return _cp(
                        stdout=json.dumps(
                            {
                                "success": True,
                                "workItem": {"id": "SA-0NEWXX"},
                            }
                        )
                    )
                return _cp(stdout='{"success":true}')
            return _cp(stdout='{"success":true,"workItems":[]}')

        return fake_run

    @staticmethod
    def _audit_twin(status: str) -> dict[str, Any]:
        return {
            "id": "SA-0AUDITX",
            "title": (
                "ruff S112 in skill/x.py:99 — candidate false positive "
                "— producer decision required"
            ),
            "description": "CFP-Chore-Key: ruff:S112:skill/x.py:99\n",
            "status": status,
            "issueType": "chore",
            "tags": [],
        }

    @staticmethod
    def _smell(file_path: Path) -> dict[str, Any]:
        return {
            "file": str(file_path),
            "line": 42,
            "severity": "medium",
            "message": "S112 finding",
            "source": "linter",
            "smell_type": "lint",
            "code": "S112",
        }

    def test_audit_twin_suppresses_refactor_creation(
        self, monkeypatch, tmp_path: Path
    ):
        """An open audit twin suppresses creation and is never auto-closed."""
        wic = _twin_capable_workitem_creation()
        file_path = tmp_path / "skill" / "x.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("a = 1\n")

        created: list[list[str]] = []
        commands: list[list[str]] = []
        monkeypatch.setattr(
            subprocess,
            "run",
            self._fake_run(
                tmp_path, [self._audit_twin("open")], created, commands
            ),
        )
        monkeypatch.setattr(wic.shutil, "which", lambda _name: "/usr/bin/wl")

        result = wic.create_smell_work_item(self._smell(file_path))

        assert result is None, f"an audit twin must suppress creation, got {result!r}"
        assert not created, f"no item may be created for a twin: {created}"
        # The audit chore carries needsProducerReview by design: the refactor
        # producer must never close it.
        assert not any(
            cmd[:2] in (["wl", "close"], ["wl", "update"])
            and "SA-0AUDITX" in cmd
            for cmd in commands
        ), f"audit chore was mutated: {commands}"

    def test_terminal_audit_twin_does_not_suppress(
        self, monkeypatch, tmp_path: Path
    ):
        """A completed audit chore no longer tracks the finding."""
        wic = _twin_capable_workitem_creation()
        file_path = tmp_path / "skill" / "x.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("a = 1\n")

        created: list[list[str]] = []
        commands: list[list[str]] = []
        monkeypatch.setattr(
            subprocess,
            "run",
            self._fake_run(
                tmp_path, [self._audit_twin("completed")], created, commands
            ),
        )
        monkeypatch.setattr(wic.shutil, "which", lambda _name: "/usr/bin/wl")

        result = wic.create_smell_work_item(self._smell(file_path))

        assert result == "SA-0NEWXX", (
            f"a terminal audit chore must not suppress, got {result!r}"
        )
        assert len(created) == 1


# ---------------------------------------------------------------------------
# Tests: re-verification metadata (SA-0MW7Z1JCE009G6J3 AC1)
# ---------------------------------------------------------------------------


class TestReverificationMetadata:
    """Every linter-derived item records an exact verification command."""

    def test_build_verification_command_for_ruff_smell(self, tmp_path: Path):
        """A ruff-derived smell yields the exact reproduce command."""
        from refactor.workitem_creation import build_verification_command

        file_path = tmp_path / "skill" / "x.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("a = 1\n")
        smell = {
            "file": str(file_path),
            "line": 1,
            "severity": "medium",
            "message": "m",
            "source": "linter",
            "smell_type": "lint",
            "code": "S112",
        }

        command = build_verification_command(smell, repo_root=str(tmp_path))

        assert command == (
            "ruff check --isolated --select S112 skill/x.py"
        )

    def test_llm_smell_has_no_verification_command(self, tmp_path: Path):
        """An LLM (non-linter) smell cannot be re-run, so it records none."""
        from refactor.workitem_creation import build_verification_command

        file_path = tmp_path / "x.py"
        file_path.write_text("a = 1\n")
        smell = {
            "file": str(file_path),
            "line": 1,
            "severity": "medium",
            "message": "m",
            "source": "llm",
            "smell_type": "complex_function",
            "code": "CC001",
        }

        assert build_verification_command(smell, repo_root=str(tmp_path)) == ""

    def test_non_ruff_code_has_no_verification_command(self, tmp_path: Path):
        """An eslint-style rule cannot be expressed as a ruff command."""
        from refactor.workitem_creation import build_verification_command

        file_path = tmp_path / "x.js"
        file_path.write_text("const a = 1\n")
        smell = {
            "file": str(file_path),
            "line": 1,
            "severity": "medium",
            "message": "m",
            "source": "linter",
            "smell_type": "lint",
            "code": "no-unused-vars",
        }

        assert build_verification_command(smell, repo_root=str(tmp_path)) == ""

    def test_description_records_verification_marker(self, tmp_path: Path):
        """The description carries the marker the sweep later re-reads."""
        from refactor.workitem_creation import (
            VERIFICATION_CMD_MARKER,
            build_smell_description,
        )

        file_path = tmp_path / "skill" / "x.py"
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text("a = 1\n")
        smell = {
            "file": str(file_path),
            "line": 3,
            "severity": "medium",
            "message": "m",
            "source": "linter",
            "smell_type": "lint",
            "code": "SIM117",
        }

        desc = build_smell_description(smell, repo_root=str(tmp_path))

        assert VERIFICATION_CMD_MARKER in desc
        assert "ruff check --isolated --select SIM117 skill/x.py" in desc
