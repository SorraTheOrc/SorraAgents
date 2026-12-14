"""Regression: audit worktrees resolve vendored ``node_modules`` dependencies.

SA-0MWQZGZ83001RSO6. The F3 execution worktree and the merge-gate integration
worktree are fresh ``origin/dev`` checkouts. ``node_modules`` is gitignored, so
a repo that vendors a pi package under ``.pi/packages/<pkg>/`` resolves its
dependencies in the populated checkout but not in either worktree — a suite
that imports the vendored package then fails with ``Cannot find package …``,
which triaged a phantom high-priority ``test-failure`` child onto the audited
item.

These tests pin the contract end-to-end against a real offline git fixture
(bare remote + clone with a gitignored vendored dependency tree):

* both worktree creation sites link the vendored dependency so it **resolves
  from inside** the worktree;
* a suite failure whose evidence is that missing dependency is classified as
  infrastructure — no ``check_or_create`` call, no worklog mutation.

No network, no ``npm install`` and no real suite execution is performed.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.fixtures.vendored_node_modules_repo import (
    build_vendored_node_modules_scenario,
)
from shared.git_sandbox import fixture_git_env
from shared.test_infra import INFRA_NOTICE_CODE

# Capture the real helpers before the audit suite's autouse fixture neutralises
# them (``skill/audit/tests/conftest.py::_neutralise_execution_worktree_git``).
_REAL_CREATE = audit_runner._create_execution_worktree
_REAL_REMOVE = audit_runner._remove_execution_worktree


def _real_worktree_helpers():
    """Context manager re-enabling the real execution-worktree helpers."""
    from contextlib import ExitStack

    stack = ExitStack()
    stack.enter_context(mock.patch.object(
        audit_runner, "_create_execution_worktree", _REAL_CREATE,
    ))
    stack.enter_context(mock.patch.object(
        audit_runner, "_remove_execution_worktree", _REAL_REMOVE,
    ))
    return stack


def _git_runner(cwd: Path):
    """A real-git runner executing every command inside *cwd* (hermetic env)."""
    def _run(cmd):
        return subprocess.run(
            list(cmd), cwd=str(cwd), check=False, text=True,
            capture_output=True, env=fixture_git_env(),
        )
    return _run


def _make_ctx(owning_root: Path, *, issue_id: str) -> audit_runner._AuditContext:
    return audit_runner._AuditContext(
        issue_id=issue_id, persist=False, timeout=None, parent_timeout=None,
        pi_bin="pi", model=None, model_source="local",
        runner=_git_runner(owning_root), json_mode=False, debug_log=None,
        force=True, worklog_dir=None, batch_phase2=False, green_run=None,
        audit_children=False, max_child_audits=None, run_tests=False,
        owning_root=str(owning_root), description="", work_item={},
    )


# ---------------------------------------------------------------------------
# F3 execution worktree
# ---------------------------------------------------------------------------


class TestExecutionWorktreeVendoredDependency:
    def test_vendored_dependency_resolves_inside_execution_worktree(self, tmp_path):
        scenario = build_vendored_node_modules_scenario(tmp_path)
        with _real_worktree_helpers():
            worktree, evidence = audit_runner._create_execution_worktree(
                scenario.host, _git_runner(scenario.host), scenario.issue_id,
            )
        try:
            assert worktree is not None, evidence
            # Root node_modules linked from the populated checkout.
            assert (worktree / "node_modules").is_symlink()
            # Vendored dependency resolves from inside the worktree.
            dep = worktree / scenario.dependency_rel
            assert dep.exists(), evidence
            assert (dep / "package.json").is_file()
            assert "vendored node_modules" in evidence or "nested node_modules" in evidence
        finally:
            with _real_worktree_helpers():
                audit_runner._remove_execution_worktree(
                    scenario.host, _git_runner(scenario.host),
                    str(worktree) if worktree else None,
                )


# ---------------------------------------------------------------------------
# Merge-gate integration worktree
# ---------------------------------------------------------------------------


class TestIntegrationWorktreeVendoredDependency:
    def test_vendored_dependency_resolves_at_suite_time(self, tmp_path):
        """The merge-gate suite runs with the vendored dependency resolvable.

        The integration worktree is removed in ``_integrate_into_dev``'s
        ``finally``, so the suite runner seam captures the resolution *during*
        the run (the exact moment a real suite would import the package).
        """
        scenario = build_vendored_node_modules_scenario(tmp_path)
        ctx = _make_ctx(scenario.host, issue_id=scenario.issue_id)
        observed: dict = {}

        def fake_run_suite(profile, *, cwd, use_cache):
            dep = Path(cwd) / scenario.dependency_rel
            observed["dep_exists"] = dep.exists()
            observed["package_json"] = (dep / "package.json").is_file()
            observed["root_node_modules"] = (Path(cwd) / "node_modules").exists()
            return {
                "success": True, "returncode": 0, "failures": [],
                "stdout": "1 passed", "stderr": "",
            }

        with mock.patch(
            "test.scripts.run_tests.run_suite", side_effect=fake_run_suite,
        ):
            ok, evidence = audit_runner._integrate_into_dev(
                ctx, [], scenario.feature_branch,
            )

        assert ok is True, evidence
        assert observed["dep_exists"] is True, evidence
        assert observed["package_json"] is True, evidence
        assert observed["root_node_modules"] is True, evidence


# ---------------------------------------------------------------------------
# Infrastructure suppression, end-to-end at the record level
# ---------------------------------------------------------------------------


class TestInfrastructureSuppressionWithFixture:
    def test_missing_vendored_dependency_is_not_triaged(self, monkeypatch, tmp_path):
        scenario = build_vendored_node_modules_scenario(
            tmp_path, issue_id="WL-VENDORED-SUPPRESS",
        )
        worktree = scenario.host / ".worklog" / "worktrees" / "audit-exec-test"
        importer = worktree / scenario.package_rel / "index.js"
        importer.parent.mkdir(parents=True)
        importer.write_text("// importer\n", encoding="utf-8")

        failure = {
            "test_name": "tests/test_smoke.py::test_smoke",
            "stdout_excerpt": (
                "Cannot find package "
                f"'{scenario.dependency}' imported from {importer}"
            ),
            "stack_trace": str(importer),
            "suite_command": "pytest -q",
        }

        monkeypatch.setattr(
            audit_runner, "full_suite_commands", lambda root: ["pytest -q"]
        )
        monkeypatch.setattr(
            audit_runner, "suite_timeout_per_command", lambda root: 60
        )
        monkeypatch.setattr(
            audit_runner, "run_cached",
            lambda command, **kwargs: {
                "stdout": "1 failed", "stderr": "", "exit_code": 1,
                "command": command, "git_state": "", "cached": False,
                "state_changed_during_run": None,
            },
        )
        monkeypatch.setattr(
            audit_runner, "parse_failures",
            lambda command, output: [dict(failure)],
        )

        triage_calls = []
        import triage.scripts.check_or_create as check_or_create_module

        monkeypatch.setattr(
            check_or_create_module, "check_or_create",
            lambda payload: triage_calls.append(payload) or {"created": True},
        )

        result = audit_runner._run_tests_via_test_skill(
            str(worktree), mirror_to=str(scenario.host),
        )

        assert result["success"] is False
        assert result["triaged"] == []
        assert triage_calls == [], "infrastructure failure must not mutate the worklog"
        assert len(result["suppressed_infrastructure"]) == 1
        assert (
            result["suppressed_infrastructure"][0]["notice_code"]
            == INFRA_NOTICE_CODE
        )
