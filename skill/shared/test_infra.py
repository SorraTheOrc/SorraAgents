"""Infrastructure-failure detection for suite runs in isolated worktrees.

SA-0MWQZGZ83001RSO6: the audit's F3 execution worktree is a fresh
``origin/dev`` checkout. ``node_modules`` is gitignored, so a suite that
exercises a vendored pi package under ``.pi/packages/<pkg>/`` can fail with
``Cannot find package '…'`` inside the worktree while passing in the populated
checkout. Such a failure is an artefact of the harness, not a product defect.

A failure is classified as **infrastructure** only when *all* of the following
hold (conservative, evidence-based — never inferred similarity):

1. the failure text names a missing module/package (Node
   ``MODULE_NOT_FOUND``/``ERR_MODULE_NOT_FOUND``, ``Cannot find module/package``,
   Python ``ModuleNotFoundError``, or TypeScript ``TS2307``);
2. an importer/test path in the text resolves **inside** the isolated
   worktree (proving the failure happened there); and
3. the named dependency **exists** in the populated checkout (proving it is
   not genuinely absent).

A failure that fails any condition returns ``None`` and is treated as a product
failure. There is deliberately no fuzzy matching: suppressing a genuine failure
on a stable checkout is far worse than triaging a rare environmental one.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

#: Notice code recorded on a suppressed infrastructure verdict. Mirrors the
#: ``detect_phantom`` notice contract: a caller can pass this explicit code and
#: the triage helper will not mint an item for it.
INFRA_NOTICE_CODE = "missing_dependency_in_worktree"

#: Patterns that prove a missing-module/package failure. The named dependency
#: is captured in the ``dependency`` group where available.
_MISSING_DEPENDENCY_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Node ESM + CJS: "Cannot find package 'x' imported from …" /
    # "Cannot find module 'x'"
    re.compile(r"Cannot find (?:module|package) '([^']+)'"),
    re.compile(r'Cannot find (?:module|package) "([^"]+)"'),
    # Node require() error code
    re.compile(r"\bMODULE_NOT_FOUND\b"),
    re.compile(r"\bERR_MODULE_NOT_FOUND\b"),
    # Python
    re.compile(r"ModuleNotFoundError: No module named '([^']+)'"),
    re.compile(r'ModuleNotFoundError: No module named "([^"]+)"'),
    # TypeScript: "error TS2307: Cannot find module 'x' or its corresponding
    # type declarations."
    re.compile(r"error TS2307: Cannot find module '([^']+)'"),
)

#: A filesystem-looking path token. Deliberately permissive; the caller then
#: checks it resolves under the worktree.
_PATH_TOKEN_RE = re.compile(r"(?:/[A-Za-z0-9._@+\-]+){2,}")


def detect_missing_dependency(text: str) -> dict[str, Any] | None:
    """Return the named missing dependency when *text* proves one, else ``None``.

    Recognises Node's ``MODULE_NOT_FOUND``/``ERR_MODULE_NOT_FOUND`` and
    ``Cannot find module/package 'x'``, Python's ``ModuleNotFoundError`` and
    TypeScript's ``TS2307``. The dependency name is reported when the pattern
    captures it (Node/Python/TypeScript); for the bare Node error codes the
    ``dependency`` key is ``None`` but the failure still counts as a
    missing-dependency signal.

    Args:
        text: The failure text (stdout/stderr/stack trace).

    Returns:
        ``{"dependency": <name or None>, "signal": <matched description>}``
        when a missing-dependency signal is present, else ``None``.
    """
    if not text:
        return None
    for pattern in _MISSING_DEPENDENCY_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        dependency = None
        if match.groups():
            dependency = match.group(1)
        return {
            "dependency": dependency,
            "signal": match.group(0),
        }
    return None


def _resolved_under(path: str, root: Path) -> bool:
    """Return True when *path* resolves inside *root*."""
    try:
        candidate = Path(path).resolve()
    except (OSError, ValueError):
        return False
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def find_importer_in_worktree(text: str, worktree_root: Path) -> Path | None:
    """Return the first path token in *text* that resolves under *worktree_root*.

    The token may be an importer (Node's ``imported from <path>``) or a test
    file from a Python traceback. Resolving the token (not just string
    prefix-matching) makes symlinked worktree roots behave correctly.

    Args:
        text: The failure text.
        worktree_root: The isolated worktree the suite ran in.

    Returns:
        The resolved importer path, or ``None`` when no token is inside the
        worktree.
    """
    if not text:
        return None
    for match in _PATH_TOKEN_RE.finditer(text):
        raw = match.group(0)
        if _resolved_under(raw, worktree_root):
            try:
                return Path(raw).resolve()
            except (OSError, ValueError):  # pragma: no cover - defensive
                continue
    return None


def dependency_present_in_checkout(
    main_checkout_root: Path,
    importer: Path,
    worktree_root: Path,
    dependency: str,
) -> bool:
    """Return True when *dependency* exists in the populated checkout.

    The search is bounded (no full-tree walk): it checks the repository-root
    ``node_modules``, every ``node_modules`` on the importer's path (relative to
    the worktree), and ``.pi/packages/*/node_modules`` — the shapes a vendored
    pi package uses. Scoped names (``@scope/name``) are handled because they
    are joined as a path.

    Args:
        main_checkout_root: The populated host checkout.
        importer: The resolved importer/test path inside the worktree.
        worktree_root: The isolated worktree root.
        dependency: The named missing dependency.

    Returns:
        True when the dependency resolves in the checkout.
    """
    if not dependency:
        return False
    # 1. Repository-root node_modules.
    if (main_checkout_root / "node_modules" / dependency).exists():
        return True

    # 2. node_modules on the importer's path, mirrored into the checkout.
    try:
        rel_importer = importer.relative_to(worktree_root)
    except ValueError:
        rel_importer = None
    if rel_importer is not None:
        for ancestor in rel_importer.parents:
            candidate = (
                main_checkout_root / ancestor / "node_modules" / dependency
            )
            if candidate.exists():
                return True
        # Also try the importer's own directory (a sibling node_modules).
        candidate = (
            main_checkout_root / rel_importer.parent / "node_modules" / dependency
        )
        if candidate.exists():
            return True

    # 3. Vendored pi packages.
    for candidate in main_checkout_root.glob(
        f".pi/packages/*/node_modules/{dependency}"
    ):
        if candidate.exists():
            return True
    return False


def classify_infrastructure_failure(
    failure: dict[str, Any],
    *,
    worktree_root: str | Path | None,
    main_checkout_root: str | Path | None,
) -> dict[str, Any] | None:
    """Classify *failure* as infrastructure, or ``None`` for a product failure.

    Fires only when the evidence proves environmental causality:

    * the suite ran in an **isolated** worktree (``worktree_root`` is set,
      exists, and differs from ``main_checkout_root``);
    * the failure text names a missing module/package;
    * a path in the text resolves **inside** the worktree; and
    * the named dependency **exists** in the populated checkout.

    Args:
        failure: A structured failure record (``test_name``,
            ``stdout_excerpt``, ``stack_trace``).
        worktree_root: The worktree the suite ran in.
        main_checkout_root: The populated host checkout.

    Returns:
        ``{"notice_code", "dependency", "importer", "reason"}`` when the
        failure is infrastructure, else ``None``.
    """
    if not worktree_root or not main_checkout_root:
        return None
    try:
        wt = Path(worktree_root).resolve()
        main = Path(main_checkout_root).resolve()
    except (OSError, ValueError):  # pragma: no cover - defensive
        return None
    # No isolation → no environmental causality to prove.
    if wt == main or not wt.is_dir() or not main.is_dir():
        return None

    text = "\n".join(
        str(failure.get(key, "") or "")
        for key in ("test_name", "stdout_excerpt", "stack_trace")
    )
    signal = detect_missing_dependency(text)
    if signal is None:
        return None

    importer = find_importer_in_worktree(text, wt)
    if importer is None:
        return None

    dependency = signal.get("dependency")
    if not dependency_present_in_checkout(main, importer, wt, dependency):
        return None

    return {
        "notice_code": INFRA_NOTICE_CODE,
        "dependency": dependency,
        "importer": str(importer),
        "reason": (
            f"missing dependency {dependency!r} resolves in the populated "
            f"checkout {main} but not in the isolated worktree {wt} "
            "(environmental, not a product failure)"
        ),
    }
