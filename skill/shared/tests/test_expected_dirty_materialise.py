
# <!-- REFACTOR-SA-0MY436UF0009O8X8
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
"""Unit tests for the declaration-driven worktree materialisation helper.

Contract under test (SA-0MX4LV06N007FJYA, test-first child of the epic
SA-0MX4KM3UH009QG5N): ``shared.worktree_deps.materialise_expected_dirty_paths``
links each ``ignoreDirtyPaths`` path declared by the *worktree being prepared*
into that worktree as a symlink to the host checkout's copy, emitting one
greppable evidence line per outcome.

The helper backs the audit execution worktree and merge-gate integration
worktree: a repository whose suite depends on a framework-materialised path
(declared in ``.pi/skills_extensions/implement/extension.json``) must run in
the same environment as a developer's checkout.

Pinned behaviours:

- AC1: a declared path present in the host is linked into the worktree.
- AC2: a declared path absent in the host is skipped with evidence.
- AC3: no declaration / no extension file is a no-op with evidence.
- AC4: unreadable or malformed declaration JSON is warned, not fatal.
- AC5: a non-directory host source is skipped with evidence.
- AC6: symlink creation failure is recorded, never raised.
- AC7: a pre-existing link whose target moved is reconciled.
- AC8: a pre-existing real file/directory at the target is never overwritten.
- AC9: evidence lines match the documented greppable prefixes.
- AC10: nothing is copied, installed or package-managed — symlinks only.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_SKILLS_ROOT = REPO_ROOT / "skill"
for _path in (str(REPO_ROOT), str(_SKILLS_ROOT)):
    if _path in sys.path:
        sys.path.remove(_path)
    sys.path.insert(0, _path)

from shared import worktree_deps
from shared.expected_dirty import ExpectedDirtyWarning

EXTENSION_DIR = Path(".pi") / "skills_extensions" / "implement"

#: The four documented evidence-line prefixes (AC9).
EVIDENCE_PREFIXES = (
    "declared path linked:",
    "declared path skipped:",
    "declared path materialisation failed:",
    "no expected-dirty declaration",
)
NO_DECLARATION_LINE = "no expected-dirty declaration — nothing to materialise"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _write_extension_json(root: Path, payload: object) -> Path:
    directory = root / EXTENSION_DIR
    directory.mkdir(parents=True, exist_ok=True)
    data_path = directory / "extension.json"
    data_path.write_text(json.dumps(payload), encoding="utf-8")
    return data_path


def _make_host(
    root: Path,
    declared: tuple[str, ...] = ("core/node_modules",),
    *,
    declare_in_host: bool = False,
) -> Path:
    """Build a host checkout with a real directory per declared path.

    The declaration lives in the *worktree* by default (AC: declaration source
    is the audited commit, not the host); *declare_in_host* additionally
    writes it into the host for the source-ambiguity test.
    """
    root.mkdir(parents=True, exist_ok=True)
    for rel in declared:
        target = root / rel
        target.mkdir(parents=True, exist_ok=True)
        (target / "package.json").write_text("{}\n", encoding="utf-8")
    if declare_in_host:
        _write_extension_json(root, {"ignoreDirtyPaths": list(declared)})
    return root


def _make_worktree(
    root: Path,
    declared: tuple[str, ...] = ("core/node_modules",),
    *,
    submodule_dirs: tuple[str, ...] = ("core",),
) -> Path:
    """Build a worktree checkout carrying the declaration and submodule dirs."""
    root.mkdir(parents=True, exist_ok=True)
    for rel in submodule_dirs:
        (root / rel).mkdir(parents=True, exist_ok=True)
    if declared is not None:
        _write_extension_json(root, {"ignoreDirtyPaths": list(declared)})
    return root


def _evidence_lines(result: list[str]) -> list[str]:
    assert isinstance(result, list)
    return result


# ---------------------------------------------------------------------------
# AC1 — declared path present in the host is linked
# ---------------------------------------------------------------------------


def test_declared_path_present_in_host_is_linked(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree")

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    link = worktree / "core" / "node_modules"
    assert link.is_symlink()
    assert link.resolve() == (host / "core" / "node_modules").resolve()
    # The linked content is reachable through the symlink.
    assert (link / "package.json").read_text(encoding="utf-8") == "{}\n"
    assert "declared path linked: core/node_modules" in evidence


def test_declared_top_level_path_is_linked(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host", declared=(".llm-wiki",))
    worktree = _make_worktree(
        tmp_path / "worktree", declared=(".llm-wiki",), submodule_dirs=()
    )

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    link = worktree / ".llm-wiki"
    assert link.is_symlink()
    assert link.resolve() == (host / ".llm-wiki").resolve()
    assert "declared path linked: .llm-wiki" in evidence


# ---------------------------------------------------------------------------
# AC2 — declared path absent in the host is skipped with evidence
# ---------------------------------------------------------------------------


def test_declared_path_absent_in_host_is_skipped(tmp_path: Path) -> None:
    host = tmp_path / "host"
    host.mkdir()
    worktree = _make_worktree(tmp_path / "worktree")

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert not (worktree / "core" / "node_modules").exists()
    assert "declared path skipped: core/node_modules (absent in host)" in evidence


# ---------------------------------------------------------------------------
# AC3 — no declaration / no extension file is a no-op
# ---------------------------------------------------------------------------


def test_no_extension_file_is_noop(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host")
    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True)

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert evidence == [NO_DECLARATION_LINE]
    assert not (worktree / "core").exists()


def test_extension_without_declaration_is_noop(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host")
    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True)
    _write_extension_json(worktree, {"someOtherKey": True})

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert evidence == [NO_DECLARATION_LINE]
    assert not (worktree / "core").exists()


def test_empty_declaration_is_noop(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree", declared=())

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert evidence == [NO_DECLARATION_LINE]


def test_declaration_is_read_from_worktree_not_host(tmp_path: Path) -> None:
    """A stale host declaration must not mask the audited commit's (absent) one."""
    host = _make_host(tmp_path / "host", declare_in_host=True)
    worktree = tmp_path / "worktree"
    worktree.mkdir(parents=True)

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert evidence == [NO_DECLARATION_LINE]
    assert not (worktree / "core").exists()


# ---------------------------------------------------------------------------
# AC4 — unreadable or malformed declaration JSON is warned, not fatal
# ---------------------------------------------------------------------------


def test_malformed_declaration_json_warns_and_is_not_fatal(
    tmp_path: Path,
) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree")
    data_path = worktree / EXTENSION_DIR / "extension.json"
    data_path.write_text("{not valid json", encoding="utf-8")

    with pytest.warns(ExpectedDirtyWarning):
        evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert evidence == [NO_DECLARATION_LINE]
    assert not (worktree / "core" / "node_modules").exists()


def test_invalid_declaration_value_warns_and_is_not_fatal(
    tmp_path: Path,
) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree")
    _write_extension_json(worktree, {"ignoreDirtyPaths": 42})

    with pytest.warns(ExpectedDirtyWarning):
        evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert evidence == [NO_DECLARATION_LINE]


# ---------------------------------------------------------------------------
# AC5 — non-directory host source is skipped with evidence
# ---------------------------------------------------------------------------


def test_non_directory_host_source_is_skipped(tmp_path: Path) -> None:
    host = tmp_path / "host"
    host.mkdir()
    stray = host / "core"
    stray.mkdir()
    (stray / "node_modules").write_text("i am a file", encoding="utf-8")
    worktree = _make_worktree(tmp_path / "worktree")

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    target = worktree / "core" / "node_modules"
    assert not target.is_symlink()
    assert (host / "core" / "node_modules").is_file()
    assert "declared path skipped: core/node_modules (not a directory in host)" in evidence


# ---------------------------------------------------------------------------
# AC6 — symlink creation failure is recorded, never raised
# ---------------------------------------------------------------------------


def test_symlink_failure_is_recorded_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree")

    def _boom(*args: object, **kwargs: object) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(worktree_deps.os, "symlink", _boom)

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert len(evidence) == 1
    line = evidence[0]
    assert line.startswith("declared path materialisation failed: core/node_modules")
    assert "Permission denied" in line
    assert not (worktree / "core" / "node_modules").is_symlink()


def test_one_failure_does_not_abort_remaining_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declared = ("first/dir", "second/dir")
    host = _make_host(tmp_path / "host", declared=declared)
    worktree = _make_worktree(
        tmp_path / "worktree",
        declared=declared,
        submodule_dirs=("first", "second"),
    )
    real_symlink = worktree_deps.os.symlink

    def _fail_first(src: object, dst: object, **kwargs: object) -> None:
        if str(dst).endswith("first/dir"):
            raise OSError(13, "Permission denied")
        real_symlink(src, dst, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(worktree_deps.os, "symlink", _fail_first)

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert any(line.startswith("declared path materialisation failed: first/dir") for line in evidence)
    assert "declared path linked: second/dir" in evidence
    assert (worktree / "second" / "dir").is_symlink()


# ---------------------------------------------------------------------------
# AC7 — pre-existing link whose target moved is reconciled
# ---------------------------------------------------------------------------


def test_stale_symlink_is_reconciled(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree")
    stale = tmp_path / "stale-target"
    stale.mkdir()
    link = worktree / "core" / "node_modules"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(stale, target_is_directory=True)

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert link.is_symlink()
    assert link.resolve() == (host / "core" / "node_modules").resolve()
    assert "declared path linked: core/node_modules" in evidence


def test_dangling_symlink_is_reconciled(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree")
    link = worktree / "core" / "node_modules"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(tmp_path / "gone", target_is_directory=True)

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert link.is_symlink()
    assert link.exists()
    assert link.resolve() == (host / "core" / "node_modules").resolve()
    assert "declared path linked: core/node_modules" in evidence


def test_correct_existing_link_is_left_alone(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree")
    link = worktree / "core" / "node_modules"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(host / "core" / "node_modules", target_is_directory=True)

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert link.is_symlink()
    assert link.resolve() == (host / "core" / "node_modules").resolve()
    assert "declared path skipped: core/node_modules (already linked)" in evidence


# ---------------------------------------------------------------------------
# AC8 — pre-existing real file/directory at the target is never overwritten
# ---------------------------------------------------------------------------


def test_existing_real_file_is_never_overwritten(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree")
    target = worktree / "core" / "node_modules"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("precious", encoding="utf-8")

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert target.is_file() and not target.is_symlink()
    assert target.read_text(encoding="utf-8") == "precious"
    assert "declared path skipped: core/node_modules (target already exists)" in evidence


def test_existing_real_directory_is_never_overwritten(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree")
    target = worktree / "core" / "node_modules"
    target.mkdir(parents=True)
    (target / "sentinel").write_text("do not touch", encoding="utf-8")

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert target.is_dir() and not target.is_symlink()
    assert (target / "sentinel").read_text(encoding="utf-8") == "do not touch"
    assert "declared path skipped: core/node_modules (target already exists)" in evidence


# ---------------------------------------------------------------------------
# AC9 — evidence lines are greppable and match the documented prefixes
# ---------------------------------------------------------------------------


def test_every_evidence_line_matches_a_documented_prefix(tmp_path: Path) -> None:
    declared = ("a/dir", "b/dir", "c/dir")
    host = _make_host(tmp_path / "host", declared=("a/dir", "b/dir"))
    worktree = _make_worktree(
        tmp_path / "worktree",
        declared=declared,
        submodule_dirs=("a", "b", "c"),
    )

    evidence = _evidence_lines(
        worktree_deps.materialise_expected_dirty_paths(worktree, host)
    )

    assert evidence, "expected at least one evidence line"
    for line in evidence:
        assert line.startswith(EVIDENCE_PREFIXES), f"unexpected evidence line: {line!r}"
    # One line per declared path: a linked, a skipped (absent) and a linked.
    assert len(evidence) == 3


def test_escaping_declaration_entry_is_skipped_not_linked(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host", declared=("../outside",))
    outside = host.parent / "outside"
    outside.mkdir(exist_ok=True)
    worktree = _make_worktree(
        tmp_path / "worktree", declared=("../outside",), submodule_dirs=()
    )

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert evidence == ["declared path skipped: ../outside (invalid declaration entry)"]
    assert not (worktree.parent / "outside").is_symlink()


# ---------------------------------------------------------------------------
# AC10 — nothing is copied, installed or package-managed (symlinks only)
# ---------------------------------------------------------------------------


def test_materialisation_is_symlink_only_and_host_is_untouched(
    tmp_path: Path,
) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree")
    host_sentinel = host / "core" / "node_modules" / "package.json"

    def _snapshot() -> dict[str, object]:
        state: dict[str, object] = {}
        for p in sorted(host.rglob("*")):
            rel = str(p.relative_to(host))
            if p.is_symlink():
                state[rel] = ("symlink", os.readlink(p))
            elif p.is_dir():
                state[rel] = "dir"
            else:
                state[rel] = p.read_bytes()
        return state

    host_before = _snapshot()

    worktree_deps.materialise_expected_dirty_paths(worktree, host)

    # The worktree entry is a symlink, not a copied directory tree.
    link = worktree / "core" / "node_modules"
    assert link.is_symlink()
    # Nothing was copied into the worktree: the only entry under core/ is the
    # link itself (a copied tree would leave real files behind).
    assert sorted(p.name for p in (worktree / "core").iterdir()) == ["node_modules"]
    assert not host_sentinel.is_symlink()
    # The host checkout is untouched.
    assert _snapshot() == host_before
    # No package-manager artefacts were fabricated in the worktree.
    assert not (worktree / "package-lock.json").exists()
    assert not (worktree / "node_modules").exists()


def test_absent_declared_path_yields_single_skip_line(tmp_path: Path) -> None:
    host = _make_host(tmp_path / "host")
    worktree = _make_worktree(tmp_path / "worktree", declared=("x/y",))

    evidence = worktree_deps.materialise_expected_dirty_paths(worktree, host)

    assert evidence == ["declared path skipped: x/y (absent in host)"]
