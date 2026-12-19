"""Unit tests for per-command input-closure resolution.

Covers SA-0MXP8JSPC001AAXQ AC1/AC2 at the closure layer: each resolved
command's digest tracks only its own test/source/config inputs, while an
unresolvable input or a new directory makes the whole resolution
conservative (every command invalidated).
"""
from __future__ import annotations

from pathlib import Path

from command_closure import compute_command_closure_digest, resolve_command_closures
from shared import git_sandbox as gs

PYTEST_CMD = "pytest -q -r a --disable-warnings"
NODE_NODE_CMD = 'node --test "tests/node/**/*.mjs"'
NODE_CLI_CMD = 'node --test "tests/cli/**/*.mjs"'


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit_tree(repo: Path, message: str) -> str:
    gs.commit_all(repo, message)
    proc = gs.run_git(repo, ["rev-parse", "HEAD^{tree}"], check=True)
    return proc.stdout.strip()


def _base_repo(tmp_path: Path) -> Path:
    repo = gs.init_repo(tmp_path / "repo")
    _write(repo, "pytest.ini", "[pytest]\n")
    _write(repo, "src/__init__.py", "")
    _write(repo, "src/alpha.py", "VALUE = 1\n")
    _write(repo, "src/beta.py", "VALUE = 2\n")
    _write(repo, "tests/__init__.py", "")
    _write(
        repo,
        "tests/test_alpha.py",
        "from src.alpha import VALUE\n\n\ndef test_alpha():\n    assert VALUE\n",
    )
    _write(
        repo,
        "tests/test_beta.py",
        "from src.beta import VALUE\n\n\ndef test_beta():\n    assert VALUE\n",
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
    return repo


def _digests(repo: Path, tree: str, commands: list[str]) -> dict[str, str]:
    result = resolve_command_closures(repo, commands, target_tree=tree)
    assert result.conservative_reason == "", result.conservative_reason
    return {cmd: closure.digest for cmd, closure in result.closures.items()}


def test_change_inside_a_closure_invalidates_it_and_an_outside_change_does_not(
    tmp_path: Path,
) -> None:
    """AC1: per-command digest tracks that command's own input closure."""
    repo = _base_repo(tmp_path)
    commands = [PYTEST_CMD, NODE_NODE_CMD, NODE_CLI_CMD]
    tree_a = _commit_tree(repo, "base")
    before = _digests(repo, tree_a, commands)

    # Edit a Python source imported by the pytest suite only.
    _write(repo, "src/alpha.py", "VALUE = 99\n")
    tree_b = _commit_tree(repo, "python source edit")
    after_python = _digests(repo, tree_b, commands)

    assert after_python[PYTEST_CMD] != before[PYTEST_CMD]
    assert after_python[NODE_NODE_CMD] == before[NODE_NODE_CMD]
    assert after_python[NODE_CLI_CMD] == before[NODE_CLI_CMD]

    # Edit an mjs helper imported by the tests/node suite only.
    _write(repo, "tests/node/helper.mjs", "export const answer = 7;\n")
    tree_c = _commit_tree(repo, "node helper edit")
    after_node = _digests(repo, tree_c, commands)

    assert after_node[PYTEST_CMD] == after_python[PYTEST_CMD]
    assert after_node[NODE_NODE_CMD] != after_python[NODE_NODE_CMD]
    assert after_node[NODE_CLI_CMD] == after_python[NODE_CLI_CMD]

    # Edit a file outside every closure: no command is invalidated.
    _write(repo, "README.md", "hello again\n")
    tree_d = _commit_tree(repo, "readme edit")
    after_outside = _digests(repo, tree_d, commands)

    assert after_outside == after_node


def test_new_directory_invalidates_every_command(tmp_path: Path) -> None:
    """AC2: adding a directory changes the global manifest for all commands."""
    repo = _base_repo(tmp_path)
    commands = [PYTEST_CMD, NODE_NODE_CMD]
    tree_a = _commit_tree(repo, "base")
    before = _digests(repo, tree_a, commands)

    _write(repo, "brand_new_dir/note.txt", "new directory\n")
    tree_b = _commit_tree(repo, "new directory")
    after = _digests(repo, tree_b, commands)

    for command in commands:
        assert after[command] != before[command], command


def test_unresolvable_relative_import_invalidates_every_command(
    tmp_path: Path,
) -> None:
    """AC2: an unresolvable path makes the whole closure map conservative."""
    repo = _base_repo(tmp_path)
    _write(
        repo,
        "tests/test_broken.py",
        "from .does_not_exist import thing\n\n\ndef test_x():\n    assert thing\n",
    )
    tree = _commit_tree(repo, "broken relative import")

    resolution = resolve_command_closures(
        repo, [PYTEST_CMD, NODE_NODE_CMD], target_tree=tree
    )

    assert resolution.conservative_reason
    assert resolution.closures == {}
    assert (
        compute_command_closure_digest(repo, PYTEST_CMD, target_tree=tree)
        is None
    )


def test_unresolvable_relative_js_import_invalidates_every_command(
    tmp_path: Path,
) -> None:
    """AC2: an unresolvable JS path is equally fail-closed."""
    repo = _base_repo(tmp_path)
    _write(
        repo,
        "tests/node/missing.test.mjs",
        "import x from './nowhere-at-all.mjs';\nimport test from 'node:test';\n"
        "test('x', () => {});\n",
    )
    tree = _commit_tree(repo, "broken js import")

    resolution = resolve_command_closures(
        repo, [PYTEST_CMD, NODE_NODE_CMD], target_tree=tree
    )

    assert resolution.conservative_reason
    assert resolution.closures == {}


def test_unknown_command_kind_is_conservative(tmp_path: Path) -> None:
    """An unrecognised command cannot be mapped to a closure: fail closed."""
    repo = _base_repo(tmp_path)
    tree = _commit_tree(repo, "base")

    resolution = resolve_command_closures(
        repo, ["npm --silent test"], target_tree=tree
    )

    assert resolution.conservative_reason
    assert resolution.closures == {}


def test_context_manager_enter_is_annotated_as_self(tmp_path: Path) -> None:
    """PYI034: __enter__ returns the instance, so annotate it as ``Self``."""
    from command_closure import _GitTreeState, _WorktreeState

    for cls in (_GitTreeState, _WorktreeState):
        assert cls.__enter__.__annotations__["return"] == "Self"

    with _WorktreeState(str(tmp_path)) as state:
        assert isinstance(state, _WorktreeState)
