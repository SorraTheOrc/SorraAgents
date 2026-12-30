"""Regression tests: ``_discover_worktree`` ownership and removal refusal.

Test-first slice **SA-0MX3F2XO3001HSYH** (parent **SA-0MX3DNVAQ0094JCB**).
The behaviour under test is implemented by the sibling slices
**SA-0MX3F3DF9003ZWW4** (ownership-aware discovery — landed) and
**SA-0MX3F4YRN0044Y7L** (``_remove_finished_worktree`` owner refusal — landed
by **SA-0MX3F4PRD003E8PU**), whose ``xfail(strict=True)`` marker is removed.

Contract pinned here:

- a **cwd candidate** is accepted only when it is a registered linked
  worktree (``.git`` is a file) **and** its ``.implement_state.json`` records
  the requested ``work_item_id`` — in both the ``cwd/.implement_state.json``
  branch and the ``.worklog/worktrees`` cwd branch;
- a foreign/mismatched or unreadable cwd candidate never yields that cwd;
- after rejecting the cwd candidate, discovery falls through to
  ``.worklog/worktrees/wl-<id>-*`` **anchored at the main checkout root**
  (``_get_repo_root``), never the foreign cwd;
- with several matches the state-file holder wins, else the lexicographically
  first path, deterministically across runs;
- driving an epic from inside the parent's own worktree never attributes the
  parent's tree to a child (``phase_parent`` reports no child worktree so the
  child gets its own ``start``; ``phase_drive`` neither writes the child's
  ``session-baseline.json`` into nor sets ``IMPLEMENT_WORKTREE_PATH`` to the
  parent's tree);
- ``_remove_finished_worktree`` refuses a tree whose state file records a
  different work item (``retained_other_item``), keeping the tree intact.

Hermetic by construction: every repository is a throwaway real git repository
via :mod:`shared.git_sandbox` with real linked worktrees. The discovery
helpers (``_discover_worktree``, ``_get_repo_root``, ``read_state``,
``_is_worktree``) are never mocked — only the ``wl``/subprocess boundaries of
the parent/drive phases are stubbed.
"""

from __future__ import annotations

import json
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from shared import git_sandbox as gs

from skill.implement.scripts import implement

ITEM_ID = "SA-DISCOVERITEM1"
OTHER_ID = "SA-DISCOVEROTH2"
PARENT_ID = "SA-DISCOVERPAR3"
CHILD_ID = "SA-DISCOVERCHD4"

# ---------------------------------------------------------------------------
# Real-git fixtures: a main checkout plus linked worktrees
# ---------------------------------------------------------------------------


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A throwaway main checkout on ``dev`` with state/baseline ignored."""
    root = tmp_path / "repo"
    gs.init_repo(root, default_branch="dev")
    (root / ".gitignore").write_text(
        ".implement_state.json\n.worklog/\n", encoding="utf-8"
    )
    (root / "README.md").write_text("# fixture\n", encoding="utf-8")
    gs.commit_all(root, "base commit")
    return root


def _worktrees_dir(repo: Path) -> Path:
    return repo / ".worklog" / "worktrees"


def _write_state(worktree: Path, repo: Path, item_id: str) -> None:
    """Write a real ``.implement_state.json`` recording *item_id*."""
    state = implement.ImplementState(
        work_item_id=item_id,
        worktree_path=str(worktree.resolve()),
        repo_root=str(repo.resolve()),
        parent_branch="dev",
    )
    (worktree / implement.STATE_FILE_NAME).write_text(
        json.dumps(state.to_dict()), encoding="utf-8"
    )


def _add_tree(
    repo: Path,
    worktree: Path,
    branch: str,
    *,
    item_id: str | None = None,
    corrupt_state: bool = False,
) -> Path:
    """Create a real linked worktree, optionally with a state file."""
    worktree.parent.mkdir(parents=True, exist_ok=True)
    gs.add_worktree(repo, worktree, branch, base="dev")
    if corrupt_state:
        (worktree / implement.STATE_FILE_NAME).write_text(
            "{not valid json", encoding="utf-8"
        )
    elif item_id is not None:
        _write_state(worktree, repo, item_id)
    return worktree.resolve()


def _own_tree(repo: Path, slug: str = "own") -> Path:
    return _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{ITEM_ID}-{slug}",
        f"wl-{ITEM_ID}-{slug}",
        item_id=ITEM_ID,
    )


# ---------------------------------------------------------------------------
# AC2: cwd candidate accepted only for its registered owner
# ---------------------------------------------------------------------------


def test_own_linked_worktree_is_returned(repo: Path, monkeypatch):
    """Match: cwd inside its own registered worktree resolves to that tree."""
    worktree = _own_tree(repo)
    monkeypatch.chdir(worktree)

    assert implement._discover_worktree(ITEM_ID) == str(worktree)


def test_own_linked_worktree_outside_worktrees_dir_is_returned(
    repo: Path, tmp_path: Path, monkeypatch
):
    """Match (cwd/.implement_state.json branch): any registered tree works."""
    worktree = _add_tree(
        repo,
        tmp_path / "standalone-wt",
        "wl-standalone",
        item_id=ITEM_ID,
    )
    monkeypatch.chdir(worktree)

    assert implement._discover_worktree(ITEM_ID) == str(worktree)


@pytest.mark.parametrize("under_worktrees_dir", [False, True])
def test_foreign_worktree_is_never_returned(
    repo: Path, tmp_path: Path, monkeypatch, under_worktrees_dir: bool
):
    """Mismatch: a state file recording another item never yields its cwd."""
    foreign = _add_tree(
        repo,
        (
            _worktrees_dir(repo) / f"wl-{OTHER_ID}-foreign"
            if under_worktrees_dir
            else tmp_path / "foreign-wt"
        ),
        "wl-foreign",
        item_id=OTHER_ID,
    )
    monkeypatch.chdir(foreign)

    assert implement._discover_worktree(ITEM_ID) is None


def test_cwd_worktree_without_state_file_is_never_returned(
    repo: Path, monkeypatch
):
    """The ``.worklog/worktrees`` cwd branch never trusts the directory name."""
    foreign = _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{OTHER_ID}-stateless",
        "wl-stateless",
    )
    monkeypatch.chdir(foreign)

    assert implement._discover_worktree(ITEM_ID) is None


def test_cwd_worktree_with_unreadable_state_file_is_never_returned(
    repo: Path, monkeypatch
):
    """A corrupt/unreadable state file is skipped, never treated as a match."""
    foreign = _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{OTHER_ID}-corrupt",
        "wl-corrupt",
        corrupt_state=True,
    )
    monkeypatch.chdir(foreign)

    assert implement._discover_worktree(ITEM_ID) is None


def test_stale_state_file_in_main_checkout_is_rejected(
    repo: Path, monkeypatch
):
    """Stale/non-worktree cwd: the main checkout is never a worktree."""
    (repo / implement.STATE_FILE_NAME).write_text(
        json.dumps({"work_item_id": ITEM_ID}), encoding="utf-8"
    )
    monkeypatch.chdir(repo)

    assert implement._discover_worktree(ITEM_ID) is None


def test_plain_directory_under_worktrees_dir_is_rejected(
    repo: Path, monkeypatch
):
    """Stale/non-worktree cwd: a directory without ``.git`` is not a tree."""
    stale = _worktrees_dir(repo) / "stale-cwd"
    stale.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(stale)

    assert implement._discover_worktree(ITEM_ID) is None


# ---------------------------------------------------------------------------
# AC3: real main-root fall-through and deterministic multi-match choice
# ---------------------------------------------------------------------------


def test_foreign_cwd_falls_through_to_the_items_own_tree(
    repo: Path, tmp_path: Path, monkeypatch
):
    """A rejected foreign cwd still finds the requested item's own tree."""
    foreign = _add_tree(
        repo, tmp_path / "foreign-wt", "wl-foreign", item_id=OTHER_ID
    )
    own = _own_tree(repo)
    monkeypatch.chdir(foreign)

    assert implement._discover_worktree(ITEM_ID) == str(own)


def test_foreign_cwd_without_own_tree_returns_none(
    repo: Path, tmp_path: Path, monkeypatch
):
    """Never the foreign cwd: with no own tree the answer is ``None``."""
    foreign = _add_tree(
        repo, tmp_path / "foreign-wt", "wl-foreign", item_id=OTHER_ID
    )
    monkeypatch.chdir(foreign)

    assert implement._discover_worktree(ITEM_ID) is None


def test_state_file_holder_wins_among_multiple_matches(
    repo: Path, tmp_path: Path, monkeypatch
):
    """With several ``wl-<id>-*`` matches, the state-file holder wins."""
    foreign = _add_tree(
        repo, tmp_path / "foreign-wt", "wl-foreign", item_id=OTHER_ID
    )
    # Lexicographically first but stateless (legacy-looking) — loses to the
    # state-file holder.
    _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{ITEM_ID}-aaa",
        f"wl-{ITEM_ID}-aaa",
    )
    holder = _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{ITEM_ID}-zzz",
        f"wl-{ITEM_ID}-zzz",
        item_id=ITEM_ID,
    )
    monkeypatch.chdir(foreign)

    assert implement._discover_worktree(ITEM_ID) == str(holder)


def test_multi_match_fallback_is_lexicographically_first_and_deterministic(
    repo: Path, tmp_path: Path, monkeypatch
):
    """With no state-file holder, the lexicographically first path wins."""
    foreign = _add_tree(
        repo, tmp_path / "foreign-wt", "wl-foreign", item_id=OTHER_ID
    )
    _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{ITEM_ID}-zzz",
        f"wl-{ITEM_ID}-zzz",
    )
    first = _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{ITEM_ID}-aaa",
        f"wl-{ITEM_ID}-aaa",
    )
    monkeypatch.chdir(foreign)

    result = implement._discover_worktree(ITEM_ID)
    again = implement._discover_worktree(ITEM_ID)

    assert result == str(first)
    assert result == again, "multi-match choice must be deterministic"


# ---------------------------------------------------------------------------
# AC1: removal refusal for a foreign-owned tree
# ---------------------------------------------------------------------------


def test_remove_finished_worktree_refuses_a_foreign_owner(repo: Path):
    """A tree whose state file records another item is retained, not removed."""
    foreign = _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{OTHER_ID}-foreign",
        "wl-foreign",
        item_id=OTHER_ID,
    )

    with patch.object(
        implement,
        "cleanup_worktree_processes",
        return_value={"method": "stub", "terminated": 0, "warning": ""},
    ):
        result = implement._remove_finished_worktree(
            ITEM_ID, str(foreign), repo_root=str(repo)
        )

    assert result["removed"] is False
    assert result.get("retained_other_item") is True
    evidence = f"{result.get('reason', '')} {result.get('remedy', '')}"
    assert OTHER_ID in evidence, "the refusal must name the actual owner"
    remedy = result.get("remedy", "")
    assert remedy == (
        "python3 skill/implement/scripts/implement.py cleanup "
        f"{OTHER_ID} --worktree-path {foreign}"
    ), "the remedy must be a copy-pasteable cleanup command for the owner"
    assert foreign.exists(), "the foreign tree must be retained"
    assert (foreign / implement.STATE_FILE_NAME).exists()


def test_remove_finished_worktree_removes_matching_owner(repo: Path):
    """Happy-path companion: the fixture and removal path really work."""
    own = _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{ITEM_ID}-own",
        "wl-own",
        item_id=ITEM_ID,
    )

    with patch.object(
        implement,
        "cleanup_worktree_processes",
        return_value={"method": "stub", "terminated": 0, "warning": ""},
    ):
        result = implement._remove_finished_worktree(
            ITEM_ID, str(own), repo_root=str(repo)
        )

    assert result["removed"] is True, result
    assert not own.exists()


def test_remove_finished_worktree_without_state_file_keeps_removing(
    repo: Path,
):
    """No readable state file: today's gates apply unchanged and removal runs."""
    stateless = _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{ITEM_ID}-stateless",
        "wl-stateless",
    )

    with patch.object(
        implement,
        "cleanup_worktree_processes",
        return_value={"method": "stub", "terminated": 0, "warning": ""},
    ):
        result = implement._remove_finished_worktree(
            ITEM_ID, str(stateless), repo_root=str(repo)
        )

    assert result["removed"] is True, result
    assert not result.get("retained_other_item")
    assert not stateless.exists()


def test_remove_finished_worktree_with_corrupt_state_file_keeps_removing(
    repo: Path,
):
    """An unreadable state file is not evidence of foreign ownership."""
    corrupt = _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{ITEM_ID}-corrupt",
        "wl-corrupt",
        corrupt_state=True,
    )

    with patch.object(
        implement,
        "cleanup_worktree_processes",
        return_value={"method": "stub", "terminated": 0, "warning": ""},
    ):
        result = implement._remove_finished_worktree(
            ITEM_ID, str(corrupt), repo_root=str(repo)
        )

    assert result["removed"] is True, result
    assert not result.get("retained_other_item")
    assert not corrupt.exists()


# ---------------------------------------------------------------------------
# AC0: driving an epic from inside the parent's own worktree
# ---------------------------------------------------------------------------


def _parent_worktree(repo: Path) -> Path:
    return _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{PARENT_ID}-epic",
        f"wl-{PARENT_ID}-epic",
        item_id=PARENT_ID,
    )


def _parent_and_child() -> tuple[dict, dict]:
    parent = {
        "id": PARENT_ID,
        "title": "Epic",
        "status": "in-progress",
        "stage": "plan_complete",
    }
    child = {
        "id": CHILD_ID,
        "title": "Child",
        "status": "open",
        "stage": "intake_complete",
        "parentId": PARENT_ID,
        "assignee": "",
        "sortIndex": 1,
    }
    return parent, child


def test_phase_parent_from_parent_worktree_starts_the_child(
    repo: Path, tmp_path: Path, monkeypatch
):
    """The parent's tree is not attributed to a child: the child is started."""
    parent_wt = _parent_worktree(repo)
    parent, child = _parent_and_child()
    child_wt = str(
        (
            _worktrees_dir(repo) / f"wl-{CHILD_ID}-child"
        ).resolve()
    )
    monkeypatch.chdir(parent_wt)

    calls: list[tuple[str, str]] = []

    def _fake_invoke(action, wid, **_kwargs):
        calls.append((action, wid))
        if action == "start":
            return {
                "success": True,
                "worktree_path": child_wt,
                "branch": f"wl-{CHILD_ID}-child",
            }
        raise AssertionError(f"unexpected subprocess action {action}")

    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                implement, "is_code_freeze_active", return_value=False
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "wl_show",
                side_effect=lambda wid, *a, **k: dict(
                    {PARENT_ID: parent, CHILD_ID: child}.get(wid, {})
                ),
            )
        )
        stack.enter_context(
            patch.object(implement, "wl_show_children", return_value=[child])
        )
        stack.enter_context(
            patch.object(implement, "wl_dep_blockers", return_value=[])
        )
        stack.enter_context(
            patch.object(
                implement,
                "_outbound_gate",
                return_value={
                    "blocked": False,
                    "blockers": [],
                    "coordination_blockers": [],
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement, "_invoke_implement", side_effect=_fake_invoke
            )
        )
        stack.enter_context(
            patch.object(implement, "wl_add_comment", return_value=True)
        )
        stack.enter_context(
            patch.object(
                implement.StatusLifecycle, "update_status", return_value={}
            )
        )
        report = implement.phase_parent(PARENT_ID, json_output=True)

    assert calls == [("start", CHILD_ID)], (
        "phase_parent must start the child when the parent's tree belongs "
        "to the parent"
    )
    assert report["worktree_path"] == child_wt
    assert report["worktree_path"] != str(parent_wt)
    assert report["next_child"] == CHILD_ID


def test_phase_drive_never_uses_the_parent_tree_for_the_child(
    repo: Path, monkeypatch
):
    """No child baseline in, nor ``IMPLEMENT_WORKTREE_PATH`` to, the parent."""
    parent_wt = _parent_worktree(repo)
    child_wt = _add_tree(
        repo,
        _worktrees_dir(repo) / f"wl-{CHILD_ID}-child",
        f"wl-{CHILD_ID}-child",
        item_id=CHILD_ID,
    )
    parent, child = _parent_and_child()
    monkeypatch.chdir(parent_wt)

    parent_reports = [
        {
            "success": True,
            "next_child": CHILD_ID,
            "worktree_path": "",
            "children_processed": [],
        },
        {
            "success": True,
            "parent_advanced": True,
            "message": "advanced",
            "children_processed": [],
        },
    ]
    spawn_calls: list[dict] = []

    def _fake_spawn(child_id, worktree_path, timeout, env, **_kwargs):
        spawn_calls.append({
            "child_id": child_id,
            "worktree_path": worktree_path,
            "env": dict(env),
        })
        return {"success": True, "returncode": 0, "reason": ""}

    with ExitStack() as stack:
        stack.enter_context(
            patch.object(
                implement,
                "wl_show",
                side_effect=lambda wid, *a, **k: {
                    PARENT_ID: parent,
                    CHILD_ID: child,
                }.get(wid, {}),
            )
        )
        stack.enter_context(
            patch.object(implement, "wl_show_children", return_value=[child])
        )
        stack.enter_context(
            patch.object(implement, "wl_dep_blockers", return_value=[])
        )
        stack.enter_context(
            patch.object(implement, "wl_add_comment", return_value=True)
        )
        report = implement.phase_drive(
            PARENT_ID,
            parent_runner=lambda *a, **k: parent_reports.pop(0),
            spawn_session=_fake_spawn,
        )

    assert report["parent_advanced"] is True, report
    assert len(spawn_calls) == 1, spawn_calls
    spawned = spawn_calls[0]
    assert spawned["child_id"] == CHILD_ID
    assert spawned["worktree_path"] == str(child_wt)
    assert spawned["worktree_path"] != str(parent_wt)
    assert spawned["env"][implement.WORKTREE_ENV] == str(child_wt)
    assert spawned["env"][implement.WORKTREE_ENV] != str(parent_wt)
    assert not (
        parent_wt / implement.SESSION_BASELINE_FILE
    ).exists(), "child baseline must never be written into the parent tree"
    assert (child_wt / implement.SESSION_BASELINE_FILE).exists()
