#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MYC0KGIS002KRU0
# smell: formatting
# severity: high
# description: Module level import not at top of file
# -->
"""Early-warning drift check for unreleased work-item claims (SA-0MXQ494MI000JBS8).

Two drift classes are reported (read-only — this check never mutates a work
item):

(a) ``stale_dispatcher_claim_no_live_evidence`` — an ``in-progress`` item
    carrying a **dispatcher-family** assignee (``Implement (D)``, ``Audit (D)``,
    ... or the legacy ``dispatcher`` literal) whose claim is older than a
    configurable threshold (default 30 minutes) and which has neither a
    matching live herdr pane (an item id in a live pane's label/title) nor a
    live per-item claim lock (``<worklog>/locks/child-<id>.lock`` held by the
    kernel ``flock`` or recording a live PID).

(b) ``no_dispatch_comment`` — a non-terminal item carrying a non-empty
    ``assignee`` and no dispatch/start trace comment at all (the "4 of 133"
    case where a claim existed with no record of who started it).

The dispatcher-family predicate is imported from
``skill/shared/claim_release.py`` (the single Python source of truth), so this
check can never drift from the release backstops.

Fail-open design:

* an unreadable worklog store reports ``skipped`` (exit 0), matching
  ``scripts/check_start_on_holds.py``;
* an unavailable pane inventory (``herdr pane list`` failed) suppresses only
  the pane-dependent class — the check never guesses "no pane";
* an ambiguous claim-lock probe is treated as a live holder (no finding).

Claim age uses Worklog's dedicated ``claimedAt`` field. On a store that does
not expose it yet (pre-migration) the check falls back to the later of
``activityAt`` / ``updatedAt`` and reports ``age_source`` per flag; that
legacy clock can be reset by a sync merge, so the fallback can under-report
but never over-reports.

Exit codes: 0 OK (or skipped), 1 findings reported, 2 usage/script error.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SKILLS_ROOT = Path(__file__).resolve().parents[1] / "skill"
if str(_SKILLS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SKILLS_ROOT))

from shared.claim_release import TERMINAL_STATUSES, is_dispatcher_assignee

#: Work item that owns this check.
WORK_ITEM_ID = "SA-0MXQ494MI000JBS8"

#: Name emitted in the JSON/hygiene output.
CHECK_NAME = "claim_drift"

#: Default age threshold (minutes) for the pane/lock drift class.
DEFAULT_MAX_AGE_MINUTES = 30

#: Reason codes.
REASON_STALE_DISPATCHER_CLAIM = "stale_dispatcher_claim_no_live_evidence"
REASON_NO_DISPATCH_COMMENT = "no_dispatch_comment"

#: Comment-text markers that count as a dispatch/start trace. A claim backed by
#: a herdr downtime dispatch, an implement session start, or any other skill's
#: session-logging marker is not "undocumented".
DISPATCH_COMMENT_MARKERS = (
    "auto-dispatched",
    "running /skill:",
    "implementation started",
    "session start",
    "session id:",
)

#: Same shape as ContextHub's ``WORK_ITEM_ID_REGEX`` (pane-label.ts): a
#: prefix, a dash, and at least six alphanumeric characters.
_WORK_ITEM_ID_RE = re.compile(r"[A-Z][A-Z0-9]*-[0-9A-Z]{6,}")

_TERMINAL_STATUSES = {status.casefold() for status in TERMINAL_STATUSES}

#: Pane agent statuses that mean the agent session has ended.
_TERMINAL_AGENT_STATUSES = {"done", "exited"}


class WorklogUnavailable(RuntimeError):
    """The worklog store could not be read (fail-open -> ``skipped``)."""


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def parse_instant(value: Any) -> datetime | None:
    """Parse an ISO-8601 instant, normalising to UTC (``None`` when invalid)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _normalise_status(status: Any) -> str:
    return str(status or "").strip().casefold()


def _comment_texts(comments: Iterable[Any]) -> Iterable[str]:
    for comment in comments:
        if isinstance(comment, str):
            yield comment
        elif isinstance(comment, Mapping):
            yield str(comment.get("comment", ""))
        else:  # pragma: no cover - defensive
            continue


def has_dispatch_comment(comments: Iterable[Any]) -> bool:
    """True when any comment carries a dispatch/start trace marker."""
    for text in _comment_texts(comments):
        folded = text.casefold()
        if any(marker in folded for marker in DISPATCH_COMMENT_MARKERS):
            return True
    return False


def extract_work_item_ids(text: Any) -> set[str]:
    """Every work-item-id-shaped token in *text*."""
    if not isinstance(text, str) or not text:
        return set()
    return set(_WORK_ITEM_ID_RE.findall(text))


def _pane_records(payload: Any) -> list[Mapping[str, Any]] | None:
    """Accept the herdr envelope, ``{panes: [...]}`` or a bare array."""
    if isinstance(payload, Mapping):
        for key in ("result", "data"):
            nested = payload.get(key)
            if isinstance(nested, Mapping) and isinstance(nested.get("panes"), list):
                return [p for p in nested["panes"] if isinstance(p, Mapping)]
        panes = payload.get("panes")
        if isinstance(panes, list):
            return [p for p in panes if isinstance(p, Mapping)]
        return None
    if isinstance(payload, list):
        return [p for p in payload if isinstance(p, Mapping)]
    return None


def live_pane_item_ids(payload: Any) -> set[str] | None:
    """Work-item ids carried by LIVE agent panes in a pane-list payload.

    A pane is live when it hosts an agent (``agent`` non-empty) whose status is
    not ``done`` / ``exited`` — the shared ContextHub liveness predicate. The
    item id is scanned from the pane's ``label`` and titles.
    """
    records = _pane_records(payload)
    if records is None:
        return None
    ids: set[str] = set()
    for record in records:
        agent = record.get("agent")
        if not isinstance(agent, str) or not agent.strip():
            continue
        status = str(record.get("agent_status") or record.get("agentStatus") or "")
        if status.strip().casefold() in _TERMINAL_AGENT_STATUSES:
            continue
        for field in ("label", "terminal_title", "terminal_title_stripped"):
            ids.update(extract_work_item_ids(record.get(field)))
    return ids


def claim_age_minutes(
    item: Mapping[str, Any], *, now: datetime
) -> tuple[float | None, str | None]:
    """Return ``(age_minutes, age_source)`` for a claimed item.

    Prefers Worklog's dedicated ``claimedAt``; falls back to the later of
    ``activityAt`` / ``updatedAt`` when the store does not expose it.
    """
    claimed_at = parse_instant(item.get("claimedAt"))
    if claimed_at is not None:
        return max(0.0, (now - claimed_at).total_seconds() / 60.0), "claimedAt"
    legacy: list[tuple[datetime, str]] = []
    for key in ("activityAt", "updatedAt"):
        parsed = parse_instant(item.get(key))
        if parsed is not None:
            legacy.append((parsed, key))
    if not legacy:
        return None, None
    latest, source = max(legacy, key=lambda pair: pair[0])
    return max(0.0, (now - latest).total_seconds() / 60.0), source


# ---------------------------------------------------------------------------
# Live claim-lock probe
# ---------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def probe_live_lock(locks_dir: Path | None, item_id: str) -> bool | None:
    """Whether ``child-<id>.lock`` is held by a live claim holder.

    Returns ``True`` when the kernel ``flock`` is held or the recorded pid is
    alive, ``False`` when the file is absent or provably stale, and ``None``
    when the probe is ambiguous (the caller fails open and suppresses a
    finding).
    """
    if locks_dir is None:
        return False
    path = locks_dir / f"child-{item_id}.lock"
    try:
        if not path.is_file():
            return False
    except OSError:
        return None
    try:
        handle = open(path, "r", encoding="utf-8")
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return None
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            try:
                raw = handle.read()
            except OSError:
                return None
            if not raw.strip():
                return False
            try:
                metadata = json.loads(raw)
            except ValueError:
                return None
            pid = metadata.get("pid") if isinstance(metadata, Mapping) else None
            if isinstance(pid, int) and pid > 0 and _pid_alive(pid):
                return True
            return False
    finally:
        handle.close()


# ---------------------------------------------------------------------------
# Pure evaluation
# ---------------------------------------------------------------------------


def evaluate_drift(
    items: Sequence[Mapping[str, Any]],
    comments_by_id: Mapping[str, Sequence[Any]],
    *,
    now: datetime,
    max_age_minutes: int = DEFAULT_MAX_AGE_MINUTES,
    live_pane_ids: Iterable[str] = (),
    live_lock_ids: Iterable[str] = (),
    panes_available: bool = True,
) -> list[dict[str, Any]]:
    """Return one flag per drift finding (never mutates anything)."""
    panes = set(live_pane_ids)
    locks = set(live_lock_ids)
    flags: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        item_id = str(item.get("id") or "")
        if not item_id:
            continue
        status = _normalise_status(item.get("status"))
        if status in _TERMINAL_STATUSES:
            continue
        assignee = str(item.get("assignee") or "").strip()
        if not assignee:
            continue

        reasons: list[str] = []
        if not has_dispatch_comment(comments_by_id.get(item_id, ())):
            reasons.append(REASON_NO_DISPATCH_COMMENT)

        age: float | None = None
        age_source: str | None = None
        if (
            status == "in-progress"
            and is_dispatcher_assignee(assignee)
            and panes_available
        ):
            age, age_source = claim_age_minutes(item, now=now)
            if (
                age is not None
                and age > max_age_minutes
                and item_id not in panes
                and item_id not in locks
            ):
                reasons.append(REASON_STALE_DISPATCHER_CLAIM)

        if not reasons:
            continue
        flags.append(
            {
                "id": item_id,
                "title": str(item.get("title") or ""),
                "status": str(item.get("status") or ""),
                "stage": str(item.get("stage") or ""),
                "assignee": assignee,
                "age_minutes": round(age, 2) if age is not None else None,
                "age_source": age_source,
                "reasons": reasons,
            }
        )
    return flags


# ---------------------------------------------------------------------------
# Store / pane readers
# ---------------------------------------------------------------------------


def _run_wl(
    args: Sequence[str],
    *,
    repo_root: Path,
    worklog_dir: Path | None,
    timeout: float = 60.0,
) -> Any:
    command = ["wl", *args]
    if worklog_dir is not None:
        command.extend(["--worklog-dir", str(worklog_dir)])
    command.append("--json")
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(repo_root),
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorklogUnavailable(f"cannot run wl: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise WorklogUnavailable(f"wl exited {proc.returncode}: {detail}")
    try:
        return json.loads(proc.stdout or "")
    except ValueError as exc:
        raise WorklogUnavailable("wl produced unreadable JSON") from exc


def _read_panes(panes_file: Path | None) -> set[str] | None:
    if panes_file is not None:
        try:
            payload = json.loads(panes_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return live_pane_item_ids(payload)
    try:
        proc = subprocess.run(
            ["herdr", "pane", "list"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        payload = json.loads(proc.stdout or "")
    except ValueError:
        return None
    return live_pane_item_ids(payload)


def collect_flags(
    *,
    repo_root: Path,
    worklog_dir: Path | None,
    locks_dir: Path | None,
    panes_file: Path | None,
    now: datetime,
    max_age_minutes: int = DEFAULT_MAX_AGE_MINUTES,
) -> dict[str, Any]:
    """Read the store and return the drift report payload."""
    listed = _run_wl(
        ["list", "--include-not-started"],
        repo_root=repo_root,
        worklog_dir=worklog_dir,
    )
    items = listed.get("workItems", []) if isinstance(listed, Mapping) else []
    if not isinstance(items, list):
        raise WorklogUnavailable("wl list returned no workItems array")

    candidates = [
        item
        for item in items
        if isinstance(item, Mapping)
        and str(item.get("assignee") or "").strip()
        and _normalise_status(item.get("status")) not in _TERMINAL_STATUSES
    ]

    comments_by_id: dict[str, Sequence[Any]] = {}
    for item in candidates:
        item_id = str(item.get("id") or "")
        if not item_id:
            continue
        comments = _run_wl(
            ["comment", "list", item_id],
            repo_root=repo_root,
            worklog_dir=worklog_dir,
            timeout=30.0,
        )
        if isinstance(comments, Mapping):
            comments_by_id[item_id] = comments.get("comments", [])

    pane_ids = _read_panes(panes_file)
    panes_available = pane_ids is not None
    live_panes = pane_ids or set()

    if locks_dir is None:
        base = worklog_dir if worklog_dir is not None else repo_root / ".worklog"
        locks_dir = base / "locks"

    live_locks: set[str] = set()
    for item in candidates:
        item_id = str(item.get("id") or "")
        if not item_id:
            continue
        if _normalise_status(item.get("status")) != "in-progress":
            continue
        if not is_dispatcher_assignee(item.get("assignee")):
            continue
        if not panes_available:
            continue
        age, _ = claim_age_minutes(item, now=now)
        if age is None or age <= max_age_minutes or item_id in live_panes:
            continue
        verdict = probe_live_lock(locks_dir, item_id)
        # Fail-open: an ambiguous probe (None) is treated as a live holder.
        if verdict is not False:
            live_locks.add(item_id)

    flags = evaluate_drift(
        items,
        comments_by_id,
        now=now,
        max_age_minutes=max_age_minutes,
        live_pane_ids=live_panes,
        live_lock_ids=live_locks,
        panes_available=panes_available,
    )
    return {
        "flags": flags,
        "panes_available": panes_available,
        "locks_dir": str(locks_dir),
    }


def _format_human(flags: Sequence[Mapping[str, Any]]) -> str:
    if not flags:
        return "✓ No claim drift found."
    lines = [f"⚠ {len(flags)} claim drift finding(s):"]
    for flag in flags:
        reasons = ", ".join(flag["reasons"])
        lines.append(
            f"  - {flag['id']} \"{flag['title']}\" assignee={flag['assignee']!r} "
            f"status={flag['status']} age={flag['age_minutes']}m [{reasons}]"
        )
    lines.append(
        "  Release an orphaned claim with `wl update <id> --assignee \"\"`."
    )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Report claim drift: stale dispatcher claims with no live pane or "
            "lock, and assigned items with no dispatch comment."
        ),
    )
    parser.add_argument(
        "--repo-root", default=None,
        help="Repository root to run wl from (default: current directory).",
    )
    parser.add_argument(
        "--worklog-dir", default=None,
        help="Explicit .worklog directory (passed through to wl).",
    )
    parser.add_argument(
        "--max-age-minutes", type=int, default=DEFAULT_MAX_AGE_MINUTES,
        help=(
            "Age threshold in minutes for the pane/lock drift class "
            f"(default: {DEFAULT_MAX_AGE_MINUTES})."
        ),
    )
    parser.add_argument(
        "--now", default=None,
        help="ISO-8601 instant to evaluate against (default: now, UTC).",
    )
    parser.add_argument(
        "--panes-file", default=None,
        help="Read a herdr pane-list JSON payload from this file instead of calling herdr.",
    )
    parser.add_argument(
        "--locks-dir", default=None,
        help="Override the claim-lock directory (default: <worklog>/locks).",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    now = parse_instant(args.now) if args.now else None
    if now is None:
        now = datetime.now(timezone.utc)
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd()
    worklog_dir = Path(args.worklog_dir) if args.worklog_dir else None
    locks_dir = Path(args.locks_dir) if args.locks_dir else None
    panes_file = Path(args.panes_file) if args.panes_file else None
    if args.max_age_minutes < 0:
        parser.error("--max-age-minutes must be zero or greater")

    try:
        outcome = collect_flags(
            repo_root=repo_root,
            worklog_dir=worklog_dir,
            locks_dir=locks_dir,
            panes_file=panes_file,
            now=now,
            max_age_minutes=args.max_age_minutes,
        )
    except WorklogUnavailable as exc:
        if args.json:
            print(
                json.dumps(
                    {
                        "success": True,
                        "check": CHECK_NAME,
                        "status": "skipped",
                        "skipped": True,
                        "reason": str(exc),
                    }
                )
            )
        else:
            print(f"– claim-drift check skipped ({exc}).")
        return 0

    flags = outcome["flags"]
    if args.json:
        print(
            json.dumps(
                {
                    "success": True,
                    "check": CHECK_NAME,
                    "status": "warning" if flags else "ok",
                    "skipped": False,
                    "max_age_minutes": args.max_age_minutes,
                    "now": now.isoformat().replace("+00:00", "Z"),
                    "panes_available": outcome["panes_available"],
                    "flagged_count": len(flags),
                    "flagged": flags,
                }
            )
        )
    else:
        print(_format_human(flags))
    return 1 if flags else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
