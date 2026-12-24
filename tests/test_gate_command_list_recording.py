"""The dev-push gate records the full-suite command list it resolved (RISE-0MXZR72PZ00117QJ).

``finish``'s read-only post-push verification decides whether the just-pushed
tree has full-suite evidence by checking a **command list**. Until now that
list was always re-resolved by the verification itself, which can diverge from
what the dev-push gate actually measured — a repository pinned to a
pytest-only full profile (``.pi/test-config.json`` ``suiteCommands``) whose
verification-side convention detection appends ``node --test`` commands the
gate never ran produces phantom ``missing`` verdicts and refuses a green
push's terminal transition (RISE-0MXZN8I2D00025J1).

The contract these tests pin:

1. **Recording side** — a ``--scope full --gate-commit`` run records the
   command list it resolved, keyed on the pushed commit's tree
   (:func:`test_cache.record_gate_command_list`), whether the run executed or
   was served from the cache (parent AC1).
2. **Authority side** — the verification then checks exactly that list: a
   pinned pytest-only profile with a green gate verdict verifies green on the
   commands the gate ran, never on a divergent re-resolution (parent AC1/AC2).
3. **No partial authority** — a run that is not the full suite (a named
   subset suite, a changed scope) records nothing, so a partial run can never
   masquerade as the full-suite authority (fail closed).

Hermetic throughout: a temp repository, a fake suite runner and an isolated
semaphore namespace — nothing real is executed and the per-repo cache is the
fixture's own.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import test.scripts.run_tests as rt
import test_cache as tc
from shared import git_sandbox as gs

#: The pinned, pytest-only full profile the gate actually runs.
PINNED_COMMANDS = [
    "pytest -q -r a --disable-warnings",
    "node --test 'tests/unit/**/*.mjs'",
]

#: A divergent verification-side resolution: the same pinned command plus node
#: commands the pinned profile never produced.
DIVERGENT_COMMANDS = [
    PINNED_COMMANDS[0],
    'node --test "tests/node/**/*.mjs"',
    'node --test "tests/cli/**/*.mjs"',
]

GREEN_OUTPUT = "1 passed in 0.03s\n"


def git(repo: Path, *args: str) -> None:
    gs.run_git(repo, args, check=True)


def tree_of(repo: Path, sha: str) -> str:
    """The tree SHA of *sha* — the fingerprint the gate binds its verdict to."""
    return gs.run_git(repo, ["rev-parse", f"{sha}^{{tree}}"], check=True).stdout.strip()


def rev(repo: Path, ref: str) -> str:
    return gs.run_git(repo, ["rev-parse", ref], check=True).stdout.strip()


@pytest.fixture
def gate_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A hermetic repo pinning a full profile, clean at the pushed commit.

    ``dev`` holds the seed commit, ``feature`` the pushed commit whose tree
    the gate binds to. The working tree is clean, so the gate resolves the
    pushed commit **in place** and records in the same per-repo cache the
    verification reads.
    """
    repo = gs.init_repo(tmp_path / "repo", default_branch="dev")
    (repo / ".pi").mkdir()
    (repo / ".pi" / "test-config.json").write_text(
        json.dumps(
            {"suiteCommands": PINNED_COMMANDS, "timeoutPerCommand": 60}
        ),
        encoding="utf-8",
    )
    (repo / "file.txt").write_text("one\n", encoding="utf-8")
    gs.commit_all(repo, "seed")
    git(repo, "checkout", "-q", "-b", "feature")
    (repo / "file.txt").write_text("two\n", encoding="utf-8")
    gs.commit_all(repo, "B")
    git(repo, "checkout", "-q", "feature")  # HEAD == the pushed commit

    monkeypatch.setattr(rt, "REPO_ROOT", repo)
    # Isolate the semaphore namespace: this suite's outer run already holds a
    # host-wide slot, so nested acquisitions must not contend for it.
    monkeypatch.setenv("PI_SEMAPHORE_DIR", str(rt.nested_semaphore_dir(tmp_path)))
    return repo


@pytest.fixture
def green_runner(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace every suite spawn with a recording green fake."""
    calls: list[str] = []

    def fake(cmd, **kwargs):
        calls.append(" ".join(cmd) if isinstance(cmd, (list, tuple)) else str(cmd))
        return SimpleNamespace(returncode=0, stdout=GREEN_OUTPUT, stderr="")

    monkeypatch.setattr(rt, "_run_cmd", fake)
    return calls


def run_gate(
    capsys: pytest.CaptureFixture, repo: Path, sha: str, *extra: str
) -> tuple[int, dict, str]:
    """Run the dev-push gate against *sha*; return (code, json payload, stderr)."""
    argv = [
        "--scope",
        "full",
        "--json",
        "--project-root",
        str(repo),
        "--gate-commit",
        sha,
        *extra,
    ]
    code = rt.main(argv)
    captured = capsys.readouterr()
    payload = json.loads(captured.out) if captured.out.strip().startswith("{") else {}
    return code, payload, captured.err


# ── AC1: the gate records what it resolved ───────────────────────────────────


def test_gate_run_records_the_command_list_it_resolved(
    gate_repo: Path,
    green_runner: list[str],
    capsys: pytest.CaptureFixture,
) -> None:
    """The gate's resolved full-suite list is recorded, tree-keyed (AC1).

    The record is keyed on the pushed commit's tree — the same fingerprint its
    verdicts are bound to — and names exactly the commands the gate resolved,
    so a consumer never has to re-resolve them.
    """
    pushed = rev(gate_repo, "feature")
    pushed_tree = tree_of(gate_repo, pushed)

    code, payload, stderr = run_gate(capsys, gate_repo, pushed)

    assert code == 0, stderr
    assert payload["success"] is True
    assert payload["gate"]["tree"] == pushed_tree

    record = tc.query_gate_command_list(pushed_tree, cwd=str(gate_repo))
    assert record is not None, (
        "the gate must record the command list it resolved for the pushed "
        "tree — without it post-push verification re-resolves a set that may "
        "diverge from what the gate measured (RISE-0MXZN8I2D00025J1)"
    )
    assert record["commands"] == PINNED_COMMANDS
    assert record["expired"] is False
    for command in PINNED_COMMANDS:
        assert (
            tc.query_cached(
                command,
                cwd=str(gate_repo),
                fingerprint=pushed_tree,
                fingerprint_kind=tc.FINGERPRINT_KIND_TREE,
            )
            is not None
        ), "premise: the gate recorded a verdict entry for every resolved command"


def test_cache_served_gate_run_re_records_the_command_list(
    gate_repo: Path,
    green_runner: list[str],
    capsys: pytest.CaptureFixture,
) -> None:
    """A gate run served entirely from the cache still records the list (AC1).

    The common dev-push shape is a verdict served from the pre-lock run:
    nothing executes, yet the gate still resolved the command list it served,
    and that list is what the verification must check.
    """
    pushed = rev(gate_repo, "feature")
    pushed_tree = tree_of(gate_repo, pushed)

    code, _, stderr = run_gate(capsys, gate_repo, pushed)
    assert code == 0, stderr

    record_path = (
        tc.cache_dir(str(gate_repo))
        / tc.GATE_COMMAND_LIST_DIRNAME
        / f"{tc.FINGERPRINT_KIND_TREE}-{pushed_tree}.json"
    )
    assert record_path.exists(), "premise: the first gate run recorded the list"
    record_path.unlink()

    code, payload, stderr = run_gate(capsys, gate_repo, pushed)
    assert code == 0, stderr
    assert payload["cached"] is True, "the second gate run must be a cache hit"

    record = tc.query_gate_command_list(pushed_tree, cwd=str(gate_repo))
    assert record is not None, (
        "a cache-served gate run resolved the same command list and must "
        "record it — the record is evidence of what the gate measured"
    )
    assert record["commands"] == PINNED_COMMANDS


# ── AC1/AC2: the verification checks exactly the recorded list ───────────────


def test_post_push_verification_checks_the_gate_recorded_list(
    gate_repo: Path,
    green_runner: list[str],
    capsys: pytest.CaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recorded list — not a divergent re-resolution — is the checked list.

    The premise is pinned first: with a divergent verification-side
    resolution and no gate record, verification demands entries the pinned
    profile never produced. After the gate records its resolved list, the same
    green tree verifies green on exactly the recorded commands.
    """
    from skill.implement.scripts import implement

    pushed = rev(gate_repo, "feature")
    pushed_tree = tree_of(gate_repo, pushed)
    monkeypatch.setattr(
        implement,
        "_resolve_full_suite_commands",
        lambda _cwd: list(DIVERGENT_COMMANDS),
    )

    # Premise: without the gate's recording the divergent resolution misses.
    before = implement._resolve_post_push_verification(
        str(gate_repo), str(gate_repo), pushed
    )
    assert before["verdict"] == implement.POST_PUSH_VERDICT_MISSING
    assert tc.query_gate_command_list(pushed_tree, cwd=str(gate_repo)) is None

    code, _, stderr = run_gate(capsys, gate_repo, pushed)
    assert code == 0, stderr

    verification = implement._resolve_post_push_verification(
        str(gate_repo), str(gate_repo), pushed
    )
    assert verification["verdict"] == implement.POST_PUSH_VERDICT_GREEN, verification
    assert verification["success"] is True
    assert verification["commands"] == PINNED_COMMANDS, (
        "verification must check the gate's recorded list, never its own "
        "divergent re-resolution"
    )
    checked = [entry["command"] for entry in verification["entries"]]
    assert checked == PINNED_COMMANDS


# ── AC2: nothing partial may become the authority ────────────────────────────


def test_partial_suite_gate_run_records_no_full_suite_authority(
    gate_repo: Path,
    green_runner: list[str],
    capsys: pytest.CaptureFixture,
) -> None:
    """A named subset suite is not the full suite and records nothing (AC2).

    ``--suite pytest`` runs a filtered subset of the pinned profile. Recording
    it as the tree's full-suite command list would let a partial run stand in
    for the whole suite's authority, so the gate records nothing.
    """
    pushed = rev(gate_repo, "feature")
    pushed_tree = tree_of(gate_repo, pushed)

    code, _, stderr = run_gate(
        capsys, gate_repo, pushed, "--suite", "pytest"
    )
    assert code == 0, stderr

    assert tc.query_gate_command_list(pushed_tree, cwd=str(gate_repo)) is None, (
        "a partial (subset-suite) gate run must not record a full-suite "
        "command-list authority"
    )


def test_gate_without_a_bound_commit_records_no_tree_authority(
    gate_repo: Path,
    green_runner: list[str],
    capsys: pytest.CaptureFixture,
) -> None:
    """A non-gate run keeps the legacy loose-worktree keys (AC2).

    Without ``--gate-commit`` there is no pushed tree to bind a record to, so
    nothing is recorded under a tree key — the historical behaviour.
    """
    pushed = rev(gate_repo, "feature")
    pushed_tree = tree_of(gate_repo, pushed)

    argv = [
        "--scope",
        "full",
        "--json",
        "--project-root",
        str(gate_repo),
    ]
    assert rt.main(argv) == 0
    capsys.readouterr()

    assert tc.query_gate_command_list(pushed_tree, cwd=str(gate_repo)) is None