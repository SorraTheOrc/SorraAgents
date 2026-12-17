"""Single suite execution per finish (SA-0MXP8JKL6006U6W8).

``implement.py finish`` used to run the suite **twice** on every dev push: a
changed-scope pre-run (the finish gate) and then the dev-push full-suite
verdict (``resolve_prelock_full_suite_verdict``), whose commands re-proved the
same tree minutes later. The full suite is a strict superset of any
changed-scope subset, so on a push that will resolve the full-suite verdict the
finish gate runs **full scope** against the would-be-commit tree and the
pre-lock resolution *reuses* that tree-bound verdict: one suite execution, no
second run.

What this module pins
---------------------
* AC1: a gated finish invocation executes each full-suite command at most once
  — the gate runs full scope once (tree-bound, under the temporary index), the
  pre-lock resolution reuses that verdict (provenance-validated, fail-closed)
  and the report records the single-run assertion
  (``report["suite_execution"]``).
* AC2: coverage is unchanged — the full gate still runs every command resolved
  by ``full_suite_commands()`` against the pushed tree (tree fingerprint), and
  paths where the pre-lock gate is skipped (ungated parent branch, explicit
  ``TEST_SCOPE_SKIP`` bypass) keep the changed-scope gate.
* AC3: a red full-suite verdict still blocks the push, resets the item to
  ``open`` and reports the same reason code (``test_failure``) as the
  changed-scope gate failure today.
* Reuse is fail-closed: a result without this tree's provenance — or an
  interactive ``skip`` — is never reused; the resolver runs the suite instead.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

from skill.implement.scripts import implement

_FAKE_COMMIT = "1" * 40
_TREE = "abc1234"


def _build_result() -> dict:
    return {
        "success": True,
        "stdout": "no build",
        "stderr": "",
        "exit_code": 0,
        "skipped": True,
    }


def _green_tests(scope: str = "full") -> dict:
    return {
        "success": True,
        "failures": [],
        "skipped": False,
        "tooling": "suite",
        "scope": scope,
        "notices": [],
        "exit_code": 0,
    }


def _red_tests(scope: str = "full") -> dict:
    return {
        "success": False,
        "failures": ["tests/test_widget.py::test_behaviour"],
        "skipped": False,
        "tooling": "suite",
        "scope": scope,
        "notices": [],
        "exit_code": 1,
    }


def _fake_run_cmd(cmd: list[str], *args, **kwargs) -> subprocess.CompletedProcess:
    stdout = f"{_FAKE_COMMIT}\n" if len(cmd) > 1 and cmd[1] == "rev-parse" else ""
    if len(cmd) > 1 and cmd[1] == "merge-base":
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="")
    return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")


@contextlib.contextmanager
def _finish_harness(
    tmp_path,
    *,
    parent_branch: str = "dev",
    tree: str = _TREE,
    gate_tests: dict | None = None,
    run_tests_result: dict | None = None,
    gate_tree_bound: bool = True,
):
    """Patch every external boundary of ``phase_finish`` and record the suites.

    ``run_gate_suite`` is replaced by a recorder returning *gate_tests*
    (default: green) with full provenance — ``scope``, ``tree`` (the worktree
    path) and ``git_fingerprint`` (*tree*) — so the pre-lock resolver can
    reuse it. ``gate_tree_bound=False`` drops that provenance to exercise the
    fail-closed fallback. ``run_tests`` is replaced by a recorder returning
    *run_tests_result* (default: green) — the pre-lock full-suite resolution
    calls it only when it cannot reuse the gate verdict.
    """
    worktree = str(tmp_path / "wt")
    Path(worktree).mkdir(parents=True, exist_ok=True)
    resolved_worktree = str(Path(worktree).resolve())
    state = implement.ImplementState(
        work_item_id="WL-TEST",
        worktree_path=worktree,
        repo_root=str(tmp_path / "main"),
        parent_branch=parent_branch,
    )
    update_status = MagicMock()
    show = MagicMock(
        return_value={"workItem": {"status": "completed", "stage": "in_review"}}
    )
    gate_calls: list[dict] = []
    run_tests_calls: list[dict] = []
    commit_mock = MagicMock(return_value=True)
    push_mock = MagicMock(return_value=True)

    def _fake_gate(cwd, scope="changed", base_ref=None):
        gate_calls.append({"cwd": cwd, "scope": scope})
        result = dict(gate_tests if gate_tests is not None else _green_tests(scope))
        result["scope"] = result.get("scope", scope)
        if gate_tree_bound:
            result["tree"] = resolved_worktree
            result["git_fingerprint"] = tree
        return result, {
            "tree": tree,
            "scope": scope,
            "cached": False,
            "index_unchanged": True,
        }

    def _fake_run_tests(cwd, scope="changed", base_ref=None, fingerprint=None):
        run_tests_calls.append(
            {"cwd": cwd, "scope": scope, "fingerprint": fingerprint}
        )
        result = dict(
            run_tests_result
            if run_tests_result is not None
            else _green_tests(scope)
        )
        return result

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(implement, "_discover_worktree", return_value=worktree)
        )
        stack.enter_context(patch.object(implement, "read_state", return_value=state))
        stack.enter_context(
            patch.object(implement, "_worktree_placement_violation", return_value=None)
        )
        stack.enter_context(
            patch.object(implement, "run_build", return_value=_build_result())
        )
        # The worktree is a bare temp directory in this harness; the gate's
        # git-worktree precondition is a stubbed boundary like the gate itself.
        stack.enter_context(
            patch.object(implement, "_is_git_worktree", return_value=True)
        )
        stack.enter_context(patch.object(implement, "run_gate_suite", _fake_gate))
        stack.enter_context(
            patch.object(
                implement,
                "stage_tested_tree",
                return_value={"success": True, "tree": tree, "expected": tree},
            )
        )
        stack.enter_context(patch.object(implement, "run_tests", _fake_run_tests))
        stack.enter_context(patch.object(implement, "git_commit", commit_mock))
        stack.enter_context(
            patch.object(implement, "git_get_commit_hash", return_value=_FAKE_COMMIT)
        )
        stack.enter_context(patch.object(implement, "git_push_to_dev", push_mock))
        stack.enter_context(
            patch.object(
                implement,
                "_assert_commit_on_origin_dev",
                return_value={
                    "verified": True,
                    "resolved_commit": _FAKE_COMMIT,
                    "target": "refs/remotes/origin/dev",
                    "target_tip": _FAKE_COMMIT,
                },
            )
        )
        stack.enter_context(patch.object(implement, "_assert_push_subject"))
        stack.enter_context(
            patch.object(implement, "run_cmd", side_effect=_fake_run_cmd)
        )
        stack.enter_context(
            patch.object(implement, "_record_finish_own_churn", return_value=[])
        )
        stack.enter_context(
            patch.object(
                implement,
                "cleanup_worktree_processes",
                return_value={
                    "method": "wl_cleanup_worktree",
                    "terminated": 0,
                    "warning": "",
                },
            )
        )
        stack.enter_context(patch.object(implement, "remove_state"))
        stack.enter_context(patch.object(implement, "_remove_worktree", return_value=True))
        stack.enter_context(
            patch.object(
                implement,
                "_sync_parent_branch",
                return_value={"method": "skipped", "success": True},
            )
        )
        stack.enter_context(
            patch.object(implement, "wl_add_comment", return_value=True)
        )
        stack.enter_context(patch.object(implement, "_surface_postfix_prose"))
        stack.enter_context(
            patch.object(
                implement,
                "_snapshot_main_checkout",
                return_value={"taken_at": "T", "status": {}},
            )
        )
        stack.enter_context(
            patch.object(implement.StatusLifecycle, "update_status", update_status)
        )
        stack.enter_context(patch.object(implement.StatusLifecycle, "show", show))
        yield {
            "update_status": update_status,
            "gate_calls": gate_calls,
            "run_tests_calls": run_tests_calls,
            "commit": commit_mock,
            "push": push_mock,
            "worktree": worktree,
            "resolved_worktree": resolved_worktree,
        }


# ---------------------------------------------------------------------------
# AC1 — each full-suite command runs at most once per finish
# ---------------------------------------------------------------------------


def test_gated_finish_executes_the_full_suite_once(tmp_path):
    """A dev push runs the full gate once; the pre-lock verdict reuses it."""
    with _finish_harness(tmp_path) as mocks:
        report = implement.phase_finish("WL-TEST", json_output=True, no_refactor=True)

    assert report["success"] is True, report["message"]
    # The gate ran full scope against the would-be-commit tree — once.
    assert [c["scope"] for c in mocks["gate_calls"]] == ["full"], mocks["gate_calls"]
    assert len(report["steps"]["tests"]) == 1
    attempt = report["steps"]["tests"][0]
    assert attempt["scope"] == "full"
    assert attempt["git_fingerprint"] == _TREE
    # The pre-lock resolution reused that verdict: no second suite run.
    assert mocks["run_tests_calls"] == [], mocks["run_tests_calls"]
    prelock = report["steps"]["full_suite_prelock"]
    assert prelock["attempted"] is True
    assert prelock["reused"] is True
    assert prelock["verdict"] == "green"
    # The report asserts the single-execution invariant.
    execution = report["suite_execution"]
    assert execution["assertion"] == (
        "each_full_suite_command_executed_at_most_once"
    )
    assert execution["verified"] is True
    assert execution["suite_runs"] == 1
    assert execution["gate_scope"] == "full"
    assert execution["scoped_pre_run"] == "skipped"
    assert execution["prelock_reused_gate_verdict"] is True
    assert execution["full_suite_gate_verdict"] == prelock["verdict"]


def test_gate_failure_prevents_the_prelock_run(tmp_path):
    """A red gate aborts before Step 3b — no pre-lock resolution at all."""
    with _finish_harness(tmp_path, gate_tests=_red_tests("full")) as mocks:
        report = implement.phase_finish("WL-TEST", json_output=True, no_refactor=True)

    assert report["success"] is False
    assert "full_suite_prelock" not in report["steps"]
    assert mocks["run_tests_calls"] == []
    assert mocks["commit"].call_count == 0
    assert mocks["push"].call_count == 0


# ---------------------------------------------------------------------------
# AC2 — coverage unchanged on every finish path
# ---------------------------------------------------------------------------


def test_ungated_branch_keeps_the_changed_scope_gate(tmp_path):
    """An ungated parent branch keeps the fast changed-scope finish gate."""
    with _finish_harness(tmp_path, parent_branch="feature-x") as mocks:
        report = implement.phase_finish("WL-TEST", json_output=True, no_refactor=True)

    assert report["success"] is True, report["message"]
    assert [c["scope"] for c in mocks["gate_calls"]] == ["changed"]
    assert mocks["run_tests_calls"] == []
    assert report["steps"]["full_suite_prelock"]["skipped_reason"] == "branch_not_gated"
    assert len(report["steps"]["tests"]) == 1
    assert report["steps"]["tests"][0]["scope"] == "changed"
    assert report["suite_execution"]["gate_scope"] == "changed"
    assert report["suite_execution"]["scoped_pre_run"] == "executed"
    assert report["suite_execution"]["suite_runs"] == 1


def test_test_scope_skip_bypass_keeps_the_changed_scope_gate(tmp_path, monkeypatch):
    """``TEST_SCOPE_SKIP=1`` skips the full gate, never the whole test step."""
    monkeypatch.setenv("TEST_SCOPE_SKIP", "1")
    with _finish_harness(tmp_path) as mocks:
        report = implement.phase_finish("WL-TEST", json_output=True, no_refactor=True)

    assert report["success"] is True, report["message"]
    assert [c["scope"] for c in mocks["gate_calls"]] == ["changed"]
    assert mocks["run_tests_calls"] == []
    assert report["steps"]["full_suite_prelock"]["skipped_reason"] == "test_scope_skip"
    assert len(report["steps"]["tests"]) == 1


def test_gate_scope_resolution_runs_every_full_suite_command(tmp_path):
    """The full gate resolves the same ``full_suite_commands()`` list (AC2)."""
    from skill.implement.tests.test_finish_gate_temp_index import _build_clean_repo

    repo = _build_clean_repo(tmp_path)
    commands = implement._resolve_full_suite_commands(str(repo))
    assert commands, "fixture repo must resolve a suite"
    recorded: list[dict] = []

    def _fake_run_tests(cwd, scope="changed", base_ref=None, fingerprint=None):
        recorded.append({"scope": scope, "fingerprint": fingerprint})
        return _green_tests(scope)

    with patch.object(implement, "run_tests", _fake_run_tests):
        result, summary = implement.run_gate_suite(str(repo), scope="full")

    assert result["success"] is True
    assert recorded == [{"scope": "full", "fingerprint": summary["tree"]}]
    assert summary["tree"], summary
    assert summary["index_unchanged"] is True


# ---------------------------------------------------------------------------
# AC3 — red full-suite verdict still blocks with the same reason code
# ---------------------------------------------------------------------------


def test_red_full_suite_gate_blocks_push_and_keeps_reason_code(tmp_path):
    """A red full-suite gate aborts with ``test_failure`` before commit/push.

    The JSON-mode gate failure is the same code path a red changed-scope gate
    took: the reason code is identical and the item is never advanced to a
    terminal status (the orchestrating loop performs the reset, as today).
    """
    with _finish_harness(tmp_path, gate_tests=_red_tests("full")) as mocks:
        report = implement.phase_finish("WL-TEST", json_output=True, no_refactor=True)

    assert report["success"] is False
    assert report["test_phase"]["reason"] == implement.GATE_FAILURE_TESTS
    attempt = report["steps"]["tests"][0]
    assert attempt["success"] is False
    assert attempt["scope"] == "full"
    # The push is blocked: nothing committed, nothing pushed.
    assert mocks["commit"].call_count == 0
    assert mocks["push"].call_count == 0
    # No terminal status write: the item is never advanced out of open.
    writes = [
        call.args[1]
        for call in mocks["update_status"].call_args_list
        if len(call.args) >= 2
    ]
    assert not [w for w in writes if w in ("completed", "in_review")], writes


def test_red_prelock_verdict_keeps_the_same_reason_code(tmp_path):
    """The pre-lock fallback's red verdict reports the same ``test_failure``."""
    with _finish_harness(
        tmp_path,
        gate_tree_bound=False,
        run_tests_result=_red_tests("full"),
    ) as mocks:
        report = implement.phase_finish("WL-TEST", json_output=True, no_refactor=True)

    assert report["success"] is False
    prelock = report["steps"]["full_suite_prelock"]
    assert prelock["attempted"] is True
    assert prelock["reused"] is False
    assert prelock["verdict"] == "red"
    assert prelock["failure_kind"] == implement.GATE_FAILURE_TESTS
    assert report["test_phase"]["reason"] == implement.GATE_FAILURE_TESTS
    assert mocks["commit"].call_count == 0
    assert mocks["push"].call_count == 0
    assert any(
        call.args[:2] == ("WL-TEST", "open")
        for call in mocks["update_status"].call_args_list
    )


# ---------------------------------------------------------------------------
# Reuse is fail-closed on proven tree provenance
# ---------------------------------------------------------------------------


def test_reuse_requires_tree_bound_provenance(tmp_path):
    """Only a full-scope verdict fingerprint-bound to this tree is reused."""
    worktree = str(tmp_path)
    resolved = str(Path(worktree).resolve())
    calls: list[dict] = []

    def _fake_run_tests(cwd, scope="changed", base_ref=None, fingerprint=None):
        calls.append({"scope": scope, "fingerprint": fingerprint})
        return {**_green_tests("full"), "reused_fallback": True}

    good = {
        "success": True,
        "scope": "full",
        "tree": resolved,
        "git_fingerprint": _TREE,
    }
    bad_cases = [
        None,
        {**_green_tests("changed"), "tree": resolved, "git_fingerprint": _TREE},
        {**good, "git_fingerprint": "other-tree"},
        {**good, "tree": "/somewhere/else"},
        {**good, "skipped": True},
    ]

    with patch.object(implement, "run_tests", _fake_run_tests):
        for bad in bad_cases:
            calls.clear()
            verdict = implement.resolve_prelock_full_suite_verdict(
                worktree,
                {"tree": _TREE},
                parent_branch="dev",
                work_item_id="WL-TEST",
                reuse_result=bad,
            )
            assert verdict["reused"] is False, bad
            assert calls == [{"scope": "full", "fingerprint": _TREE}], bad

        calls.clear()
        verdict = implement.resolve_prelock_full_suite_verdict(
            worktree,
            {"tree": _TREE},
            parent_branch="dev",
            work_item_id="WL-TEST",
            reuse_result=good,
        )
        assert verdict["reused"] is True, verdict
        assert verdict["verdict"] == "green"
        assert calls == [], "a proven tree-bound verdict must not re-run the suite"


# ---------------------------------------------------------------------------
# The skip decision is shared, never re-derived
# ---------------------------------------------------------------------------


def test_skip_predicate_matches_resolve_prelock_skip_reasons(monkeypatch):
    """``phase_finish`` and the resolver agree on every skip reason."""
    cases = [
        ("feature-x", {"tree": _TREE}, None, "branch_not_gated"),
        (
            "dev",
            {"available": False, "reason": "not_a_git_worktree"},
            None,
            "no_would_be_commit_tree",
        ),
        ("dev", {"tree": _TREE}, "1", "test_scope_skip"),
        ("dev", {"tree": _TREE}, None, None),
    ]
    for branch, gate_tree, skip_env, expected in cases:
        if skip_env is None:
            monkeypatch.delenv("TEST_SCOPE_SKIP", raising=False)
        else:
            monkeypatch.setenv("TEST_SCOPE_SKIP", skip_env)
        assert implement._prelock_full_suite_skip_reason(branch, gate_tree) == expected
        tree_available = bool((gate_tree or {}).get("tree"))
        if tree_available:
            # ``_prelock_full_suite_expected`` is the pre-gate mirror: it is
            # True exactly when the tree-based predicate resolves to None.
            with patch.object(implement, "_is_git_worktree", return_value=True):
                assert implement._prelock_full_suite_expected(branch, "/wt") is (
                    expected is None
                )

    # The resolver records the exact same reason for a non-gated branch.
    monkeypatch.delenv("TEST_SCOPE_SKIP", raising=False)
    verdict = implement.resolve_prelock_full_suite_verdict(
        "/tmp/nonexistent-worktree",
        {"tree": _TREE},
        parent_branch="feature-x",
        work_item_id="WL-TEST",
    )
    assert verdict["skipped_reason"] == "branch_not_gated"
    assert verdict["attempted"] is False

    # And for a missing tree — the other skip reason decided before any run.
    verdict = implement.resolve_prelock_full_suite_verdict(
        "/tmp/nonexistent-worktree",
        {"available": False, "reason": "not_a_git_worktree"},
        parent_branch="dev",
        work_item_id="WL-TEST",
    )
    assert verdict["skipped_reason"] == "no_would_be_commit_tree"
    assert verdict["attempted"] is False
