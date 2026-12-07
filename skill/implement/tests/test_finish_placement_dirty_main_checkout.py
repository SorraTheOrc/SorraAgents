"""Finish placement gate vs a dirty main checkout (SA-0MWRSD7D9007SU4V).

Test-first slice for SA-0MWRCSJK8000H9HA. A driven child's session writes into
the **main checkout** (e.g. an absolute path: ``cd <main-checkout> && printf …
> /abs/path``) and then runs ``implement.py finish`` from inside its own
worktree. The finish placement gate must refuse that run, naming the offending
paths and the worktree, even though ``cwd`` is inside the worktree.

Today :func:`implement._worktree_placement_violation` returns ``None``
immediately when ``cwd`` is the worktree or below it (condition 1), and again
when the worktree itself holds changes (condition 3) — the normal driven-child
shape — so the incident is silently finalised. This module pins the contract
the fix (the parent item) must satisfy; the new expectations are
``xfail(strict=True)`` and must be un-marked when the fix lands.

Covered here:

* the four-row matrix (worked-out ``_worktree_placement_violation`` calls
  against real git repositories, no patched gate),
* the incident shape — a fake child writing an **absolute path** under the
  main checkout, then finishing from its worktree,
* the message contract: every offending path, the worktree, the ``move``
  recovery instruction and the "``cwd`` alone is not sufficient" rule,
* ``phase_finish`` behaviour through a harness modelled on
  ``test_finish_main_checkout_guard._finish_harness``: the refusal reports
  ``success: False``, the structured ``steps.worktree_placement`` entry, the
  item released to ``open``, and the offending path in the posted comment; a
  clean main checkout still reaches the terminal transition (no regression).
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

from shared import git_sandbox as gs

from skill.implement.scripts import implement
from skill.implement.tests.test_implement_push_from_worktree import (
    _build_result,
    _tests_result,
)

PARENT_BRANCH = "dev"
WORK_ITEM = "WL-TESTPLACE"
CHILD_BRANCH = f"wl-{WORK_ITEM}"

#: The parent item whose implementation removes these ``xfail`` markers.
PARENT_ITEM = "SA-0MWRCSJK8000H9HA"
_FIX_PENDING = (
    f"test-first slice for {PARENT_ITEM}: the finish placement gate must "
    "refuse main-checkout work when cwd is inside the child worktree"
)


# ---------------------------------------------------------------------------
# Fixtures: real (hermetic) git repositories
# ---------------------------------------------------------------------------


def _seed_main(
    tmp_path: Path, *, declared_dirty: tuple[str, ...] = ()
) -> Path:
    """A ``dev`` main checkout holding one tracked file."""
    main = gs.init_repo(tmp_path / "main", default_branch=PARENT_BRANCH)
    (main / "src").mkdir()
    (main / "src" / "app.ts").write_text(
        "export const x = 1;\n", encoding="utf-8"
    )
    (main / ".gitignore").write_text(".worklog/\n.pi/\n", encoding="utf-8")
    gs.commit_all(main, "base commit")
    if declared_dirty:
        _declare_expected_dirty(main, list(declared_dirty))
    return main


def _declare_expected_dirty(root: Path, prefixes: list[str]) -> None:
    """Write the project-local implement extension declaring dirty paths."""
    extension = root / ".pi" / "skills_extensions" / "implement"
    extension.mkdir(parents=True, exist_ok=True)
    (extension / "extension.json").write_text(
        json.dumps({"ignoreDirtyPaths": prefixes}), encoding="utf-8"
    )


def _add_child_worktree(
    tmp_path: Path,
    main: Path,
    *,
    commit: bool = True,
    dirty: bool = False,
) -> Path:
    """Add the child's linked worktree, optionally holding work / local dirt."""
    wt = gs.add_worktree(
        main, tmp_path / CHILD_BRANCH, CHILD_BRANCH, base=PARENT_BRANCH
    )
    if commit:
        (wt / "tests").mkdir()
        (wt / "tests" / "child-work.txt").write_text(
            "child work\n", encoding="utf-8"
        )
        gs.commit_all(wt, f"{WORK_ITEM}: work")
    if dirty:
        (wt / "tests").mkdir(exist_ok=True)
        (wt / "tests" / "scratch.txt").write_text("scratch\n", encoding="utf-8")
    return wt


def _placement_violation(main: Path, wt: Path) -> str | None:
    """Run the production gate from *inside* the child's worktree."""
    return implement._worktree_placement_violation(
        str(wt),
        cwd=str(wt),
        repo_root=str(main),
        parent_branch=PARENT_BRANCH,
    )


def _assert_recovery_contract(
    message: str,
    worktree: Path,
    offenders: list[tuple[str, str]] | None = None,
) -> None:
    """Pin the violation message contract (AC5 / AC4).

    The refusal must name every offending path (absolute or repo-relative),
    name the worktree, tell the agent to **move** the edit into the worktree
    (or discard it), and explain the rule: every write path must resolve
    inside the worktree — ``cwd`` alone is not sufficient.
    """
    assert message, "a placement violation must carry an actionable message"
    assert str(worktree) in message, message
    lowered = message.lower()
    assert "move" in lowered, message
    assert "inside the worktree" in lowered, message
    assert re.search(
        r"cwd[^\n]{0,80}?(?:not|never|n't)\s+(?:be\s+)?(?:sufficient|enough)",
        lowered,
    ), message
    for absolute, relative in offenders or []:
        assert absolute in message or relative in message, message


# ---------------------------------------------------------------------------
# The four-row matrix (production gate, real repositories)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason=_FIX_PENDING)
def test_committed_worktree_with_modified_main_tracked_file_is_refused(
    tmp_path: Path,
) -> None:
    """Row 1: worktree committed ahead of ``dev``, main checkout modified."""
    main = _seed_main(tmp_path)
    wt = _add_child_worktree(tmp_path, main)
    (main / "src" / "app.ts").write_text(
        "export const x = 2;\n", encoding="utf-8"
    )

    violation = _placement_violation(main, wt)

    assert violation is not None


@pytest.mark.xfail(strict=True, reason=_FIX_PENDING)
def test_uncommitted_worktree_with_modified_main_tracked_file_is_refused(
    tmp_path: Path,
) -> None:
    """Row 2: worktree holds uncommitted work, main checkout modified."""
    main = _seed_main(tmp_path)
    wt = _add_child_worktree(tmp_path, main, commit=False, dirty=True)
    (main / "src" / "app.ts").write_text(
        "export const x = 2;\n", encoding="utf-8"
    )

    violation = _placement_violation(main, wt)

    assert violation is not None


def test_committed_worktree_with_clean_main_checkout_is_allowed(
    tmp_path: Path,
) -> None:
    """Row 3: worktree committed ahead of ``dev``, main checkout clean."""
    main = _seed_main(tmp_path)
    wt = _add_child_worktree(tmp_path, main)

    assert _placement_violation(main, wt) is None


def test_committed_worktree_with_worklog_and_declared_dirt_is_allowed(
    tmp_path: Path,
) -> None:
    """Row 4: ``.worklog/``-only and declared expected-dirty main dirt."""
    main = _seed_main(tmp_path, declared_dirty=("generated",))
    wt = _add_child_worktree(tmp_path, main)
    (main / "generated").mkdir()
    (main / "generated" / "out.txt").write_text("x\n", encoding="utf-8")
    (main / ".worklog").mkdir()
    (main / ".worklog" / "scheduled-prompts.json").write_text(
        "{}\n", encoding="utf-8"
    )

    assert _placement_violation(main, wt) is None


# ---------------------------------------------------------------------------
# The incident shape: an absolute path under the main checkout
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason=_FIX_PENDING)
def test_fake_child_writing_an_absolute_path_under_main_is_refused(
    tmp_path: Path,
) -> None:
    """The fake child's absolute-path write under main is named by the refusal."""
    main = _seed_main(tmp_path)
    wt = _add_child_worktree(tmp_path, main)
    # The incident shape: a write modelled as
    # ``cd <main-checkout> && printf … > /abs/path`` — not a path relative to
    # the child's own worktree.
    target = main / "tests" / "helpers" / "fake-tools.ts"
    target.parent.mkdir(parents=True)
    target.write_text("export const fake = true;\n", encoding="utf-8")

    violation = _placement_violation(main, wt)

    assert violation is not None
    assert str(target) in violation


@pytest.mark.xfail(strict=True, reason=_FIX_PENDING)
def test_violation_message_pins_recovery_instruction_and_cwd_rule(
    tmp_path: Path,
) -> None:
    """The refusal names the path and worktree and teaches the recovery rule."""
    main = _seed_main(tmp_path)
    wt = _add_child_worktree(tmp_path, main)
    (main / "src" / "app.ts").write_text(
        "export const x = 2;\n", encoding="utf-8"
    )

    violation = _placement_violation(main, wt)

    assert violation is not None
    _assert_recovery_contract(
        violation,
        wt,
        [(str(main / "src" / "app.ts"), "src/app.ts")],
    )


# ---------------------------------------------------------------------------
# phase_finish: the refusal is wired into the finish run
# ---------------------------------------------------------------------------


@pytest.fixture()
def sandbox(tmp_path: Path) -> dict:
    """A scratch ``origin``, a ``dev`` main checkout and a child worktree."""
    remote = gs.init_bare_remote(tmp_path / "origin.git")
    main = gs.init_repo(tmp_path / "main", default_branch=PARENT_BRANCH)
    (main / "src").mkdir()
    (main / "src" / "app.ts").write_text(
        "export const x = 1;\n", encoding="utf-8"
    )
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
    feature = gs.commit_all(wt, f"{WORK_ITEM}: work")
    return {
        "tmp": tmp_path,
        "remote": remote,
        "main": main,
        "wt": wt,
        "feature": feature,
    }


@contextlib.contextmanager
def _phase_finish_harness(sandbox: dict):
    """Drive ``phase_finish`` with the placement gate left **real**.

    Modelled on ``test_finish_main_checkout_guard._finish_harness``: build,
    gate, tests, commit, the push boundary, worktree removal and the work-item
    store are stubbed (each has dedicated coverage); the placement gate, the
    main-checkout guard and the real local-``dev`` sync run against the
    sandbox's git repositories, so a main-checkout write is visible exactly as
    it is in production.
    """
    main = sandbox["main"]
    wt = sandbox["wt"]
    state = implement.ImplementState(
        work_item_id=WORK_ITEM,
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
        stack.enter_context(patch.object(implement, "git_commit", return_value=True))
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
        stack.enter_context(patch.object(implement, "wl_add_comment", wl_add_comment))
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


def _run_finish_from_worktree(sandbox: dict, monkeypatch: pytest.MonkeyPatch):
    """Run ``phase_finish`` with the process cwd inside the child worktree."""
    monkeypatch.chdir(sandbox["wt"])
    with _phase_finish_harness(sandbox) as mocks:
        report = implement.phase_finish(
            WORK_ITEM, json_output=True, no_refactor=True
        )
    return report, mocks


@pytest.mark.xfail(strict=True, reason=_FIX_PENDING)
def test_finish_refuses_a_child_that_left_the_main_checkout_dirty(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A driven child's dirty main checkout fails finish with the path named."""
    main = sandbox["main"]
    (main / "src" / "app.ts").write_text(
        "export const x = 2;\n", encoding="utf-8"
    )

    report, mocks = _run_finish_from_worktree(sandbox, monkeypatch)

    assert report["success"] is False, report["message"]
    assert report["worktree_enforcement"] is True
    assert report["steps"]["worktree_placement"] == {
        "success": False,
        "reason": "placement_violation",
    }
    # The item is released to ``open`` — never completed/in_review.
    last = mocks["update_status"].call_args_list[-1]
    assert last.args[1] == "open"
    assert last.kwargs.get("assignee") == ""
    # The posted comment carries the offending path.
    comment = mocks["wl_add_comment"].call_args_list[-1]
    assert "src/app.ts" in comment.args[1]


@pytest.mark.xfail(strict=True, reason=_FIX_PENDING)
def test_finish_refuses_a_fake_child_absolute_path_write_under_main(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The absolute-path incident shape is refused, naming the written path."""
    target = sandbox["main"] / "tests" / "helpers" / "fake-tools.ts"
    target.parent.mkdir(parents=True)
    target.write_text("export const fake = true;\n", encoding="utf-8")

    report, mocks = _run_finish_from_worktree(sandbox, monkeypatch)

    assert report["success"] is False, report["message"]
    assert report["steps"]["worktree_placement"] == {
        "success": False,
        "reason": "placement_violation",
    }
    assert str(target) in report["message"]
    comment = mocks["wl_add_comment"].call_args_list[-1]
    assert str(target) in comment.args[1]


def test_finish_reaches_terminal_transition_with_a_clean_main_checkout(
    sandbox: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A legitimate finish (clean main checkout) still finalises the item."""
    report, mocks = _run_finish_from_worktree(sandbox, monkeypatch)

    assert report["success"] is True, report["message"]
    terminal = [
        call
        for call in mocks["update_status"].call_args_list
        if call.kwargs.get("status") == "completed"
    ]
    assert terminal, "a clean finish must reach the terminal transition"
    assert terminal[-1].kwargs.get("stage") == "in_review"
    assert terminal[-1].kwargs.get("assignee") == ""
