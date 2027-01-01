"""Shared identity-aware filing entry point for structured findings.

A finding's identity is the content-based ``<code>:<repo-relative path>``
key built by :mod:`shared.finding_identity` — never a line number, an
absolute path or a worktree prefix — so a moved line, a different worktree
root or a truncated title cannot produce a fresh identity.

``file_finding`` is the single filing entry point shared by the code-quality
and refactor producers (and, through the CLI, the JavaScript release gate
``doc-gate.js``):

- a **new identity** creates exactly one work item carrying the durable
  identity in the ContextHub ``findingKey`` field **and** a
  ``Refactor-Finding-Key: <identity>`` marker in its description (the
  fallback lookup key for older stores);
- a **repeat filing** of an identity that already exists (in any status)
  resolves the existing item, appends an occurrence/evidence comment (file,
  line, run metadata) and creates zero new items;
- a **deleted** match is suppressed (``outcome="duplicate-suppressed"``)
  and never twinned;
- when the helper cannot safely establish whether the identity already
  exists (lookup failure) it raises :class:`FilingError` and creates
  nothing — it never creates a twin.

Filing runs against the ContextHub structured-identity primitives
(``wl create --finding-key`` identity dedupe and ``--occurrence-comment``,
WL-0MY632TU8006N7W7 / WL-0MY632V5D0062V8D) when the ``wl`` on PATH
supports them. Support is probed with one read-only
``wl list --finding-key ""`` call — which doubles as the legacy unkeyed
backlog scan. Against a pre-ContextHub ``wl`` (which rejects that option)
it fails safe to the existing marker lookup without issuing any create:
a text search narrowed by the finding code, with candidates filtered
through ``finding_identity.extract_finding_identity`` (marker,
code-quality title or structured description fields).

CLI
---

``python3 skill/shared/finding_filing.py --code C --file F [--line N]
[--message M] [--run-id R] [--severity S] [--source S] [--title T]
[--issue-type TYPE] [--repo-root DIR] [--worklog-dir DIR] [--json]``

Exits 0 after filing and prints the resolved work item id alone on stdout
(or the JSON result dict with ``--json``); exits non-zero without creating
anything when filing fails.

Related work items:
- SA-0MYASQLQF008GR9L (this helper)
- SA-0MYASQJ290069ELK (test-first child)
- SA-0MY633W30004C6LS (parent)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any, Callable

try:  # imported as ``shared.finding_filing`` (package context)
    from .finding_identity import (
        FINDING_KEY_MARKER,
        FINDING_KEY_RE,
        build_finding_key,
        extract_finding_identity,
        normalise_finding_key,
    )
except ImportError:  # executed directly as a script
    from finding_identity import (
        FINDING_KEY_MARKER,
        FINDING_KEY_RE,
        build_finding_key,
        extract_finding_identity,
        normalise_finding_key,
    )

__all__ = [
    "FilingError",
    "file_finding",
    "find_existing_finding",
    "live_marker_item_ids",
]

#: Injected command runner seam — same shape as ``shared.status_lifecycle.run_wl``:
#: a callable taking a command list and returning an object with
#: ``returncode``, ``stdout`` and ``stderr``.
Runner = Callable[[list[str]], Any]

_WL_TIMEOUT_SECONDS = 120

#: Detection metadata author recorded on occurrence comments.
_FILING_AUTHOR = "finding-filing"

#: Identity markers the ContextHub ``wl`` rejects outright.
_WORKTREE_SEGMENT = "/.worklog/worktrees/"

#: Statuses that no longer track a finding.
_TERMINAL_STATUSES = frozenset({"completed", "deleted"})


class FilingError(RuntimeError):
    """Raised when a finding cannot be filed safely (fail-closed).

    The helper raises this instead of creating a possible twin: every
    ``wl`` lookup failure, an unusable finding shape or a rejected
    identity aborts the filing with nothing created.
    """


# ---------------------------------------------------------------------------
# wl plumbing
# ---------------------------------------------------------------------------


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess:
    """Default runner: ``subprocess.run`` with captured text output."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=_WL_TIMEOUT_SECONDS,
    )


def _wl_command(
    args: list[str], *, worklog_dir: str | None, with_json: bool = True
) -> list[str]:
    """Build a ``wl`` argv with the global ``--worklog-dir`` injected."""
    cmd = ["wl"]
    if worklog_dir:
        cmd += ["--worklog-dir", str(worklog_dir)]
    cmd += list(args)
    if with_json:
        cmd.append("--json")
    return cmd


def _error_detail(proc: Any) -> str:
    """Best-effort human detail from a failed ``wl`` process."""
    for stream in (getattr(proc, "stderr", ""), getattr(proc, "stdout", "")):
        text = str(stream or "").strip()
        if text:
            return text.splitlines()[0][:300]
    return "no output"


def _run_wl(
    args: list[str],
    *,
    runner: Runner,
    worklog_dir: str | None,
    with_json: bool = True,
) -> Any:
    """Run one ``wl`` command, raising :class:`FilingError` on any failure."""
    cmd = _wl_command(args, worklog_dir=worklog_dir, with_json=with_json)
    try:
        proc = runner(cmd)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FilingError(f"wl command could not run ({cmd[1]}): {exc}") from exc
    if proc.returncode != 0:
        raise FilingError(
            f"wl {' '.join(args[:2])} failed: {_error_detail(proc)}"
        )
    if not with_json:
        return proc
    try:
        data = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError) as exc:
        raise FilingError(
            f"wl {args[0]} returned unparseable output: {str(proc.stdout)[:200]!r}"
        ) from exc
    if isinstance(data, dict) and data.get("success") is False:
        raise FilingError(
            f"wl {args[0]} failed: {data.get('error', 'unknown error')}"
        )
    return data


# ---------------------------------------------------------------------------
# Finding shape and identity
# ---------------------------------------------------------------------------


def _resolve_identity(finding: dict[str, Any], repo_root: str | None) -> str:
    """Normalise *finding* to ``<code>:<repo-relative path>`` or raise.

    Rejects the shapes the identity must never carry: a missing code or
    path, an absolute path that cannot be relativised, and a surviving
    worktree prefix.
    """
    code = str(
        finding.get("code")
        or finding.get("rule")
        or finding.get("smell_type")
        or ""
    ).strip()
    if not code:
        raise FilingError(
            "finding requires a code (or rule/smell_type) to build an identity"
        )
    raw_path = finding.get("file") or finding.get("path") or ""
    if not str(raw_path).strip():
        raise FilingError("finding requires a file (or path) to build an identity")
    identity = build_finding_key(finding, repo_root)
    normalised_code, _, normalised_path = identity.partition(":")
    if not normalised_path:
        raise FilingError(f"finding identity has an empty path: {identity!r}")
    if os.path.isabs(normalised_path):
        raise FilingError(
            "finding identity must be repository-relative; pass repo_root "
            f"to relativise {normalised_path!r}"
        )
    if _WORKTREE_SEGMENT in f"/{normalised_path}":
        raise FilingError(
            f"finding identity still carries a worktree prefix: {identity!r}"
        )
    return identity


def _occurrence_text(finding: dict[str, Any], identity: str) -> str:
    """Render the occurrence/evidence comment for a filing.

    Records the file, the line (when known) and the run/detection
    metadata; the UTC timestamp makes every occurrence distinct so the
    ContextHub idempotent-comment guard cannot swallow a genuine repeat.
    """
    _, _, path = identity.partition(":")
    parts = [f"Finding occurrence: {identity}", f"file: {path}"]
    line = finding.get("line")
    if line not in (None, ""):
        parts.append(f"line: {line}")
    run_id = str(finding.get("run_id") or "").strip()
    if run_id:
        parts.append(f"run: {run_id}")
    severity = str(finding.get("severity") or "").strip()
    if severity:
        parts.append(f"severity: {severity}")
    source = str(finding.get("source") or "").strip()
    if source:
        parts.append(f"source: {source}")
    detected = datetime.now(timezone.utc).isoformat(timespec="seconds")
    parts.append(f"detected: {detected}")
    return " — ".join(parts)


def _create_title(finding: dict[str, Any], identity: str) -> str:
    """Render the title: an explicit ``title`` wins, else the convention
    ``[SEV] <path> — <msg> (<CODE>)``."""
    override = str(finding.get("title") or "").strip()
    if override:
        return override
    code, _, path = identity.partition(":")
    severity = str(finding.get("severity") or "medium").strip().upper() or "MEDIUM"
    message = str(finding.get("message") or "").strip()
    if message:
        return f"[{severity}] {path} — {message} ({code})"
    return f"[{severity}] {path} ({code})"


def _issue_type_flags(finding: dict[str, Any]) -> list[str]:
    """Return the ``--issue-type`` argv pair when the finding sets one."""
    issue_type = str(
        finding.get("issue_type") or finding.get("issueType") or ""
    ).strip()
    return ["--issue-type", issue_type] if issue_type else []


def _create_description(finding: dict[str, Any], identity: str) -> str:
    """Render the description carrying the durable marker and evidence fields."""
    code, _, path = identity.partition(":")
    lines = [f"Refactor-Finding-Key: {identity}", ""]
    message = str(finding.get("message") or "").strip()
    if message:
        lines += [message, ""]
    lines.append(f"**Code**: {code}")
    lines.append(f"**File**: {path}")
    line = finding.get("line")
    if line not in (None, ""):
        lines.append(f"**Line**: {line}")
    run_id = str(finding.get("run_id") or "").strip()
    if run_id:
        lines.append(f"**Run**: {run_id}")
    severity = str(finding.get("severity") or "").strip()
    if severity:
        lines.append(f"**Severity**: {severity}")
    source = str(finding.get("source") or "").strip()
    if source:
        lines.append(f"**Source**: {source}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Capability probe
# ---------------------------------------------------------------------------


def _probe_context_hub_listing(
    *, runner: Runner, worklog_dir: str | None
) -> dict[str, Any] | None:
    """Probe the ContextHub identity primitives, returning the unkeyed scan.

    The probe *is* the legacy scan: a single ``wl list --finding-key ""``
    call both asks whether the ``wl`` on PATH understands the structured
    identity filter (``--finding-key``, shipped with the ContextHub
    identity primitives WL-0MY632TU8006N7W7 / WL-0MY632V5D0062V8D) and
    collects the unkeyed backlog the native path needs to recognise items
    filed before the ``findingKey`` field existed. A pre-ContextHub CLI
    rejects the option, so the probe returns ``None`` and the caller takes
    the marker-lookup fallback — the fail-safe path, which works on both
    generations of the tool.

    Probing through a read-only ``list`` (rather than ``create --help``)
    also keeps the fallback free of any ``create`` invocation, so a filing
    that cannot establish identity support provably issues no create.
    """
    try:
        listing = _run_wl(
            ["list", "--finding-key", "", "--deleted"],
            runner=runner,
            worklog_dir=worklog_dir,
        )
    except FilingError:
        return None
    return listing if isinstance(listing, dict) else None


# ---------------------------------------------------------------------------
# Identity lookup (dedupe)
# ---------------------------------------------------------------------------


def _find_in_items(
    items: Any,
    identity: str,
    repo_root: str | None,
    *,
    include_terminal: bool,
    legacy_parser: Callable[[dict[str, Any]], str | None] | None = None,
) -> dict[str, Any] | None:
    """Return the first item in *items* whose identity matches *identity*.

    The ContextHub structured ``findingKey`` field (when present) is the
    authoritative identity; otherwise the shared text extractor recovers it
    (marker, code-quality title or structured fields). With a *legacy_parser*
    supplied, marker-carrying items are skipped in that phase — they belong
    to the marker lookup, which always runs first — and the parser
    reconstructs legacy (marker-less) identities instead.
    """
    for item in items or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").strip().lower()
        if not include_terminal and status in _TERMINAL_STATUSES:
            continue
        finding_key = str(item.get("findingKey") or "").strip()
        if finding_key:
            candidate = normalise_finding_key(finding_key, repo_root)
        elif legacy_parser is not None:
            haystack = f"{item.get('title', '')}\n{item.get('description', '')}"
            if FINDING_KEY_RE.search(haystack):
                continue
            parsed = legacy_parser(item)
            if not parsed:
                continue
            candidate = normalise_finding_key(parsed, repo_root)
        else:
            candidate = extract_finding_identity(item, repo_root)
        if candidate == identity:
            return item
    return None


def find_existing_finding(
    finding: dict[str, Any],
    *,
    repo_root: str | None = None,
    worklog_dir: str | None = None,
    runner: Runner | None = None,
    include_terminal: bool = False,
    candidate_queries: list[list[str]] | None = None,
    legacy_queries: list[list[str]] | None = None,
    legacy_identity_parser: Callable[[dict[str, Any]], str | None] | None = None,
) -> dict[str, Any] | None:
    """Resolve the existing work item tracking *finding*'s identity.

    The single identity-aware lookup shared by every generated-finding
    producer: the identity is the content-based
    ``<code>:<repo-relative path>`` key from :mod:`shared.finding_identity`
    (never a line number, absolute path or worktree prefix), and candidates
    are matched on that exact identity — through the ContextHub structured
    ``findingKey`` field when the ``wl`` on PATH supports it and through the
    shared marker/title/structured-field extractor otherwise.

    Args:
        finding: Finding dict (``code``/``rule``/``smell_type`` and
            ``file``/``path``).
        repo_root: Repository root used to relativise absolute paths.
        worklog_dir: Explicit ``.worklog`` directory to query.
        runner: Injectable ``wl`` command runner.
        include_terminal: When ``False`` (default) completed/deleted items
            are non-matches — a terminal item no longer tracks a finding.
        candidate_queries: Explicit primary ``wl`` argument lists (without
            ``wl`` and ``--json``) to search before any fallback.
        legacy_queries: Explicit fallback queries used only when the primary
            queries resolve no match.
        legacy_identity_parser: Parser reconstructing an identity from a
            marker-less legacy item (e.g. the refactor legacy layout).

    Returns:
        The matching work item dict, or ``None`` when no live item tracks
        the identity.

    Raises:
        FilingError: When the finding shape cannot yield a valid identity or
            a lookup command fails — callers preferring fail-open catch it.
    """
    finding = dict(finding or {})
    active_runner: Runner = runner or _default_runner
    identity = _resolve_identity(finding, repo_root)

    if candidate_queries is not None or legacy_queries is not None:
        # On a ContextHub-capable ``wl`` consult the durable structured
        # ``findingKey`` field first so a keyed item resolves without any
        # description-prose search; pre-ContextHub CLIs reject the flag and
        # fall straight through to the explicit queries below.
        unkeyed_listing = _probe_context_hub_listing(
            runner=active_runner, worklog_dir=worklog_dir
        )
        if unkeyed_listing is not None:
            keyed = _run_wl(
                ["list", "--finding-key", identity, "--deleted"],
                runner=active_runner,
                worklog_dir=worklog_dir,
            )
            match = _find_in_items(
                keyed.get("workItems") or [],
                identity,
                repo_root,
                include_terminal=include_terminal,
            )
            if match is not None:
                return match
        for args in candidate_queries or []:
            listing = _run_wl(
                list(args), runner=active_runner, worklog_dir=worklog_dir
            )
            match = _find_in_items(
                listing.get("workItems") or [],
                identity,
                repo_root,
                include_terminal=include_terminal,
            )
            if match is not None:
                return match
        for args in legacy_queries or []:
            listing = _run_wl(
                list(args), runner=active_runner, worklog_dir=worklog_dir
            )
            match = _find_in_items(
                listing.get("workItems") or [],
                identity,
                repo_root,
                include_terminal=include_terminal,
                legacy_parser=legacy_identity_parser,
            )
            if match is not None:
                return match
        return None

    unkeyed_listing = _probe_context_hub_listing(
        runner=active_runner, worklog_dir=worklog_dir
    )
    if unkeyed_listing is not None:
        keyed = _run_wl(
            ["list", "--finding-key", identity, "--deleted"],
            runner=active_runner,
            worklog_dir=worklog_dir,
        )
        match = _find_in_items(
            keyed.get("workItems") or [],
            identity,
            repo_root,
            include_terminal=include_terminal,
        )
        if match is not None:
            return match
        return _find_in_items(
            unkeyed_listing.get("workItems") or [],
            identity,
            repo_root,
            include_terminal=include_terminal,
            legacy_parser=legacy_identity_parser,
        )

    # Pre-ContextHub fallback: text search narrowed by the finding code.
    code = identity.partition(":")[0]
    listing = _run_wl(
        ["list", code], runner=active_runner, worklog_dir=worklog_dir
    )
    return _find_in_items(
        listing.get("workItems") or [],
        identity,
        repo_root,
        include_terminal=include_terminal,
        legacy_parser=legacy_identity_parser,
    )


def live_marker_item_ids(
    *, worklog_dir: str | None = None, runner: Runner | None = None
) -> set[str] | None:
    """Return IDs of non-terminal items carrying a finding-identity marker.

    One ``wl list "Refactor-Finding-Key:"`` call resolves the lifecycle of
    every marker-carrying item, so a caller checking REFACTOR comment markers
    never issues one ``wl show`` per marker.

    Returns:
        The live work item IDs, or ``None`` when the lookup fails so callers
        can fail open.
    """
    active_runner: Runner = runner or _default_runner
    try:
        listing = _run_wl(
            ["list", FINDING_KEY_MARKER],
            runner=active_runner,
            worklog_dir=worklog_dir,
        )
    except FilingError:
        return None
    items = listing.get("workItems", listing.get("data", []))
    if not isinstance(items, list):
        return None
    live_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").strip().lower()
        if status in _TERMINAL_STATUSES:
            continue
        item_id = str(item.get("id") or "").strip()
        if item_id:
            live_ids.add(item_id)
    return live_ids


# ---------------------------------------------------------------------------
# Result assembly
# ---------------------------------------------------------------------------


def _result(
    identity: str, item: dict[str, Any], outcome: str, *, created: bool
) -> dict[str, Any]:
    item_id = str((item or {}).get("id") or "")
    if not item_id:
        raise FilingError(f"filing resolved no work item id (outcome {outcome!r})")
    return {
        "identity": identity,
        "item_id": item_id,
        "created": created,
        "outcome": outcome,
        "item": item,
    }


def _append_occurrence_comment(
    item_id: str,
    text: str,
    *,
    runner: Runner,
    worklog_dir: str | None,
) -> None:
    """Append an occurrence/evidence comment to an existing item."""
    _run_wl(
        ["comment", "add", item_id, "--comment", text, "--author", _FILING_AUTHOR],
        runner=runner,
        worklog_dir=worklog_dir,
    )


# ---------------------------------------------------------------------------
# ContextHub-native filing
# ---------------------------------------------------------------------------


def _file_native(
    finding: dict[str, Any],
    identity: str,
    *,
    repo_root: str | None,
    worklog_dir: str | None,
    runner: Runner,
    unkeyed_listing: dict[str, Any],
) -> dict[str, Any]:
    """File via the ContextHub identity primitives.

    Legacy items filed before the ``findingKey`` field existed are found
    by scanning the unkeyed backlog and matching the marker/title/
    structured-field identity; a match is promoted to the durable field
    (a detection-metadata update) so future filings dedupe natively.
    Everything else goes through the single identity-aware ``wl create``
    call, whose dedupe reports ``created`` / ``reused`` /
    ``duplicate-suppressed`` and appends the occurrence comment
    atomically on a match.
    """
    occurrence = _occurrence_text(finding, identity)

    # 1. Legacy (unkeyed) backlog scan — the listing the capability probe
    #    already collected, keeping pre-field items from being twinned by
    #    the native dedupe.
    legacy_match: dict[str, Any] | None = None
    for item in unkeyed_listing.get("workItems") or []:
        if extract_finding_identity(item, repo_root) == identity:
            legacy_match = item
            break

    if legacy_match is not None:
        item_id = str(legacy_match.get("id") or "")
        if str(legacy_match.get("status") or "") == "deleted":
            return _result(identity, legacy_match, "duplicate-suppressed", created=False)
        # Promote the legacy item to the durable identity field, then record
        # the occurrence — the same detection-metadata update a repeat filing
        # performs, applied once at promotion time.
        updated = _run_wl(
            ["update", item_id, "--finding-key", identity],
            runner=runner,
            worklog_dir=worklog_dir,
        )
        _append_occurrence_comment(
            item_id, occurrence, runner=runner, worklog_dir=worklog_dir
        )
        item = updated.get("workItem") or legacy_match
        return _result(identity, item, "reused", created=False)

    # 2. Identity-aware create: dedupe matches keyed items in any status
    #    (reused, occurrence comment appended) and deleted items
    #    (duplicate-suppressed); a genuinely new identity is created with
    #    both the durable field and the prose marker.
    payload = _run_wl(
        [
            "create",
            "--title",
            _create_title(finding, identity),
            "--description",
            _create_description(finding, identity),
            *_issue_type_flags(finding),
            "--finding-key",
            identity,
            "--occurrence-comment",
            occurrence,
            # The durable identity is the sole dedupe key: disable the
            # same-title window so two distinct identities that share an
            # explicit title never conflate into one item.
            "--dedup-window",
            "0s",
        ],
        runner=runner,
        worklog_dir=worklog_dir,
    )
    outcome = str(payload.get("outcome") or ("created" if not payload.get("duplicate") else "reused"))
    if outcome not in ("created", "reused", "duplicate-suppressed"):
        raise FilingError(f"unexpected wl create outcome: {outcome!r}")
    item = payload.get("workItem") or {}
    if not item.get("id"):
        item = _run_wl(["show", str(payload.get("id"))], runner=runner, worklog_dir=worklog_dir).get(
            "workItem"
        ) or {}
    return _result(identity, item, outcome, created=outcome == "created")


# ---------------------------------------------------------------------------
# Pre-ContextHub fallback (marker lookup)
# ---------------------------------------------------------------------------


def _file_fallback(
    finding: dict[str, Any],
    identity: str,
    *,
    repo_root: str | None,
    worklog_dir: str | None,
    runner: Runner,
) -> dict[str, Any]:
    """File against a pre-ContextHub ``wl`` using the marker lookup.

    The code narrows a ``wl list`` text search; every candidate is then
    filtered through :func:`shared.finding_identity.extract_finding_identity`
    (marker, code-quality title or structured fields, worktree-prefix
    drift included), so only a genuinely matching identity resolves. A
    lookup failure raises :class:`FilingError` — nothing is created and
    no twin can appear.
    """
    code = identity.partition(":")[0]

    # 1. Marker-aware lookup. A failure here is exactly the "cannot
    #    safely establish whether the identity exists" case: fail closed.
    listing = _run_wl(["list", code], runner=runner, worklog_dir=worklog_dir)
    match: dict[str, Any] | None = None
    for item in listing.get("workItems") or []:
        if extract_finding_identity(item, repo_root) == identity:
            match = item
            break

    if match is not None:
        item_id = str(match.get("id") or "")
        if str(match.get("status") or "") == "deleted":
            return _result(identity, match, "duplicate-suppressed", created=False)
        _append_occurrence_comment(
            item_id,
            _occurrence_text(finding, identity),
            runner=runner,
            worklog_dir=worklog_dir,
        )
        return _result(identity, match, "reused", created=False)

    # 2. New identity: create one marker-carrying item. Older stores have
    #    no --finding-key flag; the description marker is the durable key.
    payload = _run_wl(
        [
            "create",
            "--title",
            _create_title(finding, identity),
            "--description",
            _create_description(finding, identity),
            *_issue_type_flags(finding),
        ],
        runner=runner,
        worklog_dir=worklog_dir,
    )
    item = payload.get("workItem") or {}
    if not item.get("id"):
        item = {"id": payload.get("id")}
    return _result(identity, item, "created", created=True)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def file_finding(
    finding: dict[str, Any],
    *,
    repo_root: str | None = None,
    worklog_dir: str | None = None,
    runner: Runner | None = None,
) -> dict[str, Any]:
    """File a structured finding by identity; never create a twin.

    Args:
        finding: A finding dict accepted by the ``finding_identity``
            helpers: ``code`` (or ``rule`` / ``smell_type``), ``file``
            (or ``path``), and the optional evidence fields ``line``,
            ``message``, ``severity``, ``run_id``, ``source``.
        repo_root: Repository root used to relativise absolute finding
            paths before the identity is built.
        worklog_dir: Explicit ``.worklog`` directory to file into.
        runner: Injectable ``wl`` command runner (the
            ``shared.status_lifecycle.run_wl`` seam).

    Returns:
        A dict with ``identity`` (normalised ``<code>:<repo-relative
        path>``), ``item_id`` (the resolved existing or newly created
        item), ``created`` (``True`` only for a new item), ``outcome``
        (``"created"`` / ``"reused"`` / ``"duplicate-suppressed"``) and
        ``item`` (the resolved work item dict).

    Raises:
        FilingError: When the finding shape is unusable or the identity
            cannot be safely resolved — in every case with nothing
            created.
    """
    finding = dict(finding or {})
    active_runner: Runner = runner or _default_runner
    identity = _resolve_identity(finding, repo_root)

    unkeyed_listing = _probe_context_hub_listing(
        runner=active_runner, worklog_dir=worklog_dir
    )
    if unkeyed_listing is not None:
        return _file_native(
            finding,
            identity,
            repo_root=repo_root,
            worklog_dir=worklog_dir,
            runner=active_runner,
            unkeyed_listing=unkeyed_listing,
        )
    return _file_fallback(
        finding, identity, repo_root=repo_root, worklog_dir=worklog_dir, runner=active_runner
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="finding_filing.py",
        description=(
            "File a structured finding by identity (<code>:<repo-relative "
            "path>); prints the resolved work item id (or --json)."
        ),
    )
    parser.add_argument("--code", required=True, help="finding code/rule (e.g. F401)")
    parser.add_argument("--file", required=True, help="repository-relative finding path")
    parser.add_argument("--line", type=int, default=None, help="line number (evidence only, never identity)")
    parser.add_argument("--message", default=None, help="finding message")
    parser.add_argument("--run-id", default=None, help="detection run id")
    parser.add_argument("--severity", default=None, help="finding severity")
    parser.add_argument("--source", default=None, help="detection source")
    parser.add_argument("--title", default=None, help="explicit work-item title override")
    parser.add_argument("--issue-type", default=None, help="work-item issue type (e.g. task)")
    parser.add_argument("--repo-root", default=None, help="repository root for path relativisation")
    parser.add_argument("--worklog-dir", default=None, help="explicit .worklog directory")
    parser.add_argument("--json", action="store_true", help="print the full JSON result")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    finding: dict[str, Any] = {
        "code": args.code,
        "file": args.file,
        "line": args.line,
        "message": args.message,
        "run_id": args.run_id,
        "severity": args.severity,
        "source": args.source,
        "title": args.title,
        "issue_type": args.issue_type,
    }
    try:
        result = file_finding(
            finding, repo_root=args.repo_root, worklog_dir=args.worklog_dir
        )
    except Exception as exc:  # fail loud and non-zero; nothing is created
        print(f"finding filing failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result))
    else:
        print(result["item_id"])
    return 0


if __name__ == "__main__":
    sys.exit(main())