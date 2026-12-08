#!/usr/bin/env python3
"""Regression tests: cross-repo pre-flight skip when code root is explicit
(SA-0MWVZYS4S0006OCN / SA-0MWY02T8S009WNCC, Defect 2).

Defect 2: ``_detect_cross_repo_scope_error`` fired even when an explicit
``--code-root`` / ``AUDIT_CODE_ROOT`` was supplied, so a cross-repo child item
(Key Files all code-root-relative) aborted with ``Audit scope error … No
explicit code root was given`` despite ``--code-root`` being passed.

The end-to-end fail-closed behaviour (without a code root) is already pinned by
``test_audit_runner_launch_context.TestCrossRepoDetectionFailsClosed`` — that
integration path is exercised there with a real temp-repo fixture. These tests
pin the *new* unit-level contract of the detector itself: skip when a code root
is supplied, still fail closed otherwise.

All tests run offline.
"""  # noqa: EXE001
from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from shared.git_sandbox import commit_all, init_repo

ITEM = "SA-0MWVZYS4S0006OCN"

_DESCRIPTION = (
    "## Acceptance Criteria\n"
    "- AC1: feature.py works correctly.\n"
    "\n"
    "## Key Files (predicted)\n"
    "- `src/feature.py`\n"
)


def _make_cross_repo_pair(tmp_path: Path):
    """Two real temp git repos: A (worklog owner) and B (code repo holding the
    item's touched files). Returns ``(repo_a, repo_b)``."""
    projects = tmp_path / "projects"
    projects.mkdir()

    repo_a = projects / "llm"
    (repo_a / "src" / "app").mkdir(parents=True)
    (repo_a / "src" / "app" / "main.py").write_text("app = 1\n")
    (repo_a / ".gitignore").write_text(".worklog/\n")
    init_repo(repo_a, default_branch="main", sandbox_root=tmp_path)
    commit_all(repo_a, "initial a")

    repo_b = projects / "code"
    (repo_b / "src").mkdir(parents=True)
    (repo_b / "src" / "feature.py").write_text("x = 1\n")
    init_repo(repo_b, default_branch="main", sandbox_root=tmp_path)
    commit_all(repo_b, "initial b")

    return repo_a, repo_b


def _work_item() -> dict:
    return {
        "id": "SA-TEST123",
        "title": "test item",
        "description": _DESCRIPTION,
    }


class _FakeProc:
    """Minimal subprocess-result stand-in: git log succeeds with no output,
    so the touched set falls through to the Key Files source."""

    def __init__(self, stdout: str = ""):
        self.returncode = 0
        self.stdout = stdout
        self.stderr = ""


def _runner():
    """A runner whose git/wl calls succeed but emit nothing, so the touched
    set is derived purely from the item's ``## Key Files`` section."""
    def _run(argv):
        return _FakeProc()
    return _run


# ===========================================================================
# AC3 — the detector skips when an explicit code root is supplied
# ===========================================================================


class TestCrossRepoScopeErrorSkipsWithCodeRoot:
    def test_returns_none_when_code_root_supplied(self, tmp_path):
        """AC3: with an explicit code root the detector returns ``None``
        (skip) instead of a scope-error string — the caller already scoped the
        audit to the sibling repo, so the check would be a false abort."""
        repo_a, repo_b = _make_cross_repo_pair(tmp_path)
        with mock.patch.object(
            audit_runner, "_sibling_project_roots", return_value=[repo_b],
        ), mock.patch.object(
            audit_runner, "_sibling_repo_holds_path", return_value=True,
        ):
            result = audit_runner._detect_cross_repo_scope_error(
                runner=_runner(),
                issue_id="SA-TEST123",
                work_item=_work_item(),
                owning_root=repo_a,
                comments=None,
                code_root=str(repo_b),
            )
        assert result is None, (
            f"Expected skip (None) with explicit code_root={repo_b}, "
            f"got: {result!r}"
        )

    def test_empty_code_root_is_treated_as_absent(self, tmp_path):
        """Defensive: an empty-string code root (a caller forwarding
        ``ctx.code_root`` verbatim, which is ``""`` when unset) must NOT skip
        the detection — it is treated as "no explicit code root"."""
        repo_a, repo_b = _make_cross_repo_pair(tmp_path)
        with mock.patch.object(
            audit_runner, "_sibling_project_roots", return_value=[repo_b],
        ), mock.patch.object(
            audit_runner, "_sibling_repo_holds_path", return_value=True,
        ):
            result = audit_runner._detect_cross_repo_scope_error(
                runner=_runner(),
                issue_id="SA-TEST123",
                work_item=_work_item(),
                owning_root=repo_a,
                comments=None,
                code_root="",
            )
        assert result is not None, (
            "An empty code_root must not suppress the cross-repo guard"
        )
        assert "Audit scope error" in result

    def test_still_returns_error_without_code_root(self, tmp_path):
        """Control: with no code root the detector still returns the
        scope-error string for a genuine cross-repo touched set — the skip is
        narrow and does not disable the guard."""
        repo_a, repo_b = _make_cross_repo_pair(tmp_path)
        with mock.patch.object(
            audit_runner, "_sibling_project_roots", return_value=[repo_b],
        ), mock.patch.object(
            audit_runner, "_sibling_repo_holds_path", return_value=True,
        ):
            result = audit_runner._detect_cross_repo_scope_error(
                runner=_runner(),
                issue_id="SA-TEST123",
                work_item=_work_item(),
                owning_root=repo_a,
                comments=None,
                code_root=None,
            )
        assert result is not None
        assert "Audit scope error" in result
        # The message names the sibling that holds the files.
        assert str(repo_b) in result
