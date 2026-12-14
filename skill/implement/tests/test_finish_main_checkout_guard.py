
# <!-- REFACTOR-SA-0MWRDN7TC003VLD0
# smell: unknown
# severity: low
# description: Unparenthesized implicit string concatenation in collection
# -->

# <!-- REFACTOR-SA-0MWI3MT6L004K1L7
# smell: unused_import
# severity: critical
# description: Local variable `mocks` is assigned to but never used
# -->
"""Finish main-checkout guard regression tests (WL-0MVPADZ1Z000FOSG AC3).

``implement.py finish`` runs from a linked worktree but operates on the main
checkout (fast-forward, push, worktree removal). A foreign actor mutating the
main checkout mid-finish — the 2026-10-26 ``packages/shared`` wipe — must
never be silently swallowed: finish aborts loudly, names every offending path
and the concurrent-actor evidence, leaves the work item ``open``, and records
the guard's work under ``report["steps"]["main_checkout_guard"]``.

Covered here:
- pure ``_main_checkout_guard_violations`` classification (deletions,
  modifications, ``.worklog/`` + expected-dirty exclusions, own fast-forward
  churn allow-list),
- a real-repo snapshot → delete → verify cycle (the defect class reproduced
  against a real git checkout),
- ``phase_finish`` behaviour: foreign deletion aborts with the path named and
  the item reset to ``open``; own fast-forward churn does not abort; a clean
  finish reports the guard step with snapshot/verify times and a pass verdict,
- **failure-path verify points** (SA-0MVXVBYG00075CIQ): every pre-push abort
  (build failure, gate failure in JSON mode, retries exhausted, interactive
  user abort) records a verify entry, so a foreign deletion is reported loudly
  instead of leaving ``verifies: []`` — the 2026-10-31 shape, where 37 foreign
  deletions in the main checkout were never evaluated. This is the **test-first
  slice**: the verify points are wired by the sibling item
  SA-0MVXVBYXI000QMXM, so the five guard assertions below pin that contract.
  The unmarked companion
  ``test_each_pre_push_abort_path_returns_a_failure_report`` proves the harness
  really reaches each abort path, so a failure of the guard tests means
  "verify point absent", never "harness broken".
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) in sys.path:
    sys.path.remove(str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT))

from skill.implement.scripts import implement
from skill.shared import git_sandbox

# ---------------------------------------------------------------------------
# Pure classification tests
# ---------------------------------------------------------------------------


def test_violations_report_foreign_tracked_deletion():
    """A tracked file deleted between snapshot and verify is offending."""
    baseline = {"taken_at": "T0", "status": {}}
    current = {
        "taken_at": "T1",
        "status": {"packages/shared/src/database.ts": " D"},
    }
    violations = implement._main_checkout_guard_violations(baseline, current)
    assert violations == ["packages/shared/src/database.ts [ D]"]


def test_violations_report_foreign_modification():
    """A tracked file modified between snapshot and verify is offending."""
    baseline = {"taken_at": "T0", "status": {"src/a.ts": " M"}}
    current = {"taken_at": "T1", "status": {"src/a.ts": "MM"}}
    violations = implement._main_checkout_guard_violations(baseline, current)
    assert violations == ["src/a.ts [MM]"]


def test_violations_report_new_untracked_path():
    """A non-ignored file appearing mid-run is foreign activity, reported."""
    baseline = {"taken_at": "T0", "status": {}}
    current = {"taken_at": "T1", "status": {"scratch/new-file.txt": "??"}}
    violations = implement._main_checkout_guard_violations(baseline, current)
    assert violations == ["scratch/new-file.txt [??]"]


def test_violations_ignore_worklog_and_expected_dirty():
    """``.worklog/`` bookkeeping and project-declared dirty paths never abort."""
    baseline = {"taken_at": "T0", "status": {}}
    current = {
        "taken_at": "T1",
        "status": {
            ".worklog/scheduled-prompts.json": " M",
            "agent-infra/generated.txt": " M",
        },
    }
    violations = implement._main_checkout_guard_violations(
        baseline, current, expected_dirty=("agent-infra/",)
    )
    assert violations == []


def test_violations_ignore_pre_existing_dirty_unchanged():
    """Dirt present in the baseline snapshot is not foreign churn."""
    baseline = {"taken_at": "T0", "status": {"src/wip.ts": " M"}}
    current = {"taken_at": "T1", "status": {"src/wip.ts": " M"}}
    assert implement._main_checkout_guard_violations(baseline, current) == []


def test_violations_own_churn_allow_list_never_hides_deletion():
    """Finish's own fast-forward churn is expected, a deletion is not."""
    baseline = {"taken_at": "T0", "status": {}}
    current = {
        "taken_at": "T1",
        "status": {
            "docs/dev/worktree-isolation.md": " M",  # fast-forward content change
            "packages/shared/src/database.ts": " D",  # foreign wipe
        },
    }
    violations = implement._main_checkout_guard_violations(
        baseline, current, own_churn={"docs/dev/worktree-isolation.md"}
    )
    assert violations == ["packages/shared/src/database.ts [ D]"]


def test_violations_own_churn_list_only_matches_listed_paths():
    """Only paths actually changed by the fast-forward are allow-listed."""
    baseline = {"taken_at": "T0", "status": {}}
    current = {"taken_at": "T1", "status": {"docs/dev/other.md": " M"}}
    violations = implement._main_checkout_guard_violations(
        baseline, current, own_churn={"docs/dev/worktree-isolation.md"}
    )
    assert violations == ["docs/dev/other.md [ M]"]


# ---------------------------------------------------------------------------
# Real-repo snapshot → delete → verify cycle (the defect class)
# ---------------------------------------------------------------------------


def test_snapshot_verify_detects_real_deletion(tmp_path):
    """A real tracked-file deletion between two snapshots is detected."""
    repo = git_sandbox.init_repo(tmp_path / "main")
    (repo / "packages").mkdir()
    (repo / "packages" / "shared").mkdir()
    target = repo / "packages" / "shared" / "src.ts"
    target.write_text("export const x = 1;\n", encoding="utf-8")
    git_sandbox.commit_all(repo, "seed")

    baseline = implement._snapshot_main_checkout(str(repo))
    assert baseline["status"] == {}

    target.unlink()
    current = implement._snapshot_main_checkout(str(repo))
    violations = implement._main_checkout_guard_violations(baseline, current)
    assert violations == ["packages/shared/src.ts [ D]"]


def test_snapshot_filters_worklog_dirt(tmp_path):
    """``.worklog/`` churn is invisible to the guard's status map."""
    repo = git_sandbox.init_repo(tmp_path / "main")
    (repo / "packages" / "shared").mkdir(parents=True)
    (repo / "packages" / "shared" / "src.ts").write_text("x\n", encoding="utf-8")
    git_sandbox.commit_all(repo, "seed")

    (repo / ".worklog").mkdir()
    (repo / ".worklog" / "scheduled-prompts.json").write_text("{}", encoding="utf-8")

    snapshot = implement._snapshot_main_checkout(str(repo))
    assert snapshot["status"] == {}


def test_snapshot_reports_worktree_foreign_delete_across_checkouts(tmp_path):
    """A worktree-scoped deletion of a main-checkout file is caught.

    This is the exact "worktree runs, main checkout mutates" configuration of
    the incident: the snapshot is taken from the linked worktree's cwd but
    targets the main checkout.
    """
    main = git_sandbox.init_repo(tmp_path / "main")
    (main / "packages" / "shared").mkdir(parents=True)
    target = main / "packages" / "shared" / "src.ts"
    target.write_text("x\n", encoding="utf-8")
    git_sandbox.commit_all(main, "seed")

    wt = git_sandbox.add_worktree(main, tmp_path / "wt", "wl-TEST-child")
    baseline = implement._snapshot_main_checkout(str(main))

    target.unlink()
    current = implement._snapshot_main_checkout(str(main))
    violations = implement._main_checkout_guard_violations(baseline, current)
    assert violations == ["packages/shared/src.ts [ D]"]

    # Clean up the worktree registration so tmp_path can be removed.
    git_sandbox.run_git(main, ["worktree", "remove", "--force", str(wt)], check=True)


# ---------------------------------------------------------------------------
# Actor evidence
# ---------------------------------------------------------------------------


def test_actor_evidence_unknown_when_no_other_worktrees(tmp_path):
    """With no other worktree state files, evidence is ``unknown``."""
    repo = git_sandbox.init_repo(tmp_path / "main")
    evidence = implement._main_checkout_actor_evidence(str(repo), "/tmp/none")
    assert evidence == "unknown"


def _write_sibling_state(repo: Path, work_item_id: str) -> Path:
    """Write a sibling worktree state file naming *work_item_id*."""
    sibling = repo / ".worklog" / "worktrees" / f"wl-{work_item_id}"
    sibling.mkdir(parents=True)
    (sibling / implement.STATE_FILE_NAME).write_text(
        json.dumps(
            {
                "work_item_id": work_item_id,
                "worktree_path": str(sibling),
                "repo_root": str(repo),
                "started_at": "2026-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    return sibling


def test_actor_evidence_names_a_sibling_owner_instead_of_the_run(tmp_path):
    """A sibling state file names the likely actor (never the running item)."""
    repo = git_sandbox.init_repo(tmp_path / "main")
    _write_sibling_state(repo, "WL-SIBLING")
    own = tmp_path / "own-worktree"
    own.mkdir()

    evidence = implement._main_checkout_actor_evidence(
        str(repo), str(own), "WL-SELF"
    )

    assert "work item WL-SIBLING" in evidence
    assert "WL-SELF" not in evidence


def test_actor_evidence_never_names_the_own_worktree(tmp_path):
    """The caller's own state file is excluded from the evidence."""
    repo = git_sandbox.init_repo(tmp_path / "main")
    own = _write_sibling_state(repo, "WL-OWN")

    evidence = implement._main_checkout_actor_evidence(
        str(repo), str(own), "WL-OWN"
    )

    assert evidence == "unknown"


def test_verify_records_actor_evidence_on_failure(tmp_path):
    """A guard failure records the discoverable actor beside the paths."""
    repo = git_sandbox.init_repo(tmp_path / "main")
    target = repo / "packages" / "shared.ts"
    target.parent.mkdir()
    target.write_text("export {}\n", encoding="utf-8")
    git_sandbox.commit_all(repo, "seed")
    _write_sibling_state(repo, "WL-SIBLING")
    own = tmp_path / "own-worktree"
    own.mkdir()

    baseline = implement._snapshot_main_checkout(str(repo))
    target.unlink()
    guard: dict = {"verifies": [], "verdict": "pass"}

    violations = implement._verify_main_checkout(
        guard,
        baseline,
        repo_root=str(repo),
        worktree_path=str(own),
        own_churn=[],
        expected_dirty=(),
        stage="pre_push",
        work_item_id="WL-SELF",
    )

    assert violations == ["packages/shared.ts [ D]"]
    assert "work item WL-SIBLING" in guard["verifies"][0]["actor_evidence"]


def _write_initialised_store(repo: Path) -> None:
    """Mark *repo*'s ``.worklog`` store initialised so the helper may query it."""
    store = repo / ".worklog"
    store.mkdir(parents=True, exist_ok=True)
    (store / "initialized").write_text("", encoding="utf-8")


def _key_files_runner(descriptions: dict[str, str]):
    """A stub ``wl show`` runner returning each item's description."""

    def runner(command: list[str], _timeout: float) -> subprocess.CompletedProcess:
        assert "show" in command, command
        item_id = command[command.index("show") + 1]
        return subprocess.CompletedProcess(
            args=command,
            returncode=0,
            stdout=json.dumps(
                {
                    "success": True,
                    "workItem": {
                        "id": item_id,
                        "description": descriptions.get(item_id, ""),
                    },
                }
            ),
            stderr="",
        )

    return runner


def test_verify_threads_offending_paths_to_the_actor_helper(tmp_path):
    """The guard's offending paths reach the shared helper (SA-0MX0G2M2J006XYQV)."""
    repo = git_sandbox.init_repo(tmp_path / "main")
    target = repo / "packages" / "shared.ts"
    target.parent.mkdir()
    target.write_text("export {}\n", encoding="utf-8")
    git_sandbox.commit_all(repo, "seed")
    own = tmp_path / "own-worktree"
    own.mkdir()
    baseline = implement._snapshot_main_checkout(str(repo))
    target.unlink()
    seen: dict = {}

    def spy(repo_root, **kwargs):
        seen["repo_root"] = repo_root
        seen.update(kwargs)
        return "work item WL-SIBLING-B (key-file overlap: packages/shared.ts)"

    with patch.object(implement, "_describe_concurrent_actor", spy):
        guard: dict = {"verifies": [], "verdict": "pass"}
        violations = implement._verify_main_checkout(
            guard,
            baseline,
            repo_root=str(repo),
            worktree_path=str(own),
            own_churn=[],
            expected_dirty=(),
            stage="pre_push",
            work_item_id="WL-SELF",
        )

    assert violations == ["packages/shared.ts [ D]"]
    assert seen["offending_paths"] == ["packages/shared.ts [ D]"]
    assert seen["own_work_item_id"] == "WL-SELF"
    assert "WL-SIBLING-B" in guard["verifies"][0]["actor_evidence"]


def test_guard_message_names_the_correlated_actor_with_two_sibling_sessions(
    tmp_path,
):
    """Two live siblings still yield the correlating name in the abort message.

    AC1/AC5: with several driven sessions in progress the finish guard's
    failure names the actor whose Key Files cover the offending path, instead of
    ``Concurrent actor evidence: unknown``. Only the ``wl`` boundary is stubbed;
    discovery, ranking and message rendering are the production code.
    """
    repo = git_sandbox.init_repo(tmp_path / "main")
    _write_initialised_store(repo)
    _write_sibling_state(repo, "WL-SIBLING-A")
    _write_sibling_state(repo, "WL-SIBLING-B")
    target = repo / "packages" / "shared.ts"
    target.parent.mkdir()
    target.write_text("export {}\n", encoding="utf-8")
    git_sandbox.commit_all(repo, "seed")
    own = tmp_path / "own-worktree"
    own.mkdir()
    baseline = implement._snapshot_main_checkout(str(repo))
    target.unlink()

    real = implement._describe_concurrent_actor
    runner = _key_files_runner(
        {
            "WL-SIBLING-A": "## Key Files\n- docs/unrelated.md\n",
            "WL-SIBLING-B": "## Key Files\n- packages/shared.ts\n",
        }
    )

    def correlated(repo_root, **kwargs):
        return real(repo_root, wl_runner=runner, **kwargs)

    with patch.object(implement, "_describe_concurrent_actor", correlated):
        guard: dict = {"verifies": [], "verdict": "pass"}
        violations = implement._verify_main_checkout(
            guard,
            baseline,
            repo_root=str(repo),
            worktree_path=str(own),
            own_churn=[],
            expected_dirty=(),
            stage="pre_push",
            work_item_id="WL-SELF",
        )
        actor = guard["verifies"][0]["actor_evidence"]
        message = implement._main_checkout_guard_message(
            str(repo), violations, actor, "pre_push"
        )

    assert "work item WL-SIBLING-B" in actor
    assert "key-file overlap: packages/shared.ts" in actor
    assert "WL-SIBLING-A" not in actor
    assert "Concurrent actor evidence: work item WL-SIBLING-B" in message
    assert "packages/shared.ts [ D]" in message
    assert "these changes belong to another session (work item WL-SIBLING-B" in message
    assert "never restore, stash or discard" in message
    assert "git checkout --" not in message
    assert "git restore" not in message


def test_guard_message_names_the_actor_and_never_advises_discarding():
    """A named actor is carried into the cross-item recovery clause."""
    message = implement._main_checkout_guard_message(
        "/main",
        ["docs/dev/x.md [ M]"],
        "work item WL-OWNER (session 01a2)",
        "pre_push",
    )

    assert "these changes belong to another session (work item WL-OWNER" in message
    assert "Identify the owning pane/work item" in message
    assert "let it commit or finish" in message
    assert "re-run `implement.py finish`" in message
    assert "git checkout --" not in message
    assert "git restore" not in message
    assert "stash" in message  # only the prohibition, never the advice
    assert "never restore, stash or discard them" in message


def test_guard_message_unknown_actor_says_how_to_find_the_owner():
    """``unknown`` attribution still gives a non-destructive owner lookup."""
    message = implement._main_checkout_guard_message(
        "/main",
        ["docs/dev/x.md [ M]"],
        "unknown",
        "pre_push",
    )

    assert "these changes belong to another session" in message
    assert "`.worklog/worktrees/*/.implement_state.json`" in message
    assert "`wl list --status in-progress`" in message
    assert "let it commit or finish" in message
    assert "re-run `implement.py finish`" in message
    assert "never restore, stash or discard them" in message
    assert "git checkout --" not in message
    assert "git restore" not in message


def test_guard_message_keeps_the_existing_contract():
    """The loud-abort contract outside the recovery clause is unchanged."""
    message = implement._main_checkout_guard_message(
        "/main",
        [f"path-{i}.ts [ M]" for i in range(25)],
        "unknown",
        "pre_push",
    )

    assert (
        "Main-checkout mutation detected (pre_push verify): tracked-file "
        "changes in the main checkout at /main were NOT made by this finish "
        "run. Aborting instead of silently committing, fast-forwarding or "
        "pushing them."
        in message
    )
    assert "Offending paths:" in message
    assert "path-19.ts [ M]" in message
    assert "path-20.ts [ M]" not in message
    assert "… and 5 more" in message
    assert "Concurrent actor evidence: unknown" in message


def test_annotate_excluded_churn_notes_appends_unknown_explicitly(tmp_path):
    """The actor second signal is always labelled, ``unknown`` included."""
    repo = git_sandbox.init_repo(tmp_path / "main")
    own = tmp_path / "own-worktree"
    own.mkdir()
    notes = [
        "excluded: concurrently resolved working-tree change in "
        f"{repo}: src/app.ts [ M]"
    ]

    annotated, evidence = implement._annotate_excluded_churn_notes(
        notes, str(repo), str(own), "WL-SELF"
    )

    assert evidence == "unknown"
    assert annotated == [f"{notes[0]} [likely actor: unknown]"]


def test_annotate_excluded_churn_notes_names_the_actor(tmp_path):
    """The second signal names the owner when one is discoverable."""
    repo = git_sandbox.init_repo(tmp_path / "main")
    _write_sibling_state(repo, "WL-SIBLING")
    own = tmp_path / "own-worktree"
    own.mkdir()

    annotated, evidence = implement._annotate_excluded_churn_notes(
        ["excluded: path [ M]"], str(repo), str(own), "WL-SELF"
    )

    assert "work item WL-SIBLING" in evidence
    assert annotated == [f"excluded: path [ M] [likely actor: {evidence}]"]


def test_annotate_excluded_churn_notes_does_not_annotate_twice(tmp_path):
    """A note the outer guard already annotated is passed through unchanged.

    ``run_tests`` annotates its own output (WL-0MWR1P1F3008AH3V), so the finish
    report must adopt that signal instead of appending a second lookup and a
    duplicate label. The bounded actor lookup is therefore not called.
    """
    note = (
        "excluded: concurrently resolved working-tree change in /repo: "
        "docs/dev/x.md [ M] [likely actor: WL-SIBLING]"
    )

    with patch.object(implement, "_main_checkout_actor_evidence") as lookup:
        annotated, evidence = implement._annotate_excluded_churn_notes(
            [note], str(tmp_path), "/tmp/none", ""
        )

    lookup.assert_not_called()
    assert annotated == [note]
    assert evidence == "WL-SIBLING"


# ---------------------------------------------------------------------------
# phase_finish behaviour
# ---------------------------------------------------------------------------


#: Stable full commit hash the fake git resolves every revision to. The
#: verified local-dev fast-forward and the post-push ancestry assertion
#: (SA-0MVPZG7A0000N66U) resolve refs with ``git rev-parse --verify``; a
#: resolvable published commit keeps both paths real instead of tripping the
#: fail-closed assertion (covered separately by
#: ``tests/test_implement_finish_local_dev_verified_sync.py``).
_FAKE_COMMIT = "1" * 40


def _fake_run_cmd(cmd: list[str], *args, **kwargs) -> subprocess.CompletedProcess:
    stdout = f"{_FAKE_COMMIT}\n" if len(cmd) > 1 and cmd[1] == "rev-parse" else ""
    if len(cmd) > 1 and cmd[1] == "merge-base":
        # A freshly-committed feature branch is not yet on origin/dev:
        # the pre-push already-landed check (SA-0MW22SEMV00230O5) must see
        # an unpushed commit and proceed to the push.
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="")
    return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=stdout, stderr="")


def _build_result() -> dict:
    return {"success": True, "stdout": "no build", "stderr": "", "exit_code": 0,
            "skipped": True}


def _tests_result() -> dict:
    return {"success": True, "failures": [], "skipped": False, "tooling": "suite",
            "scope": "changed", "notices": []}


def _cleanup_result() -> dict:
    return {"method": "wl_cleanup_worktree", "terminated": 0, "warning": ""}


@contextlib.contextmanager
def _finish_harness(
    tmp_path,
    *,
    worktree: Path | None = None,
    repo_root: Path | None = None,
    stub_placement_guard: bool = True,
    stub_run_cmd: bool = True,
):
    """Patch every external boundary of ``phase_finish`` (no real git).

    Mirrors ``test_finish_no_diff_status._mocked_phase_finish`` so the two
    files stay consistent; additionally lets callers patch
    ``_snapshot_main_checkout`` by accepting ``extra_patches``.

    The third-party regression tests (SA-0MX0G20JU0073C5Q) drive the *real*
    placement gate and the *real* main-checkout snapshots against a hermetic
    git sandbox, so they need three opt-outs: ``worktree``/``repo_root``
    place the harness in that sandbox, ``stub_placement_guard=False`` leaves
    :func:`implement._worktree_placement_violation` real, and
    ``stub_run_cmd=False`` leaves :func:`implement.run_cmd` (the git plumbing
    every guard reads through) real. Every other boundary stays stubbed, as
    in the neighbouring abort tests.
    """
    worktree_path = Path(worktree) if worktree is not None else tmp_path / "wt"
    worktree_path.mkdir(parents=True, exist_ok=True)
    worktree = str(worktree_path)
    state = implement.ImplementState(
        work_item_id="WL-TEST",
        worktree_path=worktree,
        repo_root=str(repo_root) if repo_root is not None else str(tmp_path / "main"),
        parent_branch="dev",
    )
    update_status = MagicMock()
    store_show = {"workItem": {"status": "completed", "stage": "in_review"}}
    show = MagicMock(return_value=store_show)
    extra: dict = {}

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(implement, "_discover_worktree", return_value=worktree)
        )
        stack.enter_context(patch.object(implement, "read_state", return_value=state))
        if stub_placement_guard:
            stack.enter_context(
                patch.object(
                    implement, "_worktree_placement_violation", return_value=None
                )
            )
        run_build = MagicMock(return_value=_build_result())
        stack.enter_context(patch.object(implement, "run_build", run_build))
        # ``phase_finish`` runs its gate against the would-be-commit tree
        # (``run_gate_suite``, SA-0MVQHVGFR006W8LG) and stages the change set
        # in the real index through ``stage_tested_tree`` once green. Both act
        # on a real git repository; this harness drives ``phase_finish`` from a
        # bare temp directory, so both boundaries are stubbed green (the gate's
        # own behaviour is covered by ``test_finish_gate_*.py``).
        run_gate_suite = MagicMock(return_value=(
            _tests_result(),
            {
                "tree": "abc1234",
                "scope": "changed",
                "cached": False,
                "index_unchanged": True,
            },
        ))
        stack.enter_context(patch.object(implement, "run_gate_suite", run_gate_suite))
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
        stack.enter_context(patch.object(implement, "run_tests", return_value=_tests_result()))
        git_commit = MagicMock(return_value=True)
        stack.enter_context(patch.object(implement, "git_commit", git_commit))
        stack.enter_context(
            patch.object(implement, "git_get_commit_hash", return_value="abc1234")
        )
        git_push_to_dev = MagicMock(return_value=True)
        stack.enter_context(patch.object(implement, "git_push_to_dev", git_push_to_dev))
        # The post-push ancestry assertion (Step 6a) resolves against the
        # stubbed main checkout; model a published commit so the terminal
        # path is exercised (the assertion's own fail-closed behaviour has
        # dedicated coverage in test_implement_finish_local_dev_verified_sync.py,
        # SA-0MVPZG7A0000N66U).
        stack.enter_context(
            patch.object(
                implement,
                "_assert_commit_on_origin_dev",
                return_value={
                    "verified": True,
                    "resolved_commit": _FAKE_COMMIT,
                    "target": "refs/remotes/origin/dev",
                    "target_tip": _FAKE_COMMIT,
                },
            )
        )
        # The push subject is the synthetic hash ``abc1234`` in this harness, so
        # the worktree-holding guard (SA-0MVUTXJ4300301ZN) is stubbed like the
        # push itself; it has dedicated coverage in
        # ``skill/implement/tests/test_implement_push_from_worktree.py``.
        stack.enter_context(patch.object(implement, "_assert_push_subject"))
        if stub_run_cmd:
            stack.enter_context(
                patch.object(implement, "run_cmd", side_effect=_fake_run_cmd)
            )
        stack.enter_context(patch.object(implement, "_record_finish_own_churn", return_value=[]))
        stack.enter_context(
            patch.object(
                implement, "cleanup_worktree_processes", return_value=_cleanup_result()
            )
        )
        stack.enter_context(patch.object(implement, "remove_state"))
        stack.enter_context(patch.object(implement, "_remove_worktree", return_value=True))
        stack.enter_context(
            patch.object(
                implement,
                "_sync_parent_branch",
                return_value={"method": "skipped", "success": True},
            )
        )
        wl_add_comment = MagicMock(return_value=True)
        stack.enter_context(patch.object(implement, "wl_add_comment", wl_add_comment))
        stack.enter_context(patch.object(implement, "_surface_postfix_prose"))
        stack.enter_context(
            patch.object(implement.StatusLifecycle, "update_status", update_status)
        )
        stack.enter_context(patch.object(implement.StatusLifecycle, "show", show))
        yield {
            "update_status": update_status,
            "wl_add_comment": wl_add_comment,
            "run_build": run_build,
            "run_gate_suite": run_gate_suite,
            "git_commit": git_commit,
            "git_push_to_dev": git_push_to_dev,
            "extra": extra,
            "stack": stack,
        }


def _snapshots(statuses: list[dict[str, str]]):
    """A ``_snapshot_main_checkout`` fake returning scripted status maps."""
    calls = {"n": 0}

    def fake(repo_root: str) -> dict:
        status = statuses[min(calls["n"], len(statuses) - 1)]
        calls["n"] += 1
        return {"taken_at": f"T{calls['n']}", "status": status}

    return fake


def test_finish_aborts_on_foreign_deletion_naming_path(tmp_path):
    """A foreign main-checkout deletion aborts finish with the path named.

    The work item is left ``open`` (never ``completed``/``in_review``), the
    abort message carries the offending path and a recovery command, and the
    guard step reports the failure verdict.
    """
    with _finish_harness(tmp_path) as mocks:
        fake = _snapshots([
            {},  # baseline (run start)
            {"packages/shared/src/database.ts": " D"},  # pre-push verify
            {"packages/shared/src/database.ts": " D"},  # pre-removal verify
        ])
        with patch.object(implement, "_snapshot_main_checkout", side_effect=fake):
            report = implement.phase_finish("WL-TEST", json_output=True, no_refactor=True)

    assert report["success"] is False
    assert "packages/shared/src/database.ts" in report["message"]
    assert "never restore, stash or discard" in report["message"]
    assert "git checkout --" not in report["message"]
    assert "unknown" in report["message"] or "actor" in report["message"]

    # The item is released to open — the LAST status write is ``open``; a
    # guard abort never leaves the item completed/in_review. (An earlier
    # ``completed`` write here is the harness's fake ``__exit__`` restore of
    # the terminal store_show fixture, not a terminal transition: in a real
    # run finish claims the item to in_progress first.)
    last = mocks["update_status"].call_args_list[-1]
    assert last.args[1] == "open"

    # Observability: the guard step records verify times and the verdict.
    guard = report["steps"]["main_checkout_guard"]
    assert guard["verdict"] == "fail"
    stages = [v["stage"] for v in guard["verifies"]]
    assert "pre_push" in stages
    assert guard["snapshot_at"]  # snapshot time recorded
    failing = [v for v in guard["verifies"] if v["verdict"] == "fail"]
    assert failing and failing[0]["offending"] == ["packages/shared/src/database.ts [ D]"]


def test_finish_own_fast_forward_churn_does_not_abort(tmp_path):
    """Finish's post-push fast-forward churn is classified as expected.

    The local-``dev`` advance now runs only **after** the push reports
    success (WL-0MWFKDH78002T2CR AC1), so the pre-push guard verify sees a
    clean checkout; the pre-worktree-removal verify sees the post-push
    advance's churn, attributed to finish via ``own_churn`` so it is never
    misreported as a foreign mutation.
    """
    with _finish_harness(tmp_path) as mocks:
        fake = _snapshots([
            {},  # baseline
            {},  # pre-push (no advance yet — the fix)
            {"docs/dev/implement-skill-reference.md": " M"},  # pre-removal (post-push ff churn)
        ])
        with (
            patch.object(implement, "_snapshot_main_checkout", side_effect=fake),
            patch.object(
                implement,
                "_record_finish_own_churn",
                return_value=["docs/dev/implement-skill-reference.md"],
            ),
        ):
            report = implement.phase_finish(
                "WL-TEST", json_output=True, no_refactor=True
            )

    assert report["success"] is True, report["message"]
    guard = report["steps"]["main_checkout_guard"]
    assert guard["verdict"] == "pass"
    assert guard["own_churn"] == ["docs/dev/implement-skill-reference.md"]
    terminal = [
        c for c in mocks["update_status"].call_args_list
        if c.kwargs.get("status") == "completed"
    ]
    assert terminal, "a clean finish must reach the terminal transition"


def test_finish_never_advances_local_dev_pre_push(tmp_path):
    """AC1: the pre-push guard verify never sees finish's own churn.

    A pre-existing foreign dirty path still aborts pre-push: with no advance
    to attribute, nothing can excuse a main-checkout mutation, and the item
    is released to open instead of silently finishing.
    """
    with _finish_harness(tmp_path):
        fake = _snapshots([
            {},  # baseline
            {"docs/dev/implement-skill-reference.md": " M"},  # pre-push foreign dirt
            {"docs/dev/implement-skill-reference.md": " M"},
        ])
        with patch.object(implement, "_snapshot_main_checkout", side_effect=fake):
            report = implement.phase_finish(
                "WL-TEST", json_output=True, no_refactor=True
            )

    assert report["success"] is False, report["message"]
    guard = report["steps"]["main_checkout_guard"]
    assert guard["verdict"] == "fail"
    failing = [v for v in guard["verifies"] if v["verdict"] == "fail"]
    assert failing and failing[0]["stage"] == "pre_push", guard


def test_finish_clean_run_reports_guard_step(tmp_path):
    """A clean finish records snapshot/verify times and a pass verdict."""
    with _finish_harness(tmp_path):
        fake = _snapshots([{}, {}, {}])
        with patch.object(implement, "_snapshot_main_checkout", side_effect=fake):
            report = implement.phase_finish("WL-TEST", json_output=True, no_refactor=True)

    assert report["success"] is True, report["message"]
    guard = report["steps"]["main_checkout_guard"]
    assert guard["verdict"] == "pass"
    assert guard["snapshot_at"]
    assert [v["stage"] for v in guard["verifies"]] == ["pre_push", "pre_worktree_removal"]
    assert all(v["verdict"] == "pass" for v in guard["verifies"])


def test_finish_surfaces_excluded_foreign_churn(tmp_path, caplog):
    """AC1: a green gate still reports the excluded foreign churn and its owner.

    The excluded paths never fail the finish, but they must reach the JSON
    report and the log, labelled with the discoverable actor rather than
    implied as damage caused by this run (WL-0MWR1P1F3008AH3V).
    """
    note = (
        "excluded: concurrently resolved working-tree change in /main: "
        "docs/dev/x.md [ M]"
    )
    tests = {**_tests_result(), "live_repo_excluded": [note]}
    actor = "work item WL-SIBLING (claimed by agent)"

    with _finish_harness(tmp_path), patch.object(
        implement,
        "run_gate_suite",
        return_value=(
            tests,
            {
                "tree": "abc1234",
                "scope": "changed",
                "cached": False,
                "index_unchanged": True,
            },
        ),
    ), patch.object(
        implement, "_main_checkout_actor_evidence", return_value=actor
    ), patch.object(
        implement, "_snapshot_main_checkout", side_effect=_snapshots([{}, {}, {}])
    ):
        caplog.set_level("INFO", logger="implement.scripts.implement")
        report = implement.phase_finish(
            "WL-TEST", json_output=True, no_refactor=True
        )

    assert report["success"] is True, report["message"]
    assert report["live_repo_excluded"] == [f"{note} [likely actor: {actor}]"]
    assert report["live_repo_actor_evidence"] == actor
    assert "Live-repo guard note" in caplog.text
    assert actor in caplog.text


def test_finish_abort_before_worktree_removal_leaves_item_open(tmp_path):
    """A deletion appearing only before worktree removal also aborts loudly."""
    with _finish_harness(tmp_path) as mocks:
        fake = _snapshots([
            {},  # baseline
            {},  # pre-push: clean
            {"src/gone.ts": " D"},  # pre-removal: foreign deletion
        ])
        with patch.object(implement, "_snapshot_main_checkout", side_effect=fake):
            report = implement.phase_finish("WL-TEST", json_output=True, no_refactor=True)

    assert report["success"] is False
    assert "src/gone.ts" in report["message"]
    stages = [v["stage"] for v in report["steps"]["main_checkout_guard"]["verifies"]]
    assert stages == ["pre_push", "pre_worktree_removal"]
    guard = report["steps"]["main_checkout_guard"]
    pre_removal = [v for v in guard["verifies"] if v["stage"] == "pre_worktree_removal"]
    assert pre_removal and pre_removal[0]["verdict"] == "fail"
    assert mocks["update_status"].call_args_list[-1].args[1] == "open"


# ---------------------------------------------------------------------------
# Failure-path verify points (SA-0MVXVBYG00075CIQ — test-first slice)
# ---------------------------------------------------------------------------
#
# The guard snapshots the main checkout at Step 0.75 but originally verified
# only at ``pre_push`` and ``pre_worktree_removal``. Every pre-push abort
# (build failure, gate failure in JSON mode, retries exhausted, interactive
# user abort) returned before either point, so ``verifies`` stayed ``[]`` and
# foreign deletions in the main checkout went unreported (2026-10-31: 37
# deletions, ``verifies: []``). The sibling item SA-0MVXVBYXI000QMXM wires one
# verify into each of those paths; the tests below pin that contract.

#: The failing-stage label each abort path records in ``guard["verifies"]``
#: (the wiring sibling's contract). Pinned so a report consumer can tell a
#: failure-path verify from the two push-path stages.
_FAILURE_VERIFY_STAGE = {
    "build_failure": "build_failure",
    "gate_json": "gate_failure",
    "gate_retries": "gate_failure",
    "user_abort": "user_abort",
}

#: The two verify stages that already existed before the failure-path wiring.
_PUSH_PATH_STAGES = ("pre_push", "pre_worktree_removal")

#: Statuses that mean the item was advanced instead of released.
_TERMINAL_STATUSES = {"completed", "in_review", "done"}

#: A foreign deletion in the main checkout — the 2026-10-31 defect class.
_FOREIGN_DELETION = "packages/shared/src/database.ts"


def _failing_gate_result() -> dict:
    """A parsed gate failure (a genuine test failure, not infrastructure)."""
    return {
        "success": False,
        "failures": ["tests/test_thing.py::test_thing - AssertionError: boom"],
        "skipped": False,
        "tooling": "pytest",
        "scope": "changed",
        "notices": [],
        "notice_codes": [],
    }


def _failed_build_result() -> dict:
    return {
        "success": False,
        "stdout": "",
        "stderr": "src/index.ts(3,1): error TS2304: Cannot find name 'x'.",
        "exit_code": 2,
        "skipped": False,
    }


def _comment_bodies(mocks) -> list[str]:
    """Bodies of every ``wl_add_comment`` call, in call order."""
    return [
        call.args[1]
        for call in mocks["wl_add_comment"].call_args_list
        if len(call.args) >= 2
    ]


def _guard_abort_comments(mocks) -> list[str]:
    """The main-checkout guard abort comments posted so far."""
    return [b for b in _comment_bodies(mocks) if "Main-checkout mutation detected" in b]


def _assert_released_to_open(mocks, *, expect_status_write: bool = True) -> None:
    """The abort path never advances the item and releases it to ``open``.

    No abort path may leave the item ``completed``/``in_review``; the last
    status write must be ``open``. The JSON-mode gate early return is the one
    nuance about *who* writes it: it hands the reset to the orchestrating
    agent loop (it writes no status itself), so that path asserts the weaker —
    still fail-honest — "never advanced to a terminal status".
    """
    writes = [
        call.args[1]
        for call in mocks["update_status"].call_args_list
        if len(call.args) >= 2
    ]
    assert not [w for w in writes if w in _TERMINAL_STATUSES], writes
    if expect_status_write:
        assert writes, "the abort path must release the work item"
    if writes:
        assert writes[-1] == "open", writes


def _failure_verify(report) -> dict:
    """The failure-path verify entry (the last one, excluding push-path stages)."""
    verifies = report["steps"]["main_checkout_guard"]["verifies"]
    assert verifies, "the failure path recorded no main-checkout verify at all"
    failure_entries = [v for v in verifies if v["stage"] not in _PUSH_PATH_STAGES]
    assert failure_entries, (
        "no failure-path verify entry; recorded stages: "
        f"{[v['stage'] for v in verifies]}"
    )
    return failure_entries[-1]


def _run_failure_path(tmp_path, *, kind: str, snapshots: list[dict[str, str]]):
    """Drive one pre-push abort path through the real ``phase_finish``.

    ``kind`` selects the abort: ``build_failure`` (Step 2), ``gate_json``
    (Step 3 JSON-mode early return), ``gate_retries`` ("Tests failed after N
    retries") or ``user_abort`` (the interactive ``abort`` choice).
    ``snapshots`` scripts ``_snapshot_main_checkout``: the baseline snapshot
    first, then the failure-path verify (the fake repeats the last map).

    Only the abort input is scripted — the guard, the report shape, the status
    transition and the comments are production code.
    """
    failing_gate = (_failing_gate_result(), {"available": True, "tree": "failed"})
    with _finish_harness(tmp_path) as mocks, contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(
                implement,
                "_snapshot_main_checkout",
                side_effect=_snapshots(snapshots),
            )
        )
        if kind == "build_failure":
            stack.enter_context(
                patch.object(
                    implement, "run_build", return_value=_failed_build_result()
                )
            )
        elif kind in {"gate_json", "gate_retries", "user_abort"}:
            stack.enter_context(
                patch.object(implement, "run_gate_suite", return_value=failing_gate)
            )
        else:  # pragma: no cover - guard against a typo'd test
            raise AssertionError(f"unknown failure path: {kind}")
        if kind == "gate_retries":
            stack.enter_context(patch("builtins.input", return_value=""))
        elif kind == "user_abort":
            stack.enter_context(patch("builtins.input", return_value="abort"))
        report = implement.phase_finish(
            "WL-TEST",
            json_output=(kind == "gate_json"),
            no_refactor=True,
            max_retry=1 if kind == "gate_retries" else implement.DEFAULT_MAX_RETRY,
        )
    return report, mocks


def test_each_pre_push_abort_path_returns_a_failure_report(tmp_path):
    """Harness canary: every abort path really is reached (unmarked companion).

    Green before and after the failure-path wiring. If it ever fails, a
    marked test below is failing for the wrong reason (the harness never
    reached the abort), not because the guard verify is absent.
    """
    # Every abort except the JSON-mode gate posts its own failure comment; the
    # JSON mode hands the failure back in the report instead (the agent loop
    # drives the fix-and-re-run externally), so it is asserted on
    # ``report["message"]``/``report["test_phase"]``.
    expected_failure_comment = {
        "build_failure": "Build failed during finish phase",
        "gate_retries": "Tests failed after 1 retries",
        "user_abort": "Aborted by user during test fix loop",
    }
    for kind, fragment in expected_failure_comment.items():
        report, mocks = _run_failure_path(
            tmp_path / kind, kind=kind, snapshots=[{}, {}]
        )
        assert report["success"] is False, (kind, report.get("message"))
        bodies = _comment_bodies(mocks)
        assert any(fragment in body for body in bodies), (kind, bodies)
        _assert_released_to_open(mocks)

    report, mocks = _run_failure_path(
        tmp_path / "gate_json", kind="gate_json", snapshots=[{}, {}]
    )
    assert report["success"] is False
    assert report["message"].startswith("Test run 1/")
    assert report["test_phase"]["reason"] == "test_failure"
    assert _comment_bodies(mocks) == []
    _assert_released_to_open(mocks, expect_status_write=False)


def test_gate_json_abort_verifies_main_checkout(tmp_path):
    """Gate failure in JSON mode still verifies and reports a foreign deletion."""
    report, mocks = _run_failure_path(
        tmp_path, kind="gate_json", snapshots=[{}, {_FOREIGN_DELETION: " D"}]
    )

    assert report["success"] is False
    entry = _failure_verify(report)
    assert entry["stage"] == _FAILURE_VERIFY_STAGE["gate_json"]
    assert entry["verdict"] == "fail"
    assert entry["offending"] == [f"{_FOREIGN_DELETION} [ D]"]
    assert report["steps"]["main_checkout_guard"]["verdict"] == "fail"

    guard_comments = _guard_abort_comments(mocks)
    assert guard_comments, _comment_bodies(mocks)
    assert any(
        _FOREIGN_DELETION in body
        and "never restore, stash or discard" in body
        and "Concurrent actor evidence:" in body
        for body in guard_comments
    ), guard_comments
    # The JSON mode reports the gate failure in the report rather than a
    # comment; adding the guard comment must not swallow that report.
    assert report["message"].startswith("Test run 1/")
    _assert_released_to_open(mocks, expect_status_write=False)


def test_gate_retries_exhausted_verifies_main_checkout(tmp_path):
    """The "Tests failed after N retries" exit still verifies the main checkout."""
    report, mocks = _run_failure_path(
        tmp_path, kind="gate_retries", snapshots=[{}, {_FOREIGN_DELETION: " D"}]
    )

    assert report["success"] is False
    entry = _failure_verify(report)
    assert entry["stage"] == _FAILURE_VERIFY_STAGE["gate_retries"]
    assert entry["verdict"] == "fail"
    assert entry["offending"] == [f"{_FOREIGN_DELETION} [ D]"]
    assert report["steps"]["main_checkout_guard"]["verdict"] == "fail"

    guard_comments = _guard_abort_comments(mocks)
    assert guard_comments, _comment_bodies(mocks)
    assert any(
        _FOREIGN_DELETION in body
        and "never restore, stash or discard" in body
        and "Concurrent actor evidence:" in body
        for body in guard_comments
    ), guard_comments
    assert any(
        "Tests failed after 1 retries" in body for body in _comment_bodies(mocks)
    ), "the pre-existing retries-exhausted comment must still be posted"
    _assert_released_to_open(mocks)


def test_build_failure_verifies_main_checkout(tmp_path):
    """A Step-2 build failure still verifies the main checkout."""
    report, mocks = _run_failure_path(
        tmp_path, kind="build_failure", snapshots=[{}, {_FOREIGN_DELETION: " D"}]
    )

    assert report["success"] is False
    entry = _failure_verify(report)
    assert entry["stage"] == _FAILURE_VERIFY_STAGE["build_failure"]
    assert entry["verdict"] == "fail"
    assert entry["offending"] == [f"{_FOREIGN_DELETION} [ D]"]
    assert report["steps"]["main_checkout_guard"]["verdict"] == "fail"

    guard_comments = _guard_abort_comments(mocks)
    assert guard_comments, _comment_bodies(mocks)
    assert any(
        _FOREIGN_DELETION in body
        and "never restore, stash or discard" in body
        and "Concurrent actor evidence:" in body
        for body in guard_comments
    ), guard_comments
    assert any(
        "Build failed during finish phase" in body for body in _comment_bodies(mocks)
    ), "the pre-existing build failure comment must still be posted"
    _assert_released_to_open(mocks)


def test_user_abort_verifies_main_checkout(tmp_path):
    """The interactive fix-loop ``abort`` still verifies the main checkout."""
    report, mocks = _run_failure_path(
        tmp_path, kind="user_abort", snapshots=[{}, {_FOREIGN_DELETION: " D"}]
    )

    assert report["success"] is False
    entry = _failure_verify(report)
    assert entry["stage"] == _FAILURE_VERIFY_STAGE["user_abort"]
    assert entry["verdict"] == "fail"
    assert entry["offending"] == [f"{_FOREIGN_DELETION} [ D]"]
    assert report["steps"]["main_checkout_guard"]["verdict"] == "fail"

    guard_comments = _guard_abort_comments(mocks)
    assert guard_comments, _comment_bodies(mocks)
    assert any(
        _FOREIGN_DELETION in body
        and "never restore, stash or discard" in body
        and "Concurrent actor evidence:" in body
        for body in guard_comments
    ), guard_comments
    assert any(
        "Aborted by user during test fix loop" in body
        for body in _comment_bodies(mocks)
    ), "the pre-existing user-abort comment must still be posted"
    _assert_released_to_open(mocks)


def test_clean_gate_abort_records_passing_failure_verify(tmp_path):
    """A clean abort records a *passing* failure-path verify and no abort.

    The SA-0MUIJAHXS003M7BG false-positive class must not regress: adding
    verify points to failure paths may not turn benign churn (or no churn at
    all) into a main-checkout abort. The item is still released to ``open``
    by the pre-existing failure handling.
    """
    report, mocks = _run_failure_path(tmp_path, kind="gate_json", snapshots=[{}, {}])

    assert report["success"] is False
    entry = _failure_verify(report)
    assert entry["stage"] == _FAILURE_VERIFY_STAGE["gate_json"]
    assert entry["verdict"] == "pass"
    assert "offending" not in entry
    assert report["steps"]["main_checkout_guard"]["verdict"] == "pass"
    assert _guard_abort_comments(mocks) == []
    assert report["message"].startswith("Test run 1/")
    _assert_released_to_open(mocks, expect_status_write=False)


# ---------------------------------------------------------------------------
# Third-party dirty main checkout (SA-0MX0G20JU0073C5Q — regression tests)
# ---------------------------------------------------------------------------
#
# ``finish`` must never sweep another session's uncommitted work into this
# item's commit, fast-forward or push. Two abort layers are pinned here, both
# against real, hermetic git repositories (a main checkout, ``origin`` and the
# finishing worktree):
#
# * the Step-0.5 **placement gate** refuses main-checkout dirt that appeared
#   since the finishing item's session baseline *before* the build, so no
#   commit can be created;
# * the Step-5b **main-checkout guard** refuses a mutation that lands *while*
#   finish runs (the 2026-11-28 incident shape) before the push.
#
# In both cases the third party's tracked file is left byte-for-byte
# untouched: the guard aborts loudly and never reverts, stashes or commits
# another actor's work. Two live sibling sessions (their
# ``.implement_state.json`` present) model the parallel driven sessions of the
# incident; the tests do not assert *which* sibling is named — disambiguating
# multi-candidate attribution is the sibling item SA-0MX0G2M2J006XYQV's
# contract, and attribution never changes the verdict.

THIRD_PARTY_WORK_ITEM = "WL-TEST"  # the finishing item the harness drives
_THIRD_PARTY_CLEAN = "export const x = 1;\n"
_THIRD_PARTY_DIRTY = "export const x = 2; // written by a sibling session\n"


def _third_party_sandbox(tmp_path: Path) -> dict:
    """Hermetic ``origin``/``dev``/worktree sandbox for the regression tests.

    The finishing worktree (``wl-WL-TEST``) holds **uncommitted** work, so a
    finish run that failed to abort would create a commit; the main checkout
    starts clean and its session baseline is recorded here — exactly as
    ``implement.py start`` records it before a session writes.
    """
    remote = git_sandbox.init_bare_remote(tmp_path / "origin.git")
    main = git_sandbox.init_repo(tmp_path / "main", default_branch="dev")
    (main / "src").mkdir()
    (main / "src" / "app.ts").write_text(_THIRD_PARTY_CLEAN, encoding="utf-8")
    (main / ".gitignore").write_text(".worklog/\n.pi/\n", encoding="utf-8")
    git_sandbox.commit_all(main, "base commit")
    git_sandbox.add_remote(main, "origin", str(remote))
    git_sandbox.run_git(main, ["push", "-q", "origin", "dev"], check=True)
    git_sandbox.run_git(
        remote, ["symbolic-ref", "HEAD", "refs/heads/dev"], check=True
    )

    branch = f"wl-{THIRD_PARTY_WORK_ITEM}"
    wt = git_sandbox.add_worktree(
        main, tmp_path / branch, branch, base="dev"
    )
    (wt / "tests").mkdir()
    (wt / "tests" / "child-work.txt").write_text(
        "child work\n", encoding="utf-8"
    )

    baseline = implement.record_session_baseline(
        main, wt, THIRD_PARTY_WORK_ITEM, "dev"
    )
    assert baseline is not None, "the finishing item's session baseline must record"
    return {"remote": remote, "main": main, "wt": wt, "branch": branch}


def _two_live_sibling_sessions(main: Path) -> list[Path]:
    """Two live sibling sessions: their state files are present in the store."""
    return [
        _write_sibling_state(main, "WL-SIBLING-A"),
        _write_sibling_state(main, "WL-SIBLING-B"),
    ]


def _git_stdout(repo: Path, *args: str) -> str:
    """Run a read-only git query and return its stripped stdout."""
    return git_sandbox.run_git(repo, list(args), check=True).stdout.strip()


def _write_third_party_change(main: Path) -> Path:
    """Modify the main checkout's tracked file — work belonging to neither."""
    target = main / "src" / "app.ts"
    target.write_text(_THIRD_PARTY_DIRTY, encoding="utf-8")
    return target


def _assert_third_party_work_untouched(
    main: Path, target: Path, *, expected_bytes: bytes
) -> None:
    """The offending file is byte-for-byte intact; nothing was reset/stashed.

    The guard may only *abort loudly*: reverting, stashing or committing
    another actor's uncommitted work would destroy a concurrent session's
    work (the parent constraint).
    """
    assert target.read_bytes() == expected_bytes
    status = git_sandbox.run_git(main, ["status", "--porcelain=v1"]).stdout
    assert "src/app.ts" in status, status
    assert _git_stdout(main, "stash", "list") == ""
    # The main checkout's own branch never moved: the third party's tracked
    # modification was never committed by this run.
    assert _git_stdout(main, "diff", "--name-only", "HEAD") == "src/app.ts"


def _assert_never_pushed(
    sandbox: dict, mocks, *, dev_before: str, origin_before: str
) -> None:
    """`dev` was not fast-forwarded and `origin` was not pushed."""
    assert mocks["git_push_to_dev"].call_count == 0
    assert _git_stdout(sandbox["main"], "rev-parse", "refs/heads/dev") == dev_before
    assert (
        _git_stdout(sandbox["remote"], "rev-parse", "refs/heads/dev")
        == origin_before
    )


def test_finish_refuses_third_party_dirty_main_checkout_before_commit(
    tmp_path: Path, monkeypatch
):
    """AC1/AC4/AC5: a third party's dirty main checkout aborts *before* commit.

    Characterisation of the landed behaviour: the Step-0.5 placement gate sees
    a main-checkout path that changed since the finishing item's session
    baseline and refuses before the build, so this item's finish can create no
    commit, cannot fast-forward local ``dev`` and cannot push ``origin``. No
    stubbed boundary is reached, which is asserted directly rather than
    inferred from the report.
    """
    sandbox = _third_party_sandbox(tmp_path)
    main, wt = sandbox["main"], sandbox["wt"]
    _two_live_sibling_sessions(main)
    target = _write_third_party_change(main)
    before_bytes = target.read_bytes()
    before_status = git_sandbox.run_git(main, ["status", "--porcelain=v1"]).stdout
    before_worktree_commits = _git_stdout(wt, "rev-list", "--count", "HEAD")
    dev_before = _git_stdout(main, "rev-parse", "refs/heads/dev")
    origin_before = _git_stdout(sandbox["remote"], "rev-parse", "refs/heads/dev")

    # ``phase_finish`` resolves the main checkout from the process cwd (its
    # placement gate takes no ``repo_root``); the finishing session's cwd is
    # its own worktree.
    monkeypatch.chdir(wt)
    with _finish_harness(
        tmp_path,
        worktree=wt,
        repo_root=main,
        stub_placement_guard=False,
        stub_run_cmd=False,
    ) as mocks:
        report = implement.phase_finish(
            THIRD_PARTY_WORK_ITEM, json_output=True, no_refactor=True
        )

    assert report["success"] is False, report["message"]
    assert report["worktree_enforcement"] is True
    assert report["steps"]["worktree_placement"] == {
        "success": False,
        "reason": "placement_violation",
    }
    # AC3: the abort names the offending main-checkout path (absolute form,
    # with the repo-relative suffix recognisable).
    assert "src/app.ts" in report["message"], report["message"]
    assert str(main) in report["message"], report["message"]

    # AC4: nothing was committed anywhere — the build/gate/commit/push
    # boundaries were never reached.
    assert mocks["run_build"].call_count == 0
    assert mocks["run_gate_suite"].call_count == 0
    assert mocks["git_commit"].call_count == 0
    assert _git_stdout(wt, "rev-list", "--count", "HEAD") == before_worktree_commits
    _assert_never_pushed(
        sandbox, mocks, dev_before=dev_before, origin_before=origin_before
    )
    # AC5: the third party's work is untouched, still dirty and unstashed.
    _assert_third_party_work_untouched(main, target, expected_bytes=before_bytes)
    assert (
        git_sandbox.run_git(main, ["status", "--porcelain=v1"]).stdout
        == before_status
    )
    # Both sibling sessions survive; the guard touched neither.
    for sibling in (
        main / ".worklog" / "worktrees" / "wl-WL-SIBLING-A",
        main / ".worklog" / "worktrees" / "wl-WL-SIBLING-B",
    ):
        assert (sibling / implement.STATE_FILE_NAME).exists(), sibling

    _assert_released_to_open(mocks)
    assert _guard_abort_comments(mocks) == []


def test_third_party_mutation_during_finish_aborts_pre_push_without_pushing(
    tmp_path: Path, monkeypatch
):
    """AC1/AC3: a concurrent write during the run aborts at the pre-push guard.

    The 2026-11-28 incident shape: the sibling session writes the main
    checkout while this item's gate runs, so the write is invisible to the
    Step-0.5 placement gate but caught by the Step-5b main-checkout guard. The
    guard aborts loudly naming the path, and the third party's file, local
    ``dev`` and ``origin`` are all left untouched. Characterisation, not a
    desired-change test: this item's own commit already exists by then, so
    the pinned promise is that it is never *pushed* onto foreign work.
    """
    sandbox = _third_party_sandbox(tmp_path)
    main, wt = sandbox["main"], sandbox["wt"]
    _two_live_sibling_sessions(main)
    target = main / "src" / "app.ts"
    before_bytes = target.read_bytes()
    dev_before = _git_stdout(main, "rev-parse", "refs/heads/dev")
    origin_before = _git_stdout(sandbox["remote"], "rev-parse", "refs/heads/dev")

    def gate_runs_while_a_sibling_writes(*_args, **_kwargs):
        """The concurrent session's write lands mid-run, during the gate."""
        _write_third_party_change(main)
        return (
            _tests_result(),
            {
                "tree": "abc1234",
                "scope": "changed",
                "cached": False,
                "index_unchanged": True,
            },
        )

    monkeypatch.chdir(wt)
    with _finish_harness(
        tmp_path,
        worktree=wt,
        repo_root=main,
        stub_placement_guard=False,
        stub_run_cmd=False,
    ) as mocks, patch.object(
        implement, "run_gate_suite", side_effect=gate_runs_while_a_sibling_writes
    ):
        report = implement.phase_finish(
            THIRD_PARTY_WORK_ITEM, json_output=True, no_refactor=True
        )

    assert report["success"] is False, report["message"]
    # AC3: the main-checkout-mutation failure names the offending path.
    assert "Main-checkout mutation detected (pre_push verify)" in report["message"]
    assert "src/app.ts" in report["message"], report["message"]
    guard = report["steps"]["main_checkout_guard"]
    assert guard["verdict"] == "fail"
    failing = [v for v in guard["verifies"] if v["verdict"] == "fail"]
    assert failing and failing[0]["stage"] == "pre_push"
    assert failing[0]["offending"] == ["src/app.ts [ M]"]

    # AC4: the push and the local-``dev`` advance are never reached.
    _assert_never_pushed(
        sandbox, mocks, dev_before=dev_before, origin_before=origin_before
    )
    # AC5: the concurrent write is left byte-for-byte untouched.
    _assert_third_party_work_untouched(
        main, target, expected_bytes=_THIRD_PARTY_DIRTY.encode("utf-8")
    )
    assert target.read_bytes() != before_bytes  # it was never reverted
    _assert_released_to_open(mocks)
    guard_comments = _guard_abort_comments(mocks)
    assert any("src/app.ts" in body for body in guard_comments), guard_comments
