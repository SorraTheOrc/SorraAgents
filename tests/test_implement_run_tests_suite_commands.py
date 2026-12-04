"""Tests: implement.py's run_tests() delegates suite resolution to the test skill.

Contract (WL-0MUL6LCE00042MB0): ``implement.py finish`` previously preferred
pytest whenever the repo contained pytest-style files, silently ignoring the
canonical full suite declared in ``.pi/test-config.json`` ``suiteCommands``
(e.g. ContextHub's vitest commands). ``run_tests()`` now delegates to the test
skill's ``full_suite_commands`` (the single source of truth: extension
``suiteCommands`` first, then convention detection) and to
``changed_scope_commands`` for changed-file scope.

Acceptance criteria covered:

- AC1: declared ``suiteCommands`` is the primary list — no convention fallback
  when present (including an explicitly empty list).
- AC2: ``run_tests()`` resolves commands via ``full_suite_commands``.
- AC3: ``scope="changed"`` uses the test skill's selector when available and
  falls back to the full suite with a logged warning otherwise.
- AC4: repos without ``suiteCommands`` keep working through the test skill's
  own convention detection; a partial install degrades to the legacy path.

Changed-scope convergence (SA-0MWGB34C5005COAY, parent SA-0MVEJIHIG003WTH9
AC3): ``implement.py._run_changed_scope_selection`` and the test skill's
public ``changed_scope_selection`` must select the exact same command set for
the same changed files — including a multi-group change set (every matched
group's commands, never a single truncated pick) and the ``None`` full-suite
fallback. The runner is mocked at the ``guarded_run_all`` seam so the test
observes the commands implement.py would actually execute.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_IMPLEMENT_PY = _REPO_ROOT / "skill" / "implement" / "scripts" / "implement.py"

CLI_CMD = "npm --silent test -- tests/cli"
UNIT_CMD = "npm --silent test -- tests/unit"
SCOPED_CMD = "pytest -q -r a --disable-warnings tests/test_foo.py"


def _load_implement() -> object:
    """Import implement.py as a module (mirrors the canonical test loaders)."""
    spec = importlib.util.spec_from_file_location(
        "implement_under_test_suite_commands", str(_IMPLEMENT_PY),
    )
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "implement_scripts"
    sys.modules["implement_under_test_suite_commands"] = mod
    spec.loader.exec_module(mod)
    return mod


def _canned_run(exit_code: int, stdout: str = "") -> dict:
    """A run_cached result shaped like skill.test_cache.run_cached returns."""
    return {
        "stdout": stdout,
        "stderr": "",
        "exit_code": exit_code,
        "completed_at": 0.0,
        "command": "test",
        "git_state": "test",
        "cached": True,
    }


def _write_suite_commands(repo: Path, commands: list[str]) -> None:
    (repo / ".pi").mkdir()
    (repo / ".pi" / "test-config.json").write_text(
        json.dumps({"suiteCommands": commands}), encoding="utf-8",
    )


def _record_runs(mod: object, monkeypatch: pytest.MonkeyPatch, codes=None) -> list[str]:
    """Patch the canonical guard-owning runner and record the commands it runs.

    ``run_tests()`` now delegates suite execution to the test skill's
    ``guarded_run_all`` (SA-0MUH1MJL6003767Q), so the delegation boundary —
    not ``run_cached`` — is the observable seam for the test-skill path.
    This stub records the flat command list the delegation was asked to run
    and returns a canned ``run_all``-shaped result.

    ``codes`` may be an int (same code for the whole run) or a callable
    taking the recorded command index. Default is exit code 0.
    """
    captured: list[str] = []

    def fake_guarded_run_all(
        cwd=None,
        timeout=600,
        *,
        commands=None,
        scope="full",
        base_ref="origin/dev",
        use_cache=True,
        **kwargs,
    ) -> dict:
        cmds = list(commands or [])
        captured.extend(cmds)
        exit_code = 0
        if codes is not None:
            exit_code = codes(len(captured) - 1) if callable(codes) else codes
        return {
            "success": exit_code == 0,
            "suites": {
                "all": {
                    "returncode": exit_code,
                    "success": exit_code == 0,
                    "failures": [],
                }
            },
            "failures": [],
            "notices": [],
            "scope": scope,
            "type": "full",
            "resolved_scopes": [scope],
        }

    monkeypatch.setattr(mod, "_guarded_run_all", fake_guarded_run_all)
    return captured


class TestSuiteCommandsArePrimary:
    def test_full_scope_runs_all_declared_suite_commands(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC1/AC2: both declared commands run, not a detected pytest suite."""
        repo = tmp_path / "repo"
        repo.mkdir()
        _write_suite_commands(repo, [CLI_CMD, UNIT_CMD])
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        result = mod.run_tests(str(repo), scope="full")

        assert captured == [CLI_CMD, UNIT_CMD], f"got {captured}"
        assert result["success"] is True
        assert result["scope"] == "full"

    def test_full_scope_ignores_pytest_even_when_pytest_files_exist(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC1: suiteCommands wins over convention detection — no pytest run."""
        repo = tmp_path / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests" / "test_thing.py").write_text("def test_x(): pass\n")
        _write_suite_commands(repo, [CLI_CMD, UNIT_CMD])
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        mod.run_tests(str(repo), scope="full")

        assert captured == [CLI_CMD, UNIT_CMD], f"got {captured}"
        assert all("pytest" not in c for c in captured)

    def test_multiple_commands_combine_and_first_failure_blocks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failure in any suite command blocks; the aggregate reports it."""
        repo = tmp_path / "repo"
        repo.mkdir()
        _write_suite_commands(repo, [CLI_CMD, UNIT_CMD])
        mod = _load_implement()
        _record_runs(
            mod, monkeypatch,
            codes=lambda i: 0 if i == 0 else 1,
        )

        result = mod.run_tests(str(repo), scope="full")

        assert result["success"] is False
        assert result["exit_code"] == 1
        assert result["scope"] == "full"

    def test_empty_suite_commands_skips_without_convention_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC1: an explicitly-empty suiteCommands means 'no runnable suite'."""
        repo = tmp_path / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests" / "test_thing.py").write_text("def test_x(): pass\n")
        _write_suite_commands(repo, [])
        mod = _load_implement()

        def _fail(*args, **kwargs):
            raise AssertionError("run_cached must not be called for an empty suite")

        monkeypatch.setattr(mod, "run_cached", _fail)

        result = mod.run_tests(str(repo), scope="full")

        assert result["skipped"] is True
        assert result["success"] is True


class TestChangedScope:
    def test_changed_scope_with_suite_commands_warns_and_runs_full(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        """A non-git repo with no selectable changes falls back to the full
        suite.

        Declared ``suiteCommands`` is NOT the reason for the fallback any
        more — they define the full suite only and never disable selection
        (SA-0MVL7YOMJ006UMDO); here nothing is selectable at all.
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        _write_suite_commands(repo, [CLI_CMD, UNIT_CMD])
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        with caplog.at_level("WARNING"):
            result = mod.run_tests(str(repo), scope="changed")

        assert captured == [CLI_CMD, UNIT_CMD], f"got {captured}"
        assert result["scope"] == "full"
        assert any(
            "changed-scope selection unavailable" in rec.getMessage()
            for rec in caplog.records
        )

    def test_changed_scope_uses_selector_when_available(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC3: the test skill's changed-file selector drives scoped runs."""
        repo = tmp_path / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests" / "test_thing.py").write_text("def test_x(): pass\n")
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)
        monkeypatch.setattr(
            mod, "_changed_scope_commands", lambda *a, **k: [SCOPED_CMD]
        )

        result = mod.run_tests(str(repo), scope="changed")

        assert captured == [SCOPED_CMD], f"got {captured}"
        assert result["scope"] == "changed"

    def test_changed_scope_runs_non_pytest_selection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SA-0MVL7YOMJ006UMDO: a vitest/TS (or group) selection runs and is
        reported as scope 'changed' — it is no longer dropped because it is
        not a pytest command."""
        repo = tmp_path / "repo"
        repo.mkdir()
        _write_suite_commands(repo, [CLI_CMD, UNIT_CMD])
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)
        vitest_cmd = "npx --no-install vitest run tests/cli/foo.test.ts"
        monkeypatch.setattr(
            mod, "_changed_scope_commands", lambda *a, **k: [vitest_cmd]
        )

        result = mod.run_tests(str(repo), scope="changed")

        assert captured == [vitest_cmd], f"got {captured}"
        assert result["scope"] == "changed"

    def test_changed_scope_fallback_warning_names_specific_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        """The fallback warning carries the selector's specific reason."""
        from types import SimpleNamespace

        repo = tmp_path / "repo"
        repo.mkdir()
        _write_suite_commands(repo, [CLI_CMD, UNIT_CMD])
        mod = _load_implement()
        _record_runs(mod, monkeypatch)
        monkeypatch.setattr(mod, "_changed_scope_commands", lambda *a, **k: None)
        monkeypatch.setattr(
            mod,
            "_changed_scope_selection",
            lambda *a, **k: SimpleNamespace(
                reason="no matching group and no convention-matched test files"
            ),
        )

        with caplog.at_level("WARNING"):
            mod.run_tests(str(repo), scope="changed")

        assert any(
            "changed-scope selection unavailable" in rec.getMessage()
            and "no matching group" in rec.getMessage()
            for rec in caplog.records
        )

    def test_legacy_pytest_path_fallback_warning_names_specific_reason(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        """The legacy pytest-only fallback names the selector's specific
        reason too, instead of the old generic list that still claimed a
        declared ``suiteCommands`` disabled selection (which it no longer
        does — AC B4)."""
        from types import SimpleNamespace

        repo = tmp_path / "repo"
        repo.mkdir()
        mod = _load_implement()
        _record_runs(mod, monkeypatch)
        # Force the legacy branch: no resolved suite, pytest tooling, no
        # group match and no pytest-scoped selection.
        monkeypatch.setattr(mod, "_resolve_full_suite_commands", lambda *a, **k: None)
        monkeypatch.setattr(mod, "_detect_test_tooling", lambda *a, **k: "pytest")
        monkeypatch.setattr(mod, "_run_group_from_changed_files", lambda *a, **k: None)
        monkeypatch.setattr(mod, "_run_changed_scope_pytest", lambda *a, **k: None)
        monkeypatch.setattr(
            mod,
            "_changed_scope_selection",
            lambda *a, **k: SimpleNamespace(
                reason="no changed source or test files"
            ),
        )

        with caplog.at_level("WARNING"):
            mod.run_tests(str(repo), scope="changed")

        messages = [rec.getMessage() for rec in caplog.records]
        assert any(
            "changed-scope selection unavailable" in message
            and "no changed source or test files" in message
            for message in messages
        ), messages
        assert not any("custom suiteCommands" in message for message in messages)


class TestConventionDetectionDelegation:
    def test_pytest_convention_delegates_to_full_suite_commands(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2/AC4: convention detection now resolves via the test skill."""
        repo = tmp_path / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests" / "test_thing.py").write_text("def test_x(): pass\n")
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        result = mod.run_tests(str(repo), scope="full")

        assert captured == [mod.PYTEST_CMD], f"got {captured}"
        assert result["tooling"] == "suite"

    def test_npm_convention_delegates_to_full_suite_commands(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2/AC4: an npm-only repo resolves to the canonical npm command."""
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / "package.json").write_text(
            json.dumps({"scripts": {"test": "vitest run"}}), encoding="utf-8",
        )
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        mod.run_tests(str(repo), scope="full")

        assert captured == [mod.NPM_TEST_CMD], f"got {captured}"

    def test_node_suite_dirs_delegate_to_full_suite_commands(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2/AC4: node suite dirs resolve to node --test commands."""
        repo = tmp_path / "repo"
        (repo / "tests" / "node").mkdir(parents=True)
        (repo / "tests" / "node" / "thing.test.mjs").write_text("// test\n")
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        mod.run_tests(str(repo), scope="full")

        assert captured == ['node --test "tests/node/**/*.mjs"'], f"got {captured}"


class TestGracefulDegradation:
    def test_partial_install_falls_back_to_legacy_detection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC4: without the test skill, the legacy convention path still runs."""
        repo = tmp_path / "repo"
        repo.mkdir()
        mod = _load_implement()
        monkeypatch.setattr(mod, "_full_suite_commands", None)
        monkeypatch.setattr(mod, "_detect_test_tooling", lambda cwd: "pytest")
        captured: list[str] = []

        def fake_run_cached(command: str, **kwargs) -> dict:
            captured.append(command)
            return _canned_run(0)

        monkeypatch.setattr(mod, "run_cached", fake_run_cached)

        result = mod.run_tests(str(repo), scope="full")

        assert captured == [mod.PYTEST_CMD], f"got {captured}"
        assert result["tooling"] == "pytest"


class TestResolveFullSuiteCommands:
    def test_declared_suite_commands_returned_verbatim(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _write_suite_commands(repo, [CLI_CMD, UNIT_CMD])
        mod = _load_implement()

        assert mod._resolve_full_suite_commands(str(repo)) == [CLI_CMD, UNIT_CMD]

    def test_declared_empty_list_returns_empty(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _write_suite_commands(repo, [])
        mod = _load_implement()

        assert mod._resolve_full_suite_commands(str(repo)) == []

    def test_undeclared_empty_returns_none(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        mod = _load_implement()

        assert mod._resolve_full_suite_commands(str(repo)) is None


# ---------------------------------------------------------------------------
# Changed-scope convergence: implement.py selector vs run_tests.py selector
# ---------------------------------------------------------------------------

#: Three skill groups mirroring this repository's cross-skill layout. A change
#: touching one file in each group's ``paths`` must select all three commands
#: from both selectors (never a single arbitrary pick).
_MULTI_GROUP_CONFIG = {
    "groups": {
        "audit": {
            "commands": ["pytest -q -r a --disable-warnings skill/audit/tests/"],
            "paths": ["skill/audit/**"],
        },
        "implement": {
            "commands": [
                "pytest -q -r a --disable-warnings skill/implement/tests/"
            ],
            "paths": ["skill/implement/**"],
        },
        "test": {
            "commands": ["pytest -q -r a --disable-warnings skill/test/tests/"],
            "paths": ["skill/test/**"],
        },
    },
}


def _make_group_repo(tmp_path: Path, config: dict) -> Path:
    """Create a hermetic git repo on ``dev`` declaring *config* test groups.

    Every group gets a script and a test directory under ``skill/<name>/`` so
    a change to its script matches the group's ``paths``. The tree is committed
    as the ``dev`` baseline; callers then dirty files to create the change set
    ``compute_changed_files`` observes.
    """
    from shared.git_sandbox import commit_all, init_repo

    repo = tmp_path / "repo"
    for name in config["groups"]:
        (repo / "skill" / name / "scripts").mkdir(parents=True)
        (repo / "skill" / name / "tests").mkdir()
        (repo / "skill" / name / "scripts" / f"{name}.py").write_text("x = 1\n")
        (repo / "skill" / name / "tests" / f"test_{name}.py").write_text("\n")
    (repo / "pytest.ini").write_text("[pytest]\n")
    (repo / ".pi").mkdir()
    (repo / ".pi" / "test-config.json").write_text(json.dumps(config))
    (repo / "README.md").write_text("# repo\n")
    init_repo(repo)
    commit_all(repo, "initial")
    return repo


class TestChangedScopeConvergence:
    """Both selectors must agree for every changed-file shape.

    ``changed_scope_selection`` is the test skill's public single source of
    truth (``run_tests.py --scope changed``);
    ``_run_changed_scope_selection`` is what ``implement.py`` executes for a
    changed-scope finish gate. Mocking ``_guarded_run_all`` (the actual
    runner seam) exposes exactly which commands implement.py would run, so the
    assertion compares real selections rather than an internal helper.
    """

    def test_multi_group_change_set_runs_every_group_command(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC1: three matched groups run all three commands, identically."""
        from test.scripts.run_tests import changed_scope_selection

        repo = _make_group_repo(tmp_path, _MULTI_GROUP_CONFIG)
        for name in ("audit", "implement", "test"):
            (repo / "skill" / name / "scripts" / f"{name}.py").write_text(
                "x = 2\n"
            )

        expected = changed_scope_selection(repo, base_ref="dev").commands
        assert expected == [
            "pytest -q -r a --disable-warnings skill/audit/tests/",
            "pytest -q -r a --disable-warnings skill/implement/tests/",
            "pytest -q -r a --disable-warnings skill/test/tests/",
        ], expected

        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        run, reason = mod._run_changed_scope_selection(str(repo), base_ref="dev")

        assert captured == expected, f"got {captured}"
        assert len(captured) == 3, (
            "implement.py must not truncate a multi-group change to one group"
        )
        assert run is not None and run["success"] is True
        assert reason == "changed-scope selection available"

    def test_single_group_change_set_matches_selection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC2: a one-group change selects the identical single command."""
        from test.scripts.run_tests import changed_scope_selection

        config = {
            "groups": {
                "implement": {
                    "commands": [
                        "pytest -q -r a --disable-warnings skill/implement/tests/"
                    ],
                    "paths": ["skill/implement/**"],
                },
            },
        }
        repo = _make_group_repo(tmp_path, config)
        (repo / "skill" / "implement" / "scripts" / "implement.py").write_text(
            "x = 2\n"
        )

        expected = changed_scope_selection(repo, base_ref="dev").commands
        assert expected == [
            "pytest -q -r a --disable-warnings skill/implement/tests/"
        ], expected

        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        run, _reason = mod._run_changed_scope_selection(str(repo), base_ref="dev")

        assert captured == expected, f"got {captured}"
        assert run is not None and run["success"] is True

    def test_no_match_returns_none_from_both_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC3: a docs-only change selects nothing from either selector.

        ``changed_scope_selection`` returns ``None`` (the caller then runs the
        full suite), and implement.py must agree — it must not invent a
        command or run a stale selection.
        """
        from test.scripts.run_tests import changed_scope_selection

        repo = _make_group_repo(tmp_path, _MULTI_GROUP_CONFIG)
        (repo / "README.md").write_text("# repo — changed\n")

        assert changed_scope_selection(repo, base_ref="dev").commands is None

        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        run, reason = mod._run_changed_scope_selection(str(repo), base_ref="dev")

        assert run is None, run
        assert captured == [], (
            "no command may run when the selector returns no subset"
        )
        assert reason, "a specific fallback reason must be reported"


# ---------------------------------------------------------------------------
# Multi-group union inside implement.py (SA-0MWGB41O9003B3ZH)
# ---------------------------------------------------------------------------

#: Two groups declaring the *same* command over different paths, so a change
#: touching both must run the command exactly once (union de-duplication).
_OVERLAPPING_COMMAND = "pytest -q -r a --disable-warnings skill/shared/tests/"
_DUPLICATE_COMMAND_CONFIG = {
    "groups": {
        "alpha": {
            "commands": [_OVERLAPPING_COMMAND],
            "paths": ["skill/alpha/**"],
        },
        "beta": {
            "commands": [_OVERLAPPING_COMMAND],
            "paths": ["skill/beta/**"],
        },
    },
}

_IMPLEMENT_GROUP_CONFIG = {
    "groups": {
        "implement": {
            "commands": [
                "pytest -q -r a --disable-warnings skill/implement/tests/"
            ],
            "paths": ["skill/implement/**"],
        },
    },
}


class TestMultiGroupGroupSelection:
    """``_run_group_from_changed_files`` runs the whole matched-group union.

    The named-group path used to pick a single group
    (``select_single_group_from_changed_files``); a cross-skill change set
    must now run every matched group's commands, de-duplicated and in sorted
    group order (SA-0MUJKF2HP001BR51, SA-0MWGB41O9003B3ZH).
    """

    def test_multi_group_change_runs_every_group_command(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Three matched groups ⇒ all three commands, labelled as the union."""
        repo = _make_group_repo(tmp_path, _MULTI_GROUP_CONFIG)
        for name in ("audit", "implement", "test"):
            (repo / "skill" / name / "scripts" / f"{name}.py").write_text(
                "x = 2\n"
            )
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        result = mod._run_group_from_changed_files(str(repo), base_ref="dev")

        assert captured == [
            "pytest -q -r a --disable-warnings skill/audit/tests/",
            "pytest -q -r a --disable-warnings skill/implement/tests/",
            "pytest -q -r a --disable-warnings skill/test/tests/",
        ], f"got {captured}"
        assert result is not None, "a matched group must produce a run"
        assert result["tooling"] == "group:audit,implement,test"
        assert result["scope"] == "changed"

    def test_single_group_change_keeps_single_group_label(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A one-group change keeps the historical ``group:<name>`` label."""
        repo = _make_group_repo(tmp_path, _IMPLEMENT_GROUP_CONFIG)
        (repo / "skill" / "implement" / "scripts" / "implement.py").write_text(
            "x = 2\n"
        )
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        result = mod._run_group_from_changed_files(str(repo), base_ref="dev")

        assert captured == [
            "pytest -q -r a --disable-warnings skill/implement/tests/"
        ], f"got {captured}"
        assert result is not None
        assert result["tooling"] == "group:implement"

    def test_shared_command_across_groups_runs_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two groups declaring the same command run it once, not twice."""
        repo = _make_group_repo(tmp_path, _DUPLICATE_COMMAND_CONFIG)
        for name in ("alpha", "beta"):
            (repo / "skill" / name / "scripts" / f"{name}.py").write_text(
                "x = 2\n"
            )
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        result = mod._run_group_from_changed_files(str(repo), base_ref="dev")

        assert captured == [_OVERLAPPING_COMMAND], f"got {captured}"
        assert result is not None
        assert result["tooling"] == "group:alpha,beta"

    def test_matches_shared_selection_including_outside_group_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC3 convergence: the group path runs exactly what run_tests.py runs.

        A change set touching a matched group **and** a test file outside
        every group's ``paths`` must union in the file-level command too —
        implement.py must never run a narrower set than
        ``run_tests.py --scope changed``.
        """
        from test.scripts.run_tests import changed_scope_selection

        repo = _make_group_repo(tmp_path, _IMPLEMENT_GROUP_CONFIG)
        (repo / "tests").mkdir()
        (repo / "tests" / "test_extra.py").write_text("\n")
        from shared.git_sandbox import commit_all

        commit_all(repo, "add outside test")
        (repo / "skill" / "implement" / "scripts" / "implement.py").write_text(
            "x = 2\n"
        )
        (repo / "tests" / "test_extra.py").write_text("def test_extra(): pass\n")

        expected = changed_scope_selection(repo, base_ref="dev").commands
        assert expected and len(expected) == 2, expected

        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        mod._run_group_from_changed_files(str(repo), base_ref="dev")

        assert captured == expected, f"got {captured}"

    def test_no_matching_group_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A docs-only change selects no group: the caller falls back."""
        repo = _make_group_repo(tmp_path, _MULTI_GROUP_CONFIG)
        (repo / "README.md").write_text("# repo — changed\n")
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)

        result = mod._run_group_from_changed_files(str(repo), base_ref="dev")

        assert result is None
        assert captured == [], f"got {captured}"


class TestLegacyPytestScopeRunsWholeUnion:
    """``_run_changed_scope_pytest`` runs every pytest command in the union.

    The legacy pytest-only channel used to truncate the selection to
    ``pytest_cmds[0]``, silently dropping the other matched groups' suites
    (SA-0MWGB41O9003B3ZH).
    """

    def test_runs_every_pytest_command_from_the_union(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest_a = "pytest -q -r a --disable-warnings skill/audit/tests/"
        node_cmd = "node --test tests/node/x.test.mjs"
        pytest_b = "pytest -q -r a --disable-warnings skill/test/tests/"
        repo = tmp_path / "repo"
        repo.mkdir()
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)
        monkeypatch.setattr(
            mod,
            "_changed_scope_commands",
            lambda *a, **k: [pytest_a, node_cmd, pytest_b],
        )

        result = mod._run_changed_scope_pytest(str(repo), base_ref="dev")

        assert captured == [pytest_a, pytest_b], f"got {captured}"
        assert result is not None
        assert result["tooling"] == "pytest"
        assert result["scope"] == "changed"

    def test_aggregate_failure_still_blocks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failure across the union is reported, never swallowed."""
        repo = tmp_path / "repo"
        repo.mkdir()
        mod = _load_implement()
        _record_runs(mod, monkeypatch, codes=1)
        monkeypatch.setattr(
            mod,
            "_changed_scope_commands",
            lambda *a, **k: ["pytest -q a/", "pytest -q b/"],
        )

        result = mod._run_changed_scope_pytest(str(repo), base_ref="dev")

        assert result is not None
        assert result["success"] is False

    def test_no_pytest_command_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The legacy channel only runs pytest: a node-only union falls back."""
        repo = tmp_path / "repo"
        repo.mkdir()
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch)
        monkeypatch.setattr(
            mod,
            "_changed_scope_commands",
            lambda *a, **k: ["node --test tests/node/x.test.mjs"],
        )

        result = mod._run_changed_scope_pytest(str(repo), base_ref="dev")

        assert result is None
        assert captured == [], f"got {captured}"

    def test_exit_4_usage_error_falls_back_to_full_scope(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pytest exit 4 (no valid paths) is a fallback, not a phantom failure."""
        repo = tmp_path / "repo"
        repo.mkdir()
        mod = _load_implement()
        captured = _record_runs(mod, monkeypatch, codes=4)
        monkeypatch.setattr(
            mod,
            "_changed_scope_commands",
            lambda *a, **k: ["pytest -q a/", "pytest -q b/"],
        )

        result = mod._run_changed_scope_pytest(str(repo), base_ref="dev")

        assert result is None
        assert len(captured) == 2, f"got {captured}"
