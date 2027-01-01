#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MY5YHFH0004XC72
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
"""check_or_create_critical_issue — triage helper.

Searches Worklog for matching incomplete triage issues and creates a new one
(using the repository template) when none exists. Returns structured JSON to
stdout.

One category is filed:

* ``test_failure`` (default) — a real regression: a critical ``[test-failure]``
  item naming the failing test.

A post-push cache-miss refusal (``verdict=missing`` with no ``red`` entry) is
**not** filed as a work item: the implement skill records it as a ledger line
plus a comment on the reporting item (SA-0MY9C05O1005X92B). A request with
``category: gate_artefact`` is therefore rejected and creates nothing.

An optional ``supporting_evidence`` list (the cache-gap entries of a genuinely
mixed verification) is rendered under ``## Supporting Evidence`` so it is
recorded as evidence only, never as the failure signature.

Matching heuristics (in order of preference), applied across **every** priority
and both triage tags so an identical signature is enhanced wherever it was
filed (SA-0MWOTZ17K005RH8P):
1. Exact test name match in title + incomplete status.
2. Title token overlap with test name AND matching stacktrace top-frame.
3. CI job URL or failing commit hash matches an incomplete issue.

If multiple candidates match, prefer the most recent. If ambiguity remains,
attach a comment to the most recent candidate and alert triage.
"""  # noqa: EXE001

import json
import re
import shlex
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any

#: Tags the triage helper scans. ``gate-artefact`` is retained in the scan so
#: legacy items are still matched across every priority (SA-0MWOTZ17K005RH8P);
#: no new gate-artefact items are created (SA-0MY9C05O1005X92B).
_TRIAGE_TAGS = ("test-failure", "gate-artefact")

#: Payload ``category`` value: ``test_failure`` is the default (a real
#: regression). A ``gate_artefact`` request is rejected (SA-0MY9C05O1005X92B).
CATEGORY_TEST_FAILURE = "test_failure"
CATEGORY_GATE_ARTEFACT = "gate_artefact"

_SKILLS_ROOT = Path(__file__).resolve().parents[2]
_SKILLS_ROOT_STR = str(_SKILLS_ROOT)
if _SKILLS_ROOT_STR in sys.path:
    sys.path.remove(_SKILLS_ROOT_STR)
sys.path.insert(0, _SKILLS_ROOT_STR)

from scripts.failure_notice import FailureNotice
from shared.test_infra import INFRA_NOTICE_CODE
from shared.work_item_ownership import resolve_creation_target
from test.scripts import gate_reason
from test_runner import canonicalize_quiet_pytest_command

# ---------------------------------------------------------------------------
# Phantom-verdict suppression (WL-0MVSPZ1FH000RWET)
# ---------------------------------------------------------------------------

#: Runner notice codes that identify a **phantom** verdict: the suite's
#: failures exist in no single commit because the executing checkout moved
#: while it ran (a sibling ``implement.py finish`` fast-forwarded local
#: ``dev``), so minting a critical ``test-failure`` item from that output is
#: noise (WL-0MVSPZ1FH000RWET AC3).
PHANTOM_NOTICE_CODES = frozenset({"state_changed_during_run"})

#: Runner notice codes that identify an **execution-environment** failure: the
#: suite could not be executed at all (a missing command, an empty command set,
#: or no detectable suite), so there is no verdict to triage. Minting (or
#: enhancing) a ``test-failure`` item — let alone a child of the item under
#: audit — from such a run is noise (SA-0MWZAUA3G002CRAF). Deliberately narrow:
#: codes such as ``suite_timeout`` and ``unparsed_failure`` are handled
#: elsewhere and must not be swallowed here.
EXECUTION_ENVIRONMENT_NOTICE_CODES = frozenset(
    {"command_not_found", "no_commands_executed", "no_suites_detected"}
)


def detect_phantom(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return suppression facts when *payload* is a known phantom verdict.

    Deliberately conservative (WL-0MVSPZ1FH000RWET AC3): suppression fires
    only on an **explicit** signal supplied by the runner, never on inferred
    similarity between outputs, so a genuine failure on a stable checkout can
    never be swallowed. Recognised signals, in order:

    * ``phantom: true`` — an explicit flag from a caller that already proved
      the verdict is mixed-tree (``phantom_reason`` is optional detail);
    * ``execution_environment: true`` — an explicit flag that the suite could
      not be executed at all (no verdict to triage, SA-0MWZAUA3G002CRAF);
    * ``notice_code`` in :data:`PHANTOM_NOTICE_CODES`;
    * ``notice_code`` in :data:`EXECUTION_ENVIRONMENT_NOTICE_CODES`;
    * a truthy ``state_changed_during_run`` notice emitted by
      :func:`test_cache.run_cached` / the test skill's aggregate.

    Args:
        payload: The triage request payload.

    Returns:
        ``{"reason": <str>, "notice_code": <str>}`` when the payload is a
        known phantom, or ``None`` to continue with normal triage.
    """
    if payload.get("phantom") is True:
        return {
            "reason": payload.get("phantom_reason")
            or "explicit phantom flag supplied by the caller",
            "notice_code": payload.get("notice_code") or "explicit_phantom",
        }
    if payload.get("execution_environment") is True:
        return {
            "reason": payload.get("execution_environment_reason")
            or "execution-environment failure (the suite could not be executed)",
            "notice_code": payload.get("notice_code") or "execution_environment",
        }
    notice_code = payload.get("notice_code")
    if notice_code in PHANTOM_NOTICE_CODES:
        return {
            "reason": f"runner notice {notice_code} (mixed-tree verdict)",
            "notice_code": notice_code,
        }
    if notice_code in EXECUTION_ENVIRONMENT_NOTICE_CODES:
        return {
            "reason": (
                f"runner notice {notice_code} (execution-environment failure; "
                "no verdict to triage)"
            ),
            "notice_code": notice_code,
        }
    if payload.get("state_changed_during_run"):
        return {
            "reason": (
                "the executing checkout moved mid-run "
                "(state_changed_during_run); the failures exist in no single tree"
            ),
            "notice_code": "state_changed_during_run",
        }
    return None


#: Runner notice codes that identify an **infrastructure** verdict: the suite
#: ran in an isolated worktree in which a dependency that the populated
#: checkout resolves is absent (SA-0MWQZGZ83001RSO6). Such a failure is an
#: artefact of the harness, not a product defect, so it must never mint (or
#: enhance) a ``test-failure`` item.
INFRA_NOTICE_CODES = frozenset({INFRA_NOTICE_CODE})


def detect_infrastructure(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return suppression facts when *payload* is an infrastructure verdict.

    Sibling of :func:`detect_phantom`, and deliberately equally conservative:
    suppression fires only on an **explicit** signal from the runner that
    already proved the failure is environmental (a dependency present in the
    populated checkout but missing from the isolated worktree). A genuine
    missing dependency — absent everywhere — is never suppressed. Recognised
    signals, in order:

    * ``infrastructure: true`` — an explicit flag from a caller that already
      proved environment causality (``infrastructure_reason`` is optional
      detail);
    * ``notice_code`` in :data:`INFRA_NOTICE_CODES`;
    * a truthy ``missing_dependency_in_worktree`` notice emitted by
      :func:`shared.test_infra.classify_infrastructure_failure`.

    Args:
        payload: The triage request payload.

    Returns:
        ``{"reason": <str>, "notice_code": <str>}`` when the payload is a
        known infrastructure verdict, or ``None`` to continue normal triage.
    """
    if payload.get("infrastructure") is True:
        return {
            "reason": payload.get("infrastructure_reason")
            or "explicit infrastructure flag supplied by the caller",
            "notice_code": payload.get("notice_code") or INFRA_NOTICE_CODE,
        }
    notice_code = payload.get("notice_code")
    if notice_code in INFRA_NOTICE_CODES:
        return {
            "reason": (
                f"runner notice {notice_code} "
                "(missing dependency inside an isolated worktree)"
            ),
            "notice_code": notice_code,
        }
    if payload.get("missing_dependency_in_worktree"):
        return {
            "reason": (
                "a dependency resolved by the populated checkout is missing "
                "from the isolated execution worktree (environmental, not a "
                "product failure)"
            ),
            "notice_code": INFRA_NOTICE_CODE,
        }
    return None


# ---------------------------------------------------------------------------
# Worker-transport stall suppression (PH-0MYBYCX8T003GE6T)
# ---------------------------------------------------------------------------

#: Notice code identifying a Vitest worker-transport (birpc) stall.
WORKER_TRANSPORT_STALL_NOTICE_CODE = "worker_transport_stall"

#: Notice code identifying a payload whose candidate test name is only a
#: dependency/Node-internal stack frame (the title guard).
DEPENDENCY_FRAME_TITLE_NOTICE_CODE = "dependency_frame_title"


def detect_worker_transport_stall(
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    """Return suppression facts when *payload* carries a birpc worker-transport stall.

    Sibling of :func:`detect_infrastructure` and deliberately equally narrow:
    the signature is read through the ONE detector the gate classifier owns —
    :func:`test.scripts.gate_reason.worker_transport_stall` — and never
    re-spelled here, so steering that detector steers triage. The triage
    payload's ``stack_trace``/``stdout_excerpt`` are adapted into the
    detector's ``stderr``/``stdout`` tail shape rather than re-matching the
    stall text. A genuine product frame in the tails keeps the payload a
    ``test_failure`` (the detector returns ``None``), so the suppression never
    hides a bug (PH-0MYBYCX8T003GE6T ACs 1-2).

    Args:
        payload: The triage request payload (flat or nested
            ``failure_signature``).

    Returns:
        ``{"reason": <str>, "notice_code": <str>}`` when the payload carries
        the worker-transport stall signature, or ``None`` to continue normal
        triage.
    """
    signature = payload.get("failure_signature") or {}
    result = {
        "stderr": payload.get("stack_trace") or signature.get("stack_trace", ""),
        "stdout": payload.get("stdout_excerpt")
        or signature.get("stdout_excerpt", ""),
    }
    stall = gate_reason.worker_transport_stall(result)
    if stall is None:
        return None
    return {
        "reason": (
            f"worker-transport stall ({stall}): birpc's worker RPC budget "
            "expired inside node_modules/vitest — infrastructure to re-run, "
            "not a code failure"
        ),
        "notice_code": WORKER_TRANSPORT_STALL_NOTICE_CODE,
    }


def _is_dependency_or_internal_frame(test_name: str) -> bool:
    """True when *test_name* is a dependency or Node-internal stack frame.

    Such a name is never a product test, and the rule is the gate
    classifier's own: :func:`test.scripts.gate_reason.is_dependency_or_internal_frame`
    covers both the ``node_modules/`` segment (vitest's dist frames) and the
    ``node:`` runtime specifier, so neither is re-spelled here. A
    ``[test-failure]`` item titled after either — e.g. the incident's
    ``[test-failure] node:internal/timers:…`` — is what the title guard
    suppresses (PH-0MYBYCX8T003GE6T AC3).
    """
    return bool(test_name) and gate_reason.is_dependency_or_internal_frame(
        test_name
    )


def detect_dependency_frame_title(
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    """Return suppression facts when the payload's test name is only a frame.

    Title guard (PH-0MYBYCX8T003GE6T AC3): a derived test name never comes
    from a ``node:internal/…`` or ``node_modules/vitest/…`` frame. A payload
    whose candidate ``test_name`` is such a frame is suppressed as
    infrastructure even without a stall tail, so no ``[test-failure]`` item
    can ever be minted (or enhanced) with a stack-frame title.
    """
    signature = payload.get("failure_signature") or {}
    test_name = payload.get("test_name") or signature.get("test_name") or ""
    if not _is_dependency_or_internal_frame(str(test_name)):
        return None
    return {
        "reason": (
            f"candidate test name {test_name!r} is a dependency/Node-internal "
            "stack frame, never a product test: suppressed instead of filing "
            "a [test-failure] item titled after a stack frame"
        ),
        "notice_code": DEPENDENCY_FRAME_TITLE_NOTICE_CODE,
    }


# ---------------------------------------------------------------------------
# WL CLI helpers
# ---------------------------------------------------------------------------


def run_wl(args: list[str]) -> str | None:
    """Run a wl CLI command and return stdout, or None on failure."""
    cmd = ["wl"] + args
    try:
        out = subprocess.check_output(cmd, encoding="utf-8", stderr=subprocess.PIPE)
        return out
    except Exception as exc:  # noqa: BLE001
        print(f"[triage] wl command failed: {' '.join(cmd)}: {exc}", file=sys.stderr)
        return None


def _with_worklog_dir(
    args: list[str], worklog_dir: str | None
) -> list[str]:
    """Target the owning store by appending ``--worklog-dir`` when resolved.

    ``wl`` accepts its global ``--worklog-dir`` option on every subcommand;
    appending keeps the subcommand first in the argument list (the shape the
    triage helpers and their tests build on).
    """
    if not worklog_dir:
        return args
    return [*args, "--worklog-dir", str(worklog_dir)]


def list_critical_issues(worklog_dir: str | None = None) -> list[dict[str, Any]]:
    """List incomplete triage issues across **every** priority.

    Queries the owning store when *worklog_dir* is supplied (resolved by
    :func:`shared.work_item_ownership.resolve_creation_target`).

    The heuristics only accept ``open``/``in_progress`` items
    (:func:`_is_incomplete`), so the query filters by those statuses directly
    (SA-0MSPPI2FL005UQCR).

    The query deliberately does **not** filter on priority
    (SA-0MWOTZ17K005RH8P): filtering on ``--priority critical`` made the match
    heuristics blind to an identical signature already filed on a
    ``high``-priority item, so every recurrence created a duplicate. It also
    unions both triage tags (:data:`_TRIAGE_TAGS`) so a signature filed as
    either a ``test-failure`` or a legacy ``gate-artefact`` item is matched. A
    row carrying both tags is returned by both tag queries, so results are
    de-duplicated by id.
    """
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for status in ("open", "in-progress"):
        for tag in _TRIAGE_TAGS:
            out = run_wl(_with_worklog_dir([
                "list", "--tags", tag, "--status", status, "--json",
            ], worklog_dir))
            if not out:
                continue
            try:
                data = json.loads(out)
            except Exception as exc:  # noqa: BLE001 -- triage is best-effort; swallow to keep the scan resilient
                print(f"[triage] wl list parse failed: {exc}", file=sys.stderr)
                continue
            # wl list may return {"workItems": [...]}, {"items": [...]} or a bare list
            if isinstance(data, dict):
                batch = data.get("workItems") or data.get("items") or []
                if not isinstance(batch, list):
                    batch = []
            elif isinstance(data, list):
                batch = data
            else:
                batch = []
            for item in batch:
                item_id = _get_id(item)
                if item_id and item_id in seen_ids:
                    continue
                if item_id:
                    seen_ids.add(item_id)
                items.append(item)
    return items


def create_issue(
    title: str,
    body: str,
    parent_id: str | None = None,
    *,
    tags: tuple[str, ...] = ("test-failure",),
    priority: str = "critical",
    worklog_dir: str | None = None,
) -> dict[str, Any] | None:
    """Create a triage work item via wl create in the owning store.

    Ownership is resolved through the shared
    :func:`shared.work_item_ownership.resolve_creation_target` helper (a child
    under *parent_id* inherits the parent item's repository) and passed as
    ``--worklog-dir``; unresolved ownership falls back to the current
    repository's store with a warning. If parent_id is provided, the created
    issue will be a child of the parent. *tags*/*priority* default to a real
    regression (critical ``test-failure``).
    """
    if worklog_dir is None:
        owner = resolve_creation_target(parent_id=parent_id)
        worklog_dir = (
            str(owner.worklog_dir) if owner.worklog_dir is not None else None
        )
    args = [
        "create",
        "--title",
        title,
        "--description",
        body,
        "--priority",
        priority,
        "--tags",
        ",".join(tags),
        "--issue-type",
        "bug",
        "--stage",
        "intake_complete",
    ]
    if parent_id:
        args.extend(["--parent", parent_id])
    args.append("--json")
    out = run_wl(_with_worklog_dir(args, worklog_dir))
    if not out:
        return None
    try:
        return json.loads(out)
    except Exception:  # noqa: BLE001
        return None


def add_comment(
    issue_id: str, comment: str, *, worklog_dir: str | None = None
) -> None:
    """Attach a comment to an existing work item in the owning store."""
    run_wl(
        _with_worklog_dir(
            [
                "comment",
                "add",
                issue_id,
                "--comment",
                comment,
                "--author",
                "triage-bot",
                "--json",
            ],
            worklog_dir,
        )
    )


def add_dependency(
    parent_id: str, child_id: str, *, worklog_dir: str | None = None
) -> None:
    """Add a blocking dependency: parent depends on child being completed.

    This ensures the parent work item cannot be closed until the child
    (test-failure fix) is completed. Targets the owning store when
    *worklog_dir* is supplied.
    """
    run_wl(
        _with_worklog_dir(
            ["dep", "add", parent_id, child_id, "--json"], worklog_dir
        )
    )


# ---------------------------------------------------------------------------
# Telemetry (lightweight: emit JSON events to stderr)
# ---------------------------------------------------------------------------


def emit_event(event_name: str, data: dict[str, Any]) -> None:
    """Emit a telemetry event to stderr as a JSON line."""
    payload = {"event": event_name, **data}
    print(json.dumps(payload), file=sys.stderr)


# ---------------------------------------------------------------------------
# Template rendering
# ---------------------------------------------------------------------------


def render_template(
    test_name: str,
    stdout_excerpt: str,
    stack_trace: str,
    commit_hash: str | None,
    ci_url: str | None,
    owner_info: dict[str, Any],
    supporting_evidence: list[str] | None = None,
) -> str:
    """Render the test-failure template with provided evidence.

    *supporting_evidence* is additive (default ``None``): a genuinely mixed
    verification's cache-gap entries are listed under ``## Supporting
    Evidence`` so they are recorded without ever becoming the failure
    signature (SA-0MX2HBO4E009UWGO AC2).
    """
    commit_line = commit_hash or "(not available)"
    ci_line = ci_url or "(not available)"
    owner_line = f"{owner_info.get('assignee', 'Build')} (confidence: {owner_info.get('confidence', 0.0)}, reason: {owner_info.get('reason', 'unknown')})"

    # Truncate stdout excerpt to 1k characters per template spec
    excerpt = stdout_excerpt[:1000] if stdout_excerpt else "(no output captured)"
    support_block = ""
    if supporting_evidence:
        support_lines = "\n".join(
            f"- {line}" for line in supporting_evidence if line
        )
        if support_lines:
            support_block = f"\n## Supporting Evidence\n\n{support_lines}\n"

    checkout_step = (
        f"git checkout {commit_hash}" if commit_hash else "git checkout <commit-hash>"
    )
    quiet_test_cmd = canonicalize_quiet_pytest_command(
        f"pytest -k {shlex.quote(test_name)}"
    )

    return f"""## Failure Signature

- Test name: {test_name}
- Failing commit: {commit_line}
- CI job: {ci_line}

## Evidence

- Short stderr/stdout excerpt (first 1k characters):

```
{excerpt}
```
{support_block}
## Steps To Reproduce

1. Checkout the commit: `{checkout_step}`
2. Run the failing test: `{quiet_test_cmd}` (or equivalent command)
3. Capture full logs and attach to the work item

## Impact

Failing test detected by agent during automated run. May block PR creation for the agent's current work item.

## Acceptance Criteria

1. The test `{test_name}` passes when run against the latest `dev`.
2. All related documentation is updated to reflect the changes.
3. Full project test suite passes with the new changes.

## Suggested Triage Steps

1. Verify flakiness: rerun CI/test locally once.
2. If reproducible, assign to `Build` and route for triage.
3. If flaky, tag `flaky` and route to flaky-test queue.

## Suspected Owner

{owner_line}

## Links

- Runbook: skill/triage/resources/runbook-test-failure.md
- CI artifacts: {ci_line}
"""


# ---------------------------------------------------------------------------
# Matching heuristics
# ---------------------------------------------------------------------------


def _get_status(item: dict[str, Any]) -> str:
    """Extract status from a work item dict (handles nested workItem)."""
    status = item.get("status") or (item.get("workItem") or {}).get("status", "")
    return status.lower().replace("-", "_")


def _get_id(item: dict[str, Any]) -> str | None:
    """Extract the work item id."""
    return item.get("id") or (item.get("workItem") or {}).get("id")


def _get_field(item: dict[str, Any], field: str) -> str:
    """Extract a string field from item or nested workItem."""
    return item.get(field, "") or (item.get("workItem") or {}).get(field, "") or ""


def _is_incomplete(item: dict[str, Any]) -> bool:
    """True if the work item is open or in_progress."""
    return _get_status(item) in ("open", "in_progress")


def _updated_at(item: dict[str, Any]) -> str:
    """Return updatedAt for sorting (most recent first)."""
    return _get_field(item, "updatedAt") or _get_field(item, "createdAt") or ""


def _tokenize(text: str) -> set:
    """Split text into lowercase alphanumeric tokens (split on underscores too)."""
    # First extract word-like sequences, then split on underscores
    raw = re.findall(r"[a-z0-9_]+", text.lower())
    tokens = set()
    for r in raw:
        for part in r.split("_"):
            if part:
                tokens.add(part)
    return tokens


def _extract_top_frame(stack_trace: str) -> str | None:
    """Extract the top frame filename from a stack trace (Python-style)."""
    # Match  File "path/to/file.py", line N  or similar
    match = re.search(r'File "([^"]+)"', stack_trace)
    if match:
        return match.group(1)
    # Fallback: first line that looks like a file path
    for line in stack_trace.splitlines():
        m = re.search(r"([a-zA-Z0-9_/\\.-]+\.(py|js|ts|go|rs))", line)
        if m:
            return m.group(1)
    return None


def match_heuristic_1(candidates: list[dict], test_name: str) -> dict | None:
    """Heuristic 1: Exact test name match in title or body."""
    matches = []
    for c in candidates:
        if not _is_incomplete(c):
            continue
        title = _get_field(c, "title")
        body = _get_field(c, "description")
        if test_name and (test_name in title or test_name in body):
            matches.append(c)
    if not matches:
        return None
    # Prefer most recent
    matches.sort(key=_updated_at, reverse=True)
    return matches[0]


def match_heuristic_2(
    candidates: list[dict], test_name: str, stack_trace: str
) -> dict | None:
    """Heuristic 2: Title token overlap + matching stacktrace top-frame."""
    if not stack_trace:
        return None
    top_frame = _extract_top_frame(stack_trace)
    if not top_frame:
        return None
    test_tokens = _tokenize(test_name) if test_name else set()
    if not test_tokens:
        return None

    matches = []
    for c in candidates:
        if not _is_incomplete(c):
            continue
        title_tokens = _tokenize(_get_field(c, "title"))
        overlap = test_tokens & title_tokens
        if len(overlap) < max(1, len(test_tokens) * 0.5):
            continue
        # Check if top frame appears in body
        body = _get_field(c, "description")
        if top_frame in body:
            matches.append(c)

    if not matches:
        return None
    matches.sort(key=_updated_at, reverse=True)
    return matches[0]


def match_heuristic_3(
    candidates: list[dict], commit_hash: str | None, ci_url: str | None
) -> dict | None:
    """Heuristic 3: CI job URL or failing commit hash match."""
    if not commit_hash and not ci_url:
        return None

    matches = []
    for c in candidates:
        if not _is_incomplete(c):
            continue
        body = _get_field(c, "description")
        title = _get_field(c, "title")
        text = title + " " + body
        if commit_hash and commit_hash in text or ci_url and ci_url in text:
            matches.append(c)

    if not matches:
        return None
    matches.sort(key=_updated_at, reverse=True)
    return matches[0]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def check_or_create(payload: dict[str, Any]) -> dict[str, Any]:
    """Core logic: search for or create a critical test-failure issue.

    Returns a structured dict with issueId, created, matchedId, reason.

    Supports parent_work_item_id to create child work items for test failures.

    Ownership: the item is created in the repository whose code its acceptance
    criteria will change (see ``docs/dev/work-item-ownership.md``); the owning
    store is resolved through
    :func:`shared.work_item_ownership.resolve_creation_target` (a child
    created under ``--parent`` inherits the parent item's repository) and
    passed as ``--worklog-dir``; `discovered-from:<origin-id>` records
    cross-repository provenance.
    """
    # Suppression runs before any lookup or creation: a mixed-tree verdict or
    # an execution-environment failure must never mint (or enhance) a critical
    # test-failure item, and the suppression reason is returned so the caller
    # can record it (WL-0MVSPZ1FH000RWET AC3, SA-0MWZAUA3G002CRAF). A
    # ``test-failure`` item is never parented to the item under audit.
    phantom = detect_phantom(payload)
    if phantom is not None:
        emit_event(
            "triage.issue.suppressed",
            {
                "testName": payload.get("test_name"),
                "reason": phantom["reason"],
                "noticeCode": phantom["notice_code"],
            },
        )
        return {
            "suppressed": True,
            "created": False,
            "issueId": None,
            "matchedId": None,
            "reason": f"suppressed_phantom ({phantom['reason']})",
            "notice_code": phantom["notice_code"],
        }

    # Infrastructure suppression runs immediately after phantom suppression and
    # still before any lookup or creation: a failure proven to be an artefact of
    # an isolated execution worktree must never mint (or enhance) a critical
    # test-failure item (SA-0MWQZGZ83001RSO6).
    infrastructure = detect_infrastructure(payload)
    if infrastructure is not None:
        emit_event(
            "triage.issue.suppressed",
            {
                "testName": payload.get("test_name"),
                "reason": infrastructure["reason"],
                "noticeCode": infrastructure["notice_code"],
            },
        )
        return {
            "suppressed": True,
            "created": False,
            "issueId": None,
            "matchedId": None,
            "reason": f"suppressed_infrastructure ({infrastructure['reason']})",
            "notice_code": infrastructure["notice_code"],
        }

    # Worker-transport stall suppression (PH-0MYBYCX8T003GE6T): a birpc
    # worker-transport stall is infrastructure the gate classifier already
    # owns; the one detector reads the signature so triage never re-spells it.
    # Still before any lookup or creation, so a stall never mints (or
    # enhances) a critical test-failure item.
    stall = detect_worker_transport_stall(payload)
    if stall is not None:
        emit_event(
            "triage.issue.suppressed",
            {
                "testName": payload.get("test_name"),
                "reason": stall["reason"],
                "noticeCode": stall["notice_code"],
            },
        )
        return {
            "suppressed": True,
            "created": False,
            "issueId": None,
            "matchedId": None,
            "reason": f"suppressed_infrastructure ({stall['reason']})",
            "notice_code": stall["notice_code"],
        }

    # Title guard (PH-0MYBYCX8T003GE6T AC3): a candidate test name that is
    # only a dependency/Node-internal stack frame is suppressed instead of
    # filed, so a ``[test-failure] node:internal/timers:…`` item can never be
    # minted (or enhanced) with a stack-frame title.
    title_guard = detect_dependency_frame_title(payload)
    if title_guard is not None:
        emit_event(
            "triage.issue.suppressed",
            {
                "testName": payload.get("test_name"),
                "reason": title_guard["reason"],
                "noticeCode": title_guard["notice_code"],
            },
        )
        return {
            "suppressed": True,
            "created": False,
            "issueId": None,
            "matchedId": None,
            "reason": f"suppressed_infrastructure ({title_guard['reason']})",
            "notice_code": title_guard["notice_code"],
        }

    # Parse input — support both flat and nested failure_signature formats
    sig = payload.get("failure_signature", {})
    test_name = payload.get("test_name") or sig.get("test_name")
    stdout_excerpt = payload.get("stdout_excerpt") or sig.get("stdout_excerpt", "")
    stack_trace = payload.get("stack_trace") or sig.get("stack_trace", "")
    commit_hash = payload.get("commit_hash") or sig.get("commit_hash")
    ci_url = payload.get("ci_url") or sig.get("ci_url")
    parent_work_item_id = payload.get("parent_work_item_id")
    discovered_from_work_item_id = payload.get("discovered_from_work_item_id")
    supporting_evidence = payload.get("supporting_evidence") or []
    category = payload.get("category") or CATEGORY_TEST_FAILURE
    if category == CATEGORY_GATE_ARTEFACT:
        # Cache-miss gate artefacts are recorded as a ledger line plus a
        # reporting-item comment, never filed as work items
        # (SA-0MY9C05O1005X92B).
        return {
            "error": (
                "gate_artefact category is no longer filed as a work item: "
                "cache-miss refusals are recorded as a ledger line and a "
                "comment on the reporting item"
            )
        }
    if category != CATEGORY_TEST_FAILURE:
        # Unknown categories fail safe as a real test failure rather than
        # silently dropping the evidence.
        category = CATEGORY_TEST_FAILURE

    if not test_name:
        return {"error": "test_name is required"}

    # Resolve the owning store once: a parented item inherits the parent's
    # repository; unresolved ownership falls back safely to the current repo.
    owner = resolve_creation_target(
        parent_id=parent_work_item_id or discovered_from_work_item_id
    )
    worklog_dir = (
        str(owner.worklog_dir) if owner.worklog_dir is not None else None
    )

    # Fetch candidates
    candidates = list_critical_issues(worklog_dir=worklog_dir)

    # Run heuristics in order
    heuristic_name = None
    match = match_heuristic_1(candidates, test_name)
    if match:
        heuristic_name = "exact_test_name"
    if not match:
        match = match_heuristic_2(candidates, test_name, stack_trace)
        if match:
            heuristic_name = "token_overlap_stacktrace"
    if not match:
        match = match_heuristic_3(candidates, commit_hash, ci_url)
        if match:
            heuristic_name = "commit_or_ci_url"

    if match:
        issue_id = _get_id(match)
        # Enhance existing issue with new evidence. The evidence comment and
        # any dependency edge are recorded before the stage advance so the
        # item never leaves idea without the evidence that motivated the
        # advance (SA-0MXN5YIFL000KFNW).
        comment_lines = ["Additional evidence from triage helper:"]
        if stdout_excerpt:
            comment_lines += [
                "",
                "stdout excerpt:",
                "```",
                stdout_excerpt[:1000],
                "```",
            ]
        if stack_trace:
            comment_lines += ["", "Stack trace:", "```", stack_trace, "```"]
        if commit_hash:
            comment_lines.append(f"\nFailing commit: {commit_hash}")
        add_comment(
                issue_id, "\n".join(comment_lines), worklog_dir=worklog_dir
            )

        # If parent_work_item_id is provided, add dependency so the existing
        # issue blocks the parent work item (ensures it gets fixed)
        if parent_work_item_id:
            add_dependency(
                parent_work_item_id, issue_id, worklog_dir=worklog_dir
            )
            emit_event(
                "triage.issue.blocking_child",
                {"issueId": issue_id, "parentWorkItemId": parent_work_item_id, "heuristic": heuristic_name}
            )
        else:
            emit_event(
                "triage.issue.enhanced", {"issueId": issue_id, "heuristic": heuristic_name}
            )

        # Advance stage to intake_complete LAST — the evidence comment and the
        # dependency edge are both recorded before the item leaves idea (AC2).
        current_stage = _get_field(match, "stage")
        if not current_stage or current_stage == "idea":
            run_wl(_with_worklog_dir(
                ["update", issue_id, "--stage", "intake_complete", "--json"],
                worklog_dir,
            ))

        return {
            "issueId": issue_id,
            "created": False,
            "matchedId": issue_id,
            "reason": f"matched_existing ({heuristic_name})",
        }

    # No match — create a new issue using the test-failure template.
    owner_info = {
        "assignee": "Build",
        "confidence": 0.0,
        "reason": "no owner inference available",
    }
    title = f"[test-failure] {test_name} — failing test"
    body = render_template(
        test_name=test_name,
        stdout_excerpt=stdout_excerpt,
        stack_trace=stack_trace,
        commit_hash=commit_hash,
        ci_url=ci_url,
        owner_info=owner_info,
        supporting_evidence=supporting_evidence,
    )
    tags = ("test-failure",)
    priority = "critical"

    if discovered_from_work_item_id:
        # Non-blocking provenance link (SA-0MX2HBO4E009UWGO AC3): the item was
        # discovered while working the referenced item, not parented to it.
        body = (
            f"{body.rstrip()}\n\n## Discovered From\n\n"
            f"- discovered-from: {discovered_from_work_item_id}\n"
        )

    created = create_issue(
        title,
        body,
        parent_id=parent_work_item_id,
        tags=tags,
        priority=priority,
        worklog_dir=worklog_dir,
    )
    if not created:
        return {"error": "failed to create issue via wl create"}

    new_id = None
    if isinstance(created, dict):
        new_id = created.get("id") or (created.get("workItem") or {}).get("id")

    emit_event(
        "triage.issue.created",
        {"issueId": new_id, "testName": test_name, "category": category},
    )
    return {
        "issueId": new_id,
        "created": True,
        "reason": "created_new",
        "category": category,
    }


def main():
    try:
        _main()
    except Exception as exc:  # noqa: BLE001
        notice = FailureNotice(
            script_name="check_or_create.py",
            reason=f"Unhandled exception: {exc}",
            stderr_context=traceback.format_exc(),
        )
        print(notice.wrap(
            f"An unexpected error occurred: {exc}"
        ))
        sys.exit(2)


def _main():
    if len(sys.argv) < 2:
        err = json.dumps({"error": "expected JSON argument"})
        notice = FailureNotice(
            script_name="check_or_create.py",
            reason="Missing JSON argument",
        )
        print(notice.wrap(err))
        sys.exit(2)
    try:
        payload = json.loads(sys.argv[1])
    except Exception:  # noqa: BLE001
        err = json.dumps({"error": "invalid JSON"})
        notice = FailureNotice(
            script_name="check_or_create.py",
            reason="Invalid JSON argument",
            stderr_context=traceback.format_exc(),
        )
        print(notice.wrap(err))
        sys.exit(2)

    result = check_or_create(payload)
    if "error" in result:
        notice = FailureNotice(
            script_name="check_or_create.py",
            reason=result["error"],
        )
        print(notice.wrap(json.dumps(result)))
        sys.exit(2)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
