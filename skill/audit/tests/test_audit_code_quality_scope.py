"""Code-quality scope must stay inside the project and out of nested repos.

The audit's code-quality scan lints the paths a work item touched. Before
SA-0MVPDTSRV0049KW2 that set was not bounded to the audited project: a work
item's ``Key Files`` (or a commit touching a submodule) could drag in files
from a git submodule or from an entirely different repository. The scan then
filed *critical* work items against that foreign code via
``create_quality_epics.py``, which blocked the owning project's release at the
ship skill's critical-items gate.

These tests pin the scope filter (SA-0MVPDTSRV0049KW2):

* AC1 — paths outside the audited project root are dropped.
* AC2 — paths inside a nested git repository (git submodule) are dropped.
* AC3 — BOTH scope sources (git changed files and the touched-files
  resolver) are filtered.
* AC4 — a scope that filters down to nothing skips the scan rather than
  widening to a whole-repository lint.
* AC5 — in-scope paths are returned unchanged and in order (never widened,
  never re-ordered).
* AC6 — resolution is symlink/``..``-safe and never raises; an unresolvable
  path is dropped, and a missing project root falls back to the launch root.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from audit.scripts import audit_runner
from audit.tests.test_audit_runner_launch_context import (
    _fake_pi_met,
    _make_cross_repo_pair,
    _make_minimal_runner,
)


def _proc(returncode: int = 0, stdout: str = ""):
    """Build a canned CompletedProcess for git subprocess calls."""
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr="",
    )


def _make_project(root: Path) -> Path:
    """Create a minimal project tree with an in-project module."""
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    return root / "src" / "app.py"


def _make_submodule(root: Path, name: str = "packages/vendor") -> Path:
    """Create a nested git repository (a submodule-shaped dir) with a file."""
    submodule = root / name
    (submodule / "scripts").mkdir(parents=True)
    # A real submodule's ``.git`` is a FILE (gitlink), not a directory.
    (submodule / ".git").write_text("gitdir: ../../.git/modules/vendor\n",
                                    encoding="utf-8")
    target = submodule / "scripts" / "tool.py"
    target.write_text("y = 2\n", encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# AC1 — outside-project paths are dropped
# ---------------------------------------------------------------------------


def test_absolute_path_outside_project_root_is_dropped(tmp_path):
    project = tmp_path / "project"
    in_scope = _make_project(project)

    sibling = tmp_path / "sibling-repo"
    (sibling / "skill").mkdir(parents=True)
    foreign = sibling / "skill" / "impl.py"
    foreign.write_text("z = 3\n", encoding="utf-8")

    kept = audit_runner._filter_code_quality_scope(
        [str(in_scope), str(foreign)], project_root=project,
    )

    assert kept == [str(in_scope)]


def test_parent_relative_path_escaping_project_is_dropped(tmp_path):
    """AC6 — ``..`` segments are resolved before the containment test."""
    project = tmp_path / "project"
    _make_project(project)

    sibling = tmp_path / "sibling-repo"
    (sibling / "skill").mkdir(parents=True)
    (sibling / "skill" / "impl.py").write_text("z = 3\n", encoding="utf-8")

    kept = audit_runner._filter_code_quality_scope(
        ["../sibling-repo/skill/impl.py"], project_root=project,
    )

    assert kept == []


# ---------------------------------------------------------------------------
# AC2 — nested repositories (submodules) are dropped
# ---------------------------------------------------------------------------


def test_submodule_file_is_dropped_and_project_file_kept(tmp_path):
    project = tmp_path / "project"
    in_scope = _make_project(project)
    submodule_file = _make_submodule(project)

    kept = audit_runner._filter_code_quality_scope(
        [str(in_scope), str(submodule_file)], project_root=project,
    )

    assert kept == [str(in_scope)]


def test_relative_submodule_path_is_dropped(tmp_path):
    project = tmp_path / "project"
    in_scope = _make_project(project)
    _make_submodule(project)

    kept = audit_runner._filter_code_quality_scope(
        ["packages/vendor/scripts/tool.py", "src/app.py"],
        project_root=project,
    )

    assert kept == ["src/app.py"]
    assert str(in_scope)  # in-project path survives through the relative form


def test_nested_git_directory_marker_also_marks_a_nested_repo(tmp_path):
    """Some nested checkouts carry a ``.git`` DIRECTORY, not a gitlink file."""
    project = tmp_path / "project"
    _make_project(project)
    nested = project / "vendor" / "lib"
    nested.mkdir(parents=True)
    (nested / ".git").mkdir()
    (nested / "mod.py").write_text("w = 4\n", encoding="utf-8")

    kept = audit_runner._filter_code_quality_scope(
        ["vendor/lib/mod.py"], project_root=project,
    )

    assert kept == []


def test_vendored_directory_without_git_marker_is_kept(tmp_path):
    """AC5 — a plain vendored directory is project code: never filtered."""
    project = tmp_path / "project"
    _make_project(project)
    vendored = project / "vendor" / "lib"
    vendored.mkdir(parents=True)
    (vendored / "mod.py").write_text("w = 4\n", encoding="utf-8")

    kept = audit_runner._filter_code_quality_scope(
        ["vendor/lib/mod.py"], project_root=project,
    )

    assert kept == ["vendor/lib/mod.py"]


# ---------------------------------------------------------------------------
# AC5 — order preserved, paths unchanged
# ---------------------------------------------------------------------------


def test_in_scope_paths_keep_their_order_and_form(tmp_path):
    project = tmp_path / "project"
    _make_project(project)
    (project / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")

    paths = [
        "src/b.py",
        str(project / "src" / "app.py"),
        "src/b.py",
    ]

    kept = audit_runner._filter_code_quality_scope(paths, project_root=project)

    assert kept == paths


# ---------------------------------------------------------------------------
# AC6 — symlinks and unresolvable paths
# ---------------------------------------------------------------------------


def test_symlink_pointing_outside_project_is_dropped(tmp_path):
    project = tmp_path / "project"
    _make_project(project)

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leak.py").write_text("v = 5\n", encoding="utf-8")
    (project / "src" / "leak.py").symlink_to(outside / "leak.py")

    kept = audit_runner._filter_code_quality_scope(
        ["src/leak.py"], project_root=project,
    )

    assert kept == []


def test_unresolvable_path_is_dropped_without_raising(tmp_path):
    """A NUL byte (or any resolve failure) must drop the entry, not abort."""
    project = tmp_path / "project"
    _make_project(project)

    kept = audit_runner._filter_code_quality_scope(
        ["src/\x00bad.py", "src/app.py"], project_root=project,
    )

    assert kept == ["src/app.py"]


def test_missing_project_root_falls_back_to_launch_root(tmp_path, monkeypatch):
    """AC6 — no explicit root keeps the historical launch-root behaviour."""
    monkeypatch.setattr(audit_runner, "TARGET_PROJECT_ROOT", tmp_path)
    _make_project(tmp_path)

    kept = audit_runner._filter_code_quality_scope(["src/app.py"])

    assert kept == ["src/app.py"]


# ---------------------------------------------------------------------------
# AC3 — both scope sources are filtered
# ---------------------------------------------------------------------------


def test_scope_filters_the_git_changed_file_source(tmp_path):
    project = tmp_path / "project"
    in_scope = _make_project(project)
    submodule_file = _make_submodule(project)

    def runner(cmd):
        if cmd[:4] == ["git", "diff", "--name-only", "HEAD"]:
            # Absolute paths so the pre-existing existence filter (which is
            # rooted at the launch root in unit tests) does not interfere:
            # this test isolates the containment/nested-repo bound.
            return _proc(0, f"{in_scope}\n{submodule_file}\n")
        if cmd[:2] == ["git", "status"]:
            return _proc(0, "")
        raise AssertionError(f"unexpected git call: {cmd}")

    scope = audit_runner._resolve_code_quality_scope(
        runner, "SA-TEST-CHANGED", work_item={"description": ""},
        project_root=project,
    )

    assert scope == [str(in_scope)]
    assert str(submodule_file) not in scope


def test_scope_filters_the_touched_files_source(tmp_path):
    """Key Files outside the project (or in a submodule) never reach the scan."""
    project = tmp_path / "project"
    _make_project(project)
    _make_submodule(project)

    foreign = tmp_path / "other-repo" / "skill" / "impl.py"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("q = 6\n", encoding="utf-8")

    description = (
        "## Key Files\n\n"
        f"- {foreign}\n"
        "- packages/vendor/scripts/tool.py\n"
        "- src/app.py\n"
    )

    def runner(cmd):
        if cmd[:4] == ["git", "diff", "--name-only", "HEAD"]:
            return _proc(0, "")
        if cmd[:2] == ["git", "status"]:
            return _proc(0, "")
        if cmd[:2] == ["git", "log"]:
            return _proc(0, "")  # no commits reference the id
        raise AssertionError(f"unexpected git call: {cmd}")

    scope = audit_runner._resolve_code_quality_scope(
        runner, "SA-TEST-TOUCHED", work_item={"description": description},
        project_root=project,
    )

    assert scope == ["src/app.py"]


# ---------------------------------------------------------------------------
# AC4 — empty filtered scope skips the scan (no whole-repo fallback)
# ---------------------------------------------------------------------------


def test_scope_is_empty_when_every_path_is_out_of_bounds(tmp_path):
    project = tmp_path / "project"
    _make_project(project)
    submodule_file = _make_submodule(project)

    def runner(cmd):
        if cmd[:4] == ["git", "diff", "--name-only", "HEAD"]:
            return _proc(0, "")
        if cmd[:2] == ["git", "status"]:
            return _proc(0, "")
        if cmd[:2] == ["git", "log"]:
            return _proc(0, "")
        raise AssertionError(f"unexpected git call: {cmd}")

    scope = audit_runner._resolve_code_quality_scope(
        runner, "SA-TEST-EMPTY",
        work_item={"description": f"## Key Files\n\n- {submodule_file}\n"},
        project_root=project,
    )

    # ``[]`` is the documented "lint nothing" signal: the callers skip the
    # scan with ``_CODE_QUALITY_SCOPE_EMPTY_REASON`` rather than linting the
    # whole repository.
    assert scope == []
    assert audit_runner._CODE_QUALITY_SCOPE_EMPTY_REASON


def test_dropped_out_of_scope_paths_are_reported_on_stderr(tmp_path, capsys):
    """Observability: a narrowed scope says so, so a silent skip is visible."""
    project = tmp_path / "project"
    _make_project(project)

    foreign = tmp_path / "other-repo" / "impl.py"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("q = 6\n", encoding="utf-8")

    audit_runner._filter_code_quality_scope(
        ["src/app.py", str(foreign)], project_root=project,
    )

    err = capsys.readouterr().err
    assert "code-quality scope" in err
    assert "1" in err


# ---------------------------------------------------------------------------
# Cwd-independence: project_root != process cwd (SA-0MWR0XLS5000J3NE)
# ---------------------------------------------------------------------------
#
# A cross-repo audit launched from a checkout other than the audited
# ``project_root`` (``--code-root``) must never admit a path that only exists
# relative to the *process* cwd. Before the fix ``_filter_existing_paths``
# kept such a path through its ``Path(path).exists()`` fallback; the relative
# path was then handed to the linter, which resolved it against the launch
# checkout and reported a false-high ``E902`` (WL-0MWTZEDWG008YMGQ).
#
# These tests pin the scope-resolution half of that fix: the unit filter, its
# backward-compatible same-repo behaviour, and the integration through
# ``_resolve_code_quality_scope``. The linter-invocation half (the argv
# resolves under the pinned linter cwd, so no ``E902``) is pinned separately by
# ``tests/test_linter_runner_cwd.py``.


def _make_launch_checkout(tmp_path: Path) -> Path:
    """Create a launch checkout (the process cwd) holding a ghost module.

    ``ghost.py`` exists *only* here, relative to the process cwd; it must
    never survive scope resolution against a different ``project_root``.
    """
    launch = tmp_path / "launch"
    (launch / "src").mkdir(parents=True)
    (launch / "ghost.py").write_text("ghost = 1\n", encoding="utf-8")
    return launch


def _empty_git_runner(cmd):
    """Git double reporting no working-tree changes and no matching commits."""
    if cmd[:4] == ["git", "diff", "--name-only", "HEAD"]:
        return _proc(0, "")
    if cmd[:2] == ["git", "status"]:
        return _proc(0, "")
    if cmd[:2] == ["git", "log"]:
        return _proc(0, "")
    raise AssertionError(f"unexpected git call: {cmd}")


def test_filter_existing_paths_drops_cwd_only_relative_path(tmp_path, monkeypatch):
    """AC1 — a cwd-relative ghost is dropped when project_root differs.

    The path exists only under the process cwd (the launch checkout) and
    not under ``project_root``; the removed ``Path(path).exists()`` fallback
    used to admit it.
    """
    project = tmp_path / "project"
    _make_project(project)
    launch = _make_launch_checkout(tmp_path)
    monkeypatch.chdir(launch)

    kept = audit_runner._filter_existing_paths(
        ["ghost.py", "src/app.py"], project_root=project,
    )

    assert "ghost.py" not in kept, f"cwd-only ghost survived: {kept!r}"
    assert kept == ["src/app.py"]


def test_filter_existing_paths_keeps_relative_paths_when_root_is_cwd(
    tmp_path, monkeypatch,
):
    """AC2 — same-repo behaviour is unchanged (root == process cwd)."""
    root = tmp_path / "same-repo"
    _make_project(root)
    monkeypatch.chdir(root)

    kept = audit_runner._filter_existing_paths(
        ["src/app.py"], project_root=root,
    )

    assert kept == ["src/app.py"]


def test_resolve_scope_drops_cwd_relative_ghost_from_touched_files(
    tmp_path, monkeypatch,
):
    """AC3/AC4 — scope resolution admits only code-root files.

    Exercises both layers required by the item: the unit filter above and the
    integration through ``_resolve_code_quality_scope`` with a mocked runner.
    With ``project_root`` != process cwd, the Key Files source resolves to
    only ``src/app.py`` — no cwd-relative survivor reaches the linter.
    """
    project = tmp_path / "project"
    _make_project(project)
    launch = _make_launch_checkout(tmp_path)
    monkeypatch.chdir(launch)

    description = (
        "## Key Files\n\n"
        "- ghost.py\n"
        "- src/app.py\n"
    )

    scope = audit_runner._resolve_code_quality_scope(
        _empty_git_runner, "SA-TEST-CWD",
        work_item={"description": description}, project_root=project,
    )

    assert scope == ["src/app.py"]
    assert "ghost.py" not in scope


def test_resolve_scope_same_repo_keeps_relative_paths(tmp_path, monkeypatch):
    """AC2 — the integration path is unchanged when root == process cwd."""
    project = tmp_path / "project"
    _make_project(project)
    monkeypatch.chdir(project)

    description = "## Key Files\n\n- src/app.py\n"

    scope = audit_runner._resolve_code_quality_scope(
        _empty_git_runner, "SA-TEST-SAME-REPO",
        work_item={"description": description}, project_root=project,
    )

    assert scope == ["src/app.py"]


# ===========================================================================
# AC3 (SA-0MWVZYS4S0006OCN): the audit runner chain forwards ``cwd`` so the
# linter's pinned-cwd invocation is honoured. Before this fix ``_default_runner``
# and the ``_cwd_aware_runner`` wrapper accepted only ``cmd``, so
# ``_invoke_pinned`` raised ``TypeError``, retried without ``cwd``, and ruff
# ran in the launch checkout — fabricating ``E902`` ghosts for a cross-repo
# audit launched from the worklog owner.
# ===========================================================================


def test_cwd_aware_runner_forwards_cwd(tmp_path):
    """The wrapper must pass ``cwd=`` through to the base runner so the linter
    pin (``_invoke_pinned``) reaches the subprocess instead of being dropped."""
    launch = tmp_path / "launch"
    code_root = tmp_path / "code"
    launch.mkdir()
    code_root.mkdir()
    seen: list[dict] = []

    def base(cmd, **kwargs):
        seen.append({"cmd": list(cmd), "kwargs": kwargs})
        return __import__("subprocess").CompletedProcess(cmd, 0, "", "")

    wrapped = audit_runner._cwd_aware_runner(
        code_root, base_runner=base,
    )
    wrapped(["ruff", "check", "src/feature.py"], cwd=str(code_root))

    assert seen, "base runner should have been invoked"
    assert seen[0]["kwargs"].get("cwd") == str(code_root), (
        "cwd= must be forwarded through the cwd-aware wrapper"
    )


def test_default_runner_forwards_cwd(monkeypatch):
    """``_default_runner`` must pass ``cwd=`` to ``subprocess.run`` so a pinned
    linter invocation runs in the code root, not the launch checkout."""
    import subprocess
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(audit_runner.subprocess, "run", fake_run)
    audit_runner._default_runner(["ruff", "check"], cwd="/tmp/code-root")

    assert captured["kwargs"].get("cwd") == "/tmp/code-root"


# ---------------------------------------------------------------------------
# AC3 (SA-0MX58U57X007SO0Q): cross-repo audit integration — launch cwd differs
# from the ``--code-root``. The production audit path (``cmd_issue`` →
# ``_cwd_aware_runner`` → ``run_code_quality`` → ``_invoke_pinned``) must run
# ruff in the code root, so no phantom ``E902`` findings appear and no
# code-quality work items are created.
# ---------------------------------------------------------------------------

_CROSS_REPO_CQ_DESCRIPTION = (
    "## Acceptance Criteria\n"
    "- AC1: the codeb feature exists in the code repository.\n"
    "\n"
    "## Key Files (predicted)\n"
    "- `src/codeb/feature.py`\n"
)


def _ruff_emulated_result(cmd: list[str], cwd: str | None):
    """Resolve ruff path arguments against its effective subprocess cwd.

    Ruff resolves relative path arguments against the **child** cwd, so this
    double reports a phantom ``E902`` exactly when the pin did not reach the
    runner. Paths are the targets in ``cmd[2:]`` up to the first flag.
    """
    effective_cwd = Path(cwd) if cwd is not None else Path.cwd()
    findings: list[dict] = []
    for arg in cmd[2:]:
        if arg.startswith("-"):
            break
        target = Path(arg)
        if not target.is_absolute():
            target = effective_cwd / target
        if not target.exists():
            findings.append({
                "code": "E902",
                "message": "No such file or directory (os error 2)",
                "filename": str(target),
                "location": {"row": 1, "column": 1},
            })
    return SimpleNamespace(
        returncode=1 if findings else 0,
        stdout=json.dumps(findings),
        stderr="",
    )


def _cross_repo_cq_runner(
    *, description: str, git_cwd: Path,
    ruff_calls: list[dict], wl_creates: list[list[str]],
):
    """Runner double for the cross-repo audit's code-quality chain."""
    base = _make_minimal_runner(
        description=description, git_cwd=git_cwd,
    )

    def runner(cmd, cwd=None):
        cmd = list(cmd)
        if cmd and cmd[0] == "ruff":
            ruff_calls.append({"cmd": cmd, "cwd": cwd})
            return _ruff_emulated_result(cmd, cwd)
        if cmd[:2] == ["wl", "create"]:
            wl_creates.append(cmd)
        return base(cmd)

    return runner


def test_cross_repo_audit_scan_pins_cwd_and_creates_no_quality_items(
    tmp_path, monkeypatch, capsys,
):
    """AC3: launching from the worklog owner (repo A) with ``--code-root``
    (repo B) runs ruff in repo B, yields no ``E902`` findings, and creates no
    code-quality work items.
    """
    from code_review.scripts import code_quality, linter_runner

    worklog_a, repo_a, repo_b = _make_cross_repo_pair(tmp_path)
    monkeypatch.chdir(repo_a)
    ruff_calls: list[dict] = []
    wl_creates: list[list[str]] = []
    runner = _cross_repo_cq_runner(
        description=_CROSS_REPO_CQ_DESCRIPTION, git_cwd=repo_b,
        ruff_calls=ruff_calls, wl_creates=wl_creates,
    )

    # Deterministic linter discovery: ruff available, python only.
    probe = lambda name: {"name": name, "available": True}
    monkeypatch.setattr(linter_runner, "probe_linter", probe)
    monkeypatch.setattr(
        linter_runner, "detect_languages", lambda root: ["python"]
    )
    monkeypatch.setattr(
        linter_runner, "get_linters_for_language", lambda lang: ["ruff"]
    )
    monkeypatch.setattr(code_quality, "probe_linter", probe)
    monkeypatch.setattr(
        code_quality, "detect_languages", lambda root: ["python"]
    )
    monkeypatch.setattr(
        code_quality, "get_linters_for_language", lambda lang: ["ruff"]
    )

    with (
        mock.patch.object(audit_runner, "TARGET_PROJECT_ROOT", repo_a),
        mock.patch.object(
            audit_runner, "_call_pi_and_maybe_log", side_effect=_fake_pi_met,
        ),
        mock.patch.object(audit_runner, "persist_audit", return_value=0),
    ):
        rc = audit_runner.cmd_issue(
            "OSL-1", persist=False, force=True, runner=runner,
            worklog_dir=str(worklog_a), code_root=str(repo_b),
        )

    captured = capsys.readouterr()
    assert rc == 0, f"cross-repo audit failed: {captured.err}"
    assert ruff_calls, "the audit must have scanned the code-quality scope"
    for call in ruff_calls:
        assert call["cwd"] == str(repo_b), (
            "ruff must run in the per-audit code root, not the launch "
            f"checkout: {call}"
        )
    assert "E902" not in captured.out, captured.out
    assert wl_creates == [], (
        "no code-quality work items may be created for a clean scan: "
        f"{wl_creates}"
    )
