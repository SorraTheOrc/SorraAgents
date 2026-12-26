"""Unit tests for the shared ``ignoreDirtyPaths`` declaration parser.

Contract under test (SA-0MX4LUNAD008EGSJ, shared promotion of the parser that
``implement.py`` historically owned):

- AC1: the parser reads ``.pi/skills_extensions/implement/extension.json`` and
  extracts ``ignoreDirtyPaths``.
- AC2: trailing slashes are normalised (``.llm-wiki/`` -> ``.llm-wiki``) on the
  best-effort (harness provisioning) path.
- AC3: an empty declaration yields an empty tuple.
- AC4: no extension file yields an empty tuple.
- AC5: malformed JSON yields an empty tuple (best-effort, not fatal) — while the
  strict safety-gate path keeps its documented loud failure.
- AC6: invalid entry types (non-string / empty) are skipped with a warning.
- AC7: ``implement.py``'s ``expected_dirty_paths`` behaves identically to the
  shared strict parser on every fixture (it delegates to this module).
"""

from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (str(REPO_ROOT), str(_SKILLS_ROOT)):
    if _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)

from shared.expected_dirty import (
    EXPECTED_DIRTY_KEY,
    ExpectedDirtyWarning,
    expected_dirty_paths,
    expected_dirty_paths_best_effort,
    load_implement_extension,
    normalise_expected_dirty_paths,
    parse_expected_dirty,
)
from shared.skill_extensions import SkillExtensionError

from skill.implement.scripts import implement

EXTENSION_DIR = Path(".pi") / "skills_extensions" / "implement"


def _write_extension_json(root: Path, payload: object) -> Path:
    directory = root / EXTENSION_DIR
    directory.mkdir(parents=True, exist_ok=True)
    data_path = directory / "extension.json"
    data_path.write_text(json.dumps(payload), encoding="utf-8")
    return data_path


def _write_raw_extension_json(root: Path, raw: str) -> Path:
    directory = root / EXTENSION_DIR
    directory.mkdir(parents=True, exist_ok=True)
    data_path = directory / "extension.json"
    data_path.write_text(raw, encoding="utf-8")
    return data_path


def _expected_dirty_warnings(
    caught: list[warnings.WarningMessage],
) -> list[warnings.WarningMessage]:
    return [w for w in caught if issubclass(w.category, ExpectedDirtyWarning)]


# ---------------------------------------------------------------------------
# AC1 — reads extension.json and extracts ignoreDirtyPaths
# ---------------------------------------------------------------------------


class TestReadsDeclaration:
    def test_extracts_declared_paths_from_extension_json(
        self, tmp_path: Path
    ) -> None:
        data_path = _write_extension_json(
            tmp_path, {"ignoreDirtyPaths": [".llm-wiki/", "core/node_modules"]}
        )
        extension = load_implement_extension(tmp_path)
        assert extension is not None
        assert extension.data_path == data_path.resolve()
        assert extension.data_path is not None

        assert parse_expected_dirty(extension) == (".llm-wiki/", "core/node_modules")
        assert expected_dirty_paths(tmp_path) == (".llm-wiki/", "core/node_modules")
        assert expected_dirty_paths_best_effort(tmp_path) == (
            ".llm-wiki",
            "core/node_modules",
        )

    def test_single_string_declaration_is_accepted(self, tmp_path: Path) -> None:
        _write_extension_json(tmp_path, {EXPECTED_DIRTY_KEY: ".llm-wiki/"})
        assert parse_expected_dirty(load_implement_extension(tmp_path)) == (
            ".llm-wiki/",
        )
        assert expected_dirty_paths_best_effort(tmp_path) == (".llm-wiki",)

    def test_unknown_keys_do_not_disturb_the_declaration(
        self, tmp_path: Path
    ) -> None:
        _write_extension_json(
            tmp_path,
            {
                "types": {"unit": ["pytest -q"]},
                "ignoreDirtyPaths": ["dist/"],
            },
        )
        assert expected_dirty_paths(tmp_path) == ("dist/",)

    def test_missing_key_returns_empty(self, tmp_path: Path) -> None:
        _write_extension_json(tmp_path, {"types": {"unit": ["pytest -q"]}})
        assert expected_dirty_paths(tmp_path) == ()
        assert expected_dirty_paths_best_effort(tmp_path) == ()


# ---------------------------------------------------------------------------
# AC2 — trailing slash normalisation
# ---------------------------------------------------------------------------


class TestTrailingSlashNormalisation:
    @pytest.mark.parametrize(
        ("raw", "normalised"),
        [
            (".llm-wiki/", ".llm-wiki"),
            (".llm-wiki///", ".llm-wiki"),
            ("core/node_modules/", "core/node_modules"),
            (".llm-wiki", ".llm-wiki"),
            ("  .llm-wiki/  ", ".llm-wiki"),
        ],
    )
    def test_normalise_helper_strips_trailing_slashes(
        self, raw: str, normalised: str
    ) -> None:
        assert normalise_expected_dirty_paths([raw]) == (normalised,)

    def test_best_effort_path_normalises_declaration(
        self, tmp_path: Path
    ) -> None:
        _write_extension_json(
            tmp_path, {"ignoreDirtyPaths": [".llm-wiki/", "dist/"]}
        )
        assert expected_dirty_paths_best_effort(tmp_path) == (
            ".llm-wiki",
            "dist",
        )

    def test_empty_and_slash_only_entries_are_dropped_by_normaliser(self) -> None:
        assert normalise_expected_dirty_paths(["", "  ", "/"]) == ()

    def test_strict_path_keeps_entries_verbatim_for_gate_parity(
        self, tmp_path: Path
    ) -> None:
        _write_extension_json(tmp_path, {"ignoreDirtyPaths": [".llm-wiki/"]})
        assert expected_dirty_paths(tmp_path) == (".llm-wiki/",)


# ---------------------------------------------------------------------------
# AC3 — empty declaration yields empty tuple
# ---------------------------------------------------------------------------


class TestEmptyDeclaration:
    def test_empty_list_yields_empty_tuple(self, tmp_path: Path) -> None:
        _write_extension_json(tmp_path, {"ignoreDirtyPaths": []})
        assert expected_dirty_paths(tmp_path) == ()
        assert expected_dirty_paths_best_effort(tmp_path) == ()

    def test_empty_string_entry_yields_empty_tuple_with_warning(
        self, tmp_path: Path
    ) -> None:
        _write_extension_json(tmp_path, {"ignoreDirtyPaths": [""]})
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = expected_dirty_paths_best_effort(tmp_path)
        assert result == ()
        assert len(_expected_dirty_warnings(caught)) == 1


# ---------------------------------------------------------------------------
# AC4 — no extension file yields empty tuple
# ---------------------------------------------------------------------------


class TestAbsentExtension:
    def test_no_extension_directory_yields_empty_tuple(
        self, tmp_path: Path
    ) -> None:
        assert load_implement_extension(tmp_path) is None
        assert expected_dirty_paths(tmp_path) == ()
        assert expected_dirty_paths_best_effort(tmp_path) == ()

    def test_prose_only_extension_yields_empty_tuple(
        self, tmp_path: Path
    ) -> None:
        directory = tmp_path / EXTENSION_DIR
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "SKILL_PREFIX.md").write_text("guidance", encoding="utf-8")
        extension = load_implement_extension(tmp_path)
        assert extension is not None
        assert parse_expected_dirty(extension) == ()
        assert expected_dirty_paths_best_effort(tmp_path) == ()


# ---------------------------------------------------------------------------
# AC5 — malformed JSON yields empty tuple (best-effort, not fatal)
# ---------------------------------------------------------------------------


class TestMalformedJson:
    def test_best_effort_returns_empty_tuple_and_warns(
        self, tmp_path: Path
    ) -> None:
        data_path = _write_raw_extension_json(tmp_path, "{not valid json")
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = expected_dirty_paths_best_effort(tmp_path)
        assert result == ()
        expected = _expected_dirty_warnings(caught)
        assert len(expected) == 1
        assert "extension.json" in str(expected[0].message)
        assert str(data_path) in str(expected[0].message)

    def test_non_object_top_level_json_is_tolerated(
        self, tmp_path: Path
    ) -> None:
        _write_raw_extension_json(tmp_path, '["ignoreDirtyPaths"]')
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = expected_dirty_paths_best_effort(tmp_path)
        assert result == ()
        assert len(_expected_dirty_warnings(caught)) == 1

    def test_strict_path_still_raises_on_malformed_json(
        self, tmp_path: Path
    ) -> None:
        _write_raw_extension_json(tmp_path, "{not valid json")
        with pytest.raises(SkillExtensionError) as excinfo:
            expected_dirty_paths(tmp_path)
        assert "extension.json" in str(excinfo.value)

    def test_non_list_value_is_tolerated_best_effort(self, tmp_path: Path) -> None:
        _write_extension_json(
            tmp_path, {"ignoreDirtyPaths": {"path": ".llm-wiki/"}}
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = expected_dirty_paths_best_effort(tmp_path)
        assert result == ()
        assert len(_expected_dirty_warnings(caught)) == 1

    def test_strict_path_still_raises_on_non_list_value(
        self, tmp_path: Path
    ) -> None:
        _write_extension_json(
            tmp_path, {"ignoreDirtyPaths": {"path": ".llm-wiki/"}}
        )
        with pytest.raises(SkillExtensionError) as excinfo:
            expected_dirty_paths(tmp_path)
        assert "extension.json" in str(excinfo.value)


# ---------------------------------------------------------------------------
# AC6 — invalid entry types are skipped with a warning
# ---------------------------------------------------------------------------


class TestInvalidEntries:
    def test_non_string_entries_are_skipped_with_warnings(
        self, tmp_path: Path
    ) -> None:
        _write_extension_json(
            tmp_path,
            {"ignoreDirtyPaths": ["ok/", 42, None, {"a": 1}, ["nested"], "  "]},
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = expected_dirty_paths_best_effort(tmp_path)

        assert result == ("ok",)
        expected = _expected_dirty_warnings(caught)
        assert len(expected) == 5
        joined = " ".join(str(w.message) for w in expected)
        for invalid in ("42", "None", "{'a': 1}", "['nested']", "'  '"):
            assert invalid in joined
        assert all("extension.json" in str(w.message) for w in expected)

    def test_valid_entries_survive_alongside_invalid_ones(
        self, tmp_path: Path
    ) -> None:
        _write_extension_json(
            tmp_path, {"ignoreDirtyPaths": ["a/", 7, "b/"]}
        )
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = expected_dirty_paths_best_effort(tmp_path)
        assert result == ("a", "b")
        assert len(_expected_dirty_warnings(caught)) == 1

    def test_strict_path_still_raises_on_invalid_entry(
        self, tmp_path: Path
    ) -> None:
        _write_extension_json(tmp_path, {"ignoreDirtyPaths": ["ok/", 42]})
        with pytest.raises(SkillExtensionError) as excinfo:
            expected_dirty_paths(tmp_path)
        assert "42" in str(excinfo.value)


# ---------------------------------------------------------------------------
# AC7 — implement.py delegates to the shared parser with identical behaviour
# ---------------------------------------------------------------------------


class TestImplementParity:
    @pytest.mark.parametrize(
        "payload",
        [
            {"ignoreDirtyPaths": [".llm-wiki/"]},
            {"ignoreDirtyPaths": ".llm-wiki/"},
            {"ignoreDirtyPaths": [".llm-wiki/", "core/node_modules"]},
            {"ignoreDirtyPaths": []},
            {"types": {"unit": ["pytest -q"]}},
        ],
    )
    def test_valid_fixtures_match_shared_strict_parser(
        self, tmp_path: Path, payload: object
    ) -> None:
        _write_extension_json(tmp_path, payload)
        assert implement.expected_dirty_paths(tmp_path) == expected_dirty_paths(
            tmp_path
        )

    def test_absent_extension_matches(self, tmp_path: Path) -> None:
        assert implement.expected_dirty_paths(tmp_path) == expected_dirty_paths(
            tmp_path
        )
        assert implement.expected_dirty_paths(tmp_path) == ()

    @pytest.mark.parametrize(
        "payload",
        [
            {"ignoreDirtyPaths": {"path": ".llm-wiki/"}},
            {"ignoreDirtyPaths": ["  "]},
            {"ignoreDirtyPaths": ["ok", 42]},
        ],
    )
    def test_invalid_fixtures_raise_the_same_error(
        self, tmp_path: Path, payload: object
    ) -> None:
        _write_extension_json(tmp_path, payload)
        with pytest.raises(SkillExtensionError) as implement_exc:
            implement.expected_dirty_paths(tmp_path)
        with pytest.raises(SkillExtensionError) as shared_exc:
            expected_dirty_paths(tmp_path)
        assert type(implement_exc.value) is type(shared_exc.value)
        assert "extension.json" in str(implement_exc.value)
        assert "extension.json" in str(shared_exc.value)

    def test_malformed_json_raises_the_same_error(self, tmp_path: Path) -> None:
        _write_raw_extension_json(tmp_path, "{oops")
        with pytest.raises(SkillExtensionError):
            implement.expected_dirty_paths(tmp_path)
        with pytest.raises(SkillExtensionError):
            expected_dirty_paths(tmp_path)

    def test_extracted_paths_still_satisfy_the_implement_gate(
        self, tmp_path: Path
    ) -> None:
        _write_extension_json(tmp_path, {"ignoreDirtyPaths": [".llm-wiki/"]})
        assert implement._path_is_expected_dirty(
            ".llm-wiki/wiki/x.md", expected_dirty_paths_best_effort(tmp_path)
        )
        assert implement._path_is_expected_dirty(
            ".llm-wiki/wiki/x.md", implement.expected_dirty_paths(tmp_path)
        )
