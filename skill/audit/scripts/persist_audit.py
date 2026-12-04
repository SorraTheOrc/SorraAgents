#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MWMBFKK8000CT58
# smell: formatting
# severity: low
# description: Shebang is present but file is not executable
# -->
# <!-- REFACTOR-SA-0MWDKRD8G008Z164
# smell: unknown
# severity: low
# description: Unparenthesized implicit string concatenation in collection
# -->
"""Persist an audit report to a Worklog work item using the `wl audit-set` CLI.

Usage:
  persist_audit.py --issue-id <id>            # read report from stdin (if piped)
  persist_audit.py --issue-id <id> --report "<text>"
  persist_audit.py --issue-id <id> --file path/to/file

The script calls:
  wl audit-set <issue-id> --ready-to-close <yes|no> --summary <text> --raw-output "<report>" --json

Cwd-independence (SA-0MSKQERKH002IBLG): every ``wl`` command built here
resolves ``--worklog-dir`` exactly like the audit runner's READ path —
explicit ``--worklog-dir`` > prefix-to-sibling scan > cwd-chain fallback >
no flag — reusing the shared ``skill.shared.status_lifecycle`` helpers so
the PERSIST path targets the work item's own worklog store regardless of
the caller's cwd (e.g. the skill install directory).

Returns non-zero on failure.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from pathlib import Path

# Ensure the repo root is on sys.path so the shared status_lifecycle module
# is importable when this script is executed directly from any cwd.
_SKILLS_ROOT = Path(__file__).resolve().parents[2]
_SKILLS_ROOT_STR = str(_SKILLS_ROOT)
if _SKILLS_ROOT_STR in sys.path:
    sys.path.remove(_SKILLS_ROOT_STR)
sys.path.insert(0, _SKILLS_ROOT_STR)

from import_guard import guard_shared_import

try:
    from shared.status_lifecycle import resolve_worklog_flags
except ModuleNotFoundError as _missing_shared:
    guard_shared_import(_missing_shared.name)


#: Maximum report size (bytes) passed INLINE on the ``wl`` command line.
#: Reports larger than this are written to a temporary file and handed to
#: ``wl`` via ``--audit-file`` so the argument list never trips the OS
#: per-argument limit (``MAX_ARG_STRLEN``, 128 KiB on Linux) and fails with
#: ``OSError [Errno 7] Argument list too long`` (WL-0MSS55LFU00973S2).
#: Overridable via ``AUDIT_PERSIST_INLINE_SIZE_LIMIT``.
PERSIST_INLINE_SIZE_LIMIT = 64 * 1024
PERSIST_INLINE_SIZE_LIMIT_ENV = "AUDIT_PERSIST_INLINE_SIZE_LIMIT"


def _resolve_inline_size_limit() -> int:
    """Resolve the inline-report size threshold in bytes.

    Precedence: ``AUDIT_PERSIST_INLINE_SIZE_LIMIT`` environment variable
    (positive integer) > :data:`PERSIST_INLINE_SIZE_LIMIT`. Invalid or
    non-positive values fall back to the default with a warning (never block
    persistence).
    """
    env_value = os.environ.get(PERSIST_INLINE_SIZE_LIMIT_ENV)
    if env_value is None or not env_value.strip():
        return PERSIST_INLINE_SIZE_LIMIT
    try:
        parsed = int(env_value)
    except ValueError:
        print(
            f"Warning: invalid {PERSIST_INLINE_SIZE_LIMIT_ENV} value "
            f"{env_value!r}; using the default ({PERSIST_INLINE_SIZE_LIMIT}).",
            file=sys.stderr,
        )
        return PERSIST_INLINE_SIZE_LIMIT
    if parsed < 1:
        print(
            f"Warning: {PERSIST_INLINE_SIZE_LIMIT_ENV} must be a positive "
            f"integer, got {parsed}; using the default "
            f"({PERSIST_INLINE_SIZE_LIMIT}).",
            file=sys.stderr,
        )
        return PERSIST_INLINE_SIZE_LIMIT
    return parsed


@contextmanager
def _inline_or_file_flags(report_text: str, inline_flag: str):
    """Yield the wl flag pair carrying *report_text*.

    Small reports are passed inline (``<inline_flag> <text>``); reports over
    :func:`_resolve_inline_size_limit` are written to a temporary ``.md``
    file and yielded as ``--audit-file <path>`` so the command line stays
    below the OS argv limit. The temporary file is removed when the context
    exits.
    """
    if len(report_text.encode("utf-8")) <= _resolve_inline_size_limit():
        yield [inline_flag, report_text]
        return
    fd, path = tempfile.mkstemp(prefix="audit-report-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(report_text)
        yield ["--audit-file", path]
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


#: ``wl`` flag that persists an audit verdict without the lifecycle side
#: effect (WL-0MX58L8GA003HXM6). Used for *cascade* writes — a parent audit
#: persisting a child audit must never move the child, which is a read-only
#: side effect of the parent run (SA-0MX613YUO004C5ZL).
PRESERVE_LIFECYCLE_FLAG = "--preserve-lifecycle"


def _looks_like_unknown_option(proc) -> bool:
    """True when a wl invocation was rejected because it does not know an option.

    A ``wl`` build older than ``--preserve-lifecycle`` (WL-0MX58L8GA003HXM6)
    rejects the flag with an unknown-option error. That is a *capability* gap,
    not a persist failure, so the caller retries without the flag and falls
    back to the legacy lifecycle handling (SA-0MX613YUO004C5ZL AC1).
    """
    stderr = (getattr(proc, "stderr", "") or "").lower()
    return "unknown option" in stderr or "unknown argument" in stderr


def _run_audit_write(runner: Callable, build_cmd: Callable, lifecycle_flags: list[str],
                     *, label: str):
    """Run a wl audit write, degrading gracefully on a legacy ``wl``.

    *build_cmd(flags)* returns the full argv with *flags* inserted at the
    caller's chosen position. When *lifecycle_flags* is non-empty and the
    installed ``wl`` rejects the flag as unknown, the write is retried without
    it so the verdict is still persisted (the legacy demote-then-restore
    behaviour then applies).
    """
    proc = runner(build_cmd(lifecycle_flags), check=False, text=True, capture_output=True)
    if lifecycle_flags and _looks_like_unknown_option(proc):
        print(
            f"wl rejected {lifecycle_flags[0]} ({label}); this wl build predates "
            "lifecycle-preserving audit writes — retrying with the legacy "
            "lifecycle handling.",
            file=sys.stderr,
        )
        proc = runner(build_cmd([]), check=False, text=True, capture_output=True)
    return proc


#: Rejection kinds for the final ``wl update --audit-text`` step, used to
#: keep the fallback notice truthful (SA-0MW0LRBJM008Q2MC). Only a genuine
#: malformed-JSON rejection carries :data:`PERSIST_CONTENT_INVALID` semantics;
#: other failures (E2BIG, first-line validation) return a plain non-zero code.
_REJECTION_KIND_E2BIG = "e2big"
_REJECTION_KIND_INVALID_FIRST_LINE = "invalid_first_line"
_REJECTION_KIND_MALFORMED_JSON = "malformed_json"
_REJECTION_KIND_OTHER = "other"


def _classify_rejection(stderr: str) -> tuple[str, str, str]:
    """Classify a ``wl update --audit-text`` rejection into (kind, cause, remediation).

    *stderr* is the captured wl stderr for the rejected update. Returns:

    - *kind* — machine-readable classification used for the return code
      (only ``malformed_json`` maps to :data:`PERSIST_CONTENT_INVALID`).
    - *cause* — a short human-readable phrase naming the real failure.
    - *remediation* — a concrete operator next step.

    The fallback notice embeds *cause*/*remediation* so a degraded
    persistence tells the truth about why it failed instead of claiming a
    generic "malformed JSON / validation error" for every rejection
    (SA-0MW0LRBJM008Q2MC).
    """
    lowered = (stderr or "").lower()
    if (
        "argument list too long" in lowered
        or "errno 7" in lowered
        or "e2big" in lowered
    ):
        return (
            _REJECTION_KIND_E2BIG,
            "argument list too long (E2BIG)",
            (
                "The report exceeded the OS per-argument limit before wl could "
                "store it; retry with the large-report --audit-file path "
                "(lower AUDIT_PERSIST_INLINE_SIZE_LIMIT) or a smaller report."
            ),
        )
    if "audit-invalid-first-line" in lowered:
        return (
            _REJECTION_KIND_INVALID_FIRST_LINE,
            "invalid first line (audit-invalid-first-line)",
            (
                "The report's first non-empty line was not 'Ready to close: "
                "Yes' or 'Ready to close: No'; resubmit header-first."
            ),
        )
    if (
        "json" in lowered
        or "expected" in lowered
        or "malformed" in lowered
        or "parse" in lowered
    ):
        return (
            _REJECTION_KIND_MALFORMED_JSON,
            "malformed JSON / validation error",
            (
                "A re-audit may be required if the verdict data is needed in "
                "this field."
            ),
        )
    detail = (stderr or "").strip()
    if not detail:
        detail = "an unknown wl validation error"
    return (
        _REJECTION_KIND_OTHER,
        detail,
        "Inspect the wl error above and re-run the audit persistence.",
    )


def _update_rejection_detail(proc) -> str:
    """Extract a human-readable rejection detail from a failed wl update.

    ``wl update --audit-text --json`` reports validation failures as JSON on
    stdout (``{success: false, error, message}``) with a non-zero exit code,
    while pre-exec failures (e.g. E2BIG) and non-JSON wl output land on
    stderr. Combine both so the fallback notice names the real cause
    (SA-0MW0LRBJM008Q2MC).
    """
    parts: list[str] = []
    stderr = getattr(proc, "stderr", "") or ""
    if stderr.strip():
        parts.append(stderr.strip())
    stdout = getattr(proc, "stdout", "") or ""
    if stdout.strip():
        try:
            data = json.loads(stdout)
            if isinstance(data, dict) and data.get("success") is False:
                error = data.get("error")
                message = data.get("message")
                if error:
                    parts.append(str(error))
                if message:
                    parts.append(str(message))
            elif not parts:
                parts.append(stdout.strip())
        except json.JSONDecodeError:
            if not parts:
                parts.append(stdout.strip())
    return "\n".join(parts)


def _build_fallback_text(issue_id: str, ready: str,
                         rejection: str | None = None) -> str:
    """Compact markdown fallback persisted when the full report is rejected.

    Starts with the wl-required ``Ready to close:`` line, names *issue_id*
    (so the identity and readback guards still pass) and carries a clear
    failure notice naming the real rejection cause and its remediation
    (SA-0MW0LRBJM008Q2MC) instead of a generic "malformed JSON" claim.

    A machine-readable ``Audit classification: transient
    (verdict_persistence_failure)`` line follows the verdict line so a
    degraded persistence is distinguishable from a genuine ``Ready to
    close: No`` verdict (WL-0MW2F2T1I001ZNH7 AC1).
    """
    _kind, cause, remediation = _classify_rejection(rejection)
    return (
        f"Ready to close: {ready}\n"
        "Audit classification: transient (verdict_persistence_failure)\n"
        "\n"
        "# Audit persistence notice\n"
        "\n"
        f"**Work item:** {issue_id}\n"
        "\n"
        "The audit pipeline completed, but the final persistence step "
        f"rejected the assembled verdict content ({cause}). The full report "
        "could not be stored in the audit text field. The complete report "
        "is preserved in the audit raw output (`wl audit-show`). "
        f"{remediation}"
    )


def _find_json_fragment_end(line: str, start: int, content_end: int) -> tuple[int, bool]:
    """Return ``(end_exclusive, is_valid)`` for a JSON fragment at *start*.

    Scans *line* from *start* (which must be ``{`` or ``[``) to
    *content_end* (the line content, excluding the trailing newline).
    ``is_valid`` is True when the fragment parses as JSON; when the fragment
    is unbalanced or malformed, *end_exclusive* is the balanced-close
    position (or *content_end* when unterminated).
    """
    depth = 0
    in_string = False
    escape = False
    for i in range(start, content_end):
        ch = line[i]
        if escape:
            escape = False
            continue
        if in_string:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
            if depth == 0:
                candidate = line[start:i + 1]
                try:
                    json.loads(candidate)
                    return i + 1, True
                except json.JSONDecodeError:
                    return i + 1, False
    candidate = line[start:content_end]
    try:
        json.loads(candidate)
        return content_end, True
    except json.JSONDecodeError:
        return content_end, False


def _salvage_json_prefix(fragment: str) -> str | None:
    """Extract the longest valid JSON prefix of a broken JSON fragment.

    Truncates *fragment* at each position outside string literals, longest
    first, and returns the first prefix (optionally completed with the
    fragment's own missing closing bracket) that parses as JSON. Returns
    None when nothing parses — conservative: never fabricates verdicts.
    """
    if not fragment or fragment[0] not in "{[":
        return None
    closer = "}" if fragment[0] == "{" else "]"

    # Forward pass: record string spans so cuts only happen outside strings.
    string_ranges: list[tuple[int, int]] = []
    in_string = False
    escape = False
    start = -1
    for i, ch in enumerate(fragment):
        if escape:
            escape = False
            continue
        if in_string:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
                string_ranges.append((start, i))
            continue
        if ch == '"':
            in_string = True
            start = i
    if in_string:
        string_ranges.append((start, len(fragment)))

    def _inside_string(pos: int) -> bool:
        return any(a <= pos <= b for a, b in string_ranges)

    for end in range(len(fragment) - 1, 0, -1):
        if _inside_string(end):
            continue
        prefix = fragment[:end]
        for candidate in (prefix + closer, prefix):
            try:
                parsed = json.loads(candidate)
                return json.dumps(parsed)
            except json.JSONDecodeError:
                continue
    return None


def _repair_json_fragment_in_line(line: str) -> tuple[str, bool]:
    """Salvage broken JSON fragments in a single report line.

    Conservative: only fragments that fail to parse as JSON are touched;
    valid JSON and prose without JSON-like fragments pass through unchanged.
    Returns ``(line, changed)``.
    """
    content_end = len(line)
    if line.endswith("\n"):
        content_end -= 1
    if content_end > 0 and line[content_end - 1] == "\r":
        content_end -= 1

    pieces: list[str] = []
    cursor = 0
    changed = False
    i = 0
    while i < content_end:
        ch = line[i]
        if ch == '"':
            # Skip string contents (brackets inside strings are not JSON
            # structure).
            j = i + 1
            while j < content_end:
                if line[j] == "\\":
                    j += 2
                    continue
                if line[j] == '"':
                    break
                j += 1
            i = j + 1
            continue
        if ch in "{[":
            rest = line[i + 1:content_end].lstrip()
            if rest and rest[0] in ('"', "{", "[", "]", "}",
                                     "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "-"):
                end, valid = _find_json_fragment_end(line, i, content_end)
                if not valid:
                    salvaged = _salvage_json_prefix(line[i:end])
                    pieces.append(line[cursor:i])
                    if salvaged is not None:
                        pieces.append(salvaged + " \u2026(truncated malformed JSON)")
                    else:
                        pieces.append("`(unparseable verdict data)`")
                    cursor = end
                    changed = True
                    i = end
                    continue
                i = end
                continue
        i += 1
    if not changed:
        return line, False
    pieces.append(line[cursor:])
    return "".join(pieces), True


def _salvage_report_text(report_text: str, issue_id: str) -> tuple[str, bool]:
    """Repair pass: salvage broken JSON fragments from the report.

    On the final persistence path, when ``wl update --audit-text`` rejects
    the assembled verdict content (malformed JSON), this pass extracts valid
    JSON prefixes from broken fragments and appends a clear failure notice,
    so a repaired (usable) report can be retried once. Per-AC rows already
    parsed are preserved verbatim; verdicts are never fabricated.

    Returns ``(repaired_text, changed)``; ``changed`` is False when the
    report contained no broken JSON.
    """
    repaired_lines: list[str] = []
    changed = False
    for line in report_text.splitlines(keepends=True):
        repaired, line_changed = _repair_json_fragment_in_line(line)
        repaired_lines.append(repaired)
        changed = changed or line_changed
    if not changed:
        return report_text, False
    notice = (
        "\n\n> **Audit persistence notice:** the assembled audit report "
        "contained malformed JSON (verdict data) that failed validation "
        f"during persistence for {issue_id}. The affected fragment(s) were "
        "salvaged \u2014 valid JSON prefixes were extracted and preserved. "
        "Per-AC verdict rows above were not modified. The complete model "
        "output remains available in the audit raw output."
    )
    return "".join(repaired_lines).rstrip("\n") + notice + "\n", True


def _extract_ready_to_close(report_text: str) -> bool:
    """Extract the Ready to close: Yes/No value from the report text."""
    for line in report_text.splitlines():
        if line.strip().lower().startswith("ready to close:"):
            return "yes" in line.lower()
    return False


def _extract_transient_classification(report_text: str) -> str | None:
    """Extract the machine-readable transient classification token, if any.

    Report assembly emits a single ``Audit classification: transient
    (verdict_assembly_failure: <cause>)`` line when an infrastructure
    fallback produced the verdicts (and the persistence fallback emits
    ``transient (verdict_persistence_failure)``). Returns the token after
    the ``Audit classification: `` prefix (e.g.
    ``transient (verdict_assembly_failure: timeout)``) or ``None`` when the
    report carries no classification line (a clean, genuine-verdict run).
    The token is mirrored into the ``wl audit-set --summary`` so a summary
    consumer can tell a transient run from a genuine verdict
    (WL-0MW2F2T1I001ZNH7 D1).
    """
    prefix = "Audit classification: "
    for line in report_text.splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            return stripped[len(prefix):]
    return None


def _first_non_empty_line(text: str) -> str:
    """Return the first non-blank line of *text* (stripped), or ``""``."""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _verdict_header_line(ready: str) -> str:
    """Return the canonical ``Ready to close:`` verdict header for *ready*."""
    return "Ready to close: Yes" if ready == "yes" else "Ready to close: No"


def _is_failure_notice_wrapped(report_text: str) -> bool:
    """Return True when *report_text* leads with a ``FailureNotice`` banner.

    ``FailureNotice.wrap()`` (skill/scripts/failure_notice.py) places a run
    of ``=`` separators and the ``⚠ Script Execution Failure:`` header before
    the real report, so the wl-required ``Ready to close:`` first line is
    buried below the banner. Detect that shape so the persistence boundary
    can submit the verdict header first while keeping the banner visible in
    the body (SA-0MW0LRBJM008Q2MC).
    """
    first = _first_non_empty_line(report_text)
    if not first:
        return False
    if set(first) in ({"="}, {"\u2550"}):
        return True
    return first.startswith("⚠ Script Execution Failure:")


def _header_first_report(report_text: str, ready: str) -> str:
    """Return *report_text* with the wl-required verdict header first.

    Only a ``FailureNotice``-wrapped report is relocated: its banner (and
    any leading blank lines) currently precedes the ``Ready to close:``
    line, which ``wl update --audit-text`` rejects with
    ``audit-invalid-first-line``. Move the verdict header to the top and
    keep the failure banner fully visible in the body. Reports that are not
    failure-notice wrapped are returned unchanged (report assembly already
    emits the verdict header first).
    """
    if not _is_failure_notice_wrapped(report_text):
        return report_text
    header = _verdict_header_line(ready)
    lines = report_text.splitlines()
    verdict_idx = None
    for i, line in enumerate(lines):
        if line.strip().lower().startswith("ready to close:"):
            verdict_idx = i
            break
    if verdict_idx is not None:
        lines = lines[:verdict_idx] + lines[verdict_idx + 1:]
    return header + "\n" + "\n".join(lines)


# Work-item id pattern: 2-5 uppercase letters, dash, then base62-ish suffix
# (e.g. ``SA-0MSAS108O009DYKT``, ``OSL-0MSABC7SB001NVUN``).
_WORK_ITEM_ID_RE = r"\b[A-Z]{2,5}-[A-Z0-9]{12,20}\b"

# Sentinel return code: the final ``wl update --audit-text`` step rejected the
# assembled verdict content (malformed JSON), and only the compact fallback
# markdown notice could be persisted. The audit is usable (identity/readback
# guards pass) but degraded; the audit runner uses this signal to trigger a
# bounded model re-ask (SA-0MSF3RXUB000NLOI).
PERSIST_CONTENT_INVALID = 4


def extract_work_item_ids(report_text: str) -> list[str]:
    """Extract all work-item IDs mentioned in *report_text*.

    Returns the list of unique IDs in order of first appearance.
    """
    seen: list[str] = []
    for m in re.finditer(_WORK_ITEM_ID_RE, report_text or ""):
        if m.group(0) not in seen:
            seen.append(m.group(0))
    return seen


def check_report_identity(issue_id: str, report_text: str) -> tuple[str | None, str | None]:
    """Verify the report text belongs to *issue_id*.

    Returns ``(error, warning)`` where:

    - *error* is set (non-None) when the report must be rejected, or None
      when it may be persisted.
    - *warning* is set when the report should be persisted but carries a
      cautionary note (e.g. it does not name any work item).

    The check is conservative:

    - A report mentioning the target ID is always accepted, even when it
      also mentions other work-item IDs (e.g. child-audit sections that
      reference child IDs while the overall audit targets the parent).
    - A report that mentions one or more work-item IDs but NOT the target
      ID is rejected (clear cross-work-item contamination).
    - A report mentioning no work-item ID at all is accepted but produces a
      warning: the audit should identify the work item it audits, but the
      absence of any ID does not "clearly reference a different work item"
      and must not block persistence (conservative per AC3).
    """
    ids = extract_work_item_ids(report_text)
    if not ids:
        return None, (
            "Warning: report does not reference any work-item ID; "
            f"cannot confirm it belongs to {issue_id}. Persisting anyway "
            "(conservative guard). Ensure report text names the audited "
            "work item."
        )
    if issue_id not in ids:
        mentioned = ", ".join(ids[:5])
        error_msg = (
            f"Error: report references work item(s) {mentioned} but not the "
            f"target {issue_id}; refusing to persist a possibly mismatched report."
        )
        return error_msg, None
    return None, None


def _worklog_flags(cmd: Sequence[str], worklog_dir: str | None) -> list[str]:
    """Resolve ``--worklog-dir`` flags for a wl command built by this module.

    Mirrors the audit runner's READ path (SA-0MSG48MEI0083K82): resolution
    order is explicit ``worklog_dir`` > prefix-to-sibling scan (the work-item
    id prefix is matched against ``SIBLING_SCAN_ROOT/*/.worklog/config.yaml``)
    > cwd-chain fallback > no flag. The shared resolution is reused — no scan
    logic is duplicated here (SA-0MSKQERKH002IBLG). Returns an empty list
    when no worklog directory is resolvable (wl resolves from cwd).
    """
    return resolve_worklog_flags(list(cmd), explicit_dir=worklog_dir)


def _maybe_lower_priority(issue_id: str, wl_bin: str, runner: Callable,
                        worklog_dir: str | None, ready_to_close: bool) -> None:
    """Best-effort: lower a critical work item's priority to high.

    When *ready_to_close* is True and the work item currently carries
    ``critical`` priority, issue ``wl update <id> --priority high --json``
    so the item leaves the critical queue once the audit says it is ready
    to close (SA-0MSBRMXS800625RR).

    The adjustment is strictly best-effort: any failure (unparseable wl
    output, non-zero exit, unexpected JSON shape) logs a warning to stderr
    and returns without blocking audit persistence.
    """
    if not ready_to_close:
        return

    try:
        fetch_cmd = [wl_bin, "show", issue_id, "--json"]
        fetch_cmd[1:1] = _worklog_flags(fetch_cmd, worklog_dir)
        fetch_proc = runner(fetch_cmd, check=False, text=True, capture_output=True)
        if getattr(fetch_proc, "returncode", 1) != 0:
            stderr = getattr(fetch_proc, "stderr", "") or ""
            print(
                f"wl show failed while checking priority (rc={getattr(fetch_proc, 'returncode', 'unknown')}): "
                f"{stderr.strip()}",
                file=sys.stderr,
            )
            return
        data = json.loads(getattr(fetch_proc, "stdout", "") or "{}")
        wi = data.get("workItem", {}) if isinstance(data, dict) else {}
        priority = (wi.get("priority") or "").strip().lower()
    except (json.JSONDecodeError, KeyError, TypeError):
        print("Failed to read priority from wl show output; skipping priority adjustment", file=sys.stderr)
        return

    if priority != "critical":
        return

    update_cmd = [wl_bin, "update", issue_id, "--priority", "high", "--json"]
    update_cmd[1:1] = _worklog_flags(update_cmd, worklog_dir)
    try:
        update_proc = runner(update_cmd, check=False, text=True, capture_output=True)
    except Exception as exc:  # noqa: BLE001 - best-effort; never block persistence
        print(f"wl update --priority high failed: {exc}", file=sys.stderr)
        return
    if getattr(update_proc, "returncode", 1) != 0:
        stderr = getattr(update_proc, "stderr", "") or ""
        print(
            f"wl update --priority high failed (rc={getattr(update_proc, 'returncode', 'unknown')}): "
            f"{stderr.strip()}",
            file=sys.stderr,
        )


def persist_audit(issue_id: str, report_text: str, wl_bin: str = "wl",
                  runner: Callable = None, _fail: bool = False,  # noqa: RUF013
                  worklog_dir: str | None = None,
                  preserve_lifecycle: bool = False) -> int:
    """Persist the given report_text to the work item using wl audit-set.

    Return codes:

    - ``0`` — a usable audit was persisted (the original report, or a
      repaired report after the resilience pass salvaged malformed JSON).
    - ``PERSIST_CONTENT_INVALID`` (4) — the final ``wl update --audit-text``
      step rejected the assembled verdict content as genuine malformed JSON
      and only the compact fallback markdown notice (with a clear failure
      notice and the target work-item ID) could be persisted. The audit is
      usable and the identity/readback guards pass; the caller may trigger a
      bounded model re-ask (SA-0MSF3RXUB000NLOI).
    - ``1`` — a non-content rejection (E2BIG, first-line validation, or any
      other wl error) prevented the full report from being stored; the
      truthful fallback notice was persisted, but the code is deliberately
      not :data:`PERSIST_CONTENT_INVALID` (SA-0MW0LRBJM008Q2MC).
    - other non-zero — nothing could be persisted (e.g. ``wl audit-set``
      failed, or every ``--audit-text`` attempt including the fallback
      failed).

    * _fail (internal/testing only): when True, skip the wl call, print the
      report to stdout as a fallback, and return 1 to simulate a persistence
      failure.  This allows tests to verify the fallback behaviour of
      callers (e.g. audit_runner.py).
    * worklog_dir: optional explicit ``--worklog-dir`` value injected into
      every wl command (highest precedence). When None, every wl command
      resolves the worklog store itself via the shared prefix-to-sibling
      scan / cwd-chain fallback (:func:`_worklog_flags`) — so the persist
      path is cwd-independent exactly like the runner's READ path
      (SA-0MSKQERKH002IBLG), for the runner, child audits, the re-ask
      path, and the standalone CLI alike.

    * preserve_lifecycle: when True, both audit writes carry
      ``--preserve-lifecycle`` so the verdict is persisted WITHOUT the
      lifecycle side effect. Required for *cascade* writes — a parent audit
      persisting a child audit must never demote the child; the old
      demote-then-restore dance raced and a lost restore left a delivered
      child parked at ``open``/``plan_complete`` (WL-0MX58L8GA003HXM6,
      SA-0MX613YUO004C5ZL). A ``wl`` build that does not know the flag is
      detected and the write is retried without it, so persistence never
      fails over a missing capability.

    The report is checked against *issue_id* before persisting (identity
    guard): a report that clearly references a different work item (one
    that names other work-item IDs but not the target) is rejected with a
    clear error and a non-zero exit code.  A report naming no work-item ID
    is accepted with a warning (conservative).

    When the report says 'Ready to close: Yes', a work item carrying
    ``critical`` priority is first lowered to ``high`` (best-effort) so it
    leaves the critical queue before the audit is persisted (SA-0MSBRMXS800625RR).
    """
    identity_error, identity_warning = check_report_identity(issue_id, report_text)
    if identity_warning:
        print(identity_warning, file=sys.stderr)
    if identity_error:
        print(identity_error, file=sys.stderr)
        return 3

    if _fail:
        # Simulate failure: print report to stdout (fallback for operator)
        # and return 1.
        print(report_text, end="")
        return 1

    if runner is None:
        runner = subprocess.run

    ready = "yes" if _extract_ready_to_close(report_text) else "no"
    # Mirror the report's machine-readable transient classification (emitted
    # by report assembly for infra-fallback verdicts, D1 of
    # WL-0MW2F2T1I001ZNH7) into the audit-set summary, so the stored audit
    # summary distinguishes a transient run from a genuine verdict even when
    # a later consumer only reads the summary field. A clean report carries
    # no classification line and keeps the plain summary.
    classification = _extract_transient_classification(report_text)
    summary = "Audit result persisted via persist_audit.py"
    if classification:
        summary = f"Audit result persisted; {classification}"

    # Lower critical → high priority before persisting when the audit
    # verdict is 'Ready to close: Yes' (best-effort; AC1-AC5).
    _maybe_lower_priority(issue_id, wl_bin, runner, worklog_dir, ready == "yes")

    # Build the command as an argv list to avoid shell quoting pitfalls.
    # Reports over the inline size limit are handed to wl via a temporary
    # file (``--audit-file``) so the argv never trips the OS limit (E2BIG).
    lifecycle_flags = [PRESERVE_LIFECYCLE_FLAG] if preserve_lifecycle else []

    with _inline_or_file_flags(report_text, "--raw-output") as report_flags:
        def _build_audit_set(flags: list[str]) -> list[str]:
            cmd = [
                wl_bin, "audit-set", issue_id,
                "--ready-to-close", ready,
                "--summary", summary,
                *report_flags,
                *flags,
                "--json"
            ]
            cmd[1:1] = _worklog_flags(cmd, worklog_dir)
            return cmd

        proc = _run_audit_write(
            runner, _build_audit_set, lifecycle_flags, label="audit-set",
        )

    # If wl returned non-zero, bubble up the failure and print diagnostics.
    if getattr(proc, "returncode", 1) != 0:
        stderr = getattr(proc, "stderr", "") or ""
        print(f"wl audit-set failed (rc={getattr(proc, 'returncode', 'unknown')}): {stderr.strip()}", file=sys.stderr)
        return int(getattr(proc, 'returncode', 1) or 1)

    # Try to parse JSON output and detect explicit failures
    stdout = getattr(proc, "stdout", "") or ""
    try:
        data = json.loads(stdout)
        if isinstance(data, dict) and data.get("success") is False:
            err = data.get("error") or data.get("message") or "unknown"
            print(f"wl audit-set reported failure: {err}", file=sys.stderr)
            return 1
    except json.JSONDecodeError:
        # If wl didn't produce JSON, that's tolerated; just proceed.
        pass

    # ── Step 2: Update the work item's auditResult field (for Pi extension UI) ──
    # wl audit-set stores data in a separate audit store, but the work item's
    # own auditResult field (visible via wl show) must be set via wl update --audit-text
    # so that the Pi extension's audit column shows the green tick / verdict.
    #
    # CRITICAL: Do NOT pass --stage on this update call.  The verdict-driven
    # status transition (completed/in_review on 'Ready to close: Yes',
    # open/plan_complete on 'No') is applied by the audit runner's
    # _apply_terminal_lifecycle after persistence completes — see
    # skill/audit/SKILL.md "Status Lifecycle".  Passing --stage causes wl
    # update() to bump updatedAt on the work-item row.  If that bump pushes
    # updatedAt past auditedAt + AUDIT_FRESHNESS_BUFFER (60 s), freshness
    # checks (_audit_time_is_fresh / isAuditFresh) return false, causing
    # passed audits to show a stale icon (SA-0MTHC710X003ORZM).

    def _run_audit_text_update(text: str):
        with _inline_or_file_flags(text, "--audit-text") as text_flags:
            def _build_update(flags: list[str]) -> list[str]:
                cmd = [wl_bin, "update", issue_id, *text_flags, *flags]
                cmd[1:1] = _worklog_flags(cmd, worklog_dir)
                cmd.append("--json")
                return cmd

            return _run_audit_write(
                runner, _build_update, lifecycle_flags, label="update --audit-text",
            )

    # ── Header-first submission (SA-0MW0LRBJM008Q2MC) ──
    # ``wl update --audit-text`` only accepts a first non-empty line of
    # exactly ``Ready to close: Yes`` / ``Ready to close: No``. A
    # FailureNotice-wrapped report (script-failure banner on line 1) must be
    # submitted with the verdict header relocated to the top while the banner
    # stays fully visible in the body. ``wl audit-set --raw-output`` above
    # keeps the original report, so rawOutput preservation is unchanged.
    audit_text = _header_first_report(report_text, ready)

    update_proc = _run_audit_text_update(audit_text)
    if getattr(update_proc, "returncode", 1) != 0:
        rejection = _update_rejection_detail(update_proc)
        print(
            f"wl update --audit-text failed (rc={getattr(update_proc, 'returncode', 'unknown')}): "
            f"{rejection}",
            file=sys.stderr
        )
        # ── Resilience repair pass (SA-0MSF3RXUB000NLOI, P8) ──
        # The final `wl update --audit-text` step is the last write of the
        # run. A failure here (e.g. wl rejecting the assembled verdict JSON)
        # must not lose the completed audit: repair the report (salvage
        # broken JSON fragments, zero model calls) and retry once, then fall
        # back to a compact markdown notice so the audit text field never
        # stays the 43-char stub.
        repaired, changed = _salvage_report_text(audit_text, issue_id)
        if changed:
            repair_proc = _run_audit_text_update(repaired)
            if getattr(repair_proc, "returncode", 1) == 0:
                print(
                    "wl update --audit-text succeeded after salvaging "
                    "malformed JSON from the report.",
                    file=sys.stderr,
                )
                return 0
            repair_detail = _update_rejection_detail(repair_proc)
            rejection = repair_detail or rejection
            print(
                f"wl update --audit-text (repaired) failed (rc={getattr(repair_proc, 'returncode', 'unknown')}): "
                f"{repair_detail}",
                file=sys.stderr,
            )

        # Fallback: persist a compact markdown notice so the audit text field
        # carries usable content (with a clear failure notice naming the real
        # wl error and the target work-item ID so the identity/readback guards
        # still pass) instead of the 43-char stub. The audit runner maps
        # PERSIST_CONTENT_INVALID to a bounded model re-ask (≤1 additional
        # call); only a genuine malformed-JSON rejection earns that code.
        fallback = _build_fallback_text(
            issue_id, "Yes" if ready == "yes" else "No", rejection=rejection,
        )
        fb_proc = _run_audit_text_update(fallback)
        if getattr(fb_proc, "returncode", 1) != 0:
            ferr = getattr(fb_proc, "stderr", "") or ""
            print(
                f"wl update --audit-text (fallback) failed (rc={getattr(fb_proc, 'returncode', 'unknown')}): "
                f"{ferr.strip()}",
                file=sys.stderr,
            )
            return int(getattr(update_proc, "returncode", 1) or 1)
        print(
            f"Persisted fallback audit notice for {issue_id} after the "
            "assembled verdict content was rejected.",
            file=sys.stderr,
        )
        kind, _cause, _remediation = _classify_rejection(rejection)
        if kind == _REJECTION_KIND_MALFORMED_JSON:
            return PERSIST_CONTENT_INVALID
        return 1

    return 0


def persist_audit_freshness(issue_id: str, wl_bin: str = "wl",
                            runner: Callable = None,  # noqa: RUF013
                            worklog_dir: str | None = None,
                            fingerprint: str | None = None,
                            summary: str | None = None) -> int:
    """Refresh a work item's audit freshness without storing the full report.

    Implements the ``--do-not-persist`` dry-run contract
    (SA-0MTJ0KO6L004GIZK): a passing dry-run validation must still bump
    ``auditedAt``/``auditResult`` so Herdr/downtime treat the item as freshly
    audited, while the full ``rawOutput`` markdown is NOT persisted.

    Uses the atomic ``wl audit-set`` path (WL-0MT8KTE3E001Q1D9): the same
    transaction writes the ``audit_results`` row and sets
    ``updatedAt = auditedAt`` on the work item. ``--raw-output`` /
    ``--audit-file`` are deliberately omitted so ``rawOutput`` stays null.

    The optional *fingerprint* is forwarded as ``--fingerprint`` so the
    content-freshness gate keeps the audit fresh across later ``updatedAt``
    churn (comments, lifecycle transitions). When absent, freshness falls
    back to the legacy 60 s time gate.

    Return codes:

    - ``0`` — the freshness timestamp and verdict were refreshed.
    - non-zero — ``wl audit-set`` failed or reported ``success: false``;
      fail-closed (a caller must not claim freshness when the refresh did
      not apply).
    """
    if summary is None:
        summary = (
            "Dry-run audit (--do-not-persist): Ready to close: Yes — "
            "full report not stored."
        )

    cmd = [
        wl_bin, "audit-set", issue_id,
        "--ready-to-close", "yes",
        "--summary", summary,
    ]
    if fingerprint:
        cmd += ["--fingerprint", fingerprint]
    cmd.append("--json")
    cmd[1:1] = _worklog_flags(cmd, worklog_dir)

    # The audit runner's injectable runner contract is ``runner(cmd)``
    # (positional, args baked in — see ``_default_runner``); only the real
    # subprocess fallback needs explicit kwargs. Keeping the positional call
    # means a runner that models ``_run_wl`` needs no special-casing.
    if runner is None:
        proc = subprocess.run(cmd, check=False, text=True, capture_output=True)
    else:
        proc = runner(cmd)
    if getattr(proc, "returncode", 1) != 0:
        stderr = getattr(proc, "stderr", "") or ""
        print(
            f"wl audit-set (freshness refresh) failed "
            f"(rc={getattr(proc, 'returncode', 'unknown')}): {stderr.strip()}",
            file=sys.stderr,
        )
        return int(getattr(proc, "returncode", 1) or 1)

    stdout = getattr(proc, "stdout", "") or ""
    try:
        data = json.loads(stdout)
        if isinstance(data, dict) and data.get("success") is False:
            err = data.get("error") or data.get("message") or "unknown"
            print(
                f"wl audit-set (freshness refresh) reported failure: {err}",
                file=sys.stderr,
            )
            return 1
    except json.JSONDecodeError:
        # wl not emitting JSON is tolerated; the exit code is authoritative.
        pass

    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Persist an audit report to a Worklog work item using wl")
    p.add_argument("--issue-id", "-i", required=True, help="Worklog issue id to persist the audit to")
    p.add_argument("--report", "-r", help="Direct audit report text (if not provided, read from stdin or --file)")
    p.add_argument("--file", "-f", type=Path, help="Path to a file containing the audit report")
    p.add_argument("--wl-bin", default="wl", help="Path to the wl CLI (default: wl)")
    p.add_argument(
        "--preserve-lifecycle", action="store_true",
        help="Persist the verdict without the lifecycle side effect "
             "(cascade audit: a parent audit persisting a child audit must "
             "never move the child).",
    )
    p.add_argument(
        "--worklog-dir", default=None,
        help="Explicit worklog directory (highest precedence). When omitted, "
             "the worklog store is auto-resolved from the work-item id prefix "
             "(prefix-to-sibling scan) or the cwd-chain fallback.",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    report_text = ""

    # Priority: --report > --file > stdin (piped)
    if args.report:
        report_text = args.report
    elif args.file:
        try:
            report_text = args.file.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"Failed to read file {args.file}: {exc}", file=sys.stderr)
            return 2
    else:
        # If stdin is not a tty, read it. Otherwise error.
        if not sys.stdin.isatty():
            report_text = sys.stdin.read()
        else:
            print("No report provided: pass --report or --file or pipe text to stdin", file=sys.stderr)
            return 2

    # Normalize to str and ensure not empty
    if report_text is None:
        report_text = ""
    report_text = str(report_text)

    if not report_text.strip():
        print("Empty report text; nothing to persist", file=sys.stderr)
        return 2

    rc = persist_audit(
        args.issue_id, report_text,
        wl_bin=args.wl_bin, worklog_dir=args.worklog_dir,
        preserve_lifecycle=args.preserve_lifecycle,
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
