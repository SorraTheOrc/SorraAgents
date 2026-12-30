"""Ruff rule selection must be deterministic, not ruff-version dependent.

Work item SA-0MY3W8HZT006U9QQ. Without a committed ruff config the audit's
code-quality scan runs ``ruff check`` with no explicit ``--select``, so it
inherits the installed ruff version's built-in default rule set (413 rules in
ruff 0.16.0, including stylistic I001/ISC004/B023). That produced a stream of
low-value false-positive producer-decision chores.

These tests pin:

* a config-less project receives the deterministic fallback
  ``--select E4,E7,E9,F`` in BOTH the check and fix-mode command builders;
* a project config that sets an explicit ``select`` / ``extend-select`` is
  respected (no ``--select`` override);
* a ``per-file-ignores``-only config (created by audit remediation) still
  receives the fallback, so remediation cannot re-expand the rule set;
* the committed root ``ruff.toml`` selects the curated baseline and marks the
  repo's packages first-party for isort;
* both shipped ``linter_runner`` copies behave identically.
"""

from __future__ import annotations

import importlib.util
import inspect
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from code_review.scripts import linter_runner  # noqa: E402

#: Deterministic fallback selection (ruff's long-standing stable default).
EXPECTED_FALLBACK_SELECT = "E4,E7,E9,F"

#: First-party packages the root config must classify for isort.
REQUIRED_FIRST_PARTY = ("shared", "skill", "scripts", "code_review", "tests")

#: Producer-approved E402 relaxation (SA-0MY4F94HH008NMZI, Option A): test
#: modules run a ``sys.path`` bootstrap before their first-party imports, so the
#: ordering is structural. The per-file ignore must stay confined to test
#: modules so production-code E402 findings remain visible.
EXPECTED_E402_IGNORE_PATTERNS = ("skill/*/tests/*.py", "tests/*.py")

#: A bootstrap shape ruff's E402 flags under ``--isolated``.
E402_BOOTSTRAP_SOURCE = (
    "import sys\n"
    "from pathlib import Path\n"
    "\n"
    "REPO_ROOT = Path(__file__).resolve().parents[1]\n"
    "if str(REPO_ROOT) in sys.path:\n"
    "    sys.path.remove(str(REPO_ROOT))\n"
    "sys.path.insert(0, str(REPO_ROOT))\n"
    "\n"
    "import json\n"
)


def _mock_result(returncode: int = 0, stdout: str = "[]", stderr: str = ""):
    result = MagicMock(spec=subprocess.CompletedProcess)
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = stderr
    return result


class _RecordingRunner:
    """Runner stub that records every constructed command."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, cmd):
        self.calls.append(list(cmd))
        return _mock_result()


def _load_hyphen_copy():
    """Load skill/code-review/scripts/linter_runner.py in isolation."""
    path = REPO_ROOT / "skill" / "code-review" / "scripts" / "linter_runner.py"
    before_path = list(sys.path)
    before_modules = set(sys.modules)
    try:
        spec = importlib.util.spec_from_file_location(
            "_hyphen_linter_runner_rules", path
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = before_path
        for name in list(sys.modules):
            if name not in before_modules:
                del sys.modules[name]


@pytest.fixture
def modules():
    """Both shipped copies of linter_runner."""
    return [linter_runner, _load_hyphen_copy()]


def _recorded_ruff_calls(module, root: Path, fix: bool = False):
    """Run a ruff command builder and return the recorded commands."""
    runner = _RecordingRunner()
    kwargs = {} if "files" not in inspect.signature(
        module._run_ruff_fix_mode if fix else module._run_ruff_check
    ).parameters else {"files": None}
    if fix:
        module._run_ruff_fix_mode(root, runner, **kwargs)
    else:
        module._run_ruff_check(root, runner, **kwargs)
    return runner.calls


def _project(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _fallback_select_in(cmd: list[str]) -> bool:
    if "--select" not in cmd:
        return False
    return cmd[cmd.index("--select") + 1] == EXPECTED_FALLBACK_SELECT


class TestDeterministicFallbackSelection:
    def test_configless_project_gets_fallback_select(self, modules, tmp_path):
        root = _project(tmp_path)
        for module in modules:
            calls = _recorded_ruff_calls(module, root)
            assert calls, "expected a ruff check invocation"
            assert _fallback_select_in(calls[0]), (
                f"{module.__name__}: missing deterministic fallback select: "
                f"{calls[0]}"
            )

    def test_explicit_file_scope_gets_fallback_select(self, tmp_path):
        root = _project(tmp_path)
        (root / "src").mkdir()
        (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        runner = _RecordingRunner()
        linter_runner._run_ruff_check(root, runner, files=["src/app.py"])
        assert runner.calls
        assert _fallback_select_in(runner.calls[0])
        runner = _RecordingRunner()
        linter_runner._run_ruff_fix_mode(
            root, runner, files=["src/app.py"]
        )
        assert runner.calls
        for cmd in runner.calls:
            assert _fallback_select_in(cmd)

    def test_fix_mode_gets_fallback_select(self, modules, tmp_path):
        root = _project(tmp_path)
        for module in modules:
            calls = _recorded_ruff_calls(module, root, fix=True)
            assert calls, "expected a ruff fix invocation"
            for cmd in calls:
                assert _fallback_select_in(cmd), (
                    f"{module.__name__}: fix-mode missing fallback select: {cmd}"
                )

    def test_explicit_select_in_ruff_toml_is_respected(self, modules, tmp_path):
        root = _project(tmp_path)
        (root / "ruff.toml").write_text(
            '[lint]\nselect = ["F"]\n', encoding="utf-8"
        )
        for module in modules:
            cmd = _recorded_ruff_calls(module, root)[0]
            assert "--select" not in cmd, (
                f"{module.__name__}: override of explicit ruff.toml select: {cmd}"
            )

    def test_explicit_extend_select_in_pyproject_is_respected(
        self, modules, tmp_path
    ):
        root = _project(tmp_path)
        (root / "pyproject.toml").write_text(
            '[tool.ruff]\nextend-select = ["B"]\n', encoding="utf-8"
        )
        for module in modules:
            cmd = _recorded_ruff_calls(module, root)[0]
            assert "--select" not in cmd

    def test_explicit_select_in_setup_cfg_is_respected(self, modules, tmp_path):
        root = _project(tmp_path)
        (root / "setup.cfg").write_text("[ruff]\nselect = E\n", encoding="utf-8")
        for module in modules:
            cmd = _recorded_ruff_calls(module, root)[0]
            assert "--select" not in cmd

    def test_per_file_ignores_only_config_still_gets_fallback(
        self, modules, tmp_path
    ):
        root = _project(tmp_path)
        (root / "ruff.toml").write_text(
            '[per-file-ignores]\n"x.py" = ["F401"]\n', encoding="utf-8"
        )
        for module in modules:
            cmd = _recorded_ruff_calls(module, root)[0]
            assert _fallback_select_in(cmd), (
                f"{module.__name__}: per-file-ignores-only config must still "
                f"get the fallback select: {cmd}"
            )

    def test_unparseable_config_is_not_overridden(self, modules, tmp_path):
        root = _project(tmp_path)
        (root / "ruff.toml").write_text("[[[not toml", encoding="utf-8")
        for module in modules:
            cmd = _recorded_ruff_calls(module, root)[0]
            assert "--select" not in cmd, (
                f"{module.__name__}: parse error must fail open, not override: {cmd}"
            )


class TestCommittedRepoRuffConfig:
    def test_root_ruff_toml_curates_selection_and_first_party(self):
        config_path = REPO_ROOT / "ruff.toml"
        assert config_path.is_file(), "root ruff.toml must be committed"
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
        select = data.get("lint", {}).get("select")
        assert select == ["E4", "E7", "E9", "F"], (
            f"unexpected curated select: {select!r}"
        )
        known = data.get("lint", {}).get("isort", {}).get("known-first-party", [])
        missing = [pkg for pkg in REQUIRED_FIRST_PARTY if pkg not in known]
        assert not missing, f"known-first-party missing: {missing}"


class TestTestBootstrapE402PerFileIgnore:
    """SA-0MY4F94HH008NMZI — E402 exemption scoped to test modules only."""

    def test_e402_per_file_ignore_is_scoped_to_test_modules_only(self):
        config_path = REPO_ROOT / "ruff.toml"
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
        ignores = data.get("lint", {}).get("per-file-ignores", {})
        e402_patterns = {
            pattern for pattern, rules in ignores.items() if "E402" in rules
        }
        assert e402_patterns == set(EXPECTED_E402_IGNORE_PATTERNS), (
            "E402 per-file-ignores must stay confined to the test-bootstrap "
            f"patterns {sorted(EXPECTED_E402_IGNORE_PATTERNS)}; got "
            f"{sorted(e402_patterns)}"
        )

    def test_config_suppresses_e402_in_test_modules_but_not_production(
        self, tmp_path
    ):
        ruff = shutil.which("ruff")
        if ruff is None:
            pytest.skip("ruff is not installed")
        shutil.copy(REPO_ROOT / "ruff.toml", tmp_path / "ruff.toml")
        for relative in (
            "tests/test_sample.py",
            "skill/demo/tests/test_sample.py",
            "skill/demo/scripts/run.py",
        ):
            path = tmp_path / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(E402_BOOTSTRAP_SOURCE, encoding="utf-8")
        result = subprocess.run(
            [ruff, "check", "--select", "E402", "--output-format", "concise", "."],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode in (0, 1), result.stderr
        reported = {
            line.split(":", 1)[0]
            for line in result.stdout.splitlines()
            if ": E402 " in line
        }
        assert "skill/demo/scripts/run.py" in reported, (
            f"production E402 must stay visible; got {sorted(reported)}"
        )
        assert not any("tests/" in path for path in reported), (
            f"test-bootstrap E402 must be suppressed; got {sorted(reported)}"
        )

    def test_repo_has_no_e402_findings_in_test_modules(self):
        ruff = shutil.which("ruff")
        if ruff is None:
            pytest.skip("ruff is not installed")
        result = subprocess.run(
            [ruff, "check", "--select", "E402", "--output-format", "concise", "."],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode in (0, 1), result.stderr
        test_findings = [
            line
            for line in result.stdout.splitlines()
            if ": E402 " in line
            and (
                line.startswith("tests/")
                or "/tests/" in line.split(":", 1)[0]
            )
        ]
        assert not test_findings, (
            "test modules must have zero E402 findings under the committed "
            f"ruff.toml; got {test_findings[:5]}"
        )
