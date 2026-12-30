
# <!-- REFACTOR-SA-0MY5SVH5I0057AAN
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
"""Regression tests: ``finish`` detects refactor-step reverts of session work.

Test-first slice for parent **SA-0MXAHATHG002FZ32** (*Implement finish refactor
step silently reverts audit-approved lint fixes*). The implementation slice is
**SA-0MXAHB7AE002Z12X** — the helpers and report fields below are introduced
there.

Contract pinned here
--------------------

``_session_change_baseline(cwd)``
    Snapshot the session-authored change set immediately before the refactor
    step: tracked dirty paths (``_tracked_dirty_paths``) plus untracked files
    (``_worktree_change_set_paths``), each with a content token
    (``_path_state_token``). The return value is opaque to callers except that
    it is a ``dict`` passed back to ``_detect_refactor_reverts``.

``_detect_refactor_reverts(baseline, cwd)``
    Compare the snapshot with the worktree after the refactor step and return a
    dict with three path collections:

    * ``reverted_paths`` — tracked paths that were dirty before and now match
      ``HEAD`` (restored/clean);
    * ``changed_paths`` — paths whose working content token changed without
      being reverted to ``HEAD``;
    * ``removed_untracked`` — untracked session files that no longer exist.

    The finish report records the result in ``report["steps"]["refactor"]``
    (``reverted_paths``, ``changed_paths``, ``removed_untracked``) while keeping
    the refactor step's advisory ``success`` semantics. When the commit gate
    would otherwise refuse with ``no_commit_no_signal`` and paths were reverted,
    the refusal message and work log comment name the reverted path(s).

Green-until-implemented convention
----------------------------------

A committed red tree cannot be pushed to ``dev`` (the changed-scope gate runs
this module), so every case observes the absent implementation and calls an
imperative ``pytest.xfail`` naming **SA-0MXAHB7AE002Z12X**. The markers
disappear automatically once the implementation lands — no test edit is
required and the cases become live regression assertions.

Hermeticity: every git scenario runs in a throwaway repository / bare-remote
sandbox under ``tmp_path`` built with ``shared.git_sandbox``. The finish cases
drive the production ``phase_finish`` with only its external boundaries stubbed
(work item store, build/gate runners, push, worktree removal, work log
comments); git itself runs for real in the sandbox so the snapshot/detect path
observes real status, index and content tokens.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest import mock

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _path in (str(_REPO_ROOT), str(_REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from shared import git_sandbox as gs

_IMPLEMENT_PY = _REPO_ROOT / "skill" / "implement" / "scripts" / "implement.py"
_IMPLEMENTATION_ITEM = "SA-0MXAHB7AE002Z12X"
_WORK_ITEM_ID = "SA-REVERTTEST1"
_TRACKED_PATH = "session_authored.py"
_UNTRACKED_PATH = "session_new.py"


# ---------------------------------------------------------------------------
# Module loading and environment isolation
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def implement_mod():
    """Load ``skill/implement/scripts/implement.py`` under test."""
    spec = importlib.util.spec_from_file_location(
        "implement_under_test_refactor_revert", _IMPLEMENT_PY
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules["implement_under_test_refactor_revert"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _neutralise_ambient_implement_env(monkeypatch):
    """Keep the module hermetic when the suite runs inside a driven session."""
    for var in (
        "IMPLEMENT_DRIVE_ACTIVE",
        "IMPLEMENT_KEEP_WORKTREE",
        "TEST_SCOPE_SKIP",
    ):
        monkeypatch.delenv(var, raising=False)
    for var in gs.REPOSITORY_OVERRIDE_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    yield


# ---------------------------------------------------------------------------
# Helper-unit-test git sandbox
# ---------------------------------------------------------------------------


def _init_session_repo(tmp_path: Path) -> Path:
    """A throwaway repo with a committed tracked session file, then dirtied."""
    repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
    (repo / _TRACKED_PATH).write_text("original\n", encoding="utf-8")
    (repo / "README.md").write_text("# base\n", encoding="utf-8")
    gs.commit_all(repo, "base")
    (repo / _TRACKED_PATH).write_text("session change\n", encoding="utf-8")
    return repo


def _require_helper(implement_mod, name: str):
    """Fetch a helper under test, xfail while the implementation is absent."""
    helper = getattr(implement_mod, name, None)
    if helper is None:
        pytest.xfail(
            f"{name} is not implemented yet ({_IMPLEMENTATION_ITEM}): the "
            "finish refactor-revert detection helper must be added"
        )
    return helper


# ---------------------------------------------------------------------------
# Helper unit tests: snapshot -> revert/change -> detect
# ---------------------------------------------------------------------------


def test_helpers_detect_reverted_tracked_and_removed_untracked(
    implement_mod, tmp_path
):
    """AC1/AC2: snapshot, revert tracked to HEAD, remove untracked, detect.

    A dirty tracked session file restored to ``HEAD`` is reported in
    ``reverted_paths``; an untracked session file deleted by the refactor step
    is reported in ``removed_untracked`` alongside it (not misclassified as a
    tracked revert).
    """
    snapshot = _require_helper(implement_mod, "_session_change_baseline")
    detect = _require_helper(implement_mod, "_detect_refactor_reverts")

    repo = _init_session_repo(tmp_path)
    (repo / _UNTRACKED_PATH).write_text("brand new session file\n", encoding="utf-8")

    baseline = snapshot(str(repo))

    # Refactor step: restore the tracked change to HEAD and delete the new file.
    gs.run_git(repo, ["checkout", "--", _TRACKED_PATH], check=True)
    (repo / _UNTRACKED_PATH).unlink()

    result = detect(baseline, str(repo))

    assert set(result["reverted_paths"]) == {_TRACKED_PATH}
    assert set(result["removed_untracked"]) == {_UNTRACKED_PATH}
    assert set(result["changed_paths"]) == set()


def test_helpers_report_rewritten_dirty_content_as_changed_not_reverted(
    implement_mod, tmp_path
):
    """AC1: a refactor that rewrites dirty content (not to HEAD) is 'changed'."""
    snapshot = _require_helper(implement_mod, "_session_change_baseline")
    detect = _require_helper(implement_mod, "_detect_refactor_reverts")

    repo = _init_session_repo(tmp_path)
    baseline = snapshot(str(repo))

    # The refactor rewrites the session's content again, but leaves the path
    # dirty relative to HEAD: it was modified, not reverted.
    (repo / _TRACKED_PATH).write_text("refactor rewrite\n", encoding="utf-8")

    result = detect(baseline, str(repo))

    assert set(result["changed_paths"]) == {_TRACKED_PATH}
    assert set(result["reverted_paths"]) == set()
    assert set(result["removed_untracked"]) == set()


# ---------------------------------------------------------------------------
# Finish wiring harness (real git sandbox + stubbed external boundaries)
# ---------------------------------------------------------------------------


@pytest.fixture
def finish_sandbox(tmp_path, monkeypatch):
    """A bare origin, a main checkout, and an item worktree with session work."""
    monkeypatch.chdir(tmp_path)
    remote = gs.init_bare_remote(tmp_path / "remote.git")
    main = gs.init_repo(tmp_path / "main", default_branch="dev")
    (main / _TRACKED_PATH).write_text("original\n", encoding="utf-8")
    (main / "README.md").write_text("# base\n", encoding="utf-8")
    (main / ".gitignore").write_text(
        ".implement_state.json\n.worklog/\n", encoding="utf-8"
    )
    gs.commit_all(main, "base")
    gs.add_remote(main, "origin", str(remote))
    gs.run_git(main, ["push", "-q", "-u", "origin", "dev"], check=True)

    branch = f"wl-{_WORK_ITEM_ID}-revert"
    worktree = gs.add_worktree(
        main, tmp_path / "worktrees" / branch, branch, base="dev"
    )

    # The session's uncommitted work: a dirty tracked file plus an untracked
    # new file.
    (worktree / _TRACKED_PATH).write_text("session change\n", encoding="utf-8")
    (worktree / _UNTRACKED_PATH).write_text(
        "brand new session file\n", encoding="utf-8"
    )
    return {"remote": remote, "main": main, "worktree": worktree, "branch": branch}


class _RecordingLifecycle:
    """Stand-in for ``StatusLifecycle`` that records every transition."""

    transitions: list[tuple[str, str, str | None]] = []
    entered: list[tuple[str, str | None]] = []

    def __init__(self, work_item_id, target_stage=None, assignee=None, **kwargs):
        self.work_item_id = work_item_id
        self.target_stage = target_stage
        self.assignee = assignee

    def __enter__(self):
        type(self).entered.append((self.work_item_id, self.target_stage))
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None and self.target_stage:
            type(self).transitions.append(
                (self.work_item_id, "completed", self.target_stage)
            )
        return False

    @classmethod
    def update_status(cls, work_item_id, status, **kwargs):
        cls.transitions.append((work_item_id, status, kwargs.get("stage")))

    @staticmethod
    def show(work_item_id):
        return {"workItem": {"status": "completed", "stage": "in_review"}}


def _reverting_refactor(work_item_id, cwd):
    """Stub refactor step: revert the session's tracked file, drop the new one."""
    repo = Path(cwd)
    gs.run_git(repo, ["checkout", "--", _TRACKED_PATH], check=True)
    untracked = repo / _UNTRACKED_PATH
    if untracked.exists():
        untracked.unlink()
    return {"success": True, "report": {"skipped": False, "reverted": 2}}


def _noop_refactor(work_item_id, cwd):
    """Stub refactor step that leaves the session's changes untouched."""
    return {"success": True, "report": {"skipped": False}}


def _run_finish(implement_mod, sandbox: dict, *, refactor) -> dict:
    """Drive production ``phase_finish`` over the real-git sandbox.

    Only external boundaries are stubbed: the work item store
    (``read_state`` / ``StatusLifecycle`` / ``wl_add_comment``), the build and
    gate runners, the push, worktree removal and the parent-branch sync. Git
    itself runs in the sandbox so the refactor snapshot/detect helpers observe a
    real repository.
    """
    worktree = sandbox["worktree"]
    state = implement_mod.ImplementState(
        work_item_id=_WORK_ITEM_ID,
        worktree_path=str(worktree),
        repo_root=str(sandbox["main"]),
        parent_branch="dev",
        started_at="2026-01-01T00:00:00Z",
    )
    comments: list[str] = []
    _RecordingLifecycle.transitions = []
    _RecordingLifecycle.entered = []

    def _add_comment(work_item_id, comment, **kwargs):
        comments.append(comment)
        return True

    gate_result = {
        "success": True,
        "failures": [],
        "skipped": False,
        "tooling": "pytest",
        "scope": "changed",
        "notices": [],
    }
    gate_tree = {
        "tree": "abc1234",
        "scope": "changed",
        "index_unchanged": True,
        "available": True,
    }
    prelock = {
        "attempted": False,
        "scope": "full",
        "fingerprint_kind": "tree",
        "tree": "abc1234",
        "lock_held": False,
        "success": True,
        "skipped": False,
        "cached": False,
        "reused": False,
        "seconds": 0.0,
        "skipped_reason": "test_stub",
    }
    post_push_green = {
        "verdict": implement_mod.POST_PUSH_VERDICT_GREEN,
        "success": True,
        "executed": False,
        "reason": "",
        "entries": [],
    }
    not_landed = {
        "verified": False,
        "commit": None,
        "resolved_commit": None,
        "target": "refs/remotes/origin/dev",
        "origin_tip": None,
        "fetched": False,
    }
    landed = {
        "verified": True,
        "commit": "abc1234",
        "resolved_commit": "abc1234",
        "target": "refs/remotes/origin/dev",
        "origin_tip": "abc1234",
        "fetched": True,
    }

    patches = [
        mock.patch.object(
            implement_mod, "_discover_worktree", return_value=str(worktree)
        ),
        mock.patch.object(implement_mod, "read_state", return_value=state),
        mock.patch.object(
            implement_mod, "_worktree_placement_violation", return_value=None
        ),
        mock.patch.object(implement_mod, "run_refactor", new=refactor),
        mock.patch.object(
            implement_mod,
            "run_build",
            return_value={
                "success": True,
                "exit_code": 0,
                "stderr": "",
                "stdout": "",
                "skipped": True,
            },
        ),
        mock.patch.object(
            implement_mod,
            "run_gate_suite",
            side_effect=lambda *a, **k: (dict(gate_result), dict(gate_tree)),
        ),
        mock.patch.object(
            implement_mod,
            "resolve_prelock_full_suite_verdict",
            return_value=dict(prelock),
        ),
        mock.patch.object(
            implement_mod,
            "stage_tested_tree",
            return_value={
                "success": True,
                "tree": "abc1234",
                "expected": "abc1234",
                "verified": True,
            },
        ),
        mock.patch.object(implement_mod, "_stale_shared_resolution", return_value=None),
        mock.patch.object(
            implement_mod, "acquire_main_checkout_lock", return_value=(999, None)
        ),
        mock.patch.object(implement_mod, "_release_main_checkout_lock"),
        mock.patch.object(implement_mod, "wl_add_comment", side_effect=_add_comment),
        mock.patch.object(implement_mod, "StatusLifecycle", _RecordingLifecycle),
        mock.patch.object(implement_mod, "_surface_postfix_prose"),
        mock.patch.object(implement_mod, "_commit_is_on_origin_dev", return_value=not_landed),
        mock.patch.object(implement_mod, "git_push_to_dev", return_value=True),
        mock.patch.object(
            implement_mod, "_assert_commit_on_origin_dev", return_value=landed
        ),
        mock.patch.object(implement_mod, "_assert_push_subject"),
        mock.patch.object(
            implement_mod,
            "_resolve_post_push_verification",
            return_value=post_push_green,
        ),
        mock.patch.object(
            implement_mod,
            "_fast_forward_local_dev_for_push",
            return_value={
                "method": "deferred",
                "success": True,
                "advanced": False,
                "commit": "abc1234",
                "own_churn": [],
            },
        ),
        mock.patch.object(
            implement_mod,
            "_sync_parent_branch",
            return_value={"method": "skipped", "success": True},
        ),
        mock.patch.object(implement_mod, "cleanup_worktree_processes", return_value={}),
        mock.patch.object(implement_mod, "remove_state"),
        mock.patch.object(implement_mod, "_remove_worktree", return_value=True),
        mock.patch.object(implement_mod, "_comment_already_recorded", return_value=False),
    ]

    for patcher in patches:
        patcher.start()
    try:
        report = implement_mod.phase_finish(_WORK_ITEM_ID, json_output=True)
    finally:
        for patcher in reversed(patches):
            patcher.stop()

    report["_test_comments"] = comments
    return report


def _refactor_step_or_xfail(report: dict, *, needs_detection: bool) -> dict:
    """Return ``report["steps"]["refactor"]``; xfail while unimplemented."""
    step = report.get("steps", {}).get("refactor")
    assert isinstance(step, dict), f"missing refactor report step: {report!r}"
    if needs_detection and "reverted_paths" not in step:
        pytest.xfail(
            "finish does not report refactor reverted_paths yet "
            f"({_IMPLEMENTATION_ITEM}): refactor step was {step!r}"
        )
    return step


# ---------------------------------------------------------------------------
# Finish-report wiring tests
# ---------------------------------------------------------------------------


def test_finish_report_names_refactor_reverted_paths(implement_mod, finish_sandbox):
    """AC3: the finish report names the path the refactor step reverted."""
    report = _run_finish(
        implement_mod, finish_sandbox, refactor=_reverting_refactor
    )
    refactor_step = _refactor_step_or_xfail(report, needs_detection=True)

    assert _TRACKED_PATH in refactor_step["reverted_paths"], (
        "the refactor step must report the tracked path it restored to HEAD: "
        f"{refactor_step!r}"
    )


def test_no_commit_refusal_names_refactor_reverted_paths(
    implement_mod, finish_sandbox
):
    """AC4: the no_commit_no_signal refusal message and comment name the path."""
    report = _run_finish(
        implement_mod, finish_sandbox, refactor=_reverting_refactor
    )
    refactor_step = _refactor_step_or_xfail(report, needs_detection=True)

    assert _TRACKED_PATH in refactor_step["reverted_paths"], refactor_step
    assert report["success"] is False, report
    assert report["steps"]["commit"]["reason"] == "no_commit_no_signal", report
    assert _TRACKED_PATH in report["message"], (
        "the finish refusal message must name the reverted path(s): "
        f"{report['message']!r}"
    )
    refusal_comments = [
        body
        for body in report["_test_comments"]
        if "no_commit_no_signal" in body
    ]
    assert refusal_comments, report["_test_comments"]
    assert any(_TRACKED_PATH in body for body in refusal_comments), (
        "the work log refusal comment must name the reverted path(s): "
        f"{refusal_comments!r}"
    )


def test_unchanged_refactor_step_reports_no_reverts_and_keeps_report_shape(
    implement_mod, finish_sandbox
):
    """AC5 control: an untouched refactor step leaves reverted_paths empty.

    With the session's change left intact the finish commits it as usual; the
    refactor report keeps its existing success/report payload alongside empty
    revert-detection fields.
    """
    report = _run_finish(implement_mod, finish_sandbox, refactor=_noop_refactor)
    refactor_step = _refactor_step_or_xfail(report, needs_detection=True)

    assert refactor_step["reverted_paths"] == [], refactor_step
    assert refactor_step.get("changed_paths", []) == [], refactor_step
    assert refactor_step.get("removed_untracked", []) == [], refactor_step
    # Advisory refactor semantics unchanged: the stub's success/report survive
    # and the finish proceeds to commit and finalise.
    assert refactor_step["success"] is True, refactor_step
    assert "report" in refactor_step, refactor_step
    assert report["success"] is True, report.get("message")
    assert report["steps"]["commit"]["committed"] is True, (
        f"the untouched session change must be committed: {report['steps'].get('commit')!r}"
    )
    # The standard finish report shape is otherwise unchanged.
    for step in ("refactor", "build", "tests", "commit", "push"):
        assert step in report["steps"], (
            f"finish report lost its {step!r} step: {sorted(report['steps'])}"
        )
