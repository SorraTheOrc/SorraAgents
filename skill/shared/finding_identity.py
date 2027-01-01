"""Shared finding-identity helpers for the code-quality and refactor producers.

A finding's identity is ``(rule, repository-relative path)``. The line number
is deliberately excluded, so a moved line, a different worktree root or a
truncated title cannot produce a fresh identity. The identity is serialised as
``<rule>:<repo-relative-path>`` in a ``Refactor-Finding-Key:`` marker — the
same shape both producers emit, so one parse path serves both families.

Legacy code-quality items (filed before the marker existed) carry the identity
only in their title (``[SEVERITY] <path>[:<line>] — <message> (<RULE>)``) or
in their structured description fields (``**File**`` / ``**Code**``). The
extractors here recognise those formats too, which is what lets
``consolidate_duplicates.py`` collapse a legacy code-quality backlog against
marker-carrying items.
"""
from __future__ import annotations

import os
import re
from typing import Any

FINDING_KEY_MARKER = "Refactor-Finding-Key:"

#: Local parser for the identity marker (one ``wl list`` call, then a regex).
FINDING_KEY_RE = re.compile(
    r"Refactor-Finding-Key:[ \t]*(\S+)", re.IGNORECASE
)

#: Dedup marker carried by audit candidate-false-positive (CFP) tracking chores.
CFP_CHORE_KEY_MARKER = "CFP-Chore-Key:"

#: Extracts the CFP chore key that follows the marker in title/description.
CFP_CHORE_KEY_RE = re.compile(
    r"CFP-Chore-Key:[ \t]*(\S+)", re.IGNORECASE
)

#: A code-quality finding title. The line suffix is optional because new
#: titles drop it (the line is not part of the identity) while legacy titles
#: still carry ``:<line>``.
QUALITY_TITLE_RE = re.compile(
    r"^\[[^\]]+\]\s+(?P<path>.+?)(?::(?P<line>\d+))?\s+—\s+.*"
    r"\((?P<code>[A-Za-z0-9_-]+)\)\s*$"
)

#: Structured fields carried by code-quality descriptions (legacy and new).
_STRUCTURED_CODE_RE = re.compile(
    r"\*\*Code\*\*\s*[:\s]+`?([^`\n]+)`?", re.IGNORECASE
)
_STRUCTURED_FILE_RE = re.compile(
    r"\*\*File\*\*\s*[:\s]+`?([^`\n]+)`?", re.IGNORECASE
)

_WORKTREE_SEGMENT = "/.worklog/worktrees/"


def strip_worktree_prefix(path: str) -> str:
    """Drop a ``.worklog/worktrees/<worktree>/`` prefix from *path*.

    Both the absolute form (``/…/.worklog/worktrees/<worktree>/…``) and the
    repository-root-relative form (``.worklog/worktrees/<worktree>/…``) are
    stripped, because a marker or structured field may record either.

    Pure string handling, so a worktree-recorded absolute path and a
    main-checkout path for the same file become comparable before any
    repository-root relabelling.
    """
    text = str(path or "").replace("\\", "/")
    idx = text.find(_WORKTREE_SEGMENT)
    if idx < 0 and text.startswith(".worklog/worktrees/"):
        # A path recorded relative to the repository root carries the
        # worktree segment without the leading slash.
        idx = -1
        rest = text[len(".worklog/worktrees/"):]
        slash = rest.find("/")
        if slash >= 0:
            return rest[slash + 1:]
        return text
    if idx >= 0:
        rest = text[idx + len(_WORKTREE_SEGMENT):]
        slash = rest.find("/")
        if slash >= 0:
            return rest[slash + 1:]
    return text


def normalise_path(path: str, repo_root: str | None = None) -> str:
    """Normalise *path* to a repository-relative POSIX path.

    - ``.worklog/worktrees/<wt>/`` prefixes are stripped first.
    - Absolute paths are made relative to *repo_root* when supplied; when no
      root is known an absolute path is returned POSIX-normalised.
    - A relative path keeps its shape (minus leading ``./`` and trailing ``/``).
    """
    text = strip_worktree_prefix(str(path or "").strip())
    if not text:
        return ""
    if os.path.isabs(text) and repo_root:
        try:
            text = os.path.relpath(text, str(repo_root)).replace("\\", "/")
        except (ValueError, OSError):
            pass
    while text.startswith("./"):
        text = text[2:]
    if text not in ("/", ""):
        text = text.rstrip("/")
    return text


def parse_finding_key(key: str) -> dict[str, str]:
    """Parse a ``<rule>:<repository-relative path>`` finding key.

    The key is split on the **first** colon only. File paths containing a
    colon are out of scope (matching the audit-side ``CFP-Chore-Key``
    precedent). Both the refactor and code-quality producers serialise their
    identity in this shape.
    """
    text = str(key or "").strip()
    if ":" in text:
        code, path = text.split(":", 1)
    else:
        code, path = text, ""
    return {"code": code.strip(), "path": path.strip()}


def normalise_finding_key(key: str, repo_root: str | None = None) -> str:
    """Normalise a finding key so equivalent identities compare equal."""
    parsed = parse_finding_key(key)
    code = parsed["code"]
    path = parsed["path"]
    normalised_path = normalise_path(path, repo_root) if path else ""
    return f"{code}:{normalised_path}"


def build_finding_key(
    finding: dict[str, Any], repo_root: str | None = None
) -> str:
    """Build the ``<rule>:<repo-relative path>`` identity for a finding.

    The rule is ``code`` (a linter rule such as ``ISC004``) or, for an
    LLM-derived smell with no code, its ``smell_type``. The line is never part
    of the identity.
    """
    code = str(
        finding.get("code")
        or finding.get("rule")
        or finding.get("smell_type")
        or "unknown"
    ).strip()
    raw_path = finding.get("file") or finding.get("path") or ""
    path = normalise_path(str(raw_path), repo_root)
    return f"{code}:{path}"


def build_cfp_chore_key(
    linter: str,
    rule: str,
    path: str,
    repo_root: str | None = None,
) -> str:
    """Build the line-free CFP chore identity ``<linter>:<rule>:<path>``.

    The line number is deliberately excluded, so a moved line cannot mint a
    fresh chore identity; the path is repository-relative so worktree drift
    cannot either.
    """
    normalised_path = normalise_path(str(path or ""), repo_root) or "?"
    return (
        f"{str(linter or 'ruff').strip().lower()}:"
        f"{str(rule or '?').strip()}:{normalised_path}"
    )


def parse_cfp_chore_key(
    key: str, repo_root: str | None = None
) -> dict[str, Any] | None:
    """Parse a CFP chore key — legacy line-bearing or new line-free.

    Legacy chores carry ``<linter>:<rule>:<file>:<line>``; new chores carry
    the line-free ``<linter>:<rule>:<repo-relative-path>``. A trailing
    ``:<digits>`` segment is read as the legacy evidence-only line and is
    never part of the identity. Returns ``{linter, rule, path, line}`` or
    ``None`` when the key has fewer than three segments.
    """
    text = str(key or "").strip()
    linter, sep, rest = text.partition(":")
    if not sep:
        return None
    rule, sep_rule, path_line = rest.partition(":")
    if not sep_rule:
        return None
    line = 0
    head, sep_line, tail = path_line.rpartition(":")
    if sep_line and tail.strip().isdigit():
        path_line = head
        line = int(tail.strip())
    return {
        "linter": linter.strip().lower(),
        "rule": rule.strip(),
        "path": normalise_path(path_line, repo_root),
        "line": line,
    }


def parse_quality_title(title: str) -> dict[str, Any] | None:
    """Parse a code-quality title into ``{code, path, line}`` or ``None``.

    Accepts both the legacy ``[SEV] <path>:<line> — <msg> (<CODE>)`` title and
    the line-free ``[SEV] <path> — <msg> (<CODE>)`` title.
    """
    match = QUALITY_TITLE_RE.match(str(title or "").strip())
    if not match:
        return None
    raw_line = match.group("line")
    return {
        "code": match.group("code").strip(),
        "path": match.group("path").strip(),
        "line": int(raw_line) if raw_line else 0,
    }


def parse_structured_fields(text: str) -> dict[str, str] | None:
    """Recover ``{code, path}`` from ``**File**`` / ``**Code**`` fields."""
    body = str(text or "")
    code_match = _STRUCTURED_CODE_RE.search(body)
    file_match = _STRUCTURED_FILE_RE.search(body)
    if not code_match or not file_match:
        return None
    code = code_match.group(1).strip().strip("`")
    path = file_match.group(1).strip().strip("`")
    if not code or not path:
        return None
    return {"code": code, "path": path}


def extract_identity_from_text(
    text: str, repo_root: str | None = None
) -> str | None:
    """Extract a normalised finding identity from *text* (title/description).

    Precedence:

    1. a ``Refactor-Finding-Key:`` marker (the exact identity);
    2. a code-quality title (with or without a line suffix);
    3. the structured ``**File**`` / ``**Code**`` description fields.
    """
    body = str(text or "")
    marker = FINDING_KEY_RE.search(body)
    if marker:
        return normalise_finding_key(marker.group(1), repo_root)

    first_line = body.splitlines()[0] if body else ""
    parsed_title = parse_quality_title(first_line)
    if parsed_title:
        path = normalise_path(parsed_title["path"], repo_root)
        return f"{parsed_title['code']}:{path}"

    fields = parse_structured_fields(body)
    if fields:
        path = normalise_path(fields["path"], repo_root)
        return f"{fields['code']}:{path}"
    return None


def extract_finding_identity(
    item: dict[str, Any], repo_root: str | None = None
) -> str | None:
    """Extract the normalised identity from a work item dict, if present."""
    if not isinstance(item, dict):
        return None
    haystack = f"{item.get('title', '')}\n{item.get('description', '')}"
    return extract_identity_from_text(haystack, repo_root)
