"""Ownership wiring for the code-driven work-item creation sites.

Pins that triage, agent-log-review, refactor and audit resolve the owning
repository's worklog store through
``shared.work_item_ownership.resolve_creation_target`` and pass it as
``--worklog-dir`` (child creation under ``--parent`` inherits the parent
item's repository; unresolved ownership falls back to the current repository).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
_SKILLS_ROOT = REPO_ROOT / "skill"
_ALR_SCRIPTS = _SKILLS_ROOT / "agent-log-review" / "scripts"
for _path in (str(_SKILLS_ROOT), str(_ALR_SCRIPTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import agent_log_review as alr  # noqa: E402
import triage.scripts.check_or_create as cc  # noqa: E402
from shared import git_sandbox as gs  # noqa: E402
from shared import status_lifecycle  # noqa: E402


def _make_store_repo(repo: Path, prefix: str) -> Path:
    """Create a throwaway project directory with an initialised worklog store."""
    worklog = repo / ".worklog"
    worklog.mkdir(parents=True)
    (worklog / "config.yaml").write_text(
        f"projectName: {prefix} Project\nprefix: {prefix}\n", encoding="utf-8"
    )
    (worklog / "initialized").write_text("", encoding="utf-8")
    return repo


def _worklog_flag_target(cmd: list[str]) -> Path:
    """Return the path passed to ``--worklog-dir`` in *cmd*."""
    assert "--worklog-dir" in cmd, cmd
    return Path(cmd[cmd.index("--worklog-dir") + 1])


def _sibling_layout(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """Set up current + sibling stores and point the shared scan at them."""
    scan_root = tmp_path / "projects"
    current = _make_store_repo(scan_root / "current-project", "CUR")
    sibling = _make_store_repo(scan_root / "sibling-project", "SIB")
    monkeypatch.setattr(status_lifecycle, "SIBLING_SCAN_ROOT", scan_root)
    monkeypatch.chdir(current)
    return current, sibling


def test_triage_create_inherits_parent_sibling_store(
    tmp_path: Path, monkeypatch
) -> None:
    """A child triage item is created in the parent item's sibling store."""
    _, sibling = _sibling_layout(tmp_path, monkeypatch)
    calls: list[list[str]] = []

    def fake_run_wl(args: list[str]) -> str:
        calls.append(list(args))
        if args[0] == "list":
            return json.dumps([])
        if args[0] == "create":
            return json.dumps({"id": "SIB-CHILD"})
        return "{}"

    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    result = cc.check_or_create(
        {
            "test_name": "test_owned",
            "stdout_excerpt": "boom",
            "parent_work_item_id": "SIB-0MABCDEFG00123456",
        }
    )

    assert result["created"] is True
    create_calls = [c for c in calls if c[0] == "create"]
    assert len(create_calls) == 1
    for args in calls:
        assert _worklog_flag_target(args).resolve() == (
            sibling / ".worklog"
        ).resolve()


def test_triage_unknown_parent_prefix_falls_back_to_current_store(
    tmp_path: Path, monkeypatch
) -> None:
    """An unmatched parent prefix falls back to the current repo's store."""
    scan_root = tmp_path / "projects"
    current = _make_store_repo(scan_root / "current-project", "CUR")
    monkeypatch.setattr(status_lifecycle, "SIBLING_SCAN_ROOT", scan_root)
    monkeypatch.chdir(current)
    calls: list[list[str]] = []

    def fake_run_wl(args: list[str]) -> str:
        calls.append(list(args))
        if args[0] == "list":
            return json.dumps([])
        if args[0] == "create":
            return json.dumps({"id": "CUR-CHILD"})
        return "{}"

    monkeypatch.setattr(cc, "run_wl", fake_run_wl)

    result = cc.check_or_create(
        {
            "test_name": "test_unknown_parent",
            "stdout_excerpt": "boom",
            "parent_work_item_id": "ZZZ-0MABCDEFG00123456",
        }
    )

    assert result["created"] is True
    assert calls
    for args in calls:
        assert _worklog_flag_target(args).resolve() == (
            current / ".worklog"
        ).resolve()


class _StubRunner:
    """Minimal ``wl`` runner recording commands and returning success."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> SimpleNamespace:
        self.commands.append(list(cmd))
        if "show" in cmd:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"success": True, "children": []}),
                stderr="",
            )
        if "create" in cmd:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"success": True, "workItem": {"id": "SIB-REC"}}
                ),
                stderr="",
            )
        return SimpleNamespace(
            returncode=0, stdout='{"success": true}', stderr=""
        )


def test_agent_log_review_recommendations_target_parent_store(
    tmp_path: Path, monkeypatch
) -> None:
    """Recommendation children are filed in the parent item's sibling store."""
    _, sibling = _sibling_layout(tmp_path, monkeypatch)
    stub = _StubRunner()
    rec = {
        "title": "Ownership wiring",
        "issue_type": "chore",
        "priority": "low",
        "confidence": 1.0,
        "rationale": "fixture",
    }

    result = alr.file_recommendations(
        [rec], "SIB-0MABCDEFG00123456", wl_runner=stub
    )

    assert result["created"]
    assert stub.commands
    for cmd in stub.commands:
        assert cmd[0] == "wl"
        assert cmd[1] == "--worklog-dir"
        assert Path(cmd[2]).resolve() == (sibling / ".worklog").resolve()


def test_refactor_create_smell_targets_owning_store(
    tmp_path: Path, monkeypatch
) -> None:
    """Refactor creation resolves the store from the smell's owning repo."""
    import refactor.workitem_creation as wic

    repo = tmp_path / "owning"
    worklog = repo / ".worklog"
    worklog.mkdir(parents=True)
    (worklog / "initialized").write_text("", encoding="utf-8")
    source = repo / "src" / "module.py"
    source.parent.mkdir(parents=True)
    source.write_text("import os\n", encoding="utf-8")

    created: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        argv = list(cmd)
        if argv and argv[0] == "wl" and "list" in argv:
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"success": True, "workItems": []}), ""
            )
        if argv and argv[0] == "wl" and "create" in argv:
            created.append(argv)
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps(
                    {"success": True, "workItem": {"id": "SIB-REF"}}
                ),
                "",
            )
        raise AssertionError(f"unexpected command: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/wl")

    smell = {
        "file": str(source),
        "line": 1,
        "severity": "medium",
        "smell_type": "lint",
        "code": "F401",
        "message": "unused import",
        "source": "linter",
    }
    result = wic.create_smell_work_item(smell, repo_root=str(repo))

    assert result == "SIB-REF"
    assert len(created) == 1
    cmd = created[0]
    assert cmd[:3] == ["wl", "--worklog-dir", str(worklog)]
    assert cmd[3] == "create"


def test_audit_create_chore_targets_audited_project_store(tmp_path: Path) -> None:
    """Audit chore creation resolves the audited project's worklog store."""
    import audit.scripts.audit_runner as ar

    repo = gs.init_repo(tmp_path / "audited")
    worklog = repo / ".worklog"
    worklog.mkdir()
    (worklog / "initialized").write_text("", encoding="utf-8")
    calls: list[list[str]] = []

    def runner(cmd, **kwargs):
        calls.append(list(cmd))
        if " create " in " ".join(cmd):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"success": True, "workItem": {"id": "CHORE-X"}}
                ),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    chore_id = ar._create_chore_item(
        runner,
        title="chore",
        description="desc",
        worklog_dir=None,
        owning_path=repo,
    )

    assert chore_id == "CHORE-X"
    assert calls
    assert _worklog_flag_target(calls[0]).resolve() == worklog.resolve()
