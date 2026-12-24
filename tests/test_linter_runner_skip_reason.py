"""Linter runners report *why* they were skipped (SA-0MXAQVN96002M843).

A probe that fails, a project with no matching language files, and an eslint
invocation that cannot find a configuration all used to look identical to a
clean scan (empty findings, no explanation). Each runner now returns an
additive ``skip`` key carrying a machine-readable ``reason`` and invokes the
resolved command (project-local binary, else the ``PATH`` binary) rather than
a bare linter name.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from code_review.scripts import detection, linter_runner


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    detection.probe_cache_clear()
    yield
    detection.probe_cache_clear()


def _mock_result(returncode: int = 0, stdout: str = "[]", stderr: str = ""):
    result = MagicMock(spec=subprocess.CompletedProcess)
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = stderr
    return result


class _RecordingRunner:
    def __init__(self, returncode: int = 0, stdout: str = "[]", stderr: str = ""):
        self.calls: list[list[str]] = []
        self._returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    def __call__(self, cmd, cwd=None):
        self.calls.append(list(cmd))
        return _mock_result(self._returncode, self._stdout, self._stderr)


def _unavailable_probe(name: str, project_root=None) -> dict[str, Any]:
    return {
        "name": name,
        "available": False,
        "source": None,
        "command": None,
        "reason": "linter_unavailable",
    }


def _shim(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho shim\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class TestProbeUnavailableSkipReason:
    def test_ruff_unavailable(self, tmp_path: Path):
        with patch.object(linter_runner, "probe_linter", _unavailable_probe):
            result = linter_runner.run_ruff(tmp_path)
        assert result["findings"] == []
        assert result["fixes_applied"] is False
        assert result["skip"] == {"reason": "linter_unavailable"}

    def test_eslint_unavailable(self, tmp_path: Path):
        with patch.object(linter_runner, "probe_linter", _unavailable_probe):
            result = linter_runner.run_eslint(tmp_path)
        assert result["skip"] == {"reason": "linter_unavailable"}

    def test_markdownlint_unavailable(self, tmp_path: Path):
        with patch.object(linter_runner, "probe_linter", _unavailable_probe):
            result = linter_runner.run_markdownlint(tmp_path)
        assert result["skip"] == {"reason": "linter_unavailable"}

    def test_dotnet_format_unavailable(self, tmp_path: Path):
        with patch.object(linter_runner, "probe_linter", _unavailable_probe):
            result = linter_runner.run_dotnet_format(tmp_path)
        assert result["skip"] == {"reason": "linter_unavailable"}

    def test_shellcheck_unavailable(self, tmp_path: Path):
        with patch.object(linter_runner, "probe_linter", _unavailable_probe):
            result = linter_runner.run_shellcheck(tmp_path)
        assert result["findings"] == []
        assert result["skip"] == {"reason": "linter_unavailable"}


class TestNoMatchingFilesSkipReason:
    def test_ruff_without_python_files(self, tmp_path: Path):
        (tmp_path / "README.md").write_text("# hi\n", encoding="utf-8")
        with patch.object(
            linter_runner,
            "probe_linter",
            lambda name, project_root=None: {
                "name": name, "available": True, "command": "ruff",
            },
        ):
            result = linter_runner.run_ruff(tmp_path)
        assert result["findings"] == []
        assert result["skip"] == {"reason": "no_matching_files"}

    def test_eslint_without_js_or_ts_files(self, tmp_path: Path):
        (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
        with patch.object(
            linter_runner,
            "probe_linter",
            lambda name, project_root=None: {
                "name": name, "available": True, "command": "eslint",
            },
        ):
            result = linter_runner.run_eslint(tmp_path)
        assert result["findings"] == []
        assert result["skip"] == {"reason": "no_matching_files"}

    def test_markdownlint_without_markdown_files(self, tmp_path: Path):
        (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
        with patch.object(
            linter_runner,
            "probe_linter",
            lambda name, project_root=None: {
                "name": name, "available": True, "command": "markdownlint",
            },
        ):
            result = linter_runner.run_markdownlint(tmp_path)
        assert result["findings"] == []
        assert result["skip"] == {"reason": "no_matching_files"}


class TestEslintConfigMissingSkipReason:
    def test_exit_two_with_missing_config_stderr(self, tmp_path: Path):
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "app.ts").write_text("export {};\n", encoding="utf-8")
        runner = _RecordingRunner(
            returncode=2,
            stdout="",
            stderr=(
                "ESLint couldn't find a configuration file. To set up a "
                "configuration file for this project"
            ),
        )
        with patch.object(
            linter_runner,
            "probe_linter",
            lambda name, project_root=None: {
                "name": name, "available": True, "command": "eslint",
            },
        ):
            result = linter_runner.run_eslint(
                tmp_path, runner=runner, files=["src/app.ts"]
            )
        assert result["findings"] == []
        assert result["skip"] == {"reason": "config_missing"}

    def test_exit_two_alternate_marker(self, tmp_path: Path):
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "app.ts").write_text("export {};\n", encoding="utf-8")
        runner = _RecordingRunner(
            returncode=2,
            stdout="",
            stderr="No configuration file found for eslint",
        )
        with patch.object(
            linter_runner,
            "probe_linter",
            lambda name, project_root=None: {
                "name": name, "available": True, "command": "eslint",
            },
        ):
            result = linter_runner.run_eslint(
                tmp_path, runner=runner, files=["src/app.ts"]
            )
        assert result["skip"] == {"reason": "config_missing"}

    def test_ordinary_clean_run_has_no_skip(self, tmp_path: Path):
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "app.ts").write_text("export {};\n", encoding="utf-8")
        runner = _RecordingRunner(returncode=0, stdout="[]")
        with patch.object(
            linter_runner,
            "probe_linter",
            lambda name, project_root=None: {
                "name": name, "available": True, "command": "eslint",
            },
        ):
            result = linter_runner.run_eslint(
                tmp_path, runner=runner, files=["src/app.ts"]
            )
        assert result["findings"] == []
        assert "skip" not in result


class TestResolvedCommandIsInvoked:
    def test_eslint_project_local_binary_is_invoked(self, tmp_path: Path):
        proj = tmp_path / "proj"
        (proj / "src").mkdir(parents=True)
        (proj / "src" / "app.ts").write_text("export const x = 1;\n", encoding="utf-8")
        shim = _shim(proj / "node_modules" / ".bin" / "eslint")
        runner = _RecordingRunner(returncode=0, stdout="[]")
        with patch("shutil.which", return_value=None):
            result = linter_runner.run_eslint(
                proj, runner=runner, files=["src/app.ts"]
            )
        assert runner.calls, "expected eslint to be invoked"
        assert Path(runner.calls[0][0]).resolve() == shim.resolve()
        assert "skip" not in result

    def test_eslint_fix_mode_uses_resolved_binary(self, tmp_path: Path):
        proj = tmp_path / "proj"
        (proj / "src").mkdir(parents=True)
        (proj / "src" / "app.ts").write_text("export const x = 1;\n", encoding="utf-8")
        shim = _shim(proj / "node_modules" / ".bin" / "eslint")
        runner = _RecordingRunner(returncode=0, stdout="[]")
        with patch("shutil.which", return_value=None):
            linter_runner.run_eslint(proj, runner=runner, fix=True, files=["src/app.ts"])
        assert runner.calls
        assert all(
            Path(call[0]).resolve() == shim.resolve() for call in runner.calls
        )

    def test_ruff_uses_probe_command(self, tmp_path: Path):
        (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
        runner = _RecordingRunner()
        with patch.object(
            linter_runner,
            "probe_linter",
            lambda name, project_root=None: {
                "name": name,
                "available": True,
                "source": "project-local",
                "command": "/opt/proj/node_modules/.bin/ruff",
                "reason": "project_local",
            },
        ):
            linter_runner.run_ruff(tmp_path, runner=runner)
        assert runner.calls
        assert runner.calls[0][0] == "/opt/proj/node_modules/.bin/ruff"

    def test_shellcheck_uses_probe_command(self, tmp_path: Path):
        (tmp_path / "script.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        runner = _RecordingRunner(returncode=0, stdout="")
        with patch.object(
            linter_runner,
            "probe_linter",
            lambda name, project_root=None: {
                "name": name,
                "available": True,
                "source": "project-local",
                "command": "/opt/bin/shellcheck",
            },
        ):
            linter_runner.run_shellcheck(tmp_path, runner=runner)
        assert runner.calls
        assert runner.calls[0][0] == "/opt/bin/shellcheck"

    def test_probe_result_without_command_falls_back_to_name(self, tmp_path: Path):
        """Legacy one-key probe doubles keep working."""
        (tmp_path / "main.py").write_text("x = 1\n", encoding="utf-8")
        runner = _RecordingRunner()
        with patch.object(
            linter_runner,
            "probe_linter",
            lambda name: {"name": name, "available": True},
        ):
            linter_runner.run_ruff(tmp_path, runner=runner)
        assert runner.calls
        assert runner.calls[0][0] == "ruff"


def _load_hyphen_runner():
    """Load ``skill/code-review/scripts/linter_runner.py`` in isolation."""
    path = REPO_ROOT / "skill" / "code-review" / "scripts" / "linter_runner.py"
    before_path = list(sys.path)
    before_modules = set(sys.modules)
    try:
        spec = importlib.util.spec_from_file_location(
            "_hyphen_linter_runner_skip", path
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = before_path
        for name in list(sys.modules):
            if name not in before_modules:
                del sys.modules[name]


class TestBothLinterRunnerCopiesSkipReasons:
    def test_hyphen_copy_reports_unavailable_skip(self, tmp_path: Path):
        hyphen = _load_hyphen_runner()
        with patch.object(hyphen, "probe_linter", _unavailable_probe):
            result = hyphen.run_ruff(tmp_path)
        assert result["skip"] == {"reason": "linter_unavailable"}

    def test_hyphen_copy_invokes_project_local_eslint(self, tmp_path: Path):
        hyphen = _load_hyphen_runner()
        proj = tmp_path / "proj"
        (proj / "src").mkdir(parents=True)
        (proj / "src" / "app.ts").write_text("export {};\n", encoding="utf-8")
        shim = _shim(proj / "node_modules" / ".bin" / "eslint")
        runner = _RecordingRunner(returncode=0, stdout="[]")
        with patch.object(hyphen, "detect_languages", lambda root: ["typescript"]):
            hyphen.run_eslint(proj, runner=runner)
        assert runner.calls
        assert Path(runner.calls[0][0]).resolve() == shim.resolve()

    def test_both_copies_share_skip_reason_constants(self):
        hyphen = _load_hyphen_runner()
        for name in (
            "SKIP_LINTER_UNAVAILABLE",
            "SKIP_NO_MATCHING_FILES",
            "SKIP_CONFIG_MISSING",
        ):
            assert getattr(hyphen, name) == getattr(linter_runner, name)
