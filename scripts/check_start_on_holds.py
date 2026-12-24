#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MXEPAWYB007ZAUX
# smell: unknown
# severity: medium
# description: `subprocess.run` without explicit `check` argument
# -->
"""Report stale ``startOn`` holds (SA-0MWW2NW5A000LO4E).

``startOn`` is the earliest instant a work item may be worked on. A future
``startOn`` is a **scheduling hold**: ``wl list`` and ``wl next`` exclude such
an item by default, so a forgotten hold hides the work until its date arrives.

The policy (``AGENTS_GLOBAL.md``) permits a hold only for a real, time-based
dependency, and requires the session that sets it to record its clearing
condition in a comment using the marker::

    startOn clearing condition: <text>

This check reports every (non-deleted) item whose ``startOn`` is in the future
and either

* exceeds a configurable horizon — default 90 days — or
* carries no clearing condition (no comment with the marker).

The check is read-only and **fail-open**: an empty, missing or unreadable
worklog store reports ``skipped`` and exits ``0``, so wiring it into
``scripts/hygiene_check.sh`` can never fail a build whose store is unavailable.
Findings exit ``1``; a usage error exits ``2``.

CLI::

    python3 scripts/check_start_on_holds.py [--repo-root PATH]
        [--worklog-dir PATH] [--horizon-days N] [--now ISO] [--json]

``--now`` exists so tests (and replay) can pin the horizon arithmetic; it
defaults to the current UTC instant.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

#: Work item that owns this check.
WORK_ITEM_ID = "SA-0MWW2NW5A000LO4E"

#: The documentary marker a hold's comment must carry (case-insensitive).
CLEARING_MARKER = "startOn clearing condition:"

#: Default horizon beyond which a future hold is considered stale.
DEFAULT_HORIZON_DAYS = 90

REASON_OVER_HORIZON = "over_horizon"
REASON_NO_CLEARING_CONDITION = "no_clearing_condition"

CHECK_NAME = "start_on_holds"


class WorklogUnavailable(RuntimeError):
    """The worklog store could not be read (fail-open -> ``skipped``)."""


def parse_instant(value: Any) -> datetime | None:
    """Parse an ISO-8601 instant, normalising to UTC.

    Accepts a trailing ``Z``, an explicit offset, or a naive timestamp
    (assumed UTC). Returns ``None`` for an absent or unparseable value so the
    caller never guesses.
    """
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


def _comment_texts(comments: Iterable[Any]) -> Iterable[str]:
    """Yield the text of each comment, accepting ``wl``'s dicts and strings."""
    for comment in comments:
        if isinstance(comment, str):
            yield comment
        elif isinstance(comment, Mapping):
            yield str(comment.get("comment", ""))
        else:  # pragma: no cover - defensive
            continue


def has_clearing_condition(comments: Iterable[Any]) -> bool:
    """True when any comment records the clearing marker (case-insensitive)."""
    needle = CLEARING_MARKER.casefold()
    return any(needle in text.casefold() for text in _comment_texts(comments))


def evaluate_holds(
    items: Sequence[Mapping[str, Any]],
    comments_by_id: Mapping[str, Sequence[Any]],
    *,
    now: datetime,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
) -> list[dict[str, Any]]:
    """Return one flag per future hold that is over-horizon or undocumented.

    ``items`` are work-item objects (``wl show``/``wl list`` shape);
    ``comments_by_id`` maps an item id to its comments. An item whose
    ``startOn`` is absent, unparseable or in the past is never flagged. The
    returned flag names ``id``, ``title``, ``startOn`` and ``reasons`` so the
    output is actionable on its own.
    """
    horizon = timedelta(days=horizon_days)
    flags: list[dict[str, Any]] = []
    for item in items:
        start = parse_instant(item.get("startOn"))
        if start is None or start <= now:
            continue
        remaining = start - now
        reasons: list[str] = []
        if remaining > horizon:
            reasons.append(REASON_OVER_HORIZON)
        item_id = str(item.get("id", ""))
        if not has_clearing_condition(comments_by_id.get(item_id, [])):
            reasons.append(REASON_NO_CLEARING_CONDITION)
        if not reasons:
            continue
        flags.append(
            {
                "id": item_id,
                "title": str(item.get("title", "")),
                "startOn": str(item.get("startOn", "")),
                "days_until_start": int(remaining.total_seconds() // 86400),
                "reasons": reasons,
            }
        )
    return flags


def _run_wl(
    args: Sequence[str],
    *,
    repo_root: Path,
    worklog_dir: Path | None,
    timeout: float,
) -> Any:
    """Run a ``wl`` command and return its parsed JSON.

    Any failure — ``wl`` missing, a timeout, a non-zero exit or unreadable
    output — raises :class:`WorklogUnavailable`, which the caller reports as
    ``skipped`` (fail-open).
    """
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


def _future_items(
    items: Sequence[Mapping[str, Any]], now: datetime
) -> list[Mapping[str, Any]]:
    candidates: list[Mapping[str, Any]] = []
    for item in items:
        start = parse_instant(item.get("startOn"))
        if start is not None and start > now:
            candidates.append(item)
    return candidates


def collect_flags(
    *,
    repo_root: Path,
    worklog_dir: Path | None,
    now: datetime,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
) -> list[dict[str, Any]]:
    """Read the store and return the stale holds.

    Comments are fetched only for items that already carry a future
    ``startOn``, so an ordinary store (no holds, or only a few) pays almost no
    cost.
    """
    listed = _run_wl(
        ["list", "--include-not-started"],
        repo_root=repo_root,
        worklog_dir=worklog_dir,
        timeout=60,
    )
    items = listed.get("workItems", []) if isinstance(listed, Mapping) else []
    if not isinstance(items, list):
        raise WorklogUnavailable("wl list returned no workItems array")
    comments_by_id: dict[str, Sequence[Any]] = {}
    for item in _future_items(items, now):
        item_id = str(item.get("id", ""))
        if not item_id:
            continue
        comments = _run_wl(
            ["comment", "list", item_id],
            repo_root=repo_root,
            worklog_dir=worklog_dir,
            timeout=30,
        )
        if isinstance(comments, Mapping):
            comments_by_id[item_id] = comments.get("comments", [])
    return evaluate_holds(
        items, comments_by_id, now=now, horizon_days=horizon_days
    )


def _format_human(flags: Sequence[Mapping[str, Any]]) -> str:
    if not flags:
        return "✓ No stale startOn holds."
    lines = [f"⚠ {len(flags)} stale startOn hold(s):"]
    for flag in flags:
        reasons = ", ".join(flag["reasons"])
        lines.append(
            f"  - {flag['id']} \"{flag['title']}\" "
            f"startOn={flag['startOn']} [{reasons}]"
        )
    lines.append(
        "  Clear a satisfied hold with `wl update <id> --start-on \"\"` and a "
        "comment naming the satisfied condition."
    )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Report stale future startOn holds (scheduling hangs).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Repository root to run wl from (default: current directory).",
    )
    parser.add_argument(
        "--worklog-dir",
        default=None,
        help="Explicit .worklog directory (passed through to wl).",
    )
    parser.add_argument(
        "--horizon-days",
        type=int,
        default=DEFAULT_HORIZON_DAYS,
        help=(
            "Future holds beyond this many days are flagged "
            f"(default: {DEFAULT_HORIZON_DAYS})."
        ),
    )
    parser.add_argument(
        "--now",
        default=None,
        help="ISO-8601 instant to evaluate against (default: now, UTC).",
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit machine-readable JSON."
    )
    args = parser.parse_args(argv)

    now = parse_instant(args.now) if args.now else None
    if now is None:
        now = datetime.now(timezone.utc)
    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd()
    worklog_dir = Path(args.worklog_dir) if args.worklog_dir else None
    if args.horizon_days < 0:
        parser.error("--horizon-days must be zero or greater")

    try:
        flags = collect_flags(
            repo_root=repo_root,
            worklog_dir=worklog_dir,
            now=now,
            horizon_days=args.horizon_days,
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
            print(f"– startOn-hold check skipped ({exc}).")
        return 0

    if args.json:
        print(
            json.dumps(
                {
                    "success": True,
                    "check": CHECK_NAME,
                    "status": "warning" if flags else "ok",
                    "skipped": False,
                    "horizon_days": args.horizon_days,
                    "now": now.isoformat().replace("+00:00", "Z"),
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
