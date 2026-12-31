"""Regression: a pre-lock red finish must not reset an item already on dev.

Work item **SA-0MXNMJ96N0018JV1** (*Finish can reset an item to open after its
commit is already published on dev*).

The incident shape: a concurrent/parallel ``finish`` (or an earlier,
interrupted run) commits and pushes the item's work to ``origin/dev`` while
this run is still resolving its pre-lock dev-push full-suite verdict. The
verdict comes back red (for example the guarded-root ref move the parallel
commit produces), and the pre-lock failure path reset the item to ``open`` —
so the drive then reset the child's worktree to ``dev`` (the commit was no
longer *ahead* of the parent, so the preservation gate did not refuse) and
re-dispatched work whose commit (``d73a72d7b`` in the observed incident) was
already published.

The contract these tests pin:

* the pre-lock failure path checks the already-published state **before**
  resetting the item to ``open``;
* when a commit attributable to the item is positively remote-verified on
  ``origin/<parent>`` (``_published_item_commit_convergence`` reusing
  ``_commit_message_references`` + ``_commit_is_on_origin_dev``), the item
  converges to the terminal ``completed``/``in_review`` path — never ``open``;
* fail closed: an unattributable or unverified commit never converges, and a
  red pre-lock verdict with nothing attributable published still resets the
  item to ``open``;
* the converged child is terminal, so the drive's failure reconciliation
  records it as terminal instead of resetting the worktree.

Coverage:

- ``test_published_commit_converges_when_attributed_and_verified`` — the
  helper converges on a caller-supplied candidate that passes both gates.
- ``test_unverified_candidate_never_converges`` / ``test_unattributable_
  candidate_never_converges`` — fail-closed on either gate.
- ``test_log_search_discovers_published_item_commit`` — a real git fixture
  (bare origin + main checkout + linked worktree): the commit is discovered
  from ``refs/remotes/origin/dev`` after a real ``git fetch``.
- ``test_log_search_with_nothing_published_returns_none`` — no attributable
  commit on ``origin/dev`` never converges.
- ``test_prelock_red_with_published_commit_converges_to_in_review`` — the real
  ``phase_finish`` state machine over the real git fixture: the red pre-lock
  verdict converges the item to ``completed``/``in_review`` instead of
  resetting it to ``open``, records ``converged_published_commit`` and reports
  success.
- ``test_prelock_red_without_published_commit_still_resets_to_open`` — the
  genuine red-suite abort path is preserved (nothing attributable published ⇒
  reset to ``open``).
- ``test_converged_child_is_terminal_for_drive_reconciliation`` — the
  pushed-then-prelock-red / drive-reset shape: the converged item is terminal
  for ``_reconcile_finish_failure``, so the drive never resets the worktree.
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

from skill.implement.scripts import implement
from skill.shared import git_sandbox as gs

#: The synthetic work item every test drives.
_ITEM_ID = "SA-PRELOCKPUBLISHED"
#: The worktree branch finish forks from ``dev``.
_BRANCH = f"wl-{_ITEM_ID}-prelock-published"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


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


def _red_prelock_verdict() -> dict:
    """The red pre-lock verdict shape the incident reported."""
    return {
        "attempted": True,
        "scope": "full",
        "fingerprint_kind": "tree",
        "tree": "abc1234",
        "lock_held": False,
        "success": False,
        "verdict": "red",
        "reason": "full_suite_red",
        "failure_kind": implement.GATE_FAILURE_INFRASTRUCTURE,
        "detail": "live repo mutation: moved ref",
        "failures": [],
        "notices": [],
        "cached": False,
        "reused": False,
        "seconds": 0.0,
    }


def _sandbox(tmp_path: Path, *, item_commit: bool) -> tuple[Path, Path, str]:
    """Build a main checkout on ``dev`` with a bare origin and linked worktree.

    With *item_commit* the worktree carries one commit whose message
    references the item and that commit is **pushed to ``origin/dev``** — the
    pushed-then-prelock-red shape (a parallel finish published it). Without
    it, only the ambient ``base`` commit exists, so nothing is attributable.

    Returns:
        ``(main_checkout, worktree, item_commit_hash)`` — the hash is empty
        when *item_commit* is false.
    """
    origin = gs.init_bare_remote(tmp_path / "origin.git")
    main = gs.init_repo(tmp_path / "main")
    (main / ".worklog").mkdir()
    (main / "README.md").write_text("base\n", encoding="utf-8")
    (main / ".gitignore").write_text(
        ".implement_state.json\n.worklog/\n", encoding="utf-8"
    )
    gs.commit_all(main, "base")
    gs.add_remote(main, "origin", str(origin))
    gs.run_git(main, ["push", "-q", "origin", "dev"], check=True)
    worktree = gs.add_worktree(main, tmp_path / "wt" / _BRANCH, _BRANCH, base="dev")
    full = ""
    if item_commit:
        (worktree / "feature.txt").write_text("work\n", encoding="utf-8")
        full = gs.commit_all(worktree, f"{_ITEM_ID}: Implementation complete")
        # The parallel finish already published the item's commit.
        gs.run_git(
            worktree, ["push", "-q", "origin", "HEAD:refs/heads/dev"], check=True
        )
    return main, worktree, full


# ---------------------------------------------------------------------------
# Helper: _published_item_commit_convergence
# ---------------------------------------------------------------------------


def test_published_commit_converges_when_attributed_and_verified(tmp_path, monkeypatch):
    """A caller-supplied candidate that attributes and verifies converges."""
    commit = "b" * 40
    landed = {
        "verified": True,
        "resolved_commit": commit,
        "target": "refs/remotes/origin/dev",
        "origin_tip": "c" * 40,
        "fetched": True,
    }
    monkeypatch.setattr(implement, "_commit_message_references", lambda *a, **k: True)
    monkeypatch.setattr(
        implement, "_commit_is_on_origin_dev", lambda *a, **k: dict(landed)
    )

    convergence = implement._published_item_commit_convergence(
        str(tmp_path), str(tmp_path), _ITEM_ID, "dev", candidates=(commit,)
    )

    assert convergence is not None, convergence
    assert convergence["commit"] == commit
    assert convergence["source"] == "caller_candidate"
    assert convergence["already_pushed"]["verified"] is True


def test_unverified_candidate_never_converges(tmp_path, monkeypatch):
    """A commit not positively remote-verified on origin/<parent> never converges."""
    monkeypatch.setattr(implement, "_commit_message_references", lambda *a, **k: True)
    monkeypatch.setattr(
        implement,
        "_commit_is_on_origin_dev",
        lambda *a, **k: {"verified": False, "resolved_commit": "b" * 40},
    )

    assert (
        implement._published_item_commit_convergence(
            str(tmp_path),
            str(tmp_path),
            _ITEM_ID,
            "dev",
            candidates=("b" * 40,),
        )
        is None
    )


def test_unattributable_candidate_never_converges(tmp_path, monkeypatch):
    """A commit whose message does not reference the item is never claimed."""
    called = {"landed": False}

    def _landed(*args, **kwargs):
        called["landed"] = True
        return {"verified": True}

    monkeypatch.setattr(implement, "_commit_message_references", lambda *a, **k: False)
    monkeypatch.setattr(implement, "_commit_is_on_origin_dev", _landed)

    assert (
        implement._published_item_commit_convergence(
            str(tmp_path),
            str(tmp_path),
            _ITEM_ID,
            "dev",
            candidates=("b" * 40,),
        )
        is None
    )
    assert called["landed"] is False, (
        "an unattributable candidate must be rejected before verification"
    )


def test_log_search_discovers_published_item_commit(tmp_path):
    """A real git fixture: the published commit is found on origin/dev."""
    main, worktree, item_commit = _sandbox(tmp_path, item_commit=True)

    convergence = implement._published_item_commit_convergence(
        str(main), str(worktree), _ITEM_ID, "dev"
    )

    assert convergence is not None, convergence
    assert convergence["commit"] == item_commit
    assert convergence["source"] == "origin_parent_log"
    assert convergence["already_pushed"]["verified"] is True


def test_log_search_with_nothing_published_returns_none(tmp_path):
    """Only an unattributable base commit exists — nothing converges."""
    main, worktree, _ = _sandbox(tmp_path, item_commit=False)

    assert (
        implement._published_item_commit_convergence(
            str(main), str(worktree), _ITEM_ID, "dev"
        )
        is None
    )


# ---------------------------------------------------------------------------
# Harness: the real phase_finish over a modelled store and real git
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _finish_harness(worktree: Path, main: Path):
    """Drive ``phase_finish`` with real git and patched lifecycle boundaries.

    Only the pre-lock verdict boundary is stubbed red — the convergence check
    itself (`_commit_message_references`, `_commit_is_on_origin_dev`) runs for
    real against the fixture repository and its bare origin.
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

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(implement, "_discover_worktree", return_value=str(worktree))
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
        stack.enter_context(
            patch.object(
                implement,
                "resolve_prelock_full_suite_verdict",
                return_value=_red_prelock_verdict(),
            )
        )
        stack.enter_context(patch.object(implement, "_surface_postfix_prose"))
        stack.enter_context(
            patch.object(implement, "wl_add_comment", side_effect=_add_comment)
        )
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
            item=item,
        )


@pytest.fixture(autouse=True)
def _isolated_finish_state(monkeypatch):
    """Keep the module-level finish globals and deferral env per test."""
    monkeypatch.delenv(implement.DRIVE_RECURSION_ENV, raising=False)
    monkeypatch.delenv(implement.KEEP_WORKTREE_ENV, raising=False)
    monkeypatch.setattr(implement, "_finish_progress_global", {}, raising=False)
    monkeypatch.setattr(implement, "_keep_worktree_global", False, raising=False)
    monkeypatch.setattr(implement, "_child_lock_global", None, raising=False)
    monkeypatch.delenv(implement.ENV_MERGE_QUEUE, raising=False)
    yield


def _comment_bodies(comments: list[dict]) -> list[str]:
    return [str(entry.get("comment", "")) for entry in comments]


# ---------------------------------------------------------------------------
# AC1/AC2 — the pre-lock red failure path converges a published item
# ---------------------------------------------------------------------------


def test_prelock_red_with_published_commit_converges_to_in_review(tmp_path):
    """A published item's red pre-lock verdict converges instead of resetting.

    The commit is already on ``origin/dev``; the red pre-lock failure path must
    check the published state first and converge the item to
    ``completed``/``in_review`` — never ``open``.
    """
    main, worktree, item_commit = _sandbox(tmp_path, item_commit=True)

    with _finish_harness(worktree, main) as harness:
        report = harness.run()

    assert report["success"] is True, report.get("message")
    assert report["hash"] == item_commit, report
    assert harness.item["status"] == "completed", harness.item
    assert harness.item["stage"] == "in_review", harness.item
    assert all(
        args[0] != "open" if args else kwargs.get("status") != "open"
        for args, kwargs in harness.updates
    ), f"the converged item must never be reset to open: {harness.updates}"

    prelock = report["steps"]["full_suite_prelock"]
    converged = prelock.get("converged_published_commit")
    assert converged is not None, prelock
    assert converged["commit"] == item_commit, converged
    assert converged["source"] == "origin_parent_log", converged
    assert converged["target"] == "refs/remotes/origin/dev", converged

    bodies = _comment_bodies(harness.comments)
    assert any("converging" in body and item_commit in body for body in bodies), bodies


def test_prelock_red_without_published_commit_still_resets_to_open(tmp_path):
    """The genuine red-suite abort (nothing published) still resets to open."""
    main, worktree, _ = _sandbox(tmp_path, item_commit=False)

    with _finish_harness(worktree, main) as harness:
        report = harness.run()

    assert report["success"] is False, report
    assert harness.item["status"] == "open", harness.item
    prelock = report["steps"]["full_suite_prelock"]
    assert prelock.get("converged_published_commit") is None, prelock
    bodies = _comment_bodies(harness.comments)
    assert any("nothing was committed or pushed" in body for body in bodies), bodies


# ---------------------------------------------------------------------------
# AC3 — the pushed-then-prelock-red / drive-reset shape
# ---------------------------------------------------------------------------


def test_converged_child_is_terminal_for_drive_reconciliation(tmp_path):
    """Drive reconciliation sees the converged child as terminal — no reset.

    The drive resets a child's worktree only when its failed ``finish`` left
    it non-terminal. After the convergence the item is ``completed``/
    ``in_review``, so the reconciliation reports terminal and the drive records
    ``terminal-reconciled`` instead of ``reset-for-retry``.
    """
    main, worktree, item_commit = _sandbox(tmp_path, item_commit=True)
    with _finish_harness(worktree, main) as harness:
        report = harness.run()
    assert report["success"] is True, report.get("message")

    with patch.object(implement, "wl_show", return_value=dict(harness.item)):
        reconciliation = implement._reconcile_finish_failure(
            _ITEM_ID, {"message": "stale failure"}, 2
        )

    assert reconciliation["terminal"] is True, reconciliation
    assert reconciliation["status"] == "completed", reconciliation
    assert reconciliation["stage"] == "in_review", reconciliation
