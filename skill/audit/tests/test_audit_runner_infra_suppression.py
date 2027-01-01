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
from triage.scripts.check_or_create import WORKER_TRANSPORT_STALL_NOTICE_CODE

#: The birpc worker-transport stall tail an aborted vitest full-suite run
#: leaves behind (PH-0MXH4FA3U008MYH6 class): only dependency/Node-internal
#: frames survive — never a product frame.
STALL_TAIL = (
    "Error: [vitest-worker]: Timeout calling \"onTaskUpdate\"\n"
    " \u276f Object.onTimeoutError "
    "../../../node_modules/vitest/dist/chunks/rpc.C3q9uwRX.js:69:17\n"
    " \u276f Timeout._onTimeout "
    "../../../node_modules/vitest/dist/chunks/index.68735LiX.js:55:41\n"
    " \u276f listOnTimeout node:internal/timers:585:17\n"
    " \u276f processTimers node:internal/timers:521:7\n"
)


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


def _stall_failure(test_name: str = "node:internal/timers:585:17") -> dict:
    """A failure record derived from a vitest worker-transport stall."""
    return {
        "test_name": test_name,
        "stdout_excerpt": " \u276f listOnTimeout node:internal/timers:585:17",
        "stack_trace": " \u276f listOnTimeout node:internal/timers:585:17",
        "suite_command": "pytest -q",
    }


def test_stall_failure_text_is_suppressed_and_never_triaged(
    monkeypatch, tmp_path, capsys
):
    """A failure whose text carries the birpc stall signature is never triaged.

    PH-0MYBYCXGO00290VR: the audit's triage caller classifies a stall
    failure beside ``classify_infrastructure_failure``, so the failure is
    printed as a ``notice:`` and never reaches ``failures_to_triage`` — an
    aborted full-suite run mints no critical item.
    """
    worktree = tmp_path / "exec-worktree"
    main = tmp_path / "main"
    worktree.mkdir()
    main.mkdir()
    failure = {
        "test_name": "node:internal/timers:585:17",
        "stdout_excerpt": STALL_TAIL,
        "stack_trace": STALL_TAIL,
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

    # The run stays red — a stall yields no green evidence.
    assert result["success"] is False
    assert result["failures"] == [failure]
    # ... but nothing is triaged, so no phantom child can be created.
    assert result["triaged"] == []
    assert triage_calls == [], "a stall failure must never mint an item"
    assert len(result["suppressed_infrastructure"]) == 1
    assert (
        result["suppressed_infrastructure"][0]["notice_code"]
        == WORKER_TRANSPORT_STALL_NOTICE_CODE
    )
    captured = capsys.readouterr()
    assert "notice: [worker_transport_stall]" in captured.err


def test_stall_run_tail_suppresses_frame_only_failure_records(
    monkeypatch, tmp_path, capsys
):
    """The cache-replay shape: frame-only records, stall in the run tails.

    PH-0MYBYCXGO00290VR: ``parse_failures`` derives the incident's records
    (``.worklog/cache/26ce440b7d87fbdea7d987f9e31b1465``) as bare
    ``node:internal/timers:…`` frames — the stall signature lives in the
    originating command's captured tails, which never reach the triage
    payload on their own. The audit-side classification must probe them,
    or an aborted full-suite run keeps minting critical items.
    """
    worktree = tmp_path / "exec-worktree"
    main = tmp_path / "main"
    worktree.mkdir()
    main.mkdir()
    failure = _stall_failure()

    _patch_suite(
        monkeypatch,
        lambda command: {
            "stdout": (
                "Test Files  452 passed (454)\n"
                "     Tests  9699 passed (9721)\n"
                "    Errors  4 errors\n"
            ),
            "stderr": STALL_TAIL,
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

    assert result["success"] is False
    assert result["failures"] == [failure]
    assert result["triaged"] == []
    assert triage_calls == [], "an aborted run must never mint an item"
    assert len(result["suppressed_infrastructure"]) == 1
    assert (
        result["suppressed_infrastructure"][0]["notice_code"]
        == WORKER_TRANSPORT_STALL_NOTICE_CODE
    )
    captured = capsys.readouterr()
    assert "notice: [worker_transport_stall]" in captured.err


def test_stall_tail_with_product_frame_is_still_triaged(monkeypatch, tmp_path):
    """A genuine product frame keeps the failure triaged even beside a stall.

    The suppression never hides a bug: when the run tails carry a product
    frame, the one detector returns ``None`` and normal triage proceeds
    (SA-0MWDLPC3F005S9S2 semantics at the audit level).
    """
    worktree = tmp_path / "exec-worktree"
    main = tmp_path / "main"
    worktree.mkdir()
    main.mkdir()
    failure = _stall_failure()

    _patch_suite(
        monkeypatch,
        lambda command: {
            "stdout": "1 failed",
            "stderr": STALL_TAIL + " \u276f src/render.test.ts:10:5\n",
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
    assert triage_calls[0]["test_name"] == "node:internal/timers:585:17"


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
