
# <!-- REFACTOR-SA-0MX7ZBB9L0079892
# smell: unknown
# severity: medium
# description: Import block is un-sorted or un-formatted
# -->
"""Red-first contract: a tree-identical parallel-finish ref move is *classified*.

Two ``finish`` runs for one work item can race the pre-lock dev-push full-suite
verdict (Step 3b, ``resolve_prelock_full_suite_verdict``). The live-repo guard
snapshots every guarded root; a guarded root's **own checked-out branch** is
deliberately monitored (SA-0MV8311B3005DNG8 AC1), so the parallel run's commit
on ``refs/heads/wl-<id>-<slug>`` is reported as ``moved ref … <old> -> <new>``
and ``_gate_failure_kind`` maps any ``live_repo_mutation`` to
``GATE_FAILURE_INFRASTRUCTURE``. The operator is then told "nothing was
committed or pushed" — false, because the parallel finish *did* commit and push.

The difference between "another process committed the **same content**" and
"the suite corrupted the checkout" is observable: the new commit's tree equals
the would-be-commit tree (``gate_tree["tree"]``) the verdict is bound to.

This module is the **red-first behavioural contract** for the classification
item ``SA-0MX4SK81O004QV5Y`` (*Classify a tree-identical own-branch ref move as
a parallel finish*). It exercises the real ``shared.git_sandbox`` snapshot /
diff helpers over a real throwaway git repository, so every commit and tree sha
is genuine (``git rev-parse <sha>^{tree}`` is meaningful), and stubs only the
``implement.run_tests`` boundary with a ``live_repo_mutation`` payload shaped
exactly as ``run_tests._detect_live_repo_mutation`` renders it.

AC mapping
----------
- AC1 ``test_tree_identical_own_branch_move_is_a_parallel_finish`` — a red
  pre-lock verdict caused **only** by a tree-identical move of the guarded
  root's own branch resolves ``success`` true and ``verdict``
  ``"concurrent_finish"`` (with the ref and the old/new commits and both trees
  recorded, and no ``failure_kind``). Strict xfail until the classification
  lands.
- AC1 premise ``test_red_first_pin_no_concurrent_finish_verdict_yet`` — live
  pin that today **no** ``concurrent_finish`` verdict exists; it fails (with an
  actionable message) the moment the classification lands and must then be
  retired alongside the xfail markers. It must not survive into the green tree.
- AC2 ``test_different_tree_ref_move_stays_infrastructure_red`` — the same ref
  move to a commit with a **different** tree still fails red with
  ``failure_kind: infrastructure`` and the mutation text names both trees (the
  would-be-commit tree and the moved-to commit's tree — the comparison the
  classifier performs). Strict xfail: today the guard's text names commits
  only.
- AC3 ``test_working_tree_churn_is_never_reclassified`` — a tree-identical ref
  move **plus** working-tree churn in a guarded path keeps
  ``GATE_FAILURE_INFRASTRUCTURE``. Live: it must stay green before and after.
- AC4 ``test_main_checkout_mutation_is_never_reclassified`` — main-checkout
  churn plus a tree-identical worktree ref move still fails infrastructure.
  Live: it must stay green before and after.
- AC5 ``test_ac1_ac2_tests_carry_a_strict_xfail_naming_the_pending_item`` —
  the module-level convention: every AC1/AC2 behaviour test carries a
  ``strict`` xfail naming :data:`PENDING_ITEM`, so an unexpected pass fails
  loudly instead of silently outliving the behaviour.

Report contract pinned for ``SA-0MX4SK81O004QV5Y``
--------------------------------------------------
For a tree-identical own-branch ref move, the pre-lock verdict entry adds::

    {
        "success": True,
        "verdict": "concurrent_finish",
        "ref": "refs/heads/wl-<id>-<slug>",
        "old_commit": "<sha>",
        "new_commit": "<sha>",
        "old_tree": "<sha>",      # tree of the old commit
        "new_tree": "<sha>",      # tree of the parallel commit (== gate tree)
        # no "failure_kind": the run did not fail infrastructure
    }

For a different-tree move the entry stays ``success: False`` / ``verdict:
"red"`` / ``failure_kind: "infrastructure"``, and its ``detail`` (which embeds
the mutation text) names both the would-be-commit (gate) tree and the moved-to
commit's tree.

Test-first convention (strict ``xfail``)
----------------------------------------
Every new-behaviour test carries ``@pytest.mark.xfail(strict=True, ...)`` naming
``SA-0MX4SK81O004QV5Y``: the module is green today because the new behaviour is
absent, not because the fixture is broken (the live negative tests and the live
red-first pin share the same fixture builder, so a broken fixture turns the
module **red**). The classification item removes the markers once the contract
holds; a strict marker makes an unexpected pass fail loudly, so a marker can
never silently outlive the behaviour it pins.

Harness notes
-------------
- The fixture mirrors the shape ``implement.py start`` creates: a main checkout
  on ``dev`` and a linked worktree on ``wl-<id>-<slug>`` under
  ``.worklog/worktrees/``. The fixture commit is made in the worktree, so the
  guarded root's **own** branch is what moves.
- The would-be-commit tree is computed with the same temp-index staging the
  finish gate uses (``read-tree HEAD`` + ``add -A`` + ``write-tree`` into a
  throwaway ``GIT_INDEX_FILE``), never by touching the real index.
- The mutation string is produced by the real
  ``run_tests._detect_live_repo_mutation`` over real before/after guarded
  snapshots, so the payload the classifier consumes is exactly production's.
- The parallel finish leaves the working tree **clean** (it commits the change
  set the guard already saw as dirty), so the diff attributes the run's only
  verdict-bearing change to the ref move and reports the resolved working-tree
  entry as excluded churn — the exact incident shape.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))
_SKILLS_ROOT = REPO_ROOT / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))
_RUNNER_DIR = REPO_ROOT / "skill" / "test" / "scripts"
if str(_RUNNER_DIR) not in sys.path:
    sys.path.append(str(_RUNNER_DIR))

import run_tests
from shared import git_sandbox as gs

from skill.implement.scripts import implement

#: Synthetic work-item id — never a real one (the fixture is fully hermetic and
#: no worklog store is read or written).
ITEM_ID = "SA-PARALLELFINISH"

#: The worktree branch finish forks from ``dev`` (``wl-<id>-<slug>``).
BRANCH = f"wl-{ITEM_ID}-parallel-finish-race"
REF = f"refs/heads/{BRANCH}"

#: Pending implementation item that turns this red-first contract green.
PENDING_ITEM = "SA-0MX4SK81O004QV5Y"

XFAIL_REASON = (
    "red-first contract for the concurrent-finish classification; pending "
    f"{PENDING_ITEM} (a tree-identical own-branch ref move is classified as a "
    "parallel finish, not infrastructure)"
)


def _xfail_pending():
    """Strict xfail marker for the not-yet-implemented contract."""
    return pytest.mark.xfail(strict=True, reason=XFAIL_REASON)


# ---------------------------------------------------------------------------
# Fixture: a real main checkout plus a linked guard worktree
# ---------------------------------------------------------------------------


def _linked_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """Create a main checkout on ``dev`` and its linked guard worktree.

    Returns ``(main_checkout, worktree)``. The worktree is placed under the main
    checkout's ``.worklog/worktrees/`` exactly as ``implement.py start`` does.
    """
    repo = gs.init_repo(tmp_path / "main-checkout", default_branch="dev")
    (repo / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    gs.commit_all(repo, "seed")
    worktree = repo / ".worklog" / "worktrees" / BRANCH
    gs.add_worktree(repo, worktree, BRANCH)
    return repo, worktree


def _write_change_set(worktree: Path, content: str) -> None:
    """Write the finish change set into the guarded root (uncommitted)."""
    (worktree / "work.txt").write_text(content, encoding="utf-8")


def _would_be_commit_tree(worktree: Path, index_path: Path) -> str:
    """The tree the commit will produce, via the gate's temp-index staging.

    ``read-tree`` seeds the throwaway index from ``HEAD``; ``add -A`` stages the
    change set exactly as ``git_commit`` will; ``write-tree`` yields the tree
    sha without touching the real index (F6, SA-0MVQHVGFR006W8LG).
    """
    env = {"GIT_INDEX_FILE": str(index_path)}
    gs.run_git(worktree, ["read-tree", "HEAD"], check=True, env=env)
    gs.run_git(worktree, ["add", "-A"], check=True, env=env)
    return gs.run_git(worktree, ["write-tree"], check=True, env=env).stdout.strip()


def _rev_parse(worktree: Path, revision: str) -> str:
    return gs.run_git(worktree, ["rev-parse", revision], check=True).stdout.strip()


def _gate_tree(tree_sha: str) -> dict[str, Any]:
    """The changed-scope gate's would-be-commit summary the verdict binds to."""
    return {
        "tree": tree_sha,
        "available": True,
        "scope": "changed",
        "cached": False,
        "index_unchanged": True,
    }


@dataclass(frozen=True)
class Race:
    """A materialised parallel-finish race, observed from the guard's view."""

    repo: Path
    worktree: Path
    gate_tree: dict[str, Any]
    mutation: str
    old_commit: str
    new_commit: str
    old_tree: str
    new_tree: str


def _build_race(
    tmp_path: Path,
    *,
    staged_content: str = "change set the gate tested\n",
    committed_content: str | None = None,
    worktree_churn: str | None = None,
    main_checkout_deletion: bool = False,
) -> Race:
    """Build a real parallel-finish race and render the guard's mutation.

    Args:
        tmp_path: Per-test temporary directory.
        staged_content: The change set the pre-lock verdict is bound to; it is
            staged into a throwaway index to compute ``gate_tree``.
        committed_content: When given, the parallel run commits **this**
            content instead (a different tree). When ``None`` the parallel run
            commits exactly the staged change set (a tree-identical move).
        worktree_churn: An extra untracked path written into the guarded root
            **after** the parallel commit (a working-tree mutation).
        main_checkout_deletion: Delete a tracked file in the main checkout
            after the parallel commit (a verdict-bearing main-checkout
            mutation — the role-scoped deletion class).

    Returns:
        The observed :class:`Race`, including the mutation string the real
        ``_detect_live_repo_mutation`` would hand the classifier.
    """
    repo, worktree = _linked_worktree(tmp_path)

    _write_change_set(worktree, staged_content)
    gate_sha = _would_be_commit_tree(worktree, tmp_path / "would-be-commit.index")
    before = gs.snapshot_guarded_roots(worktree)
    old_commit = _rev_parse(worktree, "HEAD")
    old_tree = _rev_parse(worktree, "HEAD^{tree}")

    # The parallel finish commits (tree-identical unless a different content is
    # supplied). It run in the same worktree, so the branch ref is what moves.
    if committed_content is not None:
        _write_change_set(worktree, committed_content)
    gs.commit_all(worktree, f"{ITEM_ID}: parallel finish")
    new_commit = _rev_parse(worktree, "HEAD")
    new_tree = _rev_parse(worktree, "HEAD^{tree}")

    if worktree_churn is not None:
        (worktree / "churn.txt").write_text(worktree_churn, encoding="utf-8")
    if main_checkout_deletion:
        (repo / "seed.txt").unlink()

    mutation = run_tests._detect_live_repo_mutation(worktree, before)["mutation"]
    assert mutation, "the fixture must produce a live-repo mutation"
    assert "moved ref" in mutation and REF in mutation, mutation

    return Race(
        repo=repo,
        worktree=worktree,
        gate_tree=_gate_tree(gate_sha),
        mutation=mutation,
        old_commit=old_commit,
        new_commit=new_commit,
        old_tree=old_tree,
        new_tree=new_tree,
    )


def _prelock_verdict(
    race: Race, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Resolve the pre-lock verdict with ``run_tests`` stubbed at the boundary.

    The payload is the ``live_repo_mutation`` shape ``guarded_run_all`` returns
    for a failing guarded run: no structured failures, no notices, and the real
    rendered mutation text.
    """
    result = {
        "success": False,
        "failures": [],
        "notices": [],
        "cached": False,
        "skipped": False,
        "tooling": "suite",
        "scope": "full",
        "live_repo_mutation": race.mutation,
    }
    monkeypatch.setattr(implement, "run_tests", lambda *args, **kwargs: dict(result))
    return implement.resolve_prelock_full_suite_verdict(
        str(race.worktree), race.gate_tree
    )


# ---------------------------------------------------------------------------
# AC1 — tree-identical own-branch move is a concurrent/parallel finish
# ---------------------------------------------------------------------------


@_xfail_pending()
def test_tree_identical_own_branch_move_is_a_parallel_finish(tmp_path, monkeypatch):
    """A tree-identical own-branch ref move resolves as a parallel finish.

    The tested tree is still the tree at the branch tip, so the verdict is
    ``success`` and labelled ``concurrent_finish`` with the full evidence
    (ref, old/new commits, both trees) and no infrastructure ``failure_kind``.
    """
    race = _build_race(tmp_path)
    assert race.new_tree == race.gate_tree["tree"], (
        "the fixture must commit the tested change set (tree-identical move)"
    )

    entry = _prelock_verdict(race, monkeypatch)

    assert entry["success"] is True, entry
    assert entry["verdict"] == "concurrent_finish", entry
    assert "failure_kind" not in entry, entry
    assert entry["ref"] == REF, entry
    assert entry["old_commit"] == race.old_commit, entry
    assert entry["new_commit"] == race.new_commit, entry
    assert entry["old_tree"] == race.old_tree, entry
    assert entry["new_tree"] == race.new_tree, entry


# ---------------------------------------------------------------------------
# AC1 premise — live pin: today there is no concurrent_finish verdict yet
# ---------------------------------------------------------------------------


def test_red_first_pin_no_concurrent_finish_verdict_yet(tmp_path, monkeypatch):
    """Pins that the classifier emits **no** ``concurrent_finish`` verdict today.

    Deliberately live (not ``xfail``): it passes against the current classifier
    and **fails** the moment ``SA-0MX4SK81O004QV5Y`` lands the classification.
    That failure is the signal to remove every ``_xfail_pending()`` marker in
    this module and retire this pin — the module must not carry a stale
    expectation into the green tree. It also proves the fixture is real: a
    broken fixture fails here, not silently inside a strict ``xfail``.
    """
    race = _build_race(tmp_path)

    if "concurrent_finish" in race.mutation:
        pytest.fail(
            "The guard now emits a concurrent_finish verdict. Retire this pin "
            "and remove the strict xfail markers in "
            "test_finish_parallel_finish_race.py; the contract is now the live "
            "expectation."
        )

    entry = _prelock_verdict(race, monkeypatch)

    assert entry.get("verdict") != "concurrent_finish", entry
    assert entry["success"] is False, entry
    assert entry["verdict"] == "red", entry
    assert entry["failure_kind"] == implement.GATE_FAILURE_INFRASTRUCTURE, entry


# ---------------------------------------------------------------------------
# AC2 — a different tree keeps the infrastructure abort, naming both trees
# ---------------------------------------------------------------------------


@_xfail_pending()
def test_different_tree_ref_move_stays_infrastructure_red(tmp_path, monkeypatch):
    """A ref move to a different tree is never reclassified.

    The branch tip's tree differs from the would-be-commit tree, so the moved
    commit is not the content the verdict tested: the run stays red for
    infrastructure, and the mutation text names both trees so the mismatch is
    diagnosable without re-running git.
    """
    race = _build_race(tmp_path, committed_content="different parallel content\n")
    assert race.new_tree != race.gate_tree["tree"], (
        "the fixture must commit a different tree than the tested change set"
    )

    entry = _prelock_verdict(race, monkeypatch)

    assert entry["success"] is False, entry
    assert entry["verdict"] == "red", entry
    assert entry["failure_kind"] == implement.GATE_FAILURE_INFRASTRUCTURE, entry

    detail = entry["detail"]
    assert race.gate_tree["tree"] in detail, (
        "the mutation text must name the would-be-commit (gate) tree: "
        f"{detail}"
    )
    assert race.new_tree in detail, (
        f"the mutation text must name the moved-to commit's tree: {detail}"
    )

    message = implement._prelock_full_suite_failure_message(ITEM_ID, entry)
    assert "reason: infrastructure" in message, message


# ---------------------------------------------------------------------------
# AC3 — working-tree churn is never reclassified
# ---------------------------------------------------------------------------


def test_working_tree_churn_is_never_reclassified(tmp_path, monkeypatch):
    """A tree-identical ref move plus working-tree churn keeps infrastructure.

    The ref move is tree-identical, but a guarded path was also written in the
    working tree. Only a mutation whose *sole* component is the own-branch ref
    move may be reclassified, so the run must stay red.
    """
    race = _build_race(tmp_path, worktree_churn="churn in a guarded path\n")
    assert race.new_tree == race.gate_tree["tree"], (
        "the fixture's ref move must be tree-identical"
    )
    assert "churn.txt" in race.mutation and "added path" in race.mutation, (
        f"the fixture must also carry working-tree churn: {race.mutation}"
    )

    entry = _prelock_verdict(race, monkeypatch)

    assert entry["success"] is False, entry
    assert entry["verdict"] == "red", entry
    assert entry["failure_kind"] == implement.GATE_FAILURE_INFRASTRUCTURE, entry


# ---------------------------------------------------------------------------
# AC4 — main-checkout churn is never reclassified
# ---------------------------------------------------------------------------


def test_main_checkout_mutation_is_never_reclassified(tmp_path, monkeypatch):
    """A tree-identical worktree ref move plus main-checkout churn stays red.

    The main checkout is a second guarded root. Even when the worktree branch
    move is tree-identical, a mutation of the main checkout must keep the
    infrastructure abort — the reclassification is only valid for the guarded
    root's own branch.
    """
    race = _build_race(tmp_path, main_checkout_deletion=True)
    assert race.new_tree == race.gate_tree["tree"], (
        "the fixture's worktree ref move must be tree-identical"
    )
    assert "main checkout" in race.mutation, (
        f"the fixture must mutate the main checkout: {race.mutation}"
    )

    entry = _prelock_verdict(race, monkeypatch)

    assert entry["success"] is False, entry
    assert entry["verdict"] == "red", entry
    assert entry["failure_kind"] == implement.GATE_FAILURE_INFRASTRUCTURE, entry


# ---------------------------------------------------------------------------
# AC5 — the strict-xfail convention names the pending item
# ---------------------------------------------------------------------------


#: The new-behaviour tests that must carry a strict xfail until the
#: classification lands. Kept explicit so a renamed/removed test is noticed.
_AC1_AC2_TESTS = (
    "test_tree_identical_own_branch_move_is_a_parallel_finish",
    "test_different_tree_ref_move_stays_infrastructure_red",
)


def test_ac1_ac2_tests_carry_a_strict_xfail_naming_the_pending_item():
    """Every AC1/AC2 test carries a strict xfail naming the pending item.

    A ``strict`` marker makes an unexpected pass fail loudly; naming the pending
    item keeps the commitment traceable. This meta-test is the live assertion of
    the test-first convention, and is retired (with the markers) when the
    classification lands.
    """
    module = sys.modules[__name__]
    for name in _AC1_AC2_TESTS:
        func = getattr(module, name)
        marks = [mark for mark in getattr(func, "pytestmark", []) if mark.name == "xfail"]
        assert marks, f"{name} must carry a strict xfail marker"
        mark = marks[0]
        assert mark.kwargs.get("strict") is True, f"{name} xfail must be strict: {mark}"
        reason = str(mark.kwargs.get("reason", ""))
        assert PENDING_ITEM in reason, (
            f"{name} xfail reason must name {PENDING_ITEM}: {reason}"
        )
