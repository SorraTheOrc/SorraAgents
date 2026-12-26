
# <!-- REFACTOR-SA-0MY4BFJSM0080S02
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
"""SA-0MWO59J9T002IQ63: the F3 execution worktree follows the code root.

For a cross-repo audit (``issue <id> --code-root <CODE_REPO>``) the execution
worktree is a worktree of the **code** repository, so it must be hosted under
that repository's ``.worklog/worktrees`` — hosting it under the worklog owner
puts it inside the *other* project's checkout, where any test that resolves
the repository root or the worklog by walking up from its cwd resolves the
wrong project and fails.

Observed incident (2026-11-19, ``CUR-0MWIBGLIL00774EU``): the suite run from
``games_curator/.worklog/worktrees/audit-exec-CUR-…`` failed
``skill/shared/tests/test_resolve_repo_root.py::…test_framework_root_resolves_to_main_checkout_here``
and ``tests/test_timing_integration.py::…test_render_report_emits_timing_on_stderr``
(``render_report.py`` resolved ``games_curator``'s worklog and reported
``Work item not found``). Both pass in a ``SorraAgents``-nested worktree.
"""
from __future__ import annotations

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

# Capture the real helpers before the package-wide autouse fixture neutralises
# them (``skill/audit/tests/conftest.py::_neutralise_execution_worktree_git``),
# so this module can exercise the real worktree-creation logic.
_REAL_CREATE = audit_runner._create_execution_worktree
_REAL_REMOVE = audit_runner._remove_execution_worktree


@pytest.fixture(autouse=True)
def _use_real_worktree_helpers():
    """Re-enable the real execution-worktree helpers for this module."""
    with (
        mock.patch.object(
            audit_runner, "_create_execution_worktree", _REAL_CREATE,
        ),
        mock.patch.object(
            audit_runner, "_remove_execution_worktree", _REAL_REMOVE,
        ),
    ):
        yield

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ok(stdout: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=0, stdout=stdout, stderr="")


def _fake_git_runner(calls: list[list[str]]):
    """A runner that simulates ``git worktree add`` (creates the directory).

    ``origin/dev`` resolves to a real 40-char sha so the creation guard is
    satisfied, and ``git worktree add --detach <path>`` materialises the path
    with a ``.git`` file — exactly what the caller checks before accepting the
    worktree as the execution base.
    """

    def runner(cmd):
        calls.append(list(cmd))
        if cmd[:3] == ["git", "fetch", "origin"]:
            return _ok("")
        if cmd[:2] == ["git", "rev-parse"] and "--verify" in cmd:
            return _ok("a" * 40 + "\n")
        if cmd[:4] == ["git", "worktree", "add", "--detach"]:
            target = Path(cmd[4])
            target.mkdir(parents=True, exist_ok=True)
            (target / ".git").write_text("gitdir: /nowhere\n")
            return _ok("")
        return _ok("")

    return runner


# ---------------------------------------------------------------------------
# 1. Host-root resolution (AC1 / AC3)
# ---------------------------------------------------------------------------

class TestExecutionWorktreeHost:
    def test_code_root_hosts_the_execution_worktree(self):
        """AC1: a supplied code root is the host root."""
        assert audit_runner._execution_worktree_host(
            "/projects/code-repo", Path("/projects/worklog-owner"),
        ) == Path("/projects/code-repo")

    def test_owning_root_hosts_the_execution_worktree_by_default(self):
        """AC3: with no code root the owning root is the host root — the
        same-repo behaviour is unchanged."""
        owning = Path("/projects/worklog-owner")
        assert audit_runner._execution_worktree_host(None, owning) == owning
        assert audit_runner._execution_worktree_host("", owning) == owning


# ---------------------------------------------------------------------------
# 2. Worktree creation follows the host root (AC1 / AC2)
# ---------------------------------------------------------------------------

class TestCreateExecutionWorktree:
    def test_cross_repo_worktree_is_created_under_the_code_root(self, tmp_path):
        """AC1/AC2: with a code root the worktree path is
        ``<code-root>/.worklog/worktrees/audit-exec-<id>`` — never under the
        worklog owner — so repo-root/worklog resolution inside the suite
        reaches the code repository."""
        owning_root = tmp_path / "worklog-owner"
        code_root = tmp_path / "code-repo"
        owning_root.mkdir()
        code_root.mkdir()
        calls: list[list[str]] = []

        with mock.patch.object(
            audit_runner, "_ensure_worktree_submodules",
            return_value=True,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root, _fake_git_runner(calls), "OSL-1",
                code_root=code_root,
            )

        assert path is not None, evidence
        expected = code_root / ".worklog" / "worktrees" / "audit-exec-OSL-1"
        assert path == expected
        assert not str(path).startswith(str(owning_root)), (
            "the execution worktree must not be hosted inside the worklog "
            f"owner (got {path})"
        )
        # The worktree is registered with git at that path.
        add_calls = [c for c in calls if c[:4] ==
                     ["git", "worktree", "add", "--detach"]]
        assert add_calls and add_calls[0][4] == str(expected)

    def test_same_repo_worktree_path_is_unchanged(self, tmp_path):
        """AC3: without a code root the worktree stays under the owning root
        (byte-identical to the pre-change behaviour)."""
        owning_root = tmp_path / "worklog-owner"
        owning_root.mkdir()
        calls: list[list[str]] = []

        with mock.patch.object(
            audit_runner, "_ensure_worktree_submodules",
            return_value=True,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root, _fake_git_runner(calls), "OSL-2",
            )

        assert path == (
            owning_root / ".worklog" / "worktrees" / "audit-exec-OSL-2"
        ), evidence

    def test_node_modules_symlink_comes_from_the_host_root(self, tmp_path):
        """AC1: the shared ``node_modules`` symlink is taken from the host
        root (the code repo for a cross-repo audit), never the other
        project's install."""
        owning_root = tmp_path / "worklog-owner"
        code_root = tmp_path / "code-repo"
        owning_root.mkdir()
        (code_root / "node_modules").mkdir(parents=True)
        calls: list[list[str]] = []

        with mock.patch.object(
            audit_runner, "_ensure_worktree_submodules",
            return_value=True,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root, _fake_git_runner(calls), "OSL-3",
                code_root=code_root,
            )

        assert path is not None, evidence
        link = path / "node_modules"
        assert link.is_symlink(), evidence
        assert Path(link).resolve() == (code_root / "node_modules").resolve()


# ---------------------------------------------------------------------------
# 3. Cleanup still removes the worktree (AC4)
# ---------------------------------------------------------------------------

class TestRemoveExecutionWorktree:
    def test_remove_issues_git_worktree_remove(self, tmp_path):
        """AC4: the execution worktree is removed after the run regardless of
        which root hosted it."""
        calls: list[list[str]] = []
        worktree = tmp_path / "code-repo" / ".worklog" / "worktrees" / "audit-exec-OSL-4"

        def runner(cmd):
            calls.append(list(cmd))
            return _ok("")

        audit_runner._remove_execution_worktree(
            tmp_path / "code-repo", runner, str(worktree),
        )

        assert ["git", "worktree", "remove", "--force", str(worktree)] in calls

    def test_remove_is_a_noop_without_a_worktree(self, tmp_path):
        calls: list[list[str]] = []
        audit_runner._remove_execution_worktree(
            tmp_path, lambda cmd: calls.append(list(cmd)), "",
        )
        assert calls == []

    def test_remove_failure_is_logged_and_fail_open(self, tmp_path, capsys):
        """S110 (SA-0MWQKFSUR0041FXV): a failing cleanup is reported on stderr
        rather than silently swallowed, and never aborts the audit."""
        worktree = tmp_path / ".worklog" / "worktrees" / "audit-exec-OSL-5"

        def runner(cmd):
            raise RuntimeError("git worktree remove exploded")

        audit_runner._remove_execution_worktree(tmp_path, runner, str(worktree))

        err = capsys.readouterr().err
        assert "Execution worktree cleanup failed" in err
        assert str(worktree) in err
        assert "git worktree remove exploded" in err


# ---------------------------------------------------------------------------
# 4. Submodule dependency links (RISE-0MX5MG7A7007FILH)
#
# The execution worktree mirrors `implement.py start`: it links each checked
# out submodule's node_modules (tce-the-rising's `core/node_modules`) from the
# host checkout. Without it a checkout-relative rot-check (the expected-dirty
# declaration test asserting every ignoreDirtyPaths entry exists) fails in the
# audit worktree while the bootstrapped implement worktree is green — triage
# then files a spurious `test-failure` child that blocks the audited item.
# ---------------------------------------------------------------------------

def _gitmodules(worktree: Path, *paths: str) -> None:
    """Write a `.gitmodules` declaring *paths* (git's own file format)."""
    body = "".join(
        f'[submodule "{path}"]\n\tpath = {path}\n\turl = /nowhere/{path}\n'
        for path in paths
    )
    (worktree / ".gitmodules").write_text(body, encoding="utf-8")


def _checkout_submodule(worktree: Path, path: str) -> None:
    """Pretend `git submodule update --init` populated *path*."""
    directory = worktree / path
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")


class TestSubmoduleNodeModulesLink:
    def test_execution_worktree_links_core_node_modules_from_the_host(
        self, tmp_path,
    ):
        """AC1/AC2: the rot-check's `core/node_modules` exists in the audit
        worktree, linked from the host checkout."""
        owning_root = tmp_path / "worklog-owner"
        code_root = tmp_path / "code-repo"
        owning_root.mkdir()
        (code_root / "core" / "node_modules").mkdir(parents=True)

        def init_submodules(worktree: Path) -> bool:
            _gitmodules(worktree, "core")
            _checkout_submodule(worktree, "core")
            return True

        with mock.patch.object(
            audit_runner, "_ensure_worktree_submodules",
            side_effect=init_submodules,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root, _fake_git_runner([]), "RISE-1", code_root=code_root,
            )

        assert path is not None, evidence
        link = path / "core" / "node_modules"
        assert link.is_symlink(), evidence
        assert Path(link).resolve() == (
            code_root / "core" / "node_modules"
        ).resolve()
        assert (
            "submodule node_modules symlinked into worktree: core/node_modules"
            in evidence
        )

    def test_missing_host_submodule_node_modules_is_a_noop(self, tmp_path):
        """AC2: a host checkout without `core/node_modules` gets no symlink."""
        owning_root = tmp_path / "worklog-owner"
        owning_root.mkdir()

        def init_submodules(worktree: Path) -> bool:
            _gitmodules(worktree, "core")
            _checkout_submodule(worktree, "core")
            return True

        with mock.patch.object(
            audit_runner, "_ensure_worktree_submodules",
            side_effect=init_submodules,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root, _fake_git_runner([]), "RISE-2",
            )

        assert path is not None, evidence
        assert not (path / "core" / "node_modules").exists()
        assert "submodule node_modules symlinked" not in evidence

    def test_existing_worktree_entry_is_never_overwritten(self, tmp_path):
        """AC2: a `core/node_modules` already present in the worktree (a real
        install the caller created) is preserved."""
        owning_root = tmp_path / "worklog-owner"
        owning_root.mkdir()
        (owning_root / "core" / "node_modules").mkdir(parents=True)

        def init_submodules(worktree: Path) -> bool:
            _gitmodules(worktree, "core")
            _checkout_submodule(worktree, "core")
            existing = worktree / "core" / "node_modules"
            existing.mkdir()
            (existing / "marker").write_text("real\n", encoding="utf-8")
            return True

        with mock.patch.object(
            audit_runner, "_ensure_worktree_submodules",
            side_effect=init_submodules,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root, _fake_git_runner([]), "RISE-3",
            )

        assert path is not None, evidence
        existing = path / "core" / "node_modules"
        assert not existing.is_symlink(), evidence
        assert (existing / "marker").read_text(encoding="utf-8") == "real\n"

    def test_uninitialised_submodule_is_skipped(self, tmp_path):
        """AC2: never fabricate a link inside an empty gitlink (the ordering
        hazard that blocks `git submodule update --init`)."""
        owning_root = tmp_path / "worklog-owner"
        owning_root.mkdir()
        (owning_root / "core" / "node_modules").mkdir(parents=True)
        (owning_root / ".gitmodules").write_text(
            '[submodule "core"]\n\tpath = core\n\turl = /nowhere/core\n',
            encoding="utf-8",
        )

        evidence = audit_runner._link_submodule_node_modules(
            owning_root, owning_root,
        )

        assert evidence == []

    def test_declared_paths_ignore_absolute_and_escaping_entries(self, tmp_path):
        """AC2: `.gitmodules` entries outside the repository are ignored — a
        protective filter, never a path-construction hazard."""
        (tmp_path / ".gitmodules").write_text(
            '[submodule "ok"]\n\tpath = core\n'
            '[submodule "abs"]\n\tpath = /etc\n'
            '[submodule "up"]\n\tpath = ../elsewhere\n',
            encoding="utf-8",
        )

        assert audit_runner._declared_submodule_paths(tmp_path) == ["core"]

    def test_missing_gitmodules_declares_no_paths(self, tmp_path):
        """AC2: a repo without submodules is unaffected."""
        assert audit_runner._declared_submodule_paths(tmp_path) == []


# ---------------------------------------------------------------------------
# 5. Pre-flight validation of the execution worktree (SA-0MWZAU93A0076S3D)
#
# In the 2026-11-27 audit run the F3 suite executed against an
# ``audit-exec-*`` worktree that was missing/only partially populated: pytest
# imported its ``tests/`` but could not import the package under test, and
# that execution-environment failure was triaged as a real product failure.
# ``_validate_execution_worktree`` is the pre-flight gate: a broken worktree
# aborts F3 (no tests, no triage) and fails open to the partial verdict.
# ---------------------------------------------------------------------------

class TestValidateExecutionWorktree:
    """Each failed check is detected and reported (AC1/AC4)."""

    @staticmethod
    def _ls_files_runner(stdout: str, returncode: int = 0):
        def runner(cmd):
            return SimpleNamespace(
                returncode=returncode, stdout=stdout, stderr="",
            )
        return runner

    def test_missing_path_is_rejected(self, tmp_path):
        """AC4: a non-existent worktree path fails validation."""
        missing = tmp_path / ".worklog" / "worktrees" / "audit-exec-WL-1"
        ok, diagnostic = audit_runner._validate_execution_worktree(missing)
        assert ok is False
        assert str(missing) in diagnostic
        assert "missing" in diagnostic.lower()

    def test_missing_git_file_is_rejected(self, tmp_path):
        """AC4: a directory without its ``.git`` file is not a worktree."""
        path = tmp_path / "audit-exec-WL-2"
        path.mkdir()
        ok, diagnostic = audit_runner._validate_execution_worktree(path)
        assert ok is False
        assert ".git" in diagnostic
        assert str(path) in diagnostic

    def test_empty_tracked_tree_is_rejected(self, tmp_path):
        """AC4: a registered-but-unpopulated worktree is detected."""
        path = tmp_path / "audit-exec-WL-3"
        path.mkdir()
        (path / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
        ok, diagnostic = audit_runner._validate_execution_worktree(
            path, runner=self._ls_files_runner(""),
        )
        assert ok is False
        assert "tracked" in diagnostic.lower()
        assert str(path) in diagnostic

    def test_unresolvable_suite_command_is_rejected(self, tmp_path, monkeypatch):
        """AC4: a repo whose suite cannot be resolved aborts F3 — today that
        run would execute zero commands and (pre-fix) still triage."""
        path = tmp_path / "audit-exec-WL-4"
        path.mkdir()
        (path / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
        monkeypatch.setattr(
            audit_runner, "full_suite_commands", lambda root: [],
        )
        ok, diagnostic = audit_runner._validate_execution_worktree(
            path, runner=self._ls_files_runner("tests/test_x.py\n"),
        )
        assert ok is False
        assert "suite" in diagnostic.lower()
        assert str(path) in diagnostic

    def test_valid_worktree_passes_without_a_diagnostic(self, tmp_path, monkeypatch):
        """AC2: a populated worktree with a resolvable suite proceeds."""
        path = tmp_path / "audit-exec-WL-5"
        path.mkdir()
        (path / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
        monkeypatch.setattr(
            audit_runner, "full_suite_commands",
            lambda root: ["pytest -q -r a --disable-warnings"],
        )
        ok, diagnostic = audit_runner._validate_execution_worktree(
            path, runner=self._ls_files_runner("src/main.py\ntests/test_x.py\n"),
        )
        assert ok is True
        assert diagnostic == ""

    def test_git_probe_failure_is_fail_open(self, tmp_path):
        """A failing ``git ls-files`` probe is a diagnostic, never a crash."""
        path = tmp_path / "audit-exec-WL-6"
        path.mkdir()
        (path / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")
        ok, diagnostic = audit_runner._validate_execution_worktree(
            path, runner=self._ls_files_runner("", returncode=128),
        )
        assert ok is False
        assert "probe" in diagnostic.lower()

    def test_suite_resolution_error_is_fail_open(self, tmp_path, monkeypatch):
        """A raising suite resolver is a diagnostic, never a crash."""
        path = tmp_path / "audit-exec-WL-7"
        path.mkdir()
        (path / ".git").write_text("gitdir: /nowhere\n", encoding="utf-8")

        def boom(root):
            raise RuntimeError("suite resolution exploded")

        monkeypatch.setattr(audit_runner, "full_suite_commands", boom)
        ok, diagnostic = audit_runner._validate_execution_worktree(
            path, runner=self._ls_files_runner("tracked\n"),
        )
        assert ok is False
        assert "suite" in diagnostic.lower()
        assert "exploded" in diagnostic


class TestPhaseGateWorktreeValidation:
    """``_phase_gate`` validates before F3 and fails open on a broken tree."""

    @staticmethod
    def _ctx(tmp_path: Path, *, run_tests: bool = True) -> audit_runner._AuditContext:
        ctx = audit_runner._AuditContext(
            issue_id="WL-WTVAL", persist=False, timeout=None,
            parent_timeout=None, pi_bin="pi", model=None, model_source="local",
            runner=lambda cmd: _ok(""),
            json_mode=False, debug_log=None, force=True, worklog_dir=None,
            batch_phase2=False, green_run=None, audit_children=False,
            max_child_audits=None, run_tests=run_tests,
            owning_root=str(tmp_path), description="", work_item={},
        )
        ctx.per_audit_project_root = str(tmp_path)
        return ctx

    def _phase_gate(self, ctx, owning: Path, create_result):
        with (
            mock.patch.object(
                audit_runner, "_verify_launch_context", return_value=None,
            ),
            mock.patch.object(
                audit_runner, "_resolve_owning_project_root",
                return_value=owning,
            ),
            mock.patch.object(
                audit_runner, "TARGET_PROJECT_ROOT", owning,
            ),
            mock.patch.object(
                audit_runner, "_launch_checkout_divergence",
                return_value=(False, [], ""),
            ),
            mock.patch.object(
                audit_runner, "_create_execution_worktree",
                return_value=create_result,
            ),
            mock.patch.object(
                audit_runner, "_auto_green_run_outcome",
                return_value=(
                    None, None, audit_runner._FULL_SUITE_CACHE_MISS,
                ),
            ),
            mock.patch.object(
                audit_runner, "_run_tests_via_test_skill",
            ) as run_mock,
            mock.patch.object(
                audit_runner, "_write_audit_state_file",
                return_value=str(owning / "state.json"),
            ),
            mock.patch.object(
                audit_runner, "_run_wl",
                return_value={"workItem": {"status": "open", "stage": "open"}},
            ),
            mock.patch.object(
                audit_runner, "_check_audit_freshness", return_value=None,
            ),
        ):
            rc = audit_runner._phase_gate(ctx)
        return rc, run_mock

    def test_broken_worktree_skips_f3_and_records_the_diagnostic(self, tmp_path):
        """AC1/AC3: no suite execution, no triage, diagnostic in evidence,
        partial verdict path (``None`` = continue) and the path is retained
        for teardown."""
        broken = tmp_path / ".worklog" / "worktrees" / "audit-exec-WL-WTVAL"
        broken.mkdir(parents=True)  # registered path, but no .git → partial
        ctx = self._ctx(tmp_path)

        rc, run_mock = self._phase_gate(
            ctx, tmp_path, (broken, f"execution worktree created at {broken}"),
        )

        assert rc is None, "a validation failure must fail open, never abort"
        run_mock.assert_not_called()
        assert ctx.execution_worktree == str(broken), (
            "the created path must be retained so teardown still removes it"
        )
        assert "Execution worktree validation failed" in ctx.merge_gate_evidence
        assert str(broken) in ctx.merge_gate_evidence
        assert ".git" in ctx.merge_gate_evidence

    def test_broken_worktree_falls_back_for_other_execution_consumers(
        self, tmp_path,
    ):
        """AC3: an invalid worktree is not used as the execution base; other
        consumers resolve the per-audit root (fail-open)."""
        broken = tmp_path / ".worklog" / "worktrees" / "audit-exec-WL-WTVAL"
        broken.mkdir(parents=True)
        ctx = self._ctx(tmp_path)

        self._phase_gate(ctx, tmp_path, (broken, "created"))

        assert ctx.execution_root == tmp_path


# ---------------------------------------------------------------------------
# 6. Teardown on every exit path (SA-0MWZAUB14008EOZQ)
#
# The F3 execution worktree must never leak: teardown runs on the success,
# red-suite, validation-abort and abort-signal paths, and a residual
# ``audit-exec-<id>`` registration (a crashed ``worktree add`` or an earlier
# run's leak) is swept so ``git worktree list`` is clean afterwards.
# ---------------------------------------------------------------------------

class TestTeardownEveryExitPath:
    """``_remove_execution_worktree`` removes known + residual worktrees."""

    @staticmethod
    def _recording_runner(calls: list[list[str]]):
        def runner(cmd):
            calls.append(list(cmd))
            return _ok("")
        return runner

    def test_empty_path_with_issue_id_sweeps_residual_registration(self, tmp_path):
        """A creation/validation failure (no retained path) still removes the
        canonical ``audit-exec-<id>`` registration and prunes (AC4)."""
        calls: list[list[str]] = []
        audit_runner._remove_execution_worktree(
            tmp_path, self._recording_runner(calls), "",
            issue_id="WL-LEAK",
        )
        canonical = (
            tmp_path / ".worklog" / "worktrees" / "audit-exec-WL-LEAK"
        )
        assert ["git", "worktree", "remove", "--force", str(canonical)] in calls
        assert ["git", "worktree", "prune"] in calls

    def test_known_path_and_issue_id_both_removed_then_pruned(self, tmp_path):
        """The known path and the residual canonical path are both removed."""
        calls: list[list[str]] = []
        known = tmp_path / "elsewhere" / "audit-exec-WL-LEAK2"
        audit_runner._remove_execution_worktree(
            tmp_path, self._recording_runner(calls), str(known),
            issue_id="WL-LEAK2",
        )
        canonical = (
            tmp_path / ".worklog" / "worktrees" / "audit-exec-WL-LEAK2"
        )
        assert ["git", "worktree", "remove", "--force", str(known)] in calls
        assert ["git", "worktree", "remove", "--force", str(canonical)] in calls
        # prune runs last, so `git worktree list` is clean.
        assert calls[-1] == ["git", "worktree", "prune"]

    def test_cleanup_active_execution_worktree_uses_the_published_context(
        self, tmp_path, monkeypatch,
    ):
        """The signal-path helper removes the worktree recorded by
        ``_phase_gate`` (AC4: abort-signal path)."""
        calls: list[list[str]] = []
        worktree = tmp_path / ".worklog" / "worktrees" / "audit-exec-WL-SIG"
        monkeypatch.setattr(
            audit_runner, "_ACTIVE_EXECUTION_WORKTREE",
            {
                "host_root": str(tmp_path),
                "runner": self._recording_runner(calls),
                "path": str(worktree),
                "issue_id": "WL-SIG",
            },
        )
        audit_runner._cleanup_active_execution_worktree()
        assert ["git", "worktree", "remove", "--force", str(worktree)] in calls
        assert ["git", "worktree", "prune"] in calls

    def test_cleanup_active_execution_worktree_is_a_noop_without_context(
        self, monkeypatch,
    ):
        monkeypatch.setattr(
            audit_runner, "_ACTIVE_EXECUTION_WORKTREE", None,
        )
        # Must never raise (the signal handler relies on it).
        audit_runner._cleanup_active_execution_worktree()


class TestAbortSignalTeardown:
    """The SIGTERM/SIGINT handler removes the execution worktree before it
    re-raises and terminates (SIGTERM skips ``finally``)."""

    def test_abort_handler_invokes_the_worktree_cleanup(self, monkeypatch):
        registered: dict = {}

        def fake_signal(sig, handler):
            registered[sig] = handler

        killed: list = []
        cleanup_calls: list = []
        monkeypatch.setattr(audit_runner.signal, "signal", fake_signal)
        monkeypatch.setattr(
            audit_runner.os, "kill", lambda pid, sig: killed.append(sig),
        )
        monkeypatch.setattr(
            audit_runner, "_restore_work_item_status", lambda *a, **k: 0,
        )
        monkeypatch.setattr(
            audit_runner, "_remove_audit_state_file", lambda *a, **k: None,
        )

        audit_runner._register_abort_signal_handlers(
            "WL-ABORT", "open", "intake_complete", "/tmp/state.json",
            execution_worktree_cleanup=lambda: cleanup_calls.append(True),
        )
        handler = registered[audit_runner.signal.SIGTERM]
        handler(audit_runner.signal.SIGTERM, None)

        assert cleanup_calls == [True], (
            "the abort-signal path must remove the execution worktree"
        )
        assert killed, "the handler must re-raise the signal to terminate"

    def test_abort_handler_swallows_a_cleanup_failure(self, monkeypatch):
        registered: dict = {}

        def fake_signal(sig, handler):
            registered[sig] = handler

        monkeypatch.setattr(audit_runner.signal, "signal", fake_signal)
        monkeypatch.setattr(audit_runner.os, "kill", lambda pid, sig: None)
        monkeypatch.setattr(
            audit_runner, "_restore_work_item_status", lambda *a, **k: 0,
        )
        monkeypatch.setattr(
            audit_runner, "_remove_audit_state_file", lambda *a, **k: None,
        )

        def boom():
            raise RuntimeError("cleanup exploded")

        audit_runner._register_abort_signal_handlers(
            "WL-ABORT", "open", "intake_complete", "/tmp/state.json",
            execution_worktree_cleanup=boom,
        )
        # A failing cleanup must never stop the handler re-raising.
        handler = registered[audit_runner.signal.SIGTERM]
        handler(audit_runner.signal.SIGTERM, None)


class TestPhaseGatePublishesCleanupContext:
    """``_phase_gate`` publishes the cleanup context before F3 runs."""

    def test_phase_gate_records_the_worktree_for_signal_cleanup(
        self, tmp_path, monkeypatch,
    ):
        ctx = audit_runner._AuditContext(
            issue_id="WL-SIG2", persist=False, timeout=None,
            parent_timeout=None, pi_bin="pi", model=None, model_source="local",
            runner=lambda cmd: _ok(""), json_mode=False, debug_log=None,
            force=True, worklog_dir=None, batch_phase2=False, green_run=None,
            audit_children=False, max_child_audits=None, run_tests=True,
            owning_root=str(tmp_path), description="", work_item={},
        )
        ctx.per_audit_project_root = str(tmp_path)
        broken = tmp_path / ".worklog" / "worktrees" / "audit-exec-WL-SIG2"
        broken.mkdir(parents=True)
        monkeypatch.setattr(
            audit_runner, "_ACTIVE_EXECUTION_WORKTREE", None,
        )
        with (
            mock.patch.object(
                audit_runner, "_verify_launch_context", return_value=None,
            ),
            mock.patch.object(
                audit_runner, "_resolve_owning_project_root",
                return_value=tmp_path,
            ),
            mock.patch.object(
                audit_runner, "TARGET_PROJECT_ROOT", tmp_path,
            ),
            mock.patch.object(
                audit_runner, "_launch_checkout_divergence",
                return_value=(False, [], ""),
            ),
            mock.patch.object(
                audit_runner, "_create_execution_worktree",
                return_value=(broken, "created"),
            ),
            mock.patch.object(
                audit_runner, "_auto_green_run_outcome",
                return_value=(
                    None, None, audit_runner._FULL_SUITE_CACHE_EMPTY,
                ),
            ),
            mock.patch.object(
                audit_runner, "_write_audit_state_file",
                return_value=str(tmp_path / "state.json"),
            ),
            mock.patch.object(
                audit_runner, "_run_wl",
                return_value={"workItem": {"status": "open", "stage": "open"}},
            ),
            mock.patch.object(
                audit_runner, "_check_audit_freshness", return_value=None,
            ),
        ):
            try:
                audit_runner._phase_gate(ctx)
                recorded = audit_runner._ACTIVE_EXECUTION_WORKTREE
            finally:
                monkeypatch.setattr(
                    audit_runner, "_ACTIVE_EXECUTION_WORKTREE", None,
                )

        assert recorded is not None
        assert recorded["path"] == str(broken)
        assert recorded["issue_id"] == "WL-SIG2"
        assert recorded["host_root"] == str(tmp_path)


# ---------------------------------------------------------------------------
# 7. End-to-end residual sweep from a real ``git worktree list``
#    (SA-0MWZAU4LS007OPSQ, parent AC4)
#
# The unit tests above mock the runner. This one uses real git (the shared
# ``git_sandbox`` fixture) to prove the property the parent AC actually cares
# about: after a crashed run leaves an ``audit-exec-<id>`` *registration* with
# no working directory, teardown leaves no such entry in ``git worktree list``.
# ---------------------------------------------------------------------------

class TestResidualSweepRealGit:
    def test_crashed_registration_is_pruned_from_git_worktree_list(self, tmp_path):
        import shutil
        import subprocess

        from audit.tests.fixtures.contaminated_launch import (
            build_contaminated_launch_scenario,
        )
        from shared.git_sandbox import fixture_git_env

        scenario = build_contaminated_launch_scenario(tmp_path / "scenario")
        owning = scenario.dirty

        def real_git_runner(cmd):
            proc = subprocess.run(
                list(cmd), cwd=str(owning), check=False, text=True,
                capture_output=True, env=fixture_git_env(),
            )
            return SimpleNamespace(
                returncode=proc.returncode,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )

        issue_id = "WL-LEAK-RESIDUAL"
        worktree, evidence = audit_runner._create_execution_worktree(
            owning, real_git_runner, issue_id,
        )
        assert worktree is not None, evidence

        # Simulate a crashed/interrupted run: the working directory vanishes
        # (SIGKILL skips ``finally``) but git's registration remains.
        shutil.rmtree(worktree)
        assert not worktree.exists()

        # Teardown runs with no retained path but the item id: the canonical
        # registration is swept and ``git worktree prune`` clears it.
        audit_runner._remove_execution_worktree(
            owning, real_git_runner, "", issue_id=issue_id,
        )

        listing = real_git_runner(["git", "worktree", "list", "--porcelain"])
        assert f"audit-exec-{issue_id}" not in listing.stdout, (
            "a residual audit-exec-* registration leaked into git worktree list"
        )


# ---------------------------------------------------------------------------
# 8. Declaration-driven materialisation of expected-dirty paths
#    (SA-0MX4LVB230070OVN — test-first child of epic SA-0MX4KM3UH009QG5N)
#
# The audited commit's own ``ignoreDirtyPaths`` declaration — carried by the
# worktree's ``.pi/skills_extensions/implement/extension.json``, never the
# host's — must be materialised into the execution worktree by the shared
# helper ``shared.worktree_deps.materialise_expected_dirty_paths``, ordered
# after submodule initialisation and before the root ``node_modules``
# symlink (a link inside a still-empty gitlink blocks
# ``git submodule update --init``, SA-0MVTOR53E003IIEQ). The helper itself is
# pinned by ``skill/shared/tests/test_expected_dirty_materialise.py``
# (SA-0MX4LV06N007FJYA); these tests pin the CALL SITE.
#
# WIRED — SA-0MX4LVFSZ000G2B9 wired the call into
# ``_create_execution_worktree``; the tracer bullets now assert the live
# contract (no xfail marker). The merge-gate counterpart lives in
# ``test_audit_runner_merge_gate.py`` (wiring sibling SA-0MX4LVKHZ007EPNW).
#
# Fixture pattern: the module's offline fake-git runner (section 2), extended
# so ``git worktree add`` also writes the declaration the audited commit
# carries — exactly what a real checkout of a declaring commit provides.
# ---------------------------------------------------------------------------

def _fake_git_runner_with_declaration(calls: list[list[str]],
                                      declared_paths: list[str]):
    """``_fake_git_runner`` variant whose worktree add also carries the
    declaration.

    A real ``git worktree add`` of a declaring commit checks out
    ``.pi/skills_extensions/implement/extension.json`` into the new worktree;
    the fake runner reproduces that so the shared helper — which reads the
    declaration from the worktree being prepared, never the host — sees the
    audited commit's declaration.
    """
    base = _fake_git_runner(calls)

    def runner(cmd):
        result = base(cmd)
        if cmd[:4] == ["git", "worktree", "add", "--detach"]:
            directory = (
                Path(cmd[4]) / ".pi" / "skills_extensions" / "implement"
            )
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "extension.json").write_text(
                json.dumps({"ignoreDirtyPaths": list(declared_paths)}),
                encoding="utf-8",
            )
        return result

    return runner


class TestExecutionWorktreeDeclaredPathMaterialisation:
    """The execution worktree materialises the audited commit's declared
    ``ignoreDirtyPaths`` from the host checkout (AC7 of the epic; parent AC3
    fail-open)."""

    def test_declared_path_is_materialised_from_the_host_root(self, tmp_path):
        """AC1/AC3: a declared path present in the host is linked into the
        execution worktree and the helper's evidence line is surfaced."""
        owning_root = tmp_path / "worklog-owner"
        owning_root.mkdir()
        (owning_root / ".llm-wiki").mkdir()
        (owning_root / ".llm-wiki" / "page.md").write_text("wiki\n")
        calls: list[list[str]] = []

        with mock.patch.object(
            audit_runner, "_ensure_worktree_submodules",
            return_value=True,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root,
                _fake_git_runner_with_declaration(calls, [".llm-wiki"]),
                "MAT-1",
            )

        assert path is not None, evidence
        link = path / ".llm-wiki"
        assert link.is_symlink(), evidence
        assert Path(link).resolve() == (owning_root / ".llm-wiki").resolve()
        assert "declared path linked: .llm-wiki" in evidence
        # Nothing was copied or installed — the host content is reachable
        # through the link only.
        assert (link / "page.md").read_text(encoding="utf-8") == "wiki\n"

    def test_materialisation_is_ordered_after_submodules_and_before_root_node_modules(
        self, tmp_path,
    ):
        """AC1 (ordering): the materialiser runs after
        ``_ensure_worktree_submodules`` and before the root
        ``node_modules`` symlink — the ordering hazard SA-0MVTOR53E003IIEQ
        guards."""
        owning_root = tmp_path / "worklog-owner"
        owning_root.mkdir()
        (owning_root / ".llm-wiki").mkdir()
        (owning_root / "node_modules").mkdir()
        (owning_root / "node_modules" / "marker").write_text("x\n")
        calls: list[list[str]] = []

        with mock.patch.object(
            audit_runner, "_ensure_worktree_submodules",
            return_value=True,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root,
                _fake_git_runner_with_declaration(calls, [".llm-wiki"]),
                "MAT-2",
            )

        assert path is not None, evidence
        lines = evidence.splitlines()
        # Assert membership first so the pre-wiring failure is a clean
        # assertion (red for the right reason), not an ``index`` ValueError.
        assert "submodules initialised in execution worktree" in lines, lines
        assert "declared path linked: .llm-wiki" in lines, lines
        assert "node_modules symlinked into worktree" in lines, lines
        idx_submodules = lines.index(
            "submodules initialised in execution worktree"
        )
        idx_linked = lines.index("declared path linked: .llm-wiki")
        idx_root_node_modules = lines.index(
            "node_modules symlinked into worktree"
        )
        assert idx_submodules < idx_linked < idx_root_node_modules, (
            f"expected submodule init < materialisation < root "
            f"node_modules symlink, got {lines}"
        )

    def test_missing_host_source_is_fail_open(self, tmp_path):
        """AC3 (parent AC3): a declared path absent from the host is
        skipped with evidence and never aborts worktree creation — the
        audit falls back to the launch checkout only on hard failure."""
        owning_root = tmp_path / "worklog-owner"
        owning_root.mkdir()
        calls: list[list[str]] = []

        with mock.patch.object(
            audit_runner, "_ensure_worktree_submodules",
            return_value=True,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root,
                _fake_git_runner_with_declaration(calls, [".llm-wiki"]),
                "MAT-3",
            )

        assert path is not None, evidence
        assert not (path / ".llm-wiki").exists()
        assert "declared path skipped: .llm-wiki (absent in host)" in evidence

    def test_no_declaration_yields_nothing_to_materialise_evidence(self, tmp_path):
        """AC3: a repo without the declaration is a no-op that still
        surfaces the helper's ``nothing to materialise`` evidence line."""
        from shared.worktree_deps import NO_DECLARATION_EVIDENCE

        owning_root = tmp_path / "worklog-owner"
        owning_root.mkdir()
        calls: list[list[str]] = []

        with mock.patch.object(
            audit_runner, "_ensure_worktree_submodules",
            return_value=True,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root, _fake_git_runner(calls), "MAT-4",
            )

        assert path is not None, evidence
        assert NO_DECLARATION_EVIDENCE in evidence

    def test_a_helper_failure_never_aborts_worktree_creation(self, tmp_path):
        """AC3/AC4 (parent): even if the shared helper raised, the worktree is
        still returned — the materialiser is a bootstrap nicety, never a hard
        dependency of the F3 gate (fail-open)."""
        owning_root = tmp_path / "worklog-owner"
        owning_root.mkdir()
        (owning_root / ".llm-wiki").mkdir()
        calls: list[list[str]] = []

        with (
            mock.patch.object(
                audit_runner, "_ensure_worktree_submodules",
                return_value=True,
            ),
            mock.patch.object(
                audit_runner, "materialise_expected_dirty_paths",
                side_effect=RuntimeError("boom"),
            ) as helper,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root,
                _fake_git_runner_with_declaration(calls, [".llm-wiki"]),
                "MAT-5",
            )

        helper.assert_called_once()
        assert path is not None, evidence
        assert "boom" in evidence, evidence
        # The worktree is still usable: dependency provisioning continued.
        assert (path / ".git").exists()

    def test_no_hardcoded_submodule_paths_in_the_declaration_read(self, tmp_path):
        """AC6: the declaration is read from the worktree being prepared, so a
        path the audited commit declares (``docs/wiki``, say) is materialised
        with no ``core/node_modules``-style hardcoding anywhere."""
        owning_root = tmp_path / "worklog-owner"
        owning_root.mkdir()
        (owning_root / "docs" / "wiki").mkdir(parents=True)
        calls: list[list[str]] = []
        base = _fake_git_runner_with_declaration(calls, ["docs/wiki"])

        def runner(cmd):
            result = base(cmd)
            if cmd[:4] == ["git", "worktree", "add", "--detach"]:
                # A real checkout of a declaring commit carries the declared
                # path's parent directory in its tracked tree.
                (Path(cmd[4]) / "docs").mkdir(exist_ok=True)
            return result

        with mock.patch.object(
            audit_runner, "_ensure_worktree_submodules",
            return_value=True,
        ):
            path, evidence = audit_runner._create_execution_worktree(
                owning_root, runner, "MAT-6",
            )

        assert path is not None, evidence
        assert (path / "docs" / "wiki").is_symlink(), evidence
        assert "declared path linked: docs/wiki" in evidence
