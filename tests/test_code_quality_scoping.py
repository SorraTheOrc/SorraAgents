"""Tests for file-scoped, read-only code-quality scans (SA-0MSKB6VWU000RT58).

The audit's code-quality check must:
  - run linters only over the git changed-file list instead of the whole repo
  - never mutate files during an audit (fix=False — audits are read-only)
  - keep severity classification unchanged
  - preserve cwd-independence (scoping derives from the same git changed-file
    resolution used for the Phase 1/2 file-scope manifest)
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.tests.wl_helpers import make_stateful_runner


def _mock_result(returncode=0, stdout="", stderr=""):
    result = MagicMock(spec=subprocess.CompletedProcess)
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = stderr
    return result


class TestCodeQualityFileScoping:
    """run_code_quality / run_linters_for_project honor the files scope."""

    def test_run_code_quality_forwards_files_to_linters(self):
        """run_code_quality passes the files list through to the linter runner."""
        from code_review.scripts.code_quality import run_code_quality

        captured = {}

        def fake_linters(project_root, runner=None, fix=False, files=None):
            captured["files"] = files
            captured["fix"] = fix
            return {
                "languages": ["python"], "linters": [],
                "total_findings": 0, "findings_by_severity": {},
                "findings": [], "fixes_applied": 0,
            }

        with patch(
            "code_review.scripts.code_quality.run_linters_for_project",
            side_effect=fake_linters,
        ):
            result = run_code_quality(
                str(REPO_ROOT), runner=MagicMock(), files=["src/a.py"],
            )

        assert result["success"] is True
        assert captured["files"] == ["src/a.py"]
        assert captured["fix"] is False

    def test_run_code_quality_defaults_files_none(self):
        """Without files, the whole-project behavior is preserved (files=None)."""
        from code_review.scripts.code_quality import run_code_quality

        captured = {}

        def fake_linters(project_root, runner=None, fix=False, files=None):
            captured["files"] = files
            return {
                "languages": ["python"], "linters": [],
                "total_findings": 0, "findings_by_severity": {},
                "findings": [], "fixes_applied": 0,
            }

        with patch(
            "code_review.scripts.code_quality.run_linters_for_project",
            side_effect=fake_linters,
        ):
            run_code_quality(str(REPO_ROOT), runner=MagicMock())

        assert captured["files"] is None

    def test_run_linters_for_project_scopes_ruff_command(self):
        """run_linters_for_project passes files to run_ruff, which targets only
        the scoped files in the ruff command."""
        from code_review.scripts.linter_runner import run_linters_for_project

        commands: list[list[str]] = []

        def runner(cmd):
            commands.append(list(cmd))
            return _mock_result(returncode=0, stdout="")

        with (
            patch("code_review.scripts.linter_runner.detect_languages",
                  return_value=["python"]),
            patch("code_review.scripts.linter_runner.probe_linter",
                  return_value={"name": "ruff", "available": True}),
        ):
            run_linters_for_project(
                str(REPO_ROOT), runner=runner, files=["src/changed.py"],
            )

        ruff_cmds = [c for c in commands if c and c[0] == "ruff"]
        assert ruff_cmds, "expected a ruff command"
        assert "src/changed.py" in ruff_cmds[0]
        # The whole project root must NOT be passed as the sole target.
        assert str(REPO_ROOT) not in ruff_cmds[0]

    def test_run_linters_for_project_full_scan_unchanged(self):
        """Without files, the full-project ruff command is unchanged."""
        from code_review.scripts.linter_runner import run_linters_for_project

        commands: list[list[str]] = []

        def runner(cmd):
            commands.append(list(cmd))
            return _mock_result(returncode=0, stdout="")

        with (
            patch("code_review.scripts.linter_runner.detect_languages",
                  return_value=["python"]),
            patch("code_review.scripts.linter_runner.probe_linter",
                  return_value={"name": "ruff", "available": True}),
        ):
            run_linters_for_project(str(REPO_ROOT), runner=runner)

        ruff_cmds = [c for c in commands if c and c[0] == "ruff"]
        assert ruff_cmds
        assert str(REPO_ROOT) in ruff_cmds[0]

    def test_run_shellcheck_filters_by_scope(self):
        """run_shellcheck only checks shell files in the provided scope."""
        from code_review.scripts.linter_runner import run_shellcheck

        checked: list[str] = []

        def runner(cmd):
            checked.append(cmd[-1])
            return _mock_result(returncode=0, stdout="")

        # Two shell files under a temp project; only one is in scope.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.sh").write_text("#!/bin/bash\necho hi\n")
            (root / "b.sh").write_text("#!/bin/bash\necho hi\n")
            with (
                patch("code_review.scripts.linter_runner.detect_languages",
                      return_value=["shell"]),
                patch("code_review.scripts.linter_runner.probe_linter",
                      return_value={"name": "shellcheck", "available": True}),
            ):
                run_shellcheck(str(root), runner=runner,
                               files=[str(root / "a.sh")])

        assert checked == [str(root / "a.sh")], f"got {checked}"


# ===========================================================================
# AC1: _git_changed_files drops non-existent (deleted) paths
# ===========================================================================


class TestGitChangedFilesDropsPhantomPath:
    """AC1: a duplicated/concatenated phantom path (never existed on
    disk, e.g. ``skill/audit/skill/skill``) is excluded from the lint
    scope before any linter runs (SA-0MSXVXW9C0032S7G).

    Pre-fix (no existence filter in ``_git_changed_files``): the phantom
    path flows into ``ruff check`` → E902 IO error. Post-fix: dropped.
    """

    def test_concatenated_phantom_path_excluded(self):
        import tempfile

        from audit.scripts import audit_runner

        # Real temp dir = project root; the phantom path does NOT exist.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # A real changed file that DOES exist, to prove the scope is
            # not dropped wholesale.
            real = root / "real.py"
            real.write_text("x = 1\n")

            phantom = "skill/audit/skill/skill"
            assert not (root / phantom).exists()

            def fake_runner(cmd):
                """git reports the phantom + a real changed file."""
                cmd_str = " ".join(cmd)
                if "diff --name-only" in cmd_str:
                    out = f"{phantom}\n{real.name}\n"
                else:  # status --porcelain
                    out = f"?? {phantom}\n M {real.name}\n"
                return _mock_result(returncode=0, stdout=out)

            with patch.object(audit_runner, "TARGET_PROJECT_ROOT",
                              str(root)):
                changed = audit_runner._git_changed_files(fake_runner)

            # Phantom dropped; real file kept.
            assert phantom not in changed, (
                f"phantom path must be excluded: {changed}"
            )
            assert "real.py" in changed


class TestGitChangedFilesDropsDeleted:
    """AC1: _git_changed_files drops non-existent (deleted) paths.

    A tracked file that has been deleted appears in ``git diff
    --name-only HEAD`` as a ghost path.  Linting such a path makes ruff
    fail with ``E902`` (IO error) and the remediation loop then writes
    junk per-file-ignores for machine-absolute paths (SA-0MSXVXVUL0011JKX).

    Post-fix: deleted paths are filtered so they never reach the linter.
    Pre-fix (without the filter) this test fails.
    """
    def test_deleted_tracked_file_not_in_changed_list(self):
        import tempfile

        # Create a real git repo with a tracked Python file.
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            marker = repo / "_marker.py"
            marker.write_text("x = 1  # unused var\n")  # F841 trigger

            def _git(*args, cwd):
                return subprocess.run(
                    ["git", *args], cwd=str(cwd), check=True,
                    capture_output=True, text=True,
                )

            _git("init", cwd=repo)
            _git("config", "user.email", "test@test.com", cwd=repo)
            _git("config", "user.name", "Test", cwd=repo)
            _git("add", "-A", cwd=repo)
            _git("commit", "-m", "init", cwd=repo)

            # Delete the tracked file — now a ghost path.
            marker.unlink()

            # Verify git diff lists it (the ghost path exists).
            diff = _git("diff", "--name-only", "HEAD", cwd=repo)
            assert "_marker.py" in diff.stdout, (
                "git should list _marker.py as deleted"
            )

            # Call _git_changed_files with a runner that executes git
            # from inside the test repo so paths are repo-relative.
            from audit.scripts import audit_runner

            def git_runner(cmd):
                return subprocess.run(
                    list(cmd), cwd=str(repo),
                    capture_output=True, text=True, check=False,
                )

            with patch.object(audit_runner, "TARGET_PROJECT_ROOT",
                              str(repo)):
                changed = audit_runner._git_changed_files(git_runner)

            # The deleted file must NOT appear — lint scope excludes it.
            assert "_marker.py" not in changed, (
                f"deleted file must be dropped from lint scope: {changed}"
            )

            # Also verify _git_changed_files includes only existing files.
            for path in changed:
                candidate = Path(path)
                if not candidate.is_absolute():
                    assert (Path(repo) / candidate).exists(), (
                        f"{path!r} should exist on disk"
                    )


# ===========================================================================
# The audit path invokes code quality scoped + read-only (fix=False).
# ===========================================================================


class TestAuditReadOnlyCodeQuality:
    """The audit path invokes code quality scoped + read-only (fix=False)."""

    def test_cmd_issue_passes_files_and_fix_false(self):
        """cmd_issue scopes the code-quality scan to git changed files and
        never passes fix=True (read-only mandate)."""
        sys.path.insert(0, str(REPO_ROOT))
        from audit.scripts import audit_runner

        captured = {}

        def fake_run_code_quality(project_root=None, runner=None, fix=False,
                                  files=None):
            captured["fix"] = fix
            captured["files"] = files
            return {
                "success": True, "languages": ["python"], "linters": [],
                "total_findings": 0, "findings_by_severity": {},
                "findings": [], "fixes_applied": 0,
            }

        # Mock git to report two changed files.
        def fake_runner(cmd):
            cmd_str = " ".join(cmd)
            if cmd[:3] == ["git", "diff", "--name-only"]:
                return _mock_result(returncode=0, stdout="src/a.py\n")
            if cmd[:3] == ["git", "status", "--porcelain=v1"]:
                return _mock_result(returncode=0, stdout=" M src/b.py\n")
            if "rev-parse HEAD" in cmd_str:
                return _mock_result(returncode=0, stdout="a" * 40)
            if "wl show" in cmd_str:
                return _mock_result(
                    returncode=0,
                    stdout=json.dumps({
                        "success": True,
                        "workItem": {
                            "id": "TEST-1", "title": "T",
                            "description": "## Acceptance Criteria\n- AC1: x",
                            "status": "open",
                        },
                        "children": [],
                    }),
                )
            return _mock_result(
                returncode=0, stdout=json.dumps({"success": True}),
            )

        with (
            patch.object(audit_runner, "_call_pi_and_maybe_log",
                         return_value={"extracted_text": json.dumps([
                             {"index": 0, "verdict": "met", "evidence": "f.py:1"},
                         ])}),
            patch("code_review.scripts.code_quality.run_code_quality",
                  side_effect=fake_run_code_quality),
            patch.object(audit_runner, "_git_changed_files",
                         return_value=["src/a.py", "src/b.py"]),
            patch.object(audit_runner, "_run_phase2_deep_analysis",
                         side_effect=lambda issue, ac, ch, **kw: (ac, ch, True)),
        ):
            rc = audit_runner.cmd_issue(
                "TEST-1", persist=False, force=True,
                runner=make_stateful_runner(fake_runner),
            )

        assert rc == 0
        assert captured["fix"] is False, "audits must be read-only (fix=False)"
        assert set(captured["files"]) == {"src/a.py", "src/b.py"}, (
            "code-quality scan must be scoped to the git changed-file list"
        )


# ===========================================================================
# Cross-repo launch: scope resolution -> linter invocation
# (SA-0MWQZGQVH003JWG1)
# ===========================================================================


class TestCrossRepoScopeResolvesUnderCodeRoot:
    """A cross-repo audit (process cwd != code root) emits no E902 ghosts.

    The two layers are pinned separately:
    ``_resolve_code_quality_scope`` in ``skill/audit/tests/`` and
    ``_run_ruff_check`` in ``tests/test_linter_runner_cwd.py``. This is the
    end-to-end glue the original bug slipped through: the scope is resolved
    against the ``--code-root`` while the process cwd is a *different*
    checkout, then handed to the linter. Every scoped path must resolve to
    an existing file under the code root, so no ``E902`` is produced.
    """

    def test_scope_then_lint_from_foreign_cwd_emits_no_e902(
        self, tmp_path, monkeypatch
    ):
        from audit.scripts import audit_runner
        from code_review.scripts.code_quality import run_code_quality

        code_root = tmp_path / "code-root"
        (code_root / "src").mkdir(parents=True)
        (code_root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")

        launch = tmp_path / "launch-checkout"
        launch.mkdir()
        # A same-named ghost that exists ONLY relative to the process cwd; it
        # must never be admitted to the scope for a different code root.
        (launch / "ghost.py").write_text("ghost = 1\n", encoding="utf-8")
        monkeypatch.chdir(launch)

        description = "## Key Files\n\n- ghost.py\n- src/app.py\n"

        def git_runner(cmd, cwd=None):
            if cmd[:4] == ["git", "diff", "--name-only", "HEAD"]:
                return _mock_result(0, "")
            if cmd[:2] == ["git", "status"]:
                return _mock_result(0, "")
            if cmd[:2] == ["git", "log"]:
                return _mock_result(0, "")
            raise AssertionError(f"unexpected git call: {cmd}")

        scope = audit_runner._resolve_code_quality_scope(
            git_runner, "SA-TEST-CROSS-REPO",
            work_item={"description": description}, project_root=code_root,
        )
        assert scope == ["src/app.py"], (
            f"scope admitted a cwd-relative ghost: {scope!r}"
        )

        calls: list[dict] = []

        def ruff_runner(cmd, cwd=None):
            """Emulate ruff: resolve non-absolute targets against its cwd."""
            effective = Path(cwd) if cwd is not None else Path.cwd()
            calls.append({"cmd": list(cmd), "cwd": cwd})
            findings = []
            for arg in cmd[2:]:
                if arg.startswith("-"):
                    break
                target = Path(arg)
                if not target.is_absolute():
                    target = effective / target
                if not target.exists():
                    findings.append({
                        "code": "E902",
                        "message": "No such file or directory (os error 2)",
                        "filename": str(target),
                        "location": {"row": 1, "column": 1},
                    })
            return _mock_result(1 if findings else 0, json.dumps(findings))

        ruff_probe = {"name": "ruff", "available": True}
        with (
            patch("code_review.scripts.linter_runner.detect_languages",
                  return_value=["python"]),
            patch("code_review.scripts.linter_runner.probe_linter",
                  return_value=ruff_probe),
            patch("code_review.scripts.code_quality.detect_languages",
                  return_value=["python"]),
            patch("code_review.scripts.code_quality.get_linters_for_language",
                  return_value=["ruff"]),
            patch("code_review.scripts.code_quality.probe_linter",
                  return_value=ruff_probe),
        ):
            result = run_code_quality(
                project_root=code_root, runner=ruff_runner, fix=False,
                files=scope,
            )

        assert result["success"] is True
        assert result["findings"] == [], (
            f"cross-repo scan produced ghost findings: {result['findings']}"
        )
        ruff_calls = [c for c in calls if c["cmd"] and c["cmd"][0] == "ruff"]
        assert ruff_calls, "expected a ruff invocation"
        # The linter must run in the code root, not the launch checkout, so
        # every relative scope path resolves to an existing code-root file.
        assert all(c["cwd"] == str(code_root) for c in ruff_calls), (
            f"linter cwd not pinned to the code root: {ruff_calls}"
        )
