"""Regression tests: finalise a commit already pushed to origin/dev after a rebase.

Work item **WL-0MXWTSNRC000TWB6** (*finish: finalise a commit already pushed to
origin/dev after a rebase*).

The contract these tests pin: when a dev-push is rejected as
non-fast-forward, ``finish`` rebases and retries; the post-push full-suite
verification is keyed on the pushed commit's tree, so the rebased tree has no
cached verdict and the run refuses ``push_landed_but_unverified`` while the
commit stays on ``origin/dev``. Once the operator populates the tree-keyed
cache (``run_tests.py --scope full --type full --gate-commit <sha>``) and
re-runs ``finish``, the commit is **no longer ahead** of
``origin/<parent_branch>`` — the ordinary :func:`implement._commit_attribution`
reports nothing and the run must not strand the item at ``open`` with
``no_commit_no_signal``.

Coverage:

- ``test_already_pushed_item_commit_converges_when_tree_green`` — AC1: a clean
  worktree whose attributable commit is already on ``origin/dev`` **and** whose
  pushed tree carries a green tree-keyed full-suite verdict finalises
  (``completed``/``in_review``) as ``already_pushed_rebase_recovery`` without
  re-pushing.
- ``test_already_pushed_commit_missing_verdict_converges_with_notice`` —
  SA-0MXT6B09B004PNSH AC1: the same shape with **no** tree-keyed entry
  converges with a recorded missing-verdict notice (the dev-push gate ran when
  the commit landed; audit re-verifies, F3).
- ``test_already_pushed_commit_red_tree_verdict_still_refuses`` —
  SA-0MXT6B09B004PNSH AC3 (fail-closed): a **red** tree-keyed verdict for the
  commit's exact tree still refuses ``no_commit_no_signal``.
- ``test_verdict_keyed_on_another_tree_does_not_count_green`` /
  ``test_change_set_entry_does_not_count_as_tree_verdict`` — AC4 (fail-closed
  evidence): an entry keyed on another tree or a change-set mirror never
  counts as the commit tree's green verdict.
- ``test_worktree_without_any_attributable_commit_still_refuses`` — AC2: a
  clean worktree with no attributable commit anywhere (ahead of *or* on
  ``origin/dev``) still refuses ``no_commit_no_signal``; an ambient commit on
  ``origin/dev`` from another item is never claimed.
- ``test_convergence_requires_remote_verified_landing`` — the convergence
  helper returns ``None`` when the commit is not remote-verified on
  ``origin/<parent_branch>``, even with a green tree-keyed verdict cached.

The real ``phase_finish`` state machine is driven over a real throwaway git
repository (a bare ``origin`` plus a main checkout and a linked worktree), so
every commit, tree and ancestry check is genuine; only the expensive, network
and lifecycle boundaries are patched, following the
``test_finish_interruption_recovery`` harness style.
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))

import test_cache

from skill.implement.scripts import implement
from skill.shared import git_sandbox as gs

#: The synthetic work item every test drives.
_ITEM_ID = "SA-ALREADYPUSH"
#: The worktree branch finish forks from ``dev``.
_BRANCH = f"wl-{_ITEM_ID}-rebase-recovery"


def _git(repo: Path, *args: str) -> str:
    return gs.run_git(repo, args, check=True).stdout


def _build_result() -> dict:
    return {
        "success": True,
        "stdout": "no build",
        "stderr": "",
        "exit_code": 0,
        "skipped": True,
    }


def _tests_result() -> dict:
    return {
        "success": True,
        "failures": [],
        "skipped": False,
        "tooling": "suite",
        "scope": "changed",
        "notices": [],
    }


def _cleanup_result() -> dict:
    return {"method": "wl_cleanup_worktree", "terminated": 0, "warning": ""}


def _green_verification() -> dict:
    return {
        "verdict": implement.POST_PUSH_VERDICT_GREEN,
        "success": True,
        "executed": False,
        "reason": "",
        "entries": [],
    }


# ---------------------------------------------------------------------------
# Fixtures: real git repositories modelling the post-rebase incident
# ---------------------------------------------------------------------------


def _sandbox(tmp_path: Path, *, item_commit: bool) -> tuple[Path, Path, str]:
    """Build a main checkout on ``dev`` with a clean linked worktree.

    With *item_commit* the ``dev`` branch carries one commit whose message
    references the item and it is **pushed** to ``origin/dev`` — the
    post-rebase shape: the worktree is clean, ``0`` commits ahead of
    ``origin/dev``, and the item's commit is published there. Without it, only
    an ambient ``base`` commit exists, so nothing anywhere is attributable.

    Returns:
        ``(main_checkout, worktree, full_commit_hash)`` — the hash is empty
        when *item_commit* is false.
    """
    origin = gs.init_bare_remote(tmp_path / "origin.git")
    main = gs.init_repo(tmp_path / "main")
    # A real checkout carries ``.worklog/``, which pins the test cache to
    # ``<main>/.worklog/cache`` — the same namespace the run's cache queries
    # resolve once the finish lock has created the directory.
    (main / ".worklog").mkdir()
    (main / "README.md").write_text("base\n", encoding="utf-8")
    (main / ".gitignore").write_text(
        ".implement_state.json\n.worklog/\n", encoding="utf-8"
    )
    gs.commit_all(main, "base")
    gs.add_remote(main, "origin", str(origin))
    gs.run_git(main, ["push", "-q", "origin", "dev"], check=True)

    full = ""
    if item_commit:
        # The item's commit lands on dev **and** origin/dev (the rebase
        # recovery already pushed it); the message references the item.
        (main / "feature.txt").write_text("work\n", encoding="utf-8")
        full = gs.commit_all(main, f"{_ITEM_ID}: Implementation complete")
        gs.run_git(main, ["push", "-q", "origin", "dev"], check=True)

    worktree = gs.add_worktree(
        main, tmp_path / "wt" / _BRANCH, _BRANCH, base="dev"
    )
    return main, worktree, full


def _seed_green_tree_verdict(main: Path, commit: str, monkeypatch) -> str:
    """Record a green tree-keyed full-suite verdict for *commit*'s tree.

    Mirrors the documented recovery (``run_tests.py --scope full --type full
    --gate-commit <sha>``): a full-scope, exit-0 entry keyed on the pushed
    commit's tree with ``fingerprint_kind="tree"``. The suite command is
    monkeypatched so the hermetic fixture resolves one deterministic command.
    """
    tree = _git(main, "rev-parse", f"{commit}^{{tree}}").strip()
    command = implement.PYTEST_CMD
    test_cache.store(
        command,
        tree,
        cwd=str(main),
        stdout="1 passed\n",
        stderr="",
        exit_code=0,
        scope="full",
        fingerprint_kind=test_cache.FINGERPRINT_KIND_TREE,
    )
    monkeypatch.setattr(
        implement, "_resolve_full_suite_commands", lambda cwd: [command]
    )
    return tree


def _seed_red_tree_verdict(main: Path, commit: str, monkeypatch) -> str:
    """Record a red tree-keyed full-suite verdict for *commit*'s tree."""
    tree = _git(main, "rev-parse", f"{commit}^{{tree}}").strip()
    command = implement.PYTEST_CMD
    test_cache.store(
        command,
        tree,
        cwd=str(main),
        stdout="1 failed\n",
        stderr="",
        exit_code=1,
        scope="full",
        fingerprint_kind=test_cache.FINGERPRINT_KIND_TREE,
    )
    monkeypatch.setattr(
        implement, "_resolve_full_suite_commands", lambda cwd: [command]
    )
    return tree


# ---------------------------------------------------------------------------
# Harness: the real phase_finish over a modelled store and real git
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _finish_harness(worktree: Path, main: Path):
    """Drive ``phase_finish`` with real git and patched lifecycle boundaries.

    ``git_commit``, the attribution helpers and the ancestry checks run for
    real against the fixture repository (the bare ``origin`` makes
    ``git fetch origin dev`` offline-capable), so the already-pushed recovery
    genuinely crosses the commit and ancestry boundaries.
    """
    state = implement.ImplementState(
        work_item_id=_ITEM_ID,
        worktree_path=str(worktree),
        repo_root=str(main),
        parent_branch="dev",
    )
    item: dict = {
        "status": "in-progress",
        "stage": "plan_complete",
        "assignee": "implement",
    }
    comments: list[dict] = []
    updates: list[tuple[tuple, dict]] = []

    def _update_status(work_item_id, *args, **kwargs):
        updates.append((args, kwargs))
        status = args[0] if args else kwargs.get("status")
        if status is not None:
            item["status"] = str(status)
        stage = kwargs.get("stage")
        if stage is not None:
            item["stage"] = str(stage)
        if kwargs.get("assignee") is not None:
            item["assignee"] = str(kwargs["assignee"])
        return {"success": True}

    def _add_comment(work_item_id, body):
        comments.append({"comment": str(body), "author": "implement"})
        return True

    def _show(work_item_id, **kwargs):
        return {
            "workItem": dict(item),
            "comments": [dict(entry) for entry in comments],
        }

    push = MagicMock(return_value=True)

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(
                implement, "_discover_worktree", return_value=str(worktree)
            )
        )
        stack.enter_context(patch.object(implement, "read_state", return_value=state))
        stack.enter_context(
            patch.object(implement, "_worktree_placement_violation", return_value=None)
        )
        stack.enter_context(
            patch.object(implement, "run_build", return_value=_build_result())
        )
        stack.enter_context(
            patch.object(
                implement,
                "run_gate_suite",
                return_value=(
                    _tests_result(),
                    {
                        "tree": "abc1234",
                        "scope": "changed",
                        "cached": False,
                        "index_unchanged": True,
                    },
                ),
            )
        )
        # The pre-lock dev-push full-suite gate is an expensive boundary: a
        # green verdict is returned as it would be for a verified tree. The
        # convergence under test resolves the pushed-tree cache entry itself.
        stack.enter_context(
            patch.object(
                implement,
                "resolve_prelock_full_suite_verdict",
                return_value={
                    "attempted": False,
                    "reused": False,
                    "success": True,
                    "cached": False,
                    "skipped": False,
                    "verdict": "green",
                    "tree": "abc1234",
                    "tooling": "suite",
                    "failures": [],
                    "notices": [],
                    "seconds": 0.0,
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "stage_tested_tree",
                return_value={
                    "success": True,
                    "tree": "abc1234",
                    "expected": "abc1234",
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "_fast_forward_local_dev_for_push",
                return_value={"success": True, "own_churn": [], "method": "stub"},
            )
        )
        stack.enter_context(patch.object(implement, "_assert_push_subject"))
        stack.enter_context(patch.object(implement, "git_push_to_dev", push))
        stack.enter_context(
            patch.object(
                implement,
                "_resolve_post_push_verification",
                return_value=_green_verification(),
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "_route_post_push_failure_to_triage",
                return_value={"success": True},
            )
        )
        stack.enter_context(
            patch.object(
                implement, "cleanup_worktree_processes", return_value=_cleanup_result()
            )
        )
        stack.enter_context(patch.object(implement, "remove_state"))
        stack.enter_context(
            patch.object(implement, "_remove_worktree", return_value=True)
        )
        stack.enter_context(
            patch.object(
                implement,
                "_sync_parent_branch",
                return_value={"method": "skipped", "success": True},
            )
        )
        stack.enter_context(
            patch.object(implement, "wl_add_comment", side_effect=_add_comment)
        )
        stack.enter_context(patch.object(implement, "_surface_postfix_prose"))
        stack.enter_context(
            patch.object(
                implement.StatusLifecycle,
                "update_status",
                MagicMock(side_effect=_update_status),
            )
        )
        stack.enter_context(
            patch.object(
                implement.StatusLifecycle, "show", MagicMock(side_effect=_show)
            )
        )
        yield SimpleNamespace(
            run=lambda: implement.phase_finish(
                _ITEM_ID, json_output=True, no_refactor=True
            ),
            comments=comments,
            updates=updates,
            push=push,
        )


def _comment_bodies(comments: list[dict]) -> list[str]:
    return [str(entry.get("comment", "")) for entry in comments]


def _with_prefix(comments: list[dict], prefix: str) -> list[str]:
    return [body for body in _comment_bodies(comments) if body.startswith(prefix)]


@pytest.fixture(autouse=True)
def _isolated_finish_state(monkeypatch):
    """Keep the module-level finish globals and deferral env per test."""
    monkeypatch.delenv(implement.DRIVE_RECURSION_ENV, raising=False)
    monkeypatch.delenv(implement.KEEP_WORKTREE_ENV, raising=False)
    monkeypatch.setattr(implement, "_finish_progress_global", {}, raising=False)
    monkeypatch.setattr(implement, "_keep_worktree_global", False, raising=False)
    monkeypatch.setattr(implement, "_child_lock_global", None, raising=False)
    yield


# ---------------------------------------------------------------------------
# AC1 — an already-published, tree-green item commit converges
# ---------------------------------------------------------------------------


def test_already_pushed_item_commit_converges_when_tree_green(
    tmp_path, monkeypatch
):
    """AC1: the stuck item finalises instead of refusing ``no_commit_no_signal``.

    The worktree is clean and ``0`` commits ahead of ``origin/dev`` (the
    rebase recovery already pushed the commit), and the pushed tree carries a
    green tree-keyed full-suite verdict. ``finish`` must attribute the
    published commit, converge as ``already_pushed_rebase_recovery`` without
    re-pushing, and write the terminal transition.
    """
    main, worktree, full = _sandbox(tmp_path, item_commit=True)
    tree = _seed_green_tree_verdict(main, full, monkeypatch)

    # Pre-conditions (guard against a vacuous test): clean tree, nothing ahead
    # of origin/dev, the item commit is published there, and the seeded entry
    # resolves as a green tree-keyed verdict.
    assert _git(worktree, "status", "--porcelain").strip() == ""
    assert _git(worktree, "rev-list", "--count", "origin/dev..HEAD").strip() == "0"
    assert full in _git(worktree, "rev-parse", "origin/dev")
    assert implement._pushed_tree_green_verdict_present(str(main), full) is True

    with _finish_harness(worktree, main) as harness:
        report = harness.run()

    assert report["success"] is True, report["message"]

    commit_step = report["steps"]["commit"]
    assert commit_step["created"] is False, "the recovery must not create a commit"
    assert commit_step["attributed"] == "already_pushed_rebase_recovery"
    assert commit_step["hash"] == full
    assert commit_step["green_tree_verdict"] is True
    assert commit_step["tree_verdict"] == "green"
    assert commit_step["missing_verdict_notice"] == ""
    assert implement._pushed_tree_verdict_state(str(main), full) == "green"

    # The commit was already published: no re-push, and the push step records
    # the remote-verified already_pushed outcome.
    harness.push.assert_not_called()
    push_step = report["steps"]["push"]
    assert push_step["outcome"] == "already_pushed", push_step

    # One completion comment naming the published commit.
    completion = _with_prefix(
        harness.comments, implement.COMPLETION_COMMENT_MARKER
    )
    assert len(completion) == 1, completion
    assert full in completion[0]

    # The terminal transition was written and read back.
    assert any(
        kwargs.get("status") == "completed"
        and kwargs.get("stage") == "in_review"
        for _args, kwargs in harness.updates
    )
    assert report["steps"]["status_readback"]["success"] is True
    # The green verdict was keyed on the pushed commit's tree.
    assert tree == _git(main, "rev-parse", f"{full}^{{tree}}").strip()


# ---------------------------------------------------------------------------
# AC1 — the attributable commit is behind a newer origin/dev tip
# ---------------------------------------------------------------------------


def test_already_pushed_commit_behind_dev_tip_converges(tmp_path, monkeypatch):
    """AC1: the attributable commit is an *ancestor* of origin/dev, not its tip.

    After the item's commit landed on ``dev``, another commit advanced the
    branch, so the retained clean worktree (``HEAD`` still at the item's
    commit) is now behind ``origin/dev``. ``finish`` must still resolve the
    attributable commit from the branch history, remote-verify it as an
    ancestor of ``origin/dev``, converge as ``already_pushed`` (reporting the
    commit hash) and write the terminal transition instead of refusing
    ``no_commit_no_signal``.
    """
    main, worktree, full = _sandbox(tmp_path, item_commit=True)
    # Another item lands on dev after ours: the item commit is now behind the
    # tip rather than the tip itself.
    (main / "later.txt").write_text("later work\n", encoding="utf-8")
    later = gs.commit_all(main, "other-item: Implementation complete")
    gs.run_git(main, ["push", "-q", "origin", "dev"], check=True)
    _seed_green_tree_verdict(main, full, monkeypatch)

    # Pre-conditions (guard against a vacuous test): clean behind-the-tip
    # worktree whose HEAD is the item commit, strictly behind origin/dev.
    assert _git(worktree, "status", "--porcelain").strip() == ""
    assert _git(worktree, "rev-list", "--count", "origin/dev..HEAD").strip() == "0"
    assert _git(worktree, "rev-parse", "HEAD").strip() == full
    assert _git(main, "rev-parse", "origin/dev").strip() == later
    assert later != full
    assert implement._pushed_tree_green_verdict_present(str(main), full) is True

    with _finish_harness(worktree, main) as harness:
        report = harness.run()

    assert report["success"] is True, report["message"]

    commit_step = report["steps"]["commit"]
    assert commit_step["created"] is False, "the recovery must not create a commit"
    assert commit_step["attributed"] == "already_pushed_rebase_recovery"
    assert commit_step["hash"] == full

    # Already published: no re-push, and the push step records the
    # remote-verified already_pushed outcome naming the commit.
    harness.push.assert_not_called()
    push_step = report["steps"]["push"]
    assert push_step["outcome"] == "already_pushed", push_step
    assert push_step["hash"] == full

    # One completion comment naming the published commit, and the terminal
    # transition written and read back.
    completion = _with_prefix(
        harness.comments, implement.COMPLETION_COMMENT_MARKER
    )
    assert len(completion) == 1, completion
    assert full in completion[0]
    assert any(
        kwargs.get("status") == "completed"
        and kwargs.get("stage") == "in_review"
        for _args, kwargs in harness.updates
    )
    assert report["steps"]["status_readback"]["success"] is True


# ---------------------------------------------------------------------------
# AC1 — missing tree-keyed verdict converges with a recorded notice
# ---------------------------------------------------------------------------


def test_already_pushed_commit_missing_verdict_converges_with_notice(
    tmp_path, monkeypatch
):
    """SA-0MXT6B09B004PNSH AC1: a *missing* tree-keyed verdict converges.

    The item commit is published on ``origin/dev`` but its tree has **no**
    tree-keyed full-suite cache entry (the post-push verification could not
    find one): a plain ``finish`` re-run must converge as
    ``already_pushed_rebase_recovery`` naming the commit, record the
    missing-verdict notice in the commit step, the report and the completion
    comment, skip the re-push and write the terminal transition.
    """
    main, worktree, full = _sandbox(tmp_path, item_commit=True)
    # Resolve the deterministic suite command but seed no cache entry.
    monkeypatch.setattr(
        implement,
        "_resolve_full_suite_commands",
        lambda cwd: [implement.PYTEST_CMD],
    )
    assert implement._pushed_tree_verdict_state(str(main), full) == "missing"
    assert implement._pushed_tree_green_verdict_present(str(main), full) is False

    with _finish_harness(worktree, main) as harness:
        report = harness.run()

    assert report["success"] is True, report["message"]

    commit_step = report["steps"]["commit"]
    assert commit_step["created"] is False, "the recovery must not create a commit"
    assert commit_step["attributed"] == "already_pushed_rebase_recovery"
    assert commit_step["hash"] == full
    assert commit_step["tree_verdict"] == "missing"
    assert commit_step["green_tree_verdict"] is False
    notice = commit_step["missing_verdict_notice"]
    assert notice, commit_step
    assert full in notice
    assert any(notice in notice_text for notice_text in commit_step.get("notices", []))

    # Already published: no re-push, the push step records already_pushed.
    harness.push.assert_not_called()
    assert report["steps"]["push"]["outcome"] == "already_pushed"

    # The notice is carried by the completion comment and the terminal
    # transition is written and read back.
    completion = _with_prefix(
        harness.comments, implement.COMPLETION_COMMENT_MARKER
    )
    assert len(completion) == 1, completion
    assert full in completion[0]
    assert "Missing tree-keyed full-suite verdict" in completion[0]
    assert any(
        kwargs.get("status") == "completed"
        and kwargs.get("stage") == "in_review"
        for _args, kwargs in harness.updates
    )
    assert report["steps"]["status_readback"]["success"] is True


# ---------------------------------------------------------------------------
# AC1 (fail-closed) — a red tree-keyed verdict still refuses
# ---------------------------------------------------------------------------


def test_already_pushed_commit_red_tree_verdict_still_refuses(
    tmp_path, monkeypatch
):
    """SA-0MXT6B09B004PNSH AC3: a *red* tree-keyed verdict still refuses.

    The item commit is published on ``origin/dev`` and its exact tree carries
    a red tree-keyed full-suite verdict: a known-red tree is never finalised —
    no terminal write, no completion comment, no re-push. Since
    SA-0MY305LUY004GLJL the refusal is the cached-red finish fail-fast: the
    unchanged tree's cached red refuses before the build and the gate,
    naming the ``--force-rerun`` / ``--no-cache`` overrides.
    """
    main, worktree, full = _sandbox(tmp_path, item_commit=True)
    tree = _seed_red_tree_verdict(main, full, monkeypatch)
    assert tree == _git(main, "rev-parse", f"{full}^{{tree}}").strip()
    assert implement._pushed_tree_verdict_state(str(main), full) == "red"
    assert (
        implement._already_pushed_commit_convergence(
            str(main), str(worktree), _ITEM_ID, "dev"
        )
        is None
    )

    with _finish_harness(worktree, main) as harness:
        report = harness.run()

    assert report["success"] is False, report
    # The refusal is the cached-red fast path (SA-0MY305LUY004GLJL): it fires
    # before the build/gate for the unchanged tree, so the commit step's
    # ordinary `no_commit_no_signal` refusal is never reached.
    assert report["steps"]["cached_red_refusal"]["tree"] == tree
    assert "--force-rerun" in report["message"]
    harness.push.assert_not_called()
    assert not _with_prefix(
        harness.comments, implement.COMPLETION_COMMENT_MARKER
    )
    assert not any(
        kwargs.get("status") == "completed" for _args, kwargs in harness.updates
    )


# ---------------------------------------------------------------------------
# AC4 (fail-closed evidence) — other-tree and change-set entries never count
# ---------------------------------------------------------------------------


def test_verdict_keyed_on_another_tree_does_not_count_green(
    tmp_path, monkeypatch
):
    """SA-0MXT6B09B004PNSH AC4: a green verdict for a *different* tree is a miss.

    A green tree-keyed verdict seeded for the base commit's tree (not the
    item commit's tree) must not be treated as the published commit's green
    proof: the state is ``missing`` (converges with the notice), never green.
    """
    main, worktree, full = _sandbox(tmp_path, item_commit=True)
    base = _git(main, "rev-parse", "dev~1").strip()
    base_tree = _git(main, "rev-parse", f"{base}^{{tree}}").strip()
    item_tree = _git(main, "rev-parse", f"{full}^{{tree}}").strip()
    assert base_tree != item_tree
    command = implement.PYTEST_CMD
    test_cache.store(
        command,
        base_tree,
        cwd=str(main),
        stdout="1 passed\n",
        stderr="",
        exit_code=0,
        scope="full",
        fingerprint_kind=test_cache.FINGERPRINT_KIND_TREE,
    )
    monkeypatch.setattr(
        implement, "_resolve_full_suite_commands", lambda cwd: [command]
    )

    assert implement._pushed_tree_verdict_state(str(main), full) == "missing"
    assert implement._pushed_tree_green_verdict_present(str(main), full) is False

    convergence = implement._already_pushed_commit_convergence(
        str(main), str(worktree), _ITEM_ID, "dev"
    )
    assert convergence is not None, convergence
    assert convergence["tree_verdict"] == "missing"
    assert convergence["missing_verdict_notice"]


def test_change_set_entry_does_not_count_as_tree_verdict(
    tmp_path, monkeypatch
):
    """SA-0MXT6B09B004PNSH AC4: a change-set mirror never counts as the tree key.

    A green full-suite entry stored under the *change-set* fingerprint kind
    (even keyed on the commit's tree value) is not a direct tree-keyed
    full-suite verdict: the state stays ``missing`` (converges with notice).
    """
    main, worktree, full = _sandbox(tmp_path, item_commit=True)
    tree = _git(main, "rev-parse", f"{full}^{{tree}}").strip()
    command = implement.PYTEST_CMD
    test_cache.store(
        command,
        tree,
        cwd=str(main),
        stdout="1 passed\n",
        stderr="",
        exit_code=0,
        scope="full",
        fingerprint_kind=test_cache.FINGERPRINT_KIND_CHANGE_SET,
    )
    monkeypatch.setattr(
        implement, "_resolve_full_suite_commands", lambda cwd: [command]
    )

    assert implement._pushed_tree_verdict_state(str(main), full) == "missing"
    assert implement._pushed_tree_green_verdict_present(str(main), full) is False

    convergence = implement._already_pushed_commit_convergence(
        str(main), str(worktree), _ITEM_ID, "dev"
    )
    assert convergence is not None, convergence
    assert convergence["tree_verdict"] == "missing"
    assert convergence["missing_verdict_notice"]


# ---------------------------------------------------------------------------
# AC2 — nothing attributable anywhere: still refused
# ---------------------------------------------------------------------------


def test_worktree_without_any_attributable_commit_still_refuses(
    tmp_path, monkeypatch
):
    """AC2: a genuinely work-less worktree is never finalised.

    No commit — ahead of *or* on ``origin/dev`` — references the item, so the
    convergence helper finds nothing and the ordinary ``no_commit_no_signal``
    refusal applies; an ambient commit from another item is never claimed.
    """
    main, worktree, _ = _sandbox(tmp_path, item_commit=False)
    monkeypatch.setattr(
        implement,
        "_resolve_full_suite_commands",
        lambda cwd: [implement.PYTEST_CMD],
    )

    with _finish_harness(worktree, main) as harness:
        report = harness.run()

    assert report["success"] is False, report
    assert report["steps"]["commit"]["reason"] == "no_commit_no_signal"
    assert report["steps"]["commit"]["hash"] == ""
    harness.push.assert_not_called()
    assert not _with_prefix(
        harness.comments, implement.COMPLETION_COMMENT_MARKER
    )
    assert not any(
        kwargs.get("status") == "completed" for _args, kwargs in harness.updates
    )
    refusal = [
        body
        for body in _comment_bodies(harness.comments)
        if "no_commit_no_signal" in body
    ]
    assert refusal, harness.comments


# ---------------------------------------------------------------------------
# Unit — the convergence helper requires a remote-verified landing
# ---------------------------------------------------------------------------


def test_convergence_requires_remote_verified_landing(tmp_path, monkeypatch):
    """The helper never converges a commit that is not verifiably on origin.

    Even with the item commit reachable from HEAD and a green tree-keyed
    verdict cached, an unverified landing (``verified: False``) returns
    ``None`` so the ordinary refusal path applies.
    """
    main, worktree, full = _sandbox(tmp_path, item_commit=True)
    _seed_green_tree_verdict(main, full, monkeypatch)
    monkeypatch.setattr(
        implement,
        "_commit_is_on_origin_dev",
        lambda *a, **k: {"verified": False},
    )

    assert (
        implement._already_pushed_commit_convergence(
            str(main), str(worktree), _ITEM_ID, "dev"
        )
        is None
    )


def test_convergence_returns_the_published_commit_and_tree(
    tmp_path, monkeypatch
):
    """The helper reports the published commit, its landing evidence and tree."""
    main, worktree, full = _sandbox(tmp_path, item_commit=True)
    tree = _seed_green_tree_verdict(main, full, monkeypatch)

    convergence = implement._already_pushed_commit_convergence(
        str(main), str(worktree), _ITEM_ID, "dev"
    )

    assert convergence is not None, convergence
    assert convergence["commit"] == full
    assert convergence["tree"] == tree
    assert convergence["already_pushed"]["verified"] is True