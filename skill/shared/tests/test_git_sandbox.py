"""Contract tests for the hermetic git sandbox + snapshot helpers (F2, SA-0MUG30HV8004HV94).

Behaviour under test (``skill/shared/git_sandbox.py``):

- a path inside any git work tree is rejected, a plain ``tmp_path`` is accepted,
  and a factory-created repo resolves ``git rev-parse --show-toplevel`` under
  ``tmp_path`` (F3 AC1/AC2/AC4);
- the factories neutralise a leaked ``GIT_DIR`` — the reproduction mechanism
  behind the 2026-09-24 live-checkout incident (F3 AC1);
- ``snapshot_repo_state`` / ``diff_snapshots`` report an added ref, a deleted
  ref, a moved ref, a changed local-config key, a deleted tracked file and a
  newly added untracked file — and report nothing for an unchanged repo
  (F3 AC5; parent AC3);
- agent-worktree registration/removal churn (including the
  ``branch.<name>.*`` config written by ``git worktree add --track``) moves
  neither the fingerprint nor the diff (SA-0MUINEW6X0034C65);
- ownership-based exclusion (SA-0MV8311B3005DNG8): a ref checked out in a
  registered worktree **other than the guard's own root** is invisible to the
  guard, while the guard root's own branch stays monitored. The
  new-behaviour tests are red-for-the-right-reason via ``xfail(strict=True)``
  (a tracer bullet, same convention as
  ``tests/test_repository_override_isolation.py``) until the implementation
  sibling SA-0MV87GC8O006RHS8 removes the markers.
- working-tree attribution (SA-0MUIJAHXS003M7BG): a status entry that
  disappears was non-clean at snapshot start, so its resolution is concurrent
  churn excluded from the verdict (reported as a note), while a newly dirty
  path in the **guarded root** — modified, deleted or created from a clean
  start — is still a mutation. The rule's blind spots (masked revert/delete of
  another session's uncommitted work, invisible content-only changes) are
  pinned by characterisation tests; the clean→dirty direction is role-scoped by
  the verdict pins below (full strength on the guarded root, tracked-file
  deletions only in the main checkout);
- role-scoped verdict (WL-0MWR1OUF7009FG4I): only the **main checkout** root
  narrows — a newly dirty ` M`, `??` or `M ` path written by a concurrent
  session mid-run is informational, while a tracked-file deletion (` D`/`D `)
  in the main checkout still fails (the 2026-10-26 `packages/shared` wipe
  class). The **guarded root** keeps full clean→dirty sensitivity. The
  implementation lands in WL-0MWR1OXHX001KJC6, which removed the `xfail`
  markers once the rule was in place;
- concurrency ref-namespace exclusion (WL-0MV5MYBKJ0033P8U): moving only
  ``refs/heads/dev``, only ``refs/remotes/origin/dev`` or any
  ``refs/remotes/origin/*`` ref (a sibling ``finish`` fast-forward, a
  concurrent fetch/push on a multi-agent host) is invisible to
  ``diff_snapshots`` and ``fingerprint``, while every other mutation (new /
  removed / moved non-excluded ref, local-config rewrite, working-tree
  change) is still reported;
- wl-managed ``refs/heads/worklog/*`` churn (SA-0MVV2W9610002CLW): movement of
  ``refs/heads/worklog/data`` (every ``wl`` write / ``wl sync``) is excluded
  from the verdict and reported as an informational note naming the excluded
  ref, while an ordinary source-branch move still fails and ``refs/worklog/*``
  tooling refs keep their silent-invisibility behaviour.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

from shared import git_sandbox as gs


def _seeded_repo(tmp_path: Path, name: str = "main") -> Path:
    """A hermetic repo with one commit, ready for ``git worktree add``."""
    repo = gs.init_repo(tmp_path / name, default_branch="dev")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    gs.commit_all(repo, "init")
    return repo


# ---------------------------------------------------------------------------
# AC1/AC2 — sandbox containment
# ---------------------------------------------------------------------------


class TestSandboxContainment:
    def test_path_inside_live_checkout_is_rejected(self):
        """A path inside the live work tree is refused (superset of the old guard)."""
        with pytest.raises(gs.GitSandboxError):
            gs.assert_outside_git_worktree(REPO_ROOT)
        with pytest.raises(gs.GitSandboxError):
            gs.assert_outside_git_worktree(REPO_ROOT / "skill")

    def test_plain_tmp_path_is_accepted(self, tmp_path):
        """A tmp_path outside any repository is a valid sandbox root."""
        gs.assert_outside_git_worktree(tmp_path)  # must not raise

    def test_factory_repo_toplevel_is_under_tmp_path(self, tmp_path):
        """A factory-created repo resolves its toplevel under tmp_path."""
        repo = gs.init_repo(tmp_path / "fixture-repo")
        top = gs.git_toplevel(repo)
        assert top is not None
        assert Path(top).resolve().is_relative_to(tmp_path.resolve())

    def test_factory_repo_has_no_real_origin(self, tmp_path):
        """A migrated fixture repo never points a remote at the real origin."""
        real_origin = gs.run_git(REPO_ROOT, ["remote", "get-url", "origin"]).stdout.strip()
        repo = gs.init_repo(tmp_path / "fixture-repo")
        remotes = gs.run_git(repo, ["remote", "-v"]).stdout
        assert real_origin
        assert real_origin not in remotes

    def test_bare_remote_and_worktree_are_under_tmp_path(self, tmp_path):
        """The remote/worktree factories stay inside the sandbox root."""
        repo = gs.init_repo(tmp_path / "repo")
        (repo / "f.txt").write_text("x", encoding="utf-8")
        gs.commit_all(repo, "init")
        remote = gs.init_bare_remote(tmp_path / "origin.git")
        gs.add_remote(repo, "origin", str(remote))
        wt = gs.add_worktree(repo, tmp_path / "wt", "feature")
        assert gs.git_toplevel(wt) == str(wt.resolve())

    def test_worktree_registered_under_agent_dir_is_excluded(self, tmp_path):
        """Refs checked out in .worklog/worktrees/ are excluded from the diff."""
        repo = gs.init_repo(tmp_path / "repo")
        (repo / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
        (repo / "a.txt").write_text("a", encoding="utf-8")
        gs.commit_all(repo, "init")
        agent_wt = repo / ".worklog" / "worktrees" / "wl-agent"
        gs.add_worktree(repo, agent_wt, "wl-agent")
        before = gs.snapshot_repo_state(repo)
        (agent_wt / "agent.txt").write_text("agent", encoding="utf-8")
        gs.commit_all(agent_wt, "agent work")  # moves the agent worktree branch
        after = gs.snapshot_repo_state(repo)
        assert "refs/heads/wl-agent" in after["excluded_refs"]
        assert not gs.diff_snapshots(before, after)["changed"]

    def test_worktree_less_wl_branch_is_not_excluded(self, tmp_path):
        """A wl-* branch with no registered worktree IS a reportable mutation."""
        repo = gs.init_repo(tmp_path / "repo")
        (repo / "a.txt").write_text("a", encoding="utf-8")
        gs.commit_all(repo, "init")
        before = gs.snapshot_repo_state(repo)
        gs.run_git(repo, ["branch", "wl-incident-test"], check=True)
        after = gs.snapshot_repo_state(repo)
        diff = gs.diff_snapshots(before, after)
        assert diff["changed"]
        assert "refs/heads/wl-incident-test" in diff["refs"]["added"]


# ---------------------------------------------------------------------------
# SA-0MUINEW6X0034C65 — agent-worktree churn is invisible to the guard
# ---------------------------------------------------------------------------


class TestAgentWorktreeChurn:
    """Registering/removing agent worktrees must not look like a mutation.

    Regression for the per-test guard false positive
    (SA-0MUINEW6X0034C65): the fingerprint moved when the *excluded set's
    membership* changed, while the authoritative diff stayed empty, so the
    guard failed a clean test with ``(no differences)``.
    """

    def _repo_with_agent_dir(self, tmp_path: Path) -> Path:
        repo = gs.init_repo(tmp_path / "repo")
        (repo / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
        (repo / "a.txt").write_text("a", encoding="utf-8")
        gs.commit_all(repo, "init")
        return repo

    def test_registering_worktree_moves_neither_fingerprint_nor_diff(
        self, tmp_path
    ):
        """A new excluded ref (agent worktree) is churn, not a mutation."""
        repo = self._repo_with_agent_dir(tmp_path)
        before = gs.snapshot_repo_state(repo)
        gs.add_worktree(repo, repo / ".worklog" / "worktrees" / "wl-new", "wl-new")
        after = gs.snapshot_repo_state(repo)
        assert after["excluded_refs"] > before["excluded_refs"]
        assert gs.fingerprint(after) == gs.fingerprint(before)
        assert not gs.diff_snapshots(before, after)["changed"]

    def test_tracked_worktree_branch_config_churn_is_excluded(self, tmp_path):
        """``git worktree add --track`` config churn is excluded too.

        ``implement.py`` registers worktrees with ``--track``, which writes
        ``branch.<name>.remote`` / ``branch.<name>.merge``. Those keys belong
        to the excluded agent branch and must not be reported.
        """
        repo = self._repo_with_agent_dir(tmp_path)
        before = gs.snapshot_repo_state(repo)
        gs.run_git(
            repo,
            [
                "worktree",
                "add",
                "--track",
                "-b",
                "wl-tracked",
                str(repo / ".worklog" / "worktrees" / "wl-tracked"),
                "dev",
            ],
            check=True,
        )
        after = gs.snapshot_repo_state(repo)
        assert after["excluded_refs"] > before["excluded_refs"]
        assert "branch.wl-tracked.remote" in after["config"]  # git really wrote it
        assert gs.fingerprint(after) == gs.fingerprint(before)
        assert not gs.diff_snapshots(before, after)["changed"]

    def test_removing_worktree_with_retained_branch_reports_nothing(self, tmp_path):
        """Removal shrinks the excluded set but keeps the branch: no diff."""
        repo = self._repo_with_agent_dir(tmp_path)
        agent_wt = repo / ".worklog" / "worktrees" / "wl-agent"
        gs.add_worktree(repo, agent_wt, "wl-agent")
        before = gs.snapshot_repo_state(repo)
        gs.run_git(repo, ["worktree", "remove", str(agent_wt)], check=True)
        after = gs.snapshot_repo_state(repo)
        assert before["excluded_refs"] > after["excluded_refs"]
        assert "refs/heads/wl-agent" in after["refs"]  # branch retained
        assert not gs.diff_snapshots(before, after)["changed"]

    def test_existing_branch_becomes_excluded_reports_nothing(self, tmp_path):
        """A pre-existing branch gaining a worktree is churn, not a mutation.

        This is the exact ``excluded_refs`` grows / empty-diff signature from
        the SA-0MUINEW6X0034C65 report: the branch already existed, so the
        cheap fingerprint moves even though the authoritative diff is empty.
        """
        repo = self._repo_with_agent_dir(tmp_path)
        gs.run_git(repo, ["branch", "wl-existing"], check=True)
        before = gs.snapshot_repo_state(repo)
        assert "refs/heads/wl-existing" not in before["excluded_refs"]
        gs.add_worktree(
            repo,
            repo / ".worklog" / "worktrees" / "wl-existing",
            "wl-existing",
            create_branch=False,
        )
        after = gs.snapshot_repo_state(repo)
        assert "refs/heads/wl-existing" in after["excluded_refs"]
        assert not gs.diff_snapshots(before, after)["changed"]

    def test_non_excluded_branch_config_rewrite_is_still_reported(self, tmp_path):
        """Exclusion is scoped to agent branches: other branch config fires."""
        repo = self._repo_with_agent_dir(tmp_path)
        before = gs.snapshot_repo_state(repo)
        gs.run_git(
            repo, ["config", "--local", "branch.dev.remote", "intruder"], check=True
        )
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert diff["changed"]
        assert "branch.dev.remote" in diff["config"]["added"]


class TestMainCheckoutAnchoring:
    """Snapshots taken *from a linked worktree* must exclude agent worktrees.

    ``implement.py finish`` runs the suite from a linked worktree; anchoring the
    exclusion on the passed root left ``excluded_refs`` empty there and turned
    concurrent sibling churn into a bogus mutation (SA-0MUINEW6X0034C65).
    """

    def _repo_with_two_worktrees(self, tmp_path: Path) -> tuple[Path, Path, Path]:
        repo = gs.init_repo(tmp_path / "repo")
        (repo / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
        (repo / "a.txt").write_text("a", encoding="utf-8")
        gs.commit_all(repo, "init")
        guarded = repo / ".worklog" / "worktrees" / "wl-a"
        sibling = repo / ".worklog" / "worktrees" / "wl-b"
        gs.add_worktree(repo, guarded, "wl-a")
        gs.add_worktree(repo, sibling, "wl-b")
        return repo, guarded, sibling

    def test_main_checkout_root_resolves_from_linked_worktree(self, tmp_path):
        repo, guarded, _sibling = self._repo_with_two_worktrees(tmp_path)
        assert gs.main_checkout_root(guarded) == repo.resolve()
        assert gs.main_checkout_root(repo) == repo.resolve()

    def test_snapshot_from_linked_worktree_excludes_sibling_branches(self, tmp_path):
        """A snapshot armed *from a linked worktree* (the guard root) excludes
        sibling worktree branches but keeps its own root branch monitored.

        Ownership-based exclusion (SA-0MV8311B3005DNG8 AC1) replaced the
        ``.worklog/worktrees/`` directory anchor: ``wl-a`` is the guard root
        here, so it stays monitored, while sibling ``wl-b`` is another
        registered worktree and is excluded — the same SA-0MUILGH5E007X627
        sibling-churn invisibility, expressed via ownership.
        """
        _repo, guarded, sibling = self._repo_with_two_worktrees(tmp_path)
        (sibling / "sibling.txt").write_text("sibling", encoding="utf-8")
        gs.commit_all(sibling, "sibling work")
        snapshot = gs.snapshot_repo_state(guarded)
        assert snapshot["root"] == str(guarded.resolve())
        assert "refs/heads/wl-a" not in snapshot["excluded_refs"]
        assert "refs/heads/wl-b" in snapshot["excluded_refs"]

    def test_linked_worktree_sibling_commit_reports_nothing(self, tmp_path):
        _repo, guarded, sibling = self._repo_with_two_worktrees(tmp_path)
        before = gs.snapshot_repo_state(guarded)
        (sibling / "sibling.txt").write_text("sibling", encoding="utf-8")
        gs.commit_all(sibling, "sibling work")
        after = gs.snapshot_repo_state(guarded)
        assert gs.fingerprint(after) == gs.fingerprint(before)
        assert not gs.diff_snapshots(before, after)["changed"]


# ---------------------------------------------------------------------------
# SA-0MV8311B3005DNG8 — ownership-based exclusion (guard root vs other worktrees)
#
# Ownership-based exclusion: a ref checked out in a registered worktree **other
# than the guard's own root** is concurrent-infrastructure churn, invisible to
# ``fingerprint()`` / ``diff_snapshots()``. The guard root's own branch stays
# monitored, and a register→remove cycle wholly inside the window is invisible
# via the retained ``branch.<name>.remote=.`` worktree-track config.
# ---------------------------------------------------------------------------


def _repo_with_linked_guard_worktree(
    tmp_path: Path, *, guard_branch: str = "wl-guard"
) -> tuple[Path, Path]:
    """A main checkout on ``dev`` plus a linked guard worktree.

    Mirrors the shape ``implement.py`` creates: the main checkout owns
    ``dev``, and the linked worktree (the guard root) lives under the main
    checkout's ``.worklog/worktrees/``. Returns ``(main_checkout, guard_root)``.
    """
    repo = gs.init_repo(tmp_path / "main", default_branch="dev")
    (repo / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    gs.commit_all(repo, "init")
    guarded = repo / ".worklog" / "worktrees" / "wl-guard"
    gs.add_worktree(repo, guarded, guard_branch)
    return repo, guarded


class TestOwnershipBasedExclusion:
    """A ref owned by *another* registered worktree is churn, not a mutation.

    The guard root's own branch stays monitored; every ref checked out in a
    different registered worktree (the main checkout's integration branch,
    a sibling anywhere, a transient ``.worklog/tmp-worktree-*``) is excluded
    regardless of directory name. Red for the right reason pre-fix.
    """

    def test_linked_worktree_root_excludes_other_checkouts_not_its_own(
        self, tmp_path
    ):
        """AC1/AC2: armed at a linked worktree, the main checkout's ``dev`` is
        excluded, while the guard root's own branch stays monitored."""
        _repo, guarded = _repo_with_linked_guard_worktree(tmp_path)
        snapshot = gs.snapshot_repo_state(guarded)
        assert "refs/heads/dev" in snapshot["excluded_refs"]
        assert "refs/heads/wl-guard" not in snapshot["excluded_refs"]

    def test_sibling_worktree_branch_excluded_outside_agent_dir(self, tmp_path):
        """AC3: exclusion is ownership-based, not bound to a directory name.

        A sibling worktree registered *outside* ``.worklog/worktrees/`` must
        still be excluded, and its commit must not trip the diff."""
        repo, guarded = _repo_with_linked_guard_worktree(tmp_path)
        sibling = tmp_path / "not-under-worklog" / "sibling"
        gs.add_worktree(repo, sibling, "sibling-branch")
        before = gs.snapshot_repo_state(guarded)
        assert "refs/heads/sibling-branch" in before["excluded_refs"]
        (sibling / "sibling.txt").write_text("sibling\n", encoding="utf-8")
        gs.commit_all(sibling, "sibling work")
        after = gs.snapshot_repo_state(guarded)
        assert not gs.diff_snapshots(before, after)["changed"]

    def test_tmp_worktree_under_worklog_is_excluded(self, tmp_path):
        """AC4: ``.worklog/tmp-worktree-*`` is churn even though it is not
        under the ``.worklog/worktrees/`` anchor."""
        repo, guarded = _repo_with_linked_guard_worktree(tmp_path)
        tmp_wt = repo / ".worklog" / "tmp-worktree-abc123"
        gs.add_worktree(repo, tmp_wt, "tmp-branch")
        before = gs.snapshot_repo_state(guarded)
        assert "refs/heads/tmp-branch" in before["excluded_refs"]
        (tmp_wt / "tmp.txt").write_text("tmp\n", encoding="utf-8")
        gs.commit_all(tmp_wt, "tmp work")
        after = gs.snapshot_repo_state(guarded)
        assert not gs.diff_snapshots(before, after)["changed"]

    def test_register_remove_cycle_wholly_inside_window_is_invisible(
        self, tmp_path
    ):
        """A register→remove cycle that starts and ends inside the window.

        A ``--track`` branch is created and removed entirely between *before*
        and *after*; the branch and its tracking config persist. Neither the
        diff nor the fingerprint may move."""
        repo, guarded = _repo_with_linked_guard_worktree(tmp_path)
        cycle_wt = repo / ".worklog" / "tmp-worktree-in-window"
        before = gs.snapshot_repo_state(guarded)
        gs.run_git(
            repo,
            [
                "worktree",
                "add",
                "--track",
                "-b",
                "window-branch",
                str(cycle_wt),
                "dev",
            ],
            check=True,
        )
        gs.run_git(repo, ["worktree", "remove", "--force", str(cycle_wt)], check=True)
        after = gs.snapshot_repo_state(guarded)
        assert "refs/heads/window-branch" in after["refs"]  # branch retained
        assert not gs.diff_snapshots(before, after)["changed"]
        assert gs.fingerprint(after) == gs.fingerprint(before)


class TestOwnershipExclusionBoundaries:
    """Limits of the ownership rule that must never false-fail.

    These pin (a) the guard's own checkout and (b) a worktree registered and
    removed within the window. They are green against the unmodified module
    and must stay green after the ownership fix — an unexpected pass under a
    strict ``xfail`` would itself be a failure, so they are unmarked.
    """

    def test_main_checkout_root_keeps_its_own_branch_monitored(self, tmp_path):
        """AC2: armed at the main checkout, its own ``dev`` is not excluded."""
        repo, _guarded = _repo_with_linked_guard_worktree(tmp_path)
        snapshot = gs.snapshot_repo_state(repo)
        assert "refs/heads/dev" not in snapshot["excluded_refs"]

    def test_worktree_registered_then_removed_with_branch_retained(
        self, tmp_path
    ):
        """AC5: a ``--track`` worktree registered at *before* and removed by
        *after* (branch retained) moves neither the diff nor the fingerprint.

        The branch's ``branch.<name>.remote``/``.merge`` config survives the
        removal, so the ownership signal must as well."""
        repo, guarded = _repo_with_linked_guard_worktree(tmp_path)
        cycle_wt = repo / ".worklog" / "tmp-worktree-cycle"
        gs.run_git(
            repo,
            [
                "worktree",
                "add",
                "--track",
                "-b",
                "cycle-branch",
                str(cycle_wt),
                "dev",
            ],
            check=True,
        )
        before = gs.snapshot_repo_state(guarded)
        gs.run_git(repo, ["worktree", "remove", "--force", str(cycle_wt)], check=True)
        after = gs.snapshot_repo_state(guarded)
        assert "refs/heads/cycle-branch" in after["refs"]  # branch retained
        assert not gs.diff_snapshots(before, after)["changed"]
        assert gs.fingerprint(after) == gs.fingerprint(before)


def test_guard_reports_the_own_branch_ref_move_as_mutation_evidence(tmp_path):
    """The guard root's own-branch move is mutagenic evidence, not silent churn.

    The concurrent-finish classifier (SA-0MX4SK81O004QV5Y) needs two facts
    from the guard: the guard root's **own** branch stays monitored (so a
    parallel finish's commit is a mutation at all), and the rendered diff names
    the ref with both commits, so each side can be resolved to a tree
    (``git rev-parse <sha>^{tree}``). Both are pinned here against the real
    snapshot/diff helpers.
    """
    repo, guarded = _repo_with_linked_guard_worktree(tmp_path)
    (guarded / 'work.txt').write_text('parallel finish change\n', encoding='utf-8')
    before = gs.snapshot_guarded_roots(guarded)
    old_commit = gs.run_git(guarded, ['rev-parse', 'HEAD'], check=True).stdout.strip()

    gs.commit_all(guarded, 'parallel finish')
    new_commit = gs.run_git(guarded, ['rev-parse', 'HEAD'], check=True).stdout.strip()
    after = gs.snapshot_guarded_roots(guarded)

    diff = gs.diff_guarded_roots(before, after)
    assert diff['changed'] is True, diff
    guarded_entry = next(
        entry for entry in diff['roots'] if entry['role'] == gs.GUARDED_ROOT_ROLE
    )
    moved = guarded_entry['diff']['refs']['moved']
    assert moved['refs/heads/wl-guard'] == (old_commit, new_commit), moved

    rendered = gs.describe_guarded_diff(diff)
    assert 'moved ref' in rendered, rendered
    assert 'refs/heads/wl-guard' in rendered, rendered
    assert old_commit in rendered and new_commit in rendered, rendered

    # Both named commits resolve to trees — the classifier's richest evidence.
    old_tree = gs.run_git(
        repo, ['rev-parse', f'{old_commit}^{{tree}}'], check=True
    ).stdout.strip()
    new_tree = gs.run_git(
        repo, ['rev-parse', f'{new_commit}^{{tree}}'], check=True
    ).stdout.strip()
    assert old_tree and new_tree and old_tree != new_tree


# ---------------------------------------------------------------------------
# AC1 — leaked environment is neutralised
# ---------------------------------------------------------------------------


class TestScrubRepositoryOverrides:
    """F2 (SA-0MUIULHQC005MUM0): the shared repository-override scrub helper."""

    def test_removes_every_override_when_all_present(self):
        env = {name: "poison" for name in gs.REPOSITORY_OVERRIDE_ENV_VARS}
        env["PATH"] = "/usr/bin"
        cleaned = gs.scrub_repository_overrides(env)
        for name in gs.REPOSITORY_OVERRIDE_ENV_VARS:
            assert name not in cleaned
        assert cleaned["PATH"] == "/usr/bin"

    def test_removes_only_present_overrides_and_preserves_unrelated(self):
        env = {"GIT_DIR": "/tmp/x", "HOME": "/home/u", "PATH": "/bin"}
        cleaned = gs.scrub_repository_overrides(env)
        assert cleaned == {"HOME": "/home/u", "PATH": "/bin"}

    def test_empty_environments_are_safe(self):
        assert gs.scrub_repository_overrides({}) == {}

    def test_empty_string_value_is_still_removed(self):
        cleaned = gs.scrub_repository_overrides({"GIT_DIR": "", "A": "b"})
        assert cleaned == {"A": "b"}

    def test_input_mapping_is_never_mutated(self):
        env = {"GIT_DIR": "/tmp/x", "PATH": "/bin"}
        gs.scrub_repository_overrides(env)
        assert env == {"GIT_DIR": "/tmp/x", "PATH": "/bin"}

    def test_os_environ_is_never_mutated(self, monkeypatch):
        monkeypatch.setenv("GIT_DIR", "/tmp/leaked")
        gs.scrub_repository_overrides()
        assert os.environ["GIT_DIR"] == "/tmp/leaked"

    def test_sanitized_git_env_uses_the_scrub(self, monkeypatch):
        monkeypatch.setenv("GIT_DIR", "/tmp/leaked")
        assert "GIT_DIR" not in gs.sanitized_git_env()


class TestGitEnvForRepo:
    """SA-0MVTET8KQ0031R6Z: an ambient index only reaches its own repository.

    The finish gate exports a temporary would-be-commit index for the suite it
    runs. The repository under test must be inspected through it, while a
    fixture repository must never read — or refresh, which writes — another
    repository's index.
    """

    def test_keeps_an_index_that_belongs_to_the_repo(self, tmp_path, monkeypatch):
        repo = _seeded_repo(tmp_path)
        index = _staged_index(repo, "own.index")
        monkeypatch.setenv("GIT_INDEX_FILE", str(index))

        env = gs.git_env_for_repo(repo)

        assert env["GIT_INDEX_FILE"] == str(index)

    def test_drops_an_index_owned_by_another_repo(self, tmp_path, monkeypatch):
        gate_repo = _seeded_repo(tmp_path, "gate")
        fixture_repo = _seeded_repo(tmp_path, "fixture")
        gate_index = _staged_index(gate_repo, "gate.index")
        monkeypatch.setenv("GIT_INDEX_FILE", str(gate_index))

        env = gs.git_env_for_repo(fixture_repo)

        assert "GIT_INDEX_FILE" not in env, (
            "a fixture repository inherited the gate's index"
        )

    def test_no_index_in_the_environment_is_a_no_op(self, tmp_path, monkeypatch):
        repo = _seeded_repo(tmp_path)
        monkeypatch.delenv("GIT_INDEX_FILE", raising=False)

        assert "GIT_INDEX_FILE" not in gs.git_env_for_repo(repo)

    def test_repository_overrides_are_still_scrubbed(self, tmp_path, monkeypatch):
        repo = _seeded_repo(tmp_path)
        monkeypatch.setenv("GIT_DIR", "/tmp/leaked")

        assert "GIT_DIR" not in gs.git_env_for_repo(repo)

    def test_non_repository_drops_the_index(self, tmp_path, monkeypatch):
        plain = tmp_path / "plain"
        plain.mkdir()
        monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "some.index"))

        assert "GIT_INDEX_FILE" not in gs.git_env_for_repo(plain)


def _staged_index(repo: Path, name: str) -> Path:
    """Stage *repo*'s tree into ``<repo git dir>/<name>`` and return the path.

    The gate's temporary index lives inside the repository's git directory
    (``<git-dir>/implement-gate-*.index``), which is what makes it that
    repository's index rather than a foreign one.
    """
    index = repo / ".git" / name
    gs.run_git(
        repo,
        ["add", "-A"],
        env={"GIT_INDEX_FILE": str(index)},
        check=True,
    )
    return index


class TestRepositoryOverrideVarsPresent:
    """F2: the detection helper used by diagnostics and the release gate."""

    def test_reports_present_names_in_canonical_order(self):
        env = {"GIT_DIR": "x", "GIT_CONFIG": "y", "PATH": "z"}
        assert gs.repository_override_vars_present(env) == ("GIT_DIR", "GIT_CONFIG")

    def test_empty_when_none_present(self):
        assert gs.repository_override_vars_present({"PATH": "z"}) == ()

    def test_worktree_managed_git_dir_is_not_reported(self, tmp_path):
        """A worktree ``GIT_DIR`` (set by git for pre-push hooks) is allowed.

        SA-0MUMR3QPM002VK7M: the release gate must run from a linked worktree
        without the documented opt-out override.
        """
        repo = _seeded_repo(tmp_path)
        gs.add_worktree(repo, tmp_path / "wt", "feature")
        worktree_git_dir = repo / ".git" / "worktrees" / "wt"
        assert worktree_git_dir.is_dir()

        env = {"GIT_DIR": str(worktree_git_dir), "PATH": "/bin"}
        assert gs.repository_override_vars_present(env, top=repo) == ()

    def test_non_worktree_git_dir_is_still_reported(self, tmp_path):
        """A genuine leaked ``GIT_DIR`` is still refused (AC2)."""
        repo = _seeded_repo(tmp_path)

        env = {"GIT_DIR": str(repo / ".git"), "PATH": "/bin"}
        assert gs.repository_override_vars_present(env, top=repo) == ("GIT_DIR",)


class TestIsWorktreeGitDir:
    """SA-0MUMR3QPM002VK7M: recognise git's worktree-managed ``GIT_DIR``."""

    def test_true_for_a_registered_worktree_git_dir(self, tmp_path):
        repo = _seeded_repo(tmp_path)
        gs.add_worktree(repo, tmp_path / "wt", "feature")
        worktree_git_dir = repo / ".git" / "worktrees" / "wt"

        assert gs.is_worktree_git_dir(worktree_git_dir, top=repo) is True

    def test_false_for_the_main_checkout_git_dir(self, tmp_path):
        repo = gs.init_repo(tmp_path / "main", default_branch="dev")
        assert gs.is_worktree_git_dir(repo / ".git", top=repo) is False

    def test_false_for_a_leaked_absolute_path(self, tmp_path):
        repo = gs.init_repo(tmp_path / "main", default_branch="dev")
        assert gs.is_worktree_git_dir("/tmp/leaked", top=repo) is False

    def test_false_when_no_anchor_resolves(self, monkeypatch, tmp_path):
        monkeypatch.setattr(gs, "main_checkout_root", lambda _path: None)
        assert gs.is_worktree_git_dir("/tmp/leaked") is False

    def test_resolves_anchor_from_cwd_when_top_omitted(
        self, tmp_path, monkeypatch
    ):
        """The production path resolves the main checkout from cwd itself."""
        repo = _seeded_repo(tmp_path)
        gs.add_worktree(repo, tmp_path / "wt", "feature")
        worktree_git_dir = repo / ".git" / "worktrees" / "wt"
        monkeypatch.chdir(tmp_path / "wt")

        assert gs.is_worktree_git_dir(worktree_git_dir) is True


class TestImportSurface:
    """F2 AC3: the helper is importable from every production caller."""

    def test_importable_from_test_runner_and_production_modules(self):
        from test_runner import scrub_repository_overrides

        assert scrub_repository_overrides is gs.scrub_repository_overrides
        # Import the production callers to prove no import cycle.
        import test_cache  # noqa: F401
        from audit.scripts import audit_runner  # noqa: F401
        # ``run_tests`` lives under skill/test/scripts; the skill root must
        # precede the stdlib ``test`` package for the import to resolve.
        skill_root = str(REPO_ROOT / "skill")
        while skill_root in sys.path:
            sys.path.remove(skill_root)
        sys.path.insert(0, skill_root)
        import test.scripts.run_tests  # noqa: F401


class TestEnvironmentIsolation:
    def test_leaked_git_dir_cannot_redirect_a_factory(self, tmp_path, monkeypatch):
        """A leaked GIT_DIR must not make the factory mutate the named repo.

        This is the deterministic guard on the incident mechanism: without
        neutralisation, ``git init`` / ``git add`` / ``git commit`` in the
        fixture would operate on the leaked target.
        """
        victim = gs.init_repo(tmp_path / "victim")
        (victim / "real.txt").write_text("real", encoding="utf-8")
        gs.commit_all(victim, "victim base")
        before = gs.snapshot_repo_state(victim)

        monkeypatch.setenv("GIT_DIR", str(victim / ".git"))
        try:
            sandbox = gs.init_repo(tmp_path / "sandbox")
            (sandbox / "fixture.txt").write_text("fixture", encoding="utf-8")
            gs.commit_all(sandbox, "fixture commit")
        finally:
            monkeypatch.delenv("GIT_DIR", raising=False)

        after = gs.snapshot_repo_state(victim)
        assert not gs.diff_snapshots(before, after)["changed"], (
            "a leaked GIT_DIR reached the victim repository"
        )
        assert gs.git_toplevel(sandbox) == str(sandbox)


# ---------------------------------------------------------------------------
# AC2 — snapshot / diff contract
# ---------------------------------------------------------------------------


class TestSnapshotContract:
    def _repo(self, tmp_path: Path) -> Path:
        repo = gs.init_repo(tmp_path / "repo")
        (repo / "tracked.txt").write_text("tracked", encoding="utf-8")
        gs.commit_all(repo, "init")
        return repo

    def test_unchanged_repo_reports_nothing(self, tmp_path):
        repo = self._repo(tmp_path)
        before = gs.snapshot_repo_state(repo)
        after = gs.snapshot_repo_state(repo)
        assert not gs.diff_snapshots(before, after)["changed"]

    def test_added_ref_is_reported(self, tmp_path):
        repo = self._repo(tmp_path)
        before = gs.snapshot_repo_state(repo)
        gs.run_git(repo, ["branch", "feature-x"], check=True)
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert "refs/heads/feature-x" in diff["refs"]["added"]

    def test_deleted_ref_is_reported(self, tmp_path):
        repo = self._repo(tmp_path)
        gs.run_git(repo, ["branch", "doomed"], check=True)
        before = gs.snapshot_repo_state(repo)
        gs.run_git(repo, ["branch", "-D", "doomed"], check=True)
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert "refs/heads/doomed" in diff["refs"]["removed"]

    def test_moved_ref_is_reported(self, tmp_path):
        """A moved **non-excluded** ref is still reported.

        Uses ``feature-x`` rather than ``dev``: ``refs/heads/dev`` is a
        concurrency-excluded namespace (WL-0MV5MYBKJ0033P8U) whose movement is
        invisible by design — see ``TestConcurrencyExcludedRefs``.
        """
        repo = self._repo(tmp_path)
        gs.run_git(repo, ["branch", "feature-x"], check=True)
        before = gs.snapshot_repo_state(repo)
        _advance_ref(repo, "refs/heads/feature-x")
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert "refs/heads/feature-x" in diff["refs"]["moved"]

    def test_changed_config_key_is_reported(self, tmp_path):
        repo = self._repo(tmp_path)
        before = gs.snapshot_repo_state(repo)
        gs.run_git(repo, ["config", "--local", "user.name", "intruder"], check=True)
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert "user.name" in diff["config"]["changed"]

    def test_deleted_tracked_file_is_reported(self, tmp_path):
        repo = self._repo(tmp_path)
        before = gs.snapshot_repo_state(repo)
        (repo / "tracked.txt").unlink()
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert diff["changed"]
        assert "tracked.txt" in gs.describe_diff(diff)

    def test_added_untracked_file_is_reported(self, tmp_path):
        repo = self._repo(tmp_path)
        before = gs.snapshot_repo_state(repo)
        (repo / "untracked.txt").write_text("new", encoding="utf-8")
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert "untracked.txt" in diff["status"]["added"]

    def test_worklog_data_refs_are_ignored(self, tmp_path):
        """Worklog tooling refs (refs/worklog/*) are excluded from the surface."""
        repo = self._repo(tmp_path)
        gs.run_git(
            repo,
            ["update-ref", "refs/worklog/remotes/origin/worklog/data", "HEAD"],
            check=True,
        )
        before = gs.snapshot_repo_state(repo)
        assert "refs/worklog/remotes/origin/worklog/data" not in before["refs"]
        gs.run_git(
            repo,
            ["update-ref", "-d", "refs/worklog/remotes/origin/worklog/data"],
            check=True,
        )
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert not diff["changed"]

    def test_non_git_root_is_a_noop(self, tmp_path):
        plain = tmp_path / "not-a-repo"
        plain.mkdir()
        before = gs.snapshot_repo_state(plain)
        assert before["git"] is False
        (plain / "file.txt").write_text("x", encoding="utf-8")
        after = gs.snapshot_repo_state(plain)
        assert not gs.diff_snapshots(before, after)["changed"]

    def test_describe_diff_names_the_changes(self, tmp_path):
        repo = self._repo(tmp_path)
        before = gs.snapshot_repo_state(repo)
        gs.run_git(repo, ["branch", "feature-x"], check=True)
        text = gs.describe_diff(gs.diff_snapshots(before, gs.snapshot_repo_state(repo)))
        assert "refs/heads/feature-x" in text


# ---------------------------------------------------------------------------
# WL-0MV5MYBKJ0033P8U — concurrent dev / remote-tracking ref movement is
# invisible; every other mutation is still reported
# ---------------------------------------------------------------------------


def _advance_ref(repo: Path, ref: str) -> None:
    """Move *ref* to a fresh tree-identical commit without touching the worktree.

    A ``commit-tree`` child with the same tree means ONLY the ref moves — the
    working tree and index stay clean, so a snapshot diff attributes the change
    entirely to the ref (deterministic adversary/movement fixture).
    """
    parent = gs.run_git(repo, ["rev-parse", "HEAD"]).stdout.strip()
    tree = gs.run_git(repo, ["rev-parse", "HEAD^{tree}"]).stdout.strip()
    fresh = gs.run_git(
        repo, ["commit-tree", tree, "-p", parent, "-m", "advance"], check=True
    ).stdout.strip()
    gs.run_git(repo, ["update-ref", ref, fresh], check=True)


def _repo_with_origin(tmp_path: Path, name: str = "repo") -> Path:
    """A dev-checkout repo with an origin remote and remote-tracking refs."""
    repo = gs.init_repo(tmp_path / name, default_branch="dev")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    gs.commit_all(repo, "init")
    origin = gs.init_bare_remote(tmp_path / "origin.git")
    gs.add_remote(repo, "origin", str(origin))
    gs.run_git(repo, ["push", "-u", "origin", "dev"], check=True)
    gs.run_git(repo, ["update-ref", "refs/remotes/origin/feature-x", "HEAD"], check=True)
    return repo


class TestConcurrencyExcludedRefs:
    """Concurrent dev / origin ref movement is invisible; other mutation still fires.

    AC1/AC2 (parent WL-0MV5MYBKJ0033P8U): moving only ``refs/heads/dev``, only
    ``refs/remotes/origin/dev`` or only an arbitrary ``refs/remotes/origin/*``
    yields ``changed == false`` from both ``diff_snapshots`` and ``fingerprint``.
    AC3: new/removed/moved non-excluded refs, a local-config rewrite and a
    working-tree change each still report ``changed == true``.
    """

    def test_dev_ref_move_is_invisible(self, tmp_path):
        """AC1: only refs/heads/dev moved → no diff, equal fingerprint."""
        repo = gs.init_repo(tmp_path / "main", default_branch="dev")
        (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        gs.commit_all(repo, "init")
        before = gs.snapshot_repo_state(repo)
        _advance_ref(repo, "refs/heads/dev")
        after = gs.snapshot_repo_state(repo)
        assert after["refs"]["refs/heads/dev"] != before["refs"]["refs/heads/dev"]
        assert not gs.diff_snapshots(before, after)["changed"]
        assert gs.fingerprint(after) == gs.fingerprint(before)

    def test_origin_dev_ref_move_is_invisible(self, tmp_path):
        """AC2: only refs/remotes/origin/dev moved → no diff, equal fingerprint."""
        repo = _repo_with_origin(tmp_path)
        before = gs.snapshot_repo_state(repo)
        _advance_ref(repo, "refs/remotes/origin/dev")
        after = gs.snapshot_repo_state(repo)
        assert after["refs"]["refs/remotes/origin/dev"] != before["refs"]["refs/remotes/origin/dev"]
        assert not gs.diff_snapshots(before, after)["changed"]
        assert gs.fingerprint(after) == gs.fingerprint(before)

    def test_arbitrary_origin_ref_move_is_invisible(self, tmp_path):
        """AC2: only an arbitrary refs/remotes/origin/* ref moved → no diff."""
        repo = _repo_with_origin(tmp_path, "repo2")
        before = gs.snapshot_repo_state(repo)
        _advance_ref(repo, "refs/remotes/origin/feature-x")
        after = gs.snapshot_repo_state(repo)
        assert after["refs"]["refs/remotes/origin/feature-x"] != before["refs"]["refs/remotes/origin/feature-x"]
        assert not gs.diff_snapshots(before, after)["changed"]
        assert gs.fingerprint(after) == gs.fingerprint(before)

    def test_new_non_excluded_branch_still_reported(self, tmp_path):
        """AC3: a new non-excluded branch (fixture branch) still fails the diff."""
        repo = _repo_with_origin(tmp_path, "repo3")
        before = gs.snapshot_repo_state(repo)
        gs.run_git(repo, ["branch", "feature-x"], check=True)
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert diff["changed"]
        assert "refs/heads/feature-x" in diff["refs"]["added"]

    def test_removed_non_excluded_ref_still_reported(self, tmp_path):
        """AC3: removing a non-excluded ref still fails the diff."""
        repo = _repo_with_origin(tmp_path, "repo4")
        gs.run_git(repo, ["branch", "doomed"], check=True)
        before = gs.snapshot_repo_state(repo)
        gs.run_git(repo, ["branch", "-D", "doomed"], check=True)
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert diff["changed"]
        assert "refs/heads/doomed" in diff["refs"]["removed"]

    def test_local_config_rewrite_still_reported(self, tmp_path):
        """AC3: a non-excluded local-config rewrite still fails the diff."""
        repo = _repo_with_origin(tmp_path, "repo5")
        before = gs.snapshot_repo_state(repo)
        gs.run_git(repo, ["config", "--local", "user.name", "intruder"], check=True)
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert diff["changed"]
        assert "user.name" in diff["config"]["changed"]

    def test_working_tree_change_still_reported(self, tmp_path):
        """AC3: a working-tree change still fails the diff."""
        repo = _repo_with_origin(tmp_path, "repo6")
        before = gs.snapshot_repo_state(repo)
        (repo / "intruder.txt").write_text("x", encoding="utf-8")
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert diff["changed"]
        assert "intruder.txt" in diff["status"]["added"]


# ---------------------------------------------------------------------------
# SA-0MVV2W9610002CLW — wl-managed ``refs/heads/worklog/*`` churn is excluded
# from the verdict and *reported as a note* (never silently filtered)
# ---------------------------------------------------------------------------
# Every ``wl`` write and every ``wl sync`` moves ``refs/heads/worklog/data``,
# the worklog store's data branch. It lives under ``refs/heads/``, so the
# ``refs/worklog/*`` parser filter never sees it; on a multi-agent host a
# sibling session's worklog write therefore tripped the guard. The exclusion is
# a ref-namespace prefix (never a ``wl-*`` name heuristic, per the ownership
# work's AC4) and the movement is surfaced as an informational note so the
# exclusion is auditable.


def _repo_with_worklog_branch(tmp_path: Path, name: str = "repo") -> Path:
    """A ``dev`` checkout plus wl's own ``refs/heads/worklog/data`` ref."""
    repo = gs.init_repo(tmp_path / name, default_branch="dev")
    (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
    gs.commit_all(repo, "init")
    gs.run_git(repo, ["update-ref", "refs/heads/worklog/data", "HEAD"], check=True)
    return repo


class TestWorklogHeadsRefChurn:
    """AC1/AC2/AC3: ``refs/heads/worklog/*`` movement is excluded but noted.

    AC1: only the worklog data ref moves → green run plus a note naming the
    excluded ref. AC2: an ordinary source branch move is still a mutation.
    AC3: ``refs/worklog/*`` tooling refs behave exactly as before (silently
    invisible, no note).
    """

    def test_worklog_data_ref_move_is_invisible_and_noted(self, tmp_path):
        """AC1: only refs/heads/worklog/data moved → green *and* noted."""
        repo = _repo_with_worklog_branch(tmp_path)
        before = gs.snapshot_repo_state(repo)
        _advance_ref(repo, "refs/heads/worklog/data")
        after = gs.snapshot_repo_state(repo)
        assert (
            after["refs"]["refs/heads/worklog/data"]
            != before["refs"]["refs/heads/worklog/data"]
        )

        diff = gs.diff_snapshots(before, after)
        assert diff["changed"] is False
        assert gs.fingerprint(after) == gs.fingerprint(before)
        # The failure renderer must not claim a difference either.
        assert gs.describe_diff(diff) == "  (no differences)"

        notes = gs.excluded_churn_notes(diff)
        assert len(notes) == 1, notes
        assert gs.EXCLUDED_REF_CHURN_NOTE_PREFIX in notes[0]
        assert "refs/heads/worklog/data" in notes[0]

    def test_worklog_data_guarded_run_is_green_and_note_names_checkout(self, tmp_path):
        """AC1: same via ``diff_guarded_roots``; the note names the checkout."""
        repo = _repo_with_worklog_branch(tmp_path, "guarded")
        before = gs.snapshot_guarded_roots(repo)
        _advance_ref(repo, "refs/heads/worklog/data")
        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(repo))

        assert diff["changed"] is False, gs.describe_guarded_diff(diff)
        assert gs.describe_guarded_diff(diff) == "  (no differences)"
        notes = gs.excluded_churn_notes(diff)
        assert len(notes) == 1, notes
        assert "refs/heads/worklog/data" in notes[0]
        assert str(repo.resolve()) in notes[0]

    def test_worklog_ref_creation_and_deletion_are_excluded_and_noted(self, tmp_path):
        """AC1: creating/removing a refs/heads/worklog/* ref is churn too."""
        repo = _repo_with_worklog_branch(tmp_path, "create-remove")
        before = gs.snapshot_repo_state(repo)

        gs.run_git(repo, ["update-ref", "refs/heads/worklog/next", "HEAD"], check=True)
        created = gs.snapshot_repo_state(repo)
        gs.run_git(repo, ["update-ref", "-d", "refs/heads/worklog/next"], check=True)
        gs.run_git(repo, ["update-ref", "-d", "refs/heads/worklog/data"], check=True)

        create_diff = gs.diff_snapshots(before, created)
        assert create_diff["changed"] is False
        create_notes = gs.excluded_churn_notes(create_diff)
        assert any("refs/heads/worklog/next" in n for n in create_notes), create_notes

        delete_diff = gs.diff_snapshots(created, gs.snapshot_repo_state(repo))
        assert delete_diff["changed"] is False
        delete_notes = gs.excluded_churn_notes(delete_diff)
        assert any("refs/heads/worklog/next" in n for n in delete_notes), delete_notes
        assert any("refs/heads/worklog/data" in n for n in delete_notes), delete_notes

    def test_ordinary_source_branch_move_still_fails(self, tmp_path):
        """AC2: a non-worklog branch move is still a mutation (and not noted)."""
        repo = _repo_with_worklog_branch(tmp_path, "source-branch")
        gs.run_git(repo, ["branch", "feature-x"], check=True)
        before = gs.snapshot_repo_state(repo)
        _advance_ref(repo, "refs/heads/feature-x")
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))

        assert diff["changed"] is True
        assert "refs/heads/feature-x" in diff["refs"]["moved"]
        assert gs.excluded_churn_notes(diff) == []

    def test_refs_worklog_namespace_behaviour_is_unchanged(self, tmp_path):
        """AC3: ``refs/worklog/*`` refs stay silently invisible (no note)."""
        repo = _repo_with_worklog_branch(tmp_path, "tooling")
        gs.run_git(
            repo,
            ["update-ref", "refs/worklog/remotes/origin/worklog/data", "HEAD"],
            check=True,
        )
        before = gs.snapshot_repo_state(repo)
        assert "refs/worklog/remotes/origin/worklog/data" not in before["refs"]

        _advance_ref(repo, "refs/worklog/remotes/origin/worklog/data")
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))

        assert diff["changed"] is False
        assert gs.excluded_churn_notes(diff) == []


# ---------------------------------------------------------------------------
# SA-0MUIJAHXS003M7BG — working-tree churn attributed to concurrent sessions
# ---------------------------------------------------------------------------
# On a multi-agent host a guarded full-suite run shares the main checkout with
# sibling sessions. A sibling that commits work it had *already dirtied* makes
# those paths leave the status surface mid-run; before this rule the guard
# reported them as ``deleted path [ M]`` and failed a run that mutated nothing
# (2026-10-19: 4427 passed, only two pre-dirty docs paths reported "deleted"
# after a concurrent commit). The rule is start-of-run provenance from git
# plumbing only: a status entry that disappeared was resolved during the run
# (churn), everything newly dirty is a mutation.
# ---------------------------------------------------------------------------


class TestWorkingTreeAttribution:
    """AC1/AC3: a concurrently resolved pre-existing dirty path is not a mutation.

    The regression scenario is reproduced with a **second actor** — a separate
    ``git`` process writing to the same hermetic checkout, exactly as a sibling
    session does — and the excluded churn is asserted to be reported as a note
    (never silently dropped).
    """

    @staticmethod
    def _dirty_repo(tmp_path: Path, name: str = "main") -> Path:
        """A ``dev`` checkout with one tracked file, dirtied after the commit."""
        repo = gs.init_repo(tmp_path / name, default_branch="dev")
        (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        gs.commit_all(repo, "init")
        (repo / "seed.txt").write_text("pre-existing edit\n", encoding="utf-8")
        return repo

    def test_concurrent_commit_of_a_pre_dirty_tracked_path_is_not_a_mutation(
        self, tmp_path
    ):
        """AC1: pre-dirty `` M`` path committed by a sibling mid-run → clean run."""
        repo = self._dirty_repo(tmp_path)
        before = gs.snapshot_guarded_roots(repo)
        assert before["roots"][0]["snapshot"]["status"]["seed.txt"] == " M"

        # Concurrent actor (a separate git process — the checkout's other
        # writer) commits the work it had already dirtied. ``refs/heads/dev``
        # moves with it, which the concurrency exclusion already covers.
        gs.run_git(repo, ["commit", "-am", "sibling work"], check=True)

        after = gs.snapshot_guarded_roots(repo)
        assert "seed.txt" not in after["roots"][0]["snapshot"]["status"]

        diff = gs.diff_guarded_roots(before, after)
        assert diff["changed"] is False, gs.describe_guarded_diff(diff)
        # The failure renderer must not claim a difference either.
        assert gs.describe_guarded_diff(diff) == "  (no differences)"
        # ...and the exclusion is auditable, naming checkout, path and code.
        notes = gs.excluded_churn_notes(diff)
        assert len(notes) == 1, notes
        assert gs.EXCLUDED_CHURN_NOTE_PREFIX in notes[0]
        assert "seed.txt" in notes[0]
        assert "[ M]" in notes[0]
        assert str(repo.resolve()) in notes[0]

    def test_concurrent_commit_of_a_pre_dirty_untracked_path_is_not_a_mutation(
        self, tmp_path
    ):
        """AC1: a pre-existing ``??`` path committed by a sibling → clean run."""
        repo = gs.init_repo(tmp_path / "main", default_branch="dev")
        (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        gs.commit_all(repo, "init")
        (repo / "scratch.txt").write_text("uncommitted work\n", encoding="utf-8")
        before = gs.snapshot_guarded_roots(repo)
        assert before["roots"][0]["snapshot"]["status"]["scratch.txt"] == "??"

        gs.run_git(repo, ["add", "scratch.txt"], check=True)
        gs.run_git(repo, ["commit", "-qm", "sibling work"], check=True)

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(repo))
        assert diff["changed"] is False, gs.describe_guarded_diff(diff)
        notes = gs.excluded_churn_notes(diff)
        assert len(notes) == 1, notes
        assert "scratch.txt" in notes[0]
        assert "[??]" in notes[0]

    def test_helper_level_diff_reports_the_same_attribution(self, tmp_path):
        """AC1: ``diff_snapshots`` (the shared rule) behaves identically."""
        repo = self._dirty_repo(tmp_path, "solo")
        before = gs.snapshot_repo_state(repo)
        gs.run_git(repo, ["commit", "-am", "sibling work"], check=True)
        diff = gs.diff_snapshots(before, gs.snapshot_repo_state(repo))
        assert diff["changed"] is False
        assert gs.excluded_working_tree_churn(diff) == {"seed.txt": " M"}
        assert "seed.txt" not in gs.describe_diff(diff)
        notes = gs.excluded_churn_notes(diff)
        assert len(notes) == 1 and "seed.txt" in notes[0]


class TestWorkingTreeAttributionIncidents:
    """AC2: the incident direction is preserved — newly dirty is a mutation.

    Every case here dirties the checkout from a *clean* start, which is what a
    suite-caused mutation looks like; none of it may be attributed away.
    """

    @staticmethod
    def _clean_repo(tmp_path: Path, name: str = "main") -> Path:
        repo = gs.init_repo(tmp_path / name, default_branch="dev")
        (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
        gs.commit_all(repo, "init")
        return repo

    def test_modifying_a_clean_tracked_path_is_a_mutation(self, tmp_path):
        repo = self._clean_repo(tmp_path)
        before = gs.snapshot_guarded_roots(repo)

        (repo / "tracked.txt").write_text("suite damage\n", encoding="utf-8")

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(repo))
        assert diff["changed"] is True
        assert gs.excluded_churn_notes(diff) == []
        root_diff = diff["roots"][0]["diff"]
        assert root_diff["status"]["added"] == {"tracked.txt": " M"}
        assert "tracked.txt" in gs.describe_guarded_diff(diff)

    def test_deleting_a_clean_tracked_path_is_a_mutation(self, tmp_path):
        repo = self._clean_repo(tmp_path)
        before = gs.snapshot_guarded_roots(repo)

        (repo / "tracked.txt").unlink()

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(repo))
        assert diff["changed"] is True
        assert gs.excluded_churn_notes(diff) == []
        assert diff["roots"][0]["diff"]["status"]["added"] == {"tracked.txt": " D"}
        assert "tracked.txt" in gs.describe_guarded_diff(diff)

    def test_creating_a_new_untracked_path_is_a_mutation(self, tmp_path):
        repo = self._clean_repo(tmp_path)
        before = gs.snapshot_guarded_roots(repo)

        (repo / "created.txt").write_text("suite artefact\n", encoding="utf-8")

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(repo))
        assert diff["changed"] is True
        assert gs.excluded_churn_notes(diff) == []
        assert diff["roots"][0]["diff"]["status"]["added"] == {"created.txt": "??"}
        assert "created.txt" in gs.describe_guarded_diff(diff)

    def test_attribution_is_never_a_path_name_pattern(self, tmp_path):
        """AC4: a ``.worklog/worktrees/wl-*`` path is still a mutation when new.

        The rule derives from git status codes and snapshot provenance only —
        were it name-based, an agent-worktree-shaped path would be excluded and
        the incident's own fixture paths would go unguarded.
        """
        repo = self._clean_repo(tmp_path)
        before = gs.snapshot_guarded_roots(repo)
        agent_shaped = repo / ".worklog" / "worktrees" / "wl-agent" / "new.txt"
        agent_shaped.parent.mkdir(parents=True)
        agent_shaped.write_text("suite artefact\n", encoding="utf-8")

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(repo))
        assert diff["changed"] is True
        assert gs.excluded_churn_notes(diff) == []
        assert ".worklog/worktrees/wl-agent/new.txt" in gs.describe_guarded_diff(diff)


class TestWorkingTreeAttributionBoundaries:
    """AC4: pinned boundaries — what the **guarded-root** rule does *not* do.

    These characterisation tests pin the guarded root's blind spots and its
    retained sensitivity so a later refactor cannot silently widen or narrow
    them; they are documented in ``git_sandbox``'s module docstring and
    ``docs/dev/test-isolation.md`` §8.5. The clean→dirty direction is
    **role-scoped** (WL-0MWR1OXHX001KJC6): the pins here keep full strength for
    the guarded root, while the main checkout's narrowed direction is pinned by
    :class:`TestMainCheckoutRoleScopedVerdict` (its new-behaviour shapes must
    stay informational there) and documented as §8.5's blind spot #2.
    """

    @staticmethod
    def _dirty_repo(tmp_path: Path, name: str = "main") -> Path:
        repo = gs.init_repo(tmp_path / name, default_branch="dev")
        (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        gs.commit_all(repo, "init")
        (repo / "seed.txt").write_text("pre-existing edit\n", encoding="utf-8")
        return repo

    def test_blind_spot_reverting_another_sessions_edit_is_masked(self, tmp_path):
        """PINNED BLIND SPOT: a suite reverting pre-existing work is attributed.

        The path was dirty at snapshot start, so its resolution is
        indistinguishable from a sibling session's commit. The accepted
        mitigation is the ``implement.py`` main-checkout guard
        (WL-0MVPADZ1Z000FOSG) plus this note in the run output.
        """
        repo = self._dirty_repo(tmp_path)
        before = gs.snapshot_guarded_roots(repo)

        # A suite (or sibling) reverts the pre-existing edit.
        gs.run_git(repo, ["checkout", "--", "seed.txt"], check=True)

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(repo))
        assert diff["changed"] is False
        assert gs.excluded_working_tree_churn(diff["roots"][0]["diff"]) == {
            "seed.txt": " M"
        }

    def test_blind_spot_deleting_another_sessions_untracked_file_is_masked(
        self, tmp_path
    ):
        """PINNED BLIND SPOT: deleting a pre-existing ``??`` path is attributed.

        A pre-existing untracked file leaves the status surface whether it was
        committed or deleted, so the rule cannot tell them apart.
        """
        repo = gs.init_repo(tmp_path / "main", default_branch="dev")
        (repo / "seed.txt").write_text("seed\n", encoding="utf-8")
        gs.commit_all(repo, "init")
        (repo / "scratch.txt").write_text("uncommitted work\n", encoding="utf-8")
        before = gs.snapshot_guarded_roots(repo)

        (repo / "scratch.txt").unlink()

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(repo))
        assert diff["changed"] is False
        notes = gs.excluded_churn_notes(diff)
        assert len(notes) == 1 and "scratch.txt" in notes[0]

    def test_still_dirty_with_a_different_code_stays_a_mutation(self, tmp_path):
        """Retained sensitivity: no observable resolution ⇒ no attribution.

        A pre-dirty path that stays dirty with a different code (e.g. a sibling
        ``git add``) proves nothing about a resolution, so it keeps failing the
        run as before — the narrowest possible removal of the false positive.
        """
        repo = self._dirty_repo(tmp_path)
        before = gs.snapshot_guarded_roots(repo)

        gs.run_git(repo, ["add", "seed.txt"], check=True)

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(repo))
        assert diff["changed"] is True
        assert diff["roots"][0]["diff"]["status"]["changed"] == {
            "seed.txt": (" M", "M ")
        }
        assert gs.excluded_churn_notes(diff) == []

    def test_content_only_change_to_a_pre_dirty_path_is_invisible(self, tmp_path):
        """PINNED BLIND SPOT: status codes cannot see pre-dirty content churn.

        A status-code surface never compared content, before or after this
        rule: an already-dirty path whose content changes again keeps the same
        code and produces no difference at all.
        """
        repo = self._dirty_repo(tmp_path)
        before = gs.snapshot_guarded_roots(repo)

        (repo / "seed.txt").write_text("further edit\n", encoding="utf-8")

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(repo))
        assert diff["changed"] is False
        assert gs.excluded_churn_notes(diff) == []


# ---------------------------------------------------------------------------
# WL-0MVPE2B8E005O0OS — a guarded run also watches the MAIN CHECKOUT
# ---------------------------------------------------------------------------
# The 2026-10-26 incident: a run started in `.worklog/worktrees/<wl-…>` unlinked
# every tracked file of `packages/shared` from the *main* checkout, and the
# root-only snapshot pair reported a clean run. These tests pin the multi-root
# coverage: the guarded root plus, when it is a linked worktree, its main
# checkout.


def _main_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """A ``dev`` checkout with one tracked file plus a linked ``wl-*`` worktree.

    The worktree lives under ``<main>/.worklog/worktrees/wl-agent`` (the layout
    the incident used) and is created from the main checkout's ``HEAD``, so both
    checkouts start clean and share one object store.
    """
    main = gs.init_repo(tmp_path / "main", default_branch="dev")
    (main / ".gitignore").write_text(".worklog/\n", encoding="utf-8")
    (main / "tracked.txt").write_text("keep\n", encoding="utf-8")
    gs.commit_all(main, "init")
    worktree = gs.add_worktree(
        main, main / ".worklog" / "worktrees" / "wl-agent", "wl-agent"
    )
    return main, worktree


class TestGuardedRoots:
    """`snapshot_guarded_roots` / `diff_guarded_roots` / `describe_guarded_diff`."""

    def test_linked_worktree_guards_both_checkouts(self, tmp_path):
        """A worktree-scoped run watches the worktree AND its main checkout."""
        main, worktree = _main_with_worktree(tmp_path)

        roots = gs.guarded_roots(worktree)

        assert roots == (worktree.resolve(), main.resolve())
        snapshot = gs.snapshot_guarded_roots(worktree)
        assert [entry["role"] for entry in snapshot["roots"]] == [
            gs.GUARDED_ROOT_ROLE,
            gs.MAIN_CHECKOUT_ROLE,
        ]
        assert [entry["path"] for entry in snapshot["roots"]] == [
            str(worktree.resolve()),
            str(main.resolve()),
        ]

    def test_main_checkout_root_is_a_single_root(self, tmp_path):
        """Run from the main checkout itself: nothing extra to watch."""
        main, _worktree = _main_with_worktree(tmp_path)
        assert gs.guarded_roots(main) == (main.resolve(),)
        snapshot = gs.snapshot_guarded_roots(main)
        assert [entry["role"] for entry in snapshot["roots"]] == [gs.GUARDED_ROOT_ROLE]

    def test_non_git_path_is_a_single_root(self, tmp_path):
        """A non-repository path stays a single (git-less) root — guard no-op."""
        plain = tmp_path / "not-a-repo"
        plain.mkdir()
        assert gs.guarded_roots(plain) == (plain.resolve(),)
        assert gs.snapshot_guarded_roots(plain)["roots"][0]["snapshot"]["git"] is False

    def test_main_checkout_tracked_file_deletion_is_reported(self, tmp_path):
        """The defect class: only the main checkout loses a tracked file."""
        main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree)

        (main / "tracked.txt").unlink()

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(worktree))
        assert diff["changed"] is True
        # The guarded root did not change; the main checkout did.
        by_role = {entry["role"]: entry for entry in diff["roots"]}
        assert by_role[gs.GUARDED_ROOT_ROLE]["diff"]["changed"] is False
        assert by_role[gs.MAIN_CHECKOUT_ROLE]["diff"]["changed"] is True

        text = gs.describe_guarded_diff(diff)
        assert "tracked.txt" in text, text
        assert str(main.resolve()) in text, text
        assert "main checkout" in text, text

    def test_guarded_root_mutation_is_still_reported(self, tmp_path):
        """Mutations of the guarded root itself keep their previous coverage."""
        _main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree)

        (worktree / "tracked.txt").write_text("changed\n", encoding="utf-8")

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(worktree))
        assert diff["changed"] is True
        by_role = {entry["role"]: entry for entry in diff["roots"]}
        assert by_role[gs.GUARDED_ROOT_ROLE]["diff"]["changed"] is True
        assert by_role[gs.MAIN_CHECKOUT_ROLE]["diff"]["changed"] is False
        assert "tracked.txt" in gs.describe_guarded_diff(diff)

    def test_clean_guarded_roots_report_nothing(self, tmp_path):
        """An unchanged run over both checkouts is clean and names no path."""
        _main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree)
        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(worktree))
        assert diff["changed"] is False
        assert gs.describe_guarded_diff(diff) == "  (no differences)"
        assert gs.fingerprint_guarded_roots(before) == gs.fingerprint_guarded_roots(
            gs.snapshot_guarded_roots(worktree)
        )

    def test_guarded_fingerprint_moves_when_main_checkout_changes(self, tmp_path):
        """The cheap per-test trigger also covers the main checkout's refs."""
        main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree, include_status=False)

        gs.run_git(main, ["branch", "intruder"], check=True)

        assert gs.fingerprint_guarded_roots(
            before
        ) != gs.fingerprint_guarded_roots(
            gs.snapshot_guarded_roots(worktree, include_status=False)
        )

    def test_fast_forward_of_dev_in_main_checkout_is_not_a_mutation(self, tmp_path):
        """finish's own Step-5 fast-forward in the main checkout is churn.

        A concurrent `implement.py finish` fast-forwards the main checkout's
        `dev` (and `origin/dev` after its fetch) while a worktree-scoped run is
        in flight. That is expected, never a guard failure — the exclusions are
        applied per root, so the main checkout's `dev`/`origin/*` movement stays
        invisible.
        """
        main, worktree = _main_with_worktree(tmp_path)
        origin = gs.init_bare_remote(tmp_path / "origin.git")
        gs.add_remote(main, "origin", str(origin))
        gs.run_git(main, ["push", "-u", "origin", "dev"], check=True)
        before = gs.snapshot_guarded_roots(worktree)

        # A new commit lands on dev, then the main checkout fast-forwards to it
        # (implement.py finish's post-push parent sync) and origin/dev moves.
        (main / "shared.txt").write_text("new\n", encoding="utf-8")
        new_sha = gs.commit_all(main, "advance dev")
        _advance_ref(main, "refs/remotes/origin/dev")
        assert gs.run_git(main, ["rev-parse", "HEAD"]).stdout.strip() == new_sha

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(worktree))
        assert diff["changed"] is False, gs.describe_guarded_diff(diff)

    def test_worktree_registered_mid_run_in_main_checkout_is_invisible(self, tmp_path):
        """Registering an agent worktree mid-run moves no fingerprint and no diff.

        Multi-agent hosts register/remove `.worklog/worktrees/*` constantly; the
        ownership-based exclusions are applied per root, so the main checkout's
        view of that churn can never fail a clean run.
        """
        main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree)
        fingerprint_before = gs.fingerprint_guarded_roots(
            gs.snapshot_guarded_roots(worktree, include_status=False)
        )

        sibling = gs.add_worktree(
            main, main / ".worklog" / "worktrees" / "wl-sibling", "wl-sibling"
        )
        (sibling / "sibling.txt").write_text("work\n", encoding="utf-8")
        gs.commit_all(sibling, "sibling work")

        after = gs.snapshot_guarded_roots(worktree)
        diff = gs.diff_guarded_roots(before, after)
        assert diff["changed"] is False, gs.describe_guarded_diff(diff)
        assert fingerprint_before == gs.fingerprint_guarded_roots(
            gs.snapshot_guarded_roots(worktree, include_status=False)
        )

    def test_describe_guarded_diff_single_root_matches_describe_diff(self, tmp_path):
        """A single-root guarded diff keeps the historical rendering."""
        repo = gs.init_repo(tmp_path / "solo", default_branch="dev")
        (repo / "tracked.txt").write_text("keep\n", encoding="utf-8")
        gs.commit_all(repo, "init")
        before = gs.snapshot_guarded_roots(repo)
        gs.run_git(repo, ["branch", "feature-x"], check=True)
        guarded = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(repo))

        assert guarded["changed"] is True
        assert gs.describe_guarded_diff(guarded) == gs.describe_diff(
            guarded["roots"][0]["diff"]
        )
        assert "refs/heads/feature-x" in gs.describe_guarded_diff(guarded)


# ---------------------------------------------------------------------------
# WL-0MWR1OUF7009FG4I — role-scoped verdict: the MAIN CHECKOUT narrows to the
# tracked-file deletion / wipe class; the guarded root stays fully sensitive.
# ---------------------------------------------------------------------------
# The producer approved mechanism (A) for the 2026-11-13 false positive: a
# sibling session wrote `.ts` sources into the shared main checkout *during* a
# worktree-scoped run, so the start-of-run snapshot was clean and the end
# snapshot reported the foreign `added path [ M]` / `[??]` shapes as suite
# damage. The narrowed rule keeps the 2026-10-26 `packages/shared` wipe class (a
# tracked-file DELETION in the main checkout) verdict-bearing and moves the
# concurrent-session shapes (` M`, `??`, `M `) into the informational bucket.
#
# Test-first: the new-behaviour tests were `xfail(strict=True)` tracer bullets
# (same convention as the ownership pins above) until the implementation
# sibling WL-0MWR1OXHX001KJC6 removed the markers. The retained-behaviour pins
# (deletion, guarded root, refs) were green from the start and are deliberately
# unmarked.


class TestMainCheckoutRoleScopedVerdict:
    """`diff_guarded_roots` role-scopes the main checkout's verdict surface.

    The guarded root keeps the rule documented in `test-isolation.md` §8.5 —
    every clean→dirty transition is verdict-bearing, pinned by
    :class:`TestWorkingTreeAttributionIncidents`; only the shared **main
    checkout** narrows.
    """

    def test_main_checkout_modified_tracked_file_is_informational(self, tmp_path):
        """2026-11-13 shape: a sibling ` M` in the main checkout is a note."""
        main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree)

        (main / "tracked.txt").write_text("sibling edit\n", encoding="utf-8")

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(worktree))
        assert diff["changed"] is False, gs.describe_guarded_diff(diff)
        assert gs.describe_guarded_diff(diff) == "  (no differences)"
        notes = gs.excluded_churn_notes(diff)
        assert len(notes) == 1, notes
        assert gs.EXCLUDED_CHURN_NOTE_PREFIX in notes[0]
        assert "tracked.txt" in notes[0]
        assert "[ M]" in notes[0]
        assert str(main.resolve()) in notes[0]

    def test_main_checkout_untracked_creation_is_informational(self, tmp_path):
        """2026-11-13 shape: a sibling `??` in the main checkout is a note."""
        main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree)

        (main / "sibling-new.ts").write_text("sibling work\n", encoding="utf-8")

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(worktree))
        assert diff["changed"] is False, gs.describe_guarded_diff(diff)
        assert gs.describe_guarded_diff(diff) == "  (no differences)"
        notes = gs.excluded_churn_notes(diff)
        assert len(notes) == 1, notes
        assert "sibling-new.ts" in notes[0]
        assert "[??]" in notes[0]
        assert str(main.resolve()) in notes[0]

    def test_main_checkout_staged_modification_is_informational(self, tmp_path):
        """2026-11-13 shape: a sibling `M ` in the main checkout is a note."""
        main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree)

        (main / "tracked.txt").write_text("sibling edit\n", encoding="utf-8")
        gs.run_git(main, ["add", "tracked.txt"], check=True)

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(worktree))
        assert diff["changed"] is False, gs.describe_guarded_diff(diff)
        assert gs.describe_guarded_diff(diff) == "  (no differences)"
        notes = gs.excluded_churn_notes(diff)
        assert len(notes) == 1, notes
        assert "tracked.txt" in notes[0]
        assert "[M ]" in notes[0]
        assert str(main.resolve()) in notes[0]

    def test_main_checkout_staged_deletion_still_fails(self, tmp_path):
        """Wipe protection: a `D ` deletion in the main checkout still fails.

        This is the 2026-10-26 ``packages/shared`` class the narrowed rule must
        never let through. The unstaged `` D`` shape is already pinned by
        :meth:`TestGuardedRoots.test_main_checkout_tracked_file_deletion_is_reported`;
        this pins the staged ``D `` shape the narrowing must also retain.
        """
        main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree)

        gs.run_git(main, ["rm", "tracked.txt"], check=True)

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(worktree))
        assert diff["changed"] is True
        by_role = {entry["role"]: entry for entry in diff["roots"]}
        assert by_role[gs.MAIN_CHECKOUT_ROLE]["diff"]["status"]["added"] == {
            "tracked.txt": "D "
        }
        assert gs.excluded_churn_notes(diff) == []
        text = gs.describe_guarded_diff(diff)
        assert "tracked.txt" in text, text
        assert str(main.resolve()) in text, text
        assert "main checkout" in text, text

    def test_narrowed_bucket_json_contract_is_auditable(self, tmp_path):
        """The excluded bucket's JSON shape matches §8.5's documented contract.

        The reference documents ``excluded.status`` with disjoint ``removed``
        (resolved pre-existing dirt) and ``narrowed`` (main-checkout
        non-deletion churn) buckets, merged by ``excluded_working_tree_churn``
        and rendered by ``excluded_churn_notes``. An auditor relies on those
        names, so a rename or a silent bucket merge must fail here.
        """
        main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree)

        (main / "tracked.txt").write_text("sibling edit\n", encoding="utf-8")
        (main / "sibling-new.ts").write_text("sibling work\n", encoding="utf-8")

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(worktree))
        assert diff["changed"] is False, gs.describe_guarded_diff(diff)
        by_role = {entry["role"]: entry["diff"] for entry in diff["roots"]}
        main_diff = by_role[gs.MAIN_CHECKOUT_ROLE]
        assert main_diff["status"] == {"added": {}, "changed": {}}
        assert main_diff["excluded"]["status"]["narrowed"] == {
            "sibling-new.ts": "??",
            "tracked.txt": " M",
        }
        # The two buckets are disjoint: nothing was resolved in this run.
        assert main_diff["excluded"]["status"].get("removed", {}) == {}
        assert gs.excluded_working_tree_churn(main_diff) == {
            "sibling-new.ts": "??",
            "tracked.txt": " M",
        }
        notes = gs.excluded_churn_notes(diff)
        assert len(notes) == 2, notes
        assert all(note.startswith(gs.EXCLUDED_CHURN_NOTE_PREFIX) for note in notes)

    def test_role_scope_does_not_widen_to_the_guarded_root(self, tmp_path):
        """The guarded root keeps full clean→dirty sensitivity."""
        _main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree)

        (worktree / "tracked.txt").write_text("suite damage\n", encoding="utf-8")

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(worktree))
        assert diff["changed"] is True
        by_role = {entry["role"]: entry for entry in diff["roots"]}
        assert by_role[gs.GUARDED_ROOT_ROLE]["diff"]["changed"] is True
        assert by_role[gs.MAIN_CHECKOUT_ROLE]["diff"]["changed"] is False
        assert "tracked.txt" in gs.describe_guarded_diff(diff)
        assert gs.excluded_churn_notes(diff) == []

    def test_main_checkout_ref_move_is_still_verdict_bearing(self, tmp_path):
        """Role-scoping narrows the working tree only — refs stay monitored."""
        main, worktree = _main_with_worktree(tmp_path)
        before = gs.snapshot_guarded_roots(worktree)

        gs.run_git(main, ["branch", "intruder"], check=True)

        diff = gs.diff_guarded_roots(before, gs.snapshot_guarded_roots(worktree))
        assert diff["changed"] is True
        assert "refs/heads/intruder" in gs.describe_guarded_diff(diff)
        assert gs.excluded_churn_notes(diff) == []


# ---------------------------------------------------------------------------
# Own-checkout state snapshot + comparison (state_changed_during_run)
# ---------------------------------------------------------------------------


class TestOwnCheckoutState:
    """The guarded root's own HEAD + tracked-tree content surface.

    Tracking: child SA-0MW3GCKJF006SQIE of SA-0MW3FF18I003KGZE (AC3, Q2 = b).
    Snapshot + comparison helpers in ``skill/shared/git_sandbox.py``; the
    `state_changed_during_run` notice contract is pinned end-to-end by the
    regression harness in ``tests/test_test_cache.py`` (child
    SA-0MW3GCHEL001G8CP).
    """

    def _commit(self, repo: Path, path: str, content: str, message: str) -> str:
        (repo / path).write_text(content, encoding="utf-8")
        return gs.commit_all(repo, message)

    def _snapshot(self, repo: Path) -> dict:
        return gs.snapshot_own_checkout(repo)

    def test_snapshot_names_head_and_tracked_content(self, tmp_path: Path) -> None:
        """The snapshot carries the resolved checkout, HEAD and a fingerprint."""
        repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
        (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
        gs.commit_all(repo, "init")
        snap = self._snapshot(repo)
        assert snap["git"] is True and snap["ok"] is True
        assert snap["checkout"] == str(repo.resolve())
        assert snap["head"] == gs.run_git(
            repo, ["rev-parse", "HEAD"], check=True
        ).stdout.strip()
        assert snap["tracked"], "the fingerprint must be non-empty"
        assert snap["status"] == {}

    def test_head_only_fast_forward_is_reported_moved(self, tmp_path: Path) -> None:
        """A clean-checkout fast-forward (the incident class) is a move."""
        repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
        (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
        before_commit = gs.commit_all(repo, "init")
        before = self._snapshot(repo)

        after_commit = self._commit(
            repo, "tracked.txt", "two\n", "concurrent finish fast-forward"
        )
        after = self._snapshot(repo)

        assert after_commit != before_commit, "the fixture must really move HEAD"
        assert before["head"] == before_commit
        assert gs.compare_own_checkout_states(before, after) == {
            "moved": True,
            "checkout": str(repo.resolve()),
            "before_commit": before_commit,
            "after_commit": after_commit,
            "attributed": [],
        }

    def test_tracked_rewrite_with_unchanged_head_is_reported_moved(
        self, tmp_path: Path
    ) -> None:
        """The Q2 = b dimension: tracked content moving without HEAD is a move."""
        repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
        (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
        before_commit = gs.commit_all(repo, "init")
        before = self._snapshot(repo)

        (repo / "tracked.txt").write_text("rewritten mid-run\n", encoding="utf-8")
        after = self._snapshot(repo)

        comp = gs.compare_own_checkout_states(before, after)
        assert comp["moved"] is True
        assert comp["before_commit"] == before_commit
        assert comp["after_commit"] == before_commit, "HEAD must not move here"

    def test_start_dirty_to_clean_resolution_is_attributed_not_moved(
        self, tmp_path: Path
    ) -> None:
        """Control (b): a sibling committing its own start-dirty WIP is churn.

        The tracked path was already dirty when the run started and another
        session commits that same work while the run is in flight: the whole
        difference is the start-dirty -> end-clean resolution, which the shared
        attribution explains (SA-0MUIJAHXS003M7BG false-positive class), so the
        move is attributed and never reported.
        """
        repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
        (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
        gs.commit_all(repo, "init")
        (repo / "tracked.txt").write_text("sibling WIP\n", encoding="utf-8")
        before = self._snapshot(repo)
        assert before["head"] != ""

        gs.commit_all(repo, "another session commits its own WIP")
        after = self._snapshot(repo)

        assert after["head"] != before["head"], "HEAD really moved"
        comp = gs.compare_own_checkout_states(before, after)
        assert comp["moved"] is False
        assert comp["attributed"], comp["attributed"]

    def test_ref_movement_alone_never_reports_moved(self, tmp_path: Path) -> None:
        """refs/heads/worklog + refs/remotes/origin movement is invisible."""
        repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
        (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
        commit = gs.commit_all(repo, "init")
        before = self._snapshot(repo)

        # Moved/added/deleted non-HEAD refs — origin/ and worklog namespaces.
        gs.run_git(repo, ["update-ref", "refs/remotes/origin/dev", commit], check=True)
        gs.run_git(repo, ["update-ref", "refs/heads/worklog/data", commit], check=True)
        gs.run_git(repo, ["branch", "feature-x"], check=True)
        gs.run_git(repo, ["update-ref", "-d", "refs/remotes/origin/dev"], check=True)
        gs.run_git(repo, ["update-ref", "-d", "refs/heads/worklog/data"], check=True)
        gs.run_git(repo, ["branch", "-D", "feature-x"], check=True)
        after = self._snapshot(repo)

        comp = gs.compare_own_checkout_states(before, after)
        assert comp["moved"] is False
        assert comp["before_commit"] == comp["after_commit"] == commit

    def test_content_only_change_of_an_already_dirty_path_is_a_move(
        self, tmp_path: Path
    ) -> None:
        """A content rewrite of a pre-dirty path is a move (no status delta).

        The status-code surface cannot see it; the content fingerprint can.
        """
        repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
        (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
        gs.commit_all(repo, "init")
        (repo / "tracked.txt").write_text("dirty v1\n", encoding="utf-8")
        before = self._snapshot(repo)
        assert before["status"].get("tracked.txt") is not None

        (repo / "tracked.txt").write_text("dirty v2 (rewritten mid-run)\n", encoding="utf-8")
        after = self._snapshot(repo)

        comp = gs.compare_own_checkout_states(before, after)
        assert comp["moved"] is True, "content-only rewrite of a dirty path moves"
        assert comp["attributed"] == []

    def test_clean_to_dirty_on_the_guarded_root_is_a_move(
        self, tmp_path: Path
    ) -> None:
        """A guarded-root path dirtying from a clean start is still a move.

        This surface is taken on the **guarded root only**, so the §8.5
        role-scoping of the shared main checkout does not reach it: the run's
        own checkout keeps full clean→dirty sensitivity (the role contrast is
        pinned by :class:`TestMainCheckoutRoleScopedVerdict`).
        """
        repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
        (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
        gs.commit_all(repo, "init")
        before = self._snapshot(repo)

        (repo / "tracked.txt").write_text("mutated mid-run\n", encoding="utf-8")
        after = self._snapshot(repo)

        comp = gs.compare_own_checkout_states(before, after)
        assert comp["moved"] is True

    def test_non_git_checkout_is_never_a_move(self, tmp_path: Path) -> None:
        """A non-git / unfingerprintable root is fail-closed, never movement."""
        plain = tmp_path / "plain"
        plain.mkdir()
        before = self._snapshot(plain)
        after = self._snapshot(plain)
        comp = gs.compare_own_checkout_states(before, after)
        assert comp["moved"] is False
        assert before["ok"] is False and after["ok"] is False
