
# <!-- REFACTOR-SA-0MY3ZV20B006NCK9
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->

# <!-- REFACTOR-SA-0MY3XLW90009UU3J
# smell: unknown
# severity: medium
# description: Import block is un-sorted or un-formatted
# -->
"""Delegation tests for the promoted ``ignoreDirtyPaths`` declaration parser.

Contract under test (SA-0MX4LURCJ002XESB):

- ``implement.py``'s ``load_implement_extension``, ``_parse_expected_dirty``
  and ``expected_dirty_paths`` are thin public wrappers that delegate to
  ``shared.expected_dirty``.
- The parsing logic exists in exactly one place: the shared module.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (str(REPO_ROOT), str(_SKILLS_ROOT)):
    if _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)

from shared import expected_dirty as shared_expected_dirty

from skill.implement.scripts import implement

_IMPLEMENT_SOURCE = Path(implement.__file__).read_text(encoding="utf-8")
_SHARED_SOURCE = Path(shared_expected_dirty.__file__).read_text(encoding="utf-8")


def test_load_implement_extension_delegates_to_shared(monkeypatch) -> None:
    sentinel = object()
    calls: list[object] = []

    def fake_load(project_root=None):
        calls.append(project_root)
        return sentinel

    monkeypatch.setattr(shared_expected_dirty, "load_implement_extension", fake_load)
    assert implement.load_implement_extension("/tmp/project") is sentinel
    assert calls == ["/tmp/project"]


def test_parse_expected_dirty_delegates_to_shared(monkeypatch) -> None:
    sentinel = (".llm-wiki/",)
    calls: list[object] = []

    def fake_parse(extension):
        calls.append(extension)
        return sentinel

    monkeypatch.setattr(shared_expected_dirty, "parse_expected_dirty", fake_parse)
    assert implement._parse_expected_dirty("extension") is sentinel
    assert calls == ["extension"]


def test_expected_dirty_paths_delegates_to_shared(monkeypatch) -> None:
    sentinel = ("dist/",)
    calls: list[object] = []

    def fake_paths(project_root=None):
        calls.append(project_root)
        return sentinel

    monkeypatch.setattr(shared_expected_dirty, "expected_dirty_paths", fake_paths)
    assert implement.expected_dirty_paths("/tmp/project") is sentinel
    assert calls == ["/tmp/project"]


def test_expected_dirty_key_is_shared_constant() -> None:
    assert implement.EXPECTED_DIRTY_KEY == shared_expected_dirty.EXPECTED_DIRTY_KEY
    assert implement.EXPECTED_DIRTY_KEY == "ignoreDirtyPaths"


def test_no_duplicated_parser_copy_in_implement() -> None:
    parser_marker = "raw = extension.data.get(EXPECTED_DIRTY_KEY)"
    assert parser_marker not in _IMPLEMENT_SOURCE

    shared_tree = ast.parse(_SHARED_SOURCE)
    shared_functions = [
        node.name
        for node in ast.walk(shared_tree)
        if isinstance(node, ast.FunctionDef)
    ]
    assert shared_functions.count("_parse_expected_dirty") == 1
    assert "parse_expected_dirty" not in shared_functions


def test_implement_wrappers_remain_public_functions() -> None:
    tree = ast.parse(_IMPLEMENT_SOURCE)
    names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert {"load_implement_extension", "_parse_expected_dirty", "expected_dirty_paths"} <= names
