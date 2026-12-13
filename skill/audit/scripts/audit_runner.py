#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MWD28TXD000ZO2F
# smell: security
# severity: high
# description: `try`-`except`-`pass` detected, consider logging the exception
# -->
# <!-- REFACTOR-SA-0MW2SWB2A005CS2B
# smell: unknown
# severity: low
# description: Unparenthesized implicit string concatenation in collection
# -->

# <!-- REFACTOR-SA-0MUQ2OMWJ009QW4O
# smell: formatting
# severity: low
# description: Shebang should be at the beginning of the file
# -->

# <!-- REFACTOR-SA-0MUMEJSWN004746A
# smell: simplification
# severity: medium
# description: Use a single `if` statement instead of nested `if` statements
# -->
"""Audit runner – deterministic audit orchestration.

Provides two subcommands:
  issue <id>   – audit a single work item
  project      – audit the overall project

Usage:
  audit_runner.py issue <id> [--do-not-persist] [--pi-bin pi] [--run-tests] [--no-execute]
  audit_runner.py project [--pi-bin pi]

Verdicts:
  met       – acceptance criterion fully satisfied
  unmet     – acceptance criterion not satisfied
  partial   – acceptance criterion partially satisfied
  adjusted  – acceptance criterion adapted with acceptable variance
              (does not block ready-to-close, recorded in variance decisions)

Execution-dependent criteria (e.g. 'full project test suite passes'):
  by default the runner AUTO-EXECUTES the repo's actual suite on a
  full-suite cache miss (F3, SA-0MSTN5KRF0097TVP): it invokes the test
  skill (run_tests.py) to run the suite resolved by full_suite_commands
  (F2 AC4 — including vitest/npm repos like Tableau-Card-Engine),
  triaging failures per the test skill. A green executed run injects the
  TEST-SKILL GREEN RUN evidence block; a red run is fail-open (no block,
  ACs stay partial with failure evidence). Evidence is also supplied by
  the operator-attested ``--green-run`` path or, automatically, by a green
  full-suite run found READ-ONLY in the per-repo test cache
  (query_cached — see SA-0MSIU5HFI0024D7W). F4 (SA-0MSTN8CWM003AAU9)
  guarantees the audit NEVER hard-blocks solely because it cannot run tests
  (no cache, no test runner, no configured suite commands, execution
  impossible): every such case degrades to a fail-open partial verdict with
  a documented reason in the report (the old pre-flight hard gate,
  SA-0MSQ72BVV0011SRU, was removed). ``--no-execute`` /
  ``AUDIT_NO_EXECUTE=1`` opts out of auto-execution and proceeds fail-open
  partial instead. All paths are fail-closed on EVIDENCE: missing evidence
  leaves execution-dependent ACs partial (never a degraded 'met').

Persist + verify invariant:
  Unless ``--do-not-persist`` is given, the runner ALWAYS persists the
  audit report via ``persist_audit()`` and then performs a readback
  verification via ``wl audit-show --json`` to confirm the stored audit
  is retrievable.  If either step fails the runner exits non-zero.
  This is not configurable — it is an invariant of the runner.

  ``--do-not-persist`` is a dry run: the full report (``rawOutput``) is NOT
  stored, but a 'Ready to close: Yes' verdict STILL persists the audit
  freshness signal (``auditedAt`` / ``auditResult``) via the atomic
  ``wl audit-set`` path (``updatedAt = auditedAt``) so Herdr/DOWNTIME treat
  the item as freshly audited instead of re-queuing it as a stale-audit
  candidate.  A non-Yes verdict never bumps ``auditedAt`` (fail-closed).

Exit codes:
  0 – success (report printed to stdout)
  1 – Worklog / CLI / Pi failure, persistence failure, or readback
      verification failure
  2 – argument error
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import itertools
import json
import math
import os
import re
import select
import shlex
import signal
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

_SKILLS_ROOT = Path(__file__).resolve().parents[2]
_SKILLS_ROOT_STR = str(_SKILLS_ROOT)
if _SKILLS_ROOT_STR in sys.path:
    sys.path.remove(_SKILLS_ROOT_STR)
sys.path.insert(0, _SKILLS_ROOT_STR)

REPO_ROOT = _SKILLS_ROOT.parent

from audit.scripts.checkpoint_store import (
    PHASE_CHILDREN,
    PHASE_LABELS,
    PHASE_PARENT,
    PHASE_PHASE2,
    STATUS_COMPLETED,
    CheckpointStore,
    resolve_checkpoint_dir,
)
from audit.scripts.persist_audit import (
    PERSIST_CONTENT_INVALID,
    persist_audit,
    persist_audit_freshness,
)
from import_guard import guard_shared_import
from scripts.failure_notice import FailureNotice
from scripts.pi_utils import extract_pi_text, extract_pi_text_with_fallback

try:
    from shared.claim_release import should_release_assignee
    from shared.git_sandbox import git_env_for_repo, scrub_repository_overrides
    from shared.main_checkout_guard import (
        main_checkout_dev_commit_refusal,
    )
    from shared.process_semaphore import (
        DEFAULT_MAX_WORKERS,
        ENV_MAX_WORKERS,
        Semaphore,
    )
    from shared.queue import Priority, PriorityQueue
    from shared.status_lifecycle import (
        SIBLING_SCAN_ROOT as SHARED_SIBLING_SCAN_ROOT,
    )
    from shared.status_lifecycle import (
        _extract_work_item_prefix as _extract_work_item_prefix_shared,
    )
    from shared.status_lifecycle import (
        _find_worklog_dir_by_prefix as _find_worklog_dir_by_prefix_shared,
    )
    from shared.status_lifecycle import (
        _wl_error_detail,
    )
    from shared.status_lifecycle import (
        resolve_worklog_flags as shared_resolve_worklog_flags,
    )
    from shared.timing import Timer as SharedTimer
    from shared.tree_coverage import fetch_acceptance_criteria
    from shared.worktree_deps import (
        ensure_nested_node_modules_symlinks as _ensure_nested_node_modules_symlinks,
    )
except ModuleNotFoundError as _missing_shared:
    guard_shared_import(_missing_shared.name)
from test.scripts.run_tests import (
    full_suite_commands,
    group_commands,
    paced_runner,
    parse_failures,
    resolve_type_commands,
    suite_timeout_per_command,
)
from test_cache import (
    DEFAULT_TTL_SECONDS,
    FINGERPRINT_KIND_TREE,
    mirror_cache_entries,
    query_cached,
    run_cached,
)

#: No practical time bound for GREEN cached full-suite runs.
#:
#: The audit accepts GREEN cached full-suite evidence at a matching git state
#: without any time limit. Code identity is guaranteed by the git-state cache
#: key (byte-identical tree); environmental drift is caught fresh at the next
#: dev-push gate and by the `ship` release gate before anything ships
#: (SA-0MVECQUGF0064U81). This removes needless F3 re-executions for
#: re-audits, backlog audits, and audits at a HEAD that has since drifted.
#:
#: Failed (non-zero-exit) entries are NOT extended: the cache trims them to
#: the short 5-minute TTL (FAILED_RUN_TTL_SECONDS) regardless of this value,
#: so a transient infra failure is never re-served as current evidence.
AUDIT_CACHE_TTL_SECONDS = float("inf")

# ---------------------------------------------------------------------------
# Recursion guard: LIVE_REPO_GUARD_ACTIVE propagation (SA-0MUG47DYG006TV40)
# ---------------------------------------------------------------------------
LIVE_REPO_GUARD_ACTIVE_ENV = "LIVE_REPO_GUARD_ACTIVE"
"""Marker inherited from ``run_tests.py`` and ``live_repo_guard.py``.

When set, signals that an outer test-suite run owns the checkout. Nested
audits whose F3 auto-execution would re-enter the suite must stand down
rather than spawning a recursive suite run (SA-0MUG47DYG006TV40).

This env var is also threaded into child-audit subprocesses so they
inherit the guard and cannot cascade further.
"""


def _has_build_script(cwd: str) -> bool:
    """Check whether the repo root package.json defines a ``build`` script.

    A repo without a ``scripts.build`` entry (e.g. docs-only projects)
    has nothing to build: ``npm run build`` would exit 1 with
    ``Missing script: "build"`` and block the merge gate for every
    implementation. Reads the root ``package.json`` directly so the
    check works without npm.

    Malformed JSON, a non-object ``scripts`` value, or a missing file
    counts as "no build script" (fail-open — never block the merge gate
    on a broken manifest).

    Args:
        cwd: Working directory (worktree root).

    Returns:
        True if the root package.json exists and contains a non-empty
        ``scripts.build`` entry.
    """
    package_json = Path(cwd) / "package.json"
    if not package_json.exists():
        return False
    try:
        data = json.loads(package_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return False
    scripts = data.get("scripts") if isinstance(data, dict) else None
    if not isinstance(scripts, dict):
        return False
    return bool(scripts.get("build"))


def _suite_run_in_progress() -> bool:
    """Return True when an outer test-suite run owns the checkout.

    Reuses the ``LIVE_REPO_GUARD_ACTIVE`` marker set by ``run_tests.py``
    and consumed by ``live_repo_guard.py``. A nested audit sees the marker
    and stands down its F3 auto-execution to prevent unbounded recursion
    (SA-0MUG47DYG006TV40 AC1/AC2).
    """
    return bool(os.environ.get(LIVE_REPO_GUARD_ACTIVE_ENV))


# ---------------------------------------------------------------------------
# Cascade-audit demotion suppression (SA-0MUJAPC680078396)
# ---------------------------------------------------------------------------
AUDIT_CASCADE_AUDIT_ENV = "AUDIT_CASCADE_AUDIT"
"""Marker threaded into cascade-triggered child-audit subprocesses.

When set, signals that this audit was triggered as a side-effect of a
parent audit's ``--audit-children`` cascade.  The child's
``_apply_terminal_lifecycle`` suppresses demotion (restores the
original stage) when the child was already ``in_review`` or ``done``
at audit start — a parent-triggered re-audit must never silently
push completed/in-review work back into the actionable queue
(SA-0MUJAPC680078396 AC2).
"""


def _is_cascade_audit() -> bool:
    """Return True when this audit was cascade-triggered by a parent."""
    return bool(os.environ.get(AUDIT_CASCADE_AUDIT_ENV))


# ---------------------------------------------------------------------------
# Concurrency control (fan-out bounding, SA-0MSAEKOQE009TEB4)
# ---------------------------------------------------------------------------
AUDIT_SEMAPHORE_NAME = "audit"

# Host-wide ingress cap (F5, SA-0MUIUMO7T00639FL). The per-call ``audit``
# semaphore bounds concurrent *pi* subprocesses, and the test skill's ``test``
# semaphore bounds suite *commands* it spawns — but independently launched
# ``audit_runner.py issue`` processes (the 2026-09-26 incident spawned 30+)
# are bounded by neither. This ingress cap gates the whole issue pipeline in
# its own semaphore namespace so N+1 concurrent issues wait or exit cleanly.
AUDIT_HOST_SEMAPHORE_NAME = "audit-host"
AUDIT_MAX_HOST_AUDITS_ENV = "AUDIT_MAX_HOST_AUDITS"
AUDIT_MAX_HOST_AUDITS_DEFAULT = 6
AUDIT_HOST_LOCK_TIMEOUT_ENV = "AUDIT_HOST_LOCK_TIMEOUT"
AUDIT_HOST_LOCK_TIMEOUT_DEFAULT = 90.0
"""Bounded wait (seconds) for a host-wide audit ingress slot.

Default 90s matches ``AUDIT_QUEUE_TIMEOUT`` and stays inside the parent
bash-tool execution timeout (~120s): a saturated host makes the N+1th
``audit_runner.py issue`` WAIT for a slot (so a legitimate batch of audits
still completes) and exit cleanly with a clear message if none frees in time,
rather than adding another concurrent suite runner. Set ``AUDIT_HOST_LOCK_TIMEOUT=0``
to fail fast, or a larger value for longer batches.

The ingress ceiling default (6) is right-sized to the host's measured
audit-slot capacity (SA-0MUSZJRB9006ZCHE): the F7 harness
(``skill/shared/validate_fanout.py``) showed the cap was previously
(AUDIT_MAX_HOST_AUDITS=3) the *binding* constraint — peak concurrent
audit runs saturated at 3 no matter how high AUDIT_MAX_CONCURRENCY went.
Raised to 6 (2x the 3-slot local LLM proxy pool) after the F7 measurement
showed a 6-audit burst drains with a batch-attributable load delta <= 1.63
and no swap growth on the 16-core host.
"""

#: Process-wide host slot held for the duration of a ``cmd_issue`` call.
#: Nested/recursive ``cmd_issue`` calls (batch drain, child audits) are
#: re-entrant: the outer call already holds the slot for the process.
_HOST_AUDIT_SLOT: Semaphore | None = None
AUDIT_LOCK_TIMEOUT_ENV = "AUDIT_LOCK_TIMEOUT"
AUDIT_LOCK_TIMEOUT_DEFAULT = 0.0
"""Fail-fast wait (seconds) for a free audit concurrency slot.

Default is 0s: when the ceiling is saturated, the pi call fails
immediately with an ``unmet`` verdict ("Audit concurrency limit reached")
instead of blocking. The parent bash-tool execution timeout (~120s) is
shorter than any long bounded wait, so a long default wait previously
killed audits mid-wait. Operators can opt into a bounded wait via the
``AUDIT_LOCK_TIMEOUT`` environment variable.

With the priority-queue integration (SA-0MTG5RYH8005RQNM) this value
bounds each *individual* semaphore attempt inside the admission poll;
the TOTAL bounded wait for a slot (including queue time) is governed by
``AUDIT_QUEUE_TIMEOUT`` below.
"""

# ---------------------------------------------------------------------------
# Priority-queue admission (SA-0MTG5RYH8005RQNM)
# ---------------------------------------------------------------------------
AUDIT_QUEUE_NAME = "audit"
AUDIT_QUEUE_TIMEOUT_ENV = "AUDIT_QUEUE_TIMEOUT"
AUDIT_QUEUE_TIMEOUT_DEFAULT = 90.0
"""Bounded wait (seconds) for queue admission + a free concurrency slot.

Default 90s: when the ceiling is saturated, an audit launch enqueues a
ticket at its work item's priority and WAITS in the queue instead of
failing fast (SA-0MTG5RYH8005RQNM AC1/AC3). The default is kept inside
the parent bash-tool execution timeout (~120s) that killed audits
mid-wait with the old 300s default (SA-0MSGEAZMC009LHKL): a saturated
wait that exhausts the bound still reports the graceful ``unmet``
"concurrency limit reached" verdict, and the audit process never
outlives its caller. Operators whose tool wrapper tolerates longer
waits can raise ``AUDIT_QUEUE_TIMEOUT``.
"""
AUDIT_QUEUE_POLL_SECONDS = 0.05
"""Poll interval (seconds) between admission checks in the queue wait."""

# ---------------------------------------------------------------------------
# Batch drain (SA-0MTG5TP5Z008QBL5)
# ---------------------------------------------------------------------------
AUDIT_BATCH_QUEUE_NAME = "audit-batch"
"""Dedicated priority-queue name for batch-drain work items.

The batch drain dequeues WORK-ITEM ids (e.g. ``SA-XXX``) enqueued by a
producer (operator/herdr dispatch or the ``batch`` subcommand's
``_enqueue_pending_audit_items``), NOT ``audit:`` admission tickets — the
admission queue (``AUDIT_QUEUE_NAME``) and the batch queue are separate
so queued work items never collide with a live launch's admission
protocol (SA-0MTG5RYH8005RQNM).
"""
AUDIT_BATCH_MAX_ITEMS_ENV = "AUDIT_BATCH_MAX_ITEMS"
"""Environment variable for the per-window batch-drain item ceiling.

Defaults to ``AUDIT_BATCH_MAX_ITEMS_DEFAULT`` (5). Invalid values are
ignored with a warning.
"""
AUDIT_BATCH_MAX_ITEMS_DEFAULT = 5
"""Default number of queued items drained per dispatch window (AC1)."""
AUDIT_BATCH_TIMEOUT_ENV = "AUDIT_BATCH_TIMEOUT"
"""Environment variable for the batch-drain wall-clock budget (seconds).

Defaults to ``AUDIT_BATCH_TIMEOUT_DEFAULT`` (1800s / 30 min). Invalid
values are ignored with a warning.
"""
AUDIT_BATCH_TIMEOUT_DEFAULT = 1800.0
"""Default wall-clock budget (seconds) for one batch-drain window (AC3)."""
AUDIT_BATCH_MIN_QUEUE_DEPTH = 2
"""Queue-depth threshold for an explicitly requested batch drain.

When a drain has been explicitly requested (``--batch-drain`` on an
``issue`` run, or the standalone ``batch`` subcommand) and the batch
queue holds at least this many pending work items, the drain processes
multiple items within the same dispatch window. Below this threshold a
drain processes at most the single queued item (backward compatible
single-item behaviour, AC1 trigger).

This threshold is NEVER a trigger on its own: a plain ``issue <id>`` run
audits only that item (and its children) regardless of how backlogged
the shared queue is (SA-0MWY4MA1G0079P5S).
"""
AUDIT_BATCH_DISABLE_ENV = "AUDIT_BATCH_DRAIN"
"""Hard-disable env var for an explicitly requested post-audit drain.

Set to ``0`` to block a ``--batch-drain`` request (or any other explicit
drain request). This is ONLY an opt-out for an already-requested drain
— it is never a trigger, and any other value (including ``1``) does not
enable an implicit drain (SA-0MWY4MA1G0079P5S).
"""

_UNSCOPED = object()
"""Sentinel: ``_batch_drain_cycle`` was not given a project scope.

The default value of the ``scope_root`` parameter. Passing it (or omitting
``scope_root``) keeps the historical, cross-project drain used by the
explicit ``batch`` subcommand. Passing a project root string scopes the
drain to entries stamped with that root; passing ``None`` means the audited
item's owning root could not be determined, so the drain audits nothing and
reports every queued entry as a skip (SA-0MWY4MDMY004DPMT AC2/AC4).
"""

# ---------------------------------------------------------------------------
# Proxy audit lease client (LP-0MW96A9GW009KVF7, parent AC1/AC2)
# ---------------------------------------------------------------------------
# The audit skill acquires a cross-host audit-tier lease from the proxy
# (``POST /llama/local/audit/lease``, LP-0MW95FYMH006XYNK) for the lifetime
# of a run, renews it periodically, and releases it at exit. At most
# ``audit_admission.max_audits`` (default 1) audits hold a lease across ALL
# client hosts, so a second host's audit WAITS (429 ``audit-budget-saturated``
# + ``retry_after_s``) instead of competing for the one local GPU — the
# parent epic serialises audits at the shared resource, not per host.
#
# The client is fail-safe by construction (parent constraint): a proxy error
# or timeout never blocks an audit indefinitely — the acquire path waits a
# bounded number of retries, then proceeds WITHOUT a lease (legacy per-host
# behaviour preserved, documented fallback). A missing/unreachable proxy
# therefore degrades to today's single-host guards, never to a hang.
AUDIT_LEASE_ENABLED_ENV = "AUDIT_LEASE_ENABLED"
"""Env var: set to ``0`` to disable the proxy audit-lease acquisition.

The lease is best-effort and fail-safe, but a host that never wants to
participate in cross-host serialisation (e.g. an isolated CI box) can
opt out with this. Default: enabled (``1``).
"""
AUDIT_LEASE_ENABLED_DEFAULT = True
AUDIT_LEASE_ENDPOINT_PATH = "/llama/local/audit/lease"
AUDIT_LEASE_ENDPOINT_RENEW_PATH = "/llama/local/audit/lease/renew"
AUDIT_LEASE_TIMEOUT_ENV = "AUDIT_LEASE_TIMEOUT"
AUDIT_LEASE_TIMEOUT_DEFAULT = 5.0
"""Per-lease HTTP request timeout (seconds; fail-open on expiry).
"""
AUDIT_LEASE_ACQUIRE_RETRIES_ENV = "AUDIT_LEASE_ACQUIRE_RETRIES"
AUDIT_LEASE_ACQUIRE_RETRIES_DEFAULT = 3
"""Bounded acquire retries on ``audit-budget-saturated`` (AC1 wait semantics):

the second audit waits up to this many bounded retries for the running
holder to finish, honouring the proxy's ``retry_after_s`` hint between
attempts (never a tight spin).
"""
_AUDIT_LEASE_STATE: dict | None = None
"""Module-level lease state ``{session_id, lease_id, ...}`` held by the
current process's outermost ``cmd_issue`` run. ``None`` when no lease is
held. Nested/recursive ``cmd_issue`` calls (children, batch drains) see
``None`` only when the outer call failed to acquire — Python's
module-level singleton keeps the lease across phase functions without a
separate context object.
"""
_AUDIT_TS_FORMAT = "%Y-%m-%dT%H:%M:%S"
_AUDIT_TICKET_COUNTER = itertools.count()
"""Per-process monotonically increasing launch ticket counter.

The counter disambiguates multiple launches from the same process (one
audit = many phased pi calls); combined with pid + issue_id it makes
queue tickets unique host-wide.
"""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sanitize_session_id_segment(value: str) -> str:
    """Replace characters that are invalid in a session-id with underscores.

    ``--session-id`` must match ``^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$``
    (``assertValidSessionId`` in the pi core), so colons are replaced with
    underscores to keep values like ``child:SA-XXX`` valid.
    """
    return value.replace(":", "_")


def _build_session_id(issue_id: str, context: str) -> str:
    """Build a descriptive session-id for audit pi invocations.

    Format: ``audit-{issue_id}-{context}-{uuid8}`` where the UUID is the
    first 8 hex chars of ``uuid4()``.  Colons in *context* are replaced
    with underscores so the result passes ``assertValidSessionId``.

    For project-level audits where both *issue_id* and *context* are
    ``"project"``, the identifier is simplified to ``audit-project-{uuid8}``
    to avoid the redundant ``project-project`` doublet.
    """
    safe_context = _sanitize_session_id_segment(context)
    # Dedupe the "project-project" doublet for project-level audits.
    if issue_id == "project" and safe_context == "project":
        safe_context = ""
    short_uuid = uuid.uuid4().hex[:8]
    if safe_context:
        return f"audit-{issue_id}-{safe_context}-{short_uuid}"
    return f"audit-{issue_id}-{short_uuid}"


# ---------------------------------------------------------------------------
# Session retention helpers
# ---------------------------------------------------------------------------

DEFAULT_SESSION_RETENTION_DAYS = 112
"""Default number of days to retain ``audit-*`` session files before
automatic pruning (SA-0MSNYWMJJ002CIJ7)."""

ENV_SESSION_RETENTION_DAYS = "AUDIT_SESSION_RETENTION_DAYS"
"""Environment variable that overrides the default session retention
period (in days). Takes effect when no CLI ``--session-retention-days``
flag is supplied."""

ENV_PI_SESSION_DIR = "PI_CODING_AGENT_SESSION_DIR"
"""Environment variable that overrides the default Pi session directory
path. When set, session cleanup operates on this directory instead of
the default ``~/.pi/agent/sessions/``."""


def _get_pi_session_dir() -> str:
    """Return the directory where Pi stores session files.

    Honours the ``PI_CODING_AGENT_SESSION_DIR`` environment variable
    when present; falls back to ``~/.pi/agent/sessions/``.
    """
    override = os.environ.get(ENV_PI_SESSION_DIR)
    if override:
        return override
    return os.path.join(
        os.path.expanduser("~"), ".pi", "agent", "sessions"
    )


def _is_audit_session_filename(name: str) -> bool:
    """Return True when *name* is a Pi session file for an ``audit-`` session.

    Pi stores session files as ``<timestamp>_<session-id>.jsonl`` inside a
    per-working-directory subfolder of the session root.  The audit
    ``--session-id`` values begin with ``audit-`` (or ``audit`` for the
    ``audit-...`` form), so the session-id segment is the part after the
    first ``_``.  Files that are directly named ``audit-*`` (no timestamp
    prefix) are also matched.  The check is deliberately conservative: it
    only ever returns True for audit sessions, never for another skill's
    sessions.
    """
    if "_" in name:
        session_segment = name.split("_", 1)[1]
    else:
        session_segment = name
    return session_segment.startswith("audit-")


def _prune_audit_sessions(retention_days: int,
                          session_dir: str | None = None) -> tuple[int, int]:
    """Prune stale ``audit-*`` session files older than *retention_days*.

    Scans the Pi session directory (see ``_get_pi_session_dir``) recursively
    because Pi nests session files in per-working-directory subfolders.  Only
    files whose session-id segment starts with ``audit-`` (see
    ``_is_audit_session_filename``) are eligible; every other Pi session is
    left untouched.  Retained files are those modified within the last
    *retention_days* days.

    Returns ``(count_pruned, bytes_freed)`` so the caller can log the
    result.
    """
    root = session_dir if session_dir is not None else _get_pi_session_dir()
    if not os.path.isdir(root):
        return 0, 0

    now = time.time()
    cutoff = now - (retention_days * 86400)
    count = 0
    bytes_freed = 0

    try:
        for dirpath, _dirnames, filenames in os.walk(root):
            for filename in filenames:
                if not _is_audit_session_filename(filename):
                    continue
                full_path = os.path.join(dirpath, filename)
                try:
                    stat = os.stat(full_path)
                except OSError:
                    continue
                if stat.st_mtime < cutoff:
                    try:
                        os.unlink(full_path)
                        count += 1
                        bytes_freed += stat.st_size
                    except OSError:
                        pass  # best-effort; never raise
    except OSError:
        pass  # directory inaccessible — fail open

    return count, bytes_freed


def _format_bytes(n: int) -> str:
    """Return a human-readable byte-count string."""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n /= 1024
    return f"{n:.0f}TB"


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_CHILDREN_CAP = 10

#: Default cap on the number of code-quality finding rows rendered into the
#: human-readable audit report table. The report text is later passed to
#: ``wl`` on the command line; an unbounded table (e.g. when a linter mis-
#: parses non-matching files and emits hundreds of spurious findings) can
#: exceed the OS argv limit and make persistence fail with ``E2BIG``
#: (WL-0MSS55LFU00973S2). Blocking/closure logic always uses the FULL finding
#: list — this cap is display-only. Overridable via
#: ``AUDIT_MAX_FINDINGS_IN_REPORT``.
MAX_FINDINGS_IN_REPORT_DEFAULT = 50
MAX_FINDINGS_IN_REPORT_ENV = "AUDIT_MAX_FINDINGS_IN_REPORT"


def _resolve_max_findings_in_report() -> int:
    """Resolve the code-quality findings cap rendered in the audit report.

    Precedence: ``AUDIT_MAX_FINDINGS_IN_REPORT`` environment variable
    (positive integer) > :data:`MAX_FINDINGS_IN_REPORT_DEFAULT`. Invalid or
    non-positive values fall back to the default with a warning (never block
    the audit).
    """
    env_value = os.environ.get(MAX_FINDINGS_IN_REPORT_ENV)
    if env_value is None or not env_value.strip():
        return MAX_FINDINGS_IN_REPORT_DEFAULT
    try:
        parsed = int(env_value)
    except ValueError:
        print(
            f"Warning: invalid {MAX_FINDINGS_IN_REPORT_ENV} value "
            f"{env_value!r}; using the default "
            f"({MAX_FINDINGS_IN_REPORT_DEFAULT}).",
            file=sys.stderr,
        )
        return MAX_FINDINGS_IN_REPORT_DEFAULT
    if parsed < 1:
        print(
            f"Warning: {MAX_FINDINGS_IN_REPORT_ENV} must be a positive "
            f"integer, got {parsed}; using the default "
            f"({MAX_FINDINGS_IN_REPORT_DEFAULT}).",
            file=sys.stderr,
        )
        return MAX_FINDINGS_IN_REPORT_DEFAULT
    return parsed


CALL_PI_TIMEOUT = 2400
"""Default per-call timeout (seconds) for each Pi model subprocess call.

This is a generous safety net for individual Pi model calls during audit
processing. Phase 2 deep analysis runs Pi in agent mode (with file-reading
tools), which is inherently slower than bare LLM calls, so this budget is
sized from measurement rather than guessed.

**Derivation (WL-0MW32YZP7005LZ5B, measured — not guessed).** The 2026-11-05
corpus (``python3 scripts/measure_audit_performance.py --root ~/.audit_debug
--json``; 934 logs / 2,456 timing lines) for the Phase-2 family:

    context         calls   p50     p90     max    calls at the 1800 s cap
    phase2_deep      476    288    1085    3600    15
    phase2_child     454    341    1116    2071    10
    verdict_reask    211    462    1339    2372     6

The Phase-2 p90 is 1,085–1,116 s and **25 Phase-2 calls landed exactly on the
old 1,800 s ceiling** — 1,800 s was under-sized for this family, not merely a
saturation artefact. Following the repository's derivation discipline
(``ceil(p90 x safety factor 2)``, rounded), the family p90 (1,085–1,116 s) is
rounded up to the next 100 s bucket (1,200 s) and doubled:
``ceil(1200 x 2) = 2400`` s (40 min).

Re-derive on a new corpus with::

    python3 scripts/measure_audit_performance.py --root ~/.audit_debug --json
    # phase2_deep / phase2_child p90 columns -> round up to the next 100 s,
    # then x 2

The Phase-1 screening budgets (``_CHILD_SCREEN_TIMEOUT_DEFAULT`` and
``_PARENT_SCREEN_TIMEOUT_DEFAULT`` = 1080 s) and the stall-abort threshold
(``_STALL_TIMEOUT_DEFAULT`` = 600 s) are unchanged: this constant sizes
Phase-2 deep-analysis calls only.

The cumulative elapsed-time guard in ``cmd_issue`` (default
``PARENT_TIMEOUT_DEFAULT + N x PARENT_TIMEOUT_PER_CHILD``, scaled by the
number of active children — see ``_default_parent_timeout``) provides the
primary protection against the parent bash-tool execution timeout (~120s),
not this per-call timeout. The guard can be overridden via the
``--parent-timeout`` CLI flag or the ``AUDIT_PARENT_TIMEOUT`` environment
variable (see ``_resolve_parent_timeout``) for harnesses whose bash tool
allows longer runs.

If the Pi model itself takes longer than this value, something is likely
wrong (model hang, provider issue) and the timeout diagnostic should be
produced rather than blocking indefinitely.

The effective per-call timeout can be raised via the ``--timeout`` CLI flag
or the ``AUDIT_PI_TIMEOUT`` environment variable (see
``_resolve_effective_timeout``).
"""

PARENT_TIMEOUT_DEFAULT = 110
"""Base term (seconds) of the default cumulative elapsed-time guard in
``cmd_issue``.

The effective default guard scales with the number of active children:
``PARENT_TIMEOUT_DEFAULT + N x PARENT_TIMEOUT_PER_CHILD`` (see
``_default_parent_timeout``). A single-child parent gets a ~710s budget and
a 10-child parent gets ~6,110s, so multi-child audits with default settings
attempt child auto-audits instead of silently degrading to parent-only.

When the total elapsed time since the audit start marker exceeds the guard,
remaining child audits are skipped with a clear diagnostic instead of risking
a silent kill by the parent bash-tool execution timeout (~120s).

The guard can be overridden with an exact value via the ``--parent-timeout``
CLI flag or the ``AUDIT_PARENT_TIMEOUT`` environment variable (see
``_resolve_parent_timeout``) for harnesses that allow longer parent runs.
"""

PARENT_TIMEOUT_PER_CHILD = 1200
"""Per-child term (seconds) added to the parent cumulative guard.

Must be >= ``_CHILD_SCREEN_TIMEOUT_DEFAULT`` (1080 s): raising the child
budget would otherwise make the parent guard the new starvation point and
skip children that could still have completed
(SA-0MVI3608M0080QLW). Kept at 1200 s for ~10 % slack over one full screen.
"""
"""Per-child budget (seconds) added to ``PARENT_TIMEOUT_DEFAULT`` when the
default elapsed-time guard is scaled by the number of active children (see
``_default_parent_timeout``). ~10 min per child accommodates typical child
audit wall times without letting a pathological parent run hang indefinitely.
"""

AUDIT_PI_TIMEOUT_ENV = "AUDIT_PI_TIMEOUT"
"""Environment variable name for overriding the per-call Pi timeout.

When set (and ``--timeout`` is not passed), this value (seconds) is used as
the effective per-call Pi model timeout instead of ``CALL_PI_TIMEOUT``.
This lets release operators raise the audit runner's tolerance for slow
Pi model calls (e.g. ``AUDIT_PI_TIMEOUT=3600``) without changing defaults.
"""

AUDIT_CHILD_SCREEN_TIMEOUT_ENV = "AUDIT_CHILD_SCREEN_TIMEOUT"
"""Environment variable name for the child Phase-1 AC-review screen budget.

Child Phase-1 AC-review screens use a right-sized per-call budget
(``_CHILD_SCREEN_TIMEOUT_DEFAULT`` = 1080 s, derived as
``ceil(measured p95 x 2)`` — see that constant's docstring) instead of the
full Phase-2 budget (``CALL_PI_TIMEOUT`` = 2,400 s). A screen that exceeds its
budget is quarantined — the conservative ``partial`` verdict with evidence
naming the budget and phase, plus a ``child_screen_timeouts`` count in the
reliability summary — never a full 2,400 s burn and never an unqualified
judgement. Overridable via
the ``--child-screen-timeout`` CLI flag (flag wins) or this env var.
"""

_CHILD_SCREEN_TIMEOUT_DEFAULT = 1080
"""Default per-call budget (seconds) for child Phase-1 AC-review screens.

**Derivation (SA-0MVI3608M0080QLW, measured — not guessed).** On the 2026-10-21
reference run (ContextHub, 16-core host, load ~3) eleven child screens split
into six completions and five that landed exactly on the old 600 s cap:

    completions: 258, 336, 337, 394, 463, 506 s
    p95 of completions: ~506 s   (median 389 s, max 506 s)

So the old 600 s cap left only ~15 % headroom over the unconstrained p95 — any
host-load increase converted completions into timeouts, and 5 of 11 screens
(45 %) capped out. The budget is therefore derived as
``ceil(p95 x safety_factor)`` with a documented **safety factor of 2**:
``ceil(506 x 2) = 1012`` s, rounded up to **1080 s** (18 min) for a round value
with a little extra slack. That keeps ~2.1x headroom over measured p95 while
staying far below the 2,400 s Phase-2 budget, so a genuinely stalled screen
still fails fast.

Re-derivation on a new corpus::

    python3 scripts/measure_audit_performance.py --root ~/.audit_debug
    # child row, p95 column -> ceil(p95 x 2)

A capped screen is quarantinable, not silent: it degrades to ``partial`` with
evidence naming the budget and phase, and increments the run's
``child_screen_timeouts`` reliability counter
(``AUDIT_RELIABILITY_SUMMARY``), so downstream consumers can exclude it
instead of treating a timeout as a model judgement.

``PARENT_TIMEOUT_PER_CHILD`` is kept >= this budget so the parent's cumulative
guard never becomes the new starvation point.
"""

AUDIT_PARENT_SCREEN_TIMEOUT_ENV = "AUDIT_PARENT_SCREEN_TIMEOUT"
"""Environment variable name for the parent Phase-1 AC screen budget.

The parent Phase-1 AC screen is the same structural screening call as a
child screen (read the FILE SCOPE manifest, map each AC to a
met/unmet/partial/adjusted verdict), so it shares the measured right-sized
screening budget (``_PARENT_SCREEN_TIMEOUT_DEFAULT`` = 1080 s) instead of the
full 2,400 s Phase-2 budget — a parent screen that exceeds its budget is
quarantined exactly like a capped child screen (SA-0MVJ3Q662006RDJR).
Overridable via the ``--parent-screen-timeout`` CLI flag (flag wins) or this
env var.
"""

_PARENT_SCREEN_TIMEOUT_DEFAULT = 1080
"""Default per-call budget (seconds) for the parent Phase-1 AC screen.

**Derivation (SA-0MVJ3Q662006RDJR, measured — not guessed).** Right-sizing
follows the same derivation discipline as the child-screen budget
(``ceil(p95 x safety factor)`` for Phase-1 *screening* — SA-0MVI3608M0080QLW):
the parent screen is the same structural screening call as a child screen
(FILE SCOPE manifest -> per-AC verdicts), so the measured screening-class p95
(~506 s, 2026-10-21 reference run) x safety factor 2 -> 1012, rounded up to
**1080 s**.

Parent-specific corroboration on the current corpus
(``scripts/measure_audit_performance.py --root ~/.audit_debug``,
2026-10-23): 482 parent-screen calls; completions p50 224.8 s / p90 906.3 s /
p95 1232.9 s (contention-inclusive — the p95 is inflated by queue wait behind
the saturated 2-slot proxy), with **16 calls currently landing squarely on the
old 1800 s cap**. The 1080 s budget therefore covers >= 90 % of parent
completions while converting the cap-bound 16 into fast, quarantinable fails
instead of 30-minute burns.

Re-derivation on a new corpus::

    python3 scripts/measure_audit_performance.py --root ~/.audit_debug
    # parent row, completions only, p95 column -> ceil(p95 x 2)

A capped parent screen never triggers the JSON re-ask and never burns a second
call: it degrades to ``partial`` with evidence naming the budget and phase and
increments ``parent_screen_timeouts`` in ``AUDIT_RELIABILITY_SUMMARY``. It
stays far below the 2,400 s Phase-2 budget, so a genuinely stalled parent
screen still fails fast.
"""

AUDIT_STALL_TIMEOUT_ENV = "AUDIT_STALL_TIMEOUT"
"""Environment variable name for the in-process stall-abort threshold.

Any single Pi call (Phase 1 or Phase 2) that produces no output/progress
for at least this many seconds is aborted in-process inside ``_call_pi``
(``proc.kill()`` + drain) instead of waiting out the remaining per-call
budget. Default ``_STALL_TIMEOUT_DEFAULT`` = 600 s (10 min); invalid values
are ignored with a warning. The external monitored-run stale-log abort
(>= 10 min, SKILL.md) remains as a backstop.
"""

_STALL_TIMEOUT_DEFAULT = 600
"""Default in-process stall-abort threshold (seconds).

10 min is generous vs healthy Phase 1 screens (30-190 s) while still aborting
a genuinely hung call well before its 2,400 s Phase-2 budget
(LP-0MSQ32S2M001EA74 AC2).
"""


FP_SCREEN_CONTEXT = "false-positive-screen"
"""Debug-log context label for the model-judged false-positive screen.

The screen classifies ruff code-quality findings via a single batched Pi
call (SA-0MST01NPD007MYG4 / SA-0MST01O4G002VPBR). Tests assert on this
context to prove the screen is (not) invoked.
"""

FP_SCREEN_VALID_CLASSIFICATIONS = frozenset(
    {"genuine", "confident-false-positive", "uncertain"}
)
"""Valid per-finding screen classifications.

``uncertain`` is the caution-first default: a finding that is missing from
the batch response, unparseable, or degraded by a provider failure is never
classified ``confident-false-positive`` (T1 AC1/AC2).
"""

FP_CANDIDATE_ANNOTATION = "candidate false positive — producer decision required"
"""Annotation appended to uncertain-screen findings that still block.

An ``uncertain`` classification never triggers remediation; the finding
remains blocking under ``_has_phase1_blocking_issues`` and is annotated so
a producer makes the final call (SA-0MST01O4G002VPBR AC4).
"""

FP_SCREEN_FAILED_JUSTIFICATION = (
    "Screen output could not be parsed or the Pi call failed — all findings "
    "defaulted to uncertain (caution-first)."
)
"""Justification recorded when the whole screen degrades (T1 AC2)."""

FP_CHORE_ANNOTATION = FP_CANDIDATE_ANNOTATION
"""Annotation for medium/low confident-false-positive tracking chores.

The chore links the finding for a producer decision but carries NO commit
link (no config change happened — SA-0MST01PQQ009T0CI AC2).
"""

CFP_CHORE_KEY_PREFIX = "CFP-Chore-Key:"
"""Stable deduplication marker carried by candidate-false-positive chores.

Every tracking chore created for a medium/low confident-false-positive
finding carries ``CFP-Chore-Key: <linter>:<rule>:<file>:<line>`` in its
description. A later audit run searches the worklog for that marker
(``wl list`` matches title/description substrings) and REUSES the existing
chore instead of creating a duplicate, so repeated audits of unchanged code
are idempotent (SA-0MVZNECSD005XB42 AC1).
"""

_CFP_CHORE_KEY_RE = re.compile(r"CFP-Chore-Key:\s*(\S+)", re.IGNORECASE)
"""Extracts the dedup key that follows the marker in a chore description."""

CFP_CHORE_KEY_TERMINAL_STATUSES = frozenset({"completed", "deleted"})
"""Chore statuses that no longer track a finding.

A terminal chore (closed/completed/deleted) means the finding came back
without an accepted waiver, so a fresh chore is created instead of reusing
the stale one (SA-0MVZNECSD005XB42 AC1).
"""

AUDIT_VERIFICATION_CMD_MARKER = "Audit-Verification-Command:"
"""Exact linter command that reproduces the tracked finding.

Recorded on every candidate-false-positive chore so a later re-verification
sweep re-runs it verbatim instead of guessing the rule/path from a title
(SA-0MW7Z1JCE009G6J3 AC1).
"""

AUDIT_FINGERPRINT_MARKER = "Audit-Fingerprint:"
"""Content fingerprint (file hash + rule) of the tracked finding's target.

A sweep can compare this against the recomputed value to distinguish a
finding that never fired from one whose target changed since filing
(SA-0MW7Z1JCE009G6J3 AC1).
"""

# Marker embedded in a CFP chore's description when the same (rule, path)
# identity is already tracked by an open Refactor-family item
# (SA-0MWE1EAR30045VHO AC2). The chore's producer-decision purpose is
# preserved — it is never auto-suppressed or auto-closed — but the twin is
# made visible and linked.
REFACTOR_TWIN_MARKER = "Refactor-Twin:"

# Local parser for the refactor identity marker carried by Refactor-family
# items (mirrors the refactor-side ``Refactor-Finding-Key`` precedent).
_REFACTOR_FINDING_KEY_RE = re.compile(
    r"Refactor-Finding-Key:[ \t]*(\S+)", re.IGNORECASE
)

AUDIT_WAIVER_MARKER = "AUDIT-FP-WAIVER:"
"""Comment marker that records a producer-accepted false positive.

The worklog's ``auditWaiver`` column is a single-slot audit-gap waiver
object (``{reason, author, waivedAt}``) and the CLI cannot store a per-
finding list there, so a producer records an accepted finding by commenting
``AUDIT-FP-WAIVER: {"rule": ..., "file": ..., "line": ...,
"justification": ...}`` on the audited item (helper:
``$(skill_path audit)/scripts/audit_waiver.py add``). Waived findings are excluded
from chore creation and from blocking checks (SA-0MVZNECSD005XB42 AC3).
"""

FP_SCREEN_MISSING_JUSTIFICATION = (
    "Finding missing from the screen response — defaulted to uncertain "
    "(caution-first)."
)
"""Justification recorded for a finding absent from the batch response.

Never ``confident-false-positive``: a finding the model did not see cannot
be declared a confident false positive (T1 AC1).
"""

# ---------------------------------------------------------------------------
# Batched false-positive screen (SA-0MSYPAV1R000SMHK)
# ---------------------------------------------------------------------------
FP_SCREEN_BATCH_SIZE_ENV = "AUDIT_FP_SCREEN_BATCH_SIZE"
"""Environment variable for the false-positive screen batch size.

Defaults to ``FP_SCREEN_BATCH_SIZE_DEFAULT`` (500 findings per batch).
Invalid values (non-int, zero, negative) are ignored with a warning
and the default is used.
"""

FP_SCREEN_BATCH_SIZE_DEFAULT = 500
"""Default number of findings per false-positive screen batch (AC2).

Kept at 500 so a single batch fits comfortably within the OS ARG_MAX
limit (~2 MB on Linux) with the full prompt preamble and JSON encoding.
"""


AUDIT_REMEDIATION_MAX_ITERATIONS_ENV = "AUDIT_REMEDIATION_MAX_ITERATIONS"
"""Environment variable name for the config-fix iteration cap.

The remediation loop (T2/F2) applies at most this many minimal ruff config
edits per audit run. Default ``REMEDIATION_MAX_ITERATIONS_DEFAULT`` = 3;
invalid values fail closed to the default.
"""

REMEDIATION_MAX_ITERATIONS_DEFAULT = 3
"""Default cap on config-fix iterations per audit run (T2 AC5)."""

REMEDIATION_EXHAUSTED_ANNOTATION = "remediation loop exhausted"
"""Annotation for a finding still present after the iteration cap.

A confident-false-positive finding that persists after ``max_iterations``
config-fix iterations is demoted to blocking ``genuine`` with this
annotation (T2 AC5) — the audit never suppresses it silently.
"""

REMEDIATION_COMMIT_MESSAGE = "audit: remediate ruff false positives (per-file-ignores)"
"""Local (no-push) commit message for each applied config fix (T2 AC3)."""


AUDIT_GREEN_RUN_ENV = "AUDIT_GREEN_RUN"
"""Environment variable name for the operator-attested green test run.

When set (and ``--green-run`` is not passed), this value (an exact commit
sha or the alias ``HEAD``) is used as the green-run attestation. Precedence:
``--green-run`` flag > ``AUDIT_GREEN_RUN`` env var > unset (no attestation).
"""


AUDIT_NO_EXECUTE_ENV = "AUDIT_NO_EXECUTE"
"""Environment variable name for the automatic suite-execution hatch (F3).

When set to ``1`` (or ``--no-execute`` is passed), the audit does NOT
auto-execute the test suite on a full-suite cache miss — it proceeds with a
fail-open partial (execution-dependent ACs stay partial) instead of
invoking the test skill. Precedence: ``--no-execute`` flag > env var >
auto-execute on cache miss (default).
"""

AUDIT_CODE_ROOT_ENV = "AUDIT_CODE_ROOT"
"""Environment variable name for the explicit code-repository root.

When set, the git-derived audit content (merge gate, file-scope manifest,
changed files, green-run evidence, code-quality scope, Phase 2 cwd) resolves
against this repository instead of the worklog-owning project — independent
of the worklog store (LP-0MVZ6R5H8007NYLR). Precedence: ``--code-root``
flag > this env var > owning-project default. Never affects ``wl`` routing;
``--worklog-dir`` keeps governing the worklog side. Read-only: the runner
never fetches, checks out or mutates the pointed-at repository.
"""


def _resolve_code_root(flag_value: str | None) -> str | None:
    """Resolve the explicit code-repository root for this audit run.

    Precedence (LP-0MVZ6R5H8007NYLR AC1/AC2): ``--code-root`` flag >
    ``AUDIT_CODE_ROOT`` env var > owning-project default (``None`` means
    "use today's owning-project resolution"). ``None``/empty flag values
    fall through to the env var; an empty env var is treated as unset.

    Args:
        flag_value: The parsed ``--code-root`` value (or ``None``).

    Returns:
        The resolved code root string, or ``None`` when neither the flag
        nor the env var supplies one (the owning-project default applies).
    """
    if flag_value:
        return flag_value
    env_value = os.environ.get(AUDIT_CODE_ROOT_ENV)
    return env_value or None


AUDIT_STRICT_ENV = "AUDIT_STRICT"
"""Environment variable name for the audit test-failure mode.

When set to a truthy value (``1``/``true``/``yes``/``on``) the audit runs in
STRICT test-failure mode: any failing test fails the audit (today's
behaviour). Any other non-empty value (``0``/``false``/``no``/``off``) forces
PERMISSIVE mode. Unset means the default, which is PERMISSIVE
(SA-0MW0JJ36Z000AF57 AC1). Precedence: ``--strict``/``--no-strict`` flag >
this env var > permissive default.
"""

TEST_FAILURE_MODE_STRICT = "strict"
TEST_FAILURE_MODE_PERMISSIVE = "permissive"

TEST_FAILURE_MODE_SECTION = "## Test Failure Mode"
"""Report section header recording the resolved test-failure mode + evidence."""

TEST_FAILURE_MODE_PREFIX = "Test failure mode: "
"""Greppable report metadata line: ``Test failure mode: <mode> (source: <src>)``.

Persisted with the report so the freshness gate can compare mode strength
(SA-0MW0JJ36Z000AF57 AC7) and a producer can see which mode produced a
verdict without re-running the audit.
"""

#: Path-convention patterns that mark a failing test as integration/end-to-end
#: (never excusable). Anything else is unit-classified. Unclassifiable failures
#: classify as integration so the verdict fails closed (SA-0MW0JJ36Z000AF57
#: AC4). Matched case-insensitively against the POSIX-style failure path.
_INTEGRATION_PATH_PATTERNS: tuple[str, ...] = (
    "tests/integration/",
    "tests/e2e/",
    "tests/manual/",
    "_e2e",
    "integration",
)

#: Shared test-infrastructure paths whose modification makes ANY failure
#: potentially affected (a changed ``conftest.py`` or helper can break any
#: test), so permissive mode must not excuse failures (AC4).
_SHARED_TEST_INFRA_PATTERNS: tuple[str, ...] = (
    "conftest.py",
    "tests/helpers/",
    "tests/fixtures/",
    "tests/support/",
)

AUTO_GREEN_RUN_BLOCK_HEADER = "AUTO-VERIFIED GREEN RUN"
"""Header of the automatic full-suite verification block injected into prompts.

The automatic path (SA-0MSIU5HFI0024D7W) consumes a green full-suite run
from the per-repo test cache (``query_cached``) READ-ONLY — the runner never
executes the suite. The block tells the model that execution-dependent
criteria (e.g. 'full test suite passes') MAY be marked met based on that
verified cached result, while the read-only mandate otherwise remains in force.
"""

TEST_SKILL_RUN_BLOCK_HEADER = "TEST-SKILL GREEN RUN"
"""Header of the executed full-suite verification block injected into prompts.

The ``--run-tests`` path (SA-0MSJELSWS002UF60) executes the full project
test suite via the test skill's runner (``run_tests.py``) as an explicit,
operator-authorized deviation from the audit's read-only mandate, then
injects this block so the model MAY mark execution-dependent criteria met
based on the executed green run. Distinct from ``AUTO_GREEN_RUN_BLOCK_HEADER``
(read-only cache consumption) and ``GREEN-RUN ATTESTATION`` (operator
attestation).
"""

HERDR_SUITE_GREEN_RUN_BLOCK_HEADER = "HERDR SUITE GREEN RUN"
"""Header of the herdr package-suite verification block injected into prompts.

The herdr evidence path (WL-0MVHP5NTU009PA3I / SA-0MW133H3P008TNPQ) consumes
a green herdr package-suite run from the per-repo test cache READ-ONLY — the
runner never executes the herdr suite itself. The block tells the model that
an execution-dependent criterion explicitly about the **herdr package suite**
MAY be marked met based on that verified cached result, while stating
explicitly that it never satisfies a "full test suite passes" criterion
(only a ``--type full`` / ``scope: full`` entry does). Distinct from
``AUTO_GREEN_RUN_BLOCK_HEADER`` (full suite), ``TEST_SKILL_RUN_BLOCK_HEADER``
(executed full suite) and ``GREEN-RUN ATTESTATION`` (operator attestation).
"""

HERDR_SUITE_PATH_PREFIXES = ("packages/herdr/",)
"""Repository path prefixes whose changes make herdr evidence applicable.

A work item whose resolved touched files include any path under one of these
prefixes is a "herdr-touching" item: the audit consults the herdr package
suite cache entries for it (WL-0MVHP5NTU009PA3I AC1).
"""

HERDR_SUITE_TEST_TYPES = ("herdr", "group:herdr")
"""Independent cache keys under which a herdr suite run may be recorded.

``--type herdr`` records ``test_type="herdr"``; ``--group herdr`` records
``test_type="group:herdr"`` (see ``docs/dev/test-suite-baseline.md``). A
green entry under EITHER key counts as herdr evidence (item assumption).
"""

AUDIT_TEST_SKILL_RUN_TIMEOUT = 600
"""Per-command timeout (seconds) for the test-skill invocation (``--run-tests``).

The audit runner delegates full-suite execution to the test skill's runner
machinery (``skill/test/scripts/run_tests.py``) when the operator passes
``--run-tests`` and no cached green evidence exists. Each suite command
(pytest + node suite dirs) is executed with this timeout, matching the
default used by ``run_tests.py`` itself.
"""

TRIAGE_MAX_CALLS = 100
"""Hard cap on triage calls per run. Prevents runaway triage loops when
``parse_pytest_failures`` over-produces records for a single failing test
(see SA-0MUMC6LGE005UQNS)."""

AUDIT_PARENT_TIMEOUT_ENV = "AUDIT_PARENT_TIMEOUT"
"""Environment variable name for overriding the cumulative elapsed-time guard.

When set (and ``--parent-timeout`` is not passed), this value (seconds)
replaces the scaled default (``_default_parent_timeout``) as the elapsed-time
threshold for skipping remaining child audits in ``cmd_issue``. This lets
release operators extend the overall audit run budget (e.g.
``AUDIT_PARENT_TIMEOUT=3600``) without changing defaults.
"""

AUDIT_MAX_CHILD_AUDITS_ENV = "AUDIT_MAX_CHILD_AUDITS"
"""Environment variable bounding the per-run recursive child-audit cascade.

When set (a positive integer) and ``--max-child-audits`` is not passed, this
is the maximum number of child audits that a single parent ``cmd_issue`` run
may auto-trigger (SA-0MSKB6V5Q007YDHE). An invalid value is ignored with a
warning and the default cap is used.
"""

_DEFAULT_MAX_CHILD_AUDITS = 5
"""Default per-run cap on auto-triggered recursive child audits.

Bounds the wall-clock of the child cascade even when the operator explicitly
opts in with ``--audit-children``: a parent with many unaudited children can
no longer silently spawn an unbounded number of child audit subprocesses
(SA-0MSKB6V5Q007YDHE).
"""

_DEFAULT_MAX_CITATIONS_PER_AC = 5
"""Default cap on file:line evidence citations per AC in Phase 2 deep prompts.

Phase 2 deep analysis is 66% of audit model time; the dominant cost is long
evidence-JSON generation on the local model, not context size. Bounding the
number of file:line references the model may cite per criterion (default 5,
minimum 1) shortens evidence generation without changing the model or
verdict semantics (LP-0MSQ32WM5000NCB7 AC1). Prompt-level only: parsed
evidence/verdicts are never mutated.
"""

_PI_MAX_RETRIES = 2
"""Number of retries for transient provider errors in ``_call_pi``.

Providers sometimes terminate a model call with ``finish_reason: error``
(e.g., local proxy glitches) before the model emits its final output. The
audit runner treats these as transient and retries up to this many extra
times before surfacing a provider-error diagnostic. Non-provider failures
(e.g., unparseable output, timeouts) are NOT retried.
"""

_PI_RETRY_BACKOFF_SECONDS = 2.0
"""Base backoff (seconds) between provider-error retries in ``_call_pi``.

Backoff grows linearly: 1x, 2x, ... base per retry attempt. Each retry is
slot-aware (SA-0MW0LROWQ000JVTM): the concurrency slot is released before the
backoff sleep and re-acquired via the priority queue afterwards, so parallel
audits do not retry-storm a saturated proxy pool while one item backs off.
"""

#: Maximum number of characters of raw pi stream embedded in an unparseable
#: -output diagnostic. Bounds the evidence field so a huge stream never bloats
#: a report; the head keeps the session preamble/event shapes and the tail
#: keeps the terminating event (usually the informative one) for debugging.
_UNPARSEABLE_RAW_MAX_CHARS = 4000

# ---------------------------------------------------------------------------
# Per-run reliability summary (SA-0MU32TH89000YHP9, R7)
# ---------------------------------------------------------------------------

#: Stable key order for the per-run reliability summary. Operators and
#: dashboards grep this line, so the key set and order are a contract.
#: ``verdict_reasks`` counts the bounded JSON-contract re-asks
#: (SA-0MVI6VNDF001VE1S) so the re-ask rate is measurable from the log
#: instead of inferred from debug-log forensics. ``child_screen_timeouts``
#: and ``parent_screen_timeouts`` count capped Phase-1 screens that were
#: quarantined as ``partial`` (SA-0MVI3608M0080QLW, SA-0MVJ3Q662006RDJR); new
#: keys are appended so existing dashboards keep their column positions.
RELIABILITY_SUMMARY_KEYS = (
    "calls",
    "parse_ok",
    "parse_failed",
    "timeouts",
    "child_skips",
    "provider_errors",
    "concurrency_waits",
    "verdict_reasks",
    "child_screen_timeouts",
    "parent_screen_timeouts",
)
#: Machine-greppable prefix; the full line is ``<prefix> <key=value> ...``.
RELIABILITY_SUMMARY_PREFIX = "AUDIT_RELIABILITY_SUMMARY"

_rel_lock = threading.Lock()
_rel_counters: dict[str, int] = {k: 0 for k in RELIABILITY_SUMMARY_KEYS}
_rel_started_at: float | None = None
_rel_emitted = False
_rel_run_id: str | None = None
"""Per-attempt run id generated in :func:`_rel_reset` (SA-0MW0LROWQ000JVTM AC3)."""
_rel_started_at_epoch: float | None = None
"""Wall-clock start timestamp (epoch seconds) set in :func:`_rel_reset`."""


def _rel_incr(key: str, amount: int = 1) -> None:
    """Increment one reliability counter thread-safely."""
    with _rel_lock:
        _rel_counters[key] = _rel_counters.get(key, 0) + amount


def _rel_reset() -> None:
    """Reset all reliability counters, the run clock and the attempt identity."""
    global _rel_started_at, _rel_emitted, _rel_run_id, _rel_started_at_epoch
    with _rel_lock:
        for key in RELIABILITY_SUMMARY_KEYS:
            _rel_counters[key] = 0
        # Use perf_counter (not monotonic) so the summary clock never
        # interferes with the elapsed-time guard's clock (or tests that count
        # monotonic() calls).
        _rel_started_at = time.perf_counter()
        # Per-attempt identity (SA-0MW0LROWQ000JVTM AC3): a fresh run id and
        # wall-clock start each reset so a stale stored report can never be
        # mistaken for the current attempt.
        _rel_started_at_epoch = time.time()
        _rel_run_id = uuid.uuid4().hex
        _rel_emitted = False


def _rel_snapshot() -> dict[str, int]:
    """Return a thread-safe copy of the current reliability counters."""
    with _rel_lock:
        return dict(_rel_counters)


def render_reliability_summary(elapsed_seconds: float | None = None) -> str:
    """Render the single per-run reliability summary line (R7 AC1).

    The line is ``AUDIT_RELIABILITY_SUMMARY calls=<n> parse_ok=<n>
    parse_failed=<n> timeouts=<n> child_skips=<n> provider_errors=<n>
    concurrency_waits=<n> verdict_reasks=<n> child_screen_timeouts=<n>
    parent_screen_timeouts=<n> elapsed_seconds=<x> run_id=<hex>
    started_at=<epoch>`` with stable keys in
    :data:`RELIABILITY_SUMMARY_KEYS`. When *elapsed_seconds* is omitted the
    value is derived from the run start clock set by :func:`_rel_reset`.

    ``run_id`` and ``started_at`` are appended AFTER the stable key set as a
    per-attempt identity (SA-0MW0LROWQ000JVTM AC3) so an operator can always
    tell whether the numbers they are reading came from the attempt they just
    ran; existing dashboards keep their column positions.
    """
    counts = _rel_snapshot()
    parts = [f"{key}={counts.get(key, 0)}" for key in RELIABILITY_SUMMARY_KEYS]
    if elapsed_seconds is None and _rel_started_at is not None:
        elapsed_seconds = time.perf_counter() - _rel_started_at
    if elapsed_seconds is not None:
        parts.append(f"elapsed_seconds={float(elapsed_seconds):.2f}")
    if _rel_run_id is not None:
        parts.append(f"run_id={_rel_run_id}")
    if _rel_started_at_epoch is not None:
        parts.append(f"started_at={_rel_started_at_epoch:.3f}")
    return RELIABILITY_SUMMARY_PREFIX + " " + " ".join(parts)


def emit_reliability_summary(elapsed_seconds: float | None = None) -> str | None:
    """Print the per-run reliability summary exactly once (R7 AC1/AC4).

    Returns the line, or ``None`` when it was already emitted for this run.
    Safe to call from both the normal report path and an early-exit
    ``finally`` block.
    """
    global _rel_emitted
    with _rel_lock:
        if _rel_emitted:
            return None
        _rel_emitted = True
    line = render_reliability_summary(elapsed_seconds)
    print(line, file=sys.stderr)
    return line

_STATUS_RESTORE_MAX_ATTEMPTS = 3
"""Total attempts (1 initial + retries) for the terminal status restore.

The verdict-driven status transition in ``cmd_issue``'s ``finally`` block is
retried on transient ``wl`` failures so a single hiccup never leaves the work
item stuck ``in_progress`` (which breaks the release close step — see
SA-0MSAL2NQV0008HY5). The update is idempotent, so retrying after a partially
applied update is harmless.
"""

_STATUS_RESTORE_RETRY_DELAY_S = 0.5
"""Base delay (seconds) between status-restore retries; grows linearly."""

_STATUS_SETTLE_DELAY_S = 0.5
"""Bounded settle interval (seconds) before the post-write re-verification.

A concurrent ``wl sync`` (pull -> merge -> push, last-writer-wins on a stale
snapshot) can overwrite a verified restore *after* its readback succeeded.
Restore paths therefore sleep this bounded interval, re-read the persisted
lifecycle, and re-apply the identical write once when it was clobbered
(SA-0MW7Z77KI005MK0B). The interval is deliberately short: it closes the
settle window without adding measurable audit duration (restore paths only —
the happy-path 'Yes' advance is never re-read). Override with
``AUDIT_STATUS_SETTLE_DELAY`` (seconds; ``0`` disables the settle sleep for
tests).
"""

AUDIT_STATUS_SETTLE_DELAY_ENV = "AUDIT_STATUS_SETTLE_DELAY"

_STATUS_SETTLE_MAX_REAPPLIES = 1
"""Bounded re-applies of the identical terminal write after a settle clobber.

One extra write is enough to recover from a single lost update (the observed
race) while keeping the retry budget finite (SA-0MW7Z77KI005MK0B). A restore
that still cannot be verified is reported loudly and exits non-zero — never a
silent success.
"""


def _resolve_settle_delay() -> float:
    """Resolve the settle-window delay, honouring ``AUDIT_STATUS_SETTLE_DELAY``.

    Invalid or negative values fall back to :data:`_STATUS_SETTLE_DELAY_S`
    with a warning (never blocks an audit). ``0`` is a valid value that
disables the settle sleep (used by deterministic race tests).
    """
    raw = os.environ.get(AUDIT_STATUS_SETTLE_DELAY_ENV)
    if raw is None or not raw.strip():
        return _STATUS_SETTLE_DELAY_S
    try:
        value = float(raw)
    except ValueError:
        print(
            f"Warning: invalid {AUDIT_STATUS_SETTLE_DELAY_ENV} value "
            f"{raw!r}; using default {_STATUS_SETTLE_DELAY_S}",
            file=sys.stderr,
        )
        return _STATUS_SETTLE_DELAY_S
    if value < 0:
        print(
            f"Warning: {AUDIT_STATUS_SETTLE_DELAY_ENV} must be >= 0, got "
            f"{value}; using default {_STATUS_SETTLE_DELAY_S}",
            file=sys.stderr,
        )
        return _STATUS_SETTLE_DELAY_S
    return value

_SCANNING_BLOCK = (
    "SCANNING — When you need to look something up, use the bounded helpers:\n"
    "- Worklog lookups: `wl list <term> --json` for substring matching, `wl show <id> --json` for exact/unique-ID resolution (never `grep -r` over .worklog/).\n"
    "- Code search: `python3 skill/audit/scripts/scan.py search-code <pattern> --path <dir> --type py` (bounded rg with prunes).\n"
    "- File listing: `python3 skill/audit/scripts/scan.py list-files --path <dir> --type py`.\n"
    "- NEVER run unbounded recursive grep over the repo root or .worklog/ (e.g. `grep -r ... .` or `grep -r ... .worklog/`).\n\n"
)
"""Canonical bounded-scanning guidance injected into every audit prompt.

The single SCANNING block reused by ALL phases (SA-0MSL1Z6M7002EDS0):
Phase 1 parent + child AC reviews and Phase 2 parent deep / child deep /
batch prompts all interpolate this one constant so the guidance can never
drift between sites (previously three inline copies had already diverged).
It is the fuller version with the ``list-files`` bullet and the
single-file ``.worklog`` grep note; the model reads only in-scope files and
uses the bounded ``scan.py`` helpers instead of unbounded repository
exploration (P7 / Phase 2 performance pattern).

Worklog lookups use the **native wl CLI only** (SA-0MSOMINF8007K9S4):
``wl list <term> --json`` for case-insensitive substring matching over
id/title/description, and tolerant ``wl show <id> --json`` for
exact/unique-ID resolution (exact-first, unique substring fallback). The
former interim ``scan.py find-workitem`` wrapper is retired, and ``wl search``
(full-text/FTS, token-prefix based) is NOT a substring matcher and must not
be presented as one.
"""

_PHASE2_MAX_RETRIES = 1
"""Provider-error retry cap for long agent-mode Phase 2 calls.

Phase 2 deep analysis (``phase2_deep`` / ``phase2_child``) runs Pi in agent
mode with file-reading tools, so each call is long. A provider error late in
such a call must not restart the entire call multiple times (worst case
~3 x 1800s before this change); retrying at most once bounds the cost while
still giving transient provider glitches a chance to recover. Short Phase 1
bare calls keep ``_PI_MAX_RETRIES`` (2).
"""

AUDIT_PARALLELISM_ENV = "AUDIT_PARALLELISM"
"""Environment variable controlling child deep-analysis concurrency.

When set (an integer >= 1), this is the maximum number of independent child
``phase2_child:<i>`` Pi calls that may run concurrently inside
``_run_phase2_deep_analysis``. The parent deep-analysis call always runs
first and is never parallelized. Setting this to 1 restores the historical
strictly-sequential behavior. Invalid values are ignored with a warning.
"""

AUDIT_PHASE2_PARALLELISM_ENV_LEGACY = "AUDIT_PHASE2_PARALLELISM"
"""Legacy name for ``AUDIT_PARALLELISM_ENV`` — kept for backward compatibility.

When ``AUDIT_PARALLELISM`` is not set, the runner falls back to this legacy
name so existing scripts and automation are not broken."""

_PARALLELISM_DEFAULT = 2
"""Default bounded concurrency cap for child deep-analysis calls.

Chosen conservatively so the local model proxy is not overwhelmed while
still collapsing the N-sequential-calls wall-clock to N/cap. Operators can
override via ``AUDIT_PARALLELISM``.
"""

AUDIT_PROXY_BASE_URL_ENV = "AUDIT_PROXY_BASE_URL"
"""Environment variable name for the llm-manager proxy base URL.

The runner queries ``GET <base>/admin/mode`` at start to detect the proxy's
operating mode (fast/cheap) and serialize parallelism when cheap
(SA-0MSN04X2S006ONH0). Defaults to ``AUDIT_PROXY_BASE_URL_DEFAULT``.
"""

AUDIT_PROXY_BASE_URL_DEFAULT = "http://192.168.0.199:8000"
"""Default llm-manager proxy base URL (matches pi ``models.json`` "Local Proxy").

Overridable via ``AUDIT_PROXY_BASE_URL`` if the proxy address changes — no
code change required.
"""

AUDIT_PROXY_MODE_TIMEOUT = 3.0
"""Short timeout (seconds) for the proxy-mode query (fail-open).

The mode query is best-effort: a timeout/unreachable proxy must never block
or fail the audit, so the wait is capped at ~3 s.
"""

AUDIT_SLOT_STATUS_PATH = "/llama/local/status"
"""Path of the proxy slot-status endpoint (appended to the proxy base URL).

Single source of truth for the endpoint path so the slot-status default and
any derived URL stay in sync (SA-0MUV2UBMT008OE2E).
"""

AUDIT_SLOT_STATUS_URL_ENV = "AUDIT_SLOT_STATUS_URL"
"""Environment variable name for the local proxy slot-status endpoint.

The runner queries this endpoint to derive the dynamic child-call
concurrency ceiling (LP-0MSQ32S2M001EA74 AC3). When set, it is used verbatim
(highest precedence); otherwise the endpoint is derived from the proxy base
URL (``AUDIT_PROXY_BASE_URL`` → ``AUDIT_PROXY_BASE_URL_DEFAULT``) plus
``AUDIT_SLOT_STATUS_PATH`` so it can never diverge from the proxy-mode host
(SA-0MUV2UBMT008OE2E).
"""

AUDIT_SLOT_STATUS_URL_DEFAULT = AUDIT_PROXY_BASE_URL_DEFAULT.rstrip("/") + AUDIT_SLOT_STATUS_PATH
"""Default local proxy slot-status endpoint (``<proxy base>/llama/local/status``).

Derived from ``AUDIT_PROXY_BASE_URL_DEFAULT`` so the slot-status host can
never diverge from the proxy-mode host (SA-0MUV2UBMT008OE2E). Reports
``available_slots``/``total_slots`` from llama-server ``/slots`` with
fail-open to ``session_slot_pool_size`` when no model is loaded
(LP-0MSI06HPB0043MV1).
"""

AUDIT_SLOT_STATUS_TIMEOUT = 1.0
"""Short timeout (seconds) for the slot-status query (fail-open).

The dynamic ceiling must never block or fail the audit when the endpoint
is unavailable — a 1 s timeout keeps the best-effort query cheap.
"""

AUDIT_MAX_CHILD_CONCURRENCY_ENV = "AUDIT_MAX_CHILD_CONCURRENCY"
"""Environment variable name for the max child-call concurrency cap.

Caps the dynamic slot-aware ceiling (LP-0MSQ32S2M001EA74 AC3). Defaults to
``_resolve_parallelism()`` (``AUDIT_PARALLELISM`` env or 2),
preserving the existing static knob as the floor/fallback.
"""


AUDIT_FRESHNESS_BUFFER_SECONDS = 60
"""Freshness buffer (seconds) for the recent-audit gate.

When the audit's ``auditedAt`` timestamp is more recent than the work item's
``updatedAt`` timestamp plus this buffer, the audit is considered fresh and
the runner skips the full audit pipeline. This time gate remains as a floor
for audits that carry no content fingerprint (SA-0MSKB6US1009CNHT); audits
with a fingerprint are gated on content match instead (see
``_check_audit_freshness``).
"""

AUDIT_CONTENT_FINGERPRINT_PREFIXES = {
    2: "Audit content fingerprint (v2): ",
    3: "Audit content fingerprint (v3): ",
}
"""Report-marker prefix for each accepted content-fingerprint schema.

The content fingerprint is computed from the work item's OWN data only — a
sha256 over the canonical payload (schema 2: ``{"schema": 2, "title_hash",
"description_hash"}``; schema 3 additionally carries the ordered
``acceptance_criteria`` rows ``{id, position, text, status}``), with **zero
 git invocations** (SA-0MVIDI8E00063OOP, superseding the per-touched-path
formula of SA-0MSPZDALB000S18P). The description already contains the
acceptance criteria and the Key Files section, so those are covered by
``description_hash`` in both schemas; comments and repository state never
contribute. The line is embedded in the persisted report so a re-audit of an
unchanged item can skip the pipeline in seconds instead of re-running it
(SA-0MSKB6US1009CNHT).

The ``(v<schema>)`` version marker lets ``_extract_content_fingerprint``
distinguish the declared formula from the unversioned legacy lines written by
earlier formulas, whose fingerprints cannot be recomputed. Legacy lines are
ignored (→ ``None``) so those reports fall through to the existing time-gate
floor instead of triggering a silent mass re-audit wave.

During the schema-2 → schema-3 transition (SA-0MX1TWA02003XA6F) both
schemas are accepted: a stored audit declaring either is validated with that
schema's formula, and ContextHub's ``python3 -c`` probe consumes the
JSON-serialisable forms (``sorted(_AUDIT_CONTENT_FINGERPRINT_SCHEMAS)`` and
this dict) so neither repository's release order can wedge the other's gates.
"""

#: Accepted content-fingerprint schemas (SA-0MX1TWA02003XA6F): a stored
#: audit declaring either schema is validated with that schema's formula; any
#: other declaration is rejected. ``sorted(...)`` is the JSON-serialisable
#: form the ``python3 -c`` probe prints.
_AUDIT_CONTENT_FINGERPRINT_SCHEMAS = frozenset({2, 3})

#: Newest accepted schema — the default a fresh audit declares (kept as a
#: single resolvable attribute so ContextHub's ``python3 -c`` probe keeps
#: resolving it unchanged).
_AUDIT_CONTENT_FINGERPRINT_SCHEMA = 3

#: Prefix of the marker a fresh audit report declares today. Tracks the
#: newest accepted schema so the emitted ``(v<schema>)`` line always matches
#: the digest formula the runner computed at persist time.
AUDIT_CONTENT_FINGERPRINT_PREFIX = AUDIT_CONTENT_FINGERPRINT_PREFIXES[
    _AUDIT_CONTENT_FINGERPRINT_SCHEMA
]

#: Marker prefix used to separate commit headers from file names in
#: ``git log --name-only`` output (SA-0MSPZDALB000S18P).
_TOUCHED_FILES_COMMIT_MARKER = "__WL_COMMIT__"

#: Regex matching a candidate 7-40 char hex commit sha (mirrors the merge
#: gate's reference extraction in ``_resolve_item_integration_evidence``).
#:
#: Decimal-point adjacency is excluded so that numeric literals whose digits
#: happen to be hex-compatible (e.g. ``0.23290948243196963`` in a test-failure
#: message) are not mined as phantom commit shas (SA-0MTECRNGR000VKLV). The
#: lookbehind drops the fractional part of a decimal (``0.<digits>``); the
#: lookahead drops the integer part of a decimal (``<digits>.<digits>``)
#: while still matching a sha that merely ends a sentence (``commit <sha>.``).
_COMMIT_SHA_RE = re.compile(r"(?<!\.)\b[0-9a-f]{7,40}\b(?!\.\d)", re.IGNORECASE)

AUDIT_PERSIST_WRITE_TOLERANCE_SECONDS = 30
"""Tolerance (seconds) for treating an audit as fresh despite a stale check.

Persisting an audit bumps the work item's ``updatedAt`` (``wl audit-set`` +
``wl update --audit-text`` + the verdict-driven status transition), so
``auditedAt`` is always a fraction of a second to a few seconds BEFORE the
final ``updatedAt``. The plain freshness gate (``auditedAt > updatedAt +
buffer``) can therefore never hold for a just-persisted audit, which made the
parent runner re-trigger child audits forever. When the child's ``updatedAt``
is at-or-slightly-after the audit's ``auditedAt`` within this tolerance, the
update is the audit's own persistence write and the audit is trusted instead
of being flagged stale (SA-0MSI3XH34001LLU4).
"""

# Verdict constants
VERDICT_MET = "met"
VERDICT_UNMET = "unmet"
VERDICT_PARTIAL = "partial"
VERDICT_ADJUSTED = "adjusted"
VERDICT_WARNING = "warning"  # zero-AC sentinel / extraction failure (SA-0MSRLLQ0V008EW3J)
_ACCEPTABLE_VERDICTS = {VERDICT_MET, VERDICT_ADJUSTED}

# Child-assessment reason codes (SA-0MVAWFYZE0040SQ3 AC3): machine-parseable
# diagnostics that distinguish an unserviced-in-main-slot child from a
# genuine not-ready child.
REASON_UNSERVICED_IN_MAIN_SLOT = "unserviced_in_main_slot"
REASON_NOT_ASSESSED = "not_assessed"


def _normalize_verdict(verdict: str | None) -> str:
    """Normalize a model-provided verdict to the runner vocabulary.

    The audit prompts request verdicts from {met, unmet, partial, adjusted},
    but models occasionally use synonyms (e.g. "pass" for "met"). Without
    normalization a satisfied criterion blocks closure
    (SA-0MSDOU2SV006J91X). Known synonyms are mapped to the canonical
    verdict; unknown values pass through unchanged so the caller's strict
    acceptable-verdict check still flags them for review.
    """
    v = (verdict or "").strip().lower()
    synonyms = {
        "pass": VERDICT_MET,
        "passed": VERDICT_MET,
        "ok": VERDICT_MET,
        "satisfied": VERDICT_MET,
        "fail": VERDICT_UNMET,
        "failed": VERDICT_UNMET,
        "not met": VERDICT_UNMET,
        "not-met": VERDICT_UNMET,
    }
    return synonyms.get(v, v)

# ---------------------------------------------------------------------------
# Closing-sentence constants (AC1–3)
# ---------------------------------------------------------------------------
_CLOSING_READY = (
    "Audit passed. The item is ready for release."
)
_CLOSING_NOT_READY = (
    "Work item is not ready to close (see above), "
    "would you like me to address the gaps in the audit?"
)

# Model constants
DEFAULT_MODEL = "Local Proxy/plan"
DEFAULT_MODEL_SOURCE = "local"
MODEL_SOURCES = frozenset({"remote", "local"})

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------
Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_closing_sentence(report: str) -> str:
    """Determine the closing sentence based on the ready-to-close verdict.

    Parses the first ``Ready to close:`` line in *report* and returns the
    appropriate closing sentence. Defaults to *not ready* when the line is
    not found or the verdict is not ``Yes``.

    This function also handles reports that have been wrapped by a
    ``FailureNotice`` (where the first line is ``═══`` rather than
    ``Ready to close:``).
    """
    for line in report.splitlines():
        stripped = line.strip()
        if stripped.startswith("Ready to close:"):
            verdict = stripped.split(":", 1)[1].strip()
            if verdict.lower() == "yes":
                return _CLOSING_READY
            break
    return _CLOSING_NOT_READY


def _parse_ready_to_close(report: str) -> str | None:
    """Parse the ``Ready to close:`` verdict from an audit report.

    Returns ``"yes"`` or ``"no"`` when a verdict line is found, ``None``
    when the report has no parseable verdict (failure/unparseable output).
    Also handles reports wrapped by a ``FailureNotice`` (where the first
    line is ``═══`` rather than ``Ready to close:``).
    """
    for line in report.splitlines():
        stripped = line.strip()
        if stripped.startswith("Ready to close:"):
            verdict = stripped.split(":", 1)[1].strip()
            if verdict.lower() == "yes":
                return "yes"
            return "no"
    return None


# Diagnostic evidence strings produced by the audit runner's infrastructure-
# failure fallback blocks (SA-0MSG9SLGI002OF7V). When any AC verdict carries
# one of these markers, the audit verdict cannot be trusted as an explicit
# model assessment — the run degraded to diagnostic 'partial' fallbacks.
_INFRA_FALLBACK_MARKERS = (
    "Pi model output could not be parsed",
    "Pi provider error",
    "Audit concurrency limit reached",
    "timed out \u2014 manual review required",
)

# Marker → cause-token mapping used to classify an infrastructure-fallback
# run as transient (WL-0MW2F2T1I001ZNH7 AC2). Order mirrors
# ``_INFRA_FALLBACK_MARKERS``; the cause tokens are the machine-readable
# vocabulary the report's ``Audit classification: transient
# (verdict_assembly_failure: <cause>)`` line and the release audit gate
# share, kept in parity with the gate's recognition patterns.
_INFRA_FALLBACK_CAUSES = (
    ("Pi model output could not be parsed", "unparseable_output"),
    ("Pi provider error", "provider_error"),
    ("Audit concurrency limit reached", "concurrency_cap"),
    ("timed out \u2014 manual review required", "timeout"),
)


def _classify_infra_fallback(ac_results: list[dict],
                             child_results: list[dict]) -> str | None:
    """Return the transient cause token for the first infra-fallback marker
    found across parent/child AC evidence, or ``None`` for a clean run.

    When any AC verdict came from an infrastructure fallback (Phase-2
    timeout, provider error, unparseable output, concurrency cap), the run's
    verdicts are not genuine model assessments and the assembled report must
    carry the machine-readable transient classification
    (WL-0MW2F2T1I001ZNH7 AC2).
    """
    for r in ac_results:
        evidence = _evidence_text(r.get("evidence"))
        for marker, cause in _INFRA_FALLBACK_CAUSES:
            if marker in evidence:
                return cause
    for cr in child_results:
        for r in cr.get("ac_results", []):
            evidence = _evidence_text(r.get("evidence"))
            for marker, cause in _INFRA_FALLBACK_CAUSES:
                if marker in evidence:
                    return cause
    return None


def _evidence_text(value) -> str:
    """Render an evidence value as text, whatever its type.

    Phase 2 models occasionally emit ``evidence`` as a structured JSON
    object (e.g. ``{"file": ..., "line": ..., "note": ...}``) instead of
    the ``path/file:line`` string the prompt requests. Every evidence
    consumer must tolerate that: dicts/lists are json-serialized (so file
    references inside remain regex-salvageable) and any other non-string
    scalar is str()-ed — nothing may reach ``re.finditer`` or a substring
    check as a non-string (SA-0MSKM2LSP006L0K8).
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _evidence_has_infra_failure_markers(ac_results: list[dict],
                                        child_results: list[dict]) -> bool:
    """Return True when any parent/child AC evidence carries an infra-failure marker.

    Backstop for the ``ac_fallback_used`` flag: if a future fallback site
    forgets to set the flag, the diagnostic evidence it writes still carries
    a recognizable marker (e.g. ``Pi model output could not be parsed``,
    ``Pi provider error``, ``Audit concurrency limit reached``, ``timed out
    \u2014 manual review required``), so a "No" verdict produced solely from
    infrastructure failure is still restored rather than demoted.
    """
    for r in ac_results:
        evidence = _evidence_text(r.get("evidence"))
        if any(marker in evidence for marker in _INFRA_FALLBACK_MARKERS):
            return True
    for cr in child_results:
        for r in cr.get("ac_results", []):
            evidence = _evidence_text(r.get("evidence"))
            if any(marker in evidence for marker in _INFRA_FALLBACK_MARKERS):
                return True
    return False


def _default_runner(cmd: Sequence[str],
                    **kwargs: object) -> subprocess.CompletedProcess:
    # ``**kwargs`` (notably ``cwd=``) is forwarded so a caller that pins the
    # subprocess cwd — the linter runner's ``_invoke_pinned`` — is honoured
    # instead of silently falling back to the inherited launch directory.
    # Without this, a cross-repo audit launched from the worklog owner ran
    # ruff in the launch checkout and fabricated ``E902`` ghost findings
    # (SA-0MWVZYS4S0006OCN AC3; the pin added by SA-0MWQZGQVH003JWG1 was
    # defeated by a runner that dropped ``cwd``).
    return subprocess.run(
        cmd, check=False, text=True, capture_output=True, **kwargs,
    )


def _cwd_aware_runner(git_root: Path,
                      base_runner: Runner | None = None) -> Runner:
    """Wrap *base_runner* so git commands resolve against *git_root*.

    When *git_root* equals the launch cwd's project root
    (``TARGET_PROJECT_ROOT``) — an owning-project or worktree launch — the
    base runner is returned unchanged (commands pass through byte-identical;
    zero regression for the standard path). When they differ (a non-owning
    launch whose ownership was resolved from the worklog), every ``git``
    command gets ``git -C <git_root>`` prepended so file-scope manifests,
    HEAD shas, working-tree hashes, and green-run evidence resolve against
    the owning project's repository — never the launch cwd's
    (SA-0MSLLGDW00098UCC).
    """
    base = base_runner if base_runner is not None else _default_runner
    launch_root = TARGET_PROJECT_ROOT.resolve()
    git_root = git_root.resolve()
    if git_root == launch_root:
        return base

    def _run(cmd: Sequence[str],
             **kwargs: object) -> subprocess.CompletedProcess:
        if cmd and cmd[0] == "git":
            cmd = ["git", "-C", str(git_root)] + list(cmd[1:])
        # Forward ``cwd=``/other kwargs so the linter's pinned-cwd invocation
        # (``_invoke_pinned``) reaches the base runner instead of being
        # dropped here (SA-0MWVZYS4S0006OCN AC3).
        return base(cmd, **kwargs)

    return _run


def _extract_work_item_prefix(cmd: Sequence[str]) -> str | None:
    """Extract the work-item id prefix (e.g. ``OSL``) from a wl command.

    Thin wrapper over the shared implementation in
    ``skill.shared.status_lifecycle`` (SA-0MSG57UNY009DE51).
    """
    return _extract_work_item_prefix_shared(cmd)


def _find_worklog_dir_by_prefix(prefix: str) -> Path | None:
    """Find the ``.worklog`` dir of a sibling project with matching config prefix.

    Thin wrapper over the shared implementation in
    ``skill.shared.status_lifecycle`` (SA-0MSG57UNY009DE51).
    """
    return _find_worklog_dir_by_prefix_shared(prefix)


def _resolve_worklog_flags(cmd: Sequence[str],
                           explicit_dir: str | None = None) -> list[str]:
    """Resolve ``--worklog-dir`` flags for a wl command.

    Thin wrapper over the shared :func:`resolve_worklog_flags` in
    ``skill.shared.status_lifecycle`` (SA-0MSG57UNY009DE51). Resolution
    order (unchanged): explicit dir > prefix-to-sibling scan > cwd-chain
    fallback > no flag.
    """
    return shared_resolve_worklog_flags(cmd, explicit_dir=explicit_dir)


def _run_wl(runner: Runner, cmd: Sequence[str],
            worklog_dir: str | None = None) -> dict:
    """Run a ``wl`` command via the injectable *runner* and return parsed JSON.

    Injects ``--worklog-dir`` flags (resolved per :func:`_resolve_worklog_flags`)
    so the command targets the correct worklog store regardless of the caller's
    cwd. ``worklog_dir`` is an explicit override (highest precedence).
    """
    full_cmd = list(cmd)
    if full_cmd and full_cmd[0] == "wl":
        full_cmd[1:1] = _resolve_worklog_flags(full_cmd, explicit_dir=worklog_dir)
    proc = runner(full_cmd)
    if proc.returncode != 0:
        raise RuntimeError(
            f"wl command failed ({' '.join(full_cmd)}): {_wl_error_detail(proc)}"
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


def _run_wl_projected(runner: Runner, cmd: Sequence[str], jq_expr: str,
                      worklog_dir: str | None = None):
    """Run a ``wl`` command piped through ``jq`` and return the projection.

    Injects ``--worklog-dir`` flags exactly like :func:`_run_wl`, then pipes
    the full output through ``jq <jq_expr>``. The OS pipe between ``wl`` and
    ``jq`` is unbounded, so only the small projection crosses into the
    process buffer — large dumps (e.g. ``wl list --status completed`` at
    4.9 MB) never enter memory (SA-0MSLVQMKF000ESPZ).

    Returns the parsed projection (typically an int or small dict).
    """
    full_cmd = list(cmd)
    if full_cmd and full_cmd[0] == "wl":
        full_cmd[1:1] = _resolve_worklog_flags(full_cmd, explicit_dir=worklog_dir)
    shell_cmd = " ".join(shlex.quote(part) for part in full_cmd)
    shell_cmd += f" | jq -c {shlex.quote(jq_expr)}"
    proc = runner(["bash", "-c", shell_cmd])
    if proc.returncode != 0:
        raise RuntimeError(
            f"wl command failed ({shell_cmd}): {_wl_error_detail(proc)}"
        )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from wl projection: {exc}") from exc


def _detect_project_root() -> Path:
    """Detect the project root directory.

    Tries ``git rev-parse --show-toplevel`` first. If that fails
    (not a git repo, git not available, etc.), falls back to
    ``Path.cwd()``.
    """
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
        return Path(proc.stdout.strip())
    except (subprocess.CalledProcessError, OSError):
        return Path.cwd()


TARGET_PROJECT_ROOT: Path = _detect_project_root()
"""Project root targeted by the audit runner.

Defaults to the git root (or ``Path.cwd()`` as fallback) at import time.
This may differ from ``REPO_ROOT`` when the audit runner's framework
repository is not the working directory. Retained as the **cwd-derived
fallback** for residual consumers: the per-audit target root published in
``_ACTIVE_AUDIT_ROOT`` (see below) takes precedence during a run
(SA-0MULGDABC001T11L).
"""


_ACTIVE_EXECUTION_WORKTREE: dict | None = None
"""Cleanup context for the in-flight F3 execution worktree
(SA-0MWZAUB14008EOZQ).

Set by ``_phase_gate`` as soon as the execution worktree is created (even a
worktree whose pre-flight validation fails is retained), and cleared by
``cmd_issue``'s finally. The SIGTERM/SIGINT abort handler — which skips
``finally`` blocks because it re-raises the signal — and the residual
registration sweep read it so an interrupted or crashed run never leaks an
``audit-exec-*`` worktree. Holds ``host_root`` (str), ``runner``, ``path``
(str, may be empty when creation failed) and ``issue_id``.
"""

_ACTIVE_AUDIT_ROOT: Path | None = None
"""Per-audit target project root, published for deep helpers.

Resolved once in ``_phase_gate`` (SA-0MULGDABC001T11L) as the worklog-derived
owning root (or the launch cwd when it is the same git repository — the
own-project or worktree checkout) and stored on
``_AuditContext.per_audit_project_root``. Deep Phase 1/2 helpers reached
without an ``_AuditContext`` read it from here so a foreign-cwd launch still
targets the audited project. ``None`` outside a run, where the cwd-derived
``TARGET_PROJECT_ROOT`` remains the fallback. Reset by ``cmd_issue`` when the
run completes so it never leaks across audits.
"""

# ------------------------------------------------------------------
# Abort-recovery state file (SA-0MTRH8C5O005URGR).
# When the audit runner claims a work item as in_progress, it writes
# the pre-audit state to a temporary file.  If the process is killed
# (SIGKILL / OOM / host reboot) Python cannot catch the signal so the
# try/finally block never runs.  The parent process (check-audit-gate.js
# / run-release) checks for leftover state files after the child exits
# and restores the original status when it finds one.
# ------------------------------------------------------------------
_AUDIT_STATE_FILE_ENV = "AUDIT_ABSTATE_FILE"
"""Optional directory for the abort-recovery state file.

When set, the state file is written to this directory (the audit
runner's worktree root or a temp directory).  When unset the state
file is written to a temporary file in the system temp directory.
"""


def _audit_target_root(project_root: Path | None = None) -> Path:
    """Resolve the target project root for a residual consumer.

    Returns *project_root* when supplied, else the active per-audit root
    published by ``_phase_gate``, else the cwd-derived
    ``TARGET_PROJECT_ROOT`` (launch-root fallback retained for direct unit
    callers and the existing test suite).
    """
    return project_root or _ACTIVE_AUDIT_ROOT or TARGET_PROJECT_ROOT


def _scope_validation_root(owning_root: Path | None) -> Path | None:
    """Root a FILE SCOPE manifest is validated against.

    The manifest is *built* from the per-audit target root — the code root
    when ``--code-root`` / ``AUDIT_CODE_ROOT`` is set (LP-0MVZ6R5H8007NYLR) —
    so validation must use the same root (SA-0MWO59IMN000RUHM). Validating
    against the worklog owning root made every genuine cross-repo audit abort
    with an ``Audit scope error`` and persist an AC-less report, because a
    manifest built from the code repository can never contain the worklog
    project's distinctive top-level entries.

    Returns the published per-audit root during a run; outside a run
    (``_ACTIVE_AUDIT_ROOT`` unset) it returns *owning_root* unchanged so a
    same-repo audit — and every direct/unit caller — behaves exactly as
    before.
    """
    if _ACTIVE_AUDIT_ROOT is not None:
        return Path(_ACTIVE_AUDIT_ROOT)
    return owning_root


# ------------------------------------------------------------------
# Abort-recovery helpers (SA-0MTRH8C5O005URGR).
# ------------------------------------------------------------------

def _write_audit_state_file(issue_id: str, original_status: str,
                            original_stage: str,
                            worklog_dir: str | None = None) -> str:
    """Write the abort-recovery state file and return its path.

    Writes a JSON file containing the pre-audit state so that a parent
    process can restore the work item if the audit runner is killed
    (SIGKILL, OOM, host reboot).

    Returns the path to the state file (always set even on write failure).
    """
    state = {
        "issue_id": issue_id,
        "original_status": original_status,
        "original_stage": original_stage,
    }
    state_path = _resolve_state_path(issue_id, worklog_dir=worklog_dir)
    try:
        with open(state_path, "w") as f:
            json.dump(state, f)
    except OSError:
        pass  # best-effort; the caller still records the path
    return state_path


def _resolve_state_path(issue_id: str,
                        worklog_dir: str | None = None) -> str:
    """Resolve the file path for the abort-recovery state file."""
    env_dir = os.environ.get(_AUDIT_STATE_FILE_ENV)
    if env_dir:
        return os.path.join(env_dir, f".audit_state_{issue_id}.json")
    # Default: use a temp directory path based on the issue id.
    # When worklog_dir is available, place it there for easy cleanup by
    # the parent process; otherwise fall back to the system temp dir.
    base = worklog_dir or "/tmp"
    return os.path.join(base, f".audit_state_{issue_id}.json")


def _remove_audit_state_file(state_path: str) -> None:
    """Remove the abort-recovery state file (best-effort)."""
    try:
        os.remove(state_path)
    except OSError:
        pass


def _restore_work_item_status(issue_id: str, original_status: str,
                              original_stage: str,
                              worklog_dir: str | None = None) -> int:
    """Restore a work item to its pre-audit status/stage.

    Called by signal handlers when the process is interrupted.  This is a
    lightweight version of ``_apply_terminal_lifecycle`` that does not
    depend on the ``_AuditContext`` — it directly invokes ``wl update``
    to restore the captured state.

    Returns 0 on success, non-zero on failure.
    """
    safe_status, safe_stage = _coerce_valid_status_stage(
        original_status, original_stage,
    )
    try:
        # Signal-path durable write: the StatusLifecycle exit hook never runs on
        # SIGTERM/SIGINT, so the audit claim is released explicitly here.
        cmd = [
            "wl", "update", issue_id,
            "--status", safe_status,
            "--stage", safe_stage,
            "--assignee", "",
            "--json",
        ]
        if worklog_dir:
            # Inject --worklog-dir so the update reaches the correct store.
            full_cmd = ["wl"]
            flags = _resolve_worklog_flags(cmd, explicit_dir=worklog_dir)
            full_cmd[1:1] = flags
            full_cmd.extend(cmd[1:])  # skip duplicate "wl"
        else:
            full_cmd = cmd
        subprocess.run(
            full_cmd, capture_output=True, text=True, timeout=30, check=False,
        )
        return 0
    except Exception:  # noqa: BLE001 -- best-effort signal handler
        return 1


def _register_abort_signal_handlers(
        issue_id: str, original_status: str, original_stage: str,
        state_path: str, worklog_dir: str | None = None,
        execution_worktree_cleanup: Callable[[], None] | None = None,
        ) -> Callable[[], None]:
    """Register signal handlers for SIGTERM and SIGINT.

    The handlers restore the pre-audit status and then re-raise the
    signal so the process terminates.  This covers the case where the
    process is killed mid-try-block (SIGTERM doesn't run finally blocks;
    only SIGINT raises KeyboardInterrupt which triggers finally).

    SIGKILL cannot be caught — that case is handled by the parent
    process checking for leftover state files.

    Returns a deactivation callable.  ``cmd_issue`` calls it once the
    terminal lifecycle has been applied so a signal arriving after the
    audit completed can never restore the item to its pre-audit state
    (which would undo a legitimate ``completed``/``in_review`` advance).
    """
    # Mutable guard: flipped to False by the returned deactivation
    # callable.  The handler also checks the state file so a stale handler
    # (registered by an earlier audit in a long-lived process) is inert.
    active = {"value": True}

    def _abort_handler(signum, frame):
        """Restore pre-audit state on process abort."""
        if not active["value"]:
            # The audit already completed and cleaned up — just terminate.
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
            return
        # A signal handler must never raise: swallow any restore failure
        # and always clean up + re-signal.
        with contextlib.suppress(Exception):
            _restore_work_item_status(
                issue_id, original_status, original_stage,
                worklog_dir=worklog_dir,
            )
        with contextlib.suppress(Exception):
            _remove_audit_state_file(state_path)
        # Remove the F3 execution worktree on the abort-signal path
        # (SA-0MWZAUB14008EOZQ): SIGTERM does not run ``finally`` blocks, so
        # the audit's normal teardown would otherwise leak it. Best-effort —
        # a cleanup failure must never stop the signal re-raise.
        if execution_worktree_cleanup is not None:
            with contextlib.suppress(Exception):
                execution_worktree_cleanup()
        # Restore the default disposition BEFORE re-signalling so the
        # re-raised signal terminates the process instead of recursing
        # into this handler.
        with contextlib.suppress(ValueError, OSError):
            signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    try:
        signal.signal(signal.SIGTERM, _abort_handler)
        signal.signal(signal.SIGINT, _abort_handler)
    except ValueError:  # pragma: no cover - non-main thread (e.g. tests)
        # Signal handlers can only be registered from the main thread of
        # the main interpreter.  The state-file + parent-side cleanup path
        # still covers this case (SIGKILL / parent restore).
        pass

    def _deactivate() -> None:
        """Disable the handlers once the audit's lifecycle is settled."""
        active["value"] = False
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, signal.SIG_DFL)

    return _deactivate


def _cleanup_audit_state(state_path: str) -> None:
    """Clean up the abort-recovery state file (called on normal exit)."""
    _remove_audit_state_file(state_path)


SIBLING_SCAN_ROOT: Path = SHARED_SIBLING_SCAN_ROOT
"""Compatibility alias for the shared prefix-to-sibling scan root.

The scan itself is implemented in ``skill.shared.status_lifecycle``
(SA-0MSG57UNY009DE51); this alias preserves the historical name for
callers that referenced ``audit_runner.SIBLING_SCAN_ROOT``. Patch the
shared ``skill.shared.status_lifecycle.SIBLING_SCAN_ROOT`` constant in
tests — the resolution no longer reads this module attribute.

Sibling projects (whose ``.worklog/config.yaml`` carries a ``prefix:`` marker)
live alongside the framework repository that ships this runner, i.e. under
``REPO_ROOT.parent``. Basing the scan on ``REPO_ROOT`` — a cwd-independent
path derived from this module's own location — rather than the import-time
cwd-derived ``TARGET_PROJECT_ROOT.parent`` keeps worklog resolution correct
when the runner is launched from the skill install directory or any other
non-project cwd (SA-0MSG48MEI0083K82).
"""


# ---------------------------------------------------------------------------
# Launch-context guard (LP-0MSQ32HNR007AI6B)
# ---------------------------------------------------------------------------


class AuditScopeError(Exception):
    """Raised when an audit resolves a wrong project/file scope.

    Distinct from genuine audit failures: a scope error means the launch
    context (cwd-derived project root, or the Phase 2 FILE SCOPE manifest)
    does not own the audited work item — the run must abort loudly instead
    of producing a misleading all-unmet report (incident: an audit of
    LP-0MSORQVK50012Q4D launched from the SorraAgents cwd ran Phase 2
    against the audit skill's own tree and wasted ~124 min of model time).
    """


def _resolve_owning_project_root(issue_id: str,
                                 worklog_dir: str | None = None) -> Path | None:
    """Resolve the project root expected to own *issue_id*.

    Precedence mirrors the shared wl worklog resolution (explicit dir >
    prefix-to-sibling scan): an explicit ``--worklog-dir`` overrides auto
    resolution (its parent is the expected project root); otherwise the
    item's id prefix is matched against sibling projects' ``.worklog``
    configs. Returns ``None`` when ownership cannot be determined — callers
    fail open rather than block (unknown prefix / no sibling match).
    """
    if worklog_dir:
        return Path(worklog_dir).resolve().parent
    prefix = _extract_work_item_prefix_shared([issue_id])
    if not prefix:
        return None
    wl_dir = _find_worklog_dir_by_prefix(prefix)
    if wl_dir is None:
        return None
    return wl_dir.parent


def _same_git_repository(root_a: Path, root_b: Path) -> bool:
    """True when *root_a* and *root_b* are checkouts of the same git repo.

    Compares resolved ``git rev-parse --git-common-dir`` outputs so a
    worktree of the owning project (e.g. ``<owning>/.worklog/worktrees/``)
    counts as the owning project. Returns False on any git failure — callers
    fall back to direct path comparison.
    """
    try:
        def _common_dir(root: Path) -> str | None:
            proc = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "--git-common-dir"],
                capture_output=True, text=True, check=False, timeout=30,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return None
            return str((root / proc.stdout.strip()).resolve())
        a = _common_dir(root_a)
        b = _common_dir(root_b)
        return a is not None and a == b
    except (OSError, subprocess.SubprocessError):
        return False


def _path_is_outside_root(path: str, root: Path) -> bool:
    """True when *path* resolves outside the audited repository *root*.

    Fail-closed evidence/scope probe (WL-0MX8WKFOG0056BZF AC2): a path that
    resolves outside the audited repository must never be admitted as
    evidence for its ACs — that is how an audit of one repository came to
    cite a sibling project's sources (the "TheRising modules" shape).

    A "repo-external" judgement is made against the **per-audit target
    root**, not string prefixes: a legitimate worktree of the same git
    repository (``<root>/.worklog/worktrees/…``) or an explicit
    ``--code-root`` is *inside*. When *path* and *root* are checkouts of the
    same git repository (:func:`_same_git_repository`) the path is inside;
    git failures degrade to the path-containment comparison so the probe
    never raises.

    Returns ``False`` (fail open) when *path* cannot be interpreted.
    """
    try:
        candidate = Path(path).expanduser()
    except (OSError, ValueError):
        return False
    try:
        root_resolved = Path(root).resolve()
    except OSError:
        root_resolved = Path(root)
    try:
        resolved = (
            candidate.resolve() if candidate.is_absolute()
            else (root_resolved / candidate).resolve()
        )
    except OSError:
        return False
    if resolved == root_resolved or root_resolved in resolved.parents:
        return False
    # A same-repository checkout (e.g. a worktree under .worklog/worktrees)
    # is inside even though it is not a path descendant of *root*.
    probe = resolved if resolved.is_dir() else resolved.parent
    try:
        if _same_git_repository(root_resolved, probe):
            return False
    except Exception:  # noqa: BLE001, S110 -- containment is best-effort
        pass
    return True


#: Matches absolute filesystem paths and home-relative (``~/...``) paths in
#: free-text evidence. The negative lookbehind ``(?<![\w./-])`` stops a mid-path
#: slash (the ``/commands`` in ``src/commands``) being mistaken for an absolute
#: path, so a repo-relative citation is never misclassified as external.
#: Deliberately permissive otherwise: a false positive only costs one bounded
#: re-run (AC3), never a wrong verdict.
_EVIDENCE_PATH_RE = re.compile(
    r"(?<![\w./-])(?:~|/)[^\s\"'`()\[\]{}<>|,;]+"
)


def _evidence_cites_external_path(text: str, root: Path) -> list[str]:
    """Return repo-external paths cited in *text* (evidence).

    Used by the bounded re-run trigger (WL-0MX8WKFOG0056BZF AC3): when a
    ``Ready to close: No`` verdict's evidence cites a path outside the
    audited repository root, the verdict is suspect and the audit is re-run
    once. Only absolute (``/…``) and home-relative (``~/…``) citations are
    considered — a repo-relative citation is always in scope by definition.
    Returns a de-duplicated, order-preserving list (empty when clean).
    """
    if not text:
        return []
    hits: list[str] = []
    for match in _EVIDENCE_PATH_RE.findall(text):
        citation = match.rstrip(".:;)]}")
        if not citation or citation in hits:
            continue
        if not citation.startswith(("/", "~")):
            continue
        try:
            if _path_is_outside_root(citation, root):
                hits.append(citation)
        except Exception:  # noqa: BLE001, S112 -- never abort a run on parsing
            continue
    return hits


def _actually_read_attestation(read_root: Path | None) -> str:
    """Build the ``Actually read`` attestation block for the audit report.

    WL-0MX8WKFOG0056BZF AC1: every persisted report records the code root the
    model session was *actually* pinned to — ``git rev-parse
    --show-toplevel`` run from that root plus a bounded top-level source
    listing (reusing :func:`_project_top_levels`) — so a contaminated read is
    visible to a report reader rather than only the *configured* root being
    stated. The block is bounded and deterministic (no full file walk) and
    degrades to explicit ``<unavailable>``/``<empty>`` markers on git failure
    so the report never lies by omission.
    """
    if read_root is None:
        return (
            "Actually read root: <unavailable>\n"
            "Git top-level: <unavailable>\n"
            "Source listing: <empty>"
        )
    root = Path(read_root)
    top: str | None = None
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=False, timeout=30,
            env=git_env_for_repo(root),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            top = proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        top = None
    try:
        listing = _project_top_levels(root)
    except Exception:  # noqa: BLE001 -- attestation is best-effort, never fatal
        listing = []
    return (
        f"Actually read root: {root}\n"
        f"Git top-level: {top if top else '<unavailable>'}\n"
        f"Source listing: {', '.join(listing) if listing else '<empty>'}"
    )


def _verify_launch_context(issue_id: str,
                           worklog_dir: str | None = None) -> str | None:
    """Return a fatal error only when the item's owner is undeterminable.

    The launch context is the cwd-derived ``TARGET_PROJECT_ROOT`` — the
    repository that a legacy launch would target. The owning project is
    resolved from the worklog (explicit ``--worklog-dir`` parent, else
    prefix-to-sibling scan).

    SA-0MSRLECW2001AA15 inverted the guard: a **determinable** non-owning
    launch no longer aborts. The audit now resolves a per-audit target root
    from the worklog-derived owner (``_phase_gate``), so a foreign-cwd launch
    proceeds against the owning project with a one-line stderr warning naming
    the launch and owning roots. Only **undeterminable** ownership aborts —
    with no ``--worklog-dir``, an unknown prefix, and no sibling match there
    is no per-audit root to resolve and falling back to the launch cwd's
    repository would silently scope the audit to the wrong project.

    Returns ``None`` when the context is correct, the launch is the owning
    project (or a worktree of it), or ownership is determinable; returns the
    fatal error string when ownership cannot be determined.
    """
    owning_root = _resolve_owning_project_root(issue_id, worklog_dir=worklog_dir)
    if owning_root is None:
        return (
            f"Undeterminable project scope for work item {issue_id}: no "
            f"--worklog-dir, unknown item prefix, and no sibling match. "
            f"Refusing to fall back to the launch cwd's repository for "
            f"git-derived content. Re-launch from the owning project or "
            f"pass --worklog-dir."
        )
    launch_root = TARGET_PROJECT_ROOT.resolve()
    if launch_root == owning_root.resolve():
        return None
    if _same_git_repository(launch_root, owning_root):
        # A worktree of the owning project is a legitimate same-repo launch.
        return None
    # Fallback when git is unavailable (e.g. a mocked subprocess in tests):
    # the implement-worktree convention places worktrees under
    # <owning>/.worklog/worktrees/ — same repository as the owning project.
    if (owning_root / ".worklog" / "worktrees") in launch_root.parents:
        return None
    # Determinable non-owning launch (SA-0MSRLECW2001AA15): proceed against
    # the owning project with a one-line stderr warning naming the launch and
    # owning roots. The warning is deliberately written to stderr (never the
    # persisted report or JSON output) so it cannot perturb a verdict (AC3).
    print(
        f"Warning: audit launched from {launch_root} but work item "
        f"{issue_id} is owned by {owning_root}; auditing the owning project.",
        file=sys.stderr,
    )
    return None


def _sibling_project_roots() -> list[Path]:
    """Roots of sibling projects carrying a prefix-matching worklog config.

    Same candidate population as the shared prefix-to-sibling scan
    (``SIBLING_SCAN_ROOT/*/.worklog/config.yaml`` — AC4 of
    LP-0MWDDRU1P0067SUV). The scan root is read from the SHARED
    ``skill.shared.status_lifecycle`` module at call time so tests that
    patch that attribute (the documented patching point) are honoured.
    Returns project roots (the parent of each ``.worklog`` dir), ordered
    and de-duplicated.
    """
    from shared import status_lifecycle as shared_status_life
    try:
        configs = sorted(
            shared_status_life.SIBLING_SCAN_ROOT.glob("*/.worklog/config.yaml")
        )
    except OSError:
        return []
    roots: list[Path] = []
    for config in configs:
        root = config.parent.parent
        if root not in roots:
            roots.append(root)
    return roots


def _sibling_repo_holds_path(candidate: Path, rel_path: str) -> bool:
    """One bounded existence check: does *rel_path* exist in the sibling
    candidate's checkout?

    A single filesystem probe per touched file (never a whole-repo scan —
    AC4), deliberately NOT a subprocess: the audit's injectable runner and
    the subprocess module are both mocked across many flow tests, and a
    probe through them would report every candidate as holding the file
    (false abort). The sibling project's delivered files are committed and
    checked out, so working-tree presence is a faithful proxy for presence
    at HEAD (AC3); an unverifiable candidate never triggers a false abort.
    """
    try:
        return (candidate / rel_path).exists()
    except OSError:
        return False


def _detect_cross_repo_scope_error(
    runner: Runner,
    issue_id: str,
    work_item: dict,
    owning_root: Path,
    comments: Sequence[dict] | None = None,
    code_root: str | Path | None = None,
) -> str | None:
    """Cross-repo detection (AC2, LP-0MWDDRU1P0067SUV; implementation
    LP-0MWDDRWBG0013CS1): an item whose resolved touched-file set is
    ENTIRELY absent from the owning repo — while present at HEAD in a
    sibling candidate project's repository — must fail closed.

    Returns an ``Audit scope error``-style message naming the sibling
    candidate(s), or ``None`` to fail open / skip:

    - ``code_root`` is supplied (explicit ``--code-root`` or ``AUDIT_CODE_ROOT``
      — the caller has already scoped the audit to the correct repo, so the
      cross-repo *abort* must not fire); the touched set is still resolved
      (identical git probes) so a same-repo audit's git command stream stays
      byte-for-byte unchanged with and without the flag
      (LP-0MWDDRUMH002LRZR);
    - touched set empty/undeterminable (``_resolve_touched_files`` returned
      nothing) — the detection is skipped entirely and the existing
      ``_validate_file_scope_manifest`` coverage check stays the backstop;
    - ANY touched path exists in the owning repo (same-repo launch — zero
      cost, the check only runs when the touched set is entirely absent);
    - git/IO failures (never a false abort).
    """
    touched = _resolve_touched_files(
        runner, issue_id, work_item=work_item, comments=comments,
    )
    if not touched:
        return None
    owning = Path(owning_root).resolve()
    try:
        if any((owning / p).exists() for p in touched):
            return None
    except OSError:
        return None
    # Skip the cross-repo ABORT when an explicit code root is supplied: the
    # caller has already scoped the audit to the correct repository
    # (LP-0MWDDRVQ7005KOHN / SA-0MWVZYS4S0006OCN Defect 2). This sits AFTER
    # the touched-file resolution and the owning-repo existence check so a
    # same-repo audit — whose touched files all exist in the owning repo —
    # issues the identical git probes with and without the flag, keeping the
    # git command stream byte-for-byte unchanged (LP-0MWDDRUMH002LRZR). An
    # empty string is treated as "no code root" so a caller forwarding
    # ``ctx.code_root`` verbatim still fails closed.
    if code_root:
        return None
    holders: list[Path] = []
    for candidate in _sibling_project_roots():
        if candidate.resolve() == owning:
            continue
        if all(_sibling_repo_holds_path(candidate, p) for p in touched):
            holders.append(candidate)
    if not holders:
        return None
    return (
        "Audit scope error: the work item's delivered files "
        f"({', '.join(touched)}) are absent from the owning project "
        f"({owning}) but present at HEAD in the sibling project "
        "repository candidate(s): "
        f"{', '.join(str(h) for h in holders)}. No explicit code root was "
        "given, so the audit would resolve the wrong repository. Re-run "
        "with an explicit code root naming the sibling repository, or "
        "launch from the sibling project."
    )


def _project_top_levels(project_root: Path) -> list[str]:
    """Return the tracked top-level paths of *project_root* (git ls-files).

    Falls back to a directory listing when git is unavailable. Returns an
    empty list on any failure (callers fail open). Dot-entries are excluded
    (they are never manifest markers).

    The command runs with :func:`shared.git_sandbox.git_env_for_repo`, so an
    inherited ``GIT_INDEX_FILE`` is honoured **only** when it belongs to
    *project_root*. ``implement.py finish`` exports a temporary
    would-be-commit index for the suite it runs, and ``git ls-files`` applies
    an inherited index to whatever repository ``cwd`` names: without the
    scrub, every repository under test reported the **gate's** tree instead
    of its own, so ``_distinctive_project_top_levels`` returned ``[]`` and
    the root-file-marker scope tests failed only under the gate
    (SA-0MVWJ6U3J003TLRZ).
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_root), "ls-files"],
            capture_output=True, text=True, check=False, timeout=30,
            env=git_env_for_repo(project_root),
        )
        if proc.returncode == 0 and proc.stdout:
            tops: set[str] = set()
            for ln in proc.stdout.splitlines():
                rel = ln.strip()
                if not rel:
                    continue
                top = rel.split("/", 1)[0] if "/" in rel else rel
                if not top.startswith("."):
                    tops.add(top)
            return sorted(tops)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        return sorted(
            e.name for e in project_root.iterdir()
            if not e.name.startswith(".")
        )
    except OSError:
        return []


def _distinctive_project_top_levels(owning_root: Path) -> list[str]:
    """Return *owning_root*'s top-level entries not shared with the framework.

    The framework repo (``REPO_ROOT``) ships the audit skill; its top-level
    layout (skill/, tests/, docs/, scripts/, ...) can appear in a manifest
    built from the audit skill's own tree. Distinctive entries are markers
    that prove the manifest was built from the item's repository. An empty
    list means the owning project IS the framework repo (mono-repo) or has
    no verifiable marker — callers fail open.
    """
    owning_tops = set(_project_top_levels(owning_root))
    framework_tops = set(_project_top_levels(REPO_ROOT))
    return sorted(owning_tops - framework_tops)


def _manifest_names_path(manifest: str, path: str) -> bool:
    """Whether the manifest text contains a normalised repository *path*.

    Used by the touched-files coverage check: a path resolved from git
    (``skill/foo/bar.py``) is compared case-insensitively against the
    manifest text after ``_normalise_repo_path`` strips quotes/backticks and
    a leading ``./``.
    """
    normalised = _normalise_repo_path(path)
    if not normalised:
        return False
    return normalised.lower() in manifest.lower()


def _validate_file_scope_manifest(file_scope: str,
                                  owning_root: Path | None,
                                  touched_files: Sequence[str] | None = None,
                                  ) -> str | None:
    """Validate the FILE SCOPE manifest covers the work item's repository.

    Returns an error message when the manifest does NOT reference the owning
    project's files (e.g. it was built from the audit skill's own tree after
    a mis-scoped launch), or ``None`` when valid / unverifiable (fail-open).

    The check is inclusion-based (per the risk mitigation): at least one
    distinctive top-level entry of the item repo must appear in the manifest
    — the manifest need not equal the item repo, so mono-repo items whose
    files legitimately live in the framework tree stay valid. Repos whose
    distinctive markers are all root-level files are handled by
    ``_repo_index``, which lists root file names in the ``(root)`` index
    entry so the markers surface in the manifest (SA-0MSUBX8PP0087OEA).

    *touched_files* (SA-0MUKCOW1I001MJ7O) is the item's resolved touched-file
    set. When it is a non-empty sequence and NONE of its paths appear in the
    manifest, the manifest cannot verify the item's own changes and a scope
    error is returned — the fail-closed guard against a manifest that
    references the repo but omits the item's files (the
    SA-0MUJNZ5RN0078B5M false-verdict defect). When the set is ``None`` or
    empty (git unavailable / unknown) the check fails open, preserving the
    prior behaviour.
    """
    if owning_root is None:
        return None
    distinctive = _distinctive_project_top_levels(owning_root)
    manifest_lower = file_scope.lower()
    if distinctive and not any(
        entry.lower() in manifest_lower for entry in distinctive
    ):
        return (
            f"Audit scope error: the Phase 2 FILE SCOPE manifest does not contain "
            f"the work item repository files (owning project: {owning_root}). The "
            f"resolved scope is the audit skill's own tree or another repository; "
            f"re-launch the audit from {owning_root} and re-run."
        )
    if touched_files and not any(
        _manifest_names_path(file_scope, path) for path in touched_files
    ):
        return (
            f"Audit scope error: the Phase 2 FILE SCOPE manifest references the "
            f"work item repository ({owning_root}) but omits every file the item "
            f"touched, so the item's changes cannot be verified. Re-run the audit "
            f"so the manifest includes the item's committed touched files."
        )
    return None


# ---------------------------------------------------------------------------
# Freshness gate
# ---------------------------------------------------------------------------


def _parse_iso_utc(value) -> datetime | None:
    """Parse an ISO-8601 timestamp into a tz-aware UTC ``datetime``.

    Normalizes the ``Z`` suffix for Python 3.10 compatibility, parses via
    ``datetime.fromisoformat``, and treats naive timestamps as UTC. Returns
    ``None`` when the value cannot be parsed (``ValueError``/``TypeError``
    swallowed). Shared by the freshness gates in ``_check_audit_freshness``
    and ``_get_child_audit_verdict`` (SA-0MSL1Z70C007B9VZ) — the single
    timestamp-parse implementation both callers use.
    """
    try:
        # ``fromisoformat`` accepts the ``Z`` suffix natively on the
        # project's 3.11 target, so no ``+00:00`` rewrite is needed.
        parsed = datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _audit_time_is_fresh(audit_time: datetime, update_time: datetime) -> bool:
    """Whether an audit is newer than the freshness threshold.

    True when ``audit_time > update_time + AUDIT_FRESHNESS_BUFFER_SECONDS``,
    i.e. the audit was persisted after the item's last update plus the
    freshness buffer. Shared by the item-level and child freshness gates
    (SA-0MSL1Z70C007B9VZ); the child gate additionally applies the
    persistence-write tolerance when this returns False.
    """
    threshold = update_time + timedelta(seconds=AUDIT_FRESHNESS_BUFFER_SECONDS)
    return audit_time > threshold


def _extract_test_failure_mode(report_text: str) -> str | None:
    """Extract the stored test-failure mode from a persisted report (AC7).

    Reads the ``Test failure mode: <mode> (source: …)`` metadata line. Returns
    ``"strict"``/``"permissive"`` or ``None`` for a legacy report that
    predates the mode line (treated as permissive by the freshness comparison
    so a strict run re-runs).
    """
    if not report_text:
        return None
    for line in report_text.splitlines():
        stripped = line.strip()
        if stripped.startswith(TEST_FAILURE_MODE_PREFIX):
            value = stripped[len(TEST_FAILURE_MODE_PREFIX):].split("(", 1)[0].strip().lower()
            if value in (TEST_FAILURE_MODE_STRICT, TEST_FAILURE_MODE_PERMISSIVE):
                return value
    return None


def _freshness_mode_allows(
    stored_report: str, required_strict: bool | None,
) -> bool:
    """Decide whether a stored audit may satisfy a run of the required mode (AC7).

    - ``required_strict is None`` → no mode requirement (legacy callers): allow.
    - A stored non-passing verdict (``Ready to close: No``) is always re-run
      regardless of mode (freshness only reuses passes).
    - A stored *passing* verdict: a STRICT run reuses it only when it was
      produced by a strict run; a PERMISSIVE run may reuse either (strict or
      permissive) because permissive is the weaker mode.
    - A legacy passing report with no mode line is treated as permissive, so a
      strict run re-runs it.
    """
    if required_strict is None:
        return True
    if _parse_ready_to_close(stored_report) != "yes":
        return True
    stored_mode = _extract_test_failure_mode(stored_report)
    if required_strict:
        return stored_mode == TEST_FAILURE_MODE_STRICT
    return True


def _check_audit_freshness(runner: Runner, issue_id: str,
                           worklog_dir: str | None = None,
                           work_item: dict | None = None,
                           audit_sink: dict | None = None,
                           required_strict: bool | None = None) -> str | None:
    """Check if there's a fresh audit for the work item.

    Two-stage freshness gate:

    1. **Content-based gate (primary, SA-0MSKB6US1009CNHT):** when the
       stored audit report carries a **versioned content fingerprint** — a
       sha256 over the item's own payload, schema 2 ``{schema: 2,
       title_hash, description_hash}`` or schema 3 ``{schema: 3,
       title_hash, description_hash, acceptance_criteria}``, computed with
       zero git calls (SA-0MVIDI8E00063OOP) — the audit is fresh iff the
       fingerprint is unchanged. The gate re-derives the fingerprint with
       the STORED audit's declared schema, so a ``(v2)`` report is
       validated with the schema-2 formula and a ``(v3)`` report with the
       schema-3 formula (never a mismatched comparison); a declaration
       outside the accepted set is rejected. This makes re-audits of
       unchanged items return the existing report in seconds instead of
       re-running the pipeline, even when ``updatedAt`` moved for
       non-content reasons (e.g. a comment was added). Only a change to this
       item's own title, description (which contains the ACs and Key Files)
       or — under schema 3 — its ordered acceptance-criteria rows
       invalidates freshness; repository state, touched-file edits, comments
       and lifecycle fields never do (SA-0MX1TWA02003XA6F).
    2. **Time gate (floor):** when the stored report carries no versioned
       fingerprint (legacy audits persisted by earlier formulas, whose
       unversioned ``Audit content fingerprint:`` line is deliberately
       ignored, or manual reports), the 60s time gate is retained as the
       freshness floor: compare the audit's ``auditedAt`` against the work
       item's ``updatedAt`` plus ``AUDIT_FRESHNESS_BUFFER_SECONDS``.

    Returns the ``rawOutput`` of the existing audit if still fresh, ``None``
    otherwise (no prior audit, stale audit, or command failure).

    The gate gracefully falls through on any failure (no audit data, command
    error, parse error) so that the normal audit pipeline always runs when
    freshness cannot be determined.

    *work_item* may be passed in to avoid a redundant ``wl show`` when the
    caller already fetched the work item (SA-0MSL1Z7E9005TLBA): it is used
    for the fingerprint computation and the time-gate ``updatedAt``. When
    omitted, the work item is fetched via ``wl show``.

    *audit_sink* (SA-0MVR9B1UH002BUST) is an optional in-place capture: when
    the gate's own ``wl audit-show`` returns an audit record, its normalised
    pre-audit summary (``_summarise_prior_audit``) is written into the dict.
    The producer-review rule reuses this fetch on the non-forced path so the
    hot path adds no extra ``wl`` invocation.
    """

    try:
        data = _run_wl(runner, ["wl", "audit-show", issue_id, "--json"],
                       worklog_dir=worklog_dir)
    except RuntimeError:
        return None  # No audit data or command failure

    if not isinstance(data, dict) or data.get("success") is False:
        return None

    audit = data.get("audit")
    if not audit:
        return None  # No prior audit

    if audit_sink is not None:
        summary = _summarise_prior_audit(audit)
        if summary is not None:
            audit_sink.update(summary)

    audited_at = audit.get("auditedAt")
    raw_output = audit.get("rawOutput")
    if not audited_at or not raw_output:
        return None

    # ── Content-based freshness gate (SA-0MSKB6US1009CNHT) ─────────────
    # When the stored audit carries a versioned content fingerprint (v2 or
    # v3), freshness is decided by item-data match: re-auditing an item
    # whose own data is unchanged returns the existing report in seconds
    # instead of re-running the pipeline (SA-0MVIDI8E00063OOP: only the
    # item's own data participates — no git calls, no comments). The digest
    # is re-derived with the stored audit's DECLARED schema so the formula
    # always matches the one that produced the stored value
    # (SA-0MX1TWA02003XA6F); an out-of-set declaration is never accepted.
    declared = _extract_content_fingerprint(raw_output)
    if declared is not None:
        stored_schema, stored_fingerprint = declared
        if stored_schema not in _AUDIT_CONTENT_FINGERPRINT_SCHEMAS:
            # Out-of-set declaration (e.g. v1/v4): rejected — stale so the
            # pipeline re-runs rather than trusting an unknown formula.
            return None
        current_fingerprint = _compute_content_fingerprint(
            runner, issue_id, worklog_dir=worklog_dir, work_item=work_item,
            schema=stored_schema,
        )
        if current_fingerprint is None:
            # Fingerprint cannot be computed now (e.g. wl show failed) —
            # fail open and let the pipeline re-run.
            return None
        if current_fingerprint == stored_fingerprint:
            # Mode-strength guard (AC7): a strict run must never reuse a
            # permissive pass; a permissive run may reuse a strict pass.
            if not _freshness_mode_allows(raw_output, required_strict):
                return None
            return raw_output
        # Content changed → stale → re-run the pipeline.
        return None

    # ── Time gate (floor): legacy audits without a fingerprint ──────────
    # Get the work item's updatedAt (reuse an already-fetched work_item
    # when the caller has it — SA-0MSL1Z7E9005TLBA).
    if work_item is None:
        try:
            wi_data = _run_wl(runner, ["wl", "show", issue_id, "--json"],
                              worklog_dir=worklog_dir)
        except RuntimeError:
            return None

        work_item = wi_data.get("workItem", {}) if isinstance(wi_data, dict) else {}
    updated_at = work_item.get("updatedAt")
    if not updated_at:
        return None

    # Compare ISO-8601 timestamps
    audit_time = _parse_iso_utc(audited_at)
    update_time = _parse_iso_utc(updated_at)
    if audit_time is None or update_time is None:
        return None  # Unparseable timestamps → not fresh (fail open)

    if _audit_time_is_fresh(audit_time, update_time):
        if not _freshness_mode_allows(raw_output, required_strict):
            return None
        return raw_output

    # Persistence-write tolerance (SA-0MTHC710X003ORZM, mirrors the child
    # gate at ~_get_child_audit_verdict:4849) — the item's own persistence
    # writes (wl audit-set + wl update --audit-text) bump updatedAt to just
    # after auditedAt; a stale check from such a bump is the audit's own
    # write and must be treated as fresh for legacy (fingerprint-less)
    # audits. Without this the 60 s time gate can mark a just-persisted
    # audit stale and the stale icon (\u23f3) appears on passed audits.
    write_delta = update_time - audit_time
    if timedelta(0) <= write_delta <= timedelta(
        seconds=AUDIT_PERSIST_WRITE_TOLERANCE_SECONDS
    ):
        if not _freshness_mode_allows(raw_output, required_strict):
            return None
        return raw_output

    return None


# ---------------------------------------------------------------------------
# Producer-review flag lifecycle (SA-0MVR9B1UH002BUST, Option B+)
# ---------------------------------------------------------------------------
# ``needsProducerReview`` is a bare boolean, so it cannot answer "was this
# reviewed?". Option B+ infers the answer from existing, content-scoped
# state: a *passing* stored audit whose versioned content fingerprint equals the
# item's current fingerprint, combined with a currently-cleared flag, can
# only mean a producer cleared the review after that audit of identical
# content. The runner then PRESERVES the flag (writes nothing) instead of
# re-arming it. Every ambiguous case fails safe and flags.

#: Prefix of the persisted-report metadata line recording the producer-review
#: decision (AC4: durable, human-inspectable, content-scoped). Greppable via
#: ``wl audit-show`` so a later run can see *why* the flag was set/preserved.
PRODUCER_REVIEW_REPORT_PREFIX = "Producer review: "

#: Decision actions. ``preserved`` writes nothing (keeps the cleared flag),
#: ``required`` writes ``--needs-producer-review yes``, ``untouched`` writes
#: no flag at all (children, cascade-suppressed ``No``, infra failures).
PRODUCER_REVIEW_PRESERVED = "preserved"
PRODUCER_REVIEW_REQUIRED = "required"
PRODUCER_REVIEW_UNTOUCHED = "untouched"


def _audit_record_passed(ready_to_close: object) -> bool:
    """Normalise a stored audit's ``readyToClose`` value to a pass boolean.

    ``wl audit-show --json`` exposes ``audit.readyToClose`` as a boolean;
    legacy stores/tools may emit ``1`` or ``"yes"``/``"true"``. Anything
    else (``None``, ``0``, ``"no"``, garbage) is a non-pass, so the review
    predicate fails safe and flags the item.
    """
    if isinstance(ready_to_close, bool):
        return ready_to_close
    if isinstance(ready_to_close, (int, float)):
        return ready_to_close == 1
    if isinstance(ready_to_close, str):
        return ready_to_close.strip().lower() in ("yes", "true", "1")
    return False


def _summarise_prior_audit(audit: object) -> dict | None:
    """Normalise a ``wl audit-show`` audit object for the review predicate.

    Returns ``{"readyToClose": bool, "fingerprint": str | None,
    "fingerprint_schema": int | None, "auditedAt": str | None}`` (no
    ``currentFingerprint`` yet — the caller attaches it once the pre-audit
    work item is known), or ``None`` when no audit record exists. The
    fingerprint is the stored report's declared versioned content
    fingerprint with its schema, so the caller can re-derive the CURRENT
    digest with the same formula (SA-0MX1TWA02003XA6F); a
    legacy/manual fingerprint-less report yields ``None`` so the predicate
    fails safe and flags (Constraint: fail-safe direction).
    """
    if not isinstance(audit, dict):
        return None
    raw_output = audit.get("rawOutput") or audit.get("summary") or ""
    declared = _extract_content_fingerprint(raw_output)
    return {
        "readyToClose": _audit_record_passed(audit.get("readyToClose")),
        "fingerprint": declared[1] if declared is not None else None,
        "fingerprint_schema": declared[0] if declared is not None else None,
        "auditedAt": audit.get("auditedAt"),
    }


def _fetch_prior_audit(runner: Runner, issue_id: str,
                       worklog_dir: str | None = None) -> dict | None:
    """Fetch the item's pre-audit audit record (one ``wl audit-show`` call).

    Used on the FORCED path (``--force`` / ``--refresh-audits`` / batch
    drains) where the freshness gate does not run. The non-forced path
    reuses the freshness gate's own fetch via
    ``_check_audit_freshness(..., audit_sink=...)`` so no extra ``wl``
    invocation is added to the hot path. Any failure returns ``None``: the
    caller fails safe and flags the item.
    """
    try:
        data = _run_wl(runner, ["wl", "audit-show", issue_id, "--json"],
                       worklog_dir=worklog_dir)
    except RuntimeError:
        return None
    if not isinstance(data, dict) or data.get("success") is False:
        return None
    return _summarise_prior_audit(data.get("audit"))


def _producer_review_preserved(wi: dict | None,
                               prior_audit: dict | None) -> bool:
    """Whether a passing re-audit must preserve a producer's review.

    Pure truth table — no ``wl`` calls and no I/O, so it is unit-testable
    without a model (AC1/AC2/AC4):

    ==============================  ===================================
    state                           result
    ==============================  ===================================
    ``needsProducerReview`` truthy  False — the runner never clears a flag
    no prior audit                  False — never reviewed → flag (AC2)
    prior audit not passing         False — no passing review → flag
    fingerprint missing/legacy      False — ambiguous → fail safe → flag
    prior passing audit AND stored
      fingerprint == current        True — producer cleared it over
                                    unchanged content (AC1)
    prior passing audit AND stored
      fingerprint != current        False — content changed → fresh
                                    review required (AC4)
    ==============================  ===================================

    ``prior_audit`` carries the stored ``fingerprint`` and its declared
    schema plus the pre-audit ``currentFingerprint`` (both re-derived under
    the stored schema, item-data-only sha256 over title + description +
    schema-3 AC rows), so the decision is content-scoped: a comment, a
    lifecycle flip or an unrelated commit never invalidates a review.
    """
    if not isinstance(wi, dict) or not isinstance(prior_audit, dict):
        return False
    if wi.get("needsProducerReview"):
        return False  # already flagged — never cleared by the runner
    if not prior_audit.get("readyToClose"):
        return False
    stored = prior_audit.get("fingerprint")
    current = prior_audit.get("currentFingerprint")
    if not stored or not current:
        return False  # legacy/manual/ambiguous → fail safe → flag
    return stored == current


def _compute_fallback_tainted(ctx: _AuditContext,
                              verdict: str | None) -> bool:
    """Whether *verdict* is tainted by an infrastructure-failure fallback.

    Single implementation shared by the terminal lifecycle and the
    producer-review decision so both agree: a ``No`` produced solely from
    infra fallbacks must restore, never demote or flag
    (SA-0MSG9SLGI002OF7V). The evidence-marker scan is a backstop for a
    future fallback site that forgot to set the flag.
    """
    tainted = ctx.ac_fallback_used.is_set()
    if verdict == "no" and not tainted:
        tainted = _evidence_has_infra_failure_markers(
            ctx.ac_results, ctx.child_results,
        )
    return tainted


def _producer_review_required_reason(wi: dict | None,
                                     prior_audit: dict | None) -> str:
    """Human-readable reason a passing top-level audit must flag (AC4)."""
    if not isinstance(wi, dict):
        return "no prior passing audit of unchanged content"
    if wi.get("needsProducerReview"):
        return "producer-review flag already set"
    if not isinstance(prior_audit, dict):
        return "no prior passing audit of unchanged content"
    if not prior_audit.get("readyToClose"):
        return "no prior passing audit of unchanged content"
    if (not prior_audit.get("fingerprint")
            or not prior_audit.get("currentFingerprint")):
        return "review state unavailable (fail-safe)"
    return "content changed since the last passing audit"


def _passing_audit_producer_decision(
    ctx: _AuditContext,
) -> tuple[bool, str | None]:
    """Whether a passing top-level audit still needs a producer decision.

    Returns ``(needs_decision, reason)``; *reason* is ``None`` when the
    caller should fall back to the content-scoped reason
    (``_producer_review_required_reason``) — i.e. the pass is simply
    unreviewed or the item's content changed since the last review.

    A pass needs NO decision when its only findings are medium/low
    candidate false positives that are already tracked by a live chore or
    accepted by the producer (waiver) and this run created no new chores:
    the producer has nothing new to decide, so the flag must not be
    re-armed on every audit cycle (SA-0MVZNECSD005XB42 AC2). An
    audit-generated tracking chore never needs a decision either — it is
    bookkeeping for a finding already reported on the audited item
    (AC4). Everything else (new chores, uncertain classifications,
    genuine blocking findings) still surfaces to the producer.
    """
    remediation = (
        ctx.remediation_results
        if isinstance(ctx.remediation_results, dict) else {}
    )
    created = remediation.get("chores_created") or 0
    if created:
        return True, (
            f"{created} new candidate false-positive chore(s) created — "
            "producer decision required"
        )
    entries = ctx.fp_screen_results or []
    if any(
        isinstance(e, dict) and e.get("classification") == "uncertain"
        for e in entries
    ):
        return True, (
            "uncertain false-positive candidate requires a producer decision"
        )
    blocking, blocking_reason = _has_phase1_blocking_issues(
        ctx.cq_findings or [], ctx.child_results or [],
        fp_screen_results=entries,
        snapshot_exempt=ctx.snapshot_exempt_children,
    )
    if blocking:
        return True, blocking_reason
    cfp_entries = [
        e for e in entries
        if isinstance(e, dict)
        and e.get("classification") == "confident-false-positive"
        and (e.get("finding") or {}).get("severity") in ("medium", "low")
        and not e.get("remediation_exhausted")
    ]
    if cfp_entries:
        pending = [
            e for e in cfp_entries
            if not (e.get("waived") or e.get("tracked_chore_id"))
        ]
        if pending:
            return True, "candidate false-positive findings are not yet tracked"
        return False, (
            "only tracked/accepted medium/low false positives — "
            "no producer decision required"
        )
    if _is_cfp_tracker_item(ctx.wi):
        return False, (
            "audit-generated candidate-false-positive tracker — covered by "
            "the audited item's review"
        )
    return True, None


def _resolve_producer_review_decision(ctx: _AuditContext,
                                      verdict: str | None) -> dict:
    """Resolve the producer-review flag action for this audit run.

    Returns ``{"action", "reason", "fingerprint"}`` where ``action`` is
    ``preserved`` / ``required`` / ``untouched``. Truth table:

    - ``Yes`` + top-level + reviewed unchanged → ``preserved`` (AC1)
    - ``Yes`` + top-level + never reviewed / content changed → ``required``
      (AC2)
    - ``Yes`` + top-level + only tracked/accepted medium/low candidate
      false positives (no new chores this run) → ``untouched`` — the
      producer already decided, so the release gate is not re-armed
      (SA-0MVZNECSD005XB42 AC2)
    - ``Yes`` on an audit-generated candidate-false-positive tracker chore →
      ``untouched`` (AC4)
    - ship-triggered run (``--ship-triggered``) + top-level ``Yes`` of
      **unchanged work** (reviewed unchanged, or never reviewed so there is
      no prior review baseline) → ``untouched`` with reason "ship-triggered
      audit - flag untouched": the release's own verification re-audit never
      arms the producer queue (SA-0MW92TODX00064XQ AC1/AC2/AC3); only
      ship-automated invocations set the marker
    - ship-triggered ``Yes`` whose content changed since the last review →
      falls through to the passing branch (preserved / candidate-false-
      positive carve-outs intact) and normally ``required`` — the marker
      never swallows the change signal (SA-0MWJ8WGQD0073MG1 AC3)
    - ship-triggered ``No`` → falls through to the failing branch, so the
      ordered carve-outs still apply (cascade-demotion-suppressed →
      ``untouched``, child → ``untouched``, otherwise ``required``) — the
      marker never swallows the failure signal (SA-0MWJ8WGQD0073MG1 AC2)
    - ``No`` + independent (not cascade-demotion-suppressed) + top-level →
      ``required`` regardless of ``merge_gate_blocker`` (AC3)
    - ``No`` + cascade-demotion-suppressed → ``untouched`` (producer Q2)
    - any verdict + child item → ``untouched`` (AC6, SA-0MSSVKYEW008PJ9H)
    - infrastructure failure / unparseable verdict / tainted ``No`` →
      ``untouched`` (producer Q3: neither set nor cleared)

    The flag is therefore set **only when the audit failed for any reason,
    or the audited content/code changed since the last producer review**
    (SA-0MWJ8WGQD0073MG1 AC1/AC3).

    Resolved once before persistence (so the persisted report records the
    decision) and reused by ``_apply_terminal_lifecycle`` so the flag write
    can never disagree with the recorded decision.
    """
    prior = ctx.prior_audit if isinstance(ctx.prior_audit, dict) else None
    fingerprint = (prior or {}).get("fingerprint")
    wi = ctx.wi
    top_level = not wi or not wi.get("parentId")
    # Code/content-change signal, computed ONCE before the ship-triggered
    # marker boundary is consulted: a prior review is stale unless a passing
    # prior audit saw the same versioned content fingerprint with the flag already
    # cleared (the existing preserved-review predicate, no new fingerprint
    # logic). No prior audit → not stale: there is no review baseline to
    # invalidate (SA-0MWJ8WGQD0073MG1 AC3).
    review_stale = bool(prior) and not _producer_review_preserved(wi, prior)

    if verdict is None or ctx.script_failure is not None:
        return {
            "action": PRODUCER_REVIEW_UNTOUCHED,
            "reason": (
                "infrastructure failure / unparseable verdict — "
                "flag untouched"
            ),
            "fingerprint": fingerprint,
        }

    if verdict == "no" and _compute_fallback_tainted(ctx, verdict):
        return {
            "action": PRODUCER_REVIEW_UNTOUCHED,
            "reason": (
                "infrastructure-failure fallback 'No' — flag untouched"
            ),
            "fingerprint": fingerprint,
        }

    # Ship-triggered marker boundary (SA-0MW92TODX00064XQ AC1/AC2/AC3,
    # narrowed by SA-0MWJ8WGQD0073MG1 AC1/AC2/AC3): a release-gate
    # verification re-audit is NOT an independent review, so it leaves the
    # producer-review flag untouched ONLY when it is a passing top-level run
    # over unchanged work (reviewed unchanged, or never reviewed). A failing
    # 'No' and a 'Yes' whose content changed since the last review fall
    # through to the branches below, so the marker never swallows the
    # failure or change signal; the runner still never clears the flag —
    # suppression is a non-write. Children remain covered by the child rule
    # below.
    if (ctx.ship_triggered and top_level and verdict == "yes"
            and not review_stale):
        return {
            "action": PRODUCER_REVIEW_UNTOUCHED,
            "reason": "ship-triggered audit - flag untouched",
            "fingerprint": fingerprint,
        }

    if verdict == "yes":
        if not top_level:
            return {
                "action": PRODUCER_REVIEW_UNTOUCHED,
                "reason": "child item — covered by the parent's review",
                "fingerprint": fingerprint,
            }
        if _producer_review_preserved(wi, prior):
            return {
                "action": PRODUCER_REVIEW_PRESERVED,
                "reason": (
                    "producer review preserved over an unchanged "
                    "passing audit"
                ),
                "fingerprint": fingerprint,
            }
        needs_decision, decision_reason = _passing_audit_producer_decision(ctx)
        if not needs_decision:
            # The producer has nothing new to decide (only tracked/accepted
            # medium/low false positives, or a tracker chore): leave the
            # stored flag alone instead of re-arming the release gate
            # (SA-0MVZNECSD005XB42 AC2/AC4).
            return {
                "action": PRODUCER_REVIEW_UNTOUCHED,
                "reason": decision_reason or (
                    "no producer decision required"
                ),
                "fingerprint": fingerprint,
            }
        return {
            "action": PRODUCER_REVIEW_REQUIRED,
            "reason": decision_reason or _producer_review_required_reason(
                wi, prior
            ),
            "fingerprint": fingerprint,
        }

    # verdict == "no" — only an INDEPENDENT failing audit surfaces the item
    # to the producer (producer decision Q2). A parent-triggered cascade
    # re-audit of an already in_review/done item suppresses the demotion and
    # therefore leaves the flag untouched, including when merge_gate_blocker
    # is set (the next independent audit re-surfaces it).
    if _is_cascade_audit() and ctx.original_stage in ("in_review", "done"):
        return {
            "action": PRODUCER_REVIEW_UNTOUCHED,
            "reason": (
                "cascade-demotion-suppressed 'No' — flag untouched"
            ),
            "fingerprint": fingerprint,
        }
    if not top_level:
        return {
            "action": PRODUCER_REVIEW_UNTOUCHED,
            "reason": "child item — covered by the parent's review",
            "fingerprint": fingerprint,
        }
    return {
        "action": PRODUCER_REVIEW_REQUIRED,
        "reason": "failing audit (Ready to close: No)",
        "fingerprint": fingerprint,
    }


def _format_producer_review_line(decision: dict | None) -> str | None:
    """Render the persisted-report metadata line for *decision*, if any."""
    if not isinstance(decision, dict):
        return None
    action = decision.get("action")
    reason = decision.get("reason") or ""
    fingerprint = decision.get("fingerprint")
    if action == PRODUCER_REVIEW_PRESERVED:
        detail = (f"content fingerprint {fingerprint}" if fingerprint
                  else reason)
        return f"{PRODUCER_REVIEW_REPORT_PREFIX}preserved ({detail})"
    if action == PRODUCER_REVIEW_REQUIRED:
        detail = reason
        if fingerprint:
            detail += f"; previous content fingerprint {fingerprint}"
        return f"{PRODUCER_REVIEW_REPORT_PREFIX}required ({detail})"
    if action == PRODUCER_REVIEW_UNTOUCHED:
        return f"{PRODUCER_REVIEW_REPORT_PREFIX}untouched ({reason})"
    return None


def _append_producer_review_metadata(report: str,
                                     decision: dict | None) -> str:
    """Append the producer-review decision line to a report to persist.

    Idempotent: a report already carrying a ``Producer review:`` line is
    returned unchanged, so reassembly/re-ask paths never duplicate it.
    """
    line = _format_producer_review_line(decision)
    if not line:
        return report
    if any(existing.startswith(PRODUCER_REVIEW_REPORT_PREFIX)
           for existing in report.splitlines()):
        return report
    return report.rstrip("\n") + "\n\n" + line + "\n"


#: Regex matching a versioned content-fingerprint metadata line
#: (``Audit content fingerprint (v<schema>): <sha256-hex>``). Unversioned
#: legacy lines (``Audit content fingerprint: <hex>``) do not match and are
#: deliberately ignored — their fingerprints cannot be recomputed.
_FINGERPRINT_LINE_RE = re.compile(
    r"^Audit content fingerprint \(v(\d+)\): (\S+)\s*$"
)


def _content_fingerprint_prefix(schema: int) -> str:
    """Report-marker prefix for a declared fingerprint *schema*.

    Returns the ``Audit content fingerprint (v<schema>): `` line prefix for a
    schema in the accepted set; a value outside the set raises ``ValueError``
    rather than silently matching the wrong formula (SA-0MX1TWA02003XA6F).
    """
    try:
        return AUDIT_CONTENT_FINGERPRINT_PREFIXES[int(schema)]
    except (KeyError, TypeError, ValueError):
        raise ValueError(
            f"unsupported fingerprint schema {schema!r}; expected one of "
            f"{sorted(_AUDIT_CONTENT_FINGERPRINT_SCHEMAS)}"
        ) from None


def _extract_content_fingerprint(report_text: str) -> tuple[int, str] | None:
    """Extract a declared content fingerprint from a persisted audit report.

    The fingerprint is stored as a versioned metadata line in the report:
    ``Audit content fingerprint (v<schema>): <sha256-hex>`` for each accepted
    schema (2 = item-data-only formula, 3 = criterion-aware,
    SA-0MX1TWA02003XA6F). Returns ``(declared_schema, digest)`` for ANY
    versioned line found — including a declaration outside the accepted set,
    which the caller rejects rather than trusting — and ``None`` when the
    report carries no versioned line. Unversioned legacy lines
    (``Audit content fingerprint: <hex>``) written by earlier formulas are
    **not** returned: their fingerprints cannot be recomputed, so ``None``
    lets the caller fall through to the time-gate floor instead of triggering
    a mass re-audit.
    """
    if not report_text:
        return None
    for line in report_text.splitlines():
        match = _FINGERPRINT_LINE_RE.match(line.strip())
        if match:
            return int(match.group(1)), match.group(2)
    return None


def _resolve_stored_content_fingerprint(
    raw_output: str, audit: dict | None,
) -> tuple[int, str] | None:
    """Resolve a stored audit's content fingerprint for the reuse gates.

    Two storage shapes must both be honoured (SA-0MWWE4XQ8005WM3C):

    * **Runner-persisted** reports embed an authoritative versioned line
      (``Audit content fingerprint (vN): <digest>``); that embedded line is
      always used first and keeps the strict v2/v3 content gate unchanged.
    * **Session-persisted** reports written with the documented
      ``wl audit-set <child> --ready-to-close <yes|no> --audit-file <report>``
      command carry **no** embedded line, but ``wl`` stores the item's
      schema-2 content digest over its own title + description in the audit
      RECORD (``audit-show --json`` → ``audit.fingerprint``). Read that as an
      **additive fallback** so a serviced in-main-slot child verdict is
      reused instead of being re-screened and clobbered.

    A report with neither an embedded line nor a record digest stays
    fingerprint-less, preserving the legacy time-gate floor exactly as
    before. Returns ``(schema, digest)`` or ``None``.
    """
    declared = _extract_content_fingerprint(raw_output)
    if declared is not None:
        return declared
    if not isinstance(audit, dict):
        return None
    record_fp = audit.get("fingerprint")
    if not isinstance(record_fp, str) or not record_fp:
        return None
    # ``wl audit-set`` computes its digest from the item's title + description
    # only — the schema-2 formula. Honour an explicit schema if a future
    # ``wl`` records one, but default to schema 2 (the documented formula).
    record_schema = audit.get("fingerprintSchema")
    if (not isinstance(record_schema, int)
            or record_schema not in _AUDIT_CONTENT_FINGERPRINT_SCHEMAS):
        record_schema = 2
    return record_schema, record_fp


def cmd_check_freshness(issue_id: str,
                        worklog_dir: str | None = None) -> int:
    """Report whether a work item's stored audit is still fresh — read-only.

    Read-only companion to the audit pipeline (SA-0MUOO5W8J001DYTI): it never
    runs an audit and never mutates the worklog. It reuses the runner's own
    freshness gate (:func:`_check_audit_freshness`) so callers (e.g. the ship
    release gates) can consume the persisted content fingerprint without
    duplicating the fingerprint logic in another language.

    Prints a single JSON object::

        {"workItemId", "fresh", "hasFingerprint", "auditedAt", "reason"}

    Always exits 0 (fresh/stale/absent are all valid results); a lookup
    failure is reported as ``fresh: false`` with the reason so the caller can
    fail open to the normal time gate.
    """
    runner = _default_runner
    audited_at = None
    has_fingerprint = False
    try:
        data = _run_wl(runner, ["wl", "audit-show", issue_id, "--json"],
                       worklog_dir=worklog_dir)
        audit = data.get("audit") if isinstance(data, dict) else None
        declared = None
        if isinstance(audit, dict):
            audited_at = audit.get("auditedAt")
            declared = _extract_content_fingerprint(
                audit.get("rawOutput") or ""
            )
        # An out-of-set declaration is not a fingerprint the probe can trust
        # (it cannot be recomputed with a known formula): ``hasFingerprint``
        # stays False and the reason names the rejection.
        has_fingerprint = (
            declared is not None
            and declared[0] in _AUDIT_CONTENT_FINGERPRINT_SCHEMAS
        )
        fresh_report = _check_audit_freshness(runner, issue_id,
                                              worklog_dir=worklog_dir)
        fresh = fresh_report is not None
        if fresh:
            reason = ("content fingerprint unchanged" if has_fingerprint
                      else "within freshness window")
        elif not audited_at:
            reason = "no stored audit"
        elif has_fingerprint:
            reason = "content changed"
        elif declared is not None:
            reason = "declared fingerprint schema unsupported"
        else:
            reason = "stale (legacy audit, time gate)"
    except RuntimeError as exc:
        fresh = False
        reason = f"freshness check failed: {exc}"

    print(json.dumps({
        "workItemId": issue_id,
        "fresh": fresh,
        "hasFingerprint": has_fingerprint,
        "auditedAt": audited_at,
        "reason": reason,
    }))
    return 0


def _normalise_repo_path(path: str) -> str:
    """Normalise a git-reported or Key-Files path for comparison.

    Strips surrounding whitespace/backticks/quotes and a leading ``./`` so
    the same file resolved from ``git log --name-only`` (which may quote
    paths containing special characters) and from the description's Key
    Files section compares equal (SA-0MSPZDALB000S18P).
    """
    p = (path or "").strip().strip("`").strip()
    if len(p) >= 2 and p[0] == '"' and p[-1] == '"':
        p = p[1:-1]
    p = p.replace("\\\"", '"').replace("\\\\", "\\")
    while p.startswith("./"):
        p = p[2:]
    return p.strip()


def _extract_comment_commit_hashes(comments: Sequence[dict] | None) -> list[str]:
    """Extract candidate commit shas recorded in a work item's comments.

    The implement skill records each change's commit hash in a comment on the
    item; this parses every 7-40 hex-char token from the comment text, mirroring
    the merge gate's reference extraction (``_resolve_item_commits``). The
    candidates are de-duplicated (case-folded) and sorted; they are validated
    against git when resolved, so stray hex-looking tokens are harmless.
    Returns an empty list when there are no comments (SA-0MSPZDALB000S18P).
    """
    if not comments:
        return []
    shas: set[str] = set()
    for comment in comments:
        text = comment.get("comment", "") if isinstance(comment, dict) else str(comment)
        for match in _COMMIT_SHA_RE.finditer(text or ""):
            shas.add(match.group(0).lower())
    return sorted(shas)


def _resolve_touched_files(runner: Runner, issue_id: str,
                           worklog_dir: str | None = None,
                           work_item: dict | None = None,
                           comments: Sequence[dict] | None = None) -> list[str] | None:
    """Resolve the set of repository paths a work item touched.

    The set is the union of (SA-0MSPZDALB000S18P):

    1. files in commits whose message references the work item id
       (``git log --all --fixed-strings --grep=<id> --name-only``) — the
       primary source, because the implement-skill commit convention embeds
       the item id in every commit message (``<WIP-id>: <summary>``);
    2. files in commits whose hashes are recorded in the item's *comments*
       (the implement skill records each change's commit hash there) — a
       best-effort safety net for commits whose message lacks the id;
    3. the ``Key Files`` entries parsed from the description.

    Paths are normalised, de-duplicated, and sorted. Returns ``None`` (the
    fail-open signal for callers) when the set cannot be determined: git is
    unavailable / the ``git log`` call fails, or no paths are recorded. An
    empty set is never returned: ``None`` tells callers the scope could not be
    determined so they skip the scan rather than fall back to a whole-repo
    scan (fail stale, never fail fresh).

    **Retained for the file-scope manifest.** The content fingerprint is
    item-data-only and no longer consults this resolver; it remains the
    source of an item's committed touched files for the Phase-2 file-scope
    manifest and the code-quality scope resolution (SA-0MUI5ZYO6002W3KD).
    This function stays a pure resolver — the comment source contributes only
    when *comments* is supplied; callers that pass them
    (``_resolve_file_scope``) get the extra safety net, while the Phase-2
    manifest relies on the grep + Key Files sources, which is stable for its
    use.

    *work_item* may be passed in to reuse an already-fetched item; when
    omitted it is fetched via ``wl show``.
    """
    if work_item is None:
        try:
            data = _run_wl(runner, ["wl", "show", issue_id, "--json"],
                           worklog_dir=worklog_dir)
        except Exception:  # noqa: BLE001 -- fail open on any wl/runner failure
            return None
        work_item = data.get("workItem", {}) if isinstance(data, dict) else {}
    description = work_item.get("description", "") or ""

    # An empty item id cannot be grepped: ``--grep=`` would match every
    # commit. Emit only the Key Files source (or fail open) instead.
    issue_id = (issue_id or "").strip()

    paths: set[str] = set()

    # (1) Files in commits referencing the work item id. One git call.
    if issue_id:
        try:
            proc = runner([
                "git", "log", "--all", "--fixed-strings",
                f"--grep={issue_id}", "--name-only",
                f"--format={_TOUCHED_FILES_COMMIT_MARKER}%H",
            ])
        except Exception:  # noqa: BLE001 -- git unavailable ⇒ fail open
            return None
        if proc.returncode != 0:
            return None  # git unavailable / not a repository ⇒ fail open
        for line in proc.stdout.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(_TOUCHED_FILES_COMMIT_MARKER):
                continue
            normalised = _normalise_repo_path(stripped)
            if normalised:
                paths.add(normalised)

    # (2) Comment-recorded commit hashes (best-effort; one batched git call).
    #     A failure here is swallowed — the grep + Key Files sources still
    #     determine the set, and erring toward extra paths keeps the gate
    #     fail-stale (SA-0MSPZDALB000S18P).
    recorded_shas = _extract_comment_commit_hashes(comments)
    if recorded_shas:
        try:
            proc = runner([
                "git", "log", "--no-walk", "--name-only", "--format=",
                *recorded_shas,
            ])
        except Exception:  # noqa: BLE001 -- best-effort source
            proc = None
        if proc is not None and proc.returncode == 0:
            for line in proc.stdout.splitlines():
                normalised = _normalise_repo_path(line)
                if normalised:
                    paths.add(normalised)

    # (3) Key Files from the description.
    for key_file in _extract_key_files(description):
        normalised = _normalise_repo_path(key_file)
        if normalised:
            paths.add(normalised)

    if not paths:
        return None  # cannot determine the touched set ⇒ fail open
    return sorted(paths)


def _compute_content_fingerprint(runner: Runner, issue_id: str,
                                 worklog_dir: str | None = None,
                                 work_item: dict | None = None,
                                 schema: int | None = None,
                                 acceptance_criteria: list[dict] | None = None,
                                 ) -> str | None:
    """Compute the content fingerprint from the work item's OWN data only.

    The fingerprint is a sha256 hex digest of the canonical JSON payload,
    serialised with ``sort_keys=True`` (exactly the keys below):

    * schema 2: ``{"schema": 2, "title_hash": <sha256(title)>,
      "description_hash": <sha256(description)>}`` — the legacy
      item-data-only payload, reproduced byte for byte for stored ``(v2)``
      audits.
    * schema 3 (default): the schema-2 payload plus the ordered
      ``acceptance_criteria`` rows ``{"id", "position", "text", "status"}``
      (SA-0MX1TWA02003XA6F), so a re-worded, re-ordered or re-statused
      criterion invalidates a stored audit exactly as a description edit
      does.

    The description contains the Key Files section, so it is covered by
    ``description_hash`` in both schemas; no comment-derived input and no
    repository state are hashed. The computation performs **zero git
    invocations** — it never calls the touched-file resolvers or any ``git``
    subprocess — so only a change to this work item's own title/description
    (and, under schema 3, AC rows) invalidates a stored audit
    (SA-0MVIDI8E00063OOP). Unrelated commits, working-tree changes,
    touched-file edits, comments and lifecycle-field changes never do.

    *schema* selects the formula; ``None`` (the default) uses the newest
    accepted schema. A value outside the accepted set returns ``None`` (fail
    open) — the caller must never accept an unknown formula.

    *work_item* may be passed in to avoid a redundant ``wl show`` when the
    caller already fetched the item (SA-0MSL1Z7E9005TLBA); when omitted it is
    fetched via ``wl show <id> --json``. *acceptance_criteria* mirrors it for
    the schema-3 rows: a caller that already read the AC table passes the
    rows to avoid a second subprocess; when omitted, the rows are read
    read-only through ``shared.tree_coverage.fetch_acceptance_criteria``
    (table first, prose fallback — prose rows hash with ``id``/``status``
    ``None``; no rows hash as the empty list; either is deterministic). Any
    AC-read failure fails open to ``None``. A missing/garbage title or
    description still yields a deterministic hash (empty string for missing,
    canonical JSON for non-string values).

    Returns the sha256 hex digest, or ``None`` (fail open → the caller re-runs
    the full audit pipeline) ONLY when the work item cannot be fetched
    (``wl show`` failure), the AC rows cannot be read, the schema is
    out-of-set, or the payload cannot be built.
    """
    if schema is None:
        schema = _AUDIT_CONTENT_FINGERPRINT_SCHEMA
    if schema not in _AUDIT_CONTENT_FINGERPRINT_SCHEMAS:
        return None
    if work_item is None:
        if not issue_id:
            return None
        try:
            data = _run_wl(runner, ["wl", "show", issue_id, "--json"],
                           worklog_dir=worklog_dir)
        except Exception:  # noqa: BLE001 -- fail open on any wl/runner failure
            return None
        if not isinstance(data, dict) or data.get("success") is False:
            return None
        work_item = data.get("workItem")
        if not isinstance(work_item, dict):
            return None
    try:
        title = _fingerprint_text(work_item.get("title"))
        description = _fingerprint_text(work_item.get("description"))
        payload = {
            "schema": schema,
            "title_hash": hashlib.sha256(title.encode("utf-8")).hexdigest(),
            "description_hash": hashlib.sha256(
                description.encode("utf-8")).hexdigest(),
        }
        if schema == 3:
            payload["acceptance_criteria"] = _fingerprint_ac_rows(
                runner, issue_id, worklog_dir=worklog_dir,
                acceptance_criteria=acceptance_criteria,
            )
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True).encode("utf-8")
        ).hexdigest()
    except Exception:  # noqa: BLE001 -- payload build failure → fail open
        return None


def _fingerprint_ac_rows(runner: Runner, issue_id: str, *,
                         worklog_dir: str | None = None,
                         acceptance_criteria: list[dict] | None = None
                         ) -> list[dict]:
    """Ordered ``{id, position, text, status}`` rows for the schema-3 payload.

    Uses the caller's prefetched rows when given (mirroring ``work_item=``,
    SA-0MX1TWA02003XA6F); otherwise reads them read-only through
    ``shared.tree_coverage.fetch_acceptance_criteria`` (table first, prose
    fallback — never a write command). Any read failure raises; the caller
    catches it and fails open to ``None`` so a criterion-blind digest is
    never produced.
    """
    if acceptance_criteria is None:
        acceptance_criteria = fetch_acceptance_criteria(
            issue_id, runner=runner, worklog_dir=worklog_dir,
        )
    return [
        {
            "id": row.get("id"),
            "position": row.get("position"),
            "text": _fingerprint_text(row.get("text")),
            "status": row.get("status"),
        }
        for row in acceptance_criteria
    ]


def _fingerprint_text(value: object) -> str:
    """Coerce a work-item field to a deterministic string for hashing.

    Strings pass through; ``None`` becomes the empty string; other values are
    canonicalised via JSON (``sort_keys=True``) so a garbage title/description
    still yields a deterministic hash, falling back to the type name for
    non-JSON-able objects.
    """
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, sort_keys=True)
    except (TypeError, ValueError):
        return type(value).__name__


def _default_parent_timeout(n_children: int) -> int:
    """Compute the default cumulative elapsed-time guard (seconds).

    Scales with the number of active children so a multi-child parent gets a
    realistic default budget: ``PARENT_TIMEOUT_DEFAULT + n_children x
    PARENT_TIMEOUT_PER_CHILD``. A single-child parent keeps a ~710s budget and
    a 10-child parent gets ~6,110s instead of the old fixed 110s that skipped
    every child after the parent Phase 1 call. Explicit ``--parent-timeout``
    / ``AUDIT_PARENT_TIMEOUT`` overrides replace this computed value entirely.
    """
    return PARENT_TIMEOUT_DEFAULT + n_children * PARENT_TIMEOUT_PER_CHILD


# ---------------------------------------------------------------------------
# Budget baseline derivation (SA-0MU32T6O0001UALR)
# ---------------------------------------------------------------------------
_PER_CALL_TIMING_RE = re.compile(
    r"Per-call timing: "
    r"issue_id=(\S+) "
    r"context=(\S+) "
    r"elapsed_seconds=([\d.]+)"
)
"""Regex to parse ``Per-call timing:`` debug-log lines emitted by
``_maybe_log_debug_info``. Captures (issue_id, context, elapsed_seconds)."""


def _parse_per_call_timing_lines(
    timing_lines: list[str],
) -> dict[str, list[float]]:
    """Parse ``Per-call timing:`` lines into per-context elapsed seconds.

    Args:
        timing_lines: Lines from stderr/debug output matching the
            ``Per-call timing:`` format.

    Returns:
        A ``dict`` mapping *context* (e.g. ``phase1_parent``,
        ``phase2_deep``) to a list of elapsed-second floats collected
        across all matching lines.

    Example::

        >>> lines = [
        ...     "Per-call timing: issue_id=SA-1 context=phase1_parent elapsed_seconds=12.34",
        ...     "Per-call timing: issue_id=SA-2 context=phase2_deep elapsed_seconds=45.67",
        ...     "Per-call timing: issue_id=SA-3 context=phase1_parent elapsed_seconds=15.21",
        ... ]
        >>> result = _parse_per_call_timing_lines(lines)
        >>> result["phase1_parent"]
        [12.34, 15.21]
        >>> result["phase2_deep"]
        [45.67]
    """
    result: dict[str, list[float]] = {}
    for line in timing_lines:
        match = _PER_CALL_TIMING_RE.search(line)
        if match:
            context = match.group(2)
            elapsed = float(match.group(3))
            result.setdefault(context, []).append(elapsed)
    return result


def _derive_budget_baseline(
    timing_lines: list[str],
    safety_margin: float = 1.5,
) -> dict[str, dict]:
    """Derive right-sized per-phase budgets from measured timing data.

    Parses ``Per-call timing:`` debug-log lines, computes the p50 and p95
    per audit phase (context), applies a safety margin to the p95, and
    returns a budget model summary.

    Args:
        timing_lines: Lines from stderr/debug output matching the
            ``Per-call timing:`` format.
        safety_margin: Multiplier applied to p95 to derive the per-call
            budget. Default 1.5 (p95 + 50 % headroom).

    Returns:
        A ``dict`` keyed by context with values::

            {
                "context": str,
                "count": int,
                "p50": float,
                "p95": float,
                "budget": float,  # p95 * safety_margin
                "mean": float,
                "min": float,
                "max": float,
            }

    If there are fewer than two samples for a phase, p95 falls back to the
    max value (single-sample case).

    Budget derivation formula::

        budget = p95_per_phase × safety_margin

    The parent-process budget is derived as::

        parent_budget = PARENT_TIMEOUT_DEFAULT + sum(derived budgets)

    This replaces the previous inconsistent ad-hoc values (~120s, 900s,
    1500s, 3110s) with a single right-sized derivation based on measured
    per-call timing data.
    """
    parsed = _parse_per_call_timing_lines(timing_lines)
    if not parsed:
        return {}

    result: dict[str, dict] = {}
    for context, elapsed_list in sorted(parsed.items()):
        n = len(elapsed_list)
        p50 = statistics.median(elapsed_list)
        if n >= 2:
            # Nearest-rank method for p95
            sorted_vals = sorted(elapsed_list)
            rank = math.ceil(0.95 * n)
            p95 = sorted_vals[min(rank - 1, n - 1)]
        else:
            p95 = elapsed_list[0]
        budget = round(p95 * safety_margin, 2)
        result[context] = {
            "count": n,
            "p50": round(p50, 2),
            "p95": round(p95, 2),
            "budget": budget,
            "mean": round(statistics.mean(elapsed_list), 2),
            "min": round(min(elapsed_list), 2),
            "max": round(max(elapsed_list), 2),
        }
    return result


BUDGET_SAFE_MARGIN_DEFAULT = 1.5
"""Default safety margin multiplier applied to p95 per-phase latency to
derive the per-call budget. A value of 1.5 means the budget covers 95 % of
observed calls with a 50 % headroom (SA-0MU32T6O0001UALR)."""


def _resolve_max_child_audits(cli_value: int | None = None) -> int:
    """Resolve the per-run cap on auto-triggered recursive child audits.

    Precedence:
      1. ``--max-child-audits`` CLI flag (explicit override)
      2. ``AUDIT_MAX_CHILD_AUDITS`` environment variable (positive integer)
      3. ``_DEFAULT_MAX_CHILD_AUDITS``

    An invalid env value (non-positive integer) is ignored with a warning so
    a misconfigured environment cannot break the audit run.
    """
    if cli_value is not None:
        if cli_value < 1:
            print(
                f"Warning: invalid --max-child-audits value {cli_value}; "
                f"using the default cap ({_DEFAULT_MAX_CHILD_AUDITS})",
                file=sys.stderr,
            )
            return _DEFAULT_MAX_CHILD_AUDITS
        return cli_value
    env_value = os.environ.get(AUDIT_MAX_CHILD_AUDITS_ENV)
    if env_value:
        try:
            parsed = int(env_value)
            if parsed < 1:
                raise ValueError
            return parsed
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_MAX_CHILD_AUDITS_ENV} value "
                f"{env_value!r}; using the default cap "
                f"({_DEFAULT_MAX_CHILD_AUDITS})",
                file=sys.stderr,
            )
    return _DEFAULT_MAX_CHILD_AUDITS


def _resolve_max_citations_per_ac(cli_value: int | None = None) -> int:
    """Resolve the max file:line citations per AC for Phase 2 deep prompts.

    Precedence:
      1. ``--max-citations-per-ac`` CLI flag (explicit override)
      2. ``_DEFAULT_MAX_CITATIONS_PER_AC`` (5)

    An invalid value (non-positive integer) fails closed to the default with
    a warning so a bad value cannot break the audit run (mirrors
    ``_resolve_max_child_audits``; LP-0MSQ32WM5000NCB7 AC1/AC6).
    """
    if cli_value is not None:
        if cli_value < 1:
            print(
                f"Warning: invalid --max-citations-per-ac value {cli_value}; "
                f"using the default cap ({_DEFAULT_MAX_CITATIONS_PER_AC})",
                file=sys.stderr,
            )
            return _DEFAULT_MAX_CITATIONS_PER_AC
        return cli_value
    return _DEFAULT_MAX_CITATIONS_PER_AC


def _max_citations_prompt_snippet(max_citations: int) -> str:
    """Build the Phase-2 evidence citation-cap instruction.

    Injected into all three deep-analysis prompts (parent ``phase2_deep``,
    child ``phase2_child``, batch ``phase2_batch``) so evidence-JSON
    generation is bounded while every AC keeps at least one specific
    file:line reference (LP-0MSQ32WM5000NCB7 AC1/AC4). Prompt-level only:
    never mutates parsed evidence or verdicts; the canonical report format
    is untouched.
    """
    return (
        f"EVIDENCE SCOPE — For each criterion, cite AT MOST "
        f"{max_citations} specific file:line references as evidence "
        f"(minimum 1). Prefer fewer, stronger references over exhaustive "
        f"lists; this bound keeps deep analysis fast.\n"
    )


def _resolve_parent_timeout(cli_value: int | None) -> int | None:
    """Resolve an explicit cumulative elapsed-time guard override (seconds).

    Precedence:
      1. ``--parent-timeout`` CLI flag (explicit override)
      2. ``AUDIT_PARENT_TIMEOUT`` environment variable (seconds)
      3. ``None`` — no override: ``cmd_issue`` computes a default guard that
         scales with the number of active children
         (``_default_parent_timeout(N)``).

    An invalid ``AUDIT_PARENT_TIMEOUT`` value (non-integer) is ignored with a
    warning so a misconfigured environment cannot break the audit run.
    """
    if cli_value is not None:
        return int(cli_value)
    env_value = os.environ.get(AUDIT_PARENT_TIMEOUT_ENV)
    if env_value:
        try:
            return int(env_value)
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_PARENT_TIMEOUT_ENV} value {env_value!r}; "
                "using the scaled default guard "
                f"({PARENT_TIMEOUT_DEFAULT}s + N x {PARENT_TIMEOUT_PER_CHILD}s)",
                file=sys.stderr,
            )
    return None


def _resolve_effective_timeout(cli_timeout: int | None) -> int | None:
    """Resolve the effective per-call Pi timeout in seconds.

    Precedence:
      1. ``--timeout`` CLI flag (explicit override)
      2. ``AUDIT_PI_TIMEOUT`` environment variable (seconds)
      3. ``None`` — falls back to ``CALL_PI_TIMEOUT`` inside ``_call_pi``

    An invalid ``AUDIT_PI_TIMEOUT`` value (non-integer) is ignored with a
    warning so a misconfigured environment cannot break the audit run.
    """
    if cli_timeout is not None:
        return cli_timeout
    env_value = os.environ.get(AUDIT_PI_TIMEOUT_ENV)
    if env_value:
        try:
            return int(env_value)
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_PI_TIMEOUT_ENV} value {env_value!r}; "
                "using default timeout",
                file=sys.stderr,
            )
    return None


def _resolve_child_screen_timeout(cli_timeout: int | None) -> int | None:
    """Resolve the per-call budget for child Phase-1 AC-review screens.

    Precedence:
      1. ``--child-screen-timeout`` CLI flag (explicit override)
      2. ``AUDIT_CHILD_SCREEN_TIMEOUT`` environment variable (seconds)
      3. ``None`` — falls back to ``_CHILD_SCREEN_TIMEOUT_DEFAULT`` (1080 s,
         derived from measured p95 x 2) inside ``_call_pi`` for child screens

    An invalid value (non-integer) is ignored with a warning so a
    misconfigured environment cannot break the audit run.
    """
    if cli_timeout is not None:
        return cli_timeout
    env_value = os.environ.get(AUDIT_CHILD_SCREEN_TIMEOUT_ENV)
    if env_value:
        try:
            return int(env_value)
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_CHILD_SCREEN_TIMEOUT_ENV} value {env_value!r}; "
                "using default child-screen timeout",
                file=sys.stderr,
            )
    return None


def _resolve_parent_screen_timeout(cli_timeout: int | None) -> int | None:
    """Resolve the per-call budget for the parent Phase-1 AC screen.

    Precedence:
      1. ``--parent-screen-timeout`` CLI flag (explicit override)
      2. ``AUDIT_PARENT_SCREEN_TIMEOUT`` environment variable (seconds)
      3. ``None`` — falls back to ``_PARENT_SCREEN_TIMEOUT_DEFAULT`` (1080 s,
         the shared measured right-sized screening budget, derived as
         ``ceil(p95 x 2)`` — SA-0MVJ3Q662006RDJR) inside ``_call_pi`` for
         parent screens

    An invalid value (non-integer) is ignored with a warning so a
    misconfigured environment cannot break the audit run.
    """
    if cli_timeout is not None:
        return cli_timeout
    env_value = os.environ.get(AUDIT_PARENT_SCREEN_TIMEOUT_ENV)
    if env_value:
        try:
            return int(env_value)
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_PARENT_SCREEN_TIMEOUT_ENV} value {env_value!r}; "
                "using default parent-screen timeout",
                file=sys.stderr,
            )
    return None


def _resolve_stall_timeout() -> int:
    """Resolve the in-process stall-abort threshold in seconds.

    Precedence:
      1. ``AUDIT_STALL_TIMEOUT`` environment variable (seconds)
      2. ``_STALL_TIMEOUT_DEFAULT`` (600)

    An invalid value (non-integer) is ignored with a warning so a
    misconfigured environment cannot break the audit run.
    """
    env_value = os.environ.get(AUDIT_STALL_TIMEOUT_ENV)
    if env_value:
        try:
            return int(env_value)
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_STALL_TIMEOUT_ENV} value {env_value!r}; "
                "using default stall timeout",
                file=sys.stderr,
            )
    return _STALL_TIMEOUT_DEFAULT


def _green_run_prompt_block(sha: str) -> str:
    """Build the GREEN-RUN attestation block injected into audit prompts.

    The block tells the model that the operator attests the full project test
    suite passed at *sha* (the audited HEAD), so execution-dependent criteria
    (e.g. 'full test suite passes') MAY be marked met based on that
    attestation — while the read-only mandate otherwise remains in force and
    the suite must NOT be executed. Returns a string ending in a blank line
    so callers can splice it between existing prompt sections.
    """
    return (
        "GREEN-RUN ATTESTATION — The operator attests the full project test "
        f"suite passed at commit {sha} (== current HEAD). "
        "Execution-dependent criteria (e.g. 'full test suite passes') MAY be "
        "marked met based on this attestation. The audit runner manages test "
        "execution: Do NOT execute tests yourself — the runner decides when "
        "the suite runs. Do NOT execute any other state-modifying command "
        "(wl, git, …) — the read-only mandate otherwise remains in force.\n\n"
    )


def _resolve_green_run_value(cli_value: str | None) -> str | None:
    """Resolve the raw green-run value (exact sha or ``HEAD`` alias).

    Precedence:
      1. ``--green-run`` CLI flag (explicit override)
      2. ``AUDIT_GREEN_RUN`` environment variable
      3. ``None`` — no attestation

    Empty/whitespace-only values are treated as unset.
    """
    if cli_value is not None:
        return cli_value.strip() or None
    env_value = os.environ.get(AUDIT_GREEN_RUN_ENV, "")
    return env_value.strip() or None


def _resolve_audited_head(runner: Runner) -> str | None:
    """Resolve the audited HEAD commit sha via ``git rev-parse HEAD``.

    Returns the full sha, or ``None`` when git is unavailable / the runner
    fails (graceful fallback — a missing HEAD simply means no attestation is
    accepted; execution-dependent ACs stay partial).
    """
    try:
        proc = runner(["git", "rev-parse", "HEAD"])
    except Exception:  # noqa: BLE001 -- git is best-effort for the attestation
        return None
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _resolve_green_run_attestation(
    cli_value: str | None, runner: Runner,
) -> tuple[str | None, str | None]:
    """Resolve and validate the operator-attested green test run.

    Returns ``(prompt_block, attested_sha)``. Both are ``None`` when there is
    no attestation (no flag/env) or when the attestation cannot be validated:
    a mismatched sha, an unresolvable ``HEAD`` alias, or git being unavailable
    all print a clear error to stderr and yield NO attestation — so
    execution-dependent ACs stay partial (never silently accepted).
    """
    value = _resolve_green_run_value(cli_value)
    if value is None:
        return None, None

    head_sha = _resolve_audited_head(runner)
    if head_sha is None:
        print(
            f"Error: --green-run/AUDIT_GREEN_RUN value {value!r} cannot be "
            "verified: the audited HEAD could not be resolved (git "
            "unavailable or not a git repository). No attestation accepted — "
            "execution-dependent acceptance criteria stay partial.",
            file=sys.stderr,
        )
        return None, None

    if value == "HEAD" or value == head_sha:
        return _green_run_prompt_block(head_sha), head_sha

    print(
        f"Error: --green-run/AUDIT_GREEN_RUN value {value!r} does not match "
        f"the audited HEAD {head_sha!r}. Attestation rejected — "
        "execution-dependent acceptance criteria stay partial. Re-run with "
        "the exact HEAD sha or the alias 'HEAD'.",
        file=sys.stderr,
    )
    return None, None


def _auto_green_run_prompt_block(sha: str) -> str:
    """Build the AUTO-VERIFIED full-suite block injected into audit prompts.

    The block tells the model that a full test-suite run at *sha* (the audited
    HEAD) was verified green from the per-repo test cache via a READ-ONLY
    query (``query_cached`` never executes anything), and that the cached
    entries are full-**scope** runs (a ``changed``-scope partial run is
    rejected as evidence — SA-0MT6CEO700058ZEN), so execution-dependent
    criteria (e.g. 'full test suite passes') MAY be marked met based on that
    verified cached result — while the read-only mandate otherwise remains in
    force and the suite must NOT be executed. Returns a string ending in a
    blank line so callers can splice it between existing prompt sections.
    """
    return (
        f"{AUTO_GREEN_RUN_BLOCK_HEADER} — A cached full test-suite run at "
        f"commit {sha} (== current HEAD) was verified green from the per-repo "
        "test cache (read-only query; the audit never executes the suite on "
        "this path), and the cached entry's scope is verified as full "
        "(partial changed-scope runs are rejected as evidence). "
        "Execution-dependent criteria (e.g. 'full test suite passes') MAY be "
        "marked met based on this verified cached result. The audit runner "
        "manages test execution: Do NOT execute tests yourself — the runner "
        "decides when the suite runs. Do NOT execute any other "
        "state-modifying command (wl, git, …) — the read-only mandate "
        "otherwise remains in force.\n\n"
    )


# ---------------------------------------------------------------------------
# Full-suite cache classification (shared by the automatic verification path,
# SA-0MSIU5HFI0024D7W / F4 SA-0MSTN8CWM003AAU9)
# ---------------------------------------------------------------------------

# Classification statuses returned by _classify_full_suite_cache.
_FULL_SUITE_CACHE_GREEN = "green"
_FULL_SUITE_CACHE_MISS = "miss"
_FULL_SUITE_CACHE_RED = "red"
_FULL_SUITE_CACHE_ERROR = "error"
# No suite command is resolvable for this project (no pytest config, no
# node suite dirs, no npm test script, no .pi/test-config.json). Introduced
# with F2 (SA-0MSTMYE79006NA61): once full_suite_commands stops emitting the
# phantom pytest, an empty command set must NOT classify as vacuously green
# (parent AC3 — never ship a partial verdict with zero evidence).
_FULL_SUITE_CACHE_EMPTY = "empty"


def _classify_full_suite_cache(
    runner: Runner,
    cwd: str | Path | None = None,
    commands: list[str] | None = None,
) -> tuple[str, str | None, list[str]]:
    """Classify the read-only full-suite cache state at *cwd*.

    Queries the per-repo test cache (``query_cached``) for each command in
    the canonical full-suite set at *cwd* (default ``TARGET_PROJECT_ROOT``)
    — never executing anything, so the audit's read-only mandate is preserved
    unconditionally (SA-0MSIU5HFI0024D7W). *commands* overrides the set; the
    default is ``full_suite_commands`` — already node-dir-aware
    (SA-0MSJELL44009XYIL), so a repo without tests/node is never asked
    about a phantom tests/node command.

    **Scope filtering**: a cached entry is accepted as full-suite evidence
    only when its recorded ``scope`` is ``"full"`` (entries recorded by
    scope-aware runs before this check, or by historical runs, default to
    ``"full"`` — see ``test_cache`` module docs). A ``changed``-scope entry
    (a partial run) is rejected and reported as a MISS so the F3
    auto-execution path reruns the suite for full evidence — a partial run
    must never satisfy a "full suite passes" criterion
    (SA-0MT6CEO700058ZEN AC1). In practice changed-scope runs already use
    distinct cache keys (different commands), so this is defense-in-depth
    against command-set convergence.

    Returns ``(status, head_sha, problems)``:

    - ``"green"`` — EVERY command has a cached entry at the audited git
      state within the cache TTL, AND every entry's exit code is 0, AND
      every entry's scope is ``"full"`` (``head_sha`` set, ``problems``
      empty).
    - ``"miss"``  — at least one command has NO cached entry at HEAD, or
      has only a ``changed``-scope (partial) entry (``head_sha`` set;
      ``problems`` name the offending commands). F3
      (SA-0MSTN5KRF0097TVP) auto-executes the suite on this state; F4
      (SA-0MSTN8CWM003AAU9) guarantees it never hard-blocks.
    - ``"red"``   — every command is cached at full scope but at least one
      entry exited non-zero (``head_sha`` set; ``problems`` name the failing
      commands). Keeps the historical partial + diagnostic behavior — never
      a block.
    - ``"error"`` — HEAD could not be resolved (``head_sha`` None). A cache
      query exception propagates to the caller, which decides fail-closed
      (``_resolve_auto_green_run``).
    - ``"empty"`` — no suite command is resolvable for this project
      (F2 AC4 single source of truth via ``full_suite_commands``). NEVER
      vacuously green: ``_resolve_auto_green_run`` fails closed (no
      evidence), and the audit proceeds with execution-dependent ACs
      partial + a documented reason (parent AC3 / F4 AC2 — never block).
    """
    head_sha = _resolve_audited_head(runner)
    if head_sha is None:
        return _FULL_SUITE_CACHE_ERROR, None, []

    project_root = Path(cwd or TARGET_PROJECT_ROOT).resolve()
    if commands is None:
        commands = full_suite_commands(project_root)
    if not commands:
        return _FULL_SUITE_CACHE_EMPTY, head_sha, [
            ("no suite commands resolvable for this project (no pytest config, "
             "no tests/{unit,node,cli} dirs, no npm test script); add "
             ".pi/test-config.json or run /skill:test at HEAD")
        ]
    problems: list[str] = []
    for command in commands:
        entry = query_cached(
            command, cwd=str(project_root), ttl=AUDIT_CACHE_TTL_SECONDS,
        )
        if entry is None:
            problems.append(
                f"no cached full-suite run for '{command}' at HEAD {head_sha}"
            )
        elif entry.get("scope", "full") != "full":
            # A partial (changed-scope) run is never full-suite evidence.
            # Report as a MISS so the caller auto-executes for full evidence
            # (F3) instead of accepting a partial run (SA-0MT6CEO700058ZEN).
            problems.append(
                f"cached run for '{command}' is changed-scope (partial); "
                f"full-suite evidence required at HEAD {head_sha}"
            )
        elif int(entry.get("exit_code", -1)) != 0:
            problems.append(
                f"cached full-suite run for '{command}' exited non-zero "
                f"({int(entry.get('exit_code'))})"
            )
    if not problems:
        return _FULL_SUITE_CACHE_GREEN, head_sha, []
    if any(
        p.startswith(("no cached full-suite run", "cached run for"))
        for p in problems
    ):
        return _FULL_SUITE_CACHE_MISS, head_sha, problems
    return _FULL_SUITE_CACHE_RED, head_sha, problems


def _auto_green_run_outcome(
    runner: Runner,
    cwd: str | Path | None = None,
) -> tuple[str | None, str | None, str]:
    """Resolve automatically-verified green full-suite evidence, read-only.

    Delegates the cache query to :func:`_classify_full_suite_cache` (the
    single source of truth shared across the execution-dependent verification
    paths) and maps the
    classification onto the historical contract. Same behavior as the
    historical :func:`_resolve_auto_green_run` (which remains a thin
    wrapper), plus the raw classification *status* so the caller can
    distinguish a cache MISS (F3 auto-execution trigger) from RED / ERROR /
    EMPTY (fail-open partial, no auto-execution — F3, SA-0MSTN5KRF0097TVP).

    Returns ``(prompt_block, head_sha, status)`` when the cache is GREEN
    (every suite command has a cached entry at the audited git state within
    the cache TTL AND every entry's exit code is 0). Otherwise prints a
    clear diagnostic to stderr — distinguishing a cache miss ('run
    /skill:test once to populate the cache') from a non-zero cached run
    ('suite is red; fix or attest with --green-run HEAD') — and returns
    ``(None, None, status)``, fail-closed: no evidence, the audit completes
    normally, and execution-dependent ACs stay partial.
    """
    try:
        status, head_sha, problems = _classify_full_suite_cache(runner, cwd=cwd)
        if status == _FULL_SUITE_CACHE_GREEN and head_sha is not None:
            return _auto_green_run_prompt_block(head_sha), head_sha, status
        if status == _FULL_SUITE_CACHE_EMPTY:
            print(
                "Automatic full-suite verification unavailable: no suite "
                "commands resolvable for this project (no pytest config, no "
                "tests/{unit,node,cli} dirs, no npm test script). Add "
                ".pi/test-config.json or run the suite at this commit. "
                "Execution-dependent criteria stay partial.",
                file=sys.stderr,
            )
            return None, None, status
        if head_sha is None:
            return None, None, status
        commands = full_suite_commands(Path(cwd or TARGET_PROJECT_ROOT).resolve())
        print(
            "Automatic full-suite verification unavailable: "
            f"{len(problems)} of {len(commands)} suite command(s) not "
            f"verifiably green at HEAD {head_sha}. " + "; ".join(problems)
            + ". Run the full suite once at this commit (/skill:test or "
            "run_tests.py --force) to populate the test cache, then re-audit "
            "— or attest manually with --green-run HEAD. Execution-dependent "
            "criteria stay partial.",
            file=sys.stderr,
        )
    except Exception as exc:  # noqa: BLE001 -- fail-closed: never crash the audit
        print(
            f"Automatic full-suite verification unavailable: {exc}. "
            "Execution-dependent criteria stay partial.",
            file=sys.stderr,
        )
        return None, None, _FULL_SUITE_CACHE_ERROR
    return None, None, status


# ---------------------------------------------------------------------------
# Herdr package-suite cache classification
# (WL-0MVHP5NTU009PA3I / SA-0MW133H3P008TNPQ)
# ---------------------------------------------------------------------------

# Classification statuses returned by _classify_herdr_suite_cache.
_HERDR_SUITE_CACHE_GREEN = "green"
_HERDR_SUITE_CACHE_MISS = "miss"
_HERDR_SUITE_CACHE_RED = "red"
_HERDR_SUITE_CACHE_ERROR = "error"
# The item's touched files include no packages/herdr/** path, so a herdr
# package-suite criterion is not applicable to it.
_HERDR_SUITE_CACHE_NOT_APPLICABLE = "not_applicable"
# The item touches packages/herdr/** but the project defines no herdr suite
# profile (neither --type herdr nor --group herdr), so there is nothing to
# query. Fail-open: no evidence, never a block.
_HERDR_SUITE_CACHE_EMPTY = "empty"


def _touches_herdr_suite(touched_files: Sequence[str] | None) -> bool:
    """Return True when any resolved touched path is under packages/herdr/.

    *touched_files* is the ``_resolve_touched_files`` result (committed paths
    plus Key Files). A missing/empty set means the touched set could not be
    determined, so herdr evidence is NOT applicable (fail-open: no evidence).
    """
    if not touched_files:
        return False
    for raw in touched_files:
        path = _normalise_repo_path(raw).replace("\\", "/")
        if path.startswith(HERDR_SUITE_PATH_PREFIXES):
            return True
    return False


def _resolve_herdr_suite_commands(
    project_root: str | Path | None = None,
) -> list[tuple[str, list[str]]]:
    """Return the project's herdr suite profiles as ``(test_type, commands)``.

    Both independent cache keys are resolved (``--type herdr`` and
    ``--group herdr``). A profile that is absent or malformed is simply
    skipped: the audit never fabricates herdr evidence from a broken config
    (fail-open — no evidence, never a block). Returns an empty list when the
    project defines no herdr suite profile at all.
    """
    root = Path(project_root or TARGET_PROJECT_ROOT).resolve()
    candidates: list[tuple[str, list[str]]] = []
    for test_type in HERDR_SUITE_TEST_TYPES:
        try:
            if test_type == "herdr":
                commands = resolve_type_commands(root, "herdr")
            else:
                commands = group_commands("herdr", root) or []
        except Exception:  # noqa: BLE001 -- absent/malformed profile => no evidence
            commands = []
        if commands:
            candidates.append((test_type, list(commands)))
    return candidates


def _classify_herdr_suite_cache(
    runner: Runner,
    touched_files: Sequence[str] | None,
    cwd: str | Path | None = None,
) -> tuple[str, str | None, list[str], list[str]]:
    """Classify the read-only herdr package-suite cache state at *cwd*.

    The herdr evidence path (WL-0MVHP5NTU009PA3I AC1) is scoped to work items
    whose resolved touched files include a ``packages/herdr/**`` path. For
    such an item it queries the per-repo test cache (``query_cached``, never
    executes) for the project's herdr suite commands under BOTH independent
    cache keys (``test_type="herdr"`` and ``test_type="group:herdr"``).

    Returns ``(status, head_sha, problems, cache_keys)``:

    - ``"not_applicable"`` — the touched files include no
      ``packages/herdr/**`` path (or the touched set is undetermined).
    - ``"empty"`` — herdr-touching, but the project defines no herdr suite
      profile (no ``--type herdr`` / ``--group herdr``).
    - ``"green"`` — at least one profile has a cached entry at the audited
      git state within ``AUDIT_CACHE_TTL_SECONDS``, every command of that
      profile exits 0, and every entry is ``scope="full"``. ``cache_keys``
      names the profiles that verified green.
    - ``"miss"`` — herdr-touching with resolvable profiles, but no profile is
      fully green and no cached entry is red (missing / changed-scope).
    - ``"red"`` — at least one cached herdr entry exited non-zero (and none
      is green).
    - ``"error"`` — the audited HEAD could not be resolved.

    This classification NEVER feeds the full-suite AC: a herdr entry is not
    full-suite evidence (AC2). The full-suite classifier is untouched.
    """
    if not _touches_herdr_suite(touched_files):
        return _HERDR_SUITE_CACHE_NOT_APPLICABLE, None, [], []

    head_sha = _resolve_audited_head(runner)
    if head_sha is None:
        return _HERDR_SUITE_CACHE_ERROR, None, [], []

    project_root = Path(cwd or TARGET_PROJECT_ROOT).resolve()
    candidates = _resolve_herdr_suite_commands(project_root)
    if not candidates:
        return _HERDR_SUITE_CACHE_EMPTY, head_sha, [
            (
                "the item touches packages/herdr/** but the project defines no "
                "herdr suite profile (--type herdr / --group herdr); run the "
                "herdr suite once via the test skill to populate the cache"
            ),
        ], []

    green_keys: list[str] = []
    problems: list[str] = []
    red = False
    for test_type, commands in candidates:
        profile_problems: list[str] = []
        for command in commands:
            entry = query_cached(
                command,
                cwd=str(project_root),
                ttl=AUDIT_CACHE_TTL_SECONDS,
                test_type=test_type,
            )
            if entry is None:
                profile_problems.append(
                    f"no cached {test_type} herdr suite run for '{command}' "
                    f"at HEAD {head_sha}"
                )
            elif entry.get("scope", "full") != "full":
                profile_problems.append(
                    f"cached {test_type} herdr suite run for '{command}' is "
                    f"changed-scope (partial); a full-scope run is required "
                    f"at HEAD {head_sha}"
                )
            elif int(entry.get("exit_code", -1)) != 0:
                red = True
                profile_problems.append(
                    f"cached {test_type} herdr suite run for '{command}' "
                    f"exited non-zero ({int(entry.get('exit_code'))})"
                )
        if profile_problems:
            problems.extend(profile_problems)
        else:
            green_keys.append(test_type)

    if green_keys:
        return _HERDR_SUITE_CACHE_GREEN, head_sha, [], green_keys
    if red:
        return _HERDR_SUITE_CACHE_RED, head_sha, problems, []
    return _HERDR_SUITE_CACHE_MISS, head_sha, problems, []


def _herdr_green_run_prompt_block(sha: str, cache_keys: Sequence[str]) -> str:
    """Build the HERDR SUITE GREEN RUN block injected into audit prompts.

    The block tells the model that a cached herdr package-suite run at *sha*
    (== the audited HEAD) was verified green READ-ONLY (``query_cached`` never
    executes), so an execution-dependent criterion explicitly about the herdr
    package suite MAY be marked met. It states explicitly that this evidence
    does NOT satisfy a "full test suite passes" criterion (WL-0MVHP5NTU009PA3I
    AC2). Returns a string ending in a blank line so callers can splice it
    between existing prompt sections.
    """
    keys = ", ".join(f"`{key}`" for key in cache_keys)
    return (
        f"{HERDR_SUITE_GREEN_RUN_BLOCK_HEADER} — A cached herdr package-suite "
        f"run at commit {sha} (== current HEAD) was verified green from the "
        f"per-repo test cache under {keys} (read-only query; the audit never "
        "executes the herdr suite on this path). An execution-dependent "
        "criterion explicitly about the HERDR PACKAGE SUITE (e.g. 'herdr "
        "suite passes') MAY be marked met based on this verified cached "
        "result. This evidence does NOT satisfy a 'full test suite passes' "
        "criterion — that still requires a full-suite cache entry "
        "(type 'full', scope 'full'). The audit runner manages test "
        "execution: Do NOT execute tests yourself. Do NOT execute any other "
        "state-modifying command (wl, git, …) — the read-only mandate "
        "otherwise remains in force.\n\n"
    )


def _auto_herdr_green_run_outcome(
    runner: Runner,
    touched_files: Sequence[str] | None,
    cwd: str | Path | None = None,
) -> tuple[str | None, str | None, str]:
    """Resolve automatically-verified herdr package-suite evidence, read-only.

    Delegates the cache query to :func:`_classify_herdr_suite_cache` and maps
    a GREEN classification onto the prompt block. Fail-closed on evidence: any
    non-green state (miss, red, empty, error, not-applicable) yields
    ``(None, None, status)`` — execution-dependent herdr criteria then stay
    partial and the audit proceeds normally (never blocks).
    """
    try:
        status, head_sha, problems, cache_keys = _classify_herdr_suite_cache(
            runner, touched_files, cwd=cwd,
        )
    except Exception as exc:  # noqa: BLE001 -- fail-closed: never crash the audit
        print(
            f"Automatic herdr suite verification unavailable: {exc}. "
            "Herdr execution-dependent criteria stay partial.",
            file=sys.stderr,
        )
        return None, None, _HERDR_SUITE_CACHE_ERROR

    if status == _HERDR_SUITE_CACHE_GREEN and head_sha is not None:
        return (
            _herdr_green_run_prompt_block(head_sha, cache_keys),
            head_sha,
            status,
        )
    if status in (
        _HERDR_SUITE_CACHE_MISS,
        _HERDR_SUITE_CACHE_RED,
        _HERDR_SUITE_CACHE_EMPTY,
    ):
        print(
            "Automatic herdr suite verification unavailable: "
            + "; ".join(problems)
            + ". Run the herdr suite once at this commit (run_tests.py "
            "--type herdr or --group herdr) to populate the cache, then "
            "re-audit. Herdr execution-dependent criteria stay partial.",
            file=sys.stderr,
        )
    return None, None, status


def _resolve_auto_green_run(
    runner: Runner,
    cwd: str | Path | None = None,
) -> tuple[str | None, str | None]:
    """Resolve an automatically-verified green full-suite run, read-only.

    Thin wrapper over :func:`_auto_green_run_outcome` (historical 2-tuple
    contract). See that function for the full behavior and diagnostics.
    """
    block, sha, _status = _auto_green_run_outcome(runner, cwd=cwd)
    return block, sha


def _test_skill_run_prompt_block(sha: str) -> str:
    """Build the TEST-SKILL RUN block injected into audit prompts.

    The block tells the model that the full project test suite was EXECUTED
    via the test skill (``run_tests.py``) at *sha* (== the audited HEAD) and
    passed (F3 auto-execution or the ``--run-tests`` path, SA-0MSJELSWS002UF60),
    so execution-dependent criteria (e.g. 'full test suite passes') MAY be
    marked met based on that executed green run. The runner manages test
    execution — the model must NOT execute tests itself (F3 AC7: the
    read-only suite-execution mandate is replaced by runner-managed
    execution). Returns a string ending in a blank line so callers can
    splice it between existing prompt sections.
    """
    return (
        f"{TEST_SKILL_RUN_BLOCK_HEADER} — The full project test suite was "
        f"executed via the test skill (/skill:test / run_tests.py) at commit "
        f"{sha} (== current HEAD) and passed. "
        "Execution-dependent criteria (e.g. 'full test suite passes') MAY be "
        "marked met based on this executed green run. The audit runner has "
        "auto-executed the suite on your behalf. Do NOT execute tests "
        "yourself — the runner manages execution. Do NOT execute any other "
        "state-modifying command (wl, git, …) — the read-only mandate for "
        "non-suite commands otherwise remains in force.\n\n"
    )


# ---------------------------------------------------------------------------
# Test-failure modes: strict vs permissive (SA-0MW0JJ36Z000AF57)
# ---------------------------------------------------------------------------
#
# The audit supports two test-failure modes:
#   * STRICT     — any failing test fails the audit (today's behaviour).
#   * PERMISSIVE — a failing UNIT test that is provably unrelated to the
#                  audited item's changes is excused; integration/end-to-end
#                  failures, affected failures and inconclusive failures always
#                  fail (fail closed).
#
# The default is PERMISSIVE. The release gate (ship) passes ``--strict`` so a
# permissive pass can never leak into a release (AC6/AC7).


def _resolve_strict_mode(cli_strict: bool | None) -> tuple[bool, str]:
    """Resolve the audit test-failure mode (AC1).

    Precedence: ``--strict``/``--no-strict`` flag > ``AUDIT_STRICT`` env var >
    permissive default. Returns ``(strict, source)`` where ``source`` is one of
    ``"flag"``, ``"env"`` or ``"default"`` — recorded once in the report so
    the resolution is auditable.

    ``cli_strict`` is ``True``/``False`` when a flag was passed and ``None``
    when it was not.
    """
    if cli_strict is not None:
        return bool(cli_strict), "flag"
    env_value = os.environ.get(AUDIT_STRICT_ENV)
    if env_value is not None and env_value.strip() != "":
        truthy = env_value.strip().lower() in ("1", "true", "yes", "on")
        return truthy, "env"
    return False, "default"


def _test_failure_mode_name(strict: bool) -> str:
    """Return the canonical mode name (``strict`` / ``permissive``)."""
    return TEST_FAILURE_MODE_STRICT if strict else TEST_FAILURE_MODE_PERMISSIVE


def _failure_path(failure: dict) -> str:
    """Best-effort POSIX path of the failing test file.

    Failure records carry ``test_name`` as ``path::test`` (pytest) or a bare
    test name (node). Falls back to the first path-like token in
    ``stdout_excerpt``/``stack_trace``. Returns ``""`` when no path can be
    determined (the caller then fails closed by classifying as integration).
    """
    test_name = str(failure.get("test_name", "")).strip()
    if "::" in test_name:
        candidate = test_name.split("::", 1)[0].strip()
        if candidate:
            return candidate.replace("\\", "/")
    if test_name and ("/" in test_name or test_name.endswith(('.py', '.js', '.mjs', '.ts'))):
        return test_name.replace("\\", "/")
    for field_name in ("stdout_excerpt", "stack_trace"):
        text = str(failure.get(field_name, "") or "")
        match = re.search(r"([\w./-]+\.(?:py|js|mjs|cjs|ts|tsx))", text)
        if match:
            return match.group(1).replace("\\", "/")
    return ""


def _classify_test_failure_scope(failure: dict) -> str:
    """Classify a failure as ``unit`` or ``integration`` (AC4).

    Path-convention table: ``tests/integration/**``, ``tests/e2e/**``,
    ``tests/manual/**``, ``**/*_e2e*`` and ``**/*integration*`` are
    integration/end-to-end. Everything else is unit. A failure whose path
    cannot be determined is **integration** so the verdict fails closed.
    """
    path = _failure_path(failure).lower()
    if not path:
        return "integration"
    normalised = path if path.startswith("/") else f"/{path}"
    for pattern in _INTEGRATION_PATH_PATTERNS:
        if pattern.startswith("tests/"):
            if f"/{pattern}" in normalised:
                return "integration"
        elif pattern in normalised:
            return "integration"
    return "unit"


def _module_tokens(path: str) -> set[str]:
    """Return import-ish tokens for a changed source path.

    ``skill/audit/scripts/audit_runner.py`` yields
    ``{"audit_runner", "audit.scripts.audit_runner"}``. Used to match a
    failing test's import statements against the item's changed modules.
    """
    posix = path.replace("\\", "/").strip()
    if not posix:
        return set()
    tokens: set[str] = set()
    stem = posix.rsplit("/", 1)[-1]
    for suffix in (".py", ".js", ".mjs", ".cjs", ".ts", ".tsx"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    if stem and stem != "__init__":
        tokens.add(stem)
    parts = posix.rsplit("/", 1)[0].split("/") if "/" in posix else []
    # Drop generic top-level dirs so dotted tokens are meaningful.
    parts = [p for p in parts if p not in ("", ".", "src", "lib")]
    if parts:
        dotted_parts = parts + ([stem] if stem else [])
        # Add every dotted suffix so an import of ``audit.scripts.audit_runner``
        # matches a path rooted at a skills dir (``skill/audit/scripts/...``)
        # as well as the full dotted name.
        for start in range(len(dotted_parts)):
            tokens.add(".".join(dotted_parts[start:]))
    return tokens


def _test_imports(test_path: str, project_root: str | Path) -> set[str]:
    """Collect module tokens imported by a test file (best-effort, read-only)."""
    path = Path(project_root) / test_path
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return set()
    tokens: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        # ``from pkg.mod import name`` → the imported module is pkg.mod.name.
        from_import = re.match(r"from\s+([\w.]+)\s+import\s+(.+)", stripped)
        if from_import:
            module, names = from_import.group(1), from_import.group(2)
            tokens.add(module)
            for raw_name in names.split(","):
                name = raw_name.strip().split(" as ")[0].strip().strip("()")
                if name and name != "*":
                    tokens.add(name)
                    tokens.add(f"{module}.{name}")
            continue
        m = re.match(r"import\s+([\w.]+)", stripped)
        if m:
            tokens.add(m.group(1))
        for m in re.finditer(r"require\(['\"]([^'\"]+)['\"]\)", stripped):
            tokens.add(m.group(1))
        m2 = re.match(r"import\s+.*?from\s+['\"]([^'\"]+)['\"]", stripped)
        if m2:
            tokens.add(m2.group(1))
    return tokens


def _normalise_touched(touched_files: Sequence[str] | None) -> list[str]:
    return [t.replace("\\", "/").strip() for t in (touched_files or []) if t and t.strip()]


def _failure_relatedness(
    failure: dict,
    touched_files: Sequence[str] | None,
    key_files: Sequence[str] | None,
    project_root: str | Path,
) -> tuple[str, str]:
    """Decide whether a failure is ``affected``/``unrelated``/``inconclusive``.

    Returns ``(verdict, evidence)``. The deterministic mapping decides the
    clear cases (AC4):

    1. A changed shared test-infrastructure file (``conftest.py``,
       ``tests/helpers/**`` …) makes EVERY failure *affected*.
    2. The failing test file is itself a changed file → *affected*.
    3. A changed source module the test imports → *affected*.
    4. Otherwise *inconclusive* (the caller may baseline-compare).

    No git or suite execution happens here — pure filesystem/heuristic work.
    """
    touched = _normalise_touched(touched_files)
    key = _normalise_touched(key_files)
    changed = list(dict.fromkeys(touched + key))
    if not changed:
        return "inconclusive", "no changed-file list available"

    for path in changed:
        lowered = path.lower()
        for pattern in _SHARED_TEST_INFRA_PATTERNS:
            if lowered.endswith(pattern) or f"/{pattern}" in f"/{lowered}":
                return "affected", f"changed shared test infrastructure: {path}"

    failure_path = _failure_path(failure)
    if not failure_path:
        return "inconclusive", "failing test path undeterminable"

    normalised_changed = {c.lstrip("/").lower() for c in changed}
    if failure_path.lstrip("/").lower() in normalised_changed:
        return "affected", f"failing test file is a changed file: {failure_path}"

    changed_tokens: set[str] = set()
    for path in changed:
        changed_tokens |= _module_tokens(path)
    if not changed_tokens:
        return "inconclusive", "no importable changed modules"

    imports = _test_imports(failure_path, project_root)
    for imported in imports:
        # Direct dotted-prefix or bare-module match against any changed module.
        base = imported.rsplit(".", 1)[-1]
        if imported in changed_tokens or base in changed_tokens:
            return "affected", (
                f"test imports changed module '{imported}' ({failure_path})"
            )
    return "inconclusive", f"no deterministic link from {failure_path} to changed files"


def _resolve_baseline_commit(runner: Callable[..., subprocess.CompletedProcess]) -> str | None:
    """Resolve the item's pre-change commit for baseline comparison (AC4).

    Uses ``git merge-base HEAD origin/dev``: for an unmerged item this is the
    pre-change base (the failure should NOT reproduce if the change caused it),
    and for an already-merged item it equals HEAD (a pre-existing failure
    reproduces → unrelated). Falls back to ``origin/dev`` when the merge-base
    is unavailable. Returns ``None`` when git cannot resolve a baseline (the
    caller then fails closed to *affected*).
    """
    for argv in (
        ["git", "merge-base", "HEAD", "origin/dev"],
        ["git", "rev-parse", "origin/dev"],
    ):
        try:
            proc = runner(argv)
        except Exception:  # noqa: BLE001, S112 -- a git error tries the next fallback
            continue
        if getattr(proc, "returncode", 1) == 0:
            sha = (getattr(proc, "stdout", "") or "").strip()
            if sha:
                return sha
    return None


def _baseline_unrelated(
    failures: Sequence[dict],
    project_root: str | Path,
    baseline_commit: str | None,
    *,
    run_test: Callable[[dict, str], bool] | None = None,
    worktree_runner: Callable[[list[str], str], subprocess.CompletedProcess] | None = None,
    timeout: int = AUDIT_TEST_SKILL_RUN_TIMEOUT,
) -> dict[int, tuple[str, str]]:
    """Baseline-compare inconclusive failures at the pre-change commit (AC4).

    Re-runs **only** the supplied (inconclusive) failures in a scratch
    worktree checked out at *baseline_commit*:

    * fails identically at baseline → ``unrelated``;
    * passes at baseline            → ``affected`` (the change broke it);
    * cannot run at baseline        → ``affected`` (fail closed).

    Returns ``{failure_index: (verdict, evidence)}`` where verdict is
    ``unrelated``/``affected``. Never raises: any git/exec failure degrades to
    *affected* with the reason recorded (Never-block F4 — never a crash, and the
    verdict fails closed).

    Execution is injectable: production passes ``run_test``/``worktree_runner``
    defaults that use the paced runner; unit tests pass fakes so no real suite
    runs (per the shared test-writing guidelines).
    """
    verdicts: dict[int, tuple[str, str]] = {}
    indexes = list(range(len(failures)))
    if not indexes:
        return verdicts
    if not baseline_commit:
        for idx in indexes:
            verdicts[idx] = ("affected", "no baseline commit available")
        return verdicts
    # Safety gate (test-writing guidelines: no real suite execution in tests;
    # and no recursion under an owning suite run). A real baseline re-runs the
    # failing tests, so it must never execute while another suite owns the
    # checkout (LIVE_REPO_GUARD_ACTIVE) or while running inside a test process
    # (PYTEST_CURRENT_TEST). In those contexts every failure fails closed to
    # *affected* with no worktree and no execution. Production audits pass a
    # real ``run_test`` (or run outside a test process) and baseline normally.
    if run_test is None and (
        os.environ.get(LIVE_REPO_GUARD_ACTIVE_ENV) or _suite_run_in_progress()
        or os.environ.get("PYTEST_CURRENT_TEST")
    ):
        for idx in indexes:
            verdicts[idx] = (
                "affected",
                (
                    "baseline execution suppressed in a guarded/test "
                    "context (fail closed)"
                ),
            )
        return verdicts

    runner = worktree_runner or _default_baseline_worktree_runner
    worktree_path = ""
    try:
        proc = runner(
            ["git", "worktree", "add", "--detach", "--force",
             str(Path(project_root) / ".worklog" / "worktrees" / "audit-baseline"),
             baseline_commit],
            str(project_root),
        )
        if getattr(proc, "returncode", 1) != 0:
            reason = (getattr(proc, "stderr", "") or "").strip()
            for idx in indexes:
                verdicts[idx] = (
                    "affected", f"baseline worktree unavailable: {reason}",
                )
            return verdicts
        worktree_path = str(
            Path(project_root) / ".worklog" / "worktrees" / "audit-baseline"
        )
        executor = run_test or _default_baseline_test_executor
        for idx in indexes:
            try:
                still_fails = bool(executor(failures[idx], worktree_path))
            except Exception as exc:  # noqa: BLE001 -- fail closed, never crash
                verdicts[idx] = ("affected", f"baseline run error: {exc}")
                continue
            if still_fails:
                verdicts[idx] = (
                    "unrelated",
                    f"fails identically at baseline {baseline_commit[:10]}",
                )
            else:
                verdicts[idx] = (
                    "affected",
                    f"passes at baseline {baseline_commit[:10]} (change broke it)",
                )
        return verdicts
    except Exception as exc:  # noqa: BLE001 -- fail closed, never crash
        for idx in indexes:
            verdicts.setdefault(idx, ("affected", f"baseline error: {exc}"))
        return verdicts
    finally:
        if worktree_path:
            try:
                runner(["git", "worktree", "remove", "--force", worktree_path],
                       str(project_root))
            except Exception:  # noqa: BLE001, S110 -- cleanup best-effort
                pass


def _default_baseline_worktree_runner(
    argv: list[str], cwd: str,
) -> subprocess.CompletedProcess:
    """Run a baseline git command (never live-repo-guarded — it is a scratch tree)."""
    return subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, check=False,
    )


def _default_baseline_test_executor(failure: dict, worktree_path: str) -> bool:
    """Re-run a single failing test at the baseline worktree; True if it fails.

    Uses the paced runner (test-skill semaphore) so nested/concurrent baseline
    runs are bounded, and stands down under ``LIVE_REPO_GUARD_ACTIVE`` (never
    recurse into another suite). Returns ``True`` (still failing) when the run
    cannot be executed, so the caller fails closed to *affected*.
    """
    if (_suite_run_in_progress()
            or os.environ.get(LIVE_REPO_GUARD_ACTIVE_ENV)
            or os.environ.get("PYTEST_CURRENT_TEST")):
        return True
    command = str(failure.get("suite_command", "") or "").strip()
    test_name = str(failure.get("test_name", "") or "").strip()
    if not command:
        return True
    if test_name and "::" in test_name:
        command = f"{command} {test_name.split(' ', 1)[0]}"
    try:
        proc = paced_runner()(
            command, cwd=worktree_path, capture_output=True, text=True,
        )
    except Exception:  # noqa: BLE001 -- treat unmaterialised baseline as failing
        return True
    return getattr(proc, "returncode", 1) != 0


def _evaluate_red_suite(
    failures: Sequence[dict],
    *,
    strict: bool,
    touched_files: Sequence[str] | None = None,
    key_files: Sequence[str] | None = None,
    project_root: str | Path = ".",
    baseline_commit: str | None = None,
    baseline_runner: Callable[..., dict[int, tuple[str, str]]] | None = None,
) -> dict:
    """Evaluate a RED suite under the resolved mode (AC2/AC3 single helper).

    Returns a deterministic verdict dict::

      {
        "outcome": "excused" | "blocked",
        "mode": "strict" | "permissive",
        "failures": [{test_name, path, scope, relatedness, evidence,
                      blocking}],
        "blocking": [test_name...],
        "excused": [test_name...],
        "baseline_commit": <commit or None>,
        "reasons": [str...],
      }

    *strict* → every failure is blocking (byte-for-byte today's behaviour).
    *permissive* → only unrelated UNIT failures are excused; integration,
    affected and unresolved-inconclusive failures block (fail closed).

    Deterministic and reproducible from the input alone when a
    ``baseline_runner`` result is supplied; the excusal decision is recorded in
    the persisted report so a reviewer can reproduce it (AC Constraint).
    """
    mode = _test_failure_mode_name(strict)
    records: list[dict] = []
    reasons: list[str] = []

    def _record(failure: dict, scope: str, relatedness: str, evidence: str,
                blocking: bool) -> None:
        records.append({
            "test_name": str(failure.get("test_name", "")),
            "path": _failure_path(failure),
            "scope": scope,
            "relatedness": relatedness,
            "evidence": evidence,
            "blocking": blocking,
        })

    if strict:
        for failure in failures:
            _record(failure, _classify_test_failure_scope(failure),
                    "affected", "strict mode: every failure blocks", True)
        if not failures:
            reasons.append("strict mode: red suite with no parseable failures")
        return {
            "outcome": "blocked",
            "mode": mode,
            "failures": records,
            "blocking": [r["test_name"] for r in records if r["blocking"]],
            "excused": [],
            "baseline_commit": baseline_commit,
            "reasons": reasons,
        }

    # Permissive: classify + deterministic relatedness, then baseline only the
    # inconclusive unit failures (AC4).
    resolved: list[dict] = []
    inconclusive_positions: list[int] = []
    for failure in failures:
        scope = _classify_test_failure_scope(failure)
        if scope == "integration":
            resolved.append({
                "failure": failure, "scope": scope,
                "relatedness": "affected",
                "evidence": "integration/end-to-end failure is never excused",
            })
            continue
        relatedness, evidence = _failure_relatedness(
            failure, touched_files, key_files, project_root,
        )
        if relatedness == "inconclusive":
            inconclusive_positions.append(len(resolved))
        resolved.append({
            "failure": failure, "scope": scope,
            "relatedness": relatedness, "evidence": evidence,
        })

    if inconclusive_positions:
        runner = baseline_runner or _baseline_unrelated
        baseline_failures = [resolved[i]["failure"] for i in inconclusive_positions]
        baseline_verdicts = runner(
            baseline_failures, project_root, baseline_commit,
        )
        for local_idx, position in enumerate(inconclusive_positions):
            verdict, base_evidence = baseline_verdicts.get(
                local_idx, ("affected", "no baseline verdict (fail closed)")
            )
            entry = resolved[position]
            entry["relatedness"] = verdict
            entry["evidence"] = f"{entry['evidence']}; baseline: {base_evidence}"

    for entry in resolved:
        blocking = entry["relatedness"] != "unrelated"
        _record(
            entry["failure"], entry["scope"], entry["relatedness"],
            entry["evidence"], blocking,
        )

    blocking_names = [r["test_name"] for r in records if r["blocking"]]
    excused_names = [r["test_name"] for r in records if not r["blocking"]]
    if blocking_names:
        reasons.append(
            "permissive mode: blocking failures remain: "
            + ", ".join(blocking_names)
        )
    outcome = "blocked" if blocking_names or not records else "excused"
    if not records:
        reasons.append("permissive mode: red suite with no parseable failures")
    return {
        "outcome": outcome,
        "mode": mode,
        "failures": records,
        "blocking": blocking_names,
        "excused": excused_names,
        "baseline_commit": baseline_commit,
        "reasons": reasons,
    }


def _resolve_audited_tree(cwd: str) -> str | None:
    """Resolve the tree SHA of the audited HEAD in *cwd*.

    Mirrors ``implement.py``'s ``_resolve_commit_tree``: runs
    ``git rev-parse HEAD^{tree}`` against the audited project root and
    returns the tree SHA or ``None`` (fail-soft — a missing HEAD,
    detached state, corrupt object, or git-subprocess failure all return
    ``None`` rather than raising into the caller).
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD^{tree}"],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _cached_red_failures(
    project_root: str | Path, commands: Sequence[str] | None = None,
) -> list[dict]:
    """Parse structured failures from RED cached full-suite entries (AC4).

    Reads the per-repo test cache READ-ONLY (``query_cached``) for each
    full-suite command, tree-first (the dev-push gate binds its verdict to
    the pushed commit's tree SHA, ``git rev-parse HEAD^{tree}``), falling
    back to the historical loose worktree query for legacy entries. Returns
    ``[]`` when no cached entry is red or none yields a parseable failure
    record — the caller then executes the suite as on a cache miss.

    Each returned failure record carries machine-readable provenance
    (``fingerprint_kind`` and, when tree-keyed, ``tree``) so a reused
    gate verdict is distinguishable from a loose-key entry.
    """
    root = Path(project_root).resolve()
    cwd_str = str(root)
    if commands is None:
        commands = full_suite_commands(root)

    # Resolve the audited HEAD's tree once; a tree miss degrades to the
    # historical loose-worktree query (fail-soft, never raises).
    tree_sha = _resolve_audited_tree(cwd_str)

    failures: list[dict] = []
    for command in commands:
        entry = None
        provenance: dict[str, str] = {}

        # Tree-first: the dev-push gate binds its verdict to the pushed
        # commit's tree SHA, so consult that key before the legacy
        # loose-worktree key.  A hit (green or red) is authoritative; only a
        # genuine tree miss falls back to the loose query.
        if tree_sha is not None:
            try:
                entry = query_cached(
                    command,
                    cwd=cwd_str,
                    ttl=AUDIT_CACHE_TTL_SECONDS,
                    fingerprint=tree_sha,
                    fingerprint_kind=FINGERPRINT_KIND_TREE,
                )
            except Exception:  # noqa: BLE001 -- cache error is a miss
                entry = None
            if entry is not None:
                provenance = {
                    "fingerprint_kind": FINGERPRINT_KIND_TREE,
                    "tree": tree_sha,
                }

        # Legacy loose-worktree fallback — byte-for-byte today's query.
        # A tree-keyed entry for a *different* tree cannot leak through here:
        # the cache key matches the exact fingerprint, so a red verdict for
        # another tree is never attributed to the audited HEAD.
        if entry is None:
            try:
                entry = query_cached(
                    command, cwd=cwd_str, ttl=AUDIT_CACHE_TTL_SECONDS,
                )
            except Exception:  # noqa: BLE001, S112 -- cache error is a miss
                continue
            if entry is not None:
                provenance = {"fingerprint_kind": "worktree"}

        if not entry or int(entry.get("exit_code", 0)) == 0:
            continue
        # Changed-scope (partial) runs are never full-suite evidence — the
        # same rule the green-evidence classifier applies
        # (SA-0MT6CEO700058ZEN). A tree-keyed/loose entry that slips past the
        # classifier gate must not become red diagnostics here either.
        if entry.get("scope", "full") != "full":
            continue
        output = f"{entry.get('stdout', '')}\n{entry.get('stderr', '')}"
        for failure in parse_failures(command, output):
            failure["suite_command"] = command
            failure.update(provenance)
            failures.append(failure)

    return failures


def _cached_red_evaluation(
    project_root: str | Path,
    *,
    strict: bool,
    touched_files: Sequence[str] | None,
    key_files: Sequence[str] | None,
    baseline_commit: str | None,
    baseline_runner: Callable[..., dict[int, tuple[str, str]]] | None = None,
) -> dict | None:
    """Classify a cached-red full-suite entry under the mode (AC4).

    Returns the ``_evaluate_red_suite`` verdict, or ``None`` when the cached
    output yields no parseable failure record (the caller then executes the
    suite as on a cache miss). Strict mode never calls this — it keeps today's
    cached-red fail-open-partial behaviour unchanged.
    """
    failures = _cached_red_failures(project_root)
    if not failures:
        return None
    return _evaluate_red_suite(
        failures,
        strict=strict,
        touched_files=touched_files,
        key_files=key_files,
        project_root=project_root,
        baseline_commit=baseline_commit,
        baseline_runner=baseline_runner,
    )


def _excused_red_prompt_block(evaluation: dict, sha: str | None) -> str:
    """Build the EXCUSED-RED evidence block injected into audit prompts (AC2).

    Analogous to the GREEN-RUN blocks: tells the model the suite is red but the
    only failures were proven unrelated unit failures, so execution-dependent
    criteria MAY be marked met. Names each excused failure and its evidence so
    the decision is auditable in the prompt.
    """
    lines = [
        (
            "EXCUSED-RED SUITE — The full project test suite is RED, but every "
            "failing test is a UNIT failure proven UNRELATED to this work item's "
            "changes (permissive audit mode)."
        ),
    ]
    if sha:
        lines.append(f"Audited commit: {sha}.")
    for record in evaluation.get("failures", []):
        if record.get("blocking"):
            continue
        lines.append(
            f"- {record.get('test_name')} "
            f"[{record.get('scope')}/{record.get('relatedness')}]: "
            f"{record.get('evidence')}"
        )
    lines.append(
        "Execution-dependent criteria (e.g. 'full test suite passes') MAY be "
        "marked met based on this excused-red evidence. The audit runner "
        "manages test execution: Do NOT execute tests yourself. Do NOT "
        "execute any other state-modifying command (wl, git, …) — the "
        "read-only mandate otherwise remains in force."
    )
    return "\n".join(lines) + "\n\n"


def _format_test_failure_mode_section(evaluation: dict | None, *, strict: bool,
                                     source: str) -> str:
    """Render the persisted ``## Test Failure Mode`` section (AC5).

    Lists the resolved mode, its resolution source, and — for every evaluated
    failure — the classification, relatedness verdict and evidence, plus the
    baseline commit when one was used. Empty string when no red suite was
    evaluated (green happy path stays byte-identical).
    """
    mode = _test_failure_mode_name(strict)
    header = [
        "",
        TEST_FAILURE_MODE_SECTION,
        "",
        f"Mode: {mode} (source: {source})",
    ]
    if not evaluation:
        header.append("No red test suite evaluated this run.")
        return "\n".join(header) + ""
    header.append(f"Outcome: {evaluation.get('outcome')}")
    baseline = evaluation.get("baseline_commit")
    if baseline:
        header.append(f"Baseline commit: {baseline}")
    failures = evaluation.get("failures", [])
    if failures:
        header.append("")
        header.append("| Test | Scope | Relatedness | Blocking | Evidence |")
        header.append("|------|-------|-------------|----------|----------|")
        for record in failures:
            evidence = str(record.get("evidence", "")).replace("|", "\\|")
            header.append(
                f"| {record.get('test_name')} | {record.get('scope')} | "
                f"{record.get('relatedness')} | "
                f"{'yes' if record.get('blocking') else 'no'} | {evidence} |"
            )
    for reason in evaluation.get("reasons", []):
        header.append(f"- {reason}")
    return "\n".join(header) + ""


def _execution_environment_diagnostic(test_run: dict) -> str:
    """Render an execution-environment failure as an audit diagnostic.

    A suite that could not be executed at all (a missing command, an empty
    command set, a timeout, or a runner error) has no verdict to triage, so it
    is surfaced as a diagnostic only — never a ``test-failure`` item, and never
    a child of the item under audit (SA-0MWZAUA3G002CRAF).

    Returns the diagnostic text, or ``""`` when ``test_run`` carries no
    execution-environment failure.
    """
    detail = test_run.get("execution_environment")
    if not detail:
        return ""
    reason = detail.get("reason") or "the suite could not be executed"
    code = detail.get("notice_code") or "execution_environment"
    return (
        f"Test suite execution environment failure [{code}]: {reason}. "
        "No tests executed, so no test-failure triage was performed — this is "
        "a diagnostic only, not a product failure."
    )


def _run_tests_via_test_skill(
    cwd: str | Path,
    timeout: int = AUDIT_TEST_SKILL_RUN_TIMEOUT,
    parent_work_item_id: str | None = None,
    head_sha: str | None = None,
    strict: bool = False,
    touched_files: Sequence[str] | None = None,
    key_files: Sequence[str] | None = None,
    baseline_commit: str | None = None,
    baseline_runner: Callable[..., dict[int, tuple[str, str]]] | None = None,
    mirror_to: str | Path | None = None,
) -> dict:
    """Execute the full project test suite via the test skill's runner.

    The ``--run-tests`` path (SA-0MSJELSWS002UF60) and the F3 default
    auto-execution path (SA-0MSTN5KRF0097TVP) both funnel here: an explicit
    suite-execution deviation from the audit's read-only mandate for
    NON-suite commands. The runner delegates to the test skill's machinery
    (``run_tests.py``) — executing each command in ``full_suite_commands()``
    at *cwd* in quiet mode through the per-repo test cache with
    ``force=True`` (execute fresh, refresh the stored entries so subsequent
    audits auto-verify read-only).

    Failures are triaged per the test skill, never silently ignored: each
    structured failure record is passed to the triage helper
    (``check_or_create``), which links/creates a critical ``test-failure``
    work item for the failing test (as a child of *parent_work_item_id* when
    provided). A triage helper failure is recorded but never crashes the run.

    *mirror_to* (optional) names the checkout whose cache should receive the
    entries this run writes — normally the main checkout when *cwd* is the
    isolated F3 execution worktree (WL-0MVSPZ1FH000RWET). The execution
    worktree is deleted after the run, so without the graft a subsequent
    read-only audit would re-execute a suite whose verdict it already holds.
    The graft is fail-soft and never overwrites an existing entry.

    Returns a dict:
      success   — True iff every suite command was executed and exited 0
                  with no parsed failures
      results   — per-command execution results (``run_cached`` dicts)
      failures  — structured failure records (test_name, stdout_excerpt,
                  stack_trace, suite_command)
      triaged   — triage helper results per failure
      suppressed_phantoms — mixed-tree verdicts that were NOT triaged, each
                  with the notice code and the suppression reason
      execution_environment — a diagnostic dict when the suite could not be
                  executed at all (a missing command, an empty command set, a
                  timeout, or a runner error). Such a run yields no verdict to
                  triage, so triage is skipped and the caller surfaces this as
                  an audit diagnostic only (SA-0MWZAUA3G002CRAF). ``None`` for
                  an executed run.
      notice    — error string when the suite could not be executed at all
    """
    project_root = Path(cwd or TARGET_PROJECT_ROOT).resolve()
    # The extension file's timeoutPerCommand (F2 AC1) overrides the default
    # per-command timeout — single source of truth via run_tests.py.
    timeout = suite_timeout_per_command(project_root) or timeout
    print(
        f"Invoking test skill (run_tests.py) — suite execution: "
        f"executing the full project test suite at {project_root} in quiet "
        f"mode (cache refresh, per-command timeout {timeout}s)...",
        file=sys.stderr,
    )
    results: list[dict] = []
    failures: list[dict] = []
    triaged: list[dict] = []
    #: Red-suite mode evaluation (SA-0MW0JJ36Z000AF57): strict vs permissive.
    #: Populated only when the suite is red; ``None`` for a green run so the
    #: happy path stays byte-identical (no excusal work on green).
    red_evaluation: dict | None = None
    #: Commands whose guarded checkout moved while they executed
    #: (SA-0MW3FF18I003KGZE AC4): their output is a mixed-tree verdict, so
    #: nothing is parsed from it and NOTHING is triaged — a moved checkout must
    #: never mint a critical ``test-failure`` item. The run still fails.
    state_changed: list[dict] = []
    #: Mixed-tree verdicts explicitly recorded as suppressed rather than merely
    #: skipped, so the suppression reason is visible in the run report
    #: (WL-0MVSPZ1FH000RWET AC3).
    suppressed_phantoms: list[dict] = []
    #: Failures proven to be artefacts of the isolated execution worktree
    #: (a dependency present in the populated checkout but missing from the
    #: worktree). They keep the run red — no green evidence — but are never
    #: triaged, so they cannot mint a phantom ``test-failure`` child
    #: (SA-0MWQZGZ83001RSO6).
    suppressed_infrastructure: list[dict] = []
    #: Execution-environment diagnostic (SA-0MWZAUA3G002CRAF): set when the
    #: suite could not be executed at all — a command was not found, the
    #: command set resolved to nothing (commands=0), a command timed out, or
    #: the runner raised. Such a run has no verdict to triage, so triage is
    #: skipped entirely and the failure is surfaced as a diagnostic only.
    #: Deliberately distinct from ``state_changed`` (a mixed-tree verdict),
    #: which has its own suppression contract.
    execution_environment: dict | None = None
    notice = ""
    for command in full_suite_commands(project_root):
        try:
            run = run_cached(
                command,
                cwd=str(project_root),
                force=True,  # execute fresh; refresh the cache entry
                ttl=DEFAULT_TTL_SECONDS,
                timeout=timeout,
                # Route the audit's automatic suite execution through the test
                # skill's host-wide "test" semaphore (SA-0MUJK94QN0015925):
                # wrap the default runner so only a real execution (cache miss
                # / --force) acquires a slot, while a read-only cache hit never
                # does. This bounds nested/concurrent audit-triggered runs by
                # the same TEST_MAX_CONCURRENCY / TEST_LOCK_TIMEOUT ceiling as
                # run_tests.py (SA-0MTG5U75A001F1RG). A saturated host raises
                # TestConcurrencyTimeout, surfaced below as a fail-open notice.
                runner=paced_runner(),
            )
        except FileNotFoundError as exc:
            notice = f"command not found: {exc.filename}"
            execution_environment = {
                "notice_code": "command_not_found",
                "reason": notice,
                "suite_command": command,
            }
            break
        except subprocess.TimeoutExpired:
            notice = f"suite command timed out after {timeout}s: {command}"
            execution_environment = {
                "notice_code": "suite_timeout",
                "reason": notice,
                "suite_command": command,
            }
            break
        except Exception as exc:  # noqa: BLE001 -- fail-closed: never crash the audit
            notice = f"suite execution error: {exc}"
            execution_environment = {
                "notice_code": "suite_execution_error",
                "reason": notice,
                "suite_command": command,
            }
            break
        results.append(run)
        output = f"{run.get('stdout', '')}\n{run.get('stderr', '')}"
        movement = run.get("state_changed_during_run")
        if movement:
            # Quarantine: no failure records, no triage, and the run is red.
            state_changed.append({**movement, "suite_command": command})
            suppressed_phantoms.append({
                "notice_code": movement.get(
                    "notice_code", "state_changed_during_run"
                ),
                "suite_command": command,
                "reason": movement.get("message")
                or "checkout moved mid-run; the mixed-tree verdict was not triaged",
            })
            print(
                "notice: [state_changed_during_run] "
                f"checkout {movement.get('checkout')} changed while the suite "
                f"executed (HEAD {movement.get('before_commit') or '<none>'} -> "
                f"{movement.get('after_commit') or '<none>'}): the verdict is "
                "discarded and not triaged — re-run from a stable checkout.",
                file=sys.stderr,
            )
            continue
        # Shared routing (MS-0MW3UR8SX009YZWS): the audit must classify a
        # Vitest failure exactly as the runner does, or it emits a
        # ``<suite exited N>`` placeholder where the test name belongs.
        cmd_failures = parse_failures(command, output)
        for failure in cmd_failures:
            failure["suite_command"] = command
        failures.extend(cmd_failures)
        if int(run.get("exit_code", -1)) != 0 and not cmd_failures:
            # Non-zero exit with no parseable failure records (e.g. the suite
            # crashed before any test ran): record an entry-level failure so
            # the run is genuinely red, never silently green.
            failures.append({
                "test_name": f"<suite exited {run.get('exit_code')}>: {command}",
                "stdout_excerpt": output[:1000],
                "stack_trace": output[:1000],
                "suite_command": command,
            })

    success = (
        bool(results)
        and not notice
        and not failures
        and not state_changed
    )

    # Nothing executed and no earlier error: an empty command set (e.g. the
    # suite resolver found nothing) is itself an execution-environment failure,
    # never a green run and never a verdict to triage (SA-0MWZAUA3G002CRAF).
    if not results and not notice:
        notice = "no suite commands executed (suite resolution returned no command)"
        execution_environment = {
            "notice_code": "no_commands_executed",
            "reason": notice,
        }

    # Triage failures per the test skill (AC4) — never silently ignored.
    # An execution-environment failure yields no trustworthy verdict: skip
    # triage entirely (the diagnostic is surfaced by the caller) so a broken
    # runner can never mint a phantom ``test-failure`` item
    # (SA-0MWZAUA3G002CRAF).
    # Deduplicate by test_name and enforce a hard cap to prevent runaway
    # triage loops when parse_pytest_failures over-produces records
    # (SA-0MUMC6LGE005UQNS).
    if failures and execution_environment is None:
        # Partition infrastructure failures BEFORE any triage (and therefore
        # before any ``wl`` mutation): a failure whose evidence proves it is an
        # artefact of the isolated execution worktree (a dependency present in
        # the populated checkout but absent from the worktree) must never mint
        # a critical ``test-failure`` child (SA-0MWQZGZ83001RSO6). The run
        # stays red — infrastructure failures yield no green evidence.
        product_failures: list[dict] = []
        try:
            from shared.test_infra import classify_infrastructure_failure
        except ImportError:  # pragma: no cover - partial skill install
            classify_infrastructure_failure = None
        for failure in failures:
            verdict = None
            if classify_infrastructure_failure is not None:
                try:
                    verdict = classify_infrastructure_failure(
                        failure,
                        worktree_root=project_root,
                        main_checkout_root=mirror_to,
                    )
                except Exception:  # noqa: BLE001 -- classification must fail open
                    verdict = None
            if verdict is None:
                product_failures.append(failure)
                continue
            suppressed_infrastructure.append({**failure, **verdict})
            print(
                "notice: [missing_dependency_in_worktree] "
                f"{failure.get('test_name', '<unknown>')} — "
                f"{verdict['reason']}; not triaged.",
                file=sys.stderr,
            )
        failures_to_triage = product_failures
        try:
            from triage.scripts.check_or_create import check_or_create
        except ImportError:
            check_or_create = None
        seen: set[str] = set()
        triaged_calls = 0
        for failure in failures_to_triage:
            test_name = failure.get("test_name", "")
            if test_name in seen:
                continue  # dedup — only triage each distinct test once
            seen.add(test_name)
            if check_or_create is None:
                triaged.append({
                    "test_name": test_name,
                    "error": "triage helper unavailable",
                })
                continue
            triaged_calls += 1
            if triaged_calls > TRIAGE_MAX_CALLS:
                triaged.append({
                    "test_name": test_name,
                    "error": f"triage call limit reached (cap={TRIAGE_MAX_CALLS}); "
                             f"{len(failures) - len(seen)} failures suppressed",
                })
                break  # cap — never hang the audit
            try:
                triaged.append(check_or_create({
                    "test_name": test_name,
                    "stdout_excerpt": failure.get("stdout_excerpt", ""),
                    "stack_trace": failure.get("stack_trace", ""),
                    "repo_path": str(project_root),
                    "parent_work_item_id": parent_work_item_id,
                    "commit_hash": head_sha,
                }))
            except Exception as exc:  # noqa: BLE001 -- triage must never crash the audit
                triaged.append({
                    "test_name": test_name,
                    "error": str(exc),
                })

    # Evaluate a red suite under the resolved test-failure mode (AC2/AC3).
    # A green suite performs NO excusal work (no new suite executions, happy
    # path unchanged). ``state_changed`` runs are quarantined and never
    # excused — their verdict is discarded and the run stays red.
    excused = False
    excused_block = ""
    if not success and not notice and not state_changed and failures:
        red_evaluation = _evaluate_red_suite(
            failures,
            strict=strict,
            touched_files=touched_files,
            key_files=key_files,
            project_root=project_root,
            baseline_commit=baseline_commit,
            baseline_runner=baseline_runner,
        )
        excused = red_evaluation["outcome"] == "excused"
        if excused:
            excused_block = _excused_red_prompt_block(red_evaluation, head_sha)

    if not notice and state_changed:
        notice = (
            "[state_changed_during_run] checkout moved during the run for "
            f"{len(state_changed)} command(s); their verdicts were discarded "
            "(re-run from a stable checkout): "
            + "; ".join(
                f"{m.get('checkout')} "
                f"{m.get('before_commit') or '<none>'}->{m.get('after_commit') or '<none>'}"
                for m in state_changed
            )
        )

    print(
        f"Test skill run completed: success={success} commands={len(results)} "
        f"failures={len(failures)} triaged={len(triaged)} "
        f"suppressed_infrastructure={len(suppressed_infrastructure)} "
        f"state_changed={len(state_changed)} "
        f"suppressed_phantoms={len(suppressed_phantoms)} "
        f"execution_environment={(execution_environment or {}).get('notice_code') or 'none'} "
        f"notice={notice or 'none'}",
        file=sys.stderr,
    )
    # Graft the entries this run wrote into the caller's cache before the
    # isolated worktree is removed (WL-0MVSPZ1FH000RWET). A linked worktree
    # resolves the main checkout's cache directly since the namespace was
    # unified (SA-0MVEJIRZ60017H4V), so this is a no-op there — kept as a
    # safety net for checkouts whose cache directories genuinely differ.
    # Fail-soft: cache plumbing never changes a verdict.
    if mirror_to is not None:
        try:
            mirror_cache_entries(project_root, mirror_to)
        except Exception as exc:  # noqa: BLE001 -- graft is best-effort
            print(
                f"notice: cache graft skipped ({exc})",
                file=sys.stderr,
            )
    return {
        "success": success,
        "results": results,
        "failures": failures,
        "triaged": triaged,
        # Mode evaluation (SA-0MW0JJ36Z000AF57): ``success`` stays the honest
        # red/green fact; ``excused`` is True only when permissive mode proved
        # every failure unrelated (so execution-dependent ACs may be met).
        "red_evaluation": red_evaluation,
        "excused": excused,
        "excused_block": excused_block,
        # The flagged commands (SA-0MW3FF18I003KGZE AC4) so the audit report
        # can name the checkout movement and the required re-run.
        "state_changed_during_run": state_changed,
        # Mixed-tree verdicts suppressed from triage (WL-0MVSPZ1FH000RWET AC3).
        "suppressed_phantoms": suppressed_phantoms,
        # Infrastructure verdicts suppressed from triage (SA-0MWQZGZ83001RSO6):
        # present-in-checkout dependencies missing from the isolated worktree.
        "suppressed_infrastructure": suppressed_infrastructure,
        # Execution-environment diagnostic (SA-0MWZAUA3G002CRAF): the caller
        # surfaces this in the audit report as a diagnostic only.
        "execution_environment": execution_environment,
        "notice": notice,
    }


AUDIT_CEILING_SOURCE_CLI = "cli"
"""Ceiling source: explicit ``--max-concurrency`` CLI flag."""

AUDIT_CEILING_SOURCE_ENV = "env"
"""Ceiling source: explicit ``AUDIT_MAX_CONCURRENCY`` environment variable."""

AUDIT_CEILING_SOURCE_SLOTS = "slots"
"""Ceiling source: derived from the live proxy slot status."""

AUDIT_CEILING_SOURCE_STATIC = "static"
"""Ceiling source: configured static fallback (slot query failed)."""

#: Guards the once-per-run derivation log (see
#: :func:`_reset_audit_ceiling_log`).
_AUDIT_CEILING_LOG_EMITTED = False


def _reset_audit_ceiling_log() -> None:
    """Re-arm the once-per-run audit-ceiling derivation log.

    Exists so tests can observe the log deterministically; production code
    never calls it (the guard is per process, and a process is one run).
    """
    global _AUDIT_CEILING_LOG_EMITTED
    _AUDIT_CEILING_LOG_EMITTED = False


def _log_audit_ceiling(
    ceiling: int,
    source: str,
    available: int | None = None,
    total: int | None = None,
) -> None:
    """Log the derived audit ceiling once per run (slot state + source).

    A single line per run makes the decision observable in the audit log
    without flooding it: the helper is called from every pi-call launch, so
    an unguarded print would emit once per call.
    """
    global _AUDIT_CEILING_LOG_EMITTED
    if _AUDIT_CEILING_LOG_EMITTED:
        return
    _AUDIT_CEILING_LOG_EMITTED = True
    print(
        "Audit ceiling: "
        f"ceiling={ceiling} source={source} "
        f"available_slots={available} total_slots={total}",
        file=sys.stderr,
    )


def _audit_ceiling_from_slots() -> tuple[int, str, int | None, int | None]:
    """Derive the audit ceiling from the live proxy slot capacity.

    Queries the slot-status endpoint (see :func:`_query_slot_status`) and
    returns ``(ceiling, source, available_slots, total_slots)`` where the
    ceiling is ``max(1, min(available_slots, total_slots))`` — never above
    the proxy's reported capacity, and never below 1 so a saturated pool
    degrades to sequential execution instead of stalling.

    The historical static ceiling (``DEFAULT_MAX_WORKERS``) is used when the
    query fails: slot discovery is an optimisation, so an unreachable
    endpoint must never block or fail an audit (fail-open).
    """
    try:
        available, total = _query_slot_status()
    except Exception:  # noqa: BLE001 — fail-open, mirrors _query_slot_status
        available, total = None, None
    if available is None or total is None:
        return DEFAULT_MAX_WORKERS, AUDIT_CEILING_SOURCE_STATIC, None, None
    capacity = max(0, min(int(available), int(total)))
    return max(1, capacity), AUDIT_CEILING_SOURCE_SLOTS, available, total


def _audit_semaphore_max_workers(cli_value: int | None = None) -> int:
    """Resolve the audit concurrency ceiling (pi-call semaphore size).

    Precedence:
      1. ``--max-concurrency`` CLI flag (explicit override, authoritative)
      2. ``AUDIT_MAX_CONCURRENCY`` environment variable (authoritative)
      3. live proxy slot status: ``max(1, min(available_slots, total_slots))``
      4. ``DEFAULT_MAX_WORKERS`` (6) static fallback when the query fails

    Sizing the ceiling from the live slot capacity removes the queue-induced
    timeout inflation that a hardcoded 6 against a 2-slot proxy produced
    (SA-0MVF1NKZQ009P3ZG AC3): six concurrent pi sessions queued behind two
    slots and the queue wait was charged against each call's own timeout
    budget. Explicit operator intent is never overridden — the CLI and env
    layers keep precedence, so a deliberate ceiling always wins.

    The derivation is logged once per run (slot status, ceiling, source).

    An invalid (non-integer) env value is ignored with a warning so a
    misconfigured environment cannot break the audit run; it degrades to the
    static ceiling rather than consulting the slot endpoint, because the
    operator clearly intended an explicit ceiling.
    """
    if cli_value is not None:
        ceiling = max(1, int(cli_value))
        _log_audit_ceiling(ceiling, AUDIT_CEILING_SOURCE_CLI)
        return ceiling
    env_value = os.environ.get(ENV_MAX_WORKERS)
    if env_value:
        try:
            ceiling = max(1, int(env_value))
        except ValueError:
            print(
                f"Warning: invalid {ENV_MAX_WORKERS} value {env_value!r}; "
                "using default ceiling",
                file=sys.stderr,
            )
            _log_audit_ceiling(DEFAULT_MAX_WORKERS, AUDIT_CEILING_SOURCE_STATIC)
            return DEFAULT_MAX_WORKERS
        _log_audit_ceiling(ceiling, AUDIT_CEILING_SOURCE_ENV)
        return ceiling
    ceiling, source, available, total = _audit_ceiling_from_slots()
    _log_audit_ceiling(ceiling, source, available, total)
    return ceiling


def _audit_lock_timeout() -> float:
    """Resolve the wait for a free audit concurrency slot.

    Precedence: ``AUDIT_LOCK_TIMEOUT`` env var > fail-fast default (0s).
    Default 0s means a saturated ceiling fails immediately (see
    ``AUDIT_LOCK_TIMEOUT_DEFAULT``). An invalid value is ignored with
    a warning.
    """
    env_value = os.environ.get(AUDIT_LOCK_TIMEOUT_ENV)
    if env_value:
        try:
            return float(env_value)
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_LOCK_TIMEOUT_ENV} value {env_value!r}; "
                "using default lock timeout",
                file=sys.stderr,
            )
    return AUDIT_LOCK_TIMEOUT_DEFAULT


def _audit_queue_timeout() -> float:
    """Resolve the bounded wait for queue admission + a free slot.

    Precedence: ``AUDIT_QUEUE_TIMEOUT`` env var > default 90s (see
    ``AUDIT_QUEUE_TIMEOUT_DEFAULT``). Unlike the old fail-fast slot wait,
    an audit under saturation WAITS in the priority queue for this bound
    before reporting the ``unmet`` "concurrency limit reached" verdict
    (SA-0MTG5RYH8005RQNM AC1/AC3). An invalid value is ignored with a
    warning.
    """
    env_value = os.environ.get(AUDIT_QUEUE_TIMEOUT_ENV)
    if env_value:
        try:
            return float(env_value)
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_QUEUE_TIMEOUT_ENV} value "
                f"{env_value!r}; using default queue timeout",
                file=sys.stderr,
            )
    return AUDIT_QUEUE_TIMEOUT_DEFAULT


_PRIORITY_VALUE = {
    "critical": Priority.CRITICAL,
    "high": Priority.HIGH,
    "medium": Priority.MEDIUM,
    "low": Priority.LOW,
    "": Priority.MEDIUM,
}


def _resolve_audit_priority(work_item: dict | None) -> int:
    """Map a work item's priority string to a numeric queue priority.

    Unknown, empty, or missing priority resolves to ``Priority.MEDIUM``
    (the worklog default). Every audit still gets admission; critical
    items simply preempt lower-priority items in the queue
    (SA-0MTG5RYH8005RQNM AC2).
    """
    raw = ((work_item or {}).get("priority") or "").strip().lower()
    return _PRIORITY_VALUE.get(raw, Priority.MEDIUM)


def _log_audit_slot(priority: int, position: int | None, ticket: str,
                    queued_wall: float) -> None:
    """Emit the queue-admission log line (SA-0MTG5RYH8005RQNM AC4).

    Includes ``queued_at``, ``priority``, ``queue_position``,
    ``dequeued_at`` and ``wait_seconds`` so queue behaviour is observable
    from stderr without a debug log.
    """
    dequeued_wall = time.time()
    print(
        "Audit slot acquired: "
        f"queued_at={time.strftime(_AUDIT_TS_FORMAT, time.localtime(queued_wall))} "
        f"priority={Priority.to_str(priority).lower()} "
        f"queue_position={position} "
        f"dequeued_at={time.strftime(_AUDIT_TS_FORMAT, time.localtime(dequeued_wall))} "
        f"wait_seconds={max(0.0, dequeued_wall - queued_wall):.2f} "
        f"ticket={ticket}",
        file=sys.stderr,
    )


def _prune_dead_audit_tickets(
    queue: PriorityQueue, timeout: float | None = None
) -> int:
    """Remove audit queue tickets whose owning process is no longer alive.

    Ticket ids have the shape ``audit:{issue_id}:{pid}:{counter}``. A
    crashed or killed audit process (SIGKILL, OOM, host reboot) never
    removes its own ticket, so the file lingers until the 24h TTL prune.
    With enough such leftovers the queue saturates and every subsequent
    audit times out with "audit concurrency queue saturated", even though
    no audit is actually running (the observed failure mode).

    Args:
        queue: The audit priority queue to prune.
        timeout: Optional bound (seconds) on directory-lock acquisition so
            a peer holding the lock cannot block admission indefinitely
            (SA-0MUV4C6RZ006GN5Z).  ``None`` preserves the historical
            unbounded behaviour.

    Returns the number of tickets pruned. Never raises: a malformed id, a
    lock-contention timeout, or a transient ``remove`` race is ignored
    (the caller retries the poll).
    """
    try:
        queue._deadline = (
            None if timeout is None else time.monotonic() + float(timeout)
        )
        entries = queue._list_entries()
    except (OSError, TimeoutError):
        return 0
    finally:
        queue._deadline = None
    pruned = 0
    for entry in entries:
        parts = entry.item_id.split(":")
        if len(parts) < 4 or parts[0] != "audit":
            continue  # not an audit admission ticket — leave it alone
        try:
            pid = int(parts[2])
        except (ValueError, IndexError):
            continue
        if pid == os.getpid():
            continue  # never prune our own live process
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            # Owner is gone — safe to drop the stale ticket. Fail-fast on
            # the lock so a contended directory cannot hang the prune.
            try:
                if queue.remove(entry.item_id, timeout=0) is not None:
                    pruned += 1
            except TimeoutError:
                continue
        except PermissionError:
            # Process exists but is not ours — not stale.
            continue
    return pruned


def _try_queue_depth(queue: PriorityQueue) -> int:
    """Best-effort queue depth that fails fast on directory-lock contention.

    Used only for the timeout diagnostic message; a peer holding the lock
    must not turn the error path into another unbounded wait
    (SA-0MUV4C6RZ006GN5Z). Returns 0 when the depth cannot be read.
    """
    queue._deadline = time.monotonic()  # immediate fail-fast deadline
    try:
        return len(queue)
    except TimeoutError:
        return 0
    finally:
        queue._deadline = None


def _acquire_audit_slot(issue_id: str = "",
                        priority: int = Priority.MEDIUM,
                        max_concurrency: int | None = None) -> Semaphore:
    """Acquire one audit concurrency slot, waiting in a priority queue.

    Bounds concurrent pi/audit subprocesses host-wide via the shared
    flock-based semaphore (skill/shared/process_semaphore.py). When the
    ceiling is saturated the launch NO LONGER fails fast: it enqueues a
    ticket at the work item's priority, waits for priority-ordered
    admission (``AUDIT_QUEUE_TIMEOUT`` bound), then takes a host-wide
    semaphore slot. Returns a held :class:`Semaphore` whose
    :meth:`release` must be called (or use it as a context manager) to
    free the slot.

    Admission protocol (priority ordering under concurrency):
      1. Enqueue a unique ticket at ``priority``; a full queue waits
         (bounded, not fail-fast) for capacity.
      2. Poll: when OUR ticket is at the head (``peek``), try a
         semaphore slot; when a slot is free, remove OUR ticket
         (``remove`` — never the head of a later arrival) and return.
         Higher-priority tickets always beat lower-priority tickets at
         the head check, so the next freed slot goes to the highest-
         priority waiter, not whoever polls first.

    Stale-ticket hygiene: before enqueueing, tickets whose owning PID is
    no longer alive are pruned, and on timeout our own ticket is removed
    before raising — a timed-out or crashed audit never leaves a stale
    ticket behind (they would accumulate and saturate the queue for all
    subsequent audits).

    Raises:
        TimeoutError: When admission + slot wait exceeds
            ``AUDIT_QUEUE_TIMEOUT`` (enqueue-full or persistently
            saturated). The existing call site converts this to the
            ``unmet`` "Audit concurrency limit reached" verdict.
    """
    sem = Semaphore(
        AUDIT_SEMAPHORE_NAME,
        max_workers=_audit_semaphore_max_workers(max_concurrency),
        timeout=_audit_lock_timeout(),
    )
    queue = PriorityQueue(AUDIT_QUEUE_NAME)
    ticket = (
        f"audit:{issue_id or 'anon'}:{os.getpid()}:"
        f"{next(_AUDIT_TICKET_COUNTER)}"
    )
    queue_timeout = _audit_queue_timeout()
    # A single admission deadline bounds EVERY lock-taking step below, so a
    # peer holding the queue's directory lock cannot block slot acquisition
    # past AUDIT_QUEUE_TIMEOUT (SA-0MUV4C6RZ006GN5Z).
    admission_deadline = time.monotonic() + queue_timeout

    def _remaining() -> float:
        return max(0.0, admission_deadline - time.monotonic())

    # Stale-ticket hygiene: remove tickets whose owning PID is no longer
    # alive (crashed/timed-out audits would otherwise leave them until the
    # 24h TTL prune, accumulating and saturating the queue for all
    # subsequent audits). Bounded by the shared admission deadline.
    _prune_dead_audit_tickets(queue, timeout=_remaining())
    queued_wall = time.time()
    queued_mono = time.monotonic()
    last_prune_mono = queued_mono
    # Bounded enqueue: a full queue waits up to queue_timeout (AC3); a held
    # directory lock times out within the same bound.
    queue.enqueue(ticket, priority, timeout=_remaining())
    position = queue.rank(ticket, timeout=_remaining())
    deadline = admission_deadline
    while True:
        head = queue.peek(timeout=0)
        if head is not None and head.item_id == ticket:
            try:
                sem.acquire()
            except TimeoutError:
                pass  # all slots busy — hold position and retry
            else:
                try:
                    removed = queue.remove(ticket, timeout=0)
                except TimeoutError:
                    # Directory lock contended — retry the poll without
                    # holding the slot (SA-0MUV4C6RZ006GN5Z).
                    sem.release()
                    time.sleep(AUDIT_QUEUE_POLL_SECONDS)
                    continue
                if removed is not None:
                    _log_audit_slot(priority, position, ticket, queued_wall)
                    return sem
                # Ticket vanished between peek and remove (unexpected):
                # free the slot and re-enter the poll.
                sem.release()
        # Slow-path stale prune (~every 5s) so peers that crashed while we
        # waited do not keep the queue saturated; keep it off the hot path
        # to avoid per-poll lock churn. Fail-fast on the lock so a
        # contended directory cannot hang the wait.
        now_mono = time.monotonic()
        if now_mono - last_prune_mono >= 5.0:
            _prune_dead_audit_tickets(queue, timeout=0)
            last_prune_mono = now_mono
        if now_mono >= deadline:
            elapsed = time.monotonic() - queued_mono
            queue_depth = _try_queue_depth(queue)
            retry_seconds = max(1, int(queue_timeout / 3))
            # Remove OUR OWN ticket before raising so a timed-out audit does
            # not leave a stale ticket behind (they accumulate and saturate).
            # Fail-fast on the lock: the shared deadline already expired.
            try:
                queue.remove(ticket, timeout=0)
            except TimeoutError:
                pass
            raise TimeoutError(
                f"audit concurrency queue '{AUDIT_QUEUE_NAME}' saturated: "
                f"no slot within {queue_timeout:.0f}s (waited {elapsed:.1f}s, "
                f"{queue_depth} item(s) in queue); "
                f"retry in {retry_seconds}s after fewer audits complete"
            )
        time.sleep(AUDIT_QUEUE_POLL_SECONDS)


# ---------------------------------------------------------------------------
# Batch drain (SA-0MTG5TP5Z008QBL5)
# ---------------------------------------------------------------------------

_ADMISSION_TICKET_PREFIX = "audit:"
"""Prefix of admission tickets enqueued by ``_acquire_audit_slot``.

Entries in the batch queue must be WORK-ITEM ids (e.g. ``SA-XXX``), never
admission tickets; the cycle defensively skips ``audit:``-prefixed entries
so a misconfigured producer cannot make the drain steal a live launch's
admission slot.
"""


def _resolve_batch_max_items() -> int:
    """Resolve the per-window batch-drain item ceiling.

    Precedence: ``AUDIT_BATCH_MAX_ITEMS`` env var > default 5
    (``AUDIT_BATCH_MAX_ITEMS_DEFAULT``). Values below 1 are clamped to 1;
an invalid (non-integer) value is ignored with a warning so a
misconfigured environment cannot break the drain (SA-0MTG5TP5Z008QBL5
AC1).
    """
    env_value = os.environ.get(AUDIT_BATCH_MAX_ITEMS_ENV)
    if env_value:
        try:
            return max(1, int(env_value))
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_BATCH_MAX_ITEMS_ENV} value "
                f"{env_value!r}; using default batch max items",
                file=sys.stderr,
            )
    return AUDIT_BATCH_MAX_ITEMS_DEFAULT


def _resolve_batch_timeout() -> float:
    """Resolve the batch-drain wall-clock budget (seconds).

    Precedence: ``AUDIT_BATCH_TIMEOUT`` env var > default 1800s (30 min,
    ``AUDIT_BATCH_TIMEOUT_DEFAULT``). Invalid values are ignored with a
    warning (SA-0MTG5TP5Z008QBL5 AC3).
    """
    env_value = os.environ.get(AUDIT_BATCH_TIMEOUT_ENV)
    if env_value:
        try:
            return float(env_value)
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_BATCH_TIMEOUT_ENV} value "
                f"{env_value!r}; using default batch timeout",
                file=sys.stderr,
            )
    return AUDIT_BATCH_TIMEOUT_DEFAULT


def _batch_drain_should_run(depth: int) -> bool:
    """Decide whether an explicitly requested batch drain runs at this depth.

    A drain runs when the batch queue holds at least
    ``AUDIT_BATCH_MIN_QUEUE_DEPTH`` (2) pending work items; below that the
    drain processes only its own single item (backward compatible).
    (SA-0MTG5TP5Z008QBL5 AC1 trigger).

    This predicate is consulted ONLY for an explicitly requested drain
    (``--batch-drain`` or the ``batch`` subcommand); a plain ``issue`` run
    never reaches it (SA-0MWY4MA1G0079P5S).
    """
    return depth >= AUDIT_BATCH_MIN_QUEUE_DEPTH


def _batch_drain_enabled() -> bool:
    """Hard-disable check for an explicitly requested post-audit drain.

    Returns False only when ``AUDIT_BATCH_DRAIN=0``; any other value keeps
    an explicitly requested drain available. This is NEVER a trigger: an
    ``issue`` run drains only when the operator passed ``--batch-drain``
    (``batch_drain is True``), so the env var alone cannot enable a drain
    (SA-0MWY4MA1G0079P5S).
    """
    return os.environ.get(AUDIT_BATCH_DISABLE_ENV, "1") != "0"


def _log_batch_metrics(metrics: dict) -> None:
    """Emit the batch-drain metrics line to stderr (AC5).

    Fields: ``batch_start``, ``batch_end``, ``items_processed``,
    ``queue_remaining``, ``items_included``, the additive per-project map
    ``projects_included`` (AC4 of LP-0MW96A9GW009KVF7: which repositories
    contributed to this window), and the project-scope skip counters
    ``skipped_foreign`` / ``skipped_unattributed`` (SA-0MWY4MDMY004DPMT
    AC3: entries left queued because they belong to another project or
    carry no owning root). Every batch run (even a zero-item run) emits
    exactly one line so the dispatcher can observe window utilization.
    """
    _projects = metrics.get("projects_included") or {}
    projects_summary = " ".join(
        f"project={k}:{len(v)}" for k, v in sorted(_projects.items())
    )
    print(
        "Audit batch drain: "
        f"batch_start={metrics.get('batch_start')} "
        f"batch_end={metrics.get('batch_end')} "
        f"items_processed={metrics.get('items_processed', 0)} "
        f"queue_remaining={metrics.get('queue_remaining', 0)} "
        f"items_included={metrics.get('items_included', [])} "
        f"projects_included={_projects}{' ' + projects_summary if projects_summary else ''} "
        f"skipped_foreign={metrics.get('skipped_foreign', 0)} "
        f"skipped_unattributed={metrics.get('skipped_unattributed', 0)}",
        file=sys.stderr,
    )


def _enqueue_pending_audit_items(max_items: int | None = None,
                                 runner: Runner | None = None,
                                 worklog_dir: str | None = None) -> list[str]:
    """Prime the batch queue with the oldest, highest-priority in_review items.

    Queries ``wl list --stage in_review --json`` (the canonical pending-audit
    source per the audit skill), orders candidates by queue priority
    (critical > high > medium > low) then by ``createdAt`` (oldest first =
    FIFO within tier), and enqueues up to ``max_items`` work-item ids into
    the batch queue. Enqueue is idempotent (the shared queue returns the
    existing entry for a duplicate id), so re-priming never duplicates.

    Each entry is stamped with the **owning project root** (AC1 of
    LP-0MW96A9GW009KVF7): the worklog root the item was discovered from,
    derived from *worklog_dir* when given, else the prefix-to-sibling scan.
    A drain that later dequeues the entry routes it against that root (AC3),
    so a repo-A drain can no longer audit a repo-B item against repo A's
    worklog. Legacy entries (no root) keep today's single-root behaviour (AC5).

    Returns the list of enqueued work-item ids (already-queued items are
    included in the return value but not re-written).

    Best-effort: a worklog query failure returns an empty list with the
    failure printed to stderr — the caller degrades to draining whatever is
    already queued (SA-0MTG5TP5Z008QBL5 AC1).
    """
    runner = runner if runner is not None else _default_runner
    try:
        data = _run_wl(runner, ["wl", "list", "--stage", "in_review", "--json"],
                       worklog_dir=worklog_dir)
    except Exception as exc:  # noqa: BLE001 — best-effort priming
        print(f"Warning: could not discover pending in_review items: {exc}",
              file=sys.stderr)
        return []
    items = data.get("workItems", data) if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    max_items = _resolve_batch_max_items() if max_items is None else max_items

    def _sort_key(item: dict):
        raw = ((item or {}).get("priority") or "").strip().lower()
        prio = _PRIORITY_VALUE.get(raw, Priority.MEDIUM)
        created = (item or {}).get("createdAt") or ""
        return (prio, created)

    candidates = sorted(items, key=_sort_key)[:max_items]
    queue = PriorityQueue(AUDIT_BATCH_QUEUE_NAME)
    enqueued: list[str] = []
    for item in candidates:
        item_id = (item or {}).get("id")
        if not item_id:
            continue
        raw = ((item or {}).get("priority") or "").strip().lower()
        prio = _PRIORITY_VALUE.get(raw, Priority.MEDIUM)
        # AC1: stamp the owning project root so a cross-project drain routes
        # this item against ITS worklog (AC3), not the drainer's default. The
        # root is the parent of the worklog dir the item was discovered from
        # (explicit override, else the same prefix-to-sibling resolution a
        # drain would use).
        project_root = _discovered_project_root(item_id, worklog_dir=worklog_dir)
        queue.enqueue(item_id, prio, timeout=_resolve_batch_timeout(),
                      project_root=project_root)
        enqueued.append(item_id)
    return enqueued


def _discovered_project_root(item_id: str,
                             worklog_dir: str | None = None) -> str | None:
    """Resolve the project root that owns *item_id* (AC1/AC3).

    Returns the checkout root (parent of the ``.worklog`` dir) when
    determinable — explicit *worklog_dir* first, else the prefix-to-sibling
    scan — and ``None`` when ownership cannot be determined (legacy entry,
    unknown prefix, no sibling match). Callers fail open: ``None`` keeps
    today's single-root routing.
    """
    owning = _resolve_owning_project_root(item_id, worklog_dir=worklog_dir)
    if owning is None:
        return None
    return str(owning)


def _project_roots_match(entry_root: str | None,
                         scope_root: str | None) -> bool:
    """True when *entry_root* and *scope_root* denote the same checkout.

    Compares resolved paths so equivalent spellings (``/a/b`` vs
    ``/a/./b``) match. A ``None`` on either side never matches: a rootless
    legacy entry cannot be proven to belong to the audited item, and a
    ``None`` scope means ownership itself is undeterminable. The queue
    stamps the resolved root at enqueue time, so a plain resolved-path
    comparison is expected to be exact; if a worktree/symlink divergence
    ever surfaces, this is the single place to widen the comparison
    (SA-0MWY4MDMY004DPMT AC2/AC4).
    """
    if not entry_root or not scope_root:
        return False
    try:
        return Path(entry_root).resolve() == Path(scope_root).resolve()
    except (OSError, ValueError):
        # Defensive: never let an unparseable path break the drain.
        return str(entry_root) == str(scope_root)


def _batch_drain_cycle(audit_one: Callable[[str, int, str | None], int],
                       max_items: int | None = None,
                       timeout: float | None = None,
                       worklog_dir: str | None = None,
                       skip_ids: frozenset[str] = frozenset(),
                       scope_root: object = _UNSCOPED) -> dict:
    """Drain up to N queued work items in priority order within a budget.

    The batch-drain loop (SA-0MTG5TP5Z008QBL5):

      1. Dequeue the next entry from the batch queue — strict priority
         order (critical > high > medium > low), FIFO within tier (AC2).
      2. Skip ``audit:`` admission tickets, the caller's own primary item
         (*skip_ids*), and duplicates (defensive; the queue holds work-item
         ids).
      3. Audit the item via ``audit_one(item_id, priority, project_root)``.
         The caller's callback owns the concurrency slot discipline (each
         item's pi calls acquire/release slots host-wide), so the slot is
         released between items — another process can use it before the next
         item is dequeued (AC4). Cross-project routing (LP-0MW96A9GW009KVF7
         AC3): the entry's ``project_root`` is passed through, so a repo-A
         drain audits a repo-B item against repo B's own worklog root, not a
         shared default. Legacy entries (``project_root`` None) pass ``None``
         — today's single-root behaviour (AC5).
      4. Continue until the queue is empty, ``max_items`` is reached, or
         the wall-clock *timeout* (AC3) elapses — whichever comes first.
         Remaining items stay queued for the next window.

    Project scoping (SA-0MWY4MDMY004DPMT AC2/AC4): *scope_root* is one of

      * ``_UNSCOPED`` (the default) — the historical cross-project drain used
        by the explicit ``batch`` subcommand: every entry is eligible.
      * a project-root string — only entries stamped with that owning root
        (``_project_roots_match``) are dequeued; foreign entries and rootless
        legacy entries are left untouched for their own project's drain.
      * ``None`` — ownership of the audited item could not be determined, so
        nothing can be proven in scope and the drain audits nothing (every
        remaining entry is reported as a skip).

    Skipped entries are never dropped: the scoped dequeue
    (:meth:`PriorityQueue.dequeue_matching`) removes only the matching entry
    file, so repeated runs leave the queue byte-for-byte equivalent and a
    skipped entry can still be drained later by its own project or by
    ``audit_runner.py batch``.

    Returns a metrics dict ``{batch_start, batch_end, items_processed,
    queue_remaining, items_included, projects_included, skipped_foreign,
    skipped_unattributed}`` and emits the AC5 metrics line. The skip counters
    are non-zero only for a scoped drain. Errors from a single item's audit
    are caught per-item (logged, item still counted as processed) so one bad
    item never aborts the window.
    """
    max_items = _resolve_batch_max_items() if max_items is None else max_items
    timeout = _resolve_batch_timeout() if timeout is None else timeout
    queue = PriorityQueue(AUDIT_BATCH_QUEUE_NAME)
    batch_start = time.time()
    batch_start_ts = time.strftime(_AUDIT_TS_FORMAT, time.localtime(batch_start))
    items_processed = 0
    items_included: list[str] = []
    projects_included: dict[str, list[str]] = {}
    seen: set[str] = set()

    scoped = scope_root is not _UNSCOPED
    scope_str = None if (not scoped or scope_root is None) else str(scope_root)

    def _in_scope(entry) -> bool:
        if not scoped:
            return True
        if scope_str is None:
            # Ownership undeterminable: no entry can be proven to belong.
            return False
        return _project_roots_match(
            getattr(entry, "project_root", None), scope_str)

    while items_processed < max_items:
        if time.time() - batch_start >= timeout:
            break
        if scoped:
            entry = queue.dequeue_matching(_in_scope, timeout=0)
        else:
            entry = queue.dequeue(timeout=0)
        if entry is None:
            break  # no (matching) entry left — window done
        item_id = entry.item_id
        # Defensive: only drain work-item ids, never admission tickets,
        # the caller's own primary item, or duplicates.
        if (not item_id or item_id.startswith(_ADMISSION_TICKET_PREFIX)
                or item_id in skip_ids or item_id in seen):
            continue
        seen.add(item_id)
        items_included.append(item_id)
        project_root = getattr(entry, "project_root", None)
        if project_root:
            projects_included.setdefault(str(project_root), []).append(item_id)
        try:
            audit_one(item_id, entry.priority, project_root)
        except Exception as exc:  # noqa: BLE001 — per-item isolation
            print(
                f"Warning: batch item {item_id} audit failed: {exc}",
                file=sys.stderr,
            )
        items_processed += 1

    remaining_entries = queue._list_entries()
    queue_remaining = len(remaining_entries)
    skipped_foreign = 0
    skipped_unattributed = 0
    if scoped:
        for entry in remaining_entries:
            root = getattr(entry, "project_root", None)
            if not root:
                skipped_unattributed += 1
            elif scope_str is None or not _project_roots_match(root, scope_str):
                skipped_foreign += 1
    batch_end = time.time()
    metrics = {
        "batch_start": batch_start_ts,
        "batch_end": time.strftime(_AUDIT_TS_FORMAT, time.localtime(batch_end)),
        "items_processed": items_processed,
        "queue_remaining": queue_remaining,
        "items_included": items_included,
        "projects_included": projects_included,
        "skipped_foreign": skipped_foreign,
        "skipped_unattributed": skipped_unattributed,
    }
    _log_batch_metrics(metrics)
    return metrics


def _resolve_parallelism() -> int:
    """Resolve the bounded concurrency cap for child deep analysis.

    Precedence:
      1. ``AUDIT_PARALLELISM`` environment variable (integer >= 1)
      2. ``AUDIT_PHASE2_PARALLELISM`` (legacy fallback — integer >= 1)
      3. ``_PARALLELISM_DEFAULT`` (2)

    Values below 1 are clamped to 1. An invalid (non-integer) value is
    ignored with a warning so a misconfigured environment cannot break the
    audit run.
    """
    env_value = os.environ.get(AUDIT_PARALLELISM_ENV)
    if not env_value:
        # Legacy fallback: honor the old name when the new one is unset.
        env_value = os.environ.get(AUDIT_PHASE2_PARALLELISM_ENV_LEGACY)
    if env_value:
        try:
            parsed = int(env_value)
            return max(1, parsed)
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_PARALLELISM_ENV} value {env_value!r}; "
                "using default parallelism",
                file=sys.stderr,
            )
    return _PARALLELISM_DEFAULT


def _proxy_base_url() -> str:
    """Resolve the llm-manager proxy base URL.

    Precedence: ``AUDIT_PROXY_BASE_URL`` env var >
    ``AUDIT_PROXY_BASE_URL_DEFAULT``. Single source of truth for both the
    proxy-mode query and the derived slot-status endpoint, so the two can
    never target different hosts (SA-0MUV2UBMT008OE2E).
    """
    return os.environ.get(AUDIT_PROXY_BASE_URL_ENV, AUDIT_PROXY_BASE_URL_DEFAULT)


def _default_slot_status_url() -> str:
    """Derive the slot-status endpoint from the proxy base URL.

    Returns ``<proxy base>/llama/local/status`` so the slot-status host stays
    aligned with the proxy-mode host unless ``AUDIT_SLOT_STATUS_URL``
    overrides it (SA-0MUV2UBMT008OE2E).
    """
    return _proxy_base_url().rstrip("/") + AUDIT_SLOT_STATUS_PATH


def _query_slot_status(url: str | None = None,
                       timeout: float = AUDIT_SLOT_STATUS_TIMEOUT) -> tuple[int | None, int | None]:
    """Best-effort query of the local proxy slot-status endpoint.

    Returns ``(available_slots, total_slots)`` from
    ``/llama/local/status``, or ``(None, None)`` when the endpoint is
    unreachable, times out, returns non-JSON, or lacks the slot fields
    (fail-open — the caller degrades to the configured static ceiling).

    Endpoint resolution (highest precedence first):

    1. the explicit ``url`` argument,
    2. the ``AUDIT_SLOT_STATUS_URL`` env var (used verbatim),
    3. ``<proxy base>/llama/local/status`` derived from
       ``AUDIT_PROXY_BASE_URL`` → ``AUDIT_PROXY_BASE_URL_DEFAULT``
       (:func:`_default_slot_status_url`).

    The query uses a short timeout (``AUDIT_SLOT_STATUS_TIMEOUT`` = 1 s) and
    never raises: the dynamic ceiling must never block or fail the audit
    when the endpoint is unavailable (LP-0MSQ32S2M001EA74 AC3).
    """
    target = (
        url
        or os.environ.get(AUDIT_SLOT_STATUS_URL_ENV)
        or _default_slot_status_url()
    )
    try:
        with urllib.request.urlopen(target, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        available = data.get("available_slots")
        total = data.get("total_slots")
        if available is None or total is None:
            return None, None
        return int(available), int(total)
    except Exception:  # noqa: BLE001 — best-effort, fail-open
        return None, None


def _query_proxy_mode(base_url: str | None = None,
                      timeout: float = AUDIT_PROXY_MODE_TIMEOUT) -> str | None:
    """Best-effort query of the llm-manager proxy operating mode.

    GETs ``<base>/admin/mode`` and returns the ``mode`` field (e.g.
    ``"fast"`` / ``"cheap"``), or ``None`` when the endpoint is unreachable,
    times out, returns non-JSON, a non-200 status, or lacks the ``mode``
    field (fail-open — the caller leaves parallelism settings unchanged).

    Read-only by mandate: this function never issues ``POST /admin/set-mode``
    (mode switching is operator/herdr territory; the audit mandate stays
    read-only, SA-0MSN04X2S006ONH0).

    The query uses a short timeout (``AUDIT_PROXY_MODE_TIMEOUT`` = 3 s) and
    never raises: the mode check must never block or fail the audit.
    """
    target = base_url or _proxy_base_url()
    endpoint = target.rstrip("/") + "/admin/mode"
    try:
        with urllib.request.urlopen(endpoint, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
        mode = data.get("mode")
        return mode if isinstance(mode, str) else None
    except Exception:  # noqa: BLE001 — best-effort, fail-open
        return None


# ---------------------------------------------------------------------------
# Proxy audit lease client (LP-0MW96A9GW009KVF7, parent AC1/AC2)
# ---------------------------------------------------------------------------
# Acquire/renew/release the cross-host audit-tier lease around a run. Fail-
# safe (parent constraint): every call is best-effort — a proxy error or
# timeout never blocks the audit; the acquire path waits a bounded number of
# retries on ``audit-budget-saturated`` and then proceeds WITHOUT a lease
# (legacy per-host behaviour preserved). See the constants block above for
# the rationale.

def _audit_lease_enabled() -> bool:
    """True when the proxy audit-lease acquisition is enabled."""
    raw = os.environ.get(AUDIT_LEASE_ENABLED_ENV)
    if raw is None:
        return AUDIT_LEASE_ENABLED_DEFAULT
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _audit_lease_timeout() -> float:
    """Per-lease HTTP request timeout (seconds)."""
    raw = os.environ.get(AUDIT_LEASE_TIMEOUT_ENV)
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return AUDIT_LEASE_TIMEOUT_DEFAULT


def _audit_lease_acquire_retries() -> int:
    """Bounded acquire retries on ``audit-budget-saturated`` (>= 0)."""
    raw = os.environ.get(AUDIT_LEASE_ACQUIRE_RETRIES_ENV)
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            pass
    return AUDIT_LEASE_ACQUIRE_RETRIES_DEFAULT


def _audit_lease_post(endpoint: str, payload: dict,
                      timeout: float | None = None) -> dict | None:
    """POST *payload* to *endpoint* on the proxy; return parsed JSON or None.

    Never raises (fail-open): a network error, timeout, non-JSON body or
    non-2xx status returns ``None`` — the lease is best-effort.
    """
    try:
        url = _proxy_base_url().rstrip("/") + endpoint
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout or _audit_lease_timeout()) as resp:
            if resp.status >= 400:
                return None
            text = resp.read().decode("utf-8")
        return json.loads(text) if text.strip() else None
    except Exception:  # noqa: BLE001 — best-effort, fail-open
        return None


def _audit_lease_delete(endpoint: str,
                        timeout: float | None = None) -> dict | None:
    """DELETE *endpoint* on the proxy; return parsed JSON or None.

    Never raises (fail-open): release is best-effort — a crashed holder's
    lease expires via the proxy's TTL backstop regardless.
    """
    try:
        url = _proxy_base_url().rstrip("/") + endpoint
        req = urllib.request.Request(url, method="DELETE")
        with urllib.request.urlopen(req, timeout=timeout or _audit_lease_timeout()) as resp:
            if resp.status >= 400:
                return None
            text = resp.read().decode("utf-8")
        return json.loads(text) if text.strip() else None
    except Exception:  # noqa: BLE001 — best-effort, fail-open
        return None


def _audit_lease_acquire(session_id: str) -> dict | None:
    """Acquire (or idempotently renew) the audit lease for *session_id*.

    Waits up to :func:`_audit_lease_acquire_retries` bounded retries when the
    proxy reports ``audit-budget-saturated`` (honouring the hinted
    ``retry_after_s`` between attempts), then fails OPEN: returns ``None`` so
    the audit proceeds under legacy per-host guards — a second host's audit
    never hangs indefinitely behind the running holder (parent AC1
    "waits rather than competing" + fail-safe constraint). Returns the
    lease payload dict on success.
    """
    payload = {"session_id": session_id}
    for attempt in range(_audit_lease_acquire_retries() + 1):
        result = _audit_lease_post(AUDIT_LEASE_ENDPOINT_PATH, payload)
        if result is None:
            return None  # proxy error/timeout — fail open
        if result.get("admit"):
            return result
        # Saturated: wait the hinted bound (or a 1 s floor) then retry.
        reason = result.get("reason")
        if reason == "audit-budget-saturated":
            retry_after = result.get("retry_after_s")
            try:
                wait = max(1.0, float(retry_after)) if retry_after else 1.0
            except (TypeError, ValueError):
                wait = 1.0
            # Bounded: never more than the fail-safe ceiling per attempt.
            wait = min(wait, 30.0)
            if attempt < _audit_lease_acquire_retries():
                time.sleep(wait)
                continue
            print(
                "Audit lease: proxy reports audit-budget-saturated after "
                f"{_audit_lease_acquire_retries()} retries — proceeding "
                "without the cross-host lease (legacy per-host guards).",
                file=sys.stderr,
            )
            return None
        return None
    return None


def _audit_lease_renew(session_id: str) -> bool:
    """Renew the audit lease for *session_id* (True on acknowledged renew)."""
    result = _audit_lease_post(
        AUDIT_LEASE_ENDPOINT_RENEW_PATH, {"session_id": session_id}
    )
    return bool(result and result.get("renewed"))


def _audit_lease_release(session_id: str) -> bool:
    """Release the audit lease for *session_id* (True on acknowledged release)."""
    endpoint = AUDIT_LEASE_ENDPOINT_PATH + "/" + _url_quote(session_id)
    result = _audit_lease_delete(endpoint)
    return bool(result and result.get("released") is True)


def _url_quote(value: str) -> str:
    """Percent-encode a path segment (session ids are scheme/underscore safe)."""
    from urllib.parse import quote

    return quote(value, safe="")


def _audit_run_session_id(issue_id: str) -> str:
    """Stable per-run audit session id for the lease.

    Matches the proxy's audit-tier identification (the ``audit-`` prefix):
    ``audit-<issue>-lease-<uuid8>``, built ONCE per process so the
    acquire/renew/release round-trip uses one identity for the whole run.
    """
    short = uuid.uuid4().hex[:8]
    safe_issue = _sanitize_session_id_segment(issue_id or "project")
    return f"audit-{safe_issue}-lease-{short}"


def audit_lease_begin(issue_id: str) -> str | None:
    """Acquire the audit lease for a run; return the session id, or None.

    Called once at the start of the outermost ``cmd_issue`` run. Disabled via
    ``AUDIT_LEASE_ENABLED=0``; fail-open on proxy errors and on saturation
    (bounded waits, then legacy behaviour). The module-level
    :data:`_AUDIT_LEASE_STATE` records the held session id so nested calls
    (children, batch drains) reuse it instead of double-acquiring.
    """
    global _AUDIT_LEASE_STATE
    if not _audit_lease_enabled():
        return None
    if _AUDIT_LEASE_STATE is not None:
        return _AUDIT_LEASE_STATE["session_id"]  # nested run — already held
    session_id = _audit_run_session_id(issue_id)
    result = _audit_lease_acquire(session_id)
    if result is None:
        return None
    _AUDIT_LEASE_STATE = {"session_id": session_id, "lease_id": result.get("lease_id")}
    print(
        "Audit lease acquired: session=" + session_id
        + f" lease_id={result.get('lease_id')} "
        + f"live={result.get('live')} available={result.get('available')}",
        file=sys.stderr,
    )
    return session_id


def audit_lease_renew_current() -> None:
    """Renew the process's held audit lease (no-op when none held)."""
    if _AUDIT_LEASE_STATE is None:
        return
    _audit_lease_renew(_AUDIT_LEASE_STATE["session_id"])


def audit_lease_end() -> None:
    """Release the process's held audit lease (idempotent, fail-open)."""
    global _AUDIT_LEASE_STATE
    if _AUDIT_LEASE_STATE is None:
        return
    session_id = _AUDIT_LEASE_STATE["session_id"]
    released = _audit_lease_release(session_id)
    if released:
        print(f"Audit lease released: session={session_id}", file=sys.stderr)
    _AUDIT_LEASE_STATE = None


def _explicit_parallelism_request() -> int | None:
    """Return the explicitly requested child concurrency, or ``None``.

    Mirrors :func:`_resolve_parallelism`'s precedence
    (``AUDIT_PARALLELISM`` then legacy ``AUDIT_PHASE2_PARALLELISM``). Invalid
    (non-integer) values are ignored so a misconfigured environment cannot be
    mistaken for an explicit request. Used by
    :func:`_apply_proxy_mode_serialization` to keep a dispatcher-issued
    request authoritative in cheap mode.
    """
    for var in (AUDIT_PARALLELISM_ENV, AUDIT_PHASE2_PARALLELISM_ENV_LEGACY):
        raw = os.environ.get(var)
        if not raw:
            continue
        try:
            return max(1, int(raw))
        except ValueError:
            continue
    return None


def _apply_proxy_mode_serialization() -> None:
    """Serialize parallelism in ``cheap`` mode only when there is no headroom.

    Called once at runner start (before any pi call). The historical rule
    serialized *every* cheap-mode run to concurrency 1 on the (now-stale)
    assumption that the cheap pool held a single slot. The cheap pool is
    configured with ``session_slot_pool_size: 3``
    (``proxy/config-cheap.yaml``), so a blanket cap defeats the dispatcher's
    mode-aware parallel Phase 2 (WL-0MT50S9JW001DHME / SA-0MUZEIAD0008LUFN).

    The rule now consults the explicit request and the live slot headroom:

    - an explicit ``AUDIT_PARALLELISM`` / ``AUDIT_PHASE2_PARALLELISM``
      request is authoritative and is never overwritten;
    - otherwise, if the slot-status query reports >= 2 free slots, the run
      stays parallel (bounded by the slot-aware ceiling in
      :func:`_resolve_child_concurrency`);
    - a failed slot query is fail-open — the configured static ceiling is
      left unchanged rather than forcing serialization;
    - otherwise (fewer than two free slots) the run is serialized to one pi
      call at a time so it cannot race a saturated pool.

    Any non-``cheap`` mode, or a failed proxy-mode query, leaves all
    parallelism settings unchanged; a warning is logged to stderr only on a
    failed proxy-mode query. All changes are per-process (``os.environ``) —
    they affect only this run's spawned pi subprocesses, never other
    processes or audits.
    """
    mode = _query_proxy_mode()
    if mode != "cheap":
        if mode is None:
            print(
                "Warning: could not determine proxy mode (fail-open — "
                "parallelism settings unchanged).",
                file=sys.stderr,
            )
        # Any other reported mode (e.g. "fast") → unchanged, no log noise.
        return

    explicit = _explicit_parallelism_request()
    if explicit is not None:
        print(
            "Proxy mode is 'cheap' — honouring explicit parallelism request "
            f"({explicit}); serialization skipped.",
            file=sys.stderr,
        )
        return

    available, _total = _query_slot_status()
    if available is None:
        print(
            "Proxy mode is 'cheap' — slot status unavailable (fail-open — "
            "parallelism settings unchanged).",
            file=sys.stderr,
        )
        return
    if int(available) >= 2:
        print(
            "Proxy mode is 'cheap' — second slot free "
            f"({available} available); serialization skipped.",
            file=sys.stderr,
        )
        return

    os.environ[AUDIT_PARALLELISM_ENV] = "1"
    os.environ[ENV_MAX_WORKERS] = "1"
    print(
        "Proxy mode is 'cheap' — no second slot free; serializing audit pi "
        "calls (AUDIT_PARALLELISM=1, AUDIT_MAX_CONCURRENCY=1).",
        file=sys.stderr,
    )


def _resolve_max_child_concurrency() -> int:
    """Resolve the max child-call concurrency cap (static floor).

    Precedence:
      1. ``AUDIT_MAX_CHILD_CONCURRENCY`` environment variable (integer >= 1)
      2. ``_resolve_parallelism()`` (``AUDIT_PARALLELISM`` env or 2)

    Values below 1 are clamped to 1. An invalid (non-integer) value is
    ignored with a warning so a misconfigured environment cannot break the
    audit run.
    """
    env_value = os.environ.get(AUDIT_MAX_CHILD_CONCURRENCY_ENV)
    if env_value:
        try:
            parsed = int(env_value)
            return max(1, parsed)
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_MAX_CHILD_CONCURRENCY_ENV} value {env_value!r}; "
                "using default max child concurrency",
                file=sys.stderr,
            )
    return _resolve_parallelism()


def _resolve_child_concurrency() -> int:
    """Resolve the slot-aware dynamic child-call concurrency ceiling.

    Queries the local proxy status endpoint for ``available_slots`` /
    ``total_slots`` and derives the child-call ceiling from the available
    headroom: ``min(max(1, available_headroom), configured_max)`` where
    ``available_headroom = total_slots - slots_in_use`` (i.e. the free
    slots reported by the endpoint).

    - When the slot query fails (unreachable/timeout/error), the runner
      degrades gracefully to the configured static ceiling
      (``AUDIT_MAX_CHILD_CONCURRENCY`` > ``AUDIT_PARALLELISM`` > 2)
      — the dynamic ceiling never blocks or fails the audit (fail-open).
    - The result is always at least 1 (never 0) so a saturated pool
      degrades to sequential execution rather than stalling the audit.

    The dynamic ceiling is queried once per child-call batch dispatch
    (not per call) to avoid oscillation (LP-0MSQ32S2M001EA74 AC3).
    """
    configured_max = _resolve_max_child_concurrency()
    available, total = _query_slot_status()
    if available is None or total is None:
        return configured_max
    # Available headroom = free slots reported by the endpoint
    # (available_slots; slots_in_use = total - available).
    headroom = max(0, int(available))
    return max(1, min(headroom, configured_max))


AUDIT_PHASE2_BATCH_ENV = "AUDIT_PHASE2_BATCH"
"""Environment variable enabling Phase 2 batch deep analysis (P6).

When set to a truthy value (and ``--batch-phase2`` is not passed), Phase 2
folds the parent ACs and each pending child's ACs into ONE indexed pi call
(``phase2_batch``), falling back to the per-child path on failure. This
eliminates the N+1 Phase 2 calls for parents with many children.
"""


def _phase2_batch_enabled(cli_value: bool | None = None) -> bool:
    """Resolve whether Phase 2 batch deep analysis is enabled.

    Precedence:
      1. ``--batch-phase2`` CLI flag (explicit override)
      2. ``AUDIT_PHASE2_BATCH`` environment variable (truthy)
      3. ``False`` (default — preserves the existing per-child call pattern)
    """
    if cli_value is not None:
        return cli_value
    env_value = os.environ.get(AUDIT_PHASE2_BATCH_ENV, "")
    return env_value.strip().lower() in ("1", "true", "yes", "on")


AUDIT_PHASE1_BATCH_ENV = "AUDIT_PHASE1_BATCH"
"""Environment variable enabling Phase 1 batch screening (SA-0MVI6VRJT005M650).

When set to a truthy value (and ``--batch-phase1`` is not passed), the
pending child Phase-1 AC screens are folded into ONE indexed ``pi`` call
(``phase1_batch``) instead of one full-prompt session per child. Phase 1 is
the dominant cost centre (44 % of measured call time on the committed
baseline; 62 % on the epic brief's accounting), and its per-child calls are
the N of the N+1 structure.

Off by default so no existing invocation changes behaviour until the
batching-on/off parity evidence is reviewed (frozen-verdict-semantics
constraint, SA-0MVF1NKZQ009P3ZG §Constraints).
"""

AUDIT_PHASE1_MODEL_ENV = "AUDIT_PHASE1_MODEL"
"""Environment variable selecting the Phase 1 screening model.

Phase 1 screening is structurally shallow (read the manifest, map each AC to
a verdict) and is 44-62 % of audit call time, so routing it to a faster model
is the cheapest per-call win available. Unset by default: Phase 1 keeps the
resolved audit model so no invocation silently changes model
(SA-0MVI6VRJT005M650 AC5).
"""


def _phase1_batch_enabled(cli_value: bool | None = None) -> bool:
    """Resolve whether Phase 1 batch screening is enabled.

    Precedence:
      1. ``--batch-phase1`` CLI flag (explicit override)
      2. ``AUDIT_PHASE1_BATCH`` environment variable (truthy)
      3. ``False`` (default — preserves the existing N+1 per-child pattern)
    """
    if cli_value is not None:
        return cli_value
    env_value = os.environ.get(AUDIT_PHASE1_BATCH_ENV, "")
    return env_value.strip().lower() in ("1", "true", "yes", "on")


def _resolve_phase1_model(cli_value: str | None = None) -> str | None:
    """Resolve the Phase 1 screening model override, if any.

    Precedence:
      1. ``--phase1-model`` CLI flag (explicit override)
      2. ``AUDIT_PHASE1_MODEL`` environment variable
      3. ``None`` — callers fall back to the resolved audit model, so an
         existing invocation never silently changes model
         (SA-0MVI6VRJT005M650 AC5).
    """
    if cli_value:
        return cli_value
    env_value = os.environ.get(AUDIT_PHASE1_MODEL_ENV)
    return env_value or None


AUDIT_CHILD_IN_MAIN_SLOT_ENV = "AUDIT_CHILD_IN_MAIN_SLOT"
"""Environment variable for the child-audit execution mode gate.

When disabled (``false`` / ``0`` / ``no`` / ``off``), child Phase-1
AC-review screens and Phase-2 child deep analysis run in a separate
``pi`` subprocess session per child (the historical path, unchanged).
When enabled (default — ``true``), child audits run in the main LLM slot:
no new ``pi`` subprocess session is spawned per child; instead the runner
emits structured in-main-slot work items for the invoking agent session
and a ``/compact`` instruction after each child audit before continuing.
See SA-0MT2XRGEU0009QRE.
"""

# Stable stderr markers emitted in in-main-slot mode. The invoking agent
# session parses these to perform each child audit inline in the main
# LLM slot, then issues the /compact instruction before the next child.
IN_MAIN_SLOT_WORK_MARKER = "[AUDIT_IN_MAIN_SLOT_WORK]"
IN_MAIN_SLOT_COMPACT_MARKER = "[AUDIT_IN_MAIN_SLOT_COMPACT]"


def _resolve_child_in_main_slot(cli_value: bool | None = None) -> bool:
    """Resolve whether child audits run in the main LLM slot.

    Precedence:
      1. ``--child-in-main-slot`` / ``--no-child-in-main-slot`` CLI flag
         (explicit override; flag wins)
      2. ``AUDIT_CHILD_IN_MAIN_SLOT`` environment variable
      3. ``True`` (default — in-main-slot mode, SA-0MT2XRGEU0009QRE AC1)

    The separate-process path (a new ``pi`` subprocess session per child)
    is retained unchanged when the gate resolves to ``False``.
    """
    if cli_value is not None:
        return cli_value
    env_value = os.environ.get(AUDIT_CHILD_IN_MAIN_SLOT_ENV, "")
    if env_value:
        return env_value.strip().lower() in ("1", "true", "yes", "on")
    return True


def _child_persist_command(child_id: str) -> str:
    """The exact command a session runs to persist a serviced child screen.

    The documented in-main-slot resume cycle is: perform the emitted
    ``[AUDIT_IN_MAIN_SLOT_WORK]`` screen, persist the child audit with this
    command, then re-run the parent to collect the verdict. ``wl audit-set``
    stores the item's schema-2 content fingerprint in the audit RECORD (not
    the report text), which the reuse gates read as an additive fallback —
    so following this command alone converges the cycle
    (SA-0MWWE4XQ8005WM3C).
    """
    return (
        f"wl audit-set {child_id} --ready-to-close <yes|no> "
        "--audit-file <path-to-report>"
    )


def _emit_in_main_slot_work(phase_label: str, child_id: str, payload: dict) -> None:
    """Emit one in-main-slot child-audit work item to stderr.

    In-main-slot mode does not spawn a new ``pi`` subprocess session per
    child; instead the exact child Phase-1 AC screen (``phase1_child_screen``)
    or Phase-2 child deep-analysis prompt (``phase2_child_deep``) that would
    have been sent is surfaced as a structured, parseable work item so the
    invoking agent session can run it inline in the main LLM slot.
    """
    print(
        f"{IN_MAIN_SLOT_WORK_MARKER} {phase_label} {child_id} "
        f"{json.dumps(payload, ensure_ascii=False)}",
        file=sys.stderr,
    )


def _emit_in_main_slot_compact(child_id: str) -> None:
    """Emit the /compact session instruction after a child audit.

    ``/compact`` is an agent-session operation (the runner cannot execute
    it itself); emitting the marker at the right point lets the invoking
    agent session compact after each child audit before continuing with
    the next (SA-0MT2XRGEU0009QRE AC2).
    """
    print(
        f"{IN_MAIN_SLOT_COMPACT_MARKER} /compact after child audit {child_id}",
        file=sys.stderr,
    )


def _normalize_model_source(source: str | None) -> str:
    """Normalize a model_source value to a valid value (remote|local)."""
    if not source:
        return DEFAULT_MODEL_SOURCE
    normalized = str(source).strip().lower()
    if normalized in MODEL_SOURCES:
        return normalized
    return DEFAULT_MODEL_SOURCE


# ---------------------------------------------------------------------------
# Pi integration
# ---------------------------------------------------------------------------

def _resolve_call_timeout(timeout: int | None, child_screen: bool = False,
                          parent_screen: bool = False) -> int:
    """Resolve the effective per-call Pi timeout for a single call.

    Precedence:
      1. explicit ``timeout`` arg (from ``--timeout`` / ``AUDIT_PI_TIMEOUT``)
      2. parent Phase-1 AC screen: ``AUDIT_PARENT_SCREEN_TIMEOUT`` env or
         ``_PARENT_SCREEN_TIMEOUT_DEFAULT`` (1080 s — the same measured
         screening budget as child screens, `ceil(p95 x 2)`), so a parent
         screen that exceeds its budget is quarantined instead of burning
         the full 2,400 s (SA-0MVJ3Q662006RDJR)
      3. child Phase-1 AC-review screens: ``AUDIT_CHILD_SCREEN_TIMEOUT``
         env or ``_CHILD_SCREEN_TIMEOUT_DEFAULT`` (1080 s, derived from
         measured p95 x 2) — a child screen that exceeds its budget is
         quarantined instead of burning the full 2,400 s
         (LP-0MSQ32S2M001EA74 AC1, SA-0MVI3608M0080QLW)
      4. all other calls: ``CALL_PI_TIMEOUT`` (2,400 s — data-derived Phase-2
         budget, WL-0MW32YZP7005LZ5B)
    """
    if timeout is not None:
        return timeout
    if parent_screen:
        return (
            _resolve_parent_screen_timeout(None)
            or _PARENT_SCREEN_TIMEOUT_DEFAULT
        )
    if child_screen:
        return _resolve_child_screen_timeout(None) or _CHILD_SCREEN_TIMEOUT_DEFAULT
    return CALL_PI_TIMEOUT


def _screen_call_capped(result: dict | None) -> bool:
    """Whether a Phase-1 screen call was capped (timeout / concurrency wait).

    A capped screen is quarantined: it degrades to the conservative
    ``partial`` verdict with evidence naming the budget and phase, and the
    run counts it in the reliability summary. A cap must never trigger the
    bounded JSON re-ask or a full-model retry — those would spend a second
    full-length call in service of the call that already exhausted its
    budget (the 1800 s parent cap + 1147 s re-ask of SA-0MVI6VVC00029XO4's
    measurement; SA-0MVJ3Q662006RDJR AC2).
    """
    return bool(
        isinstance(result, dict)
        and (result.get("_timeout") or result.get("_concurrency_timeout"))
    )


def _communicate_with_stall(process, cmd: list[str],
                            effective_timeout: int,
                            stall_timeout: int) -> tuple[str, str]:
    """Communicate with the pi process, aborting early on stall.

    Incrementally reads stdout/stderr (no pipe-buffer deadlocks) and tracks
    the last output-arrival time. When no output arrives for
    ``stall_timeout`` seconds, raises ``subprocess.TimeoutExpired`` with
    ``timeout=stall_timeout`` so the caller can kill the process and emit a
    stall-abort verdict (LP-0MSQ32S2M001EA74 AC2). When the total
    ``effective_timeout`` budget expires first, raises
    ``subprocess.TimeoutExpired`` with ``timeout=effective_timeout``.

    Returns ``(stdout, stderr)`` on normal completion. Falls back to the
    historical blocking ``communicate(timeout=...)`` when the process does
    not expose select-able stdout/stderr streams (e.g. mocked processes in
    unit tests), preserving the existing contract for those callers.
    """
    # Mocked processes (unit tests) expose MagicMock streams without real
    # fds; a real Popen with text=True exposes TextIOWrapper objects whose
    # fileno() is an int. Fall back to blocking communicate() for the mock
    # path so existing callers/tests are unchanged.
    try:
        out_fd = process.stdout.fileno()
        err_fd = process.stderr.fileno()
        if not (isinstance(out_fd, int) and isinstance(err_fd, int)):
            return process.communicate(timeout=effective_timeout)
    except (AttributeError, OSError, ValueError):
        return process.communicate(timeout=effective_timeout)

    deadline = time.monotonic() + effective_timeout
    last_output = time.monotonic()
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    fds = {out_fd: (process.stdout, out_chunks), err_fd: (process.stderr, err_chunks)}
    while fds:
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            raise subprocess.TimeoutExpired(cmd, effective_timeout)
        stall_remaining = stall_timeout - (now - last_output)
        if stall_remaining <= 0:
            raise subprocess.TimeoutExpired(cmd, stall_timeout)
        wait = min(remaining, stall_remaining)
        try:
            rlist, _, _ = select.select(list(fds.keys()), [], [], max(wait, 0.01))
        except (OSError, ValueError):
            break  # pipes closed / process gone
        if process.poll() is not None and not rlist:
            break
        for fd in rlist:
            _stream, chunks = fds[fd]
            try:
                data = os.read(fd, 65536)
            except OSError:
                del fds[fd]
                continue
            if not data:
                # EOF on this pipe: stop watching it (select keeps reporting
                # EOF'd fds as readable, so we must drop it to avoid a busy loop).
                del fds[fd]
                continue
            last_output = time.monotonic()
            chunks.append(data.decode(errors="replace"))
    # Drain any remaining buffered output after the process exits
    for fd, (_stream, chunks) in ((out_fd, (process.stdout, out_chunks)),
                                  (err_fd, (process.stderr, err_chunks))):
        try:
            while True:
                data = os.read(fd, 65536)
                if not data:
                    break
                chunks.append(data.decode(errors="replace"))
        except OSError:
            break
    return "".join(out_chunks), "".join(err_chunks)


def _phase_label(context: str) -> str:
    """Human-readable phase name from the pi-call context key.

    Maps the raw call-context strings (``parent``, ``child:SA-XXX``,
    ``phase2_deep``, ``phase2_child``, ``phase2_batch``) to the audit-phase
    name so timeout/failure evidence in the report names which phase failed
    instead of a bare "Manual audit required." (SA-0MT6EZUS9004FJ9T AC4).
    Falls back to the raw context, or "unknown phase" when empty.
    """
    if context == "parent":
        return "Phase 1 parent screening"
    if context.startswith("child:"):
        return f"Phase 1 child screening ({context.split(':', 1)[1]})"
    if context == "phase2_deep":
        return "Phase 2 deep analysis"
    if context.startswith("phase2_child"):
        return "Phase 2 child deep analysis"
    if context == "phase2_batch":
        return "Phase 2 batched deep analysis"
    return context or "unknown phase"


_PROMPT_BYTES_PER_TOKEN_EST = 4
"""Bytes-per-token divisor of the ``prompt_tokens_est`` estimate.

A widely used rule of thumb for English/code text is ~4 UTF-8 bytes per
model token. The estimate is deliberately cheap and deterministic — it is a
size *signal* for the per-call timing line, not a billed token count — so an
operator can compare a failing prompt with a succeeding one from the log alone
(SA-0MWXYCEU800148UB AC2). The contract matches the C1 fixture's
``estimate_prompt_tokens`` (``ceil(bytes / 4)``).
"""


def _measure_prompt(prompt: str) -> dict:
    """Measure an outgoing prompt's size in bytes and estimated tokens.

    The measurement is taken from the prompt text itself *before* the pi
    subprocess is launched, so it survives every return path — including a
    provider error whose stream carries no ``agent_end`` usage block, where
    the stream-derived ``input_tokens`` measurement is necessarily absent
    (SA-0MWXYCEU800148UB AC1/AC3).

    Returns:
        ``{"prompt_bytes": <utf-8 byte length>,
        "prompt_tokens_est": <ceil(bytes / 4)>}``.
    """
    prompt_bytes = len(prompt.encode("utf-8"))
    divisor = _PROMPT_BYTES_PER_TOKEN_EST
    return {
        "prompt_bytes": prompt_bytes,
        "prompt_tokens_est": (prompt_bytes + divisor - 1) // divisor,
    }


_PROMPT_SIZE_OVERFLOW_TOKENS_EST = 4_000
"""Estimated-prompt-token size at which a provider error is diagnosed as a
context/size problem rather than proxy capacity (SA-0MWXYCG1R003ZWVT).

The value is documented against measured prompts, not guessed:

* the 2026-11-24 failing large-parent Phase 2 prompt measured 19,478 bytes
  ≈ 4,870 estimated tokens (the C1 ``large_parent_phase2`` fixture records
  exactly that measurement), and its failures took ~90–108 s over 2
  attempts;
* ordinary Phase 2 prompts used by the same suite measure 2,000 bytes ≈ 500
  estimated tokens.

4,000 estimated tokens (≈16 KB) sits below the measured incident prompt and
well above ordinary prompts, so the incident is classified ``context_overflow``
while an ordinary prompt keeps the legacy capacity/slot remediation. The
threshold is a *diagnostic* boundary: it never truncates a prompt or an
acceptance criterion, and it does not change the bounded retry policy.

Operator-facing contract (fields, timing line, debug-log fields and remediation
selection): ``docs/dev/audit-skill-reference.md``, *Size-aware provider-error
diagnosis* (SA-0MWXYCICF0088O41).
"""

#: Provider-error causes reported by the diagnosis (SA-0MWXYCG1R003ZWVT).
_PROVIDER_ERROR_CAUSE_CONTEXT_OVERFLOW = "context_overflow"
_PROVIDER_ERROR_CAUSE_CAPACITY = "capacity"
_PROVIDER_ERROR_CAUSE_PROMPT_SHAPE = "prompt_shape"

#: A provider error that exhausts its retry budget faster than this, with an
#: unrecognised (neither size- nor capacity-flavoured) message, cannot be
#: capacity contention — a capacity stall takes tens of seconds, as the
#: incident's ~90 s attempts show — so it points at the request shape.
_PROMPT_SHAPE_FAST_FAIL_SECONDS = 1.0

#: Message fragments that name proxy/slot/transient capacity trouble. They
#: keep the existing capacity diagnosis and remediation (SA-0MW0LROWQ000JVTM).
_CAPACITY_ERROR_MARKERS = (
    "connection",
    "rate limit",
    "429",
    "502",
    "503",
    "504",
    "unavailable",
    "overloaded",
    "timeout",
    "capacity",
)

#: Message fragments that name a context/size limit even when no prompt-size
#: measurement is available (e.g. a proxy 400).
_CONTEXT_OVERFLOW_ERROR_MARKERS = (
    "context length",
    "context window",
    "context_length_exceeded",
    "maximum context",
    "too many tokens",
    "token limit",
    "prompt is too long",
    "request too large",
    "request entity too large",
)

#: Message fragments that name a malformed/unparseable request or response.
_PROMPT_SHAPE_ERROR_MARKERS = (
    "malformed",
    "invalid json",
    "unexpected end",
    "unparseable",
    "empty response",
    "empty completion",
    "no choices",
)


def _classify_provider_error_cause(
    provider_error: str,
    *,
    prompt_bytes: int | None = None,
    prompt_tokens_est: int | None = None,
    attempts: int | None = None,
    elapsed_seconds: float | None = None,
) -> str:
    """Classify a provider error into a cause (SA-0MWXYCG1R003ZWVT AC1).

    Maps the measured prompt size, the retry provenance (``attempts`` /
    ``elapsed_seconds``) and the provider message onto one of
    ``context_overflow`` / ``capacity`` / ``prompt_shape``. Precedence:

    1. a known prompt size at/above :data:`_PROMPT_SIZE_OVERFLOW_TOKENS_EST`
       is ``context_overflow`` (never misreported as capacity);
    2. a message naming a context/size limit is ``context_overflow``;
    3. a message naming a malformed/unparseable request or response is
       ``prompt_shape``;
    4. a message naming proxy/slot capacity trouble is ``capacity``;
    5. an otherwise-unrecognised failure that exhausted more than one attempt
       in under :data:`_PROMPT_SHAPE_FAST_FAIL_SECONDS` is ``prompt_shape``
       (instant rejection of the request shape, not contention);
    6. otherwise ``capacity``.

    The precedence and the per-cause remediation are documented for operators
    in ``docs/dev/audit-skill-reference.md`` (*Size-aware provider-error
    diagnosis*, SA-0MWXYCICF0088O41).
    """
    tokens = prompt_tokens_est
    if tokens is None and prompt_bytes is not None:
        divisor = _PROMPT_BYTES_PER_TOKEN_EST
        tokens = (int(prompt_bytes) + divisor - 1) // divisor
    if tokens is not None and tokens >= _PROMPT_SIZE_OVERFLOW_TOKENS_EST:
        return _PROVIDER_ERROR_CAUSE_CONTEXT_OVERFLOW
    message = (provider_error or "").lower()
    if any(marker in message for marker in _CONTEXT_OVERFLOW_ERROR_MARKERS):
        return _PROVIDER_ERROR_CAUSE_CONTEXT_OVERFLOW
    if any(marker in message for marker in _PROMPT_SHAPE_ERROR_MARKERS):
        return _PROVIDER_ERROR_CAUSE_PROMPT_SHAPE
    if any(marker in message for marker in _CAPACITY_ERROR_MARKERS):
        return _PROVIDER_ERROR_CAUSE_CAPACITY
    if (
        attempts is not None
        and attempts > 1
        and elapsed_seconds is not None
        and float(elapsed_seconds) < _PROMPT_SHAPE_FAST_FAIL_SECONDS
    ):
        return _PROVIDER_ERROR_CAUSE_PROMPT_SHAPE
    return _PROVIDER_ERROR_CAUSE_CAPACITY


def _provider_error_evidence(provider_error: str, context: str, model: str,
                             attempts: int | None = None,
                             elapsed_seconds: float | None = None,
                             prompt_bytes: int | None = None,
                             prompt_tokens_est: int | None = None) -> str:
    """Build actionable provider-error evidence (SA-0MW0LROWQ000JVTM AC2).

    Names the observed error, the model/provider, the phase, the attempt
    count, the elapsed seconds and — when measured — the prompt size, then
    states the remediation that matches the classified cause
    (SA-0MWXYCG1R003ZWVT): an oversized/context-limited prompt yields
    size-aware recovery guidance and never the capacity-only clause, while an
    ordinary-size capacity/transient failure keeps the existing slot
    guidance. The stable ``Pi provider error: <message>`` prefix is preserved
    for downstream consumers (the report's provider-error count greps it — see
    :func:`_build_issue_json`).

    The legacy no-size capacity path emits exactly the pre-existing text, so
    consumers and tests of that shape are unaffected.
    """
    cause = _classify_provider_error_cause(
        provider_error,
        prompt_bytes=prompt_bytes,
        prompt_tokens_est=prompt_tokens_est,
        attempts=attempts,
        elapsed_seconds=elapsed_seconds,
    )
    parts = [f"Pi provider error: {provider_error.rstrip('.')}."]
    parts.append(f"Provider: {model}.")
    parts.append(f"Phase: {_phase_label(context)}.")
    if attempts is not None:
        parts.append(f"Attempts: {attempts}.")
    if elapsed_seconds is not None:
        parts.append(f"Elapsed: {float(elapsed_seconds):.1f}s.")
    if prompt_bytes is not None and prompt_tokens_est is not None:
        parts.append(
            f"Prompt size: {int(prompt_bytes)} bytes "
            f"(~{int(prompt_tokens_est)} estimated tokens)."
        )
    capacity_remediation = (
        "Manual review required. Remediation: re-run when the proxy pool has "
        "capacity, or set AUDIT_MAX_CONCURRENCY=1 to serialize concurrent "
        "audits, or re-run with --force."
    )
    if cause == _PROVIDER_ERROR_CAUSE_CONTEXT_OVERFLOW:
        parts.append(f"Cause: {cause}.")
        parts.append(
            "Manual review required. Remediation: the prompt is at or beyond "
            "the context-size boundary, so serializing concurrency will not "
            "help; reduce the request size — deep-analyse children "
            "individually (or in smaller batches) instead of the whole parent "
            "in one call, trim the parent description / persisted audit-report "
            "evidence block, or re-run against a model with a larger context "
            "window — or re-run with --force once the request fits."
        )
    elif cause == _PROVIDER_ERROR_CAUSE_PROMPT_SHAPE:
        parts.append(f"Cause: {cause}.")
        parts.append(
            "Manual review required. Remediation: the failure is neither "
            "capacity nor size — the request shape is suspect. Inspect the "
            "assembled prompt (malformed or unparseable payload) and re-run "
            "with --force after fixing it."
        )
    else:
        parts.append(capacity_remediation)
    return " ".join(parts)


def _call_pi(prompt: str, model: str = DEFAULT_MODEL,
             pi_bin: str = "pi",
             enable_tools: bool = False,
             timeout: int | None = None,
             max_retries: int | None = None,
             ac_fallback_used: threading.Event | None = None,
             child_screen: bool = False,
             parent_screen: bool = False,
             issue_id: str = "",
             context: str = "",
             priority: int = Priority.MEDIUM) -> dict:
    """Call Pi via subprocess and parse the JSON-stream response.

    Args:
        prompt: The prompt text to send to Pi.
        model: The model name to use.
        pi_bin: Path to the pi binary.
        enable_tools: If True, adds ``--tools read,bash,grep,find,ls
                       --exclude-tools ask_question`` to enable file-reading
                       capabilities in the Pi agent session.

        # Context reduction + isolation: every call adds
        # ``--no-context-files --no-skills --no-extensions``
        # so each pi session starts with minimal static context (~2KB instead of
        # ~49KB of duplicated global+project AGENTS.md plus the skills section),
        # with no interactive/UI extensions loaded. Audit prompts are fully
        # self-contained (read-only mandate, JSON format, FILE SCOPE manifest,
        # criteria) and must never depend on AGENTS.md, skill descriptions, or
        # extension-provided behaviour.

        max_retries: Maximum number of extra attempts after a provider error.
            When None, falls back to ``_PI_MAX_RETRIES`` (2). Long
            agent-mode Phase 2 calls pass 1 so a provider error does not
            restart a long call multiple times (evaluation lever P5).

        child_screen: If True, this is a lightweight child Phase-1 AC-review
            screen; it uses the short per-call budget
            (``_CHILD_SCREEN_TIMEOUT_DEFAULT`` = 1080 s, derived from measured
            p95 x 2, configurable via
            ``AUDIT_CHILD_SCREEN_TIMEOUT`` / ``--child-screen-timeout``)
            instead of the 2,400 s Phase-2 budget (LP-0MSQ32S2M001EA74 AC1).

        parent_screen: If True, this is the parent Phase-1 AC screen; it uses
            the same measured right-sized screening budget
            (``_PARENT_SCREEN_TIMEOUT_DEFAULT`` = 1080 s, configurable via
            ``AUDIT_PARENT_SCREEN_TIMEOUT`` / ``--parent-screen-timeout``)
            instead of the 2,400 s Phase-2 budget, so a capped parent screen
            is quarantined rather than burning 40 minutes
            (SA-0MVJ3Q662006RDJR AC1/AC3).

        issue_id: Work-item ID used in the ``--session-id`` flag.
        context: Phase/context string used in the ``--session-id`` flag
                 (e.g. ``phase2_deep``, ``parent``, ``child:SA-XXX``).
                 Colons are replaced with underscores in the output.
        priority: Queue priority for slot admission (lower number =
                 more urgent). Drives priority-ordered waiting under
                 concurrency saturation (SA-0MTG5RYH8005RQNM AC2).

    Returns a dict with keys ``verdict`` and ``evidence``.
    On success, implementations may also include additional diagnostic keys
    such as ``raw_stdout``, ``raw_stderr`` and ``extracted_text`` which are
    useful for debugging. When the pi JSON stream reported provider usage,
    the dict also carries ``input_tokens`` (initial input-token count for
    the call, from the ``agent_end`` message's usage block) and
    ``elapsed_seconds`` (wall-clock duration incl. retries) — both feed the
    per-call timing line and the context-reduction verification
    (SA-0MSISKM8F004NW1U AC2). This function returns at minimum
    ``{"verdict": <met|unmet|partial|adjusted>, "evidence": <text>}``.

    Uses the JSON-stream protocol (``pi -p --mode json``).
    Uses ``communicate()`` to avoid pipe-buffer deadlocks. In-process
    stall detection (LP-0MSQ32S2M001EA74 AC2) aborts a call that produces
    no output for ``AUDIT_STALL_TIMEOUT`` seconds (default 600) well
    before the full per-call budget expires.
    """
    cmd = [pi_bin, "-p", "--mode", "json", "--model", model, prompt]
    if enable_tools:
        cmd.extend([
            "--tools", "read,bash,grep,find,ls",
            "--exclude-tools", "ask_question",
        ])
    # Context reduction + isolation (SA-0MSISKM8F004NW1U,
    # SA-0MUEIOGT2005IR7F): audit prompts are fully self-contained, so drop the
    # duplicated global+project AGENTS.md load (~40KB) and the skills section
    # (~7KB) from every pi call in both tool modes. Also disable extension
    # discovery (--no-extensions): interactive/UI extensions (compaction
    # mirroring, status line, recovery) must not run inside audit sessions —
    # after a session replacement/reload a stale ExtensionContext makes their
    # async callbacks throw outside pi's try/catch and crash the pi process,
    # surfacing as a spurious ``provider_error: Connection error.`` that blocks
    # the audit/ship final-validation gate. All three are loader toggles
    # compatible with --mode json and --tools; prompts must never rely on
    # AGENTS.md, skill descriptions, or extensions.
    cmd.extend(["--no-context-files", "--no-skills", "--no-extensions"])
    # Session-id: attach a descriptive session identifier so audit sessions
    # can be traced back to the work item being audited (SA-0MSNYMKV7005P0H9).
    if issue_id:
        cmd.extend(["--session-id", _build_session_id(issue_id, context)])

    effective_timeout = _resolve_call_timeout(
        timeout, child_screen=child_screen, parent_screen=parent_screen,
    )
    stall_timeout = _resolve_stall_timeout()
    effective_max_retries = _PI_MAX_RETRIES if max_retries is None else max_retries
    attempt = 0
    provider_error: str | None = None
    stdout = ""
    stderr = ""
    # Pre-launch prompt-size measurement (SA-0MWXYCEU800148UB AC1/AC3):
    # measured from the outgoing prompt text before launch so every return
    # path carries it — including a provider error whose stream has no
    # ``agent_end`` usage block, where ``input_tokens`` is absent.
    prompt_size = _measure_prompt(prompt)
    # Wall-clock baseline for per-call timing instrumentation. Measures the
    # full call including any provider-error retries so operators can see the
    # true per-call duration in the Phase 2 performance baseline. Routed
    # through the shared Timer so the per-call timing aligns with the unified
    # timing utility (SA-0MT319YGQ002E801 AC2 — extends, does not remove).
    _call_timer = SharedTimer("pi_call")
    _call_timer.start()
    # The pi subprocess (and any test suite it later runs) must not inherit a
    # leaked repository-override variable (F3, SA-0MUIA3OE40001QJX).
    pi_env = scrub_repository_overrides(os.environ)
    while True:
        attempt += 1
        try:
            # Concurrency cap: bound concurrent pi subprocesses host-wide
            # (fan-out investigation SA-0MSAEKOQE009TEB4). Each pi launch
            # holds one audit slot; under saturation the launch waits on
            # the priority queue (AUDIT_QUEUE_TIMEOUT bound) instead of
            # failing fast, then acquires a slot when one is free
            # (SA-0MTG5RYH8005RQNM).
            with _acquire_audit_slot(issue_id=issue_id, priority=priority):
                # Pin the model session to the per-audit target root
                # (WL-0MX8WKFOG0056BZF AC1): without ``cwd=`` the session
                # inherits the runner's *launch* directory, so every relative
                # path in the prompt (Key Files, touched files, FILE SCOPE
                # manifest) plus the session's own ``ls``/``read`` resolve
                # against the wrong checkout — the "TheRising modules"
                # contamination shape where an audit of one repository cited
                # a sibling project's sources. ``_ACTIVE_AUDIT_ROOT`` is the
                # per-audit root published by ``_phase_gate``; it is ``None``
                # outside a run, where ``cwd=None`` keeps the historic
                # launch-dir behaviour for direct/unit callers.
                session_cwd = (
                    str(_ACTIVE_AUDIT_ROOT)
                    if _ACTIVE_AUDIT_ROOT is not None else None
                )
                try:
                    process = subprocess.Popen(
                        cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        bufsize=1,
                        env=pi_env,
                        cwd=session_cwd,
                    )
                except FileNotFoundError:
                    raise RuntimeError(f"pi binary not found: {pi_bin}")

                try:
                    stdout, stderr = _communicate_with_stall(
                        process, cmd, effective_timeout, stall_timeout,
                    )
                except subprocess.TimeoutExpired as exc:
                    process.kill()
                    stdout, stderr = process.communicate()
                    if ac_fallback_used is not None:
                        ac_fallback_used.set()
                    stalled = exc.timeout == stall_timeout
                    if stalled:
                        evidence = (
                            f"Pi model call stalled (no output for {stall_timeout}s); "
                            "aborted early. Manual audit required."
                            f" Phase: {_phase_label(context)}."
                        )
                    else:
                        evidence = (
                            f"Pi model call timed out after {effective_timeout}s. "
                            "Manual audit required."
                            f" Phase: {_phase_label(context)}."
                        )
                    return {
                        "verdict": "unmet",
                        "evidence": evidence,
                        "raw_stdout": stdout,
                        "raw_stderr": stderr,
                        "extracted_text": "",
                        "_timeout": True,
                        "elapsed_seconds": _call_timer.elapsed,
                        **prompt_size,
                    }
        except TimeoutError as exc:
            # Ceiling saturated past the bounded wait: do not launch yet
            # another unbounded pi process. Report a clear unmet verdict so
            # the audit completes gracefully and the operator can retry.
            if ac_fallback_used is not None:
                ac_fallback_used.set()
            return {
                "verdict": "unmet",
                "evidence": (
                    f"Audit concurrency limit reached: {exc}. "
                    "Retry when fewer audits are running."
                    f" Phase: {_phase_label(context)}."
                ),
                "raw_stdout": "",
                "raw_stderr": "",
                "extracted_text": "",
                "_concurrency_timeout": True,
                "elapsed_seconds": _call_timer.elapsed,
                **prompt_size,
            }

        # Detect provider errors (e.g. "finish_reason: error" where the model
        # never emits its final structured output) and retry them with backoff.
        provider_error = _extract_provider_error(stdout or "")
        if provider_error is None or attempt > effective_max_retries:
            break
        time.sleep(_PI_RETRY_BACKOFF_SECONDS * attempt)

    elapsed_seconds = _call_timer.elapsed

    # Provider-error retry provenance (SA-0MU32TFKB0012ALC): how many attempts
    # this call made. ``_provider_error_retried`` is True when at least one
    # retry followed a provider error — including when the retry then
    # succeeded — so reports can distinguish a flaky provider from a
    # schema-contract failure.
    retry_meta: dict = {}
    if attempt > 1:
        retry_meta = {
            "_provider_error_attempts": attempt,
            "_provider_error_retried": True,
        }

    if provider_error:
        if ac_fallback_used is not None:
            ac_fallback_used.set()
        return {
            "verdict": "unmet",
            "evidence": _provider_error_evidence(
                provider_error, context, model,
                attempts=attempt, elapsed_seconds=elapsed_seconds,
                prompt_bytes=prompt_size["prompt_bytes"],
                prompt_tokens_est=prompt_size["prompt_tokens_est"],
            ),
            "raw_stdout": stdout,
            "raw_stderr": stderr,
            "extracted_text": "",
            "_provider_error": True,
            "_provider_error_message": provider_error,
            "_provider_error_attempts": attempt,
            "_provider_error_retried": attempt > 1,
            "elapsed_seconds": elapsed_seconds,
            **prompt_size,
        }

    raw = stdout or ""
    if not raw:
        return {"verdict": "unmet", "evidence": "", "raw_stdout": stdout, "raw_stderr": stderr, "elapsed_seconds": elapsed_seconds, **retry_meta, **prompt_size}

    # Parse JSON lines looking for the final agent_end message
    text = extract_pi_text(raw)
    if not text:
        # Recovery pass: tolerate alternative stream shapes the canonical
        # parser may have skipped (e.g. a string-encoded assistant event)
        # before declaring the output unparseable. This is what lets a child
        # Phase-1 screen subprocess recover a valid verdict instead of
        # silently degrading to 'partial' (WL-0MU0FHSEP003PCDY AC1).
        text = extract_pi_text_with_fallback(raw)
    if not text:
        # Diagnostic path (WL-0MU0FHSEP003PCDY AC3): the subprocess stream
        # genuinely could not be parsed. Record the raw output (truncated)
        # plus explicit provenance so callers can distinguish a parse failure
        # from a provider error/timeout and log it into the AC evidence.
        return {
            "verdict": "unmet",
            "evidence": "",
            "raw_stdout": stdout,
            "raw_stderr": stderr,
            "extracted_text": "",
            "_unparseable_output": True,
            "_unparseable_raw_stdout": _truncate_raw_output(
                stdout, _UNPARSEABLE_RAW_MAX_CHARS,
            ),
            "_unparseable_raw_stderr": _truncate_raw_output(
                stderr, _UNPARSEABLE_RAW_MAX_CHARS,
            ),
            "elapsed_seconds": elapsed_seconds,
            **retry_meta,
            **prompt_size,
        }

    # Input-token capture (AC2 of SA-0MSISKM8F004NW1U): the pi JSON stream's
    # agent_end message carries the provider usage block, so each call's
    # initial context size (static context + prompt) is measurable. This
    # lets operators verify the context-reduction bound (<10K input tokens
    # per audit session) from the per-call timing line alone.
    input_tokens = _extract_input_tokens(raw)

    # Try to parse the text as JSON with verdict/evidence
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return {
                "verdict": _normalize_verdict(obj.get("verdict", "unmet")),
                "evidence": _evidence_text(obj.get("evidence")),
                "raw_stdout": stdout,
                "raw_stderr": stderr,
                "extracted_text": text,
                "elapsed_seconds": elapsed_seconds,
                "input_tokens": input_tokens,
                **retry_meta,
                **prompt_size,
            }
    except json.JSONDecodeError:
        pass

    # If Pi returned free-form text, use it as evidence and default to met
    return {"verdict": "met", "evidence": text.strip()[:200], "raw_stdout": stdout, "raw_stderr": stderr, "extracted_text": text, "elapsed_seconds": elapsed_seconds, "input_tokens": input_tokens, **retry_meta, **prompt_size}


def _truncate_raw_output(raw: str | None, limit: int) -> str:
    """Bound a raw stream string for embedding in a diagnostic field.

    When the string exceeds *limit* characters the head and tail are kept
    (joined by a marker) so the stream's session preamble and its terminating
    event both survive — the two ends an operator needs to identify a format
    mismatch. ``None``/empty input yields an empty string.
    """
    if not raw:
        return ""
    if len(raw) <= limit:
        return raw
    head = raw[: limit // 2]
    tail = raw[-(limit - limit // 2):]
    return f"{head}\n... [truncated {len(raw) - limit} chars] ...\n{tail}"


def _parse_failure_evidence(result: dict, phase: str) -> str:
    """Build diagnostic evidence for a response that could not be parsed.

    Names the failure phase and, when ``_call_pi`` captured the subprocess
    stream, embeds a truncated head+tail of the raw pi output so operators can
    see the actual format that failed to parse (WL-0MU0FHSEP003PCDY AC3). The
    raw output is only present for genuine parse failures — provider errors and
    timeouts carry their own dedicated evidence and never reach this helper.
    """
    base = "Pi model output could not be parsed — raw output logged."
    raw = result.get("_unparseable_raw_stdout") if isinstance(result, dict) else None
    if raw:
        return (
            f"{base} Phase: {phase}. "
            f"Raw output (truncated): {raw[: _UNPARSEABLE_RAW_MAX_CHARS]}"
        )
    return f"{base} Phase: {phase}."


def _extract_input_tokens(raw: str) -> int | None:
    """Extract the initial input-token count from a pi ``--mode json`` stream.

    pi emits an ``agent_end`` event whose ``messages`` array contains the
    final assistant message with a ``usage`` block, e.g.
    ``{"input": 769, "output": 10, "totalTokens": 779}``. ``input`` is the
    total prompt tokens for that call (static context + user prompt) and is
    used to verify the context-reduction bound (SA-0MSISKM8F004NW1U AC2:
    fewer than 10K input tokens per audit session). Returns None when the
    stream has no usable usage data.
    """
    if not raw:
        return None
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "agent_end":
            continue
        messages = obj.get("messages")
        if not isinstance(messages, list):
            return None
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            usage = msg.get("usage")
            if isinstance(usage, dict):
                input_tokens = usage.get("input")
                if isinstance(input_tokens, int) and input_tokens >= 0:
                    return input_tokens
        return None
    return None


def _extract_provider_error(raw: str) -> str | None:
    """Return the provider error message if the Pi stream ended in a provider error.

    Scans the JSON stream for ``agent_end`` events and inspects the last
    assistant message for ``stopReason == "error"`` or an ``errorMessage``
    field (as seen with Local Proxy ``finish_reason: error`` failures where
    the model never emits its final structured output).

    Returns the error message, or ``None`` if no provider error is present.
    """
    if not raw:
        return None
    provider_error: str | None = None
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") != "agent_end":
            continue
        messages = obj.get("messages")
        if not isinstance(messages, list):
            continue
        for msg in reversed(messages):
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            stop_reason = msg.get("stopReason")
            error_message = msg.get("errorMessage")
            if stop_reason == "error" or error_message:
                provider_error = error_message or f"provider stop reason: {stop_reason}"
            break
    return provider_error


# ---------------------------------------------------------------------------
# Acceptance-criteria extractor
# ---------------------------------------------------------------------------

def _strip_trailing_commas(text: str) -> str:
    """Remove JSON trailing commas that are outside string literals.

    Models routinely emit ``{"a": 1,}`` or ``[1, 2,]`` — valid in JavaScript,
    invalid in JSON. Without this repair such a response fails to parse and
    costs a full re-ask (p50 461 s measured), so it is repaired in place.

    Only commas that are followed (after whitespace) by ``]`` or ``}`` are
    removed, and only when they appear outside a string literal, so a comma
    that is part of a value (``"list: [a,]"``) is preserved as data.
    """
    out: list[str] = []
    in_string = False
    escape_next = False
    i = 0
    length = len(text)
    while i < length:
        char = text[i]
        if escape_next:
            escape_next = False
            out.append(char)
            i += 1
            continue
        if char == "\\" and in_string:
            escape_next = True
            out.append(char)
            i += 1
            continue
        if char == '"':
            in_string = not in_string
            out.append(char)
            i += 1
            continue
        if char == "," and not in_string:
            # Look ahead past whitespace for a closing bracket.
            j = i + 1
            while j < length and text[j] in " \t\r\n":
                j += 1
            if j < length and text[j] in "]}":
                i += 1  # drop the trailing comma, keep the whitespace
                continue
        out.append(char)
        i += 1
    return "".join(out)


def _tolerant_json_array_loads(candidate: str) -> list | None:
    """Parse *candidate* as a JSON array, repairing common model slips.

    Attempts, in order:
      1. a strict ``json.loads`` of the candidate;
      2. the same after removing trailing commas outside string literals,
         plus Markdown code-fence lines (``` / ```json) that survived
         extraction.

    Returns the list on success, ``None`` when the text is genuinely not a
    JSON array. Repair never reinterprets values — it only removes syntax
    that JSON forbids — so verdict semantics are untouched
    (SA-0MVI6VNDF001VE1S AC4).
    """
    try:
        result = json.loads(candidate)
        if isinstance(result, list):
            return result
    except json.JSONDecodeError:
        pass
    repaired = _strip_trailing_commas(candidate)
    if repaired != candidate:
        try:
            result = json.loads(repaired)
            if isinstance(result, list):
                return result
        except json.JSONDecodeError:
            pass
    return None


def _extract_json_array(text: str) -> list | None:
    """Extract the last JSON array from text that may contain analysis before the array.

    Pi often returns analysis text followed by a JSON array at the end.
    This function finds the last `[` that is NOT inside a string and tries to parse.

    Tolerance (AC4, SA-0MVI6VNDF001VE1S): prose around the array, Markdown
    code fences, and trailing commas outside string literals are all accepted
    so an unusual-but-well-formed response never costs a re-ask.

    Returns the parsed list if found, otherwise None.
    """
    if not text:
        return None

    # Find positions of `[` that could start a JSON array
    # We need to skip `[` characters that are inside JSON strings
    possible_starts = []
    in_string = False
    escape_next = False

    for i, char in enumerate(text):
        if escape_next:
            escape_next = False
            continue
        if char == '\\' and in_string:
            escape_next = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        # We're not in a string
        if char == '[':
            # Check if this could be the start of a JSON array
            rest = text[i + 1:].lstrip()
            if rest and (rest[0] in ('{', '"', ']', '0', '1', '2', '3', '4', '5', '6', '7', '8', '9', '-')):
                possible_starts.append(i)

    # Try each possible start position from last to first
    for start in reversed(possible_starts):
        candidate = text[start:].strip()

        # Try the full candidate first (tolerating trailing commas)
        result = _tolerant_json_array_loads(candidate)
        if result is not None:
            return result

        # If that failed, try to find where the JSON array ends
        for end_search in range(len(candidate) - 1, 0, -1):
            if candidate[end_search] == ']':
                result = _tolerant_json_array_loads(candidate[:end_search + 1])
                if result is not None:
                    return result

    return None


#: Firm instruction prefix for the single bounded JSON re-ask
#: (SA-0MU32TCFM003B78I AC3). The re-ask is observable as context
#: ``verdict_reask`` so it can be counted independently of the first call.
_JSON_REASK_PREFIX = (
    "[READ-ONLY AUDIT] [JSON RE-ASK] Do NOT close, modify, create, or delete "
    "any work items. Do NOT execute any wl, git, or other state-modifying "
    "commands. Return ONLY a single valid JSON array — no prose, no Markdown "
    "code fences, and no commentary before or after the array. "
)
_JSON_REASK_SCHEMA = (
    "Each element MUST be an object with keys 'index' (integer), 'verdict' "
    "(one of met, unmet, partial, adjusted) and 'evidence' (a one-line note "
    "with a file:line reference). No Markdown code fences, no prose before or "
    "after the array, and no trailing comma before a closing ']' or '}'."
)

#: Strict JSON contract carried on the FIRST call of every JSON-expecting
#: phase (SA-0MVI6VNDF001VE1S AC4). Historically only the re-ask carried the
#: strict schema, so the first response often used a code fence or a trailing
#: comma and paid for a second full-length call (p50 461 s). Stating the
#: contract up front removes most re-asks at zero extra cost.
_JSON_CONTRACT_INSTRUCTION = (
    "JSON CONTRACT — Return ONLY a single valid JSON array and nothing else: "
    "no prose before or after it, no Markdown code fences, and no trailing "
    "comma before a closing ']' or '}'. "
    + _JSON_REASK_SCHEMA
    + " "
)


def _reask_json_array_once(
    issue_id: str,
    model: str,
    pi_bin: str,
    debug_log: str | None,
    timeout: int | None,
    instruction: str,
    priority: int | None = None,
    child_screen: bool = False,
    parent_screen: bool = False,
) -> list | None:
    """Issue exactly one bounded 'return only the JSON array' re-ask.

    Called at a Phase 1/2 parse site when the first response could not be
    parsed into an index-bearing verdict array. The re-ask is observable
    under the ``verdict_reask`` context and bounded by the per-call budget
    (child Phase-1 screens keep their short budget when *child_screen* is
    True, so the retry is as bounded as the call it retries —
    WL-0MU0FHSEP003PCDY AC4; the parent Phase-1 screen keeps the right-sized
    parent budget when *parent_screen* is True). Returns the recovered batch,
    or ``None`` when the single re-ask also fails (timeout, provider error, or
    unparseable output) — the caller then falls back to the conservative
    ``partial`` verdict, never ``met`` (SA-0MU32TCFM003B78I AC3/AC5).
    """
    prompt = _JSON_REASK_PREFIX + _JSON_REASK_SCHEMA + "\n\n" + instruction
    _rel_incr("verdict_reasks")
    try:
        result = _call_pi_and_maybe_log(
            issue_id, "verdict_reask", prompt,
            model=model, pi_bin=pi_bin, debug_log=debug_log,
            timeout=timeout, json_expected=True, child_screen=child_screen,
            parent_screen=parent_screen,
            priority=priority if priority is not None else Priority.MEDIUM,
        )
    except RuntimeError:
        return None
    if result.get("_timeout") or result.get("_provider_error"):
        return None
    raw = (
        result.get("extracted_text", "")
        or result.get("evidence", "")
        or result.get("text", "")
    )
    batch = _extract_json_array(raw)
    if batch is None:
        try:
            batch = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(batch, list) or not batch:
        return None
    if not any(isinstance(item, dict) and "index" in item for item in batch):
        return None
    return batch


_CHECKBOX_MARKER_RE = re.compile(r"^\[[ xX~-]\]\s*")
"""Checkbox marker prefix stripped from bullet acceptance criteria.

Matches ``[ ]``, ``[x]``, ``[X]``, ``[~]`` and ``[-]`` markers. Numbered ACs
are left untouched (see _extract_acs).
"""


def _extract_json_object(text: str, required_keys: Sequence[str] = ()) -> dict | None:
    """Extract a JSON object from text that may contain analysis before it.

    Mirrors ``_extract_json_array`` for object-shaped responses (e.g. the
    project-level summary/recommendation). Pi often returns analysis text
    followed by a JSON object at the end; this scans candidates from the last
    ``{`` backwards so the trailing object wins.

    When *required_keys* is non-empty, a candidate is returned only if it
    contains every required key with a non-empty string value; otherwise the
    scan continues so a nested fragment never shadows the real response (e.g.
    ``{"summary": "...", "meta": {...}, "recommendation": "..."}`` resolves
    to the outer object). If no candidate satisfies the required keys, the
    last parsed object is returned as a fallback.

    Returns the best parsed dict, otherwise None.
    """
    if not text:
        return None

    # Find positions of `{` that could start a JSON object, skipping `{`
    # characters that are inside JSON strings.
    possible_starts = []
    in_string = False
    escape_next = False

    for i, char in enumerate(text):
        if escape_next:
            escape_next = False
            continue
        if char == '\\' and in_string:
            escape_next = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char == '{':
            possible_starts.append(i)

    fallback: dict | None = None
    # Try each possible start position from last to first
    for start in reversed(possible_starts):
        candidate = text[start:].strip()
        parsed = _parse_json_object_prefix(candidate)
        if parsed is None:
            continue
        if fallback is None:
            fallback = parsed
        if required_keys:
            if all(
                isinstance(parsed.get(key), str) and parsed.get(key).strip()
                for key in required_keys
            ):
                return parsed
        else:
            return parsed

    return fallback


def _parse_json_object_prefix(text: str) -> dict | None:
    """Parse *text* as a JSON object, tolerating trailing content.

    First tries the full *text*; if that fails, finds the end of the
    outermost JSON object and parses just that prefix (this tolerates
    markdown fences or trailing prose after the object). Returns the dict or
    None.
    """
    try:
        result = json.loads(text)
        if isinstance(result, dict):
            return result
    except json.JSONDecodeError:
        pass

    # Find where the JSON object ends, skipping nested braces and strings.
    depth = 0
    in_str = False
    esc = False
    for end_search, char in enumerate(text):
        if esc:
            esc = False
            continue
        if char == '\\' and in_str:
            esc = True
            continue
        if char == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if char == '{':
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0:
                try:
                    result = json.loads(text[:end_search + 1])
                    if isinstance(result, dict):
                        return result
                except json.JSONDecodeError:
                    pass
                break

    return None


def _strip_checkbox(text: str) -> str:
    """Strip a leading markdown checkbox marker from *text* (bullets only)."""
    return _CHECKBOX_MARKER_RE.sub("", text, count=1)


def _normalize_heading_line(line: str) -> str:
    """Strip markdown heading / bold / angle-bracket markers from *line* so
    heading variants all match the core Acceptance / Success Criteria
    pattern (SA-0MSJLC8XA00178YD).
    """
    line = line.strip()
    line = re.sub(r"^#{1,6}\s+", "", line)
    line = line.replace("**", "")
    line = re.sub(r"<<([^>]*)>>", r"\1", line)
    return line.strip()


# Heading forms that may legitimately introduce the acceptance-criteria
# section: a real markdown heading, a bold-only line (``**Acceptance
# criteria:**``), the angle-bracket convention (``<<Acceptance>>
# <<criteria>>``), or the bare ``Acceptance Criteria:`` pseudo-heading used by
# AGENTS.md. A prose sentence that merely mentions the phrase is rejected so
# it can never start the section (SA-0MWB84J17008N4QF).
_MARKDOWN_HEADING_LINE_RE = re.compile(r"^#{1,6}\s+\S")
_BOLD_HEADING_LINE_RE = re.compile(r"^\*\*[^*]+\*\*:?$")
_ANGLE_HEADING_LINE_RE = re.compile(r"^(?:<<[^>]+>>\s*)+:?$")
_BARE_HEADING_LINE_RE = re.compile(
    r"^(?:Acceptance|Success)\s+Criteria\s*:?\s*$",
    re.IGNORECASE,
)


def _looks_like_heading(line: str) -> bool:
    """Return True when *line* is a heading form, not prose.

    Only a heading-form line may introduce the AC section; normalising and
    prefix-matching every line let a wrapped prose line beginning with
    "acceptance criteria …" masquerade as the heading and silently drop every
    real AC (SA-0MWB84J17008N4QF).
    """
    stripped = line.strip()
    if not stripped:
        return False
    return bool(
        _MARKDOWN_HEADING_LINE_RE.match(stripped)
        or _BOLD_HEADING_LINE_RE.match(stripped)
        or _ANGLE_HEADING_LINE_RE.match(stripped)
        or _BARE_HEADING_LINE_RE.match(stripped)
    )


def _extract_acs(description: str) -> list[str]:
    """Extract acceptance criteria lines from a markdown description."""
    # Prefix match — allows trailing qualifier text (e.g. "for this project").
    # Aligns with tree_coverage.extract_acceptance_criteria which uses the
    # same prefix pattern, so the audit and plan pipelines agree on what is
    # an AC section (SA-0MVY6O4WU0022DNA).
    heading_re = re.compile(
        r"^(?:Acceptance|Success)\s+Criteria",
        re.IGNORECASE,
    )
    lines = description.splitlines()
    heading_idx = None
    for idx, raw in enumerate(lines):
        if not _looks_like_heading(raw):
            continue
        if heading_re.match(_normalize_heading_line(raw)):
            heading_idx = idx
            break
    if heading_idx is None:
        return ["No acceptance criteria defined."]

    acs: list[str] = []
    for line in lines[heading_idx + 1 :]:
        stripped = line.strip()
        if re.match(r"^#{1,6}\s", stripped):
            break
        numbered = re.match(r"^\d+\.\s+(.*)", stripped)
        if numbered:
            acs.append(numbered.group(1))
            continue
        bulleted = re.match(r"^[-*]\s+(.*)", stripped)
        if bulleted:
            acs.append(_strip_checkbox(bulleted.group(1)))
            continue
        if acs and stripped:
            if line[:1].isspace():
                # Indented continuation line: fold into the current bullet.
                acs[-1] = f"{acs[-1]} {stripped}"
                continue
            break

    if not acs:
        return ["No acceptance criteria defined."]
    return acs


# ---------------------------------------------------------------------------
# Acceptance-criteria table reconciliation (SA-0MWY747SX001YBR6)
# ---------------------------------------------------------------------------
#
# The worklog ``acceptance_criteria`` table uses the status vocabulary
# ``met``, ``unmet``, ``partial`` or ``modified`` (see
# ``skill/shared/tree_coverage.py``). The audit's own per-criterion verdict
# vocabulary is ``met``, ``unmet``, ``partial`` or ``adjusted``. The two line
# up one-for-one except ``modified`` <-> ``adjusted``: both mean "implemented
# with acceptable variance from the original wording". A ``modified`` table
# row is therefore reported under the audit's ``adjusted`` verdict, carrying
# its preserved original wording (``original_text``) and the reason for the
# change (``justification``).
#
# Per-criterion status is ADVISORY (ContextHub decision Q3): it never changes
# a criterion's audit verdict and never gates closure. It only informs the
# report so a ``met`` criterion is visibly not a gap and a ``modified`` one
# shows what changed and why.

#: Source marker for criteria read from the worklog ``acceptance_criteria``
#: table, mirrored from ``shared.tree_coverage`` so a report can name the path
#: that supplied its criteria.
AC_TABLE_SOURCE = "table"

#: Source marker for criteria parsed from the description's prose section —
#: the documented fallback for a store that has not run ``wl doctor upgrade``.
AC_PROSE_SOURCE = "prose"

#: Table AC status -> audit verdict. ``modified`` is the one non-identity
#: mapping: it becomes ``adjusted`` (acceptable variance). The mapping is
#: deliberately small so an unknown status can never silently become ``met``.
AC_STATUS_TO_VERDICT: dict[str, str] = {
    "met": VERDICT_MET,
    "unmet": VERDICT_UNMET,
    "partial": VERDICT_PARTIAL,
    "modified": VERDICT_ADJUSTED,
}


def _table_status_to_verdict(status: str | None) -> str | None:
    """Map an AC-table ``status`` onto the audit verdict vocabulary.

    ``modified`` maps to ``adjusted``; every other known status maps to
    itself. An absent or unknown status returns ``None`` so an un-migrated
    (prose) criterion stays anonymous rather than being guessed at.
    """
    if not isinstance(status, str):
        return None
    return AC_STATUS_TO_VERDICT.get(status.strip().lower())


def _acs_from_rows(rows: list[dict]) -> list[str]:
    """Return the criterion texts from structured AC rows, in order."""
    return [
        row["text"]
        for row in rows
        if isinstance(row.get("text"), str)
    ]


def _prefetch_ac_rows(
    work_item_id: str,
    runner: Runner | None = None,
    worklog_dir: str | None = None,
) -> list[dict] | None:
    """The audit's ONE raw AC-row read (SA-0MX1UQUII001SXTX AC2).

    Reads the ordered rows exactly the way :func:`_compute_content_fingerprint`
    re-derives them (``shared.tree_coverage.fetch_acceptance_criteria`` with
    its default prose fallback), so the hashed payload hashes the same rows a
    later freshness gate reads byte for byte. The raw rows carry ``id`` and
    ``position`` (the digest hashes them); the audit's own normalisation
    (``_read_acs_rows``) consumes the same list without a second fetch.

    Fail-open: an unreadable table raises inside the reader, so this returns
    ``None`` — the caller must fail open to a ``None`` fingerprint (the
    pipeline re-runs) rather than hash a partial/unknown row set. A readable
    empty set returns ``[]``.
    """
    if not work_item_id:
        return None
    try:
        return fetch_acceptance_criteria(
            work_item_id, runner=runner, worklog_dir=worklog_dir,
        )
    except Exception:  # noqa: BLE001 -- fail open: never a partial digest
        return None


def _read_acs_rows(
    work_item_id: str,
    description: str,
    runner: Runner | None = None,
    worklog_dir: str | None = None,
    raw_rows: list[dict] | None = None,
) -> list[dict]:
    """Read a work item's acceptance criteria table-first, prose fallback.

    Delegates to :func:`shared.tree_coverage.fetch_acceptance_criteria` so a
    migrated store is read from the ``acceptance_criteria`` table
    (``wl ac show <id> --json``) and a store that has not run
    ``wl doctor upgrade`` falls back to the description's ``## Acceptance
    Criteria`` prose. Every returned row carries ``text``, ``status``,
    ``original_text``, ``justification`` and ``source`` (``table`` or
    ``prose``).

    *raw_rows* (SA-0MX1UQUII001SXTX) is the prefetched raw row list from
    :func:`_prefetch_ac_rows` (id/position-preserving): when given, the
    normalisation below runs over it instead of issuing a second
    ``wl ac show``. ``None`` (no prefetch — e.g. the child-verdict call
    sites) keeps the historical self-fetch.

    When the shared reader yields nothing at all, the audit's own description
    parser supplies the historical ``"No acceptance criteria defined."``
    sentinel so the zero-AC warning path is unchanged. Read-only: the table is
    never written to.
    """
    rows: list[dict] = []
    if work_item_id:
        if raw_rows is not None:
            rows = raw_rows
        else:
            try:
                rows = fetch_acceptance_criteria(
                    work_item_id,
                    runner=runner,
                    worklog_dir=worklog_dir,
                    prose_fallback=False,
                )
            except Exception:  # noqa: BLE001 -- AC reads must never abort the audit
                rows = []
    normalised: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        # Only table-backed rows replace the description prose. The shared
        # reader's own prose fallback is deliberately discarded here so the
        # audit keeps its historical `_extract_acs` parsing for an un-migrated
        # store (byte-identical prompts and verdicts) — the reader is the
        # table path only for the audit (SA-0MWY747SX001YBR6).
        if row.get("source") != AC_TABLE_SOURCE:
            continue
        text = row.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        normalised.append({
            "text": text,
            "status": row.get("status"),
            "original_text": row.get("original_text"),
            "justification": row.get("justification"),
            "source": AC_TABLE_SOURCE,
        })
    if normalised:
        return normalised
    return [
        {
            "text": text,
            "status": None,
            "original_text": None,
            "justification": None,
            "source": AC_PROSE_SOURCE,
        }
        for text in _extract_acs(description or "")
    ]


def _ac_table_metadata(row: dict | None) -> dict:
    """Return the advisory table metadata for one criterion row.

    The metadata is advisory: it is recorded on the AC result for the report
    and never used to change a verdict or gate closure.
    """
    if not isinstance(row, dict):
        return {}
    status = row.get("status")
    if not status:
        # A prose (or status-less) row carries no advisory table metadata, so
        # the verdict result keeps its historical shape.
        return {}
    return {
        "table_status": status,
        "table_verdict": _table_status_to_verdict(status),
        "original_text": row.get("original_text"),
        "justification": row.get("justification"),
        "ac_source": row.get("source"),
    }


def _attach_ac_table_metadata(
    ac_results: list[dict],
    ac_rows: list[dict] | None,
) -> list[dict]:
    """Attach advisory AC-table metadata to each verdict result.

    Results are matched to rows by criterion text, falling back to position
    when the wording is unavailable. Existing metadata is preserved
    (idempotent), so the helper can run both when results are built and again
    before the report is assembled after a bounded re-ask. A criterion with no
    table row keeps its historical shape: no advisory keys are added.
    """
    if not ac_rows:
        return ac_results
    by_text = {
        row.get("text"): row
        for row in ac_rows
        if isinstance(row.get("text"), str)
    }
    for index, result in enumerate(ac_results):
        if not isinstance(result, dict):
            continue
        row = by_text.get(result.get("text"))
        if row is None and index < len(ac_rows):
            row = ac_rows[index]
        metadata = _ac_table_metadata(row)
        for key, value in metadata.items():
            result.setdefault(key, value)
    return ac_results


def _advisory_gap_criteria(ac_results: list[dict]) -> list[dict]:
    """Return criteria whose TABLE status is a genuine gap.

    A ``met`` criterion is never a gap, and a ``modified`` criterion is
    acceptable variance (the audit's ``adjusted`` verdict) — neither is
    returned. Only ``unmet`` and ``partial`` table statuses are advisory gaps.
    This classification is informative only: it never gates closure.
    """
    gaps: list[dict] = []
    for result in ac_results:
        if not isinstance(result, dict):
            continue
        if result.get("table_status") in ("unmet", "partial"):
            gaps.append(result)
    return gaps


def _modified_ac_criteria(ac_results: list[dict]) -> list[dict]:
    """Collect the criteria whose TABLE status is ``modified``.

    Each entry carries the audit's ``adjusted`` verdict mapping, the current
    wording, the preserved ``original_text`` and the modification
    ``justification`` so the deviation is visible in the report. This is the
    same shape the plan/intake coverage review surfaces, keeping the two
    skills' reports consistent.
    """
    modified: list[dict] = []
    for result in ac_results:
        if not isinstance(result, dict):
            continue
        if result.get("table_status") != "modified":
            continue
        modified.append({
            "text": result.get("text"),
            "verdict": result.get("verdict"),
            "table_verdict": result.get("table_verdict") or VERDICT_ADJUSTED,
            "original_text": result.get("original_text"),
            "justification": result.get("justification"),
        })
    return modified


def _has_table_status(ac_results: list[dict]) -> bool:
    """Return True when any criterion carries an AC-table status."""
    return any(
        isinstance(result, dict) and result.get("table_status")
        for result in ac_results
    )


def _modified_criteria_note(
    ac_results: list[dict],
    heading: str = "### Modified criteria (advisory)",
) -> list[str]:
    """Render the advisory ``modified`` criteria section.

    Returns an empty list when no criterion has a ``modified`` table status,
    so an un-migrated/prose report is byte-identical to the historical one.
    Each entry names the mapped ``adjusted`` verdict, the current wording, the
    preserved original wording and the justification.
    """
    modified = _modified_ac_criteria(ac_results)
    if not modified:
        return []
    lines = [
        "",
        heading,
        "",
        (
            "These criteria were re-worded from their original form (table "
            "status `modified`, reported as the audit's `adjusted` verdict — "
            "acceptable variance). The original wording and the reason are "
            "shown verbatim. This is advisory only: AC status never gates "
            "closure."
        ),
        "",
    ]
    for entry in modified:
        lines.append(f"- **{entry.get('text', '')}**")
        if entry.get("original_text"):
            lines.append(f"  - Original: {entry['original_text']}")
        if entry.get("justification"):
            lines.append(f"  - Justification: {entry['justification']}")
    return lines


def _ac_table_reconciliation_payload(
    ac_results: list[dict],
    child_results: list[dict] | None = None,
) -> dict:
    """Build the machine-readable advisory AC-table reconciliation payload.

    Mirrors the report's advisory sections for ``--json`` consumers: the
    ``modified`` criteria (each with ``original_text`` and ``justification``,
    mapped to the ``adjusted`` verdict) and the criteria whose table status is
    a genuine gap (``unmet``/``partial``) — a ``met`` criterion is never a gap.
    ``advisory: true`` marks the block as informational: it never drives
    ``ready_to_close``.
    """
    modified = _modified_ac_criteria(ac_results)
    gaps = [
        {"text": r.get("text"), "table_status": r.get("table_status")}
        for r in _advisory_gap_criteria(ac_results)
    ]
    for child in child_results or []:
        child_id = child.get("id") if isinstance(child, dict) else None
        child_acs = child.get("ac_results", []) if isinstance(child, dict) else []
        for entry in _modified_ac_criteria(child_acs):
            modified.append({**entry, "child_id": child_id})
        for gap in _advisory_gap_criteria(child_acs):
            gaps.append({
                "text": gap.get("text"),
                "table_status": gap.get("table_status"),
                "child_id": child_id,
            })
    return {
        "advisory": True,
        "modified_criteria": modified,
        "gap_criteria": gaps,
        "note": (
            "AC status is advisory in this phase (ContextHub decision Q3): "
            "a `modified` status maps to the audit's `adjusted` verdict and "
            "never gates closure; a `met` criterion is never a gap."
        ),
    }


# ---------------------------------------------------------------------------
# Phase 2 file-scope manifest (SA-0MSAIXI1E005SZPV)
# ---------------------------------------------------------------------------

_FILE_SCOPE_MAX_FILES = 50
"""Maximum number of files to include in the Phase 2 file-scope manifest."""

_FILE_SCOPE_MAX_INDEX = 25
"""Maximum number of repo-index entries in the Phase 2 file-scope manifest."""


def _extract_key_files(description: str) -> list[str]:
    """Extract file paths from the work item's Key Files section.

    Scans *description* for a markdown heading like ``## Key Files`` or
    ``## Key Files (predicted)`` and returns the backtick-quoted paths listed
    beneath it (one per bullet/numbered line). Returns an empty list when no
    Key Files section is present.
    """
    if not description:
        return []
    pattern = re.compile(
        r"^#{0,4}\s*Key Files.*?$",
        re.MULTILINE | re.IGNORECASE,
    )
    match = pattern.search(description)
    if not match:
        return []
    files: list[str] = []
    for line in description[match.end():].splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if re.match(r"^#{1,6}\s", stripped):
            break  # next heading ends the Key Files section
        # Match a backtick-quoted path, e.g. ``- `path/to/file.py` — desc``
        m = re.search(r"`([^`]+)`", stripped)
        if m:
            candidate = m.group(1).strip()
        else:
            # Fall back to the first whitespace-delimited token on a bullet line
            bullet = re.match(r"^[-*]\s+(\S+)", stripped)
            candidate = bullet.group(1) if bullet else ""
        if candidate:
            files.append(candidate)
    return files


def _filter_existing_paths(paths: Sequence[str],
                           project_root: Path | None = None) -> list[str]:
    """Keep only *paths* that exist on disk (bounded, de-duplicated order).

    Deleted and transient paths are dropped so that lint-scoped runs never
    target ghost paths — without this filter, ``ruff check`` fails with
    ``E902`` (IO error) and the remediation loop then writes junk
    per-file-ignores for machine-absolute paths (SA-0MSXVXVUL0011JKX).

    *project_root* is the base for repo-relative paths; it defaults to the
    cwd-derived ``TARGET_PROJECT_ROOT`` (the launch-root fallback).

    Fail-closed (WL-0MX8WKFOG0056BZF AC2): a path that resolves **outside** an
    *explicitly supplied* *project_root* is rejected rather than admitted, and
    the historic cwd-relative ``Path(path).exists()`` fallback is gone — that
    branch let a ghost path be admitted from the runner's launch checkout,
    which is how an audit of one repository came to admit a sibling project's
    file. When no explicit root is supplied (the cwd-derived fallback used by
    :func:`_git_changed_files`) absolute paths keep the legacy existence-only
    check, because the git-derived changed set is already rooted in the
    audited repository and the fallback root is not the audit target.
    """
    explicit_root = project_root is not None
    root = (
        Path(project_root).resolve() if explicit_root
        else Path(TARGET_PROJECT_ROOT).resolve()
    )
    existing: list[str] = []
    for path in paths:
        # The ghost-path stat is best-effort: a pathological entry (e.g. a
        # path component longer than NAME_MAX, an unreadable link, or a
        # non-path payload returned by a mocked runner) raises OSError from
        # ``Path.exists()``. Skip such entries rather than letting the
        # manifest build abort (SA-0MUERWHED002FNQ4 regression: 13 audit
        # tests failed with "File name too long").
        try:
            p = Path(path)
            if p.is_absolute():
                if p.exists() and not (
                    explicit_root and _path_is_outside_root(path, root)
                ):
                    existing.append(path)
            elif (root / p).exists():
                existing.append(path)
        except OSError:
            continue
    return existing[:_FILE_SCOPE_MAX_FILES]


def _git_changed_files(runner: Runner) -> list[str]:
    """Return the list of changed/untracked files from git (bounded).

    Combines ``git diff --name-only HEAD`` and ``git status --porcelain=v1``
    so both tracked modifications and untracked files are captured.

    Deleted and transient files are filtered out so that lint-scoped runs
    never target ghost paths — without this filter, ``ruff check`` fails
    with ``E902`` (IO error) and the remediation loop then writes junk
    per-file-ignores for machine-absolute paths (SA-0MSXVXVUL0011JKX).

    Any git failure returns an empty list so the audit never breaks on
    VCS errors.
    """
    changed: list[str] = []
    try:
        proc = runner(["git", "diff", "--name-only", "HEAD"])
        if proc.returncode == 0 and proc.stdout:
            changed.extend(
                ln.strip() for ln in proc.stdout.splitlines() if ln.strip()
            )
    except Exception:  # noqa: S110, BLE001 -- git is best-effort for the manifest
        pass
    try:
        proc = runner(["git", "status", "--porcelain=v1"])
        if proc.returncode == 0 and proc.stdout:
            for ln in proc.stdout.splitlines():
                # porcelain format: "XY path" (2 status chars + space + path)
                if len(ln) >= 4:
                    path = ln[3:].strip()
                    if path and path not in changed:
                        changed.append(path)
    except Exception:  # noqa: S110, BLE001 -- git is best-effort for the manifest
        pass

    # ------------------------------------------------------------------
    # Drop ghost paths (deleted / transient files) that git reports but
    # that no longer exist on disk (SA-0MSXVXVUL0011JKX).
    # ------------------------------------------------------------------
    return _filter_existing_paths(changed)


_CODE_QUALITY_SCOPE_EMPTY_REASON = (
    "no in-scope files could be resolved (the git changed-file list is empty "
    "and no committed touched files or Key Files resolved to existing paths) "
    "— the whole-repository scan is deliberately not run "
    "(SA-0MUI5ZYO6002W3KD, SA-0MVPDTSRV0049KW2)"
)
"""Documented skip reason for an empty code-quality scope.

The audit must never silently widen an empty scope to a whole-repository
lint: on the normal post-merge state (the item's work is already committed
and the checkout is clean) that would report unrelated pre-existing findings
against this item (SA-0MUI5ZYO6002W3KD).
"""


def _filter_code_quality_scope(
    paths: Sequence[str],
    project_root: Path | None = None,
) -> list[str]:
    """Drop code-quality scan paths that leave the audited project.

    The code-quality lint must only ever touch files this project owns
    (SA-0MVPDTSRV0049KW2): a work item's ``Key Files``, a commit that touches
    a git submodule, or a comment-recorded hash can otherwise drag submodule
    files or another repository's files into the scan. ``create_quality_epics``
    then files *critical* work items against that foreign code, blocking the
    owning project's next release at the ship skill's critical-items gate.

    Two bounds are applied, each path is resolved first (``Path.resolve()``,
    so symlinks and ``..`` segments cannot smuggle a path outside the root):

    1. **Containment** — the resolved path must lie inside *project_root*;
    2. **Nested repositories** — no ancestor between the file and the project
       root may carry a ``.git`` entry (file or directory), which is how git
       marks submodules and nested checkouts.

    A path that fails resolution (unresolvable symlink, NUL byte, …) is
    dropped rather than raising, so a pathological entry can never abort the
    audit. In-scope paths are returned **unchanged and in order**, never
    rewritten, re-ordered or widened. When nothing survives, the empty result
    means "lint nothing" — callers must skip the scan with
    ``_CODE_QUALITY_SCOPE_EMPTY_REASON`` (never a whole-repository fallback).

    *project_root* defaults to the cwd-derived ``TARGET_PROJECT_ROOT``,
    matching ``_filter_existing_paths`` so the filter cannot silently widen
    to an unrelated root.
    """
    root = (
        Path(project_root).resolve() if project_root is not None
        else Path(TARGET_PROJECT_ROOT).resolve()
    )
    kept: list[str] = []
    dropped = 0
    for path in paths:
        try:
            candidate = Path(path)
            if not candidate.is_absolute():
                candidate = root / candidate
            resolved = candidate.resolve()
        except (OSError, RuntimeError, ValueError):
            # Unresolvable entry (dangling link, NUL byte, loop): never
            # abort the audit on a pathological path — drop it instead.
            dropped += 1
            continue
        if resolved == root or root not in resolved.parents:
            # Outside the audited project (a sibling repository, an absolute
            # Key File, or a ``..`` escape that resolved out of bounds).
            dropped += 1
            continue
        if _inside_nested_git_repo(resolved, root):
            dropped += 1
            continue
        kept.append(path)
    if dropped:
        print(
            f"Warning: dropped {dropped} path(s) from the code-quality scope "
            f"(outside project root or inside a nested git repository) — "
            f"linting {len(kept)} in-scope file(s) only (SA-0MVPDTSRV0049KW2).",
            file=sys.stderr,
        )
    return kept[:_FILE_SCOPE_MAX_FILES]


def _inside_nested_git_repo(resolved: Path, root: Path) -> bool:
    """True when a ``.git`` marker sits between *resolved* and *root*.

    Walks the ancestors of *resolved* up to (but excluding) *root* and
    returns True as soon as an ancestor carries a ``.git`` entry — either a
    directory (a nested checkout) or a file (a git submodule's gitlink). The
    root itself is never examined, so a normal clone's top-level ``.git``
    does not mark every file nested.
    """
    for parent in resolved.parents:
        if parent == root:
            return False
        if root not in parent.parents:
            return False
        if (parent / ".git").exists():
            return True
    return False


def _resolve_code_quality_scope(
    runner: Runner,
    issue_id: str,
    work_item: dict | None = None,
    comments: Sequence[dict] | None = None,
    project_root: Path | None = None,
) -> list[str]:
    """Resolve the file scope for the audit's code-quality scans.

    Both code-quality call sites (the Phase 1 scan and the remediation
    re-scan) MUST resolve scope through this helper so neither can fall back
    to the whole repository (SA-0MUI5ZYO6002W3KD AC5).

    Resolution order:

    1. the git changed-file list (``git diff --name-only HEAD`` +
       ``git status --porcelain``) — the working-tree changes; then
    2. the item's committed *touched* files (``_resolve_touched_files``:
       files in commits referencing the item id, commit shas recorded in
       its comments, and its Key Files). This is the source that keeps an
       already-merged item in scope: its work is committed and the checkout
       is clean, so (1) is empty.

    Returns ``[]`` when no scope can be resolved. An empty result means
    "lint nothing": callers MUST skip the scan with a documented reason
    (``_CODE_QUALITY_SCOPE_EMPTY_REASON``), because ``_run_ruff_check``
    treats a falsy ``files`` argument as a WHOLE-PROJECT scan — passing
    ``None`` or ``[]`` would scan the entire repository.

    The surviving paths stay relative to *project_root* when their source
    was; the linter invocation pins its subprocess cwd to *project_root*
    (:func:`linter_runner._invoke_pinned`), so a launch from a different
    checkout cannot re-resolve them against the launch root and fabricate
    ``E902`` ghost findings (SA-0MWQZGQVH003JWG1, WL-0MWTZEDWG008YMGQ).
    """
    changed = _git_changed_files(runner)
    if changed:
        # Both scope sources are bounded to the audited project: a changed
        # path can itself be a submodule path or escape the root via ``..``
        # (SA-0MVPDTSRV0049KW2 AC3).
        return _filter_code_quality_scope(changed, project_root)
    touched = _resolve_touched_files(
        runner, issue_id, work_item=work_item, comments=comments,
    ) or []
    existing = _filter_existing_paths(touched, project_root)
    return _filter_code_quality_scope(existing, project_root)


def _repo_index(runner: Runner, max_entries: int = _FILE_SCOPE_MAX_INDEX,
                max_root_files: int = _FILE_SCOPE_MAX_FILES,
                project_root: Path | None = None) -> list[str]:
    """Return a lightweight repo index (top-level entries with file counts).

    Uses ``git ls-files`` to count files per top-level path and returns the
    ``max_entries`` largest buckets as ``path/ (N files)`` strings. Root-level
    files are aggregated under ``(root)/`` but the first ``max_root_files``
    root file names are listed inline (e.g. ``(root)/ (16 files): install.sh,
    remote, ...``) so repos whose distinctive top-level markers are all
    root-level files stay verifiable by the file-scope manifest check
    (SA-0MSUBX8PP0087OEA). On git failure, falls back to a best-effort
    listing of *project_root*'s top-level entries (defaulting to the
    cwd-derived ``TARGET_PROJECT_ROOT``).
    """
    buckets: dict[str, int] = {}
    root_files: list[str] = []
    try:
        proc = runner(["git", "ls-files"])
        if proc.returncode == 0 and proc.stdout:
            for ln in proc.stdout.splitlines():
                rel = ln.strip()
                if not rel:
                    continue
                top = rel.split("/", 1)[0] if "/" in rel else "(root)"
                buckets[top] = buckets.get(top, 0) + 1
                if top == "(root)":
                    root_files.append(rel)
    except Exception:  # noqa: S110, BLE001 -- git is best-effort for the manifest
        pass

    if not buckets:
        # Best-effort fallback: list top-level entries of the per-audit
        # target project root (defaults to the cwd-derived launch root).
        try:
            root = _audit_target_root(project_root)
            for entry in sorted(root.iterdir()):
                if entry.name.startswith("."):
                    continue
                if entry.is_dir():
                    buckets[entry.name] = len(list(entry.iterdir()))
                else:
                    buckets["(root)"] = buckets.get("(root)", 0) + 1
                    root_files.append(entry.name)
        except OSError:
            return []

    ordered = sorted(buckets.items(), key=lambda kv: -kv[1])[:max_entries]
    lines: list[str] = []
    for name, count in ordered:
        line = f"{name}/ ({count} files)"
        if name == "(root)" and root_files:
            shown = sorted(root_files)[:max_root_files]
            line += ": " + ", ".join(shown)
            if len(root_files) > max_root_files:
                line += ", ..."
        lines.append(line)
    return lines


def _phase1_evidence_refs(ac_results: list[dict],
                          max_refs: int = _FILE_SCOPE_MAX_FILES) -> list[str]:
    """Extract file:line references from Phase 1 evidence (P4).

    Scans each AC result's ``evidence`` for ``path:line`` patterns and
    returns them (bounded) so Phase 2 verifies named files rather than
    re-exploring the repo.
    """
    refs: list[str] = []
    seen: set[str] = set()
    for r in ac_results:
        evidence = _evidence_text(r.get("evidence"))
        for m in re.finditer(r"([\w./-]+\.\w+):(\d+)", evidence):
            ref = f"{m.group(1)}:{m.group(2)}"
            if ref not in seen:
                seen.add(ref)
                refs.append(ref)
        if len(refs) >= max_refs:
            break
    return refs


_WORK_ITEM_EVIDENCE_MAX_CHARS = 12000
"""Cap for the work-item comments evidence block injected into audit prompts.

Bounded so a long comment history cannot inflate the Phase 1 / Phase 2 prompt
without limit; comments are reproduced in order up to this many characters.
"""


def _build_work_item_evidence_block(
    comments: Sequence[dict] | None,
    *,
    max_chars: int = _WORK_ITEM_EVIDENCE_MAX_CHARS,
) -> str:
    """Render the item's own comments as a bounded read-only evidence block.

    Some acceptance criteria are satisfied by evidence recorded on the work
    item itself rather than in the codebase — e.g. an execution-log criterion
    ("the rc=0 results are recorded as a comment on this item") or a runtime
    command result (``wl doctor upgrade --dry-run --json``). The Phase 1 parent
    screen and the Phase 2 parent deep analysis historically carried only the
    FILE SCOPE manifest + the AC list, so such a criterion could never be
    verified and was graded a false-negative ``unmet``.

    Read-only: the block never mutates parsed verdicts. Returns ``""`` when
    there are no comments so those prompts stay byte-for-byte unchanged.
    """
    if not comments:
        return ""
    entries: list[str] = []
    total = 0
    for comment in comments:
        if isinstance(comment, dict):
            text = str(comment.get("comment", "") or "").strip()
            author = str(comment.get("author", "") or "").strip() or "unknown"
            created = str(comment.get("createdAt", "") or "").strip()
        else:
            text = str(comment).strip()
            author, created = "unknown", ""
        if not text:
            continue
        header = f"--- comment by {author}"
        if created:
            header += f" ({created})"
        entry = f"{header} ---\n{text}"
        remaining = max_chars - total
        if remaining <= 0:
            break
        if len(entry) > remaining:
            suffix = "\n…[truncated]"
            keep = max(0, remaining - len(suffix))
            entry = entry[:keep] + suffix
        entries.append(entry)
        total += len(entry)
        if total >= max_chars:
            break
    if not entries:
        return ""
    return (
        "WORK ITEM EVIDENCE — comments recorded on this item are reproduced "
        "below as read-only evidence. If a criterion requires a verification "
        "result that is recorded in a comment (for example a command exit "
        "code, a drifted-DB exercise, or a `wl doctor --dry-run` output), "
        "treat that comment as valid evidence and do NOT mark the criterion "
        "'unmet' merely because the evidence lives in a comment rather than "
        "in a code file.\n\n"
        + "\n\n".join(entries)
        + "\n\n"
    )


def _build_file_scope_manifest(issue: dict, ac_results: list[dict],
                               runner: Runner | None = None,
                               project_root: Path | None = None) -> str:
    """Build the file-scope manifest injected into the Phase 2 prompt.

    Combines the work item's Key Files, the git changed-file list, the
    item's committed *touched* files (resolved via
    ``_resolve_touched_files``), a lightweight repo index, and Phase 1
    evidence file:line refs (P4). The manifest lets the model verify
    in-scope files without unbounded repository exploration (the dominant
    Phase 2 cost).

    The touched-file source is essential on the normal post-implementation
    checkout: the item's work is committed and the working tree is clean, so
    ``_git_changed_files`` contributes nothing and the manifest would
    otherwise omit the item's real changes — producing false "outside the
    manifest" verdicts (SA-0MUJNZ5RN0078B5M).

    Paths are de-duplicated across the Key Files / Changed files / Touched
    files sections so each file is listed once, and the combined listing is
    bounded by ``_FILE_SCOPE_MAX_FILES``. *runner* is used for git queries
    and defaults to ``_default_runner``.
    """
    if runner is None:
        runner = _default_runner

    sections: list[str] = []

    key_files = _extract_key_files(issue.get("description", ""))
    if key_files:
        key_lines = "\n".join(f"- `{f}`" for f in key_files[:_FILE_SCOPE_MAX_FILES])
        sections.append(f"Key Files (from the work item):\n{key_lines}")

    # Committed touched files: on a clean checkout this is the ONLY source
    # that captures the item's real changes (SA-0MUJNZ5RN0078B5M). Resolve
    # before rendering the Changed-files section so the two can be diffed.
    # Guard on a non-empty id: an empty ``--grep=`` would match every commit.
    issue_id = str(issue.get("id", "") or "")
    touched = []
    if issue_id:
        touched = _resolve_touched_files(
            runner, issue_id, work_item=issue,
        ) or []
    touched_set = set(touched)
    key_set = set(key_files)

    changed = _git_changed_files(runner)
    changed = [f for f in changed if f not in key_set]
    if changed:
        changed_lines = "\n".join(f"- `{f}`" for f in changed)
        sections.append(f"Changed files (git diff / status):\n{changed_lines}")

    # Only list touched paths not already covered by Key Files / changed so
    # each file is named once and the bounded budget is spent on new paths.
    touched_only = sorted(touched_set - key_set - set(changed))
    if touched_only:
        touched_lines = "\n".join(
            f"- `{f}`" for f in touched_only[:_FILE_SCOPE_MAX_FILES]
        )
        sections.append(
            f"Touched files (from the item's commits):\n{touched_lines}"
        )

    refs = _phase1_evidence_refs(ac_results)
    if refs:
        ref_lines = "\n".join(f"- `{f}`" for f in refs)
        sections.append(f"Phase 1 evidence file:line references:\n{ref_lines}")

    index = _repo_index(runner, project_root=project_root)
    if index:
        index_lines = "\n".join(f"- {f}" for f in index)
        sections.append(f"Repository index (top-level layout):\n{index_lines}")

    if not sections:
        return "No file scope manifest available — verify criteria against the most relevant implementation files."
    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------

# Sentinel to detect when model/model_source were not explicitly passed
_MISSING = object()


#: Evidence substring marking an AC whose in-main-slot child screen has not
#: yet been executed by the invoking session (SA-0MT2XRGEU0009QRE).
MAIN_SLOT_PENDING_EVIDENCE = "main-session review"
#: Suffix of the resumable pending-screens signal file (SA-0MU32TE120012T49).
PENDING_SCREENS_SIGNAL_SUFFIX = ".pending-screens.json"


def _pending_main_slot_child_ids(child_results: list[dict]) -> list[str]:
    """Return ids of children whose ACs are pending in-main-slot review.

    In-main-slot mode marks each unexecuted child AC ``partial`` with
    evidence containing :data:`MAIN_SLOT_PENDING_EVIDENCE`. This is the
    single detection point used to surface the explicit child-audit gate
    and to write the resumable pending-screens signal
    (SA-0MU32TE120012T49).
    """
    pending: list[str] = []
    for child in child_results or []:
        cid = str(child.get("id", "") or "")
        acs = child.get("ac_results") or []
        if not cid or not acs:
            continue
        if any(
            a.get("verdict") == VERDICT_PARTIAL
            and MAIN_SLOT_PENDING_EVIDENCE in str(a.get("evidence", ""))
            for a in acs
        ):
            pending.append(cid)
    return pending


def _write_pending_screens_signal(
    pending_ids: list[str],
    issue_id: str,
    owning_root: str | Path | None,
    explicit_dir: str | None = None,
) -> None:
    """Persist or clear the resumable in-main-slot pending-screens signal.

    Writes ``<issue_id>.pending-screens.json`` listing the child ids whose
    main-slot screens remain and removes it when none remain, so a
    subsequent run can complete exactly those children without a full
    re-audit (SA-0MU32TE120012T49 AC3). Best-effort: a failure never breaks
    the audit.
    """
    directory = resolve_checkpoint_dir(owning_root, explicit_dir)
    if directory is None:
        return
    signal = Path(directory) / f"{issue_id}{PENDING_SCREENS_SIGNAL_SUFFIX}"
    try:
        if not pending_ids:
            signal.unlink(missing_ok=True)
            return
        Path(directory).mkdir(parents=True, exist_ok=True)
        payload = {
            "issue_id": issue_id,
            "pending_child_screens": list(pending_ids),
            "instructions": (
                "Perform each emitted [AUDIT_IN_MAIN_SLOT_WORK] child screen, "
                "persist the child audit with "
                "`wl audit-set <child> --ready-to-close <yes|no> "
                "--audit-file <path-to-report>`, then re-run the parent "
                "audit; the signal is cleared automatically when no screens "
                "remain."
            ),
        }
        tmp = signal.with_name(signal.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(signal)
    except OSError:
        pass


def _is_unserviced_main_slot_child(
    child: dict,
    stale_pending_ids: set[str] | None,
) -> bool:
    """True when *child* is an UN-SERVICED in-main-slot child from a previous run.

    Reads the persisted ``<issue_id>.pending-screens.json`` signal written
    by the PREVIOUS run (the *stale* pending ids, see
    :func:`_read_pending_screens_signal`) plus the child's own pending
    state: a child named in the stale signal whose ``ac_results`` still
    carry the unserviced in-main-slot pending marker (``partial`` +
    :data:`MAIN_SLOT_PENDING_EVIDENCE`) was left pending by an invoking
    session that never serviced its ``[AUDIT_IN_MAIN_SLOT_WORK]`` screens.
    The parent must not re-block its readiness decision on such a child
    (SA-0MVAWFUU0004VW45 AC2). Whether the child INHERITS a previously
    stored verdict or is reported NOT-ASSESSED is decided by the caller via
    :func:`_child_has_stored_verdict`.
    """
    cid = str(child.get("id", "") or "")
    if not cid or not stale_pending_ids or cid not in stale_pending_ids:
        return False
    acs = child.get("ac_results") or []
    return any(
        a.get("verdict") == VERDICT_PARTIAL
        and MAIN_SLOT_PENDING_EVIDENCE in str(a.get("evidence", ""))
        for a in acs
    )


def _child_has_stored_verdict(child: dict) -> bool:
    """True when *child* carries a previously stored child-audit verdict.

    The child-verdict reuse path (LP-0MSQ32MF200675AR) records
    ``reused_from`` (the child audit's audited-at timestamp) plus an
    explicit ``child_audit_ready`` bool when it reuses a persisted child
    audit. An unserviced in-main-slot child carrying such markers INHERITS
    the stored verdict instead of being reported not-assessed
    (SA-0MVAWFUU0004VW45 AC2).
    """
    return bool(child.get("reused_from")) or child.get("child_audit_ready") is not None


def _child_audit_verdict_blocks(child: dict) -> bool:
    """True when *child*'s own audit verdict must block the parent's readiness.

    A serviced child whose OWN persisted audit says ``Ready to close: No``
    carries ``child_audit_not_ready`` together with ``reused_from`` (both
    recorded by the child-verdict reuse path) and the blocking
    ``ac_results`` copied from that audit. Being assessed is not the same as
    being ready, so its blocking verdicts keep blocking the parent even when
    its stage (``in_review``) would otherwise exempt it from the AC
    aggregation (SA-0MVSTZ71J001P67S D2 / parent AC3).

    The ``reused_from`` marker is required: it distinguishes a child whose
    own audit judged it (the reuse path) from a child whose verdict was
    tainted by a parent-triggered re-screen, which stays exempt for
    snapshot-exempt children (SA-0MVI35BIU002MTZQ F3a).
    """
    return bool(child.get("child_audit_not_ready")) and bool(
        child.get("reused_from")
    )


def _child_acs_assessed_in_run(child: dict) -> bool:
    """True when *child* carries real (non-pending) acceptable verdicts.

    The child-verdict reuse pre-pass runs BEFORE child screening, so a child
    with no stored verdict is tagged ``child_audit_ready = False`` at that
    point. The screening that follows (separate-process Phase-1, or the
    budget-exceeded re-screen) then fills ``ac_results`` with real verdicts
    without touching that flag — so the flag alone cannot distinguish
    "never judged" from "judged by this run".

    A child whose criteria were all judged acceptable by this run has been
    assessed; reporting it as ``not_assessed`` misleads a reader (and an
    orchestrator grepping reason codes) into treating a fully screened child
    as an unjudged one (MS-0MVQO6N34007DHP8). A child whose screens are still
    pending main-session review, whose screening was budget-exceeded, or
    whose verdicts include anything but ``met``/``adjusted`` is NOT
    considered assessed here, so the existing ``not_assessed`` semantics are
    preserved for genuinely unjudged and blocking children.
    """
    acs = child.get("ac_results") or []
    if not acs or child.get("budget_exceeded"):
        return False
    if any(
        a.get("verdict") == VERDICT_PARTIAL
        and MAIN_SLOT_PENDING_EVIDENCE in str(a.get("evidence", ""))
        for a in acs
    ):
        return False
    return all(
        a.get("verdict") in (VERDICT_MET, VERDICT_ADJUSTED) for a in acs
    )


def _unserviced_main_slot_child_ids(
    child_results: list[dict],
    stale_pending_ids: set[str] | None,
) -> set[str]:
    """Ids of *child_results* that are un-serviced in-main-slot children.

    The stale-signal subtraction point shared by the report-assembly and
    JSON-payload paths: every such child is subtracted from the pending
    gate before the readiness calculation (SA-0MVAWFUU0004VW45 AC2).
    """
    return {
        str(c.get("id", "") or "")
        for c in child_results or []
        if _is_unserviced_main_slot_child(c, stale_pending_ids)
    }


def _classify_child_assessment_reason(
    child: dict,
    stale_pending_ids: set[str] | None,
) -> str | None:
    """Return a machine-parseable reason code for a child's assessment state.

    Reasons (SA-0MVAWFYZE0040SQ3 AC3):

    * ``unserviced_in_main_slot`` — the child is an un-serviced in-main-slot
      child from a previous run (stale pending-screens signal present, ac_results
      carry the unserviced pending marker).  Whether the parent inherits a
      stored verdict or not is a separate concern; the reason always names the
      unserviced-in-main-slot origin.
    * ``not_assessed`` — the child is genuinely not-assessed: no stored
      verdict AND no acceptable verdict from this run's screening (pending
      screens, budget-exceeded screening, or blocking verdicts).
    * ``None`` — the child is assessed (stored-verdict-inherited, screened to
      an acceptable verdict by this run, in_review, done, exempt, etc.) and
      does not need a diagnostic.

    The caller decides whether to surface the code in the report or JSON payload.
    """
    if _is_unserviced_main_slot_child(child, stale_pending_ids):
        return REASON_UNSERVICED_IN_MAIN_SLOT
    # A child whose child_audit_ready is False and which is not unserviced is
    # not-assessed ONLY when this run never judged its criteria. A child this
    # run screened to an acceptable verdict (child_audit_ready is still False
    # because it was set before screening) HAS been assessed — the flag means
    # "no stored verdict at pre-pass time", not "never judged"
    # (MS-0MVQO6N34007DHP8).
    # A child whose OWN persisted audit judged it NOT ready HAS been
    # assessed: the child-verdict reuse path records ``child_audit_not_ready``
    # (plus ``reused_from``) and fills ``ac_results`` from that audit. Its
    # blocking verdicts still block the parent's readiness — being assessed is
    # not being ready — but reporting it ``not_assessed`` ("never judged")
    # misstates the child's state (SA-0MVSTZ71J001P67S D2 / parent AC3).
    if child.get("child_audit_not_ready") and child.get("reused_from"):
        return None
    if (
        child.get("child_audit_ready") is False
        and not _child_acs_assessed_in_run(child)
    ):
        return REASON_NOT_ASSESSED
    return None


def _read_pending_screens_signal(
    issue_id: str,
    owning_root: str | Path | None,
    explicit_dir: str | None = None,
) -> set[str]:
    """Read the resumable in-main-slot pending-screens signal of a previous run.

    Returns the set of child ids whose in-main-slot screens were left
    pending by the PREVIOUS run (the *stale* pending ids), or an empty set
    when no signal exists (no previous in-main-slot run, checkpointing
    disabled, or all screens serviced/cleared). Best-effort: a missing or
    unreadable file yields an empty set, never an error
    (SA-0MVAWFUU0004VW45 AC2).
    """
    directory = resolve_checkpoint_dir(owning_root, explicit_dir)
    if directory is None:
        return set()
    signal = Path(directory) / f"{issue_id}{PENDING_SCREENS_SIGNAL_SUFFIX}"
    try:
        if not signal.is_file():
            return set()
        payload = json.loads(signal.read_text(encoding="utf-8"))
        return set(payload.get("pending_child_screens") or [])
    except (OSError, ValueError, TypeError):
        return set()


def _format_blocking_children(children: list[dict]) -> str:
    """Render pre-review children for the report's summary line.

    Mirrors the naming used by ``_has_phase1_blocking_issues`` so the
    human-readable summary names the same children that block closure
    (SA-0MUA4Q431008HIH0 / SA-0MUD5R5EQ000D1V2).
    """
    return ", ".join(
        f"{c.get('title') or c.get('id', '?')} "
        f"({c.get('id', '?')}, {c.get('stage', '?')})"
        for c in children
    )


def _assemble_issue_report(issue: dict, ac_results: list[dict],
                           child_results: list[dict],
                           code_quality_findings: list[dict] | None = None,
                           code_quality_fixes_applied: int = 0,
                           code_quality_skipped_reason: str | None = None,
                           fp_screen_results: list[dict] | None = None,
                           remediation_results: dict | None = None,
                           model: str | None = _MISSING,
                           model_source: str | None = _MISSING,
                           phase2_completed: bool = False,
                           phase2_skip_note: str | None = None,
                           green_run_sha: str | None = None,
                           auto_green_run_sha: str | None = None,
                           test_skill_run_sha: str | None = None,
                           herdr_green_run_sha: str | None = None,
                           content_fingerprint: str | None = None,
                           merge_gate_evidence: str | None = None,
                           snapshot_exempt: set[str] | None = None,
                           stale_pending_ids: set[str] | None = None,
                           classification: str | None = None,
                           audit_scope: str | None = None) -> str:
    """Assemble the canonical issue-mode audit report.

    *ac_results* is a list of ``{"text": ..., "verdict": ..., "evidence": ...}``.
    *child_results* is a list of child review dicts with keys:
      ``title``, ``id``, ``status``, ``stage``, ``ac_results``.
    *code_quality_findings* is an optional list of finding dicts from
      code quality checks. Each dict has ``severity``, ``file``, ``line``,
      ``message``, ``linter``, ``code`` keys.
    *code_quality_skipped_reason* is an optional string explaining why
      code quality was not run (e.g., no linters available).
    *fp_screen_results* is the optional list of false-positive screen
      entries (see ``_parse_fp_screen_response``). When provided, the Code
      Quality section lists each screened finding's classification +
      justification, and only critical/high findings NOT classified
      ``confident-false-positive`` block closure (SA-0MST01O4G002VPBR AC4).
    *remediation_results* is the optional dict from ``_run_remediation_loop``
      (T2/F2). When the loop ran (iterations > 0 or exhaustion), the Code
      Quality section gains a ``#### Remediation loop`` subsection listing
      the applied config-fix commits, the fingerprint re-hash, and the
      cap-exhaustion outcome.
    *model* is the name of the model used for the audit (e.g.,
      ``"opencode-go/deepseek-v4-flash"``). When not provided, no model
      line is emitted (backward compatibility). When provided as ``None``
      or empty string, the fallback ``Model: manual (no provider)`` is used.
    *model_source* is the source of the model (``"local"`` or ``"remote"``).
      When provided alongside *model*, produces
      ``Model: <model> (provider: <source>)``.
    *green_run_sha* is the operator-attested green-run commit sha (when a
      valid ``--green-run``/``AUDIT_GREEN_RUN`` attestation was accepted).
      When provided, a ``Green run attestation: <sha>`` line is emitted near
      the ``Ready to close`` header so the report records the external
      evidence the execution-dependent ACs were marked met on.

    *auto_green_run_sha* is the automatically-verified green-run commit sha
      (when a green full-suite run was found read-only in the per-repo test
      cache, SA-0MSIU5HFI0024D7W). When provided, an
      ``Automatic green run evidence: <sha> (cached full-suite run)`` line is
      emitted near the header so the report records the evidence source.

    *test_skill_run_sha* is the executed full-suite commit sha (when the
      ``--run-tests`` path executed the suite via the test skill and it
      passed, SA-0MSJELSWS002UF60). When provided, a
      ``Test skill run evidence: <sha> (executed full-suite run, --run-tests)``
      line is emitted near the header so the report records the evidence
      source distinctly from the cache-consumption path.

    *herdr_green_run_sha* is the herdr package-suite commit sha (when a green
      cached herdr run was found read-only under the ``herdr`` or
      ``group:herdr`` cache key for a herdr-touching item,
      WL-0MVHP5NTU009PA3I). When provided, a
      ``Herdr suite evidence: <sha> (cached herdr package-suite run)`` line is
      emitted near the header. It is recorded separately from the full-suite
      evidence because a herdr entry never satisfies a full-suite AC (AC2).

    *content_fingerprint* is the content fingerprint (a sha256 over the work
      item's own title + description + — for the current schema — its ordered
      AC rows, zero git calls, see
      ``_compute_content_fingerprint``) captured at audit time. When provided,
      a versioned ``Audit content fingerprint (v<schema>): <hex>`` line is
      emitted (the marker tracks the newest accepted schema)
      near the header so the persisted report carries the freshness gate data
      (SA-0MSKB6US1009CNHT, SA-0MVIDI8E00063OOP). The line is parsed back by
      ``_extract_content_fingerprint``.

    *audit_scope* is an optional pre-formatted ``## Audit Scope`` section
      (heading + body) stating the resolved code root and the worklog root.
      When provided it is emitted near the header on **every** assembled
      report — with or without an explicit ``--code-root`` — so the persisted
      report always records which repository the evidence came from
      (LP-0MVZ6R5H8007NYLR AC4 / child LP-0MWDDRWX6006YE0Z AC1). The caller
      resolves the roots from ``_AuditContext`` before assembly.

    *classification* is the optional transient cause token (``timeout`` /
      ``provider_error`` / ``unparseable_output`` / ``concurrency_cap``) for
      a run whose verdicts came from an infrastructure fallback
      (WL-0MW2F2T1I001ZNH7 AC2). When ``None`` (the default) the cause is
      derived from ``_INFRA_FALLBACK_MARKERS`` present in the AC evidence.
      When set, the report carries ``Audit classification: transient
      (verdict_assembly_failure: <classification>)`` immediately after the
      ``Ready to close:`` first line; a clean run emits no classification
      line.

    Ready-to-close logic:
      - All acceptance criteria (parent + children) must be ``met`` or ``adjusted``.
        ``adjusted`` criteria represent acceptable variance and do not block closure.
        ``warning`` criteria (e.g. zero-AC sentinel where ACs could not be extracted)
        are **not** acceptable and will produce ``Ready to close: No``.
        (SA-0MSRLLQ0V008EW3J)
      - All non-deleted children must be in ``in_review`` or ``done`` stage.
        Children with ``status: in_progress`` but ``stage: in_review`` are
        acceptable and do NOT block closure.
      - Children in ``in_review`` or ``done`` stage are exempt from child
        audit verdict checks. Per the audit spec, children in ``in_review``
        do NOT block closure — only pre-review stages (``idea``,
        ``intake_complete``, ``plan_complete``) block.
      - Code quality findings: critical or high severity findings block closure
        ("Ready to close: No"). Medium and low findings produce warnings
        but do NOT block closure.
    """
    # UN-SERVICED in-main-slot children (SA-0MVAWFUU0004VW45 AC2): a child
    # whose screens were left pending by a PREVIOUS run (stale
    # pending-screens signal) and whose ac_results still carry the unserviced
    # pending marker is subtracted from the pending gate below. With a
    # previously STORED verdict the parent INHERITS it — the child's partial
    # acs no longer count against all_ac_acceptable (the stored verdict
    # governs); without one the child is NOT-ASSESSED — its acs still count
    # (partial ⇒ not acceptable ⇒ the parent is never reported ready).
    unserviced_ids = _unserviced_main_slot_child_ids(child_results, stale_pending_ids)

    # Child-assessment reason diagnostics (SA-0MVAWFYZE0040SQ3 AC3): classify
    # every child and collect greppable diagnostic lines.
    child_reasons: dict[str, str] = {}
    for c in child_results:
        cid = str(c.get("id", "") or "")
        reason = _classify_child_assessment_reason(c, stale_pending_ids)
        if reason:
            child_reasons[cid] = reason

    # F3a (SA-0MVI35BIU002MTZQ, corrected RCA §5): child AC verdicts
    # contribute to the parent's closure ONLY when the child is not an
    # ASSESSED exempt child. An assessed exempt child (in_review/done/deleted
    # or snapshot-exempt AND carrying a stored verdict) must not block the
    # parent through a tainted/incorrect AC verdict produced by a
    # parent-triggered re-screen — otherwise the exemption-aware checks that
    # follow (`all_children_reviewed`, `any_child_audit_not_ready`) are
    # defeated by this aggregation. A child with NO stored verdict (e.g. an
    # unserviced in-main-slot screen) is NOT assessed and still counts, so it
    # can never be reported ready.
    child_acs: list[dict] = []
    blocking_child_acs: list[tuple[str, dict]] = []
    for c in child_results:
        cid = str(c.get("id", "") or "")
        # Un-serviced children whose stored verdict the parent INHERITS
        # contribute no ACs (the stored verdict governs); un-serviced
        # children without one are NOT-ASSESSED and still count.
        if cid in unserviced_ids and _child_has_stored_verdict(c):
            continue
        # Assessed exempt children do not block through their AC verdicts —
        # EXCEPT a child whose own audit said not-ready: that verdict is a
        # real judgement and must keep blocking (parent AC3).
        if (
            _child_is_exempt(c, snapshot_exempt)
            and _child_has_stored_verdict(c)
            and not _child_audit_verdict_blocks(c)
        ):
            continue
        for a in c.get("ac_results", []):
            child_acs.append(a)
            if a.get("verdict") not in _ACCEPTABLE_VERDICTS:
                blocking_child_acs.append((cid, a))
    all_ac_acceptable = all(
        r["verdict"] in _ACCEPTABLE_VERDICTS
        for r in ac_results + child_acs
    )
    # Check that all active children are in in_review or done stage.
    # The stage check is independent of inherited_pass (parent-first
    # pass-through, SA-0MSKB6VJA005N43F): an inherited child is always in
    # review, so only the actual stage counts here. A pre-review child must
    # block closure even if an inherited pass was recorded
    # (SA-0MUA4Q431008HIH0 / SA-0MUD5R5EQ000D1V2).
    # Snapshot-exempt children (SA-0MUJAPC680078396): children that were
    # in_review/done at audit start remain exempt even if demoted by a
    # cascade-triggered re-audit.
    active_children = [c for c in child_results if c.get("stage") not in ("", None)]
    all_children_reviewed = all(
        _child_is_exempt(c, snapshot_exempt)
        or c.get("stage") in ("in_review", "done")
        for c in active_children
    )

    # Check each active (non-exempt) child's persisted audit verdict
    # Exempt children: status=deleted, completed/done, in_review, inherited_pass,
    # or snapshot-exempt (SA-0MUJAPC680078396).
    non_exempt_children = [c for c in active_children if not _child_is_exempt(c, snapshot_exempt)]
    any_child_audit_not_ready = any(
        c.get("child_audit_ready") is False
        for c in non_exempt_children
    )

    # Code quality blocking: critical or high findings block closure
    # unless the false-positive screen classified them
    # confident-false-positive (uncertain findings stay blocking).
    cq_findings = code_quality_findings or []
    has_blocking_cq = bool(_effective_blocking_findings(
        cq_findings, fp_screen_results or []
    ))

    ready_before_cq = "Yes" if (all_ac_acceptable and all_children_reviewed and not any_child_audit_not_ready) else "No"
    if ready_before_cq == "Yes" and has_blocking_cq:
        ready = "No"
    else:
        ready = ready_before_cq

    # Transient classification (WL-0MW2F2T1I001ZNH7 AC2): an explicit cause
    # (passed by callers when the run degraded) wins; otherwise derive it
    # from infra-fallback markers in AC evidence, so a "No" verdict produced
    # solely by an infrastructure failure is distinguishable from a genuine
    # model assessment. A clean run carries no classification line.
    if classification is None:
        classification = _classify_infra_fallback(ac_results, child_results)
    classification_lines: list[str] = []
    if classification:
        classification_lines = [
            ("Audit classification: transient "
             f"(verdict_assembly_failure: {classification})")
        ]

    # Explicit child-audit execution gate (SA-0MU32TE120012T49): in-main-slot
    # pending child screens are never presented as a normal result. The gate
    # names the child ids and how to complete them, and forces Ready=No.
    pending_child_screens = [
        cid for cid in _pending_main_slot_child_ids(child_results)
        if cid not in unserviced_ids
    ]
    gate_lines: list[str] = []
    if pending_child_screens:
        ready = "No"
        gate_lines = [
            "",
            f"Child screens pending: {len(pending_child_screens)} (main-slot) — "
            + ", ".join(pending_child_screens)
            + ". Perform each emitted [AUDIT_IN_MAIN_SLOT_WORK] screen, persist "
            "the child audit with `wl audit-set <child> --ready-to-close "
            "<yes|no> --audit-file <path-to-report>`, then re-run the parent "
            "to collect the verdicts.",
        ]

    # Build model line (only when model/model_source was explicitly provided)
    issue_id_label = issue.get("id", "") or "unknown"
    if model is not _MISSING:
        effective_model = (model or "").strip() or "manual"
        effective_source = ((model_source or "") if model_source is not _MISSING else "").strip()
        if effective_source:
            model_line = f"Model: {effective_model} (provider: {effective_source})"
        else:
            model_line = f"Model: {effective_model} (no provider)"
        lines = [
            f"Ready to close: {ready}",
            *classification_lines,
            *gate_lines,
            "",
            f"Audit report for work item {issue_id_label}",
            "",
            model_line,
        ]
        if green_run_sha:
            lines.append("")
            lines.append(f"Green run attestation: {green_run_sha}")
        if auto_green_run_sha:
            lines.append("")
            lines.append(
                f"Automatic green run evidence: {auto_green_run_sha} "
                "(cached full-suite run)"
            )
        if test_skill_run_sha:
            lines.append("")
            lines.append(
                f"Test skill run evidence: {test_skill_run_sha} "
                "(executed full-suite run)"
            )
        if herdr_green_run_sha:
            lines.append("")
            lines.append(
                f"Herdr suite evidence: {herdr_green_run_sha} "
                "(cached herdr package-suite run)"
            )
        if content_fingerprint:
            lines.append("")
            lines.append(f"{AUDIT_CONTENT_FINGERPRINT_PREFIX}{content_fingerprint}")
        if audit_scope:
            lines.extend(["", audit_scope])
        lines.extend(["", "## Summary", ""])
    else:
        lines = [
            f"Ready to close: {ready}",
            *classification_lines,
            *gate_lines,
            "",
            f"Audit report for work item {issue_id_label}",
        ]
        if green_run_sha:
            lines.append("")
            lines.append(f"Green run attestation: {green_run_sha}")
        if auto_green_run_sha:
            lines.append("")
            lines.append(
                f"Automatic green run evidence: {auto_green_run_sha} "
                "(cached full-suite run)"
            )
        if test_skill_run_sha:
            lines.append("")
            lines.append(
                f"Test skill run evidence: {test_skill_run_sha} "
                "(executed full-suite run)"
            )
        if herdr_green_run_sha:
            lines.append("")
            lines.append(
                f"Herdr suite evidence: {herdr_green_run_sha} "
                "(cached herdr package-suite run)"
            )
        if content_fingerprint:
            lines.append("")
            lines.append(f"{AUDIT_CONTENT_FINGERPRINT_PREFIX}{content_fingerprint}")
        if audit_scope:
            lines.extend(["", audit_scope])
        lines.extend(["", "## Summary", ""])

    # Count verdicts across parent criteria only (children have their own
    # section below).
    _met_count = sum(1 for r in ac_results if r["verdict"] == VERDICT_MET)
    adjusted_count = sum(1 for r in ac_results if r["verdict"] == VERDICT_ADJUSTED)
    unmet_count = sum(1 for r in ac_results if r["verdict"] == VERDICT_UNMET)
    partial_count = sum(1 for r in ac_results if r["verdict"] == VERDICT_PARTIAL)
    # Provider errors are reported distinctly from parse failures
    # (SA-0MU32TFKB0012ALC AC1/AC2).
    _provider_error_count = sum(
        1 for r in (
            ac_results
            + [c for cr in child_results for c in cr.get("ac_results", [])]
        )
        if "Pi provider error" in _evidence_text(r.get("evidence"))
    )

    # NOTE (SA-0MVI35BIU002MTZQ, corrected RCA §5): every ``not_reviewed``
    # reference below is inside the Ready=No branch, so it cannot DRIVE the
    # verdict — an earlier draft's claim that it contradicts the verdict was
    # disproven. The verified misattribution (F3b) is handled explicitly by
    # the ``blocking_child_acs`` branch in the narrative below.
    not_reviewed = [
        c for c in child_results
        if c.get("stage") not in ("in_review", "done", "")
    ]

    # A pending in-main-slot child screen forces Ready=No and must be
    # presented as the child-audit execution gate (not as a normal result),
    # even when the parent's own ACs pass — the gate text lives in the
    # Ready=No branch below.
    if ready_before_cq == "Yes" and not pending_child_screens:
        if has_blocking_cq:
            lines.append(
                "All acceptance criteria are met and children are reviewed, "
                "but code quality findings block closure."
            )
        else:
            parts = []
            parts.append(
                f"All {len(ac_results)} acceptance criteria for work item "
                f"{issue.get('id', '?')} are acceptable"
            )
            if adjusted_count > 0:
                parts.append(f"({adjusted_count} with acceptable variance)")
            if all_children_reviewed:
                parts.append(". All children are in in_review or done stage.")
            elif not_reviewed:
                parts.append(
                    ". Children not yet in in_review/done stage: "
                    f"{_format_blocking_children(not_reviewed)}."
                )
            if phase2_skip_note:
                parts.append(f" Phase 2 deep analysis skipped: {phase2_skip_note}.")
            elif phase2_completed:
                parts.append(" Deep code analysis (Phase 2) completed and confirmed all verdicts.")
            lines.append(" ".join(parts))
    else:
        if pending_child_screens:
            lines.append(
                f"Child-audit execution gate: {len(pending_child_screens)} child "
                "screen(s) pending main-slot review ("
                + ", ".join(pending_child_screens)
                + "). Ready to close is blocked until each emitted "
                "[AUDIT_IN_MAIN_SLOT_WORK] screen is performed and its child "
                "audit persisted, then the parent is re-run. See the child-audit "
                "execution contract in the audit reference."
            )
        elif not phase2_completed and any(
            r["verdict"] == VERDICT_PARTIAL
            and "pending deep code review" in _evidence_text(r.get("evidence"))
            for r in ac_results
        ):
            lines.append(
                "Phase 1 automated screening detected blocking issues. "
                "All 'met' verdicts have been demoted to 'partial' (pending deep code review). "
                "Phase 2 deep analysis was skipped. Resolve Phase 1 blockers and re-audit."
            )
        elif unmet_count > 0 and not_reviewed:
            lines.append(
                f"{unmet_count} acceptance criteria not met AND "
                f"{len(not_reviewed)} children not yet in in_review/done stage: "
                f"{_format_blocking_children(not_reviewed)}."
            )
        elif unmet_count > 0:
            lines.append(
                f"{unmet_count} of {len(ac_results)} acceptance criteria for "
                f"work item {issue.get('id', '?')} are not met."
            )
        elif partial_count > 0:
            lines.append(
                f"{partial_count} of {len(ac_results)} acceptance criteria are "
                f"only partially met."
            )
        elif blocking_child_acs:
            # F3b (SA-0MVI35BIU002MTZQ, corrected RCA §5): when the parent's
            # own ACs are all acceptable, the blocker comes from child AC
            # aggregation — name it explicitly (ids + fallback provenance)
            # instead of blaming the children's stages, which misdirects the
            # operator to a stage problem the exemption already neutralised.
            blocking_ids: list[str] = []
            for cid, _ac in blocking_child_acs:
                if cid and cid not in blocking_ids:
                    blocking_ids.append(cid)
            tainted = [
                ac for _cid, ac in blocking_child_acs
                if any(marker in _evidence_text(ac.get("evidence"))
                       for marker in _INFRA_FALLBACK_MARKERS)
            ]
            provenance = ""
            if tainted:
                provenance = (
                    f" {len(tainted)} of these came from an infrastructure "
                    "fallback (timeout/parse/provider error), not a model "
                    "assessment, so they do not reflect an explicit 'No'."
                )
            lines.append(
                f"{len(blocking_child_acs)} child acceptance criteria not "
                f"acceptable ({', '.join(blocking_ids)}); the children's own "
                f"stages are not the blocker.{provenance}"
            )
        elif not_reviewed:
            lines.append(
                f"{len(not_reviewed)} children not yet in in_review/done stage: "
                f"{_format_blocking_children(not_reviewed)}."
            )
        else:
            lines.append(
                "Ready to close is No: one or more criteria are not met."
            )

    if _provider_error_count:
        lines.append(
            f"Provider errors: {_provider_error_count} acceptance criteria "
            "could not be evaluated because the Pi provider returned an error "
            "(distinct from a JSON parse failure); see the affected evidence."
        )

    lines.append("")
    lines.append("## Acceptance Criteria Status")
    lines.append("")
    # Advisory AC-table status (SA-0MWY747SX001YBR6): the column only appears
    # when at least one criterion came from the acceptance-criteria table, so
    # an un-migrated/prose report keeps its historical layout byte-for-byte.
    show_table_status = _has_table_status(ac_results)
    if show_table_status:
        lines.append("| # | Criterion | Verdict | Table status | Evidence |")
        lines.append("|---|-----------|---------|--------------|----------|")
    else:
        lines.append("| # | Criterion | Verdict | Evidence |")
        lines.append("|---|-----------|---------|----------|")

    if ac_results and ac_results[0].get("text") == "No acceptance criteria defined.":
        lines.append("")
        lines.append("No acceptance criteria defined.")
    else:
        for i, r in enumerate(ac_results, 1):
            evidence = r.get("evidence", "") or ""
            if show_table_status:
                table_status = r.get("table_status") or "—"
                lines.append(
                    f"| {i} | {r['text']} | {r['verdict']} | {table_status} | {evidence} |"
                )
            else:
                lines.append(
                    f"| {i} | {r['text']} | {r['verdict']} | {evidence} |"
                )

    # Advisory ``modified`` criteria (SA-0MWY747SX001YBR6): a re-worded row is
    # surfaced with its preserved original wording and justification under the
    # audit's ``adjusted`` verdict. Advisory only — never a closure gate; the
    # section is omitted entirely when no criterion is ``modified``.
    lines.extend(_modified_criteria_note(ac_results))

    # Merge gate evidence (SA-0MT456M27001LRTL): the Phase 1 gate's
    # integration check command + result, recorded in the persisted report
    # so the ancestor/merge verification is audit evidence (AC1/AC2/AC4).
    # Placed after the AC table so the gate is visible but never distracts
    # from the criterion verdicts.
    if merge_gate_evidence:
        lines.extend(["", "## Merge Gate Evidence (Phase 1)", ""])
        lines.extend(merge_gate_evidence.splitlines())
        lines.append("")

    # Variance Decisions section: appears when any parent or child criterion
    # has 'adjusted' verdict
    variance_criteria = [
        {"index": i + 1, "source": "parent", "text": r["text"], "evidence": r.get("evidence", "") or ""}
        for i, r in enumerate(ac_results)
        if r["verdict"] == VERDICT_ADJUSTED
    ]
    for child in child_results:
        for i, r in enumerate(child.get("ac_results", [])):
            if r["verdict"] == VERDICT_ADJUSTED:
                variance_criteria.append({
                    "index": i + 1,
                    "source": f"child ({child.get('id', '')})",
                    "text": r["text"],
                    "evidence": r.get("evidence", "") or "",
                })

    if variance_criteria:
        lines.append("")
        lines.append("## Variance Decisions")
        lines.append("")
        lines.append("The following acceptance criteria have acceptable variance."
                      " These criteria were adjusted during implementation but"
                      " satisfy the user story intent.")
        lines.append("")
        lines.append("| # | Source | Criterion | Justification |")
        lines.append("|---|--------|-----------|---------------|")
        for vc in variance_criteria:
            lines.append(
                f"| {vc['index']} | {vc['source']} | {vc['text']} | {vc['evidence']} |"
            )

    lines.append("")
    lines.append("## Children Status")
    lines.append("")

    # Child-assessment reason diagnostics (SA-0MVAWFYZE0040SQ3 AC3): emit a
    # greppable diagnostic line for every child that is unserviced-in-main-slot
    # or genuinely not-ready.  The line is machine-parseable (``REASON_*``
    # tokens) and human-readable.
    if child_reasons:
        reason_parts = [
            f"[{reason}] {cid}"
            for cid, reason in sorted(child_reasons.items())
        ]
        lines.append("Child assessment reasons: " + ", ".join(reason_parts))
        lines.append("")

    if not child_results:
        lines.append("No children.")
    else:
        capped = len(child_results) > _CHILDREN_CAP
        reviewed = child_results[:_CHILDREN_CAP]
        for child in reviewed:
            lines.append(
                f"### {child['title']} ({child['id']}) — "
                f"{child['status']}/{child['stage']}"
            )
            lines.append("")
            if child.get("reused_from"):
                # Child-verdict reuse (LP-0MSQ32MF200675AR): the child's
                # fresh valid audit (content fingerprint unchanged + verdict
                # present) was reused — no fresh audit was performed, so the
                # verdict table comes from the child's own report.
                lines.append(
                    f"**Child verdict reused from {child['reused_from']} — "
                    "content unchanged, no fresh audit performed.**"
                )
                lines.append("")
            if child.get("inherited_pass"):
                # Parent-first pass-through (SA-0MSKB6VJA005N43F): the child
                # inherited the parent's pass — explicit, never silent.
                lines.append(
                    "**Inherited from parent pass** — the parent audit found no "
                    "gaps, so this child was not independently audited."
                )
                lines.append("")
            elif child.get("pass_through") == "unrelated_to_gaps":
                lines.append(
                    "**Not audited (unrelated to parent gaps)** — the parent "
                    "audit has gaps in other areas; this child is not mapped to "
                    "any gap and was not audited."
                )
                lines.append("")
            if child.get("ac_results"):
                lines.append("| # | Criterion | Verdict | Evidence |")
                lines.append("|---|-----------|---------|----------|")
                for i, r in enumerate(child["ac_results"], 1):
                    evidence = r.get("evidence", "") or ""
                    lines.append(
                        f"| {i} | {r['text']} | {r['verdict']} | {evidence} |"
                    )
            else:
                lines.append("No acceptance criteria defined.")
            lines.append("")

        if capped:
            remaining = len(child_results) - _CHILDREN_CAP
            lines.append(
                f"*{_CHILDREN_CAP} children reviewed; {remaining} omitted for brevity.*"
            )

    lines.append("")
    lines.append("### Code Quality")
    lines.append("")

    cq_findings = code_quality_findings or []
    cq_fixes = code_quality_fixes_applied
    fp_results = fp_screen_results or []
    rem = remediation_results or {}

    if code_quality_skipped_reason:
        lines.append(f"Code quality check skipped: {code_quality_skipped_reason}")
    elif not cq_findings and cq_fixes == 0:
        lines.append("No code quality issues found.")
    elif not cq_findings and cq_fixes > 0:
        lines.append(f"All issues auto-fixed by **{cq_fixes}** linter(s).")
        lines.append("No remaining issues.")
    else:
        effective_blocking = _effective_blocking_findings(cq_findings, fp_results)
        if effective_blocking:
            lines.append(
                "**Critical and/or high severity findings detected — "
                "these block closure.**"
            )
        elif any(
            f.get("severity") in ("critical", "high") for f in cq_findings
        ):
            lines.append(
                "**Critical/high severity findings were screened as "
                "confident false positives — they no longer block closure.**"
            )
        else:
            lines.append(
                "**Medium/low severity findings detected — "
                "these are reported as warnings and do not block closure.**"
            )
        findings_cap = _resolve_max_findings_in_report()
        total_findings = len(cq_findings)
        rendered_findings = cq_findings[:findings_cap]
        lines.append("")
        lines.append("| # | Severity | File | Line | Message | Linter | Code |")
        lines.append("|---|----------|------|------|---------|--------|------|")
        for i, f in enumerate(rendered_findings, 1):
            lines.append(
                f"| {i} | {f.get('severity', '?')} | "
                f"{f.get('file', '?')} | {f.get('line', 0)} | "
                f"{f.get('message', '')} | {f.get('linter', '?')} | "
                f"{f.get('code', '')} |"
            )
        if total_findings > findings_cap:
            omitted = total_findings - findings_cap
            lines.append("")
            lines.append(
                f"*{omitted} additional findings omitted for brevity "
                f"(showing {findings_cap} of {total_findings}; "
                f"cap: {findings_cap}).*"
            )

        # False-positive screen section (SA-0MST01O4G002VPBR AC3/AC4):
        # per-finding classifications + justifications surface in the
        # human-readable report. Screen-failed runs annotate every entry.
        # Capped to the same limit as the findings table so the rendered
        # report stays bounded (WL-0MSS55LFU00973S2).
        if fp_results:
            rendered_fp = fp_results[:findings_cap]
            lines.append("")
            lines.append("#### False-positive screen")
            lines.append("")
            any_failed = any(e.get("screen_failed") for e in fp_results)
            if any_failed:
                lines.append(
                    "**Screen degraded (provider error / timeout / unparseable "
                    "output) — all findings defaulted to uncertain (caution-first).**"
                )
                lines.append("")
            lines.append("| # | File | Line | Code | Classification | Justification |")
            lines.append("|---|------|------|------|----------------|---------------|")
            for e in rendered_fp:
                f = e.get("finding", {})
                lines.append(
                    f"| {e.get('index', 0) + 1} | {f.get('file', '?')} | "
                    f"{f.get('line', 0)} | {f.get('code', '?')} | "
                    f"{e.get('classification', '?')} | "
                    f"{e.get('justification', '')} |"
                )
            if len(fp_results) > findings_cap:
                fp_omitted = len(fp_results) - findings_cap
                lines.append("")
                lines.append(
                    f"*{fp_omitted} additional false-positive screen entries "
                    f"omitted for brevity (showing {findings_cap} of "
                    f"{len(fp_results)}).*"
                )

    # Remediation loop section (SA-0MST01OIN008MXYT / F2): applied
    # config-fix commits + fingerprint re-hash + cap-exhaustion outcome.
    # Rendered outside the findings branch so a successful remediation
    # (which clears the findings) still surfaces the loop record.
    if (rem.get("iterations") or rem.get("exhausted")
            or rem.get("chore_items") or rem.get("chore_failures")
            or rem.get("chores_reused") or rem.get("waived_findings")):
        lines.append("")
        lines.append("#### Remediation loop")
        lines.append("")
        lines.append(
            f"Config-fix iterations: {rem.get('iterations', 0)} / "
            f"{rem.get('max_iterations', REMEDIATION_MAX_ITERATIONS_DEFAULT)}"
        )
        if rem.get("exhausted"):
            lines.append(
                f"**Cap exhausted — persisting findings remain blocking "
                f"'genuine' ({REMEDIATION_EXHAUSTED_ANNOTATION}).**"
            )
        for c in rem.get("commits", []):
            fp_after = c.get("fingerprint_after") or "unavailable"
            change = c.get("change") or "per-file-ignores"
            lines.append(
                f"- Commit {c.get('sha') or 'n/a'} ({c.get('file', '?')}) "
                f"— {change}; fingerprint re-hashed after commit: {fp_after}"
            )
        for ci in rem.get("chore_items", []):
            commit_ref = ci.get("commit_sha")
            if commit_ref:
                lines.append(
                    f"- Chore work item {ci.get('id', '?')} tracks the "
                    f"config fix (commit {commit_ref})"
                )
            else:
                lines.append(
                    f"- Chore work item {ci.get('id', '?')} tracks a "
                    f"medium/low false positive — {FP_CHORE_ANNOTATION}"
                )
        for cr in rem.get("chores_reused", []):
            lines.append(
                f"- Chore work item {cr.get('id', '?')} already tracks "
                f"{cr.get('key', '?')} — reused, no duplicate created"
            )
        for wf in rem.get("waived_findings", []):
            justification = wf.get("justification") or "accepted"
            lines.append(
                f"- {wf.get('key', '?')} accepted as a false positive "
                f"({justification}) — no chore, not blocking"
            )
        for f in rem.get("chore_failures", []):
            ref = (f.get("change")
                   or (f.get("finding", {}).get("code", "?") if isinstance(
                       f.get("finding"), dict) else "?"))
            lines.append(
                f"- ⚠ Chore tracking failed ({f.get('error', '')}) — "
                f"{ref}; the commit stands, the finding stays blocking "
                f"'genuine'"
            )

    lines.append("")
    return "\n".join(lines)


def _assemble_child_audit_report(child: dict, ac_results: list[dict],
                                 model: str | None = _MISSING,
                                 model_source: str | None = _MISSING,
                                 content_fingerprint: str | None = None) -> str:
    """Assemble an audit report for a single child work item.

    *child* is a dict with keys ``title``, ``id``, ``status``, ``stage``.
    *ac_results* is a list of ``{"text": ..., "verdict": ..., "evidence": ...}``.
    *model* is the name of the model used for the audit. When not provided,
      no model line is emitted. When ``None`` or empty, the fallback
      ``Model: manual (no provider)`` is used.
    *model_source* is the source of the model (``"local"`` or ``"remote"``).
    *content_fingerprint* is the content fingerprint (a sha256 over the child's
      own title + description payload, zero git calls, see
      ``_compute_content_fingerprint`` — schema 3 also covers the ordered AC
      rows) captured at audit time. When provided, a versioned
      ``Audit content fingerprint (v<schema>): <hex>`` line is emitted near
      the header using the newest accepted prefix (currently ``(v3)``), so the
      persisted child report stays content-gate-able on future parent runs
      (LP-0MSQ32MF200675AR, SA-0MVIDI8E00063OOP, SA-0MX1TWA02003XA6F).

    Ready-to-close logic:
      - All acceptance criteria must be ``met`` or ``adjusted``.
        ``adjusted`` criteria represent acceptable variance and do not block closure.
    """
    all_acceptable = all(r["verdict"] in _ACCEPTABLE_VERDICTS for r in ac_results) if ac_results else False
    ready = "Yes" if all_acceptable else "No"

    lines = [
        f"Ready to close: {ready}",
        "",
    ]

    # Build model line (only when model was explicitly provided)
    if model is not _MISSING:
        effective_model = (model or "").strip() or "manual"
        effective_source = ((model_source or "") if model_source is not _MISSING else "").strip()
        if effective_source:
            lines.append(f"Model: {effective_model} (provider: {effective_source})")
        else:
            lines.append(f"Model: {effective_model} (no provider)")
        lines.append("")

    if content_fingerprint:
        lines.append(f"{AUDIT_CONTENT_FINGERPRINT_PREFIX}{content_fingerprint}")
        lines.append("")

    lines.extend([
        "## Summary",
        "",
        (f"Child work item audit for {child['title']} ({child['id']}). "
        f"Status: {child['status']}/{child['stage']}."),
        "",
        "## Acceptance Criteria Status",
        "",
    ])

    # Advisory AC-table status (SA-0MWY747SX001YBR6): the column only appears
    # when the child's criteria came from the acceptance-criteria table.
    show_table_status = _has_table_status(ac_results)
    if show_table_status:
        lines.append("| # | Criterion | Verdict | Table status | Evidence |")
        lines.append("|---|-----------|---------|--------------|----------|")
    else:
        lines.append("| # | Criterion | Verdict | Evidence |")
        lines.append("|---|-----------|---------|----------|")

    if not ac_results:
        lines.append("")
        lines.append("No acceptance criteria defined.")
    else:
        for i, r in enumerate(ac_results, 1):
            evidence = r.get("evidence", "") or ""
            if show_table_status:
                table_status = r.get("table_status") or "—"
                lines.append(
                    f"| {i} | {r['text']} | {r['verdict']} | {table_status} | {evidence} |"
                )
            else:
                lines.append(
                    f"| {i} | {r['text']} | {r['verdict']} | {evidence} |"
                )

    # Advisory ``modified`` criteria, shown with original text + justification.
    lines.extend(_modified_criteria_note(ac_results))

    variance_criteria = [
        {"index": i + 1, "text": r["text"], "evidence": r.get("evidence", "") or ""}
        for i, r in enumerate(ac_results)
        if r["verdict"] == VERDICT_ADJUSTED
    ]
    if variance_criteria:
        lines.append("")
        lines.append("## Variance Decisions")
        lines.append("")
        lines.append("The following acceptance criteria have acceptable variance:")
        lines.append("")
        lines.append("| # | Criterion | Justification |")
        lines.append("|---|-----------|---------------|")
        for vc in variance_criteria:
            lines.append(
                f"| {vc['index']} | {vc['text']} | {vc['evidence']} |"
            )

    lines.append("")
    return "\n".join(lines)


def _persist_child_audit(
    child_id: str,
    child_title: str,
    child_status: str,
    child_stage: str,
    ac_results: list[dict],
    pi_bin: str = "pi",
    model: str | None = None,
    model_source: str | None = None,
    worklog_dir: str | None = None,
    content_fingerprint: str | None = None,
    runner: Runner | None = None,
) -> tuple[bool, str]:
    """Assemble and persist an audit report for a single child work item.

    *model* and *model_source* are passed through to
    ``_assemble_child_audit_report()`` for inclusion in the child report.
    *worklog_dir* is forwarded to ``persist_audit`` so the wl invocation
    targets the correct worklog store regardless of the caller's cwd.
    *content_fingerprint* (when provided) is embedded in the child report so
    parent-persisted child audits stay content-gate-able on future runs
    (LP-0MSQ32MF200675AR).

    **Lifecycle neutrality (SA-0MVI35BIU002MTZQ AC1/AC2,
    WL-0MX58L8GA003HXM6).** A child audit persisted by a parent run is a
    read-only side effect of the parent: it must never change the child's
    lifecycle. Two layers enforce that:

    1. ``persist_audit(..., preserve_lifecycle=True)`` writes the verdict with
       ``--preserve-lifecycle``, so ``wl`` never demotes the child — no
       demotion means no restore, which removes the race that used to leave a
       delivered child parked at ``open``/``plan_complete``
       (SA-0MX613YUO004C5ZL).
    2. The captured pre-persist (status, stage) is still restored when the
       readback shows the lifecycle moved — the safety net for a child demoted
       by a legacy ``wl`` build (or by an injected ``persist_audit`` that
       predates the keyword). A restore that cannot be confirmed is persisted
       as a comment on the child naming the prior lifecycle, never
       stderr-only. *runner* (the parent's injectable runner) is used for the
       readback/restore; when omitted (unit tests / callers without one) no
       restore is attempted. The restore also un-blocks any dependent the
       transient reversion cascaded to ``blocked`` (the worklog dependency
       engine reconciles on the child's update).

    Returns (rc, report_text).
    rc == 0 on success; rc == PERSIST_CONTENT_INVALID (4) when only the
    compact fallback notice was persisted (usable, identity/readback guards
    pass); any other non-zero rc means NOTHING was persisted — callers abort
    the parent run rather than emit a misleading parent report whose child
    audits never landed (LP-0MSQ32HNR007AI6B).
    On failure the report text is still returned so callers can log it.
    """
    child = {
        "title": child_title,
        "id": child_id,
        "status": child_status,
        "stage": child_stage,
    }
    report = _assemble_child_audit_report(
        child, ac_results, model=model, model_source=model_source,
        content_fingerprint=content_fingerprint,
    )

    rc = _persist_child_report(child_id, report, worklog_dir)
    if runner is not None:
        # Undo the `audit-set` reversion side effect immediately so the
        # demotion window is as short as possible (dependents blocked by the
        # transient revert are un-blocked by the restore via the worklog's
        # dependency reconcile). Tainted verdicts take the same restore path
        # — an infra-fallback 'No' must never demote a child
        # (SA-0MVI35BIU002MTZQ AC2).
        _restore_child_pre_audit_lifecycle(
            child_id, child_status, child_stage,
            runner=runner, worklog_dir=worklog_dir,
        )
    return rc, report


def _persist_child_report(child_id: str, report: str, worklog_dir: str | None) -> int:
    """Persist a cascade child audit with lifecycle preservation.

    A child verdict persisted by its parent's audit is a read-only side effect:
    it is written with ``preserve_lifecycle=True`` so ``wl`` never demotes the
    child in the first place (WL-0MX58L8GA003HXM6, SA-0MX613YUO004C5ZL AC2).
    No demotion means no restore, which removes the race that left delivered
    children parked at ``open``/``plan_complete``.

    Injected/stubbed ``persist_audit`` callables that predate the
    ``preserve_lifecycle`` keyword still work: a ``TypeError`` naming that
    keyword falls back to the legacy call, and the captured-pre-audit restore
    below remains the safety net (including for a legacy ``wl`` build, where
    ``persist_audit`` itself degrades to the legacy write).
    """
    try:
        return persist_audit(
            child_id, report, worklog_dir=worklog_dir, preserve_lifecycle=True,
        )
    except TypeError as exc:
        if "preserve_lifecycle" not in str(exc):
            raise
        print(
            "Warning: persist_audit does not accept preserve_lifecycle; "
            "falling back to the legacy demote-then-restore child persist.",
            file=sys.stderr,
        )
        return persist_audit(child_id, report, worklog_dir=worklog_dir)


def _record_child_lifecycle_failure(
    child_id: str,
    pre_status: str,
    pre_stage: str,
    reason: str,
    runner: Runner,
    worklog_dir: str | None = None,
) -> None:
    """Persist a comment naming the prior lifecycle when a restore fails.

    A restore failure used to be stderr-only while the audit still exited 0,
    so a demoted delivered child could go unnoticed until the parent epic
    audit failed (WL-0MX58L8GA003HXM6 AC1). The comment is the durable record;
    the stderr warning stays as the operator's immediate signal.
    """
    comment = (
        "Audit lifecycle restore FAILED: this child audit was persisted by its "
        f"parent's audit and the child was demoted. The restore to "
        f"{pre_status}/{pre_stage} could not be confirmed ({reason}). "
        f"Recovery: if the delivered work is already merged, run "
        f"`wl update {child_id} --status {pre_status} --stage {pre_stage}`."
    )
    try:
        _run_wl(
            runner,
            ["wl", "comment", "add", child_id,
             "--comment", comment, "--author", "audit-runner", "--json"],
            worklog_dir=worklog_dir,
        )
    except RuntimeError as exc:
        print(
            f"Warning: could not record the failed lifecycle restore on "
            f"{child_id}: {exc}",
            file=sys.stderr,
        )


def _restore_child_pre_audit_lifecycle(
    child_id: str,
    pre_status: str,
    pre_stage: str,
    runner: Runner,
    worklog_dir: str | None = None,
) -> bool:
    """Restore a child's pre-audit lifecycle after a parent-persisted audit.

    ``wl audit-set --ready-to-close no`` reverts ``completed``/``in_review``
    to ``open``/``plan_complete`` with no knowledge of audit exemptions or
    fallback provenance (SA-0MVI35BIU002MTZQ). A parent-persisted child
    audit is a read-only side effect of the parent run, so the captured
    pre-audit (status, stage) is restored when the readback shows it changed
    (which can only be a demotion — ``audit-set`` never promotes).

    The restore is best-effort but verified: a ``wl update`` is only issued
    when the live state actually diverged, and the result is read back.
    Failures are logged, never fatal — the audit itself already persisted.

    Returns True when the child's live state equals the captured pre-audit
    state after the restore (or was never changed), False when the state
    could not be verified/restored.
    """
    if not pre_status or not pre_stage:
        return True
    safe_status, safe_stage = _coerce_valid_status_stage(pre_status, pre_stage)
    actual = _read_item_lifecycle_state(runner, child_id, worklog_dir)
    if actual is None:
        # Unverifiable readback: never blind-write a restore that could
        # clobber a concurrent change.
        print(
            f"Warning: could not verify child {child_id} lifecycle after "
            "parent-persisted audit (wl show failed); skipping restore.",
            file=sys.stderr,
        )
        _record_child_lifecycle_failure(
            child_id, pre_status, pre_stage, "wl show readback failed",
            runner, worklog_dir,
        )
        return False
    if actual == (safe_status, safe_stage):
        return True
    try:
        _run_wl(
            runner,
            ["wl", "update", child_id,
             "--status", safe_status, "--stage", safe_stage, "--json"],
            worklog_dir=worklog_dir,
        )
    except RuntimeError as exc:
        print(
            f"Warning: failed to restore child {child_id} to its pre-audit "
            f"lifecycle ({safe_status}/{safe_stage}): {exc}",
            file=sys.stderr,
        )
        _record_child_lifecycle_failure(
            child_id, safe_status, safe_stage, f"wl update failed: {exc}",
            runner, worklog_dir,
        )
        return False
    after = _read_item_lifecycle_state(runner, child_id, worklog_dir)
    if after != (safe_status, safe_stage):
        print(
            f"Warning: child {child_id} lifecycle restore to "
            f"({safe_status}/{safe_stage}) not confirmed (readback "
            f"{after}); manual check recommended.",
            file=sys.stderr,
        )
        _record_child_lifecycle_failure(
            child_id, safe_status, safe_stage,
            f"readback after restore was {after}", runner, worklog_dir,
        )
        return False
    print(
        f"Parent-persisted child audit left {child_id} lifecycle-neutral: "
        f"restored {actual[0]}/{actual[1]} -> "
        f"{safe_status}/{safe_stage}.",
        file=sys.stderr,
    )
    return True


def _assemble_project_report(summary: str, recommendation: str) -> str:
    """Assemble the canonical project-mode audit report."""
    lines = [
        "Ready to close: No",
        "",
        "## Summary",
        "",
        summary,
        "",
        "## Recommendation",
        "",
        recommendation,
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Debug / debug-log helpers
# ---------------------------------------------------------------------------

def _debug_log_dir(project_root: Path | None = None) -> Path:
    """Return the debug-log scratch directory (outside .worklog/ and repo).

    Defaults to ``~/.audit_debug/<project-slug>/`` so debug files never sit in
    scanned paths (the 9.5 GB .worklog audit_debug dump was a scan trap).
    The slug is derived from *project_root* — the per-audit target project
    root — so debug artefacts are attributable to the audited project even
    when the runner was launched from a foreign cwd (SA-0MULGDABC001T11L).
    When *project_root* is omitted the cwd-derived ``TARGET_PROJECT_ROOT`` is
    used. The directory is created lazily by callers via ``_write_debug_log``.
    """
    home = Path.home()
    root = _audit_target_root(project_root)
    slug = "".join(c if (c.isalnum() or c in "-_") else "-" for c in root.name)
    return home / ".audit_debug" / (slug or "project")


def _default_debug_log_path(issue_id: str, context: str,
                            project_root: Path | None = None) -> Path:
    """Return a sensible default path for debug logs.

    Tests monkeypatch this helper so callers should use it rather than
    hard-coding a path. Debug logs are transient forensics: they live under
    ``~/.audit_debug/<project>/`` (outside ``.worklog/`` and outside the repo
    tree) so recursive greps never walk them, and are swept by
    ``cleanup_debug_logs.py``.
    """
    p = _debug_log_dir(project_root) / f"audit_debug_{issue_id}.jsonl"
    return p


def _write_debug_log(path: Path, entry: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _remove_debug_log(debug_log: str | None, issue_id: str, *contexts: str,
                      project_root: Path | None = None) -> None:
    """Remove a run's debug log file after a successful audit run.

    Debug logs are transient forensics: a successful run leaves nothing
    behind (including explicit ``--debug-log`` runs). A failed run keeps the
    file for forensics — the caller only invokes this on success. Any
    deletion error is swallowed so cleanup can never mask the main result.

    Args:
        debug_log: explicit ``--debug-log`` path (if given, only it is removed).
        issue_id: work item id for the default-path lookup.
        *contexts: contexts the run may have written under (default-path only).
    """
    try:
        if debug_log:
            target = Path(debug_log)
        else:
            candidates = [
                _default_debug_log_path(issue_id, ctx, project_root=project_root)
                for ctx in (contexts or ("parent",))
            ]
            target = candidates[0] if len(set(candidates)) == 1 else None
            if target is None:
                # Multiple distinct default paths: remove each.
                for cand in set(candidates):
                    if cand.exists():
                        cand.unlink()
                return
        if target.exists():
            target.unlink()
    except OSError:
        pass  # Cleanup must never mask the audit result


def _call_pi_and_maybe_log(issue_id: str, context: str, prompt: str,
                           model: str = DEFAULT_MODEL,
                           pi_bin: str = "pi",
                           debug_log: str | None = None,
                           enable_tools: bool = False,
                           timeout: int | None = None,
                           max_retries: int | None = None,
                           ac_fallback_used: threading.Event | None = None,
                           child_screen: bool = False,
                           parent_screen: bool = False,
                           ac_count: int | None = None,
                           json_expected: bool = False,
                           priority: int | None = None,
                           project_root: Path | None = None) -> dict:
    """Call _call_pi and optionally write debug information to a log.

    Args:
        issue_id: Work item ID for debug log naming.
        context: Context string for debug log naming.
        prompt: The prompt text to send to Pi.
        model: The model name to use.
        pi_bin: Path to the pi binary.
        debug_log: Optional path for debug log output.
        enable_tools: If True, forwards to _call_pi() to enable file-reading
                       tools in the Pi agent session.
        max_retries: Maximum extra provider-error attempts; forwarded to
            _call_pi(). Phase 2 deep analysis passes 1 (see
            ``_PHASE2_MAX_RETRIES``) so long agent-mode calls are not
            restarted multiple times on a provider error.
        child_screen: If True, forwards to _call_pi() so child Phase-1
            AC-review screens use the short per-call budget
            (LP-0MSQ32S2M001EA74 AC1).
        parent_screen: If True, forwards to _call_pi() so the parent Phase-1
            AC screen uses the right-sized screening budget instead of the
            2,400 s Phase-2 budget (SA-0MVJ3Q662006RDJR AC1).
        ac_count: Number of acceptance criteria covered by this call. When
            supplied, the per-call timing line appends ``ac_count=N`` and
            ``avg_ac_elapsed_seconds`` (elapsed / N) so Phase-2 per-AC
            latency is visible and regressions surface (LP-0MSQ32WM5000NCB7
            F4 AC1). A count of 0 is emitted without the avg field. Every
            timing line also appends ``model=<model>`` so the serving model
            is observable per call (tiered Phase 1 fast vs Phase 2 full,
            SA-0MSKB697P000T3HG).
        json_expected: When True, the caller expects a JSON array from this
            call; the debug entry's ``parse_ok`` field records whether the
            production extractor found one, and ``reason`` is
            ``parse_failure`` only when it did not. When False (default) the
            reason is the neutral ``call_trace`` and ``parse_ok`` is None,
            because presence of ``raw_stdout`` alone says nothing about the
            parse outcome (SA-0MU32TAMB007HI99).

        # Context reduction: every forwarded pi call runs with
        ``--no-context-files --no-skills`` (see _call_pi) so audit sessions
        start with minimal static context; prompts are self-contained.

    If *debug_log* is provided the entry reason will be "debug_log" and the
    provided path will be used. If *debug_log* is not provided but the pi
    result contains diagnostic fields (``raw_stdout``/``raw_stderr``), a
    default path from ``_default_debug_log_path`` will be used. The reason is
    a neutral ``call_trace`` for calls that returned, ``provider_error`` for
    provider failures, and ``parse_failure`` only when ``json_expected`` was
    set and the output could not be parsed (SA-0MU32TAMB007HI99).
    """
    result = _call_pi(
        prompt, model=model, pi_bin=pi_bin, enable_tools=enable_tools,
        timeout=timeout, max_retries=max_retries,
        ac_fallback_used=ac_fallback_used, child_screen=child_screen,
        parent_screen=parent_screen,
        issue_id=issue_id, context=context,
        priority=priority if priority is not None else Priority.MEDIUM,
    )

    # Emit a per-call timing line to stderr (performance baseline). Includes
    # issue id, call context, and elapsed seconds so Phase 2 durations are
    # measurable and regressions are visible without a debug log. When the pi
    # stream reported usage, the initial input-token count is appended so the
    # context-reduction bound (<10K tokens, SA-0MSISKM8F004NW1U AC2) is
    # verifiable from the timing line alone. Phase-2 call sites additionally
    # pass an AC count so the line surfaces per-AC latency
    # (``ac_count`` + ``avg_ac_elapsed_seconds``, LP-0MSQ32WM5000NCB7 F4).
    elapsed = result.get("elapsed_seconds")
    if elapsed is not None:
        timing = (
            f"Per-call timing: issue_id={issue_id} context={context} "
            f"elapsed_seconds={float(elapsed):.2f}"
        )
        input_tokens = result.get("input_tokens")
        if input_tokens is not None:
            timing += f" input_tokens={input_tokens}"
        # Measured prompt size (SA-0MWXYCEU800148UB AC2): unlike
        # ``input_tokens``, this is captured before launch, so it is present
        # for a failing provider call that emitted no usage block. An operator
        # can compare a failing prompt's size with a succeeding one from the
        # timing line alone.
        prompt_bytes = result.get("prompt_bytes")
        if prompt_bytes is not None:
            timing += f" prompt_bytes={prompt_bytes}"
            prompt_tokens_est = result.get("prompt_tokens_est")
            if prompt_tokens_est is not None:
                timing += f" prompt_tokens_est={prompt_tokens_est}"
        if ac_count is not None:
            timing += f" ac_count={ac_count}"
            if ac_count > 0:
                timing += (
                    f" avg_ac_elapsed_seconds={float(elapsed) / ac_count:.2f}"
                )
        # Surface the serving model so tiered Phase 1 (fast/cheap) vs Phase 2
        # (full) usage is verifiable from the timing line alone
        # (SA-0MSKB697P000T3HG AC2/AC3).
        timing += f" model={model}"
        print(timing, file=sys.stderr)

    # Decide whether to write a debug line.
    #
    # Taxonomy (SA-0MU32TAMB007HI99): this layer cannot know whether the
    # call-site parse succeeded merely from the presence of ``raw_stdout``
    # (which is set on *every* returned call). The default reason is therefore
    # the neutral "call_trace"; "parse_failure" is recorded only when the
    # caller declared that a JSON array was expected (``json_expected``) and
    # the production extractor could not find one. ``parse_ok`` carries the
    # explicit outcome (True/False) when a parse was attempted, else None.
    parse_ok = None
    if (json_expected and isinstance(result, dict)
            and not result.get("_provider_error")):
        text = (
            result.get("extracted_text")
            or extract_pi_text(result.get("raw_stdout") or "")
        )
        parse_ok = _extract_json_array(text) is not None

    # Per-run reliability counters (SA-0MU32TH89000YHP9, R7). Counted for every
    # call so the summary reflects the whole run, not only debug-logged calls.
    _rel_incr("calls")
    if isinstance(result, dict):
        if result.get("_timeout"):
            _rel_incr("timeouts")
        if result.get("_concurrency_timeout"):
            _rel_incr("concurrency_waits")
        if result.get("_provider_error"):
            _rel_incr("provider_errors")
        elif json_expected and parse_ok is not None:
            _rel_incr("parse_ok" if parse_ok else "parse_failed")

    reason = None
    target = None
    if debug_log:
        reason = "debug_log"
        target = Path(debug_log)
    elif isinstance(result, dict) and (result.get("raw_stdout") or result.get("raw_stderr")):
        if result.get("_provider_error"):
            reason = "provider_error"
        elif json_expected:
            reason = "call_trace" if parse_ok else "parse_failure"
        else:
            reason = "call_trace"
        target = _default_debug_log_path(
            issue_id, context, project_root=project_root,
        )

    if reason and target:
        entry = {
            "issue_id": issue_id,
            "context": context,
            "reason": reason,
            "parse_ok": parse_ok,
            "raw_stdout": result.get("raw_stdout"),
            "raw_stderr": result.get("raw_stderr"),
            "extracted_text": result.get("extracted_text"),
            "evidence": result.get("evidence"),
            "provider_error": result.get("_provider_error_message"),
            "provider_error_attempts": result.get("_provider_error_attempts"),
            "provider_error_retried": result.get("_provider_error_retried"),
            "elapsed_seconds": result.get("elapsed_seconds"),
            "input_tokens": result.get("input_tokens"),
            "prompt_bytes": result.get("prompt_bytes"),
            "prompt_tokens_est": result.get("prompt_tokens_est"),
            "prompt": prompt[:1000],
        }
        try:
            _write_debug_log(target, entry)
        except Exception:  # noqa: S110, BLE001 -- debug logging must not break audit execution
            pass

    return result


# ---------------------------------------------------------------------------
# Subcommand: issue
# ---------------------------------------------------------------------------

def _demote_met_to_partial(results: list[dict]) -> list[dict]:
    """Demote any 'met' verdicts to 'partial' with a pending deep review note.

    Used when Phase 1 (automated screening) detects blocking issues,
    preventing Phase 2 (deep code analysis) from running.
    """
    demoted: list[dict] = []
    for r in results:
        item = dict(r)
        if r["verdict"] == VERDICT_MET:
            item["verdict"] = VERDICT_PARTIAL
            item["evidence"] = "pending deep code review (Phase 1 blocked)"
        demoted.append(item)
    return demoted


def _get_child_audit_verdict(runner: Runner, child_id: str,
                             worklog_dir: str | None = None,
                             force: bool = False,
                             child: dict | None = None) -> tuple[bool | None, str, str | None]:
    """Check a child's persisted audit verdict via wl audit-show.

    Returns a (verdict, reason, audited_at) tuple:
        (True, "ready", audited_at)      — Child audit says "Ready to close: Yes"
        (False, "not_ready", audited_at) — Child audit says "Ready to close: No"
        (None, "no_audit", None)         — No audit data found (audit-show returned null/empty)
        (None, "stale", audited_at)      — Audit exists but is stale (content changed / time gate)
        (None, "force", audited_at)      — --force bypassed reuse (LP-0MSQ32MF200675AR)
        (None, "error", None)            — wl audit-show command failed

    Freshness (LP-0MSQ32MF200675AR) uses the CONTENT-fingerprint gate
    FIRST — same logic as the item-level gate (_check_audit_freshness,
    SA-0MSKB6US1009CNHT): when the stored report carries a **versioned**
    content fingerprint (a sha256 over the child's own title + description
    payload, schema 2, or + its ordered AC rows, schema 3, zero git calls —
    SA-0MVIDI8E00063OOP / SA-0MX1TWA02003XA6F), the audit is fresh iff the
    fingerprint is unchanged, so a child whose updatedAt moved for
    non-content reasons (comments, status bumps), or whose repo files
    changed, is reused instead of re-audited. The legacy TIME gate
    (auditedAt vs updatedAt + AUDIT_FRESHNESS_BUFFER_SECONDS) is kept as
    the floor for fingerprint-less legacy reports. When *force* is set,
    BOTH gates are bypassed and every child is re-audited.

    The child's auditedAt is returned so callers can record the reuse
    marker ("reused from <auditedAt>") in the parent report.

    *child* may be passed in to avoid a redundant ``wl show`` when the
    caller already fetched the child via ``wl show --children``
    (SA-0MSL1Z7E9005TLBA): it supplies the description for the fingerprint
    computation and the updatedAt for the legacy time gate. When omitted,
    the child is fetched via ``wl show``.
    """

    try:
        data = _run_wl(runner, ["wl", "audit-show", child_id, "--json"],
                       worklog_dir=worklog_dir)
    except RuntimeError:
        return None, "error", None

    if not isinstance(data, dict) or data.get("success") is False:
        return None, "error", None

    audit = data.get("audit")
    if not audit:
        return None, "no_audit", None

    raw_output = audit.get("rawOutput")
    if not raw_output:
        return None, "no_audit", None

    audited_at = audit.get("auditedAt")
    if not audited_at:
        return None, "no_audit", None

    if force:
        # --force on the parent bypasses child reuse (LP-0MSQ32MF200675AR
        # AC4): every child is re-audited, even one with a fresh stored
        # audit — no content gate, no time gate.
        return None, "force", audited_at

    # ── Content-fingerprint gate (primary, LP-0MSQ32MF200675AR) ─────────
    # Same freshness logic as the item-level gate: when the stored report
    # carries a versioned content fingerprint (v2 or v3), freshness is
    # decided by content match (unchanged = fresh). A SESSION-persisted
    # report (``wl audit-set --audit-file``) carries no embedded line but the
    # audit RECORD stores the item's schema-2 digest; that is honoured as an
    # additive fallback (SA-0MWWE4XQ8005WM3C) so a serviced in-main-slot
    # child verdict is reused. The digest is re-derived with the stored
    # audit's DECLARED schema (SA-0MX1TWA02003XA6F); an out-of-set
    # declaration is never accepted. This is what lets a parent
    # reuse children that were individually audited (in_review, all ACs
    # acceptable) instead of re-running Phase 1 + Phase 2 for them — the
    # child-audit cost driver.
    declared = _resolve_stored_content_fingerprint(raw_output, audit)
    if declared is not None:
        stored_schema, stored_fingerprint = declared
        if stored_schema not in _AUDIT_CONTENT_FINGERPRINT_SCHEMAS:
            # Out-of-set declaration → never trusted → re-audit.
            return None, "stale", audited_at
        current_fingerprint = _compute_content_fingerprint(
            runner, child_id, worklog_dir=worklog_dir, work_item=child,
            schema=stored_schema,
        )
        if current_fingerprint is None:
            # Fingerprint cannot be computed now (e.g. git unavailable) —
            # fail open and let the child pipeline re-run.
            return None, "stale", audited_at
        if current_fingerprint != stored_fingerprint:
            # Content changed → stale → re-audit.
            return None, "stale", audited_at
        # Fingerprint unchanged + verdict present → fresh.
        return _parse_child_audit_verdict(raw_output, audited_at)

    # ── Time gate (floor): legacy audits without a fingerprint ──────────
    # Get the work item's updatedAt (reuse an already-fetched child dict
    # when the caller has it — SA-0MSL1Z7E9005TLBA).
    if child is not None:
        updated_at = child.get("updatedAt")
    else:
        try:
            wi_data = _run_wl(runner, ["wl", "show", child_id, "--json"],
                              worklog_dir=worklog_dir)
        except RuntimeError:
            # Can't check freshness; treat as fresh since we have an audit
            updated_at = None
        else:
            work_item = wi_data.get("workItem", {}) if isinstance(wi_data, dict) else {}
            updated_at = work_item.get("updatedAt")
    if updated_at:
        audit_time = _parse_iso_utc(audited_at)
        update_time = _parse_iso_utc(updated_at)
        if (audit_time is not None and update_time is not None
                and not _audit_time_is_fresh(audit_time, update_time)):
            # The child's own persistence write bumps its updatedAt to
            # ~the audit's auditedAt. When the two timestamps coincide
            # within the persistence tolerance, the bump is the audit's
            # own write, so the audit reflects current state and is
            # trusted (prevents the parent runner from re-triggering
            # child audits forever — SA-0MSI3XH34001LLU4).
            write_delta = update_time - audit_time
            if not (timedelta(0) <= write_delta
                    <= timedelta(seconds=AUDIT_PERSIST_WRITE_TOLERANCE_SECONDS)):
                return None, "stale", audited_at

    return _parse_child_audit_verdict(raw_output, audited_at)


def _parse_child_audit_verdict(raw_output: str,
                               audited_at: str) -> tuple[bool | None, str, str | None]:
    """Parse the ``Ready to close:`` verdict from a child audit report.

    Returns ``(True, "ready", audited_at)`` / ``(False, "not_ready",
    audited_at)`` when a verdict line is found, otherwise
    ``(None, "no_audit", audited_at)``.
    """
    ready = _parse_ready_to_close(raw_output)
    if ready is None:
        return None, "no_audit", audited_at
    if ready == "yes":
        return True, "ready", audited_at
    return False, "not_ready", audited_at


def _get_child_content_fresh_verdict(
    runner: Runner, child_id: str,
    worklog_dir: str | None = None,
    child: dict | None = None,
) -> tuple[bool | None, str | None]:
    """Return ``(verdict, audited_at)`` for a CONTENT-fresh stored child audit.

    Strict content gate (SA-0MVZ3SMK6007431I AC1/AC2): the stored report must
    carry a **versioned content fingerprint** (v2 or v3) that matches the
    child's current content under the STORED schema — title + description +,
    for schema 3, its ordered AC rows (SA-0MX1TWA02003XA6F) — AND parse a
    ``Ready to close:`` verdict.
    A SESSION-persisted ``wl audit-set --audit-file`` report carries no
    embedded line but the audit RECORD stores the item's schema-2 digest;
    :func:`_resolve_stored_content_fingerprint` reads that as an additive
    fallback (SA-0MWWE4XQ8005WM3C) so a serviced verdict is accepted.
    Unlike :func:`_get_child_audit_verdict` this never trusts a legacy
    fingerprint-less report through the fail-open time-gate floor — such a
    report is not provably content-fresh, so callers fall back to a real
    screen (backwards compatible with the pre-existing behaviour).

    *child* may be supplied when the caller already holds the item data
    (avoids a redundant ``wl show``); otherwise the current fingerprint is
    computed from ``wl show`` — the same source :func:`_persist_child_audit`
    used to embed the stored fingerprint.

    Returns ``(None, None)`` when the child has no audit, the audit is
    legacy/unversioned, the content changed, or no verdict parses.
    """
    try:
        data = _run_wl(runner, ["wl", "audit-show", child_id, "--json"],
                       worklog_dir=worklog_dir)
    except RuntimeError:
        return None, None
    audit = data.get("audit") if isinstance(data, dict) else None
    if not audit:
        return None, None
    raw_output = audit.get("rawOutput")
    audited_at = audit.get("auditedAt")
    if not raw_output or not audited_at:
        return None, None
    declared = _resolve_stored_content_fingerprint(raw_output, audit)
    if declared is None:
        return None, None  # not provably content-fresh → re-screen
    stored_schema, stored_fingerprint = declared
    if stored_schema not in _AUDIT_CONTENT_FINGERPRINT_SCHEMAS:
        # Out-of-set declaration → never accepted → not content-fresh.
        return None, None
    current_fingerprint = _compute_content_fingerprint(
        runner, child_id, worklog_dir=worklog_dir, work_item=child,
        schema=stored_schema,
    )
    if current_fingerprint is None or current_fingerprint != stored_fingerprint:
        return None, None
    verdict, _reason, _audited_at = _parse_child_audit_verdict(
        raw_output, audited_at,
    )
    if verdict is None:
        return None, None
    return verdict, audited_at


def _fetch_audited_at(runner: Runner, issue_id: str,
                      worklog_dir: str | None = None) -> str | None:
    """Return the audit's ``auditedAt`` for a work item (None when unavailable).

    Used by the fresh-skip fast-path notice (AC2, SA-0MTFX6HMJ006QKR3) to
    surface when the reused audit ran, and by the auto-trigger loop's
    content-freshness reuse branch to record the ``reused from <auditedAt>``
    marker (LP-0MSQ32MF200675AR). The branch is a defense-in-depth fallback
    — the primary child reuse happens in the Phase 1 pre-pass where
    ``_get_child_audit_verdict`` already returns the auditedAt.
    """
    try:
        data = _run_wl(runner, ["wl", "audit-show", issue_id, "--json"],
                       worklog_dir=worklog_dir)
    except RuntimeError:
        return None
    audit = data.get("audit") if isinstance(data, dict) else None
    if not audit:
        return None
    return audit.get("auditedAt")


# Matches the canonical audit report AC table row:
#   | 1 | criterion text | met | evidence text |
# The criterion/evidence fields are lazy (may contain pipes, rarely).
_AUDIT_AC_TABLE_ROW = re.compile(
    r"^\|\s*(\d+)\s*\|\s*(.*?)\s*\|\s*(met|unmet|partial|adjusted)\s*\|\s*(.*?)\s*\|$"
)


def _parse_audit_report_acs(raw_output: str) -> list[dict] | None:
    """Parse the Acceptance Criteria Status table from a persisted audit report.

    Both the issue-level and child-level audit reports use the canonical
    ``| # | Criterion | Verdict | Evidence |`` table (see
    ``_assemble_issue_report`` / ``_assemble_child_audit_report``). Returns a
    list of ``{"text", "verdict", "evidence"}`` dicts, or ``None`` when no
    parseable rows are found.
    """
    rows: list[dict] = []
    for line in raw_output.splitlines():
        match = _AUDIT_AC_TABLE_ROW.match(line.strip())
        if not match:
            continue
        rows.append({
            "text": match.group(2).strip(),
            "verdict": match.group(3).strip(),
            "evidence": match.group(4).strip(),
        })
    return rows if rows else None


def _child_acs_from_own_audit(child: dict, runner: Runner,
                              worklog_dir: str | None = None,
                              fallback: list[dict] | None = None) -> list[dict]:
    """Reuse the AC verdicts persisted in a child's own fresh audit (P7/P12).

    Called for children whose persisted audit verdict is ``ready``
    (``child_audit_ready=True``) so the Phase 1 child AC review call can be
    skipped, and for children whose own fresh audit returned ``not ready``
    (P12) so the parent's Phase 2 skips the duplicated deep-analysis call.
    Parses the child's own audit report table for per-AC verdicts; if the
    table cannot be parsed, falls back to the provided *fallback* (e.g. the
    child's existing Phase 1 screening results) when given, otherwise marks
    each extracted AC as ``met`` with a reuse note (a fresh ready audit means
    all ACs were deemed acceptable). Never raises: any failure falls back to
    the same fallback chain.
    """
    child_desc = child.get("description", "")
    child_id = child.get("id", "")
    child_rows = _read_acs_rows(
        child_id, child_desc, runner, worklog_dir,
    )
    child_acs = _acs_from_rows(child_rows)
    fallback_met = _attach_ac_table_metadata([
        {
            "text": ac,
            "verdict": VERDICT_MET,
            "evidence": (
                "Verified by the child's own fresh audit "
                "(child_audit_ready=True); Phase 1 screening call skipped."
            ),
        }
        for ac in child_acs
        if ac != "No acceptance criteria defined."
    ], child_rows)

    try:
        data = _run_wl(runner, ["wl", "audit-show", child_id, "--json"],
                       worklog_dir=worklog_dir)
    except RuntimeError:
        return fallback if fallback is not None else fallback_met
    if not isinstance(data, dict):
        return fallback if fallback is not None else fallback_met
    audit = data.get("audit")
    if not audit:
        return fallback if fallback is not None else fallback_met
    raw_output = audit.get("rawOutput")
    if not raw_output:
        return fallback if fallback is not None else fallback_met
    parsed = _parse_audit_report_acs(raw_output)
    if parsed:
        return _attach_ac_table_metadata(parsed, child_rows)
    return fallback if fallback is not None else fallback_met


def _phase1_review_children_batched(
    pending_children: list[tuple[int, dict]],
    phase1_model: str,
    full_model: str,
    pi_bin: str,
    debug_log: str | None,
    timeout: int | None,
    runner: Runner,
    script_failure_callback: Callable[[str, Exception], None],
    ac_fallback_used: threading.Event | None = None,
    green_run_block: str | None = None,
) -> dict[int, list[dict]]:
    """Screen ALL pending children's ACs in ONE indexed Phase 1 call.

    Collapses the N child screens of the N+1 Phase 1 structure into a single
    ``pi`` call (context ``phase1_batch``). Each child contributes a
    ``child`` index and its ACs keep their per-child ``index``, so the reply
    is a flat array of ``{child, index, verdict, evidence}`` objects that map
    deterministically back onto the per-child AC lists.

    Verdict semantics are unchanged (SA-0MVF1NKZQ009P3ZG §Constraints): a
    child whose entries are missing from the reply — or a reply that is not
    parseable at all — degrades that child's ACs to the conservative
    ``partial`` verdict, exactly as a failed single-child screen does. A
    batch can therefore never turn an unexamined AC into ``met``.

    *green_run_block* is the resolved GREEN-RUN evidence block (operator
    attestation, auto-verified cached full-suite run, or executed test-skill
    run), or ``None`` when no evidence exists at the audited HEAD
    (LP-0MVO35BF90021QY6). It is spliced immediately after the SCANNING block
    — exactly as the parent Phase-1 and every Phase 2 prompt already do — so
    an absent block leaves the prompt byte-identical and an execution-
    dependent child AC can only be marked ``met`` against real evidence. The
    block itself forbids executing the suite; the read-only mandate stands.

    Returns ``{child_index: [ac_result, ...]}`` for every pending child.
    Never raises: a Pi ``RuntimeError`` records a script failure and degrades
    every child to ``partial``.
    """
    prepared: list[tuple[int, dict, list[str], list[dict]]] = []
    results: dict[int, list[dict]] = {}
    for ci, child in pending_children:
        rows = _read_acs_rows(
            child.get("id", ""), child.get("description", ""), runner,
        )
        acs = _acs_from_rows(rows)
        if acs and acs[0] != "No acceptance criteria defined.":
            prepared.append((ci, child, acs, rows))
        else:
            # A child with no ACs needs no model call; start from its own
            # result, carrying the (usually prose) table metadata.
            results[ci] = _attach_ac_table_metadata([
                {"text": ac, "verdict": VERDICT_PARTIAL,
                 "evidence": "No acceptance criteria to screen."}
                for ac in acs
            ], rows)
    if not prepared:
        return results

    entries = [
        {"child": ci, "index": j, "text": ac}
        for ci, _child, acs, _rows in prepared
        for j, ac in enumerate(acs)
    ]
    children_block = "\n\n".join(
        f"### child={ci} — {child.get('id', '')}: {child.get('title', '')}\n"
        f"{_build_file_scope_manifest(child, [], runner=runner)}"
        for ci, child, _acs, _rows in prepared
    )
    prompt = (
        f"[READ-ONLY AUDIT] You are performing a read-only audit. "
        f"Do NOT close, modify, create, or delete any work items. "
        f"Do NOT execute any wl, git, or other state-modifying commands. "
        f"{_JSON_CONTRACT_INSTRUCTION}\n\n"
        f"Review the acceptance criteria of EVERY child work item below "
        f"against the codebase in ONE pass. Return a SINGLE flat JSON array of "
        f"objects, each with keys 'child' (integer, the child index shown "
        f"below), 'index' (integer, the criterion's index within that child), "
        f"'verdict' (one of: met, unmet, partial, adjusted) and 'evidence' "
        f"(a one-line note with a file:line reference). Return exactly one "
        f"object per criterion listed.\n\n"
        f"FILE SCOPE — Read ONLY the files listed in the per-child manifests "
        f"below. Do not explore the whole repository. If a criterion requires "
        f"a file not listed, state that in the evidence instead of searching "
        f"for it.\n\n"
        f"{children_block}\n\n"
        f"{_SCANNING_BLOCK}"
        f"{green_run_block or ''}"
        f"If a criterion has acceptable variance (implementation differs from "
        f"original spec but still satisfies user story intent), use verdict "
        f"'adjusted' instead of 'unmet'. Include justification in the "
        f"evidence field.\n\n"
        f"Criteria: {json.dumps(entries)}"
    )

    try:
        result = _call_pi_and_maybe_log(
            "", "phase1_batch", prompt,
            model=phase1_model, pi_bin=pi_bin, debug_log=debug_log,
            timeout=timeout, ac_fallback_used=ac_fallback_used,
            json_expected=True,
        )
    except RuntimeError as exc:
        script_failure_callback("pi (phase1 batch review)", exc)
        print(
            f"Warning: Pi call failed for batched Phase 1 child review: {exc}",
            file=sys.stderr,
        )
        result = {}
    raw_text = (
        result.get("extracted_text", "") or result.get("evidence", "")
        or result.get("text", "")
    )
    batch = _extract_json_array(raw_text)
    if batch is None:
        try:
            parsed = json.loads(raw_text)
            batch = parsed if isinstance(parsed, list) else None
        except (json.JSONDecodeError, TypeError):
            batch = None
    # AC4 safe fallback: a retry with the full model only when a distinct
    # fast model was used. A capped batch (budget / concurrency wait) is
    # never retried — it is quarantined as 'partial' so the run does not
    # spend a second full-length call after the budget is already gone
    # (SA-0MVJ3Q662006RDJR AC2/AC3).
    if not batch and phase1_model != full_model and not _screen_call_capped(result):
        print(
            "Warning: fast Phase 1 model produced unparseable output — "
            "retrying batched child review with the full audit model",
            file=sys.stderr,
        )
        try:
            result = _call_pi_and_maybe_log(
                "", "phase1_batch", prompt,
                model=full_model, pi_bin=pi_bin, debug_log=debug_log,
                timeout=timeout, ac_fallback_used=ac_fallback_used,
                json_expected=True,
            )
            raw_text = (
                result.get("extracted_text", "")
                or result.get("evidence", "")
                or result.get("text", "")
            )
            batch = _extract_json_array(raw_text)
        except RuntimeError:
            batch = None
    # A capped child screen is quarantined, not silently treated as a model
    # judgement (SA-0MVI3608M0080QLW): the result keeps the conservative
    # `partial` verdict but its evidence names the budget and phase, and the
    # run counts it in `child_screen_timeouts` so downstream consumers can
    # exclude it.
    capped = _screen_call_capped(result)
    if capped:
        _rel_incr("child_screen_timeouts")
    answers: dict[tuple[int, int], dict] = {}
    for item in batch or []:
        if not isinstance(item, dict):
            continue
        child_idx = item.get("child")
        ac_idx = item.get("index")
        if isinstance(child_idx, int) and isinstance(ac_idx, int):
            answers[(child_idx, ac_idx)] = item
    for ci, child, acs, rows in prepared:
        ac_results: list[dict] = []
        for j, ac in enumerate(acs):
            item = answers.get((ci, j), {})
            if item:
                ac_results.append({
                    "text": ac,
                    "verdict": _normalize_verdict(item.get("verdict", "unmet")),
                    "evidence": _evidence_text(item.get("evidence")),
                })
            else:
                if capped:
                    evidence = (
                        "Child screen reached its Phase 1 budget "
                        f"({_CHILD_SCREEN_TIMEOUT_DEFAULT} s, "
                        "AUDIT_CHILD_SCREEN_TIMEOUT) before returning a "
                        "verdict — QUARANTINED as partial (never met); raise "
                        "the budget and re-run to verify this criterion."
                    )
                else:
                    evidence = (
                        "Batched Phase-1 screen returned no verdict for this "
                        "criterion — treated as partial (never met)."
                    )
                ac_results.append({
                    "text": ac,
                    "verdict": VERDICT_PARTIAL,
                    "evidence": evidence,
                })
        results[ci] = _attach_ac_table_metadata(ac_results, rows)
    return results


def _phase1_review_child_acs(ci: int, child: dict, phase1_model: str,
                             full_model: str, pi_bin: str,
                             debug_log: str | None,
                             timeout: int | None, runner: Runner,
                             script_failure_callback: Callable[[str, Exception], None],
                             ac_fallback_used: threading.Event | None = None,
                             child_in_main_slot: bool = False,
                             green_run_block: str | None = None,
                             ) -> tuple[int, list[dict]]:
    """Phase 1 child AC review worker (P7, parallel-safe).

    Runs the batched Phase 1 acceptance-criteria screening for one child on
    the fast Phase 1 model (*phase1_model*) and
    returns ``(ci, child_ac_results)``. The prompt includes the file-scope
    manifest and SCANNING block, and the call runs with read-only tools
    (``enable_tools=True``) — mirroring the Phase 2 performance pattern.

    AC4 safe fallback (SA-0MSKB697P000T3HG): when the fast model cannot
    produce reliable batched verdict JSON and a distinct full model is
    configured, the SAME screen is retried once with *full_model* before
    falling back to diagnostic 'partial' verdicts.

    *child_in_main_slot* (SA-0MT2XRGEU0009QRE): when True (in-main-slot
    mode), NO ``pi`` subprocess is spawned per child. The screen prompt is
    emitted as a structured in-main-slot work item for the invoking agent
    session to run inline in the main LLM slot, followed by a ``/compact``
    instruction; the child's ACs are marked pending main-session review.
    A later parent run reuses the child's persisted audit (freshness/child
    verdict reuse) with zero pi calls.

    *green_run_block* (LP-0MVO35BF90021QY6) is the resolved GREEN-RUN evidence
    block, or ``None`` when no evidence exists at the audited HEAD. It is
    spliced immediately after the SCANNING block so the child screen judges
    execution-dependent ACs on the same verified evidence the parent Phase-1
    screen receives; an absent block leaves the prompt byte-identical and
    such ACs stay ``partial`` (never a fabricated ``met``). The block reaches
    the in-main-slot emitted prompt too, since that is the prompt the main
    session executes.

    Never raises: a Pi ``RuntimeError`` records a script failure and falls
    back to diagnostic ``partial`` verdicts (identical to the historical
    sequential Phase 1 child path).
    """
    child_desc = child.get("description", "")
    child_rows = _read_acs_rows(child.get("id", ""), child_desc, runner)
    child_acs = _acs_from_rows(child_rows)
    child_ac_results: list[dict] = []
    if child_acs and child_acs[0] != "No acceptance criteria defined.":
        child_ac_list = json.dumps([
            {"index": i, "text": ac} for i, ac in enumerate(child_acs)
        ])
        file_scope = _build_file_scope_manifest(child, [], runner=runner)
        prompt = (
            f"[READ-ONLY AUDIT] You are performing a read-only audit. "
            f"Do NOT close, modify, create, or delete any work items. "
            f"Do NOT execute any wl, git, or other state-modifying commands. "
            f"{_JSON_CONTRACT_INSTRUCTION}\n\n"
            f"Review the following acceptance criteria for child work item '{child.get('title', '')}' "
            f"against the codebase. "
            f"Return ONLY a JSON array of objects, each with keys 'index' (integer), "
            f"'verdict' (one of: met, unmet, partial, adjusted) and 'evidence' "
            f"(a one-line note with file:line reference).\n\n"
            f"FILE SCOPE — Read ONLY the files listed in the manifest below. "
            f"Do not explore the whole repository (no unbounded `find`, `grep -r`, "
            f"or `ls -R` across the repo). If a criterion requires a file not listed "
            f"here, state that in the evidence instead of searching for it.\n\n"
            f"{file_scope}\n\n"
            f"{_SCANNING_BLOCK}"
            f"{green_run_block or ''}"
            f"If a criterion has acceptable variance (implementation differs from original "
            f"spec but still satisfies user story intent), use verdict 'adjusted' instead of 'unmet'. "
            f"Include justification in the evidence field.\n\n"
            f"Criteria: {child_ac_list}"
        )
        if child_in_main_slot:
            # In-main-slot mode: NO new pi subprocess session per child
            # (SA-0MT2XRGEU0009QRE AC2). Surface the exact screen prompt
            # for the invoking agent session and issue /compact after the
            # child audit before continuing. The verdict is pending until
            # the main session performs the screen and persists the child
            # audit; a re-run reuses it at zero pi cost.
            _emit_in_main_slot_work(
                "phase1_child_screen", child.get("id", ""),
                {
                    "phase": "phase1_child_screen",
                    "child_id": child.get("id", ""),
                    "title": child.get("title", ""),
                    "prompt": prompt,
                    "persist_command": _child_persist_command(
                        child.get("id", "")
                    ),
                },
            )
            _emit_in_main_slot_compact(child.get("id", ""))
            child_ac_results = [
                {
                    "text": ac,
                    "verdict": VERDICT_PARTIAL,
                    "evidence": (
                        "In-main-slot child Phase-1 AC screen emitted to the "
                        "main LLM slot (no pi subprocess); verdict pending "
                        "main-session review — perform the emitted screen, "
                        "persist the child audit with "
                        f"`{_child_persist_command(child.get('id', ''))}`, "
                        "and re-run the parent to collect the verdict "
                        "(SA-0MT2XRGEU0009QRE)."
                    ),
                }
                for ac in child_acs
            ]
            return ci, _attach_ac_table_metadata(child_ac_results, child_rows)
        screen_model = phase1_model
        try:
            result, batch, raw_text = _call_phase1_screen(
                child.get("id", ""), f"child:{child.get('id', '')}", prompt,
                phase1_model, pi_bin, debug_log, timeout, ac_fallback_used,
                script_failure_callback, failure_label="child AC review",
                child_screen=True, enable_tools=True,
                priority=_resolve_audit_priority(child),
            )
        except RuntimeError as exc:
            script_failure_callback("pi (child AC review)", exc)
            print(
                f"Warning: Pi call failed for child AC review: {exc}",
                file=sys.stderr,
            )
            result = {"verdict": "unmet", "evidence": "", "extracted_text": ""}
        # AC4 safe fallback (SA-0MSKB697P000T3HG): a fast Phase 1 model that
        # cannot produce reliable batched verdict JSON is retried once with
        # the full audit model before falling back to 'partial'.
        if not batch and phase1_model != full_model:
            print(
                "Warning: fast Phase 1 model produced unparseable output — "
                "retrying child AC review with the full audit model",
                file=sys.stderr,
            )
            screen_model = full_model
            result, batch, raw_text = _call_phase1_screen(
                child.get("id", ""), f"child:{child.get('id', '')}", prompt,
                full_model, pi_bin, debug_log, timeout, ac_fallback_used,
                script_failure_callback, failure_label="child AC review",
                child_screen=True, enable_tools=True,
                priority=_resolve_audit_priority(child),
            )
        if isinstance(batch, list) and batch and any(
            isinstance(item, dict) and "index" in item for item in batch
        ):
            reviewed = {item["index"]: item for item in batch if isinstance(item, dict) and "index" in item}
            for i, ac in enumerate(child_acs):
                item = reviewed.get(i, {})
                child_ac_results.append({
                    "text": ac,
                    "verdict": _normalize_verdict(item.get("verdict", "unmet")),
                    "evidence": _evidence_text(item.get("evidence")),
                })
        else:
            # Fallback: this path is reached when the Pi response was not a
            # parseable JSON array. Print a warning, log raw output, and use
            # 'partial' verdict with diagnostic evidence instead of silently
            # falling back to 'unmet' with empty evidence.
            # Infra-failure provenance: the batch JSON could not be parsed
            # (unparseable output, provider error, or concurrency-limit
            # timeout), so any 'No' derived from these verdicts must restore
            # the pre-audit state rather than demote (SA-0MSG9SLGI002OF7V).
            if ac_fallback_used is not None:
                ac_fallback_used.set()
            if result.get("_provider_error"):
                print(
                    "Warning: Pi provider error during child AC evaluation — "
                    "falling back to 'partial' verdict",
                    file=sys.stderr,
                )
            else:
                print(
                    "Warning: Unparseable Pi output for AC evaluation — "
                    "falling back to 'partial' verdict",
                    file=sys.stderr,
                )
            if debug_log:
                try:
                    target = Path(debug_log) if debug_log else _default_debug_log_path(child.get("id", "unknown"), f"child_{child.get('id', 'unknown')}_ac_fallback")
                    _write_debug_log(target, {
                        "issue_id": child.get("id"),
                        "child_id": child.get("id"),
                        "context": "child_ac_fallback",
                        "phase": "Phase 1 child screening",
                        "reason": "provider_error" if result.get("_provider_error") else "parse_failure",
                        "parse_ok": False if not result.get("_provider_error") else None,
                        "raw_text": raw_text,
                        "raw_stdout_truncated": _truncate_raw_output(
                            result.get("_unparseable_raw_stdout") or "",
                            _UNPARSEABLE_RAW_MAX_CHARS,
                        ),
                        "result_verdict": result.get("verdict"),
                        "result_evidence": result.get("evidence", "")[:500],
                        "provider_error": result.get("_provider_error_message"),
                    })
                except Exception:  # noqa: S110, BLE001 -- optional enhancement, ignore on failure
                    pass
            # When batched parsing fails, the root-level verdict from Pi
            # cannot be trusted to represent each AC individually. Override
            # verdict to 'partial' but preserve any diagnostic evidence
            # from the root-level result (e.g., a timeout message).
            if result.get("_provider_error"):
                provider_error = result.get("_provider_error_message", "unknown")
                evidence = _provider_error_evidence(
                    provider_error, f"child:{child.get('id', '')}", screen_model,
                    attempts=result.get("_provider_error_attempts"),
                    elapsed_seconds=result.get("elapsed_seconds"),
                    prompt_bytes=result.get("prompt_bytes"),
                    prompt_tokens_est=result.get("prompt_tokens_est"),
                )
            else:
                outer_evidence = _evidence_text(result.get("evidence"))
                if outer_evidence:
                    evidence = (
                        f"Pi model output could not be parsed — raw output logged. "
                        f"Root-level diagnostic: {outer_evidence[:500]}"
                    )
                else:
                    # AC3 (WL-0MU0FHSEP003PCDY): include the truncated raw
                    # subprocess stream so the Phase-1 child screen failure is
                    # diagnosable from the persisted AC evidence alone.
                    evidence = _parse_failure_evidence(
                        result, "Phase 1 child screening",
                    )
            # A screen that hit its Phase 1 budget is QUARANTINED, not a
            # model judgement (SA-0MVI3608M0080QLW): the evidence names the
            # budget and phase, and the run counts it in the reliability
            # summary so downstream consumers can exclude it.
            if result.get("_timeout") or result.get("_concurrency_timeout"):
                _rel_incr("child_screen_timeouts")
                evidence = (
                    f"Child screen reached its Phase 1 budget "
                    f"({_CHILD_SCREEN_TIMEOUT_DEFAULT} s, "
                    f"AUDIT_CHILD_SCREEN_TIMEOUT) before returning a verdict — "
                    f"QUARANTINED as partial (never met); raise the budget and "
                    f"re-run to verify this criterion. {evidence}"
                )
            for ac in child_acs:
                child_ac_results.append({
                    "text": ac,
                    "verdict": "partial",
                    "evidence": evidence,
                })
    return ci, _attach_ac_table_metadata(child_ac_results, child_rows)


def _parent_has_gaps(ac_results: list[dict]) -> bool:
    """Return True when the parent audit has any gap (unmet/partial AC).

    ``adjusted`` verdicts are acceptable variance and do NOT count as gaps
    (consistent with ``_ACCEPTABLE_VERDICTS``). The parent-first child
    pass-through (SA-0MSKB6VJA005N43F) uses this to decide whether children
    inherit the parent's pass or are audited: parent passes with no gaps →
    all children inherit passed; parent has gaps → only gap-mapped children
    are audited.
    """
    return any(r.get("verdict") not in _ACCEPTABLE_VERDICTS for r in ac_results)


def _child_content_changed(runner: Runner, child_id: str,
                           worklog_dir: str | None = None,
                           work_item: dict | None = None) -> bool:
    """Return True when a child's own content changed since its last audit.

    Uses the Feature 1 content-based freshness gate (SA-0MSKB6US1009CNHT): a
    stored audit whose content fingerprint no longer matches means the
    child's content changed, so the child must NOT silently inherit the
    parent's pass (SA-0MSKB6VJA005N43F AC6). Children with no stored audit
    (never audited) return False — nothing to compare, so inheritance is
    safe. A child with a content-fresh audit returns False too.
    """
    fresh_report = _check_audit_freshness(
        runner, child_id, worklog_dir=worklog_dir, work_item=work_item,
    )
    if fresh_report is not None:
        return False  # content-fresh audit exists → unchanged
    # No content-fresh audit: distinguish "never audited" from "content
    # changed" by checking whether an audit record exists at all.
    try:
        data = _run_wl(runner, ["wl", "audit-show", child_id, "--json"],
                       worklog_dir=worklog_dir)
    except RuntimeError:
        return False  # cannot determine → treat as unchanged (fail-open)
    audit = data.get("audit") if isinstance(data, dict) else None
    return audit is not None  # audit exists but content-fresh gate failed → changed


def _map_gaps_to_children(ac_results: list[dict],
                          child_results: list[dict]) -> list[str]:
    """Map parent gap ACs to the child work items that own the affected files.

    For each gap AC (unmet/partial), extract file references from its
    evidence (``path/file.ext:line``) and from the parent's Key Files, then
    return the child ids whose own description Key Files intersect those
    references. When no mapping can be determined (no file refs, no child Key
    Files), ALL children are returned so nothing is silently skipped
    (conservative — a not-ready child still blocks the parent).
    """
    gap_refs: set[str] = set()
    for r in ac_results:
        if r.get("verdict") in _ACCEPTABLE_VERDICTS:
            continue
        evidence = _evidence_text(r.get("evidence"))
        for m in re.finditer(r"([\w./-]+\.\w+)(?::\d+)?", evidence):
            gap_refs.add(m.group(1))
    if not gap_refs:
        # No evidence file refs to map from — conservative: audit all children.
        return [c.get("id", "") for c in child_results if c.get("id")]

    mapped: list[str] = []
    for child in child_results:
        child_key_files = _extract_key_files(child.get("description", "") or "")
        if any(kf in gap_refs for kf in child_key_files):
            mapped.append(child.get("id", ""))
    if not mapped:
        # No child Key Files intersect the gap refs — conservative: audit all.
        return [c.get("id", "") for c in child_results if c.get("id")]
    return mapped


# ---------------------------------------------------------------------------
# Small/low-risk Phase 2 skip helper (SA-0MSQ026T3009QY2L)
# ---------------------------------------------------------------------------

_SMALL_EFFORTS = frozenset({"Extra Small", "Small", "XS", "S"})
_LOW_RISK = frozenset({"Low", "low", "L"})


def _is_low_risk_small(effort: str | None, risk: str | None) -> bool:
    """Return True when effort is XS/Small AND risk is Low.

    This is the **only** exception to "Phase 2 mandatory": when a work item
    is both small (Extra Small or Small effort) **and** low risk, deep code
    analysis is skipped — Phase 1 verdicts stand unchanged with a skip
    diagnostic.

    Fail-closed: when either value is missing or unknown the function
    returns ``False`` so Phase 2 runs as usual.
    """
    if effort is None or risk is None:
        return False
    effort_stripped = effort.strip()
    risk_stripped = risk.strip()
    return (
        effort_stripped in _SMALL_EFFORTS and risk_stripped in _LOW_RISK
    )


def _annotate_skip_evidence(ac_results: list[dict], note: str) -> list[dict]:
    """Append a Phase 2 skip note to each AC's evidence (verdicts unchanged).

    Returns a new list; the verdict of every AC is preserved verbatim — the
    skip only records why deep analysis did not run (SA-0MSQ026T3009QY2L).
    """
    updated: list[dict] = []
    for ac in ac_results:
        item = dict(ac)
        evidence = item.get("evidence", "") or ""
        if evidence:
            evidence = f"{evidence}; {note}"
        else:
            evidence = note
        item["evidence"] = evidence
        updated.append(item)
    return updated


def _child_is_exempt(
    child: dict,
    snapshot_exempt: set[str] | None = None,
) -> bool:
    """Check whether a child is exempt from blocking parent closure.

    Exempt children:
    - ``stage == in_review`` or ``status == completed`` / ``stage == done``
    - ``status == deleted`` (fully closed)
    - **snapshot-exempt**: the child was ``in_review`` or ``done`` at audit
      start, captured in *snapshot_exempt* (SA-0MUJAPC680078396).  Such
      children retain their exemption even if a cascade-triggered re-audit
      later demotes them.
    """
    if child.get("status") == "deleted":
        return True
    if child.get("status") == "completed" and child.get("stage") == "done":
        return True
    if child.get("stage") == "in_review":
        return True
    # NOTE: ``inherited_pass`` is deliberately NOT an exemption. The
    # parent-first pass-through only applies to children already in
    # ``in_review``/``done`` (guarded at assignment, SA-0MUD5R5EQ000D1V2), so
    # the stage checks above already cover them; treating the flag itself as
    # an exemption let a pre-review child bypass the stage block
    # (SA-0MUA4Q431008HIH0).
    # Snapshot-based exemption (SA-0MUJAPC680078396): if this child was
    # exempt at audit start, it remains exempt regardless of any
    # cascade-triggered re-audit demotion.
    return bool(snapshot_exempt is not None and child.get("id") in snapshot_exempt)


def _has_phase1_blocking_issues(
    cq_findings: list[dict],
    child_results: list[dict],
    fp_screen_results: list[dict] | None = None,
    snapshot_exempt: set[str] | None = None,
) -> tuple[bool, str]:
    """Check whether Phase 1 automated screening has blocking issues.

    Returns (blocked, reason). If blocked, Phase 2 deep analysis should be
    skipped and all 'met' verdicts demoted to 'partial'.

    Blocking issues include:
    - Critical/high code quality findings (unless the false-positive screen
      classified them ``confident-false-positive``; ``uncertain`` findings
      remain blocking with the candidate-false-positive annotation,
      SA-0MST01O4G002VPBR AC4)
    - Children not in in_review/done stage
    - Active children in pre-review stages whose persisted audit says
      "Ready to close: No" (children in ``in_review`` stage are exempt
      from child audit verdict checking — per the audit spec, only
      pre-review stages block)
    """
    # Check code quality findings
    fp_results = fp_screen_results or []
    for f in cq_findings:
        if f.get("severity") in ("critical", "high"):
            if _fp_entry_waived(f, fp_results):
                # Accepted false positive — never blocks (AC3,
                # SA-0MVZNECSD005XB42).
                continue
            classification = _fp_classification_for(f, fp_results)
            if classification == "confident-false-positive":
                continue
            if classification == "uncertain":
                return True, (
                    f"Critical/high code quality finding: {f.get('file', '?')}:{f.get('line', 0)} "
                    f"— {f.get('message', '')} — {FP_CANDIDATE_ANNOTATION}"
                )
            return True, f"Critical/high code quality finding: {f.get('file', '?')}:{f.get('line', 0)} — {f.get('message', '')}"

    # Check children stages — skip deleted children. inherited_pass is NOT
    # an exemption (parent-first pass-through, SA-0MSKB6VJA005N43F): only the
    # actual stage counts, so a pre-review child handed an inherited pass
    # still blocks closure (SA-0MUA4Q431008HIH0 / SA-0MUD5R5EQ000D1V2).
    active_children = [
        c for c in child_results
        if c.get("stage") not in ("", None) and c.get("status") != "deleted"
    ]
    blocked_children = [
        c for c in active_children
        if not _child_is_exempt(c, snapshot_exempt)
    ]
    if blocked_children:
        names = ", ".join(f"{c.get('title', '?')} ({c.get('stage', '?')})" for c in blocked_children[:3])
        return True, f"Children not in in_review/done stage: {names}"

    # Check each active child's persisted audit verdict
    # A child with child_audit_ready=False means its own audit says "not ready"
    # Exempt children (per audit spec, in_review children do NOT block parent
    # closure — only pre-review stages block).  Snapshot-exempt children
    # (SA-0MUJAPC680078396) are also exempt from verdict checking.
    for c in active_children:
        if _child_is_exempt(c, snapshot_exempt):
            continue
        car = c.get("child_audit_ready")
        if car is False:
            return True, (
                f"Child '{c.get('title', '?')}' ({c.get('id', '?')}) audit says "
                "'not ready to close' — block parent closure"
            )

    return False, ""

def _build_issue_json(
    issue: dict,
    ac_results: list[dict],
    child_results: list[dict],
    code_quality_findings: list[dict] | None = None,
    code_quality_fixes_applied: int = 0,
    fp_screen_results: list[dict] | None = None,
    remediation_results: dict | None = None,
    phase2_completed: bool = False,
    phase2_skip_note: str | None = None,
    snapshot_exempt: set[str] | None = None,
    stale_pending_ids: set[str] | None = None,
) -> dict:
    """Build structured JSON payload for issue-mode audit.

    Ready-to-close logic:
      - All acceptance criteria (parent + children) must be ``met`` or ``adjusted``.
        ``adjusted`` criteria represent acceptable variance and do not block closure.
      - Critical/high code quality findings block closure, unless the
        false-positive screen classified them ``confident-false-positive``
        (uncertain findings stay blocking; SA-0MST01O4G002VPBR AC4).
      - Children in ``in_review`` or ``done`` stage are exempt from child
        audit verdict checks. Per the audit spec, children in ``in_review``
        do NOT block closure — only pre-review stages (``idea``,
        ``intake_complete``, ``plan_complete``) block.
    """
    # UN-SERVICED in-main-slot children (SA-0MVAWFUU0004VW45 AC2): a child
    # whose screens were left pending by a PREVIOUS run (stale
    # pending-screens signal) and whose ac_results still carry the unserviced
    # pending marker is subtracted from the pending gate below. With a
    # previously STORED verdict the parent INHERITS it — the child's partial
    # acs no longer count against all_ac_acceptable; without one the child is
    # NOT-ASSESSED — its acs still count (partial ⇒ not acceptable ⇒ the
    # parent is never reported ready).
    unserviced_ids = _unserviced_main_slot_child_ids(child_results, stale_pending_ids)

    # Child-assessment reason codes (SA-0MVAWFYZE0040SQ3 AC3): classify every
    # child and emit machine-parseable diagnostics.
    child_reasons: dict[str, str] = {}
    not_assessed_children: list[dict] = []
    for c in child_results:
        cid = str(c.get("id", "") or "")
        reason = _classify_child_assessment_reason(c, stale_pending_ids)
        if reason:
            child_reasons[cid] = reason
            not_assessed_children.append({"id": cid, "reason": reason})

    child_acs = [
        a
        for c in child_results
        if (
            str(c.get("id", "") or "") not in unserviced_ids
            or not _child_has_stored_verdict(c)
        )
        # An ASSESSED exempt child does not contribute blocking AC verdicts
        # — its lifecycle is already on the review queue (or closed) and a
        # parent-triggered re-screen must not block the parent through a
        # tainted/incorrect child verdict (SA-0MVI35BIU002MTZQ AC5, mirrored
        # in the markdown report path). A child with NO stored verdict is NOT
        # assessed and still counts. A child whose own audit said not-ready
        # always counts: its verdict is a real judgement (parent AC3).
        and not (
            _child_is_exempt(c, snapshot_exempt)
            and _child_has_stored_verdict(c)
            and not _child_audit_verdict_blocks(c)
        )
        for a in c.get("ac_results", [])
    ]
    all_ac_acceptable = all(
        r["verdict"] in _ACCEPTABLE_VERDICTS
        for r in ac_results + child_acs
    )
    # Check that all active children are in in_review or done stage.
    # The stage check is independent of inherited_pass (parent-first
    # pass-through, SA-0MSKB6VJA005N43F): an inherited child is always in
    # review, so only the actual stage counts here
    # (SA-0MUA4Q431008HIH0 / SA-0MUD5R5EQ000D1V2).
    # Snapshot-exempt children (SA-0MUJAPC680078396): children that were
    # in_review/done at audit start remain exempt even if demoted by a
    # cascade-triggered re-audit.
    active_children = [c for c in child_results if c.get("stage") not in ("", None)]
    all_children_reviewed = all(
        _child_is_exempt(c, snapshot_exempt)
        or c.get("stage") in ("in_review", "done")
        for c in active_children
    )

    # Check each non-exempt child's persisted audit verdict
    # Exempt children: status=deleted, completed/done, in_review, inherited_pass,
    # or snapshot-exempt (SA-0MUJAPC680078396).
    non_exempt_children = [c for c in active_children if not _child_is_exempt(c, snapshot_exempt)]
    any_child_audit_not_ready = any(
        c.get("child_audit_ready") is False
        for c in non_exempt_children
    )

    # Code quality blocking
    cq_findings = code_quality_findings or []
    has_blocking_cq = bool(_effective_blocking_findings(
        cq_findings, fp_screen_results or []
    ))

    pending_child_screens = [
        cid for cid in _pending_main_slot_child_ids(child_results)
        if cid not in unserviced_ids
    ]
    ready = (
        all_ac_acceptable
        and all_children_reviewed
        and not has_blocking_cq
        and not any_child_audit_not_ready
        and not pending_child_screens
    )

    all_criteria = ac_results + [c for cr in child_results for c in cr.get("ac_results", [])]
    # Per-run provider-error count (SA-0MU32TFKB0012ALC AC2): distinguishes a
    # flaky provider from a schema-contract failure; feeds the R7 summary.
    provider_error_count = sum(
        1 for r in all_criteria
        if "Pi provider error" in _evidence_text(r.get("evidence"))
    )
    unmet_count = sum(1 for r in all_criteria if r["verdict"] == VERDICT_UNMET)
    adjusted_count = sum(1 for r in all_criteria if r["verdict"] == VERDICT_ADJUSTED)

    phase2_note = (
        f" Phase 2 deep analysis skipped: {phase2_skip_note}."
        if phase2_skip_note
        else (" Deep analysis completed." if phase2_completed else " Phase 2 skipped.")
    )
    if all_ac_acceptable:
        if adjusted_count > 0:
            summary = (
                f"All {len(ac_results)} acceptance criteria acceptable "
                f"({adjusted_count} with acceptable variance).{phase2_note}"
            )
        else:
            summary = f"All {len(ac_results)} acceptance criteria met.{phase2_note}"
    else:
        summary = (
            f"{unmet_count} of {len(ac_results)} acceptance criteria not met.{phase2_note}"
        )

    return {
        "ready_to_close": ready,
        "pending_child_screens": pending_child_screens,
        "provider_error_count": provider_error_count,
        "summary": summary,
        "acceptance_criteria": ac_results,
        # Advisory AC-table reconciliation (SA-0MWY747SX001YBR6): a
        # `modified` table status maps onto the audit's `adjusted` verdict and
        # is surfaced with its original wording + justification; `met` is not
        # a gap. Advisory only — ``ready_to_close`` below is computed from the
        # audit verdicts and never from this block (AC status never gates
        # closure in this phase).
        "ac_table_reconciliation": _ac_table_reconciliation_payload(
            ac_results, child_results,
        ),
        "children": child_results,
        # Child-assessment reason diagnostics (SA-0MVAWFYZE0040SQ3 AC3):
        # mapping of child id → reason code, and a compact list of
        # not-assessed children with their reasons.
        "child_reasons": child_reasons,
        "not_assessed_children": not_assessed_children,
        "code_quality": {
            "total_findings": len(cq_findings),
            "fixes_applied": code_quality_fixes_applied,
            "findings": cq_findings,
            "false_positive_screen": [
                {
                    "index": e.get("index", 0),
                    "file": e.get("finding", {}).get("file", "?"),
                    "line": e.get("finding", {}).get("line", 0),
                    "code": e.get("finding", {}).get("code", "?"),
                    "linter": e.get("finding", {}).get("linter", "?"),
                    "severity": e.get("finding", {}).get("severity", "?"),
                    "classification": e.get("classification", "uncertain"),
                    "justification": e.get("justification", ""),
                    "remediable": e.get("remediable", False),
                    "screen_failed": e.get("screen_failed", False),
                }
                for e in (fp_screen_results or [])
            ],
            "remediation": (remediation_results or {}),
        },
        "pipeline": {
            "phase1_completed": True,
            "phase2_completed": phase2_completed,
        },
    }


def _deep_analyze_child(
    ci: int,
    child: dict,
    resolved_model: str,
    pi_bin: str,
    debug_log: str | None,
    timeout: int | None,
    runner: Runner,
    ac_fallback_used: threading.Event | None = None,
    green_run_block: str | None = None,
    max_citations_per_ac: int = _DEFAULT_MAX_CITATIONS_PER_AC,
    child_in_main_slot: bool = False,
) -> tuple[int, dict, bool]:
    """Run Phase 2 deep analysis for a single child (worker for parallelism).

    Returns ``(ci, updated_child, timeout_occurred)``. Never raises on Pi
    failures: a ``RuntimeError`` from ``_call_pi_and_maybe_log`` falls back to
    the child's existing ``ac_results`` unchanged. A timeout marks the child's
    ACs ``partial`` and reports ``timeout_occurred=True`` (so the caller can
    set ``phase2_completed=False``).

    *green_run_block* is the GREEN-RUN attestation block (or ``None``); when
    set it is injected into the child deep-analysis prompt so the model may
    mark execution-dependent criteria met based on the operator attestation.

    *max_citations_per_ac* bounds the file:line evidence citations the model
    may emit per criterion (prompt-level only, LP-0MSQ32WM5000NCB7).

    *child_in_main_slot* (SA-0MT2XRGEU0009QRE): when True (in-main-slot
    mode), NO ``pi`` subprocess is spawned per child. The deep-analysis
    prompt is emitted as a structured in-main-slot work item for the
    invoking agent session to run inline in the main LLM slot, followed by
    a ``/compact`` instruction; the child's Phase 1 ac_results are preserved
    (pending main-session review). A later parent run reuses the child's
    persisted audit with zero pi calls.
    """
    child_acs = child.get("ac_results", [])
    if not child_acs:
        return ci, child, False

    child_ac_list = json.dumps([
        {"index": i, "text": r["text"], "initial_verdict": r["verdict"]}
        for i, r in enumerate(child_acs)
    ])
    child_file_scope = _build_file_scope_manifest(child, child_acs, runner=runner)
    child_prompt = (
        "[READ-ONLY AUDIT] [PHASE 2 — DEEP CODE ANALYSIS — CHILD] "
        "Do NOT close, modify, create, or delete any work items. "
        f"{_JSON_CONTRACT_INSTRUCTION}\n\n"
        f"Deep code analysis for child: {child.get('title', '')} ({child.get('id', '')})\n\n"
        "FILE SCOPE — Read ONLY the files listed in the manifest below. "
        "Do not explore the whole repository. If a criterion requires a "
        "file not listed here, state that in the evidence instead of "
        "searching for it.\n\n"
        f"{child_file_scope}\n\n"
        f"{_SCANNING_BLOCK}"
        f"{green_run_block or ''}"
        f"{_max_citations_prompt_snippet(max_citations_per_ac)}"
        "For each criterion, read the actual implementation files and verify "
        "the code genuinely satisfies the stated requirements. "
        "Use the same verdict guidance as the parent deep analysis.\n\n"
        f"Criteria: {child_ac_list}"
    )

    if child_in_main_slot:
        # In-main-slot mode: NO new pi subprocess session per child
        # (SA-0MT2XRGEU0009QRE AC2). Surface the exact deep-analysis prompt
        # for the invoking agent session and issue /compact after the child
        # audit before continuing. Phase 1 ac_results stand (pending
        # main-session review) until the main session performs the deep
        # analysis, persists the child audit, and the parent is re-run.
        _emit_in_main_slot_work(
            "phase2_child_deep", child.get("id", ""),
            {
                "phase": "phase2_child_deep",
                "child_id": child.get("id", ""),
                "title": child.get("title", ""),
                "prompt": child_prompt,
            },
        )
        _emit_in_main_slot_compact(child.get("id", ""))
        return ci, child, False

    try:
        child_result = _call_pi_and_maybe_log(
            child.get("id", ""), f"phase2_child:{ci}", child_prompt,
            model=resolved_model, pi_bin=pi_bin, debug_log=debug_log,
            enable_tools=True, timeout=timeout,
            max_retries=_PHASE2_MAX_RETRIES,
            ac_fallback_used=ac_fallback_used,
            ac_count=len(child_acs),
            json_expected=True,
            priority=_resolve_audit_priority(child),
        )
    except RuntimeError:
        return ci, child, False

    # Handle child timeout: mark all child ACs as partial
    if child_result.get("_timeout"):
        if ac_fallback_used is not None:
            ac_fallback_used.set()
        print(
            f"Warning: Child deep analysis timed out for {child.get('id', '')}",
            file=sys.stderr,
        )
        timeout_acs = []
        for ac in child_acs:
            timeout_acs.append({
                "text": ac.get("text", ""),
                "verdict": VERDICT_PARTIAL,
                "evidence": (
                    "Deep analysis timed out \u2014 manual review required."
                    " Phase: Phase 2 child deep analysis."
                ),
            })
        updated = dict(child)
        updated["ac_results"] = timeout_acs
        return ci, updated, True

    # Handle provider errors (e.g. finish_reason: error) before parsing.
    # Mirror the parent phase2_deep path: the model never emitted its
    # structured output, so degrade all child ACs to partial instead of
    # silently keeping Phase 1 verdicts (met-only-when-confirmed invariant).
    if child_result.get("_provider_error"):
        if ac_fallback_used is not None:
            ac_fallback_used.set()
        provider_error = child_result.get("_provider_error_message", "unknown")
        evidence = _provider_error_evidence(
            provider_error, "phase2_child", resolved_model,
            attempts=child_result.get("_provider_error_attempts"),
            elapsed_seconds=child_result.get("elapsed_seconds"),
            prompt_bytes=child_result.get("prompt_bytes"),
            prompt_tokens_est=child_result.get("prompt_tokens_est"),
        )
        print(
            f"Warning: Child deep analysis provider error for {child.get('id', '')}: "
            f"{provider_error}",
            file=sys.stderr,
        )
        error_acs = []
        for ac in child_acs:
            error_acs.append({
                "text": ac.get("text", ""),
                "verdict": VERDICT_PARTIAL,
                "evidence": evidence,
            })
        updated = dict(child)
        updated["ac_results"] = error_acs
        # Same incomplete signal as timeout so phase2_completed=False propagates.
        return ci, updated, True

    child_raw = (
        child_result.get("extracted_text", "")
        or child_result.get("evidence", "")
        or child_result.get("text", "")
    )
    child_batch = _extract_json_array(child_raw)
    child_parse_failed = False
    if child_batch is None:
        try:
            child_batch = json.loads(child_raw)
        except json.JSONDecodeError:
            child_batch = []
            child_parse_failed = True
    if child_parse_failed:
        # Bounded JSON re-ask (SA-0MU32TCFM003B78I AC3).
        reasked = _reask_json_array_once(
            child.get("id", ""), resolved_model, pi_bin, debug_log, timeout,
            child_prompt, priority=_resolve_audit_priority(child),
        )
        if reasked:
            child_batch = reasked
            child_parse_failed = False

    updated_child_acs = list(child_acs)
    if isinstance(child_batch, list):
        if not child_batch and child_parse_failed:
            # Child Phase 2 output unparseable — disclose it explicitly
            # rather than silently keeping stale Phase 1 verdicts.  A valid
            # empty array is not a parse failure (existing contract).
            # AC3 (WL-0MU0FHSEP003PCDY): when the subprocess stream was
            # captured, embed a truncated head+tail of it in the evidence so
            # the Phase-2 child deep failure is diagnosable from the report.
            if ac_fallback_used is not None:
                ac_fallback_used.set()
            diag = _parse_failure_evidence(
                child_result, "Phase 2 child deep analysis",
            )
            for i in range(len(updated_child_acs)):
                prev_evidence = _evidence_text(updated_child_acs[i].get("evidence"))
                updated_child_acs[i] = {
                    **dict(updated_child_acs[i]),
                    "verdict": VERDICT_PARTIAL,
                    "evidence": ((f"{prev_evidence} " if prev_evidence else "") + diag),
                }
        else:
            reviewed = {
                item["index"]: item
                for item in child_batch
                if isinstance(item, dict) and "index" in item
            }
            for i in range(len(updated_child_acs)):
                item = reviewed.get(i, {})
                deep_verdict = _normalize_verdict(item.get("verdict", ""))
                deep_evidence = _evidence_text(item.get("evidence"))
                if deep_verdict:
                    # Preserve advisory AC-table metadata on the criterion.
                    base = dict(updated_child_acs[i])
                    initial = updated_child_acs[i]["verdict"]
                    if initial == VERDICT_MET and deep_verdict == VERDICT_MET:
                        updated_child_acs[i] = {
                            **base,
                            "verdict": VERDICT_MET,
                            "evidence": deep_evidence or updated_child_acs[i].get("evidence", ""),
                        }
                    elif initial == VERDICT_MET and deep_verdict != VERDICT_MET:
                        updated_child_acs[i] = {
                            **base,
                            "verdict": deep_verdict,
                            "evidence": f"Phase 1: {updated_child_acs[i].get('evidence', '')}; Phase 2 deep analysis: {deep_evidence}",
                        }
                    else:
                        updated_child_acs[i] = {
                            **base,
                            "verdict": deep_verdict,
                            "evidence": deep_evidence or updated_child_acs[i].get("evidence", ""),
                        }

    updated = dict(child)
    updated["ac_results"] = updated_child_acs
    return ci, updated, False


def _apply_deep_verdicts(
    initial_acs: list[dict], reviewed: dict[int, dict],
) -> list[dict]:
    """Apply Phase 2 deep-analysis verdicts to a list of ACs.

    Standard merge semantics shared by the parent and child Phase 2 paths:
      - Phase 1 met + Phase 2 met      -> met (deep evidence wins)
      - Phase 1 met + Phase 2 not met  -> downgrade to the deep verdict
      - otherwise                       -> deep verdict (deep override)
    Entries absent from *reviewed* keep their initial verdict unchanged.
    """
    updated = list(initial_acs)
    for i in range(len(updated)):
        item = reviewed.get(i, {})
        deep_verdict = _normalize_verdict(item.get("verdict", ""))
        deep_evidence = _evidence_text(item.get("evidence"))
        if not deep_verdict:
            continue
        # Preserve any advisory metadata (e.g. AC-table status) already on the
        # criterion (SA-0MWY747SX001YBR6): only the verdict and evidence change.
        base = dict(updated[i])
        initial = updated[i]["verdict"]
        if initial == VERDICT_MET and deep_verdict == VERDICT_MET:
            updated[i] = {
                **base,
                "verdict": VERDICT_MET,
                "evidence": deep_evidence or updated[i].get("evidence", ""),
            }
        elif initial == VERDICT_MET and deep_verdict != VERDICT_MET:
            updated[i] = {
                **base,
                "verdict": deep_verdict,
                "evidence": (
                    f"Phase 1: {updated[i].get('evidence', '')}; "
                    f"Phase 2 deep analysis: {deep_evidence}"
                ),
            }
        else:
            updated[i] = {
                **base,
                "verdict": deep_verdict,
                "evidence": deep_evidence or updated[i].get("evidence", ""),
            }
    return updated


def _run_batch_phase2(
    issue: dict,
    ac_results: list[dict],
    pending: list[tuple[int, dict]],
    updated_children: list[dict],
    resolved_model: str,
    pi_bin: str,
    debug_log: str | None,
    timeout: int | None,
    runner: Runner,
    ac_fallback_used: threading.Event | None = None,
    green_run_block: str | None = None,
    max_citations_per_ac: int = _DEFAULT_MAX_CITATIONS_PER_AC,
) -> tuple[list[dict], list[dict], bool] | None:
    """Attempt Phase 2 batch deep analysis (P6).

    Folds the parent ACs and each pending child's ACs into ONE indexed list
    and makes a single ``phase2_batch`` pi call, then routes the indexed
    verdicts back to the parent and per-child AC lists.

    Returns ``(updated_ac, updated_children, True)`` on success, or ``None``
    when the batch call fails (RuntimeError, timeout, provider error, or
    unparseable output) so the caller falls back to the existing per-child
    deep-analysis path.

    *green_run_block* is the GREEN-RUN attestation block (or ``None``); when
    set it is injected into the batch prompt.

    *max_citations_per_ac* bounds the file:line evidence citations the model
    may emit per criterion (prompt-level only, LP-0MSQ32WM5000NCB7).
    """
    ac_list: list[dict] = []
    for i, r in enumerate(ac_results):
        ac_list.append({
            "index": i,
            "scope": "parent",
            "local_index": i,
            "text": r["text"],
            "initial_verdict": r["verdict"],
        })
    next_index = len(ac_results)
    child_ranges: list[tuple[int, int, int]] = []
    child_manifest_blocks: list[tuple[int, dict, str]] = []
    for ci, child in pending:
        child_acs = child.get("ac_results", [])
        start = next_index
        for j, r in enumerate(child_acs):
            ac_list.append({
                "index": start + j,
                "scope": f"child:{ci}",
                "local_index": j,
                "text": r["text"],
                "initial_verdict": r["verdict"],
            })
        next_index += len(child_acs)
        child_ranges.append((ci, start, len(child_acs)))
        child_manifest_blocks.append((ci, child, _build_file_scope_manifest(
            child, child_acs, runner=runner,
        )))

    parent_manifest = _build_file_scope_manifest(issue, ac_results, runner=runner)

    batch_prompt = (
        "[READ-ONLY AUDIT] [PHASE 2 — DEEP CODE ANALYSIS — BATCH] "
        "Do NOT close, modify, create, or delete any work items. "
        f"{_JSON_CONTRACT_INSTRUCTION}\n\n"
        "Deep code analysis for the parent work item and its active children. "
        "The criteria below form ONE indexed list: the parent's acceptance "
        "criteria first, then each child's criteria in order. Return one "
        "object per criterion with keys 'index' (the index given here), "
        "'verdict' (met/unmet/partial/adjusted) and 'evidence' (a file:line "
        "reference).\n\n"
        "PARENT FILE SCOPE — Read ONLY the files listed below; do not explore "
        "the whole repository.\n\n"
        f"{parent_manifest}\n\n"
    )
    for _ci, child, manifest in child_manifest_blocks:
        batch_prompt += (
            f"CHILD FILE SCOPE — {child.get('title', '')} "
            f"({child.get('id', '')}):\n{manifest}\n\n"
        )
    batch_prompt += (
        f"{_SCANNING_BLOCK}"
        f"{green_run_block or ''}"
        f"{_max_citations_prompt_snippet(max_citations_per_ac)}"
        "For each criterion, read the actual implementation files and verify "
        "the code genuinely satisfies the stated requirement. Provide a "
        "specific file:line reference as evidence.\n\n"
        "Verdict guidance: 'met' only if the code genuinely satisfies the "
        "criterion; 'unmet' if not satisfied at all; 'partial' if partially "
        "satisfied; 'adjusted' if the implementation differs from the original "
        "spec but the user story intent is preserved.\n\n"
        f"Criteria: {json.dumps(ac_list)}"
    )

    try:
        result = _call_pi_and_maybe_log(
            issue.get("id", ""), "phase2_batch", batch_prompt,
            model=resolved_model, pi_bin=pi_bin, debug_log=debug_log,
            enable_tools=True, timeout=timeout,
            max_retries=_PHASE2_MAX_RETRIES,
            ac_fallback_used=ac_fallback_used,
            ac_count=len(ac_list),
            json_expected=True,
            priority=_resolve_audit_priority(issue),
        )
    except RuntimeError:
        return None

    if result.get("_timeout") or result.get("_provider_error"):
        if ac_fallback_used is not None:
            ac_fallback_used.set()
        if result.get("_provider_error"):
            # The batch call is abandoned for the per-call fallback, but the
            # failure it observed is still reported with its measured size and
            # classified cause so an oversized batch prompt is not silent
            # (SA-0MWXYCG1R003ZWVT AC4/AC6).
            cause = _classify_provider_error_cause(
                result.get("_provider_error_message", "unknown"),
                prompt_bytes=result.get("prompt_bytes"),
                prompt_tokens_est=result.get("prompt_tokens_est"),
                attempts=result.get("_provider_error_attempts"),
                elapsed_seconds=result.get("elapsed_seconds"),
            )
            print(
                "Warning: Phase 2 batched deep analysis provider error: "
                f"{result.get('_provider_error_message', 'unknown')}. "
                f"Prompt size: {result.get('prompt_bytes')} bytes "
                f"(~{result.get('prompt_tokens_est')} estimated tokens). "
                f"Cause: {cause}. Falling back to per-call deep analysis.",
                file=sys.stderr,
            )
        return None

    raw = (
        result.get("extracted_text", "")
        or result.get("evidence", "")
        or result.get("text", "")
    )
    batch = _extract_json_array(raw)
    if batch is None:
        try:
            batch = json.loads(raw)
        except json.JSONDecodeError:
            # Unparseable output: fall back to the per-child path rather
            # than silently succeeding with an empty verdict map.
            if ac_fallback_used is not None:
                ac_fallback_used.set()
            return None
    if not isinstance(batch, list) or not batch:
        if ac_fallback_used is not None:
            ac_fallback_used.set()
        return None
    if not any(isinstance(item, dict) and "index" in item for item in batch):
        if ac_fallback_used is not None:
            ac_fallback_used.set()
        return None

    reviewed = {
        item["index"]: item
        for item in batch
        if isinstance(item, dict) and "index" in item
    }

    parent_reviewed = {i: reviewed.get(i, {}) for i in range(len(ac_results))}
    updated_ac = _apply_deep_verdicts(ac_results, parent_reviewed)

    for ci, start, count in child_ranges:
        child_reviewed = {j: reviewed.get(start + j, {}) for j in range(count)}
        child_acs = updated_children[ci].get("ac_results", [])
        new_child = dict(updated_children[ci])
        new_child["ac_results"] = _apply_deep_verdicts(child_acs, child_reviewed)
        updated_children[ci] = new_child

    return updated_ac, updated_children, True


def _run_phase2_deep_analysis(
    issue: dict,
    ac_results: list[dict],
    child_results: list[dict],
    resolved_model: str,
    pi_bin: str = "pi",
    debug_log: str | None = None,
    script_failure_callback=None,
    timeout: int | None = None,
    runner: Runner | None = None,
    batch_phase2: bool = False,
    worklog_dir: str | None = None,
    ac_fallback_used: threading.Event | None = None,
    green_run_block: str | None = None,
    comments: Sequence[dict] | None = None,
    skip_parent_deep: bool = False,
    owning_root: Path | None = None,
    max_citations_per_ac: int | None = None,
    child_in_main_slot: bool = False,
) -> tuple[list[dict], list[dict], bool]:
    """Run Phase 2 deep code analysis.

    Calls Pi with a detailed prompt asking the model to read the actual
    implementation files and verify each acceptance criterion against
    what the code actually does. The prompt includes a file-scope manifest
    (Key Files, git changed files, repo index, Phase 1 evidence refs) so
    the model verifies in-scope files instead of exploring the whole repo.

    *runner* is used for git queries when building the file-scope manifest
    and defaults to ``_default_runner``.

    *green_run_block* is the GREEN-RUN attestation block (or ``None``); when
    set it is injected into the parent deep prompt and forwarded to the
    child (``phase2_child``) and batch (``phase2_batch``) prompts so the
    model may mark execution-dependent criteria met based on the operator
    attestation.

    *skip_parent_deep* (SA-0MSKB6VJA005N43F) skips the parent deep call and
    only runs child deep analysis. The parent-first flow runs parent Phase 2
    FIRST (parent-only), then passes the already-deep-verified parent
    ``ac_results`` back in with the gap-mapped children so the parent call is
    not duplicated.

    Small/low-risk children (SA-0MSQ026T3009QY2L): children with ``effort``
    ∈ {Extra Small, Small} AND ``risk`` = Low are dropped from the Phase 2
    pending list — their Phase 1 ``ac_results`` stand unchanged with the
    skip reason annotated into the AC evidence. Non-qualifying children
    (and children with missing/unknown effort or risk — fail-closed) still
    get deep analysis. The parent's own skip is decided by the caller's
    Phase 2 gate, which passes ``skip_parent_deep=True`` here when the
    parent qualifies.

    *owning_root* is the project root that owns the audited item (resolved
    from the worklog owner by the launch-context resolution); when omitted it
    is re-resolved from the
    issue id. The FILE SCOPE manifest is validated against the root it was
    built from — the per-audit root, i.e. the code root when ``--code-root``
    is set (``_scope_validation_root``, SA-0MWO59IMN000RUHM) — and an
    ``AuditScopeError`` is raised when the manifest lacks the item repo
    (LP-0MSQ32HNR007AI6B) — the caller aborts instead of emitting 'unmet'
    verdicts from a wrong scope.

    *max_citations_per_ac* bounds the file:line evidence citations the model
    may emit per criterion in the parent/child/batch deep prompts (default:
    resolved via ``_resolve_max_citations_per_ac``). Prompt-level only —
    verdict semantics and the canonical report format are unchanged
    (LP-0MSQ32WM5000NCB7).

    *child_in_main_slot* (SA-0MT2XRGEU0009QRE): when True (in-main-slot
    mode), child Phase-2 deep analysis runs in the main LLM slot — NO new
    ``pi`` subprocess session is spawned per child: ``_deep_analyze_child``
    emits structured in-main-slot work items + a ``/compact`` instruction
    after each child audit. Batch mode (``--batch-phase2``) is skipped in
    this mode (batch would still spawn one pi session); children are
    processed sequentially (one main slot).

    Returns (updated_ac_results, updated_child_results, phase2_completed).
    The ``phase2_completed`` flag is ``False`` when the Pi call times out,
    allowing the caller to set appropriate diagnostic evidence.
    """
    if runner is None:
        runner = _default_runner

    if max_citations_per_ac is None:
        max_citations_per_ac = _resolve_max_citations_per_ac()

    # Active children needing Phase 2 deep analysis (shared by the batch
    # path and the per-child path below).
    # - Completed/done children are skipped (already closed).
    # - child_audit_ready=True children are skipped (P2 reuse — their own
    #   fresh audit already verified the code).
    # - child_audit_not_ready=True children are skipped (P12 reuse — their
    #   own fresh audit already deep-analyzed the ACs and returned an
    #   explicit 'not ready to close' verdict; the duplicated phase2_child
    #   call is skipped and the child's own persisted findings reused).
    # - Children without ac_results are skipped (nothing to verify).
    updated_children = list(child_results)
    pending: list[tuple[int, dict]] = []
    for ci, child in enumerate(updated_children):
        if child.get("status") == "completed" and child.get("stage") == "done":
            continue
        if child.get("child_audit_ready") is True:
            continue
        if child.get("child_audit_not_ready") is True:
            # P12: this child's own fresh audit produced an explicit
            # 'not ready to close' verdict — its own pipeline already ran
            # deep analysis on these ACs. Skip the duplicated phase2_child
            # call and reuse the child's own persisted audit findings,
            # falling back to the Phase 1 screening results if the child's
            # audit report table cannot be parsed.
            child["ac_results"] = _child_acs_from_own_audit(
                child, runner, worklog_dir=worklog_dir,
                fallback=child.get("ac_results", []),
            )
            continue
        if not child.get("ac_results"):
            continue
        if _is_low_risk_small(child.get("effort"), child.get("risk")):
            # Small effort + Low risk — skip this child's Phase 2 deep
            # analysis (SA-0MSQ026T3009QY2L). Phase 1 verdicts stand
            # unchanged; annotate the AC evidence with the skip reason.
            print(
                f"Skipping Phase 2 deep analysis for child "
                f"{child.get('id', '')}: effort={child.get('effort')}, "
                f"risk={child.get('risk')}. Phase 1 verdicts stand unchanged.",
                file=sys.stderr,
            )
            child["ac_results"] = _annotate_skip_evidence(
                child.get("ac_results", []),
                f"Phase 2 deep analysis skipped (effort={child.get('effort')}, "
                f"risk={child.get('risk')}): small, low-risk item per "
                f"SA-0MSQ026T3009QY2L. Phase 1 verdict stands.",
            )
            continue
        pending.append((ci, child))

    # Batch mode (P6): fold parent + pending child ACs into one indexed
    # call. On any failure fall back to the per-child path below.
    # When *skip_parent_deep* is set the parent was already deep-verified
    # in a prior parent-only call (SA-0MSKB6VJA005N43F); the batch path
    # re-analyzes the parent ACs, so skip it and use the per-child path.
    # In-main-slot mode (SA-0MT2XRGEU0009QRE) also skips batch: batch would
    # still spawn a fresh pi session, defeating the no-new-session-per-child
    # contract; children are emitted as in-main-slot work instead.
    if batch_phase2 and pending and not skip_parent_deep \
            and not child_in_main_slot:
        batch_outcome = _run_batch_phase2(
            issue, ac_results, pending, updated_children,
            resolved_model, pi_bin, debug_log, timeout, runner,
            ac_fallback_used=ac_fallback_used,
            green_run_block=green_run_block,
            max_citations_per_ac=max_citations_per_ac,
        )
        if batch_outcome is not None:
            return batch_outcome

    parent_parse_failed = False
    if not skip_parent_deep:
        file_scope = _build_file_scope_manifest(issue, ac_results, runner=runner)
        # Validate the Phase 2 FILE SCOPE manifest covers the item repository
        # (LP-0MSQ32HNR007AI6B): a wrong scope must abort with a scope error
        # instead of emitting misleading 'unmet' verdicts.
        if owning_root is None:
            owning_root = _resolve_owning_project_root(issue.get("id", ""))
        touched_files = _resolve_touched_files(
            runner, issue.get("id", ""), work_item=issue,
        )
        scope_error = _validate_file_scope_manifest(
            file_scope, _scope_validation_root(owning_root),
            touched_files=touched_files,
        )
        if scope_error:
            raise AuditScopeError(scope_error)

        # Build a detailed prompt for deep analysis
        ac_list_json = json.dumps([
            {"index": i, "text": r["text"], "initial_verdict": r["verdict"]}
            for i, r in enumerate(ac_results)
        ])

        prompt = (
            "[READ-ONLY AUDIT] [PHASE 2 — DEEP CODE ANALYSIS] "
            "You are performing a deep code analysis. "
            "Do NOT close, modify, create, or delete any work items. "
            "Do NOT execute any wl, git, or other state-modifying commands. "
            f"{_JSON_CONTRACT_INSTRUCTION}\n\n"
            "Phase 1 automated screening has PASSED. You must now perform deep code analysis.\n\n"
            "FILE SCOPE — Read ONLY the files listed in the manifest below. "
            "Do not explore the whole repository (no unbounded `find`, `grep -r`, "
            "or `ls -R` across the repo). If a criterion requires a file not listed "
            "here, state that in the evidence instead of searching for it.\n\n"
            f"{file_scope}\n\n"
            f"{_SCANNING_BLOCK}"
            f"{green_run_block or ''}"
            f"{_max_citations_prompt_snippet(max_citations_per_ac)}"
            f"{_build_work_item_evidence_block(comments)}"
            "For each acceptance criterion:\n"
            "1. **Read the actual implementation files** mentioned in or implied by the criterion.\n"
            "2. **Verify the code actually does what the criterion claims.**\n"
            "3. **Check for gaps between documented behavior and actual behavior.**\n"
            "4. **Provide a specific file:line reference** as evidence.\n\n"
            "Instructions:\n"
            "- Use 'met' ONLY if the code genuinely satisfies the criterion.\n"
            "- Use 'unmet' if the criterion is not satisfied at all.\n"
            "- Use 'partial' if the criterion is partially satisfied (e.g., documented but not implemented, or implemented with gaps).\n"
            "- Use 'adjusted' if the implementation differs from the original specification but the user story intent is preserved.\n"
            "- Evidence MUST include a file path and line number. If no line number is available, state why.\n"
            "- If a criterion says 'X is implemented' but the code only has scaffolding/stubs, use 'partial' not 'met'.\n\n"
            f"Criteria: {ac_list_json}"
        )

        try:
            issue_id = issue.get("id", "")
            result = _call_pi_and_maybe_log(
                issue_id, "phase2_deep", prompt,
                model=resolved_model, pi_bin=pi_bin, debug_log=debug_log,
                enable_tools=True, timeout=timeout,
                max_retries=_PHASE2_MAX_RETRIES,
                ac_fallback_used=ac_fallback_used,
                ac_count=len(ac_results),
                json_expected=True,
                priority=_resolve_audit_priority(issue),
            )
        except RuntimeError as exc:
            # Phase 2 failure is non-fatal; log and fall back to Phase 1 results
            print(f"Warning: Phase 2 deep analysis failed: {exc}", file=sys.stderr)
            if script_failure_callback:
                script_failure_callback("pi (Phase 2 deep analysis)", exc)
            return ac_results, child_results, False

        # Check for timeout before attempting to parse results
        if result.get("_timeout"):
            if ac_fallback_used is not None:
                ac_fallback_used.set()
            evidence = result.get("evidence", "Deep analysis timed out.")
            print(f"Warning: Phase 2 deep analysis timed out: {evidence}", file=sys.stderr)
            if script_failure_callback:
                script_failure_callback(
                    "pi (Phase 2 deep analysis)",
                    # Report the timeout that was ACTUALLY applied (resolved
                    # from --timeout / AUDIT_PI_TIMEOUT / CALL_PI_TIMEOUT), never
                    # a hardcoded constant: a 2,700 s override must report
                    # 2,700 s (WL-0MW32YZP7005LZ5B, absorbing SA-0MV9J471W002LCE1).
                    RuntimeError(
                        "Phase 2 deep analysis timed out after "
                        f"{_resolve_call_timeout(timeout)}s"
                    ),
                )
            # Mark all ACs as partial with timeout evidence
            timeout_acs = []
            for ac in ac_results:
                timeout_acs.append({
                    "text": ac.get("text", ""),
                    "verdict": VERDICT_PARTIAL,
                    "evidence": (
                        "Deep analysis timed out \u2014 manual review required."
                        " Phase: Phase 2 deep analysis."
                    ),
                })
            # Also mark all child ACs as partial
            timeout_children = []
            for child in child_results:
                child_acs = child.get("ac_results", [])
                updated_child_acs = []
                for ac in child_acs:
                    updated_child_acs.append({
                        "text": ac.get("text", ""),
                        "verdict": VERDICT_PARTIAL,
                        "evidence": (
                            "Deep analysis timed out \u2014 manual review required."
                            " Phase: Phase 2 deep analysis."
                        ),
                    })
                timeout_children.append(dict(child))
                timeout_children[-1]["ac_results"] = updated_child_acs
            return timeout_acs, timeout_children, False

        # Check for provider errors (e.g. finish_reason: error) before parsing.
        # The model never emitted its structured output, so treat all ACs as
        # partial with a provider-error diagnostic (distinct from a parse failure).
        if result.get("_provider_error"):
            if ac_fallback_used is not None:
                ac_fallback_used.set()
            provider_error = result.get("_provider_error_message", "unknown")
            evidence = _provider_error_evidence(
                provider_error, "phase2_deep", resolved_model,
                attempts=result.get("_provider_error_attempts"),
                elapsed_seconds=result.get("elapsed_seconds"),
                prompt_bytes=result.get("prompt_bytes"),
                prompt_tokens_est=result.get("prompt_tokens_est"),
            )
            print(
                f"Warning: Phase 2 deep analysis provider error: {provider_error}",
                file=sys.stderr,
            )
            if script_failure_callback:
                script_failure_callback(
                    "pi (Phase 2 deep analysis)",
                    RuntimeError(f"Pi provider error: {provider_error}"),
                )
            error_acs = []
            for ac in ac_results:
                error_acs.append({
                    "text": ac.get("text", ""),
                    "verdict": VERDICT_PARTIAL,
                    "evidence": evidence,
                })
            error_children = []
            for child in child_results:
                child_acs = child.get("ac_results", [])
                updated_child_acs = []
                for ac in child_acs:
                    updated_child_acs.append({
                        "text": ac.get("text", ""),
                        "verdict": VERDICT_PARTIAL,
                        "evidence": evidence,
                    })
                error_children.append(dict(child))
                error_children[-1]["ac_results"] = updated_child_acs
            return error_acs, error_children, False

        # Parse the batched result
        raw_text = (
            result.get("extracted_text", "")
            or result.get("evidence", "")
            or result.get("text", "")
        )
        batch = _extract_json_array(raw_text)
        batch_parse_failed = False
        if batch is None:
            try:
                batch = json.loads(raw_text)
            except json.JSONDecodeError:
                batch = []
                batch_parse_failed = True
        if batch_parse_failed:
            # Bounded JSON re-ask (SA-0MU32TCFM003B78I AC3).
            reasked = _reask_json_array_once(
                issue.get("id", ""), resolved_model, pi_bin, debug_log,
                timeout, prompt, priority=_resolve_audit_priority(issue),
            )
            if reasked:
                batch = reasked
                batch_parse_failed = False

        updated_ac = list(ac_results)
        if isinstance(batch, list):
            if not batch and batch_parse_failed:
                # Phase 2 output could not be parsed at all (e.g. an
                # infrastructure error string).  Mark all ACs as partial
                # with explicit evidence — never silently present stale
                # Phase 1 verdicts as if Phase 2 had confirmed them.  A
                # *valid* empty array ([]) is not a parse failure and keeps
                # the existing Phase 1-verdict contract.
                if ac_fallback_used is not None:
                    ac_fallback_used.set()
                parent_parse_failed = True
                print(
                    "Warning: Phase 2 deep analysis output could not be "
                    f"parsed ({len(ac_results)} ACs marked partial).",
                    file=sys.stderr,
                )
                for i in range(len(updated_ac)):
                    prev_evidence = _evidence_text(updated_ac[i].get("evidence"))
                    updated_ac[i] = {
                        "text": updated_ac[i]["text"],
                        "verdict": VERDICT_PARTIAL,
                        "evidence": (
                            (f"{prev_evidence} " if prev_evidence else "")
                            + "Phase 2 deep analysis did not return parseable "
                            "results (model output could not be parsed — raw "
                            "output logged). Phase: Phase 2 deep analysis."
                        ),
                    }
            else:
                reviewed = {
                    item["index"]: item
                    for item in batch
                    if isinstance(item, dict) and "index" in item
                }
                for i in range(len(updated_ac)):
                    item = reviewed.get(i, {})
                    deep_verdict = _normalize_verdict(item.get("verdict", ""))
                    deep_evidence = _evidence_text(item.get("evidence"))
                    if deep_verdict:
                        # Final verdict = Phase 1 passes AND Phase 2 confirms
                        initial = updated_ac[i]["verdict"]
                        if initial == VERDICT_MET and deep_verdict == VERDICT_MET:
                            updated_ac[i] = {
                                "text": updated_ac[i]["text"],
                                "verdict": VERDICT_MET,
                                "evidence": deep_evidence or updated_ac[i].get("evidence", ""),
                            }
                        elif initial == VERDICT_MET and deep_verdict != VERDICT_MET:
                            # Phase 1 said met, Phase 2 disagrees → downgrade
                            updated_ac[i] = {
                                "text": updated_ac[i]["text"],
                                "verdict": deep_verdict,
                                "evidence": f"Phase 1: {updated_ac[i].get('evidence', '')}; Phase 2 deep analysis: {deep_evidence}",
                            }
                        else:
                            # Use Phase 2 verdict (deep override for initial non-met)
                            updated_ac[i] = {
                                "text": updated_ac[i]["text"],
                                "verdict": deep_verdict,
                                "evidence": deep_evidence or updated_ac[i].get("evidence", ""),
                            }

    else:
        # Parent Phase 2 already completed in a prior parent-only call
        # (SA-0MSKB6VJA005N43F). Only the child deep calls below run.
        updated_ac = list(ac_results)
    # Also run deep analysis on active children
    child_timeout_occurred = False

    # In-main-slot mode runs children sequentially on the single main slot
    # (one /compact per child in order); the separate-process path retains
    # the slot-aware parallel ceiling (SA-0MT2XRGEU0009QRE AC2).
    parallelism = 1 if child_in_main_slot else _resolve_child_concurrency()

    def _merge_result(result: tuple[int, dict, bool]) -> None:
        nonlocal child_timeout_occurred
        ci, updated, timed_out = result
        updated_children[ci] = updated
        if timed_out:
            child_timeout_occurred = True

    if pending and parallelism > 1 and len(pending) > 1:
        # Bounded-concurrency parallel execution of independent child calls.
        # The parent deep-analysis call above already ran first; children are
        # independent of each other so they may run concurrently up to the cap.
        # A failure in one child must not prevent the others from completing,
        # so each worker is exception-safe (_deep_analyze_child never raises).
        with ThreadPoolExecutor(max_workers=parallelism) as executor:
            futures = [
                executor.submit(
                    _deep_analyze_child, ci, child, resolved_model, pi_bin,
                    debug_log, timeout, runner,
                    ac_fallback_used=ac_fallback_used,
                    green_run_block=green_run_block,
                    max_citations_per_ac=max_citations_per_ac,
                    child_in_main_slot=child_in_main_slot,
                )
                for ci, child in pending
            ]
            for future in futures:
                try:
                    _merge_result(future.result())
                except Exception as exc:  # noqa: BLE001 -- isolation: one bad child must not fail the audit
                    print(
                        f"Warning: Child deep analysis worker failed: {exc}",
                        file=sys.stderr,
                    )
    else:
        # Sequential fallback: parallelism=1, a single pending child, or an
        # executor failure path — preserves the historical call order.
        for ci, child in pending:
            _merge_result(_deep_analyze_child(
                ci, child, resolved_model, pi_bin, debug_log, timeout, runner,
                ac_fallback_used=ac_fallback_used,
                green_run_block=green_run_block,
                max_citations_per_ac=max_citations_per_ac,
                child_in_main_slot=child_in_main_slot,
            ))

    return updated_ac, updated_children, not (
        child_timeout_occurred or parent_parse_failed
    )


def _reask_verdict_array_once(
    issue: dict,
    ac_results: list[dict],
    resolved_model: str,
    pi_bin: str = "pi",
    debug_log: str | None = None,
    timeout: int | None = None,
) -> list[dict] | None:
    """Bounded re-ask (≤1 additional model call) to re-emit the verdict array.

    Triggered only when the final persistence step rejected the assembled
    report's verdict content (malformed JSON, SA-0MSF3RXUB000NLOI). Re-asks
    the model exactly ONCE to re-emit the acceptance-criteria verdicts as a
    single valid JSON array. Never re-runs the full audit pipeline.

    Returns the repaired ``ac_results`` (verdict/evidence refreshed per
    index, ``text`` preserved) on success, or None when the single re-ask
    fails (RuntimeError, timeout, provider error, or unparseable output) —
    the caller then keeps the fallback-persisted report.
    """
    if not ac_results:
        return None
    current = json.dumps([
        {
            "index": i,
            "text": r.get("text", ""),
            "verdict": r.get("verdict", "unmet"),
            "evidence": _evidence_text(r.get("evidence"))[:200],
        }
        for i, r in enumerate(ac_results)
    ])
    prompt = (
        "[READ-ONLY AUDIT] [VERDICT RE-EMIT] Do NOT close, modify, create, "
        "or delete any work items. Do NOT execute any wl, git, or other "
        "state-modifying commands. Return ONLY a single valid JSON array.\n\n"
        "The acceptance-criteria verdict array from a previous audit pass was "
        "rejected as malformed JSON during persistence. Re-emit the verdicts "
        "for the criteria below as ONE valid JSON array. Each element MUST "
        "have keys 'index' (integer), 'verdict' (one of met, unmet, partial, "
        "adjusted) and 'evidence' (a one-line note with file:line reference). "
        "Preserve the original verdicts unless the evidence strongly "
        "indicates a correction.\n\n"
        f"Criteria: {current}"
    )
    try:
        result = _call_pi_and_maybe_log(
            issue.get("id", ""), "verdict_reask", prompt,
            model=resolved_model, pi_bin=pi_bin, debug_log=debug_log,
            timeout=timeout,
            json_expected=True,
            priority=_resolve_audit_priority(issue),
        )
    except RuntimeError:
        return None

    if result.get("_timeout") or result.get("_provider_error"):
        return None

    raw = (
        result.get("extracted_text", "")
        or result.get("evidence", "")
        or result.get("text", "")
    )
    batch = _extract_json_array(raw)
    if batch is None:
        try:
            batch = json.loads(raw)
        except json.JSONDecodeError:
            return None
    if not isinstance(batch, list) or not batch:
        return None
    if not any(isinstance(item, dict) and "index" in item for item in batch):
        return None

    reviewed = {
        item["index"]: item
        for item in batch
        if isinstance(item, dict) and "index" in item
    }
    repaired: list[dict] = []
    for i, r in enumerate(ac_results):
        item = reviewed.get(i, {})
        repaired.append({
            "text": r.get("text", ""),
            "verdict": _normalize_verdict(
                item.get("verdict", r.get("verdict", "unmet"))
            ),
            "evidence": _evidence_text(item.get("evidence", r.get("evidence", ""))),
        })
    return repaired


def _format_script_failure(script_name: str, exc: Exception) -> dict:
    """Map a script execution exception to a structured failure record.

    Shared by ``cmd_issue`` and ``cmd_project`` (SA-0MSL1Z67Z001ZO87): each
    command keeps a tiny first-failure-only wrapper, but the reason mapping
    lives in exactly one place. Maps ``TimeoutExpired`` to a readable
    timeout reason and ``FileNotFoundError`` to the missing filename; other
    exceptions keep their str() as the reason.
    """
    reason = str(exc)
    if isinstance(exc, subprocess.TimeoutExpired):
        reason = f"Timeout after {exc.timeout}s"
    elif isinstance(exc, FileNotFoundError):
        reason = f"File not found: {exc.filename}"
    return {
        "script_name": script_name,
        "reason": reason,
        "stderr": str(exc),
    }


@dataclass
class _AuditContext:
    """Mutable state shared across the decomposed cmd_issue phases.

    Immutable inputs are set at construction; the phase functions
    (SA-0MSL1ZB5J005ENLI) read them via local aliases and write results
    back into the fields below so the next phase (and the terminal
    lifecycle) sees them. ``record_script_failure`` replaces the former
    nonlocal ``_record_script_failure`` closure (first failure wins).
    """

    issue_id: str
    persist: bool
    timeout: int | None
    parent_timeout: int | None
    pi_bin: str
    model: str | None
    model_source: str
    runner: Runner
    json_mode: bool
    debug_log: str | None
    force: bool
    worklog_dir: str | None
    batch_phase2: bool
    green_run: str | None
    audit_children: bool
    max_child_audits: int | None
    run_tests: bool
    no_execute: bool = False
    # Ship-automation marker (SA-0MW92TODX00064XQ): when True this run is a
    # release-gate verification re-audit, NOT an independent review, so
    # ``_resolve_producer_review_decision`` resolves ``untouched`` for a
    # passing top-level 'Yes' of unchanged work only. A failing 'No' and a
    # 'Yes' whose audited content changed since the last producer review
    # fall through to the independent-audit branches (SA-0MWJ8WGQD0073MG1
    # AC1/AC2/AC3), so the marker never swallows either signal. The
    # ``--needs-producer-review`` flag is only ever written, never cleared.
    # Set from the ``--ship-triggered`` CLI flag by the ``issue`` command;
    # only ship-automated invocations set it.
    ship_triggered: bool = False
    # Audit test-failure mode (SA-0MW0JJ36Z000AF57). ``strict`` is resolved once
    # in cmd_issue from --strict/--no-strict > AUDIT_STRICT > permissive default;
    # ``strict_source`` records how it was resolved for the persisted report.
    strict: bool = False
    strict_source: str = "default"
    # Red-suite evaluation + rendered report section (set on the F3 / merge-gate
    # paths when the suite is red; None/"" for a green run).
    test_failure_evaluation: dict | None = None
    test_failure_mode_section: str = ""
    max_citations_per_ac: int | None = None
    child_in_main_slot: bool = False
    """Resolved from env var / CLI flag / default true by cmd_issue
    (SA-0MT2XRGEU0009QRE). True → child Phase-1 AC screens and Phase-2
    child deep analysis run in the main LLM slot (no pi subprocess per
    child; /compact after each child audit). False → the unchanged
    separate-process path.
    """
    phase1_model: str | None = None
    snapshot_exempt_children: set[str] = field(default_factory=set)
    """Child IDs that were exempt (in_review/done) at audit start.

    Used by the child-exemption snapshot / no-side-effect-demotion
    contract (SA-0MUJAPC680078396).  The parent's closure decision
    evaluates against the *pre-audit* stage of these children, so a
    cascade-triggered child re-audit that demotes an exempt child does
    not retroactively block the parent.  The child-side lifecycle also
    suppresses demotion when the cascade flag is set (see
    _apply_terminal_lifecycle).
    """

    # Phase checkpoint store (SA-0MT6EZUS9004FJ9T): bound by cmd_issue after
    # the launch-context gate; read by _phase1_parent_screening and
    # _phase_children to skip completed phases on a resumed run. None when
    # checkpointing is disabled (--no-checkpoint, unresolvable HEAD, or a
    # store failure) — behavior is then byte-identical to a pre-change run.
    checkpoint: CheckpointStore | None = None
    # Resolved checkpoint directory (set by _open_checkpoint_store); used to
    # persist the resumable in-main-slot pending-screens signal
    # (SA-0MU32TE120012T49). None when checkpointing is disabled.
    checkpoint_dir: str | None = None
    # Explicit checkpoint directory / disable flag threaded from cmd_issue so
    # the FRESHNESS gate (_phase_gate — which runs before
    # ``_open_checkpoint_store`` resolves ``checkpoint_dir``) can read the
    # resumable pending-screens signal with the same directory resolution as
    # the checkpoint store itself (SA-0MW2J7NGP006CIEG AC3).
    explicit_checkpoint_dir: str | None = None
    no_checkpoint: bool = False

    # Resolved / gate-phase state (set by _phase_gate)
    owning_root: str | None = None
    code_root: str = ""
    """Explicit code-repository root (``--code-root`` / ``AUDIT_CODE_ROOT``).

    Empty when the audit uses the owning project's repository. When set, the
    F3 execution worktree is hosted on it instead of the worklog owner — a
    worktree of the code repository belongs inside that repository
    (SA-0MWO59J9T002IQ63; LP-0MVZ6R5H8007NYLR).
    """
    per_audit_project_root: str = ""
    """Per-audit target project root (SA-0MULGDABC001T11L).

    Resolved once in ``_phase_gate``: the worklog-derived owning root by
    default, or the launch cwd's ``TARGET_PROJECT_ROOT`` when the launch is
    the same git repository (an owning-project or worktree checkout). The
    residual ``TARGET_PROJECT_ROOT`` consumers (code-quality scan, remediation
    loop, ``_repo_index`` fallback, debug-log dir slug, and the F3
    suite-execution cwd) read it so a foreign-cwd launch still targets the
    audited project. Empty when ``_phase_gate`` has not run; the module-level
    ``TARGET_PROJECT_ROOT`` remains the cwd-derived fallback.
    """

    @property
    def per_audit_root(self) -> Path:
        """Per-audit target root as a ``Path`` (cwd fallback when unset)."""
        return (
            Path(self.per_audit_project_root)
            if self.per_audit_project_root else TARGET_PROJECT_ROOT
        )

    execution_worktree: str = ""
    """Fresh detached origin/dev worktree used for execution-dependent work
    (SA-0MW4ZRLSI005PHL6 AC1).

    Created by ``_phase_gate`` before F3 suite execution and removed by
    ``cmd_issue``'s finally block. Empty when the worktree could not be
    created (fail-open: execution falls back to ``per_audit_project_root``).
    The F3 full-suite gate and the Phase 1/2 file-scope manifest resolve
    against it so an un-pushed in-flight commit parked on the launch checkout
    can never contaminate an audit.
    """

    execution_worktree_invalid: bool = False
    """Whether the created execution worktree failed pre-flight validation
    (SA-0MWZAU93A0076S3D).

    ``execution_worktree`` is still retained (so teardown removes the broken
    tree), but ``execution_root`` falls back to ``per_audit_root`` and F3
    suite execution is skipped — the audit fails open to a partial verdict
    with the diagnostic recorded in the merge-gate evidence.
    """

    @property
    def execution_root(self) -> Path:
        """Execution base: the fresh origin/dev worktree when available and
        valid, else the per-audit target root (fail-open)."""
        if self.execution_worktree and not self.execution_worktree_invalid:
            return Path(self.execution_worktree)
        return self.per_audit_root

    resolved_model: str = DEFAULT_MODEL
    resolved_phase1_model: str = DEFAULT_MODEL
    green_run_block: str | None = None
    green_run_sha: str | None = None
    auto_green_run_sha: str | None = None
    test_skill_run_sha: str | None = None
    herdr_green_run_sha: str | None = None
    original_status: str = "open"
    original_stage: str = ""
    wi: dict | None = None
    prior_audit: dict | None = None
    """Pre-audit stored audit record for the producer-review rule
    (SA-0MVR9B1UH002BUST, Option B+).

    Normalised by ``_summarise_prior_audit`` to ``{readyToClose,
    fingerprint, fingerprint_schema, auditedAt, currentFingerprint}``;
    ``None`` when there is no
    prior audit or it could not be read (the review predicate then fails
    safe and flags the item).
    """
    producer_review: dict | None = None
    """Producer-review flag decision for this run (resolved once before
    persistence so the persisted report can record it and the terminal
    lifecycle applies the same rule). See
    ``_resolve_producer_review_decision``."""
    script_failure: dict | None = None

    # Pipeline state
    work_item: dict = field(default_factory=dict)
    children: list = field(default_factory=list)
    description: str = ""
    comments: list = field(default_factory=list)
    """Top-level ``comments`` from the ``wl show --json`` payload. ``wl show``
    returns comments beside ``workItem`` (not nested under it), so the fetch
    phase binds them explicitly for the merge gate's evidence resolution
    (SA-0MTQAF62U0085BEV)."""
    acs: list = field(default_factory=list)
    ac_rows: list = field(default_factory=list)
    """Structured acceptance-criteria rows (``text``, ``status``,
    ``original_text``, ``justification``, ``source``) read table-first via
    ``_read_acs_rows`` (SA-0MWY747SX001YBR6). ``acs`` stays the ordered list
    of criterion texts used by prompts; ``ac_rows`` supplies the advisory
    per-criterion status that the report reconciles."""
    raw_ac_rows: list = field(default_factory=list)
    """The audit's ONE prefetched raw AC-row read (id/position-preserving,
    exactly what ``shared.tree_coverage.fetch_acceptance_criteria`` returns),
    threaded via ``acceptance_criteria=`` into every schema-3 fingerprint
    computation so one audit performs one ``wl ac show`` per row requirement
    instead of one per fingerprint call site (SA-0MX1UQUII001SXTX). Empty on
    a prefetch failure — the fingerprint then fails open to ``None``."""
    content_fingerprint: str | None = None
    cq_findings: list = field(default_factory=list)
    cq_fixes_applied: int = 0
    cq_skipped_reason: str | None = None
    fp_screen_results: list = field(default_factory=list)
    remediation_results: dict = field(default_factory=dict)
    audit_waivers: list = field(default_factory=list)
    """Producer-accepted false positives for this item (AC3,
    SA-0MVZNECSD005XB42).

    Collected from the item's ``AUDIT-FP-WAIVER:`` comment markers (see
    ``_collect_audit_waivers``); a waived finding is excluded from chore
    creation and from blocking checks.
    """
    ac_results: list = field(default_factory=list)
    child_results: list = field(default_factory=list)
    ac_fallback_used: threading.Event = field(default_factory=threading.Event)
    phase2_completed: bool = False
    phase2_skip_note: str | None = None
    child_persist_results: list = field(default_factory=list)
    audit_verdict: str | None = None
    audit_completed: bool = False

    # Abort-recovery state file path (SA-0MTRH8C5O005URGR).
    # Set by ``_phase_gate`` when the pre-audit state is written before
    # the ``in_progress`` claim; cleared by ``cmd_issue``'s finally block
    # (or by the signal handler on abort).
    abort_state_path: str | None = None
    abort_deactivate: Callable[[], None] | None = None
    """Deactivation callable for the SIGTERM/SIGINT handlers registered by
    ``_phase_gate``.  Invoked by ``cmd_issue``'s finally block once the
    terminal lifecycle has been applied, so a late signal cannot undo a
    legitimate terminal transition (SA-0MTRH8C5O005URGR)."""

    # Merge gate state (SA-0MT456M27001LRTL — Phase 1 merge gate)
    merge_gate_merged: bool = False
    """True when the merge gate confirmed (or integrated) the item into dev."""
    merge_gate_evidence: str = ""
    """Human-readable evidence of the merge gate result."""
    merge_gate_blocker: str = ""
    """Non-empty when the merge gate blocked (integration failed)."""
    merge_gate_stale: bool = False
    """True when the merge gate confirmed the item in origin/dev but the
    local audit base (HEAD) does NOT contain the delivered work — auditing
    would run against a stale tree and produce a misleading verdict
    (SA-0MT9EK1UU000DT1R)."""
    merge_gate_stale_reason: str = ""
    """Human-readable reason for a stale audit base (missing delivered
    commits, resolved HEAD, remediation)."""
    merge_gate_pushed_sha: str = ""
    """The exact commit sha the merge gate pushed to origin/dev during
    integration. Cherry-pick integration creates NEW shas; captured so the
    stale-audit-base guard can verify the delivered commit against local
    HEAD."""

    def record_script_failure(self, script_name: str, exc: Exception) -> None:
        """Record a script execution failure (first failure wins)."""
        if self.script_failure is not None:
            return
        self.script_failure = _format_script_failure(script_name, exc)


def _commit_object_exists(ctx: _AuditContext, sha: str) -> bool:
    """True when *sha* resolves to a commit object in the owning repo.

    Foreign hex cited in prose (upstream pins, URL fragments, decimal
    fractions) is not an object in the owning repo. Treating it as a
    cherry-pick candidate produced ``fatal: bad object`` and a spurious
    merge-gate block (SA-0MTQAF62U0085BEV AC2). Git errors fail open (the
    sha is kept) so a transient git failure never silently drops a real
    candidate.
    """
    try:
        proc = ctx.runner(
            ["git", "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"]
        )
    except Exception:  # noqa: BLE001 -- fail open; never drop on error
        return True
    return getattr(proc, "returncode", 1) == 0


def _bind_fetched_item(ctx: _AuditContext, data: dict) -> None:
    """Bind a ``wl show --children --json`` payload onto *ctx*.

    ``wl show --json`` returns ``comments`` at the TOP level of the payload
    (beside ``workItem``), not nested under ``workItem``; binding it
    explicitly keeps the merge gate's comment-referenced evidence reachable
    (SA-0MTQAF62U0085BEV AC1/AC4). The binding lives in the audit runner
    only — ``wl show`` clients are unaffected (AC4).
    """
    payload = data or {}
    work_item = payload.get("workItem", {}) or {}
    ctx.work_item = work_item
    ctx.children = payload.get("children", []) or []
    ctx.description = work_item.get("description", "") or ""
    ctx.comments = payload.get("comments", []) or []


def _capture_exempt_children_snapshot(ctx: _AuditContext) -> None:
    """Capture which children were exempt at audit start (SA-0MUJAPC680078396).

    Children whose ``stage`` is ``in_review`` or whose ``status`` is
    ``completed`` and ``stage`` is ``done`` are exempt from blocking the
    parent's closure.  This snapshot is captured BEFORE any child
    re-audits run, so the parent's closure decision uses the *pre-audit*
    stage of these children.

    The snapshot is stored in ``ctx.snapshot_exempt_children`` as a set
    of child IDs for efficient lookup.
    """
    snapshot: set[str] = set()
    for child in ctx.children:
        child_id = child.get("id", "")
        child_stage = child.get("stage", "")
        child_status = child.get("status", "")
        if child_stage == "in_review" or (
            child_status == "completed" and child_stage == "done"
        ):
            snapshot.add(child_id)
    ctx.snapshot_exempt_children = snapshot


def _resolve_item_integration_evidence(ctx: _AuditContext) -> tuple[list[str], str]:
    """Resolve the work item's integration evidence (generic; never hardcoded).

    Returns ``(commits, branch)`` where *commits* is the list of candidate
    commit shas referenced by the item (description / comments / a gate item
    recorded one level up, plus any feature worktree HEADs) and *branch* is
    the matching feature branch name (``wl-<id>-*``) or ``""`` when no
    feature branch exists. Resolution derives from the item — never a
    hardcoded commit or repo (SA-0MT456M27001LRTL AC1).

    Evidence sources:
    1. Feature worktree branches in the owning repo matching
       ``wl-<id>-*`` / ``wl-<id>-<slug>`` (the implement-skill convention;
       worktrees live under ``<owning>/.worklog/worktrees/`` but the branch
       name is resolvable from the repo).
    2. Commit shas referenced in the item's description and comments
       (full 40-hex or short 7+ hex shas).
    3. If the item references a gate item recorded one level up (a generic
       gate work item whose description names ``<id>``), that gate's
       description is scanned for commit shas too.
    """
    issue_id = ctx.issue_id
    owning_root = Path(ctx.owning_root) if ctx.owning_root else None
    commits: list[str] = []
    seen: set[str] = set()
    branch = ""

    def _add_sha(candidate: str) -> None:
        m = re.fullmatch(r"[0-9a-f]{7,40}", candidate.strip().lower())
        if m and candidate.strip() not in seen:
            seen.add(candidate.strip())
            commits.append(candidate.strip().lower())

    # 1. Feature branch via repo refs (wl-<id>-*) in the owning repo.
    #    Parsing is defensive: only ref names that match the implement-skill
    #    convention (``wl-<issue_id>-...``) and full hex-sha object names are
    #    accepted — mocked/garbage git output (e.g. ``{"success": ...}``)
    #    is never treated as a branch or commit. Commands are PLAIN git
    #    invocations: the cwd-aware runner (already wrapped in
    #    ``_phase_gate``) injects ``git -C <owning_root>`` only when the
    #    launch cwd differs from the owning repo (SA-0MSLLGDW00098UCC) —
    #    owning-root launches stay byte-identical.
    if owning_root is not None:
        try:
            proc = ctx.runner([
                "git", "for-each-ref",
                "--format=%(refname:short) %(objectname)",
                f"refs/heads/wl-{issue_id}-*",
            ])
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    parts = line.strip().split(" ", 1)
                    if len(parts) != 2:
                        continue
                    ref_name, obj_name = parts[0], parts[1].strip()
                    if ref_name.startswith(f"wl-{issue_id}-") and re.fullmatch(
                        r"[0-9a-f]{40}", obj_name.lower()
                    ):
                        branch = branch or ref_name
                        _add_sha(obj_name)
        except Exception as exc:  # noqa: BLE001 -- best-effort; never fail the gate on ref resolution
            print(
                f"Merge gate: ref resolution for {issue_id} failed — "
                f"git for-each-ref error: {exc}",
                file=sys.stderr,
            )

    # 2. Commits referenced in the item's description + comments. The
    #    work item is already fetched (``_phase_fetch_and_cq`` runs the
    #    merge gate after the fetch, before any Phase 1 screening), so no
    #    extra ``wl show`` is issued here.
    desc = ctx.description or ""
    for m in _COMMIT_SHA_RE.finditer(desc):
        _add_sha(m.group(0))
    # ``wl show --json`` returns comments at the TOP level of the payload, not
    # under ``workItem``; prefer the explicitly-bound ``ctx.comments``,
    # falling back to a work-item-nested list for callers that pass one
    # (SA-0MTQAF62U0085BEV AC1).
    comment_list = ctx.comments or (ctx.work_item.get("comments", []) or [])
    for comment in comment_list:
        text = comment.get("comment", "") or ""
        for m in _COMMIT_SHA_RE.finditer(text):
            _add_sha(m.group(0))

    # Drop hex tokens that are not commit objects in the owning repo
    # (upstream pins, URL fragments, decimal fractions): cherry-picking them
    # fails with ``fatal: bad object`` and blocks the gate spuriously
    # (SA-0MTQAF62U0085BEV AC2). Fail-open when the owning repo is unknown —
    # integration is not attempted in that case anyway.
    if owning_root is not None and commits:
        commits = [c for c in commits if _commit_object_exists(ctx, c)]

    return commits, branch


def _verify_merged_in_dev(ctx: _AuditContext,
                          commits: list[str],
                          branch: str) -> tuple[bool, str, bool]:
    """Verify whether the item's work is merged into the owning repo's origin/dev.

    Performs ``git merge-base --is-ancestor <commit> origin/dev`` for each
    candidate commit (or confirms the feature branch is contained in dev).
    Returns ``(merged, evidence, baseline_ok)`` where *baseline_ok* is False
    when neither ``origin/dev`` nor a local ``dev`` branch exists in the
    owning repo (no dev baseline to be missing from — the caller treats that
    as non-blocking, never an integration trigger). Any commit verified as
    an ancestor of origin/dev makes the item merged; the full command +
    result are recorded as audit evidence (SA-0MT456M27001LRTL AC1).

    Commands are PLAIN git invocations: the cwd-aware runner (wrapped in
    ``_phase_gate``) injects ``git -C <owning_root>`` only when the launch
    cwd differs from the owning repo (SA-0MSLLGDW00098UCC) — owning-root
    launches stay byte-identical (no -C injection).

    Never raises: git failures are recorded in the evidence string, never
    propagated (the caller decides how to proceed — a failure to VERIFY is
    not necessarily a failure to INTEGRATE, but push-back stays local).
    """
    owning_root = Path(ctx.owning_root) if ctx.owning_root else None
    if owning_root is None:
        return False, "Merge gate: owning repo undeterminable — cannot verify merged state.", False

    evidence_lines: list[str] = []
    candidates: list[tuple[str, str]] = [("branch", branch)] if branch else []
    candidates += [("commit", c) for c in commits]
    if not candidates:
        return False, (
            "Merge gate: no commits/branch resolved for the item — cannot "
            "verify merged state; treating as not verified."
        ), False

    # Ensure origin/dev is available locally (fail-open: fetch may be
    # unavailable in read-only contexts — the ancestor check then fails
    # closed against the local ref).
    try:
        proc = ctx.runner(["git", "fetch", "origin", "dev"])
        if proc.returncode != 0:
            evidence_lines.append(
                f"git fetch origin dev failed (rc={proc.returncode}) — "
                "checking against local origin/dev ref."
            )
    except Exception as exc:  # noqa: BLE001
        evidence_lines.append(f"git fetch origin dev error: {exc} — using local origin/dev.")

    # Baseline check: a repo with NO dev ref at all (no origin/dev, no
    # local dev) has no integration target — the gate records the fact and
    # treats it as non-blocking rather than fabricating an integration
    # trigger (the owning repo may never have been pushed to dev).
    baseline_ok = False
    for ref in ("origin/dev", "dev"):
        try:
            proc = ctx.runner(["git", "rev-parse", "--verify", "--quiet", ref])
            if proc.returncode == 0:
                baseline_ok = True
                break
        except Exception:  # noqa: S112, BLE001 -- best-effort; swallow to stay fail-open
            continue
    if not baseline_ok:
        evidence_lines.append(
            "No dev baseline: neither origin/dev nor a local dev branch "
            "exists in the owning repo — cannot verify merge status; "
            "treating as non-blocking (no dev target to be missing from)."
        )
        return False, "\n".join(evidence_lines), False

    for kind, candidate in candidates:
        check = ["git", "merge-base", "--is-ancestor",
                 candidate, "origin/dev"]
        label = (
            f"feature branch {candidate} contained in origin/dev"
            if kind == "branch"
            else f"commit {candidate} ancestor of origin/dev"
        )
        try:
            proc = ctx.runner(check)
            result = "yes" if proc.returncode == 0 else "no"
            evidence_lines.append(
                f"git merge-base --is-ancestor {candidate} origin/dev -> {result} "
                f"({label}; rc={proc.returncode})"
            )
            if result == "yes":
                return True, "\n".join(evidence_lines), True
        except Exception as exc:  # noqa: BLE001 -- record and continue
            evidence_lines.append(
                f"merge-base check for {candidate} failed: {exc}"
            )
    return False, "\n".join(evidence_lines), True


def _integrate_into_dev(ctx: _AuditContext,
                        commits: list[str],
                        branch: str) -> tuple[bool, str]:
    """Integrate the item's commits into the owning repo's dev (never main).

    Strategy (deterministic, order matters):
    1. Fresh worktree at ``origin/dev`` HEAD (isolation; never the main
       checkout).
    2. Integrate the commits: if a feature branch exists and is not empty,
       replay it onto origin/dev (merge --no-ff of the branch). Otherwise
       cherry-pick each candidate commit (or the amalgamated diff).
    3. Build the project (matching the implement skill's build step;
       skipped when the repo has no ``scripts.build`` entry —
       SA-0MT9607Q5009JA2V), run the project test suite (via the test
       skill's runner), then push ``HEAD:refs/heads/dev``.

    Returns ``(ok, evidence)``. On any failure the audit does NOT proceed
    past Phase 1 (the caller emits "Ready to close: No").
    """
    owning_root = Path(ctx.owning_root) if ctx.owning_root else None
    if owning_root is None:
        return False, "Integration failed: owning repo undeterminable."

    evidence: list[str] = []
    worktree_path = owning_root / ".worklog" / "worktrees" / f"audit-merge-{ctx.issue_id}"
    try:
        # Fresh worktree from origin/dev (isolation; deterministic base).
        # Repo-level commands are PLAIN git (the cwd-aware runner resolves
        # them against the owning repo); worktree-scoped commands carry
        # explicit ``-C <worktree_path>`` (absolute) so they operate on the
        # integration worktree regardless of launch cwd.
        proc = ctx.runner(["git", "fetch", "origin", "dev"])
        evidence.append(f"git fetch origin dev -> rc={proc.returncode}")
        if proc.returncode != 0:
            return False, "\n".join(evidence) + "\nIntegration failed: could not fetch origin/dev."

        proc = ctx.runner(["git", "rev-parse", "--verify", "origin/dev"])
        if proc.returncode != 0 or not proc.stdout.strip():
            return False, "\n".join(evidence) + "\nIntegration failed: origin/dev unresolvable."
        dev_sha = proc.stdout.strip()
        evidence.append(f"origin/dev resolved to {dev_sha}")

        if worktree_path.exists():
            ctx.runner(["git", "worktree", "remove", "--force", str(worktree_path)])
        try:
            proc = ctx.runner(["git", "worktree", "add", "--detach", str(worktree_path), dev_sha])
        except Exception as exc:  # noqa: BLE001
            evidence.append(f"worktree add failed: {exc}")
            return False, "\n".join(evidence) + "\nIntegration failed: could not create worktree."
        if proc.returncode != 0:
            evidence.append(f"worktree add rc={proc.returncode}: {proc.stderr.strip()}")
            return False, "\n".join(evidence) + "\nIntegration failed: could not create worktree."
        evidence.append(f"worktree created at {worktree_path} (detached at {dev_sha})")

        # Integrate the item's commits onto dev.
        sources: list[str] = []
        if branch:
            sources.append(branch)
        sources += commits
        if not sources:
            return False, "\n".join(evidence) + "\nIntegration failed: no commits/branch to integrate."
        if branch:
            proc = ctx.runner(["git", "-C", str(worktree_path),
                               "merge", "--no-ff", "--no-edit", branch])
            evidence.append(f"git merge --no-ff {branch} -> rc={proc.returncode}")
            if proc.returncode != 0:
                evidence.append(proc.stderr.strip())
                return False, "\n".join(evidence) + "\nIntegration failed: merge conflicts/unresolvable."
        else:
            # Cherry-pick only the candidates NOT already merged into dev: a
            # description-referenced commit may already be an ancestor of
            # origin/dev (e.g. another item's commit cited as context) —
            # cherry-picking it would recreate/reject it. Skipping merged
            # commits keeps the integration minimal and deterministic
            # (SA-0MT456M27001LRTL AC1/AC2).
            for commit in commits:
                merged_proc = ctx.runner(["git", "-C", str(worktree_path),
                                          "merge-base", "--is-ancestor",
                                          commit, "origin/dev"])
                if merged_proc.returncode == 0:
                    evidence.append(f"commit {commit} already in origin/dev — skipped")
                    continue
                proc = ctx.runner(["git", "-C", str(worktree_path),
                                   "cherry-pick", commit])
                evidence.append(f"git cherry-pick {commit} -> rc={proc.returncode}")
                if proc.returncode != 0:
                    evidence.append(proc.stderr.strip())
                    return False, "\n".join(evidence) + "\nIntegration failed: cherry-pick conflicts."

        # Populate tracked submodules BEFORE the node_modules symlink and the
        # build (ordering hazard SA-0MVTOR53E003IIEQ; SA-0MW7Z6WRO00242Z3).
        # ``git worktree add`` never populates a tracked gitlink, so a repo
        # that vendors a submodule (e.g. tce-the-rising's ``core/``) would
        # build against an empty directory and fail — marking
        # execution-dependent ACs ``partial`` on a tree that is green in the
        # real, populated checkout. Fail-open: a repo without ``.gitmodules``
        # is unaffected and a failed init never aborts the audit.
        if _ensure_worktree_submodules(worktree_path):
            evidence.append("submodules initialised in integration worktree")
        else:
            evidence.append("submodule initialisation skipped/failed (best-effort)")
        # Same submodule dependency links as the execution worktree, so the
        # merge-gate suite cannot fail for the same materialisation reason
        # (RISE-0MX5MG7A7007FILH).
        evidence.extend(_link_submodule_node_modules(worktree_path, owning_root))

        # Build + test (build → test → commit order per AGENTS.md).
        # Root + vendored node_modules symlinks (implement-skill convention,
        # SA-0MSGS763C006SM1B; SA-0MWQZGZ83001RSO6): never npm-install inside
        # a worktree.
        evidence.extend(
            _provision_worktree_dependencies(worktree_path, owning_root)
        )
        # Conditional build: skip if no package.json or no build script
        # (docs-only repos, AC1/AC2).  Fail-open on malformed manifest.
        if _has_build_script(str(worktree_path)):
            build_cmd = ["npm", "run", "build"]
            try:
                proc = ctx.runner(["bash", "-lc", "cd " + str(worktree_path) + " && " + " ".join(build_cmd)])
            except Exception as exc:  # noqa: BLE001
                evidence.append(f"build error: {exc}")
                return False, "\n".join(evidence) + "\nIntegration failed: build error."
            if proc.returncode != 0:
                evidence.append(f"npm run build -> rc={proc.returncode}")
                evidence.append(proc.stderr[-2000:])
                return False, "\n".join(evidence) + "\nIntegration failed: build failed."
            evidence.append("npm run build -> rc=0")
        else:
            evidence.append("No build script (package.json missing or no scripts.build) — skipped")

        try:
            from test.scripts.run_tests import run_suite
        except ImportError:
            run_suite = None
        if run_suite is not None:
            suite_result = run_suite("all", cwd=worktree_path, use_cache=False)
            test_rc = suite_result.get("returncode", 1)
            evidence.append(f"project test suite ('all') -> rc={test_rc}")
            if not suite_result.get("success", False):
                # Test-failure mode (SA-0MW0JJ36Z000AF57): in permissive mode a
                # red integration suite is excused only when every failure is a
                # unit failure proven unrelated. The pre-integration origin/dev
                # sha is the baseline: a failure that reproduces there too is
                # pre-existing and unrelated. Strict mode keeps today's
                # fail-closed behaviour unchanged.
                suite_failures = suite_result.get("failures") or []
                try:
                    touched = _resolve_touched_files(
                        ctx.runner, ctx.issue_id, worklog_dir=ctx.worklog_dir,
                    )
                except Exception:  # noqa: BLE001 -- fail open to no mapping
                    touched = None
                evaluation = _evaluate_red_suite(
                    suite_failures,
                    strict=ctx.strict,
                    touched_files=touched,
                    key_files=_extract_key_files(ctx.description or ""),
                    project_root=str(worktree_path),
                    baseline_commit=dev_sha,
                )
                ctx.test_failure_evaluation = evaluation
                ctx.test_failure_mode_section = _format_test_failure_mode_section(
                    evaluation, strict=ctx.strict, source=ctx.strict_source,
                )
                if evaluation["outcome"] == "excused":
                    evidence.append(
                        "permissive mode: red integration suite excused — all "
                        "failures are unrelated unit failures (baseline "
                        f"{dev_sha[:10]}); excused: "
                        + ", ".join(evaluation.get("excused", []))
                    )
                else:
                    if ctx.strict:
                        evidence.append("strict mode: any failing test blocks "
                                        "integration")
                    return False, ("\n".join(evidence)
                                   + "\nIntegration failed: test suite failed.")
        else:
            # Fallback: run pytest/node suite commands if the test-skill
            # runner is unavailable; best-effort.
            proc = ctx.runner(["bash", "-lc", "cd " + str(worktree_path) + " && (pytest -q || true)"])
            evidence.append(f"fallback pytest -> rc={proc.returncode}")

        # Push the integrated HEAD to dev (never main).
        proc = ctx.runner(["git", "-C", str(worktree_path),
                           "push", "origin", "HEAD:refs/heads/dev"])
        evidence.append(f"git push origin HEAD:refs/heads/dev -> rc={proc.returncode}")
        if proc.returncode != 0:
            evidence.append(proc.stderr[-2000:])
            return False, "\n".join(evidence) + "\nIntegration failed: push to dev failed."

        pushed_sha = ""
        proc = ctx.runner(["git", "-C", str(worktree_path), "rev-parse", "HEAD"])
        if proc.returncode == 0:
            pushed_sha = proc.stdout.strip()
            evidence.append(f"integrated commit {pushed_sha} pushed to origin/dev")
        # Capture the pushed sha (cherry-pick integration creates NEW shas)
        # so the stale-audit-base guard can verify it against local HEAD
        # (SA-0MT9EK1UU000DT1R).
        ctx.merge_gate_pushed_sha = pushed_sha

        # Post-merge verification: the pushed commit must be an ancestor
        # of origin/dev (AC2).
        ok, verify_evidence, _baseline = _verify_merged_in_dev(ctx, [pushed_sha], "")
        evidence.append("Post-merge verification:\n" + verify_evidence)
        return ok, "\n".join(evidence)
    finally:
        try:
            ctx.runner(["git", "worktree", "remove", "--force", str(worktree_path)])
        except Exception:  # noqa: S110, BLE001 -- cleanup best-effort
            pass


# ---------------------------------------------------------------------------
# Fresh origin/dev execution worktree + ahead/divergent guard
# (SA-0MW4ZRLSI005PHL6 AC1/AC2)
# ---------------------------------------------------------------------------

#: Prefix of the fresh origin/dev execution worktree directory name. Kept
#: distinct from the merge gate's ``audit-merge-<id>`` worktree so the two
#: never collide.
_EXECUTION_WORKTREE_PREFIX = "audit-exec"

#: A value that looks like a git object name (short or full sha). Used to
#: reject a mocked/garbage runner output before treating it as a resolved
#: commit — a fake runner that answers unknown commands with a JSON success
#: blob must never be read as ``origin/dev`` or as ahead commits.
_SHA_LIKE_RE = re.compile(r"^[0-9a-f]{7,40}$")


def _looks_like_sha(value: str) -> bool:
    """True when *value* is a git object name (7–40 lowercase hex chars)."""
    return bool(_SHA_LIKE_RE.match((value or "").strip()))


def _ensure_worktree_submodules(worktree_path: Path) -> bool:
    """Initialise git submodules inside a fresh audit worktree.

    Shared by both audit worktrees: the F3 **execution** worktree
    (``audit-exec-<id>``, SA-0MW4ZRLSI005PHL6) and the merge-gate
    **integration** worktree (``audit-merge-<id>``, SA-0MW7Z6WRO00242Z3).
    Mirrors ``implement.py::_ensure_submodules`` (SA-0MSN52GGN002B0AZ): a
    ``git worktree add`` leaves a tracked gitlink's submodule directory
    empty, so a project whose build or suite imports a submodule (e.g.
    tce-the-rising's ``core/``) fails at startup — a false negative on a
    tree that builds green in the populated checkout. Run **before** the
    ``node_modules`` symlink (ordering hazard SA-0MVTOR53E003IIEQ).

    Best-effort: a failure never aborts the audit — the worktree is then
    no worse than the launch checkout. Returns ``True`` when submodules
    were initialised (or there are none).
    """
    if not (worktree_path / ".gitmodules").is_file():
        return True
    # Scrub repository-overriding env (the ``implement.py finish`` gate exports
    # a temporary ``GIT_INDEX_FILE`` for the suite it runs — SA-0MVWQ4FZ4003S0GE;
    # a leaked ``GIT_DIR``/``GIT_WORK_TREE``/``GIT_INDEX_FILE`` would redirect
    # the submodule update off this worktree).
    env = {
        k: v for k, v in os.environ.items()
        if not (k == "GIT_INDEX_FILE" or k in {
            "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR",
            "GIT_CONFIG", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
        })
    }
    try:
        # ``-c protocol.file.allow=always`` mirrors the merge-gate/fixture
        # convention (the fixture registers its local-path submodule with the
        # same flag): git >= 2.38 blocks the ``file`` transport by default
        # (``fatal: transport 'file' not allowed``), which would silently
        # fail *every* local-path submodule initialisation. Tracked remote
        # submodules are unaffected (https/file semantics are unchanged by
        # the flag).
        proc = subprocess.run(
            ["git", "-c", "protocol.file.allow=always",
             "submodule", "update", "--init", "--recursive"],
            cwd=str(worktree_path), capture_output=True, text=True,
            check=False, timeout=600, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


_SUBMODULE_PATH_RE = re.compile(r"^\s*path\s*=\s*(?P<value>.+?)\s*$")


def _declared_submodule_paths(worktree_path: Path) -> list[str]:
    """Repository-relative submodule paths declared by ``.gitmodules``.

    ``git worktree add`` leaves every tracked gitlink empty, so the paths are
    read from the checkout's own ``.gitmodules`` — the file git itself uses.
    A missing/unreadable file, or an entry that is absolute or escapes the
    repository, is ignored: the caller is best-effort and never raises.
    """
    try:
        text = (worktree_path / ".gitmodules").read_text(
            encoding="utf-8", errors="replace",
        )
    except OSError:
        return []
    paths: list[str] = []
    for line in text.splitlines():
        match = _SUBMODULE_PATH_RE.match(line)
        if not match:
            continue
        value = match.group("value").strip().strip('"')
        if not value or Path(value).is_absolute() or ".." in Path(value).parts:
            continue
        paths.append(value)
    return paths


def _link_submodule_node_modules(worktree_path: Path, host_root: Path) -> list[str]:
    """Link each checked-out submodule's ``node_modules`` from *host_root*.

    RISE-0MX5MG7A7007FILH: mirrors ``implement.py start``, which materialises
    the main checkout's *nested* dependency trees inside a linked worktree
    (``core/node_modules`` for tce-the-rising's ``core`` submodule). Without
    it, a checkout-relative rot-check — the expected-dirty declaration test
    asserting every ``ignoreDirtyPaths`` entry exists in *this* checkout —
    fails deterministically in an audit worktree even though the tree is
    green in a bootstrapped implement worktree. Triage then files a spurious
    ``test-failure`` child that blocks the audited item's closure.

    Ordered **after** :func:`_ensure_worktree_submodules`: a ``node_modules``
    symlink created inside a still-empty gitlink blocks
    ``git submodule update --init`` (SA-0MVTOR53E003IIEQ).

    A link is created only when **all** of these hold:

    - the host checkout materialises ``<host_root>/<path>/node_modules``;
    - the submodule is actually checked out in the worktree (its ``.git``
      entry exists) — never fabricate a directory the branch does not have;
    - the worktree has no entry at ``<worktree>/<path>/node_modules`` (never
      overwrite; a dangling symlink counts as an entry).

    Best-effort and fail-open: returns human-readable evidence lines and
    never raises, so the bootstrap can never abort an audit.
    """
    evidence: list[str] = []
    for rel_path in _declared_submodule_paths(worktree_path):
        submodule_dir = worktree_path / rel_path
        host_modules = host_root / rel_path / "node_modules"
        target = submodule_dir / "node_modules"
        if not (submodule_dir / ".git").exists():
            continue
        if not host_modules.exists():
            continue
        if os.path.lexists(target):
            continue
        try:
            target.symlink_to(host_modules, target_is_directory=True)
        except OSError as exc:
            evidence.append(
                f"submodule node_modules symlink failed for {rel_path}: {exc} "
                "(best-effort)"
            )
            continue
        evidence.append(
            "submodule node_modules symlinked into worktree: "
            f"{rel_path}/node_modules"
        )
    return evidence


def _provision_worktree_dependencies(
    worktree_path: Path, host_root: Path,
) -> list[str]:
    """Provision the root and vendored ``node_modules`` trees into a worktree.

    The audit's throwaway worktrees (F3 execution, merge-gate integration)
    are detached checkouts of ``origin/dev``: ``node_modules`` is gitignored,
    so a suite run there resolves no dependencies unless they are linked from
    the populated host checkout. This mirrors the implement-skill convention
    (SA-0MSGS763C006SM1B): the shared **root** ``node_modules`` plus every
    nested/vendored tree under ``.pi/packages/*/node_modules``
    (SA-0MWQZGZ83001RSO6). Without the vendored trees, a suite that exercises
    a vendored pi package fails with ``Cannot find package …`` inside the
    worktree while passing in the real checkout — a failure that then mints a
    spurious ``test-failure`` child on the audited item.

    Symlink-only and fail-open: never copies, installs, or invokes a package
    manager inside the worktree, and a per-candidate failure is logged and
    reported rather than raised.

    Args:
        worktree_path: Absolute path to the audit worktree.
        host_root: Absolute path to the populated host checkout.

    Returns:
        Human-readable evidence lines describing what was provisioned.
    """
    evidence: list[str] = []
    if (host_root / "node_modules").exists() \
            and not (worktree_path / "node_modules").exists():
        try:
            (worktree_path / "node_modules").symlink_to(
                host_root / "node_modules", target_is_directory=True
            )
            evidence.append("node_modules symlinked into worktree")
        except OSError as exc:
            evidence.append(
                f"node_modules symlink failed: {exc} (best-effort)"
            )

    created = _ensure_nested_node_modules_symlinks(
        str(worktree_path), str(host_root)
    )
    if created:
        evidence.append(
            f"vendored node_modules: {created} symlink(s) created"
        )
    return evidence


def _execution_worktree_host(code_root: str | Path | None,
                             owning_root: Path) -> Path:
    """Root that hosts the F3 execution worktree.

    The execution worktree is a worktree of the **code** repository, so a
    cross-repo audit (``--code-root`` / ``AUDIT_CODE_ROOT``) must host it under
    the code root's ``.worklog/worktrees`` — hosting it under the worklog owner
    puts it inside the *other* project's checkout, where any test that resolves
    the repository root or the worklog by walking up from its cwd resolves the
    wrong project and fails (SA-0MWO59J9T002IQ63). Without a code root the
    owning root is used, keeping same-repo behaviour byte-identical.
    """
    if code_root:
        return Path(code_root)
    return owning_root


def _create_execution_worktree(owning_root: Path, runner: Runner,
                               issue_id: str,
                               code_root: str | Path | None = None,
                               ) -> tuple[Path | None, str]:
    """Create a fresh detached worktree at the latest ``origin/dev``.

    AC1 (SA-0MW4ZRLSI005PHL6): the F3 full-suite gate must execute against
    the merged, checked-in dev state — never a stale/dirty launch checkout.
    Fetches ``origin/dev`` first (so the worktree is at the latest delivered
    tip), creates a detached worktree, initialises submodules *before*
    symlinking the shared ``node_modules`` (ordering hazard
    SA-0MVTOR53E003IIEQ; symlink convention SA-0MSGS763C006SM1B), and
    returns the worktree path.

    *code_root* (``--code-root`` / ``AUDIT_CODE_ROOT``) selects the **host
    root**: a cross-repo audit's worktree is a worktree of the code
    repository, so it is created under ``<code-root>/.worklog/worktrees``
    (and the shared ``node_modules`` symlink is taken from there) — hosting
    it inside the worklog owner made repo-root/worklog resolution inside the
    suite reach the wrong project (SA-0MWO59J9T002IQ63). Omitting it keeps
    the owning-root behaviour unchanged.

    Returns ``(worktree_path, evidence)``. ``worktree_path`` is ``None``
    when the worktree could not be created — callers fall back to the launch
    checkout (fail-open; an execution worktree is an improvement, never a
    new hard dependency).
    """
    evidence: list[str] = []
    # Host root for the worktree AND for the shared node_modules symlink: the
    # code repository for a cross-repo audit (SA-0MWO59J9T002IQ63).
    host_root = _execution_worktree_host(code_root, owning_root)
    try:
        proc = runner(["git", "fetch", "origin", "dev"])
        if proc.returncode != 0:
            return None, "git fetch origin dev failed; execution worktree unavailable"
        proc = runner(["git", "rev-parse", "--verify", "origin/dev"])
        if proc.returncode != 0 or not _looks_like_sha(proc.stdout):
            return None, "origin/dev unresolvable; execution worktree unavailable"
        dev_sha = proc.stdout.strip()
        worktree_path = (
            host_root / ".worklog" / "worktrees"
            / f"{_EXECUTION_WORKTREE_PREFIX}-{issue_id}"
        )
        if worktree_path.exists():
            runner(["git", "worktree", "remove", "--force", str(worktree_path)])
        proc = runner(["git", "worktree", "add", "--detach",
                       str(worktree_path), dev_sha])
        # A mocked/garbage runner can report rc=0 without creating the
        # worktree; require the directory AND its git file to exist before
        # treating the worktree as the execution base (fail-open otherwise).
        if proc.returncode != 0 or not worktree_path.exists() \
                or not (worktree_path / ".git").exists():
            return None, (
                "git worktree add at origin/dev failed "
                f"(rc={proc.returncode}); execution worktree unavailable"
            )
        evidence.append(
            f"execution worktree created at {worktree_path} "
            f"(detached at origin/dev {dev_sha[:10]})"
        )
        # Submodules BEFORE the node_modules symlink (SA-0MVTOR53E003IIEQ).
        if _ensure_worktree_submodules(worktree_path):
            evidence.append("submodules initialised in execution worktree")
        else:
            evidence.append("submodule initialisation skipped/failed (best-effort)")
        # Submodule dependency links (``core/node_modules``) BEFORE the root
        # node_modules symlink and after submodule init (ordering hazard
        # SA-0MVTOR53E003IIEQ): mirrors ``implement.py start`` so a
        # checkout-relative rot-check sees the same materialised paths it
        # sees in a bootstrapped implement worktree (RISE-0MX5MG7A7007FILH).
        evidence.extend(_link_submodule_node_modules(worktree_path, host_root))
        # Root + vendored node_modules symlinks (SA-0MSGS763C006SM1B,
        # SA-0MWQZGZ83001RSO6): never npm-install inside a worktree.
        evidence.extend(_provision_worktree_dependencies(worktree_path, host_root))
        return worktree_path, "\n".join(evidence)
    except Exception as exc:  # noqa: BLE001 -- fail-open: fall back to launch
        return None, f"execution worktree creation error: {exc}"


def _validate_execution_worktree(worktree_path: Path | str | None,
                                 runner: Runner | None = None,
                                 ) -> tuple[bool, str]:
    """Pre-flight validation of the F3 execution worktree (fail-open).

    SA-0MWZAU93A0076S3D: ``_create_execution_worktree`` accepts a worktree as
    soon as its directory and ``.git`` file exist. In the 2026-11-27 audit run
    the F3 suite then executed against a *partially populated* worktree —
    pytest imported ``tests/`` but could not import the package under test —
    and that execution-environment failure was triaged as a real product
    failure. Validate the essentials before any suite execution:

    1. the worktree path exists and is a directory;
    2. its ``.git`` file exists (it really is a registered worktree);
    3. the tracked tree is populated (``git -C <path> ls-files`` non-empty);
    4. the suite working directory resolves (``full_suite_commands`` yields at
       least one command — an empty resolution would execute zero commands).

    Returns ``(ok, diagnostic)``. Never raises: a probe or resolver failure is
    a diagnostic string, so the caller fails open to the partial audit verdict
    instead of crashing the audit.
    """
    if not worktree_path:
        return False, "execution worktree path missing (validation impossible)"
    path = Path(worktree_path)
    try:
        if not path.is_dir():
            return False, f"execution worktree path missing: {path}"
        if not (path / ".git").exists():
            return False, f"execution worktree .git missing: {path}"
        probe = runner or _default_runner
        try:
            proc = probe(["git", "-C", str(path), "ls-files"])
        except Exception as exc:  # noqa: BLE001 -- fail-open diagnostic
            return False, (
                f"execution worktree tracked-file probe failed: {path}: {exc}"
            )
        if proc.returncode != 0:
            return False, (
                "execution worktree tracked-file probe failed "
                f"(rc={proc.returncode}): {path}"
            )
        if not (proc.stdout or "").strip():
            return False, f"execution worktree tracked tree is empty: {path}"
        try:
            commands = full_suite_commands(path)
        except Exception as exc:  # noqa: BLE001 -- fail-open diagnostic
            return False, (
                f"execution worktree suite resolution failed: {path}: {exc}"
            )
        if not commands:
            return False, (
                "execution worktree suite command unresolvable: "
                f"{path} (full_suite_commands returned no command)"
            )
        return True, ""
    except OSError as exc:  # fail-open: filesystem probe errors never crash
        return False, f"execution worktree validation error: {path}: {exc}"


def _remove_execution_worktree(owning_root: Path | None, runner: Runner,
                               worktree_path: str | None,
                               issue_id: str | None = None) -> None:
    """Remove the fresh origin/dev execution worktree (best-effort).

    AC1 (SA-0MW4ZRLSI005PHL6): the execution worktree is removed after the
    audit so it never accumulates under ``.worklog/worktrees``. Removing a
    worktree never touches the main checkout's tracked content.

    SA-0MWZAUB14008EOZQ: teardown must cover **every** exit path. When
    *issue_id* is supplied the canonical ``<host>/.worklog/worktrees/
    audit-exec-<id>`` path is removed too, even when *worktree_path* is empty
    (a run whose creation/validation discarded the path), and a final
    ``git worktree prune`` clears any registration whose directory is gone
    (a crashed ``worktree add`` or a prior run's leak) so ``git worktree
    list`` is clean afterwards. Every step stays best-effort and fail-open.
    """
    targets: list[str] = []
    if worktree_path:
        targets.append(str(worktree_path))
    if issue_id and owning_root is not None:
        canonical = (
            Path(owning_root) / ".worklog" / "worktrees"
            / f"{_EXECUTION_WORKTREE_PREFIX}-{issue_id}"
        )
        if str(canonical) not in targets:
            targets.append(str(canonical))
    if not targets and issue_id is None:
        return
    for target in targets:
        try:
            runner(["git", "worktree", "remove", "--force", str(target)])
        except Exception as exc:  # noqa: BLE001 -- cleanup best-effort
            # S110 (SA-0MWQKFSUR0041FXV): surface the failure instead of a
            # silent ``pass``; the audit still fails open and never aborts on
            # cleanup.
            print(
                f"Execution worktree cleanup failed for {target}: {exc}",
                file=sys.stderr,
            )
    # Clear registrations whose directories no longer exist (SA-0MWZAUB14008EOZQ)
    # so `git worktree list` contains no residual `audit-exec-*` entry.
    try:
        runner(["git", "worktree", "prune"])
    except Exception as exc:  # noqa: BLE001 -- cleanup best-effort
        print(
            f"Execution worktree prune failed: {exc}",
            file=sys.stderr,
        )


def _cleanup_active_execution_worktree() -> None:
    """Remove the run's execution worktree from the abort-signal path.

    SA-0MWZAUB14008EOZQ: reads :data:`_ACTIVE_EXECUTION_WORKTREE` and never
    raises — the signal handler must always re-raise and terminate, so a
    cleanup failure is swallowed here rather than aborting the handler.
    """
    context = _ACTIVE_EXECUTION_WORKTREE
    if not context:
        return
    with contextlib.suppress(Exception):
        _remove_execution_worktree(
            Path(context["host_root"]) if context.get("host_root") else None,
            context.get("runner") or _default_runner,
            context.get("path") or "",
            issue_id=context.get("issue_id"),
        )


def _launch_checkout_divergence(owning_root: Path, runner: Runner,
                                launch_root: Path,
                                ) -> tuple[bool, list[str], str]:
    """Detect a main checkout ahead of / divergent from ``origin/dev``.

    AC2 (SA-0MW4ZRLSI005PHL6): an audit must never run against un-pushed
    in-flight work parked on the owning repo's MAIN checkout. The
    stale-audit-base guard (SA-0MT9EK1UU000DT1R) only flags *behind*
    (delivered on origin/dev, absent from HEAD); this flags *ahead/divergent*
    (local HEAD contains commits not in origin/dev), the 2026-11-06
    RISE-0MW19AROF0035FRH incident shape (1 un-pushed commit, 6 behind).

    **Scope (AC5).** Only applies when the launch checkout IS the owning
    repo's main checkout. A feature-worktree launch
    (``<owning>/.worklog/worktrees/wl-<id>-*``) legitimately has a HEAD
    ahead of origin/dev (the item's own un-pushed work); the behind-only
    guard suffices there, so this returns ``(False, [], "")``.

    Returns ``(divergent, ahead_commits, evidence)``. Fail-open on any git
    error (an unresolvable origin/dev or a git failure never blocks an
    audit).
    """
    try:
        launch = Path(launch_root).resolve()
        owning = Path(owning_root).resolve()
    except OSError:
        return False, [], ""
    if launch != owning:
        # Not the main checkout (a worktree launch): legitimately ahead.
        return False, [], ""
    try:
        # Ensure origin/dev is current so the comparison is meaningful.
        runner(["git", "fetch", "origin", "dev"])
        proc = runner(["git", "rev-parse", "--verify", "origin/dev"])
        if proc.returncode != 0 or not _looks_like_sha(proc.stdout):
            return False, [], ""
        proc = runner(["git", "rev-list", "origin/dev..HEAD"])
        if proc.returncode != 0:
            return False, [], ""
        ahead = [
            ln.strip() for ln in proc.stdout.splitlines()
            if _looks_like_sha(ln)
        ]
    except Exception:  # noqa: BLE001 -- fail-open
        return False, [], ""
    if not ahead:
        return False, [], ""
    shown = ahead[:10]
    evidence = (
        f"the launch checkout {launch} is ahead of origin/dev by "
        f"{len(ahead)} un-pushed commit(s) not present on origin/dev: "
        + ", ".join(shown)
        + (" …" if len(ahead) > len(shown) else "")
    )
    return True, ahead, evidence


def _audit_base_freshness(ctx: _AuditContext,
                          commits: list[str],
                          branch: str) -> tuple[bool, str, list[str], str | None]:
    """Verify the local audit base (HEAD) contains the item's delivered work.

    The merge gate confirms the item's commits ARE in origin/dev, but the
    audit resolves ALL git-derived content (HEAD sha, file-scope manifest,
    changed files, repo index, working-tree hash, green-run attestation)
    against the local checkout at the launch cwd. When that checkout is
    stale — HEAD behind origin/dev, lacking the delivered commits — Phase 1/2
    silently run against a tree WITHOUT the fix and produce misleading
    "unmet"/"partial" verdicts (stale-audit reports observed on
    SA-0MSUZAJPC003BS66 and SA-0MSN2ULOF007JJ35, both audited from a local
    dev at 030debfd while origin/dev was at ddc6f6f5).

    Returns ``(fresh, evidence, missing_commits, head_sha)``:
      - *fresh*: True when every delivered commit (an ancestor of
        ``origin/dev``) is also an ancestor of the local ``HEAD`` — the
        audit base contains the delivered state.
      - *evidence*: per-commit command + result lines (mirrors
        ``_verify_merged_in_dev``'s style) plus the resolved HEAD.
      - *missing_commits*: the delivered commits absent from local HEAD.
      - *head_sha*: ``git rev-parse HEAD`` (display only; None on failure).

    Never raises: git failures are recorded as evidence, never propagated.
    Fail-open semantics: a candidate that is NOT an ancestor of origin/dev
    (e.g. an unrelated/context citation, or an unresolvable sha) is skipped;
    candidates whose presence in HEAD cannot be verified due to a git error
    are treated as present. The guard flags the deterministic
    stale-checkout case (delivered on origin/dev, absent from HEAD) AND —
    AC2 of SA-0MW4ZRLSI005PHL6 — the ahead/divergent main-checkout case
    (local HEAD contains commits not in ``origin/dev``: un-pushed in-flight
    work parked on the checkout being audited).
    """
    evidence: list[str] = []
    missing: list[str] = []

    head_sha = _resolve_audited_head(ctx.runner)
    if head_sha:
        evidence.append(f"local audit base HEAD resolved to {head_sha}")
    else:
        evidence.append("local audit base HEAD could not be resolved")

    # AC2 (SA-0MW4ZRLSI005PHL6): belt-and-braces ahead/divergent check. The
    # early guard in ``_phase_gate`` catches this BEFORE F3 execution; this
    # records the same condition in the merge-gate evidence (which the
    # report surfaces) so a caller that reaches the gate another way still
    # refuses to audit un-pushed in-flight work. Only fires when the launch
    # checkout is the owning repo's MAIN checkout (worktree launches
    # legitimately sit ahead — AC5).
    owning = Path(ctx.owning_root) if ctx.owning_root else None
    ahead_commits: list[str] = []
    if owning is not None:
        # The checkout the audit resolves git against is the per-audit root
        # (the launch checkout, or the owning root on a foreign-cwd launch).
        # ``_launch_checkout_divergence`` only fires when that checkout IS
        # the owning repo's main checkout (a worktree launch legitimately
        # sits ahead — AC5).
        divergent, ahead_commits, divergence_evidence = _launch_checkout_divergence(
            owning, ctx.runner, ctx.per_audit_root,
        )
        if divergent:
            evidence.append(
                "Audit-base divergence check: " + divergence_evidence
                + " — STALE (launch checkout ahead/divergent from origin/dev)"
            )
        else:
            evidence.append(
                "Audit-base divergence check: launch checkout is at "
                "origin/dev (or a worktree launch) — OK"
            )
    divergent_missing = list(ahead_commits)

    candidates: list[str] = []
    seen: set[str] = set()
    for candidate in list(commits) + (
        [ctx.merge_gate_pushed_sha] if ctx.merge_gate_pushed_sha else []
    ):
        if candidate not in seen:
            seen.add(candidate)
            candidates.append(candidate)

    for candidate in candidates:
        # Delivered? (ancestor of origin/dev). Commands are PLAIN git
        # invocations: the cwd-aware runner (already wrapped in
        # ``_phase_gate``) injects ``git -C <owning_root>`` when the launch
        # cwd differs from the owning repo (SA-0MSLLGDW00098UCC).
        try:
            delivered = ctx.runner(["git", "merge-base", "--is-ancestor",
                                    candidate, "origin/dev"])
        except Exception as exc:  # noqa: BLE001 -- fail-open, record only
            evidence.append(
                f"git merge-base --is-ancestor {candidate} origin/dev -> "
                f"error ({exc}) — skipping (fail-open)"
            )
            continue
        if delivered.returncode != 0:
            evidence.append(
                f"git merge-base --is-ancestor {candidate} origin/dev -> no "
                "(not part of the delivered state; skipping staleness check)"
            )
            continue
        evidence.append(
            f"git merge-base --is-ancestor {candidate} origin/dev -> yes "
            "(delivered)"
        )
        try:
            present = ctx.runner(["git", "merge-base", "--is-ancestor",
                                  candidate, "HEAD"])
        except Exception as exc:  # noqa: BLE001 -- fail-open, record only
            evidence.append(
                f"git merge-base --is-ancestor {candidate} HEAD -> error "
                f"({exc}) — treating as present (fail-open)"
            )
            continue
        if present.returncode != 0:
            missing.append(candidate)
            evidence.append(
                f"git merge-base --is-ancestor {candidate} HEAD -> no "
                "(delivered commit NOT in the audit base: STALE)"
            )
        else:
            evidence.append(
                f"git merge-base --is-ancestor {candidate} HEAD -> yes "
                "(audit base contains the delivered commit)"
            )

    if not candidates:
        evidence.append(
            "no delivered-commit candidates — nothing to verify (fail-open)"
        )

    if divergent_missing:
        # Ahead/divergent is stale regardless of delivered-commit ancestry.
        return False, "\n".join(evidence), missing + divergent_missing, head_sha

    return not missing, "\n".join(evidence), missing, head_sha


def _audit_base_freshness_guard_passes(ctx: _AuditContext,
                                       commits: list[str],
                                       branch: str) -> bool:
    """Run the stale-audit-base guard; returns True to proceed.

    Appends the freshness evidence to the merge-gate evidence. When the
    local audit base lacks the item's delivered work, marks the gate stale
    (``ctx.merge_gate_stale`` + reason) so cmd_issue aborts loudly BEFORE
    Phase 1/2 — the run never produces a misleading verdict against a stale
    tree (SA-0MT9EK1UU000DT1R).
    """
    fresh, freshness_evidence, missing, head_sha = _audit_base_freshness(
        ctx, commits, branch,
    )
    ctx.merge_gate_evidence += (
        "\nAudit-base freshness check (stale-audit guard):\n"
        + freshness_evidence
    )
    if fresh:
        return True
    ctx.merge_gate_stale = True
    ctx.merge_gate_stale_reason = (
        "The item's delivered work IS merged into the owning repo's "
        "origin/dev, but the local checkout the audit resolves its git "
        "scope against (HEAD "
        f"{head_sha or '<unresolved>'}) is stale or divergent from "
        "origin/dev: commit(s) "
        + ", ".join(missing)
        + ". The audit would run against a stale/contaminated tree "
        "(missing delivered work or un-pushed in-flight work) and report "
        "misleading verdicts."
    )
    print(
        f"Audit base STALE for {ctx.issue_id} — refusing to audit a stale "
        "tree; run `git fetch origin && git pull origin dev` in the owning "
        "project's main checkout (or launch the audit from a checkout "
        "containing the delivered commit) and re-run.",
        file=sys.stderr,
    )
    return False


def _phase_merge_gate(ctx: _AuditContext) -> int | None:
    """Phase 1 (very start) — merge gate (SA-0MT456M27001LRTL).

    Guarantees the item being audited is integrated into its owning repo's
    ``dev`` branch BEFORE any other Phase 1 screening (code-quality scan,
    children-stage check, surface AC assessment). Verifies ancestor/merge
    status of the item's commits / ``wl-<id>-*`` branch against
    ``origin/dev``; integrates when missing; fails closed with
    "Ready to close: No" when integration cannot complete.

    Returns None when the gate passes (work merged or never resolvable —
    see below) or when integration succeeded; returns 1 when integration
    is REQUIRED but FAILED (the audit must fail with "Ready to close: No"
    + the producer-review hold (``needsProducerReview``) — AC3, never proceeds
    past Phase 1 with
    unmerged work). A gate with no resolvable evidence is NOT a blocker:
    the item may have no code changes at all (docs-only, no feature
    branch, no commits referenced) — verification degrades to a recorded
    "no evidence" note and the audit proceeds normally (fail-open for
    evidence-less items, fail-closed for evidence that exists but is
    unintegrated and unintegratable).
    """
    issue_id = ctx.issue_id
    json_mode = ctx.json_mode
    commits: list[str] = []
    branch = ""
    try:
        commits, branch = _resolve_item_integration_evidence(ctx)
        merged, evidence, baseline_ok = _verify_merged_in_dev(ctx, commits, branch)
        ctx.merge_gate_evidence = evidence
        if merged:
            ctx.merge_gate_merged = True
            ctx.merge_gate_evidence += "\nMerge gate: item work verified merged into origin/dev."
            print(
                f"Merge gate OK: {issue_id} work present in origin/dev "
                f"(branch={branch or 'none'}, commits={commits})",
                file=sys.stderr,
            )
            # Stale-audit-base guard (SA-0MT9EK1UU000DT1R): the work is on
            # origin/dev, but ALL git-derived audit content resolves against
            # the LOCAL checkout — if it lacks the delivered commits the
            # audit would run against a stale tree. Abort before Phase 1.
            if not _audit_base_freshness_guard_passes(ctx, commits, branch):
                return 1
            return None

        # No positive verification. If NO evidence at all was resolvable,
        # the item may be a docs/admin item with no code changes — proceed
        # (recorded as a note, never a false blocker). Likewise a missing
        # dev baseline (no origin/dev and no local dev in the owning repo)
        # is NOT an integration trigger: there is no dev branch the work
        # could be missing from. Integration is mandatory only when evidence
        # EXISTS and a dev baseline EXISTS (fail-open for evidence-less or
        # baseline-less items, fail-closed for evidence that is unintegrated
        # and unintegratable).
        if (not commits and not branch) or not baseline_ok:
            if not commits and not branch:
                reason = "no commits/branch resolvable for this item"
            else:
                reason = (
                    "no dev baseline in owning repo "
                    "(no origin/dev, no local dev)"
                )
            ctx.merge_gate_evidence += (
                f"\nMerge gate: {reason} — no code changes to integrate; "
                "proceeding with audit (not a merge-gate blocker)."
            )
            if json_mode:
                print(json.dumps({
                    "merge_gate": {"merged": False, "blocker": False,
                                   "reason": reason}
                }), file=sys.stderr)
            return None

        # Evidence exists but is NOT merged — integration is mandatory.
        print(
            f"Merge gate: {issue_id} work NOT present in origin/dev — "
            f"integrating (branch={branch or 'none'}, commits={commits})",
            file=sys.stderr,
        )
        ok, integ_evidence = _integrate_into_dev(ctx, commits, branch)
        ctx.merge_gate_evidence += "\n" + integ_evidence
        if ok:
            ctx.merge_gate_merged = True
            ctx.merge_gate_evidence += (
                "\nMerge gate: integration completed; item work now present "
                "in origin/dev (post-merge verification above)."
            )
            # Stale-audit-base guard (SA-0MT9EK1UU000DT1R): integration
            # pushed to origin/dev, but the LOCAL audit base is unchanged —
            # if it lacks the delivered work, abort before Phase 1/2.
            if not _audit_base_freshness_guard_passes(ctx, commits, branch):
                return 1
            return None

        # Integration failed — the audit must fail closed (AC3).
        ctx.merge_gate_blocker = (
            "Merge gate: work item changes are NOT merged into the owning "
            f"repo's dev and integration FAILED. Evidence:\n{integ_evidence}"
        )
        if json_mode:
            print(json.dumps({
                "merge_gate": {"merged": False, "blocker": True,
                               "reason": integ_evidence}
            }), file=sys.stderr)
        else:
            print(
                f"Merge gate FAILED: {issue_id} work could not be integrated "
                f"into origin/dev — audit cannot proceed past Phase 1. "
                f"Reason: {integ_evidence}",
                file=sys.stderr,
            )
        return 1
    except Exception as exc:  # noqa: BLE001 -- the gate must never crash the audit
        # Any unexpected error. If evidence WAS resolved (commits/branch)
        # but verification/integration crashed, the work is unmerged and
        # unintegratable → fail closed (AC3). Fail-open only when no
        # evidence could be resolved at all (docs/admin items with no code
        # changes — a blocker cannot be fabricated from nothing).
        ctx.record_script_failure("merge gate", exc)
        ctx.merge_gate_evidence += f"\nMerge gate error: {exc}"
        if commits or branch:
            ctx.merge_gate_blocker = (
                "Merge gate: work item changes are NOT merged into the "
                f"owning repo's dev and integration FAILED (unexpected error: "
                f"{exc}; branch={branch or 'none'}, commits={commits}). "
                "The audit cannot proceed past Phase 1 with unmerged work."
            )
            print(
                f"Merge gate FAILED: {issue_id} work could not be verified/"
                f"integrated into origin/dev — audit cannot proceed past "
                f"Phase 1. Error: {exc}",
                file=sys.stderr,
            )
            return 1
        return None


def _build_merge_gate_failure_report(ctx: _AuditContext) -> str:
    """Build a minimal audit report for a blocked merge gate (AC3).

    Produces a report that parses as "Ready to close: No" with clear
    merge gate evidence. The report is minimal — it does not attempt
    code-quality scanning or AC screening when integration failed —
    but it satisfies the persistence contract (``Ready to close:``
    line, issue identity, parseable JSON verdict array).
    """
    issue_id = ctx.issue_id
    work_item = ctx.work_item
    title = work_item.get("title", issue_id)
    blocker = ctx.merge_gate_blocker

    verdict_json = json.dumps({
        "verdict": "no",
        "evidence": blocker,
        "extracted_text": "",
    }, indent=2)

    lines = [
        f"# Audit Report — {title} ({issue_id})",
        "",
        "Ready to close: No",
        "",
        "## Summary",
        "",
        "Phase 1 merge gate blocked: the work item's changes are not ",
        "merged into the owning repository's ``dev`` branch, and ",
        "integration failed. The audit cannot proceed past Phase 1 ",
        "with unmerged work.",
        "",
        "## Merge Gate (Phase 1)",
        "",
        "**Status:** Blocked",
        "",
        "**Evidence:**",
        "",
        "```",
        blocker,
        "```",
        "",
        "## Acceptance Criteria Status",
        "",
        "| # | Criterion | Verdict | Evidence |",
        "|---|-----------|---------|----------|",
        "| 1 | Merge gate (Phase 1) | unmet | Merge gate blocked: ",
        "integration failed — see evidence above. |",
        "",
        verdict_json,
    ]
    return "\n".join(lines)


def _claim_audit_lifecycle(ctx: _AuditContext) -> None:
    """Write the abort state file, claim ``in_progress`` and register signals.

    Called by :func:`cmd_issue` INSIDE its guarded ``try`` region
    (SA-0MW7Z77KI005MK0B F2 AC4). Doing the claim here — rather than at the
    tail of :func:`_phase_gate` — means an exception raised immediately
    after the claim (audit-lease acquisition, checkpoint-store open) or a
    ``KeyboardInterrupt`` still runs the terminal lifecycle and restores the
    captured pre-audit state. The gate's early-return paths (freshness skip,
    pre-flight refusal) return before this runs, so they never claim.

    Ordering mirrors the original inline block: the pre-audit state file is
    written BEFORE the ``in_progress`` claim so a SIGKILL leaves the parent
    process enough information to restore the item; the SIGTERM/SIGINT
    handlers are registered AFTER the claim so an interrupt restores it.
    """
    state_path = _write_audit_state_file(
        ctx.issue_id, ctx.original_status, ctx.original_stage,
        worklog_dir=ctx.worklog_dir,
    )
    ctx.abort_state_path = state_path

    # A completed/done item is already terminal and cannot be claimed with the
    # `in-progress` status: the worklog rejects `in-progress`/`done` as an
    # incompatible status/stage pair (SA-0MUWKGW9W004QXQZ). The claim is
    # status-only and sets no assignee, so it never establishes a scheduling
    # hold and never overwrites a pre-existing claim.
    if ctx.original_stage != "done":
        _run_wl(
            ctx.runner,
            ["wl", "update", ctx.issue_id, "--status", "in_progress", "--json"],
            worklog_dir=ctx.worklog_dir,
        )

    # Python's default SIGTERM disposition skips ``finally`` blocks, and
    # SIGKILL cannot be caught; the handler restores the pre-audit state and
    # re-raises, and the parent-process state-file check covers SIGKILL.
    ctx.abort_deactivate = _register_abort_signal_handlers(
        ctx.issue_id, ctx.original_status, ctx.original_stage,
        state_path, worklog_dir=ctx.worklog_dir,
        execution_worktree_cleanup=_cleanup_active_execution_worktree,
    )


def _phase_gate(ctx: _AuditContext, code_root: str | None = None) -> int | None:
    """Phase 1 — launch-context resolution, model/green-run resolution,
    original status capture and the freshness gates.

    The ``in_progress`` claim (with its abort state file and signal handlers)
    is applied by :func:`_claim_audit_lifecycle` called from ``cmd_issue``
    INSIDE its guarded region (SA-0MW7Z77KI005MK0B F2 AC4), so this gate
    never claims on its early-return paths.

    Returns an exit code for early-abort paths (fresh-skip, pre-flight
    refusal) — cmd_issue returns it directly without touching the
    status lifecycle. Returns None when the pipeline should continue.
    Note (F4, SA-0MSTN8CWM003AAU9): a full-suite cache miss is NOT an
    early-abort — it auto-executes (F3) or fails open partial.
    """
    issue_id = ctx.issue_id
    json_mode = ctx.json_mode
    runner = ctx.runner
    worklog_dir = ctx.worklog_dir
    force = ctx.force
    green_run = ctx.green_run
    run_tests = ctx.run_tests
    model = ctx.model

    launch_error = _verify_launch_context(issue_id, worklog_dir=worklog_dir)
    if launch_error:
        if json_mode:
            print(json.dumps({"error": launch_error}, indent=2))
        else:
            print(f"Error: {launch_error}", file=sys.stderr)
        return 1

    # Owning project root used by the Phase 1/2 FILE SCOPE manifest
    # validation and as the git root for all runner-based git commands
    # (resolved once; None → abort per AC2 — see below).
    owning_root = _resolve_owning_project_root(issue_id, worklog_dir=worklog_dir)
    if owning_root is None:
        # AC2 (SA-0MSLLGDW00098UCC): undeterminable ownership aborts. The
        # git-derived content (file-scope manifest, HEAD sha, working-tree
        # hash, green-run evidence) must resolve against the OWNING
        # project's repository; with no --worklog-dir, an unknown prefix,
        # and no sibling match, falling back to the launch cwd's repo would
        # silently scope the audit to the wrong repository. Refuse.
        error = (
            f"Undeterminable project scope for work item {issue_id}: no "
            f"--worklog-dir, unknown item prefix, and no sibling match. "
            f"Refusing to fall back to the launch cwd's repository for "
            f"git-derived content. Re-launch from the owning project or "
            f"pass --worklog-dir."
        )
        if json_mode:
            print(json.dumps({"error": error}, indent=2))
        else:
            print(f"Error: {error}", file=sys.stderr)
        return 1

    # Model selection is a single hardcoded default: the legacy config-file
    # system that once supplied per-phase overrides was removed in
    # SA-0MUQ0I0YY000JCB5.
    resolved_model = model or DEFAULT_MODEL
    # Tiered Phase 1 model (SA-0MSKB697P000T3HG): when a distinct phase-1
    # model is supplied it screens Phase 1 (parent + child AC screening)
    # while Phase 2 deep analysis keeps the full model; otherwise both phases
    # share the resolved model. The override comes from --phase1-model /
    # AUDIT_PHASE1_MODEL (SA-0MVI6VRJT005M650 AC5) and defaults to the
    # resolved audit model so no invocation silently changes model.
    phase1_model = ctx.phase1_model or _resolve_phase1_model() or resolved_model

    if runner is None:
        runner = _default_runner

    # Explicit code-repository root (LP-0MVZ6R5H8007NYLR): ``--code-root``
    # flag > ``AUDIT_CODE_ROOT`` env > owning-project default. Resolved and
    # validated BEFORE any Phase 1 work: a non-git or non-existent directory
    # is a hard error (non-zero exit, no pi call), matching the fail-closed
    # style of the other scope errors. The option selects a READ-ONLY scope —
    # nothing is fetched/checked out/mutated — and never leaks into ``wl``
    # routing (``resolve_worklog_flags``/``_run_wl`` are untouched).
    resolved_code_root = _resolve_code_root(code_root)
    if resolved_code_root is not None:
        code_root_path = Path(resolved_code_root).expanduser().resolve()
        if not code_root_path.is_dir():
            code_root_error = (
                f"Audit scope error: --code-root {resolved_code_root!r} is "
                f"not a directory. Point --code-root at the code repository "
                f"whose git-derived content this audit should resolve "
                f"against (read-only; the worklog stays resolved from "
                f"--worklog-dir / the item prefix)."
            )
            if json_mode:
                print(json.dumps({"error": code_root_error}, indent=2))
            else:
                print(f"Error: {code_root_error}", file=sys.stderr)
            return 1
        probe = subprocess.run(
            ["git", "-C", str(code_root_path), "rev-parse",
             "--is-inside-work-tree"],
            check=False, capture_output=True, text=True,
        )
        if probe.returncode != 0 or probe.stdout.strip() != "true":
            code_root_error = (
                f"Audit scope error: --code-root {resolved_code_root!r} is "
                f"not a git working tree (rev-parse failed). Point "
                f"--code-root at the code repository whose git-derived "
                f"content this audit should resolve against."
            )
            if json_mode:
                print(json.dumps({"error": code_root_error}, indent=2))
            else:
                print(f"Error: {code_root_error}", file=sys.stderr)
            return 1
    else:
        code_root_path = None

    # Resolve the git root for every runner-based git command
    # (SA-0MSLLGDW00098UCC): git-derived content must come from the OWNING
    # project's repository — never the launch cwd's. The owning root is the
    # default git root; when the launch cwd is the same git repository (a
    # worktree of the owning project, or the owning project itself), keep
    # the launch cwd so a worktree launch still resolves git to the
    # worktree checkout (worktree branch HEAD and worktree-only changes
    # stay correct — AC3). An explicit ``--code-root`` overrides both: the
    # git evidence resolves against the code repository regardless of the
    # owning/worktree root. Then wrap the runner so every git call carries
    # `git -C <git_root>` when git_root differs from the launch root (AC1)
    # and stays byte-identical otherwise (zero regression for owning
    # launches).
    git_root = owning_root
    if _same_git_repository(TARGET_PROJECT_ROOT, owning_root):
        git_root = TARGET_PROJECT_ROOT
    if code_root_path is not None:
        git_root = code_root_path
    # Per-audit target project root (SA-0MULGDABC001T11L): same resolution as
    # the git root — the owning root by default, the launch cwd when it is the
    # same git repository (owning or worktree checkout), the explicit code
    # root when given. Consumed by the residual TARGET_PROJECT_ROOT consumers
    # below (F3 suite-execution cwd) and by later phases (code-quality scan,
    # remediation, debug-log slug).
    per_audit_root = git_root
    runner = _cwd_aware_runner(git_root, runner)
    ctx.runner = runner
    # Record the explicit code root (``--code-root`` / ``AUDIT_CODE_ROOT``,
    # LP-0MVZ6R5H8007NYLR) so later helpers can distinguish it from the owning
    # root — the F3 execution worktree is hosted on it
    # (SA-0MWO59J9T002IQ63). Empty when no code root was supplied.
    ctx.code_root = str(code_root_path) if code_root_path is not None else ""
    # Publish the per-audit root EARLY: the AC1/AC2 helpers below (execution
    # worktree + divergence guard) read ``ctx.per_audit_root`` / ``ctx.
    # execution_root``, whose ``per_audit_root`` property falls back to the
    # cwd-derived ``TARGET_PROJECT_ROOT`` while ``per_audit_project_root`` is
    # empty. Set it now (idempotently reassigned at the gate's end) so the F3
    # execution base resolves to the owning/launch root, never the framework
    # cwd (SA-0MW4ZRLSI005PHL6).
    ctx.per_audit_project_root = str(per_audit_root)

    # ------------------------------------------------------------------
    # AC2 (SA-0MW4ZRLSI005PHL6): refuse to audit a main checkout that is
    # ahead of / divergent from origin/dev. Evaluated HERE — right after
    # owning-root resolution and BEFORE the F3 suite auto-execution below —
    # so a contaminated run never executes (and never triages spurious
    # critical ``test-failure`` children against the audited item).
    #
    # Belt-and-braces with the fresh origin/dev execution worktree (AC1):
    # the worktree makes the launch checkout irrelevant for F3, and this
    # early abort prevents the wasted execution entirely. Scope (AC5): only
    # fires when the launch checkout IS the owning repo's main checkout — a
    # feature worktree legitimately sits ahead of origin/dev.
    # ------------------------------------------------------------------
    divergent, ahead_commits, divergence_evidence = _launch_checkout_divergence(
        owning_root, runner, TARGET_PROJECT_ROOT,
    )
    if divergent:
        error = (
            f"Refusing to audit {issue_id}: {divergence_evidence}. An audit "
            f"must never run against un-pushed in-flight work parked on the "
            f"main checkout. Push/merge the commits to origin/dev (or "
            f"launch the audit from a clean worktree at origin/dev) and "
            f"re-run."
        )
        if json_mode:
            print(json.dumps({
                "error": error,
                "launch_checkout_divergence": {
                    "ahead_commits": ahead_commits,
                    "remediation": (
                        "push/merge the un-pushed commits to origin/dev, or "
                        "launch the audit from a clean worktree at "
                        "origin/dev, then re-run"
                    ),
                },
            }, indent=2))
        else:
            print(f"Error: {error}", file=sys.stderr)
        return 1

    # ------------------------------------------------------------------
    # AC1 (SA-0MW4ZRLSI005PHL6): resolve a fresh, detached worktree at the
    # latest origin/dev as the execution base for execution-dependent work.
    # Fail-open: when the worktree cannot be created the audit proceeds
    # against ``per_audit_root`` (today's behaviour) rather than blocking.
    # ------------------------------------------------------------------
    execution_worktree_path, execution_worktree_evidence = _create_execution_worktree(
        owning_root, runner, issue_id, code_root=ctx.code_root or None,
    )
    # SA-0MWZAU93A0076S3D: validate the created worktree BEFORE any F3 suite
    # execution. A broken/partial worktree is retained (so teardown removes
    # it) but marked invalid: ``execution_root`` fails open to the per-audit
    # root and the F3 execution paths below are skipped — no tests, no
    # triage, partial verdict with the diagnostic in the audit evidence.
    execution_worktree_invalid = False
    if execution_worktree_path is not None:
        ctx.execution_worktree = str(execution_worktree_path)
        worktree_ok, worktree_diagnostic = _validate_execution_worktree(
            execution_worktree_path, runner,
        )
        if not worktree_ok:
            execution_worktree_invalid = True
            ctx.execution_worktree_invalid = True
            ctx.merge_gate_evidence += (
                "\nExecution worktree validation failed: "
                + worktree_diagnostic
                + " — F3 suite execution and test-failure triage skipped "
                "(fail-open partial verdict)"
            )
            print(
                "Execution worktree validation failed: "
                f"{worktree_diagnostic} — F3 suite execution skipped "
                "(fail-open partial verdict; no tests executed, no triage).",
                file=sys.stderr,
            )
        ctx.merge_gate_evidence += (
            "\nExecution worktree (fresh origin/dev):\n"
            + execution_worktree_evidence
        )
    else:
        ctx.merge_gate_evidence += (
            "\nExecution worktree (fresh origin/dev): "
            + execution_worktree_evidence
        )

    # SA-0MWZAUB14008EOZQ: publish the cleanup context so the SIGTERM/SIGINT
    # abort handler (which skips ``finally``) and the residual sweep can
    # remove the worktree even if this run is interrupted or crashes before
    # ``cmd_issue``'s finally runs. A creation failure still records the
    # canonical path so a partially-created registration is swept.
    global _ACTIVE_EXECUTION_WORKTREE
    _ACTIVE_EXECUTION_WORKTREE = {
        "host_root": str(_execution_worktree_host(
            ctx.code_root or None, owning_root,
        )),
        "runner": runner,
        "path": (
            str(execution_worktree_path)
            if execution_worktree_path is not None else ""
        ),
        "issue_id": issue_id,
    }

    # Resolve the operator-attested green test run (if any). The attestation
    # is external evidence: the runner NEVER executes the test suite itself
    # (the read-only mandate otherwise remains in force).
    green_run_block, green_run_sha = _resolve_green_run_attestation(
        green_run, runner,
    )

    # F3 (SA-0MSTN5KRF0097TVP): automatic suite-execution hatch. By default
    # the audit auto-executes the repo's actual suite on a cache miss; the
    # operator can opt out with --no-execute / AUDIT_NO_EXECUTE=1 (proceed
    # fail-open partial instead). Resolved here so the auto-verification
    # path below can consult it.
    no_execute = ctx.no_execute or os.environ.get(AUDIT_NO_EXECUTE_ENV) == "1"

    # Automatic full-suite verification (SA-0MSIU5HFI0024D7W): when there is
    # no operator attestation, consume a green full-suite run from the per-repo
    # test cache READ-ONLY (query_cached never executes anything). Fail-closed:
    # a cache miss, non-zero run, or cache error yields NO evidence and the run
    # proceeds with execution-dependent ACs staying partial. The automatic path
    # augments the operator path (AC7) — a valid --green-run takes precedence.
    auto_green_run_sha = None
    test_skill_run_sha = None
    if green_run_sha is None:
        auto_block, auto_sha, auto_status = _auto_green_run_outcome(
            runner, cwd=str(per_audit_root),
        )
        if auto_sha is not None:
            green_run_block = auto_block
            auto_green_run_sha = auto_sha
        elif (not execution_worktree_invalid
              and (run_tests or (not no_execute
                                 and auto_status == _FULL_SUITE_CACHE_MISS))):
            # F3 (SA-0MSTN5KRF0097TVP): default auto-execution on cache miss.
            # The audit's read-only mandate is lifted for suite execution:
            # when no operator attestation and no cached green evidence exist
            # AND the cache is MISSING (not red, error, or empty — those stay
            # fail-open partial, no execution), the runner invokes the test
            # skill (run_tests.py) to execute the repo's ACTUAL suite
            # (full_suite_commands — F2 AC4), triage any failures per the
            # test skill, and refresh the per-repo cache so subsequent audits
            # auto-verify read-only. A green executed run injects the
            # TEST-SKILL GREEN RUN block; a red run is fail-open (no block,
            # execution-dependent ACs stay partial with failure evidence).
            # --no-execute / AUDIT_NO_EXECUTE=1 opts out and proceeds
            # fail-open partial (no execution, no block). --run-tests is the
            # explicit override that executes on ANY non-green state.
            #
            # Recursion guard (SA-0MUG47DYG006TV40): when an outer test-suite
            # run owns the checkout (LIVE_REPO_GUARD_ACTIVE set), the F3
            # auto-execution stands down to prevent unbounded cascade.
            # A nested audit cannot itself re-enter the full suite; it
            # proceeds fail-open partial instead.
            if _suite_run_in_progress() and not run_tests:
                print(
                    "Audit F3 auto-execution stand-down: a test-suite run "
                    "already owns the checkout (LIVE_REPO_GUARD_ACTIVE set). "
                    "Proceeding with execution-dependent ACs partial to "
                    "prevent unbounded cascade (SA-0MUG47DYG006TV40).",
                    file=sys.stderr,
                )
            else:
                head_sha = _resolve_audited_head(runner)
                # Relatedness inputs for permissive mode (SA-0MW0JJ36Z000AF57):
                # resolved lazily here (F3 runs only on a cache miss), so the
                # green happy path incurs no extra ``wl`` call. The touched
                # files are the item's changed-file set; key files come from
                # the description when the fetch phase has not run yet.
                f3_touched: list[str] | None = None
                f3_key: list[str] = []
                try:
                    f3_touched = _resolve_touched_files(
                        runner, issue_id, worklog_dir=worklog_dir,
                    )
                except Exception:  # noqa: BLE001 -- fail open to no mapping
                    f3_touched = None
                if ctx.description:
                    f3_key = _extract_key_files(ctx.description)
                # AC1 (SA-0MW4ZRLSI005PHL6): execute the F3 suite in the fresh
                # origin/dev execution worktree — never the launch checkout.
                test_run = _run_tests_via_test_skill(
                    cwd=ctx.execution_root,
                    # Never parent a test-failure item to the item under audit
                    # (SA-0MWZAUA3G002CRAF): a repo-level regression is not a
                    # child of the audited item and must not block its closure.
                    head_sha=head_sha,
                    strict=ctx.strict,
                    touched_files=f3_touched,
                    key_files=f3_key,
                    baseline_commit=_resolve_baseline_commit(runner),
                    # Graft the fresh entries into the main checkout's cache
                    # before the execution worktree is removed
                    # (WL-0MVSPZ1FH000RWET).
                    mirror_to=per_audit_root,
                )
                if test_run.get("red_evaluation") is not None:
                    ctx.test_failure_evaluation = test_run["red_evaluation"]
                exec_diag = _execution_environment_diagnostic(test_run)
                if exec_diag:
                    ctx.merge_gate_evidence += "\n" + exec_diag
                    print(exec_diag, file=sys.stderr)
                if test_run["success"] and head_sha is not None:
                    green_run_block = _test_skill_run_prompt_block(head_sha)
                    test_skill_run_sha = head_sha
                elif test_run.get("excused") and test_run.get("excused_block"):
                    # Permissive mode: red suite whose only failures are proven
                    # unrelated unit failures → inject the excused-red evidence
                    # so execution-dependent ACs may be marked met (AC2).
                    green_run_block = test_run["excused_block"]
                    if head_sha is not None:
                        test_skill_run_sha = head_sha
        elif (not no_execute and auto_status == _FULL_SUITE_CACHE_RED
              and not ctx.strict
              and not (_suite_run_in_progress() and not run_tests)):
            # Cached-red permissive classification (SA-0MW0JJ36Z000AF57,
            # desired-change item 4): a RED cached full-suite entry is
            # classified from the already-stored output rather than being
            # accepted as blocking-by-default. If the cached output yields no
            # parseable failure record, execute the suite as on a miss. Strict
            # mode never reaches here (keeps today's cached-red behaviour).
            cached_touched: list[str] | None = None
            try:
                cached_touched = _resolve_touched_files(
                    runner, issue_id, worklog_dir=worklog_dir,
                )
            except Exception:  # noqa: BLE001 -- fail open to no mapping
                cached_touched = None
            cached_eval = _cached_red_evaluation(
                per_audit_root,
                strict=ctx.strict,
                touched_files=cached_touched,
                key_files=_extract_key_files(ctx.description or ""),
                baseline_commit=_resolve_baseline_commit(runner),
            )
            if cached_eval is not None:
                ctx.test_failure_evaluation = cached_eval
                if cached_eval["outcome"] == "excused":
                    head_sha = _resolve_audited_head(runner)
                    green_run_block = _excused_red_prompt_block(
                        cached_eval, head_sha,
                    )
                    if head_sha is not None:
                        test_skill_run_sha = head_sha
                # A blocked cached-red stays fail-open partial (today's
                # behaviour) with the evidence recorded on ctx.
            elif (not execution_worktree_invalid
                  and (run_tests
                       or not (_suite_run_in_progress()
                               or os.environ.get("PYTEST_CURRENT_TEST")))):
                # No parseable failures in the cached output → execute the
                # suite as on a miss (AC4). Suppressed under an owning suite
                # run or inside a test process so a nested/real suite can
                # never be spawned (the shared test-writing guideline: no real
                # suite execution in tests); in those contexts cached-red keeps
                # today's fail-open-partial behaviour.
                head_sha = _resolve_audited_head(runner)
                # AC1 (SA-0MW4ZRLSI005PHL6): execute in the fresh origin/dev
                # execution worktree, never the launch checkout.
                test_run = _run_tests_via_test_skill(
                    cwd=ctx.execution_root,
                    # Never parent a test-failure item to the item under audit
                    # (SA-0MWZAUA3G002CRAF).
                    head_sha=head_sha,
                    strict=ctx.strict,
                    touched_files=cached_touched,
                    key_files=_extract_key_files(ctx.description or ""),
                    baseline_commit=_resolve_baseline_commit(runner),
                    # Graft the fresh entries into the main checkout's cache
                    # before the execution worktree is removed
                    # (WL-0MVSPZ1FH000RWET).
                    mirror_to=per_audit_root,
                )
                if test_run.get("red_evaluation") is not None:
                    ctx.test_failure_evaluation = test_run["red_evaluation"]
                exec_diag = _execution_environment_diagnostic(test_run)
                if exec_diag:
                    ctx.merge_gate_evidence += "\n" + exec_diag
                    print(exec_diag, file=sys.stderr)
                if test_run["success"] and head_sha is not None:
                    green_run_block = _test_skill_run_prompt_block(head_sha)
                    test_skill_run_sha = head_sha
                elif test_run.get("excused") and test_run.get("excused_block"):
                    green_run_block = test_run["excused_block"]
                    if head_sha is not None:
                        test_skill_run_sha = head_sha

    # ------------------------------------------------------------------
    # Capture original status + stage before the freshness gate / status
    # lifecycle, so the finally block can restore a safe consistent state
    # on failure and apply a verdict-driven terminal transition on success.
    # The fetched work item is also reused by the freshness gate below
    # (SA-0MSL1Z7E9005TLBA) — a single ``wl show`` serves both the status
    # capture and the freshness fingerprint/time-gate computation.
    # ------------------------------------------------------------------
    original_status: str = "open"  # safe default
    original_stage: str = ""       # safe default (unknown)
    wi: dict | None = None
    try:
        item_data = _run_wl(runner, ["wl", "show", issue_id, "--json"],
                            worklog_dir=worklog_dir)
        if isinstance(item_data, dict):
            # wl show nests the item under "workItem" — unwrap it so the
            # captured state reflects the item (not the response envelope).
            wi = item_data.get("workItem")
            if not isinstance(wi, dict):
                wi = item_data
            original_status = wi.get("status", "open")
            original_stage = wi.get("stage", "")
    except RuntimeError:
        pass  # Fall back to safe defaults

    # Herdr package-suite evidence (WL-0MVHP5NTU009PA3I): a work item whose
    # resolved touched files include packages/herdr/** may auto-verify a
    # "herdr suite passes" criterion from the `herdr` / `group:herdr` cache
    # entry, read-only. This path is INDEPENDENT of the full-suite evidence
    # above and NEVER satisfies a full-suite AC (AC2) — the injected block
    # states that explicitly, and the full-suite classifier is untouched.
    # The already-fetched ``wi`` is passed through so this path adds NO extra
    # ``wl show`` (the single-fetch contract, SA-0MSL1Z7E9005TLBA).
    herdr_green_run_sha = None
    herdr_touched_files: list[str] | None = None
    try:
        herdr_touched_files = _resolve_touched_files(
            runner, issue_id, worklog_dir=worklog_dir, work_item=wi,
        )
    except Exception:  # noqa: BLE001 -- fail-open: no herdr evidence
        herdr_touched_files = None
    herdr_block, herdr_sha, _herdr_status = _auto_herdr_green_run_outcome(
        runner, herdr_touched_files, cwd=str(per_audit_root),
    )
    if herdr_sha is not None:
        green_run_block = (green_run_block or "") + (herdr_block or "")
        herdr_green_run_sha = herdr_sha

    # ------------------------------------------------------------------
    # Pre-audit audit-record capture for the producer-review rule
    # (SA-0MVR9B1UH002BUST, Option B+). The freshness gate below already
    # runs ``wl audit-show`` on the non-forced path, so it captures the
    # record through ``audit_sink`` — no extra ``wl`` invocation is added
    # on the hot path. The forced path (``--force`` / ``--refresh-audits``
    # / batch drains) bypasses that gate and therefore performs exactly one
    # explicit ``wl audit-show`` here.
    # ------------------------------------------------------------------
    prior_audit_sink: dict = {}
    prior_audit: dict | None = (
        _fetch_prior_audit(runner, issue_id, worklog_dir=worklog_dir)
        if force else None
    )

    # ------------------------------------------------------------------
    # Freshness gate: skip if a recent audit already exists
    # (before status lifecycle to avoid unnecessary in_progress transitions)
    # ------------------------------------------------------------------
    if not force:
        fresh_report = _check_audit_freshness(runner, issue_id,
                                              worklog_dir=worklog_dir,
                                              work_item=wi,
                                              audit_sink=prior_audit_sink,
                                              required_strict=ctx.strict)
        prior_audit = prior_audit_sink or None
        if fresh_report is not None:
            # D1 (SA-0MW2J7NGP006CIEG AC1): a stored report whose own header
            # says "Child screens pending" is NOT a final verdict. The
            # content fingerprint only covers the item's title/description,
            # which an invoking session servicing the emitted child screens
            # never changes — so honouring the fingerprint alone permanently
            # clamps such an item (production: LP-0MVLNBCTN0084MT0). The
            # resumable signal names the screens left outstanding by the
            # previous run; while it lists any child, fall through to the
            # pipeline so the checkpoint resume can collect the child
            # verdicts. ``_check_audit_freshness`` itself is unchanged —
            # the decision to honour its result lives here.
            outstanding_screens = (
                set()
                if ctx.no_checkpoint
                else _read_pending_screens_signal(
                    issue_id, owning_root, ctx.explicit_checkpoint_dir,
                )
            )
            if outstanding_screens:
                print(
                    f"Freshness gate bypassed: {len(outstanding_screens)} "
                    "child screen(s) still pending main-slot review ("
                    + ", ".join(sorted(outstanding_screens))
                    + ") — a report with outstanding child screens is not a "
                    "final verdict; resuming the audit pipeline.",
                    file=sys.stderr,
                )
            else:
                # AC2 (SA-0MTFX6HMJ006QKR3): surface the verdict + auditedAt
                # of the fresh audit so a redundant re-audit is stopped
                # before the model is invoked (re-audit coordination,
                # SA-0MSQIA84B005NHWC). The full report still follows so the
                # operator can inspect the evidence that produced the
                # verdict.
                audited_at = _fetch_audited_at(
                    runner, issue_id, worklog_dir=worklog_dir,
                )
                verdict = _parse_ready_to_close(fresh_report)
                verdict_label = "Yes" if verdict == "yes" else "No"
                notice = (
                    f"Skipping: audit still fresh — Ready to close: "
                    f"{verdict_label}"
                )
                if audited_at:
                    notice += f" (audited {audited_at})"
                print(notice)
                print(fresh_report)
                return 0

    # ------------------------------------------------------------------
    # Never-block guarantee (F4, SA-0MSTN8CWM003AAU9): the audit NEVER
    # hard-exits solely because it cannot run tests. The old pre-flight
    # hard gate (SA-0MSQ72BVV0011SRU) was removed; a cache miss is handled
    # by F3's auto-execution above (or fail-open partial under
    # --no-execute / AUDIT_NO_EXECUTE=1). Execution-dependent ACs are
    # verified from the executed green run or stay partial with a documented
    # reason — never a degraded 'met' verdict, never a hard block. Red
    # executed runs, cache errors, unresolvable HEADs, and empty command
    # sets (F2 AC4 / F4 AC2) all fail open partial.
    # ------------------------------------------------------------------
    if no_execute and green_run_sha is None and auto_green_run_sha is None \
            and test_skill_run_sha is None and not run_tests:
        print(
            "AUDIT_NO_EXECUTE=1 / --no-execute: automatic suite execution "
            "skipped — execution-dependent acceptance criteria stay partial "
            "(fail-open, no block).",
            file=sys.stderr,
        )

    # Track script execution failures for prominent surfacing: the
    # first-failure-only recorder lives on the context (record_script_failure)
    # so later phases and the terminal lifecycle can read ctx.script_failure.
    ctx.script_failure = None

    # Audit verdict parsed from the assembled report ("yes"/"no"); stays
    # None when the audit failed or the verdict could not be parsed.
    audit_verdict: str | None = None
    # Set True only when the audit pipeline reached a successful completion
    # (report assembled and, when persisting, persisted + read back).
    audit_completed: bool = False
    # Pre-initialized verdict containers so the finally block can scan AC
    # evidence for infra-failure markers even on early-exit paths (e.g. a
    # `wl show --children` failure that returns before ac_results is built).
    ac_results: list[dict] = []
    child_results: list[dict] = []

    # Infra-failure provenance flag (SA-0MSG9SLGI002OF7V): set whenever any
    # parent/child AC evaluation falls back to a diagnostic 'partial'
    # because of an infrastructure failure (concurrency-limit timeout,
    # provider error, unparseable Pi output, Phase-2 deep-analysis timeout).
    # A "Ready to close: No" produced solely from such fallbacks must
    # restore the pre-audit status/stage instead of demoting the item.
    # threading.Event is thread-safe: child AC screening and Phase-2 child
    # deep analysis run under a ThreadPoolExecutor.
    ac_fallback_used = threading.Event()

    # ------------------------------------------------------------------
    # Pre-flight affirmation guard (SA-0MSL1Z1WU005O5IY): the SKILL.md
    # documented a "pre-flight affirmation" that no code implemented. A
    # work item already ``in_progress`` at entry means another audit (or an
    # implementation claim) owns the item — starting a competing audit races
    # status transitions and lets the last writer win on persist + status.
    # Abort with a clear, actionable message unless ``--force`` explicitly
    # overrides the guard. No report is produced, nothing is persisted, and
    # the pre-audit status/stage are untouched (guard runs before the
    # status lifecycle below).
    # ------------------------------------------------------------------
    if not force and original_status in ("in_progress", "in-progress"):
        pre_flight_msg = (
            f"Refusing to audit {issue_id}: the work item is already "
            f"in_progress (a concurrent audit or implementation owns it). "
            f"Pass --force to bypass this pre-flight guard."
        )
        if json_mode:
            print(json.dumps({
                "error": pre_flight_msg,
                "pre_flight": {
                    "issue_id": issue_id,
                    "status": original_status,
                    "bypass": "--force",
                },
            }, indent=2))
        else:
            print(f"Error: {pre_flight_msg}", file=sys.stderr)
        return 1

    # ------------------------------------------------------------------
    # Abort-recovery state file, the ``in_progress`` claim and the
    # SIGTERM/SIGINT handlers are applied by ``cmd_issue`` INSIDE its
    # guarded region (SA-0MW7Z77KI005MK0B F2 AC4). Deferring them past the
    # gate's early-return paths (freshness skip, pre-flight refusal) keeps
    # those paths claim-free, while an exception raised immediately after
    # the claim — audit-lease acquisition, checkpoint-store open, or an
    # interrupt — still restores the captured pre-audit state via the
    # terminal lifecycle. See ``_claim_audit_lifecycle``.
    # ------------------------------------------------------------------

    # Sync the resolved gate state back into the context for later phases.
    ctx.owning_root = owning_root
    ctx.per_audit_project_root = str(per_audit_root)
    # Publish the per-audit root for deep Phase 1/2 helpers reached without a
    # context (SA-0MULGDABC001T11L). Reset by ``cmd_issue`` at run end.
    global _ACTIVE_AUDIT_ROOT
    _ACTIVE_AUDIT_ROOT = per_audit_root
    ctx.resolved_model = resolved_model
    ctx.resolved_phase1_model = phase1_model
    ctx.green_run_block = green_run_block
    ctx.green_run_sha = green_run_sha
    ctx.auto_green_run_sha = auto_green_run_sha
    ctx.test_skill_run_sha = test_skill_run_sha
    ctx.herdr_green_run_sha = herdr_green_run_sha
    ctx.original_status = original_status
    ctx.original_stage = original_stage
    ctx.wi = wi
    # Attach the current (pre-audit) content fingerprint so the review
    # predicate can compare it with the stored passing audit's fingerprint
    # (AC4 content scope). ``_compute_content_fingerprint`` uses the already
    # fetched ``wi`` — zero extra ``wl`` calls.
    if prior_audit is not None:
        prior_audit = dict(prior_audit)
        # Re-derive with the STORED audit's declared schema so both digests
        # use the same formula (SA-0MX1TWA02003XA6F): a schema-2 review is
        # compared against the schema-2 formula and a schema-3 review
        # against the criterion-aware formula, never across schemas. ``None``
        # (no stored fingerprint / out-of-set declaration) → default schema.
        prior_audit["currentFingerprint"] = _compute_content_fingerprint(
            runner, issue_id, worklog_dir=worklog_dir, work_item=wi,
            schema=prior_audit.get("fingerprint_schema"),
        )
    ctx.prior_audit = prior_audit
    ctx.ac_fallback_used = ac_fallback_used
    ctx.ac_results = ac_results
    ctx.child_results = child_results
    ctx.audit_verdict = audit_verdict
    ctx.audit_completed = audit_completed
    return None


def _parse_fp_screen_response(raw_text: str,
                              findings: list[dict]) -> tuple[list[dict], bool]:
    """Parse a batched false-positive screen response into classifications.

    Returns ``(entries, failed)`` where *entries* is one dict per ruff
    finding (in input order) and *failed* is True when the whole response
    degraded (unparseable output or an infra-failure marker) — in which
    case EVERY finding is ``uncertain`` (T1 AC2).

    Entry schema:
      ``{"index": int, "finding": dict, "classification": str,
        "justification": str, "remediable": bool, "screen_failed": bool}``

    Caution-first rules:
      - A finding missing from the batch defaults to ``uncertain`` and is
        never ``confident-false-positive`` (T1 AC1).
      - A classification outside ``FP_SCREEN_VALID_CLASSIFICATIONS``
        normalizes to ``uncertain`` with a written justification.
      - Only blocking-severity (critical/high) ``confident-false-positive``
        findings are marked remediable; remediation is F2 scope (T1 AC5).
    """
    entries: list[dict] = []
    raw_text = raw_text or ""
    batch: list | None = _extract_json_array(raw_text)
    if batch is None:
        try:
            batch = json.loads(raw_text)
        except (json.JSONDecodeError, TypeError):
            batch = None

    if not isinstance(batch, list):
        # Unparseable output — degrade EVERY finding to uncertain.
        for i, f in enumerate(findings):
            entries.append({
                "index": i,
                "finding": f,
                "classification": "uncertain",
                "justification": FP_SCREEN_FAILED_JUSTIFICATION,
                "remediable": False,
                "screen_failed": True,
            })
        return entries, True

    reviewed = {
        item.get("index"): item
        for item in batch
        if isinstance(item, dict) and isinstance(item.get("index"), int)
    }
    if not reviewed and batch and all(isinstance(item, dict) for item in batch):
        # Model omitted explicit indexes — fall back to positional matching
        # (same-count arrays), keeping the caution-first rules intact.
        reviewed = {i: item for i, item in enumerate(batch)}
    for i, f in enumerate(findings):
        item = reviewed.get(i, {})
        classification = item.get("classification", "uncertain")
        if classification not in FP_SCREEN_VALID_CLASSIFICATIONS:
            classification = "uncertain"
        if not isinstance(item, dict) or "classification" not in item:
            justification = FP_SCREEN_MISSING_JUSTIFICATION
        elif item.get("classification") not in FP_SCREEN_VALID_CLASSIFICATIONS:
            justification = (
                f"Classification {item.get('classification')!r} not recognized — "
                "normalized to uncertain (caution-first)."
            )
        else:
            justification = item.get("justification", "") or ""
        remediable = (
            classification == "confident-false-positive"
            and f.get("severity") in ("critical", "high")
        )
        entries.append({
            "index": i,
            "finding": f,
            "classification": classification,
            "justification": justification,
            "remediable": remediable,
            "screen_failed": False,
        })
    return entries, False


def _fp_classification_for(finding: dict, fp_screen_results: list[dict]) -> str | None:
    """Return the screen classification for *finding*, or None when the
    finding was not screened (non-ruff finding, or screen skipped)."""
    entry = _fp_entry_for(finding, fp_screen_results)
    return entry.get("classification") if entry else None


def _fp_entry_for(finding: dict,
                  fp_screen_results: list[dict] | None) -> dict | None:
    """The screen entry for *finding* (identity or equality match), else None."""
    for entry in fp_screen_results or []:
        if entry.get("finding") is finding or entry.get("finding") == finding:
            return entry
    return None


def _fp_entry_waived(finding: dict,
                     fp_screen_results: list[dict] | None) -> bool:
    """Whether the producer accepted *finding* as a false positive."""
    entry = _fp_entry_for(finding, fp_screen_results)
    return bool(entry and entry.get("waived"))


def _fp_finding_key(finding: dict) -> str:
    """Stable deduplication key for a screened finding.

    ``<linter>:<rule>:<file>:<line>`` — the identity a tracking chore is
    deduplicated on (SA-0MVZNECSD005XB42 AC1). The key is recorded verbatim
    after ``CFP-Chore-Key:`` in the chore description and searched for with
    ``wl list`` (case-insensitive substring over id/title/description).
    """
    linter = (finding.get("linter") or "ruff").strip().lower()
    code = (finding.get("code") or "?").strip()
    file = finding.get("file") or "?"
    try:
        line = int(finding.get("line") or 0)
    except (TypeError, ValueError):
        line = 0
    return f"{linter}:{code}:{file}:{line}"


def _audit_verification_command(finding: dict) -> str:
    """Exact ruff command that reproduces a candidate-false-positive finding.

    Recorded on the tracking chore so a later re-verification sweep can
    re-run it and decide whether the finding still fires
    (SA-0MW7Z1JCE009G6J3 AC1). The path is normalised to repository-relative
    form so the command is stable across worktrees. An empty string is
    returned for a non-ruff finding (no safe command can be derived).
    """
    linter = (finding.get("linter") or "ruff").strip().lower()
    code = str(finding.get("code") or "").strip()
    if linter != "ruff" or not code:
        return ""
    path = _repo_relative_path(str(finding.get("file") or ""))
    if not path:
        return ""
    return f"ruff check --isolated --select {code} {path}"


def _audit_content_fingerprint(finding: dict) -> str:
    """sha256 of the finding target's bytes + rule code (file hash + rule).

    Mirrors ``refactor.workitem_creation.compute_content_fingerprint`` so both
    producers record a comparable fingerprint (SA-0MW7Z1JCE009G6J3 AC1).
    Returns an empty string when the target cannot be read.
    """
    raw = str(finding.get("file") or "").strip()
    if not raw:
        return ""
    candidate = raw
    if not os.path.isabs(candidate):
        candidate = os.path.join(str(TARGET_PROJECT_ROOT), raw)
    try:
        with open(candidate, "rb") as handle:
            content = handle.read()
    except (OSError, ValueError):
        return ""
    digest = hashlib.sha256()
    digest.update(content)
    digest.update(b"\x00")
    digest.update(str(finding.get("code") or "").encode("utf-8"))
    return digest.hexdigest()


def _normalise_waiver(data: object) -> dict | None:
    """Normalise a waiver record to ``{linter, rule, file, line,
    justification, author}``; ``None`` when unusable.

    A waiver without a rule or a file cannot identify a finding, so it is
    dropped (never a blanket suppression). ``line`` is optional: a waiver
    without a line accepts that rule for the whole file, which survives
    unrelated line drift.
    """
    if not isinstance(data, dict):
        return None
    rule = data.get("rule") or data.get("code")
    file = data.get("file")
    if not rule or not file:
        return None
    line: object = data.get("line")
    if isinstance(line, str) and line.strip().isdigit():
        line = int(line.strip())
    if not isinstance(line, int) or line < 0:
        line = 0
    return {
        "linter": str(data.get("linter") or "ruff").strip().lower(),
        "rule": str(rule).strip(),
        "file": str(file),
        "line": line,
        "justification": str(
            data.get("justification") or data.get("reason") or ""
        ),
        "author": str(data.get("author") or ""),
    }


def _parse_audit_waivers(comments: Sequence[dict] | None) -> list[dict]:
    """Collect accepted-false-positive waivers from item *comments*.

    Each waiver is a comment line ``AUDIT-FP-WAIVER: <json>`` (see
    ``AUDIT_WAIVER_MARKER``). Malformed payloads are ignored silently — a
    broken waiver must never suppress a finding.
    """
    waivers: list[dict] = []
    for comment in comments or []:
        text = comment.get("comment") if isinstance(comment, dict) else comment
        for raw_line in str(text or "").splitlines():
            line = raw_line.strip()
            if not line.startswith(AUDIT_WAIVER_MARKER):
                continue
            payload = line[len(AUDIT_WAIVER_MARKER):].strip()
            try:
                data = json.loads(payload)
            except (TypeError, ValueError):
                continue
            waiver = _normalise_waiver(data)
            if waiver is not None:
                waivers.append(waiver)
    return waivers


def _collect_audit_waivers(wi: dict | None,
                           comments: Sequence[dict] | None) -> list[dict]:
    """Every accepted-false-positive waiver attached to *wi*.

    Reads the comment markers (the transport the worklog CLI supports
    today) and, defensively, a ``findings`` list on the item's
    ``auditWaiver`` field should a future store come to persist one. The
    parser only keeps ``{reason, author, waivedAt}`` today, so the field is
    normally empty and comments are authoritative.
    """
    waivers = _parse_audit_waivers(comments)
    if isinstance(wi, dict):
        field = wi.get("auditWaiver")
        if isinstance(field, dict):
            for raw in field.get("findings") or []:
                waiver = _normalise_waiver(raw)
                if waiver is not None:
                    waivers.append(waiver)
    return waivers


def _matching_waiver(finding: dict, waivers: Sequence[dict] | None) -> dict | None:
    """The waiver accepting *finding* as a false positive, or ``None``.

    Matches on rule + file (+ linter when given). A waiver with no line
    accepts the rule for the whole file; a waiver with a line matches that
    line only.
    """
    code = (finding.get("code") or "").strip().upper()
    file = finding.get("file") or ""
    linter = (finding.get("linter") or "ruff").strip().lower()
    try:
        line = int(finding.get("line") or 0)
    except (TypeError, ValueError):
        line = 0
    for waiver in waivers or []:
        if not isinstance(waiver, dict):
            continue
        # Rule codes are case-insensitive (ruff emits upper case).
        if str(waiver.get("rule") or "").strip().upper() != code:
            continue
        if waiver.get("file") != file:
            continue
        if waiver.get("linter") and waiver["linter"] != linter:
            continue
        if waiver.get("line") and int(waiver["line"]) != line:
            continue
        return waiver
    return None


def _apply_audit_waivers(entries: list[dict],
                         waivers: Sequence[dict] | None) -> int:
    """Mark screen entries whose finding a producer accepted as waived.

    Idempotent: marks ``waived``/``waived_justification`` on the entry and
    returns the number of entries newly marked. Callers re-run this after
    the remediation loop's re-screen so a waiver survives a re-classified
    finding (SA-0MVZNECSD005XB42 AC3).
    """
    marked = 0
    for entry in entries or []:
        if not isinstance(entry, dict) or entry.get("waived"):
            continue
        finding = entry.get("finding")
        if not isinstance(finding, dict):
            continue
        waiver = _matching_waiver(finding, waivers)
        if waiver is None:
            continue
        entry["waived"] = True
        entry["waived_justification"] = waiver.get("justification", "")
        marked += 1
    return marked


def _load_tracked_cfp_chores(runner: Runner,
                             worklog_dir: str | None) -> dict[str, str]:
    """Live candidate-false-positive chores, keyed by ``CFP-Chore-Key``.

    One ``wl list "<marker>" --json`` call (a case-insensitive substring
    match over id/title/description) returns every tracking chore; the
    marker following each ``CFP-Chore-Key:`` is parsed out locally, so a run
    with many findings still pays exactly one lookup. Only non-terminal
    ``chore`` items count: a completed/deleted chore no longer tracks a
    finding (SA-0MVZNECSD005XB42 AC1).

    A failed lookup returns an empty mapping: failing safe means creating a
    tracking chore rather than losing one.
    """
    try:
        data = _run_wl(
            runner, ["wl", "list", CFP_CHORE_KEY_PREFIX, "--json"],
            worklog_dir=worklog_dir,
        )
    except RuntimeError:
        return {}
    if not isinstance(data, dict):
        return {}
    tracked: dict[str, str] = {}
    for item in data.get("workItems") or []:
        if not isinstance(item, dict):
            continue
        if (item.get("issueType") or "").strip().lower() != "chore":
            continue
        status = (item.get("status") or "").strip().lower()
        if status in CFP_CHORE_KEY_TERMINAL_STATUSES:
            continue
        chore_id = item.get("id")
        if not chore_id:
            continue
        haystack = f"{item.get('title', '')}\n{item.get('description', '')}"
        for found in _CFP_CHORE_KEY_RE.findall(haystack):
            tracked.setdefault(found, chore_id)
    return tracked


def _repo_relative_path(path: str,
                        repo_root_fn: object = None) -> str:
    """Normalise *path* to the repository-relative form used by refactor keys.

    A CFP finding may carry an absolute path (ruff reports the filename as
    passed) while Refactor-family identities are always repository-relative
    (SA-0MW7Z11PV003V7O2). Both sides must be normalised before the
    cross-family comparison. This reuses the refactor skill's shared
    ``_repo_relative_path`` helper when importable (the same helper the
    worktree-path recording bug specifies) and falls back to a lightweight
    local normaliser (strip ``./``/trailing slash; make absolute paths
    relative to the detected project root) so twin matching never depends on
    a successful cross-skill import.

    Args:
        path: The path to normalise.
        repo_root_fn: Optional injected normaliser (tests); defaults to the
            refactor helper or the local fallback.

    Returns:
        A POSIX-normalised, repository-relative path (``""`` for empties).
    """
    text = str(path or "").strip()
    if not text:
        return ""
    if repo_root_fn is not None:
        normalised = str(repo_root_fn(text)).strip()
        return normalised
    try:
        from refactor.workitem_creation import _repo_relative_path as _rel
        return str(_rel(text)).strip()
    except (ImportError, ModuleNotFoundError):
        value = text.replace("\\", "/")
        if os.path.isabs(value):
            try:
                value = os.path.relpath(value, str(TARGET_PROJECT_ROOT))
            except (ValueError, OSError):
                pass
        while value.startswith("./"):
            value = value[2:]
        if value != "/" and value:
            value = value.rstrip("/")
        return value


def _normalise_refactor_key(key: str, repo_root_fn: object = None) -> str:
    """Normalise a ``Refactor-Finding-Key`` for cross-family comparison."""
    text = str(key or "").strip()
    if ":" in text:
        code, path = text.split(":", 1)
    else:
        code, path = text, ""
    return f"{code.strip()}:{_repo_relative_path(path, repo_root_fn)}"


def _load_refactor_finding_items(runner: Runner,
                                 worklog_dir: str | None) -> dict[str, str]:
    """Live Refactor-family items, keyed by finding identity (one lookup).

    The refactor producer stores ``Refactor-Finding-Key: <code>:<path>`` in
    every item description (SA-0MWE1E4GQ004E1JG). Consulting that family
    before minting a CFP chore stops the audit producer from creating a
    blind twin of an already-tracked refactor smell (SA-0MWE1EAR30045VHO
    AC2). One ``wl list "Refactor-Finding-Key:" --json`` call returns every
    carrying item; each marker is parsed locally and keyed by its normalised
    identity. Only non-terminal items count.

    A failed lookup returns an empty mapping: failing safe means creating
    the chore (the cross-reference is best-effort, never a suppression).
    """
    try:
        data = _run_wl(
            runner, ["wl", "list", "Refactor-Finding-Key:", "--json"],
            worklog_dir=worklog_dir,
        )
    except RuntimeError:
        return {}
    if not isinstance(data, dict):
        return {}
    by_key: dict[str, str] = {}
    for item in data.get("workItems") or []:
        if not isinstance(item, dict):
            continue
        status = (item.get("status") or "").strip().lower()
        if status in CFP_CHORE_KEY_TERMINAL_STATUSES:
            continue
        item_id = item.get("id")
        if not item_id:
            continue
        haystack = f"{item.get('title', '')}\n{item.get('description', '')}"
        for found in _REFACTOR_FINDING_KEY_RE.findall(haystack):
            by_key.setdefault(_normalise_refactor_key(found), item_id)
    return by_key


def _refactor_twin_id(refactor_items: dict[str, str],
                      finding: dict) -> str | None:
    """The Refactor item id tracking *finding*'s identity, or ``None``.

    The identity is ``<code>:<repo-relative path>`` — the line number is
    deliberately excluded so line drift cannot break the cross-family match
    (SA-0MWE1EAR30045VHO AC1/AC2).
    """
    code = str(finding.get("code") or "?").strip()
    file = str(finding.get("file") or "").strip()
    if not code or not file:
        return None
    return refactor_items.get(
        _normalise_refactor_key(f"{code}:{file}")
    )


def _augment_chore_with_refactor_twin(description: str,
                                      twin_id: str) -> str:
    """Append the ``Refactor-Twin: <id>`` cross-reference to a chore description."""
    text = str(description or "").rstrip()
    if not text:
        return f"{REFACTOR_TWIN_MARKER} {twin_id}"
    if REFACTOR_TWIN_MARKER in text:
        return text
    return f"{text}\n\n{REFACTOR_TWIN_MARKER} {twin_id}"


def _is_cfp_tracker_item(wi: dict | None) -> bool:
    """Whether *wi* is an audit-generated candidate-false-positive tracker.

    Tracking chores are bookkeeping for a finding the audit already reported
    on the audited item; flagging them for producer review re-arms the
    release gate on every audit cycle without asking the producer anything
    new (SA-0MVZNECSD005XB42 AC2/AC4).
    """
    if not isinstance(wi, dict):
        return False
    if (wi.get("issueType") or "").strip().lower() != "chore":
        return False
    haystack = f"{wi.get('title') or ''}\n{wi.get('description') or ''}"
    return CFP_CHORE_KEY_PREFIX in haystack or FP_CHORE_ANNOTATION in haystack


def _resolve_fp_screen_batch_size() -> int:
    """Resolve the false-positive screen batch size from the env var.

    Defaults to ``FP_SCREEN_BATCH_SIZE_DEFAULT`` (500); invalid values
    (non-int, zero, negative) are ignored with a warning and the default
    is used (SA-0MSYPAV1R000SMHK AC2).
    """
    try:
        value = int(os.environ.get(FP_SCREEN_BATCH_SIZE_ENV, ""))
    except (TypeError, ValueError):
        return FP_SCREEN_BATCH_SIZE_DEFAULT
    if value <= 0:
        print(
            f"Warning: {FP_SCREEN_BATCH_SIZE_ENV}={value!r} is not a "
            f"positive integer; using default batch size "
            f"{FP_SCREEN_BATCH_SIZE_DEFAULT}.",
            file=sys.stderr,
        )
        return FP_SCREEN_BATCH_SIZE_DEFAULT
    return value


def _screen_ruff_findings(issue_id: str, findings: list[dict],
                          pi_bin: str, resolved_model: str,
                          debug_log: str | None, timeout: int | None,
                          ac_fallback_used: threading.Event,
                          priority: int | None = None,
                          project_root: Path | None = None) -> list[dict]:
    """Model-judged false-positive screen over ruff findings (F1 scope).

    Classifies each ruff finding via one or more batched Pi calls
    (``FP_SCREEN_CONTEXT``); non-ruff findings are never sent to the screen.
    Returns one entry per ruff finding (see ``_parse_fp_screen_response``
    for the schema) or ``[]`` when there are no ruff findings — the screen
    is skipped entirely, so zero Pi calls happen (T1 AC3).

    When the ruff finding set exceeds ``FP_SCREEN_BATCH_SIZE_DEFAULT``
    (configurable via ``AUDIT_FP_SCREEN_BATCH_SIZE``), findings are
    chunked into bounded batches so no single Pi invocation exceeds the
    OS ``ARG_MAX`` limit (SA-0MSYPAV1R000SMHK AC1/AC2).

    Caution-first degradation (T1 AC2): a provider error, timeout,
    concurrency-limit marker, unparseable output, or RuntimeError from the
    Pi call marks EVERY finding ``uncertain`` (never
    ``confident-false-positive``) and sets ``ac_fallback_used`` so a
    verdict derived from the failed screen restores the pre-audit state
    instead of demoting.
    """
    ruff_findings = [f for f in (findings or []) if f.get("linter") == "ruff"]
    if not ruff_findings:
        return []

    batch_size = _resolve_fp_screen_batch_size()

    # Build the shared prompt preamble (constant across batches)
    preamble = (
        "[READ-ONLY AUDIT] You are performing a read-only audit. "
        "Do NOT close, modify, or delete any work items; you MAY create "
        "a chore work item to track a false-positive finding (config-fix "
        "remediation). "
        "Do NOT execute any wl, git, or other state-modifying commands. "
        f"{_JSON_CONTRACT_INSTRUCTION}\n\n"
        "Classify each ruff lint finding below as either 'genuine' (a real "
        "defect that should stay), 'confident-false-positive' (the rule "
        "misfires for this file and the finding is not a real defect), or "
        "'uncertain'. Err on the side of caution: when in doubt, choose "
        "'uncertain'.\n\n"
        "Return ONLY a JSON array of objects, each with keys 'index' "
        "(integer, matching the input), 'classification' (one of: "
        "genuine, confident-false-positive, uncertain) and 'justification' "
        "(a one-line written reason).\n\n"
    )

    # Merge map: global_index -> parsed entry
    merged: dict[int, dict] = {}
    screen_failed = False
    batch_count = 0

    for batch_start in range(0, len(ruff_findings), batch_size):
        batch_end = min(batch_start + batch_size, len(ruff_findings))
        batch = ruff_findings[batch_start:batch_end]

        # Re-index within the batch (0 .. batch_size-1) for the model
        finding_list_json = json.dumps([
            {
                "index": i,
                "file": f.get("file", "?"),
                "line": f.get("line", 0),
                "severity": f.get("severity", "?"),
                "code": f.get("code", "?"),
                "message": f.get("message", ""),
            }
            for i, f in enumerate(batch)
        ])
        prompt = preamble + f"Findings: {finding_list_json}"

        try:
            result = _call_pi_and_maybe_log(
                issue_id, FP_SCREEN_CONTEXT, prompt, model=resolved_model,
                pi_bin=pi_bin, debug_log=debug_log, timeout=timeout,
                ac_fallback_used=ac_fallback_used, child_screen=True,
                json_expected=True,
                priority=priority,
                project_root=project_root,
            )
        except RuntimeError as exc:
            screen_failed = True
            ac_fallback_used.set()
            print(
                f"Warning: Pi call failed for false-positive screen batch "
                f"{batch_start // batch_size + 1}: {exc} — all findings "
                f"in this batch defaulted to uncertain (caution-first).",
                file=sys.stderr,
            )
            # Degrade the entire batch
            for i in range(batch_start, batch_end):
                if i not in merged:
                    merged[i] = {
                        "index": i,
                        "finding": ruff_findings[i],
                        "classification": "uncertain",
                        "justification": FP_SCREEN_FAILED_JUSTIFICATION,
                        "remediable": False,
                        "screen_failed": True,
                    }
            batch_count += 1
            continue

        degraded = bool(
            result.get("_provider_error")
            or result.get("_timeout")
            or result.get("_concurrency_timeout")
        )
        if degraded:
            screen_failed = True
            # Infra failure: _call_pi already set ac_fallback_used for
            # timeout/concurrency/provider-error paths.
            print(
                f"Warning: false-positive screen batch {batch_start // batch_size + 1} "
                f"degraded (provider error / timeout / concurrency limit) — "
                f"all findings in this batch defaulted to uncertain "
                f"(caution-first).",
                file=sys.stderr,
            )
            for i in range(batch_start, batch_end):
                if i not in merged:
                    merged[i] = {
                        "index": i,
                        "finding": ruff_findings[i],
                        "classification": "uncertain",
                        "justification": FP_SCREEN_FAILED_JUSTIFICATION,
                        "remediable": False,
                        "screen_failed": True,
                    }
            batch_count += 1
            continue

        raw_text = result.get("extracted_text", "") or result.get("evidence", "") or ""
        batch_entries, batch_failed = _parse_fp_screen_response(raw_text, batch)
        if batch_failed:
            screen_failed = True
            print(
                "Warning: unparseable Pi output for false-positive screen "
                f"batch {batch_start // batch_size + 1} — all findings in "
                f"this batch defaulted to uncertain (caution-first).",
                file=sys.stderr,
            )
            for i in range(batch_start, batch_end):
                if i not in merged:
                    merged[i] = {
                        "index": i,
                        "finding": ruff_findings[i],
                        "classification": "uncertain",
                        "justification": FP_SCREEN_FAILED_JUSTIFICATION,
                        "remediable": False,
                        "screen_failed": True,
                    }
        # Merge entries back using the global index
        for entry in batch_entries:
            global_idx = entry["index"] + batch_start
            merged[global_idx] = {
                "index": global_idx,
                "finding": ruff_findings[global_idx],
                "classification": entry["classification"],
                "justification": entry["justification"],
                "remediable": entry.get("remediable", False) and (
                    ruff_findings[global_idx].get("severity") in ("critical", "high")
                ),
                "screen_failed": entry.get("screen_failed", False),
            }
        batch_count += 1

    if screen_failed:
        ac_fallback_used.set()

    # Sort by global index and return
    entries = [merged[i] for i in range(len(ruff_findings)) if i in merged]

    if len(entries) != len(ruff_findings):
        # Some findings are still missing (shouldn't happen, but safety net)
        ac_fallback_used.set()
        for i, f in enumerate(ruff_findings):
            if i not in merged:
                entries.append({
                    "index": i,
                    "finding": f,
                    "classification": "uncertain",
                    "justification": FP_SCREEN_MISSING_JUSTIFICATION,
                    "remediable": False,
                    "screen_failed": True,
                })
        entries.sort(key=lambda e: e["index"])

    return entries

def _effective_blocking_findings(cq_findings: list[dict],
                                 fp_screen_results: list[dict]) -> list[dict]:
    """Findings that still block closure after the false-positive screen.

    Only ``confident-false-positive`` critical/high findings are screened
    out; ``uncertain`` (caution-first) and ``genuine`` findings remain
    blocking (SA-0MST01O4G002VPBR AC4). Non-ruff findings are never
    screened and always block at critical/high.
    """
    blocking = []
    for f in cq_findings or []:
        if f.get("severity") not in ("critical", "high"):
            continue
        if _fp_classification_for(f, fp_screen_results or []) == "confident-false-positive":
            continue
        if _fp_entry_waived(f, fp_screen_results):
            # Producer accepted this finding as a false positive
            # (SA-0MVZNECSD005XB42 AC3) — excluded from blocking checks.
            continue
        blocking.append(f)
    return blocking


def _default_max_remediation_iterations() -> int:
    """Resolve the config-fix iteration cap (env-configurable, T2 AC5).

    ``AUDIT_REMEDIATION_MAX_ITERATIONS`` overrides the default 3; invalid
    values (non-int, zero, negative) fail closed to the default.
    """
    try:
        value = int(os.environ.get(AUDIT_REMEDIATION_MAX_ITERATIONS_ENV, ""))
    except (TypeError, ValueError):
        return REMEDIATION_MAX_ITERATIONS_DEFAULT
    return value if value > 0 else REMEDIATION_MAX_ITERATIONS_DEFAULT


def _commit_config_remediation(runner: Runner, config_path: Path,
                               project_root: Path,
                               issue_id: str | None = None) -> str | None:
    """Commit the applied ruff config fix locally (no push). T2 AC3 / F2 AC3.

    Stages only the config file and commits with
    ``REMEDIATION_COMMIT_MESSAGE`` (plus the work-item id when known so
    the message references the work item — F2 AC3). Returns the short
    commit sha, or None when the commit failed (nothing to commit, git
    error).

    Refuses — returning ``None`` without staging or committing — when the
    commit would land on ``dev`` in the **main checkout**: that poisons the
    shared ref and blocks every worktree start (SA-0MWM8XZNI0028SRU). A
    deliberate operator hot-fix can opt in with
    ``ALLOW_MAIN_CHECKOUT_DEV_COMMIT=1``.
    """
    refusal = main_checkout_dev_commit_refusal(project_root)
    if refusal:
        print(
            f"audit remediation commit skipped: {refusal}",
            file=sys.stderr,
        )
        return None
    try:
        rel = config_path.relative_to(project_root)
    except ValueError:
        rel = config_path
    message = REMEDIATION_COMMIT_MESSAGE
    if issue_id:
        message = f"{message} — {issue_id}"
    try:
        runner(["git", "add", "--", str(rel)])
        proc = runner(["git", "commit", "-m", message])
        if getattr(proc, "returncode", 0) != 0:
            return None
        head = runner(["git", "rev-parse", "--short", "HEAD"])
        sha = getattr(head, "stdout", "").strip()
        return sha or None
    except Exception:  # noqa: BLE001 -- remediation must never crash the audit
        return None


def _fp_remediation_change_summary(targets: list[dict]) -> str:
    """Human-readable summary of the per-file-ignores change applied.

    Renders ``file -> code1, code2`` for each flagged file in the
    remediated target set (F2: per-iteration config-change note).
    """
    by_file: dict[str, list[str]] = {}
    for t in targets or []:
        finding = t.get("finding", {}) if isinstance(t, dict) else {}
        file = finding.get("file", "")
        code = finding.get("code", "")
        if file and code:
            by_file.setdefault(file, [])
            if code not in by_file[file]:
                by_file[file].append(code)
    return "; ".join(
        f"{f} -> {', '.join(sorted(codes))}" for f, codes in by_file.items()
    ) or "per-file-ignores"


def _create_chore_item(runner: Runner, *, title: str, description: str,
                       worklog_dir: str | None) -> str | None:
    """Create a ``chore`` work item via ``wl create`` (F3 scope).

    Dispatches through ``_run_wl`` so ``--worklog-dir`` resolves via
    ``_resolve_worklog_flags`` (explicit dir / prefix-to-sibling — sibling
    project audits create the chore in the owning project's worklog,
    SA-0MST01PBJ008100Y AC5). Returns the new work-item id, or ``None``
    when creation failed — the caller handles the failure fail-safely
    (F3 AC5: the remediation commit still stands, the finding stays
    blocking 'genuine', the failure is recorded in the report).
    """
    cmd = ["wl", "create", "--issue-type", "chore",
           "--title", title, "--description", description, "--json"]
    try:
        data = _run_wl(runner, cmd, worklog_dir=worklog_dir)
    except RuntimeError as exc:
        print(f"Warning: chore-item creation failed: {exc}", file=sys.stderr)
        return None
    if not isinstance(data, dict) or data.get("success") is False:
        return None
    wi = data.get("workItem", {})
    if not isinstance(wi, dict):
        return None
    return wi.get("id") or None


def _chore_description_for_cfp_decision(
    finding: dict, entry: dict, key: str, issue_id: str | None = None,
) -> str:
    """Description for a medium/low candidate-false-positive chore.

    Carries the machine-readable ``CFP-Chore-Key`` dedup marker
    (``CFP_CHORE_KEY_PREFIX``) and the one-off acceptance recipe, so the
    finding is tracked exactly once (SA-0MVZNECSD005XB42 AC1/AC3).
    """
    code = finding.get("code", "?")
    file = finding.get("file", "?")
    line = finding.get("line", 0)
    waiver_target = issue_id or "<audited-item-id>"
    verification_command = _audit_verification_command(finding)
    fingerprint = _audit_content_fingerprint(finding)
    tracking = ""
    if verification_command:
        tracking += f"\n{AUDIT_VERIFICATION_CMD_MARKER} {verification_command}"
    if fingerprint:
        tracking += f"\n{AUDIT_FINGERPRINT_MARKER} {fingerprint}"
    return (
        f"False-positive candidate (medium/low severity). "
        f"{code} in {file}:{line} — {entry.get('justification', '')}. "
        f"{FP_CHORE_ANNOTATION}.\n\n"
        f"{CFP_CHORE_KEY_PREFIX} {key}"
        f"{tracking}\n\n"
        "Accept it once with:\n"
        f"`python3 $(skill_path audit)/scripts/audit_waiver.py add {waiver_target} "
        f"--rule {code} --file {file} --line {line} "
        "--justification \"<why this is a false positive>\"`\n\n"
        "An accepted finding no longer creates a chore and no longer enters "
        "the producer-review queue."
    )


def _chore_description_for_fix(entries: list[dict], sha: str) -> str:
    """Description for a config-fix chore: links each remediated false-
    positive finding (file, rule, justification) and the local commit sha
    (F3 AC1)."""
    lines = []
    for e in entries or []:
        finding = e.get("finding", {}) if isinstance(e, dict) else {}
        lines.append(
            f"- {finding.get('code', '?')} in {finding.get('file', '?')}:"
            f"{finding.get('line', 0)} — {e.get('justification', '')}"
        )
    body = "\n".join(lines) or "(no finding details)"
    return (
        "Ruff false positives remediated by a minimal per-file-ignores "
        f"config fix.\n{body}\n\nSilenced by config commit {sha}."
    )


def _run_remediation_loop(
    issue_id: str,
    cq_findings: list[dict],
    fp_screen_results: list[dict],
    runner: Runner,
    pi_bin: str,
    resolved_model: str,
    debug_log: str | None,
    timeout: int | None,
    ac_fallback_used: threading.Event,
    project_root: Path,
    worklog_dir: str | None,
    work_item: dict,
    content_fingerprint: str | None,
    acceptance_criteria: list[dict] | None = None,
    waivers: Sequence[dict] | None = None,
) -> dict:
    """Confident-false-positive config remediation loop (F2 scope).

    For each remediable (confident-false-positive critical/high) ruff
    finding the loop: applies a MINIMAL per-file-ignores config edit
    (``apply_ruff_remediation``), commits it locally (no push), recomputes
    the content fingerprint AFTER the commit (working tree clean), re-runs
    the scoped code-quality scan ONLY (``fix=False``, same changed-file
    scoping — the pipeline is never restarted), and re-classifies remaining
    ruff findings via the screen. Capped at
    ``_default_max_remediation_iterations()`` iterations per audit run.

    Uncertain findings never enter the loop (no config edit, no commit —
    T2 AC6). A finding still persisting after the cap is demoted to
    blocking ``genuine`` annotated ``REMEDIATION_EXHAUSTED_ANNOTATION``
    (T2 AC5).

    Returns a results dict (also the source of truth for the report):
      ``{"iterations", "max_iterations", "exhausted", "commits":
        [{"sha", "file", "fingerprint_after"}], "fingerprint_before",
        "fingerprint_after", "cq_findings", "fp_screen_results",
        "chore_items": [{"id", "commit_sha"}],
        "chores_created", "chores_reused": [{"id", "key"}],
        "waived_findings": [{"key", "finding", "justification"}],
        "chore_failures": [{"commit_sha"|"finding", "error"}]}``

    *acceptance_criteria* (SA-0MX1UQUII001SXTX) is the prefetched raw
    AC-row list shared by every schema-3 fingerprint computation in the
    audit; the re-hash after each remediation commit reuses it (zero extra
    ``wl ac show`` reads) unless it was unavailable, in which case the
    computation's own fetch runs (and fails open to ``None`` exactly like
    the Phase 1 capture).

    *waivers* are producer-accepted false positives; waived findings never
    get a tracking chore and never block (SA-0MVZNECSD005XB42 AC3).

    A refusal from ``main_checkout_dev_commit_refusal`` (audit launched from
    the main checkout's ``dev``) skips ONLY the config-edit/commit path. The
    bookkeeping below — the tracked-work-items block, the fail-safe demotion
    and the fingerprint — never touches the working tree, so it still runs:
    skipping it left every candidate false positive untracked and made a
    passing audit re-arm ``needsProducerReview`` (SA-0MX36XCJE0088IGL,
    regression of SA-0MVZNECSD005XB42 AC2).
    """
    max_iterations = _default_max_remediation_iterations()
    results: dict = {
        "iterations": 0,
        "max_iterations": max_iterations,
        "exhausted": False,
        "commits": [],
        "chore_items": [],
        "chores_created": 0,
        "chores_reused": [],
        "waived_findings": [],
        "chore_failures": [],
        "fingerprint_before": content_fingerprint,
        "fingerprint_after": content_fingerprint,
        "cq_findings": cq_findings,
        "fp_screen_results": fp_screen_results,
    }
    _apply_audit_waivers(results["fp_screen_results"], waivers)
    # Never apply a remediation we cannot commit: a per-file-ignores edit left
    # uncommitted in the main checkout's ``dev`` would dirty the shared
    # checkout and block every worktree start / finish gate
    # (SA-0MWM8XZNI0028SRU). This is the same policy as
    # ``_commit_config_remediation``'s own guard, applied *before* the working
    # tree is touched so the refusal leaves no residue.
    remediation_refusal = main_checkout_dev_commit_refusal(project_root)
    # A refusal skips ONLY the config-edit/commit path (SA-0MX36XCJE0088IGL):
    # returning here discarded the tracked-work-items block too, leaving every
    # candidate false positive untracked so a passing audit re-armed
    # --needs-producer-review.
    remediation_allowed = not remediation_refusal
    if remediation_refusal:
        print(
            f"audit remediation skipped: {remediation_refusal}",
            file=sys.stderr,
        )
        results["remediation_refused"] = remediation_refusal
    else:
        try:
            from code_review.scripts.code_quality import run_code_quality
            from code_review.scripts.linter_runner import (
                apply_ruff_remediation,
                locate_ruff_config,
            )
        except ImportError:
            # Remediation tooling unavailable — nothing to remediate.
            return results

    iteration = 0
    while remediation_allowed and iteration < max_iterations:
        targets = [
            e for e in results["fp_screen_results"] if e.get("remediable")
        ]
        if not targets:
            break
        # Skip E902 (IO error) and machine-absolute-path findings — they
        # cannot be remediated via per-file-ignores and would produce
        # junk config keys (SA-0MSXVXVUL0011JKX).  Filtering here prevents
        # ``locate_ruff_config`` from creating a root ruff.toml when all
        # remaining targets are un-remediable.
        targets = [
            t for t in targets
            if not (t.get("finding", {}).get("code") == "E902"
                    or os.path.isabs(t.get("finding", {}).get("file", "")))
        ]
        if not targets:
            break
        config_path = locate_ruff_config(project_root)
        if not apply_ruff_remediation(config_path, targets):
            # Nothing to add — the config cannot silence these findings.
            results["exhausted"] = True
            break
        sha = _commit_config_remediation(runner, config_path, project_root,
                                          issue_id)
        change = _fp_remediation_change_summary(targets)
        # Track the applied config fix with a chore work item linking the
        # findings + commit sha (F3 AC1). Failure is fail-safe (F3 AC5):
        # the commit stands; the failure is recorded and the affected
        # finding stays blocking 'genuine' (post-loop pass below).
        chore_id = _create_chore_item(
            runner,
            title=f"ruff false positives silenced by config fix {sha}",
            description=_chore_description_for_fix(targets, sha),
            worklog_dir=worklog_dir,
        )
        if chore_id:
            results["chore_items"].append({
                "id": chore_id, "commit_sha": sha,
            })
        else:
            results["chore_failures"].append({
                "commit_sha": sha, "change": change,
                "error": "wl create failed",
            })
        new_fp = _compute_content_fingerprint(
            runner, issue_id, worklog_dir=worklog_dir, work_item=work_item,
            acceptance_criteria=acceptance_criteria,
        )
        results["commits"].append({
            "sha": sha,
            "file": str(config_path),
            "change": change,
            "fingerprint_after": new_fp,
        })
        # Re-run the code-quality scan ONLY (no phase re-entry): same
        # scope resolution as the Phase 1 scan, fix=False (T2 AC4,
        # SA-0MUI5ZYO6002W3KD AC5). An empty scope skips the re-scan
        # (keeping the prior findings) rather than widening to the whole
        # repository.
        cq_scope_files = _resolve_code_quality_scope(
            runner, issue_id, work_item=work_item,
            project_root=project_root,
        )
        if not cq_scope_files:
            print(
                f"Warning: remediation re-scan skipped: "
                f"{_CODE_QUALITY_SCOPE_EMPTY_REASON} — keeping prior "
                "findings.",
                file=sys.stderr,
            )
        else:
            try:
                cq_result = run_code_quality(
                    project_root=project_root, runner=runner, fix=False,
                    files=cq_scope_files,
                )
                if cq_result.get("success", False):
                    results["cq_findings"] = cq_result.get("findings", [])
            except Exception as exc:  # noqa: BLE001 -- scan failure keeps prior findings
                print(
                    f"Warning: remediation re-scan failed: {exc} — "
                    "keeping prior findings.",
                    file=sys.stderr,
                )
        # Re-classify remaining ruff findings via the screen.
        results["fp_screen_results"] = _screen_ruff_findings(
            issue_id, results["cq_findings"], pi_bin, resolved_model,
            debug_log, timeout, ac_fallback_used,
        )
        # A waiver survives the re-screen: the finding is re-classified
        # from scratch, so re-mark the accepted ones (AC3).
        _apply_audit_waivers(results["fp_screen_results"], waivers)
        results["fingerprint_after"] = new_fp
        iteration += 1

    results["iterations"] = iteration
    if (
        iteration >= max_iterations
        and any(e.get("remediable") for e in results["fp_screen_results"])
    ):
        # Cap exhaustion: the finding persists after max iterations.
        results["exhausted"] = True
    if results.get("exhausted"):
        # Persisting remediable findings become blocking 'genuine' with the
        # exhaustion annotation (T2 AC5) — never silently suppressed.
        for e in results["fp_screen_results"]:
            if e.get("remediable"):
                e["classification"] = "genuine"
                e["remediable"] = False
                e["remediation_exhausted"] = True
                e["justification"] = (
                    f"{e.get('justification', '')} — "
                    f"{REMEDIATION_EXHAUSTED_ANNOTATION}"
                ).strip(" —")

    # ── Tracked work items (F3 AC1/AC2/AC3) ────────────────────────────────
    # AC2: every medium/low confident-false-positive finding gets a
    # tracking chore (no config change, no commit link) annotated for a
    # producer decision. AC3: uncertain and genuine findings never get a
    # work item (they are not confident-false-positive). A finding the
    # producer accepted as a false positive (waiver) gets NO chore, and a
    # finding already tracked by a live chore is REUSED rather than
    # duplicated — repeated audit runs are idempotent
    # (SA-0MVZNECSD005XB42 AC1/AC3).
    seen_chores: dict[str, str] = {}
    tracked_chores: dict[str, str] | None = None
    refactor_items: dict[str, str] | None = None
    for e in results["fp_screen_results"]:
        finding = e.get("finding", {}) if isinstance(e, dict) else {}
        if not (
            e.get("classification") == "confident-false-positive"
            and finding.get("severity") in ("medium", "low")
            and not e.get("remediation_exhausted")
        ):
            continue
        key = _fp_finding_key(finding)
        if e.get("waived"):
            results["waived_findings"].append({
                "key": key,
                "finding": finding,
                "justification": e.get("waived_justification", ""),
            })
            continue
        if tracked_chores is None:
            # One worklog lookup per run, on first need (AC1).
            tracked_chores = _load_tracked_cfp_chores(runner, worklog_dir)
        chore_id = seen_chores.get(key) or tracked_chores.get(key)
        if chore_id:
            seen_chores[key] = chore_id
            e["tracked_chore_id"] = chore_id
            results["chores_reused"].append({"id": chore_id, "key": key})
            continue
        code = finding.get("code", "?")
        file = finding.get("file", "?")
        # Cross-family twin consultation (SA-0MWE1EAR30045VHO AC2): before
        # minting a NEW chore, check once per run whether an open
        # Refactor-family item already tracks the same (rule, repo-relative
        # path) identity. On a match the chore is still created (it carries
        # needsProducerReview by design and is never auto-suppressed), but
        # its description embeds a visible ``Refactor-Twin: <id>``
        # cross-reference instead of leaving a blind parallel item.
        if refactor_items is None:
            refactor_items = _load_refactor_finding_items(runner, worklog_dir)
        twin_id = _refactor_twin_id(refactor_items, finding)
        description = _chore_description_for_cfp_decision(
            finding, e, key, issue_id,
        )
        if twin_id:
            description = _augment_chore_with_refactor_twin(
                description, twin_id
            )
        chore_id = _create_chore_item(
            runner,
            title=(
                f"ruff {code} in {file}:{finding.get('line', 0)}"
                f" — {FP_CHORE_ANNOTATION}"
            ),
            description=description,
            worklog_dir=worklog_dir,
        )
        if chore_id:
            seen_chores[key] = chore_id
            e["tracked_chore_id"] = chore_id
            results["chore_items"].append({"id": chore_id})
            results["chores_created"] += 1
        else:
            results["chore_failures"].append({
                "finding": finding,
                "error": "wl create failed",
            })

    # ── Fail-safe (F3 AC5) ────────────────────────────────────────────────
    # A failed config-fix chore leaves the affected finding blocking
    # 'genuine' (the commit stands, but the finding cannot be considered
    # tracked/resolved) — never silently suppressed. Only entries still
    # present after the re-scan are demoted; the failure itself is always
    # recorded in the report.
    failed_pairs = set()
    for f in results["chore_failures"]:
        if f.get("change"):
            for part in f["change"].split("; "):
                if " -> " in part:
                    failed_pairs.add(part)
    if failed_pairs:
        for e in results["fp_screen_results"]:
            finding = e.get("finding", {})
            key = f"{finding.get('file', '')} -> {finding.get('code', '')}"
            if key in failed_pairs and e.get("classification") != "genuine":
                e["classification"] = "genuine"
                e["remediable"] = False
                e["chore_failed"] = True
                e["justification"] = (
                    f"{e.get('justification', '')} — chore tracking failed; "
                    "finding remains blocking genuine"
                ).strip(" —")
    return results


def _phase_fetch_and_cq(ctx: _AuditContext) -> int | None:
    """Phase 2 — fetch the item + children, capture the content fingerprint,
    run the scoped code-quality scan, and extract the acceptance criteria.

    Returns 1 when the ``wl show --children`` fetch fails (a minimal failure
    report is emitted); None otherwise.
    """
    issue_id = ctx.issue_id
    json_mode = ctx.json_mode
    runner = ctx.runner
    worklog_dir = ctx.worklog_dir
    # Per-audit target project root (SA-0MULGDABC001T11L); the cwd-derived
    # constant remains the fallback so direct/legacy callers keep working.
    per_audit_root = (
        Path(ctx.per_audit_project_root)
        if ctx.per_audit_project_root else TARGET_PROJECT_ROOT
    )

    try:
        data = _run_wl(runner, ["wl", "show", issue_id, "--children", "--json"],
                       worklog_dir=worklog_dir)
    except RuntimeError as exc:
        ctx.record_script_failure("wl show", exc)
        print(f"Warning: wl show failed: {exc}", file=sys.stderr)
        # Build a minimal failure report
        fail_notice = FailureNotice(
            script_name="wl show",
            reason=str(exc),
            stderr_context=str(exc),
        )
        fail_report = fail_notice.wrap(
            f"Could not fetch work item {issue_id}. "
            "No audit report could be generated."
        )
        if json_mode:
            payload = {"error": str(exc), "script_failure": {"script_name": "wl show", "reason": str(exc)}}
            print(json.dumps(payload, indent=2))
        else:
            print(fail_report)
        return 1

    # Populate ctx early so the merge gate (below) reuses the fetched item
    # instead of issuing its own ``wl show``. ``_bind_fetched_item`` also
    # binds the TOP-LEVEL ``comments`` (``wl show --json`` returns them
    # beside ``workItem``, not nested under it) so comment-referenced
    # integration evidence is reachable (SA-0MTQAF62U0085BEV AC1/AC4).
    _bind_fetched_item(ctx, data)
    work_item = ctx.work_item
    children = ctx.children
    description = ctx.description

    # Cross-repo detection (AC2, LP-0MWDDRU1P0067SUV; implementation
    # LP-0MWDDRWBG0013CS1): with NO explicit code root, an item whose
    # delivered (touched) files live only in a SIBLING project's repository
    # must fail closed with an ``Audit scope error`` naming the sibling
    # candidate(s) — before the merge gate mutates anything in the wrong
    # repo and before any Phase 1 model call. Fail open when the touched
    # set is empty/undeterminable or any touched path exists in the owning
    # repo (same-repo launch is zero-cost).
    if ctx.owning_root:
        cross_repo_error = _detect_cross_repo_scope_error(
            runner, issue_id, work_item=work_item,
            owning_root=Path(ctx.owning_root), comments=ctx.comments,
            code_root=ctx.code_root or None,
        )
        if cross_repo_error:
            raise AuditScopeError(cross_repo_error)

    # Merge gate (SA-0MT456M27001LRTL) — very start of Phase 1, BEFORE the
    # code-quality scan, children-stage check, or surface AC assessment.
    # The item's integration evidence (owning repo, commits, wl-<id>-*
    # branch) is resolved from the item itself; if the work is not merged
    # into origin/dev it is integrated (fetch, integrate, build, test, push
    # dev). A blocked gate (integration failed) stores ctx.merge_gate_blocker
    # and returns None here so cmd_issue emits the fail-closed report — the
    # rest of Phase 1 screening and Phase 2 are never reached (AC3: never
    # proceed past Phase 1 with unmerged work).
    merge_gate_rc = _phase_merge_gate(ctx)
    if merge_gate_rc is not None:
        return None

    # Capture the content fingerprint at audit time (SA-0MSKB6US1009CNHT,
    # SA-0MVIDI8E00063OOP): a sha256 over the item's own title + description
    # (+ schema-3 AC rows) payload (zero git calls — unrelated commits /
    # working-tree changes / touched-file edits never invalidate). The
    # fingerprint is embedded in the persisted report as a versioned
    # ``Audit content fingerprint (v<schema>):`` line (marker tracks the
    # newest accepted schema) so a re-audit of an unchanged item skips the
    # pipeline (content-based freshness gate).
    # Fail-open: if the fingerprint cannot be computed (wl show failure),
    # the audit proceeds and simply stores no fingerprint.
    # ONE row read per audit (SA-0MX1UQUII001SXTX AC2): prefetch the raw
    # acceptance-criteria rows ONCE (id/position-preserving) and thread them
    # through every schema-3 fingerprint computation and the advisory/verdict
    # normalisation via ``acceptance_criteria=`` / ``raw_rows=`` — never one
    # ``wl ac show`` spawn per fingerprint call site. The schema-3 digest
    # hashes each criterion's ``status``, so the row list is later re-read
    # FRESH at the persist paths (after any AC-status reconciliation writes,
    # :func:`_phase_report`); this Phase 1 capture is the pre-write value.
    # Fail-open (AC3): an unreadable row set yields None → the fingerprint is
    # None (pipeline re-runs) — never a digest over a partial set.
    raw_ac_rows = _prefetch_ac_rows(issue_id, runner, worklog_dir)
    ctx.raw_ac_rows = raw_ac_rows or []
    if raw_ac_rows is None:
        content_fingerprint = None
    else:
        content_fingerprint = _compute_content_fingerprint(
            runner, issue_id, worklog_dir=worklog_dir, work_item=work_item,
            acceptance_criteria=raw_ac_rows,
        )

    # ------------------------------------------------------------------
    # Code quality check (before AC verification)
    # ------------------------------------------------------------------
    cq_findings: list[dict] = []
    cq_fixes_applied: int = 0
    cq_skipped_reason: str | None = None
    try:
        from code_review.scripts.code_quality import run_code_quality
        # Scoped, read-only code-quality scan (SA-0MSKB6VWU000RT58): the
        # audit lints only the resolved file scope instead of the whole
        # repo, and never mutates files (fix=False — audits are read-only).
        # The scope is the git changed-file list, falling back to the item's
        # committed touched files (Key Files + its delivered commits): on the
        # normal post-merge checkout the working tree is clean, so the
        # changed-file list is empty and the committed files are the only
        # accurate scope (SA-0MUI5ZYO6002W3KD).
        cq_scope_files = _resolve_code_quality_scope(
            runner, issue_id, work_item=work_item, comments=ctx.comments,
            project_root=per_audit_root,
        )
        if not cq_scope_files:
            # An empty scope lints NOTHING — never the whole repository.
            # ``files`` is not passed as [] / None because the linter runner
            # treats a falsy list as a whole-project scan.
            cq_skipped_reason = _CODE_QUALITY_SCOPE_EMPTY_REASON
        else:
            cq_result = run_code_quality(
                project_root=per_audit_root, runner=runner, fix=False,
                files=cq_scope_files,
            )
            if cq_result.get("success", False):
                cq_findings = cq_result.get("findings", [])
                cq_fixes_applied = cq_result.get("fixes_applied", 0)
            else:
                cq_skipped_reason = cq_result.get(
                    "error", "Code quality check failed"
                )
    except ImportError:
        # code_quality module not available — skip gracefully
        cq_skipped_reason = "code_quality module not available"
    except Exception as exc:  # noqa: BLE001 -- code_quality module not available, skip gracefully
        cq_skipped_reason = str(exc)

    ac_rows = _read_acs_rows(
        issue_id, description, runner, worklog_dir, raw_rows=raw_ac_rows,
    )
    acs = _acs_from_rows(ac_rows)

    # ------------------------------------------------------------------
    # Accepted false positives (SA-0MVZNECSD005XB42 AC3): a producer who
    # accepted a finding records a waiver on the item (comment marker
    # ``AUDIT-FP-WAIVER:``). Waived findings never create a tracking chore
    # and never block closure, so re-audits of deliberate lint patterns
    # stay quiet instead of re-arming the release gate every cycle.
    # ------------------------------------------------------------------
    ctx.audit_waivers = _collect_audit_waivers(work_item, ctx.comments)

    # ------------------------------------------------------------------
    # False-positive screen (SA-0MST01NPD007MYG4 / SA-0MST01O4G002VPBR):
    # model-judged classification of ruff findings via a single batched Pi
    # call, BEFORE the Phase-1 blocking check consumes cq_findings. The
    # screen is skipped (zero Pi calls) when the scan yields no ruff
    # findings; non-ruff findings are never sent to it. Classifications +
    # justifications feed the Phase-1 blocking decision and the report.
    # ------------------------------------------------------------------
    try:
        fp_screen_results = _screen_ruff_findings(
            issue_id=issue_id,
            findings=cq_findings,
            pi_bin=ctx.pi_bin,
            resolved_model=ctx.resolved_model,
            debug_log=ctx.debug_log,
            timeout=ctx.timeout,
            ac_fallback_used=ctx.ac_fallback_used,
            priority=_resolve_audit_priority(ctx.work_item),
            project_root=per_audit_root,
        )
    except Exception as exc:  # noqa: BLE001 -- the screen must never crash the audit
        ctx.record_script_failure("false-positive screen", exc)
        print(
            f"Warning: false-positive screen failed unexpectedly: {exc} — "
            "all findings defaulted to uncertain (caution-first).",
            file=sys.stderr,
        )
        ctx.ac_fallback_used.set()
        entries, _ = _parse_fp_screen_response("", cq_findings)
        # Consistent with _screen_ruff_findings: only ruff findings are
        # ever screened; non-ruff findings are never classified.
        fp_screen_results = [
            e for e in entries if e.get("finding", {}).get("linter") == "ruff"
        ]

    # Mark accepted false positives on the freshly screened entries so the
    # Phase-1 blocking check and the report never see a waived finding as
    # blocking, even when the remediation loop is skipped
    # (SA-0MVZNECSD005XB42 AC3). Idempotent with the loop's own marking.
    _apply_audit_waivers(fp_screen_results, ctx.audit_waivers)

    # ------------------------------------------------------------------
    # Config remediation loop (SA-0MST01OIN008MXYT / F2): confident-
    # false-positive critical/high ruff findings get a MINIMAL per-file-
    # ignores config edit, committed locally (no push), with the content
    # fingerprint re-hashed and the scoped code-quality scan re-run ONLY
    # (the pipeline is not restarted). Capped at N iterations; findings
    # persisting past the cap stay blocking genuine with the exhaustion
    # annotation. Uncertain findings never enter the loop.
    # ------------------------------------------------------------------
    remediation_results = _run_remediation_loop(
        issue_id=issue_id,
        cq_findings=cq_findings,
        fp_screen_results=fp_screen_results,
        runner=runner,
        pi_bin=ctx.pi_bin,
        resolved_model=ctx.resolved_model,
        debug_log=ctx.debug_log,
        timeout=ctx.timeout,
        ac_fallback_used=ctx.ac_fallback_used,
        project_root=per_audit_root,
        worklog_dir=worklog_dir,
        work_item=work_item,
        content_fingerprint=content_fingerprint,
        acceptance_criteria=ctx.raw_ac_rows,
        waivers=ctx.audit_waivers,
    )
    cq_findings = remediation_results.get("cq_findings", cq_findings)
    fp_screen_results = remediation_results.get(
        "fp_screen_results", fp_screen_results
    )
    content_fingerprint = remediation_results.get(
        "fingerprint_after", content_fingerprint
    )

    ctx.work_item = work_item
    ctx.children = children
    ctx.description = description
    ctx.content_fingerprint = content_fingerprint
    ctx.cq_findings = cq_findings
    ctx.cq_fixes_applied = cq_fixes_applied
    ctx.cq_skipped_reason = cq_skipped_reason
    ctx.fp_screen_results = fp_screen_results
    ctx.remediation_results = remediation_results
    ctx.acs = acs
    ctx.ac_rows = ac_rows
    return None


def _call_phase1_screen(issue_id: str, context: str, prompt: str, model: str,
                        pi_bin: str, debug_log: str | None,
                        timeout: int | None,
                        ac_fallback_used: threading.Event | None,
                        on_runtime_error: Callable[[str, Exception], None],
                        failure_label: str,
                        child_screen: bool = False,
                        parent_screen: bool = False,
                        enable_tools: bool = True,
                        priority: int | None = None) -> tuple[dict, list, str]:
    """Call Pi for one Phase 1 batched AC screen and parse the verdict JSON.

    Returns ``(result, batch, raw_text)`` where *batch* is the parsed list
    of index-bearing verdict dicts, or ``[]`` when the response was not a
    parseable verdict array (the caller falls back to 'partial'); *raw_text*
    is the raw response text (used for debug logging on the fallback path).
    Never raises: a ``RuntimeError`` is recorded via *on_runtime_error*
    (script name ``pi (<failure_label>)``) and converts to a diagnostic
    fallback result.

    When *context* is ``"parent"``, the priority is forced to
    ``Priority.CRITICAL`` (SA-0MU32T8SH001R8MZ) so that Phase 1 parent
    screening is never starved by lower-priority concurrent audit calls.

    A **capped** screen (per-call budget or concurrency wait) is never
    re-asked: the caller quarantines it as ``partial`` with evidence naming
    the budget and phase, so a capped call is one Phase 1 call to completion
    instead of a second full-length retry (SA-0MVJ3Q662006RDJR AC2).
    """
    # Force CRITICAL priority for parent-screening calls so they are never
    # starved by lower-priority concurrent audits (SA-0MU32T8SH001R8MZ AC1).
    effective_priority = priority
    if context == "parent":
        effective_priority = Priority.CRITICAL
    # The strict JSON contract is enforced HERE so every Phase 1 screen carries
    # it regardless of which caller built the prompt: the first call is the one
    # that most often drifts into a code fence or a trailing comma, and each
    # such drift used to cost a full re-ask (SA-0MVI6VNDF001VE1S AC4).
    if _JSON_CONTRACT_INSTRUCTION not in prompt:
        prompt = _JSON_CONTRACT_INSTRUCTION + prompt
    try:
        result = _call_pi_and_maybe_log(
            issue_id, context, prompt, model=model, pi_bin=pi_bin,
            debug_log=debug_log, enable_tools=enable_tools, timeout=timeout,
            ac_fallback_used=ac_fallback_used, child_screen=child_screen,
            parent_screen=parent_screen,
            json_expected=True,
            priority=effective_priority,
        )
    except RuntimeError as exc:
        on_runtime_error(f"pi ({failure_label})", exc)
        print(f"Warning: Pi call failed for {failure_label}: {exc}", file=sys.stderr)
        return {"verdict": "unmet", "evidence": "", "extracted_text": ""}, [], ""
    raw_text = (result.get("extracted_text", "") or result.get("evidence", "")
                or result.get("text", ""))
    batch = _extract_json_array(raw_text)
    if batch is None:
        try:
            batch = json.loads(raw_text)
        except json.JSONDecodeError:
            batch = []
    if isinstance(batch, list) and batch and any(
        isinstance(item, dict) and "index" in item for item in batch
    ):
        return result, batch, raw_text
    # A capped screen is quarantined, never re-asked (SA-0MVJ3Q662006RDJR
    # AC2): the call already spent its whole budget, so a re-ask would buy a
    # second full-length call for the likeliest-to-fail case. The caller
    # degrades to the conservative 'partial' verdict with quarantine evidence.
    if _screen_call_capped(result):
        return result, [], raw_text
    # Bounded JSON re-ask (SA-0MU32TCFM003B78I AC3): exactly one
    # "return only the JSON array" retry before the caller falls back to the
    # conservative 'partial' verdict.
    reasked = _reask_json_array_once(
        issue_id, model, pi_bin, debug_log, timeout, prompt,
        priority=effective_priority,
        child_screen=child_screen,
        parent_screen=parent_screen,
    )
    if reasked:
        return result, reasked, raw_text
    return result, [], raw_text


def _resolve_git_head_sha(runner: Runner) -> str | None:
    """Resolve the full lowercase git HEAD sha via the run's runner.

    Returns ``None`` when git is unavailable / the runner fails / the output
    is not a 40-hex sha (checkpointing is disabled in that case — the audit
    itself is unaffected).
    """
    try:
        proc = runner(["git", "rev-parse", "HEAD"])
    except Exception:  # noqa: BLE001 -- git is best-effort for checkpoints
        return None
    if proc.returncode != 0:
        return None
    sha = (proc.stdout or "").strip()
    if re.fullmatch(r"[0-9a-f]{40}", sha.lower()):
        return sha.lower()
    return None


def _open_checkpoint_store(ctx: _AuditContext,
                           checkpoint_dir: str | None = None,
                           no_checkpoint: bool = False) -> CheckpointStore | None:
    """Open the phase checkpoint store for this run (best-effort).

    Called right after the launch-context gate so the git root + owning root
    are resolved. Returns ``None`` when checkpointing is disabled: explicit
    ``--no-checkpoint``, an empty ``--checkpoint-dir``/``AUDIT_CHECKPOINT_DIR``
    value, an unresolvable git HEAD, or any store failure — the audit then
    behaves byte-identically to a pre-change run. ``--force`` starts a fresh
    checkpoint: the existing file is cleared so a forced re-audit never
    reuses partial results from an earlier run.

    A resume prints the completed phases + the phase the previous run died
    in, so operators can see exactly what was preserved (clear timeout
    reporting — AC4 of SA-0MT6EZUS9004FJ9T).
    """
    if no_checkpoint:
        return None
    try:
        cp_dir = resolve_checkpoint_dir(ctx.owning_root, checkpoint_dir)
        if cp_dir is None:
            return None
        ctx.checkpoint_dir = str(cp_dir)
        git_head = _resolve_git_head_sha(ctx.runner)
        if git_head is None:
            print(
                "Warning: audit checkpointing disabled — could not resolve "
                "the git HEAD sha",
                file=sys.stderr,
            )
            return None
        store = CheckpointStore(ctx.issue_id, git_head, cp_dir,
                                force=ctx.force)
        if ctx.force:
            store.clear()
            print(
                f"[checkpoint] --force: starting a fresh checkpoint run "
                f"({store.path()})",
                file=sys.stderr,
            )
        elif store.is_resuming:
            completed = [PHASE_LABELS[p] for p in store.completed_phases()]
            line = (
                f"[checkpoint] Resuming audit for {ctx.issue_id}: completed="
                f"{completed}"
            )
            interrupted = store.interrupted_phase()
            if interrupted is not None:
                line += f"; previous run interrupted during " \
                        f"{PHASE_LABELS[interrupted]}"
            print(line, file=sys.stderr)
        else:
            # Stale/partial file (different HEAD/issue, or a run that never
            # completed a phase) — start clean.
            store.clear()
            print(
                f"[checkpoint] Phase checkpointing enabled: {store.path()} "
                f"(git {git_head[:12]})",
                file=sys.stderr,
            )
        return store
    except Exception as exc:  # noqa: BLE001 -- best-effort checkpointing
        print(
            f"Warning: audit checkpointing disabled: {exc}",
            file=sys.stderr,
        )
        return None


def _checkpoint_phase_start(checkpoint: CheckpointStore | None,
                            phase: str) -> None:
    """Record that a phase started + emit the stderr trace marker."""
    if checkpoint is None:
        return
    checkpoint.mark_started(phase)
    print(f"[checkpoint] {PHASE_LABELS[phase]} started", file=sys.stderr)


def _checkpoint_phase_done(checkpoint: CheckpointStore | None,
                           phase: str, state: dict | None = None) -> None:
    """Record that a phase completed + emit the stderr trace marker."""
    if checkpoint is None:
        return
    checkpoint.mark_completed(phase, state)
    elapsed = None
    entry = checkpoint._data.get("phases", {}).get(phase, {})
    elapsed = entry.get("elapsed_s")
    if elapsed is not None:
        print(
            f"[checkpoint] {PHASE_LABELS[phase]} completed "
            f"({elapsed:.0f}s)",
            file=sys.stderr,
        )
    else:
        print(
            f"[checkpoint] {PHASE_LABELS[phase]} completed",
            file=sys.stderr,
        )


BUDGET_EXCEEDED_TEXT = "partial (budget exceeded)"
"""Canonical AC text for a child skipped because the parent-process
elapsed-time budget ran out (SA-0MU32T6O0001UALR). A budget-exceeded
verdict is ``partial`` (fail-closed: an unverified AC never becomes
``met``) and is distinct from a genuine ``partial`` code finding."""


def _budget_exceeded_ac_result(elapsed_s: float, budget_s: float) -> dict:
    """Build the AC result recorded when the parent-process budget is spent.

    The verdict is ``partial`` (never ``met``) with the canonical
    ``partial (budget exceeded)`` text and a diagnostic naming the elapsed
    time, the budget, and the remediation (``--parent-timeout`` /
    ``AUDIT_PARENT_TIMEOUT``) — replacing the old bare
    "Skipped due to audit timeout" skip that hid the cause
    (SA-0MU32T6O0001UALR AC2).
    """
    return {
        "text": BUDGET_EXCEEDED_TEXT,
        "verdict": "partial",
        "evidence": (
            f"Budget exceeded: child skipped after {elapsed_s:.0f}s total "
            f"elapsed time (parent-process budget {budget_s:.0f}s). The "
            f"child's ACs were NOT verified; raise the budget via "
            f"--parent-timeout or AUDIT_PARENT_TIMEOUT and re-run. A resumed "
            f"run re-audits budget-exceeded children."
        ),
    }


#: Reliability counters are incremented below; keep this near the helper.


def _record_child_budget_exceeded(
    checkpoint: CheckpointStore | None,
    child_id: str,
    elapsed_s: float,
    budget_s: float,
) -> None:
    """Persist a budget-exceeded child marker to the checkpoint immediately.

    Best-effort: a ``None`` checkpoint (checkpointing disabled) is a no-op.
    The write happens at the moment the budget trips (mid-phase), so a run
    killed after the guard fires still leaves a resumable record
    (SA-0MU32T6O0001UALR AC2/AC3).
    """
    _rel_incr("child_skips")
    if checkpoint is None:
        return
    checkpoint.mark_child_budget_exceeded(child_id, elapsed_s, budget_s)
    print(
        f"[checkpoint] recorded budget-exceeded child {child_id} "
        f"({elapsed_s:.0f}s elapsed / {budget_s:.0f}s budget)",
        file=sys.stderr,
    )


def _reaudit_budget_exceeded_children(
    ctx: _AuditContext,
    child_results: list[dict],
    exceeded_ids: set[str],
    child_persist_results: list[dict],
) -> tuple[list[dict], int | None]:
    """Re-audit the children a prior run skipped for budget reasons.

    A resumed run skips the Phase 1 child screening entirely because the
    phase completed in the checkpoint — but a child recorded as
    budget-exceeded only carries ``partial (budget exceeded)`` placeholder
    AC verdicts, never verified ones. This re-runs the Phase 1 child AC
    screen for EXACTLY those children (the full child dict with description
    is looked up from ``ctx.children``), replaces the placeholders with real
    verdicts, clears the checkpoint markers, and (when ``persist``) persists
    each re-audited child's report — without touching any other restored
    child result, so completed phases/children are never re-run
    (SA-0MU32T6O0001UALR / SA-0MU33XG8P004GX8K AC1-AC3).

    Args:
        ctx: The audit context (runner, models, persist flags).
        child_results: Restored child results from the checkpoint; the
            budget-exceeded placeholders are replaced in-place.
        exceeded_ids: Ids of children marked budget-exceeded in the
            checkpoint (``checkpoint.budget_exceeded_children()``).
        child_persist_results: Reporting list accumulated from the prior
            run; successful re-audit persists are appended.

    Returns:
        ``(child_results, None)`` on success, or ``(child_results, rc)``
        with a non-zero exit code when a re-audited child's audit could not
        be persisted (mirrors the fatal child-persist rule of the normal
        path — a parent report whose child audits never landed is
        misleading).
    """
    targets = [
        (i, cr) for i, cr in enumerate(child_results)
        if cr.get("id") in exceeded_ids
    ]
    if not targets:
        return child_results, None
    checkpoint = ctx.checkpoint
    children_by_id = {
        c.get("id"): c for c in ctx.children if c.get("id")
    }
    print(
        f"[checkpoint] Re-auditing {len(targets)} budget-exceeded "
        f"child(ren): {', '.join(cr.get('id', '') for _, cr in targets)}",
        file=sys.stderr,
    )
    for ci, cr in targets:
        child_id = cr.get("id", "")
        source = children_by_id.get(child_id, cr)
        _, acs = _phase1_review_child_acs(
            ci, source,
            ctx.resolved_phase1_model, ctx.resolved_model,
            ctx.pi_bin, ctx.debug_log, ctx.timeout,
            ctx.runner, ctx.record_script_failure,
            ac_fallback_used=ctx.ac_fallback_used,
            child_in_main_slot=ctx.child_in_main_slot,
            green_run_block=ctx.green_run_block,
        )
        cr["ac_results"] = acs
        cr["child_audit_ready"] = False
        cr["child_audit_not_ready"] = False
        cr["reaudited_after_budget_exceeded"] = True
        cr.pop("budget_exceeded", None)
        if checkpoint is not None:
            checkpoint.clear_budget_exceeded(child_id)
        if ctx.persist:
            fingerprint = _compute_content_fingerprint(
                ctx.runner, child_id, worklog_dir=ctx.worklog_dir,
            )
            child_rc, _report = _persist_child_audit(
                child_id=child_id,
                child_title=cr.get("title", ""),
                child_status=cr.get("status", ""),
                child_stage=cr.get("stage", ""),
                ac_results=acs,
                pi_bin=ctx.pi_bin,
                model=ctx.resolved_model,
                model_source=ctx.model_source,
                worklog_dir=ctx.worklog_dir,
                content_fingerprint=fingerprint,
                runner=ctx.runner,
            )
            child_persist_results.append({
                "id": child_id,
                "title": cr.get("title", ""),
                "success": child_rc == 0,
            })
            if child_rc != 0 and child_rc != PERSIST_CONTENT_INVALID:
                print(
                    f"Error: Failed to persist re-audited child {child_id}: "
                    f"persist_audit returned exit code {child_rc}. Aborting "
                    "the run — the parent report would be misleading without "
                    "the child audit.",
                    file=sys.stderr,
                )
                return child_results, 1
        print(
            f"[checkpoint] Re-audited budget-exceeded child {child_id} — "
            f"{len(acs)} AC result(s) restored",
            file=sys.stderr,
        )
    return child_results, None


def _children_need_phase2(child_results: list[dict]) -> bool:
    """Whether any restored child still needs Phase 2 deep analysis.

    Mirrors the pending-child selection inside ``_run_phase2_deep_analysis``
    (children with AC results that are not ready / not-not-ready / not done)
    so a resumed run re-executes deep analysis for exactly the children that
    need it and skips the call when none do — preserving the prior run's
    phase2 completion state (SA-0MT6EZUS9004FJ9T).
    """
    for child in child_results:
        if child.get("status") == "completed" and child.get("stage") == "done":
            continue
        if child.get("child_audit_ready") is True:
            continue
        if child.get("child_audit_not_ready") is True:
            continue
        if child.get("ac_results"):
            return True
    return False


def _phase1_parent_screening(ctx: _AuditContext) -> None:
    """Phase 3 — batched parent AC review via Pi (single call).

    Fills ctx.ac_results with one verdict entry per AC; falls back to
    'partial' diagnostics on unparseable/provider-error output (with
    infra-failure provenance set on ctx.ac_fallback_used).

    A FILE SCOPE manifest that does not cover the item repository raises
    ``AuditScopeError`` — fatal for the run (no report is persisted and the
    pre-audit lifecycle is restored), never a printed warning that continues
    into an AC-less verdict (SA-0MWO59IMN000RUHM).
    """
    issue_id = ctx.issue_id
    runner = ctx.runner
    pi_bin = ctx.pi_bin
    phase1_model = ctx.resolved_phase1_model
    debug_log = ctx.debug_log
    timeout = ctx.timeout
    green_run_block = ctx.green_run_block
    owning_root = ctx.owning_root
    ac_fallback_used = ctx.ac_fallback_used
    acs = ctx.acs
    work_item = ctx.work_item
    ac_results = ctx.ac_results

    # Phase checkpointing (SA-0MT6EZUS9004FJ9T): a resumed run whose parent
    # screening already completed skips the Pi call entirely and restores the
    # stored AC verdicts — the most expensive Phase 1 segment is never
    # re-run after an interruption.
    checkpoint = ctx.checkpoint
    if (checkpoint is not None and checkpoint.is_resuming
            and checkpoint.phase_status(PHASE_PARENT) == STATUS_COMPLETED):
        restored = checkpoint.accumulated_state().get("ac_results")
        if restored is not None:
            ctx.ac_results = restored
            print(
                f"[checkpoint] Skipping completed phase: "
                f"{PHASE_LABELS[PHASE_PARENT]}",
                file=sys.stderr,
            )
            return

    _checkpoint_phase_start(checkpoint, PHASE_PARENT)

    # Review parent ACs via Pi (batched into a single call for performance)
    ac_results = []
    if acs and acs[0] != "No acceptance criteria defined.":
        ac_list_json = json.dumps([{"index": i, "text": ac} for i, ac in enumerate(acs)])
        file_scope = _build_file_scope_manifest(
            work_item, [], runner=runner, project_root=ctx.execution_root,
        )
        # Validate the FILE SCOPE manifest covers the item repository
        # (LP-0MSQ32HNR007AI6B): a manifest built from the wrong scope
        # (e.g. the audit skill's own tree) would emit misleading
        # 'unmet' verdicts — abort with a scope error instead. The resolved
        # touched set also guards against a manifest that references the repo
        # but omits the item's own committed files (SA-0MUKCOW1I001MJ7O).
        touched_files = _resolve_touched_files(
            runner, work_item.get("id", ""), work_item=work_item,
        )
        scope_error = _validate_file_scope_manifest(
            file_scope, _scope_validation_root(owning_root),
            touched_files=touched_files,
        )
        if scope_error:
            # Fatal, never a printed warning (AC4 of SA-0MWO59IMN000RUHM):
            # ``cmd_issue`` catches AuditScopeError, exits non-zero and
            # persists no report (the finally block restores the pre-audit
            # lifecycle). Returning here used to continue into child
            # screening/Phase 2 and persist a report whose AC table was empty.
            raise AuditScopeError(scope_error)
        prompt = (
            f"[READ-ONLY AUDIT] You are performing a read-only audit. "
            f"Do NOT close, modify, create, or delete any work items. "
            f"Do NOT execute any wl, git, or other state-modifying commands. "
            f"{_JSON_CONTRACT_INSTRUCTION}\n\n"
            f"Review the following acceptance criteria against the codebase. "
            f"Return ONLY a JSON array of objects, each with keys 'index' (integer), "
            f"'verdict' (one of: met, unmet, partial, adjusted) and 'evidence' "
            f"(a one-line note with file:line reference).\n\n"
            f"Evaluate criteria against user story intent and actual implementation quality, "
            f"not just literal matching of the original specification. "
            f"If a criterion has acceptable variance (implementation differs from original "
            f"spec but still satisfies user story intent), use verdict 'adjusted' instead of 'unmet'. "
            f"Include justification in the evidence field.\n\n"
            f"FILE SCOPE — Read ONLY the files listed in the manifest below. "
            f"Do not explore the whole repository (no unbounded `find`, `grep -r`, "
            f"or `ls -R` across the repo). If a criterion requires a file not listed "
            f"here, state that in the evidence instead of searching for it.\n\n"
            f"{file_scope}\n\n"
            f"{_SCANNING_BLOCK}"
            f"{green_run_block or ''}"
            f"{_build_work_item_evidence_block(ctx.comments)}"
            f"Criteria: {ac_list_json}"
        )
        screen_model = phase1_model
        result, batch, raw_text = _call_phase1_screen(
            issue_id, "parent", prompt, phase1_model, pi_bin, debug_log,
            timeout, ac_fallback_used, ctx.record_script_failure,
            failure_label="parent AC review", parent_screen=True,
            enable_tools=True,
            priority=_resolve_audit_priority(ctx.work_item),
        )
        # AC4 safe fallback (SA-0MSKB697P000T3HG): when a distinct Phase 1
        # model is supplied and it cannot produce reliable batched verdict JSON
        # (unparseable output, provider error, or concurrency-limit timeout),
        # retry the SAME Phase 1 screen with the full audit model before
        # falling back to 'partial' diagnostics. When no distinct phase-1
        # model is supplied, phase1_model == resolved_model and this retry
        # is a no-op — zero behavior change. A capped screen is never
        # retried: it is quarantined (SA-0MVJ3Q662006RDJR AC2), not given a
        # second full-length call.
        if (not batch and phase1_model != ctx.resolved_model
                and not _screen_call_capped(result)):
            print(
                "Warning: fast Phase 1 model produced unparseable output — "
                "retrying parent AC review with the full audit model",
                file=sys.stderr,
            )
            screen_model = ctx.resolved_model
            result, batch, raw_text = _call_phase1_screen(
                issue_id, "parent", prompt, ctx.resolved_model, pi_bin,
                debug_log, timeout, ac_fallback_used,
                ctx.record_script_failure, failure_label="parent AC review",
                parent_screen=True,
                enable_tools=True,
                priority=_resolve_audit_priority(ctx.work_item),
            )
        if isinstance(batch, list) and batch and any(
            isinstance(item, dict) and "index" in item for item in batch
        ):
            reviewed = {item["index"]: item for item in batch if isinstance(item, dict) and "index" in item}
            for i, ac in enumerate(acs):
                item = reviewed.get(i, {})
                ac_results.append({
                    "text": ac,
                    "verdict": _normalize_verdict(item.get("verdict", "unmet")),
                    "evidence": _evidence_text(item.get("evidence")),
                })
        else:
            # Fallback: this path is reached when the Pi response was not a
            # parseable JSON array. Print a warning, log raw output, and use
            # 'partial' verdict with diagnostic evidence instead of silently
            # falling back to 'unmet' with empty evidence.
            # Infra-failure provenance (SA-0MSG9SLGI002OF7V): the batch
            # JSON could not be parsed (unparseable output, provider error,
            # or concurrency-limit timeout), so any 'No' derived from these
            # verdicts must restore the pre-audit state rather than demote.
            ac_fallback_used.set()
            if result.get("_provider_error"):
                print(
                    "Warning: Pi provider error during AC evaluation — "
                    "falling back to 'partial' verdict",
                    file=sys.stderr,
                )
            else:
                print(
                    "Warning: Unparseable Pi output for AC evaluation — "
                    "falling back to 'partial' verdict",
                    file=sys.stderr,
                )
            if debug_log:
                try:
                    target = Path(debug_log) if debug_log else _default_debug_log_path(issue_id, "parent_ac_fallback")
                    _write_debug_log(target, {
                        "issue_id": issue_id,
                        "context": "parent_ac_fallback",
                        "reason": "provider_error" if result.get("_provider_error") else "parse_failure",
                        "parse_ok": False if not result.get("_provider_error") else None,
                        "raw_text": raw_text,
                        "result_verdict": result.get("verdict"),
                        "result_evidence": result.get("evidence", "")[:500],
                        "provider_error": result.get("_provider_error_message"),
                    })
                except Exception:  # noqa: S110, BLE001 -- optional enhancement, ignore on failure
                    pass
            # When batched parsing fails, the root-level verdict from Pi
            # cannot be trusted to represent each AC individually. Override
            # verdict to 'partial' but preserve any diagnostic evidence
            # from the root-level result (e.g., a timeout message).
            if result.get("_provider_error"):
                # Provider errors are NOT model parse failures: surface the
                # actual provider diagnostic so operators can distinguish a
                # transient model outage from a genuine unparseable response.
                provider_error = result.get("_provider_error_message", "unknown")
                evidence = _provider_error_evidence(
                    provider_error, "parent", screen_model,
                    attempts=result.get("_provider_error_attempts"),
                    elapsed_seconds=result.get("elapsed_seconds"),
                    prompt_bytes=result.get("prompt_bytes"),
                    prompt_tokens_est=result.get("prompt_tokens_est"),
                )
            else:
                outer_evidence = _evidence_text(result.get("evidence"))
                if outer_evidence:
                    evidence = (
                        f"Pi model output could not be parsed — raw output logged. "
                        f"Root-level diagnostic: {outer_evidence[:500]}"
                    )
                else:
                    evidence = "Pi model output could not be parsed — raw output logged"
            # A parent screen that hit its right-sized Phase-1 budget is
            # QUARANTINED exactly like a capped child screen
            # (SA-0MVJ3Q662006RDJR AC3): the evidence names the budget and
            # phase, and the run counts it in the reliability summary so
            # downstream consumers can exclude it rather than read a timeout
            # as a model judgement.
            if _screen_call_capped(result):
                _rel_incr("parent_screen_timeouts")
                parent_budget = _resolve_call_timeout(timeout, parent_screen=True)
                evidence = (
                    "Parent screen reached its Phase 1 budget "
                    f"({parent_budget} s, "
                    f"AUDIT_PARENT_SCREEN_TIMEOUT) before returning a verdict — "
                    f"QUARANTINED as partial (never met); raise the budget and "
                    f"re-run to verify this criterion. {evidence}"
                )
            for ac in acs:
                ac_results.append({
                    "text": ac,
                    "verdict": "partial",
                    "evidence": evidence,
                })
    else:
        # Zero-AC sentinel path: ACs could not be extracted (heading mismatch).
        # Emit a warning verdict so the item is NOT auto-approved.
        # The sentinel string itself is unchanged for backward compat with other
        # callers; only the verdict changes (SA-0MSRLLQ0V008EW3J).
        ac_results = [{
            "text": "No acceptance criteria defined.",
            "verdict": VERDICT_WARNING,
            "evidence": (
                "ACs could not be extracted — verify item description uses a "
                "recognized heading format (e.g. 'Acceptance Criteria' or 'AC')."
            ),
        }]


    # Advisory AC-table reconciliation (SA-0MWY747SX001YBR6): record each
    # criterion's table status (``modified`` -> ``adjusted``) and, for a
    # ``modified`` row, its original wording and justification. Purely
    # informative — verdicts and the closure decision are unchanged.
    ac_results = _attach_ac_table_metadata(ac_results, ctx.ac_rows)
    ctx.ac_results = ac_results
    ctx.ac_fallback_used = ac_fallback_used

    _checkpoint_phase_done(checkpoint, PHASE_PARENT, {
        "ac_results": ac_results,
    })


def _re_resolve_pending_main_slot_children(
    ctx: _AuditContext,
    child_results: list[dict],
    active_children: list[dict],
) -> bool:
    """Re-resolve checkpoint-restored children still pending in-main-slot.

    A ``phase1_children`` checkpoint whose restored ``child_results`` carry
    :data:`MAIN_SLOT_PENDING_EVIDENCE` is NOT a completed phase for those
    children (SA-0MVSTZ71J001P67S D2). The invoking session may have serviced
    the outstanding ``[AUDIT_IN_MAIN_SLOT_WORK]`` screens and persisted each
    child audit since the checkpoint was written, so the children are
    resolved again through the SAME child-verdict reuse path the Phase 1
    pre-pass uses (:func:`_get_child_audit_verdict` →
    :func:`_child_acs_from_own_audit`). A child with a fresh stored audit is
    therefore collected with **zero** child pi calls, its ``reused_from`` /
    ``child_audit_ready`` / ``child_audit_not_ready`` / ``ac_results`` shape
    matching a non-resumed run, which lets
    :func:`_pending_main_slot_child_ids` empty out and the pending-screens
    signal clear.

    Conservative by construction (never fabricates a serviced state): a
    child with no stored audit, a stale stored audit, or under ``--force``
    is left exactly as restored — still carrying its pending placeholder —
    so it remains pending and keeps blocking the parent's readiness.

    Mutates *child_results* in place; returns ``True`` when at least one
    child was re-resolved (so the caller persists the refreshed results).
    """
    pending_ids = set(_pending_main_slot_child_ids(child_results))
    if not pending_ids:
        return False
    by_id = {
        str(child.get("id", "") or ""): child
        for child in active_children or []
    }
    for cr in child_results or []:
        cid = str(cr.get("id", "") or "")
        if cid not in pending_ids:
            continue
        child = by_id.get(cid) or {
            key: cr.get(key, "")
            for key in ("id", "title", "status", "stage")
        }
        verdict, _reason, audited_at = _get_child_audit_verdict(
            ctx.runner, cid, worklog_dir=ctx.worklog_dir,
            force=ctx.force, child=child,
        )
        if verdict is not None:
            cr["child_audit_ready"] = verdict is True
            cr["child_audit_not_ready"] = verdict is False
            cr["reused_from"] = audited_at
            cr["ac_results"] = _child_acs_from_own_audit(
                child, ctx.runner, worklog_dir=ctx.worklog_dir,
            )
        else:
            # Not resolvable: keep the restored placeholder ACs untouched so
            # the child stays pending (AC4) — never an empty, fabricated
            # "assessed" result.
            cr["child_audit_ready"] = False
            cr["child_audit_not_ready"] = verdict is False
    return True


def _phase_children(ctx: _AuditContext) -> int | None:
    """Phase 4 — child orchestration + Phase 2 gate.

    Runs the ``--audit-children`` cascade or the parent-first pass-through
    flow (including the auto-trigger loop and child persistence), then the
    Phase 2 gate (blocked / no-AC / small-low-risk / full deep analysis).
    Returns 1 when child persistence is fatal; None otherwise.
    """
    runner = ctx.runner
    worklog_dir = ctx.worklog_dir
    pi_bin = ctx.pi_bin
    resolved_model = ctx.resolved_model
    model_source = ctx.model_source
    debug_log = ctx.debug_log
    timeout = ctx.timeout
    parent_timeout = ctx.parent_timeout
    persist = ctx.persist
    force = ctx.force
    audit_children = ctx.audit_children
    max_child_audits = ctx.max_child_audits
    max_citations_per_ac = _resolve_max_citations_per_ac(
        ctx.max_citations_per_ac
    )
    batch_phase2 = ctx.batch_phase2
    green_run_block = ctx.green_run_block
    owning_root = ctx.owning_root
    ac_fallback_used = ctx.ac_fallback_used
    run_tests = ctx.run_tests
    acs = ctx.acs
    work_item = ctx.work_item
    children = ctx.children
    cq_findings = ctx.cq_findings
    ac_results = ctx.ac_results
    child_results = ctx.child_results
    # Pre-initialized so the try/finally sync never hits an unbound name on
    # early-exit paths (e.g. the fatal child-persist return before the Phase 2
    # gate assigns these). Both branches reassign them later.
    phase2_completed = False
    phase2_skip_note = None
    child_persist_results = []

    # Track elapsed time so we can skip remaining child audits if we
    # approach the parent bash-tool timeout. This ensures a graceful
    # degradation instead of a silent external kill. The default guard
    # scales with the number of active children (see
    # _default_parent_timeout) so multi-child parents get a realistic
    # default budget; an explicit --parent-timeout / AUDIT_PARENT_TIMEOUT
    # override replaces the computed value entirely. The guard itself is
    # resolved below once active_children is known.
    _audit_start = time.monotonic()

    def _elapsed():
        return time.monotonic() - _audit_start

    try:
        # Review children (depth 1 only, ignore deleted)
        # Children with status=deleted (wl delete) or deletedBy (imported)
        # are excluded from active children so they don't block parent closure.
        # Pass ALL active children to the assembler; it handles the cap.
        # Note: children with status=completed/stage=done are included for
        # reporting but exempted from blocking checks by _has_phase1_blocking_issues.
        # ------------------------------------------------------------------
        # Phase 1 child AC review (P7 performance treatment).
        #
        #  1. Pre-compute each active child's persisted audit verdict BEFORE
        #     the Phase 1 child AC review so children with a fresh ready audit
        #     (child_audit_ready=True) skip the screening call and reuse the AC
        #     verdicts persisted in their own audit report.
        #  2. Pending children are reviewed with bounded parallelism
        #     (ThreadPoolExecutor capped by _resolve_parallelism()).
        #  3. The auto-trigger loop below reuses these pre-computed verdicts
        #     instead of re-querying wl audit-show per child.
        #
        # Children with status=deleted (wl delete) or deletedBy (imported)
        # are excluded from active children so they don't block parent closure.
        # Children with status=completed/stage=done are included for reporting
        # but exempted from blocking checks by _has_phase1_blocking_issues.
        # ------------------------------------------------------------------
        child_results = []
        active_children = [
            c for c in children
            if c.get("status") != "deleted" and not c.get("deletedBy")
        ]
        elapsed_guard = (
            parent_timeout if parent_timeout is not None
            else _default_parent_timeout(len(active_children))
        )

        # ------------------------------------------------------------------
        # Phase checkpointing (SA-0MT6EZUS9004FJ9T): resume support. When a
        # prior run completed phase1_children or phase2 at the same git HEAD,
        # restore the stored pipeline state and skip the corresponding work —
        # never re-run Pi segments that already completed.
        # ------------------------------------------------------------------
        checkpoint = ctx.checkpoint
        phase1_checkpointed = (
            checkpoint is not None
            and checkpoint.is_resuming
            and checkpoint.phase_status(PHASE_CHILDREN) == STATUS_COMPLETED
        )
        phase2_checkpointed = (
            checkpoint is not None
            and checkpoint.is_resuming
            and checkpoint.phase_status(PHASE_PHASE2) == STATUS_COMPLETED
        )
        # Budget-exceeded children are the ONE exception to "completed phase →
        # skip": a prior run that recorded them `partial (budget exceeded)`
        # never verified their ACs. The checkpoint markers identify exactly
        # which children must be re-audited on resume (SA-0MU33XG8P004GX8K).
        budget_exceeded_ids = (
            set(checkpoint.budget_exceeded_children())
            if checkpoint is not None else set()
        )
        budget_reaudit_needed = audit_children and bool(budget_exceeded_ids)
        # When Phase 2 already completed but budget-exceeded children remain,
        # the parent deep analysis MUST NOT be re-run — re-audit only the
        # affected children and deep-analyse just those (AC3).
        child_only_phase2 = phase2_checkpointed and budget_reaudit_needed

        if phase2_checkpointed and not budget_reaudit_needed:
            # The children + Phase 2 segment completed in a prior run:
            # restore the final pipeline state and skip this phase entirely.
            st = checkpoint.accumulated_state()
            ac_results = st.get("ac_results", ac_results)
            child_results = st.get("child_results", child_results)
            child_persist_results = st.get(
                "child_persist_results", child_persist_results
            )
            phase2_completed = st.get("phase2_completed", phase2_completed)
            phase2_skip_note = st.get("phase2_skip_note", phase2_skip_note)
            # Restored children still carrying the in-main-slot placeholder
            # are not resolved yet: collect any child audit persisted since
            # the checkpoint was written so this run's report/pending-screens
            # signal reflects the serviced state (SA-0MVSTZ71J001P67S D2).
            if _re_resolve_pending_main_slot_children(
                ctx, child_results, active_children,
            ):
                _checkpoint_phase_done(checkpoint, PHASE_CHILDREN, {
                    "ac_results": ac_results,
                    "child_results": child_results,
                    "child_persist_results": child_persist_results,
                    "phase2_completed": phase2_completed,
                    "phase2_skip_note": phase2_skip_note,
                })
            print(
                f"[checkpoint] Skipping completed phase: "
                f"{PHASE_LABELS[PHASE_PHASE2]}",
                file=sys.stderr,
            )
            return None
        elif phase1_checkpointed:
            # Child screenings completed; only the Phase 2 segment remains.
            st = checkpoint.accumulated_state()
            ac_results = st.get("ac_results", ac_results)
            child_results = st.get("child_results", child_results)
            child_persist_results = st.get(
                "child_persist_results", child_persist_results
            )
            phase2_completed = st.get("phase2_completed", phase2_completed)
            phase2_skip_note = st.get("phase2_skip_note", phase2_skip_note)
            # A restored child still carrying the in-main-slot placeholder
            # means the phase is NOT complete for it: re-resolve exactly
            # those children through the child-verdict reuse path so a child
            # audit serviced + persisted since the checkpoint is collected
            # (zero pi calls) and the pending list can empty
            # (SA-0MVSTZ71J001P67S D2 / AC1). Children that cannot be
            # resolved stay pending (AC4).
            if _re_resolve_pending_main_slot_children(
                ctx, child_results, active_children,
            ):
                # Write the refreshed child_results back BEFORE Phase 2 so a
                # later resume sees resolved children instead of replaying
                # the placeholders (AC6).
                _checkpoint_phase_done(checkpoint, PHASE_CHILDREN, {
                    "ac_results": ac_results,
                    "child_results": child_results,
                    "child_persist_results": child_persist_results,
                    "phase2_completed": phase2_completed,
                    "phase2_skip_note": phase2_skip_note,
                })
            print(
                f"[checkpoint] Skipping completed phase: "
                f"{PHASE_LABELS[PHASE_CHILDREN]}",
                file=sys.stderr,
            )
            if budget_reaudit_needed:
                child_results, _reaudit_rc = _reaudit_budget_exceeded_children(
                    ctx, child_results,
                    budget_exceeded_ids,
                    child_persist_results,
                )
                if _reaudit_rc is not None:
                    return _reaudit_rc
        else:
            _checkpoint_phase_start(checkpoint, PHASE_CHILDREN)

        if audit_children:
            if not phase1_checkpointed:
                pending_children: list[tuple[int, dict]] = []
                pre_verdicts: dict[str, tuple[bool | None, str]] = {}
                for child in active_children:
                    cr = {
                        "title": child.get("title", ""),
                        "id": child.get("id", ""),
                        "status": child.get("status", ""),
                        "stage": child.get("stage", ""),
                        "effort": child.get("effort"),
                        "risk": child.get("risk"),
                    }
                    # Stop auditing remaining children once the parent-process
                    # elapsed-time budget (elapsed_guard) is spent. The previous
                    # run silently skips with a bare "Skipped due to audit
                    # timeout"; instead record an explicit
                    # ``partial (budget exceeded)`` verdict, persist a resumable
                    # checkpoint marker immediately, and name the remediation
                    # (SA-0MU32T6O0001UALR AC2/AC3).
                    if _elapsed() >= elapsed_guard:
                        elapsed_now = _elapsed()
                        print(
                            f"Warning: parent-process budget exceeded "
                            f"({elapsed_now:.0f}s elapsed / {elapsed_guard}s "
                            f"budget). Recording child {child.get('id', '')} "
                            f"({child.get('title', '')}) as "
                            f"{BUDGET_EXCEEDED_TEXT}. Raise the budget via "
                            f"--parent-timeout or AUDIT_PARENT_TIMEOUT and "
                            f"re-run to complete the audit.",
                            file=sys.stderr,
                        )
                        cr["ac_results"] = [
                            _budget_exceeded_ac_result(
                                elapsed_now, float(elapsed_guard)
                            )
                        ]
                        cr["child_audit_ready"] = False
                        cr["budget_exceeded"] = True
                        child_results.append(cr)
                        _record_child_budget_exceeded(
                            checkpoint, cr["id"], elapsed_now,
                            float(elapsed_guard),
                        )
                        continue

                    # Completed/done children are exempt (AC5): their audits are not
                    # re-checked and the Phase 1 child AC review is skipped; AC results
                    # are sourced from their own persisted audit (fallback to met).
                    if child.get("status") == "completed" and child.get("stage") == "done":
                        cr["child_audit_ready"] = True
                        cr["ac_results"] = _child_acs_from_own_audit(
                            child, runner, worklog_dir=worklog_dir,
                        )
                        child_results.append(cr)
                        continue

                    verdict, reason, audited_at = _get_child_audit_verdict(
                        runner, child["id"], worklog_dir=worklog_dir,
                        force=force, child=child,
                    )
                    pre_verdicts[child["id"]] = (verdict, reason)
                    if verdict is not None:
                        # Fresh valid audit (LP-0MSQ32MF200675AR child-verdict
                        # reuse): the content-fingerprint gate (primary) or the
                        # legacy time gate (fingerprint-less reports) judged the
                        # child's own audit fresh, so the parent reuses its
                        # persisted AC verdicts with ZERO pi calls — no child
                        # Phase 1 screening, no child Phase 2 deep/batch entry.
                        # Applies to ready AND not-ready verdicts (P12): the
                        # child's own pipeline already deep-analyzed these ACs.
                        cr["child_audit_ready"] = verdict is True
                        cr["child_audit_not_ready"] = verdict is False
                        cr["reused_from"] = audited_at
                        cr["ac_results"] = _child_acs_from_own_audit(
                            child, runner, worklog_dir=worklog_dir,
                        )
                    else:
                        cr["child_audit_ready"] = False
                        # P12: record whether the child's own fresh audit produced an
                        # explicit 'not ready to close' verdict. Such children have
                        # already had their ACs deep-analyzed by their own audit
                        # pipeline, so the parent's Phase 2 can skip the duplicated
                        # phase2_child call (see _run_phase2_deep_analysis).
                        cr["child_audit_not_ready"] = verdict is False
                        cr["ac_results"] = []
                        pending_children.append((len(child_results), child))
                    child_results.append(cr)

                # Review pending (no-audit / not-ready / not_ready) children with
                # bounded parallelism; fall back to a sequential loop for a single
                # pending child or parallelism=1 (mirrors the Phase 2 parallel pattern).
                if pending_children:
                    # In-main-slot mode (SA-0MT2XRGEU0009QRE) is inherently
                    # sequential (one main slot): child Phase-1 screens run one at
                    # a time with a /compact between them, so parallel dispatch is
                    # forced to 1; the separate-process path keeps the slot-aware
                    # parallel ceiling.
                    parallelism = 1 if ctx.child_in_main_slot else _resolve_child_concurrency()
                    # Phase 1 batch screening (SA-0MVI6VRJT005M650 AC5): fold
                    # every pending child screen into ONE call instead of the
                    # N child calls of the N+1 structure. Opt-in (default off)
                    # and never used in-main-slot mode, which is inherently
                    # sequential by design.
                    if (
                        len(pending_children) > 1
                        and not ctx.child_in_main_slot
                        and _phase1_batch_enabled()
                    ):
                        _batched = _phase1_review_children_batched(
                            pending_children,
                            ctx.resolved_phase1_model, ctx.resolved_model,
                            pi_bin, debug_log, timeout,
                            runner, ctx.record_script_failure,
                            ac_fallback_used=ac_fallback_used,
                            green_run_block=green_run_block,
                        )
                        for _ci, _acs in _batched.items():
                            child_results[_ci]["ac_results"] = _acs
                    elif parallelism > 1 and len(pending_children) > 1:
                        with ThreadPoolExecutor(max_workers=parallelism) as executor:
                            futures = [
                                executor.submit(
                                    _phase1_review_child_acs,
                                    ci, child,
                                    ctx.resolved_phase1_model, ctx.resolved_model,
                                    pi_bin, debug_log, timeout,
                                    runner, ctx.record_script_failure,
                                    ac_fallback_used=ac_fallback_used,
                                    child_in_main_slot=ctx.child_in_main_slot,
                                    green_run_block=green_run_block,
                                )
                                for ci, child in pending_children
                            ]
                            for future in futures:
                                ci, acs = future.result()
                                child_results[ci]["ac_results"] = acs
                    else:
                        for ci, child in pending_children:
                            _ci, acs = _phase1_review_child_acs(
                                ci, child,
                                ctx.resolved_phase1_model, ctx.resolved_model,
                                pi_bin, debug_log, timeout,
                                runner, ctx.record_script_failure,
                                ac_fallback_used=ac_fallback_used,
                                child_in_main_slot=ctx.child_in_main_slot,
                                green_run_block=green_run_block,
                            )
                            child_results[ci]["ac_results"] = acs


                # ------------------------------------------------------------------
                # Check each active child's persisted audit verdict.
                # For children without audits or with stale audits, auto-trigger
                # a fresh audit (if persist is True AND --audit-children is set) and
                # re-evaluate. The recursive cascade is OPT-IN (SA-0MSKB6V5Q007YDHE):
                # by default no child audits are auto-triggered, so a parent with many
                # unaudited children no longer spawns an unbounded cascade. Children
                # with unchanged content are skipped via the Feature 1 content-based
                # freshness gate. Children with completed/done status+stage are
                # exempt (AC5).
                # ------------------------------------------------------------------
                _audit_runner_path = Path(__file__).resolve()
                max_child_audits = _resolve_max_child_audits(max_child_audits)
                child_audits_triggered = 0

                for child in child_results:
                    # Skip completed/done children (exempt per AC5)
                    if child.get("status") == "completed" and child.get("stage") == "done":
                        child["child_audit_ready"] = True  # Exempt - treat as ready
                        continue

                    # Reuse the pre-computed verdict from the Phase 1 pre-pass (P7) to
                    # avoid a second wl audit-show lookup per child.
                    verdict, reason = pre_verdicts.get(child["id"], (None, "unknown"))

                    if verdict is None and persist:
                        if _elapsed() < elapsed_guard:
                            # Content-based freshness skip (AC4): a child whose content
                            # fingerprint is unchanged has a still-valid audit — do not
                            # re-trigger it; re-evaluate the verdict from the stored
                            # report instead. --force bypasses reuse entirely: every
                            # child is re-audited (LP-0MSQ32MF200675AR AC4).
                            fresh_report = None if force else _check_audit_freshness(
                                runner, child["id"], worklog_dir=worklog_dir,
                                work_item=child,
                            )
                            if fresh_report is not None:
                                fresh_ready = _parse_ready_to_close(fresh_report)
                                verdict = fresh_ready == "yes"
                                reason = "ready" if fresh_ready == "yes" else "not_ready"
                                child["reused_from"] = _fetch_audited_at(
                                    runner, child["id"], worklog_dir=worklog_dir,
                                )
                                print(
                                    f"Reusing fresh audit for child {child['id']} "
                                    f"({child['title']}) — content unchanged",
                                    file=sys.stderr,
                                )
                            elif not audit_children:
                                # AC1: no cascade without explicit opt-in. The child
                                # stays not-ready (a not-ready child still blocks the
                                # parent — verdict semantics unchanged).
                                print(
                                    f"Child {child['id']} ({child['title']}) has no "
                                    f"fresh audit; not auto-triggering a child audit. "
                                    f"Use --audit-children to enable the recursive "
                                    f"cascade (or audit the child directly).",
                                    file=sys.stderr,
                                )
                            elif child_audits_triggered >= max_child_audits:
                                # AC3: per-run cap reached — stop the cascade.
                                print(
                                    f"Warning: child audit cap ({max_child_audits}) "
                                    f"reached; not auto-auditing child {child['id']} "
                                    f"({child['title']}). Raise via --max-child-audits "
                                    f"or {AUDIT_MAX_CHILD_AUDITS_ENV}.",
                                    file=sys.stderr,
                                )
                            else:
                                child_audits_triggered += 1
                                print(
                                    f"Auto-triggering audit for child {child['id']} "
                                    f"({child['title']}) — reason: {reason}",
                                    file=sys.stderr,
                                )
                                try:
                                    audit_cmd = [
                                        sys.executable or "python3",
                                        str(_audit_runner_path),
                                        "issue",
                                        child["id"],
                                        "--pi-bin", pi_bin,
                                        "--model-source", model_source,
                                        "--force",  # Bypass freshness gate
                                    ]
                                    if timeout is not None:
                                        audit_cmd.extend(["--timeout", str(timeout)])
                                    if parent_timeout is not None:
                                        audit_cmd.extend(["--parent-timeout", str(parent_timeout)])
                                    if run_tests:
                                        # Thread the operator's --run-tests authorization
                                        # into child audits so execution-dependent ACs
                                        # auto-verify there too (SA-0MSJELSWS002UF60). In
                                        # practice the parent's suite run already refreshed
                                        # the cache, so children hit it read-only.
                                        audit_cmd.append("--run-tests")
                                    # Thread the resolved worklog flags through to the child
                                    # runner process so it targets the same worklog store.
                                    child_flags = _resolve_worklog_flags(
                                        ["wl", "show", child["id"], "--json"],
                                        explicit_dir=worklog_dir,
                                    )
                                    if child_flags:
                                        audit_cmd.extend(child_flags)
                                    # Propagate the LIVE_REPO_GUARD_ACTIVE marker so
                                    # child audits inherit the recursion guard and
                                    # cannot cascade further (SA-0MUG47DYG006TV40).
                                    # Propagate the AUDIT_CASCADE_AUDIT marker so
                                    # child audits know they were cascade-triggered
                                    # and suppress lifecycle demotion on exempt
                                    # children (SA-0MUJAPC680078396 AC2).
                                    child_env = dict(os.environ)
                                    child_env[LIVE_REPO_GUARD_ACTIVE_ENV] = "1"
                                    child_env[AUDIT_CASCADE_AUDIT_ENV] = "1"
                                    effective_timeout = CALL_PI_TIMEOUT if timeout is None else timeout
                                    subprocess.run(
                                        audit_cmd,
                                        check=False,
                                        capture_output=True,
                                        text=True,
                                        timeout=effective_timeout,
                                        env=child_env,
                                    )
                                    # Re-check verdict after triggered audit
                                    verdict, reason, _audited_at = _get_child_audit_verdict(
                                        runner, child["id"], worklog_dir=worklog_dir,
                                        child=child,
                                    )
                                except subprocess.TimeoutExpired:
                                    print(
                                        f"Warning: Auto-triggered audit for child {child['id']} "
                                        f"timed out.", file=sys.stderr,
                                    )
                                except Exception as exc:  # noqa: BLE001 -- audit failure warning
                                    print(
                                        f"Warning: Auto-triggered audit for child {child['id']} "
                                        f"failed: {exc}", file=sys.stderr,
                                    )
                        else:
                            print(
                                f"Warning: Approaching parent timeout ({_elapsed():.0f}s elapsed). "
                                f"Cannot auto-trigger audit for child {child['id']} "
                                f"({child['title']}). Manual audit required. Raise the "
                                f"budget via --parent-timeout or AUDIT_PARENT_TIMEOUT.",
                                file=sys.stderr,
                            )

                    # Set child_audit_ready: True/False if verdict is known, False otherwise
                    child["child_audit_ready"] = verdict if verdict is not None else False
                    # P12: record whether the child's own audit produced an explicit
                    # 'not ready to close' verdict (e.g. after the auto-triggered
                    # child audit above). The parent Phase 2 then skips the duplicated
                    # deep-analysis call and reuses the child's own persisted findings.
                    child["child_audit_not_ready"] = verdict is False

                # Initialize child_persist_results for reporting
                child_persist_results = []

                # Persist child audits to individual child work items (if persist is True)
                if persist:
                    for child in child_results:
                        if child.get("reused_from"):
                            # Persistence hygiene (LP-0MSQ32MF200675AR AC5): a
                            # reused child keeps its own authoritative audit —
                            # re-persisting it would overwrite the child's own
                            # fingerprint-bearing report with a parent-style one
                            # and break future content-gate reuse.
                            continue
                        child_fingerprint = _compute_content_fingerprint(
                            runner, child["id"], worklog_dir=worklog_dir,
                        )
                        child_rc, _child_report = _persist_child_audit(
                            child_id=child["id"],
                            child_title=child["title"],
                            child_status=child["status"],
                            child_stage=child["stage"],
                            ac_results=child["ac_results"],
                            pi_bin=pi_bin,
                            model=resolved_model,
                            model_source=model_source,
                            worklog_dir=worklog_dir,
                            content_fingerprint=child_fingerprint,
                            runner=runner,
                        )
                        child_persist_results.append({
                            "id": child["id"],
                            "title": child["title"],
                            "success": child_rc == 0,
                        })
                        # Child persistence failure is FATAL (LP-0MSQ32HNR007AI6B): a
                        # parent report whose child audits were never persisted is
                        # misleading — abort with a non-zero exit instead of warning.
                        if child_rc != 0 and child_rc != PERSIST_CONTENT_INVALID:
                            print(
                                f"Error: Failed to persist audit for child {child['id']} "
                                f"({child['title']}): persist_audit returned exit code "
                                f"{child_rc}. Aborting the run — the parent report "
                                f"would be misleading without the child audit.",
                                file=sys.stderr,
                            )
                            return 1
                        if child_rc == PERSIST_CONTENT_INVALID:
                            # Fallback notice WAS persisted (usable); keep the warning.
                            print(
                                f"Warning: audit for child {child['id']} "
                                f"({child['title']}) persisted with fallback content "
                                "(verdict JSON rejected); the child audit is usable.",
                                file=sys.stderr,
                            )

            if not phase1_checkpointed:
                _checkpoint_phase_done(checkpoint, PHASE_CHILDREN, {
                    "ac_results": ac_results,
                    "child_results": child_results,
                    "child_persist_results": child_persist_results,
                    "phase2_completed": phase2_completed,
                    "phase2_skip_note": phase2_skip_note,
                })
            _checkpoint_phase_start(checkpoint, PHASE_PHASE2)

            # ------------------------------------------------------------------
            # Phase 2 gate: check if Phase 1 automated screening has blocking issues
            # ------------------------------------------------------------------
            phase1_blocked, phase1_reason = _has_phase1_blocking_issues(
                cq_findings, child_results, fp_screen_results=ctx.fp_screen_results
            )
            phase2_completed = False
            phase2_skip_note = None

            if phase1_blocked:
                # Phase 1 blocked → demote all "met" verdicts to "partial"
                ac_results = _demote_met_to_partial(ac_results)
                for ci, child in enumerate(child_results):
                    child_results[ci]["ac_results"] = _demote_met_to_partial(
                        child.get("ac_results", [])
                    )
                print(
                    f"Phase 1 blocked ({phase1_reason}): demoting 'met' verdicts to 'partial', "
                    "skipping Phase 2 deep analysis.",
                    file=sys.stderr,
                )
            elif not acs or acs[0] == "No acceptance criteria defined.":
                # No ACs defined — nothing to deep-analyze; skip Phase 2
                print(
                    "No acceptance criteria defined: skipping Phase 2 deep analysis.",
                    file=sys.stderr,
                )
            elif _is_low_risk_small(
                work_item.get("effort"), work_item.get("risk")
            ):
                # Small effort + Low risk — skip Phase 2 per SA-0MSQ026T3009QY2L.
                # Phase 1 verdicts stand unchanged; evidence notes the skip reason.
                # Children are evaluated independently (AC3): qualifying
                # children are dropped (and annotated) inside
                # _run_phase2_deep_analysis; non-qualifying children still get
                # deep analysis via skip_parent_deep=True.
                print(
                    f"Skipping Phase 2 deep analysis: "
                    f"effort={work_item.get('effort')}, risk={work_item.get('risk')}. "
                    f"Phase 1 verdicts stand unchanged.",
                    file=sys.stderr,
                )
                ac_results = _annotate_skip_evidence(
                    ac_results,
                    f"Phase 2 deep analysis skipped (effort={work_item.get('effort')}, "
                    f"risk={work_item.get('risk')}): small, low-risk item per "
                    f"SA-0MSQ026T3009QY2L. Phase 1 verdict stands.",
                )
                phase2_skip_note = (
                    f"small, low-risk item (effort={work_item.get('effort')}, "
                    f"risk={work_item.get('risk')}) per SA-0MSQ026T3009QY2L"
                )
                ac_results, child_results, phase2_completed = _run_phase2_deep_analysis(
                    work_item, ac_results, child_results,
                    resolved_model=resolved_model,
                    pi_bin=pi_bin,
                    debug_log=debug_log,
                    script_failure_callback=ctx.record_script_failure,
                    timeout=timeout,
                    runner=runner,
                    batch_phase2=batch_phase2,
                    worklog_dir=worklog_dir,
                    ac_fallback_used=ac_fallback_used,
                    green_run_block=green_run_block,
                    comments=ctx.comments,
                    skip_parent_deep=True,
                    owning_root=owning_root,
                    max_citations_per_ac=max_citations_per_ac,
                    child_in_main_slot=ctx.child_in_main_slot,
                )
                # The parent's deep analysis definitively did not run — never
                # report it as completed regardless of child outcomes.
                phase2_completed = False
            else:
                # Phase 1 passed → run Phase 2 deep code analysis
                print("Phase 1 passed: running Phase 2 deep code analysis...", file=sys.stderr)
                ac_results, child_results, phase2_completed = _run_phase2_deep_analysis(
                    work_item, ac_results, child_results,
                    resolved_model=resolved_model,
                    pi_bin=pi_bin,
                    debug_log=debug_log,
                    script_failure_callback=ctx.record_script_failure,
                    timeout=timeout,
                    runner=runner,
                    batch_phase2=batch_phase2,
                    worklog_dir=worklog_dir,
                    ac_fallback_used=ac_fallback_used,
                    green_run_block=green_run_block,
                    comments=ctx.comments,
                    # A phase2-completed resume that is only re-auditing
                    # budget-exceeded children must NOT re-run the parent
                    # deep analysis (AC3) — children only.
                    skip_parent_deep=child_only_phase2,
                    owning_root=owning_root,
                    max_citations_per_ac=max_citations_per_ac,
                    child_in_main_slot=ctx.child_in_main_slot,
                )
        else:
            # ── PARENT-FIRST flow (default, SA-0MSKB6VJA005N43F) ──
            # Phase 1 screens parent ACs only (no child AC screening) and
            # Phase 2 parent deep analysis completes BEFORE any child audit is
            # considered. Then the parent verdict drives the child pass-through:
            #   - parent passes with no gaps → all children inherit passed
            #     (zero child audits), unless a child's own content changed
            #   - parent has gaps → only gap-mapped children are audited;
            #     unrelated children are not audited
            # --audit-children (Feature 2) forces the full per-child flow.
            if not phase1_checkpointed:
                phase2_completed = False
                phase2_skip_note = None
            has_blocking_cq = bool(_effective_blocking_findings(
                cq_findings, ctx.fp_screen_results
            ))
            _checkpoint_phase_start(checkpoint, PHASE_PHASE2)
            pending_children: list[tuple[int, dict]] = []
            if not phase1_checkpointed:
                # 1. Parent Phase 2 deep analysis FIRST (parent-only).
                if has_blocking_cq:
                    # Blocking CQ findings → demote met verdicts to partial and
                    # skip Phase 2 (mirrors the full-flow gate: the verdict is
                    # already "Ready to close: No" via the CQ findings, so the
                    # parent deep call would only burn model latency).
                    ac_results = _demote_met_to_partial(ac_results)
                elif _is_low_risk_small(
                    work_item.get("effort"), work_item.get("risk")
                ):
                    # Small effort + Low risk — skip Phase 2 per SA-0MSQ026T3009QY2L.
                    # Phase 1 verdicts stand unchanged; evidence notes the skip reason.
                    print(
                        f"Skipping Phase 2 deep analysis (parent-first): "
                        f"effort={work_item.get('effort')}, risk={work_item.get('risk')}. "
                        f"Phase 1 verdicts stand unchanged.",
                        file=sys.stderr,
                    )
                    ac_results = _annotate_skip_evidence(
                        ac_results,
                        f"Phase 2 deep analysis skipped (effort={work_item.get('effort')}, "
                        f"risk={work_item.get('risk')}): small, low-risk item per "
                        f"SA-0MSQ026T3009QY2L. Phase 1 verdict stands.",
                    )
                    phase2_skip_note = (
                        f"small, low-risk item (effort={work_item.get('effort')}, "
                        f"risk={work_item.get('risk')}) per SA-0MSQ026T3009QY2L"
                    )
                elif acs and acs[0] != "No acceptance criteria defined.":
                    print(
                        "Phase 1 passed: running Phase 2 deep code analysis "
                        "(parent-first)...",
                        file=sys.stderr,
                    )
                    ac_results, _, phase2_completed = _run_phase2_deep_analysis(
                        work_item, ac_results, [],  # parent-only
                        resolved_model=resolved_model,
                        pi_bin=pi_bin,
                        debug_log=debug_log,
                        script_failure_callback=ctx.record_script_failure,
                        timeout=timeout,
                        runner=runner,
                        batch_phase2=batch_phase2,
                        worklog_dir=worklog_dir,
                        ac_fallback_used=ac_fallback_used,
                        green_run_block=green_run_block,
                        comments=ctx.comments,
                        owning_root=owning_root,
                        max_citations_per_ac=max_citations_per_ac,
                        child_in_main_slot=ctx.child_in_main_slot,
                    )

                # 2. Parent verdict: any gaps? (unmet/partial ACs or blocking CQ).
                parent_gaps = _parent_has_gaps(ac_results) or has_blocking_cq
                gap_child_ids = set(
                    _map_gaps_to_children(ac_results, active_children)
                ) if parent_gaps else set()

                # 3. Child pass-through decision.
                pending_children: list[tuple[int, dict]] = []
                for child in active_children:
                    cr = {
                        "title": child.get("title", ""),
                        "id": child.get("id", ""),
                        "status": child.get("status", ""),
                        "stage": child.get("stage", ""),
                        "effort": child.get("effort"),
                        "risk": child.get("risk"),
                    }
                    if _elapsed() >= elapsed_guard:
                        elapsed_now = _elapsed()
                        print(
                            f"Warning: parent-process budget exceeded "
                            f"({elapsed_now:.0f}s elapsed / {elapsed_guard}s "
                            f"budget). Recording child {child.get('id', '')} "
                            f"({child.get('title', '')}) as "
                            f"{BUDGET_EXCEEDED_TEXT}. Raise the budget via "
                            f"--parent-timeout or AUDIT_PARENT_TIMEOUT and "
                            f"re-run to complete the audit.",
                            file=sys.stderr,
                        )
                        cr["ac_results"] = [
                            _budget_exceeded_ac_result(
                                elapsed_now, float(elapsed_guard)
                            )
                        ]
                        cr["child_audit_ready"] = False
                        cr["budget_exceeded"] = True
                        child_results.append(cr)
                        _record_child_budget_exceeded(
                            checkpoint, cr["id"], elapsed_now,
                            float(elapsed_guard),
                        )
                        continue

                    if child.get("status") == "completed" and child.get("stage") == "done":
                        cr["child_audit_ready"] = True
                        cr["ac_results"] = _child_acs_from_own_audit(
                            child, runner, worklog_dir=worklog_dir,
                        )
                        child_results.append(cr)
                        continue

                    if not parent_gaps:
                        # Parent passed with no gaps. A child may inherit that
                        # pass (AC2) only when it has actually reached review
                        # (in_review/done); a pre-review child has not been
                        # implemented/reviewed yet, so it must be audited
                        # independently and must block closure — inherited_pass
                        # must never exempt a pre-review child from the stage
                        # check (SA-0MUA4Q431008HIH0 / SA-0MUD5R5EQ000D1V2).
                        # Changed children are also never silently
                        # inherited-passed (AC6).
                        if (
                            child.get("stage") not in ("in_review", "done")
                            or _child_content_changed(
                                runner, child["id"], worklog_dir=worklog_dir,
                                work_item=child,
                            )
                        ):
                            cr["child_audit_ready"] = False
                            pending_children.append((len(child_results), child))
                        else:
                            cr["inherited_pass"] = True
                            cr["child_audit_ready"] = True
                            cr["ac_results"] = [{
                                "text": "Inherited from parent pass",
                                "verdict": "met",
                                "evidence": (
                                    "Parent audit passed with no gaps; child "
                                    "inherits passed (SA-0MSKB6VJA005N43F)."
                                ),
                            }]
                    elif child["id"] in gap_child_ids:
                        # Parent has gaps and this child owns the affected files.
                        # Before re-screening, check whether the child already
                        # has a content-fresh stored audit (AC1): if so the
                        # child's own audit already evaluated its ACs and the
                        # parent can reuse those verdicts without a fresh
                        # Phase 1 screen. The content-fingerprint gate is
                        # required here (strict — legacy fingerprint-less
                        # audits are re-screened, preserving prior behaviour).
                        verdict, audited_at = (None, None)
                        if not force:
                            verdict, audited_at = _get_child_content_fresh_verdict(
                                runner, child["id"], worklog_dir=worklog_dir,
                                child=child,
                            )
                        if verdict is not None:
                            # Content-fresh stored audit — adopt its verdicts
                            # and skip re-screening (AC1).
                            cr["child_audit_ready"] = verdict is True
                            cr["child_audit_not_ready"] = verdict is False
                            cr["reused_from"] = audited_at
                            cr["ac_results"] = _child_acs_from_own_audit(
                                child, runner, worklog_dir=worklog_dir,
                            )
                        else:
                            # No content-fresh audit — full audit required (AC3).
                            cr["child_audit_ready"] = False
                            pending_children.append((len(child_results), child))
                    else:
                        # Unrelated child → not audited (AC3), does not block.
                        cr["pass_through"] = "unrelated_to_gaps"
                        cr["child_audit_ready"] = True
                        cr["ac_results"] = [{
                            "text": "Not audited (unrelated to parent gaps)",
                            "verdict": "partial",
                            "evidence": (
                                "Parent audit has gaps; this child is unrelated to "
                                "the gap files and was not audited "
                                "(SA-0MSKB6VJA005N43F)."
                            ),
                        }]
                    child_results.append(cr)

                # 4. Phase 1 child AC review for pending (gap-mapped / changed)
                # children only — the parent's critical path is unaffected.
                if pending_children:
                    # In-main-slot mode (SA-0MT2XRGEU0009QRE) is inherently
                    # sequential (one main slot): child Phase-1 screens run one at
                    # a time with a /compact between them, so parallel dispatch is
                    # forced to 1; the separate-process path keeps the slot-aware
                    # parallel ceiling.
                    parallelism = 1 if ctx.child_in_main_slot else _resolve_child_concurrency()
                    # Phase 1 batch screening (SA-0MVI6VRJT005M650 AC5): fold
                    # every pending child screen into ONE call instead of the
                    # N child calls of the N+1 structure. Opt-in (default off)
                    # and never used in-main-slot mode, which is inherently
                    # sequential by design.
                    if (
                        len(pending_children) > 1
                        and not ctx.child_in_main_slot
                        and _phase1_batch_enabled()
                    ):
                        _batched = _phase1_review_children_batched(
                            pending_children,
                            ctx.resolved_phase1_model, ctx.resolved_model,
                            pi_bin, debug_log, timeout,
                            runner, ctx.record_script_failure,
                            ac_fallback_used=ac_fallback_used,
                            green_run_block=green_run_block,
                        )
                        for _ci, _acs in _batched.items():
                            child_results[_ci]["ac_results"] = _acs
                    elif parallelism > 1 and len(pending_children) > 1:
                        with ThreadPoolExecutor(max_workers=parallelism) as executor:
                            futures = [
                                executor.submit(
                                    _phase1_review_child_acs,
                                    ci, child,
                                    ctx.resolved_phase1_model, ctx.resolved_model,
                                    pi_bin, debug_log, timeout,
                                    runner, ctx.record_script_failure,
                                    ac_fallback_used=ac_fallback_used,
                                    child_in_main_slot=ctx.child_in_main_slot,
                                    green_run_block=green_run_block,
                                )
                                for ci, child in pending_children
                            ]
                            for future in futures:
                                ci, acs = future.result()
                                child_results[ci]["ac_results"] = acs
                    else:
                        for ci, child in pending_children:
                            _ci, acs = _phase1_review_child_acs(
                                ci, child,
                                ctx.resolved_phase1_model, ctx.resolved_model,
                                pi_bin, debug_log, timeout,
                                runner, ctx.record_script_failure,
                                ac_fallback_used=ac_fallback_used,
                                child_in_main_slot=ctx.child_in_main_slot,
                                green_run_block=green_run_block,
                            )
                            child_results[ci]["ac_results"] = acs

            if not phase1_checkpointed:
                _checkpoint_phase_done(checkpoint, PHASE_CHILDREN, {
                    "ac_results": ac_results,
                    "child_results": child_results,
                    "child_persist_results": child_persist_results,
                    "phase2_completed": phase2_completed,
                    "phase2_skip_note": phase2_skip_note,
                })

            # 5. Child Phase 2 deep analysis for pending children only
            # (parent already deep-verified — skip_parent_deep=True).
            if (pending_children
                    or (phase1_checkpointed
                        and _children_need_phase2(child_results))
            ) and not has_blocking_cq:
                ac_results, child_results, phase2_completed = _run_phase2_deep_analysis(
                    work_item, ac_results, child_results,
                    resolved_model=resolved_model,
                    pi_bin=pi_bin,
                    debug_log=debug_log,
                    script_failure_callback=ctx.record_script_failure,
                    timeout=timeout,
                    runner=runner,
                    batch_phase2=batch_phase2,
                    worklog_dir=worklog_dir,
                    ac_fallback_used=ac_fallback_used,
                    green_run_block=green_run_block,
                    comments=ctx.comments,
                    skip_parent_deep=True,
                    owning_root=owning_root,
                    max_citations_per_ac=max_citations_per_ac,
                    child_in_main_slot=ctx.child_in_main_slot,
                )

            # 6. Persist child audits (inherited children are explicit in the
            # parent report; only audited children get persisted audits).
            child_persist_results = []
            if persist:
                for child in child_results:
                    if child.get("inherited_pass") or child.get("pass_through"):
                        continue  # no per-child audit was run
                    if child.get("reused_from"):
                        # Persistence hygiene (LP-0MSQ32MF200675AR AC5): a
                        # reused child keeps its own authoritative audit —
                        # re-persisting it would overwrite the child's own
                        # fingerprint-bearing report and break future
                        # content-gate reuse.
                        continue
                    # AC2 guard: never persist a PENDING (unserviced
                    # in-main-slot) child report over a child audit that is
                    # content-fresh (matching content fingerprint — embedded
                    # v2/v3 line OR the audit RECORD's schema-2 digest a
                    # session-persisted ``wl audit-set`` report carries) and
                    # carries real, non-pending verdicts. This is the
                    # loop-breaking guard: a serviced child's authoritative
                    # audit — persisted by the runner or by a session — must
                    # survive a parent re-run that merely re-emitted its
                    # screens (SA-0MWWE4XQ8005WM3C). A genuine (non-pending)
                    # re-audit result still persists, and legacy
                    # fingerprint-less audits keep their pre-existing
                    # behaviour.
                    if (not force
                            and _pending_main_slot_child_ids([child])
                            and _get_child_content_fresh_verdict(
                                runner, child["id"],
                                worklog_dir=worklog_dir,
                            )[0] is not None):
                        continue
                    child_fingerprint = _compute_content_fingerprint(
                        runner, child["id"], worklog_dir=worklog_dir,
                    )
                    child_rc, _child_report = _persist_child_audit(
                        child_id=child["id"],
                        child_title=child["title"],
                        child_status=child["status"],
                        child_stage=child["stage"],
                        ac_results=child["ac_results"],
                        pi_bin=pi_bin,
                        model=resolved_model,
                        model_source=model_source,
                        worklog_dir=worklog_dir,
                        content_fingerprint=child_fingerprint,
                        runner=runner,
                    )
                    child_persist_results.append({
                        "id": child["id"],
                        "title": child["title"],
                        "success": child_rc == 0,
                    })
                    # Child persistence failure is FATAL (LP-0MSQ32HNR007AI6B): a
                    # parent report whose child audits were never persisted is
                    # misleading — abort with a non-zero exit instead of warning.
                    if child_rc != 0 and child_rc != PERSIST_CONTENT_INVALID:
                        print(
                            f"Error: Failed to persist audit for child {child['id']} "
                            f"({child['title']}): persist_audit returned exit code "
                            f"{child_rc}. Aborting the run — the parent report "
                            f"would be misleading without the child audit.",
                            file=sys.stderr,
                        )
                        return 1
                    if child_rc == PERSIST_CONTENT_INVALID:
                        print(
                            f"Warning: audit for child {child['id']} "
                            f"({child['title']}) persisted with fallback content "
                            "(verdict JSON rejected); the child audit is usable.",
                            file=sys.stderr,
                        )


        # ------------------------------------------------------------------
        _checkpoint_phase_done(checkpoint, PHASE_PHASE2, {
            "ac_results": ac_results,
            "child_results": child_results,
            "child_persist_results": child_persist_results,
            "phase2_completed": phase2_completed,
            "phase2_skip_note": phase2_skip_note,
        })

    finally:
        ctx.ac_results = ac_results
        ctx.child_results = child_results
        ctx.phase2_completed = phase2_completed
        ctx.phase2_skip_note = phase2_skip_note
        ctx.child_persist_results = child_persist_results
    return None


def _phase_report(ctx: _AuditContext) -> int:
    """Phase 5 — quality epics, report assembly/output, persistence + readback.

    Sets ctx.audit_verdict and ctx.audit_completed for the terminal
    lifecycle. Returns the process exit code (0 on success, non-zero on
    persistence/readback failure).
    """
    issue_id = ctx.issue_id
    json_mode = ctx.json_mode
    runner = ctx.runner
    worklog_dir = ctx.worklog_dir
    pi_bin = ctx.pi_bin
    resolved_model = ctx.resolved_model
    model_source = ctx.model_source
    debug_log = ctx.debug_log
    timeout = ctx.timeout
    persist = ctx.persist
    ac_fallback_used = ctx.ac_fallback_used
    work_item = ctx.work_item
    cq_findings = ctx.cq_findings
    cq_fixes_applied = ctx.cq_fixes_applied
    cq_skipped_reason = ctx.cq_skipped_reason
    ac_results = ctx.ac_results
    child_results = ctx.child_results
    phase2_completed = ctx.phase2_completed
    phase2_skip_note = ctx.phase2_skip_note
    green_run_sha = ctx.green_run_sha
    auto_green_run_sha = ctx.auto_green_run_sha
    test_skill_run_sha = ctx.test_skill_run_sha
    herdr_green_run_sha = ctx.herdr_green_run_sha
    content_fingerprint = ctx.content_fingerprint
    child_persist_results = ctx.child_persist_results
    audit_verdict = ctx.audit_verdict
    audit_completed = ctx.audit_completed

    try:
        # Create quality epics for findings (before report assembly)
        # ------------------------------------------------------------------
        if cq_findings:
            try:
                from code_review.scripts.create_quality_epics import (
                    create_epics_for_findings,
                )
                _epic_result = create_epics_for_findings(cq_findings, runner=runner)
            except ImportError:
                _epic_result = {"epic_id": None, "error": "create_quality_epics module not available"}
            except Exception as exc:  # noqa: BLE001 -- epic creation failure
                _epic_result = {"epic_id": None, "error": str(exc)}

        # Assemble and output report. The assembly is reusable: the bounded
        # re-ask path (SA-0MSF3RXUB000NLOI) reassembles the report after a
        # single model re-emit of the verdict array.
        # UN-SERVICED in-main-slot children (SA-0MVAWFUU0004VW45 AC2): read
        # the pending-screens signal written by the PREVIOUS run so children
        # whose in-main-slot screens were never serviced are treated as
        # not-assessed/inherited instead of re-blocking the parent's
        # readiness decision. Read once here and shared by the report and the
        # JSON payload (and by the signal rewrite below).
        stale_pending_ids = _read_pending_screens_signal(
            issue_id, ctx.owning_root, ctx.checkpoint_dir,
        )

        # Resolved audit scope (LP-0MVZ6R5H8007NYLR AC4): record which
        # repository the evidence came from on every persisted report — the
        # per-audit git evidence root (``--code-root`` override or the
        # default owning-project root) and the worklog root are independent
        # axes, and a cross-repo reader must be able to tell them apart
        # without remembering which flags were passed (child
        # LP-0MWDDRWX6006YE0Z AC1/AC2). Emitted at assembly so it lands in
        # the persisted report before ``persist_audit()``.
        code_root = (
            ctx.per_audit_project_root
            if ctx.per_audit_project_root else str(TARGET_PROJECT_ROOT)
        )
        try:
            worklog_root = str(Path(worklog_dir).resolve().parent)
        except (TypeError, ValueError):  # pragma: no cover - defensive
            worklog_root = "<unknown worklog root>"
        audit_scope = (
            "## Audit Scope\n\n"
            f"Code root: {code_root}\n"
            f"Worklog root: {worklog_root}\n"
            # Actually-read attestation (WL-0MX8WKFOG0056BZF AC1): the
            # configured root alone cannot distinguish a genuine verdict from
            # a mis-scoped read, so record the root the model session was
            # pinned to (the per-audit target root) plus a bounded top-level
            # source listing captured from it. A contaminated read shows the
            # wrong listing to the report reader.
            + _actually_read_attestation(
                Path(ctx.per_audit_project_root)
                if ctx.per_audit_project_root else None
            )
        )

        def _assemble_report() -> str:
            # Advisory AC-table reconciliation (SA-0MWY747SX001YBR6): re-attach
            # the parent's per-criterion table metadata from the rows read at
            # fetch time so Phase 2 (which rebuilds verdict dicts) and the
            # bounded re-ask cannot drop a ``modified`` row's original wording
            # or justification. Child criteria are attached when their verdicts
            # are built, and Phase 2 preserves those keys.
            _attach_ac_table_metadata(ac_results, ctx.ac_rows)
            assembled = _assemble_issue_report(
                work_item, ac_results, child_results,
                code_quality_findings=cq_findings,
                code_quality_fixes_applied=cq_fixes_applied,
                code_quality_skipped_reason=cq_skipped_reason,
                fp_screen_results=ctx.fp_screen_results,
                remediation_results=ctx.remediation_results,
                model=resolved_model,
                model_source=model_source,
                phase2_completed=phase2_completed,
                phase2_skip_note=phase2_skip_note,
                green_run_sha=green_run_sha,
                auto_green_run_sha=auto_green_run_sha,
                test_skill_run_sha=test_skill_run_sha,
                herdr_green_run_sha=herdr_green_run_sha,
                content_fingerprint=content_fingerprint,
                merge_gate_evidence=ctx.merge_gate_evidence,
                snapshot_exempt=ctx.snapshot_exempt_children,
                stale_pending_ids=stale_pending_ids,
                audit_scope=audit_scope,
            )
            # Wrap report with failure notice if any subprocess calls failed
            if ctx.script_failure:
                notice = FailureNotice(
                    script_name=ctx.script_failure["script_name"],
                    reason=ctx.script_failure["reason"],
                    stderr_context=ctx.script_failure["stderr"],
                )
                assembled = notice.wrap(assembled)
            return assembled

        # Recompute the content fingerprint immediately before it is
        # persisted — AFTER any AC-status reconciliation writes
        # (SA-0MX1UQUII001SXTX AC1): schema 3 hashes each criterion's
        # ``status``, so persisting the Phase 1 capture (which predates an
        # audit's own AC-status writes) would leave the freshly persisted
        # digest stale forever — every re-audit would re-read the table,
        # never match, and loop. This fresh read (the audit's ONE persist-
        # time row read; the run's other fingerprint call sites share the
        # Phase 1 prefetched rows) serves the report line, the producer-
        # review metadata and the dry-run freshness refresh. Fail-open: an
        # unreadable row set yields None → no fingerprint line is stored
        # (the content gate stays silent; the pipeline re-runs) — never a
        # mismatched digest.
        content_fingerprint = _compute_content_fingerprint(
            runner, issue_id, worklog_dir=worklog_dir, work_item=work_item,
        )
        ctx.content_fingerprint = content_fingerprint

        report = _assemble_report()

        # Test-failure mode persistence (SA-0MW0JJ36Z000AF57 AC5/AC7): record
        # the resolved mode (greppable, so the freshness gate can compare mode
        # strength) and the `## Test Failure Mode` evidence section. Appended
        # AFTER the report body so the leading `Ready to close:` line and the
        # fingerprint line are unchanged for existing parsers.
        mode_metadata = (
            f"{TEST_FAILURE_MODE_PREFIX}"
            f"{_test_failure_mode_name(ctx.strict)} "
            f"(source: {ctx.strict_source})"
        )
        mode_section = ctx.test_failure_mode_section or (
            _format_test_failure_mode_section(
                ctx.test_failure_evaluation,
                strict=ctx.strict, source=ctx.strict_source,
            )
        )
        report = report + "\n" + mode_metadata + "\n" + mode_section + "\n"

        # Per-run reliability summary (R7 AC1): emit exactly one stable,
        # machine-greppable line to stderr and append it to the report so it
        # is persisted with the audit.
        reliability_summary = emit_reliability_summary()
        if reliability_summary:
            report = report + "\n" + reliability_summary + "\n"

        # Persist the resumable in-main-slot pending-screens signal so a
        # later run completes exactly the outstanding child screens without a
        # full re-audit (SA-0MU32TE120012T49 AC3). Skipped when checkpointing
        # is disabled (--no-checkpoint / no resolvable HEAD).
        if ctx.checkpoint is not None and ctx.checkpoint_dir:
            _write_pending_screens_signal(
                _pending_main_slot_child_ids(child_results),
                issue_id, ctx.owning_root, ctx.checkpoint_dir,
            )

        # Capture the audit verdict for the status lifecycle transition.
        # The finally block only trusts this verdict when the audit pipeline
        # completed successfully (no script failures).
        audit_verdict = _parse_ready_to_close(report)

        # Producer-review flag decision (SA-0MVR9B1UH002BUST): resolved ONCE
        # here, before persistence, so the persisted report records the
        # decision (AC4) and the terminal lifecycle applies exactly the same
        # rule. The report line is skipped for a --do-not-persist dry run
        # (no report is stored); the flag rules themselves still apply.
        ctx.producer_review = _resolve_producer_review_decision(
            ctx, audit_verdict,
        )
        if ctx.producer_review["action"] != PRODUCER_REVIEW_UNTOUCHED:
            review_line = _format_producer_review_line(ctx.producer_review)
            if review_line:
                print(review_line, file=sys.stderr)
        if persist:
            report = _append_producer_review_metadata(
                report, ctx.producer_review,
            )

        if json_mode:
            payload = _build_issue_json(
                work_item, ac_results, child_results,
                code_quality_findings=cq_findings,
                code_quality_fixes_applied=cq_fixes_applied,
                fp_screen_results=ctx.fp_screen_results,
                remediation_results=ctx.remediation_results,
                phase2_completed=phase2_completed,
                phase2_skip_note=phase2_skip_note,
                snapshot_exempt=ctx.snapshot_exempt_children,
                stale_pending_ids=stale_pending_ids,
            )
            payload["child_persist_results"] = child_persist_results
            # Test-failure mode + excusal evidence in the --json payload (AC2/
            # AC5): the same data as the persisted `## Test Failure Mode`
            # section so machine consumers see which mode ran and, for every
            # excused failure, its classification and relatedness evidence.
            payload["test_failure_mode"] = {
                "mode": _test_failure_mode_name(ctx.strict),
                "strict": ctx.strict,
                "source": ctx.strict_source,
                "evaluation": ctx.test_failure_evaluation,
            }
            # Include script failure info in JSON output
            if ctx.script_failure:
                payload["script_failure"] = {
                    "script_name": ctx.script_failure["script_name"],
                    "reason": ctx.script_failure["reason"],
                    "stderr": ctx.script_failure.get("stderr", ""),
                }
            print(json.dumps(payload, indent=2))
        else:
            print(report, end="")
            # Print closing sentence (stdout UX – not persisted)
            print()
            print(_get_closing_sentence(report))

        if persist:
            persist_rc = persist_audit(issue_id, report, worklog_dir=worklog_dir)
            if persist_rc == PERSIST_CONTENT_INVALID:
                # The final persistence step rejected the assembled verdict
                # content (malformed JSON). Bounded recovery: re-ask the
                # model ONCE to re-emit the verdict array in valid JSON —
                # never re-run the full audit pipeline (SA-0MSF3RXUB000NLOI).
                repaired_acs = _reask_verdict_array_once(
                    work_item, ac_results,
                    resolved_model=resolved_model,
                    pi_bin=pi_bin,
                    debug_log=debug_log,
                    timeout=timeout,
                )
                if repaired_acs is not None:
                    ac_results = repaired_acs
                    # The bounded re-ask recovered a genuine verdict array:
                    # clear the infra-fallback flag so a genuine "No" from the
                    # repaired verdicts still demotes (SA-0MSGMR7CX00588TZ AC4).
                    ac_fallback_used.clear()
                    report = _assemble_report()
                    # The re-asked verdicts may change the overall verdict, so
                    # re-resolve the review decision against the reassembled
                    # report and re-apply the metadata line (idempotent).
                    ctx.producer_review = _resolve_producer_review_decision(
                        ctx, _parse_ready_to_close(report),
                    )
                    report = _append_producer_review_metadata(
                        report, ctx.producer_review,
                    )
                    persist_rc = persist_audit(
                        issue_id, report, worklog_dir=worklog_dir
                    )
                if persist_rc == PERSIST_CONTENT_INVALID:
                    # persist_audit already persisted the compact fallback
                    # notice (usable, identity/readback guards pass); surface
                    # a warning instead of failing the run.
                    print(
                        f"Warning: persisted audit for {issue_id} with fallback "
                        "content — the verdict JSON could not be recovered "
                        "after the bounded re-ask.",
                        file=sys.stderr,
                    )
                    persist_rc = 0
            if persist_rc != 0:
                print(
                    f"Error: Failed to persist audit for {issue_id} "
                    f"(exit code {persist_rc})",
                    file=sys.stderr,
                )
                return persist_rc
            # Readback verification: confirm the stored audit is retrievable
            try:
                rb_data = _run_wl(runner, ["wl", "audit-show", issue_id, "--json"],
                                  worklog_dir=worklog_dir)
            except RuntimeError as exc:
                print(
                    f"Error: Readback verification failed for {issue_id}: {exc}",
                    file=sys.stderr,
                )
                return 1
            if not isinstance(rb_data, dict):
                print(
                    f"Error: Readback verification for {issue_id}: "
                    f"invalid response from wl audit-show",
                    file=sys.stderr,
                )
                return 1
            audit_obj = rb_data.get("audit")
            if audit_obj is None:
                print(
                    f"Error: Readback verification for {issue_id}: "
                    f"no audit object found",
                    file=sys.stderr,
                )
                return 1
            # Check rawOutput first, fall back to summary (some audits store
            # content in summary instead of rawOutput).
            raw_output = audit_obj.get("rawOutput")
            if not raw_output:
                raw_output = audit_obj.get("summary")
            if not raw_output:
                print(
                    f"Error: Readback verification for {issue_id}: "
                    f"stored audit is null or both rawOutput and summary are empty",
                    file=sys.stderr,
                )
                return 1
            # Content identity check (AC4): the stored audit must reference
            # the target work-item ID. This confirms the persisted audit
            # belongs to the intended item — not just that *some* non-empty
            # audit was stored (which would not catch the stale-report
            # contamination class of bug).
            if issue_id not in (raw_output or ""):
                print(
                    f"Error: Readback verification for {issue_id}: "
                    f"stored audit does not reference {issue_id}; "
                    f"suspected cross-work-item contamination",
                    file=sys.stderr,
                )
                return 1
            audit_completed = True
            return 0
        audit_completed = True
        return 0

    finally:
        ctx.ac_results = ac_results
        ctx.audit_verdict = audit_verdict
        ctx.audit_completed = audit_completed


def _read_item_lifecycle_state(
    runner: Runner,
    issue_id: str,
    worklog_dir: str | None,
) -> tuple[str, str] | None:
    """Read back an item's current status/stage via ``wl show <id> --json``.

    Used by the post-update lifecycle verification (WL-0MSVVFBJ2003RRYK):
    the terminal ``wl update`` may exit 0 while the item's state silently
    stays unchanged, so the runner must verify the transition independently
    through a fresh readback rather than trust the update's exit code.

    Returns ``(status, stage)`` (stage normalized to a string, empty when
    absent), or ``None`` when the readback fails (wl error, invalid JSON,
    missing workItem/status) so the caller treats it as unverified.
    """
    try:
        data = _run_wl(runner, ["wl", "show", issue_id, "--json"],
                       worklog_dir=worklog_dir)
    except RuntimeError:
        return None
    if not isinstance(data, dict):
        return None
    wi = data.get("workItem")
    if not isinstance(wi, dict):
        wi = data
    status = wi.get("status")
    if not status:
        return None
    return status, str(wi.get("stage") or "")


def _lifecycle_state_matches(
    expected_status: str | None,
    expected_stage: str | None,
    actual: tuple[str, str] | None,
) -> bool:
    """Whether the readback state matches the expected terminal state.

    A ``None`` readback (unverifiable) never matches — the transition is
    treated as not applied so the caller retries then fails loudly.
    """
    if actual is None:
        return False
    actual_status, actual_stage = actual
    return actual_status == expected_status and actual_stage == expected_stage


# ---------------------------------------------------------------------------
# Status/stage compatibility (mirrors ContextHub's statusStageCompatibility).
# Kept inlined to avoid importing from ContextHub — the audit runner is
# self-contained.
# ---------------------------------------------------------------------------
_STATUS_STAGE_COMPAT: dict[str, frozenset[str]] = {
    "open": frozenset({"idea", "intake_complete", "plan_complete"}),
    "in-progress": frozenset({"intake_complete", "plan_complete"}),
    "input_needed": frozenset({"idea", "intake_complete", "plan_complete"}),
    "blocked": frozenset({"idea", "intake_complete", "plan_complete"}),
    "completed": frozenset({"in_review", "done"}),
    "deleted": frozenset({"idea", "intake_complete", "plan_complete", "done"}),
}
_DEFAULT_SAFE_STAGE = "plan_complete"


def _coerce_valid_status_stage(status, stage):
    """Validate and coerce a (status, stage) pair to a valid combination.

    When the captured pre-audit status/stage is incompatible (e.g. ``blocked``
    + ``in_review``), keep the captured status but fall back to the nearest
    valid stage.  A warning is printed to ``stderr`` so operators know the
    original state was non-standard.

    Args:
        status: The pre-audit status (may be ``None`` → defaults to ``"open"``).
        stage:  The pre-audit stage (may be ``None``).

    Returns:
        A ``(status, stage)`` tuple guaranteed to be a valid combination per the
        ``_STATUS_STAGE_COMPAT`` mapping.
    """
    effective_status = status or "open"
    effective_stage = stage

    # If stage is None, apply the existing fallback logic.
    if effective_stage is None:
        effective_stage = (
            "in_review" if effective_status == "completed" else "plan_complete"
        )

    # Legacy hybrid recovery (WL-0MV85WE7Q00044P9). Before Option A the
    # audit-tier claim flipped status to ``in-progress`` while leaving the
    # stage at ``in_review`` (or a terminal ``done``). Coercing such a
    # review-queue item to ``in-progress/plan_complete`` strands it off the
    # review queue, so restore it to its true terminal ``completed`` status
    # instead. This makes the ``in_review`` → ``plan_complete`` coercion
    # unreachable for review-queue items.
    if effective_status in ("in-progress", "in_progress") and effective_stage in ("in_review", "done"):
        print(
            f"Warning: captured pre-audit state "
            f"({effective_status}/{effective_stage}) is the legacy audit-claim "
            f"hybrid; restoring to (completed/{effective_stage}) so the item "
            "stays on the review queue.",
            file=sys.stderr,
        )
        return "completed", effective_stage

    # Check validity.
    valid_stages = _STATUS_STAGE_COMPAT.get(effective_status)
    if valid_stages is not None and effective_stage in valid_stages:
        return effective_status, effective_stage

    # Invalid combo — coerce.
    coerced_stage = _DEFAULT_SAFE_STAGE
    print(
        f"Warning: pre-audit state ({effective_status}/{effective_stage}) is "
        f"an invalid status/stage combination; coercing to "
        f"({effective_status}/{coerced_stage}).",
        file=sys.stderr,
    )
    return effective_status, coerced_stage


def _release_assignee_flags(
    runner: Runner,
    issue_id: str,
    worklog_dir: str | None,
) -> list[str]:
    """Return ``["--assignee", ""]`` when *issue_id* holds a releasable claim.

    Reuses the shared claim-release predicate
    (:func:`shared.claim_release.should_release_assignee`) rather than
    re-deriving the release rule, so the audit's restore writes can never
disagree with ``StatusLifecycle`` about what a claim is (assignee-release
    invariant). The release is the safe default when the readback fails or the
    item carries no ``assignee`` field (the write is a no-op when the claim is
    already empty), so a stranded claim can never survive a restore.
    """
    try:
        data = _run_wl(
            runner, ["wl", "show", issue_id, "--json"],
            worklog_dir=worklog_dir,
        )
    except RuntimeError:
        return ["--assignee", ""]
    item = data.get("workItem") if isinstance(data, dict) else None
    if not isinstance(item, dict):
        item = data if isinstance(data, dict) else {}
    return _claim_release_flags_for_item(item)


def _claim_release_flags_for_item(item: dict) -> list[str]:
    """Claim-release flags for an already-fetched work-item payload.

    Split out of :func:`_release_assignee_flags` so the CAS guard
    (SA-0MWFMV31W00532T3 AC5) can share the single ``wl show`` read that
    decides both the claim release and the conditional-write expectation.
    """
    # Fail-safe: release unless the item explicitly reports an empty claim.
    if "assignee" not in item or should_release_assignee(item):
        return ["--assignee", ""]
    return []


def _lifecycle_cmd_side_effect_flags(cmd: Sequence[str]) -> list[str]:
    """Flags in *cmd* that change something beyond the lifecycle write itself.

    A restore/re-assert command may also carry producer-review or similar
    flags; when it does, the write is never redundant even if the item already
    matches the target status/stage (those flags still have to land).
    """
    allowed = {"--status", "--stage", "--assignee", "--json"}
    return [
        flag for flag in cmd
        if flag.startswith("--") and flag not in allowed
    ]


def _guard_restore_cmd(
    ctx: _AuditContext,
    cmd: Sequence[str],
    expected_status: str,
    expected_stage: str,
) -> tuple[list[str] | None, bool]:
    """Add CAS flags to a restore write, or report it as redundant (AC5).

    Restore writes must never blind-overwrite a lifecycle they did not
    observe, and must never re-issue a write that would change nothing. This
    helper performs ONE ``wl show`` read and returns:

    * ``(None, True)`` — the item already carries the expected status/stage
      and holds no releasable claim, and the command carries no other
      side-effect flag (e.g. ``--needs-producer-review``), so the write would
      be a no-op. The caller skips it (no redundant write, no CAS round-trip).
    * ``(cmd_with_cas, False)`` — ``--if-status``/``--if-stage`` pinned to the
      state just observed, so a concurrent writer that moved the item makes
      the write fail with ``stale`` (the caller re-reads and retries) instead
      of clobbering it.
    * ``(cmd, False)`` — the read failed or carried no lifecycle: the write
      stays unconditional and the existing readback verification still
      governs. Never a silent success.
    """
    try:
        data = _run_wl(
            ctx.runner, ["wl", "show", ctx.issue_id, "--json"],
            worklog_dir=ctx.worklog_dir,
        )
    except RuntimeError:
        return None, False
    item = data.get("workItem") if isinstance(data, dict) else None
    if not isinstance(item, dict):
        item = data if isinstance(data, dict) else {}
    status = str(item.get("status") or "")
    stage = str(item.get("stage") or "")
    claim_flags = _claim_release_flags_for_item(item)
    side_effect_flags = _lifecycle_cmd_side_effect_flags(cmd)
    if (
        status and stage and not claim_flags and not side_effect_flags
        and _lifecycle_state_matches(expected_status, expected_stage, (status, stage))
    ):
        return None, True
    if not status or not stage:
        return None, False
    flags = list(cmd)
    insert_at = len(flags) - 1 if flags and flags[-1] == "--json" else len(flags)
    flags[insert_at:insert_at] = [
        "--if-status", status, "--if-stage", stage,
    ]
    return flags, False


def _verified_lifecycle_update(
    ctx: _AuditContext,
    expected_status: str,
    expected_stage: str,
    *,
    extra_flags: Sequence[str] = (),
    settle: bool = True,
    cas: bool = False,
) -> bool:
    """Apply, verify and settle-check a lifecycle write for *ctx*.

    Writes ``expected_status``/``expected_stage`` (plus *extra_flags*) via
    ``ctx.runner``, verifies the persisted state through an independent
    ``wl show`` readback with bounded retries, then — for restore writes
    (*settle* True) — re-reads after a bounded settle interval and
    re-applies the identical write once if a concurrent ``wl sync`` clobbered
    it (SA-0MW7Z77KI005MK0B).

    Returns True only when the persisted lifecycle was verified; an
    unverified write is never reported as success.
    """
    base_cmd = [
        "wl", "update", ctx.issue_id,
        "--status", expected_status,
        "--stage", expected_stage,
        *_release_assignee_flags(ctx.runner, ctx.issue_id, ctx.worklog_dir),
        *extra_flags,
        "--json",
    ]
    # The command actually sent (CAS-guarded) is rebuilt from the pristine
    # *base_cmd* on every attempt: re-guarding an already-guarded command would
    # duplicate ``--if-status``/``--if-stage`` and make the write invalid.
    cmd = base_cmd
    last_error: Exception | None = None
    for attempt in range(_STATUS_RESTORE_MAX_ATTEMPTS):
        try:
            cmd = base_cmd
            if cas:
                guarded, redundant = _guard_restore_cmd(
                    ctx, base_cmd, expected_status, expected_stage,
                )
                if redundant:
                    # The item already carries the target state and holds no
                    # claim: the write would change nothing (AC5).
                    return True
                if guarded is not None:
                    cmd = guarded
            _run_wl(ctx.runner, cmd, worklog_dir=ctx.worklog_dir)
            actual = _read_item_lifecycle_state(
                ctx.runner, ctx.issue_id, ctx.worklog_dir,
            )
            if _lifecycle_state_matches(expected_status, expected_stage, actual):
                last_error = None
                break
            last_error = RuntimeError(
                f"lifecycle write not applied: expected "
                f"status={expected_status!r} stage={expected_stage!r}, "
                f"readback status={actual[0] if actual else None!r} "
                f"stage={actual[1] if actual else None!r}"
            )
        except RuntimeError as exc:
            last_error = exc
        if attempt < _STATUS_RESTORE_MAX_ATTEMPTS - 1:
            time.sleep(_STATUS_RESTORE_RETRY_DELAY_S * (attempt + 1))
    if last_error is not None:
        return False
    if settle:
        return _settle_verify_lifecycle(
            ctx, cmd, expected_status, expected_stage,
        )
    return True


def _settle_verify_lifecycle(
    ctx: _AuditContext,
    cmd: Sequence[str],
    expected_status: str,
    expected_stage: str,
) -> bool:
    """Re-verify a restore after a bounded settle, re-applying once if clobbered.

    A concurrent ``wl sync`` is last-writer-wins on a stale snapshot: it can
    overwrite a restore *after* the immediate readback confirmed it. This
    sleeps :func:`_resolve_settle_delay` seconds, re-reads the persisted
    lifecycle and, when a mismatch is observed, re-applies the identical
    write up to :data:`_STATUS_SETTLE_MAX_REAPPLIES` times before declaring
    failure. Returns True when the final readback matches.
    """
    delay = _resolve_settle_delay()
    for attempt in range(_STATUS_SETTLE_MAX_REAPPLIES + 1):
        if delay > 0:
            time.sleep(delay)
        actual = _read_item_lifecycle_state(
            ctx.runner, ctx.issue_id, ctx.worklog_dir,
        )
        if _lifecycle_state_matches(expected_status, expected_stage, actual):
            return True
        if attempt < _STATUS_SETTLE_MAX_REAPPLIES:
            print(
                f"Warning: restore of {ctx.issue_id} to "
                f"({expected_status}/{expected_stage}) was clobbered after a "
                f"verified write (readback: {actual!r}); re-applying once "
                "(concurrent wl sync).",
                file=sys.stderr,
            )
            try:
                _run_wl(ctx.runner, cmd, worklog_dir=ctx.worklog_dir)
            except RuntimeError as exc:
                print(
                    f"Warning: re-apply of the restore for {ctx.issue_id} "
                    f"failed: {exc}",
                    file=sys.stderr,
                )
    return False


def _restore_pre_audit_state_on_failure(ctx: _AuditContext) -> int:
    """Verified restore of the captured pre-audit state after a failed
    terminal transition (WL-0MSWFRM800073Y81, SA-0MW7Z77KI005MK0B).

    After a verification failure the item's state is uncertain (partial
    application, silently-swallowed update, a wl error, or a concurrent
    ``wl sync`` lost update). Restoring the captured pre-audit status/stage —
    itself verified through a readback with bounded retries and a settle
    re-check — keeps the item observable and consistent. Falls back to
    ``open``/``plan_complete`` only when the pre-audit state could not be
    captured.

    If the captured (status, stage) pair is invalid (e.g. ``blocked`` +
    ``in_review``), ``_coerce_valid_status_stage`` keeps the status but
    coerces the stage to a valid default, so the restore never fails due to
    an incompatible combination.

    Returns 0 only when the restore was applied AND verified; non-zero when
    the restore could not be verified, so the caller can exit non-zero rather
    than report a silent success.
    """
    safe_status, safe_stage = _coerce_valid_status_stage(
        ctx.original_status, ctx.original_stage,
    )
    if _verified_lifecycle_update(ctx, safe_status, safe_stage, cas=True):
        print(
            f"Restored {ctx.issue_id} to pre-audit state "
            f"({safe_status}/{safe_stage}).",
            file=sys.stderr,
        )
        return 0
    actual = _read_item_lifecycle_state(ctx.runner, ctx.issue_id, ctx.worklog_dir)
    print(
        f"Error: restore of {ctx.issue_id} to pre-audit state "
        f"({safe_status}/{safe_stage}) could not be verified "
        f"(readback: {actual!r}). Recover manually with "
        f"`wl update {ctx.issue_id} --status {safe_status} "
        f"--stage {safe_stage}`.",
        file=sys.stderr,
    )
    return 1


def _is_terminal_lifecycle(status, stage) -> bool:
    """Whether a work item is already terminal.

    Terminal means ``stage == "done"`` or ``status == "deleted"`` — the two
    states in which a descendant must never be re-marked, re-commented, or
    resurrected by the audit cascade (SA-0MUR7Y3BJ004FGPP AC2).
    """
    return str(stage or "") == "done" or str(status or "") == "deleted"


def _iter_descendants_with_state(runner: Runner, root_id: str,
                                worklog_dir: str | None):
    """Yield ``(id, status, stage)`` for the full recursive subtree of *root_id*.

    Depth-first over ``wl show <id> --children --json``, cycle-safe via a
    visited set and excluding the root. A failure to resolve one node's
    children is logged and skipped (non-fatal) so a single wl hiccup never
    aborts the cascade. Reuses the children payload's own status/stage so no
    extra per-descendant ``wl show`` is required.
    """
    visited = {root_id}
    stack = [root_id]
    while stack:
        current = stack.pop()
        try:
            data = _run_wl(
                runner,
                ["wl", "show", current, "--children", "--json"],
                worklog_dir=worklog_dir,
            )
        except RuntimeError as exc:
            print(
                f"Warning: descendant cascade could not resolve children of "
                f"{current}: {exc}",
                file=sys.stderr,
            )
            continue
        for child in data.get("children") or []:
            if not isinstance(child, dict):
                continue
            child_id = child.get("id")
            if not child_id or child_id in visited:
                continue
            visited.add(child_id)
            yield child_id, child.get("status"), child.get("stage")
            stack.append(child_id)


def _cascade_descendants_terminal(
    parent_id: str,
    audit_timestamp: str,
    runner: Runner,
    worklog_dir: str | None = None,
    persist: bool = True,
) -> int:
    """Terminalise every descendant of an audit-approved parent.

    Authorised ONLY by a passing parent audit verdict (the caller invokes it
    exclusively from the verified ``ctx.audit_verdict == "yes"`` success path
    in :func:`_apply_terminal_lifecycle`) — never by status/stage alone.
    Setting every descendant to ``status=completed, stage=done`` with an
    explanatory comment means an audit-approved parent can be closed without
    a force-close sweep.

    Safety properties (SA-0MUR7Y3BJ004FGPP AC1-AC3/AC5):

    - Idempotent: already-terminal (``stage == "done"``) and ``deleted``
      descendants are skipped — no update, no comment, nothing resurrected.
    - Dry-run safe: ``persist=False`` suppresses the cascade entirely.
    - Non-fatal: a per-child ``wl`` failure is logged loudly and does not
      abort the audit; the next passing audit completes the cascade.
    - Releases the descendant's scheduling hold: the terminalise write also
      clears the ``assignee`` (SA-0MW0F91KN004J06U), so a cascaded child is
      never left on a lingering claim.

    Args:
        parent_id: The audited parent whose subtree is being terminalised.
        audit_timestamp: ISO-8601 timestamp of the authorising audit,
            embedded in each cascade comment.
        runner: Injectable ``wl`` runner.
        worklog_dir: Explicit worklog directory override.
        persist: ``False`` under ``--do-not-persist`` (dry-run).

    Returns:
        The number of descendants actually cascaded.
    """
    if not persist:
        print(
            f"Dry-run: skipping descendant cascade for {parent_id}.",
            file=sys.stderr,
        )
        return 0

    cascaded = 0
    for child_id, status, stage in _iter_descendants_with_state(
        runner, parent_id, worklog_dir
    ):
        if _is_terminal_lifecycle(status, stage):
            continue
        try:
            # Terminal outcome for the descendant: release its scheduling hold in
            # the same write (assignee-hold convention, shared with the
            # executor's other terminal writes).
            _run_wl(
                runner,
                ["wl", "update", child_id, "--status", "completed",
                 "--stage", "done", "--assignee", "", "--json"],
                worklog_dir=worklog_dir,
            )
        except RuntimeError as exc:
            print(
                f"Warning: cascade failed to terminalise {child_id} "
                f"(descendant of {parent_id}): {exc}",
                file=sys.stderr,
            )
            continue
        comment = (
            f"Cascaded to completed/done by audit-approved parent {parent_id} "
            f"(audit {audit_timestamp}): the parent audit passed, so all its "
            f"descendants are considered complete."
        )
        try:
            _run_wl(
                runner,
                ["wl", "comment", "add", child_id, "--comment", comment,
                 "--author", "audit", "--json"],
                worklog_dir=worklog_dir,
            )
        except RuntimeError as exc:
            print(
                f"Warning: cascade comment failed for {child_id}: {exc}",
                file=sys.stderr,
            )
        cascaded += 1
    if cascaded:
        print(
            f"Cascade: terminalised {cascaded} descendant(s) of "
            f"audit-approved parent {parent_id}.",
            file=sys.stderr,
        )
    return cascaded


def _apply_terminal_lifecycle(ctx: _AuditContext) -> int:
    """Phase 6 — verdict-driven terminal status transition + debug-log cleanup.

    Always runs (cmd_issue's finally): the item is never left in_progress.
    Restores the pre-audit state on failure/fallback-tainted runs; advances
    to completed/in_review only on a genuine 'Ready to close: Yes' verdict.

    Returns 0 when the terminal transition was applied AND verified via a
    ``wl show`` readback, or non-zero when the transition could not be
    verified after retries (a silently-swallowed ``wl update`` must never
    pass silently — WL-0MSVVFBJ2003RRYK). The caller (cmd_issue) folds a
    non-zero result into its exit code so the failure is operator-visible.
    """
    # ------------------------------------------------------------------
    # Status lifecycle: verdict-driven terminal transition on exit.
    # Always runs because of try/finally — the item is never left
    # in_progress after the audit completes.
    #
    #   Ready to close: Yes → completed / in_review (stage kept 'done')
    #       — even when AC evidence was fallback-tainted (WL-0MSN7XAUS008WOPQ):
    #       a fallback (e.g. a read-only test skip) does not invalidate an
    #       explicit model 'Yes' verdict; the report is complete/persisted.
    #   Ready to close: No  → open / plan_complete (only when the "No" is
    #       a genuine explicit model verdict with parseable AC evidence)
    #   Failure / timeout / unparseable verdict (infrastructure failure) →
    #       restore the captured pre-audit status+stage (fall back to
    #       open/plan_complete only when the original is unknowable) +
    #       assignee cleared so the item stays observable for a re-audit.
    #       An in_review item that hit a model timeout stays in_review —
    #       only an explicit No verdict demotes an item to open.
    #   Infra-failure fallback "No" (SA-0MSG9SLGI002OF7V): a "No"
    #       verdict produced solely from AC verdicts degraded to partial
    #       by infrastructure failure (concurrency limit, provider error,
    #       unparseable output, Phase-2 timeout) is NOT an explicit model
    #       assessment — it takes the restore branch. The flag is set at
    #       every fallback site; an evidence-marker backstop defends
    #       against future fallback sites that forget to set it. The flag
    #       only forces restore for a "No" verdict — a completed "Yes"
    #       run advances regardless (WL-0MSN7XAUS008WOPQ). If a completed
    #       "Yes" run ever takes the restore path (script failure while
    #       the report still parsed a Yes verdict), a visible warning is
    #       printed — never a silent divergence.
    #
    # The transition is retried on transient wl failures so a single
    # hiccup never leaves the item stuck in_progress; after every attempt
    # the item state is VERIFIED via a ``wl show`` readback
    # (WL-0MSVVFBJ2003RRYK) — a wl update that exits 0 without applying
    # (silently swallowed) is never accepted. If retries are exhausted a
    # loud diagnostic is printed, the pre-audit state is best-effort
    # restored, and the run exits non-zero (never a silent success).
    # ------------------------------------------------------------------
    # Compute the intended terminal state first (no wl calls), so the
    # failure warning can tell the operator exactly what to apply.
    restore_cmd: list[str] | None = None
    # Expected terminal state after the transition, used by the post-update
    # readback verification (WL-0MSVVFBJ2003RRYK). Computed alongside
    # restore_cmd so a verification failure can report the exact expectation.
    expected_status: str | None = None
    expected_stage: str | None = None
    # Dry-run freshness refresh marker (SA-0MTJ0KO6L004GIZK): set only on a
    # genuine 'Ready to close: Yes' advance when --do-not-persist was given.
    # Applied after the transition is verified so the atomic
    # ``updatedAt = auditedAt`` write is the item's last timestamp change.
    dry_run_freshness_refresh = False
    # Conservative default: on any computation failure below, treat the
    # run as fallback-tainted so the debug log is retained for forensics.
    fallback_tainted = True
    # Set True ONLY in the verified 'Ready to close: Yes' advance branch
    # below. The descendant cascade is authorised by this flag alone — it
    # must never fire on the 'no'/restore/fallback branches
    # (SA-0MUR7Y3BJ004FGPP AC3; the SA-0MU2OY1N9000XL2H scope guard).
    cascade_authorised = False
    # Set True on branches that RESTORE the captured pre-audit state (the
    # failure/fallback-tainted and cascade-suppressed paths). Only restore
    # writes get the settle re-verification after a verified readback
    # (SA-0MW7Z77KI005MK0B); the happy-path 'Yes' advance makes no extra
    # read, so it never regresses audit duration.
    restore_write_expected = False
    # Set True on the same branches plus the deliberate explicit-'No'
    # demotion: those writes are CAS-guarded against the lifecycle observed
    # immediately before them and are skipped outright when the item already
    # carries the target state, so a restore never blind-overwrites a
    # concurrent writer and never re-writes a no-op (SA-0MWFMV31W00532T3 AC5).
    # The 'Yes' advance stays unguarded (AC6: no extra read on the happy path).
    cas_guard_expected = False
    try:
        # Infra-fallback provenance: a "No" derived from infrastructure-
        # failure fallbacks must restore, never demote. The flag does NOT
        # block a completed "Yes" advance (WL-0MSN7XAUS008WOPQ) — a
        # fallback on some AC evidence (e.g. a read-only test skip with a
        # variance note) leaves the overall 'Ready to close: Yes' verdict
        # trustworthy, so the item still moves to the review queue.
        fallback_tainted = _compute_fallback_tainted(ctx, ctx.audit_verdict)
        # Producer-review flag decision (SA-0MVR9B1UH002BUST). Reuse the
        # decision resolved before persistence when present, so the flag
        # write can never disagree with the persisted report's recorded
        # decision; recompute for callers that reach the lifecycle directly
        # (unit tests, early-abort paths).
        producer_review = ctx.producer_review or (
            _resolve_producer_review_decision(ctx, ctx.audit_verdict)
        )
        # Every terminal write below is a raw ``wl update`` — this phase does
        # not use ``StatusLifecycle`` — so the helper's release-by-default exit
        # hook cannot clear the audit claim. The ``--assignee ""`` on each
        # command is therefore required and must not be dropped as redundant
        # (assignee-hold convention; pinned by
        # ``tests/test_assignee_release_all_skills.py``).
        if (ctx.script_failure is not None or not ctx.audit_completed
                or ctx.audit_verdict is None
                or (ctx.audit_verdict == "no" and fallback_tainted)):
            # Infrastructure failure / unparseable verdict: restore the
            # pre-audit state captured on entry (status + stage). A
            # transient failure (model timeout, provider error, wl hiccup)
            # must never demote the item — an in_review item re-audited
            # during a timeout stays in_review for a re-run. Only an
            # explicit 'Ready to close: No' verdict moves an item to open
            # (SA-0MSF5PG1Y005P3AR). Falls back to open/plan_complete only
            # when the original state could not be determined (capture
            # failed / unknown). The assignee is cleared so the item stays
            # observable in the actionable queue for a re-audit.
            safe_status, safe_stage = _coerce_valid_status_stage(
                ctx.original_status, ctx.original_stage,
            )
            if ctx.audit_completed and ctx.audit_verdict == "yes":
                # Never silently diverge (WL-0MSN7XAUS008WOPQ AC4): a
                # completed run whose report parsed 'Ready to close: Yes'
                # is being restored (script failure during the run). The
                # persisted report claims closure-ready while the item
                # stays in its pre-audit state — surface that loudly so
                # the operator can review and advance manually if right.
                print(
                    f"Warning: audit for {ctx.issue_id} returned 'Ready to "
                    f"close: Yes' but the item was restored to its pre-audit "
                    f"state ({safe_status}/{safe_stage}) because of an "
                    "infrastructure failure during the run; review the "
                    "persisted report and advance the item manually if "
                    "appropriate.",
                    file=sys.stderr,
                )
            restore_cmd = [
                "wl", "update", ctx.issue_id,
                "--status", safe_status,
                "--stage", safe_stage,
                "--assignee", "",
                "--json",
            ]
            expected_status, expected_stage = safe_status, safe_stage
            restore_write_expected = True
            cas_guard_expected = True
        elif ctx.audit_verdict == "yes":
            # Advance to the review queue. Keep a terminal 'done' stage.
            # Restored flag semantics (WL-0MVAMS4RO000H3B0 F6 / Q2=C): the
            # flag is written ONLY when the audit failed for any reason or
            # the audited content/code changed since the last producer
            # review (SA-0MWJ8WGQD0073MG1 AC1/AC3). A top-level item is
            # therefore flagged `--needs-producer-review yes` so the release
            # gate blocks it until the producer explicitly reviews it —
            # EXCEPT when the producer already reviewed this exact content
            # (AC1: a prior passing audit with an unchanged v2 content
            # fingerprint), or when this run is a ship-triggered
            # verification of unchanged/never-reviewed work (the marker
            # boundary — a change signal falls through and still flags). In
            # those cases the stored `false` is preserved and nothing is
            # written. Child items are covered by their parent's review, so
            # they are NOT flagged — the flag would flood the producer queue
            # with redundant approvals (SA-0MSSVKYEW008PJ9H). In all cases
            # the audit agent's own assignee claim is CLEARED (status-neutral
            # claim, WL-0MV85WCJJ0087VMP / WL-0MV7W77AY005MGBL fix). Flags
            # are inserted before the trailing --json (file convention:
            # --json last).
            # This is the sole authorisation for the descendant cascade
            # below — a passing verdict, not status/stage (AC3).
            cascade_authorised = True
            cmd = ["wl", "update", ctx.issue_id]
            if ctx.original_stage == "done":
                cmd += ["--status", "completed"]
            else:
                cmd += ["--status", "completed", "--stage", "in_review"]
            cmd += ["--assignee", ""]
            if (not ctx.wi or not ctx.wi.get("parentId")) and (
                producer_review["action"] == PRODUCER_REVIEW_REQUIRED
            ):
                # Only a genuine producer decision enters the queue. A
                # preserved review (AC1) and a pass whose only findings are
                # already tracked/accepted candidate false positives
                # (SA-0MVZNECSD005XB42 AC2) leave the stored flag untouched.
                # The runner never clears the flag — it only writes "yes"
                # or nothing.
                cmd += ["--needs-producer-review", "yes"]
            cmd.append("--json")
            restore_cmd = cmd
            # Stage is kept as the pre-existing 'done' when the item already
            # sits in a terminal done stage; otherwise the review queue.
            expected_status, expected_stage = "completed", (
                "done" if ctx.original_stage == "done" else "in_review"
            )
            # Dry-run (--do-not-persist) does not store the full report, but
            # a passing verdict must still refresh the audit freshness signal
            # (SA-0MTJ0KO6L004GIZK). Apply it after the verified transition.
            dry_run_freshness_refresh = not ctx.persist
        else:  # ctx.audit_verdict == "no"
            # Return to the actionable queue at a fixed pre-review stage.
            # Cascade-audit suppression (SA-0MUJAPC680078396 AC2): when this
            # audit was auto-triggered by a parent's ``--audit-children``
            # cascade AND the item was already ``in_review`` or ``done``
            # before this run, suppress the demotion — a parent-triggered
            # re-audit must never silently push completed/in-review work
            # back into the actionable queue.
            _cascade_suppress_demotion = (
                _is_cascade_audit()
                and ctx.original_stage in ("in_review", "done")
            )
            if _cascade_suppress_demotion:
                # Restore the original stage instead of demoting.
                safe_status, safe_stage = _coerce_valid_status_stage(
                    ctx.original_status, ctx.original_stage,
                )
                restore_cmd = [
                    "wl", "update", ctx.issue_id,
                    "--status", safe_status,
                    "--stage", safe_stage,
                    "--assignee", "",
                    "--json",
                ]
                expected_status, expected_stage = safe_status, safe_stage
                restore_write_expected = True
                cas_guard_expected = True
                print(
                    f"Cascade-audit: suppressed demotion for {ctx.issue_id} "
                    f"(was {ctx.original_stage}; verdict 'No' is from "
                    "a parent-triggered re-audit, not an independent review).",
                    file=sys.stderr,
                )
            else:
                restore_cmd = [
                    "wl", "update", ctx.issue_id,
                    "--status", "open", "--stage", "plan_complete",
                    "--assignee", "", "--json",
                ]
                expected_status, expected_stage = "open", "plan_complete"
                cas_guard_expected = True
                # A failing audit flags the producer queue
                # (SA-0MVR9B1UH002BUST AC3): every independent top-level
                # 'No' — merge-gate-blocked or ordinary — surfaces the item,
                # never clears an existing review, and a ship-triggered 'No'
                # flags exactly the same way (the marker never swallows the
                # failure signal, SA-0MWJ8WGQD0073MG1 AC2). The
                # cascade-suppressed 'No' (handled above) and child items
                # stay untouched (producer Q2 / AC6). The decision drives the
                # write so the persisted report and the flag never disagree.
                if producer_review["action"] == PRODUCER_REVIEW_REQUIRED:
                    restore_cmd = [
                        "wl", "update", ctx.issue_id,
                        "--status", "open", "--stage", "plan_complete",
                        "--assignee", "",
                        "--needs-producer-review", "yes", "--json",
                    ]
    except RuntimeError as exc:  # pragma: no cover -- computation makes no wl calls
        print(
            f"Error: could not compute terminal status for {ctx.issue_id}: {exc}; "
            "the item's lifecycle is unresolved and was NOT applied.",
            file=sys.stderr,
        )
        return 1

    # ------------------------------------------------------------------
    # Debug-log lifecycle: a successful audit run removes its debug file
    # (including explicit --debug-log runs); failed or fallback-tainted
    # runs retain full-content files for forensics (SA-0MSBSOAEM0078LAO
    # AC3). A parse-failure/provider-error fallback keeps the file even
    # though the run completed, because the raw output is the only
    # forensic record of the failed evaluation.
    # ------------------------------------------------------------------
    if ctx.audit_completed and ctx.script_failure is None and not fallback_tainted:
        _remove_debug_log(
            ctx.debug_log, ctx.issue_id, project_root=ctx.per_audit_root,
        )

    if restore_cmd is None:
        # Defensive: every branch above assigns restore_cmd; a future edit
        # that adds a branch without one must never silently skip the
        # lifecycle.
        print(
            f"Error: no terminal transition was computed for {ctx.issue_id}; "
            "the item's lifecycle is unresolved and was NOT applied.",
            file=sys.stderr,
        )
        return 1

    # Apply the terminal transition and VERIFY it actually applied via a
    # ``wl show`` readback (WL-0MSVVFBJ2003RRYK). A ``wl update`` that exits
    # 0 without changing the item (silently swallowed) must never pass
    # silently: transient wl failures AND verification mismatches are
    # retried, then surfaced loudly with a non-zero exit. The update is
    # idempotent, so retrying after a partially-applied update is harmless.
    # The CAS-guarded command is rebuilt from *base_restore_cmd* on every
    # attempt (re-guarding an already-guarded command would duplicate the CAS
    # flags and make the write invalid); the guarded form that landed is kept
    # for the settle re-apply.
    base_restore_cmd = restore_cmd
    last_error: Exception | None = None
    for attempt in range(_STATUS_RESTORE_MAX_ATTEMPTS):
        try:
            if cas_guard_expected:
                guarded, redundant = _guard_restore_cmd(
                    ctx, base_restore_cmd, expected_status, expected_stage,
                )
                if redundant:
                    # Already in the target state and no claim to release:
                    # the write would change nothing (AC5).
                    last_error = None
                    break
                restore_cmd = guarded if guarded is not None else base_restore_cmd
            _run_wl(ctx.runner, restore_cmd, worklog_dir=ctx.worklog_dir)
            actual = _read_item_lifecycle_state(
                ctx.runner, ctx.issue_id, ctx.worklog_dir
            )
            if _lifecycle_state_matches(expected_status, expected_stage, actual):
                last_error = None
                break
            last_error = RuntimeError(
                f"terminal transition not applied: expected "
                f"status={expected_status!r} stage={expected_stage!r}, "
                f"readback status={actual[0] if actual else None!r} "
                f"stage={actual[1] if actual else None!r}"
            )
        except RuntimeError as exc:
            last_error = exc
        if attempt < _STATUS_RESTORE_MAX_ATTEMPTS - 1:
            time.sleep(_STATUS_RESTORE_RETRY_DELAY_S * (attempt + 1))

    # Settle re-verification (SA-0MW7Z77KI005MK0B): a concurrent ``wl sync``
    # is last-writer-wins on a stale snapshot and can overwrite a restore
    # AFTER its immediate readback confirmed it, leaving the item at a stale
    # open/plan_complete. Restore writes are re-read after a bounded settle
    # interval and re-applied once if clobbered. The happy-path 'Yes' advance
    # and the deliberate explicit-'No' demotion skip this (no extra read).
    if last_error is None and restore_write_expected:
        if not _settle_verify_lifecycle(
            ctx, restore_cmd, expected_status, expected_stage,
        ):
            actual = _read_item_lifecycle_state(
                ctx.runner, ctx.issue_id, ctx.worklog_dir,
            )
            last_error = RuntimeError(
                "restore was clobbered after a verified write and could not "
                f"be re-established: expected status={expected_status!r} "
                f"stage={expected_stage!r}, readback "
                f"status={actual[0] if actual else None!r} "
                f"stage={actual[1] if actual else None!r}"
            )

    if last_error is not None:
        # Never a silent success: surface the failure loudly, restore the
        # captured pre-audit state (best-effort, itself verified), and exit
        # non-zero so the caller knows the item's lifecycle is unresolved.
        print(
            f"Error: Failed to apply terminal status transition for "
            f"{ctx.issue_id} after {_STATUS_RESTORE_MAX_ATTEMPTS} attempt(s): "
            f"{last_error}. The item's lifecycle is unresolved — check its "
            f"state with `wl show {ctx.issue_id}` and recover manually if "
            f"needed.",
            file=sys.stderr,
        )
        _restore_pre_audit_state_on_failure(ctx)
        return 1

    # Verdict-authorised descendant cascade (SA-0MUR7Y3BJ004FGPP): a passing
    # parent audit terminalises its whole subtree so the parent can be closed
    # without a force-close sweep. Runs ONLY on the verified 'yes' advance
    # (cascade_authorised), never on the 'no'/restore/fallback branches, and
    # is suppressed under --do-not-persist (checked here and inside the
    # helper). A cascade failure never fails the audit (per-child try/except
    # inside the helper). The scope guard (SA-0MU2OY1N9000XL2H) is unaffected:
    # a non-passing parent never reaches this point, so it still refuses to
    # close over non-terminal descendants.
    if cascade_authorised and ctx.persist:
        try:
            _cascade_descendants_terminal(
                ctx.issue_id,
                datetime.now(UTC).isoformat(),
                runner=ctx.runner,
                worklog_dir=ctx.worklog_dir,
                persist=ctx.persist,
            )
        except Exception as exc:  # noqa: BLE001 -- cascade must never abort the audit
            print(
                f"Warning: descendant cascade for {ctx.issue_id} failed: {exc}",
                file=sys.stderr,
            )

    # Dry-run freshness refresh (SA-0MTJ0KO6L004GIZK): as the LAST write of a
    # passing --do-not-persist run, refresh ``auditedAt``/``auditResult`` via
    # the atomic ``wl audit-set`` path (``updatedAt = auditedAt``) WITHOUT
    # storing the full ``rawOutput`` markdown. Placed after the terminal
    # transition so ``auditedAt == updatedAt`` holds and Herdr/downtime stop
    # re-queuing the item as a stale-audit candidate. A non-Yes verdict never
    # reaches here (fail-closed: a failed dry-run must not clear staleness).
    if dry_run_freshness_refresh:
        # AC5 (SA-0MW2J7NGP006CIEG): a dry-run must never re-publish "fresh"
        # for a run with outstanding in-main-slot child screens. The
        # child-audit execution gate already forces ``Ready to close: No``
        # while any screen is pending (so this branch should be unreachable);
        # this guard is defence in depth and keeps the invariant if that gate
        # ever regresses. Deliberately broader than the report gate: EVERY
        # child carrying the unserviced in-main-slot marker blocks the
        # refresh, including ones the report classifies as unserviced.
        outstanding_screens = _pending_main_slot_child_ids(ctx.child_results)
        if outstanding_screens:
            print(
                f"Error: refusing to refresh audit freshness for "
                f"{ctx.issue_id}: {len(outstanding_screens)} child screen(s) "
                "still pending main-slot review ("
                + ", ".join(outstanding_screens)
                + "). A report with outstanding child screens is not a "
                "final verdict, so a dry run may not mark it fresh.",
                file=sys.stderr,
            )
            return 1
        # The refreshed fingerprint is the persist-time recomputed value
        # (set by ``_phase_report`` immediately before persistence — after
        # any AC-status reconciliation writes, SA-0MX1UQUII001SXTX AC1), so
        # the digest stored by ``wl audit-set`` matches the table a later
        # freshness check re-reads, never the Phase 1 capture.
        fresh_rc = persist_audit_freshness(
            ctx.issue_id,
            runner=ctx.runner,
            worklog_dir=ctx.worklog_dir,
            fingerprint=ctx.content_fingerprint,
        )
        if fresh_rc != 0:
            print(
                f"Error: Failed to refresh audit freshness for {ctx.issue_id} "
                f"after a passing dry-run (exit code {fresh_rc}); the full "
                "report was not stored and the item may still appear stale.",
                file=sys.stderr,
            )
            return fresh_rc
        print(
            f"Dry-run audit for {ctx.issue_id}: freshness timestamp "
            "refreshed (full report not stored).",
            file=sys.stderr,
        )
    return 0


def _resolve_max_host_audits() -> int:
    """Resolve the host-wide concurrent ``issue`` ceiling (F5).

    Precedence: ``AUDIT_MAX_HOST_AUDITS`` env var > default 6. Values below 1
    are clamped to 1; an invalid value is ignored with a warning so a
    misconfigured environment cannot break the audit. Default raised from 3 to
    6 (SA-0MUSZJRB9006ZCHE): the F7 harness showed the previous cap was the
    binding constraint on concurrent audits, and 6 (2x the 3-slot local LLM
    proxy pool) drains bursts with a batch-attributable load delta <= 1.63 and
    no swap growth on the 16-core host.
    """
    env_value = os.environ.get(AUDIT_MAX_HOST_AUDITS_ENV)
    if env_value:
        try:
            return max(1, int(env_value))
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_MAX_HOST_AUDITS_ENV} value "
                f"{env_value!r}; using default {AUDIT_MAX_HOST_AUDITS_DEFAULT}",
                file=sys.stderr,
            )
    return AUDIT_MAX_HOST_AUDITS_DEFAULT


def _resolve_host_lock_timeout() -> float:
    """Resolve the bounded wait for a host-wide audit ingress slot (F5)."""
    env_value = os.environ.get(AUDIT_HOST_LOCK_TIMEOUT_ENV)
    if env_value:
        try:
            return max(0.0, float(env_value))
        except ValueError:
            print(
                f"Warning: invalid {AUDIT_HOST_LOCK_TIMEOUT_ENV} value "
                f"{env_value!r}; using default {AUDIT_HOST_LOCK_TIMEOUT_DEFAULT}",
                file=sys.stderr,
            )
    return AUDIT_HOST_LOCK_TIMEOUT_DEFAULT


def _acquire_host_audit_slot() -> Semaphore:
    """Acquire the process-wide host-wide audit ingress slot (F5).

    Re-entrant within the process: a nested ``cmd_issue`` (batch drain, child
    audit) returns the already-held slot instead of deadlocking on it. Raises
    ``TimeoutError`` when the host ceiling is saturated and the bounded wait
    elapses.
    """
    global _HOST_AUDIT_SLOT
    if _HOST_AUDIT_SLOT is not None:
        return _HOST_AUDIT_SLOT
    sem = Semaphore(
        AUDIT_HOST_SEMAPHORE_NAME,
        max_workers=_resolve_max_host_audits(),
        timeout=_resolve_host_lock_timeout(),
    )
    sem.acquire()
    _HOST_AUDIT_SLOT = sem
    return sem


def _release_host_audit_slot() -> None:
    """Release the process-wide host-wide audit ingress slot (idempotent)."""
    global _HOST_AUDIT_SLOT
    if _HOST_AUDIT_SLOT is None:
        return
    try:
        _HOST_AUDIT_SLOT.release()
    finally:
        _HOST_AUDIT_SLOT = None


def _find_orphaned_audit_processes(proc_root: str = "/proc") -> list[dict]:
    """Return ``audit_runner.py issue`` processes orphaned to PID 1 (F5).

    An orphan (``PPID 1``) audit is one whose launcher has exited and which
    can no longer be reaped/attributed — the failure mode behind the
    2026-09-26 fan-out. Read-only: scans ``proc_root`` for ``cmdline`` files
    containing ``audit_runner.py`` and ``issue`` and reports those whose
    ``stat`` PPID is 1. Returns a list of ``{pid, ppid, cmdline}`` dicts;
    never raises (a missing/short-lived entry is skipped).
    """
    orphans: list[dict] = []
    root = Path(proc_root)
    if not root.is_dir():
        return orphans
    for entry in root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
            # Format: pid (comm) state ppid ...  — comm may contain spaces.
            rparen = stat.rfind(")")
            ppid = int(stat[rparen + 2:].split()[1])
            if ppid != 1:
                continue
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode(
                "utf-8", errors="replace"
            )
        except (OSError, ValueError, IndexError):
            continue
        if "audit_runner.py" in cmdline and "issue" in cmdline:
            orphans.append({"pid": int(entry.name), "ppid": ppid, "cmdline": cmdline.strip()})
    return orphans


def _warn_on_orphaned_audits() -> list[dict]:
    """Log a warning when orphaned audit processes are detected (F5)."""
    orphans = _find_orphaned_audit_processes()
    if orphans:
        pids = ", ".join(str(o["pid"]) for o in orphans)
        print(
            f"Warning: detected {len(orphans)} orphaned audit process(es) "
            f"(PPID 1): {pids}. These may each be running the test suite; "
            "investigate and reap them.",
            file=sys.stderr,
        )
    return orphans


def cmd_issue(issue_id: str, persist: bool = True,
              timeout: int | None = None,
              parent_timeout: int | None = None,
              pi_bin: str = "pi", model: str | None = None,
              phase1_model: str | None = None,
              model_source: str = DEFAULT_MODEL_SOURCE,
              runner: Runner | None = None, json_mode: bool = False,
              debug_log: str | None = None,
              force: bool = False,
              worklog_dir: str | None = None,
              batch_phase2: bool = False,
              green_run: str | None = None,
              audit_children: bool = False,
              max_child_audits: int | None = None,
              run_tests: bool = False,
              no_execute: bool = False,
              max_citations_per_ac: int | None = None,
              checkpoint_dir: str | None = None,
              no_checkpoint: bool = False,
              child_in_main_slot: bool | None = None,
              batch_drain: bool | None = None,
              strict: bool | None = None,
              ship_triggered: bool = False,
              code_root: str | None = None) -> int:
    """Audit a single work item.

    *batch_drain* (SA-0MWY4MA1G0079P5S) controls the post-audit batch
    drain. It is OPT-IN: the default (``None``) audits only this item (and
    its children) and stops, leaving the shared queue untouched. Only an
    explicit ``True`` (``--batch-drain``) requests the drain, which then
    runs only if it is not hard-disabled via ``AUDIT_BATCH_DRAIN=0``;
    ``False`` (``--no-batch-drain``) keeps the drain off and nested drained
    audits pass ``False`` so the drain never recurses. (The env var is
    never a trigger — any value other than ``0`` still cannot enable a
    drain on its own.) An explicit drain is also **scoped**: only entries
    stamped with this item's owning project root are dequeued — foreign and
    rootless legacy entries stay queued (reported as ``skipped_foreign`` /
    ``skipped_unattributed``), so a single-item audit never processes
    another project's backlog (SA-0MWY4MDMY004DPMT).

    *child_in_main_slot* (SA-0MT2XRGEU0009QRE) is the config gate between
    the two child-audit execution modes: ``True`` (default → in-main-slot
    mode) runs child Phase-1 AC-review screens and Phase-2 child deep
    analysis in the main LLM slot — no new ``pi`` subprocess session per
    child, with a ``/compact`` instruction after each child audit;
    ``False`` uses the unchanged separate-process path (a ``pi`` subprocess
    per child). Resolution precedence: explicit value (CLI flag, flag wins)
    > ``AUDIT_CHILD_IN_MAIN_SLOT`` env var > ``True`` (default).

    *ship_triggered* (``--ship-triggered``, OFF by default) marks this run
    as a ship-automated release-gate verification re-audit (SA-0MW92TODX00064XQ):
    the producer-review flag is never written — a top-level 'Yes' or 'No'
    verdict resolves ``untouched`` and leaves ``needsProducerReview`` as it
    was (neither set nor cleared). All other lifecycle behaviour (the 'Yes'
    advance / 'No' demotion, the persisted report) is unchanged. Only
    ship-automated invocations set it; operator-invoked audits stay
    marker-free and keep independent flagging.

    *code_root* (``--code-root``/``AUDIT_CODE_ROOT``, LP-0MVZ6R5H8007NYLR)
    is an explicit code-repository root for the git-derived audit content
    (merge gate, file-scope manifest, changed files, green-run evidence,
    code-quality scope, Phase 2 cwd). It selects a read-only scope only — the
    runner never fetches/checks out/mutates that repository — and it never
    affects ``wl`` routing: ``worklog_dir`` (and the prefix-to-sibling
    resolution) keeps governing every worklog read/write, so a cross-repo
    item (worklog in project A, code in project B) is auditable in one
    command. A non-git or non-existent value is a hard error (non-zero exit,
    no model call) before any Phase 1 work.

    The resolved model name and source are included as a metadata line
    in the audit report output (issue-level and child reports).

    Model selection uses a single hardcoded default (``DEFAULT_MODEL``); the
    legacy config-file system that once supplied per-phase overrides was
    removed. An explicit *model* may still be passed by direct callers.

    Phase 1 (parent + child AC screening) runs on *phase1_model* when
    supplied, otherwise the resolved model; Phase 2 deep analysis keeps the
    resolved model.

    When *force* is ``True``, the freshness gate is bypassed and a full
    audit pipeline is always run, even if a recent audit already exists.
    Any existing phase checkpoint is cleared so the forced run starts fresh
    (SA-0MT6EZUS9004FJ9T).

    *checkpoint_dir* (``--checkpoint-dir`` / ``AUDIT_CHECKPOINT_DIR``)
    selects the directory for phase checkpoints, and *no_checkpoint*
    (``--no-checkpoint``) disables checkpointing entirely. Checkpointing is
    best-effort and OFF for ``audit project`` runs; see
    ``_open_checkpoint_store``.

    *audit_children* enables the recursive child-audit cascade: when a child
    has no fresh audit, the runner auto-triggers a full child audit instead
    of leaving the child not-ready (SA-0MSKB6V5Q007YDHE). The cascade is
    OPT-IN — the default is no cascade. Children with unchanged content are
    skipped via the Feature 1 content-based freshness gate rather than
    re-audited.

    *max_child_audits* bounds the number of child audits a single run may
    auto-trigger (default: ``AUDIT_MAX_CHILD_AUDITS`` env or
    ``_DEFAULT_MAX_CHILD_AUDITS``).

    *max_citations_per_ac* bounds the file:line evidence citations per AC in
    the Phase 2 deep prompts (default: resolved via
    ``_resolve_max_citations_per_ac`` — ``--max-citations-per-ac`` CLI flag
    > ``audit.max_citations_per_ac`` CWD config key > 5). Prompt-level only
    (LP-0MSQ32WM5000NCB7).

    *worklog_dir* is an explicit ``--worklog-dir`` value that overrides
    auto-resolution for every wl call made by this run (see
    ``_resolve_worklog_flags``).

    *green_run* is the operator-attested green test run value (an exact
    commit sha or the alias ``HEAD``; resolution precedence flag > env
    ``AUDIT_GREEN_RUN`` > unset). When the value matches the audited HEAD,
    the GREEN-RUN attestation block is injected into the Phase 1 parent
    prompt and all Phase 2 prompts, and the attested sha is recorded in the
    persisted report. A mismatched or unverifiable value prints a clear
    error and the run proceeds WITHOUT the attestation (execution-dependent
    ACs stay partial) — never silently accepted.

    When no operator attestation is present, the runner attempts the
    automatic full-suite verification path (SA-0MSIU5HFI0024D7W): a green
    full-suite run is looked up READ-ONLY in the per-repo test cache
    (``query_cached`` — never executes) and, if found at the audited git
    state within the cache TTL, an AUTO-VERIFIED block is injected and the
    sha recorded as ``Automatic green run evidence``. Any miss, non-zero
    run, or cache error yields no evidence (fail-closed); the operator path
    takes precedence when both are available.

    *run_tests* (``--run-tests``, OFF by default) extends the automatic path
    (SA-0MSJELSWS002UF60): when no operator attestation exists AND the
    read-only cache holds no green full-suite run at the audited state, the
    runner invokes the test skill (``run_tests.py`` machinery) to EXECUTE
    the full project test suite in quiet mode, triage failures per the test
    skill, and refresh the per-repo cache. When the executed run is green, a
    TEST-SKILL RUN block is injected (the model MAY mark execution-dependent
    criteria met) and the sha recorded as ``Test skill run evidence``. This
    is an explicit, operator-authorized deviation from the audit's read-only
    mandate — environments that forbid test execution during audits simply
    omit the flag and behavior is unchanged (execution-dependent ACs stay
    partial with the operator instruction). A non-green executed run yields
    no evidence (fail-closed).

    For each active child (not completed/done), the child's persisted audit
    verdict is checked via ``wl audit-show``. If no audit exists or the audit
    is stale, an audit is auto-triggered for that child (via the same audit
    runner mechanism) and the resulting verdict is evaluated. A child whose
    audit says "Ready to close: No" prevents the parent from being ready to
    close. This check is performed before Phase 1 screening so that Phase 1
    can block on children not individually ready.

    Default orchestration is parent-first (SA-0MSKB6VJA005N43F): the parent
    is fully audited first (Phase 1 parent ACs + Phase 2 deep analysis) with
    no child screening; then the parent verdict drives the child pass-through
    (all children inherit passed when the parent has no gaps; only gap-mapped
    children are audited when it does). ``--audit-children`` forces the full
    per-child flow described above (explicit override).
    """

    # Start a fresh per-run reliability counter set (R7 AC1).
    _rel_reset()

    ctx = _AuditContext(
        issue_id=issue_id, persist=persist, timeout=timeout,
        parent_timeout=parent_timeout, pi_bin=pi_bin, model=model,
        phase1_model=phase1_model,
        model_source=model_source, runner=runner or _default_runner,
        json_mode=json_mode, debug_log=debug_log, force=force,
        worklog_dir=worklog_dir, batch_phase2=batch_phase2,
        child_in_main_slot=_resolve_child_in_main_slot(child_in_main_slot),
        green_run=green_run, audit_children=audit_children,
        max_child_audits=max_child_audits, run_tests=run_tests,
        no_execute=no_execute,
        strict=_resolve_strict_mode(strict)[0],
        strict_source=_resolve_strict_mode(strict)[1],
        max_citations_per_ac=max_citations_per_ac,
        explicit_checkpoint_dir=checkpoint_dir,
        no_checkpoint=no_checkpoint,
        ship_triggered=ship_triggered,
    )
    rc = _phase_gate(ctx, code_root=code_root)
    if rc is not None:
        return rc

    try:
        # SA-0MW7Z77KI005MK0B F2 AC4: the in_progress claim (with its abort
        # state file and signal handlers) moves INSIDE the guarded region so
        # an exception raised immediately after it — audit-lease acquisition,
        # checkpoint-store open, or an interrupt — still runs the terminal
        # lifecycle and restores the captured pre-audit state. The gate's own
        # early-return paths (freshness skip, pre-flight refusal) already
        # returned above, so they never claim.
        _claim_audit_lifecycle(ctx)

        # Cross-host audit lease (LP-0MW96A9GW009KVF7, parent AC1/AC2): acquire
        # the proxy's audit-tier lease for the lifetime of this run. Fail-open —
        # a missing lease (proxy down / saturated after bounded retries) proceeds
        # under legacy per-host guards, never blocks the audit.
        audit_lease_begin(issue_id)

        ctx.checkpoint = _open_checkpoint_store(ctx, checkpoint_dir, no_checkpoint)

        # The fetch phase (SA-0MT456M27001LRTL) runs the Phase 1 merge gate
        # at its very start (before the code-quality scan, children-stage
        # check, or surface AC assessment): the item's work must be merged
        # into the owning repo's dev, and is integrated when missing. A
        # blocked gate (integration failed) emits a fail-closed report here
        # ("Ready to close: No" + ``needsProducerReview``) — the pipeline
        # never proceeds past Phase 1 with unmerged work (AC3).
        rc = _phase_fetch_and_cq(ctx)
        if rc is not None:
            pass
        elif ctx.merge_gate_stale:
            # Stale audit base (SA-0MT9EK1UU000DT1R): the item's work is on
            # origin/dev but the local checkout the audit resolves its git
            # scope against does NOT contain the delivered commits. Phase 1/2
            # would run against a tree MISSING the fix and produce misleading
            # 'unmet'/'partial' verdicts. Abort loudly with remediation; the
            # finally block restores the pre-audit lifecycle — no demotion,
            # because the ITEM is fine; the checkout is stale.
            if ctx.json_mode:
                print(json.dumps({
                    "stale_audit_base": {
                        "merged": True,
                        "reason": ctx.merge_gate_stale_reason,
                        "remediation": (
                            "run `git fetch origin && git pull origin dev` "
                            "in the owning project's main checkout, or "
                            "launch the audit from a checkout containing "
                            "the delivered commit(s), then re-run"
                        ),
                    }
                }, indent=2))
            else:
                print(
                    f"Error: audit base is STALE for {ctx.issue_id}.",
                    file=sys.stderr,
                )
                print(ctx.merge_gate_stale_reason, file=sys.stderr)
                print(
                    "Remediation: run `git fetch origin && git pull origin "
                    "dev` in the owning project's main checkout, or launch "
                    "the audit from a checkout containing the delivered "
                    "commit(s), then re-run.",
                    file=sys.stderr,
                )
            rc = 1
        elif ctx.merge_gate_blocker:
            # Integration failed: fail the audit closed (AC3). No further
            # Phase 1 screening and no Phase 2 — any assessment would be
            # misleading with the work unmerged.
            ctx.audit_verdict = "no"
            ctx.audit_completed = True
            # Resolve the producer-review decision before persisting so the
            # fail-closed report records why the flag was (or was not) set
            # (SA-0MVR9B1UH002BUST AC3/AC4).
            ctx.producer_review = _resolve_producer_review_decision(ctx, "no")
            fail_report = _append_producer_review_metadata(
                _build_merge_gate_failure_report(ctx), ctx.producer_review,
            )
            # Test-failure mode evidence for a blocked integration (AC5):
            # record the resolved mode + per-failure classification so a
            # reviewer can see why the merge gate failed closed.
            if ctx.test_failure_mode_section:
                fail_report = fail_report + "\n" + ctx.test_failure_mode_section + "\n"
            if ctx.json_mode:
                print(json.dumps({
                    "merge_gate": {
                        "merged": False,
                        "blocker": True,
                        "reason": ctx.merge_gate_blocker,
                    }
                }, indent=2))
            else:
                print(fail_report)
            if ctx.persist:
                persist_audit(ctx.issue_id, fail_report,
                              worklog_dir=ctx.worklog_dir)
            rc = 1
        else:
            # Capture the child-exemption snapshot at the very start of the
            # audit — before Phase 1 screening or any child re-audit runs
            # (SA-0MUJAPC680078396).  Children that were ``in_review`` or
            # ``done`` at this point are exempt from blocking the parent's
            # closure, even if a cascade-triggered child audit later demotes
            # them.
            _capture_exempt_children_snapshot(ctx)
            _phase1_parent_screening(ctx)
            # Renew the cross-host audit lease between phases so a long run
            # never loses its lease mid-audit (LP-0MW96A9GW009KVF7).
            audit_lease_renew_current()
            rc = _phase_children(ctx)
            if rc is not None:
                pass
            else:
                audit_lease_renew_current()
                rc = _phase_report(ctx)
    except AuditScopeError as exc:
        # Scope error (LP-0MSQ32HNR007AI6B): the Phase 2 FILE SCOPE
        # manifest does not cover the item repository. Fail loudly with a
        # non-zero exit; the finally block restores the pre-audit status.
        if ctx.json_mode:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        rc = 1

    except Exception as exc:  # noqa: BLE001 -- setup failure; restore below
        # A failure while starting the audit after the ``in_progress`` claim
        # (audit-lease acquisition, checkpoint-store open, or any unexpected
        # error) is never allowed to leave the item claimed: log it, set a
        # non-zero exit, and let the finally block restore the pre-audit
        # state (SA-0MW7Z77KI005MK0B F2 AC4).
        if ctx.json_mode:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(
                f"Error: audit setup failed for {issue_id}: {exc}",
                file=sys.stderr,
            )
        rc = 1

    finally:
        # The terminal lifecycle transition always runs; a verification
        # failure (e.g. a silently-swallowed ``wl update``) overrides the
        # run's exit code with a non-zero value so it is never a silent
        # success (WL-0MSVVFBJ2003RRYK).
        #
        # Deactivate the abort signal handlers FIRST (SA-0MTRH8C5O005URGR):
        # once the terminal lifecycle runs, the audit is no longer "in
        # progress", so a signal arriving during/after it must never
        # restore the item to its pre-audit state and undo a legitimate
        # terminal transition.
        if ctx.abort_deactivate is not None:
            with contextlib.suppress(Exception):
                ctx.abort_deactivate()
        try:
            lifecycle_rc = _apply_terminal_lifecycle(ctx)
            if lifecycle_rc != 0:
                rc = lifecycle_rc
        finally:
            # Release the per-audit root published for deep helpers
            # (SA-0MULGDABC001T11L) now that the run — including debug-log
            # cleanup — is complete, so it never leaks into a later audit.
            global _ACTIVE_AUDIT_ROOT
            _ACTIVE_AUDIT_ROOT = None
            # Clean up the abort-recovery state file so the parent process
            # knows the child exited cleanly (SA-0MTRH8C5O005URGR).  The
            # nested finally guarantees the cleanup even if the terminal
            # lifecycle raises unexpectedly.
            if ctx.abort_state_path:
                _cleanup_audit_state(ctx.abort_state_path)
            # Remove the fresh origin/dev execution worktree (AC1,
            # SA-0MW4ZRLSI005PHL6) so it never accumulates under
            # ``.worklog/worktrees``. Best-effort and never touches the main
            # checkout's tracked content.
            _remove_execution_worktree(
                _execution_worktree_host(
                    ctx.code_root or None,
                    Path(ctx.owning_root) if ctx.owning_root else Path("."),
                ),
                ctx.runner, ctx.execution_worktree,
                issue_id=ctx.issue_id,
            )
            # Drop the signal-path cleanup context now the worktree is gone
            # (SA-0MWZAUB14008EOZQ) so a later audit in this process never
            # removes a stale path.
            global _ACTIVE_EXECUTION_WORKTREE
            _ACTIVE_EXECUTION_WORKTREE = None
            # Release the cross-host audit lease (LP-0MW96A9GW009KVF7,
            # parent AC1/AC2) now that the run is complete — every exit path
            # (success, scope error, abort, crashed-pi cleanup) frees the
            # slot for the next audit on ANY host. The proxy's TTL backstop
            # covers a crashed holder regardless.
            audit_lease_end()
    if rc == 0 and ctx.checkpoint is not None:
        if ctx.checkpoint.budget_exceeded_children():
            # Budget-exceeded children remain unverified: KEEP the checkpoint
            # so a resumed run can re-audit exactly those children without
            # re-running completed phases (SA-0MU32T6O0001UALR AC3). Clearing
            # here would silently lose which children were skipped.
            print(
                "[checkpoint] budget-exceeded children remain; checkpoint "
                "kept for resume",
                file=sys.stderr,
            )
        else:
            try:
                ctx.checkpoint.clear()
            except Exception as exc:  # noqa: BLE001 -- best-effort cleanup
                print(
                    f"Warning: could not clear audit checkpoint after success: {exc}",
                    file=sys.stderr,
                )
    # Batch drain (SA-0MTG5TP5Z008QBL5, made explicit by
    # SA-0MWY4MA1G0079P5S): a plain ``issue <id>`` run audits ONLY that item
    # (and its children) and leaves the shared queue untouched. The drain
    # runs only when the operator explicitly requested it (``--batch-drain``
    # → ``batch_drain is True``) and it is not hard-disabled via
    # ``AUDIT_BATCH_DRAIN=0``. The env var is never a trigger. Never changes
    # the primary's exit code — drained items persist and lifecycle-transition
    # independently via their own cmd_issue calls.
    if rc == 0 and batch_drain is True:
        try:
            if _batch_drain_enabled():
                _maybe_run_batch_drain(ctx)
        except Exception as exc:  # noqa: BLE001 -- best-effort drain
            print(f"Warning: batch drain failed: {exc}", file=sys.stderr)
    return rc


def _maybe_run_batch_drain(ctx: _AuditContext) -> dict | None:
    """Post-audit batch drain: drain the audited project's queued items.

    Called at the tail of a successful ``cmd_issue`` run ONLY when the
    operator explicitly requested the drain (``--batch-drain``) and it is
    not hard-disabled via ``AUDIT_BATCH_DRAIN=0`` (SA-0MWY4MA1G0079P5S); a
    plain ``issue <id>`` run never reaches this function. When the batch
    queue holds at least ``AUDIT_BATCH_MIN_QUEUE_DEPTH`` (2) pending work
    items, the drain processes up to ``AUDIT_BATCH_MAX_ITEMS`` (5) in
    priority order within ``AUDIT_BATCH_TIMEOUT`` (30 min), releasing the
    concurrency slot between items and logging batch metrics. Nested
    drained audits run with ``batch_drain=False`` so the drain never
    recurses. The drain is best-effort: any failure is logged, never
    propagated (the primary audit's verdict and exit code stand).

    Project scoping (SA-0MWY4MDMY004DPMT AC2/AC4): the drain is scoped to
    the audited item's owning project root, resolved with
    :func:`_resolve_owning_project_root`. Entries stamped with another
    project's root, and legacy entries with no stamped root, stay queued and
    are reported as ``skipped_foreign`` / ``skipped_unattributed``. When the
    owning root is undeterminable the drain audits nothing and reports every
    queued entry as a skip — no entry can be proven to belong to the item.

    Returns the batch metrics dict (or ``None`` when the queue is below the
    drain threshold) so a caller/test can observe the skip counts.
    """
    queue = PriorityQueue(AUDIT_BATCH_QUEUE_NAME)
    if not _batch_drain_should_run(len(queue)):
        return None
    owning_root = _resolve_owning_project_root(
        ctx.issue_id, worklog_dir=ctx.worklog_dir)
    return _batch_drain_cycle(
        audit_one=_batch_audit_one(ctx),
        max_items=_resolve_batch_max_items(),
        timeout=_resolve_batch_timeout(),
        worklog_dir=ctx.worklog_dir,
        skip_ids=frozenset({ctx.issue_id}),
        scope_root=str(owning_root) if owning_root is not None else None,
    )


def _batch_audit_one(origin: _AuditContext) -> Callable[[str, int, str | None], int]:
    """Build the per-item audit callback for a batch drain.

    Returns a closure that audits a drained work item via the full
    ``cmd_issue`` pipeline (claim, freshness, phase gates, persist,
    verified lifecycle). Every drained item shares the origin run's
    configuration (model, persistence, etc.) but runs with
    ``batch_drain=False`` so the drain cannot recurse. The callback owns
    slot discipline: each item's pi calls acquire/release host-wide slots,
    so the concurrency slot is free between items (AC4).

    Cross-project routing (LP-0MW96A9GW009KVF7 AC3): ``worklog_root`` is the
    owning project checkout root stamped at enqueue; the item is audited
    against ``<root>/.worklog`` instead of the origin run's default, so a
    repo-A drain audits a repo-B item against repo B's own worklog. A
    ``None`` root (legacy entry / undeterminable ownership) keeps the
    origin's ``worklog_dir`` fallback (AC5).
    """
    def _audit_one(item_id: str, priority: int, worklog_root: str | None = None) -> int:
        per_item_wl = worklog_root
        if per_item_wl:
            per_item_wl = str(Path(worklog_root) / ".worklog")
        return cmd_issue(
            item_id,
            persist=origin.persist,
            timeout=origin.timeout,
            parent_timeout=origin.parent_timeout,
            pi_bin=origin.pi_bin,
            model=origin.model,
            phase1_model=origin.phase1_model,
            model_source=origin.model_source,
            runner=origin.runner,
            json_mode=origin.json_mode,
            debug_log=origin.debug_log,
            force=origin.force,
            worklog_dir=per_item_wl or origin.worklog_dir,
            batch_phase2=origin.batch_phase2,
            green_run=origin.green_run,
            audit_children=origin.audit_children,
            max_child_audits=origin.max_child_audits,
            run_tests=origin.run_tests,
            no_execute=origin.no_execute,
            max_citations_per_ac=origin.max_citations_per_ac,
            checkpoint_dir=None,
            no_checkpoint=True,
            child_in_main_slot=origin.child_in_main_slot,
            batch_drain=False,
        )
    return _audit_one


def _build_project_json(summary: str, recommendation: str) -> dict:
    """Build structured JSON payload for project-mode audit."""
    return {
        "ready_to_close": False,
        "summary": summary,
        "recommendation": recommendation,
    }


def cmd_project(timeout: int | None = None,
                pi_bin: str = "pi", model: str | None = None,
                model_source: str = DEFAULT_MODEL_SOURCE,
                runner: Runner | None = None, json_mode: bool = False,
                debug_log: str | None = None,
                worklog_dir: str | None = None,
                max_citations_per_ac: int | None = None) -> int:
    """Audit the overall project.

    Model selection uses a single hardcoded default (``DEFAULT_MODEL``); the
    legacy config-file system that once supplied overrides was removed. An
    explicit *model* may still be passed by direct callers.

    *worklog_dir* is an explicit ``--worklog-dir`` value that overrides
    auto-resolution for every wl call made by this run (see
    ``_resolve_worklog_flags``).

    *max_citations_per_ac* is accepted for CLI parity with the issue
    subcommand; project-level audits do not run Phase 2 deep analysis, so
    the cap is validated upstream in ``main()`` and unused here
    (LP-0MSQ32WM5000NCB7).
    """
    # Model selection is a single hardcoded default (the legacy config-file
    # system was removed in SA-0MUQ0I0YY000JCB5); explicit *model* overrides
    # are still honoured for direct callers.
    resolved_model = model or DEFAULT_MODEL

    if runner is None:
        runner = _default_runner

    # Track script execution failures
    script_failure: dict | None = None

    def _record_script_failure(script_name: str, exc: Exception) -> None:
        """Record a script execution failure into the enclosing scope.

        Only records the first failure; subsequent failures are suppressed
        to avoid overwriting the root cause. The failure record itself is
        built by the shared :func:`_format_script_failure`.
        """
        nonlocal script_failure
        if script_failure is not None:
            return
        script_failure = _format_script_failure(script_name, exc)

    try:
        # Scoped status queries only (SA-0MSLVQMKF000ESPZ): the project audit
        # needs per-status counts plus the first few blocked ids. A bare
        # `wl list --json` (5.3 MB) is replaced by three small scoped queries
        # (in-progress ~43 KB, blocked ~11 items) plus a jq-projected count
        # for completed (the OS pipe between wl and jq is unbounded, so only
        # the tiny `.count` crosses into the process buffer — the 4.9 MB
        # completed-item dump never enters memory).
        in_progress_data = _run_wl(
            runner, ["wl", "list", "--status", "in-progress", "--json"],
            worklog_dir=worklog_dir,
        )
        blocked_data = _run_wl(
            runner, ["wl", "list", "--status", "blocked", "--json"],
            worklog_dir=worklog_dir,
        )
        completed_count = _run_wl_projected(
            runner, ["wl", "list", "--status", "completed", "--json"],
            ".count", worklog_dir=worklog_dir,
        )
    except RuntimeError as exc:
        _record_script_failure("wl list", exc)
        fail_notice = FailureNotice(
            script_name="wl list",
            reason=str(exc),
            stderr_context=str(exc),
        )
        fail_report = fail_notice.wrap(
            "Could not fetch work items from Worklog. "
            "No project audit could be generated."
        )
        if json_mode:
            payload = {"error": str(exc), "script_failure": {"script_name": "wl list", "reason": str(exc)}}
            print(json.dumps(payload, indent=2))
        else:
            print(fail_report)
        return 1

    script_failure = None
    # The scoped queries return only the items with the requested status, so
    # the lists are direct (no in-memory filtering of a 5.3 MB dump needed).
    # The status filter is retained as a defensive invariant check.
    def _items(data: dict) -> list[dict]:
        items = data.get("workItems", data) if isinstance(data, dict) else data
        return items if isinstance(items, list) else []

    in_progress = [w for w in _items(in_progress_data)
                   if w.get("status") == "in_progress"]
    blocked = [w for w in _items(blocked_data)
               if w.get("status") == "blocked"]
    if not isinstance(completed_count, int):
        completed_count = 0

    summary = (
        f"Project-level audit: {len(in_progress)} items in progress, "
        f"{len(blocked)} blocked, {completed_count} completed."
    )

    if blocked:
        blocked_ids = ", ".join(w.get("id", "?") for w in blocked[:5])
        recommendation = (
            f"Review blocked items {blocked_ids} to unblock progress."
        )
    else:
        recommendation = "No specific recommendations at this time."

    # Call Pi for project-level summary. Use the model output when it is
    # parseable, otherwise fall back to the locally computed values so the
    # report is never degraded by an unparseable or failed model call
    # (SA-0MSL1YWOG005QAH8).
    pi_output_parsed = False
    prompt = (
        f"[READ-ONLY AUDIT] You are performing a read-only audit. "
        f"Do NOT close, modify, create, or delete any work items. "
        f"Do NOT execute any wl, git, or other state-modifying commands. "
        f"Return ONLY a structured JSON object.\n\n"
        f"Provide a brief project status summary based on: {summary}. "
        f"Then provide a recommendation. "
        f"Return ONLY a JSON object with keys 'summary' and 'recommendation'."
    )
    try:
        pi_result = _call_pi_and_maybe_log("project", "project", prompt, model=resolved_model, pi_bin=pi_bin, debug_log=debug_log, timeout=timeout)
        raw_text = (
            pi_result.get("extracted_text", "")
            or pi_result.get("evidence", "")
            or pi_result.get("text", "")
        )
        parsed = _extract_json_object(
            raw_text, required_keys=("summary", "recommendation")
        )
        parsed_summary = parsed.get("summary") if isinstance(parsed, dict) else None
        parsed_recommendation = parsed.get("recommendation") if isinstance(parsed, dict) else None
        if (
            isinstance(parsed_summary, str) and parsed_summary.strip()
            and isinstance(parsed_recommendation, str) and parsed_recommendation.strip()
        ):
            summary = parsed_summary.strip()
            recommendation = parsed_recommendation.strip()
            pi_output_parsed = True
        elif raw_text:
            print(
                "Warning: Unparseable Pi output for project summary — "
                "using locally computed summary/recommendation.",
                file=sys.stderr,
            )
    except RuntimeError as exc:
        _record_script_failure("pi (project-level summary)", exc)
        print(f"Warning: Pi call failed for project summary: {exc}", file=sys.stderr)

    if json_mode:
        payload = _build_project_json(summary, recommendation)
        if script_failure:
            payload["script_failure"] = {
                "script_name": script_failure["script_name"],
                "reason": script_failure["reason"],
                "stderr": script_failure.get("stderr", ""),
            }
        print(json.dumps(payload, indent=2))
    else:
        report = _assemble_project_report(summary, recommendation)
        if script_failure:
            notice = FailureNotice(
                script_name=script_failure["script_name"],
                reason=script_failure["reason"],
                stderr_context=script_failure["stderr"],
            )
            report = notice.wrap(report)
        print(report, end="")

    # Debug-log lifecycle: a successful project audit removes its debug file;
    # failed runs retain full-content files for forensics (SA-0MSBSOAEM0078LAO
    # AC3). A script failure or an unparseable Pi output keeps the file — the
    # raw output is the only forensic record of the failed evaluation.
    if script_failure is None and pi_output_parsed:
        _remove_debug_log(debug_log, "project")
    return 0


def cmd_batch(max_items: int | None = None,
              timeout: float | None = None,
              persist: bool = True,
              pi_bin: str = "pi", model: str | None = None,
              phase1_model: str | None = None,
              model_source: str = DEFAULT_MODEL_SOURCE,
              runner: Runner | None = None,
              json_mode: bool = False,
              debug_log: str | None = None,
              force: bool = False,
              worklog_dir: str | None = None,
              max_citations_per_ac: int | None = None,
              green_run: str | None = None,
              strict: bool | None = None) -> int:
    """Batch drain: audit up to N queued in_review items per window.

    The standalone batch entry point (SA-0MTG5TP5Z008QBL5): primes the
    batch queue from the pending ``in_review`` backlog when it is empty
    (oldest-first, critical-before-high, ..., ``AUDIT_BATCH_MAX_ITEMS``
    cap), then drains it — each item audited via the full ``cmd_issue``
    pipeline in priority + FIFO order, the concurrency slot released
    between items, within the ``AUDIT_BATCH_TIMEOUT`` wall-clock budget.
    Emits the AC5 batch-metrics line and (in ``json_mode``) a JSON
    summary of the window.

    Returns 0 when the window drained (even if individual items reported
    unmet verdicts — those are per-item audit outcomes, not batch
    failures), 1 when the drain itself failed to start.
    """
    runner = runner if runner is not None else _default_runner
    max_items = _resolve_batch_max_items() if max_items is None else max_items
    timeout = _resolve_batch_timeout() if timeout is None else timeout

    # Prime the batch queue when empty/under threshold so a bare
    # ``audit_runner.py batch`` invocation drains the backlog instead of
    # relying on an external producer having enqueued items.
    queue = PriorityQueue(AUDIT_BATCH_QUEUE_NAME)
    if not _batch_drain_should_run(len(queue)):
        _enqueue_pending_audit_items(max_items, runner=runner,
                                     worklog_dir=worklog_dir)
        if not _batch_drain_should_run(len(queue)):
            # Zero-item window: still emit the AC5 metrics line so stderr
            # parsers see a uniform per-window record.
            now = time.time()
            zero_metrics = {
                "batch_start": time.strftime(
                    _AUDIT_TS_FORMAT, time.localtime(now)),
                "batch_end": time.strftime(
                    _AUDIT_TS_FORMAT, time.localtime(now)),
                "items_processed": 0,
                "queue_remaining": 0,
                "items_included": [],
                "skipped_foreign": 0,
                "skipped_unattributed": 0,
            }
            _log_batch_metrics(zero_metrics)
            if json_mode:
                print(json.dumps({
                    "batch": {
                        "items_processed": 0,
                        "queue_remaining": 0,
                        "items_included": [],
                        "note": "no pending in_review items to audit",
                    }
                }, indent=2))
            else:
                print("No pending in_review items to audit.")
            return 0

    def _audit_one(item_id: str, priority: int, worklog_root: str | None = None) -> int:
        # AC3 (LP-0MW96A9GW009KVF7): route each drained item against ITS
        # owning worklog root. ``worklog_root`` is the project checkout root
        # stamped at enqueue time; the wl store is ``<root>/.worklog``. A
        # legacy entry (or a nil root — ownership undeterminable) falls back
        # to the drainer's own *worklog_dir* (today's single-root behaviour,
        # AC5).
        per_item_wl = worklog_root
        if per_item_wl:
            per_item_wl = str(Path(worklog_root) / ".worklog")
        return cmd_issue(
            item_id,
            persist=persist,
            pi_bin=pi_bin,
            model=model,
            phase1_model=phase1_model,
            model_source=model_source,
            runner=runner,
            json_mode=json_mode,
            debug_log=debug_log,
            force=force,
            worklog_dir=per_item_wl or worklog_dir,
            max_citations_per_ac=max_citations_per_ac,
            green_run=green_run,
            strict=strict,
            checkpoint_dir=None,
            no_checkpoint=True,
            batch_drain=False,
        )

    try:
        metrics = _batch_drain_cycle(
            audit_one=_audit_one,
            max_items=max_items,
            timeout=timeout,
            worklog_dir=worklog_dir,
        )
    except Exception as exc:  # noqa: BLE001 -- drain must fail gracefully
        if json_mode:
            print(json.dumps({"error": str(exc)}, indent=2))
        else:
            print(f"Error: batch drain failed: {exc}", file=sys.stderr)
        return 1

    if json_mode:
        print(json.dumps({"batch": metrics}, indent=2))
    else:
        print(
            f"Batch drain complete: processed={metrics['items_processed']} "
            f"remaining={metrics['queue_remaining']} "
            f"items={metrics['items_included']}"
        )
    return 0


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Audit runner for Worklog work items")
    sub = p.add_subparsers(dest="command")

    p_issue = sub.add_parser("issue", help="Audit a single work item")
    p_issue.add_argument("issue_id", help="Work item id to audit")
    p_issue.add_argument("--timeout", type=int, default=None,
                         help="Override the per-call Pi model timeout in seconds")
    p_issue.add_argument("--child-screen-timeout", type=int, default=None,
                         help=(
                             "Override the per-call Pi timeout for child Phase-1 "
                             "AC-review screens in seconds (default: "
                             "AUDIT_CHILD_SCREEN_TIMEOUT env or 1080; lightweight "
                             "child screens fail fast instead of burning the full "
                             "Phase-2 budget (2400s))"
                         ))
    p_issue.add_argument("--parent-screen-timeout", type=int, default=None,
                         help=(
                             "Override the per-call Pi timeout for the parent "
                             "Phase-1 AC screen in seconds (default: "
                             "AUDIT_PARENT_SCREEN_TIMEOUT env or 1080; the parent "
                             "screen uses the same right-sized screening budget "
                             "as child screens and is quarantined, not retried, "
                             "when it reaches it)"
                         ))
    p_issue.add_argument("--parent-timeout", type=int, default=None,
                         help=(
                             "Override the cumulative elapsed-time guard in seconds "
                             "(default: scaled by child count — " + str(PARENT_TIMEOUT_DEFAULT)
                             + "s base + " + str(PARENT_TIMEOUT_PER_CHILD)
                             + "s per active child); raise this to audit children that "
                             "would otherwise be skipped (env: AUDIT_PARENT_TIMEOUT)"
                         ))
    p_issue.add_argument("--batch-phase2", action="store_true",
                         help=(
                             "Enable Phase 2 batch deep analysis: fold the parent ACs and "
                             "pending child ACs into ONE indexed pi call (env: "
                             "AUDIT_PHASE2_BATCH; default off)"
                         ))
    p_issue.add_argument("--batch-phase1", action="store_true", default=None,
                         help=(
                             "Enable Phase 1 batch screening: fold every pending "
                             "child's AC screen into ONE indexed pi call instead "
                             "of one session per child (env: AUDIT_PHASE1_BATCH; "
                             "default off — preserves the N+1 behaviour) "
                             "(SA-0MVI6VRJT005M650)"
                         ))
    p_issue.add_argument("--phase1-model", default=None,
                         help=(
                             "Model used for Phase 1 parent/child AC screening "
                             "(env: AUDIT_PHASE1_MODEL). Default: the resolved "
                             "audit model, so no invocation silently changes "
                             "model (SA-0MVI6VRJT005M650)"
                         ))
    p_issue.add_argument("--child-in-main-slot", action="store_true",
                         default=None,
                         help=(
                             "Run child Phase-1 AC-review screens and Phase-2 child "
                             "deep analysis in the main LLM slot (no new pi "
                             "subprocess session per child; the audit flow issues "
                             "a /compact after each child audit). Default: "
                             "AUDIT_CHILD_IN_MAIN_SLOT env or true. Use "
                             "--no-child-in-main-slot to force the unchanged "
                             "separate-process path (SA-0MT2XRGEU0009QRE)"
                         ))
    p_issue.add_argument("--no-child-in-main-slot", dest="child_in_main_slot",
                         action="store_false",
                         help=(
                             "Force the separate-process path for child audits: "
                             "a pi subprocess session per child (in-main-slot "
                             "mode off — SA-0MT2XRGEU0009QRE)"
                         ))
    p_issue.add_argument("--do-not-persist", action="store_true",
                         help=(
                             "Dry run: do NOT store the full audit report "
                             "via wl update. On a 'Ready to close: Yes' verdict "
                             "the audit freshness timestamp (auditedAt / "
                             "auditResult) is still persisted so Herdr/DOWNTIME "
                             "treat the item as freshly audited; a non-Yes "
                             "verdict leaves auditedAt unchanged. Omit this "
                             "flag to persist the full report"
                         ))
    p_issue.add_argument("--pi-bin", default="pi", help="Path to the pi binary (default: pi)")
    p_issue.add_argument("--model-source", default=DEFAULT_MODEL_SOURCE,
                         choices=sorted(MODEL_SOURCES),
                         help="Model source: remote or local (default: local)")
    p_issue.add_argument("--json", action="store_true",
                         help="Emit machine-readable JSON output instead of markdown")
    p_issue.add_argument("--debug-log", default=None,
                         help="Append Pi debug output to this file (JSONL)")
    p_issue.add_argument("--force", action="store_true",
                         help="Bypass the freshness gate and force a full audit")
    p_issue.add_argument("--ship-triggered", action="store_true",
                         help=(
                             "Ship-automation marker: this run is a release-gate "
                             "verification re-audit, NOT an independent review. "
                             "The producer-review flag is never written — a "
                             "top-level 'Yes' or 'No' verdict leaves "
                             "needsProducerReview untouched (neither set nor "
                             "cleared). Only ship-automated invocations set this; "
                             "operator-invoked audits stay marker-free and keep "
                             "independent flagging (SA-0MW92TODX00064XQ)"
                         ))
    p_issue.add_argument("--audit-children", action="store_true",
                         help=(
                             "Opt-in: auto-trigger a full audit for each active child "
                             "that has no fresh audit (recursive cascade). Default is "
                             "NO cascade — children without fresh audits stay not-ready "
                             "and block the parent (SA-0MSKB6V5Q007YDHE)"
                         ))
    p_issue.add_argument("--max-child-audits", type=int, default=None,
                         help=(
                             "Per-run cap on auto-triggered recursive child audits "
                             f"(default: {AUDIT_MAX_CHILD_AUDITS_ENV} env or "
                             f"{_DEFAULT_MAX_CHILD_AUDITS})"
                         ))
    p_issue.add_argument("--max-citations-per-ac", type=int, default=None,
                         help=(
                             "Max file:line evidence citations per criterion in the "
                             "Phase 2 deep-analysis prompts "
                             f"(default: audit.max_citations_per_ac config key or "
                             f"{_DEFAULT_MAX_CITATIONS_PER_AC})"
                         ))
    p_issue.add_argument("--worklog-dir", default=None,
                         help="Explicit .worklog directory to target (overrides auto-resolution)")
    p_issue.add_argument("--code-root", default=None, metavar="DIR",
                         help=(
                             "Explicit code-repository root for the git-derived audit "
                             "content (merge gate, file-scope manifest, changed files, "
                             "green-run evidence, code-quality scope, Phase 2 cwd). "
                             "Defaults to the owning-project root; env: AUDIT_CODE_ROOT. "
                             "Read-only (never fetched/checked out). Never affects wl "
                             "routing (--worklog-dir governs the worklog side)."
                         ))
    p_issue.add_argument("--max-concurrency", type=int, default=None,
                         help=("Max concurrent pi/audit subprocesses. Precedence: this "
                               "flag > AUDIT_MAX_CONCURRENCY env > live proxy slot "
                               "capacity (max(1, min(available_slots, total_slots))) > "
                               "static 6 fallback"))
    p_issue.add_argument("--green-run", default=None, metavar="SHA|HEAD",
                         help=(
                             "Operator-attested green test run: the full project test "
                             "suite passed at this commit. Accepts 'HEAD' (resolved to "
                             "the current HEAD sha) or an exact sha that must match the "
                             "audited HEAD. When valid, execution-dependent acceptance "
                             "criteria (e.g. 'full test suite passes') MAY be marked met "
                             "based on the attestation; the runner never executes the "
                             "suite (env: AUDIT_GREEN_RUN; flag wins)"
                         ))
    p_issue.add_argument("--run-tests", action="store_true",
                         help=(
                             "Execute the full project test suite via the test skill "
                             "(/skill:test / run_tests.py) when execution-dependent "
                             "acceptance criteria are present and no cached green "
                             "full-suite run exists, then auto-verify those criteria "
                             "from the executed green run. Note: since F3 "
                             "(SA-0MSTN5KRF0097TVP) the runner AUTO-EXECUTES on a "
                             "cache miss by default, so this flag is now a no-op on "
                             "the miss path; it remains the explicit override that "
                             "executes even on red/error/empty cache states and is "
                             "overridden by --no-execute / AUDIT_NO_EXECUTE=1. "
                             "Failures are triaged per the test skill (critical "
                             "test-failure work items)."
                         ))
    p_issue.add_argument("--no-execute", action="store_true",
                         help=(
                             "Opt out of automatic suite execution on a cache miss "
                             "(F3, SA-0MSTN5KRF0097TVP): the audit proceeds fail-open "
                             "partial — execution-dependent acceptance criteria stay "
                             "partial with a documented reason, and the suite is never "
                             "executed. Env: AUDIT_NO_EXECUTE=1. Without this flag the "
                             "runner auto-executes the repo's actual suite on a miss "
                             "via the test skill."
                         ))
    p_issue.add_argument("--strict", dest="strict", action="store_true",
                         default=None,
                         help=(
                             "STRICT test-failure mode: any failing test fails the "
                             "audit (today's behaviour). Default is PERMISSIVE, where "
                             "an unrelated unit failure is excused. Precedence: this "
                             "flag > --no-strict > AUDIT_STRICT env > permissive "
                             "default. The ship release gate always passes --strict "
                             "(SA-0MW0JJ36Z000AF57)."
                         ))
    p_issue.add_argument("--no-strict", dest="strict", action="store_false",
                         default=None,
                         help=(
                             "PERMISSIVE test-failure mode (the default): a failing "
                             "unit test proven unrelated to the item's changes is "
                             "excused; integration/end-to-end, affected and "
                             "inconclusive failures still fail the audit."
                         ))
    p_issue.add_argument("--checkpoint-dir", default=None,
                         help=(
                             "Directory for audit phase checkpoints (default: "
                             "<owning-repo>/.worklog/audit-checkpoints; env: "
                             "AUDIT_CHECKPOINT_DIR). Partial results are persisted "
                             "per phase so an interrupted audit resumes where it "
                             "left off instead of re-running the whole pipeline."
                         ))
    p_issue.add_argument("--no-checkpoint", action="store_true",
                         help=(
                             "Disable phase checkpointing entirely — the audit runs "
                             "as before, persisting no partial progress."
                         ))
    p_issue.add_argument("--batch-drain", dest="batch_drain",
                         action="store_true",
                         default=None,
                         help=(
                             "Explicitly request the post-audit batch drain. "
                             "OPT-IN and OFF by default: a plain `issue <id>` "
                             "audits only that item (and its children). With "
                             "this flag, when the batch queue holds >= 2 "
                             "pending work items the runner continues "
                             "draining queued items (priority order, "
                             "wall-clock budget) after this one. The drain is "
                             "scoped to this item's owning project: foreign "
                             "and rootless entries stay queued (skipped) — "
                             "use the `batch` subcommand to drain across "
                             "projects. Blocked by "
                             "AUDIT_BATCH_DRAIN=0. "
                             "(SA-0MWY4MA1G0079P5S, SA-0MWY4MDMY004DPMT)"
                         ))
    p_issue.add_argument("--no-batch-drain", dest="batch_drain",
                         action="store_false",
                         help=(
                             "Keep the post-audit batch drain off for this "
                             "run (the default; redundant with it). "
                             "(SA-0MWY4MA1G0079P5S)"
                         ))
    p_issue.add_argument("--session-retention-days", type=int, default=None,
                         help=(
                             "Prune ``audit-*`` session files older than this "
                             f"number of days after the audit completes "
                             f"(default: {DEFAULT_SESSION_RETENTION_DAYS}; "
                             f"override via env {ENV_SESSION_RETENTION_DAYS})"
                         ))
    p_issue.add_argument("--session-dir", default=None,
                         help=(
                             "Pi session directory to scan for audit sessions "
                             "(default: ~/.pi/agent/sessions/ or the "
                             f"{ENV_PI_SESSION_DIR} env var). Sets the env "
                             "var for spawned pi subprocesses so they save "
                             "there too"
                         ))

    p_batch = sub.add_parser("batch", help="Batch-drain queued in_review audits")
    p_batch.add_argument("--max-items", type=int, default=None,
                         help=(
                             "Max work items audited per dispatch window "
                             f"(default: {AUDIT_BATCH_MAX_ITEMS_ENV} env or "
                             f"{AUDIT_BATCH_MAX_ITEMS_DEFAULT})"
                         ))
    p_batch.add_argument("--timeout", type=float, default=None,
                         help=(
                             "Wall-clock budget in seconds for one batch window "
                             f"(default: {AUDIT_BATCH_TIMEOUT_ENV} env or "
                             f"{AUDIT_BATCH_TIMEOUT_DEFAULT}s)"
                         ))
    p_batch.add_argument("--do-not-persist", action="store_true",
                         help=(
                             "Dry run: do NOT store each drained audit's full "
                             "report via wl update. Each 'Ready to close: Yes' "
                             "item still gets its audit freshness timestamp "
                             "(auditedAt / auditResult) persisted so "
                             "Herdr/DOWNTIME treat it as freshly audited; "
                             "non-Yes items are unchanged. Omit this flag to "
                             "persist the full reports"
                         ))
    p_batch.add_argument("--pi-bin", default="pi", help="Path to the pi binary")
    p_batch.add_argument("--model-source", default=DEFAULT_MODEL_SOURCE,
                         choices=sorted(MODEL_SOURCES),
                         help="Model source: remote or local (default: local)")
    p_batch.add_argument("--json", action="store_true",
                         help="Emit a machine-readable JSON summary of the window")
    p_batch.add_argument("--debug-log", default=None,
                         help="Append Pi debug output to this file (JSONL)")
    p_batch.add_argument("--force", action="store_true",
                         help="Bypass the freshness gate for drained items")
    p_batch.add_argument("--worklog-dir", default=None,
                         help="Explicit .worklog directory to target")
    p_batch.add_argument("--max-citations-per-ac", type=int, default=None,
                         help=(
                             "Max file:line evidence citations per criterion in "
                             "Phase 2 deep analysis "
                             f"(default: audit.max_citations_per_ac config key or "
                             f"{_DEFAULT_MAX_CITATIONS_PER_AC})"
                         ))
    p_batch.add_argument("--strict", dest="strict", action="store_true",
                         default=None,
                         help=(
                             "STRICT test-failure mode for every audited item "
                             "(default permissive; see `issue --strict` and "
                             "AUDIT_STRICT; SA-0MW0JJ36Z000AF57)."
                         ))
    p_batch.add_argument("--no-strict", dest="strict", action="store_false",
                         default=None,
                         help="PERMISSIVE test-failure mode (the default).")
    p_batch.add_argument("--green-run", default=None, metavar="SHA|HEAD",
                         help=(
                             "Operator-attested green test run for execution-dependent "
                             "ACs (same semantics as the issue subcommand)"
                         ))

    p_project = sub.add_parser("project", help="Audit the overall project")
    p_project.add_argument("--timeout", type=int, default=None,
                           help="Override the per-call Pi model timeout in seconds")
    p_project.add_argument("--pi-bin", default="pi", help="Path to the pi binary (default: pi)")
    p_project.add_argument("--model-source", default=DEFAULT_MODEL_SOURCE,
                           choices=sorted(MODEL_SOURCES),
                           help="Model source: remote or local (default: local)")
    p_project.add_argument("--json", action="store_true",
                           help="Emit machine-readable JSON output instead of markdown")
    p_project.add_argument("--debug-log", default=None,
                           help="Append Pi debug output to this file (JSONL)")
    p_project.add_argument("--worklog-dir", default=None,
                           help="Explicit .worklog directory to target (overrides auto-resolution)")
    p_project.add_argument("--max-concurrency", type=int, default=None,
                           help=("Max concurrent pi/audit subprocesses. Precedence: this "
                               "flag > AUDIT_MAX_CONCURRENCY env > live proxy slot "
                               "capacity (max(1, min(available_slots, total_slots))) > "
                               "static 6 fallback"))
    p_project.add_argument("--max-citations-per-ac", type=int, default=None,
                           help=(
                               "Accepted for CLI parity with the issue subcommand; "
                               "project-level audits do not run Phase 2 deep analysis "
                               f"(default: audit.max_citations_per_ac config key or "
                               f"{_DEFAULT_MAX_CITATIONS_PER_AC})"
                           ))
    p_project.add_argument("--session-retention-days", type=int, default=None,
                           help=(
                               "Prune ``audit-*`` session files older than this "
                               f"number of days after the audit completes "
                               f"(default: {DEFAULT_SESSION_RETENTION_DAYS}; "
                               f"override via env {ENV_SESSION_RETENTION_DAYS})"
                           ))
    p_project.add_argument("--session-dir", default=None,
                           help=(
                               "Pi session directory to scan for audit sessions "
                               "(default: ~/.pi/agent/sessions/ or the "
                               f"{ENV_PI_SESSION_DIR} env var). Sets the env "
                               "var for spawned pi subprocesses so they save "
                               "there too"
                           ))

    p_freshness = sub.add_parser(
        "check-freshness",
        help=(
            "Read-only: report whether a work item's stored audit is still "
            "fresh (content fingerprint / time gate). Never runs an audit "
            "and never mutates the worklog (SA-0MUOO5W8J001DYTI)"
        ),
    )
    p_freshness.add_argument("issue_id", help="Work item id to check")
    p_freshness.add_argument("--worklog-dir", default=None,
                             help="Explicit .worklog directory to target (overrides auto-resolution)")
    # Accepted for compatibility with the documented ship-gate invocation
    # (``queryContentFreshness()`` in check-audit-gate.js builds
    # ``check-freshness <id> --json``). The subcommand already prints JSON, so
    # the flag is parsed but unused — it only keeps the CLI in sync with the
    # callers and the docs (SA-0MVTU2268007BBYO).
    p_freshness.add_argument("--json", action="store_true", default=False,
                             help=("Accepted for compatibility: the probe output is "
                                   "already a single JSON object (no-op)"))

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_usage(sys.stderr)
        return 2

    # CLI --max-concurrency overrides AUDIT_MAX_CONCURRENCY for this process.
    # _call_pi reads the env var via _audit_semaphore_max_workers().
    max_concurrency = getattr(args, "max_concurrency", None)
    if max_concurrency is not None:
        os.environ[ENV_MAX_WORKERS] = str(max_concurrency)

    # CLI --child-screen-timeout overrides AUDIT_CHILD_SCREEN_TIMEOUT for this
    # process. _call_pi resolves the child Phase-1 screen budget via the env
    # var (mirrors the --max-concurrency pattern; LP-0MSQ32S2M001EA74 AC1).
    child_screen_timeout = getattr(args, "child_screen_timeout", None)
    if child_screen_timeout is not None:
        os.environ[AUDIT_CHILD_SCREEN_TIMEOUT_ENV] = str(child_screen_timeout)

    # CLI --parent-screen-timeout overrides AUDIT_PARENT_SCREEN_TIMEOUT for this
    # process (SA-0MVJ3Q662006RDJR; mirrors the --child-screen-timeout pattern).
    parent_screen_timeout = getattr(args, "parent_screen_timeout", None)
    if parent_screen_timeout is not None:
        os.environ[AUDIT_PARENT_SCREEN_TIMEOUT_ENV] = str(parent_screen_timeout)

    # CLI --session-dir overrides PI_CODING_AGENT_SESSION_DIR for this process
    # (and, because the env var is inherited, for every spawned pi process).
    # Cleanup scans the same directory so pruned sessions match saved ones
    # (SA-0MSNYWMJJ002CIJ7).
    session_dir = getattr(args, "session_dir", None)
    if session_dir:
        os.environ[ENV_PI_SESSION_DIR] = session_dir

    # Detect proxy 'cheap' mode before any pi call and serialize this run's
    # parallelism (AUDIT_PARALLELISM=1 + AUDIT_MAX_CONCURRENCY=1) ONLY when
    # there is no explicit request and the cheap pool has no free second slot
    # — the pool is configured with session_slot_pool_size: 3
    # (proxy/config-cheap.yaml), so a blanket cap would defeat the dispatcher's
    # mode-aware parallel Phase 2 (SA-0MSN04X2S006ONH0 /
    # SA-0MUZEIAD0008LUFN). Fail-open: a failed query or any other mode
    # leaves settings unchanged.
    _apply_proxy_mode_serialization()

    if args.command == "issue":
        # Host-wide ingress gate (F5, SA-0MUIUMO7T00639FL): bound independently
        # launched ``audit_runner.py issue`` processes so a fan-out cannot
        # orphan 30+ concurrent test-running processes. The gate lives at the
        # CLI entry point (not inside ``cmd_issue``) so in-process recursive
        # calls (batch drain, child audits) stay re-entrant and timing-sensitive
        # unit tests that call ``cmd_issue`` directly are unaffected.
        _rc = 0
        try:
            _acquire_host_audit_slot()
        except TimeoutError as exc:
            print(
                "audit_runner: host-wide audit concurrency limit reached "
                f"({exc}); retry after fewer audits complete or raise "
                f"{AUDIT_MAX_HOST_AUDITS_ENV}.",
                file=sys.stderr,
            )
            _run_session_cleanup(args)
            return 1
        _warn_on_orphaned_audits()
        try:
            _rc = _run_issue_command(args)
        finally:
            _release_host_audit_slot()
        _run_session_cleanup(args)
        return _rc
    elif args.command == "batch":
        with SharedTimer("audit_runner_batch") as _root_timer:
            _rc = cmd_batch(max_items=args.max_items,
                            timeout=args.timeout,
                            persist=not args.do_not_persist,
                            pi_bin=args.pi_bin,
                            model_source=args.model_source, json_mode=args.json,
                            debug_log=args.debug_log,
                            force=args.force,
                            worklog_dir=args.worklog_dir,
                            max_citations_per_ac=_resolve_max_citations_per_ac(
                                args.max_citations_per_ac
                            ),
                            green_run=args.green_run,
                            strict=getattr(args, "strict", None))
            print(_root_timer.render(), file=sys.stderr)
        return _rc
    elif args.command == "project":
        with SharedTimer("audit_runner_project") as _root_timer:
            _rc = cmd_project(timeout=_resolve_effective_timeout(args.timeout),
                              pi_bin=args.pi_bin,
                              model_source=args.model_source, json_mode=args.json,
                              debug_log=args.debug_log,
                              worklog_dir=args.worklog_dir,
                              max_citations_per_ac=_resolve_max_citations_per_ac(
                                  args.max_citations_per_ac
                              ))
            print(_root_timer.render(), file=sys.stderr)
        _run_session_cleanup(args)
        return _rc
    elif args.command == "check-freshness":
        # Read-only freshness probe (SA-0MUOO5W8J001DYTI): no pi, no worklog
        # mutation, no host audit slot.
        return cmd_check_freshness(args.issue_id, worklog_dir=args.worklog_dir)

    return 2


def _resolve_session_retention_days(args) -> int:
    """Resolve the session retention period (in days).

    CLI flag wins, then env var, then default (``DEFAULT_SESSION_RETENTION_DAYS``).
    """
    flag_val = getattr(args, "session_retention_days", None)
    if flag_val is not None and flag_val > 0:
        return flag_val
    env_val = os.environ.get(ENV_SESSION_RETENTION_DAYS)
    if env_val is not None:
        try:
            val = int(env_val)
            if val > 0:
                return val
        except ValueError:
            pass  # ignore invalid env values
    return DEFAULT_SESSION_RETENTION_DAYS


def _run_session_cleanup(args) -> None:
    """Prune stale ``audit-*`` sessions using the resolved retention period."""
    retention = _resolve_session_retention_days(args)
    count, freed = _prune_audit_sessions(retention)
    if count > 0:
        print(
            f"audit_runner: pruned {count} audit session(s), "
            f"reclaimed {_format_bytes(freed)} "
            f"(retention={retention}d)",
            file=sys.stderr,
        )


def _run_issue_command(args) -> int:
    """Run the ``issue`` subcommand body (extracted for the F5 host gate)."""
    # CLI flags for the Phase 1 levers are exported to their env vars for this
    # process (mirrors the --max-concurrency pattern): _phase1_batch_enabled()
    # and _resolve_phase1_model() read them at the dispatch sites, and the
    # values are inherited by every spawned pi subprocess
    # (SA-0MVI6VRJT005M650 AC5).
    batch_phase1_flag = getattr(args, "batch_phase1", None)
    if batch_phase1_flag is not None:
        os.environ[AUDIT_PHASE1_BATCH_ENV] = "1" if batch_phase1_flag else "0"
    phase1_model_flag = getattr(args, "phase1_model", None)
    if phase1_model_flag:
        os.environ[AUDIT_PHASE1_MODEL_ENV] = phase1_model_flag
    with SharedTimer("audit_runner_issue") as _root_timer:
        try:
            _rc = cmd_issue(args.issue_id, persist=not args.do_not_persist,
                        timeout=_resolve_effective_timeout(args.timeout),
                        parent_timeout=_resolve_parent_timeout(args.parent_timeout),
                        pi_bin=args.pi_bin,
                        model_source=args.model_source, json_mode=args.json,
                        debug_log=args.debug_log,
                        force=args.force,
                        worklog_dir=args.worklog_dir,
                        code_root=getattr(args, "code_root", None),
                        batch_phase2=_phase2_batch_enabled(args.batch_phase2),
                        green_run=args.green_run,
                        audit_children=args.audit_children,
                        max_child_audits=_resolve_max_child_audits(
                            args.max_child_audits
                        ),
                        max_citations_per_ac=_resolve_max_citations_per_ac(
                            args.max_citations_per_ac
                        ),
                        run_tests=args.run_tests,
                        no_execute=getattr(args, "no_execute", False),
                        checkpoint_dir=getattr(args, "checkpoint_dir", None),
                        no_checkpoint=getattr(args, "no_checkpoint", False),
                        child_in_main_slot=getattr(
                            args, "child_in_main_slot", None
                        ),
                        batch_drain=getattr(args, "batch_drain", None),
                        strict=getattr(args, "strict", None),
                        ship_triggered=getattr(args, "ship_triggered", False))
        finally:
            # Ensure the reliability summary is emitted even on an early exit
            # (exception/timeout before _phase_report) — R7 AC4.
            emit_reliability_summary()
        print(_root_timer.render(), file=sys.stderr)
    return _rc


def _mark_abort_pane_status() -> None:
    """Set the herdr pane title to the red state on abort/failure (fail-open)."""
    try:
        from shared.herdr_pane import mark_aborted

        mark_aborted()
    except Exception:  # noqa: BLE001 - pane updates must never break abort
        return


if __name__ == "__main__":
    _exit_code = main()
    if _exit_code != 0:
        _mark_abort_pane_status()
    raise SystemExit(_exit_code)
