"""Work item creation from detected code smells.

Creates Worklog work items for pre-existing code smells so that technical
debt is tracked and can be addressed systematically.

Provides:
  - create_smell_work_item(): Create a single work item for one smell.
  - create_smell_work_items(): Batch-create work items for multiple smells,
    grouping same-identity findings into one item.
  - create_smell_work_items_mapped(): Batch-create and map each identity to
    its work item ID.
  - group_smells_by_identity(): Group smells by finding identity.
  - build_finding_key() / parse_finding_key(): Build and parse the exact
    ``<code>:<repo-relative-path>`` identity carried in each item.
  - parse_legacy_item_identity(): Reconstruct the ``<code>:<path>`` identity
    of a marker-less legacy refactor item from its structured fields, the
    ``## Code Smell:`` heading or the ``Refactor: <smell> in <path>`` title
    (shared with ``scripts/consolidate_duplicates.py``).
  - compute_content_fingerprint(): sha256 of the target file content + rule.
  - build_verification_command(): exact linter command that reproduces a
    finding (recorded so a later sweep can re-verify it).
  - severity_to_priority(): Map smell severity to work item priority.
  - build_smell_title(): Generate a work item title from a smell.
  - build_smell_description(): Generate a work item description from a smell.
  - has_existing_smell_comment(): Check for existing REFACTOR comments.

Usage:

    from refactor.workitem_creation import (
        create_smell_work_item,
        create_smell_work_items,
        has_existing_smell_comment,
    )

    smell = {"file": "src/main.py", "line": 42, "severity": "critical", ...}
    work_item_id = create_smell_work_item(smell)

    # Batch creation with duplicate prevention
    results = create_smell_work_items([smell1, smell2, smell3])
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

# Make the shared identity helpers importable when this module is loaded
# directly (e.g. by path in an isolated test) as well as as
# ``refactor.workitem_creation``. Appending keeps the repository root and the
# caller's search order ahead of the skills root.
_SKILLS_ROOT = Path(__file__).resolve().parents[1]
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.append(str(_SKILLS_ROOT))

from shared import finding_identity as _finding_identity  # noqa: E402
from shared.work_item_ownership import resolve_creation_target  # noqa: E402

LOG = logging.getLogger("refactor.workitem_creation")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Severity-to-priority mapping.
SEVERITY_PRIORITY_MAP: dict[str, str] = {
    "critical": "high",
    "high": "high",
    "medium": "medium",
    "low": "low",
}

# Default priority for unknown or missing severity values.
DEFAULT_PRIORITY = "medium"

# The tag applied to all smell-based work items.
REFACTOR_TAG = "Refactor"

# Prefix for work item titles.
TITLE_PREFIX = "Refactor:"

# Pattern to detect existing REFACTOR comments in source files.
REFACTOR_COMMENT_PATTERN = re.compile(
    r"REFACTOR-(\S+)\s*\n\s*(?:#|//|--|<!--)\s*smell:\s*(\S+)",
    re.MULTILINE,
)

# Machine-readable identity markers embedded in a work item's description.
#
# ``Refactor-Finding-Key: <code>:<repo-relative-path>`` is the exact identity
# a re-found smell is deduplicated on (SA-0MWE1E4GQ004E1JG). The line number
# is deliberately excluded so line drift cannot break the lookup, and the
# path is repository-relative so worktree-prefix drift cannot either.
FINDING_KEY_MARKER = "Refactor-Finding-Key:"
FINGERPRINT_MARKER = "Refactor-Fingerprint:"
AFFECTED_LINES_MARKER = "Refactor-Affected-Lines:"

# Exact linter command that reproduces the finding, recorded so a later
# re-verification sweep can re-run it verbatim instead of guessing
# (SA-0MW7Z1JCE009G6J3 AC1). Only linter-derived findings carry one.
VERIFICATION_CMD_MARKER = "Refactor-Verification-Command:"

# Ruff rule codes are an upper-case letter prefix followed by digits
# (e.g. ``S112``, ``SIM117``, ``PLW1510``). Only a code in this shape can be
# turned into a ``ruff check --select <RULE>`` command; anything else (an
# eslint kebab-case rule, an LLM smell type) is left without one so the
# sweep reports it ``unverifiable`` rather than guessing wrong.
_RUFF_CODE_RE = re.compile(r"^[A-Z]{1,6}[0-9]{1,4}$")

# Local parser for the identity marker, mirroring the audit-side
# ``CFP-Chore-Key`` precedent: one ``wl list`` call, then a regex parse here.
# Shared with the code-quality producer so both families' keys parse through
# the same path (SA-0MX61QKFQ0063C93 AC6).
_FINDING_KEY_RE = _finding_identity.FINDING_KEY_RE

# Local parser for the affected-line list marker. Used to decide whether a
# repeat finding observes genuinely new lines (append an occurrence comment)
# or the identical line set (silent dedupe, SA-0MWE1EGLM002KE7Z).
_AFFECTED_LINES_RE = re.compile(
    r"Refactor-Affected-Lines:[ \t]*([0-9][0-9, \t]*)", re.IGNORECASE
)

# Legacy (pre-identity-dedupe) forms that still carry a marker-less refactor
# item's identity — the shapes an intake rewrite leaves behind, and the
# backlog the consolidation tool collapses. Parsed only by the shared
# :func:`parse_legacy_item_identity` so the duplicate guard and
# ``scripts/consolidate_duplicates.py`` cannot drift (SA-0MWLLKNJU0015592).
# Both field styles in the backlog are matched: the refactor-skill style
# ``- **Code:** `S112` `` (colon inside the bold span) and the
# code-quality-review style ``- **Code**: S112`` (colon after it).
_LEGACY_CODE_RE = re.compile(r"\*\*Code:?\*\*[:\s]+`?([^`\n]+)`?")
_LEGACY_SMELL_RE = re.compile(r"^## Code Smell:\s*(\S+)", re.MULTILINE)
_LEGACY_FILE_RE = re.compile(r"\*\*File:?\*\*[:\s]+`?([^`\n]+)`?")
_LEGACY_TITLE_IN_RE = re.compile(r"\bin\s+(.+?)\s*$", re.IGNORECASE)

# Statuses that no longer track a finding. A completed/deleted item must not
# suppress a fresh filing (SA-0MWE1E4GQ004E1JG AC3).
FINDING_KEY_TERMINAL_STATUSES = frozenset({"completed", "deleted"})

# Marker carried by every audit-created false-positive chore title. The audit
# producer titles its chores ``ruff <RULE> in <path>:<line> — candidate false
# positive — producer decision required``, so the refactor guard queries by
# this marker and ignores the line when matching (SA-0MWE1EAR30045VHO AC1).
AUDIT_FP_TITLE_MARKER = "candidate false positive"

# Local parser for audit-family titles. Captures the linter, rule code and
# ``<path>[:<line>]``; the trailing line is stripped separately so line drift
# cannot break the cross-family identity.
_AUDIT_FP_TITLE_RE = re.compile(
    r"^(\S+)\s+(\S+)\s+in\s+(.+?)\s*—\s*candidate false positive",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def severity_to_priority(severity: Any) -> str:
    """Map a smell severity level to a Worklog priority.

    Args:
        severity: The severity value (``"critical"``, ``"high"``,
                  ``"medium"``, ``"low"``, or any other value).

    Returns:
        A Worklog priority string (``"high"``, ``"medium"``, ``"low"``).
    """
    if not isinstance(severity, str):
        return DEFAULT_PRIORITY
    return SEVERITY_PRIORITY_MAP.get(severity.lower(), DEFAULT_PRIORITY)


def _finding_code(smell: dict[str, Any]) -> str:
    """Return the rule/smell code that forms half of a finding's identity.

    Linter findings carry an explicit ``code``; LLM-derived smells may only
    carry a ``smell_type``. Falling back to the smell type keeps the identity
    meaningful instead of producing a bare ``:path`` key.
    """
    code = str(smell.get("code") or "").strip()
    if code:
        return code
    return str(smell.get("smell_type") or "unknown").strip()


def build_finding_key(
    smell: dict[str, Any], repo_root: str | None = None
) -> str:
    """Build the exact identity for a smell finding.

    The identity is ``<code>:<repository-relative path>``. Neither the line
    number nor an absolute/worktree path is part of it, so the same smell is
    recognised across line drift and across implement worktrees
    (SA-0MWE1E4GQ004E1JG AC1).

    Args:
        smell: A smell finding dict with ``file`` and ``code`` keys.
        repo_root: Optional repository root used to normalise an absolute
            ``file`` path (reuses the shared :func:`_repo_relative_path`).

    Returns:
        The identity string, e.g. ``"S112:skill/x.py"``.
    """
    code = _finding_code(smell)
    path = _repo_relative_path(smell.get("file", ""), repo_root)
    return f"{code}:{path}"


def parse_finding_key(key: str) -> dict[str, str]:
    """Parse a ``<rule>:<repository-relative path>`` finding key.

    Accepts both the refactor smell key and the code-quality key format —
    both serialise ``(rule, repository-relative path)`` as
    ``<rule>:<path>`` — so one parse path serves both families
    (SA-0MX61QKFQ0063C93 AC6). The key is split on the first colon only;
    file paths containing a colon are out of scope (matching the audit-side
    ``CFP-Chore-Key`` precedent, documented in ``skill/refactor/SKILL.md``).

    Args:
        key: An identity string. A value without a colon is treated as a code
            with an empty path.

    Returns:
        ``{"code": <code>, "path": <path>}``.
    """
    return _finding_identity.parse_finding_key(key)


def _normalise_finding_key(key: str, repo_root: str | None = None) -> str:
    """Normalise a finding key so equivalent identities compare equal."""
    parsed = parse_finding_key(key)
    code = parsed["code"]
    path = parsed["path"]
    normalised_path = _repo_relative_path(path, repo_root) if path else ""
    return f"{code}:{normalised_path}"


def parse_legacy_item_identity(item: dict[str, Any]) -> str | None:
    """Reconstruct the identity of a marker-less legacy refactor item.

    Legacy items — the pre-identity-dedupe backlog, or items intake rewrote
    and whose ``Refactor-Finding-Key:`` markers are gone — still carry their
    identity in structured fields, the smell heading or the title. The three
    sources are consulted in precedence order:

    1. the structured ``- **Code:**`` / ``- **File:**`` description fields;
    2. the ``## Code Smell:`` heading (the recorded rule/smell) together
       with the ``- **File:**`` field;
    3. the ``Refactor: <smell> in <path>`` title — the path from the title's
       ``in <path>`` suffix, the code from the recorded rule/smell (source
       1's field, else source 2's heading).

    Both halves must be established: when either the code or the path cannot
    be determined the item is unidentifiable and ``None`` is returned
    (fail open — a genuinely new finding is still filed).

    The result is the RAW ``<code>:<path>`` (not path-normalised); callers
    normalise it against their target repository root and compare **exactly**
    — never by substring (SA-0MWLLKNJU0015592).

    Shared with ``skill/refactor/scripts/consolidate_duplicates.py`` so the
    duplicate guard and the consolidation tool parse legacy items through
    one single source and cannot drift.

    Args:
        item: A work item dict (``title`` / ``description`` keys).

    Returns:
        The raw ``<code>:<path>`` identity string, or ``None`` when the
        identity cannot be reconstructed.
    """
    if not isinstance(item, dict):
        return None
    description = str(item.get("description") or "")
    title = str(item.get("title") or "")

    # Source 1: the structured Code field; else source 2: the smell heading.
    code = ""
    code_match = _LEGACY_CODE_RE.search(description)
    if code_match:
        code = code_match.group(1).strip().strip("`")
    if not code:
        smell_match = _LEGACY_SMELL_RE.search(description)
        if smell_match:
            code = smell_match.group(1).strip()

    # Source 1: the structured File field; else source 3: the title's
    # ``in <path>`` suffix.
    path = ""
    file_match = _LEGACY_FILE_RE.search(description)
    if file_match:
        path = file_match.group(1).strip().strip("`")
    if not path:
        title_match = _LEGACY_TITLE_IN_RE.search(title)
        if title_match:
            path = title_match.group(1).strip()

    if not code or not path:
        return None
    return f"{code}:{path}"


def compute_content_fingerprint(
    smell: dict[str, Any], repo_root: str | None = None
) -> str:
    """Compute a content fingerprint for a smell's target file.

    The fingerprint is the sha256 hex digest of the target file's bytes
    followed by a ``NUL`` separator and the rule code, so it changes when the
    file content or the rule changes and stays stable otherwise
    (SA-0MWE1E4GQ004E1JG AC2, aligning with re-verification item
    SA-0MW7Z1JCE009G6J3 AC1: file hash + rule set).

    The path is **not** hashed, so the same content scanned from a worktree
    and from the main checkout yields the same fingerprint.

    Returns:
        A 64-character lowercase sha256 hex digest, or an empty string when
        the target file cannot be read (e.g. a relative path that does not
        resolve from the current directory).
    """
    raw_path = str(smell.get("file", "") or "")
    if not raw_path:
        return ""

    candidate = raw_path
    if not os.path.isabs(candidate) and repo_root:
        rooted = os.path.join(str(repo_root), candidate)
        if os.path.isfile(rooted):
            candidate = rooted

    try:
        with open(candidate, "rb") as handle:
            content = handle.read()
    except (OSError, ValueError):
        return ""

    digest = hashlib.sha256()
    digest.update(content)
    digest.update(b"\x00")
    digest.update(_finding_code(smell).encode("utf-8"))
    return digest.hexdigest()


def build_verification_command(
    smell: dict[str, Any], repo_root: str | None = None
) -> str:
    """Build the exact linter command that reproduces a finding.

    The command is the one a re-verification sweep re-runs to decide whether
    the finding still reproduces (SA-0MW7Z1JCE009G6J3 AC1). It is recorded
    verbatim on the work item so the sweep never has to guess the rule/path
    from a title.

    Only ruff diagnostics are supported: the rule code must look like a ruff
    code (``S112``/``SIM117``/``PLW1510``) and the smell must be linter-derived
    (``source == "linter"`` or an explicit ``linter`` field). Anything else
    returns an empty string so the item is reported ``unverifiable`` rather
    than closed on a command that cannot reproduce the finding.

    Args:
        smell: A smell finding dict with ``code`` and ``file`` keys.
        repo_root: Optional repository root used to normalise an absolute
            ``file`` path to a repository-relative one.

    Returns:
        A command string such as ``ruff check --isolated --select S112
        skill/x.py``, or ``""`` when no safe command can be built.
    """
    code = str(smell.get("code") or "").strip()
    if not code or not _RUFF_CODE_RE.match(code):
        return ""

    linter = str(smell.get("linter") or "").strip().lower()
    source = str(smell.get("source") or "").strip().lower()
    if not linter and source != "linter":
        return ""
    if linter and linter != "ruff":
        return ""

    path = _repo_relative_path(smell.get("file", ""), repo_root)
    if not path:
        return ""
    return f"ruff check --isolated --select {code} {path}"


def _parse_audit_fp_title(title: str) -> dict[str, str] | None:
    """Parse an audit false-positive chore title into ``{code, path}``.

    Accepts titles of the form ``<linter> <RULE> in <path>:<line> — candidate
    false positive …``. The line (when present) is stripped from the path
    because the finding identity never includes it; only the rule code and the
    repository-relative path participate in the cross-family match
    (SA-0MWE1EAR30045VHO AC1). Returns ``None`` when the title does not look
    like an audit-family item.
    """
    match = _AUDIT_FP_TITLE_RE.match(str(title or "").strip())
    if not match:
        return None
    _linter, code, path_and_line = match.groups()
    path = path_and_line
    if ":" in path:
        head, _separator, tail = path.rpartition(":")
        if tail.isdigit():
            path = head
    if not path:
        return None
    return {"code": code, "path": path}


def _affected_lines(smell: dict[str, Any]) -> list[int]:
    """Return the deduplicated, sorted affected-line list for a smell.

    ``lines`` (when present) is the full observed set; the primary ``line`` is
    always included so a caller that supplies both loses no detail. The list
    is what makes consolidation safe: grouping same-identity findings keeps
    every reported line (SA-0MWE1E4GQ004E1JG AC2/AC4).
    """
    raw_lines = smell.get("lines")
    if raw_lines is None:
        raw_lines = []
    elif isinstance(raw_lines, (int, str)):
        raw_lines = [raw_lines]

    observed: set[int] = set()
    for value in [*raw_lines, smell.get("line")]:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            observed.add(number)
    return sorted(observed)


def build_smell_title(smell: dict[str, Any], repo_root: str | None = None) -> str:
    """Build a descriptive work item title for a code smell.

    The title follows the format::

        Refactor: <Smell Type> in <file>

    The recorded file is always **repository-relative** (never an absolute
    path, never a ``.worklog/worktrees/**`` prefix) so that the same source
    file scanned from different implement worktrees yields an identical
    identity (SA-0MW7Z11PV003V7O2).

    Args:
        smell: A smell finding dict with at least ``"file"``,
               ``"smell_type"``, and ``"message"`` keys.
        repo_root: Optional repository root used to normalise an absolute
            ``file`` path. Defaults to resolving ``git rev-parse
            --show-toplevel`` from the current checkout.

    Returns:
        A title string suitable for a work item.
    """
    smell_type = smell.get("smell_type", "unknown").replace("_", " ").title()
    file_path = _repo_relative_path(smell.get("file", "unknown file"), repo_root)
    return f"{TITLE_PREFIX} {smell_type} in {file_path}"


def build_smell_description(
    smell: dict[str, Any], repo_root: str | None = None
) -> str:
    """Build a detailed work item description for a code smell.

    The description includes the file path, line number, smell type,
    severity, source, and original message in a structured markdown format.

    As with :func:`build_smell_title`, the recorded file is repository-relative
    so an ephemeral worktree path never leaks into the work item
    (SA-0MW7Z11PV003V7O2).

    Args:
        smell: A smell finding dict.
        repo_root: Optional repository root used to normalise an absolute
            ``file`` path. Defaults to resolving ``git rev-parse
            --show-toplevel`` from the current checkout.

    Returns:
        A markdown-formatted description string.
    """
    file_path = _repo_relative_path(smell.get("file", "unknown"), repo_root)
    line = smell.get("line", 0)
    severity = smell.get("severity", "medium")
    smell_type = smell.get("smell_type", "unknown")
    source = smell.get("source", "unknown")
    code = smell.get("code", "")
    message = smell.get("message", "No description provided")

    finding_key = build_finding_key(smell, repo_root)
    fingerprint = compute_content_fingerprint(smell, repo_root)
    verification_command = build_verification_command(smell, repo_root)
    affected_lines = _affected_lines(smell)

    # Identity markers sit immediately below the heading so that title
    # truncation cannot hide them (SA-0MWE1E4GQ004E1JG AC2).
    parts = [
        f"## Code Smell: {smell_type}",
        "",
        f"{FINDING_KEY_MARKER} {finding_key}",
    ]
    if fingerprint:
        parts.append(f"{FINGERPRINT_MARKER} {fingerprint}")
    if verification_command:
        parts.append(f"{VERIFICATION_CMD_MARKER} {verification_command}")
    if affected_lines:
        rendered_lines = ", ".join(str(n) for n in affected_lines)
        parts.append(f"{AFFECTED_LINES_MARKER} {rendered_lines}")
    parts += [
        "",
        f"- **File:** `{file_path}`",
        f"- **Line:** {line}",
        f"- **Severity:** {severity}",
        f"- **Source:** {source}",
        f"- **Code:** `{code}`" if code else "",
        "",
        "### Description",
        "",
        message,
        "",
        "---",
        "",
        "This work item was automatically created by the refactor skill.",
    ]
    return "\n".join(p for p in parts if p)


def build_repeat_comment(
    smell: dict[str, Any], repo_root: str | None = None
) -> str:
    """Build the structured occurrence comment appended on a repeat finding.

    A repeat finding on an existing open identity is recorded by appending a
    comment — the item itself is never mutated, so its identity marker and
    content fingerprint stay stable for re-verification
    (SA-0MWE1EGLM002KE7Z AC2/AC3). The comment lists every newly observed
    line so consolidation loses no diagnostic detail:

        Refactor-Repeat: <code> in <path> — lines <n>, <m>

    Args:
        smell: The re-found smell finding dict.
        repo_root: Optional repository root for path normalisation.

    Returns:
        The repeat-comment text.
    """
    code = _finding_code(smell)
    path = _repo_relative_path(smell.get("file", ""), repo_root)
    lines = _affected_lines(smell)
    rendered_lines = ", ".join(str(n) for n in lines)
    if rendered_lines:
        return f"Refactor-Repeat: {code} in {path} — lines {rendered_lines}"
    return f"Refactor-Repeat: {code} in {path}"


def _non_terminal_refactor_ids() -> set[str] | None:
    """Return IDs of non-terminal items carrying a refactor identity marker.

    One batched ``wl list "Refactor-Finding-Key:" --json`` call (the same
    contract as Guard 3's ``_find_existing_worklog_item``) resolves the
    lifecycle of every REFACTOR marker referenced in a source file, avoiding
    one ``wl show`` per marker (SA-0MXCBATQ60052WAA AC3).

    Returns:
        The set of non-terminal work item IDs, or ``None`` when the lookup
        itself fails so callers can fail open (file the smell) instead of
        suppressing it.
    """
    if not shutil.which("wl"):
        return None

    try:
        result = subprocess.run(  # noqa: PLW1510
            ["wl", "list", FINDING_KEY_MARKER, "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None

    if result.returncode != 0:
        return None

    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return None

    work_items = data.get("workItems", data.get("data", []))
    if not isinstance(work_items, list):
        return None

    live_ids: set[str] = set()
    for item in work_items:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "") or "").strip().lower()
        if status in FINDING_KEY_TERMINAL_STATUSES:
            continue
        item_id = str(item.get("id", "") or "").strip()
        if item_id:
            live_ids.add(item_id)
    return live_ids


def has_existing_smell_comment(file_path: str, smell_type: str) -> bool:
    """Check for a live REFACTOR comment tracking a smell type.

    A ``REFACTOR-<id>`` marker only suppresses a new work item while the
    referenced work item is non-terminal. Markers pointing at completed,
    deleted or unknown items no longer track a live smell and return
    ``False`` so the smell is filed again (SA-0MXCBATQ60052WAA AC1/AC2).
    The lifecycle of every referenced ID is resolved with one batched
    ``wl list`` call; when that lookup fails the check fails open
    (returns ``False`` — file the smell, AC4).

    Args:
        file_path: Path to the source file to check.
        smell_type: The smell type to look for (e.g. ``"security"``).

    Returns:
        ``True`` only if a REFACTOR comment with the given smell type points
        to a non-terminal work item, ``False`` otherwise.
    """
    if not os.path.isfile(file_path):
        return False

    try:
        with open(file_path, encoding="utf-8", errors="replace") as f:
            content = f.read()
    except (OSError, UnicodeDecodeError):
        return False

    if not content.strip():
        return False

    # Collect the work item IDs of matching REFACTOR comments (group(1)).
    marker_ids = [
        match.group(1).strip()
        for match in REFACTOR_COMMENT_PATTERN.finditer(content)
        if match.group(2).strip().lower() == smell_type.lower()
    ]
    if not marker_ids:
        return False

    live_ids = _non_terminal_refactor_ids()
    if not live_ids:
        return False
    return any(marker_id in live_ids for marker_id in marker_ids)


# Prefix (relative to the repository root) denoting ephemeral implement
# worktree roots that must never become a work item's identity.
WORKTREES_PREFIX = ".worklog/worktrees"


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _normalise_path(path: str) -> str:
    """Normalise a path to POSIX separators with no leading ``./``/trailing ``/``."""
    value = str(path).strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    if value not in ("/", ""):
        value = value.rstrip("/")
    return value


def _git_toplevel() -> str | None:
    """Return the current checkout's top-level directory.

    Run from inside a git worktree this returns that worktree's root, which is
    exactly the base an absolute scan path must be made relative to. When git
    is unavailable or fails, the process working directory is used as a
    best-effort scan root (the refactor skill runs from the repository or
    worktree root), so a path is still normalised rather than left absolute.
    """
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        proc = None

    if proc is not None and proc.returncode == 0:
        root = (proc.stdout or "").strip()
        # Reject non-path output (e.g. a misconfigured/mocked command) so a
        # bogus root cannot silently produce a wrong relative path.
        if root and os.path.isabs(root):
            return root

    fallback = os.getcwd()
    return fallback if fallback and os.path.isabs(fallback) else None


def _repo_relative_path(path: str, repo_root: str | None = None) -> str:
    """Return *path* relative to the repository (or worktree) root.

    - Paths that are already relative pass through (POSIX-normalised).
    - Absolute paths are made relative to *repo_root* when supplied, else to
      ``git rev-parse --show-toplevel``; running inside an implement worktree
      that resolves to the worktree root, so
      ``.worklog/worktrees/<wt>/skill/...`` becomes ``skill/...``.
    - If the root cannot be resolved the path is returned POSIX-normalised.

    This guarantees a work item's identity is stable regardless of which
    worktree the scan ran in (SA-0MW7Z11PV003V7O2, AC1).
    """
    if not path:
        return ""

    normalised = str(path).replace("\\", "/")
    if not os.path.isabs(normalised):
        return _normalise_path(normalised)

    root = str(repo_root) if repo_root else _git_toplevel()
    if not root:
        return _normalise_path(normalised)

    try:
        relative = os.path.relpath(normalised, root)
    except (ValueError, OSError):
        return _normalise_path(normalised)
    return _normalise_path(relative)


def _is_under_worklog_worktrees(relative_path: str) -> bool:
    """Return ``True`` when *relative_path* lies under ``.worklog/worktrees``."""
    rel = _normalise_path(relative_path)
    return rel == WORKTREES_PREFIX or rel.startswith(WORKTREES_PREFIX + "/")


def _find_existing_audit_twin(
    smell: dict[str, Any], repo_root: str | None = None
) -> dict[str, Any] | None:
    """Find a live audit-created false-positive chore tracking the identity.

    Closes the cross-family blindness (parent AC2): the refactor producer must
    also see the audit ``ruff <RULE> in <path> — candidate false positive``
    family (73 open items at filing) so the two producers cannot mint blind
    twins for the same diagnostic. One ``wl list "candidate false positive"
    --json`` call returns every audit chore; each title is parsed locally and
    matched on (rule code, repository-relative path) after path
    normalisation — never a substring, never a line number
    (SA-0MWE1EAR30045VHO AC1). Only non-terminal chores count: a completed
    chore no longer tracks the finding, so a fresh filing is allowed.

    Args:
        smell: A smell finding dict.
        repo_root: Optional repository root used to normalise absolute paths.

    Returns:
        The matching audit item dict, or ``None`` when no live audit twin
        exists (including when the lookup fails — fail-open, so a transient
        ``wl`` problem never silently drops a finding).
    """
    if not shutil.which("wl"):
        return None

    target_code = _finding_code(smell)
    target_path = _repo_relative_path(smell.get("file", ""), repo_root)
    if not target_path:
        return None

    try:
        result = subprocess.run(  # noqa: PLW1510
            ["wl", "list", AUDIT_FP_TITLE_MARKER, "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None

    if result.returncode != 0:
        return None

    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return None

    work_items = data.get("workItems", data.get("data", []))
    if not isinstance(work_items, list):
        return None

    for item in work_items:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "") or "").strip().lower()
        if status in FINDING_KEY_TERMINAL_STATUSES:
            continue
        parsed = _parse_audit_fp_title(item.get("title", ""))
        if not parsed:
            continue
        normalised_path = _repo_relative_path(parsed["path"], repo_root)
        if parsed["code"] == target_code and normalised_path == target_path:
            return item

    return None


def _find_legacy_worklog_item(
    smell: dict[str, Any], repo_root: str | None = None
) -> dict[str, Any] | None:
    """Find a live marker-less legacy refactor item tracking this identity.

    A marker-only ``wl list`` query can never return a marker-less item, so
    the fallback queries the whole refactor family with one
    ``wl list --tags Refactor --json`` call (tag-gated, so an unrelated
    description mentioning a file path cannot suppress a real finding).
    Each candidate without a ``Refactor-Finding-Key:`` marker (marker-carrying
    items are always matched via their marker; the reconstruction is only a
    fallback and never overrides a parsed marker) is parsed by the shared
    :func:`parse_legacy_item_identity` and compared to the smell's identity
    **exactly** after normalisation, never by substring.
    Terminal (``completed`` / ``deleted``) items remain non-matches, and a
    candidate whose code or path cannot be reconstructed is a non-match
    (fail open — a genuinely new finding is still filed)
    (SA-0MWLLKNJU0015592).

    The lookup is best-effort: a failing or slow ``wl`` call is logged and
    returns ``None`` rather than raising, preserving the guard's fail-open
    behaviour. Legacy items are matched but never rewritten — matching is
    read-only, no markers are ever added.

    Args:
        smell: A smell finding dict.
        repo_root: Optional repository root used to normalise absolute paths.

    Returns:
        The matching legacy item dict, or ``None`` when no live legacy item
        tracks the identity (including when the lookup itself fails).
    """
    if not shutil.which("wl"):
        return None

    target_key = build_finding_key(smell, repo_root)
    if not parse_finding_key(target_key)["path"]:
        return None

    try:
        result = subprocess.run(  # noqa: PLW1510
            ["wl", "list", "--tags", REFACTOR_TAG, "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        LOG.warning("Legacy identity lookup failed; no legacy match: %s", exc)
        return None

    if result.returncode != 0:
        LOG.warning(
            "Legacy identity lookup failed (code %d); no legacy match: %s",
            result.returncode,
            result.stderr.strip(),
        )
        return None

    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        LOG.warning(
            "Legacy identity lookup returned unparseable output; "
            "no legacy match"
        )
        return None

    work_items = data.get("workItems", data.get("data", []))
    if not isinstance(work_items, list):
        return None

    for item in work_items:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "") or "").strip().lower()
        if status in FINDING_KEY_TERMINAL_STATUSES:
            continue
        haystack = f"{item.get('title', '')}\n{item.get('description', '')}"
        # A marker-carrying item is always matched via its marker (the
        # marker lookup above owns it); the legacy reconstruction never
        # overrides or contradicts a parsed marker (SA-0MWLLKNJU0015592).
        if _finding_identity.FINDING_KEY_RE.search(haystack):
            continue
        identity = parse_legacy_item_identity(item)
        if not identity:
            continue
        if _normalise_finding_key(identity, repo_root) == target_key:
            return item

    return None


def _existing_affected_lines(item: dict[str, Any]) -> set[int]:
    """Parse the ``Refactor-Affected-Lines`` marker out of an item."""
    haystack = f"{item.get('title', '')}\n{item.get('description', '')}"
    match = _AFFECTED_LINES_RE.search(haystack)
    if not match:
        return set()
    return {int(value) for value in re.findall(r"\d+", match.group(1))}


def _append_repeat_comment(existing_item: dict[str, Any], smell: dict[str, Any],
                           repo_root: str | None) -> bool:
    """Append the occurrence comment for a repeat finding, best-effort.

    The comment is appended via ``wl comment add``; a failed write is logged
    and returns ``False`` — the finding was already tracked, so a failed
    comment never blocks the scan (SA-0MWE1EGLM002KE7Z AC1).
    """
    item_id = existing_item.get("id")
    if not item_id:
        return False
    text = build_repeat_comment(smell, repo_root)
    try:
        result = subprocess.run(  # noqa: PLW1510
            [
                "wl", "comment", "add", str(item_id),
                "--comment", text,
                "--author", "refactor",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        LOG.warning(
            "Failed to append repeat comment to %s: %s", item_id, exc
        )
        return False
    if result.returncode != 0:
        LOG.warning(
            "Failed to append repeat comment to %s (code %d): %s",
            item_id, result.returncode, result.stderr.strip(),
        )
        return False
    return True


def _find_existing_worklog_item(
    smell: dict[str, Any], repo_root: str | None = None
) -> dict[str, Any] | None:
    """Find the non-terminal work item tracking this exact finding identity.

    Two lookups, in order:

    1. **Marker lookup** — the audit-side ``CFP-Chore-Key`` precedent: one
       ``wl list "Refactor-Finding-Key:" --json`` call returns every item
       carrying a refactor identity marker, each marker is parsed locally,
       and the match is an **exact** key comparison after path normalisation
       (SA-0MWE1E4GQ004E1JG AC3).
    2. **Legacy fallback** — a marker-only query can never return a
       marker-less item, so one ``wl list --tags Refactor --json`` call over
       the whole refactor family matches marker-less legacy items (e.g.
       intake-rewritten, markers gone) through their reconstructed
       ``<code>:<path>`` identity (:func:`_find_legacy_worklog_item`,
       SA-0MWLLKNJU0015592). The fallback runs only when the marker lookup
       found nothing, so a marker-carrying item is always matched via its
       marker.

    There is no substring matching anywhere in either lookup, so line
    numbers, title truncation and worktree prefixes cannot create false
    positives or false negatives.

    Args:
        smell: A smell finding dict.
        repo_root: Optional repository root used to normalise absolute paths.

    Returns:
        The matching work item dict, or ``None`` when no live item tracks the
        identity (including when the lookups themselves fail — fail-open, so
        a transient ``wl`` problem never silently drops a finding).
    """
    if not shutil.which("wl"):
        return None

    target_key = build_finding_key(smell, repo_root)
    if not parse_finding_key(target_key)["path"]:
        return None

    marked = _find_marked_worklog_item(target_key, repo_root)
    if marked is not None:
        return marked

    # Legacy fallback: marker-less items (intake-rewritten, markers gone)
    # are matched through their reconstructed identity. Best-effort and
    # read-only — a failing lookup returns None, never raises
    # (SA-0MWLLKNJU0015592).
    return _find_legacy_worklog_item(smell, repo_root)


def _find_marked_worklog_item(
    target_key: str, repo_root: str | None = None
) -> dict[str, Any] | None:
    """Find a non-terminal marker-carrying item matching *target_key* exactly.

    One ``wl list "Refactor-Finding-Key:" --json`` call; each marker is
    parsed locally and compared to *target_key* after path normalisation —
    an exact comparison, never a substring (SA-0MWE1E4GQ004E1JG AC3). Any
    failure returns ``None`` so callers fail open.

    Args:
        target_key: The already-built ``<code>:<repo-relative path>``
            identity to match.
        repo_root: Optional repository root used to normalise absolute paths.

    Returns:
        The matching work item dict, or ``None`` when no live marker-carrying
        item tracks the identity.
    """
    try:
        result = subprocess.run(  # noqa: PLW1510
            ["wl", "list", FINDING_KEY_MARKER, "--json"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None

    if result.returncode != 0:
        return None

    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return None

    work_items = data.get("workItems", data.get("data", []))
    if not isinstance(work_items, list):
        return None

    for item in work_items:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status", "") or "").strip().lower()
        if status in FINDING_KEY_TERMINAL_STATUSES:
            continue
        haystack = f"{item.get('title', '')}\n{item.get('description', '')}"
        # The shared parse path accepts the Refactor-Finding-Key marker and
        # the code-quality identity formats (title with/without a line, or
        # the structured File/Code fields) so a legacy code-quality item's
        # identity is recognised too (SA-0MX61QKFQ0063C93 AC6).
        identity = _finding_identity.extract_identity_from_text(
            haystack, repo_root
        )
        if identity and _normalise_finding_key(
            identity, repo_root
        ) == target_key:
            return item

    return None


def create_smell_work_item(
    smell: dict[str, Any], repo_root: str | None = None
) -> str | None:
    """Create a single Worklog work item for a code smell.

    Enforces the following guards before creating a work item:

    0. **Ephemeral worktree target**: If the smell's repository-relative file
       path lies under ``.worklog/worktrees/**`` the finding is skipped — such
       a worktree is ephemeral and the resulting work item would be
       unactionable (SA-0MW7Z11PV003V7O2, AC2).
    1. **File existence**: If the referenced source file does not exist on
       disk, a warning is logged and creation is skipped.\
       (AC: SA-0MQJLXMV7002X1VY)
    2. **REFACTOR comment duplicate**: If the source file already contains a
       REFACTOR comment for the same smell type, creation is skipped.
    3. **Worklog duplicate**: The worklog database is queried for existing
       items with the same (file, line, code) combination as a secondary
       safety net.

    Ownership: the target worklog store is resolved through the shared
    :func:`shared.work_item_ownership.resolve_creation_target` helper — from
    *repo_root* when supplied, else the smell file's git top-level — and
    passed as ``--worklog-dir``. An item is created in the repository whose
    code its acceptance criteria will change (``discovered-from:<origin-id>``
    marks cross-repository discovery; see ``docs/dev/work-item-ownership.md``).
    Unresolved ownership falls back safely to the current repository's store
    with a warning, never a foreign store.

    Args:
        smell: A smell finding dict.
        repo_root: Optional repository root used to normalise an absolute
            ``file`` path to a repository-relative identity and to resolve
            the owning worklog store.

    Returns:
        The work item ID if creation succeeded, or ``None`` if it was
        skipped (duplicate) or failed.
    """
    file_path = smell.get("file", "")
    smell_type = smell.get("smell_type", "unknown")
    relative_path = _repo_relative_path(file_path, repo_root) if file_path else ""

    # Guard 0: never file an item against an ephemeral implement worktree (AC2).
    if _is_under_worklog_worktrees(relative_path):
        LOG.warning(
            "Skipping work item creation for %s in %s: target lies under "
            ".worklog/worktrees and is not actionable",
            smell_type,
            relative_path,
        )
        return None

    # Guard 1: File existence check (AC1)
    if file_path and not os.path.isfile(file_path):
        LOG.warning(
            "Skipping work item creation for %s in %s: "
            "source file does not exist on disk",
            smell_type,
            file_path,
        )
        return None

    # Guard 2: Check for duplicate REFACTOR comment in source file
    if file_path and has_existing_smell_comment(file_path, smell_type):
        LOG.info(
            "Skipping creation for %s in %s: duplicate REFACTOR comment exists",
            smell_type,
            file_path,
        )
        return None

    # Guard 3: Check worklog database for the exact finding identity (AC3).
    # A repeat finding does NOT create a new item: when the re-found smell
    # observes genuinely new lines an occurrence comment is appended to the
    # existing item and its id is returned; when the line set is identical
    # the finding is a silent dedupe (None, nothing mutated)
    # (SA-0MWE1EGLM002KE7Z AC1).
    existing_item = _find_existing_worklog_item(smell, repo_root)
    if existing_item is not None:
        new_lines = set(_affected_lines(smell))
        tracked_lines = _existing_affected_lines(existing_item)
        if new_lines and not new_lines.issubset(tracked_lines):
            _append_repeat_comment(existing_item, smell, repo_root)
            return existing_item.get("id")
        LOG.info(
            "Skipping creation for %s in %s: existing worklog item %s found "
            "(identical line set)",
            smell_type,
            file_path,
            existing_item.get("id", "<unknown>"),
        )
        return None

    # Guard 3.5: cross-family twin suppression (parent AC2). An open
    # audit-created ``ruff <RULE> in <path> — candidate false positive``
    # chore already tracks this identity, so minting a refactor item would
    # create a blind twin. The audit chore carries ``needsProducerReview`` by
    # design and is never closed or mutated here — only the creation is
    # suppressed (SA-0MWE1EAR30045VHO AC1).
    audit_twin = _find_existing_audit_twin(smell, repo_root)
    if audit_twin is not None:
        LOG.info(
            "Skipping creation for %s in %s: audit-family item %s already "
            "tracks this identity",
            smell_type,
            file_path,
            audit_twin.get("id", "<unknown>"),
        )
        return None

    title = build_smell_title(smell, repo_root)
    description = build_smell_description(smell, repo_root)
    priority = severity_to_priority(smell.get("severity", "medium"))

    # Resolve the owning repository's store through the shared helper. The
    # explicit repo_root wins; otherwise the smell file's git top-level is
    # used. Unresolved ownership falls back to the current repo with a warning.
    owner = resolve_creation_target(
        repo_root=repo_root, owning_path=file_path or None
    )

    # Build the wl create command targeting the owning store.
    cmd = ["wl"]
    if owner.worklog_dir is not None:
        cmd.extend(["--worklog-dir", str(owner.worklog_dir)])
    cmd.extend([
        "create",
        "--title",
        title,
        "--description",
        description,
        "--priority",
        priority,
        "--issue-type",
        "task",
        "--tags",
        REFACTOR_TAG,
        "--json",
    ])

    try:
        result = subprocess.run(  # noqa: PLW1510
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except FileNotFoundError:
        LOG.warning("wl command not found; cannot create work item")
        return None
    except subprocess.TimeoutExpired:
        LOG.warning("wl create timed out for smell: %s", smell_type)
        return None
    except OSError as exc:
        LOG.warning("Failed to run wl create: %s", exc)
        return None

    if result.returncode != 0:
        LOG.warning(
            "wl create failed (code %d): %s", result.returncode, result.stderr
        )
        return None

    # Parse the JSON output
    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        LOG.warning("Failed to parse wl create output: %s", result.stdout)
        return None

    work_item_id = data.get("workItem", {}).get("id")
    if work_item_id:
        LOG.info("Created work item %s for %s", work_item_id, title)
        return work_item_id

    LOG.warning("wl create output missing workItem.id: %s", result.stdout)
    return None


def group_smells_by_identity(
    smells: list[dict[str, Any]],
    repo_root: str | None = None,
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Group smells by finding identity, preserving first-seen order.

    A batch run that detects the same smell twice (at two lines, or from two
    scan passes) collapses to one group. The returned pairs let callers map
    every original smell back to the one item filed for its identity
    (SA-0MWE1E4GQ004E1JG AC4).
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for smell in smells:
        key = build_finding_key(smell, repo_root)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(smell)
    return [(key, groups[key]) for key in order]


def _merge_smells(smells: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge same-identity smells into one finding with a union of lines."""
    merged = dict(smells[0])
    lines: set[int] = set()
    for smell in smells:
        lines.update(_affected_lines(smell))
    if lines:
        merged["lines"] = sorted(lines)
    return merged


def create_smell_work_items(
    smells: list[dict[str, Any]],
    repo_root: str | None = None,
) -> list[str]:
    """Batch-create Worklog work items for a list of code smells.

    Smells sharing a finding identity are grouped into a single work item
    whose affected-line list is the union of every occurrence, so a batch run
    never files the same smell twice (SA-0MWE1E4GQ004E1JG AC4). Each group is
    still checked for duplicate REFACTOR comments and an existing live item
    before creation.

    Args:
        smells: A list of smell finding dicts.
        repo_root: Optional repository root for path normalisation.

    Returns:
        A list of work item IDs that were successfully created (duplicates
        and failures are excluded), one per identity group.
    """
    results: list[str] = []
    for _key, group in group_smells_by_identity(smells, repo_root):
        work_item_id = create_smell_work_item(_merge_smells(group), repo_root)
        if work_item_id is not None:
            results.append(work_item_id)
    return results


def create_smell_work_items_mapped(
    smells: list[dict[str, Any]],
    repo_root: str | None = None,
) -> dict[str, str | None]:
    """Create one work item per identity and map each key to its item ID.

    Returns:
        ``{finding_key: work_item_id_or_None}`` for every identity group. The
        mapping lets a caller (e.g. REFACTOR comment injection) resolve every
        original smell to the single item filed for its identity.
    """
    mapping: dict[str, str | None] = {}
    for key, group in group_smells_by_identity(smells, repo_root):
        mapping[key] = create_smell_work_item(_merge_smells(group), repo_root)
    return mapping
