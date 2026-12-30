
# <!-- REFACTOR-SA-0MYAIXP57007QX1D
# smell: unused_import
# severity: critical
# description: Local variable `offending` is assigned to but never used
# -->
"""Session-baseline seal: a resumed child is not blocked by foreign dirt.

Parent SA-0MXK98N5J0078DQ1: a driven child that had already run one session was
permanently unstartable once **any** tracked file in the main checkout changed
afterwards — even when another actor made the change. ``phase_parent`` compared
the main checkout against the child's stored spawn-time session baseline, so
dirt that appeared after the child's session ended was attributed to the child
for ever and the driver refused to resume it (a livelock).

The fix seals the baseline when a session's placement gate **passes**
(``seal_session_baseline`` in ``finish``), and re-captures a sealed baseline on
a later driver pass once no live session holds the child's lock. Both halves of
the contract are pinned here against real git repositories, through the public
``phase_finish`` / ``phase_parent`` verdicts:

* resume-after-foreign-dirt succeeds — a child whose previous session ended
  cleanly at the placement gate is startable again after another actor dirties
  the main checkout;
* an in-session foreign write still fails closed — the child's own stray write
  keeps its unsealed baseline frozen and is still refused, with the existing
  message naming the offending path;
* a **live** session, or a session that never reached a placement-gate verdict
  (crash/timeout), never gets its baseline re-captured — fail closed by design.
"""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from shared import git_sandbox as gs

from skill.implement.scripts import implement
from skill.implement.tests.test_implement_push_from_worktree import (
    _build_result,
    _tests_result,
)

PARENT_BRANCH = "dev"
PARENT_ID = "SA-PARENT00000001"
CHILD_ID = "SA-CHILD0000000001"
CHILD_BRANCH = f"wl-{CHILD_ID}"
TRACKED = "src/app.ts"


@pytest.fixture(autouse=True)
def _isolated_child_lock_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep child-lock probes off the real ``.worklog/locks`` store."""
    monkeypatch.setenv("IMPLEMENT_CHILD_LOCK_DIR", str(tmp_path / "locks"))


# ---------------------------------------------------------------------------
# Real git sandbox: a main checkout with an origin and a child worktree
# ---------------------------------------------------------------------------


@pytest.fixture()
def sandbox(tmp_path: Path) -> dict:
    """A bare origin, a ``dev`` main checkout and a child worktree with work."""
    remote = gs.init_bare_remote(tmp_path / "origin.git")
    main = gs.init_repo(tmp_path / "main", default_branch=PARENT_BRANCH)
    (main / "src").mkdir()
    (main / TRACKED).write_text("export const x = 1;\n", encoding="utf-8")
    (main / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
    gs.commit_all(main, "base commit")
    gs.add_remote(main, "origin", str(remote))
    gs.run_git(main, ["push", "-q", "origin", PARENT_BRANCH], check=True)
    gs.run_git(
        remote, ["symbolic-ref", "HEAD", f"refs/heads/{PARENT_BRANCH}"], check=True
    )

    wt = gs.add_worktree(
        main, tmp_path / CHILD_BRANCH, CHILD_BRANCH, base=PARENT_BRANCH
    )
    (wt / "tests").mkdir()
    (wt / "tests" / "child-work.txt").write_text(
        "child work\n", encoding="utf-8"
    )
    feature = gs.commit_all(wt, f"{CHILD_ID}: work")
    return {
        "tmp": tmp_path,
        "remote": remote,
        "main": main,
        "wt": wt,
        "feature": feature,
    }


def _spawn_baseline(sandbox: dict) -> dict:
    """Record the baseline at a spawn boundary (``start``/``drive`` seam)."""
    record = implement.record_session_baseline(
        sandbox["main"], sandbox["wt"], CHILD_ID, PARENT_BRANCH
    )
    assert record is not None, "the spawn-boundary baseline must record"
    return record


def _foreign_write(sandbox: dict) -> Path:
    """Another actor modifies a tracked file in the main checkout."""
    target = sandbox["main"] / TRACKED
    target.write_text("export const x = 2;\n", encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# phase_finish harness (placement gate + seal left real)
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _phase_finish_harness(sandbox: dict, *, build_result: dict | None = None):
    """Drive ``phase_finish`` with the placement gate and seal left **real**.

    Modelled on ``test_finish_placement_dirty_main_checkout``: build, tests,
    commit, the push boundary, worktree removal and the work-item store are
    stubbed, while the placement gate, the baseline seal and the main-checkout
    guard run against the sandbox's real git repositories.
    """
    main = sandbox["main"]
    wt = sandbox["wt"]
    state = implement.ImplementState(
        work_item_id=CHILD_ID,
        worktree_path=str(wt),
        repo_root=str(main),
        parent_branch=PARENT_BRANCH,
    )

    def pushing_push(cwd, branch, commit_hash=None, **kwargs):
        result = gs.run_git(
            Path(cwd),
            ["push", "-q", "origin", f"{branch}:refs/heads/{PARENT_BRANCH}"],
            check=False,
        )
        evidence_out = kwargs.get("evidence_out")
        if evidence_out is not None:
            evidence_out.update(
                {
                    "root": str(cwd),
                    "head": commit_hash,
                    "pushed": commit_hash if result.returncode == 0 else "",
                    "full_suite": "cached",
                }
            )
        return result.returncode == 0

    update_status = MagicMock()
    wl_add_comment = MagicMock(return_value=True)

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(implement, "_discover_worktree", return_value=str(wt))
        )
        stack.enter_context(patch.object(implement, "read_state", return_value=state))
        stack.enter_context(
            patch.object(
                implement,
                "run_build",
                return_value=build_result or _build_result(),
            )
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
                "stage_tested_tree",
                return_value={
                    "success": True,
                    "tree": "abc1234",
                    "expected": "abc1234",
                },
            )
        )
        stack.enter_context(
            patch.object(implement, "run_tests", return_value=_tests_result())
        )
        stack.enter_context(
            patch.object(implement, "git_commit", return_value=True)
        )
        stack.enter_context(
            patch.object(
                implement, "git_get_commit_hash", return_value=sandbox["feature"]
            )
        )
        stack.enter_context(
            patch.object(implement, "git_push_to_dev", side_effect=pushing_push)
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
        stack.enter_context(
            patch.object(implement, "_remove_worktree", return_value=True)
        )
        stack.enter_context(
            patch.object(implement, "wl_add_comment", wl_add_comment)
        )
        stack.enter_context(patch.object(implement, "_surface_postfix_prose"))
        stack.enter_context(
            patch.object(
                implement,
                "query_cached",
                return_value={
                    "stdout": "1 passed",
                    "stderr": "",
                    "exit_code": 0,
                    "completed_at": 1.0,
                    "command": implement.PYTEST_CMD,
                    "git_state": "stub-git-state",
                    "fingerprint_kind": "worktree",
                    "scope": "full",
                    "test_type": "full",
                    "cached": True,
                },
            )
        )
        stack.enter_context(
            patch.object(implement.StatusLifecycle, "update_status", update_status)
        )
        stack.enter_context(
            patch.object(
                implement.StatusLifecycle,
                "show",
                MagicMock(
                    return_value={
                        "workItem": {"status": "completed", "stage": "in_review"}
                    }
                ),
            )
        )
        yield {"update_status": update_status, "wl_add_comment": wl_add_comment}


def _run_finish(
    sandbox: dict,
    monkeypatch: pytest.MonkeyPatch,
    *,
    build_result: dict | None = None,
) -> dict:
    """Run ``phase_finish`` from inside the child worktree; return its report."""
    monkeypatch.chdir(sandbox["wt"])
    with _phase_finish_harness(sandbox, build_result=build_result):
        return implement.phase_finish(CHILD_ID, json_output=True, no_refactor=True)


def _finish_placement_refused(report: dict) -> bool:
    """Whether the finish report is a placement-gate refusal."""
    step = report.get("steps", {}).get("worktree_placement") or {}
    return step.get("success") is False or bool(
        report.get("worktree_enforcement")
    )


def _session_one_ends_at_a_passing_placement_gate(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Session 1 passes its placement gate, then ends without finalising.

    A failing build models the session ending for an unrelated reason after a
    clean placement verdict: the gate passed (so the baseline is sealed), the
    child stays open with its work, and the worktree is retained.
    """
    report = _run_finish(
        sandbox,
        monkeypatch,
        build_result={
            "success": False,
            "stdout": "",
            "stderr": "build failed for an unrelated reason\n",
            "exit_code": 1,
            "skipped": False,
        },
    )
    assert report["success"] is False, "the failing build must end the session"
    assert not _finish_placement_refused(report), (
        "session 1's placement gate must have passed on a clean main checkout: "
        f"{report.get('message')}"
    )
    assert sandbox["wt"].exists(), "the retained worktree must survive the abort"


# ---------------------------------------------------------------------------
# phase_parent harness (real placement guard, stubbed subprocesses)
# ---------------------------------------------------------------------------


def _child(status: str = "open") -> dict:
    return {
        "id": CHILD_ID,
        "title": "Child work item",
        "status": status,
        "stage": "intake_complete",
        "assignee": "",
        "priority": "high",
        "sortIndex": 1000,
    }


def _run_phase_parent(sandbox: dict, *, live_holder: dict | None = None):
    """Drive ``phase_parent`` against the sandbox child.

    Returns the report plus the invoked subprocess actions. The placement
    guard is the real production code against the sandbox repositories.
    """
    invoked: list[tuple[str, str]] = []

    def _invoke(action, work_item_id, **_kwargs):
        invoked.append((action, work_item_id))
        return {"success": True, "steps": {}}

    with (
        patch.object(implement, "is_code_freeze_active", return_value=False),
        patch.object(
            implement,
            "wl_show",
            return_value={
                "id": PARENT_ID,
                "title": "Parent",
                "status": "plan_complete",
            },
        ),
        patch.object(
            implement, "wl_show_children", return_value=[_child("open")]
        ),
        patch.object(implement, "wl_dep_blockers", return_value=[]),
        patch.object(
            implement,
            "_outbound_gate",
            return_value={
                "blocked": False,
                "blockers": [],
                "coordination_blockers": [],
            },
        ),
        patch.object(
            implement, "_discover_worktree", return_value=str(sandbox["wt"])
        ),
        patch.object(implement, "_probe_child_lock", return_value=live_holder),
        patch.object(implement, "_invoke_implement", side_effect=_invoke),
        patch.object(implement, "wl_add_comment", return_value=True),
    ):
        report = implement.phase_parent(PARENT_ID, json_output=True)

    return report, invoked


# ---------------------------------------------------------------------------
# AC1/AC2 — a resumed child is startable after foreign dirt
# ---------------------------------------------------------------------------


def test_resumed_child_is_startable_after_foreign_dirt(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1 (first half): foreign dirt after a clean session does not block it.

    Session 1 passes its placement gate on a clean main checkout, then ends
    without finalising. Another actor then modifies a tracked file in the main
    checkout. The driver must still hand the child to ``finish`` instead of
    refusing it for ever against the stale spawn-time baseline.
    """
    _spawn_baseline(sandbox)
    _session_one_ends_at_a_passing_placement_gate(sandbox, monkeypatch)
    offending = _foreign_write(sandbox)

    report, invoked = _run_phase_parent(sandbox)

    assert not report.get("placement_violation"), (
        "resumed child was refused for foreign dirt written after its "
        f"session: {report.get('message')}"
    )
    assert ("finish", CHILD_ID) in invoked, (
        "a resumed child with work must be handed to finish, got: "
        f"{invoked} / {report.get('message')}"
    )
    assert str(offending) not in (report.get("message") or "")


def test_resumed_child_finish_gate_passes_after_foreign_dirt(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1 (first half): the child's own finish placement gate also passes.

    The driver's refresh is persisted, so the child's resumed ``finish``
    no longer trips the placement gate over the third party's edit.
    """
    _spawn_baseline(sandbox)
    _session_one_ends_at_a_passing_placement_gate(sandbox, monkeypatch)
    _foreign_write(sandbox)

    _run_phase_parent(sandbox)

    report = _run_finish(
        sandbox,
        monkeypatch,
        build_result={
            "success": False,
            "stdout": "",
            "stderr": "build failed for an unrelated reason\n",
            "exit_code": 1,
            "skipped": False,
        },
    )

    assert not _finish_placement_refused(report), (
        "the resumed finish must pass its placement gate after the baseline "
        f"was re-captured: {report.get('message')}"
    )


# ---------------------------------------------------------------------------
# AC1/AC2 — an in-session foreign write still fails closed
# ---------------------------------------------------------------------------


def test_in_session_foreign_write_still_refused_by_finish(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1 (second half): the child's own stray write is refused, path named."""
    _spawn_baseline(sandbox)
    offending = _foreign_write(sandbox)

    report = _run_finish(sandbox, monkeypatch)

    assert report["success"] is False, report.get("message")
    assert _finish_placement_refused(report), (
        "an in-session foreign write must fail the placement gate"
    )
    assert str(offending) in report["message"]

    # The refused gate never seals: the stored baseline stays frozen, so a
    # later driver pass still refuses the child.
    parent_report, invoked = _run_phase_parent(sandbox)

    assert parent_report.get("placement_violation") is True
    assert str(offending) in parent_report["message"]
    assert ("finish", CHILD_ID) not in invoked


def test_crash_without_a_gate_verdict_stays_fail_closed(
    sandbox: dict,
) -> None:
    """A session that never reached a placement-gate verdict keeps failing.

    The spawn-time baseline is unsealed (no clean verdict backs it), so dirt
    that cannot be attributed either way is refused rather than guessed away.
    """
    _spawn_baseline(sandbox)
    offending = _foreign_write(sandbox)

    report, invoked = _run_phase_parent(sandbox)

    assert report.get("placement_violation") is True
    assert str(offending) in report["message"]
    assert ("finish", CHILD_ID) not in invoked


def test_live_session_blocks_the_baseline_refresh(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live holder keeps the baseline its session started from.

    Re-capturing while a session is running would exempt its own stray
    writes, so the refresh is suppressed while the child's lock is held and
    the driver reports ``skipped-held`` instead of touching the child.
    """
    _spawn_baseline(sandbox)
    _session_one_ends_at_a_passing_placement_gate(sandbox, monkeypatch)
    offending = _foreign_write(sandbox)
    before = implement.read_session_baseline(sandbox["wt"], CHILD_ID)
    assert before is not None

    report, invoked = _run_phase_parent(
        sandbox, live_holder={"agent": "Implement", "pid": 4242}
    )

    assert report.get("skipped_held") is True
    assert invoked == []
    after = implement.read_session_baseline(sandbox["wt"], CHILD_ID)
    assert after is not None
    assert after["recorded_at"] == before["recorded_at"], (
        "a live session's baseline must not be re-captured"
    )
    surfaces = after["surfaces"][str(sandbox["main"].resolve())]
    assert TRACKED not in (surfaces.get("dirty") or []), (
        "the foreign write must not be folded into the live session's baseline"
    )


def test_seal_is_best_effort_when_the_worktree_is_missing(sandbox: dict) -> None:
    """AC: a missing worktree never turns the seal into a hard error."""
    missing = sandbox["tmp"] / "no-such-worktree"

    assert (
        implement.seal_session_baseline(
            sandbox["main"], missing, CHILD_ID, PARENT_BRANCH
        )
        is None
    )


def test_seal_never_replaces_a_corrupt_or_foreign_record(sandbox: dict) -> None:
    """A corrupt / foreign record stays untouched and fail-closed."""
    path = sandbox["wt"] / ".worklog" / "session-baseline.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    assert (
        implement.seal_session_baseline(
            sandbox["main"], sandbox["wt"], CHILD_ID, PARENT_BRANCH
        )
        is None
    )
    assert path.read_text(encoding="utf-8") == "{not json"

    foreign = {"child_id": "SA-OTHER-CHILD000001", "surfaces": {}}
    path.write_text(json.dumps(foreign), encoding="utf-8")
    assert (
        implement.seal_session_baseline(
            sandbox["main"], sandbox["wt"], CHILD_ID, PARENT_BRANCH
        )
        is None
    )
    assert "SA-OTHER-CHILD000001" in path.read_text(encoding="utf-8")
