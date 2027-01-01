#!/usr/bin/env python3
"""Work Item Creator for code quality findings.

Creates or reuses a "Quality Improvement - Refactoring" epic and adds child
task items for each code quality finding, properly prioritised by severity.

Filing is identity-based and idempotent
(SA-0MX61QKFQ0063C93):

* a finding's identity is ``(rule, repository-relative path)`` — the line
  number is excluded from the identity and from the title;
* findings are re-validated against the current tree before filing, so a
  diagnostic that no longer reproduces is not filed;
* filing is skipped when a non-deleted item with the same identity exists in
  any status (open **or** completed), unless the scan explicitly reports a
  regression (``finding["regression"] = True`` or an identity passed in
  ``regressions``) that re-opens the identity;
* several instances of one identity in a single scan produce one item.

Newly created epics and child tasks are created at stage ``intake_complete``
so that they are ready for planning without manual intake.

Usage:
  python3 skill/code-review/scripts/create_quality_epics.py \\
      --findings '<json-array>' [--project-root <path>] [--dry-run]

Exit codes:
  0 – success
  1 – internal error or wl failure
"""  # noqa: EXE001
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

# Ensure the package is importable when run as __main__
_SCRIPT_DIR = Path(__file__).resolve().parent
_PACKAGE_ROOT = _SCRIPT_DIR.parent.parent.parent  # repo root
_SKILLS_ROOT = _SCRIPT_DIR.parents[1]  # skill/
for _path in (str(_PACKAGE_ROOT), str(_SKILLS_ROOT)):
    if _path not in sys.path:
        sys.path.append(_path)

from shared import finding_filing as _finding_filing  # noqa: E402
from shared.finding_identity import (  # noqa: E402
    FINDING_KEY_MARKER,
    build_finding_key,
    extract_finding_identity,
    normalise_finding_key,
    normalise_path,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EPIC_TITLE = "Quality Improvement - Refactoring"
SEVERITY_TO_PRIORITY: dict[str, str] = {
    "critical": "critical",
    "high": "high",
    "medium": "medium",
    "low": "low",
}

# Priority order from highest to lowest
PRIORITY_ORDER = ["critical", "high", "medium", "low"]

#: Linters that never produce findings on non-source files. A finding from
#: one of these on a file the linter cannot parse is always a false positive
#: and must never become a work item (SA-0MSTMAPL40019JX5).
_PYTHON_ONLY_LINTERS = ("ruff",)

#: Present in every code-quality item description, so one ``wl list`` call
#: finds both marker-carrying items and legacy pre-marker items.
_QUALITY_DISCOVERY_MARKER = "Discovered during automated code quality review."

#: Statuses that no longer track a finding (never suppress a fresh filing).
_TERMINAL_STATUSES = frozenset({"deleted"})

#: Statuses that no longer suppress when a regression is reported.
_COMPLETED_STATUSES = frozenset({"completed"})

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

# A runner is a callable that accepts a list of strings (command)
# and returns a CompletedProcess-like object.
Runner = Callable[[list[str]], Any]

# ---------------------------------------------------------------------------
# Default runner
# ---------------------------------------------------------------------------


def _default_runner(cmd: list[str]) -> Any:
    """Default subprocess runner."""
    try:
        return subprocess.run(  # noqa: PLW1510
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=cmd, returncode=-1,
            stdout="", stderr="Timed out",
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            args=cmd, returncode=-1,
            stdout="", stderr=f"Binary not found: {cmd[0]}",
        )


def _run_wl(runner: Runner, cmd: list[str]) -> dict[str, Any]:
    """Run a ``wl`` command and return parsed JSON."""
    proc = runner(cmd)
    if proc.returncode != 0:
        raise RuntimeError(
            f"wl command failed ({' '.join(cmd)}): {proc.stderr.strip()}"
        )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from wl: {exc}") from exc
    if isinstance(data, dict) and data.get("success") is False:
        raise RuntimeError(
            f"Worklog command failed: {data.get('error', 'unknown error')}"
        )
    return data


# ---------------------------------------------------------------------------
# Finding helpers
# ---------------------------------------------------------------------------


def _is_lintable_finding(finding: dict[str, Any]) -> bool:
    """True unless a Python-only linter reported a non-Python file.

    Defence in depth: the audit's linter runner already filters non-Python
    files before invoking ruff, but this guard lives at the damage boundary
    (work-item creation) so that even a stray non-Python finding — e.g. from
    a future ruff exit-code/format regression — cannot auto-create a work item
    for a file ruff could never genuinely lint.

    Findings from other linters (``eslint`` on TS/JS, ``markdownlint`` on
    Markdown, …) and findings on a Python extension (or with no file path)
    are always lintable.
    """
    linter = str(finding.get("linter") or "").strip().lower()
    if linter not in _PYTHON_ONLY_LINTERS:
        return True
    file_path = str(finding.get("file") or "")
    if not file_path:
        return True
    try:
        from code_review.scripts.linter_runner import PYTHON_SOURCE_EXTENSIONS
    except ImportError:
        # Fallback: never judged lintable, so such findings are safely
        # skipped rather than auto-created.
        return False
    return file_path.endswith(PYTHON_SOURCE_EXTENSIONS)


def _finding_title(
    finding: dict[str, Any], project_root: str | None = None
) -> str:
    """Generate a unique title for a finding work item.

    Format: ``[SEVERITY] <repo-relative path> — message (code)``. The line
    number is deliberately excluded so a line shift cannot change the title.
    """
    sev = finding.get("severity", "medium").upper()
    file_ = normalise_path(
        str(finding.get("file") or "?"), project_root
    ) or "?"
    msg = finding.get("message", "")
    code = finding.get("code", "")
    return f"[{sev}] {file_} — {msg} ({code})"


def _severity_to_priority(severity: str) -> str:
    """Map a finding severity to a work item priority."""
    return SEVERITY_TO_PRIORITY.get(severity, "medium")


def _highest_priority(findings: list[dict[str, Any]]) -> str:
    """Return the highest priority among findings.

    Priority order: critical > high > medium > low.
    Returns ``medium`` for empty findings.
    """
    if not findings:
        return "medium"
    highest_idx = len(PRIORITY_ORDER)  # sentinel: higher than any valid index
    for f in findings:
        sev = f.get("severity", "medium")
        pri = _severity_to_priority(sev)
        if pri in PRIORITY_ORDER:
            idx = PRIORITY_ORDER.index(pri)
            highest_idx = min(highest_idx, idx)
    # If no finding had a valid priority, default to medium
    if highest_idx >= len(PRIORITY_ORDER):
        return "medium"
    return PRIORITY_ORDER[highest_idx]


def _finding_lines(finding: dict[str, Any]) -> list[int]:
    """Return the observed line(s) of *finding* (never part of the identity)."""
    raw = finding.get("lines")
    if raw is None:
        raw = []
    elif isinstance(raw, (int, str)):
        raw = [raw]
    observed: set[int] = set()
    for value in [*raw, finding.get("line")]:
        try:
            number = int(value)
        except (TypeError, ValueError):
            continue
        if number > 0:
            observed.add(number)
    return sorted(observed)


def _group_findings_by_identity(
    findings: list[dict[str, Any]], project_root: str | None = None
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Group findings by ``(rule, repo-relative path)`` identity.

    Preserves first-seen order so deterministic output is stable.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for finding in findings:
        identity = build_finding_key(finding, project_root)
        if identity not in groups:
            groups[identity] = []
            order.append(identity)
        groups[identity].append(finding)
    return [(identity, groups[identity]) for identity in order]


def _merge_group(
    identity: str, group: list[dict[str, Any]]
) -> dict[str, Any]:
    """Collapse several instances of one identity into a representative."""
    # Highest severity wins so the item's priority is never understated.
    def _rank(finding: dict[str, Any]) -> int:
        pri = _severity_to_priority(finding.get("severity", "medium"))
        return PRIORITY_ORDER.index(pri) if pri in PRIORITY_ORDER else 2

    representative = dict(min(group, key=_rank))
    lines: set[int] = set()
    messages: list[str] = []
    for finding in group:
        lines.update(_finding_lines(finding))
        message = str(finding.get("message") or "").strip()
        if message and message not in messages:
            messages.append(message)
    representative["_identity"] = identity
    representative["lines"] = sorted(lines)
    if len(messages) > 1:
        representative["messages"] = messages
    return representative


def _finding_reproduces(
    finding: dict[str, Any],
    runner: Runner,
    project_root: str,
) -> bool:
    """Whether *finding* still reproduces against the tree at *project_root*.

    A missing target file is definitive: the finding no longer reproduces.
    A ruff finding is re-run with ``ruff check --isolated --select <RULE>``.
    Anything indeterminate (no code, non-ruff linter, ruff unavailable or
    unparseable output) fails **open** so a transient problem never silently
    drops a real finding.
    """
    raw_path = str(finding.get("file") or "").strip()
    if not raw_path:
        return True
    rel_path = normalise_path(raw_path, project_root)
    abs_path = rel_path if os.path.isabs(rel_path) else os.path.join(
        project_root, rel_path
    )
    if not os.path.isfile(abs_path):
        return False

    linter = str(finding.get("linter") or "").strip().lower()
    code = str(finding.get("code") or "").strip()
    if linter != "ruff" or not code:
        return True

    cmd = [
        "ruff", "check", "--isolated", "--select", code,
        "--output-format", "json", abs_path,
    ]
    try:
        proc = runner(cmd)
    except (FileNotFoundError, OSError):
        return True
    returncode = getattr(proc, "returncode", 0)
    if returncode in (127, -1):
        return True
    stdout = getattr(proc, "stdout", "") or ""
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, TypeError, ValueError):
        return True  # unparseable engine output: fail open
    if not isinstance(data, list):
        return True
    if not data:
        return False
    upper = code.upper()
    return any(
        isinstance(entry, dict)
        and str(entry.get("code") or "").upper() == upper
        for entry in data
    )


# ---------------------------------------------------------------------------
# Epic management
# ---------------------------------------------------------------------------


def _find_existing_epic(runner: Runner) -> str | None:
    """Return an existing open/in-progress epic id, or ``None`` (no create)."""
    for status_filter in ("open", "in_progress"):
        try:
            list_result = _run_wl(runner, [
                "wl", "list", EPIC_TITLE, "--status", status_filter, "--json",
            ])
        except RuntimeError as exc:
            print(
                f"Warning: wl list --status {status_filter} failed: {exc}",
                file=sys.stderr,
            )
            continue

        work_items = list_result.get("workItems", [])
        if isinstance(work_items, dict):
            work_items = [work_items]

        matching: list[dict[str, Any]] = []
        for item in work_items:
            if not isinstance(item, dict):
                continue
            title = (item.get("title") or "").strip()
            issue_type = (item.get("issueType") or "").lower()
            if title == EPIC_TITLE and issue_type == "epic":
                matching.append(item)

        if matching:
            def _created_at(item: dict[str, Any]) -> str:
                return item.get("createdAt") or ""
            matching.sort(key=_created_at)
            epic_id = matching[0].get("id", "")
            if epic_id:
                if len(matching) > 1:
                    extra_ids = [m.get("id", "?") for m in matching[1:]]
                    print(
                        f"Warning: found {len(matching)} open/in-progress epics "
                        f"with title '{EPIC_TITLE}'. Using oldest ({epic_id}). "
                        f"Duplicate IDs: {', '.join(extra_ids)}",
                        file=sys.stderr,
                    )
                return epic_id
    return None


def find_or_create_epic(
    runner: Runner,
    priority: str = "medium",
) -> tuple[str, bool]:
    """Find an existing 'Quality Improvement - Refactoring' epic or create one.

    Uses ``wl list`` (not ``wl search``) because ``wl search`` does not reliably
    find matching epics (known issue).  Queries for open/in-progress items,
    filters by exact title and issueType="epic", and picks the oldest by
    creation date if multiple are found.

    Returns:
        A tuple of (epic_id, was_created).
    """
    epic_id = _find_existing_epic(runner)
    if epic_id:
        return epic_id, False

    # Create new epic with the computed priority
    create_result = _run_wl(runner, [
        "wl", "create",
        "--title", EPIC_TITLE,
        "--description", (
            "Quality Improvement epic for tracking code quality findings "
            "discovered during automated code review. "
            "Closed when all child work items are resolved; "
            "a new epic is created if new findings arrive after closure."
        ),
        "--issue-type", "epic",
        "--priority", priority,
        "--stage", "intake_complete",
        "--json",
    ])

    work_item = create_result.get("workItem", {})
    epic_id = work_item.get("id", "")
    if not epic_id:
        raise RuntimeError("Failed to create epic: no ID returned")

    return epic_id, True


# ---------------------------------------------------------------------------
# Existing-item identity lookup
# ---------------------------------------------------------------------------


def _get_children(epic_id: str, runner: Runner) -> list[dict[str, Any]]:
    """Return the child work item dicts of *epic_id* (empty on failure)."""
    try:
        result = _run_wl(runner, [
            "wl", "show", epic_id, "--children", "--json",
        ])
    except RuntimeError:
        return []
    children = result.get("children", [])
    if isinstance(children, dict):
        children = [children]
    return [c for c in children if isinstance(c, dict)]


def get_existing_child_titles(
    epic_id: str,
    runner: Runner,
) -> set[str]:
    """Get the set of existing child task titles under *epic_id*."""
    return {
        (child.get("title") or "").strip()
        for child in _get_children(epic_id, runner)
        if (child.get("title") or "").strip()
    }


def _load_existing_identities(
    runner: Runner,
    project_root: str | None = None,
    extra_items: Iterable[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Collect existing work items that may track a finding identity.

    Two scoped ``wl list`` calls find the marker-carrying items and the
    legacy code-quality items (which carry the discovery marker but no
    ``Refactor-Finding-Key``). ``wl list`` without ``--deleted`` returns every
    non-deleted status (open, in-progress, blocked, completed), which is
    exactly what the any-status suppression rule needs. Fail-open on lookup
    failure: a transient ``wl`` problem never silently suppresses filing.
    """
    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _record(item: dict[str, Any]) -> None:
        if not isinstance(item, dict):
            return
        item_id = str(item.get("id") or "")
        if item_id and item_id in seen_ids:
            return
        identity = extract_finding_identity(item, project_root)
        if not identity:
            return
        if item_id:
            seen_ids.add(item_id)
        records.append({
            "id": item_id,
            "identity": identity,
            "status": str(item.get("status") or "").strip().lower(),
        })

    for term in (FINDING_KEY_MARKER, _QUALITY_DISCOVERY_MARKER):
        try:
            data = _run_wl(runner, ["wl", "list", term, "--json"])
        except RuntimeError:
            continue
        items = data.get("workItems", [])
        if isinstance(items, dict):
            items = [items]
        for item in items:
            _record(item)

    for item in extra_items:
        _record(item)
    return records


def _shared_identity_record(
    finding: dict[str, Any],
    identity: str,
    runner: Runner,
    project_root: str | None,
) -> dict[str, Any] | None:
    """Resolve an existing item for *identity* through the shared helper.

    Delegates identity dedupe to
    :func:`shared.finding_filing.find_existing_finding`
    (SA-0MYASQLQF008GR9L), so a keyed item whose prose marker was rewritten
    (intake rewrite) is still recognised through the ContextHub
    ``findingKey`` field. The marker-term listings in
    :func:`_load_existing_identities` remain a cheap bulk hint, not the
    authority. Fail-open: a lookup failure is warned and treated as no
    existing item, so a transient ``wl`` problem never suppresses a new
    finding.
    """
    try:
        item = _finding_filing.find_existing_finding(
            finding,
            repo_root=project_root,
            runner=runner,
            include_terminal=True,
            candidate_queries=[
                ["list", FINDING_KEY_MARKER],
                ["list", _QUALITY_DISCOVERY_MARKER],
            ],
        )
    except _finding_filing.FilingError as exc:
        print(
            f"Warning: shared identity lookup failed for {identity}: {exc}",
            file=sys.stderr,
        )
        return None
    if item is None:
        return None
    return {
        "id": str(item.get("id") or ""),
        "identity": identity,
        "status": str(item.get("status") or "").strip().lower(),
    }


def _should_skip_identity(
    records: list[dict[str, Any]],
    identity: str,
    regression: bool,
) -> bool:
    """Whether *identity* is already tracked (regression-aware).

    Any non-deleted, non-completed item suppresses filing unconditionally. A
    completed item suppresses too, unless the scan explicitly reported a
    regression for the identity.
    """
    found_completed = False
    for record in records:
        if record.get("identity") != identity:
            continue
        status = str(record.get("status") or "").strip().lower()
        if status in _TERMINAL_STATUSES:
            continue
        if status in _COMPLETED_STATUSES:
            found_completed = True
            continue
        return True
    if found_completed and not regression:
        return True
    return False


def _finding_is_regression(
    finding: dict[str, Any],
    identity: str,
    regression_keys: set[str],
) -> bool:
    """Whether a finding explicitly reports a regression of *identity*."""
    if finding.get("regression") or finding.get("is_regression"):
        return True
    return bool(regression_keys) and identity in regression_keys


# ---------------------------------------------------------------------------
# Child task creation
# ---------------------------------------------------------------------------


def _finding_description(
    finding: dict[str, Any],
    identity: str,
    project_root: str | None = None,
) -> str:
    """Build the description for a finding work item.

    The ``Refactor-Finding-Key`` marker sits immediately below the heading so
    listing/description truncation cannot hide the identity.
    """
    severity = finding.get("severity", "medium")
    rel_path = normalise_path(
        str(finding.get("file") or "?"), project_root
    ) or "?"
    lines = _finding_lines(finding)
    line_text = ", ".join(str(n) for n in lines) if lines else str(
        finding.get("line", 0)
    )
    message = finding.get("message", "")
    extra_messages = finding.get("messages") or []
    description_lines = [
        "## Code quality finding",
        "",
        f"{FINDING_KEY_MARKER} {identity}",
        "",
        f"- **Severity**: {severity}",
        f"- **File**: {rel_path}",
        f"- **Line**: {line_text}",
        f"- **Message**: {message}",
    ]
    for extra in extra_messages:
        if extra != message:
            description_lines.append(f"  - {extra}")
    description_lines.extend([
        f"- **Linter**: {finding.get('linter', '?')}",
        f"- **Code**: {finding.get('code', '')}",
    ])
    regressed_from = finding.get("_regresses")
    if regressed_from:
        description_lines.append(
            f"- **Regression of**: {', '.join(regressed_from)}"
        )
    description_lines.extend([
        "",
        _QUALITY_DISCOVERY_MARKER,
    ])
    return "\n".join(description_lines)


def create_child_tasks(
    epic_id: str,
    findings: list[dict[str, Any]],
    runner: Runner,
    existing_titles: set[str] | None = None,
    *,
    existing_identities: set[str] | None = None,
    project_root: str | None = None,
    regressions: Iterable[str] | None = None,
    regressed_from: dict[str, list[str]] | None = None,
    prechecked_identities: set[str] | None = None,
) -> int:
    """Create child work items under *epic_id*, one per distinct identity.

    Args:
        epic_id: The epic work item ID.
        findings: List of code quality finding dicts.
        runner: Subprocess runner injection.
        existing_titles: Optional set of already-existing child task titles
                         (kept for backward compatibility).
        existing_identities: Optional set of identities already tracked.
        project_root: Optional project root for repo-relative paths.
        regressions: Optional identities explicitly reported as regressions.

    Returns:
        The number of child tasks created.
    """
    if existing_titles is None:
        existing_titles = set()
    known_identities = set(existing_identities or set())
    regression_keys = {
        normalise_finding_key(key, project_root)
        for key in (regressions or ())
        if str(key or "").strip()
    }

    created = 0
    for identity, group in _group_findings_by_identity(findings, project_root):
        if identity in known_identities:
            continue
        representative = _merge_group(identity, group)
        regression = any(
            _finding_is_regression(f, identity, regression_keys)
            for f in group
        )
        if identity not in (prechecked_identities or set()):
            existing_record = _shared_identity_record(
                representative, identity, runner, project_root
            )
            if existing_record is not None and _should_skip_identity(
                [existing_record], identity, regression
            ):
                continue
        if regression:
            # Identity was re-opened by an explicit regression report; a new
            # item is filed even when a completed item covers the identity.
            representative["regression"] = True
        regressed_ids = (regressed_from or {}).get(identity)
        if regressed_ids:
            representative["_regresses"] = regressed_ids
        title = _finding_title(representative, project_root)
        severity = representative.get("severity", "medium")
        priority = _severity_to_priority(severity)
        description = _finding_description(
            representative, identity, project_root
        )
        try:
            _run_wl(runner, [
                "wl", "create",
                "--parent", epic_id,
                "--title", title,
                "--description", description,
                "--issue-type", "task",
                "--priority", priority,
                "--stage", "intake_complete",
                "--tags", "Refactor",
                "--json",
            ])
            created += 1
            known_identities.add(identity)
            existing_titles.add(title)
        except RuntimeError as exc:
            print(
                f"Warning: failed to create child task for finding '{title}': "
                f"{exc}",
                file=sys.stderr,
            )
    return created


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _update_epic_priority(
    epic_id: str,
    new_priority: str,
    runner: Runner,
) -> None:
    """Update the epic's priority if *new_priority* is higher than the current.

    Priority escalation only: the epic's priority is never reduced.
    """
    try:
        show_result = _run_wl(runner, [
            "wl", "show", epic_id, "--json",
        ])
    except RuntimeError:
        return  # If we can't read the epic, skip the update

    work_item = show_result.get("workItem", {})
    current_priority = work_item.get("priority", "medium")

    if new_priority in PRIORITY_ORDER and current_priority in PRIORITY_ORDER:
        if PRIORITY_ORDER.index(new_priority) < PRIORITY_ORDER.index(current_priority):
            try:
                _run_wl(runner, [
                    "wl", "update", epic_id,
                    "--priority", new_priority,
                    "--json",
                ])
            except RuntimeError as exc:
                print(
                    f"Warning: failed to update epic {epic_id} priority "
                    f"to {new_priority}: {exc}",
                    file=sys.stderr,
                )


def _empty_result(
    *,
    findings_skipped: int,
    findings_stale: int,
    findings_deduped: int,
    epic_id: str | None = None,
    epic_priority: str | None = None,
) -> dict[str, Any]:
    return {
        "epic_id": epic_id,
        "epic_created": False,
        "children_created": 0,
        "epic_priority": epic_priority,
        "findings_skipped": findings_skipped,
        "findings_stale": findings_stale,
        "findings_deduped": findings_deduped,
    }


def create_epics_for_findings(
    findings: list[dict[str, Any]],
    runner: Runner | None = None,
    project_root: str | os.PathLike[str] | None = None,
    regressions: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Create or reuse a Quality Improvement epic and add child tasks.

    Args:
        findings: List of finding dicts (``severity``, ``file``, ``line``,
                  ``message``, ``linter``, ``code`` keys). A finding may set
                  ``regression: True`` to re-open a completed identity.
        runner: Optional injectable subprocess runner.
        project_root: Optional project root; when supplied, findings are
                  re-validated against this tree and paths are made
                  repository-relative.
        regressions: Optional iterable of identity keys explicitly reported
                  as regressions.

    Returns:
        A dict with keys:
          - ``epic_id``: the epic work item ID (``None`` when nothing is filed)
          - ``epic_created``: bool — True if a new epic was created
          - ``children_created``: int — number of child tasks created
          - ``epic_priority``: str — the priority assigned to the epic
          - ``findings_skipped``: int — dropped (unlintable or stale) findings
          - ``findings_stale``: int — findings not reproducing on the tree
          - ``findings_deduped``: int — identities already tracked
    """
    if runner is None:
        runner = _default_runner
    root = str(project_root) if project_root is not None else None

    # 0. Drop findings a Python-only linter could not have produced
    lintable = [f for f in findings if _is_lintable_finding(f)]
    skipped = len(findings) - len(lintable)
    if skipped:
        print(
            f"Warning: skipped {skipped} finding(s) reported by a "
            "Python-only linter on non-Python files.",
            file=sys.stderr,
        )
    if not lintable:
        return _empty_result(
            findings_skipped=skipped,
            findings_stale=0,
            findings_deduped=0,
        )

    # 1. Group by (rule, repo-relative path) identity, then re-validate each
    #    identity against the current tree (only when a tree root is known —
    #    a library caller without one cannot validate and is not suppressed).
    groups = _group_findings_by_identity(lintable, root)
    validated: list[tuple[str, list[dict[str, Any]]]] = []
    stale = 0
    for identity, group in groups:
        if root is not None and not _finding_reproduces(group[0], runner, root):
            stale += 1
            continue
        validated.append((identity, group))
    if not validated:
        return _empty_result(
            findings_skipped=skipped + stale,
            findings_stale=stale,
            findings_deduped=0,
        )

    # 2. Compute highest priority from the findings that survive validation.
    survivors = [f for _identity, group in validated for f in group]
    highest_priority = _highest_priority(survivors)

    # 3. Dedupe against every non-deleted item tracking the identity.
    regression_keys = {
        normalise_finding_key(key, root)
        for key in (regressions or ())
        if str(key or "").strip()
    }

    def _regression_for(identity: str, group: list[dict[str, Any]]) -> bool:
        return any(
            _finding_is_regression(f, identity, regression_keys)
            for f in group
        )

    existing = _load_existing_identities(runner, root)
    pending: list[tuple[str, list[dict[str, Any]]]] = []
    prechecked: set[str] = set()
    deduped = 0
    for identity, group in validated:
        regression = _regression_for(identity, group)
        representative = _merge_group(identity, group)
        shared_record = _shared_identity_record(
            representative, identity, runner, root
        )
        if shared_record is not None:
            if not any(
                rec.get("id") and rec["id"] == shared_record["id"]
                for rec in existing
            ):
                existing.append(shared_record)
        prechecked.add(identity)
        if _should_skip_identity(existing, identity, regression):
            deduped += 1
            continue
        pending.append((identity, group))

    if not pending:
        return _empty_result(
            epic_id=_find_existing_epic(runner),
            findings_skipped=skipped + stale,
            findings_stale=stale,
            findings_deduped=deduped,
            epic_priority=highest_priority,
        )

    # 4. Find or create the epic.
    epic_id, was_created = find_or_create_epic(runner, priority=highest_priority)

    # 5. Also consult the epic's current children (covers runners/worklogs
    #    where the global lookup missed a child).
    children = _get_children(epic_id, runner)
    child_records: list[dict[str, Any]] = []
    for child in children:
        identity = extract_finding_identity(child, root)
        if identity:
            child_records.append({
                "id": str(child.get("id") or ""),
                "identity": identity,
                "status": str(child.get("status") or "open").strip().lower(),
            })
    final_pending: list[tuple[str, list[dict[str, Any]]]] = []
    for identity, group in pending:
        if _should_skip_identity(
            child_records, identity, _regression_for(identity, group)
        ):
            deduped += 1
            continue
        final_pending.append((identity, group))

    if not final_pending:
        return _empty_result(
            epic_id=epic_id,
            findings_skipped=skipped + stale,
            findings_stale=stale,
            findings_deduped=deduped,
            epic_priority=highest_priority,
        )

    # 6. Create one child per distinct identity. A regression's new item records
    #    which completed item(s) it re-opens (traceability).
    regressed_from: dict[str, list[str]] = {}
    for identity, group in final_pending:
        if not _regression_for(identity, group):
            continue
        completed_ids = [
            rec["id"]
            for rec in existing
            if rec["identity"] == identity
            and str(rec.get("status") or "").lower() in _COMPLETED_STATUSES
            and rec.get("id")
        ]
        if completed_ids:
            regressed_from[identity] = completed_ids

    children_created = create_child_tasks(
        epic_id,
        [f for _identity, group in final_pending for f in group],
        runner,
        project_root=root,
        regressions=regression_keys,
        regressed_from=regressed_from,
        prechecked_identities=prechecked,
    )

    # 7. Escalate the reused epic's priority when new children were created.
    if not was_created and children_created > 0:
        _update_epic_priority(epic_id, highest_priority, runner)

    return {
        "epic_id": epic_id,
        "epic_created": was_created,
        "children_created": children_created,
        "epic_priority": highest_priority,
        "findings_skipped": skipped + stale,
        "findings_stale": stale,
        "findings_deduped": deduped,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Create or reuse a Quality Improvement epic for findings.",
    )
    p.add_argument(
        "--findings",
        required=True,
        help="JSON string of findings array",
    )
    p.add_argument(
        "--project-root",
        default=None,
        help="Project root directory (default: cwd, used for validation)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be done without making changes",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Parse findings JSON
    try:
        findings = json.loads(args.findings)
    except json.JSONDecodeError as exc:
        print(f"Error: invalid --findings JSON: {exc}", file=sys.stderr)
        return 1

    if not isinstance(findings, list):
        print("Error: --findings must be a JSON array", file=sys.stderr)
        return 1

    project_root = args.project_root or os.getcwd()

    if args.dry_run:
        computed_priority = _highest_priority(findings)
        print(f"Dry run: would process {len(findings)} findings (stage: intake_complete)")
        print(f"Computed epic priority: {computed_priority}")
        for f in findings:
            print(f"  - {_finding_title(f, project_root)}")
        print(json.dumps({
            "epic_id": "(dry-run)",
            "children_created": len(findings),
            "epic_priority": computed_priority,
            "stage": "intake_complete",
        }, indent=2))
        return 0

    try:
        result = create_epics_for_findings(
            findings, project_root=args.project_root or None,
        )
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"Unexpected error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    raise SystemExit(main())
