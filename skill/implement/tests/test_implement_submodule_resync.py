
# <!-- REFACTOR-SA-0MXHKPCBX007C33M
# smell: ruff_specific
# severity: medium
# description: Unpacked variable `v1` is never used
# -->
"""Worktree submodule re-sync to the gitlinks ``HEAD`` records.

RISE-0MX62RNN4006XX1M: ``git rebase`` rewrites the superproject tree but never
touches a submodule working tree. A worktree forked from a ``dev`` whose
``core`` gitlink was at ``6457a8f5`` and rebased onto a ``dev`` recording
``8b8261c9`` therefore kept ``core`` at ``6457a8f5``; the dev-push full suite
then measured stale engine code and redded deterministically — a false red,
since the committed tree was correct.

What is pinned here
-------------------
* **AC1 — start re-syncs (create *and* resume).** A resumed worktree whose
  submodule checkout is stale is moved to the gitlink its ``HEAD`` records,
  and ``phase_start`` reports it (``steps.submodules.sync``).
* **AC2 — the finish recovery rebase re-syncs before the retry push.** The
  composition the dev-push gate measures equals the composition the rebased
  commit records, asserted *inside* the push.
* **AC3 — a mismatch is loud and named.** The diagnostic names the submodule
  path, the recorded gitlink and the commit actually checked out, and it is
  posted as a work-item comment instead of surfacing as an opaque suite red.
* **AC4 — genuine in-submodule work is never force-cleaned.** A dirty
  submodule is reported ``local_modifications`` and left byte-for-byte intact.
* **Fail-open.** An unreachable gitlink (a recorded commit no reachable ref
  carries) names the problem and never raises; a repo with no submodules is a
  no-op; nothing fetches by bare SHA.

Hermetic by construction: real local git repositories (``shared.git_sandbox``
factories, including real submodules and a real ``file://`` bare remote for the
rebase recovery); the build, the push and the worklog store are stubbed in the
style of ``test_finish_gate_build_churn.py``.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

from shared import git_sandbox as gs

from skill.implement.scripts import implement

CORE = "core"
ITEM_ID = "SA-SUBRESYNC"
FEATURE_BRANCH = "wl-sa-subresync-test-item"


# ---------------------------------------------------------------------------
# fixtures — a game repo composing an engine submodule at ``core``
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return gs.run_git(repo, list(args))


def _engine_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """An engine repo with commits ``v1`` and ``v2`` (``v1`` is an ancestor)."""
    engine = gs.init_repo(tmp_path / "engine", default_branch="dev")
    (engine / "lib.txt").write_text("v1\n", encoding="utf-8")
    gs.commit_all(engine, "engine v1")
    v1 = _git(engine, "rev-parse", "HEAD").stdout.strip()
    (engine / "lib.txt").write_text("v1\nv2\n", encoding="utf-8")
    gs.commit_all(engine, "engine v2")
    v2 = _git(engine, "rev-parse", "HEAD").stdout.strip()
    return engine, v1, v2


def _game_repo(tmp_path: Path, engine: Path, core_commit: str) -> Path:
    """A game repo whose ``dev`` records *core_commit* as the ``core`` gitlink."""
    game = gs.init_repo(tmp_path / "game", default_branch="dev")
    (game / ".gitignore").write_text("__pycache__/\n.worklog/\n", encoding="utf-8")
    (game / "README.md").write_text("# Game\n", encoding="utf-8")
    gs.commit_all(game, "seed")
    _git(
        game,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        "-b",
        "dev",
        str(engine),
        CORE,
    )
    _move_gitlink(game, core_commit)
    gs.commit_all(game, "record the engine pin")
    return game


def _move_gitlink(repo: Path, core_commit: str) -> None:
    """Move the ``core`` checkout and stage it (the ``engine:sync`` shape)."""
    _git(repo / CORE, "checkout", "-q", "--detach", core_commit)
    _git(repo, "add", CORE)


def _populate_worktree_submodule(worktree: Path) -> None:
    """Initialise the worktree's submodule exactly as ``start`` would."""
    _git(
        worktree,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "--init",
    )


def _core_head(repo: Path) -> str:
    return _git(repo / CORE, "rev-parse", "HEAD").stdout.strip()


def _gitlink(repo: Path) -> str:
    return _git(repo, "rev-parse", f"HEAD:{CORE}").stdout.strip()


def _rebase_advanced_worktree(
    tmp_path: Path, worktree_path: Path | None = None
) -> tuple[Path, Path, str, str]:
    """Reproduce the defect: a rebase advances the pin, the checkout stays put.

    The worktree is forked from a ``dev`` recording engine ``v1``; ``dev`` then
    records ``v2``; the worktree's feature commit is rebased onto it. Git
    rewrites the superproject tree (``HEAD`` now records ``v2``) but leaves the
    ``core`` checkout at ``v1`` — the exact shape that false-redded the suite.

    Returns:
        ``(game, worktree, v1, v2)``.
    """
    engine, v1, v2 = _engine_repo(tmp_path)
    game = _game_repo(tmp_path, engine, v1)
    worktree = gs.add_worktree(
        game, worktree_path or tmp_path / "wt", FEATURE_BRANCH, base="dev"
    )
    _populate_worktree_submodule(worktree)
    (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
    gs.commit_all(worktree, "feature work")
    _move_gitlink(game, v2)
    gs.commit_all(game, "advance the engine pin")
    _git(worktree, "rebase", "dev")
    return game, worktree, v1, v2


# ---------------------------------------------------------------------------
# AC1 / AC3 — the re-sync itself
# ---------------------------------------------------------------------------


def test_resync_moves_stale_checkout_to_recorded_gitlink(tmp_path):
    """AC1: a stale checkout is moved to the gitlink ``HEAD`` records."""
    _, worktree, v1, v2 = _rebase_advanced_worktree(tmp_path)
    assert _gitlink(worktree) == v2
    assert _core_head(worktree) == v1, "the rebase must leave the checkout stale"

    with patch.object(implement, "wl_add_comment", return_value=True):
        entry = implement._sync_submodule_worktrees(
            str(worktree), work_item_id=ITEM_ID, reason="resume"
        )

    assert entry["applicable"] is True, entry
    assert entry["ok"] is True, entry
    assert [item["path"] for item in entry["resynced"]] == [CORE], entry
    assert entry["resynced"][0]["recorded"] == v2
    assert entry["resynced"][0]["head"] == v1
    assert _core_head(worktree) == v2, (
        "the core checkout must equal the gitlink HEAD records, so the full "
        "suite measures the committed composition"
    )
    assert CORE not in _git(worktree, "status", "--porcelain").stdout, (
        "the re-synced worktree must no longer report the submodule as modified"
    )


def test_mismatch_diagnostic_is_loud_and_named(tmp_path):
    """AC3: the diagnostic names the path, the gitlink and the checked-out HEAD."""
    _, worktree, v1, v2 = _rebase_advanced_worktree(tmp_path)
    comment = MagicMock(return_value=True)

    with patch.object(implement, "wl_add_comment", comment):
        entry = implement._sync_submodule_worktrees(
            str(worktree), work_item_id=ITEM_ID, reason="post_rebase"
        )

    assert comment.call_count == 1, "a mismatch must be reported on the work item"
    posted = comment.call_args.args[1]
    assert ITEM_ID == comment.call_args.args[0]
    for expected in (CORE, v1, v2, "mismatch", "post_rebase", str(worktree)):
        assert expected in posted, (
            f"the diagnostic must name {expected!r} so the staleness is not an "
            f"opaque suite red; got:\n{posted}"
        )
    assert entry["message"] == posted


def test_in_sync_worktree_posts_no_diagnostic(tmp_path):
    """A worktree whose composition already matches is silent."""
    _, worktree, _, _ = _rebase_advanced_worktree(tmp_path)
    with patch.object(implement, "wl_add_comment", return_value=True):
        implement._sync_submodule_worktrees(str(worktree), reason="resume")

    comment = MagicMock(return_value=True)
    with patch.object(implement, "wl_add_comment", comment):
        entry = implement._sync_submodule_worktrees(
            str(worktree), work_item_id=ITEM_ID, reason="resume"
        )

    assert [item["path"] for item in entry["in_sync"]] == [CORE], entry
    assert entry["resynced"] == []
    assert entry["message"] == ""
    comment.assert_not_called()


# ---------------------------------------------------------------------------
# AC4 — never discard genuine in-submodule work
# ---------------------------------------------------------------------------


def test_local_submodule_work_is_reported_not_force_cleaned(tmp_path):
    """AC4: a dirty submodule is named ``local_modifications`` and left intact."""
    _, worktree, v1, v2 = _rebase_advanced_worktree(tmp_path)
    precious = worktree / CORE / "lib.txt"
    precious.write_text("precious local edit\n", encoding="utf-8")
    comment = MagicMock(return_value=True)

    with patch.object(implement, "wl_add_comment", comment):
        entry = implement._sync_submodule_worktrees(
            str(worktree), work_item_id=ITEM_ID, reason="post_rebase"
        )

    assert entry["ok"] is False, entry
    assert [item["path"] for item in entry["unrestorable"]] == [CORE], entry
    assert entry["unrestorable"][0]["reason"] == "local_modifications"
    assert entry["unrestorable"][0]["recorded"] == v2
    # The submodule's own work survives byte-for-byte and the checkout is not
    # silently reset; the mismatch is named on the work item instead.
    assert precious.read_text(encoding="utf-8") == "precious local edit\n"
    assert _core_head(worktree) == v1
    assert comment.call_count == 1
    assert "local_modifications" in comment.call_args.args[1]


def test_unreachable_gitlink_is_fail_open_and_named(tmp_path):
    """An unobtainable recorded commit names the problem and never raises."""
    engine, v1, _ = _engine_repo(tmp_path)
    game = _game_repo(tmp_path, engine, v1)
    ghost = "0123456789abcdef0123456789abcdef01234567"
    _git(game, "update-index", "--add", "--cacheinfo", f"160000,{ghost},{CORE}")
    # Commit the pointer directly: a blanket ``git add -A`` would re-stage the
    # real checkout and quietly undo the unobtainable gitlink.
    _git(game, "commit", "-q", "-m", "record an unobtainable engine pin")
    assert _gitlink(game) == ghost

    comment = MagicMock(return_value=True)
    with patch.object(implement, "wl_add_comment", comment):
        entry = implement._sync_submodule_worktrees(
            str(game), work_item_id=ITEM_ID, reason="resume"
        )

    assert entry["ok"] is False, entry
    assert entry["unrestorable"][0]["reason"] == "unresolvable", entry
    assert ghost in entry["message"]
    assert _core_head(game) == v1, "an unobtainable pin never moves the checkout"
    assert comment.call_count == 1


def test_repo_without_submodules_is_a_noop(tmp_path):
    """A repository with no gitlinks is untouched and silent."""
    plain = gs.init_repo(tmp_path / "plain", default_branch="dev")
    (plain / "README.md").write_text("# Plain\n", encoding="utf-8")
    gs.commit_all(plain, "init")
    comment = MagicMock(return_value=True)

    with patch.object(implement, "wl_add_comment", comment):
        entry = implement._sync_submodule_worktrees(
            str(plain), work_item_id=ITEM_ID, reason="resume"
        )

    assert entry == {
        "reason": "resume",
        "worktree_path": str(plain),
        "applicable": False,
        "in_sync": [],
        "resynced": [],
        "unrestorable": [],
        "unrecorded": [],
        "ok": True,
        "message": "",
    }
    comment.assert_not_called()


# ---------------------------------------------------------------------------
# AC1 — the ``start`` call site (resumed worktree)
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _start_harness(*, ensure_submodules: bool | None = None):
    """Patch ``phase_start``'s external boundaries (worktree logic stays real).

    Args:
        ensure_submodules: When given, replace the real submodule
            initialisation step with this result — the fail-open path a
            resume takes when ``git submodule update`` cannot repair the
            checkout.
    """
    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(implement, "is_code_freeze_active", return_value=False)
        )
        stack.enter_context(patch.object(implement, "git_status", return_value="## dev\n"))
        stack.enter_context(
            patch.object(implement, "git_has_dirty_files", return_value=False)
        )
        stack.enter_context(
            patch.object(
                implement,
                "check_orphaned_stashes",
                return_value={
                    "total_stashes": 0,
                    "orphaned_stashes": [],
                    "matched_stashes": [],
                    "has_orphaned": False,
                    "warning": None,
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "wl_show",
                return_value={
                    "id": ITEM_ID,
                    "title": "Test item",
                    "risk": "Low",
                    "effort": "S",
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "_check_and_evaluate_risk_effort",
                return_value={
                    "success": True,
                    "estimates_provided": True,
                    "risk": "Low",
                    "effort": "S",
                },
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "_sync_parent_branch_locked",
                return_value={"method": "skipped", "success": True},
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "warn_self_referential_upstream",
                return_value={"status": "ok", "defect_count": 0},
            )
        )
        stack.enter_context(
            patch.object(
                implement,
                "_prepare_node_modules",
                return_value={
                    "link_created": False,
                    "shared_resolution_ok": True,
                    "shared_resolution": {
                        "applicable": False,
                        "ok": True,
                        "resolved_root": None,
                    },
                },
            )
        )
        stack.enter_context(
            patch.object(implement, "_ensure_nested_node_modules_symlinks", return_value=0)
        )
        stack.enter_context(patch.object(implement, "_store_signal_globals"))
        stack.enter_context(patch.object(implement, "_register_signal_handlers"))
        if ensure_submodules is not None:
            stack.enter_context(
                patch.object(
                    implement, "_ensure_submodules", return_value=ensure_submodules
                )
            )
        stack.enter_context(patch.object(implement, "write_state"))
        stack.enter_context(patch.object(implement, "wl_add_comment", return_value=True))
        stack.enter_context(patch.object(implement, "StatusLifecycle", MagicMock()))
        stack.enter_context(
            patch.object(implement, "_parse_expected_dirty", return_value=set())
        )
        stack.enter_context(
            patch.object(implement, "load_implement_extension", return_value=None)
        )
        yield


def test_start_resyncs_a_resumed_worktree(tmp_path, monkeypatch):
    """AC1: ``start`` re-syncs a resumed worktree when init could not.

    ``_ensure_submodules`` is documented as fail-open; when its
    ``git submodule update`` cannot repair the checkout (unreachable pointer,
    a transient clone failure) the worktree used to be handed to the session
    stale. The re-sync is the guarantee, and it is recorded in the report.
    """
    canonical = Path(
        implement.worktree_path_for(ITEM_ID, implement.slug_from_title("Test item"))
    )
    game, worktree, v1, v2 = _rebase_advanced_worktree(
        tmp_path, worktree_path=tmp_path / "game" / canonical
    )
    assert worktree == game / canonical, "fixture must use the canonical path"
    assert _core_head(worktree) == v1

    monkeypatch.chdir(game)
    with _start_harness(ensure_submodules=False):
        report = implement.phase_start(ITEM_ID, json_output=True)

    assert report["success"] is True, report
    assert report.get("resumed") is True, report
    sync = report["steps"]["submodules"]["sync"]
    assert sync["reason"] == "resume", sync
    assert [item["path"] for item in sync["resynced"]] == [CORE], sync
    assert _core_head(worktree) == v2, (
        "start must hand the session a worktree whose submodule composition "
        "matches the gitlink HEAD records"
    )


def test_start_verifies_the_composition_after_initialisation(tmp_path, monkeypatch):
    """AC1: after a successful init the resumed worktree is verified in sync."""
    canonical = Path(
        implement.worktree_path_for(ITEM_ID, implement.slug_from_title("Test item"))
    )
    game, worktree, _, v2 = _rebase_advanced_worktree(
        tmp_path, worktree_path=tmp_path / "game" / canonical
    )

    monkeypatch.chdir(game)
    with _start_harness():
        report = implement.phase_start(ITEM_ID, json_output=True)

    assert report["success"] is True, report
    sync = report["steps"]["submodules"]["sync"]
    assert sync["applicable"] is True, sync
    assert sync["ok"] is True, sync
    assert [item["path"] for item in sync["in_sync"]] == [CORE], sync
    assert _core_head(worktree) == v2
    assert _gitlink(worktree) == v2


# ---------------------------------------------------------------------------
# AC2 — the ``finish`` recovery rebase
# ---------------------------------------------------------------------------


def _push_ready_repo(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """A worktree behind an advanced ``origin/dev`` — a non-fast-forward push.

    Returns:
        ``(game, worktree, v1, v2)`` with ``origin/dev`` recording ``v2``.
    """
    engine, v1, v2 = _engine_repo(tmp_path)
    game = _game_repo(tmp_path, engine, v1)
    remote = gs.init_bare_remote(tmp_path / "origin.git")
    gs.add_remote(game, "origin", str(remote))
    _git(game, "push", "-q", "origin", "dev:refs/heads/dev")
    worktree = gs.add_worktree(game, tmp_path / "wt", FEATURE_BRANCH, base="dev")
    _populate_worktree_submodule(worktree)
    (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
    gs.commit_all(worktree, "feature work")
    # ``dev`` advances (and is published) after the worktree was forked.
    _move_gitlink(game, v2)
    gs.commit_all(game, "advance the engine pin")
    _git(game, "push", "-q", "origin", "dev:refs/heads/dev")
    return game, worktree, v1, v2


def test_recovery_rebase_resyncs_before_the_retry_push(tmp_path):
    """AC2: the retry push is gated on the rebased tree's recorded composition."""
    game, worktree, v1, v2 = _push_ready_repo(tmp_path)
    commit_before = _git(worktree, "rev-parse", "HEAD").stdout.strip()
    observed: dict[str, str] = {}

    def _push(push_cwd, _branch, _commit, evidence_out=None):
        observed["cwd"] = push_cwd
        observed["gitlink"] = implement._head_gitlinks(push_cwd)[CORE]
        observed["checkout"] = _core_head(Path(push_cwd))
        observed["recorded_dev"] = v2
        return True

    sync_out: dict = {}
    with patch.object(implement, "run_build", return_value={
        "success": True,
        "stdout": "stubbed build",
        "stderr": "",
        "exit_code": 0,
        "skipped": False,
    }), patch.object(implement, "git_push_to_dev", side_effect=_push), patch.object(
        implement, "wl_add_comment", return_value=True
    ):
        new_commit = implement._recover_non_fast_forward_push(
            worktree_path=str(worktree),
            repo_root=str(game),
            branch=FEATURE_BRANCH,
            commit_hash=commit_before,
            exc=implement.PushNonFastForwardError(
                commit_before,
                FEATURE_BRANCH,
                "fetch first",
                f"git rebase origin/dev && git push origin {FEATURE_BRANCH}:refs/heads/dev",
            ),
            work_item_id=ITEM_ID,
            ff_retry_out={},
            rebase_build_out={},
            submodule_sync_out=sync_out,
        )

    assert observed["cwd"] == str(worktree), "the retry push runs from the worktree"
    assert observed["gitlink"] == v2, observed
    assert observed["checkout"] == observed["gitlink"], (
        "the retry push must be gated on the composition the rebased commit "
        f"records; checkout={observed['checkout']} gitlink={observed['gitlink']}"
    )
    assert [item["path"] for item in sync_out["resynced"]] == [CORE], sync_out
    assert sync_out["reason"] == "post_rebase"
    assert new_commit != commit_before, "the rebase must rewrite the commit"


# ---------------------------------------------------------------------------
# AC6 — the docs name the behaviour
# ---------------------------------------------------------------------------


def test_skill_md_documents_the_submodule_resync():
    """AC6: the implement skill documents the re-sync before gating."""
    text = (REPO_ROOT / "skill" / "implement" / "SKILL.md").read_text(encoding="utf-8")
    for expected in ("re-sync", "gitlinks", "force-cleaned"):
        assert expected in text, (
            f"skill/implement/SKILL.md must document the submodule re-sync "
            f"(missing {expected!r})"
        )
