
# <!-- REFACTOR-SA-0MW0WN17G002IAOV
# smell: unknown
# severity: low
# description: Unparenthesized implicit string concatenation in collection
# -->
"""Tests for named test groups (SA-0MUJKF2HP001BR51).

Covers:

- AC1: ``.pi/test-config.json`` groups schema and documentation.
- AC2: ``--group`` runs exactly that group; ``--list-groups`` lists available.
- AC3: Changed-file → group selector maps paths to groups with documented
  fallback to ``full``.
- AC4: ``implement.py`` finish uses the selected targeted group during
  iteration (verified by import + function existence).
- AC6: Tests cover group resolution, changed-file selection, and the
  fallback to ``full``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys as _sys
from pathlib import Path
from unittest import mock

import pytest

_SCRIPT_DIR = Path(__file__).resolve().parent
_RUNNER_DIR = _SCRIPT_DIR.parent / "scripts"
if str(_RUNNER_DIR) not in _sys.path:
    _sys.path.insert(0, str(_RUNNER_DIR))

import run_tests
from run_tests import (
    CHANGED_SCOPE_GROUP_INCOMPLETE,
    CHANGED_SCOPE_NO_GROUP,
    CHANGED_SCOPE_NO_SOURCE,
    TRACKED_SOURCE_EXTENSIONS,
    _paths_match_spec,
    _read_groups,
    _read_groups_with_full,
    changed_scope_selection,
    group_commands,
    group_scope_commands,
    select_group_from_changed_files,
    selectable_source_extensions,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_project(tmp_path: Path, groups: dict | None = None, timeout: int = 1500) -> Path:
    """Create a throwaway project with optional groups in test-config.json."""
    repo = tmp_path / "proj"
    repo.mkdir()
    config: dict = {"timeoutPerCommand": timeout}
    if groups is not None:
        config["groups"] = groups
    (repo / ".pi").mkdir()
    (repo / ".pi" / "test-config.json").write_text(
        json.dumps(config), encoding="utf-8"
    )
    return repo


# ---------------------------------------------------------------------------
# AC1: Schema and group definitions
# ---------------------------------------------------------------------------


class TestReadGroups:
    """Test group config reading from .pi/test-config.json."""

    def test_none_when_no_config(self, tmp_path: Path) -> None:
        repo = _make_project(tmp_path)
        assert _read_groups(repo) is None
        assert _read_groups_with_full(repo) is None

    def test_none_when_config_has_no_groups(self, tmp_path: Path) -> None:
        repo = _make_project(tmp_path, groups=None)
        assert _read_groups(repo) is None

    def test_read_valid_groups(self, tmp_path: Path) -> None:
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
            "test": {
                "commands": ["pytest skill/test/tests/"],
                "paths": ["skill/test/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        result = _read_groups(repo)
        assert result is not None
        assert "audit" in result
        assert "test" in result
        assert result["audit"]["commands"] == ["pytest skill/audit/tests/"]
        assert result["audit"]["paths"] == ["skill/audit/**"]

    def test_injects_full_when_missing(self, tmp_path: Path) -> None:
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        result = _read_groups_with_full(repo)
        assert result is not None
        assert "full" in result
        assert "audit" in result

    def test_malformed_spec_ignored(self, tmp_path: Path) -> None:
        groups = {
            "good": {
                "commands": ["pytest tests/"],
                "paths": ["tests/**"],
            },
            "bad_no_commands": {
                "paths": ["bad/**"],
            },
            "bad_no_paths": {
                "commands": ["bad"],
            },
            "bad_empty_commands": {
                "commands": [],
                "paths": ["bad/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        result = _read_groups(repo)
        assert result is not None
        assert "good" in result
        assert "bad_no_commands" not in result
        assert "bad_no_paths" not in result
        assert "bad_empty_commands" not in result


# ---------------------------------------------------------------------------
# AC2: CLI --group and --list-groups
# ---------------------------------------------------------------------------


class TestCLIGroups:
    """Test CLI argument parsing for --group and --list-groups."""

    def test_list_groups_flag_exists(self) -> None:
        parser = run_tests.build_parser()
        args = parser.parse_args(["--list-groups"])
        assert args.list_groups is True
        assert args.group is None

    def test_group_flag_accepts_name(self) -> None:
        parser = run_tests.build_parser()
        args = parser.parse_args(["--group", "audit"])
        assert args.group == "audit"
        assert args.list_groups is False

    @mock.patch.object(run_tests, "list_groups")
    def test_list_groups_prints_names(self, mock_list: mock.MagicMock) -> None:
        mock_list.return_value = ["audit", "full", "test"]
        parser = run_tests.build_parser()
        args = parser.parse_args(["--list-groups"])
        assert args.list_groups is True
        # The actual print happens in main(); we test the function here.

    def test_group_in_main_validates_known_group(self, tmp_path: Path) -> None:
        """--group with an unknown group returns exit code 2."""
        groups = {
            "audit": {
                "commands": ["pytest tests/"],
                "paths": ["skill/audit/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        with (
            mock.patch.object(run_tests, "detect_project_root", return_value=repo),
            mock.patch.object(
                run_tests, "allowed_test_types", return_value=["full"]
            ),
            mock.patch.object(
                run_tests, "resolve_type_commands", return_value=["pytest"]
            ),
        ):
            exit_code = run_tests.main(["--group", "unknown"])
            assert exit_code == 2

    def test_group_in_main_unknown_group_no_config(self, tmp_path: Path) -> None:
        """--group with no groups defined returns exit code 2."""
        repo = _make_project(tmp_path, groups=None)
        with (
            mock.patch.object(run_tests, "detect_project_root", return_value=repo),
            mock.patch.object(
                run_tests, "allowed_test_types", return_value=["full"]
            ),
            mock.patch.object(
                run_tests, "resolve_type_commands", return_value=["pytest"]
            ),
        ):
            exit_code = run_tests.main(["--group", "audit"])
            assert exit_code == 2


# ---------------------------------------------------------------------------
# AC3: Changed-file → group selector
# ---------------------------------------------------------------------------


class TestChangedFileToGroup:
    """Test path → group mapping via changed files.

    The selector returns the **union** of every group whose ``paths`` spec
    matches at least one changed file as a ``frozenset[str]`` (built from
    sorted names so consumer iteration is deterministic), or ``None`` when
    nothing matches (the ``full`` fallback).
    """

    def test_no_changed_files_returns_none(self, tmp_path: Path) -> None:
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        result = select_group_from_changed_files(set(), repo)
        assert result is None

    def test_single_matching_path_returns_singleton_frozenset(
        self, tmp_path: Path
    ) -> None:
        """AC2: one matching group yields a one-element frozenset."""
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
            "test": {
                "commands": ["pytest skill/test/tests/"],
                "paths": ["skill/test/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        changed = {"skill/audit/scripts/audit_runner.py"}
        result = select_group_from_changed_files(changed, repo)
        assert result == frozenset({"audit"})

    def test_non_matching_path_returns_none(self, tmp_path: Path) -> None:
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        changed = {"docs/guide.md"}
        result = select_group_from_changed_files(changed, repo)
        assert result is None

    def test_full_group_not_selected_by_changed_files(self, tmp_path: Path) -> None:
        """AC4: the 'full' group is excluded from selection — it is the fallback."""
        groups = {
            "full": {
                "commands": ["pytest -q -r a --disable-warnings"],
                "paths": ["**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        changed = {"anything.txt"}
        result = select_group_from_changed_files(changed, repo)
        # full is intentionally excluded from selection; None means fallback
        assert result is None

    def test_full_group_excluded_when_other_groups_match(
        self, tmp_path: Path
    ) -> None:
        """AC4: 'full' never joins the union even when its paths match."""
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
            "full": {
                "commands": ["pytest -q -r a --disable-warnings"],
                "paths": ["**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        result = select_group_from_changed_files(
            {"skill/audit/scripts/audit_runner.py", "docs/guide.md"}, repo
        )
        assert result == frozenset({"audit"})

    def test_every_matching_group_is_returned(self, tmp_path: Path) -> None:
        """AC1: every group matching any changed file joins the union.

        A nested group (``all_skills``) and the specific group (``audit``)
        both match the same changed file; both are returned. Previously the
        selector picked a single winner via ``min()``.
        """
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
            "all_skills": {
                "commands": [
                    "pytest skill/audit/tests/",
                    "pytest skill/test/tests/",
                ],
                "paths": ["skill/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        changed = {"skill/audit/scripts/audit_runner.py"}
        result = select_group_from_changed_files(changed, repo)
        assert result == frozenset({"audit", "all_skills"})

    def test_cross_skill_change_set_returns_all_affected_groups(
        self, tmp_path: Path
    ) -> None:
        """AC1: implement + test + audit changes yield all three groups."""
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
            "test": {
                "commands": ["pytest skill/test/tests/"],
                "paths": ["skill/test/**"],
            },
            "implement": {
                "commands": ["pytest skill/implement/tests/"],
                "paths": ["skill/implement/**"],
            },
            "full": {
                "commands": ["pytest -q -r a --disable-warnings"],
                "paths": ["**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        changed = {
            "skill/implement/scripts/implement.py",
            "skill/test/scripts/run_tests.py",
            "skill/audit/scripts/audit_runner.py",
        }
        result = select_group_from_changed_files(changed, repo)
        assert result == frozenset({"implement", "test", "audit"})

    def test_canonical_repo_config_resolves_cross_skill_change(
        self,
    ) -> None:
        """AC1 against this repository's own ``.pi/test-config.json``.

        The canonical multi-group change set (implement + test + audit) maps
        to exactly those groups, proving the repository's declared groups
        stay consistent with the union selector.
        """
        changed = {
            "skill/implement/scripts/implement.py",
            "skill/test/scripts/run_tests.py",
            "skill/audit/scripts/audit_runner.py",
        }
        result = select_group_from_changed_files(changed, run_tests.REPO_ROOT)
        assert result == frozenset({"implement", "test", "audit"})

    def test_exact_file_match(self, tmp_path: Path) -> None:
        """An exact file path in paths spec matches that file."""
        groups = {
            "test_cache": {
                "commands": ["pytest skill/test/tests/"],
                "paths": ["skill/test_cache.py"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        changed = {"skill/test_cache.py"}
        result = select_group_from_changed_files(changed, repo)
        assert result == frozenset({"test_cache"})

    def test_overlapping_groups_are_unioned_not_arbitrarily_picked(
        self, tmp_path: Path,
    ) -> None:
        """A file shared by two groups returns **both**, never one pick.

        Reproduces the bug report: ``MainStreetScene.ts`` appears in both
        ``overlay_dialogs`` and ``webgl_clipping``; both suites must run.
        """
        groups = {
            "overlay_dialogs": {
                "commands": [
                    (
                        "npx vitest run --project browser "
                        "tests/overlay/dialogs.test.ts"
                    ),
                    (
                        "npx vitest run --project browser "
                        "tests/overlay/panels.test.ts"
                    ),
                ],
                "paths": [
                    "src/scenes/MainStreetScene.ts",
                    "src/scenes/overlay/**",
                    "tests/overlay/**",
                ],
            },
            "webgl_clipping": {
                "commands": [
                    (
                        "npx vitest run --project browser "
                        "tests/main-street/webgl-clipping.browser.test.ts"
                    ),
                ],
                "paths": ["src/scenes/MainStreetScene.ts"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        changed = {
            "src/scenes/MainStreetScene.ts",
            "src/scenes/overlay/dialog.ts",
            "tests/overlay/dialogs.test.ts",
        }
        result = select_group_from_changed_files(changed, repo)
        assert result == frozenset({"overlay_dialogs", "webgl_clipping"})

    def test_result_is_independent_of_changed_file_iteration_order(
        self, tmp_path: Path
    ) -> None:
        """Determinism: the union never depends on changed-file order.

        Hash-seed dependent selection is forbidden; every permutation of the
        changed-file set yields the identical frozenset and sorted iteration
        order.
        """
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
            "test": {
                "commands": ["pytest skill/test/tests/"],
                "paths": ["skill/test/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        permutations = [
            {"skill/audit/a.py", "skill/test/b.py"},
            {"skill/test/b.py", "skill/audit/a.py"},
            {"skill/test/b.py", "skill/test/c.py", "skill/audit/a.py"},
        ]
        results = [
            select_group_from_changed_files(changed, repo)
            for changed in permutations
        ]
        assert results == [frozenset({"audit", "test"})] * len(permutations)
        # Consumers iterate sorted() for deterministic command order.
        for result in results:
            assert sorted(result or ()) == ["audit", "test"]


class TestPathsMatchSpec:
    """Test individual path matching logic."""

    def test_wildcard_suffix(self) -> None:
        assert _paths_match_spec("skill/audit/scripts/foo.py", ["skill/audit/**"]) is True
        assert _paths_match_spec("skill/test/tests/bar.py", ["skill/audit/**"]) is False

    def test_exact_match(self) -> None:
        assert _paths_match_spec("skill/test_cache.py", ["skill/test_cache.py"]) is True
        assert _paths_match_spec("skill/test_cache.pyc", ["skill/test_cache.py"]) is False

    def test_star_greedy(self) -> None:
        assert _paths_match_spec("any/deep/nested/file.py", ["**"]) is True

    def test_empty_spec_returns_false(self) -> None:
        assert _paths_match_spec("any.py", []) is False


# ---------------------------------------------------------------------------
# AC4: implement.py integration (import-level check)
# ---------------------------------------------------------------------------


class TestImplementIntegration:
    """Verify implement.py can import and use the group selector."""

    def test_implement_can_import_select_group(self) -> None:
        """The implement skill imports select_group_from_changed_files."""
        # This is verified by the import in implement.py — if it fails,
        # the import would raise ImportError.
        try:
            from run_tests import select_group_from_changed_files  # noqa: F401
            has_select = True
        except ImportError:
            has_select = False
        assert has_select, "select_group_from_changed_files must be importable"

    def test_implement_has_group_runner(self) -> None:
        """The implement skill has the _run_group_from_changed_files function."""
        implement_path = Path(__file__).resolve().parents[2] / "implement" / "scripts" / "implement.py"
        if implement_path.exists():
            content = implement_path.read_text(encoding="utf-8")
            assert "_run_group_from_changed_files" in content, (
                "implement.py should define _run_group_from_changed_files"
            )
        # If implement.py doesn't exist (e.g. in tests that don't run from
        # the framework root), skip the check.


# ---------------------------------------------------------------------------
# AC2 continued: group_commands and group_scope_commands
# ---------------------------------------------------------------------------


class TestGroupCommands:
    """Test group command resolution."""

    def test_group_commands_returns_commands(self, tmp_path: Path) -> None:
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        cmds = group_commands("audit", repo)
        assert cmds == ["pytest skill/audit/tests/"]

    def test_group_commands_unknown_returns_none(self, tmp_path: Path) -> None:
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        assert group_commands("unknown", repo) is None

    def test_group_commands_no_config_returns_none(self, tmp_path: Path) -> None:
        repo = _make_project(tmp_path, groups=None)
        assert group_commands("audit", repo) is None

    def test_group_scope_commands_same_as_group_commands(self, tmp_path: Path) -> None:
        groups = {
            "test": {
                "commands": ["pytest skill/test/tests/"],
                "paths": ["skill/test/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        assert group_scope_commands("test", repo) == group_commands("test", repo)


# ---------------------------------------------------------------------------
# AC5: hidden-skill-test rule leaves groups unaffected (SA-0MVQQ9QJI002K7DY)
# ---------------------------------------------------------------------------


def _add_hidden_skill_tests(repo: Path) -> None:
    """Plant a candidate hidden skill-test dir under ``.pi/skills``."""
    hidden = repo / ".pi" / "skills" / "alpha" / "tests"
    hidden.mkdir(parents=True, exist_ok=True)
    (hidden / "test_alpha.py").write_text(
        "def test_alpha() -> None:\n    assert True\n", encoding="utf-8",
    )


class TestHiddenSkillGroupParity:
    """AC5 (SA-0MVQQ9QJI002K7DY): the ``full`` group gains the extra command
    through ``full_suite_commands()`` while named-group ``commands`` are
    returned byte-for-byte unchanged.
    """

    def test_named_group_commands_are_unchanged(self, tmp_path: Path) -> None:
        """A named group returns exactly its declared commands, even when the
        project also ships hidden skill-test dirs (whose command belongs to
        the implicit ``full`` group only).
        """
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        _add_hidden_skill_tests(repo)

        assert group_commands("audit", repo) == ["pytest skill/audit/tests/"]

    def test_full_group_includes_the_extra_command(self, tmp_path: Path) -> None:
        """The implicit ``full`` group resolves through
        ``full_suite_commands()`` (D4), so it inherits the extra hidden
        skill-test command while named groups stay untouched.
        """
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        _add_hidden_skill_tests(repo)
        (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

        full = group_commands("full", repo)
        assert full == run_tests.full_suite_commands(repo)
        assert full == [
            "pytest -q -r a --disable-warnings",
            "pytest -q -r a --disable-warnings .pi/skills/alpha/tests",
        ]

    def test_full_group_without_candidates_is_unchanged(self, tmp_path: Path) -> None:
        """No candidates → the ``full`` group resolves exactly as before the
        rule (F0 baseline, no hidden command).
        """
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

        assert group_commands("full", repo) == ["pytest -q -r a --disable-warnings"]
        assert all(".pi/skills" not in c for c in group_commands("full", repo))

    def test_read_groups_with_full_still_injects_placeholder(self, tmp_path: Path) -> None:
        """The placeholder injection (empty commands, ``**`` paths) survives
        the rule — named-group parsing behaviour is unchanged.
        """
        groups = {
            "audit": {
                "commands": ["pytest skill/audit/tests/"],
                "paths": ["skill/audit/**"],
            },
        }
        repo = _make_project(tmp_path, groups=groups)
        _add_hidden_skill_tests(repo)

        result = _read_groups_with_full(repo)
        assert result is not None
        assert result["full"] == {"commands": [], "paths": ["**"]}
        assert result["audit"]["commands"] == ["pytest skill/audit/tests/"]


# ---------------------------------------------------------------------------
# Repo-declared source extensions (`sourceExtensions`, SA-0MX25CSFW0046M3M)
# ---------------------------------------------------------------------------

#: A Rust layout mirroring the observed blind spot: the ``rust`` group covers
#: ``rust/**`` while ``build.rs`` sits at the repo root, outside its ``paths``.
_RUST_GROUP_CONFIG = {
    "groups": {
        "rust": {
            "commands": ["cargo test --manifest-path rust/Cargo.toml"],
            "paths": ["rust/**"],
        },
    },
}


def _make_rust_project(tmp_path: Path, config: dict | None = None) -> Path:
    """Create a throwaway Rust-shaped project with the ``rust`` group declared."""
    repo = tmp_path / "rust_proj"
    (repo / "rust" / "src" / "graph").mkdir(parents=True)
    (repo / "rust" / "src" / "graph" / "foo.rs").write_text(
        "pub fn f() {}\n", encoding="utf-8"
    )
    (repo / "build.rs").write_text("fn main() {}\n", encoding="utf-8")
    (repo / ".pi").mkdir()
    merged: dict = dict(config) if config is not None else {}
    merged.setdefault("groups", _RUST_GROUP_CONFIG["groups"])
    (repo / ".pi" / "test-config.json").write_text(
        json.dumps(merged), encoding="utf-8"
    )
    return repo


#: Runs one selection in a fresh interpreter so PYTHONHASHSEED actually varies
#: (a seed can only be chosen when the process starts).
_HASH_SEED_PROBE = """
import json, sys
sys.path.insert(0, sys.argv[1])
import run_tests
selection = run_tests.changed_scope_selection(
    sys.argv[2],
    base_ref="dev",
    changed_files={"rust/src/graph/foo.rs", "build.rs"},
)
print(json.dumps({
    "commands": selection.commands,
    "reason": selection.reason,
    "group": sorted(selection.group) if selection.group else None,
}))
"""


class TestSourceExtensionsConfig:
    """``sourceExtensions`` extends the changed-scope selectable vocabulary."""

    def test_absent_key_keeps_the_default_vocabulary(self, tmp_path: Path) -> None:
        """AC2: no key → exactly ``TRACKED_SOURCE_EXTENSIONS``, in order."""
        repo = _make_rust_project(tmp_path)

        assert selectable_source_extensions(repo) == TRACKED_SOURCE_EXTENSIONS

    def test_declared_suffix_is_added(self, tmp_path: Path) -> None:
        """AC1/AC3: a declared ``.rs`` joins the tracked vocabulary."""
        repo = _make_rust_project(tmp_path, {"sourceExtensions": [".rs"]})

        assert selectable_source_extensions(repo) == (
            *TRACKED_SOURCE_EXTENSIONS,
            ".rs",
        )

    def test_suffix_accepted_without_leading_dot(self, tmp_path: Path) -> None:
        """AC3: ``"rs"`` normalises to ``".rs"`` — same effective set."""
        dotted = _make_rust_project(tmp_path, {"sourceExtensions": [".rs"]})
        plain = _make_rust_project(tmp_path / "plain", {"sourceExtensions": ["rs"]})

        assert (
            selectable_source_extensions(plain)
            == selectable_source_extensions(dotted)
            == (*TRACKED_SOURCE_EXTENSIONS, ".rs")
        )

    @pytest.mark.parametrize(
        "raw",
        [
            "rs",
            {"rs": True},
            42,
            None,
            [],
            [None, 3, True, "", "   ", ".", "..", "a/b"],
        ],
    )
    def test_malformed_values_are_ignored_never_raised(
        self, tmp_path: Path, raw: object
    ) -> None:
        """AC3: non-list values, non-strings and junk entries are dropped."""
        repo = _make_rust_project(tmp_path, {"sourceExtensions": raw})

        assert selectable_source_extensions(repo) == TRACKED_SOURCE_EXTENSIONS

    def test_junk_entries_do_not_discard_valid_ones(self, tmp_path: Path) -> None:
        """AC3: a malformed entry never suppresses a well-formed neighbour."""
        repo = _make_rust_project(
            tmp_path, {"sourceExtensions": [None, "rs", "a/b", 7]}
        )

        assert selectable_source_extensions(repo) == (
            *TRACKED_SOURCE_EXTENSIONS,
            ".rs",
        )

    def test_surrounding_whitespace_is_tolerated(self, tmp_path: Path) -> None:
        """AC3: a padded but well-formed suffix is still accepted."""
        repo = _make_rust_project(tmp_path, {"sourceExtensions": ["  rs  "]})

        assert selectable_source_extensions(repo) == (
            *TRACKED_SOURCE_EXTENSIONS,
            ".rs",
        )

    def test_declared_extension_fails_closed_for_uncovered_build_rs(
        self, tmp_path: Path
    ) -> None:
        """AC1: the observed case — group match + uncovered ``build.rs``.

        ``rust/src/graph/foo.rs`` matches the ``rust`` group; ``build.rs`` lies
        outside it and maps to no test, so with ``.rs`` declared the selection
        must fail closed rather than run only ``cargo test``.
        """
        repo = _make_rust_project(tmp_path, {"sourceExtensions": [".rs"]})

        selection = changed_scope_selection(
            repo,
            base_ref="dev",
            changed_files={"rust/src/graph/foo.rs", "build.rs"},
        )

        assert selection.commands is None
        assert selection.reason == CHANGED_SCOPE_GROUP_INCOMPLETE
        assert selection.group == frozenset({"rust"})

    def test_without_the_key_the_same_change_set_is_silently_narrowed(
        self, tmp_path: Path
    ) -> None:
        """AC2: the historical behaviour is preserved when the key is absent.

        ``build.rs`` is invisible to the selectable vocabulary, so the group
        command alone is returned (this is the defect the key closes).
        """
        repo = _make_rust_project(tmp_path)

        selection = changed_scope_selection(
            repo,
            base_ref="dev",
            changed_files={"rust/src/graph/foo.rs", "build.rs"},
        )

        assert selection.commands == ["cargo test --manifest-path rust/Cargo.toml"]
        assert selection.group == frozenset({"rust"})

    def test_rs_only_change_without_key_reports_no_source(self, tmp_path: Path) -> None:
        """AC2: a ``.rs``-only change set still reports no-source without the key."""
        repo = _make_rust_project(tmp_path)

        selection = changed_scope_selection(
            repo, base_ref="dev", changed_files={"build.rs"}
        )

        assert selection.commands is None
        assert selection.reason == CHANGED_SCOPE_NO_SOURCE

    def test_whole_change_set_branch_uses_the_declared_vocabulary(
        self, tmp_path: Path
    ) -> None:
        """AC1/AC2: the no-group branch is selectable-aware too.

        With ``.rs`` declared, a ``.rs``-only change is no longer "no source":
        it advances to the group fallback (``CHANGED_SCOPE_NO_GROUP``), proving
        the whole-change-set check uses the effective vocabulary.
        """
        repo = _make_rust_project(tmp_path, {"sourceExtensions": [".rs"]})

        selection = changed_scope_selection(
            repo, base_ref="dev", changed_files={"build.rs"}
        )

        assert selection.commands is None
        assert selection.reason == CHANGED_SCOPE_NO_GROUP

    def test_fail_closed_reason_is_hash_seed_independent(self, tmp_path: Path) -> None:
        """AC1: the same change set selects identically under seeds 1–5."""
        repo = _make_rust_project(tmp_path, {"sourceExtensions": [".rs"]})

        outputs: list[str] = []
        for seed in range(1, 6):
            completed = subprocess.run(
                [_sys.executable, "-c", _HASH_SEED_PROBE, str(_RUNNER_DIR), str(repo)],
                capture_output=True,
                text=True,
                timeout=120,
                check=True,
                env={**os.environ, "PYTHONHASHSEED": str(seed)},
            )
            outputs.append(completed.stdout.strip())

        expected = json.dumps(
            {
                "commands": None,
                "reason": CHANGED_SCOPE_GROUP_INCOMPLETE,
                "group": ["rust"],
            }
        )
        assert outputs == [expected] * 5, outputs


# ---------------------------------------------------------------------------
# Group-covered tests are never re-run by the uncovered-file command
# (SA-0MXV07CLW0006KIC)
# ---------------------------------------------------------------------------

#: The observed ``tce-the-rising`` shape (RISE-0MXUB0TD90093OOV): a ``browser``
#: group whose coarse command runs the whole browser project, plus a declared
#: vitest template so a file-level selection emits ``--project`` buckets.
_BROWSER_GROUP_CONFIG = {
    "groups": {
        "browser": {
            "commands": [
                "npx tsx core/scripts/vitest-run-with-retry.ts --project browser"
            ],
            "paths": ["tests/the-rising/*.browser.test.ts"],
        },
    },
    "vitestCommandTemplate": "npx tsx core/scripts/vitest-run-with-retry.ts {args}",
}

#: The group command the selection must emit exactly once.
_BROWSER_GROUP_COMMAND = (
    "npx tsx core/scripts/vitest-run-with-retry.ts --project browser"
)


def _make_browser_group_project(
    tmp_path: Path, config: dict | None = None
) -> Path:
    """Create a hermetic repo shaped like ``tce-the-rising``.

    ``src/scenes/Foo.ts`` is imported by
    ``tests/the-rising/the-rising-interaction.browser.test.ts``, so the
    changed scene maps — through the import graph — to a browser test the
    ``browser`` group command already runs. ``src/other.ts`` maps by
    convention to ``tests/unit/other.test.ts``, which lies outside the group
    and must still be selected.
    """
    repo = tmp_path / "browser_proj"
    (repo / "src" / "scenes").mkdir(parents=True)
    (repo / "src" / "scenes" / "Foo.ts").write_text(
        "export const foo = 1;\n", encoding="utf-8"
    )
    (repo / "src" / "other.ts").write_text(
        "export const other = 2;\n", encoding="utf-8"
    )
    rising = repo / "tests" / "the-rising"
    rising.mkdir(parents=True)
    (rising / "the-rising-interaction.browser.test.ts").write_text(
        "import { test } from 'vitest';\n"
        "import { foo } from '../../src/scenes/Foo.js';\n",
        encoding="utf-8",
    )
    unit = repo / "tests" / "unit"
    unit.mkdir()
    (unit / "other.test.ts").write_text(
        "import { test } from 'vitest';\n", encoding="utf-8"
    )
    (repo / "package.json").write_text(
        json.dumps({"devDependencies": {"vitest": "^1.0.0"}}), encoding="utf-8"
    )
    (repo / ".pi").mkdir()
    (repo / ".pi" / "test-config.json").write_text(
        json.dumps(config if config is not None else _BROWSER_GROUP_CONFIG),
        encoding="utf-8",
    )
    return repo


class TestGroupCoveredTestsAreNotDoubleRun:
    """A file a matched group command already covers is never re-selected."""

    def test_browser_test_covered_by_group_is_not_re_run(
        self, tmp_path: Path
    ) -> None:
        """AC1/AC2: the duplication shape — one browser invocation, once.

        The changed scene maps to the group's browser test, which the group
        command already runs, so it must not appear in a second command; the
        outside-group ``tests/unit/other.test.ts`` is still selected.
        """
        repo = _make_browser_group_project(tmp_path)

        selection = changed_scope_selection(
            repo,
            base_ref="dev",
            changed_files={
                "src/scenes/Foo.ts",
                "src/other.ts",
                "tests/the-rising/the-rising-interaction.browser.test.ts",
            },
        )

        commands = selection.commands or []
        browser_commands = [c for c in commands if "--project browser" in c]
        assert browser_commands == [_BROWSER_GROUP_COMMAND], commands
        assert not any(
            ".browser.test.ts" in c and c != _BROWSER_GROUP_COMMAND
            for c in commands
        ), commands
        assert any(
            "tests/unit/other.test.ts" in c for c in commands
        ), commands
        assert selection.group == frozenset({"browser"})

    def test_group_covered_selection_still_selects_outside_group_tests(
        self, tmp_path: Path
    ) -> None:
        """AC3: coverage is preserved — only the covered files are dropped.

        With no outside-group source in the change set the group command runs
        alone; adding the outside source adds exactly its own test command.
        """
        repo = _make_browser_group_project(tmp_path)

        group_only = changed_scope_selection(
            repo,
            base_ref="dev",
            changed_files={"tests/the-rising/the-rising-interaction.browser.test.ts"},
        )
        assert group_only.commands == [_BROWSER_GROUP_COMMAND], group_only

        with_outside = changed_scope_selection(
            repo,
            base_ref="dev",
            changed_files={
                "tests/the-rising/the-rising-interaction.browser.test.ts",
                "src/other.ts",
            },
        )
        assert with_outside.commands == [
            _BROWSER_GROUP_COMMAND,
            "npx tsx core/scripts/vitest-run-with-retry.ts "
            "--project unit tests/unit/other.test.ts",
        ], with_outside.commands

    def test_source_mapping_only_into_group_does_not_fail_closed(
        self, tmp_path: Path
    ) -> None:
        """AC3: the fail-closed path is unchanged for genuinely uncovered files.

        ``src/scenes/Foo.ts`` maps only into the group's covered browser test,
        so the group command covers it: the selection stays group-only instead
        of falling back to the full suite. An outside file that maps to no
        test still fails closed.
        """
        repo = _make_browser_group_project(tmp_path)

        covered = changed_scope_selection(
            repo,
            base_ref="dev",
            changed_files={
                "tests/the-rising/the-rising-interaction.browser.test.ts",
                "src/scenes/Foo.ts",
            },
        )
        assert covered.commands == [_BROWSER_GROUP_COMMAND], covered

        uncovered = changed_scope_selection(
            repo,
            base_ref="dev",
            changed_files={
                "tests/the-rising/the-rising-interaction.browser.test.ts",
                "src/scenes/Unmapped.ts",
            },
        )
        assert uncovered.commands is None
        assert uncovered.reason == CHANGED_SCOPE_GROUP_INCOMPLETE
