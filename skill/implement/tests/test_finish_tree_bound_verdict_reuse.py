"""Regression: the tree-bound verdict reuse invariant across finish consumers.

Covers parent AC 3 (SA-0MXWIFNKI009T7OP): the finish gate, the dev-push
pre-push hook and the post-push verification consume **one** tree-keyed
full-suite verdict for an unchanged tree, with zero additional suite
executions. The failed-push/rebase sequence is also covered: a rebase rewrites
the tree, so the tree key misses and reuse is granted only when the recorded
change-set proof and the base-ancestry/incoming-commit proof hold. An unproven
change-set reuse is refused (``change_set_reuse_refusal`` /
``incoming_not_verified`` stay fail-closed) and a different-tree miss really
executes the suite again instead of serving the stale verdict.

Why this module exists
----------------------
The individual pieces were pinned separately: one suite execution per finish
(``test_finish_single_suite_execution.py``), cross-consumer tree-key hits
(``tests/test_pre_push_gate_reuse.py``) and post-push verification reading the
tree key (``test_post_push_verification_tree.py``). This module composes the
real production consumers in one hermetic repository and asserts the end-to-end
invariant: one execution counted across gate → hook → post-push verification.

Hermetic by construction: a throwaway git repository from
``skill/shared/git_sandbox.py``, a fake suite command (``rt._run_cmd``) that
records every execution, and the real ``implement.run_gate_suite`` /
``resolve_prelock_full_suite_verdict`` / ``run_tests.main --gate-commit`` /
``_resolve_post_push_verification`` and real per-repo test cache. No network,
no wall-clock sleeps and no ambient worklog state.
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _path in (str(REPO_ROOT), str(REPO_ROOT / "skill")):
    if _path not in sys.path:
        sys.path.append(_path)

import test_cache as tc
from shared import git_sandbox as gs

import test.scripts.run_tests as rt
from skill.implement.scripts import implement

#: What a green fake suite invocation reports.
SUMMARY_OUTPUT = "1 passed in 0.01s\n"


def _git(repo: Path, *args: str) -> str:
    """Run git in *repo* and return stripped stdout."""
    return gs.run_git(repo, list(args), check=True).stdout.strip()


def _rev(repo: Path, ref: str) -> str:
    """Full commit sha for *ref* in *repo*."""
    return _git(repo, "rev-parse", ref)


def _tree_of(repo: Path, commit: str) -> str:
    """Tree sha of *commit* in *repo*."""
    return _git(repo, "rev-parse", f"{commit}^{{tree}}")


@pytest.fixture
def finish_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """A hermetic dev/feature repository with a recording fake suite runner.

    ``dev`` (and ``origin/dev``) point at the base commit; ``feature`` adds a
    content change to ``file.txt`` and carries a pytest-style suite so both the
    finish-side resolution and the pre-push gate resolve the same real
    full-suite command.
    """
    repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    (repo / "file.txt").write_text("one\n", encoding="utf-8")
    base = gs.commit_all(repo, "base commit")
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "file.txt").write_text("two\n", encoding="utf-8")
    feature = gs.commit_all(repo, "feature change")
    _git(repo, "update-ref", "refs/remotes/origin/dev", base)

    monkeypatch.setattr(rt, "REPO_ROOT", repo)
    # Nested suite acquisition must not contend with this suite's outer slot.
    monkeypatch.setenv("PI_SEMAPHORE_DIR", str(rt.nested_semaphore_dir(tmp_path)))
    monkeypatch.delenv("IMPLEMENT_TEST_COMMAND", raising=False)

    executions: list[str] = []

    def fake_run_cmd(cmd, **kwargs):
        executions.append(" ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd))
        return SimpleNamespace(
            returncode=0, stdout=SUMMARY_OUTPUT, stderr=""
        )

    monkeypatch.setattr(rt, "_run_cmd", fake_run_cmd)
    return {
        "repo": repo,
        "base": base,
        "feature": feature,
        "executions": executions,
    }


def _run_finish_gate(repo: Path) -> tuple[dict, dict]:
    """Run the real finish-side full-suite gate for *repo*'s checked-out tree."""
    result, summary = implement.run_gate_suite(str(repo), scope="full")
    assert result["success"] is True, result
    assert result["cached"] is False, result
    assert result["scope"] == "full", result
    return result, summary


def _run_hook_gate(repo: Path, commit: str) -> tuple[int, dict, str]:
    """Run the real pre-push gate runner (``--gate-commit``) for *commit*."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rt.main(
            [
                "--suite",
                "pytest",
                "--scope",
                "full",
                "--json",
                "--project-root",
                str(repo),
                "--gate-commit",
                commit,
            ]
        )
    stdout = out.getvalue()
    payload = json.loads(stdout) if stdout.strip().startswith("{") else {}
    return code, payload, err.getvalue()


def _record_green_for_commit(repo: Path, commit: str) -> str:
    """Record a direct green tree-keyed verdict for *commit*'s tree.

    Stands in for the dev-push gate that gated an incoming commit when it
    landed on ``dev`` (a dedicated runner, so this fixture set-up is not
    counted as an execution of the finish under test).
    """
    tree = _tree_of(repo, commit)
    calls: list[str] = []

    def runner(command, cwd, timeout):
        calls.append(command)
        return SimpleNamespace(stdout=SUMMARY_OUTPUT, stderr="", returncode=0)

    result = tc.run_cached(
        rt.pytest_command(),
        cwd=str(repo),
        fingerprint=tree,
        scope="full",
        runner=runner,
    )
    assert result["cached"] is False, result
    assert calls, "recording the incoming commit's gate verdict must execute once"
    return tree


def _advance_dev(repo: Path, files: dict[str, str], message: str) -> str:
    """Commit *files* on ``dev`` (leaving ``feature`` checked out); return sha.

    ``origin/dev`` is moved to the new tip, so ``compute_change_set_state`` and
    the rebase target the concurrent advance exactly as a lost push race does.
    """
    _git(repo, "checkout", "-q", "dev")
    for relative, content in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    incoming = gs.commit_all(repo, message)
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "update-ref", "refs/remotes/origin/dev", incoming)
    return incoming


def _orphan_commit(repo: Path) -> str:
    """Create a commit with no ancestry shared with ``dev``; return its sha."""
    _git(repo, "checkout", "-q", "--orphan", "unrelated-history")
    _git(repo, "rm", "-rfq", ".")
    (repo / "orphan.txt").write_text("orphan\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "unrelated history")
    sha = _rev(repo, "HEAD")
    _git(repo, "checkout", "-q", "feature")
    return sha


def _prepare_gated_feature(repo: Path, feature: str) -> dict:
    """Gate the feature tree and capture its change-set verdict provenance."""
    result, summary = _run_finish_gate(repo)
    tree = summary["tree"]
    assert tree == _tree_of(repo, feature)
    change_set_state = tc.compute_change_set_state(
        str(repo), target_tree=tree, base_ref="origin/dev"
    )
    assert change_set_state is not None
    change_set_entry = tc.lookup(
        rt.pytest_command(),
        change_set_state["fingerprint"],
        cwd=str(repo),
        fingerprint_kind=tc.FINGERPRINT_KIND_CHANGE_SET,
    )
    assert change_set_entry is not None, "the gate must store the change-set key"
    return {
        "result": result,
        "tree": tree,
        "change_set_state": change_set_state,
        "change_set_entry": change_set_entry,
    }


# ---------------------------------------------------------------------------
# AC1 — gate → push → post-push verification consumes one tree-keyed verdict
# ---------------------------------------------------------------------------


def test_gate_push_and_post_push_verification_consume_one_tree_verdict(
    finish_repo: dict,
) -> None:
    """An unchanged tree executes once across gate, pre-push hook and verification."""
    repo = finish_repo["repo"]
    feature = finish_repo["feature"]
    executions = finish_repo["executions"]

    result, summary = _run_finish_gate(repo)
    gate_tree = summary["tree"]
    assert len(executions) == 1

    # Step 3b reuses the gate's verdict (recorded as reused), not a second run.
    prelock = implement.resolve_prelock_full_suite_verdict(
        str(repo),
        {"tree": gate_tree},
        parent_branch="dev",
        reuse_result=result,
    )
    assert prelock["attempted"] is True
    assert prelock["reused"] is True
    assert prelock["verdict"] == "green"
    assert len(executions) == 1, "pre-lock resolution must not execute the suite"

    before_present = implement._full_suite_cache_present(str(repo), feature)
    assert before_present is True, "the gate's tree-keyed verdict must exist"

    code, payload, stderr = _run_hook_gate(repo, feature)
    assert code == 0, stderr
    gate = payload["gate"]
    assert gate["verdict"] == "cached"
    assert gate["cache_hit"] is True
    assert gate["fingerprint_kind"] == tc.FINGERPRINT_KIND_TREE
    assert gate["tree"] == gate_tree
    assert gate["commands_executed_count"] == 0
    assert gate["commands_cached_count"] == 1
    assert "verdict=cached" in stderr
    assert "cache_hit=true" in stderr
    assert len(executions) == 1, "the pre-push hook must serve the same verdict"

    evidence = implement._dev_push_gate_evidence(
        str(repo), feature, before_present
    )
    assert evidence["full_suite"] == "cached"
    assert evidence["fingerprint_kind"] == tc.FINGERPRINT_KIND_TREE
    assert evidence["tree"] == gate_tree
    # The verdict is a direct measurement, not an inherited mirror; the reuse
    # is recorded by the cached/reused evidence flags above.
    assert evidence["verdict_origin"] == ""

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), feature
    )
    assert verification["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    assert verification["success"] is True
    assert verification["executed"] is False
    entry = verification["entries"][0]
    assert entry["fingerprint_kind"] == tc.FINGERPRINT_KIND_TREE
    assert entry["git_state"] == gate_tree
    assert entry["verdict_origin"] == ""
    assert entry["measured_tree"] == ""
    assert len(executions) == 1, (
        "post-push verification must execute nothing; total suite executions "
        f"were {len(executions)}: {executions}"
    )


def test_failed_push_same_tree_retry_keeps_serving_the_tree_verdict(
    finish_repo: dict,
) -> None:
    """A transport-failed push retry on the same tree reuses the tree-keyed verdict."""
    repo = finish_repo["repo"]
    feature = finish_repo["feature"]
    executions = finish_repo["executions"]

    _, summary = _run_finish_gate(repo)
    gate_tree = summary["tree"]
    before_present = implement._full_suite_cache_present(str(repo), feature)
    assert before_present is True

    # First push attempt reaches the gate (cache hit) then loses transport;
    # the retry push re-runs the gate for the identical commit/tree.
    for attempt in (1, 2):
        code, payload, stderr = _run_hook_gate(repo, feature)
        assert code == 0, stderr
        assert payload["gate"]["cache_hit"] is True, f"attempt {attempt}"
        assert payload["gate"]["tree"] == gate_tree
        assert payload["gate"]["commands_executed_count"] == 0
        evidence = implement._dev_push_gate_evidence(
            str(repo), feature, before_present
        )
        assert evidence["full_suite"] == "cached"
        assert evidence["tree"] == gate_tree

    assert len(executions) == 1
    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), feature
    )
    assert verification["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    assert len(executions) == 1


# ---------------------------------------------------------------------------
# AC2 — failed-push/rebase sequence: reuse only when the proof holds
# ---------------------------------------------------------------------------


def test_rebase_with_verified_incoming_commit_reuses_the_change_set_verdict(
    finish_repo: dict,
) -> None:
    """A pure rebase onto a gated-green dev reuses the pre-race verdict."""
    repo = finish_repo["repo"]
    feature = finish_repo["feature"]
    executions = finish_repo["executions"]

    prepared = _prepare_gated_feature(repo, feature)
    original_tree = prepared["tree"]
    original_state = prepared["change_set_state"]
    original_entry = prepared["change_set_entry"]
    assert len(executions) == 1

    incoming = _advance_dev(
        repo, {"unrelated.txt": "unrelated\n"}, "concurrent dev advance"
    )
    _record_green_for_commit(repo, incoming)

    _git(repo, "rebase", "-q", "dev")
    rebased = _rev(repo, "HEAD")
    rebased_tree = _tree_of(repo, rebased)
    assert rebased_tree != original_tree, "the rebase must rewrite the tree"

    rebased_state = tc.compute_change_set_state(
        str(repo), target_tree=rebased_tree, base_ref="origin/dev"
    )
    assert rebased_state is not None
    # The proof holds: same patch, recorded base is an ancestor, and the
    # incoming commit carries its own green tree verdict.
    assert (
        tc.change_set_reuse_refusal(
            str(repo),
            rebased_state,
            original_entry,
            command=rt.pytest_command(),
        )
        is None
    )
    assert rebased_state["base_commit"] != original_state["base_commit"]

    before_present = implement._full_suite_cache_present(str(repo), rebased)
    assert before_present is True, "the change-set verdict is provable pre-push"

    code, payload, stderr = _run_hook_gate(repo, rebased)
    assert code == 0, stderr
    gate = payload["gate"]
    assert gate["verdict"] == "cached"
    assert gate["cache_hit"] is True
    assert gate["fingerprint_kind"] == tc.FINGERPRINT_KIND_CHANGE_SET
    assert gate["tree"] == rebased_tree
    assert gate["reused_from_tree"] == original_tree
    assert gate["commands_executed_count"] == 0
    assert "reused_from_tree=" in stderr
    assert len(executions) == 1, (
        "a provably identical change set must not re-execute on rebase: "
        f"{executions}"
    )

    mirror = tc.lookup(
        rt.pytest_command(),
        rebased_tree,
        cwd=str(repo),
        fingerprint_kind=tc.FINGERPRINT_KIND_TREE,
    )
    assert mirror is not None
    assert mirror["verdict_origin"] == "change_set_reuse"
    assert mirror["measured_tree"] == original_tree

    evidence = implement._dev_push_gate_evidence(
        str(repo), rebased, before_present
    )
    assert evidence["full_suite"] == "cached"
    assert evidence["fingerprint_kind"] == tc.FINGERPRINT_KIND_TREE
    assert evidence["verdict_origin"] == "change_set_reuse"
    assert evidence["measured_tree"] == original_tree
    assert evidence["change_set_target_tree"] == original_tree

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), rebased
    )
    assert verification["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    entry = verification["entries"][0]
    assert entry["verdict_origin"] == "change_set_reuse"
    assert entry["measured_tree"] == original_tree
    assert len(executions) == 1


# ---------------------------------------------------------------------------
# AC3/AC4 — unproven reuse is refused and a different-tree miss executes
# ---------------------------------------------------------------------------


def test_rebase_with_unverified_incoming_commit_executes_again(
    finish_repo: dict,
) -> None:
    """An unproven change-set reuse is refused (``incoming_not_verified``)."""
    repo = finish_repo["repo"]
    feature = finish_repo["feature"]
    executions = finish_repo["executions"]

    prepared = _prepare_gated_feature(repo, feature)
    original_tree = prepared["tree"]
    original_entry = prepared["change_set_entry"]

    # Incoming dev commit changes a file in the pytest command's closure and
    # has NO recorded green tree verdict of its own.
    incoming = _advance_dev(
        repo,
        {"tests/test_ok.py": "def test_ok():\n    assert 1 == 1\n"},
        "incoming dev change without a gate verdict",
    )
    _git(repo, "rebase", "-q", "dev")
    rebased = _rev(repo, "HEAD")
    rebased_tree = _tree_of(repo, rebased)
    assert rebased_tree != original_tree

    rebased_state = tc.compute_change_set_state(
        str(repo), target_tree=rebased_tree, base_ref="origin/dev"
    )
    assert rebased_state is not None
    refusal = tc.change_set_reuse_refusal(
        str(repo),
        rebased_state,
        original_entry,
        command=rt.pytest_command(),
    )
    assert refusal == f"incoming_not_verified:{incoming}", refusal

    # Before the retry gate runs, post-push verification must not serve the
    # unproven change-set verdict as green.
    pre_verification = implement._resolve_post_push_verification(
        str(repo), str(repo), rebased
    )
    assert pre_verification["verdict"] == implement.POST_PUSH_VERDICT_MISSING
    assert pre_verification["success"] is False

    # The different-tree miss executes the suite afresh (closure changed too).
    code, payload, stderr = _run_hook_gate(repo, rebased)
    assert code == 0, stderr
    gate = payload["gate"]
    assert gate["verdict"] == "executed"
    assert gate["cache_hit"] is False
    assert gate["fingerprint_kind"] == tc.FINGERPRINT_KIND_TREE
    assert gate["tree"] == rebased_tree
    assert gate["commands_executed_count"] == 1
    assert len(executions) == 2, (
        "an unproven rebase must execute the suite rather than serve the stale "
        f"verdict: {executions}"
    )

    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), rebased
    )
    assert verification["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    entry = verification["entries"][0]
    assert entry["verdict_origin"] == ""
    assert entry["git_state"] == rebased_tree


def test_amend_different_tree_miss_executes_again(finish_repo: dict) -> None:
    """An amended commit (different tree and patch) never serves the old verdict."""
    repo = finish_repo["repo"]
    feature = finish_repo["feature"]
    executions = finish_repo["executions"]

    prepared = _prepare_gated_feature(repo, feature)
    original_tree = prepared["tree"]
    original_entry = prepared["change_set_entry"]

    # Amend both the feature's content and a file in the pytest command's
    # closure, so neither the change-set key nor the per-command closure key
    # can match the pre-amend verdict.
    (repo / "file.txt").write_text("three\n", encoding="utf-8")
    (repo / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert 2 == 2\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--amend", "--no-edit")
    amended = _rev(repo, "HEAD")
    amended_tree = _tree_of(repo, amended)
    assert amended_tree != original_tree

    amended_state = tc.compute_change_set_state(
        str(repo), target_tree=amended_tree, base_ref="origin/dev"
    )
    assert amended_state is not None
    refusal = tc.change_set_reuse_refusal(
        str(repo),
        amended_state,
        original_entry,
        command=rt.pytest_command(),
    )
    assert refusal == "pushed_tree_differs_from_measured", refusal

    code, payload, stderr = _run_hook_gate(repo, amended)
    assert code == 0, stderr
    gate = payload["gate"]
    assert gate["verdict"] == "executed"
    assert gate["cache_hit"] is False
    assert gate["tree"] == amended_tree
    assert gate["commands_executed_count"] == 1
    assert len(executions) == 2
    verification = implement._resolve_post_push_verification(
        str(repo), str(repo), amended
    )
    assert verification["verdict"] == implement.POST_PUSH_VERDICT_GREEN
    assert verification["entries"][0]["git_state"] == amended_tree


def test_change_set_reuse_refusal_proof_checks_stay_fail_closed(
    finish_repo: dict,
) -> None:
    """The base-ancestry and provenance proofs reject every unproven reuse."""
    repo = finish_repo["repo"]
    feature = finish_repo["feature"]

    prepared = _prepare_gated_feature(repo, feature)
    state = prepared["change_set_state"]
    entry = prepared["change_set_entry"]
    command = rt.pytest_command()

    # Proven case: the recorded base is an ancestor and the patch matches.
    assert tc.change_set_reuse_refusal(
        str(repo), state, entry, command=command
    ) is None

    # A recorded base outside the pushed commit's ancestry is refused.
    unrelated = _orphan_commit(repo)
    non_ancestor_entry = dict(entry)
    non_ancestor_entry["change_set_base_commit"] = unrelated
    assert (
        tc.change_set_reuse_refusal(
            str(repo), state, non_ancestor_entry, command=command
        )
        == "base_not_ancestor"
    )

    # Missing provenance and an incomplete state are refused, never assumed.
    no_provenance = dict(entry)
    no_provenance.pop("change_set_base_commit", None)
    no_provenance["measured_tree"] = ""
    no_provenance["change_set_target_tree"] = ""
    assert (
        tc.change_set_reuse_refusal(
            str(repo), state, no_provenance, command=command
        )
        == "missing_change_set_provenance"
    )
    incomplete = {k: v for k, v in state.items() if k != "fingerprint"}
    assert (
        tc.change_set_reuse_refusal(
            str(repo), incomplete, entry, command=command
        )
        == "incomplete_change_set_state"
    )
    assert (
        tc.change_set_reuse_refusal(str(repo), None, entry, command=command)
        == "missing_change_set_state"
    )
