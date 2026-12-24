#!/usr/bin/env python3
# <!-- REFACTOR-SA-0MXT3AR2L000HGW6
# smell: unknown
# severity: low
# description: Unparenthesized implicit string concatenation in collection
# -->
# <!-- REFACTOR-SA-0MXT3AMZZ0030BXK
# smell: formatting
# severity: low
# description: Shebang is present but file is not executable
# -->
"""Measure agent round trips (bash calls) and non-bash (LLM) time per session.

Covers **SA-0MXP8K3O80070YAN** AC4: the tracked before/after measure for the
implement flow's agent round trips. Read-only: it reads pi session logs and
never touches the worklog, the repository or the live session store's files.

Definitions (identical before and after, so a window comparison is valid):

Implement session
    A session whose first record falls in the requested ``[since, until)``
    window, under a matching project path, and whose bash calls include a
    command invoking the implement skill (``implement.py start|finish|drive|
    parent|cleanup|clean`` or ``skill:implement``) — the same selection rule
    :mod:`measure_finish_contention` uses.

``bash_calls``
    Paired ``bash`` tool calls (a ``toolCall`` with a matching ``toolResult``)
    in that session.

``read_search_calls``
    ``bash_calls`` whose command's first executable (after an optional
    ``cd <dir> &&`` prefix) is a file read/search utility: ``rg``, ``grep``,
    ``find``, ``cat``, ``sed``, ``head``, ``tail``, ``ls``, ``wc``, ``stat``,
    ``file``, ``tree``, ``du``, ``jq``, ``awk``, ``less``, ``nl``, ``cut``,
    ``sort``, ``uniq``, ``diff``, ``readlink``, ``realpath``. Commands that
    invoke ``implement.py`` or ``run_tests.py`` are excluded. Each such call
    is one agent round trip.

``non_bash_minutes``
    ``(session span seconds − summed paired bash call duration seconds) / 60``
    — the wall-clock time the session spent outside bash tool execution (the
    LLM turns). Span is last record timestamp minus first record timestamp.

Metrics are the per-session **medians** over the selected sessions, plus the
session count. ``evaluable`` is true when at least ``--min-sessions`` (default
20) sessions are selected, the cohort size the tracked measure requires.

Usage::

    python3 scripts/measure_agent_round_trips.py --project SorraAgents \
        --since 2026-11-25T00:00:00Z --until 2026-12-16T00:00:00Z --json

    # after >=20 implement sessions have run on the landed guidance:
    python3 scripts/measure_agent_round_trips.py --project SorraAgents \
        --since <landing ISO timestamp> --json --baseline before.json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import statistics
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent

#: Default session-log root (the pi session store).
DEFAULT_SESSIONS_ROOT = "~/.pi/agent/sessions"

#: Sessions required before a before/after comparison is evaluable.
MIN_SESSIONS = 20

#: File read/search utilities counted as one agent round trip when they are a
#: bash command's first executable (after an optional ``cd <dir> &&`` prefix).
_READ_SEARCH_RE = re.compile(
    r"^\s*(?:cd\s+[^&;]+&&\s*)?"
    r"(?:rg|grep|find|cat|sed|head|tail|ls|wc|stat|file|tree|du|jq|awk|less"
    r"|nl|cut|sort|uniq|diff|readlink|realpath)\b"
)

#: Commands that drive the workflow itself, never a read/search probe.
_RUNNER_RE = re.compile(r"implement\.py|run_tests\.py")


def _load_contention():
    """Load ``measure_finish_contention`` by file location (session parser)."""
    path = SCRIPTS_DIR / "measure_finish_contention.py"
    spec = importlib.util.spec_from_file_location("_measure_finish_contention", path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CONTENTION = _load_contention()


def _round(value: float, digits: int = 3) -> float:
    rounded = round(float(value), digits)
    return 0.0 if rounded == 0 else rounded


def is_read_search_command(command: str) -> bool:
    """True when a bash command is a file read/search probe (one round trip)."""
    text = command or ""
    if not _READ_SEARCH_RE.search(text):
        return False
    return not _RUNNER_RE.search(text)


def analyse_session(path: Path) -> dict[str, Any] | None:
    """Summarise one session's round trips; ``None`` when not an implement run."""
    session = CONTENTION.parse_session(path)
    if session is None:
        return None
    calls = session["bash_calls"]
    if not any(CONTENTION.is_implement_command(call["command"]) for call in calls):
        return None
    span_seconds = max(0.0, (session["end"] - session["start"]).total_seconds())
    bash_seconds = sum(float(call["duration"]) for call in calls)
    read_search = [call for call in calls if is_read_search_command(call["command"])]
    non_bash_seconds = max(0.0, span_seconds - bash_seconds)
    return {
        "session_id": CONTENTION._session_id(path),
        "project": CONTENTION._project(path),
        "start": session["start"].isoformat(),
        "end": session["end"].isoformat(),
        "span_minutes": _round(span_seconds / 60.0),
        "bash_calls": len(calls),
        "read_search_calls": len(read_search),
        "read_search_seconds": _round(
            sum(float(call["duration"]) for call in read_search)
        ),
        "non_bash_minutes": _round(non_bash_seconds / 60.0),
    }


def _median(values: list[int] | list[float]) -> float | None:
    return _round(statistics.median(values)) if values else None


def analyse_window(
    sessions_root: str | Path = DEFAULT_SESSIONS_ROOT,
    *,
    since: str | None = None,
    until: str | None = None,
    projects: Iterable[str] = (),
    min_sessions: int = MIN_SESSIONS,
) -> dict[str, Any]:
    """Aggregate the tracked round-trip metrics over one session-log window."""
    since_dt = CONTENTION._timestamp(since) if since else None
    until_dt = CONTENTION._timestamp(until) if until else None
    if since and since_dt is None:
        raise ValueError(f"invalid --since timestamp: {since!r}")
    if until and until_dt is None:
        raise ValueError(f"invalid --until timestamp: {until!r}")
    if since_dt and until_dt and until_dt < since_dt:
        raise ValueError("--until must not precede --since")

    root = Path(sessions_root).expanduser()
    project_filters = tuple(p for p in projects if p)
    files = CONTENTION._iter_session_files(root)

    rows: list[dict[str, Any]] = []
    files_scanned = 0
    for path in files:
        if project_filters and not any(
            needle in str(path) for needle in project_filters
        ):
            continue
        files_scanned += 1
        row = analyse_session(path)
        if row is None:
            continue
        start = CONTENTION._timestamp(row["start"])
        if start is None:
            continue
        if since_dt is not None and start < since_dt:
            continue
        if until_dt is not None and start >= until_dt:
            continue
        rows.append(row)

    sessions = len(rows)
    return {
        "success": True,
        "mode": "round_trips",
        "sessions_root": str(root),
        "window": {"since": since, "until": until},
        "selection": {
            "project_filters": list(project_filters),
            "files_scanned": files_scanned,
            "sessions": sessions,
        },
        "min_sessions": min_sessions,
        "evaluable": sessions >= min_sessions,
        "metrics": {
            "sessions": sessions,
            "median_bash_calls": _median([row["bash_calls"] for row in rows]),
            "median_read_search_calls": _median(
                [row["read_search_calls"] for row in rows]
            ),
            "median_non_bash_minutes": _median(
                [row["non_bash_minutes"] for row in rows]
            ),
            "median_session_minutes": _median(
                [row["span_minutes"] for row in rows]
            ),
            "read_search_calls_total": sum(row["read_search_calls"] for row in rows),
            "bash_calls_total": sum(row["bash_calls"] for row in rows),
        },
        "sessions": rows,
    }


def compare_reports(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Delta of the tracked medians between two reports."""
    b = before.get("metrics", {})
    a = after.get("metrics", {})
    keys = ("median_read_search_calls", "median_bash_calls", "median_non_bash_minutes")
    delta: dict[str, Any] = {}
    for key in keys:
        if b.get(key) is None or a.get(key) is None:
            delta[key] = None
            continue
        delta[key] = {
            "before": b[key],
            "after": a[key],
            "change": _round(a[key] - b[key]),
            "percent_change": _round((a[key] - b[key]) / b[key] * 100.0, 1)
            if b[key]
            else None,
        }
    return {
        "before_sessions": before.get("selection", {}).get("sessions"),
        "after_sessions": after.get("selection", {}).get("sessions"),
        "evaluable": bool(before.get("evaluable") and after.get("evaluable")),
        "change": delta,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Measure median bash round trips (file read/search calls) and "
            "median non-bash (LLM) minutes per implement session."
        )
    )
    parser.add_argument("--sessions-root", default=DEFAULT_SESSIONS_ROOT)
    parser.add_argument("--project", action="append", default=[],
                        help="Session-path substring filter (repeatable).")
    parser.add_argument("--since", default=None, help="ISO-8601 lower bound.")
    parser.add_argument("--until", default=None, help="ISO-8601 upper bound.")
    parser.add_argument("--min-sessions", type=int, default=MIN_SESSIONS)
    parser.add_argument("--baseline", default=None,
                        help="Earlier report JSON for a before/after delta.")
    parser.add_argument("--out", default=None, help="Write the report JSON here.")
    parser.add_argument("--json", action="store_true")
    return parser


def _render(report: dict[str, Any], comparison: dict[str, Any] | None) -> str:
    metrics = report["metrics"]
    lines = [
        (
            f"Agent round trips — {report['selection']['sessions']} implement sessions "
            f"(evaluable: {report['evaluable']})"
        ),
        f"  median bash calls          : {metrics['median_bash_calls']}",
        f"  median read/search calls   : {metrics['median_read_search_calls']}",
        f"  median non-bash minutes    : {metrics['median_non_bash_minutes']}",
        f"  median session minutes     : {metrics['median_session_minutes']}",
    ]
    if comparison:
        for key, entry in comparison["change"].items():
            if entry:
                lines.append(
                    f"  {key}: {entry['before']} -> {entry['after']} "
                    f"({entry['change']}, {entry['percent_change']}%)"
                )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyse_window(
            args.sessions_root,
            since=args.since,
            until=args.until,
            projects=args.project,
            min_sessions=args.min_sessions,
        )
    except ValueError as error:
        parser.error(str(error))

    comparison = None
    if args.baseline:
        try:
            baseline = json.loads(
                Path(args.baseline).expanduser().read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as error:
            parser.error(f"cannot read --baseline: {error}")
        comparison = compare_reports(baseline, report)

    if args.out:
        target = Path(args.out).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if args.json:
        payload = report if comparison is None else {
            "after": report,
            "comparison": comparison,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(_render(report, comparison))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
