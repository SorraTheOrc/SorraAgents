"""Line-free identity for audit candidate-false-positive chores.

SA-0MYASQT7Z002FVIR — audit chore filing is routed through the shared
identity-aware helper and the line number is dropped from the chore identity:
``CFP-Chore-Key: <linter>:<rule>:<file>:<line>`` becomes the line-free
``<linter>:<rule>:<repo-relative-path>``. Per-line evidence is preserved by
recording occurrences (file, line, run metadata) on the existing item instead
of minting a fresh chore on line drift.

Acceptance criteria pinned here:

* **AC1** — the shared helper resolves an existing chore; the local duplicate
  search is gone (the chore marker carries the line-free identity).
* **AC2** — a second detection of the same ``linter:rule`` in the same file at
  a different line appends an occurrence comment to the existing item rather
  than creating a chore.
* **AC3** — ``reverify.py``'s marker lookup resolves both legacy line-bearing
  and the new line-free keys (through the shared CFP key parser).
"""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
from audit.scripts import audit_runner
from refactor.scripts import reverify
from shared import finding_identity


@pytest.fixture(autouse=True)
def _free_audit_slot():
    with mock.patch.object(
        audit_runner, "_acquire_audit_slot", return_value=contextlib.nullcontext()
    ):
        yield


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _finding(
    severity: str = "medium",
    code: str = "F841",
    file: str = "src/bad.py",
    line: int = 7,
    linter: str = "ruff",
) -> dict:
    return {
        "severity": severity,
        "file": file,
        "line": line,
        "message": f"{code} message",
        "linter": linter,
        "code": code,
    }


def _entry(
    finding: dict,
    classification: str = "confident-false-positive",
    justification: str = "rule misfires",
) -> dict:
    return {
        "index": 0,
        "finding": finding,
        "classification": classification,
        "justification": justification,
        "remediable": False,
        "screen_failed": False,
    }


def _chore(
    chore_id: str,
    key: str,
    *,
    status: str = "open",
    issue_type: str = "chore",
) -> dict:
    """An existing tracking chore as ``wl list --json`` reports it."""
    return {
        "id": chore_id,
        "title": f"ruff chore for {key}",
        "description": f"Tracking.\n\n{audit_runner.CFP_CHORE_KEY_PREFIX} {key}",
        "status": status,
        "issueType": issue_type,
    }


def _runner(
    *,
    existing: list[dict] | None = None,
    create_ids: list[str] | None = None,
) -> tuple[mock.MagicMock, list[list[str]]]:
    """Mock ``wl`` runner recording every command; ``create`` mints fresh ids."""
    commands: list[list[str]] = []
    created = list(create_ids or ["CHORE-NEW"])
    runner = mock.MagicMock()

    def _side(cmd, **kwargs):
        commands.append(list(cmd))
        joined = " ".join(cmd)
        if " list " in f" {joined} ":
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"success": True, "workItems": list(existing or [])}
                ),
                stderr="",
            )
        if " create " in f" {joined} ":
            chore_id = created.pop(0) if len(created) > 1 else created[0]
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True, "workItem": {"id": chore_id}}),
                stderr="",
            )
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"success": True}), stderr=""
        )

    runner.side_effect = _side
    return runner, commands


def _run_loop(
    tmp_path: Path,
    findings: list[dict],
    *,
    existing: list[dict] | None = None,
) -> tuple[dict, list[list[str]]]:
    entries = [_entry(f) for f in findings]
    runner, commands = _runner(existing=existing)
    with (
        mock.patch.object(
            audit_runner, "_git_changed_files", return_value=["src/bad.py"]
        ),
        mock.patch.object(audit_runner, "_screen_ruff_findings", return_value=[]),
    ):
        results = audit_runner._run_remediation_loop(
            "TEST-1",
            list(findings),
            entries,
            runner,
            "pi",
            "m",
            None,
            None,
            mock.Mock(),
            tmp_path,
            "TEST-WORKLOG",
            {"id": "TEST-1"},
            "fp-before",
        )
    return results, commands


def _create_commands(commands: list[list[str]]) -> list[list[str]]:
    return [c for c in commands if " create " in f" {' '.join(c)} "]


def _comment_add_commands(commands: list[list[str]]) -> list[list[str]]:
    return [
        c for c in commands
        if "comment" in c and "add" in c
    ]


def _description_of(create_cmd: list[str]) -> str:
    return create_cmd[create_cmd.index("--description") + 1]


def _comment_of(comment_cmd: list[str]) -> str:
    return comment_cmd[comment_cmd.index("--comment") + 1]


# ---------------------------------------------------------------------------
# AC1: line-free identity
# ---------------------------------------------------------------------------


class TestLineFreeIdentity:
    def test_finding_key_is_line_free_and_repo_relative(self):
        """AC1: the identity is <linter>:<rule>:<path> — never the line."""
        finding = _finding(file="./src/bad.py", line=7)
        key = audit_runner._fp_finding_key(finding)
        assert key == "ruff:F841:src/bad.py"
        assert audit_runner._fp_finding_key(_finding(line=99)) == key

    def test_created_chore_marker_is_line_free_evidence_keeps_the_line(
        self, tmp_path: Path
    ):
        """AC1: the marker drops the line; the description keeps per-line evidence."""
        _results, commands = _run_loop(tmp_path, [_finding(line=7)])
        description = _description_of(_create_commands(commands)[0])
        assert f"{audit_runner.CFP_CHORE_KEY_PREFIX} ruff:F841:src/bad.py" in description
        assert "CFP-Chore-Key: ruff:F841:src/bad.py:7" not in description
        # The per-line evidence is still recorded on the item.
        assert "src/bad.py:7" in description


# ---------------------------------------------------------------------------
# AC2: line drift reuses the item and records an occurrence
# ---------------------------------------------------------------------------


class TestLineDriftReusesItem:
    def test_second_detection_at_a_different_line_reuses_and_records_occurrence(
        self, tmp_path: Path
    ):
        """AC2: same linter:rule:file at a new line → occurrence comment, no chore."""
        key = audit_runner._fp_finding_key(_finding(line=7))
        results, commands = _run_loop(
            tmp_path,
            [_finding(line=99)],
            existing=[_chore("CHORE-9", key)],
        )
        assert _create_commands(commands) == []
        assert results["chores_created"] == 0
        assert results["chores_reused"] == [{"id": "CHORE-9", "key": key}]

        comments = _comment_add_commands(commands)
        assert len(comments) == 1
        assert "CHORE-9" in comments[0]
        comment = _comment_of(comments[0])
        assert key in comment
        assert "file: src/bad.py" in comment
        assert "line: 99" in comment
        assert "run: TEST-1" in comment

    def test_second_detection_in_the_same_run_records_occurrence(
        self, tmp_path: Path
    ):
        """AC2: an in-run repeat appends an occurrence to the created chore."""
        results, commands = _run_loop(
            tmp_path, [_finding(line=7), _finding(line=99)], existing=[]
        )
        assert len(_create_commands(commands)) == 1
        assert results["chores_created"] == 1
        assert results["chores_reused"][0]["id"] == "CHORE-NEW"
        comments = _comment_add_commands(commands)
        assert len(comments) == 1
        assert "CHORE-NEW" in comments[0]
        assert "line: 99" in _comment_of(comments[0])

    def test_occurrence_comment_failure_does_not_lose_the_reuse(
        self, tmp_path: Path
    ):
        """AC2 fail-safe: a comment failure never turns into a duplicate chore."""
        key = audit_runner._fp_finding_key(_finding(line=7))
        runner, commands = _runner(existing=[_chore("CHORE-9", key)])
        base_side = runner.side_effect

        def _failing_comment(cmd, **kwargs):
            commands.append(list(cmd))
            if "comment" in cmd:
                return SimpleNamespace(
                    returncode=1, stdout="", stderr="comment refused"
                )
            return base_side(cmd, **kwargs)

        runner.side_effect = _failing_comment
        entries = [_entry(_finding(line=99))]
        with (
            mock.patch.object(
                audit_runner, "_git_changed_files", return_value=["src/bad.py"]
            ),
            mock.patch.object(
                audit_runner, "_screen_ruff_findings", return_value=[]
            ),
        ):
            results = audit_runner._run_remediation_loop(
                "TEST-1",
                [_finding(line=99)],
                entries,
                runner,
                "pi",
                "m",
                None,
                None,
                mock.Mock(),
                tmp_path,
                "TEST-WORKLOG",
                {"id": "TEST-1"},
                "fp-before",
            )
        assert _create_commands(commands) == []
        assert results["chores_reused"][0]["id"] == "CHORE-9"


# ---------------------------------------------------------------------------
# AC3: legacy line-bearing key compatibility
# ---------------------------------------------------------------------------


class TestLegacyKeyCompatibility:
    def test_legacy_line_bearing_key_chore_is_reused(self, tmp_path: Path):
        """AC3: an already-filed chore carrying a legacy line-bearing key is reused."""
        results, commands = _run_loop(
            tmp_path,
            [_finding(line=99)],
            existing=[_chore("CHORE-9", "ruff:F841:src/bad.py:7")],
        )
        assert _create_commands(commands) == []
        assert results["chores_created"] == 0
        assert results["chores_reused"][0]["id"] == "CHORE-9"
        comments = _comment_add_commands(commands)
        assert len(comments) == 1
        assert "line: 99" in _comment_of(comments[0])

    def test_legacy_absolute_path_key_is_reused(
        self, tmp_path: Path, monkeypatch
    ):
        """AC3: an absolute path recorded in a legacy key is relativised."""
        monkeypatch.setattr(
            audit_runner,
            "_repo_relative_path",
            lambda path, *args, **kwargs: str(path).removeprefix("/repo/"),
        )
        results, commands = _run_loop(
            tmp_path,
            [_finding(line=99)],
            existing=[_chore("CHORE-9", "ruff:F841:/repo/src/bad.py:7")],
        )
        assert _create_commands(commands) == []
        assert results["chores_reused"][0]["id"] == "CHORE-9"

    def test_shared_cfp_key_parser_handles_both_key_shapes(self):
        """AC3: one shared parser resolves legacy line-bearing and new line-free keys."""
        legacy = finding_identity.parse_cfp_chore_key("ruff:F841:src/bad.py:7")
        line_free = finding_identity.parse_cfp_chore_key("ruff:F841:src/bad.py")
        assert legacy == {
            "linter": "ruff",
            "rule": "F841",
            "path": "src/bad.py",
            "line": 7,
        }
        assert line_free == {
            "linter": "ruff",
            "rule": "F841",
            "path": "src/bad.py",
            "line": 0,
        }

    def test_reverify_resolves_legacy_and_line_free_cfp_keys(
        self, tmp_path: Path
    ):
        """AC3: reverify attributes both marker shapes to the same identity."""
        title = (
            "ruff F841 in src/bad.py:7 — candidate false positive — "
            "producer decision required"
        )
        legacy = {
            "id": "SA-0MAUD1",
            "title": title,
            "description": "CFP-Chore-Key: ruff:F841:src/bad.py:7",
            "status": "open",
            "issueType": "chore",
            "tags": [],
        }
        line_free = dict(
            legacy,
            id="SA-0MAUD2",
            description="CFP-Chore-Key: ruff:F841:src/bad.py",
        )

        ev_legacy = reverify.attribute_item(legacy, repo_root=str(tmp_path))
        ev_new = reverify.attribute_item(line_free, repo_root=str(tmp_path))

        assert ev_legacy is not None and ev_new is not None
        for evidence in (ev_legacy, ev_new):
            assert evidence.linter == "ruff"
            assert evidence.code == "F841"
            assert evidence.path == "src/bad.py"
        assert ev_legacy.line == 7
        assert ev_new.line == 0
