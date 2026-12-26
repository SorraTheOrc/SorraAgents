"""Shared ``ignoreDirtyPaths`` declaration parser (SA-0MUYEV5AO006V0HK).

The ``implement`` skill's project-local extension
(``<project_root>/.pi/skills_extensions/implement/extension.json``) may declare
``ignoreDirtyPaths`` — repository-relative path prefixes that are expected to
be dirty and therefore must not hard-fail the worktree dirty-tree gates.

Two consumers read the same declaration with *different* failure contracts:

- **Strict** (:func:`parse_expected_dirty` / :func:`expected_dirty_paths`) —
  the safety-gate path used by ``implement.py start``/``finish``. A malformed
  ``extension.json`` or declaration raises :class:`SkillExtensionError` naming
  the file: a broken declaration must never silently widen the gate. Entries
  are returned verbatim (trailing slashes included); prefix matching normalises
  them, so ``.llm-wiki/`` and ``.llm-wiki`` are equivalent.
- **Best-effort** (:func:`expected_dirty_paths_best_effort`) — the harness
  provisioning path (audit / merge-gate worktree bootstrap), which must never
  abort on a project-configuration problem. Malformed JSON, a non-list value or
  a non-string/empty entry is skipped with an :class:`ExpectedDirtyWarning` and
  the result is an empty (or partial) tuple. Returned prefixes are normalised
  (whitespace and trailing ``/`` stripped).

Single source of truth for the ``ignoreDirtyPaths`` parsing logic: ``implement.py``
delegates here rather than keeping a second copy.
"""

from __future__ import annotations

import warnings
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from shared.skill_extensions import SkillExtension, SkillExtensionError, load_extension

__all__ = [
    "EXPECTED_DIRTY_KEY",
    "IMPLEMENT_SKILL_NAME",
    "ExpectedDirtyWarning",
    "_parse_expected_dirty",
    "expected_dirty_paths",
    "expected_dirty_paths_best_effort",
    "load_implement_extension",
    "normalise_expected_dirty_paths",
    "parse_expected_dirty",
]

#: Skill name whose project-local extension carries the declaration.
IMPLEMENT_SKILL_NAME = "implement"
#: ``extension.json`` key holding the project's expected-dirty path prefixes.
EXPECTED_DIRTY_KEY = "ignoreDirtyPaths"


class ExpectedDirtyWarning(UserWarning):
    """Emitted when a malformed declaration is tolerated (best-effort path)."""


def load_implement_extension(
    project_root: str | Path | None = None,
) -> SkillExtension | None:
    """Load the project-local ``implement`` skill extension.

    Discovery follows the shared convention
    (``<project_root>/.pi/skills_extensions/implement/``, contract
    SA-0MSQ7MQEJ0064ZB0): the project root defaults to the invoking git root,
    falling back to the cwd. Absence is a no-op and returns ``None``; a
    present-but-malformed ``extension.json`` raises
    :class:`SkillExtensionError` (the loader's loud-failure contract).
    """
    extension = load_extension(IMPLEMENT_SKILL_NAME, project_root)
    return extension if extension.present else None


def _parse_expected_dirty(extension: SkillExtension | None) -> tuple[str, ...]:
    """Parse the expected-dirty declaration from a loaded extension (strict).

    The declaration is a list of repository-relative path prefixes under the
    ``ignoreDirtyPaths`` key. Entries are returned verbatim. A non-string or
    empty entry, or a non-list/non-string value, is a project configuration
    error and raises :class:`SkillExtensionError` naming the file — a malformed
    declaration must never silently change the dirty-tree gate.
    """
    if extension is None:
        return ()
    raw = extension.data.get(EXPECTED_DIRTY_KEY)
    if raw is None:
        return ()
    if isinstance(raw, str):
        entries: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        entries = list(raw)
    else:
        raise SkillExtensionError(
            f"Invalid '{EXPECTED_DIRTY_KEY}' in {extension.data_path}: "
            "expected a string or a list of strings."
        )
    paths: list[str] = []
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            raise SkillExtensionError(
                f"Invalid '{EXPECTED_DIRTY_KEY}' entry {entry!r} in "
                f"{extension.data_path}: every entry must be a non-empty string."
            )
        paths.append(entry.strip())
    return tuple(paths)


#: Public name retained for existing consumers/tests of the shared module.
parse_expected_dirty = _parse_expected_dirty


def expected_dirty_paths(
    project_root: str | Path | None = None,
) -> tuple[str, ...]:
    """Return the project-declared expected-dirty path prefixes (strict).

    Loads (and validates) the implement extension for *project_root*. Returns
    an empty tuple when no extension — or no ``ignoreDirtyPaths`` declaration —
    is present, so an absent extension is a no-op.
    """
    return parse_expected_dirty(load_implement_extension(project_root))


def normalise_expected_dirty_paths(entries: Iterable[str]) -> tuple[str, ...]:
    """Normalise declared prefixes: strip whitespace and trailing slashes.

    ``".llm-wiki/"`` becomes ``".llm-wiki"``; empty results are dropped.
    """
    normalised: list[str] = []
    for entry in entries:
        cleaned = entry.strip().rstrip("/").strip()
        if cleaned:
            normalised.append(cleaned)
    return tuple(normalised)


def expected_dirty_paths_best_effort(
    project_root: str | Path | None = None,
) -> tuple[str, ...]:
    """Return the declared expected-dirty prefixes, tolerating malformed input.

    Never raises: a malformed ``extension.json``, a non-list/non-string
    declaration value or an unreadable file yields an empty tuple with an
    :class:`ExpectedDirtyWarning`; a non-string or empty entry is skipped with
    a warning. Returned prefixes are normalised (see
    :func:`normalise_expected_dirty_paths`).
    """
    try:
        extension = load_implement_extension(project_root)
    except (SkillExtensionError, OSError, ValueError) as exc:
        warnings.warn(
            f"Ignoring malformed '{EXPECTED_DIRTY_KEY}' declaration: {exc}",
            ExpectedDirtyWarning,
            stacklevel=2,
        )
        return ()
    if extension is None:
        return ()
    raw = extension.data.get(EXPECTED_DIRTY_KEY)
    if raw is None:
        return ()
    if isinstance(raw, str):
        entries: list[Any] = [raw]
    elif isinstance(raw, (list, tuple)):
        entries = list(raw)
    else:
        warnings.warn(
            f"Ignoring invalid '{EXPECTED_DIRTY_KEY}' in {extension.data_path}: "
            "expected a string or a list of strings.",
            ExpectedDirtyWarning,
            stacklevel=2,
        )
        return ()
    valid: list[str] = []
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            warnings.warn(
                f"Skipping invalid '{EXPECTED_DIRTY_KEY}' entry {entry!r} in "
                f"{extension.data_path}: every entry must be a non-empty string.",
                ExpectedDirtyWarning,
                stacklevel=2,
            )
            continue
        valid.append(entry)
    return normalise_expected_dirty_paths(valid)
