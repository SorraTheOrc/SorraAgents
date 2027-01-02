
# <!-- REFACTOR-WL-0MXW1JOSY007T5XG
# smell: bug_risk
# severity: medium
# description: `subprocess.run` without explicit `check` argument
# -->
"""Shared reader for the ``## Code Root`` work-item declaration.

One reader answers "which repository delivers this work item?" for every
consumer (``implement.py`` today, ``audit_runner.py`` later), so the two sides
cannot disagree about where an item's code lives. It follows the
``## Key Files`` precedent in :mod:`shared.key_files`: the same
heading-regex approach and the same "one parser for every consumer" contract.
Any second consumer must call :func:`resolve_code_root` rather than parsing
the description, checking precedence or validating paths itself.

Precedence is exactly: explicit flag > ``IMPLEMENT_CODE_ROOT`` > the
``## Code Root`` declaration > the worklog checkout (reported as
``worklog-checkout``). A declared value that is unusable is returned as a
named rejection (``error`` and ``reason``) and never silently ignored or
downgraded to the default. The result is always the structured mapping
``{"code_root", "source", "error", "reason"}`` — never a bare path that would
conflate "not declared" with "declared but unusable".

Stdlib-only and import-safe by file location (no package context assumed),
matching the documented constraint of ``shared/key_files.py``.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable

#: Provenance vocabulary reported in ``resolve_code_root()["source"]``.
SOURCE_FLAG = "flag"
SOURCE_ENVIRONMENT = "environment"
SOURCE_DECLARATION = "declaration"
SOURCE_WORKLOG_CHECKOUT = "worklog-checkout"
ENV_VAR = "IMPLEMENT_CODE_ROOT"

#: Named rejection reasons reported in ``resolve_code_root()["reason"]``.
REASON_MULTIPLE_PATHS = "multiple_paths"
REASON_RELATIVE_PATH = "relative_path"
REASON_PATH_NOT_FOUND = "path_not_found"
REASON_NOT_A_GIT_ROOT = "not_a_git_root"
REASON_EMPTY_DECLARATION = "empty_declaration"

# Matches ``## Code Root`` heading form and the bold ``**Code Root:**`` form
# (optionally with the path on the same line), mirroring the ``## Key Files``
# regex in shared/key_files.py.
CODE_ROOT_HEADING_RE = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]*Code Root[ \t]*"
    r"|\*\*Code Root:?\*\*[ \t]*(?P<inline>.*?))[ \t]*$",
    re.MULTILINE | re.IGNORECASE,
)

# Environment variables that override ``git -C <path>`` and would make
# validation inspect the wrong repository.
_GIT_OVERRIDE_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_CONFIG",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)

# Injectable toplevel resolver: tests can replace this module attribute (or
# pass ``runner=`` to resolve_code_root) to avoid spawning git subprocesses.
_GIT_TOPLEVEL_RUNNER: Callable[[str], str | None] | None = None


def _default_git_toplevel_runner(path: str) -> str | None:
    """Return the git working-tree root containing *path*, else ``None``."""
    env = os.environ.copy()
    for name in _GIT_OVERRIDE_ENV_VARS:
        env.pop(name, None)
    try:
        completed = subprocess.run(
            ["git", "-C", path, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    top = completed.stdout.strip()
    return top or None


def _git_toplevel(
    path: str, runner: Callable[[str], str | None] | None = None
) -> str | None:
    """Resolve the git toplevel for *path* via the injectable runner."""
    active = runner or _GIT_TOPLEVEL_RUNNER or _default_git_toplevel_runner
    return active(path)


def _normalise(value: str) -> str:
    """Strip decoration, expand ``~``/``$HOME`` and drop trailing slashes."""
    text = value.strip()
    if len(text) >= 2 and text.startswith("`") and text.endswith("`"):
        text = text[1:-1].strip()
    else:
        text = text.strip("`").strip()
    if not text:
        return ""
    text = os.path.expandvars(text)
    text = os.path.expanduser(text)
    if text != "/":
        text = text.rstrip("/")
    return text


def _extract_declaration_entries(description: str) -> list[str] | None:
    """Return raw entries from the Code Root section, or ``None`` if absent."""
    if not description:
        return None
    match = CODE_ROOT_HEADING_RE.search(description)
    if not match:
        return None
    entries: list[str] = []
    inline = (match.group("inline") or "").strip()
    if inline:
        entries.append(inline)
    for line in description[match.end():].splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # A further markdown heading, or a standalone bold section marker,
        # ends the Code Root section (same rule as Key Files).
        if re.match(r"^#{1,6}[ \t]", stripped) or (
            stripped.startswith("**") and not stripped.startswith("- ")
        ):
            break
        if stripped.startswith(("- ", "* ")):
            stripped = stripped[2:].strip()
        if stripped:
            entries.append(stripped)
    return entries


def extract_code_root_from_description(description: str) -> str | None:
    """Extract the declared code root from a work item description.

    Returns ``None`` when no ``## Code Root`` section is present, ``""`` when
    the section is empty or whitespace-only (so resolution can report it as
    an error rather than "no declaration"), and otherwise the normalised
    declaration: surrounding whitespace and backticks stripped, ``~`` and
    ``$HOME`` expanded and trailing slashes removed. When the section names
    several paths the first normalised entry is returned; callers that need
    ambiguity handling must use :func:`resolve_code_root`, which rejects it.
    """
    entries = _extract_declaration_entries(description)
    if entries is None:
        return None
    if not entries:
        return ""
    return _normalise(entries[0])


def _rejected(source: str, reason: str, message: str) -> dict:
    return {
        "code_root": None,
        "source": source,
        "error": message,
        "reason": reason,
    }


def _resolved(value: str, source: str) -> dict:
    return {
        "code_root": value,
        "source": source,
        "error": None,
        "reason": None,
    }


def _validate_candidate(
    raw: str,
    source: str,
    runner: Callable[[str], str | None] | None,
) -> dict:
    value = _normalise(raw)
    if not value:
        return _rejected(
            source,
            REASON_EMPTY_DECLARATION,
            f"{source} code root is empty",
        )
    if not os.path.isabs(value):
        return _rejected(
            source,
            REASON_RELATIVE_PATH,
            f"code root must be an absolute path: {value!r}",
        )
    value = os.path.normpath(value)
    if not os.path.exists(value):
        return _rejected(
            source,
            REASON_PATH_NOT_FOUND,
            f"code root does not exist: {value}",
        )
    if not os.path.isdir(value):
        return _rejected(
            source,
            REASON_NOT_A_GIT_ROOT,
            f"code root is not a git working-tree root: {value}",
        )
    toplevel = _git_toplevel(value, runner)
    if not toplevel or os.path.realpath(toplevel) != os.path.realpath(value):
        return _rejected(
            source,
            REASON_NOT_A_GIT_ROOT,
            f"code root is not a git working-tree root: {value}",
        )
    return _resolved(value, source)


def resolve_code_root(
    flag: str | None = None,
    env: str | None = None,
    description: str | None = None,
    *,
    runner: Callable[[str], str | None] | None = None,
) -> dict:
    """Resolve the delivery repository for a work item.

    Precedence: explicit *flag* > ``IMPLEMENT_CODE_ROOT`` (explicit *env* or
    the process environment) > the ``## Code Root`` declaration in
    *description* > the worklog checkout (current git working-tree root).
    Empty values fall through to the next rung; a non-empty but unusable
    value is rejected with a named ``reason`` and never downgraded.
    """
    if flag is not None and str(flag).strip():
        return _validate_candidate(str(flag), SOURCE_FLAG, runner)

    env_value = env if env is not None else os.environ.get(ENV_VAR)
    if env_value is not None and str(env_value).strip():
        return _validate_candidate(str(env_value), SOURCE_ENVIRONMENT, runner)

    entries = _extract_declaration_entries(description or "")
    if entries is not None:
        if not entries:
            return _rejected(
                SOURCE_DECLARATION,
                REASON_EMPTY_DECLARATION,
                "Code Root declaration is empty",
            )
        if len(entries) > 1:
            return _rejected(
                SOURCE_DECLARATION,
                REASON_MULTIPLE_PATHS,
                "Code Root declaration names multiple paths: "
                + ", ".join(entries),
            )
        return _validate_candidate(entries[0], SOURCE_DECLARATION, runner)

    cwd = os.getcwd()
    toplevel = _git_toplevel(cwd, runner)
    if not toplevel:
        return _rejected(
            SOURCE_WORKLOG_CHECKOUT,
            REASON_NOT_A_GIT_ROOT,
            f"worklog checkout is not a git working-tree root: {cwd}",
        )
    return _resolved(os.path.normpath(toplevel), SOURCE_WORKLOG_CHECKOUT)
