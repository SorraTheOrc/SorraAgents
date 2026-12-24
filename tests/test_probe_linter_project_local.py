"""Project-local linter resolution in ``probe_linter`` (SA-0MXAQVN96002M843).

``probe_linter`` used to consult ``shutil.which`` only, so a linter installed
as a project devDependency (``node_modules/.bin/eslint``) was invisible and a
TypeScript scan silently reported "0 smells".

These tests pin the additive contract:

* resolution order is project-local -> ``PATH`` -> unavailable;
* the walk from the scan root upwards stops at the enclosing git worktree
  (or the filesystem root when there is none);
* the result carries ``source`` / ``command`` / ``reason`` alongside the
  historic ``name`` / ``available`` keys;
* the project-local lookup is cached per ``(linter, scan root)``;
* the probe never spawns a subprocess and never touches the network;
* both shipped copies (live ``code_review`` package and the canonical
  ``code-review`` copy) behave identically.
"""

from __future__ import annotations

import importlib.util
import inspect
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from code_review.scripts import detection


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    """Keep the per-run probe cache from leaking between tests."""
    detection.probe_cache_clear()
    yield
    detection.probe_cache_clear()


def _make_shim(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho shim\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _project(tmp_path: Path, *, local: bool = False) -> Path:
    """A minimal Node project with a ``src/`` subdirectory."""
    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "app.ts").write_text(
        "export const x = 1;\n", encoding="utf-8"
    )
    if local:
        _make_shim(proj / "node_modules" / ".bin" / "eslint")
    return proj


class TestProjectLocalResolution:
    def test_resolves_project_local_from_scan_subdirectory(self, tmp_path: Path):
        """A scan scoped to ``src/`` still finds the project root's binary."""
        proj = _project(tmp_path, local=True)
        result = detection.probe_linter("eslint", str(proj / "src"))
        expected = (proj / "node_modules" / ".bin" / "eslint").resolve()
        assert result["name"] == "eslint"
        assert result["available"] is True
        assert result["source"] == "project-local"
        assert Path(result["command"]).resolve() == expected
        assert result["reason"]

    def test_project_local_wins_over_path(self, tmp_path: Path):
        proj = _project(tmp_path, local=True)
        with patch("shutil.which", return_value="/usr/bin/eslint"):
            result = detection.probe_linter("eslint", str(proj / "src"))
        assert result["source"] == "project-local"
        assert result["command"].endswith("node_modules/.bin/eslint")

    def test_path_used_when_no_project_local_binary(self, tmp_path: Path):
        proj = _project(tmp_path, local=False)
        with patch("shutil.which", return_value="/usr/bin/eslint"):
            result = detection.probe_linter("eslint", str(proj / "src"))
        assert result["available"] is True
        assert result["source"] == "path"
        assert result["command"] == "/usr/bin/eslint"

    def test_unavailable_reports_reason_and_null_command(self, tmp_path: Path):
        proj = _project(tmp_path, local=False)
        with patch("shutil.which", return_value=None):
            result = detection.probe_linter("eslint", str(proj / "src"))
        assert result["available"] is False
        assert result["source"] is None
        assert result["command"] is None
        assert result["reason"] == "linter_unavailable"

    def test_walk_is_bounded_by_enclosing_git_worktree(self, tmp_path: Path):
        """A binary above the enclosing git worktree is never picked up."""
        outer = tmp_path / "outer"
        _make_shim(outer / "node_modules" / ".bin" / "eslint")
        repo = outer / "repo"
        (repo / ".git").mkdir(parents=True)
        (repo / "src").mkdir()
        (repo / "src" / "app.ts").write_text("export {};\n", encoding="utf-8")
        with patch("shutil.which", return_value=None):
            result = detection.probe_linter("eslint", str(repo / "src"))
        assert result["available"] is False
        assert result["reason"] == "linter_unavailable"

    def test_only_node_linters_get_project_local_lookup(self, tmp_path: Path):
        """Non-Node linters keep the PATH probe."""
        proj = _project(tmp_path, local=False)
        _make_shim(proj / "node_modules" / ".bin" / "ruff")
        with patch("shutil.which", return_value=None):
            result = detection.probe_linter("ruff", str(proj))
        assert result["available"] is False
        assert result["reason"] == "linter_unavailable"

    def test_legacy_single_argument_call_keeps_working(self):
        with patch("shutil.which", return_value="/usr/bin/ruff"):
            result = detection.probe_linter("ruff")
        assert result["name"] == "ruff"
        assert result["available"] is True
        assert result["source"] == "path"


class TestNoSubprocessNoNetwork:
    def test_probe_never_spawns_a_subprocess(self, tmp_path: Path):
        proj = _project(tmp_path, local=True)

        def _blow_up(*args, **kwargs):
            raise AssertionError("probe_linter must not spawn a subprocess")

        with (
            patch.object(subprocess, "run", _blow_up),
            patch.object(subprocess, "Popen", _blow_up),
            patch("shutil.which", return_value=None),
        ):
            result = detection.probe_linter("eslint", str(proj / "src"))

        assert result["available"] is True
        assert result["source"] == "project-local"


class TestProbeCache:
    def test_repeat_probe_for_same_root_skips_the_walk(
        self, tmp_path: Path, monkeypatch
    ):
        proj = _project(tmp_path, local=True)
        with patch("shutil.which", return_value=None):
            detection.probe_linter("eslint", str(proj / "src"))

        looked_up: list[str] = []
        real_is_file = Path.is_file

        def _spy(self):
            looked_up.append(str(self))
            return real_is_file(self)

        monkeypatch.setattr(Path, "is_file", _spy)
        with patch("shutil.which", return_value=None):
            result = detection.probe_linter("eslint", str(proj / "src"))

        assert result["source"] == "project-local"
        assert not any("node_modules" in path for path in looked_up)

    def test_cache_is_independent_per_scan_root(self, tmp_path: Path):
        local_proj = _project(tmp_path / "a", local=True)

        # Second project has no package.json but must still see its own state.
        bare = tmp_path / "b" / "proj"
        (bare / "src").mkdir(parents=True)
        (bare / "src" / "app.ts").write_text("export {};\n", encoding="utf-8")

        with patch("shutil.which", return_value=None):
            local_result = detection.probe_linter("eslint", str(local_proj))
            bare_result = detection.probe_linter("eslint", str(bare))

        assert local_result["source"] == "project-local"
        assert bare_result["available"] is False
        assert bare_result["reason"] == "linter_unavailable"


def _load_hyphen_detection():
    """Load ``skill/code-review/scripts/detection.py`` in isolation."""
    path = REPO_ROOT / "skill" / "code-review" / "scripts" / "detection.py"
    before_path = list(sys.path)
    before_modules = set(sys.modules)
    try:
        spec = importlib.util.spec_from_file_location(
            "_hyphen_detection", path
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = before_path
        for name in list(sys.modules):
            if name not in before_modules:
                del sys.modules[name]


class TestBothDetectionCopiesParity:
    def test_hyphen_copy_resolves_project_local(self, tmp_path: Path):
        hyphen = _load_hyphen_detection()
        proj = _project(tmp_path, local=True)
        with patch("shutil.which", return_value=None):
            result = hyphen.probe_linter("eslint", str(proj / "src"))
        assert result["available"] is True
        assert result["source"] == "project-local"
        assert result["command"].endswith("node_modules/.bin/eslint")

    def test_resolution_logic_is_identical(self):
        hyphen = _load_hyphen_detection()
        assert inspect.getsource(
            hyphen.resolve_project_local
        ) == inspect.getsource(detection.resolve_project_local)
        assert inspect.getsource(
            hyphen.probe_linter
        ) == inspect.getsource(detection.probe_linter)
