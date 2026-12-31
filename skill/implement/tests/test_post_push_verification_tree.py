"""Post-push verification must read the tree-keyed gate verdict.

Regression coverage for SA-0MWAXC5TD00461FN.

The dev-push full-suite gate binds its verdict to the pushed commit's **tree**
(``git rev-parse <commit>^{tree}``) and records it with
``fingerprint_kind="tree"`` (SA-0MW7C6BMZ00931JG). The post-push verification in
``implement.py finish`` used to query the cache only by the loose
``HEAD + dirty`` worktree fingerprint, so the gate's tree-keyed entry was never
visible: **every** successful push was reported as ``verdict=missing`` and the
terminal transition was refused, auto-filing a spurious
``[test-failure] post-push full-suite verification: no valid full-suite cache
entry`` item.

These tests exercise the real ``_resolve_post_push_verification`` against a
hermetic repository and the real per-repo cache; only the suite-command
resolver is stubbed (the real resolver needs the test skill's project layout,
which is irrelevant to the cache-key bug).
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

import command_closure
import test_cache
from shared import git_sandbox as gs

from skill.implement.scripts import implement

#: One canonical full-suite command; the exact string does not matter, only
#: that the producer (gate) and consumer (verification) resolve the same one.
COMMAND = "pytest -q -r a --disable-warnings"


def _make_repo(tmp_path: Path) -> Path:
    """A hermetic dev-branch repository with a per-repo ``.worklog`` cache.

    Carries a minimal pytest fixture so ``compute_command_closure_digest``
    resolves a real closure for :data:`COMMAND` against any committed tree.
    """
    repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
    (repo / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
    (repo / "README.md").write_text("# fixture\n", encoding="utf-8")
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_demo.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    gs.commit_all(repo, "seed")
    # Created after the commit (gitignored) so the working tree stays clean.
    (repo / ".worklog").mkdir()
    return repo


def _head_commit(repo: Path) -> str:
    return gs.run_git(repo, ["rev-parse", "HEAD"], check=True).stdout.strip()


def _head_tree(repo: Path) -> str:
    return gs.run_git(repo, ["rev-parse", "HEAD^{tree}"], check=True).stdout.strip()


def _store_tree_entry(
    repo: Path,
    command: str,
    tree: str,
    *,
    exit_code: int = 0,
    stdout: str = "1 passed\n",
    stderr: str = "",
) -> None:
    """Record a full-suite verdict keyed on *tree*, exactly as the gate does."""
    test_cache.store(
        command,
        tree,
        cwd=str(repo),
        stdout=stdout,
        stderr=stderr,
        exit_code=exit_code,
        scope="full",
        test_type="full",
        fingerprint_kind=test_cache.FINGERPRINT_KIND_TREE,
    )


def _closure_digest(repo: Path, tree: str) -> str:
    digest = command_closure.compute_command_closure_digest(
        str(repo), COMMAND, target_tree=tree
    )
    assert digest, "fixture must resolve a real closure for COMMAND"
    return digest


def _store_closure_reuse_mirror(
    repo: Path,
    tree: str,
    *,
    completed_at: float | None = None,
    closure: str | None = None,
    measured_tree: str = "a" * 40,
    exit_code: int = 0,
    verdict_origin: str = "command_closure_reuse",
) -> None:
    """Store a tree-keyed command-closure-reuse mirror exactly as run_cached."""
    test_cache.store(
        COMMAND,
        tree,
        cwd=str(repo),
        stdout="1 passed\n",
        stderr="",
        exit_code=exit_code,
        completed_at=(
            time.time() - test_cache.DEFAULT_TTL_SECONDS - 600
            if completed_at is None
            else completed_at
        ),
        scope="full",
        test_type="full",
        fingerprint_kind=test_cache.FINGERPRINT_KIND_TREE,
        extra_metadata={
            "verdict_origin": verdict_origin,
            "measured_tree": measured_tree,
            "command_closure": (
                _closure_digest(repo, tree) if closure is None else closure
            ),
        },
    )


def _stub_commands(monkeypatch) -> None:
    monkeypatch.setattr(
        implement, "_resolve_full_suite_commands", lambda _cwd: [COMMAND]
    )


def test_tree_keyed_full_suite_entry_satisfies_post_push_verification(
    tmp_path: Path, monkeypatch
) -> None:
    """The pushed tree's gate entry is found and yields a green verdict.

    Bug premise pinned first: the tree-keyed entry is *invisible* to the loose
    worktree query (a different fingerprint and a different provenance kind),
    which is exactly why the old verification reported ``missing``.
    """
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    tree = _head_tree(repo)
    _store_tree_entry(repo, COMMAND, tree)
    _stub_commands(monkeypatch)

    assert test_cache.query_cached(COMMAND, cwd=str(repo)) is None, (
        "premise: a tree-keyed gate entry is not loose-worktree evidence"
    )

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), commit
    )

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    assert verification["success"] is True
    assert verification["executed"] is False
    assert verification["tree"] == tree
    entry = verification["entries"][0]
    assert entry["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    assert entry["fingerprint_kind"] == "tree"
    assert entry["cache_root"] == str(repo)


def test_entry_for_a_different_tree_does_not_satisfy_verification(
    tmp_path: Path, monkeypatch
) -> None:
    """A verdict recorded for another tree is never served (fail-closed)."""
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    _store_tree_entry(repo, COMMAND, "f" * 40)
    _stub_commands(monkeypatch)

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), commit
    )

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_MISSING
    assert verification["entries"][0]["verdict"] == (
        implement.POST_PUSH_VERDICT_MISSING
    )


def test_red_tree_keyed_entry_refuses_the_transition(
    tmp_path: Path, monkeypatch
) -> None:
    """A red tree-keyed verdict is reported red, not green/missing."""
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    tree = _head_tree(repo)
    _store_tree_entry(
        repo,
        COMMAND,
        tree,
        exit_code=1,
        stdout="FAILED tests/test_demo.py::test_boom - AssertionError\n",
    )
    _stub_commands(monkeypatch)

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), commit
    )

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_RED
    assert verification["entries"][0]["exit_code"] == 1


def test_legacy_loose_entry_is_still_evidence_without_a_commit(
    tmp_path: Path, monkeypatch
) -> None:
    """Without a commit the historical loose-worktree query still applies."""
    repo = _make_repo(tmp_path)
    loose_state = test_cache.compute_git_state(str(repo), strict=True)
    test_cache.store(
        COMMAND,
        loose_state,
        cwd=str(repo),
        stdout="1 passed\n",
        stderr="",
        exit_code=0,
        scope="full",
        test_type="full",
        fingerprint_kind=test_cache.FINGERPRINT_KIND_WORKTREE,
    )
    _stub_commands(monkeypatch)

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo)
    )

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    assert verification["tree"] is None


def test_full_suite_cache_present_recognises_the_tree_keyed_entry(
    tmp_path: Path, monkeypatch
) -> None:
    """The dev-push gate evidence path also reads the tree-keyed entry.

    Companion regression for ``_full_suite_cache_present``: its worktree-only
    query would report ``no-evidence`` after a successful push even though the
    (fixed) post-push verification finds a green tree entry.
    """
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    tree = _head_tree(repo)
    _store_tree_entry(repo, COMMAND, tree)
    _stub_commands(monkeypatch)

    assert implement._full_suite_cache_present(str(repo), commit) is True
    assert implement._full_suite_cache_present(str(repo)) is False, (
        "the loose-only query must not fabricate evidence"
    )


# ---------------------------------------------------------------------------
# Command-closure reuse past the raw TTL (SA-0MXT66PDA001PCFU)
# ---------------------------------------------------------------------------


def test_expired_command_closure_reuse_is_revalidated_and_green(
    tmp_path: Path, monkeypatch
) -> None:
    """An expired closure-reuse mirror whose closure still matches is green."""
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    tree = _head_tree(repo)
    closure = _closure_digest(repo, tree)
    expired_at = time.time() - test_cache.DEFAULT_TTL_SECONDS - 600
    _store_closure_reuse_mirror(
        repo,
        tree,
        completed_at=expired_at,
        closure=closure,
        measured_tree="a" * 40,
    )
    _stub_commands(monkeypatch)

    # Premise: the default read path still misses an expired entry.
    assert (
        test_cache.query_cached(
            COMMAND,
            cwd=str(repo),
            fingerprint=tree,
            fingerprint_kind=test_cache.FINGERPRINT_KIND_TREE,
        )
        is None
    )

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), commit
    )

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    assert verification["success"] is True
    assert verification["executed"] is False
    entry = verification["entries"][0]
    assert entry["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    assert entry["verdict_origin"] == "command_closure_reuse"
    assert entry["measured_tree"] == "a" * 40
    assert entry["command_closure"] == closure
    assert entry["completed_at"] == expired_at


def test_expired_closure_reuse_with_mismatched_closure_is_missing(
    tmp_path: Path, monkeypatch
) -> None:
    """A closure digest that no longer matches the pushed tree fails closed."""
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    tree = _head_tree(repo)
    _store_closure_reuse_mirror(repo, tree, closure="0" * 64)
    _stub_commands(monkeypatch)

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), commit
    )

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_MISSING
    assert verification["success"] is False
    assert verification["entries"][0]["verdict"] == (
        implement.POST_PUSH_VERDICT_MISSING
    )


def test_expired_closure_reuse_with_unresolvable_closure_is_missing(
    tmp_path: Path, monkeypatch
) -> None:
    """An unresolvable closure recomputation fails closed (never green)."""
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    tree = _head_tree(repo)
    _store_closure_reuse_mirror(
        repo, tree, closure=_closure_digest(repo, tree)
    )
    _stub_commands(monkeypatch)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("closure unavailable")

    monkeypatch.setattr(
        command_closure, "compute_command_closure_digest", _boom
    )

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), commit
    )

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_MISSING
    assert verification["success"] is False


def test_expired_direct_tree_verdict_without_closure_proof_is_missing(
    tmp_path: Path, monkeypatch
) -> None:
    """A genuinely expired direct entry (no closure proof) still refuses."""
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    tree = _head_tree(repo)
    test_cache.store(
        COMMAND,
        tree,
        cwd=str(repo),
        stdout="1 passed\n",
        stderr="",
        exit_code=0,
        completed_at=time.time() - test_cache.DEFAULT_TTL_SECONDS - 600,
        scope="full",
        test_type="full",
        fingerprint_kind=test_cache.FINGERPRINT_KIND_TREE,
    )
    _stub_commands(monkeypatch)

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), commit
    )

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_MISSING
    assert verification["success"] is False


def test_red_closure_reuse_verdict_still_refuses_whatever_its_age(
    tmp_path: Path, monkeypatch
) -> None:
    """A red cached verdict never turns green, expired or fresh."""
    repo = _make_repo(tmp_path)
    commit = _head_commit(repo)
    tree = _head_tree(repo)
    closure = _closure_digest(repo, tree)
    _store_closure_reuse_mirror(
        repo,
        tree,
        closure=closure,
        exit_code=1,
        completed_at=time.time(),
    )
    _stub_commands(monkeypatch)

    fresh = implement._resolve_post_push_verification(
        str(repo), str(repo), commit
    )
    assert fresh["verdict"] == implement.POST_PUSH_VERDICT_RED
    assert fresh["success"] is False

    _store_closure_reuse_mirror(repo, tree, closure=closure, exit_code=1)
    expired = implement._resolve_post_push_verification(
        str(repo), str(repo), commit
    )
    assert expired["verdict"] != implement.POST_PUSH_VERDICT_GREEN
    assert expired["success"] is False


def test_lost_push_race_regate_closure_reuse_verifies_after_ttl(
    tmp_path: Path, monkeypatch
) -> None:
    """Timeline: rebase → re-gate serving closure reuse → verification past TTL.

    The closure-keyed verdict is executed on the pre-rebase tree; the retry
    gate (after a rebase outside the command's closure) serves it and mirrors
    it under the pushed tree's key with the original ``completed_at``. When
    verification runs after the TTL, the mirror is expired but its closure
    proof re-validates against the pushed tree, so it is accepted (green).
    """
    repo = _make_repo(tmp_path)
    tree_a = _head_tree(repo)
    closure_a = _closure_digest(repo, tree_a)
    original_completed_at = (
        time.time() - test_cache.DEFAULT_TTL_SECONDS - 900
    )
    test_cache.store(
        COMMAND,
        closure_a,
        cwd=str(repo),
        stdout="1 passed\n",
        stderr="",
        exit_code=0,
        completed_at=original_completed_at,
        scope="full",
        test_type="full",
        fingerprint_kind=test_cache.FINGERPRINT_KIND_COMMAND_CLOSURE,
        extra_metadata={
            "measured_tree": tree_a,
            "command_closure": closure_a,
        },
    )

    # Rebase-like move: an edit OUTSIDE the command's closure → new tree,
    # identical closure.
    (repo / "README.md").write_text("# fixture rebased\n", encoding="utf-8")
    gs.commit_all(repo, "rebase-like upstream change")
    commit_b = _head_commit(repo)
    tree_b = _head_tree(repo)
    closure_b = _closure_digest(repo, tree_b)
    assert closure_b == closure_a

    # The retry gate serves the closure-reuse verdict (wide TTL here so the
    # pre-aged closure entry is served) and mirrors it under tree B with the
    # original completed_at, exactly as the real gate does.
    def _must_not_execute(*_args, **_kwargs):
        raise AssertionError("re-gate must serve the closure-reuse verdict")

    regate = test_cache.run_cached(
        COMMAND,
        cwd=str(repo),
        fingerprint=tree_b,
        command_closure=closure_b,
        ttl=10**9,
        runner=_must_not_execute,
    )
    assert regate["reused_via_command_closure"] is True
    assert regate["completed_at"] == original_completed_at

    mirror = test_cache.lookup(
        COMMAND,
        tree_b,
        cwd=str(repo),
        fingerprint_kind=test_cache.FINGERPRINT_KIND_TREE,
    )
    assert mirror is None, "premise: the mirror is expired for default readers"
    _stub_commands(monkeypatch)

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), commit_b
    )

    assert verification["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    assert verification["success"] is True
    entry = verification["entries"][0]
    assert entry["verdict_origin"] == "command_closure_reuse"
    assert entry["measured_tree"] == tree_a
    assert entry["command_closure"] == closure_b
    assert entry["completed_at"] == original_completed_at
