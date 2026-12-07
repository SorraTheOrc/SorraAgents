"""Regression tests: F3 quarantine never triages, and its cache is grafted.

Two invariants of the mid-run fast-forward mitigation
(WL-0MVSPZ1FH000RWET):

* a full-suite run whose checkout moved mid-execution is a mixed-tree verdict
  — it is quarantined, reported red, and **never** triaged into a critical
  ``test-failure`` item; the suppression is recorded explicitly;
* the entries an isolated F3 run writes are grafted into the main checkout's
  cache before the execution worktree (and its cache) is removed, so a later
  read-only audit serves the verdict instead of re-executing the suite.

Both are driven through the production ``_run_tests_via_test_skill`` with only
the suite command resolution, the cache runner and the graft helper mocked.

A third class of defective verdict is pinned here (SA-0MWZAUA3G002CRAF): a suite
that could not be executed at all — a missing command (``command not found``) or
an empty command set (``commands=0``) — has no verdict to triage, so it is
recorded as an execution-environment **diagnostic** and never minted into a
``test-failure`` item. A genuine red suite on a stable checkout still triages
exactly as before.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner


def _patch_suite(monkeypatch, results):
    """Resolve one suite command and return *results* from ``run_cached``."""
    monkeypatch.setattr(
        audit_runner, "full_suite_commands", lambda root: ["pytest -q"]
    )
    monkeypatch.setattr(
        audit_runner, "suite_timeout_per_command", lambda root: 60
    )
    seen = []

    def fake_run_cached(command, **kwargs):
        seen.append(command)
        return results(command)

    monkeypatch.setattr(audit_runner, "run_cached", fake_run_cached)
    return seen


def test_moved_run_is_quarantined_not_triaged(monkeypatch, tmp_path):
    """A ``state_changed_during_run`` verdict stays red and is never triaged."""
    movement = {
        "notice_code": "state_changed_during_run",
        "checkout": str(tmp_path),
        "before_commit": "a" * 40,
        "after_commit": "b" * 40,
        "message": "checkout moved mid-run",
    }
    _patch_suite(
        monkeypatch,
        lambda command: {
            "stdout": "1 failed",
            "stderr": "",
            "exit_code": 75,
            "command": command,
            "git_state": "",
            "cached": False,
            "state_changed_during_run": movement,
        },
    )

    triage_calls = []

    def fail_if_triaged(payload):
        triage_calls.append(payload)
        return {"created": True}

    import triage.scripts.check_or_create as check_or_create_module

    monkeypatch.setattr(
        check_or_create_module, "check_or_create", fail_if_triaged
    )

    result = audit_runner._run_tests_via_test_skill(str(tmp_path))

    assert result["success"] is False
    assert result["failures"] == [], "a mixed-tree verdict must not be parsed"
    assert result["triaged"] == []
    assert triage_calls == [], "a moving checkout must never mint a test-failure"
    assert len(result["suppressed_phantoms"]) == 1
    assert (
        result["suppressed_phantoms"][0]["notice_code"]
        == "state_changed_during_run"
    )
    assert result["state_changed_during_run"][0]["suite_command"] == "pytest -q"


def test_isolated_run_entries_are_grafted_into_the_main_checkout(
    monkeypatch, tmp_path
):
    """``mirror_to`` grafts the execution worktree's cache into the caller's."""
    _patch_suite(
        monkeypatch,
        lambda command: {
            "stdout": "3 passed",
            "stderr": "",
            "exit_code": 0,
            "command": command,
            "git_state": "state",
            "cached": False,
            "state_changed_during_run": None,
        },
    )

    graft_calls = []

    def fake_mirror(source, destination):
        graft_calls.append((str(source), str(destination)))
        return ["entry"]

    monkeypatch.setattr(audit_runner, "mirror_cache_entries", fake_mirror)

    execution_worktree = tmp_path / "exec-worktree"
    main_checkout = tmp_path / "main"
    execution_worktree.mkdir()
    main_checkout.mkdir()

    result = audit_runner._run_tests_via_test_skill(
        str(execution_worktree), mirror_to=str(main_checkout)
    )

    assert result["success"] is True
    assert graft_calls == [
        (str(execution_worktree.resolve()), str(main_checkout.resolve()))
    ]


def test_no_graft_without_mirror_to(monkeypatch, tmp_path):
    """The default (no ``mirror_to``) leaves cache grafting untouched."""
    _patch_suite(
        monkeypatch,
        lambda command: {
            "stdout": "",
            "stderr": "",
            "exit_code": 0,
            "command": command,
            "git_state": "",
            "cached": False,
            "state_changed_during_run": None,
        },
    )
    graft_calls = []
    monkeypatch.setattr(
        audit_runner,
        "mirror_cache_entries",
        lambda source, destination: graft_calls.append((source, destination)) or [],
    )

    audit_runner._run_tests_via_test_skill(str(tmp_path))

    assert graft_calls == []


# ---------------------------------------------------------------------------
# Execution-environment failures never triage (SA-0MWZAUA3G002CRAF)
# ---------------------------------------------------------------------------


def _forbid_triage(monkeypatch):
    """Record any triage attempt; a zero-command run must make none."""
    import triage.scripts.check_or_create as check_or_create_module

    calls: list[dict] = []

    def fake(payload):
        calls.append(payload)
        return {"created": True, "issueId": "WL-PHANTOM"}

    monkeypatch.setattr(check_or_create_module, "check_or_create", fake)
    return calls


def test_command_not_found_zero_commands_is_never_triaged(monkeypatch, tmp_path):
    """AC2: ``notice=command not found`` (commands=0) mints no test-failure."""
    monkeypatch.setattr(
        audit_runner, "full_suite_commands", lambda root: ["pytest -q"]
    )
    monkeypatch.setattr(
        audit_runner, "suite_timeout_per_command", lambda root: 60
    )

    def raise_not_found(command, **kwargs):
        raise FileNotFoundError("pytest")

    monkeypatch.setattr(audit_runner, "run_cached", raise_not_found)
    triage_calls = _forbid_triage(monkeypatch)

    result = audit_runner._run_tests_via_test_skill(str(tmp_path))

    assert result["success"] is False
    assert result["results"] == [], "commands=0: nothing executed"
    assert result["failures"] == []
    assert result["triaged"] == []
    assert triage_calls == [], "a missing command must never mint a test-failure"
    assert "command not found" in result["notice"]
    assert result["execution_environment"]["notice_code"] == "command_not_found"


def test_zero_commands_is_never_triaged(monkeypatch, tmp_path):
    """AC2: an empty command set (commands=0) mints no test-failure."""
    monkeypatch.setattr(audit_runner, "full_suite_commands", lambda root: [])
    monkeypatch.setattr(
        audit_runner, "suite_timeout_per_command", lambda root: 60
    )
    executed: list[str] = []
    monkeypatch.setattr(
        audit_runner,
        "run_cached",
        lambda command, **kwargs: executed.append(command) or {},
    )
    triage_calls = _forbid_triage(monkeypatch)

    result = audit_runner._run_tests_via_test_skill(str(tmp_path))

    assert result["success"] is False
    assert executed == [], "no command may execute on an empty command set"
    assert result["results"] == []
    assert result["triaged"] == []
    assert triage_calls == []
    assert result["execution_environment"]["notice_code"] == "no_commands_executed"


def test_genuine_red_suite_still_triages(monkeypatch, tmp_path):
    """AC3: a stable red suite still triages real failures unchanged."""
    _patch_suite(
        monkeypatch,
        lambda command: {
            "stdout": (
                "FAILED tests/test_real.py::test_broken - AssertionError: boom"
            ),
            "stderr": "",
            "exit_code": 1,
            "command": command,
            "git_state": "stable",
            "cached": False,
            "state_changed_during_run": None,
        },
    )
    import triage.scripts.check_or_create as check_or_create_module

    triage_calls: list[dict] = []

    def fake(payload):
        triage_calls.append(payload)
        return {"created": True, "issueId": "WL-REAL"}

    monkeypatch.setattr(check_or_create_module, "check_or_create", fake)

    result = audit_runner._run_tests_via_test_skill(str(tmp_path))

    assert result["success"] is False
    assert len(triage_calls) == 1
    assert triage_calls[0]["test_name"] == "tests/test_real.py::test_broken"
    # A genuine failure is not an execution-environment diagnostic.
    assert result["execution_environment"] is None


def test_execution_environment_diagnostic_rendering():
    """The diagnostic names the code and says it is not a product failure."""
    diagnostic = audit_runner._execution_environment_diagnostic(
        {
            "execution_environment": {
                "notice_code": "command_not_found",
                "reason": "command not found: pytest",
            }
        }
    )
    assert "command_not_found" in diagnostic
    assert "command not found: pytest" in diagnostic
    assert "diagnostic only" in diagnostic.lower()
    assert "product failure" in diagnostic.lower()
    # No execution-environment payload -> no diagnostic.
    assert audit_runner._execution_environment_diagnostic({}) == ""
