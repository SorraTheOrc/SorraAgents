"""Test-first slice: main-checkout dirt is a violation even with worktree work.

Parent SA-0MWRCSJK8000H9HA: a driven child session wrote outside its worktree
(a tracked file modified in the main checkout) and neither ``finish`` nor the
parent/drive placement guard detected it. ``_child_main_checkout_violation``
returned ``None`` as soon as the child's worktree held *any* change — dirty
files or commits ahead of the parent branch — so the main checkout was never
inspected. The 2026-11-22 incident shape is exactly that: an abandoned edit in
the main checkout plus a committed slice in the worktree.

This module pins the **guard-level** contract only; it makes no production
change. Every expectation is an observable call to the production
``_child_main_checkout_violation`` (or ``phase_parent``) against a real git
repository built with :mod:`shared.git_sandbox` — the guard is never
re-implemented here. The convention mirrors
``test_drive_sibling_worktree_stray.py``.

## The eight-row matrix

Rows 1, 2 and the ``phase_parent`` end-to-end case encode the **new**
behaviour and are ``pytest.mark.xfail(strict=True)`` on this pre-fix tree; the
sibling fix (SA-0MWRSDBXS00131J5) lands it and removes the markers. The
remaining rows are regression guards for the exemptions the fix must preserve,
so they are green before *and* after the fix:

| # | Child worktree        | Main checkout                     | Expected      |
|---|-----------------------|-----------------------------------|---------------|
| 1 | commits ahead of dev  | tracked file modified             | violation     |
| 2 | uncommitted dirty     | tracked file modified             | violation     |
| 3 | commits ahead of dev  | clean                             | ``None``      |
| 4 | commits ahead of dev  | ``.worklog/``-only dirt           | ``None``      |
| 5 | commits ahead of dev  | ``ignoreDirtyPaths`` dirt only    | ``None``      |
| 6 | commits ahead of dev  | modified file + spawn evidence    | ``None``      |
| 7 | behind-only           | tracked file modified             | violation     |
| 8 | commits ahead of dev  | sibling worktree dirty            | ``None``      |

The end-to-end case adds the parent-level consequence: a child worktree with
commits plus a main checkout dirty *after its session baseline* makes
``phase_parent`` fail closed (``success: False``, ``placement_violation:
True``) without mutating any status and without invoking ``finish``/``start``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (str(REPO_ROOT), str(_SKILLS_ROOT)):
    if _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)

from shared import git_sandbox as gs

from skill.implement.scripts import implement

PARENT_BRANCH = "dev"
PARENT_ID = "SA-PARENT00000001"
CHILD_ID = "SA-CHILD0000000001"
SIBLING_ID = "SA-SIBLING0000002"

#: A tracked file in the base commit; modifying it is the main-checkout write.
TRACKED = "tracked-main.txt"

SPAWN_FAILURE_REASON = (
    f"Child session for {CHILD_ID} exited with code 1: "
    "ModuleNotFoundError: No module named 'nonexistent_module'"
)

_XFAIL_REASON = (
    "Pre-fix, _child_main_checkout_violation returns None as soon as the "
    "child's worktree holds work, so the main checkout is never inspected. "
    "The fix item SA-0MWRSDBXS00131J5 lands the behaviour and removes this "
    "marker."
)


# ---------------------------------------------------------------------------
# Real git sandbox fixtures
# ---------------------------------------------------------------------------


def _init_repo(root: Path) -> None:
    """A throwaway main checkout on ``dev`` with one tracked base commit."""
    gs.init_repo(root, default_branch=PARENT_BRANCH)
    (root / "README.md").write_text("base\n", encoding="utf-8")
    (root / TRACKED).write_text("tracked base\n", encoding="utf-8")
    # ``.pi/`` is the project extension location; ignoring it keeps the
    # declaration file itself out of the dirty surface (see row 5).
    (root / ".gitignore").write_text(".pi/\n", encoding="utf-8")
    gs.commit_all(root, "base")


def _commit(root: Path, name: str, *, branch_tag: str) -> None:
    path = root / name
    path.write_text(f"{name}\n", encoding="utf-8")
    gs.commit_all(root, f"{branch_tag}: {name}")


def _write_ignore_dirty(project_root: Path, prefixes: list[str]) -> None:
    """Declare ``ignoreDirtyPaths`` in the project-local implement extension."""
    ext_dir = project_root / ".pi" / "skills_extensions" / "implement"
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "extension.json").write_text(
        json.dumps({"ignoreDirtyPaths": prefixes}), encoding="utf-8"
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """The main checkout, clean on ``dev``."""
    root = tmp_path / "repo"
    _init_repo(root)
    return root


@pytest.fixture()
def child_worktree(repo: Path, tmp_path: Path) -> Path:
    """The driven child's own clean worktree (its IMPLEMENT_WORKTREE_PATH)."""
    wt = tmp_path / "wt" / f"wl-{CHILD_ID}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    return gs.add_worktree(repo, wt, f"wl-{CHILD_ID}", base=PARENT_BRANCH)


@pytest.fixture()
def sibling_worktree(repo: Path, tmp_path: Path) -> Path:
    """Another item's linked worktree — the sibling exemption's surface."""
    wt = tmp_path / "wt2" / f"wl-{SIBLING_ID}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    return gs.add_worktree(repo, wt, f"wl-{SIBLING_ID}", base=PARENT_BRANCH)


@pytest.fixture(autouse=True)
def _live_owner_lookup():
    """Keep guard scans off the real ``wl`` binary.

    The sibling debris/ownership filter may look an owning item up; these
    tests are about the *main checkout* surface, so a live owner is returned
    for every id without spawning a subprocess.
    """
    with mock.patch.object(
        implement,
        "wl_show",
        side_effect=lambda work_item_id: {
            "id": work_item_id,
            "status": "in-progress",
        },
    ):
        yield


def _violation(
    repo: Path, child_worktree: Path, *, baseline: dict | None = None
) -> str | None:
    """Call the production placement guard against the real sandboxes."""
    return implement._child_main_checkout_violation(
        CHILD_ID,
        str(child_worktree),
        PARENT_BRANCH,
        repo_root=str(repo),
        baseline=baseline,
    )


# ---------------------------------------------------------------------------
# Row 1: commits ahead + tracked main-checkout modification → violation
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
def test_committed_worktree_with_dirty_main_checkout_is_a_violation(
    repo: Path, child_worktree: Path
) -> None:
    """The 2026-11-22 incident shape: work in both places.

    The child committed its slice in its worktree *and* left a tracked-file
    edit in the main checkout. The guard must report the main-checkout path
    instead of returning ``None`` on the worktree's commits alone.
    """
    _commit(child_worktree, "slice.py", branch_tag=CHILD_ID)
    (repo / TRACKED).write_text("modified in the main checkout\n", encoding="utf-8")

    violation = _violation(repo, child_worktree)

    assert violation is not None
    assert TRACKED in violation


# ---------------------------------------------------------------------------
# Row 2: uncommitted worktree dirt + tracked main-checkout modification
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
def test_uncommitted_worktree_with_dirty_main_checkout_is_a_violation(
    repo: Path, child_worktree: Path
) -> None:
    """A dirty (not yet committed) worktree is still "the child has work"."""
    (child_worktree / "wip.py").write_text("x = 1\n", encoding="utf-8")
    (repo / TRACKED).write_text("modified in the main checkout\n", encoding="utf-8")

    violation = _violation(repo, child_worktree)

    assert violation is not None
    assert TRACKED in violation


# ---------------------------------------------------------------------------
# Row 3: commits ahead + clean main checkout → no violation
# ---------------------------------------------------------------------------


def test_committed_worktree_with_clean_main_checkout_is_not_a_violation(
    repo: Path, child_worktree: Path
) -> None:
    """The legitimate shape: all the work is in the worktree."""
    _commit(child_worktree, "slice.py", branch_tag=CHILD_ID)

    assert _violation(repo, child_worktree) is None


# ---------------------------------------------------------------------------
# Row 4: commits ahead + .worklog/-only main-checkout dirt → no violation
# ---------------------------------------------------------------------------


def test_committed_worktree_with_worklog_only_main_dirt_is_not_a_violation(
    repo: Path, child_worktree: Path
) -> None:
    """``.worklog/`` bookkeeping is never a child's change surface."""
    _commit(child_worktree, "slice.py", branch_tag=CHILD_ID)
    (repo / ".worklog").mkdir()
    (repo / ".worklog" / "scheduled-prompts.json").write_text(
        "{}\n", encoding="utf-8"
    )

    assert _violation(repo, child_worktree) is None


# ---------------------------------------------------------------------------
# Row 5: commits ahead + declared ignoreDirtyPaths dirt → no violation
# ---------------------------------------------------------------------------


def test_committed_worktree_with_expected_dirty_main_dirt_is_not_a_violation(
    repo: Path, child_worktree: Path
) -> None:
    """Project-declared expected-dirty paths are never a violation."""
    _write_ignore_dirty(repo, ["noise/"])
    (repo / "noise").mkdir()
    (repo / "noise" / "generated-bundle.js").write_text(
        "bundled\n", encoding="utf-8"
    )
    _commit(child_worktree, "slice.py", branch_tag=CHILD_ID)

    assert _violation(repo, child_worktree) is None


# ---------------------------------------------------------------------------
# Row 6: commits ahead + dirty main + spawn-failure evidence → no violation
# ---------------------------------------------------------------------------


def test_spawn_failure_evidence_exempts_dirty_main_even_with_commits(
    repo: Path, child_worktree: Path
) -> None:
    """Recorded spawn-failure evidence still proves the child wrote nothing.

    The driver only records this when the session died before producing work,
    so a dirty main checkout cannot be attributed to the child — even when a
    stray commit exists in its worktree (a contested fixture shape the guard
    must resolve in favour of the evidence).
    """
    _commit(child_worktree, "slice.py", branch_tag=CHILD_ID)
    (repo / TRACKED).write_text("modified in the main checkout\n", encoding="utf-8")
    evidence = implement.record_spawn_failure(
        str(child_worktree), CHILD_ID, SPAWN_FAILURE_REASON
    )
    assert evidence is not None

    assert _violation(repo, child_worktree) is None


# ---------------------------------------------------------------------------
# Row 7: behind-only worktree + tracked main-checkout modification → violation
# ---------------------------------------------------------------------------


def test_behind_only_worktree_with_dirty_main_checkout_is_a_violation(
    repo: Path, child_worktree: Path
) -> None:
    """A worktree with no work at all cannot own the main-checkout edit.

    ``dev`` advanced after the worktree was created, so the worktree is
    *behind* but neither dirty nor ahead — the guard's existing violation
    shape, pinned so the fix does not regress it.
    """
    _commit(repo, "advance-dev.txt", branch_tag=PARENT_BRANCH)
    (repo / TRACKED).write_text("modified in the main checkout\n", encoding="utf-8")

    # Precondition: the worktree holds no work (behind-only).
    assert implement._git_path_has_changes(child_worktree, PARENT_BRANCH) is False

    violation = _violation(repo, child_worktree)

    assert violation is not None
    assert TRACKED in violation


# ---------------------------------------------------------------------------
# Row 8: commits ahead + dirty sibling worktree → no violation
# ---------------------------------------------------------------------------


def test_committed_worktree_with_dirty_sibling_is_not_a_violation(
    repo: Path, child_worktree: Path, sibling_worktree: Path
) -> None:
    """The sibling exemption is unchanged when the child holds its own work."""
    _commit(child_worktree, "slice.py", branch_tag=CHILD_ID)
    (sibling_worktree / "stray.py").write_text("x = 1\n", encoding="utf-8")

    assert _violation(repo, child_worktree) is None


# ---------------------------------------------------------------------------
# End-to-end: phase_parent fails closed on the same shape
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


def _establish_baseline(worktree: Path, child_id: str = CHILD_ID) -> dict:
    """Record the session baseline before the stray write.

    A genuine stray write happens *after* the baseline. Establishing it here
    keeps the guard's post-baseline semantics under test instead of the
    ambient exemption a never-spawned child rightfully gets
    (SA-0MWL0XX88000E38K).
    """
    repo_root = implement._get_repo_root(str(worktree))
    assert repo_root, f"could not resolve the repo root for {worktree}"
    record = implement.record_session_baseline(
        repo_root, worktree, child_id, PARENT_BRANCH
    )
    assert record is not None
    return record


def _run_phase_parent(worktree_path: Path, status: str = "open"):
    """Drive ``phase_parent`` against the child, recording wl writes.

    Returns the report plus the recorded ``update_status`` calls (empty = no
    status mutation) and the invoked subprocesses. Any subprocess invocation
    is an error: the placement-guard path never spawns one.
    """
    invoked: list[tuple[str, str]] = []
    status_calls: list[tuple] = []

    def _invoke(action, work_item_id, **_kwargs):
        invoked.append((action, work_item_id))
        raise AssertionError(f"unexpected subprocess action {action}")

    def _fake_update_status(work_item_id, status, stage=None, assignee=None, **_kw):
        status_calls.append((work_item_id, status, stage, assignee))
        return {"success": True, "workItem": {"id": work_item_id, "status": status}}

    with (
        mock.patch.object(implement, "is_code_freeze_active", return_value=False),
        mock.patch.object(
            implement,
            "wl_show",
            return_value={"id": PARENT_ID, "title": "Parent", "status": "plan_complete"},
        ),
        mock.patch.object(implement, "wl_show_children", return_value=[_child(status)]),
        mock.patch.object(implement, "wl_dep_blockers", return_value=[]),
        mock.patch.object(
            implement,
            "_outbound_gate",
            return_value={
                "blocked": False,
                "blockers": [],
                "coordination_blockers": [],
            },
        ),
        mock.patch.object(
            implement, "_discover_worktree", return_value=str(worktree_path)
        ),
        mock.patch.object(implement, "_invoke_implement", side_effect=_invoke),
        mock.patch.object(
            implement.StatusLifecycle,
            "update_status",
            side_effect=_fake_update_status,
        ),
        mock.patch.object(implement, "wl_add_comment", return_value=True),
    ):
        report = implement.phase_parent(PARENT_ID, json_output=True)

    return report, status_calls, invoked


@pytest.mark.xfail(strict=True, reason=_XFAIL_REASON)
def test_phase_parent_fails_closed_on_dirty_main_checkout_with_committed_child(
    repo: Path, child_worktree: Path
) -> None:
    """The parent/drive guard must see the dedicated shape too.

    Child worktree with commits, main checkout dirtied *after* its session
    baseline: ``phase_parent`` fails closed naming the offending main-checkout
    path, never hands the child to ``finish``, and mutates no status.
    """
    _commit(child_worktree, "slice.py", branch_tag=CHILD_ID)
    _establish_baseline(child_worktree)
    (repo / TRACKED).write_text("modified in the main checkout\n", encoding="utf-8")

    report, status_calls, invoked = _run_phase_parent(child_worktree)

    assert report["success"] is False
    assert report["placement_violation"] is True
    assert report["next_child"] == CHILD_ID
    assert TRACKED in report["message"]
    # A fail-closed placement refusal never mutates status and never spawns.
    assert invoked == []
    assert status_calls == []
