"""Language detection and linter probing for code quality automation.

Provides:
  - detect_languages(): Scan a project directory for known file extensions
    and return a list of detected language names.
  - probe_linter(): Resolve a linter in the probe order below and return
    structured availability information with the resolution source and reason.
  - resolve_project_local(): Bounded upward walk from a scan root for a
    project-pinned linter binary.

Probe order
-----------
:func:`probe_linter` resolves each linter in one fixed order — project-local
``node_modules/.bin/<linter>`` → ``PATH`` → unavailable — network-free and
never spawning a subprocess. The project-local walk starts at the scan root
and climbs to the enclosing git worktree, so a linter pinned as a devDependency
always wins over a different binary on the runner's ``PATH``.

The result is additive over the historic ``name`` / ``available`` keys: it
carries ``name``, ``available``, ``source``, ``command`` and ``reason``, where
``reason`` is ``project_local``, ``path`` or ``linter_unavailable``. A
``linter_unavailable`` reason records that the probe found nothing — never
that the project is clean.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

# ---------------------------------------------------------------------------
# Language-to-extension mapping
# ---------------------------------------------------------------------------
# Each language maps to a set of file extensions that identify it.
# Extensions are lowercase and compared case-insensitively.

LANGUAGE_EXTENSIONS: dict[str, set[str]] = {
    "python": {".py", ".pyi", ".pyx"},
    "typescript": {".ts", ".tsx"},
    "markdown": {".md", ".markdown"},
    "shell": {".sh", ".bash", ".zsh", ".ksh"},
    "javascript": {".js", ".mjs", ".cjs", ".jsx"},
    "csharp": {".cs", ".csproj"},
}

# Linters we can probe for each language.
LANGUAGE_LINTERS: dict[str, list[str]] = {
    "python": ["ruff"],
    "typescript": ["eslint"],
    "markdown": ["markdownlint"],
    "shell": ["shellcheck"],
    "javascript": ["eslint"],
    "csharp": ["dotnet-format"],
}

# ---------------------------------------------------------------------------
# Project-local linter resolution (SA-0MXAQVN96002M843)
# ---------------------------------------------------------------------------

#: Linters installed as a Node devDependency. These are resolved from the
#: project's ``node_modules/.bin`` as well as from ``PATH``; non-Node
#: ecosystems keep the PATH probe.
NODE_LINTERS: frozenset[str] = frozenset({"eslint", "markdownlint"})

#: ``source`` values reported by :func:`probe_linter`.
SOURCE_PROJECT_LOCAL = "project-local"
SOURCE_PATH = "path"

#: ``reason`` values reported by :func:`probe_linter` (machine-readable).
REASON_PROJECT_LOCAL = "project_local"
REASON_PATH = "path"
REASON_UNAVAILABLE = "linter_unavailable"

#: Per-run cache of the project-local walk keyed by ``(linter, scan root)``.
#: Only the filesystem walk is cached — the ``PATH`` lookup stays live so
#: ``shutil.which`` patches in tests (and a changed PATH) are honoured.
_PROJECT_LOCAL_CACHE: dict[tuple[str, str], str | None] = {}


def probe_cache_clear() -> None:
    """Drop every cached project-local resolution (tests / long-lived runs)."""
    _PROJECT_LOCAL_CACHE.clear()


def _normalise_scan_root(
    scan_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Return *scan_root* (or the cwd) as an absolute :class:`Path`."""
    root = Path.cwd() if scan_root is None else Path(scan_root)
    try:
        return root.resolve()
    except OSError:  # pragma: no cover - defensive
        return root.absolute()


def _walk_for_local_binary(linter_name: str, start: Path) -> str | None:
    """Walk up from *start* for ``node_modules/.bin/<linter_name>``.

    The walk stops at the enclosing git worktree (the first ancestor holding
    a ``.git`` marker, checked inclusive) when one exists, else at the
    filesystem root, so a stray binary far above the project is never used.
    """
    current = start
    while True:
        candidate = current / "node_modules" / ".bin" / linter_name
        if candidate.is_file():
            return str(candidate)
        if (current / ".git").exists():
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent


def resolve_project_local(
    linter_name: str,
    scan_root: str | os.PathLike[str] | None = None,
) -> str | None:
    """Resolve a project-local linter binary for *linter_name*.

    Walks up from *scan_root* to the nearest ancestor that holds
    ``node_modules/.bin/<linter_name>`` (bounded by the enclosing git worktree
    when determinable, else the filesystem root), so a scan scoped to ``src/``
    still finds the project root's pinned linter. Only :data:`NODE_LINTERS`
    participate; other linters return ``None`` without touching the filesystem.
    The result (including a negative result) is cached per
    ``(linter_name, scan root)`` until :func:`probe_cache_clear`.

    Returns:
        The absolute path string of the binary, or ``None`` when absent.
    """
    if linter_name not in NODE_LINTERS:
        return None
    root = _normalise_scan_root(scan_root)
    key = (linter_name, str(root))
    if key in _PROJECT_LOCAL_CACHE:
        return _PROJECT_LOCAL_CACHE[key]
    resolved = _walk_for_local_binary(linter_name, root)
    _PROJECT_LOCAL_CACHE[key] = resolved
    return resolved

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def detect_languages(
    project_root: str | os.PathLike[str] | None = None,
) -> list[str]:
    """Detect programming languages present in *project_root*.

    Scans the directory tree (recursively) for files with recognised
    extensions and returns a sorted list of language names detected.

    Hidden directories (names starting with ``.``) are skipped.

    Also detects Node.js projects via ``package.json`` presence.

    Args:
        project_root: Path to the project root directory.
                      If None or not provided, defaults to the current
                      working directory.

    Returns:
        A sorted list of language names (e.g. ``["python", "typescript"]``).
        Returns an empty list if the directory does not exist or no
        recognised files are found.
    """
    if project_root is None:
        root = Path.cwd()
    elif isinstance(project_root, os.PathLike):
        root = Path(project_root)
    else:
        root = Path(str(project_root))

    if not root.is_dir():
        return []

    detected: set[str] = set()

    for dirpath, dirnames, filenames in os.walk(root):
        # Skip hidden directories
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]

        for filename in filenames:
            ext = os.path.splitext(filename)[1].lower()
            for language, extensions in LANGUAGE_EXTENSIONS.items():
                if ext in extensions:
                    detected.add(language)

    # Detect Node.js via package.json in the root directory
    if (root / "package.json").exists():
        detected.add("javascript")

    return sorted(detected)


def probe_linter(
    linter_name: str,
    project_root: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """Resolve *linter_name* from the project root, then from the system PATH.

    Resolution order (network-free, never spawns a subprocess):

    1. a project-pinned Node binary ``node_modules/.bin/<linter_name>`` found
       by walking up from *project_root* (:func:`resolve_project_local`);
    2. the binary found on ``PATH`` (``shutil.which``);
    3. unavailable.

    Args:
        linter_name: The name of the linter executable (e.g. ``"ruff"``,
                     ``"eslint"``).
        project_root: Directory the scan is scoped to; the project-local walk
                      starts here (default: the current working directory).

    Returns:
        A dict with keys ``name`` (str), ``available`` (bool), ``source``
        (``"project-local"`` | ``"path"`` | ``None``), ``command`` (the
        resolved executable path or ``None``) and ``reason`` (a short
        machine-readable string: ``"project_local"``, ``"path"`` or
        ``"linter_unavailable"``). The historic ``name`` / ``available`` keys
        keep their meaning.
        Example: ``{"name": "eslint", "available": True, ...}``
    """
    local = resolve_project_local(linter_name, project_root)
    if local is not None:
        return {
            "name": linter_name,
            "available": True,
            "source": SOURCE_PROJECT_LOCAL,
            "command": local,
            "reason": REASON_PROJECT_LOCAL,
        }
    path_binary = shutil.which(linter_name)
    if path_binary is not None:
        return {
            "name": linter_name,
            "available": True,
            "source": SOURCE_PATH,
            "command": path_binary,
            "reason": REASON_PATH,
        }
    return {
        "name": linter_name,
        "available": False,
        "source": None,
        "command": None,
        "reason": REASON_UNAVAILABLE,
    }


def get_linters_for_language(language: str) -> list[str]:
    """Return the list of linter names recommended for a given language.

    Args:
        language: A language name returned by :func:`detect_languages`.

    Returns:
        A list of linter executable names. Returns an empty list for
        unknown languages.
    """
    return list(LANGUAGE_LINTERS.get(language, []))


def get_linters_for_project(
    project_root: str | os.PathLike[str] | None = None,
) -> list[dict[str, object]]:
    """Convenience: detect languages and probe linters in one call.

    Args:
        project_root: Path to the project root (same semantics as
                      :func:`detect_languages`).

    Returns:
        A list of probe results — one dict per linter per detected
        language. Each dict has the keys returned by :func:`probe_linter`
        (``name``, ``available``, ``source``, ``command``, ``reason``).
    """
    languages = detect_languages(project_root)
    linters: list[dict[str, object]] = []
    for lang in languages:
        for linter_name in get_linters_for_language(lang):
            result = probe_linter(linter_name, project_root)
            if result not in linters:
                linters.append(result)
    return linters


def get_full_report(
    project_root: str | os.PathLike[str] | None = None,
) -> dict[str, object]:
    """Return a complete structured report combining detection and probing.

    Args:
        project_root: Path to the project root.

    Returns:
        A dict with keys:
          - ``languages``: list of detected language names
          - ``linters``: list of probe results (each with ``name``,
            ``available``, ``source``, ``command``, ``reason``)
        Suitable for JSON serialization.
    """
    languages = detect_languages(project_root)
    linters: list[dict[str, object]] = []
    seen: set[str] = set()
    for lang in languages:
        for linter_name in get_linters_for_language(lang):
            if linter_name not in seen:
                seen.add(linter_name)
                linters.append(probe_linter(linter_name, project_root))
    return {"languages": languages, "linters": linters}
