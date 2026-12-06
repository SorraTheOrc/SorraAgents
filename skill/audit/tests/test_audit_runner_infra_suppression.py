"""F3 suite: infrastructure failures are never triaged.

SA-0MWQZGZ83001RSO6: a suite run in the audit's isolated execution worktree can
fail because a vendored dependency (``.pi/packages/*/node_modules``) is present
in the populated checkout but absent from the fresh worktree. The failure is an
artefact of the harness, not a product defect: it keeps the run red (no green
evidence) but must **never** be triaged, so it cannot mint a phantom
high-priority ``test-failure`` child that blocks the audited item.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from shared.test_infra import INFRA_NOTICE_CODE


def _patch_suite(monkeypatch, run_result):
    monkeypatch.setattr(
        audit_runner, "full_suite_commands", lambda root: ["pytest -q"]
    )
    monkeypatch.setattr(
        audit_runner, "suite_timeout_per_command", lambda root: 60
    )
    monkeypatch.setattr(
        audit_runner, "run_cached", lambda command, **kwargs: run_result(command)
    )


def _make_worktree_and_checkout(tmp_path):
    """Build an isolated worktree with an importer and a populated checkout."""
    worktree = tmp_path / "exec-worktree"
    main = tmp_path / "main"
    importer = worktree / ".pi" / "packages" / "pkg" / "src" / "index.js"
    importer.parent.mkdir(parents=True)
    importer.write_text("// x\n")
    (main / ".pi" / "packages" / "pkg" / "node_modules"
     / "mdast-util-from-markdown").mkdir(parents=True)
    return worktree, main, importer


def _infra_failure(importer: Path) -> dict:
    return {
        "test_name": "tests/test_rebuild_wiki_meta.py::test_rebuild_wiki_meta",
        "stdout_excerpt": (
            "AssertionError: The vendored wiki extension is unavailable, so "
            "the rebuild cannot run:\nCannot find package "
            f"'mdast-util-from-markdown' imported from {importer}"
        ),
        "stack_trace": str(importer),
        "suite_command": "pytest -q",
    }


def test_infrastructure_failure_is_not_triaged_and_stays_red(monkeypatch, tmp_path):
    worktree, main, importer = _make_worktree_and_checkout(tmp_path)
    failure = _infra_failure(importer)

    _patch_suite(
        monkeypatch,
        lambda command: {
            "stdout": "1 failed",
            "stderr": "",
            "exit_code": 1,
            "command": command,
            "git_state": "",
            "cached": False,
            "state_changed_during_run": None,
        },
    )
    monkeypatch.setattr(
        audit_runner, "parse_failures", lambda command, output: [dict(failure)]
    )

    triage_calls = []

    def fail_if_triaged(payload):
        triage_calls.append(payload)
        return {"created": True}

    import triage.scripts.check_or_create as check_or_create_module

    monkeypatch.setattr(
        check_or_create_module, "check_or_create", fail_if_triaged
    )

    result = audit_runner._run_tests_via_test_skill(
        str(worktree), mirror_to=str(main)
    )

    # The run stays red — infrastructure failures yield no green evidence.
    assert result["success"] is False
    assert result["failures"] == [failure]
    # ... but nothing is triaged, so no phantom child can be created.
    assert result["triaged"] == []
    assert triage_calls == [], "an infrastructure failure must never mint an item"
    assert len(result["suppressed_infrastructure"]) == 1
    assert (
        result["suppressed_infrastructure"][0]["notice_code"]
        == INFRA_NOTICE_CODE
    )


def test_genuine_failure_is_still_triaged(monkeypatch, tmp_path):
    """A product failure (dependency absent everywhere) keeps normal triage."""
    worktree = tmp_path / "exec-worktree"
    main = tmp_path / "main"
    worktree.mkdir()
    main.mkdir()
    failure = {
        "test_name": "tests/test_real.py::test_real",
        "stdout_excerpt": "AssertionError: expected 1 == 2",
        "stack_trace": "",
        "suite_command": "pytest -q",
    }

    _patch_suite(
        monkeypatch,
        lambda command: {
            "stdout": "1 failed",
            "stderr": "",
            "exit_code": 1,
            "command": command,
            "git_state": "",
            "cached": False,
            "state_changed_during_run": None,
        },
    )
    monkeypatch.setattr(
        audit_runner, "parse_failures", lambda command, output: [dict(failure)]
    )

    triage_calls = []

    def record(payload):
        triage_calls.append(payload)
        return {"created": False, "issueId": "SA-EXISTING"}

    import triage.scripts.check_or_create as check_or_create_module

    monkeypatch.setattr(check_or_create_module, "check_or_create", record)

    result = audit_runner._run_tests_via_test_skill(
        str(worktree), mirror_to=str(main)
    )

    assert result["success"] is False
    assert result["suppressed_infrastructure"] == []
    assert len(triage_calls) == 1
    assert triage_calls[0]["test_name"] == "tests/test_real.py::test_real"
