"""Integration tests for per-command input-closure cache keys.

Covers SA-0MXP8JSPC001AAXQ AC1-AC3 through the real runner: a change inside
one command's closure re-executes only that command while the others are
served cached; an unresolvable input or a new directory invalidates every
command; and every gate run reports which commands executed and which were
served cached.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import test.scripts.run_tests as rt
import test_cache as tc
from shared import git_sandbox as gs

PYTEST_CMD = "pytest -q -r a --disable-warnings"
NODE_NODE_CMD = 'node --test "tests/node/**/*.mjs"'
NODE_CLI_CMD = 'node --test "tests/cli/**/*.mjs"'

SUMMARY_OUTPUT = (
    "Test Files  1 passed (1)\n"
    "Tests  1 passed (1)\n"
    "Duration  0.1s\n"
)


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str) -> tuple[str, str]:
    gs.commit_all(repo, message)
    sha = gs.run_git(repo, ["rev-parse", "HEAD"], check=True).stdout.strip()
    tree = gs.run_git(repo, ["rev-parse", "HEAD^{tree}"], check=True).stdout.strip()
    return sha, tree


@pytest.fixture
def suite_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = gs.init_repo(tmp_path / "repo")
    _write(repo, "pytest.ini", "[pytest]\n")
    _write(repo, "src/__init__.py", "")
    _write(repo, "src/alpha.py", "VALUE = 1\n")
    _write(repo, "tests/__init__.py", "")
    _write(
        repo,
        "tests/test_alpha.py",
        "from src.alpha import VALUE\n\n\ndef test_alpha():\n    assert VALUE\n",
    )
    _write(repo, "tests/node/helper.mjs", "export const answer = 42;\n")
    _write(
        repo,
        "tests/node/alpha.test.mjs",
        "import { answer } from './helper.mjs';\nimport test from 'node:test';\n"
        "test('answer', () => { if (answer !== 42) throw new Error('bad'); });\n",
    )
    _write(
        repo,
        "tests/cli/alpha.test.mjs",
        "import test from 'node:test';\ntest('cli', () => {});\n",
    )
    _write(repo, "README.md", "hello\n")
    monkeypatch.setattr(rt, "REPO_ROOT", repo)
    monkeypatch.setattr(rt, "detect_project_root", lambda: repo)
    monkeypatch.setenv("PI_SEMAPHORE_DIR", str(rt.nested_semaphore_dir(tmp_path)))
    monkeypatch.delenv("IMPLEMENT_TEST_COMMAND", raising=False)
    return repo


@pytest.fixture
def executed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake(command: str, cwd: str, timeout: int):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout=SUMMARY_OUTPUT, stderr="")

    monkeypatch.setattr(rt, "_run_suite_command", fake)
    return calls


def _norm(commands: list[str]) -> list[str]:
    """Commands as executed (run_cached normalises quote style)."""
    return [tc.normalize_test_command(c) for c in commands]


def _timings(result: dict) -> dict[str, bool]:
    suite = result["suites"]["all"]
    return {t["command"]: bool(t["cached"]) for t in suite["command_timings"]}


def test_only_commands_whose_closure_changed_re_execute(
    suite_repo: Path, executed: list[str]
) -> None:
    """AC1: an in-closure edit invalidates its command only; outside none."""
    repo = suite_repo
    commands = [PYTEST_CMD, NODE_NODE_CMD, NODE_CLI_CMD]
    _, tree_a = _commit(repo, "base")

    first = rt.run_all(("all",), cwd=repo, fingerprint=tree_a)
    assert first["success"] is True
    assert sorted(executed) == sorted(_norm(commands))
    executed.clear()

    # Edit a Python source imported only by the pytest suite.
    _write(repo, "src/alpha.py", "VALUE = 99\n")
    _, tree_b = _commit(repo, "python source edit")
    second = rt.run_all(("all",), cwd=repo, fingerprint=tree_b)
    assert second["success"] is True
    assert executed == [PYTEST_CMD]
    timings_b = _timings(second)
    assert timings_b[PYTEST_CMD] is False
    assert timings_b[NODE_NODE_CMD] is True
    assert timings_b[NODE_CLI_CMD] is True

    # The closure-served node verdicts are mirrored under tree B with honest
    # provenance naming the tree they were actually measured on.
    for cmd in (NODE_NODE_CMD, NODE_CLI_CMD):
        mirrored = tc.lookup(
            cmd, tree_b, cwd=str(repo), fingerprint_kind=tc.FINGERPRINT_KIND_TREE
        )
        assert mirrored is not None
        assert mirrored["verdict_origin"] == "command_closure_reuse"
        assert mirrored["measured_tree"] == tree_a
    executed.clear()

    # An outside-closure edit re-executes nothing.
    _write(repo, "README.md", "hello again\n")
    _, tree_c = _commit(repo, "readme edit")
    third = rt.run_all(("all",), cwd=repo, fingerprint=tree_c)
    assert third["success"] is True
    assert executed == []
    assert _timings(third) == {
        PYTEST_CMD: True,
        NODE_NODE_CMD: True,
        NODE_CLI_CMD: True,
    }


def test_new_directory_invalidates_every_command(
    suite_repo: Path, executed: list[str]
) -> None:
    """AC2: a new directory invalidates all commands, not only affected ones."""
    repo = suite_repo
    commands = [PYTEST_CMD, NODE_NODE_CMD, NODE_CLI_CMD]
    _, tree_a = _commit(repo, "base")
    rt.run_all(("all",), cwd=repo, fingerprint=tree_a)
    executed.clear()

    _write(repo, "new_directory/note.txt", "note\n")
    _, tree_b = _commit(repo, "new directory")
    result = rt.run_all(("all",), cwd=repo, fingerprint=tree_b)

    assert result["success"] is True
    assert sorted(executed) == sorted(_norm(commands))


def test_unresolvable_path_invalidates_every_command(
    suite_repo: Path, executed: list[str]
) -> None:
    """AC2: an unresolvable import makes every command use the whole-tree key."""
    repo = suite_repo
    commands = [PYTEST_CMD, NODE_NODE_CMD, NODE_CLI_CMD]
    _write(
        repo,
        "tests/test_broken.py",
        "from .does_not_exist import thing\n\n\ndef test_x():\n    assert thing\n",
    )
    _, tree_a = _commit(repo, "broken import")
    rt.run_all(("all",), cwd=repo, fingerprint=tree_a)
    executed.clear()

    # Change a file no closure reads: with a proven closure map nothing would
    # re-run, but the unresolvable import forces every command to invalidate.
    _write(repo, "README.md", "changed\n")
    _, tree_b = _commit(repo, "outside edit with broken import present")
    result = rt.run_all(("all",), cwd=repo, fingerprint=tree_b)

    assert result["success"] is True
    assert sorted(executed) == sorted(_norm(commands))


def test_gate_verdict_reports_executed_and_cached_commands(
    suite_repo: Path,
    executed: list[str],
    capsys: pytest.CaptureFixture,
) -> None:
    """AC3: every gate run names executed vs cached commands in output + JSON."""
    repo = suite_repo
    _, tree_a = _commit(repo, "base")
    rt.run_all(("all",), cwd=repo, fingerprint=tree_a)
    executed.clear()

    _write(repo, "src/alpha.py", "VALUE = 99\n")
    sha_b, tree_b = _commit(repo, "python source edit")

    code = rt.main(
        [
            "--suite",
            "all",
            "--scope",
            "full",
            "--json",
            "--project-root",
            str(repo),
            "--gate-commit",
            sha_b,
        ]
    )
    captured = capsys.readouterr()
    assert code == 0, captured.err
    payload = json.loads(captured.out)
    gate = payload["gate"]

    assert executed == [PYTEST_CMD]
    assert gate["tree"] == tree_b
    assert gate["commands_executed"] == [PYTEST_CMD]
    assert gate["commands_cached"] == [NODE_NODE_CMD, NODE_CLI_CMD]
    assert gate["commands_executed_count"] == 1
    assert gate["commands_cached_count"] == 2
    assert gate["partial_cache_hit"] is True
    assert gate["cache_hit"] is False

    verdict = [
        line
        for line in captured.err.splitlines()
        if line.startswith("run_tests: gate-verdict")
    ]
    assert verdict, captured.err
    line = verdict[0]
    assert "commands_executed=1" in line
    assert "commands_cached=2" in line
    assert f"executed_commands={json.dumps([PYTEST_CMD])}" in line
    assert (
        f"cached_commands={json.dumps([NODE_NODE_CMD, NODE_CLI_CMD])}" in line
    )


def test_implement_gate_facts_report_executed_and_cached_commands() -> None:
    """AC3: the implement finish gate report carries the same per-command split."""
    from skill.implement.scripts import implement

    guarded = {
        "success": True,
        "suites": {
            "all": {
                "command_timings": [
                    {"command": PYTEST_CMD, "cached": False},
                    {"command": NODE_NODE_CMD, "cached": True},
                ]
            }
        },
    }
    facts = implement._gate_facts(guarded, 0)

    assert facts["commands_executed"] == [PYTEST_CMD]
    assert facts["commands_cached"] == [NODE_NODE_CMD]
    rendered = implement._render_gate_facts(facts)
    assert "per-command cache: executed=" in rendered
    assert json.dumps([PYTEST_CMD]) in rendered
    assert json.dumps([NODE_NODE_CMD]) in rendered


def test_change_set_reuse_is_refused_when_the_command_closure_changed(
    tmp_path: Path,
) -> None:
    """Quality guardrail: an upstream closure edit invalidates even an identical patch."""
    from command_closure import resolve_command_closures

    repo = gs.init_repo(tmp_path / "repo")
    _write(repo, "pytest.ini", "[pytest]\n")
    _write(repo, "tests/__init__.py", "")
    _write(repo, "tests/test_sample.py", "VALUE = 1\n")
    _write(repo, "file.txt", "base\n")
    gs.commit_all(repo, "base")
    gs.run_git(repo, ["checkout", "-q", "-b", "feature"], check=True)
    _write(repo, "file.txt", "feature\n")
    gs.commit_all(repo, "feature change")
    tree_a = gs.run_git(repo, ["rev-parse", "HEAD^{tree}"], check=True).stdout.strip()
    closure_a = resolve_command_closures(
        repo, [PYTEST_CMD], target_tree=tree_a
    ).closures[PYTEST_CMD].digest

    calls: list[str] = []

    def runner(command: str, cwd: str, timeout: int):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout=SUMMARY_OUTPUT, stderr="")

    first = tc.run_cached(
        PYTEST_CMD,
        cwd=str(repo),
        fingerprint=tree_a,
        command_closure=closure_a,
        runner=runner,
    )
    assert first["cached"] is False
    assert len(calls) == 1

    # Concurrent dev advance changes a file inside the pytest closure, then
    # the feature branch is rebased onto it: the patch is identical but the
    # closure is not, so the change-set verdict must not be served.
    gs.run_git(repo, ["checkout", "-q", "dev"], check=True)
    _write(repo, "tests/test_sample.py", "VALUE = 2\n")
    gs.commit_all(repo, "upstream closure change")
    gs.run_git(repo, ["checkout", "-q", "feature"], check=True)
    gs.run_git(repo, ["rebase", "-q", "dev"], check=True)
    tree_b = gs.run_git(repo, ["rev-parse", "HEAD^{tree}"], check=True).stdout.strip()
    assert tree_b != tree_a
    closure_b = resolve_command_closures(
        repo, [PYTEST_CMD], target_tree=tree_b
    ).closures[PYTEST_CMD].digest
    assert closure_b != closure_a

    second = tc.run_cached(
        PYTEST_CMD,
        cwd=str(repo),
        fingerprint=tree_b,
        command_closure=closure_b,
        runner=runner,
    )

    assert second["cached"] is False
    assert not second.get("reused_via_change_set")
    assert not second.get("reused_via_command_closure")
    assert len(calls) == 2
